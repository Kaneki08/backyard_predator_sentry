"""Settings shared by the Pi client and the server.

Both sides import this file, so they always agree on the rules.
Change a number here, and it changes everywhere.
"""

SERVER_PORT = 4000            # 5000 is taken by macOS AirPlay

# The detector (server only). Swapping the model never changes what the Pi sends or gets back.
# Pick the size with tools/bench_models.py: the biggest one that keeps round trip p95 under budget.
MODEL_WEIGHTS = "yolo26n.pt"  # yolo26n / s / m / l / x, later our own fine tuned weights
MODEL_DEVICE = "cpu"          # "mps" = Apple Silicon GPU, "cuda:0" = NVIDIA GPU, "cpu" = anywhere
MODEL_LABEL = f"{MODEL_WEIGHTS} on {MODEL_DEVICE} (stock COCO weights)"

# The frame the Pi sends
JPEG_QUALITY = 80             # lower = smaller upload = faster on bad WiFi, but blurrier for the model

# Which classes get which treatment (names must match the model's class names).
# The stock COCO model has no raccoon, opossum, coyote or skunk yet.
# "bear" and "teddy bear" stand in as predators for the demo until we fine tune.
PREDATORS = {"raccoon", "opossum", "coyote", "skunk", "bear", "teddy bear"}
ALERT_ONLY = {"dog", "cat"}
NEVER_SPRAY = {"person", "chicken", "bird"}   # chickens show up as "bird" in COCO
SAFE_MODE = {"person"}                        # these also lock the valve for a hold off
WAKE_CLASSES = PREDATORS | ALERT_ONLY | NEVER_SPRAY   # anything here wakes IDLE up

# Confidence thresholds: easy to trigger safety, hard to trigger a spray
PERSON_CONF = 0.25
PREDATOR_CONF = 0.50

# Spray rules
CONFIRM_FRAMES = 3            # same predator in this many frames in a row before spraying
PERSON_HOLD_S = 10.0          # valve stays locked this long after the last person sighting
BURST_S = 0.5                 # how long one burst keeps the valve open
SPRAY_COOLDOWN_S = 5.0        # minimum time between bursts

# Sampling (Salma's idle / active idea)
IDLE_INTERVAL_S = 1.0         # IDLE: one frame per second
ACTIVE_TIMEOUT_S = 5.0        # ACTIVE: back to IDLE after this long with nothing seen

# Link health
OFFLINE_AFTER_S = 3.0         # no frame for this long = Pi offline
REQUEST_TIMEOUT_S = 2.0       # the Pi gives up on a reply after this long
LATENCY_BUDGET_MS = 300       # our target for confirmed detection to valve open


def group_of(label):
    """Which rule group a class belongs to, used for colors and event labels."""
    if label in PREDATORS:
        return "predator"
    if label in NEVER_SPRAY:
        return "protected"
    if label in ALERT_ONLY:
        return "pet"
    return "other"
