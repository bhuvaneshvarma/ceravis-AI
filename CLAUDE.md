# CERAVIS edge — notes for every session

Read this first. It records decisions already made, so they are not argued
again or undone.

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

## Devices

| Name | What it is |
|---|---|
| `bench` | dev Jetson, a git clone in `~/ceravis` on `bench_ceravis2.0`, updated with `bash setup/dev_update.sh` (code) or `bash setup/upgrade.sh` (full) |
| `client1` | a client device installed from a release |
| `prodtest` | production test device, installed from a release (2026-11-28: the devops team reinstalled it themselves; check what it runs before changing it) |

Hardware: Jetson Orin Nano, JetPack 6 (L4T R36), Python 3.10, systemd 249.

## Updating a device (decided 2026-11-16)

No update ever enrolls again or changes an edge_id: an enrolled device keeps
`/var/lib/ceravis-fleet-agent/identity.json`, and the agent never enrolls by
itself. Pick the lightest path that carries the change:

| Device | Change | Command |
|---|---|---|
| bench (a clone) | code only — the usual case | `bash setup/dev_update.sh` — updates `bench_ceravis1.1` only (on any other branch it does nothing), pulls, restarts ceravis only if its Python changed; never touches the fleet side, keys, units, apt or engines (`--dry-run` first to see) |
| bench (a clone) | units, setup, dependencies, models | `bash setup/upgrade.sh` — the full re-setup (apt, engines, keys asked if missing, units, agent re-installed) |
| client / prodtest (a release) | a few files | `setup/patch_device.sh` (pinned FROM/TO commits) |
| client / prodtest (a release) | a new release | `setup/update.sh` (switches with rollback) |

Pages under `edge/static` need no restart at all (served from disk); the fleet
agent restarts itself when its own code changes.

## Layout

- `edge/` the FastAPI edge app (`ceravis.service`); `edge/fleet/` the fleet
  agent (`ceravis-fleet-agent.service`, stdlib only). The agent's source of
  truth is **this** repo now (`edge/fleet/VENDORED` holds its file hashes:
  refresh them when you change the agent).
- `setup/` installers: `install.sh` (a release), `setup.sh` (a dev clone),
  `update.sh` (switch release, with rollback), `upgrade.sh` (dev clone pull),
  `make_release.sh --from <branch>`, `send_to_device.sh`, `seal.sh` (golden
  image).
- Layout file `/etc/ceravis/layout.env`. A release runs from
  `/opt/ceravis/current` as `ceravis-svc`, data in `/var/lib/ceravis`.
- Secrets: root-only files in `/etc/ceravis/credstore/`, given to the app with
  systemd `LoadCredential`.
- `/etc/ceravis/versions.json`: what is installed (release, agent, mediamtx,
  frpc, python, L4T), written by every installer (`setup/record_versions.sh`).

## Fleet / edge_id (decided)

- **The fleet agent is OFF for now** (owner, 2026-11-19; `security_ceravis1.1` and
  `bench_ceravis1.1`): `FLEET_AGENT_ENABLED=false` in `jetson.env`.
  `setup/install_fleet_agent.sh` (so `setup.sh`, `upgrade.sh`, `install.sh`) and
  `setup/update.sh` never install or start it. On a device that has it, they
  stop it and remove its unit (`lib.sh` `fleet_agent_off`). Kept: its identity,
  the credstore `edge_id` and the edge_id hand-over units, so the device keeps
  the edge_id it was issued for everything. While it is off:
  - no heartbeat reaches the FMS;
  - `logs/health.jsonl`, `events.jsonl` and `fleet.jsonl` stop growing;
  - the setup page doesn't ask for the agent.

  To turn it back on, set it to `true` and run `bash setup/install_fleet_agent.sh`.
- The **edge_id comes only from the FMS** (Java), at enrollment during install.
  It is stored as the credential `/etc/ceravis/credstore/edge_id`
  (`setup/sync_edge_id.sh`). Never read it from `account.json`; never hash it
  (it is a routing address used in plain form in URLs and frpc).
- The enroll API is final and documented in **`docs/fleet-enrollment-api.md`**
  — the single source of truth (4 signed lines, no fingerprint, no nonce, no
  `legacy_edge_id`, the Java FMS's final reply shape, test vector).
- Nothing from `account.json` is sent to the FMS. A home installed before the
  FMS routes on its old (app-server) edge_id only until it enrolls; then the
  FMS issues a new one and the device switches to it by itself (identity.json
  → `ceravis-edge-id.path` → `sync_edge_id.sh` → restart → frpc re-keyed,
  MediaMTX paths, status beat to the app server).
- The heartbeat (`POST /v1/device/heartbeat`) is signed exactly like the enroll
  call plus the nonce after the timestamp — `POST`, path, timestamp, nonce,
  sha256 of the raw body — with the per-device **heartbeat key** =
  hex(HMAC-SHA256(fleet enrollment key, the enroll reply's `secret`)): the
  Java FMS's `secret_hash` (owner + Java decision 2026-11-13). The device keeps
  only the heartbeat key in `identity.json`, never the secret (an older identity
  is upgraded once). The reply is signed over RESPONSE, timestamp, nonce, sha256
  with the same key. It is specified in **`docs/fleet-heartbeat-api.md`** (version 2, agent 0.8.0): body =
  `{status, results}`; `status` = `state`, `warning_count`, `hardware`,
  `network`, `setup` (care recipient assigned / enrolled, cameras added),
  `services` (16: `edge_application`, `mediamtx`,
  `ai_detection`, `cloud_connection`, `frpc`, `edge_hotspot` …),
  `cameras` (with `wifi_signal_dbm`). ONE state vocabulary everywhere:
  `operational` / `degraded` / `outage` / `disabled` / `unknown`; every part has
  `warnings` (empty = fine). It is a SHORT summary (~2 KB): the agent measures
  every part each minute (`fms_agent/health.py`: hardware + systemd; the app
  reports the rest from `GET /api/v1/system/health`, built from the SAME warning
  rules as `/api/v1/system/status`, whose output must not change) and keeps the
  full detail on the device. The Java side built it 2026-11-13 (`aebb3e4`) and
  fixed it the same day: one device per device_id with a stable edge_id
  (`99c09a7`), the reply signed over the nonce and the request checked against
  the fixed path (`4223e35`). Verified on the bench 2026-11-13 18:25 IST: a
  heartbeat every 60 s, accepted both ways.
- **The agent NEVER enrolls again by itself** (bench flood 2026-11-13,
  16:20–16:27: heartbeat 401 → enroll → 1 s → 401 …, 201 new edge_ids, app
  restarted until systemd's start limit; the old agent's 401 path crashed and so
  hid the loop until the heartbeat-v2 rewrite fixed that crash). A refused or
  failed check-in is logged (journal, `events.jsonl`), carried in the next
  heartbeat (`services.fleet_agent`) and retried with back-off up to 5 min. An
  enrollment reply it cannot trust or use STOPS check-ins until a restart (the
  FMS may have registered the device anyway). Enrolling again is a person's
  decision at both ends: the FMS answers `409` to a device_id it already has
  (so one copied fleet key cannot take over another device) until someone
  clears that device there; then remove `identity.json`, restart the agent. The
  agent's FMS address comes from root-only `enroll.env` (it overrides
  `jetson.env`); stopping the agent needs `sudo systemctl stop ceravis-fleet-agent`.
- Device logs: ONE folder `<data>/logs/` (`health.jsonl` each minute,
  `events.jsonl` changes only, `fleet.jsonl`, `incoming.jsonl`), one writer
  (`edge/common/logbook.py`), one rotation rule; the older app logs stay in the
  data folder. Every file and field is explained in **`edge/LOGS.md`** (it ships
  with releases; `docs/` does not). Orders `info` and `logs` `{"file": …}` read
  them remotely; the wire and talk-back logs (personal data) never leave the device.
- An update never enrolls again: `/var/lib/ceravis-fleet-agent/identity.json`
  survives install, update and upgrade; only `seal.sh` removes it.
- A test FMS on the LAN: `FMS_URL=http://<private IP>:<port>` plus
  `FMS_ALLOW_HTTP_LAN=1` via `setup/install_fleet_agent.sh`.

## Every app-server call is signed (decided 2026-11-19, all calls 2026-11-20)

- **No call carries an API key.** Every request is signed
  (`edge/integration/ceravis_api.py`, "Signed calls") with two headers only:
  `X-Ceravis-Timestamp` (Unix seconds, three decimals) and
  `X-Ceravis-Signature` = Base64(HMAC-SHA256(key, timestamp "\n"
  sha256hex(payload))). No device header (the Java app refuses one): every
  body names the device by `deviceId` (saveSnapshot: a form field); the server
  finds a verifyOtp's open code by its signature alone. The server signs its
  reply the same way over the request's timestamp and the reply's exact bytes;
  a 2xx reply is acted on only when its signature matches.
- Payload = the body exactly as sent; verifyOtp sends no body (payload = the
  code); saveSnapshot (multipart) signs a manifest: 8 lines `name=sha256hex`
  in the order deviceId, patientId, text, cameraNumber, alertId, category,
  image, video (empty after `=` when absent), joined by "\n".
- **The key rule:** the app server sends a `randomId` only to a NEW or
  UNASSIGNED device; it makes the next key K' = hex(HMAC-SHA256(current key,
  randomId)) — current key = the device key in `<data>/edge_api.key` (0600),
  or the API key before the first sign-in. K' is held in memory, signs that
  sign-in's verifyOtp, and replaces the device key only once verifyOtp
  confirms the code. A device assigned to the signing-in user gets no
  randomId and keeps its key. So the API key signs only a device's very first
  sendOtp, and the key is renewed after each unassign.
- **The edge enforces it** (owner, 2026-11-29): a randomId is taken only for
  a NEW care recipient — the first sign-in, a sign-in after the care
  recipient was removed, a hand-over to another one — or by a device with no
  key yet. A sign-in (or a removal code) by the care recipient account.json
  already holds keeps the device key: a randomId sent then anyway is ignored
  and logged, and the code is checked with the key the device has
  (`ceravis_api.send_otp(assigned_here=…)`, `account_routes._serves`). So a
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
  recipient is recognised by email. Java still to do: drop `ceravisUserId` and
  `deviceToken` from the verifyOtp / userDetails replies and the ids from its
  request objects; later remove the old X-API-Key path.
- **Removing the care recipient** (Setup header, top right): sendOtp to their
  email → verifyOtp → `POST /v1/ai/unassignDevice {email, deviceId}` → the
  account leaves, every browser is signed out, the service restarts and erases
  their data; their logs move to `<data>/logs/earlier_recipients/<when>/`.
  Nothing changes unless the code AND the unassign succeed. The device key,
  cameras and fleet enrollment stay; `seal.sh` removes the key.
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

## Tests

```bash
python tests/run_all.py          # every test; CI runs the same (Python 3.10)
python tests/test_fleet_enroll.py
```

Known failures not caused by recent work: `test_installer.py` (a test-helper
decode bug); on a machine up for only a few minutes, `test_outbox.py`,
`test_recording_precision.py` and `test_camera_health_alarms.py` (they assume
host uptime).
