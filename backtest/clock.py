"""Clock abstraction for the trigger engine.

The live trigger engine currently calls ``datetime.now(timezone.utc)``
in ``_evaluate``, ``_transition``, ``_fire``, ``_in_rth_now`` and
``SymbolState.state_at``. That is fine in production but it makes
replay-based backtesting impossible: we need "time" to be driven by
the 5-minute bar we are currently feeding the engine, not the wall
clock.

This module defines a tiny :class:`Clock` protocol plus two
implementations:

* :class:`WallClock` - what the live engine will use (unchanged
  behavior after the Phase-5 refactor).
* :class:`FrozenClock` - what ``bt_replay`` will use, advancing
  explicitly by ``set(bar_end_ts)`` between bar evaluations.

Keeping the protocol here (rather than inside ``triggers.py``) lets us
also import it from the pure signal-walk layer in Phase 3 without
dragging in the whole trigger engine.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Protocol


class Clock(Protocol):
    """Tiny ``now()``-only abstraction."""

    def now(self) -> datetime:  # pragma: no cover - protocol
        """Return the current UTC timestamp."""
        ...


class WallClock:
    """Live clock. Thin wrapper over ``datetime.now(timezone.utc)``.

    Implemented as a class rather than a module-level function so it
    can be passed by reference into the pure evaluator and swapped for
    :class:`FrozenClock` in tests / backtests.
    """

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class FrozenClock:
    """Replay clock. ``now()`` returns a timestamp driven by the caller.

    Usage::

        clk = FrozenClock(bar_ts_utc)
        pure_evaluate(state, bars, idx, cfg, clk)
        # before the next bar:
        clk.set(next_bar_ts_utc)

    ``set`` is the only mutation; everything else is read-only. The
    backtester walks candles chronologically, so the clock never moves
    backwards in normal use, but the class does not enforce that
    because some unit tests deliberately re-feed the same bar.
    """

    def __init__(self, t: datetime) -> None:
        self._t = _ensure_utc(t)

    def now(self) -> datetime:
        return self._t

    def set(self, t: datetime) -> None:
        self._t = _ensure_utc(t)

    def advance_seconds(self, seconds: float) -> None:
        """Convenience helper for tests; backtests should ``set`` instead."""
        from datetime import timedelta

        self._t = self._t + timedelta(seconds=seconds)


def _ensure_utc(t: datetime) -> datetime:
    """Coerce a naive timestamp to UTC; pass aware timestamps through.

    The trigger engine exclusively uses UTC internally. Callers often
    start from a bar index stored in local time; silently assuming UTC
    on naive inputs keeps the FrozenClock ergonomic.
    """
    if t.tzinfo is None:
        return t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc)
