"""Which YOLO26 size can our server afford? Times each size on THIS machine.

Run it on the laptop from the repo root (first run downloads the s and m weights):
    python tools/bench_models.py

It uses the newest dashboard clip from data/events/ (a real frame from the yard),
or Ultralytics' sample bus photo if there are no clips yet.

How to read it: the model time adds straight onto every round trip. Take the
biggest size whose p95 still leaves room for the network inside our 300 ms budget.
"""

import statistics
import sys
import time
from pathlib import Path

import torch
from PIL import Image
from ultralytics import YOLO
from ultralytics.utils import ASSETS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))   # so we can import sentry_config
import sentry_config as cfg

SIZES = ["yolo26n.pt", "yolo26s.pt", "yolo26m.pt"]
RUNS = 30


def pick_image():
    clips = sorted(Path("data/events").glob("*.jpg"), key=lambda p: p.stat().st_mtime)
    path = clips[-1] if clips else ASSETS / "bus.jpg"
    return path, Image.open(path).convert("RGB").resize((640, 480))   # same size the Pi sends


def available_devices():
    found = ["cpu"]
    if torch.backends.mps.is_available():
        found.append("mps")        # Apple Silicon GPU
    if torch.cuda.is_available():
        found.append("cuda:0")     # NVIDIA GPU
    return found


def bench(weights, device, image):
    model = YOLO(weights)
    for _ in range(3):             # warm up, like the server does at startup
        model(image, device=device, verbose=False)

    times = []
    for _ in range(RUNS):
        t0 = time.perf_counter()
        result = model(image, device=device, verbose=False)[0]
        labels = [result.names[int(c)] for c in result.boxes.cls.tolist()]   # .tolist() waits for the GPU to finish
        times.append((time.perf_counter() - t0) * 1000)

    times.sort()
    p95 = times[int(0.95 * (len(times) - 1))]
    seen = [f"{label} {conf:.2f}" for label, conf in zip(labels, result.boxes.conf.tolist())
            if label in cfg.WAKE_CLASSES]
    return statistics.median(times), p95, seen


def main():
    path, image = pick_image()
    devices = available_devices()
    print(f"Image: {path}")
    print(f"Devices: {', '.join(devices)}\n")
    print(f"{'model':<12}{'device':<8}{'median':>9}{'p95':>9}   what it found (classes we care about)")
    for weights in SIZES:
        for device in devices:
            try:
                median, p95, seen = bench(weights, device, image)
            except Exception as error:   # some device / model combos fail on some machines
                print(f"{weights:<12}{device:<8}  failed: {error}")
                continue
            print(f"{weights:<12}{device:<8}{median:>7.0f} ms{p95:>6.0f} ms   {', '.join(seen) or 'nothing'}")


if __name__ == "__main__":
    main()
