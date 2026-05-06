"""Deterministic tests for the 1m VWAP/EMA trend-continuation scalper."""
from __future__ import annotations

import sys
import types
import zoneinfo
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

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
from scalper.signals import (  # noqa: E402
    Direction,
    FireSignal,
    MacroTrendResult,
    SignalConfig,
    SignalEngine,
    VwapEmaTrendContinuationStrategy,
    VwapEmaTrendStartStrategy,
    detect_macro_trend,
)

ET = timezone.utc


def _bar(
    ts: datetime,
    open_: float,
    high: float,
    low: float,
    close: float,
    volume: float = 10_000,
) -> Bar:
    return Bar(ts=ts, open=open_, high=high, low=low, close=close, volume=volume)


def _cfg(**overrides) -> SignalConfig:
    values = dict(
        impulse_pullback_enabled=False,
        big_candle_enabled=False,
        breakout_retest_enabled=False,
        vwap_reclaim_enabled=False,
        vwap_gain_enabled=False,
        vwap_loss_enabled=False,
        vwap_band_reversal_enabled=False,
        vwap_trend_continuation_enabled=True,
        vwap_trend_start_enabled=False,
        vwap_trend_continuation_require_macro_trend=True,
        fire_cooldown_s=0,
        macro_trend_min_5m_session_bars=6,
        macro_trend_min_15m_session_bars=2,
        macro_trend_5m_fast_ema=2,
        macro_trend_5m_mid_ema=3,
        macro_trend_5m_slow_ema=4,
        macro_trend_15m_fast_ema=2,
        macro_trend_15m_slow_ema=3,
        macro_trend_score_threshold=5,
        vwap_trend_continuation_min_session_bars=6,
        vwap_trend_continuation_fast_ema=2,
        vwap_trend_continuation_slow_ema=3,
        vwap_trend_continuation_vwap_slope_lookback_bars=2,
        vwap_trend_continuation_min_vwap_slope_points=0.01,
        vwap_trend_continuation_min_ema_separation_points=0.01,
        vwap_trend_continuation_required_closes_above_below_vwap=3,
        vwap_trend_continuation_closes_lookback=4,
        vwap_trend_continuation_structure_lookback_bars=4,
        vwap_trend_continuation_pullback_lookback_bars=5,
        vwap_trend_continuation_pullback_tolerance_points=0.05,
        vwap_trend_continuation_pullback_max_distance_from_vwap_points=0.40,
        vwap_trend_continuation_pullback_max_distance_from_ema21_points=0.30,
        vwap_trend_continuation_require_pullback_touch=True,
        vwap_trend_continuation_max_break_beyond_vwap_points=0.08,
        vwap_trend_continuation_reclaim_buffer_points=0.01,
        vwap_trend_continuation_min_body_ratio=0.35,
        vwap_trend_continuation_min_close_location=0.60,
        vwap_trend_continuation_stop_buffer_points=0.02,
        vwap_trend_continuation_stop_buffer_atr_mult=0.0,
        vwap_trend_continuation_min_stop_distance_points=0.02,
        vwap_trend_continuation_max_stop_distance_points=0.60,
        vwap_trend_continuation_max_distance_from_vwap_points=10.0,
        vwap_trend_continuation_max_distance_from_vwap_atr_mult=100.0,
        vwap_trend_continuation_require_deep_pullback_when_extended=False,
        vwap_trend_continuation_shallow_pullback_max_vwap_distance_atr=100.0,
        vwap_trend_continuation_use_headroom_filter=False,
        vwap_trend_continuation_min_headroom_r=0.80,
        vwap_trend_continuation_headroom_lookback_bars=20,
    )
    values.update(overrides)
    return SignalConfig(**values)


def _start_cfg(**overrides) -> SignalConfig:
    values = dict(
        vwap_trend_continuation_enabled=False,
        vwap_trend_start_enabled=True,
        vwap_trend_start_min_session_bars=8,
        vwap_trend_start_fast_ema=2,
        vwap_trend_start_slow_ema=4,
        vwap_trend_start_atr_period_1m=3,
        vwap_trend_start_band_mult=1.0,
        vwap_trend_start_min_macro_score=3.0,
        vwap_trend_start_require_5m_vwap_side=True,
        vwap_trend_start_cross_lookback_bars=6,
        vwap_trend_start_vwap_slope_lookback_bars=2,
        vwap_trend_start_min_vwap_slope_points=0.0,
        vwap_trend_start_min_ema_separation_points=0.01,
        vwap_trend_start_required_closes_above_below_vwap=2,
        vwap_trend_start_closes_lookback=4,
        vwap_trend_start_structure_lookback_bars=4,
        vwap_trend_start_pullback_lookback_bars=5,
        vwap_trend_start_pullback_tolerance_points=0.10,
        vwap_trend_start_max_break_beyond_vwap_points=0.30,
        vwap_trend_start_reclaim_buffer_points=0.01,
        vwap_trend_start_min_body_ratio=0.35,
        vwap_trend_start_min_close_location=0.60,
        vwap_trend_start_stop_buffer_points=0.02,
        vwap_trend_start_stop_buffer_atr_mult=0.0,
        vwap_trend_start_use_support_stop=True,
        vwap_trend_start_min_stop_distance_points=0.02,
        vwap_trend_start_max_stop_distance_points=0.80,
    )
    values.update(overrides)
    return _cfg(**values)


def _macro(trend: str, score: float = 6.0) -> MacroTrendResult:
    return MacroTrendResult(
        trend,
        score,
        {
            "trend": trend,
            "score": score,
            "vwap_5m": 100.0,
            "vwap_15m": 100.0,
            "vwap_slope_5m": 0.05 if score >= 0 else -0.05,
        },
    )


def _long_1m_setup(start: datetime) -> list[Bar]:
    return [
        _bar(start, 100.00, 100.12, 99.98, 100.10),
        _bar(start + timedelta(minutes=1), 100.10, 100.24, 100.08, 100.22),
        _bar(start + timedelta(minutes=2), 100.22, 100.36, 100.18, 100.34),
        _bar(start + timedelta(minutes=3), 100.34, 100.46, 100.28, 100.42),
        _bar(start + timedelta(minutes=4), 100.42, 100.45, 100.25, 100.31),
        _bar(start + timedelta(minutes=5), 100.32, 100.58, 100.29, 100.56),
    ]


def _short_1m_setup(start: datetime) -> list[Bar]:
    return [
        _bar(start, 100.00, 100.02, 99.88, 99.90),
        _bar(start + timedelta(minutes=1), 99.90, 99.92, 99.76, 99.78),
        _bar(start + timedelta(minutes=2), 99.78, 99.82, 99.64, 99.66),
        _bar(start + timedelta(minutes=3), 99.66, 99.72, 99.54, 99.58),
        _bar(start + timedelta(minutes=4), 99.58, 99.75, 99.55, 99.69),
        _bar(start + timedelta(minutes=5), 99.68, 99.70, 99.40, 99.42),
    ]


def _start_long_1m_setup(start: datetime) -> list[Bar]:
    closes = [100.00, 99.90, 99.82, 99.86, 100.05, 100.22, 100.16, 100.45]
    bars: list[Bar] = []
    prior = closes[0]
    for i, close in enumerate(closes):
        open_ = prior if i else close
        high = max(open_, close) + 0.08
        low = min(open_, close) - 0.08
        if i == 6:
            high = max(open_, close) + 0.03
            low = close - 0.16
        if i == 7:
            open_ = 100.18
            high = 100.51
            low = 100.17
        bars.append(_bar(start + timedelta(minutes=i), open_, high, low, close))
        prior = close
    return bars


def _start_short_1m_setup(start: datetime) -> list[Bar]:
    closes = [100.00, 100.10, 100.18, 100.14, 99.95, 99.78, 99.84, 99.55]
    bars: list[Bar] = []
    prior = closes[0]
    for i, close in enumerate(closes):
        open_ = prior if i else close
        high = max(open_, close) + 0.08
        low = min(open_, close) - 0.08
        if i == 6:
            high = close + 0.16
            low = min(open_, close) - 0.03
        if i == 7:
            open_ = 99.82
            high = 99.83
            low = 99.49
        bars.append(_bar(start + timedelta(minutes=i), open_, high, low, close))
        prior = close
    return bars


def _run_strategy(
    bars: list[Bar],
    cfg: SignalConfig | None = None,
    macro: MacroTrendResult | None = None,
) -> list[FireSignal]:
    out, _strat = _run_strategy_with_state(bars, cfg, macro)
    return out


def _run_strategy_with_state(
    bars: list[Bar],
    cfg: SignalConfig | None = None,
    macro: MacroTrendResult | None = None,
) -> tuple[list[FireSignal], VwapEmaTrendContinuationStrategy]:
    strat = VwapEmaTrendContinuationStrategy(cfg or _cfg())
    out: list[FireSignal] = []
    for bar in bars:
        out.extend(strat.on_bar_1m(bar, macro=macro))
    return out, strat


def _module2_filter_check(
    *,
    direction: Direction,
    entry: float,
    vwap: float,
    atr: float,
    risk: float,
    pullback: dict,
    cfg: SignalConfig | None = None,
    prior_bars: list[Bar] | None = None,
) -> tuple[str | None, dict]:
    strat = VwapEmaTrendContinuationStrategy(cfg or _cfg())
    strat.vwap_tracker.value = vwap
    strat.atr_1m = atr
    start = datetime(2026, 4, 30, 10, 0, tzinfo=ET)
    if prior_bars is None:
        prior_bars = [
            _bar(start + timedelta(minutes=i), entry, entry + 0.20, entry - 0.20, entry)
            for i in range(3)
        ]
    strat._bars.extend(prior_bars)
    bar = _bar(start + timedelta(minutes=10), entry, entry + 0.05, entry - 0.05, entry)
    strat._bars.append(bar)
    return strat._module2_quality_reject_reason(direction, bar, risk, pullback)


def _run_start_strategy(
    bars: list[Bar],
    cfg: SignalConfig | None = None,
    macro: MacroTrendResult | None = None,
) -> list[FireSignal]:
    strat = VwapEmaTrendStartStrategy(cfg or _start_cfg())
    out: list[FireSignal] = []
    for bar in bars:
        out.extend(strat.on_bar_1m(bar, macro=macro))
    return out


def _start_macro(score: float) -> MacroTrendResult:
    return MacroTrendResult(
        "NEUTRAL",
        score,
        {
            "trend": "NEUTRAL",
            "score": score,
            "close_5m": 101.0 if score > 0 else 99.0,
            "vwap_5m": 100.0,
        },
    )


def test_valid_long_continuation_signal() -> None:
    signals = _run_strategy(
        _long_1m_setup(datetime(2026, 4, 30, 10, 0, tzinfo=ET)),
        macro=_macro("BULL_TREND"),
    )
    assert len(signals) == 1
    assert signals[0].strategy == "vwap_trend_continuation"
    assert signals[0].direction == Direction.LONG
    assert signals[0].stop_underlying_price is not None
    assert signals[0].target2_underlying_price is not None


def test_valid_short_continuation_signal() -> None:
    signals = _run_strategy(
        _short_1m_setup(datetime(2026, 4, 30, 10, 0, tzinfo=ET)),
        macro=_macro("BEAR_TREND", -6.0),
    )
    assert len(signals) == 1
    assert signals[0].direction == Direction.SHORT


def test_module2_long_accepted_when_vwap_distance_within_limit() -> None:
    cfg = _cfg(
        vwap_trend_continuation_max_distance_from_vwap_points=1.0,
        vwap_trend_continuation_max_distance_from_vwap_atr_mult=6.0,
        vwap_trend_continuation_require_deep_pullback_when_extended=True,
        vwap_trend_continuation_use_headroom_filter=False,
    )
    signals = _run_strategy(
        _long_1m_setup(datetime(2026, 4, 30, 10, 0, tzinfo=ET)),
        cfg,
        _macro("BULL_TREND"),
    )
    assert len(signals) == 1
    debug = signals[0].debug
    assert debug["distance_from_vwap_points"] < debug["max_allowed_distance_from_vwap"]
    assert debug["module2_trend_phase"] == "NORMAL"


def test_module2_long_rejected_when_too_extended_from_vwap() -> None:
    cfg = _cfg(
        vwap_trend_continuation_max_distance_from_vwap_points=1.25,
        vwap_trend_continuation_max_distance_from_vwap_atr_mult=6.0,
    )
    reason, debug = _module2_filter_check(
        direction=Direction.LONG,
        entry=657.93,
        vwap=655.30,
        atr=0.223,
        risk=0.24,
        pullback={"touched_ema9": True, "touched_ema21": False, "touched_vwap": False},
        cfg=cfg,
    )
    assert reason == "module2_long_too_extended_from_vwap"
    assert round(debug["distance_from_vwap_atr"], 1) == 11.8
    assert debug["module2_trend_phase"] == "EXTENDED"


def test_module2_short_rejected_when_too_extended_from_vwap() -> None:
    cfg = _cfg(
        vwap_trend_continuation_max_distance_from_vwap_points=1.25,
        vwap_trend_continuation_max_distance_from_vwap_atr_mult=6.0,
    )
    reason, debug = _module2_filter_check(
        direction=Direction.SHORT,
        entry=652.67,
        vwap=655.30,
        atr=0.223,
        risk=0.24,
        pullback={"touched_ema9": True, "touched_ema21": False, "touched_vwap": False},
        cfg=cfg,
    )
    assert reason == "module2_short_too_extended_from_vwap"
    assert round(debug["distance_from_vwap_atr"], 1) == 11.8


def test_module2_long_rejected_for_ema9_only_pullback_while_extended() -> None:
    cfg = _cfg(
        vwap_trend_continuation_max_distance_from_vwap_points=10.0,
        vwap_trend_continuation_max_distance_from_vwap_atr_mult=100.0,
        vwap_trend_continuation_require_deep_pullback_when_extended=True,
        vwap_trend_continuation_shallow_pullback_max_vwap_distance_atr=4.0,
    )
    reason, debug = _module2_filter_check(
        direction=Direction.LONG,
        entry=101.00,
        vwap=100.00,
        atr=0.20,
        risk=0.20,
        pullback={"touched_ema9": True, "touched_ema21": False, "touched_vwap": False},
        cfg=cfg,
    )
    assert reason == "module2_shallow_pullback_while_extended"
    assert debug["ema9_only_pullback"] is True


def test_module2_short_rejected_for_ema9_only_pullback_while_extended() -> None:
    cfg = _cfg(
        vwap_trend_continuation_max_distance_from_vwap_points=10.0,
        vwap_trend_continuation_max_distance_from_vwap_atr_mult=100.0,
        vwap_trend_continuation_require_deep_pullback_when_extended=True,
        vwap_trend_continuation_shallow_pullback_max_vwap_distance_atr=4.0,
    )
    reason, debug = _module2_filter_check(
        direction=Direction.SHORT,
        entry=99.00,
        vwap=100.00,
        atr=0.20,
        risk=0.20,
        pullback={"touched_ema9": True, "touched_ema21": False, "touched_vwap": False},
        cfg=cfg,
    )
    assert reason == "module2_shallow_pullback_while_extended"
    assert debug["ema9_only_pullback"] is True


def test_module2_long_allows_ema9_only_pullback_when_not_extended() -> None:
    cfg = _cfg(
        vwap_trend_continuation_max_distance_from_vwap_points=10.0,
        vwap_trend_continuation_max_distance_from_vwap_atr_mult=100.0,
        vwap_trend_continuation_require_deep_pullback_when_extended=True,
        vwap_trend_continuation_shallow_pullback_max_vwap_distance_atr=4.0,
    )
    reason, debug = _module2_filter_check(
        direction=Direction.LONG,
        entry=100.60,
        vwap=100.00,
        atr=0.20,
        risk=0.20,
        pullback={"touched_ema9": True, "touched_ema21": False, "touched_vwap": False},
        cfg=cfg,
    )
    assert reason is None
    assert round(debug["distance_from_vwap_atr"], 1) == 3.0


def test_module2_long_rejected_when_upside_headroom_too_small() -> None:
    cfg = _cfg(
        vwap_trend_continuation_max_distance_from_vwap_points=10.0,
        vwap_trend_continuation_require_deep_pullback_when_extended=False,
        vwap_trend_continuation_use_headroom_filter=True,
        vwap_trend_continuation_min_headroom_r=0.80,
    )
    start = datetime(2026, 4, 30, 10, 0, tzinfo=ET)
    prior = [_bar(start, 100.40, 100.60, 100.20, 100.50)]
    reason, debug = _module2_filter_check(
        direction=Direction.LONG,
        entry=100.50,
        vwap=100.00,
        atr=0.20,
        risk=0.30,
        pullback={"touched_ema9": False, "touched_ema21": True, "touched_vwap": False},
        cfg=cfg,
        prior_bars=prior,
    )
    assert reason == "module2_long_insufficient_upside_headroom"
    assert round(debug["headroom_r"], 2) == 0.33


def test_module2_short_rejected_when_downside_headroom_too_small() -> None:
    cfg = _cfg(
        vwap_trend_continuation_max_distance_from_vwap_points=10.0,
        vwap_trend_continuation_require_deep_pullback_when_extended=False,
        vwap_trend_continuation_use_headroom_filter=True,
        vwap_trend_continuation_min_headroom_r=0.80,
    )
    start = datetime(2026, 4, 30, 10, 0, tzinfo=ET)
    prior = [_bar(start, 99.60, 99.80, 99.40, 99.50)]
    reason, debug = _module2_filter_check(
        direction=Direction.SHORT,
        entry=99.50,
        vwap=100.00,
        atr=0.20,
        risk=0.30,
        pullback={"touched_ema9": False, "touched_ema21": True, "touched_vwap": False},
        cfg=cfg,
        prior_bars=prior,
    )
    assert reason == "module2_short_insufficient_downside_headroom"
    assert round(debug["headroom_r"], 2) == 0.33


def test_module2_trade_441_shape_is_rejected_as_extended() -> None:
    cfg = _cfg(
        vwap_trend_continuation_max_distance_from_vwap_points=1.25,
        vwap_trend_continuation_max_distance_from_vwap_atr_mult=6.0,
        vwap_trend_continuation_require_deep_pullback_when_extended=True,
        vwap_trend_continuation_shallow_pullback_max_vwap_distance_atr=4.0,
    )
    reason, debug = _module2_filter_check(
        direction=Direction.LONG,
        entry=657.93,
        vwap=655.2967106134051,
        atr=0.22285714285714317,
        risk=0.24,
        pullback={"touched_ema9": True, "touched_ema21": False, "touched_vwap": False},
        cfg=cfg,
    )
    assert reason in {
        "module2_long_too_extended_from_vwap",
        "module2_shallow_pullback_while_extended",
    }
    assert debug["module2_trend_phase"] == "EXTENDED"
    assert round(debug["distance_from_vwap_points"], 2) == 2.63


def test_valid_long_trend_start_signal_allows_soft_macro_lean() -> None:
    signals = _run_start_strategy(
        _start_long_1m_setup(datetime(2026, 4, 30, 10, 0, tzinfo=ET)),
        macro=_start_macro(3.0),
    )
    assert len(signals) == 1
    assert signals[0].strategy == "vwap_trend_start"
    assert signals[0].direction == Direction.LONG
    assert signals[0].debug["macro_trend"] == "NEUTRAL"
    assert signals[0].debug["fresh_ema_cross"] is True


def test_valid_short_trend_start_signal_allows_soft_macro_lean() -> None:
    signals = _run_start_strategy(
        _start_short_1m_setup(datetime(2026, 4, 30, 10, 0, tzinfo=ET)),
        macro=_start_macro(-3.0),
    )
    assert len(signals) == 1
    assert signals[0].strategy == "vwap_trend_start"
    assert signals[0].direction == Direction.SHORT


def test_trend_start_rejects_weak_macro_score() -> None:
    signals = _run_start_strategy(
        _start_long_1m_setup(datetime(2026, 4, 30, 10, 0, tzinfo=ET)),
        macro=_start_macro(2.0),
    )
    assert signals == []


def test_trend_start_rejects_stop_distance_too_small() -> None:
    cfg = _start_cfg(vwap_trend_start_min_stop_distance_points=0.80)
    signals = _run_start_strategy(
        _start_long_1m_setup(datetime(2026, 4, 30, 10, 0, tzinfo=ET)),
        cfg,
        _start_macro(3.0),
    )
    assert signals == []


def test_trend_start_rejects_stop_distance_too_large() -> None:
    cfg = _start_cfg(vwap_trend_start_max_stop_distance_points=0.05)
    signals = _run_start_strategy(
        _start_long_1m_setup(datetime(2026, 4, 30, 10, 0, tzinfo=ET)),
        cfg,
        _start_macro(3.0),
    )
    assert signals == []


def test_failed_signal_when_ema_vwap_trend_is_not_clean() -> None:
    start = datetime(2026, 4, 30, 10, 0, tzinfo=ET)
    bars = [
        _bar(start + timedelta(minutes=i), 100.00, 100.05, 99.95, 100.00)
        for i in range(6)
    ]
    signals = _run_strategy(
        bars,
        macro=_macro("BULL_TREND"),
    )
    assert signals == []


def test_failed_signal_when_macro_trend_is_neutral() -> None:
    signals = _run_strategy(
        _long_1m_setup(datetime(2026, 4, 30, 10, 0, tzinfo=ET)),
        macro=_macro("NEUTRAL", 0.0),
    )
    assert signals == []


def test_failed_signal_when_macro_trend_missing() -> None:
    signals = _run_strategy(
        _long_1m_setup(datetime(2026, 4, 30, 10, 0, tzinfo=ET)),
    )
    assert signals == []


def test_failed_long_because_no_pullback_occurred() -> None:
    cfg = _cfg(
        vwap_trend_continuation_pullback_lookback_bars=1,
        vwap_trend_continuation_pullback_tolerance_points=0.0,
    )
    start = datetime(2026, 4, 30, 10, 0, tzinfo=ET)
    bars = [
        _bar(start + timedelta(minutes=i), 100 + i, 100.90 + i, 100.70 + i, 100.85 + i)
        for i in range(6)
    ]
    signals = _run_strategy(bars, cfg, _macro("BULL_TREND"))
    assert signals == []


def test_failed_short_because_no_pullback_occurred() -> None:
    cfg = _cfg(
        vwap_trend_continuation_pullback_lookback_bars=1,
        vwap_trend_continuation_pullback_tolerance_points=0.0,
    )
    start = datetime(2026, 4, 30, 10, 0, tzinfo=ET)
    bars = [
        _bar(start + timedelta(minutes=i), 100 - i, 99.30 - i, 99.10 - i, 99.15 - i)
        for i in range(6)
    ]
    signals = _run_strategy(bars, cfg, _macro("BEAR_TREND", -6.0))
    assert signals == []


def test_failed_trade_because_stop_distance_is_too_small() -> None:
    cfg = _cfg(vwap_trend_continuation_min_stop_distance_points=0.80)
    signals = _run_strategy(
        _long_1m_setup(datetime(2026, 4, 30, 10, 0, tzinfo=ET)),
        cfg,
        _macro("BULL_TREND"),
    )
    assert signals == []


def test_failed_trade_because_stop_distance_is_too_large() -> None:
    cfg = _cfg(vwap_trend_continuation_max_stop_distance_points=0.05)
    signals = _run_strategy(
        _long_1m_setup(datetime(2026, 4, 30, 10, 0, tzinfo=ET)),
        cfg,
        _macro("BULL_TREND"),
    )
    assert signals == []


def test_macro_trend_detector_detects_bull_and_bear() -> None:
    cfg = _cfg(macro_trend_use_15m_confirmation=False)
    start = datetime(2026, 4, 30, 9, 35, tzinfo=ET)
    bull = [
        _bar(
            start + timedelta(minutes=5 * i),
            100.00 + i * 0.20,
            100.18 + i * 0.20,
            99.96 + i * 0.20,
            100.14 + i * 0.20,
        )
        for i in range(8)
    ]
    bear = [
        _bar(
            start + timedelta(minutes=5 * i),
            100.00 - i * 0.20,
            100.04 - i * 0.20,
            99.82 - i * 0.20,
            99.86 - i * 0.20,
        )
        for i in range(8)
    ]
    assert detect_macro_trend(bull, cfg=cfg).trend == "BULL_TREND"
    assert detect_macro_trend(bear, cfg=cfg).trend == "BEAR_TREND"


def test_macro_structure_requires_higher_high_and_higher_low() -> None:
    cfg = _cfg(
        macro_trend_use_15m_confirmation=False,
        macro_trend_min_5m_session_bars=4,
    )
    start = datetime(2026, 4, 30, 9, 35, tzinfo=ET)
    bars = [
        _bar(start, 100.00, 101.00, 99.00, 100.60),
        _bar(start + timedelta(minutes=5), 100.60, 100.90, 99.10, 100.30),
        _bar(start + timedelta(minutes=10), 100.30, 100.80, 99.20, 100.10),
        _bar(start + timedelta(minutes=15), 100.10, 100.70, 99.30, 100.20),
    ]
    debug = detect_macro_trend(bars, cfg=cfg).debug

    assert debug["higher_high_5m"] is False
    assert debug["higher_low_5m"] is True
    assert debug["higher_high_higher_low_5m"] is False
    assert debug["held_prior_range_low_5m"] is True
    assert debug["bullish_structure_5m"] is False


def test_macro_structure_uses_full_configured_lookback_range() -> None:
    # Macro-trend stability upgrade: ``bullish_structure_5m`` now
    # requires a real CLOSE break of the prior range (wicks no longer
    # qualify). The final bar's close must exceed the 4-bar prior
    # high (102.00) by the ATR-scaled buffer. We zero the buffer so
    # the test checks the lookback span without depending on ATR
    # warm-up.
    cfg = _cfg(
        macro_trend_use_15m_confirmation=False,
        macro_trend_min_5m_session_bars=4,
        macro_trend_5m_structure_lookback_bars=4,
        macro_trend_structure_use_close_break=True,
        macro_trend_structure_break_buffer_atr_mult=0.0,
    )
    start = datetime(2026, 4, 30, 9, 35, tzinfo=ET)
    bars = [
        _bar(start, 100.00, 100.80, 99.00, 100.40),
        _bar(start + timedelta(minutes=5), 100.40, 102.00, 99.40, 101.00),
        _bar(start + timedelta(minutes=10), 101.00, 101.10, 99.60, 100.90),
        # Bar 4 closes ABOVE the prior 4-bar high (102.00), so the
        # close-break trigger fires only when the lookback covers the
        # full window — exactly what this test guards.
        _bar(start + timedelta(minutes=15), 100.90, 102.40, 100.50, 102.20),
    ]
    debug = detect_macro_trend(bars, cfg=cfg).debug

    assert debug["structure_lookback_bars_5m"] == 4
    assert debug["structure_prior_high_5m"] == 102.00
    assert debug["structure_prior_low_5m"] == 99.00
    assert debug["higher_high_5m"] is True
    assert debug["higher_low_5m"] is True
    assert debug["recent_higher_high_detected_5m"] is True
    assert debug["bullish_close_break_5m"] is True
    assert debug["bullish_structure_5m"] is True
    assert debug["structure_mode_5m"] == "breakout"


def test_module2_structure_uses_full_configured_lookback_range() -> None:
    cfg = _cfg(vwap_trend_continuation_structure_lookback_bars=4)
    strat = VwapEmaTrendContinuationStrategy(cfg)
    start = datetime(2026, 4, 30, 10, 0, tzinfo=ET)
    strat._bars.extend([
        _bar(start, 100.00, 100.80, 99.00, 100.40),
        _bar(start + timedelta(minutes=1), 100.40, 102.00, 99.40, 101.00),
        _bar(start + timedelta(minutes=2), 101.00, 101.10, 99.60, 100.90),
        _bar(start + timedelta(minutes=3), 100.90, 101.50, 99.70, 101.20),
    ])
    structure = strat._recent_structure()

    assert structure["structure_lookback_bars"] == 4
    assert structure["structure_prior_high"] == 102.00
    assert structure["structure_prior_low"] == 99.00
    assert structure["higher_high"] is False
    assert structure["higher_low"] is True
    assert structure["recent_higher_high_detected"] is True
    assert structure["higher_high_or_low"] is True
    assert structure["structure_mode"] == "breakout"


def test_module2_range_hold_structure_requires_reclaim_context() -> None:
    cfg = _cfg(vwap_trend_continuation_structure_lookback_bars=4)
    strat = VwapEmaTrendContinuationStrategy(cfg)
    start = datetime(2026, 4, 30, 10, 0, tzinfo=ET)
    strat._bars.extend([
        _bar(start, 100.00, 101.00, 99.00, 100.50),
        _bar(start + timedelta(minutes=1), 100.50, 100.90, 99.30, 100.30),
        _bar(start + timedelta(minutes=2), 100.30, 100.80, 99.50, 100.20),
        _bar(start + timedelta(minutes=3), 100.20, 100.70, 99.70, 100.65),
    ])
    strat.fast_ema.value = 100.40
    structure = strat._recent_structure()

    assert structure["higher_high"] is False
    assert structure["held_prior_range_low"] is True
    assert structure["bullish_range_hold"] is True
    assert structure["higher_high_or_low"] is True
    assert structure["structure_mode"] == "range_hold"


def test_trend_start_structure_uses_full_configured_lookback_range() -> None:
    cfg = _start_cfg(vwap_trend_start_structure_lookback_bars=4)
    strat = VwapEmaTrendStartStrategy(cfg)
    start = datetime(2026, 4, 30, 10, 0, tzinfo=ET)
    strat._bars.extend([
        _bar(start, 100.00, 100.80, 99.00, 100.40),
        _bar(start + timedelta(minutes=1), 100.40, 102.00, 99.40, 101.00),
        _bar(start + timedelta(minutes=2), 101.00, 101.10, 99.60, 100.90),
        _bar(start + timedelta(minutes=3), 100.90, 101.50, 99.70, 101.20),
    ])
    structure = strat._recent_structure()

    assert structure["structure_lookback_bars"] == 4
    assert structure["structure_prior_high"] == 102.00
    assert structure["structure_prior_low"] == 99.00
    assert structure["higher_high"] is False
    assert structure["higher_low"] is True
    assert structure["recent_higher_high_detected"] is True
    assert structure["higher_high_or_low"] is True
    assert structure["structure_mode"] == "breakout"


def test_strategy_1_and_strategy_2_conflict_is_skipped() -> None:
    engine = SignalEngine(_cfg())
    ts = datetime(2026, 4, 30, 10, 0, tzinfo=ET)
    long_sig = FireSignal(
        ts=ts,
        direction=Direction.LONG,
        trigger_price=100.0,
        impulse_low=99.9,
        impulse_high=100.1,
        pullback_extreme=99.9,
        vwap=100.0,
        bias_ema_5m=None,
        reason="strategy 1 long",
        strategy="vwap_band_reversal",
    )
    short_sig = FireSignal(
        ts=ts,
        direction=Direction.SHORT,
        trigger_price=100.0,
        impulse_low=99.9,
        impulse_high=100.1,
        pullback_extreme=100.1,
        vwap=100.0,
        bias_ema_5m=None,
        reason="strategy 2 short",
        strategy="vwap_trend_continuation",
    )
    assert engine._resolve_1m_modules([long_sig], [short_sig]) == []


def test_strategy_1_and_trend_start_conflict_is_skipped() -> None:
    engine = SignalEngine(_cfg())
    ts = datetime(2026, 4, 30, 10, 0, tzinfo=ET)
    long_sig = FireSignal(
        ts=ts,
        direction=Direction.LONG,
        trigger_price=100.0,
        impulse_low=99.9,
        impulse_high=100.1,
        pullback_extreme=99.9,
        vwap=100.0,
        bias_ema_5m=None,
        reason="strategy 1 long",
        strategy="vwap_band_reversal",
    )
    short_sig = FireSignal(
        ts=ts,
        direction=Direction.SHORT,
        trigger_price=100.0,
        impulse_low=99.9,
        impulse_high=100.1,
        pullback_extreme=100.1,
        vwap=100.0,
        bias_ema_5m=None,
        reason="trend start short",
        strategy="vwap_trend_start",
    )
    assert engine._resolve_1m_modules([long_sig], [], [short_sig]) == []
