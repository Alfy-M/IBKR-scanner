"""Replay the SPY scalper strategies against cached intraday bars.

The 1-minute VWAP scalpers consume closed native 1m candles for entries,
native 5m/15m candles for macro context, and 5-second bars for exit replay.
If native 1m/15m data is missing, the replay falls back to the older
5-second resampling / 5m-derived 15m behavior so existing cached runs still
work.

This is still a tuning/backtest approximation, not tick-perfect market
replay. It is good for comparing strategy modules and parameter sets;
true fill quality still needs live paper trading or tick data.

CLI
---
.. code-block:: shell

    python -m backtest.bt_scalper_replay --symbol SPY --start 2026-04-01 --end 2026-04-24 --fetch-missing
    python -m backtest.bt_scalper_replay --run-id 12

Rows are persisted into ``backtest_trades`` with ``kind='scalper'`` and
``profile`` equal to the fired strategy name.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cache import ScannerCache  # noqa: E402
from config import ScannerConfig  # noqa: E402
from scalper.feed import Bar  # noqa: E402
from scalper.signals import Direction, FireSignal, SignalConfig, SignalEngine  # noqa: E402

log = logging.getLogger("bt_scalper_replay")


@dataclass
class _SessionVWAP:
    session_date: Optional[date] = None
    pv_sum: float = 0.0
    vol_sum: float = 0.0

    @property
    def value(self) -> Optional[float]:
        if self.vol_sum <= 0:
            return None
        return self.pv_sum / self.vol_sum

    def update_bar(self, bar: Bar) -> None:
        d = pd.Timestamp(bar.ts).date()
        if self.session_date != d:
            self.session_date = d
            self.pv_sum = 0.0
            self.vol_sum = 0.0
        vol = float(bar.volume or 0.0)
        if vol <= 0:
            return
        typical = (bar.high + bar.low + bar.close) / 3.0
        self.pv_sum += typical * vol
        self.vol_sum += vol


@dataclass
class _OneMinuteRollup:
    cur: Optional[Bar] = None
    bucket: Optional[int] = None

    def update(self, bar: Bar) -> Optional[Bar]:
        ts = pd.Timestamp(bar.ts)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        bucket = int(ts.timestamp()) // 60

        if self.cur is None or self.bucket is None:
            self.cur = self._new_bar(bar, bucket)
            self.bucket = bucket
            return None

        if bucket != self.bucket:
            completed = self.cur
            self.cur = self._new_bar(bar, bucket)
            self.bucket = bucket
            return completed

        self.cur.high = max(self.cur.high, bar.high)
        self.cur.low = min(self.cur.low, bar.low)
        self.cur.close = bar.close
        self.cur.volume += float(bar.volume or 0.0)
        if bar.count is not None:
            self.cur.count = (self.cur.count or 0) + bar.count
        return None

    def _new_bar(self, bar: Bar, bucket: int) -> Bar:
        ts = pd.Timestamp(bar.ts)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        bucket_end = pd.Timestamp((bucket + 1) * 60, unit="s", tz="UTC")
        bucket_end = bucket_end.tz_convert(ts.tzinfo)
        return Bar(
            ts=bucket_end.to_pydatetime(),
            open=bar.open,
            high=bar.high,
            low=bar.low,
            close=bar.close,
            volume=float(bar.volume or 0.0),
            wap=None,
            count=bar.count,
        )


@dataclass
class _OpenScalp:
    direction: Direction
    strategy: str
    reason: str
    entry_ts: pd.Timestamp
    entry_bar_index: int
    entry_price: float
    stop: float
    target1: float
    target2: Optional[float]
    initial_r: float
    stop_buffer: float
    qty_initial: int
    qty_open: int
    signal_score: Optional[float]
    signal_debug: Optional[dict]
    max_hold_seconds: Optional[int]
    fail_fast_seconds: Optional[int]
    fail_fast_min_r: Optional[float]
    half_taken: bool = False
    trail_active: bool = False
    realized_pct: float = 0.0
    remaining_weight: float = 1.0
    best_price: float = 0.0


def _signal_config_from_scanner(
    cfg: ScannerConfig,
    *,
    use_native_15m: bool = False,
) -> SignalConfig:
    return SignalConfig(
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
        # Per-strategy stop buffer for vwap_band_reversal. -1 sentinel
        # falls back to the global SCALPER_STOP_BUFFER_* used by the
        # trader. Mirror engine.py's wiring so live + replay agree.
        vwap_band_reversal_stop_buffer_cents=(
            cfg.scalper_vwap_band_reversal_stop_buffer_points
            if getattr(cfg, "scalper_vwap_band_reversal_stop_buffer_points", -1.0) >= 0
            else cfg.scalper_stop_buffer_cents
        ),
        vwap_band_reversal_stop_buffer_atr_mult=(
            cfg.scalper_vwap_band_reversal_stop_buffer_atr_mult
            if getattr(cfg, "scalper_vwap_band_reversal_stop_buffer_atr_mult", -1.0) >= 0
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
        macro_trend_use_native_15m=use_native_15m,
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
        # Macro-trend stability upgrade — same wiring as engine.py.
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
    )


def _five_min_bar(ts: pd.Timestamp, row: pd.Series) -> Bar:
    return Bar(
        ts=_ts_to_py(ts + pd.Timedelta(minutes=5)),
        open=float(row["open"]),
        high=float(row["high"]),
        low=float(row["low"]),
        close=float(row["close"]),
        volume=float(row.get("volume", 0.0) or 0.0),
    )


def _one_min_bar(ts: pd.Timestamp, row: pd.Series) -> Bar:
    return Bar(
        ts=_ts_to_py(ts + pd.Timedelta(minutes=1)),
        open=float(row["open"]),
        high=float(row["high"]),
        low=float(row["low"]),
        close=float(row["close"]),
        volume=float(row.get("volume", 0.0) or 0.0),
    )


def _fifteen_min_bar(ts: pd.Timestamp, row: pd.Series) -> Bar:
    return Bar(
        ts=_ts_to_py(ts + pd.Timedelta(minutes=15)),
        open=float(row["open"]),
        high=float(row["high"]),
        low=float(row["low"]),
        close=float(row["close"]),
        volume=float(row.get("volume", 0.0) or 0.0),
    )


def _five_sec_bar(ts: pd.Timestamp, row: pd.Series) -> Bar:
    return Bar(
        ts=_ts_to_py(ts + pd.Timedelta(seconds=5)),
        open=float(row["open"]),
        high=float(row["high"]),
        low=float(row["low"]),
        close=float(row["close"]),
        volume=float(row.get("volume", 0.0) or 0.0),
    )


def _resample_5s_to_5m(df_5s: pd.DataFrame) -> pd.DataFrame:
    if df_5s is None or df_5s.empty:
        return pd.DataFrame()
    agg = df_5s.resample("5min", label="left", closed="left").agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
    })
    return agg.dropna(subset=["open", "high", "low", "close"])


def _synthetic_5s_bars(ts: pd.Timestamp, row: pd.Series) -> List[Bar]:
    """Expand one 5m OHLCV candle into 12 deterministic 5s bars.

    For bullish 5m candles we assume open -> low -> high -> close.
    For bearish candles we assume open -> high -> low -> close. This
    avoids a bullish bias in breakout/retest outcomes while preserving
    the candle's OHLC envelope.
    """
    o = float(row["open"])
    h = float(row["high"])
    l = float(row["low"])
    c = float(row["close"])
    steps = 12
    vol = float(row.get("volume", 0.0) or 0.0) / float(steps)

    if c >= o:
        points = [(0, o), (3, l), (8, h), (11, c)]
    else:
        points = [(0, o), (3, h), (8, l), (11, c)]

    closes: List[float] = []
    for i in range(steps):
        for (a_i, a_px), (b_i, b_px) in zip(points, points[1:]):
            if a_i <= i <= b_i:
                span = max(b_i - a_i, 1)
                t = (i - a_i) / span
                closes.append(a_px + (b_px - a_px) * t)
                break

    bars: List[Bar] = []
    prev = o
    for i, close in enumerate(closes):
        open_ = prev
        bar_high = max(open_, close)
        bar_low = min(open_, close)
        bars.append(Bar(
            ts=_ts_to_py(ts + pd.Timedelta(seconds=(i + 1) * 5)),
            open=open_,
            high=bar_high,
            low=bar_low,
            close=close,
            volume=vol,
        ))
        prev = close
    return bars


def _entry_from_signal(
    sig: FireSignal, cfg: ScannerConfig, bar_index: int
) -> Optional[_OpenScalp]:
    buf = _stop_buffer_from_signal(sig, cfg)
    target1_mult = float(
        sig.target1_r_mult
        if sig.target1_r_mult is not None
        else cfg.scalper_target1_r_multiple
    )
    if sig.stop_underlying_price is not None:
        stop = float(sig.stop_underlying_price)
        if sig.direction == Direction.LONG:
            initial_r = sig.trigger_price - stop
            target1 = (
                float(sig.target1_underlying_price)
                if sig.target1_underlying_price is not None
                else sig.trigger_price + initial_r * target1_mult
            )
        else:
            initial_r = stop - sig.trigger_price
            target1 = (
                float(sig.target1_underlying_price)
                if sig.target1_underlying_price is not None
                else sig.trigger_price - initial_r * target1_mult
            )
    elif sig.direction == Direction.LONG:
        stop = min(sig.pullback_extreme, sig.impulse_low) - buf
        initial_r = sig.trigger_price - stop
        target1 = sig.trigger_price + initial_r * target1_mult
    else:
        stop = max(sig.pullback_extreme, sig.impulse_high) + buf
        initial_r = stop - sig.trigger_price
        target1 = sig.trigger_price - initial_r * target1_mult
    if _stop_reject_reason(cfg, sig, initial_r) is not None:
        return None
    target2 = (
        float(sig.target2_underlying_price)
        if sig.target2_underlying_price is not None
        else _target2_from_signal(sig, cfg, initial_r, target1)
    )
    qty = _risk_sized_qty(cfg, initial_r)
    if qty <= 0:
        return None
    return _OpenScalp(
        direction=sig.direction,
        strategy=sig.strategy,
        reason=sig.reason,
        entry_ts=pd.Timestamp(sig.ts),
        entry_bar_index=bar_index,
        entry_price=float(sig.trigger_price),
        stop=float(stop),
        target1=float(target1),
        target2=float(target2) if target2 is not None else None,
        initial_r=float(initial_r),
        stop_buffer=float(buf),
        qty_initial=qty,
        qty_open=qty,
        signal_score=sig.score,
        signal_debug=sig.debug,
        max_hold_seconds=(
            int(sig.max_hold_seconds)
            if sig.max_hold_seconds is not None
            else int(cfg.scalper_max_hold_seconds)
        ),
        fail_fast_seconds=(
            int(sig.fail_fast_seconds)
            if sig.fail_fast_seconds is not None
            else int(cfg.scalper_fail_fast_seconds)
        ),
        fail_fast_min_r=(
            float(sig.fail_fast_min_r)
            if sig.fail_fast_min_r is not None
            else float(cfg.scalper_fail_fast_min_r)
        ),
        best_price=float(sig.trigger_price),
    )


def _stop_buffer_from_signal(sig: FireSignal, cfg: ScannerConfig) -> float:
    base = max(
        float(
            sig.stop_buffer_points
            if sig.stop_buffer_points is not None
            else getattr(cfg, "scalper_stop_buffer_cents", 0.0)
        ),
        0.0,
    )
    atr = getattr(sig, "atr_1m", None)
    atr_mult = max(
        float(
            sig.stop_buffer_atr_mult
            if sig.stop_buffer_atr_mult is not None
            else getattr(cfg, "scalper_stop_buffer_atr_mult", 0.0)
        ),
        0.0,
    )
    if atr is None or atr <= 0 or atr_mult <= 0:
        return base
    return max(base, float(atr) * atr_mult)


def _stop_reject_reason(
    cfg: ScannerConfig,
    sig: FireSignal,
    initial_r: float,
) -> Optional[str]:
    if initial_r <= 0:
        return f"invalid stop distance {initial_r:.2f}"
    min_r = max(
        float(
            sig.min_stop_distance_points
            if sig.min_stop_distance_points is not None
            else getattr(cfg, "scalper_min_stop_distance_points", 0.0)
        ),
        0.0,
    )
    max_r = max(
        float(
            sig.max_stop_distance_points
            if sig.max_stop_distance_points is not None
            else getattr(cfg, "scalper_max_stop_distance_points", 0.0)
        ),
        0.0,
    )
    if min_r > 0 and initial_r < min_r:
        return f"stop distance {initial_r:.2f} < min {min_r:.2f}"
    if max_r > 0 and initial_r > max_r:
        return f"stop distance {initial_r:.2f} > max {max_r:.2f}"
    return None


def _target2_from_signal(
    sig: FireSignal,
    cfg: ScannerConfig,
    initial_r: float,
    target1: float,
) -> Optional[float]:
    if initial_r <= 0:
        return None
    target1_mult = float(
        sig.target1_r_mult
        if sig.target1_r_mult is not None
        else getattr(cfg, "scalper_target1_r_multiple", 1.0)
    )
    target2_mult = float(
        sig.target2_r_mult
        if sig.target2_r_mult is not None
        else getattr(cfg, "scalper_target2_r_multiple", 0.0)
    )
    r_mult = max(target2_mult, target1_mult)
    if sig.direction == Direction.LONG:
        r_target = sig.trigger_price + initial_r * r_mult
        target = r_target
        if (
            getattr(cfg, "scalper_use_vwap_as_final_target", False)
            and sig.vwap is not None
            and sig.vwap > sig.trigger_price
        ):
            target = min(target, sig.vwap)
        return max(target, target1)

    r_target = sig.trigger_price - initial_r * r_mult
    target = r_target
    if (
        getattr(cfg, "scalper_use_vwap_as_final_target", False)
        and sig.vwap is not None
        and sig.vwap < sig.trigger_price
    ):
        target = max(target, sig.vwap)
    return min(target, target1)


def _risk_sized_qty(cfg: ScannerConfig, initial_r: float) -> int:
    fallback_qty = max(int(cfg.scalper_trade_qty), 1)
    max_contracts = max(int(cfg.scalper_max_trade_contracts), 1)
    if not cfg.scalper_risk_sizing_enabled:
        return min(fallback_qty, max_contracts)
    risk_budget = float(cfg.scalper_max_risk_per_trade_usd)
    delta = abs(float(cfg.scalper_risk_sizing_fallback_delta or 0.0))
    risk_per_contract = max(float(initial_r), 0.0) * delta * 100.0
    if risk_budget <= 0 or risk_per_contract <= 0:
        return min(fallback_qty, max_contracts)
    qty = int(risk_budget // risk_per_contract)
    if qty < 1:
        return 0
    return min(qty, max_contracts)


def _directional_return(direction: Direction, entry: float, exit_px: float) -> float:
    ret = (exit_px - entry) / entry
    if direction == Direction.SHORT:
        ret = -ret
    return float(ret)


def _close_position(
    pos: _OpenScalp,
    bar: Bar,
    cfg: ScannerConfig,
    *,
    exit_price: float,
    reason: str,
    bar_index: int,
    symbol: str,
    run_id: int,
    synthetic_5s: bool,
    data_source: str,
) -> Dict[str, Any]:
    final_pct = _directional_return(pos.direction, pos.entry_price, exit_price)
    total_pct = pos.realized_pct + pos.remaining_weight * final_pct
    side = "call" if pos.direction == Direction.LONG else "put"
    return {
        "run_id": run_id,
        "as_of_date": pos.entry_ts.date().isoformat(),
        "symbol": symbol.upper(),
        "side": side,
        "kind": "scalper",
        "profile": pos.strategy,
        "fire_ts": pos.entry_ts.isoformat(),
        "entry_price": pos.entry_price,
        "target_price": pos.target1,
        "stop_price": pos.stop,
        "exit_ts": pd.Timestamp(bar.ts).isoformat(),
        "exit_price": float(exit_price),
        "exit_reason": reason,
        "holding_bars": max(0, bar_index - pos.entry_bar_index),
        "pct_return": total_pct,
        "signal_score_at_fire": pos.signal_score,
        "meta": {
            "strategy": pos.strategy,
            "signal_reason": pos.reason,
            "signal_debug": pos.signal_debug,
            "initial_r": pos.initial_r,
            "target1": pos.target1,
            "target2": pos.target2,
            "stop_buffer": pos.stop_buffer,
            "qty_initial": pos.qty_initial,
            "estimated_risk_per_contract": (
                pos.initial_r * cfg.scalper_risk_sizing_fallback_delta * 100.0
            ),
            "max_risk_per_trade_usd": cfg.scalper_max_risk_per_trade_usd,
            "half_taken": pos.half_taken,
            "remaining_weight": pos.remaining_weight,
            "synthetic_5s": synthetic_5s,
            "data_source": data_source,
        },
    }


def _manage_position(
    pos: _OpenScalp,
    bar: Bar,
    cfg: ScannerConfig,
    *,
    bar_index: int,
    recent_lows: List[float],
    recent_highs: List[float],
    symbol: str,
    run_id: int,
    synthetic_5s: bool,
    data_source: str,
) -> Optional[Dict[str, Any]]:
    elapsed = (bar.ts - pos.entry_ts.to_pydatetime()).total_seconds()
    if pos.direction == Direction.LONG:
        pos.best_price = max(pos.best_price or pos.entry_price, bar.high)
    else:
        pos.best_price = min(pos.best_price or pos.entry_price, bar.low)

    max_hold = (
        pos.max_hold_seconds
        if pos.max_hold_seconds is not None
        else cfg.scalper_max_hold_seconds
    )
    if elapsed >= max_hold:
        return _close_position(
            pos, bar, cfg, exit_price=bar.close, reason="timestop",
            bar_index=bar_index, symbol=symbol, run_id=run_id,
            synthetic_5s=synthetic_5s, data_source=data_source,
        )

    if pos.direction == Direction.LONG:
        if bar.low <= pos.stop:
            return _close_position(
                pos, bar, cfg, exit_price=pos.stop,
                # Differentiate post-T1 trail-stop hits so the
                # diagnostic reason mix can show whether T1 ratcheted
                # in profit or whether the original stop fired.
                reason="trail_stop" if pos.half_taken else "stop",
                bar_index=bar_index, symbol=symbol, run_id=run_id,
                synthetic_5s=synthetic_5s, data_source=data_source,
            )
    else:
        if bar.high >= pos.stop:
            return _close_position(
                pos, bar, cfg, exit_price=pos.stop,
                reason="trail_stop" if pos.half_taken else "stop",
                bar_index=bar_index, symbol=symbol, run_id=run_id,
                synthetic_5s=synthetic_5s, data_source=data_source,
            )

    if (
        not pos.half_taken
        and (
            pos.fail_fast_seconds
            if pos.fail_fast_seconds is not None
            else cfg.scalper_fail_fast_seconds
        ) > 0
        and elapsed >= (
            pos.fail_fast_seconds
            if pos.fail_fast_seconds is not None
            else cfg.scalper_fail_fast_seconds
        )
        and not _has_min_favorable_move(pos, cfg)
    ):
        return _close_position(
            pos, bar, cfg, exit_price=bar.close, reason="fail_fast",
            bar_index=bar_index, symbol=symbol, run_id=run_id,
            synthetic_5s=synthetic_5s, data_source=data_source,
        )

    if not pos.half_taken:
        hit_target = (
            bar.high >= pos.target1
            if pos.direction == Direction.LONG
            else bar.low <= pos.target1
        )
        if hit_target:
            # Plan a partial trim of half (rounded). With qty_initial=1
            # there's nothing to physically trim — instead, treat T1 as
            # a "ratchet" event: lock the stop at T1 (booking that R as
            # the worst-case outcome) and let the runner trail past T1.
            # This unlocks the after-T1 upside that the trim+trail
            # model would otherwise blow on a single-contract position.
            if pos.qty_initial <= 1:
                pos.half_taken = True
                pos.trail_active = True
                pos.stop = pos.target1   # locked-in floor at T1 (= +T1_R)
            else:
                half = max(pos.qty_open // 2, 1)
                if half >= pos.qty_open:
                    half = pos.qty_open - 1
                weight = half / max(pos.qty_initial, 1)
                pos.realized_pct += weight * _directional_return(
                    pos.direction, pos.entry_price, pos.target1
                )
                pos.qty_open -= half
                pos.remaining_weight = max(
                    pos.qty_open / max(pos.qty_initial, 1), 0.0
                )
                if pos.qty_open <= 0:
                    return _close_position(
                        pos, bar, cfg, exit_price=pos.target1, reason="target",
                        bar_index=bar_index, symbol=symbol, run_id=run_id,
                        synthetic_5s=synthetic_5s, data_source=data_source,
                    )
                pos.half_taken = True
                pos.trail_active = True
                pos.stop = pos.entry_price

    if pos.half_taken and pos.target2 is not None:
        hit_target2 = (
            bar.high >= pos.target2
            if pos.direction == Direction.LONG
            else bar.low <= pos.target2
        )
        if hit_target2:
            return _close_position(
                pos, bar, cfg, exit_price=pos.target2, reason="target2",
                bar_index=bar_index, symbol=symbol, run_id=run_id,
                synthetic_5s=synthetic_5s, data_source=data_source,
            )

    if pos.trail_active:
        buf = float(pos.stop_buffer or cfg.scalper_stop_buffer_cents)
        if pos.direction == Direction.LONG and recent_lows:
            pos.stop = max(pos.stop, min(recent_lows) - buf)
        elif pos.direction == Direction.SHORT and recent_highs:
            pos.stop = min(pos.stop, max(recent_highs) + buf)

    return None


def _has_min_favorable_move(pos: _OpenScalp, cfg: ScannerConfig) -> bool:
    min_r = max(
        float(
            pos.fail_fast_min_r
            if pos.fail_fast_min_r is not None
            else getattr(cfg, "scalper_fail_fast_min_r", 0.0)
        ),
        0.0,
    )
    required = pos.initial_r * min_r
    if required <= 0:
        return True
    if pos.direction == Direction.LONG:
        return (pos.best_price - pos.entry_price) >= required
    return (pos.entry_price - pos.best_price) >= required


def _replay_entry_cooldown_reason(
    sig: FireSignal,
    loss_cooldown_until: Dict[Direction, pd.Timestamp],
    direction_locked: Dict[Direction, bool],
) -> Optional[str]:
    if sig.strategy != "vwap_band_reversal":
        return None
    now = pd.Timestamp(sig.ts)
    cooldown_until = loss_cooldown_until.get(sig.direction)
    if cooldown_until is not None and now < cooldown_until:
        return f"{sig.direction.value} loss cooldown"
    if direction_locked.get(sig.direction, False):
        return f"{sig.direction.value} direction locked"
    return None


def _record_replay_position_result(
    pos: _OpenScalp,
    closed: Dict[str, Any],
    cfg: ScannerConfig,
    loss_cooldown_until: Dict[Direction, pd.Timestamp],
    same_direction_losses: Dict[Direction, int],
    direction_locked: Dict[Direction, bool],
) -> None:
    if pos.strategy != "vwap_band_reversal":
        return
    failed = float(closed.get("pct_return") or 0.0) <= 0.0
    if not failed:
        same_direction_losses[pos.direction] = 0
        loss_cooldown_until.pop(pos.direction, None)
        direction_locked[pos.direction] = False
        return

    same_direction_losses[pos.direction] = same_direction_losses.get(pos.direction, 0) + 1
    cooldown_s = max(int(getattr(cfg, "scalper_cooldown_after_loss_seconds", 0)), 0)
    if cooldown_s > 0:
        loss_cooldown_until[pos.direction] = pd.Timestamp(closed["exit_ts"]) + pd.Timedelta(seconds=cooldown_s)
    max_losses = max(int(getattr(cfg, "scalper_max_same_direction_losses", 0)), 0)
    if max_losses > 0 and same_direction_losses[pos.direction] >= max_losses:
        direction_locked[pos.direction] = True


def _maybe_reset_replay_direction_locks(
    bar: Bar,
    vwap: Optional[float],
    cfg: ScannerConfig,
    loss_cooldown_until: Dict[Direction, pd.Timestamp],
    same_direction_losses: Dict[Direction, int],
    direction_locked: Dict[Direction, bool],
) -> None:
    if not getattr(cfg, "scalper_reset_direction_lock_on_vwap_touch", True):
        return
    if vwap is None:
        return
    if bar.low <= vwap <= bar.high:
        for direction in (Direction.LONG, Direction.SHORT):
            loss_cooldown_until.pop(direction, None)
            same_direction_losses[direction] = 0
            direction_locked[direction] = False


ProgressCb = Optional[Any]


async def fetch_scalper_replay_data(
    *,
    symbol: str,
    start_date: date,
    end_date: date,
    cache: Optional[ScannerCache] = None,
    cfg: Optional[ScannerConfig] = None,
    fetch_1m: bool = True,
    fetch_5m: bool = True,
    fetch_15m: bool = True,
    fetch_5s: bool = True,
    sleep_seconds: float = 10.5,
    force: bool = False,
    progress_cb: ProgressCb = None,
) -> Dict[str, Any]:
    """Fetch the real intraday data used by scalper replay.

    Native ``bars_1m`` drives closed-candle entry modules, native
    ``bars_5m`` drives the macro structure, native ``bars_15m`` can drive
    15m confirmation, and ``bars_5s`` drives exits.
    """
    cache = cache or ScannerCache()
    cfg = cfg or ScannerConfig()
    symbol = symbol.upper()
    out: Dict[str, Any] = {
        "symbol": symbol,
        "fetch_1m": None,
        "fetch_5m": None,
        "fetch_15m": None,
        "fetch_5s": None,
    }

    if fetch_1m:
        from backtest.bt_fetch_intraday import fetch_intraday_range

        out["fetch_1m"] = await fetch_intraday_range(
            symbol=symbol,
            start=start_date,
            end=end_date,
            timeframe="1m",
            cache=cache,
            cfg=cfg,
            force=force,
            progress_cb=progress_cb,
        )

    if fetch_5m:
        from backtest.bt_fetch_5m import fetch_5m_range

        def _p5m(done: int, total: int, label: str) -> None:
            if progress_cb is not None:
                progress_cb(done, total, label)

        out["fetch_5m"] = await fetch_5m_range(
            symbol=symbol,
            start=start_date,
            end=end_date,
            cache=cache,
            cfg=cfg,
            concurrency=1,
            progress_cb=_p5m,
        )

    if fetch_15m:
        from backtest.bt_fetch_intraday import fetch_intraday_range

        out["fetch_15m"] = await fetch_intraday_range(
            symbol=symbol,
            start=start_date,
            end=end_date,
            timeframe="15m",
            cache=cache,
            cfg=cfg,
            force=force,
            progress_cb=progress_cb,
        )

    if fetch_5s:
        from backtest.bt_fetch_5s import fetch_5s as fetch_5s_bars

        def _p5s(done: int, total: int, label: str) -> None:
            if progress_cb is not None:
                progress_cb(done, total, label)

        out["fetch_5s"] = await fetch_5s_bars(
            symbol=symbol,
            start=start_date,
            end=end_date,
            run_id=None,
            sleep_seconds=float(sleep_seconds),
            force=force,
            cache=cache,
            cfg=cfg,
            progress_cb=_p5s,
        )
    return out


def run_scalper_replay(
    *,
    symbol: Optional[str] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    run_id: Optional[int] = None,
    cache: Optional[ScannerCache] = None,
    cfg: Optional[ScannerConfig] = None,
    progress_cb: ProgressCb = None,
) -> Dict[str, Any]:
    """Run the scalper signal engine over cached 5s/5m bars and persist trades.

    Either pass ``run_id`` for an existing ``backtest_runs`` row, or pass
    ``start_date`` and ``end_date`` to create a new scalper run.
    """
    cache = cache or ScannerCache()
    cfg = cfg or ScannerConfig()
    symbol = (symbol or cfg.scalper_symbol or "SPY").upper()

    if run_id is not None:
        run = cache.bt_run_get(int(run_id))
        if run is None:
            raise ValueError(f"run_id {run_id} not found")
        start_date = date.fromisoformat(str(run["start_date"]))
        end_date = date.fromisoformat(str(run["end_date"]))
    elif start_date is None or end_date is None:
        raise ValueError("start_date and end_date are required when run_id is not provided")
    else:
        run_id = cache.bt_run_create(
            label=f"scalper {symbol}",
            start_date=start_date,
            end_date=end_date,
            universe=[symbol],
            cfg_summary={
                "mode": "scalper_replay",
                "symbol": symbol,
                "synthetic_5s_from_5m": "auto",
                "impulse_pullback": cfg.scalper_impulse_pullback_enabled,
                "big_candle": cfg.scalper_big_candle_enabled,
                "breakout_retest": cfg.scalper_breakout_retest_enabled,
                "vwap_gain": cfg.scalper_vwap_gain_enabled,
                "vwap_loss": cfg.scalper_vwap_loss_enabled,
                "vwap_band_reversal": cfg.scalper_vwap_band_reversal_enabled,
                "vwap_trend_continuation": cfg.scalper_vwap_trend_continuation_enabled,
                "vwap_trend_start": cfg.scalper_vwap_trend_start_enabled,
                "macro_trend": cfg.scalper_macro_trend_enabled,
                "vwap_reclaim": cfg.scalper_vwap_reclaim_enabled,
            },
            notes="scalper replay queued",
        )

    assert run_id is not None
    assert start_date is not None and end_date is not None
    if end_date < start_date:
        raise ValueError("end_date must be >= start_date")

    cache.bt_run_update(int(run_id), status="replay_running",
                        notes="scalper replay in progress")
    cache.bt_trades_clear(int(run_id), kind="scalper")

    start_ts = datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc)
    end_ts = datetime.combine(end_date, datetime.max.time(), tzinfo=timezone.utc)
    df_1m = cache.bars_1m_get(symbol, start=start_ts, end=end_ts)
    use_native_1m = df_1m is not None and not df_1m.empty
    if use_native_1m:
        df_1m = df_1m.sort_index()

    df_5m_native = cache.bars_5m_get(symbol, start=start_ts, end=end_ts)
    use_native_5m = df_5m_native is not None and not df_5m_native.empty
    if use_native_5m:
        df_5m_native = df_5m_native.sort_index()

    df_15m = cache.bars_15m_get(symbol, start=start_ts, end=end_ts)
    use_native_15m = df_15m is not None and not df_15m.empty
    if use_native_15m:
        df_15m = df_15m.sort_index()

    df_5s = cache.bars_5s_get(symbol, start=start_ts, end=end_ts)
    use_real_5s = df_5s is not None and not df_5s.empty
    if use_real_5s:
        df_5s = df_5s.sort_index()
    if use_native_5m:
        df = df_5m_native
        macro_source = "bars_5m"
    elif use_real_5s:
        df = _resample_5s_to_5m(df_5s)
        macro_source = "bars_5s_resampled_5m"
    else:
        df = pd.DataFrame()
        macro_source = "missing"
    if df is None or df.empty:
        cache.bt_run_update(int(run_id), status="replay_done",
                            notes="scalper replay: no native 5m or 5s bars", finished=True)
        return {
            "run_id": int(run_id),
            "symbol": symbol,
            "bars_1m": int(len(df_1m)) if use_native_1m else 0,
            "bars_5m": 0,
            "bars_15m": int(len(df_15m)) if use_native_15m else 0,
            "bars_5s": 0,
            "trades": 0,
            "synthetic_5s": not use_real_5s,
            "data_source": "bars_5s" if use_real_5s else "bars_5m",
        }
    df = df.sort_index()
    synthetic_5s = not use_real_5s
    data_source = "bars_5s" if use_real_5s else "bars_5m"
    entry_source = "bars_1m" if use_native_1m else data_source

    engine = SignalEngine(_signal_config_from_scanner(cfg, use_native_15m=use_native_15m))
    pending_signals: List[FireSignal] = []
    engine.on_fire(pending_signals.append)
    rejection_counts: Dict[str, Counter[str]] = {}
    rejection_side_counts: Dict[str, Counter[str]] = {}
    rejection_examples: Dict[str, Dict[str, str]] = {}
    seen_rejections: set[tuple[str, str, str, str]] = set()

    def _capture_1m_rejections() -> None:
        for strategy, module in (
            ("vwap_trend_continuation", engine.vwap_trend_continuation),
            ("vwap_trend_start", engine.vwap_trend_start),
        ):
            rejection = getattr(module, "last_rejection", None)
            if not rejection:
                continue
            reason = str(rejection.get("rejection_reason") or "-")
            ts_text = str(rejection.get("ts") or "")
            side = str(rejection.get("side") or "none")
            key = (strategy, ts_text, side, reason)
            if key in seen_rejections:
                continue
            seen_rejections.add(key)
            rejection_counts.setdefault(strategy, Counter())[reason] += 1
            rejection_side_counts.setdefault(strategy, Counter())[side] += 1
            rejection_examples.setdefault(strategy, {}).setdefault(reason, ts_text)

    vwap = _SessionVWAP()
    roll_1m = _OneMinuteRollup()
    open_positions: List[_OpenScalp] = []
    trades: List[Dict[str, Any]] = []
    recent_lows: List[float] = []
    recent_highs: List[float] = []
    loss_cooldown_until: Dict[Direction, pd.Timestamp] = {}
    same_direction_losses: Dict[Direction, int] = {
        Direction.LONG: 0,
        Direction.SHORT: 0,
    }
    direction_locked: Dict[Direction, bool] = {
        Direction.LONG: False,
        Direction.SHORT: False,
    }
    trail_n = max(int(cfg.scalper_trail_swing_bars), 1)
    prev_5m: Optional[Bar] = None
    bar_index = 0
    bars_1m_native = [
        _one_min_bar(pd.Timestamp(ts), row)
        for ts, row in (df_1m.iterrows() if use_native_1m else [])
    ]
    next_1m_i = 0
    bars_15m_native = [
        _fifteen_min_bar(pd.Timestamp(ts), row)
        for ts, row in (df_15m.iterrows() if use_native_15m else [])
    ]
    next_15m_i = 0

    total = len(df)
    for i, (ts, row) in enumerate(df.iterrows(), start=1):
        if progress_cb is not None:
            progress_cb(i, total, str(ts))

        if prev_5m is not None:
            engine.on_bar_5m(prev_5m)

        if use_real_5s:
            bucket_end = pd.Timestamp(ts) + pd.Timedelta(minutes=5)
            df_bucket = df_5s[
                (df_5s.index >= pd.Timestamp(ts))
                & (df_5s.index < bucket_end)
            ]
            bars_5s = [
                _five_sec_bar(pd.Timestamp(t5), row5)
                for t5, row5 in df_bucket.iterrows()
            ]
        else:
            bars_5s = _synthetic_5s_bars(pd.Timestamp(ts), row)

        for bar in bars_5s:
            bar_index += 1
            recent_lows.append(bar.low)
            recent_highs.append(bar.high)
            recent_lows = recent_lows[-trail_n:]
            recent_highs = recent_highs[-trail_n:]

            survivors: List[_OpenScalp] = []
            for pos in open_positions:
                closed = _manage_position(
                    pos, bar, cfg, bar_index=bar_index,
                    recent_lows=recent_lows, recent_highs=recent_highs,
                    symbol=symbol, run_id=int(run_id),
                    synthetic_5s=synthetic_5s, data_source=data_source,
                )
                if closed is None:
                    survivors.append(pos)
                else:
                    _record_replay_position_result(
                        pos,
                        closed,
                        cfg,
                        loss_cooldown_until,
                        same_direction_losses,
                        direction_locked,
                    )
                    trades.append(closed)
            open_positions = survivors

            before = len(pending_signals)
            vwap.update_bar(bar)
            _maybe_reset_replay_direction_locks(
                bar,
                vwap.value,
                cfg,
                loss_cooldown_until,
                same_direction_losses,
                direction_locked,
            )
            engine.on_bar_5s(bar, vwap.value)
            if use_native_15m:
                while next_15m_i < len(bars_15m_native) and bars_15m_native[next_15m_i].ts <= bar.ts:
                    engine.on_bar_15m(bars_15m_native[next_15m_i])
                    next_15m_i += 1
            if use_native_1m:
                while next_1m_i < len(bars_1m_native) and bars_1m_native[next_1m_i].ts <= bar.ts:
                    engine.on_bar_1m(bars_1m_native[next_1m_i])
                    _capture_1m_rejections()
                    next_1m_i += 1
            else:
                completed_1m = roll_1m.update(bar)
                if completed_1m is not None:
                    engine.on_bar_1m(completed_1m)
                    _capture_1m_rejections()
            for sig in pending_signals[before:]:
                if any(p.direction == sig.direction for p in open_positions):
                    continue
                if _replay_entry_cooldown_reason(
                    sig,
                    loss_cooldown_until,
                    direction_locked,
                ):
                    continue
                entry = _entry_from_signal(sig, cfg, bar_index)
                if entry is not None:
                    if entry.signal_debug is None:
                        entry.signal_debug = {}
                    signal_entry_source = (
                        entry_source
                        if sig.strategy in {
                            "vwap_band_reversal",
                            "vwap_trend_continuation",
                            "vwap_trend_start",
                        }
                        else data_source
                    )
                    entry.signal_debug.setdefault("entry_bar_source", signal_entry_source)
                    entry.signal_debug.setdefault("macro_bar_source", macro_source)
                    entry.signal_debug.setdefault(
                        "macro_15m_source",
                        "bars_15m" if use_native_15m else "derived_from_5m",
                    )
                    open_positions.append(entry)

        prev_5m = _five_min_bar(pd.Timestamp(ts), row)

    if prev_5m is not None:
        final_bar = Bar(
            ts=prev_5m.ts,
            open=prev_5m.close,
            high=prev_5m.close,
            low=prev_5m.close,
            close=prev_5m.close,
            volume=0.0,
        )
        for pos in open_positions:
            trades.append(_close_position(
                pos, final_bar, cfg, exit_price=final_bar.close,
                reason="timestop", bar_index=bar_index,
                symbol=symbol, run_id=int(run_id),
                synthetic_5s=synthetic_5s, data_source=data_source,
            ))

    inserted = cache.bt_trades_insert(trades) if trades else 0
    by_strategy = _strategy_stats(trades)
    signal_counts = Counter(str(sig.strategy or "unknown") for sig in pending_signals)
    replay_rejections = {
        strategy: {
            "total": int(sum(counter.values())),
            "by_reason": dict(counter),
            "by_side": dict(rejection_side_counts.get(strategy, Counter())),
            "examples": dict(rejection_examples.get(strategy, {})),
        }
        for strategy, counter in rejection_counts.items()
    }
    try:
        run_for_cfg = cache.bt_run_get(int(run_id)) or {}
        replay_cfg_summary = json.loads(run_for_cfg.get("cfg_json") or "{}")
    except Exception:  # noqa: BLE001
        replay_cfg_summary = {}
    replay_cfg_summary["scalper_replay_signals_by_strategy"] = dict(signal_counts)
    replay_cfg_summary["scalper_replay_rejections_by_strategy"] = replay_rejections
    summary = {
        "run_id": int(run_id),
        "symbol": symbol,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "bars_1m": int(len(df_1m)) if use_native_1m else 0,
        "bars_5m": int(len(df)),
        "bars_15m": int(len(df_15m)) if use_native_15m else 0,
        "bars_5s": int(len(df_5s)) if use_real_5s else 0,
        "synthetic_5s": synthetic_5s,
        "data_source": data_source,
        "entry_source": entry_source,
        "macro_source": macro_source,
        "macro_15m_source": "bars_15m" if use_native_15m else "derived_from_5m",
        "signals": int(len(pending_signals)),
        "trades": int(inserted),
        "by_strategy": by_strategy,
        "signals_by_strategy": dict(signal_counts),
        "rejections_by_strategy": replay_rejections,
    }
    cache.bt_run_update(
        int(run_id),
        status="replay_done",
        cfg_summary=replay_cfg_summary,
        notes=(
            f"scalper replay source={data_source} bars_5m={len(df)} "
            f"signals={len(pending_signals)} "
            f"trades={inserted}"
        ),
        finished=True,
    )
    return summary


def _strategy_stats(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    buckets: Dict[str, List[float]] = {}
    for row in rows:
        if row.get("pct_return") is None:
            continue
        buckets.setdefault(str(row.get("profile") or "unknown"), []).append(
            float(row["pct_return"])
        )
    out: Dict[str, Dict[str, Any]] = {}
    for strategy, rets in buckets.items():
        wins = [r for r in rets if r > 0]
        losses = [-r for r in rets if r <= 0]
        total_loss = sum(losses)
        out[strategy] = {
            "n": len(rets),
            "wins": len(wins),
            "losses": len(rets) - len(wins),
            "win_rate": len(wins) / len(rets) if rets else 0.0,
            "avg_return": sum(rets) / len(rets) if rets else 0.0,
            "profit_factor": (
                sum(wins) / total_loss if total_loss > 0
                else (None if wins else 0.0)
            ),
        }
    return out


def _ts_to_py(ts: pd.Timestamp) -> datetime:
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return ts.to_pydatetime()


def _maybe_float(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:
        return None
    return f


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default=None)
    parser.add_argument("--start", default=None, help="YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="YYYY-MM-DD")
    parser.add_argument("--run-id", type=int, default=None)
    parser.add_argument("--fetch-missing", action="store_true",
                        help="Fetch real SPY 5m and 5s bars before replay")
    parser.add_argument("--no-fetch-1m", action="store_true",
                        help="With --fetch-missing, skip native 1m fetch")
    parser.add_argument("--no-fetch-5m", action="store_true",
                        help="With --fetch-missing, skip the real 5m fetch")
    parser.add_argument("--no-fetch-15m", action="store_true",
                        help="With --fetch-missing, skip native 15m fetch")
    parser.add_argument("--no-fetch-5s", action="store_true",
                        help="With --fetch-missing, skip the real 5s fetch")
    parser.add_argument("--fetch-5s-sleep", type=float, default=10.5,
                        help="Delay between 5s historical requests")
    parser.add_argument("--force-fetch", action="store_true",
                        help="Refetch 5s chunks even when coverage says present")
    args = parser.parse_args(argv)

    cache = ScannerCache()
    cfg = ScannerConfig()
    start_d = date.fromisoformat(args.start) if args.start else None
    end_d = date.fromisoformat(args.end) if args.end else None
    symbol = (args.symbol or cfg.scalper_symbol or "SPY").upper()
    if args.run_id is not None and (start_d is None or end_d is None):
        run = cache.bt_run_get(int(args.run_id))
        if run is None:
            raise ValueError(f"run_id {args.run_id} not found")
        start_d = date.fromisoformat(str(run["start_date"]))
        end_d = date.fromisoformat(str(run["end_date"]))

    if args.fetch_missing:
        if start_d is None or end_d is None:
            raise ValueError("--fetch-missing requires --start/--end or --run-id")
        fetch_summary = asyncio.run(fetch_scalper_replay_data(
            symbol=symbol,
            start_date=start_d,
            end_date=end_d,
            cache=cache,
            cfg=cfg,
            fetch_1m=not args.no_fetch_1m,
            fetch_5m=not args.no_fetch_5m,
            fetch_15m=not args.no_fetch_15m,
            fetch_5s=not args.no_fetch_5s,
            sleep_seconds=float(args.fetch_5s_sleep),
            force=bool(args.force_fetch),
        ))
        log.info("scalper fetch summary: %s", fetch_summary)

    summary = run_scalper_replay(
        symbol=symbol,
        start_date=start_d,
        end_date=end_d,
        run_id=args.run_id,
        cache=cache,
        cfg=cfg,
    )
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
