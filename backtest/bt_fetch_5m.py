"""Batch-fetch historical 5-minute bars for candidates produced by
``bt_signal_walk``.

Exit simulation in ``bt_replay`` walks each candidate's bars from
``as_of_date`` through ``as_of_date + 30 trading days``. This script
pre-fills the cache so the replay can run entirely offline.

CLI
---
.. code-block:: shell

    python -m backtest.bt_fetch_5m --run-id 1
    python -m backtest.bt_fetch_5m --run-id 1 --forward-days 30
    python -m backtest.bt_fetch_5m --run-id 1 --symbols AAPL NVDA  # subset

Design
------
* IBKR caps 5m-bar ``durationStr`` to 30 days per request. We walk a
  symbol's required window in 30-day chunks.
* Resumable: :meth:`ScannerCache.bars_5m_coverage` tells us what's
  already cached. We skip chunks whose end is already covered.
* RTH only — matches the live trigger engine's ``use_rth=True``
  assumption.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cache import ScannerCache  # noqa: E402
from config import ScannerConfig  # noqa: E402
from ibkr_client import IBKRClient  # noqa: E402

log = logging.getLogger("bt_fetch_5m")


# IBKR's 5m-bar request tops out around a month of data per call.
# We use 20 trading days as a safe chunk; the math still covers a
# full 30-day window in two calls at most.
_MAX_CHUNK_CALENDAR_DAYS = 20
ProgressCb = Optional[Callable[[int, int, str], None]]


def _symbol_windows_from_candidates(
    cache: ScannerCache,
    run_id: int,
    forward_days: int,
) -> Dict[str, Tuple[date, date]]:
    """Collapse the ``(symbol, as_of_date)`` pairs of a run into a single
    ``(min_start, max_end)`` window per symbol — de-duplicates the
    overlapping forward-walks."""
    pairs = cache.bt_candidates_distinct_symbol_dates(run_id)
    windows: Dict[str, Tuple[date, date]] = {}
    for sym, as_of in pairs:
        d_start = date.fromisoformat(as_of)
        # Use calendar days for the end pad — trading-day math adds
        # ~11 calendar days of buffer to cover weekends/holidays while
        # we walk ``forward_days`` trading days.
        d_end = d_start + timedelta(days=int(forward_days * 1.5) + 3)
        cur = windows.get(sym)
        if cur is None:
            windows[sym] = (d_start, d_end)
        else:
            windows[sym] = (min(cur[0], d_start), max(cur[1], d_end))
    return windows


async def _fetch_symbol(
    client: IBKRClient,
    cache: ScannerCache,
    symbol: str,
    start: date,
    end: date,
    sem: asyncio.Semaphore,
) -> Dict[str, int]:
    """Fetch the required 5m range for one symbol, skipping already-cached chunks."""
    summary = {"symbol": symbol, "bars_new": 0, "chunks": 0, "error": None}

    try:
        existing_min, existing_max = cache.bars_5m_coverage(symbol)
        existing_min_d = existing_min.date() if existing_min else None
        existing_max_d = existing_max.date() if existing_max else None

        # Walk back-to-front in chunks of up to _MAX_CHUNK_CALENDAR_DAYS.
        chunks: List[Tuple[date, date]] = []
        cur_end = end
        while cur_end > start:
            chunk_start = max(start, cur_end - timedelta(days=_MAX_CHUNK_CALENDAR_DAYS - 1))
            # Coverage check: if the entire chunk is already cached, skip.
            if (
                existing_min_d is not None
                and existing_max_d is not None
                and chunk_start >= existing_min_d
                and cur_end <= existing_max_d
            ):
                cur_end = chunk_start - timedelta(days=1)
                continue
            chunks.append((chunk_start, cur_end))
            cur_end = chunk_start - timedelta(days=1)

        if not chunks:
            return summary

        total_chunks = len(chunks)
        async with sem:
            contract = await client.qualify_stock(symbol)
            if contract is None:
                summary["error"] = "qualify_failed"
                return summary

            for idx, (c_start, c_end) in enumerate(chunks, start=1):
                # endDateTime is in UTC - "YYYYMMDD HH:MM:SS" with a
                # trailing space and TZ offset. ib_async accepts an
                # empty string for "now", or an explicit endpoint.
                end_dt = datetime.combine(
                    c_end, datetime.min.time(), tzinfo=timezone.utc
                ) + timedelta(hours=23, minutes=59)
                # Duration = span in days. "D" allowed up to 30.
                dur_days = max(1, (c_end - c_start).days + 1)
                duration = f"{min(dur_days, 30)} D"
                df = await _request_5m(client, contract, end_dt, duration)
                summary["chunks"] += 1
                new_here = 0
                if df is not None and not df.empty:
                    # Filter to the [c_start, c_end] window to be safe.
                    df = df[
                        (df.index >= pd.Timestamp(c_start, tz="UTC"))
                        & (df.index <= pd.Timestamp(c_end, tz="UTC") + pd.Timedelta(days=1))
                    ]
                    if not df.empty:
                        new_here = cache.bars_5m_upsert(symbol, df)
                        summary["bars_new"] += new_here
                # Per-chunk progress ping — only visible under -v.
                log.debug(
                    "  %s chunk %d/%d %s..%s new=%d (total_new=%d)",
                    symbol, idx, total_chunks,
                    c_start.isoformat(), c_end.isoformat(),
                    new_here, summary["bars_new"],
                )
    except Exception as e:  # noqa: BLE001
        summary["error"] = str(e)
    return summary


async def _request_5m(
    client: IBKRClient,
    contract,
    end_dt: datetime,
    duration: str,
) -> Optional[pd.DataFrame]:
    """Call ``reqHistoricalDataAsync`` for 5m bars and return a UTC-indexed df."""
    # Reuse the shared wrapper for consistency (bar_size="5 mins").
    # We do NOT pass an end timestamp to ``client.historical_bars`` (its
    # signature uses an implicit "now"), so fall back to ib_async directly
    # when we want a pinned endDateTime.
    try:
        end_str = end_dt.strftime("%Y%m%d-%H:%M:%S")
        bars = await client.ib.reqHistoricalDataAsync(
            contract,
            endDateTime=end_str,
            durationStr=duration,
            barSizeSetting="5 mins",
            whatToShow="TRADES",
            useRTH=True,
            formatDate=2,  # UTC
            keepUpToDate=False,
        )
    except Exception as e:  # noqa: BLE001
        log.debug("5m request failed for %s end=%s dur=%s: %s",
                  contract.symbol, end_str, duration, e)
        return None
    if not bars:
        return None
    from ib_async import util  # lazy import
    df = util.df(bars)
    if df.empty or "date" not in df.columns:
        return None
    df["date"] = pd.to_datetime(df["date"], utc=True)
    return df.set_index("date").sort_index()


async def fetch_5m_windows(
    windows: Dict[str, Tuple[date, date]],
    *,
    cache: Optional[ScannerCache] = None,
    cfg: Optional[ScannerConfig] = None,
    concurrency: int = 4,
    progress_cb: ProgressCb = None,
    client_id_offset: int = 20,
) -> Dict[str, Any]:
    """Fetch arbitrary symbol date windows into ``bars_5m``."""
    cfg = cfg or ScannerConfig()
    cache = cache or ScannerCache()
    windows = {str(s).upper(): w for s, w in windows.items()}
    client = IBKRClient(
        host=cfg.ib_host,
        port=cfg.ib_port,
        # Use a distinct client id so this doesn't collide with a live
        # scanner or trigger engine if one is already connected.
        client_id=cfg.ib_client_id + client_id_offset,
        market_data_type=cfg.market_data_type,
    )
    sem = asyncio.Semaphore(concurrency)

    if not windows:
        log.warning("bt_fetch_5m: no symbol windows to fetch")
        return {"symbols": 0, "bars_new": 0, "chunks": 0, "errors": {}}
    total = len(windows)
    log.info("bt_fetch_5m: symbols=%d concurrency=%d", total, concurrency)

    await client.connect()
    try:
        tasks = [
            asyncio.create_task(_fetch_symbol(client, cache, sym, start, end, sem))
            for sym, (start, end) in windows.items()
        ]
        # Counters mutated by both the completion loop and the
        # heartbeat task below. Small + simple, no lock needed
        # because both run in the same single-threaded event loop.
        state = {"done": 0, "total_new": 0}

        stop_hb = asyncio.Event()

        async def _heartbeat() -> None:
            """Emit a status line every 30 s while work is in flight
            so long fetches (100+ symbols × many chunks) don't look
            hung. Counts how many of the submitted tasks are running,
            done, or still queued behind the concurrency semaphore.
            """
            last_done = -1
            last_new = -1
            while not stop_hb.is_set():
                try:
                    await asyncio.wait_for(stop_hb.wait(), timeout=30.0)
                    break  # event fired → shutdown
                except asyncio.TimeoutError:
                    pass
                running = sum(1 for t in tasks if not t.done())
                pending_total = running  # tasks not yet completed
                done = state["done"]
                # Skip if no progress at all since last beat — keeps
                # logs terse. Still emit the very first one.
                if done == last_done and state["total_new"] == last_new and done != 0:
                    continue
                last_done, last_new = done, state["total_new"]
                log.info(
                    "heartbeat: %d/%d done · %d in flight · bars_new=%d",
                    done, total, pending_total, state["total_new"],
                )

        hb_task = asyncio.create_task(_heartbeat())

        try:
            for coro in asyncio.as_completed(tasks):
                res = await coro
                state["done"] += 1
                state["total_new"] += res["bars_new"]
                if progress_cb is not None:
                    try:
                        progress_cb(
                            state["done"],
                            total,
                            f"{res['symbol']} 5m bars",
                        )
                    except Exception:  # noqa: BLE001
                        pass
                if res["error"]:
                    log.warning("[%3d/%3d] %-8s ERROR: %s",
                                state["done"], total, res["symbol"], res["error"])
                else:
                    log.info("[%3d/%3d] %-8s chunks=%d new_bars=%d",
                             state["done"], total, res["symbol"],
                             res["chunks"], res["bars_new"])
        finally:
            stop_hb.set()
            with contextlib.suppress(Exception):
                await hb_task

        log.info("done. total_new_bars=%d", state["total_new"])
        errors = {
            str(t.result()["symbol"]): t.result()["error"]
            for t in tasks
            if t.done() and not t.cancelled() and t.result().get("error")
        }
        chunks = sum(
            int(t.result().get("chunks") or 0)
            for t in tasks
            if t.done() and not t.cancelled()
        )
        return {
            "symbols": total,
            "bars_new": int(state["total_new"]),
            "chunks": int(chunks),
            "errors": errors,
        }
    finally:
        await client.disconnect()


async def fetch_5m_for_run(
    run_id: int,
    *,
    forward_days: int = 30,
    concurrency: int = 4,
    only_symbols: Optional[Set[str]] = None,
    cache: Optional[ScannerCache] = None,
    cfg: Optional[ScannerConfig] = None,
    progress_cb: ProgressCb = None,
) -> Dict[str, Any]:
    """Fetch the 5m windows required by a candidate backtest run."""
    cache = cache or ScannerCache()
    windows = _symbol_windows_from_candidates(cache, run_id, forward_days)
    if only_symbols:
        only = {s.upper() for s in only_symbols}
        windows = {s: w for s, w in windows.items() if s in only}
    if not windows:
        log.warning("no candidates found for run_id=%s", run_id)
        return {"symbols": 0, "bars_new": 0, "chunks": 0, "errors": {}}
    log.info("bt_fetch_5m: run=%s symbols=%d forward=%d concurrency=%d",
             run_id, len(windows), forward_days, concurrency)
    return await fetch_5m_windows(
        windows,
        cache=cache,
        cfg=cfg,
        concurrency=concurrency,
        progress_cb=progress_cb,
        client_id_offset=20,
    )


async def fetch_5m_range(
    *,
    symbol: str,
    start: date,
    end: date,
    concurrency: int = 1,
    cache: Optional[ScannerCache] = None,
    cfg: Optional[ScannerConfig] = None,
    progress_cb: ProgressCb = None,
) -> Dict[str, Any]:
    """Fetch 5m bars for one symbol/date range."""
    if end < start:
        raise ValueError("end must be >= start")
    return await fetch_5m_windows(
        {symbol.upper(): (start, end)},
        cache=cache,
        cfg=cfg,
        concurrency=concurrency,
        progress_cb=progress_cb,
        client_id_offset=21,
    )


async def _run(
    run_id: int,
    forward_days: int,
    concurrency: int,
    only_symbols: Optional[Set[str]] = None,
) -> None:
    await fetch_5m_for_run(
        run_id,
        forward_days=forward_days,
        concurrency=concurrency,
        only_symbols=only_symbols,
    )


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run-id", type=int, default=None)
    p.add_argument("--symbol", default=None,
                   help="Fetch one symbol directly; requires --start and --end.")
    p.add_argument("--start", default=None, help="YYYY-MM-DD for --symbol mode.")
    p.add_argument("--end", default=None, help="YYYY-MM-DD for --symbol mode.")
    p.add_argument("--forward-days", type=int, default=30,
                   help="Trading days forward of each as_of_date to fetch. Default 30.")
    p.add_argument("--concurrency", type=int, default=4,
                   help="Max concurrent IBKR 5m requests. Default 4.")
    p.add_argument("--symbols", nargs="*", default=None,
                   help="Optional subset of symbols to fetch.")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="Enable DEBUG logs (per-chunk progress per symbol).")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Keep ib_async chatter at INFO even in verbose mode — otherwise
    # DEBUG here buries our own per-chunk lines under the wire trace.
    if args.verbose:
        logging.getLogger("ib_async").setLevel(logging.INFO)

    only = set(s.upper() for s in args.symbols) if args.symbols else None
    if args.symbol:
        if not args.start or not args.end:
            raise SystemExit("--symbol mode requires --start and --end")
        asyncio.run(fetch_5m_range(
            symbol=args.symbol,
            start=date.fromisoformat(args.start),
            end=date.fromisoformat(args.end),
            concurrency=1,
        ))
    else:
        if args.run_id is None:
            raise SystemExit("either --run-id or --symbol/--start/--end is required")
        asyncio.run(_run(
            run_id=args.run_id,
            forward_days=args.forward_days,
            concurrency=args.concurrency,
            only_symbols=only,
        ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
