/* =====================================================================
   Shared camera-management panel — ONE implementation used by BOTH the
   setup wizard (Step 2) and the dedicated cameras.html page.
   mountCameras(root, { cloudSaveOnAdd }) renders: the camera scan (the device
   connects every camera on its hotspot with its own camera login — nothing is
   typed, no login or stream address reaches this page), a preview of the
   picked camera with its room and Save, a registered-cameras table
   (start/stop/restart/delete — delete also clears the cloud), and a live
   verification wall (click a tile → fullscreen + PTZ). Returns
   { refresh, syncCameras, destroy }. Depends on ceravis.js (api, toast,
   cvNotify, el, healthPill) and live-view.js (liveView).
   ===================================================================== */
function mountCameras(root, opts = {}) {
  const CAM_ICON = `<svg viewBox="0 0 24 24" fill="none" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m22 8-6 4 6 4V8Z"/><rect x="2" y="6" width="14" height="12" rx="2"/></svg>`;
  const ROOMS = ["KITCHEN", "BEDROOM", "LIVING ROOM", "LOUNGE", "LIVE FEED"];

  root.innerHTML = `
  <div class="cam-panel">
    <div class="split">
      <div class="card">
        <h2>Find cameras <span class="faint">(camera hotspot)</span></h2>
        <div class="hint mb">Cameras on this device's hotspot connect by themselves: a green
          dot is connected. Pick one that is not added yet, then its room.</div>
        <div class="row">
          <button class="btn btn-ghost" id="d-scan">Scan network</button>
          <span class="probe-result" id="d-scan-out"></span>
        </div>
        <div id="d-list" class="mt"></div>
        <hr class="sep" />
        <h2>Add a camera</h2>
        <label class="f">Room</label>
        <select id="c-room"><option value="">— select room —</option></select>
        <div class="row mt">
          <button class="btn btn-primary" id="c-save" disabled>Save</button>
          <span class="probe-result" id="d-pick-out"></span>
        </div>
        <hr class="sep" />
        <h2>Registered cameras
          <i class="info-i" title="Click a camera in the live wall to open it fullscreen and set its viewing angle.">i</i>
        </h2>
        <table class="tbl"><tbody id="c-table"></tbody></table>
        <div id="t-card" hidden>
          <hr class="sep" />
          <h2>Talk-back <span class="faint">(speak through the camera)</span></h2>
          <div class="hint mb">Uses this device's own TP-Link login — nothing to enter.
            The device checks each camera by itself.</div>
          <div id="t-status" class="talk-verdicts"></div>
          <div class="row mt">
            <button class="btn btn-ghost" id="t-check">Check cameras</button>
          </div>
        </div>
      </div>

      <div class="card">
        <h2>Live verification wall</h2>
        <div class="hint mb">The picked camera's preview, then your saved cameras live. Click
          a saved one to open it fullscreen and set its angle.</div>
        <div class="cam-tile d-preview mb" id="d-preview" hidden>
          <div class="nosignal" id="d-preview-wait">CONNECTING…</div>
          <img id="d-preview-img" alt="" hidden />
          <div class="overlay"><span class="name" id="d-preview-name"></span>
            <span class="room">· preview, not saved yet</span></div>
        </div>
        <div class="cam-grid" id="c-grid"></div>
      </div>
    </div>
  </div>`;

  const gid = (id) => document.getElementById(id);
  const streams = {};
  const DISC = { cams: [], sel: null };
  let refreshTimer = null, _edgeId = null, destroyed = false;

  async function edgeId() {
    if (_edgeId !== null) return _edgeId;
    try { const a = await api("/api/v1/account"); _edgeId = (a && a.edge_id) || ""; }
    catch { _edgeId = ""; }
    return _edgeId;
  }

  /* ---- friendly, short messages (never raw server text) ---- */
  function friendlyCloudError(reason) {
    const d = (reason || "").toString().toLowerCase();
    if (d.includes("no camera") || d.includes("registered yet"))
      return "No cameras to save yet.";
    if (d.includes("already") || d.includes("duplicate") || d.includes("exists"))
      return "Not saved — this room already has a camera on your account.";
    if (d.includes("verify") || d.includes("account"))
      return "Not saved — verify your account first.";
    return "Not saved — please try again.";
  }

  /* ---- registered cameras (table + controls) + room list + live wall ---- */
  /* Talk-back lives inside camera setup, not beside it: each camera's state is
     the device's own silent check, with the device's own TP-Link login. Hidden
     entirely when talk-back is switched off or the talk panel is not on this
     page. */
  async function talkStatus(res) {
    const card = gid("t-card");
    if (!card || !window.cvTalkPanel) return;
    try {
      if (!res) res = await api("/api/v1/talkback/cameras?edge_id=" +
                                encodeURIComponent(await edgeId()));
    } catch { card.hidden = true; return; }
    if (destroyed) return;
    card.hidden = !res.enabled;
    if (!res.enabled) return;
    const box = gid("t-status");
    box.innerHTML = "";
    // One row per camera, with a Test of its talk line.
    (res.cameras || []).forEach(c => {
      const r = c.readiness || { state: c.configured ? "unknown" : "needs_password" };
      const name = prettyLabel(c.camera_name || c.camera_id);
      const row = document.createElement("div");
      row.className = "talk-verdict talk-cam";
      row.dataset.state = r.state || "unknown";
      const text = document.createElement("div");
      const b = document.createElement("b");
      b.textContent = name;
      const t = document.createElement("span");
      t.textContent = r.state === "ready"
        ? " ready" + (r.elapsed_ms != null ? ` (${r.elapsed_ms} ms)` : "")
        : " — " + (r.message || r.state);
      text.append(b, t);
      // This page is the INSTALLER's: under a camera that is not working, show
      // the device's own sentence — the refusal checklist (talkback.advice), or
      // when a paused camera resumes and how to resume it now.
      if (r.state !== "ready" && r.state !== "connecting" && r.detail) {
        const why = document.createElement("div");
        why.className = "faint talk-src";
        why.textContent = r.detail;
        text.appendChild(why);
      }

      const acts = document.createElement("div");
      acts.className = "talk-acts";
      const btn = (label, fn) => {
        const x = document.createElement("button");
        x.className = "btn btn-ghost btn-sm"; x.type = "button"; x.textContent = label;
        x.onclick = async () => { x.disabled = true; try { await fn(x); } finally { x.disabled = false; } };
        acts.appendChild(x);
      };
      btn("Test", async (x) => {
        x.textContent = "Testing…";
        try {
          const ok = await api(`/api/v1/talkback/${encodeURIComponent(c.camera_id)}/test`,
            { method: "POST", body: JSON.stringify({ edgeId: await edgeId() }) });
          cvNotify(`${name}: the talk line is open (opened in ${ok.connect_ms} ms). No sound was played.`, true);
        } catch (e) {
          cvNotify(`${name}: ${((e && e.detail) || {}).message || "the test failed."}`, false, 6000);
        }
        x.textContent = "Test";
        talkStatus();
      });
      row.append(text, acts);
      box.appendChild(row);
    });
  }
  gid("t-check").onclick = async () => {
    const b = gid("t-check");
    b.disabled = true; b.textContent = "Checking…";
    try {
      const res = await api("/api/v1/talkback/check", { method: "POST",
        body: JSON.stringify({ edgeId: await edgeId() }) });
      await talkStatus();
      cvNotify(res.all_ready ? "Talk-back is ready on every camera."
        : `Talk-back ready on ${res.ready} of ${res.total} cameras.`, !!res.all_ready);
    } catch (e) {
      cvNotify(((e && e.detail) || {}).message || "The check did not complete.", false);
    } finally { b.disabled = false; b.textContent = "Check cameras"; }
  };

  // The device re-checks cameras on a minutes scale; 30 s is plenty here.
  let talkRead = 0;
  async function refresh() {
    if (Date.now() - talkRead > 30000) { talkRead = Date.now(); talkStatus(); }
    let cams, status;
    try {
      [cams, status] = await Promise.all([
        api("/api/v1/cameras"), api("/api/v1/cameras/status").catch(() => ({})),
      ]);
    } catch { return; }
    if (destroyed) return;
    rebuildRooms(cams);
    const tbody = gid("c-table");
    if (!tbody) return;
    tbody.innerHTML = cams.length === 0
      ? `<tr><td colspan="3"><div class="empty">
           <div class="empty-ic">${CAM_ICON}</div>
           <div class="empty-title">No cameras added yet</div>
           <div class="empty-sub">Scan the network above and connect your first camera.</div>
         </div></td></tr>`
      : cams.map(c => {
          const s = status[c.camera_id] || {};
          return `<tr>
            <td><b>${prettyLabel(c.room_name)}</b><br><span class="faint">${c.device_label ? prettyLabel(c.device_label) + " · " : ""}${prettyLabel(c.camera_id)}</span></td>
            <td>${healthPill(s.health_state)} <span class="faint">${(s.current_fps || 0).toFixed(1)} fps</span></td>
            <td class="cam-actions">
              <button class="btn btn-ghost btn-sm" data-act="start" data-id="${c.camera_id}">Start</button>
              <button class="btn btn-ghost btn-sm" data-act="stop" data-id="${c.camera_id}">Stop</button>
              <button class="btn btn-ghost btn-sm" data-act="restart" data-id="${c.camera_id}">Restart</button>
              <button class="btn btn-danger btn-sm" data-del="${c.camera_id}">Delete</button>
            </td></tr>`;
        }).join("");
    wireTable();
    syncWall(cams);
  }

  /* One camera per room: the dropdown only offers rooms not already taken
     (keeps the in-progress selection so a background refresh never drops it). */
  function rebuildRooms(cams) {
    const sel = gid("c-room");
    if (!sel) return;
    if (sel === document.activeElement) return;   // don't rebuild under the user
    const cur = sel.value;
    const taken = new Set(cams.map(c => (c.room_name || "").toUpperCase()));
    const avail = ROOMS.filter(r => !taken.has(r.toUpperCase()) || r.toUpperCase() === cur.toUpperCase());
    const sig = cur + "|" + avail.join(",");
    if (sel.dataset.sig === sig) return;      // nothing changed — don't churn
    sel.dataset.sig = sig;
    sel.innerHTML = `<option value="">— select room —</option>` +
      avail.map(r => `<option${r.toUpperCase() === cur.toUpperCase() ? " selected" : ""}>${r}</option>`).join("");
  }

  function wireTable() {
    root.querySelectorAll("[data-act]").forEach(b => b.onclick = async () => {
      try {
        await api("/api/v1/cameras/control", { method: "POST", body: JSON.stringify(
          { edgeId: await edgeId(), cameraLabel: b.dataset.id, action: b.dataset.act }) });
        toast(`Camera ${b.dataset.act}`); refresh();
      } catch (e) { toast(e.detail || "Control failed", "err"); }
    });
    root.querySelectorAll("[data-del]").forEach(b => b.onclick = async () => {
      const ok = await cvConfirm(
        `Remove ${prettyLabel(b.dataset.del)}? This also deletes it from your CERAVIS account.`,
        { title: "Delete camera?", confirmText: "Delete", danger: true });
      if (!ok) return;
      await api("/api/v1/cameras/control", { method: "POST", body: JSON.stringify(
        { edgeId: await edgeId(), cameraLabel: b.dataset.del, action: "stop" }) }).catch(() => {});
      try {
        await api(`/api/v1/cameras/${b.dataset.del}`, { method: "DELETE" });  // edge also clears the cloud
        cvNotify("Camera removed", true);
      } catch (e) { cvNotify("Couldn't remove the camera — try again", false); }
      refresh();
    });
  }
  const ptzSend = (cam, body) => api(`/api/v1/cameras/${cam}/ptz`,
    { method: "POST", body: JSON.stringify(body) }).catch(() => {});

  /* ---- fullscreen live viewer (click a tile) + PTZ joystick box ---- */
  const MON_ICON = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="20" height="14" rx="2"/><path d="M8 21h8M12 17v4"/></svg>`;
  let fsOverlay = null, fsStream = null, fsEscHandler = null;

  function ptzBoxHtml(cam) {
    const btn = (spec, cls, glyph, title) =>
      `<button class="${cls}" data-cam="${cam}" data-ptz="${spec}" title="${title}">${glyph}</button>`;
    return `<div class="ptz-box" id="fs-ptz">
      <div class="ptz-h">PTZ CONTROL</div>
      <div class="ptz-hint">HOLD TO MOVE</div>
      <div class="ptz-dpad">
        ${btn("0,0.6,0", "up", "▲", "tilt up")}
        ${btn("0,-0.6,0", "down", "▼", "tilt down")}
        ${btn("-0.6,0,0", "left", "◀", "pan left")}
        ${btn("0.6,0,0", "right", "▶", "pan right")}
        ${btn("stop", "mid", "■", "stop")}
      </div>
      <div class="ptz-zoom">
        ${btn("0,0,-0.5", "", "－", "zoom out")}<span>ZOOM</span>${btn("0,0,0.5", "", "＋", "zoom in")}
      </div>
    </div>`;
  }
  function wirePtz(box) {
    box.querySelectorAll("[data-ptz]").forEach(b => {
      const cam = b.dataset.cam, spec = b.dataset.ptz;
      if (spec === "stop") { b.onclick = () => ptzSend(cam, { action: "stop" }); return; }
      const [pan, tilt, zoom] = spec.split(",").map(Number);
      b.onpointerdown = () => ptzSend(cam, { pan, tilt, zoom });
      b.onpointerup = b.onpointerleave = () => ptzSend(cam, { action: "stop" });
    });
  }
  function openFullscreen(cam) {
    closeFullscreen();
    const ov = el("div", "cam-fs");
    ov.innerHTML = `
      <div class="cam-fs-top">
        <div class="cam-fs-title">
          <div class="cam-fs-badge">${MON_ICON}</div>
          <div>
            <div class="cam-fs-name">${prettyLabel(cam.room_name)} · FULLSCREEN</div>
            <div class="cam-fs-sub">${prettyLabel(cam.camera_name)} · live preview</div>
          </div>
        </div>
        <div class="cam-fs-actions">
          ${cam.ptz_supported ? `<button class="cam-fs-btn on" id="fs-ptz-toggle" title="Toggle PTZ control">PTZ</button>` : ""}
          <button class="cam-fs-btn" id="fs-close" title="Close (Esc)">✕</button>
        </div>
      </div>
      <div class="cam-fs-stage">
        <div class="cam-fs-live"><span class="dot"></span>Live</div>
        <div class="nosignal" id="fs-nosig">CONNECTING…</div>
        <video id="fs-video"></video>
      </div>
      ${cam.ptz_supported ? ptzBoxHtml(cam.camera_id) : ""}`;
    document.body.appendChild(ov);
    fsOverlay = ov;
    const video = ov.querySelector("#fs-video");
    const nosig = ov.querySelector("#fs-nosig");
    video.style.display = "none";
    fsStream = liveView(video, cam.camera_id, {
      onState: s => {
        nosig.style.display = s === "live" ? "none" : "flex";
        video.style.display = s === "live" ? "block" : "none";
        nosig.textContent = s === "stalled" ? "SIGNAL STALLED"
          : s === "offline" ? "OFFLINE" : "CONNECTING…";
      },
    });
    ov.querySelector("#fs-close").onclick = closeFullscreen;
    const toggle = ov.querySelector("#fs-ptz-toggle");
    const box = ov.querySelector("#fs-ptz");
    if (toggle && box) {
      toggle.onclick = () => {
        box.classList.toggle("hidden");
        toggle.classList.toggle("on", !box.classList.contains("hidden"));
      };
      wirePtz(box);
    }
    fsEscHandler = (e) => { if (e.key === "Escape") closeFullscreen(); };
    document.addEventListener("keydown", fsEscHandler);
  }
  function closeFullscreen() {
    if (fsStream) { try { fsStream.stop(); } catch (_) {} fsStream = null; }
    if (fsEscHandler) { document.removeEventListener("keydown", fsEscHandler); fsEscHandler = null; }
    if (fsOverlay) { fsOverlay.remove(); fsOverlay = null; }
  }

  function syncWall(cams) {
    const grid = gid("c-grid");
    if (!grid) return;
    // matrix: 1 → 1 col, 2-4 → 2 cols (2×1 / 2×2), 5+ → 3 cols (3×2), scrolls beyond.
    const cols = cams.length <= 1 ? 1 : cams.length <= 4 ? 2 : 3;
    grid.style.gridTemplateColumns = `repeat(${cols}, minmax(0, 1fr))`;
    const want = new Set(cams.map(c => c.camera_id));
    Object.keys(streams).forEach(id => {
      if (!want.has(id)) { streams[id].stop(); delete streams[id]; gid(`tile-${id}`)?.remove(); }
    });
    cams.forEach(c => {
      if (streams[c.camera_id]) return;
      const tile = el("div", "cam-tile");
      tile.id = `tile-${c.camera_id}`;
      tile.innerHTML = `
        <div class="nosignal">NO SIGNAL</div>
        <video style="display:none"></video>
        <div class="overlay"><span class="name">${prettyLabel(c.camera_name)}</span>
          <span class="room">· ${prettyLabel(c.room_name)}</span><span class="rec-dot"></span></div>
        <div class="foot"><span id="st-${c.camera_id}">connecting…</span></div>`;
      tile.title = "Open fullscreen · set the camera's angle";
      tile.onclick = () => openFullscreen(c);
      grid.appendChild(tile);
      const video = tile.querySelector("video");
      streams[c.camera_id] = liveView(video, c.camera_id, {
        onState: s => {
          tile.querySelector(".nosignal").style.display = s === "live" ? "none" : "flex";
          video.style.display = s === "live" ? "block" : "none";
          const st = gid(`st-${c.camera_id}`);
          if (st) st.textContent = s.toUpperCase();
        },
      });
    });
  }

  /* ---- the camera scan ----
     The device signs in to every camera on its hotspot with its own camera
     login while it scans; a green dot is a connected camera. Added ones are
     locked; a connected one not added yet is picked (its dot lights up), shown
     in the preview and saved with a room. The page names a camera by its IP
     only — the device keeps the login and the stream addresses. */
  const esc = (x) => String(x == null ? "" : x).replace(/[&<>"']/g,
    ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
  const WHY = {
    "login refused": "not a CERAVIS camera (its login was refused)",
    "unreachable": "not answering — check its power and Wi-Fi",
    "no H.264 stream": "no stream this device can show",
    "not on the camera hotspot": "not on the camera hotspot",
    "this device has no camera login": "this device has no camera login — contact support",
  };

  async function runScan(deep) {
    const out = gid("d-scan-out");
    out.innerHTML = `<span class="muted">${deep ? "Deep scan — sweeping the subnet"
      : "Scanning and connecting cameras"}…</span>`;
    gid("d-list").innerHTML = "";
    pick(null);
    try {
      const r = await api(`/api/v1/discovery/scan${deep ? "?deep=1" : ""}`);
      if (destroyed) return;
      DISC.cams = r.cameras || [];
      const where = (r.subnets || []).join(", ") || "this network";
      const ready = DISC.cams.filter(c => c.ready).length;
      if (DISC.cams.length) {
        out.innerHTML = `<span class="ok">✓ ${DISC.cams.length} camera(s) found</span>`
          + `<span class="faint"> · ${ready} ready to add</span>`;
      } else {
        out.innerHTML = `<span class="warn">No cameras answered on ${esc(where)}.</span>`
          + (deep ? "" : ` <button class="btn btn-ghost" style="padding:2px 8px;font-size:12px"
               id="d-deep">Deep scan</button>`);
        const deepBtn = gid("d-deep");
        if (deepBtn) deepBtn.onclick = () => runScan(true);
      }
      gid("d-list").innerHTML = DISC.cams.map((c, i) => {
        const state = c.added ? "is-connected" : c.ready ? "is-ready" : "is-off";
        const control = c.added ? `<span class="d-cam-dot" title="Added"></span>`
          : c.ready ? `<input type="radio" name="d-cam" value="${i}" title="Connected — pick it">`
          : `<span class="d-cam-dot off"></span>`;
        const note = c.added ? "added" : c.ready
          ? ["connected", c.model, c.ptz ? "PTZ" : ""].filter(Boolean).join(" · ")
          : (WHY[c.reason] || c.reason || "not connected");
        return `<label class="d-cam-row ${state}">${control}
          <b>${esc(c.name)}</b>
          <span class="faint">${esc(c.ip)} · ${esc(note)}</span></label>`;
      }).join("");
      root.querySelectorAll('input[name="d-cam"]').forEach(elm => {
        elm.onchange = () => pick(DISC.cams[parseInt(elm.value, 10)]);
      });
    } catch (e) { out.innerHTML = `<span class="bad">✗ Scan failed — try again.</span>`; }
  }

  /* The picked camera: its preview runs (a fresh still every PREVIEW_MS) until
     another is picked, it is saved, or the page goes. */
  const PREVIEW_MS = 2500;
  let previewTimer = null, previewUrl = null;
  function pick(cam) {
    DISC.sel = cam;
    if (previewTimer) { clearTimeout(previewTimer); previewTimer = null; }
    const box = gid("d-preview"), img = gid("d-preview-img");
    if (!box) return;
    if (previewUrl) { URL.revokeObjectURL(previewUrl); previewUrl = null; }
    img.hidden = true; img.removeAttribute("src");
    box.hidden = !cam;
    gid("c-save").disabled = !cam;
    gid("d-pick-out").innerHTML = cam
      ? `<span class="faint">${esc(cam.name)} · ${esc(cam.ip)} — pick its room, then Save.</span>` : "";
    if (!cam) return;
    gid("d-preview-name").textContent = cam.name;
    gid("d-preview-wait").textContent = "CONNECTING…";
    gid("d-preview-wait").style.display = "flex";
    loadPreview(cam);
  }
  async function loadPreview(cam) {
    if (destroyed || DISC.sel !== cam) return;
    if (!document.hidden) {
      try {
        const res = await fetch(`/api/v1/discovery/${encodeURIComponent(cam.ip)}/preview.jpg`,
                                { cache: "no-store", credentials: "same-origin" });
        if (res.status === 404) {             // the scan's result went stale
          gid("d-preview-wait").textContent = "SCAN AGAIN";
          return;
        }
        if (res.ok && DISC.sel === cam) {
          const url = URL.createObjectURL(await res.blob());
          const img = gid("d-preview-img");
          img.onload = () => { if (previewUrl && previewUrl !== url) URL.revokeObjectURL(previewUrl);
                               previewUrl = url; };
          img.src = url; img.hidden = false;
          gid("d-preview-wait").style.display = "none";
        }
      } catch (_) { /* the next try comes */ }
    }
    if (!destroyed && DISC.sel === cam) previewTimer = setTimeout(() => loadPreview(cam), PREVIEW_MS);
  }

  /* ---- cloud save (saveCamera batch) ---- */
  async function syncCamerasRaw(cameraId) {
    // cameras.html passes the new camera's id so ONLY it is pushed (the server
    // rejects re-sent cameras as duplicates); setup Continue omits it to push all.
    const q = cameraId ? `?camera_id=${encodeURIComponent(cameraId)}` : "";
    try { return await api("/api/v1/account/sync-cameras" + q, { method: "POST" }); }
    catch (e) { return { synced: false, reason: "__unreachable__" }; }
  }
  async function syncCameras() {
    const r = await syncCamerasRaw();
    if (r && r.synced) cvNotify(`Saved · ${r.count} camera(s) synced to your account`, true);
    else cvNotify(r && r.reason === "__unreachable__"
      ? "Not saved — couldn't reach the server" : friendlyCloudError(r && r.reason), false);
    return r;
  }

  /* ---- wire the static controls ---- */
  gid("d-scan").onclick = () => runScan(false);

  gid("c-save").onclick = async () => {                  // "Save"
    const cam = DISC.sel;
    const room = gid("c-room").value.trim();
    if (!cam) return cvNotify("Pick a connected camera first.", false);
    if (!room) return cvNotify("Pick a room for this camera.", false);
    const btn = gid("c-save");
    btn.disabled = true;
    try {
      const res = await api(`/api/v1/discovery/${encodeURIComponent(cam.ip)}/add`,
        { method: "POST", body: JSON.stringify({ room_name: room }) });
      const cid = (res && res.camera_id) || "";
      if (cid) await api("/api/v1/cameras/control", { method: "POST", body: JSON.stringify(
        { edgeId: await edgeId(), cameraLabel: cid, action: "start" }) }).catch(() => {});
      gid("c-room").value = "";
      await refresh();
      runScan(false);                                    // the saved one turns "added"
      if (opts.cloudSaveOnAdd) {
        const r = await syncCamerasRaw(cid);            // push ONLY the new camera
        if (r && r.synced)
          cvNotify("Saved — open the tile to set the camera's angle.", true);
        else
          // The camera IS added + streaming locally; only the account save failed.
          cvNotify("Started on the device, but not saved to your account — "
            + (r && r.reason === "__unreachable__" ? "couldn't reach the server."
               : friendlyCloudError(r && r.reason).replace(/^Not saved — /, "")), false);
      } else {
        cvNotify("Saved — open the tile to set the camera's angle.", true);
      }
    } catch (e) {
      const d = ((e && (e.detail || e.message)) || "").toString().toLowerCase();
      cvNotify(d.includes("already") || d.includes("exists") ? "This room already has a camera."
        : d.includes("scan again") ? "Scan again: that camera is no longer connected."
        : "Couldn't save the camera — try again.", false);
      btn.disabled = !DISC.sel;
    }
  };

  function destroy() {
    destroyed = true;
    if (refreshTimer) clearInterval(refreshTimer);
    pick(null);
    Object.values(streams).forEach(s => { try { s.stop(); } catch (_) {} });
    closeFullscreen();
    root.innerHTML = "";
  }

  // Auto-scan the network on open so the operator doesn't have to click every
  // time (the "Scan network" button stays for a manual re-scan). Runs after the
  // first refresh so already-connected cameras show their green dot immediately.
  refresh().then(() => { if (!destroyed) runScan(false); });
  refreshTimer = setInterval(refresh, 5000);
  return { refresh, syncCameras, destroy };
}
window.mountCameras = mountCameras;
