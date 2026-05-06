"""Fetch historical 5-second bars from IBKR into ``bars_5s``.

IBKR supports historical ``barSizeSetting="5 secs"`` requests, but the
request windows must be small. This fetcher walks RTH in hourly chunks
and stores the result in the cache for scalper backtests.

CLI
---
.. code-block:: shell

    python -m backtest.bt_fetch_5s --symbol SPY --start 2026-04-01 --end 2026-04-24
    python -m backtest.bt_fetch_5s --run-id 12

Notes
-----
* Uses RTH only by default (09:30-16:00 ET).
* Requests 5-second ``TRADES`` bars.
* Sleeps between requests to avoid IBKR pacing violations.
* IBKR generally does not provide sub-30-second historical bars older
  than about six months.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import sys
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pandas as pd

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cache import ScannerCache  # noqa: E402
from config import ScannerConfig  # noqa: E402
from ibkr_client import IBKRClient  # noqa: E402

log = logging.getLogger("bt_fetch_5s")

try:
    ET = ZoneInfo("America/New_York") if ZoneInfo is not None else None
except Exception:  # pragma: no cover - Windows embeddable Python may lack tzdata
    ET = None
RTH_OPEN = dtime(9, 30)
RTH_CLOSE = dtime(16, 0)
MAX_CHUNK_SECONDS = 3600
ProgressCb = Optional[Callable[[int, int, str], None]]


def _first_sunday(year: int, month: int) -> date:
    d = date(year, month, 1)
    return d + timedelta(days=(6 - d.weekday()) % 7)


def _is_us_eastern_dst(day: date) -> bool:
    # Good enough as a fallback when IANA tzdata is unavailable: US DST
    # starts on the second Sunday in March and ends on the first Sunday
    # in November. Trading days themselves do not cross the 2am switch.
    start = _first_sunday(day.year, 3) + timedelta(days=7)
    end = _first_sunday(day.year, 11)
    return start <= day < end


def _market_tz(day: date):
    if ET is not None:
        return ET
    hours = -4 if _is_us_eastern_dst(day) else -5
    return timezone(timedelta(hours=hours))


def _chunk_rth_days(start: date, end: date) -> List[Tuple[datetime, datetime]]:
    chunks: List[Tuple[datetime, datetime]] = []
    cur = start
    while cur <= end:
        if cur.weekday() >= 5:
            cur += timedelta(days=1)
            continue
        tz = _market_tz(cur)
        day_start = datetime.combine(cur, RTH_OPEN, tzinfo=tz)
        day_end = datetime.combine(cur, RTH_CLOSE, tzinfo=tz)
        chunk_start = day_start
        while chunk_start < day_end:
            chunk_end = min(chunk_start + timedelta(seconds=MAX_CHUNK_SECONDS), day_end)
            chunks.append((
                chunk_start.astimezone(timezone.utc),
                chunk_end.astimezone(timezone.utc),
            ))
            chunk_start = chunk_end
        cur += timedelta(days=1)
    return chunks


def _covered_by_cache(
    coverage: Tuple[Optional[datetime], Optional[datetime]],
    start: datetime,
    end: datetime,
) -> bool:
    existing_min, existing_max = coverage
    if existing_min is None or existing_max is None:
        return False
    # Coverage stores bar starts. A chunk ending at 16:00 is complete when
    # the final cached 5-second bar starts at 15:59:55.
    return start >= existing_min and (end - timedelta(seconds=5)) <= existing_max


async def _request_5s(
    client: IBKRClient,
    contract,
    start: datetime,
    end: datetime,
) -> Optional[pd.DataFrame]:
    duration_s = max(int((end - start).total_seconds()), 5)
    duration_s = min(duration_s, MAX_CHUNK_SECONDS)
    end_str = end.strftime("%Y%m%d-%H:%M:%S")
    try:
        bars = await client.ib.reqHistoricalDataAsync(
            contract,
            endDateTime=end_str,
            durationStr=f"{duration_s} S",
            barSizeSetting="5 secs",
            whatToShow="TRADES",
            useRTH=True,
            formatDate=2,
            keepUpToDate=False,
        )
    except Exception as e:  # noqa: BLE001
        log.debug("5s request failed for %s end=%s dur=%ss: %s",
                  contract.symbol, end_str, duration_s, e)
        return None
    if not bars:
        return None
    from ib_async import util  # lazy import
    df = util.df(bars)
    if df.empty or "date" not in df.columns:
        return None
    df["date"] = pd.to_datetime(df["date"], utc=True)
    df = df.set_index("date").sort_index()
    df = df[(df.index >= pd.Timestamp(start)) & (df.index < pd.Timestamp(end))]
    return df


async def fetch_5s(
    *,
    symbol: Optional[str],
    start: Optional[date],
    end: Optional[date],
    run_id: Optional[int],
    sleep_seconds: float,
    force: bool,
    cache: Optional[ScannerCache] = None,
    cfg: Optional[ScannerConfig] = None,
    progress_cb: ProgressCb = None,
) -> Dict[str, Any]:
    """Fetch 5-second bars into ``bars_5s`` for a symbol/date range."""
    cfg = cfg or ScannerConfig()
    cache = cache or ScannerCache()
    if run_id is not None:
        run = cache.bt_run_get(run_id)
        if run is None:
            raise ValueError(f"run_id {run_id} not found")
        start = date.fromisoformat(str(run["start_date"]))
        end = date.fromisoformat(str(run["end_date"]))
        if symbol is None:
            try:
                universe = json.loads(str(run.get("universe_json") or "[]"))
            except json.JSONDecodeError:
                universe = []
            if isinstance(universe, list) and len(universe) == 1:
                symbol = str(universe[0])
    if start is None or end is None:
        raise ValueError("--start and --end are required unless --run-id is provided")
    if end < start:
        raise ValueError("--end must be >= --start")

    sym = (symbol or cfg.scalper_symbol or "SPY").upper()
    chunks = _chunk_rth_days(start, end)
    coverage = cache.bars_5s_coverage(sym)
    if not force:
        chunks = [c for c in chunks if not _covered_by_cache(coverage, c[0], c[1])]
    if not chunks:
        log.info("bt_fetch_5s: %s %s..%s already covered", sym, start, end)
        return {"symbol": sym, "chunks": 0, "bars_new": 0, "skipped": True}

    client = IBKRClient(
        host=cfg.ib_host,
        port=cfg.ib_port,
        client_id=cfg.ib_client_id + 30,
        market_data_type=cfg.market_data_type,
    )
    log.info("bt_fetch_5s: %s %s..%s chunks=%d sleep=%.1fs",
             sym, start, end, len(chunks), sleep_seconds)
    await client.connect()
    try:
        contract = await client.qualify_stock(sym)
        if contract is None:
            raise RuntimeError(f"could not qualify {sym}")
        total_new = 0
        for i, (chunk_start, chunk_end) in enumerate(chunks, start=1):
            df = await _request_5s(client, contract, chunk_start, chunk_end)
            n = cache.bars_5s_upsert(sym, df) if df is not None and not df.empty else 0
            total_new += n
            if progress_cb is not None:
                try:
                    progress_cb(i, len(chunks), f"{sym} 5s bars")
                except Exception:  # noqa: BLE001
                    pass
            log.info("[%d/%d] %s..%s bars=%d total=%d",
                     i, len(chunks), chunk_start.isoformat(),
                     chunk_end.isoformat(), n, total_new)
            if i < len(chunks) and sleep_seconds > 0:
                await asyncio.sleep(float(sleep_seconds))
        log.info("done. total_new_5s_bars=%d", total_new)
        return {
            "symbol": sym,
            "chunks": len(chunks),
            "bars_new": int(total_new),
            "skipped": False,
        }
    finally:
        with contextlib.suppress(Exception):
            await client.disconnect()


async def _run(
    *,
    symbol: Optional[str],
    start: Optional[date],
    end: Optional[date],
    run_id: Optional[int],
    sleep_seconds: float,
    force: bool,
) -> None:
    await fetch_5s(
        symbol=symbol,
        start=start,
        end=end,
        run_id=run_id,
        sleep_seconds=sleep_seconds,
        force=force,
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default=None, help="Default: SCALPER_SYMBOL/SPY")
    parser.add_argument("--start", default=None, help="YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="YYYY-MM-DD")
    parser.add_argument("--run-id", type=int, default=None,
                        help="Use a backtest run's start/end dates")
    parser.add_argument("--sleep-seconds", type=float, default=10.5,
                        help="Delay between IBKR historical requests")
    parser.add_argument("--force", action="store_true",
                        help="Fetch even if min/max cache coverage says present")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.verbose:
        logging.getLogger("ib_async").setLevel(logging.INFO)

    start_d = date.fromisoformat(args.start) if args.start else None
    end_d = date.fromisoformat(args.end) if args.end else None
    asyncio.run(_run(
        symbol=args.symbol,
        start=start_d,
        end=end_d,
        run_id=args.run_id,
        sleep_seconds=float(args.sleep_seconds),
        force=bool(args.force),
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
