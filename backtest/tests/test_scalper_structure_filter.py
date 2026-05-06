"""Smoke tests for the scalper's structure-aware signal modules.

The same synthetic 5s impulse-pullback continuation should be blocked
inside a closed-5m range and allowed only after a closed-5m breakout in
the same direction. The file also covers breakout-retest continuation
and VWAP reclaim/reject signals.
"""
from __future__ import annotations

import sys
import types
import zoneinfo
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Importing the scalper package also imports IBKR-facing modules. The
# signal tests below never touch IBKR, so provide a tiny import-time stub
# when the optional dependency is not installed in the test environment.
if "ib_async" not in sys.modules:
    ib_async_stub = types.ModuleType("ib_async")

    class _Contract:
        def __init__(self, *args, **kwargs) -> None:
            pass

    ib_async_stub.Option = _Contract
    ib_async_stub.Stock = _Contract
    sys.modules["ib_async"] = ib_async_stub

try:
    zoneinfo.ZoneInfo("America/New_York")
except Exception:  # noqa: BLE001
    zoneinfo.ZoneInfo = lambda _key: timezone.utc  # type: ignore[assignment]

from scalper.feed import Bar  # noqa: E402
from scalper.signals import Direction, SignalConfig, SignalEngine  # noqa: E402

ET = timezone.utc


def _bar(
    ts: datetime,
    open_: float,
    high: float,
    low: float,
    close: float,
    volume: float = 1_000,
) -> Bar:
    return Bar(
        ts=ts, open=open_, high=high, low=low, close=close, volume=volume
    )


def _cfg(**overrides) -> SignalConfig:
    values = dict(
        impulse_min_pct=0.0020,
        impulse_lookback_bars=4,
        pullback_min_pct=0.25,
        pullback_max_pct=0.60,
        arm_timeout_s=120,
        fire_cooldown_s=0,
        bias_ema_period=0,
        structure_filter_enabled=True,
        structure_lookback_bars=3,
        structure_break_buffer_pct=0.0,
        structure_valid_bars=6,
        vwap_gain_enabled=False,
        vwap_loss_enabled=False,
    )
    values.update(overrides)
    return SignalConfig(**values)


def _seed_inside_5m_range(engine: SignalEngine, start: datetime) -> None:
    bars = [
        _bar(start, 100.00, 100.20, 99.80, 100.00),
        _bar(start + timedelta(minutes=5), 100.00, 100.15, 99.85, 100.05),
        _bar(start + timedelta(minutes=10), 100.05, 100.20, 99.90, 100.10),
        _bar(start + timedelta(minutes=15), 100.10, 100.18, 99.95, 100.12),
    ]
    for bar in bars:
        engine.on_bar_5m(bar)


def _seed_bullish_5m_break(engine: SignalEngine, start: datetime) -> None:
    bars = [
        _bar(start, 100.00, 100.20, 99.80, 100.00),
        _bar(start + timedelta(minutes=5), 100.00, 100.15, 99.85, 100.05),
        _bar(start + timedelta(minutes=10), 100.05, 100.20, 99.90, 100.10),
        _bar(start + timedelta(minutes=15), 100.10, 100.40, 100.00, 100.35),
    ]
    for bar in bars:
        engine.on_bar_5m(bar)


def _long_5s_setup(start: datetime, base: float = 100.40) -> list[Bar]:
    return [
        _bar(start, base - 0.01, base + 0.05, base - 0.05, base),
        _bar(start + timedelta(seconds=5), base, base + 0.08, base, base + 0.05),
        _bar(
            start + timedelta(seconds=10),
            base + 0.05,
            base + 0.13,
            base + 0.05,
            base + 0.10,
        ),
        _bar(
            start + timedelta(seconds=15),
            base + 0.10,
            base + 0.18,
            base + 0.10,
            base + 0.15,
        ),
        _bar(
            start + timedelta(seconds=20),
            base + 0.15,
            base + 0.32,
            base + 0.14,
            base + 0.30,
        ),
        _bar(
            start + timedelta(seconds=25),
            base + 0.30,
            base + 0.31,
            base + 0.20,
            base + 0.23,
        ),
        _bar(
            start + timedelta(seconds=30),
            base + 0.23,
            base + 0.33,
            base + 0.22,
            base + 0.31,
        ),
    ]


def _run_long_setup(engine: SignalEngine, start: datetime) -> list:
    fires: list = []
    engine.on_fire(fires.append)
    for bar in _long_5s_setup(start):
        engine.on_bar_5s(bar, vwap=None)
    return fires


def test_structure_blocks_inside_range_long_setup() -> None:
    engine = SignalEngine(_cfg())
    start = datetime(2026, 4, 27, 10, 0, tzinfo=ET)
    _seed_inside_5m_range(engine, start)

    fires = _run_long_setup(engine, start + timedelta(minutes=20))

    assert engine.structure.state_summary()["ready"] is True
    assert engine.structure.bias is None
    assert fires == []


def test_structure_allows_long_after_bullish_break() -> None:
    engine = SignalEngine(_cfg())
    start = datetime(2026, 4, 27, 10, 0, tzinfo=ET)
    _seed_bullish_5m_break(engine, start)

    fires = _run_long_setup(engine, start + timedelta(minutes=20))

    assert engine.structure.bias == Direction.LONG
    assert len(fires) == 1
    assert fires[0].direction == Direction.LONG


def test_breakout_retest_fires_after_5m_break_level_reclaim() -> None:
    engine = SignalEngine(_cfg(
        impulse_pullback_enabled=False,
        breakout_retest_enabled=True,
        breakout_retest_tolerance_pct=0.0010,
        breakout_retest_fail_pct=0.0020,
        vwap_reclaim_enabled=False,
    ))
    fires: list = []
    engine.on_fire(fires.append)
    start = datetime(2026, 4, 27, 10, 0, tzinfo=ET)
    _seed_bullish_5m_break(engine, start)

    for bar in [
        _bar(start + timedelta(minutes=20), 100.34, 100.36, 100.24, 100.28),
        _bar(
            start + timedelta(minutes=20, seconds=5),
            100.25,
            100.33,
            100.18,
            100.29,
        ),
    ]:
        engine.on_bar_5s(bar, vwap=100.00)

    assert len(fires) == 1
    assert fires[0].strategy == "breakout_retest"
    assert fires[0].direction == Direction.LONG


def test_vwap_reclaim_fires_after_adverse_pierce() -> None:
    engine = SignalEngine(_cfg(
        impulse_pullback_enabled=False,
        breakout_retest_enabled=False,
        vwap_reclaim_enabled=True,
        vwap_reclaim_min_excursion_pct=0.0010,
        vwap_reclaim_buffer_pct=0.0001,
        vwap_reclaim_require_structure=False,
    ))
    fires: list = []
    engine.on_fire(fires.append)
    start = datetime(2026, 4, 27, 10, 0, tzinfo=ET)

    for bar in [
        _bar(start, 100.02, 100.03, 99.85, 99.90),
        _bar(start + timedelta(seconds=5), 99.92, 100.08, 99.91, 100.05),
    ]:
        engine.on_bar_5s(bar, vwap=100.00)

    assert len(fires) == 1
    assert fires[0].strategy == "vwap_reclaim"
    assert fires[0].direction == Direction.LONG


def test_vwap_reject_fires_after_adverse_squeeze() -> None:
    engine = SignalEngine(_cfg(
        impulse_pullback_enabled=False,
        breakout_retest_enabled=False,
        vwap_reclaim_enabled=True,
        vwap_reclaim_min_excursion_pct=0.0010,
        vwap_reclaim_buffer_pct=0.0001,
        vwap_reclaim_require_structure=False,
    ))
    fires: list = []
    engine.on_fire(fires.append)
    start = datetime(2026, 4, 27, 10, 0, tzinfo=ET)

    for bar in [
        _bar(start, 99.98, 100.15, 99.97, 100.10),
        _bar(start + timedelta(seconds=5), 100.08, 100.09, 99.94, 99.95),
    ]:
        engine.on_bar_5s(bar, vwap=100.00)

    assert len(fires) == 1
    assert fires[0].strategy == "vwap_reclaim"
    assert fires[0].direction == Direction.SHORT


def test_vwap_loss_fires_on_cross_below_vwap() -> None:
    engine = SignalEngine(_cfg(
        impulse_pullback_enabled=False,
        breakout_retest_enabled=False,
        vwap_reclaim_enabled=False,
        vwap_loss_enabled=True,
        vwap_loss_buffer_pct=0.0001,
        vwap_loss_min_prior_distance_pct=0.0001,
        vwap_loss_min_body_ratio=0.50,
        vwap_loss_require_structure=False,
    ))
    fires: list = []
    engine.on_fire(fires.append)
    start = datetime(2026, 4, 27, 10, 0, tzinfo=ET)

    for bar in [
        _bar(start, 100.10, 100.20, 100.06, 100.15),
        _bar(start + timedelta(seconds=5), 100.12, 100.13, 99.94, 99.95),
    ]:
        engine.on_bar_5s(bar, vwap=100.00)

    assert len(fires) == 1
    assert fires[0].strategy == "vwap_loss"
    assert fires[0].direction == Direction.SHORT


def test_vwap_loss_requires_previous_close_above_vwap() -> None:
    engine = SignalEngine(_cfg(
        impulse_pullback_enabled=False,
        breakout_retest_enabled=False,
        vwap_reclaim_enabled=False,
        vwap_loss_enabled=True,
        vwap_loss_buffer_pct=0.0001,
        vwap_loss_min_prior_distance_pct=0.0001,
        vwap_loss_min_body_ratio=0.50,
        vwap_loss_require_structure=False,
    ))
    fires: list = []
    engine.on_fire(fires.append)
    start = datetime(2026, 4, 27, 10, 0, tzinfo=ET)

    for bar in [
        _bar(start, 99.98, 100.04, 99.94, 99.97),
        _bar(start + timedelta(seconds=5), 99.98, 100.01, 99.88, 99.90),
    ]:
        engine.on_bar_5s(bar, vwap=100.00)

    assert fires == []


def test_vwap_gain_fires_on_cross_above_vwap() -> None:
    engine = SignalEngine(_cfg(
        impulse_pullback_enabled=False,
        breakout_retest_enabled=False,
        vwap_reclaim_enabled=False,
        vwap_gain_enabled=True,
        vwap_gain_buffer_pct=0.0001,
        vwap_gain_min_prior_distance_pct=0.0001,
        vwap_gain_min_body_ratio=0.50,
        vwap_gain_require_structure=False,
    ))
    fires: list = []
    engine.on_fire(fires.append)
    start = datetime(2026, 4, 27, 10, 0, tzinfo=ET)

    for bar in [
        _bar(start, 99.90, 99.94, 99.80, 99.85),
        _bar(start + timedelta(seconds=5), 99.88, 100.14, 99.87, 100.12),
    ]:
        engine.on_bar_5s(bar, vwap=100.00)

    assert len(fires) == 1
    assert fires[0].strategy == "vwap_gain"
    assert fires[0].direction == Direction.LONG


def test_vwap_gain_requires_previous_close_below_vwap() -> None:
    engine = SignalEngine(_cfg(
        impulse_pullback_enabled=False,
        breakout_retest_enabled=False,
        vwap_reclaim_enabled=False,
        vwap_gain_enabled=True,
        vwap_gain_buffer_pct=0.0001,
        vwap_gain_min_prior_distance_pct=0.0001,
        vwap_gain_min_body_ratio=0.50,
        vwap_gain_require_structure=False,
    ))
    fires: list = []
    engine.on_fire(fires.append)
    start = datetime(2026, 4, 27, 10, 0, tzinfo=ET)

    for bar in [
        _bar(start, 100.02, 100.06, 99.98, 100.03),
        _bar(start + timedelta(seconds=5), 100.02, 100.16, 100.01, 100.12),
    ]:
        engine.on_bar_5s(bar, vwap=100.00)

    assert fires == []


def test_vwap_band_reversal_fires_long_on_1m_lower_band_cross() -> None:
    engine = SignalEngine(_cfg(
        impulse_pullback_enabled=False,
        breakout_retest_enabled=False,
        vwap_reclaim_enabled=False,
        vwap_band_reversal_enabled=True,
        vwap_band_reversal_min_session_bars=2,
        vwap_band_reversal_min_body_ratio=0.20,
        vwap_band_reversal_buffer_cents=0.0,
        vwap_band_reversal_min_prior_distance_cents=0.0,
        vwap_band_reversal_min_prior_atr_mult=0.0,
        vwap_band_reversal_min_reward_to_vwap_r=0.0,
        vwap_band_reversal_min_band_width_points=0.0,
        vwap_band_reversal_require_body_direction=True,
        vwap_band_reversal_require_strong_close=False,
        vwap_band_reversal_require_regime_filter=False,
        vwap_band_reversal_require_ema_filter=False,
    ))
    fires: list = []
    engine.on_fire(fires.append)
    start = datetime(2026, 4, 27, 10, 0, tzinfo=ET)

    for bar in [
        _bar(start, 100.0, 100.1, 99.9, 100.0),
        _bar(start + timedelta(minutes=1), 100.0, 100.1, 99.9, 100.0),
        _bar(start + timedelta(minutes=2), 100.0, 100.1, 97.8, 98.0),
        _bar(start + timedelta(minutes=3), 97.9, 99.2, 97.7, 99.0),
    ]:
        engine.on_bar_1m(bar)

    assert len(fires) == 1
    assert fires[0].strategy == "vwap_band_reversal"
    assert fires[0].direction == Direction.LONG


def test_vwap_band_reversal_fires_short_on_1m_upper_band_cross() -> None:
    engine = SignalEngine(_cfg(
        impulse_pullback_enabled=False,
        breakout_retest_enabled=False,
        vwap_reclaim_enabled=False,
        vwap_band_reversal_enabled=True,
        vwap_band_reversal_min_session_bars=2,
        vwap_band_reversal_min_body_ratio=0.20,
        vwap_band_reversal_buffer_cents=0.0,
        vwap_band_reversal_min_prior_distance_cents=0.0,
        vwap_band_reversal_min_prior_atr_mult=0.0,
        vwap_band_reversal_min_reward_to_vwap_r=0.0,
        vwap_band_reversal_min_band_width_points=0.0,
        vwap_band_reversal_require_body_direction=True,
        vwap_band_reversal_require_strong_close=False,
        vwap_band_reversal_require_regime_filter=False,
        vwap_band_reversal_require_ema_filter=False,
    ))
    fires: list = []
    engine.on_fire(fires.append)
    start = datetime(2026, 4, 27, 10, 0, tzinfo=ET)

    for bar in [
        _bar(start, 100.0, 100.1, 99.9, 100.0),
        _bar(start + timedelta(minutes=1), 100.0, 100.1, 99.9, 100.0),
        _bar(start + timedelta(minutes=2), 100.0, 102.2, 99.9, 102.0),
        _bar(start + timedelta(minutes=3), 102.1, 102.3, 100.8, 101.0),
    ]:
        engine.on_bar_1m(bar)

    assert len(fires) == 1
    assert fires[0].strategy == "vwap_band_reversal"
    assert fires[0].direction == Direction.SHORT


def test_big_candle_fires_on_next_high_break() -> None:
    engine = SignalEngine(_cfg(
        impulse_pullback_enabled=False,
        breakout_retest_enabled=False,
        vwap_reclaim_enabled=False,
        big_candle_enabled=True,
        big_candle_lookback_bars=3,
        big_candle_range_mult=2.0,
        big_candle_volume_mult=1.5,
        big_candle_body_min_ratio=0.65,
        big_candle_close_near_extreme_ratio=0.20,
        big_candle_vwap_atr_max_mult=10.0,
        big_candle_ema_period_5s=0,
        big_candle_atr_period_5s=3,
        big_candle_tick_size=0.01,
        big_candle_breakout_buffer_ticks=1,
        big_candle_timeout_bars=1,
    ))
    fires: list = []
    engine.on_fire(fires.append)
    start = datetime(2026, 4, 27, 10, 0, tzinfo=ET)

    for bar in [
        _bar(start, 100.00, 100.05, 99.95, 100.01),
        _bar(start + timedelta(seconds=5), 100.01, 100.06, 99.96, 100.02),
        _bar(start + timedelta(seconds=10), 100.02, 100.07, 99.97, 100.03),
        _bar(
            start + timedelta(seconds=15),
            100.07,
            100.34,
            100.04,
            100.32,
            volume=2_500,
        ),
        _bar(
            start + timedelta(seconds=20),
            100.35,
            100.38,
            100.34,
            100.36,
        ),
    ]:
        engine.on_bar_5s(bar, vwap=100.25)

    assert len(fires) == 1
    assert fires[0].strategy == "big_candle"
    assert fires[0].direction == Direction.LONG
    assert abs(fires[0].trigger_price - 100.35) < 0.0001


def test_big_candle_fires_on_next_low_break() -> None:
    engine = SignalEngine(_cfg(
        impulse_pullback_enabled=False,
        breakout_retest_enabled=False,
        vwap_reclaim_enabled=False,
        big_candle_enabled=True,
        big_candle_lookback_bars=3,
        big_candle_range_mult=2.0,
        big_candle_volume_mult=1.5,
        big_candle_body_min_ratio=0.65,
        big_candle_close_near_extreme_ratio=0.20,
        big_candle_vwap_atr_max_mult=10.0,
        big_candle_ema_period_5s=0,
        big_candle_atr_period_5s=3,
        big_candle_tick_size=0.01,
        big_candle_breakout_buffer_ticks=1,
        big_candle_timeout_bars=1,
    ))
    fires: list = []
    engine.on_fire(fires.append)
    start = datetime(2026, 4, 27, 10, 0, tzinfo=ET)

    for bar in [
        _bar(start, 100.00, 100.05, 99.95, 99.99),
        _bar(start + timedelta(seconds=5), 99.99, 100.04, 99.94, 99.98),
        _bar(start + timedelta(seconds=10), 99.98, 100.03, 99.93, 99.97),
        _bar(
            start + timedelta(seconds=15),
            100.02,
            100.05,
            99.75,
            99.78,
            volume=2_500,
        ),
        _bar(
            start + timedelta(seconds=20),
            99.74,
            99.75,
            99.70,
            99.72,
        ),
    ]:
        engine.on_bar_5s(bar, vwap=99.90)

    assert len(fires) == 1
    assert fires[0].strategy == "big_candle"
    assert fires[0].direction == Direction.SHORT
    assert abs(fires[0].trigger_price - 99.74) < 0.0001


def test_big_candle_uses_price_pct_vwap_floor() -> None:
    engine = SignalEngine(_cfg(
        impulse_pullback_enabled=False,
        breakout_retest_enabled=False,
        vwap_reclaim_enabled=False,
        big_candle_enabled=True,
        big_candle_lookback_bars=3,
        big_candle_range_mult=2.0,
        big_candle_volume_mult=1.5,
        big_candle_body_min_ratio=0.65,
        big_candle_close_near_extreme_ratio=0.20,
        big_candle_vwap_atr_max_mult=0.01,
        big_candle_vwap_min_distance_pct=0.0015,
        big_candle_ema_period_5s=0,
        big_candle_atr_period_5s=3,
        big_candle_tick_size=0.01,
        big_candle_breakout_buffer_ticks=1,
        big_candle_timeout_bars=1,
    ))
    fires: list = []
    engine.on_fire(fires.append)
    start = datetime(2026, 4, 27, 10, 0, tzinfo=ET)

    for bar in [
        _bar(start, 100.00, 100.05, 99.95, 100.01),
        _bar(start + timedelta(seconds=5), 100.01, 100.06, 99.96, 100.02),
        _bar(start + timedelta(seconds=10), 100.02, 100.07, 99.97, 100.03),
        _bar(
            start + timedelta(seconds=15),
            100.07,
            100.34,
            100.04,
            100.32,
            volume=2_500,
        ),
        _bar(
            start + timedelta(seconds=20),
            100.35,
            100.38,
            100.34,
            100.36,
        ),
    ]:
        engine.on_bar_5s(bar, vwap=100.22)

    assert len(fires) == 1
    assert fires[0].strategy == "big_candle"
    assert fires[0].direction == Direction.LONG


if __name__ == "__main__":
    test_structure_blocks_inside_range_long_setup()
    test_structure_allows_long_after_bullish_break()
    test_breakout_retest_fires_after_5m_break_level_reclaim()
    test_vwap_reclaim_fires_after_adverse_pierce()
    test_vwap_reject_fires_after_adverse_squeeze()
    test_vwap_loss_fires_on_cross_below_vwap()
    test_vwap_loss_requires_previous_close_above_vwap()
    test_vwap_gain_fires_on_cross_above_vwap()
    test_vwap_gain_requires_previous_close_below_vwap()
    test_vwap_band_reversal_fires_long_on_1m_lower_band_cross()
    test_vwap_band_reversal_fires_short_on_1m_upper_band_cross()
    test_big_candle_fires_on_next_high_break()
    test_big_candle_fires_on_next_low_break()
    test_big_candle_uses_price_pct_vwap_floor()
    print("OK: scalper structure/retest/VWAP/big-candle smoke tests passed")
