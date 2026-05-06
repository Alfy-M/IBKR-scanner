"""End-to-end smoke test for ``bt_scalper_replay.run_scalper_replay``."""
from __future__ import annotations

import os
import sys
import types
import zoneinfo
from datetime import date, timezone
from pathlib import Path

import pandas as pd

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

if "dotenv" not in sys.modules:
    dotenv_stub = types.ModuleType("dotenv")
    dotenv_stub.load_dotenv = lambda *args, **kwargs: None
    sys.modules["dotenv"] = dotenv_stub

try:
    zoneinfo.ZoneInfo("America/New_York")
except Exception:  # noqa: BLE001
    zoneinfo.ZoneInfo = lambda _key: timezone.utc  # type: ignore[assignment]


def _scalper_5m_frame() -> pd.DataFrame:
    idx = pd.date_range("2026-04-21 13:30", periods=8, freq="5min", tz="UTC")
    rows = [
        (100.00, 100.20, 99.80, 100.00),
        (100.00, 100.15, 99.85, 100.05),
        (100.05, 100.20, 99.90, 100.10),
        (100.10, 100.40, 100.00, 100.35),  # closed 5m break above 100.20
        (100.35, 100.36, 100.18, 100.34),  # retest broken high, reclaim
        (100.34, 100.80, 100.30, 100.75),  # enough follow-through for target
        (100.75, 100.90, 100.60, 100.80),
        (100.80, 100.85, 100.70, 100.78),
    ]
    return pd.DataFrame(
        {
            "open": [r[0] for r in rows],
            "high": [r[1] for r in rows],
            "low": [r[2] for r in rows],
            "close": [r[3] for r in rows],
            "volume": [10_000] * len(rows),
        },
        index=idx,
    )


def _scalper_5s_frame(frame_5m: pd.DataFrame, expand_fn) -> pd.DataFrame:
    rows = []
    for ts, row in frame_5m.iterrows():
        for bar in expand_fn(pd.Timestamp(ts), row):
            rows.append({
                "ts": pd.Timestamp(bar.ts) - pd.Timedelta(seconds=5),
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
            })
    return pd.DataFrame(rows).set_index("ts").sort_index()


def _cfg() -> "ScannerConfig":
    from config import ScannerConfig  # noqa: E402

    cfg = ScannerConfig()
    cfg.scalper_symbol = "SPY"
    cfg.scalper_impulse_pullback_enabled = False
    cfg.scalper_big_candle_enabled = False
    cfg.scalper_breakout_retest_enabled = True
    cfg.scalper_vwap_reclaim_enabled = False
    cfg.scalper_vwap_gain_enabled = False
    cfg.scalper_vwap_loss_enabled = False
    cfg.scalper_bias_ema_period = 0
    cfg.scalper_structure_filter_enabled = True
    cfg.scalper_structure_lookback_bars = 3
    cfg.scalper_structure_break_buffer_pct = 0.0
    cfg.scalper_structure_valid_bars = 6
    cfg.scalper_breakout_retest_tolerance_pct = 0.0010
    cfg.scalper_breakout_retest_fail_pct = 0.0020
    cfg.scalper_trade_qty = 1
    cfg.scalper_max_risk_per_trade_usd = 1_000.0
    cfg.scalper_max_stop_distance_points = 10.0
    cfg.scalper_stop_buffer_cents = 0.05
    return cfg


def main() -> None:
    tmp = ROOT / ".tmp_tests" / f"bt_scalper_replay_test_{os.getpid()}"
    tmp.mkdir(parents=True, exist_ok=True)
    db_path = str(tmp / "test.db")
    os.environ["CACHE_DB_PATH"] = db_path

    from cache import ScannerCache  # noqa: E402
    from backtest.bt_scalper_replay import (  # noqa: E402
        _synthetic_5s_bars,
        run_scalper_replay,
    )

    cache = ScannerCache(db_path)
    cfg = _cfg()

    cache.bars_5m_upsert("SPY", _scalper_5m_frame())

    summary = run_scalper_replay(
        symbol="SPY",
        start_date=date(2026, 4, 21),
        end_date=date(2026, 4, 21),
        cache=cache,
        cfg=cfg,
    )
    print("summary:", summary)

    trades = cache.bt_trades_list(summary["run_id"])
    print("trades:", trades)
    assert summary["data_source"] == "bars_5m", summary
    assert summary["synthetic_5s"] is True, summary
    assert summary["trades"] >= 1, summary
    assert trades[0]["kind"] == "scalper"
    assert trades[0]["profile"] == "breakout_retest"
    assert trades[0]["side"] == "call"
    assert trades[0]["entry_price"] is not None

    db_path_5s = str(tmp / "test_5s.db")
    cache_5s = ScannerCache(db_path_5s)
    cache_5s.bars_5s_upsert(
        "SPY",
        _scalper_5s_frame(_scalper_5m_frame(), _synthetic_5s_bars),
    )
    summary_5s = run_scalper_replay(
        symbol="SPY",
        start_date=date(2026, 4, 21),
        end_date=date(2026, 4, 21),
        cache=cache_5s,
        cfg=_cfg(),
    )
    print("summary_5s:", summary_5s)

    trades_5s = cache_5s.bt_trades_list(summary_5s["run_id"])
    print("trades_5s:", trades_5s)
    assert summary_5s["data_source"] == "bars_5s", summary_5s
    assert summary_5s["synthetic_5s"] is False, summary_5s
    assert summary_5s["bars_5s"] > 0, summary_5s
    assert summary_5s["trades"] >= 1, summary_5s
    assert trades_5s[0]["kind"] == "scalper"
    assert trades_5s[0]["profile"] == "breakout_retest"

    db_path_native = str(tmp / "test_native.db")
    cache_native = ScannerCache(db_path_native)
    frame_5m = _scalper_5m_frame()
    frame_5s = _scalper_5s_frame(frame_5m, _synthetic_5s_bars)
    frame_1m = frame_5s.resample("1min", label="left", closed="left").agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
    }).dropna(subset=["open", "high", "low", "close"])
    frame_15m = frame_5m.resample("15min", label="left", closed="left").agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
    }).dropna(subset=["open", "high", "low", "close"])
    cache_native.bars_1m_upsert("SPY", frame_1m)
    cache_native.bars_5m_upsert("SPY", frame_5m)
    cache_native.bars_15m_upsert("SPY", frame_15m)
    cache_native.bars_5s_upsert("SPY", frame_5s)
    summary_native = run_scalper_replay(
        symbol="SPY",
        start_date=date(2026, 4, 21),
        end_date=date(2026, 4, 21),
        cache=cache_native,
        cfg=_cfg(),
    )
    print("summary_native:", summary_native)
    assert summary_native["bars_1m"] > 0, summary_native
    assert summary_native["bars_15m"] > 0, summary_native
    assert summary_native["macro_source"] == "bars_5m", summary_native
    assert summary_native["macro_15m_source"] == "bars_15m", summary_native
    print("OK: scalper replay smoke test passed")


if __name__ == "__main__":
    main()
