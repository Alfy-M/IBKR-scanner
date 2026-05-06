"""Fetch native IBKR intraday bars used by SPY scalper replay.

This module is intentionally small and generic so the scalper backtest can
cache the same closed 1m / 5m / 15m candle families used by the live chart
logic instead of reconstructing them from 5-second bars.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cache import ScannerCache  # noqa: E402
from config import ScannerConfig  # noqa: E402
from ibkr_client import IBKRClient  # noqa: E402

log = logging.getLogger("bt_fetch_intraday")
ProgressCb = Optional[Callable[[int, int, str], None]]


@dataclass(frozen=True)
class _TfSpec:
    label: str
    ib_bar_size: str
    cache_get: str
    cache_upsert: str
    cache_coverage: str
    chunk_days: int
    client_id_offset: int


_TF_SPECS: Dict[str, _TfSpec] = {
    "1m": _TfSpec("1m", "1 min", "bars_1m_get", "bars_1m_upsert", "bars_1m_coverage", 10, 41),
    "5m": _TfSpec("5m", "5 mins", "bars_5m_get", "bars_5m_upsert", "bars_5m_coverage", 20, 42),
    "15m": _TfSpec("15m", "15 mins", "bars_15m_get", "bars_15m_upsert", "bars_15m_coverage", 30, 43),
}


def _chunks(start: date, end: date, chunk_days: int) -> list[tuple[date, date]]:
    out: list[tuple[date, date]] = []
    cur_end = end
    while cur_end >= start:
        cur_start = max(start, cur_end - timedelta(days=chunk_days - 1))
        out.append((cur_start, cur_end))
        cur_end = cur_start - timedelta(days=1)
    return out


def _covered(
    coverage: tuple[Optional[datetime], Optional[datetime]],
    chunk_start: date,
    chunk_end: date,
) -> bool:
    existing_min, existing_max = coverage
    if existing_min is None or existing_max is None:
        return False
    return chunk_start >= existing_min.date() and chunk_end <= existing_max.date()


async def _request_bars(
    client: IBKRClient,
    contract,
    spec: _TfSpec,
    end_dt: datetime,
    duration: str,
) -> Optional[pd.DataFrame]:
    end_str = end_dt.strftime("%Y%m%d-%H:%M:%S")
    try:
        bars = await client.ib.reqHistoricalDataAsync(
            contract,
            endDateTime=end_str,
            durationStr=duration,
            barSizeSetting=spec.ib_bar_size,
            whatToShow="TRADES",
            useRTH=True,
            formatDate=2,
            keepUpToDate=False,
        )
    except Exception as e:  # noqa: BLE001
        log.debug(
            "%s request failed for %s end=%s dur=%s: %s",
            spec.label,
            getattr(contract, "symbol", "?"),
            end_str,
            duration,
            e,
        )
        return None
    if not bars:
        return None
    from ib_async import util  # lazy import

    df = util.df(bars)
    if df.empty or "date" not in df.columns:
        return None
    df["date"] = pd.to_datetime(df["date"], utc=True)
    return df.set_index("date").sort_index()


async def fetch_intraday_range(
    *,
    symbol: str,
    start: date,
    end: date,
    timeframe: str,
    cache: Optional[ScannerCache] = None,
    cfg: Optional[ScannerConfig] = None,
    force: bool = False,
    progress_cb: ProgressCb = None,
) -> Dict[str, Any]:
    """Fetch native RTH intraday bars for ``symbol`` into the cache."""
    tf = str(timeframe).lower()
    if tf not in _TF_SPECS:
        raise ValueError(f"unsupported timeframe: {timeframe}")
    if end < start:
        raise ValueError("end must be >= start")

    spec = _TF_SPECS[tf]
    cache = cache or ScannerCache()
    cfg = cfg or ScannerConfig()
    sym = symbol.upper()
    coverage = getattr(cache, spec.cache_coverage)(sym)
    chunks = _chunks(start, end, spec.chunk_days)
    if not force:
        chunks = [c for c in chunks if not _covered(coverage, c[0], c[1])]
    if not chunks:
        log.info("bt_fetch_intraday: %s %s %s..%s already covered", sym, spec.label, start, end)
        return {"symbol": sym, "timeframe": spec.label, "chunks": 0, "bars_new": 0, "skipped": True}

    client = IBKRClient(
        host=cfg.ib_host,
        port=cfg.ib_port,
        client_id=cfg.ib_client_id + spec.client_id_offset,
        market_data_type=cfg.market_data_type,
    )
    log.info("bt_fetch_intraday: %s %s %s..%s chunks=%d", sym, spec.label, start, end, len(chunks))
    await client.connect()
    try:
        contract = await client.qualify_stock(sym)
        if contract is None:
            raise RuntimeError(f"could not qualify {sym}")
        total_new = 0
        for i, (chunk_start, chunk_end) in enumerate(chunks, start=1):
            end_dt = (
                datetime.combine(chunk_end, datetime.min.time(), tzinfo=timezone.utc)
                + timedelta(hours=23, minutes=59)
            )
            duration = f"{min(max((chunk_end - chunk_start).days + 1, 1), spec.chunk_days)} D"
            df = await _request_bars(client, contract, spec, end_dt, duration)
            if df is not None and not df.empty:
                df = df[
                    (df.index >= pd.Timestamp(chunk_start, tz="UTC"))
                    & (df.index <= pd.Timestamp(chunk_end, tz="UTC") + pd.Timedelta(days=1))
                ]
            n = getattr(cache, spec.cache_upsert)(sym, df) if df is not None and not df.empty else 0
            total_new += n
            if progress_cb is not None:
                try:
                    progress_cb(i, len(chunks), f"{sym} {spec.label} bars")
                except Exception:  # noqa: BLE001
                    pass
            log.info("[%d/%d] %s %s %s..%s bars=%d total=%d",
                     i, len(chunks), sym, spec.label, chunk_start, chunk_end, n, total_new)
        return {
            "symbol": sym,
            "timeframe": spec.label,
            "chunks": len(chunks),
            "bars_new": int(total_new),
            "skipped": False,
        }
    finally:
        await client.disconnect()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="SPY")
    parser.add_argument("--start", required=True, help="YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="YYYY-MM-DD")
    parser.add_argument("--timeframe", choices=sorted(_TF_SPECS), required=True)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    summary = asyncio.run(fetch_intraday_range(
        symbol=args.symbol,
        start=date.fromisoformat(args.start),
        end=date.fromisoformat(args.end),
        timeframe=args.timeframe,
        force=bool(args.force),
    ))
    print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
