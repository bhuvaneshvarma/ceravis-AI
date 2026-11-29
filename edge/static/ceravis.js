

/* The AI switch in every page's header (common/ai_switch.py): is the AI
   watching, switch it off or on, and — while it is off — a banner on the page
   saying so and why. Off asks first: nobody is watched until it is on again.
   Re-read every 30 s, so a switch made on another screen shows here too. */
async function cvAiSwitch() {
  const box = document.getElementById("cv-ai"), input = document.getElementById("cv-ai-input"),
        text = document.getElementById("cv-ai-text"), banner = document.getElementById("cv-ai-banner");
  if (!box || !input) return;
  let st = null;
  const render = () => {
    box.hidden = false;
    input.checked = st.running;
    input.disabled = !st.signed_in;
    text.textContent = st.running ? "AI on" : "AI off";
    box.classList.toggle("off", !st.running);
    box.title = st.running ? "The AI is watching: falls, no-motion and moves are detected"
                           : `The AI is off — ${st.reason}`;
    banner.hidden = st.running;
    banner.textContent = st.running ? "" :
      `AI is OFF — ${st.reason}. Falls, no-motion and moves are not detected` +
      (st.signed_in ? " until it is switched on again." : ".");
  };
  const load = async () => {
    const r = await api("/api/v1/ai/switch").catch(() => null);
    if (r) { st = r; render(); }
  };
  input.addEventListener("change", async () => {
    const on = input.checked;
    if (!on && !(await cvConfirm(
        "Nobody will be watched: no falls, no no-motion, no snapshots and no recordings " +
        "until you switch it on again. Cameras and live view keep working.",
        { title: "Switch the AI off?", danger: true, confirmText: "Switch off",
          cancelText: "Keep it on" }))) { input.checked = true; return; }
    try {
      st = await api("/api/v1/ai/switch", { method: "PUT", body: JSON.stringify({ on }) });
      render();
      cvNotify(on ? "AI switched on — watching again" : "AI switched off", on);
    } catch (_) {
      input.checked = !on;
      cvNotify("Couldn't change the AI switch — try again.", false);
    }
  });
  await load();
  setInterval(load, 30000);
}

async function api(path, opts = {}) {
  const r = await fetch(path, {
    headers: { "Content-Type": "application/json" }, ...opts,
  });
  const isJson = (r.headers.get("Content-Type") || "").includes("json");
  const body = isJson ? await r.json() : await r.blob();
  if (!r.ok) throw body;
  return body;
}

function toast(msg, kind = "ok", ms = 2600) {
  document.querySelectorAll(".toast").forEach(t => t.remove());
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), ms);
}

/* Top-right save/status popup — green on success, red on failure. Used for the
   saveCamera / sync result on setup Step 2 (Continue) and cameras.html (Save). */
function cvNotify(msg, ok = true, ms = 3000) {
  document.querySelectorAll(".cv-notify").forEach(t => t.remove());
  const n = document.createElement("div");
  n.className = "cv-notify " + (ok ? "ok" : "err");
  n.innerHTML = `<span class="ic">${ok ? "&#10003;" : "&#10007;"}</span><span></span>`;
  n.lastChild.textContent = msg;
  document.body.appendChild(n);
  setTimeout(() => n.remove(), ms);
}

/* Display a label without underscores — enum-style ids (LIVING_ROOM, CAM_01)
   never show an underscore in the UI. Value sent to the API is untouched. */
function prettyLabel(s) {
  return String(s == null ? "" : s).replace(/_/g, " ");
}

/* Human-readable form of an enum-ish value for display: underscores → spaces,
   Title Case (CARE_RECIPIENT → "Care Recipient", TIER_1 → "Tier 1", MALE →
   "Male"). Use for role/tier/gender-style fields — NOT for ids/tokens/emails. */
function prettyValue(s) {
  s = String(s == null ? "" : s).trim();
  if (!s) return "";
  return s.replace(/_/g, " ").toLowerCase().replace(/\b\w/g, c => c.toUpperCase());
}

/* Premium in-app confirm dialog (replaces the browser confirm()). Returns a
   Promise<boolean>. `message` is plain text; opts: {title, confirmText,
   cancelText, danger, sections, typeToConfirm}. `sections` = [{title, items,
   tone: "bad"|"ok"}] lists shown under the message (plain text). With
   `typeToConfirm` the confirm button stays off until that word is typed — for
   what cannot be undone. Esc / click-outside = cancel, Enter = confirm. */
function cvConfirm(message, opts = {}) {
  return new Promise(resolve => {
    document.querySelectorAll(".cv-dialog-scrim").forEach(d => d.remove());
    const scrim = document.createElement("div");
    scrim.className = "cv-dialog-scrim";
    scrim.innerHTML = `
      <div class="cv-dialog" role="dialog" aria-modal="true">
        <div class="cv-dialog-title"></div>
        <div class="cv-dialog-msg"></div>
        <div class="cv-dialog-sections"></div>
        <label class="cv-dialog-type" hidden><span></span><input autocomplete="off" spellcheck="false" /></label>
        <div class="cv-dialog-actions">
          <button class="btn btn-ghost" data-cv="cancel"></button>
          <button class="btn ${opts.danger ? "btn-danger" : "btn-primary"}" data-cv="ok"></button>
        </div>
      </div>`;
    scrim.querySelector(".cv-dialog-title").textContent = opts.title || "Please confirm";
    scrim.querySelector(".cv-dialog-msg").textContent = message;
    scrim.querySelector('[data-cv="cancel"]').textContent = opts.cancelText || "Cancel";
    scrim.querySelector('[data-cv="ok"]').textContent = opts.confirmText || "Confirm";
    const box = scrim.querySelector(".cv-dialog-sections");
    (opts.sections || []).forEach(sec => {
      const wrap = document.createElement("div");
      wrap.className = "cv-dialog-sec " + (sec.tone || "");
      const head = document.createElement("div");
      head.className = "cv-dialog-sec-title";
      head.textContent = sec.title;
      const list = document.createElement("ul");
      (sec.items || []).forEach(t => {
        const li = document.createElement("li");
        li.textContent = t;
        list.appendChild(li);
      });
      wrap.append(head, list);
      box.appendChild(wrap);
    });
    const okBtn = scrim.querySelector('[data-cv="ok"]');
    const typed = scrim.querySelector(".cv-dialog-type input");
    if (opts.typeToConfirm) {
      const row = scrim.querySelector(".cv-dialog-type");
      row.hidden = false;
      row.querySelector("span").textContent = `Type ${opts.typeToConfirm} to confirm`;
      okBtn.disabled = true;
      typed.oninput = () => { okBtn.disabled = typed.value.trim() !== opts.typeToConfirm; };
    }
    document.body.appendChild(scrim);
    const done = (v) => { scrim.remove(); document.removeEventListener("keydown", onKey); resolve(v); };
    okBtn.onclick = () => { if (!okBtn.disabled) done(true); };
    scrim.querySelector('[data-cv="cancel"]').onclick = () => done(false);
    scrim.addEventListener("click", e => { if (e.target === scrim) done(false); });
    const onKey = (e) => {
      if (e.key === "Escape") { e.preventDefault(); done(false); }
      // Enter confirms only NON-destructive dialogs; a danger action must be
      // clicked deliberately so a stray Enter can't delete/sign-out.
      else if (e.key === "Enter" && !opts.danger) { e.preventDefault(); done(true); }
    };
    document.addEventListener("keydown", onKey);
    (opts.typeToConfirm ? typed
      : scrim.querySelector(opts.danger ? '[data-cv="cancel"]' : '[data-cv="ok"]')).focus();
  });
}

/* Wait until the device's service answers from a NEW process (its bootedAt moved
   on) — after a restart it asked for. Gives up after two minutes, so a slow
   restart never strands the page. `prefix` = the fleet path ("" on the LAN). */
async function cvWaitForRestart(prefix, bootedAt) {
  const until = Date.now() + 120000;
  while (Date.now() < until) {
    await new Promise(res => setTimeout(res, 2000));
    try {
      const a = await (await fetch(`${prefix}/api/v1/account`, { cache: "no-store" })).json();
      if (a && a.bootedAt && a.bootedAt !== bootedAt) return true;
    } catch (_) { /* restarting, or the tunnel is re-keying — keep waiting */ }
  }
  return false;
}

/* One-time code boxes (sign-in, removing the care recipient): one digit per box,
   typing moves on, Backspace goes back, a pasted code fills them all, Enter
   calls opts.onEnter, opts.onChange(code) follows every change. */
function cvOtpBoxes(root, opts = {}) {
  const boxes = [...root.querySelectorAll("input")];
  const code = () => boxes.map(b => b.value).join("");
  const changed = () => {
    boxes.forEach(x => x.classList.toggle("filled", !!x.value));
    if (opts.onChange) opts.onChange(code());
  };
  boxes.forEach((b, i) => {
    b.addEventListener("input", () => {
      b.value = b.value.replace(/\D/g, "").slice(0, 1);
      changed();
      if (b.value && i < boxes.length - 1) boxes[i + 1].focus();
    });
    b.addEventListener("keydown", e => {
      if (/^[0-9]$/.test(e.key) && b.value) {          // a full box takes the new digit
        e.preventDefault();
        b.value = e.key;
        b.dispatchEvent(new Event("input"));
        return;
      }
      if (e.key === "Backspace" && !b.value && i > 0) boxes[i - 1].focus();
      if (e.key === "Enter" && opts.onEnter) { e.preventDefault(); opts.onEnter(); }
    });
    b.addEventListener("paste", e => {
      const d = (e.clipboardData.getData("text") || "").replace(/\D/g, "");
      if (!d) return;
      e.preventDefault();
      boxes.forEach((x, k) => { x.value = d[k] || ""; });
      changed();
      boxes[Math.min(d.length, boxes.length - 1)].focus();
    });
  });
  return {
    code,
    clear() { boxes.forEach(b => { b.value = ""; }); changed(); },
    focus() { (boxes.find(b => !b.value) || boxes[boxes.length - 1]).focus(); },
    disable(on) { boxes.forEach(b => { b.disabled = !!on; }); },
  };
}

/* A full-page "please wait" while the device does something that takes it away
   for a moment (a restart). Returns a function that removes it. */
function cvBusy(title, text) {
  const scrim = document.createElement("div");
  scrim.className = "cv-dialog-scrim cv-busy";
  scrim.innerHTML = `<div class="cv-dialog" role="alertdialog" aria-busy="true">
      <div class="cv-busy-spin" aria-hidden="true"></div>
      <div class="cv-dialog-title"></div><div class="cv-dialog-msg"></div></div>`;
  scrim.querySelector(".cv-dialog-title").textContent = title;
  scrim.querySelector(".cv-dialog-msg").textContent = text;
  document.body.appendChild(scrim);
  return () => scrim.remove();
}

/* Sign-in. The SERVER decides (api/auth): the session is an HttpOnly cookie it
   sets at sign-in, and its sign-in 401 sends the browser back to login.html
   (fleet-prefix.js). The localStorage note below only lets a page redirect
   without waiting for the first API answer. When the device has an idle limit
   (UI_SESSION_IDLE_MINUTES), the header shows the time left. A click, key,
   touch, scroll or mouse move on ANY open CERAVIS tab starts it over; polling
   and a playing video do not. When it runs out, "Are you still watching?" asks
   for promptSecs (15 s): Continue keeps the session, no answer signs out. */
const CV_SESSION_KEY = "cv-session";

function cvSessionValid() {
  try {
    const s = JSON.parse(localStorage.getItem(CV_SESSION_KEY) || "null");

    return !!(s && s.ts);
  } catch (_) { return false; }
}
function cvStartSession(user) {
  try {
    localStorage.setItem(CV_SESSION_KEY,
      JSON.stringify({ ts: Date.now(), email: (user && user.email) || "" }));
  } catch (_) {}
  cvArmIdle();
}
async function cvSignOut(reason) {
  try { await fetch("/api/v1/session", { method: "DELETE" }); } catch (_) {}
  try { localStorage.removeItem(CV_SESSION_KEY); } catch (_) {}
  if (reason) try { sessionStorage.setItem("cv-signout-reason", reason); } catch (_) {}
  location.replace("login.html");
}

function cvRequireAuth() {
  if (cvSessionValid()) { cvArmIdle(); return true; }
  location.replace("login.html");
  return false;
}

/* "Are you still watching?" — resolves true on Continue, false on Sign out or
   when `secs` run out. close(true) answers it from outside (another tab). */
function cvStillWatching(secs) {
  let close;
  const answer = new Promise(resolve => {
    document.querySelectorAll(".cv-dialog-scrim").forEach(d => d.remove());
    const scrim = document.createElement("div");
    scrim.className = "cv-dialog-scrim";
    scrim.innerHTML = `
      <div class="cv-dialog" role="alertdialog" aria-modal="true">
        <div class="cv-dialog-title">Are you still watching?</div>
        <div class="cv-dialog-msg"></div>
        <div class="cv-dialog-actions">
          <button class="btn btn-ghost" data-cv="out">Sign out</button>
          <button class="btn btn-primary" data-cv="ok">Continue</button>
        </div>
      </div>`;
    const msg = scrim.querySelector(".cv-dialog-msg");
    let left = secs, timer = null;
    const show = () => { msg.textContent =
      `No activity for a while. You will be signed out in ${left} second${left === 1 ? "" : "s"}.`; };
    close = (v) => { clearInterval(timer); scrim.remove(); resolve(v); };
    scrim.querySelector('[data-cv="ok"]').onclick = () => close(true);
    scrim.querySelector('[data-cv="out"]').onclick = () => close(false);
    show();
    document.body.appendChild(scrim);
    scrim.querySelector('[data-cv="ok"]').focus();
    timer = setInterval(() => { left -= 1; if (left <= 0) close(false); else show(); }, 1000);
  });
  return { answer, close: (v) => close(v) };
}

let _cvIdleArmed = false;
function cvArmIdle() {
  if (_cvIdleArmed) return;
  _cvIdleArmed = true;
  fetch("/api/v1/session", { cache: "no-store" }).then(r => r.json()).then(s => {
    if (!s || !s.signedIn || !(s.idleMinutes > 0)) return;     // no idle limit
    const idleMs = s.idleMinutes * 60000;
    const reportMs = (s.reportSecs || 30) * 1000;
    const SHARED = "cv-last-action";                   // every tab's latest action
    const shared = () => { try { return +localStorage.getItem(SHARED) || 0; } catch (_) { return 0; } };
    let lastAction = Date.now(), lastReport = 0, lastShared = 0, asking = null;
    const report = () => {
      lastReport = Date.now();
      fetch("/api/v1/session/activity", { method: "POST" }).catch(() => {});
    };
    const onActivity = () => {
      if (asking) return;                // the open question is answered by its buttons only
      lastAction = Date.now();
      if (lastAction - lastShared > 1000) {            // other tabs learn it, 1/s at most
        lastShared = lastAction;
        try { localStorage.setItem(SHARED, String(lastAction)); } catch (_) {}
      }
      if (lastAction - lastReport > reportMs) report();
    };
    ["pointerdown", "pointermove", "keydown", "touchstart", "wheel"].forEach(ev =>
      window.addEventListener(ev, onActivity, { passive: true }));
    onActivity();                                      // opening a page is activity
    const tick = () => {
      const last = Math.max(lastAction, shared());
      if (asking && last > asking.since) {             // answered in another tab
        asking.close(true);
      } else if (!asking && Date.now() - last >= idleMs) {
        const q = cvStillWatching(s.promptSecs || 15);
        asking = { since: last, close: q.close };
        q.answer.then(stay => {
          asking = null;
          if (!stay) {
            cvSignOut(`Signed out after ${s.idleMinutes} minute${s.idleMinutes === 1 ? "" : "s"} without activity.`);
            return;
          }
          lastReport = lastShared = 0;                 // Continue: tell the server now
          onActivity();
        });
      }
      const left = Math.max(0, Math.round((last + idleMs - Date.now()) / 1000));
      const el = document.getElementById("cv-session");
      if (el) {
        el.hidden = false;
        el.textContent = `Auto sign-out ${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
        el.classList.toggle("warn", left <= 60);
      }
      setTimeout(tick, 1000);
    };
    tick();
  }).catch(() => {});
}

const CERAVIS_LOGO = `<img class="logo-img" src="ceravis-logo.png" alt="Ceravis Health" />`;

function ensureFavicon() {
  if (document.querySelector('link[rel="icon"]')) return;
  const link = document.createElement("link");
  link.rel = "icon"; link.type = "image/png"; link.href = "favicon.png";
  document.head.appendChild(link);
}

const NAV_ICONS = {
  setup:   `<svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6"/></svg>`,
  live:    `<svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg>`,
  cam:     `<svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m22 8-6 4 6 4V8Z"/><rect x="2" y="6" width="14" height="12" rx="2"/></svg>`,
  zones:   `<svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 20 3 17V4l6 3 6-3 6 3v13l-6-3-6 3Z"/><path d="M9 7v13M15 4v13"/></svg>`,
  hotspot: `<svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5a10 10 0 0 1 14 0M8.5 15.8a5 5 0 0 1 7 0"/><circle cx="12" cy="19" r="1"/></svg>`,
  signout: `<svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9"/></svg>`,
};

function renderNav(active) {
  ensureFavicon();
  const items = [
    ["setup.html",     "Setup",      NAV_ICONS.setup],
    ["live.html",      "Live Wall",  NAV_ICONS.live],
    ["cameras.html",   "Cameras",    NAV_ICONS.cam],
    ["zones.html",     "Zones",      NAV_ICONS.zones],
    ["hotspot.html",   "Hotspot",    NAV_ICONS.hotspot],
  ];
  const nav = items.map(([href, label, icon]) =>
    `<a href="${href}" class="side-item ${active === href ? "active" : ""}" title="${label}">${icon}<span>${label}</span></a>`
  ).join("");
  const aside = document.createElement("aside");
  aside.className = "sidebar";
  aside.innerHTML = `
    <div class="side-top">
      <a class="side-brand" href="live.html"><span class="logo-chip">${CERAVIS_LOGO}</span></a>
      <button class="side-collapse" id="cv-collapse" aria-label="Collapse sidebar" title="Collapse">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 6l-6 6 6 6"/></svg>
      </button>
    </div>
    <nav class="side-nav">${nav}
      <button type="button" class="side-item side-signout" id="cv-signout" title="Sign out">
        ${NAV_ICONS.signout}<span>Sign out</span>
      </button>
    </nav>
    <div class="side-foot">&copy; 2026 Ceravis Health<span>All Rights Reserved</span></div>`;

  const header = document.createElement("header");
  header.className = "app-header";
  header.innerHTML = `
    <button class="side-toggle" id="cv-side-toggle" aria-label="Menu">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M3 12h18M3 6h18M3 18h18"/></svg>
    </button>
    <div class="app-eyebrow">Edge Console</div>
    <div class="spacer"></div>
    <span class="session-timer" id="cv-session" hidden></span>
    <label class="ai-toggle" id="cv-ai" hidden>
      <span class="ai-toggle-text" id="cv-ai-text">AI</span>
      <span class="cv-switch"><input type="checkbox" role="switch" id="cv-ai-input"
        aria-label="AI on or off" /><span class="cv-switch-track" aria-hidden="true"></span></span>
    </label>
    <span class="dev-pill"><span class="dev-dot"></span>Edge device</span>
    <span class="clock" id="cv-clock"></span>`;
  const aiBanner = document.createElement("div");
  aiBanner.className = "ai-off-banner";
  aiBanner.id = "cv-ai-banner";
  aiBanner.setAttribute("role", "status");
  aiBanner.hidden = true;

  document.body.prepend(header);
  document.body.prepend(aside);
  header.after(aiBanner);
  document.body.classList.add("has-sidebar");
  cvArmIdle();
  cvAiSwitch();

  const activeIcon = (items.find(i => i[0] === active) || [])[2] || NAV_ICONS.setup;
  const ph = document.querySelector(".page-head");
  if (ph && !ph.dataset.enhanced) {
    ph.dataset.enhanced = "1";
    const actions = ph.querySelector(":scope > .ph-actions");   // stays at the right end
    if (actions) actions.remove();
    const text = document.createElement("div");
    while (ph.firstChild) text.appendChild(ph.firstChild);
    const badge = document.createElement("div");
    badge.className = "ph-icon";
    badge.innerHTML = activeIcon;
    ph.classList.add("ph-flex");
    ph.append(badge, text);
    if (actions) ph.append(actions);
  }

  const signout = document.getElementById("cv-signout");
  if (signout) signout.onclick = async () => {
    if (await cvConfirm("You'll need to sign in again to access this console.",
      { title: "Sign out?", confirmText: "Sign out", danger: true })) cvSignOut();
  };

  // Mobile off-canvas sidebar: a scrim backdrop makes it reliable — tapping
  // outside, choosing an item, or Esc all close it (previously only the toggle
  // did, so it could get stuck open on a phone).
  let scrim = document.querySelector(".sidebar-scrim");
  if (!scrim) { scrim = document.createElement("div"); scrim.className = "sidebar-scrim"; document.body.appendChild(scrim); }
  const setSide = (open) => {
    aside.classList.toggle("open", open);
    scrim.classList.toggle("show", open);
  };
  const toggle = document.getElementById("cv-side-toggle");
  if (toggle) toggle.onclick = () => setSide(!aside.classList.contains("open"));
  scrim.onclick = () => setSide(false);
  aside.querySelectorAll(".side-item").forEach(a =>
    a.addEventListener("click", () => setSide(false)));
  // One global Esc handler (bound once) closes whichever sidebar is open — avoids
  // stacking a new listener each time renderNav runs.
  if (!window.__cvSideEscBound) {
    window.__cvSideEscBound = true;
    window.addEventListener("keydown", e => {
      if (e.key !== "Escape") return;
      document.querySelector(".sidebar.open")?.classList.remove("open");
      document.querySelector(".sidebar-scrim.show")?.classList.remove("show");
    });
  }

  const COLLAPSE_KEY = "cv-sidebar-collapsed";
  let collapsed = false;
  try { collapsed = localStorage.getItem(COLLAPSE_KEY) === "1"; } catch (_) {}
  document.body.classList.toggle("sidebar-collapsed", collapsed);
  const collapseBtn = document.getElementById("cv-collapse");
  if (collapseBtn) collapseBtn.onclick = () => {
    const on = !document.body.classList.contains("sidebar-collapsed");
    document.body.classList.toggle("sidebar-collapsed", on);
    try { localStorage.setItem(COLLAPSE_KEY, on ? "1" : "0"); } catch (_) {}
  };

  const tick = () => {
    const el = document.getElementById("cv-clock");
    if (el) el.textContent = cvDateTime();
  };
  tick(); setInterval(tick, 1000);
}

/* Header date-time: dd Mon yyyy · HH:MM:SS (month in text, 24-hour). */
const CV_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                   "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
function cvDateTime(d = new Date()) {
  const p = n => String(n).padStart(2, "0");
  return `${p(d.getDate())} ${CV_MONTHS[d.getMonth()]} ${d.getFullYear()}`
       + ` · ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function el(tag, cls, html) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (html !== undefined) e.innerHTML = html;
  return e;
}
function fmtTime(d = new Date()) {
  return d.toLocaleTimeString([], { hour12: false });
}
function healthPill(state) {
  const map = {
    running: ["pill-ok", "LIVE"], connecting: ["pill-warn", "CONNECTING"],
    reconnecting: ["pill-warn", "RECONNECTING"], offline: ["pill-bad", "OFFLINE"],
  };
  const [cls, label] = map[(state || "").toLowerCase()] || ["pill-mute", state || "—"];
  return `<span class="pill ${cls}">${label}</span>`;
}
