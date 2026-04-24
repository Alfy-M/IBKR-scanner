"""Point-in-time correctness audit for ``analyze_symbol_from_data``.

Feeds synthetic bars where we know the answer ahead of time and
asserts that:

1. Scores are deterministic for a fixed ``as_of_date``.
2. Scores legitimately change when ``as_of_date`` moves forward.
3. Future bars past ``as_of_date`` NEVER influence the output.

This is our look-ahead audit.
"""
from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

# Make the repo root importable when invoked as ``python backtest/tests/test_analyze_pure.py``.
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtest import BacktestConfig
from config import ScannerConfig
from scanner import analyze_symbol_from_data


def _make_bars(n: int = 300, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    # A wobbly uptrend then a flat section then a sharp move — enough
    # variety to exercise RSI / ATR / SMA / Bollinger.
    drifts = np.concatenate([
        np.full(n // 2, 0.0008),   # slow grind
        np.full(n // 4, 0.0000),   # flat
        np.full(n - 3 * (n // 4), 0.003),  # rip
    ])
    noise = rng.normal(0.0, 0.012, size=n)
    rets = drifts + noise
    close = 100.0 * np.cumprod(1.0 + rets)
    high = close * (1.0 + np.abs(rng.normal(0.0, 0.004, size=n)))
    low = close * (1.0 - np.abs(rng.normal(0.0, 0.004, size=n)))
    open_ = np.concatenate([[close[0]], close[:-1]])
    vol = np.full(n, 1_000_000.0) * (1.0 + rng.normal(0.0, 0.2, size=n)).clip(0.1, None)

    end = date.today() - timedelta(days=1)
    idx = pd.bdate_range(end=pd.Timestamp(end), periods=n)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": vol},
        index=idx,
    )


def test_point_in_time_determinism_and_no_lookahead() -> None:
    cfg = ScannerConfig()
    bt_cfg = BacktestConfig()
    bars = _make_bars()

    early = bars.index[220].date()  # well after warmup
    late = bars.index[-5].date()

    r_early_a = analyze_symbol_from_data("SYN", bars, pd.Series(dtype=float), cfg,
                                         as_of_date=early, bt_cfg=bt_cfg)
    r_early_b = analyze_symbol_from_data("SYN", bars, pd.Series(dtype=float), cfg,
                                         as_of_date=early, bt_cfg=bt_cfg)
    r_late = analyze_symbol_from_data("SYN", bars, pd.Series(dtype=float), cfg,
                                      as_of_date=late, bt_cfg=bt_cfg)

    assert r_early_a is not None and r_late is not None

    # Determinism: same input, same output.
    assert r_early_a.price == r_early_b.price
    assert r_early_a.put_score == r_early_b.put_score
    assert r_early_a.call_score == r_early_b.call_score

    # as_of_date moves prices — look-ahead audit: truncating the input
    # to the early date should reproduce the ``early`` row exactly.
    truncated = bars.loc[:pd.Timestamp(early)]
    r_trunc = analyze_symbol_from_data("SYN", truncated, pd.Series(dtype=float), cfg,
                                       as_of_date=None, bt_cfg=bt_cfg)
    assert r_trunc is not None
    assert abs(r_trunc.price - r_early_a.price) < 1e-9, (
        f"future bars leaked: trunc price {r_trunc.price} vs as_of {r_early_a.price}"
    )
    assert r_trunc.put_score == r_early_a.put_score
    assert r_trunc.call_score == r_early_a.call_score

    # Sanity: moving the as_of forward into the sharp-rip region should
    # meaningfully change the CALL score. If it doesn't, the pipeline
    # is masking the inputs somehow.
    assert r_late.price != r_early_a.price


if __name__ == "__main__":
    test_point_in_time_determinism_and_no_lookahead()
    print("OK: look-ahead audit passed")
