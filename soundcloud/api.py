"""The signed-in account's likes and play history over SoundCloud's HTTP API."""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from typing import cast
from urllib.parse import urlparse

from .backend_constants import *  # noqa: F403
from .commands import merge_track_pages
from .media import soundcloud_api_request
from .validate import _truncate_utf8, validate_tracks_payload

class BotCheckRequired(OSError):
    """SoundCloud's bot protection answered with a captcha instead of the API."""

def track_from_entry(item: object) -> dict[str, object] | None:
    """Turn one likes or play-history entry into a track row, or None if unusable."""
    track = item.get("track") if isinstance(item, dict) else None
    if not isinstance(track, dict):
        return None
    track_id, duration = track.get("id"), track.get("duration")
    title, permalink = track.get("title"), track.get("permalink_url")
    if (isinstance(track_id, bool) or not isinstance(track_id, int) or track_id <= 0
            or isinstance(duration, bool) or not isinstance(duration, int)
            or not isinstance(title, str) or not title.strip()
            or not isinstance(permalink, str) or not permalink):
        return None
    user = track.get("user") if isinstance(track.get("user"), dict) else {}
    publisher = track.get("publisher_metadata") if isinstance(track.get("publisher_metadata"), dict) else {}
    artist = user.get("username") or user.get("full_name") or publisher.get("artist") or ""
    art_url = track.get("artwork_url") or user.get("avatar_url") or ""
    validated = validate_tracks_payload({"tracks": [{
        "playbackId": f"soundcloud:tracks:{track_id}",
        "title": _truncate_utf8(title.strip(), MAX_TITLE_BYTES),
        "artist": _truncate_utf8(str(artist), MAX_ARTIST_BYTES),
        "url": permalink,
        "artUrl": _truncate_utf8(str(art_url), MAX_URL_BYTES),
        "playCount": track.get("playback_count"),
        "durationMs": duration,
    }]})
    return validated["tracks"][0] if validated is not None else None

class TrackLikes:
    """The signed-in account's liked tracks, read over the private API.

    Writes go through `write` because SoundCloud's bot protection rejects
    like/unlike requests that do not come from its own web page.
    """

    RETRY_SECONDS = 60.0
    MAX_LIKE_PAGES = 50
    PAGE_SIZE = 24

    def __init__(self, load_token, write, request=soundcloud_api_request, spawn=None):
        self.load_token = load_token
        self.write = write
        self.request = request
        self.spawn = spawn or (lambda target: threading.Thread(target=target, daemon=True).start())
        self.lock = threading.Lock()
        self.token: str | None = None
        self.user_id: int | None = None
        self.liked_ids: set[int] | None = None
        self.list_account: tuple[str, int] | None = None
        self.loading = False
        self.last_attempt = -math.inf

    def _signed_in_token(self) -> str:
        token = self.load_token()
        if not token:
            raise PermissionError("not signed in")
        return token

    def _request_user_id(self, token: str) -> int:
        me = self.request("GET", "/me", token)
        user_id = me.get("id") if isinstance(me, dict) else None
        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
            raise ValueError("invalid account response")
        return user_id

    def _session(self) -> str:
        token = self._signed_in_token()
        if token != self.token:
            self.token, self.user_id, self.liked_ids = token, None, None
        if self.user_id is None:
            self.user_id = self._request_user_id(token)
        if self.liked_ids is None:
            liked_ids = set()
            path = "/me/track_likes/ids?limit=200"
            # SoundCloud pages these 200 at a time; stop at 10,000 likes.
            for _page in range(self.MAX_LIKE_PAGES):
                payload = self.request("GET", path, token, 1024 * 1024)
                ids = payload.get("collection") if isinstance(payload, dict) else None
                if not isinstance(ids, list):
                    raise ValueError("invalid likes response")
                liked_ids.update(
                    value for value in ids
                    if isinstance(value, int) and not isinstance(value, bool) and value > 0
                )
                next_href = payload.get("next_href")
                parsed = urlparse(next_href) if isinstance(next_href, str) else None
                if (not ids or parsed is None or parsed.scheme != "https"
                        or parsed.netloc != "api-v2.soundcloud.com"
                        or parsed.path != "/me/track_likes/ids"):
                    break
                path = parsed.path + "?" + parsed.query
            self.liked_ids = liked_ids
        return token

    def tracks_page(self, source: str, cursor: str | None = None) -> tuple[list[dict[str, object]], str | None]:
        """One page of an `API_TRACK_LISTS` list, newest first, and the cursor for the next page.

        `cursor` is only ever a value this method returned earlier. It never takes `lock`,
        which is held for as long as it takes to read every liked ID.
        """
        token = self._signed_in_token()
        account = self.list_account
        if account is None or account[0] != token:
            account = self.list_account = (token, self._request_user_id(token))
        list_path = API_TRACK_LISTS[source].format(user_id=account[1])
        payload = self.request(
            "GET", cursor or f"{list_path}?limit={self.PAGE_SIZE}", token, 2 * 1024 * 1024
        )
        items = payload.get("collection") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            raise ValueError(f"invalid {source} response")
        tracks = [track for track in map(track_from_entry, items) if track is not None]
        next_href = payload.get("next_href")
        parsed = urlparse(next_href) if isinstance(next_href, str) else None
        if (not items or parsed is None or parsed.scheme != "https"
                or parsed.netloc != "api-v2.soundcloud.com" or parsed.path != list_path):
            return tracks, None
        return tracks, parsed.path + "?" + parsed.query

    def is_liked(self, track_id: int) -> bool | None:
        liked_ids = self.liked_ids
        return None if liked_ids is None else track_id in liked_ids

    def load_in_background(self, on_loaded) -> None:
        now = time.monotonic()
        if self.liked_ids is not None or self.loading or now - self.last_attempt < self.RETRY_SECONDS:
            return
        self.loading = True
        self.last_attempt = now

        def worker():
            try:
                with self.lock:
                    self._session()
                on_loaded()
            except (OSError, ValueError):
                pass
            finally:
                self.loading = False

        self.spawn(worker)

    def set_liked(self, track_id: int, liked: bool) -> None:
        with self.lock:
            token = self._session()
            self.write(cast(int, self.user_id), track_id, liked, token)
            liked_ids = cast(set[int], self.liked_ids)
            if liked:
                liked_ids.add(track_id)
            else:
                liked_ids.discard(track_id)

@dataclass
class AccountListState:
    """Paging progress of one account list; `loaded_at` is when its first page was requested."""

    cursor: str | None = None
    loading: bool = False
    loaded_at: float = -math.inf
    outdated_at: float = -math.inf

class AccountTrackLists:
    """Loads, caches and refreshes the `API_TRACK_LISTS` of the signed-in account.

    Every method runs on the main thread; only `fetch_page` runs on a worker.
    """

    MAX_PAGES_WITHOUT_NEW_TRACKS = 5

    def __init__(self, load_token, fetch_page, tracks, publish, schedule, spawn=None, clock=time.monotonic):
        self.load_token = load_token
        self.fetch_page = fetch_page
        self.tracks = tracks
        self.publish = publish
        self.schedule = schedule
        self.spawn = spawn or (lambda target: threading.Thread(target=target, daemon=True).start())
        self.clock = clock
        self.token: str | None = None
        self.states = {source: AccountListState() for source in API_TRACK_LISTS}

    def _follow_account(self) -> None:
        token = self.load_token()
        if token == self.token:
            return
        if self.token is not None:
            for source in API_TRACK_LISTS:
                self.tracks.pop(source, None)
                self.publish(source, [], True, False, 0, "")
        self.token = token
        self.states = {source: AccountListState() for source in API_TRACK_LISTS}

    def open(self, source: str, force: bool = False) -> tuple[list[dict[str, object]], bool]:
        """The cached tracks, refreshed in the background when old, and whether to wait for them."""
        self._follow_account()
        state = self.states[source]
        if (force or state.loaded_at <= state.outdated_at
                or self.clock() - state.loaded_at > API_LIST_REFRESH_SECONDS):
            self._load(source, reset=True)
        tracks = self.tracks.get(source, [])
        return tracks, state.loading and not tracks

    def load_more(self, source: str) -> tuple[bool, bool]:
        """Whether a next page started loading, and whether there is one."""
        self._follow_account()
        has_more = self.states[source].cursor is not None
        return has_more and self._load(source, reset=False), has_more

    def mark_outdated(self, source: str) -> None:
        self.states[source].outdated_at = self.clock()

    def _load(self, source: str, reset: bool) -> bool:
        state = self.states[source]
        if state.loading:
            return False
        state.loading = True
        cursor = None if reset else state.cursor
        self._fetch(source, state, reset, self.clock(), cursor, self.MAX_PAGES_WITHOUT_NEW_TRACKS)
        return True

    def _fetch(self, source, state, reset, started_at, cursor, pages_left) -> None:
        def worker():
            tracks, next_cursor, error = [], None, ""
            try:
                tracks, next_cursor = self.fetch_page(source, cursor)
            except PermissionError:
                error = f"Sign in to SoundCloud to see your {source}"
            except (OSError, ValueError):
                error = f"Could not load your {source}"
            self.schedule(
                self._loaded, source, state, reset, started_at, pages_left - 1, tracks, next_cursor, error
            )

        self.spawn(worker)

    def _loaded(self, source, state, reset, started_at, pages_left, tracks, next_cursor, error) -> bool:
        if state is not self.states[source]:
            return False
        existing = self.tracks.get(source, [])
        if error:
            state.loading = False
            self.publish(source, existing, False, state.cursor is not None, 0, error)
            return False
        merged = merge_track_pages(existing, tracks, reset=reset)
        added_count = len(merged) - (0 if reset else len(existing))
        if added_count == 0 and next_cursor and pages_left:
            self._fetch(source, state, reset, started_at, next_cursor, pages_left)
            return False
        state.loading = False
        state.cursor = next_cursor if len(merged) < MAX_TRACKS and added_count > 0 else None
        if reset:
            state.loaded_at = started_at
        self.tracks[source] = merged
        self.publish(source, merged, reset, state.cursor is not None, added_count, "")
        return False
