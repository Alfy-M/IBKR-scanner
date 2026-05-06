"""What-if exit policy analysis for backtest run 16.

For each of the 23 trades, walk the actual 5s bars forward from entry
and simulate alternative exit policies. Report win rate, expectancy,
total R per policy.

The half-off-at-T1 model: when target1 fires, we trim 50% at T1, move
the runner's stop to entry (breakeven), and let it run to either
target2, the breakeven stop, or the hard time stop / fail-fast.

Net R-multiple per trade =
    0.5 × T1_outcome_R   +   0.5 × runner_outcome_R
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import List, Optional

DB = "cache.db"
RUN_ID = 16
WINDOW_SECONDS = 600  # walk up to 10 min forward — covers all policies tested


@dataclass
class Trade:
    id: int
    side: str       # 'call' / 'put'
    direction: int  # +1 long, -1 short
    fire_ts: datetime
    entry: float
    R: float
    stop: float       # underlying stop level
    target1: float    # underlying T1 level
    target2: float    # underlying T2 level (may be at/above T1 for shorts; we honor it as-is)


@dataclass
class Bar5s:
    ts: datetime
    open: float
    high: float
    low: float
    close: float


@dataclass
class ExitPolicy:
    label: str
    max_hold_s: int
    fail_fast_s: int        # 0 = disabled
    fail_fast_min_r: float
    target1_r_mult: float   # multiplier of R for T1 (overrides DB target1)
    target2_r_mult: Optional[float]  # None = disable T2; trail or timestop instead
    move_stop_to_be_after_t1: bool = True
    use_runner_trail_5s: bool = False  # if True, runner stop trails recent 6×5s extreme


def parse_ts(s: str) -> datetime:
    s = s.replace("Z", "+00:00")
    return datetime.fromisoformat(s)


def load_trades(c: sqlite3.Connection, run_id: int) -> List[Trade]:
    rows = c.execute(
        """
        SELECT id, side, fire_ts, entry_price, target_price, stop_price, meta_json
        FROM backtest_trades WHERE run_id = ?
        ORDER BY id ASC
        """, (run_id,)
    ).fetchall()
    out = []
    for r in rows:
        meta = json.loads(r[6]) if r[6] else {}
        R = float(meta.get("initial_r") or 0.0)
        target2 = float(meta.get("target2") or r[4])
        out.append(Trade(
            id=r[0],
            side=r[1],
            direction=+1 if r[1] == "call" else -1,
            fire_ts=parse_ts(r[2]),
            entry=float(r[3]),
            R=R,
            stop=float(r[5]),
            target1=float(r[4]),
            target2=target2,
        ))
    return out


def load_bars_5s(
    c: sqlite3.Connection,
    symbol: str,
    fire_ts: datetime,
    window_s: int,
) -> List[Bar5s]:
    end_ts = fire_ts + timedelta(seconds=window_s)
    rows = c.execute(
        """
        SELECT ts, open, high, low, close
        FROM bars_5s
        WHERE symbol = ?
          AND ts >= ?
          AND ts <= ?
        ORDER BY ts ASC
        """,
        (symbol.upper(), fire_ts.isoformat(), end_ts.isoformat()),
    ).fetchall()
    return [
        Bar5s(parse_ts(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]))
        for r in rows
    ]


def _favorable_so_far(t: Trade, best_seen: float) -> float:
    """How far the trade has moved in our favor, in R-multiples."""
    if t.R <= 0:
        return 0.0
    excursion = (best_seen - t.entry) * t.direction
    return excursion / t.R


def simulate(t: Trade, bars: List[Bar5s], pol: ExitPolicy) -> dict:
    """Walk 5s bars and return outcome.

    Returns a dict with: net_r, t1_hit, t2_hit, runner_r, exit_reason,
    hold_s, max_favorable_r, max_adverse_r.
    """
    if not bars or t.R <= 0:
        return {
            "net_r": 0.0, "t1_hit": False, "t2_hit": False,
            "runner_r": 0.0, "exit_reason": "no_data",
            "hold_s": 0, "max_favorable_r": 0.0, "max_adverse_r": 0.0,
        }

    d = t.direction
    # Resolved levels for THIS policy (override DB-stored target1).
    target1 = t.entry + d * t.R * pol.target1_r_mult
    target2 = (
        t.entry + d * t.R * pol.target2_r_mult if pol.target2_r_mult else None
    )
    stop = t.stop
    runner_stop = stop
    half_taken = False
    t1_hit = False
    t2_hit = False
    t1_r = 0.0  # R captured on the half-off

    # Trail buffer: list of last N (high, low) for trailing stop on runner.
    trail_buf: List[Bar5s] = []
    TRAIL_N = 6  # 30 seconds of 5s swings, matches trader default

    best_seen = t.entry
    worst_seen = t.entry
    fire_ts = t.fire_ts

    for bar in bars:
        elapsed = (bar.ts - fire_ts).total_seconds()
        if elapsed < 0:
            continue

        # MAE/MFE tracking before checking exits.
        if d > 0:
            best_seen = max(best_seen, bar.high)
            worst_seen = min(worst_seen, bar.low)
        else:
            best_seen = min(best_seen, bar.low)
            worst_seen = max(worst_seen, bar.high)

        # 1) Hard time stop
        if elapsed >= pol.max_hold_s:
            mark = bar.close
            final = (mark - t.entry) * d / t.R
            reason = "timestop_runner" if half_taken else "timestop"
            return _result(final, half_taken, False, final if half_taken else 0.0,
                           reason, int(elapsed), best_seen, worst_seen, t)

        # 2) Stop hit (use bar's adverse extreme).
        adverse = bar.low if d > 0 else bar.high
        if (d > 0 and adverse <= (runner_stop if half_taken else stop)) or \
           (d < 0 and adverse >= (runner_stop if half_taken else stop)):
            stop_used = runner_stop if half_taken else stop
            final = (stop_used - t.entry) * d / t.R
            reason = "stop_runner" if half_taken else "stop"
            return _result(final, half_taken, False, final if half_taken else 0.0,
                           reason, int(elapsed), best_seen, worst_seen, t)

        # 3) Targets — order matters: T2 (better) before T1 within same bar.
        if half_taken and target2 is not None:
            if (d > 0 and bar.high >= target2) or (d < 0 and bar.low <= target2):
                final = (target2 - t.entry) * d / t.R
                return _result(final, True, True, final, "target2",
                               int(elapsed), best_seen, worst_seen, t)

        if not half_taken:
            if (d > 0 and bar.high >= target1) or (d < 0 and bar.low <= target1):
                t1_hit = True
                half_taken = True
                t1_r = (target1 - t.entry) * d / t.R
                # Single-contract ratchet: lock the runner stop AT T1 so
                # the worst-case post-T1 outcome is +T1_R, then trail.
                # This mirrors the live trader / replay fix so the sim
                # matches what actually happens at qty=1.
                runner_stop = target1

        # 4) Fail-fast (only before T1, mirrors trader logic).
        if (
            not half_taken
            and pol.fail_fast_s > 0
            and elapsed >= pol.fail_fast_s
            and _favorable_so_far(t, best_seen) < pol.fail_fast_min_r
        ):
            mark = bar.close
            final = (mark - t.entry) * d / t.R
            return _result(final, False, False, 0.0, "fail_fast",
                           int(elapsed), best_seen, worst_seen, t)

        # 5) Trailing stop on runner (5s swings).
        if half_taken and pol.use_runner_trail_5s:
            trail_buf.append(bar)
            if len(trail_buf) > TRAIL_N:
                trail_buf.pop(0)
            if len(trail_buf) >= 2:
                if d > 0:
                    new_stop = min(b.low for b in trail_buf)
                    runner_stop = max(runner_stop, new_stop)
                else:
                    new_stop = max(b.high for b in trail_buf)
                    runner_stop = min(runner_stop, new_stop)

    # Ran out of bars before any exit: mark to last close.
    last = bars[-1]
    elapsed = (last.ts - fire_ts).total_seconds()
    final = (last.close - t.entry) * d / t.R
    reason = "no_data_end_runner" if half_taken else "no_data_end"
    return _result(final, half_taken, False, final if half_taken else 0.0,
                   reason, int(elapsed), best_seen, worst_seen, t)


def _result(
    net_r, t1_hit, t2_hit, runner_r, exit_reason,
    hold_s, best_seen, worst_seen, t: Trade,
) -> dict:
    if t.R <= 0:
        mfe = mae = 0.0
    else:
        mfe = (best_seen - t.entry) * t.direction / t.R
        mae = (worst_seen - t.entry) * t.direction / t.R
    return {
        "net_r": net_r,
        "t1_hit": t1_hit,
        "t2_hit": t2_hit,
        "runner_r": runner_r,
        "exit_reason": exit_reason,
        "hold_s": hold_s,
        "max_favorable_r": mfe,
        "max_adverse_r": mae,
    }


# --------------------------------------------------------------------------- #
def main() -> None:
    c = sqlite3.connect(DB)
    trades = load_trades(c, RUN_ID)
    print(f"Loaded {len(trades)} trades from run {RUN_ID}")

    # Bar windows fetched once per trade.
    bar_cache = {
        t.id: load_bars_5s(c, "SPY", t.fire_ts, WINDOW_SECONDS)
        for t in trades
    }
    c.close()

    policies = [
        # baseline (run 16's actual config)
        ExitPolicy("baseline (120s, T1=1R, T2=1.5R, no fail-fast)",
                   max_hold_s=120, fail_fast_s=0, fail_fast_min_r=0.0,
                   target1_r_mult=1.0, target2_r_mult=1.5),
        # longer hold only
        ExitPolicy("longer_hold (300s, no fail-fast)",
                   max_hold_s=300, fail_fast_s=0, fail_fast_min_r=0.0,
                   target1_r_mult=1.0, target2_r_mult=1.5),
        # longer + fail-fast (recommended)
        ExitPolicy("longer + fail_fast (300s, ff=120s/0.25R)",
                   max_hold_s=300, fail_fast_s=120, fail_fast_min_r=0.25,
                   target1_r_mult=1.0, target2_r_mult=1.5),
        # tighter T1
        ExitPolicy("tight T1 (300s, T1=0.75R, T2=1.5R, ff=120s/0.25R)",
                   max_hold_s=300, fail_fast_s=120, fail_fast_min_r=0.25,
                   target1_r_mult=0.75, target2_r_mult=1.5),
        ExitPolicy("very_tight T1 (300s, T1=0.5R, T2=1.5R, ff=120s/0.25R)",
                   max_hold_s=300, fail_fast_s=120, fail_fast_min_r=0.25,
                   target1_r_mult=0.5, target2_r_mult=1.5),
        # disable T2, just T1 + trail
        ExitPolicy("trail_runner (300s, T1=1R, runner trails 30s low/high)",
                   max_hold_s=300, fail_fast_s=120, fail_fast_min_r=0.25,
                   target1_r_mult=1.0, target2_r_mult=None,
                   use_runner_trail_5s=True),
        # disable T2, longer
        ExitPolicy("trail_runner_long (600s, T1=0.75R, trail)",
                   max_hold_s=600, fail_fast_s=180, fail_fast_min_r=0.25,
                   target1_r_mult=0.75, target2_r_mult=None,
                   use_runner_trail_5s=True),
        # very long hold no fail-fast
        ExitPolicy("very_long_hold (600s, T1=1R, T2=1.5R, no ff)",
                   max_hold_s=600, fail_fast_s=0, fail_fast_min_r=0.0,
                   target1_r_mult=1.0, target2_r_mult=1.5),
        # tighter T1, longer hold, no T2 (just trim and trail)
        ExitPolicy("aggressive_t1 (450s, T1=0.5R, trail, ff=120s/0.20R)",
                   max_hold_s=450, fail_fast_s=120, fail_fast_min_r=0.20,
                   target1_r_mult=0.5, target2_r_mult=None,
                   use_runner_trail_5s=True),
    ]

    print(f"\nSimulating {len(policies)} policies × {len(trades)} trades:\n")
    print(f"{'policy':<58} {'win%':>6} {'T1%':>5} {'avgR':>6} "
          f"{'sumR':>6} {'avgHld':>7} {'tStop':>6}")
    print("-" * 100)

    for pol in policies:
        results = []
        for t in trades:
            r = simulate(t, bar_cache[t.id], pol)
            results.append(r)
        n = len(results)
        wins = sum(1 for r in results if r["net_r"] > 0)
        t1 = sum(1 for r in results if r["t1_hit"])
        avg_r = sum(r["net_r"] for r in results) / n if n else 0
        sum_r = sum(r["net_r"] for r in results)
        avg_hold = sum(r["hold_s"] for r in results) / n if n else 0
        timestops = sum(
            1 for r in results
            if r["exit_reason"] in ("timestop", "timestop_runner")
        )
        print(
            f"{pol.label:<58} {100*wins/n:>5.1f}% {100*t1/n:>4.0f}% "
            f"{avg_r:>6.3f} {sum_r:>+6.2f} {avg_hold:>6.0f}s {timestops:>5}"
        )

    # Detailed best policy breakdown
    print("\n=== detail for best-by-sumR policy ===")
    best = max(policies, key=lambda p: sum(
        simulate(t, bar_cache[t.id], p)["net_r"] for t in trades
    ))
    print(f"policy: {best.label}\n")
    print(f"{'tid':>4} {'side':5} {'R':>5} {'reason':22} {'net_r':>6} "
          f"{'t1':>3} {'mfe':>5} {'mae':>5} {'hold':>5}")
    for t in trades:
        r = simulate(t, bar_cache[t.id], best)
        print(f"{t.id:>4} {t.side:5} {t.R:>5.3f} {r['exit_reason']:22} "
              f"{r['net_r']:>+6.2f} {'Y' if r['t1_hit'] else '-':>3} "
              f"{r['max_favorable_r']:>+5.2f} {r['max_adverse_r']:>+5.2f} "
              f"{r['hold_s']:>4}s")


if __name__ == "__main__":
    main()
