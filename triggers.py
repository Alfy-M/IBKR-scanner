"""Intraday trigger engine (v2).

What's new vs v1
----------------

1. **Completed-bar confirmation** via `reqHistoricalData(..., keepUpToDate=True)`
   and ``bars.updateEvent``. Triggers are evaluated only on the bar that
   *just closed*, never on the still-forming partial bar.
   A polling fallback (historical-only) is kept for environments where
   streaming isn't available; controlled by
   ``ScannerConfig.trigger_use_keepuptodate``.

2. **Explicit state machine** per ``(symbol, side)``:

       NEW  ──tag────►  ARMED  ──confirm───►  TRIGGERED  ──wait──►  COOLDOWN
        ▲                 │                        │                    │
        └─(arm-window expired)─                    └─re-arm on new tag──┘
                  any ──level break (≥ X ATR)──► INVALIDATED

   State persists to the ``watchlist`` table (new columns ``state``,
   ``state_at``, ``state_reason``) so the UI reflects the current
   lifecycle and operator actions can reason about it.

3. **Stricter quality filters** (all configurable):
     - ATR-reclaim buffer: close must be ≥ ``k × ATR(5m)`` beyond the level.
     - Relative-volume gate: last bar volume ≥ ``k × 20-bar avg``.
     - N-bar confirmation: ``trigger_confirm_bars`` consecutive confirming bars.
     - Level-break invalidation: close past level by ≥ ``k × ATR`` => INVALIDATED.

4. **Live execution re-check at fire time**: just before sending the
   Telegram alert, the engine re-pulls an ATM ~35-DTE option snapshot
   via the shared IBKR client so the message contains fresh
   bid/ask/mid/spread%/IV plus an explicit invalidation level.

5. **Opening / closing minute gates** (``TRIGGER_SKIP_FIRST_N_MINUTES``,
   ``TRIGGER_SKIP_LAST_N_MINUTES``) filter out the worst opening-drive
   and closing-imbalance bars.

6. **HTML escaping** on every dynamic Telegram field so stray ``<`` /
   ``>`` / ``&`` in tickers or reason strings can't break parse mode.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import pandas as pd

try:
    import pytz
    _NY = pytz.timezone("America/New_York")
except Exception:  # noqa: BLE001
    pytz = None
    _NY = None

from cache import ScannerCache
from config import ScannerConfig
from ibkr_client import IBKRClient, OptionSnapshot
from indicators import atr as atr_indicator, rsi as rsi_indicator
from telegram_client import TelegramClient, escape_html

log = logging.getLogger(__name__)


# ===========================================================================
# Status & state objects
# ===========================================================================
@dataclass
class EngineStatus:
    running: bool = False
    connected: bool = False
    mode: str = "keepUpToDate"
    last_tick_at: Optional[str] = None
    last_tick_symbols: int = 0
    ticks_done: int = 0
    alerts_total: int = 0
    error: Optional[str] = None
    telegram_active: bool = False
    rth_only: bool = True
    bar_size: str = "5 mins"
    # Populated after each completed-bar evaluation: the newest bar end
    # timestamp the engine has seen across all watched symbols. Used by
    # /api/health to decide if the live-bar stream is fresh or stale.
    newest_bar_ts: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return self.__dict__.copy()


STATES = ("NEW", "ARMED", "TRIGGERED", "COOLDOWN", "INVALIDATED")


@dataclass
class SymbolState:
    symbol: str
    side: str                              # 'call' | 'put'
    level: float                           # initial trigger level locked at NEW
    state: str = "NEW"
    state_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    armed_at_bar_ts: Optional[pd.Timestamp] = None
    last_confirm_count: int = 0
    last_trigger_at: Optional[datetime] = None
    cooldown_until: Optional[datetime] = None
    invalidation_level: Optional[float] = None
    last_reason: Optional[str] = None
    scan_run_id: Optional[int] = None
    # Cached for alert context.
    trend_label: Optional[str] = None
    score: Optional[float] = None
    iv_rank_primary: Optional[float] = None
    days_to_earnings: Optional[int] = None
    # Bar timestamp of the last completed bar we've already evaluated,
    # so the keepUpToDate handler doesn't re-evaluate the same bar.
    last_evaluated_bar_ts: Optional[pd.Timestamp] = None
    # Snapshot of which trigger gates passed/failed on the most recent
    # evaluation; consumed by the UI ("why hasn't this fired yet?").
    last_gates: Optional[Dict[str, Any]] = None

    # --- Per-strategy trigger routing ---
    # Which intraday playbook applies to this watchlist entry:
    #   "pullback" — tag nearest S/R + reclaim close (legacy).
    #   "breakout" — retest of prior 20d high/low + hold-above on vol.
    #   "squeeze"  — close through Bollinger band + volatility expansion.
    # The choice drives which gates in _bar_tagged_level / _is_confirmation_bar
    # / _is_level_broken are active.
    kind: str = "pullback"

    # Second reference level. For "squeeze" this is the OPPOSITE band
    # (a close through it invalidates the watched side because volatility
    # released in the wrong direction). For "pullback" / "breakout" it is
    # None.
    level_alt: Optional[float] = None

    # Daily ATR in price units, captured at scan time. Used as a fallback
    # to size the "breakout retest" window before live 5m ATR is
    # available.
    atr_abs_daily: Optional[float] = None

    # --- Quality re-check data (live sector RS / P/C gate) ---
    # Captured at scan time and used by the confirmation step to block
    # a fire if the market-wide context has moved against the trade
    # since the watchlist was built.
    sector_etf: Optional[str] = None
    sector_rank: Optional[int] = None
    sector_total: Optional[int] = None
    pc_volume_ratio: Optional[float] = None  # at scan time; live value re-checked at fire
    pc_oi_ratio: Optional[float] = None
    bb_pctl: Optional[float] = None          # bandwidth percentile at scan time


def _parse_ts_maybe(raw: Any) -> Optional[pd.Timestamp]:
    if raw is None or raw == "":
        return None
    try:
        return pd.to_datetime(raw)
    except Exception:  # noqa: BLE001
        return None


def _parse_dt_maybe(raw: Any) -> Optional[datetime]:
    if raw is None or raw == "":
        return None
    try:
        dt = datetime.fromisoformat(str(raw))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:  # noqa: BLE001
        return None


def _ts_iso(ts: Optional[pd.Timestamp]) -> Optional[str]:
    if ts is None:
        return None
    try:
        return pd.Timestamp(ts).isoformat()
    except Exception:  # noqa: BLE001
        return None


def _dt_iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    try:
        return dt.isoformat(timespec="seconds")
    except Exception:  # noqa: BLE001
        return None


# ===========================================================================
# Helpers
# ===========================================================================
def _ny_now():
    return datetime.now(_NY) if _NY else datetime.now(timezone.utc)


def _in_rth_now(skip_first: int = 0, skip_last: int = 0) -> bool:
    """Weekday 09:30-16:00 ET, with optional opening/closing minute buffers."""
    if _NY is None:
        return True
    now = datetime.now(_NY)
    if now.weekday() >= 5:
        return False
    mins = now.hour * 60 + now.minute
    open_mins = 9 * 60 + 30 + max(0, skip_first)
    close_mins = 16 * 60 - max(0, skip_last)
    return open_mins <= mins < close_mins


def _fmt_num(v: Optional[float], digits: int = 2) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "-"
    try:
        return f"{float(v):.{digits}f}"
    except Exception:  # noqa: BLE001
        return "-"


def _fmt_pct(v: Optional[float], digits: int = 2) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "-"
    try:
        return f"{float(v) * 100:.{digits}f}%"
    except Exception:  # noqa: BLE001
        return "-"


# ===========================================================================
# TriggerEngine
# ===========================================================================
class TriggerEngine:
    def __init__(
        self,
        cfg: ScannerConfig,
        cache: ScannerCache,
        telegram: TelegramClient,
    ) -> None:
        self.cfg = cfg
        self.cache = cache
        self.tg = telegram
        self.status = EngineStatus(
            telegram_active=telegram.active,
            rth_only=cfg.trigger_rth_only,
            bar_size=cfg.trigger_bar_size,
            mode="keepUpToDate" if cfg.trigger_use_keepuptodate else "polling",
        )
        self._task: Optional[asyncio.Task] = None
        self._stop_evt: asyncio.Event = asyncio.Event()
        self._client: Optional[IBKRClient] = None

        # Per-(symbol, side) state.
        self._states: Dict[tuple, SymbolState] = {}

        # Streaming subscriptions (keepUpToDate): {symbol -> (contract, BarDataList)}
        self._subs: Dict[str, tuple] = {}
        # Avoid stacking async handlers: one in-flight evaluation per symbol.
        self._sym_busy: Dict[str, bool] = {}
        # Protect state mutations from concurrent updateEvents.
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ #
    # public
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        if not self.cfg.triggers_enabled:
            return
        self._stop_evt.clear()
        self.status.mode = "keepUpToDate" if self.cfg.trigger_use_keepuptodate else "polling"
        self._task = asyncio.create_task(self._run(), name="trigger-engine")
        self.status.running = True
        log.info("TriggerEngine started (%s)", self.status.mode)

    async def stop(self) -> None:
        self._stop_evt.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except asyncio.TimeoutError:
                self._task.cancel()
        self._task = None
        await self._teardown_subs()
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self._client = None
        self.status.running = False
        self.status.connected = False
        log.info("TriggerEngine stopped")

    def states_snapshot(self) -> List[Dict[str, Any]]:
        out = []
        for (sym, side), st in self._states.items():
            out.append({
                "symbol": sym,
                "side": side,
                "state": st.state,
                "state_at": st.state_at.isoformat(timespec="seconds"),
                "level": st.level,
                "confirm_count": st.last_confirm_count,
                "reason": st.last_reason,
                "last_evaluated_bar": (
                    st.last_evaluated_bar_ts.isoformat() if st.last_evaluated_bar_ts is not None else None
                ),
                "invalidation_level": st.invalidation_level,
                # Per-gate diagnostics for the most recently evaluated
                # 5m bar — lets the UI show "missing: bullish candle,
                # RSI rising" for candidates that are stuck in ARMED.
                "last_gates": st.last_gates,
                # Strategy-specific routing so the UI can show e.g. a
                # "breakout retest" pill and label the trigger level
                # correctly ("upper band 103.20" vs "support 91.46").
                "kind": st.kind,
                "level_alt": st.level_alt,
                "sector_etf": st.sector_etf,
                "sector_rank": st.sector_rank,
                "sector_total": st.sector_total,
                "pc_volume_ratio": st.pc_volume_ratio,
                "bb_pctl": st.bb_pctl,
            })
        return out

    # ------------------------------------------------------------------ #
    # lifecycle loop
    # ------------------------------------------------------------------ #
    async def _run(self) -> None:
        try:
            while not self._stop_evt.is_set():
                try:
                    await self._ensure_connected()
                    await self._sync_watchlist()
                    self.status.ticks_done += 1
                    self.status.last_tick_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    self.status.last_tick_symbols = len(self._subs) if self.cfg.trigger_use_keepuptodate else len(self._states)
                    self.status.error = None

                    if not self.cfg.trigger_use_keepuptodate:
                        # Polling fallback: evaluate each symbol right now.
                        await self._polling_pass()
                except Exception as e:  # noqa: BLE001
                    log.exception("trigger engine iteration failed")
                    self.status.error = str(e)
                    await self._drop_connection()

                # Wait between sync iterations. When keepUpToDate is on,
                # this loop mainly re-syncs the watchlist; actual trigger
                # evaluation happens in updateEvent callbacks.
                try:
                    wait = max(15, self.cfg.trigger_poll_seconds) if self.cfg.trigger_use_keepuptodate else self.cfg.trigger_poll_seconds
                    await asyncio.wait_for(self._stop_evt.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass
        finally:
            self.status.running = False

    async def _ensure_connected(self) -> None:
        if self._client is not None and self._client.ib.isConnected():
            self.status.connected = True
            return
        self._client = IBKRClient(
            self.cfg.ib_host,
            self.cfg.ib_port,
            self.cfg.trigger_client_id,
            self.cfg.market_data_type,
        )
        await self._client.connect()
        self.status.connected = True

    async def _drop_connection(self) -> None:
        await self._teardown_subs()
        try:
            if self._client:
                await self._client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        self._client = None
        self.status.connected = False

    # ------------------------------------------------------------------ #
    # watchlist <-> subscriptions sync
    # ------------------------------------------------------------------ #
    async def _sync_watchlist(self) -> None:
        """Reconcile in-memory state and streaming subscriptions with the
        watchlist table."""
        wl = self.cache.watchlist_get()
        wl_keys = {(r["symbol"].upper(), r["side"].lower()): r for r in wl}

        def _extract_row(row: Dict[str, Any], side: str) -> Dict[str, Any]:
            """Normalize a watchlist row into the fields SymbolState needs.

            ``meta`` carries the per-strategy routing added by the scanner
            (``kind``, ``level``, ``level_alt``) plus the quality-gate data
            (sector rank, P/C ratio, etc.). For backward compat with rows
            written by earlier versions we still fall back to
            ``nearest_support/resistance`` when ``meta.level`` is absent.
            """
            meta = row.get("meta") or {}
            if isinstance(meta, str):
                try:
                    import json as _json
                    meta = _json.loads(meta or "{}")
                except Exception:  # noqa: BLE001
                    meta = {}
            kind = str(meta.get("kind") or "pullback")
            lvl = meta.get("level")
            if lvl is None:
                lvl = row.get("nearest_support") if side == "call" else row.get("nearest_resistance")
            return {
                "kind": kind,
                "level": float(lvl) if lvl is not None else None,
                "level_alt": float(meta["level_alt"]) if meta.get("level_alt") is not None else None,
                "atr_abs_daily": float(meta["atr_abs_daily"]) if meta.get("atr_abs_daily") is not None else None,
                "sector_etf": meta.get("sector_etf"),
                "sector_rank": int(meta["sector_rank"]) if meta.get("sector_rank") is not None else None,
                "sector_total": int(meta["sector_total"]) if meta.get("sector_total") is not None else None,
                "pc_volume_ratio": float(meta["pc_volume_ratio"]) if meta.get("pc_volume_ratio") is not None else None,
                "pc_oi_ratio": float(meta["pc_oi_ratio"]) if meta.get("pc_oi_ratio") is not None else None,
                "bb_pctl": float(meta["bb_pctl"]) if meta.get("bb_pctl") is not None else None,
            }

        async with self._lock:
            # 1) Drop states + subs for entries removed from watchlist.
            for key in list(self._states.keys()):
                if key not in wl_keys:
                    self._states.pop(key, None)

            # 2) Upsert/restore/refresh state objects.
            for (sym, side), row in wl_keys.items():
                extracted = _extract_row(row, side)
                level = extracted["level"]
                if level is None:
                    self._states.pop((sym, side), None)
                    continue
                existing = self._states.get((sym, side))
                row_run_id = row.get("scan_run_id")

                level_changed = (
                    existing is not None
                    and abs(float(existing.level) - float(level)) > 1e-6
                )
                kind_changed = (
                    existing is not None
                    and existing.kind != extracted["kind"]
                )

                if existing is None:
                    # First time we see this (symbol, side) this process —
                    # rehydrate from the persisted row if possible.
                    st = SymbolState(
                        symbol=sym,
                        side=side,
                        level=float(level),
                        state=(row.get("state") or "NEW"),
                        state_at=_parse_dt_maybe(row.get("state_at")) or datetime.now(timezone.utc),
                        last_reason=row.get("state_reason"),
                        last_evaluated_bar_ts=_parse_ts_maybe(row.get("last_evaluated_bar_ts")),
                        armed_at_bar_ts=_parse_ts_maybe(row.get("armed_at_bar_ts")),
                        last_trigger_at=_parse_dt_maybe(row.get("last_trigger_at")),
                        cooldown_until=_parse_dt_maybe(row.get("cooldown_until")),
                        invalidation_level=row.get("invalidation_level"),
                        scan_run_id=row_run_id,
                        trend_label=row.get("trend_label"),
                        score=row.get("score"),
                        iv_rank_primary=row.get("iv_rank_primary"),
                        days_to_earnings=row.get("days_to_earnings"),
                        kind=extracted["kind"],
                        level_alt=extracted["level_alt"],
                        atr_abs_daily=extracted["atr_abs_daily"],
                        sector_etf=extracted["sector_etf"],
                        sector_rank=extracted["sector_rank"],
                        sector_total=extracted["sector_total"],
                        pc_volume_ratio=extracted["pc_volume_ratio"],
                        pc_oi_ratio=extracted["pc_oi_ratio"],
                        bb_pctl=extracted["bb_pctl"],
                    )
                    # If state was INVALIDATED from a previous run_id but the
                    # scanner produced a new run_id, give the setup another
                    # chance (new scan, possibly new structure).
                    if (
                        st.state == "INVALIDATED"
                        and row_run_id is not None
                        and row_run_id != 0
                    ):
                        st.state = "NEW"
                        st.last_reason = "new_scan_run"
                    self._states[(sym, side)] = st
                    self._persist_full_state(st)
                    continue

                if level_changed or kind_changed:
                    # Materially new setup -> reset lifecycle.
                    st = SymbolState(
                        symbol=sym,
                        side=side,
                        level=float(level),
                        scan_run_id=row_run_id,
                        trend_label=row.get("trend_label"),
                        score=row.get("score"),
                        iv_rank_primary=row.get("iv_rank_primary"),
                        days_to_earnings=row.get("days_to_earnings"),
                        kind=extracted["kind"],
                        level_alt=extracted["level_alt"],
                        atr_abs_daily=extracted["atr_abs_daily"],
                        sector_etf=extracted["sector_etf"],
                        sector_rank=extracted["sector_rank"],
                        sector_total=extracted["sector_total"],
                        pc_volume_ratio=extracted["pc_volume_ratio"],
                        pc_oi_ratio=extracted["pc_oi_ratio"],
                        bb_pctl=extracted["bb_pctl"],
                    )
                    self._states[(sym, side)] = st
                    reason = "kind_changed" if kind_changed else "level_changed"
                    self._transition(st, "NEW", reason=reason)
                else:
                    # Same setup refreshed by a newer scan -> bump metadata
                    # so a live re-check at fire time uses freshest values.
                    existing.scan_run_id = row_run_id or existing.scan_run_id
                    existing.trend_label = row.get("trend_label") or existing.trend_label
                    existing.score = row.get("score") or existing.score
                    existing.iv_rank_primary = row.get("iv_rank_primary") or existing.iv_rank_primary
                    existing.days_to_earnings = row.get("days_to_earnings") or existing.days_to_earnings
                    if extracted["level_alt"] is not None:
                        existing.level_alt = extracted["level_alt"]
                    if extracted["atr_abs_daily"] is not None:
                        existing.atr_abs_daily = extracted["atr_abs_daily"]
                    if extracted["sector_etf"]:
                        existing.sector_etf = extracted["sector_etf"]
                    if extracted["sector_rank"] is not None:
                        existing.sector_rank = extracted["sector_rank"]
                    if extracted["sector_total"] is not None:
                        existing.sector_total = extracted["sector_total"]
                    if extracted["pc_volume_ratio"] is not None:
                        existing.pc_volume_ratio = extracted["pc_volume_ratio"]
                    if extracted["pc_oi_ratio"] is not None:
                        existing.pc_oi_ratio = extracted["pc_oi_ratio"]
                    if extracted["bb_pctl"] is not None:
                        existing.bb_pctl = extracted["bb_pctl"]

        # 3) Sync streaming subscriptions.
        if self.cfg.trigger_use_keepuptodate:
            await self._sync_subs()

    async def _sync_subs(self) -> None:
        wanted = {sym for (sym, _side) in self._states.keys()}
        have = set(self._subs.keys())

        # Cancel subs we no longer need.
        for sym in have - wanted:
            await self._cancel_sub(sym)

        # Open subs for new symbols.
        for sym in wanted - have:
            try:
                await self._open_sub(sym)
            except Exception as e:  # noqa: BLE001
                log.warning("Failed to open keepUpToDate sub for %s: %s", sym, e)

    async def _open_sub(self, symbol: str) -> None:
        assert self._client is not None
        contract = await self._client.qualify_stock(symbol)
        if contract is None:
            return
        try:
            bars = await self._client.ib.reqHistoricalDataAsync(
                contract,
                endDateTime="",
                durationStr=self.cfg.trigger_bars_duration,
                barSizeSetting=self.cfg.trigger_bar_size,
                whatToShow="TRADES",
                useRTH=True,
                formatDate=1,
                keepUpToDate=True,
            )
        except Exception as e:  # noqa: BLE001
            log.warning("keepUpToDate request failed for %s: %s", symbol, e)
            return
        if bars is None:
            return

        # Seed the health signal with the newest bar in the initial snapshot
        # so the UI doesn't stay at "waiting" just because no new-bar event
        # has fired yet (expected before the first 5m boundary after start).
        try:
            if len(bars) >= 1:
                latest_iso = _ts_iso(pd.to_datetime(bars[-1].date))
                if latest_iso and (
                    self.status.newest_bar_ts is None
                    or latest_iso > self.status.newest_bar_ts
                ):
                    self.status.newest_bar_ts = latest_iso
        except Exception:  # noqa: BLE001
            pass

        # ib_async emits .updateEvent(bars, hasNewBar)
        def _handler(bars_obj, hasNewBar):  # noqa: N803
            if not hasNewBar:
                return
            # Schedule async evaluation. The handler itself is sync.
            try:
                loop = asyncio.get_event_loop()
                loop.create_task(self._on_new_bar(symbol, bars_obj))
            except RuntimeError:
                pass

        bars.updateEvent += _handler
        self._subs[symbol] = (contract, bars, _handler)
        log.info("keepUpToDate subscribed: %s (%d initial bars)", symbol, len(bars))

    async def _cancel_sub(self, symbol: str) -> None:
        entry = self._subs.pop(symbol, None)
        if not entry:
            return
        _contract, bars, handler = entry
        try:
            bars.updateEvent -= handler
        except Exception:  # noqa: BLE001
            pass
        try:
            assert self._client is not None
            self._client.ib.cancelHistoricalData(bars)
        except Exception:  # noqa: BLE001
            pass

    async def _teardown_subs(self) -> None:
        for sym in list(self._subs.keys()):
            await self._cancel_sub(sym)

    # ------------------------------------------------------------------ #
    # new-bar / polling handlers
    # ------------------------------------------------------------------ #
    async def _on_new_bar(self, symbol: str, bars_obj) -> None:
        # Drop overlapping evaluations.
        if self._sym_busy.get(symbol):
            return
        self._sym_busy[symbol] = True
        try:
            # Opening / closing minute gates.
            if self.cfg.trigger_rth_only and not _in_rth_now(
                self.cfg.trigger_skip_first_n_minutes,
                self.cfg.trigger_skip_last_n_minutes,
            ):
                return

            # Convert BarDataList -> DataFrame once.
            if len(bars_obj) < 3:
                return
            df = pd.DataFrame(
                [
                    {
                        "date": pd.to_datetime(b.date),
                        "open": float(b.open),
                        "high": float(b.high),
                        "low": float(b.low),
                        "close": float(b.close),
                        "volume": float(b.volume),
                    }
                    for b in bars_obj
                ]
            ).set_index("date")

            # bars_obj[-1] is the in-progress bar (do not evaluate).
            # bars_obj[-2] is the bar that just completed on this event.
            completed_idx = -2
            for key in [k for k in list(self._states.keys()) if k[0] == symbol]:
                await self._evaluate(
                    state=self._states[key], df=df, completed_idx=completed_idx,
                )
        except Exception:  # noqa: BLE001
            log.exception("on_new_bar failed for %s", symbol)
        finally:
            self._sym_busy[symbol] = False

    async def _polling_pass(self) -> None:
        """Fallback when keepUpToDate is disabled: pull a fresh snapshot of
        the last day's bars for each watched symbol and evaluate the latest
        completed bar once per unique timestamp."""
        if self._client is None:
            return
        # Gate by RTH + skip windows.
        if self.cfg.trigger_rth_only and not _in_rth_now(
            self.cfg.trigger_skip_first_n_minutes,
            self.cfg.trigger_skip_last_n_minutes,
        ):
            return

        # Group watched keys by symbol.
        by_sym: Dict[str, List[tuple]] = {}
        for key in self._states.keys():
            by_sym.setdefault(key[0], []).append(key)

        for sym, keys in by_sym.items():
            try:
                contract = await self._client.qualify_stock(sym)
                if contract is None:
                    continue
                df = await self._client.historical_bars(
                    contract,
                    duration=self.cfg.trigger_bars_duration,
                    bar_size=self.cfg.trigger_bar_size,
                    what_to_show="TRADES",
                    use_rth=True,
                )
                if df is None or df.empty or len(df) < 3:
                    continue
                # In polling mode, the "latest" bar may be partial or complete;
                # treat the last row as potentially partial and evaluate -2.
                completed_idx = -2 if self.cfg.trigger_confirm_on_bar_close else -1
                for k in keys:
                    await self._evaluate(self._states[k], df, completed_idx=completed_idx)
            except Exception:  # noqa: BLE001
                log.exception("polling pass failed for %s", sym)

    # ------------------------------------------------------------------ #
    # state-machine evaluation
    # ------------------------------------------------------------------ #
    async def _evaluate(self, state: SymbolState, df: pd.DataFrame, completed_idx: int = -2) -> None:
        if len(df) + completed_idx < 0:  # guard underflow
            return
        try:
            completed = df.iloc[completed_idx]
            prev = df.iloc[completed_idx - 1]
        except IndexError:
            return

        completed_ts = completed.name
        # If we've already handled this exact bar, skip.
        if (
            self.cfg.trigger_evaluate_only_on_new_bar
            and state.last_evaluated_bar_ts is not None
            and completed_ts <= state.last_evaluated_bar_ts
        ):
            return

        # Compute context indicators on the subset up to and including the
        # completed bar (never peek at the partial bar at -1).
        sub = df.iloc[: (len(df) + completed_idx + 1)]
        if len(sub) < max(self.cfg.trigger_atr_period, self.cfg.trigger_rsi_period) + 2:
            state.last_evaluated_bar_ts = completed_ts
            return

        atr_5m_series = atr_indicator(sub, self.cfg.trigger_atr_period)
        atr_5m = float(atr_5m_series.iloc[-1]) if not atr_5m_series.empty and not pd.isna(atr_5m_series.iloc[-1]) else None
        rsi_series = rsi_indicator(sub["close"].astype(float), self.cfg.trigger_rsi_period)
        rsi_last = float(rsi_series.iloc[-1]) if not rsi_series.empty and not pd.isna(rsi_series.iloc[-1]) else None
        rsi_prev = float(rsi_series.iloc[-2]) if len(rsi_series) > 1 and not pd.isna(rsi_series.iloc[-2]) else None
        vol_avg = (
            float(sub["volume"].iloc[-self.cfg.trigger_rel_volume_window :].mean())
            if len(sub) >= self.cfg.trigger_rel_volume_window
            else float(sub["volume"].iloc[:-1].mean() if len(sub) > 1 else 0.0)
        )
        rel_vol = (float(completed["volume"]) / vol_avg) if vol_avg > 0 else None

        # Mark this bar as processed early so we don't re-enter.
        state.last_evaluated_bar_ts = completed_ts

        # Cache the ATR-based invalidation level the first time we compute it,
        # so it survives process restarts and anchors the "level break" rule.
        if atr_5m is not None and atr_5m > 0:
            state.invalidation_level = self._invalidation_level(state, atr_5m)

        # ---- invalidation check (applies in any non-INVALIDATED state) ----
        if state.state != "INVALIDATED" and atr_5m is not None and atr_5m > 0:
            if self._is_level_broken(state, completed, atr_5m):
                self._transition(state, "INVALIDATED", reason="level_broken_by_atr")
                return

        # ---- cooldown → ARMED re-arm if cooldown expired ----
        if state.state == "COOLDOWN":
            expired = False
            if state.cooldown_until is not None:
                expired = datetime.now(timezone.utc) >= state.cooldown_until
            elif state.last_trigger_at is not None:
                expired = (datetime.now(timezone.utc) - state.last_trigger_at).total_seconds() >= self.cfg.trigger_cooldown_seconds
            if expired:
                self._transition(state, "NEW", reason="cooldown_expired")

        # ---- NEW → ARMED on level tag ----
        if state.state == "NEW":
            if self._bar_tagged_level(state, completed, atr_5m):
                state.armed_at_bar_ts = completed_ts
                state.last_confirm_count = 0
                self._transition(state, "ARMED", reason="level_tagged")

        # ---- ARMED → TRIGGERED on confirmation(s) ----
        if state.state == "ARMED":
            # If arm window has expired without confirmation, go back to NEW.
            if state.armed_at_bar_ts is not None:
                bars_since_arm = self._bars_between(df, state.armed_at_bar_ts, completed_ts)
                if bars_since_arm > self.cfg.trigger_armed_bars:
                    state.last_confirm_count = 0
                    self._transition(state, "NEW", reason="arm_window_expired")
                    # Still evaluate a fresh tag on this bar.
                    if self._bar_tagged_level(state, completed, atr_5m):
                        state.armed_at_bar_ts = completed_ts
                        self._transition(state, "ARMED", reason="level_tagged_again")

            if state.state == "ARMED" and self._is_confirmation_bar(state, completed, prev, atr_5m, rsi_last, rsi_prev, rel_vol):
                state.last_confirm_count += 1
                if state.last_confirm_count >= max(1, self.cfg.trigger_confirm_bars):
                    await self._fire(state, df, completed_idx, atr_5m, rsi_last, rsi_prev, rel_vol)
                    state.last_confirm_count = 0
            else:
                state.last_confirm_count = 0

        # Record which gates passed/failed on this bar so the UI can
        # explain "why hasn't this fired yet?". Computed *after* any
        # NEW/ARMED transitions above so the "next step" reflects the
        # latest state.
        try:
            state.last_gates = self._compute_gate_diagnostics(
                state, completed, prev, atr_5m, rsi_last, rsi_prev, rel_vol,
            )
        except Exception:  # noqa: BLE001
            log.exception("gate diagnostics failed for %s", state.symbol)

        # Persist the lightweight per-bar fields so a restart picks up where
        # we left off (last evaluated bar, armed_at_bar, invalidation level).
        self._persist_bar_state(state)

        # Bubble up the newest bar we've seen for the health check.
        try:
            iso = _ts_iso(completed_ts)
            if iso and (self.status.newest_bar_ts is None or iso > self.status.newest_bar_ts):
                self.status.newest_bar_ts = iso
        except Exception:  # noqa: BLE001
            pass

    # ----- gate helpers -----
    def _proximity_px(self, level: float, atr_5m: Optional[float]) -> float:
        """Tag-tolerance in price units. Uses the larger of:
          * ``trigger_proximity_pct * level`` (legacy percentage)
          * ``trigger_proximity_atr_mult * atr_5m`` (ATR-adapted)

        so we don't either swallow a whole intraday move on high-$
        names with a wide % window, nor miss legitimate taps on
        low-$ names with a tight % window.
        """
        pct_px = float(level) * self.cfg.trigger_proximity_pct
        atr_px = 0.0
        if atr_5m is not None and atr_5m > 0 and self.cfg.trigger_proximity_atr_mult > 0:
            atr_px = float(atr_5m) * self.cfg.trigger_proximity_atr_mult
        return max(pct_px, atr_px, 0.01)

    def _bar_tagged_level(
        self,
        state: SymbolState,
        bar: pd.Series,
        atr_5m: Optional[float] = None,
    ) -> bool:
        """Did this bar interact with the trigger level?

        The geometry depends on the strategy kind:

        * ``pullback``  — bar wicks *back* to the level from the "away"
          side (low<=support for call, high>=resistance for put).
        * ``breakout``  — same wick-back geometry, but the level is the
          breakout reference (prior N-day high/low) rather than S/R.
        * ``squeeze``   — opposite geometry: we're waiting for the bar
          to punch *through* the Bollinger band on the watched side
          (high>=upper for call, low<=lower for put).
        """
        prox = self._proximity_px(float(state.level), atr_5m)
        kind = (state.kind or "pullback").lower()

        if kind == "squeeze":
            if state.side == "call":
                # Break above the upper band.
                return float(bar["high"]) >= (float(state.level) - prox)
            # Break below the lower band.
            return float(bar["low"]) <= (float(state.level) + prox)

        # pullback + breakout share tag geometry (wick back to level).
        if state.side == "call":
            return float(bar["low"]) <= (float(state.level) + prox)
        return float(bar["high"]) >= (float(state.level) - prox)

    def _is_confirmation_bar(
        self,
        state: SymbolState,
        bar: pd.Series,
        prev: pd.Series,
        atr_5m: Optional[float],
        rsi_last: Optional[float],
        rsi_prev: Optional[float],
        rel_vol: Optional[float],
    ) -> bool:
        """Does the completed bar *confirm* the watched setup?

        Rules, by ``state.kind``:

        * ``pullback``  — strict reclaim: candle color must agree with
          the trade direction (bull/bear), close must be on the correct
          side of the level with an ATR reclaim buffer, RSI must point
          the right way, rel-vol gate optional.
        * ``breakout``  — hold-above (or hold-below) the break level:
          close on the correct side with the same ATR reclaim buffer,
          but candle color is NOT required (a retest bar can be red and
          still valid). Rel-vol gate enforced.
        * ``squeeze``   — close through the band with the same buffer;
          candle color not required. Rel-vol gate enforced (expansion
          tends to come with volume).

        All kinds additionally pass through the live quality gate
        (sector RS + P/C) if enabled — a fail-soft rejection that
        leaves the symbol ARMED so the next bar can try again.
        """
        close = float(bar["close"])
        open_ = float(bar["open"])
        prev_close = float(prev["close"])
        level = float(state.level)
        kind = (state.kind or "pullback").lower()

        # 1) Close must be on the correct side of the trigger level.
        if state.side == "call":
            if close <= level:
                return False
        else:
            if close >= level:
                return False

        # 2) ATR reclaim buffer (shared across all kinds).
        if atr_5m is not None and atr_5m > 0 and self.cfg.trigger_reclaim_atr_mult > 0:
            need = atr_5m * self.cfg.trigger_reclaim_atr_mult
            if state.side == "call":
                if (close - level) < need:
                    return False
            else:
                if (level - close) < need:
                    return False

        # 3) Candle color — only enforced for pullback (strict reclaim).
        if kind == "pullback":
            if state.side == "call":
                if not (close > open_ and close > prev_close):
                    return False
            else:
                if not (close < open_ and close < prev_close):
                    return False

        # 4) RSI direction — required for pullback/breakout; neutral for
        #    squeeze (the move is already happening, momentum can lag).
        if (
            kind != "squeeze"
            and rsi_last is not None
            and rsi_prev is not None
        ):
            if state.side == "call":
                if rsi_last <= rsi_prev:
                    return False
            else:
                if rsi_last >= rsi_prev:
                    return False

        # 5) Rel-volume gate. Breakout/squeeze require a stronger push;
        #    pullback keeps the base threshold.
        min_rv = self.cfg.trigger_min_rel_volume
        if kind in ("breakout", "squeeze"):
            boost = getattr(self.cfg, "trigger_breakout_rel_volume_min", None)
            if boost and boost > min_rv:
                min_rv = float(boost)
        if min_rv > 0 and rel_vol is not None and rel_vol < min_rv:
            return False

        # 6) Live quality gate (sector RS / P/C extremes). Fail-soft.
        if not self._quality_gate_ok(state):
            return False

        return True

    # ------------------------------------------------------------------ #
    # Live quality re-check (sector RS + P/C extremes)
    # ------------------------------------------------------------------ #
    def _quality_gate_ok(self, state: SymbolState) -> bool:
        """Optional fire-time re-check using the sector-rank and P/C
        metadata captured at scan time.

        This is deliberately a *fail-soft* gate: it returns False to
        delay a fire when the market-wide context is unfavorable, but
        it does not invalidate the setup. A subsequent bar with better
        context can still trigger.

        The gate is a no-op if:
          * ``trigger_quality_gate_enabled`` is False, OR
          * no sector or P/C metadata was attached to the watchlist row
            (e.g. a very short scan universe).
        """
        if not getattr(self.cfg, "trigger_quality_gate_enabled", True):
            return True
        # Calls: want the sector in the UPPER half of the ranking.
        # Puts:  want the sector in the LOWER half.
        if state.sector_rank is not None and state.sector_total:
            half = state.sector_total / 2.0
            if state.side == "call" and state.sector_rank > half:
                # Sector is in the weaker half — reject long-call fires.
                if getattr(self.cfg, "trigger_quality_require_sector_rs", True):
                    return False
            if state.side == "put" and state.sector_rank <= half:
                if getattr(self.cfg, "trigger_quality_require_sector_rs", True):
                    return False
        # P/C volume extremes the WRONG way.
        # - Calls want contrarian-bullish sentiment (P/C >= ~1.0, fear).
        #   If P/C is very low (crowd is long), block long-call fires.
        # - Puts want contrarian-bearish sentiment (P/C <= ~1.0, greed).
        #   If P/C is very high (crowd is short), block long-put fires.
        if state.pc_volume_ratio is not None and getattr(self.cfg, "trigger_quality_block_pc_extremes", True):
            r = float(state.pc_volume_ratio)
            block_call_below = getattr(self.cfg, "trigger_pc_block_call_below", 0.5)
            block_put_above = getattr(self.cfg, "trigger_pc_block_put_above", 1.5)
            if state.side == "call" and r < block_call_below:
                return False
            if state.side == "put" and r > block_put_above:
                return False
        return True

    def _compute_gate_diagnostics(
        self,
        state: SymbolState,
        completed: pd.Series,
        prev: pd.Series,
        atr_5m: Optional[float],
        rsi_last: Optional[float],
        rsi_prev: Optional[float],
        rel_vol: Optional[float],
    ) -> Dict[str, Any]:
        """Build a complete snapshot of every condition required for a
        notification to fire, with a per-condition status.

        The UI uses this to answer "which conditions still need to be
        satisfied before this candidate sends a Telegram alert?". Gates
        are grouped in the order they are evaluated by the engine:

            1. ``lifecycle`` – setup is in a state that can still fire
               (not INVALIDATED / not currently in COOLDOWN).
            2. ``time``      – market hours + skip-first/last windows.
            3. ``setup``     – the bar actually tagged the S/R level.
            4. ``confirm``   – candle direction + level reclaim + ATR
               buffer + RSI direction (per bar).
            5. ``quality``   – relative-volume gate.
            6. ``commit``    – N consecutive confirming bars seen.

        Each gate carries a ``status`` in {"ok", "fail", "pending",
        "na"} so the UI can show which conditions are satisfied on the
        current bar, which are still failing, and which haven't been
        reached yet in the pipeline.
        """
        close = float(completed["close"])
        open_ = float(completed["open"])
        prev_close = float(prev["close"])
        side = state.side
        level = float(state.level)
        # Use the exact same proximity the tag-gate evaluator uses so
        # the UI label and the runtime decision can never disagree.
        prox_px = self._proximity_px(level, atr_5m)
        # Describe where the dominating component came from so the
        # user can tell "±1.0% = 0.72" from "±0.35×ATR = 0.43".
        pct_px = level * self.cfg.trigger_proximity_pct
        atr_px = float(atr_5m) * self.cfg.trigger_proximity_atr_mult if (atr_5m and self.cfg.trigger_proximity_atr_mult > 0) else 0.0
        if atr_px > pct_px:
            prox_src = f"±{self.cfg.trigger_proximity_atr_mult:.2f}×ATR5m≈{prox_px:.2f}"
        else:
            prox_src = f"±{self.cfg.trigger_proximity_pct*100:.1f}%≈{prox_px:.2f}"

        def gate(
            key: str,
            group: str,
            label: str,
            status: str,
            detail: str = "",
            *,
            required: bool = True,
        ) -> Dict[str, Any]:
            # ``required=False`` marks a gate as informational: it does
            # not have to pass for a signal to fire (useful when a gate
            # is disabled via config, e.g. trigger_min_rel_volume = 0).
            return {
                "key": key,
                "group": group,
                "label": label,
                "status": status,       # ok | fail | pending | na
                "detail": detail,
                "required": required,
                # Back-compat with older UI that checked `ok`.
                "ok": status == "ok",
            }

        gates: List[Dict[str, Any]] = []

        # ------------------------------------------------------------ #
        # 1) lifecycle gates
        # ------------------------------------------------------------ #
        invalidated = (state.state == "INVALIDATED")
        gates.append(gate(
            "not_invalidated", "lifecycle",
            f"Setup not invalidated (break ≥ {self.cfg.trigger_invalidate_atr_mult:.2f}×ATR)",
            "fail" if invalidated else "ok",
            (
                f"invalidated at {state.state_at:%Y-%m-%d %H:%M} — {state.last_reason}"
                if invalidated else "setup intact"
            ),
        ))

        in_cooldown = (state.state == "COOLDOWN")
        cd_detail = "—"
        if in_cooldown and state.cooldown_until is not None:
            try:
                remaining = (state.cooldown_until - datetime.now(timezone.utc)).total_seconds()
                cd_detail = (
                    f"cooldown {max(0, int(remaining))}s remaining"
                    if remaining > 0 else "cooldown expiring on next bar"
                )
            except Exception:  # noqa: BLE001
                cd_detail = "cooldown active"
        elif in_cooldown:
            cd_detail = "cooldown active"
        else:
            cd_detail = "no active cooldown"
        gates.append(gate(
            "no_cooldown", "lifecycle",
            f"No active cooldown (≥ {self.cfg.trigger_cooldown_seconds}s since last fire)",
            "fail" if in_cooldown else "ok",
            cd_detail,
        ))

        # ------------------------------------------------------------ #
        # 2) time-window gates
        # ------------------------------------------------------------ #
        if self.cfg.trigger_rth_only:
            in_rth = _in_rth_now(
                self.cfg.trigger_skip_first_n_minutes,
                self.cfg.trigger_skip_last_n_minutes,
            )
            gates.append(gate(
                "rth_window", "time",
                f"Inside RTH (skip first {self.cfg.trigger_skip_first_n_minutes}m / "
                f"last {self.cfg.trigger_skip_last_n_minutes}m)",
                "ok" if in_rth else "fail",
                "inside regular trading hours" if in_rth else "outside RTH / in skip window",
            ))
        else:
            gates.append(gate(
                "rth_window", "time",
                "RTH gate disabled (trigger_rth_only=false)",
                "ok", "always on", required=False,
            ))

        # ------------------------------------------------------------ #
        # 3) setup gate: the bar must interact with the trigger level.
        #    Geometry + label depend on the strategy kind.
        # ------------------------------------------------------------ #
        kind = (state.kind or "pullback").lower()
        kind_word = {
            "pullback": "support" if side == "call" else "resistance",
            "breakout": "breakout level",
            "squeeze":  "band (upper)" if side == "call" else "band (lower)",
        }.get(kind, "level")

        if kind == "squeeze":
            if side == "call":
                tagged = float(completed["high"]) >= (level - prox_px)
                tag_label = f"Bar broke through upper band ≥ {level:.2f} ({prox_src})"
                tag_detail = f"bar high {float(completed['high']):.2f} vs band {level:.2f}"
            else:
                tagged = float(completed["low"]) <= (level + prox_px)
                tag_label = f"Bar broke through lower band ≤ {level:.2f} ({prox_src})"
                tag_detail = f"bar low {float(completed['low']):.2f} vs band {level:.2f}"
        elif kind == "breakout":
            if side == "call":
                tagged = float(completed["low"]) <= (level + prox_px)
                tag_label = f"Bar retested breakout level ≤ {level:.2f} ({prox_src})"
                tag_detail = f"bar low {float(completed['low']):.2f} vs break level {level:.2f}"
            else:
                tagged = float(completed["high"]) >= (level - prox_px)
                tag_label = f"Bar retested breakdown level ≥ {level:.2f} ({prox_src})"
                tag_detail = f"bar high {float(completed['high']):.2f} vs break level {level:.2f}"
        else:  # pullback
            if side == "call":
                tagged = float(completed["low"]) <= (level + prox_px)
                tag_label = f"Bar touched {kind_word} ≤ {level:.2f} ({prox_src})"
                tag_detail = f"bar low {float(completed['low']):.2f} vs level {level:.2f}"
            else:
                tagged = float(completed["high"]) >= (level - prox_px)
                tag_label = f"Bar touched {kind_word} ≥ {level:.2f} ({prox_src})"
                tag_detail = f"bar high {float(completed['high']):.2f} vs level {level:.2f}"
        gates.append(gate(
            "tag", "setup", tag_label,
            "ok" if tagged else "fail", tag_detail,
        ))

        # ------------------------------------------------------------ #
        # 4) confirmation gates (evaluated only once ARMED — otherwise
        #    they are "pending").
        # ------------------------------------------------------------ #
        confirmation_active = state.state == "ARMED"

        def conf_status(ok_on_bar: bool) -> str:
            if not confirmation_active:
                return "pending"
            return "ok" if ok_on_bar else "fail"

        # Candle-color requirement only applies to the pullback strategy
        # (explicit reclaim). Breakout retests + squeeze breakouts may
        # confirm with either color as long as the close is on the
        # correct side of the level.
        if kind == "pullback":
            if side == "call":
                gates.append(gate(
                    "bullish", "confirm",
                    "Bullish candle (close > open AND close > prev close)",
                    conf_status(close > open_ and close > prev_close),
                    f"close {close:.2f}, open {open_:.2f}, prev {prev_close:.2f}",
                ))
            else:
                gates.append(gate(
                    "bearish", "confirm",
                    "Bearish candle (close < open AND close < prev close)",
                    conf_status(close < open_ and close < prev_close),
                    f"close {close:.2f}, open {open_:.2f}, prev {prev_close:.2f}",
                ))
        else:
            gates.append(gate(
                "candle_color", "confirm",
                "Candle color not required for this kind",
                "ok", f"{kind} — hold-above/below is enough",
                required=False,
            ))

        # Close on the correct side of the trigger level.
        hold_label = {
            "pullback": f"Close back above level ({level:.2f})" if side == "call" else f"Close back below level ({level:.2f})",
            "breakout": f"Close holds above breakout level ({level:.2f})" if side == "call" else f"Close holds below breakdown level ({level:.2f})",
            "squeeze":  f"Close above upper band ({level:.2f})" if side == "call" else f"Close below lower band ({level:.2f})",
        }.get(kind, f"Close past level ({level:.2f})")
        hold_ok = (close > level) if side == "call" else (close < level)
        gates.append(gate(
            ("above_level" if side == "call" else "below_level"),
            "confirm", hold_label,
            conf_status(hold_ok),
            f"close {close:.2f} vs level {level:.2f}",
        ))

        if self.cfg.trigger_reclaim_atr_mult > 0:
            if atr_5m is None or atr_5m <= 0:
                gates.append(gate(
                    "reclaim_atr", "confirm",
                    f"Reclaim buffer ≥ {self.cfg.trigger_reclaim_atr_mult:.2f}×ATR5m",
                    "pending", "ATR not available yet",
                ))
            else:
                need = atr_5m * self.cfg.trigger_reclaim_atr_mult
                if side == "call":
                    actual = close - level
                    detail = f"close-level {actual:+.3f} vs required ≥ {need:.3f}"
                else:
                    actual = level - close
                    detail = f"level-close {actual:+.3f} vs required ≥ {need:.3f}"
                gates.append(gate(
                    "reclaim_atr", "confirm",
                    f"Reclaim buffer ≥ {self.cfg.trigger_reclaim_atr_mult:.2f}×ATR5m",
                    conf_status(actual >= need), detail,
                ))
        else:
            gates.append(gate(
                "reclaim_atr", "confirm",
                "Reclaim ATR buffer disabled",
                "ok", "trigger_reclaim_atr_mult = 0", required=False,
            ))

        if kind == "squeeze":
            gates.append(gate(
                "rsi_dir", "confirm",
                "RSI direction (not required for squeeze)",
                "ok", "squeeze — momentum can lag the break",
                required=False,
            ))
        elif rsi_last is not None and rsi_prev is not None:
            dir_ok = (rsi_last > rsi_prev) if side == "call" else (rsi_last < rsi_prev)
            gates.append(gate(
                "rsi_dir", "confirm",
                "RSI rising" if side == "call" else "RSI falling",
                conf_status(dir_ok),
                f"RSI {rsi_prev:.1f} → {rsi_last:.1f}",
            ))
        else:
            gates.append(gate(
                "rsi_dir", "confirm",
                "RSI direction",
                "pending", "RSI not available yet",
            ))

        # ------------------------------------------------------------ #
        # 5) quality gates
        # ------------------------------------------------------------ #
        # 5a) Relative volume — pullback uses the base threshold,
        #     breakout/squeeze require the higher threshold if configured.
        min_rv = self.cfg.trigger_min_rel_volume
        if kind in ("breakout", "squeeze"):
            boost = getattr(self.cfg, "trigger_breakout_rel_volume_min", None)
            if boost and boost > min_rv:
                min_rv = float(boost)
        if min_rv > 0:
            if rel_vol is None:
                gates.append(gate(
                    "rel_vol", "quality",
                    f"Rel. volume ≥ {min_rv:.2f}×",
                    "pending", "volume baseline not yet computed",
                ))
            else:
                ok = rel_vol >= min_rv
                gates.append(gate(
                    "rel_vol", "quality",
                    f"Rel. volume ≥ {min_rv:.2f}×",
                    conf_status(ok),
                    f"{rel_vol:.2f}× vs required {min_rv:.2f}×",
                ))
        else:
            gates.append(gate(
                "rel_vol", "quality",
                "Relative-volume gate disabled",
                "ok", "trigger_min_rel_volume = 0", required=False,
            ))

        # 5b) Sector relative strength re-check.
        if getattr(self.cfg, "trigger_quality_gate_enabled", True) \
                and getattr(self.cfg, "trigger_quality_require_sector_rs", True) \
                and state.sector_rank is not None and state.sector_total:
            half = state.sector_total / 2.0
            if state.side == "call":
                sector_ok = state.sector_rank <= half
                label = f"Sector RS in upper half (rank ≤ {int(half)} of {state.sector_total})"
            else:
                sector_ok = state.sector_rank > half
                label = f"Sector RS in lower half (rank > {int(half)} of {state.sector_total})"
            gates.append(gate(
                "sector_rs", "quality", label,
                conf_status(sector_ok),
                f"sector {state.sector_etf or '?'} rank {state.sector_rank}/{state.sector_total}",
            ))
        elif getattr(self.cfg, "trigger_quality_gate_enabled", True):
            gates.append(gate(
                "sector_rs", "quality",
                "Sector RS re-check (no data)",
                "ok", "scan didn't attach sector ranking", required=False,
            ))

        # 5c) Put/Call extremes re-check (contrarian).
        if getattr(self.cfg, "trigger_quality_gate_enabled", True) \
                and getattr(self.cfg, "trigger_quality_block_pc_extremes", True) \
                and state.pc_volume_ratio is not None:
            r = float(state.pc_volume_ratio)
            block_call_below = getattr(self.cfg, "trigger_pc_block_call_below", 0.5)
            block_put_above = getattr(self.cfg, "trigger_pc_block_put_above", 1.5)
            if state.side == "call":
                pc_ok = r >= block_call_below
                label = f"P/C volume ≥ {block_call_below:.2f} (crowd not over-long)"
            else:
                pc_ok = r <= block_put_above
                label = f"P/C volume ≤ {block_put_above:.2f} (crowd not over-short)"
            gates.append(gate(
                "pc_extreme", "quality", label,
                conf_status(pc_ok),
                f"P/C volume {r:.2f}",
            ))

        # ------------------------------------------------------------ #
        # 6) commit gate: N consecutive confirming bars
        # ------------------------------------------------------------ #
        need_bars = max(1, self.cfg.trigger_confirm_bars)
        have_bars = state.last_confirm_count
        if state.state == "ARMED":
            status = "ok" if have_bars >= need_bars else ("pending" if have_bars > 0 else "fail")
        else:
            status = "pending"
        gates.append(gate(
            "confirm_streak", "commit",
            f"{need_bars} consecutive confirming bar(s)",
            status,
            f"{have_bars} / {need_bars} so far",
        ))

        # ------------------------------------------------------------ #
        # Which gates matter for the *next* transition (used by the
        # compact "missing N" pill). Lifecycle & time gates always
        # matter. Setup gate matters when NEW. Confirm/quality/commit
        # matter when ARMED.
        # ------------------------------------------------------------ #
        if state.state == "NEW":
            next_step = "tag"
            relevant = {"not_invalidated", "no_cooldown", "rth_window", "tag"}
        elif state.state == "ARMED":
            next_step = "confirm"
            relevant = {g["key"] for g in gates if g["group"] in ("lifecycle", "time", "confirm", "quality", "commit")}
        elif state.state == "COOLDOWN":
            next_step = "cooldown_expiry"
            relevant = {"no_cooldown"}
        elif state.state == "INVALIDATED":
            next_step = "invalidated"
            relevant = {"not_invalidated"}
        else:  # TRIGGERED (transient)
            next_step = "fired"
            relevant = set()

        missing = [
            g["label"] for g in gates
            if g["key"] in relevant and g["required"] and g["status"] != "ok"
        ]
        passing = [
            g["label"] for g in gates
            if g["key"] in relevant and g["status"] == "ok"
        ]

        return {
            "bar_ts": _ts_iso(completed.name),
            "bar_close": close,
            "level": level,
            "atr_5m": atr_5m,
            "state": state.state,
            "next_step": next_step,
            "missing": missing,
            "missing_count": len(missing),
            "passing": passing,
            "gates": gates,
        }

    def _is_level_broken(self, state: SymbolState, bar: pd.Series, atr_5m: float) -> bool:
        """Setup-invalidation check.

        * ``pullback`` / ``breakout`` — same geometry: price closes
          through the trigger level by at least X×ATR on the wrong
          side (support gives way / breakout failed).
        * ``squeeze`` — the opposite band cracking invalidates the
          side we were watching. We check ``state.level_alt`` (the
          other Bollinger band) rather than ``state.level``.
        """
        close = float(bar["close"])
        break_dist = self.cfg.trigger_invalidate_atr_mult * atr_5m
        kind = (state.kind or "pullback").lower()

        if kind == "squeeze" and state.level_alt is not None:
            alt = float(state.level_alt)
            if state.side == "call":
                # Call squeeze watches upper band; invalidation is a
                # close through the lower band (released the wrong way).
                return close < (alt - break_dist)
            return close > (alt + break_dist)

        if state.side == "call":
            return close < (float(state.level) - break_dist)
        return close > (float(state.level) + break_dist)

    def _bars_between(self, df: pd.DataFrame, a: pd.Timestamp, b: pd.Timestamp) -> int:
        try:
            ai = df.index.get_loc(a)
            bi = df.index.get_loc(b)
            return max(0, int(bi) - int(ai))
        except Exception:  # noqa: BLE001
            return 0

    # ------------------------------------------------------------------ #
    # state transitions + persistence
    # ------------------------------------------------------------------ #
    def _transition(self, state: SymbolState, new_state: str, reason: Optional[str] = None) -> None:
        if new_state == state.state:
            return
        state.state = new_state
        state.state_at = datetime.now(timezone.utc)
        state.last_reason = reason
        log.info("state: %s %s -> %s (%s)", state.symbol, state.side.upper(), new_state, reason)
        self._persist_full_state(state)

    def _persist_full_state(self, state: SymbolState) -> None:
        """Write all state-machine fields to the watchlist row."""
        try:
            self.cache.watchlist_set_state(state.symbol, state.side, state.state, state.last_reason)
            self.cache.watchlist_set_bar_state(
                state.symbol,
                state.side,
                last_evaluated_bar_ts=_ts_iso(state.last_evaluated_bar_ts),
                armed_at_bar_ts=_ts_iso(state.armed_at_bar_ts),
                last_trigger_at=_dt_iso(state.last_trigger_at),
                cooldown_until=_dt_iso(state.cooldown_until),
                invalidation_level=state.invalidation_level,
            )
        except Exception:  # noqa: BLE001
            pass

    def _persist_bar_state(self, state: SymbolState) -> None:
        """Cheap per-bar persistence (no state transition)."""
        try:
            self.cache.watchlist_set_bar_state(
                state.symbol,
                state.side,
                last_evaluated_bar_ts=_ts_iso(state.last_evaluated_bar_ts),
                armed_at_bar_ts=_ts_iso(state.armed_at_bar_ts),
                invalidation_level=state.invalidation_level,
            )
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ #
    # firing + Telegram
    # ------------------------------------------------------------------ #
    async def _fire(
        self,
        state: SymbolState,
        df: pd.DataFrame,
        completed_idx: int,
        atr_5m: Optional[float],
        rsi_last: Optional[float],
        rsi_prev: Optional[float],
        rel_vol: Optional[float],
    ) -> None:
        kind = self._kind_for(state)
        completed = df.iloc[completed_idx]
        prev = df.iloc[completed_idx - 1]
        bar_end_iso = _ts_iso(completed.name) or ""

        # Bar-level dedupe: the same (symbol, side, kind, bar) can never
        # fire twice, even if a reconnect replays the update event.
        if bar_end_iso and self.cache.alert_already_for_bar(
            state.symbol, state.side, kind, bar_end_iso
        ):
            log.debug(
                "dedupe: already fired %s %s %s for bar %s",
                state.symbol, state.side, kind, bar_end_iso,
            )
            return

        # Cooldown guard (persisted cross-restart via alerts table).
        if self.cache.alert_cooldown_active(
            state.symbol, state.side, kind, self.cfg.trigger_cooldown_seconds
        ):
            self._transition(state, "COOLDOWN", reason="alerts_table_cooldown")
            return

        # Live execution re-check: fetch a fresh ATM option snapshot.
        opt_snap: Optional[OptionSnapshot] = None
        if self.cfg.trigger_exec_recheck and self._client is not None:
            try:
                contract = await self._client.qualify_stock(state.symbol)
                if contract is not None:
                    right = "C" if state.side == "call" else "P"
                    # Use cached chain params if available.
                    chain_params = None
                    try:
                        chain_params = self.cache.chain_get(
                            state.symbol, "SMART", self.cfg.cache_chain_ttl_hours * 3600
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    opt_snap = await self._client.atm_option_snapshot(
                        contract,
                        underlying_price=float(completed["close"]),
                        right=right,
                        dte_target=self.cfg.option_dte_target,
                        dte_min=self.cfg.option_dte_min,
                        dte_max=self.cfg.option_dte_max,
                        wait_seconds=self.cfg.option_tick_wait_s,
                        chain_params=chain_params,
                    )
            except Exception as e:  # noqa: BLE001
                log.debug("exec recheck failed for %s: %s", state.symbol, e)

        invalidation = self._invalidation_level(state, atr_5m)
        message = self._build_message(
            state, completed, prev, atr_5m, rsi_last, rsi_prev, rel_vol, opt_snap, invalidation
        )

        delivered = False
        if self.tg.active:
            delivered = await self.tg.send(message)
        else:
            log.info("[ALERT] (telegram off) %s", message.replace("\n", " | "))

        details = {
            "level": float(state.level),
            "invalidation": invalidation,
            "atr_5m": atr_5m,
            "rel_vol": rel_vol,
            "close": float(completed["close"]),
            "rsi_last": rsi_last,
            "rsi_prev": rsi_prev,
            "trend": state.trend_label,
            "score": state.score,
            "scan_run_id": state.scan_run_id,
            "option_mid": opt_snap.mid if opt_snap else None,
            "option_spread_pct": opt_snap.spread_pct if opt_snap else None,
            "option_iv": opt_snap.iv if opt_snap else None,
            "option_strike": opt_snap.strike if opt_snap else None,
            "option_expiry": opt_snap.expiry if opt_snap else None,
        }
        self.cache.alert_log(
            state.symbol, state.side, kind, message,
            details=details, delivered=delivered, bar_end_ts=bar_end_iso,
        )
        self.status.alerts_total += 1

        now_utc = datetime.now(timezone.utc)
        state.last_trigger_at = now_utc
        state.cooldown_until = now_utc + pd.Timedelta(seconds=self.cfg.trigger_cooldown_seconds).to_pytimedelta()
        self._transition(state, "TRIGGERED", reason="confirmed")
        # Immediately move to COOLDOWN. Re-arm occurs in _evaluate once the
        # cooldown window expires.
        self._transition(state, "COOLDOWN", reason="post_trigger")

        # Squeeze cross-side invalidation: a squeeze setup watches BOTH
        # sides simultaneously, and the first side that breaks decides
        # the direction. Once one side has fired, the opposite side's
        # premise (volatility compression awaiting release) is no longer
        # valid — mark it INVALIDATED so it doesn't produce a second,
        # opposite-direction alert on a single expansion.
        if (state.kind or "pullback").lower() == "squeeze":
            opposite = "put" if state.side == "call" else "call"
            other = self._states.get((state.symbol, opposite))
            if other is not None and (other.kind or "").lower() == "squeeze" \
                    and other.state != "INVALIDATED":
                self._transition(other, "INVALIDATED", reason="squeeze_released_opposite")

    def _kind_for(self, state: SymbolState) -> str:
        """Alert ``kind`` key (used for dedup in the alerts table and for
        the Telegram subject line). Varies by strategy so different
        playbooks deduplicate independently — e.g. a pullback bounce
        and a breakout retest on the same symbol/side are treated as
        distinct events."""
        kind = (state.kind or "pullback").lower()
        if kind == "breakout":
            return "breakout_retest_long" if state.side == "call" else "breakdown_retest_short"
        if kind == "squeeze":
            return "squeeze_break_up" if state.side == "call" else "squeeze_break_down"
        return "support_bounce" if state.side == "call" else "resistance_rejection"

    def _invalidation_level(self, state: SymbolState, atr_5m: Optional[float]) -> Optional[float]:
        if atr_5m is None or atr_5m <= 0:
            return None
        break_dist = self.cfg.trigger_invalidate_atr_mult * atr_5m
        if state.side == "call":
            return float(state.level) - break_dist
        return float(state.level) + break_dist

    def _build_message(
        self,
        state: SymbolState,
        bar: pd.Series,
        prev: pd.Series,
        atr_5m: Optional[float],
        rsi_last: Optional[float],
        rsi_prev: Optional[float],
        rel_vol: Optional[float],
        opt_snap: Optional[OptionSnapshot],
        invalidation: Optional[float],
    ) -> str:
        side_up = escape_html(state.side.upper())
        sym = escape_html(state.symbol)
        emoji = "🟢" if state.side == "call" else "🔴"
        kind_raw = (state.kind or "pullback").lower()
        if kind_raw == "breakout":
            kind_pretty = (
                "breakout retest" if state.side == "call" else "breakdown retest"
            )
        elif kind_raw == "squeeze":
            kind_pretty = (
                "squeeze break up" if state.side == "call" else "squeeze break down"
            )
        else:
            kind_pretty = (
                "bounce at support" if state.side == "call" else "rejection at resistance"
            )

        bar_change_pct = None
        try:
            bar_change_pct = (float(bar["close"]) - float(prev["close"])) / float(prev["close"])
        except Exception:  # noqa: BLE001
            pass
        rsi_str = f"{rsi_prev:.1f} → {rsi_last:.1f}" if (rsi_prev is not None and rsi_last is not None) else "-"

        lines = [
            f"{emoji} <b>{side_up} trigger: {sym}</b> @ {escape_html(_fmt_num(bar['close']))}",
            f"Setup: {escape_html(kind_pretty)} <b>{escape_html(_fmt_num(state.level))}</b> "
            f"(trend {escape_html(state.trend_label or '-')})",
            f"5m bar: {escape_html(_fmt_pct(bar_change_pct))}  RSI: {escape_html(rsi_str)}  "
            f"ATR5m: {escape_html(_fmt_num(atr_5m, 3))}  RelVol: {escape_html(_fmt_num(rel_vol, 2))}",
        ]

        extras = []
        if state.score is not None:
            extras.append(f"swing score {float(state.score):.0f}")
        if state.iv_rank_primary is not None:
            extras.append(f"IV rk {float(state.iv_rank_primary):.0f}")
        if state.days_to_earnings is not None:
            extras.append(
                f"earnings in {int(state.days_to_earnings)}d" if state.days_to_earnings >= 0 else "earnings past"
            )
        if extras:
            lines.append(escape_html(" · ".join(extras)))

        # Execution box.
        if opt_snap is not None:
            side_label = "call" if state.side == "call" else "put"
            strike_str = _fmt_num(opt_snap.strike, 2)
            lines.append(
                f"Suggested {escape_html(side_label)}: "
                f"<b>{escape_html(opt_snap.expiry or '-')}</b> "
                f"K=<b>{escape_html(strike_str)}</b> ({opt_snap.dte}d)"
            )
            lines.append(
                f"Mid {escape_html(_fmt_num(opt_snap.mid))} · "
                f"Bid/Ask {escape_html(_fmt_num(opt_snap.bid))}/{escape_html(_fmt_num(opt_snap.ask))} · "
                f"Spread {escape_html(_fmt_pct(opt_snap.spread_pct, 1))} · "
                f"IV {escape_html(_fmt_pct(opt_snap.iv, 1))}"
            )

        if invalidation is not None:
            lines.append(f"Invalidation: stock {'below' if state.side == 'call' else 'above'} "
                         f"<b>{escape_html(_fmt_num(invalidation))}</b> "
                         f"(≥ {self.cfg.trigger_invalidate_atr_mult:.2f}× ATR5m)")

        return "\n".join(lines)
