"""Pure (side-effect-free) version of the trigger-engine evaluator.

The production :class:`triggers.TriggerEngine` is a long-lived async
object wired to IBKR, the SQLite cache, and Telegram. That is great for
the live system but means the signal logic cannot be driven off
historical bars in isolation. This module exposes a single pure
function, :func:`pure_evaluate`, that reproduces the same state-machine
transitions over a provided 5-minute DataFrame and a caller-supplied
:class:`~backtest.clock.Clock`.

What we reuse
-------------
The confirmation / tag / invalidation geometry is identical to the live
engine — we simply import the class's instance methods and call them
against a minimal adapter so we don't duplicate (and drift from) the
pullback/breakout/squeeze logic. That adapter mirrors the subset of
``TriggerEngine`` attributes those helpers read (``cfg`` + a couple of
flags).

What we do NOT do
-----------------
:func:`pure_evaluate` never touches the database, Telegram, or a real
clock. Persistence and alerting are the caller's problem — the
:class:`StateStore` and :class:`AlertSink` protocols below are the
seams the backtester plugs into.

The live engine is **not** modified. It continues to use its own
``_evaluate`` method. :func:`pure_evaluate` is a parallel
implementation aimed at replay; keeping it separate minimizes the risk
of regressing live behavior while we iterate on backtest logic.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

import pandas as pd

from backtest.clock import Clock, WallClock
from indicators import atr as atr_indicator
from indicators import rsi as rsi_indicator
from triggers import (
    SymbolState,
    TriggerEngine,
)

log = logging.getLogger(__name__)


# --------------------------------------------------------------------- #
# Abstractions that the live engine already satisfies via its own class
# but that we pass in explicitly for the replay.
# --------------------------------------------------------------------- #
class StateStore(Protocol):
    """Persistence seam. Live implementation talks to SQLite; replay
    uses an in-memory dict (see :class:`InMemoryStateStore`)."""

    def load_state(self, symbol: str, side: str) -> Optional[SymbolState]:  # pragma: no cover
        ...

    def save_full_state(self, state: SymbolState) -> None:  # pragma: no cover
        ...

    def save_bar_state(self, state: SymbolState) -> None:  # pragma: no cover
        ...


class AlertSink(Protocol):
    """Fire sink. Live implementation delivers Telegram + writes the
    ``alerts`` table; replay uses :class:`RecordingAlertSink`."""

    def cooldown_active(self, symbol: str, side: str, kind: str, seconds: int) -> bool:  # pragma: no cover
        ...

    def already_fired_for_bar(
        self, symbol: str, side: str, kind: str, bar_end_ts: str
    ) -> bool:  # pragma: no cover
        ...

    def log_fire(
        self,
        symbol: str,
        side: str,
        kind: str,
        message: str,
        details: Dict[str, Any],
        bar_end_ts: str,
    ) -> None:  # pragma: no cover
        ...


@dataclass
class InMemoryStateStore:
    """Replay StateStore. Keeps state keyed by ``(symbol, side)``."""

    _store: Dict[Tuple[str, str], SymbolState] = field(default_factory=dict)

    def load_state(self, symbol: str, side: str) -> Optional[SymbolState]:
        return self._store.get((symbol.upper(), side.lower()))

    def save_full_state(self, state: SymbolState) -> None:
        self._store[(state.symbol.upper(), state.side.lower())] = state

    def save_bar_state(self, state: SymbolState) -> None:
        self._store[(state.symbol.upper(), state.side.lower())] = state


@dataclass
class RecordingAlertSink:
    """Replay AlertSink. Captures fires + enforces the same
    cooldown / per-bar dedup guarantees as the live sink."""

    fires: List[Dict[str, Any]] = field(default_factory=list)
    # Track ``(symbol, side, kind, bar_ts)`` and ``(symbol, side, kind)``
    # last-fired-at to reproduce the live dedup logic without a DB.
    _fired_bars: set = field(default_factory=set)
    _last_fire_at: Dict[Tuple[str, str, str], datetime] = field(default_factory=dict)

    def cooldown_active(self, symbol: str, side: str, kind: str, seconds: int) -> bool:
        last = self._last_fire_at.get((symbol.upper(), side.lower(), kind))
        if last is None:
            return False
        return (datetime.now(timezone.utc) - last).total_seconds() < seconds

    def already_fired_for_bar(
        self, symbol: str, side: str, kind: str, bar_end_ts: str
    ) -> bool:
        return (symbol.upper(), side.lower(), kind, bar_end_ts) in self._fired_bars

    def log_fire(
        self,
        symbol: str,
        side: str,
        kind: str,
        message: str,
        details: Dict[str, Any],
        bar_end_ts: str,
    ) -> None:
        self._fired_bars.add((symbol.upper(), side.lower(), kind, bar_end_ts))
        self._last_fire_at[(symbol.upper(), side.lower(), kind)] = datetime.now(timezone.utc)
        self.fires.append(
            {
                "symbol": symbol.upper(),
                "side": side.lower(),
                "kind": kind,
                "message": message,
                "bar_end_ts": bar_end_ts,
                "details": details,
            }
        )


# --------------------------------------------------------------------- #
# Thin adapter to call the existing instance-method logic without
# constructing a full TriggerEngine (which would need an IBKRClient,
# cache connection, etc.).
# --------------------------------------------------------------------- #
class _PureEngineShim:
    """Duck-types just enough of ``TriggerEngine`` for the geometry
    helpers (``_bar_tagged_level``, ``_is_confirmation_bar``, etc.) to
    run. We never touch ``self.cache`` or ``self.tg`` from these
    helpers in the live code, so leaving them unset is safe.
    """

    def __init__(self, cfg: Any) -> None:
        self.cfg = cfg
        self.cache = None  # not consulted by geometry helpers
        self.tg = None

    # Bind the pure geometry helpers directly from the class so any
    # upstream change to tag/confirmation/invalidation logic is
    # automatically picked up here. We purposely do NOT bind helpers
    # that would touch self.cache / self.tg.
    _proximity_px = TriggerEngine._proximity_px  # type: ignore[attr-defined]
    _bar_tagged_level = TriggerEngine._bar_tagged_level  # type: ignore[attr-defined]
    _is_confirmation_bar = TriggerEngine._is_confirmation_bar  # type: ignore[attr-defined]
    _is_level_broken = TriggerEngine._is_level_broken  # type: ignore[attr-defined]
    _invalidation_level = TriggerEngine._invalidation_level  # type: ignore[attr-defined]
    _kind_for = TriggerEngine._kind_for  # type: ignore[attr-defined]
    _bars_between = TriggerEngine._bars_between  # type: ignore[attr-defined]

    def _quality_gate_ok(self, state: SymbolState) -> bool:
        """Replay-friendly quality gate: sector RS + scan-time P/C are
        used exactly like in live, but we never call the live
        reqMktData aggregate re-check (it would need an IBKR client)."""
        if not getattr(self.cfg, "trigger_quality_gate_enabled", True):
            return True
        if state.sector_rank is not None and state.sector_total:
            half = state.sector_total / 2.0
            if state.side == "call" and state.sector_rank > half:
                if getattr(self.cfg, "trigger_quality_require_sector_rs", True):
                    return False
            if state.side == "put" and state.sector_rank <= half:
                if getattr(self.cfg, "trigger_quality_require_sector_rs", True):
                    return False
        return True


# --------------------------------------------------------------------- #
# Result type
# --------------------------------------------------------------------- #
@dataclass
class EvaluateResult:
    """Outcome of one :func:`pure_evaluate` call."""

    new_state: SymbolState
    # Ordered list of ``(state_name, reason)`` transitions this call
    # walked the state machine through, so the caller can log them or
    # render them exactly like the live engine.
    transitions: List[Tuple[str, str]] = field(default_factory=list)
    # A fire was recorded this bar (post all gates + cooldown checks).
    fired: bool = False
    # When ``fired`` is True, the inputs the live engine would have
    # used to build a Telegram message / alert row. ``bar_end_ts`` is
    # ISO-formatted for easy DB lookup / dedup.
    fire_ctx: Optional[Dict[str, Any]] = None
    # Did we detect a level-broken invalidation this bar?
    invalidated: bool = False
    # Which bar we ended up processing (``None`` if the call was a no-op).
    processed_bar_ts: Optional[pd.Timestamp] = None


# --------------------------------------------------------------------- #
# The pure evaluator
# --------------------------------------------------------------------- #
QualityCheck = Optional[Callable[[SymbolState], bool]]


def pure_evaluate(
    state: SymbolState,
    df: pd.DataFrame,
    completed_idx: int,
    cfg: Any,
    clock: Clock = None,  # type: ignore[assignment]
    *,
    quality_check: QualityCheck = None,
    alerts: Optional[AlertSink] = None,
) -> EvaluateResult:
    """Pure replay of ``TriggerEngine._evaluate``.

    Parameters
    ----------
    state:
        The current ``SymbolState`` (mutated in place).
    df:
        5-minute OHLCV bars for the symbol, UTC-indexed.
    completed_idx:
        Negative integer index of the "just completed" bar in ``df``.
        Matches the live contract: ``-2`` means "the bar before the
        still-forming bar at ``-1``". In replay we always have closed
        bars so passing ``-1`` is also valid.
    cfg:
        The live :class:`ScannerConfig` — all ``trigger_*`` knobs are
        read from it.
    clock:
        Pluggable clock for cooldown math. Defaults to :class:`WallClock`.
    quality_check:
        Optional override for the fire-time sector/P-C gate. Defaults
        to :meth:`_PureEngineShim._quality_gate_ok`. The backtester
        typically lets the default run.
    alerts:
        Optional :class:`AlertSink`. When provided the function
        enforces the same cooldown + per-bar dedup rules as live
        before setting ``fired=True``.
    """
    clock = clock or WallClock()
    shim = _PureEngineShim(cfg)
    if quality_check is None:
        quality_check = shim._quality_gate_ok  # type: ignore[assignment]

    result = EvaluateResult(new_state=state)

    if len(df) + completed_idx < 0:
        return result
    try:
        completed = df.iloc[completed_idx]
        prev = df.iloc[completed_idx - 1]
    except IndexError:
        return result

    completed_ts = completed.name
    result.processed_bar_ts = completed_ts

    if (
        cfg.trigger_evaluate_only_on_new_bar
        and state.last_evaluated_bar_ts is not None
        and completed_ts <= state.last_evaluated_bar_ts
    ):
        return result

    sub = df.iloc[: (len(df) + completed_idx + 1)] if completed_idx < 0 else df.iloc[: completed_idx + 1]
    if len(sub) < max(cfg.trigger_atr_period, cfg.trigger_rsi_period) + 2:
        state.last_evaluated_bar_ts = completed_ts
        return result

    atr_5m_series = atr_indicator(sub, cfg.trigger_atr_period)
    atr_5m = (
        float(atr_5m_series.iloc[-1])
        if not atr_5m_series.empty and not pd.isna(atr_5m_series.iloc[-1])
        else None
    )
    rsi_series = rsi_indicator(sub["close"].astype(float), cfg.trigger_rsi_period)
    rsi_last = (
        float(rsi_series.iloc[-1])
        if not rsi_series.empty and not pd.isna(rsi_series.iloc[-1])
        else None
    )
    rsi_prev = (
        float(rsi_series.iloc[-2])
        if len(rsi_series) > 1 and not pd.isna(rsi_series.iloc[-2])
        else None
    )
    vol_window = cfg.trigger_rel_volume_window
    vol_avg = (
        float(sub["volume"].iloc[-vol_window:].mean())
        if len(sub) >= vol_window
        else float(sub["volume"].iloc[:-1].mean() if len(sub) > 1 else 0.0)
    )
    rel_vol = (float(completed["volume"]) / vol_avg) if vol_avg > 0 else None

    # Remember we've processed this bar BEFORE any state transitions so
    # re-entry on the same bar (e.g. a polling replay) is idempotent.
    state.last_evaluated_bar_ts = completed_ts

    if atr_5m is not None and atr_5m > 0:
        state.invalidation_level = shim._invalidation_level(state, atr_5m)  # type: ignore[arg-type]

    def _goto(new_state: str, reason: str) -> None:
        if new_state != state.state:
            state.state = new_state
            state.state_at = clock.now()
            state.last_reason = reason
            result.transitions.append((new_state, reason))

    # ---- invalidation ----
    if state.state != "INVALIDATED" and atr_5m is not None and atr_5m > 0:
        if shim._is_level_broken(state, completed, atr_5m):  # type: ignore[arg-type]
            _goto("INVALIDATED", "level_broken_by_atr")
            result.invalidated = True
            return result

    # ---- cooldown expiration ----
    if state.state == "COOLDOWN":
        expired = False
        if state.cooldown_until is not None:
            expired = clock.now() >= state.cooldown_until
        elif state.last_trigger_at is not None:
            expired = (clock.now() - state.last_trigger_at).total_seconds() >= cfg.trigger_cooldown_seconds
        if expired:
            _goto("NEW", "cooldown_expired")

    # ---- NEW -> ARMED ----
    if state.state == "NEW":
        if shim._bar_tagged_level(state, completed, atr_5m):  # type: ignore[arg-type]
            state.armed_at_bar_ts = completed_ts
            state.last_confirm_count = 0
            _goto("ARMED", "level_tagged")

    # ---- ARMED -> TRIGGERED (on N-confirmation-bars) ----
    if state.state == "ARMED":
        if state.armed_at_bar_ts is not None:
            bars_since = shim._bars_between(df, state.armed_at_bar_ts, completed_ts)  # type: ignore[arg-type]
            if bars_since > cfg.trigger_armed_bars:
                state.last_confirm_count = 0
                _goto("NEW", "arm_window_expired")
                if shim._bar_tagged_level(state, completed, atr_5m):  # type: ignore[arg-type]
                    state.armed_at_bar_ts = completed_ts
                    _goto("ARMED", "level_tagged_again")

        if state.state == "ARMED":
            confirmed = shim._is_confirmation_bar(  # type: ignore[arg-type]
                state, completed, prev, atr_5m, rsi_last, rsi_prev, rel_vol,
            )
            if confirmed:
                state.last_confirm_count += 1
                if state.last_confirm_count >= max(1, cfg.trigger_confirm_bars):
                    _fire_transition(
                        state=state,
                        cfg=cfg,
                        clock=clock,
                        completed=completed,
                        completed_ts=completed_ts,
                        atr_5m=atr_5m,
                        rsi_last=rsi_last,
                        rel_vol=rel_vol,
                        shim=shim,
                        alerts=alerts,
                        result=result,
                    )
            else:
                state.last_confirm_count = 0

    return result


# --------------------------------------------------------------------- #
# Private: fire handling
# --------------------------------------------------------------------- #
def _fire_transition(
    *,
    state: SymbolState,
    cfg: Any,
    clock: Clock,
    completed: pd.Series,
    completed_ts: pd.Timestamp,
    atr_5m: Optional[float],
    rsi_last: Optional[float],
    rel_vol: Optional[float],
    shim: "_PureEngineShim",
    alerts: Optional[AlertSink],
    result: EvaluateResult,
) -> None:
    kind = shim._kind_for(state)  # type: ignore[arg-type]
    bar_end_iso = pd.Timestamp(completed_ts).isoformat()

    # Dedup / cooldown mirror the live sink.
    if alerts is not None:
        if alerts.already_fired_for_bar(state.symbol, state.side, kind, bar_end_iso):
            state.last_confirm_count = 0
            return
        if alerts.cooldown_active(state.symbol, state.side, kind, cfg.trigger_cooldown_seconds):
            state.last_confirm_count = 0
            return

    state.last_trigger_at = clock.now()
    state.cooldown_until = state.last_trigger_at + timedelta(seconds=cfg.trigger_cooldown_seconds)
    state.last_reason = "confirmed"
    state.state = "TRIGGERED"
    state.state_at = clock.now()
    result.transitions.append(("TRIGGERED", "confirmed"))
    result.fired = True

    # Capture inputs that the live engine would feed ``_build_message``
    # / ``_fire`` — replay / tests can reconstruct the alert payload.
    result.fire_ctx = {
        "symbol": state.symbol,
        "side": state.side,
        "kind": kind,
        "bar_end_ts": bar_end_iso,
        "entry_price": float(completed["close"]),
        "atr_5m": atr_5m,
        "rsi": rsi_last,
        "rel_vol": rel_vol,
        "level": state.level,
        "level_alt": state.level_alt,
        "invalidation_level": state.invalidation_level,
    }
    if alerts is not None:
        alerts.log_fire(
            state.symbol,
            state.side,
            kind,
            message=f"{state.symbol} {state.side.upper()} {kind} fired @ {float(completed['close']):.2f}",
            details=result.fire_ctx,
            bar_end_ts=bar_end_iso,
        )

    # Start COOLDOWN from the *next* evaluation; match live behavior
    # where _fire leaves state==TRIGGERED for the current bar and the
    # next bar flips into COOLDOWN via the cooldown check.
    state.state = "COOLDOWN"
    state.state_at = clock.now()
    result.transitions.append(("COOLDOWN", "post_fire"))
    state.last_confirm_count = 0
