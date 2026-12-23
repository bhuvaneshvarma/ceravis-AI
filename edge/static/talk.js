(function (global) {
  "use strict";

  var PREFIX = global.CERAVIS_PREFIX ||
    ((location.pathname.match(/^(\/[^/]+)\/ui(?:\/|$)/) || [])[1] || "");
  var WARM_MS = 8000;
  var PING_MS = 20000;
  var CONNECT_TIMEOUT_MS = 9000;
  var RETRY_MIN_MS = 300;
  var RETRY_MAX_MS = 3000;
  var REJOIN_GIVE_UP_MS = 15000;
  var OUTBOX_MAX_FRAMES = 5;
  var SOCKET_MAX_BUFFERED = 960;
  var PASSWORD_CODES = { unauthorized: 1, no_credential: 1, cooldown: 1 };
  var CLIENT_ID = "pg-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 8);

  var edgePromise = null;
  function edgeId() {
    if (typeof global.cvEdgeId === "function") return global.cvEdgeId();
    if (PREFIX) return Promise.resolve(PREFIX.slice(1));
    if (!edgePromise) {
      edgePromise = fetch("/api/v1/account")
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (a) { return (a && a.edge_id) || ""; })
        .catch(function () { return ""; });
    }
    return edgePromise;
  }

  function identity() {
    return "&name=" + encodeURIComponent(global.CV_TALK_NAME || "CERAVIS live wall") +
      (global.CV_TALK_USER_ID ? "&user_id=" + encodeURIComponent(global.CV_TALK_USER_ID) : "");
  }

  function micError(err) {
    var name = (err && err.name) || "";
    if (name === "NotAllowedError" || name === "SecurityError")
      return "Microphone blocked. Allow microphone access for this site in your " +
             "browser's address-bar permissions, then try again.";
    if (name === "NotFoundError" || name === "OverconstrainedError")
      return "No microphone found on this device.";
    if (name === "NotReadableError")
      return "The microphone is in use by another app.";
    return "Could not open the microphone" + (name ? " (" + name + ")" : "") + ".";
  }

  function contextError() {
    if (!global.isSecureContext)
      return "Talk-back needs a secure (https) page. Open the CERAVIS address " +
             "your device was given (https://…), not the http://" +
             location.hostname + " one.";
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia)
      return "This browser cannot capture a microphone.";
    if (!global.AudioWorkletNode)
      return "This browser is too old for talk-back (no AudioWorklet).";
    if (!global.WebSocket) return "This browser cannot open a WebSocket.";
    return "";
  }

  var graph = null;
  var warmTimer = null;
  var gain = 0;
  var owner = null;

  function route(ev) {
    var d = ev.data;
    if (d && d.type === "audio" && owner) owner.frame(d);
  }

  function releaseGraph() {
    if (!graph) return;
    try { graph.node.disconnect(); } catch (e) {}
    try { graph.source.disconnect(); } catch (e) {}
    try { graph.stream.getTracks().forEach(function (t) { t.stop(); }); } catch (e) {}
    try { graph.ctx.close(); } catch (e) {}
    graph = null;
  }

  function acquireGraph() {
    if (warmTimer) { clearTimeout(warmTimer); warmTimer = null; }
    if (graph) {
      if (graph.ctx.state !== "running")
        return graph.ctx.resume().catch(function () {}).then(function () { return graph; });
      return Promise.resolve(graph);
    }
    return navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: true, noiseSuppression: true, autoGainControl: true,
      },
      video: false,
    }).then(function (stream) {
      var ctx;
      try { ctx = new (global.AudioContext || global.webkitAudioContext)({ sampleRate: 8000 }); }
      catch (e) { ctx = new (global.AudioContext || global.webkitAudioContext)(); }
      return ctx.audioWorklet.addModule("talk-worklet.js").then(function () {
        var source = ctx.createMediaStreamSource(stream);
        var node = new AudioWorkletNode(ctx, "talk-processor");
        source.connect(node);
        var sink = ctx.createGain();
        sink.gain.value = 0;
        node.connect(sink).connect(ctx.destination);
        node.port.onmessage = route;
        if (gain) node.port.postMessage({ type: "gain", value: gain });
        graph = { ctx: ctx, stream: stream, node: node, source: source };
        return ctx.resume().catch(function () {}).then(function () { return graph; });
      });
    });
  }

  function mute(on) {
    if (graph) graph.node.port.postMessage({ type: "mute", value: !!on });
  }

  function keepWarm() {
    if (warmTimer) clearTimeout(warmTimer);
    warmTimer = setTimeout(releaseGraph, WARM_MS);
  }

  function attach(button, cameraId, opts) {
    opts = opts || {};
    var onState = opts.onState || function () {};
    var ws = null, open = false, connecting = false;
    var pressed = false;
    var state = "";
    var sentence = "", refusal = "";
    var outbox = [];
    var holdMs = 58000, idleTimer = null, pingTimer = null;
    var rejoining = false, rejoinUntil = 0, rejoinDelay = RETRY_MIN_MS, rejoinTimer = null;

    function setState(s, detail) {
      state = s;
      button.dataset.talk = s;
      onState(s, detail || "");
    }

    function sendJson(obj) {
      if (ws && ws.readyState === 1 && open) ws.send(JSON.stringify(obj));
    }

    function flush() {
      while (outbox.length && ws && ws.readyState === 1 && open &&
             ws.bufferedAmount < SOCKET_MAX_BUFFERED) ws.send(outbox.shift());
      while (outbox.length > OUTBOX_MAX_FRAMES) outbox.shift();
    }

    function speak() { mute(false); setState("live"); flush(); }
    function quiet() { if (owner === me) mute(true); }

    function idleSoon() {
      clearTimeout(idleTimer);
      idleTimer = setTimeout(function () { if (!pressed) closeSocket(); }, holdMs);
    }

    function closeSocket() {
      clearInterval(pingTimer); clearTimeout(idleTimer);
      var s = ws;
      ws = null; open = false;
      if (s) { try { if (s.readyState === 1) s.send(JSON.stringify({ type: "stop" })); s.close(); } catch (e) {} }
    }

    var me = {
      camera: cameraId,
      frame: function (d) {
        if (opts.onLevel) opts.onLevel(pressed ? (d.peak || 0) : 0);
        if (!pressed) return;
        outbox.push(d.frame);
        if (open) flush();
        else while (outbox.length > OUTBOX_MAX_FRAMES) outbox.shift();
      },
      hangUp: function () { if (pressed) release(); },
    };

    function connect() {
      if (ws || connecting) return;
      connecting = true;
      edgeId().then(function (edge) {
        connecting = false;
        if (ws || (!pressed && !rejoining)) return;
        var scheme = location.protocol === "https:" ? "wss://" : "ws://";
        var sock = new WebSocket(scheme + location.host + PREFIX + "/api/v1/talkback/" +
          encodeURIComponent(cameraId) + "/stream?client_id=" + encodeURIComponent(CLIENT_ID) +
          (edge ? "&edge_id=" + encodeURIComponent(edge) : "") + identity());
        sock.binaryType = "arraybuffer";
        ws = sock;
        var timer = setTimeout(function () { if (!open && ws === sock) sock.close(); },
                               CONNECT_TIMEOUT_MS);

        sock.onmessage = function (ev) {
          var m;
          try { m = JSON.parse(ev.data); } catch (e) { return; }
          if (m.type === "open") {
            clearTimeout(timer);
            open = true;
            rejoining = false; rejoinUntil = 0; rejoinDelay = RETRY_MIN_MS;
            if (m.mic_gain) {
              gain = m.mic_gain;
              if (graph) graph.node.port.postMessage({ type: "gain", value: gain });
            }
            if (m.hold_secs > 2) holdMs = (m.hold_secs - 2) * 1000;
            clearInterval(pingTimer);
            pingTimer = setInterval(function () { sendJson({ type: "ping" }); }, PING_MS);
            if (!pressed) {
              sendJson({ type: "release" });
              setState("idle");
              idleSoon();
            } else if (graph) speak();
          } else if (m.type === "error") {
            sentence = m.message || "";
            refusal = m.code || "";
          } else if (m.type === "stats") {
            if (opts.onHealth) opts.onHealth(m);
          }
        };

        sock.onclose = function (ev) {
          clearTimeout(timer);
          if (ws !== sock) return;
          ws = null; open = false;
          clearInterval(pingTimer);
          var code = refusal || (/^([a-z_]+):/.exec(ev.reason || "") || [])[1] || "";
          var why = sentence || (ev.reason || "").replace(/^[a-z_]+:\s*/, "");
          sentence = ""; refusal = "";
          if (code) {
            pressed = false; rejoining = false; outbox.length = 0; quiet();
            setState("error", why || "The camera's speaker is not available.");
            if (PASSWORD_CODES[code] && opts.onRefused) opts.onRefused(code);
            return;
          }
          if (!pressed) { rejoining = false; setState("idle"); return; }
          if (ev.code === 1000 || ev.code === 1001) { connect(); return; }
          if (rejoin()) return;
          pressed = false; outbox.length = 0; quiet();
          setState("error", "Lost the connection to the device. Press again to retry.");
        };
        sock.onerror = function () { };
      });
    }

    function rejoin() {
      var now = Date.now();
      if (!rejoinUntil) rejoinUntil = now + REJOIN_GIVE_UP_MS;
      if (now >= rejoinUntil) { rejoining = false; rejoinUntil = 0; return false; }
      rejoining = true;
      setState("reconnecting");
      rejoinTimer = setTimeout(function () { if (rejoining && !ws) connect(); }, rejoinDelay);
      rejoinDelay = Math.min(Math.round(rejoinDelay * 1.8), RETRY_MAX_MS);
      return true;
    }

    function press() {
      if (pressed) return;
      var problem = contextError();
      if (problem) { setState("error", problem); return; }
      if (owner && owner !== me) owner.hangUp();
      owner = me;
      pressed = true;
      outbox.length = 0;
      clearTimeout(idleTimer);
      setState("connecting");
      acquireGraph().then(function () {
        if (pressed && open) speak();
      }).catch(function (err) {
        if (!pressed) return;
        pressed = false;
        sendJson({ type: "release" });
        setState("error", micError(err));
      });
      if (!open) connect();
    }

    function release() {
      if (!pressed) return;
      pressed = false;
      quiet();
      outbox.length = 0;
      if (owner === me) keepWarm();
      if (rejoining) {
        rejoining = false; rejoinUntil = 0; clearTimeout(rejoinTimer);
        closeSocket();
      } else {
        sendJson({ type: "release" });
        idleSoon();
      }
      setState("idle");
    }

    function showFloor(f) {
      f = f || { state: "free" };
      var mine = f.client_id === CLIENT_ID;
      if (opts.onFloor) opts.onFloor(f.state || "free", f.by || "", mine);
      if (pressed || state === "connecting" || state === "live" || state === "reconnecting") return;
      setState(f.state && f.state !== "free" && !mine ? "busy" : "idle");
    }

    button.addEventListener("pointerdown", function (e) {
      e.preventDefault();
      e.stopPropagation();
      try { button.setPointerCapture(e.pointerId); } catch (err) {}
      press();
    });
    ["pointerup", "pointercancel"].forEach(function (name) {
      button.addEventListener(name, function (e) { e.stopPropagation(); release(); });
    });
    button.addEventListener("click", function (e) { e.stopPropagation(); });

    function onHidden() { if (document.hidden) release(); }
    global.addEventListener("blur", release);
    document.addEventListener("visibilitychange", onHidden);

    setState("idle");

    return {
      press: press,
      release: release,
      stop: release,
      showFloor: showFloor,
      isLive: function () { return pressed && open; },
      isHeld: function () { return pressed || rejoining; },
      destroy: function () {
        release();
        closeSocket();
        clearTimeout(rejoinTimer);
        global.removeEventListener("blur", release);
        document.removeEventListener("visibilitychange", onHidden);
        if (owner === me) owner = null;
      },
    };
  }

  global.cvTalk = { attach: attach, release: releaseGraph, contextError: contextError,
                    clientId: CLIENT_ID };
})(window);
