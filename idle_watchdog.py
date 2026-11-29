"""WO-COLAB-02: Colab AI Runtime idle auto-shutdown watchdog.

Pipeline: Idle Detection -> CU Floor Validation -> PixelNotify Countdown -> Termination.

- Idle detection tracks per-session last-activity timestamps (injectable clock
  for testing; never calls time.time() directly in core logic).
- CU floor check consults the account CU balance before any reclamation: if the
  balance is below the floor, shutdown is blocked and an alert is raised.
- PixelNotify countdown emits a visible T-minus tick (callback) and aborts if
  user activity resumes mid-countdown.

Safety: an active agent must never be shut down. False positives (active work
detected as idle) are treated as critical; when in doubt, stay up.
"""

IDLE_THRESHOLD_S = 5 * 60          # 5 minutes of inactivity -> shutdown candidate
COUNTDOWN_S = 30                    # T-minus 30s PixelNotify countdown
DEFAULT_CU_FLOOR = 10.0             # minimum CU balance to allow auto-shutdown
CU_FLOOR_WARN = 25                  # warn-only threshold (mirrors colab.CU_FLOOR_WARN)


class IdleMonitor:
    """Track last-activity timestamps and decide idle state."""

    def __init__(self, idle_threshold_s=IDLE_THRESHOLD_S, now_fn=None):
        import time as _t
        self.idle_threshold_s = idle_threshold_s
        self._now = now_fn or _t.time
        self._last_activity = {}

    def record_activity(self, session):
        self._last_activity[session] = self._now()

    def idle_for(self, session):
        ts = self._last_activity.get(session)
        if ts is None:
            return 0.0
        return max(0.0, self._now() - ts)

    def is_idle(self, session):
        return self.idle_for(session) >= self.idle_threshold_s

    def should_shutdown(self, session):
        """True only when the session is tracked AND idle past threshold."""
        return session in self._last_activity and self.is_idle(session)


def cu_floor_allows_shutdown(cu_balance, floor=DEFAULT_CU_FLOOR):
    """Decide whether auto-shutdown may proceed given CU balance.

    Returns (allowed: bool, reason: str).
    - balance None (unknown): block shutdown (fail-safe, stay up).
    - balance < floor: block shutdown, alert needed.
    - otherwise: allow graceful termination.
    """
    if cu_balance is None:
        return False, "CU balance unknown; refusing auto-shutdown (fail-safe)"
    if cu_balance < floor:
        return False, (
            f"CU balance {cu_balance} below floor {floor}; "
            "shutdown blocked to prevent unsafe reclamation"
        )
    return True, "ok"


def run_countdown(seconds=COUNTDOWN_S, notify_fn=None, activity_fn=None):
    """PixelNotify countdown: tick T-minus down to zero.

    notify_fn(remaining_s) is called each tick for UI/desktop payloads.
    activity_fn() polled each tick; if it returns True (user came back),
    the countdown aborts and returns False. Returns True when countdown
    completed (termination may proceed), False when aborted.
    """
    notify = notify_fn or (lambda remaining: None)
    for remaining in range(int(seconds), 0, -1):
        if activity_fn is not None and activity_fn():
            notify(0)
            return False
        notify(remaining)
    return True


def evaluate_shutdown(session, monitor, cu_balance, floor=DEFAULT_CU_FLOOR,
                      notify_fn=None, activity_fn=None,
                      countdown_s=COUNTDOWN_S, terminate_fn=None):
    """Wire the full pipeline. Returns (action: str, detail: str).

    action in {"terminated", "blocked", "aborted", "not_idle"}.
    """
    if not monitor.should_shutdown(session):
        return "not_idle", f"session '{session}' not idle; staying up"
    allowed, reason = cu_floor_allows_shutdown(cu_balance, floor)
    if not allowed:
        return "blocked", reason
    completed = run_countdown(countdown_s, notify_fn, activity_fn)
    if not completed:
        monitor.record_activity(session)
        return "aborted", "user activity resumed during countdown; timer reset"
    if terminate_fn is not None:
        terminate_fn(session)
    return "terminated", f"session '{session}' idle; gracefully terminated"
