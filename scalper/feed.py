"""Streaming SPY feed for the 5-second scalper.

Owns two IBKR subscriptions on SPY:

* ``reqTickByTickData(AllLast)`` — the consolidated tape, used to update
  session VWAP at print resolution.
* ``reqRealTimeBars(5, TRADES)`` — 5-second OHLCV bars (the smallest
  IBKR offers natively), rolled in-memory into 1m and 5m buffers so
  the signal layer can read all three timeframes from one source.

Designed to plug into ``app.py`` lifespan:

    feed = SpyFeed(client, cfg)
    await feed.start()
    ...
    await feed.stop()

State is read-only after that — ``feed.bars_5s``, ``feed.bars_1m``,
``feed.bars_5m`` are growing deques; ``feed.vwap.value`` is the live
session VWAP. PR2's signal engine subscribes via ``on_bar_5s`` /
``on_bar_1m`` / ``on_bar_5m`` callbacks.
"""
from __future__ import annotations

import asyncio
import logging
from collections import deque
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any, Callable, Deque, List, Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:  # py<3.9 — should never hit on this project
    from backports.zoneinfo import ZoneInfo  # type: ignore

from ib_async import Stock

log = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
RTH_OPEN = dtime(9, 30)
RTH_CLOSE = dtime(16, 0)


# --------------------------------------------------------------------------- #
# Data classes
# --------------------------------------------------------------------------- #
@dataclass
class Bar:
    """Normalized OHLCV bar — same shape for 5s, 1m, 5m.

    ``ts`` is the bar END timestamp in ET. For 5s bars it comes straight
    from IBKR; for 1m/5m rollups it is the close of the bucket the
    underlying 5s bars fell into.
    """
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    wap: Optional[float] = None
    count: Optional[int] = None


@dataclass
class SessionVWAP:
    """Per-RTH-session volume-weighted average price.

    Resets each new ET trading date at first update. Pre-market /
    post-market prints are intentionally ignored so VWAP reflects RTH
    auction prices only.
    """
    pv_sum: float = 0.0
    vol_sum: float = 0.0
    session_date: Optional[Any] = None  # datetime.date

    @property
    def value(self) -> Optional[float]:
        if self.vol_sum <= 0:
            return None
        return self.pv_sum / self.vol_sum

    def _reset_if_new_session(self, now_et: datetime) -> None:
        d = now_et.date()
        if self.session_date != d:
            self.pv_sum = 0.0
            self.vol_sum = 0.0
            self.session_date = d

    def update(self, price: float, size: float, now_et: datetime) -> None:
        if size <= 0 or price <= 0:
            return
        self._reset_if_new_session(now_et)
        t = now_et.time()
        if t < RTH_OPEN or t >= RTH_CLOSE:
            return
        self.pv_sum += price * size
        self.vol_sum += size


# --------------------------------------------------------------------------- #
# Feed
# --------------------------------------------------------------------------- #
def _to_et(ts: datetime) -> datetime:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(ET)


class SpyFeed:
    """SPY tape + 5s real-time bars + in-memory 1m/5m rollups."""

    def __init__(
        self,
        client,                 # IBKRClient
        *,
        symbol: str = "SPY",
        exchange: str = "SMART",
        currency: str = "USD",
        buf_5s: int = 720,
        buf_1m: int = 240,
        buf_5m: int = 156,
        store=None,             # Optional ScalperStore for persistence
        native_1m_bars_enabled: bool = True,
        native_1m_duration: str = "1 D",
        native_1m_use_rth: bool = True,
    ) -> None:
        self.client = client
        self._stock = Stock(symbol, exchange, currency)
        self._tape_ticker = None
        self._rt_bars = None
        self._native_1m_bars = None
        self._native_1m_handler = None

        self.symbol = symbol
        self.vwap = SessionVWAP()
        self.store = store
        self.native_1m_bars_enabled = bool(native_1m_bars_enabled)
        self.native_1m_duration = native_1m_duration or "1 D"
        self.native_1m_use_rth = bool(native_1m_use_rth)
        self._native_1m_active = False

        self.bars_5s: Deque[Bar] = deque(maxlen=buf_5s)
        self.bars_1m: Deque[Bar] = deque(maxlen=buf_1m)
        self.bars_5m: Deque[Bar] = deque(maxlen=buf_5m)

        self._cur_1m: Optional[Bar] = None
        self._cur_5m: Optional[Bar] = None
        self._native_cur_1m: Optional[Bar] = None
        self._last_native_1m_emit_ts: Optional[datetime] = None
        self._tick_cur_1m: Optional[Bar] = None
        self._tick_cur_1m_bucket: Optional[int] = None

        self._on_bar_5s: List[Callable[[Bar], None]] = []
        self._on_bar_1m: List[Callable[[Bar], None]] = []
        self._on_bar_5m: List[Callable[[Bar], None]] = []
        self._on_tick: List[Callable[[float, float, datetime], None]] = []

        self._started = False
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        async with self._lock:
            if self._started:
                return
            try:
                await self.client.ib.qualifyContractsAsync(self._stock)
            except Exception as e:  # noqa: BLE001
                log.warning("SPY qualifyContracts failed: %s", e)

            self._tape_ticker = self.client.subscribe_tick_by_tick(
                self._stock, tick_type="AllLast"
            )
            self._tape_ticker.updateEvent += self._on_tape_update

            self._rt_bars = self.client.subscribe_realtime_bars(
                self._stock, bar_size=5, what_to_show="TRADES", use_rth=False
            )
            self._rt_bars.updateEvent += self._on_rt_bar_update
            if self.native_1m_bars_enabled:
                await self._start_native_1m_bars()

            self._started = True
            log.info(
                "SpyFeed started — tape + 5s bars on %s (clientId=%s)",
                self.symbol, self.client.client_id,
            )

    async def stop(self) -> None:
        async with self._lock:
            if not self._started:
                return
            self.client.cancel_tick_by_tick(self._stock, "AllLast")
            if self._rt_bars is not None:
                self.client.cancel_realtime_bars(self._rt_bars)
            if self._native_1m_bars is not None:
                try:
                    if self._native_1m_handler is not None:
                        self._native_1m_bars.updateEvent -= self._native_1m_handler
                except Exception:  # noqa: BLE001
                    pass
                try:
                    self.client.ib.cancelHistoricalData(self._native_1m_bars)
                except Exception as e:  # noqa: BLE001
                    log.debug("cancel native 1m historical bars failed: %s", e)
            self._tape_ticker = None
            self._rt_bars = None
            self._native_1m_bars = None
            self._native_1m_handler = None
            self._native_1m_active = False
            self._started = False
            log.info("SpyFeed stopped")

    # ------------------------------------------------------------------ #
    # subscriptions
    # ------------------------------------------------------------------ #
    def on_bar_5s(self, cb: Callable[[Bar], None]) -> Callable[[Bar], None]:
        self._on_bar_5s.append(cb)
        return cb

    def on_bar_1m(self, cb: Callable[[Bar], None]) -> Callable[[Bar], None]:
        self._on_bar_1m.append(cb)
        return cb

    def on_bar_5m(self, cb: Callable[[Bar], None]) -> Callable[[Bar], None]:
        self._on_bar_5m.append(cb)
        return cb

    def on_tick(
        self, cb: Callable[[float, float, datetime], None]
    ) -> Callable[[float, float, datetime], None]:
        self._on_tick.append(cb)
        return cb

    # ------------------------------------------------------------------ #
    # IB event handlers
    # ------------------------------------------------------------------ #
    def _on_tape_update(self, ticker) -> None:
        ticks = list(getattr(ticker, "tickByTicks", []) or [])
        for t in ticks:
            try:
                price = float(getattr(t, "price", 0) or 0)
                size = float(getattr(t, "size", 0) or 0)
                ts = getattr(t, "time", None)
            except Exception:  # noqa: BLE001
                continue
            if ts is None or price <= 0:
                continue
            now_et = _to_et(ts)
            self.vwap.update(price, size, now_et)
            self._update_tick_current_1m(price, size, now_et)
            for cb in self._on_tick:
                try:
                    cb(price, size, now_et)
                except Exception:  # noqa: BLE001
                    log.exception("on_tick callback failed")

    def _on_rt_bar_update(self, bars, has_new_bar: bool) -> None:
        # ``bars`` is a RealTimeBarList; the most recently CLOSED bar is
        # the last entry whenever ``has_new_bar`` is True.
        if not has_new_bar or not bars:
            return
        rt = bars[-1]
        try:
            ts_et = _to_et(rt.time)
            bar = Bar(
                ts=ts_et,
                open=float(rt.open_),
                high=float(rt.high),
                low=float(rt.low),
                close=float(rt.close),
                volume=float(rt.volume or 0),
                wap=float(rt.wap) if getattr(rt, "wap", None) else None,
                count=int(rt.count or 0),
            )
        except Exception as e:  # noqa: BLE001
            log.warning("bad real-time bar from IBKR (%s); skipped", e)
            return

        self.bars_5s.append(bar)
        for cb in self._on_bar_5s:
            try:
                cb(bar)
            except Exception:  # noqa: BLE001
                log.exception("on_bar_5s callback failed")

        # Rollups: 1m and 5m share the same algorithm, just different period.
        if not self._native_1m_active:
            self._roll(bar, period_seconds=60, attr="_cur_1m",
                       dst=self.bars_1m, cbs=self._on_bar_1m, timeframe="1m")
        self._roll(bar, period_seconds=300, attr="_cur_5m",
                   dst=self.bars_5m, cbs=self._on_bar_5m, timeframe="5m")

    async def _start_native_1m_bars(self) -> None:
        """Use IBKR's native chart bars for completed 1m candles.

        Rolling 1m bars locally from 5s real-time bars is useful as a
        fallback, but it can differ from the IBKR chart. The native
        historical keepUpToDate stream uses the same bar family as the
        chart window and gives us canonical completed 1m candles.
        """
        try:
            bars = await self.client.ib.reqHistoricalDataAsync(
                self._stock,
                endDateTime="",
                durationStr=self.native_1m_duration,
                barSizeSetting="1 min",
                whatToShow="TRADES",
                useRTH=self.native_1m_use_rth,
                formatDate=1,
                keepUpToDate=True,
            )
        except Exception as e:  # noqa: BLE001
            self._native_1m_active = False
            log.warning("native 1m keepUpToDate failed; falling back to 5s rollup: %s", e)
            return

        if bars is None:
            self._native_1m_active = False
            return

        # Seed the read-only feed buffer without replaying callbacks. The
        # engine has its own historical seed, so callbacks should only fire
        # for newly completed live bars.
        for raw in list(bars[:-1]):
            bar = self._ib_1m_bar(raw)
            if bar is not None:
                self._append_or_replace(self.bars_1m, bar)
        if bars:
            self._native_cur_1m = self._ib_1m_bar(bars[-1])

        def _handler(bars_obj, has_new_bar: bool) -> None:
            self._on_native_1m_update(bars_obj, has_new_bar)

        bars.updateEvent += _handler
        self._native_1m_bars = bars
        self._native_1m_handler = _handler
        self._native_1m_active = True
        log.info(
            "native 1m keepUpToDate subscribed: %s bars=%d useRTH=%s",
            self.symbol,
            len(bars),
            self.native_1m_use_rth,
        )

    def _on_native_1m_update(self, bars, has_new_bar: bool) -> None:
        if not bars:
            return
        current = self._ib_1m_bar(bars[-1])
        if current is not None:
            self._native_cur_1m = current
        if not has_new_bar or len(bars) < 2:
            return
        completed = self._ib_1m_bar(bars[-2])
        if completed is None:
            return
        self._append_or_replace(self.bars_1m, completed)
        if self.store is not None:
            try:
                self.store.save_bar(completed, "1m", self.symbol)
            except Exception:  # noqa: BLE001
                log.exception("persist native 1m bar failed")
        if (
            self._last_native_1m_emit_ts is not None
            and completed.ts <= self._last_native_1m_emit_ts
        ):
            return
        self._last_native_1m_emit_ts = completed.ts
        for cb in self._on_bar_1m:
            try:
                cb(completed)
            except Exception:  # noqa: BLE001
                log.exception("native 1m callback failed")

    def _ib_1m_bar(self, raw) -> Optional[Bar]:
        try:
            ts = getattr(raw, "date", None)
            if ts is None:
                return None
            if hasattr(ts, "to_pydatetime"):
                ts_py = ts.to_pydatetime()
            elif isinstance(ts, datetime):
                ts_py = ts
            else:
                text = str(ts)
                try:
                    ts_py = datetime.fromisoformat(text)
                except ValueError:
                    ts_py = datetime.strptime(text, "%Y%m%d %H:%M:%S")
            if ts_py.tzinfo is None:
                ts_py = ts_py.replace(tzinfo=ET)
            ts_et = ts_py.astimezone(ET) + timedelta(minutes=1)
            return Bar(
                ts=ts_et,
                open=float(getattr(raw, "open")),
                high=float(getattr(raw, "high")),
                low=float(getattr(raw, "low")),
                close=float(getattr(raw, "close")),
                volume=float(getattr(raw, "volume", 0.0) or 0.0),
                wap=(
                    float(getattr(raw, "wap"))
                    if getattr(raw, "wap", None) is not None else None
                ),
                count=(
                    int(getattr(raw, "count"))
                    if getattr(raw, "count", None) is not None else None
                ),
            )
        except Exception as e:  # noqa: BLE001
            log.debug("bad native 1m bar from IBKR (%s); skipped", e)
            return None

    def _append_or_replace(self, dst: Deque[Bar], bar: Bar) -> None:
        items = list(dst)
        for i, existing in enumerate(items):
            if existing.ts == bar.ts:
                items[i] = bar
                break
        else:
            items.append(bar)
        items.sort(key=lambda b: b.ts)
        maxlen = dst.maxlen
        if maxlen is not None and len(items) > maxlen:
            items = items[-maxlen:]
        dst.clear()
        dst.extend(items)

    def _roll(
        self,
        src: Bar,
        *,
        period_seconds: int,
        attr: str,
        dst: Deque[Bar],
        cbs: List[Callable[[Bar], None]],
        timeframe: str = "",
    ) -> None:
        cur: Optional[Bar] = getattr(self, attr)
        bucket = int(src.ts.timestamp()) // period_seconds
        if cur is None or int(cur.ts.timestamp()) // period_seconds != bucket:
            # Close the previous bucket, persist it, and emit it.
            if cur is not None:
                dst.append(cur)
                if self.store is not None and timeframe:
                    try:
                        self.store.save_bar(cur, timeframe, self.symbol)
                    except Exception:  # noqa: BLE001
                        log.exception("persist bar (%s) failed", timeframe)
                for cb in cbs:
                    try:
                        cb(cur)
                    except Exception:  # noqa: BLE001
                        log.exception("rollup callback failed")
            # Start a new bucket; ts is the bucket end (start + period).
            bucket_end = datetime.fromtimestamp(
                (bucket + 1) * period_seconds, tz=ET
            )
            cur = Bar(
                ts=bucket_end,
                open=src.open,
                high=src.high,
                low=src.low,
                close=src.close,
                volume=src.volume,
                wap=None,
                count=src.count,
            )
        else:
            cur.high = max(cur.high, src.high)
            cur.low = min(cur.low, src.low)
            cur.close = src.close
            cur.volume += src.volume
            if src.count is not None:
                cur.count = (cur.count or 0) + src.count
        setattr(self, attr, cur)

    def _update_tick_current_1m(
        self,
        price: float,
        size: float,
        ts_et: datetime,
    ) -> None:
        bucket = int(ts_et.timestamp()) // 60
        if self._tick_cur_1m is None or self._tick_cur_1m_bucket != bucket:
            bucket_end = datetime.fromtimestamp((bucket + 1) * 60, tz=ET)
            self._tick_cur_1m = Bar(
                ts=bucket_end,
                open=price,
                high=price,
                low=price,
                close=price,
                volume=max(size, 0.0),
                wap=None,
                count=1,
            )
            self._tick_cur_1m_bucket = bucket
            return

        cur = self._tick_cur_1m
        cur.high = max(cur.high, price)
        cur.low = min(cur.low, price)
        cur.close = price
        cur.volume += max(size, 0.0)
        cur.count = (cur.count or 0) + 1

    # ------------------------------------------------------------------ #
    # read API (for /api/scalper/state and PR2 signal engine)
    # ------------------------------------------------------------------ #
    @property
    def running(self) -> bool:
        return self._started

    def current_1m_bar(self) -> Optional[Bar]:
        """Return the currently forming 1-minute bar, if any.

        Completed 1m bars still come from IBKR's native chart stream when it is
        enabled. For the visible in-progress candle, merge in the tick-built bar
        so the chart follows the live SPY tape instead of waiting on the slower
        historical keepUpToDate update.
        """
        cur = self._native_cur_1m if self._native_1m_active else self._cur_1m
        tick = self._tick_cur_1m
        if tick is None:
            return cur
        if cur is None:
            return tick
        if tick.ts != cur.ts:
            return tick if tick.ts > cur.ts else cur
        return Bar(
            ts=cur.ts,
            open=cur.open,
            high=max(cur.high, tick.high),
            low=min(cur.low, tick.low),
            close=tick.close,
            volume=max(cur.volume, tick.volume),
            wap=cur.wap,
            count=max(cur.count or 0, tick.count or 0),
        )

    def warmup_from_store(self, *, session_date: str) -> dict:
        """Pre-populate ``bars_1m`` / ``bars_5m`` from the persistence
        store for the given ET trading date. Returns a small summary
        dict with how many rows were loaded so callers can log it.

        Bars are inserted in chronological order so callbacks like the
        engine's bias EMA can be replayed via :meth:`replay_warmup` if
        the caller wants to seed downstream indicators with the same
        history.
        """
        out = {"1m": 0, "5m": 0}
        if self.store is None:
            return out
        try:
            for tf, dst in (("1m", self.bars_1m), ("5m", self.bars_5m)):
                rows = self.store.load_bars(
                    session_date=session_date, symbol=self.symbol, timeframe=tf,
                )
                for r in rows:
                    try:
                        ts = datetime.fromisoformat(r["ts"])
                    except Exception:  # noqa: BLE001
                        continue
                    dst.append(Bar(
                        ts=ts,
                        open=float(r["open"]),
                        high=float(r["high"]),
                        low=float(r["low"]),
                        close=float(r["close"]),
                        volume=float(r["volume"] or 0),
                        wap=r.get("wap"),
                        count=r.get("count"),
                    ))
                out[tf] = len(rows)
            log.info(
                "SpyFeed warmup from store: 1m=%d 5m=%d (session=%s)",
                out["1m"], out["5m"], session_date,
            )
        except Exception:  # noqa: BLE001
            log.exception("SpyFeed warmup_from_store failed")
        return out

    def replay_warmup(self) -> None:
        """Fire the registered ``on_bar_5m`` callbacks for every restored
        5m bar so downstream indicators (like the engine's bias EMA) get
        a chance to rebuild their state from yesterday's ticks.

        ``on_bar_1m`` is *not* replayed by default — most consumers care
        about the bars themselves, not state-machine recapture, and the
        chart endpoint reads the deque directly. Callers that DO want a
        1m replay can iterate ``feed.bars_1m`` themselves.
        """
        for bar in list(self.bars_5m):
            for cb in self._on_bar_5m:
                try:
                    cb(bar)
                except Exception:  # noqa: BLE001
                    log.exception("replay 5m callback failed")

    def state_summary(self) -> dict:
        last5s = self.bars_5s[-1] if self.bars_5s else None
        return {
            "running": self._started,
            "symbol": self.symbol,
            "vwap": self.vwap.value,
            "vwap_session": (
                self.vwap.session_date.isoformat()
                if self.vwap.session_date else None
            ),
            "last_5s_close": last5s.close if last5s else None,
            "last_5s_ts": last5s.ts.isoformat() if last5s else None,
            "buffers": {
                "5s": len(self.bars_5s),
                "1m": len(self.bars_1m),
                "5m": len(self.bars_5m),
            },
            "bar_source_1m": (
                "ibkr_historical_keepuptodate"
                if self._native_1m_active else "local_5s_rollup"
            ),
        }
