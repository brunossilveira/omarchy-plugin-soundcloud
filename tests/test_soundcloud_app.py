import contextlib
import importlib.util
import http.client
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock


# Implementation lives in the package; the root soundcloud_app.py is only a
# stable launcher for the bar widget (`python3 -I soundcloud_app.py …`).
PLUGIN_ROOT = Path(__file__).resolve().parents[1]
LAUNCHER_PATH = PLUGIN_ROOT / "soundcloud_app.py"


def load_module():
    root = str(PLUGIN_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    # Drop cached package modules so patches and private state start clean.
    for name in list(sys.modules):
        if name == "soundcloud" or name.startswith("soundcloud."):
            del sys.modules[name]
    import soundcloud.backend as module
    sys.modules["soundcloud_app"] = module
    return module

def package_source() -> str:
    """Concatenation of implementation modules for source-inspection tests."""
    names = [
        "backend_constants.py", "paths.py", "uri.py", "store.py", "commands.py",
        "scripts.py", "validate.py", "artwork.py", "media.py", "api.py",
        "server.py", "mpris.py", "application.py", "cli.py", "backend.py",
    ]
    parts = []
    for name in names:
        path = PLUGIN_ROOT / "soundcloud" / name
        if path.exists():
            parts.append(path.read_text())
    return "\n".join(parts)



class ProfilePathsTest(unittest.TestCase):
    def test_uses_xdg_locations_when_present(self):
        app = load_module()
        env = {
            "HOME": "/home/tester",
            "XDG_DATA_HOME": "/custom/data",
            "XDG_CACHE_HOME": "/custom/cache",
        }

        paths = app.profile_paths(env)

        self.assertEqual(paths.data_dir, Path("/custom/data/omarchy-soundcloud"))
        self.assertEqual(paths.cache_dir, Path("/custom/cache/omarchy-soundcloud"))
        self.assertEqual(paths.cookie_db, paths.data_dir / "cookies.sqlite")

    def test_falls_back_to_home_xdg_defaults(self):
        app = load_module()

        paths = app.profile_paths({"HOME": "/home/tester"})

        self.assertEqual(paths.data_dir, Path("/home/tester/.local/share/omarchy-soundcloud"))
        self.assertEqual(paths.cache_dir, Path("/home/tester/.cache/omarchy-soundcloud"))

    def test_private_directory_rejects_symlink_and_uses_owner_only_mode(self):
        app = load_module()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "target"
            target.mkdir()
            link = root / "link"
            link.symlink_to(target, target_is_directory=True)

            with self.assertRaises(PermissionError):
                app.ensure_private_directory(link / "child")

            private = root / "private"
            app.ensure_private_directory(private)
            self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o700)

    def test_runtime_profile_ignores_environment_path_overrides(self):
        app = load_module()
        trusted_home = Path(app.pwd.getpwuid(os.geteuid()).pw_dir)
        with mock.patch.dict(os.environ, {
            "HOME": "/tmp/untrusted-home",
            "XDG_DATA_HOME": "/tmp/untrusted-data",
            "XDG_CACHE_HOME": "/tmp/untrusted-cache",
        }):
            paths = app.profile_paths()

        self.assertEqual(paths.data_dir, trusted_home / ".local/share/omarchy-soundcloud")
        self.assertEqual(paths.cache_dir, trusted_home / ".cache/omarchy-soundcloud")

    def test_cookie_store_is_descriptor_anchored_and_owner_only(self):
        app = load_module()
        with tempfile.TemporaryDirectory() as directory:
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                store = app.CookieStore(directory_fd)
                record = {
                    "name": "session",
                    "value": "test-value",
                    "domain": ".soundcloud.com",
                    "path": "/",
                    "expires": None,
                    "secure": True,
                    "httpOnly": True,
                }
                store.save([record])
                self.assertEqual(store.load(), [record])
                cookie_path = Path(directory) / "cookies.json"
                self.assertEqual(stat.S_IMODE(cookie_path.stat().st_mode), 0o600)
                cookie_path.unlink()
                target = Path(directory) / "target"
                target.write_text("[]")
                cookie_path.symlink_to(target)
                with self.assertRaises(OSError):
                    store.load()
            finally:
                os.close(directory_fd)

    def assert_returns_despite_fifo(self, fifo_path, call):
        # A same-user process can plant a FIFO at a fixed state path. Opening it
        # without O_NONBLOCK blocks until a writer appears, hanging the daemon at
        # startup before any file-type check runs.
        os.mkfifo(fifo_path, 0o600)
        outcome = {}

        def run():
            try:
                outcome["value"] = call()
            except Exception as exc:
                outcome["error"] = exc

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(2)
        if worker.is_alive():
            for flags in (os.O_WRONLY | os.O_NONBLOCK, os.O_RDONLY | os.O_NONBLOCK):
                with contextlib.suppress(OSError):
                    os.close(os.open(fifo_path, flags))
            worker.join(2)
            self.fail(f"blocked opening planted FIFO at {fifo_path.name}")
        return outcome

    def test_private_stores_refuse_planted_fifo_without_blocking(self):
        app = load_module()
        with tempfile.TemporaryDirectory() as directory:
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                store = app.CookieStore(directory_fd)
                outcome = self.assert_returns_despite_fifo(Path(directory) / "cookies.json", store.load)
                self.assertIsInstance(outcome.get("error"), PermissionError)

                outcome = self.assert_returns_despite_fifo(
                    Path(directory) / "cookies.sqlite", store.migrate_legacy_sqlite
                )
                self.assertIsInstance(outcome.get("error"), PermissionError)

                cache = app.PrivateJsonStore(directory_fd, "tracks.json", app.MAX_TRACK_CACHE_BYTES)
                outcome = self.assert_returns_despite_fifo(Path(directory) / "tracks.json", cache.load)
                self.assertEqual(outcome, {"value": None})
            finally:
                os.close(directory_fd)

    def test_runtime_event_log_refuses_planted_fifo_without_blocking(self):
        app = load_module()
        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o700)
            runtime = Path(directory) / "omarchy-soundcloud"
            runtime.mkdir(mode=0o700)
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory}):
                outcome = self.assert_returns_despite_fifo(
                    runtime / "pagination.log", app.open_runtime_event_log
                )
            self.assertIsInstance(outcome.get("error"), OSError)

    def test_track_cache_survives_backend_restart_in_owner_only_store(self):
        app = load_module()
        payload = {
            "home": [{
                "title": "Cached track",
                "artist": "Artist",
                "url": "https://soundcloud.com/artist/cached-track",
                "artUrl": "https://i1.sndcdn.com/artworks-test-large.jpg",
                "playCount": 12,
                "durationMs": 3456,
            }],
        }
        with tempfile.TemporaryDirectory() as directory:
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                store = app.PrivateJsonStore(directory_fd, "tracks.json", app.MAX_TRACK_CACHE_BYTES)
                store.save(payload)
                self.assertEqual(store.load(), payload)
                self.assertEqual(
                    stat.S_IMODE((Path(directory) / "tracks.json").stat().st_mode),
                    0o600,
                )
            finally:
                os.close(directory_fd)

    def test_track_cache_is_sanitized_but_keeps_artwork_for_refresh(self):
        app = load_module()
        cache = app.sanitize_track_cache({
            "home": [{
                "playbackId": "soundcloud:tracks:123",
                "title": "Track",
                "artist": "Artist",
                "url": "https://soundcloud.com/artist/track",
                "artUrl": "https://i1.sndcdn.com/artworks-test-large.jpg",
                "playCount": 12,
                "durationMs": 3456,
                "privatePayload": {"secret": True},
            }],
            "evil": [{"title": "ignored"}],
        })

        self.assertEqual(set(cache), {"home"})
        self.assertEqual(set(cache["home"][0]), {
            "playbackId", "title", "artist", "url", "artUrl", "playCount", "durationMs",
        })
        self.assertEqual(
            cache["home"][0]["artUrl"],
            "https://i1.sndcdn.com/artworks-test-large.jpg",
        )


class UriPolicyTest(unittest.TestCase):
    def test_soundcloud_domains_stay_in_the_app(self):
        app = load_module()

        self.assertTrue(app.is_soundcloud_uri("https://soundcloud.com/you/likes"))
        self.assertTrue(app.is_soundcloud_uri("https://secure.soundcloud.com/sign-in"))
        self.assertTrue(app.is_soundcloud_uri("https://m.soundcloud.com/discover"))

    def test_lookalike_domains_are_rejected(self):
        app = load_module()

        self.assertFalse(app.is_soundcloud_uri("https://soundcloud.com.example.org/login"))
        self.assertFalse(app.is_soundcloud_uri("javascript:alert(1)"))
        self.assertFalse(app.is_soundcloud_uri("not a url"))
        self.assertFalse(app.is_soundcloud_uri("http://soundcloud.com/you/likes"))
        self.assertFalse(app.is_soundcloud_uri("https://user:pass@soundcloud.com/you/likes"))
        self.assertFalse(app.is_soundcloud_uri("https://soundcloud.com:8443/you/likes"))

    def test_bot_check_captcha_can_load_but_nothing_else_off_soundcloud(self):
        app = load_module()

        # Blocking this iframe left the sign-in window blank when liking a track.
        self.assertTrue(app.is_bot_check_uri("https://geo.captcha-delivery.com/captcha/?cid=x"))
        self.assertFalse(app.is_bot_check_uri("http://geo.captcha-delivery.com/captcha/"))
        self.assertFalse(app.is_bot_check_uri("https://geo.captcha-delivery.com.example.org/"))
        self.assertFalse(app.is_bot_check_uri("https://user@geo.captcha-delivery.com/"))
        self.assertFalse(app.is_bot_check_uri("https://example.org/captcha/"))

    def test_sign_in_provider_uris(self):
        app = load_module()
        self.assertTrue(app.is_sign_in_provider_uri("https://accounts.google.com/o/oauth2/v2/auth?x=1"))
        self.assertTrue(app.is_sign_in_provider_uri("https://accounts.google.co.za/accounts/SetSID"))
        self.assertTrue(app.is_sign_in_provider_uri("https://appleid.apple.com/auth/authorize"))
        self.assertTrue(app.is_sign_in_provider_uri("https://www.facebook.com/v12.0/dialog/oauth"))
        self.assertFalse(app.is_sign_in_provider_uri("http://accounts.google.com/"))
        self.assertFalse(app.is_sign_in_provider_uri("https://accounts.google.com.example.org/"))
        self.assertFalse(app.is_sign_in_provider_uri("https://user@accounts.google.com/"))
        self.assertFalse(app.is_sign_in_provider_uri("https://evil.google.com/"))
        for not_google in ("accounts.google.co.com", "accounts.google.com.de", "accounts.google.xyz"):
            self.assertFalse(app.is_sign_in_provider_uri(f"https://{not_google}/"), not_google)
        self.assertTrue(app.is_sign_in_provider_uri("https://accounts.google.de/accounts/SetSID"))
        self.assertTrue(app.is_sign_in_provider_uri("https://accounts.google.com.br/accounts/SetSID"))
        self.assertFalse(app.is_sign_in_provider_uri("https://accounts.google.xyz/"))


class GraphicsWorkaroundTest(unittest.TestCase):
    def test_disables_webkit_dmabuf_on_hyprland_without_nvidia(self):
        app = load_module()
        env = {"HYPRLAND_INSTANCE_SIGNATURE": "instance", "XDG_SESSION_TYPE": "wayland"}

        with mock.patch("soundcloud.uri.nvidia_driver_loaded", return_value=False):
            changed = app.apply_graphics_workarounds(env)

        self.assertTrue(changed)
        self.assertEqual(env["WEBKIT_DISABLE_DMABUF_RENDERER"], "1")
        self.assertNotIn("__NV_DISABLE_EXPLICIT_SYNC", env)

    def test_nvidia_keeps_dmabuf_and_disables_explicit_sync(self):
        app = load_module()
        env = {"HYPRLAND_INSTANCE_SIGNATURE": "instance"}

        with mock.patch("soundcloud.uri.nvidia_driver_loaded", return_value=True):
            changed = app.apply_graphics_workarounds(env)

        self.assertTrue(changed)
        self.assertEqual(env["__NV_DISABLE_EXPLICIT_SYNC"], "1")
        self.assertNotIn("WEBKIT_DISABLE_DMABUF_RENDERER", env)

    def test_explicit_sync_choice_on_nvidia_is_left_alone(self):
        app = load_module()
        env = {"HYPRLAND_INSTANCE_SIGNATURE": "x", "__NV_DISABLE_EXPLICIT_SYNC": "0"}
        with mock.patch("soundcloud.uri.nvidia_driver_loaded", return_value=True):
            self.assertFalse(app.apply_graphics_workarounds(env))
        self.assertEqual(env["__NV_DISABLE_EXPLICIT_SYNC"], "0")

    def test_preserves_an_explicit_renderer_setting(self):
        app = load_module()
        env = {
            "HYPRLAND_INSTANCE_SIGNATURE": "instance",
            "WEBKIT_DISABLE_DMABUF_RENDERER": "0",
        }

        with mock.patch("soundcloud.uri.nvidia_driver_loaded", return_value=False):
            changed = app.apply_graphics_workarounds(env)

        self.assertFalse(changed)
        self.assertEqual(env["WEBKIT_DISABLE_DMABUF_RENDERER"], "0")


class BackendCommandTest(unittest.TestCase):
    def test_pagination_event_log_is_dedicated_sanitized_and_rotated(self):
        app = load_module()
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "pagination.log"
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            import soundcloud.paths as paths
            setattr(paths, "_event_log_fd", fd)
            setattr(paths, "MAX_EVENT_LOG_BYTES", 320)
            try:
                app.log_event("untrusted-event", secret="must-not-appear")
                for count in range(12):
                    app.log_event(
                        "track-page",
                        source="feed",
                        addedCount=count,
                        hasMore=True,
                        secret="must-not-appear",
                    )
            finally:
                app.close_runtime_event_log()

            contents = path.read_text()
            self.assertLessEqual(path.stat().st_size, 320)
            self.assertNotIn("must-not-appear", contents)
            for line in contents.splitlines():
                record = json.loads(line)
                self.assertEqual(record["event"], "track-page")
                self.assertEqual(record["source"], "feed")

        source = package_source()
        self.assertIn("stderr=subprocess.DEVNULL", source)
        self.assertIn("pass_fds=(event_log_fd,)", source)

    def test_runtime_socket_uses_xdg_runtime_dir(self):
        app = load_module()

        path = app.runtime_socket_path({"XDG_RUNTIME_DIR": "/run/user/123"})

        self.assertEqual(path, Path("/run/user/123/omarchy-soundcloud/control.sock"))

    def test_runtime_socket_fails_closed_without_xdg_runtime_dir(self):
        app = load_module()

        with self.assertRaises(RuntimeError):
            app.runtime_socket_path({})

    def test_control_socket_handles_multiple_correlated_requests_per_connection(self):
        app = load_module()
        with tempfile.TemporaryDirectory() as directory:
            socket_path = Path(directory) / "control.sock"

            def dispatch(command, connection, request_id):
                app.send_response(
                    connection,
                    {"ok": True, "command": command},
                    request_id=request_id,
                )

            server = app.ControlServer(socket_path, dispatch)
            server.start()
            try:
                for _ in range(100):
                    if socket_path.exists():
                        break
                    time.sleep(0.01)
                client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                client.settimeout(1)
                client.connect(str(socket_path))
                stream = client.makefile("rwb", buffering=0)
                stream.write(b'{"id":1,"command":"status"}\n')
                stream.write(b'{"id":2,"command":"tracks"}\n')

                first = json.loads(stream.readline())
                second = json.loads(stream.readline())

                self.assertEqual(first, {"type": "response", "id": 1, "ok": True, "command": "status"})
                self.assertEqual(second, {"type": "response", "id": 2, "ok": True, "command": "tracks"})
                client.close()
            finally:
                server.close()
                server.join(timeout=1)

    def test_control_socket_rejects_oversized_frames(self):
        app = load_module()
        with tempfile.TemporaryDirectory() as directory:
            socket_path = Path(directory) / "control.sock"
            server = app.ControlServer(socket_path, lambda *_args: None)
            server.start()
            try:
                for _ in range(100):
                    if socket_path.exists():
                        break
                    time.sleep(0.01)
                client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                client.settimeout(1)
                client.connect(str(socket_path))
                client.sendall(b"x" * (app.MAX_REQUEST_BYTES + 1))
                self.assertEqual(client.recv(1), b"")
                client.close()
            finally:
                server.close()
                server.join(timeout=1)

    def test_status_subscribers_receive_events_and_failed_connections_are_removed(self):
        app = load_module()

        class FakeConnection:
            def __init__(self, succeeds):
                self.succeeds = succeeds
                self.messages = []

            def send(self, payload):
                self.messages.append(payload)
                return self.succeeds

        subscribers = app.StatusSubscribers()
        active = FakeConnection(True)
        failed = FakeConnection(False)
        subscribers.add(active)
        subscribers.add(failed)

        subscribers.publish({"playing": True, "title": "Track"})
        subscribers.publish({"playing": False, "title": "Track"})

        self.assertEqual(active.messages[0]["type"], "status")
        self.assertEqual(active.messages[0]["state"]["title"], "Track")
        self.assertEqual(len(active.messages), 2)
        self.assertEqual(len(failed.messages), 1)

    def test_subscribers_can_receive_completed_track_events(self):
        app = load_module()

        class FakeConnection:
            def __init__(self):
                self.messages = []

            def send(self, payload):
                self.messages.append(payload)
                return True

        subscribers = app.StatusSubscribers()
        connection = FakeConnection()
        subscribers.add(connection)
        subscribers.publish_message({"type": "tracks", "source": "feed", "tracks": []})

        self.assertEqual(
            connection.messages,
            [{"type": "tracks", "source": "feed", "tracks": []}],
        )

    def test_only_known_player_actions_have_scripts(self):
        app = load_module()

        self.assertIn("playControls__play", app.command_script("play-pause"))
        self.assertIn("skipControl__next", app.command_script("next"))
        self.assertIn("skipControl__previous", app.command_script("previous"))
        self.assertIsNone(app.command_script("arbitrary-javascript"))

    def test_socket_launch_command_is_backward_compatible_with_show(self):
        app = load_module()

        self.assertEqual(app.normalize_backend_command("launch"), "show")
        self.assertEqual(app.normalize_backend_command("play-pause"), "play-pause")

    def test_seek_script_clamps_ratio_and_targets_soundcloud_timeline(self):
        app = load_module()

        script = app.seek_script(1.5)

        self.assertIn("const ratio = 1.0", script)
        self.assertIn("playbackTimeline__progressWrapper", script)
        self.assertIn("currentTime", script)

    def test_status_script_returns_required_fields(self):
        app = load_module()

        script = app.status_script()

        for field in ("playerPresent", "playing", "title", "artist", "artUrl", "loggedIn", "url"):
            self.assertIn(field, script)
        self.assertIn("playControls__play", script)
        self.assertIn("Pause", script)
        self.assertIn("playbackTimeline__timePassed", script)
        self.assertIn("playbackTimeline__duration", script)
        self.assertIn("getComputedStyle(art).backgroundImage", script)
        self.assertIn(".playbackSoundBadge__avatar [style*=\"background-image\"]", script)
        self.assertIn("signin|register", script)

    def test_status_script_clears_stale_badge_without_an_audio_player(self):
        app = load_module()
        script = app.status_script()

        self.assertIn("const playerPresent = !!audio || hooked.present === true", script)
        self.assertIn("playing: playerPresent ? pagePlaying : false", script)
        self.assertIn("artUrl: playerPresent ? artUrl : ''", script)
        validated = app.validate_status_payload({
            "playerPresent": False,
            "playing": False,
            "title": "",
            "artist": "",
            "artUrl": "",
            "loggedIn": True,
            "url": "https://soundcloud.com/feed",
            "duration": 0,
            "position": 0,
        })
        self.assertIsNotNone(validated)
        self.assertFalse(validated["playerPresent"])

    def test_status_validation_preserves_only_explicit_playback_states(self):
        app = load_module()
        base = {
            "playerPresent": False,
            "playing": False,
            "title": "",
            "artist": "",
            "artUrl": "",
            "loggedIn": True,
            "url": "https://soundcloud.com/feed",
            "duration": 0,
            "position": 0,
        }

        for state in ("idle", "resolving", "buffering", "playing", "paused", "error"):
            validated = app.validate_status_payload({**base, "playbackState": state})
            self.assertEqual(validated["playbackState"], state)
        self.assertIsNone(app.validate_status_payload({**base, "playbackState": "unknown"}))

    def test_failed_selection_keeps_its_track_id_so_the_error_shows_on_its_row(self):
        app = load_module()
        player = object.__new__(app.GstPlayback)
        player.generation = 0
        player.on_change = lambda: None
        player._stop_current = lambda: None
        player.begin({"title": "Broken", "playbackId": "soundcloud:tracks:5"})

        player.stop("SoundCloud could not resolve this track")
        failed = app.validate_status_payload({**player.status(), "loggedIn": True})
        self.assertEqual(failed["playbackState"], "error")
        self.assertEqual(failed["playbackId"], "soundcloud:tracks:5")

        player.stop()
        self.assertEqual(player.status()["playbackId"], "")

    def test_status_identifies_the_selected_track_so_the_list_can_mark_it(self):
        app = load_module()
        player = object.__new__(app.GstPlayback)
        player.generation = 0
        player.on_change = lambda: None
        player._stop_current = lambda: None
        player.begin({"title": "Selected", "playbackId": "soundcloud:tracks:9"})

        validated = app.validate_status_payload({**player.status(), "loggedIn": True})

        self.assertEqual(validated["playbackId"], "soundcloud:tracks:9")
        forged = app.validate_status_payload({**player.status(), "playbackId": "javascript:1"})
        self.assertEqual(forged["playbackId"], "")

    def test_native_player_begins_in_resolving_state_before_media_exists(self):
        app = load_module()
        player = object.__new__(app.GstPlayback)
        player.active = True
        player.playing = True
        player.metadata = {"title": "Old"}
        player.error = "old error"
        player.state = "playing"
        player.generation = 7
        player.on_change = lambda: None
        player._stop_current = lambda: setattr(player, "generation", player.generation + 1)

        generation = player.begin({"title": "Selected", "playbackId": "soundcloud:tracks:9"})
        status = player.status()

        self.assertEqual(generation, 8)
        self.assertEqual(status["playbackState"], "resolving")
        self.assertFalse(status["playerPresent"])
        self.assertFalse(status["playing"])
        self.assertEqual(player.metadata["title"], "Selected")
        # Resolution can take seconds; the popup names what is loading.
        self.assertEqual(status["title"], "Selected")

    def test_private_api_playback_resolution_stays_inside_webkit(self):
        app = load_module()
        script = app.api_request_capture_script()

        self.assertIn("const playbackTracks = new Map()", script)
        self.assertIn("window.__omarchyPlayApiTrack", script)
        self.assertIn("headers: new Headers(context.headers)", script)
        self.assertIn("messageHandlers.omarchyPlayback.postMessage", script)
        self.assertIn("const generation = ++playbackGeneration", script)
        self.assertIn("if (generation !== playbackGeneration) return", script)
        self.assertNotIn("window.playbackTracks", script)

    def test_stream_urls_are_strictly_limited_to_soundcloud_media_hosts(self):
        app = load_module()

        self.assertEqual(
            app.validate_stream_uri("https://cf-hls-media.sndcdn.com/media/test.m3u8?token=private"),
            "https://cf-hls-media.sndcdn.com/media/test.m3u8?token=private",
        )
        self.assertEqual(
            app.validate_stream_uri("https://playback.media-streaming.soundcloud.cloud/test"),
            "https://playback.media-streaming.soundcloud.cloud/test",
        )
        for value in (
            "http://cf-hls-media.sndcdn.com/test",
            "https://sndcdn.com.evil.example/test",
            "https://user:pass@cf-hls-media.sndcdn.com/test",
            "https://example.com/test",
        ):
            self.assertIsNone(app.validate_stream_uri(value))

    def test_source_routes_are_fixed_soundcloud_pages(self):
        app = load_module()

        self.assertEqual(app.source_uri("home"), "https://soundcloud.com/discover")
        self.assertEqual(app.source_uri("likes"), "https://soundcloud.com/you/likes")
        self.assertEqual(app.source_uri("feed"), "https://soundcloud.com/feed")
        self.assertIsNone(app.source_uri("https://evil.example"))


    def test_api_tracks_script_reads_only_intercepted_route_state(self):
        app = load_module()

        feed_script = app.api_tracks_script("feed")
        home_script = app.api_tracks_script("home")

        self.assertIn('const source = "feed"', feed_script)
        self.assertNotIn("document.querySelector", feed_script)
        self.assertNotIn("fetch(", feed_script)
        self.assertIn('const source = "home"', home_script)
        self.assertIn("window.__omarchyApiTrackLists", home_script)
        self.assertIn("state.completed", feed_script)
        self.assertIn("state.error", feed_script)

    def test_track_command_allows_only_route_bound_api_sources(self):
        app = load_module()

        self.assertEqual(app.track_source_from_command("tracks:home"), "home")
        self.assertEqual(app.track_source_from_command("tracks:feed"), "feed")
        self.assertIsNone(app.track_source_from_command("tracks"))
        self.assertIsNone(app.track_source_from_command("tracks:https://evil.example"))

    def test_cli_does_not_offer_bare_tracks_command(self):
        # The backend only answers tracks:<list>, so a bare
        # `tracks` CLI command always failed with "unknown command".
        app = load_module()

        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            app.parse_args(["tracks"])

    def test_load_more_command_allows_only_route_bound_sources(self):
        app = load_module()

        self.assertEqual(app.load_more_source_from_command("load-more:home"), "home")
        self.assertEqual(app.load_more_source_from_command("load-more:feed"), "feed")
        self.assertIsNone(app.load_more_source_from_command("load-more"))
        self.assertIsNone(app.load_more_source_from_command("load-more:likes"))

    def test_play_command_accepts_only_stable_soundcloud_track_ids(self):
        app = load_module()

        self.assertEqual(
            app.playback_id_from_command("play:soundcloud:tracks:123"),
            "soundcloud:tracks:123",
        )
        self.assertIsNone(app.playback_id_from_command("play:soundcloud:tracks:0"))
        self.assertIsNone(app.playback_id_from_command("play-url:https://soundcloud.com/a/b"))
        self.assertIsNone(app.playback_id_from_command("play:soundcloud:users:123"))

    def test_track_pages_append_unique_tracks_and_new_navigation_resets(self):
        app = load_module()
        first = [
            {"url": "https://soundcloud.com/artist/one", "title": "One"},
            {"url": "https://soundcloud.com/artist/two", "title": "Two"},
        ]
        second = [
            {"url": "https://soundcloud.com/artist/two", "title": "Two updated"},
            {"url": "https://soundcloud.com/artist/three", "title": "Three"},
        ]

        self.assertEqual(
            [track["title"] for track in app.merge_track_pages(first, second, reset=False, limit=10)],
            ["One", "Two updated", "Three"],
        )
        self.assertEqual(
            app.merge_track_pages(first, second, reset=True, limit=10),
            second,
        )

    def test_load_more_script_scrolls_only_the_selected_route(self):
        app = load_module()

        home_script = app.load_more_script("home")
        feed_script = app.load_more_script("feed")

        self.assertIn('__omarchyLoadMore("home")', home_script)
        self.assertIn('__omarchyLoadMore("feed")', feed_script)
        self.assertNotIn("window.scrollTo", home_script)
        self.assertIsNone(app.load_more_script("likes"))

    def test_load_more_fetches_the_validated_next_api_page_without_dom_scrolling(self):
        app = load_module()
        capture_script = app.api_request_capture_script()
        harness = f"""
const captureScript = {json.dumps(capture_script)};
const posted = [];
const calls = [];
const pages = [
  {{ collection: [{{ permalink_url: 'https://soundcloud.com/a/one', title: 'One', duration: 1000, user: {{ username: 'A' }} }}], next_href: 'https://api-v2.soundcloud.com/stream?offset=10' }},
  {{ collection: [{{ permalink_url: 'https://soundcloud.com/b/two', title: 'Two', duration: 1000, user: {{ username: 'B' }} }}], next_href: null }}
];
global.location = {{ href: 'https://soundcloud.com/feed', hostname: 'soundcloud.com', pathname: '/feed' }};
global.window = global;
window.webkit = {{ messageHandlers: {{ omarchyTracks: {{ postMessage(value) {{ posted.push(JSON.parse(value)); }} }} }} }};
window.fetch = async function(input, init) {{
  calls.push(typeof input === 'string' ? input : input.url);
  const body = JSON.stringify(pages.shift());
  return new Response(body, {{ status: 200 }});
}};
global.XMLHttpRequest = function() {{}};
XMLHttpRequest.prototype.open = function() {{}};
XMLHttpRequest.prototype.setRequestHeader = function() {{}};
XMLHttpRequest.prototype.send = function() {{}};
XMLHttpRequest.prototype.addEventListener = function() {{}};
eval(captureScript);
(async () => {{
  await window.fetch(new Request('https://api-v2.soundcloud.com/stream?offset=0', {{
    headers: {{ authorization: 'OAuth private-test-value' }}
  }}));
  await new Promise(setImmediate);
  const started = window.__omarchyLoadMore('feed');
  await new Promise(setImmediate);
  await new Promise(setImmediate);
  const exhausted = window.__omarchyLoadMore('feed');
  process.stdout.write(JSON.stringify({{ started, exhausted, calls, posted, globals: Object.keys(window) }}));
}})().catch((error) => {{ console.error(error); process.exit(1); }});
"""
        completed = subprocess.run(
            ["node", "-e", harness],
            check=True,
            capture_output=True,
            text=True,
        )
        result = json.loads(completed.stdout)

        self.assertTrue(result["started"])
        self.assertEqual(result["calls"], [
            "https://api-v2.soundcloud.com/stream?offset=0",
            "https://api-v2.soundcloud.com/stream?offset=10",
        ])
        self.assertEqual([message["tracks"][0]["title"] for message in result["posted"]], ["One", "Two"])
        self.assertFalse(result["posted"][1]["hasMore"])
        self.assertEqual(result["exhausted"], {"started": False, "hasMore": False})
        self.assertNotIn("private-test-value", completed.stdout)

    def test_failed_load_more_emits_a_retryable_completion_event(self):
        app = load_module()
        capture_script = app.api_request_capture_script()
        harness = f"""
const posted = [];
let callCount = 0;
global.location = {{ href: 'https://soundcloud.com/feed' }};
global.window = global;
window.webkit = {{ messageHandlers: {{ omarchyTracks: {{ postMessage(value) {{ posted.push(JSON.parse(value)); }} }} }} }};
window.fetch = async function() {{
  callCount += 1;
  if (callCount > 1) return {{ ok: false, status: 503 }};
  const body = JSON.stringify({{
    collection: [{{ permalink_url: 'https://soundcloud.com/a/one', title: 'One', duration: 1000 }}],
    next_href: 'https://api-v2.soundcloud.com/stream?offset=10'
  }});
  return new Response(body, {{ status: 200 }});
}};
global.XMLHttpRequest = function() {{}};
XMLHttpRequest.prototype.open = function() {{}};
XMLHttpRequest.prototype.setRequestHeader = function() {{}};
XMLHttpRequest.prototype.send = function() {{}};
XMLHttpRequest.prototype.addEventListener = function() {{}};
eval({json.dumps(capture_script)});
(async () => {{
  await window.fetch(new Request('https://api-v2.soundcloud.com/stream?offset=0'));
  await new Promise(setImmediate);
  const started = window.__omarchyLoadMore('feed');
  await new Promise(setImmediate);
  await new Promise(setImmediate);
  const retried = window.__omarchyLoadMore('feed');
  await new Promise(setImmediate);
  await new Promise(setImmediate);
  process.stdout.write(JSON.stringify({{ started, retried, callCount, posted }}));
}})().catch((error) => {{ console.error(error); process.exit(1); }});
"""
        completed = subprocess.run(
            ["node", "-e", harness],
            check=True,
            capture_output=True,
            text=True,
        )
        result = json.loads(completed.stdout)

        self.assertEqual(result["started"], {"started": True, "hasMore": True})
        self.assertEqual(result["retried"], {"started": True, "hasMore": True})
        self.assertEqual(result["callCount"], 3)
        self.assertEqual(len(result["posted"]), 3)
        self.assertEqual(result["posted"][1]["tracks"], [])
        self.assertTrue(result["posted"][1]["hasMore"])
        self.assertEqual(result["posted"][1]["addedCount"], 0)
        self.assertEqual(result["posted"][1]["error"], "Could not load more tracks")

    def test_load_more_stops_before_requesting_a_cursor_cycle(self):
        app = load_module()
        capture_script = app.api_request_capture_script()
        harness = f"""
const calls = [];
const pages = [
  {{ collection: [{{ permalink_url: 'https://soundcloud.com/a/one', title: 'One', duration: 1 }}], next_href: 'https://api-v2.soundcloud.com/stream?offset=10' }},
  {{ collection: [{{ permalink_url: 'https://soundcloud.com/a/two', title: 'Two', duration: 1 }}], next_href: 'https://api-v2.soundcloud.com/stream?offset=0' }}
];
global.location = {{ href: 'https://soundcloud.com/feed' }};
global.window = global;
window.webkit = {{ messageHandlers: {{ omarchyTracks: {{ postMessage() {{}} }} }} }};
window.fetch = async function(input) {{
  calls.push(typeof input === 'string' ? input : input.url);
  const body = JSON.stringify(pages.shift());
  return new Response(body, {{ status: 200 }});
}};
global.XMLHttpRequest = function() {{}};
XMLHttpRequest.prototype.open = function() {{}};
XMLHttpRequest.prototype.setRequestHeader = function() {{}};
XMLHttpRequest.prototype.send = function() {{}};
XMLHttpRequest.prototype.addEventListener = function() {{}};
eval({json.dumps(capture_script)});
(async () => {{
  await window.fetch(new Request('https://api-v2.soundcloud.com/stream?offset=0'));
  await new Promise(setImmediate);
  window.__omarchyLoadMore('feed');
  await new Promise(setImmediate); await new Promise(setImmediate);
  const cycle = window.__omarchyLoadMore('feed');
  process.stdout.write(JSON.stringify({{ calls, cycle }}));
}})().catch((error) => {{ console.error(error); process.exit(1); }});
"""
        completed = subprocess.run(
            ["node", "-e", harness],
            check=True,
            capture_output=True,
            text=True,
        )
        result = json.loads(completed.stdout)

        self.assertEqual(result["calls"], [
            "https://api-v2.soundcloud.com/stream?offset=0",
            "https://api-v2.soundcloud.com/stream?offset=10",
        ])
        self.assertEqual(result["cycle"], {"started": False, "hasMore": False})

    def test_api_observation_script_exposes_only_bounded_resource_paths(self):
        app = load_module()

        script = app.api_observation_script()

        self.assertIn("api-v2.soundcloud.com", script)
        self.assertIn("candidate.pathname", script)
        self.assertNotIn("candidate.href", script)
        self.assertIn("slice(0, 32)", script)

    def test_api_request_capture_keeps_frontend_credentials_out_of_page_global_state(self):
        app = load_module()

        capture_script = app.api_request_capture_script()
        tracks_script = app.api_tracks_script("feed")

        self.assertIn("window.fetch", capture_script)
        self.assertIn("/stream", capture_script)
        self.assertNotIn("__omarchyApiRequests", capture_script)
        self.assertIn("const pagination = Object.create(null)", capture_script)
        self.assertIn("const privateHeaders = new Headers()", capture_script)
        self.assertIn("url.protocol !== 'https:'", capture_script)
        self.assertIn("url.username || url.password", capture_script)
        self.assertIn("const context = path ? requestContext(input, init) : null", capture_script)
        self.assertIn(
            "JSON.stringify({ key, source, tracks, reset, hasMore, addedCount })",
            capture_script,
        )
        self.assertNotIn("console.", capture_script)
        self.assertNotIn("fetch(", tracks_script)
        self.assertNotIn("performance.getEntriesByType", tracks_script)

    def test_private_transcoding_endpoints_reject_userinfo_and_nonstandard_ports(self):
        app = load_module()
        capture_script = app.api_request_capture_script()
        harness = f"""
const posted = [];
global.location = {{ href: 'https://soundcloud.com/feed', hostname: 'soundcloud.com', pathname: '/feed' }};
global.window = global;
window.webkit = {{ messageHandlers: {{ omarchyTracks: {{ postMessage(value) {{ posted.push(JSON.parse(value)); }} }} }} }};
const encode = (value) => new TextEncoder().encode(JSON.stringify(value));
const response = (value) => {{
  const bytes = encode(value); let sent = false; let cancelled = false;
  return {{ ok: true, headers: new Headers({{'content-length': String(bytes.length)}}), clone() {{ return response(value); }},
    body: {{ getReader() {{ return {{ async read() {{ if (sent) return {{done:true}}; sent=true; return {{done:false,value:bytes}}; }}, async cancel() {{ cancelled=true; }} }}; }} }} }};
}};
window.fetch = async () => response({{ collection: [
  {{kind:'track',id:1,title:'Userinfo',duration:1,permalink_url:'https://soundcloud.com/a/one',media:{{transcodings:[{{url:'https://user:pass@api-v2.soundcloud.com/media/one',format:{{protocol:'progressive',mime_type:'audio/mpeg'}}}}]}}}},
  {{kind:'track',id:2,title:'Port',duration:1,permalink_url:'https://soundcloud.com/a/two',media:{{transcodings:[{{url:'https://api-v2.soundcloud.com:8443/media/two',format:{{protocol:'progressive',mime_type:'audio/mpeg'}}}}]}}}}
], next_href:null}});
global.XMLHttpRequest = function() {{}};
XMLHttpRequest.prototype.open = function() {{}}; XMLHttpRequest.prototype.setRequestHeader = function() {{}};
XMLHttpRequest.prototype.send = function() {{}}; XMLHttpRequest.prototype.addEventListener = function() {{}};
eval({json.dumps(capture_script)});
(async () => {{
  await window.fetch(new Request('https://api-v2.soundcloud.com/stream', {{headers:{{authorization:'secret'}}}}));
  for (let i=0;i<5;i++) await new Promise(setImmediate);
  process.stdout.write(JSON.stringify(posted));
}})().catch((error) => {{ console.error(error); process.exit(1); }});
"""
        completed = subprocess.run(["node", "-e", harness], check=True, capture_output=True, text=True)
        tracks = json.loads(completed.stdout)[0]["tracks"]
        self.assertEqual([track.get("playbackId", "") for track in tracks], ["", ""])
        self.assertNotIn("secret", completed.stdout)

    def test_broker_response_reader_cancels_an_over_limit_stream(self):
        app = load_module()
        script = app.api_request_capture_script()
        harness = f"""
let cancelled = false; let reads = 0;
global.location = {{href:'https://soundcloud.com/feed',hostname:'soundcloud.com',pathname:'/feed'}};
global.window = global;
window.webkit = {{messageHandlers:{{omarchyTracks:{{postMessage(){{}}}},omarchyPlayback:{{postMessage(){{}}}}}}}};
const chunk = new Uint8Array(1024 * 1024);
const makeResponse = () => ({{ok:true,headers:new Headers(),clone(){{return makeResponse();}},body:{{getReader(){{return {{async read(){{reads++;return {{done:false,value:chunk}};}},async cancel(){{cancelled=true;}}}};}}}}}});
window.fetch = async () => makeResponse();
global.XMLHttpRequest=function(){{}}; XMLHttpRequest.prototype.open=function(){{}};
XMLHttpRequest.prototype.setRequestHeader=function(){{}}; XMLHttpRequest.prototype.send=function(){{}};
XMLHttpRequest.prototype.addEventListener=function(){{}};
eval({json.dumps(script)});
(async()=>{{await window.fetch('https://api-v2.soundcloud.com/stream'); for(let i=0;i<6;i++) await new Promise(setImmediate); process.stdout.write(JSON.stringify({{cancelled,reads}}));}})();
"""
        result = json.loads(subprocess.run(
            ["node", "-e", harness], check=True, capture_output=True, text=True
        ).stdout)
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["reads"], 3)

    def test_newer_home_request_wins_and_embedded_tracks_are_combined_with_expanded_ids(self):
        app = load_module()
        script = app.api_request_capture_script()
        harness = f"""
const posted=[]; let finishExpansion;
global.location={{href:'https://soundcloud.com/discover',hostname:'soundcloud.com',pathname:'/discover'}}; global.window=global;
window.webkit={{messageHandlers:{{omarchyTracks:{{postMessage(v){{posted.push(JSON.parse(v));}}}},omarchyPlayback:{{postMessage(){{}}}}}}}};
const resp=(value)=>{{const bytes=new TextEncoder().encode(JSON.stringify(value));return {{ok:true,headers:new Headers(),clone(){{return resp(value);}},body:{{getReader(){{let sent=false;return {{async read(){{if(sent)return {{done:true}};sent=true;return {{done:false,value:bytes}};}},async cancel(){{}}}};}}}}}};}};
const old={{collection:[{{kind:'track',id:1,title:'Embedded',duration:1,permalink_url:'https://soundcloud.com/a/embedded'}},{{items:{{collection:[{{tracks:[{{id:2}}]}}]}}}}],next_href:null}};
const newer={{collection:[{{kind:'track',id:3,title:'Newer',duration:1,permalink_url:'https://soundcloud.com/a/newer'}}],next_href:null}};
window.fetch=async(input)=>{{const url=typeof input==='string'?input:input.url;if(url.includes('/tracks?'))return new Promise(r=>{{finishExpansion=()=>r(resp([{{kind:'track',id:2,title:'Expanded',duration:1,permalink_url:'https://soundcloud.com/a/expanded'}}]));}});if(url.includes('old'))return resp(old);return resp(newer);}};
global.XMLHttpRequest=function(){{}}; XMLHttpRequest.prototype.open=function(){{}}; XMLHttpRequest.prototype.setRequestHeader=function(){{}}; XMLHttpRequest.prototype.send=function(){{}}; XMLHttpRequest.prototype.addEventListener=function(){{}};
eval({json.dumps(script)});
(async()=>{{await window.fetch('https://api-v2.soundcloud.com/mixed-selections?old=1');for(let i=0;i<3;i++)await new Promise(setImmediate);await window.fetch('https://api-v2.soundcloud.com/mixed-selections?new=1');for(let i=0;i<5;i++)await new Promise(setImmediate);finishExpansion();for(let i=0;i<8;i++)await new Promise(setImmediate);process.stdout.write(JSON.stringify(posted));}})();
"""
        posted = json.loads(subprocess.run(
            ["node", "-e", harness], check=True, capture_output=True, text=True
        ).stdout)
        self.assertEqual([[track["title"] for track in event["tracks"]] for event in posted], [["Newer"]])

    def test_superseded_home_expansion_cannot_replace_newer_playback_metadata(self):
        app = load_module()
        script = app.api_request_capture_script()
        harness = f"""
const posted=[]; const playback=[]; const mediaCalls=[]; let finishOldExpansion;
global.location={{href:'https://soundcloud.com/discover',hostname:'soundcloud.com',pathname:'/discover'}};
global.document={{querySelector(){{return null;}}}}; global.window=global;
window.webkit={{messageHandlers:{{omarchyTracks:{{postMessage(v){{posted.push(JSON.parse(v));}}}},omarchyPlayback:{{postMessage(v){{const {{streamUrl,...safe}}=JSON.parse(v);playback.push(safe);}}}}}}}};
const resp=(value)=>new Response(JSON.stringify(value),{{status:200}});
const track=(title,endpoint)=>({{kind:'track',id:7,urn:'soundcloud:tracks:7',title,duration:1,permalink_url:'https://soundcloud.com/a/'+title.toLowerCase(),media:{{transcodings:[{{url:'https://api-v2.soundcloud.com/media/'+endpoint,format:{{protocol:'progressive',mime_type:'audio/mpeg'}}}}]}}}});
const old={{collection:[{{items:{{collection:[{{tracks:[{{id:7}}]}}]}}}}],next_href:null}};
const newer={{collection:[track('New','new')],next_href:null}};
window.fetch=async(input)=>{{
  const url=typeof input==='string'?input:input.url;
  if(url.includes('/tracks?'))return new Promise(resolve=>{{finishOldExpansion=()=>resolve(resp([track('Old','old')]));}});
  if(url.includes('/media/')){{mediaCalls.push(new URL(url).pathname);return resp({{url:'https://cf-media.sndcdn.com/audio.mp3'}});}}
  return resp(url.includes('old=1')?old:newer);
}};
global.XMLHttpRequest=function(){{}}; XMLHttpRequest.prototype.open=function(){{}}; XMLHttpRequest.prototype.setRequestHeader=function(){{}}; XMLHttpRequest.prototype.send=function(){{}}; XMLHttpRequest.prototype.addEventListener=function(){{}};
eval({json.dumps(script)});
(async()=>{{
  await window.fetch('https://api-v2.soundcloud.com/mixed-selections?old=1');
  for(let i=0;i<3;i++)await new Promise(setImmediate);
  await window.fetch('https://api-v2.soundcloud.com/mixed-selections?new=1');
  for(let i=0;i<5;i++)await new Promise(setImmediate);
  finishOldExpansion();
  for(let i=0;i<8;i++)await new Promise(setImmediate);
  window.__omarchyPlayApiTrack('soundcloud:tracks:7',9);
  for(let i=0;i<8;i++)await new Promise(setImmediate);
  process.stdout.write(JSON.stringify({{posted,playback,mediaCalls}}));
}})().catch((error)=>{{console.error(error);process.exit(1);}});
"""
        result = json.loads(subprocess.run(
            ["node", "-e", harness], check=True, capture_output=True, text=True
        ).stdout)

        self.assertEqual([track["title"] for track in result["posted"][0]["tracks"]], ["New"])
        self.assertEqual([message["track"]["title"] for message in result["playback"]], ["New"])
        self.assertEqual(result["mediaCalls"], ["/media/new"])
        self.assertNotIn("Old", json.dumps(result))

    def test_cached_selection_waits_for_request_context(self):
        app = load_module()
        script = app.api_request_capture_script()
        harness = f"""
const playback=[]; const calls=[];
global.location={{href:'https://soundcloud.com/feed',hostname:'soundcloud.com',pathname:'/feed'}};global.document={{querySelector(){{return null;}}}};global.window=global;
window.webkit={{messageHandlers:{{omarchyTracks:{{postMessage(){{}}}},omarchyPlayback:{{postMessage(v){{playback.push(JSON.parse(v));}}}}}}}};
const resp=(v)=>{{const b=new TextEncoder().encode(JSON.stringify(v));return {{ok:true,headers:new Headers(),clone(){{return resp(v);}},body:{{getReader(){{let s=false;return {{async read(){{if(s)return {{done:true}};s=true;return {{done:false,value:b}};}},async cancel(){{}}}};}}}}}};}};
window.fetch=async(input)=>{{const u=typeof input==='string'?input:input.url;calls.push(u);if(u.includes('/tracks?'))return resp([{{kind:'track',id:9,title:'Cached',duration:1,permalink_url:'https://soundcloud.com/a/cached',media:{{transcodings:[{{url:'https://api-v2.soundcloud.com/media/cached',format:{{protocol:'progressive',mime_type:'audio/mpeg'}}}}]}}}}]);if(u.includes('/media/'))return resp({{url:'https://cf-media.sndcdn.com/cached.mp3?token=private'}});return resp({{collection:[],next_href:null}});}};
global.XMLHttpRequest=function(){{}};XMLHttpRequest.prototype.open=function(){{}};XMLHttpRequest.prototype.setRequestHeader=function(){{}};XMLHttpRequest.prototype.send=function(){{}};XMLHttpRequest.prototype.addEventListener=function(){{}};
eval({json.dumps(script)});
(async()=>{{const accepted=window.__omarchyPlayApiTrack('soundcloud:tracks:9',7);await new Promise(r=>setTimeout(r,20));await window.fetch('https://api-v2.soundcloud.com/stream?client_id=test');for(let i=0;i<12;i++)await new Promise(setImmediate);process.stdout.write(JSON.stringify({{accepted,calls,playback:playback.map(({{streamUrl,...x}})=>x)}}));}})();
"""
        result = json.loads(subprocess.run(
            ["node", "-e", harness], check=True, capture_output=True, text=True
        ).stdout)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["playback"][0]["requestId"], 7)
        self.assertNotIn("token=private", json.dumps(result))

    def test_detailed_format_labels_select_a_stream_the_player_can_decode(self):
        app = load_module()
        script = app.api_request_capture_script()
        harness = f"""
const playback=[]; const calls=[];
global.location={{href:'https://soundcloud.com/feed',hostname:'soundcloud.com',pathname:'/feed'}};global.document={{querySelector(){{return null;}}}};global.window=global;
window.webkit={{messageHandlers:{{omarchyTracks:{{postMessage(){{}}}},omarchyPlayback:{{postMessage(v){{playback.push(JSON.parse(v));}}}}}}}};
const resp=(v)=>{{const b=new TextEncoder().encode(JSON.stringify(v));return {{ok:true,headers:new Headers(),clone(){{return resp(v);}},body:{{getReader(){{let s=false;return {{async read(){{if(s)return {{done:true}};s=true;return {{done:false,value:b}};}},async cancel(){{}}}};}}}}}};}};
window.fetch=async(input)=>{{const u=typeof input==='string'?input:input.url;calls.push(u);if(u.includes('/tracks?'))return resp([{{kind:'track',id:9,title:'Cached',duration:1,permalink_url:'https://soundcloud.com/a/cached',media:{{transcodings:[{{url:'https://api-v2.soundcloud.com/media/opus',format:{{protocol:'hls',mime_type:'audio/ogg; codecs="opus"'}}}},{{url:'https://api-v2.soundcloud.com/media/aac',format:{{protocol:'hls',mime_type:'audio/mp4; codecs="mp4a.40.2"'}}}}]}}}}]);if(u.includes('/media/'))return resp({{url:'https://cf-media.sndcdn.com/cached.mp3?token=private'}});return resp({{collection:[],next_href:null}});}};
global.XMLHttpRequest=function(){{}};XMLHttpRequest.prototype.open=function(){{}};XMLHttpRequest.prototype.setRequestHeader=function(){{}};XMLHttpRequest.prototype.send=function(){{}};XMLHttpRequest.prototype.addEventListener=function(){{}};
eval({json.dumps(script)});
(async()=>{{const accepted=window.__omarchyPlayApiTrack('soundcloud:tracks:9',7);await new Promise(r=>setTimeout(r,20));await window.fetch('https://api-v2.soundcloud.com/stream?client_id=test');for(let i=0;i<12;i++)await new Promise(setImmediate);process.stdout.write(JSON.stringify({{accepted,calls,playback:playback.map(({{streamUrl,...x}})=>x)}}));}})();
"""
        result = json.loads(subprocess.run(
            ["node", "-e", harness], check=True, capture_output=True, text=True
        ).stdout)
        self.assertTrue(any("/media/aac" in call for call in result["calls"]))
        self.assertEqual(
            (result["playback"][0]["protocol"], result["playback"][0]["mimeType"]), ("hls", "audio/mp4"))

    def test_gst_selection_uses_a_fresh_pipeline_and_ignores_retired_bus_messages(self):
        app = load_module()
        class Bus:
            def __init__(self): self.handler = None; self.disconnected = False
            def add_signal_watch(self): pass
            def connect(self, _name, callback, pipeline, generation):
                self.handler = (callback, pipeline, generation); return 1
            def disconnect(self, _handler): self.disconnected = True
            def remove_signal_watch(self): pass
        class Pipeline:
            def __init__(self, name): self.name=name; self.bus=Bus(); self.states=[]
            def get_bus(self): return self.bus
            def get_by_name(self, _name): return mock.Mock()
            def set_state(self, state): self.states.append(state); return Gst.StateChangeReturn.SUCCESS
        class Gst:
            parse_launch=staticmethod(Pipeline)
            class State: NULL='null'; PLAYING='playing'; PAUSED='paused'
            class StateChangeReturn: FAILURE='failure'; SUCCESS='success'
            class MessageType: ERROR='error'; EOS='eos'; STATE_CHANGED='state'
            @staticmethod
            def init(_value): pass
        player = app.GstPlayback(Gst, lambda: None)
        self.assertTrue(player.hls_slots.acquire(blocking=False))
        self.assertTrue(player.hls_slots.acquire(blocking=False))
        self.assertFalse(player.hls_slots.acquire(blocking=False))
        player.hls_slots.release()
        player.hls_slots.release()
        player.begin({"title":"A"}); self.assertTrue(player.play("https://x", {"title":"A"}, "progressive", "audio/mpeg"))
        first = player.current
        player.begin({"title":"B"}); self.assertTrue(first.bus.disconnected)
        self.assertTrue(player.play("https://y", {"title":"B"}, "progressive", "audio/mpeg"))
        second = player.current
        self.assertIsNot(first, second)
        message = type("Message", (), {"type": Gst.MessageType.ERROR, "src": first})()
        player._message(None, message, first, player.generation - 1)
        self.assertIs(player.current, second)
        self.assertNotEqual(player.state, "error")

    def test_failed_gstreamer_pipelines_are_disconnected_and_set_to_null(self):
        app = load_module()

        class Bus:
            def __init__(self): self.disconnected = False; self.watch_removed = False
            def add_signal_watch(self): pass
            def connect(self, *_args): return 1
            def disconnect(self, _handler): self.disconnected = True
            def remove_signal_watch(self): self.watch_removed = True

        class Pipeline:
            def __init__(self): self.bus = Bus(); self.states = []; self.source = mock.Mock()
            def get_bus(self): return self.bus
            def get_by_name(self, _name): return self.source
            def set_property(self, *_args): pass
            def set_state(self, state):
                self.states.append(state)
                return Gst.StateChangeReturn.FAILURE if state == Gst.State.PLAYING else Gst.StateChangeReturn.SUCCESS

        made = []

        class Gst:
            class State: NULL = "null"; PLAYING = "playing"; PAUSED = "paused"
            class StateChangeReturn: FAILURE = "failure"; SUCCESS = "success"
            @staticmethod
            def init(_value): pass
            @staticmethod
            def parse_launch(_description):
                pipeline = Pipeline(); made.append(pipeline); return pipeline

        for protocol, mime_type in (("progressive", "audio/mpeg"), ("hls", "audio/mpeg")):
            with self.subTest(protocol=protocol):
                player = app.GstPlayback(Gst, lambda: None)
                self.assertFalse(player.play(
                    "https://example.invalid/audio", {"title": "Track"}, protocol, mime_type
                ))
                failed = made[-1]
                self.assertIsNone(player.current)
                self.assertTrue(failed.bus.disconnected)
                self.assertTrue(failed.bus.watch_removed)
                self.assertEqual(failed.states, [Gst.State.PLAYING, Gst.State.NULL])
                player.hls_executor.shutdown(wait=False, cancel_futures=True)

    def test_hls_fetch_has_deadline_cancellation_and_proxy_isolation(self):
        app = load_module()
        self.assertEqual(app.HLS_MAX_WORKERS, 2)
        self.assertIn("ProxyHandler({})", package_source())
        with self.assertRaises(TimeoutError):
            app.fetch_private_media(
                "https://cf-media.sndcdn.com/a", 10, deadline=time.monotonic() - 1
            )
        with self.assertRaises(app.concurrent.futures.CancelledError):
            app.fetch_private_media(
                "https://cf-media.sndcdn.com/a", 10, cancelled=lambda: True
            )

    def test_hls_fetch_enforces_deadline_during_slow_drip_reads(self):
        app = load_module()

        class SlowDripResponse:
            def __init__(self):
                self.headers = {}
                self.read_sizes = []
                self.read1_sizes = []

            def __enter__(self): return self
            def __exit__(self, *_args): pass
            def geturl(self): return "https://cf-media.sndcdn.com/slow"

            def read(self, size):
                self.read_sizes.append(size)
                time.sleep(0.2)
                return b"x"

            def read1(self, size):
                self.read1_sizes.append(size)
                time.sleep(0.01)
                return b"x"

        response = SlowDripResponse()
        deadline = time.monotonic() + 0.03
        started = time.monotonic()
        with mock.patch.object(app._media_opener, "open", return_value=response):
            with self.assertRaises(TimeoutError):
                app.fetch_private_media(
                    "https://cf-media.sndcdn.com/slow",
                    1024 * 1024,
                    deadline=deadline,
                )

        self.assertLess(time.monotonic() - started, 0.12)
        self.assertEqual(response.read_sizes, [])
        self.assertGreaterEqual(len(response.read1_sizes), 2)
        self.assertTrue(all(size <= 64 * 1024 for size in response.read1_sizes))

    def test_api_request_capture_pushes_the_frontends_completed_response(self):
        app = load_module()

        script = app.api_request_capture_script()

        self.assertIn("boundedText(response.clone(), 2 * 1024 * 1024)", script)
        self.assertIn("addEventListener('load'", script)
        self.assertIn("messageHandlers.omarchyTracks.postMessage", script)
        self.assertIn("await homeTracks(payload, context, stagedPlayback)", script)
        self.assertIn("reset", script)

    def test_home_mixed_selections_expand_playlist_track_ids_into_real_tracks(self):
        app = load_module()
        capture_script = app.api_request_capture_script()
        harness = f"""
const posted = [];
const calls = [];
global.location = {{ href: 'https://soundcloud.com/discover', hostname: 'soundcloud.com', pathname: '/discover' }};
global.window = global;
window.webkit = {{ messageHandlers: {{
  omarchyTracks: {{ postMessage(value) {{ posted.push(JSON.parse(value)); }} }},
  omarchyPlayback: {{ postMessage() {{}} }}
}} }};
window.fetch = async function(input, init) {{
  const url = typeof input === 'string' ? input : input.url;
  calls.push(url);
  const payload = url.includes('/tracks?') ? [
    {{ kind: 'track', id: 11, urn: 'soundcloud:tracks:11', permalink_url: 'https://soundcloud.com/a/one', title: 'One', duration: 1000, user: {{ username: 'A' }}, media: {{ transcodings: [{{ url: 'https://api-v2.soundcloud.com/media/one', format: {{ protocol: 'progressive', mime_type: 'audio/mpeg' }} }}] }} }},
    {{ kind: 'track', id: 22, urn: 'soundcloud:tracks:22', permalink_url: 'https://soundcloud.com/b/two', title: 'Two', duration: 2000, user: {{ username: 'B' }}, media: {{ transcodings: [{{ url: 'https://api-v2.soundcloud.com/media/two', format: {{ protocol: 'hls', mime_type: 'audio/mp4' }} }}] }} }}
  ] : {{ collection: [
    {{ kind: 'track', id: 33, urn: 'soundcloud:tracks:33', permalink_url: 'https://soundcloud.com/c/embedded', title: 'Embedded', duration: 3000, user: {{ username: 'C' }}, media: {{ transcodings: [{{ url: 'https://api-v2.soundcloud.com/media/embedded', format: {{ protocol: 'progressive', mime_type: 'audio/mpeg' }} }}] }} }},
    {{ kind: 'selection', items: {{ collection: [{{ kind: 'system-playlist', tracks: [{{ id: 11 }}, {{ id: 22 }}] }}] }} }}
  ], next_href: null }};
  const body = JSON.stringify(payload);
  return new Response(body, {{ status: 200 }});
}};
global.XMLHttpRequest = function() {{}};
XMLHttpRequest.prototype.open = function() {{}};
XMLHttpRequest.prototype.setRequestHeader = function() {{}};
XMLHttpRequest.prototype.send = function() {{}};
XMLHttpRequest.prototype.addEventListener = function() {{}};
eval({json.dumps(capture_script)});
(async () => {{
  await window.fetch(new Request('https://api-v2.soundcloud.com/mixed-selections?client_id=public-test', {{ headers: {{ authorization: 'OAuth private-test-value' }} }}));
  for (let index = 0; index < 6; index++) await new Promise(setImmediate);
  process.stdout.write(JSON.stringify({{ calls, posted }}));
}})().catch((error) => {{ console.error(error); process.exit(1); }});
"""
        completed = subprocess.run(
            ["node", "-e", harness],
            check=True,
            capture_output=True,
            text=True,
        )
        result = json.loads(completed.stdout)

        self.assertEqual(len(result["posted"]), 1)
        self.assertEqual(
            [track["title"] for track in result["posted"][0]["tracks"]],
            ["Embedded", "One", "Two"],
        )
        self.assertEqual(
            [track["playbackId"] for track in result["posted"][0]["tracks"]],
            ["soundcloud:tracks:33", "soundcloud:tracks:11", "soundcloud:tracks:22"],
        )
        self.assertIn("/tracks?", result["calls"][1])
        self.assertNotIn("private-test-value", completed.stdout)

    def test_playback_resolves_unknown_track_id_directly_without_dom_or_list_map(self):
        app = load_module()
        capture_script = app.api_request_capture_script()
        harness = f"""
const playback = [];
const calls = [];
global.location = {{ href: 'https://soundcloud.com/feed', hostname: 'soundcloud.com', pathname: '/feed' }};
global.document = {{ querySelector() {{ return null; }} }};
global.window = global;
window.webkit = {{ messageHandlers: {{
  omarchyTracks: {{ postMessage() {{}} }},
  omarchyPlayback: {{ postMessage(value) {{ playback.push(JSON.parse(value)); }} }}
}} }};
window.fetch = async function(input) {{
  const url = typeof input === 'string' ? input : input.url;
  calls.push(url);
  let payload;
  if (url.includes('/tracks?')) payload = [{{
    kind: 'track', id: 777, urn: 'soundcloud:tracks:777',
    permalink_url: 'https://soundcloud.com/a/direct', title: 'Direct', duration: 3000,
    user: {{ username: 'A' }}, media: {{ transcodings: [{{
      url: 'https://api-v2.soundcloud.com/media/direct',
      format: {{ protocol: 'progressive', mime_type: 'audio/mpeg' }}
    }}] }}
  }}];
  else if (url.includes('/media/direct')) payload = {{ url: 'https://cf-media.sndcdn.com/direct.mp3?token=private' }};
  else payload = {{ collection: [], next_href: null }};
  const body = JSON.stringify(payload);
  return new Response(body, {{ status: 200 }});
}};
global.XMLHttpRequest = function() {{}};
XMLHttpRequest.prototype.open = function() {{}};
XMLHttpRequest.prototype.setRequestHeader = function() {{}};
XMLHttpRequest.prototype.send = function() {{}};
XMLHttpRequest.prototype.addEventListener = function() {{}};
eval({json.dumps(capture_script)});
(async () => {{
  await window.fetch(new Request('https://api-v2.soundcloud.com/stream?client_id=public-test', {{ headers: {{ authorization: 'OAuth private-test-value' }} }}));
  await new Promise(setImmediate);
  const accepted = window.__omarchyPlayApiTrack('soundcloud:tracks:777', 42);
  for (let index = 0; index < 8; index++) await new Promise(setImmediate);
  const safePlayback = playback.map(({{ streamUrl, ...message }}) => message);
  process.stdout.write(JSON.stringify({{ accepted, calls, playback: safePlayback }}));
}})().catch((error) => {{ console.error(error); process.exit(1); }});
"""
        completed = subprocess.run(
            ["node", "-e", harness], check=True, capture_output=True, text=True
        )
        result = json.loads(completed.stdout)

        self.assertTrue(result["accepted"])
        self.assertIn("/tracks?", result["calls"][1])
        self.assertEqual(result["playback"][0]["track"]["playbackId"], "soundcloud:tracks:777")
        self.assertEqual(result["playback"][0]["requestId"], 42)
        self.assertTrue(result["playback"][0]["ok"])
        self.assertNotIn("private-test-value", completed.stdout)

    def test_playback_carries_the_real_waveform_from_soundcloud_only(self):
        app = load_module()
        capture_script = app.api_request_capture_script()

        def run(waveform_url, samples="[...Array(76).fill(140), ...Array(76).fill(35)]"):
            harness = f"""
const playback = [];
const calls = [];
global.location = {{ href: 'https://soundcloud.com/feed', hostname: 'soundcloud.com', pathname: '/feed' }};
global.document = {{ querySelector() {{ return null; }} }};
global.window = global;
window.webkit = {{ messageHandlers: {{
  omarchyTracks: {{ postMessage() {{}} }},
  omarchyPlayback: {{ postMessage(value) {{ playback.push(JSON.parse(value)); }} }}
}} }};
window.fetch = async function(input) {{
  const url = typeof input === 'string' ? input : input.url;
  calls.push(url);
  let payload;
  if (url.includes('/tracks?')) payload = [{{
    kind: 'track', id: 777, urn: 'soundcloud:tracks:777',
    permalink_url: 'https://soundcloud.com/a/direct', title: 'Direct', duration: 3000,
    waveform_url: {json.dumps(waveform_url)},
    user: {{ username: 'A' }}, media: {{ transcodings: [{{
      url: 'https://api-v2.soundcloud.com/media/direct',
      format: {{ protocol: 'progressive', mime_type: 'audio/mpeg' }}
    }}] }}
  }}];
  else if (url.includes('/media/direct')) payload = {{ url: 'https://cf-media.sndcdn.com/direct.mp3' }};
  else if (url.includes('_m.json')) payload = {{
    width: 152, height: 140, samples: {samples}
  }};
  else payload = {{ collection: [], next_href: null }};
  return new Response(JSON.stringify(payload), {{ status: 200 }});
}};
global.XMLHttpRequest = function() {{}};
XMLHttpRequest.prototype.open = function() {{}};
XMLHttpRequest.prototype.setRequestHeader = function() {{}};
XMLHttpRequest.prototype.send = function() {{}};
XMLHttpRequest.prototype.addEventListener = function() {{}};
eval({json.dumps(capture_script)});
(async () => {{
  await window.fetch(new Request('https://api-v2.soundcloud.com/stream?client_id=public-test'));
  await new Promise(setImmediate);
  window.__omarchyPlayApiTrack('soundcloud:tracks:777', 42);
  for (let index = 0; index < 12; index++) await new Promise(setImmediate);
  process.stdout.write(JSON.stringify({{ calls, playback: playback.map(({{ streamUrl, ...x }}) => x) }}));
}})().catch((error) => {{ console.error(error); process.exit(1); }});
"""
            completed = subprocess.run(
                ["node", "-e", harness], check=True, capture_output=True, text=True
            )
            return json.loads(completed.stdout)

        # SoundCloud's track JSON points at a PNG; the same path serves JSON samples.
        real = run("https://wave.sndcdn.com/AbC123_m.png")
        waveform = real["playback"][0]["waveform"]
        self.assertEqual(len(waveform), 76)
        self.assertEqual(waveform[0], 100)
        self.assertEqual(waveform[-1], 20)
        self.assertIn("https://wave.sndcdn.com/AbC123_m.json", real["calls"])

        # A dense mix (levels 72-100%) must still span the full height.
        dense = run(
            "https://wave.sndcdn.com/AbC123_m.json",
            "Array.from({ length: 76 }, (_, index) => 101 + (index % 2) * 39)",
        )["playback"][0]["waveform"]
        self.assertEqual((min(dense), max(dense)), (20, 100))

        # A near-constant signal is not amplified into noise.
        steady = run(
            "https://wave.sndcdn.com/AbC123_m.json",
            "Array.from({ length: 76 }, (_, index) => 138 + (index % 2) * 2)",
        )["playback"][0]["waveform"]
        self.assertGreater(min(steady), 95)

        foreign = run("https://attacker.example/AbC123_m.json")
        self.assertTrue(foreign["playback"][0]["ok"])
        self.assertEqual(foreign["playback"][0]["waveform"], [])
        self.assertFalse(any("attacker" in call for call in foreign["calls"]))

    def test_waveform_reaches_status_only_as_bounded_levels(self):
        app = load_module()
        self.assertEqual(app.validate_waveform([0, 50, 100]), [0, 50, 100])
        for invalid in ([101], [-1], [True], [1.5], ["9"], [0] * 201, "0,1", None):
            self.assertEqual(app.validate_waveform(invalid), [])

        player = object.__new__(app.GstPlayback)
        player.hls_demand = None
        player.active = True
        player.playing = True
        player.state = "playing"
        player.error = ""
        player.metadata = {"title": "T", "waveform": [10, 90]}
        player._query_time = lambda _method: 1.0
        validated = app.validate_status_payload({**player.status(), "loggedIn": True})
        self.assertEqual(validated["waveform"], [10, 90])

    def test_late_resolution_cannot_replace_a_newer_track_selection(self):
        app = load_module()
        capture_script = app.api_request_capture_script()
        harness = f"""
const playback = [];
let finishA;
global.location = {{ href: 'https://soundcloud.com/feed', hostname: 'soundcloud.com', pathname: '/feed' }};
global.document = {{ querySelector() {{ return null; }} }};
global.window = global;
window.webkit = {{ messageHandlers: {{
  omarchyTracks: {{ postMessage() {{}} }},
  omarchyPlayback: {{ postMessage(value) {{ playback.push(JSON.parse(value)); }} }}
}} }};
const response = (payload) => {{
  const body = JSON.stringify(payload);
  return new Response(body, {{ status: 200 }});
}};
const track = (id, name) => ({{
  kind: 'track', id, urn: 'soundcloud:tracks:' + id,
  permalink_url: 'https://soundcloud.com/a/' + name.toLowerCase(), title: name,
  duration: 1000, user: {{ username: 'A' }}, media: {{ transcodings: [{{
    url: 'https://api-v2.soundcloud.com/media/' + name.toLowerCase(),
    format: {{ protocol: 'progressive', mime_type: 'audio/mpeg' }}
  }}] }}
}});
window.fetch = async function(input) {{
  const url = typeof input === 'string' ? input : input.url;
  if (url.includes('/media/a')) return await new Promise((resolve) => {{
    finishA = () => resolve(response({{ url: 'https://cf-media.sndcdn.com/a.mp3?token=private' }}));
  }});
  if (url.includes('/media/b')) return response({{ url: 'https://cf-media.sndcdn.com/b.mp3?token=private' }});
  return response({{ collection: [track(1, 'A'), track(2, 'B')], next_href: null }});
}};
global.XMLHttpRequest = function() {{}};
XMLHttpRequest.prototype.open = function() {{}};
XMLHttpRequest.prototype.setRequestHeader = function() {{}};
XMLHttpRequest.prototype.send = function() {{}};
XMLHttpRequest.prototype.addEventListener = function() {{}};
eval({json.dumps(capture_script)});
(async () => {{
  await window.fetch(new Request('https://api-v2.soundcloud.com/stream?client_id=public-test'));
  await new Promise(setImmediate);
  window.__omarchyPlayApiTrack('soundcloud:tracks:1', 1);
  await new Promise(setImmediate);
  window.__omarchyPlayApiTrack('soundcloud:tracks:2', 2);
  for (let index = 0; index < 4; index++) await new Promise(setImmediate);
  finishA();
  for (let index = 0; index < 4; index++) await new Promise(setImmediate);
  process.stdout.write(JSON.stringify(playback.map(({{ streamUrl, ...message }}) => message)));
}})().catch((error) => {{ console.error(error); process.exit(1); }});
"""
        completed = subprocess.run(
            ["node", "-e", harness], check=True, capture_output=True, text=True
        )
        result = json.loads(completed.stdout)

        self.assertEqual([message["requestId"] for message in result], [2])
        self.assertEqual(result[0]["track"]["title"], "B")
        self.assertNotIn("token=private", completed.stdout)

    def test_injected_track_scripts_do_not_extract_or_replay_frontend_credentials(self):
        source = package_source()

        self.assertNotIn("def tracks_script", source)
        self.assertNotIn("__omarchyMetadataResources", source)
        self.assertNotIn("window.latestRequestContext", source)
        self.assertNotIn("api-v2.soundcloud.com/resolve", source)

    def test_track_metadata_counts_and_duration_are_bounded(self):
        app = load_module()
        payload = {
            "tracks": [{
                "playbackId": "soundcloud:tracks:123",
                "title": "Track",
                "artist": "Artist",
                "url": "https://soundcloud.com/artist/track",
                "artUrl": "",
                "playCount": 123456,
                "durationMs": 245000,
            }]
        }

        track = app.validate_tracks_payload(payload)["tracks"][0]

        self.assertEqual("soundcloud:tracks:123", track["playbackId"])
        self.assertEqual(123456, track["playCount"])
        self.assertEqual(245000, track["durationMs"])
        payload["tracks"][0]["playCount"] = "123456"
        payload["tracks"][0]["durationMs"] = -1
        track = app.validate_tracks_payload(payload)["tracks"][0]
        self.assertEqual(0, track["playCount"])
        self.assertEqual(0, track["durationMs"])

    def test_track_artwork_urls_are_validated_before_tokenization(self):
        app = load_module()
        payload = {
            "tracks": [{
                "title": "Track",
                "artist": "Artist",
                "url": "https://soundcloud.com/artist/track",
                "artUrl": "https://i1.sndcdn.com/artworks-test-t120x120.jpg",
            }]
        }
        validated = app.validate_tracks_payload(payload)

        self.assertEqual(validated["tracks"][0]["artUrl"], payload["tracks"][0]["artUrl"])
        payload["tracks"][0]["artUrl"] = "http://127.0.0.1/private.png"
        self.assertEqual(app.validate_tracks_payload(payload)["tracks"][0]["artUrl"], "")

    def test_track_artwork_is_rewritten_to_a_small_cdn_variant(self):
        app = load_module()

        self.assertEqual(
            app.normalize_list_artwork_url(
                "https://i1.sndcdn.com/artworks-example-t500x500.jpg"
            ),
            "https://i1.sndcdn.com/artworks-example-t120x120.jpg",
        )
        self.assertEqual(
            app.normalize_list_artwork_url("https://evil.example/art-large.jpg"),
            "",
        )

    def test_chunked_artwork_body_is_decoded_with_a_strict_size_limit(self):
        app = load_module()

        self.assertEqual(
            b"Wikipedia",
            app._decode_chunked_body(b"4\r\nWiki\r\n5\r\npedia\r\n0\r\n\r\n", 16),
        )
        self.assertIsNone(app._decode_chunked_body(b"11\r\ntoo-large-for-cap\r\n0\r\n\r\n", 8))
        self.assertIsNone(app._decode_chunked_body(b"4\r\nWiki", 16))

    def test_play_track_script_uses_only_stable_playback_id(self):
        app = load_module()

        script = app.play_track_script("soundcloud:tracks:123", 17)

        self.assertIn("soundcloud:tracks:123", script)
        self.assertIn("__omarchyPlayApiTrack(playbackId, 17)", script)
        self.assertIn("__omarchyPlayApiTrack", script)
        self.assertNotIn("document.querySelector", script)
        self.assertNotIn("button.click()", script)

    def test_play_track_script_rejects_invalid_playback_id(self):
        app = load_module()

        self.assertIsNone(app.play_track_script("https://soundcloud.com/artist/track", 1))
        self.assertIsNone(app.play_track_script("soundcloud:tracks:not-a-number", 1))
        self.assertIsNone(app.play_track_script("soundcloud:tracks:123", -1))

    def test_remote_payloads_are_schema_bounded_before_ipc(self):
        app = load_module()
        payload = {
            "title": "t" * 600,
            "artist": "artist",
            "playing": True,
            "loggedIn": True,
            "duration": 123,
            "position": 12,
            "url": "https://soundcloud.com/artist/track",
            "artUrl": "https://evil.example/image.png",
        }

        self.assertIsNone(app.validate_status_payload(payload))
        self.assertIsNone(app.validate_tracks_payload({"tracks": [{"title": "x" * 600}]}))

    def test_artwork_urls_are_restricted_to_soundcloud_cdn(self):
        app = load_module()

        self.assertTrue(app.is_allowed_artwork_uri("https://i1.sndcdn.com/artworks-test-t120x120.png"))
        self.assertFalse(app.is_allowed_artwork_uri("http://i1.sndcdn.com/image.png"))
        self.assertFalse(app.is_allowed_artwork_uri("https://127.0.0.1/image.png"))
        self.assertFalse(app.is_allowed_artwork_uri("file:///etc/passwd"))

    def test_artwork_cache_caps_pending_fetches(self):
        app = load_module()
        release = threading.Event()
        cache = app.ArtworkCache(maximum_entries=2, maximum_pending=3)
        try:
            with mock.patch(
                "soundcloud.artwork.fetch_artwork_data_url",
                side_effect=lambda _uri: release.wait(1) or "",
            ) as fetch:
                for index in range(20):
                    cache.get(f"https://i1.sndcdn.com/artworks-{index}.jpg", lambda: None)
                self.assertLessEqual(len(cache.inflight), 3)
                fetch.assert_called()
        finally:
            release.set()
            cache.close()


class FakeSoundCloudApi:
    def __init__(self, user_id=42, liked_ids=(7,), like_items=(), history_items=()):
        self.user_id = user_id
        self.liked_ids = list(liked_ids)
        self.like_items = list(like_items)
        self.history_items = list(history_items)
        self.calls = []
        self.fail_writes = False

    def __call__(self, method, path, token, maximum=0):
        self.calls.append((method, path, token))
        if method == "GET" and path == "/me":
            return {"id": self.user_id}
        if method == "GET" and path.startswith("/me/track_likes/ids"):
            offset = int(path.partition("offset=")[2] or 0)
            page = self.liked_ids[offset:offset + 2]
            next_href = (
                f"https://api-v2.soundcloud.com/me/track_likes/ids?limit=2&offset={offset + 2}"
                if offset + 2 < len(self.liked_ids) else None
            )
            return {"collection": page, "next_href": next_href}
        if method == "GET" and path.startswith(f"/users/{self.user_id}/track_likes?"):
            offset = int(path.partition("offset=")[2] or 0)
            page = self.like_items[offset:offset + 2]
            next_href = (
                f"https://api-v2.soundcloud.com/users/{self.user_id}/track_likes?limit=2&offset={offset + 2}"
                if offset + 2 < len(self.like_items) else None
            )
            return {"collection": page, "next_href": next_href}
        if method == "GET" and path.startswith("/me/play-history/tracks?"):
            offset = int(path.partition("offset=")[2] or 0)
            page = self.history_items[offset:offset + 2]
            next_href = (
                f"https://api-v2.soundcloud.com/me/play-history/tracks?limit=2&offset={offset + 2}"
                if offset + 2 < len(self.history_items) else None
            )
            return {"collection": page, "next_href": next_href}
        raise AssertionError(f"unexpected API read {method} {path}")

    def write(self, user_id, track_id, liked, token):
        self.calls.append(("PUT" if liked else "DELETE", f"/users/{user_id}/track_likes/{track_id}", token))
        if self.fail_writes:
            raise OSError("like request failed with HTTP 403")


def like_item(track_id, **overrides):
    track = {
        "id": track_id,
        "title": f"Song {track_id}",
        "duration": 180000,
        "permalink_url": f"https://soundcloud.com/artist/song-{track_id}",
        "artwork_url": "https://i1.sndcdn.com/artworks-abc-large.jpg",
        "playback_count": 12,
        "user": {"username": "Artist"},
    }
    track.update(overrides)
    return {"kind": "like", "created_at": "2026-10-01T00:00:00Z", "track": track}


class LikedTracksTest(unittest.TestCase):
    def test_like_entries_become_playable_track_rows(self):
        app = load_module()

        row = app.track_from_entry(like_item(123))

        self.assertEqual(row, {
            "playbackId": "soundcloud:tracks:123",
            "title": "Song 123",
            "artist": "Artist",
            "url": "https://soundcloud.com/artist/song-123",
            "artUrl": "https://i1.sndcdn.com/artworks-abc-large.jpg",
            "playCount": 12,
            "durationMs": 180000,
        })
        # The row must survive the same validation the Home and Feed lists get.
        self.assertEqual(len(app.validate_tracks_payload({"tracks": [row]})["tracks"]), 1)

    def test_like_rows_fall_back_to_the_uploader_avatar_and_publisher_artist(self):
        app = load_module()
        item = like_item(5, artwork_url=None, user={"avatar_url": "https://i1.sndcdn.com/avatar.jpg"},
                         publisher_metadata={"artist": "Credited"})

        row = app.track_from_entry(item)

        self.assertEqual(row["artUrl"], "https://i1.sndcdn.com/avatar.jpg")
        self.assertEqual(row["artist"], "Credited")

    def test_unusable_like_entries_are_skipped(self):
        app = load_module()

        self.assertIsNone(app.track_from_entry(None))
        self.assertIsNone(app.track_from_entry({"kind": "like", "track": None}))
        self.assertIsNone(app.track_from_entry(like_item(0)))
        self.assertIsNone(app.track_from_entry(like_item(True)))
        self.assertIsNone(app.track_from_entry(like_item(7, title="  ")))
        self.assertIsNone(app.track_from_entry(like_item(7, duration=None)))
        self.assertIsNone(app.track_from_entry(like_item(7, permalink_url="")))

    def test_oversized_like_fields_are_truncated_instead_of_rejecting_the_page(self):
        app = load_module()

        row = app.track_from_entry(like_item(9, title="t" * 2000, user={"username": "a" * 2000}))

        self.assertEqual(len(row["title"]), 512)
        self.assertEqual(len(row["artist"]), 256)
        self.assertEqual(len(app.validate_tracks_payload({"tracks": [row]})["tracks"]), 1)

    def test_long_multibyte_names_are_cut_to_the_byte_limits(self):
        app = load_module()

        row = app.track_from_entry(like_item(9, title="夜" * 300, user={"username": "\U0001f3b5" * 200}))

        self.assertEqual(row["title"], "夜" * (app.MAX_TITLE_BYTES // 3))
        self.assertEqual(row["artist"], "\U0001f3b5" * (app.MAX_ARTIST_BYTES // 4))

    def test_an_entry_the_track_list_would_reject_is_skipped_on_its_own(self):
        app = load_module()
        elsewhere = like_item(1, permalink_url="https://evil.example/song")
        api = FakeSoundCloudApi(like_items=[elsewhere, like_item(2)])

        tracks, _cursor = app.TrackLikes(lambda: "token", api.write, request=api).tracks_page("likes")

        self.assertEqual([t["playbackId"] for t in tracks], ["soundcloud:tracks:2"])

    def test_liked_tracks_load_newest_first_page_by_page(self):
        app = load_module()
        api = FakeSoundCloudApi(user_id=42, like_items=[like_item(n) for n in (1, 2, 3)])
        likes = app.TrackLikes(lambda: "token", api.write, request=api)

        first, cursor = likes.tracks_page("likes")
        second, last = likes.tracks_page("likes", cursor)

        self.assertEqual([t["playbackId"] for t in first], ["soundcloud:tracks:1", "soundcloud:tracks:2"])
        self.assertEqual([t["playbackId"] for t in second], ["soundcloud:tracks:3"])
        self.assertIsNone(last)
        self.assertEqual(
            [path for _method, path, _token in api.calls if "track_likes" in path],
            [
                "/users/42/track_likes?limit=24",
                "/users/42/track_likes?limit=2&offset=2",
            ],
        )

    def test_liked_tracks_do_not_load_every_liked_id_first(self):
        app = load_module()
        api = FakeSoundCloudApi(like_items=[like_item(1)])
        likes = app.TrackLikes(lambda: "token", api.write, request=api)

        likes.tracks_page("likes")

        self.assertFalse(any("track_likes/ids" in path for _method, path, _token in api.calls))

    def test_track_lists_do_not_wait_for_the_liked_id_download(self):
        app = load_module()
        api = FakeSoundCloudApi(like_items=[like_item(1)])
        likes = app.TrackLikes(lambda: "token", api.write, request=api)
        pages = []
        reader = threading.Thread(target=lambda: pages.append(likes.tracks_page("likes")), daemon=True)

        with likes.lock:
            reader.start()
            reader.join(5)
            self.assertEqual(len(pages), 1)

    def test_liked_tracks_skip_unusable_entries_but_keep_paging(self):
        app = load_module()
        api = FakeSoundCloudApi(like_items=[{"kind": "like", "track": None}, like_item(2), like_item(3)])
        likes = app.TrackLikes(lambda: "token", api.write, request=api)

        tracks, cursor = likes.tracks_page("likes")
        next_tracks, _cursor = likes.tracks_page("likes", cursor)

        self.assertEqual([t["playbackId"] for t in tracks], ["soundcloud:tracks:2"])
        self.assertEqual([t["playbackId"] for t in next_tracks], ["soundcloud:tracks:3"])

    def test_liked_tracks_never_follow_a_cursor_off_soundcloud_or_to_another_path(self):
        app = load_module()
        for next_href in (
            "https://evil.example/users/1/track_likes?offset=2",
            "http://api-v2.soundcloud.com/users/1/track_likes?offset=2",
            "https://api-v2.soundcloud.com/users/2/track_likes?offset=2",
            "https://api-v2.soundcloud.com/me/track_likes/ids?offset=2",
            None,
        ):
            def request(method, path, token, maximum=0, next_href=next_href):
                if path == "/me":
                    return {"id": 1}
                return {"collection": [like_item(3)], "next_href": next_href}

            likes = app.TrackLikes(lambda: "token", None, request=request)

            _tracks, cursor = likes.tracks_page("likes")

            self.assertIsNone(cursor, next_href)

    def test_signed_out_liked_tracks_never_call_the_api(self):
        app = load_module()
        api = FakeSoundCloudApi(like_items=[like_item(1)])
        likes = app.TrackLikes(lambda: None, api.write, request=api)

        with self.assertRaises(PermissionError):
            likes.tracks_page("likes")

        self.assertEqual(api.calls, [])

    def test_invalid_likes_response_is_an_error(self):
        app = load_module()

        def request(method, path, token, maximum=0):
            return {"id": 1} if path == "/me" else {"collection": "nope"}

        likes = app.TrackLikes(lambda: "token", None, request=request)

        with self.assertRaises(ValueError):
            likes.tracks_page("likes")

    def test_play_history_entries_load_like_liked_tracks(self):
        app = load_module()
        entries = [{"played_at": 1, "track_id": n, "track": like_item(n)["track"]} for n in (1, 2, 3)]
        api = FakeSoundCloudApi(history_items=entries)
        likes = app.TrackLikes(lambda: "token", api.write, request=api)

        first, cursor = likes.tracks_page("history")
        second, last = likes.tracks_page("history", cursor)

        self.assertEqual([t["playbackId"] for t in first], ["soundcloud:tracks:1", "soundcloud:tracks:2"])
        self.assertEqual([t["playbackId"] for t in second], ["soundcloud:tracks:3"])
        self.assertIsNone(last)
        self.assertEqual(
            [path for _method, path, _token in api.calls if "play-history" in path],
            ["/me/play-history/tracks?limit=24", "/me/play-history/tracks?limit=2&offset=2"],
        )

    def test_history_never_follows_a_cursor_to_the_likes_path_or_off_soundcloud(self):
        app = load_module()
        for next_href in (
            "https://api-v2.soundcloud.com/users/1/track_likes?offset=2",
            "https://evil.example/me/play-history/tracks?offset=2",
        ):
            def request(method, path, token, maximum=0, next_href=next_href):
                if path == "/me":
                    return {"id": 1}
                return {"collection": [like_item(3)], "next_href": next_href}

            _tracks, cursor = app.TrackLikes(lambda: "token", None, request=request).tracks_page("history")

            self.assertIsNone(cursor, next_href)

    def test_account_list_commands_accept_only_known_sources(self):
        app = load_module()

        self.assertEqual(app.api_list_source_from_command("tracks:likes", "tracks:"), "likes")
        self.assertEqual(app.api_list_source_from_command("tracks:history", "tracks:"), "history")
        self.assertEqual(app.api_list_source_from_command("load-more:history", "load-more:"), "history")
        self.assertIsNone(app.api_list_source_from_command("tracks:feed", "tracks:"))
        self.assertIsNone(app.api_list_source_from_command("load-more:likes", "tracks:"))
        self.assertIsNone(app.api_list_source_from_command("tracks:../me", "tracks:"))
        self.assertIsNone(app.api_list_source_from_command("likes", "tracks:"))

    def test_likes_survive_a_restart_through_the_track_cache(self):
        app = load_module()
        row = app.track_from_entry(like_item(4))

        cache = app.sanitize_track_cache({"likes": [row], "history": [row], "home": []})

        self.assertEqual(cache, {"likes": [row], "history": [row]})


class AccountTrackListsTest(unittest.TestCase):
    def setUp(self):
        self.app = load_module()
        self.now = 1000.0
        self.token = "token-a"
        self.cache = {}
        self.published = []
        self.workers = []
        self.answers = {}
        self.lists = self.app.AccountTrackLists(
            lambda: self.token,
            self.fetch_page,
            self.cache,
            lambda *update: self.published.append(update),
            lambda callback, *args: callback(*args),
            spawn=self.workers.append,
            clock=lambda: self.now,
        )

    def fetch_page(self, _source, cursor):
        answer = self.answers[cursor]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def rows(self, *track_ids):
        return [self.app.track_from_entry(like_item(track_id)) for track_id in track_ids]

    def finish_loading(self):
        while self.workers:
            self.workers.pop(0)()

    def test_an_empty_list_stops_loading_once_soundcloud_has_answered(self):
        self.answers[None] = ([], None)

        self.assertEqual(self.lists.open("likes"), ([], True))
        self.finish_loading()

        self.assertEqual(self.lists.open("likes"), ([], False))

    def test_removing_the_last_like_empties_the_cached_list(self):
        self.cache["likes"] = self.rows(1)
        self.answers[None] = ([], None)

        self.lists.open("likes")
        self.finish_loading()

        self.assertEqual(self.lists.open("likes"), ([], False))

    def test_a_recent_list_is_reused_and_an_old_one_is_refreshed(self):
        self.answers[None] = (self.rows(1), None)
        self.lists.open("likes")
        self.finish_loading()

        self.now += self.app.API_LIST_REFRESH_SECONDS
        self.lists.open("likes")
        self.assertEqual(self.workers, [])

        self.now += 1
        self.assertEqual(self.lists.open("likes"), (self.rows(1), False))
        self.assertEqual(len(self.workers), 1)

    def test_a_like_changed_while_the_list_loads_still_refreshes_it_next_time(self):
        self.answers[None] = (self.rows(1), None)
        self.lists.open("likes")
        self.now += 1
        self.lists.mark_outdated("likes")
        self.now += 1
        self.finish_loading()

        self.lists.open("likes")

        self.assertEqual(len(self.workers), 1)

    def test_loading_more_pages_does_not_postpone_the_refresh(self):
        self.answers = {None: (self.rows(1), "next"), "next": (self.rows(2), None)}
        self.lists.open("likes")
        self.finish_loading()
        self.now += self.app.API_LIST_REFRESH_SECONDS
        self.lists.load_more("likes")
        self.finish_loading()
        self.now += 1

        self.lists.open("likes")

        self.assertEqual(len(self.workers), 1)

    def test_next_pages_are_appended_until_the_last_one(self):
        self.answers = {None: (self.rows(1), "next"), "next": (self.rows(2), None)}
        self.lists.open("history")
        self.finish_loading()

        self.assertEqual(self.lists.load_more("history"), (True, True))
        self.finish_loading()

        self.assertEqual(self.cache["history"], self.rows(1, 2))
        self.assertEqual(self.published[-1], ("history", self.rows(1, 2), False, False, 1, ""))
        self.assertEqual(self.lists.load_more("history"), (False, False))

    def test_pages_without_new_tracks_are_skipped_to_reach_older_ones(self):
        self.answers = {
            None: ([], "repeats"),
            "repeats": (self.rows(1), "same-again"),
            "same-again": (self.rows(1), "older"),
            "older": (self.rows(2), None),
        }
        self.lists.open("history")
        self.finish_loading()
        self.assertEqual(self.cache["history"], self.rows(1))

        self.lists.load_more("history")
        self.finish_loading()

        self.assertEqual(self.cache["history"], self.rows(1, 2))

    def test_a_cursor_that_loops_without_new_tracks_ends_the_list(self):
        self.answers = {None: (self.rows(1), "loop"), "loop": (self.rows(1), "loop")}
        self.lists.open("history")
        self.finish_loading()
        self.lists.load_more("history")

        for _page in range(self.lists.MAX_PAGES_WITHOUT_NEW_TRACKS):
            self.workers.pop(0)()

        self.assertEqual(self.workers, [])
        self.assertEqual(self.published[-1], ("history", self.rows(1), False, False, 0, ""))

    def test_a_failed_page_keeps_the_list_and_can_be_retried(self):
        self.answers = {None: (self.rows(1), "next"), "next": OSError("offline")}
        self.lists.open("likes")
        self.finish_loading()
        self.lists.load_more("likes")
        self.finish_loading()

        self.assertEqual(self.published[-1], ("likes", self.rows(1), False, True, 0, "Could not load your likes"))
        self.assertEqual(self.lists.load_more("likes"), (True, True))

    def test_another_account_never_sees_the_previous_accounts_lists(self):
        self.answers[None] = (self.rows(1), "account-a-cursor")
        self.lists.open("likes")
        self.lists.open("history")
        likes_worker, slow_history_worker = self.workers
        self.workers.clear()
        likes_worker()

        self.token = "token-b"

        self.assertEqual(self.lists.load_more("likes"), (False, False))
        self.assertEqual(self.published[-2:], [
            ("likes", [], True, False, 0, ""),
            ("history", [], True, False, 0, ""),
        ])
        self.assertEqual(self.lists.open("likes"), ([], True))
        self.published.clear()
        slow_history_worker()
        self.assertEqual(self.published, [])
        self.assertNotIn("history", self.cache)

    def test_the_cache_from_before_a_restart_is_shown_while_it_refreshes(self):
        self.cache["likes"] = self.rows(1)

        self.assertEqual(self.lists.open("likes"), (self.rows(1), False))
        self.assertEqual(len(self.workers), 1)


class PlaybackTracksTest(unittest.TestCase):
    def test_every_track_stays_playable_when_all_lists_are_full(self):
        app = load_module()
        remembered = {}
        lists = [
            [{"playbackId": f"soundcloud:tracks:{index * 1000 + number}"} for number in range(1, app.MAX_TRACKS + 1)]
            for index in range(len(app.TRACK_SOURCES))
        ]

        for tracks in lists:
            app.remember_playback_tracks(remembered, tracks)

        for tracks in lists:
            for track in tracks:
                self.assertIn(track["playbackId"], remembered)

    def test_the_tracks_seen_longest_ago_are_forgotten_first(self):
        app = load_module()
        remembered = {}
        capacity = app.MAX_LISTED_TRACKS
        rows = [{"playbackId": f"soundcloud:tracks:{number}"} for number in range(1, capacity + 2)]

        app.remember_playback_tracks(remembered, rows[:-1])
        app.remember_playback_tracks(remembered, rows[:1])
        app.remember_playback_tracks(remembered, rows[-1:])

        self.assertIn("soundcloud:tracks:1", remembered)
        self.assertNotIn("soundcloud:tracks:2", remembered)


class TrackLikesTest(unittest.TestCase):
    def test_like_command_accepts_only_stable_soundcloud_track_ids(self):
        app = load_module()

        self.assertEqual(
            app.track_like_from_command("like:soundcloud:tracks:123"),
            ("soundcloud:tracks:123", True),
        )
        self.assertEqual(
            app.track_like_from_command("unlike:soundcloud:tracks:123"),
            ("soundcloud:tracks:123", False),
        )
        self.assertIsNone(app.track_like_from_command("like:soundcloud:tracks:0"))
        self.assertIsNone(app.track_like_from_command("like:soundcloud:users:123"))
        self.assertIsNone(app.track_like_from_command("like:soundcloud:tracks:1/../../me"))

    def test_session_token_comes_only_from_the_soundcloud_oauth_cookie(self):
        app = load_module()
        cookie = {"name": "oauth_token", "value": "2-1-abc", "domain": "soundcloud.com", "path": "/"}

        self.assertEqual(app.oauth_token_from_cookies([cookie]), "2-1-abc")
        self.assertIsNone(app.oauth_token_from_cookies([{**cookie, "domain": "api-auth.soundcloud.com"}]))
        self.assertIsNone(app.oauth_token_from_cookies([{**cookie, "name": "connect_session"}]))
        # Current SoundCloud tokens are far longer than the original 512 character cap.
        long_token = "2-" + "a" * 850
        self.assertEqual(app.oauth_token_from_cookies([{**cookie, "value": long_token}]), long_token)
        self.assertIsNone(app.oauth_token_from_cookies([{**cookie, "value": "a" * 2049}]))
        # A header-injecting value must never reach the Authorization header.
        self.assertIsNone(app.oauth_token_from_cookies([{**cookie, "value": "abc\r\nX-Evil: 1"}]))

    def test_liking_writes_to_the_signed_in_users_likes_and_updates_state(self):
        app = load_module()
        api = FakeSoundCloudApi(user_id=42, liked_ids=[7])
        likes = app.TrackLikes(lambda: "token", api.write, request=api)

        likes.set_liked(99, True)

        self.assertIn(("PUT", "/users/42/track_likes/99", "token"), api.calls)
        self.assertTrue(likes.is_liked(99))
        self.assertTrue(likes.is_liked(7))

        likes.set_liked(7, False)

        self.assertIn(("DELETE", "/users/42/track_likes/7", "token"), api.calls)
        self.assertFalse(likes.is_liked(7))

    def test_likes_beyond_the_first_page_show_as_liked(self):
        app = load_module()
        api = FakeSoundCloudApi(liked_ids=[1, 2, 3, 4, 5])
        likes = app.TrackLikes(lambda: "token", api.write, request=api, spawn=lambda target: target())

        likes.load_in_background(lambda: None)

        self.assertTrue(likes.is_liked(5))
        self.assertFalse(likes.is_liked(6))

    def test_likes_paging_never_follows_a_cursor_off_soundcloud(self):
        app = load_module()
        calls = []

        def request(method, path, token, maximum=0):
            calls.append(path)
            if path == "/me":
                return {"id": 1}
            return {"collection": [7], "next_href": "https://evil.example/me/track_likes/ids?offset=1"}

        likes = app.TrackLikes(lambda: "token", None, request=request, spawn=lambda target: target())
        likes.load_in_background(lambda: None)

        self.assertEqual(len(calls), 2)
        self.assertTrue(likes.is_liked(7))

    def test_failed_write_keeps_the_previous_liked_state(self):
        app = load_module()
        api = FakeSoundCloudApi(liked_ids=[7])
        likes = app.TrackLikes(lambda: "token", api.write, request=api)
        api.fail_writes = True

        with self.assertRaises(OSError):
            likes.set_liked(7, False)

        self.assertTrue(likes.is_liked(7))

    def test_likes_are_unknown_until_loaded_and_signed_out_never_calls_the_api(self):
        app = load_module()
        api = FakeSoundCloudApi()
        likes = app.TrackLikes(lambda: None, api.write, request=api, spawn=lambda target: target())

        self.assertIsNone(likes.is_liked(7))
        with self.assertRaises(PermissionError):
            likes.set_liked(7, True)
        likes.load_in_background(lambda: None)

        self.assertEqual(api.calls, [])
        self.assertIsNone(likes.is_liked(7))

    def test_background_load_retries_are_throttled(self):
        app = load_module()
        api = FakeSoundCloudApi()
        api.user_id = 0  # invalid account response
        likes = app.TrackLikes(lambda: "token", api.write, request=api, spawn=lambda target: target())

        likes.load_in_background(lambda: None)
        likes.load_in_background(lambda: None)

        self.assertEqual(len(api.calls), 1)

    def test_switching_accounts_drops_the_previous_accounts_likes(self):
        app = load_module()
        api = FakeSoundCloudApi(user_id=1, liked_ids=[7])
        token = ["first"]
        likes = app.TrackLikes(lambda: token[0], api.write, request=api)
        likes.set_liked(8, True)

        token[0] = "second"
        api.user_id, api.liked_ids = 2, []
        likes.set_liked(9, True)

        self.assertIn(("PUT", "/users/2/track_likes/9", "second"), api.calls)
        self.assertFalse(likes.is_liked(7))

    def run_like_function(self, responses, method="PUT"):
        app = load_module()
        harness = f"""
const responses = {json.dumps(responses)};
const requests = [];
global.fetch = async (url, init) => {{
  requests.push({{ url, method: init.method, auth: init.headers.Authorization }});
  const next = responses.shift();
  return new Response(next.body, {{ status: next.status }});
}};
(async () => {{
  const outcomes = [];
  for (let index = 0; index < {len(responses)}; index++) {{
    outcomes.push(await (async (userId, trackId, method, token) => {{
      {app.LIKE_TRACK_FUNCTION}
    }})(42, 99, {json.dumps(method)}, 'token'));
  }}
  process.stdout.write(JSON.stringify({{ outcomes, requests }}));
}})().catch((error) => {{ console.error(error); process.exit(1); }});
"""
        completed = subprocess.run(["node", "-e", harness], check=True, capture_output=True, text=True)
        return json.loads(completed.stdout)

    def test_page_like_reports_a_captcha_so_the_user_can_be_sent_to_solve_it(self):
        captcha = json.dumps({"url": "https://geo.captcha-delivery.com/captcha/?cid=x"})
        lookalike = json.dumps({"url": "https://geo.captcha-delivery.com.example.org/captcha/"})

        result = self.run_like_function([
            {"status": 200, "body": ""},
            {"status": 403, "body": captcha},
            {"status": 403, "body": lookalike},
            {"status": 403, "body": "{}"},
            {"status": 500, "body": captcha},
        ])

        self.assertEqual(result["outcomes"], ["ok", "bot-check", "failed", "failed", "failed"])
        self.assertEqual(result["requests"][0], {
            "url": "https://api-v2.soundcloud.com/users/42/track_likes/99",
            "method": "PUT",
            "auth": "OAuth token",
        })

    def test_page_like_refuses_methods_other_than_like_and_unlike(self):
        result = self.run_like_function([{"status": 200, "body": ""}], method="POST")

        self.assertEqual(result["outcomes"], ["failed"])
        self.assertEqual(result["requests"], [])

    def test_api_requests_go_only_to_soundcloud_without_proxies_or_redirects(self):
        app = load_module()
        seen = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _size):
                return b'{"id": 1}'

        def fake_open(request, timeout):
            seen.append(request)
            return Response()

        with mock.patch.object(app._api_opener, "open", side_effect=fake_open):
            self.assertEqual(app.soundcloud_api_request("GET", "/me", "token"), {"id": 1})
            with self.assertRaises(ValueError):
                app.soundcloud_api_request("GET", "@evil.example/me", "token")

        with mock.patch.object(app._api_opener, "open", side_effect=http.client.IncompleteRead(b"")):
            with self.assertRaises(OSError):
                app.soundcloud_api_request("GET", "/me", "token")

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].full_url, "https://api-v2.soundcloud.com/me")
        self.assertEqual(seen[0].get_header("Authorization"), "OAuth token")
        handler_types = {type(handler) for handler in app._api_opener.handlers}
        self.assertIn(app._NoMediaRedirect, handler_types)


class CheckResultTest(unittest.TestCase):
    def test_dependency_check_is_machine_readable(self):
        app = load_module()

        result = app.dependency_check()

        self.assertEqual(result["python_gobject"], True)
        self.assertEqual(result["gtk"], "3.0")
        self.assertEqual(result["webkit2"], "4.1")
        self.assertEqual(result["gstreamer_autoaudiosink"], True)
        self.assertEqual(result["gstreamer_aac_decoder"], True)
        self.assertEqual(result["gstreamer_playback_elements"], True)
        self.assertIn("ok", result)

    def test_missing_gstreamer_elements_name_every_package_to_install(self):
        app = load_module()
        stock_omarchy = {"appsrc", "audioconvert", "audioresample"}

        packages = app.missing_gstreamer_packages(lambda name: name in stock_omarchy)

        self.assertEqual(packages, ["gst-plugins-good", "gst-libav"])

    def test_missing_aac_decoder_alone_names_only_gst_libav(self):
        app = load_module()

        packages = app.missing_gstreamer_packages(lambda name: name != "avdec_aac")

        self.assertEqual(packages, ["gst-libav"])

    def test_install_hint_is_a_command_the_user_can_run(self):
        app = load_module()

        hint = app.install_hint(["gst-plugins-good", "gst-libav"])

        self.assertIn("omarchy pkg add gst-plugins-good gst-libav", hint)


class LaunchBackendTest(unittest.TestCase):
    missing = {"ok": False, "error": "Missing gst-libav. Run: omarchy pkg add gst-libav"}

    def test_installs_a_desktop_entry_that_launches_this_plugin(self):
        app = load_module()
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(
                app.desktop_entry_path({"HOME": directory, "XDG_DATA_HOME": "/custom/data"}),
                Path("/custom/data/applications/com.github.brunosilveira.OmarchySoundCloud.desktop"),
            )
            path = app.install_desktop_entry({"HOME": directory})

            self.assertEqual(
                path,
                Path(directory) / ".local/share/applications/com.github.brunosilveira.OmarchySoundCloud.desktop",
            )
            self.assertEqual(
                path.read_text(),
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=SoundCloud\n"
                "Comment=SoundCloud playback and browsing in Omarchy\n"
                f"Exec=/usr/bin/python3 -I {LAUNCHER_PATH.resolve()} launch\n"
                "Icon=audio-x-generic\n"
                "Terminal=false\n"
                "Categories=AudioVideo;Audio;Player;\n"
                "Keywords=SoundCloud;Music;Audio;\n"
                "StartupNotify=false\n",
            )
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)

    def test_bar_widget_registers_the_application_menu_launcher_without_starting_playback(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertIn('"install-desktop-entry"', qml)
        self.assertIn("id: desktopEntryProcess", qml)
        self.assertIn("Component.onCompleted: desktopEntryProcess.running = true", qml)
        self.assertNotIn("Component.onCompleted: startBackend", qml)

    def test_missing_dependencies_are_reported_instead_of_starting_a_doomed_backend(self):
        app = load_module()
        with mock.patch("soundcloud.cli.request_backend", return_value=None), \
                mock.patch("soundcloud.cli.dependency_check", return_value=self.missing), \
                mock.patch.object(app.subprocess, "Popen") as popen:
            result = app.launch_backend(show=False)

        popen.assert_not_called()
        self.assertEqual(result["ok"], False)
        self.assertEqual(result["error"], self.missing["error"])

    def test_running_backend_is_reused_without_checking_dependencies(self):
        app = load_module()
        with mock.patch("soundcloud.cli.request_backend", return_value={"ok": True, "running": True}), \
                mock.patch("soundcloud.cli.dependency_check") as check:
            result = app.launch_backend(show=False)

        check.assert_not_called()
        self.assertEqual(result["running"], True)

    def test_ensure_exits_nonzero_with_the_error_on_stdout(self):
        app = load_module()
        stdout = io.StringIO()
        with mock.patch("soundcloud.cli.request_backend", return_value=None), \
                mock.patch("soundcloud.cli.dependency_check", return_value=self.missing), \
                contextlib.redirect_stdout(stdout):
            code = app.main(["ensure"])

        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout.getvalue())["error"], self.missing["error"])

    def test_application_module_imports_private_helpers_star_import_skips(self):
        # build_application runs via soundcloud.application, not the facade;
        # star-imports omit _names, so these must be imported explicitly.
        from soundcloud import application

        self.assertTrue(callable(application._load_gi))
        self.assertTrue(callable(application._NullConnection))
        self.assertTrue(callable(application._bounded_string))
        self.assertTrue(callable(application._bounded_integer))


class BarWidgetTest(unittest.TestCase):
    def test_runtime_commands_use_one_persistent_socket(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertIn("Socket {", qml)
        self.assertIn("SplitParser {", qml)
        self.assertIn("socket.write(JSON.stringify(payload)", qml)
        self.assertNotIn("id: statusProcess", qml)
        self.assertNotIn("id: tracksProcess", qml)
        self.assertNotIn("id: actionProcess", qml)
        self.assertIn('splitMarker: ""', qml)
        self.assertIn("maxSocketFrameChars", qml)

    def test_connected_backend_never_sends_unsupported_launch_command(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertIn('if (action === "launch") return "show"', qml)
        self.assertIn("function initializeConnection()", qml)
        self.assertIn('sendCommand("subscribe", "subscribe")', qml)
        self.assertIn('sendCommand("status", "status")', qml)
        self.assertIn("onBackendConnectedChanged: initializeConnection()", qml)

    def test_connecting_label_clears_after_failed_reconnect_budget(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertIn('root.lastError = "Could not connect to SoundCloud"', qml)
        self.assertIn("root.launchingBackend && root.reconnectAttempt >= 14", qml)

    def test_tooltip_uses_the_sanitized_track_label(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertIn("showTooltip(root, root.safeTooltipLabel)", qml)
        self.assertIn('replace(/[<>&', qml)

    def test_artwork_is_shown_only_from_bounded_backend_data(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertIn('text: ""', qml)
        self.assertIn("source: root.artDataUrl", qml)
        self.assertNotIn("source: track.artUrl", qml)
        self.assertNotIn("source: root.artUrl", qml)

    def test_track_list_requests_bounded_backend_artwork_by_token(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()
        source = package_source()

        self.assertIn('"artwork:" + artworkId', qml)
        self.assertIn("source: trackArtDataUrl", qml)
        self.assertIn("visible: trackArtDataUrl !== \"\"", qml)
        self.assertNotIn("source: track.artUrl", qml)
        self.assertIn('command.startswith("artwork:")', source)
        self.assertIn("LIST_ARTWORK_BYTES", source)

    def test_track_list_displays_play_count_and_duration(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertIn("formatCompactCount", qml)
        self.assertIn("track.playCount", qml)
        self.assertIn("track.durationMs", qml)
        self.assertIn('"—:—"', qml)

    def test_theme_colors_follow_bar_palette(self):
        import re

        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()
        self.assertIn("readonly property color dim: Qt.darker(bar.foreground, 1.5)", qml)
        self.assertIn("function onForegroundChanged() { waveform.requestPaint() }", qml)
        self.assertEqual(re.findall(r"#[0-9A-Fa-f]{6}", qml), [])

    def test_every_qml_text_sink_is_plain_text(self):
        import re

        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()
        missing = []
        for match in re.finditer(r"\bText\s*\{", qml):
            index, depth = match.end(), 1
            while index < len(qml) and depth:
                depth += (qml[index] == "{") - (qml[index] == "}")
                index += 1
            if "textFormat: Text.PlainText" not in qml[match.end():index]:
                missing.append(qml[:match.start()].count("\n") + 1)
        self.assertEqual(missing, [])

    def test_launcher_is_isolated_and_does_not_collect_unbounded_stderr(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertIn('["/usr/bin/python3", "-I", helperPath', qml)
        self.assertNotIn("StdioCollector", qml)
        self.assertNotIn("Component.onCompleted: startBackend", qml)

    def test_webkit_profile_is_ephemeral_and_backend_watches_removal(self):
        source = package_source()

        self.assertIn("WebsiteDataManager.new_ephemeral()", source)
        self.assertNotIn("set_persistent_storage", source)
        self.assertIn("def _check_installation", source)

    def test_popup_uses_seekable_waveform_instead_of_feed_buttons(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertNotIn('text: "Following"', qml)
        self.assertIn("Canvas {", qml)
        self.assertIn('root.runAction("seek"', qml)

    def test_popup_has_larger_scrollable_home_and_feed_browser(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertIn("Style.space(440)", qml)
        self.assertIn("Style.space(560)", qml)
        self.assertIn('text: "Home"', qml)
        self.assertIn('text: "Feed"', qml)
        self.assertIn("ListView {", qml)
        self.assertIn('root.runAction("play"', qml)
        self.assertIn("modelData.playbackId", qml)
        self.assertNotIn('root.runAction("play-url"', qml)

    def test_track_selection_avoids_transient_signed_out_and_optimistic_metadata(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertIn("reportsLoggedOut", qml)
        self.assertIn("root.loggedIn && !reportsLoggedOut", qml)
        self.assertNotIn('root.title = track.title || ""', qml)
        self.assertIn("(!root.actionBusy || root.selectionBusy)", qml)
        self.assertIn('selectionBusy = action === "play"', qml)
        self.assertIn("activeSelectionRequestId = sentId", qml)
        self.assertIn("isCurrentSelectionResponse(activeSelectionRequestId, message.id)", qml)
        self.assertIn("SoundCloudModel.selectionIsPending(playbackState)", qml)
        self.assertIn('kind === "selection"', qml)

    def test_tab_loading_preserves_now_playing_state_and_each_tab_cache(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertIn("property var homeTracks", qml)
        self.assertIn("property var feedTracks", qml)
        self.assertNotIn("    tracks = []\n    tracksLoading = true", qml)
        self.assertIn("if (!preserveMetadata)", qml)

    def test_track_refresh_requests_the_selected_route_bound_api_source(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertIn(
            'sendCommand("tracks:" + selectedTab, "tracks:" + selectedTab)',
            qml,
        )

    def test_pending_track_fetch_preserves_the_tab_cache(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertIn("SoundCloudModel.applyTrackResult(cached, result)", qml)

    def test_track_refresh_has_no_legacy_navigation_delay(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertNotIn("interval: 1400", qml)
        self.assertIn("interval: 100", qml)
        self.assertIn("runAction(tab)\n    refreshTracks()", qml)
        self.assertIn("message.pending === true", qml)
        self.assertIn('if (message.type === "tracks")', qml)

    def test_track_lists_request_more_before_reaching_the_exact_end(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertNotIn("onContentYChanged: root.loadMoreTracks", qml)
        self.assertNotIn("onCountChanged: root.loadMoreTracks", qml)
        self.assertIn("onMovementEnded: root.loadMoreTracks", qml)
        self.assertIn("userInitiated: userInitiated", qml)
        self.assertIn("yPosition: yPosition", qml)
        self.assertIn("heightRatio: heightRatio", qml)
        self.assertIn('sendCommand("load-more:" + selectedTab', qml)

    def test_lazy_loading_has_bounded_observability_events(self):
        source = package_source()

        self.assertIn('"lazy-load-request"', source)
        self.assertIn('"track-page"', source)

    def test_coalesced_socket_frames_are_limited_after_complete_lines_are_parsed(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()
        function = qml[qml.index("function handleSocketChunk"):qml.index(
            "onBackendConnectedChanged"
        )]

        self.assertLess(function.index("while ((newline"), function.index(
            "if (socketBuffer.length > maxSocketFrameChars)"
        ))
        self.assertIn("if (line.length > maxSocketFrameChars)", function)

    def test_disconnect_clears_partial_frames_and_inflight_request_state(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertIn("function resetConnectionState()", qml)
        self.assertIn('socketBuffer = ""', qml)
        self.assertIn("pendingRequests = ({})", qml)
        self.assertIn("tracksRequestPending = false", qml)
        self.assertIn("trackArtworkPending = ({})", qml)
        self.assertIn("root.resetConnectionState()", qml)

    def test_empty_navigation_status_updates_timeline_without_erasing_metadata(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertIn("var preserveMetadata", qml)
        self.assertIn("SoundCloudModel.shouldPreservePlaybackMetadata(state, root.title)", qml)
        self.assertLess(qml.index("playing = state.playing === true"), qml.index(
            "if (!preserveMetadata)"
        ))
        self.assertLess(qml.index("duration = Number(state.duration || 0)"), qml.index(
            "if (!preserveMetadata)"
        ))
        self.assertNotIn('if (!hasIncomingTrack && root.title !== "") return', qml)

    def test_popup_has_no_bottom_shortcut_help_text(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertNotIn("Middle-click: play/pause", qml)

    def test_track_browser_fills_remaining_popup_height(self):
        qml = (PLUGIN_ROOT / "BarWidget.qml").read_text()

        self.assertIn(
            "height: Math.max(0, parent.height - y - (errorText.visible",
            qml,
        )
        self.assertIn("id: errorText", qml)
        self.assertNotIn("height: Style.space(178)", qml)

    def test_readme_documents_safe_removal_and_persistent_state(self):
        readme = (PLUGIN_ROOT / "README.md").read_text()

        self.assertIn("## Removing", readme)
        self.assertIn("omarchy plugin remove brunosilveira.soundcloud", readme)
        self.assertIn("ephemeral in-memory profile and cache", readme)
        self.assertIn("python3 soundcloud_app.py stop", readme)


class SearchAndPlayerHandoffTest(unittest.TestCase):
    HARNESS_PRELUDE = """
const playback = [];
const calls = [];
global.location = { href: 'https://soundcloud.com/discover', hostname: 'soundcloud.com', pathname: '/discover' };
global.window = global;
window.webkit = { messageHandlers: {
  omarchyTracks: { postMessage() {} },
  omarchyPlayback: { postMessage(value) { playback.push(JSON.parse(value)); } }
} };
global.XMLHttpRequest = function() {};
XMLHttpRequest.prototype.open = function() {};
XMLHttpRequest.prototype.setRequestHeader = function() {};
XMLHttpRequest.prototype.send = function() {};
XMLHttpRequest.prototype.addEventListener = function() {};
"""

    def run_node(self, body):
        completed = subprocess.run(["node", "-e", body], check=True, capture_output=True, text=True)
        return completed, json.loads(completed.stdout)

    def test_search_command_accepts_only_bounded_printable_queries(self):
        app = load_module()
        self.assertEqual(app.search_from_command("search:  daft punk "), ("tracks", "daft punk"))
        self.assertIsNone(app.search_from_command("search:"))
        self.assertIsNone(app.search_from_command("search:   "))
        self.assertIsNone(app.search_from_command("search:a\nb"))
        self.assertIsNone(app.search_from_command("search:" + "x" * 481))
        self.assertIsNone(app.search_from_command("play:soundcloud:tracks:1"))

    def test_search_accepts_every_query_the_widget_field_can_hold(self):
        app = load_module()
        query = "\N{CJK UNIFIED IDEOGRAPH-97F3}" * 120
        self.assertEqual(app.search_from_command("search:" + query), ("tracks", query))

    def test_search_uses_the_frontends_api_context_and_registers_playable_tracks(self):
        app = load_module()
        harness = self.HARNESS_PRELUDE + f"""
global.document = {{ querySelector() {{ return null; }}, querySelectorAll() {{ return []; }} }};
window.fetch = async function(input) {{
  const url = typeof input === 'string' ? input : input.url;
  calls.push(url);
  let payload = {{ collection: [] }};
  if (url.includes('/search/tracks')) payload = {{ collection: [{{
    kind: 'track', id: 55, urn: 'soundcloud:tracks:55',
    permalink_url: 'https://soundcloud.com/a/found', title: 'Found', duration: 4000,
    user: {{ username: 'A' }}, media: {{ transcodings: [{{
      url: 'https://api-v2.soundcloud.com/media/found',
      format: {{ protocol: 'progressive', mime_type: 'audio/mpeg' }}
    }}] }}
  }}] }};
  return new Response(JSON.stringify(payload), {{ status: 200 }});
}};
eval({json.dumps(app.api_request_capture_script())});
(async () => {{
  const before = JSON.parse(await window.__omarchySearch('found'));
  await window.fetch(new Request('https://api-v2.soundcloud.com/mixed-selections?client_id=public-test',
    {{ headers: {{ authorization: 'OAuth private-test-value' }} }}));
  await new Promise(setImmediate);
  const after = JSON.parse(await window.__omarchySearch('  found  '));
  process.stdout.write(JSON.stringify({{ before, after, calls, count: window.__omarchyPlaybackTrackCount() }}));
}})().catch((error) => {{ console.error(error); process.exit(1); }});
"""
        completed, result = self.run_node(harness)

        self.assertEqual(result["before"]["tracks"], [])
        self.assertIn("error", result["before"])
        search_call = [call for call in result["calls"] if "/search/tracks" in call][0]
        self.assertTrue(search_call.startswith("https://api-v2.soundcloud.com/search/tracks?"))
        self.assertIn("q=found&", search_call)
        self.assertIn("client_id=public-test", search_call)
        self.assertEqual(result["after"]["tracks"][0]["playbackId"], "soundcloud:tracks:55")
        self.assertGreaterEqual(result["count"], 1)
        self.assertNotIn("private-test-value", completed.stdout)
        validated = app.validate_tracks_payload(result["after"])
        self.assertEqual(validated["tracks"][0]["title"], "Found")

    FAKE_MEDIA = """
class FakeMedia {
  constructor() { this.paused = true; this.ended = false; this.muted = false; }
  play() { this.paused = false; return Promise.resolve(); }
  pause() { this.paused = true; }
}
global.HTMLMediaElement = FakeMedia;
global.document = { querySelector() { return null; }, querySelectorAll() { return []; } };
window.fetch = async (input) => {
  calls.push(input instanceof Request ? input.url : String(input));
  return new Response(JSON.stringify({ collection: [] }), { status: 200 });
};
"""

    def test_muted_web_media_does_not_take_over(self):
        app = load_module()
        _completed, result = self.run_node(self.HARNESS_PRELUDE + self.FAKE_MEDIA + f"""
eval({json.dumps(app.api_request_capture_script("k"))});
const muted = new FakeMedia();
muted.muted = true;
muted.play();
setImmediate(() => process.stdout.write(JSON.stringify({{
  playing: window.__omarchyPagePlaying(), events: playback
}})));
""")
        self.assertEqual(result, {"playing": False, "events": []})

    def test_page_hooks_sign_their_messages(self):
        app = load_module()
        _completed, result = self.run_node(self.HARNESS_PRELUDE + self.FAKE_MEDIA + f"""
eval({json.dumps(app.api_request_capture_script("secret"))});
new FakeMedia().play();
setImmediate(() => process.stdout.write(JSON.stringify(playback)));
""")
        self.assertEqual(result, [{"key": "secret", "event": "page-play"}])

    def test_signed_in_api_context_survives_weaker_requests(self):
        app = load_module()
        _completed, result = self.run_node(self.HARNESS_PRELUDE + self.FAKE_MEDIA + f"""
const seen = [];
window.fetch = async (input, init) => {{
  if (String(input).includes('/search/')) seen.push(new Headers(init.headers).get('authorization'));
  return new Response(JSON.stringify({{ collection: [] }}), {{ status: 200 }});
}};
eval({json.dumps(app.api_request_capture_script())});
const send = (url, token) => {{
  const request = new XMLHttpRequest();
  request.open('GET', url);
  if (token) request.setRequestHeader('Authorization', token);
  request.send();
}};
send('https://api-v2.soundcloud.com/me?client_id=public', 'OAuth example');
send('https://api-v2.soundcloud.com/anonymous');
window.fetch('https://api-v2.soundcloud.com/other?client_id=public');
window.__omarchySearch('found', 'tracks').then(() => process.stdout.write(JSON.stringify(seen), () => process.exit(0)));
""")
        self.assertEqual(result, ["OAuth example"])

    def test_a_stalled_search_ends_with_an_error(self):
        app = load_module()
        _completed, result = self.run_node(self.HARNESS_PRELUDE + self.FAKE_MEDIA + f"""
AbortSignal.timeout = () => AbortSignal.abort();
window.fetch = (input, init) => String(input).includes('/search/')
  ? new Promise((_resolve, reject) => {{ if (init.signal && init.signal.aborted) reject(init.signal.reason); }})
  : Promise.resolve(new Response('{{}}', {{ status: 200 }}));
eval({json.dumps(app.api_request_capture_script())});
let outcome = 'still waiting';
window.fetch('https://api-v2.soundcloud.com/me?client_id=public');
window.__omarchySearch('found', 'tracks').then((value) => {{ outcome = JSON.parse(value).error; }});
setTimeout(() => process.stdout.write(JSON.stringify(outcome), () => process.exit(0)), 50);
""")
        self.assertEqual(result, "SoundCloud request failed")

    def test_one_unusable_search_row_does_not_hide_the_rest(self):
        app = load_module()
        row = {"kind": "playlist", "id": 1, "title": "Good", "url": "https://soundcloud.com/a/sets/b"}
        rows = app.validate_collections_payload({"collections": [
            {**row, "title": ""}, {**row, "id": 2**53}, row]})
        self.assertEqual([item["title"] for item in rows], ["Good"])

    def test_web_player_reports_play_and_can_be_paused(self):
        app = load_module()
        harness = self.HARNESS_PRELUDE + f"""
class FakeMedia {{
  constructor() {{ this.paused = true; this.ended = false; }}
  play() {{
    if (FakeMedia.blocked) return Promise.reject(new Error('NotAllowedError'));
    this.paused = false; return Promise.resolve();
  }}
  pause() {{ this.paused = true; }}
}}
global.HTMLMediaElement = FakeMedia;
global.document = {{ querySelector() {{ return null; }}, querySelectorAll() {{ return []; }} }};
window.fetch = async () => new Response('{{}}', {{ status: 200 }});
eval({json.dumps(app.api_request_capture_script())});
const media = new FakeMedia();
const idle = window.__omarchyPagePlaying();
media.play();
const playing = window.__omarchyPagePlaying();
setImmediate(() => {{
  const paused = window.__omarchyPausePage();
  const after = window.__omarchyPagePlaying();
  FakeMedia.blocked = true;
  new FakeMedia().play().catch(() => {{}});
  setImmediate(() => process.stdout.write(JSON.stringify({{ idle, playing, paused,
    after, mediaPaused: media.paused, events: playback }})));
}});
"""
        _completed, result = self.run_node(harness)

        self.assertFalse(result["idle"])
        self.assertTrue(result["playing"])
        self.assertTrue(result["paused"])
        self.assertFalse(result["after"])
        self.assertTrue(result["mediaPaused"])
        self.assertEqual([event["event"] for event in result["events"]], ["page-play"])

    def play_track_in_page(self, app, status):
        harness = self.HARNESS_PRELUDE + f"""
class FakeMedia {{
  constructor() {{ this.paused = true; this.ended = false; }}
  play() {{ this.paused = false; return Promise.resolve(); }}
  pause() {{ this.paused = true; }}
}}
global.HTMLMediaElement = FakeMedia;
global.document = {{ querySelector() {{ return null; }}, querySelectorAll() {{ return []; }} }};
window.fetch = async (input) => String(input.url || input).includes('/tracks?')
  ? new Response('[]', {{ status: {status} }}) : new Response('{{}}', {{ status: 200 }});
eval({json.dumps(app.api_request_capture_script())});
(async () => {{
  await window.fetch('https://api-v2.soundcloud.com/me?client_id=public-test');
  const media = new FakeMedia();
  media.play();
  window.__omarchyPlayApiTrack('soundcloud:tracks:5', 1);
  const pausedAtOnce = media.paused;
  await new Promise((resolve) => setTimeout(resolve, 50));
  process.stdout.write(JSON.stringify({{ pausedAtOnce, reply: playback.find((item) => item.requestId === 1) }}));
}})().catch((error) => {{ console.error(error); process.exit(1); }});
"""
        return self.run_node(harness)[1]

    def test_playing_a_bar_track_pauses_web_media_outside_the_dom(self):
        self.assertTrue(self.play_track_in_page(load_module(), 200)["pausedAtOnce"])

    def test_only_missing_tracks_are_reported_unavailable(self):
        app = load_module()
        for status, unavailable in ((200, True), (404, True), (429, False), (503, False)):
            with self.subTest(status=status):
                reply = self.play_track_in_page(app, status)["reply"]
                self.assertFalse(reply["ok"])
                self.assertIs(reply.get("unavailable"), unavailable)

    def test_media_playing_in_the_page_survives_registry_cleanup(self):
        app = load_module()
        harness = self.HARNESS_PRELUDE + f"""
class FakeMedia {{
  constructor() {{ this.paused = true; this.ended = false; }}
  play() {{ this.paused = false; return Promise.resolve(); }}
  pause() {{ this.paused = true; }}
}}
global.HTMLMediaElement = FakeMedia;
global.document = {{ querySelector() {{ return null; }}, querySelectorAll() {{ return []; }} }};
window.fetch = async () => new Response('{{}}', {{ status: 200 }});
eval({json.dumps(app.api_request_capture_script())});
const longPlaying = new FakeMedia();
longPlaying.play();
for (let index = 0; index < 20; index++) {{ const item = new FakeMedia(); item.play(); item.pause(); }}
window.__omarchyPausePage();
process.stdout.write(JSON.stringify(longPlaying.paused));
"""
        self.assertTrue(self.run_node(harness)[1])

    def test_pause_page_script_is_safe_before_the_page_hooks_load(self):
        app = load_module()
        script = app.command_script("pause-page")
        harness = f"global.window = global; process.stdout.write(JSON.stringify(eval({json.dumps(script)})));"
        _completed, result = self.run_node(harness)
        self.assertTrue(result)


class QueueLibraryAndMprisTest(unittest.TestCase):
    PRELUDE = SearchAndPlayerHandoffTest.HARNESS_PRELUDE

    def run_node(self, body):
        completed = subprocess.run(["node", "-e", body], check=True, capture_output=True, text=True)
        return completed, json.loads(completed.stdout)

    @staticmethod
    def api_track(number, title=None):
        return {
            "kind": "track", "id": number, "urn": f"soundcloud:tracks:{number}",
            "permalink_url": f"https://soundcloud.com/a/t{number}", "title": title or f"T{number}",
            "duration": 1000, "user": {"username": "A"},
            "media": {"transcodings": [{
                "url": f"https://api-v2.soundcloud.com/media/{number}",
                "format": {"protocol": "progressive", "mime_type": "audio/mpeg"},
            }]},
        }

    def test_command_parsers_accept_only_bounded_known_forms(self):
        app = load_module()
        self.assertEqual(app.search_from_command("search-playlists: dnb "), ("playlists", "dnb"))
        self.assertEqual(app.search_from_command("search-users:netsky"), ("users", "netsky"))
        self.assertEqual(app.search_from_command("search:x"), ("tracks", "x"))
        self.assertIsNone(app.search_from_command("search-albums:x"))
        self.assertEqual(app.collection_from_command("open:playlist:12"), ("playlist", 12))
        self.assertIsNone(app.collection_from_command("open:playlist:0"))
        self.assertIsNone(app.collection_from_command("open:album:12"))
        self.assertEqual(app.queued_play_from_command("play-in:likes:soundcloud:tracks:5"),
                         ("likes", "soundcloud:tracks:5"))
        self.assertIsNone(app.queued_play_from_command("play-in:other:soundcloud:tracks:5"))
        self.assertIsNone(app.queued_play_from_command("play-in:likes:soundcloud:tracks:0"))
        self.assertEqual(app.volume_from_command("volume:0.25"), 0.25)
        self.assertEqual(app.volume_from_command("volume:7"), 1.0)
        self.assertIsNone(app.volume_from_command("volume:nan"))
        self.assertIsNone(app.volume_from_command("volume:loud"))

    def test_queue_steps_stop_at_both_ends(self):
        app = load_module()
        self.assertEqual(app.queue_step(3, 0, 1), 1)
        self.assertEqual(app.queue_step(3, 1, -1), 0)
        self.assertIsNone(app.queue_step(3, 2, 1))
        self.assertIsNone(app.queue_step(3, 0, -1))
        self.assertIsNone(app.queue_step(0, -1, 1))

    def test_unavailable_tracks_auto_skip_until_budget_runs_out(self):
        app = load_module()
        self.assertTrue(app.should_auto_skip_unavailable(True, 3, 0))
        self.assertTrue(app.should_auto_skip_unavailable(True, 3, 2))
        self.assertFalse(app.should_auto_skip_unavailable(True, 3, 3))
        self.assertFalse(app.should_auto_skip_unavailable(False, 3, 0))
        self.assertFalse(app.should_auto_skip_unavailable(True, 0, 0))
        self.assertFalse(app.should_auto_skip_unavailable(True, 3, 0, page_playing=True))
        self.assertFalse(app.should_auto_skip_unavailable(True, 40, 25))
        self.assertTrue(app.should_auto_skip_unavailable(True, 40, 24))

    def test_collections_are_validated_and_offsite_artwork_dropped(self):
        app = load_module()
        valid = {"kind": "playlist", "id": 9, "title": "Mix", "subtitle": "A  •  3 tracks",
                 "url": "https://soundcloud.com/a/sets/mix", "artUrl": "https://evil.example/x.jpg"}
        result = app.validate_collections_payload({"collections": [valid]})
        self.assertEqual(result[0]["artUrl"], "")
        self.assertEqual(app.validate_collections_payload({"collections": [{**valid, "kind": "album"}]}), [])
        self.assertEqual(app.validate_collections_payload({"collections": [{**valid, "url": "https://evil.example/"}]}), [])
        self.assertEqual(app.validate_collections_payload({"collections": [{**valid, "id": True}]}), [])

    def test_saved_player_state_is_revalidated(self):
        app = load_module()
        track = {"playbackId": "soundcloud:tracks:5", "title": "T", "artist": "A",
                 "url": "https://soundcloud.com/a/t", "artUrl": "", "durationMs": 1000}
        other = {**track, "playbackId": "soundcloud:tracks:6", "url": "https://soundcloud.com/a/u"}
        state = app.sanitize_player_state({
            "volume": 0.4, "track": track, "position": 12.5,
            "queue": [other, track], "queueIndex": 1, "queueSource": "likes",
        })
        self.assertEqual(state["volume"], 0.4)
        self.assertEqual(state["track"]["playbackId"], "soundcloud:tracks:5")
        self.assertEqual(state["queueIndex"], 1)
        # A queue whose index does not point at the saved track is dropped.
        mismatched = app.sanitize_player_state({"track": track, "queue": [other, track],
                                                "queueIndex": 0, "queueSource": "likes"})
        self.assertNotIn("queue", mismatched)
        self.assertEqual(app.sanitize_player_state({"volume": 3, "track": {**track, "url": "https://evil.example/"}}), {})
        self.assertEqual(app.sanitize_player_state("junk"), {})

    def test_mpris_properties_describe_the_current_track(self):
        app = load_module()
        state = {"title": "Rio", "artist": "NETSKY", "playing": True, "duration": 229.15,
                 "playbackId": "soundcloud:tracks:210032350"}
        properties = app.mpris_player_properties(state, "https://i1.sndcdn.com/artworks-x-t300x300.jpg", 0.5)
        metadata = properties["Metadata"][1]
        self.assertEqual(properties["PlaybackStatus"], ("s", "Playing"))
        self.assertEqual(metadata["mpris:trackid"], ("o", "/org/mpris/MediaPlayer2/track/210032350"))
        self.assertEqual(metadata["xesam:artist"], ("as", ["NETSKY"]))
        self.assertEqual(metadata["mpris:length"], ("x", 229150000))
        self.assertIn("mpris:artUrl", metadata)
        idle = app.mpris_player_properties({}, "https://evil.example/x.jpg", 1.0)
        self.assertEqual(idle["PlaybackStatus"], ("s", "Stopped"))
        self.assertNotIn("mpris:artUrl", idle["Metadata"][1])
        self.assertEqual(idle["CanGoNext"], ("b", False))

    def test_playlist_expands_stub_tracks_in_playlist_order(self):
        app = load_module()
        full = json.dumps(self.api_track(1, "First"))
        stubs = json.dumps([self.api_track(3, "Third"), self.api_track(2, "Second")])
        harness = self.PRELUDE + f"""
global.document = {{ querySelector() {{ return null; }}, querySelectorAll() {{ return []; }} }};
window.fetch = async function(input) {{
  const url = typeof input === 'string' ? input : input.url;
  calls.push(url);
  let payload = {{ collection: [] }};
  if (url.includes('/playlists/77')) payload = {{ tracks: [{full}, {{ id: 2, kind: 'track' }}, {{ id: 3, kind: 'track' }}] }};
  else if (url.includes('/tracks?')) payload = {stubs};
  return new Response(JSON.stringify(payload), {{ status: 200 }});
}};
eval({json.dumps(app.api_request_capture_script())});
(async () => {{
  await window.fetch(new Request('https://api-v2.soundcloud.com/stream?client_id=public-test',
    {{ headers: {{ authorization: 'OAuth private-test-value' }} }}));
  await new Promise(setImmediate);
  const opened = JSON.parse(await window.__omarchyOpenCollection('playlist', 77));
  const refused = JSON.parse(await window.__omarchyOpenCollection('album', 77));
  process.stdout.write(JSON.stringify({{ opened, refused, calls }}));
}})().catch((error) => {{ console.error(error); process.exit(1); }});
"""
        completed, result = self.run_node(harness)

        self.assertEqual([track["title"] for track in result["opened"]["tracks"]], ["First", "Second", "Third"])
        self.assertTrue(any("ids=2%2C3" in call or "ids=2,3" in call for call in result["calls"]))
        self.assertIn("error", result["refused"])
        self.assertNotIn("private-test-value", completed.stdout)

    def test_volume_reaches_page_media(self):
        app = load_module()
        harness = self.PRELUDE + f"""
class FakeMedia {{ constructor() {{ this.paused = true; this.volume = 1; }}
  play() {{ this.paused = false; return Promise.resolve(); }} pause() {{ this.paused = true; }} }}
global.HTMLMediaElement = FakeMedia;
global.document = {{ querySelector() {{ return null; }}, querySelectorAll() {{ return []; }} }};
window.fetch = async function(input) {{
  const url = typeof input === 'string' ? input : input.url;
  calls.push(url);
  return new Response(JSON.stringify({{ collection: [] }}), {{ status: 200 }});
}};
eval({json.dumps(app.api_request_capture_script())});
(async () => {{
  await window.fetch(new Request('https://api-v2.soundcloud.com/me/library?client_id=public-test',
    {{ headers: {{ authorization: 'OAuth private-test-value' }} }}));
  const media = new FakeMedia();
  media.play();
  window.__omarchySetVolume(0.3);
  const later = new FakeMedia();
  later.play();
  process.stdout.write(JSON.stringify({{ volumes: [media.volume, later.volume], calls }}));
}})().catch((error) => {{ console.error(error); process.exit(1); }});
"""
        completed, result = self.run_node(harness)

        self.assertEqual(result["volumes"], [0.3, 0.3])
        self.assertNotIn("private-test-value", completed.stdout)


class MixesAndShuffleTest(unittest.TestCase):
    PRELUDE = SearchAndPlayerHandoffTest.HARNESS_PRELUDE
    api_track = staticmethod(QueueLibraryAndMprisTest.api_track)

    def run_node(self, body):
        completed = subprocess.run(["node", "-e", body], check=True, capture_output=True, text=True)
        return completed, json.loads(completed.stdout)

    def test_mix_and_shuffle_commands_are_bounded(self):
        app = load_module()
        self.assertEqual(app.collection_from_command("open:mix:3"), ("mix", 3))
        self.assertIsNone(app.collection_from_command("open:mix:0"))
        self.assertEqual(app.shuffle_from_command("shuffle:likes"), "likes")
        self.assertEqual(app.shuffle_from_command("shuffle:collection"), "collection")
        self.assertIsNone(app.shuffle_from_command("shuffle:everything"))
        self.assertIsNone(app.shuffle_from_command("shuffle"))
        mix = {"kind": "mix", "id": 1, "title": "Your Mix 1", "subtitle": "Mixed for you  •  30 tracks",
               "url": "https://soundcloud.com/discover/sets/your-moods", "artUrl": ""}
        self.assertEqual(app.validate_collections_payload({"collections": [mix]})[0]["kind"], "mix")

    def test_shuffle_keeps_every_playable_track_and_avoids_the_current_one(self):
        app = load_module()
        tracks = [{"playbackId": f"soundcloud:tracks:{n}", "title": f"T{n}"} for n in range(1, 31)]
        tracks.append({"playbackId": "not-a-track", "title": "Junk"})
        for _ in range(20):
            shuffled = app.shuffled_tracks(tracks, current="soundcloud:tracks:1")
            self.assertEqual(sorted(t["playbackId"] for t in shuffled),
                             sorted(t["playbackId"] for t in tracks[:30]))
            self.assertNotEqual(shuffled[0]["playbackId"], "soundcloud:tracks:1")
        self.assertEqual(app.shuffled_tracks([]), [])
        self.assertEqual(len(app.shuffled_tracks(tracks * 5)), app.MAX_QUEUE)

    def test_mixes_come_from_home_selections_and_open_in_mix_order(self):
        app = load_module()
        selections = json.dumps({"collection": [
            {"kind": "selection", "urn": "soundcloud:selections:buzzing", "title": "Artists to watch",
             "items": {"collection": [{"kind": "playlist", "id": 900, "title": "Buzzing",
                                       "track_count": 12, "permalink_url": "https://soundcloud.com/x/sets/b",
                                       "user": {}}]}},
            {"kind": "selection", "urn": "soundcloud:selections:your-moods", "title": "Mixed for you",
             "items": {"collection": [
                 {"kind": "system-playlist", "urn": "soundcloud:system-playlists:your-moods:1:1",
                  "title": "Your Mix 1", "permalink_url": "https://soundcloud.com/discover/sets/m1",
                  "tracks": [{"id": 3}, {"id": 2}]},
                 {"kind": "system-playlist", "urn": "soundcloud:system-playlists:your-moods:1:1",
                  "title": "Your Mix 1 again", "tracks": [{"id": 3}]},
                 {"kind": "system-playlist", "urn": "soundcloud:system-playlists:empty", "title": "Empty",
                  "tracks": []},
             ]}},
        ]})
        stubs = json.dumps([self.api_track(2, "Second"), self.api_track(3, "Third")])
        harness = self.PRELUDE + f"""
global.document = {{ querySelector() {{ return null; }}, querySelectorAll() {{ return []; }} }};
window.fetch = async function(input) {{
  const url = typeof input === 'string' ? input : input.url;
  calls.push(url);
  let payload = {{ collection: [] }};
  if (url.includes('/mixed-selections')) payload = {selections};
  else if (url.includes('/tracks?')) payload = {stubs};
  return new Response(JSON.stringify(payload), {{ status: 200 }});
}};
eval({json.dumps(app.api_request_capture_script())});
(async () => {{
  const before = JSON.parse(await window.__omarchyMixes());
  await window.fetch(new Request('https://api-v2.soundcloud.com/mixed-selections?client_id=public-test',
    {{ headers: {{ authorization: 'OAuth private-test-value' }} }}));
  await new Promise(setImmediate);
  await new Promise(setImmediate);
  const mixes = JSON.parse(await window.__omarchyMixes());
  const opened = JSON.parse(await window.__omarchyOpenCollection('mix', 1, mixes.collections[0].trackIds));
  const missing = JSON.parse(await window.__omarchyOpenCollection('mix', 9, []));
  process.stdout.write(JSON.stringify({{ before, mixes, opened, missing }}));
}})().catch((error) => {{ console.error(error); process.exit(1); }});
"""
        completed, result = self.run_node(harness)

        self.assertTrue(result["before"]["needsHome"])
        rows = result["mixes"]["collections"]
        # Your mixes rank before other selections; duplicates and empty mixes are dropped.
        self.assertEqual([(row["kind"], row["title"]) for row in rows],
                         [("mix", "Your Mix 1"), ("playlist", "Buzzing")])
        self.assertEqual(rows[0]["subtitle"], "Mixed for you  •  2 tracks")
        self.assertIsNotNone(app.validate_collections_payload(result["mixes"]))
        self.assertEqual([t["title"] for t in result["opened"]["tracks"]], ["Third", "Second"])
        self.assertIn("error", result["missing"])
        self.assertNotIn("private-test-value", completed.stdout)


class HlsFeedTest(unittest.TestCase):
    """Playlists are read and downloaded by the plugin, so every address is checked."""
    BASE = "https://cf-hls-media.sndcdn.com/"
    PLAYLIST = """#EXTM3U
#EXT-X-MAP:URI="init.mp4"
#EXTINF:10.0,
0.m4s
#EXTINF:10.0,
1.m4s
#EXTINF:10.0,
2.m4s
#EXT-X-ENDLIST
"""

    def setUp(self):
        import soundcloud.media as media
        self.media = media
        self.clock = 0.0

    def read(self, text):
        with mock.patch.object(self.media, "fetch_private_media", return_value=text.encode()):
            return self.media.fetch_hls_playlist(self.BASE + "a.m3u8")

    def test_segments_carry_their_start_and_the_track_length(self):
        playlist = self.read(self.PLAYLIST)
        self.assertEqual(playlist.init_uri, self.BASE + "init.mp4")
        self.assertEqual([start for _uri, start in playlist.segments], [0.0, 10.0, 20.0])
        self.assertEqual(playlist.duration, 30.0)
        self.assertEqual([playlist.index_at(second) for second in (0, 9.9, 10, 25, 99)], [0, 0, 1, 2, 2])

    def test_addresses_outside_soundclouds_media_hosts_are_refused(self):
        for inside in ("1.m4s", "init.mp4"):
            with self.subTest(replaced=inside), self.assertRaises(ValueError):
                self.read(self.PLAYLIST.replace(inside, "https://example.com/x"))

    def test_playlists_it_cannot_play_are_refused(self):
        for line in ('#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://x"', "#EXT-X-BYTERANGE:100@0"):
            with self.subTest(line=line), self.assertRaises(ValueError):
                self.read(self.PLAYLIST.replace("#EXTINF:10.0,", line + "\n#EXTINF:10.0,", 1))

    def test_track_length_covers_every_segment(self):
        # GStreamer reports the length of the segment it is reading.
        playback = self.media.GstPlayback(mock.Mock(), lambda: None)
        self.addCleanup(playback.close)
        playback.hls_demand = self.media.HlsDemand()
        playback.hls_demand.track_seconds = 30.0
        with mock.patch.object(playback, "_query_time", return_value=10.0):
            self.assertEqual(playback.duration(), 30.0)

    def feed(self, script, reject_once=None):
        """Run the feeder; script(demand, step) answers each push or end-of-stream."""
        gst = mock.Mock()
        gst.SECOND = 1
        gst.Buffer.new_allocate.side_effect = lambda *_args: mock.Mock()
        playback = self.media.GstPlayback(gst, lambda: None)
        self.addCleanup(playback.close)
        demand = self.media.HlsDemand()
        sent = []

        def fetch(uri, _maximum, *, deadline, cancelled):
            if self.clock > deadline:
                raise TimeoutError
            name = uri.removeprefix(self.BASE)
            script(demand, "fetch " + name)
            return self.PLAYLIST.encode() if name == "a.m3u8" else name.encode()

        def emit(signal, buffer=None):
            step = buffer.fill.call_args.args[1].decode() if buffer else signal
            sent.append(step)
            if step == reject_once:
                sent.append("rejected")
                threading.Timer(0, script, (demand, "rejected")).start()
                return gst.FlowReturn.FLUSHING
            # GStreamer answers from its own thread, after the push returns.
            timer = threading.Timer(0, script, (demand, step))
            timer.start()
            self.addCleanup(timer.join)
            return gst.FlowReturn.OK

        source = mock.Mock()
        source.emit.side_effect = emit
        demand.want()
        with mock.patch.object(self.media, "fetch_private_media", side_effect=fetch), \
                mock.patch.object(self.media.time, "monotonic", side_effect=lambda: self.clock):
            feeder = threading.Thread(
                target=playback._feed_hls, args=(playback.generation, source, self.BASE + "a.m3u8", demand)
            )
            feeder.start()
            feeder.join(5)
        self.assertFalse(feeder.is_alive())
        return sent

    def test_a_track_longer_than_one_download_deadline_plays_to_its_end(self):
        def script(demand, step):
            if step.endswith(".m4s") and not step.startswith("fetch"):
                self.clock += self.media.HLS_OPERATION_SECONDS
                demand.want()
            elif step == "end-of-stream":
                demand.close()
        self.assertEqual(self.feed(script), ["init.mp4", "0.m4s", "1.m4s", "2.m4s", "end-of-stream"])

    def test_seeking_during_a_download_drops_it_and_continues_from_the_new_place(self):
        def script(demand, step):
            if step == "fetch 0.m4s":
                demand.seek(25.0)
                demand.want()
            elif step == "2.m4s":
                demand.close()
        self.assertEqual(self.feed(script), ["init.mp4", "2.m4s"])

    def test_data_refused_while_a_seek_starts_does_not_fail_the_track(self):
        def script(demand, step):
            if step == "rejected":
                demand.seek(25.0)
                demand.want()
            elif step == "2.m4s":
                demand.close()
        self.assertEqual(
            self.feed(script, reject_once="0.m4s"),
            ["init.mp4", "0.m4s", "rejected", "init.mp4", "2.m4s"],
        )


class MediaRedirectTest(unittest.TestCase):
    """A SoundCloud media host must not be able to send the player anywhere else."""

    def test_no_stream_type_reaches_another_host(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import gi
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst
        import soundcloud.media as media

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args): pass

        class Outside(Handler):
            hits = []
            def do_GET(self):
                self.hits.append(self.path)
                self.send_error(404)

        class Allowed(Handler):
            hits = []
            def do_GET(self):
                self.hits.append(self.path)
                away = f"http://127.0.0.1:{outside.server_port}{self.path}"
                body = b""
                if self.path in {"/hls", "/disguised"}:
                    target = "/segment" if self.path == "/hls" else away
                    body = f"#EXTM3U\n#EXT-X-TARGETDURATION:9\n#EXTINF:9,\n{target}\n#EXT-X-ENDLIST\n".encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                else:
                    self.send_response(302)
                    self.send_header("Location", away)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        servers = [ThreadingHTTPServer(("127.0.0.1", 0), handler) for handler in (Outside, Allowed)]
        outside, allowed = servers
        for server in servers:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{allowed.server_port}"
        validate = lambda uri: uri if uri.startswith(base) else None

        for path, protocol, mime_type in (
            ("/direct", "progressive", "audio/mpeg"),
            ("/disguised", "progressive", "audio/mpeg"),
            ("/hls", "hls", "audio/mpeg"),
            ("/hls", "hls", "audio/mp4"),
        ):
            with self.subTest(path=path, mime_type=mime_type), \
                    mock.patch.object(media, "validate_stream_uri", side_effect=validate):
                Allowed.hits.clear()
                failed = threading.Event()
                playback = media.GstPlayback(Gst, lambda: None, lambda *_args: failed.set())
                try:
                    playback.play(base + path, {}, protocol, mime_type)
                    if protocol == "hls":
                        self.assertTrue(failed.wait(5))
                    else:
                        self.assertIsNotNone(playback.current.get_bus().timed_pop_filtered(
                            5 * Gst.SECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS))
                finally:
                    playback.close()
                self.assertIn(path, Allowed.hits)
                self.assertEqual(Outside.hits, [])


class RelatedAutoplayTest(unittest.TestCase):
    PRELUDE = SearchAndPlayerHandoffTest.HARNESS_PRELUDE
    api_track = staticmethod(QueueLibraryAndMprisTest.api_track)

    @staticmethod
    def track(number):
        return {"playbackId": f"soundcloud:tracks:{number}", "title": f"T{number}"}

    def test_extend_queue_skips_known_tracks_and_stays_bounded(self):
        app = load_module()
        queue = [self.track(n) for n in range(1, 4)]
        extended, index = app.extend_queue(queue, 2, [self.track(3), self.track(4), {"playbackId": "x"}])
        self.assertEqual([t["playbackId"] for t in extended][-2:], ["soundcloud:tracks:3", "soundcloud:tracks:4"])
        self.assertEqual(index, 2)
        full = [self.track(n) for n in range(1, app.MAX_QUEUE + 1)]
        extended, index = app.extend_queue(full, app.MAX_QUEUE - 1, [self.track(n) for n in range(500, 520)])
        self.assertEqual(len(extended), app.MAX_QUEUE)
        self.assertEqual(extended[index]["playbackId"], f"soundcloud:tracks:{app.MAX_QUEUE}")
        self.assertEqual(extended[index + 1]["playbackId"], "soundcloud:tracks:500")

    def test_related_tracks_come_from_the_tracks_related_endpoint(self):
        app = load_module()
        related = json.dumps({"collection": [self.api_track(11, "Near"), self.api_track(12, "Nearer")]})
        harness = self.PRELUDE + f"""
global.document = {{ querySelector() {{ return null; }}, querySelectorAll() {{ return []; }} }};
window.fetch = async function(input) {{
  const url = typeof input === 'string' ? input : input.url;
  calls.push(url);
  const payload = url.includes('/tracks/10/related') ? {related} : {{ collection: [] }};
  return new Response(JSON.stringify(payload), {{ status: 200 }});
}};
eval({json.dumps(app.api_request_capture_script())});
(async () => {{
  await window.fetch(new Request('https://api-v2.soundcloud.com/me?client_id=public-test',
    {{ headers: {{ authorization: 'OAuth private-test-value' }} }}));
  const found = JSON.parse(await window.__omarchyRelated(10));
  const refused = JSON.parse(await window.__omarchyRelated('nope'));
  process.stdout.write(JSON.stringify({{ found, refused }}));
}})().catch((error) => {{ console.error(error); process.exit(1); }});
"""
        completed = subprocess.run(["node", "-e", harness], check=True, capture_output=True, text=True)
        result = json.loads(completed.stdout)
        self.assertEqual([t["title"] for t in result["found"]["tracks"]], ["Near", "Nearer"])
        self.assertIn("error", result["refused"])
        self.assertNotIn("private-test-value", completed.stdout)
        self.assertIsNotNone(app.validate_tracks_payload(result["found"]))


class PopupKeyboardFocusTest(unittest.TestCase):
    def test_popup_is_a_keyboard_panel_that_focuses_search(self):
        # An xdg PopupCard only gets keys after a click routes focus through
        # the bar, so typing in the search box did nothing.
        source = (PLUGIN_ROOT / "BarWidget.qml").read_text()
        self.assertIn("KeyboardPanel {", source)
        self.assertNotIn("PopupCard {", source)
        self.assertIn('focusTarget: root.selectedTab === "search" ? searchField : null', source)


class FakeWebView:
    """Answers page scripts with JSON-like results chosen by the test."""

    def __init__(self):
        self.uri = "https://soundcloud.com/discover"
        self.scripts = []
        self.functions = []
        self.page = {"playerPresent": False, "pagePlaying": False}
        self.track_script_result = True

    def get_uri(self):
        return self.uri

    def run_javascript(self, script, _cancellable, finished, data):
        self.scripts.append(script)
        if "pagePlaying," in script:
            result = {"loggedIn": True, "url": self.uri, **self.page}
        elif "__omarchyPlayApiTrack" in script:
            result = self.track_script_result
        else:
            result = True
        finished(self, result, data)

    def run_javascript_finish(self, result):
        value = mock.Mock()
        value.to_json.return_value = json.dumps(result)
        return mock.Mock(get_js_value=lambda: value)

    def call_async_javascript_function(self, function, _length, arguments, _world, _source, _cancel, finished, data):
        self.functions.append((function, arguments, lambda reply: finished(self, reply, data)))

    def call_async_javascript_function_finish(self, reply):
        return mock.Mock(is_string=lambda: True, to_string=lambda: json.dumps(reply))


class ApplicationTest(unittest.TestCase):
    """Drives the real application class with GTK, GStreamer, and WebKit faked."""

    def setUp(self):
        self.backend = load_module()
        import soundcloud.application as application
        self.application = application
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name) / "data"
        os.chmod(directory.name, 0o700)
        environment = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory.name})
        environment.start()
        self.addCleanup(environment.stop)
        self.idle = []
        self.app = self.build()

    def build(self):
        class GtkApplication:
            def __init__(self, **_kwargs):
                pass

        glib = mock.MagicMock()
        glib.idle_add.side_effect = lambda callback, *arguments: self.idle.append((callback, arguments))
        glib.Variant.side_effect = lambda _signature, value: value
        self.gst = mock.MagicMock()
        self.gst.SECOND = 1
        gtk = mock.MagicMock(Application=GtkApplication)
        libraries = (mock.MagicMock(), glib, self.gst, gtk, mock.MagicMock(), mock.MagicMock())
        paths = self.backend.ProfilePaths(self.data_dir, self.data_dir, self.data_dir / "cookies.sqlite")
        with mock.patch.object(self.application, "_load_gi", return_value=libraries), \
                mock.patch.object(self.application, "profile_paths", return_value=paths):
            app = self.application.build_application()
        app.webview = FakeWebView()
        app.mpris = None
        app.track_likes = mock.Mock(is_liked=lambda _track_id: False)
        self.addCleanup(app.playback.hls_executor.shutdown)
        return app

    def pump(self):
        while self.idle:
            callback, arguments = self.idle.pop(0)
            callback(*arguments)

    def command(self, command):
        connection = mock.Mock()
        self.app.dispatch_slots.acquire()
        self.app._handle_command(command, connection, None)
        self.pump()
        return connection.send

    @staticmethod
    def track(number):
        return {
            "playbackId": f"soundcloud:tracks:{number}", "title": f"T{number}", "artist": "A",
            "url": f"https://soundcloud.com/a/t{number}", "artUrl": "", "playCount": 0, "durationMs": 60000,
        }

    def play_from_likes(self, count, number=1):
        self.app.track_cache["likes"] = [self.track(n) for n in range(1, count + 1)]
        self.command(f"play-in:likes:soundcloud:tracks:{number}")

    def resolve_track(self, **reply):
        message = mock.Mock()
        payload = json.dumps({
            "key": self.app.page_message_key, "requestId": self.app.selection_generation, **reply})
        message.get_js_value.return_value.to_json.return_value = json.dumps(payload)
        self.app._playback_message_received(None, message)
        self.pump()

    def start_audio(self, number):
        self.resolve_track(ok=True, streamUrl="https://cf-media.sndcdn.com/a.mp3",
                           protocol="progressive", mimeType="audio/mpeg", track=self.track(number))
        self.app.playback.playing = True
        self.app.playback.state = "playing"
        self.app._playback_changed()
        self.pump()

    def page_starts_playing(self):
        message = mock.Mock()
        message.get_js_value.return_value.to_json.return_value = json.dumps(json.dumps(
            {"key": self.app.page_message_key, "event": "page-play"}))
        self.app._playback_message_received(None, message)
        self.pump()

    def resolved_count(self):
        return sum("__omarchyPlayApiTrack(playbackId" in script for script in self.app.webview.scripts)

    def last_pipeline_state(self):
        return self.app.playback.current.set_state.call_args.args[0]

    def answer_account_lists(self, *pages):
        pages = iter(pages)
        self.app.account_lists.load_token = lambda: "token"
        self.app.account_lists.fetch_page = lambda _source, _cursor: next(pages)
        self.app.account_lists.spawn = lambda worker: worker()

    def test_account_lists_queue_the_tracks_they_loaded(self):
        for source in self.backend.API_TRACK_LISTS:
            with self.subTest(source):
                self.answer_account_lists(([self.track(1), self.track(2)], None))
                self.command(f"tracks:{source}")
                self.command(f"play-in:{source}:soundcloud:tracks:1")
                self.command("next")
                self.assertEqual(self.app.playback.metadata["title"], "T2")
                self.assertEqual(self.app.queue_source, source)

    def test_tracks_loaded_by_scrolling_join_the_queue_when_played(self):
        self.answer_account_lists(([self.track(1)], "next"), ([self.track(2)], None))
        self.command("tracks:history")
        self.command("load-more:history")
        self.command("play-in:history:soundcloud:tracks:2")
        self.assertEqual([track["title"] for track in self.app.queue], ["T1", "T2"])
        self.assertEqual(self.app.queue_index, 1)

    def test_a_history_queue_survives_a_restart(self):
        self.app.track_cache["history"] = [self.track(1), self.track(2)]
        self.command("play-in:history:soundcloud:tracks:2")
        self.app._save_player_state()
        restarted = self.build()
        self.assertEqual((restarted.queue_source, restarted.queue_index), ("history", 1))

    def test_refresh_reloads_an_account_list_that_is_still_fresh(self):
        self.answer_account_lists(([self.track(1)], None), ([self.track(2)], None))
        self.command("tracks:likes")
        self.command("tracks:likes")
        self.assertEqual(self.app.track_cache["likes"], [self.track(1)])
        self.command("refresh:likes")
        self.assertEqual(self.app.track_cache["likes"], [self.track(2)])

    def test_opening_an_account_list_leaves_the_web_player_page_alone(self):
        self.app.webview.uri = "https://soundcloud.com/artist/song"
        self.app.webview.load_uri = mock.Mock()
        self.answer_account_lists(([self.track(1)], None), ([self.track(1)], None))
        self.command("tracks:likes")
        self.command("refresh:likes")
        self.app.webview.load_uri.assert_not_called()

    def test_an_unavailable_track_is_skipped(self):
        self.play_from_likes(3)
        self.resolve_track(ok=False, unavailable=True, error="gone")
        self.assertEqual(self.app.queue_index, 1)
        self.assertEqual(self.app.playback.metadata["playbackId"], "soundcloud:tracks:2")

    def test_a_connection_failure_keeps_the_queue_position(self):
        self.play_from_likes(3)
        self.resolve_track(ok=False, unavailable=False, error="offline")
        self.assertEqual(self.app.queue_index, 0)
        self.assertEqual(self.app.playback.state, "error")

    def test_a_timed_out_resolve_ignores_the_late_reply_and_keeps_the_queue_position(self):
        self.play_from_likes(3)
        waiting = self.app.selection_generation
        self.app._resolution_timed_out(waiting)
        self.pump()
        self.resolve_track(requestId=waiting, ok=True, streamUrl="https://cf-media.sndcdn.com/a.mp3",
                           track=self.track(1))
        self.assertEqual(self.app.playback.state, "error")
        self.assertEqual(self.app.queue_index, 0)

    def test_a_page_without_the_player_hook_does_not_run_through_the_queue(self):
        self.app.webview.track_script_result = False
        self.play_from_likes(5)
        self.assertEqual(self.resolved_count(), 1)
        self.assertEqual(self.app.queue_index, 0)

    def test_a_script_failure_is_reported_instead_of_waiting_for_a_timeout(self):
        self.app.webview.uri = ""
        self.play_from_likes(1)
        self.assertEqual(self.app.playback.state, "error")

    def test_resume_can_be_retried_when_the_page_was_not_ready(self):
        self.app.restored = {"track": self.track(1), "position": 30.0}
        self.app.playback_tracks["soundcloud:tracks:1"] = self.track(1)
        self.app.webview.track_script_result = False
        self.command("play-pause")
        self.app.webview.track_script_result = True
        self.command("play-pause")
        self.assertEqual(self.app.playback.state, "resolving")
        self.assertEqual(self.app.pending_seek, 30.0)

    def test_media_key_pause_never_starts_playback(self):
        self.play_from_likes(1)
        self.start_audio(1)
        self.command("pause")
        self.assertEqual(self.last_pipeline_state(), self.gst.State.PAUSED)
        self.app.playback.playing = False
        self.app.playback.state = "paused"
        self.command("pause")
        self.assertEqual(self.last_pipeline_state(), self.gst.State.PAUSED)
        self.command("play")
        self.assertEqual(self.last_pipeline_state(), self.gst.State.PLAYING)

    def test_pausing_while_a_track_loads_keeps_it_ready_to_resume(self):
        self.play_from_likes(2)
        loading = self.app.selection_generation
        self.command("play-pause")
        self.assertEqual(self.app.playback.state, "idle")
        self.assertNotEqual(self.app.selection_generation, loading)
        self.assertFalse(any("button.click(); return true" in script for script in self.app.webview.scripts))
        self.command("play-pause")
        self.assertEqual(self.app.playback.metadata["playbackId"], "soundcloud:tracks:1")
        self.assertEqual(self.app.playback.state, "resolving")

    def test_web_player_wins_over_a_track_that_is_still_loading(self):
        self.play_from_likes(1)
        self.page_starts_playing()
        self.assertNotEqual(self.app.playback.state, "resolving")
        self.assertFalse(self.app.playback.active)

    def test_web_player_wins_over_a_track_that_is_buffering(self):
        self.play_from_likes(1)
        self.resolve_track(ok=True, streamUrl="https://cf-media.sndcdn.com/a.mp3",
                           protocol="progressive", mimeType="audio/mpeg", track=self.track(1))
        self.page_starts_playing()
        self.assertEqual(self.last_pipeline_state(), self.gst.State.PAUSED)

    def test_a_format_the_player_cannot_decode_is_an_error_not_endless_buffering(self):
        self.play_from_likes(1)
        self.resolve_track(ok=True, streamUrl="https://cf-hls-media.sndcdn.com/a.m3u8",
                           protocol="hls", mimeType="audio/ogg", track=self.track(1))
        self.assertEqual(self.app.playback.state, "error")

    def test_previous_restarts_a_stream_that_cannot_seek(self):
        self.play_from_likes(2, number=2)
        self.start_audio(2)
        self.app.playback.current.query_position.return_value = (True, 30)
        self.app.playback.current.query_duration.return_value = (True, 60)
        self.app.playback.current.seek_simple.return_value = False
        self.command("previous")
        self.assertEqual(self.app.playback.state, "resolving")
        self.assertEqual(self.app.playback.metadata["playbackId"], "soundcloud:tracks:2")

    def test_an_older_search_reply_does_not_replace_the_newer_list(self):
        self.command("search:first")
        self.command("search:second")
        older, newer = (call[2] for call in self.app.webview.functions)
        newer({"tracks": [self.track(2)]})
        older({"tracks": [self.track(1)]})
        self.assertEqual([t["title"] for t in self.app.lists["search"]], ["T2"])

    def saved_state(self):
        self.app._save_player_state()
        return json.loads((self.data_dir / "player.json").read_text())

    def test_volume_change_while_loading_or_failed_keeps_the_saved_track(self):
        self.play_from_likes(2)
        self.command("volume:0.5")
        self.assertEqual(self.saved_state()["track"]["title"], "T1")
        self.resolve_track(ok=False, error="offline")
        self.command("volume:0.4")
        saved = self.saved_state()
        self.assertEqual((saved["track"]["title"], saved["volume"], len(saved["queue"])), ("T1", 0.4, 2))

    def test_a_queued_track_plays_after_the_lookup_cache_dropped_it(self):
        self.play_from_likes(2)
        self.app.playback_tracks.clear()
        self.command("next")
        self.assertEqual(self.app.playback.metadata["title"], "T2")
        self.assertEqual(self.app.playback.state, "resolving")

    def test_previous_skips_backwards_over_an_unavailable_track(self):
        self.play_from_likes(3, number=3)
        self.command("previous")
        self.resolve_track(ok=False, unavailable=True, error="gone")
        self.assertEqual(self.app.playback.metadata["title"], "T1")

    def test_choosing_a_track_renews_the_skip_budget(self):
        self.app.consecutive_unavailable_skips = 25
        self.play_from_likes(3)
        self.resolve_track(ok=False, unavailable=True, error="gone")
        self.assertEqual(self.app.playback.metadata["title"], "T2")

    def test_seeking_before_resuming_moves_the_resume_position(self):
        self.app.restored = {"track": self.track(1), "position": 0.0}
        self.app.playback_tracks["soundcloud:tracks:1"] = self.track(1)
        self.command("seek:0.5")
        self.command("play")
        self.assertEqual(self.app.pending_seek, 30.0)

    def activate_mpris(self):
        self.app._create_window = self.app.hold = mock.Mock()
        self.app.window = self.app.control_server = mock.Mock()
        self.app.do_activate()
        self.app.mpris.connection = mock.Mock()
        self.pump()
        return self.app.mpris

    def call_mpris(self, method, *arguments):
        self.app.mpris._method(None, None, None, self.backend.MPRIS_PLAYER, method,
                               mock.Mock(unpack=lambda: arguments), mock.Mock())
        self.pump()

    def test_repeated_mpris_pause_stays_paused(self):
        self.play_from_likes(1)
        self.start_audio(1)
        self.activate_mpris()
        self.call_mpris("Pause")
        self.app.playback.playing = False
        self.app.playback.state = "paused"
        self.call_mpris("Pause")
        self.assertEqual(self.last_pipeline_state(), self.gst.State.PAUSED)
        self.call_mpris("Play")
        self.assertEqual(self.last_pipeline_state(), self.gst.State.PLAYING)

    def test_mpris_position_requests_for_another_track_are_ignored(self):
        self.play_from_likes(1)
        self.start_audio(1)
        self.app.playback.current.query_duration.return_value = (True, 60)
        self.app.playback.current.query_position.return_value = (True, 1)
        self.activate_mpris()
        self.app._publish_status_once()
        self.call_mpris("SetPosition", "/org/mpris/MediaPlayer2/track/99", 30_000_000)
        self.app.playback.current.seek_simple.assert_not_called()
        self.call_mpris("SetPosition", "/org/mpris/MediaPlayer2/track/1", 30_000_000)
        self.app.playback.current.seek_simple.assert_called_once()

    def test_mpris_announces_position_jumps(self):
        service = self.activate_mpris()
        state = {"title": "T", "playbackId": "soundcloud:tracks:1", "duration": 60.0, "playing": True}
        seeks = lambda: [call.args[4] for call in service.connection.emit_signal.call_args_list
                         if call.args[3] == "Seeked"]
        service.update({**state, "position": 10.0}, "", 1.0)
        service.update({**state, "position": 10.8}, "", 1.0)
        self.assertEqual(seeks(), [])
        service.update({**state, "position": 40.0}, "", 1.0)
        self.assertEqual(seeks(), [(40_000_000,)])

    def web_player(self, playing):
        self.app.webview.page = {"playerPresent": True, "pagePlaying": playing, "title": "Web track"}
        self.app._publish_status_once()

    def test_a_paused_web_track_stays_current_over_an_older_bar_track(self):
        self.play_from_likes(2)
        self.start_audio(1)
        self.web_player(playing=True)
        self.page_starts_playing()
        self.app.playback.playing = False
        self.app.playback.state = "paused"
        self.web_player(playing=False)
        self.assertEqual(self.app._secure_status({
            "playerPresent": True, "pagePlaying": False, "title": "Web track", "url": "https://soundcloud.com/a",
        })["title"], "Web track")
        self.command("play")
        self.assertEqual(self.last_pipeline_state(), self.gst.State.PAUSED)
        self.assertIn("button.click(); return true", self.app.webview.scripts[-2] + self.app.webview.scripts[-1])

    def test_a_bar_track_stays_current_over_paused_web_media(self):
        self.web_player(playing=False)
        self.play_from_likes(1)
        self.command("pause")
        self.command("play")
        self.assertEqual(self.app.playback.metadata["title"], "T1")
        self.assertEqual(self.app.playback.state, "resolving")

    def finish_track(self):
        self.app.playback.playing = False
        self.app.playback.state = "paused"
        self.app.playback.ended = True
        self.app._playback_changed()
        self.pump()

    def reply_with_related(self, *numbers):
        self.app.webview.functions[-1][2]({"tracks": [self.track(number) for number in numbers]})
        self.pump()

    def test_the_last_track_can_be_replayed_when_nothing_is_related(self):
        self.play_from_likes(1)
        self.start_audio(1)
        self.finish_track()
        self.reply_with_related()
        self.command("play")
        self.assertEqual(self.app.playback.state, "resolving")
        self.assertEqual(self.app.playback.metadata["title"], "T1")

    def test_related_tracks_continue_the_queue(self):
        self.play_from_likes(1)
        self.start_audio(1)
        self.finish_track()
        self.reply_with_related(7)
        self.assertEqual(self.app.playback.metadata["title"], "T7")

    def test_related_tracks_do_not_start_after_the_user_moved_on(self):
        for move_on in (self.page_starts_playing, lambda: self.command("pause")):
            self.play_from_likes(1)
            self.start_audio(1)
            self.finish_track()
            move_on()
            self.reply_with_related(7)
            self.assertNotEqual(self.app.playback.state, "resolving")

    def test_previous_restarts_a_restored_track_before_leaving_it(self):
        self.app.queue = [self.track(1), self.track(2)]
        self.app.queue_index = 1
        self.app.restored = {"track": self.track(2), "position": 30.0}
        self.command("previous")
        self.assertEqual((self.app.queue_index, self.app.restored["position"]), (1, 0.0))

    def test_mixes_wait_for_a_page_that_is_still_navigating(self):
        send = self.command("mixes")
        self.app.webview.functions[-1][2]({"tracks": [], "collections": [], "error": "SoundCloud is still loading"})
        send.assert_not_called()

    def test_refreshing_mixes_reloads_the_page_they_come_from(self):
        self.app.webview.load_uri = mock.Mock()
        self.command("refresh:mixes")
        self.app.webview.load_uri.assert_called_once_with("https://soundcloud.com/discover")

    def test_the_largest_valid_queue_can_be_saved(self):
        longest = {**self.track(1), "title": "\N{CJK UNIFIED IDEOGRAPH-97F3}" * 170,
                   "url": "https://soundcloud.com/" + "a" * 2000,
                   "artUrl": "https://i1.sndcdn.com/" + "a" * 2000}
        self.app.queue = [{**longest, "playbackId": f"soundcloud:tracks:{n}"} for n in range(1, 101)]
        self.app.queue_index = 0
        self.app.restored = {"track": self.app.queue[0], "position": 0.0}
        self.assertEqual(len(self.saved_state()["queue"]), 100)

    def test_mpris_position_outside_the_track(self):
        self.play_from_likes(2)
        self.start_audio(1)
        self.app.playback.current.query_duration.return_value = (True, 60)
        self.app.playback.current.query_position.return_value = (True, 50)
        self.activate_mpris()
        self.app._publish_status_once()
        self.call_mpris("SetPosition", "/org/mpris/MediaPlayer2/track/1", 90_000_000)
        self.app.playback.current.seek_simple.assert_not_called()
        self.call_mpris("Seek", 20_000_000)
        self.assertEqual(self.app.playback.metadata["title"], "T2")

    def test_messages_from_other_pages_are_ignored(self):
        self.play_from_likes(1)
        self.start_audio(1)
        forged = mock.Mock()
        forged.get_js_value.return_value.to_json.return_value = json.dumps(json.dumps(
            {"key": "", "event": "page-play", "source": "home", "reset": True, "tracks": [self.track(9)]}))
        self.app._playback_message_received(None, forged)
        self.app._tracks_message_received(None, forged)
        self.assertFalse(self.app.page_playing)
        self.assertNotIn("home", self.app.track_cache)

    def test_provider_cookies_do_not_crowd_out_the_soundcloud_session(self):
        def cookie(domain):
            return mock.Mock(
                get_domain=lambda: domain, get_name=lambda: "session", get_value=lambda: "value",
                get_path=lambda: "/", get_expires=lambda: None)

        manager = mock.Mock()
        manager.get_all_cookies_finish.return_value = (
            [cookie(".google.com")] * self.backend.MAX_COOKIES + [cookie(".soundcloud.com")])
        with mock.patch.object(self.backend.CookieStore, "save") as save:
            self.app._cookies_collected(manager, None, None)
        self.assertEqual([record["domain"] for record in save.call_args.args[0]], [".soundcloud.com"])

    def test_browsing_other_lists_keeps_home_rows_playable(self):
        self.app.track_cache = {"home": [self.track(1)]}
        self.app.playback_tracks = {}
        self.command("play:soundcloud:tracks:1")
        self.assertEqual(self.app.playback.state, "resolving")

    def test_resume_uses_the_length_of_the_stream_that_plays(self):
        self.app.restored = {"track": {**self.track(1), "durationMs": 200_000}, "position": 20.0}
        self.command("play")
        self.start_audio(1)
        with mock.patch.object(self.app.playback, "_query_time", return_value=100.0), \
                mock.patch.object(self.app.playback, "seek", return_value=True) as seek:
            self.app.pending_seek = 20.0
            self.app.playback.playing = True
            self.app._playback_changed()
        seek.assert_called_once_with(0.2)

    def test_mpris_answers_before_the_first_status(self):
        service = self.activate_mpris()
        self.assertIsNotNone(service._get(None, None, None, self.backend.MPRIS_PLAYER, "PlaybackStatus"))

    def test_mpris_refuses_property_writes_it_cannot_apply(self):
        service = self.activate_mpris()
        with mock.patch.object(self.app, "_run_internal") as run:
            for name, value in (("Rate", 2.0), ("Volume", float("nan"))):
                self.assertFalse(service._set(
                    None, None, None, self.backend.MPRIS_PLAYER, name, mock.Mock(unpack=lambda: value)))
        run.assert_not_called()

    def test_a_seek_that_is_not_a_number_is_refused(self):
        self.play_from_likes(1)
        self.start_audio(1)
        self.command("seek:nan")
        self.app.playback.current.seek_simple.assert_not_called()

    def test_skipping_on_the_web_player_drops_a_track_without_a_queue(self):
        self.app.playback_tracks = {"soundcloud:tracks:1": self.track(1)}
        self.command("play:soundcloud:tracks:1")
        self.assertEqual(self.app.queue, [])
        resolving = self.app.selection_generation
        self.command("next")
        self.resolve_track(ok=False, requestId=resolving)
        self.assertEqual(self.app.playback.state, "idle")

    def test_a_mix_still_opens_after_the_page_reloaded(self):
        self.command("mixes")
        self.app.webview.functions[-1][2]({"collections": [
            {"kind": "mix", "id": 1, "title": "Your Mix 1", "subtitle": "", "artUrl": "",
             "url": "https://soundcloud.com/discover", "trackIds": [3, 2]},
        ]})
        self.command("open:mix:1")
        arguments = self.app.webview.functions[-1][1]
        self.assertEqual(json.loads(arguments["trackIds"]), [3, 2])


if __name__ == "__main__":
    unittest.main()
