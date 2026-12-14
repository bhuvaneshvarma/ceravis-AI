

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
   cancelText, danger}. Esc / click-outside = cancel, Enter = confirm. */
function cvConfirm(message, opts = {}) {
  return new Promise(resolve => {
    document.querySelectorAll(".cv-dialog-scrim").forEach(d => d.remove());
    const scrim = document.createElement("div");
    scrim.className = "cv-dialog-scrim";
    scrim.innerHTML = `
      <div class="cv-dialog" role="dialog" aria-modal="true">
        <div class="cv-dialog-title"></div>
        <div class="cv-dialog-msg"></div>
        <div class="cv-dialog-actions">
          <button class="btn btn-ghost" data-cv="cancel"></button>
          <button class="btn ${opts.danger ? "btn-danger" : "btn-primary"}" data-cv="ok"></button>
        </div>
      </div>`;
    scrim.querySelector(".cv-dialog-title").textContent = opts.title || "Please confirm";
    scrim.querySelector(".cv-dialog-msg").textContent = message;
    scrim.querySelector('[data-cv="cancel"]').textContent = opts.cancelText || "Cancel";
    scrim.querySelector('[data-cv="ok"]').textContent = opts.confirmText || "Confirm";
    const okBtn = scrim.querySelector('[data-cv="ok"]');
    document.body.appendChild(scrim);
    const done = (v) => { scrim.remove(); document.removeEventListener("keydown", onKey); resolve(v); };
    okBtn.onclick = () => done(true);
    scrim.querySelector('[data-cv="cancel"]').onclick = () => done(false);
    scrim.addEventListener("click", e => { if (e.target === scrim) done(false); });
    const onKey = (e) => {
      if (e.key === "Escape") { e.preventDefault(); done(false); }
      // Enter confirms only NON-destructive dialogs; a danger action must be
      // clicked deliberately so a stray Enter can't delete/sign-out.
      else if (e.key === "Enter" && !opts.danger) { e.preventDefault(); done(true); }
    };
    document.addEventListener("keydown", onKey);
    scrim.querySelector(opts.danger ? '[data-cv="cancel"]' : '[data-cv="ok"]').focus();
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
   sets at sign-in, a page opens only for a signed-in browser, and one sign-in
   at a time — a newer one ends this one. Every open page asks the server every
   SESSION_CHECK_MS whether it is still signed in and goes to the sign-in page
   (with the reason) the moment it is not, so a live wall never plays on for a
   browser that was signed out. When the device has an idle limit
   (UI_SESSION_IDLE_MINUTES), the header shows the time left. A click, key,
   touch, scroll or mouse move on ANY open CERAVIS tab starts it over; polling
   and a playing video do not. When it runs out, "Are you still watching?" asks
   for promptSecs (15 s): Continue keeps the session, no answer signs out. */
const CV_SESSION_CHECK_MS = 30000;

function cvLoginUrl() {
  return window.CERAVIS_LOGIN || "/ui/login.html";
}
async function cvSignOut(reason) {
  try { await fetch("/api/v1/session", { method: "DELETE" }); } catch (_) {}
  if (reason) try { sessionStorage.setItem("cv-signout-reason", reason); } catch (_) {}
  location.replace(cvLoginUrl());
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
  const ended = (s) => {
    try { if (s && s.reason) sessionStorage.setItem("cv-signout-reason", s.reason); } catch (_) {}
    location.replace(cvLoginUrl());
  };
  const watch = () => fetch("/api/v1/session", { cache: "no-store" })
    .then(r => r.json()).then(s => { if (s && s.signedIn === false) ended(s); })
    .catch(() => {});                  // the device restarting: ask again next time
  setInterval(watch, CV_SESSION_CHECK_MS);
  fetch("/api/v1/session", { cache: "no-store" }).then(r => r.json()).then(s => {
    if (s && s.signedIn === false) { ended(s); return; }
    if (!s || !(s.idleMinutes > 0)) return;     // no idle limit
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
            cvSignOut(`Signed out after ${cvSpan(s.idleMinutes)} without activity.`);
            return;
          }
          lastReport = lastShared = 0;                 // Continue: tell the server now
          onActivity();
        });
      }
      const left = Math.max(0, Math.round((last + idleMs - Date.now()) / 1000));
      const el = document.getElementById("cv-session");
      if (el) {
        el.hidden = left > 3600;                       // a long limit shows its last hour only
        const h = Math.floor(left / 3600), m = Math.floor(left % 3600 / 60), sec = left % 60;
        el.querySelector(".st-time").textContent = (h ? `${h}:${String(m).padStart(2, "0")}` : m)
                                                 + `:${String(sec).padStart(2, "0")}`;
        el.classList.toggle("warn", left <= 120);
      }
      setTimeout(tick, 1000);
    };
    tick();
  }).catch(() => {});
}

/* "15 minutes", "12 hours" — a duration in minutes, in words. */
function cvSpan(mins) {
  if (mins % 60 === 0 && mins >= 60) { const h = mins / 60; return `${h} hour${h === 1 ? "" : "s"}`; }
  return `${mins} minute${mins === 1 ? "" : "s"}`;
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
  person:  `<svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="8" r="4"/><path d="M4 21v-1a6 6 0 0 1 6-6h4a6 6 0 0 1 6 6v1"/></svg>`,
  removeUser: `<svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><line x1="22" y1="11" x2="16" y2="11"/></svg>`,
  signout: `<svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9"/></svg>`,
};

function renderNav(active) {
  ensureFavicon();
  const items = [
    ["setup.html",     "Setup",      NAV_ICONS.setup],
    ["live.html",      "Live Wall",  NAV_ICONS.live],
    ["cameras.html",   "Cameras",    NAV_ICONS.cam],
    ["zones.html",     "Zones",      NAV_ICONS.zones],
  ];
  // Setup shows only while a new care recipient's setup is open (cvProfile
  // reveals it from the account's setupDone) — or on the Setup page itself.
  const nav = items.map(([href, label, icon]) =>
    `<a href="${href}" class="side-item ${active === href ? "active" : ""}" title="${label}"${
      href === "setup.html" && active !== href ? " hidden" : ""}>${icon}<span>${label}</span></a>`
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
    <span class="session-timer" id="cv-session" hidden title="Signs this browser out after this long without activity">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="13" r="8"/><path d="M12 9v4l2.5 2.5M9 2h6"/></svg>
      <span class="st-label">Auto sign-out</span><b class="st-time"></b>
    </span>
    <span class="clock" id="cv-clock"></span>
    <div class="cv-profile" id="cv-profile" hidden></div>`;

  document.body.prepend(header);
  document.body.prepend(aside);
  document.body.classList.add("has-sidebar");
  cvArmIdle();
  cvProfile(document.getElementById("cv-profile"));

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
  if (signout) signout.onclick = cvAskSignOut;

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

async function cvAskSignOut() {
  if (await cvConfirm("You'll need to sign in again to access this console.",
    { title: "Sign out?", confirmText: "Sign out", danger: true })) cvSignOut();
}

/* The care recipient's initials: first name's and last name's first letters. */
function cvInitials(u) {
  const first = String((u && u.firstName) || "").trim(), last = String((u && u.lastName) || "").trim();
  const two = (first.charAt(0) + last.charAt(0)) || String((u && u.email) || "C").charAt(0);
  return two.toUpperCase();
}

/* The header's profile: the care recipient's initials; its menu shows who this
   device serves, opens their details (Setup, step 1) and removes them. Every
   value from the server is set as text. */
async function cvProfile(root) {
  if (!root) return;
  let a = null;
  try { a = await api("/api/v1/account"); } catch (_) { return; }
  const u = a && a.user;
  if (!u) return;
  const setupLink = document.querySelector('.side-nav a[href="setup.html"]');
  if (setupLink && a.setupDone === false) setupLink.hidden = false;
  const name = [u.firstName, u.lastName].filter(Boolean).join(" ") || u.email || "Care recipient";
  root.innerHTML = `
    <button type="button" class="cv-avatar-btn" aria-haspopup="menu" aria-expanded="false">
      <span class="cv-avatar"></span>
      <svg class="cv-caret" viewBox="0 0 24 24" fill="none" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>
    </button>
    <div class="cv-menu" role="menu" hidden>
      <div class="cv-menu-head">
        <span class="cv-avatar-wrap"><span class="cv-avatar lg"></span><span class="cv-online" title="Care recipient on this device"></span></span>
        <div class="cv-menu-who"><div class="cv-menu-name"></div><div class="cv-menu-sub"></div></div>
      </div>
      <dl class="cv-menu-rows"></dl>
      <div class="cv-menu-sep"></div>
      <button type="button" class="cv-menu-item danger" role="menuitem" data-m="remove">${NAV_ICONS.removeUser}<span>Remove care recipient</span></button>
      <div class="cv-menu-sep"></div>
      <button type="button" class="cv-menu-item" role="menuitem" data-m="out">${NAV_ICONS.signout}<span>Sign out</span></button>
    </div>`;
  root.querySelectorAll(".cv-avatar").forEach(e => { e.textContent = cvInitials(u); });
  const btn = root.querySelector(".cv-avatar-btn"), menu = root.querySelector(".cv-menu");
  btn.title = name;
  btn.setAttribute("aria-label", `Care recipient: ${name}`);
  root.querySelector(".cv-menu-name").textContent = name;
  const sub = root.querySelector(".cv-menu-sub");
  sub.textContent = sub.title = u.email || "";
  const rows = root.querySelector(".cv-menu-rows");
  [["Mobile", u.phone || "—"], ["Gender", prettyValue(u.gender)], ["Tier", prettyValue(u.tier)],
   ["Device ID", a.device_id]].forEach(([k, v]) => {
    if (!v) return;
    const dt = document.createElement("dt"), dd = document.createElement("dd");
    dt.textContent = k; dd.textContent = v;
    rows.append(dt, dd);
  });
  const open = (on) => {
    menu.hidden = !on;
    btn.setAttribute("aria-expanded", String(on));
    root.classList.toggle("open", on);
  };
  btn.onclick = (e) => { e.stopPropagation(); open(menu.hidden); };
  document.addEventListener("click", (e) => { if (!root.contains(e.target)) open(false); });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !menu.hidden) { open(false); btn.focus(); }
  });
  root.querySelector('[data-m="remove"]').onclick = () => { open(false); cvRemoveRecipient(u.email); };
  root.querySelector('[data-m="out"]').onclick = () => { open(false); cvAskSignOut(); };
  root.hidden = false;
}

/* Remove the care recipient. A code sent to their email confirms it; the app
   server then unassigns the device, this device erases their data (their logs
   are set apart), restarts and signs everyone out. Nothing changes before the
   code AND the unassign succeed. Every text set from a reply is set as text. */
function cvRemoveRecipient(email) {
  email = email || "";
  document.querySelectorAll(".cv-dialog-scrim").forEach(d => d.remove());
  const scrim = document.createElement("div");
  scrim.className = "cv-dialog-scrim";
  scrim.innerHTML = `
    <div class="cv-dialog rm-dialog" role="dialog" aria-modal="true" aria-labelledby="rm-title">
      <div class="rm-ic" aria-hidden="true">${NAV_ICONS.removeUser}</div>
      <div class="cv-dialog-title" id="rm-title">Remove care recipient</div>
      <div class="rm-warn">Permanently deletes all care recipient data on this device, releases its cameras from them and signs you out.</div>
      <div class="cv-dialog-msg rm-to"></div>
      <div class="otp-boxes rm-otp">${'<input maxlength="1" inputmode="numeric" aria-label="Code digit" />'.repeat(5)}</div>
      <div class="rm-msg" aria-live="polite"></div>
      <div class="cv-dialog-actions">
        <button type="button" class="btn btn-ghost" data-rm="cancel">Cancel</button>
        <button type="button" class="btn btn-danger" data-rm="ok" disabled>Remove</button>
      </div>
      <div class="rm-resend"></div>
    </div>`;
  const $ = (sel) => scrim.querySelector(sel);
  const okBtn = $('[data-rm="ok"]'), to = $(".rm-to"), msg = $(".rm-msg"), resend = $(".rm-resend");
  let busy = false, timer = null;
  const say = (text, tone) => { msg.textContent = text || ""; msg.className = "rm-msg " + (tone || ""); };
  const boxes = cvOtpBoxes($(".rm-otp"), {
    onEnter: () => okBtn.click(),
    onChange: (code) => { okBtn.disabled = busy || code.length !== 5; },
  });
  const onKey = (e) => { if (e.key === "Escape") { e.preventDefault(); close(); } };
  const close = () => {
    if (busy) return;
    clearInterval(timer);
    document.removeEventListener("keydown", onKey);
    scrim.remove();
  };
  const offerResend = (secs) => {
    clearInterval(timer);
    let left = secs;
    const tick = () => {
      if (left > 0) { resend.innerHTML = `New code in <b>${left--}s</b>`; return; }
      clearInterval(timer);
      resend.innerHTML = `<a href="#">Send a new code</a>`;
      resend.querySelector("a").onclick = (e) => { e.preventDefault(); sendCode(); };
    };
    tick();
    timer = setInterval(tick, 1000);
  };
  const sendCode = async () => {
    to.textContent = `Sending a code to ${email}…`;
    resend.textContent = "";
    say("");
    boxes.disable(true);
    let r;
    try { r = await api("/api/v1/account/remove-recipient/code", { method: "POST" }); }
    catch (_) { r = { sent: false, reason: "Couldn't reach the device. Try again." }; }
    if (!scrim.isConnected) return;
    if (r && r.sent === true) {
      to.textContent = `Enter the code sent to ${email}`;
      boxes.disable(false);
      boxes.clear();
      boxes.focus();
      offerResend(30);
    } else {
      to.textContent = `The code could not be sent to ${email}.`;
      say((r && r.reason) || "Couldn't send the code.", "bad");
      offerResend(0);
    }
  };
  okBtn.onclick = async () => {
    const code = boxes.code();
    if (busy || code.length !== 5) return;
    busy = true;
    okBtn.disabled = true;
    boxes.disable(true);
    say("Removing…");
    let r;
    try {
      r = await api("/api/v1/account/remove-recipient",
        { method: "POST", body: JSON.stringify({ otp: code }) });
    } catch (e) {
      r = { removed: false, reason: (e && typeof e.reason === "string" && e.reason)
        || "Couldn't reach the device. Try again." };
    }
    busy = false;
    if (!r || r.removed !== true) {
      say((r && r.reason) || "Not removed.", "bad");
      boxes.disable(false);
      boxes.clear();
      boxes.focus();
      if (r && r.codeUsed) offerResend(0);
      return;
    }
    close();
    cvBusy("Removing care recipient", "Deleting their data and restarting. This takes about 30 seconds.");
    await cvWaitForRestart(window.CERAVIS_PREFIX || "", r.bootedAt);
    try {
      sessionStorage.setItem("cv-signout-reason",
        "The care recipient was removed. Sign in with the next care recipient's email.");
    } catch (_) {}
    location.replace(cvLoginUrl());
  };
  $('[data-rm="cancel"]').onclick = close;
  scrim.addEventListener("click", (e) => { if (e.target === scrim) close(); });
  document.addEventListener("keydown", onKey);
  document.body.appendChild(scrim);
  sendCode();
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
