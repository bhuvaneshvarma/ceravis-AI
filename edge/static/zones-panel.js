/* =====================================================================
   Shared zone-labeler panel — ONE implementation used by BOTH the setup
   wizard (Step 3) and the dedicated zones.html page.
   mountZones(root, { showSaveAll }) renders the camera picker, an animated
   polygon-drawing canvas (the shape forms live as points are dropped; it
   closes itself at 3+ points — no "close polygon" button), a per-camera zone
   list, a "Save to <camera>" action (commit + persist this camera's zones),
   and — on the standalone page only — a "Save all zones" action that writes
   the whole zones.json and uploads to the account. Returns
   { refresh, finalize, destroy }. Depends on ceravis.js (api, toast, cvNotify,
   cvConfirm, prettyLabel), loaded first.

   Every zone is WATCHED unless the installer switches on "Ignore this zone"
   (a TV, a mirror, a picture — a person seen inside it is not detected; one
   standing in front of it still is): when naming a zone, and on every saved
   zone (zone.ignored). A name never ignores anything by itself; a name like
   "TV wall" only suggests it. What a zone then is
   (ignored / floor / rest place / area) is decided on the device by ONE reader
   (common/zone_roles.py); this panel only shows it — beside every zone, as a
   zone is named and marked, and in a legend — from GET /api/v1/zones/roles,
   so the page and the analytics never disagree.
   ===================================================================== */
function mountZones(root, opts = {}) {
  root.innerHTML = `
  <div class="zone-panel">
    <div class="split">
      <div class="card">
        <h2>Zone the rooms</h2>
        <div class="hint mb">Pick a camera and name the area, then click on the frame to drop
          points — the zone shape forms and closes itself as you go. Switch on Ignore only
          for a TV, a mirror or a picture.</div>
        <label class="f">Camera</label>
        <select id="z-cam"></select>
        <label class="f">Zone name</label>
        <input type="text" id="z-name" placeholder="bed / fridge / door" />
        <label class="zone-ignore" id="z-ignore-row" for="z-ignore">
          <span>
            <b>Ignore this zone</b>
            <small id="z-ignore-note"></small>
          </span>
          <span class="cv-switch"><input type="checkbox" role="switch" id="z-ignore"
            aria-describedby="z-ignore-note" /><span class="cv-switch-track" aria-hidden="true"></span></span>
        </label>
        <div class="zone-role" id="z-role" aria-live="polite"></div>
        <div class="row mt">
          <button class="btn btn-ghost btn-sm" id="z-refresh">Refresh frame</button>
          <button class="btn btn-ghost btn-sm" id="z-undo">Undo point</button>
          <button class="btn btn-ghost btn-sm" id="z-clear">Discard</button>
        </div>
        <div class="row mt"><button class="btn btn-primary btn-sm" id="z-savecam">Save zone</button></div>
        <hr class="sep" />
        <h2>Zones on this camera</h2>
        <div id="z-list"></div>
        ${opts.showSaveAll
          ? `<div class="row mt"><button class="btn btn-teal btn-sm" id="z-saveall">Save all zones</button></div>`
          : ""}
        <details class="zone-legend">
          <summary>What Ignore and a zone's name do</summary>
          <div id="z-legend" class="faint">Loading…</div>
        </details>
      </div>
      <div class="card">
        <h2>Camera view</h2>
        <div class="zone-stage"><canvas id="z-canvas" width="960" height="540"></canvas></div>
        <div class="hint mt" id="z-status">Select a camera to begin.</div>
      </div>
    </div>
  </div>`;

  const gid = (id) => document.getElementById(id);
  const Z = { cam: null, camName: "", img: null, zones: [], drawing: [], sel: -1, drag: null,
              dirty: false };
  const zCanvas = gid("z-canvas");
  const zCtx = zCanvas.getContext("2d");
  // Red is kept for IGNORED zones only (IGNORED_STROKE), so it always means one thing.
  const COLORS = ["#2dd4bf", "#60a5fa", "#fbbf24", "#e879f9", "#c084fc", "#34d399", "#fb923c"];
  const escAttr = (s) => String(s == null ? "" : s).replace(/"/g, "&quot;");
  const escHtml = (s) => String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  let CAMS = [];

  /* ---- what each zone is (the device's one reader, cached by name + choice) ---- */
  const ROLE = {};                                  // key(name, ignored) -> describe()
  const PILL = { ignored: "pill-bad", floor: "pill-info", rest: "pill-warn", area: "pill-ok" };
  const IGNORED_STROKE = "#f87171";
  const flag = (v) => (v === true ? "true" : v === false ? "false" : "");
  const key = (name, ignored) => `${flag(ignored)}|${name}`;
  async function roles(items) {                     // items: [{ name, ignored }]
    const seen = new Set();
    const want = items.filter(i => i.name && !(key(i.name, i.ignored) in ROLE)
                                   && !seen.has(key(i.name, i.ignored))
                                   && seen.add(key(i.name, i.ignored)));
    if (!want.length) return;
    const q = want.map(i => "name=" + encodeURIComponent(i.name)
                            + "&ignored=" + flag(i.ignored)).join("&");
    const r = await api(`/api/v1/zones/roles?${q}`).catch(() => null);
    ((r && r.zones) || []).forEach(d => { ROLE[key(d.name, d.ignored)] = d; });
  }
  const roleOf = (name, ignored) => ROLE[key(name, ignored)] || null;
  const isIgnored = (z) => z.ignored === true
    || (z.ignored == null && (roleOf(z.zone_name, null) || {}).role === "ignored");
  function rolePill(d) {
    if (!d) return "";
    return `<span class="pill ${PILL[d.role] || "pill-mute"}" title="${escAttr(d.note)}">${escHtml(d.label)}</span>`;
  }

  /* ---- the choice for the zone being drawn ---- */
  const IGNORE_NOTE = {
    false: "Off — people in it are watched: falls, no-motion and moves are detected.",
    true: "On — a person seen inside it (a reflection, someone on a screen) is not " +
          "detected. Someone standing in front of it still is.",
  };
  const chosenIgnore = () => gid("z-ignore").checked;
  function showMode() {
    const on = chosenIgnore();
    gid("z-ignore-note").textContent = IGNORE_NOTE[on];
    gid("z-ignore-row").classList.toggle("on", on);
  }
  function setMode(ignore) {
    gid("z-ignore").checked = ignore;
    showMode();
    previewRole();
  }
  let roleTimer = null;
  function previewRole() {
    const box = gid("z-role"), name = gid("z-name").value.trim(), ignore = chosenIgnore();
    clearTimeout(roleTimer);
    if (!name) {
      box.innerHTML = ignore
        ? `<span class="bad">A person seen inside an ignored zone is not detected — no falls, no alerts for them.</span>`
        : "";
      return;
    }
    roleTimer = setTimeout(async () => {
      await roles([{ name, ignored: ignore }]);
      const d = roleOf(name, ignore);
      if (!d || gid("z-name").value.trim() !== name || chosenIgnore() !== ignore) return;
      const hint = !ignore && d.suggest_ignore
        ? `<div class="zone-hint">“${escHtml(name)}” sounds like a screen, a mirror or a picture.
             If nobody ever stands, sits or lies here, switch on <b>Ignore this zone</b>.</div>`
        : "";
      // Ignored: the switch's own note already says what it costs.
      const note = d.role === "ignored" ? "" : `<span class="faint">${escHtml(d.note)}</span>`;
      box.innerHTML = `${rolePill(d)}<div>${note}${hint}</div>`;
    }, 250);
  }
  async function confirmIgnore(name) {
    return cvConfirm(
      `A person seen inside "${name}" (a reflection, someone on a screen) will not be ` +
      `detected. Someone standing in front of it still is — but never ignore a place ` +
      `where people walk, sit or lie: a fall there would be missed.`,
      { title: "Ignore this area?", danger: true, confirmText: "Ignore it",
        cancelText: "Keep watching" });
  }

  async function showLegend() {
    const r = await api("/api/v1/zones/roles").catch(() => null);
    const box = gid("z-legend");
    if (!box) return;
    if (!r || !r.roles) { box.textContent = "Not available right now."; return; }
    const words = (x) => x.words.map(escHtml).join(", ");
    box.innerHTML = r.roles.map(x => `
      <div class="zone-legend-row">
        ${rolePill(x)}
        <div><div>${escHtml(x.note)}</div>
          <div class="faint">${x.chosen
            ? `Chosen with the <b>Ignore this zone</b> switch. Suggested for names with: ${words(x)}.`
            : x.words.length ? "Named with: " + words(x) : "Any other name."}</div></div>
      </div>`).join("") +
      `<div class="faint mt">A watched zone is never ignored, whatever its name. Whole words
        count ("bedside" is not "bed"). A name with
        ${(r.height_words || []).map(escHtml).join(", ")} is also a height reference
        for the fall test.</div>`;
  }

  async function refresh() {
    CAMS = await api("/api/v1/cameras").catch(() => []);
    const sel = gid("z-cam");
    if (!sel) return;
    sel.innerHTML = `<option value="">— select camera —</option>` +
      CAMS.map(c => `<option value="${c.camera_id}">${prettyLabel(c.camera_name)} (${prettyLabel(c.room_name)})</option>`).join("");
    sel.onchange = async () => {
      if ((Z.dirty || Z.drawing.length) && !(await cvConfirm(
          `The changes to the zones on ${Z.camName || "this camera"} are not saved yet.`,
          { title: "Leave without saving?", danger: true, confirmText: "Discard changes",
            cancelText: "Stay" }))) { sel.value = Z.cam || ""; return; }
      loadZoneCam(sel.value);
    };
  }

  function markDirty() { Z.dirty = true; updateSaveLabel(); }
  function updateSaveLabel() {
    const b = gid("z-savecam");
    if (!b) return;
    const where = Z.camName ? ` to ${Z.camName}` : "";
    b.textContent = Z.dirty ? `Save changes${where}` : (where ? `Save${where}` : "Save zone");
  }

  async function loadZoneCam(camId) {
    Z.cam = camId; Z.drawing = []; Z.sel = -1; Z.dirty = false; stopDrawAnim();
    const cam = CAMS.find(c => c.camera_id === camId);
    Z.camName = cam ? prettyLabel(cam.room_name) : "";
    updateSaveLabel();
    if (!camId) { Z.img = null; Z.zones = []; zList(); zDraw(); gid("z-status").textContent = "Select a camera to begin."; return; }
    gid("z-status").textContent = "Loading frame…";
    try {
      const blob = await fetch(`/api/v1/cameras/${camId}/snapshot?quality=75&t=${Date.now()}`)
        .then(r => { if (!r.ok) throw 0; return r.blob(); });
      const img = new Image();
      img.onload = () => {
        Z.img = img; zCanvas.width = img.naturalWidth; zCanvas.height = img.naturalHeight;
        zDraw();
        gid("z-status").textContent = "Name the area, then click to drop points — 3+ closes the zone.";
      };
      img.src = URL.createObjectURL(blob);
    } catch {
      Z.img = null; zDraw();
      gid("z-status").innerHTML = `<span class="warn">No frame available — is the camera running?</span>`;
    }
    Z.zones = (await api(`/api/v1/zones?camera_id=${encodeURIComponent(camId)}`)) || [];
    zList(); zDraw();
  }

  /* ---- rendering (committed zones are static; the active drawing animates) ---- */
  function zDraw(now) {
    zCtx.fillStyle = "#000"; zCtx.fillRect(0, 0, zCanvas.width, zCanvas.height);
    if (Z.img) zCtx.drawImage(Z.img, 0, 0, zCanvas.width, zCanvas.height);
    Z.zones.forEach((z, i) => {
      const ignored = isIgnored(z);
      zPoly(z.polygon, ignored ? IGNORED_STROKE : COLORS[i % COLORS.length],
            ignored ? `${z.zone_name} · ignored` : z.zone_name, i === Z.sel, ignored);
    });
    drawActive(now);
  }
  function zPoly(pts, color, label, selected, dashed) {
    if (!pts.length) return;
    zCtx.lineWidth = selected ? 4 : 2.5; zCtx.strokeStyle = color; zCtx.fillStyle = color + "2e";
    zCtx.beginPath(); zCtx.moveTo(pts[0][0], pts[0][1]);
    pts.slice(1).forEach(p => zCtx.lineTo(p[0], p[1]));
    zCtx.closePath(); zCtx.fill();
    zCtx.save(); if (dashed) zCtx.setLineDash([9, 6]); zCtx.stroke(); zCtx.restore();
    pts.forEach(p => { zCtx.beginPath(); zCtx.arc(p[0], p[1], selected ? 7 : 5, 0, 7);
      zCtx.fillStyle = color; zCtx.fill(); });
    if (label) {
      zCtx.font = "600 15px sans-serif";
      const w = zCtx.measureText(label).width;
      zCtx.fillStyle = "rgba(0,0,0,.75)";
      zCtx.fillRect(pts[0][0] + 8, pts[0][1] - 26, w + 14, 22);
      zCtx.fillStyle = color; zCtx.fillText(label, pts[0][0] + 15, pts[0][1] - 10);
    }
  }
  /* The zone being drawn: connecting lines the moment there's a 2nd point, a
     filled closed shape once there are 3, marching-ants outline + a ripple on
     the freshest dot — a premium "forming live" feel. Red while "Ignore" is
     chosen, so the shape already says what it will be. */
  function drawActive(now) {
    const pts = Z.drawing;
    if (!pts.length) return;
    const ignore = chosenIgnore();
    const stroke = ignore ? IGNORED_STROKE : "#2dd4bf";
    const fill = ignore ? "rgba(248,113,113,.18)" : "rgba(45,212,191,.18)";
    const ripple = ignore ? "248,113,113" : "45,212,191";
    if (pts.length >= 2) {
      zCtx.beginPath(); zCtx.moveTo(pts[0][0], pts[0][1]);
      pts.slice(1).forEach(p => zCtx.lineTo(p[0], p[1]));
      if (pts.length >= 3) { zCtx.closePath(); zCtx.fillStyle = fill; zCtx.fill(); }
      zCtx.save();
      zCtx.setLineDash([7, 6]); zCtx.lineDashOffset = now ? -(now / 55) % 13 : 0;
      zCtx.lineWidth = 2.5; zCtx.strokeStyle = stroke; zCtx.stroke();
      zCtx.restore();
    }
    pts.forEach((p, i) => {
      const fresh = i === pts.length - 1;
      zCtx.beginPath(); zCtx.arc(p[0], p[1], fresh ? 6 : 5, 0, 7);
      zCtx.fillStyle = "#fff"; zCtx.fill();
      zCtx.lineWidth = 2; zCtx.strokeStyle = stroke; zCtx.stroke();
    });
    if (now && lastDotT) {                       // expanding ripple on the newest dot
      const t = (now - lastDotT) / 450;
      if (t >= 0 && t <= 1) {
        const last = pts[pts.length - 1];
        zCtx.beginPath(); zCtx.arc(last[0], last[1], 6 + t * 22, 0, 7);
        zCtx.strokeStyle = `rgba(${ripple},${(1 - t) * 0.6})`; zCtx.lineWidth = 2; zCtx.stroke();
      }
    }
  }
  let drawAnimRAF = null, lastDotT = 0;
  function startDrawAnim() {
    if (drawAnimRAF) return;
    const loop = () => { zDraw(performance.now()); drawAnimRAF = requestAnimationFrame(loop); };
    drawAnimRAF = requestAnimationFrame(loop);
  }
  function stopDrawAnim() {
    if (drawAnimRAF) { cancelAnimationFrame(drawAnimRAF); drawAnimRAF = null; }
    zDraw();
  }

  function zPos(e) {
    const r = zCanvas.getBoundingClientRect();
    return [Math.round((e.clientX - r.left) * zCanvas.width / r.width),
            Math.round((e.clientY - r.top) * zCanvas.height / r.height)];
  }
  zCanvas.addEventListener("mousedown", e => {
    const [x, y] = zPos(e);
    for (let zi = 0; zi < Z.zones.length; zi++)
      for (let pi = 0; pi < Z.zones[zi].polygon.length; pi++) {
        const [px, py] = Z.zones[zi].polygon[pi];
        if ((px - x) ** 2 + (py - y) ** 2 < 144) { Z.drag = [zi, pi]; Z.sel = zi; zList(); return; }
      }
  });
  zCanvas.addEventListener("mousemove", e => {
    if (!Z.drag) return;
    const [x, y] = zPos(e);
    Z.zones[Z.drag[0]].polygon[Z.drag[1]] = [x, y];
    if (!Z.dirty) markDirty();
    zDraw();
  });
  const onUp = () => { Z.drag = null; };
  window.addEventListener("mouseup", onUp);
  zCanvas.addEventListener("click", e => {
    if (Z.drag) return;
    const [x, y] = zPos(e);
    for (let zi = 0; zi < Z.zones.length; zi++)         // click an existing zone → select it
      for (const [px, py] of Z.zones[zi].polygon)
        if ((px - x) ** 2 + (py - y) ** 2 < 144) { Z.sel = zi; zList(); zDraw(); return; }
    // Can't drop points without an active frame (camera) and a zone name.
    if (!Z.cam) return toast("Select a camera first.", "err");
    if (!gid("z-name").value.trim()) return toast("Name the zone first.", "err");
    Z.drawing.push([x, y]); lastDotT = performance.now(); startDrawAnim();
  });

  gid("z-name").addEventListener("input", previewRole);
  gid("z-ignore").addEventListener("change", () => { showMode(); previewRole(); zDraw(); });
  showMode();
  gid("z-undo").onclick = () => { Z.drawing.pop(); if (!Z.drawing.length) stopDrawAnim(); else zDraw(); };
  gid("z-clear").onclick = () => { Z.drawing = []; stopDrawAnim(); };
  gid("z-refresh").onclick = () => Z.cam && loadZoneCam(Z.cam);

  function zList() {
    const items = Z.zones.map(z => ({ name: z.zone_name, ignored: z.ignored }));
    if (items.some(i => i.name && !(key(i.name, i.ignored) in ROLE)))  // learn, then redraw
      roles(items).then(() => { zList(); zDraw(); });
    gid("z-list").innerHTML = Z.zones.length === 0
      ? `<div class="faint">No zones yet for this camera.</div>`
      : Z.zones.map((z, i) => {
        const ign = isIgnored(z);
        const d = roleOf(z.zone_name, z.ignored);
        const chip = ign ? IGNORED_STROKE : COLORS[i % COLORS.length];
        return `
        <div class="zone-list-item ${i === Z.sel ? "sel" : ""}" data-zi="${i}">
          <span class="zone-chip" style="background:${chip}"></span>
          <input type="text" value="${escAttr(z.zone_name)}" data-rn="${i}"
                 aria-label="Zone name" style="flex:1;padding:4px 8px;font-size:13px" />
          <label class="zone-ign-sw">Ignore
            <span class="cv-switch sm"><input type="checkbox" role="switch" data-zign="${i}"
              ${ign ? "checked" : ""} aria-label="Ignore ${escAttr(z.zone_name)}" /><span
              class="cv-switch-track" aria-hidden="true"></span></span>
          </label>
          ${rolePill(d)}
          <span class="faint">${z.polygon.length} pts</span>
          <button class="btn btn-danger btn-sm" data-zdel="${i}" aria-label="Delete ${escAttr(z.zone_name)}">✕</button>
        </div>`;
      }).join("");
    root.querySelectorAll("[data-zi]").forEach(d =>
      d.onclick = e => { if (e.target.tagName === "DIV" || e.target.tagName === "SPAN")
        { Z.sel = +d.dataset.zi; zList(); zDraw(); } });
    root.querySelectorAll("[data-rn]").forEach(inp =>
      inp.onchange = () => {
        const z = Z.zones[+inp.dataset.rn];
        // A zone saved before the choice existed keeps what it is now: a new
        // name must never ignore (or un-ignore) it behind the installer's back.
        if (z.ignored == null) z.ignored = isIgnored(z);
        z.zone_name = inp.value.trim(); markDirty(); zList(); zDraw();
      });
    root.querySelectorAll("[data-zign]").forEach(sw =>
      sw.onchange = async () => {
        const z = Z.zones[+sw.dataset.zign], ignore = sw.checked;
        if (ignore && !(await confirmIgnore(z.zone_name))) { sw.checked = false; return; }
        z.ignored = ignore; Z.sel = +sw.dataset.zign; markDirty(); zList(); zDraw();
      });
    root.querySelectorAll("[data-zdel]").forEach(b =>
      b.onclick = () => { Z.zones.splice(+b.dataset.zdel, 1); Z.sel = -1; markDirty(); zList(); zDraw(); });
  }

  /* Commit the drawn polygon (if any) into this camera's list, then persist the
     camera's zones. This is the per-camera save; it does NOT hit the cloud. */
  async function saveCurrentCamera() {
    if (!Z.cam) { cvNotify("Select a camera first.", false); return false; }
    if (Z.drawing.length) {
      if (Z.drawing.length < 3) { toast("A zone needs at least 3 points (or discard it).", "err"); return false; }
      const name = gid("z-name").value.trim();
      if (!name) { toast("Name the zone first.", "err"); return false; }
      const ignore = chosenIgnore();
      if (ignore && !(await confirmIgnore(name))) {
        setMode(false); zDraw();
        toast("Ignore switched off — save again to keep the zone watched.", "ok");
        return false;
      }
      Z.zones.push({ zone_id: "zone_" + Math.random().toString(36).slice(2, 8),
                     camera_id: Z.cam, zone_name: name, polygon: Z.drawing.slice(),
                     ignored: ignore });
      Z.drawing = []; gid("z-name").value = ""; setMode(false); stopDrawAnim(); zList();
    }
    try {
      await api(`/api/v1/zones/camera/${Z.cam}`, { method: "PUT", body: JSON.stringify(Z.zones) });
      Z.dirty = false; updateSaveLabel();
      return true;
    } catch (e) { cvNotify("Couldn't save zones — try again.", false); return false; }
  }
  gid("z-savecam").onclick = async () => {
    if (await saveCurrentCamera())
      cvNotify(`Saved to ${Z.camName || prettyLabel(Z.cam)} · ${Z.zones.length} zone(s)`, true);
  };

  /* Persist the current camera, then write the consolidated zones.json for ALL
     cameras and upload it to the account (the embeddings/zoning cloud call). Used
     by the standalone page's "Save all zones" and the wizard's Continue. */
  async function finalize(manual) {
    if (Z.cam) await saveCurrentCameraSilent();
    try {
      const z = await api("/api/v1/zones/finalize", { method: "POST" });
      if (z && z.uploaded)
        cvNotify(`Zones saved to your account · ${z.cameras} camera(s), ${z.zones} zone(s)`, true);
      else if (manual)
        cvNotify(z && z.reason ? `Not saved: ${z.reason}` : "Saved locally (not uploaded).", false);
      return z;
    } catch (e) { if (manual) cvNotify("Couldn't save zones to your account.", false); return null; }
  }
  async function saveCurrentCameraSilent() {
    try {
      await api(`/api/v1/zones/camera/${Z.cam}`, { method: "PUT", body: JSON.stringify(Z.zones) });
      Z.dirty = false; updateSaveLabel();
    } catch (_) {}
  }
  const saveAll = gid("z-saveall");
  if (saveAll) saveAll.onclick = () => finalize(true);

  function destroy() {
    stopDrawAnim();
    window.removeEventListener("mouseup", onUp);
    root.innerHTML = "";
  }

  refresh();
  showLegend();
  return { refresh, finalize, destroy };
}
window.mountZones = mountZones;
