"""SPY scalper orchestrator (PR2 — alerts only).

Glues :class:`SpyFeed` (PR1) to :class:`SignalEngine` and
:class:`RiskGate`, picks a near-the-money 0/1 DTE option at fire time,
and sends a Telegram alert. No order placement yet — that's PR3.

Lifecycle is owned by app.py's ``lifespan``:

    feed = SpyFeed(client, ...)
    await feed.start()

    engine = ScalperEngine(client, feed, cfg, telegram)
    await engine.start()
    ...
    await engine.stop()

The engine never raises into the event loop — every external call
(IBKR, Telegram) is wrapped in ``try/except`` so a transient failure
on one alert can't tear the strategy down.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, time as dtime, timedelta
from typing import Any, Deque, List, Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    from backports.zoneinfo import ZoneInfo  # type: ignore

from ib_async import Stock

from .feed import Bar, SpyFeed
from .risk import RiskConfig, RiskGate
from .signals import Direction, FireSignal, SignalConfig, SignalEngine

log = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
RTH_OPEN = dtime(9, 30)
RTH_CLOSE = dtime(16, 0)


def _fmt_opt_float(value: Any) -> str:
    if value is None:
        return "n/a"
    try:
        return f"{float(value):.4f}"
    except Exception:
        return str(value)


def _fib_label(pct: float) -> str:
    try:
        n = float(pct)
    except (TypeError, ValueError):
        return str(pct)
    if abs(n - round(n)) < 1e-9:
        return f"{int(round(n))}%"
    return f"{n:.1f}%"


def _aggregate_1h_from_5m(bars_5m: Any) -> List[Bar]:
    """Aggregate completed 5m bars into RTH-anchored 1h context bars.

    The scalper already maintains 5m bars, so the 1h fib source can be
    derived without opening another IBKR subscription. Buckets are
    anchored to 09:30 ET, so the first bar covers 09:30-10:30.
    """
    rows = sorted(list(bars_5m or []), key=lambda b: b.ts)
    if not rows:
        return []
    buckets: dict[tuple[Any, int], list[Bar]] = {}
    for bar in rows:
        try:
            ts = bar.ts.astimezone(ET) if bar.ts.tzinfo else bar.ts.replace(tzinfo=ET)
            marker = ts - timedelta(seconds=1)
            minutes = (
                marker.hour * 60 + marker.minute
                - (RTH_OPEN.hour * 60 + RTH_OPEN.minute)
            )
            if minutes < 0:
                continue
            bucket = int(minutes // 60)
            buckets.setdefault((marker.date(), bucket), []).append(bar)
        except Exception:  # noqa: BLE001
            continue

    out: list[Bar] = []
    for (day, bucket), chunk in sorted(buckets.items(), key=lambda item: item[0]):
        if len(chunk) < 2:
            continue
        chunk = sorted(chunk, key=lambda b: b.ts)
        bucket_end = datetime.combine(day, RTH_OPEN, tzinfo=ET) + timedelta(
            hours=bucket + 1
        )
        out.append(
            Bar(
                ts=bucket_end,
                open=float(chunk[0].open),
                high=max(float(b.high) for b in chunk),
                low=min(float(b.low) for b in chunk),
                close=float(chunk[-1].close),
                volume=sum(float(getattr(b, "volume", 0) or 0) for b in chunk),
                wap=None,
                count=sum(int(getattr(b, "count", 0) or 0) for b in chunk) or None,
            )
        )
    return out


# --------------------------------------------------------------------------- #
# Alert record (kept in-memory, also exposed via /api/scalper/alerts)
# --------------------------------------------------------------------------- #
@dataclass
class AlertRecord:
    ts: str               # ISO ET
    direction: str        # "LONG" / "SHORT"
    side: str             # "C" / "P"
    spy_price: float
    vwap: Optional[float]
    bias_ema_5m: Optional[float]
    impulse_low: float
    impulse_high: float
    pullback_extreme: float
    reason: str
    strategy: str = "impulse_pullback"
    # Option contract picked at fire time (None on snapshot failure).
    option: Optional[dict] = None
    option_error: Optional[str] = None
    delivered: bool = False
    delivery_error: Optional[str] = None
    # PR3 trade outcome — populated after the trader resolves the FIRE.
    # ``traded`` is True on a successful entry, False on a skip, None if
    # no trader is wired in.
    traded: Optional[bool] = None
    trade_skip_reason: Optional[str] = None
    score: Optional[float] = None
    debug: Optional[dict] = None


@dataclass
class ManualLimitOrder:
    """Chart-created manual SPY-underlying limit trigger.

    This is not an IBKR resting option order. It is an app-managed SPY
    trigger: when SPY touches ``entry_underlying_price`` the engine buys the
    selected near-ATM option and hands the chart SL/TP to the trader.
    """

    id: str
    created_ts: datetime
    right: str
    direction: Direction
    quantity: int
    entry_underlying_price: float
    underlying_stop: float
    underlying_target1: float
    strike_override: Optional[float] = None
    trail_sl: bool = False
    status: str = "PENDING"
    reason: Optional[str] = None
    trigger_ts: Optional[datetime] = None
    last_underlying: Optional[float] = None
    error: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "created_ts": self.created_ts.isoformat(),
            "right": self.right,
            "direction": self.direction.value,
            "quantity": self.quantity,
            "entry_underlying_price": self.entry_underlying_price,
            "underlying_stop": self.underlying_stop,
            "underlying_target1": self.underlying_target1,
            "strike_override": self.strike_override,
            "trail_sl": self.trail_sl,
            "status": self.status,
            "reason": self.reason,
            "trigger_ts": self.trigger_ts.isoformat() if self.trigger_ts else None,
            "last_underlying": self.last_underlying,
            "error": self.error,
        }


def _alert_from_dict(d: dict) -> "AlertRecord":
    """Build an ``AlertRecord`` from a JSON-decoded payload, ignoring
    fields the dataclass doesn't know about (forward-compat) and
    coercing common types as needed."""
    fields = {
        "ts": d.get("ts", ""),
        "direction": d.get("direction", ""),
        "side": d.get("side", ""),
        "spy_price": float(d.get("spy_price") or 0.0),
        "vwap": d.get("vwap"),
        "bias_ema_5m": d.get("bias_ema_5m"),
        "impulse_low": float(d.get("impulse_low") or 0.0),
        "impulse_high": float(d.get("impulse_high") or 0.0),
        "pullback_extreme": float(d.get("pullback_extreme") or 0.0),
        "reason": d.get("reason", ""),
        "strategy": d.get("strategy", "impulse_pullback"),
        "option": d.get("option"),
        "option_error": d.get("option_error"),
        "delivered": bool(d.get("delivered", False)),
        "delivery_error": d.get("delivery_error"),
        "traded": d.get("traded"),
        "trade_skip_reason": d.get("trade_skip_reason"),
        "score": d.get("score"),
        "debug": d.get("debug"),
    }
    return AlertRecord(**fields)


@dataclass
class _ChartFibRoleState:
    """Per-primary/per-context Fib overlay persistence for the live chart."""

    last_source_bar_len: int = -1
    active_group: Optional[dict] = None
    activation_bar_len: int = 0
    pending_sig: Optional[tuple[str, str, str]] = None
    confirm_source_bars: int = 0
    minor_fail_streak: int = 0


# --------------------------------------------------------------------------- #
# Engine
# --------------------------------------------------------------------------- #
class ScalperEngine:
    def __init__(
        self,
        client,                 # IBKRClient (the scalper-dedicated one)
        feed: SpyFeed,
        cfg,                    # ScannerConfig
        telegram=None,          # TelegramClient (optional)
        trader=None,            # PaperTrader (optional, PR3)
        store=None,             # ScalperStore (optional, persistence)
        *,
        max_alerts_buffer: int = 200,
    ) -> None:
        self.client = client
        self.feed = feed
        self.cfg = cfg
        self.telegram = telegram
        self.trader = trader
        self.store = store

        self.signals = SignalEngine(SignalConfig(
            impulse_pullback_enabled=cfg.scalper_impulse_pullback_enabled,
            impulse_min_pct=cfg.scalper_impulse_min_pct,
            impulse_lookback_bars=cfg.scalper_impulse_lookback_bars,
            pullback_min_pct=cfg.scalper_pullback_min_pct,
            pullback_max_pct=cfg.scalper_pullback_max_pct,
            arm_timeout_s=cfg.scalper_arm_timeout_s,
            fire_cooldown_s=cfg.scalper_fire_cooldown_s,
            bias_ema_period=cfg.scalper_bias_ema_period,
            structure_filter_enabled=cfg.scalper_structure_filter_enabled,
            structure_lookback_bars=cfg.scalper_structure_lookback_bars,
            structure_break_buffer_pct=cfg.scalper_structure_break_buffer_pct,
            structure_valid_bars=cfg.scalper_structure_valid_bars,
            big_candle_enabled=cfg.scalper_big_candle_enabled,
            big_candle_lookback_bars=cfg.scalper_big_candle_lookback_bars,
            big_candle_range_mult=cfg.scalper_big_candle_range_mult,
            big_candle_volume_mult=cfg.scalper_big_candle_volume_mult,
            big_candle_body_min_ratio=cfg.scalper_big_candle_body_min_ratio,
            big_candle_close_near_extreme_ratio=cfg.scalper_big_candle_close_near_extreme_ratio,
            big_candle_vwap_atr_max_mult=cfg.scalper_big_candle_vwap_atr_max_mult,
            big_candle_vwap_min_distance_pct=cfg.scalper_big_candle_vwap_min_distance_pct,
            big_candle_ema_period_5s=cfg.scalper_big_candle_ema_period_5s,
            big_candle_atr_period_5s=cfg.scalper_big_candle_atr_period_5s,
            big_candle_breakout_buffer_ticks=cfg.scalper_big_candle_breakout_buffer_ticks,
            big_candle_tick_size=cfg.scalper_big_candle_tick_size,
            big_candle_timeout_bars=cfg.scalper_big_candle_timeout_bars,
            big_candle_require_structure=cfg.scalper_big_candle_require_structure,
            breakout_retest_enabled=cfg.scalper_breakout_retest_enabled,
            breakout_retest_tolerance_pct=cfg.scalper_breakout_retest_tolerance_pct,
            breakout_retest_fail_pct=cfg.scalper_breakout_retest_fail_pct,
            breakout_retest_timeout_s=cfg.scalper_breakout_retest_timeout_s,
            vwap_reclaim_enabled=cfg.scalper_vwap_reclaim_enabled,
            vwap_reclaim_min_excursion_pct=cfg.scalper_vwap_reclaim_min_excursion_pct,
            vwap_reclaim_buffer_pct=cfg.scalper_vwap_reclaim_buffer_pct,
            vwap_reclaim_timeout_s=cfg.scalper_vwap_reclaim_timeout_s,
            vwap_reclaim_require_structure=cfg.scalper_vwap_reclaim_require_structure,
            vwap_gain_enabled=cfg.scalper_vwap_gain_enabled,
            vwap_gain_buffer_pct=cfg.scalper_vwap_gain_buffer_pct,
            vwap_gain_min_prior_distance_pct=cfg.scalper_vwap_gain_min_prior_distance_pct,
            vwap_gain_min_body_ratio=cfg.scalper_vwap_gain_min_body_ratio,
            vwap_gain_require_structure=cfg.scalper_vwap_gain_require_structure,
            vwap_loss_enabled=cfg.scalper_vwap_loss_enabled,
            vwap_loss_buffer_pct=cfg.scalper_vwap_loss_buffer_pct,
            vwap_loss_min_prior_distance_pct=cfg.scalper_vwap_loss_min_prior_distance_pct,
            vwap_loss_min_body_ratio=cfg.scalper_vwap_loss_min_body_ratio,
            vwap_loss_require_structure=cfg.scalper_vwap_loss_require_structure,
            vwap_band_reversal_enabled=cfg.scalper_vwap_band_reversal_enabled,
            vwap_band_reversal_band_mult=cfg.scalper_vwap_band_reversal_band_mult,
            vwap_band_reversal_buffer_pct=cfg.scalper_vwap_band_reversal_buffer_pct,
            vwap_band_reversal_buffer_cents=cfg.scalper_vwap_band_reversal_buffer_cents,
            vwap_band_reversal_min_prior_distance_pct=cfg.scalper_vwap_band_reversal_min_prior_distance_pct,
            vwap_band_reversal_min_prior_distance_cents=cfg.scalper_vwap_band_reversal_min_prior_distance_cents,
            vwap_band_reversal_min_prior_atr_mult=cfg.scalper_vwap_band_reversal_min_prior_atr_mult,
            vwap_band_reversal_atr_period_1m=cfg.scalper_vwap_band_reversal_atr_period_1m,
            vwap_band_reversal_min_body_ratio=cfg.scalper_vwap_band_reversal_min_body_ratio,
            vwap_band_reversal_min_session_bars=cfg.scalper_vwap_band_reversal_min_session_bars,
            vwap_band_reversal_min_reward_to_vwap_r=cfg.scalper_vwap_band_reversal_min_reward_to_vwap_r,
            vwap_band_reversal_min_band_width_points=cfg.scalper_vwap_band_reversal_min_band_width_points,
            # Per-strategy stop buffer: prefer the strategy-specific
            # value when set (>= 0), otherwise fall back to the global
            # SCALPER_STOP_BUFFER_* knobs the trader uses.
            vwap_band_reversal_stop_buffer_cents=(
                cfg.scalper_vwap_band_reversal_stop_buffer_points
                if cfg.scalper_vwap_band_reversal_stop_buffer_points >= 0
                else cfg.scalper_stop_buffer_cents
            ),
            vwap_band_reversal_stop_buffer_atr_mult=(
                cfg.scalper_vwap_band_reversal_stop_buffer_atr_mult
                if cfg.scalper_vwap_band_reversal_stop_buffer_atr_mult >= 0
                else cfg.scalper_stop_buffer_atr_mult
            ),
            vwap_band_reversal_stop_lookback_bars=cfg.scalper_vwap_band_reversal_stop_lookback_bars,
            vwap_band_reversal_require_body_direction=cfg.scalper_vwap_band_reversal_require_body_direction,
            vwap_band_reversal_require_strong_close=cfg.scalper_vwap_band_reversal_require_strong_close,
            vwap_band_reversal_min_close_location=cfg.scalper_vwap_band_reversal_min_close_location,
            vwap_band_reversal_require_structure=cfg.scalper_vwap_band_reversal_require_structure,
            vwap_band_reversal_require_regime_filter=cfg.scalper_vwap_band_reversal_require_regime_filter,
            vwap_band_reversal_require_vwap_slope_filter=cfg.scalper_vwap_band_reversal_require_vwap_slope_filter,
            vwap_band_reversal_max_vwap_slope_pct=cfg.scalper_vwap_band_reversal_max_vwap_slope_pct,
            vwap_band_reversal_require_ema_filter=cfg.scalper_vwap_band_reversal_require_ema_filter,
            vwap_band_reversal_fast_ema=cfg.scalper_vwap_band_reversal_fast_ema,
            vwap_band_reversal_slow_ema=cfg.scalper_vwap_band_reversal_slow_ema,
            vwap_band_reversal_ema_separation_min_pct=cfg.scalper_vwap_band_reversal_ema_separation_min_pct,
            vwap_band_reversal_trend_lookback_bars=cfg.scalper_vwap_band_reversal_trend_lookback_bars,
            macro_trend_enabled=cfg.scalper_macro_trend_enabled,
            macro_trend_use_15m_confirmation=cfg.scalper_macro_trend_use_15m_confirmation,
            macro_trend_5m_fast_ema=cfg.scalper_macro_trend_5m_fast_ema,
            macro_trend_5m_mid_ema=cfg.scalper_macro_trend_5m_mid_ema,
            macro_trend_5m_slow_ema=cfg.scalper_macro_trend_5m_slow_ema,
            macro_trend_15m_fast_ema=cfg.scalper_macro_trend_15m_fast_ema,
            macro_trend_15m_slow_ema=cfg.scalper_macro_trend_15m_slow_ema,
            macro_trend_min_5m_session_bars=cfg.scalper_macro_trend_min_5m_session_bars,
            macro_trend_min_15m_session_bars=cfg.scalper_macro_trend_min_15m_session_bars,
            macro_trend_vwap_slope_lookback_bars=cfg.scalper_macro_trend_vwap_slope_lookback_bars,
            macro_trend_min_vwap_slope_points=cfg.scalper_macro_trend_min_vwap_slope_points,
            macro_trend_min_ema_separation_points=cfg.scalper_macro_trend_min_ema_separation_points,
            macro_trend_required_5m_closes_above_below_vwap=cfg.scalper_macro_trend_required_5m_closes_above_below_vwap,
            macro_trend_5m_closes_lookback=cfg.scalper_macro_trend_5m_closes_lookback,
            macro_trend_5m_structure_lookback_bars=cfg.scalper_macro_trend_5m_structure_lookback_bars,
            macro_trend_score_threshold=cfg.scalper_macro_trend_score_threshold,
            # Macro-trend stability upgrade: ATR normalization, FSM
            # hysteresis, score smoothing, structure close-break.
            macro_trend_use_atr_normalized_thresholds=cfg.scalper_macro_trend_use_atr_normalized_thresholds,
            macro_trend_atr_period_5m=cfg.scalper_macro_trend_atr_period_5m,
            macro_trend_min_vwap_slope_atr_mult=cfg.scalper_macro_trend_min_vwap_slope_atr_mult,
            macro_trend_min_ema9_21_sep_atr_mult=cfg.scalper_macro_trend_min_ema9_21_sep_atr_mult,
            macro_trend_min_ema21_50_sep_atr_mult=cfg.scalper_macro_trend_min_ema21_50_sep_atr_mult,
            macro_trend_enter_score=cfg.scalper_macro_trend_enter_score,
            macro_trend_exit_score=cfg.scalper_macro_trend_exit_score,
            macro_trend_confirm_bars=cfg.scalper_macro_trend_confirm_bars,
            macro_trend_exit_confirm_bars=cfg.scalper_macro_trend_exit_confirm_bars,
            macro_trend_score_smoothing_bars=cfg.scalper_macro_trend_score_smoothing_bars,
            macro_trend_score_smoothing_method=cfg.scalper_macro_trend_score_smoothing_method,
            macro_trend_structure_use_close_break=cfg.scalper_macro_trend_structure_use_close_break,
            macro_trend_structure_break_buffer_atr_mult=cfg.scalper_macro_trend_structure_break_buffer_atr_mult,
            macro_trend_15m_mode=cfg.scalper_macro_trend_15m_mode,
            vwap_trend_continuation_enabled=cfg.scalper_vwap_trend_continuation_enabled,
            vwap_trend_continuation_require_macro_trend=cfg.scalper_vwap_trend_continuation_require_macro_trend,
            vwap_trend_continuation_min_session_bars=cfg.scalper_vwap_trend_continuation_min_session_bars,
            vwap_trend_continuation_fast_ema=cfg.scalper_vwap_trend_continuation_fast_ema,
            vwap_trend_continuation_slow_ema=cfg.scalper_vwap_trend_continuation_slow_ema,
            vwap_trend_continuation_atr_period_1m=cfg.scalper_vwap_trend_continuation_atr_period_1m,
            vwap_trend_continuation_vwap_slope_lookback_bars=cfg.scalper_vwap_trend_continuation_vwap_slope_lookback_bars,
            vwap_trend_continuation_min_vwap_slope_points=cfg.scalper_vwap_trend_continuation_min_vwap_slope_points,
            vwap_trend_continuation_min_ema_separation_points=cfg.scalper_vwap_trend_continuation_min_ema_separation_points,
            vwap_trend_continuation_required_closes_above_below_vwap=cfg.scalper_vwap_trend_continuation_required_closes_above_below_vwap,
            vwap_trend_continuation_closes_lookback=cfg.scalper_vwap_trend_continuation_closes_lookback,
            vwap_trend_continuation_structure_lookback_bars=cfg.scalper_vwap_trend_continuation_structure_lookback_bars,
            vwap_trend_continuation_pullback_max_distance_from_vwap_points=cfg.scalper_vwap_trend_continuation_pullback_max_distance_from_vwap_points,
            vwap_trend_continuation_pullback_max_distance_from_ema21_points=cfg.scalper_vwap_trend_continuation_pullback_max_distance_from_ema21_points,
            vwap_trend_continuation_require_pullback_touch=cfg.scalper_vwap_trend_continuation_require_pullback_touch,
            vwap_trend_continuation_pullback_lookback_bars=cfg.scalper_vwap_trend_continuation_pullback_lookback_bars,
            vwap_trend_continuation_pullback_tolerance_points=cfg.scalper_vwap_trend_continuation_pullback_tolerance_points,
            vwap_trend_continuation_max_break_beyond_vwap_points=cfg.scalper_vwap_trend_continuation_max_break_beyond_vwap_points,
            vwap_trend_continuation_reclaim_buffer_points=cfg.scalper_vwap_trend_continuation_reclaim_buffer_points,
            vwap_trend_continuation_min_body_ratio=cfg.scalper_vwap_trend_continuation_min_body_ratio,
            vwap_trend_continuation_min_close_location=cfg.scalper_vwap_trend_continuation_min_close_location,
            vwap_trend_continuation_stop_buffer_points=cfg.scalper_vwap_trend_continuation_stop_buffer_points,
            vwap_trend_continuation_stop_buffer_atr_mult=cfg.scalper_vwap_trend_continuation_stop_buffer_atr_mult,
            vwap_trend_continuation_min_stop_distance_points=cfg.scalper_vwap_trend_continuation_min_stop_distance_points,
            vwap_trend_continuation_max_stop_distance_points=cfg.scalper_vwap_trend_continuation_max_stop_distance_points,
            vwap_trend_continuation_target1_r_mult=cfg.scalper_vwap_trend_continuation_target1_r_mult,
            vwap_trend_continuation_target2_r_mult=cfg.scalper_vwap_trend_continuation_target2_r_mult,
            vwap_trend_continuation_use_recent_extreme_target=cfg.scalper_vwap_trend_continuation_use_recent_extreme_target,
            vwap_trend_continuation_max_hold_seconds=cfg.scalper_vwap_trend_continuation_max_hold_seconds,
            vwap_trend_continuation_fail_fast_seconds=cfg.scalper_vwap_trend_continuation_fail_fast_seconds,
            vwap_trend_continuation_fail_fast_min_r=cfg.scalper_vwap_trend_continuation_fail_fast_min_r,
            vwap_trend_continuation_max_distance_from_vwap_points=cfg.scalper_vwap_trend_continuation_max_distance_from_vwap_points,
            vwap_trend_continuation_max_distance_from_vwap_atr_mult=cfg.scalper_vwap_trend_continuation_max_distance_from_vwap_atr_mult,
            vwap_trend_continuation_require_deep_pullback_when_extended=cfg.scalper_vwap_trend_continuation_require_deep_pullback_when_extended,
            vwap_trend_continuation_shallow_pullback_max_vwap_distance_atr=cfg.scalper_vwap_trend_continuation_shallow_pullback_max_vwap_distance_atr,
            vwap_trend_continuation_use_headroom_filter=cfg.scalper_vwap_trend_continuation_use_headroom_filter,
            vwap_trend_continuation_min_headroom_r=cfg.scalper_vwap_trend_continuation_min_headroom_r,
            vwap_trend_continuation_headroom_lookback_bars=cfg.scalper_vwap_trend_continuation_headroom_lookback_bars,
            vwap_trend_start_enabled=cfg.scalper_vwap_trend_start_enabled,
            vwap_trend_start_min_session_bars=cfg.scalper_vwap_trend_start_min_session_bars,
            vwap_trend_start_fast_ema=cfg.scalper_vwap_trend_start_fast_ema,
            vwap_trend_start_slow_ema=cfg.scalper_vwap_trend_start_slow_ema,
            vwap_trend_start_atr_period_1m=cfg.scalper_vwap_trend_start_atr_period_1m,
            vwap_trend_start_band_mult=cfg.scalper_vwap_trend_start_band_mult,
            vwap_trend_start_min_macro_score=cfg.scalper_vwap_trend_start_min_macro_score,
            vwap_trend_start_require_5m_vwap_side=cfg.scalper_vwap_trend_start_require_5m_vwap_side,
            vwap_trend_start_cross_lookback_bars=cfg.scalper_vwap_trend_start_cross_lookback_bars,
            vwap_trend_start_vwap_slope_lookback_bars=cfg.scalper_vwap_trend_start_vwap_slope_lookback_bars,
            vwap_trend_start_min_vwap_slope_points=cfg.scalper_vwap_trend_start_min_vwap_slope_points,
            vwap_trend_start_min_ema_separation_points=cfg.scalper_vwap_trend_start_min_ema_separation_points,
            vwap_trend_start_required_closes_above_below_vwap=cfg.scalper_vwap_trend_start_required_closes_above_below_vwap,
            vwap_trend_start_closes_lookback=cfg.scalper_vwap_trend_start_closes_lookback,
            vwap_trend_start_structure_lookback_bars=cfg.scalper_vwap_trend_start_structure_lookback_bars,
            vwap_trend_start_pullback_lookback_bars=cfg.scalper_vwap_trend_start_pullback_lookback_bars,
            vwap_trend_start_pullback_tolerance_points=cfg.scalper_vwap_trend_start_pullback_tolerance_points,
            vwap_trend_start_max_break_beyond_vwap_points=cfg.scalper_vwap_trend_start_max_break_beyond_vwap_points,
            vwap_trend_start_reclaim_buffer_points=cfg.scalper_vwap_trend_start_reclaim_buffer_points,
            vwap_trend_start_min_body_ratio=cfg.scalper_vwap_trend_start_min_body_ratio,
            vwap_trend_start_min_close_location=cfg.scalper_vwap_trend_start_min_close_location,
            vwap_trend_start_stop_buffer_points=cfg.scalper_vwap_trend_start_stop_buffer_points,
            vwap_trend_start_stop_buffer_atr_mult=cfg.scalper_vwap_trend_start_stop_buffer_atr_mult,
            vwap_trend_start_use_support_stop=cfg.scalper_vwap_trend_start_use_support_stop,
            vwap_trend_start_min_stop_distance_points=cfg.scalper_vwap_trend_start_min_stop_distance_points,
            vwap_trend_start_max_stop_distance_points=cfg.scalper_vwap_trend_start_max_stop_distance_points,
            vwap_trend_start_target1_r_mult=cfg.scalper_vwap_trend_start_target1_r_mult,
            vwap_trend_start_target2_r_mult=cfg.scalper_vwap_trend_start_target2_r_mult,
            vwap_trend_start_use_band_target=cfg.scalper_vwap_trend_start_use_band_target,
            vwap_trend_start_max_hold_seconds=cfg.scalper_vwap_trend_start_max_hold_seconds,
            vwap_trend_start_fail_fast_seconds=cfg.scalper_vwap_trend_start_fail_fast_seconds,
            vwap_trend_start_fail_fast_min_r=cfg.scalper_vwap_trend_start_fail_fast_min_r,
        ))
        self.signals.bar_gate = self._in_eval_window
        self.risk = RiskGate(RiskConfig(
            max_alerts_per_day=cfg.scalper_max_alerts_per_day,
            max_consecutive_alerts=cfg.scalper_max_consecutive_alerts,
            lockout_minutes=cfg.scalper_lockout_minutes,
        ))

        self.alerts: Deque[AlertRecord] = deque(maxlen=max_alerts_buffer)
        self.rejected_alerts: Deque[AlertRecord] = deque(maxlen=max_alerts_buffer)
        self._fires: Deque[FireSignal] = deque(maxlen=max_alerts_buffer)
        self._chart_bars_1m: Deque[Bar] = deque(
            maxlen=max(int(getattr(cfg, "scalper_buf_1m", 390)), 390)
        )
        self._stock = Stock(cfg.scalper_symbol, "SMART", "USD")
        self._chain_params: Optional[dict] = None
        self._chain_params_date: Optional[str] = None
        self._chain_lock = asyncio.Lock()
        self._option_cache: dict[str, dict] = {}
        self._option_cache_errors: dict[str, str] = {}
        self._option_cache_lock = asyncio.Lock()
        self._option_prewarm_task: Optional[asyncio.Task] = None
        self._bar_backfill_task: Optional[asyncio.Task] = None
        self._bar_backfill_lock = asyncio.Lock()
        self._last_bar_backfill: dict[str, Any] = {
            "enabled": bool(getattr(cfg, "scalper_1m_backfill_enabled", True)),
            "running": False,
            "last_reason": None,
            "last_start": None,
            "last_end": None,
            "last_added": 0,
            "last_error": None,
            "last_checked_at": None,
        }
        self._started = False
        self._chart_fib_role_state: dict[str, _ChartFibRoleState] = {}
        self._pending_manual_limits: dict[str, ManualLimitOrder] = {}
        self._volume_profile_bins: dict[float, float] = {}
        self._volume_profile_session_date: Optional[Any] = None
        self._volume_profile_scope = "rth"
        self._volume_profile_seeded_session_date: Optional[Any] = None
        self._volume_profile_seeded_scope: Optional[str] = None
        self._volume_profile_bar_keys: set[str] = set()
        self._volume_profile_tick_count = 0
        self._volume_profile_source = "empty"
        self._volume_profile_last_update_ts: Optional[datetime] = None

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        if self._started:
            return
        # Wire feed → signals.
        self.feed.on_bar_5s(self._on_bar_5s)
        self.feed.on_bar_1m(self._on_bar_1m)
        self.feed.on_bar_5m(self.signals.on_bar_5m)
        self.signals.on_fire(self._on_fire_sync)
        await self._ensure_stock_qualified()
        await self._seed_vwap_band_history()
        self._seed_chart_from_feed()
        self._seed_volume_profile_from_bars()
        if getattr(self.cfg, "scalper_volume_profile_enabled", True):
            self.feed.on_tick(self._on_tick)
        self._started = True
        if self.cfg.scalper_option_prewarm_enabled:
            self._option_prewarm_task = asyncio.create_task(
                self._option_prewarm_loop()
            )
        if getattr(self.cfg, "scalper_1m_backfill_enabled", True):
            self._bar_backfill_task = asyncio.create_task(
                self._bar_backfill_loop()
            )
        log.info(
            "ScalperEngine started — alerts-only mode, dte=%d/%d, "
            "impulse=%.3f%% over %d bars, pullback=%.0f-%.0f%%",
            self.cfg.scalper_dte_target, self.cfg.scalper_dte_max,
            self.cfg.scalper_impulse_min_pct * 100,
            self.cfg.scalper_impulse_lookback_bars,
            self.cfg.scalper_pullback_min_pct * 100,
            self.cfg.scalper_pullback_max_pct * 100,
        )

    def _on_bar_5s(self, bar: Bar) -> None:
        self.signals.on_bar_5s(bar, self.feed.vwap.value)
        self._check_pending_manual_limits(bar)

    def _on_tick(self, price: float, size: float, now_et: datetime) -> None:
        if not getattr(self.cfg, "scalper_volume_profile_enabled", True):
            return
        try:
            p = float(price)
            v = float(size)
        except (TypeError, ValueError):
            return
        if p <= 0 or v <= 0:
            return
        scope = self._volume_profile_scope_for_time(now_et)
        if scope is None:
            return
        self._ensure_volume_profile_session(now_et.date(), scope)
        price_bin = self._volume_profile_price_bin(p)
        self._volume_profile_bins[price_bin] = (
            self._volume_profile_bins.get(price_bin, 0.0) + v
        )
        self._volume_profile_tick_count += 1
        self._volume_profile_source = (
            f"{self._volume_profile_source}+ticks"
            if self._volume_profile_seeded_session_date == self._volume_profile_session_date
            and self._volume_profile_seeded_scope == self._volume_profile_scope
            and "ticks" not in self._volume_profile_source
            else ("ticks_ext" if scope == "chart_session" else "ticks")
        )
        self._volume_profile_last_update_ts = now_et

    async def stop(self) -> None:
        # Bar callbacks live on the feed; we can't easily detach without
        # a public unsubscribe API. Stopping the feed (in app.py) is the
        # canonical kill switch for this PR.
        self._started = False
        if self._option_prewarm_task is not None:
            self._option_prewarm_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._option_prewarm_task
            self._option_prewarm_task = None
        if self._bar_backfill_task is not None:
            self._bar_backfill_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._bar_backfill_task
            self._bar_backfill_task = None
        log.info("ScalperEngine stopped")

    # ------------------------------------------------------------------ #
    # indicator seeding / updates
    # ------------------------------------------------------------------ #
    def _in_indicator_session(self, bar: Bar) -> bool:
        if not self.cfg.scalper_rth_only:
            return True
        t = bar.ts.time()
        # Bar timestamps are normalized to the bar END time. A completed
        # RTH 1m bar starts after 09:30 and the final valid RTH bar ends
        # exactly at 16:00.
        return RTH_OPEN < t <= RTH_CLOSE

    def _in_chart_session(self, bar: Bar) -> bool:
        """Whether a 1m bar belongs on the live chart (may include ETH)."""
        if getattr(self.cfg, "scalper_chart_extended_hours", True):
            return True
        return self._in_indicator_session(bar)

    def _on_bar_1m(self, bar: Bar) -> None:
        if self._in_chart_session(bar):
            prev = self._chart_bars_1m[-1] if self._chart_bars_1m else None
            if prev is not None and bar.ts > prev.ts + timedelta(minutes=1):
                self._schedule_1m_backfill(
                    prev.ts + timedelta(minutes=1),
                    bar.ts - timedelta(minutes=1),
                    reason="live_1m_gap",
                )
            self._append_chart_bar(bar)
            # If tick-by-tick volume is not arriving, keep the visual
            # profile moving by spreading each completed 1m bar's volume
            # across its high-low range. As soon as live ticks arrive, we
            # stop adding bar approximations to avoid double counting.
            if self._volume_profile_tick_count <= 0:
                self._add_volume_profile_bar_approx(bar)
        if self._in_indicator_session(bar):
            self.signals.on_bar_1m(bar)

    async def _seed_vwap_band_history(self) -> None:
        if not self.cfg.scalper_vwap_band_reversal_seed_history:
            return

        stock = await self._ensure_stock_qualified()
        if stock is None:
            return

        duration = str(self.cfg.scalper_vwap_band_reversal_history_duration or "1 D")
        try:
            df = await self.client.historical_bars(
                stock,
                duration=duration,
                bar_size="1 min",
                what_to_show="TRADES",
                use_rth=True,
            )
        except Exception as e:  # noqa: BLE001
            log.warning("scalper VWAP-band history seed failed: %s", e)
            return

        if df is None or df.empty:
            log.info("scalper VWAP-band history seed skipped: no 1m bars")
            return

        now_et = datetime.now(ET)
        seeded = 0
        for ts, row in df.iterrows():
            bar = self._historical_1m_bar(ts, row)
            if bar is None:
                continue
            if bar.ts.date() != now_et.date():
                continue
            if bar.ts > now_et:
                continue
            self._append_chart_bar(bar)
            self.signals.seed_vwap_band_1m(bar)
            seeded += 1

        state = self.signals.vwap_band_reversal.state_summary()
        log.info(
            "scalper VWAP-band seeded with %d historical 1m bars "
            "(vwap=%s lower=%s upper=%s)",
            seeded,
            _fmt_opt_float(state.get("vwap")),
            _fmt_opt_float(state.get("lower")),
            _fmt_opt_float(state.get("upper")),
        )

    def _seed_chart_from_feed(self) -> None:
        """Copy 1m bars already in the feed into the live chart buffer.

        Native IBKR ``keepUpToDate`` seeds ``feed.bars_1m`` from the initial
        historical snapshot **without** invoking ``on_bar_1m`` (see
        ``SpyFeed._start_native_1m_bars``). Store warmup does the same. The
        chart endpoint reads engine state, so without this step the UI only
        fills minute-by-minute after reconnect instead of showing the full
        buffered session window immediately.
        """
        if not self.feed.bars_1m:
            return
        n = 0
        for bar in sorted(self.feed.bars_1m, key=lambda b: b.ts):
            if not self._in_chart_session(bar):
                continue
            self._append_chart_bar(bar)
            n += 1
        if n:
            log.info("live chart seeded from feed: %d 1m bars", n)

    def _historical_1m_bar(self, ts: Any, row: Any) -> Optional[Bar]:
        try:
            if hasattr(ts, "to_pydatetime"):
                ts_py = ts.to_pydatetime()
            elif isinstance(ts, datetime):
                ts_py = ts
            else:
                ts_py = datetime.fromisoformat(str(ts))
            if ts_py.tzinfo is None:
                ts_py = ts_py.replace(tzinfo=ET)
            ts_et = ts_py.astimezone(ET) + timedelta(minutes=1)
            return Bar(
                ts=ts_et,
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row.get("volume", 0.0) or 0.0),
            )
        except Exception:
            return None

    def _append_chart_bar(self, bar: Bar) -> None:
        items = list(self._chart_bars_1m)
        replaced = False
        for i, existing in enumerate(items):
            if existing.ts == bar.ts:
                items[i] = bar
                replaced = True
                break
        if not replaced:
            items.append(bar)
        items.sort(key=lambda b: b.ts)
        maxlen = self._chart_bars_1m.maxlen
        if maxlen is not None and len(items) > maxlen:
            items = items[-maxlen:]
        self._chart_bars_1m.clear()
        self._chart_bars_1m.extend(items)

    def _volume_profile_price_bin(self, price: float) -> float:
        bin_size = max(
            float(getattr(self.cfg, "scalper_volume_profile_bin_size_points", 0.05)),
            0.01,
        )
        return round(math.floor((float(price) / bin_size) + 0.5) * bin_size, 4)

    def _volume_profile_is_rth_time(self, ts: datetime) -> bool:
        t = ts.time()
        return RTH_OPEN < t <= RTH_CLOSE

    def _volume_profile_fallback_enabled(self) -> bool:
        return bool(
            getattr(self.cfg, "scalper_volume_profile_fallback_to_chart_session", True)
        )

    def _volume_profile_scope_for_time(self, ts: datetime) -> Optional[str]:
        if not getattr(self.cfg, "scalper_volume_profile_rth_only", True):
            return "chart_session"
        if self._volume_profile_is_rth_time(ts):
            return "rth"
        if not self._volume_profile_fallback_enabled():
            return None
        # Before RTH, draw an extended-hours profile. After an RTH profile
        # exists, keep it visible instead of replacing it with after-hours.
        if self._volume_profile_scope == "rth" and self._volume_profile_bins:
            return None
        return "chart_session"

    def _volume_profile_active_scope(self, bars: list[Bar]) -> str:
        if not getattr(self.cfg, "scalper_volume_profile_rth_only", True):
            return "chart_session"
        if any(self._volume_profile_is_rth_time(bar.ts) for bar in bars):
            return "rth"
        if self._volume_profile_fallback_enabled() and any(
            self._in_chart_session(bar) for bar in bars
        ):
            return "chart_session"
        return "rth"

    def _ensure_volume_profile_session(self, session_date: Any, scope: str) -> None:
        if (
            self._volume_profile_session_date == session_date
            and self._volume_profile_scope == scope
        ):
            return
        self._volume_profile_bins.clear()
        self._volume_profile_bar_keys.clear()
        self._volume_profile_session_date = session_date
        self._volume_profile_scope = scope
        self._volume_profile_seeded_session_date = None
        self._volume_profile_seeded_scope = None
        self._volume_profile_tick_count = 0
        self._volume_profile_source = "empty"
        self._volume_profile_last_update_ts = None

    def _volume_profile_bar_allowed(self, bar: Bar, scope: Optional[str] = None) -> bool:
        if not getattr(self.cfg, "scalper_volume_profile_enabled", True):
            return False
        scope = scope or self._volume_profile_scope
        if scope == "rth":
            return self._volume_profile_is_rth_time(bar.ts)
        return self._in_chart_session(bar)

    def _volume_profile_active_session_date(
        self,
        bars: Optional[list[Bar]] = None,
        scope: Optional[str] = None,
    ) -> Any:
        rows = bars if bars is not None else list(self._chart_bars_1m)
        for bar in reversed(rows):
            if self._volume_profile_bar_allowed(bar, scope):
                return bar.ts.date()
        return datetime.now(ET).date()

    def _add_volume_profile_bar_approx(self, bar: Bar) -> None:
        scope = self._volume_profile_scope_for_time(bar.ts)
        if scope is None:
            return
        if not self._volume_profile_bar_allowed(bar, scope):
            return
        self._ensure_volume_profile_session(bar.ts.date(), scope)
        key = bar.ts.isoformat()
        if key in self._volume_profile_bar_keys:
            return
        try:
            volume = float(bar.volume or 0.0)
            low = float(bar.low)
            high = float(bar.high)
            close = float(bar.close)
        except (TypeError, ValueError):
            return
        if volume <= 0 or close <= 0:
            return
        if high < low:
            low, high = high, low
        bin_size = max(
            float(getattr(self.cfg, "scalper_volume_profile_bin_size_points", 0.05)),
            0.01,
        )
        if high <= low:
            bins = [self._volume_profile_price_bin(close)]
        else:
            start = self._volume_profile_price_bin(low)
            end = self._volume_profile_price_bin(high)
            if end < start:
                start, end = end, start
            count = max(1, int(math.floor(((end - start) / bin_size) + 0.5)) + 1)
            bins = [round(start + (i * bin_size), 4) for i in range(count)]
        add_each = volume / max(len(bins), 1)
        for price_bin in bins:
            self._volume_profile_bins[price_bin] = (
                self._volume_profile_bins.get(price_bin, 0.0) + add_each
            )
        self._volume_profile_bar_keys.add(key)
        self._volume_profile_source = (
            (
                "1m_approx_ext+ticks"
                if scope == "chart_session"
                else "1m_approx+ticks"
            )
            if self._volume_profile_tick_count > 0
            else ("1m_approx_ext" if scope == "chart_session" else "1m_approx")
        )
        self._volume_profile_last_update_ts = bar.ts

    def _seed_volume_profile_from_bars(self) -> None:
        if not getattr(self.cfg, "scalper_volume_profile_enabled", True):
            return
        if not getattr(self.cfg, "scalper_volume_profile_seed_from_bars", True):
            return
        bars = sorted(self._chart_bars_1m, key=lambda b: b.ts)
        if not bars:
            return
        scope = self._volume_profile_active_scope(bars)
        session_date = self._volume_profile_active_session_date(bars, scope)
        if (
            self._volume_profile_seeded_session_date == session_date
            and self._volume_profile_seeded_scope == scope
        ):
            return
        self._ensure_volume_profile_session(session_date, scope)
        for bar in bars:
            if bar.ts.date() != session_date:
                continue
            if not self._volume_profile_bar_allowed(bar, scope):
                continue
            self._add_volume_profile_bar_approx(bar)
        if self._volume_profile_bins:
            self._volume_profile_seeded_session_date = session_date
            self._volume_profile_seeded_scope = scope

    @staticmethod
    def _volume_profile_value_area(
        rows: list[tuple[float, float]],
        target_volume: float,
    ) -> tuple[Optional[float], Optional[float], Optional[float]]:
        if not rows:
            return None, None, None
        poc_idx = max(range(len(rows)), key=lambda i: rows[i][1])
        poc_price = rows[poc_idx][0]
        included_lo = poc_idx
        included_hi = poc_idx
        cumulative = rows[poc_idx][1]
        left = poc_idx - 1
        right = poc_idx + 1
        while cumulative < target_volume and (left >= 0 or right < len(rows)):
            left_vol = rows[left][1] if left >= 0 else -1.0
            right_vol = rows[right][1] if right < len(rows) else -1.0
            if right_vol > left_vol:
                cumulative += max(right_vol, 0.0)
                included_hi = right
                right += 1
            else:
                cumulative += max(left_vol, 0.0)
                included_lo = left
                left -= 1
        val = rows[included_lo][0]
        vah = rows[included_hi][0]
        return poc_price, vah, val

    @staticmethod
    def _volume_profile_downsample(
        rows: list[tuple[float, float]],
        max_bins: int,
    ) -> list[tuple[float, float]]:
        if max_bins <= 0 or len(rows) <= max_bins:
            return rows
        step = int(math.ceil(len(rows) / max_bins))
        out: list[tuple[float, float]] = []
        for i in range(0, len(rows), step):
            chunk = rows[i:i + step]
            volume = sum(v for _, v in chunk)
            if volume <= 0:
                price = sum(p for p, _ in chunk) / max(len(chunk), 1)
            else:
                price = sum(p * v for p, v in chunk) / volume
            out.append((round(price, 4), volume))
        return out

    def _volume_profile_snapshot(self, bars: list[Bar]) -> dict:
        if not getattr(self.cfg, "scalper_volume_profile_enabled", True):
            return {"enabled": False}
        scope = self._volume_profile_active_scope(bars)
        session_date = self._volume_profile_active_session_date(bars, scope)
        if (
            self._volume_profile_session_date != session_date
            or self._volume_profile_scope != scope
        ):
            self._ensure_volume_profile_session(session_date, scope)
        if not self._volume_profile_bins:
            self._seed_volume_profile_from_bars()

        rows = sorted(
            (float(price), float(volume))
            for price, volume in self._volume_profile_bins.items()
            if float(volume) > 0
        )
        total_volume = sum(volume for _, volume in rows)
        if not rows or total_volume <= 0:
            return {
                "enabled": True,
                "ready": False,
                "source": self._volume_profile_source,
                "scope": self._volume_profile_scope,
                "session_date": str(session_date),
                "reason": "volume profile building",
                "bin_size": float(getattr(self.cfg, "scalper_volume_profile_bin_size_points", 0.05)),
                "bins": [],
            }

        value_area_pct = min(
            max(float(getattr(self.cfg, "scalper_volume_profile_value_area_pct", 0.70)), 0.1),
            0.99,
        )
        poc, vah, val = self._volume_profile_value_area(
            rows,
            total_volume * value_area_pct,
        )
        max_volume = max(volume for _, volume in rows)
        max_bins = max(int(getattr(self.cfg, "scalper_volume_profile_max_bins", 180)), 20)
        display_rows = self._volume_profile_downsample(rows, max_bins)
        display_max = max(volume for _, volume in display_rows) if display_rows else max_volume
        return {
            "enabled": True,
            "ready": True,
            "source": self._volume_profile_source,
            "scope": self._volume_profile_scope,
            "session_date": str(session_date),
            "bin_size": float(getattr(self.cfg, "scalper_volume_profile_bin_size_points", 0.05)),
            "value_area_pct": value_area_pct,
            "total_volume": total_volume,
            "max_volume": max_volume,
            "poc": poc,
            "vah": vah,
            "val": val,
            "updated_ts": (
                self._volume_profile_last_update_ts.isoformat()
                if self._volume_profile_last_update_ts
                else None
            ),
            "bins": [
                {
                    "price": price,
                    "volume": volume,
                    "pct": (volume / display_max) if display_max > 0 else 0.0,
                }
                for price, volume in display_rows
            ],
        }

    async def _bar_backfill_loop(self) -> None:
        interval = max(
            float(getattr(self.cfg, "scalper_1m_backfill_interval_seconds", 20.0)),
            5.0,
        )
        while self._started:
            try:
                await asyncio.sleep(interval)
                self._check_latest_closed_1m_gap()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("1m bar backfill loop failed")

    def _check_latest_closed_1m_gap(self) -> None:
        self._last_bar_backfill["last_checked_at"] = datetime.now(ET).isoformat()
        if not self._chart_bars_1m:
            return
        now = datetime.now(ET)
        # Skip periodic gap repair outside RTH only when chart is RTH-only.
        if not getattr(self.cfg, "scalper_chart_extended_hours", False):
            if (
                self.cfg.scalper_rth_only
                and getattr(self.cfg, "scalper_native_1m_use_rth", True)
                and not (RTH_OPEN < now.time() < RTH_CLOSE)
            ):
                return
        latest_expected = now.replace(second=0, microsecond=0)
        if latest_expected <= self._chart_bars_1m[-1].ts:
            return
        start = self._chart_bars_1m[-1].ts + timedelta(minutes=1)
        self._schedule_1m_backfill(start, latest_expected, reason="periodic_1m_gap")

    def _schedule_1m_backfill(
        self,
        start: datetime,
        end: datetime,
        *,
        reason: str,
    ) -> None:
        if not getattr(self.cfg, "scalper_1m_backfill_enabled", True):
            return
        if end < start:
            return
        max_lookback = max(
            int(getattr(self.cfg, "scalper_1m_backfill_max_lookback_minutes", 45)),
            1,
        )
        min_start = datetime.now(ET) - timedelta(minutes=max_lookback)
        if start < min_start:
            start = min_start.replace(second=0, microsecond=0)
        if self._bar_backfill_lock.locked():
            return
        try:
            asyncio.get_running_loop().create_task(
                self._backfill_1m_range(start, end, reason=reason)
            )
        except RuntimeError:
            log.debug("1m backfill skipped: no running event loop")

    async def _backfill_1m_range(
        self,
        start: datetime,
        end: datetime,
        *,
        reason: str,
    ) -> None:
        async with self._bar_backfill_lock:
            self._last_bar_backfill.update({
                "running": True,
                "last_reason": reason,
                "last_start": start.isoformat(),
                "last_end": end.isoformat(),
                "last_added": 0,
                "last_error": None,
            })
            try:
                stock = await self._ensure_stock_qualified()
                if stock is None:
                    raise RuntimeError("stock qualification unavailable")
                now = datetime.now(ET)
                seconds = int(max((now - start).total_seconds(), 120))
                duration = self._historical_duration_for_seconds(seconds)
                use_rth_hist = not getattr(
                    self.cfg, "scalper_chart_extended_hours", False
                )
                df = await self.client.historical_bars(
                    stock,
                    duration=duration,
                    bar_size="1 min",
                    what_to_show="TRADES",
                    use_rth=use_rth_hist,
                )
                added = 0
                if df is not None and not df.empty:
                    for ts, row in df.iterrows():
                        bar = self._historical_1m_bar(ts, row)
                        if bar is None:
                            continue
                        if bar.ts < start or bar.ts > end:
                            continue
                        chart_eth = getattr(
                            self.cfg, "scalper_chart_extended_hours", False
                        )
                        if (
                            not chart_eth
                            and self.cfg.scalper_rth_only
                            and not self._in_indicator_session(bar)
                        ):
                            continue
                        self._append_chart_bar(bar)
                        if self.store is not None:
                            self.store.save_bar(bar, "1m", self.cfg.scalper_symbol)
                        added += 1
                if added:
                    self.signals.reseed_1m_history(list(self._chart_bars_1m))
                self._last_bar_backfill["last_added"] = added
                log.info(
                    "1m backfill %s: %s -> %s added=%d",
                    reason,
                    start.isoformat(),
                    end.isoformat(),
                    added,
                )
            except Exception as e:  # noqa: BLE001
                self._last_bar_backfill["last_error"] = str(e)
                log.warning("1m backfill failed (%s): %s", reason, e)
            finally:
                self._last_bar_backfill["running"] = False

    def _historical_duration_for_seconds(self, seconds: int) -> str:
        seconds = max(int(seconds) + 120, 120)
        if seconds <= 3600:
            return f"{seconds} S"
        if seconds <= 86400:
            hours = max((seconds + 3599) // 3600, 1)
            return f"{hours * 3600} S"
        days = max((seconds + 86399) // 86400, 1)
        return f"{days} D"

    # ------------------------------------------------------------------ #
    # bar gate (RTH + skip first/last N minutes)
    # ------------------------------------------------------------------ #
    def _in_eval_window(self, bar: Bar) -> bool:
        if not self.cfg.scalper_rth_only:
            return True
        t = bar.ts.time()
        open_t, close_t = self._eval_window_for_date(bar.ts.date())
        return open_t <= t < close_t

    def _eval_window_for_date(self, day) -> tuple[dtime, dtime]:
        skip_first = self.cfg.scalper_skip_first_n_minutes
        skip_last = self.cfg.scalper_skip_last_n_minutes
        open_t = (
            datetime.combine(day, RTH_OPEN, tzinfo=ET)
            + timedelta(minutes=skip_first)
        ).time()
        close_t = (
            datetime.combine(day, RTH_CLOSE, tzinfo=ET)
            - timedelta(minutes=skip_last)
        ).time()
        return open_t, close_t

    def _eval_window_now(self) -> dict:
        now_et = datetime.now(ET)
        if not self.cfg.scalper_rth_only:
            return {
                "rth_only": False,
                "within_eval_window": True,
                "now_et": now_et.isoformat(timespec="seconds"),
                "open_time": None,
                "close_time": None,
                "skip_first_n_minutes": self.cfg.scalper_skip_first_n_minutes,
                "skip_last_n_minutes": self.cfg.scalper_skip_last_n_minutes,
            }
        open_t, close_t = self._eval_window_for_date(now_et.date())
        return {
            "rth_only": True,
            "within_eval_window": open_t <= now_et.time() < close_t,
            "now_et": now_et.isoformat(timespec="seconds"),
            "open_time": open_t.isoformat(timespec="minutes"),
            "close_time": close_t.isoformat(timespec="minutes"),
            "skip_first_n_minutes": self.cfg.scalper_skip_first_n_minutes,
            "skip_last_n_minutes": self.cfg.scalper_skip_last_n_minutes,
        }

    # ------------------------------------------------------------------ #
    # FIRE handler — sync hook that schedules the async work
    # ------------------------------------------------------------------ #
    def _on_fire_sync(self, sig: FireSignal) -> None:
        try:
            asyncio.get_running_loop().create_task(self._handle_fire(sig))
        except RuntimeError:
            log.warning("ScalperEngine fire dropped — no running loop")

    async def _handle_fire(self, sig: FireSignal) -> None:
        self._fires.append(sig)
        allowed, reason = self.risk.allow(sig.ts)
        if not allowed:
            log.info("FIRE %s rejected by risk: %s", sig.direction.value, reason)
            self._record_rejected_fire(sig, f"risk rejected: {reason}")
            return

        side = "C" if sig.direction == Direction.LONG else "P"
        option, option_error = await self._pick_contract_with_retries(
            sig.trigger_price,
            side,
        )
        if option is None:
            self._record_rejected_fire(
                sig,
                option_error or "option snapshot unavailable",
                side=side,
                option=option,
                option_error=option_error,
            )
            log.info(
                "FIRE %s rejected by option snapshot: %s",
                sig.direction.value,
                option_error or "unavailable",
            )
            return

        option_reject = self._option_liquidity_reject(option)
        if option_reject:
            log.info(
                "FIRE %s rejected by option liquidity: %s",
                sig.direction.value, option_reject,
            )
            self._record_rejected_fire(
                sig,
                option_reject,
                side=side,
                option=option,
                option_error=option_error,
            )
            return

        self._attach_option_debug(sig, option)

        record = AlertRecord(
            ts=sig.ts.isoformat(),
            strategy=sig.strategy,
            direction=sig.direction.value,
            side=side,
            spy_price=sig.trigger_price,
            vwap=sig.vwap,
            bias_ema_5m=sig.bias_ema_5m,
            impulse_low=sig.impulse_low,
            impulse_high=sig.impulse_high,
            pullback_extreme=sig.pullback_extreme,
            reason=sig.reason,
            option=option,
            option_error=option_error,
            score=sig.score,
            debug=sig.debug,
        )

        delivered = False
        delivery_error: Optional[str] = None
        if self.telegram is not None and getattr(self.telegram, "active", False):
            try:
                delivered = await self.telegram.send(self._format_alert(record))
            except Exception as e:  # noqa: BLE001
                delivery_error = str(e)
                log.exception("Scalper Telegram send raised")
        record.delivered = delivered
        record.delivery_error = delivery_error
        self.alerts.append(record)
        if self.store is not None:
            try:
                self.store.save_alert(record, kind="fired")
            except Exception:  # noqa: BLE001
                log.exception("persist alert (fired) failed")

        # Only consume a risk slot once we've actually tried to deliver
        # the alert — a chain-snapshot failure shouldn't burn the budget.
        self.risk.record(sig.ts)

        # PR3: if a trader is wired in, hand off the FIRE for execution
        # and surface the trade outcome on the alert record + Telegram.
        if self.trader is not None:
            skip_reason: Optional[str] = None
            try:
                skip_reason = await self.trader.on_fire(sig, option)
            except Exception as e:  # noqa: BLE001
                log.exception("trader.on_fire raised")
                skip_reason = f"trader exception: {e}"
            record.trade_skip_reason = skip_reason
            record.traded = skip_reason is None
            # Persist the trade-outcome update so the alert row in the
            # store reflects whether a trade actually happened.
            if self.store is not None:
                try:
                    self.store.update_alert_outcome(
                        ts=record.ts,
                        traded=record.traded,
                        skip_reason=skip_reason,
                        record=record,
                    )
                except Exception:  # noqa: BLE001
                    log.exception("update_alert_outcome failed")
            if skip_reason and self.telegram is not None and getattr(
                self.telegram, "active", False
            ):
                try:
                    await self.telegram.send(
                        f"⚠️ <b>Trade skipped</b> ({sig.direction.value} "
                        f"{sig.strategy} @ SPY {sig.trigger_price:.2f})\n"
                        f"<i>{skip_reason}</i>"
                    )
                except Exception:  # noqa: BLE001
                    log.exception("Scalper skip-notice Telegram raised")

    async def manual_buy(
        self,
        *,
        right: str,
        quantity: int,
        trail_sl: bool = False,
        level_points: Optional[float] = None,
        strike_override: Optional[float] = None,
    ) -> dict:
        """Buy the current near-ATM SPY option from the chart controls."""
        if self.trader is None:
            return {"ok": False, "error": "trader not configured"}
        if not self._started:
            return {"ok": False, "error": "scalper engine stopped"}

        option_right = self._normalize_option_right(right)
        if option_right is None:
            return {"ok": False, "error": "side must be C/call or P/put"}

        price = self._latest_underlying_price()
        if price is None or price <= 0:
            return {"ok": False, "error": "no live SPY price available"}

        option, option_error = await self._pick_contract_with_retries(
            price,
            option_right,
            relax_liquidity=True,
            strike_override=strike_override,
        )
        if option is None:
            return {
                "ok": False,
                "error": option_error or "option snapshot unavailable",
            }

        direction = Direction.LONG if option_right == "C" else Direction.SHORT
        result = await self.trader.manual_buy_option(
            direction=direction,
            snapshot=option,
            quantity=quantity,
            underlying_price=price,
            vwap=self.feed.vwap.value,
            manual_trail_swings=bool(trail_sl),
            level_points=level_points,
        )
        result.setdefault("option", option)
        result.setdefault("underlying_price", price)
        return result

    async def manual_limit_buy(
        self,
        *,
        right: str,
        quantity: int,
        entry_underlying_price: float,
        underlying_stop: float,
        underlying_target1: float,
        trail_sl: bool = False,
        strike_override: Optional[float] = None,
    ) -> dict:
        """Create an app-managed SPY chart limit trigger for a manual option buy."""
        if self.trader is None:
            return {"ok": False, "error": "trader not configured"}
        if not self._started:
            return {"ok": False, "error": "scalper engine stopped"}

        option_right = self._normalize_option_right(right)
        if option_right is None:
            return {"ok": False, "error": "side must be C/call or P/put"}

        direction = Direction.LONG if option_right == "C" else Direction.SHORT
        try:
            entry = float(entry_underlying_price)
            stop = float(underlying_stop)
            target = float(underlying_target1)
            qty = int(quantity)
            strike = (
                float(strike_override)
                if strike_override is not None
                and str(strike_override).strip() != ""
                else None
            )
        except (TypeError, ValueError):
            return {"ok": False, "error": "entry, SL, TP, quantity, and strike must be numeric"}
        if qty <= 0:
            return {"ok": False, "error": "quantity must be >= 1"}
        if entry <= 0 or stop <= 0 or target <= 0:
            return {"ok": False, "error": "entry, SL, and TP must be positive SPY prices"}
        if direction == Direction.LONG:
            if not (stop < entry < target):
                return {"ok": False, "error": "call limit requires SL < entry < TP"}
        else:
            if not (target < entry < stop):
                return {"ok": False, "error": "put limit requires TP < entry < SL"}

        latest = self._latest_underlying_price()
        if latest is None or latest <= 0:
            return {"ok": False, "error": "no live SPY price available"}
        if direction == Direction.LONG and entry > latest:
            return {"ok": False, "error": "call limit entry must be at or below current SPY"}
        if direction == Direction.SHORT and entry < latest:
            return {"ok": False, "error": "put limit entry must be at or above current SPY"}

        max_manual = max(int(getattr(self.cfg, "scalper_manual_max_trade_contracts", 10)), 1)
        if qty > max_manual:
            return {
                "ok": False,
                "error": f"quantity {qty} exceeds manual max contracts {max_manual}",
                "max_contracts": max_manual,
            }
        if any(p.direction == direction and not p.closed for p in self.trader.open_positions):
            return {"ok": False, "error": f"already open {direction.value} position"}
        if any(o.direction == direction and o.status == "PENDING" for o in self._pending_manual_limits.values()):
            return {"ok": False, "error": f"already pending {direction.value} manual limit"}

        order = ManualLimitOrder(
            id=uuid.uuid4().hex[:8],
            created_ts=datetime.now(ET),
            right=option_right,
            direction=direction,
            quantity=qty,
            entry_underlying_price=entry,
            underlying_stop=stop,
            underlying_target1=target,
            strike_override=strike,
            trail_sl=bool(trail_sl),
            reason="Manual chart limit",
        )
        self._pending_manual_limits[order.id] = order
        order.last_underlying = latest
        log.info(
            "manual chart limit armed id=%s %s qty=%d entry=%.2f SL=%.2f TP=%.2f",
            order.id,
            order.direction.value,
            order.quantity,
            order.entry_underlying_price,
            order.underlying_stop,
            order.underlying_target1,
        )
        if latest is not None and self._manual_limit_triggered(order, latest, latest):
            order.status = "TRIGGERING"
            order.trigger_ts = datetime.now(ET)
            try:
                asyncio.get_running_loop().create_task(
                    self._execute_manual_limit(order.id, latest)
                )
            except RuntimeError:
                order.status = "REJECTED"
                order.error = "no running event loop"
        return {"ok": True, "action": "PLACE_LIMIT", "order": order.to_dict()}

    def cancel_manual_limits(self, order_id: Optional[str] = None) -> dict:
        ids = [str(order_id)] if order_id else list(self._pending_manual_limits)
        cancelled: list[dict] = []
        for oid in ids:
            order = self._pending_manual_limits.get(oid)
            if not order or order.status != "PENDING":
                continue
            order.status = "CANCELLED"
            cancelled.append(order.to_dict())
            self._pending_manual_limits.pop(oid, None)
        return {"ok": True, "cancelled": cancelled, "remaining": self.pending_manual_limits_snapshot()}

    def pending_manual_limits_snapshot(self) -> list[dict]:
        return [
            o.to_dict()
            for o in self._pending_manual_limits.values()
            if o.status in ("PENDING", "TRIGGERING")
        ]

    async def manual_strike_choices(self, right: str = "C") -> dict:
        """Return nearby SPY option strikes for the manual order picker."""
        option_right = self._normalize_option_right(right)
        if option_right is None:
            return {"ok": False, "error": "side must be C/call or P/put"}
        price = self._latest_underlying_price()
        if price is None or price <= 0:
            return {"ok": False, "error": "no live SPY price available"}
        chain_params = await self._ensure_chain_params()
        if not chain_params:
            return {"ok": False, "error": "no option chain returned"}

        today = datetime.utcnow().date()

        def _dte(yyyymmdd: str) -> int:
            try:
                d = datetime.strptime(yyyymmdd, "%Y%m%d").date()
            except ValueError:
                return -1
            return (d - today).days

        expiries = [(e, _dte(e)) for e in chain_params.get("expirations", [])]
        expiries = [
            (e, d) for e, d in expiries
            if 0 <= d <= int(getattr(self.cfg, "scalper_dte_max", 1))
        ]
        expiry = None
        dte = None
        if expiries:
            expiry, dte = min(
                expiries,
                key=lambda t: abs(t[1] - int(getattr(self.cfg, "scalper_dte_target", 0))),
            )

        strikes = sorted(float(s) for s in chain_params.get("strikes", []) or [])
        if not strikes:
            return {"ok": False, "error": "option chain has no strikes"}
        max_drift = max(
            float(getattr(self.cfg, "scalper_manual_strike_picker_max_drift_pct", 0.03)),
            0.001,
        )
        max_count = max(
            int(getattr(self.cfg, "scalper_manual_strike_picker_count", 31)),
            5,
        )
        near = [
            s for s in strikes
            if abs(s - float(price)) / max(abs(float(price)), 1e-9) <= max_drift
        ]
        if not near:
            near = sorted(strikes, key=lambda s: abs(s - float(price)))[:max_count]
        else:
            near = sorted(near, key=lambda s: abs(s - float(price)))[:max_count]
        near = sorted(near)

        auto_option, _ = self._cached_contract(float(price), option_right)
        auto_strike = auto_option.get("strike") if auto_option else None
        return {
            "ok": True,
            "symbol": self.cfg.scalper_symbol,
            "right": option_right,
            "underlying_price": float(price),
            "expiry": expiry,
            "dte": dte,
            "auto_strike": auto_strike,
            "trading_class": chain_params.get("trading_class"),
            "strikes": near,
        }

    @staticmethod
    def _manual_limit_triggered(order: ManualLimitOrder, low: float, high: float) -> bool:
        entry = float(order.entry_underlying_price)
        if order.direction == Direction.LONG:
            return float(low) <= entry
        return float(high) >= entry

    def _check_pending_manual_limits(self, bar: Bar) -> None:
        if not self._pending_manual_limits:
            return
        for order in list(self._pending_manual_limits.values()):
            if order.status != "PENDING":
                continue
            order.last_underlying = float(bar.close)
            if not self._manual_limit_triggered(order, float(bar.low), float(bar.high)):
                continue
            order.status = "TRIGGERING"
            order.trigger_ts = bar.ts
            try:
                asyncio.get_running_loop().create_task(
                    self._execute_manual_limit(order.id, float(order.entry_underlying_price))
                )
            except RuntimeError:
                order.status = "REJECTED"
                order.error = "no running event loop"

    async def _execute_manual_limit(self, order_id: str, trigger_price: float) -> None:
        order = self._pending_manual_limits.get(order_id)
        if order is None:
            return
        planned_entry = float(order.entry_underlying_price)
        latest_price = self._latest_underlying_price()
        if latest_price is None or latest_price <= 0:
            latest_price = trigger_price
        order.last_underlying = latest_price
        if order.direction == Direction.LONG:
            if latest_price <= float(order.underlying_stop):
                order.status = "REJECTED"
                order.error = "SPY moved through chart SL before limit execution"
                log.info("manual chart limit rejected id=%s: %s", order.id, order.error)
                return
            if latest_price >= float(order.underlying_target1):
                order.status = "REJECTED"
                order.error = "SPY reached chart TP before limit execution"
                log.info("manual chart limit rejected id=%s: %s", order.id, order.error)
                return
        else:
            if latest_price >= float(order.underlying_stop):
                order.status = "REJECTED"
                order.error = "SPY moved through chart SL before limit execution"
                log.info("manual chart limit rejected id=%s: %s", order.id, order.error)
                return
            if latest_price <= float(order.underlying_target1):
                order.status = "REJECTED"
                order.error = "SPY reached chart TP before limit execution"
                log.info("manual chart limit rejected id=%s: %s", order.id, order.error)
                return
        try:
            option, option_error = await self._pick_contract_with_retries(
                planned_entry,
                order.right,
                relax_liquidity=True,
                strike_override=order.strike_override,
            )
            if option is None:
                order.status = "REJECTED"
                order.error = option_error or "option snapshot unavailable"
                log.info("manual chart limit rejected id=%s: %s", order.id, order.error)
                return

            result = await self.trader.manual_buy_option(
                direction=order.direction,
                snapshot=option,
                quantity=order.quantity,
                underlying_price=planned_entry,
                vwap=self.feed.vwap.value,
                manual_trail_swings=bool(order.trail_sl),
                underlying_stop=order.underlying_stop,
                underlying_target1=order.underlying_target1,
                reason=(
                    f"Manual chart LIMIT {order.direction.value} "
                    f"entry {order.entry_underlying_price:.2f}"
                ),
            )
            if result.get("ok"):
                order.status = "FILLED"
                log.info("manual chart limit filled id=%s position=%s", order.id, result.get("position", {}).get("id"))
                self._pending_manual_limits.pop(order.id, None)
            else:
                order.status = "REJECTED"
                order.error = str(result.get("error") or "manual limit rejected")
                log.info("manual chart limit rejected id=%s: %s", order.id, order.error)
        except Exception as exc:  # noqa: BLE001
            log.exception("manual chart limit execution failed")
            order.status = "REJECTED"
            order.error = str(exc)

    def _compute_chart_fibonacci_levels(self) -> Optional[dict]:
        """Build chart-only Fibonacci retracements for the live 1m chart."""
        if not getattr(self.cfg, "scalper_fib_enabled", True):
            return None

        primary_source = (
            getattr(
                self.cfg,
                "scalper_fib_primary_timeframe",
                getattr(self.cfg, "scalper_fib_source_timeframe", "5m"),
            )
            or "5m"
        ).strip().lower()
        context_source = (
            getattr(self.cfg, "scalper_fib_context_timeframe", "15m") or ""
        ).strip().lower()

        if bool(getattr(self.cfg, "scalper_fib_stateful", True)):
            groups = [self._chart_fib_group_stateful(primary_source, "primary")]
            if context_source and context_source != primary_source:
                groups.append(self._chart_fib_group_stateful(context_source, "context"))
        else:
            groups = [self._compute_chart_fib_group(primary_source, "primary")]
            if context_source and context_source != primary_source:
                groups.append(self._compute_chart_fib_group(context_source, "context"))

        ready_groups = [g for g in groups if g.get("ready")]
        primary = next((g for g in groups if g.get("role") == "primary"), groups[0])
        active = primary if primary.get("ready") else (ready_groups[0] if ready_groups else primary)
        reason = "; ".join(
            f"{g.get('source_timeframe')}:{g.get('reason')}"
            for g in groups
            if not g.get("ready") and g.get("reason")
        )
        return {
            "enabled": True,
            "stateful": bool(getattr(self.cfg, "scalper_fib_stateful", True)),
            "ready": bool(ready_groups),
            "reason": None if ready_groups else (reason or "no valid fib swing"),
            "groups": groups,
            "source_timeframe": active.get("source_timeframe"),
            "lookback_bars": active.get("lookback_bars"),
            "swing": active.get("swing"),
            "levels": active.get("levels", []) if active.get("ready") else [],
        }

    @staticmethod
    def _chart_fib_role_key(role: str, source: str) -> str:
        return f"{role}:{source.strip().lower()}"

    def _chart_fib_swing_signature(self, swing: dict) -> tuple[str, str, str]:
        return (
            str(swing.get("direction") or ""),
            str(swing.get("high_ts") or ""),
            str(swing.get("low_ts") or ""),
        )

    def _chart_fib_quality_score(self, swing: dict, macro_trend: str) -> float:
        size = float(swing.get("size_points") or 0.0)
        bonus = max(
            float(getattr(self.cfg, "scalper_fib_macro_alignment_quality_bonus", 2.0)),
            0.0,
        )
        desired = self._chart_fib_desired_direction(macro_trend)
        direction = str(swing.get("direction") or "")
        extra = bonus if desired and direction == desired else 0.0
        return size + extra

    def _chart_fib_should_replace_swing(
        self,
        active_swing: dict,
        new_swing: dict,
        macro_trend: str,
        *,
        active_cycle_was_stale: bool = False,
    ) -> bool:
        min_imp = max(
            float(getattr(self.cfg, "scalper_fib_replacement_min_quality_improvement", 1.0)),
            0.0,
        )
        relax = max(
            float(getattr(self.cfg, "scalper_fib_stale_replacement_quality_relaxation", 0.5)),
            0.0,
        )
        old_q = float(active_swing.get("quality_score") or self._chart_fib_quality_score(active_swing, macro_trend))
        new_q = self._chart_fib_quality_score(new_swing, macro_trend)
        if new_q >= old_q + min_imp:
            return True
        old_age = int(active_swing.get("age_bars") or 999)
        new_age = int(new_swing.get("age_bars") or 999)
        if (
            str(new_swing.get("direction")) == str(active_swing.get("direction"))
            and new_age < old_age
        ):
            return True
        desired = self._chart_fib_desired_direction(macro_trend)
        if desired:
            new_d = str(new_swing.get("direction") or "")
            old_d = str(active_swing.get("direction") or "")
            new_match = new_d == desired
            old_match = old_d == desired
            if new_match and not old_match:
                return True
        if active_cycle_was_stale:
            same = str(new_swing.get("direction")) == str(active_swing.get("direction"))
            if same and new_age < old_age and new_q >= old_q - relax:
                return True
        return False

    def _chart_fib_max_absolute_age_cap(self, role: str) -> int:
        if role == "context":
            v = int(getattr(self.cfg, "scalper_fib_context_max_absolute_age_bars", 0) or 0)
        else:
            v = int(getattr(self.cfg, "scalper_fib_primary_max_absolute_age_bars", 0) or 0)
        if v <= 0:
            v = int(getattr(self.cfg, "scalper_fib_max_absolute_age_bars", 0) or 0)
        return max(v, 0)

    def _chart_fib_hard_invalidation_threshold(
        self,
        direction: str,
        high: float,
        low: float,
        atr: Optional[float],
    ) -> tuple[float, float]:
        """Returns (threshold_price, buffer) for debug; invalidation is close vs threshold."""
        buf_pts = max(float(getattr(self.cfg, "scalper_fib_invalidation_buffer_points", 0.1)), 0.0)
        buf_atr = max(float(getattr(self.cfg, "scalper_fib_invalidation_buffer_atr_mult", 0.25)), 0.0) * (
            atr or 0.0
        )
        buf = buf_pts + buf_atr
        if str(direction) == "up":
            return (float(low) - buf, buf)
        return (float(high) + buf, buf)

    def _chart_fib_extended_hint(
        self,
        direction: str,
        latest_close: float,
        high: float,
        low: float,
    ) -> bool:
        """Informational only — price past 0% extension; does NOT invalidate."""
        max_ext = max(
            float(getattr(self.cfg, "scalper_fib_max_extension_beyond_zero_points", 0.50)),
            0.0,
        )
        px = float(latest_close)
        if str(direction) == "up":
            return px > float(high) + max_ext
        return px < float(low) - max_ext

    def _chart_fib_buffered_price_break(
        self,
        direction: str,
        latest_close: float,
        high: float,
        low: float,
        atr: Optional[float],
    ) -> bool:
        """Hard-invalid active Fib only when close breaks 100% retracement (+buffer).

        Up swing: invalidate iff close < swing_low - buffer.
        Down swing: invalidate iff close > swing_high + buffer.
        Does NOT invalidate when price extends beyond 0% (see fib_debug extended_beyond_zero).
        """
        if not bool(getattr(self.cfg, "scalper_fib_invalidate_if_breaks_100", True)):
            return False
        buf_pts = max(float(getattr(self.cfg, "scalper_fib_invalidation_buffer_points", 0.1)), 0.0)
        buf_atr = max(float(getattr(self.cfg, "scalper_fib_invalidation_buffer_atr_mult", 0.25)), 0.0) * (
            atr or 0.0
        )
        buf = buf_pts + buf_atr
        px = float(latest_close)
        if str(direction) == "up":
            return px < float(low) - buf
        return px > float(high) + buf

    def _chart_fib_attempt(self, source: str, role: str, *, legacy_price_checks: bool) -> dict:
        bars = self._chart_fib_source_bars(source)
        lookback = max(int(getattr(self.cfg, "scalper_fib_lookback_bars", 20)), 2)
        left = max(int(getattr(self.cfg, "scalper_fib_pivot_left_bars", 2)), 1)
        right = max(int(getattr(self.cfg, "scalper_fib_pivot_right_bars", 2)), 1)
        min_needed = left + right + 2
        base = {
            "enabled": True,
            "ready": False,
            "role": role,
            "source_timeframe": source,
            "lookback_bars": lookback,
            "pivot_left_bars": left,
            "pivot_right_bars": right,
            "style": "context" if role == "context" else "actionable",
            "levels": [],
        }
        if len(bars) < min_needed:
            base["reason"] = f"only {len(bars)} {source} bars cached; need >={min_needed}"
            return base

        window = bars[-lookback:]
        macro_trend = self._chart_fib_macro_trend()
        desired = self._chart_fib_desired_direction(macro_trend)
        use_pivots = bool(getattr(self.cfg, "scalper_fib_use_pivots", True))
        swing = (
            self._find_chart_confirmed_fib_swing(window, left, right, desired)
            if use_pivots
            else self._find_chart_window_extreme_fib_swing(window, desired)
        )
        if swing is None:
            base.update({
                "reason": (
                    f"no confirmed {desired or 'impulse'} pivot swing"
                    if use_pivots
                    else f"no {desired or 'window'} swing"
                ),
                "macro_trend": macro_trend,
            })
            return base

        direction = str(swing["direction"])
        if desired and direction != desired:
            base.update({
                "reason": f"macro regime contradicts {direction} swing",
                "macro_trend": macro_trend,
            })
            return base

        hi_bar = swing["high_bar"]
        lo_bar = swing["low_bar"]
        high = float(hi_bar.high)
        low = float(lo_bar.low)
        size = high - low
        if size <= 0:
            base["reason"] = "degenerate swing"
            return base

        atr = self._chart_fib_atr(window)
        min_points = max(float(getattr(self.cfg, "scalper_fib_min_swing_points", 1.0)), 0.0)
        min_atr_mult = max(float(getattr(self.cfg, "scalper_fib_min_swing_atr_mult", 2.5)), 0.0)
        min_size = max(min_points, (atr or 0.0) * min_atr_mult)
        if size < min_size:
            base.update({
                "reason": "swing_too_small",
                "macro_trend": macro_trend,
                "swing_size_points": round(size, 4),
                "min_swing_size_points": round(min_size, 4),
                "atr": round(atr, 4) if atr is not None else None,
            })
            return base

        terminal_idx = int(swing["high_idx"] if direction == "up" else swing["low_idx"])
        age_bars = max(len(window) - 1 - terminal_idx, 0)
        max_age = max(int(getattr(self.cfg, "scalper_fib_max_swing_age_bars", 12)), 1)
        if age_bars > max_age:
            base.update({
                "reason": "swing_too_old",
                "macro_trend": macro_trend,
                "swing_age_bars": age_bars,
                "max_swing_age_bars": max_age,
            })
            return base

        latest_close = float(window[-1].close)
        if legacy_price_checks:
            invalid_reason = self._chart_fib_invalid_reason(direction, latest_close, high, low)
        else:
            invalid_reason = None
            if self._chart_fib_buffered_price_break(direction, latest_close, high, low, atr):
                invalid_reason = "broke_100_retracement"
        if invalid_reason:
            base.update({
                "reason": invalid_reason,
                "macro_trend": macro_trend,
                "latest_close": latest_close,
            })
            return base

        levels = self._chart_fib_levels(direction, high, low, role)
        if not levels:
            base["reason"] = "no fib levels configured"
            return base

        swing_body = {
            "direction": direction,
            "source": swing.get("source", "pivot"),
            "high": high,
            "high_ts": hi_bar.ts.isoformat(),
            "low": low,
            "low_ts": lo_bar.ts.isoformat(),
            "size_points": round(size, 4),
            "age_bars": age_bars,
            "terminal_ts": (
                hi_bar.ts.isoformat() if direction == "up" else lo_bar.ts.isoformat()
            ),
        }
        swing_body["quality_score"] = round(
            self._chart_fib_quality_score(swing_body, macro_trend), 4
        )

        base.update({
            "ready": True,
            "reason": None,
            "macro_trend": macro_trend,
            "context_only": macro_trend == "NEUTRAL",
            "atr": round(atr, 4) if atr is not None else None,
            "min_swing_size_points": round(min_size, 4),
            "swing_age_bars": age_bars,
            "swing": swing_body,
            "levels": levels,
        })
        return base

    def _chart_fib_previous_swing_attempt(self, source: str, role: str) -> dict:
        """Find the most recent older valid Fib swing for chart fallback.

        This is used only when the newest/current swing is not drawable yet
        and no active stateful Fib exists. It lets the chart keep useful
        prior structure instead of going blank during pivot confirmation.
        """
        if not bool(getattr(self.cfg, "scalper_fib_use_previous_swing_fallback", True)):
            return {"ready": False, "reason": "previous_swing_fallback_disabled"}

        bars = self._chart_fib_source_bars(source)
        regular_lookback = max(int(getattr(self.cfg, "scalper_fib_lookback_bars", 20)), 2)
        fallback_lookback = max(
            int(getattr(self.cfg, "scalper_fib_fallback_lookback_bars", 80)),
            regular_lookback + 1,
        )
        left = max(int(getattr(self.cfg, "scalper_fib_pivot_left_bars", 2)), 1)
        right = max(int(getattr(self.cfg, "scalper_fib_pivot_right_bars", 2)), 1)
        min_needed = left + right + 2
        base = {
            "enabled": True,
            "ready": False,
            "role": role,
            "source_timeframe": source,
            "lookback_bars": regular_lookback,
            "fallback_lookback_bars": fallback_lookback,
            "pivot_left_bars": left,
            "pivot_right_bars": right,
            "style": "context" if role == "context" else "actionable",
            "levels": [],
            "fallback": True,
        }
        if len(bars) < min_needed:
            base["reason"] = f"only {len(bars)} {source} bars cached; need >={min_needed}"
            return base

        window = bars[-fallback_lookback:]
        macro_trend = self._chart_fib_macro_trend()
        desired = self._chart_fib_desired_direction(macro_trend)
        use_pivots = bool(getattr(self.cfg, "scalper_fib_use_pivots", True))
        candidates = (
            self._chart_confirmed_fib_swing_candidates(window, left, right, desired)
            if use_pivots
            else [
                s for s in [self._find_chart_window_extreme_fib_swing(window, desired)]
                if s is not None
            ]
        )
        if not candidates:
            base.update({
                "reason": (
                    f"no previous confirmed {desired or 'impulse'} pivot swing"
                    if use_pivots
                    else f"no previous {desired or 'window'} swing"
                ),
                "macro_trend": macro_trend,
            })
            return base

        atr = self._chart_fib_atr(window)
        min_points = max(float(getattr(self.cfg, "scalper_fib_min_swing_points", 1.0)), 0.0)
        min_atr_mult = max(float(getattr(self.cfg, "scalper_fib_min_swing_atr_mult", 2.5)), 0.0)
        min_size = max(min_points, (atr or 0.0) * min_atr_mult)
        max_age = max(
            int(getattr(self.cfg, "scalper_fib_fallback_max_age_bars", fallback_lookback)),
            1,
        )

        latest_close = float(window[-1].close)
        rejects: list[str] = []
        for swing in candidates:
            direction = str(swing["direction"])
            if desired and direction != desired:
                rejects.append(f"contradicts_macro:{direction}")
                continue

            hi_bar = swing["high_bar"]
            lo_bar = swing["low_bar"]
            high = float(hi_bar.high)
            low = float(lo_bar.low)
            size = high - low
            if size <= 0:
                rejects.append("degenerate")
                continue
            if size < min_size:
                rejects.append(f"too_small:{size:.2f}<{min_size:.2f}")
                continue

            terminal_idx = int(swing["high_idx"] if direction == "up" else swing["low_idx"])
            age_bars = max(len(window) - 1 - terminal_idx, 0)
            if age_bars > max_age:
                rejects.append(f"too_old:{age_bars}>{max_age}")
                continue

            if self._chart_fib_buffered_price_break(direction, latest_close, high, low, atr):
                rejects.append("broke_100_retracement")
                continue

            levels = self._chart_fib_levels(direction, high, low, role)
            if not levels:
                rejects.append("no_levels")
                continue

            swing_body = {
                "direction": direction,
                "source": f"previous_{swing.get('source', 'pivot')}",
                "high": high,
                "high_ts": hi_bar.ts.isoformat(),
                "low": low,
                "low_ts": lo_bar.ts.isoformat(),
                "size_points": round(size, 4),
                "age_bars": age_bars,
                "terminal_ts": (
                    hi_bar.ts.isoformat() if direction == "up" else lo_bar.ts.isoformat()
                ),
            }
            swing_body["quality_score"] = round(
                self._chart_fib_quality_score(swing_body, macro_trend), 4
            )
            base.update({
                "ready": True,
                "reason": "previous_swing_fallback",
                "macro_trend": macro_trend,
                "context_only": macro_trend == "NEUTRAL",
                "atr": round(atr, 4) if atr is not None else None,
                "min_swing_size_points": round(min_size, 4),
                "swing_age_bars": age_bars,
                "fallback_max_age_bars": max_age,
                "fallback_candidates_checked": len(rejects) + 1,
                "swing": swing_body,
                "levels": levels,
            })
            return base

        base.update({
            "reason": "no_valid_previous_swing",
            "macro_trend": macro_trend,
            "atr": round(atr, 4) if atr is not None else None,
            "min_swing_size_points": round(min_size, 4),
            "fallback_max_age_bars": max_age,
            "fallback_candidates_checked": len(candidates),
            "fallback_rejections": rejects[:6],
        })
        return base

    def _chart_fib_always_show_fallback(
        self,
        source: str,
        role: str,
        trigger_reason: str,
    ) -> Optional[dict]:
        """Chart-only fallback ladder so Fib levels stay visible.

        These fallbacks deliberately mark ``confluence_eligible=False``. They
        are useful visual context, but they are not confirmed pivot swings.
        """
        if not bool(getattr(self.cfg, "scalper_fib_always_show", True)):
            return None

        bars = sorted(self._chart_fib_source_bars(source), key=lambda b: b.ts)
        if len(bars) < 2:
            return None

        fallback_lookback = max(
            int(getattr(self.cfg, "scalper_fib_fallback_lookback_bars", 80)),
            2,
        )
        min_range = max(
            float(getattr(self.cfg, "scalper_fib_fallback_min_range_points", 0.50)),
            0.0,
        )
        macro_trend = self._chart_fib_macro_trend()
        desired = self._chart_fib_desired_direction(macro_trend)
        rejects: list[str] = []

        def rth_day(bar: Bar) -> Optional[Any]:
            ts = bar.ts.astimezone(ET) if bar.ts.tzinfo else bar.ts.replace(tzinfo=ET)
            if RTH_OPEN < ts.time() <= RTH_CLOSE:
                return ts.date()
            return None

        sessions: dict[Any, list[Bar]] = {}
        for bar in bars:
            day = rth_day(bar)
            if day is not None:
                sessions.setdefault(day, []).append(bar)
        session_days = sorted(sessions)

        def build_range(
            chunk: list[Bar],
            *,
            fallback_kind: str,
            status: str,
            ignore_min_range: bool = False,
        ) -> Optional[dict]:
            if len(chunk) < 2:
                rejects.append(f"{fallback_kind}:not_enough_bars")
                return None
            chunk = sorted(chunk, key=lambda b: b.ts)
            hi_idx = max(range(len(chunk)), key=lambda i: float(chunk[i].high))
            lo_idx = min(range(len(chunk)), key=lambda i: float(chunk[i].low))
            hi_bar = chunk[hi_idx]
            lo_bar = chunk[lo_idx]
            high = float(hi_bar.high)
            low = float(lo_bar.low)
            size = high - low
            if size <= 0:
                rejects.append(f"{fallback_kind}:degenerate")
                return None
            range_below_min = size < min_range
            if range_below_min and not ignore_min_range:
                rejects.append(f"{fallback_kind}:range_too_small:{size:.2f}<{min_range:.2f}")
                return None

            direction = desired or ("up" if lo_idx <= hi_idx else "down")
            levels = self._chart_fib_levels(direction, high, low, role)
            if not levels:
                rejects.append(f"{fallback_kind}:no_levels")
                return None

            terminal = hi_bar if direction == "up" else lo_bar
            swing_body = {
                "direction": direction,
                "source": fallback_kind,
                "high": high,
                "high_ts": hi_bar.ts.isoformat(),
                "low": low,
                "low_ts": lo_bar.ts.isoformat(),
                "size_points": round(size, 4),
                "age_bars": max(len(chunk) - 1 - (hi_idx if direction == "up" else lo_idx), 0),
                "terminal_ts": terminal.ts.isoformat(),
                "quality_score": round(size, 4),
                "range_below_min": range_below_min,
            }
            return {
                "enabled": True,
                "ready": True,
                "role": role,
                "source_timeframe": source,
                "lookback_bars": len(chunk),
                "style": "context" if role == "context" or fallback_kind != "lookback_range" else "actionable",
                "levels": levels,
                "reason": f"{fallback_kind}_fallback",
                "fallback": True,
                "fallback_kind": fallback_kind,
                "fallback_trigger_reason": trigger_reason,
                "fib_status": status,
                "macro_trend": macro_trend,
                "macro_downgraded": macro_trend == "NEUTRAL",
                "context_only": True,
                "confluence_eligible": False,
                "min_range_points": round(min_range, 4),
                "range_below_min": range_below_min,
                "source_bar_count": len(bars),
                "fallback_rejections": rejects[:6],
                "swing": swing_body,
            }

        if (
            bool(getattr(self.cfg, "scalper_fib_allow_session_range_fallback", True))
            and session_days
        ):
            out = build_range(
                sessions[session_days[-1]],
                fallback_kind="session_range",
                status="SESSION_RANGE",
            )
            if out is not None:
                return out

        if (
            bool(getattr(self.cfg, "scalper_fib_allow_previous_session_fallback", True))
            and len(session_days) >= 2
        ):
            out = build_range(
                sessions[session_days[-2]],
                fallback_kind="previous_session_range",
                status="PREVIOUS_SESSION",
            )
            if out is not None:
                return out

        if bool(getattr(self.cfg, "scalper_fib_allow_lookback_range_fallback", True)):
            lookback = bars[-fallback_lookback:]
            out = build_range(
                lookback,
                fallback_kind="lookback_range",
                status="LOOKBACK_RANGE",
                ignore_min_range=True,
            )
            if out is not None:
                return out

        return None

    def _compute_chart_fib_group(self, source: str, role: str) -> dict:
        out = self._chart_fib_attempt(source, role, legacy_price_checks=True)
        if out.get("ready"):
            return out
        fallback = self._chart_fib_always_show_fallback(
            source, role, str(out.get("reason") or "candidate_not_ready")
        )
        return fallback if fallback is not None else out

    def _chart_fib_group_stateful(self, source: str, role: str) -> dict:
        """Stateful Fib: persist until buffered invalidation or confirmed replacement."""
        key = self._chart_fib_role_key(role, source)
        st = self._chart_fib_role_state.setdefault(key, _ChartFibRoleState())
        bars = self._chart_fib_source_bars(source)
        bar_len = len(bars)
        if st.last_source_bar_len < 0:
            st.last_source_bar_len = bar_len
            new_source_bar = False
        else:
            new_source_bar = bar_len > st.last_source_bar_len
            if new_source_bar:
                st.last_source_bar_len = bar_len

        lookback = max(int(getattr(self.cfg, "scalper_fib_lookback_bars", 20)), 2)
        window = bars[-lookback:] if len(bars) >= lookback else bars
        atr = self._chart_fib_atr(window) if len(window) >= 2 else None
        latest_close = float(window[-1].close) if window else float("nan")
        last_bar_ts = window[-1].ts.isoformat() if window else None

        macro_trend = self._chart_fib_macro_trend()
        min_disp = max(int(getattr(self.cfg, "scalper_fib_min_display_bars", 6)), 0)
        grace = max(int(getattr(self.cfg, "scalper_fib_stale_grace_bars", 4)), 0)
        confirm_need = max(int(getattr(self.cfg, "scalper_fib_replacement_confirm_bars", 2)), 1)
        abs_cap = self._chart_fib_max_absolute_age_cap(role)
        min_imp = max(
            float(getattr(self.cfg, "scalper_fib_replacement_min_quality_improvement", 1.0)),
            0.0,
        )

        def pack_dbg(
            *,
            fib_status: str,
            attempt_obj: dict,
            replacement_reason: Optional[str] = None,
            not_replaced_reason: Optional[str] = None,
        ) -> dict:
            active_sw = st.active_group.get("swing") if st.active_group else None
            active_sig_t = (
                self._chart_fib_swing_signature(active_sw) if active_sw else None
            )
            thr_px: Optional[float] = None
            buf_total: Optional[float] = None
            extended_hint: Optional[bool] = None
            if active_sw:
                thr_px, buf_total = self._chart_fib_hard_invalidation_threshold(
                    str(active_sw.get("direction") or "up"),
                    float(active_sw["high"]),
                    float(active_sw["low"]),
                    atr,
                )
                extended_hint = self._chart_fib_extended_hint(
                    str(active_sw.get("direction") or "up"),
                    latest_close,
                    float(active_sw["high"]),
                    float(active_sw["low"]),
                )
            bars_since_act = (
                bar_len - st.activation_bar_len
                if st.active_group and st.activation_bar_len > 0
                else None
            )
            min_rem = (
                max(0, min_disp - (bars_since_act or 0))
                if st.active_group and min_disp > 0 and bars_since_act is not None
                else None
            )
            grace_rem = max(0, grace - st.minor_fail_streak) if st.active_group else None
            aq = (
                float(active_sw.get("quality_score") or 0.0)
                if active_sw
                else None
            )
            nq = None
            if attempt_obj.get("swing"):
                nq = float(
                    attempt_obj["swing"].get("quality_score")
                    or self._chart_fib_quality_score(attempt_obj["swing"], macro_trend)
                )
            return {
                "role": role,
                "source_timeframe": source,
                "fib_status": fib_status,
                "active_swing_signature": "|".join(active_sig_t) if active_sig_t else None,
                "pending_swing_signature": "|".join(st.pending_sig) if st.pending_sig else None,
                "pending_confirm_bars": f"{st.confirm_source_bars}/{confirm_need}",
                "minor_fail_streak": st.minor_fail_streak,
                "source_bar_count": bar_len,
                "last_source_bar_time": last_bar_ts,
                "min_display_remaining_bars": min_rem,
                "stale_grace_remaining_bars": grace_rem,
                "hard_invalidation_price": round(thr_px, 4) if thr_px is not None else None,
                "invalidation_buffer": round(buf_total, 4) if buf_total is not None else None,
                "latest_close": round(latest_close, 4) if window else None,
                "extended_beyond_zero_hint": extended_hint,
                "max_absolute_age_cap_bars": abs_cap if abs_cap > 0 else None,
                "bars_since_activation": bars_since_act,
                "macro_trend": macro_trend,
                "active_quality_score": round(aq, 4) if aq is not None else None,
                "candidate_quality_score": round(nq, 4) if nq is not None else None,
                "replacement_min_quality_delta": min_imp,
                "replacement_reason": replacement_reason,
                "not_replaced_reason": not_replaced_reason,
                "attempt_ready": bool(attempt_obj.get("ready")),
                "attempt_reason": attempt_obj.get("reason"),
                "active_cycle_was_stale": st.minor_fail_streak > 0,
            }

        def decorate(
            out: dict,
            fib_status: str,
            *,
            attempt_obj: Optional[dict] = None,
            replacement_reason: Optional[str] = None,
            not_replaced_reason: Optional[str] = None,
        ) -> dict:
            out = dict(out)
            out["fib_status"] = fib_status
            out["stateful"] = True
            ao = attempt_obj if attempt_obj is not None else {}
            out["fib_debug"] = pack_dbg(
                fib_status=fib_status,
                attempt_obj=ao,
                replacement_reason=replacement_reason,
                not_replaced_reason=not_replaced_reason,
            )
            if bool(getattr(self.cfg, "scalper_fib_downgrade_to_context_on_macro_neutral", True)):
                if macro_trend == "NEUTRAL" and bool(
                    getattr(self.cfg, "scalper_fib_keep_on_macro_neutral", True)
                ):
                    out["style"] = "context"
                    out["macro_downgraded"] = True
            return out

        # Maximum lifetime since activation (overrides neutral keep)
        if (
            st.active_group
            and st.activation_bar_len > 0
            and abs_cap > 0
            and (bar_len - st.activation_bar_len) >= abs_cap
        ):
            st.active_group = None
            st.pending_sig = None
            st.confirm_source_bars = 0
            st.minor_fail_streak = 0
            st.activation_bar_len = 0
            attempt_blank = {"ready": False, "reason": "max_absolute_age_exceeded"}
            fallback = self._chart_fib_always_show_fallback(
                source, role, "max_absolute_age_exceeded"
            )
            if fallback is not None:
                return decorate(
                    fallback,
                    str(fallback.get("fib_status") or "RANGE_FALLBACK"),
                    attempt_obj=attempt_blank,
                    replacement_reason="always_show_fallback",
                    not_replaced_reason="max_absolute_age_exceeded",
                )
            return decorate(
                {
                    "enabled": True,
                    "ready": False,
                    "role": role,
                    "source_timeframe": source,
                    "lookback_bars": lookback,
                    "levels": [],
                    "reason": "max_absolute_age_exceeded",
                },
                "EXPIRED",
                attempt_obj=attempt_blank,
                replacement_reason=None,
                not_replaced_reason="max_absolute_age_exceeded",
            )

        # Hard-invalid active overlay (buffered 100% break only)
        if st.active_group and st.active_group.get("swing"):
            sw = st.active_group["swing"]
            if self._chart_fib_buffered_price_break(
                str(sw.get("direction") or "up"),
                latest_close,
                float(sw["high"]),
                float(sw["low"]),
                atr,
            ):
                st.active_group = None
                st.pending_sig = None
                st.confirm_source_bars = 0
                st.minor_fail_streak = 0
                st.activation_bar_len = 0

        attempt = self._chart_fib_attempt(source, role, legacy_price_checks=False)

        def empty_base(reason: str, fib_status: str) -> dict:
            return decorate(
                {
                    "enabled": True,
                    "ready": False,
                    "role": role,
                    "source_timeframe": source,
                    "lookback_bars": lookback,
                    "levels": [],
                    "reason": reason,
                },
                fib_status,
                attempt_obj=attempt,
            )

        def adopt_previous_fallback(trigger_reason: str) -> Optional[dict]:
            prior = self._chart_fib_previous_swing_attempt(source, role)
            if not prior.get("ready") or not prior.get("levels"):
                return None
            if attempt.get("swing") and prior.get("swing"):
                if (
                    self._chart_fib_swing_signature(attempt["swing"])
                    == self._chart_fib_swing_signature(prior["swing"])
                ):
                    return None
            st.active_group = dict(prior)
            st.active_group["ready"] = True
            st.active_group["reason"] = trigger_reason
            st.activation_bar_len = bar_len
            st.minor_fail_streak = 0
            st.pending_sig = None
            st.confirm_source_bars = 0
            return decorate(
                dict(st.active_group),
                "PRIOR_FALLBACK",
                attempt_obj=attempt,
                replacement_reason="previous_swing_fallback",
                not_replaced_reason=trigger_reason,
            )

        def adopt_always_show_fallback(trigger_reason: str) -> Optional[dict]:
            fallback = self._chart_fib_always_show_fallback(source, role, trigger_reason)
            if fallback is None:
                return None
            return decorate(
                fallback,
                str(fallback.get("fib_status") or "RANGE_FALLBACK"),
                attempt_obj=attempt,
                replacement_reason="always_show_fallback",
                not_replaced_reason=trigger_reason,
            )

        # No attempt: keep active as STALE or expire
        if not attempt.get("ready"):
            reason = str(attempt.get("reason") or "candidate_not_ready")
            if st.active_group and st.active_group.get("levels") and new_source_bar:
                st.minor_fail_streak += 1
            if st.active_group and st.active_group.get("levels"):
                bars_since = bar_len - st.activation_bar_len
                can_drop = st.minor_fail_streak > grace and (
                    min_disp <= 0 or bars_since >= min_disp
                )
                if can_drop and bool(getattr(self.cfg, "scalper_fib_keep_on_macro_neutral", True)):
                    if macro_trend == "NEUTRAL":
                        can_drop = False
                if can_drop:
                    st.active_group = None
                    st.minor_fail_streak = 0
                    fallback = adopt_always_show_fallback(reason)
                    if fallback is not None:
                        return fallback
                    return empty_base(reason, "EXPIRED")
                stale = dict(st.active_group)
                stale["ready"] = True
                stale["reason"] = reason
                return decorate(stale, "STALE", attempt_obj=attempt)
            fallback = adopt_previous_fallback(reason)
            if fallback is not None:
                return fallback
            fallback = adopt_always_show_fallback(reason)
            if fallback is not None:
                return fallback
            return empty_base(reason, "EXPIRED")

        assert attempt.get("swing") is not None
        sig = self._chart_fib_swing_signature(attempt["swing"])

        # Re-affirmed same swing as active
        if st.active_group and st.active_group.get("swing"):
            if sig == self._chart_fib_swing_signature(st.active_group["swing"]):
                st.minor_fail_streak = 0
                merged = dict(attempt)
                merged["ready"] = True
                return decorate(
                    merged,
                    "ACTIVE",
                    attempt_obj=attempt,
                    replacement_reason="reaffirmed_same_swing",
                )

        stale_lane = st.minor_fail_streak > 0

        # Fresh adoption or replacement
        if st.active_group is None:
            if sig != st.pending_sig:
                st.pending_sig = sig
                st.confirm_source_bars = 0
            if new_source_bar and sig == st.pending_sig:
                st.confirm_source_bars += 1
            if st.confirm_source_bars >= confirm_need:
                st.active_group = dict(attempt)
                st.active_group["ready"] = True
                st.activation_bar_len = bar_len
                st.minor_fail_streak = 0
                st.pending_sig = None
                st.confirm_source_bars = 0
                return decorate(
                    dict(st.active_group),
                    "ACTIVE",
                    attempt_obj=attempt,
                    replacement_reason="initial_confirm_bars_met",
                )
            show_cand = bool(getattr(self.cfg, "scalper_fib_show_candidate_levels", False))
            if show_cand:
                cand = dict(attempt)
                cand["ready"] = True
                return decorate(
                    cand,
                    "WAITING_FOR_CONFIRMATION",
                    attempt_obj=attempt,
                    not_replaced_reason="awaiting_confirm_bars_no_active",
                )
            fallback = adopt_previous_fallback("candidate_not_confirmed")
            if fallback is not None:
                return fallback
            fallback = adopt_always_show_fallback("candidate_not_confirmed")
            if fallback is not None:
                return fallback
            return decorate(
                {
                    "enabled": True,
                    "ready": False,
                    "role": role,
                    "source_timeframe": source,
                    "lookback_bars": lookback,
                    "levels": [],
                    "reason": "candidate_not_confirmed",
                },
                "WAITING_FOR_CONFIRMATION",
                attempt_obj=attempt,
                not_replaced_reason="awaiting_confirm_bars_no_active",
            )

        # Active exists; new swing candidate
        rep = self._chart_fib_should_replace_swing(
            st.active_group["swing"],
            attempt["swing"],
            macro_trend,
            active_cycle_was_stale=stale_lane,
        )
        if not rep:
            old_q = float(
                st.active_group["swing"].get("quality_score")
                or self._chart_fib_quality_score(st.active_group["swing"], macro_trend)
            )
            new_q = self._chart_fib_quality_score(attempt["swing"], macro_trend)
            nr = (
                f"delta {new_q - old_q:.2f} < min_improvement {min_imp}"
                if new_q < old_q + min_imp
                else "replacement_rules_not_met"
            )
            stale = dict(st.active_group)
            stale["ready"] = True
            stale["reason"] = "candidate_quality_too_low"
            return decorate(
                stale,
                "ACTIVE",
                attempt_obj=attempt,
                not_replaced_reason=nr,
            )

        if sig != st.pending_sig:
            st.pending_sig = sig
            st.confirm_source_bars = 0
        if new_source_bar and sig == st.pending_sig:
            st.confirm_source_bars += 1
        if st.confirm_source_bars >= confirm_need:
            st.active_group = dict(attempt)
            st.active_group["ready"] = True
            st.activation_bar_len = bar_len
            st.minor_fail_streak = 0
            st.pending_sig = None
            st.confirm_source_bars = 0
            return decorate(
                dict(st.active_group),
                "ACTIVE",
                attempt_obj=attempt,
                replacement_reason="replacement_confirm_bars_met",
            )

        show_cand = bool(getattr(self.cfg, "scalper_fib_show_candidate_levels", False))
        if show_cand:
            cand = dict(attempt)
            cand["ready"] = True
            return decorate(
                cand,
                "WAITING_FOR_CONFIRMATION",
                attempt_obj=attempt,
                not_replaced_reason="awaiting_replacement_confirm",
            )
        stale = dict(st.active_group)
        stale["ready"] = True
        stale["reason"] = "candidate_not_confirmed"
        return decorate(
            stale,
            "WAITING_FOR_CONFIRMATION",
            attempt_obj=attempt,
            not_replaced_reason="awaiting_replacement_confirm",
        )

    def _chart_fib_source_bars(self, source: str) -> List[Bar]:
        s = (source or "15m").strip().lower()
        if s in ("5m", "5min", "5"):
            return list(self.feed.bars_5m)
        if s in ("15m", "15min", "15"):
            return list(self.signals.macro_trend.bars_15m)
        if s in ("1h", "60m", "60min", "hour"):
            return _aggregate_1h_from_5m(self.feed.bars_5m)
        return list(self.signals.macro_trend.bars_15m)

    def _chart_fib_macro_trend(self) -> str:
        try:
            macro = self.signals.macro_trend.last_result
            trend = getattr(macro, "trend", None)
            if trend:
                return str(trend)
        except Exception:  # noqa: BLE001
            pass
        return "NEUTRAL"

    def _chart_fib_desired_direction(self, macro_trend: str) -> Optional[str]:
        if not bool(getattr(self.cfg, "scalper_fib_use_macro_direction", True)):
            return None
        if macro_trend == "BULL_TREND":
            return "up"
        if macro_trend == "BEAR_TREND":
            return "down"
        return None

    @staticmethod
    def _chart_fib_atr(bars: List[Bar], period: int = 14) -> Optional[float]:
        if len(bars) < 2:
            return None
        true_ranges: list[float] = []
        prev_close: Optional[float] = None
        for bar in bars:
            high = float(bar.high)
            low = float(bar.low)
            tr = high - low
            if prev_close is not None:
                tr = max(tr, abs(high - prev_close), abs(low - prev_close))
            if tr > 0:
                true_ranges.append(tr)
            prev_close = float(bar.close)
        if not true_ranges:
            return None
        sample = true_ranges[-max(int(period), 1):]
        return sum(sample) / len(sample)

    def _find_chart_confirmed_fib_swing(
        self,
        window: List[Bar],
        left: int,
        right: int,
        desired: Optional[str],
    ) -> Optional[dict]:
        candidates = self._chart_confirmed_fib_swing_candidates(
            window, left, right, desired
        )
        return candidates[0] if candidates else None

    def _chart_confirmed_fib_swing_candidates(
        self,
        window: List[Bar],
        left: int,
        right: int,
        desired: Optional[str],
    ) -> list[dict]:
        """Return confirmed pivot swings, newest terminal pivot first."""
        pivots = self._chart_fib_pivots(window, left, right)
        if len(pivots) < 2:
            return []

        def build(prev: dict, terminal: dict) -> dict:
            direction = "up" if prev["kind"] == "low" else "down"
            low = prev if direction == "up" else terminal
            high = terminal if direction == "up" else prev
            return {
                "direction": direction,
                "high_bar": high["bar"],
                "low_bar": low["bar"],
                "high_idx": high["idx"],
                "low_idx": low["idx"],
                "source": "pivot",
            }

        out: list[dict] = []
        if desired == "up":
            for terminal in reversed([p for p in pivots if p["kind"] == "high"]):
                lows = [p for p in pivots if p["kind"] == "low" and p["idx"] < terminal["idx"]]
                if lows:
                    out.append(build(lows[-1], terminal))
            return out
        if desired == "down":
            for terminal in reversed([p for p in pivots if p["kind"] == "low"]):
                highs = [p for p in pivots if p["kind"] == "high" and p["idx"] < terminal["idx"]]
                if highs:
                    out.append(build(highs[-1], terminal))
            return out

        for terminal in reversed(pivots):
            prevs = [p for p in pivots if p["kind"] != terminal["kind"] and p["idx"] < terminal["idx"]]
            if prevs:
                out.append(build(prevs[-1], terminal))
        return out

    def _chart_fib_pivots(self, window: List[Bar], left: int, right: int) -> list[dict]:
        """Detect fractal pivot highs/lows in the window.

        A pivot LOW is a bar whose ``low`` is strictly less than the
        ``low`` of every neighbour (``left`` bars before, ``right``
        bars after). A pivot HIGH is the mirror.

        Wide-range "outside bars" can satisfy BOTH conditions at once.
        Without disambiguation that pollutes downstream swing selection:
        the same bar gets emitted twice with opposite kinds, and the
        builder may pair its high with a later low (or vice-versa) to
        produce a misleading swing. ``scalper_fib_pivot_collision_mode``
        chooses how to resolve those collisions:

            * ``"by_close"`` — use close-vs-midpoint as a tiebreaker.
              Close above mid => bullish tail => keep as pivot LOW.
              Close below mid => bearish tail => keep as pivot HIGH.
              Close exactly at mid => drop both (truly ambiguous).
            * ``"skip"``     — drop both. Conservative; treats a wide
              outside bar as not-a-pivot regardless.
            * ``"both"``     — emit both (legacy behaviour, kept as
              an opt-out for tests / regression comparisons).
        """
        mode = (
            getattr(self.cfg, "scalper_fib_pivot_collision_mode", "by_close")
            or "by_close"
        ).strip().lower()
        pivots: list[dict] = []
        for idx in range(left, len(window) - right):
            bar = window[idx]
            neighbors = window[idx - left:idx] + window[idx + 1:idx + right + 1]
            if not neighbors:
                continue
            low = float(bar.low)
            high = float(bar.high)
            is_low = all(low < float(n.low) for n in neighbors)
            is_high = all(high > float(n.high) for n in neighbors)
            if not (is_low or is_high):
                continue
            if is_low and is_high:
                # Outside-bar collision. Apply the configured policy.
                if mode == "both":
                    pivots.append({"kind": "low", "idx": idx, "bar": bar})
                    pivots.append({"kind": "high", "idx": idx, "bar": bar})
                    continue
                if mode == "skip":
                    continue
                # "by_close" (default): pick the side the close confirms.
                close = float(bar.close)
                midpoint = (high + low) / 2.0
                if close > midpoint:
                    pivots.append({"kind": "low", "idx": idx, "bar": bar})
                elif close < midpoint:
                    pivots.append({"kind": "high", "idx": idx, "bar": bar})
                # close == midpoint → truly ambiguous, drop both.
                continue
            if is_low:
                pivots.append({"kind": "low", "idx": idx, "bar": bar})
            else:  # is_high
                pivots.append({"kind": "high", "idx": idx, "bar": bar})
        return sorted(pivots, key=lambda p: p["idx"])

    @staticmethod
    def _find_chart_window_extreme_fib_swing(
        window: List[Bar],
        desired: Optional[str],
    ) -> Optional[dict]:
        hi_idx = max(range(len(window)), key=lambda i: float(window[i].high))
        lo_idx = min(range(len(window)), key=lambda i: float(window[i].low))
        if hi_idx == lo_idx:
            return None
        direction = "up" if lo_idx < hi_idx else "down"
        if desired and direction != desired:
            return None
        return {
            "direction": direction,
            "high_bar": window[hi_idx],
            "low_bar": window[lo_idx],
            "high_idx": hi_idx,
            "low_idx": lo_idx,
            "source": "window_extreme",
        }

    def _chart_fib_invalid_reason(
        self,
        direction: str,
        latest_close: float,
        high: float,
        low: float,
    ) -> Optional[str]:
        if bool(getattr(self.cfg, "scalper_fib_invalidate_if_breaks_100", True)):
            if direction == "up" and latest_close < low:
                return "broke_100_retracement"
            if direction == "down" and latest_close > high:
                return "broke_100_retracement"
        max_ext = max(
            float(getattr(self.cfg, "scalper_fib_max_extension_beyond_zero_points", 0.50)),
            0.0,
        )
        if direction == "up" and latest_close > high + max_ext:
            return "extended_too_far_beyond_zero"
        if direction == "down" and latest_close < low - max_ext:
            return "extended_too_far_beyond_zero"
        return None

    def _chart_fib_levels(
        self,
        direction: str,
        high: float,
        low: float,
        role: str,
    ) -> list[dict]:
        try:
            raw = [
                p.strip()
                for p in str(getattr(self.cfg, "scalper_fib_levels", "")).split(",")
                if p.strip()
            ]
            percents = [float(p) for p in raw] or [38.2, 50.0, 61.8, 78.6]
        except ValueError:
            percents = [38.2, 50.0, 61.8, 78.6]

        show_anchors = bool(getattr(self.cfg, "scalper_fib_show_anchors", False))
        show_23_6 = bool(getattr(self.cfg, "scalper_fib_show_23_6", False))
        if role == "context":
            allowed = {50.0, 61.8}
            if show_anchors:
                allowed.update({0.0, 100.0})
            percents = [p for p in percents if round(p, 1) in allowed]
        else:
            percents = [
                p for p in percents
                if show_anchors or (abs(p) > 1e-9 and abs(p - 100.0) > 1e-9)
            ]
            if not show_23_6:
                percents = [p for p in percents if abs(p - 23.6) > 1e-9]

        size = high - low
        levels = []
        for pct in percents:
            price = high - size * (pct / 100.0) if direction == "up" else low + size * (pct / 100.0)
            levels.append({
                "pct": pct,
                "price": round(float(price), 4),
                "label": _fib_label(pct),
            })
        return levels

    @staticmethod
    def _normalize_option_right(right: str) -> Optional[str]:
        value = str(right or "").strip().upper()
        if value in ("C", "CALL", "LONG"):
            return "C"
        if value in ("P", "PUT", "SHORT"):
            return "P"
        return None

    # ------------------------------------------------------------------ #
    # contract picker
    # ------------------------------------------------------------------ #
    async def _ensure_stock_qualified(self) -> Optional[Stock]:
        if getattr(self._stock, "conId", 0):
            return self._stock
        try:
            qualified = await self.client.ib.qualifyContractsAsync(self._stock)
        except Exception as e:  # noqa: BLE001
            log.warning("scalper stock qualify failed for %s: %s", self.cfg.scalper_symbol, e)
            return None
        if not qualified:
            log.warning("scalper stock qualify returned no contract for %s", self.cfg.scalper_symbol)
            return None
        self._stock = qualified[0]
        log.info(
            "scalper stock qualified: %s conId=%s primary=%s",
            self._stock.symbol,
            getattr(self._stock, "conId", None),
            getattr(self._stock, "primaryExchange", None),
        )
        return self._stock

    async def _ensure_chain_params(self) -> Optional[dict]:
        today = datetime.utcnow().date().isoformat()
        if self._chain_params is not None and self._chain_params_date == today:
            return self._chain_params
        async with self._chain_lock:
            if self._chain_params is not None and self._chain_params_date == today:
                return self._chain_params
            stock = await self._ensure_stock_qualified()
            if stock is None:
                return None
            try:
                self._chain_params = await self.client.get_option_chain_params(stock)
                self._chain_params_date = today
            except Exception as e:  # noqa: BLE001
                log.warning("scalper get_option_chain_params failed: %s", e)
                return None
            return self._chain_params

    def _latest_underlying_price(self) -> Optional[float]:
        try:
            if self.feed.bars_5s:
                return float(self.feed.bars_5s[-1].close)
        except Exception:  # noqa: BLE001
            return None
        return None

    def _option_dict_from_snapshot(self, snap) -> dict:
        return {
            "symbol": snap.symbol,
            "expiry": snap.expiry,
            "dte": snap.dte,
            "right": snap.right,
            "strike": snap.strike,
            "bid": snap.bid,
            "ask": snap.ask,
            "mid": snap.mid,
            "last": snap.last,
            "iv": snap.iv,
            "delta": snap.delta,
            "volume": snap.volume,
            "open_interest": snap.open_interest,
            "spread_pct": snap.spread_pct,
        }

    def _attach_option_debug(self, sig: FireSignal, option: dict) -> None:
        if sig.debug is None:
            sig.debug = {}
        try:
            bid = option.get("bid")
            ask = option.get("ask")
            spread_points = (
                float(ask) - float(bid)
                if bid is not None and ask is not None else None
            )
        except Exception:
            spread_points = None
        sig.debug.update({
            "option_symbol": (
                f"{option.get('symbol')} {option.get('expiry')} "
                f"{float(option.get('strike')):.2f}{option.get('right')}"
                if option.get("symbol") and option.get("expiry")
                and option.get("strike") is not None and option.get("right")
                else None
            ),
            "option_bid": option.get("bid"),
            "option_ask": option.get("ask"),
            "option_mid": option.get("mid"),
            "option_spread_pct": option.get("spread_pct"),
            "option_spread_points": spread_points,
        })

    def _store_option_cache(
        self,
        right: str,
        underlying_price: float,
        option: dict,
    ) -> None:
        self._option_cache[right] = {
            "option": dict(option),
            "underlying_price": float(underlying_price),
            "cached_at": datetime.now(ET),
        }
        self._option_cache_errors.pop(right, None)

    def _cached_contract(
        self,
        underlying_price: float,
        right: str,
    ) -> tuple[Optional[dict], Optional[str]]:
        entry = self._option_cache.get(right)
        if not entry:
            return None, "option cache empty"

        cached_at = entry.get("cached_at")
        age_s = (
            (datetime.now(ET) - cached_at).total_seconds()
            if isinstance(cached_at, datetime) else 999999.0
        )
        ttl_s = max(0.0, float(self.cfg.scalper_option_cache_ttl_s))
        if age_s > ttl_s:
            return None, f"option cache stale ({age_s:.0f}s > {ttl_s:.0f}s)"

        cached_underlying = float(entry.get("underlying_price") or 0.0)
        drift_pct = (
            abs(float(underlying_price) - cached_underlying)
            / max(abs(float(underlying_price)), 1e-9)
        )
        max_drift = max(
            0.0,
            float(self.cfg.scalper_option_cache_max_underlying_drift_pct),
        )
        if drift_pct > max_drift:
            return None, (
                f"option cache drift {drift_pct:.3%} > {max_drift:.3%}"
            )

        option = dict(entry["option"])
        option["cached"] = True
        option["cache_age_s"] = age_s
        option["cache_underlying_price"] = cached_underlying
        return option, None

    async def _option_prewarm_loop(self) -> None:
        await asyncio.sleep(1.0)
        while self._started:
            interval_s = max(5.0, float(self.cfg.scalper_option_prewarm_interval_s))
            try:
                eval_window = self._eval_window_now()
                if (
                    self.cfg.scalper_rth_only
                    and not eval_window.get("within_eval_window", False)
                ):
                    await asyncio.sleep(min(interval_s, 30.0))
                    continue

                price = self._latest_underlying_price()
                if price is None or price <= 0:
                    await asyncio.sleep(min(interval_s, 10.0))
                    continue

                await self._refresh_option_cache(price)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("scalper option prewarm failed: %s", e)
            await asyncio.sleep(interval_s)

    async def _refresh_option_cache(self, underlying_price: float) -> None:
        if self._option_cache_lock.locked():
            return
        async with self._option_cache_lock:
            rights = ("C", "P")
            results = await asyncio.gather(*[
                self._pick_contract_once(underlying_price, right)
                for right in rights
            ])
            for right, (option, error) in zip(rights, results):
                if option is not None:
                    self._store_option_cache(right, underlying_price, option)
                    log.debug(
                        "scalper option prewarm %s %.2f%s mid=%s age=0",
                        option.get("expiry"),
                        option.get("strike"),
                        option.get("right"),
                        option.get("mid"),
                    )
                elif error:
                    self._option_cache_errors[right] = error

    async def _pick_contract_with_retries(
        self,
        underlying_price: float,
        right: str,
        *,
        relax_liquidity: bool = False,
        strike_override: Optional[float] = None,
    ) -> tuple[Optional[dict], Optional[str]]:
        if strike_override is None and not relax_liquidity:
            cached, cache_error = self._cached_contract(underlying_price, right)
            if cached is not None:
                return cached, None
        else:
            cache_error = None

        attempts = max(1, int(getattr(self.cfg, "scalper_option_snapshot_retries", 0)) + 1)
        delay_s = max(0.0, float(getattr(self.cfg, "scalper_option_snapshot_retry_delay_s", 0.0)))
        last_error: Optional[str] = cache_error
        for attempt in range(1, attempts + 1):
            option, error = await self._pick_contract_once(
                underlying_price,
                right,
                relax_liquidity=relax_liquidity,
                strike_override=strike_override,
            )
            if option is not None:
                if not relax_liquidity and strike_override is None:
                    self._store_option_cache(right, underlying_price, option)
                return option, None
            last_error = error or "option snapshot unavailable"
            log.info(
                "scalper option snapshot attempt %d/%d failed for %s @ %.2f: %s",
                attempt,
                attempts,
                right,
                underlying_price,
                last_error,
            )
            if attempt < attempts and delay_s > 0:
                await asyncio.sleep(delay_s)
        return None, last_error

    async def _pick_contract_once(
        self,
        underlying_price: float,
        right: str,
        *,
        relax_liquidity: bool = False,
        strike_override: Optional[float] = None,
    ) -> tuple[Optional[dict], Optional[str]]:
        chain_params = await self._ensure_chain_params()
        if not chain_params:
            return None, "no option chain returned"
        if strike_override is not None:
            try:
                strike = float(strike_override)
            except (TypeError, ValueError):
                return None, "invalid strike override"
            try:
                snap = await self.client.option_snapshot_for_strike(
                    self._stock,
                    underlying_price=underlying_price,
                    right=right,
                    strike=strike,
                    dte_target=self.cfg.scalper_dte_target,
                    dte_min=0,
                    dte_max=self.cfg.scalper_dte_max,
                    wait_seconds=self.cfg.scalper_option_tick_wait_s,
                    chain_params=chain_params,
                )
            except Exception as e:  # noqa: BLE001
                log.warning("scalper option_snapshot_for_strike failed: %s", e)
                return None, f"option_snapshot_for_strike failed: {e}"
            if snap is None:
                return None, f"selected strike {strike:g}{right} unavailable"
            if snap.mid is None or snap.mid <= 0:
                return None, f"selected strike {strike:g}{right} has no usable mid"
            option = self._option_dict_from_snapshot(snap)
            option["strike_override"] = True
            return option, None
        min_oi = (
            0
            if relax_liquidity
            else max(int(getattr(self.cfg, "scalper_option_min_open_interest", 100)), 0)
        )
        selection_mode = (
            "liquidity"
            if relax_liquidity
            else str(getattr(self.cfg, "scalper_option_selection_mode", "delta"))
        )
        try:
            snap = await self.client.atm_option_snapshot(
                self._stock,
                underlying_price=underlying_price,
                right=right,
                dte_target=self.cfg.scalper_dte_target,
                dte_min=0,
                dte_max=self.cfg.scalper_dte_max,
                wait_seconds=self.cfg.scalper_option_tick_wait_s,
                chain_params=chain_params,
                liquidity_aware=not relax_liquidity,
                n_strike_candidates=max(
                    1,
                    int(getattr(self.cfg, "scalper_option_strike_candidates", 6)),
                ),
                max_strike_drift_pct=float(
                    getattr(self.cfg, "scalper_option_max_strike_drift_pct", 0.01)
                ),
                min_open_interest=min_oi,
                selection_mode=selection_mode,
                target_delta=float(getattr(self.cfg, "scalper_option_target_delta", 0.50)),
                max_spread_pct=self._normalise_pct(
                    getattr(self.cfg, "scalper_option_max_spread_pct", 8.0)
                ),
                max_spread_points=max(
                    float(getattr(self.cfg, "scalper_option_max_spread_cents", 0.0)),
                    0.0,
                ),
                min_volume=(
                    0
                    if relax_liquidity
                    else max(int(getattr(self.cfg, "scalper_option_min_volume", 0)), 0)
                ),
                delta_min=(
                    None
                    if relax_liquidity
                    else float(getattr(self.cfg, "scalper_option_delta_min", 0.0))
                ),
                delta_max=(
                    None
                    if relax_liquidity
                    else float(getattr(self.cfg, "scalper_option_delta_max", 1.0))
                ),
            )
        except Exception as e:  # noqa: BLE001
            log.warning("scalper atm_option_snapshot failed: %s", e)
            return None, f"atm_option_snapshot failed: {e}"
        if snap is None:
            return None, "atm_option_snapshot returned None"
        if snap.mid is None or snap.mid <= 0:
            return None, "option snapshot has no usable mid"
        return self._option_dict_from_snapshot(snap), None

    def _normalise_pct(self, value: float) -> float:
        value = float(value)
        return value / 100.0 if value > 1.0 else value

    def _option_liquidity_reject(self, option: Optional[dict]) -> Optional[str]:
        if option is None:
            return None

        spread = option.get("spread_pct")
        max_spread = self._normalise_pct(
            getattr(self.cfg, "scalper_option_max_spread_pct", self.cfg.max_option_spread_pct)
        )
        if spread is not None and spread > max_spread:
            return f"spread {spread:.1%} > {max_spread:.1%}"

        max_abs_spread = max(float(getattr(self.cfg, "scalper_option_max_spread_cents", 0.0)), 0.0)
        bid = option.get("bid")
        ask = option.get("ask")
        if max_abs_spread > 0 and bid is not None and ask is not None:
            try:
                abs_spread = float(ask) - float(bid)
            except (TypeError, ValueError):
                abs_spread = 0.0
            if abs_spread > max_abs_spread:
                return f"spread ${abs_spread:.2f} > ${max_abs_spread:.2f}"

        min_volume = max(int(getattr(self.cfg, "scalper_option_min_volume", 0)), 0)
        volume = option.get("volume")
        if min_volume > 0 and (volume is None or int(volume) < min_volume):
            return f"contract volume {volume if volume is not None else 'n/a'} < {min_volume}"

        min_oi = max(int(getattr(self.cfg, "scalper_option_min_open_interest", 0)), 0)
        oi = option.get("open_interest")
        if min_oi > 0 and (oi is None or int(oi) < min_oi):
            return f"open interest {oi if oi is not None else 'n/a'} < {min_oi}"

        delta = option.get("delta")
        if delta is not None:
            abs_delta = abs(float(delta))
            delta_min = max(float(getattr(self.cfg, "scalper_option_delta_min", 0.0)), 0.0)
            delta_max = max(float(getattr(self.cfg, "scalper_option_delta_max", 1.0)), delta_min)
            if abs_delta < delta_min or abs_delta > delta_max:
                return f"abs(delta) {abs_delta:.2f} outside {delta_min:.2f}-{delta_max:.2f}"

        return None

    # ------------------------------------------------------------------ #
    # telegram formatting
    # ------------------------------------------------------------------ #
    @staticmethod
    def _fmt_money(x: Optional[float], digits: int = 2) -> str:
        return f"{x:.{digits}f}" if x is not None else "—"

    def _format_alert(self, r: AlertRecord) -> str:
        emoji = "🟢" if r.direction == "LONG" else "🔴"
        lines = [
            f"{emoji} <b>SPY scalper · {r.direction}</b>",
            f"<b>Strategy</b>: {r.strategy.replace('_', ' ')}",
            f"<b>Trigger</b>: SPY {self._fmt_money(r.spy_price)} @ {r.ts}",
            f"<b>Leg</b>: {self._fmt_money(r.impulse_low)}–"
            f"{self._fmt_money(r.impulse_high)} → "
            f"pullback {self._fmt_money(r.pullback_extreme)}",
        ]
        if r.vwap is not None:
            lines.append(f"<b>VWAP</b>: {self._fmt_money(r.vwap)}")
        if r.bias_ema_5m is not None:
            lines.append(f"<b>5m EMA</b>: {self._fmt_money(r.bias_ema_5m)}")
        if r.option:
            o = r.option
            lines.append(
                f"<b>Contract</b>: {o['symbol']} {o['expiry']} "
                f"{self._fmt_money(o['strike'])}{o['right']} "
                f"(DTE {o['dte']})"
            )
            quote = (
                f"bid {self._fmt_money(o.get('bid'))} / "
                f"ask {self._fmt_money(o.get('ask'))} / "
                f"mid {self._fmt_money(o.get('mid'))}"
            )
            lines.append(f"<b>Quote</b>: {quote}")
            extras: List[str] = []
            if o.get("delta") is not None:
                extras.append(f"Δ {o['delta']:.2f}")
            if o.get("iv") is not None:
                extras.append(f"IV {o['iv']:.0%}")
            if o.get("spread_pct") is not None:
                extras.append(f"spread {o['spread_pct']:.1%}")
            if o.get("open_interest") is not None:
                extras.append(f"OI {o['open_interest']}")
            if extras:
                lines.append("<b>Greeks/Liq</b>: " + " · ".join(extras))
        else:
            lines.append("<i>Contract snapshot unavailable</i>")
            if r.option_error:
                lines.append(f"<b>Option</b>: {r.option_error}")
        lines.append(f"<i>{r.reason}</i>")
        return "\n".join(lines)

    def _record_rejected_fire(
        self,
        sig: FireSignal,
        reason: str,
        *,
        side: Optional[str] = None,
        option: Optional[dict] = None,
        option_error: Optional[str] = None,
    ) -> None:
        actual_side = side or ("C" if sig.direction == Direction.LONG else "P")
        rec = AlertRecord(
            ts=sig.ts.isoformat(),
            strategy=sig.strategy,
            direction=sig.direction.value,
            side=actual_side,
            spy_price=sig.trigger_price,
            vwap=sig.vwap,
            bias_ema_5m=sig.bias_ema_5m,
            impulse_low=sig.impulse_low,
            impulse_high=sig.impulse_high,
            pullback_extreme=sig.pullback_extreme,
            reason=f"Rejected: {reason}. {sig.reason}",
            option=option,
            option_error=option_error or reason,
            delivered=False,
            delivery_error=reason,
            traded=False,
            trade_skip_reason=reason,
            score=sig.score,
            debug=sig.debug,
        )
        self.rejected_alerts.append(rec)
        if self.store is not None:
            try:
                self.store.save_alert(rec, kind="rejected")
            except Exception:  # noqa: BLE001
                log.exception("persist alert (rejected) failed")

    # ------------------------------------------------------------------ #
    # observability
    # ------------------------------------------------------------------ #
    def _option_cache_summary(self) -> dict:
        out = {
            "enabled": bool(self.cfg.scalper_option_prewarm_enabled),
            "ttl_s": self.cfg.scalper_option_cache_ttl_s,
            "interval_s": self.cfg.scalper_option_prewarm_interval_s,
            "calls": None,
            "puts": None,
        }
        now = datetime.now(ET)
        for right, key in (("C", "calls"), ("P", "puts")):
            entry = self._option_cache.get(right)
            if not entry:
                out[key] = {
                    "ready": False,
                    "error": self._option_cache_errors.get(right),
                }
                continue
            cached_at = entry.get("cached_at")
            age_s = (
                (now - cached_at).total_seconds()
                if isinstance(cached_at, datetime) else None
            )
            option = entry.get("option") or {}
            out[key] = {
                "ready": True,
                "age_s": age_s,
                "underlying_price": entry.get("underlying_price"),
                "expiry": option.get("expiry"),
                "strike": option.get("strike"),
                "right": option.get("right"),
                "bid": option.get("bid"),
                "ask": option.get("ask"),
                "mid": option.get("mid"),
                "spread_pct": option.get("spread_pct"),
                "error": self._option_cache_errors.get(right),
            }
        return out

    def warmup_from_store(self, *, session_date: str) -> dict:
        """Rehydrate today's alert deques from the persistence store.

        Loads every fired/rejected ``AlertRecord`` for ``session_date``
        and rebuilds ``self.alerts`` / ``self.rejected_alerts`` so a
        crash recovery doesn't blank the UI.
        """
        out = {"fired": 0, "rejected": 0}
        if self.store is None:
            return out
        try:
            for rec in self.store.load_alerts(
                session_date=session_date, kind="fired",
                limit=self.alerts.maxlen or 500,
            ):
                self.alerts.append(_alert_from_dict(rec))
                out["fired"] += 1
            for rec in self.store.load_alerts(
                session_date=session_date, kind="rejected",
                limit=self.rejected_alerts.maxlen or 500,
            ):
                self.rejected_alerts.append(_alert_from_dict(rec))
                out["rejected"] += 1
            log.info(
                "ScalperEngine warmup from store: fired=%d rejected=%d "
                "(session=%s)",
                out["fired"], out["rejected"], session_date,
            )
        except Exception:  # noqa: BLE001
            log.exception("ScalperEngine warmup_from_store failed")
        return out

    def state_summary(self) -> dict:
        return {
            "running": self._started,
            "eval_window": self._eval_window_now(),
            "signals": self.signals.state_summary(),
            "risk": self.risk.state_summary(),
            "option_cache": self._option_cache_summary(),
            "bar_backfill": dict(self._last_bar_backfill),
            "alerts_buffered": len(self.alerts),
            "pending_manual_limits": self.pending_manual_limits_snapshot(),
        }

    def set_strategy_enabled(self, strategy: str, enabled: bool) -> None:
        self.signals.set_strategy_enabled(strategy, enabled)

    def chart_snapshot(self) -> dict:
        bars = sorted(self._chart_bars_1m, key=lambda b: b.ts)
        latest_is_forming = False
        current = self.feed.current_1m_bar()
        if current is not None and self._in_chart_session(current):
            if not bars or current.ts > bars[-1].ts:
                bars.append(current)
                latest_is_forming = True
            elif bars and current.ts == bars[-1].ts:
                bars[-1] = current
                latest_is_forming = True
        return {
            "enabled": True,
            "symbol": self.cfg.scalper_symbol,
            "timeframe": "1m",
            "chart_extended_hours": getattr(
                self.cfg, "scalper_chart_extended_hours", True
            ),
            "bars_1m": [
                self._bar_snapshot(
                    b,
                    complete=not (latest_is_forming and i == len(bars) - 1),
                )
                for i, b in enumerate(bars)
            ],
            "latest_is_forming": latest_is_forming,
            "signals": [self._signal_snapshot(s) for s in self._fires],
            "strategy_state": self.signals.vwap_band_reversal.state_summary(),
            "trend_strategy_state": self.signals.vwap_trend_continuation.state_summary(),
            "trend_start_strategy_state": self.signals.vwap_trend_start.state_summary(),
            "macro_trend": self.signals.macro_trend.state_summary(),
            "bar_backfill": dict(self._last_bar_backfill),
            "fibonacci": self._compute_chart_fibonacci_levels(),
            "volume_profile": self._volume_profile_snapshot(bars),
            "pending_manual_limits": self.pending_manual_limits_snapshot(),
            "chart_1m_pressure": self._chart_1m_pressure_settings(),
        }

    def _chart_1m_pressure_settings(self) -> dict:
        """Browser-only 1m pressure strip settings (aligned with config/env)."""
        cfg = self.cfg
        return {
            "vwap_slope_lookback_bars": int(
                getattr(cfg, "scalper_chart_1m_vwap_slope_lookback_bars", 6)
            ),
            "closes_lookback": int(getattr(cfg, "scalper_chart_1m_closes_lookback", 5)),
            "required_closes": int(getattr(cfg, "scalper_chart_1m_required_closes", 4)),
            "use_atr_thresholds": bool(
                getattr(cfg, "scalper_chart_1m_use_atr_thresholds", True)
            ),
            "min_vwap_slope_atr_mult": float(
                getattr(cfg, "scalper_chart_1m_min_vwap_slope_atr_mult", 0.18)
            ),
            "min_ema_separation_atr_mult": float(
                getattr(cfg, "scalper_chart_1m_min_ema_separation_atr_mult", 0.12)
            ),
            "min_vwap_slope_points": float(
                getattr(cfg, "scalper_chart_1m_min_vwap_slope_points", 0.03)
            ),
            "min_ema_separation_points": float(
                getattr(cfg, "scalper_chart_1m_min_ema_separation_points", 0.03)
            ),
            "hysteresis_confirm_bars": int(
                getattr(cfg, "scalper_chart_1m_hysteresis_confirm_bars", 2)
            ),
            "hysteresis_bull_entry_score": int(
                getattr(cfg, "scalper_chart_1m_hysteresis_bull_entry_score", 3)
            ),
            "hysteresis_bear_entry_score": int(
                getattr(cfg, "scalper_chart_1m_hysteresis_bear_entry_score", -3)
            ),
            "hysteresis_bull_exit_below_score": int(
                getattr(cfg, "scalper_chart_1m_hysteresis_bull_exit_below_score", 2)
            ),
            "hysteresis_bear_exit_above_score": int(
                getattr(cfg, "scalper_chart_1m_hysteresis_bear_exit_above_score", -2)
            ),
            "freeze_hysteresis_while_forming": bool(
                getattr(cfg, "scalper_chart_1m_freeze_hysteresis_while_forming", True)
            ),
        }

    # ------------------------------------------------------------------ #
    # Fibonacci retracement overlay
    # ------------------------------------------------------------------ #
    def _compute_fibonacci_levels(self) -> Optional[dict]:
        """Build a Fibonacci-retracement payload for the live 1m chart.

        We pick the most recent significant swing on the SOURCE
        timeframe (15m or 1h), determined by ``scalper_fib_source_timeframe``,
        and compute the configured retracement percentages between
        the swing high and swing low.

        Direction:
            * Swing UP   — extreme low came BEFORE extreme high.
              Retracements are measured from the high downward, so a
              pullback fades the move. Useful long-bias context.
            * Swing DOWN — extreme high came BEFORE extreme low.
              Retracements are measured from the low upward; pops
              into them fade the move.

        Returns ``None`` when fib is disabled, when the source bars
        deque is too short, or when the swing is degenerate
        (high == low). Returns a dict on success — see the code for
        the exact shape; the frontend reads ``levels[*]`` to draw
        price lines.
        """
        if not getattr(self.cfg, "scalper_fib_enabled", True):
            return None

        source = (
            getattr(self.cfg, "scalper_fib_source_timeframe", "15m") or "15m"
        ).strip().lower()

        bars = self._fib_source_bars(source)
        lookback = max(int(getattr(self.cfg, "scalper_fib_lookback_bars", 10)), 2)
        if len(bars) < 2:
            return {
                "enabled": True,
                "source_timeframe": source,
                "lookback_bars": lookback,
                "ready": False,
                "reason": f"only {len(bars)} {source} bars cached; need >=2",
            }

        window = bars[-lookback:]
        # Find the global high and low across the window plus their
        # bar-index. Anchoring on bar index (not on intra-bar wick
        # ordering, which we don't have) lets us decide whether the
        # swing is UP (low came first) or DOWN (high came first).
        hi_idx = max(range(len(window)), key=lambda i: window[i].high)
        lo_idx = min(range(len(window)), key=lambda i: window[i].low)
        hi_bar = window[hi_idx]
        lo_bar = window[lo_idx]
        if hi_bar.high <= lo_bar.low:
            return {
                "enabled": True,
                "source_timeframe": source,
                "lookback_bars": lookback,
                "ready": False,
                "reason": "degenerate swing (high<=low)",
            }

        direction = "up" if lo_idx <= hi_idx else "down"
        swing = float(hi_bar.high - lo_bar.low)
        try:
            pct_strings = [
                p.strip() for p in
                str(getattr(self.cfg, "scalper_fib_levels", "")).split(",")
                if p.strip()
            ]
            percents = [float(p) for p in pct_strings] or [
                0.0, 23.6, 38.2, 50.0, 61.8, 78.6, 100.0
            ]
        except ValueError:
            percents = [0.0, 23.6, 38.2, 50.0, 61.8, 78.6, 100.0]

        # Levels: for an UP swing, 0% is at the high (top of move) and
        # 100% is at the low; retracements pull back from the high.
        # For a DOWN swing it's mirrored.
        if direction == "up":
            anchor_top = float(hi_bar.high)
            anchor_bot = float(lo_bar.low)
        else:
            anchor_top = float(hi_bar.high)
            anchor_bot = float(lo_bar.low)

        levels = []
        for pct in percents:
            # pct is "% retraced from the move's terminal end".
            # Up swing:    price = high - swing × pct/100
            # Down swing:  price = low  + swing × pct/100
            if direction == "up":
                price = anchor_top - swing * (pct / 100.0)
            else:
                price = anchor_bot + swing * (pct / 100.0)
            levels.append({
                "pct": pct,
                "price": round(float(price), 4),
                "label": _fib_label(pct),
            })

        return {
            "enabled": True,
            "ready": True,
            "source_timeframe": source,
            "lookback_bars": lookback,
            "swing": {
                "direction": direction,
                "high": float(hi_bar.high),
                "high_ts": hi_bar.ts.isoformat(),
                "low": float(lo_bar.low),
                "low_ts": lo_bar.ts.isoformat(),
                "size_points": round(swing, 4),
            },
            "levels": levels,
        }

    def _fib_source_bars(self, source: str) -> List[Bar]:
        """Return the bar deque for the requested fib source.

        ``15m`` rides on the macro-trend detector's existing bars_15m
        deque (already populated). ``1h`` is built on the fly from
        the 5m feed deque (12 × 5m = 1h) — no new IBKR subscription
        required. Falls back to 15m when the requested source isn't
        recognized.
        """
        s = (source or "15m").strip().lower()
        if s in ("15m", "15min", "15"):
            return list(self.signals.macro_trend.bars_15m)
        if s in ("1h", "60m", "60min", "hour"):
            return _aggregate_1h_from_5m(self.feed.bars_5m)
        # Unknown source — default to 15m.
        return list(self.signals.macro_trend.bars_15m)

    @staticmethod
    def _bar_snapshot(bar: Bar, *, complete: bool = True) -> dict:
        return {
            "ts": bar.ts.isoformat(),
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "close": bar.close,
            "volume": bar.volume,
            "complete": complete,
        }

    @staticmethod
    def _signal_snapshot(sig: FireSignal) -> dict:
        return {
            "ts": sig.ts.isoformat(),
            "direction": sig.direction.value,
            "strategy": sig.strategy,
            "price": sig.trigger_price,
            "vwap": sig.vwap,
            "bias_ema_5m": sig.bias_ema_5m,
            "atr_1m": sig.atr_1m,
            "score": sig.score,
            "debug": sig.debug,
            "stop_underlying_price": sig.stop_underlying_price,
            "target1_underlying_price": sig.target1_underlying_price,
            "target2_underlying_price": sig.target2_underlying_price,
            "reason": sig.reason,
        }

    def alerts_snapshot(self, limit: int = 50) -> List[dict]:
        items = list(self.alerts) + list(self.rejected_alerts)
        items.sort(key=lambda a: a.ts, reverse=True)
        return [asdict(a) for a in items[:limit]]
