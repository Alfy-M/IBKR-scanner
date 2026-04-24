"""End-to-end smoke test for ``backtest.bt_replay.run_replay``.

Builds a tiny in-memory cache:

* one ``backtest_runs`` row,
* one ``backtest_candidates`` row (CALL pullback at level 99.5),
* a synthetic 5m frame in ``bars_5m`` that pulls back to the level on
  bar 20 then reclaims on bar 21+ — same geometry as the
  ``test_pure_triggers`` smoke test.

We then call ``run_replay`` and assert exactly one trade was inserted
with ``exit_reason in {target, stop, timestop}``.
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import date
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _synthetic_5m() -> pd.DataFrame:
    # 80 bars: gentle uptrend, dip + reclaim, then a clean run-up that
    # eventually clears a target ~1 ATR above entry.
    idx = pd.date_range("2026-04-21 13:30", periods=80, freq="5min", tz="UTC")
    closes = [100.0 + i * 0.05 for i in range(20)]
    closes += [99.5]                         # bar 20: tag
    closes += [100.4, 100.6, 100.8, 101.0]   # bars 21-24: reclaim
    # Drift up over remaining bars to clear a target around 102.
    last = closes[-1]
    for i in range(80 - len(closes)):
        last += 0.04
        closes.append(last)
    opens = [c - 0.05 for c in closes]
    highs = [c + 0.20 for c in closes]
    lows = [c - 0.20 for c in closes]
    lows[20] = 99.30
    volumes = [10_000] * 20 + [25_000, 30_000, 30_000, 30_000, 30_000] + [12_000] * (80 - 25)
    return pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes},
        index=idx,
    )


def main() -> None:
    tmp = tempfile.mkdtemp(prefix="bt_replay_test_")
    db_path = os.path.join(tmp, "test.db")
    os.environ["CACHE_DB_PATH"] = db_path

    from cache import ScannerCache  # noqa: E402
    from config import ScannerConfig  # noqa: E402
    from backtest.bt_replay import run_replay  # noqa: E402

    cache = ScannerCache(db_path)
    cfg = ScannerConfig()

    run_id = cache.bt_run_create(
        label="smoke",
        start_date=date(2026, 4, 21),
        end_date=date(2026, 4, 21),
        universe=["TEST"],
        cfg_summary={"top_n": 5},
    )
    df = _synthetic_5m()
    cache.bars_5m_upsert("TEST", df)

    cache.bt_candidates_upsert(run_id, [{
        "as_of_date": "2026-04-21",
        "symbol": "TEST",
        "side": "call",
        "kind": "pullback",
        "profile": "pullback",
        "score": 80.0,
        "level": 99.5,
        "level_alt": None,
        "invalidation_level": 99.0,
        "atr": 0.5,
        "meta": {
            "kind": "pullback",
            "level": 99.5,
            "atr_abs_daily": 0.5,
            "atr_pct": 0.005,
            "supports": [99.5, 95.0],
            "resistances": [102.0, 105.0],
            "nearest_support": 99.5,
            "nearest_resistance": 102.0,
            "trend_label": "up",
            "rsi": 45.0,
            "price": 101.0,
        },
    }])

    summary = run_replay(run_id, cache=cache, cfg=cfg, forward_days=5)
    print("summary:", summary)

    trades = cache.bt_trades_list(run_id)
    print("trades:", trades)
    assert summary["trades"] == 1, summary
    assert trades[0]["exit_reason"] in ("target", "stop", "timestop")
    assert trades[0]["entry_price"] is not None
    print("OK: end-to-end replay smoke test passed")


if __name__ == "__main__":
    main()
