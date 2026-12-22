import QtQuick
import Quickshell
import Quickshell.Io
import qs.Ui
import qs.Commons
import qs.Commons as Commons
import "SoundCloudModel.js" as SoundCloudModel

BarWidget {
  id: root
  moduleName: "brunosilveira.soundcloud"

  property bool popupOpen: false
  property bool running: false
  property bool loggedIn: false
  property bool playing: false
  property string playbackState: "idle"
  property string playbackId: ""
  property bool liked: false
  property bool likeBusy: false
  property string title: ""
  property string artist: ""
  property string artDataUrl: ""
  property var waveformLevels: []
  property real duration: 0
  property real position: 0
  property string lastError: ""
  property bool actionBusy: false
  property bool selectionBusy: false
  property int activeSelectionRequestId: 0
  property string selectedTab: "home"
  property string lastLibraryTab: "likes"
  property var tracks: []
  property var homeTracks: []
  property var feedTracks: []
  property var searchTracks: []
  property string searchKind: "tracks"
  property var likesTracks: []
  property var historyTracks: []
  property var openedCollection: null
  property var mixesRows: []
  property bool mixesPending: false
  property bool mixesLoaded: false
  property var collectionTracks: []
  property int activeCollectionRequestId: 0
  readonly property bool collectionPending: activeCollectionRequestId > 0
  property real volume: 1
  property string searchQuery: ""
  property int activeSearchRequestId: 0
  readonly property bool searchPending: activeSearchRequestId > 0
  property var trackArtworkData: ({})
  property var trackArtworkPending: ({})
  property bool tracksLoading: false
  property bool homeLoadMorePending: false
  property bool feedLoadMorePending: false
  property bool likesLoadMorePending: false
  property bool historyLoadMorePending: false
  readonly property bool loadMorePending: isPagedTab(selectedTab) && loadMorePendingFor(selectedTab)
  property bool homeHasMore: true
  property bool feedHasMore: true
  property bool likesHasMore: true
  property bool historyHasMore: true
  property int homeLoadMoreAtCount: 0
  property int feedLoadMoreAtCount: 0
  property int likesLoadMoreAtCount: 0
  property int historyLoadMoreAtCount: 0
  property int trackLoadAttempts: 0
  property bool tracksRequestPending: false
  property int nextRequestId: 1
  property var pendingRequests: ({})
  property bool connectionInitialized: false
  // Probe an existing daemon so shell restarts preserve playback, but never
  // launch one until the user interacts with the plugin.
  property bool backendWanted: true
  property bool socketProbePending: true
  property bool launchingBackend: false
  property string socketBuffer: ""
  readonly property int maxSocketFrameChars: 524288
  property bool hasTrack: title !== ""
  readonly property bool signedIn: running && loggedIn
  readonly property var activeSocket: socketLoader.item
  readonly property bool backendConnected: !!(activeSocket && activeSocket.connected)

  readonly property string helperPath: {
    var value = Qt.resolvedUrl("soundcloud_app.py").toString()
    return value.indexOf("file://") === 0 ? decodeURIComponent(value.substring(7)) : value
  }
  readonly property string socketPath: {
    var runtime = Quickshell.env("XDG_RUNTIME_DIR")
    return runtime ? String(runtime) + "/omarchy-soundcloud/control.sock" : ""
  }
  readonly property string label: SoundCloudModel.displayLabel({ trackTitle: title, trackArtist: artist })
  readonly property string safeTooltipLabel: plainForHost(label)
  readonly property string playIcon: playing ? "󰏤" : "󰐊"
  readonly property color dim: Qt.darker(bar.foreground, 1.5)

  // Bar.qml routes `omarchy-shell shell summon|hide|toggle` through these.
  readonly property bool opened: popupOpen

  function open() {
    popupOpen = true
    if (selectedTab === "search") focusSearchField()
    if (!backendConnected) startBackend(false)
    else if (tracks.length === 0) selectTab(selectedTab)
    else if (isAccountTab(selectedTab)) refreshTracks()
  }

  function close() { popupOpen = false }

  function toggle() {
    if (popupOpen) close()
    else open()
  }

  function plainForHost(value) {
    return String(value || "")
      .replace(/[<>&\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069]/g, "")
      .slice(0, 256)
  }

  function startBackend(showWindow) {
    if (launcherProcess.running) return
    backendWanted = true
    launchingBackend = true
    reconnectAttempt = 0
    socketProbePending = true
    launcherProcess.command = ["/usr/bin/python3", "-I", helperPath, showWindow ? "launch" : "ensure"]
    launcherProcess.running = true
  }

  function isPageTab(tab) { return tab === "home" || tab === "feed" }

  function isAccountTab(tab) { return tab === "likes" || tab === "history" }

  function isLibraryTab(tab) { return isAccountTab(tab) || tab === "mixes" }

  // Lists that load more as you scroll.
  function isPagedTab(tab) { return isPageTab(tab) || isAccountTab(tab) }

  function tracksFor(tab) {
    return tab === "home" ? homeTracks : (tab === "likes" ? likesTracks
      : (tab === "history" ? historyTracks : feedTracks))
  }

  function loadMorePendingFor(tab) {
    return tab === "home" ? homeLoadMorePending : (tab === "likes" ? likesLoadMorePending
      : (tab === "history" ? historyLoadMorePending : feedLoadMorePending))
  }

  function loadMoreAtCountFor(tab) {
    return tab === "home" ? homeLoadMoreAtCount : (tab === "likes" ? likesLoadMoreAtCount
      : (tab === "history" ? historyLoadMoreAtCount : feedLoadMoreAtCount))
  }

  function hasMoreFor(tab) {
    return tab === "home" ? homeHasMore : (tab === "likes" ? likesHasMore
      : (tab === "history" ? historyHasMore : feedHasMore))
  }

  function setLoadMoreAtCount(tab, count) {
    if (tab === "home") homeLoadMoreAtCount = count
    else if (tab === "feed") feedLoadMoreAtCount = count
    else if (tab === "likes") likesLoadMoreAtCount = count
    else if (tab === "history") historyLoadMoreAtCount = count
  }

  function setHasMore(tab, hasMore) {
    if (tab === "home") homeHasMore = hasMore
    else if (tab === "feed") feedHasMore = hasMore
    else if (tab === "likes") likesHasMore = hasMore
    else if (tab === "history") historyHasMore = hasMore
  }

  // The list a played track belongs to; the backend queues it for next/previous.
  function listSource() {
    if (collectionOpenIn(selectedTab)) return "collection"
    return selectedTab
  }

  // Search and Mixes each drill into a playlist, artist, or mix.
  function collectionOpenIn(tab) { return !!openedCollection && openedCollection.tab === tab }

  // Track lists (not playlist/artist/mix rows) can be shuffled.
  readonly property bool canShuffle: tracks.length > 1 && !tracks[0].collection
    && (isPagedTab(selectedTab) || collectionOpenIn(selectedTab)
      || (selectedTab === "search" && searchKind === "tracks"))

  function shuffleCurrentList() {
    if (!canShuffle || !backendConnected) return
    lastError = ""
    actionBusy = true
    if (sendCommand("shuffle:" + listSource(), "action") === 0) actionBusy = false
  }

  function refreshTracks() {
    if (!isPagedTab(selectedTab)) return
    if (!popupOpen || tracksRequestPending || !backendConnected || !running || !loggedIn) return
    tracksLoading = true
    trackLoadAttempts += 1
    tracksRequestPending = sendCommand("tracks:" + selectedTab, "tracks:" + selectedTab) > 0
  }

  function selectTab(tab) {
    if (isLibraryTab(tab)) lastLibraryTab = tab
    if (tab === "search") {
      selectedTab = tab
      tracks = collectionOpenIn("search") ? collectionTracks : searchTracks
      tracksLoading = collectionOpenIn("search") ? collectionPending : searchPending
      if (!collectionOpenIn("search")) focusSearchField()
      return
    }
    if (tab === "mixes") {
      selectedTab = tab
      tracks = collectionOpenIn("mixes") ? collectionTracks : mixesRows
      tracksLoading = collectionOpenIn("mixes") ? collectionPending : (mixesPending || !mixesLoaded)
      if (!mixesLoaded && !mixesPending) loadMixes()
      return
    }
    selectedTab = tab
    tracks = tracksFor(tab)
    tracksLoading = true
    trackLoadAttempts = 0
    lastError = ""
    if (isPageTab(tab)) runAction(tab)
    refreshTracks()
  }

  // The popup only gets keyboard focus once its focus grab is active, which
  // can land after the click that selected the tab. Keep retrying briefly
  // until the field actually holds focus.
  function focusSearchField() {
    searchFocusTimer.attempts = 0
    searchFocusTimer.restart()
  }

  function runSearch(text) {
    var query = String(text || "").trim()
    if (query === "" || !backendConnected || !running || !loggedIn) return
    searchQuery = query
    if (collectionOpenIn("search")) openedCollection = null
    lastError = ""
    var prefix = searchKind === "playlists" ? "search-playlists:"
      : (searchKind === "users" ? "search-users:" : "search:")
    activeSearchRequestId = sendCommand(prefix + query, "search")
    if (selectedTab === "search") {
      tracks = []
      tracksLoading = searchPending
    }
  }

  function setSearchKind(kind) {
    if (searchKind === kind) return
    searchKind = kind
    if (searchQuery !== "") runSearch(searchQuery)
    else focusSearchField()
  }

  function applySearchResult(message) {
    if (!SoundCloudModel.isCurrentSelectionResponse(activeSearchRequestId, message.id)) return
    activeSearchRequestId = 0
    if (searchKind === "tracks") {
      searchTracks = Array.isArray(message.tracks) ? message.tracks.slice(0, 100) : []
    } else {
      searchTracks = collectionRows(message.collections)
    }
    if (message.ok !== true) lastError = String(message.error || "SoundCloud search failed")
    if (selectedTab === "search" && !collectionOpenIn("search")) {
      tracks = searchTracks
      tracksLoading = false
      trackList.contentY = trackList.originY
    }
  }

  // Playlists, artists, and mixes open into their tracks when clicked.
  function collectionRows(collections) {
    var rows = []
    var items = Array.isArray(collections) ? collections : []
    for (var index = 0; index < items.length && index < 50; index++) {
      var item = items[index]
      rows.push({
        collection: true, kind: String(item.kind || ""), id: Number(item.id) || 0,
        title: String(item.title || ""), artist: String(item.subtitle || ""),
        artworkId: String(item.artworkId || "")
      })
    }
    return rows
  }

  function loadMixes(command) {
    if (mixesPending || !backendConnected || !running || !loggedIn) return
    mixesPending = true
    if (selectedTab === "mixes" && !collectionOpenIn("mixes")) tracksLoading = true
    if (sendCommand(command || "mixes", "mixes") === 0) {
      mixesPending = false
      if (selectedTab === "mixes") tracksLoading = false
    }
  }

  function applyMixesResult(message) {
    mixesPending = false
    if (message.ok === true) {
      mixesLoaded = true
      mixesRows = collectionRows(message.collections)
    } else {
      lastError = String(message.error || "SoundCloud could not load your mixes")
    }
    if (selectedTab === "mixes" && !collectionOpenIn("mixes")) {
      tracks = mixesRows
      tracksLoading = false
    }
  }

  function openCollection(row) {
    if (!row || !row.collection || !(row.id > 0)) return
    openedCollection = { kind: row.kind, id: row.id, title: row.title, tab: selectedTab }
    collectionTracks = []
    lastError = ""
    tracks = collectionTracks
    activeCollectionRequestId = sendCommand("open:" + row.kind + ":" + row.id, "collection")
    tracksLoading = collectionPending
  }

  function closeCollection() {
    openedCollection = null
    activeCollectionRequestId = 0
    if (selectedTab === "search") {
      tracks = searchTracks
      tracksLoading = searchPending
    } else if (selectedTab === "mixes") {
      tracks = mixesRows
      tracksLoading = mixesPending
    }
  }

  function applyCollectionResult(message) {
    if (!openedCollection
        || !SoundCloudModel.isCurrentSelectionResponse(activeCollectionRequestId, message.id)) return
    activeCollectionRequestId = 0
    collectionTracks = Array.isArray(message.tracks) ? message.tracks.slice(0, 100) : []
    if (message.ok !== true) lastError = String(message.error || "SoundCloud could not open this")
    if (selectedTab === openedCollection.tab) {
      tracks = collectionTracks
      tracksLoading = false
      trackList.contentY = trackList.originY
    }
  }

  function refreshCurrentList() {
    lastError = ""
    if (isPageTab(selectedTab)) {
      tracksLoading = true
      trackLoadAttempts = 0
      sendCommand("refresh:" + selectedTab, "refresh")
      trackReloadTimer.restart()
    } else if (isAccountTab(selectedTab)) {
      tracksRequestPending = sendCommand("refresh:" + selectedTab, "tracks:" + selectedTab) > 0
    } else if (collectionOpenIn(selectedTab)) {
      openCollection({ collection: true, kind: openedCollection.kind,
        id: openedCollection.id, title: openedCollection.title })
    } else if (selectedTab === "mixes") {
      loadMixes("refresh:mixes")
    } else if (searchQuery !== "") {
      runSearch(searchQuery)
    }
  }

  function setVolume(value) {
    var next = Math.max(0, Math.min(1, Number(value)))
    if (!isFinite(next)) return
    volume = Math.round(next * 100) / 100
    volumeSendTimer.restart()
  }

  function loadMoreTracks(yPosition, heightRatio, atEnd, userInitiated) {
    if (!isPagedTab(selectedTab)) return
    var requestedCount = loadMoreAtCountFor(selectedTab)
    var hasMore = hasMoreFor(selectedTab)
    if (!backendConnected || !running || !loggedIn
        || !SoundCloudModel.shouldLoadMoreTracks({
          userInitiated: userInitiated,
          hasMore: hasMore,
          atEnd: atEnd,
          yPosition: yPosition,
          heightRatio: heightRatio,
          count: tracks.length,
          requestedCount: requestedCount,
          pending: loadMorePending
        })) return
    setLoadMorePending(selectedTab, true)
    setLoadMoreAtCount(selectedTab, tracks.length)
    if (sendCommand("load-more:" + selectedTab, "load-more:" + selectedTab) === 0) {
      setLoadMorePending(selectedTab, false)
    }
  }

  function setLoadMorePending(sourceTab, pending) {
    if (sourceTab === "home") homeLoadMorePending = pending
    else if (sourceTab === "feed") feedLoadMorePending = pending
    else if (sourceTab === "likes") likesLoadMorePending = pending
    else if (sourceTab === "history") historyLoadMorePending = pending
  }

  function applyTracks(result, sourceTab) {
    var cached = tracksFor(sourceTab)
    var applied = SoundCloudModel.applyTrackResult(cached, result)
    var previousContentY = selectedTab === sourceTab && result && result.reset !== true
      ? SoundCloudModel.contentYAfterTrackUpdate(
          trackList.contentY, cached.length, applied.tracks.length)
      : null
    if (!result || result.pending !== true) {
      if (sourceTab === "home") homeTracks = applied.tracks
      else if (sourceTab === "feed") feedTracks = applied.tracks
      else if (sourceTab === "likes") likesTracks = applied.tracks
      else if (sourceTab === "history") historyTracks = applied.tracks
    }
    if (selectedTab === sourceTab) tracks = applied.tracks
    if (previousContentY !== null) {
      Qt.callLater(function() {
        var maximum = Math.max(trackList.originY,
          trackList.originY + trackList.contentHeight - trackList.height)
        trackList.contentY = Math.max(trackList.originY,
          Math.min(previousContentY, maximum))
      })
    }
    if (result && result.hasMore === false) {
      setHasMore(sourceTab, false)
    } else if (result && result.reset === true) {
      setHasMore(sourceTab, true)
      setLoadMoreAtCount(sourceTab, 0)
    }
    if (selectedTab === sourceTab) {
      if (result && result.error) lastError = String(result.error)
      tracksLoading = applied.loading
    }
  }

  function requestTrackArtwork(artworkId) {
    artworkId = String(artworkId || "")
    if (!/^[0-9a-f]{24}$/.test(artworkId)
        || trackArtworkData[artworkId]
        || trackArtworkPending[artworkId]) return
    var pending = Object.assign({}, trackArtworkPending)
    pending[artworkId] = true
    trackArtworkPending = pending
    if (sendCommand("artwork:" + artworkId, "artwork:" + artworkId) === 0) {
      delete pending[artworkId]
      trackArtworkPending = Object.assign({}, pending)
    }
  }

  function toggleLike() {
    if (likeBusy || playbackId === "") return
    likeBusy = sendCommand((liked ? "unlike:" : "like:") + playbackId, "like") > 0
  }

  function commandValue(action, value) {
    if (action === "launch") return "show"
    if (action === "seek") return "seek:" + String(value)
    if (action === "play") return "play-in:" + listSource() + ":" + String(value)
    return action
  }

  function sendCommand(command, kind) {
    var socket = activeSocket
    if (!socket || !socket.connected) return 0
    var id = nextRequestId++
    pendingRequests[String(id)] = String(kind || "action")
    var payload = { id: id, command: command }
    socket.write(JSON.stringify(payload) + "\n")
    socket.flush()
    return id
  }

  function initializeConnection() {
    if (!backendConnected) {
      resetConnectionState()
      return
    }
    if (connectionInitialized) return
    connectionInitialized = true
    running = true
    launchingBackend = false
    socketProbePending = false
    actionBusy = false
    reconnectAttempt = 0
    sendCommand("subscribe", "subscribe")
    sendCommand("status", "status")
    if (popupOpen && running && loggedIn && isPageTab(selectedTab)) {
      sendCommand(selectedTab, "action")
      trackReloadTimer.restart()
    } else if (popupOpen && loggedIn) {
      selectTab(selectedTab)
    }
  }

  function resetConnectionState() {
    connectionInitialized = false
    socketBuffer = ""
    pendingRequests = ({})
    tracksRequestPending = false
    homeLoadMorePending = false
    feedLoadMorePending = false
    activeSearchRequestId = 0
    likesLoadMorePending = false
    historyLoadMorePending = false
    homeLoadMoreAtCount = 0
    feedLoadMoreAtCount = 0
    likesLoadMoreAtCount = 0
    historyLoadMoreAtCount = 0
    mixesPending = false
    activeCollectionRequestId = 0
    // Another daemon does not know these lists, so it could not queue them.
    mixesLoaded = false
    mixesRows = []
    openedCollection = null
    collectionTracks = []
    searchQuery = ""
    searchTracks = []
    if (!isPagedTab(selectedTab)) tracks = []
    trackArtworkPending = ({})
    tracksLoading = false
    trackLoadAttempts = 0
    actionBusy = false
    selectionBusy = false
    activeSelectionRequestId = 0
    likeBusy = false
  }

  function runAction(action, value) {
    if (!SoundCloudModel.canStartAction(actionBusy, selectionBusy, action)) return false
    if (!backendConnected) {
      actionBusy = true
      startBackend(action === "launch" || action === "show")
      return true
    }
    actionBusy = true
    selectionBusy = action === "play"
    lastError = ""
    var sentId = sendCommand(commandValue(action, value), selectionBusy ? "selection" : "action")
    if (sentId > 0) {
      if (selectionBusy) activeSelectionRequestId = sentId
      return true
    }
    actionBusy = false
    selectionBusy = false
    activeSelectionRequestId = 0
    return false
  }

  function formatTime(seconds) {
    var value = Math.max(0, Math.floor(Number(seconds) || 0))
    var hours = Math.floor(value / 3600)
    var minutes = Math.floor((value % 3600) / 60)
    var remainder = value % 60
    if (hours > 0) {
      return hours + ":" + (minutes < 10 ? "0" : "") + minutes
        + ":" + (remainder < 10 ? "0" : "") + remainder
    }
    return minutes + ":" + (remainder < 10 ? "0" : "") + remainder
  }

  function formatCompactCount(value) {
    value = Math.max(0, Math.floor(Number(value) || 0))
    if (value < 1000) return String(value)
    var units = [[1000000000, "B"], [1000000, "M"], [1000, "K"]]
    for (var index = 0; index < units.length; index++) {
      if (value >= units[index][0]) {
        var compact = (value / units[index][0]).toFixed(value >= units[index][0] * 10 ? 0 : 1)
        return compact.replace(/\.0$/, "") + units[index][1]
      }
    }
    return String(value)
  }

  function trackDetails(track) {
    var details = [String(track.artist || "SoundCloud")]
    var playCount = Math.max(0, Math.floor(Number(track.playCount) || 0))
    if (playCount > 0) details.push("▶ " + formatCompactCount(playCount))
    return details.join("  •  ")
  }

  function trackDuration(track) {
    var durationMs = Math.max(0, Math.floor(Number(track.durationMs) || 0))
    return durationMs > 0 ? formatTime(durationMs / 1000) : "—:—"
  }

  function applyStatus(state) {
    state = state || ({})
    running = state.running === true
    var wasLoggedIn = loggedIn
    var reportsLoggedOut = /\/(signin|register)([/?#]|$)/.test(String(state.url || ""))
    loggedIn = state.loggedIn === true || (root.loggedIn && !reportsLoggedOut)
    if (state.error) lastError = String(state.error)
    playbackState = String(state.playbackState || (state.playing === true ? "playing" : "idle"))
    if (typeof state.volume === "number" && isFinite(state.volume) && !volumeSendTimer.running)
      volume = Math.max(0, Math.min(1, state.volume))
    if (selectionBusy && !SoundCloudModel.selectionIsPending(playbackState)) {
      selectionBusy = false
      activeSelectionRequestId = 0
      actionBusy = false
    }
    var preserveMetadata = SoundCloudModel.shouldPreservePlaybackMetadata(state, root.title)
    playing = state.playing === true
    duration = Number(state.duration || 0)
    position = Number(state.position || 0)
    if (!preserveMetadata) {
      var incomingTitle = String(state.title || "").slice(0, 512)
      var artwork = String(state.artDataUrl || "")
      if (state.playerPresent === false) {
        artDataUrl = ""
      } else if (/^data:image\/(png|jpeg);base64,/.test(artwork) && artwork.length <= 180000) {
        artDataUrl = artwork
      } else if (incomingTitle !== title) {
        artDataUrl = ""
      }
      title = incomingTitle
      playbackId = String(state.playbackId || "")
      liked = state.liked === true
      artist = String(state.artist || "").slice(0, 256)
      waveformLevels = Array.isArray(state.waveform) ? state.waveform : []
    }
    if (popupOpen && loggedIn && !wasLoggedIn && tracks.length === 0 && isPagedTab(selectedTab)) {
      if (isPageTab(selectedTab)) sendCommand(selectedTab, "action")
      trackReloadTimer.restart()
    }
  }

  function handleLine(line) {
    if (String(line || "").length > maxSocketFrameChars) {
      lastError = "SoundCloud response exceeded the security limit"
      return
    }
    var message
    try {
      message = JSON.parse(String(line || ""))
    } catch (error) {
      lastError = "Could not read SoundCloud response"
      return
    }
    if (message.type === "status") {
      applyStatus(message.state)
      return
    }
    if (message.type === "tracks") {
      var messageSource = String(message.source || "")
      setLoadMorePending(messageSource, false)
      if (message.error && Number(message.addedCount || 0) === 0) {
        setLoadMoreAtCount(messageSource, 0)
      }
      applyTracks(message, messageSource)
      if (message.cached !== true && messageSource === selectedTab) trackLoadAttempts = 50
      return
    }
    if (message.type !== "response") return
    var key = String(message.id || "")
    var kind = pendingRequests[key]
    delete pendingRequests[key]
    if (kind === "status") applyStatus(message)
    else if (kind && kind.indexOf("tracks:") === 0) {
      tracksRequestPending = false
      var sourceTab = kind.substring(7)
      applyTracks(message, sourceTab)
      if (popupOpen && selectedTab === sourceTab
          && message.pending === true && trackLoadAttempts < 50) {
        trackReloadTimer.restart()
      } else if (popupOpen && selectedTab !== sourceTab) {
        trackLoadAttempts = 0
        trackReloadTimer.restart()
      }
    } else if (kind && kind.indexOf("load-more:") === 0) {
      var requestedSource = kind.substring(10)
      if (message.started !== true) {
        setLoadMorePending(requestedSource, false)
        setLoadMoreAtCount(requestedSource, 0)
      }
      if (message.hasMore === false) setHasMore(requestedSource, false)
      if (message.ok !== true) setLoadMoreAtCount(requestedSource, 0)
    } else if (kind && kind.indexOf("artwork:") === 0) {
      var artworkId = kind.substring(8)
      var pendingArtwork = Object.assign({}, trackArtworkPending)
      delete pendingArtwork[artworkId]
      trackArtworkPending = pendingArtwork
      var trackArtDataUrl = String(message.artDataUrl || "")
      if (message.ok === true
          && /^data:image\/(png|jpeg);base64,/.test(trackArtDataUrl)
          && trackArtDataUrl.length <= 45000) {
        var artworkData = Object.assign({}, trackArtworkData)
        if (Object.keys(artworkData).length >= 64) artworkData = ({})
        artworkData[artworkId] = trackArtDataUrl
        trackArtworkData = artworkData
      }
    } else if (kind === "search") {
      applySearchResult(message)
    } else if (kind === "mixes") {
      applyMixesResult(message)
    } else if (kind === "collection") {
      applyCollectionResult(message)
    } else if (kind === "like") {
      likeBusy = false
      if (message.ok !== true) lastError = String(message.error || "SoundCloud could not update this like")
      else if (SoundCloudModel.isCurrentTrack(message.playbackId, root.playbackId)) liked = message.liked === true
    } else if (kind === "action") {
      actionBusy = false
      if (message.ok !== true) lastError = String(message.error || "SoundCloud action failed")
    } else if (kind === "selection") {
      if (!SoundCloudModel.isCurrentSelectionResponse(activeSelectionRequestId, message.id)) return
      if (message.ok !== true) {
        selectionBusy = false
        activeSelectionRequestId = 0
        actionBusy = false
        lastError = String(message.error || "SoundCloud could not select this track")
      }
    }
  }

  function handleSocketChunk(chunk) {
    socketBuffer += String(chunk || "")
    var newline
    while ((newline = socketBuffer.indexOf("\n")) >= 0) {
      var line = socketBuffer.substring(0, newline)
      socketBuffer = socketBuffer.substring(newline + 1)
      if (line.length > maxSocketFrameChars) {
        socketBuffer = ""
        lastError = "SoundCloud response exceeded the security limit"
        if (activeSocket) activeSocket.connected = false
        return
      }
      if (line !== "") handleLine(line)
    }
    if (socketBuffer.length > maxSocketFrameChars) {
      socketBuffer = ""
      lastError = "SoundCloud response exceeded the security limit"
      if (activeSocket) activeSocket.connected = false
    }
  }

  onBackendConnectedChanged: initializeConnection()
  Component.onCompleted: desktopEntryProcess.running = true

  visible: true
  implicitWidth: row.implicitWidth + Style.space(14)
  implicitHeight: barSize

  // Now-playing details in the bar itself (horizontal bars only).
  readonly property bool hasBarDetails: !root.vertical && root.hasTrack
  readonly property bool showNowPlaying: hasBarDetails && root.setting("showTitle", true) !== false
  readonly property bool showBarArt: showNowPlaying && root.artDataUrl !== ""

  readonly property bool showBarControls: hasBarDetails && root.signedIn
    && root.setting("showControls", true) !== false

  Row {
    id: row
    anchors.centerIn: parent
    spacing: Style.space(6)
    z: 1

    Text {
      anchors.verticalCenter: parent.verticalCenter
      visible: !root.showBarArt
      textFormat: Text.PlainText
      text: ""
      color: SoundCloudModel.barIconColor(root.playing, Commons.Color.accent, root.bar.barForeground)
      font.family: root.bar.fontFamily
      font.pixelSize: Style.font.body
    }

    Image {
      id: barArt
      anchors.verticalCenter: parent.verticalCenter
      visible: root.showBarArt
      width: Math.round(root.barSize * 0.62)
      height: width
      fillMode: Image.PreserveAspectCrop
      asynchronous: true
      smooth: true
      sourceSize.width: 64
      sourceSize.height: 64
      source: root.showBarArt ? root.artDataUrl : ""
      opacity: root.playing ? 1 : 0.6
    }

    Item {
      id: marquee
      anchors.verticalCenter: parent.verticalCenter
      visible: root.showNowPlaying
      readonly property real maxWidth: Style.space(Math.max(0, Number(root.setting("titleWidth", 170)) || 170))
      readonly property real overflow: Math.max(0, marqueeText.implicitWidth - maxWidth)
      width: visible ? Math.min(marqueeText.implicitWidth, maxWidth) : 0
      height: marqueeText.implicitHeight
      clip: true

      Text {
        id: marqueeText
        textFormat: Text.PlainText
        text: root.label
        color: root.bar.barForeground
        opacity: root.playing ? 1 : 0.6
        font.family: root.bar.fontFamily
        font.pixelSize: Style.font.bodySmall
        onTextChanged: {
          x = 0
          if (marqueeAnimation.running) marqueeAnimation.restart()
        }
      }

      // Scroll long titles back and forth, pausing at each end.
      SequentialAnimation {
        id: marqueeAnimation
        running: marquee.visible && marquee.overflow > 0 && root.playing && !Style.reduceMotion
        loops: Animation.Infinite
        onRunningChanged: if (!running) marqueeText.x = 0
        PauseAnimation { duration: 2000 }
        NumberAnimation {
          target: marqueeText
          property: "x"
          from: 0
          to: -marquee.overflow
          duration: Math.max(1200, marquee.overflow * 35)
          easing.type: Easing.Linear
        }
        PauseAnimation { duration: 1500 }
        NumberAnimation {
          target: marqueeText
          property: "x"
          to: 0
          duration: 500
          easing.type: Easing.InOutQuad
        }
      }
    }

    Text {
      id: barPrevious
      anchors.verticalCenter: parent.verticalCenter
      leftPadding: Style.space(2)
      rightPadding: Style.space(2)
      visible: root.showBarControls
      textFormat: Text.PlainText
      text: "󰒮"
      color: barPreviousMouse.containsMouse ? Commons.Color.accent : root.bar.barForeground
      opacity: root.actionBusy ? 0.4 : 1
      font.family: root.bar.fontFamily
      font.pixelSize: Style.font.icon

      MouseArea {
        id: barPreviousMouse
        anchors.fill: parent
        anchors.margins: -Style.space(3)
        hoverEnabled: true
        cursorShape: Qt.PointingHandCursor
        onClicked: root.runAction("previous")
      }
    }

    Text {
      id: barPlayPause
      anchors.verticalCenter: parent.verticalCenter
      leftPadding: Style.space(2)
      rightPadding: Style.space(2)
      visible: root.showBarControls
      textFormat: Text.PlainText
      text: root.playIcon
      color: barPlayPauseMouse.containsMouse ? Commons.Color.accent : root.bar.barForeground
      opacity: root.actionBusy ? 0.4 : 1
      font.family: root.bar.fontFamily
      font.pixelSize: Style.font.icon

      MouseArea {
        id: barPlayPauseMouse
        anchors.fill: parent
        anchors.margins: -Style.space(3)
        hoverEnabled: true
        cursorShape: Qt.PointingHandCursor
        onClicked: root.runAction("play-pause")
        onWheel: function(wheel) {
          root.setVolume(root.volume + (wheel.angleDelta.y > 0 ? 0.05 : -0.05))
          root.bar.showTooltip(root, "Volume " + Math.round(root.volume * 100) + "%")
        }
        onExited: root.bar.hideTooltip(root)
      }
    }

    Text {
      id: barNext
      anchors.verticalCenter: parent.verticalCenter
      leftPadding: Style.space(2)
      rightPadding: Style.space(2)
      visible: root.showBarControls
      textFormat: Text.PlainText
      text: "󰒭"
      color: barNextMouse.containsMouse ? Commons.Color.accent : root.bar.barForeground
      opacity: root.actionBusy ? 0.4 : 1
      font.family: root.bar.fontFamily
      font.pixelSize: Style.font.icon

      MouseArea {
        id: barNextMouse
        anchors.fill: parent
        anchors.margins: -Style.space(3)
        hoverEnabled: true
        cursorShape: Qt.PointingHandCursor
        onClicked: root.runAction("next")
      }
    }

    Text {
      id: barLike
      anchors.verticalCenter: parent.verticalCenter
      leftPadding: Style.space(2)
      rightPadding: Style.space(2)
      visible: root.showBarControls && root.playbackId !== ""
      textFormat: Text.PlainText
      text: "󰋑"
      color: barLikeMouse.containsMouse ? Commons.Color.accent : root.liked ? Commons.Color.accent : root.bar.barForeground
      opacity: root.likeBusy ? 0.5 : 1
      font.family: root.bar.fontFamily
      font.pixelSize: Style.font.icon

      MouseArea {
        id: barLikeMouse
        anchors.fill: parent
        anchors.margins: -Style.space(3)
        hoverEnabled: true
        cursorShape: Qt.PointingHandCursor
        onClicked: root.toggleLike()
      }
    }
  }

  MouseArea {
    anchors.fill: parent
    hoverEnabled: true
    cursorShape: Qt.PointingHandCursor
    acceptedButtons: Qt.LeftButton | Qt.RightButton | Qt.MiddleButton

    onClicked: function(mouse) {
      if (mouse.button === Qt.MiddleButton) root.runAction(root.running ? "play-pause" : "launch")
      else if (mouse.button === Qt.RightButton && root.running) root.runAction("next")
      else root.toggle()
    }
    onWheel: function(wheel) {
      if (!root.running) return
      root.runAction(wheel.angleDelta.y > 0 ? "previous" : "next")
    }
    onEntered: root.bar.showTooltip(root, root.safeTooltipLabel)
    onExited: root.bar.hideTooltip(root)
  }

  // A layer-shell panel, unlike an xdg popup, takes keyboard focus when it
  // opens, so the search box can be typed into right away.
  KeyboardPanel {
    id: popup
    focusTarget: root.selectedTab === "search" ? searchField : null
    anchorItem: root
    bar: root.bar
    owner: root
    open: root.popupOpen
    contentWidth: popup.fittedContentWidth(Style.space(440))
    contentHeight: popup.fittedContentHeight(Style.space(560))

    Column {
      id: content
      anchors.fill: parent
      spacing: Style.space(12)

      Row {
        width: parent.width
        spacing: Style.space(12)
        visible: !root.signedIn || root.hasTrack

        BorderSurface {
          id: playerArtwork
          width: Style.space(88)
          height: width
          radius: Style.spacing.labelGap
          color: Style.normalFillFor(root.bar.foreground, Commons.Color.accent)
          borderSpec: Border.controlSpec("normal", root.bar.foreground, Commons.Color.accent)

          Image {
            anchors.fill: parent
            anchors.margins: Style.space(2)
            fillMode: Image.PreserveAspectCrop
            asynchronous: true
            sourceSize.width: 256
            sourceSize.height: 256
            source: root.artDataUrl
            visible: source !== ""
          }

          Text {
            anchors.centerIn: parent
            visible: root.artDataUrl === ""
            textFormat: Text.PlainText
            text: ""
            color: root.bar.foreground
            font.family: root.bar.fontFamily
            font.pixelSize: Style.font.displayLarge
          }
        }

        Column {
          width: parent.width - playerArtwork.width - parent.spacing
          anchors.verticalCenter: parent.verticalCenter
          spacing: Style.space(5)

          Row {
            width: parent.width
            spacing: Style.space(10)

            Text {
              width: parent.width - (likeButton.visible ? likeButton.width + parent.spacing : 0)
              textFormat: Text.PlainText
              text: root.title || "SoundCloud"
              color: root.bar.foreground
              font.family: root.bar.fontFamily
              font.pixelSize: Style.font.subtitle
              font.bold: true
              elide: Text.ElideRight
            }

            Text {
              id: likeButton
              anchors.verticalCenter: parent.verticalCenter
              visible: root.signedIn && root.playbackId !== ""
              textFormat: Text.PlainText
              text: "󰋑"
              color: root.liked ? Commons.Color.accent : root.bar.foreground
              opacity: root.likeBusy ? 0.5 : 1
              font.family: root.bar.fontFamily
              font.pixelSize: Style.font.icon

              MouseArea {
                anchors.fill: parent
                anchors.margins: -Style.space(4)
                cursorShape: Qt.PointingHandCursor
                enabled: !root.likeBusy
                onClicked: root.toggleLike()
              }
            }
          }

          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: SoundCloudModel.pendingLabel(root.playbackState) || root.artist || (!root.running ? (root.launchingBackend ? "Connecting…" : "Not connected") : (!root.loggedIn ? "Sign in once to continue" : ""))
            color: root.dim
            font.family: root.bar.fontFamily
            font.pixelSize: Style.font.bodySmall
            elide: Text.ElideRight
          }

          Item {
            width: parent.width
            height: playbackControls.implicitHeight
            visible: root.signedIn

            Row {
              id: playbackControls
              spacing: Style.space(4)

              Button {
                anchors.verticalCenter: parent.verticalCenter
                iconText: "󰒮"
                foreground: root.bar.foreground
                enabled: !root.actionBusy
                opacity: enabled ? 1 : 0.4
                onClicked: root.runAction("previous")
              }
              Rectangle {
                anchors.verticalCenter: parent.verticalCenter
                width: Style.space(36)
                height: width
                radius: width / 2
                color: playPauseMouse.containsMouse ? Qt.lighter(Commons.Color.accent, 1.15) : Commons.Color.accent
                enabled: !root.actionBusy
                opacity: enabled ? 1 : 0.4

                Text {
                  anchors.centerIn: parent
                  textFormat: Text.PlainText
                  text: root.playIcon
                  color: root.bar.background
                  font.family: root.bar.fontFamily
                  font.pixelSize: Style.font.iconLarge
                }

                MouseArea {
                  id: playPauseMouse
                  anchors.fill: parent
                  hoverEnabled: true
                  cursorShape: Qt.PointingHandCursor
                  onClicked: root.runAction("play-pause")
                }
              }
              Button {
                anchors.verticalCenter: parent.verticalCenter
                iconText: "󰒭"
                foreground: root.bar.foreground
                enabled: !root.actionBusy
                opacity: enabled ? 1 : 0.4
                onClicked: root.runAction("next")
              }
            }

            Row {
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              spacing: Style.space(6)

              Text {
                anchors.verticalCenter: parent.verticalCenter
                textFormat: Text.PlainText
                text: "󰕾"
                color: root.dim
                font.family: root.bar.fontFamily
                font.pixelSize: Style.font.icon
              }

              PanelSlider {
                anchors.verticalCenter: parent.verticalCenter
                width: Style.space(110)
                bar: root.bar
                value: root.volume
                step: 0.01
                onMoved: function(value) { root.setVolume(value) }
                onReleased: function(value) { root.setVolume(value) }
              }
            }
          }
        }
      }

      Column {
        width: parent.width
        spacing: Style.space(3)
        visible: root.signedIn && root.hasTrack

        Canvas {
          id: waveform
          width: parent.width
          height: Style.space(42)

          property real playedRatio: root.duration > 0
            ? Math.max(0, Math.min(1, root.position / root.duration))
            : 0

          property var levels: root.waveformLevels
          property color playedColor: Commons.Color.accent

          onPlayedRatioChanged: requestPaint()
          onLevelsChanged: requestPaint()
          onPlayedColorChanged: requestPaint()
          onWidthChanged: requestPaint()
          onHeightChanged: requestPaint()

          Connections {
            target: root.bar
            function onForegroundChanged() { waveform.requestPaint() }
          }

          onPaint: {
            var context = getContext("2d")
            context.reset()
            var dimColor = Qt.rgba(root.bar.foreground.r, root.bar.foreground.g, root.bar.foreground.b, 0.28)
            if (!levels || levels.length === 0) {
              // No real waveform for this track: plain progress bar.
              var lineHeight = 4
              var lineY = (height - lineHeight) / 2
              context.fillStyle = dimColor
              context.fillRect(0, lineY, width, lineHeight)
              context.fillStyle = playedColor
              context.fillRect(0, lineY, width * playedRatio, lineHeight)
              return
            }
            var count = levels.length
            var gap = 2
            var barWidth = Math.max(1, (width - (count - 1) * gap) / count)
            for (var index = 0; index < count; index++) {
              var barHeight = Math.max(3, height * Number(levels[index]) / 100)
              var x = index * (barWidth + gap)
              var y = (height - barHeight) / 2
              context.fillStyle = index / count <= playedRatio
                ? playedColor
                : dimColor
              context.fillRect(x, y, barWidth, barHeight)
            }
          }

          MouseArea {
            anchors.fill: parent
            cursorShape: Qt.PointingHandCursor
            enabled: root.duration > 0 && !root.actionBusy
            onClicked: function(mouse) {
              var ratio = Math.max(0, Math.min(1, mouse.x / width))
              root.position = root.duration * ratio
              waveform.requestPaint()
              root.runAction("seek", ratio)
            }
          }
        }

        Row {
          width: parent.width

          Text {
            textFormat: Text.PlainText
            text: root.formatTime(root.position)
            color: root.dim
            font.family: root.bar.fontFamily
            font.pixelSize: Style.font.caption
          }

          Item { width: parent.width - parent.children[0].implicitWidth - parent.children[2].implicitWidth; height: 1 }

          Text {
            textFormat: Text.PlainText
            text: root.formatTime(root.duration)
            color: root.dim
            font.family: root.bar.fontFamily
            font.pixelSize: Style.font.caption
          }
        }
      }

      Item {
        width: parent.width
        height: tabRow.implicitHeight
        visible: root.signedIn

        Row {
          id: tabRow
          spacing: Style.space(4)

          Button {
            text: "Home"
            foreground: root.bar.foreground
            enabled: !root.actionBusy
            selected: root.selectedTab === "home"
            onClicked: root.selectTab("home")
          }

          Button {
            text: "Feed"
            foreground: root.bar.foreground
            enabled: !root.actionBusy
            selected: root.selectedTab === "feed"
            onClicked: root.selectTab("feed")
          }

          Button {
            text: "Library"
            foreground: root.bar.foreground
            selected: root.isLibraryTab(root.selectedTab)
            onClicked: root.selectTab(root.lastLibraryTab)
          }
        }

        Row {
          anchors.right: parent.right
          anchors.verticalCenter: parent.verticalCenter
          spacing: Style.space(4)

          Button {
            iconText: "󰍉"
            tooltipText: "Search"
            foreground: root.bar.foreground
            selected: root.selectedTab === "search"
            onClicked: root.selectTab("search")
          }

          Button {
            iconText: "󰑐"
            tooltipText: "Refresh this list"
            foreground: root.bar.foreground
            enabled: !root.actionBusy
            onClicked: root.refreshCurrentList()
          }

          Button {
            iconText: "󰒝"
            tooltipText: "Shuffle this list"
            foreground: root.bar.foreground
            enabled: root.canShuffle && !root.actionBusy
            opacity: enabled ? 1 : 0.4
            onClicked: root.shuffleCurrentList()
          }
        }
      }

      PanelSeparator {
        visible: root.signedIn
        foreground: root.bar.foreground
      }

      Item {
        width: parent.width
        height: libraryRow.implicitHeight
        visible: root.signedIn && root.isLibraryTab(root.selectedTab)
          && !root.collectionOpenIn(root.selectedTab)

        Row {
          id: libraryRow
          spacing: Style.space(6)

          Repeater {
            model: [["likes", "Likes"], ["history", "History"], ["mixes", "Mixes"]]
            delegate: Button {
              required property var modelData
              text: modelData[1]
              fontSize: Style.font.bodySmall
              foreground: root.bar.foreground
              selected: root.selectedTab === modelData[0]
              onClicked: root.selectTab(modelData[0])
            }
          }
        }

        Button {
          anchors.right: parent.right
          text: "Open on web ↗"
          fontSize: Style.font.bodySmall
          foreground: root.dim
          onClicked: {
            Quickshell.execDetached(["omarchy", "launch", "browser", "https://soundcloud.com/you/library"])
            root.close()
          }
        }
      }

      TextField {
        id: searchField
        width: parent.width
        visible: root.signedIn && root.selectedTab === "search"
        foreground: root.bar.foreground
        accent: Commons.Color.accent
        placeholderText: root.searchKind === "playlists" ? "Search SoundCloud playlists"
          : (root.searchKind === "users" ? "Search SoundCloud artists" : "Search SoundCloud tracks")
        maximumLength: 120
        onAccepted: root.runSearch(text)
        Keys.onEscapePressed: {
          if (text !== "") text = ""
          else root.close()
        }
      }

      Row {
        spacing: Style.space(6)
        visible: searchField.visible && !root.collectionOpenIn("search")

        Repeater {
          model: [["tracks", "Tracks"], ["playlists", "Playlists"], ["users", "Artists"]]
          delegate: Button {
            required property var modelData
            text: modelData[1]
            fontSize: Style.font.bodySmall
            foreground: root.bar.foreground
            selected: root.searchKind === modelData[0]
            onClicked: root.setSearchKind(modelData[0])
          }
        }
      }

      Row {
        width: parent.width
        spacing: Style.space(8)
        visible: root.signedIn && root.collectionOpenIn(root.selectedTab)

        Button {
          id: collectionBack
          iconText: "󰅁"
          foreground: root.bar.foreground
          onClicked: root.closeCollection()
        }

        Text {
          anchors.verticalCenter: parent.verticalCenter
          width: parent.width - collectionBack.width - parent.spacing
          textFormat: Text.PlainText
          text: root.openedCollection ? root.openedCollection.title : ""
          color: root.bar.foreground
          font.family: root.bar.fontFamily
          font.pixelSize: Style.font.body
          font.bold: true
          elide: Text.ElideRight
        }
      }

      Item {
        width: parent.width
        height: Math.max(0, parent.height - y - (errorText.visible
          ? errorText.implicitHeight + parent.spacing : 0))
        visible: root.signedIn

        ListView {
          id: trackList
          anchors.fill: parent
          anchors.rightMargin: Style.space(6)
          clip: true
          spacing: Style.space(3)
          boundsBehavior: Flickable.StopAtBounds
          model: root.tracks
          onMovementEnded: root.loadMoreTracks(
            visibleArea.yPosition, visibleArea.heightRatio, atYEnd, true)

          footer: Item {
            width: trackList.width
            height: root.loadMorePending ? Style.space(28) : 0

            Text {
              anchors.centerIn: parent
              visible: root.loadMorePending
              textFormat: Text.PlainText
              text: "Loading more…"
              color: root.dim
              font.family: root.bar.fontFamily
              font.pixelSize: Style.font.caption
            }
          }

          delegate: Item {
            required property var modelData
            width: trackList.width
            height: Style.space(56)
            property var track: modelData
            property string artworkId: String(track.artworkId || "")
            property string trackArtDataUrl: String(root.trackArtworkData[artworkId] || "")
            property bool isCurrent: SoundCloudModel.isCurrentTrack(track.playbackId, root.playbackId)
            property string pendingLabel: isCurrent ? SoundCloudModel.pendingLabel(root.playbackState) : ""
            property bool failed: isCurrent && root.playbackState === "error"

            Component.onCompleted: root.requestTrackArtwork(artworkId)
            onArtworkIdChanged: root.requestTrackArtwork(artworkId)

            Rectangle {
              anchors.fill: parent
              radius: Style.spacing.labelGap
              color: Style.hoverFillFor(root.bar.foreground, Commons.Color.accent)
              visible: trackMouse.enabled && trackMouse.containsMouse
            }

            Rectangle {
              anchors.right: trackArtwork.left
              anchors.rightMargin: Style.space(3)
              anchors.verticalCenter: parent.verticalCenter
              width: Style.space(3)
              height: Style.space(40)
              radius: width / 2
              color: Commons.Color.accent
              visible: isCurrent
            }

            BorderSurface {
              id: trackArtwork
              width: Style.space(48)
              height: Style.space(48)
              anchors.left: parent.left
              anchors.leftMargin: Style.space(6)
              anchors.verticalCenter: parent.verticalCenter
              radius: Style.spacing.labelGap
              color: Style.normalFillFor(root.bar.foreground, Commons.Color.accent)
              borderSpec: Border.controlSpec("normal", root.bar.foreground, Commons.Color.accent)

              Image {
                anchors.fill: parent
                anchors.margins: Style.space(2)
                fillMode: Image.PreserveAspectCrop
                asynchronous: true
                sourceSize.width: 96
                sourceSize.height: 96
                source: trackArtDataUrl
                visible: trackArtDataUrl !== ""
              }

              Text {
                anchors.centerIn: parent
                visible: trackArtDataUrl === ""
                textFormat: Text.PlainText
                text: ""
                color: root.dim
                font.family: root.bar.fontFamily
                font.pixelSize: Style.font.icon
              }
            }

            Column {
              anchors.left: trackArtwork.right
              anchors.leftMargin: Style.space(9)
              anchors.right: trackDurationText.left
              anchors.rightMargin: Style.space(9)
              anchors.verticalCenter: parent.verticalCenter
              spacing: Style.space(2)

              Text {
                width: parent.width
                text: track.title || "Untitled"
                textFormat: Text.PlainText
                color: isCurrent ? Commons.Color.accent : root.bar.foreground
                font.bold: isCurrent
                font.family: root.bar.fontFamily
                font.pixelSize: Style.font.body
                elide: Text.ElideRight
              }

              Text {
                width: parent.width
                text: pendingLabel || (failed ? root.lastError || "Could not play this track" : root.trackDetails(track))
                textFormat: Text.PlainText
                color: failed ? root.bar.urgent : (pendingLabel ? Commons.Color.accent : root.dim)
                font.family: root.bar.fontFamily
                font.pixelSize: Style.font.caption
                elide: Text.ElideRight
              }
            }

            Text {
              id: trackDurationText
              anchors.right: parent.right
              anchors.rightMargin: Style.space(6)
              anchors.verticalCenter: parent.verticalCenter
              text: track.collection ? "󰅂" : root.trackDuration(track)
              textFormat: Text.PlainText
              color: root.dim
              font.family: root.bar.fontFamily
              font.pixelSize: Style.font.caption
            }

            MouseArea {
              id: trackMouse
              anchors.fill: parent
              hoverEnabled: true
              cursorShape: Qt.PointingHandCursor
              enabled: track.collection === true || ((!root.actionBusy || root.selectionBusy)
                && /^soundcloud:tracks:[1-9][0-9]*$/.test(String(track.playbackId || "")))
              onClicked: {
                if (track.collection === true) root.openCollection(modelData)
                else root.runAction("play", modelData.playbackId)
              }
            }
          }
        }

        Rectangle {
          anchors.right: parent.right
          width: Style.space(2)
          y: trackList.visibleArea.yPosition * parent.height
          height: Math.max(Style.space(18), trackList.visibleArea.heightRatio * parent.height)
          radius: width / 2
          color: Qt.rgba(root.bar.foreground.r, root.bar.foreground.g, root.bar.foreground.b, 0.35)
          visible: trackList.visibleArea.heightRatio < 1
        }

        Text {
          anchors.centerIn: parent
          visible: root.tracksLoading && root.tracks.length === 0
          textFormat: Text.PlainText
          text: root.collectionOpenIn(root.selectedTab) ? "Loading tracks…"
            : (root.selectedTab === "search" ? "Searching…"
            : "Loading " + ({ home: "Home", feed: "Feed", likes: "Likes", history: "History", mixes: "your mixes" })[root.selectedTab] + "…")
          color: root.dim
          font.family: root.bar.fontFamily
          font.pixelSize: Style.font.body
        }

        Column {
          anchors.centerIn: parent
          visible: !root.tracksLoading && root.tracks.length === 0
          spacing: Style.space(8)

          Text {
            anchors.horizontalCenter: parent.horizontalCenter
            width: Math.min(implicitWidth, trackList.width)
            elide: Text.ElideRight
            textFormat: Text.PlainText
            text: root.selectedTab === "likes" ? "No liked tracks yet"
              : root.selectedTab === "history" ? "No listening history yet"
              : (root.selectedTab === "mixes" && !root.collectionOpenIn("mixes") ? "No mixes yet"
              : (root.selectedTab !== "search" || root.collectionOpenIn("search") ? "No tracks found"
              : (root.searchQuery === "" ? "Type a search and press Enter" : "No results for “" + root.searchQuery + "”")))
            color: root.dim
            font.family: root.bar.fontFamily
            font.pixelSize: Style.font.body
          }

          Button {
            anchors.horizontalCenter: parent.horizontalCenter
            text: "Retry"
            visible: root.selectedTab !== "search" || root.searchQuery !== ""
            foreground: root.bar.foreground
            enabled: !root.actionBusy
            onClicked: root.refreshCurrentList()
          }
        }
      }

      Text {
        width: parent.width
        visible: root.running && !root.loggedIn
        textFormat: Text.PlainText
        text: "A SoundCloud window opens. Sign in there once, then close it. You stay signed in."
        color: root.dim
        font.family: root.bar.fontFamily
        font.pixelSize: Style.font.caption
        horizontalAlignment: Text.AlignHCenter
        wrapMode: Text.WordWrap
      }

      Button {
        anchors.horizontalCenter: parent.horizontalCenter
        visible: !root.signedIn
        text: root.running ? "Show SoundCloud sign in" : "Connect"
        foreground: root.bar.foreground
        enabled: !root.actionBusy
        onClicked: root.runAction(root.running ? "show" : "ensure")
      }

      Text {
        id: errorText
        width: parent.width
        visible: root.lastError !== ""
          && !SoundCloudModel.errorShownOnRow(root.tracks, root.playbackId, root.playbackState)
        textFormat: Text.PlainText
        text: root.lastError
        color: root.bar.urgent
        font.family: root.bar.fontFamily
        font.pixelSize: Style.font.caption
        wrapMode: Text.WordWrap
      }

    }
  }

  // Coalesce slider drags and wheel ticks into one volume command.
  Timer {
    id: volumeSendTimer
    interval: 90
    repeat: false
    onTriggered: root.sendCommand("volume:" + root.volume.toFixed(2), "volume")
  }

  Timer {
    id: searchFocusTimer
    property int attempts: 0
    interval: 40
    repeat: true
    onTriggered: {
      attempts += 1
      if (root.popupOpen && root.selectedTab === "search" && searchField.visible)
        searchField.forceActiveFocus()
      if (searchField.activeFocus || attempts >= 15 || !root.popupOpen) stop()
    }
  }

  Timer {
    id: trackReloadTimer
    interval: 100
    repeat: false
    onTriggered: root.refreshTracks()
  }

  Timer {
    interval: 30000
    repeat: true
    running: root.backendConnected
    onTriggered: root.sendCommand("status", "status")
  }

  Component {
    id: socketComponent

    Socket {
      path: root.socketPath
      connected: root.backendWanted && root.socketPath !== ""
      parser: SplitParser {
        splitMarker: ""
        onRead: function(chunk) { root.handleSocketChunk(chunk) }
      }
      onConnectionStateChanged: {
        if (connected) root.initializeConnection()
        else {
          root.resetConnectionState()
          // Drop the last track so a dead backend never looks like it is playing.
          root.applyStatus({ running: false, playerPresent: false })
        }
      }
    }
  }

  Loader {
    id: socketLoader
    active: false
    sourceComponent: socketComponent
  }

  property int reconnectAttempt: 0

  Timer {
    id: reconnectTimer
    interval: Math.min(1500, 100 + root.reconnectAttempt * 100)
    repeat: root.launchingBackend
    triggeredOnStart: true
    running: root.backendWanted && !root.backendConnected
      && (root.socketProbePending || root.launchingBackend)
    onTriggered: {
      root.socketProbePending = false
      root.reconnectAttempt = Math.min(14, root.reconnectAttempt + 1)
      // ensure/launch can exit 0 before the daemon is ready — or after it crashed.
      // Stop saying "Connecting…" once probes have had a fair chance.
      if (root.launchingBackend && root.reconnectAttempt >= 14 && !root.backendConnected) {
        root.launchingBackend = false
        root.actionBusy = false
        if (!root.lastError) root.lastError = "Could not connect to SoundCloud"
      }
      socketLoader.active = false
      socketLoader.active = true
    }
  }

  Process {
    id: desktopEntryProcess
    running: false
    command: ["/usr/bin/python3", "-I", helperPath, "install-desktop-entry"]
  }

  Process {
    id: launcherProcess
    running: false
    command: []
    stdout: SplitParser {
      onRead: function(line) {
        var error = SoundCloudModel.launchError(line)
        if (error) root.lastError = error
      }
    }
    onStarted: root.lastError = ""
    onExited: function(exitCode) {
      if (exitCode !== 0) {
        root.actionBusy = false
        root.launchingBackend = false
        if (!root.lastError) root.lastError = "Could not start SoundCloud"
      } else {
        root.socketProbePending = true
      }
      reconnectTimer.restart()
    }
  }
}
