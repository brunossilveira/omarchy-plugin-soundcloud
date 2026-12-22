"""Shared constants for the SoundCloud backend."""
from __future__ import annotations

APP_ID = "com.github.brunosilveira.OmarchySoundCloud"
APP_NAME = "SoundCloud"
START_URI = "https://soundcloud.com/you/likes"
MAX_REQUEST_BYTES = 4096
MAX_RESPONSE_BYTES = 524288
MAX_TITLE_BYTES = 512
MAX_ARTIST_BYTES = 256
MAX_URL_BYTES = 2048
MAX_TRACKS = 100
API_LIST_REFRESH_SECONDS = 60.0
# Track lists read straight from the account API, with each list's first-page path.
API_TRACK_LISTS = {
    "likes": "/users/{user_id}/track_likes",
    "history": "/me/play-history/tracks",
}
TRACK_SOURCES = ("home", "feed", *API_TRACK_LISTS)
QUEUE_SOURCES = (*TRACK_SOURCES, "search", "collection")
MAX_LISTED_TRACKS = MAX_TRACKS * len(QUEUE_SOURCES)
MAX_PLAY_COUNT = 10**12
MAX_TRACK_DURATION_MS = 7 * 24 * 60 * 60 * 1000
MAX_ARTWORK_BYTES = 131072
MAX_ARTWORK_PIXELS = 1024 * 1024
LIST_ARTWORK_BYTES = 32768
LIST_ARTWORK_PIXELS = 512 * 512
LIST_ARTWORK_DIMENSION = 512
MAX_COOKIE_STORE_BYTES = 512 * 1024
MAX_TRACK_CACHE_BYTES = 1024 * 1024
MAX_COOKIES = 256
MAX_CLIENTS = 8
MAX_PENDING_DISPATCHES = 32
MAX_EVENT_LOG_BYTES = 512 * 1024
CLIENT_TIMEOUT_SECONDS = 5.0
CLIENT_IDLE_SECONDS = 60.0
SEND_TIMEOUT_SECONDS = 0.1
HLS_MAX_WORKERS = 2
HLS_OPERATION_SECONDS = 45.0
MAX_HLS_SEGMENTS = 4096
# A signed segment address is several hundred bytes, and long sets have over a thousand.
MAX_HLS_PLAYLIST_BYTES = 4 * 1024 * 1024
# min-percent makes appsrc ask for the next segment while the last one still plays.
HLS_SOURCE = "appsrc name=source format=time stream-type=seekable min-percent=50"
PROGRESSIVE_SOURCE = "souphttpsrc name=source automatic-redirect=false"
DECODERS = {
    "audio/mpeg": "mpegaudioparse ! mpg123audiodec",
    "audio/mp4": "qtdemux ! aacparse ! avdec_aac",
}
ARTWORK_HOSTS = {"i1.sndcdn.com"}
MAX_WAVEFORM_BARS = 200
# SoundCloud's bot protection (DataDome) shows its captcha in an iframe from here.
BOT_CHECK_HOSTS = {"geo.captcha-delivery.com"}
# From https://www.google.com/supported_domains. Google sign-in bounces through
# these to set cookies, and names outside the list can belong to anyone.
GOOGLE_COUNTRY_SUFFIXES = (
    "ad ae al am as at az ba be bf bg bi bj bs bt by ca cat cd cf cg ch ci cl cm cn cv cz "
    "de dj dk dm dz ee es fi fm fr ga ge gg gl gm gr gy hn hr ht hu ie im iq is it je jo "
    "kg ki kz la li lk lt lu lv md me mg mk ml mn mu mv mw ne nl no nr nu pl pn ps pt "
    "ro rs ru rw sc se sh si sk sm sn so sr st td tg tl tm tn to tt vu ws "
    "co.ao co.bw co.ck co.cr co.id co.il co.in co.jp co.ke co.kr co.ls co.ma co.mz co.nz "
    "co.th co.tz co.ug co.uk co.uz co.ve co.vi co.za co.zm co.zw "
    "com.af com.ag com.ar com.au com.bd com.bh com.bn com.bo com.br com.bz com.co com.cu "
    "com.cy com.do com.ec com.eg com.et com.fj com.gh com.gi com.gt com.hk com.jm com.kh "
    "com.kw com.lb com.ly com.mm com.mt com.mx com.my com.na com.ng com.ni com.np com.om "
    "com.pa com.pe com.pg com.ph com.pk com.pr com.py com.qa com.sa com.sb com.sg com.sl "
    "com.sv com.tj com.tr com.tw com.ua com.uy com.vc com.vn"
).split()
# "Continue with Google/Apple/Facebook" opens a popup on these providers.
# Only sign-in popups may navigate here; the main view stays on SoundCloud.
SIGN_IN_PROVIDER_HOSTS = {
    "accounts.google.com",
    "accounts.youtube.com",
    "appleid.apple.com",
    "idmsa.apple.com",
    "www.facebook.com",
    "m.facebook.com",
    "facebook.com",
    *(f"accounts.google.{suffix}" for suffix in GOOGLE_COUNTRY_SUFFIXES),
}
SOUNDCLOUD_WEB_HOSTS = {
    "soundcloud.com",
    "www.soundcloud.com",
    "secure.soundcloud.com",
    "m.soundcloud.com",
}

PAGE_FUNCTION_MISSING = "return JSON.stringify({ tracks: [], collections: [], error: 'SoundCloud is still loading' });"

SEARCH_TRACKS_FUNCTION = f"""
if (typeof window.__omarchySearch !== 'function') {PAGE_FUNCTION_MISSING}
return await window.__omarchySearch(query, kind);
"""

OPEN_COLLECTION_FUNCTION = f"""
if (typeof window.__omarchyOpenCollection !== 'function') {PAGE_FUNCTION_MISSING}
return await window.__omarchyOpenCollection(kind, id, JSON.parse(trackIds));
"""

RELATED_TRACKS_FUNCTION = f"""
if (typeof window.__omarchyRelated !== 'function') {PAGE_FUNCTION_MISSING}
return await window.__omarchyRelated(id);
"""

MIXES_FUNCTION = f"""
if (typeof window.__omarchyMixes !== 'function') {PAGE_FUNCTION_MISSING}
return await window.__omarchyMixes();
"""

# The widget allows 120 characters of up to 4 bytes each.
MAX_SEARCH_QUERY_BYTES = 480

SEARCH_KINDS = {"search": "tracks", "search-playlists": "playlists", "search-users": "users"}

MAX_QUEUE = 100

PLAYER_STATE_BYTES = 1024 * 1024

GSTREAMER_PACKAGE_ELEMENTS = (
    ("gst-plugins-good", (
        "appsrc", "mpegaudioparse", "mpg123audiodec", "qtdemux", "aacparse",
        "audioconvert", "audioresample", "autoaudiosink", "souphttpsrc",
    )),
    ("gst-libav", ("avdec_aac",)),
)

BOT_CHECK_MESSAGE = "SoundCloud wants a quick check. Solve it in the SoundCloud window, then tap the heart again."

LIKE_TRACK_FUNCTION = r"""
  if (!Number.isSafeInteger(userId) || userId <= 0 || !Number.isSafeInteger(trackId) || trackId <= 0
      || (method !== 'PUT' && method !== 'DELETE') || typeof token !== 'string') return 'failed';
  const response = await fetch(
    'https://api-v2.soundcloud.com/users/' + userId + '/track_likes/' + trackId,
    {
      method,
      headers: { Authorization: 'OAuth ' + token },
      credentials: 'include',
      cache: 'no-store',
      redirect: 'error'
    }
  );
  if (response.ok) return 'ok';
  if (response.status !== 403) return 'failed';
  try {
    const text = await response.text();
    const url = new URL(text.length <= 4096 ? JSON.parse(text).url : '');
    return url.protocol === 'https:' && url.hostname === 'geo.captcha-delivery.com'
      ? 'bot-check' : 'failed';
  } catch (_) {
    return 'failed';
  }
"""

MPRIS_BUS_NAME = "org.mpris.MediaPlayer2.omarchy_soundcloud"

MIXES_ATTEMPTS = 15
# Larger moves between status updates are seeks, not playback.
POSITION_JUMP_SECONDS = 3.0

MPRIS_PATH = "/org/mpris/MediaPlayer2"

MPRIS_ROOT = "org.mpris.MediaPlayer2"

MPRIS_PLAYER = "org.mpris.MediaPlayer2.Player"

MPRIS_XML = """<node>
  <interface name="org.mpris.MediaPlayer2">
    <method name="Raise"/>
    <method name="Quit"/>
    <property name="CanQuit" type="b" access="read"/>
    <property name="CanRaise" type="b" access="read"/>
    <property name="HasTrackList" type="b" access="read"/>
    <property name="Identity" type="s" access="read"/>
    <property name="DesktopEntry" type="s" access="read"/>
    <property name="SupportedUriSchemes" type="as" access="read"/>
    <property name="SupportedMimeTypes" type="as" access="read"/>
  </interface>
  <interface name="org.mpris.MediaPlayer2.Player">
    <method name="Next"/>
    <method name="Previous"/>
    <method name="Pause"/>
    <method name="PlayPause"/>
    <method name="Stop"/>
    <method name="Play"/>
    <method name="Seek"><arg direction="in" name="Offset" type="x"/></method>
    <method name="SetPosition">
      <arg direction="in" name="TrackId" type="o"/>
      <arg direction="in" name="Position" type="x"/>
    </method>
    <method name="OpenUri"><arg direction="in" name="Uri" type="s"/></method>
    <signal name="Seeked"><arg name="Position" type="x"/></signal>
    <property name="PlaybackStatus" type="s" access="read"/>
    <property name="Rate" type="d" access="readwrite"/>
    <property name="Metadata" type="a{sv}" access="read"/>
    <property name="Volume" type="d" access="readwrite"/>
    <property name="Position" type="x" access="read"/>
    <property name="MinimumRate" type="d" access="read"/>
    <property name="MaximumRate" type="d" access="read"/>
    <property name="CanGoNext" type="b" access="read"/>
    <property name="CanGoPrevious" type="b" access="read"/>
    <property name="CanPlay" type="b" access="read"/>
    <property name="CanPause" type="b" access="read"/>
    <property name="CanSeek" type="b" access="read"/>
    <property name="CanControl" type="b" access="read"/>
  </interface>
</node>"""

MPRIS_ROOT_PROPERTIES = {
    "CanQuit": ("b", False),
    "CanRaise": ("b", True),
    "HasTrackList": ("b", False),
    "Identity": ("s", APP_NAME),
    "DesktopEntry": ("s", APP_ID),
    "SupportedUriSchemes": ("as", []),
    "SupportedMimeTypes": ("as", []),
}
