"""Intraday trigger replay + underlying exit simulation.

For every ``backtest_candidates`` row produced by
:mod:`backtest.bt_signal_walk`, this module:

1. Hydrates a :class:`triggers.SymbolState` from the stored candidate
   metadata.
2. Loads cached 5m bars for ``[as_of_date, as_of_date + forward_days]``.
3. Walks bars one by one through
   :func:`backtest.pure_triggers.pure_evaluate` with a
   :class:`~backtest.clock.FrozenClock` pinned to each bar timestamp,
   reproducing the live NEW -> ARMED -> TRIGGERED state machine.
4. On the first fire, captures ``fire_ts`` + ``entry_price`` (close of
   the confirming bar).
5. Walks subsequent 5m bars to simulate exit. For a CALL we exit at
   ``target`` if ``bar.high >= target`` and at ``stop`` if
   ``bar.low <= stop`` (mirrored for a PUT). When both trigger in the
   same bar we pessimistically take the stop — reality depends on tick
   sequence, and a conservative assumption avoids inflating win-rate.
   Optional ``take_profit_only`` mode skips stop exits (target /
   timestop / end-of-data only); see :func:`run_replay`.
6. 30-calendar-day time-stop: if neither side hits, exit at the last
   bar's close.
7. Persists a row in ``backtest_trades`` with ``pct_return`` on the
   underlying (no options pricing in this tier — see plan).

Target selection reuses :func:`scanner._pick_swing_target` with the
``supports`` / ``resistances`` snapshot the signal walk preserved, so
the exit geometry lines up with what the scanner surfaced.

CLI
---
.. code-block:: shell

    python -m backtest.bt_replay --run-id 1
    python -m backtest.bt_replay --run-id 1 --forward-days 30
    python -m backtest.bt_replay --run-id 1 --take-profit-only

Usable programmatically via :func:`run_replay`.
"""
from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtest.clock import FrozenClock  # noqa: E402
from backtest.pure_triggers import (  # noqa: E402
    InMemoryStateStore,
    RecordingAlertSink,
    pure_evaluate,
)
from cache import ScannerCache  # noqa: E402
from config import ScannerConfig  # noqa: E402
from scanner import _pick_swing_target  # noqa: E402
from triggers import SymbolState  # noqa: E402

log = logging.getLogger("bt_replay")


# --------------------------------------------------------------------- #
# Target / stop derivation
# --------------------------------------------------------------------- #
def _derive_target_stop(
    cand: Dict[str, Any],
    cfg: ScannerConfig,
    *,
    entry_override: Optional[float] = None,
) -> Optional[Tuple[float, float]]:
    """Return ``(target, stop)`` on the underlying for a candidate.

    Mirrors :func:`scanner._compute_option_rr` for the entry/target/stop
    geometry, but we only care about underlying price levels here (no
    option delta projection).

    Parameters
    ----------
    entry_override
        When provided, use this price as the trade's entry instead of
        the candidate's planned ``level``. Used at fire-time in the
        replay so that target/stop are re-anchored to the ACTUAL
        entry (``fire_close``). This fixes a class of bugs where a
        squeeze/breakout trade fires well past its planned level:
        target derived around the planned level can end up on the
        wrong side of the actual entry, producing phantom "target
        hit" exits with negative P&L.
    """
    meta = cand.get("meta") or {}
    side = (cand.get("side") or "").lower()
    level = _maybe_float(cand.get("level"))
    atr_abs = _maybe_float(cand.get("atr")) or _maybe_float(meta.get("atr_abs_daily"))
    if (entry_override is None and level is None) or not atr_abs or atr_abs <= 0:
        return None

    entry_level = float(entry_override) if entry_override is not None else float(level)
    stop_buffer = cfg.rr_stop_buffer_atr * atr_abs
    fallback = cfg.rr_target_fallback_atr * atr_abs
    max_reach = cfg.rr_target_max_atr * atr_abs

    if side == "call":
        resistances = list(meta.get("resistances") or [])
        if not resistances and meta.get("nearest_resistance"):
            resistances = [meta["nearest_resistance"]]
        picked = _pick_swing_target(
            resistances,
            entry_level,
            atr_abs,
            direction="up",
            min_atr=cfg.rr_target_min_atr,
            max_atr=cfg.rr_target_max_atr,
        )
        target = picked if picked is not None else (entry_level + fallback)
        target = min(target, entry_level + max_reach)
        stop = max(0.01, entry_level - stop_buffer)
        if not (target > entry_level > stop):
            return None
        return (float(target), float(stop))

    # put
    supports = list(meta.get("supports") or [])
    if not supports and meta.get("nearest_support"):
        supports = [meta["nearest_support"]]
    picked = _pick_swing_target(
        supports,
        entry_level,
        atr_abs,
        direction="down",
        min_atr=cfg.rr_target_min_atr,
        max_atr=cfg.rr_target_max_atr,
    )
    target = picked if picked is not None else (entry_level - fallback)
    target = max(target, entry_level - max_reach)
    target = max(0.01, target)
    stop = entry_level + stop_buffer
    if not (stop > entry_level > target):
        return None
    return (float(target), float(stop))


# --------------------------------------------------------------------- #
# Exit simulation
# --------------------------------------------------------------------- #
@dataclass
class ExitOutcome:
    exit_ts: pd.Timestamp
    exit_price: float
    exit_reason: str  # 'target' | 'stop' | 'timestop'
    holding_bars: int
    pct_return: float


def _simulate_exit(
    bars_after: pd.DataFrame,
    side: str,
    entry_price: float,
    target: float,
    stop: float,
    timestop_ts: pd.Timestamp,
    *,
    take_profit_only: bool = False,
) -> Optional[ExitOutcome]:
    """Walk ``bars_after`` forward until target/stop/timestop hit.

    Intrabar convention (pessimistic): when both target and stop touch
    inside the same 5m bar, we take the stop. Reality depends on tick
    sequence; this is the conservative choice and keeps the backtest
    from over-counting wins.

    When ``take_profit_only`` is True, stop touches are ignored for exit
    purposes (only target, calendar timestop, or end-of-data can close).
    ``stop`` is still stored on the trade row for reference. Same-bar
    target+stop becomes a target exit.
    """
    if bars_after.empty:
        return None

    last_within: Optional[pd.Series] = None
    bars_within = 0
    for i, (ts, row) in enumerate(bars_after.iterrows(), start=1):
        if ts > timestop_ts:
            # Take the close of the last bar we observed INSIDE the
            # timestop window. If the first bar is already past it,
            # we degenerate to a zero-bar hold at entry.
            if last_within is None:
                return ExitOutcome(
                    exit_ts=pd.Timestamp(ts),
                    exit_price=entry_price,
                    exit_reason="timestop",
                    holding_bars=0,
                    pct_return=0.0,
                )
            exit_px = float(last_within["close"])
            ret = (exit_px - entry_price) / entry_price
            if side == "put":
                ret = -ret
            return ExitOutcome(
                exit_ts=pd.Timestamp(last_within.name),
                exit_price=exit_px,
                exit_reason="timestop",
                holding_bars=bars_within,
                pct_return=float(ret),
            )
        last_within = row
        bars_within = i

        high = float(row["high"])
        low = float(row["low"])
        hit_target = False
        hit_stop = False
        if side == "call":
            hit_target = high >= target
            hit_stop = low <= stop
        else:  # put — mirrored
            hit_target = low <= target
            hit_stop = high >= stop

        if take_profit_only:
            hit_stop = False

        if hit_target and hit_stop:
            # Pessimistic: stop wins (only when not take_profit_only).
            exit_px = stop
            reason = "stop"
        elif hit_target:
            exit_px = target
            reason = "target"
        elif hit_stop:
            exit_px = stop
            reason = "stop"
        else:
            continue

        ret = (exit_px - entry_price) / entry_price
        if side == "put":
            ret = -ret
        return ExitOutcome(
            exit_ts=pd.Timestamp(ts),
            exit_price=float(exit_px),
            exit_reason=reason,
            holding_bars=i,
            pct_return=float(ret),
        )

    # Ran out of bars before timestop — exit at last bar close.
    last = bars_after.iloc[-1]
    exit_px = float(last["close"])
    ret = (exit_px - entry_price) / entry_price
    if side == "put":
        ret = -ret
    return ExitOutcome(
        exit_ts=pd.Timestamp(last.name),
        exit_price=exit_px,
        exit_reason="timestop",
        holding_bars=len(bars_after),
        pct_return=float(ret),
    )


# --------------------------------------------------------------------- #
# SymbolState hydration
# --------------------------------------------------------------------- #
def _hydrate_state(cand: Dict[str, Any]) -> Optional[SymbolState]:
    meta = cand.get("meta") or {}
    level = _maybe_float(cand.get("level"))
    if level is None:
        return None
    s = SymbolState(
        symbol=str(cand["symbol"]).upper(),
        side=str(cand["side"]).lower(),
        level=float(level),
        kind=(cand.get("kind") or "pullback"),
        level_alt=_maybe_float(cand.get("level_alt")),
        atr_abs_daily=_maybe_float(cand.get("atr")) or _maybe_float(meta.get("atr_abs_daily")),
        invalidation_level=_maybe_float(cand.get("invalidation_level")),
        sector_etf=meta.get("sector_etf"),
        sector_rank=_maybe_int(meta.get("sector_rank")),
        sector_total=_maybe_int(meta.get("sector_total")),
        score=_maybe_float(cand.get("score")),
        trend_label=meta.get("trend_label"),
    )
    return s


# --------------------------------------------------------------------- #
# Main replay driver
# --------------------------------------------------------------------- #
ProgressCb = Optional[Callable[[int, int, str], None]]


def run_replay(
    run_id: int,
    *,
    cache: Optional[ScannerCache] = None,
    cfg: Optional[ScannerConfig] = None,
    forward_days: int = 30,
    take_profit_only: bool = False,
    progress_cb: ProgressCb = None,
) -> Dict[str, Any]:
    """Replay all candidates for ``run_id`` and persist ``backtest_trades``.

    Returns a summary dict with per-profile breakdown suitable for API
    exposure. Updates the ``backtest_runs`` row's ``status`` +
    ``notes`` columns so the UI's Runs list reflects the replay's
    outcome.
    """
    cache = cache or ScannerCache()
    cfg = cfg or ScannerConfig()

    # Mark the run as in-flight for the replay phase so the UI's Runs
    # list reflects the current stage rather than lingering on
    # ``signal_walk_done`` forever.
    try:
        cache.bt_run_update(run_id, status="replay_running", notes="replay in progress")
    except Exception:  # noqa: BLE001
        log.exception("could not set status=replay_running for run %s", run_id)

    # Idempotency: wipe any prior trades for this run so re-running
    # a replay replaces instead of appending (the insert path is pure
    # append; stale rows would otherwise accumulate on each retry and
    # inflate per-profile stats).
    try:
        wiped = cache.bt_trades_clear(run_id)
        if wiped:
            log.info("bt_replay: cleared %d stale trades for run %s", wiped, run_id)
    except Exception:  # noqa: BLE001
        log.exception("could not clear stale trades for run %s", run_id)

    candidates = cache.bt_candidates_for_date(run_id)
    total = len(candidates)
    if total == 0:
        log.warning("run_id=%s has 0 candidates — nothing to replay", run_id)
        try:
            cache.bt_run_update(run_id, status="replay_done",
                                notes="no candidates", finished=True)
        except Exception:  # noqa: BLE001
            pass
        return {"run_id": run_id, "candidates": 0, "trades": 0, "no_5m": 0}

    log.info(
        "bt_replay: run=%s candidates=%d forward_days=%d take_profit_only=%s",
        run_id, total, forward_days, take_profit_only,
    )

    n_fired = 0
    n_target = 0
    n_stop = 0
    n_timestop = 0
    n_no5m = 0
    trades_rows: List[Dict[str, Any]] = []

    try:
        return _replay_loop(
            run_id, cache, cfg, forward_days, take_profit_only,
            candidates, total, trades_rows,
            n_fired, n_target, n_stop, n_timestop, n_no5m,
            progress_cb,
        )
    except Exception as e:  # noqa: BLE001
        log.exception("bt_replay failed for run %s", run_id)
        try:
            cache.bt_run_update(run_id, status="failed",
                                notes=f"replay error: {e}", finished=True)
        except Exception:  # noqa: BLE001
            pass
        raise


def _replay_loop(
    run_id: int,
    cache: ScannerCache,
    cfg: ScannerConfig,
    forward_days: int,
    take_profit_only: bool,
    candidates: List[Dict[str, Any]],
    total: int,
    trades_rows: List[Dict[str, Any]],
    n_fired: int,
    n_target: int,
    n_stop: int,
    n_timestop: int,
    n_no5m: int,
    progress_cb: ProgressCb,
) -> Dict[str, Any]:
    for i, cand in enumerate(candidates, start=1):
        if progress_cb is not None:
            try:
                progress_cb(i, total, f"{cand['symbol']} {cand['as_of_date']}")
            except Exception:  # noqa: BLE001
                pass

        as_of_str = cand["as_of_date"]
        as_of_d = date.fromisoformat(as_of_str)
        sym = str(cand["symbol"]).upper()

        state = _hydrate_state(cand)
        if state is None:
            continue

        ts_target_stop = _derive_target_stop(cand, cfg)
        if ts_target_stop is None:
            continue
        target, stop = ts_target_stop

        start_ts = datetime.combine(as_of_d, datetime.min.time(), tzinfo=timezone.utc)
        # Use calendar-day forward for the 30d timestop; RTH-only bars
        # within the window are what we actually walk.
        end_ts = start_ts + timedelta(days=int(forward_days) + 2)
        df = cache.bars_5m_get(sym, start=start_ts, end=end_ts)
        if df is None or df.empty or len(df) < 5:
            n_no5m += 1
            continue
        df = df.sort_index()

        sink = RecordingAlertSink()
        fired_at: Optional[pd.Timestamp] = None
        fire_close: Optional[float] = None

        # Walk bars one by one; pass each new completed bar (index -1)
        # with a FrozenClock pinned to that bar's end timestamp. We
        # stop as soon as the state machine fires.
        for i_bar in range(5, len(df) + 1):
            sub = df.iloc[:i_bar]
            bar_ts = sub.index[-1]
            clock = FrozenClock(bar_ts.to_pydatetime().replace(tzinfo=timezone.utc)
                                if bar_ts.tzinfo is None else bar_ts.to_pydatetime())
            res = pure_evaluate(
                state, sub, completed_idx=-1, cfg=cfg, clock=clock, alerts=sink,
            )
            if res.fired:
                fired_at = pd.Timestamp(bar_ts)
                fire_close = float(sub.iloc[-1]["close"])
                break
            if res.invalidated:
                break

        if fired_at is None or fire_close is None:
            continue
        n_fired += 1

        # Re-anchor target / stop to the ACTUAL entry price. The values
        # computed above from the candidate's planned ``level`` were
        # only used for the setup-time geometry sanity check; they can
        # land on the wrong side of ``fire_close`` when a squeeze or
        # breakout trigger fires well past the planned level (i.e. the
        # breakdown already happened before the 5m confirm bar). Using
        # the planned-level target/stop at exit simulation was the
        # source of trades like "PUT target above entry -> instant
        # stop-out recorded as a target hit with negative P&L".
        fired_ts_stop = _derive_target_stop(cand, cfg, entry_override=fire_close)
        if fired_ts_stop is None:
            # Can happen on extreme overshoots where even the fallback
            # ATR projection can't produce valid geometry (e.g. target
            # clamped at 0.01). Skip rather than record a nonsense trade.
            n_fired -= 1
            continue
        target, stop = fired_ts_stop

        # Exit walk starts at the bar AFTER the fire — we never fill at
        # target/stop on the fire bar itself.
        after = df[df.index > fired_at]
        timestop_ts = fired_at + pd.Timedelta(days=int(forward_days))
        outcome = _simulate_exit(
            after,
            side=state.side,
            entry_price=fire_close,
            target=target,
            stop=stop,
            timestop_ts=timestop_ts,
            take_profit_only=take_profit_only,
        )
        if outcome is None:
            # No post-fire bars at all. Treat as instant timestop at
            # the fire close with zero return.
            outcome = ExitOutcome(
                exit_ts=fired_at,
                exit_price=fire_close,
                exit_reason="timestop",
                holding_bars=0,
                pct_return=0.0,
            )

        if outcome.exit_reason == "target":
            n_target += 1
        elif outcome.exit_reason == "stop":
            n_stop += 1
        else:
            n_timestop += 1

        trades_rows.append({
            "run_id": run_id,
            "as_of_date": as_of_str,
            "symbol": sym,
            "side": state.side,
            "kind": state.kind,
            "profile": cand.get("profile"),
            "fire_ts": fired_at.isoformat(),
            "entry_price": fire_close,
            "target_price": target,
            "stop_price": stop,
            "exit_ts": outcome.exit_ts.isoformat(),
            "exit_price": outcome.exit_price,
            "exit_reason": outcome.exit_reason,
            "holding_bars": outcome.holding_bars,
            "pct_return": outcome.pct_return,
            "signal_score_at_fire": _maybe_float(cand.get("score")),
            "meta": {
                "fire_details": sink.fires[0].get("details") if sink.fires else None,
                "sector_etf": state.sector_etf,
                "sector_rank": state.sector_rank,
                "sector_total": state.sector_total,
                "replay_take_profit_only": bool(take_profit_only),
            },
        })

    trades_rows, n_collapsed = _collapse_concurrent_fires(trades_rows)
    if n_collapsed:
        log.info(
            "bt_replay: collapsed %d duplicate (symbol, side, fire_ts) fires "
            "from consecutive as-of dates", n_collapsed,
        )

    inserted = cache.bt_trades_insert(trades_rows) if trades_rows else 0
    by_profile = _per_profile_stats(trades_rows)
    summary = {
        "run_id": run_id,
        "candidates": total,
        "fired": n_fired,
        "trades": inserted,
        "collapsed_dupes": n_collapsed,
        "target": n_target,
        "stop": n_stop,
        "timestop": n_timestop,
        "no_5m": n_no5m,
        "take_profit_only": bool(take_profit_only),
        "by_profile": by_profile,
    }
    log.info("bt_replay done: %s", summary)
    if by_profile:
        log.info("bt_replay per-profile breakdown:")
        for prof, stats in by_profile.items():
            log.info(
                "  %-8s n=%-4d win=%5.1f%% avg=%+6.2f%% med=%+6.2f%% pf=%s avg_bars=%.1f",
                prof, stats["n"], stats["win_rate"] * 100.0,
                stats["avg_return"] * 100.0, stats["median_return"] * 100.0,
                (f"{stats['profit_factor']:.2f}" if stats["profit_factor"] is not None else "∞"),
                stats["avg_holding_bars"],
            )

    # Finalize the run's lifecycle status so ``runs_list`` shows the
    # replay ended cleanly. Notes carry the compact summary for the
    # UI's runs list.
    try:
        cache.bt_run_update(
            run_id,
            status="replay_done",
            notes=(
                f"candidates={total} fired={n_fired} "
                f"trades={inserted} target={n_target} stop={n_stop} timestop={n_timestop}"
                + (" tp_only=1" if take_profit_only else "")
            ),
            finished=True,
        )
    except Exception:  # noqa: BLE001
        log.exception("could not set status=replay_done for run %s", run_id)
    return summary


def _collapse_concurrent_fires(
    rows: List[Dict[str, Any]],
) -> tuple[List[Dict[str, Any]], int]:
    """Dedupe trades that represent the same underlying position.

    A symbol can be flagged as a candidate on multiple consecutive
    as-of dates while the setup is still valid (e.g. UPS qualifies as
    a call-pullback on both 03-03 and 03-04). If every one of those
    candidates ends up firing on the *same* 5m bar, we'd otherwise
    book N trades for what is really a single position in live
    trading. Keep only the earliest ``as_of_date`` per
    ``(symbol, side, fire_ts)`` so the win-rate / profit-factor
    statistics reflect the number of distinct trades a live trader
    would have taken. The earliest as-of wins because that's the
    first day the setup appeared — you'd have entered on that
    signal's fire, not on a re-detection the following day.
    """
    if not rows:
        return rows, 0
    best: Dict[tuple[str, str, str], Dict[str, Any]] = {}
    for r in rows:
        key = (str(r["symbol"]).upper(), str(r["side"]).lower(), str(r["fire_ts"]))
        prev = best.get(key)
        if prev is None or str(r["as_of_date"]) < str(prev["as_of_date"]):
            best[key] = r
    collapsed = len(rows) - len(best)
    return list(best.values()), collapsed


def _per_profile_stats(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Aggregate fired-trade outcomes by scoring profile
    (``pullback`` / ``breakout`` / ``squeeze``) so the replay summary
    can show which profile is actually carrying its weight without
    requiring a UI round-trip. Same math as the ``/aggregates`` API
    endpoint, just scoped to the in-memory rows we just generated.
    """
    if not rows:
        return {}
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        key = r.get("profile") or "unknown"
        buckets.setdefault(key, []).append(r)

    out: Dict[str, Dict[str, Any]] = {}
    for prof, items in buckets.items():
        rets = [float(r["pct_return"]) for r in items
                if r.get("pct_return") is not None]
        if not rets:
            continue
        wins = [x for x in rets if x > 0]
        losses = [-x for x in rets if x <= 0]
        total_win = sum(wins) if wins else 0.0
        total_loss = sum(losses) if losses else 0.0
        pf: Optional[float]
        if total_loss > 0:
            pf = total_win / total_loss
        else:
            pf = None if total_win > 0 else 0.0
        n = len(rets)
        sorted_rets = sorted(rets)
        med = sorted_rets[n // 2] if n % 2 else 0.5 * (sorted_rets[n // 2 - 1] + sorted_rets[n // 2])
        holding = [int(r.get("holding_bars") or 0) for r in items]
        out[prof] = {
            "n": n,
            "wins": len(wins),
            "losses": n - len(wins),
            "win_rate": len(wins) / n,
            "avg_return": sum(rets) / n,
            "median_return": med,
            "profit_factor": pf,
            "avg_holding_bars": sum(holding) / n if holding else 0.0,
        }
    return out


# --------------------------------------------------------------------- #
# small helpers (kept local to avoid a circular import with bt_signal_walk)
# --------------------------------------------------------------------- #
def _maybe_float(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return f


def _maybe_int(v: Any) -> Optional[int]:
    if v is None or (isinstance(v, float) and v != v):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run-id", type=int, required=True)
    p.add_argument("--forward-days", type=int, default=30)
    p.add_argument(
        "--take-profit-only",
        action="store_true",
        help="Replay exits: ignore stop-loss touches; exit on target, timestop, or end of 5m data only.",
    )
    args = p.parse_args(argv)

    def _cb(done: int, total: int, label: str) -> None:
        if done % 50 == 0 or done == total:
            log.info("[%d/%d] %s", done, total, label)

    summary = run_replay(
        run_id=args.run_id,
        forward_days=args.forward_days,
        take_profit_only=bool(args.take_profit_only),
        progress_cb=_cb,
    )
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
