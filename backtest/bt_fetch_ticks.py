"""Fetch historical SPY ticks from IBKR into the local cache.

This is the data layer for the tick-level ML scalper. It stores three
tick streams when subscriptions allow it:

* ``last``     -> historical TRADES ticks
* ``bidask``   -> historical BID_ASK ticks
* ``midpoint`` -> historical MIDPOINT ticks

IBKR historical tick requests are capped, so this fetcher walks RTH in
small chunks and paginates each chunk in 1000-tick pages.

CLI
---
.. code-block:: shell

    python -m backtest.bt_fetch_ticks --symbol SPY --start 2026-04-01 --end 2026-04-02
    python -m backtest.bt_fetch_ticks --kinds last,bidask,midpoint --sleep 1.0
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import sys
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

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

log = logging.getLogger("bt_fetch_ticks")

try:
    ET = ZoneInfo("America/New_York") if ZoneInfo is not None else None
except Exception:  # pragma: no cover
    ET = None
RTH_OPEN = dtime(9, 30)
RTH_CLOSE = dtime(16, 0)
MAX_TICKS = 1000
MAX_CHUNK_SECONDS = 1800
KIND_TO_WHAT = {
    "last": "TRADES",
    "bidask": "BID_ASK",
    "midpoint": "MIDPOINT",
}


def _first_sunday(year: int, month: int) -> date:
    d = date(year, month, 1)
    return d + timedelta(days=(6 - d.weekday()) % 7)


def _is_us_eastern_dst(day: date) -> bool:
    start = _first_sunday(day.year, 3) + timedelta(days=7)
    end = _first_sunday(day.year, 11)
    return start <= day < end


def _market_tz(day: date):
    if ET is not None:
        return ET
    return timezone(timedelta(hours=-4 if _is_us_eastern_dst(day) else -5))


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
            chunk_end = min(
                chunk_start + timedelta(seconds=MAX_CHUNK_SECONDS),
                day_end,
            )
            chunks.append((
                chunk_start.astimezone(timezone.utc),
                chunk_end.astimezone(timezone.utc),
            ))
            chunk_start = chunk_end
        cur += timedelta(days=1)
    return chunks


def _covered_by_cache(
    coverage: Tuple[Optional[datetime], Optional[datetime], int],
    start: datetime,
    end: datetime,
) -> bool:
    existing_min, existing_max, rows = coverage
    if rows <= 0 or existing_min is None or existing_max is None:
        return False
    return start >= existing_min and end <= existing_max


def _ib_dt(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y%m%d-%H:%M:%S")


def _attrib_json(obj: Any) -> Optional[str]:
    if obj is None:
        return None
    try:
        if is_dataclass(obj):
            return json.dumps(asdict(obj), default=str)
        return json.dumps(vars(obj), default=str)
    except Exception:  # noqa: BLE001
        return json.dumps(str(obj))


def _ticks_to_frame(ticks: Iterable[Any], kind: str) -> pd.DataFrame:
    rows: List[Dict[str, Any]] = []
    for t in ticks:
        ts = pd.Timestamp(getattr(t, "time", None))
        if pd.isna(ts):
            continue
        ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
        if kind == "bidask":
            bid = getattr(t, "priceBid", None)
            ask = getattr(t, "priceAsk", None)
            rows.append({
                "ts": ts,
                "bid": bid,
                "ask": ask,
                "bid_size": getattr(t, "sizeBid", None),
                "ask_size": getattr(t, "sizeAsk", None),
                "price": (
                    (float(bid) + float(ask)) / 2.0
                    if bid is not None and ask is not None
                    else None
                ),
                "attrib_json": _attrib_json(getattr(t, "tickAttribBidAsk", None)),
            })
        elif kind == "midpoint":
            rows.append({
                "ts": ts,
                "price": getattr(t, "price", None),
                "size": getattr(t, "size", None),
            })
        else:
            rows.append({
                "ts": ts,
                "price": getattr(t, "price", None),
                "size": getattr(t, "size", None),
                "exchange": getattr(t, "exchange", None),
                "conditions": getattr(t, "specialConditions", None),
                "attrib_json": _attrib_json(getattr(t, "tickAttribLast", None)),
            })
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    return df.set_index("ts").sort_index()


async def _request_tick_chunk(
    client: IBKRClient,
    contract,
    *,
    kind: str,
    start: datetime,
    end: datetime,
    sleep_seconds: float,
) -> pd.DataFrame:
    what = KIND_TO_WHAT[kind]
    cursor = start
    frames: List[pd.DataFrame] = []
    while cursor < end:
        try:
            ticks = await client.ib.reqHistoricalTicksAsync(
                contract,
                _ib_dt(cursor),
                _ib_dt(end),
                MAX_TICKS,
                what,
                True,
                False,
                [],
            )
        except Exception as e:  # noqa: BLE001
            log.debug("tick request failed kind=%s %s..%s: %s",
                      kind, cursor.isoformat(), end.isoformat(), e)
            break
        if not ticks:
            break
        df = _ticks_to_frame(ticks, kind)
        if not df.empty:
            df = df[
                (df.index >= pd.Timestamp(cursor))
                & (df.index < pd.Timestamp(end))
            ]
            if not df.empty:
                frames.append(df)
                max_ts = df.index.max().to_pydatetime()
                cursor = max(max_ts + timedelta(seconds=1), cursor + timedelta(seconds=1))
            else:
                cursor += timedelta(seconds=1)
        else:
            cursor += timedelta(seconds=1)
        if len(ticks) < MAX_TICKS:
            break
        if sleep_seconds > 0:
            await asyncio.sleep(float(sleep_seconds))
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames).sort_index()


async def fetch_ticks(
    *,
    symbol: str,
    start: date,
    end: date,
    kinds: List[str],
    sleep_seconds: float = 1.0,
    force: bool = False,
    cache: Optional[ScannerCache] = None,
    cfg: Optional[ScannerConfig] = None,
) -> Dict[str, Any]:
    cfg = cfg or ScannerConfig()
    cache = cache or ScannerCache()
    sym = symbol.upper()
    kinds = [k.strip().lower() for k in kinds if k.strip().lower() in KIND_TO_WHAT]
    if not kinds:
        raise ValueError("at least one tick kind is required")
    chunks = _chunk_rth_days(start, end)
    if not chunks:
        return {"symbol": sym, "chunks": 0, "ticks_new": {}, "skipped": True}

    client = IBKRClient(
        host=cfg.ib_host,
        port=cfg.ib_port,
        client_id=cfg.ib_client_id + 40,
        market_data_type=cfg.market_data_type,
    )
    await client.connect()
    try:
        contract = await client.qualify_stock(sym)
        if contract is None:
            raise RuntimeError(f"could not qualify {sym}")
        totals = {k: 0 for k in kinds}
        for kind in kinds:
            coverage = cache.ticks_coverage(sym, kind)
            todo = chunks if force else [
                chunk for chunk in chunks
                if not _covered_by_cache(coverage, chunk[0], chunk[1])
            ]
            log.info("fetch_ticks: %s %s chunks=%d/%d", sym, kind, len(todo), len(chunks))
            for i, (chunk_start, chunk_end) in enumerate(todo, start=1):
                df = await _request_tick_chunk(
                    client,
                    contract,
                    kind=kind,
                    start=chunk_start,
                    end=chunk_end,
                    sleep_seconds=sleep_seconds,
                )
                n = cache.ticks_upsert(sym, kind, df) if not df.empty else 0
                totals[kind] += n
                log.info("[%s %d/%d] %s..%s ticks=%d total=%d",
                         kind, i, len(todo), chunk_start.isoformat(),
                         chunk_end.isoformat(), n, totals[kind])
                if sleep_seconds > 0:
                    await asyncio.sleep(float(sleep_seconds))
        return {
            "symbol": sym,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "chunks": len(chunks),
            "ticks_new": totals,
            "skipped": False,
        }
    finally:
        with contextlib.suppress(Exception):
            await client.disconnect()


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = ScannerConfig()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default=cfg.scalper_symbol or "SPY")
    parser.add_argument("--start", required=True, help="YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="YYYY-MM-DD")
    parser.add_argument("--kinds", default="last,bidask,midpoint")
    parser.add_argument("--sleep", type=float, default=1.0)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)

    result = asyncio.run(fetch_ticks(
        symbol=str(args.symbol),
        start=date.fromisoformat(args.start),
        end=date.fromisoformat(args.end),
        kinds=[k.strip() for k in str(args.kinds).split(",")],
        sleep_seconds=float(args.sleep),
        force=bool(args.force),
    ))
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
