"""GStreamer playback and private media / HLS fetching."""
from __future__ import annotations

import concurrent.futures
import json
import re
import threading
import time
from dataclasses import dataclass
from http.client import HTTPException
from typing import cast
from urllib.parse import urljoin, urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .backend_constants import *  # noqa: F403
from .validate import _bounded_string

def missing_gstreamer_packages(find) -> list[str]:
    return [
        package for package, elements in GSTREAMER_PACKAGE_ELEMENTS
        if not all(find(name) for name in elements)
    ]

def install_hint(packages: list[str]) -> str:
    return f"Missing {', '.join(packages)}. Run: omarchy pkg add {' '.join(packages)}"

def dependency_check() -> dict[str, object]:
    result: dict[str, object] = {
        "python_gobject": False,
        "gtk": "3.0",
        "webkit2": "4.1",
        "gstreamer_autoaudiosink": False,
        "gstreamer_aac_decoder": False,
        "gstreamer_playback_elements": False,
        "ok": False,
    }
    try:
        import gi
    except ImportError:
        result["error"] = install_hint(["python-gobject"])
        return result
    result["python_gobject"] = True
    missing_libraries = []
    for namespace, version, package in (
        ("Gtk", "3.0", "gtk3"), ("WebKit2", "4.1", "webkit2gtk-4.1"), ("Gst", "1.0", "gstreamer"),
    ):
        try:
            gi.require_version(namespace, version)
        except ValueError:
            missing_libraries.append(package)
    if missing_libraries:
        result["error"] = install_hint(missing_libraries)
        return result
    try:
        from gi.repository import Gst, Gtk, WebKit2  # noqa: F401

        Gst.init(None)
        find = lambda name: bool(Gst.ElementFactory.find(name))
        result["gstreamer_autoaudiosink"] = find("autoaudiosink")
        result["gstreamer_aac_decoder"] = find("avdec_aac")
        result["gstreamer_playback_elements"] = all(
            find(name) for name in GSTREAMER_PACKAGE_ELEMENTS[0][1]
        )
        missing_packages = missing_gstreamer_packages(find)
        if missing_packages:
            result["error"] = install_hint(missing_packages)
        result["ok"] = not missing_packages
    except (ImportError, ValueError) as exc:
        result["error"] = str(exc)
    return result

def _load_gi():
    import gi

    gi.require_version("Gst", "1.0")
    gi.require_version("Gtk", "3.0")
    gi.require_version("Soup", "3.0")
    gi.require_version("WebKit2", "4.1")
    from gi.repository import Gio, GLib, Gst, Gtk, Soup, WebKit2

    return Gio, GLib, Gst, Gtk, Soup, WebKit2

def validate_stream_uri(uri: object) -> str | None:
    value = _bounded_string(uri, 8192)
    if value is None:
        return None
    try:
        parsed = urlparse(value)
        port = parsed.port
    except (TypeError, ValueError):
        return None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
    ):
        return None
    host = parsed.hostname.lower().rstrip(".")
    if not (host.endswith(".sndcdn.com") or host.endswith(".soundcloud.cloud")):
        return None
    return value

class _NoMediaRedirect(HTTPRedirectHandler):
    def redirect_request(self, _req, _fp, _code, _msg, _headers, _newurl):
        return None

def _set_media_response_timeout(response, timeout: float) -> None:
    candidates = (
        getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None),
        getattr(getattr(response, "fp", None), "_sock", None),
    )
    for candidate in candidates:
        if candidate is not None and hasattr(candidate, "settimeout"):
            candidate.settimeout(timeout)
            return

def fetch_private_media(
    uri: str,
    maximum: int,
    *,
    deadline: float | None = None,
    cancelled=lambda: False,
) -> bytes:
    if cancelled():
        raise concurrent.futures.CancelledError
    remaining = 15.0 if deadline is None else deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("media operation deadline exceeded")
    validated = validate_stream_uri(uri)
    if validated is None:
        raise ValueError("invalid media URL")
    request = Request(validated, headers={"User-Agent": "Mozilla/5.0"})
    with _media_opener.open(request, timeout=min(15.0, remaining)) as response:
        if cancelled():
            raise concurrent.futures.CancelledError
        if validate_stream_uri(response.geturl()) is None:
            raise ValueError("invalid media response URL")
        length = response.headers.get("Content-Length")
        if length and int(length) > maximum:
            raise ValueError("media response too large")
        data = bytearray()
        while len(data) <= maximum:
            if cancelled():
                raise concurrent.futures.CancelledError
            remaining = 15.0 if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("media operation deadline exceeded")
            _set_media_response_timeout(response, min(15.0, remaining))
            read = getattr(response, "read1", None)
            chunk_size = min(64 * 1024, maximum + 1 - len(data))
            part = cast(
                bytes,
                read(chunk_size) if callable(read) else response.read(min(1, chunk_size)),
            )
            if not part:
                break
            data.extend(part)
    if cancelled():
        raise concurrent.futures.CancelledError
    if deadline is not None and time.monotonic() > deadline:
        raise TimeoutError("media operation deadline exceeded")
    if len(data) > maximum:
        raise ValueError("media response too large")
    return bytes(data)

@dataclass(frozen=True)
class HlsPlaylist:
    init_uri: str | None
    # Each segment's address and the second of the track it starts at.
    segments: list[tuple[str, float]]
    duration: float

    def index_at(self, seconds: float) -> int:
        started = [i for i, (_uri, start) in enumerate(self.segments) if start <= seconds]
        return started[-1] if started else 0

def fetch_hls_playlist(
    uri: str,
    depth: int = 0,
    *,
    deadline: float | None = None,
    cancelled=lambda: False,
) -> HlsPlaylist:
    if depth > 2:
        raise ValueError("nested HLS playlist")
    text = fetch_private_media(
        uri, MAX_HLS_PLAYLIST_BYTES, deadline=deadline, cancelled=cancelled
    ).decode("utf-8")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    media_lines = [line for line in lines if not line.startswith("#")]
    if not media_lines:
        raise ValueError("empty HLS playlist")
    if any(line.startswith("#EXT-X-STREAM-INF") for line in lines):
        return fetch_hls_playlist(
            urljoin(uri, media_lines[0]), depth + 1, deadline=deadline, cancelled=cancelled
        )
    init_uri = None
    segments = []
    start = duration = 0.0
    for line in lines:
        if line.startswith("#EXTINF:"):
            duration = float(line.removeprefix("#EXTINF:").split(",")[0])
        elif line.startswith("#EXT-X-MAP:"):
            match = re.search(r'URI="([^"]+)"', line)
            if match is None or init_uri is not None:
                raise ValueError("unsupported HLS initialization")
            init_uri = urljoin(uri, match[1])
        elif line.startswith("#EXT-X-KEY:") and "METHOD=NONE" not in line:
            raise ValueError("encrypted HLS playlist")
        elif not line.startswith("#"):
            segments.append((urljoin(uri, line), start))
            start += duration
        if "BYTERANGE" in line and line.startswith("#"):
            raise ValueError("unsupported HLS byte range")
    addresses = [address for address, _start in segments] + ([init_uri] if init_uri else [])
    if len(segments) > MAX_HLS_SEGMENTS or any(
        validate_stream_uri(address) is None for address in addresses
    ):
        raise ValueError("invalid HLS segments")
    return HlsPlaylist(init_uri, segments, start)

class HlsDemand:
    """What an appsrc asks for, handed from GStreamer's threads to the feeding thread."""

    def __init__(self):
        self._changed = threading.Condition()
        self._wanted = False
        self._closed = False
        self._seek_seconds: float | None = None
        self.track_seconds = 0.0

    def want(self) -> None:
        with self._changed:
            self._wanted = True
            self._changed.notify()

    def seek(self, seconds: float) -> None:
        with self._changed:
            self._seek_seconds = seconds
            # appsrc drops what is queued after a seek, then asks again.
            self._wanted = False
            self._changed.notify()

    def close(self) -> None:
        with self._changed:
            self._closed = True
            self._changed.notify()

    def wait(self) -> tuple[bool, float | None]:
        """Block until data is wanted. Returns (still open, newly sought second)."""
        with self._changed:
            self._changed.wait_for(lambda: self._closed or self._wanted)
            sought, self._seek_seconds = self._seek_seconds, None
            self._wanted = False
            return not self._closed, sought

    def deliver(self, push) -> bool:
        """Run push unless a seek or close made its data stale. Returns whether it was taken."""
        with self._changed:
            if self._closed or self._seek_seconds is not None:
                return False
            return push()

def soundcloud_api_request(method: str, path: str, token: str, maximum: int = 256 * 1024) -> object:
    """Call SoundCloud's private web API directly with the signed-in session token."""
    if not path.startswith("/") or method not in {"GET", "PUT", "DELETE"}:
        raise ValueError("invalid API request")
    request = Request(
        "https://api-v2.soundcloud.com" + path,
        method=method,
        headers={
            "Authorization": "OAuth " + token,
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0",
        },
    )
    try:
        with _api_opener.open(request, timeout=10.0) as response:
            data = response.read(maximum + 1)
    except HTTPException as error:
        raise OSError("SoundCloud API response was cut short") from error
    if len(data) > maximum:
        raise ValueError("API response too large")
    return json.loads(data) if data.strip() else None

class GstPlayback:
    def __init__(self, Gst, on_change, schedule=lambda callback, *args: callback(*args)):
        self.Gst = Gst
        Gst.init(None)
        self.current = None
        self.on_change = on_change
        self.schedule = schedule
        self.active = False
        self.playing = False
        self.state = "idle"
        self.has_started = False
        self.metadata: dict[str, object] = {}
        self.error = ""
        self.track_unavailable = False
        self.generation = 0
        self.volume = 1.0
        self.ended = False
        self.bus_watches = {}
        self.hls_demand: HlsDemand | None = None
        self.hls_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=HLS_MAX_WORKERS,
            thread_name_prefix="soundcloud-hls",
        )
        self.hls_slots = threading.BoundedSemaphore(HLS_MAX_WORKERS)

    def _watch_bus(self, pipeline, generation: int) -> None:
        bus = pipeline.get_bus()
        bus.add_signal_watch()
        handler = bus.connect("message", self._message, pipeline, generation)
        self.bus_watches[id(pipeline)] = (bus, handler)

    def _message(self, _bus, message, pipeline, generation):
        if pipeline is not self.current or generation != self.generation:
            return
        if message.type == self.Gst.MessageType.ERROR:
            self.stop("SoundCloud could not play this track", track_unavailable=True)
        elif message.type == self.Gst.MessageType.EOS:
            self.playing = False
            self.state = "paused"
            self.ended = True
            self.on_change()
        elif message.type == self.Gst.MessageType.STATE_CHANGED and message.src == self.current:
            _old, current, _pending = message.parse_state_changed()
            self.playing = current == self.Gst.State.PLAYING
            if self.playing:
                self.has_started = True
                self.state = "playing"
            elif current == self.Gst.State.PAUSED:
                self.state = "paused" if self.has_started else "buffering"
            self.on_change()

    def _stop_current(self) -> None:
        self.generation += 1
        previous = self.current
        self.current = None
        if self.hls_demand is not None:
            self.hls_demand.close()
            self.hls_demand = None
        if previous is None:
            return
        watch = self.bus_watches.pop(id(previous), None)
        if watch:
            bus, handler = watch
            bus.disconnect(handler)
            bus.remove_signal_watch()
        previous.set_state(self.Gst.State.NULL)

    def stop(self, error: str = "", track_unavailable: bool = False) -> None:
        self._stop_current()
        self.active = False
        self.playing = False
        self.has_started = False
        # Keep the failed track's id so the popup can show the error on its row.
        self.metadata = (
            {"playbackId": self.metadata.get("playbackId", "")} if error else {}
        )
        self.error = error[:128]
        self.track_unavailable = track_unavailable
        self.state = "error" if self.error else "idle"
        self.on_change()

    def set_volume(self, volume: float) -> bool:
        self.volume = max(0.0, min(1.0, float(volume)))
        if self.current is None:
            return True
        element = self.current.get_by_name("volume") if hasattr(self.current, "get_by_name") else None
        target = element if element is not None else self.current
        try:
            target.set_property("volume", self.volume)
        except (TypeError, ValueError):
            return False
        return True

    def begin(self, metadata: dict[str, object]) -> int:
        self._stop_current()
        self.ended = False
        self.active = False
        self.playing = False
        self.has_started = False
        self.metadata = dict(metadata)
        self.error = ""
        self.track_unavailable = False
        self.state = "resolving"
        self.on_change()
        return self.generation

    def play(
        self,
        uri: str,
        metadata: dict[str, object],
        protocol: str = "",
        mime_type: str = "",
    ) -> bool:
        self.metadata = dict(metadata)
        self.error = ""
        self.active = True
        self.playing = False
        self.has_started = False
        self.ended = False
        self.state = "buffering"
        # A fixed chain per format: GStreamer's own HLS player and playbin follow
        # redirects and playlist links to any host.
        source_element = HLS_SOURCE if protocol == "hls" else PROGRESSIVE_SOURCE
        decoder = MP4_DECODER if mime_type == "audio/mp4" else MP3_DECODER
        try:
            pipeline = self.Gst.parse_launch(
                f"{source_element} ! {decoder} ! audioconvert ! audioresample ! "
                f"volume name=volume volume={self.volume!r} ! autoaudiosink"
            )
        except Exception:
            return self._fail("SoundCloud could not initialize audio playback")
        source = pipeline.get_by_name("source")
        self.current = pipeline
        self._watch_bus(pipeline, self.generation)
        if protocol == "hls":
            if not self.hls_slots.acquire(blocking=False):
                self._stop_current()
                return self._fail("SoundCloud playback is busy")
            demand = self.hls_demand = HlsDemand()
            source.connect("need-data", lambda *_args: demand.want())
            source.connect("seek-data", lambda _source, time_ns: demand.seek(time_ns / self.Gst.SECOND) or True)
        else:
            source.set_property("location", uri)
        if pipeline.set_state(self.Gst.State.PLAYING) == self.Gst.StateChangeReturn.FAILURE:
            if protocol == "hls":
                self.hls_slots.release()
            self._stop_current()
            return self._fail("SoundCloud could not play this track", track_unavailable=True)
        if protocol == "hls":
            self.hls_executor.submit(self._feed_hls_bounded, self.generation, source, uri, demand)
        return True

    def _fail(self, message: str, track_unavailable: bool = False) -> bool:
        self.active = False
        self.error = message[:128]
        self.track_unavailable = track_unavailable
        self.state = "error"
        self.on_change()
        return False

    def _feed_hls_bounded(self, generation: int, source, uri: str, demand: HlsDemand) -> None:
        try:
            self._feed_hls(generation, source, uri, demand)
        finally:
            self.hls_slots.release()

    def _feed_hls(self, generation: int, source, uri: str, demand: HlsDemand) -> None:
        cancelled = lambda: generation != self.generation

        # Waiting for demand lasts as long as the audio plays, so only fetches are timed.
        def fetch(address: str) -> bytes:
            return fetch_private_media(
                address,
                4 * 1024 * 1024,
                deadline=time.monotonic() + HLS_OPERATION_SECONDS,
                cancelled=cancelled,
            )

        def push(parts: list[bytes], start: float) -> bool:
            for data in parts:
                buffer = self.Gst.Buffer.new_allocate(None, len(data), None)
                buffer.fill(0, data)
                buffer.pts = int(start * self.Gst.SECOND)
                result = source.emit("push-buffer", buffer)
                if result == self.Gst.FlowReturn.FLUSHING:
                    return False
                if result != self.Gst.FlowReturn.OK:
                    raise RuntimeError("audio pipeline rejected data")
            return True

        try:
            playlist = fetch_hls_playlist(
                uri, deadline=time.monotonic() + HLS_OPERATION_SECONDS, cancelled=cancelled
            )
            demand.track_seconds = playlist.duration
            init = [fetch(playlist.init_uri)] if playlist.init_uri else []
            index = 0
            needs_init = True
            while True:
                still_open, sought = demand.wait()
                if not still_open:
                    return
                if sought is not None:
                    index = playlist.index_at(sought)
                    needs_init = True
                if index == len(playlist.segments):
                    demand.deliver(lambda: source.emit("end-of-stream"))
                    continue
                address, start = playlist.segments[index]
                parts = (init if needs_init else []) + [fetch(address)]
                if demand.deliver(lambda: push(parts, start)):
                    index += 1
                    needs_init = False
        except (OSError, RuntimeError, TimeoutError, UnicodeError, ValueError,
                concurrent.futures.CancelledError):
            if generation == self.generation:
                self.schedule(self._hls_failed, generation)

    def _hls_failed(self, generation: int) -> bool:
        if generation == self.generation:
            self.stop("SoundCloud could not stream this track", track_unavailable=True)
        return False

    def toggle(self) -> bool:
        if not self.active:
            return False
        target = self.Gst.State.PAUSED if self.playing else self.Gst.State.PLAYING
        return self.current.set_state(target) != self.Gst.StateChangeReturn.FAILURE

    def pause(self) -> bool:
        if not self.active or self.current is None:
            return False
        if self.state == "buffering":
            self.has_started = True
            self.state = "paused"
            self.on_change()
        return self.current.set_state(self.Gst.State.PAUSED) != self.Gst.StateChangeReturn.FAILURE

    def seek(self, ratio: float) -> bool:
        if not self.active:
            return False
        duration = self.duration()
        if duration <= 0:
            return False
        return bool(self.current.seek_simple(
            self.Gst.Format.TIME,
            self.Gst.SeekFlags.FLUSH | self.Gst.SeekFlags.KEY_UNIT,
            int(duration * max(0.0, min(1.0, ratio)) * self.Gst.SECOND),
        ))

    def duration(self) -> float:
        # GStreamer only knows the length of the HLS segment it is reading.
        measured = (
            self.hls_demand.track_seconds if self.hls_demand
            else self._query_time("query_duration")
        )
        return measured or float(self.metadata.get("durationMs", 0) or 0) / 1000

    def _query_time(self, method: str) -> float:
        try:
            ok, value = getattr(self.current, method)(self.Gst.Format.TIME)
            return value / self.Gst.SECOND if ok and value >= 0 else 0.0
        except (AttributeError, TypeError, ValueError):
            return 0.0

    def status(self) -> dict[str, object]:
        if not self.active:
            return {
                "playerPresent": False,
                "playbackState": self.state,
                "playing": False,
                "playbackId": str(self.metadata.get("playbackId", "")),
                "title": str(self.metadata.get("title", "")),
                "artist": str(self.metadata.get("artist", "")),
                "artUrl": "",
                "duration": 0.0,
                "position": 0.0,
                "waveform": [],
                **({"error": self.error} if self.error else {}),
            }
        duration = self.duration()
        return {
            "playerPresent": True,
            "playbackState": self.state,
            "playing": self.playing,
            "playbackId": str(self.metadata.get("playbackId", "")),
            "title": str(self.metadata.get("title", "")),
            "artist": str(self.metadata.get("artist", "")),
            "artUrl": str(self.metadata.get("artUrl", "")),
            "duration": duration,
            "position": self._query_time("query_position"),
            "waveform": list(self.metadata.get("waveform", [])),
            **({"error": self.error} if self.error else {}),
        }

    def close(self) -> None:
        self._stop_current()
        self.hls_executor.shutdown(wait=False, cancel_futures=True)

_media_opener = build_opener(ProxyHandler({}), _NoMediaRedirect)

_api_opener = build_opener(ProxyHandler({}), _NoMediaRedirect)
