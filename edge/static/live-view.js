(function (global) {
  "use strict";

  var MTX_WEBRTC_PORT = 8889;
  var CONNECT_TIMEOUT_MS = 9000;
  var STALL_SECS = 8;
  var DISCONNECT_GRACE_MS = 5000;
  var RETRY_MIN_MS = 800;
  var RETRY_MAX_MS = 8000;

  var CV_PREFIX = (location.pathname.match(/^(\/[^/]+)\/ui(?:\/|$)/) || [])[1] || "";
  var FLEET = !!CV_PREFIX;

  var EDGE = FLEET ? CV_PREFIX.slice(1) : null;
  var edgePromise = null;

  function edgeId() {
    if (EDGE !== null) return Promise.resolve(EDGE);
    if (!edgePromise) {
      edgePromise = fetch("/api/v1/account")
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (a) {
          EDGE = (a && a.edge_id) || "";
          return EDGE;
        })
        .catch(function () { EDGE = ""; return EDGE; });
    }
    return edgePromise;
  }

  function liveToken(name) {
    return fetch("/api/v1/media/token", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ camera: name }),
    })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (a) { return (a && a.token) || null; })
      .catch(function () { return null; });
  }

  function pathName(id) {
    return String(id || "").trim().replace(/[^A-Za-z0-9_-]+/g, "-") || "cam";
  }
  function streamPath(id, edge) {
    var e = String(edge || "").trim().replace(/[^A-Za-z0-9_-]+/g, "-");
    return e ? e + "/" + pathName(id) : pathName(id);
  }

  var lanSecure = null;
  function schemeOrder() {
    var pageSecure = location.protocol === "https:";
    if (FLEET) return [pageSecure];
    if (lanSecure !== null) return [lanSecure];
    return pageSecure ? [true, false, "console"] : [false, true];
  }
  function origin(secure) {
    if (FLEET) return location.origin;
    if (secure === "console") return location.origin + "/api/v1/media/whep";
    return (secure ? "https" : "http") + "://" + location.hostname + ":" + MTX_WEBRTC_PORT;
  }

  function iceComplete(peer) {
    return new Promise(function (resolve) {
      if (peer.iceGatheringState === "complete") return resolve();
      var t = setTimeout(resolve, 2500);
      peer.addEventListener("icegatheringstatechange", function () {
        if (peer.iceGatheringState === "complete") { clearTimeout(t); resolve(); }
      });
    });
  }

  function liveView(videoEl, cameraId, opts) {
    opts = opts || {};
    var onState = opts.onState || function () {};
    var stopped = false;
    var connecting = false;
    var pc = null;
    var retry = RETRY_MIN_MS;
    var watchdog = null;
    var graceTimer = null;
    var reconnectTimer = null;
    var lastTime = -1;
    var lastProgress = 0;
    var state = "";

    var wantAudio = false;

    videoEl.muted = true;
    videoEl.autoplay = true;
    videoEl.playsInline = true;
    videoEl.setAttribute("playsinline", "");

    function setState(s) {
      if (s === state) return;
      state = s;
      onState(s);
    }
    function clearGrace() { if (graceTimer) { clearTimeout(graceTimer); graceTimer = null; } }
    function clearReconnect() { if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; } }
    function closePeer() {
      if (pc) { try { pc.close(); } catch (e) {  } pc = null; }
      try { videoEl.srcObject = null; } catch (e) {  }
    }
    function play() { var p = videoEl.play(); if (p && p.catch) p.catch(function () {  }); }
    function audioTracks() {
      var s = videoEl.srcObject;
      return (s && s.getAudioTracks) ? s.getAudioTracks() : [];
    }

    function handleConnState(peer) {
      if (pc !== peer) return;
      var s = peer.connectionState;
      if (s === "connected") { clearGrace(); retry = RETRY_MIN_MS; setState("live"); play(); return; }
      if (s === "disconnected") {
        setState("stalled");
        if (!graceTimer) graceTimer = setTimeout(function () {
          graceTimer = null;
          if (pc === peer && peer.connectionState !== "connected") reconnect();
        }, DISCONNECT_GRACE_MS);
        return;
      }
      if (s === "failed" || s === "closed") reconnect();
    }

    function attempt(url) {
      return new Promise(function (resolve, reject) {
        var peer = new RTCPeerConnection({
          iceServers: [{ urls: "stun:stun.l.google.com:19302" }],
        });
        pc = peer;
        var settled = false;
        var guard = setTimeout(function () { fail("timeout"); }, CONNECT_TIMEOUT_MS);
        function fail(why) {
          if (settled) return;
          settled = true;
          clearTimeout(guard);
          try { peer.close(); } catch (e) {  }
          if (pc === peer) pc = null;
          reject(new Error(why));
        }
        function ok() {
          if (settled) return;
          settled = true;
          clearTimeout(guard);
          resolve();
        }

        peer.addTransceiver("video", { direction: "recvonly" });
        if (opts.audio) peer.addTransceiver("audio", { direction: "recvonly" });
        peer.ontrack = function (e) {
          videoEl.srcObject = e.streams[0];
          if (e.track && e.track.kind === "audio") {
            e.track.enabled = wantAudio;
            videoEl.muted = !wantAudio;
            if (opts.onAudio) opts.onAudio(true);
          }
        };
        peer.onconnectionstatechange = function () {
          var s = peer.connectionState;
          if (s === "connected") { ok(); return; }
          if (!settled) {
            if (s === "failed" || s === "closed") fail("peer " + s);
            return;
          }
          handleConnState(peer);
        };

        peer.createOffer()
          .then(function (offer) { return peer.setLocalDescription(offer); })
          .then(function () { return iceComplete(peer); })
          .then(function () { return liveToken(pathName(cameraId)); })
          .then(function (token) {
            if (!token) throw new Error("not signed in");
            return fetch(url, {
              method: "POST",
              headers: { "Content-Type": "application/sdp", Authorization: "Bearer " + token },
              body: peer.localDescription.sdp,
            });
          })
          .then(function (res) {
            if (!res.ok) throw new Error("WHEP HTTP " + res.status);
            return res.text();
          })
          .then(function (sdp) {
            return peer.setRemoteDescription({ type: "answer", sdp: sdp });
          })
          .catch(function (e) { fail((e && e.message) || "whep error"); });
      });
    }

    async function connect() {
      if (stopped || connecting) return;
      if (pc && pc.connectionState === "connected") { setState("live"); play(); return; }
      connecting = true;
      clearReconnect();
      setState("connecting");
      try {
        var edge = await edgeId();
        if (stopped) return;
        var path = streamPath(cameraId, edge);
        var order = schemeOrder();
        for (var i = 0; i < order.length; i++) {
          try {
            await attempt(origin(order[i]) + "/" + path + "/whep");
            if (stopped) { closePeer(); return; }
            if (!FLEET) lanSecure = order[i];
            retry = RETRY_MIN_MS;
            lastTime = -1;
            lastProgress = Date.now();
            setState("live");
            play();
            return;
          } catch (e) {
            if (stopped) return;
          }
        }
        setState("offline");
        schedule();
      } finally {
        connecting = false;
      }
    }

    function schedule() {
      if (stopped) return;
      clearReconnect();
      reconnectTimer = setTimeout(connect, retry);
      retry = Math.min(Math.round(retry * 1.7), RETRY_MAX_MS);
    }

    function reconnect() {
      if (stopped) return;
      clearGrace();
      closePeer();
      setState("offline");
      schedule();
    }

    function onVisibility() {
      if (stopped || document.hidden) return;
      lastTime = -1;
      lastProgress = Date.now();
      clearGrace();
      if (pc && pc.connectionState === "connected") { setState("live"); play(); }
      else if (!connecting) { retry = RETRY_MIN_MS; connect(); }
    }
    document.addEventListener("visibilitychange", onVisibility);

    watchdog = setInterval(function () {
      if (stopped || document.hidden || state !== "live") return;
      var t = videoEl.currentTime;
      if (t !== lastTime) { lastTime = t; lastProgress = Date.now(); return; }
      if ((Date.now() - lastProgress) / 1000 > STALL_SECS) {
        setState("stalled");
        reconnect();
      }
    }, 1000);

    connect();

    return {
      listen: function (on) {
        var tracks = audioTracks();
        wantAudio = !!on;
        tracks.forEach(function (t) { t.enabled = wantAudio; });
        videoEl.muted = !wantAudio;
        if (wantAudio && tracks.length) play();
        return tracks.length > 0;
      },
      listening: function () {
        var tracks = audioTracks();
        return !videoEl.muted && tracks.length > 0 && tracks[0].enabled;
      },
      hasAudio: function () { return audioTracks().length > 0; },
      audioLevel: function () {
        if (!pc) return Promise.resolve(0);
        return pc.getStats().then(function (report) {
          var level = 0;
          report.forEach(function (s) {
            if (s.type === "inbound-rtp" && s.kind === "audio" && s.audioLevel != null)
              level = s.audioLevel;
          });
          return level;
        }).catch(function () { return 0; });
      },
      stop: function () {
        stopped = true;
        wantAudio = false;
        clearInterval(watchdog);
        clearGrace();
        clearReconnect();
        document.removeEventListener("visibilitychange", onVisibility);
        closePeer();
      },
    };
  }

  global.liveView = liveView;
  global.cvEdgeId = edgeId;
})(window);
