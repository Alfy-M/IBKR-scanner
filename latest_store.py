"""In-memory holder for the most-recently-completed scan.

The UI shows scan tables by job-id, which is tied to the browser session
that issued ``POST /api/scan``. But scans can also come from:

  * the background scheduler, or
  * a manual scan from a different tab / an earlier session.

A browser that refreshes, or a browser that never issued the scan,
should still see the latest candidate lists. This module is a thin
shared slot both the FastAPI app and the scheduler write to, and the
``GET /api/scan/latest`` endpoint reads from.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from typing import Any, Dict, Optional

import pandas as pd


_LATEST_DF: Optional[pd.DataFrame] = None
_LATEST_AT: Optional[datetime] = None
_LATEST_CFG_SUMMARY: Optional[Dict[str, Any]] = None
_LATEST_SOURCE: str = "none"   # 'manual' | 'scheduled' | 'none'


def set_latest(
    df: Optional[pd.DataFrame],
    *,
    source: str,
    cfg_summary: Optional[Dict[str, Any]] = None,
) -> None:
    global _LATEST_DF, _LATEST_AT, _LATEST_CFG_SUMMARY, _LATEST_SOURCE
    if df is None:
        return
    # Defensive copy so later mutations upstream don't affect our snapshot.
    _LATEST_DF = df.copy(deep=False)
    _LATEST_AT = datetime.now()
    _LATEST_CFG_SUMMARY = dict(cfg_summary or {})
    _LATEST_SOURCE = source


def get_latest() -> Dict[str, Any]:
    return {
        "df": _LATEST_DF,
        "at": _LATEST_AT.isoformat(timespec="seconds") if _LATEST_AT else None,
        "cfg": dict(_LATEST_CFG_SUMMARY or {}),
        "source": _LATEST_SOURCE,
        "rows": 0 if _LATEST_DF is None else int(len(_LATEST_DF)),
    }
