# Branch `bench_video_decoder_fix`: the AI's video decoder fix (parked)

**Status (owner, 2026-12-18): parked on purpose.**
- Not in `dev_ceravis2.0`, `bench_ceravis2.0` or `prod_ceravis2.0`.
- Not in any release package.
- Not on any device.

It waits here until the owner decides to take it, in full or in part.

## In one paragraph

The bench (the office Jetson) crashed at start-up, and it often decoded camera video on the CPU
instead of the GPU. Both problems come from the AI's camera reader
(`edge/ingestion/rtsp_reader.py`), and the office Wi-Fi brings them out. This branch fixes the
reader.

The client devices checked on 2026-12-18 did **not** have these problems:
- they decode on the GPU every time;
- client2 never crashed.

So the fix is kept apart instead of being shipped.

## What happened on the bench

| Problem | What we saw | Cause |
|---|---|---|
| **Start-up crash** (`ceravis.service: … status=11/SEGV`) | 17 crashes from 2026-12-02 to 12-14 (9 on 12-14), 1 more on 12-18. The app is down about 8 s each time, about 25 s when it crashes three starts in a row. systemd always brings it back. | At start, MediaMTX answers the AI's readers with 401: its access check asks the app, which is not serving yet. Both GPU opens fail, and both readers fall back to `cv2.VideoCapture(url)` at the same moment. With no library named, OpenCV tries every one in turn: FFmpeg, GStreamer, image files (the `CAP_IMAGES: can't find starting number` log line), then **gPhoto2**. gPhoto2 loads its plugins with a loader that is not thread-safe, so two readers inside it at once crash the process. Proven with gdb and reproduced: two threads crashed 5/5; one thread, or FFmpeg named, survived. |
| **On the CPU instead of the GPU** | Since 12-01: GPU 6,583 opens, CPU 4,270 (about 40 %). Since 12-17: 933 CPU against 278 GPU. The lounge ran at about 7.5 fps on the CPU, and the 4K camera's AI ran 21–28 s behind live on the CPU. | The office Wi-Fi drops the cameras many times a day. A GPU (GStreamer) open started during a drop can hang. After **two** hung opens the old code never tried the GPU again until the next restart. Its "try the GPU again every 2 min" step could only land on the CPU again. |

## Why the clients did not have it (checked 2026-12-18)

| Device | Code / OpenCV | Crashes | Fallback reached (`CAP_IMAGES`) | Opens |
|---|---|---|---|---|
| bench | 2.0 dev clone, OpenCV **4.5.4 (Ubuntu apt)** | 18 | many | GPU 6,583 · CPU 4,270 |
| client2 | 1.2.0.1, OpenCV **4.8.0 built on the device** | **0** | 3 | **GPU 46 · CPU 0** |
| client1 | 1.1, OpenCV 4.8.0 built on the device | none seen | 6 (mostly the 03:30–03:45 refresh) | **GPU 16 · CPU 0** |
| prodtest | — | not checked (off the network) | | |

The clients avoid both problems for two reasons:

1. **Their OpenCV is different.** They reach the same risky fallback, but their self-built
   OpenCV 4.8.0 stops before gPhoto2, so it never crashed. Only Ubuntu's OpenCV goes on to gPhoto2.
2. **Their cameras are steady.** Few drops means no hung GPU opens, so nothing pushes them to the
   CPU.

So the bench's trouble is mostly **its office network plus its OpenCV build**, not the clients.

## What this branch changes

All in `edge/ingestion/rtsp_reader.py`, plus one read in `edge/api/ai_routes.py`.

| Part | Change | Who it really helps |
|---|---|---|
| 1. Crash fix | The fallback opens `cv2.VideoCapture(url, cv2.CAP_FFMPEG, …)`, with FFmpeg named, so it never reaches gPhoto2. Open / read limits are 15 s / 5 s (they were 30 s each). | The bench, and any future device with Ubuntu's OpenCV. A 1-line idea. |
| 2. GPU comes back | Only GStreamer opens that hung in the last 10 min and are still stuck skip the GPU; FFmpeg hangs never count. The CPU really retries the GPU every 2 min. 4 stuck opens ask for one clean restart (exit 75). | Any home whose camera drops during an open. Rare on the clients today. |
| 3. Wait, don't fall | If the GPU open failed because MediaMTX lost the stream, the reader waits for the stream instead of opening the CPU. | Unsteady networks (the bench). |
| 4. CPU keeps up (R1) | FFmpeg takes every frame and converts only those the AI uses. The lag is read from the frames' timestamps; more than 3 s behind for 5 s means a reconnect to catch up. | Only while on the CPU. |
| 5. Visibility (R3) | `GET /api/v1/ai/decoders` (behind the console sign-in), for the bench's own ui-testing monitor only, which is not in git. | Bench diagnostics. |

Tests: `tests/test_ai_reader_decode.py` (47 checks, new) and `tests/test_backbone_lifecycle.py`.
The full suite passed 62/62 on 2026-12-18. On the bench, in a test process, the 4K living room
opened on the GPU (`hw-gst-h265`) and stayed there.

## If it is taken later

The owner discussed three ways, on 2026-12-18:
- **A** — part 1 only;
- **B** — parts 1 + 2 (the realistic client risk);
- **C** — all of it.

Whichever is chosen: start a work branch from the latest `dev_ceravis2.0`, cherry-pick or trim
this commit, and run the full suite. Then follow the usual flow: dev → bench → (owner) prod →
release.

To make the bench as calm as the clients, the real fix is **the office network** (camera
placement, Wi-Fi channel), not more code.

## History

- 2026-12-01: MediaMTX audit on the bench. The CPU lag and the "stuck on the CPU" problem were
  found. R1–R3 were written (local commit `9a9e258`, kept off GitHub).
- 2026-12-14: a side session proved the start-up crash (gdb, repro) and wrote the one-line fix
  (local branch `fix/reader-open-ffmpeg`, not merged).
- 2026-12-18: client1, client2 and the bench were checked. R1–R3, the crash fix and two GPU-first
  rules were rebuilt as one commit (`55538a2`) and tested. The owner chose to park it on this
  branch, outside dev, bench, prod and the packages.
