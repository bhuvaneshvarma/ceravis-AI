# Changelog

What each CERAVIS edge version holds. The version is `edge/VERSION`; the
branches are explained in `CLAUDE.md` ("Branches").

## 1.5.1 + key rule — 2026-11-29 (`dev_ceravis1.1`)

**3F — the device key changes only for a new care recipient** (owner,
2026-11-29). A randomId from sendOtp is taken only at the first sign-in,
after the care recipient was removed, at a hand-over, or by a device with
no key yet. The care recipient already on the device (account.json)
signing in again, or asking for a removal code, keeps the key: a randomId
then is ignored and logged. A server that renews without keeping the new
key can no longer strand a device.

## 1.5.1 + night without recognition — 2026-11-29 (`dev_ceravis1.1`)

The owner's call: night recognition did not give good results, so **an
infrared camera recognises nobody**, and whoever falls or moves there is
reported. Daytime (colour cameras) is unchanged: ReID, face, the lock and the
recipient's own events work exactly as before.

- On a camera streaming infrared there is no ReID, no face and no lock. A lock
  held when the lights go out is released there, and that camera's identities
  are cleared.
- Everyone an infrared camera sees is "a person":
  - a **fall** by anyone alerts. It carries no recipient id, and the cloud
    gate lets it through (`Event.anyone`);
  - **no-motion** runs for each person on their own clock (no transition only
    while exactly one person is seen on infrared);
  - anyone moving is a `person_motion_snapshot`, "Person moving in …", never
    "Visitor moving";
  - texts say "with another person", never "the care recipient".
- Removed:
  - the infrared gallery (`embeddings_ir.npy`, `adaptive_ir.npy`; files an
    older version left are never read), the monochrome embedding and every
    modality tag;
  - the night hold / rejoin / context-identity lock and the lock basis
    (`identity_basis` in `/ai/state`);
  - the visitor night hold and every `night_*` identity setting.
- Kept: `ingestion/illumination.py` (which camera is on infrared) and the
  night rule set, which now holds only the infrared crop-sharpness gate. The
  pose runner files each skeleton under its track.
- **Power mode 15W** by default (`tune_os.sh`, `install.sh`): the bench counted
  ~10,800 over-current events in 3 days at 25W.

## 1.5.1 + 3F stop-gap — 2026-11-28 (`dev_ceravis1.1`, temporary)

`CERAVIS_API_DATA_CALLS_API_KEY=true` in `jetson.env`: the data calls (saveCamera,
saveAlert, saveSnapshot, recordings/event …) carry the API key in `X-API-Key`,
unsigned, as 1.4.0 did, because after a re-sign-in the app server refuses the
device key it has just confirmed (prodtest, 2026-11-28). Sign-in stays signed,
so a stranded device cannot sign in until the app server resets its key. Set
it back to `false` once the app server keeps a renewed key.

## 1.5.1 — 2026-11-28 (`dev_ceravis1.1`)

The one 1.1 branch keeps everything 1.1 had: the fleet agent's code, installer,
unit, tests and FMS protocol documents are back, exactly as on 399ca4d, and
the agent stays OFF (`FLEET_AGENT_ENABLED=false`): nothing installs or starts
it. ReID, face recognition and all of 1.5.0 are unchanged. A 1.1 package is
built from this branch (`make_release.sh --from dev_ceravis1.1`).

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
  back, switched off.)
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
