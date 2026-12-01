# Sentry pipeline: Pi, server, dashboard

## Who does what

```
 Pi 5 (yard, tripod)                    Laptop (server)                      Browser (laptop or phone)
 ───────────────────                    ───────────────                      ─────────────────────────
 pi_client.py                           detect_server.py                     dashboard/ (index.html, app.js)
  camera -> JPEG                         POST /detect
  + telemetry (health, mode, valve) ──▶   run YOLO (ml/detect.py)
                                          log events (SQLite)
  boxes + armed + test_spray_id   ◀──    reply
  spray rules (sentry_policy.py)                                             every 150 ms
  drive valve (simulated for now)        GET /api/state          ◀───────── everything on the page
                                          GET /api/frame/<id>.jpg ◀───────── the newest frame
                                          GET /api/events         ◀───────── event log + tonight counts
                                          POST /api/command       ◀───────── Arm, Disarm, Test spray
```

The Pi always starts the conversation. A dashboard command waits on the server
and rides back to the Pi in the reply to its next frame (so it reaches the Pi
within 1 s in IDLE, faster in ACTIVE).

The spray decision lives on the Pi, never on the server or the page:
no fresh reply = no spray, person in view = valve locked + 10 s hold,
3 matching frames to confirm, 5 s cooldown, test spray still obeys all of it.

## The contract (locked, v0.1)

Everything else can change (model size, network, dashboard) as long as this stays the same.

**Pi → server:** `POST /detect`, multipart form
| Field | Type | Meaning |
|---|---|---|
| `image` | JPEG file | 640x480 frame |
| `frame_id` | int | counts up from 0 every time the Pi client starts |
| `capture_time` | float | Pi clock when the frame was taken (for aiming later) |
| `telemetry` | JSON string | the Pi's status, see below (optional) |

**Server → Pi:** JSON
| Field | Type | Meaning |
|---|---|---|
| `frame_id`, `capture_time` | echoed back | so the Pi knows which frame the boxes belong to |
| `detections` | list of `{label, confidence, bounding_box: [x1, y1, x2, y2]}` | pixels in the 640x480 frame |
| `armed` | bool | what the owner wants |
| `test_spray_id` | int | goes up by one per test spray request |
| `server_ms` | float | time the server spent on this frame |

Changing the contract means changing both sides in the same commit and bumping the version here.

## Latency: where one round trip goes

```
 Pi captures ──▶ [open connection] ──▶ upload JPEG ──▶ server: decode + YOLO + JSON ──▶ reply ──▶ Pi
                  removed in v0.1       ~JPEG KB         "Server time" on dashboard
                  (kept open Session)   over WiFi        ("Model inference" is inside it)
 └──────────── "Camera capture" ─┘     └──────────────── "Round trip" on dashboard ─────────────┘
```

Dashboard "Network share" = round trip minus server time = the WiFi part.

| Fix | Where | Helps with |
|---|---|---|
| Keep one connection open (`requests.Session`) | `pi_client.py` (done) | one less WiFi trip per frame |
| Turn off Pi WiFi power saving | Pi command (dashboard shows it) | random 100+ ms spikes |
| Better network: apartment router or hotspot, not campus WiFi | setup | the network share |
| Warm up the model at startup | `detect_server.py` (done) | slow first frame |
| Run the model on the GPU (`MODEL_DEVICE = "mps"` on Apple Silicon) | `sentry_config.py` | server time, and lets us afford a bigger model |
| Lower `JPEG_QUALITY` | `sentry_config.py` | upload time on weak WiFi |

## Picking the model size

`python tools/bench_models.py` times yolo26n, s and m on CPU and GPU on the
server machine using a real yard frame. Pick the biggest size whose p95 still
leaves room for the network inside the 300 ms budget, then set `MODEL_WEIGHTS`
and `MODEL_DEVICE` in `sentry_config.py`. Bigger stock models mostly detect
people, pets and birds better (the safety side). Predator classes only arrive
when we fine tune, and we fine tune the size we pick here.

## Files

| File | What it is |
|---|---|
| `sentry_config.py` | Every rule and number in one place (classes, thresholds, timings, port) |
| `sentry_policy.py` | `SprayPolicy`: the spray rules, no hardware, fully unit tested |
| `tests/test_policy.py` | 10 pytest cases for the rules |
| `pi_client.py` | Runs on the Pi: capture, send, IDLE/ACTIVE, rules, valve, telemetry |
| `detect_server.py` | Runs on the laptop: detector endpoint, dashboard host, event log |
| `dashboard/` | The page: `index.html` layout, `style.css` Cerberus colors, `app.js` logic |
| `tools/bench_models.py` | Times each YOLO26 size on the server machine to pick one |
| `data/` | Created at runtime: `sentry.db` event log and `events/<id>.jpg` clips (gitignored) |

## Telemetry the Pi sends with every frame

mode, armed, valve (open / closed / locked), decision text, confirmation count,
person lock seconds left, spray count, last spray label, last test spray result,
last round trip, send rate, camera capture time, JPEG size, CPU temperature,
CPU clock, load, memory, disk, WiFi signal, WiFi power saving, uptime, power and
throttle flags (`vcgencmd get_throttled`), plus placeholders for aim, tilt sensor
and arm switch.

The server adds: frames per second received, round trip last / average / 95th
percentile / worst, server time, model inference time, network share
(round trip minus server time), last frame age, Pi address.

## Run it

Laptop:
```
python detect_server.py
```
It prints the dashboard address and the exact command for the Pi.

Pi:
```
cd ~/backyard_predator_sentry && git pull
python3 pi_client.py <laptop IP>
```

Open `http://localhost:4000` on the laptop, or `http://<laptop IP>:4000` on a
phone on the same WiFi. Sentry starts disarmed.

Demo stand in predator: a teddy bear (COCO has no raccoon class yet).

## How it was tested

Full run with the real server, the real Pi client and the real dashboard in
Chromium, with a fake camera and fake YOLO that act out scenes:
empty yard, teddy bear while disarmed, arm, spray, person walks in, test spray
refused, lock hold, lock release, test spray fired, dog, chicken, box at the
frame edge, disarm, Pi drops off, Pi reconnects, phone layout, server stops.
57 of 57 checks passed, three runs in a row (v0.1, after fixing a button redraw race).
