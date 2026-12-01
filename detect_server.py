"""Sentry server: runs the detector for the Pi and serves the owner dashboard.

Run it on the laptop:   python detect_server.py
Dashboard:              http://localhost:4000

Who talks to it:
  * The Pi        POST /detect           a frame + telemetry in, boxes + commands out
  * The dashboard GET  /api/state        everything the page shows, polled ~5 times a second
                  GET  /api/frame/<id>   the JPEG for one frame
                  GET  /api/events       the event log (SQLite) + counts for tonight
                  POST /api/command      arm, disarm, test spray

The Pi always starts the conversation. Dashboard commands wait in `state`
and ride back to the Pi on the reply to its next frame.
"""

import io
import json
import logging
import queue
import socket
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_from_directory
from PIL import Image
from werkzeug.serving import WSGIRequestHandler

import sentry_config as cfg
from ml.detect import detect

ROOT = Path(__file__).resolve().parent
DASHBOARD_DIR = ROOT / "dashboard"
EVENTS_DIR = ROOT / "data" / "events"     # one JPEG per event (gitignored)
DB_PATH = ROOT / "data" / "sentry.db"     # the event log (gitignored)
REAPPEAR_GAP_S = 5.0                      # a class must be gone this long to count as a new sighting
FRAMES_KEPT = 8                           # recent JPEGs kept in memory for the dashboard

app = Flask(__name__, static_folder=str(DASHBOARD_DIR), static_url_path="/static")
lock = threading.Lock()   # Flask handles requests on several threads, so shared state needs a lock

state = {
    "started": time.time(),
    "frames_received": 0,
    "last_received": None,     # server clock time of the last frame (never compare Pi and laptop clocks)
    "last_frame_id": None,
    "frame_size": [640, 480],
    "detections": [],
    "telemetry": {},
    "pi_address": None,
    "armed_wanted": False,     # starts disarmed: the owner arms it on purpose
    "test_spray_id": 0,        # goes up by one per test spray; the Pi runs each id once
    "events_version": 0,       # goes up when the event log changes, so the page knows to refetch
    "last_spray_count": 0,
    "last_print": 0.0,
}
frames = OrderedDict()                 # frame_id -> JPEG bytes
round_trips = deque(maxlen=300)        # measured by the Pi, whole trip
server_times = deque(maxlen=300)       # time this server spent processing each frame (decode, model, reply)
upload_times = deque(maxlen=300)       # time spent reading the upload body (the tail of the WiFi upload)
network_times = deque(maxlen=300)      # per frame: the Pi's round trip minus our processing time
inference_times = deque(maxlen=300)    # time the model alone took
receive_times = deque(maxlen=120)      # for frames per second (we only use the last 5 s)
last_seen = {}                         # label -> last time it was in a frame
event_queue = queue.Queue()            # events waiting to be written, so disk never delays a reply


# ---------- Event log (SQLite) ----------

def db():
    return sqlite3.connect(DB_PATH)


def init_db():
    EVENTS_DIR.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY,
                t REAL, kind TEXT, label TEXT, confidence REAL,
                action TEXT, frame_id INTEGER, has_image INTEGER)"""
        )


def log_event(kind, label, action, confidence=None, frame_id=None, jpg=None):
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO events (t, kind, label, confidence, action, frame_id, has_image) VALUES (?,?,?,?,?,?,?)",
            (time.time(), kind, label, confidence, action, frame_id, 1 if jpg else 0),
        )
        event_id = cur.lastrowid
    if jpg:
        (EVENTS_DIR / f"{event_id}.jpg").write_bytes(jpg)
    with lock:
        state["events_version"] += 1
    print(f"[event] {label}: {action}")


def event_writer():
    """Background thread: writes queued events to SQLite and disk, off the Pi's request path."""
    while True:
        args = event_queue.get()
        try:
            log_event(*args)
        except Exception as error:   # a bad write must not kill the thread
            print(f"[event] write failed: {error}")


# ---------- Small helpers ----------

def stats(values):
    """Last, average, 95th percentile and worst of a list of numbers."""
    if not values:
        return {"last": None, "avg": None, "p95": None, "worst": None}
    ordered = sorted(values)
    return {
        "last": round(values[-1], 1),
        "avg": round(sum(values) / len(values), 1),
        "p95": round(ordered[int(0.95 * (len(ordered) - 1))], 1),
        "worst": round(ordered[-1], 1),
    }


def action_for(label, armed):
    group = cfg.group_of(label)
    if group == "predator":
        return "Confirming" if armed else "Logged (disarmed)"
    if group == "pet":
        return "Alert only"
    if label in cfg.SAFE_MODE:
        return "Valve locked"
    return "Never sprayed"


def lan_ip():
    """This laptop's address on the WiFi (what the Pi should send to)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))   # UDP connect sends nothing, it just picks the right network card
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# ---------- The Pi's endpoint ----------

@app.route("/detect", methods=["POST"])
def detect_endpoint():
    received = time.time()
    t0 = time.perf_counter()

    # Reading the form pulls the rest of the upload off the socket, so this part is mostly WiFi
    form = request.form
    jpg = request.files["image"].read()
    upload_ms = (time.perf_counter() - t0) * 1000
    t0 = time.perf_counter()

    frame_id = int(form["frame_id"])
    capture_time = float(form["capture_time"])
    telemetry = json.loads(form.get("telemetry", "{}"))   # older clients send none
    image = Image.open(io.BytesIO(jpg))

    t1 = time.perf_counter()
    detections = detect(image)
    inference_ms = (time.perf_counter() - t1) * 1000

    new_events = []
    with lock:
        gap = None if state["last_received"] is None else received - state["last_received"]
        state["frames_received"] += 1
        state["last_received"] = received
        state["last_frame_id"] = frame_id
        state["frame_size"] = list(image.size)
        state["detections"] = detections
        state["telemetry"] = telemetry
        state["pi_address"] = request.remote_addr
        frames[frame_id] = jpg
        while len(frames) > FRAMES_KEPT:
            frames.popitem(last=False)

        receive_times.append(received)
        inference_times.append(inference_ms)
        upload_times.append(upload_ms)
        last_rtt, last_srv = telemetry.get("last_rtt_ms"), telemetry.get("last_server_ms")
        if last_rtt is not None:
            round_trips.append(last_rtt)
            if last_srv is not None:   # both describe the same (previous) frame
                network_times.append(max(0.0, last_rtt - last_srv))

        # Events: link came back after a gap
        if gap is not None and gap > cfg.OFFLINE_AFTER_S:
            new_events.append(("link", "Pi link", f"Back after {gap:.1f} s", None))

        # Events: a class shows up after being gone for a while
        armed = telemetry.get("armed", state["armed_wanted"])
        best = {}
        for d in detections:
            if d["label"] in cfg.WAKE_CLASSES and d["confidence"] > best.get(d["label"], 0):
                best[d["label"]] = d["confidence"]
        for label, conf in best.items():
            previous = last_seen.get(label)
            if previous is None or received - previous > REAPPEAR_GAP_S:
                new_events.append(("seen", label, action_for(label, armed), conf))
            last_seen[label] = received

        # Events: the Pi reports a new burst
        spray_count = telemetry.get("spray_count", 0)
        if spray_count < state["last_spray_count"]:
            state["last_spray_count"] = spray_count     # the Pi restarted, its counter reset
        if spray_count > state["last_spray_count"]:
            state["last_spray_count"] = spray_count
            test = telemetry.get("last_spray_was_test", False)
            label = telemetry.get("last_spray_label", "target")
            new_events.append(("spray", "Test" if test else label,
                               "Test spray" if test else "Sprayed", None if test else best.get(label)))

        reply = {
            "frame_id": frame_id,
            "capture_time": capture_time,
            "detections": detections,
            "armed": state["armed_wanted"],
            "test_spray_id": state["test_spray_id"],
        }
        server_ms = (time.perf_counter() - t0) * 1000
        server_times.append(server_ms)
        reply["server_ms"] = round(server_ms, 1)

        # One summary line every 5 s instead of one line per request
        if received > state["last_print"] + 5:
            state["last_print"] = received
            rtt = stats(list(round_trips))
            print(f"[server] frame {frame_id} | {len(detections)} boxes | rtt avg {rtt['avg']} ms, "
                  f"worst {rtt['worst']} ms | model {inference_ms:.0f} ms | mode {telemetry.get('mode', '?')}")

    for kind, label, action, conf in new_events:
        event_queue.put((kind, label, action, conf, frame_id, jpg))

    return jsonify(reply)


# ---------- The dashboard's endpoints ----------

@app.route("/")
def dashboard():
    return send_from_directory(DASHBOARD_DIR, "index.html")


@app.route("/api/state")
def api_state():
    now = time.time()
    with lock:
        last = state["last_received"]
        age = None if last is None else now - last
        online = age is not None and age < cfg.OFFLINE_AFTER_S
        times = [t for t in receive_times if t > now - 5]   # recent window, so IDLE/ACTIVE changes show fast
        fps = 0.0
        if online and len(times) > 1 and times[-1] > times[0]:
            fps = (len(times) - 1) / (times[-1] - times[0])
        rtts = list(round_trips)
        rtt = stats(rtts)
        rtt["history"] = rtts[-60:]
        srv = stats(list(server_times))
        net = stats(list(network_times))
        snapshot = {
            "server_time": now,
            "server_uptime_s": now - state["started"],
            "has_frames": state["frames_received"] > 0,
            "pi_online": online,
            "last_frame_age_s": None if age is None else round(age, 2),
            "frames_received": state["frames_received"],
            "frame_id": state["last_frame_id"],
            "frame_size": state["frame_size"],
            "detections": state["detections"],
            "telemetry": state["telemetry"],
            "pi_address": state["pi_address"],
            "armed_wanted": state["armed_wanted"],
            "test_spray_id": state["test_spray_id"],
            "events_version": state["events_version"],
            "receive_fps": round(fps, 1),
            "rtt": rtt,
            "server_ms": srv,
            "inference_ms": stats(list(inference_times)),
            "upload_ms": stats(list(upload_times)),
            "network": net,
            "network_ms": net["avg"],
            "model": cfg.MODEL_LABEL,
            "config": {
                "predators": sorted(cfg.PREDATORS),
                "alert_only": sorted(cfg.ALERT_ONLY),
                "never_spray": sorted(cfg.NEVER_SPRAY),
                "confirm_frames": cfg.CONFIRM_FRAMES,
                "person_hold_s": cfg.PERSON_HOLD_S,
                "person_conf": cfg.PERSON_CONF,
                "predator_conf": cfg.PREDATOR_CONF,
                "burst_s": cfg.BURST_S,
                "cooldown_s": cfg.SPRAY_COOLDOWN_S,
                "budget_ms": cfg.LATENCY_BUDGET_MS,
                "offline_after_s": cfg.OFFLINE_AFTER_S,
            },
        }
    return jsonify(snapshot)


@app.route("/api/frame/<int:frame_id>.jpg")
def api_frame(frame_id):
    with lock:
        jpg = frames.get(frame_id)
    if jpg is None:
        abort(404)
    return app.response_class(jpg, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


@app.route("/api/events")
def api_events():
    since = time.time() - 12 * 3600   # "tonight" = the last 12 hours
    with db() as conn:
        rows = conn.execute(
            "SELECT id, t, kind, label, confidence, action, frame_id, has_image FROM events ORDER BY id DESC LIMIT 50"
        ).fetchall()
        counts = conn.execute(
            """SELECT
                 SUM(action = 'Sprayed'), SUM(action = 'Alert only'),
                 SUM(action IN ('Valve locked', 'Never sprayed'))
               FROM events WHERE t > ?""",
            (since,),
        ).fetchone()
    keys = ["id", "t", "kind", "label", "confidence", "action", "frame_id", "has_image"]
    return jsonify({
        "events": [dict(zip(keys, row)) for row in rows],
        "counts": {"sprays": counts[0] or 0, "alerts": counts[1] or 0, "locks": counts[2] or 0},
    })


@app.route("/api/events/<int:event_id>.jpg")
def api_event_image(event_id):
    return send_from_directory(EVENTS_DIR, f"{event_id}.jpg")


@app.route("/api/command", methods=["POST"])
def api_command():
    action = (request.get_json(silent=True) or {}).get("action")
    with lock:
        if action == "arm":
            state["armed_wanted"] = True
        elif action == "disarm":
            state["armed_wanted"] = False
        elif action == "test_spray":
            if not state["armed_wanted"]:
                return jsonify(ok=False, message="Arm Sentry first."), 409
            state["test_spray_id"] += 1
        else:
            return jsonify(ok=False, message="Unknown command."), 400
        reply = {"ok": True, "armed": state["armed_wanted"], "test_spray_id": state["test_spray_id"]}
    labels = {"arm": "Armed", "disarm": "Disarmed", "test_spray": "Test spray requested"}
    event_queue.put(("control", "Owner", labels[action]))
    return jsonify(reply)


class NoDelayHandler(WSGIRequestHandler):
    """Send each reply right away. Werkzeug writes headers and body separately, and on a kept
    alive connection Nagle's algorithm can hold the body until the Pi ACKs the headers (~40 ms)."""
    disable_nagle_algorithm = True


def warm_up_model():
    """The first YOLO call is slow (about 1 s). Pay it now, not on the Pi's first frame."""
    t0 = time.perf_counter()
    detect(Image.new("RGB", (640, 480)))
    print(f"Model warmed up in {(time.perf_counter() - t0) * 1000:.0f} ms")


if __name__ == "__main__":
    init_db()
    threading.Thread(target=event_writer, daemon=True).start()
    warm_up_model()
    logging.getLogger("werkzeug").setLevel(logging.WARNING)   # hide the line per request (too many now)
    ip = lan_ip()
    print("Sentry server running")
    print(f"  Dashboard on this laptop:  http://localhost:{cfg.SERVER_PORT}")
    print(f"  Dashboard on your phone:   http://{ip}:{cfg.SERVER_PORT}  (same WiFi)")
    print(f"  On the Pi, run:            python3 pi_client.py {ip}")
    app.run(host="0.0.0.0", port=cfg.SERVER_PORT, threaded=True, request_handler=NoDelayHandler)
