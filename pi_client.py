"""Sentry Pi client: captures frames, sends them to the server, and runs the safety rules.

Run it on the Pi, with the laptop's IP (the server prints the exact command):
    python3 pi_client.py 172.31.244.189

Each loop:
  1. decide whether to send a frame (IDLE: 1 per second, ACTIVE: every reply)
  2. grab a JPEG and send it with the Pi's telemetry
  3. read the boxes and the owner's commands from the reply
  4. update IDLE/ACTIVE and run the spray rules (sentry_policy.py)
  5. drive the valve (simulated until the hardware is wired)
"""

import io
import json
import os
import shutil
import subprocess
import sys
import time
from collections import deque

import requests
from picamera2 import Picamera2

import sentry_config as cfg
from sentry_policy import SprayPolicy

LAPTOP_IP = sys.argv[1] if len(sys.argv) > 1 else "172.31.244.189"
SERVER_URL = f"http://{LAPTOP_IP}:{cfg.SERVER_PORT}/detect"


# ---------- Valve (simulated until the hardware team wires it) ----------

VALVE_WIRED = False   # flip to True once there is a GPIO pin driving the valve MOSFET
valve_is_open = False


def set_valve(open_it):
    """The ONLY function that touches the valve. Later this sets a GPIO pin."""
    global valve_is_open
    if open_it != valve_is_open:
        print(">>> VALVE OPEN" if open_it else ">>> valve closed", "(simulated)" if not VALVE_WIRED else "")
    valve_is_open = open_it


# ---------- Telemetry: read the Pi's own health (each returns None if unavailable) ----------

def read_text(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def cpu_temp_c():
    raw = read_text("/sys/class/thermal/thermal_zone0/temp")
    return round(int(raw) / 1000, 1) if raw else None


def cpu_freq_mhz():
    raw = read_text("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
    return int(raw) // 1000 if raw else None


def memory_used_pct():
    raw = read_text("/proc/meminfo")
    if not raw:
        return None
    info = {line.split(":")[0]: int(line.split()[1]) for line in raw.splitlines() if ":" in line}
    total, available = info.get("MemTotal"), info.get("MemAvailable")
    return round(100 * (total - available) / total, 1) if total and available else None


def wifi_signal():
    """Signal strength from /proc/net/wireless. Closer to 0 dBm is better."""
    raw = read_text("/proc/net/wireless")
    if not raw:
        return None
    for line in raw.splitlines():
        if "wlan0" in line:
            parts = line.split()
            return {"quality": float(parts[2].rstrip(".")), "signal_dbm": float(parts[3].rstrip("."))}
    return None


def uptime_s():
    raw = read_text("/proc/uptime")
    return float(raw.split()[0]) if raw else None


def throttle_flags():
    """Power and heat warnings from the Pi firmware (vcgencmd get_throttled)."""
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=1).stdout
        bits = int(out.strip().split("=")[1], 16)
    except (OSError, IndexError, ValueError, subprocess.TimeoutExpired):
        return None
    return {
        "under_voltage_now": bool(bits & 0x1),
        "throttled_now": bool(bits & 0x4),
        "soft_temp_limit_now": bool(bits & 0x8),
        "under_voltage_since_boot": bool(bits & 0x10000),
        "throttled_since_boot": bool(bits & 0x40000),
    }


IW = shutil.which("iw") or "/usr/sbin/iw"   # /usr/sbin is often not on a normal user's PATH


def wifi_power_save():
    """'on', 'off', or None if unknown. When on, the radio dozes between frames and replies stall."""
    try:
        out = subprocess.run([IW, "dev", "wlan0", "get", "power_save"],
                             capture_output=True, text=True, timeout=1).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    if "on" in out.lower().split():
        return "on"
    if "off" in out.lower().split():
        return "off"
    return None


def disable_wifi_power_save():
    """Turn WiFi power save off (the main cause of round trip spikes). Needs passwordless sudo."""
    try:
        subprocess.run(["sudo", "-n", IW, "dev", "wlan0", "set", "power_save", "off"],
                       capture_output=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        pass
    state = wifi_power_save()
    if state == "off":
        print("WiFi power save: off")
    elif state == "on":
        print("WARNING: WiFi power save is ON, expect round trip spikes. Run:")
        print("    sudo iw dev wlan0 set power_save off")
    return state


def system_health():
    load = os.getloadavg()[0] if hasattr(os, "getloadavg") else None
    disk = shutil.disk_usage("/")
    return {
        "cpu_temp_c": cpu_temp_c(),
        "cpu_freq_mhz": cpu_freq_mhz(),
        "load_1m": round(load, 2) if load is not None else None,
        "memory_used_pct": memory_used_pct(),
        "disk_free_gb": round(disk.free / 1e9, 1),
        "wifi": wifi_signal(),
        "uptime_s": uptime_s(),
    }


# ---------- Camera ----------

def start_camera():
    camera = Picamera2()
    main = {"size": (640, 480), "format": "RGB888"}
    # Read the whole sensor, then shrink to 640 x 480, so we keep the full ~62 degree view.
    # (The default 640 x 480 sensor mode only uses the center of the sensor.)
    for extra in ({"sensor": {"output_size": (1640, 1232)}}, {"raw": {"size": (1640, 1232)}}, {}):
        try:
            camera.configure(camera.create_preview_configuration(main=main, **extra))
            break
        except Exception as error:   # older Picamera2 versions don't know every option
            print(f"Camera option {list(extra) or 'default'} not available: {error}")
    camera.options["quality"] = 80   # JPEG quality: smaller files, faster over WiFi
    camera.start()
    time.sleep(1)                    # let exposure settle
    return camera


# ---------- Main loop ----------

def main():
    camera = start_camera()
    policy = SprayPolicy()

    mode = "idle"
    frame_id = 0
    last_sent = 0.0
    last_target_seen = 0.0
    armed = False                    # the server tells us; we start disarmed
    test_spray_handled = None        # last test spray id we ran (None = not synced yet)
    test_spray_result = None         # what happened to it, shown on the dashboard
    valve_open_until = 0.0
    spray_count = 0
    last_spray_label = None
    last_spray_was_test = False
    last_rtt_ms = None
    last_server_ms = None            # the server's own time for the same frame as last_rtt_ms
    last_capture_ms = None
    last_jpeg_kb = None
    decision = {"decision": "Starting up", "person_lock_s": 0, "confirm": None}
    send_times = deque(maxlen=20)
    round_trips = []
    throttle = throttle_flags()
    power_save = disable_wifi_power_save()
    throttle_checked = time.time()
    # One connection for every frame: no TCP handshake or slow start per frame
    session = requests.Session()
    health = system_health()
    health_checked = time.time()

    def fire(label, is_test):
        """Open the valve for one short burst (it closes itself at the top of the loop)."""
        nonlocal valve_open_until, spray_count, last_spray_label, last_spray_was_test
        set_valve(True)
        valve_open_until = time.time() + cfg.BURST_S
        spray_count += 1
        last_spray_label, last_spray_was_test = label, is_test

    print(f"Sentry client started, sending to {SERVER_URL}")
    print("Press Ctrl+C to stop")

    try:
        while True:
            now = time.time()

            # Close the valve when a burst is over
            if valve_is_open and now >= valve_open_until:
                set_valve(False)

            # 1. Decide whether to send a frame
            if not (mode == "active" or now >= last_sent + cfg.IDLE_INTERVAL_S):
                time.sleep(0.01)
                continue

            # Slow health checks: every 5 s for vcgencmd and power save, every 1 s for the rest
            if now > throttle_checked + 5:
                throttle, throttle_checked = throttle_flags(), now
                power_save = wifi_power_save()
            if now > health_checked + 1:
                health, health_checked = system_health(), now

            # 2. Grab a JPEG (kept in memory) and time it
            t0 = time.perf_counter()
            buffer = io.BytesIO()
            camera.capture_file(buffer, format="jpeg")
            jpg_bytes = buffer.getvalue()
            last_capture_ms = round((time.perf_counter() - t0) * 1000, 1)
            last_jpeg_kb = round(len(jpg_bytes) / 1024, 1)

            send_times.append(now)
            send_fps = None
            if len(send_times) > 1 and send_times[-1] > send_times[0]:
                send_fps = round((len(send_times) - 1) / (send_times[-1] - send_times[0]), 1)

            telemetry = {
                "mode": mode,
                "armed": armed,
                "valve": "open" if valve_is_open else ("locked" if policy.person_locked(now) or not armed else "closed"),
                "decision": decision["decision"],
                "confirm": decision["confirm"],
                "person_lock_s": round(max(0.0, policy.person_lock_until - now), 1),
                "spray_count": spray_count,
                "last_spray_label": last_spray_label,
                "last_spray_was_test": last_spray_was_test,
                "last_rtt_ms": last_rtt_ms,
                "last_server_ms": last_server_ms,
                "wifi_power_save": power_save,
                "send_fps": send_fps,
                "capture_ms": last_capture_ms,
                "jpeg_kb": last_jpeg_kb,
                "throttle": throttle,
                "test_spray": {"id": test_spray_handled, "result": test_spray_result},
                "valve_wired": VALVE_WIRED,
                "aim": None,           # pan/tilt angles: next step (aiming)
                "tilt_sensor": None,   # accelerometer: not wired yet
                "arm_switch": None,    # physical arm switch: not wired yet
                **health,
            }

            # 3. Send it, and stay safe if the server doesn't answer
            fresh = False
            detections = []
            reply = {}
            try:
                response = session.post(
                    SERVER_URL,
                    files={"image": ("frame.jpg", jpg_bytes, "image/jpeg")},
                    data={"frame_id": frame_id, "capture_time": now, "telemetry": json.dumps(telemetry)},
                    timeout=cfg.REQUEST_TIMEOUT_S,
                )
                reply = response.json()
                detections = reply["detections"]
                fresh = True
                last_rtt_ms = round(response.elapsed.total_seconds() * 1000, 1)
                last_server_ms = reply.get("server_ms")
                round_trips.append(last_rtt_ms)
            except (requests.exceptions.RequestException, KeyError, ValueError) as error:
                last_rtt_ms = last_server_ms = None
                print(f"frame {frame_id}: no reply from server, staying safe")
                if isinstance(error, requests.exceptions.RequestException):
                    session.close()                  # don't keep reusing a dead connection
                    session = requests.Session()

            last_sent = now
            frame_id += 1

            # Commands from the owner ride back on the reply
            if fresh:
                armed = bool(reply.get("armed", armed))

            # 4a. IDLE / ACTIVE (any class we care about wakes it up)
            if any(d["label"] in cfg.WAKE_CLASSES for d in detections):
                last_target_seen = now
                if mode == "idle":
                    mode = "active"
                    print(">>> target seen: ACTIVE")
            elif mode == "active" and now > last_target_seen + cfg.ACTIVE_TIMEOUT_S:
                mode = "idle"
                print(f">>> nothing for {cfg.ACTIVE_TIMEOUT_S:.0f} s: IDLE")

            # 4b. Spray rules
            decision = policy.update(detections, now, armed=armed, fresh=fresh)
            if policy.person_locked(now) and valve_is_open:
                set_valve(False)   # someone walked in mid burst: close right away

            if decision["spray"]:
                fire(decision["label"], False)

            # 4c. Test spray from the dashboard (each id runs once, and still obeys safety)
            test_id = reply.get("test_spray_id") if fresh else None
            if test_id is not None:
                if test_spray_handled is None:
                    test_spray_handled = test_id          # first reply: don't replay old requests
                elif test_id > test_spray_handled:
                    test_spray_handled = test_id
                    if policy.can_test_spray(detections, now, armed):
                        fire("test", True)
                        test_spray_result = "fired"
                        print(">>> test spray")
                    else:
                        test_spray_result = "disarmed, or a person or chicken is in view"
                        print(f">>> test spray refused: {test_spray_result}")

            labels = [d["label"] for d in detections]
            if fresh:
                print(f"frame {frame_id - 1}: {labels}, {last_rtt_ms:.0f} ms, {mode}, {decision['decision']}")

    except KeyboardInterrupt:
        print()
        if round_trips:
            print(f"Frames answered: {len(round_trips)}")
            print(f"Average round trip: {sum(round_trips) / len(round_trips):.0f} ms")
            print(f"Worst round trip: {max(round_trips):.0f} ms")
        print("Stopped")
    finally:
        set_valve(False)   # whatever happens, leave the valve closed
        session.close()
        camera.stop()


if __name__ == "__main__":
    main()
