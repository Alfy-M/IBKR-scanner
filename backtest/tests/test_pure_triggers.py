"""Smoke test for ``backtest.pure_triggers.pure_evaluate``.

Builds a synthetic 25-bar 5m frame where:

* bars 0-19 establish an uptrend context (rising close).
* bar 20 dips to tag a support level.
* bars 21-24 close cleanly back above with bullish colour, rising RSI,
  and a healthy volume spike — exactly the "pullback + reclaim"
  geometry the live engine looks for.

We feed bars one by one and assert the NEW -> ARMED -> TRIGGERED
transition happens on the confirming bar.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtest.clock import FrozenClock  # noqa: E402
from backtest.pure_triggers import (  # noqa: E402
    InMemoryStateStore,
    RecordingAlertSink,
    pure_evaluate,
)
from config import ScannerConfig  # noqa: E402
from triggers import SymbolState  # noqa: E402


def _synthetic_frame() -> pd.DataFrame:
    # Gentle uptrend, then tag-and-reclaim.
    idx = pd.date_range("2026-04-21 13:30", periods=25, freq="5min", tz="UTC")
    closes = [100.0 + i * 0.1 for i in range(20)]
    # Bar 20: tag the support at 99.5 (dip).
    closes += [99.5]
    # Bars 21-24: reclaim and push up.
    closes += [100.4, 100.6, 100.8, 101.0]
    opens = [c - 0.05 for c in closes]
    highs = [c + 0.15 for c in closes]
    lows = [c - 0.15 for c in closes]
    # Bar 20: push the low below the support.
    lows[20] = 99.35
    volumes = [10_000] * 20 + [25_000, 30_000, 30_000, 30_000, 30_000]
    return pd.DataFrame(
        {
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": volumes,
        },
        index=idx,
    )


def main() -> None:
    cfg = ScannerConfig()
    df = _synthetic_frame()

    state = SymbolState(
        symbol="TEST",
        side="call",
        level=99.5,
        kind="pullback",
    )
    sink = RecordingAlertSink()
    store = InMemoryStateStore()
    store.save_full_state(state)

    transitions: list = []
    fired_any = False
    # Walk bar by bar, treating each as "just completed".
    for i in range(5, len(df) + 1):
        sub = df.iloc[:i]
        clock = FrozenClock(sub.index[-1].to_pydatetime().replace(tzinfo=timezone.utc))
        res = pure_evaluate(state, sub, completed_idx=-1, cfg=cfg, clock=clock, alerts=sink)
        transitions.extend(res.transitions)
        if res.fired:
            fired_any = True
            break

    print("transitions:", transitions)
    print("fires:", sink.fires)
    assert fired_any, "expected a trigger fire"
    assert any(t[0] == "ARMED" for t in transitions)
    assert any(t[0] == "TRIGGERED" for t in transitions)
    assert sink.fires[0]["symbol"] == "TEST"
    assert sink.fires[0]["side"] == "call"
    assert sink.fires[0]["kind"] == "support_bounce"
    print("OK: NEW -> ARMED -> TRIGGERED smoke test passed")


if __name__ == "__main__":
    main()
