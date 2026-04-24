"""Replay the scanner over historical dates and persist top-N candidates.

Reads cached daily bars + IV (populated by :mod:`bt_fetch_daily`), walks
each trading date in ``[start_date, end_date]``, calls the pure
:func:`analyze_symbol_from_data` point-in-time, applies the non-option
filters, and writes the top-N per side into the ``backtest_candidates``
table.

CLI
---
.. code-block:: shell

    python -m backtest.bt_signal_walk --start 2025-05-01 --end 2025-11-30
    python -m backtest.bt_signal_walk --start 2025-05-01 --end 2025-11-30 --label "SP100 H2-2025"
    python -m backtest.bt_signal_walk --resume 42      # continue an existing run

Programmatic API
----------------
Also exported as :func:`run_signal_walk` so the FastAPI layer can
invoke it as a background task.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtest import BacktestConfig  # noqa: E402
from cache import ScannerCache  # noqa: E402
from config import ScannerConfig  # noqa: E402
from scanner import (  # noqa: E402
    ScanRow,
    analyze_symbol_from_data,
    apply_sector_rs_from_bars,
    filter_call_candidates,
    filter_put_candidates,
    _resolve_trigger_kind_and_level,
)
from sectors import SECTOR_ETFS  # noqa: E402
from universe import SP100_SYMBOLS  # noqa: E402

log = logging.getLogger("bt_signal_walk")

ProgressFn = Optional[Callable[[int, int, str], None]]


# --------------------------------------------------------------------- #
# Data loading
# --------------------------------------------------------------------- #
def _load_universe_data(
    cache: ScannerCache,
    symbols: List[str],
) -> Tuple[Dict[str, pd.DataFrame], Dict[str, pd.Series]]:
    """Preload bars + IV series for every symbol in ``symbols``.

    Missing names are silently skipped — ``bt_fetch_daily`` should have
    populated the cache first; if it didn't, we just walk with the data
    we have.
    """
    bars_by: Dict[str, pd.DataFrame] = {}
    iv_by: Dict[str, pd.Series] = {}
    for sym in symbols:
        b = cache.bars_get(sym)
        if b is not None and not b.empty:
            bars_by[sym] = b
        iv = cache.iv_get(sym)
        if iv is not None and not iv.empty:
            iv_by[sym] = iv
    return bars_by, iv_by


def _trading_dates(
    bars_by: Dict[str, pd.DataFrame],
    start: date,
    end: date,
) -> List[pd.Timestamp]:
    """Union of trading dates across all cached symbols, intersected
    with ``[start, end]``. Using the union keeps thinly-covered names
    from removing dates that any other symbol had bars on."""
    idx = pd.DatetimeIndex([])
    for df in bars_by.values():
        idx = idx.union(df.index)
    if idx.empty:
        return []
    start_ts = pd.Timestamp(start)
    end_ts = pd.Timestamp(end)
    return [d for d in idx.sort_values() if start_ts <= d <= end_ts]


# --------------------------------------------------------------------- #
# One-date analysis
# --------------------------------------------------------------------- #
def _analyze_for_date(
    as_of: pd.Timestamp,
    bars_by: Dict[str, pd.DataFrame],
    iv_by: Dict[str, pd.Series],
    sector_bars: Dict[str, pd.DataFrame],
    stock_universe: List[str],
    cfg: ScannerConfig,
    bt_cfg: BacktestConfig,
) -> List[ScanRow]:
    """Run the pure scanner for every symbol at ``as_of`` and apply
    sector-RS. Returns the list of scored rows (unfiltered)."""
    rows: List[ScanRow] = []
    as_of_date = as_of.date()
    for sym in stock_universe:
        bars = bars_by.get(sym)
        if bars is None:
            continue
        iv = iv_by.get(sym, pd.Series(dtype=float))
        # Warmup: need at least a few hundred bars before indicators
        # stabilize (SMA50, BB120-pctl, pivots w/ right margin).
        if len(bars.loc[:as_of]) < bt_cfg.warmup_bars:
            continue
        row = analyze_symbol_from_data(
            symbol=sym,
            daily_bars=bars,
            iv_series=iv,
            cfg=cfg,
            as_of_date=as_of_date,
            stock_type=None,
            next_earnings=None,
            earnings_source="backtest/neutral",
            bt_cfg=bt_cfg,
        )
        if row is None:
            continue
        rows.append(row)

    # Sector RS — recompute per-date so the gate reflects each as-of-D
    # ranking, not a single global ranking.
    apply_sector_rs_from_bars(rows, sector_bars, cfg, as_of_date=as_of_date)
    return rows


def _rows_to_frame(rows: List[ScanRow]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame([asdict(r) for r in rows])


def _row_for_candidate(frame_row: pd.Series, side: str) -> Dict[str, Any]:
    """Shape one filtered row into a ``backtest_candidates`` insert payload."""
    trig = _resolve_trigger_kind_and_level(frame_row, side)
    atr_pct = _maybe_float(frame_row.get("atr_pct"))
    price = _maybe_float(frame_row.get("price"))
    atr_abs = (atr_pct * price) if (atr_pct and price) else None
    # Profile is the weight set that produced the score; stored
    # alongside the row so downstream aggregates can bucket by profile.
    profile = frame_row.get("profile_call" if side == "call" else "profile_put") or "pullback"
    score_col = "call_score" if side == "call" else "put_score"

    # Snapshot a minimal "what did the scanner see" blob for audit /
    # later drill-down. Full ScanRow would be huge; trim to the fields
    # we actually use during replay or in the UI.
    meta = {
        "kind": trig.get("kind"),
        "level": trig.get("level"),
        "level_alt": trig.get("level_alt"),
        "atr_abs_daily": atr_abs,
        "atr_pct": atr_pct,
        "sector_etf": frame_row.get("sector_etf"),
        "sector_rank": _maybe_int(frame_row.get("sector_rank")),
        "sector_total": _maybe_int(frame_row.get("sector_total")),
        "bb_upper": _maybe_float(frame_row.get("bb_upper")),
        "bb_lower": _maybe_float(frame_row.get("bb_lower")),
        "bb_squeezed": bool(frame_row.get("bb_squeezed")) if pd.notna(frame_row.get("bb_squeezed")) else False,
        "breakout_recent_high": _maybe_float(frame_row.get("breakout_recent_high")),
        "breakout_recent_low": _maybe_float(frame_row.get("breakout_recent_low")),
        "mode_call": frame_row.get("mode_call"),
        "mode_put": frame_row.get("mode_put"),
        "profile_call": frame_row.get("profile_call"),
        "profile_put": frame_row.get("profile_put"),
        "trend_label": frame_row.get("trend_label"),
        "rsi": _maybe_float(frame_row.get("rsi")),
        "nearest_support": _maybe_float(frame_row.get("nearest_support")),
        "nearest_resistance": _maybe_float(frame_row.get("nearest_resistance")),
        "supports": list(frame_row.get("supports") or []),
        "resistances": list(frame_row.get("resistances") or []),
        "call_score": _maybe_float(frame_row.get("call_score")),
        "put_score": _maybe_float(frame_row.get("put_score")),
        "price": price,
    }
    # Invalidation band: same geometry as live engine (~0.75 ATR).
    invalidation = None
    if trig.get("level") is not None and atr_abs:
        if side == "call":
            invalidation = float(trig["level"]) - 0.75 * atr_abs
        else:
            invalidation = float(trig["level"]) + 0.75 * atr_abs
    return {
        "symbol": frame_row.get("symbol"),
        "side": side,
        "kind": trig.get("kind"),
        "profile": profile,
        "score": _maybe_float(frame_row.get(score_col)),
        "level": trig.get("level"),
        "level_alt": trig.get("level_alt"),
        "invalidation_level": invalidation,
        "atr": atr_abs,
        "meta": meta,
    }


def _maybe_float(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:
        return None
    return f


def _maybe_int(v: Any) -> Optional[int]:
    if v is None or (isinstance(v, float) and v != v):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------- #
# Public driver
# --------------------------------------------------------------------- #
def run_signal_walk(
    start_date: date,
    end_date: date,
    *,
    cache: Optional[ScannerCache] = None,
    cfg: Optional[ScannerConfig] = None,
    bt_cfg: Optional[BacktestConfig] = None,
    universe: Optional[List[str]] = None,
    label: Optional[str] = None,
    run_id: Optional[int] = None,
    progress: ProgressFn = None,
) -> int:
    """Run the signal walk. Returns the ``backtest_runs.id`` used.

    If ``run_id`` is provided the existing run is reused (candidates
    replaced for any date reprocessed). Otherwise a new run is created.
    """
    cfg = cfg or ScannerConfig()
    bt_cfg = bt_cfg or BacktestConfig()
    cache = cache or ScannerCache(cfg.cache_db_path)
    universe = list(universe or SP100_SYMBOLS)

    # Register run metadata.
    if run_id is None:
        run_id = cache.bt_run_create(
            label=label,
            start_date=start_date,
            end_date=end_date,
            universe=universe,
            cfg_summary={
                "primary_iv_lookback_weeks": cfg.primary_iv_lookback_weeks,
                "top_n": bt_cfg.top_n_per_side,
                "scan_mode": cfg.scan_mode,
                "min_adv_usd": cfg.min_adv_usd * bt_cfg.adv_floor_multiplier,
                "min_atr_pct": cfg.min_atr_pct,
                "earnings_score_neutral": bt_cfg.earnings_score_neutral,
                "option_score_neutral": bt_cfg.option_score_neutral,
                "liquidity_floor_adv_only": bt_cfg.liquidity_floor_adv_only,
                "weight_profiles": cfg.weight_profiles,
                "trend_sma_period": (
                    int(bt_cfg.trend_sma_period)
                    if bt_cfg.trend_sma_period is not None
                    else cfg.trend_sma_period
                ),
                "trend_slope_window": (
                    int(bt_cfg.trend_slope_window)
                    if bt_cfg.trend_slope_window is not None
                    else cfg.trend_slope_window
                ),
                "trend_min_slope_pct": (
                    float(bt_cfg.trend_min_slope_pct)
                    if bt_cfg.trend_min_slope_pct is not None
                    else cfg.trend_min_slope_pct
                ),
            },
            notes="signal walk",
        )
    cache.bt_run_update(run_id, status="running")

    # Apply ADV floor multiplier AND trend-classifier overrides without
    # mutating the live config. Scanner reads ``trend_sma_period`` /
    # ``trend_slope_window`` / ``trend_min_slope_pct`` straight off
    # ``cfg`` when calling ``trend_regime``, so a shallow copy with the
    # overrides applied is enough to change the behavior for this
    # backtest only.
    eff_cfg = cfg
    needs_copy = (
        bt_cfg.adv_floor_multiplier != 1.0
        or bt_cfg.trend_sma_period is not None
        or bt_cfg.trend_slope_window is not None
        or bt_cfg.trend_min_slope_pct is not None
    )
    if needs_copy:
        import copy
        eff_cfg = copy.copy(cfg)
        if bt_cfg.adv_floor_multiplier != 1.0:
            eff_cfg.min_adv_usd = float(cfg.min_adv_usd * bt_cfg.adv_floor_multiplier)
        if bt_cfg.trend_sma_period is not None:
            eff_cfg.trend_sma_period = int(bt_cfg.trend_sma_period)
        if bt_cfg.trend_slope_window is not None:
            eff_cfg.trend_slope_window = int(bt_cfg.trend_slope_window)
        if bt_cfg.trend_min_slope_pct is not None:
            eff_cfg.trend_min_slope_pct = float(bt_cfg.trend_min_slope_pct)
    # Always relax the options-liquidity gate via bt_cfg kw in filter calls.

    # Preload all cached data.
    bars_by, iv_by = _load_universe_data(cache, universe)
    sector_bars_by, _ = _load_universe_data(cache, list(SECTOR_ETFS))

    stocks = [s for s in universe if s not in SECTOR_ETFS]
    dates = _trading_dates(bars_by, start_date, end_date)
    log.info("signal walk run=%s dates=%d symbols=%d", run_id, len(dates), len(stocks))

    total = len(dates)
    total_candidates = 0
    try:
        for i, d in enumerate(dates, start=1):
            rows = _analyze_for_date(
                as_of=d,
                bars_by=bars_by,
                iv_by=iv_by,
                sector_bars=sector_bars_by,
                stock_universe=stocks,
                cfg=eff_cfg,
                bt_cfg=bt_cfg,
            )
            df = _rows_to_frame(rows)
            if df.empty:
                if progress:
                    progress(i, total, d.date().isoformat())
                continue

            put_df = filter_put_candidates(df, eff_cfg, bt_cfg=bt_cfg, top_n=bt_cfg.top_n_per_side)
            call_df = filter_call_candidates(df, eff_cfg, bt_cfg=bt_cfg, top_n=bt_cfg.top_n_per_side)

            day_iso = d.date().isoformat()
            payload: List[Dict[str, Any]] = []
            for _, r in put_df.iterrows():
                row = _row_for_candidate(r, "put")
                row["as_of_date"] = day_iso
                payload.append(row)
            for _, r in call_df.iterrows():
                row = _row_for_candidate(r, "call")
                row["as_of_date"] = day_iso
                payload.append(row)

            if payload:
                cache.bt_candidates_upsert(run_id, payload)
                total_candidates += len(payload)

            if progress:
                progress(i, total, day_iso)

            if i % 25 == 0 or i == total:
                log.info("[%d/%d] as_of=%s candidates_so_far=%d",
                         i, total, day_iso, total_candidates)
        cache.bt_run_update(run_id, status="signal_walk_done",
                            notes=f"candidates={total_candidates}",
                            finished=True)
    except Exception as e:  # noqa: BLE001
        log.exception("signal walk failed: %s", e)
        cache.bt_run_update(run_id, status="failed", notes=str(e), finished=True)
        raise

    return run_id


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--start", required=True, help="YYYY-MM-DD")
    p.add_argument("--end", required=True, help="YYYY-MM-DD")
    p.add_argument("--universe", nargs="*", default=None, help="Override symbols (default SP100)")
    p.add_argument("--label", default=None, help="Optional run label")
    p.add_argument("--top-n", type=int, default=None, help="Top-N per side (default: 10)")
    p.add_argument("--resume", type=int, default=None, help="Reuse an existing run_id")
    args = p.parse_args(argv)

    bt_cfg = BacktestConfig()
    if args.top_n is not None:
        bt_cfg.top_n_per_side = int(args.top_n)

    run_id = run_signal_walk(
        start_date=date.fromisoformat(args.start),
        end_date=date.fromisoformat(args.end),
        bt_cfg=bt_cfg,
        universe=args.universe,
        label=args.label,
        run_id=args.resume,
    )
    print(f"run_id={run_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
