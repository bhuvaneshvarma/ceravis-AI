# CERAVIS edge — notes for every session

Read this first. It records decisions already made, so they are not argued
again or undone.

## Resume here — release 1.2.0.2 (2026-12-22; keep current)

- **Version scheme (owner, 2026-12-14):** `1.2.0.x` — the leading `1` is the overall CERAVIS
  Health application release, `2.0.x` the edge's own status (1.2.0.1 on 12-14, 1.2.0.2 on 12-22). `edge/VERSION` holds the whole
  string; every version is new (`update.sh` refuses the one already running).
- **GitHub:** `dev_ceravis2.0` = `bench_ceravis2.0` (bench device runs it); `prod_ceravis2.0`
  = dev minus dev-only files (`setup/promote_to_prod.sh`, which also sets pilot + 15-minute
  sign-out on prod at every promotion).
- **Package:** `bash setup/make_release.sh --from prod_ceravis2.0 --package --no-ssh-keys` →
  `dist/CERAVIS-<version>.tar` (+ `.sha256`) on the owner's PC; passphrase in
  `~/.ceravis/CERAVIS-<version>.passphrase` (by phone, never with the link). Hosted on Dropbox
  (`dl=1` / `dl.dropboxusercontent.com`), never Google Drive. On a device, new or installed (1.x
  or 2.x): `curl -fL -o CERAVIS.tar "<link>"`, check `sha256sum`, then
  `tar -xf CERAVIS.tar && sudo bash CERAVIS/install.sh`.
- **App server:** every release and device = pilot (`https://pilot.ceravishealth.in/ch`); only the
  bench (a clone) uses app. install/update remove a `ceravis.service.d` drop-in line that points
  elsewhere (`lib.sh release_app_server`).
- **One release on disk:** once the new release is healthy, install/update remove every other
  release — code, virtualenv, AI models (a 1.x release's ReID/face models too) — `lib.sh
  prune_releases`; not healthy = nothing removed. Engines already on the device are reused by
  fingerprint, never built twice.
- **Swap on every device:** NVIDIA's zram + a 16 GB file on the NVMe (less on a short disk, never
  under 10 GB, 20 GB kept free) — `setup/tune_swap.sh`, run by tune_os, install and update.
- **Central agent:** never installed twice — a device with `ceravis-agent` is skipped
  (`install_central_agent.sh`). `CENTRAL_AGENT_CMD` carries a ONE-TIME central key: a device that
  has no agent yet needs a fresh key from devops in the secrets file before its package is built.
- **edge_id:** the central agent may change it at any time (owner, 2026-12-14 — the 12-11 "final"
  lock is gone): its identity always wins; no update or install changes it on its own.
- **SSH:** packages ship no keys (`--no-ssh-keys`): SSH on each device stays as it is. Planned:
  team keys issued from the AWS VM (owner's DOCS plan), not one person's key.
- **Recordings are H.264 on every camera, never H.265** (owner 2026-12-10).
- **Kept local, not on GitHub:** the 1G AI-reader commit `9a9e258` (branch
  `backup/local-1F-1G-2026-12-02`), left out by the owner.

## System problems stay on the device (owner, 2026-12-14)

A camera with no picture, a blank / covered picture, or a stopped AI
(`rules/system_rule.py`, 1E) is never an alert, a snapshot or any message to
the app server or the carer. Each problem and its end is written to the
service log and `<data>/logs/system.jsonl` (`GET /api/v1/logs/system`, the
bench monitor's System card). No setting sends them; the rule is removed with
its `system_alerts_enabled` / `system_blind_secs` settings on request.

## Console sign-in (owner, 2026-12-14)

- Every page and every API call needs the console sign-in (`api/auth.py`):
  only `login.html` and `welcome.html` are public. One sign-in at a time — a
  new one signs every other browser out. Every device signs out after 15 idle
  minutes and 12 hours at most; the bench ALONE sets 12 hours idle in its
  drop-in (`/etc/systemd/system/ceravis.service.d/bench.conf`:
  `Environment=UI_SESSION_IDLE_MINUTES=720`), never jetson.env, never a release.
- One care recipient per device: while account.json holds one, another email
  is refused ("remove them first"). The app server also refuses to send a code
  for a new email to an assigned device, unless it is the same user whose
  email changed (it checks by deviceId); then the edge signs them in once
  userDetails names the same person and account.json takes the new email.
- Setup is shown only while a new care recipient's setup is open: their first
  sign-in writes `setupDone: false` to account.json, the wizard's Finish
  (`POST /api/v1/account/setup-done`) sets it true; after that the menu hides
  Setup and `setup.html` opens the Live Wall. The care recipient's details and
  "Remove care recipient" are in the header's profile menu (initials, top
  right) on every page. A removal erases account.json: Setup returns for the
  next one. An account without the mark counts as set up.
- The bench's own consoles (`edge/static/ui-testing/`: monitor, recordings)
  are NOT in git (ignored) and never in a release: they live on the bench only,
  behind the same sign-in. A `dev_update.sh` pull leaves them alone.

## Working rules (from the owner — always)

- **No attribution, ever,** in commit messages, tag messages or pull request
  descriptions: no `Co-Authored-By:`, no `Claude-Session:`, no "Generated with
  Claude Code", no tool or co-author credit. This overrides any default.
- **One work branch per change.** Start it from the latest `dev_ceravis2.0`
  (a fix for a 1.1 device: from `dev_ceravis1.1`, only when the owner asks).
  Merge into that branch (fast-forward) only when it works and the tests pass;
  then delete the work branch. Prefer keeping work branches local: the
  cloud session's git gateway refuses `git push --delete`, so a pushed work
  branch must be deleted by hand in the GitHub UI.
- **Never change `prod_ceravis2.0`** unless the owner asks for that change.
- **Never print a secret value** (CERAVIS API key, enrollment key, device key,
  frp token, master key, passwords), not even in logs or examples.
- Keep this repository and the FMS repository (`ceravis-FMS`) separate.
- **`docs/` is local only** (owner, 2026-11-30): never committed, on any
  branch (`.gitignore`). Keep it to a few current files; the living plan is
  `docs/plan-audit-log-2026-11-30.md` — update it whenever the plan changes.
- Change only what the task needs; do not disturb other features.

## Branches (decided 2026-11-28)

Four branches live on GitHub. A work branch stays local and is deleted once
merged.

| Branch | Line | Role |
|---|---|---|
| `dev_ceravis2.0` | 2.0 | development: every new change is made and tested here first. Everyone is "a person": no ReID, no face recognition, no enrolment, no fleet agent |
| `bench_ceravis2.0` | 2.0 | what the bench device runs (`bash setup/dev_update.sh` in `~/ceravis`); fast-forwarded from `dev_ceravis2.0` once a change is tested |
| `prod_ceravis2.0` | 2.0 | production: releases are built from it (`make_release.sh --from prod_ceravis2.0`) for `prodtest` and clients; promoted from `dev_ceravis2.0` (`setup/promote_to_prod.sh`) only when the owner asks. GitHub's default branch: the repository is public, so what anyone clones by default is production code. Until the first 2.0 promotion it still holds 1.5.0 (tag `v1.5.0`) |
| `dev_ceravis1.1` | 1.1 | everything 1.1 had: ReID + face recognition (colour cameras only: an infrared camera recognises nobody, and anyone's fall, no-motion and movement there are reported — owner, 2026-11-29), the fleet agent (off) and all the security work. Frozen: only an urgent fix for a 1.1 device, when the owner asks. A 1.1 package is built straight from it: `make_release.sh --from dev_ceravis1.1` |

Tags: `v1.5.0` (the last 1.1 release: ReID + face, no fleet agent), the older
`v1.1`. Retired 2026-11-28 and never re-created: `dev1_ceravis1.1`,
`prod_ceravis1.1`, `fleet_agent_ceravis1.1`, `bench_ceravis1.1`,
`security_ceravis1.1` (all contained in `dev_ceravis1.1`).

The flow: work branch → `dev_ceravis2.0` → (tested) → `bench_ceravis2.0` →
bench device; (owner asks) → `prod_ceravis2.0` → release package →
`prodtest` / clients. A 1.1 device gets a package built from `dev_ceravis1.1`.
A small fix for an installed client can go out as a patch of a few files
(`setup/patch_device.sh`, pinned FROM/TO commits) instead of a full release.
`CHANGELOG.md` lists what each version holds; every 2.0 commit subject starts
with its phase code (`P0: …`, `1G: …`). On `dev_ceravis1.1`,
`setup/dev_update.sh` and its test still name the retired `bench_ceravis1.1`,
and `setup/promote_to_prod.sh` has no 1.1 production branch to promote to:
neither is used on that line.

## Everyone is "a person" (2.0, decided 2026-11-28)

The client's requirement: a fall by ANYONE on ANY camera alerts. So 2.0
recognises nobody — no ReID, no face, no enrolment (all kept on
`dev_ceravis1.1`) — and every rule covers everyone it sees:

- falls and no-motion: everyone, each person on their own clock; both alert;
- a fall has four ways in, one machine, one alert per fall — sensitivity
  first (owner, 2026-11-29): (a) a level body whose hips came down; (b) the
  HEAD BELOW THE HIPS for 2 s, once seen upright (bending to the floor,
  kneeling head down, crawling — a quick pick-up under 2 s is not); (c) the
  HIPS AT FLOOR HEIGHT, 1.3 torso lengths under the person's own recent
  standing hip height there, for 1 s (a slow collapse, a slide down a wall,
  a fall toward or away from the camera — and sitting on the floor on
  purpose, which looks the same); (d) SEATED and slumped 60°+ (head onto a
  desk or a table) for 5 s;
- a fall in a rest place (bed, couch, sofa, recliner) is "lying down" (a
  warning snapshot) only at bed height — hips under one torso length below the
  person's own standing hip height, and not still falling; on the floor or
  when unknown, a fall alert; "lying down" exists only in a rest zone
  (owner, 2026-11-29);
- pose runs on each person's own padded crop when the camera frame is big
  (1920 px or more: the 4K and 1440p cameras) — the close-up 1.1 gave only
  the locked care recipient; a 1280x720 frame is posed whole;
- sit / stand / walk and the no-transition snapshot: only while exactly ONE
  person is seen (with several, whose posture changed cannot be told apart);
- "person moving" (owner, 2026-11-30): only while TWO OR MORE people are in
  view, only for a posture change (standing, sitting, walking, lying) held
  3 s — never a hand movement — and the whole home in ONE alert, its photo
  from the busiest room ("2 people moving in Lounge · 1 moving in Living
  Room"), at most one a minute overall;
- the AI runs only while a care recipient is signed in on the DEVICE (its
  account, kept until the recipient is removed — a browser's sign-in or its
  15-minute idle sign-out changes nothing) AND the AI switch on the AI monitor
  page is on (`common/ai_switch.py`): with nobody assigned the app server
  accepts nothing (owner, 2026-11-29 — replaces review AI-45). Switched off,
  the AI stops (tracking, pose — only inside fresh boxes — and every rule),
  never the recordings: they keep following people, the person detector
  running for the recorder alone (owner, 2026-11-30 — b325127's "every camera
  records continuously" was a misreading, undone). With nobody signed in
  nothing is detected and nothing recorded;
- recordings are each camera's LIVE path, always H.264, never H.265 (owner,
  2026-12-10, replacing 11-30's "best stream"): the living-room C260 records its
  720p H.264 view (its 4K H.265 feeds the AI only), the lounge C220 its 1440p
  H.264 (`record_source_name` = `stream_path`);
- there is no floor zone and no furniture height reference (owner,
  2026-12-18): a polygon drawn on the picture is not the floor plane, and a
  head outside it only ever switched a fall off. A fall is judged from the
  person's own body (the four ways above); a zone named "… floor" is an
  ordinary area (named last when another zone holds the person), never a rest
  place. Learning the floor from where people stand may come later;
- a zone is ignored only when the installer switches on "Ignore this zone", and
  it drops only a person drawn inside it (`ignore_zone_min_inside`: 100%,
  the whole box; owner, 2026-11-30) — someone standing in front of a mirror or a TV is kept (owner,
  2026-11-29); a name only suggests ignoring;
- room / area moves: everyone, also with several
  people (a room move is read from timing, `room_transition_max_gap_secs`, and
  claimed only when its origin room is certain: one origin room, a handover in
  the same tick at most, never a camera going blind; no two cameras may see the
  same spot — owner, 2026-11-29);
- texts never name or label anyone: "· N other people in view";
- frame rate: two levels only — nobody there / someone there — never changed
  during an event.

Identity may come back one day only as an opt-in LABEL that never removes,
delays or downgrades an alert — never as a gate.

The YOLO26 detection and pose models: the Ultralytics team approved their use
(owner, 2026-11-29) — the licence question (review AI-15, plan 4A) is closed.

## Devices

| Name | What it is |
|---|---|
| `bench` | dev Jetson, a git clone in `~/ceravis` on `bench_ceravis2.0`, updated with `bash setup/dev_update.sh` (code) or `bash setup/upgrade.sh` (full) |
| `client1` | a client device installed from a release |
| `prodtest` | production test device, installed from a release (2026-11-28: the devops team reinstalled it themselves; check what it runs before changing it) |

Hardware: Jetson Orin Nano, JetPack 6 (L4T R36), Python 3.10, systemd 249.

## Updating a device (decided 2026-11-16)

No update ever changes an edge_id: the credential `/etc/ceravis/credstore/edge_id`
survives install, update and upgrade (only `seal.sh` removes it). Pick the
lightest path that carries the change:

| Device | Change | Command |
|---|---|---|
| bench (a clone) | code only — the usual case | `bash setup/dev_update.sh` — updates `bench_ceravis2.0` only (on any other branch it does nothing), pulls, restarts ceravis only if its Python changed; never touches the edge_id, keys, units, apt or engines (`--dry-run` first to see) |
| bench (a clone) | units, setup, dependencies, models | `bash setup/upgrade.sh` — the full re-setup (apt, engines, keys asked if missing, units, the edge_id hand-over; removes a leftover fleet agent) |
| client / prodtest (a release) | a few files | `setup/patch_device.sh` (pinned FROM/TO commits) |
| client / prodtest (a release) | a new release | `setup/update.sh` (switches with rollback) |

Pages under `edge/static` need no restart at all (served from disk).

## Layout

- `edge/` the FastAPI edge app (`ceravis.service`).
- `setup/` installers: `install.sh` (a release), `setup.sh` (a dev clone),
  `update.sh` (switch release, with rollback), `upgrade.sh` (dev clone pull),
  `make_release.sh --from <branch>`, `send_to_device.sh`, `seal.sh` (golden
  image).
- Layout file `/etc/ceravis/layout.env`. A release runs from
  `/opt/ceravis/current` as `ceravis-svc`, data in `/var/lib/ceravis`.
- Secrets: root-only files in `/etc/ceravis/credstore/`, given to the app with
  systemd `LoadCredential`.
- `/etc/ceravis/versions.json`: what is installed (release, mediamtx,
  frpc, python, L4T), written by every installer (`setup/record_versions.sh`).

## Fleet / edge_id (decided)

- **Our fleet agent is REMOVED** (owner, 2026-11-23; it was off since
  2026-11-19): `edge/fleet/` (enroll + heartbeat), `setup/install_fleet_agent.sh`,
  its unit, its `FLEET_AGENT_ENABLED` switch and its tests are gone. Another agent
  comes from the devops team. On a device, `setup.sh`, `upgrade.sh`, `install.sh`,
  `update.sh` and `seal.sh` remove a leftover one (`lib.sh` `remove_fleet_agent`:
  unit, sudoers rule, the FMS enrollment key in `/etc/ceravis-fleet-agent`); its
  identity (`/var/lib/ceravis-fleet-agent/identity.json`) stays, because the edge_id
  came from it. A rollback (`update.sh`) does not bring the agent back.
- **The edge_id** is the root-only credential `/etc/ceravis/credstore/edge_id`,
  handed to the app by `setup/sync_edge_id.sh` (`lib.sh` `setup_edge_id` installs
  its `ceravis-edge-id` units; it runs at every boot before ceravis). A device
  keeps the edge_id it has; `sync_edge_id.sh` never clears one. Never read it from
  `account.json`; never hash it (it is a routing address used in plain form in
  URLs and frpc). `--migrate` still carries an old home's app-server edge_id over
  once. The devops agent should deliver a new edge_id the same way (write the
  credential, or run `sync_edge_id.sh`).
- **The central server's agent may change the edge_id at any time** (owner,
  2026-12-14; replaces the 12-11 "final" rule): every new identity it writes is
  handed over by the `ceravis-edge-id` units, which stay on (`lib.sh`
  `edge_id_watch` also removes 2.0.0's `edge_id.settled` mark).
- The agent, its installer, unit and tests, and the Java FMS's enroll and
  heartbeat protocols (`docs/fleet-enrollment-api.md`,
  `docs/fleet-heartbeat-api.md`) are kept on `dev_ceravis1.1` only (switched
  off there); nothing on the 2.0 branches implements them. `GET
  /api/v1/system/health` (loopback) remains, for a device agent to read.
- Device logs: `<data>/logs/incoming.jsonl` (one writer, `edge/common/logbook.py`,
  one rotation rule) and the app logs in the data folder; every file and field is
  in **`edge/LOGS.md`** (it ships with releases; `docs/` does not). The wire and
  talk-back logs (personal data) never leave the device.

## Every app-server call is signed (decided 2026-11-19, all calls 2026-11-20)

- **No call carries an API key.** Every request is signed
  (`edge/integration/ceravis_api.py`, "Signed calls") with two headers only:
  `X-Ceravis-Timestamp` (Unix seconds, three decimals) and
  `X-Ceravis-Signature` = Base64(HMAC-SHA256(key, timestamp "\n"
  sha256hex(payload))). No device header (the Java app refuses one): every
  body names the device by `deviceId` (saveSnapshot, saveSnapshotVideo: a form
  field); the server finds a verifyOtp's open code by its signature alone. The
  server signs its reply the same way over the request's timestamp and the
  reply's exact bytes;
  a 2xx reply is acted on only when its signature matches.
- Payload = the body exactly as sent; verifyOtp sends no body (payload = the
  code); saveSnapshot and saveSnapshotVideo (multipart) sign a manifest: 8
  lines `name=sha256hex` in the order deviceId, patientId, text, cameraNumber,
  alertId, category, image, video (empty after `=` when absent), joined by "\n".
- **A fall's clip goes by `saveSnapshotVideo`, never by saveSnapshot** (owner,
  2026-12-14): saveSnapshot = the still + annotation, at once; the clip follows
  once recorded, by its own call with the same fields and alertId, the clip as
  the `video` part and no image. Falls only (no-motion has no clip). The clip
  counts as delivered only on code 1: pilot answered 200 code 7 "No static
  resource" on 2026-12-14 and still on 12-22 (its proxy also refuses 3 MB: 413),
  so clips stay queued there in their own outbox lane, holding back nothing else
  (6eb455d) — released anyway in 1.2.0.2 (owner, 2026-12-22). The clip = the whole recorded pieces holding 15 s
  before + 15 s after the fall (never cut: about 30-45 s), sent as soon as
  that footage is on disk. A clip's answer is awaited 45 s
  (`ceravis_api_clip_timeout_secs`, owner 2026-12-14), every other call 20 s.
- **The key rule:** the app server sends a `randomId` only to a NEW or
  UNASSIGNED device; it makes the next key K' = hex(HMAC-SHA256(current key,
  randomId)) — current key = the device key in `<data>/edge_api.key` (0600),
  or the API key before the first sign-in. K' is held in memory, signs that
  sign-in's verifyOtp, and replaces the device key only once verifyOtp
  confirms the code. A device assigned to the signing-in user gets no
  randomId and keeps its key. So the API key signs only a device's very first
  sendOtp, and the key is renewed after each unassign.
- **The edge enforces it** (owner, 2026-11-29): a randomId is taken only for
  a NEW care recipient — the first sign-in, or a sign-in after the care
  recipient was removed — or by a device with no key yet. While account.json
  holds a care recipient, every sign-in (or removal code) keeps the device key:
  a randomId sent then anyway is ignored and logged, and the code is checked
  with the key the device has (`ceravis_api.send_otp(assigned_here=…)`). So a
  server that renews without keeping the new key (2026-11-28) can no longer
  strand a device; such a server refuses that sign-in instead.
- Live app server (verified 2026-11-20 with the edge's own code): window
  ±60 s; replays refused; another user's sendOtp on an assigned device →
  "Device is assigned to another user. Unassign it first" (no code sent);
  unassign twice → "Device is not assigned"; userDetails on an unassigned
  device → "Device is not assigned. Sign in first"; an old key after renewal → 401.
- **The data calls are not checked by the app server yet** (no key, no
  signature needed — a Java-side fix), and their replies are unsigned:
  `CERAVIS_API_REQUIRE_SIGNED_REPLIES=false` (jetson.env) lets the edge use an
  UNSIGNED data reply; a mismatching signature is always refused; sign-in
  replies are always checked. Set it true once Java signs data replies.
- The edge corrects its clock from a reply's `Date` header and signs a call
  refused for it again, once.
- Sign-in and removal codes are limited on the device (`account_routes.CodeLimits`):
  per email 1 code / 30 s and 5 / 15 min, 5 wrong codes / 15 min; 30 wrong / 15 min
  device-wide. Refusals never name the edge_id (`control_auth.EDGE_ID_MISMATCH`);
  MediaMTX RTSP listens on 127.0.0.1 only.
- **The edge knows the patient by nothing but its own deviceId** (owner,
  2026-11-23; Java side live the same day). No call sends a user id
  (`userId` / `patientUserId` / `patientId`) or an `edgeId`: the app server
  finds the patient from the device's assignment (set at verifyOtp, cleared by
  unassignDevice). saveSnapshot's manifest keeps its 8 lines; the `patientId`
  line is simply empty. account.json keeps email, names, gender, role, tier —
  never `ceravisUserId` or `deviceToken`; the wire log withholds them. The one
  care recipient's local key is `account_config.RECIPIENT_ID` (`recipients/
  recipient/`); `migrate_legacy_account()` converts an older device once at
  start. The screens show the device_id, never a user id or the edge_id (the
  edge_id is still used for routing: live paths, frpc). A different care
  recipient is recognised by email, and refused while one is held. Java still to do: drop `ceravisUserId` and
  `deviceToken` from the verifyOtp / userDetails replies and the ids from its
  request objects; later remove the old X-API-Key path.
- **Removing the care recipient** (the header's profile menu, or Setup's
  button while it is open): sendOtp to their email → verifyOtp → the device's
  cameras deleted from them on the app server (`PUT /v1/ai/cameras/delete
  {room}`, one per room, owner 2026-12-14 — while still assigned, so the next
  care recipient can be given them) → `POST /v1/ai/unassignDevice {email,
  deviceId}` → the account leaves, every browser is signed out, the service
  restarts and erases their data; their logs move to
  `<data>/logs/earlier_recipients/<when>/`. Nothing changes unless the code,
  the camera deletes AND the unassign succeed (a camera the server refuses —
  it never had it — counts as gone; a server not reached stops it and the
  cameras already deleted are sent back with saveCamera). On the device the
  key, cameras and fleet enrollment stay; the next care recipient's Setup sends
  the cameras again; `seal.sh` removes the key.
- A device signed in before signing existed has no `edge_api.key`: it must
  sign in once (with the API key) before its uploads go out (they stay queued;
  `/system/status` says so).
- **The old public API key is retired** (2026-11-19; the Java team issued a new
  one).
  - `settings.py` has no default key any more.
  - The old key is known only by its SHA-256 (`_REVOKED_API_KEYS_SHA256`), and
    `/system/status` names it.
  - The new key lives only in the device credstore and, on the release PC, in
    `~/.ceravis/ceravis-secrets.env` (release packages).
  - On a device: `bash setup/install_api_key.sh --replace` (hidden prompt or
    stdin, restarts ceravis).
- Fixed known answers and a reference server: `tests/test_login_otp.py`
  sections 6–8 (sign-in, renewal, removal) and `tests/test_signed_calls.py`
  (every data call, the manifest, the clock).

## Access tokens for the cloud's actions (3A, 2026-12-02)

- The edge_id is an ADDRESS (it is in every live link), so live video,
  recordings and snapshots, PTZ, camera control and talk-back also take an
  ACCESS TOKEN: one check, `api/control_auth.authorize(scope, action, edge_id,
  camera)` — the edge_id match first, then the token. Live video: MediaMTX's
  auth hook (`authMethod: http` → `POST /api/v1/media/auth`, reachable from the
  device itself only; RTSP and MediaMTX's API are the device's own and pass),
  `control_auth.media_decision`.
- The token: a JWT, HS256, key = HMAC-SHA256(device key, "ceravis-access-v1")
  (32 bytes) — the app server already holds every device's key, so nothing is
  fetched and nothing is called back. Claims: `aud` = deviceId, `act` = live |
  playback | timeline | snapshot | ptz | control | talk | talk-setup (one or a
  list), `cam` optional, `iat`, `exp` (≤ 15 min; timeline, snapshot, control,
  ptz, playback ≤ 1 min; talk ≤ 2 min), `jti` (used once by live, talk,
  timeline, snapshot, control and playback), `sub`. Carried as
  `Authorization: Bearer`, or `?access_token=` (a WebSocket; a recordings
  playlist). A refusal is one fixed 401 sentence.
- The app server's **stream token** (owner, 2026-12-04; what it issues today)
  is accepted too: `part1.part2`, part1 = base64url(payload JSON), part2 =
  hex(HMAC-SHA256(device key as its 64-character text, part1 as sent)) — no
  header, no derived key. Same payload, same checks (`_stream_claims` beside
  `_jwt_claims`, then one claim check).
- **`exp` is the token's life, not the stream's** (owner, 2026-12-04, 3A
  Phase 2): a token is good until its `exp` and never from that second on (no
  grace; the device's clock is the app server's; only an `iat` up to 60 s
  ahead is forgiven). A live token starts ONE stream (`jti` used once, checked
  at MediaMTX's hook); the stream it started plays on past `exp`. So every
  start and reconnect needs a fresh token, sent as `Authorization: Bearer` —
  the device's own console asks `POST /api/v1/media/token` (one minute) right
  before each start.
- **Live video takes a token, always, on every device** (owner, 2026-12-04):
  no token, no live link, whatever `ACCESS_TOKENS` says. Live is WebRTC (WHEP)
  only: MediaMTX serves no HLS (`hls: no`) — it would ask the edge about every
  HLS request, and a live token starts ONE stream. The device's own signed-in
  console gets a one-minute, one-start token (`POST /api/v1/media/token`); a
  console that is not signed in asks for no live video.
- The bench's trusted laptop (`LIVE_TRUSTED_MACS`, 2026-12-10) is REMOVED
  (owner, 2026-12-14): live video needs the console's sign-in on every device.
  The 8443 console reaches a plain-HTTP MediaMTX through
  `POST /api/v1/media/whep/…` (own network only; MediaMTX checks the token).
- **Who watched** (owner, 2026-12-07): every viewer MediaMTX asks about is
  written to `<data>/logs/viewers.jsonl` (`livestream/viewers.py`): the
  token's `sub`, the room, start and end, network, how it ended; every
  refusal with its reason. Personal data: on the device only, set apart on a
  care recipient's removal. The video server's log in plain words is
  `livestream/mediamtx_log_plain.py` (it only reads `mediamtx.log`, which is
  rotated past 5 MB to `.1`/`.2`, never deleted). Test:
  `tests/test_live_viewers.py`.
- **Talk-back takes a token, always, on every device** (owner, 2026-12-07):
  the `talk` action — the talk socket, the talk camera list and health — is
  let in by a valid talk token (≤ 2 min, `jti` used once by the socket, `cam`
  = the room) or the device's own signed-in console, never the edge_id alone,
  whatever `ACCESS_TOKENS` says (`control_auth.ALWAYS_TOKEN`). The token is
  checked once, at the socket's start; the open socket keeps the room 5 s
  after speech (`TALKBACK_FLOOR_HOLD_SECS`) and closes after 60 s without
  speech (`IDLE_CLOSE_SECS`): a reconnect takes a new token. The socket
  refuses with an error frame `code: "token"` and close 4401; the reason
  and what the token asked for (act, cam, sub — nothing else) are on the
  device only: the log line and the talk log's `access` (2026-12-08). The
  token itself is in no log (uvicorn's lines: `access_token=(hidden)`); the
  talk log keeps the edge_id as its last 6 characters. Reasons by name:
  `repeat refused (this token was used already)`, `expired (past its exp)`.
  `talk-setup` (the camera password, checks, the talk log) stays on
  `ACCESS_TOKENS`.
- **PTZ takes a token, always, on every device** (owner, 2026-12-07):
  `POST /api/v1/cameras/ptz` (move and revert) needs a valid `ptz` token for
  that camera (≤ 1 min, reusable until `exp` — one a minute, not one per press) or
  the device's own signed-in console, whatever `ACCESS_TOKENS` says
  (`ALWAYS_TOKEN`). Refused: 401 `access token required` / `access token not
  valid`, logged on the PTZ log. The LAN setup pad (`/cameras/{id}/ptz`, behind
  the console sign-in) is unchanged.
- **The timeline, the snapshot and camera control take a token, always, ONE
  call per token** (owner, 2026-12-07): `GET /recordings/timeline` and
  `/recordings/{cam}/timeline` (`act` timeline), `GET /recordings/{cam}/snapshot`
  now or at `ts` (`act` snapshot), `POST /cameras/control` (`act` control):
  ≤ 1 min, `jti` used once, or the device's own signed-in console, whatever
  `ACCESS_TOKENS` says (`ALWAYS_TOKEN`). **Only the snapshot's answer is
  signed** (`control_auth.signed_reply`; not the timeline's, not camera
  control's — an action, answered at once; owner 2026-12-07/08):
  `X-Ceravis-Signature` = Base64(HMAC-SHA256(device key as its text,
  Base64(the body byte for byte + the token's `iat` in decimal digits))) — the
  `iat` inside the request's token only, never a request header
  (`X-Ceravis-Timestamp` is not read) nor the clock (owner, 2026-12-08) — on
  every answer after the token was accepted (the 200, and a 400 / 404 / 503
  from the work), never on a refusal, never to the console (no token). The
  bench's own consoles need the console sign-in for them, as for live video.
- **Recorded video takes a ticket, always, and plays in a SESSION** (owner,
  2026-12-09; `recording/playback_sessions.py`): `GET /recordings/{cam}/
  playback.m3u8` with a `playback` token for that camera (≤ 1 min, `jti` used
  once — a "ticket") or the device's own signed-in console, whatever
  `ACCESS_TOKENS` says, opens ONE session and answers a one-line HLS pointer
  playlist (`#EXT-X-STREAM-INF:BANDWIDTH=<peak>` + `session/<key>/
  playback.m3u8`). The key (32 random bytes, in the PATH, so AVPlayer and
  Safari carry it on every relative link by themselves) opens that camera's
  playlist (`…/session/<key>/playback.m3u8`, ETag/304) and pieces
  (`…/session/<key>/segment/<file>`) only — no link carries the edge_id or a
  token. A session ends after 5 minutes unused, 4 hours at most, or a restart
  (memory only; 32 open at most, the longest unused closes); then 401 and the
  app asks the app server for a fresh ticket. The old edge_id-only
  `/{cam}/segment/{file}` is gone. Who watched: `<data>/logs/playback.jsonl`
  (personal data: device only, set apart on a care recipient's removal); the
  key is in no log (`hide_key`). The UI plays the edge's link itself — no
  backend fetch, no `blob:` rewriting. Test: `tests/test_playback_sessions.py`.
- `ACCESS_TOKENS` (jetson.env), every OTHER action (the recording status list,
  its own action `status`; talk-back setup): off | optional (default) |
  required. optional = a sent token must be valid, none still works the old
  way; every way in is counted in `/api/v1/system/health` "access". Switch to
  required only when those numbers show every app sends tokens. The device's
  own signed-in console counts as signed in. Test: `tests/test_access_tokens.py`.

## Production 2.0 — the fleet's secrets (4G, owner 2026-12-10)

- `ceravis-secrets.env` (PC: `~/.ceravis/`) also takes `CAMERA_USERNAME`,
  `CAMERA_PASSWORD`, `TAPO_PASSWORD`, `FMS_HMAC_SECRET`, `CENTRAL_AGENT_CMD`;
  each goes into its own root-only credential. The first four reach the app as
  settings of the same name; the command does not.
- Cameras (Setup step 2 and the Cameras page; owner, 2026-12-18): the scan
  signs in to every camera on the device's hotspot with the device's camera
  login (`api/discovery_routes.py`): a green dot is connected; added ones are
  locked; a connected one is picked, previewed (a still every 2.5 s) and saved
  with its room ("Save"). No login, stream address or ONVIF address ever
  reaches a browser — not in the scan, the preview or the camera list
  (`GET /api/v1/cameras` strips them); preview and save take only a camera the
  last scan connected (by IP). No screen asks for a camera login, a stream URL
  or a TP-Link password. Talk-back always uses `TAPO_PASSWORD`: it replaces a
  password typed on an older screen (`credentials.use_device_password`); the
  browser routes that set one are gone (`tools.talkback` remains for support).
- The central FMS's live token: the two-part stream token sealed with
  `FMS_HMAC_SECRET` (the FMS's cs.hmac-secret), `sub` "central-fms", opens LIVE
  only. The FMS's Python snippet: `C:\Users\bhuva\OneDrive\Desktop\DOCS\fms_live_token.py`.
- `setup/install_central_agent.sh` runs the FMS's install command once per
  command, as root, at the end of the install (`--status`, `--force`).
- The passphrase of an encrypted delivery is asked on one whiptail screen,
  before the install starts. The install ends with every service's state.
- `CLAUDE.md` is export-ignore: never in a release or on `prod_ceravis2.0`.

## Tests

```bash
python tests/run_all.py          # every test; CI runs the same (Python 3.10)
```

Known failures not caused by recent work: none on 2026-11-28 (the "charmap"
decode messages `test_installer.py` prints are noise); on a machine up for only
a few minutes, `test_outbox.py`,
`test_recording_precision.py` and `test_camera_health_alarms.py` (they assume
host uptime).
