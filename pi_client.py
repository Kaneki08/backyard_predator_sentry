import io
import time
import requests
from picamera2 import Picamera2

# Settings
SERVER_URL = "http://172.31.244.189:4000/detect"   # your laptop's IP (check the server's startup line, it changes per network)
TARGETS = {"person", "dog", "cat"}                 # what wakes it up (COCO names until we train on predators)
IDLE_INTERVAL = 1.0                                # seconds between frames while idle
ACTIVE_TIMEOUT = 5.0                               # seconds with no target before going back to idle

# Camera setup: the Pi camera through Picamera2, giving 640 x 480 frames
camera = Picamera2()
camera.configure(camera.create_preview_configuration(main={"size": (640, 480), "format": "RGB888"}))
camera.start()
time.sleep(1)   # give the camera a second to adjust its exposure

# State: what the client remembers between loops
mode = "idle"
frame_id = 0
last_sent = 0.0          # when we last sent a frame
last_target_seen = 0.0   # when a target was last detected
round_trips = []         # every round trip time, for the summary at the end

print(f"Sentry client started, sending to {SERVER_URL}")
print("Press Ctrl+C to stop")

try:
    while True:
        now = time.time()

        # 1. Decide whether to send a frame (the sampling)
        #    Active: send every loop. Idle: only once every IDLE_INTERVAL seconds.
        time_to_send = mode == "active" or now >= last_sent + IDLE_INTERVAL
        if not time_to_send:
            time.sleep(0.01)   # not time yet, so rest a moment instead of spinning the CPU
            continue

        # 2. Grab a frame as JPEG bytes (kept in memory, never saved to the SD card)
        buffer = io.BytesIO()
        camera.capture_file(buffer, format="jpeg")
        jpg_bytes = buffer.getvalue()

        # 3. Send it to the server, and stay safe if the server doesn't answer
        try:
            reply = requests.post(
                SERVER_URL,
                files={"image": ("frame.jpg", jpg_bytes, "image/jpeg")},
                data={"frame_id": frame_id, "capture_time": now},
                timeout=2,   # don't wait more than 2 seconds
            )
            result = reply.json()
            detections = result["detections"]
            round_trip_ms = reply.elapsed.total_seconds() * 1000
            round_trips.append(round_trip_ms)
            labels = [d["label"] for d in detections]
            print(f"frame {result['frame_id']}: {labels}, {round_trip_ms:.0f} ms, {mode}")
        except requests.exceptions.RequestException:
            detections = []   # no answer = no boxes = no spray
            print(f"frame {frame_id}: no reply from server, staying safe")

        last_sent = now
        frame_id += 1

        # 4. Update the mode (the state machine)
        saw_target = any(d["label"] in TARGETS for d in detections)
        if saw_target:
            last_target_seen = now
            if mode == "idle":
                mode = "active"
                print(">>> target seen: ACTIVE")
        elif mode == "active" and now > last_target_seen + ACTIVE_TIMEOUT:
            mode = "idle"
            print(">>> nothing for 5 s: IDLE")

except KeyboardInterrupt:
    # 5. Ctrl+C was pressed: print a summary for the progress report
    print()
    if round_trips:
        average = sum(round_trips) / len(round_trips)
        print(f"Frames answered: {len(round_trips)}")
        print(f"Average round trip: {average:.0f} ms")
        print(f"Worst round trip: {max(round_trips):.0f} ms")
    print("Stopped")

finally:
    camera.stop()   # always release the camera, even if something crashed