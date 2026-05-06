from __future__ import annotations

import tempfile
from datetime import date
from pathlib import Path
import sys

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cache import ScannerCache
from backtest.bt_tick_ml import TickMLParams, build_tick_ml_dataset


def test_tick_ml_dataset_labels_long_win() -> None:
    db_path = Path(tempfile.gettempdir()) / "tick_ml_test.db"
    try:
        db_path.unlink()
    except FileNotFoundError:
        pass
    cache = ScannerCache(str(db_path))
    idx = pd.date_range("2026-04-21T13:35:00Z", periods=180, freq="1s")
    mid = pd.Series(100.0, index=idx)
    mid.iloc[30:60] = [100.0 + i * 0.01 for i in range(30)]
    mid.iloc[60:] = 100.30
    bidask = pd.DataFrame({
        "bid": mid - 0.01,
        "ask": mid + 0.01,
        "price": mid,
        "bid_size": 100,
        "ask_size": 100,
    }, index=idx)
    trades = pd.DataFrame({"price": mid, "size": 100}, index=idx)
    cache.ticks_upsert("SPY", "bidask", bidask)
    cache.ticks_upsert("SPY", "last", trades)

    bars_5s = trades["price"].resample("5s").ohlc()
    bars_5s["volume"] = trades["size"].resample("5s").sum()
    cache.bars_5s_upsert("SPY", bars_5s)
    bars_5m = trades["price"].resample("5min").ohlc()
    bars_5m["volume"] = trades["size"].resample("5min").sum()
    cache.bars_5m_upsert("SPY", bars_5m)

    params = TickMLParams(
        target_cents=0.20,
        stop_cents=0.10,
        max_hold_seconds=60,
        decision_interval_seconds=5,
        skip_first_n_minutes=0,
        skip_last_n_minutes=0,
    )
    data = build_tick_ml_dataset(
        cache=cache,
        symbol="SPY",
        start=date(2026, 4, 21),
        end=date(2026, 4, 21),
        params=params,
    )
    assert len(data.rows) > 0
    assert "LONG_WIN" in set(data.rows["label"])


def main() -> None:
    test_tick_ml_dataset_labels_long_win()
    print("OK: tick ML dataset smoke test passed")


if __name__ == "__main__":
    main()
