(function (global) {
  "use strict";

  var MIC_SVG =
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<rect x="9" y="2" width="6" height="11" rx="3"/>' +
    '<path d="M5 10a7 7 0 0 0 14 0"/><path d="M12 17v4"/></svg>';

  var SPEAKER_SVG =
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<path d="M11 5 6 9H2v6h4l5 4V5Z"/>' +
    '<path d="M15.5 8.5a5 5 0 0 1 0 7"/><path d="M18.5 5.5a9 9 0 0 1 0 13"/></svg>';

  var state = { enabled: false, byId: {}, error: "" };

  var REFRESH_MS = 15000;
  var inflight = null;
  var readAt = 0;

  function ensure() {
    if (!inflight || Date.now() - readAt > REFRESH_MS) inflight = refresh();
    return inflight;
  }

  function refresh() {
    inflight = edgeIdOrEmpty().then(function (edge) {
      return api("/api/v1/talkback/cameras" +
                 (edge ? "?edge_id=" + encodeURIComponent(edge) : ""));
    }).then(function (r) {
      readAt = Date.now();
      state.enabled = !!r.enabled;
      state.error = "";
      state.byId = {};
      (r.cameras || []).forEach(function (c) { state.byId[c.camera_id] = c; });
      applyInventory();
      return state;
    }).catch(function (e) {
      inflight = null;
      state.enabled = false;
      var d = (e && e.detail) || {};
      state.error = d.message ||
        "Could not read the talk-back settings from this device. The live " +
        "video is unaffected; the microphone is unavailable until this answers.";
      return state;
    });
    return inflight;
  }

  function edgeIdOrEmpty() {
    return (typeof global.cvEdgeId === "function") ? global.cvEdgeId() : Promise.resolve("");
  }

  function mountListen(tile, camera, stream) {
    if (!stream || !stream.listen || tile.querySelector(".listen-btn")) return null;

    var btn = document.createElement("button");
    btn.className = "listen-btn";
    btn.type = "button";
    btn.dataset.listen = "off";
    btn.innerHTML = SPEAKER_SVG + '<span class="talk-label">Listen</span>';
    btn.title = "Hear this room";
    btn.setAttribute("aria-label", "Listen to " +
      prettyLabel(camera.camera_name || camera.camera_id));
    tile.appendChild(btn);

    var on = stream.listening ? stream.listening() : false;
    var label = btn.querySelector(".talk-label");
    var meter = null;

    function meterOn(run) {
      if (run && !meter && stream.audioLevel) {
        meter = setInterval(function () {
          stream.audioLevel().then(function (l) {
            btn.style.setProperty("--listen-level", Math.min(1, l * 4).toFixed(2));
          });
        }, 250);
      } else if (!run && meter) {
        clearInterval(meter);
        meter = null;
        btn.style.removeProperty("--listen-level");
      }
    }

    function apply() {
      var has = stream.listen(on);
      var live = stream.listening ? stream.listening() : (on && has);
      var s = on ? (live ? "on" : "waiting") : "off";
      btn.dataset.listen = s;
      label.textContent =
        s === "on" ? "Listening" :
        s === "waiting" ? "Waiting for audio…" : "Listen";
      btn.setAttribute("aria-pressed", on ? "true" : "false");
      meterOn(s === "on");
      return has;
    }

    btn.onclick = function (e) {
      e.stopPropagation();
      var armed = stream.listening ? stream.listening() : on;
      on = !(armed || btn.dataset.listen === "waiting");
      apply();
    };

    var handle = {
      audioArrived: function () { if (on) apply(); },
      detach: function () { meterOn(false); },
      destroy: function () {
        on = false;
        try { apply(); } catch (e) {}
        meterOn(false);
      },
    };
    apply();
    return handle;
  }

  function mount(tile, camera, stream) {
    var listener = mountListen(tile, camera, stream);
    if (listener) tile.cvListen = listener;
    if (tile.querySelector(".talk-btn")) return null;

    if (state.error) {
      var warn = document.createElement("button");
      warn.className = "talk-btn";
      warn.type = "button";
      warn.dataset.talk = "error";
      warn.innerHTML = MIC_SVG + '<span class="talk-label">Talk unavailable</span>';
      warn.title = state.error;
      warn.onclick = function (e) {
        e.stopPropagation();
        toast(state.error, "err", 6000);
        refresh().then(function () { remount(tile, camera, stream); });
      };
      tile.appendChild(warn);
      return null;
    }

    if (!state.enabled) return null;

    var btn = document.createElement("button");
    btn.className = "talk-btn";
    btn.type = "button";
    btn.innerHTML = MIC_SVG + '<span class="talk-label">Hold to talk</span>';
    btn.title = "Hold to speak through this camera";
    btn.setAttribute("aria-label", "Hold to speak through " +
      prettyLabel(camera.camera_name || camera.camera_id));
    tile.appendChild(btn);

    var entry = state.byId[camera.camera_id] || {};
    var ready = (entry.readiness || {}).state || "unknown";
    var label = btn.querySelector(".talk-label");
    remember(tile, camera, stream, entry);

    if (!entry.configured || ready === "needs_password" || ready === "rejected" ||
        ready === "paused") {
      btn.dataset.talk = "setup";
      btn.disabled = true;
      label.textContent = ready === "paused" ? "Talk paused" : "Talk unavailable";
      btn.title = (entry.readiness && entry.readiness.message) ||
        "Talk-back is not available on this camera right now.";
      return null;
    }
    if (ready === "unsupported") {
      btn.remove();
      return null;
    }

    var speaker = "";
    var handle = cvTalk.attach(btn, camera.camera_id, {
      onState: function (s, detail) {
        label.textContent =
          s === "live" ? "On air" :
          s === "connecting" ? "Connecting…" :
          s === "reconnecting" ? "Reconnecting…" :
          s === "busy" ? (speaker || "Someone") + " is talking" :
          s === "error" ? "Try again" :
          ready === "unreachable" ? "Speaker offline" :
          ready === "in_use" ? "Speaker in use" : "Hold to talk";
        if (s === "idle" && (ready === "unreachable" || ready === "in_use"))
          btn.title = entry.readiness.message || btn.title;
        if (s === "error" && detail) toast(detail, "err", 5000);
      },
      onFloor: function (state, by, mine) {
        speaker = state !== "free" && !mine ? by : "";
      },
      onLevel: function (peak) {
        btn.style.setProperty("--talk-level", Math.min(1, peak * 3).toFixed(2));
      },
      onRefused: function () {
        refresh().then(function () { remountIfIdle(tile); });
      },
    });
    tile.cvTalk = handle;
    handle.showFloor(entry.floor);
    return handle;
  }

  function unmount(tile) {
    forget(tile);
    if (tile.cvTalk) { tile.cvTalk.destroy(); tile.cvTalk = null; }
    if (tile.cvListen) { tile.cvListen.destroy(); tile.cvListen = null; }
  }

  function noteAudio(tile) {
    if (tile && tile.cvListen) tile.cvListen.audioArrived();
  }

  var mounted = [];

  function signature(entry) {
    return [entry.configured ? 1 : 0, (entry.readiness || {}).state || ""].join("|");
  }
  function remember(tile, camera, stream, entry) {
    var row = mounted.filter(function (m) { return m.tile === tile; })[0];
    if (!row) { row = { tile: tile }; mounted.push(row); }
    row.camera = camera; row.stream = stream; row.sig = signature(entry);
  }
  function forget(tile) {
    mounted = mounted.filter(function (m) { return m.tile !== tile; });
  }
  function remountIfIdle(tile) {
    var row = mounted.filter(function (m) { return m.tile === tile; })[0];
    if (!row || !tile.isConnected) return;
    if (tile.cvTalk && tile.cvTalk.isHeld && tile.cvTalk.isHeld()) return;
    remount(tile, row.camera, row.stream);
  }

  function applyInventory() {
    mounted.slice().forEach(function (m) {
      var entry = state.byId[m.camera.camera_id];
      if (!entry) return;
      if (signature(entry) !== m.sig) remountIfIdle(m.tile);
      else if (m.tile.cvTalk) m.tile.cvTalk.showFloor(entry.floor);
    });
  }

  function holdSpaceToTalk(selectedTile) {
    var held = null;
    function ours(e) {
      var t = e.target;
      return (e.code === "Space" || e.key === " ") && !e.ctrlKey && !e.altKey &&
        !e.metaKey && !(t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) &&
        !document.querySelector(".cv-dialog-scrim");
    }
    function letGo() {
      if (held) { held.release(); held = null; }
    }
    document.addEventListener("keydown", function (e) {
      if (!ours(e)) return;
      e.preventDefault();
      if (e.repeat || held) return;
      var tile = selectedTile();
      if (!tile) {
        toast("Click a camera first, then hold Space to talk to it.", "", 3200);
        return;
      }
      if (!tile.cvTalk) {
        toast("Talk-back is not ready on this camera — see its Talk button.", "", 3200);
        return;
      }
      held = tile.cvTalk;
      held.press();
    });
    document.addEventListener("keyup", function (e) {
      if (!ours(e)) return;
      e.preventDefault();
      letGo();
    });
    global.addEventListener("blur", letGo);
    document.addEventListener("visibilitychange", function () {
      if (document.hidden) letGo();
    });
  }

  function remount(tile, camera, stream) {
    if (tile.cvTalk) { tile.cvTalk.destroy(); tile.cvTalk = null; }
    if (tile.cvListen) { tile.cvListen.detach(); tile.cvListen = null; }
    tile.querySelectorAll(".talk-btn, .listen-btn").forEach(function (b) {
      b.remove();
    });
    return mount(tile, camera, stream);
  }

  global.cvTalkPanel = { refresh: refresh, ensure: ensure, mount: mount,
                         unmount: unmount, remount: remount,
                         holdSpaceToTalk: holdSpaceToTalk,
                         noteAudio: noteAudio, state: state };
})(window);
