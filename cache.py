"""SQLite-backed cache for IBKR historical data.

Rationale
---------
The expensive stuff in every scan is market data from IBKR:

* ~2 years of daily OHLCV bars per symbol
* ~1 year of 30-day ATM implied vol per symbol
* option-chain parameters (expirations + strikes)
* earnings dates

All four of these change slowly (most of them once per trading day,
at most), so re-pulling them on every scan is wasted requests and
wasted time. This module wraps a single SQLite file (default
``cache.db``) and provides upsert/get helpers with TTLs.

Design notes
------------
* SQLite with WAL mode so read/write can interleave safely while
  the async scanner is running.
* All writes go through INSERT OR REPLACE so re-pulling the tail of
  a series (e.g. today's still-moving bar) simply overwrites.
* Bars and IV are keyed by ``(symbol, date)``; chains by
  ``(symbol, exchange)``; earnings by ``symbol``.
* ``scan_runs`` logs a small summary of every completed scan so the
  UI can show "last scan was ..." even after a restart.
"""
from __future__ import annotations

import json
import logging
import random
import sqlite3
import threading
import time
import hashlib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

import pandas as pd

log = logging.getLogger(__name__)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
    symbol TEXT NOT NULL,
    date   TEXT NOT NULL,              -- ISO yyyy-mm-dd
    open   REAL,
    high   REAL,
    low    REAL,
    close  REAL,
    volume REAL,
    PRIMARY KEY (symbol, date)
);
CREATE INDEX IF NOT EXISTS idx_bars_symbol ON bars(symbol);

CREATE TABLE IF NOT EXISTS iv_history (
    symbol TEXT NOT NULL,
    date   TEXT NOT NULL,
    iv     REAL,
    PRIMARY KEY (symbol, date)
);
CREATE INDEX IF NOT EXISTS idx_iv_symbol ON iv_history(symbol);

CREATE TABLE IF NOT EXISTS option_chains (
    symbol         TEXT NOT NULL,
    exchange       TEXT NOT NULL,
    trading_class  TEXT,
    expirations    TEXT NOT NULL,   -- JSON list of YYYYMMDD strings
    strikes        TEXT NOT NULL,   -- JSON list of floats
    fetched_at     TEXT NOT NULL,   -- ISO timestamp (UTC)
    PRIMARY KEY (symbol, exchange)
);

CREATE TABLE IF NOT EXISTS earnings_cache (
    symbol         TEXT PRIMARY KEY,
    next_earnings  TEXT,             -- ISO YYYY-MM-DD or NULL (explicitly unknown)
    source         TEXT,             -- 'csv' | 'ibkr' | 'unknown'
    fetched_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scan_runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    mode         TEXT,
    symbols_n    INTEGER,
    put_top      TEXT,               -- JSON list
    call_top     TEXT                -- JSON list
);

CREATE TABLE IF NOT EXISTS watchlist (
    symbol              TEXT NOT NULL,
    side                TEXT NOT NULL,   -- 'call' | 'put'
    price               REAL,
    rsi                 REAL,
    atr_pct             REAL,
    trend_label         TEXT,
    nearest_support     REAL,
    nearest_resistance  REAL,
    score               REAL,
    iv_rank_primary     REAL,
    days_to_earnings    INTEGER,
    added_at            TEXT NOT NULL,
    meta                TEXT,            -- JSON blob for anything else
    state               TEXT DEFAULT 'NEW',     -- NEW | ARMED | TRIGGERED | COOLDOWN | INVALIDATED
    state_at            TEXT,
    state_reason        TEXT,
    PRIMARY KEY (symbol, side)
);
CREATE INDEX IF NOT EXISTS idx_watchlist_side ON watchlist(side);

CREATE TABLE IF NOT EXISTS alerts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol       TEXT NOT NULL,
    side         TEXT NOT NULL,
    kind         TEXT NOT NULL,          -- 'support_bounce', 'resistance_rejection', ...
    message      TEXT NOT NULL,
    triggered_at TEXT NOT NULL,
    delivered    INTEGER NOT NULL DEFAULT 0,
    details      TEXT                    -- JSON blob
);
CREATE INDEX IF NOT EXISTS idx_alerts_time ON alerts(triggered_at);
CREATE INDEX IF NOT EXISTS idx_alerts_sym  ON alerts(symbol, side, kind);

-- ---------------------------------------------------------------
-- Backtest tables. All rows for a given run are keyed by run_id so
-- multiple parallel experiments can live in one cache file.
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS bars_5m (
    symbol TEXT NOT NULL,
    ts     TEXT NOT NULL,              -- ISO UTC timestamp of bar START
    open   REAL,
    high   REAL,
    low    REAL,
    close  REAL,
    volume REAL,
    PRIMARY KEY (symbol, ts)
);
CREATE INDEX IF NOT EXISTS idx_bars_5m_symbol_ts ON bars_5m(symbol, ts);

CREATE TABLE IF NOT EXISTS bars_1m (
    symbol TEXT NOT NULL,
    ts     TEXT NOT NULL,              -- ISO UTC timestamp of bar START
    open   REAL,
    high   REAL,
    low    REAL,
    close  REAL,
    volume REAL,
    PRIMARY KEY (symbol, ts)
);
CREATE INDEX IF NOT EXISTS idx_bars_1m_symbol_ts ON bars_1m(symbol, ts);

CREATE TABLE IF NOT EXISTS bars_15m (
    symbol TEXT NOT NULL,
    ts     TEXT NOT NULL,              -- ISO UTC timestamp of bar START
    open   REAL,
    high   REAL,
    low    REAL,
    close  REAL,
    volume REAL,
    PRIMARY KEY (symbol, ts)
);
CREATE INDEX IF NOT EXISTS idx_bars_15m_symbol_ts ON bars_15m(symbol, ts);

CREATE TABLE IF NOT EXISTS bars_5s (
    symbol TEXT NOT NULL,
    ts     TEXT NOT NULL,              -- ISO UTC timestamp of bar START
    open   REAL,
    high   REAL,
    low    REAL,
    close  REAL,
    volume REAL,
    PRIMARY KEY (symbol, ts)
);
CREATE INDEX IF NOT EXISTS idx_bars_5s_symbol_ts ON bars_5s(symbol, ts);

CREATE TABLE IF NOT EXISTS ticks (
    key        TEXT PRIMARY KEY,
    symbol     TEXT NOT NULL,
    ts         TEXT NOT NULL,          -- ISO UTC timestamp
    kind       TEXT NOT NULL,          -- 'last'|'bidask'|'midpoint'
    price      REAL,
    size       REAL,
    bid        REAL,
    ask        REAL,
    bid_size   REAL,
    ask_size   REAL,
    exchange   TEXT,
    conditions TEXT,
    attrib_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_ticks_symbol_kind_ts ON ticks(symbol, kind, ts);

CREATE TABLE IF NOT EXISTS backtest_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    TEXT NOT NULL,
    label         TEXT,
    start_date    TEXT NOT NULL,       -- ISO yyyy-mm-dd
    end_date      TEXT NOT NULL,
    universe_json TEXT,                -- JSON list of symbols
    cfg_json      TEXT,                -- JSON dump of ScannerConfig + BacktestConfig subset
    status        TEXT NOT NULL,       -- 'pending'|'running'|'signal_walk_done'|'replay_done'|'failed'
    notes         TEXT,
    finished_at   TEXT
);

CREATE TABLE IF NOT EXISTS backtest_candidates (
    run_id             INTEGER NOT NULL,
    as_of_date         TEXT NOT NULL,  -- ISO yyyy-mm-dd
    symbol             TEXT NOT NULL,
    side               TEXT NOT NULL,  -- 'call'|'put'
    kind               TEXT,           -- 'pullback'|'breakout'|'squeeze'
    profile            TEXT,           -- applied weight profile
    score              REAL,
    level              REAL,
    level_alt          REAL,
    invalidation_level REAL,
    target_level       REAL,
    atr                REAL,
    meta_json          TEXT,           -- full ScanRow dump + trigger meta
    PRIMARY KEY (run_id, as_of_date, symbol, side)
);
CREATE INDEX IF NOT EXISTS idx_bt_candidates_date
    ON backtest_candidates(run_id, as_of_date);
CREATE INDEX IF NOT EXISTS idx_bt_candidates_symbol
    ON backtest_candidates(run_id, symbol);

CREATE TABLE IF NOT EXISTS backtest_trades (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id              INTEGER NOT NULL,
    as_of_date          TEXT NOT NULL,
    symbol              TEXT NOT NULL,
    side                TEXT NOT NULL,
    kind                TEXT,
    profile             TEXT,
    fire_ts             TEXT NOT NULL,
    entry_price         REAL NOT NULL,
    target_price        REAL,
    stop_price          REAL,
    exit_ts             TEXT,
    exit_price          REAL,
    exit_reason         TEXT,          -- 'target'|'stop'|'time_stop'|'no_fire'
    holding_bars        INTEGER,
    pct_return          REAL,
    signal_score_at_fire REAL,
    meta_json           TEXT
);
CREATE INDEX IF NOT EXISTS idx_bt_trades_run   ON backtest_trades(run_id);
CREATE INDEX IF NOT EXISTS idx_bt_trades_sym   ON backtest_trades(run_id, symbol);
CREATE INDEX IF NOT EXISTS idx_bt_trades_prof  ON backtest_trades(run_id, profile, side);
"""


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _to_iso(t: Any) -> str:
    """Coerce various timestamp-ish inputs to ``isoformat``.

    Used by the backtest 5m accessors so either a tz-aware ``datetime``,
    a naive one, or a pandas ``Timestamp`` all round-trip through
    SQLite cleanly.
    """
    if isinstance(t, str):
        return t
    if hasattr(t, "to_pydatetime"):
        t = t.to_pydatetime()
    if isinstance(t, datetime):
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        else:
            t = t.astimezone(timezone.utc)
        return t.isoformat(timespec="seconds")
    return str(t)


def _maybe_float(v: Any) -> Optional[float]:
    """Return ``float(v)`` or ``None`` — survives NaN / non-numeric."""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN check
        return None
    return f


def _parse_iso_utc(s: str) -> datetime:
    """Parse a timestamp stored by :func:`_utcnow_iso`, timezone-aware."""
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


@dataclass
class CacheStats:
    db_path: str
    db_size_bytes: int
    bars_rows: int
    iv_rows: int
    chain_rows: int
    earnings_rows: int
    scan_runs: int
    symbols_with_bars: int
    oldest_bar: Optional[str]
    newest_bar: Optional[str]

    def as_dict(self) -> Dict[str, Any]:
        return {
            "db_path": self.db_path,
            "db_size_bytes": self.db_size_bytes,
            "bars_rows": self.bars_rows,
            "iv_rows": self.iv_rows,
            "chain_rows": self.chain_rows,
            "earnings_rows": self.earnings_rows,
            "scan_runs": self.scan_runs,
            "symbols_with_bars": self.symbols_with_bars,
            "oldest_bar": self.oldest_bar,
            "newest_bar": self.newest_bar,
        }


class ScannerCache:
    """Lightweight SQLite cache. Safe to share across async tasks."""

    def __init__(self, db_path: str = "cache.db") -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    # ------------------------------------------------------------------ #
    # infra
    # ------------------------------------------------------------------ #
    _CONNECT_RETRIES = 3
    _CONNECT_BACKOFF_BASE = 0.25  # seconds; grows 0.25 -> 0.5 -> 1.0 with jitter

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            last_err: Optional[sqlite3.OperationalError] = None
            conn: Optional[sqlite3.Connection] = None
            for attempt in range(self._CONNECT_RETRIES):
                try:
                    conn = sqlite3.connect(
                        self.db_path, timeout=30, isolation_level=None
                    )
                    conn.execute("PRAGMA journal_mode=WAL;")
                    conn.execute("PRAGMA synchronous=NORMAL;")
                    conn.execute("PRAGMA foreign_keys=ON;")
                    break
                except sqlite3.OperationalError as e:
                    msg = str(e).lower()
                    if "locked" not in msg and "busy" not in msg:
                        raise
                    last_err = e
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        conn = None
                    if attempt == self._CONNECT_RETRIES - 1:
                        break
                    delay = self._CONNECT_BACKOFF_BASE * (2 ** attempt)
                    delay += random.uniform(0, delay * 0.25)
                    log.warning(
                        "sqlite busy (%s), retrying in %.2fs (attempt %d/%d)",
                        e, delay, attempt + 1, self._CONNECT_RETRIES,
                    )
                    time.sleep(delay)
            if conn is None:
                assert last_err is not None
                raise last_err
            try:
                yield conn
            finally:
                conn.close()

    def _init_db(self) -> None:
        with self._connect() as c:
            c.executescript(_SCHEMA)
            # Lightweight migrations for cache files created before later
            # columns existed. Each statement is independent; "duplicate
            # column name" means that migration already ran on this file.
            for _column, ddl in (
                ("state",                 "ALTER TABLE watchlist ADD COLUMN state TEXT DEFAULT 'NEW';"),
                ("state_at",              "ALTER TABLE watchlist ADD COLUMN state_at TEXT;"),
                ("state_reason",          "ALTER TABLE watchlist ADD COLUMN state_reason TEXT;"),
                ("last_evaluated_bar_ts", "ALTER TABLE watchlist ADD COLUMN last_evaluated_bar_ts TEXT;"),
                ("armed_at_bar_ts",       "ALTER TABLE watchlist ADD COLUMN armed_at_bar_ts TEXT;"),
                ("last_trigger_at",       "ALTER TABLE watchlist ADD COLUMN last_trigger_at TEXT;"),
                ("cooldown_until",        "ALTER TABLE watchlist ADD COLUMN cooldown_until TEXT;"),
                ("invalidation_level",    "ALTER TABLE watchlist ADD COLUMN invalidation_level REAL;"),
                ("scan_run_id",           "ALTER TABLE watchlist ADD COLUMN scan_run_id INTEGER;"),
                ("appearance_streak",     "ALTER TABLE watchlist ADD COLUMN appearance_streak INTEGER DEFAULT 1;"),
                ("first_seen_at",         "ALTER TABLE watchlist ADD COLUMN first_seen_at TEXT;"),
                ("alerts_bar_end_ts",     "ALTER TABLE alerts ADD COLUMN bar_end_ts TEXT;"),
            ):
                try:
                    c.execute(ddl)
                except sqlite3.OperationalError:
                    pass
            # Helpful index for the bar-dedupe lookup.
            try:
                c.execute(
                    "CREATE INDEX IF NOT EXISTS idx_alerts_bar "
                    "ON alerts(symbol, side, kind, bar_end_ts);"
                )
            except sqlite3.OperationalError:
                pass

    # ------------------------------------------------------------------ #
    # bars
    # ------------------------------------------------------------------ #
    def bars_get(self, symbol: str) -> pd.DataFrame:
        with self._connect() as c:
            df = pd.read_sql_query(
                "SELECT date, open, high, low, close, volume FROM bars "
                "WHERE symbol = ? ORDER BY date",
                c, params=(symbol.upper(),),
            )
        if df.empty:
            return df
        df["date"] = pd.to_datetime(df["date"])
        df = df.set_index("date").sort_index()
        return df

    def bars_upsert(self, symbol: str, df: pd.DataFrame) -> int:
        if df is None or df.empty:
            return 0
        sym = symbol.upper()
        rows: List[Tuple[Any, ...]] = []
        cols = {c.lower(): c for c in df.columns}
        for idx, row in df.iterrows():
            d = idx.date().isoformat() if hasattr(idx, "date") else str(idx)[:10]
            rows.append(
                (
                    sym,
                    d,
                    float(row.get(cols.get("open"), 0.0) or 0.0) if cols.get("open") else None,
                    float(row.get(cols.get("high"), 0.0) or 0.0) if cols.get("high") else None,
                    float(row.get(cols.get("low"), 0.0) or 0.0) if cols.get("low") else None,
                    float(row.get(cols.get("close"), 0.0) or 0.0) if cols.get("close") else None,
                    float(row.get(cols.get("volume"), 0.0) or 0.0) if cols.get("volume") else None,
                )
            )
        with self._connect() as c:
            c.executemany(
                "INSERT OR REPLACE INTO bars(symbol, date, open, high, low, close, volume) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        return len(rows)

    # ------------------------------------------------------------------ #
    # IV
    # ------------------------------------------------------------------ #
    def iv_get(self, symbol: str) -> pd.Series:
        with self._connect() as c:
            df = pd.read_sql_query(
                "SELECT date, iv FROM iv_history WHERE symbol = ? ORDER BY date",
                c, params=(symbol.upper(),),
            )
        if df.empty:
            return pd.Series(dtype=float)
        df["date"] = pd.to_datetime(df["date"])
        return df.set_index("date")["iv"].astype(float).dropna()

    def iv_upsert(self, symbol: str, series: pd.Series) -> int:
        if series is None or series.empty:
            return 0
        sym = symbol.upper()
        rows: List[Tuple[str, str, float]] = []
        for idx, val in series.items():
            try:
                v = float(val)
            except (TypeError, ValueError):
                continue
            d = idx.date().isoformat() if hasattr(idx, "date") else str(idx)[:10]
            rows.append((sym, d, v))
        with self._connect() as c:
            c.executemany(
                "INSERT OR REPLACE INTO iv_history(symbol, date, iv) VALUES(?, ?, ?)",
                rows,
            )
        return len(rows)

    # ------------------------------------------------------------------ #
    # option chain params
    # ------------------------------------------------------------------ #
    def chain_get(self, symbol: str, exchange: str, max_age_seconds: int) -> Optional[Dict[str, Any]]:
        with self._connect() as c:
            row = c.execute(
                "SELECT trading_class, expirations, strikes, fetched_at "
                "FROM option_chains WHERE symbol = ? AND exchange = ?",
                (symbol.upper(), exchange),
            ).fetchone()
        if not row:
            return None
        tc, exps, strikes, fetched = row
        try:
            age = (datetime.now(timezone.utc) - _parse_iso_utc(fetched)).total_seconds()
        except Exception:  # noqa: BLE001
            return None
        if age > max_age_seconds:
            return None
        try:
            return {
                "exchange": exchange,
                "trading_class": tc,
                "expirations": list(json.loads(exps)),
                "strikes": [float(x) for x in json.loads(strikes)],
                "age_seconds": int(age),
            }
        except Exception:  # noqa: BLE001
            return None

    def chain_set(
        self,
        symbol: str,
        exchange: str,
        trading_class: Optional[str],
        expirations: Iterable[str],
        strikes: Iterable[float],
    ) -> None:
        with self._connect() as c:
            c.execute(
                "INSERT OR REPLACE INTO option_chains"
                "(symbol, exchange, trading_class, expirations, strikes, fetched_at) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (
                    symbol.upper(),
                    exchange,
                    trading_class,
                    json.dumps(list(expirations)),
                    json.dumps([float(s) for s in strikes]),
                    _utcnow_iso(),
                ),
            )

    # ------------------------------------------------------------------ #
    # earnings
    # ------------------------------------------------------------------ #
    def earnings_get(
        self, symbol: str, max_age_seconds: int
    ) -> Optional[Tuple[Optional[date], str]]:
        with self._connect() as c:
            row = c.execute(
                "SELECT next_earnings, source, fetched_at FROM earnings_cache WHERE symbol = ?",
                (symbol.upper(),),
            ).fetchone()
        if not row:
            return None
        next_e, source, fetched = row
        try:
            age = (datetime.now(timezone.utc) - _parse_iso_utc(fetched)).total_seconds()
        except Exception:  # noqa: BLE001
            return None
        if age > max_age_seconds:
            return None
        d: Optional[date] = None
        if next_e:
            try:
                d = date.fromisoformat(next_e)
            except ValueError:
                d = None
        return (d, source or "cache")

    def earnings_set(self, symbol: str, next_earnings: Optional[date], source: str) -> None:
        with self._connect() as c:
            c.execute(
                "INSERT OR REPLACE INTO earnings_cache(symbol, next_earnings, source, fetched_at) "
                "VALUES(?, ?, ?, ?)",
                (
                    symbol.upper(),
                    next_earnings.isoformat() if next_earnings else None,
                    source,
                    _utcnow_iso(),
                ),
            )

    # ------------------------------------------------------------------ #
    # scan run log
    # ------------------------------------------------------------------ #
    def log_scan_run(
        self,
        started_at: datetime,
        finished_at: Optional[datetime],
        mode: str,
        symbols_n: int,
        put_top: List[str],
        call_top: List[str],
    ) -> int:
        """Insert a scan_runs row and return the new autoincrement id."""
        with self._connect() as c:
            cur = c.execute(
                "INSERT INTO scan_runs(started_at, finished_at, mode, symbols_n, put_top, call_top) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (
                    started_at.isoformat(timespec="seconds"),
                    finished_at.isoformat(timespec="seconds") if finished_at else None,
                    mode,
                    symbols_n,
                    json.dumps(put_top),
                    json.dumps(call_top),
                ),
            )
        return int(cur.lastrowid or 0)

    # ------------------------------------------------------------------ #
    # watchlist (fed by the scanner, consumed by the trigger engine)
    # ------------------------------------------------------------------ #
    def watchlist_upsert(self, rows: List[Dict[str, Any]], scan_run_id: Optional[int] = None) -> int:
        if not rows:
            return 0
        now = _utcnow_iso()
        payload = []
        for r in rows:
            payload.append((
                str(r["symbol"]).upper(),
                str(r["side"]).lower(),
                r.get("price"),
                r.get("rsi"),
                r.get("atr_pct"),
                r.get("trend_label"),
                r.get("nearest_support"),
                r.get("nearest_resistance"),
                r.get("score"),
                r.get("iv_rank_primary"),
                r.get("days_to_earnings"),
                now,
                json.dumps(r.get("meta") or {}),
                r.get("state", "NEW"),
                now,
                r.get("state_reason"),
                scan_run_id if scan_run_id is not None else r.get("scan_run_id"),
            ))
        with self._connect() as c:
            c.executemany(
                """
                INSERT OR REPLACE INTO watchlist
                (symbol, side, price, rsi, atr_pct, trend_label,
                 nearest_support, nearest_resistance, score,
                 iv_rank_primary, days_to_earnings, added_at, meta,
                 state, state_at, state_reason, scan_run_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                payload,
            )
        return len(payload)

    def watchlist_set_state(
        self,
        symbol: str,
        side: str,
        state: str,
        reason: Optional[str] = None,
    ) -> bool:
        with self._connect() as c:
            cur = c.execute(
                "UPDATE watchlist SET state = ?, state_at = ?, state_reason = ? "
                "WHERE symbol = ? AND side = ?",
                (state, _utcnow_iso(), reason, symbol.upper(), side.lower()),
            )
        return (cur.rowcount or 0) > 0

    def watchlist_set_bar_state(
        self,
        symbol: str,
        side: str,
        *,
        last_evaluated_bar_ts: Optional[str] = None,
        armed_at_bar_ts: Optional[str] = None,
        last_trigger_at: Optional[str] = None,
        cooldown_until: Optional[str] = None,
        invalidation_level: Optional[float] = None,
    ) -> bool:
        """Partial update of the trigger-engine persistence fields.
        Only non-None arguments are written (sentinel empty-string '' clears)."""
        sets: List[str] = []
        vals: List[Any] = []

        def _add(col: str, v):
            sets.append(f"{col} = ?")
            vals.append(v if v != "" else None)

        if last_evaluated_bar_ts is not None:
            _add("last_evaluated_bar_ts", last_evaluated_bar_ts)
        if armed_at_bar_ts is not None:
            _add("armed_at_bar_ts", armed_at_bar_ts)
        if last_trigger_at is not None:
            _add("last_trigger_at", last_trigger_at)
        if cooldown_until is not None:
            _add("cooldown_until", cooldown_until)
        if invalidation_level is not None:
            _add("invalidation_level", invalidation_level)

        if not sets:
            return False
        vals.extend([symbol.upper(), side.lower()])
        with self._connect() as c:
            cur = c.execute(
                f"UPDATE watchlist SET {', '.join(sets)} WHERE symbol = ? AND side = ?",
                tuple(vals),
            )
        return (cur.rowcount or 0) > 0

    def watchlist_get(self, side: Optional[str] = None) -> List[Dict[str, Any]]:
        q = "SELECT * FROM watchlist"
        params: Tuple[Any, ...] = ()
        if side:
            q += " WHERE side = ?"
            params = (side,)
        q += " ORDER BY score DESC"
        with self._connect() as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(q, params).fetchall()
        out = []
        for row in rows:
            d = dict(row)
            try:
                d["meta"] = json.loads(d.get("meta") or "{}")
            except Exception:  # noqa: BLE001
                d["meta"] = {}
            out.append(d)
        return out

    def watchlist_clear(self, side: Optional[str] = None) -> int:
        with self._connect() as c:
            if side:
                n = c.execute("DELETE FROM watchlist WHERE side = ?", (side,)).rowcount
            else:
                n = c.execute("DELETE FROM watchlist").rowcount
        return int(n or 0)

    def watchlist_refresh(
        self,
        rows: List[Dict[str, Any]],
        scan_run_id: Optional[int] = None,
        level_tol_pct: float = 0.003,
    ) -> Dict[str, int]:
        """Merge-aware replacement of the watchlist.

        Semantics: each (symbol, side) in ``rows`` is classified against the
        existing watchlist row, if any:

        * **preserved** — same (symbol, side) already existed AND the
          side-relevant S/R level (``nearest_support`` for calls,
          ``nearest_resistance`` for puts) did not move by more than
          ``level_tol_pct`` relative to the price. We keep the prior
          ``state`` / ``state_at`` / ``state_reason`` / bar-level
          bookkeeping / ``cooldown_until`` / ``invalidation_level`` and
          increment ``appearance_streak``.
        * **reset** — new entry, or the level materially moved. State
          resets to ``NEW`` and ``appearance_streak = 1``.

        Rows that exist in the watchlist but are NOT in ``rows`` are
        deleted (same net effect as the old
        ``watchlist_clear`` + ``watchlist_upsert`` pair, minus the state
        amnesia).

        Returns a small summary dict with counts: ``preserved``, ``reset``,
        ``removed``, ``total``.
        """
        now = _utcnow_iso()

        def _level_for(side: str, r: Dict[str, Any]) -> Optional[float]:
            # Preferred source: meta.level — this is what the trigger
            # engine will actually watch, and for non-pullback kinds
            # (breakout / squeeze) it is NOT the nearest S/R level.
            # Preserving state across scans must be decided against
            # this effective level, otherwise a breakout candidate
            # whose resistance snapped to a nearer number would look
            # "materially changed" and drop its lifecycle state.
            meta = r.get("meta") or {}
            if isinstance(meta, str):
                try:
                    import json as _json
                    meta = _json.loads(meta or "{}")
                except Exception:  # noqa: BLE001
                    meta = {}
            v = meta.get("level")
            if v is None:
                v = r.get("nearest_support") if side == "call" else r.get("nearest_resistance")
            if v is None:
                return None
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            return f

        def _levels_match(
            old_lvl: Optional[float],
            new_lvl: Optional[float],
            price: Optional[float],
        ) -> bool:
            if old_lvl is None or new_lvl is None:
                return False
            base = abs(float(price)) if price else abs(new_lvl)
            if not base:
                return False
            return abs(float(new_lvl) - float(old_lvl)) / base <= level_tol_pct

        # Pull existing rows keyed by (symbol, side) so we can decide the
        # preserve-vs-reset action per incoming row.
        with self._connect() as c:
            c.row_factory = sqlite3.Row
            old_rows = c.execute("SELECT * FROM watchlist").fetchall()
        existing: Dict[Tuple[str, str], Dict[str, Any]] = {
            (r["symbol"].upper(), r["side"].lower()): dict(r) for r in old_rows
        }

        preserved = 0
        reset = 0
        payload: List[Tuple[Any, ...]] = []
        new_keys: set[Tuple[str, str]] = set()
        for r in rows:
            sym = str(r["symbol"]).upper()
            side = str(r["side"]).lower()
            new_keys.add((sym, side))
            prev = existing.get((sym, side))
            new_level = _level_for(side, r)
            old_level = None
            if prev:
                old_level = prev.get("nearest_support") if side == "call" else prev.get("nearest_resistance")
            keep_state = bool(prev) and _levels_match(old_level, new_level, r.get("price"))

            if keep_state:
                state = prev.get("state") or "NEW"
                state_at = prev.get("state_at") or now
                state_reason = prev.get("state_reason")
                last_evaluated_bar_ts = prev.get("last_evaluated_bar_ts")
                armed_at_bar_ts = prev.get("armed_at_bar_ts")
                last_trigger_at = prev.get("last_trigger_at")
                cooldown_until = prev.get("cooldown_until")
                invalidation_level = prev.get("invalidation_level")
                first_seen_at = prev.get("first_seen_at") or prev.get("added_at") or now
                streak = int(prev.get("appearance_streak") or 1) + 1
                preserved += 1
            else:
                state = r.get("state", "NEW")
                state_at = now
                state_reason = r.get("state_reason")
                last_evaluated_bar_ts = None
                armed_at_bar_ts = None
                last_trigger_at = None
                cooldown_until = None
                invalidation_level = None
                first_seen_at = now
                streak = 1
                reset += 1

            payload.append((
                sym,
                side,
                r.get("price"),
                r.get("rsi"),
                r.get("atr_pct"),
                r.get("trend_label"),
                r.get("nearest_support"),
                r.get("nearest_resistance"),
                r.get("score"),
                r.get("iv_rank_primary"),
                r.get("days_to_earnings"),
                now,
                json.dumps(r.get("meta") or {}),
                state,
                state_at,
                state_reason,
                scan_run_id if scan_run_id is not None else r.get("scan_run_id"),
                last_evaluated_bar_ts,
                armed_at_bar_ts,
                last_trigger_at,
                cooldown_until,
                invalidation_level,
                streak,
                first_seen_at,
            ))

        removed_keys = set(existing.keys()) - new_keys
        with self._connect() as c:
            if removed_keys:
                c.executemany(
                    "DELETE FROM watchlist WHERE symbol = ? AND side = ?",
                    list(removed_keys),
                )
            if payload:
                c.executemany(
                    """
                    INSERT OR REPLACE INTO watchlist
                    (symbol, side, price, rsi, atr_pct, trend_label,
                     nearest_support, nearest_resistance, score,
                     iv_rank_primary, days_to_earnings, added_at, meta,
                     state, state_at, state_reason, scan_run_id,
                     last_evaluated_bar_ts, armed_at_bar_ts, last_trigger_at,
                     cooldown_until, invalidation_level,
                     appearance_streak, first_seen_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?, ?, ?)
                    """,
                    payload,
                )
        return {
            "preserved": preserved,
            "reset": reset,
            "removed": len(removed_keys),
            "total": len(payload),
        }

    # ------------------------------------------------------------------ #
    # alerts
    # ------------------------------------------------------------------ #
    def alert_cooldown_active(self, symbol: str, side: str, kind: str, seconds: int) -> bool:
        """True if an alert of the same (symbol, side, kind) was fired
        more recently than ``seconds`` ago."""
        with self._connect() as c:
            row = c.execute(
                "SELECT triggered_at FROM alerts WHERE symbol=? AND side=? AND kind=? "
                "ORDER BY triggered_at DESC LIMIT 1",
                (symbol.upper(), side.lower(), kind),
            ).fetchone()
        if not row:
            return False
        try:
            t = _parse_iso_utc(row[0])
        except Exception:  # noqa: BLE001
            return False
        age = (datetime.now(timezone.utc) - t).total_seconds()
        return age < seconds

    def alert_log(
        self,
        symbol: str,
        side: str,
        kind: str,
        message: str,
        details: Optional[Dict[str, Any]] = None,
        delivered: bool = False,
        bar_end_ts: Optional[str] = None,
    ) -> int:
        with self._connect() as c:
            cur = c.execute(
                "INSERT INTO alerts(symbol, side, kind, message, triggered_at, delivered, details, bar_end_ts) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    symbol.upper(),
                    side.lower(),
                    kind,
                    message,
                    _utcnow_iso(),
                    1 if delivered else 0,
                    json.dumps(details or {}),
                    bar_end_ts,
                ),
            )
        return int(cur.lastrowid or 0)

    def alert_already_for_bar(
        self,
        symbol: str,
        side: str,
        kind: str,
        bar_end_ts: str,
    ) -> bool:
        """Return True if an alert for this exact completed bar already exists.

        Second safety net on top of cooldown: even if the cooldown window is
        shorter than one bar (or a reconnect replays the same bar), the same
        ``(symbol, side, kind, bar_end_ts)`` can never fire twice."""
        if not bar_end_ts:
            return False
        with self._connect() as c:
            row = c.execute(
                "SELECT 1 FROM alerts WHERE symbol = ? AND side = ? AND kind = ? AND bar_end_ts = ? LIMIT 1",
                (symbol.upper(), side.lower(), kind, bar_end_ts),
            ).fetchone()
        return row is not None

    def alerts_recent(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._connect() as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(
                "SELECT * FROM alerts ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["details"] = json.loads(d.get("details") or "{}")
            except Exception:  # noqa: BLE001
                d["details"] = {}
            out.append(d)
        return out

    def _bars_timeframe_get(
        self,
        symbol: str,
        table: str,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
    ) -> pd.DataFrame:
        """Return cached intraday bars as a UTC-indexed DataFrame."""
        if table not in {"bars_1m", "bars_5m", "bars_15m", "bars_5s"}:
            raise ValueError(f"unsupported bars table: {table}")
        q = (
            f"SELECT ts, open, high, low, close, volume FROM {table} "
            "WHERE symbol = ?"
        )
        params: List[Any] = [symbol.upper()]
        if start is not None:
            q += " AND ts >= ?"
            params.append(_to_iso(start))
        if end is not None:
            q += " AND ts <= ?"
            params.append(_to_iso(end))
        q += " ORDER BY ts"
        with self._connect() as c:
            df = pd.read_sql_query(q, c, params=params)
        if df.empty:
            return df
        df["ts"] = pd.to_datetime(df["ts"], utc=True)
        return df.set_index("ts").sort_index()

    def _bars_timeframe_upsert(self, symbol: str, df: pd.DataFrame, table: str) -> int:
        """Insert/replace cached intraday bars. ``df`` must be UTC-indexed."""
        if table not in {"bars_1m", "bars_5m", "bars_15m", "bars_5s"}:
            raise ValueError(f"unsupported bars table: {table}")
        if df is None or df.empty:
            return 0
        sym = symbol.upper()
        cols = {c.lower(): c for c in df.columns}
        rows: List[Tuple[Any, ...]] = []
        for idx, row in df.iterrows():
            ts = _to_iso(idx)
            rows.append((
                sym,
                ts,
                _maybe_float(row.get(cols.get("open"))) if cols.get("open") else None,
                _maybe_float(row.get(cols.get("high"))) if cols.get("high") else None,
                _maybe_float(row.get(cols.get("low"))) if cols.get("low") else None,
                _maybe_float(row.get(cols.get("close"))) if cols.get("close") else None,
                _maybe_float(row.get(cols.get("volume"))) if cols.get("volume") else None,
            ))
        with self._connect() as c:
            c.executemany(
                f"INSERT OR REPLACE INTO {table}(symbol, ts, open, high, low, close, volume) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        return len(rows)

    def _bars_timeframe_coverage(self, symbol: str, table: str) -> Tuple[Optional[datetime], Optional[datetime]]:
        """Return ``(min_ts, max_ts)`` for a symbol/timeframe cache."""
        if table not in {"bars_1m", "bars_5m", "bars_15m", "bars_5s"}:
            raise ValueError(f"unsupported bars table: {table}")
        with self._connect() as c:
            row = c.execute(
                f"SELECT MIN(ts), MAX(ts) FROM {table} WHERE symbol = ?",
                (symbol.upper(),),
            ).fetchone()
        if not row or row[0] is None:
            return (None, None)
        return (_parse_iso_utc(row[0]), _parse_iso_utc(row[1]))

    # ------------------------------------------------------------------ #
    # backtest: 1-minute / 5-minute / 15-minute bars
    # ------------------------------------------------------------------ #
    def bars_1m_get(
        self,
        symbol: str,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
    ) -> pd.DataFrame:
        """Return native 1-minute bars for ``symbol`` as a UTC-indexed DataFrame."""
        return self._bars_timeframe_get(symbol, "bars_1m", start, end)

    def bars_1m_upsert(self, symbol: str, df: pd.DataFrame) -> int:
        """Insert/replace native 1m bars. ``df`` must be UTC-indexed."""
        return self._bars_timeframe_upsert(symbol, df, "bars_1m")

    def bars_1m_coverage(self, symbol: str) -> Tuple[Optional[datetime], Optional[datetime]]:
        """Return ``(min_ts, max_ts)`` for a symbol's 1m cache."""
        return self._bars_timeframe_coverage(symbol, "bars_1m")

    def bars_5m_get(
        self,
        symbol: str,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
    ) -> pd.DataFrame:
        """Return 5-minute bars for ``symbol`` as a UTC-indexed DataFrame.

        ``start`` / ``end`` are inclusive lower/upper bounds (UTC). When
        both are ``None`` the full history for the symbol is returned.
        """
        return self._bars_timeframe_get(symbol, "bars_5m", start, end)

    def bars_5m_upsert(self, symbol: str, df: pd.DataFrame) -> int:
        """Insert/replace 5m bars. ``df`` must be UTC-indexed."""
        return self._bars_timeframe_upsert(symbol, df, "bars_5m")

    def bars_5m_coverage(self, symbol: str) -> Tuple[Optional[datetime], Optional[datetime]]:
        """Return ``(min_ts, max_ts)`` for a symbol's 5m cache, or
        ``(None, None)`` if empty. Used by ``bt_fetch_5m`` for resumability."""
        return self._bars_timeframe_coverage(symbol, "bars_5m")

    def bars_15m_get(
        self,
        symbol: str,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
    ) -> pd.DataFrame:
        """Return native 15-minute bars for ``symbol`` as a UTC-indexed DataFrame."""
        return self._bars_timeframe_get(symbol, "bars_15m", start, end)

    def bars_15m_upsert(self, symbol: str, df: pd.DataFrame) -> int:
        """Insert/replace native 15m bars. ``df`` must be UTC-indexed."""
        return self._bars_timeframe_upsert(symbol, df, "bars_15m")

    def bars_15m_coverage(self, symbol: str) -> Tuple[Optional[datetime], Optional[datetime]]:
        """Return ``(min_ts, max_ts)`` for a symbol's 15m cache."""
        return self._bars_timeframe_coverage(symbol, "bars_15m")

    # ------------------------------------------------------------------ #
    # backtest: 5-second bars
    # ------------------------------------------------------------------ #
    def bars_5s_get(
        self,
        symbol: str,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
    ) -> pd.DataFrame:
        """Return 5-second bars for ``symbol`` as a UTC-indexed DataFrame."""
        return self._bars_timeframe_get(symbol, "bars_5s", start, end)

    def bars_5s_upsert(self, symbol: str, df: pd.DataFrame) -> int:
        """Insert/replace 5s bars. ``df`` must be UTC-indexed."""
        return self._bars_timeframe_upsert(symbol, df, "bars_5s")

    def bars_5s_coverage(self, symbol: str) -> Tuple[Optional[datetime], Optional[datetime]]:
        """Return ``(min_ts, max_ts)`` for a symbol's 5s cache."""
        return self._bars_timeframe_coverage(symbol, "bars_5s")

    # ------------------------------------------------------------------ #
    # backtest: historical ticks
    # ------------------------------------------------------------------ #
    def ticks_get(
        self,
        symbol: str,
        kind: str,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
    ) -> pd.DataFrame:
        """Return cached historical ticks as a UTC-indexed DataFrame."""
        tick_kind = str(kind).lower()
        q = (
            "SELECT ts, price, size, bid, ask, bid_size, ask_size, "
            "exchange, conditions, attrib_json FROM ticks "
            "WHERE symbol = ? AND kind = ?"
        )
        params: List[Any] = [symbol.upper(), tick_kind]
        if start is not None:
            q += " AND ts >= ?"
            params.append(_to_iso(start))
        if end is not None:
            q += " AND ts <= ?"
            params.append(_to_iso(end))
        q += " ORDER BY ts"
        with self._connect() as c:
            df = pd.read_sql_query(q, c, params=params)
        if df.empty:
            return df
        df["ts"] = pd.to_datetime(df["ts"], utc=True)
        return df.set_index("ts").sort_index()

    def ticks_upsert(self, symbol: str, kind: str, df: pd.DataFrame) -> int:
        """Insert cached historical ticks.

        ``df`` must be UTC-indexed and may contain any subset of:
        price, size, bid, ask, bid_size, ask_size, exchange, conditions,
        attrib_json.
        """
        if df is None or df.empty:
            return 0
        sym = symbol.upper()
        tick_kind = str(kind).lower()
        cols = {c.lower(): c for c in df.columns}
        rows: List[Tuple[Any, ...]] = []
        for idx, row in df.iterrows():
            ts = _to_iso(idx)
            price = _maybe_float(row.get(cols.get("price"))) if cols.get("price") else None
            size = _maybe_float(row.get(cols.get("size"))) if cols.get("size") else None
            bid = _maybe_float(row.get(cols.get("bid"))) if cols.get("bid") else None
            ask = _maybe_float(row.get(cols.get("ask"))) if cols.get("ask") else None
            bid_size = _maybe_float(row.get(cols.get("bid_size"))) if cols.get("bid_size") else None
            ask_size = _maybe_float(row.get(cols.get("ask_size"))) if cols.get("ask_size") else None
            exchange = row.get(cols.get("exchange")) if cols.get("exchange") else None
            conditions = row.get(cols.get("conditions")) if cols.get("conditions") else None
            attrib = row.get(cols.get("attrib_json")) if cols.get("attrib_json") else None
            if attrib is not None and not isinstance(attrib, str):
                attrib = json.dumps(attrib, default=str)
            key_src = "|".join(str(x) for x in (
                sym, tick_kind, ts, price, size, bid, ask,
                bid_size, ask_size, exchange, conditions, attrib,
            ))
            key = hashlib.sha1(key_src.encode("utf-8")).hexdigest()
            rows.append((
                key, sym, ts, tick_kind, price, size, bid, ask,
                bid_size, ask_size,
                str(exchange) if exchange is not None else None,
                str(conditions) if conditions is not None else None,
                str(attrib) if attrib is not None else None,
            ))
        with self._connect() as c:
            c.executemany(
                """
                INSERT OR IGNORE INTO ticks
                (key, symbol, ts, kind, price, size, bid, ask, bid_size,
                 ask_size, exchange, conditions, attrib_json)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        return len(rows)

    def ticks_coverage(
        self, symbol: str, kind: str
    ) -> Tuple[Optional[datetime], Optional[datetime], int]:
        """Return ``(min_ts, max_ts, rows)`` for one symbol/tick kind."""
        with self._connect() as c:
            row = c.execute(
                "SELECT MIN(ts), MAX(ts), COUNT(*) FROM ticks "
                "WHERE symbol = ? AND kind = ?",
                (symbol.upper(), str(kind).lower()),
            ).fetchone()
        if not row or row[0] is None:
            return (None, None, 0)
        return (_parse_iso_utc(row[0]), _parse_iso_utc(row[1]), int(row[2] or 0))

    # ------------------------------------------------------------------ #
    # backtest: runs, candidates, trades
    # ------------------------------------------------------------------ #
    def bt_run_create(
        self,
        label: Optional[str],
        start_date: date,
        end_date: date,
        universe: List[str],
        cfg_summary: Dict[str, Any],
        notes: Optional[str] = None,
    ) -> int:
        with self._connect() as c:
            cur = c.execute(
                "INSERT INTO backtest_runs"
                "(created_at, label, start_date, end_date, universe_json, cfg_json, status, notes) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    _utcnow_iso(),
                    label,
                    start_date.isoformat(),
                    end_date.isoformat(),
                    json.dumps(universe),
                    json.dumps(cfg_summary, default=str),
                    "pending",
                    notes,
                ),
            )
        return int(cur.lastrowid or 0)

    def bt_run_update(
        self,
        run_id: int,
        *,
        status: Optional[str] = None,
        notes: Optional[str] = None,
        cfg_summary: Optional[Dict[str, Any]] = None,
        finished: bool = False,
    ) -> None:
        sets: List[str] = []
        params: List[Any] = []
        if status is not None:
            sets.append("status = ?")
            params.append(status)
        if notes is not None:
            sets.append("notes = ?")
            params.append(notes)
        if cfg_summary is not None:
            sets.append("cfg_json = ?")
            params.append(json.dumps(cfg_summary, default=str))
        if finished:
            sets.append("finished_at = ?")
            params.append(_utcnow_iso())
        if not sets:
            return
        params.append(run_id)
        with self._connect() as c:
            c.execute(
                f"UPDATE backtest_runs SET {', '.join(sets)} WHERE id = ?",
                params,
            )

    def bt_runs_list(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._connect() as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(
                "SELECT * FROM backtest_runs ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def bt_run_get(self, run_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as c:
            c.row_factory = sqlite3.Row
            row = c.execute(
                "SELECT * FROM backtest_runs WHERE id = ?",
                (int(run_id),),
            ).fetchone()
        return dict(row) if row else None

    def bt_candidates_upsert(self, run_id: int, rows: List[Dict[str, Any]]) -> int:
        if not rows:
            return 0
        payload = [
            (
                int(run_id),
                str(r["as_of_date"]),
                str(r["symbol"]).upper(),
                str(r["side"]).lower(),
                r.get("kind"),
                r.get("profile"),
                _maybe_float(r.get("score")),
                _maybe_float(r.get("level")),
                _maybe_float(r.get("level_alt")),
                _maybe_float(r.get("invalidation_level")),
                _maybe_float(r.get("target_level")),
                _maybe_float(r.get("atr")),
                json.dumps(r.get("meta") or {}, default=str),
            )
            for r in rows
        ]
        with self._connect() as c:
            c.executemany(
                """
                INSERT OR REPLACE INTO backtest_candidates
                (run_id, as_of_date, symbol, side, kind, profile, score,
                 level, level_alt, invalidation_level, target_level, atr, meta_json)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                payload,
            )
        return len(payload)

    def bt_candidates_for_date(
        self,
        run_id: int,
        as_of: Optional[str] = None,
        side: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
        order_desc: bool = False,
    ) -> List[Dict[str, Any]]:
        """Return candidates for ``run_id``, optionally filtered to a single
        ``as_of_date`` / ``side``. Pass ``limit`` to page the result; ``None``
        (default) returns every matching row for back-compat with callers
        like ``bt_replay``. ``order_desc=True`` makes the UI-friendly
        newest-first ordering opt-in so replay/other internal callers keep
        their existing ascending-by-date processing order.
        """
        q = "SELECT * FROM backtest_candidates WHERE run_id = ?"
        params: List[Any] = [int(run_id)]
        if as_of is not None:
            q += " AND as_of_date = ?"
            params.append(as_of)
        if side is not None:
            q += " AND side = ?"
            params.append(side.lower())
        if order_desc:
            q += " ORDER BY as_of_date DESC, side ASC, score DESC"
        else:
            q += " ORDER BY as_of_date ASC, side ASC, score DESC"
        if limit is not None:
            q += " LIMIT ? OFFSET ?"
            params.extend([int(limit), int(max(0, offset))])
        with self._connect() as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(q, params).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["meta"] = json.loads(d.pop("meta_json") or "{}")
            except Exception:  # noqa: BLE001
                d["meta"] = {}
            out.append(d)
        return out

    def bt_candidates_count(
        self,
        run_id: int,
        as_of: Optional[str] = None,
        side: Optional[str] = None,
    ) -> int:
        """Return total candidates matching the filters, ignoring paging."""
        q = "SELECT COUNT(*) FROM backtest_candidates WHERE run_id = ?"
        params: List[Any] = [int(run_id)]
        if as_of is not None:
            q += " AND as_of_date = ?"
            params.append(as_of)
        if side is not None:
            q += " AND side = ?"
            params.append(side.lower())
        with self._connect() as c:
            n = c.execute(q, params).fetchone()[0]
        return int(n or 0)

    def bt_candidates_distinct_dates(self, run_id: int) -> List[str]:
        with self._connect() as c:
            rows = c.execute(
                "SELECT DISTINCT as_of_date FROM backtest_candidates "
                "WHERE run_id = ? ORDER BY as_of_date",
                (int(run_id),),
            ).fetchall()
        return [r[0] for r in rows]

    def bt_candidates_distinct_symbol_dates(self, run_id: int) -> List[Tuple[str, str]]:
        """Return ``[(symbol, as_of_date), ...]`` for the 5m fetcher."""
        with self._connect() as c:
            rows = c.execute(
                "SELECT DISTINCT symbol, as_of_date FROM backtest_candidates "
                "WHERE run_id = ? ORDER BY as_of_date, symbol",
                (int(run_id),),
            ).fetchall()
        return [(r[0], r[1]) for r in rows]

    def bt_trades_clear(self, run_id: int, kind: Optional[str] = None) -> int:
        """Delete ``backtest_trades`` rows for ``run_id``.

        Call this at the start of a replay so re-running the same run
        replaces rather than appends (the insert path is append-only).
        Pass ``kind`` to clear only one replay family, e.g. ``scalper``.
        Returns the number of rows deleted for logging.
        """
        with self._connect() as c:
            if kind is None:
                cur = c.execute(
                    "DELETE FROM backtest_trades WHERE run_id = ?",
                    (int(run_id),),
                )
            else:
                cur = c.execute(
                    "DELETE FROM backtest_trades WHERE run_id = ? AND kind = ?",
                    (int(run_id), str(kind)),
                )
            return int(cur.rowcount or 0)

    def bt_trades_insert(self, rows: List[Dict[str, Any]]) -> int:
        if not rows:
            return 0
        payload = [
            (
                int(r["run_id"]),
                str(r["as_of_date"]),
                str(r["symbol"]).upper(),
                str(r["side"]).lower(),
                r.get("kind"),
                r.get("profile"),
                str(r["fire_ts"]),
                _maybe_float(r.get("entry_price")),
                _maybe_float(r.get("target_price")),
                _maybe_float(r.get("stop_price")),
                r.get("exit_ts"),
                _maybe_float(r.get("exit_price")),
                r.get("exit_reason"),
                int(r.get("holding_bars") or 0),
                _maybe_float(r.get("pct_return")),
                _maybe_float(r.get("signal_score_at_fire")),
                json.dumps(r.get("meta") or {}, default=str),
            )
            for r in rows
        ]
        with self._connect() as c:
            c.executemany(
                """
                INSERT INTO backtest_trades
                (run_id, as_of_date, symbol, side, kind, profile,
                 fire_ts, entry_price, target_price, stop_price,
                 exit_ts, exit_price, exit_reason, holding_bars,
                 pct_return, signal_score_at_fire, meta_json)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                payload,
            )
        return len(payload)

    def bt_trades_list(
        self,
        run_id: int,
        side: Optional[str] = None,
        profile: Optional[str] = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        q = "SELECT * FROM backtest_trades WHERE run_id = ?"
        params: List[Any] = [int(run_id)]
        if side is not None:
            q += " AND side = ?"
            params.append(side.lower())
        if profile is not None:
            q += " AND profile = ?"
            params.append(profile)
        q += " ORDER BY fire_ts DESC, symbol ASC, side ASC LIMIT ? OFFSET ?"
        params.extend([int(limit), int(max(0, offset))])
        with self._connect() as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(q, params).fetchall()
        return [dict(r) for r in rows]

    def bt_trades_count(
        self,
        run_id: int,
        side: Optional[str] = None,
        profile: Optional[str] = None,
    ) -> int:
        """Return total trades matching the filters, ignoring paging."""
        q = "SELECT COUNT(*) FROM backtest_trades WHERE run_id = ?"
        params: List[Any] = [int(run_id)]
        if side is not None:
            q += " AND side = ?"
            params.append(side.lower())
        if profile is not None:
            q += " AND profile = ?"
            params.append(profile)
        with self._connect() as c:
            n = c.execute(q, params).fetchone()[0]
        return int(n or 0)

    def bt_trades_list_by_kind_date(
        self,
        *,
        symbol: str,
        kind: str,
        start_date: str,
        end_date: str,
        limit: int = 100_000,
    ) -> List[Dict[str, Any]]:
        """Return trades for cross-run comparisons by kind/date range."""
        with self._connect() as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(
                """
                SELECT * FROM backtest_trades
                WHERE symbol = ? AND kind = ?
                  AND as_of_date >= ? AND as_of_date <= ?
                ORDER BY fire_ts ASC
                LIMIT ?
                """,
                (
                    symbol.upper(),
                    str(kind),
                    str(start_date),
                    str(end_date),
                    int(limit),
                ),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["meta"] = json.loads(d.get("meta_json") or "{}")
            except Exception:  # noqa: BLE001
                d["meta"] = {}
            out.append(d)
        return out

    # ------------------------------------------------------------------ #
    # maintenance
    # ------------------------------------------------------------------ #
    def stats(self) -> CacheStats:
        with self._connect() as c:
            counts = {}
            for tbl in ("bars", "iv_history", "option_chains", "earnings_cache", "scan_runs"):
                counts[tbl] = c.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            symbols_with_bars = c.execute(
                "SELECT COUNT(DISTINCT symbol) FROM bars"
            ).fetchone()[0]
            oldest = c.execute("SELECT MIN(date) FROM bars").fetchone()[0]
            newest = c.execute("SELECT MAX(date) FROM bars").fetchone()[0]

        try:
            size = Path(self.db_path).stat().st_size
        except FileNotFoundError:
            size = 0
        return CacheStats(
            db_path=self.db_path,
            db_size_bytes=size,
            bars_rows=counts["bars"],
            iv_rows=counts["iv_history"],
            chain_rows=counts["option_chains"],
            earnings_rows=counts["earnings_cache"],
            scan_runs=counts["scan_runs"],
            symbols_with_bars=symbols_with_bars,
            oldest_bar=oldest,
            newest_bar=newest,
        )

    def clear(self, scope: str = "all") -> None:
        """Clear cache tables. ``scope`` one of 'all', 'bars', 'iv', 'chains',
        'earnings', 'scan_runs', 'watchlist', 'alerts'."""
        tables = {
            "all": ("bars", "iv_history", "option_chains", "earnings_cache"),
            "bars": ("bars",),
            "iv": ("iv_history",),
            "chains": ("option_chains",),
            "earnings": ("earnings_cache",),
            "scan_runs": ("scan_runs",),
            "watchlist": ("watchlist",),
            "alerts": ("alerts",),
            "bars_1m": ("bars_1m",),
            "bars_5m": ("bars_5m",),
            "bars_15m": ("bars_15m",),
            "bars_5s": ("bars_5s",),
            "ticks": ("ticks",),
            "backtest": ("backtest_trades", "backtest_candidates", "backtest_runs"),
        }.get(scope, ())
        if not tables:
            raise ValueError(f"unknown scope: {scope}")
        with self._connect() as c:
            for t in tables:
                c.execute(f"DELETE FROM {t};")
            c.execute("VACUUM;")
