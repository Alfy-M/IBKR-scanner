"""SQLite-backed persistence for the SPY scalper.

Three tables live alongside the existing scanner cache:

* ``scalper_bars``     — 1m and 5m bars, keyed on ``(ts, timeframe, symbol)``.
* ``scalper_alerts``   — every fired or rejected ``AlertRecord``,
  serialized as JSON. One row per fire.
* ``scalper_positions`` — one row per ``Position`` (upserted on every
  lifecycle event), plus its latest snapshot as JSON.

All three are namespaced by ET trading date so a fresh session starts
clean while still leaving the previous day's history queryable.

Designed to share the project's main cache.db file via WAL so it
coexists with the scanner cache; reads and writes both cope with the
``database is locked`` busy state by retrying with backoff.
"""
from __future__ import annotations

import json
import logging
import random
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

log = logging.getLogger(__name__)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS scalper_bars (
    ts TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    session_date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    open REAL, high REAL, low REAL, close REAL,
    volume REAL,
    wap REAL,
    count INTEGER,
    PRIMARY KEY (ts, timeframe, symbol)
);
CREATE INDEX IF NOT EXISTS idx_scalper_bars_session
    ON scalper_bars(session_date, timeframe, ts);

CREATE TABLE IF NOT EXISTS scalper_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    session_date TEXT NOT NULL,
    direction TEXT,
    strategy TEXT,
    spy_price REAL,
    traded INTEGER,
    skip_reason TEXT,
    kind TEXT NOT NULL DEFAULT 'fired',  -- 'fired' or 'rejected'
    payload TEXT NOT NULL                -- JSON of AlertRecord
);
CREATE INDEX IF NOT EXISTS idx_scalper_alerts_session
    ON scalper_alerts(session_date, ts);

CREATE TABLE IF NOT EXISTS scalper_positions (
    id TEXT PRIMARY KEY,
    session_date TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    status TEXT NOT NULL,                -- 'open' / 'closed'
    direction TEXT,
    strategy TEXT,
    realized_pnl_usd REAL,
    payload TEXT NOT NULL                -- JSON of pos.to_dict() (latest)
);
CREATE INDEX IF NOT EXISTS idx_scalper_positions_session
    ON scalper_positions(session_date, status);
"""


def _et_session_date(ts) -> str:
    """Best-effort ET trading date for a timestamp.

    ``ts`` may be a ``datetime`` (preferred — already ET) or an ISO
    string; we just take the date component.
    """
    if isinstance(ts, datetime):
        return ts.date().isoformat()
    if isinstance(ts, str):
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).date().isoformat()
        except Exception:  # noqa: BLE001
            return ts[:10]
    return datetime.utcnow().date().isoformat()


class ScalperStore:
    """Thread-safe SQLite store. Re-uses the project's existing
    ``cache.db`` so we don't multiply DB files across the codebase."""

    _CONNECT_RETRIES = 3
    _CONNECT_BACKOFF_BASE = 0.25  # 0.25 -> 0.5 -> 1.0 with 25% jitter

    def __init__(self, db_path: str = "cache.db") -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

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
                        "ScalperStore sqlite busy (%s), retrying in %.2fs "
                        "(%d/%d)", e, delay, attempt + 1, self._CONNECT_RETRIES,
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

    # ------------------------------------------------------------------ #
    # bars
    # ------------------------------------------------------------------ #
    def save_bar(
        self,
        bar,                   # scalper.feed.Bar
        timeframe: str,        # '1m' / '5m'
        symbol: str,
    ) -> None:
        try:
            session = _et_session_date(bar.ts)
            with self._connect() as c:
                c.execute(
                    """
                    INSERT OR REPLACE INTO scalper_bars
                        (ts, timeframe, session_date, symbol,
                         open, high, low, close, volume, wap, count)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        bar.ts.isoformat(),
                        timeframe,
                        session,
                        symbol,
                        float(bar.open),
                        float(bar.high),
                        float(bar.low),
                        float(bar.close),
                        float(getattr(bar, "volume", 0) or 0),
                        float(getattr(bar, "wap", None) or 0) or None,
                        int(getattr(bar, "count", None) or 0) or None,
                    ),
                )
        except Exception:  # noqa: BLE001
            log.exception("save_bar failed (timeframe=%s)", timeframe)

    def load_bars(
        self,
        *,
        session_date: str,
        symbol: str,
        timeframe: str,
        limit: int = 2000,
    ) -> List[Dict[str, Any]]:
        try:
            with self._connect() as c:
                rows = c.execute(
                    """
                    SELECT ts, open, high, low, close, volume, wap, count
                      FROM scalper_bars
                     WHERE session_date = ?
                       AND symbol = ?
                       AND timeframe = ?
                  ORDER BY ts ASC
                     LIMIT ?
                    """,
                    (session_date, symbol, timeframe, limit),
                ).fetchall()
            return [
                {
                    "ts": r[0],
                    "open": r[1],
                    "high": r[2],
                    "low": r[3],
                    "close": r[4],
                    "volume": r[5],
                    "wap": r[6],
                    "count": r[7],
                }
                for r in rows
            ]
        except Exception:  # noqa: BLE001
            log.exception("load_bars failed")
            return []

    # ------------------------------------------------------------------ #
    # alerts
    # ------------------------------------------------------------------ #
    def save_alert(
        self,
        record,                 # AlertRecord (or dict)
        *,
        kind: str = "fired",
    ) -> None:
        try:
            d = asdict(record) if is_dataclass(record) else dict(record)
            session = _et_session_date(d.get("ts"))
            traded = d.get("traded")
            traded_int = (
                None if traded is None else (1 if traded else 0)
            )
            with self._connect() as c:
                c.execute(
                    """
                    INSERT INTO scalper_alerts
                        (ts, session_date, direction, strategy, spy_price,
                         traded, skip_reason, kind, payload)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        d.get("ts"),
                        session,
                        d.get("direction"),
                        d.get("strategy"),
                        d.get("spy_price"),
                        traded_int,
                        d.get("trade_skip_reason"),
                        kind,
                        json.dumps(d, default=_json_default),
                    ),
                )
        except Exception:  # noqa: BLE001
            log.exception("save_alert failed")

    def update_alert_outcome(
        self,
        ts: str,
        *,
        traded: Optional[bool],
        skip_reason: Optional[str],
        record,
    ) -> None:
        """Update the trade outcome on the most recent alert for a given
        signal timestamp. Used after the trader resolves a FIRE."""
        try:
            d = asdict(record) if is_dataclass(record) else dict(record)
            traded_int = (
                None if traded is None else (1 if traded else 0)
            )
            with self._connect() as c:
                c.execute(
                    """
                    UPDATE scalper_alerts
                       SET traded = ?, skip_reason = ?, payload = ?
                     WHERE ts = ?
                     ORDER BY id DESC
                     LIMIT 1
                    """,
                    (
                        traded_int,
                        skip_reason,
                        json.dumps(d, default=_json_default),
                        ts,
                    ),
                )
        except sqlite3.OperationalError:
            # Older SQLite without UPDATE ... ORDER BY support —
            # fall back to a subselect.
            try:
                with self._connect() as c:
                    c.execute(
                        """
                        UPDATE scalper_alerts
                           SET traded = ?, skip_reason = ?, payload = ?
                         WHERE id = (
                             SELECT id FROM scalper_alerts
                              WHERE ts = ?
                           ORDER BY id DESC LIMIT 1
                         )
                        """,
                        (
                            traded_int,
                            skip_reason,
                            json.dumps(d, default=_json_default),
                            ts,
                        ),
                    )
            except Exception:  # noqa: BLE001
                log.exception("update_alert_outcome fallback failed")
        except Exception:  # noqa: BLE001
            log.exception("update_alert_outcome failed")

    def load_alerts(
        self,
        *,
        session_date: str,
        kind: Optional[str] = None,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        try:
            with self._connect() as c:
                if kind is None:
                    rows = c.execute(
                        """
                        SELECT payload FROM scalper_alerts
                         WHERE session_date = ?
                      ORDER BY ts ASC LIMIT ?
                        """,
                        (session_date, limit),
                    ).fetchall()
                else:
                    rows = c.execute(
                        """
                        SELECT payload FROM scalper_alerts
                         WHERE session_date = ? AND kind = ?
                      ORDER BY ts ASC LIMIT ?
                        """,
                        (session_date, kind, limit),
                    ).fetchall()
            out: List[Dict[str, Any]] = []
            for (raw,) in rows:
                try:
                    out.append(json.loads(raw))
                except Exception:  # noqa: BLE001
                    continue
            return out
        except Exception:  # noqa: BLE001
            log.exception("load_alerts failed")
            return []

    # ------------------------------------------------------------------ #
    # positions
    # ------------------------------------------------------------------ #
    def save_position(
        self,
        pos_dict: Dict[str, Any],
        *,
        status: str,
    ) -> None:
        try:
            session = _et_session_date(pos_dict.get("entry_ts"))
            opened_at = pos_dict.get("entry_ts")
            closed_at = None
            if status == "closed":
                # Prefer actual exit time from payload; legacy rows only had entry_ts.
                closed_at = pos_dict.get("close_ts") or pos_dict.get("entry_ts")
            with self._connect() as c:
                c.execute(
                    """
                    INSERT INTO scalper_positions
                        (id, session_date, opened_at, closed_at, status,
                         direction, strategy, realized_pnl_usd, payload)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        status = excluded.status,
                        closed_at = COALESCE(excluded.closed_at, scalper_positions.closed_at),
                        direction = excluded.direction,
                        strategy = excluded.strategy,
                        realized_pnl_usd = excluded.realized_pnl_usd,
                        payload = excluded.payload
                    """,
                    (
                        pos_dict.get("id"),
                        session,
                        opened_at,
                        closed_at,
                        status,
                        pos_dict.get("direction"),
                        pos_dict.get("strategy"),
                        pos_dict.get("realized_pnl_usd"),
                        json.dumps(pos_dict, default=_json_default),
                    ),
                )
        except Exception:  # noqa: BLE001
            log.exception("save_position failed (id=%s)", pos_dict.get("id"))

    def load_positions(
        self,
        *,
        session_date: Optional[str] = None,
        closed_date: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        try:
            sql = "SELECT payload FROM scalper_positions WHERE 1=1"
            args: List[Any] = []
            if session_date is not None:
                sql += " AND session_date = ?"
                args.append(session_date)
            if closed_date is not None:
                sql += " AND substr(COALESCE(closed_at, opened_at), 1, 10) = ?"
                args.append(closed_date)
            if status is not None:
                sql += " AND status = ?"
                args.append(status)
            sql += " ORDER BY opened_at ASC LIMIT ?"
            args.append(limit)
            with self._connect() as c:
                rows = c.execute(sql, args).fetchall()
            out: List[Dict[str, Any]] = []
            for (raw,) in rows:
                try:
                    out.append(json.loads(raw))
                except Exception:  # noqa: BLE001
                    continue
            return out
        except Exception:  # noqa: BLE001
            log.exception("load_positions failed")
            return []


    def load_position_payload(self, position_id: str) -> Optional[Dict[str, Any]]:
        """Return latest persisted JSON for one position id, or ``None``."""
        pid = str(position_id or "").strip()
        if not pid:
            return None
        try:
            with self._connect() as c:
                row = c.execute(
                    "SELECT payload FROM scalper_positions WHERE id = ?",
                    (pid,),
                ).fetchone()
            if not row:
                return None
            return json.loads(row[0])
        except Exception:  # noqa: BLE001
            log.exception("load_position_payload failed (id=%s)", pid)
            return None


def _json_default(o: Any) -> Any:
    if isinstance(o, datetime):
        return o.isoformat()
    if hasattr(o, "value"):  # Enum
        return o.value
    return str(o)
