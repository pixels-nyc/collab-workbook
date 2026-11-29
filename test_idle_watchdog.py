"""Unit tests for the Colab idle auto-shutdown watchdog (WO-COLAB-02)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from colab.idle_watchdog import (
    COUNTDOWN_S,
    DEFAULT_CU_FLOOR,
    IDLE_THRESHOLD_S,
    IdleMonitor,
    cu_floor_allows_shutdown,
    evaluate_shutdown,
    run_countdown,
)


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def make_monitor(threshold=IDLE_THRESHOLD_S):
    clock = FakeClock()
    return IdleMonitor(idle_threshold_s=threshold, now_fn=clock), clock


def test_active_session_not_idle():
    mon, _ = make_monitor()
    mon.record_activity("coder")
    assert mon.is_idle("coder") is False
    assert mon.should_shutdown("coder") is False


def test_idle_past_threshold_triggers():
    mon, clock = make_monitor(threshold=300)
    mon.record_activity("coder")
    clock.advance(301)
    assert mon.is_idle("coder") is True
    assert mon.should_shutdown("coder") is True


def test_untracked_session_never_shuts_down():
    mon, _ = make_monitor()
    assert mon.should_shutdown("ghost") is False


def test_no_false_positive_at_boundary():
    mon, clock = make_monitor(threshold=300)
    mon.record_activity("coder")
    clock.advance(299)
    assert mon.should_shutdown("coder") is False


def test_cu_floor_blocks_low_balance():
    allowed, _ = cu_floor_allows_shutdown(5.0, floor=10.0)
    assert allowed is False


def test_cu_floor_blocks_unknown_balance_failsafe():
    allowed, _ = cu_floor_allows_shutdown(None)
    assert allowed is False


def test_cu_floor_allows_above_floor():
    allowed, _ = cu_floor_allows_shutdown(50.0, floor=10.0)
    assert allowed is True


def test_countdown_completes_and_ticks():
    ticks = []
    assert run_countdown(3, notify_fn=ticks.append) is True
    assert ticks == [3, 2, 1]


def test_countdown_aborts_on_activity_and_resets():
    mon, clock = make_monitor(threshold=300)
    mon.record_activity("coder")
    clock.advance(400)

    def activity():
        return True

    ticks = []
    action, _ = evaluate_shutdown("coder", mon, 50.0, notify_fn=ticks.append,
                                  activity_fn=activity, countdown_s=3)
    assert action == "aborted"
    # timer reset: no longer idle
    assert mon.should_shutdown("coder") is False


def test_full_pipeline_terminates_idle_rich_account():
    mon, clock = make_monitor(threshold=300)
    mon.record_activity("coder")
    clock.advance(400)
    terminated = []
    ticks = []
    action, _ = evaluate_shutdown("coder", mon, 50.0, notify_fn=ticks.append,
                                  countdown_s=3,
                                  terminate_fn=terminated.append)
    assert action == "terminated"
    assert terminated == ["coder"]
    assert ticks == [3, 2, 1]


def test_low_cu_blocks_even_when_idle():
    mon, clock = make_monitor(threshold=300)
    mon.record_activity("coder")
    clock.advance(400)
    terminated = []
    action, _ = evaluate_shutdown("coder", mon, 2.0,
                                  countdown_s=3,
                                  terminate_fn=terminated.append)
    assert action == "blocked"
    assert terminated == []
