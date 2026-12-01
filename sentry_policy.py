"""The spray decision, kept separate from the camera and network code.

Because it's a plain class with no hardware in it, we can test every rule
with pytest on a laptop (see tests/test_policy.py).
"""

import sentry_config as cfg


class SprayPolicy:
    def __init__(self):
        self.confirm_label = None      # predator we're currently confirming
        self.confirm_count = 0         # how many frames in a row we've seen it
        self.person_lock_until = 0.0   # valve stays locked until this time
        self.last_spray = None         # time of the last burst (None = never)

    def person_locked(self, now):
        return now < self.person_lock_until

    def update(self, detections, now, armed, fresh):
        """Look at one frame's detections and decide what to do.

        detections: list of {"label": str, "confidence": float, ...}
        now: current time in seconds
        armed: True if the owner armed Sentry
        fresh: False if this frame got no answer from the server

        Returns a dict. "spray" is True only when every rule says yes.
        """
        result = {"spray": False, "label": None, "alert": None}

        # Rule 1: no fresh result means no spray, and confirmation starts over
        if not fresh:
            self.confirm_label, self.confirm_count = None, 0
            return self._finish(result, now, "No fresh result: valve locked")

        # Rule 2: a person anywhere in view locks the valve, plus a hold off
        if any(d["label"] in cfg.SAFE_MODE and d["confidence"] >= cfg.PERSON_CONF for d in detections):
            self.person_lock_until = now + cfg.PERSON_HOLD_S

        protected_in_view = any(
            d["label"] in cfg.NEVER_SPRAY and d["confidence"] >= cfg.PERSON_CONF for d in detections
        )

        # Rule 3: the same predator must show up several frames in a row
        predators = [d for d in detections if d["label"] in cfg.PREDATORS and d["confidence"] >= cfg.PREDATOR_CONF]
        if predators:
            best = max(predators, key=lambda d: d["confidence"])
            if best["label"] == self.confirm_label:
                self.confirm_count += 1
            else:
                self.confirm_label, self.confirm_count = best["label"], 1
        else:
            self.confirm_label, self.confirm_count = None, 0

        pets = [d["label"] for d in detections if d["label"] in cfg.ALERT_ONLY]
        result["alert"] = pets[0] if pets else None
        label = self.confirm_label

        if self.person_locked(now):
            return self._finish(result, now, "Valve locked: person in view or just left")
        if protected_in_view:
            return self._finish(result, now, "Valve locked: chicken or bird in view")
        if label is None:
            if result["alert"]:
                return self._finish(result, now, f"Alert only: {result['alert']} logged, never sprayed")
            return self._finish(result, now, "Watching")
        if self.confirm_count < cfg.CONFIRM_FRAMES:
            return self._finish(result, now, f"Confirming {label}: {self.confirm_count} of {cfg.CONFIRM_FRAMES} frames")
        if not armed:
            return self._finish(result, now, f"Disarmed: {label} confirmed but not sprayed")
        if self.last_spray is not None and now < self.last_spray + cfg.SPRAY_COOLDOWN_S:
            return self._finish(result, now, "Cooling down after a burst")

        # Every rule passed
        self.last_spray = now
        result["spray"], result["label"] = True, label
        self.confirm_count = 0
        return self._finish(result, now, f"Spraying {label}")

    def can_test_spray(self, detections, now, armed):
        """A test spray from the dashboard still obeys the safety rules."""
        protected = any(d["label"] in cfg.NEVER_SPRAY and d["confidence"] >= cfg.PERSON_CONF for d in detections)
        return armed and not self.person_locked(now) and not protected

    def _finish(self, result, now, decision):
        result["decision"] = decision
        result["person_lock_s"] = round(max(0.0, self.person_lock_until - now), 1)
        result["confirm"] = {"label": self.confirm_label, "count": self.confirm_count, "needed": cfg.CONFIRM_FRAMES}
        return result
