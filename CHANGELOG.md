# Changelog

What each CERAVIS edge version holds. The version is `edge/VERSION`; the
branches are explained in `CLAUDE.md` ("Branches").

## 1.2.0.2 — edge 2.0.2 (`prod_ceravis2.0`, 2026-12-22)

One package for every device — prodtest, client2 (2.0.0 or 1.2.0.1), client1 (1.x) and
new ones — with everything 1.2.0.1 did on install (one release on disk, pilot, 16 GB swap,
the central agent only where it is missing, SSH untouched). Pilot on 2026-12-22 still
answers `saveSnapshotVideo` with code 7 and its proxy refuses an upload of 3 MB (413):
fall clips wait in their own lane (up to 48 h) until pilot takes them; alerts, stills
and every other photo are not held by them.

- **1F — a refused upload holds back only its own kind; posture, room and
  moving photos reach the app again** (2026-12-21). On client2 (2.0.0) the app
  server's proxy refused every fall clip over 1 MB (HTTP 413) from 2026-12-14
  on; the outbox took one refusal to mean the whole server was refusing, so
  every posture, room-move and person-moving photo after it went to the SSD
  untried and was dropped at 48 h (485 waiting on 12-21, none delivered after
  12-15), while each accepted fall alert sent the refused clips again first.
  1.2.0.1 does the same on pilot, which answers saveSnapshotVideo with code 7.
  Now uploads travel in three lanes — alert, still, clip
  (`storage/outbox_store.LANES`): one upload refused waits on its own backoff
  and nothing else changes; a second upload of the same lane refused (none
  accepted in between) holds back only that lane, probed one upload per pause,
  until it accepts one. No answer and overload still pause everything, as
  before. A heartbeat wakes kept uploads only after an outage, never a refused
  one; what an earlier run kept is due at start. Nothing is ever dropped for a
  refusal (only the 48 h window). Tests: `tests/test_outbox.py` 8b2, 8b3, 16
  (client2's own outbox replayed: all 485 photos delivered once, 2 clip calls).
  Server side still needed: the pilot proxy's body limit (`client_max_body_size`
  ≥ 10 MB) for clips.

- **4G — cameras connect by themselves; no password on any screen** (owner,
  2026-12-18). The scan signs in to every camera on the device's hotspot with
  the device's camera login: a green dot is connected, a picked one shows a
  preview at once, then its room and **Save** (was "Save & start"). The login
  fields, the stream URL field and "Connect & preview" are gone; so are the
  TP-Link password buttons (talk-back always uses the device's own
  `TAPO_PASSWORD`, which now replaces a typed one). Nothing secret reaches the
  browser: the scan and preview carry none, and the camera list no longer sends
  the cameras' logins (it did). Removed: `POST /api/v1/discovery/probe`, the
  talk-back `PUT/DELETE …/credential` routes. Added: `GET
  /api/v1/discovery/{ip}/preview.jpg`, `POST /api/v1/discovery/{ip}/add`.
- **1B — no floor zone, no furniture height guess** (owner, 2026-12-18). A zone
  drawn on the picture is not the floor plane: a head landing outside a drawn
  "floor" (short polygon, furniture in the way, a fall toward a wall) switched
  the level-body fall off, and furniture zones did the same from their top edge.
  Both are gone (`common/floor_reference.py`, `FLOOR_ZONE_KEYWORD`,
  `FALL_REQUIRE_NEAR_FLOOR`, `FURNITURE_ZONE_KEYWORDS`); a fall is judged from the
  person's own body only. A "Kitchen floor" zone already drawn stays, as an area
  named in the texts (after any zone inside it) and never a rest place; the Zones
  page shows three roles: ignored, rest place, area.
- **3D fix — the tunnel starts again after every restart** (2026-12-18). 1.2.0.1's
  frpc.service made its config `root:root` before each start (`%u` is root in a
  system service, not `User=`), so frpc could not read it and retried every 5 s
  from its first restart on (the bench from 2026-12-17 ~04:00; every 1.2.0.1
  device from its install). The unit now reads its user from itself (`systemctl
  show -p User --value %n`), changes nothing unless that user's group is known,
  and a failure there never keeps the tunnel down (`-`). A release counts as
  healthy — and older releases are removed — only when the tunnel can start too
  (`lib.sh tunnel_ready`: the config `root:<frpc's group> 640`, readable by
  frpc's user; no network needed). `update.sh` puts a `root:root` config right
  before switching, so updating a 1.2.0.1 device brings its tunnel back. Test:
  `tests/test_frpc_unit.py` runs the unit's line as systemd does (it fails on
  the old line) and checks no unit uses `%u %U %g %G %h %s`.
- **1F — a fall's clip goes by its own call, `saveSnapshotVideo`** (2026-12-14):
  `saveSnapshot` carries the still and its annotation only, sent at once;
  the incident clip follows once its footage after the fall is recorded, by
  `POST /v1/ai/saveSnapshotVideo` — the same form fields (deviceId, text,
  cameraNumber, the same alertId, category) and the same signed manifest, the
  clip as the `video` file part, no image. Falls only, as before. A clip is
  delivered only when the server says done (code 1): a server without the call
  (HTTP 200, code 7 "No static resource …" — pilot on 2026-12-14) or one that
  refuses it keeps the clip in the outbox, flagged for attention, until it is
  taken. A clip an older build kept in its outbox goes by the new call.
  `tests/manual_fire_fall_alert.py` sends one fake fall (alert, still, clip)
  with the signed API; `--at latest` takes footage already recorded.
  Tests: `tests/test_signed_calls.py`, `tests/test_outbox.py`.
  Released in 1.2.0.2 before pilot serves the call: with the outbox's lanes a
  refused clip holds back clips only.
- **1F — a clip's answer is awaited 45 s** (owner, 2026-12-14;
  `CERAVIS_API_CLIP_TIMEOUT_SECS`), every other call still 20 s: the app server
  took 13.5 s to answer a clip on the bench and twice more than 20 s, while the
  network moves the 5 MB clip in under 1 s (proof in the owner's DOCS folder).
- **1F — the fall clip leaves as soon as it is recorded** (owner, 2026-12-14):
  the whole recorded pieces holding 15 s before and 15 s after the fall,
  never cut (2-3 pieces of 15 s, about 30-45 s; shorter only when recording
  began less than 15 s before the fall), joined with stream copy as soon as
  the footage reaches 15 s after the fall — about 16 s after it, was a fixed
  ~32 s. Test: `tests/test_incident_clip.py`.

## 1.2.0.1 — edge 2.0.1 (`prod_ceravis2.0`, 2026-12-14)

The version names the overall CERAVIS Health application release (`1`) and
the edge's status (`2.0.1`) (owner, 2026-12-14). It holds every 2.0.0 entry
below that landed after 2026-12-10 (1C, 1E, 3B, 3D) and:

- **1F — swap on every device**: NVIDIA's zram first, then a 16 GB file on the
  NVMe (smaller on a short disk, never under 10 GB; 20 GB stays free for
  recordings), resized when it was made at another size, left as it is when
  memory is too tight to take its pages back. `setup/tune_swap.sh` (step 8 of
  tune_os; also after install and update). Test: `tests/test_tune_swap.py`.
- **One release on disk**: once the new release is healthy, install and update
  remove every other release — its code, virtualenv and AI models (a 1.x
  release's ReID and face models with it) — and earlier runs' leftovers; the
  swap then grows into the freed space. Not healthy: nothing is removed. An
  engine already on the device is reused when its fingerprint matches, never
  built or stored twice. `lib.sh prune_releases`, `release_healthy`.
- **Pilot everywhere**: install and update take a `ceravis.service.d` drop-in's
  `CERAVIS_API_BASE_URL` line out (a drop-in left empty goes): the release's
  own app server (pilot) is used. `lib.sh release_app_server`.
  Test: `tests/test_release_cleanup.py`.
- **The central agent may change the edge_id at any time**: the 12-11 "final"
  edge_id lock is removed; every identity the agent writes is handed over.
  The agent is never installed twice: a device with `ceravis-agent` is skipped
  and marked done; the agent's install gets `HOME=/root` (the install has none).
- **Packages without SSH keys**: `make_release.sh --no-ssh-keys`; an install changes SSH
  only when developer keys are delivered (a rule removed by hand is not put back).
- Unused code removed: `DetectionBuffer.clear_all`, `FrameBuffer.is_stale /
  clear_all / get_all_latest`, `CameraManager.get_camera_status /
  get_all_frames`, `StreamRegistry.get_active_ids`, `OnvifClient.system_datetime`,
  `posture_classifier._angle_from_vertical`.

## 2.0.0 — the first 2.0 release (`prod_ceravis2.0`, 2026-12-10)

Everyone is "a person": a fall by anyone on any camera alerts, with no ReID,
no face recognition and no enrolment (they stay on `dev_ceravis1.1`). Each
phase is listed here by its code as it lands.

- **3D — the tunnel's secret stays private; browsers are told how to treat the
  device** (owner, 2026-12-14). `/etc/frp/frpc.toml` (it holds the fleet tunnel
  token) is root-owned and readable by frpc's own group only (0640): frpc.service
  sets it before every start, the edge_id helper on every run, `upgrade.sh`
  brings the unit and helper to a clone. Every answer of the device's web app
  carries `X-Frame-Options: DENY` + `Content-Security-Policy: frame-ancestors
  'none'` (no site may frame a device page — the app never does),
  `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer` (a link
  with `?access_token=` is never passed on); through the tunnel also
  `Strict-Transport-Security: max-age=31536000` (never on the LAN, where the
  certificate is the device's own); no `server: uvicorn` label. Test:
  `tests/test_security_headers.py`, `tests/test_installer.py`.
- **3B — the console is the device's to guard, page by page** (owner, 2026-12-14).
  A page opens only for a signed-in browser: the device itself redirects any
  other request to the sign-in page (the same `/<edge_id>` prefix through the
  tunnel, back to the page asked for after the sign-in); only `login.html` and
  `welcome.html` are public, pages are sent `no-store`. The browser's own
  sign-in note (never expired) is gone. ONE sign-in at a time: a new one signs
  every other browser out, and that browser's page leaves within 30 s saying
  why. Every device signs out after 15 idle minutes and after 12 hours at most
  (`UI_SESSION_IDLE_MINUTES=15`, `UI_SESSION_MAX_HOURS=12`); the bench alone
  sets 12 hours idle in its own drop-in. No bench-only door left in the code:
  `UI_TESTING_OPEN` (the testing reads and the AI switch without a sign-in,
  also on the LAN), `LIVE_TRUSTED_MACS` and the bench consoles
  (`edge/static/ui-testing/`, now ignored by git, kept on the bench only) are
  gone. One care recipient per device: another email is refused ("remove them
  first"); the same person under a new email (the app server sends them the
  code, their details match) keeps the device and account.json takes the new
  email (the app server, for its part, sends a code for a new email on an
  assigned device only to the same user); the typed-yes hand-over is removed. `GET /api/v1/setup/state` no
  longer fails on a set-up device (a name clash). Routes no screen used are
  removed: the hotspot page and its three routes (the hotspot itself stays,
  `setup/install_hotspot.sh`), metrics, events, recipients, `cloud/outbox`,
  `ai/stillness`, and the per-camera GET / PUT / status / frame / time.
  Test: `tests/test_api_auth.py`, `tests/test_login_otp.py`,
  `tests/test_recipient_reset.py`, `tests/test_access_tokens.py`.
- **3B — the header shows who the device serves; Setup only while it is open.**
  The care recipient's initials (first and last name) beside the clock (the
  "Edge device" badge is gone) open a menu: their name, email, mobile, gender,
  tier and the device ID, "Remove care recipient" (the same code-confirmed
  dialog as Setup's button) and "Sign out". Setup is shown only while a new
  care recipient's setup is open: their first sign-in marks it open
  (`setupDone` false in account.json), the wizard's Finish closes it
  (`POST /api/v1/account/setup-done`), and from then on the menu hides Setup
  and `setup.html` opens the Live Wall. Removing the care recipient erases
  account.json, so the next one starts with Setup again; a device set up before
  the mark counts as finished.
- **3B — removing the care recipient releases the cameras.** After the code,
  and before `unassignDevice`, each of the device's rooms is deleted from the
  care recipient on the app server (`PUT /v1/ai/cameras/delete`), so the next
  care recipient can be given the cameras (their Setup sends them again). A
  camera the server never had does not hold the removal back; a server that
  cannot be reached stops it, nothing is removed, and the cameras already
  deleted are sent back. Test: `tests/test_login_otp.py` (8).
- **3B — the sign-in page and the header, finished.** The sign-in card's left
  half is the Edge AI picture (`login-edge-ai.webp`, 134 KB, its power light brightened: the Ceravis |
  EDGE AI header, the device with its antennas, its links to the cloud, the
  cameras and care) across the full width, and beneath it, never over it, the
  "Healthcare Management, Reimagined." headline and its line; the old logo
  card and the small logo are gone (their files kept). The header's auto sign-out
  is a pill with a clock (red, softly pulsing, in its last two minutes). The
  profile menu: the care recipient's avatar (a green dot), name and email in
  one card, then mobile ("—" when none), gender, tier and device ID.
- **4G — the central server's edge_id is final.** The edge_id the central server's
  agent delivers after the install (`setup/install_central_agent.sh` marks when
  it starts) is SETTLED by `setup/sync_edge_id.sh`: `/etc/ceravis/edge_id.settled`
  is written and the hand-over units (`ceravis-edge-id.path` / `.service`) are
  switched off. From then on no identity, update or re-install changes it
  (`lib.sh edge_id_watch`); only `seal.sh` removes the mark. A device whose
  agent has not delivered one yet behaves as before.
- **4G — an upgraded 1.x home keeps only the person.** At start, every enrollment
  folder (`<data>/recipients/*`) loses what served recognition only — the
  body / face vectors and their crops (`body/`, `face/`), the enrollment job's
  state and frame tags — and keeps the care recipient's own photos and videos.
  The account, cameras, zones, talk-back, events and recordings are untouched.
  Test: `tests/test_recipient_reset.py`, `tests/test_fleet_agent_removed.py` (5).

- **4G — the release carries the bench's engines.** `setup/collect_bench_models.sh`
  fetches the ONNX and the TensorRT engines already built on the bench (their
  fingerprints recorded there by `export_models.py --fingerprint`, every file
  SHA-256-checked); `make_release.sh` ships them in `engines-src/`; install and
  update copy one only when its fingerprint proves it identical (same ONNX,
  TensorRT, board), else build as before. A central-fms token (sub
  `central-fms`) is checked with the FMS secret only.
- **4G — production 2.0: the fleet's secrets.** `ceravis-secrets.env` takes
  five more keys, each into its own root-only credential: `CAMERA_USERNAME` /
  `CAMERA_PASSWORD` (a Tapo camera the setup scan finds connects with them by
  itself — only its room is picked; the browser never receives the login),
  `TAPO_PASSWORD` (talk-back's home TP-Link password at start, unless an
  operator typed one), `FMS_HMAC_SECRET` (the central FMS's live-link token:
  the two-part stream token sealed with it opens LIVE only, its `sub` naming
  the FMS) and `CENTRAL_AGENT_CMD` (the FMS's install command, run once as root
  at the end of the install by `setup/install_central_agent.sh`, never
  printed). The encrypted keys' passphrase is asked on one small screen
  (whiptail) before the install starts; the install ends with every service's
  state. `CLAUDE.md` is development-only (left out of releases and
  production). Test: `tests/test_fleet_secrets.py`.

- **P0 — everyone is a person.** Tracking, pose and every rule run for
  everyone on every camera, always (1.1 switched them off until someone was
  enrolled). Every fall and every no-motion reaches the app server — the
  recipient gate is gone. No-motion runs one clock per person; sit / stand /
  walk and the no-transition snapshot are reported only while exactly one
  person is seen; room and area moves and "person moving" snapshots
  (`person_motion_snapshot`, was `visitor_motion_snapshot`) cover everyone.
  A room move is read from timing (someone settling in another room within
  120 s of someone leaving). Texts count the others in view ("· 1 other person
  in view") and never name anyone. The ReID and face models, the target lock,
  the enrolment step and API, the enrolment-photo download from the app
  (`getPatientPostures`), FAISS and 103 identity settings are removed; the
  zones upload (`uploadEmbeddingFile`, `ZONING`) stays. The setup wizard has
  three steps. `/system/health` no longer reports `gallery_size`; setup says
  `assigned` / `not_assigned`.

- **1A — the replay videos draw the spine** (mid-hip to head, magenta).

- **1A — replay test bench.** `--annotate` also writes a video per camera of
  what the AI saw (boxes, track numbers, postures, skeletons, zones, every
  event as it fires), to audit a run by eye.

- **1A — replay test bench (first version).** `edge/tools/replay.py` plays videos — or a
  camera's recorded segments at their true times, every camera on one clock —
  through the real pipeline into a throwaway folder; nothing is sent. Left-right
  mirroring, rooms per camera, infrared clips run the night rule set, and the
  report measures box and torso-keypoint confidence per camera and light.

- **1B — rest places and zones.** A fall on a bed, couch, sofa or recliner is
  "lying down" (a warning, sent as a snapshot) only when the body lies at bed
  height: hips less than one torso length below the person's own standing hip
  height. On the floor, or when that height is not known, it is a fall alert,
  and a roll from the bed to the floor alerts again even inside the cooldown.
  "chair", "bench" and "lounge" are not rest places. Zone names are read as
  whole words in one place (`common/zone_roles.py`): ignored, floor, rest
  place or area ("Monitoring desk" no longer hides its people); a text names
  the zone the person is on before the floor around it. The zones page shows
  each zone's role, the role of a name as it is typed and a legend, draws
  ignored zones dashed red and asks before saving one.

- **1C — a fall the detector loses sight of.** Face-down on the floor or lying
  behind a chair, a person often has no box at all until they get up (office
  session 2026-11-29: three falls, 2-5 s gaps, invisible even at a 0.10
  threshold). Two signs around such a gap are now the same fall and the same
  one alert: a person lost in the middle of the picture within 1 s of their
  head going below their hips (lost 1.5 s), and a new track whose first
  skeleton is already down where someone was lost 1-5 s before. On that
  session's 46 mid-picture losses and four crowded clips they marked exactly
  the three falls.

- **1C — four ways into a fall** (owner, 2026-11-29: sensitivity first). One
  machine, one FALLEN label, one alert per fall:
  (a) a level body whose hips came down half a torso length — as before,
  the hips' height before the fall now read robustly (one bad hip read no
  longer turns a stoop into a drop);
  (b) the head below the hips for 2 s, once the person was seen upright
  within 10 s — bending to the floor, kneeling head down, crawling (someone
  found lying in bed is no new fall);
  (c) the hips at floor height — 1.3 torso lengths under the person's own
  standing hip height there, taken within 15 s and since they last walked
  (walking toward a high camera lowers the hips in the picture) — for 1 s
  without travelling: a slow collapse, a slide down a wall or off a chair, a
  fall toward or away from the camera, sitting on the floor;
  (d) seated, the torso tipped 60°+ for 5 s: slumped onto a desk or a table.
  "Lying down" stays only in a rest zone at bed height.

- **1C — sit and stand at 12 poses a second; one fall, one alert.** The
  head, centroid and posture histories kept 8 samples: at 12 poses a second
  the 1.5 s head window was 0.6 s, a 2–4 s sit-down never showed its head
  drop, and the label stayed standing. They hold ~5 s now. A fall alerted
  while the body is still coming down has no resting height (a fall wherever
  it lands) and no longer alerts a second time on landing.

- **1C — fall machine.** Hidden hips (a duvet, a bed edge, a carer) and jitter
  just under the angle threshold hold a fall streak instead of ending it
  (`fall_hold_secs` 2 s, `fall_angle_hysteresis_deg` 15). The torso angle uses
  same-side shoulder-hip pairs and its sign: a body lying head toward the
  camera no longer reads upright. The pre-fall hip height is frozen when the
  streak begins.

- **2B — the night rule set is used: the person bar per scene** (owner,
  2026-11-30: "separate rules at night?"). The day / night rule sets existed
  (`config/scene_rules.py`, switched per camera by its infrared state) but no
  code read them and 2.0 had no night value. Now the detector returns boxes
  down to the lower of the two bars and each camera keeps those above its own
  scene's bar (`NIGHT_DETECTION_CONFIDENCE_THRESHOLD`, = the day's 0.45 until
  the owner's labelled night footage settles another value).

- **1A — the replay's annotated video is a proof video** (owner, 2026-11-30).
  `--annotate` now writes at real speed (a frame is repeated when the loop
  falls behind; a gap in the recording is a dark frame — before, a 43-minute
  session became a 34-minute video), keeps the camera's own clock visible (the
  bars sit above and below the picture) and, with `--labels FILE:DATE`, shows
  what the person really did at each moment beside the events the AI raised.
  The drawing is the replay's own: boxes, postures, every keypoint, the spine.

- **1A — the replay plays a recording at the rate it really has** (2026-11-30).
  The camera lowers its rate at night (20 a second in infrared) while the file
  still declares 25; replayed at 25, every infrared minute ran 25 % fast, the
  rules' hold times shrank by a fifth and the replay clock drifted 12 s a
  minute — every earlier night replay was measured on sped-up video. Each
  file's real rate is now read with ffprobe (frames over duration).

- **1C — lying is a fifth way in; the stand-up read by the person's own
  height** (owner, 2026-11-30). (e) The spine flat, the legs level with the
  body (the lowest knee / ankle at most 0.8 torso lengths below the hips, no
  shin hanging more than 0.5), for 1 s, after being seen upright or seated:
  the sofa lie-downs read as "sitting". On the 11-29 skeletons the fall
  machine now sees all 6 sofa lie-downs (night 2/2, day 4/4) and every day
  fall, with no alert on anything unlabelled; repeats within the 30 s cooldown
  are one alert. In a rest zone at bed height it is "lying down", elsewhere a
  fall. A seated person whose head and hips come back up to the height they
  stood at, at the same spot, is standing again ("sitting" while walking
  10 % -> 8 %). The load line also gives each network interface's Mbit/s
  in and out.

- **The AI switch without a sign-in on the device's own networks** (owner,
  2026-11-30). On the LAN or the camera hotspot — judged by the connection,
  never a header — the AI switch needs no sign-in; through the tunnel (a phone
  on mobile data, whose carrier address is shared and changes) it still does.
  Nothing else opens. `diagnose_reboot.sh` section 7 now runs as the service
  user (as root a dev clone's Python could not import its packages).

- **3B — on a bench, the AI switch needs no sign-in from any network** (owner,
  2026-12-01: the owner works from many networks). Only with the bench's
  `UI_TESTING_OPEN` drop-in, never set in `jetson.env` and removed by
  `seal.sh`: the switch then opens through the tunnel too. Every other
  device keeps the rule above; every other change still needs a sign-in.

- **1C — walking across behind a desk is never a sit** (owner, 2026-11-30).
  With the legs hidden the hips' guess wanders and a passer-by read as
  sitting. Sideways travel at the walking speed now vetoes every way into a
  sit (a sit-down moves the body down, not across, so it is never vetoed).
  11-29 office skeletons: "sitting" while travelling 20 % -> 10 % of those
  frames; sit events 6/8 kept, stand-ups 3/9 -> 4/9.

- **1C — every fall says which rule raised it.** The FALL log line names the
  way in (level body, head below the hips, hips at floor height, seated
  slumped, lost from view, found down) — the proof for each alert.

- **1C — sit / stand events no longer lost on the way** (owner, 2026-11-30).
  The posture labels saw 6–7 of 8 sits in the 11-29 office session, the events
  only 3–4. Three fixes in the one-person event rule: (1) someone sitting
  down behind a desk, lost for a few seconds and found again at the same spot
  under a new track, keeps their history (`POSTURE_EVENT_GAP_SECS`, 10 s);
  (2) found again ELSEWHERE after a gap, the old posture is not trusted (they
  stood up and moved unseen); (3) walking counts as upright — walking
  straight into a seat is a sit-down, standing up straight into a walk a
  stand-up. Same skeletons, real rule: sit events 4/8 -> 6/8.

- **P0 — the AI switched off really stops** (bench, 2026-11-30). Switching
  the AI off stopped the detector, but pose kept posing the tracker's last,
  frozen boxes on new frames — whoever stood there was read, and a man bent
  over his phone became a "fall" 30 min after the switch. Pose now runs only
  inside boxes fresh from the detector (5 s), which also covers a stalled
  detector.

- **1B — an Ignore zone drops only a person drawn WHOLLY inside it** (owner,
  2026-11-30; 95 % of the box before): someone partly in front of a mirror or
  a TV is always kept.

- **Recordings at each camera's best** (owner, 2026-11-30). A camera is
  recorded from its full-resolution stream — the living-room C260 in 4K H.265
  (no H.264 above 720p exists on it; H.265 plays on a PC: VLC, Windows with
  the HEVC extension), the lounge C220 in 1440p H.264 as before. Only an
  unplayable codec (MJPEG) is refused — judged on the stream that is
  recorded, not the live view's.

- **1B — recordings keep following people with the AI switched off** (owner,
  2026-11-30). The switch stops the AI — tracking, pose, every rule — never
  the recordings: the person detector keeps running for the recorder alone
  (its own copy of the results), so a camera records while someone is in view
  exactly as with the AI on. (The first build recorded every camera
  continuously while the AI was off — not what was asked; undone.) With
  nobody signed in nothing is detected and nothing recorded.

- **1C — sitting down judged by the person's own standing height** (owner,
  2026-11-29; plan 1C-a). Seated facing the camera the knees never bend in the
  picture, so the legs' rule read those sits as standing. Now a standing
  person who, at the same spot, has the head 0.5 torso lengths and the hips
  0.1 below their highest still, upright pose of the last 5 s, for 0.5 s, is
  SITTING (the hips at floor height stay a fall; walking closer, which also
  lowers the head, grows the torso and is excluded; a head not seen never
  counts). On the 11-29 office skeletons: one more sit announced, no new
  false one.

- **1D — a person first seen lying is tracked.** A weak box (0.45–0.6) that
  holds its place (seen 5 times over at least 2 s, the time a lost track waits
  to be re-found) starts a track; it counts as a person once a skeleton is
  found in it, so a chair or a coat never does. A weak box inside someone
  already tracked (their upper body behind a desk) is that person.

- **P0 — room moves only when the origin is certain.** A track id never
  crosses cameras (nobody is recognised), so a move is read from timing, and
  is now claimed only when it cannot be someone else's. Leaving one camera and
  settling on another in the same tick is a handover (a doorway, one camera a
  frame behind). Departures from several rooms are no move, and are dropped.
  An arrival never waits for a later departure (with several people it may be
  someone else). A camera that goes blind (offline, stream dropped) is not its
  people leaving. Two cameras must not see the same spot: mask it on one with
  an ignored zone.

- **1E — the device says when it stops seeing** (review AI-07, AI-49). A
  camera with no picture, a blank or covered picture (black, flat grey), or an
  AI that stops analysing while the cameras deliver raises one "System
  problem: …" event after 60 s, and one "System back to normal: …" when it is
  over (`rules/system_rule.py`). Kept on the device only (owner, 2026-12-14):
  the service log and `logs/system.jsonl` (`GET /api/v1/logs/system`), never
  sent to the app server — `system_alerts_to_cloud` and the "SYSTEM" alert type
  are removed. One setting turns it off (`system_alerts_enabled`).

- **P0 — the AI switch, and the AI only with a signed-in care recipient.**
  The AI monitor page (`ui-testing/monitor.html`) has an orange on/off switch
  for the AI (a bench in a busy office): off, no falls, no-motion, moves or
  snapshots; cameras, live view and person-triggered recording keep working
  (see "recordings keep following people" below). Switching off asks first, and a red line on the monitor
  says "AI is OFF" until it is on again; the choice survives a restart. With no care recipient signed in (a
  clean setup, or after a removal) the AI is off too, since the app server
  accepts nothing then. The status reports say why (`common/ai_switch.py`,
  `GET/PUT /api/v1/ai/switch`).

- **1B — an ignored zone drops only a person drawn inside it.** A box is
  dropped when at least 95% of its area lies inside a zone switched to Ignore
  (`ignore_zone_min_inside`): a reflection in a mirror, someone on a TV. A
  person standing in front of the mirror or the TV is larger than it or reaches
  below it, and is kept (before: the foot point decided, so a person standing
  in front of a full-length mirror was dropped). "Ignore this zone" is now the
  orange on/off switch, on the zone being drawn and on every saved zone.

- **P0 — person moving counts the people moving.** "3 people moving in Lounge
  · 1 other person in view": everyone moving on that camera, and the ones
  standing still are the others in view.

- **1B — Watch or Ignore, the installer's choice.** Naming a zone, the zones
  page asks "People in this zone: Watch / Ignore", and every saved zone has
  its own Watch / Ignore switch (`Zone.ignored`). Ignoring asks first and
  shows what it costs (no falls, no alerts there). A name never ignores
  anything by itself: "TV wall" only suggests Ignore, and a zone marked Watch
  is never ignored whatever it is called. Zones saved before keep working as
  they did (their name decides) until they are marked; renaming one keeps
  what it is. Leaving a camera with unsaved zone changes asks first.

- **P0 — the alert sender survives a bad event** (review AI-13). Each event is
  published under its own guard: one that fails is logged and skipped, and
  the next fall still goes out. Before, one exception ended all alerting.

- **1F — a refused upload is not resent every 30 s** (review AI-39). An
  upload the app server refuses (a 4xx other than 408/429, e.g. 400 "Invalid
  Data") backs off for up to 30 min, and while uploads are refused the kept
  ones are probed one per pause (up to 10 min) instead of back to back. Still
  never dropped for it (only the 48 h window drops); an alarm is still tried
  live; the first accepted call sends everything kept. 400 and 422 raise the
  needs-attention note. The bench drew 3,705 refused calls an hour from 141
  kept uploads before this.

- **1F — while uploads fail, one probe at a time** (owner, 2026-11-30). Once
  a send fails for the path (no answer, an overload, a refusal), nothing is
  fired at the server but one kept upload per pause, falls first; photos
  raised meanwhile wait on the SSD; an alarm is still tried live. The first
  accepted upload releases everything waiting, falls first. An answered small
  call (the heartbeat) releases the queue after an outage, never while uploads
  are refused — on the bench each heartbeat had released the whole refused
  backlog again.

- **1F — power mode 15W.** `tune_os.sh` and `install.sh` set the 15W mode
  unless told otherwise (`--power-mode`): the bench counted ~10,800
  over-current events in 3 days at 25W, the board slowing itself.

- **1F — swap in two tiers: zram first, a file on the SSD as the backstop.**
  Until now the device had only the compressed swap in RAM that NVIDIA's image
  ships (zram, 3.8 GB) and nothing behind it: once that filled, the kernel
  killed a process. `setup/tune_swap.sh` (step 8 of `tune_os.sh`, and run alone
  on a device already installed) keeps NVIDIA's zram as it is and enabled
  (priority 5), and adds a swap file on the NVMe (16 GB since 1.2.0.1) at priority 1, which is
  used only once zram is full. A spike (an engine build, an upgrade beside the
  running AI, a leak) then slows the device instead of killing a service. The
  file is never made on an SD card, an eMMC or a spinning disk, never beside
  another swap, never over a file the script did not make, and never when it
  would leave less than 20 GB for recordings. `vm.page-cluster = 0`: a swapped
  page comes back alone instead of with the 7 after it (each one a zram
  decompression). `vm.swappiness` stays the kernel's 60. `--status`,
  `--dry-run` (no root, changes nothing), `--undo`; `seal.sh` writes the file
  over with zeros before a master image is copied (`--wipe`: its pages are
  the device's memory); `check_jetson.sh` reports both tiers.

- **1G — the device keeps its own load history.** Once a minute the app
  writes one journal line: CPU (average and busiest core), GPU, RAM, the
  hottest sensor, board power, and each AI stage's inferences a second over
  that minute (`journalctl -u ceravis | grep "load:"`, see `edge/LOGS.md`).
  Nothing kept the load of a past hour since the fleet agent's health.jsonl
  went (2026-11-23). `SYSTEM_LOAD_LOG_SECS` (60; 0 = off).

- **1G — each person posed on their own crop.** When posing the whole frame
  would shrink it 3 times or more (the 4K and 1440p cameras), each person is
  posed on their own padded crop — the close-up 1.1 gave only the locked care
  recipient — up to 6 a second each and 12 a second per camera, shared. A
  crop's skeletons are paired one to one with everyone reaching into it, so a
  carer bending over someone never lends them a skeleton. A 1280x720 frame is
  posed whole.

- **1G — the inputs the model grid compares** (plan 1G-a / 1G-b; nothing
  changes by default). The detector takes a rectangular engine (640x384: a
  16:9 frame with almost no padding) as well as a square one, the shrink can
  average pixels (`LETTERBOX_INTERPOLATION=area`; enlarging stays linear), and
  the pose engine can serve as the detector (its boxes are read), so "one
  model for both" can be measured before it is built.

- **1H — "person moving" only when people change posture** (owner,
  2026-11-30). It fired on any box movement — a hand, a lean — once a minute
  per camera, also for one person alone. Now it is sent only while two or
  more people are in view (with one, the sit / stand / walk events speak),
  only for a posture change — standing, sitting, walking, lying — held 3 s
  (the same check the one-person events use, `PostureChanges`), and the whole
  home is one alert: the changes on every camera within 5 s
  (`person_motion_gather_secs`), its photo from the busiest room ("2 people
  moving in Lounge · 1 moving in Living Room"), at most one a minute overall
  (`PERSON_MOTION_INTERVAL_SECS`). A lying down whose fall already alerted is
  not counted again. `person_motion_frac`, `_window` and `_hits` are gone.

- **3F — the device key changes only for a new care recipient** (owner,
  2026-11-29). A randomId from sendOtp is taken only at the first sign-in,
  after the care recipient was removed, at a hand-over, or by a device with
  no key yet. The care recipient already on the device (account.json)
  signing in again, or asking for a removal code, keeps the key: a randomId
  then is ignored and logged. A server that renews without keeping the new
  key can no longer strand a device.

- **3F stop-gap (2026-11-28, temporary):** `CERAVIS_API_DATA_CALLS_API_KEY=true`
  in `jetson.env`. The data calls (saveCamera, saveAlert, saveSnapshot,
  recordings/event …) carry the API key in `X-API-Key`, unsigned, as 1.4.0 did,
  because after a re-sign-in the app server refuses the device key it has just
  confirmed. Sign-in stays signed, so a stranded device cannot sign in until the
  app server resets its key. Set it back to `false` once the app server keeps
  a renewed key.
  **Off since 2026-12-01:** the app server re-keyed the bench (sign-in signed
  with the API key, a new key from its randomId); a data call signed with that
  key -> 200, the reply signed with it. Every call is signed again.

- **3A — access tokens for the cloud's actions on the device** (first step:
  the device side, accepted alongside the old way). Live video, recordings and
  snapshots, PTZ, camera start / stop / restart and talk-back each take an
  access token besides the edge_id — a JWT (HS256) the app server signs for one
  carer, this device (`aud` = deviceId), one action (`live`, `playback`, `ptz`,
  `control`, `talk`, `talk-setup`), at most 15 minutes (talk: 2, used once). Its
  key is the device's own: HMAC-SHA256(device key, "ceravis-access-v1"), so the
  device checks it offline and a renewed key ends older tokens. Sent as
  `Authorization: Bearer`, or `?access_token=` where a browser cannot set a
  header. One check, `api/control_auth.authorize`; live video through
  MediaMTX's auth hook (`POST /api/v1/media/auth`, from the device itself only).
  `ACCESS_TOKENS` = off | optional (default: a token, when sent, must be valid;
  none still works and is counted in `/system/health` "access") | required.
  The console's own live wall gets a 5-minute live token
  (`POST /api/v1/media/token`, behind its sign-in); its other calls ride on its
  sign-in.

- **3A — the app server's stream token is accepted** (owner, 2026-12-04: the
  form it issues today). Two parts, no header: base64url(payload JSON) "." hex
  HMAC-SHA256(device key, part 1 as sent), keyed with the device key itself.
  The same payload and the same checks as the JWT (device, action, camera,
  time); the JWT keeps working beside it. Checked on the bench against the
  app server's own sample token.
- **3A Phase 2 — a token is good until its `exp`, never after; a live token
  starts ONE stream** (owner, 2026-12-04). The 60-second grace after `exp` is
  gone: refused from the `exp` second on, for every action and both forms.
  `exp` is the token's life, not the stream's: a stream plays on past it. A
  live token is used once (its `jti`, at MediaMTX's hook), so every start and
  reconnect takes a fresh one. The device's own screens ask for a one-minute
  token right before each start and send it as `Authorization: Bearer`.
- **3A — live video takes a token, always** (owner, 2026-12-04, every
  device). MediaMTX's hook refuses a viewer without a valid live token,
  whatever `ACCESS_TOKENS` says; `ACCESS_TOKENS` now covers every other action
  (recordings and the live picture, PTZ, camera control, talk-back). Live is
  WebRTC only: MediaMTX's HLS server (port 8888) is off — it asked the edge
  about every HLS request, and a live token starts ONE stream. The console's
  players ask for no stream without a token; the Video Console says "Sign in
  to watch live" and has no HLS fallback any more.
- **3A — the timeline, the snapshot and camera control take a token,
  always, one call per token; the snapshot's answer is signed** (owner,
  2026-12-07/08, every device). The timeline (`act` timeline), the snapshot
  now or at an instant (`act` snapshot) and camera control (`act` control)
  need a token of at most 1 minute, used once (its `jti`), or the device's
  own signed-in console, whatever `ACCESS_TOKENS` says. The snapshot's
  answer carries `X-Ceravis-Signature` = Base64(HMAC-SHA256(device key,
  Base64(body + the token's `iat`))) — the `iat` inside the request's token
  only, never a request header (`X-Ceravis-Timestamp` is not read) — every
  answer after the token was accepted, "no footage" too; never a refusal,
  never the console's. The timeline's and camera control's answers are not
  signed. A browser may read the header (CORS). PTZ is unchanged (one token,
  every press, 1 minute).
- **2C — a snapshot of a past instant finds its picture** (2026-12-08, the
  app server's report). The index times a 5 s file by the clock, and the video
  inside can stop short of that, jump while a camera drops, or still be being
  written (bench: 11 of 30 LIVING ROOM, 8 of 30 LOUNGE files). An instant in
  such a hole came back 404 "no footage" carrying ffmpeg's warnings. Now the
  nearest real frame, at most 2 s away, with its own `timestamp` and
  `deltaMs`; nothing near: 404 "no picture recorded at that instant"; nothing
  recorded: "no footage recorded at that instant" as before. ffmpeg's words
  go to the device log only.
- **3A — PTZ takes a token, always** (owner, 2026-12-07, every device).
  `POST /api/v1/cameras/ptz` (move and revert) needs a valid `ptz` token for
  that camera (two-part stream token or JWT, `act` ptz, at most 1 minute,
  reusable until `exp`) or the device's own signed-in console, whatever
  `ACCESS_TOKENS` says. Without one: 401 `access token required`; a bad one:
  401 `access token not valid`; both on the PTZ log. The LAN setup pad is
  unchanged.
- **3A — what a refused token said, in the logs** (owner, 2026-12-08: the
  app's talk tokens were refused "not for talk" and nothing showed what they
  carried). A refusal's log line names the call, the caller's web origin and
  what the token asked for — `act`, `cam`, `sub` and nothing else (its payload,
  read without trusting it). The token itself is in no log: the talk log and
  the inbound call console drop it, the web server's lines show
  `access_token=(hidden)`. A token used
  again reads `repeat refused (this token was used already)`; one past its
  `exp`, `expired (past its exp)`. Each talk
  socket's entry in the talk log holds the same (`access`) for every socket,
  let in or refused, and the caller's origin; the ui-testing monitor's talk
  card shows it, with what the app must change.
- **3A — talk-back takes a token, always** (owner, 2026-12-07, every
  device). Speaking into a room needs a valid talk token (two-part stream
  token or JWT, `act` talk, at most 2 minutes, used once) or the device's own
  signed-in console, whatever `ACCESS_TOKENS` says; the same for the talk
  camera list and health. Without one the socket is told `code: "token"`
  ("Talk-back needs an access token…") and closed 4401. `/system/health`
  "access" names the actions that always take a token (`always`). The talk
  log never stores the access token (the edge_id as its last 6 characters). Talk-back setup (`talk-setup`) keeps `ACCESS_TOKENS`.
- **3A — the monitor shows who played recordings** (owner, 2026-12-09). The
  ui-testing monitor's logs are six cards in pairs: app server sent | received,
  video server | live viewers, talk-back | playback viewers. The "requests into
  the device" card is gone from the page (`logs/incoming.jsonl` and its reader
  stay). Playback viewers: each playback open now (playing, for how long, pieces
  and MB so far), each one ended (who, camera, from–to, how it ended) and each
  refused opening with what the app must change. Every row names the viewer
  and the camera; a refused or failed call shows its cause, and every row opens
  its request (method, path with the key hidden, tunnel or home network, origin,
  how the ticket came and what it says — never the ticket) and the answer
  (status, body). Menus filter by kind, camera, viewer and call (opening or
  session). `logs/playback.jsonl` now also writes a refused session address
  ("stage":"session") and a failed opening ("event":"failed": no camera, no
  footage, wrong edge_id). `GET /api/v1/logs/playback` puts the open playbacks
  on top, never their keys.
- **1G — recordings are cut in 15-second pieces** (owner, 2026-12-09; were
  5 s since `c9e5ba7`). A third of the files on disk, of the lines in a
  playback playlist and of the piece requests a player makes. The newest
  footage becomes playable about 15 s after it happened (was about 5 s), a
  fall clip goes out about 10 s later, and a snapshot of an instant under 30 s
  old falls back to the live picture (was 10 s). Pieces already recorded keep
  their 5 s length and play as before; they age out within the 12-hour window.
- **3A — recorded video takes a ticket, always, and plays in a session**
  (owner, 2026-12-09, every device). Until now a playlist and every piece of
  recorded video opened with the edge_id alone — a pass that never expires,
  cannot be taken back and is in every link — and the app server fetched the
  playlist and the app rewrote its links. Now `GET /recordings/{cam}/
  playback.m3u8` needs a `playback` token for that camera (at most 1 minute,
  used once) or the device's own signed-in console, and answers a one-line HLS
  pointer playlist to a playback SESSION: `session/<key>/playback.m3u8`. The
  key is in the path, so every player (iPhone and Safari included) carries it
  on each relative link by itself; it opens that camera's playlist and pieces
  only and ends after 5 minutes unused, 4 hours at most, or a restart — then
  the app asks for a fresh ticket. No link carries the edge_id or a token any
  more; the old `/{cam}/segment/{file}` is gone. Every playback is written to
  `logs/playback.jsonl` (who, which camera, how long, how much; every refused
  opening with its reason; `GET /api/v1/logs/playback`); the key is in no log.
  The recording status list keeps `ACCESS_TOKENS`. **The app's current
  playback (the backend's fetch + `blob:` links) stops working on a device
  with this** until the app server issues playback tickets and the app plays
  the edge's link directly.
- **3A — a record of who watched** (owner, 2026-12-07; security review: "no
  record of who watched"). Every live viewer MediaMTX asks about is written to
  `logs/viewers.jsonl`: who (the token's `sub`; `console` for the device's
  own), which room, from when to when, over which network (never an
  address), whether the picture started, how much was sent, how it ended —
  and every viewer turned away, with the reason, also naming whose token it
  was once its seal checked out. The end of a viewing is read from MediaMTX's
  session list (only while anyone watches) and its log. Personal data: on the
  device only, set apart with the care recipient's other logs on removal.
  `GET /api/v1/logs/viewers`; a "Live viewers" card on the ui-testing monitor.
- **3A — the bench's trusted laptop watches live on the hotspot** (owner,
  2026-12-10, bench only). `LIVE_TRUSTED_MACS` (a drop-in, never jetson.env;
  empty everywhere else) names laptops that get the console's one-minute,
  one-start live token without a sign-in — only while DIRECTLY on the device's
  own LAN or hotspot (never through the tunnel or a proxy), judged by the MAC
  the kernel holds for the connection's own address. The token's `sub` is
  `laptop <mac>`, so the viewer log names it. A secure console page whose
  MediaMTX serves plain HTTP (a device behind the tunnel, as the bench) now
  starts its stream through the console's own address (`POST
  /api/v1/media/whep/<path>/whep`, own network only, passed to MediaMTX
  unchanged — the token is judged there as before); the player tries it last.
- **3A — the video server's log in plain words, and kept a week** (owner,
  2026-12-07). The monitor's video server card shows one event per happening
  (`GET /api/v1/logs/mediamtx?plain=1`): a camera dropping and coming back
  and why (scrambled data, unreachable, silent, password), quick drops
  merged, a viewing with its viewer and network, refused viewers and
  attempts on a camera that was not streaming grouped, recordings, a reader
  falling behind; what is happening now on top, routine lines counted, the
  raw lines one click away; filters, a search, and a Raw switch.
  `mediamtx.log` is rotated past 5 MB to `.1` and `.2` (about a week), checked
  once a minute, instead of being deleted at the next start.
- **3B — the route list is off on every device** (owner, 2026-12-04).
  `/docs` and `/openapi.json` stand outside the sign-in gate, and jetson.env
  had them on, so anyone on the home network could read the device's whole
  API map. `API_DOCS_ENABLED=false`; `tests/test_api_auth.py` keeps it so.

## 1.5.1 — 2026-11-28 (`dev_ceravis1.1`)

The one 1.1 branch keeps everything 1.1 had: the fleet agent's code, installer,
unit, tests and FMS protocol documents are back, exactly as on 399ca4d, and
the agent stays OFF (`FLEET_AGENT_ENABLED=false`): nothing installs or starts
it. ReID, face recognition and all of 1.5.0 are unchanged. A 1.1 package is
built from that branch (`make_release.sh --from dev_ceravis1.1`).

## 1.5.0 — 2026-11-28 (tag `v1.5.0`)

The last 1.1 release, and the last one with ReID and face recognition
(`dev_ceravis1.1`). Everything since 1.4.0:

- **Every app-server call is signed** (HMAC-SHA256 over a timestamp and the
  payload); no call carries the API key. The key signs only a device's very
  first sign-in; after it, the device's own key, renewed at each new
  assignment. A 2xx reply is used only when its signature matches (data
  replies may still be unsigned until the app server signs them:
  `CERAVIS_API_REQUIRE_SIGNED_REPLIES=false`).
- **The old public API key is retired**: no key in the code; a device gets the
  new one with `setup/install_api_key.sh --replace`.
- **The app server is `app.ceravishealth.in`** (the pilot server has no signed
  sign-in).
- **Removing the care recipient** needs a code sent to their email, then
  unassigns the device on the app server.
- **The patient is known by the device alone**: no user id is sent, kept or
  shown.
- **Three doors closed**: no edge_id in refusals, RTSP on loopback only, limits
  on sign-in codes.
- **The fleet agent is removed**; a device that has one loses it at its next
  install or update, and keeps its edge_id. (1.5.1 brings its code
  back on the 1.1 line, switched off.)
- Camera reader: a capture is released only by the thread that reads it.

Before installing it on a device: the new API key must be on the device, the
care recipient signs in once more, and the device talks to the production app
server from then on.

## 1.4.0 — 2026-11-16

83 changes since 1.3.0, among them: heartbeat v2 and the device's own logs,
removing a care recipient from a device, deleting an enrolment picture, the
offline release installer (`dist/CERAVIS`, `send_to_device.sh`),
`setup/promote_to_prod.sh`, and sign-in enforced on the server for every API
call.

## 1.3.0 — 2026-10-22

The first numbered version (`edge/VERSION`).
