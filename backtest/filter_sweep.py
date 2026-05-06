"""Entry-filter A/B sweep for backtest run 18.

For each of run 18's 22 trades, recompute the indicator values at the
firing 1m bar (body ratio, close location, prior stretch, VWAP slope,
reward-to-VWAP) and ask: would tightening that filter have removed
losers preferentially over winners?

Output:
  1. Per-trade indicator table (sorted by exit reason).
  2. Per-indicator winner-vs-loser distribution.
  3. Threshold sweep: trade count, win rate, total R for each cutoff.
  4. Multi-filter combos (top suggestions).

Assumptions:
* Trade is a "win" if exit_reason ∈ {target, target2, trail_stop} AND
  pct_return > 0. Losses = anything else negative or break-even fail-fast.
* R-multiple per trade = pct_return × entry_price / R. Sums into total R.
"""
from __future__ import annotations

import json
import re
import sqlite3
import statistics as stats
from collections import defaultdict
from datetime import datetime, timedelta
from typing import List, Optional

DB = "cache.db"
RUN_ID = 18


# --------------------------------------------------------------------------- #
def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


_REASON_RE = re.compile(
    r"after\s+([0-9.]+)\s+stretch.*?VWAP\s+([0-9.]+),\s+slope\s+([\-0-9.]+)%"
)


def parse_signal_reason(reason: str) -> dict:
    """Pull stretch, vwap, slope from the signal_reason string."""
    m = _REASON_RE.search(reason)
    if not m:
        return {"prior_stretch": None, "vwap": None, "slope_pct": None}
    return {
        "prior_stretch": float(m.group(1)),
        "vwap": float(m.group(2)),
        "slope_pct": float(m.group(3)),
    }


def fetch_1m_bar(c: sqlite3.Connection, ts: datetime) -> Optional[dict]:
    """Fetch a 1m bar by its START timestamp (IBKR convention)."""
    row = c.execute(
        """SELECT open, high, low, close, volume FROM bars_1m
           WHERE symbol='SPY' AND ts = ?""",
        (ts.isoformat(),),
    ).fetchone()
    if row is None:
        return None
    return dict(zip(("open", "high", "low", "close", "volume"), row))


def fetch_firing_bar(c: sqlite3.Connection, fire_ts: datetime) -> Optional[dict]:
    """``fire_ts`` is the bar CLOSE (end-of-minute mark). The bar is
    stored in ``bars_1m`` keyed by START, so the firing bar is at
    ``ts = fire_ts - 1 minute``."""
    return fetch_1m_bar(c, fire_ts - timedelta(minutes=1))


def is_win(t: dict) -> bool:
    pct = t["pct_return"] or 0
    if pct <= 0:
        return False
    return t["exit_reason"] in ("target", "target2", "trail_stop")


def to_r_mult(t: dict) -> float:
    """pct_return → R-multiple (signed)."""
    R = t["R"]
    if R <= 0:
        return 0.0
    return (t["pct_return"] or 0) * t["entry"] / R


# --------------------------------------------------------------------------- #
def main() -> None:
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    rows = c.execute(
        """SELECT id, side, fire_ts, entry_price, exit_reason, pct_return,
                  meta_json
           FROM backtest_trades
           WHERE run_id = ?
           ORDER BY id ASC""",
        (RUN_ID,),
    ).fetchall()

    trades: List[dict] = []
    for r in rows:
        meta = json.loads(r["meta_json"])
        fire_ts = parse_ts(r["fire_ts"])
        bar = fetch_firing_bar(c, fire_ts)        # the bar that closed → signal
        if not bar:
            continue
        prior_bar = fetch_1m_bar(c, fire_ts - timedelta(minutes=2))  # bar before that
        d = +1 if r["side"] == "call" else -1
        # Indicators on the firing bar
        candle_range = bar["high"] - bar["low"]
        body_ratio = (
            abs(bar["close"] - bar["open"]) / candle_range
            if candle_range > 0 else 0.0
        )
        close_location = (
            (bar["close"] - bar["low"]) / candle_range if d > 0
            else (bar["high"] - bar["close"]) / candle_range
        ) if candle_range > 0 else 0.0
        sig_meta = parse_signal_reason(meta.get("signal_reason", ""))
        R = float(meta.get("initial_r") or 0)
        entry = float(r["entry_price"])
        vwap = sig_meta.get("vwap")
        # Reward-to-VWAP: how much room from entry to VWAP (in R units).
        reward_to_vwap_r = (
            abs(vwap - entry) / R if (vwap is not None and R > 0) else None
        )
        slope_abs = (
            abs(sig_meta.get("slope_pct") or 0)
        )
        trades.append({
            "id": r["id"],
            "side": r["side"],
            "exit_reason": r["exit_reason"],
            "pct_return": float(r["pct_return"] or 0),
            "entry": entry,
            "R": R,
            "body_ratio": body_ratio,
            "close_location": close_location,
            "candle_range_points": candle_range,
            "candle_range_atr_ratio": (
                candle_range / R if R > 0 else 0
            ),
            "prior_stretch": sig_meta.get("prior_stretch") or 0,
            "vwap_slope_abs_pct": slope_abs,
            "reward_to_vwap_r": reward_to_vwap_r,
            "volume": bar["volume"] or 0,
            "prev_volume": prior_bar.get("volume") if prior_bar else 0,
            "rel_volume": (
                (bar["volume"] or 0) / max(prior_bar["volume"] or 1, 1)
                if prior_bar else 1.0
            ),
            "is_win": False,  # filled below
            "r_mult": 0.0,
        })
    c.close()

    for t in trades:
        t["is_win"] = is_win(t)
        t["r_mult"] = to_r_mult(t)

    n = len(trades)
    wins = [t for t in trades if t["is_win"]]
    losses = [t for t in trades if not t["is_win"]]
    print(f"Run {RUN_ID}: {n} trades, {len(wins)} wins ({100*len(wins)/n:.1f}%), "
          f"{len(losses)} losses, total R={sum(t['r_mult'] for t in trades):+.2f}")
    print()

    # ------- 1. Per-trade indicator table -----------------------------
    print("Per-trade indicators (sorted by R-multiple):")
    print(f"{'id':>4} {'side':5} {'reason':12} {'R':>5} {'r_mult':>7} "
          f"{'body':>5} {'closLo':>6} {'stretch':>7} {'slope':>6} "
          f"{'r2vwap':>7} {'relVol':>6}")
    for t in sorted(trades, key=lambda x: -x["r_mult"]):
        print(
            f"{t['id']:>4} {t['side']:5} {t['exit_reason']:12} "
            f"{t['R']:>5.3f} {t['r_mult']:>+7.2f} "
            f"{t['body_ratio']:>5.2f} {t['close_location']:>6.2f} "
            f"{t['prior_stretch']:>7.2f} {t['vwap_slope_abs_pct']:>6.3f} "
            f"{t['reward_to_vwap_r'] or 0:>7.2f} {t['rel_volume']:>6.2f}"
        )

    # ------- 2. Per-indicator winner-vs-loser distribution ------------
    print("\nWinner vs loser distribution per indicator:")
    print(f"{'indicator':25} {'wins_med':>10} {'wins_p25':>10} "
          f"{'lose_med':>10} {'lose_p25':>10} {'spread_W-L':>10}")
    indicators = [
        ("body_ratio", "high"),
        ("close_location", "high"),
        ("prior_stretch", "high"),
        ("vwap_slope_abs_pct", "low"),
        ("reward_to_vwap_r", "high"),
        ("candle_range_points", "high"),
        ("candle_range_atr_ratio", "any"),
        ("rel_volume", "high"),
    ]
    for name, _ in indicators:
        w_vals = [t[name] or 0 for t in wins]
        l_vals = [t[name] or 0 for t in losses]
        if not w_vals or not l_vals:
            continue
        wm, wp25 = stats.median(w_vals), stats.quantiles(
            w_vals, n=4)[0] if len(w_vals) > 1 else w_vals[0]
        lm, lp25 = stats.median(l_vals), stats.quantiles(
            l_vals, n=4)[0] if len(l_vals) > 1 else l_vals[0]
        print(f"{name:25} {wm:>10.3f} {wp25:>10.3f} {lm:>10.3f} "
              f"{lp25:>10.3f} {(wm - lm):>+10.3f}")

    # ------- 3. Threshold sweep ---------------------------------------
    print("\nThreshold sweep — single-filter (>= for 'high', <= for 'low'):")
    print(f"{'filter':35} {'cutoff':>8} {'trades':>7} {'wins':>5} "
          f"{'win%':>6} {'totalR':>7} {'avgR':>7}")
    sweeps = [
        ("body_ratio >= X", "body_ratio", "high",
         [0.35, 0.40, 0.45, 0.50, 0.55, 0.60, 0.65]),
        ("close_location >= X", "close_location", "high",
         [0.60, 0.65, 0.70, 0.75, 0.80, 0.85, 0.90]),
        ("prior_stretch >= X (points)", "prior_stretch", "high",
         [0.05, 0.07, 0.10, 0.12, 0.15, 0.20]),
        ("|vwap_slope_pct| <= X", "vwap_slope_abs_pct", "low",
         [0.005, 0.008, 0.010, 0.012, 0.015, 0.020, 0.025, 0.030]),
        ("reward_to_vwap_r >= X", "reward_to_vwap_r", "high",
         [0.80, 1.00, 1.25, 1.50, 1.75, 2.00, 2.50]),
        ("rel_volume >= X", "rel_volume", "high",
         [1.00, 1.25, 1.50, 2.00, 2.50, 3.00]),
    ]
    for label, key, direction, cutoffs in sweeps:
        for cut in cutoffs:
            if direction == "high":
                kept = [t for t in trades if (t[key] or 0) >= cut]
            else:
                kept = [t for t in trades if (t[key] or 0) <= cut]
            if not kept:
                continue
            kw = sum(1 for t in kept if t["is_win"])
            tot_r = sum(t["r_mult"] for t in kept)
            print(
                f"{label:35} {cut:>8.3f} {len(kept):>7} {kw:>5} "
                f"{100 * kw / len(kept):>5.1f}% {tot_r:>+7.2f} "
                f"{tot_r / len(kept):>+7.3f}"
            )
        print()

    # ------- 4. Multi-filter combos (greedy) --------------------------
    print("Multi-filter combos (sorted by total R among kept trades, "
          "min 8 trades to qualify):")
    combos = []
    body_cuts = [0.35, 0.45, 0.55]
    closeloc_cuts = [0.60, 0.70, 0.80]
    stretch_cuts = [0.05, 0.10, 0.15]
    slope_cuts = [0.030, 0.020, 0.015]
    r2v_cuts = [0.80, 1.25, 1.75]
    for b in body_cuts:
        for cl in closeloc_cuts:
            for st in stretch_cuts:
                for sl in slope_cuts:
                    for r2 in r2v_cuts:
                        kept = [
                            t for t in trades
                            if t["body_ratio"] >= b
                            and t["close_location"] >= cl
                            and t["prior_stretch"] >= st
                            and t["vwap_slope_abs_pct"] <= sl
                            and (t["reward_to_vwap_r"] or 0) >= r2
                        ]
                        if len(kept) < 8:
                            continue
                        kw = sum(1 for t in kept if t["is_win"])
                        tot_r = sum(t["r_mult"] for t in kept)
                        combos.append({
                            "n": len(kept),
                            "wins": kw,
                            "win_pct": 100 * kw / len(kept),
                            "total_r": tot_r,
                            "avg_r": tot_r / len(kept),
                            "body": b, "closeLoc": cl, "stretch": st,
                            "slope": sl, "r2v": r2,
                        })
    combos.sort(key=lambda x: -x["total_r"])
    print(f"{'body>=':>7} {'cLoc>=':>7} {'str>=':>6} {'|sl|<=':>7} "
          f"{'r2v>=':>6} {'n':>3} {'win%':>5} {'totR':>6} {'avgR':>6}")
    for c in combos[:15]:
        print(
            f"{c['body']:>6.2f} {c['closeLoc']:>7.2f} "
            f"{c['stretch']:>6.2f} {c['slope']:>7.3f} "
            f"{c['r2v']:>6.2f} {c['n']:>3} "
            f"{c['win_pct']:>4.1f}% {c['total_r']:>+6.2f} {c['avg_r']:>+6.3f}"
        )


if __name__ == "__main__":
    main()
