"""Lightweight scheduler for automatic swing-scan refreshes.

Why this exists
---------------
A swing-options scanner's candidate quality mostly depends on *daily*
structure (trend, RSI band, support / resistance, IV rank, earnings
distance) — none of those change meaningfully every 5 minutes. So the
right cadence is:

- select new candidates a handful of times per day (e.g. premarket,
  mid-morning, lunch, mid-afternoon, one near close);
- evaluate trigger conditions on every completed 5-minute bar.

This module handles the first half. The intraday trigger engine handles
the second.

Design notes
------------
- Times are expressed as HH:MM strings in ``America/New_York`` and
  parsed from ``ScannerConfig.scheduler_times``.
- The loop computes ``next_run`` each iteration and awaits on the stop
  event with that timeout so the task can be cancelled cleanly.
- A single module-level ``SCAN_LOCK`` is shared with the FastAPI
  ``POST /api/scan`` endpoint. Whichever path acquires it first runs;
  the other waits. IBKR would reject a second connection with the same
  ``clientId`` otherwise.
- Weekends are skipped when ``scheduler_skip_weekends=True`` (default).
  Holidays aren't explicitly detected — a scheduled scan on a holiday
  just produces the same result the manual path would: historical bars
  from the last open day, quickly.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import List, Optional, Tuple

try:
    import pytz
    _NY = pytz.timezone("America/New_York")
except Exception:  # noqa: BLE001
    pytz = None
    _NY = None

from cache import ScannerCache
from config import ScannerConfig
from latest_store import set_latest
from main import load_universe
from scanner import run_scan

log = logging.getLogger(__name__)

# Shared between the scheduler and the manual FastAPI scan endpoint so
# two scans never collide on the same IBKR clientId.
SCAN_LOCK: asyncio.Lock = asyncio.Lock()


def _parse_hhmm(raw: str) -> List[time]:
    out: List[time] = []
    for tok in (raw or "").split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            h, m = tok.split(":")
            out.append(time(int(h), int(m)))
        except ValueError:
            log.warning("scheduler: ignoring malformed time %r", tok)
    out.sort()
    return out


def _now_ny() -> datetime:
    if _NY is None:
        # Fall back to local time — not ideal but the scheduler still runs.
        return datetime.now()
    return datetime.now(_NY)


def _next_run_after(now_ny: datetime, slots: List[time], skip_weekends: bool) -> Optional[datetime]:
    if not slots:
        return None
    # Search forward up to 7 days for the next valid slot.
    today = now_ny.date()
    for day_offset in range(0, 8):
        d = today + timedelta(days=day_offset)
        if skip_weekends and d.weekday() >= 5:
            continue
        for t in slots:
            # Build a tz-aware datetime in NY.
            naive = datetime.combine(d, t)
            if _NY is not None:
                dt = _NY.localize(naive)
            else:
                dt = naive
            if dt > now_ny:
                return dt
    return None


@dataclass
class SchedulerStatus:
    enabled: bool = False
    running: bool = False
    times: List[str] = field(default_factory=list)
    skip_weekends: bool = True
    next_run_at: Optional[str] = None
    last_run_started_at: Optional[str] = None
    last_run_finished_at: Optional[str] = None
    last_run_ok: Optional[bool] = None
    last_run_symbols: int = 0
    last_run_error: Optional[str] = None
    runs_done: int = 0

    def as_dict(self) -> dict:
        return self.__dict__.copy()


class ScannerScheduler:
    def __init__(self, cfg: ScannerConfig, cache: Optional[ScannerCache]) -> None:
        self.cfg = cfg
        self.cache = cache
        self._slots: List[time] = _parse_hhmm(cfg.scheduler_times)
        self.status = SchedulerStatus(
            enabled=cfg.scheduler_enabled,
            times=[t.strftime("%H:%M") for t in self._slots],
            skip_weekends=cfg.scheduler_skip_weekends,
        )
        self._task: Optional[asyncio.Task] = None
        self._stop_evt: asyncio.Event = asyncio.Event()
        self._last_successful_run: Optional[datetime] = None

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        if not self.cfg.scheduler_enabled or not self._slots:
            self.status.running = False
            return
        self._stop_evt.clear()
        self._task = asyncio.create_task(self._run(), name="scanner-scheduler")
        self.status.running = True
        log.info("ScannerScheduler started (times=%s, skip_wknd=%s)",
                 self.status.times, self.status.skip_weekends)

    async def stop(self) -> None:
        self._stop_evt.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except asyncio.TimeoutError:
                self._task.cancel()
        self._task = None
        self.status.running = False

    # ------------------------------------------------------------------ #
    # public: manual kick
    # ------------------------------------------------------------------ #
    async def run_now(self) -> None:
        """Force an immediate scan, respecting the shared SCAN_LOCK."""
        await self._do_scan(reason="manual")

    # ------------------------------------------------------------------ #
    # main loop
    # ------------------------------------------------------------------ #
    async def _run(self) -> None:
        try:
            while not self._stop_evt.is_set():
                nxt = _next_run_after(_now_ny(), self._slots, self.cfg.scheduler_skip_weekends)
                if nxt is None:
                    self.status.next_run_at = None
                    # Nothing scheduled (no slots?) — idle indefinitely.
                    try:
                        await asyncio.wait_for(self._stop_evt.wait(), timeout=3600)
                    except asyncio.TimeoutError:
                        pass
                    continue

                self.status.next_run_at = nxt.isoformat(timespec="seconds")
                sleep_s = max(1.0, (nxt - _now_ny()).total_seconds())
                log.info("scheduler: next run at %s (in %.0fs)", self.status.next_run_at, sleep_s)

                try:
                    await asyncio.wait_for(self._stop_evt.wait(), timeout=sleep_s)
                    # Stop requested while sleeping -> exit.
                    break
                except asyncio.TimeoutError:
                    pass  # woke up at (or just after) the scheduled time

                # Minimum-gap guard.
                if self._last_successful_run is not None:
                    gap = (datetime.now(timezone.utc) - self._last_successful_run).total_seconds()
                    if gap < self.cfg.scheduler_min_gap_seconds:
                        log.info("scheduler: skipping run, only %.0fs since last (min gap %d)",
                                 gap, self.cfg.scheduler_min_gap_seconds)
                        continue

                await self._do_scan(reason=f"scheduled@{nxt.strftime('%H:%M')}")
        finally:
            self.status.running = False

    # ------------------------------------------------------------------ #
    # execute one scan
    # ------------------------------------------------------------------ #
    async def _do_scan(self, reason: str) -> None:
        started = datetime.now(timezone.utc)
        self.status.last_run_started_at = started.isoformat(timespec="seconds")
        self.status.last_run_error = None
        ok = False
        n_syms = 0
        try:
            symbols = load_universe(self.cfg.scheduler_universe_file)
            n_syms = len(symbols)
            async with SCAN_LOCK:  # waits if a manual /api/scan is in flight
                log.info("scheduler: running scan (%s) on %d symbols", reason, n_syms)
                df = await run_scan(
                    symbols,
                    self.cfg,
                    progress_cb=None,
                    force_refresh=False,
                    db_cache=self.cache,
                )
            # Publish the latest scan for the UI (so browsers that didn't
            # issue the scan still see the fresh candidate tables).
            set_latest(
                df,
                source="scheduled",
                cfg_summary={
                    "scan_mode": self.cfg.scan_mode,
                    "primary_iv_lookback_weeks": self.cfg.primary_iv_lookback_weeks,
                    "overbought_rsi": self.cfg.overbought_rsi,
                    "oversold_rsi": self.cfg.oversold_rsi,
                    "sr_proximity_pct": self.cfg.sr_proximity_pct,
                    "max_iv_rank_for_buying": self.cfg.max_iv_rank_for_buying,
                    "reason": reason,
                },
            )
            ok = True
            self._last_successful_run = datetime.now(timezone.utc)
        except Exception as e:  # noqa: BLE001
            log.exception("scheduler: scan failed: %s", e)
            self.status.last_run_error = str(e)
        finally:
            self.status.last_run_finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self.status.last_run_ok = ok
            self.status.last_run_symbols = n_syms
            if ok:
                self.status.runs_done += 1
