"""SPY scalper signal engine — impulse-pullback state machines.

Pure logic; no IBKR / Telegram side-effects. The engine module wires
``SpyFeed`` callbacks into instances of :class:`SignalEngine` and
listens for :class:`FireSignal` events.

Strategy summary (PR2):

* On every closed 5s bar, look back ``impulse_lookback_bars`` bars
  and measure the leg ``(min_low, max_high)``. If the directional move
  ``(close - close_N_bars_ago) / close_ref`` exceeds
  ``impulse_min_pct``, a directional impulse has occurred.
* After an impulse, watch for a pullback that retraces between
  ``pullback_min_pct`` and ``pullback_max_pct`` of the impulse leg.
  When that band is reached (and we're still on the impulse side
  of VWAP / 5m bias EMA / 5m structure), the machine ARMs.
* While ARMED, the next 5s bar that closes back in the impulse
  direction (with the bar's low/high not breaking past the pullback
  extreme) FIRES.
* After a FIRE the machine enters cooldown for
  ``fire_cooldown_s`` seconds before re-arming the same direction.

Two independent machines run side-by-side — one for LONG (call
alerts) and one for SHORT (put alerts).
"""
from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Callable, Deque, List, Optional

from .feed import Bar

log = logging.getLogger(__name__)


class Direction(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"


class State(str, Enum):
    IDLE = "IDLE"
    IMPULSE = "IMPULSE"
    PULLBACK = "PULLBACK"
    ARMED = "ARMED"
    COOLDOWN = "COOLDOWN"


@dataclass
class FireSignal:
    """Emitted when a state machine transitions ARMED -> FIRED."""
    ts: datetime              # ET, bar close
    direction: Direction
    trigger_price: float      # close of the firing 5s bar
    impulse_low: float
    impulse_high: float
    pullback_extreme: float   # the deepest retracement of the leg
    vwap: Optional[float]
    bias_ema_5m: Optional[float]
    reason: str
    strategy: str = "impulse_pullback"
    atr_1m: Optional[float] = None
    # Cross-module scoring + debug — populated when a strategy wants
    # cross-module conflict resolution to be score-aware. ``score`` is
    # an arbitrary float (higher = better). ``score_breakdown`` /
    # ``debug`` are free-form dicts surfaced in alert payloads + logs.
    score: Optional[float] = None
    score_breakdown: Optional[dict] = None
    debug: Optional[dict] = None
    # Per-signal overrides for the trader. ``None`` falls back to the
    # global ``ScannerConfig`` value of the same name. These let a
    # specific module ship its own R multiples / time stops without
    # touching the shared trader knobs.
    target1_r_mult: Optional[float] = None
    target2_r_mult: Optional[float] = None
    max_hold_seconds: Optional[int] = None
    fail_fast_seconds: Optional[int] = None
    fail_fast_min_r: Optional[float] = None
    stop_buffer_points: Optional[float] = None
    stop_buffer_atr_mult: Optional[float] = None
    min_stop_distance_points: Optional[float] = None
    max_stop_distance_points: Optional[float] = None
    entry_underlying_price: Optional[float] = None
    stop_underlying_price: Optional[float] = None
    target1_underlying_price: Optional[float] = None
    target2_underlying_price: Optional[float] = None


@dataclass
class SignalConfig:
    impulse_min_pct: float = 0.0020
    impulse_lookback_bars: int = 4
    pullback_min_pct: float = 0.25
    pullback_max_pct: float = 0.45
    arm_timeout_s: int = 60
    fire_cooldown_s: int = 30
    bias_ema_period: int = 20  # 0 disables 5m EMA bias filter
    impulse_pullback_enabled: bool = True
    structure_filter_enabled: bool = True
    structure_lookback_bars: int = 6
    structure_break_buffer_pct: float = 0.0003
    structure_valid_bars: int = 6  # 0 means keep until failed/opposite break
    big_candle_enabled: bool = True
    big_candle_lookback_bars: int = 60
    big_candle_range_mult: float = 2.2
    big_candle_volume_mult: float = 1.8
    big_candle_body_min_ratio: float = 0.65
    big_candle_close_near_extreme_ratio: float = 0.20
    big_candle_vwap_atr_max_mult: float = 1.5
    big_candle_vwap_min_distance_pct: float = 0.0015
    big_candle_ema_period_5s: int = 20
    big_candle_atr_period_5s: int = 14
    big_candle_breakout_buffer_ticks: int = 1
    big_candle_tick_size: float = 0.01
    big_candle_timeout_bars: int = 1
    big_candle_require_structure: bool = False
    breakout_retest_enabled: bool = True
    breakout_retest_tolerance_pct: float = 0.0008
    breakout_retest_fail_pct: float = 0.0012
    breakout_retest_timeout_s: int = 300
    vwap_reclaim_enabled: bool = True
    vwap_reclaim_min_excursion_pct: float = 0.0004
    vwap_reclaim_buffer_pct: float = 0.0001
    vwap_reclaim_timeout_s: int = 120
    vwap_reclaim_require_structure: bool = False
    vwap_gain_enabled: bool = True
    vwap_gain_buffer_pct: float = 0.0001
    vwap_gain_min_prior_distance_pct: float = 0.0001
    vwap_gain_min_body_ratio: float = 0.50
    vwap_gain_require_structure: bool = False
    vwap_loss_enabled: bool = True
    vwap_loss_buffer_pct: float = 0.0001
    vwap_loss_min_prior_distance_pct: float = 0.0001
    vwap_loss_min_body_ratio: float = 0.50
    vwap_loss_require_structure: bool = False
    vwap_band_reversal_enabled: bool = True
    vwap_band_reversal_band_mult: float = 1.25
    vwap_band_reversal_buffer_pct: float = 0.0
    vwap_band_reversal_buffer_cents: float = 0.03
    vwap_band_reversal_min_prior_distance_pct: float = 0.0
    vwap_band_reversal_min_prior_distance_cents: float = 0.05
    vwap_band_reversal_min_prior_atr_mult: float = 0.15
    vwap_band_reversal_atr_period_1m: int = 14
    vwap_band_reversal_min_body_ratio: float = 0.35
    vwap_band_reversal_min_session_bars: int = 15
    vwap_band_reversal_min_reward_to_vwap_r: float = 0.80
    vwap_band_reversal_min_band_width_points: float = 0.25
    vwap_band_reversal_stop_buffer_cents: float = 0.05
    vwap_band_reversal_stop_buffer_atr_mult: float = 0.10
    # Number of trailing 1m bars (including the firing bar) whose
    # extreme is used as the structural stop anchor. 1 = legacy
    # behavior (stop at the firing bar's extreme). 3 typically gives
    # ~3 minutes of swing room, which survives normal noise.
    vwap_band_reversal_stop_lookback_bars: int = 3
    vwap_band_reversal_require_body_direction: bool = True
    vwap_band_reversal_require_strong_close: bool = True
    vwap_band_reversal_min_close_location: float = 0.60
    vwap_band_reversal_require_structure: bool = False
    vwap_band_reversal_require_regime_filter: bool = True
    vwap_band_reversal_require_vwap_slope_filter: bool = True
    vwap_band_reversal_max_vwap_slope_pct: float = 0.03
    vwap_band_reversal_require_ema_filter: bool = True
    vwap_band_reversal_fast_ema: int = 9
    vwap_band_reversal_slow_ema: int = 21
    vwap_band_reversal_ema_separation_min_pct: float = 0.0002
    vwap_band_reversal_trend_lookback_bars: int = 3
    macro_trend_enabled: bool = True
    macro_trend_use_15m_confirmation: bool = True
    macro_trend_use_native_15m: bool = False
    macro_trend_5m_fast_ema: int = 9
    macro_trend_5m_mid_ema: int = 21
    macro_trend_5m_slow_ema: int = 50
    macro_trend_15m_fast_ema: int = 9
    macro_trend_15m_slow_ema: int = 21
    macro_trend_min_5m_session_bars: int = 12
    macro_trend_min_15m_session_bars: int = 4
    # Bumped 4 -> 6 (30 min slope) for stability per the macro-trend
    # upgrade review.
    macro_trend_vwap_slope_lookback_bars: int = 6
    # Legacy fixed-points thresholds. Used when ATR normalization is
    # off OR when ATR is not available yet (warm-up). Keep ~the same
    # numbers as before so behaviour matches.
    macro_trend_min_vwap_slope_points: float = 0.03
    macro_trend_min_ema_separation_points: float = 0.03
    macro_trend_required_5m_closes_above_below_vwap: int = 4
    macro_trend_5m_closes_lookback: int = 5
    macro_trend_5m_structure_lookback_bars: int = 6
    # ``score_threshold`` is the legacy single-cutoff. The new FSM
    # uses ENTER/EXIT scores instead — kept here so older callers
    # still work and as the default for ENTER when not overridden.
    macro_trend_score_threshold: int = 5

    # --- ATR normalization (new) ---
    # When True the slope and EMA-separation tests are normalized by
    # ATR_5M instead of using fixed SPY-point thresholds. This adapts
    # the detector to each day's volatility regime.
    macro_trend_use_atr_normalized_thresholds: bool = True
    macro_trend_atr_period_5m: int = 14
    macro_trend_min_vwap_slope_atr_mult: float = 0.20
    macro_trend_min_ema9_21_sep_atr_mult: float = 0.08
    macro_trend_min_ema21_50_sep_atr_mult: float = 0.12

    # --- Structure stability (new) ---
    # Use a CLOSE break of the prior 5m range as the structural
    # bullish/bearish trigger (wicks are too noisy). The break must
    # exceed the prior range edge by ``buffer * ATR_5M``.
    macro_trend_structure_use_close_break: bool = True
    macro_trend_structure_break_buffer_atr_mult: float = 0.05

    # --- Stateful regime FSM (new) ---
    # Hysteresis: the regime ENTERS at score >= ENTER_SCORE and only
    # EXITS once score drops below EXIT_SCORE for ``EXIT_CONFIRM_BARS``
    # consecutive completed 5m bars. The candidate must be confirmed
    # for ``CONFIRM_BARS`` consecutive 5m bars before ENTER fires.
    macro_trend_enter_score: int = 5
    macro_trend_exit_score: int = 3
    macro_trend_confirm_bars: int = 2
    macro_trend_exit_confirm_bars: int = 2
    macro_trend_score_smoothing_bars: int = 3
    macro_trend_score_smoothing_method: str = "median"  # "median" or "mean"

    # 15m mode: "always_required" (legacy) demands 15m bullish/bearish
    # to register the 15m point; "confirm_or_contradict" (new) treats
    # bullish 15m as +1, bearish as -1, neutral as 0 (does not block).
    macro_trend_15m_mode: str = "confirm_or_contradict"
    # Module 2: VWAP/EMA trend-continuation (1m bars). Trades WITH the
    # intraday trend after a clean pullback into VWAP/EMA support
    # (long) or resistance (short) -- the dual of vwap_band_reversal.
    vwap_trend_continuation_enabled: bool = True
    vwap_trend_continuation_require_macro_trend: bool = True
    vwap_trend_continuation_min_session_bars: int = 15
    vwap_trend_continuation_fast_ema: int = 9
    vwap_trend_continuation_slow_ema: int = 21
    vwap_trend_continuation_atr_period_1m: int = 14
    vwap_trend_continuation_vwap_slope_lookback_bars: int = 4
    vwap_trend_continuation_min_vwap_slope_points: float = 0.03
    vwap_trend_continuation_min_ema_separation_points: float = 0.03
    vwap_trend_continuation_required_closes_above_below_vwap: int = 3
    vwap_trend_continuation_closes_lookback: int = 4
    vwap_trend_continuation_structure_lookback_bars: int = 4
    vwap_trend_continuation_pullback_max_distance_from_vwap_points: float = 0.40
    vwap_trend_continuation_pullback_max_distance_from_ema21_points: float = 0.30
    vwap_trend_continuation_require_pullback_touch: bool = True
    vwap_trend_continuation_pullback_lookback_bars: int = 5
    vwap_trend_continuation_pullback_tolerance_points: float = 0.05
    vwap_trend_continuation_max_break_beyond_vwap_points: float = 0.08
    vwap_trend_continuation_reclaim_buffer_points: float = 0.03
    vwap_trend_continuation_min_body_ratio: float = 0.35
    vwap_trend_continuation_min_close_location: float = 0.60
    vwap_trend_continuation_stop_buffer_points: float = 0.05
    vwap_trend_continuation_stop_buffer_atr_mult: float = 0.10
    vwap_trend_continuation_min_stop_distance_points: float = 0.08
    vwap_trend_continuation_max_stop_distance_points: float = 0.35
    vwap_trend_continuation_target1_r_mult: float = 1.0
    vwap_trend_continuation_target2_r_mult: float = 1.5
    vwap_trend_continuation_use_recent_extreme_target: bool = True
    vwap_trend_continuation_max_hold_seconds: int = 120
    vwap_trend_continuation_fail_fast_seconds: int = 45
    vwap_trend_continuation_fail_fast_min_r: float = 0.25
    vwap_trend_continuation_max_distance_from_vwap_points: float = 1.25
    vwap_trend_continuation_max_distance_from_vwap_atr_mult: float = 6.0
    vwap_trend_continuation_require_deep_pullback_when_extended: bool = True
    vwap_trend_continuation_shallow_pullback_max_vwap_distance_atr: float = 4.0
    vwap_trend_continuation_use_headroom_filter: bool = True
    vwap_trend_continuation_min_headroom_r: float = 0.80
    vwap_trend_continuation_headroom_lookback_bars: int = 20
    # Module 3: early VWAP/EMA trend-start entries. This is intentionally
    # softer than Module 2: it can trade while the macro detector is still
    # NEUTRAL if the 5m/15m score is already leaning and the fresh 1m EMA
    # cross confirms a pullback continuation.
    vwap_trend_start_enabled: bool = True
    vwap_trend_start_min_session_bars: int = 15
    vwap_trend_start_fast_ema: int = 9
    vwap_trend_start_slow_ema: int = 21
    vwap_trend_start_atr_period_1m: int = 14
    vwap_trend_start_band_mult: float = 1.0
    vwap_trend_start_min_macro_score: float = 3.0
    vwap_trend_start_require_5m_vwap_side: bool = True
    vwap_trend_start_cross_lookback_bars: int = 15
    vwap_trend_start_vwap_slope_lookback_bars: int = 4
    vwap_trend_start_min_vwap_slope_points: float = 0.0
    vwap_trend_start_min_ema_separation_points: float = 0.03
    vwap_trend_start_required_closes_above_below_vwap: int = 2
    vwap_trend_start_closes_lookback: int = 4
    vwap_trend_start_structure_lookback_bars: int = 4
    vwap_trend_start_pullback_lookback_bars: int = 6
    vwap_trend_start_pullback_tolerance_points: float = 0.05
    vwap_trend_start_max_break_beyond_vwap_points: float = 0.08
    vwap_trend_start_reclaim_buffer_points: float = 0.03
    vwap_trend_start_min_body_ratio: float = 0.35
    vwap_trend_start_min_close_location: float = 0.60
    vwap_trend_start_stop_buffer_points: float = 0.05
    vwap_trend_start_stop_buffer_atr_mult: float = 0.0
    vwap_trend_start_use_support_stop: bool = True
    vwap_trend_start_min_stop_distance_points: float = 0.08
    vwap_trend_start_max_stop_distance_points: float = 0.45
    vwap_trend_start_target1_r_mult: float = 1.0
    vwap_trend_start_target2_r_mult: float = 1.5
    vwap_trend_start_use_band_target: bool = True
    vwap_trend_start_max_hold_seconds: int = 120
    vwap_trend_start_fail_fast_seconds: int = 45
    vwap_trend_start_fail_fast_min_r: float = 0.25


# --------------------------------------------------------------------------- #
# Wilder-style EMA on 5m closes -- kept here so the engine has a single owner
# --------------------------------------------------------------------------- #
class EMA:
    """Standard EMA with alpha = 2/(period+1)."""

    def __init__(self, period: int) -> None:
        self.period = period
        self.alpha = 2.0 / (period + 1) if period > 0 else 0.0
        self.value: Optional[float] = None
        self._seed: List[float] = []

    def update(self, x: float) -> Optional[float]:
        if self.period <= 0:
            return None
        if self.value is None:
            self._seed.append(x)
            if len(self._seed) >= self.period:
                self.value = sum(self._seed) / len(self._seed)
                self._seed.clear()
            return self.value
        self.value = self.alpha * x + (1.0 - self.alpha) * self.value
        return self.value


# --------------------------------------------------------------------------- #
# 5m structure filter
# --------------------------------------------------------------------------- #
class FiveMinuteStructure:
    """Tracks the latest closed-5m range breakout.

    A bullish structure bias appears when a 5m candle closes above the
    previous N-bar high by ``break_buffer_pct``. A bearish bias appears
    when it closes below the previous N-bar low. The bias expires after
    ``valid_bars`` closed 5m bars, or immediately when price closes back
    inside the broken range.
    """

    def __init__(
        self,
        *,
        lookback_bars: int,
        break_buffer_pct: float,
        valid_bars: int,
    ) -> None:
        self.lookback_bars = max(int(lookback_bars), 1)
        self.break_buffer_pct = max(float(break_buffer_pct), 0.0)
        self.valid_bars = max(int(valid_bars), 0)

        self._bars: Deque[Bar] = deque(maxlen=self.lookback_bars)
        self.bias: Optional[Direction] = None
        self.break_ts: Optional[datetime] = None
        self.break_level: Optional[float] = None
        self.range_high: Optional[float] = None
        self.range_low: Optional[float] = None
        self.bars_since_break: Optional[int] = None

    def update(self, bar: Bar) -> None:
        if len(self._bars) >= self.lookback_bars:
            self.range_high = max(b.high for b in self._bars)
            self.range_low = min(b.low for b in self._bars)

            up_level = self.range_high * (1.0 + self.break_buffer_pct)
            down_level = self.range_low * (1.0 - self.break_buffer_pct)

            if bar.close > up_level:
                self._set_bias(Direction.LONG, bar.ts, self.range_high)
            elif bar.close < down_level:
                self._set_bias(Direction.SHORT, bar.ts, self.range_low)
            else:
                self._age_or_clear(bar)

        self._bars.append(bar)

    def allows(self, direction: Direction) -> bool:
        return self.bias == direction

    def _set_bias(self, direction: Direction, ts: datetime, level: float) -> None:
        self.bias = direction
        self.break_ts = ts
        self.break_level = level
        self.bars_since_break = 0

    def _age_or_clear(self, bar: Bar) -> None:
        if self.bias is None:
            return

        if self.break_level is not None:
            if self.bias == Direction.LONG and bar.close < self.break_level:
                self._clear()
                return
            if self.bias == Direction.SHORT and bar.close > self.break_level:
                self._clear()
                return

        if self.bars_since_break is None:
            self.bars_since_break = 0
        else:
            self.bars_since_break += 1

        if self.valid_bars > 0 and self.bars_since_break >= self.valid_bars:
            self._clear()

    def _clear(self) -> None:
        self.bias = None
        self.break_ts = None
        self.break_level = None
        self.bars_since_break = None

    def state_summary(self) -> dict:
        return {
            "bias": self.bias.value if self.bias else None,
            "lookback_bars": self.lookback_bars,
            "break_buffer_pct": self.break_buffer_pct,
            "valid_bars": self.valid_bars,
            "break_ts": self.break_ts.isoformat() if self.break_ts else None,
            "break_level": self.break_level,
            "range_high": self.range_high,
            "range_low": self.range_low,
            "bars_since_break": self.bars_since_break,
            "ready": len(self._bars) >= self.lookback_bars,
        }


def _macro_filters_allow(
    *,
    direction: Direction,
    bar: Bar,
    cfg: SignalConfig,
    vwap: Optional[float],
    bias_ema_5m: Optional[float],
    structure: Optional[FiveMinuteStructure],
    require_vwap_regime: bool,
    require_structure: bool,
) -> bool:
    """Shared directional filters for all scalper entry modules."""
    if require_vwap_regime and vwap is not None:
        if direction == Direction.LONG and bar.close < vwap:
            return False
        if direction == Direction.SHORT and bar.close > vwap:
            return False

    if bias_ema_5m is not None and cfg.bias_ema_period > 0:
        if direction == Direction.LONG and bar.close < bias_ema_5m:
            return False
        if direction == Direction.SHORT and bar.close > bias_ema_5m:
            return False

    if require_structure and (
        structure is None or not structure.allows(direction)
    ):
        return False
    return True


# --------------------------------------------------------------------------- #
# Per-direction state machine
# --------------------------------------------------------------------------- #
class _DirectionMachine:
    """Tracks IDLE/IMPULSE/PULLBACK/ARMED/COOLDOWN for one direction."""

    def __init__(self, direction: Direction, cfg: SignalConfig) -> None:
        self.direction = direction
        self.cfg = cfg
        self.state = State.IDLE
        self.leg_low: float = 0.0
        self.leg_high: float = 0.0
        self.leg_anchor_ts: Optional[datetime] = None
        self.pullback_extreme: float = 0.0
        self.armed_at: Optional[datetime] = None
        self.cooldown_until: Optional[datetime] = None

    # ------------------------------------------------------------------ #
    # transitions
    # ------------------------------------------------------------------ #
    def reset(self) -> None:
        self.state = State.IDLE
        self.leg_low = 0.0
        self.leg_high = 0.0
        self.leg_anchor_ts = None
        self.pullback_extreme = 0.0
        self.armed_at = None

    def _enter_cooldown(self, now: datetime) -> None:
        self.cooldown_until = now + timedelta(seconds=self.cfg.fire_cooldown_s)
        self.reset()
        self.state = State.COOLDOWN

    def _maybe_exit_cooldown(self, now: datetime) -> None:
        if self.state == State.COOLDOWN and (
            self.cooldown_until is None or now >= self.cooldown_until
        ):
            self.state = State.IDLE
            self.cooldown_until = None

    # ------------------------------------------------------------------ #
    # main entry point
    # ------------------------------------------------------------------ #
    def on_bar(
        self,
        bar: Bar,
        ref_close: Optional[float],
        recent_lows: List[float],
        recent_highs: List[float],
        vwap: Optional[float],
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
    ) -> Optional[FireSignal]:
        """Process one 5s bar; return a :class:`FireSignal` on transition.

        ``ref_close`` is the close ``impulse_lookback_bars`` bars ago
        (``None`` when we haven't accumulated enough history yet).
        ``recent_lows`` / ``recent_highs`` are the last
        ``impulse_lookback_bars`` bars INCLUDING the just-closed ``bar``.
        """
        self._maybe_exit_cooldown(bar.ts)
        if self.state == State.COOLDOWN:
            return None

        # Arm timeout: if we've sat ARMED too long without a confirming
        # bar, drop back to IDLE so a new fresh leg has to set up.
        if (
            self.state == State.ARMED
            and self.armed_at is not None
            and (bar.ts - self.armed_at).total_seconds() > self.cfg.arm_timeout_s
        ):
            log.debug("%s arm timeout — resetting", self.direction.value)
            self.reset()

        # ---------- ARMED: look for confirming bar in impulse direction --
        if self.state == State.ARMED:
            return self._maybe_fire(bar, vwap, bias_ema_5m, structure)

        # ---------- PULLBACK: deepen extreme, watch for ARM band ---------
        if self.state == State.PULLBACK:
            self._update_pullback(bar)
            armed = self._check_arm(bar, vwap, bias_ema_5m, structure)
            if armed:
                self.state = State.ARMED
                self.armed_at = bar.ts
            return None

        # ---------- IDLE / IMPULSE: scan for new impulse leg --------------
        if ref_close is None or ref_close <= 0:
            return None
        leg_pct = (bar.close - ref_close) / ref_close

        if self.direction == Direction.LONG and leg_pct >= self.cfg.impulse_min_pct:
            self.leg_low = min(recent_lows) if recent_lows else bar.low
            self.leg_high = max(recent_highs) if recent_highs else bar.high
            self.leg_anchor_ts = bar.ts
            self.pullback_extreme = bar.close   # hasn't pulled back yet
            self.state = State.PULLBACK
            log.debug(
                "LONG impulse: leg=%.2f→%.2f (%.3f%%)",
                ref_close, bar.close, leg_pct * 100,
            )
        elif (
            self.direction == Direction.SHORT
            and leg_pct <= -self.cfg.impulse_min_pct
        ):
            self.leg_low = min(recent_lows) if recent_lows else bar.low
            self.leg_high = max(recent_highs) if recent_highs else bar.high
            self.leg_anchor_ts = bar.ts
            self.pullback_extreme = bar.close
            self.state = State.PULLBACK
            log.debug(
                "SHORT impulse: leg=%.2f→%.2f (%.3f%%)",
                ref_close, bar.close, leg_pct * 100,
            )
        return None

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _update_pullback(self, bar: Bar) -> None:
        """Track the deepest retracement of the leg."""
        if self.direction == Direction.LONG:
            # Pullback = price coming DOWN from leg_high. Use bar.low
            # so a wick that pierces deeper still counts.
            self.pullback_extreme = min(self.pullback_extreme, bar.low)
            # If the pullback breaks below the leg origin (leg_low) the
            # leg is invalidated — reset so we don't fire on a broken
            # structure.
            if bar.low < self.leg_low:
                self.reset()
        else:  # SHORT
            self.pullback_extreme = max(self.pullback_extreme, bar.high)
            if bar.high > self.leg_high:
                self.reset()

    def _check_arm(
        self,
        bar: Bar,
        vwap: Optional[float],
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
    ) -> bool:
        """Return True if pullback is in the [min, max]% retracement band
        AND the directional macro filters (VWAP, 5m EMA, 5m structure)
        agree."""
        leg_size = self.leg_high - self.leg_low
        if leg_size <= 0:
            return False

        if self.direction == Direction.LONG:
            retrace = (self.leg_high - self.pullback_extreme) / leg_size
        else:
            retrace = (self.pullback_extreme - self.leg_low) / leg_size

        if not (self.cfg.pullback_min_pct <= retrace <= self.cfg.pullback_max_pct):
            return False

        return _macro_filters_allow(
            direction=self.direction,
            bar=bar,
            cfg=self.cfg,
            vwap=vwap,
            bias_ema_5m=bias_ema_5m,
            structure=structure,
            require_vwap_regime=True,
            require_structure=self.cfg.structure_filter_enabled,
        )

    def _maybe_fire(
        self,
        bar: Bar,
        vwap: Optional[float],
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
    ) -> Optional[FireSignal]:
        """While ARMED, fire on the first 5s bar that resumes the impulse
        direction (close back above the pullback extreme for longs, below
        for shorts) without invalidating the leg."""
        if not _macro_filters_allow(
            direction=self.direction,
            bar=bar,
            cfg=self.cfg,
            vwap=vwap,
            bias_ema_5m=bias_ema_5m,
            structure=structure,
            require_vwap_regime=True,
            require_structure=self.cfg.structure_filter_enabled,
        ):
            log.debug("%s blocked by macro filters; resetting", self.direction.value)
            self.reset()
            return None

        fired = False
        if self.direction == Direction.LONG:
            # Need a confirming up-bar that closes above the pullback low.
            if bar.close > bar.open and bar.close > self.pullback_extreme:
                fired = True
        else:
            if bar.close < bar.open and bar.close < self.pullback_extreme:
                fired = True
        if not fired:
            return None

        sig = FireSignal(
            ts=bar.ts,
            direction=self.direction,
            trigger_price=bar.close,
            impulse_low=self.leg_low,
            impulse_high=self.leg_high,
            pullback_extreme=self.pullback_extreme,
            vwap=vwap,
            bias_ema_5m=bias_ema_5m,
            reason=(
                f"Impulse-pullback {self.direction.value}: "
                f"{self._retrace_pct():.0%} of leg "
                f"[{self.leg_low:.2f},{self.leg_high:.2f}] confirmed "
                f"@ {bar.close:.2f}"
            ),
            strategy="impulse_pullback",
        )
        self._enter_cooldown(bar.ts)
        return sig

    def _retrace_pct(self) -> float:
        leg_size = self.leg_high - self.leg_low
        if leg_size <= 0:
            return 0.0
        if self.direction == Direction.LONG:
            return (self.leg_high - self.pullback_extreme) / leg_size
        return (self.pullback_extreme - self.leg_low) / leg_size


# --------------------------------------------------------------------------- #
# Big-candle 5s continuation
# --------------------------------------------------------------------------- #
@dataclass
class _BigCandleSetup:
    direction: Direction
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    avg_range: float
    avg_volume: float
    atr_5s: Optional[float]
    ema_5s: Optional[float]
    bars_waited: int = 0

    @property
    def midpoint(self) -> float:
        return (self.high + self.low) / 2.0


class BigCandleBreakStrategy:
    """Enter only after a high-volume 5s impulse candle is confirmed."""

    def __init__(self, cfg: SignalConfig) -> None:
        self.cfg = cfg
        lookback = max(int(cfg.big_candle_lookback_bars), 1)
        atr_period = max(int(cfg.big_candle_atr_period_5s), 1)
        self._ranges: Deque[float] = deque(maxlen=lookback)
        self._volumes: Deque[float] = deque(maxlen=lookback)
        self._true_ranges: Deque[float] = deque(maxlen=atr_period)
        self._last_close: Optional[float] = None
        self.ema_5s = EMA(cfg.big_candle_ema_period_5s)
        self.long_setup: Optional[_BigCandleSetup] = None
        self.short_setup: Optional[_BigCandleSetup] = None
        self.long_cooldown_until: Optional[datetime] = None
        self.short_cooldown_until: Optional[datetime] = None

    def on_bar_5s(
        self,
        bar: Bar,
        vwap: Optional[float],
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
    ) -> List[FireSignal]:
        ema_5s = self.ema_5s.update(bar.close)
        avg_range = self._avg(self._ranges)
        avg_volume = self._avg(self._volumes)
        atr_5s = self._avg(self._true_ranges)

        signals: List[FireSignal] = []
        if self.cfg.big_candle_enabled:
            for direction in (Direction.LONG, Direction.SHORT):
                sig = self._maybe_fire(
                    direction=direction,
                    bar=bar,
                    vwap=vwap,
                    ema_5s=ema_5s,
                    atr_5s=atr_5s,
                    bias_ema_5m=bias_ema_5m,
                    structure=structure,
                )
                if sig is not None:
                    signals.append(sig)

            self._maybe_arm(
                bar=bar,
                vwap=vwap,
                ema_5s=ema_5s,
                atr_5s=atr_5s,
                avg_range=avg_range,
                avg_volume=avg_volume,
                bias_ema_5m=bias_ema_5m,
                structure=structure,
            )

        self._record_bar(bar)
        return signals

    def _maybe_fire(
        self,
        *,
        direction: Direction,
        bar: Bar,
        vwap: Optional[float],
        ema_5s: Optional[float],
        atr_5s: Optional[float],
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
    ) -> Optional[FireSignal]:
        setup = self.long_setup if direction == Direction.LONG else self.short_setup
        if setup is None:
            return None

        setup.bars_waited += 1
        timeout = max(int(self.cfg.big_candle_timeout_bars), 1)
        if setup.bars_waited > timeout:
            self._clear_setup(direction)
            return None

        tick = max(float(self.cfg.big_candle_tick_size), 0.0)
        ticks = max(int(self.cfg.big_candle_breakout_buffer_ticks), 0)
        buffer = tick * ticks

        if direction == Direction.LONG:
            break_price = setup.high + buffer
            broke = (
                bar.high >= break_price
                and bar.close >= break_price
                and bar.close >= bar.open
                and bar.close >= setup.midpoint
            )
        else:
            break_price = setup.low - buffer
            broke = (
                bar.low <= break_price
                and bar.close <= break_price
                and bar.close <= bar.open
                and bar.close <= setup.midpoint
            )
        if not broke:
            return None

        if not self._directional_filters_allow(
            direction=direction,
            bar=bar,
            vwap=vwap,
            ema_5s=ema_5s,
            atr_5s=atr_5s,
            bias_ema_5m=bias_ema_5m,
            structure=structure,
        ):
            self._clear_setup(direction)
            return None

        sig = FireSignal(
            ts=bar.ts,
            direction=direction,
            trigger_price=break_price,
            impulse_low=setup.low,
            impulse_high=setup.high,
            pullback_extreme=setup.low
            if direction == Direction.LONG else setup.high,
            vwap=vwap,
            bias_ema_5m=bias_ema_5m,
            reason=(
                f"Big-candle {direction.value}: 5s range "
                f"{setup.high - setup.low:.2f} vs avg {setup.avg_range:.2f}, "
                f"volume {setup.avg_volume:.0f} avg confirmed through "
                f"{break_price:.2f}"
            ),
            strategy="big_candle",
        )
        self._enter_cooldown(direction, bar.ts)
        return sig

    def _maybe_arm(
        self,
        *,
        bar: Bar,
        vwap: Optional[float],
        ema_5s: Optional[float],
        atr_5s: Optional[float],
        avg_range: Optional[float],
        avg_volume: Optional[float],
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
    ) -> None:
        if avg_range is None or avg_volume is None or avg_range <= 0:
            return
        if len(self._ranges) < max(int(self.cfg.big_candle_lookback_bars), 1):
            return
        if len(self._volumes) < max(int(self.cfg.big_candle_lookback_bars), 1):
            return
        if atr_5s is None or atr_5s <= 0:
            return

        candle_range = bar.high - bar.low
        if candle_range <= 0:
            return
        body = abs(bar.close - bar.open)
        body_ratio = body / candle_range
        volume = float(bar.volume or 0.0)

        if candle_range < self.cfg.big_candle_range_mult * avg_range:
            return
        if volume < self.cfg.big_candle_volume_mult * avg_volume:
            return
        if body_ratio < self.cfg.big_candle_body_min_ratio:
            return

        near = max(float(self.cfg.big_candle_close_near_extreme_ratio), 0.0)
        if bar.close > bar.open:
            if (bar.high - bar.close) > candle_range * near:
                return
            direction = Direction.LONG
        elif bar.close < bar.open:
            if (bar.close - bar.low) > candle_range * near:
                return
            direction = Direction.SHORT
        else:
            return

        if not self._directional_filters_allow(
            direction=direction,
            bar=bar,
            vwap=vwap,
            ema_5s=ema_5s,
            atr_5s=atr_5s,
            bias_ema_5m=bias_ema_5m,
            structure=structure,
        ):
            return

        setup = _BigCandleSetup(
            direction=direction,
            ts=bar.ts,
            open=bar.open,
            high=bar.high,
            low=bar.low,
            close=bar.close,
            avg_range=avg_range,
            avg_volume=avg_volume,
            atr_5s=atr_5s,
            ema_5s=ema_5s,
        )
        if direction == Direction.LONG:
            self.long_setup = setup
        else:
            self.short_setup = setup

    def _directional_filters_allow(
        self,
        *,
        direction: Direction,
        bar: Bar,
        vwap: Optional[float],
        ema_5s: Optional[float],
        atr_5s: Optional[float],
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
    ) -> bool:
        cooldown = (
            self.long_cooldown_until
            if direction == Direction.LONG else self.short_cooldown_until
        )
        if cooldown is not None and bar.ts < cooldown:
            return False

        if vwap is None or vwap <= 0:
            return False
        if atr_5s is None or atr_5s <= 0:
            return False

        if not _macro_filters_allow(
            direction=direction,
            bar=bar,
            cfg=self.cfg,
            vwap=vwap,
            bias_ema_5m=bias_ema_5m,
            structure=structure,
            require_vwap_regime=True,
            require_structure=self.cfg.big_candle_require_structure,
        ):
            return False

        if ema_5s is not None and self.cfg.big_candle_ema_period_5s > 0:
            if direction == Direction.LONG and bar.close < ema_5s:
                return False
            if direction == Direction.SHORT and bar.close > ema_5s:
                return False

        atr_distance = self.cfg.big_candle_vwap_atr_max_mult * atr_5s
        pct_distance = (
            max(float(self.cfg.big_candle_vwap_min_distance_pct), 0.0)
            * bar.close
        )
        max_vwap_distance = max(atr_distance, pct_distance)
        if max_vwap_distance > 0 and abs(bar.close - vwap) > max_vwap_distance:
            return False
        return True

    def _record_bar(self, bar: Bar) -> None:
        candle_range = max(bar.high - bar.low, 0.0)
        if self._last_close is None:
            true_range = candle_range
        else:
            true_range = max(
                candle_range,
                abs(bar.high - self._last_close),
                abs(bar.low - self._last_close),
            )
        self._ranges.append(candle_range)
        self._volumes.append(float(bar.volume or 0.0))
        self._true_ranges.append(true_range)
        self._last_close = bar.close

    def _avg(self, values: Deque[float]) -> Optional[float]:
        if not values:
            return None
        return sum(values) / len(values)

    def _enter_cooldown(self, direction: Direction, now: datetime) -> None:
        self._clear_setup(direction)
        until = now + timedelta(seconds=self.cfg.fire_cooldown_s)
        if direction == Direction.LONG:
            self.long_cooldown_until = until
        else:
            self.short_cooldown_until = until

    def _clear_setup(self, direction: Direction) -> None:
        if direction == Direction.LONG:
            self.long_setup = None
        else:
            self.short_setup = None

    def reset(self) -> None:
        self._ranges.clear()
        self._volumes.clear()
        self._true_ranges.clear()
        self._last_close = None
        self.ema_5s = EMA(self.cfg.big_candle_ema_period_5s)
        self.long_setup = None
        self.short_setup = None
        self.long_cooldown_until = None
        self.short_cooldown_until = None

    def state_summary(self) -> dict:
        return {
            "enabled": self.cfg.big_candle_enabled,
            "lookback_bars": self.cfg.big_candle_lookback_bars,
            "ready": (
                len(self._ranges)
                >= max(int(self.cfg.big_candle_lookback_bars), 1)
            ),
            "ema_5s": self.ema_5s.value,
            "long_pending": self.long_setup is not None,
            "short_pending": self.short_setup is not None,
            "long_big_candle_ts": (
                self.long_setup.ts.isoformat() if self.long_setup else None
            ),
            "short_big_candle_ts": (
                self.short_setup.ts.isoformat() if self.short_setup else None
            ),
        }


# --------------------------------------------------------------------------- #
# Breakout-retest continuation
# --------------------------------------------------------------------------- #
class _RetestState:
    def __init__(self) -> None:
        self.state = State.IDLE
        self.break_ts: Optional[datetime] = None
        self.level: Optional[float] = None
        self.extreme: Optional[float] = None
        self.touched_at: Optional[datetime] = None
        self.cooldown_until: Optional[datetime] = None
        self.failed_break_ts: Optional[datetime] = None
        self.used_break_ts: Optional[datetime] = None

    def reset(self) -> None:
        self.state = State.IDLE
        self.break_ts = None
        self.level = None
        self.extreme = None
        self.touched_at = None
        self.failed_break_ts = None


class BreakoutRetestStrategy:
    """Enter on a 5s confirmation after a 5m breakout-level retest."""

    def __init__(self, cfg: SignalConfig) -> None:
        self.cfg = cfg
        self.long = _RetestState()
        self.short = _RetestState()

    def on_bar_5s(
        self,
        bar: Bar,
        vwap: Optional[float],
        bias_ema_5m: Optional[float],
        structure: FiveMinuteStructure,
    ) -> List[FireSignal]:
        if not self.cfg.breakout_retest_enabled:
            return []
        signals: List[FireSignal] = []
        for direction, state in (
            (Direction.LONG, self.long),
            (Direction.SHORT, self.short),
        ):
            sig = self._on_direction(
                direction, state, bar, vwap, bias_ema_5m, structure
            )
            if sig is not None:
                signals.append(sig)
        return signals

    def _on_direction(
        self,
        direction: Direction,
        state: _RetestState,
        bar: Bar,
        vwap: Optional[float],
        bias_ema_5m: Optional[float],
        structure: FiveMinuteStructure,
    ) -> Optional[FireSignal]:
        if state.cooldown_until is not None and bar.ts < state.cooldown_until:
            return None

        if (
            structure.bias != direction
            or structure.break_ts is None
            or structure.break_level is None
        ):
            state.reset()
            return None

        if (
            state.failed_break_ts == structure.break_ts
            or state.used_break_ts == structure.break_ts
        ):
            return None

        if state.break_ts != structure.break_ts:
            state.reset()
            state.break_ts = structure.break_ts
            state.level = structure.break_level
            state.state = State.PULLBACK

        if state.level is None:
            return None

        if (
            state.touched_at is not None
            and (bar.ts - state.touched_at).total_seconds()
            > self.cfg.breakout_retest_timeout_s
        ):
            state.reset()
            return None

        level = state.level
        touch_band = level * self.cfg.breakout_retest_tolerance_pct
        fail_band = level * self.cfg.breakout_retest_fail_pct

        if direction == Direction.LONG:
            if bar.close < level - fail_band:
                failed_ts = state.break_ts
                state.reset()
                state.failed_break_ts = failed_ts
                return None
            if bar.low <= level + touch_band:
                state.state = State.ARMED
                state.touched_at = state.touched_at or bar.ts
                state.extreme = (
                    bar.low if state.extreme is None
                    else min(state.extreme, bar.low)
                )
            if (
                state.state == State.ARMED
                and bar.close > bar.open
                and bar.close > level
                and _macro_filters_allow(
                    direction=direction,
                    bar=bar,
                    cfg=self.cfg,
                    vwap=vwap,
                    bias_ema_5m=bias_ema_5m,
                    structure=structure,
                    require_vwap_regime=True,
                    require_structure=True,
                )
            ):
                extreme = state.extreme if state.extreme is not None else bar.low
                sig = FireSignal(
                    ts=bar.ts,
                    direction=direction,
                    trigger_price=bar.close,
                    impulse_low=level,
                    impulse_high=max(level, bar.high),
                    pullback_extreme=extreme,
                    vwap=vwap,
                    bias_ema_5m=bias_ema_5m,
                    reason=(
                        f"Breakout-retest LONG: 5m break level "
                        f"{level:.2f} held; 5s reclaim @ {bar.close:.2f}"
                    ),
                    strategy="breakout_retest",
                )
                self._cooldown(state, bar.ts)
                return sig
        else:
            if bar.close > level + fail_band:
                failed_ts = state.break_ts
                state.reset()
                state.failed_break_ts = failed_ts
                return None
            if bar.high >= level - touch_band:
                state.state = State.ARMED
                state.touched_at = state.touched_at or bar.ts
                state.extreme = (
                    bar.high if state.extreme is None
                    else max(state.extreme, bar.high)
                )
            if (
                state.state == State.ARMED
                and bar.close < bar.open
                and bar.close < level
                and _macro_filters_allow(
                    direction=direction,
                    bar=bar,
                    cfg=self.cfg,
                    vwap=vwap,
                    bias_ema_5m=bias_ema_5m,
                    structure=structure,
                    require_vwap_regime=True,
                    require_structure=True,
                )
            ):
                extreme = state.extreme if state.extreme is not None else bar.high
                sig = FireSignal(
                    ts=bar.ts,
                    direction=direction,
                    trigger_price=bar.close,
                    impulse_low=min(level, bar.low),
                    impulse_high=level,
                    pullback_extreme=extreme,
                    vwap=vwap,
                    bias_ema_5m=bias_ema_5m,
                    reason=(
                        f"Breakout-retest SHORT: 5m break level "
                        f"{level:.2f} held; 5s reject @ {bar.close:.2f}"
                    ),
                    strategy="breakout_retest",
                )
                self._cooldown(state, bar.ts)
                return sig
        return None

    def _cooldown(self, state: _RetestState, now: datetime) -> None:
        used_ts = state.break_ts
        state.reset()
        state.state = State.COOLDOWN
        state.cooldown_until = now + timedelta(seconds=self.cfg.fire_cooldown_s)
        state.used_break_ts = used_ts

    def reset(self) -> None:
        self.long = _RetestState()
        self.short = _RetestState()

    def state_summary(self) -> dict:
        return {
            "enabled": self.cfg.breakout_retest_enabled,
            "long": self.long.state.value,
            "short": self.short.state.value,
            "long_level": self.long.level,
            "short_level": self.short.level,
            "long_touched_at": (
                self.long.touched_at.isoformat() if self.long.touched_at else None
            ),
            "short_touched_at": (
                self.short.touched_at.isoformat() if self.short.touched_at else None
            ),
            "long_failed_break_ts": (
                self.long.failed_break_ts.isoformat()
                if self.long.failed_break_ts else None
            ),
            "short_failed_break_ts": (
                self.short.failed_break_ts.isoformat()
                if self.short.failed_break_ts else None
            ),
            "long_used_break_ts": (
                self.long.used_break_ts.isoformat()
                if self.long.used_break_ts else None
            ),
            "short_used_break_ts": (
                self.short.used_break_ts.isoformat()
                if self.short.used_break_ts else None
            ),
        }


# --------------------------------------------------------------------------- #
# VWAP reclaim / reject
# --------------------------------------------------------------------------- #
class _VwapState:
    def __init__(self) -> None:
        self.ready = False
        self.extreme: Optional[float] = None
        self.touched_at: Optional[datetime] = None
        self.cooldown_until: Optional[datetime] = None

    def reset_setup(self) -> None:
        self.ready = False
        self.extreme = None
        self.touched_at = None


class VwapReclaimStrategy:
    """Enter when price flushes through VWAP and reclaims/rejects it."""

    def __init__(self, cfg: SignalConfig) -> None:
        self.cfg = cfg
        self.long = _VwapState()
        self.short = _VwapState()

    def on_bar_5s(
        self,
        bar: Bar,
        vwap: Optional[float],
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
    ) -> List[FireSignal]:
        if not self.cfg.vwap_reclaim_enabled or vwap is None or vwap <= 0:
            return []
        signals: List[FireSignal] = []
        for direction, state in (
            (Direction.LONG, self.long),
            (Direction.SHORT, self.short),
        ):
            sig = self._on_direction(
                direction, state, bar, vwap, bias_ema_5m, structure
            )
            if sig is not None:
                signals.append(sig)
        return signals

    def _on_direction(
        self,
        direction: Direction,
        state: _VwapState,
        bar: Bar,
        vwap: float,
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
    ) -> Optional[FireSignal]:
        if state.cooldown_until is not None and bar.ts < state.cooldown_until:
            return None

        if (
            state.touched_at is not None
            and (bar.ts - state.touched_at).total_seconds()
            > self.cfg.vwap_reclaim_timeout_s
        ):
            state.reset_setup()

        excursion = vwap * self.cfg.vwap_reclaim_min_excursion_pct
        buffer = vwap * self.cfg.vwap_reclaim_buffer_pct

        if direction == Direction.LONG:
            if bar.low <= vwap - excursion:
                state.ready = True
                state.touched_at = state.touched_at or bar.ts
                state.extreme = (
                    bar.low if state.extreme is None
                    else min(state.extreme, bar.low)
                )
            if (
                state.ready
                and bar.close > bar.open
                and bar.close >= vwap + buffer
                and _macro_filters_allow(
                    direction=direction,
                    bar=bar,
                    cfg=self.cfg,
                    vwap=vwap,
                    bias_ema_5m=bias_ema_5m,
                    structure=structure,
                    require_vwap_regime=False,
                    require_structure=self.cfg.vwap_reclaim_require_structure,
                )
            ):
                extreme = state.extreme if state.extreme is not None else bar.low
                sig = FireSignal(
                    ts=bar.ts,
                    direction=direction,
                    trigger_price=bar.close,
                    impulse_low=extreme,
                    impulse_high=max(bar.high, vwap),
                    pullback_extreme=extreme,
                    vwap=vwap,
                    bias_ema_5m=bias_ema_5m,
                    reason=(
                        f"VWAP reclaim LONG: flushed below VWAP {vwap:.2f} "
                        f"and reclaimed @ {bar.close:.2f}"
                    ),
                    strategy="vwap_reclaim",
                )
                self._cooldown(state, bar.ts)
                return sig
        else:
            if bar.high >= vwap + excursion:
                state.ready = True
                state.touched_at = state.touched_at or bar.ts
                state.extreme = (
                    bar.high if state.extreme is None
                    else max(state.extreme, bar.high)
                )
            if (
                state.ready
                and bar.close < bar.open
                and bar.close <= vwap - buffer
                and _macro_filters_allow(
                    direction=direction,
                    bar=bar,
                    cfg=self.cfg,
                    vwap=vwap,
                    bias_ema_5m=bias_ema_5m,
                    structure=structure,
                    require_vwap_regime=False,
                    require_structure=self.cfg.vwap_reclaim_require_structure,
                )
            ):
                extreme = state.extreme if state.extreme is not None else bar.high
                sig = FireSignal(
                    ts=bar.ts,
                    direction=direction,
                    trigger_price=bar.close,
                    impulse_low=min(bar.low, vwap),
                    impulse_high=extreme,
                    pullback_extreme=extreme,
                    vwap=vwap,
                    bias_ema_5m=bias_ema_5m,
                    reason=(
                        f"VWAP reject SHORT: squeezed above VWAP {vwap:.2f} "
                        f"and rejected @ {bar.close:.2f}"
                    ),
                    strategy="vwap_reclaim",
                )
                self._cooldown(state, bar.ts)
                return sig
        return None

    def _cooldown(self, state: _VwapState, now: datetime) -> None:
        state.reset_setup()
        state.cooldown_until = now + timedelta(seconds=self.cfg.fire_cooldown_s)

    def reset(self) -> None:
        self.long.reset_setup()
        self.short.reset_setup()

    def state_summary(self) -> dict:
        return {
            "enabled": self.cfg.vwap_reclaim_enabled,
            "require_structure": self.cfg.vwap_reclaim_require_structure,
            "long_ready": self.long.ready,
            "short_ready": self.short.ready,
            "long_extreme": self.long.extreme,
            "short_extreme": self.short.extreme,
            "long_touched_at": (
                self.long.touched_at.isoformat() if self.long.touched_at else None
            ),
            "short_touched_at": (
                self.short.touched_at.isoformat() if self.short.touched_at else None
            ),
        }


# --------------------------------------------------------------------------- #
# Public engine — owns both direction machines + the 5m bias EMA
# --------------------------------------------------------------------------- #
class VwapLossStrategy:
    """Short when price crosses from above VWAP to below VWAP."""

    def __init__(self, cfg: SignalConfig) -> None:
        self.cfg = cfg
        self.prev_close: Optional[float] = None
        self.prev_vwap: Optional[float] = None
        self.cooldown_until: Optional[datetime] = None

    def on_bar_5s(
        self,
        bar: Bar,
        vwap: Optional[float],
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
    ) -> List[FireSignal]:
        if not self.cfg.vwap_loss_enabled or vwap is None or vwap <= 0:
            self._remember(bar, vwap)
            return []
        sig = self._maybe_fire(bar, vwap, bias_ema_5m, structure)
        self._remember(bar, vwap)
        return [sig] if sig is not None else []

    def _maybe_fire(
        self,
        bar: Bar,
        vwap: float,
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
    ) -> Optional[FireSignal]:
        if self.cooldown_until is not None and bar.ts < self.cooldown_until:
            return None
        if self.prev_close is None or self.prev_vwap is None:
            return None

        prior_buffer = self.prev_vwap * self.cfg.vwap_loss_min_prior_distance_pct
        break_buffer = vwap * self.cfg.vwap_loss_buffer_pct
        candle_range = bar.high - bar.low
        if candle_range <= 0:
            return None
        body_ratio = abs(bar.close - bar.open) / candle_range

        crossed_down = (
            self.prev_close >= self.prev_vwap + prior_buffer
            and bar.close <= vwap - break_buffer
        )
        if not (
            crossed_down
            and bar.close < bar.open
            and body_ratio >= self.cfg.vwap_loss_min_body_ratio
            and _macro_filters_allow(
                direction=Direction.SHORT,
                bar=bar,
                cfg=self.cfg,
                vwap=vwap,
                bias_ema_5m=bias_ema_5m,
                structure=structure,
                require_vwap_regime=True,
                require_structure=self.cfg.vwap_loss_require_structure,
            )
        ):
            return None

        stop_anchor = max(bar.high, vwap, self.prev_close)
        sig = FireSignal(
            ts=bar.ts,
            direction=Direction.SHORT,
            trigger_price=bar.close,
            impulse_low=min(bar.low, vwap),
            impulse_high=stop_anchor,
            pullback_extreme=stop_anchor,
            vwap=vwap,
            bias_ema_5m=bias_ema_5m,
            reason=(
                f"VWAP loss SHORT: closed below VWAP {vwap:.2f} "
                f"after holding above; trigger @ {bar.close:.2f}"
            ),
            strategy="vwap_loss",
        )
        self.cooldown_until = bar.ts + timedelta(seconds=self.cfg.fire_cooldown_s)
        return sig

    def _remember(self, bar: Bar, vwap: Optional[float]) -> None:
        self.prev_close = bar.close
        self.prev_vwap = vwap if vwap is not None and vwap > 0 else None

    def reset(self) -> None:
        self.prev_close = None
        self.prev_vwap = None
        self.cooldown_until = None

    def state_summary(self) -> dict:
        return {
            "enabled": self.cfg.vwap_loss_enabled,
            "require_structure": self.cfg.vwap_loss_require_structure,
            "prev_close": self.prev_close,
            "prev_vwap": self.prev_vwap,
            "cooldown_until": (
                self.cooldown_until.isoformat() if self.cooldown_until else None
            ),
        }


class VwapGainStrategy:
    """Long when price crosses from below VWAP to above VWAP."""

    def __init__(self, cfg: SignalConfig) -> None:
        self.cfg = cfg
        self.prev_close: Optional[float] = None
        self.prev_vwap: Optional[float] = None
        self.cooldown_until: Optional[datetime] = None

    def on_bar_5s(
        self,
        bar: Bar,
        vwap: Optional[float],
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
    ) -> List[FireSignal]:
        if not self.cfg.vwap_gain_enabled or vwap is None or vwap <= 0:
            self._remember(bar, vwap)
            return []
        sig = self._maybe_fire(bar, vwap, bias_ema_5m, structure)
        self._remember(bar, vwap)
        return [sig] if sig is not None else []

    def _maybe_fire(
        self,
        bar: Bar,
        vwap: float,
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
    ) -> Optional[FireSignal]:
        if self.cooldown_until is not None and bar.ts < self.cooldown_until:
            return None
        if self.prev_close is None or self.prev_vwap is None:
            return None

        prior_buffer = self.prev_vwap * self.cfg.vwap_gain_min_prior_distance_pct
        break_buffer = vwap * self.cfg.vwap_gain_buffer_pct
        candle_range = bar.high - bar.low
        if candle_range <= 0:
            return None
        body_ratio = abs(bar.close - bar.open) / candle_range

        crossed_up = (
            self.prev_close <= self.prev_vwap - prior_buffer
            and bar.close >= vwap + break_buffer
        )
        if not (
            crossed_up
            and bar.close > bar.open
            and body_ratio >= self.cfg.vwap_gain_min_body_ratio
            and _macro_filters_allow(
                direction=Direction.LONG,
                bar=bar,
                cfg=self.cfg,
                vwap=vwap,
                bias_ema_5m=bias_ema_5m,
                structure=structure,
                require_vwap_regime=True,
                require_structure=self.cfg.vwap_gain_require_structure,
            )
        ):
            return None

        stop_anchor = min(bar.low, vwap, self.prev_close)
        sig = FireSignal(
            ts=bar.ts,
            direction=Direction.LONG,
            trigger_price=bar.close,
            impulse_low=stop_anchor,
            impulse_high=max(bar.high, vwap),
            pullback_extreme=stop_anchor,
            vwap=vwap,
            bias_ema_5m=bias_ema_5m,
            reason=(
                f"VWAP gain LONG: closed above VWAP {vwap:.2f} "
                f"after holding below; trigger @ {bar.close:.2f}"
            ),
            strategy="vwap_gain",
        )
        self.cooldown_until = bar.ts + timedelta(seconds=self.cfg.fire_cooldown_s)
        return sig

    def _remember(self, bar: Bar, vwap: Optional[float]) -> None:
        self.prev_close = bar.close
        self.prev_vwap = vwap if vwap is not None and vwap > 0 else None

    def reset(self) -> None:
        self.prev_close = None
        self.prev_vwap = None
        self.cooldown_until = None

    def state_summary(self) -> dict:
        return {
            "enabled": self.cfg.vwap_gain_enabled,
            "require_structure": self.cfg.vwap_gain_require_structure,
            "prev_close": self.prev_close,
            "prev_vwap": self.prev_vwap,
            "cooldown_until": (
                self.cooldown_until.isoformat() if self.cooldown_until else None
            ),
        }


class VwapBandReversalStrategy:
    """Mean-reversion entries at the 1m session VWAP +/- stdev bands."""

    def __init__(self, cfg: SignalConfig) -> None:
        self.cfg = cfg
        self.session_date = None
        self.vol_sum = 0.0
        self.pv_sum = 0.0
        self.p2v_sum = 0.0
        self.session_bars = 0
        self.prev_close: Optional[float] = None
        self.prev_upper: Optional[float] = None
        self.prev_lower: Optional[float] = None
        self.vwap: Optional[float] = None
        self.upper: Optional[float] = None
        self.lower: Optional[float] = None
        self.stdev: Optional[float] = None
        self.atr_1m: Optional[float] = None
        self.vwap_slope_pct: Optional[float] = None
        self.fast_ema = EMA(cfg.vwap_band_reversal_fast_ema)
        self.slow_ema = EMA(cfg.vwap_band_reversal_slow_ema)
        self._vwap_history: Deque[float] = deque(maxlen=32)
        self._close_history: Deque[float] = deque(maxlen=32)
        self._low_history: Deque[float] = deque(maxlen=32)
        self._high_history: Deque[float] = deque(maxlen=32)
        self._true_ranges: Deque[float] = deque(
            maxlen=max(int(cfg.vwap_band_reversal_atr_period_1m), 1)
        )
        self._last_close_for_tr: Optional[float] = None
        self.long_cooldown_until: Optional[datetime] = None
        self.short_cooldown_until: Optional[datetime] = None

    def on_bar_1m(
        self,
        bar: Bar,
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
        *,
        emit: bool = True,
    ) -> List[FireSignal]:
        if not self.cfg.vwap_band_reversal_enabled:
            self._remember_after_update(bar)
            return []

        prev_close = self.prev_close
        prev_upper = self.prev_upper
        prev_lower = self.prev_lower
        vwap, upper, lower, stdev = self._update_bands(bar)
        self.vwap = vwap
        self.upper = upper
        self.lower = lower
        self.stdev = stdev

        signals: List[FireSignal] = []
        if (
            prev_close is not None
            and prev_upper is not None
            and prev_lower is not None
            and vwap is not None
            and upper is not None
            and lower is not None
            and stdev is not None
            and emit
            and self.session_bars >= max(int(self.cfg.vwap_band_reversal_min_session_bars), 1)
        ):
            long_sig = self._maybe_long(
                bar=bar,
                vwap=vwap,
                lower=lower,
                band_width=upper - lower,
                prev_close=prev_close,
                prev_lower=prev_lower,
                bias_ema_5m=bias_ema_5m,
                structure=structure,
            )
            short_sig = self._maybe_short(
                bar=bar,
                vwap=vwap,
                upper=upper,
                band_width=upper - lower,
                prev_close=prev_close,
                prev_upper=prev_upper,
                bias_ema_5m=bias_ema_5m,
                structure=structure,
            )
            if long_sig is not None:
                signals.append(long_sig)
            if short_sig is not None:
                signals.append(short_sig)

        self.prev_close = bar.close
        self.prev_upper = upper
        self.prev_lower = lower
        return signals

    def seed_bar_1m(self, bar: Bar) -> None:
        self.on_bar_1m(bar, None, None, emit=False)

    def _update_bands(
        self,
        bar: Bar,
    ) -> tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
        if self.session_date != bar.ts.date():
            self.reset(keep_cooldowns=True)
            self.session_date = bar.ts.date()

        source = (bar.high + bar.low + bar.close) / 3.0
        weight = float(bar.volume or 0.0)
        if weight <= 0:
            weight = 1.0
        self.vol_sum += weight
        self.pv_sum += source * weight
        self.p2v_sum += source * source * weight
        self.session_bars += 1

        tr = bar.high - bar.low
        if self._last_close_for_tr is not None:
            tr = max(
                tr,
                abs(bar.high - self._last_close_for_tr),
                abs(bar.low - self._last_close_for_tr),
            )
        self._last_close_for_tr = bar.close
        if tr > 0:
            self._true_ranges.append(tr)
        self.atr_1m = self._avg(self._true_ranges)
        self.fast_ema.update(bar.close)
        self.slow_ema.update(bar.close)

        if self.vol_sum <= 0:
            return None, None, None, None
        vwap = self.pv_sum / self.vol_sum
        variance = max((self.p2v_sum / self.vol_sum) - vwap * vwap, 0.0)
        stdev = variance ** 0.5
        band = max(float(self.cfg.vwap_band_reversal_band_mult), 0.0) * stdev
        self._vwap_history.append(vwap)
        self._close_history.append(bar.close)
        self._low_history.append(bar.low)
        self._high_history.append(bar.high)
        if len(self._vwap_history) >= 6:
            prev_vwap = list(self._vwap_history)[-6]
            self.vwap_slope_pct = (
                (vwap - prev_vwap) / prev_vwap
                if prev_vwap > 0 else None
            )
        else:
            self.vwap_slope_pct = None
        return vwap, vwap + band, vwap - band, stdev

    def _avg(self, values: Deque[float]) -> Optional[float]:
        if not values:
            return None
        return sum(values) / len(values)

    def _maybe_long(
        self,
        *,
        bar: Bar,
        vwap: float,
        lower: float,
        band_width: float,
        prev_close: float,
        prev_lower: float,
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
    ) -> Optional[FireSignal]:
        if self.long_cooldown_until is not None and bar.ts < self.long_cooldown_until:
            return None
        if not self._band_width_allows(band_width):
            return None
        if not self._body_allows(bar, Direction.LONG):
            return None

        prior_buffer = self._prior_stretch_buffer(prev_lower)
        break_buffer = self._reclaim_buffer(lower)
        pierced = prev_close < prev_lower - prior_buffer
        crossed_up = pierced and bar.close >= lower + break_buffer
        if not crossed_up:
            return None
        if not self._reward_to_vwap_allows(Direction.LONG, bar.close, bar.low, vwap):
            return None
        if not self._filters_allow(Direction.LONG, bar, vwap, bias_ema_5m, structure):
            return None

        swing_low = self._swing_extreme(Direction.LONG, bar)
        sig = FireSignal(
            ts=bar.ts,
            direction=Direction.LONG,
            trigger_price=bar.close,
            # Anchor stop to the multi-bar swing low. The trader takes
            # ``min(pullback_extreme, impulse_low) - buf`` so this lets
            # the stop sit at a structurally meaningful level instead
            # of just the firing bar's wick.
            impulse_low=swing_low,
            impulse_high=max(bar.high, vwap),
            pullback_extreme=bar.low,
            vwap=vwap,
            bias_ema_5m=bias_ema_5m,
            reason=(
                f"1m VWAP band LONG: crossed up through lower band "
                f"{lower:.2f} after {prior_buffer:.2f} stretch "
                f"(VWAP {vwap:.2f}, slope {self._fmt_slope()}) @ {bar.close:.2f}"
            ),
            strategy="vwap_band_reversal",
            atr_1m=self.atr_1m,
            stop_buffer_points=float(self.cfg.vwap_band_reversal_stop_buffer_cents),
            stop_buffer_atr_mult=float(self.cfg.vwap_band_reversal_stop_buffer_atr_mult),
        )
        self.long_cooldown_until = bar.ts + timedelta(seconds=self.cfg.fire_cooldown_s)
        return sig

    def _maybe_short(
        self,
        *,
        bar: Bar,
        vwap: float,
        upper: float,
        band_width: float,
        prev_close: float,
        prev_upper: float,
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
    ) -> Optional[FireSignal]:
        if self.short_cooldown_until is not None and bar.ts < self.short_cooldown_until:
            return None
        if not self._band_width_allows(band_width):
            return None
        if not self._body_allows(bar, Direction.SHORT):
            return None

        prior_buffer = self._prior_stretch_buffer(prev_upper)
        break_buffer = self._reclaim_buffer(upper)
        pierced = prev_close > prev_upper + prior_buffer
        crossed_down = pierced and bar.close <= upper - break_buffer
        if not crossed_down:
            return None
        if not self._reward_to_vwap_allows(Direction.SHORT, bar.close, bar.high, vwap):
            return None
        if not self._filters_allow(Direction.SHORT, bar, vwap, bias_ema_5m, structure):
            return None

        swing_high = self._swing_extreme(Direction.SHORT, bar)
        sig = FireSignal(
            ts=bar.ts,
            direction=Direction.SHORT,
            trigger_price=bar.close,
            impulse_low=min(bar.low, vwap),
            # Anchor stop to the multi-bar swing high. Trader takes
            # ``max(pullback_extreme, impulse_high) + buf``.
            impulse_high=swing_high,
            pullback_extreme=bar.high,
            vwap=vwap,
            bias_ema_5m=bias_ema_5m,
            reason=(
                f"1m VWAP band SHORT: crossed down through upper band "
                f"{upper:.2f} after {prior_buffer:.2f} stretch "
                f"(VWAP {vwap:.2f}, slope {self._fmt_slope()}) @ {bar.close:.2f}"
            ),
            strategy="vwap_band_reversal",
            atr_1m=self.atr_1m,
            stop_buffer_points=float(self.cfg.vwap_band_reversal_stop_buffer_cents),
            stop_buffer_atr_mult=float(self.cfg.vwap_band_reversal_stop_buffer_atr_mult),
        )
        self.short_cooldown_until = bar.ts + timedelta(seconds=self.cfg.fire_cooldown_s)
        return sig

    def _swing_extreme(self, direction: Direction, bar: Bar) -> float:
        """Structural swing low (LONG) / swing high (SHORT) across the
        last ``stop_lookback_bars`` 1m bars *including* the firing bar.

        ``_low_history`` / ``_high_history`` are populated by
        ``_update_bands`` BEFORE this method runs, so the firing bar's
        own extreme is already present at the tail. Falls back to the
        firing bar when history is shallow or the knob is <= 1.
        """
        n = max(int(self.cfg.vwap_band_reversal_stop_lookback_bars), 1)
        if n <= 1:
            return bar.low if direction == Direction.LONG else bar.high
        if direction == Direction.LONG:
            window = list(self._low_history)[-n:]
            return min(window) if window else bar.low
        window = list(self._high_history)[-n:]
        return max(window) if window else bar.high

    def _body_allows(self, bar: Bar, direction: Direction) -> bool:
        candle_range = bar.high - bar.low
        if candle_range <= 0:
            return False
        body_ratio = abs(bar.close - bar.open) / candle_range
        if body_ratio < self.cfg.vwap_band_reversal_min_body_ratio:
            return False
        if not self.cfg.vwap_band_reversal_require_body_direction:
            direction_ok = True
        elif direction == Direction.LONG:
            direction_ok = bar.close > bar.open
        else:
            direction_ok = bar.close < bar.open
        if not direction_ok:
            return False
        if not self.cfg.vwap_band_reversal_require_strong_close:
            return True
        min_location = min(max(float(self.cfg.vwap_band_reversal_min_close_location), 0.0), 1.0)
        if direction == Direction.LONG:
            close_location = (bar.close - bar.low) / candle_range
        else:
            close_location = (bar.high - bar.close) / candle_range
        return close_location >= min_location

    def _band_width_allows(self, band_width: float) -> bool:
        min_width = max(
            float(self.cfg.vwap_band_reversal_min_band_width_points),
            0.0,
        )
        return min_width <= 0 or band_width >= min_width

    def _reward_to_vwap_allows(
        self,
        direction: Direction,
        entry: float,
        signal_extreme: float,
        vwap: float,
    ) -> bool:
        min_r = max(
            float(self.cfg.vwap_band_reversal_min_reward_to_vwap_r),
            0.0,
        )
        if min_r <= 0:
            return True
        stop_buffer = self._entry_stop_buffer()
        if direction == Direction.LONG:
            risk = entry - (signal_extreme - stop_buffer)
            reward_to_vwap = vwap - entry
        else:
            risk = (signal_extreme + stop_buffer) - entry
            reward_to_vwap = entry - vwap
        if risk <= 0:
            return False
        return reward_to_vwap >= risk * min_r

    def _entry_stop_buffer(self) -> float:
        base = max(float(self.cfg.vwap_band_reversal_stop_buffer_cents), 0.0)
        atr_mult = max(float(self.cfg.vwap_band_reversal_stop_buffer_atr_mult), 0.0)
        if self.atr_1m is None or self.atr_1m <= 0 or atr_mult <= 0:
            return base
        return max(base, self.atr_1m * atr_mult)

    def _filters_allow(
        self,
        direction: Direction,
        bar: Bar,
        vwap: float,
        bias_ema_5m: Optional[float],
        structure: Optional[FiveMinuteStructure],
    ) -> bool:
        if self.cfg.vwap_band_reversal_require_structure and (
            structure is None or not structure.allows(direction)
        ):
            return False
        if not self._regime_allows(direction, bar, vwap):
            return False
        # This is a band mean-reversion strategy, so do not require price
        # to already be on the directional side of VWAP/5m EMA.
        return True

    def _prior_stretch_buffer(self, reference_price: float) -> float:
        pct_buffer = abs(reference_price) * max(
            float(self.cfg.vwap_band_reversal_min_prior_distance_pct),
            0.0,
        )
        cent_buffer = max(
            float(self.cfg.vwap_band_reversal_min_prior_distance_cents),
            0.0,
        )
        atr_buffer = (
            max(float(self.cfg.vwap_band_reversal_min_prior_atr_mult), 0.0)
            * self.atr_1m
            if self.atr_1m is not None else 0.0
        )
        return max(pct_buffer, cent_buffer, atr_buffer)

    def _reclaim_buffer(self, reference_price: float) -> float:
        pct_buffer = abs(reference_price) * max(
            float(self.cfg.vwap_band_reversal_buffer_pct),
            0.0,
        )
        cent_buffer = max(float(self.cfg.vwap_band_reversal_buffer_cents), 0.0)
        return max(pct_buffer, cent_buffer)

    def _slope_limit(self) -> float:
        raw = abs(float(self.cfg.vwap_band_reversal_max_vwap_slope_pct))
        # Accept either decimal form (0.0003) or human percent form (0.03).
        return raw / 100.0 if raw >= 0.01 else raw

    def _regime_allows(self, direction: Direction, bar: Bar, vwap: float) -> bool:
        if not self.cfg.vwap_band_reversal_require_regime_filter:
            return True
        if self._strong_trend_against(direction, bar, vwap):
            return False
        return True

    def _strong_trend_against(self, direction: Direction, bar: Bar, vwap: float) -> bool:
        slope = self.vwap_slope_pct
        slope_limit = self._slope_limit()
        if self.cfg.vwap_band_reversal_require_vwap_slope_filter:
            if slope is None:
                return False
            if direction == Direction.LONG and slope >= -slope_limit:
                return False
            if direction == Direction.SHORT and slope <= slope_limit:
                return False

        if self.cfg.vwap_band_reversal_require_ema_filter:
            fast = self.fast_ema.value
            slow = self.slow_ema.value
            if fast is None or slow is None or slow <= 0:
                return False
            separation = abs(fast - slow) / max(abs(slow), 1e-9)
            min_separation = max(
                float(self.cfg.vwap_band_reversal_ema_separation_min_pct),
                0.0,
            )
            if separation < min_separation:
                return False
            if direction == Direction.LONG and fast >= slow:
                return False
            if direction == Direction.SHORT and fast <= slow:
                return False

        lookback = max(int(self.cfg.vwap_band_reversal_trend_lookback_bars), 1)
        if len(self._close_history) < lookback or len(self._vwap_history) < lookback:
            return False
        closes = list(self._close_history)[-lookback:]
        vwaps = list(self._vwap_history)[-lookback:]
        if direction == Direction.LONG:
            if bar.close >= vwap:
                return False
            if not all(c < vw for c, vw in zip(closes, vwaps)):
                return False
            lows = list(self._low_history)[-lookback:]
            if len(lows) < lookback:
                return False
            return all(a > b for a, b in zip(lows, lows[1:]))

        if bar.close <= vwap:
            return False
        if not all(c > vw for c, vw in zip(closes, vwaps)):
            return False
        highs = list(self._high_history)[-lookback:]
        if len(highs) < lookback:
            return False
        return all(a < b for a, b in zip(highs, highs[1:]))

    def _fmt_slope(self) -> str:
        if self.vwap_slope_pct is None:
            return "n/a"
        return f"{self.vwap_slope_pct * 100:.3f}%"

    def _remember_after_update(self, bar: Bar) -> None:
        vwap, upper, lower, stdev = self._update_bands(bar)
        self.vwap = vwap
        self.upper = upper
        self.lower = lower
        self.stdev = stdev
        self.prev_close = bar.close
        self.prev_upper = upper
        self.prev_lower = lower

    def reset(self, *, keep_cooldowns: bool = False) -> None:
        self.session_date = None
        self.vol_sum = 0.0
        self.pv_sum = 0.0
        self.p2v_sum = 0.0
        self.session_bars = 0
        self.prev_close = None
        self.prev_upper = None
        self.prev_lower = None
        self.vwap = None
        self.upper = None
        self.lower = None
        self.stdev = None
        self.atr_1m = None
        self.vwap_slope_pct = None
        self.fast_ema = EMA(self.cfg.vwap_band_reversal_fast_ema)
        self.slow_ema = EMA(self.cfg.vwap_band_reversal_slow_ema)
        self._vwap_history.clear()
        self._close_history.clear()
        self._low_history.clear()
        self._high_history.clear()
        self._true_ranges.clear()
        self._last_close_for_tr = None
        if not keep_cooldowns:
            self.long_cooldown_until = None
            self.short_cooldown_until = None

    def state_summary(self) -> dict:
        return {
            "enabled": self.cfg.vwap_band_reversal_enabled,
            "band_mult": self.cfg.vwap_band_reversal_band_mult,
            "session_bars": self.session_bars,
            "ready": (
                self.session_bars
                >= max(int(self.cfg.vwap_band_reversal_min_session_bars), 1)
            ),
            "vwap": self.vwap,
            "upper": self.upper,
            "lower": self.lower,
            "stdev": self.stdev,
            "band_width": (
                self.upper - self.lower
                if self.upper is not None and self.lower is not None
                else None
            ),
            "min_band_width": self.cfg.vwap_band_reversal_min_band_width_points,
            "min_reward_to_vwap_r": self.cfg.vwap_band_reversal_min_reward_to_vwap_r,
            "atr_1m": self.atr_1m,
            "vwap_slope_pct": self.vwap_slope_pct,
            "fast_ema": self.fast_ema.value,
            "slow_ema": self.slow_ema.value,
            "ema_separation_pct": (
                abs(self.fast_ema.value - self.slow_ema.value)
                / max(abs(self.slow_ema.value), 1e-9)
                if self.fast_ema.value is not None
                and self.slow_ema.value is not None
                else None
            ),
            "min_prior_distance": (
                self._prior_stretch_buffer(self.vwap)
                if self.vwap is not None else None
            ),
            "reclaim_buffer": (
                self._reclaim_buffer(self.vwap)
                if self.vwap is not None else None
            ),
            "prev_close": self.prev_close,
            "long_cooldown_until": (
                self.long_cooldown_until.isoformat()
                if self.long_cooldown_until else None
            ),
            "short_cooldown_until": (
                self.short_cooldown_until.isoformat()
                if self.short_cooldown_until else None
            ),
        }


@dataclass
class MacroTrendResult:
    trend: str
    score: float
    debug: dict[str, Any] = field(default_factory=dict)


class _SessionHlc3Vwap:
    """Session VWAP using TradingView-style HLC3 source and bar volume."""

    def __init__(self) -> None:
        self.session_date = None
        self.vol_sum = 0.0
        self.pv_sum = 0.0
        self.session_bars = 0
        self.value: Optional[float] = None
        self.history: Deque[float] = deque(maxlen=256)

    def update(self, bar: Bar) -> Optional[float]:
        if self.session_date != bar.ts.date():
            self.reset()
            self.session_date = bar.ts.date()
        source = (bar.high + bar.low + bar.close) / 3.0
        weight = float(bar.volume or 0.0)
        if weight <= 0:
            weight = 1.0
        self.vol_sum += weight
        self.pv_sum += source * weight
        self.session_bars += 1
        self.value = self.pv_sum / self.vol_sum if self.vol_sum > 0 else None
        if self.value is not None:
            self.history.append(self.value)
        return self.value

    def reset(self) -> None:
        self.session_date = None
        self.vol_sum = 0.0
        self.pv_sum = 0.0
        self.session_bars = 0
        self.value = None
        self.history.clear()


class _MacroRegimeFSM:
    """Stateful regime classifier with hysteresis + confirmation bars.

    Designed to take raw scores from a per-5m-bar feature aggregator
    and turn them into a regime that does NOT flip on a single odd
    candle. See ``update()`` for the transition rules.

    States: ``NEUTRAL`` / ``BULL_TREND`` / ``BEAR_TREND``.

    Key knobs (all consumed from :class:`SignalConfig`):

    * ``enter_score``        — magnitude required to start considering a trend
    * ``exit_score``         — score level the regime must drop below to start exit
    * ``confirm_bars``       — consecutive 5m bars at >= enter_score to enter
    * ``exit_confirm_bars``  — consecutive 5m bars at < exit_score to exit
    * ``smoothing_bars``     — window for the smoothed score (median/mean)

    The opposite-trend transition (BULL → BEAR or vice versa) requires
    the *new* trend to satisfy its full enter criteria before the swap;
    until then the regime drops to NEUTRAL.
    """

    BULL = "BULL_TREND"
    BEAR = "BEAR_TREND"
    NEUTRAL = "NEUTRAL"

    def __init__(self, cfg: SignalConfig) -> None:
        self.cfg = cfg
        self.state = self.NEUTRAL
        self._score_history: Deque[float] = deque(
            maxlen=max(int(cfg.macro_trend_score_smoothing_bars), 1)
        )
        # Counters for confirmation gating.
        self._bull_enter_count = 0
        self._bear_enter_count = 0
        self._exit_count = 0
        self.last_change_ts: Optional[datetime] = None
        self.last_change_bars_ago = 0
        self.smoothed_score: Optional[float] = None
        self.candidate: str = self.NEUTRAL

    def reset(self) -> None:
        self.state = self.NEUTRAL
        self._score_history.clear()
        self._bull_enter_count = 0
        self._bear_enter_count = 0
        self._exit_count = 0
        self.last_change_ts = None
        self.last_change_bars_ago = 0
        self.smoothed_score = None
        self.candidate = self.NEUTRAL

    # ------------------------------------------------------------------ #
    # public update — call once per completed 5m bar
    # ------------------------------------------------------------------ #
    def update(self, raw_score: float, bar_ts: Optional[datetime]) -> dict:
        """Process one completed 5m bar's raw score; return a dict of
        diagnostics including the new confirmed state.

        Returns keys:
            state               — confirmed regime after this bar
            candidate           — what the smoothed score would call
            smoothed_score      — score used for transitions
            bull_confirm_count  — progress toward enter BULL
            bear_confirm_count  — progress toward enter BEAR
            exit_confirm_count  — progress toward leaving the current trend
            transitioned        — True iff state changed this update
        """
        smoothing = max(int(self.cfg.macro_trend_score_smoothing_bars), 1)
        self._score_history.append(float(raw_score))
        # Window is the last N raw scores (including this one).
        window = list(self._score_history)[-smoothing:]
        method = (
            (self.cfg.macro_trend_score_smoothing_method or "median")
            .strip().lower()
        )
        if method == "mean":
            smoothed = sum(window) / len(window)
        else:  # median (default)
            srt = sorted(window)
            mid = len(srt) // 2
            smoothed = (
                srt[mid] if len(srt) % 2 == 1
                else (srt[mid - 1] + srt[mid]) / 2.0
            )
        self.smoothed_score = float(smoothed)

        enter = max(int(self.cfg.macro_trend_enter_score), 1)
        exit_lvl = max(int(self.cfg.macro_trend_exit_score), 1)
        confirm_bars = max(int(self.cfg.macro_trend_confirm_bars), 1)
        exit_confirm_bars = max(int(self.cfg.macro_trend_exit_confirm_bars), 1)

        # Candidate label from the SMOOTHED score (not raw) — this is
        # the cosmetic "what the data says now" label. Confirmation
        # gating decides whether we actually adopt it.
        if smoothed >= enter:
            self.candidate = self.BULL
        elif smoothed <= -enter:
            self.candidate = self.BEAR
        else:
            self.candidate = self.NEUTRAL

        prev_state = self.state
        if self.state == self.NEUTRAL:
            # Tally consecutive bullish/bearish "would-enter" bars.
            if smoothed >= enter:
                self._bull_enter_count += 1
                self._bear_enter_count = 0
                if self._bull_enter_count >= confirm_bars:
                    self.state = self.BULL
                    self._bull_enter_count = 0
                    self._exit_count = 0
            elif smoothed <= -enter:
                self._bear_enter_count += 1
                self._bull_enter_count = 0
                if self._bear_enter_count >= confirm_bars:
                    self.state = self.BEAR
                    self._bear_enter_count = 0
                    self._exit_count = 0
            else:
                # Score back inside the dead band — reset counters.
                self._bull_enter_count = 0
                self._bear_enter_count = 0

        elif self.state == self.BULL:
            # Stay BULL while score is on the bullish side of EXIT level.
            if smoothed >= exit_lvl:
                self._exit_count = 0
            else:
                # Use the EXIT counter to debounce the transition out.
                self._exit_count += 1
                if self._exit_count >= exit_confirm_bars:
                    # Decide: drop to NEUTRAL, or directly flip to BEAR
                    # if the OPPOSITE side already satisfies its enter
                    # threshold (a strongly bearish reading).
                    if smoothed <= -enter:
                        # Opposite side strong — count toward direct flip.
                        self._bear_enter_count += 1
                        if self._bear_enter_count >= confirm_bars:
                            self.state = self.BEAR
                            self._bear_enter_count = 0
                            self._exit_count = 0
                        else:
                            # Not yet enough confirms for direct flip;
                            # pause as NEUTRAL until either side wins.
                            self.state = self.NEUTRAL
                            self._exit_count = 0
                    else:
                        self.state = self.NEUTRAL
                        self._exit_count = 0
                        self._bear_enter_count = 0
                        self._bull_enter_count = 0

        elif self.state == self.BEAR:
            if smoothed <= -exit_lvl:
                self._exit_count = 0
            else:
                self._exit_count += 1
                if self._exit_count >= exit_confirm_bars:
                    if smoothed >= enter:
                        self._bull_enter_count += 1
                        if self._bull_enter_count >= confirm_bars:
                            self.state = self.BULL
                            self._bull_enter_count = 0
                            self._exit_count = 0
                        else:
                            self.state = self.NEUTRAL
                            self._exit_count = 0
                    else:
                        self.state = self.NEUTRAL
                        self._exit_count = 0
                        self._bear_enter_count = 0
                        self._bull_enter_count = 0

        transitioned = self.state != prev_state
        if transitioned:
            self.last_change_ts = bar_ts
            self.last_change_bars_ago = 0
        else:
            self.last_change_bars_ago += 1

        return {
            "state": self.state,
            "candidate": self.candidate,
            "smoothed_score": self.smoothed_score,
            "bull_confirm_count": self._bull_enter_count,
            "bear_confirm_count": self._bear_enter_count,
            "exit_confirm_count": self._exit_count,
            "confirm_bars_required": confirm_bars,
            "exit_confirm_bars_required": exit_confirm_bars,
            "enter_score": enter,
            "exit_score": exit_lvl,
            "transitioned": transitioned,
            "regime_age_bars": self.last_change_bars_ago,
            "last_regime_change_ts": (
                self.last_change_ts.isoformat()
                if self.last_change_ts else None
            ),
        }


class MacroTrendDetector:
    """Classify the intraday macro trend from closed 5m and 15m bars.

    Outputs the **confirmed** regime via ``MacroTrendResult.trend``, so
    callers see a stable label that only changes after multiple
    completed 5m bars agree. The raw + smoothed scores plus the FSM
    counters live in ``MacroTrendResult.debug`` for observability.
    """

    BULL = _MacroRegimeFSM.BULL
    BEAR = _MacroRegimeFSM.BEAR
    NEUTRAL = _MacroRegimeFSM.NEUTRAL

    def __init__(self, cfg: SignalConfig) -> None:
        self.cfg = cfg
        self.session_date = None
        self.bars_5m: Deque[Bar] = deque(maxlen=128)
        self.bars_15m: Deque[Bar] = deque(maxlen=64)
        self._pending_15m: List[Bar] = []
        self.vwap_5m = _SessionHlc3Vwap()
        self.vwap_15m = _SessionHlc3Vwap()
        self.ema9_5m = EMA(cfg.macro_trend_5m_fast_ema)
        self.ema21_5m = EMA(cfg.macro_trend_5m_mid_ema)
        self.ema50_5m = EMA(cfg.macro_trend_5m_slow_ema)
        self.ema9_15m = EMA(cfg.macro_trend_15m_fast_ema)
        self.ema21_15m = EMA(cfg.macro_trend_15m_slow_ema)
        self._vwap_values_5m: Deque[Optional[float]] = deque(maxlen=128)
        self._vwap_values_15m: Deque[Optional[float]] = deque(maxlen=64)
        # Wilder ATR(period) on the 5m bar series. Used to normalize
        # slope / EMA separation / structure break thresholds so the
        # detector adapts to each day's volatility.
        self._atr_5m_period = max(int(cfg.macro_trend_atr_period_5m), 1)
        self._tr_5m: Deque[float] = deque(maxlen=self._atr_5m_period)
        self._last_close_5m_for_tr: Optional[float] = None
        self.atr_5m: Optional[float] = None
        # Stateful regime FSM — only updated on completed 5m bars.
        self._fsm = _MacroRegimeFSM(cfg)
        self.last_result = MacroTrendResult(self.NEUTRAL, 0.0, {})

    def on_bar_5m(self, bar: Bar) -> None:
        self._reset_if_new_session(bar)
        # Update Wilder TR + ATR(period) on the new 5m bar.
        tr = bar.high - bar.low
        if self._last_close_5m_for_tr is not None:
            tr = max(
                tr,
                abs(bar.high - self._last_close_5m_for_tr),
                abs(bar.low - self._last_close_5m_for_tr),
            )
        self._last_close_5m_for_tr = bar.close
        if tr > 0:
            self._tr_5m.append(tr)
        if self._tr_5m:
            self.atr_5m = sum(self._tr_5m) / len(self._tr_5m)
        vwap = self.vwap_5m.update(bar)
        self.ema9_5m.update(bar.close)
        self.ema21_5m.update(bar.close)
        self.ema50_5m.update(bar.close)
        self.bars_5m.append(bar)
        self._vwap_values_5m.append(vwap)
        if not self.cfg.macro_trend_use_native_15m:
            self._pending_15m.append(bar)
            if len(self._pending_15m) >= 3:
                self.on_bar_15m(self._combine_15m(self._pending_15m[:3]))
                self._pending_15m = self._pending_15m[3:]
        # detect() reads the FSM (driven by this 5m close), so the
        # confirmed state is frozen between 5m closes — exactly the
        # "macro updates only on completed 5m bars" rule.
        self.last_result = self.detect(_advance_fsm=True, _bar_ts=bar.ts)

    def on_bar_15m(self, bar: Bar) -> None:
        self._reset_if_new_session(bar)
        vwap = self.vwap_15m.update(bar)
        self.ema9_15m.update(bar.close)
        self.ema21_15m.update(bar.close)
        self.bars_15m.append(bar)
        self._vwap_values_15m.append(vwap)
        # 15m completion does NOT advance the FSM (only 5m closes do)
        # so the regime stays frozen between 5m updates.
        self.last_result = self.detect(_advance_fsm=False)

    def detect(
        self,
        *,
        _advance_fsm: bool = False,
        _bar_ts: Optional[datetime] = None,
    ) -> MacroTrendResult:
        """Compute the macro trend.

        ``_advance_fsm`` is True only when called from
        :meth:`on_bar_5m` so the FSM advances exactly once per
        completed 5m bar. All other callers (UI snapshots, 15m
        updates, ad-hoc queries) read the FROZEN state.
        """
        debug = self._base_debug()
        if not self.cfg.macro_trend_enabled:
            debug["rejection_reason"] = "macro_trend_disabled"
            debug["confirmed_state"] = self._fsm.state
            return MacroTrendResult(self.NEUTRAL, 0.0, debug)

        if len(self.bars_5m) < max(int(self.cfg.macro_trend_min_5m_session_bars), 1):
            debug["rejection_reason"] = "insufficient_5m_session_bars"
            debug["confirmed_state"] = self._fsm.state
            return MacroTrendResult(self.NEUTRAL, 0.0, debug)

        # Compute the raw score regardless of 15m availability so the
        # debug pane shows it. ``_score`` reads/writes ``debug``.
        raw_score = self._score(debug)
        debug["raw_score"] = raw_score

        # 15m availability gate. Under the new FSM the 15m component
        # influences the score; we only suppress the regime if the
        # detector is configured to demand 15m bars and we don't have
        # enough yet.
        need_15m = (
            self.cfg.macro_trend_use_15m_confirmation
            and len(self.bars_15m)
            < max(int(self.cfg.macro_trend_min_15m_session_bars), 1)
        )
        if need_15m:
            debug["rejection_reason"] = "insufficient_15m_session_bars"
            debug["confirmed_state"] = self._fsm.state
            debug["smoothed_score"] = self._fsm.smoothed_score
            return MacroTrendResult(self._fsm.state, raw_score, debug)

        if _advance_fsm:
            fsm_diag = self._fsm.update(raw_score, _bar_ts)
        else:
            # Read-only snapshot of the existing FSM state.
            fsm_diag = {
                "state": self._fsm.state,
                "candidate": self._fsm.candidate,
                "smoothed_score": self._fsm.smoothed_score,
                "bull_confirm_count": self._fsm._bull_enter_count,
                "bear_confirm_count": self._fsm._bear_enter_count,
                "exit_confirm_count": self._fsm._exit_count,
                "confirm_bars_required": max(
                    int(self.cfg.macro_trend_confirm_bars), 1
                ),
                "exit_confirm_bars_required": max(
                    int(self.cfg.macro_trend_exit_confirm_bars), 1
                ),
                "enter_score": max(int(self.cfg.macro_trend_enter_score), 1),
                "exit_score": max(int(self.cfg.macro_trend_exit_score), 1),
                "transitioned": False,
                "regime_age_bars": self._fsm.last_change_bars_ago,
                "last_regime_change_ts": (
                    self._fsm.last_change_ts.isoformat()
                    if self._fsm.last_change_ts else None
                ),
            }
        debug.update({
            "confirmed_state": fsm_diag["state"],
            "candidate_state": fsm_diag["candidate"],
            "smoothed_score": fsm_diag["smoothed_score"],
            "bull_confirm_count": fsm_diag["bull_confirm_count"],
            "bear_confirm_count": fsm_diag["bear_confirm_count"],
            "exit_confirm_count": fsm_diag["exit_confirm_count"],
            "enter_score": fsm_diag["enter_score"],
            "exit_score": fsm_diag["exit_score"],
            "confirm_bars_required": fsm_diag["confirm_bars_required"],
            "exit_confirm_bars_required": fsm_diag["exit_confirm_bars_required"],
            "regime_age_bars": fsm_diag["regime_age_bars"],
            "last_regime_change_ts": fsm_diag["last_regime_change_ts"],
            "transitioned": fsm_diag["transitioned"],
        })

        # Backward-compat: keep the legacy single-threshold field too.
        debug["score_threshold"] = max(int(self.cfg.macro_trend_score_threshold), 1)
        debug["trend"] = fsm_diag["state"]

        # Use the smoothed score for the result so callers that read
        # ``score`` see the de-noised value driving the regime.
        smoothed = fsm_diag["smoothed_score"]
        score_out = (
            float(smoothed) if smoothed is not None else float(raw_score)
        )
        return MacroTrendResult(fsm_diag["state"], score_out, debug)

    def reset(self) -> None:
        self.session_date = None
        self.bars_5m.clear()
        self.bars_15m.clear()
        self._pending_15m.clear()
        self.vwap_5m.reset()
        self.vwap_15m.reset()
        self.ema9_5m = EMA(self.cfg.macro_trend_5m_fast_ema)
        self.ema21_5m = EMA(self.cfg.macro_trend_5m_mid_ema)
        self.ema50_5m = EMA(self.cfg.macro_trend_5m_slow_ema)
        self.ema9_15m = EMA(self.cfg.macro_trend_15m_fast_ema)
        self.ema21_15m = EMA(self.cfg.macro_trend_15m_slow_ema)
        self._vwap_values_5m.clear()
        self._vwap_values_15m.clear()
        self._tr_5m.clear()
        self._last_close_5m_for_tr = None
        self.atr_5m = None
        self._fsm.reset()
        self.last_result = MacroTrendResult(self.NEUTRAL, 0.0, {})

    def state_summary(self) -> dict:
        result = self.last_result or self.detect()
        debug = result.debug or {}
        return {
            "enabled": self.cfg.macro_trend_enabled,
            # ``trend`` is the CONFIRMED regime (post-hysteresis) so
            # downstream callers see the stable label. Raw + smoothed
            # scores plus FSM counters live alongside it for the UI.
            "trend": result.trend,
            "score": result.score,                              # smoothed
            "raw_score": debug.get("raw_score"),
            "smoothed_score": debug.get("smoothed_score"),
            "candidate_state": debug.get("candidate_state"),
            "confirmed_state": debug.get("confirmed_state", result.trend),
            "bull_confirm_count": debug.get("bull_confirm_count", 0),
            "bear_confirm_count": debug.get("bear_confirm_count", 0),
            "exit_confirm_count": debug.get("exit_confirm_count", 0),
            "confirm_bars_required": debug.get(
                "confirm_bars_required",
                self.cfg.macro_trend_confirm_bars,
            ),
            "exit_confirm_bars_required": debug.get(
                "exit_confirm_bars_required",
                self.cfg.macro_trend_exit_confirm_bars,
            ),
            "regime_age_bars": debug.get("regime_age_bars", 0),
            "last_regime_change_ts": debug.get("last_regime_change_ts"),
            "atr_5m": self.atr_5m,
            "debug": debug,
            "bars_5m": len(self.bars_5m),
            "bars_15m": len(self.bars_15m),
            "use_15m_confirmation": self.cfg.macro_trend_use_15m_confirmation,
            "macro_trend_15m_mode": getattr(
                self.cfg, "macro_trend_15m_mode", "always_required"
            ),
            "min_5m_session_bars": self.cfg.macro_trend_min_5m_session_bars,
            "min_15m_session_bars": self.cfg.macro_trend_min_15m_session_bars,
            "enter_score": self.cfg.macro_trend_enter_score,
            "exit_score": self.cfg.macro_trend_exit_score,
            "score_threshold": self.cfg.macro_trend_score_threshold,
            "use_atr_normalized_thresholds": (
                self.cfg.macro_trend_use_atr_normalized_thresholds
            ),
            "atr_period_5m": self._atr_5m_period,
            "min_vwap_slope_atr_mult": (
                self.cfg.macro_trend_min_vwap_slope_atr_mult
            ),
            "min_ema9_21_sep_atr_mult": (
                self.cfg.macro_trend_min_ema9_21_sep_atr_mult
            ),
            "min_ema21_50_sep_atr_mult": (
                self.cfg.macro_trend_min_ema21_50_sep_atr_mult
            ),
            "structure_break_buffer_atr_mult": (
                self.cfg.macro_trend_structure_break_buffer_atr_mult
            ),
            "score_smoothing_bars": self.cfg.macro_trend_score_smoothing_bars,
            "score_smoothing_method": self.cfg.macro_trend_score_smoothing_method,
            "min_vwap_slope_points": self.cfg.macro_trend_min_vwap_slope_points,
            "min_ema_separation_points": self.cfg.macro_trend_min_ema_separation_points,
            "required_5m_closes_above_below_vwap": (
                self.cfg.macro_trend_required_5m_closes_above_below_vwap
            ),
            "5m_closes_lookback": self.cfg.macro_trend_5m_closes_lookback,
            "5m_structure_lookback_bars": self.cfg.macro_trend_5m_structure_lookback_bars,
        }

    def _reset_if_new_session(self, bar: Bar) -> None:
        day = bar.ts.date()
        if self.session_date is None:
            self.session_date = day
            return
        if self.session_date == day:
            return
        self.reset()
        self.session_date = day

    def _combine_15m(self, bars: List[Bar]) -> Bar:
        return Bar(
            ts=bars[-1].ts,
            open=bars[0].open,
            high=max(b.high for b in bars),
            low=min(b.low for b in bars),
            close=bars[-1].close,
            volume=sum(float(b.volume or 0.0) for b in bars),
        )

    def _score(self, debug: dict[str, Any]) -> float:
        """Compute the raw 5m score.

        Each feature contributes +1 / -1 / 0. The result is signed
        and unbounded but typically lives in [-7, +7]. The FSM consumes
        this with smoothing + hysteresis; do NOT compare directly to a
        threshold here.
        """
        score = 0.0
        atr = self.atr_5m if self.atr_5m and self.atr_5m > 0 else None
        use_atr = bool(self.cfg.macro_trend_use_atr_normalized_thresholds)
        min_sep_pts = max(float(self.cfg.macro_trend_min_ema_separation_points), 0.0)
        close_5m = debug.get("close_5m")
        vwap_5m = debug.get("vwap_5m")
        ema9 = debug.get("ema9_5m")
        ema21 = debug.get("ema21_5m")
        ema50 = debug.get("ema50_5m")
        slope = debug.get("vwap_slope_5m")

        # 1) Close vs VWAP — directional but unconditional (cheap signal).
        if close_5m is not None and vwap_5m is not None:
            if close_5m > vwap_5m:
                score += 1
            elif close_5m < vwap_5m:
                score -= 1

        # 2) EMA9 vs EMA21 separation. ATR-normalized when enabled and
        #    ATR is available; otherwise legacy fixed-points test.
        if ema9 is not None and ema21 is not None:
            sep = abs(ema9 - ema21)
            sep_ok = False
            if use_atr and atr is not None:
                sep_norm = sep / atr
                debug["ema9_21_sep_atr_mult"] = sep_norm
                threshold = max(
                    float(self.cfg.macro_trend_min_ema9_21_sep_atr_mult), 0.0
                )
                sep_ok = sep_norm >= threshold
            else:
                sep_ok = sep >= min_sep_pts
            if sep_ok:
                if ema9 > ema21:
                    score += 1
                elif ema9 < ema21:
                    score -= 1
        # 3) EMA21 vs EMA50 separation (longer-term tilt).
        if ema21 is not None and ema50 is not None:
            sep = abs(ema21 - ema50)
            sep_ok = False
            if use_atr and atr is not None:
                sep_norm = sep / atr
                debug["ema21_50_sep_atr_mult"] = sep_norm
                threshold = max(
                    float(self.cfg.macro_trend_min_ema21_50_sep_atr_mult), 0.0
                )
                sep_ok = sep_norm >= threshold
            else:
                sep_ok = sep >= min_sep_pts
            if sep_ok:
                if ema21 > ema50:
                    score += 1
                elif ema21 < ema50:
                    score -= 1

        # 4) VWAP slope (over ``vwap_slope_lookback_bars`` 5m bars).
        if slope is not None:
            slope_ok = False
            if use_atr and atr is not None:
                slope_norm = slope / atr
                debug["vwap_slope_atr_mult_5m"] = slope_norm
                threshold = max(
                    float(self.cfg.macro_trend_min_vwap_slope_atr_mult), 0.0
                )
                if slope_norm >= threshold:
                    score += 1
                    slope_ok = True
                elif slope_norm <= -threshold:
                    score -= 1
                    slope_ok = True
            else:
                threshold = max(
                    float(self.cfg.macro_trend_min_vwap_slope_points), 0.0
                )
                if slope > threshold:
                    score += 1
                    slope_ok = True
                elif slope < -threshold:
                    score -= 1
                    slope_ok = True
            debug["vwap_slope_passed"] = slope_ok

        # 5) Closes-above/below-VWAP count over the recent window.
        required = max(
            int(self.cfg.macro_trend_required_5m_closes_above_below_vwap), 1
        )
        if debug.get("closes_above_vwap_5m", 0) >= required:
            score += 1
        if debug.get("closes_below_vwap_5m", 0) >= required:
            score -= 1

        # 6) Structure (close-break preferred over wick-break).
        if debug.get("bullish_structure_5m"):
            score += 1
        if debug.get("bearish_structure_5m"):
            score -= 1

        # 7) 15m mode: legacy 'always_required' (only +1 when bullish-bullish
        #    aligned, only -1 when bearish-bearish aligned) OR new
        #    'confirm_or_contradict' which makes 15m a bidirectional
        #    influence: bullish + / bearish - / neutral 0.
        if self.cfg.macro_trend_use_15m_confirmation:
            mode = (
                getattr(self.cfg, "macro_trend_15m_mode", "always_required")
                or "always_required"
            ).strip().lower()
            bullish_15m = self._is_15m_bullish(debug, min_sep_pts)
            bearish_15m = self._is_15m_bearish(debug, min_sep_pts)
            debug["bullish_15m"] = bullish_15m
            debug["bearish_15m"] = bearish_15m
            if bullish_15m:
                score += 1
            elif bearish_15m:
                score -= 1
            # In confirm_or_contradict mode 15m never blocks; in
            # always_required, the legacy behavior remains "no 15m
            # alignment = no 15m point" which is identical to above.
            debug["macro_trend_15m_mode"] = mode

        debug["score"] = score
        return score

    def _base_debug(self) -> dict[str, Any]:
        last5 = self.bars_5m[-1] if self.bars_5m else None
        last15 = self.bars_15m[-1] if self.bars_15m else None
        slope = self._vwap_slope_5m()
        above, below = self._recent_5m_vwap_counts()
        structure = self._recent_5m_structure()
        ema_sep = None
        if self.ema9_5m.value is not None and self.ema21_5m.value is not None:
            ema_sep = abs(self.ema9_5m.value - self.ema21_5m.value)
        return {
            "close_5m": last5.close if last5 else None,
            "vwap_5m": self.vwap_5m.value,
            "vwap_slope_5m": slope,
            "ema9_5m": self.ema9_5m.value,
            "ema21_5m": self.ema21_5m.value,
            "ema50_5m": self.ema50_5m.value,
            "ema_separation_5m": ema_sep,
            "closes_above_vwap_5m": above,
            "closes_below_vwap_5m": below,
            "close_15m": last15.close if last15 else None,
            "vwap_15m": self.vwap_15m.value,
            "ema9_15m": self.ema9_15m.value,
            "ema21_15m": self.ema21_15m.value,
            "higher_high_5m": structure["higher_high"],
            "higher_low_5m": structure["higher_low"],
            "lower_low_5m": structure["lower_low"],
            "lower_high_5m": structure["lower_high"],
            "higher_high_higher_low_5m": structure["higher_high"] and structure["higher_low"],
            "lower_low_lower_high_5m": structure["lower_low"] and structure["lower_high"],
            "bullish_structure_5m": structure["bullish_structure"],
            "bearish_structure_5m": structure["bearish_structure"],
            "structure_mode_5m": structure["structure_mode"],
            "structure_side_5m": structure["structure_side"],
            "structure_lookback_bars_5m": structure["structure_lookback_bars"],
            "structure_prior_high_5m": structure["structure_prior_high"],
            "structure_prior_low_5m": structure["structure_prior_low"],
            "structure_prior_midpoint_5m": structure["structure_prior_midpoint"],
            "latest_high_5m": structure["latest_high"],
            "latest_low_5m": structure["latest_low"],
            "latest_close_5m": structure["latest_close"],
            "recent_higher_high_detected_5m": structure["recent_higher_high_detected"],
            "recent_lower_low_detected_5m": structure["recent_lower_low_detected"],
            "held_prior_range_low_5m": structure["held_prior_range_low"],
            "held_prior_range_high_5m": structure["held_prior_range_high"],
            "bullish_range_hold_5m": structure["bullish_range_hold"],
            "bearish_range_hold_5m": structure["bearish_range_hold"],
            "bullish_close_break_5m": structure.get("bullish_close_break"),
            "bearish_close_break_5m": structure.get("bearish_close_break"),
            "structure_break_buffer_points_5m": structure.get(
                "structure_break_buffer_points"
            ),
            "atr_5m": self.atr_5m,
            "atr_period_5m": self._atr_5m_period,
        }

    def _vwap_slope_5m(self) -> Optional[float]:
        lookback = max(int(self.cfg.macro_trend_vwap_slope_lookback_bars), 1)
        values = [v for v in self._vwap_values_5m if v is not None]
        if len(values) <= lookback:
            return None
        return values[-1] - values[-(lookback + 1)]

    def _recent_5m_vwap_counts(self) -> tuple[int, int]:
        lookback = max(int(self.cfg.macro_trend_5m_closes_lookback), 1)
        bars = list(self.bars_5m)[-lookback:]
        vwaps = list(self._vwap_values_5m)[-lookback:]
        above = 0
        below = 0
        for bar, vwap in zip(bars, vwaps):
            if vwap is None:
                continue
            if bar.close > vwap:
                above += 1
            elif bar.close < vwap:
                below += 1
        return above, below

    def _recent_5m_structure(self) -> dict[str, Any]:
        lookback = max(int(self.cfg.macro_trend_5m_structure_lookback_bars), 2)
        bars = list(self.bars_5m)[-lookback:]
        empty = {
            "higher_high": False,
            "higher_low": False,
            "lower_low": False,
            "lower_high": False,
            "recent_higher_high_detected": False,
            "recent_lower_low_detected": False,
            "held_prior_range_low": False,
            "held_prior_range_high": False,
            "bullish_range_hold": False,
            "bearish_range_hold": False,
            "bullish_structure": False,
            "bearish_structure": False,
            "structure_mode": "neutral",
            "structure_side": "neutral",
            "structure_lookback_bars": lookback,
            "structure_prior_high": None,
            "structure_prior_low": None,
            "structure_prior_midpoint": None,
            "latest_high": None,
            "latest_low": None,
            "latest_close": None,
        }
        if len(bars) < 2:
            return empty
        prior_bars = bars[:-1]
        cur = bars[-1]
        prior_high = max(b.high for b in prior_bars)
        prior_low = min(b.low for b in prior_bars)
        prior_midpoint = (prior_high + prior_low) / 2.0
        higher_high = cur.high > prior_high
        lower_low = cur.low < prior_low
        held_prior_range_low = cur.low > prior_low
        held_prior_range_high = cur.high < prior_high
        recent_higher_high = self._recent_higher_high_detected(bars)
        recent_lower_low = self._recent_lower_low_detected(bars)
        ema9 = self.ema9_5m.value

        # New-style structure: a real CLOSE break of the prior range
        # past an ATR-scaled buffer is the bullish/bearish trigger.
        # Wicks (prior high/low pierces) become weaker context only.
        atr = self.atr_5m if self.atr_5m and self.atr_5m > 0 else None
        use_close_break = bool(
            getattr(self.cfg, "macro_trend_structure_use_close_break", True)
        )
        break_buf_mult = max(
            float(getattr(self.cfg, "macro_trend_structure_break_buffer_atr_mult", 0.05)),
            0.0,
        )
        break_buf = (atr * break_buf_mult) if atr is not None else 0.0
        bullish_close_break = use_close_break and (
            cur.close > prior_high + break_buf
        )
        bearish_close_break = use_close_break and (
            cur.close < prior_low - break_buf
        )

        bullish_range_hold = (
            held_prior_range_low
            and cur.close > prior_midpoint
            and ema9 is not None
            and cur.close > ema9
        )
        bearish_range_hold = (
            held_prior_range_high
            and cur.close < prior_midpoint
            and ema9 is not None
            and cur.close < ema9
        )
        # Structure is "bullish" only on a real close-break; range-hold
        # is informational. (Pre-upgrade behavior counted range-hold
        # as a full point — that was too noisy.)
        if use_close_break:
            bullish_structure = bullish_close_break
            bearish_structure = bearish_close_break
        else:
            # Legacy behaviour, kept behind the feature flag for parity.
            bullish_structure = recent_higher_high or bullish_range_hold
            bearish_structure = recent_lower_low or bearish_range_hold
        if bullish_structure and bearish_structure:
            structure_side = "mixed"
        elif bullish_structure:
            structure_side = "bullish"
        elif bearish_structure:
            structure_side = "bearish"
        else:
            structure_side = "neutral"
        if higher_high or lower_low or recent_higher_high or recent_lower_low:
            structure_mode = "breakout"
        elif bullish_range_hold or bearish_range_hold:
            structure_mode = "range_hold"
        else:
            structure_mode = "neutral"
        return {
            "higher_high": higher_high,
            "higher_low": held_prior_range_low,
            "lower_low": lower_low,
            "lower_high": held_prior_range_high,
            "recent_higher_high_detected": recent_higher_high,
            "recent_lower_low_detected": recent_lower_low,
            "held_prior_range_low": held_prior_range_low,
            "held_prior_range_high": held_prior_range_high,
            "bullish_range_hold": bullish_range_hold,
            "bearish_range_hold": bearish_range_hold,
            "bullish_close_break": bullish_close_break,
            "bearish_close_break": bearish_close_break,
            "structure_break_buffer_points": break_buf,
            "bullish_structure": bullish_structure,
            "bearish_structure": bearish_structure,
            "structure_mode": structure_mode,
            "structure_side": structure_side,
            "structure_lookback_bars": lookback,
            "structure_prior_high": prior_high,
            "structure_prior_low": prior_low,
            "structure_prior_midpoint": prior_midpoint,
            "latest_high": cur.high,
            "latest_low": cur.low,
            "latest_close": cur.close,
        }

    def _recent_higher_high_detected(self, bars: List[Bar]) -> bool:
        for idx in range(1, len(bars)):
            prior_high = max(b.high for b in bars[:idx])
            if bars[idx].high > prior_high:
                return True
        return False

    def _recent_lower_low_detected(self, bars: List[Bar]) -> bool:
        for idx in range(1, len(bars)):
            prior_low = min(b.low for b in bars[:idx])
            if bars[idx].low < prior_low:
                return True
        return False

    def _is_15m_bullish(self, debug: dict[str, Any], min_sep: float) -> bool:
        close = debug.get("close_15m")
        vwap = debug.get("vwap_15m")
        ema9 = debug.get("ema9_15m")
        ema21 = debug.get("ema21_15m")
        return (
            close is not None
            and vwap is not None
            and ema9 is not None
            and ema21 is not None
            and close > vwap
            and ema9 > ema21
            and abs(ema9 - ema21) >= min_sep
        )

    def _is_15m_bearish(self, debug: dict[str, Any], min_sep: float) -> bool:
        close = debug.get("close_15m")
        vwap = debug.get("vwap_15m")
        ema9 = debug.get("ema9_15m")
        ema21 = debug.get("ema21_15m")
        return (
            close is not None
            and vwap is not None
            and ema9 is not None
            and ema21 is not None
            and close < vwap
            and ema9 < ema21
            and abs(ema9 - ema21) >= min_sep
        )


def detect_macro_trend(
    candles_5m: List[Bar],
    candles_15m: Optional[List[Bar]] = None,
    cfg: Optional[SignalConfig] = None,
) -> MacroTrendResult:
    detector = MacroTrendDetector(cfg or SignalConfig())
    for bar in candles_5m:
        detector.on_bar_5m(bar)
    if candles_15m is not None:
        detector.bars_15m.clear()
        detector.vwap_15m.reset()
        detector.ema9_15m = EMA(detector.cfg.macro_trend_15m_fast_ema)
        detector.ema21_15m = EMA(detector.cfg.macro_trend_15m_slow_ema)
        detector._vwap_values_15m.clear()
        for bar in candles_15m:
            detector.on_bar_15m(bar)
    return detector.detect()


class VwapEmaTrendContinuationStrategy:
    """Macro-filtered 1m VWAP/EMA trend-continuation entries.

    This module is intentionally independent from the VWAP-band mean
    reversion strategy. It uses the closed 5m/15m macro regime to decide
    whether continuation is allowed, then uses closed 1m bars only for the
    pullback and confirmation trigger.
    """

    def __init__(self, cfg: SignalConfig) -> None:
        self.cfg = cfg
        self.session_date = None
        self.session_bars = 0
        self.vwap_tracker = _SessionHlc3Vwap()
        self.fast_ema = EMA(cfg.vwap_trend_continuation_fast_ema)
        self.slow_ema = EMA(cfg.vwap_trend_continuation_slow_ema)
        self.atr_1m: Optional[float] = None
        self._bars: Deque[Bar] = deque(maxlen=128)
        self._vwap_history: Deque[Optional[float]] = deque(maxlen=128)
        self._fast_history: Deque[Optional[float]] = deque(maxlen=128)
        self._slow_history: Deque[Optional[float]] = deque(maxlen=128)
        self._true_ranges: Deque[float] = deque(
            maxlen=max(int(cfg.vwap_trend_continuation_atr_period_1m), 1)
        )
        self._last_close_for_tr: Optional[float] = None
        self.long_cooldown_until: Optional[datetime] = None
        self.short_cooldown_until: Optional[datetime] = None
        self.last_rejection: Optional[dict[str, Any]] = None

    def on_bar_1m(
        self,
        bar: Bar,
        macro: Optional[MacroTrendResult] = None,
        *,
        bias_ema_5m: Optional[float] = None,
        emit: bool = True,
    ) -> List[FireSignal]:
        vwap = self._update_indicators(bar)
        if not emit or not self.cfg.vwap_trend_continuation_enabled:
            return []

        if self.session_bars < max(int(self.cfg.vwap_trend_continuation_min_session_bars), 1):
            self._reject(bar, None, "insufficient_1m_session_bars", macro=macro)
            return []

        signals: List[FireSignal] = []
        if self.cfg.vwap_trend_continuation_require_macro_trend:
            if macro is None:
                self._reject(bar, None, "macro_trend_unavailable")
                return []
            if macro.trend == MacroTrendDetector.BULL:
                long_sig = self._maybe_long(bar, vwap, bias_ema_5m, macro)
                return [long_sig] if long_sig is not None else []
            if macro.trend == MacroTrendDetector.BEAR:
                short_sig = self._maybe_short(bar, vwap, bias_ema_5m, macro)
                return [short_sig] if short_sig is not None else []
            self._reject(bar, None, f"macro_not_trending:{macro.trend}", macro=macro)
            return []

        long_sig = self._maybe_long(bar, vwap, bias_ema_5m, macro)
        short_sig = self._maybe_short(bar, vwap, bias_ema_5m, macro)
        if long_sig is not None:
            signals.append(long_sig)
        if short_sig is not None:
            signals.append(short_sig)
        return signals

    def seed_bar_1m(self, bar: Bar) -> None:
        self._update_indicators(bar)

    def reset(self, *, keep_cooldowns: bool = False) -> None:
        self.session_date = None
        self.session_bars = 0
        self.vwap_tracker.reset()
        self.fast_ema = EMA(self.cfg.vwap_trend_continuation_fast_ema)
        self.slow_ema = EMA(self.cfg.vwap_trend_continuation_slow_ema)
        self.atr_1m = None
        self._bars.clear()
        self._vwap_history.clear()
        self._fast_history.clear()
        self._slow_history.clear()
        self._true_ranges.clear()
        self._last_close_for_tr = None
        self.last_rejection = None
        if not keep_cooldowns:
            self.long_cooldown_until = None
            self.short_cooldown_until = None

    def state_summary(self) -> dict:
        return {
            "enabled": self.cfg.vwap_trend_continuation_enabled,
            "require_macro_trend": self.cfg.vwap_trend_continuation_require_macro_trend,
            "session_bars": self.session_bars,
            "ready": self.session_bars >= max(
                int(self.cfg.vwap_trend_continuation_min_session_bars), 1
            ),
            "vwap": self.vwap_tracker.value,
            "vwap_slope": self._vwap_slope_points(),
            "ema9": self.fast_ema.value,
            "ema21": self.slow_ema.value,
            "ema_separation": self._ema_separation(),
            "atr_1m": self.atr_1m,
            "min_vwap_slope_points": self.cfg.vwap_trend_continuation_min_vwap_slope_points,
            "min_ema_separation_points": self.cfg.vwap_trend_continuation_min_ema_separation_points,
            "required_closes_above_below_vwap": self.cfg.vwap_trend_continuation_required_closes_above_below_vwap,
            "closes_lookback": self.cfg.vwap_trend_continuation_closes_lookback,
            "structure_lookback_bars": self.cfg.vwap_trend_continuation_structure_lookback_bars,
            "max_distance_from_vwap_points": self.cfg.vwap_trend_continuation_max_distance_from_vwap_points,
            "max_distance_from_vwap_atr_mult": self.cfg.vwap_trend_continuation_max_distance_from_vwap_atr_mult,
            "require_deep_pullback_when_extended": self.cfg.vwap_trend_continuation_require_deep_pullback_when_extended,
            "shallow_pullback_max_vwap_distance_atr": self.cfg.vwap_trend_continuation_shallow_pullback_max_vwap_distance_atr,
            "use_headroom_filter": self.cfg.vwap_trend_continuation_use_headroom_filter,
            "min_headroom_r": self.cfg.vwap_trend_continuation_min_headroom_r,
            "last_rejection": self.last_rejection,
            "long_cooldown_until": (
                self.long_cooldown_until.isoformat()
                if self.long_cooldown_until else None
            ),
            "short_cooldown_until": (
                self.short_cooldown_until.isoformat()
                if self.short_cooldown_until else None
            ),
        }

    def _update_indicators(self, bar: Bar) -> Optional[float]:
        if self.session_date != bar.ts.date():
            self.reset(keep_cooldowns=True)
            self.session_date = bar.ts.date()
        vwap = self.vwap_tracker.update(bar)
        fast = self.fast_ema.update(bar.close)
        slow = self.slow_ema.update(bar.close)
        tr = bar.high - bar.low
        if self._last_close_for_tr is not None:
            tr = max(
                tr,
                abs(bar.high - self._last_close_for_tr),
                abs(bar.low - self._last_close_for_tr),
            )
        self._last_close_for_tr = bar.close
        if tr > 0:
            self._true_ranges.append(tr)
        self.atr_1m = (
            sum(self._true_ranges) / len(self._true_ranges)
            if self._true_ranges else None
        )
        self.session_bars += 1
        self._bars.append(bar)
        self._vwap_history.append(vwap)
        self._fast_history.append(fast)
        self._slow_history.append(slow)
        return vwap

    def _maybe_long(
        self,
        bar: Bar,
        vwap: Optional[float],
        bias_ema_5m: Optional[float],
        macro: Optional[MacroTrendResult],
    ) -> Optional[FireSignal]:
        if self.long_cooldown_until is not None and bar.ts < self.long_cooldown_until:
            return self._reject(bar, Direction.LONG, "long_cooldown", macro=macro)
        macro_reject = self._macro_reject_reason(Direction.LONG, macro)
        if macro_reject is not None:
            return self._reject(bar, Direction.LONG, macro_reject, macro=macro)
        if vwap is None or self.fast_ema.value is None or self.slow_ema.value is None:
            return self._reject(bar, Direction.LONG, "indicators_not_ready", macro=macro)
        if bar.close <= vwap:
            return self._reject(bar, Direction.LONG, "close_not_above_vwap", macro=macro)
        if not self._vwap_slope_allows(Direction.LONG):
            return self._reject(bar, Direction.LONG, "vwap_slope_not_rising", macro=macro)
        if not self._ema_alignment_allows(Direction.LONG):
            return self._reject(bar, Direction.LONG, "ema9_not_cleanly_above_ema21", macro=macro)
        counts = self._recent_vwap_close_counts()
        if counts["above"] < max(int(self.cfg.vwap_trend_continuation_required_closes_above_below_vwap), 1):
            return self._reject(bar, Direction.LONG, "not_enough_recent_closes_above_vwap", macro=macro)
        structure = self._recent_structure()
        if not structure["higher_high_or_low"]:
            return self._reject(bar, Direction.LONG, "no_recent_higher_high_or_low", macro=macro)
        pullback = self._detect_pullback(Direction.LONG)
        if not pullback["pullback_detected"]:
            return self._reject(bar, Direction.LONG, "no_pullback", pullback, macro=macro)
        body = self._body_stats(bar, Direction.LONG)
        if body is None:
            return self._reject(bar, Direction.LONG, "zero_range_candle", pullback, macro=macro)
        body_ratio, close_location = body
        if bar.close <= bar.open:
            return self._reject(bar, Direction.LONG, "candle_not_bullish", pullback, macro=macro)
        if body_ratio < self.cfg.vwap_trend_continuation_min_body_ratio:
            return self._reject(bar, Direction.LONG, "body_ratio_too_small", pullback, macro=macro)
        if close_location < self.cfg.vwap_trend_continuation_min_close_location:
            return self._reject(bar, Direction.LONG, "close_location_too_weak", pullback, macro=macro)
        if not self._continuation_close_allows(Direction.LONG, bar):
            return self._reject(bar, Direction.LONG, "no_ema9_or_prior_high_reclaim", pullback, macro=macro)
        return self._build_signal(
            Direction.LONG, bar, pullback, body_ratio, close_location,
            bias_ema_5m, structure, macro,
        )

    def _maybe_short(
        self,
        bar: Bar,
        vwap: Optional[float],
        bias_ema_5m: Optional[float],
        macro: Optional[MacroTrendResult],
    ) -> Optional[FireSignal]:
        if self.short_cooldown_until is not None and bar.ts < self.short_cooldown_until:
            return self._reject(bar, Direction.SHORT, "short_cooldown", macro=macro)
        macro_reject = self._macro_reject_reason(Direction.SHORT, macro)
        if macro_reject is not None:
            return self._reject(bar, Direction.SHORT, macro_reject, macro=macro)
        if vwap is None or self.fast_ema.value is None or self.slow_ema.value is None:
            return self._reject(bar, Direction.SHORT, "indicators_not_ready", macro=macro)
        if bar.close >= vwap:
            return self._reject(bar, Direction.SHORT, "close_not_below_vwap", macro=macro)
        if not self._vwap_slope_allows(Direction.SHORT):
            return self._reject(bar, Direction.SHORT, "vwap_slope_not_falling", macro=macro)
        if not self._ema_alignment_allows(Direction.SHORT):
            return self._reject(bar, Direction.SHORT, "ema9_not_cleanly_below_ema21", macro=macro)
        counts = self._recent_vwap_close_counts()
        if counts["below"] < max(int(self.cfg.vwap_trend_continuation_required_closes_above_below_vwap), 1):
            return self._reject(bar, Direction.SHORT, "not_enough_recent_closes_below_vwap", macro=macro)
        structure = self._recent_structure()
        if not structure["lower_low_or_high"]:
            return self._reject(bar, Direction.SHORT, "no_recent_lower_low_or_high", macro=macro)
        pullback = self._detect_pullback(Direction.SHORT)
        if not pullback["pullback_detected"]:
            return self._reject(bar, Direction.SHORT, "no_pullback", pullback, macro=macro)
        body = self._body_stats(bar, Direction.SHORT)
        if body is None:
            return self._reject(bar, Direction.SHORT, "zero_range_candle", pullback, macro=macro)
        body_ratio, close_location = body
        if bar.close >= bar.open:
            return self._reject(bar, Direction.SHORT, "candle_not_bearish", pullback, macro=macro)
        if body_ratio < self.cfg.vwap_trend_continuation_min_body_ratio:
            return self._reject(bar, Direction.SHORT, "body_ratio_too_small", pullback, macro=macro)
        if close_location < self.cfg.vwap_trend_continuation_min_close_location:
            return self._reject(bar, Direction.SHORT, "close_location_too_weak", pullback, macro=macro)
        if not self._continuation_close_allows(Direction.SHORT, bar):
            return self._reject(bar, Direction.SHORT, "no_ema9_or_prior_low_reject", pullback, macro=macro)
        return self._build_signal(
            Direction.SHORT, bar, pullback, body_ratio, close_location,
            bias_ema_5m, structure, macro,
        )

    def _macro_reject_reason(
        self,
        direction: Direction,
        macro: Optional[MacroTrendResult],
    ) -> Optional[str]:
        if not self.cfg.vwap_trend_continuation_require_macro_trend:
            return None
        if macro is None:
            return "macro_trend_unavailable"
        if direction == Direction.LONG and macro.trend != MacroTrendDetector.BULL:
            return f"macro_not_bull:{macro.trend}"
        if direction == Direction.SHORT and macro.trend != MacroTrendDetector.BEAR:
            return f"macro_not_bear:{macro.trend}"
        return None

    def _ema_alignment_allows(self, direction: Direction) -> bool:
        fast = self.fast_ema.value
        slow = self.slow_ema.value
        if fast is None or slow is None:
            return False
        min_sep = max(float(self.cfg.vwap_trend_continuation_min_ema_separation_points), 0.0)
        if abs(fast - slow) < min_sep:
            return False
        return fast > slow if direction == Direction.LONG else fast < slow

    def _ema_separation(self) -> Optional[float]:
        fast = self.fast_ema.value
        slow = self.slow_ema.value
        if fast is None or slow is None:
            return None
        return abs(fast - slow)

    def _vwap_slope_points(self) -> Optional[float]:
        lookback = max(
            int(self.cfg.vwap_trend_continuation_vwap_slope_lookback_bars),
            1,
        )
        values = [v for v in self._vwap_history if v is not None]
        if len(values) <= lookback:
            return None
        return values[-1] - values[-(lookback + 1)]

    def _vwap_slope_allows(self, direction: Direction) -> bool:
        slope = self._vwap_slope_points()
        if slope is None:
            return False
        threshold = max(
            float(self.cfg.vwap_trend_continuation_min_vwap_slope_points),
            0.0,
        )
        if direction == Direction.LONG:
            return slope >= threshold
        return slope <= -threshold

    def _recent_vwap_close_counts(self) -> dict[str, int]:
        lookback = max(int(self.cfg.vwap_trend_continuation_closes_lookback), 1)
        bars = list(self._bars)[-lookback:]
        vwaps = list(self._vwap_history)[-lookback:]
        above = 0
        below = 0
        for bar, vwap in zip(bars, vwaps):
            if vwap is None:
                continue
            if bar.close > vwap:
                above += 1
            elif bar.close < vwap:
                below += 1
        return {"above": above, "below": below}

    def _recent_structure(self) -> dict[str, Any]:
        lookback = max(int(self.cfg.vwap_trend_continuation_structure_lookback_bars), 2)
        bars = list(self._bars)[-lookback:]
        empty = {
            "higher_high": False,
            "higher_low": False,
            "lower_low": False,
            "lower_high": False,
            "higher_high_or_low": False,
            "lower_low_or_high": False,
            "recent_higher_high_detected": False,
            "recent_lower_low_detected": False,
            "held_prior_range_low": False,
            "held_prior_range_high": False,
            "bullish_range_hold": False,
            "bearish_range_hold": False,
            "bullish_structure": False,
            "bearish_structure": False,
            "structure_mode": "neutral",
            "structure_side": "neutral",
            "structure_lookback_bars": lookback,
            "structure_prior_high": None,
            "structure_prior_low": None,
            "structure_prior_midpoint": None,
            "latest_high": None,
            "latest_low": None,
            "latest_close": None,
        }
        if len(bars) < 2:
            return empty
        prior_bars = bars[:-1]
        cur = bars[-1]
        prior_high = max(b.high for b in prior_bars)
        prior_low = min(b.low for b in prior_bars)
        prior_midpoint = (prior_high + prior_low) / 2.0
        higher_high = cur.high > prior_high
        lower_low = cur.low < prior_low
        held_prior_range_low = cur.low > prior_low
        held_prior_range_high = cur.high < prior_high
        recent_higher_high = self._recent_higher_high_detected(bars)
        recent_lower_low = self._recent_lower_low_detected(bars)
        fast = self.fast_ema.value
        bullish_range_hold = (
            held_prior_range_low
            and cur.close > prior_midpoint
            and fast is not None
            and cur.close > fast
        )
        bearish_range_hold = (
            held_prior_range_high
            and cur.close < prior_midpoint
            and fast is not None
            and cur.close < fast
        )
        bullish_structure = recent_higher_high or bullish_range_hold
        bearish_structure = recent_lower_low or bearish_range_hold
        if bullish_structure and bearish_structure:
            structure_side = "mixed"
        elif bullish_structure:
            structure_side = "bullish"
        elif bearish_structure:
            structure_side = "bearish"
        else:
            structure_side = "neutral"
        if higher_high or lower_low or recent_higher_high or recent_lower_low:
            structure_mode = "breakout"
        elif bullish_range_hold or bearish_range_hold:
            structure_mode = "range_hold"
        else:
            structure_mode = "neutral"
        return {
            "higher_high": higher_high,
            "higher_low": held_prior_range_low,
            "lower_low": lower_low,
            "lower_high": held_prior_range_high,
            "higher_high_or_low": bullish_structure,
            "lower_low_or_high": bearish_structure,
            "recent_higher_high_detected": recent_higher_high,
            "recent_lower_low_detected": recent_lower_low,
            "held_prior_range_low": held_prior_range_low,
            "held_prior_range_high": held_prior_range_high,
            "bullish_range_hold": bullish_range_hold,
            "bearish_range_hold": bearish_range_hold,
            "bullish_structure": bullish_structure,
            "bearish_structure": bearish_structure,
            "structure_mode": structure_mode,
            "structure_side": structure_side,
            "structure_lookback_bars": lookback,
            "structure_prior_high": prior_high,
            "structure_prior_low": prior_low,
            "structure_prior_midpoint": prior_midpoint,
            "latest_high": cur.high,
            "latest_low": cur.low,
            "latest_close": cur.close,
        }

    def _recent_higher_high_detected(self, bars: List[Bar]) -> bool:
        for idx in range(1, len(bars)):
            prior_high = max(b.high for b in bars[:idx])
            if bars[idx].high > prior_high:
                return True
        return False

    def _recent_lower_low_detected(self, bars: List[Bar]) -> bool:
        for idx in range(1, len(bars)):
            prior_low = min(b.low for b in bars[:idx])
            if bars[idx].low < prior_low:
                return True
        return False

    def _detect_pullback(self, direction: Direction) -> dict[str, Any]:
        lookback = max(int(self.cfg.vwap_trend_continuation_pullback_lookback_bars), 1)
        bars = list(self._bars)[:-1][-lookback:]
        vwaps = list(self._vwap_history)[:-1][-lookback:]
        fasts = list(self._fast_history)[:-1][-lookback:]
        slows = list(self._slow_history)[:-1][-lookback:]
        tolerance = max(float(self.cfg.vwap_trend_continuation_pullback_tolerance_points), 0.0)
        max_break = max(float(self.cfg.vwap_trend_continuation_max_break_beyond_vwap_points), 0.0)
        max_vwap_distance = max(
            float(self.cfg.vwap_trend_continuation_pullback_max_distance_from_vwap_points),
            0.0,
        )
        max_ema21_distance = max(
            float(self.cfg.vwap_trend_continuation_pullback_max_distance_from_ema21_points),
            0.0,
        )
        require_touch = bool(self.cfg.vwap_trend_continuation_require_pullback_touch)
        touched_vwap = False
        touched_ema9 = False
        touched_ema21 = False
        near_vwap = False
        near_ema21 = False
        invalid_break = False
        pullback_lows: List[float] = []
        pullback_highs: List[float] = []
        countertrend_lows: List[float] = []
        countertrend_highs: List[float] = []
        prev_bar: Optional[Bar] = None
        for bar, vwap, fast, slow in zip(bars, vwaps, fasts, slows):
            pullback_bar = False
            if direction == Direction.LONG:
                if vwap is not None:
                    touched = bar.low <= vwap + tolerance
                    near = abs(bar.low - vwap) <= max_vwap_distance
                    touched_vwap = touched_vwap or touched
                    near_vwap = near_vwap or near
                    invalid_break = invalid_break or bar.close < vwap - max_break
                    pullback_bar = pullback_bar or touched or near
                if fast is not None:
                    touched = bar.low <= fast + tolerance
                    touched_ema9 = touched_ema9 or touched
                    pullback_bar = pullback_bar or touched
                if slow is not None:
                    touched = bar.low <= slow + tolerance
                    near = abs(bar.low - slow) <= max_ema21_distance
                    touched_ema21 = touched_ema21 or touched
                    near_ema21 = near_ema21 or near
                    invalid_break = invalid_break or bar.close < slow - max_break
                    pullback_bar = pullback_bar or touched or near
            else:
                if vwap is not None:
                    touched = bar.high >= vwap - tolerance
                    near = abs(bar.high - vwap) <= max_vwap_distance
                    touched_vwap = touched_vwap or touched
                    near_vwap = near_vwap or near
                    invalid_break = invalid_break or bar.close > vwap + max_break
                    pullback_bar = pullback_bar or touched or near
                if fast is not None:
                    touched = bar.high >= fast - tolerance
                    touched_ema9 = touched_ema9 or touched
                    pullback_bar = pullback_bar or touched
                if slow is not None:
                    touched = bar.high >= slow - tolerance
                    near = abs(bar.high - slow) <= max_ema21_distance
                    touched_ema21 = touched_ema21 or touched
                    near_ema21 = near_ema21 or near
                    invalid_break = invalid_break or bar.close > slow + max_break
                    pullback_bar = pullback_bar or touched or near
            if pullback_bar:
                pullback_lows.append(bar.low)
                pullback_highs.append(bar.high)
                if direction == Direction.LONG:
                    countertrend = (
                        bar.close < bar.open
                        or (prev_bar is not None and (
                            bar.close <= prev_bar.close or bar.low <= prev_bar.low
                        ))
                    )
                else:
                    countertrend = (
                        bar.close > bar.open
                        or (prev_bar is not None and (
                            bar.close >= prev_bar.close or bar.high >= prev_bar.high
                        ))
                    )
                if countertrend:
                    countertrend_lows.append(bar.low)
                    countertrend_highs.append(bar.high)
            prev_bar = bar
        touch_detected = touched_vwap or touched_ema9 or touched_ema21
        near_detected = touch_detected or near_vwap or near_ema21
        pullback_detected = (
            (touch_detected if require_touch else near_detected)
            and not invalid_break
        )
        swing_lows = countertrend_lows or pullback_lows
        swing_highs = countertrend_highs or pullback_highs
        return {
            "pullback_detected": pullback_detected,
            "touched_vwap": touched_vwap,
            "touched_ema9": touched_ema9,
            "touched_ema21": touched_ema21,
            "near_vwap": near_vwap,
            "near_ema21": near_ema21,
            "invalid_break": invalid_break,
            "swing_low": (
                min(swing_lows)
                if swing_lows else min((b.low for b in bars), default=None)
            ),
            "swing_high": (
                max(swing_highs)
                if swing_highs else max((b.high for b in bars), default=None)
            ),
        }

    def _body_stats(self, bar: Bar, direction: Direction) -> Optional[tuple[float, float]]:
        candle_range = bar.high - bar.low
        if candle_range <= 0:
            return None
        body_ratio = abs(bar.close - bar.open) / candle_range
        if direction == Direction.LONG:
            close_location = (bar.close - bar.low) / candle_range
        else:
            close_location = (bar.high - bar.close) / candle_range
        return body_ratio, close_location

    def _continuation_close_allows(self, direction: Direction, bar: Bar) -> bool:
        prior = list(self._bars)[-2] if len(self._bars) >= 2 else None
        buffer = max(float(self.cfg.vwap_trend_continuation_reclaim_buffer_points), 0.0)
        fast = self.fast_ema.value
        if direction == Direction.LONG:
            above_fast = fast is not None and bar.close >= fast + buffer
            above_prior = prior is not None and bar.close >= prior.high + buffer
            return above_fast or above_prior
        below_fast = fast is not None and bar.close <= fast - buffer
        below_prior = prior is not None and bar.close <= prior.low - buffer
        return below_fast or below_prior

    def _build_signal(
        self,
        direction: Direction,
        bar: Bar,
        pullback: dict[str, Any],
        body_ratio: float,
        close_location: float,
        bias_ema_5m: Optional[float],
        structure: dict[str, Any],
        macro: Optional[MacroTrendResult],
    ) -> Optional[FireSignal]:
        stop_buffer = self._dynamic_stop_buffer()
        if direction == Direction.LONG:
            swing = float(pullback.get("swing_low") or bar.low)
            raw_stop = min(bar.low, swing)
            stop = raw_stop - stop_buffer
            risk = bar.close - stop
            target1 = bar.close + risk * self.cfg.vwap_trend_continuation_target1_r_mult
            target2 = bar.close + risk * self.cfg.vwap_trend_continuation_target2_r_mult
        else:
            swing = float(pullback.get("swing_high") or bar.high)
            raw_stop = max(bar.high, swing)
            stop = raw_stop + stop_buffer
            risk = stop - bar.close
            target1 = bar.close - risk * self.cfg.vwap_trend_continuation_target1_r_mult
            target2 = bar.close - risk * self.cfg.vwap_trend_continuation_target2_r_mult
        target1_source = "r_multiple"
        target2_source = "r_multiple"

        reject = self._stop_reject_reason(risk)
        if reject is not None:
            return self._reject(bar, direction, reject, pullback, macro=macro)

        if bool(self.cfg.vwap_trend_continuation_use_recent_extreme_target):
            recent_high, recent_low = self._recent_headroom_levels()
            min_extreme_move = risk * max(float(self.cfg.vwap_trend_continuation_min_headroom_r), 0.0)
            if direction == Direction.LONG and recent_high is not None:
                extreme_move = recent_high - bar.close
                if extreme_move >= min_extreme_move and recent_high < target1:
                    target1 = recent_high
                    target1_source = "recent_high"
            elif direction == Direction.SHORT and recent_low is not None:
                extreme_move = bar.close - recent_low
                if extreme_move >= min_extreme_move and recent_low > target1:
                    target1 = recent_low
                    target1_source = "recent_low"
            if direction == Direction.LONG:
                target2 = max(target2, target1)
            else:
                target2 = min(target2, target1)

        quality_reject, quality_debug = self._module2_quality_reject_reason(
            direction,
            bar,
            risk,
            pullback,
        )
        pullback = {
            **pullback,
            **quality_debug,
            "target1_source": target1_source,
            "target2_source": target2_source,
        }
        if quality_reject is not None:
            return self._reject(bar, direction, quality_reject, pullback, macro=macro)

        debug = self._debug_payload(
            pullback,
            structure,
            body_ratio,
            close_location,
            stop,
            risk,
            target1,
            target2,
            None,
            macro,
        )
        score, score_breakdown = self._score(
            direction,
            pullback,
            structure,
            body_ratio,
            close_location,
            risk,
            macro,
        )
        sig = FireSignal(
            ts=bar.ts,
            direction=direction,
            trigger_price=bar.close,
            impulse_low=raw_stop if direction == Direction.LONG else min(bar.low, self.vwap_tracker.value or bar.low),
            impulse_high=raw_stop if direction == Direction.SHORT else max(bar.high, self.vwap_tracker.value or bar.high),
            pullback_extreme=raw_stop,
            vwap=self.vwap_tracker.value,
            bias_ema_5m=bias_ema_5m,
            reason=self._reason(direction, pullback, risk, macro),
            strategy="vwap_trend_continuation",
            atr_1m=self.atr_1m,
            score=score,
            score_breakdown=score_breakdown,
            debug=debug,
            target1_r_mult=self.cfg.vwap_trend_continuation_target1_r_mult,
            target2_r_mult=self.cfg.vwap_trend_continuation_target2_r_mult,
            max_hold_seconds=self.cfg.vwap_trend_continuation_max_hold_seconds,
            fail_fast_seconds=self.cfg.vwap_trend_continuation_fail_fast_seconds,
            fail_fast_min_r=self.cfg.vwap_trend_continuation_fail_fast_min_r,
            stop_buffer_points=stop_buffer,
            stop_buffer_atr_mult=0.0,
            min_stop_distance_points=self.cfg.vwap_trend_continuation_min_stop_distance_points,
            max_stop_distance_points=self.cfg.vwap_trend_continuation_max_stop_distance_points,
            entry_underlying_price=bar.close,
            stop_underlying_price=stop,
            target1_underlying_price=target1,
            target2_underlying_price=target2,
        )
        if direction == Direction.LONG:
            self.long_cooldown_until = bar.ts + timedelta(seconds=self.cfg.fire_cooldown_s)
        else:
            self.short_cooldown_until = bar.ts + timedelta(seconds=self.cfg.fire_cooldown_s)
        self.last_rejection = None
        log.info(
            "vwap_trend_continuation accepted side=%s score=%.2f "
            "macro=%s macro_score=%s vwap=%.2f slope=%s ema9=%s ema21=%s stop_distance=%.2f "
            "target1=%.2f target2=%.2f",
            direction.value,
            score,
            macro.trend if macro is not None else None,
            macro.score if macro is not None else None,
            self.vwap_tracker.value or 0.0,
            self._vwap_slope_points(),
            self.fast_ema.value,
            self.slow_ema.value,
            risk,
            target1,
            target2,
        )
        return sig

    def _module2_quality_reject_reason(
        self,
        direction: Direction,
        bar: Bar,
        risk: float,
        pullback: dict[str, Any],
    ) -> tuple[Optional[str], dict[str, Any]]:
        debug = self._module2_extension_debug(direction, bar, risk, pullback)
        distance = debug.get("distance_from_vwap_points")
        max_allowed = debug.get("max_allowed_distance_from_vwap")
        if (
            distance is not None
            and max_allowed is not None
            and max_allowed > 0
            and distance > max_allowed
        ):
            reason = (
                "module2_long_too_extended_from_vwap"
                if direction == Direction.LONG
                else "module2_short_too_extended_from_vwap"
            )
            return reason, debug

        if bool(self.cfg.vwap_trend_continuation_require_deep_pullback_when_extended):
            distance_atr = debug.get("distance_from_vwap_atr")
            shallow_max = debug.get("shallow_pullback_max_vwap_distance_atr")
            if (
                debug.get("ema9_only_pullback")
                and distance_atr is not None
                and shallow_max is not None
                and distance_atr > shallow_max
            ):
                return "module2_shallow_pullback_while_extended", debug

        if bool(self.cfg.vwap_trend_continuation_use_headroom_filter):
            headroom = debug.get("headroom_points")
            required_r = debug.get("required_headroom_r")
            if headroom is not None and required_r is not None and risk > 0:
                required_points = required_r * risk
                if headroom < required_points:
                    reason = (
                        "module2_long_insufficient_upside_headroom"
                        if direction == Direction.LONG
                        else "module2_short_insufficient_downside_headroom"
                    )
                    return reason, debug
        return None, debug

    def _module2_extension_debug(
        self,
        direction: Direction,
        bar: Bar,
        risk: float,
        pullback: dict[str, Any],
    ) -> dict[str, Any]:
        vwap = self.vwap_tracker.value
        atr = self.atr_1m
        distance: Optional[float] = None
        if vwap is not None:
            distance = bar.close - vwap if direction == Direction.LONG else vwap - bar.close
        distance_atr = (
            distance / atr
            if distance is not None and atr is not None and atr > 0
            else None
        )
        max_points = max(
            float(self.cfg.vwap_trend_continuation_max_distance_from_vwap_points),
            0.0,
        )
        max_atr_mult = max(
            float(self.cfg.vwap_trend_continuation_max_distance_from_vwap_atr_mult),
            0.0,
        )
        max_allowed = max_points
        if atr is not None and atr > 0:
            max_allowed = max(max_points, max_atr_mult * atr)

        ema9_only = bool(
            pullback.get("touched_ema9")
            and not pullback.get("touched_ema21")
            and not pullback.get("touched_vwap")
        )
        recent_high, recent_low = self._recent_headroom_levels()
        headroom: Optional[float] = None
        if direction == Direction.LONG and recent_high is not None:
            headroom = recent_high - bar.close
        elif direction == Direction.SHORT and recent_low is not None:
            headroom = bar.close - recent_low
        required_headroom_r = max(
            float(self.cfg.vwap_trend_continuation_min_headroom_r),
            0.0,
        )
        headroom_r = headroom / risk if headroom is not None and risk > 0 else None
        return {
            "distance_from_vwap_points": distance,
            "distance_from_vwap_atr": distance_atr,
            "max_allowed_distance_from_vwap": max_allowed,
            "ema9_only_pullback": ema9_only,
            "shallow_pullback_max_vwap_distance_atr": float(
                self.cfg.vwap_trend_continuation_shallow_pullback_max_vwap_distance_atr
            ),
            "recent_high": recent_high,
            "recent_low": recent_low,
            "headroom_points": headroom,
            "headroom_r": headroom_r,
            "required_headroom_r": required_headroom_r,
            "module2_trend_phase": self._module2_trend_phase(distance_atr),
        }

    def _recent_headroom_levels(self) -> tuple[Optional[float], Optional[float]]:
        lookback = max(int(self.cfg.vwap_trend_continuation_headroom_lookback_bars), 1)
        bars = list(self._bars)[:-1][-lookback:]
        if not bars:
            return None, None
        return max(b.high for b in bars), min(b.low for b in bars)

    @staticmethod
    def _module2_trend_phase(distance_from_vwap_atr: Optional[float]) -> str:
        if distance_from_vwap_atr is None:
            return "UNKNOWN"
        value = abs(float(distance_from_vwap_atr))
        if value <= 4.0:
            return "NORMAL"
        if value <= 6.0:
            return "MATURE"
        return "EXTENDED"

    def _dynamic_stop_buffer(self) -> float:
        base = max(float(self.cfg.vwap_trend_continuation_stop_buffer_points), 0.0)
        atr_mult = max(float(self.cfg.vwap_trend_continuation_stop_buffer_atr_mult), 0.0)
        if self.atr_1m is None or self.atr_1m <= 0 or atr_mult <= 0:
            return base
        return max(base, self.atr_1m * atr_mult)

    def _stop_reject_reason(self, risk: float) -> Optional[str]:
        if risk <= 0:
            return f"invalid_stop_distance:{risk:.2f}"
        min_r = max(float(self.cfg.vwap_trend_continuation_min_stop_distance_points), 0.0)
        max_r = max(float(self.cfg.vwap_trend_continuation_max_stop_distance_points), 0.0)
        if min_r > 0 and risk < min_r:
            return f"stop_distance_too_small:{risk:.2f}<{min_r:.2f}"
        if max_r > 0 and risk > max_r:
            return f"stop_distance_too_large:{risk:.2f}>{max_r:.2f}"
        return None

    def _score(
        self,
        direction: Direction,
        pullback: dict[str, Any],
        structure: dict[str, Any],
        body_ratio: float,
        close_location: float,
        risk: float,
        macro: Optional[MacroTrendResult],
    ) -> tuple[float, dict[str, float]]:
        slope = abs(float(self._vwap_slope_points() or 0.0))
        min_slope = max(float(self.cfg.vwap_trend_continuation_min_vwap_slope_points), 0.0)
        ema_sep = float(self._ema_separation() or 0.0)
        min_sep = max(float(self.cfg.vwap_trend_continuation_min_ema_separation_points), 0.0)
        breakdown = {
            "macro_regime": self._macro_score_component(direction, macro),
            "vwap_slope": 1.0 if min_slope <= 0 or slope >= min_slope * 1.5 else 0.5,
            "ema_separation": 1.0 if min_sep <= 0 or ema_sep >= min_sep * 1.5 else 0.5,
            "body": 1.0 if body_ratio >= self.cfg.vwap_trend_continuation_min_body_ratio + 0.15 else 0.0,
            "close_location": 1.0 if close_location >= self.cfg.vwap_trend_continuation_min_close_location + 0.15 else 0.0,
            "pullback_quality": 1.0 if (pullback.get("touched_vwap") or pullback.get("touched_ema21")) else 0.5,
            "structure_quality": 1.0 if (
                structure.get("higher_high_or_low")
                if direction == Direction.LONG
                else structure.get("lower_low_or_high")
            ) else 0.0,
            "risk_quality": 1.0 if risk <= self.cfg.vwap_trend_continuation_max_stop_distance_points * 0.75 else 0.0,
        }
        return sum(breakdown.values()), breakdown

    def _macro_score_component(
        self,
        direction: Direction,
        macro: Optional[MacroTrendResult],
    ) -> float:
        if macro is None or macro.trend == MacroTrendDetector.NEUTRAL:
            return 0.0
        threshold = max(float(self.cfg.macro_trend_score_threshold), 1.0)
        aligned = (
            direction == Direction.LONG and macro.trend == MacroTrendDetector.BULL
        ) or (
            direction == Direction.SHORT and macro.trend == MacroTrendDetector.BEAR
        )
        value = min(abs(float(macro.score or 0.0)) / threshold, 2.0)
        return value if aligned else -value

    def _debug_payload(
        self,
        pullback: dict[str, Any],
        structure: dict[str, Any],
        body_ratio: float,
        close_location: float,
        stop: float,
        risk: float,
        target1: float,
        target2: float,
        rejection_reason: Optional[str],
        macro: Optional[MacroTrendResult],
    ) -> dict[str, Any]:
        ema_sep = self._ema_separation()
        slope = self._vwap_slope_points()
        trend_direction = None
        if slope is not None and ema_sep is not None:
            if slope > 0 and self.fast_ema.value is not None and self.slow_ema.value is not None and self.fast_ema.value > self.slow_ema.value:
                trend_direction = "UP"
            elif slope < 0 and self.fast_ema.value is not None and self.slow_ema.value is not None and self.fast_ema.value < self.slow_ema.value:
                trend_direction = "DOWN"
        return {
            "kind": "vwap_trend_continuation",
            "vwap": self.vwap_tracker.value,
            "vwap_1m": self.vwap_tracker.value,
            "vwap_slope": slope,
            "ema9_1m": self.fast_ema.value,
            "ema21_1m": self.slow_ema.value,
            "ema9": self.fast_ema.value,
            "ema21": self.slow_ema.value,
            "ema_separation": ema_sep,
            "atr_1m": self.atr_1m,
            "body_ratio": body_ratio,
            "close_location": close_location,
            "trend_direction": trend_direction,
            "macro_trend": macro.trend if macro is not None else None,
            "macro_trend_score": macro.score if macro is not None else None,
            "macro_debug": macro.debug if macro is not None else None,
            "vwap_5m": (
                macro.debug.get("vwap_5m")
                if macro is not None and isinstance(macro.debug, dict) else None
            ),
            "vwap_15m": (
                macro.debug.get("vwap_15m")
                if macro is not None and isinstance(macro.debug, dict) else None
            ),
            "vwap_slope_5m": (
                macro.debug.get("vwap_slope_5m")
                if macro is not None and isinstance(macro.debug, dict) else None
            ),
            "pullback_detected": pullback.get("pullback_detected"),
            "touched_vwap": pullback.get("touched_vwap"),
            "touched_ema9": pullback.get("touched_ema9"),
            "touched_ema21": pullback.get("touched_ema21"),
            "near_vwap": pullback.get("near_vwap"),
            "near_ema21": pullback.get("near_ema21"),
            "invalid_pullback_break": pullback.get("invalid_break"),
            "recent_higher_high_or_low": structure.get("higher_high_or_low"),
            "recent_lower_high_or_low": structure.get("lower_low_or_high"),
            "recent_higher_high": structure.get("higher_high"),
            "recent_higher_low": structure.get("higher_low"),
            "recent_lower_low": structure.get("lower_low"),
            "recent_lower_high": structure.get("lower_high"),
            "bullish_structure": structure.get("bullish_structure"),
            "bearish_structure": structure.get("bearish_structure"),
            "structure_mode": structure.get("structure_mode"),
            "structure_side": structure.get("structure_side"),
            "structure_lookback_bars": structure.get("structure_lookback_bars"),
            "structure_prior_high": structure.get("structure_prior_high"),
            "structure_prior_low": structure.get("structure_prior_low"),
            "structure_prior_midpoint": structure.get("structure_prior_midpoint"),
            "latest_high": structure.get("latest_high"),
            "latest_low": structure.get("latest_low"),
            "latest_close": structure.get("latest_close"),
            "recent_higher_high_detected": structure.get("recent_higher_high_detected"),
            "recent_lower_low_detected": structure.get("recent_lower_low_detected"),
            "held_prior_range_low": structure.get("held_prior_range_low"),
            "held_prior_range_high": structure.get("held_prior_range_high"),
            "bullish_range_hold": structure.get("bullish_range_hold"),
            "bearish_range_hold": structure.get("bearish_range_hold"),
            "stop_underlying_price": stop,
            "stop_distance": risk,
            "target1": target1,
            "target2": target2,
            "target1_source": pullback.get("target1_source"),
            "target2_source": pullback.get("target2_source"),
            "distance_from_vwap_points": pullback.get("distance_from_vwap_points"),
            "distance_from_vwap_atr": pullback.get("distance_from_vwap_atr"),
            "max_allowed_distance_from_vwap": pullback.get("max_allowed_distance_from_vwap"),
            "ema9_only_pullback": pullback.get("ema9_only_pullback"),
            "shallow_pullback_max_vwap_distance_atr": pullback.get("shallow_pullback_max_vwap_distance_atr"),
            "recent_high": pullback.get("recent_high"),
            "recent_low": pullback.get("recent_low"),
            "headroom_points": pullback.get("headroom_points"),
            "headroom_r": pullback.get("headroom_r"),
            "required_headroom_r": pullback.get("required_headroom_r"),
            "module2_trend_phase": pullback.get("module2_trend_phase"),
            "option_symbol": None,
            "option_bid": None,
            "option_ask": None,
            "option_mid": None,
            "option_spread_pct": None,
            "option_spread_points": None,
            "rejection_reason": rejection_reason,
        }

    def _reason(
        self,
        direction: Direction,
        pullback: dict[str, Any],
        risk: float,
        macro: Optional[MacroTrendResult],
    ) -> str:
        side = "LONG" if direction == Direction.LONG else "SHORT"
        touch_bits = [
            name for name, key in (
                ("VWAP", "touched_vwap"),
                ("EMA9", "touched_ema9"),
                ("EMA21", "touched_ema21"),
            )
            if pullback.get(key)
        ]
        touched = "/".join(touch_bits) if touch_bits else "support"
        trend = "uptrend" if direction == Direction.LONG else "downtrend"
        macro_text = macro.trend if macro is not None else "macro unavailable"
        return (
            f"VWAP/EMA trend continuation {side}: {macro_text}, clean 1m {trend}, "
            f"pullback into {touched}, "
            f"1m confirmation @ {self._bars[-1].close:.2f}, R={risk:.2f}"
        )

    def _reject(
        self,
        bar: Bar,
        direction: Optional[Direction],
        reason: str,
        pullback: Optional[dict[str, Any]] = None,
        *,
        macro: Optional[MacroTrendResult] = None,
    ) -> None:
        payload = {
            "ts": bar.ts.isoformat(),
            "strategy": "vwap_trend_continuation",
            "side": direction.value if direction else None,
            "accepted": False,
            "rejection_reason": reason,
            "vwap": self.vwap_tracker.value,
            "vwap_slope": self._vwap_slope_points(),
            "vwap_1m": self.vwap_tracker.value,
            "atr_1m": self.atr_1m,
            "ema9": self.fast_ema.value,
            "ema21": self.slow_ema.value,
            "ema_separation": self._ema_separation(),
            "ema9_1m": self.fast_ema.value,
            "ema21_1m": self.slow_ema.value,
            "macro_trend": macro.trend if macro is not None else None,
            "macro_trend_score": macro.score if macro is not None else None,
            "macro_debug": macro.debug if macro is not None else None,
        }
        if pullback:
            payload.update({
                "pullback_detected": pullback.get("pullback_detected"),
                "touched_vwap": pullback.get("touched_vwap"),
                "touched_ema9": pullback.get("touched_ema9"),
                "touched_ema21": pullback.get("touched_ema21"),
                "near_vwap": pullback.get("near_vwap"),
                "near_ema21": pullback.get("near_ema21"),
                "invalid_pullback_break": pullback.get("invalid_break"),
                "distance_from_vwap_points": pullback.get("distance_from_vwap_points"),
                "distance_from_vwap_atr": pullback.get("distance_from_vwap_atr"),
                "max_allowed_distance_from_vwap": pullback.get("max_allowed_distance_from_vwap"),
                "ema9_only_pullback": pullback.get("ema9_only_pullback"),
                "shallow_pullback_max_vwap_distance_atr": pullback.get("shallow_pullback_max_vwap_distance_atr"),
                "recent_high": pullback.get("recent_high"),
                "recent_low": pullback.get("recent_low"),
                "headroom_points": pullback.get("headroom_points"),
                "headroom_r": pullback.get("headroom_r"),
                "required_headroom_r": pullback.get("required_headroom_r"),
                "module2_trend_phase": pullback.get("module2_trend_phase"),
            })
        self.last_rejection = payload
        log.debug("vwap_trend_continuation rejected: %s", payload)
        return None


class VwapEmaTrendStartStrategy(VwapEmaTrendContinuationStrategy):
    """Earlier 1m VWAP/EMA trend-start entries before full macro confirmation."""

    strategy_name = "vwap_trend_start"

    def __init__(self, cfg: SignalConfig) -> None:
        super().__init__(cfg)
        self.fast_ema = EMA(cfg.vwap_trend_start_fast_ema)
        self.slow_ema = EMA(cfg.vwap_trend_start_slow_ema)
        self._true_ranges = deque(maxlen=max(int(cfg.vwap_trend_start_atr_period_1m), 1))
        self.p2v_sum = 0.0
        self.upper: Optional[float] = None
        self.lower: Optional[float] = None
        self.stdev: Optional[float] = None
        self._upper_history: Deque[Optional[float]] = deque(maxlen=128)
        self._lower_history: Deque[Optional[float]] = deque(maxlen=128)

    def on_bar_1m(
        self,
        bar: Bar,
        macro: Optional[MacroTrendResult] = None,
        *,
        bias_ema_5m: Optional[float] = None,
        emit: bool = True,
    ) -> List[FireSignal]:
        vwap = self._update_indicators(bar)
        if not emit or not self.cfg.vwap_trend_start_enabled:
            return []

        if self.session_bars < max(int(self.cfg.vwap_trend_start_min_session_bars), 1):
            self._reject(bar, None, "insufficient_1m_session_bars", macro=macro)
            return []

        signals: List[FireSignal] = []
        long_macro_reject = self._soft_macro_reject_reason(Direction.LONG, macro)
        short_macro_reject = self._soft_macro_reject_reason(Direction.SHORT, macro)
        if long_macro_reject is None:
            sig = self._maybe_start_long(bar, vwap, bias_ema_5m, macro)
            if sig is not None:
                signals.append(sig)
        if short_macro_reject is None:
            sig = self._maybe_start_short(bar, vwap, bias_ema_5m, macro)
            if sig is not None:
                signals.append(sig)
        if signals:
            return signals

        if long_macro_reject is not None and short_macro_reject is not None:
            self._reject(
                bar,
                None,
                f"macro_not_leaning:{macro.trend if macro is not None else 'missing'}",
                macro=macro,
            )
        return []

    def reset(self, *, keep_cooldowns: bool = False) -> None:
        super().reset(keep_cooldowns=keep_cooldowns)
        self.fast_ema = EMA(self.cfg.vwap_trend_start_fast_ema)
        self.slow_ema = EMA(self.cfg.vwap_trend_start_slow_ema)
        self._true_ranges = deque(maxlen=max(int(self.cfg.vwap_trend_start_atr_period_1m), 1))
        self.p2v_sum = 0.0
        self.upper = None
        self.lower = None
        self.stdev = None
        self._upper_history.clear()
        self._lower_history.clear()

    def state_summary(self) -> dict:
        return {
            "enabled": self.cfg.vwap_trend_start_enabled,
            "session_bars": self.session_bars,
            "ready": self.session_bars >= max(
                int(self.cfg.vwap_trend_start_min_session_bars), 1
            ),
            "vwap": self.vwap_tracker.value,
            "upper": self.upper,
            "lower": self.lower,
            "vwap_slope": self._vwap_slope_points(),
            "ema9": self.fast_ema.value,
            "ema21": self.slow_ema.value,
            "ema_separation": self._ema_separation(),
            "atr_1m": self.atr_1m,
            "min_macro_score": self.cfg.vwap_trend_start_min_macro_score,
            "cross_lookback_bars": self.cfg.vwap_trend_start_cross_lookback_bars,
            "last_rejection": self.last_rejection,
            "long_cooldown_until": (
                self.long_cooldown_until.isoformat()
                if self.long_cooldown_until else None
            ),
            "short_cooldown_until": (
                self.short_cooldown_until.isoformat()
                if self.short_cooldown_until else None
            ),
        }

    def _update_indicators(self, bar: Bar) -> Optional[float]:
        vwap = super()._update_indicators(bar)
        source = (bar.high + bar.low + bar.close) / 3.0
        weight = float(bar.volume or 0.0)
        if weight <= 0:
            weight = 1.0
        self.p2v_sum += source * source * weight
        vol_sum = max(float(self.vwap_tracker.vol_sum), 1e-9)
        if vwap is not None:
            variance = max((self.p2v_sum / vol_sum) - vwap * vwap, 0.0)
            self.stdev = variance ** 0.5
            band = max(float(self.cfg.vwap_trend_start_band_mult), 0.0) * self.stdev
            self.upper = vwap + band
            self.lower = vwap - band
        else:
            self.stdev = None
            self.upper = None
            self.lower = None
        self._upper_history.append(self.upper)
        self._lower_history.append(self.lower)
        return vwap

    def _maybe_start_long(
        self,
        bar: Bar,
        vwap: Optional[float],
        bias_ema_5m: Optional[float],
        macro: Optional[MacroTrendResult],
    ) -> Optional[FireSignal]:
        if self.long_cooldown_until is not None and bar.ts < self.long_cooldown_until:
            return self._reject(bar, Direction.LONG, "long_cooldown", macro=macro)
        if vwap is None or self.fast_ema.value is None or self.slow_ema.value is None:
            return self._reject(bar, Direction.LONG, "indicators_not_ready", macro=macro)
        if bar.close <= vwap:
            return self._reject(bar, Direction.LONG, "close_not_above_vwap", macro=macro)
        if not self._vwap_slope_allows(Direction.LONG):
            return self._reject(bar, Direction.LONG, "vwap_slope_not_positive", macro=macro)
        if not self._ema_alignment_allows(Direction.LONG):
            return self._reject(bar, Direction.LONG, "ema9_not_above_ema21", macro=macro)
        if not self._ema_cross_recent(Direction.LONG):
            return self._reject(bar, Direction.LONG, "no_recent_bullish_ema_cross", macro=macro)
        counts = self._recent_vwap_close_counts()
        if counts["above"] < max(int(self.cfg.vwap_trend_start_required_closes_above_below_vwap), 1):
            return self._reject(bar, Direction.LONG, "not_enough_recent_closes_above_vwap", macro=macro)
        structure = self._recent_structure()
        if not structure["higher_high_or_low"]:
            return self._reject(bar, Direction.LONG, "no_recent_higher_high_or_low", macro=macro)
        pullback = self._detect_start_pullback(Direction.LONG)
        if not pullback["pullback_detected"]:
            return self._reject(bar, Direction.LONG, "no_start_pullback", pullback, macro=macro)
        body = self._body_stats(bar, Direction.LONG)
        if body is None:
            return self._reject(bar, Direction.LONG, "zero_range_candle", pullback, macro=macro)
        body_ratio, close_location = body
        if bar.close <= bar.open:
            return self._reject(bar, Direction.LONG, "candle_not_bullish", pullback, macro=macro)
        if body_ratio < self.cfg.vwap_trend_start_min_body_ratio:
            return self._reject(bar, Direction.LONG, "body_ratio_too_small", pullback, macro=macro)
        if close_location < self.cfg.vwap_trend_start_min_close_location:
            return self._reject(bar, Direction.LONG, "close_location_too_weak", pullback, macro=macro)
        if not self._continuation_close_allows(Direction.LONG, bar):
            return self._reject(bar, Direction.LONG, "no_ema9_or_prior_high_reclaim", pullback, macro=macro)
        return self._build_start_signal(
            Direction.LONG, bar, pullback, body_ratio, close_location,
            bias_ema_5m, structure, macro,
        )

    def _maybe_start_short(
        self,
        bar: Bar,
        vwap: Optional[float],
        bias_ema_5m: Optional[float],
        macro: Optional[MacroTrendResult],
    ) -> Optional[FireSignal]:
        if self.short_cooldown_until is not None and bar.ts < self.short_cooldown_until:
            return self._reject(bar, Direction.SHORT, "short_cooldown", macro=macro)
        if vwap is None or self.fast_ema.value is None or self.slow_ema.value is None:
            return self._reject(bar, Direction.SHORT, "indicators_not_ready", macro=macro)
        if bar.close >= vwap:
            return self._reject(bar, Direction.SHORT, "close_not_below_vwap", macro=macro)
        if not self._vwap_slope_allows(Direction.SHORT):
            return self._reject(bar, Direction.SHORT, "vwap_slope_not_negative", macro=macro)
        if not self._ema_alignment_allows(Direction.SHORT):
            return self._reject(bar, Direction.SHORT, "ema9_not_below_ema21", macro=macro)
        if not self._ema_cross_recent(Direction.SHORT):
            return self._reject(bar, Direction.SHORT, "no_recent_bearish_ema_cross", macro=macro)
        counts = self._recent_vwap_close_counts()
        if counts["below"] < max(int(self.cfg.vwap_trend_start_required_closes_above_below_vwap), 1):
            return self._reject(bar, Direction.SHORT, "not_enough_recent_closes_below_vwap", macro=macro)
        structure = self._recent_structure()
        if not structure["lower_low_or_high"]:
            return self._reject(bar, Direction.SHORT, "no_recent_lower_low_or_high", macro=macro)
        pullback = self._detect_start_pullback(Direction.SHORT)
        if not pullback["pullback_detected"]:
            return self._reject(bar, Direction.SHORT, "no_start_pullback", pullback, macro=macro)
        body = self._body_stats(bar, Direction.SHORT)
        if body is None:
            return self._reject(bar, Direction.SHORT, "zero_range_candle", pullback, macro=macro)
        body_ratio, close_location = body
        if bar.close >= bar.open:
            return self._reject(bar, Direction.SHORT, "candle_not_bearish", pullback, macro=macro)
        if body_ratio < self.cfg.vwap_trend_start_min_body_ratio:
            return self._reject(bar, Direction.SHORT, "body_ratio_too_small", pullback, macro=macro)
        if close_location < self.cfg.vwap_trend_start_min_close_location:
            return self._reject(bar, Direction.SHORT, "close_location_too_weak", pullback, macro=macro)
        if not self._continuation_close_allows(Direction.SHORT, bar):
            return self._reject(bar, Direction.SHORT, "no_ema9_or_prior_low_reject", pullback, macro=macro)
        return self._build_start_signal(
            Direction.SHORT, bar, pullback, body_ratio, close_location,
            bias_ema_5m, structure, macro,
        )

    def _soft_macro_reject_reason(
        self,
        direction: Direction,
        macro: Optional[MacroTrendResult],
    ) -> Optional[str]:
        if macro is None:
            return "macro_trend_unavailable"
        score = float(macro.score or 0.0)
        min_score = max(float(self.cfg.vwap_trend_start_min_macro_score), 0.0)
        if direction == Direction.LONG:
            if macro.trend == MacroTrendDetector.BEAR:
                return f"macro_bear:{macro.trend}"
            if score < min_score:
                return f"macro_score_too_low:{score:.1f}<{min_score:.1f}"
            if self.cfg.vwap_trend_start_require_5m_vwap_side:
                close_5m = (macro.debug or {}).get("close_5m")
                vwap_5m = (macro.debug or {}).get("vwap_5m")
                if close_5m is not None and vwap_5m is not None and close_5m <= vwap_5m:
                    return "5m_close_not_above_vwap"
            return None
        if macro.trend == MacroTrendDetector.BULL:
            return f"macro_bull:{macro.trend}"
        if score > -min_score:
            return f"macro_score_too_high:{score:.1f}>-{min_score:.1f}"
        if self.cfg.vwap_trend_start_require_5m_vwap_side:
            close_5m = (macro.debug or {}).get("close_5m")
            vwap_5m = (macro.debug or {}).get("vwap_5m")
            if close_5m is not None and vwap_5m is not None and close_5m >= vwap_5m:
                return "5m_close_not_below_vwap"
        return None

    def _ema_alignment_allows(self, direction: Direction) -> bool:
        fast = self.fast_ema.value
        slow = self.slow_ema.value
        if fast is None or slow is None:
            return False
        min_sep = max(float(self.cfg.vwap_trend_start_min_ema_separation_points), 0.0)
        if abs(fast - slow) < min_sep:
            return False
        return fast > slow if direction == Direction.LONG else fast < slow

    def _ema_cross_recent(self, direction: Direction) -> bool:
        lookback = max(int(self.cfg.vwap_trend_start_cross_lookback_bars), 1)
        fasts = list(self._fast_history)[-(lookback + 1):]
        slows = list(self._slow_history)[-(lookback + 1):]
        pairs = [
            (f, s)
            for f, s in zip(fasts, slows)
            if f is not None and s is not None
        ]
        if len(pairs) < 2:
            return False
        for (prev_f, prev_s), (cur_f, cur_s) in zip(pairs, pairs[1:]):
            if direction == Direction.LONG and prev_f <= prev_s and cur_f > cur_s:
                return True
            if direction == Direction.SHORT and prev_f >= prev_s and cur_f < cur_s:
                return True
        return False

    def _vwap_slope_points(self) -> Optional[float]:
        lookback = max(int(self.cfg.vwap_trend_start_vwap_slope_lookback_bars), 1)
        values = [v for v in self._vwap_history if v is not None]
        if len(values) <= lookback:
            return None
        return values[-1] - values[-(lookback + 1)]

    def _vwap_slope_allows(self, direction: Direction) -> bool:
        slope = self._vwap_slope_points()
        if slope is None:
            return False
        threshold = float(self.cfg.vwap_trend_start_min_vwap_slope_points)
        if direction == Direction.LONG:
            return slope >= threshold
        return slope <= -threshold

    def _recent_vwap_close_counts(self) -> dict[str, int]:
        lookback = max(int(self.cfg.vwap_trend_start_closes_lookback), 1)
        bars = list(self._bars)[-lookback:]
        vwaps = list(self._vwap_history)[-lookback:]
        above = 0
        below = 0
        for bar, vwap in zip(bars, vwaps):
            if vwap is None:
                continue
            if bar.close > vwap:
                above += 1
            elif bar.close < vwap:
                below += 1
        return {"above": above, "below": below}

    def _recent_structure(self) -> dict[str, Any]:
        lookback = max(int(self.cfg.vwap_trend_start_structure_lookback_bars), 2)
        bars = list(self._bars)[-lookback:]
        empty = {
            "higher_high": False,
            "higher_low": False,
            "lower_low": False,
            "lower_high": False,
            "higher_high_or_low": False,
            "lower_low_or_high": False,
            "recent_higher_high_detected": False,
            "recent_lower_low_detected": False,
            "held_prior_range_low": False,
            "held_prior_range_high": False,
            "bullish_range_hold": False,
            "bearish_range_hold": False,
            "bullish_structure": False,
            "bearish_structure": False,
            "structure_mode": "neutral",
            "structure_side": "neutral",
            "structure_lookback_bars": lookback,
            "structure_prior_high": None,
            "structure_prior_low": None,
            "structure_prior_midpoint": None,
            "latest_high": None,
            "latest_low": None,
            "latest_close": None,
        }
        if len(bars) < 2:
            return empty
        prior_bars = bars[:-1]
        cur = bars[-1]
        prior_high = max(b.high for b in prior_bars)
        prior_low = min(b.low for b in prior_bars)
        prior_midpoint = (prior_high + prior_low) / 2.0
        higher_high = cur.high > prior_high
        lower_low = cur.low < prior_low
        held_prior_range_low = cur.low > prior_low
        held_prior_range_high = cur.high < prior_high
        recent_higher_high = self._recent_higher_high_detected(bars)
        recent_lower_low = self._recent_lower_low_detected(bars)
        fast = self.fast_ema.value
        bullish_range_hold = (
            held_prior_range_low
            and cur.close > prior_midpoint
            and fast is not None
            and cur.close > fast
        )
        bearish_range_hold = (
            held_prior_range_high
            and cur.close < prior_midpoint
            and fast is not None
            and cur.close < fast
        )
        bullish_structure = recent_higher_high or bullish_range_hold
        bearish_structure = recent_lower_low or bearish_range_hold
        if bullish_structure and bearish_structure:
            structure_side = "mixed"
        elif bullish_structure:
            structure_side = "bullish"
        elif bearish_structure:
            structure_side = "bearish"
        else:
            structure_side = "neutral"
        if higher_high or lower_low or recent_higher_high or recent_lower_low:
            structure_mode = "breakout"
        elif bullish_range_hold or bearish_range_hold:
            structure_mode = "range_hold"
        else:
            structure_mode = "neutral"
        return {
            "higher_high": higher_high,
            "higher_low": held_prior_range_low,
            "lower_low": lower_low,
            "lower_high": held_prior_range_high,
            "higher_high_or_low": bullish_structure,
            "lower_low_or_high": bearish_structure,
            "recent_higher_high_detected": recent_higher_high,
            "recent_lower_low_detected": recent_lower_low,
            "held_prior_range_low": held_prior_range_low,
            "held_prior_range_high": held_prior_range_high,
            "bullish_range_hold": bullish_range_hold,
            "bearish_range_hold": bearish_range_hold,
            "bullish_structure": bullish_structure,
            "bearish_structure": bearish_structure,
            "structure_mode": structure_mode,
            "structure_side": structure_side,
            "structure_lookback_bars": lookback,
            "structure_prior_high": prior_high,
            "structure_prior_low": prior_low,
            "structure_prior_midpoint": prior_midpoint,
            "latest_high": cur.high,
            "latest_low": cur.low,
            "latest_close": cur.close,
        }

    def _detect_start_pullback(self, direction: Direction) -> dict[str, Any]:
        lookback = max(int(self.cfg.vwap_trend_start_pullback_lookback_bars), 1)
        bars = list(self._bars)[:-1][-lookback:]
        vwaps = list(self._vwap_history)[:-1][-lookback:]
        fasts = list(self._fast_history)[:-1][-lookback:]
        slows = list(self._slow_history)[:-1][-lookback:]
        uppers = list(self._upper_history)[:-1][-lookback:]
        lowers = list(self._lower_history)[:-1][-lookback:]
        tolerance = max(float(self.cfg.vwap_trend_start_pullback_tolerance_points), 0.0)
        max_break = max(float(self.cfg.vwap_trend_start_max_break_beyond_vwap_points), 0.0)
        touched_ema9 = False
        touched_ema21 = False
        touched_upper_band = False
        touched_lower_band = False
        invalid_break = False
        pullback_lows: List[float] = []
        pullback_highs: List[float] = []
        support_levels: List[float] = []
        resistance_levels: List[float] = []
        for bar, vwap, fast, slow, upper, lower in zip(bars, vwaps, fasts, slows, uppers, lowers):
            pullback_bar = False
            if direction == Direction.LONG:
                if fast is not None and bar.low <= fast + tolerance:
                    touched_ema9 = True
                    pullback_bar = True
                    support_levels.append(fast)
                if slow is not None and bar.low <= slow + tolerance:
                    touched_ema21 = True
                    pullback_bar = True
                    support_levels.append(slow)
                    invalid_break = invalid_break or bar.close < slow - max_break
                if upper is not None and bar.low <= upper + tolerance:
                    touched_upper_band = True
                    pullback_bar = True
                    support_levels.append(upper)
                if vwap is not None:
                    invalid_break = invalid_break or bar.close < vwap - max_break
            else:
                if fast is not None and bar.high >= fast - tolerance:
                    touched_ema9 = True
                    pullback_bar = True
                    resistance_levels.append(fast)
                if slow is not None and bar.high >= slow - tolerance:
                    touched_ema21 = True
                    pullback_bar = True
                    resistance_levels.append(slow)
                    invalid_break = invalid_break or bar.close > slow + max_break
                if lower is not None and bar.high >= lower - tolerance:
                    touched_lower_band = True
                    pullback_bar = True
                    resistance_levels.append(lower)
                if vwap is not None:
                    invalid_break = invalid_break or bar.close > vwap + max_break
            if pullback_bar:
                pullback_lows.append(bar.low)
                pullback_highs.append(bar.high)
        pullback_detected = (
            (touched_ema9 or touched_ema21 or touched_upper_band or touched_lower_band)
            and not invalid_break
        )
        support_stop = max(support_levels) if support_levels else None
        resistance_stop = min(resistance_levels) if resistance_levels else None
        return {
            "pullback_detected": pullback_detected,
            "touched_vwap": False,
            "touched_ema9": touched_ema9,
            "touched_ema21": touched_ema21,
            "touched_upper_band": touched_upper_band,
            "touched_lower_band": touched_lower_band,
            "near_vwap": False,
            "near_ema21": touched_ema21,
            "invalid_break": invalid_break,
            "swing_low": min(pullback_lows) if pullback_lows else None,
            "swing_high": max(pullback_highs) if pullback_highs else None,
            "support_stop": support_stop,
            "resistance_stop": resistance_stop,
        }

    def _continuation_close_allows(self, direction: Direction, bar: Bar) -> bool:
        prior = list(self._bars)[-2] if len(self._bars) >= 2 else None
        buffer = max(float(self.cfg.vwap_trend_start_reclaim_buffer_points), 0.0)
        fast = self.fast_ema.value
        if direction == Direction.LONG:
            above_fast = fast is not None and bar.close >= fast + buffer
            above_prior = prior is not None and bar.close >= prior.high + buffer
            return above_fast or above_prior
        below_fast = fast is not None and bar.close <= fast - buffer
        below_prior = prior is not None and bar.close <= prior.low - buffer
        return below_fast or below_prior

    def _build_start_signal(
        self,
        direction: Direction,
        bar: Bar,
        pullback: dict[str, Any],
        body_ratio: float,
        close_location: float,
        bias_ema_5m: Optional[float],
        structure: dict[str, Any],
        macro: Optional[MacroTrendResult],
    ) -> Optional[FireSignal]:
        stop_buffer = self._dynamic_stop_buffer()
        if direction == Direction.LONG:
            raw_stop = (
                float(pullback["support_stop"])
                if self.cfg.vwap_trend_start_use_support_stop and pullback.get("support_stop") is not None
                else min(bar.low, float(pullback.get("swing_low") or bar.low))
            )
            stop = raw_stop - stop_buffer
            risk = bar.close - stop
            target1 = bar.close + risk * self.cfg.vwap_trend_start_target1_r_mult
            target2 = bar.close + risk * self.cfg.vwap_trend_start_target2_r_mult
        else:
            raw_stop = (
                float(pullback["resistance_stop"])
                if self.cfg.vwap_trend_start_use_support_stop and pullback.get("resistance_stop") is not None
                else max(bar.high, float(pullback.get("swing_high") or bar.high))
            )
            stop = raw_stop + stop_buffer
            risk = stop - bar.close
            target1 = bar.close - risk * self.cfg.vwap_trend_start_target1_r_mult
            target2 = bar.close - risk * self.cfg.vwap_trend_start_target2_r_mult
        target1_source = "r_multiple"
        target2_source = "r_multiple"

        reject = self._stop_reject_reason(risk)
        if reject is not None:
            return self._reject(bar, direction, reject, pullback, macro=macro)

        if bool(self.cfg.vwap_trend_start_use_band_target):
            if direction == Direction.LONG and self.upper is not None and self.upper > bar.close:
                if self.upper < target2:
                    target2 = max(self.upper, target1)
                    target2_source = "upper_band"
            elif direction == Direction.SHORT and self.lower is not None and self.lower < bar.close:
                if self.lower > target2:
                    target2 = min(self.lower, target1)
                    target2_source = "lower_band"
        pullback = {
            **pullback,
            "target1_source": target1_source,
            "target2_source": target2_source,
        }

        score, score_breakdown = self._score(
            direction, pullback, structure, body_ratio, close_location, risk, macro
        )
        debug = self._debug_payload(
            pullback,
            structure,
            body_ratio,
            close_location,
            stop,
            risk,
            target1,
            target2,
            None,
            macro,
        )
        sig = FireSignal(
            ts=bar.ts,
            direction=direction,
            trigger_price=bar.close,
            impulse_low=raw_stop if direction == Direction.LONG else min(bar.low, self.vwap_tracker.value or bar.low),
            impulse_high=raw_stop if direction == Direction.SHORT else max(bar.high, self.vwap_tracker.value or bar.high),
            pullback_extreme=raw_stop,
            vwap=self.vwap_tracker.value,
            bias_ema_5m=bias_ema_5m,
            reason=self._reason(direction, pullback, risk, macro),
            strategy=self.strategy_name,
            atr_1m=self.atr_1m,
            score=score,
            score_breakdown=score_breakdown,
            debug=debug,
            target1_r_mult=self.cfg.vwap_trend_start_target1_r_mult,
            target2_r_mult=self.cfg.vwap_trend_start_target2_r_mult,
            max_hold_seconds=self.cfg.vwap_trend_start_max_hold_seconds,
            fail_fast_seconds=self.cfg.vwap_trend_start_fail_fast_seconds,
            fail_fast_min_r=self.cfg.vwap_trend_start_fail_fast_min_r,
            stop_buffer_points=stop_buffer,
            stop_buffer_atr_mult=0.0,
            min_stop_distance_points=self.cfg.vwap_trend_start_min_stop_distance_points,
            max_stop_distance_points=self.cfg.vwap_trend_start_max_stop_distance_points,
            entry_underlying_price=bar.close,
            stop_underlying_price=stop,
            target1_underlying_price=target1,
            target2_underlying_price=target2,
        )
        if direction == Direction.LONG:
            self.long_cooldown_until = bar.ts + timedelta(seconds=self.cfg.fire_cooldown_s)
        else:
            self.short_cooldown_until = bar.ts + timedelta(seconds=self.cfg.fire_cooldown_s)
        log.info(
            "vwap_trend_start accepted side=%s score=%.2f macro=%s macro_score=%s "
            "vwap=%.2f upper=%s lower=%s ema9=%s ema21=%s stop_distance=%.2f",
            direction.value,
            score,
            macro.trend if macro is not None else None,
            macro.score if macro is not None else None,
            self.vwap_tracker.value or 0.0,
            self.upper,
            self.lower,
            self.fast_ema.value,
            self.slow_ema.value,
            risk,
        )
        return sig

    def _dynamic_stop_buffer(self) -> float:
        base = max(float(self.cfg.vwap_trend_start_stop_buffer_points), 0.0)
        atr_mult = max(float(self.cfg.vwap_trend_start_stop_buffer_atr_mult), 0.0)
        if self.atr_1m is None or self.atr_1m <= 0 or atr_mult <= 0:
            return base
        return max(base, self.atr_1m * atr_mult)

    def _stop_reject_reason(self, risk: float) -> Optional[str]:
        if risk <= 0:
            return f"invalid_stop_distance:{risk:.2f}"
        min_r = max(float(self.cfg.vwap_trend_start_min_stop_distance_points), 0.0)
        max_r = max(float(self.cfg.vwap_trend_start_max_stop_distance_points), 0.0)
        if min_r > 0 and risk < min_r:
            return f"stop_distance_too_small:{risk:.2f}<{min_r:.2f}"
        if max_r > 0 and risk > max_r:
            return f"stop_distance_too_large:{risk:.2f}>{max_r:.2f}"
        return None

    def _score(
        self,
        direction: Direction,
        pullback: dict[str, Any],
        structure: dict[str, Any],
        body_ratio: float,
        close_location: float,
        risk: float,
        macro: Optional[MacroTrendResult],
    ) -> tuple[float, dict[str, float]]:
        min_score = max(float(self.cfg.vwap_trend_start_min_macro_score), 1.0)
        macro_score = abs(float(macro.score or 0.0)) if macro is not None else 0.0
        slope = abs(float(self._vwap_slope_points() or 0.0))
        ema_sep = float(self._ema_separation() or 0.0)
        min_sep = max(float(self.cfg.vwap_trend_start_min_ema_separation_points), 0.0)
        breakdown = {
            "macro_lean": min(macro_score / min_score, 2.0),
            "fresh_ema_cross": 1.0,
            "vwap_slope": 1.0 if slope > 0 else 0.0,
            "ema_separation": 1.0 if min_sep <= 0 or ema_sep >= min_sep * 1.5 else 0.5,
            "body": 1.0 if body_ratio >= self.cfg.vwap_trend_start_min_body_ratio + 0.15 else 0.0,
            "close_location": 1.0 if close_location >= self.cfg.vwap_trend_start_min_close_location + 0.15 else 0.0,
            "pullback_quality": 1.0 if (
                pullback.get("touched_upper_band")
                or pullback.get("touched_lower_band")
                or pullback.get("touched_ema21")
            ) else 0.5,
            "structure_quality": 1.0 if (
                structure.get("higher_high_or_low")
                if direction == Direction.LONG
                else structure.get("lower_low_or_high")
            ) else 0.0,
            "risk_quality": 1.0 if risk <= self.cfg.vwap_trend_start_max_stop_distance_points * 0.75 else 0.0,
        }
        return sum(breakdown.values()), breakdown

    def _debug_payload(
        self,
        pullback: dict[str, Any],
        structure: dict[str, Any],
        body_ratio: float,
        close_location: float,
        stop: float,
        risk: float,
        target1: float,
        target2: float,
        rejection_reason: Optional[str],
        macro: Optional[MacroTrendResult],
    ) -> dict[str, Any]:
        payload = super()._debug_payload(
            pullback,
            structure,
            body_ratio,
            close_location,
            stop,
            risk,
            target1,
            target2,
            rejection_reason,
            macro,
        )
        payload.update({
            "kind": self.strategy_name,
            "upper": self.upper,
            "lower": self.lower,
            "stdev": self.stdev,
            "fresh_ema_cross": True,
            "touched_upper_band": pullback.get("touched_upper_band"),
            "touched_lower_band": pullback.get("touched_lower_band"),
            "support_stop": pullback.get("support_stop"),
            "resistance_stop": pullback.get("resistance_stop"),
            "target1_source": pullback.get("target1_source"),
            "target2_source": pullback.get("target2_source"),
            "min_macro_score": self.cfg.vwap_trend_start_min_macro_score,
            "rejection_reason": rejection_reason,
        })
        return payload

    def _reason(
        self,
        direction: Direction,
        pullback: dict[str, Any],
        risk: float,
        macro: Optional[MacroTrendResult],
    ) -> str:
        side = "LONG" if direction == Direction.LONG else "SHORT"
        touch_bits = [
            name for name, key in (
                ("EMA9", "touched_ema9"),
                ("EMA21", "touched_ema21"),
                ("upper band", "touched_upper_band"),
                ("lower band", "touched_lower_band"),
            )
            if pullback.get(key)
        ]
        touched = "/".join(touch_bits) if touch_bits else "support"
        macro_text = (
            f"{macro.trend} score {macro.score:.1f}"
            if macro is not None else "macro unavailable"
        )
        return (
            f"VWAP/EMA trend-start {side}: {macro_text}, fresh 1m EMA cross, "
            f"pullback held {touched}, confirmation @ {self._bars[-1].close:.2f}, R={risk:.2f}"
        )

    def _reject(
        self,
        bar: Bar,
        direction: Optional[Direction],
        reason: str,
        pullback: Optional[dict[str, Any]] = None,
        *,
        macro: Optional[MacroTrendResult] = None,
    ) -> None:
        payload = {
            "ts": bar.ts.isoformat(),
            "strategy": self.strategy_name,
            "side": direction.value if direction else None,
            "accepted": False,
            "rejection_reason": reason,
            "vwap": self.vwap_tracker.value,
            "upper": self.upper,
            "lower": self.lower,
            "vwap_slope": self._vwap_slope_points(),
            "vwap_1m": self.vwap_tracker.value,
            "atr_1m": self.atr_1m,
            "ema9": self.fast_ema.value,
            "ema21": self.slow_ema.value,
            "ema_separation": self._ema_separation(),
            "ema9_1m": self.fast_ema.value,
            "ema21_1m": self.slow_ema.value,
            "macro_trend": macro.trend if macro is not None else None,
            "macro_trend_score": macro.score if macro is not None else None,
            "macro_debug": macro.debug if macro is not None else None,
        }
        if pullback:
            payload.update({
                "pullback_detected": pullback.get("pullback_detected"),
                "touched_ema9": pullback.get("touched_ema9"),
                "touched_ema21": pullback.get("touched_ema21"),
                "touched_upper_band": pullback.get("touched_upper_band"),
                "touched_lower_band": pullback.get("touched_lower_band"),
                "invalid_pullback_break": pullback.get("invalid_break"),
                "support_stop": pullback.get("support_stop"),
                "resistance_stop": pullback.get("resistance_stop"),
            })
        self.last_rejection = payload
        log.debug("vwap_trend_start rejected: %s", payload)
        return None


class SignalEngine:
    """Drive long+short state machines from streamed bars.

    Wire it in by calling :meth:`on_bar_5s` from a SpyFeed 5s callback
    and :meth:`on_bar_5m` from the 5m rollup callback. Subscribe to
    fires via :meth:`on_fire`.
    """

    def __init__(self, cfg: SignalConfig) -> None:
        self.cfg = cfg
        self.long = _DirectionMachine(Direction.LONG, cfg)
        self.short = _DirectionMachine(Direction.SHORT, cfg)
        self.bias_ema = EMA(cfg.bias_ema_period)
        self.structure = FiveMinuteStructure(
            lookback_bars=cfg.structure_lookback_bars,
            break_buffer_pct=cfg.structure_break_buffer_pct,
            valid_bars=cfg.structure_valid_bars,
        )
        self.breakout_retest = BreakoutRetestStrategy(cfg)
        self.vwap_reclaim = VwapReclaimStrategy(cfg)
        self.vwap_gain = VwapGainStrategy(cfg)
        self.vwap_loss = VwapLossStrategy(cfg)
        self.vwap_band_reversal = VwapBandReversalStrategy(cfg)
        self.macro_trend = MacroTrendDetector(cfg)
        self.vwap_trend_continuation = VwapEmaTrendContinuationStrategy(cfg)
        self.vwap_trend_start = VwapEmaTrendStartStrategy(cfg)
        self.big_candle = BigCandleBreakStrategy(cfg)

        # Rolling window of the last N 5s closes/lows/highs sized to the
        # impulse-detection lookback.
        n = max(cfg.impulse_lookback_bars + 1, 1)
        self._closes: Deque[float] = deque(maxlen=n)
        self._lows: Deque[float] = deque(maxlen=n)
        self._highs: Deque[float] = deque(maxlen=n)

        self._on_fire: List[Callable[[FireSignal], None]] = []

        # Hook for the engine module to override (e.g. RTH gate, risk caps).
        # Returns True to allow processing this bar, False to skip.
        self.bar_gate: Optional[Callable[[Bar], bool]] = None

    # ------------------------------------------------------------------ #
    # subscriptions
    # ------------------------------------------------------------------ #
    def on_fire(
        self, cb: Callable[[FireSignal], None]
    ) -> Callable[[FireSignal], None]:
        self._on_fire.append(cb)
        return cb

    def set_strategy_enabled(self, strategy: str, enabled: bool) -> None:
        attr_by_strategy = {
            "impulse_pullback": "impulse_pullback_enabled",
            "big_candle": "big_candle_enabled",
            "breakout_retest": "breakout_retest_enabled",
            "vwap_reclaim": "vwap_reclaim_enabled",
            "vwap_gain": "vwap_gain_enabled",
            "vwap_loss": "vwap_loss_enabled",
            "vwap_band_reversal": "vwap_band_reversal_enabled",
            "vwap_ema_trend_continuation": "vwap_trend_continuation_enabled",
            "vwap_trend_continuation": "vwap_trend_continuation_enabled",
            "vwap_trend_start": "vwap_trend_start_enabled",
        }
        attr = attr_by_strategy.get(strategy)
        if attr is None:
            raise ValueError(f"unknown scalper strategy: {strategy}")
        setattr(self.cfg, attr, bool(enabled))

        if enabled:
            return
        if strategy == "impulse_pullback":
            self.long.reset()
            self.short.reset()
        elif strategy == "big_candle":
            self.big_candle.reset()
        elif strategy == "breakout_retest":
            self.breakout_retest.reset()
        elif strategy == "vwap_reclaim":
            self.vwap_reclaim.reset()
        elif strategy == "vwap_gain":
            self.vwap_gain.reset()
        elif strategy == "vwap_loss":
            self.vwap_loss.reset()
        elif strategy == "vwap_band_reversal":
            self.vwap_band_reversal.reset()
        elif strategy in ("vwap_ema_trend_continuation", "vwap_trend_continuation"):
            self.vwap_trend_continuation.reset()
        elif strategy == "vwap_trend_start":
            self.vwap_trend_start.reset()

    # ------------------------------------------------------------------ #
    # bar callbacks (wire from SpyFeed)
    # ------------------------------------------------------------------ #
    def on_bar_5s(self, bar: Bar, vwap: Optional[float]) -> None:
        if self.bar_gate is not None and not self.bar_gate(bar):
            # Reset both machines when we leave the eval window so we
            # don't carry stale legs across e.g. the RTH boundary.
            self._closes.clear()
            self._lows.clear()
            self._highs.clear()
            self.long.reset()
            self.short.reset()
            self.breakout_retest.reset()
            self.vwap_reclaim.reset()
            self.vwap_gain.reset()
            self.vwap_loss.reset()
            self.big_candle.reset()
            return

        self._closes.append(bar.close)
        self._lows.append(bar.low)
        self._highs.append(bar.high)

        bias = self.bias_ema.value
        structure = self.structure if self.cfg.structure_filter_enabled else None

        # We need the close from `impulse_lookback_bars` bars ago as the
        # leg reference. The current bar is _closes[-1], so the ref is at
        # -(lookback+1). If we don't have that much history yet, ref is
        # None and the impulse-detection block in _DirectionMachine skips.
        ref_close: Optional[float] = None
        if len(self._closes) >= self.cfg.impulse_lookback_bars + 1:
            ref_close = self._closes[-(self.cfg.impulse_lookback_bars + 1)]
        recent_lows = list(self._lows)[-self.cfg.impulse_lookback_bars :]
        recent_highs = list(self._highs)[-self.cfg.impulse_lookback_bars :]

        raw_signals: List[FireSignal] = []
        if self.cfg.impulse_pullback_enabled:
            for machine in (self.long, self.short):
                sig = machine.on_bar(
                    bar,
                    ref_close,
                    recent_lows,
                    recent_highs,
                    vwap,
                    bias,
                    structure,
                )
                if sig is not None:
                    raw_signals.append(sig)

        raw_signals.extend(
            self.big_candle.on_bar_5s(bar, vwap, bias, structure)
        )
        raw_signals.extend(
            self.breakout_retest.on_bar_5s(bar, vwap, bias, self.structure)
        )
        raw_signals.extend(
            self.vwap_gain.on_bar_5s(bar, vwap, bias, structure)
        )
        raw_signals.extend(
            self.vwap_loss.on_bar_5s(bar, vwap, bias, structure)
        )
        raw_signals.extend(
            self.vwap_reclaim.on_bar_5s(bar, vwap, bias, self.structure)
        )

        priority = {
            "big_candle": 0,
            "breakout_retest": 1,
            "vwap_gain": 2,
            "vwap_loss": 2,
            "vwap_band_reversal": 2,
            "vwap_trend_continuation": 2,
            "vwap_ema_trend_continuation": 2,
            "vwap_reclaim": 3,
            "impulse_pullback": 4,
        }
        signals: List[FireSignal] = []
        seen_directions = set()
        for sig in sorted(raw_signals, key=lambda s: priority.get(s.strategy, 99)):
            if sig.direction in seen_directions:
                continue
            signals.append(sig)
            seen_directions.add(sig.direction)

        for sig in signals:
            for cb in self._on_fire:
                try:
                    cb(sig)
                except Exception:  # noqa: BLE001
                    log.exception("on_fire callback failed")

    def on_bar_1m(self, bar: Bar) -> None:
        emit = self.bar_gate is None or self.bar_gate(bar)
        strategy1 = self.vwap_band_reversal.on_bar_1m(
            bar,
            self.bias_ema.value,
            self.structure if self.cfg.structure_filter_enabled else None,
            emit=emit,
        )
        strategy2 = self.vwap_trend_continuation.on_bar_1m(
            bar,
            macro=self.macro_trend.last_result,
            bias_ema_5m=self.bias_ema.value,
            emit=emit,
        )
        strategy3 = self.vwap_trend_start.on_bar_1m(
            bar,
            macro=self.macro_trend.last_result,
            bias_ema_5m=self.bias_ema.value,
            emit=emit,
        )
        for sig in self._resolve_1m_modules(strategy1, strategy2, strategy3):
            for cb in self._on_fire:
                try:
                    cb(sig)
                except Exception:  # noqa: BLE001
                    log.exception("on_fire callback failed")

    def seed_vwap_band_1m(self, bar: Bar) -> None:
        self.vwap_band_reversal.seed_bar_1m(bar)
        self.vwap_trend_continuation.seed_bar_1m(bar)
        self.vwap_trend_start.seed_bar_1m(bar)

    def reseed_1m_history(self, bars: List[Bar]) -> None:
        self.vwap_band_reversal.reset(keep_cooldowns=True)
        self.vwap_trend_continuation.reset(keep_cooldowns=True)
        self.vwap_trend_start.reset(keep_cooldowns=True)
        for bar in sorted(bars, key=lambda b: b.ts):
            self.seed_vwap_band_1m(bar)

    def on_bar_5m(self, bar: Bar) -> None:
        self.bias_ema.update(bar.close)
        self.structure.update(bar)
        self.macro_trend.on_bar_5m(bar)

    def on_bar_15m(self, bar: Bar) -> None:
        self.macro_trend.on_bar_15m(bar)

    def _resolve_1m_modules(
        self,
        strategy1: List[FireSignal],
        strategy2: List[FireSignal],
        strategy3: Optional[List[FireSignal]] = None,
    ) -> List[FireSignal]:
        signals = list(strategy1) + list(strategy2) + list(strategy3 or [])
        if not signals:
            return []
        directions = {sig.direction for sig in signals}
        if len(directions) > 1:
            log.info(
                "conflicting_modules: %s",
                [
                    {
                        "strategy": sig.strategy,
                        "direction": sig.direction.value,
                        "score": sig.score,
                    }
                    for sig in signals
                ],
            )
            return []
        if len(signals) == 1:
            return signals
        chosen = max(signals, key=self._regime_adjusted_score)
        log.info(
            "same_direction_modules: chose %s score=%s adjusted=%s from %s",
            chosen.strategy,
            chosen.score,
            self._regime_adjusted_score(chosen),
            [
                (sig.strategy, sig.score, self._regime_adjusted_score(sig))
                for sig in signals
            ],
        )
        return [chosen]

    def _regime_adjusted_score(self, sig: FireSignal) -> float:
        score = float(sig.score or 0.0)
        macro = self.macro_trend.last_result
        trend = macro.trend if macro is not None else MacroTrendDetector.NEUTRAL
        if trend == MacroTrendDetector.NEUTRAL:
            if sig.strategy == "vwap_band_reversal":
                return score + 0.5
            if sig.strategy == "vwap_trend_continuation":
                return score - 0.5
            if sig.strategy == "vwap_trend_start":
                return score + 0.25
            return score
        aligned = (
            trend == MacroTrendDetector.BULL and sig.direction == Direction.LONG
        ) or (
            trend == MacroTrendDetector.BEAR and sig.direction == Direction.SHORT
        )
        if sig.strategy == "vwap_trend_continuation" and aligned:
            return score + 1.0
        if sig.strategy == "vwap_trend_start" and aligned:
            return score + 0.5
        if sig.strategy == "vwap_band_reversal" and not aligned:
            return score - 1.0
        return score

    # ------------------------------------------------------------------ #
    # observability
    # ------------------------------------------------------------------ #
    def state_summary(self) -> dict:
        return {
            "long": self.long.state.value,
            "short": self.short.state.value,
            "bias_ema_5m": self.bias_ema.value,
            "structure_5m": {
                "enabled": self.cfg.structure_filter_enabled,
                **self.structure.state_summary(),
            },
            "strategies": {
                "impulse_pullback": {
                    "enabled": self.cfg.impulse_pullback_enabled,
                    "long": self.long.state.value,
                    "short": self.short.state.value,
                },
                "big_candle": self.big_candle.state_summary(),
                "breakout_retest": self.breakout_retest.state_summary(),
                "vwap_gain": self.vwap_gain.state_summary(),
                "vwap_loss": self.vwap_loss.state_summary(),
                "vwap_band_reversal": self.vwap_band_reversal.state_summary(),
                "vwap_trend_continuation": self.vwap_trend_continuation.state_summary(),
                "vwap_trend_start": self.vwap_trend_start.state_summary(),
                "vwap_reclaim": self.vwap_reclaim.state_summary(),
            },
            "macro_trend": self.macro_trend.state_summary(),
            "long_cooldown_until": (
                self.long.cooldown_until.isoformat()
                if self.long.cooldown_until else None
            ),
            "short_cooldown_until": (
                self.short.cooldown_until.isoformat()
                if self.short.cooldown_until else None
            ),
        }
