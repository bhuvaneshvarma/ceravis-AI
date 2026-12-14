# Device health and logs — reference

What this device records about itself, where, and what every word means. It
ships with every release, so it is on every device next to the logs it explains.
The device's own health, part by part, is the application's report
`GET /api/v1/system/health` (on the device itself), described below. (The fleet
agent that used to record it every minute — `health.jsonl`, `events.jsonl`,
`fleet.jsonl` — was removed on 2026-11-23; old copies of those files on a
device are left as they were.)

## Where everything is

The data folder is `/var/lib/ceravis` on an installed device, or
`<repository>/edge/data` on a development clone (for example the bench).

| File | In | Written by | Holds | Kept |
|---|---|---|---|---|
| `incoming.jsonl` | `logs/` | edge app | every request **into** the device: writes and failures one line each, routine reads counted per minute | 10 MB × 6 files |
| `cloud_calls.jsonl` | data folder | edge app | every call **to** the CERAVIS app server (one line each) and every detection | the newest 300, past 1 MB |
| `ceravis_api_wire.jsonl` | data folder | edge app | the exact request and response of every app-server call (personal data: read on the device only); never the sign-in code, a key or sendOtp's `randomId` | the newest 1,500 calls, past 16 MB |
| `talkback_log.jsonl` | data folder | edge app | every talk-back session: who, which room, how long, audio quality; `access`: how the token check decided (`token`, `session`, `refused` with `why`), how the token came (`in`: `link` / `header`) and what it asked for, read from its payload (`token`: `act`, `cam`, `sub` — nothing else); `request.origin` = the caller's web origin; the call's edge_id kept as its last 6 characters, the access token never (personal data: on the device only) | 5 MB + 1 older file |
| `viewers.jsonl` | `logs/` | edge app | every live viewer: who (the token's `sub`), which room, from when to when, over which network, and every viewer turned away and why (personal data: on the device only) | 2 MB × 4 files |
| `playback.jsonl` | `logs/` | edge app | every recorded-video playback: who (the ticket's `sub`), which camera, from when to when, how many pieces and MB, how it ended; every refused opening and why (personal data: on the device only) | 2 MB × 4 files |
| `system.jsonl` | `logs/` | edge app | each system problem the device saw (a camera with no picture, a blank or covered picture, the AI stopped) and when it ended: `ts`, `state` (`problem` / `restored`), `camera`, `text`, `held_secs`. Never sent anywhere | 1 MB × 4 files |
| `mediamtx.log` | data folder | video server | the video server's own log; the monitor also shows it in plain words | 5 MB × 3 files (`.1`, `.2`): about a week |
| `boot_state.json` | data folder | edge app | this boot's id, why the device started, whether the app stopped cleanly | — |
| `edge_api.key` | data folder | edge app | this device's **app-server key**: signs every app-server call; made at the first confirmed sign-in, renewed at a sign-in after the device was unassigned, mode 0600 — never print it | for the device's life |
| `earlier_recipients/<when>/` | `logs/` | edge app | the call, wire, talk-back and live viewer logs of a care recipient removed from this device, with `recipient.json` saying whose — out of the console the next recipient sees, never sent anywhere | kept until deleted by hand |
| `identity.json` | `/var/lib/ceravis-fleet-agent` | the old fleet agent (removed) | where an enrolled device's `edge_id` came from; `setup/sync_edge_id.sh` still reads the edge_id in it. Holds a key — never print it | until the image is sealed |
| system journal | `journalctl` | every service | text logs: the app, frpc, NetworkManager, the kernel | 500 MB |

Every file in `logs/` follows one rule: past its size a file becomes `.1`,
`.1` becomes `.2` …, and the oldest is deleted — the disk never fills.

## How to read them

On the bench, its own monitor console (kept on the bench only, never in a
release; signed in like every page) shows every log live, by category, each
call with its request and response: `/ui/ui-testing/monitor.html` (it reads
`GET /api/v1/logs/{incoming|mediamtx|viewers|playback}`, the app-server call log and the
talk-back log). Its video server card reads `mediamtx.log` in plain words
(`GET /api/v1/logs/mediamtx?plain=1`): one event per happening — a camera
dropping and coming back and why, a viewing, viewers turned away, a recording —
what is happening now on top, routine lines counted, the raw lines one click
away; **Raw** shows the file's own lines. Both read a camera path without the
edge_id (`LOUNGE`, not `<edge_id>/LOUNGE`). On the device itself:

```bash
curl -s http://127.0.0.1:8000/api/v1/system/health | python3 -m json.tool | less   # every part, now
cd /var/lib/ceravis/logs                    # a development clone: <repository>/edge/data/logs
tail -n 40 incoming.jsonl                   # requests into the device, newest last
tail -n 20 viewers.jsonl                    # who watched live, who was turned away
tail -n 20 playback.jsonl                   # who watched recordings, who was turned away
```

The text logs:

```bash
journalctl -u ceravis -n 200 --no-pager                 # the CERAVIS application
journalctl -u frpc -n 100 --no-pager                    # the remote-access tunnel
journalctl -u NetworkManager -n 100 --no-pager          # the hotspot and the Ethernet
journalctl -k -n 100 --no-pager                         # the kernel (disk, memory, Wi-Fi driver)
```

A refused access token is one line of the application log — the action, the
call (its path never holds the edge_id) and the caller's web origin, the reason,
and what the token asked for: `act`, `cam`, `sub` (never the token, nothing else
of it). A token used a second time reads `repeat refused (this token was used
already)`; one past its `exp`, `expired (past its exp)`:

```
talk refused (WS /api/v1/talkback/LOUNGE/stream, origin https://app.example): not for talk — the token (link) says act=live cam=LOUNGE sub=u-5e4baf
talk refused (WS /api/v1/talkback/LOUNGE/stream, origin https://app.example): repeat refused (this token was used already) — the token (header) says act=talk cam=LOUNGE sub=u-5e4baf
```

The same refusal is written at most once a minute; every one is counted in
`/api/v1/system/health` "access". Each talk socket's own entry (`access`) holds
it every time. The web server's own lines (a call's link, a socket's accept
line) show `access_token=(hidden)`: the token itself is in no log.

How hard the device worked, minute by minute (the application writes both):

```bash
journalctl -u ceravis --since "-2 h" --no-pager | grep "load:"        # CPU, GPU, RAM, temperature, power, AI speed
journalctl -u ceravis --since "-2 h" --no-pager | grep "fps=.*frames="  # each camera's frame rate
```

A `load:` line reads `cpu=33% (busiest core 61%) gpu=52% ram=2510/7620MB
temp=57C power=9.6W net(in/out Mbit/s) enP8p1s0=2.0/0.2 wlP1p1s0=8.0/0.0 |
detection=7.9/s pose=11.6/s`: the board's load at that moment, each network
interface's traffic over the past minute (the cameras arrive on the hotspot,
uploads leave on the LAN) and each AI stage's inferences a second (0/s when
nobody was in view). `SYSTEM_LOAD_LOG_SECS` sets the interval (60; 0 = off).

## States

Every part — the device, the hardware, the networks, each service, each camera —
has one `state` and a `warnings` list (one plain sentence per problem; empty =
fine).

| State | Means |
|---|---|
| `operational` | working normally |
| `degraded` | working, but something needs attention — the warnings say what |
| `outage` | not working — the warnings say why |
| `disabled` | off on purpose or not installed (a camera switched off, no tunnel on a LAN-only home). Never a fault |
| `unknown` | cannot be checked right now (the CERAVIS app is not answering, so what only it sees is unknown) |

**The device** is in `outage` when it cannot watch over the person: the
application, the video server, AI detection or the camera hotspot is in
`outage`, or every camera that is switched on is. Otherwise it is `degraded`
when there is any warning, and `operational` when there is none.

## `GET /api/v1/system/health` — the application's report

| Part | Fields |
|---|---|
| `backend` | `version`, `commit`, `restart_needed` (newer code waits for a restart), `uptime_secs`, `device_id`, `recording` (`enabled`, `cameras_recording`), `storage` (`recordings_gb`, `retention_hours`, `oldest_segment`, `event_snapshots_gb`, `event_retention_days`) |
| `hardware` | from tegrastats: `gpu_load_pct`, `cpu_load_pct`, `temperature_c`, `board_power_w`, `over_current_events` (times the board slowed itself for drawing too much power), `last_boot` |
| `setup` | `care_recipient` (`assigned`, `not_assigned`), `cameras_added`; warns "no care recipient assigned yet", "no cameras added yet" — never names the person |
| `network.internet` | `connected`, `latency_ms` (to connect to the app server) |
| `network.uplink` | the Ethernet port: `interface`, `cable` (plugged in), `ip`, `gateway` (the router), `speed_mbps` |
| `network.hotspot` | `on`, `ssid`, `channel`, `frequency_mhz`, `width_mhz`, `tx_power_dbm`, `power_save` (must be `off`: on, it delays camera video), `devices` |
| `network.hotspot.devices[]` | each device on the hotspot: `mac`, `ip`, `hostname`, `signal_dbm` (now), `signal_avg_dbm`, `tx_retries` (frames resent), `tx_failed` (frames given up), `tx_bitrate_mbps` / `rx_bitrate_mbps` (link speed), `connected_secs`, `inactive_ms` |
| `ai` | `detector_running`, `last_analysis_age_secs` (since the detector last analysed a frame), `fall_detection` (falls and no-motion watched now, for everyone), `pipelines` (each AI stage: frames per second and time per frame) |
| `services` | `mediamtx` (`uptime_secs`, `restarts`), `app_server` (`recent_calls`, `recent_errors`, `last_call_ok`, `uploads_pending`, `oldest_pending_secs`), `tunnel` (`routes_edge_id`, `connected`), `time_sync` (`ntp_synchronized`, `timezone`) |
| `cameras[]` | `camera_id`, `name` (model), `room`, `enabled`, `state`, `stream` (`running`, `connecting`, `reconnecting`, `offline`, `error`), `fps`, `resolution`, `codec`, `profile`, `uptime_secs`, `reconnects`, `last_frame_age_secs`, `frames_captured`, `stream_ready`, `viewers`, `recording` (`on`, `writing_ok`, `newest_segment_age_secs`, `segments_last_hour`), `night_vision`, `ptz`, `wifi` (`ip`, `signal_dbm`, `tx_retries`, `tx_failed`, `tx_bitrate_mbps`, `connected_secs`) |

## `incoming.jsonl` — requests into the device

| `kind` | Fields |
|---|---|
| `request` | `method`, `path`, `query` (parameter NAMES only), `status`, `duration_ms`, `origin` (`fleet`: through the tunnel · `local`: this device · `lan`: the home network), `client` (its IP) |
| `polling` | `window_secs`, `requests` (`"GET /path": count`) — successful reads, counted |

## `viewers.jsonl` — who watched live video

Every live viewer shows a token; the video server asks the edge about each one.
A viewing is written when it ends (the edge follows the video server's session
list while anyone watches); a refusal at once. `session` is the video server's
number for the viewing, the one `mediamtx.log` prints as `[session …]`.

| `event` | Fields |
|---|---|
| `watched` | `camera`, `viewer` (the token's `sub`; `console` = this device's own console), `session`, `started_at`, `ended_at`, `watched_secs`, `connected` (the picture started), `network` (`hotspot`, `home network`, `internet`, `internet (relayed)` — never an address), `sent_mb`, `ended` (how: `closed by the viewer's app`, `the viewer left, or their connection dropped`, `the camera was not streaming`, `the CERAVIS app stopped` …), `token_in` (`header` = Authorization: Bearer, `link` = ?access_token=) |
| `refused` | `camera`, `reason` (`no access token`, `repeat refused (this token was used already)`, `expired (past its exp)`, `for another camera`, `signature does not match` …), `viewer` (when the token was sealed by this device's key), `session`, `token_in`, `page` (the video server's own player page was opened, not a stream) |

## `playback.jsonl` — who watched recorded video

A ticket opens a playback SESSION; the player then reads the playlist and the
pieces with the session's key. A playback is written when its session ends; a
refused opening at once. `GET /api/v1/logs/playback` (the monitor's "Playback
viewers" card) also puts the playbacks open now on top, as `"event":"playing"`
lines (no key; `idle_secs` = since its last request) — they are not in the file.
Every line has `stage` (`opening` = the ticket call, `session` = the session
playlist or a piece), `request` (method, path with the key hidden, `via` tunnel
or home network, `origin`, `ticket_in`, `ticket_says` {act, cam, sub} — never
the ticket) and `response` (status, body). `"event":"failed"` = an opening the
ticket let in that could not play (no camera, no footage, wrong edge_id); a
"played" line also counts `reads` (playlist re-reads) and `missing` (pieces not
found). The key and the ticket are never written (in every
log a session path reads `/session/(hidden)/`).

| `event` | Fields |
|---|---|
| `played` | `camera`, `viewer` (the ticket's `sub`; `console` = this device's own console), `via` (`token` · `session`), `started_at`, `ended_at`, `watched_secs` (opening to last request), `pieces` (video pieces sent), `sent_mb`, `ended` (`unused for 5 minutes`, `its 4-hour limit`, `the CERAVIS app stopped`, `too many playbacks open: the longest unused closed`) |
| `refused` | `camera`, `reason` (`no access token`, `repeat refused (this token was used already)`, `expired (past its exp)`, `for another camera` …) |

## Why the device last started (`last_boot`)

| Reason | Means |
|---|---|
| `scheduled_reboot` | the nightly reboot |
| `manual_reboot` | a person rebooted it from CERAVIS (password-gated) |
| `system_restart` | an orderly shutdown outside CERAVIS: an engineer, an update |
| `unexpected_restart` | **no orderly shutdown: a power cut or a system crash** — a warning for 15 minutes after it |
| `unknown` | the first start after installation |

## Limits that raise a warning

| What | Warning at |
|---|---|
| memory used | ≥ 90 % |
| a disk (system, data) | ≥ 90 % full; switched to read-only |
| temperature | ≥ 85 °C (`THERMAL_WARN_C`) |
| power | over-current: the board slowed itself (the power supply is too weak) |
| a camera's Wi-Fi signal | below −75 dBm |
| AI detection | not running, or no frame analysed for 2 minutes while cameras deliver video |
| uploads to the app server | the oldest waiting 15 minutes |

Wi-Fi signal (dBm, closer to 0 is stronger): above −60 strong · −60 to −70
good · −70 to −75 fair · below −75 weak (frames drop, then the camera
disconnects).

## Never recorded

Passwords, keys, tokens, camera credentials or RTSP addresses with credentials,
request or response bodies of calls into the device, query-parameter values,
snapshots. A live viewer is named only by their token's `sub`. The care
recipient's details appear only in the app-server wire log and the talk-back
log, which never leave the device; when the care recipient is removed these,
and the live viewer log, are set apart under `logs/earlier_recipients/`.
