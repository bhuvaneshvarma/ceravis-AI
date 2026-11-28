# Changelog

What each CERAVIS edge version holds. The version is `edge/VERSION`; the
branches are explained in `CLAUDE.md` ("Branches").

## 2.0.0 — in development (`dev_ceravis2.0`)

Everyone is "a person": a fall by anyone on any camera alerts, with no ReID,
no face recognition and no enrolment (they stay on `dev_ceravis1.1`). Each
phase is listed here by its code as it lands.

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

- **3F stop-gap (2026-11-28, temporary):** `CERAVIS_API_DATA_CALLS_API_KEY=true`
  in `jetson.env`. The data calls (saveCamera, saveAlert, saveSnapshot,
  recordings/event …) carry the API key in `X-API-Key`, unsigned, as 1.4.0 did,
  because after a re-sign-in the app server refuses the device key it has just
  confirmed. Sign-in stays signed, so a stranded device cannot sign in until the
  app server resets its key. Set it back to `false` once the app server keeps
  a renewed key.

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
