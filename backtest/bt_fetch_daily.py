"""Batch-fetch 2y daily bars + 1y IV series for the backtest universe.

Usage
-----
Run once, from the repo root, while TWS / IB Gateway is up. Cheap to
re-run: we skip symbols that already have enough history in the cache.

.. code-block:: shell

    python -m backtest.bt_fetch_daily
    python -m backtest.bt_fetch_daily --duration "2 Y" --iv-duration "1 Y"
    python -m backtest.bt_fetch_daily --universe AAPL MSFT NVDA

Design notes
------------
* Reuses :class:`IBKRClient` and its semaphore pattern to keep pacing
  friendly to IBKR's historical-data limits (documented in
  ``ibkr_client.py``).
* Idempotent: a pre-existing ``cache.bars`` row count >= threshold
  short-circuits both the bars and IV request for that symbol. Pass
  ``--force`` to re-pull anyway.
* Prints a one-line-per-symbol progress log so you can tail it while
  the long cold fetch is running.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from typing import Iterable, List

from cache import ScannerCache
from config import ScannerConfig
from ibkr_client import IBKRClient
from universe import BACKTEST_UNIVERSE

log = logging.getLogger("bt_fetch_daily")


# When "2 Y" of daily bars fits in fewer than roughly this many rows,
# we assume the previous fetch was incomplete and re-pull.
# (~252 trading days/year * 2y = ~504 rows, use 450 as a safety margin.)
_MIN_BARS_FOR_SKIP = 450
_MIN_IV_FOR_SKIP = 220


async def _fetch_one(
    client: IBKRClient,
    cache: ScannerCache,
    symbol: str,
    sem: asyncio.Semaphore,
    duration: str,
    iv_duration: str,
    force: bool,
) -> dict:
    """Fetch bars + IV for a single symbol, idempotent. Returns a summary dict."""
    summary = {"symbol": symbol, "bars": 0, "iv": 0, "skipped": False, "error": None}
    try:
        if not force:
            existing_bars = cache.bars_get(symbol)
            existing_iv = cache.iv_get(symbol)
            if len(existing_bars) >= _MIN_BARS_FOR_SKIP and len(existing_iv) >= _MIN_IV_FOR_SKIP:
                summary["skipped"] = True
                summary["bars"] = len(existing_bars)
                summary["iv"] = len(existing_iv)
                return summary

        async with sem:
            contract = await client.qualify_stock(symbol)
            if contract is None:
                summary["error"] = "qualify_failed"
                return summary

            bars_df = await client.historical_bars(
                contract, duration=duration, bar_size="1 day"
            )
            if bars_df is not None and not bars_df.empty:
                summary["bars"] = cache.bars_upsert(symbol, bars_df)

            iv_series = await client.historical_iv(contract, duration=iv_duration)
            if iv_series is not None and not iv_series.empty:
                summary["iv"] = cache.iv_upsert(symbol, iv_series)

    except Exception as e:  # noqa: BLE001 - log & keep going
        summary["error"] = str(e)
    return summary


async def _run(
    symbols: Iterable[str],
    duration: str,
    iv_duration: str,
    force: bool,
    concurrency: int,
) -> None:
    cfg = ScannerConfig()
    cache = ScannerCache()
    client = IBKRClient(
        host=cfg.ib_host,
        port=cfg.ib_port,
        client_id=cfg.ib_client_id,
        market_data_type=cfg.market_data_type,
    )
    sem = asyncio.Semaphore(concurrency)

    await client.connect()
    try:
        syms = list(symbols)
        log.info("bt_fetch_daily: %d symbols, concurrency=%d, duration=%s/%s",
                 len(syms), concurrency, duration, iv_duration)

        tasks = [
            asyncio.create_task(
                _fetch_one(client, cache, s, sem, duration, iv_duration, force)
            )
            for s in syms
        ]

        done_n = 0
        for coro in asyncio.as_completed(tasks):
            res = await coro
            done_n += 1
            if res["error"]:
                log.warning("[%3d/%3d] %-8s ERROR: %s",
                            done_n, len(syms), res["symbol"], res["error"])
            elif res["skipped"]:
                log.info("[%3d/%3d] %-8s skipped (bars=%d, iv=%d cached)",
                         done_n, len(syms), res["symbol"], res["bars"], res["iv"])
            else:
                log.info("[%3d/%3d] %-8s bars=%d iv=%d",
                         done_n, len(syms), res["symbol"], res["bars"], res["iv"])
    finally:
        await client.disconnect()


def main(argv: List[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--universe", nargs="*", default=None,
                   help="Symbols to fetch. Default: SP100 + sector ETFs.")
    p.add_argument("--duration", default="2 Y",
                   help="IBKR durationStr for daily bars. Default: '2 Y'.")
    p.add_argument("--iv-duration", default="2 Y",
                   help="IBKR durationStr for IV series. Default: '2 Y'.")
    p.add_argument("--force", action="store_true",
                   help="Re-fetch even when cache appears complete.")
    p.add_argument("--concurrency", type=int, default=5,
                   help="Max concurrent IBKR historical requests. Default: 5.")
    args = p.parse_args(argv)

    universe = args.universe or BACKTEST_UNIVERSE
    asyncio.run(_run(
        symbols=universe,
        duration=args.duration,
        iv_duration=args.iv_duration,
        force=args.force,
        concurrency=args.concurrency,
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
