"""Earnings-date resolver.

Two sources, in priority order:

1. Local ``earnings.csv`` file:  ``symbol,earnings_date`` (ISO date).
   Manually maintained or pulled from any external source you like.
2. IBKR ``reqFundamentalData`` with report type ``CalendarReport``.
   Requires a Wall Street Horizon (or equivalent) fundamental-data
   subscription; degrades gracefully when unavailable.

Returns the **number of calendar days** from today to the next earnings
release, or ``None`` when unknown. A negative number means the most
recently-seen earnings date is in the past and no forward event was parsed.
"""
from __future__ import annotations

import csv
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Dict, Optional

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Local CSV cache
# ---------------------------------------------------------------------------
@dataclass
class EarningsCache:
    by_symbol: Dict[str, date]

    @classmethod
    def load(cls, path: str) -> "EarningsCache":
        p = Path(path)
        if not p.exists():
            return cls({})
        out: Dict[str, date] = {}
        with p.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.reader(fh)
            for row in reader:
                if not row or row[0].strip().startswith("#"):
                    continue
                if len(row) < 2:
                    continue
                sym = row[0].strip().upper()
                raw = row[1].strip()
                if sym.lower() in ("symbol", "ticker"):
                    continue
                try:
                    d = datetime.strptime(raw, "%Y-%m-%d").date()
                except ValueError:
                    continue
                out[sym] = d
        if out:
            log.info("Loaded %d earnings dates from %s", len(out), path)
        return cls(out)

    def get(self, symbol: str) -> Optional[date]:
        return self.by_symbol.get(symbol.upper())


# ---------------------------------------------------------------------------
# IBKR fundamentals parser
# ---------------------------------------------------------------------------
_DATE_RX = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")


def parse_next_earnings_from_xml(xml: str, today: Optional[date] = None) -> Optional[date]:
    """Best-effort parsing of IBKR's ``CalendarReport`` XML.

    The XML schema differs by provider; instead of strict parsing we scan
    for the first date tag that looks like it is flagged as an earnings
    event, preferring dates on or after today.
    """
    if not xml:
        return None
    today = today or date.today()
    candidates = []
    # Loose scan: <... earning ...>...<... 2026-01-30 ...>
    for m in re.finditer(r"(?i)earning[s]?[^<]*<[^>]*>([^<]+)</", xml):
        frag = m.group(1)
        dm = _DATE_RX.search(frag)
        if dm:
            try:
                d = date(int(dm.group(1)), int(dm.group(2)), int(dm.group(3)))
                candidates.append(d)
            except ValueError:
                pass
    # Generic date tag near 'EPS' or 'Earnings'
    if not candidates:
        for m in _DATE_RX.finditer(xml):
            try:
                d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                candidates.append(d)
            except ValueError:
                pass

    if not candidates:
        return None

    future = sorted(d for d in candidates if d >= today)
    if future:
        return future[0]
    # Fall back to most recent past date.
    return sorted(candidates)[-1]


def days_until(d: Optional[date], today: Optional[date] = None) -> Optional[int]:
    if d is None:
        return None
    today = today or date.today()
    return (d - today).days
