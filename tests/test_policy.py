"""Tests for the spray rules. Run with: pytest"""

import sentry_config as cfg
from sentry_policy import SprayPolicy


def det(label, confidence=0.9):
    return {"label": label, "confidence": confidence, "bounding_box": [0, 0, 10, 10]}


def run_frames(policy, frames, armed=True, start=100.0, step=0.15):
    """Feed several frames in a row and return every decision."""
    results = []
    for i, detections in enumerate(frames):
        results.append(policy.update(detections, start + i * step, armed=armed, fresh=True))
    return results


def test_predator_sprays_on_third_frame():
    results = run_frames(SprayPolicy(), [[det("teddy bear")]] * 3)
    assert [r["spray"] for r in results] == [False, False, True]
    assert results[2]["label"] == "teddy bear"


def test_person_in_view_blocks_spray():
    results = run_frames(SprayPolicy(), [[det("teddy bear"), det("person")]] * 5)
    assert not any(r["spray"] for r in results)


def test_lock_holds_after_person_leaves():
    policy = SprayPolicy()
    policy.update([det("person")], 100.0, armed=True, fresh=True)
    # person gone, predator shows up 2 s later: still inside the hold off
    results = run_frames(policy, [[det("teddy bear")]] * 5, start=102.0)
    assert not any(r["spray"] for r in results)
    assert results[0]["person_lock_s"] > 0


def test_sprays_again_once_hold_off_is_over():
    policy = SprayPolicy()
    policy.update([det("person")], 100.0, armed=True, fresh=True)
    results = run_frames(policy, [[det("teddy bear")]] * 3, start=100.0 + cfg.PERSON_HOLD_S + 0.1)
    assert results[2]["spray"]


def test_disarmed_never_sprays():
    results = run_frames(SprayPolicy(), [[det("teddy bear")]] * 5, armed=False)
    assert not any(r["spray"] for r in results)


def test_missed_reply_restarts_confirmation():
    policy = SprayPolicy()
    policy.update([det("teddy bear")], 100.0, armed=True, fresh=True)
    policy.update([det("teddy bear")], 100.2, armed=True, fresh=True)
    policy.update([], 100.4, armed=True, fresh=False)   # server didn't answer
    result = policy.update([det("teddy bear")], 100.6, armed=True, fresh=True)
    assert not result["spray"]
    assert result["confirm"]["count"] == 1


def test_cooldown_between_bursts():
    results = run_frames(SprayPolicy(), [[det("teddy bear")]] * 6)
    assert [r["spray"] for r in results].count(True) == 1


def test_pets_are_alert_only():
    results = run_frames(SprayPolicy(), [[det("dog")]] * 5)
    assert not any(r["spray"] for r in results)
    assert results[0]["alert"] == "dog"


def test_low_confidence_predator_does_not_count():
    results = run_frames(SprayPolicy(), [[det("teddy bear", 0.3)]] * 5)
    assert not any(r["spray"] for r in results)


def test_test_spray_blocked_by_person():
    policy = SprayPolicy()
    policy.update([det("person")], 100.0, armed=True, fresh=True)
    assert not policy.can_test_spray([], 101.0, armed=True)
    assert policy.can_test_spray([], 100.0 + cfg.PERSON_HOLD_S + 1, armed=True)
    assert not policy.can_test_spray([], 200.0, armed=False)
