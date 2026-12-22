# Omarchy SoundCloud

SoundCloud playback and browsing in the Omarchy top bar, without a browser tab and
without official SoundCloud API credentials.

<p>
  <img src="screenshots/home.png" alt="SoundCloud popup on the Home tab, with the playing track at the top and in the bar" width="360">
  <img src="screenshots/library.png" alt="SoundCloud popup on the Library tab, showing Likes, History, and Mixes" width="360">
</p>

## Features

- Current track, artist, and artwork, with the bar icon highlighted during playback
- Small artwork, a scrolling title, and previous/play-pause/next/like buttons in
  the bar itself while a track is loaded
- Play/pause, previous, and next controls
- SoundCloud-style waveform progress display with click-to-seek
- Heart button to like or unlike the current track on your SoundCloud account
- Home and Feed tabs that load more tracks as you scroll
- Library tab with your Likes and History, newest first, that load more as you scroll
- Search (the magnifier) for tracks, playlists, and artists; open a playlist or artist to see
  and play its tracks
- Mixes, inside Library: your SoundCloud mixes, "More of what you like" related-track
  lists, artist stations, and recommended playlists; open one to play its tracks
- Shuffle button plays the current list (Home, Feed, Likes, History, a mix or playlist, or
  track search results) in random order
- Next/previous walk the list a track was played from, and the next track starts
  when one ends; previous restarts the track after its first 3 seconds
- When a list runs out, playback carries on with tracks related to the last one
- Volume slider in the popup; scroll over the bar's play button to change volume
- Media keys and Omarchy's media controls work through MPRIS
- The last track, its position, its list, and the volume are remembered across
  restarts; press play to resume where you stopped
- Reopening a Home or Feed list that already loaded keeps a track in SoundCloud's web
  player instead of reloading the page; the refresh button reloads the list on demand
- Only one player is ever audible: starting SoundCloud's web player pauses the bar's
  player and vice versa, and closing the SoundCloud window pauses the web player
- Persistent SoundCloud login session
- Local audio playback through GStreamer

## Layout

```
soundcloud_app.py          # bar/CLI entry (thin launcher)
soundcloud/
  backend.py               # facade re-exporting the package surface
  backend_constants.py     # shared limits and host allow-lists
  paths.py                 # XDG paths, desktop entry, event log
  store.py                 # cookie DB and private JSON stores
  uri.py                   # URI policy and graphics workarounds
  commands.py              # socket/bar command parsing
  scripts.py               # JS injected into the WebKit view
  validate.py              # payload validation / sanitization
  artwork.py               # artwork fetch + cache
  media.py                 # GStreamer playback + HLS/media fetch
  api.py                   # likes API + bot-check error
  server.py                # Unix control socket for the bar
  mpris.py                 # MPRIS metadata helpers
  application.py           # GTK/WebKit application factory
  cli.py                   # check/launch/ensure/daemon entry
BarWidget.qml              # Omarchy bar widget
SoundCloudModel.js         # shared QML helpers
```

## Requirements

- Omarchy 4 with `omarchy-shell`
- Python 3 with PyGObject
- GTK 3, WebKitGTK 4.1, and libsoup 3
- `gst-plugins-good` (provides WebKitGTK's required `autoaudiosink`)
- `gst-libav` (provides AAC decoding for current SoundCloud HLS streams)

A stock Omarchy install includes everything except the two GStreamer plugins.
Install them if needed:

```sh
omarchy pkg add gst-plugins-good gst-libav
```

If a dependency is missing, the popup names the packages to install instead of
connecting. To verify all runtime dependencies from a terminal:

```sh
python3 soundcloud_app.py check
```

## Install

```sh
omarchy plugin add https://github.com/brunossilveira/omarchy-plugin-soundcloud.git --enable
```

The widget appears in the right section of the top bar. Once the plugin loads,
SoundCloud also appears in the Omarchy application menu's Apps list and search;
selecting it starts the backend and opens the SoundCloud window. Open or close
the bar popup from a keybinding or script with:

```sh
omarchy-shell shell toggle brunosilveira.soundcloud
```

## First sign-in

1. Click the SoundCloud icon in the top bar.
2. Select `Connect`.
3. Select `Show SoundCloud sign in`.
4. Sign in inside the SoundCloud window.
5. Close the window after the account page loads.

You only need to sign in once. Closing the window hides it and pauses
SoundCloud's web player; the playback backend and the bar's own player keep
running. Google, Apple, and Facebook sign-in open in a separate window.

## Bar settings

Add these to the widget's entry in `~/.config/omarchy/shell.json`:

- `"showTitle": false` hides the artwork and scrolling title
- `"titleWidth": 220` sets the title width before it scrolls (default 170)
- `"showControls": false` hides the bar's playback and like buttons

The title and buttons only show on horizontal bars.

## Controls

- Click: open or close the popup
- Middle-click: play/pause
- Right-click: next track
- Mouse wheel: previous/next
- Popup: artwork, metadata, playback controls, and a seekable waveform
- Popup tabs: click a track to play it, or a playlist, artist, or mix to open it
- Bar buttons: previous, play/pause, next, and like for the loaded track
- Unavailable or broken queued tracks are skipped automatically; a connection
  problem stops on the current track instead
- Library remembers whether you last used Likes, History, or Mixes; its "Open on web"
  link opens your SoundCloud Library in the default browser

## Troubleshooting

- The popup reports missing packages: install them with the `omarchy pkg add`
  command it shows, then select Connect again.
- Nothing plays: run `python3 soundcloud_app.py check` and install any missing
  GStreamer plugins.
- The heart opens the SoundCloud window: SoundCloud's bot protection wants a
  captcha. Solve it in that window, close it, then tap the heart again.
- Lists or playback stop working: SoundCloud may have changed its private web API.
  Stop the backend with `python3 soundcloud_app.py stop` and open the popup again
  to relaunch it. If that does not help, please open an issue.
- Some tracks never play: tracks blocked for off-platform or regional playback keep
  SoundCloud's normal restrictions.

## Removing

To keep the local SoundCloud session for a later reinstall, remove the plugin with:

```sh
omarchy plugin remove brunosilveira.soundcloud
```

The backend watches the installed plugin path, shuts down when it disappears,
and removes its runtime socket. These owner-only files in
`~/.local/share/omarchy-soundcloud/` are intentionally kept so reinstalling does
not require another sign-in:

- `cookies.json`: the SoundCloud session cookies
- `tracks.json`: the cached Home, Feed, Likes, and History track lists (titles, artists,
  links)
- `player.json`: the volume, last track, its position, and its list

The runtime directory `$XDG_RUNTIME_DIR/omarchy-soundcloud/` (lock file and the
optional `pagination.log`) is also kept until logout.

To remove persistent state too, run these commands in this order while the plugin
is still installed:

```sh
python3 soundcloud_app.py stop
rm -r -- ~/.local/share/omarchy-soundcloud ~/.cache/omarchy-soundcloud
omarchy plugin remove brunosilveira.soundcloud
```

## Limitations

SoundCloud requires Artist Pro to issue official API credentials, so this plugin uses
the authenticated web app's private JSON APIs through an isolated WebKit view.
Selecting a track resolves its stable track ID to a short-lived media URL for the
local GStreamer player. These private API schemas can change without notice.

The player only downloads audio from SoundCloud's media hosts. It refuses redirects, and
it checks every address in a stream's playlist before fetching it.

- **History** shows what SoundCloud has recorded. In testing, tracks played in this
  plugin did not appear in SoundCloud's history, so they are missing from the History list
  until you play them elsewhere. Plays on the SoundCloud website or your phone appear as
  usual.
- Some tracks, mostly ad-supported ones, only offer encrypted streams. The plugin cannot
  play those, so selecting one shows an error.

## How it works

A hidden, sandboxed WebKitGTK view stays signed in to soundcloud.com. The backend
reads the SoundCloud web app's own API responses to build the Home and Feed lists
and to resolve stream URLs, then plays the audio locally with GStreamer. The bar
widget talks to the backend over a private Unix socket.

- The backend (`soundcloud_app.py`) starts only when you interact with the widget.
  When the shell starts, the widget only looks for a running backend, so playback
  survives shell restarts.
- The backend stops when the plugin is removed, or 10 seconds after the bar widget
  disconnects.
- Likes and History are read by the backend straight from SoundCloud's account API
  (`/users/{id}/track_likes` and `/me/play-history/tracks`) with the session token, a
  page at a time (24), and cached like the other lists. Opening a list again refreshes it
  when it is older than a minute, and Likes after you use the heart. The refresh button
  reloads it at once. Opening them never reloads the hidden page, so SoundCloud's web
  player keeps its track.
- Home and Feed are built from the SoundCloud page's own API responses and
  paginated through SoundCloud's API cursors. Each list keeps at most 100 tracks
  and is cached so the popup has content right after a restart.
- Selecting a track resolves it to a short-lived stream URL inside the WebKit view.
  The backend then plays it with GStreamer, directly for progressive streams and
  through a bounded segment fetcher for HLS. A track that does not resolve within
  15 seconds shows an error; press play to try it again.
- Play/pause, seek, and previous/next control the bar's player while it has a
  track. Otherwise they control SoundCloud's own web player.
- On Hyprland the backend works around WebKitGTK rendering crashes: it sets
  `__NV_DISABLE_EXPLICIT_SYNC=1` when the NVIDIA kernel module is loaded and
  `WEBKIT_DISABLE_DMABUF_RENDERER=1` otherwise.

## Privacy and security

- Network endpoints: the hidden WebKit view loads the `soundcloud.com` web app,
  which makes its own `api-v2.soundcloud.com` calls and loads whatever
  subresources (scripts, images, analytics) SoundCloud's page includes. Top-level
  navigation is limited to `soundcloud.com` hosts, SoundCloud's captcha provider,
  and, in sign-in popups only, Google, Apple, and Facebook, whose cookies stay in
  memory and are never saved. The Python backend itself
  fetches audio only from `*.sndcdn.com` and `*.soundcloud.cloud` and artwork only
  from `i1.sndcdn.com`, and reads your likes and play history from
  `api-v2.soundcloud.com`, over HTTPS.
- WebKit uses an ephemeral in-memory profile and cache; it is never given a
  pathname to reopen for session storage.
- The session survives restarts through a bounded, owner-only cookie jar in
  `~/.local/share/omarchy-soundcloud/`. The account password is never stored.
- SoundCloud's request authorization headers stay inside the WebKit view. They
  are never passed to the backend, logged, or written to disk. For likes and play
  history the backend uses the session token from the cookie jar, and sends it only to
  `api-v2.soundcloud.com`.
- Artwork is downloaded only from SoundCloud's `i1.sndcdn.com` CDN through a
  bounded HTTPS fetcher, validated as PNG or JPEG, and passed to the shell as
  bounded image data.
- The current track's title, artist, and artwork address are published on
  your session's D-Bus for media controls.
- The bar connects to the backend over a mode-0600 Unix socket in the owner-only
  `$XDG_RUNTIME_DIR/omarchy-soundcloud/` directory. The backend checks each
  client's Unix peer credentials. Status is pushed over that connection, so normal
  controls do not launch a new Python process.

## Backend CLI

```sh
python3 soundcloud_app.py check        # check runtime dependencies (JSON)
python3 soundcloud_app.py launch       # start the backend and show the sign-in window
python3 soundcloud_app.py status
python3 soundcloud_app.py play-pause
python3 soundcloud_app.py previous
python3 soundcloud_app.py next
python3 soundcloud_app.py seek 0.5     # seek to 50%
python3 soundcloud_app.py play soundcloud:tracks:123456
python3 soundcloud_app.py show         # show the SoundCloud window
python3 soundcloud_app.py stop
```

## Install for development

```sh
ln -s "$PWD" ~/.config/omarchy/plugins/brunosilveira.soundcloud
omarchy-shell shell rescanPlugins
omarchy plugin enable brunosilveira.soundcloud --before omarchy.tray
```

The widget appears in the right section of the top bar, immediately before the system tray.

## Development

```sh
python3 -m unittest tests/test_soundcloud_app.py -v
node tests/test_soundcloud_model.js
omarchy plugin validate .
```

The Python tests need `node`, which runs the injected page scripts. They do not
need a display; the dependency check test needs the GTK, WebKit, and GStreamer
libraries listed above.

- QML changes take effect after `omarchy-restart-shell`.
- Python changes take effect after `python3 soundcloud_app.py stop` and relaunching
  the backend from the bar.

## License

MIT. See [LICENSE](LICENSE).
