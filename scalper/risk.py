"""SPY scalper risk caps (alerts-only mode).

PR2 owns three caps:

* ``max_alerts_per_day`` — total alert budget per ET trading date.
* ``max_consecutive_alerts`` — N alerts in a row without a gap longer
  than ``lockout_minutes`` triggers a self-imposed cool-down.
* ``lockout_minutes`` — when the consecutive-alert ceiling is hit, no
  alerts go out for this many minutes.

The same module will be re-used by PR3 once real orders fire — at
that point we'll layer a daily-loss cap on top.
"""
from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Deque, Optional

log = logging.getLogger(__name__)


@dataclass
class RiskConfig:
    max_alerts_per_day: int = 30
    max_consecutive_alerts: int = 5
    lockout_minutes: int = 15


@dataclass
class _DailyCounter:
    session_date: Optional[str] = None  # ET ISO date
    count: int = 0


class RiskGate:
    """Rate-limits alert emission. Stateless on inputs other than ``now``
    and the alert stream itself — call :meth:`allow` to ask, and on a
    True return call :meth:`record` to log the alert against the caps.

    Splitting allow/record means the engine can still emit a
    ``rejected-by-risk`` event for observability without consuming a
    slot.
    """

    def __init__(self, cfg: RiskConfig) -> None:
        self.cfg = cfg
        self._daily = _DailyCounter()
        # Times of the last N alerts; used to detect "N consecutive"
        # without an inter-alert gap longer than the lockout window.
        self._recent: Deque[datetime] = deque(
            maxlen=max(cfg.max_consecutive_alerts, 1)
        )
        self._lockout_until: Optional[datetime] = None

    # ------------------------------------------------------------------ #
    # gate
    # ------------------------------------------------------------------ #
    def allow(self, now_et: datetime) -> tuple[bool, str]:
        """Return ``(allowed, reason)``. ``reason`` is empty when allowed."""
        self._roll_session(now_et)

        if self._lockout_until is not None and now_et < self._lockout_until:
            remaining = int((self._lockout_until - now_et).total_seconds())
            return False, f"lockout active for {remaining}s"

        if self._daily.count >= self.cfg.max_alerts_per_day:
            return False, (
                f"daily alert cap reached "
                f"({self._daily.count}/{self.cfg.max_alerts_per_day})"
            )

        # Consecutive-alerts check: if the buffer is full AND none of
        # those alerts are older than the lockout window, we're firing
        # too fast — engage lockout.
        if (
            self.cfg.max_consecutive_alerts > 0
            and len(self._recent) >= self.cfg.max_consecutive_alerts
        ):
            oldest = self._recent[0]
            window = timedelta(minutes=self.cfg.lockout_minutes)
            if now_et - oldest < window:
                self._lockout_until = now_et + window
                log.warning(
                    "RiskGate: %d consecutive alerts within %s — "
                    "lockout until %s",
                    self.cfg.max_consecutive_alerts, window,
                    self._lockout_until.isoformat(),
                )
                return False, "consecutive-alerts lockout engaged"

        return True, ""

    def record(self, now_et: datetime) -> None:
        self._roll_session(now_et)
        self._daily.count += 1
        self._recent.append(now_et)

    # ------------------------------------------------------------------ #
    # housekeeping
    # ------------------------------------------------------------------ #
    def _roll_session(self, now_et: datetime) -> None:
        d = now_et.date().isoformat()
        if self._daily.session_date != d:
            self._daily = _DailyCounter(session_date=d, count=0)
            self._recent.clear()
            self._lockout_until = None

    # ------------------------------------------------------------------ #
    # observability
    # ------------------------------------------------------------------ #
    def state_summary(self) -> dict:
        return {
            "session_date": self._daily.session_date,
            "alerts_today": self._daily.count,
            "max_alerts_per_day": self.cfg.max_alerts_per_day,
            "consecutive_window_count": len(self._recent),
            "lockout_until": (
                self._lockout_until.isoformat()
                if self._lockout_until else None
            ),
        }
