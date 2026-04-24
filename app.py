"""FastAPI web UI for the IBKR swing-trading options scanner.

Run with:

    uvicorn app:app --reload --host 127.0.0.1 --port 8000

Open http://127.0.0.1:8000 in your browser.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

import math

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from cache import ScannerCache
from config import CONFIG, ScannerConfig
from main import load_universe
from peers import peer_analysis
from scanner import (
    ScanRow,
    filter_call_candidates,
    filter_put_candidates,
    liquidity_rejects,
    run_scan,
)
from telegram_client import TelegramClient
from triggers import TriggerEngine
from scheduler import ScannerScheduler, SCAN_LOCK
from latest_store import set_latest, get_latest

# One shared cache instance for the whole app.
CACHE: Optional[ScannerCache] = ScannerCache(CONFIG.cache_db_path) if CONFIG.cache_enabled else None

# Telegram + intraday trigger engine singletons.
TELEGRAM = TelegramClient(
    bot_token=CONFIG.telegram_bot_token,
    chat_id=CONFIG.telegram_chat_id,
    enabled=CONFIG.telegram_enabled,
)
ENGINE: Optional[TriggerEngine] = (
    TriggerEngine(CONFIG, CACHE, TELEGRAM) if (CACHE is not None and CONFIG.triggers_enabled) else None
)
SCHEDULER: Optional[ScannerScheduler] = (
    ScannerScheduler(CONFIG, CACHE) if CONFIG.scheduler_enabled else None
)

log = logging.getLogger("scanner.ui")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """FastAPI lifespan: start trigger engine + scheduler on boot, stop on shutdown."""
    if ENGINE is not None and CONFIG.triggers_autostart:
        try:
            await ENGINE.start()
        except Exception as e:  # noqa: BLE001
            log.warning("Failed to auto-start trigger engine: %s", e)
    if SCHEDULER is not None and CONFIG.scheduler_autostart:
        try:
            await SCHEDULER.start()
        except Exception as e:  # noqa: BLE001
            log.warning("Failed to auto-start scheduler: %s", e)
    try:
        yield
    finally:
        if SCHEDULER is not None:
            try:
                await SCHEDULER.stop()
            except Exception:  # noqa: BLE001
                pass
        if ENGINE is not None:
            try:
                await ENGINE.stop()
            except Exception:  # noqa: BLE001
                pass


app = FastAPI(title="IBKR Swing-Trading Options Scanner", lifespan=lifespan)

BASE_DIR = Path(__file__).parent
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


# ---------------------------------------------------------------------------
# In-memory job store
# ---------------------------------------------------------------------------
class ScanJob:
    def __init__(
        self,
        job_id: str,
        symbols: List[str],
        cfg: ScannerConfig,
        force_refresh: bool = False,
    ) -> None:
        self.id = job_id
        self.symbols = symbols
        self.cfg = cfg
        self.force_refresh = force_refresh
        self.status: str = "pending"   # pending | running | done | error
        self.error: Optional[str] = None
        self.done: int = 0
        self.total: int = len(symbols)
        self.current: Optional[str] = None
        self.started_at: datetime = datetime.now()
        self.finished_at: Optional[datetime] = None
        # Keyed by symbol so re-emits from the enrichment phase OVERWRITE
        # rather than append duplicate entries.
        self.rows_by_symbol: Dict[str, Dict[str, Any]] = {}
        self.recent_log: List[Dict[str, Any]] = []  # rolling last 20 events
        # Phase tracking so the UI can display an enrichment progress bar
        # separately from Phase 1 (analyze). ``phase`` is one of
        # "analyze" | "enrich" | None.
        self.phase: Optional[str] = "analyze"
        self.enrich_done: int = 0
        self.enrich_total: int = 0

    @property
    def rows(self) -> List[Dict[str, Any]]:
        return list(self.rows_by_symbol.values())


JOBS: Dict[str, ScanJob] = {}


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------
class StartScanRequest(BaseModel):
    symbols: Optional[List[str]] = None
    universe_file: Optional[str] = None
    force_refresh: Optional[bool] = False
    scan_mode: Optional[str] = None
    overbought_rsi: Optional[float] = None
    oversold_rsi: Optional[float] = None
    call_rsi_min: Optional[float] = None
    call_rsi_max: Optional[float] = None
    put_rsi_min: Optional[float] = None
    put_rsi_max: Optional[float] = None
    sr_proximity_pct: Optional[float] = None
    max_iv_rank_for_buying: Optional[float] = None
    primary_iv_lookback_weeks: Optional[int] = None
    min_atr_pct: Optional[float] = None
    min_adv_usd: Optional[float] = None
    earnings_cooldown_days: Optional[int] = None
    enrich_options: Optional[bool] = None
    top_n: Optional[int] = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _make_cfg(req: StartScanRequest) -> ScannerConfig:
    """Clone CONFIG and apply UI overrides."""
    from dataclasses import replace
    cfg = replace(CONFIG)  # shallow clone (new dict for mutable fields preserved)
    cfg.weights = dict(CONFIG.weights)

    if req.scan_mode: cfg.scan_mode = req.scan_mode.lower()
    if req.overbought_rsi is not None: cfg.overbought_rsi = req.overbought_rsi
    if req.oversold_rsi is not None: cfg.oversold_rsi = req.oversold_rsi
    if req.call_rsi_min is not None: cfg.call_rsi_min = req.call_rsi_min
    if req.call_rsi_max is not None: cfg.call_rsi_max = req.call_rsi_max
    if req.put_rsi_min is not None: cfg.put_rsi_min = req.put_rsi_min
    if req.put_rsi_max is not None: cfg.put_rsi_max = req.put_rsi_max
    if req.sr_proximity_pct is not None: cfg.sr_proximity_pct = req.sr_proximity_pct
    if req.max_iv_rank_for_buying is not None: cfg.max_iv_rank_for_buying = req.max_iv_rank_for_buying
    if req.primary_iv_lookback_weeks is not None: cfg.primary_iv_lookback_weeks = req.primary_iv_lookback_weeks
    if req.min_atr_pct is not None: cfg.min_atr_pct = req.min_atr_pct
    if req.min_adv_usd is not None: cfg.min_adv_usd = req.min_adv_usd
    if req.earnings_cooldown_days is not None: cfg.earnings_cooldown_days = req.earnings_cooldown_days
    if req.enrich_options is not None: cfg.enrich_options = bool(req.enrich_options)
    if req.top_n is not None: cfg.top_n = req.top_n
    return cfg


def _clean(v: Any) -> Any:
    """Recursively replace NaN / +-Inf with None so the value is JSON-safe."""
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return None
        return v
    if isinstance(v, dict):
        return {k: _clean(val) for k, val in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    # numpy scalars -> python scalars (and NaN handling)
    try:
        import numpy as np  # local import keeps startup snappy

        if isinstance(v, np.floating):
            f = float(v)
            return None if (math.isnan(f) or math.isinf(f)) else f
        if isinstance(v, np.integer):
            return int(v)
        if isinstance(v, np.bool_):
            return bool(v)
        if isinstance(v, np.ndarray):
            return [_clean(x) for x in v.tolist()]
    except ImportError:
        pass
    return v


def _row_to_dict(row: ScanRow, cfg: ScannerConfig) -> Dict[str, Any]:
    d = asdict(row)
    d["primary_iv_lookback_weeks"] = cfg.primary_iv_lookback_weeks
    d["primary_iv_rank"] = d.get(f"iv_rank_{cfg.primary_iv_lookback_weeks}w")
    return _clean(d)


async def _run_job(job: ScanJob) -> None:
    job.status = "running"

    async def _progress(
        symbol: str,
        done: int,
        total: int,
        row: Optional[ScanRow],
        meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        job.done = done
        job.total = total
        job.current = symbol or job.current
        if meta:
            phase = meta.get("phase")
            if phase:
                job.phase = phase
            if phase == "enrich":
                ed = meta.get("enrich_done")
                et = meta.get("enrich_total")
                if isinstance(ed, int):
                    job.enrich_done = ed
                if isinstance(et, int):
                    job.enrich_total = et
        event = _clean({
            "ts": datetime.now().isoformat(timespec="seconds"),
            "symbol": symbol,
            "phase": job.phase,
            "ok": row is not None,
            "rsi": row.rsi if row else None,
            "primary_iv_rank": (
                getattr(row, f"iv_rank_{job.cfg.primary_iv_lookback_weeks}w") if row else None
            ),
        })
        job.recent_log.append(event)
        job.recent_log = job.recent_log[-40:]
        if row is not None:
            # Upsert by symbol so enrichment re-emits overwrite the Phase-1 row
            # rather than creating duplicates.
            job.rows_by_symbol[row.symbol] = _row_to_dict(row, job.cfg)

    try:
        # Shared lock with the scheduler so a manual scan and a scheduled
        # scan can never run in parallel (same IBKR clientId).
        async with SCAN_LOCK:
            df = await run_scan(
                job.symbols,
                job.cfg,
                progress_cb=_progress,
                force_refresh=job.force_refresh,
                db_cache=CACHE,
            )
        # Publish the latest scan so other browsers / page refreshes can
        # render tables even though they never held this job_id.
        set_latest(
            df,
            source="manual",
            cfg_summary={
                "scan_mode": job.cfg.scan_mode,
                "primary_iv_lookback_weeks": job.cfg.primary_iv_lookback_weeks,
                "overbought_rsi": job.cfg.overbought_rsi,
                "oversold_rsi": job.cfg.oversold_rsi,
                "sr_proximity_pct": job.cfg.sr_proximity_pct,
                "max_iv_rank_for_buying": job.cfg.max_iv_rank_for_buying,
            },
        )
        job.status = "done"
    except Exception as e:  # noqa: BLE001
        log.exception("scan job %s failed", job.id)
        job.status = "error"
        job.error = str(e)
    finally:
        job.finished_at = datetime.now()
        job.current = None
        job.phase = None


# ---------------------------------------------------------------------------
# HTTP routes
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "defaults": {
                "scan_mode": CONFIG.scan_mode,
                "overbought_rsi": CONFIG.overbought_rsi,
                "oversold_rsi": CONFIG.oversold_rsi,
                "call_rsi_min": CONFIG.call_rsi_min,
                "call_rsi_max": CONFIG.call_rsi_max,
                "put_rsi_min": CONFIG.put_rsi_min,
                "put_rsi_max": CONFIG.put_rsi_max,
                "sr_proximity_pct": CONFIG.sr_proximity_pct,
                "max_iv_rank_for_buying": CONFIG.max_iv_rank_for_buying,
                "primary_iv_lookback_weeks": CONFIG.primary_iv_lookback_weeks,
                "min_atr_pct": CONFIG.min_atr_pct,
                "min_adv_usd": CONFIG.min_adv_usd,
                "earnings_cooldown_days": CONFIG.earnings_cooldown_days,
                "enrich_options": CONFIG.enrich_options,
                "top_n": CONFIG.top_n,
                "ib_host": CONFIG.ib_host,
                "ib_port": CONFIG.ib_port,
            },
        },
    )


@app.get("/api/universe")
async def api_universe() -> JSONResponse:
    try:
        syms = load_universe(CONFIG.universe_file)
    except FileNotFoundError:
        syms = []
    return JSONResponse({"universe_file": CONFIG.universe_file, "symbols": syms, "count": len(syms)})


@app.post("/api/scan")
async def api_start_scan(req: StartScanRequest) -> JSONResponse:
    if req.symbols:
        symbols = [s.strip().upper() for s in req.symbols if s and s.strip()]
    else:
        path = req.universe_file or CONFIG.universe_file
        try:
            symbols = load_universe(path)
        except FileNotFoundError as e:
            raise HTTPException(status_code=400, detail=str(e))

    if not symbols:
        raise HTTPException(status_code=400, detail="No symbols to scan.")

    cfg = _make_cfg(req)

    job_id = uuid.uuid4().hex[:12]
    job = ScanJob(job_id, symbols, cfg, force_refresh=bool(req.force_refresh))
    JOBS[job_id] = job

    asyncio.create_task(_run_job(job))

    return JSONResponse({"job_id": job_id, "total": job.total})


def _job_or_404(job_id: str) -> ScanJob:
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job id")
    return job


@app.get("/api/scan/{job_id}/status")
async def api_job_status(job_id: str) -> JSONResponse:
    job = _job_or_404(job_id)
    return JSONResponse(
        {
            "job_id": job.id,
            "status": job.status,
            "error": job.error,
            "done": job.done,
            "total": job.total,
            "current": job.current,
            "phase": job.phase,
            "enrich_done": job.enrich_done,
            "enrich_total": job.enrich_total,
            "started_at": job.started_at.isoformat(timespec="seconds"),
            "finished_at": job.finished_at.isoformat(timespec="seconds") if job.finished_at else None,
            "recent_log": job.recent_log[-20:],
        }
    )


# ---------------------------------------------------------------------------
# Trigger engine endpoints
# ---------------------------------------------------------------------------
@app.get("/api/triggers/status")
async def api_triggers_status() -> JSONResponse:
    if ENGINE is None:
        return JSONResponse({"enabled": False, "reason": "triggers disabled or cache off"})
    s = ENGINE.status.as_dict()
    s["enabled"] = True
    s["telegram_configured"] = TELEGRAM.configured
    return JSONResponse(s)


@app.post("/api/triggers/start")
async def api_triggers_start() -> JSONResponse:
    if ENGINE is None:
        raise HTTPException(status_code=400, detail="engine disabled")
    await ENGINE.start()
    return JSONResponse(ENGINE.status.as_dict())


@app.post("/api/triggers/stop")
async def api_triggers_stop() -> JSONResponse:
    if ENGINE is None:
        raise HTTPException(status_code=400, detail="engine disabled")
    await ENGINE.stop()
    return JSONResponse(ENGINE.status.as_dict())


@app.get("/api/triggers/states")
async def api_triggers_states() -> JSONResponse:
    """Return the in-memory per-(symbol, side) state snapshot.

    Each entry carries a ``last_gates`` block with the per-gate
    pass/fail snapshot evaluated on the most recently completed 5m
    bar, so the UI can show which conditions are still missing for a
    candidate to fire.
    """
    if ENGINE is None:
        return JSONResponse({"states": []})
    return JSONResponse(_clean({"states": ENGINE.states_snapshot()}))


# ---------------------------------------------------------------------------
# Scheduler endpoints
# ---------------------------------------------------------------------------
@app.get("/api/scheduler/status")
async def api_scheduler_status() -> JSONResponse:
    if SCHEDULER is None:
        return JSONResponse({"enabled": False, "reason": "SCHEDULER_ENABLED=false"})
    d = SCHEDULER.status.as_dict()
    d["enabled"] = True
    return JSONResponse(d)


@app.post("/api/scheduler/start")
async def api_scheduler_start() -> JSONResponse:
    if SCHEDULER is None:
        raise HTTPException(status_code=400, detail="scheduler disabled")
    await SCHEDULER.start()
    return JSONResponse(SCHEDULER.status.as_dict())


@app.post("/api/scheduler/stop")
async def api_scheduler_stop() -> JSONResponse:
    if SCHEDULER is None:
        raise HTTPException(status_code=400, detail="scheduler disabled")
    await SCHEDULER.stop()
    return JSONResponse(SCHEDULER.status.as_dict())


@app.post("/api/scheduler/run-now")
async def api_scheduler_run_now() -> JSONResponse:
    """Kick off an immediate scheduled-style scan (non-blocking)."""
    if SCHEDULER is None:
        raise HTTPException(status_code=400, detail="scheduler disabled")
    asyncio.create_task(SCHEDULER.run_now())
    return JSONResponse({"queued": True, **SCHEDULER.status.as_dict()})


@app.post("/api/telegram/test")
async def api_telegram_test() -> JSONResponse:
    if not TELEGRAM.configured:
        raise HTTPException(status_code=400, detail="Telegram bot_token / chat_id not configured")
    ok = await TELEGRAM.test()
    return JSONResponse({"ok": ok})


@app.get("/api/watchlist")
async def api_watchlist() -> JSONResponse:
    if CACHE is None:
        return JSONResponse({"enabled": False, "rows": []})
    rows = CACHE.watchlist_get()
    return JSONResponse({"enabled": True, "rows": rows})


class WatchlistPushRequest(BaseModel):
    rows: List[Dict[str, Any]]
    replace: bool = True


@app.post("/api/watchlist/push")
async def api_watchlist_push(req: WatchlistPushRequest) -> JSONResponse:
    if CACHE is None:
        raise HTTPException(status_code=400, detail="cache disabled")
    if req.replace:
        CACHE.watchlist_clear()
    n = CACHE.watchlist_upsert(req.rows)
    return JSONResponse({"upserted": n, "rows": CACHE.watchlist_get()})


@app.post("/api/watchlist/clear")
async def api_watchlist_clear(side: Optional[str] = None) -> JSONResponse:
    if CACHE is None:
        raise HTTPException(status_code=400, detail="cache disabled")
    n = CACHE.watchlist_clear(side)
    return JSONResponse({"cleared": n})


@app.get("/api/alerts/recent")
async def api_alerts_recent(limit: int = 50) -> JSONResponse:
    if CACHE is None:
        return JSONResponse({"alerts": []})
    return JSONResponse({"alerts": CACHE.alerts_recent(limit)})


# ---------------------------------------------------------------------------
# Health endpoint (degraded-mode UI banner)
# ---------------------------------------------------------------------------
@app.get("/api/diagnostic/option")
async def api_diagnostic_option(
    symbol: str,
    side: str = "call",
    price: Optional[float] = None,
    dte: Optional[int] = None,
) -> JSONResponse:
    """Standalone option-snapshot test for a single symbol.

    Useful when the UI shows empty bid/ask/IV/OI/volume for a candidate:
    hit this endpoint to see exactly what IBKR returns and which strike
    was picked. Opens its own IBKR connection (clientId offset by +9).
    """
    from ibkr_client import IBKRClient

    side = side.lower()
    if side not in ("call", "put"):
        raise HTTPException(status_code=400, detail="side must be 'call' or 'put'")

    client = IBKRClient(
        CONFIG.ib_host,
        CONFIG.ib_port,
        CONFIG.ib_client_id + 9,
        CONFIG.market_data_type,
    )
    try:
        await client.connect()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"IBKR connect failed: {e}")

    result: Dict[str, Any] = {
        "symbol": symbol.upper(),
        "side": side,
        "market_data_type": CONFIG.market_data_type,
    }
    try:
        contract = await client.qualify_stock(symbol)
        if contract is None:
            result["error"] = "qualify_stock returned None"
            return JSONResponse(result)

        # If no price was given, use the cache first (fast), then fall back
        # to a fresh IBKR historical call.
        if price is None and CACHE is not None:
            try:
                cached = CACHE.bars_get(symbol)
                if not cached.empty:
                    price = float(cached["close"].iloc[-1])
                    result["price_source"] = "cache"
            except Exception:  # noqa: BLE001
                pass
        if price is None:
            try:
                bars = await client.historical_bars(contract, duration="5 D", bar_size="1 day")
                if not bars.empty:
                    price = float(bars["close"].iloc[-1])
                    result["price_source"] = "ibkr_historical"
            except Exception as e:  # noqa: BLE001
                result["price_lookup_error"] = str(e)
        result["underlying_price"] = price

        chain = await client.get_option_chain_params(contract)
        if chain is None:
            result["error"] = "no option chain returned (reqSecDefOptParams empty)"
            return JSONResponse(result)
        result["chain"] = {
            "exchange": chain.get("exchange"),
            "trading_class": chain.get("trading_class"),
            "n_expirations": len(chain.get("expirations") or []),
            "n_strikes": len(chain.get("strikes") or []),
        }

        snap = await client.atm_option_snapshot(
            contract,
            underlying_price=price or 0.0,
            right="C" if side == "call" else "P",
            dte_target=dte or CONFIG.option_dte_target,
            dte_min=CONFIG.option_dte_min,
            dte_max=CONFIG.option_dte_max,
            wait_seconds=max(8.0, CONFIG.option_tick_wait_s),
            chain_params=chain,
        )
        if snap is None:
            result["error"] = (
                "atm_option_snapshot returned None (no strike qualified within "
                "MAX_STRIKE_ATTEMPTS=6 nearest to underlying_price)"
            )
        else:
            result["snapshot"] = {
                "expiry": snap.expiry,
                "dte": snap.dte,
                "right": snap.right,
                "strike": snap.strike,
                "underlying_price": snap.underlying_price,
                "bid": snap.bid,
                "ask": snap.ask,
                "mid": snap.mid,
                "last": snap.last,
                "iv": snap.iv,
                "delta": snap.delta,
                "volume": snap.volume,
                "open_interest": snap.open_interest,
                "spread_pct": snap.spread_pct,
            }
            # Convenience: flag empty market data clearly.
            if snap.bid is None and snap.ask is None and snap.last is None:
                result["empty_market_data"] = True
                result["hint"] = (
                    "No bid/ask/last returned. This is almost always a missing "
                    "OPRA options market-data subscription on your IBKR account. "
                    "For free delayed data set MARKET_DATA_TYPE=3 in .env and restart."
                )
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass
    return JSONResponse(result)


@app.get("/api/health")
async def api_health() -> JSONResponse:
    """One-stop health snapshot so the UI can render a degraded-mode banner."""
    now = datetime.now().astimezone()

    engine_running = bool(ENGINE and ENGINE.status.running)
    engine_connected = bool(ENGINE and ENGINE.status.connected)
    newest_bar_ts = getattr(ENGINE.status, "newest_bar_ts", None) if ENGINE else None
    last_bar_age_s: Optional[int] = None
    if newest_bar_ts:
        try:
            last = datetime.fromisoformat(newest_bar_ts)
            if last.tzinfo is None:
                last = last.replace(tzinfo=now.tzinfo)
            last_bar_age_s = int((now - last).total_seconds())
        except Exception:  # noqa: BLE001
            pass

    # Are we inside the window the engine actually evaluates? If not
    # (outside RTH, or inside the opening/closing skip minutes), "waiting"
    # is the expected state and should be reported as 'idle', not a warning.
    try:
        from triggers import _in_rth_now as _rth_now  # lazy import to avoid cycles
        within_eval_window = _rth_now(
            CONFIG.trigger_skip_first_n_minutes,
            CONFIG.trigger_skip_last_n_minutes,
        ) if CONFIG.trigger_rth_only else True
    except Exception:  # noqa: BLE001
        within_eval_window = True

    # Watchlist size (engine needs at least one entry to subscribe anywhere).
    wl_count = 0
    try:
        if CACHE is not None:
            wl_count = len(CACHE.watchlist_get())
    except Exception:  # noqa: BLE001
        pass

    # Classification:
    #   engine off          -> 'unknown'
    #   outside RTH/skip    -> 'idle'      (grey, expected)
    #   no watchlist        -> 'idle'      (grey, expected)
    #   no bars seen yet    -> 'waiting'   (grey-ish, brief)
    #   fresh bar           -> 'healthy'   (green)
    #   old bar             -> 'stale' / 'degraded'
    live_bars = "unknown"
    if engine_running:
        if not within_eval_window:
            live_bars = "idle"
        elif wl_count == 0:
            live_bars = "idle"
        elif last_bar_age_s is None:
            live_bars = "waiting"
        elif last_bar_age_s <= 600:
            live_bars = "healthy"
        elif last_bar_age_s <= 1800:
            live_bars = "stale"
        else:
            live_bars = "degraded"

    # Cache freshness: newest bar in the daily-bars cache.
    cache_stats = CACHE.stats().as_dict() if CACHE else None
    cache_newest_bar = (cache_stats or {}).get("newest_bar")

    # Earnings source mix: peek at recent alerts + a few rows of watchlist to
    # roughly report where earnings data came from.
    earnings_sources: Dict[str, int] = {"csv": 0, "cached": 0, "ibkr": 0, "unknown": 0}
    # We don't store per-row earnings source on watchlist at the moment, so
    # infer loosely from the presence of days_to_earnings.
    if CACHE is not None:
        for row in CACHE.watchlist_get():
            dte = row.get("days_to_earnings")
            if dte is None:
                earnings_sources["unknown"] += 1
            else:
                earnings_sources["cached"] += 1

    scheduler_block: Dict[str, Any] = {"enabled": False}
    if SCHEDULER is not None:
        s = SCHEDULER.status
        scheduler_block = {
            "enabled": s.enabled,
            "running": s.running,
            "next_run_at": s.next_run_at,
            "last_run_ok": s.last_run_ok,
            "last_run_finished_at": s.last_run_finished_at,
        }

    return JSONResponse({
        "ibkr": {
            "trigger_connected": engine_connected,
            "trigger_client_id": CONFIG.trigger_client_id,
            "scanner_client_id": CONFIG.ib_client_id,
        },
        "engine": {
            "enabled": ENGINE is not None,
            "running": engine_running,
            "mode": ENGINE.status.mode if ENGINE else None,
            "last_tick_at": ENGINE.status.last_tick_at if ENGINE else None,
            "newest_bar_ts": newest_bar_ts,
            "last_bar_age_s": last_bar_age_s,
            "live_bars": live_bars,
            "within_eval_window": within_eval_window,
            "watchlist_size": wl_count,
            "rth_only": CONFIG.trigger_rth_only,
            "skip_first_n_minutes": CONFIG.trigger_skip_first_n_minutes,
            "skip_last_n_minutes": CONFIG.trigger_skip_last_n_minutes,
            "error": ENGINE.status.error if ENGINE else None,
        },
        "scheduler": scheduler_block,
        "telegram": {
            "enabled": TELEGRAM.enabled,
            "configured": TELEGRAM.configured,
            "active": TELEGRAM.active,
        },
        "cache": {
            "enabled": CACHE is not None,
            "newest_bar": cache_newest_bar,
            "symbols_with_bars": (cache_stats or {}).get("symbols_with_bars"),
            "bars_rows": (cache_stats or {}).get("bars_rows"),
        },
        "earnings_sources": earnings_sources,
    })


@app.get("/api/cache/stats")
async def api_cache_stats() -> JSONResponse:
    if CACHE is None:
        return JSONResponse({"enabled": False})
    s = CACHE.stats().as_dict()
    s["enabled"] = True
    return JSONResponse(s)


@app.post("/api/cache/clear")
async def api_cache_clear(scope: str = "all") -> JSONResponse:
    if CACHE is None:
        raise HTTPException(status_code=400, detail="cache disabled")
    try:
        CACHE.clear(scope)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return JSONResponse({"cleared": scope, **CACHE.stats().as_dict()})


@app.get("/api/scan/latest")
async def api_scan_latest() -> JSONResponse:
    """Return the most recently completed scan (manual or scheduled).

    Lets any browser render the candidate tables even if it didn't issue
    the scan itself. Survives page refreshes.
    """
    snap = get_latest()
    df = snap.get("df")
    if df is None or (hasattr(df, "empty") and df.empty):
        return JSONResponse({
            "available": False,
            "scanned_at": snap.get("at"),
            "source": snap.get("source"),
            "put_candidates": [],
            "call_candidates": [],
            "all": [],
            "cfg": snap.get("cfg") or {},
        })

    # Re-apply the top-N filter using the most recent CONFIG so the tables
    # line up with current UI filter settings.
    import pandas as pd  # noqa: WPS433

    puts = filter_put_candidates(df, CONFIG)
    calls = filter_call_candidates(df, CONFIG)
    put_rejects = liquidity_rejects(df, CONFIG, "put")
    call_rejects = liquidity_rejects(df, CONFIG, "call")

    def _records(frame: pd.DataFrame) -> List[Dict[str, Any]]:
        if frame.empty:
            return []
        return [_clean(r) for r in frame.to_dict(orient="records")]

    cfg_out = dict(snap.get("cfg") or {})
    cfg_out.setdefault("primary_iv_lookback_weeks", CONFIG.primary_iv_lookback_weeks)

    return JSONResponse({
        "available": True,
        "scanned_at": snap.get("at"),
        "source": snap.get("source"),
        "rows": snap.get("rows"),
        "put_candidates": _records(puts),
        "call_candidates": _records(calls),
        "put_filtered": _records(put_rejects),
        "call_filtered": _records(call_rejects),
        "all": _records(df.sort_values("symbol")),
        "cfg": cfg_out,
    })


# ---------------------------------------------------------------------------
# Peer / sector confirmation
# ---------------------------------------------------------------------------
@app.get("/api/peers/{symbol}")
async def api_peers(symbol: str) -> JSONResponse:
    """Return per-peer trend + multi-horizon % change for the sector
    the given candidate belongs to.

    Payload shape::

        {
          "focal": "AAPL",
          "sector_etf": "XLK",
          "sector_name": "Technology",
          "lookbacks": [7, 14, 30, 60, 90],
          "focal_row": {...},
          "peers": [ { "symbol":"MSFT", "label":"up", "sma_slope":..., "pct_change":{"7":0.012, ...} }, ... ],
          "aggregate": { "total":37, "up":22, "down":6, "flat":9, ...,
                         "call_confirm_pct":59.5, "put_confirm_pct":16.2 }
        }

    The UI lazy-fetches this when a candidate row is expanded so the
    initial results render stays snappy on large universes.
    """
    if CACHE is None:
        raise HTTPException(status_code=400, detail="cache disabled")
    sym = (symbol or "").strip().upper()
    if not sym:
        raise HTTPException(status_code=422, detail="symbol required")

    # Use the same trend knobs the scanner uses so peer and focal
    # labels line up semantically. Users can override in the URL via
    # query params if they want to A/B a different SMA length without
    # touching .env.
    try:
        payload = await asyncio.to_thread(
            peer_analysis,
            sym,
            CACHE,
            sma_period=int(CONFIG.trend_sma_period),
            slope_window=int(CONFIG.trend_slope_window),
        )
    except Exception as e:  # noqa: BLE001
        log.exception("peer_analysis failed for %s: %s", sym, e)
        raise HTTPException(status_code=500, detail=f"peer analysis failed: {e}") from e

    return JSONResponse(_clean(payload))


# ---------------------------------------------------------------------------
# Backtest
# ---------------------------------------------------------------------------
# In-memory registry of running backtest jobs, keyed by the DB row id.
# Same-shape as ScanJob so the UI can poll status cheaply.
_BT_JOBS: Dict[int, Dict[str, Any]] = {}
_BT_LOCK = asyncio.Lock()


class BacktestRunRequest(BaseModel):
    start: str = Field(..., description="YYYY-MM-DD")
    end: str = Field(..., description="YYYY-MM-DD")
    label: Optional[str] = None
    top_n: Optional[int] = 10
    universe: Optional[List[str]] = None
    # Optional trend-classifier overrides. Leave unset to inherit the
    # live ScannerConfig / .env values. Example use-case: run the same
    # window twice with ``trend_sma_period=50`` and ``=100`` to see how
    # a longer trend horizon changes the call/put mix.
    trend_sma_period: Optional[int] = Field(
        default=None, ge=10, le=400,
        description="SMA period for daily trend label",
    )
    trend_slope_window: Optional[int] = Field(
        default=None, ge=3, le=60,
        description="Bars used to measure SMA slope",
    )
    trend_min_slope_pct: Optional[float] = Field(
        default=None, ge=0.0, le=0.01,
        description="Min |slope|/bar to qualify as up/down",
    )


@app.post("/api/backtest/runs")
async def api_backtest_run(req: BacktestRunRequest) -> JSONResponse:
    """Kick off a signal-walk backtest in the background. Returns the
    ``run_id`` immediately; poll ``/api/backtest/runs/{id}/status`` for
    progress."""
    if CACHE is None:
        raise HTTPException(status_code=400, detail="cache disabled — backtest needs cached bars")

    from datetime import date as _date

    from backtest import BacktestConfig
    from backtest.bt_signal_walk import run_signal_walk
    from universe import SP100_SYMBOLS

    try:
        start_d = _date.fromisoformat(req.start)
        end_d = _date.fromisoformat(req.end)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"bad date: {e}") from e
    if end_d < start_d:
        raise HTTPException(status_code=400, detail="end must be >= start")

    bt_cfg = BacktestConfig(
        top_n_per_side=int(req.top_n or 10),
        trend_sma_period=req.trend_sma_period,
        trend_slope_window=req.trend_slope_window,
        trend_min_slope_pct=req.trend_min_slope_pct,
    )
    universe = req.universe or SP100_SYMBOLS

    # Create the run row up front so the UI has an id even before the
    # background task begins.
    run_id = CACHE.bt_run_create(
        label=req.label,
        start_date=start_d,
        end_date=end_d,
        universe=list(universe),
        cfg_summary={
            "top_n": bt_cfg.top_n_per_side,
            "scan_mode": CONFIG.scan_mode,
            "primary_iv_lookback_weeks": CONFIG.primary_iv_lookback_weeks,
            "earnings_score_neutral": bt_cfg.earnings_score_neutral,
            "liquidity_floor_adv_only": bt_cfg.liquidity_floor_adv_only,
            "trend_sma_period": (
                int(bt_cfg.trend_sma_period)
                if bt_cfg.trend_sma_period is not None
                else CONFIG.trend_sma_period
            ),
            "trend_slope_window": (
                int(bt_cfg.trend_slope_window)
                if bt_cfg.trend_slope_window is not None
                else CONFIG.trend_slope_window
            ),
            "trend_min_slope_pct": (
                float(bt_cfg.trend_min_slope_pct)
                if bt_cfg.trend_min_slope_pct is not None
                else CONFIG.trend_min_slope_pct
            ),
        },
        notes="queued",
    )

    state: Dict[str, Any] = {
        "run_id": run_id,
        "status": "queued",
        "stage": "signal_walk",
        "done": 0,
        "total": 0,
        "current_date": None,
        "error": None,
    }
    _BT_JOBS[run_id] = state

    def _progress(done: int, total: int, current: str) -> None:
        state["done"] = done
        state["total"] = total
        state["current_date"] = current
        state["status"] = "running"

    async def _run_task() -> None:
        try:
            state["status"] = "running"
            await asyncio.to_thread(
                run_signal_walk,
                start_d,
                end_d,
                cache=CACHE,
                cfg=CONFIG,
                bt_cfg=bt_cfg,
                universe=list(universe),
                label=req.label,
                run_id=run_id,
                progress=_progress,
            )
            state["status"] = "signal_walk_done"
        except Exception as e:  # noqa: BLE001
            log.exception("backtest run %s failed", run_id)
            state["status"] = "failed"
            state["error"] = str(e)

    asyncio.create_task(_run_task())
    return JSONResponse({"run_id": run_id, "status": "queued"})


@app.get("/api/backtest/runs")
async def api_backtest_runs_list() -> JSONResponse:
    if CACHE is None:
        return JSONResponse({"runs": []})
    runs = CACHE.bt_runs_list(limit=50)
    for r in runs:
        try:
            r["universe"] = json.loads(r.get("universe_json") or "[]")
        except Exception:  # noqa: BLE001
            r["universe"] = []
        try:
            r["cfg"] = json.loads(r.get("cfg_json") or "{}")
        except Exception:  # noqa: BLE001
            r["cfg"] = {}
        r.pop("universe_json", None)
        r.pop("cfg_json", None)
        # Attach live progress if still in flight.
        live = _BT_JOBS.get(int(r["id"]))
        if live:
            r["progress"] = {"done": live["done"], "total": live["total"],
                             "current_date": live["current_date"]}
    return JSONResponse({"runs": _clean(runs)})


@app.get("/api/backtest/runs/{run_id}/status")
async def api_backtest_status(run_id: int) -> JSONResponse:
    if CACHE is None:
        raise HTTPException(status_code=400, detail="cache disabled")
    run = CACHE.bt_run_get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")
    live = _BT_JOBS.get(int(run_id), {})
    return JSONResponse(_clean({
        "run_id": run_id,
        "status": run.get("status"),
        "db_status": run.get("status"),
        "progress": {
            "done": live.get("done", 0),
            "total": live.get("total", 0),
            "current_date": live.get("current_date"),
            "error": live.get("error"),
        },
        "start_date": run.get("start_date"),
        "end_date": run.get("end_date"),
        "notes": run.get("notes"),
        "finished_at": run.get("finished_at"),
    }))


@app.get("/api/backtest/runs/{run_id}/candidates")
async def api_backtest_candidates(
    run_id: int,
    date: Optional[str] = None,
    side: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
) -> JSONResponse:
    if CACHE is None:
        raise HTTPException(status_code=400, detail="cache disabled")
    run = CACHE.bt_run_get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")

    # Guardrail. ``limit=0`` means "no paging" -> dump everything (with a
    # hard ceiling so a stray click can't OOM the browser).
    lim = int(limit) if limit and int(limit) > 0 else None
    off = max(0, int(offset))
    rows = CACHE.bt_candidates_for_date(
        run_id, as_of=date, side=side,
        limit=lim if lim is not None else 100_000,
        offset=off,
        order_desc=True,  # newest-first for the UI
    )
    total_all = CACHE.bt_candidates_count(run_id, as_of=date, side=side)
    dates = CACHE.bt_candidates_distinct_dates(run_id)
    return JSONResponse(_clean({
        "run_id": run_id,
        "date": date,
        "side": side,
        "dates": dates,
        "candidates": rows,
        "returned": len(rows),
        "total_all": int(total_all),
        "offset": off,
        "page_size": lim if lim is not None else total_all,
        "truncated": (lim is not None) and (off + len(rows) < total_all),
        "total": len(rows),  # back-compat
    }))


# --------------------------------------------------------------------- #
# Backtest: replay (intraday)
# --------------------------------------------------------------------- #
class BacktestReplayRequest(BaseModel):
    forward_days: Optional[int] = 30
    take_profit_only: Optional[bool] = Field(
        default=False,
        description="If true, replay ignores stop-loss touches; exits on target, timestop, or end of 5m data only.",
    )


@app.post("/api/backtest/runs/{run_id}/replay")
async def api_backtest_replay(run_id: int, req: BacktestReplayRequest) -> JSONResponse:
    """Run the intraday trigger replay over an existing run's candidates.

    Requires that ``bt_fetch_5m`` has been run for this ``run_id`` first
    (we surface a 412 with the expected CLI hint if no 5m bars exist
    for any of the candidates).
    """
    if CACHE is None:
        raise HTTPException(status_code=400, detail="cache disabled")
    run = CACHE.bt_run_get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")

    from backtest.bt_replay import run_replay

    state: Dict[str, Any] = _BT_JOBS.setdefault(int(run_id), {
        "run_id": run_id, "status": "queued", "stage": "replay",
        "done": 0, "total": 0, "current_date": None, "error": None,
    })
    state["stage"] = "replay"
    state["status"] = "queued"
    state["error"] = None

    def _progress(done: int, total: int, label: str) -> None:
        state["done"] = done
        state["total"] = total
        state["current_date"] = label
        state["status"] = "running"

    async def _task() -> None:
        try:
            state["status"] = "running"
            summary = await asyncio.to_thread(
                run_replay,
                int(run_id),
                cache=CACHE,
                cfg=CONFIG,
                forward_days=int(req.forward_days or 30),
                take_profit_only=bool(req.take_profit_only),
                progress_cb=_progress,
            )
            state["status"] = "replay_done"
            state["summary"] = summary
        except Exception as e:  # noqa: BLE001
            log.exception("backtest replay run %s failed", run_id)
            state["status"] = "failed"
            state["error"] = str(e)

    asyncio.create_task(_task())
    return JSONResponse({"run_id": run_id, "status": "queued", "stage": "replay"})


@app.get("/api/backtest/runs/{run_id}/trades")
async def api_backtest_trades(
    run_id: int,
    side: Optional[str] = None,
    profile: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
) -> JSONResponse:
    if CACHE is None:
        raise HTTPException(status_code=400, detail="cache disabled")
    run = CACHE.bt_run_get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")

    # ``limit=0`` means "no paging" -> dump everything (with the same
    # safety ceiling as the candidates endpoint).
    lim = int(limit) if limit and int(limit) > 0 else 100_000
    off = max(0, int(offset))

    rows = CACHE.bt_trades_list(
        run_id, side=side, profile=profile,
        limit=lim, offset=off,
    )
    for r in rows:
        try:
            r["meta"] = json.loads(r.pop("meta_json") or "{}")
        except Exception:  # noqa: BLE001
            r["meta"] = {}

    total_all = CACHE.bt_trades_count(run_id, side=side, profile=profile)

    return JSONResponse(_clean({
        "run_id": run_id,
        "side": side,
        "profile": profile,
        "trades": rows,
        "returned": len(rows),
        "total_all": int(total_all),
        "offset": off,
        "page_size": lim,
        "truncated": off + len(rows) < total_all,
        "total": len(rows),  # back-compat with older clients
    }))


@app.get("/api/backtest/runs/{run_id}/aggregates")
async def api_backtest_aggregates(run_id: int) -> JSONResponse:
    """Roll up a run's trades by ``profile``, ``side``, ``kind``, and
    ``score-quartile``. Used by the UI's aggregate table."""
    if CACHE is None:
        raise HTTPException(status_code=400, detail="cache disabled")
    run = CACHE.bt_run_get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")
    rows = CACHE.bt_trades_list(run_id, limit=100_000)
    if not rows:
        return JSONResponse(_clean({"run_id": run_id, "total": 0, "buckets": []}))

    df = pd.DataFrame(rows)
    df["pct_return"] = pd.to_numeric(df.get("pct_return"), errors="coerce")
    df["holding_bars"] = pd.to_numeric(df.get("holding_bars"), errors="coerce")
    df = df.dropna(subset=["pct_return"])

    def _agg(sub: pd.DataFrame) -> Dict[str, Any]:
        if sub.empty:
            return {}
        wins = (sub["pct_return"] > 0).sum()
        losses = (sub["pct_return"] <= 0).sum()
        total_win = float(sub.loc[sub["pct_return"] > 0, "pct_return"].sum() or 0.0)
        total_loss = float(-sub.loc[sub["pct_return"] <= 0, "pct_return"].sum() or 0.0)
        pf = (total_win / total_loss) if total_loss > 0 else (float("inf") if total_win > 0 else 0.0)
        return {
            "n": int(len(sub)),
            "win_rate": float(wins / len(sub)) if len(sub) else 0.0,
            "avg_return": float(sub["pct_return"].mean()),
            "median_return": float(sub["pct_return"].median()),
            "profit_factor": pf if pf != float("inf") else None,
            "avg_holding_bars": float(sub["holding_bars"].mean()) if "holding_bars" in sub else None,
            "wins": int(wins),
            "losses": int(losses),
        }

    overall = _agg(df)
    by_profile = {p: _agg(g) for p, g in df.groupby("profile", dropna=False)}
    by_side = {s: _agg(g) for s, g in df.groupby("side", dropna=False)}
    by_kind = {k: _agg(g) for k, g in df.groupby("kind", dropna=False)}
    by_exit = {r: _agg(g) for r, g in df.groupby("exit_reason", dropna=False)}

    return JSONResponse(_clean({
        "run_id": run_id,
        "total": int(len(df)),
        "overall": overall,
        "by_profile": by_profile,
        "by_side": by_side,
        "by_kind": by_kind,
        "by_exit_reason": by_exit,
    }))


@app.get("/api/backtest/runs/{run_id}/summary")
async def api_backtest_summary(run_id: int) -> JSONResponse:
    """Compact one-call snapshot of a backtest run's state, intended
    for the UI's "Run summary" card.

    Mirrors the CLI recap users get from ``bt_replay.py``: run config
    (label, dates, trend SMA / slope, top-N), candidate counts (total,
    by side, by profile), trade outcomes (target / stop / timestop)
    derived directly from ``backtest_trades`` so they reflect the
    post-dedup trades, not the pre-dedup fire counters in ``notes``,
    plus per-profile expectancy and a 5m-bars coverage probe so users
    can tell at a glance whether the replay phase has data to work
    with.
    """
    if CACHE is None:
        raise HTTPException(status_code=400, detail="cache disabled")
    run = CACHE.bt_run_get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")

    # Decode the JSON-typed columns that bt_run_get leaves as strings.
    cfg_summary: Dict[str, Any] = {}
    universe: List[str] = []
    try:
        cfg_summary = json.loads(run.get("cfg_json") or "{}")
    except Exception:  # noqa: BLE001
        pass
    try:
        universe = json.loads(run.get("universe_json") or "[]")
    except Exception:  # noqa: BLE001
        pass

    with CACHE._connect() as c:  # noqa: SLF001
        c.row_factory = sqlite3.Row

        # Candidate counts (total + breakdowns).
        cand_total = c.execute(
            "SELECT COUNT(*) FROM backtest_candidates WHERE run_id=?",
            (run_id,),
        ).fetchone()[0]
        cand_syms = c.execute(
            "SELECT COUNT(DISTINCT symbol) FROM backtest_candidates WHERE run_id=?",
            (run_id,),
        ).fetchone()[0]
        cand_dates = c.execute(
            "SELECT COUNT(DISTINCT as_of_date) FROM backtest_candidates WHERE run_id=?",
            (run_id,),
        ).fetchone()[0]
        cand_range = c.execute(
            "SELECT MIN(as_of_date), MAX(as_of_date) "
            "FROM backtest_candidates WHERE run_id=?",
            (run_id,),
        ).fetchone()
        by_side = {r["side"]: r["n"] for r in c.execute(
            "SELECT side, COUNT(*) n FROM backtest_candidates "
            "WHERE run_id=? GROUP BY side", (run_id,),
        )}
        by_profile = {r["profile"]: r["n"] for r in c.execute(
            "SELECT profile, COUNT(*) n FROM backtest_candidates "
            "WHERE run_id=? GROUP BY profile", (run_id,),
        )}

        # Trade outcomes (post-dedup).
        trade_total = c.execute(
            "SELECT COUNT(*) FROM backtest_trades WHERE run_id=?", (run_id,),
        ).fetchone()[0]
        outcomes = {r["exit_reason"]: r["n"] for r in c.execute(
            "SELECT exit_reason, COUNT(*) n FROM backtest_trades "
            "WHERE run_id=? GROUP BY exit_reason", (run_id,),
        )}

        # 5m bars coverage probe — how many of the run's symbols have any
        # bars cached. Useful "is the replay data ready?" signal.
        sym_rows = c.execute(
            "SELECT DISTINCT symbol FROM backtest_candidates WHERE run_id=?",
            (run_id,),
        ).fetchall()
        symbols_in_run = [r["symbol"] for r in sym_rows]
        if symbols_in_run:
            placeholders = ",".join("?" * len(symbols_in_run))
            covered = c.execute(
                f"SELECT COUNT(DISTINCT symbol) FROM bars_5m "
                f"WHERE symbol IN ({placeholders})",
                symbols_in_run,
            ).fetchone()[0]
        else:
            covered = 0

    # Per-profile expectancy (compact version of /aggregates - just the
    # numbers a swing trader cares about per profile).
    import pandas as pd  # noqa: WPS433 (lazy; pandas is only needed when trades exist)
    trade_rows = CACHE.bt_trades_list(run_id, limit=100_000)
    profile_perf: Dict[str, Dict[str, Any]] = {}
    if trade_rows:
        df = pd.DataFrame(trade_rows)
        df["pct_return"] = pd.to_numeric(df.get("pct_return"), errors="coerce")
        df = df.dropna(subset=["pct_return"])
        for prof, sub in df.groupby("profile", dropna=False):
            if sub.empty:
                continue
            wins = (sub["pct_return"] > 0).sum()
            total_win = float(sub.loc[sub["pct_return"] > 0, "pct_return"].sum() or 0.0)
            total_loss = float(-sub.loc[sub["pct_return"] <= 0, "pct_return"].sum() or 0.0)
            pf: Optional[float]
            if total_loss > 0:
                pf = total_win / total_loss
            else:
                pf = None if total_win > 0 else 0.0
            profile_perf[str(prof) if prof is not None else "unknown"] = {
                "n": int(len(sub)),
                "win_rate": float(wins / len(sub)),
                "avg_return": float(sub["pct_return"].mean()),
                "profit_factor": pf,
                "sum_return": float(sub["pct_return"].sum()),
            }

    # Pull the most informative bits of cfg_summary up to the top level
    # so the UI doesn't have to know the schema. Inherit what's missing
    # from the live ScannerConfig so older runs without trend overrides
    # still report sensible numbers.
    def _cfg(key: str, fallback: Any = None) -> Any:
        v = cfg_summary.get(key)
        return v if v is not None else fallback

    return JSONResponse(_clean({
        "run_id": run_id,
        "label": run.get("label"),
        "status": run.get("status"),
        "created_at": run.get("created_at"),
        "finished_at": run.get("finished_at"),
        "notes": run.get("notes"),
        "start_date": run.get("start_date"),
        "end_date": run.get("end_date"),
        "universe_size": len(universe),
        "cfg": {
            "scan_mode": _cfg("scan_mode"),
            "top_n": _cfg("top_n"),
            "trend_sma_period": _cfg("trend_sma_period", CONFIG.trend_sma_period),
            "trend_slope_window": _cfg("trend_slope_window", CONFIG.trend_slope_window),
            "trend_min_slope_pct": _cfg("trend_min_slope_pct", CONFIG.trend_min_slope_pct),
            "earnings_score_neutral": _cfg("earnings_score_neutral"),
            "liquidity_floor_adv_only": _cfg("liquidity_floor_adv_only"),
            "primary_iv_lookback_weeks": _cfg("primary_iv_lookback_weeks"),
        },
        "candidates": {
            "total": int(cand_total),
            "unique_symbols": int(cand_syms),
            "unique_dates": int(cand_dates),
            "first_date": cand_range[0] if cand_range else None,
            "last_date": cand_range[1] if cand_range else None,
            "by_side": by_side,
            "by_profile": by_profile,
        },
        "trades": {
            "total": int(trade_total),
            "by_exit_reason": outcomes,
            "by_profile": profile_perf,
        },
        "bars_5m_coverage": {
            "symbols_in_run": len(symbols_in_run),
            "symbols_with_bars": int(covered),
        },
    }))


# --------------------------------------------------------------------- #
# Backtest: single trade detail (chart + metadata)
# --------------------------------------------------------------------- #
@app.get("/trade/{trade_id}", response_class=HTMLResponse)
async def trade_detail_page(request: Request, trade_id: int) -> HTMLResponse:
    """Standalone page users land on when they click a trade row.

    Kept deliberately minimal on the server side - the actual chart and
    metadata rendering happens client-side from ``/api/backtest/trades/{id}``
    so the same data surface powers both humans and scripts.
    """
    return templates.TemplateResponse(
        "trade_detail.html",
        {"request": request, "trade_id": trade_id},
    )


@app.get("/api/backtest/trades/{trade_id}")
async def api_trade_detail(trade_id: int) -> JSONResponse:
    """Full detail payload for a single trade: the trade row itself, the
    originating candidate (for score/level/invalidation), a window of
    daily bars (~90 sessions of broader context), a window of 5m bars
    (entry/exit focus), and the latest known price so the UI can show
    "current price" on symbols with ongoing cache updates.
    """
    if CACHE is None:
        raise HTTPException(status_code=400, detail="cache disabled")

    with CACHE._connect() as c:  # noqa: SLF001
        c.row_factory = sqlite3.Row
        row = c.execute(
            "SELECT * FROM backtest_trades WHERE id = ?",
            (int(trade_id),),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="trade not found")
        trade = dict(row)
        try:
            trade["meta"] = json.loads(trade.pop("meta_json") or "{}")
        except Exception:  # noqa: BLE001
            trade["meta"] = {}

        # Neighboring trade ids for Prev / Next navigation on the
        # detail page. We match the Trades table's ORDER BY
        # (``fire_ts DESC, id DESC``) so clicking a row, then Next,
        # then Next... walks the exact same sequence the user sees in
        # the paginated table -- newest-first, with trade id as the
        # stable tie-breaker for the rare case of identical fire_ts.
        run_id = int(trade["run_id"])
        fire_ts = trade["fire_ts"]
        # "prev" = row one slot ABOVE the current one in the DESC
        # listing => larger (fire_ts, id). We pick the smallest such
        # tuple so we step by exactly one row.
        prev_row = c.execute(
            "SELECT id FROM backtest_trades "
            "WHERE run_id = ? AND (fire_ts > ? "
            "   OR (fire_ts = ? AND id > ?)) "
            "ORDER BY fire_ts ASC, id ASC LIMIT 1",
            (run_id, fire_ts, fire_ts, int(trade_id)),
        ).fetchone()
        # "next" = row one slot BELOW => smaller (fire_ts, id).
        next_row = c.execute(
            "SELECT id FROM backtest_trades "
            "WHERE run_id = ? AND (fire_ts < ? "
            "   OR (fire_ts = ? AND id < ?)) "
            "ORDER BY fire_ts DESC, id DESC LIMIT 1",
            (run_id, fire_ts, fire_ts, int(trade_id)),
        ).fetchone()
        prev_id = int(prev_row["id"]) if prev_row else None
        next_id = int(next_row["id"]) if next_row else None

        # Position indicator ("42 of 837") computed in a single pass
        # so the header can show how deep into the run the user is.
        total_in_run = c.execute(
            "SELECT COUNT(*) FROM backtest_trades WHERE run_id = ?",
            (run_id,),
        ).fetchone()[0]
        position = c.execute(
            "SELECT COUNT(*) FROM backtest_trades "
            "WHERE run_id = ? AND (fire_ts > ? "
            "   OR (fire_ts = ? AND id >= ?))",
            (run_id, fire_ts, fire_ts, int(trade_id)),
        ).fetchone()[0]

        # Originating candidate gives us score, level, invalidation_level,
        # target_level, atr, plus the rich meta_json with sector / trend
        # / RSI context we already show in the Candidates grid.
        cand_row = c.execute(
            "SELECT * FROM backtest_candidates "
            "WHERE run_id = ? AND as_of_date = ? AND symbol = ? AND side = ?",
            (
                int(trade["run_id"]),
                trade["as_of_date"],
                trade["symbol"],
                trade["side"],
            ),
        ).fetchone()
        candidate: Dict[str, Any] = {}
        if cand_row is not None:
            candidate = dict(cand_row)
            try:
                candidate["meta"] = json.loads(candidate.pop("meta_json") or "{}")
            except Exception:  # noqa: BLE001
                candidate["meta"] = {}

    # --- Chart windows -------------------------------------------------
    from datetime import timedelta as _td  # noqa: WPS433 (local)
    import pandas as pd  # noqa: WPS433 (lazy)
    symbol = str(trade["symbol"]).upper()
    fire_dt = datetime.fromisoformat(trade["fire_ts"]) if trade.get("fire_ts") else None
    exit_dt = datetime.fromisoformat(trade["exit_ts"]) if trade.get("exit_ts") else None

    # 5m window: 2 sessions before fire, 2 sessions after exit (or after
    # fire if still open). Plenty of room for the user to see the setup
    # building up and the exit playing out without downloading months
    # of tick data for a 2-hour trade.
    bars_5m: List[Dict[str, Any]] = []
    if fire_dt is not None:
        start5 = fire_dt - _td(days=3)
        end_anchor = exit_dt if exit_dt is not None else fire_dt
        end5 = end_anchor + _td(days=3)
        try:
            df5 = CACHE.bars_5m_get(symbol, start=start5, end=end5)
        except Exception:  # noqa: BLE001
            df5 = None
        if df5 is not None and not df5.empty:
            for ts, r in df5.iterrows():
                bars_5m.append({
                    "time": int(ts.timestamp()),  # UNIX seconds (UTC)
                    "open": float(r["open"]) if pd_notna(r.get("open")) else None,
                    "high": float(r["high"]) if pd_notna(r.get("high")) else None,
                    "low":  float(r["low"])  if pd_notna(r.get("low"))  else None,
                    "close": float(r["close"]) if pd_notna(r.get("close")) else None,
                    "volume": float(r["volume"]) if pd_notna(r.get("volume")) else 0.0,
                })

    # Daily window: last ~120 trading days around the entry (covers a
    # full SMA-100 trend context plus the exit).
    bars_daily: List[Dict[str, Any]] = []
    try:
        df_d = CACHE.bars_get(symbol)
    except Exception:  # noqa: BLE001
        df_d = None
    if df_d is not None and not df_d.empty and fire_dt is not None:
        # bars_get returns a date-indexed DataFrame. Select a generous
        # window around the entry date and downcast for JSON transport.
        idx = pd.to_datetime(df_d.index)
        try:
            df_d = df_d.copy()
            df_d.index = idx
        except Exception:  # noqa: BLE001
            pass
        lo = pd.Timestamp(fire_dt.date()) - pd.Timedelta(days=180)
        hi = pd.Timestamp(fire_dt.date()) + pd.Timedelta(days=60)
        if exit_dt is not None:
            hi = max(hi, pd.Timestamp(exit_dt.date()) + pd.Timedelta(days=30))
        window = df_d.loc[(idx >= lo) & (idx <= hi)]
        for ts, r in window.iterrows():
            # Lightweight-Charts accepts "YYYY-MM-DD" strings for daily.
            d = pd.Timestamp(ts).date().isoformat()
            bars_daily.append({
                "time": d,
                "open": float(r.get("open")) if pd_notna(r.get("open")) else None,
                "high": float(r.get("high")) if pd_notna(r.get("high")) else None,
                "low":  float(r.get("low"))  if pd_notna(r.get("low"))  else None,
                "close": float(r.get("close")) if pd_notna(r.get("close")) else None,
                "volume": float(r.get("volume")) if pd_notna(r.get("volume")) else 0.0,
            })

    # "Current price" = latest bar close we have on file (whichever tier
    # is fresher). Useful to gauge how the setup has aged relative to
    # the target / stop levels at a glance.
    current_price: Optional[float] = None
    if bars_5m:
        current_price = bars_5m[-1].get("close")
    if current_price is None and bars_daily:
        current_price = bars_daily[-1].get("close")

    # --- Risk / reward -------------------------------------------------
    rr: Optional[float] = None
    try:
        e = float(trade.get("entry_price"))
        s = float(trade.get("stop_price")) if trade.get("stop_price") is not None else None
        t = float(trade.get("target_price")) if trade.get("target_price") is not None else None
        if s is not None and t is not None and e != s:
            rr = abs(t - e) / abs(e - s)
    except (TypeError, ValueError):
        rr = None

    return JSONResponse(_clean({
        "trade": trade,
        "candidate": candidate,
        "current_price": current_price,
        "risk_reward": rr,
        "bars_5m": bars_5m,
        "bars_daily": bars_daily,
        "nav": {
            "prev_id": prev_id,
            "next_id": next_id,
            "position": int(position or 0),
            "total_in_run": int(total_in_run or 0),
        },
    }))


def pd_notna(v: Any) -> bool:
    """``pandas.notna`` that tolerates plain Python scalars."""
    try:
        import pandas as _pd  # noqa: WPS433
        return bool(_pd.notna(v))
    except Exception:  # noqa: BLE001
        return v is not None


@app.get("/api/scan/{job_id}/results")
async def api_job_results(job_id: str) -> JSONResponse:
    job = _job_or_404(job_id)
    if job.status == "error":
        raise HTTPException(status_code=500, detail=job.error or "Scan failed")

    cfg = job.cfg
    if not job.rows:
        return JSONResponse(
            {
                "status": job.status,
                "put_candidates": [],
                "call_candidates": [],
                "all": [],
                "cfg": {
                    "primary_iv_lookback_weeks": cfg.primary_iv_lookback_weeks,
                    "overbought_rsi": cfg.overbought_rsi,
                    "oversold_rsi": cfg.oversold_rsi,
                    "sr_proximity_pct": cfg.sr_proximity_pct,
                    "max_iv_rank_for_buying": cfg.max_iv_rank_for_buying,
                },
            }
        )

    import pandas as pd

    df = pd.DataFrame(job.rows)
    puts = filter_put_candidates(df, cfg)
    calls = filter_call_candidates(df, cfg)
    put_rejects = liquidity_rejects(df, cfg, "put")
    call_rejects = liquidity_rejects(df, cfg, "call")

    def _records(frame: pd.DataFrame) -> List[Dict[str, Any]]:
        if frame.empty:
            return []
        # Pandas keeps NaN inside numeric columns even after .where(notna, None).
        # Convert to records first, then scrub NaN/Inf recursively for safe JSON.
        recs = frame.to_dict(orient="records")
        return [_clean(r) for r in recs]

    return JSONResponse(
        {
            "status": job.status,
            "put_candidates": _records(puts),
            "call_candidates": _records(calls),
            # Rows that cleared every primary gate AND completed Phase-2
            # enrichment but were excluded for poor option liquidity.
            # Surfacing them removes the "candidate appears then
            # disappears" mystery during a live scan.
            "put_filtered": _records(put_rejects),
            "call_filtered": _records(call_rejects),
            "all": _records(df.sort_values("symbol")),
            "cfg": {
                "primary_iv_lookback_weeks": cfg.primary_iv_lookback_weeks,
                "overbought_rsi": cfg.overbought_rsi,
                "oversold_rsi": cfg.oversold_rsi,
                "sr_proximity_pct": cfg.sr_proximity_pct,
                "max_iv_rank_for_buying": cfg.max_iv_rank_for_buying,
            },
        }
    )
