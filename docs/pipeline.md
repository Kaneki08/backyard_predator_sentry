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

## Files

| File | What it is |
|---|---|
| `sentry_config.py` | Every rule and number in one place (classes, thresholds, timings, port) |
| `sentry_policy.py` | `SprayPolicy`: the spray rules, no hardware, fully unit tested |
| `tests/test_policy.py` | 10 pytest cases for the rules |
| `pi_client.py` | Runs on the Pi: capture, send, IDLE/ACTIVE, rules, valve, telemetry |
| `detect_server.py` | Runs on the laptop: detector endpoint, dashboard host, event log |
| `dashboard/` | The page: `index.html` layout, `style.css` Cerberus colors, `app.js` logic |
| `data/` | Created at runtime: `sentry.db` event log and `events/<id>.jpg` clips (gitignored) |

## Telemetry the Pi sends with every frame

mode, armed, valve (open / closed / locked), decision text, confirmation count,
person lock seconds left, spray count, last spray label, last test spray result,
last round trip, send rate, camera capture time, JPEG size, CPU temperature,
CPU clock, load, memory, disk, WiFi signal, WiFi power save, server time for the
last frame, uptime, power and throttle flags
(`vcgencmd get_throttled`), plus placeholders for aim, tilt sensor and arm switch.

The server adds: frames per second received, round trip last / average / 95th
percentile / worst, server time, model inference time, network share
(round trip minus server time), last frame age, Pi address.

## Latency

What the Pi link numbers mean:

| Number | What it covers |
|---|---|
| Round trip | Pi sends a frame and gets the boxes back (capture not included) |
| Network share | Per frame: round trip minus server time. The WiFi both ways |
| Upload read | Reading the JPEG off the socket (the tail of the upload, part of the network share) |
| Server time | Decode, YOLO, build the reply on the laptop |
| Model inference | YOLO alone, inside server time |

If round trip spikes, compare the 95% rows: high network with steady server time
means WiFi; high server time means the laptop.

What keeps it low:

* **WiFi power save off on the Pi.** With it on, the radio dozes between frames
  and replies stall for up to a second. `pi_client.py` turns it off at startup
  (`sudo iw dev wlan0 set power_save off`) and the dashboard shows the state.
  To make it permanent across reboots:
  `sudo nmcli connection modify "<wifi name>" 802-11-wireless.powersave 2`
* **One kept alive connection** (`requests.Session`), so frames skip the TCP handshake.
* **Replies sent right away** (TCP_NODELAY on the server), and event log writes
  happen on a background thread, never before the reply.
* **Model warmed up** when the server starts, so the first frame isn't slow.
* If the laptop is on WiFi too, turn off power saving for its WiFi adapter
  (Windows: Device Manager, adapter, Power Management) or plug it into Ethernet.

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
56 of 56 checks passed.
