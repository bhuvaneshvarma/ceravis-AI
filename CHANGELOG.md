# Changelog

What each CERAVIS edge version holds. The version is `edge/VERSION`; the
branches are explained in `CLAUDE.md` ("Branches").

## 1.5.0 + key rule — 2026-11-29 (`prod_ceravis2.0`)

**3F — the device key changes only for a new care recipient** (owner,
2026-11-29). A randomId from sendOtp is taken only at the first sign-in,
after the care recipient was removed, at a hand-over, or by a device with
no key yet. The care recipient already on the device (account.json)
signing in again, or asking for a removal code, keeps the key: a randomId
then is ignored and logged. A server that renews without keeping the new
key can no longer strand a device.

## 1.5.0 — 2026-11-28 (`prod_ceravis1.1`, tag `v1.5.0`)

The last 1.1 release, and the last one with ReID and face recognition
(`dev1_ceravis1.1`). Everything since 1.4.0:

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
  install or update, and keeps its edge_id. The agent is archived on
  `fleet_agent_ceravis1.1`.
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
