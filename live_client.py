import time
import cv2
import requests

# Settings
SERVER_URL = "http://localhost:4000/detect"   # later: the laptop's IP, when the Pi is the client
TARGETS = {"person", "dog", "cat"}            # what wakes it up (COCO names until we train on predators)
IDLE_INTERVAL = 1.0                           # seconds between frames while idle
ACTIVE_TIMEOUT = 5.0                          # seconds with no target before going back to idle

camera = cv2.VideoCapture(0)                  # 0 = the laptop's built in camera

mode = "idle"
frame_id = 0
last_sent = 0.0
last_target_seen = 0.0
detections = []
round_trip_ms = 0.0

while True:
    # 1. Grab a frame and shrink it to 640 wide
    ok, frame = camera.read()
    if not ok:
        print("Camera not available")
        break
    height, width = frame.shape[:2]
    frame = cv2.resize(frame, (640, int(height * 640 / width)))

    # 2. Decide whether to send this frame (the sampling)
    now = time.time()
    time_to_send = mode == "active" or now >= last_sent + IDLE_INTERVAL

    if time_to_send:
        # 3. Send it, and stay safe if the server doesn't answer
        ok, jpg = cv2.imencode(".jpg", frame)
        try:
            reply = requests.post(
                SERVER_URL,
                files={"image": ("frame.jpg", jpg.tobytes(), "image/jpeg")},
                data={"frame_id": frame_id, "capture_time": now},
                timeout=2,
            )
            result = reply.json()
            detections = result["detections"]
            round_trip_ms = reply.elapsed.total_seconds() * 1000
            print(f"frame {result['frame_id']}: {len(detections)} found, {round_trip_ms:.0f} ms, {mode}")
        except requests.exceptions.RequestException:
            detections = []
            print("No reply from server, staying safe")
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

    # 5. Draw the boxes and the status, then show the window
    for d in detections:
        x1, y1, x2, y2 = [int(v) for v in d["bounding_box"]]
        cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 255, 0), 2)
        cv2.putText(frame, f"{d['label']} {d['confidence']:.2f}", (x1 + 4, y1 + 18),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1)

    status = f"{mode.upper()}   frame {frame_id}   {round_trip_ms:.0f} ms"
    cv2.putText(frame, status, (10, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)
    cv2.imshow("Sentry", frame)

    if cv2.waitKey(1) == ord("q"):   # press q to quit
        break

camera.release()
cv2.destroyAllWindows()