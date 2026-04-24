"""Core scanner: trend regime + price action + IV context + option tradability.

Pipeline
--------

Phase 1 (per symbol, parallel):
  1. Fetch 2 y daily bars.
  2. RSI, ATR, SMA50 trend regime, realized vol, ADV.
  3. Swing-pivot S/R clusters.
  4. Historical 30-d ATM IV, rank / percentile on 8 / 13 / 26 / 52 weeks.
  5. Earnings date (IBKR fundamentals or local CSV).
  6. Compute component scores (trend, RSI, S/R, IV, event) — options
     liquidity component initialized to None.

Phase 2 (top-K candidates per side, serial to respect pacing):
  7. Pull ATM option snapshot ~target DTE for the relevant right (C / P).
  8. Compute liquidity component (spread + OI + volume) and final score.

Modes
-----
  * ``scan_mode = "pullback"`` (default): buy calls on mild RSI weakness
    in uptrends, buy puts on mild RSI strength in downtrends.
  * ``scan_mode = "extreme"``: original contrarian rules (RSI >= 70 / <= 30).
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional

import pandas as pd

from cache import ScannerCache
from config import ScannerConfig
from earnings import EarningsCache, days_until, parse_next_earnings_from_xml
from ibkr_client import IBKRClient, OptionSnapshot
from indicators import (
    BollingerSqueeze,
    BreakoutSignal,
    SRLevels,
    atr,
    average_dollar_volume,
    bollinger_squeeze,
    breakout_signals,
    realized_vol,
    rsi,
    support_resistance,
    trend_regime,
)
from iv_analyzer import IVStats, compute_iv_stats
from sectors import SECTOR_ETFS, SECTOR_NAME, sector_for

# Avoid a circular import: only pull in BacktestConfig for typing.
try:
    from backtest.bt_config import BacktestConfig  # noqa: F401
except Exception:  # noqa: BLE001
    BacktestConfig = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

# The optional ``meta`` dict carries per-phase context. Keys in use:
#   - ``phase``: "analyze" during Phase 1 (parallel fundamentals/technicals),
#                "enrich"  during Phase 2 (serial ATM option snapshots).
#   - ``enrich_done`` / ``enrich_total``: counters for the enrichment loop.
ProgressCB = Optional[
    Callable[[str, int, int, Optional["ScanRow"], Optional[Dict[str, Any]]], Awaitable[None]]
]


# ---------------------------------------------------------------------------
# Result row
# ---------------------------------------------------------------------------
@dataclass
class ScanRow:
    symbol: str
    price: float
    rsi: Optional[float]
    atr_pct: Optional[float]
    rv20: Optional[float]                  # annualized realized vol
    adv_usd_20: Optional[float]            # 20-day avg $ volume

    # ISO timestamp of the daily bar whose close supplied ``price``. This
    # is usually yesterday's session close (IBKR's last completed daily
    # bar at scan time), which is why ``price`` can legitimately differ
    # from the live 5m bars shown by the trigger engine during RTH.
    price_as_of: Optional[str] = None

    # Trend
    trend_label: str = "unknown"
    trend_sma: Optional[float] = None
    trend_slope: Optional[float] = None
    trend_price_vs_sma: Optional[float] = None

    # S/R
    nearest_support: Optional[float] = None
    nearest_resistance: Optional[float] = None
    dist_to_support_pct: Optional[float] = None
    dist_to_resistance_pct: Optional[float] = None
    supports: List[float] = field(default_factory=list)
    resistances: List[float] = field(default_factory=list)

    # IV
    iv_current: Optional[float] = None
    # Source of ``iv_current``: "historical" (last plausible value from
    # OPTION_IMPLIED_VOLATILITY series) or "live_atm" (live ATM option
    # IV from enrichment, preferred when available because the
    # historical series occasionally returns bogus trailing values).
    iv_current_source: Optional[str] = None
    iv_rank_8w: Optional[float] = None
    iv_rank_13w: Optional[float] = None
    iv_rank_26w: Optional[float] = None
    iv_rank_52w: Optional[float] = None
    iv_pct_8w: Optional[float] = None
    iv_pct_13w: Optional[float] = None
    iv_pct_26w: Optional[float] = None
    iv_pct_52w: Optional[float] = None
    iv_hv_ratio: Optional[float] = None    # IV_current / realized_vol_20

    # Events
    # True when the underlying is an ETF / ETN / index (anything that
    # doesn't have earnings). We treat the event score as neutral for
    # these so the absence of an earnings date is not a soft penalty.
    is_etf: bool = False
    stock_type: Optional[str] = None       # raw IBKR contractDetails.stockType
    next_earnings: Optional[str] = None    # ISO date
    days_to_earnings: Optional[int] = None
    earnings_source: Optional[str] = None  # "csv" | "ibkr" | "unknown"

    # Put/Call sentiment aggregates (chain-wide, from generic ticks 100/101
    # on the underlying). Populated once per row during phase 2.
    #   pc_volume_ratio: intraday puts-traded / calls-traded — sentiment
    #   pc_oi_ratio:     total open puts / open calls — positioning
    # Common interpretation:
    #   > 1.0  → more puts than calls (bearish / defensive / hedged)
    #   0.7-1  → roughly balanced
    #   < 0.7  → call-heavy (bullish / speculative)
    # Extremes (>1.5 or <0.4) are often read as contrarian.
    call_option_volume: Optional[int] = None
    put_option_volume: Optional[int] = None
    call_option_oi: Optional[int] = None
    put_option_oi: Optional[int] = None
    pc_volume_ratio: Optional[float] = None
    pc_oi_ratio: Optional[float] = None

    # Option enrichment (set in phase 2)
    opt_call_bid: Optional[float] = None
    opt_call_ask: Optional[float] = None
    opt_call_mid: Optional[float] = None
    opt_call_iv: Optional[float] = None
    opt_call_delta: Optional[float] = None
    opt_call_oi: Optional[int] = None
    opt_call_volume: Optional[int] = None
    opt_call_spread_pct: Optional[float] = None
    opt_call_strike: Optional[float] = None
    opt_call_expiry: Optional[str] = None
    opt_call_dte: Optional[int] = None

    opt_put_bid: Optional[float] = None
    opt_put_ask: Optional[float] = None
    opt_put_mid: Optional[float] = None
    opt_put_iv: Optional[float] = None
    opt_put_delta: Optional[float] = None
    opt_put_oi: Optional[int] = None
    opt_put_volume: Optional[int] = None
    opt_put_spread_pct: Optional[float] = None
    opt_put_strike: Optional[float] = None
    opt_put_expiry: Optional[str] = None
    opt_put_dte: Optional[int] = None

    # Risk/reward plan (computed from S/R levels and option delta).
    # Framed around the *intended trade*, not the current spot:
    #   CALL: entry = nearest support (where you want to buy the pullback);
    #         target = nearest resistance; stop = entry - 0.5 * ATR.
    #   PUT:  entry = nearest resistance (where you want to fade the bounce);
    #         target = nearest support;    stop = entry + 0.5 * ATR.
    # The option premium at the (hypothetical) entry level is projected
    # linearly from the current mid via |delta|.
    call_entry: Optional[float] = None         # intended entry price of the underlying
    call_target: Optional[float] = None        # target price of the underlying
    call_stop: Optional[float] = None          # invalidation price of the underlying
    opt_call_price_at_entry: Optional[float] = None   # estimated option value at entry
    opt_call_price_at_target: Optional[float] = None  # estimated option value at target
    opt_call_price_at_stop: Optional[float] = None    # estimated option value at stop
    call_rr: Optional[float] = None            # reward / risk (per option contract)

    put_entry: Optional[float] = None
    put_target: Optional[float] = None
    put_stop: Optional[float] = None
    opt_put_price_at_entry: Optional[float] = None
    opt_put_price_at_target: Optional[float] = None
    opt_put_price_at_stop: Optional[float] = None
    put_rr: Optional[float] = None

    # --- Bollinger-Band squeeze (daily, Phase 1) ---
    # A "squeeze" is a volatility compression: bandwidth percentile at
    # or below cfg.bb_squeeze_pctl within the lookback window. These
    # setups historically precede directional expansions. We boost the
    # score symmetrically (both sides) since the squeeze is directionless
    # until the break.
    bb_bandwidth: Optional[float] = None
    bb_bandwidth_pctl: Optional[float] = None  # 0..100 (low = squeezed)
    bb_upper: Optional[float] = None
    bb_lower: Optional[float] = None
    bb_squeezed: bool = False

    # --- Breakout continuation (daily, Phase 1) ---
    # True when the LATEST daily close has cleared the prior N-day high
    # (for up) or low (for down), excluding today. Used as an alternative
    # directional engine alongside the pullback setup.
    breakout_up: bool = False
    breakout_down: bool = False
    breakout_recent_high: Optional[float] = None
    breakout_recent_low: Optional[float] = None
    breakout_pct_up: Optional[float] = None
    breakout_pct_down: Optional[float] = None
    breakout_volume_ratio: Optional[float] = None

    # --- Sector relative strength (post-phase-1, before enrichment) ---
    sector: Optional[str] = None       # e.g. "Technology"
    sector_etf: Optional[str] = None   # e.g. "XLK"
    sector_return: Optional[float] = None   # N-day return of sector ETF
    sector_rank: Optional[int] = None       # 1 = strongest this window
    sector_total: Optional[int] = None      # total sectors ranked

    # --- Best trade "mode" per side ---
    # "pullback" = classic mean-reversion setup; "breakout" = momentum
    # continuation. Populated at scoring time based on which engine
    # contributed more to the directional score.
    mode_call: str = "pullback"
    mode_put: str = "pullback"

    # --- Scoring profile actually applied per side ---
    # One of "pullback" | "breakout" | "squeeze". Drives which weight
    # map was used to compute ``call_score`` / ``put_score``, so the UI
    # can show "profile: breakout" next to the score card. Precedence:
    #   breakout > squeeze > pullback
    # (once price action has resolved, breakout wins over a lingering
    # squeeze tag — see _profile_for_side).
    profile_call: str = "pullback"
    profile_put: str = "pullback"

    # --- Component scores (0-100 each) ---
    score_trend_put: float = 0.0
    score_trend_call: float = 0.0
    score_rsi_put: float = 0.0
    score_rsi_call: float = 0.0
    score_sr_put: float = 0.0
    score_sr_call: float = 0.0
    score_iv: float = 0.0
    score_event: float = 0.0
    score_liquidity_put: Optional[float] = None
    score_liquidity_call: Optional[float] = None
    # v2 overlays
    score_squeeze: float = 0.0                       # shared, directionless
    score_breakout_call: float = 0.0                 # breakout-continuation call score
    score_breakout_put: float = 0.0                  # breakout-continuation put score
    score_sector_call: Optional[float] = None        # None until sector ranks computed
    score_sector_put: Optional[float] = None
    score_pc_call: Optional[float] = None            # None until P/C aggregates fetched
    score_pc_put: Optional[float] = None

    # --- Weighted totals (0-100) ---
    put_score: float = 0.0
    call_score: float = 0.0
    enriched: bool = False
    notes: str = ""


# ---------------------------------------------------------------------------
# Component scorers (all return 0..100)
# ---------------------------------------------------------------------------
def _score_rsi(rsi_val: Optional[float], side: str, cfg: ScannerConfig) -> float:
    if rsi_val is None:
        return 0.0
    if cfg.scan_mode == "extreme":
        if side == "put":
            return min(100.0, max(0.0, (rsi_val - cfg.overbought_rsi) / 15.0) * 100.0)
        else:
            return min(100.0, max(0.0, (cfg.oversold_rsi - rsi_val) / 15.0) * 100.0)

    # Pullback mode: want RSI inside the configured band, peak at the middle.
    if side == "put":
        lo, hi = cfg.put_rsi_min, cfg.put_rsi_max
    else:
        lo, hi = cfg.call_rsi_min, cfg.call_rsi_max
    if rsi_val < lo or rsi_val > hi:
        return 0.0
    center = (lo + hi) / 2.0
    half = (hi - lo) / 2.0
    # Triangular: 100 at center, 40 at edges.
    return 40.0 + 60.0 * max(0.0, 1.0 - abs(rsi_val - center) / half)


def _score_sr(dist_pct: Optional[float], cfg: ScannerConfig) -> float:
    if dist_pct is None or dist_pct < 0:
        return 0.0
    if dist_pct <= cfg.sr_proximity_pct:
        return 100.0
    fade = max(0.0, 1 - (dist_pct - cfg.sr_proximity_pct) / (cfg.sr_proximity_pct * 2))
    return 100.0 * fade


def _score_iv(iv_rank_primary: Optional[float], iv_hv_ratio: Optional[float]) -> float:
    """Prefer low IV rank but penalize names where IV is dead-collapsed relative to RV.

    * Half the score from "cheap IV" (low rank == good).
    * Half from IV/HV ratio, favoring 0.9..1.3 (slight premium over realized
      vol is healthy; ratios far below 0.8 or above 1.8 are penalized).
    """
    if iv_rank_primary is None:
        rank_part = 50.0
    else:
        rank_part = max(0.0, 100.0 - iv_rank_primary)  # 0 IV rank -> 100

    if iv_hv_ratio is None:
        ratio_part = 50.0
    else:
        # Triangular centered at 1.1 with half-width 0.7; clamp 0..100.
        dist = abs(iv_hv_ratio - 1.1)
        ratio_part = max(0.0, 100.0 * (1.0 - dist / 0.7))

    return 0.5 * rank_part + 0.5 * ratio_part


def _score_event(
    days_to_earnings: Optional[int],
    cfg: ScannerConfig,
    is_etf: bool = False,
) -> float:
    """100 = clean window, 0 = earnings inside cooldown.

    ETFs / ETNs / indices don't have earnings, so the usual "unknown"
    soft penalty of 60 is not appropriate — we return 100 (clean) for
    those so a valid ETF setup isn't handicapped vs. single-stocks.
    """
    if is_etf:
        return 100.0
    if days_to_earnings is None:
        # Unknown: soft penalty (neutral-ish).
        return 60.0
    if days_to_earnings < 0:
        # Most-recent known earnings already passed; treat as clean.
        return 100.0
    if days_to_earnings <= cfg.earnings_cooldown_days:
        return 0.0
    # Linear climb from cooldown+1 day (30) to cooldown+14 days (100).
    extra = days_to_earnings - cfg.earnings_cooldown_days
    return min(100.0, 30.0 + (extra / 14.0) * 70.0)


def _score_liquidity(snap: Optional[OptionSnapshot], adv_usd: Optional[float], cfg: ScannerConfig) -> Optional[float]:
    if snap is None:
        return None

    # Spread component (lower is better, 100 at 0%, 0 at max threshold).
    if snap.spread_pct is None:
        spread_part = 30.0
    else:
        spread_part = max(0.0, 100.0 * (1.0 - snap.spread_pct / max(cfg.max_option_spread_pct, 1e-6)))

    # OI component (log scale; saturates ~10x min threshold).
    if snap.open_interest is None:
        oi_part = 30.0
    elif snap.open_interest <= 0:
        oi_part = 0.0
    else:
        ratio = snap.open_interest / max(1, cfg.min_option_open_interest)
        oi_part = min(100.0, 40.0 + 20.0 * (ratio if ratio < 3 else 3))

    # Volume component (same treatment).
    if snap.volume is None:
        vol_part = 30.0
    elif snap.volume <= 0:
        vol_part = 10.0
    else:
        ratio = snap.volume / max(1, cfg.min_option_volume)
        vol_part = min(100.0, 40.0 + 20.0 * (ratio if ratio < 3 else 3))

    # Stock ADV component.
    if adv_usd is None:
        adv_part = 40.0
    else:
        ratio = adv_usd / max(1.0, cfg.min_adv_usd)
        adv_part = min(100.0, 40.0 + 20.0 * (ratio if ratio < 3 else 3))

    return 0.4 * spread_part + 0.25 * oi_part + 0.2 * vol_part + 0.15 * adv_part


# ---------------------------------------------------------------------------
# v2 overlays: Bollinger squeeze, breakout, sector RS, P/C extremes
# ---------------------------------------------------------------------------
def _score_squeeze(bb_pctl: Optional[float], cfg: ScannerConfig) -> float:
    """Directionless bonus for volatility compression.

    Percentile is 0..100 where lower = tighter bands vs. history. The
    score is 100 at pctl=0 (all-time-tight), stays high through the
    configured squeeze threshold, then fades linearly to 0 by ~pctl=50.
    """
    if bb_pctl is None:
        return 40.0
    thresh = cfg.bb_squeeze_pctl
    if bb_pctl <= thresh:
        # Linear 80..100 across [thresh, 0].
        return 80.0 + 20.0 * (1.0 - bb_pctl / max(thresh, 1e-9))
    # Above the squeeze threshold: fade toward 0 at pctl=50.
    fade_span = 50.0 - thresh
    if fade_span <= 0:
        return 0.0
    rem = max(0.0, fade_span - (bb_pctl - thresh)) / fade_span
    return 80.0 * rem


def _score_breakout(
    side: str,
    bo: Optional[BreakoutSignal],
    rsi_val: Optional[float],
    trend_label: str,
    cfg: ScannerConfig,
) -> float:
    """Score a momentum breakout continuation setup.

    A valid CALL breakout wants ALL of:
      - today's close above the prior N-day high (``bo.up``)
      - trend up (SMA50 rising, price above it)
      - RSI in the 55-75 band (momentum, not yet exhausted)
      - volume expansion (>= ``breakout_vol_min_ratio`` × 20-day avg)

    A valid PUT breakdown mirrors. Partial matches get partial credit so
    a near-miss (e.g. close just below resistance with rising volume)
    still surfaces above a clean-miss (no break at all).
    """
    if bo is None:
        return 0.0

    if side == "call":
        if not (bo.up or (bo.break_pct_up is not None and bo.break_pct_up >= -0.005)):
            # Not even near the breakout line — give 0 so this component
            # doesn't inflate the score of non-breakout candidates.
            return 0.0
        trend_part = 100.0 if trend_label == "up" else (40.0 if trend_label == "flat" else 0.0)
        # RSI sweet spot 55..75; peak at 65, fade outside.
        if rsi_val is None:
            rsi_part = 40.0
        elif 55.0 <= rsi_val <= 75.0:
            rsi_part = 100.0 * (1.0 - abs(rsi_val - 65.0) / 10.0)
        else:
            rsi_part = max(0.0, 50.0 - abs(rsi_val - 65.0) * 2.0)
        # Break strength: 0% above line -> 50, thresh above -> 100.
        if bo.break_pct_up is None:
            break_part = 40.0
        elif bo.break_pct_up < 0:
            break_part = max(0.0, 50.0 + bo.break_pct_up * 5000.0)  # -1% -> 0
        else:
            break_part = min(100.0, 50.0 + bo.break_pct_up * 5000.0)
        # Volume.
        if bo.volume_ratio is None:
            vol_part = 40.0
        else:
            ratio = bo.volume_ratio / max(cfg.breakout_vol_min_ratio, 1e-9)
            vol_part = min(100.0, 50.0 * ratio)
        return 0.30 * trend_part + 0.20 * rsi_part + 0.25 * break_part + 0.25 * vol_part

    else:  # put
        if not (bo.down or (bo.break_pct_down is not None and bo.break_pct_down >= -0.005)):
            return 0.0
        trend_part = 100.0 if trend_label == "down" else (40.0 if trend_label == "flat" else 0.0)
        if rsi_val is None:
            rsi_part = 40.0
        elif 25.0 <= rsi_val <= 45.0:
            rsi_part = 100.0 * (1.0 - abs(rsi_val - 35.0) / 10.0)
        else:
            rsi_part = max(0.0, 50.0 - abs(rsi_val - 35.0) * 2.0)
        if bo.break_pct_down is None:
            break_part = 40.0
        elif bo.break_pct_down < 0:
            break_part = max(0.0, 50.0 + bo.break_pct_down * 5000.0)
        else:
            break_part = min(100.0, 50.0 + bo.break_pct_down * 5000.0)
        if bo.volume_ratio is None:
            vol_part = 40.0
        else:
            ratio = bo.volume_ratio / max(cfg.breakout_vol_min_ratio, 1e-9)
            vol_part = min(100.0, 50.0 * ratio)
        return 0.30 * trend_part + 0.20 * rsi_part + 0.25 * break_part + 0.25 * vol_part


def _score_sector(rank: Optional[int], total: Optional[int], side: str) -> Optional[float]:
    """Relative-strength sector gate.

    CALLs favor being in a top-ranked sector (risers get the tailwind);
    PUTs favor being in a bottom-ranked sector (shorts work best when
    the whole sector is already weakening). A linear ramp from 0 to 100
    across the rank distribution is sufficient — the absolute return
    matters less than the *order* since the purpose is "route the trade
    toward the already-moving side".
    """
    if rank is None or total is None or total < 2:
        return None  # neutral/missing — aggregator fills 40
    pos = (rank - 1) / (total - 1)   # 0 = best, 1 = worst
    if side == "call":
        return 100.0 * (1.0 - pos)
    return 100.0 * pos


def _score_pc(pc_ratio: Optional[float], side: str, cfg: ScannerConfig) -> Optional[float]:
    """Contrarian put/call-ratio gate.

    CALL: crowd-fearful (pc high) is bullish; crowd-euphoric (pc low) is
    bearish. PUT mirrors. Score centered at 50 for pc ≈ 1.0 and climbs /
    falls toward the configured extremes. Returns ``None`` when the P/C
    data hasn't been fetched yet (so the aggregator leaves it as neutral).
    """
    if pc_ratio is None:
        return None
    bull = cfg.pc_bullish_extreme       # e.g. 1.4
    bear = cfg.pc_bearish_extreme       # e.g. 0.5
    if side == "call":
        if pc_ratio >= bull:
            return 100.0
        if pc_ratio <= bear:
            return 0.0
        # Linear 0..100 across [bear, bull].
        return 100.0 * (pc_ratio - bear) / max(bull - bear, 1e-9)
    # put
    if pc_ratio <= bear:
        return 100.0
    if pc_ratio >= bull:
        return 0.0
    return 100.0 * (bull - pc_ratio) / max(bull - bear, 1e-9)


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------
def _weighted_total(components: Dict[str, float], weights: Dict[str, float]) -> float:
    total_w = sum(weights.values()) or 1.0
    score = 0.0
    for key, w in weights.items():
        v = components.get(key)
        # Missing (e.g. liquidity before enrichment, sector not mapped,
        # P/C aggregates not yet fetched) -> neutral-low (40).
        if v is None:
            v = 40.0
        score += (w / total_w) * v
    return round(score, 2)


def _profile_for_side(row: ScanRow, side: str) -> str:
    """Decide which weight profile applies to this (row, side).

    Precedence: ``breakout`` > ``squeeze`` > ``pullback``. Once price
    action has resolved into a confirmed breakout we score it under the
    breakout profile even if the symbol is ALSO tagged as squeezed;
    the resolved move matters more than the prior compression tag.

    Kept deliberately separate from the trigger-engine's
    ``_resolve_trigger_kind_and_level`` helper so we can unit-test the
    precedence in isolation, but both functions must agree on
    precedence — enforced by test + shared precedence comment.
    """
    mode = (row.mode_call if side == "call" else row.mode_put) or "pullback"
    # Breakout takes precedence *only* when today's daily close actually
    # cleared the level — otherwise we'd over-classify stocks merely
    # flagged by the scorer.
    broke = bool(row.breakout_up if side == "call" else row.breakout_down)
    if mode == "breakout" and broke:
        return "breakout"
    if bool(row.bb_squeezed):
        return "squeeze"
    return "pullback"


def _compute_totals(row: ScanRow, cfg: ScannerConfig) -> None:
    # Compute the directional "mode" (pullback/breakout) FIRST, so
    # _profile_for_side can read row.mode_* below. Thresholds are the
    # same as before: breakout wins when its sub-score beats the
    # pullback composite by 10+.
    pullback_call = (row.score_trend_call + row.score_rsi_call + row.score_sr_call) / 3.0
    pullback_put = (row.score_trend_put + row.score_rsi_put + row.score_sr_put) / 3.0
    row.mode_call = "breakout" if row.score_breakout_call > pullback_call + 10.0 else "pullback"
    row.mode_put = "breakout" if row.score_breakout_put > pullback_put + 10.0 else "pullback"

    # Pick the weight profile per side. We apply DIFFERENT weight sets
    # per direction: a symbol can legitimately be a pullback candidate
    # on one side and a breakout on the other (rare but possible in
    # choppy regimes).
    row.profile_call = _profile_for_side(row, "call")
    row.profile_put = _profile_for_side(row, "put")

    profiles = getattr(cfg, "weight_profiles", None) or {}
    # Fall back to the legacy flat ``weights`` dict if a profile is
    # missing from config (e.g. a user-supplied custom ScannerConfig).
    w_call = profiles.get(row.profile_call) or cfg.weights
    w_put = profiles.get(row.profile_put) or cfg.weights

    # Common components (shared across call/put).
    common = {"iv": row.score_iv, "event": row.score_event, "squeeze": row.score_squeeze}

    row.put_score = _weighted_total(
        {
            "trend": row.score_trend_put,
            "rsi": row.score_rsi_put,
            "sr": row.score_sr_put,
            "iv": common["iv"],
            "event": common["event"],
            "liquidity": row.score_liquidity_put,
            "breakout": row.score_breakout_put,
            "squeeze": common["squeeze"],
            "sector": row.score_sector_put,
            "pc": row.score_pc_put,
        },
        w_put,
    )
    row.call_score = _weighted_total(
        {
            "trend": row.score_trend_call,
            "rsi": row.score_rsi_call,
            "sr": row.score_sr_call,
            "iv": common["iv"],
            "event": common["event"],
            "liquidity": row.score_liquidity_call,
            "breakout": row.score_breakout_call,
            "squeeze": common["squeeze"],
            "sector": row.score_sector_call,
            "pc": row.score_pc_call,
        },
        w_call,
    )


# ---------------------------------------------------------------------------
# Cache-aware data loaders
# ---------------------------------------------------------------------------
async def _load_bars_cached(
    client: IBKRClient,
    contract,
    symbol: str,
    cache: Optional[ScannerCache],
    cfg: ScannerConfig,
    force: bool = False,
) -> pd.DataFrame:
    """Return 2y daily bars, pulling only the missing tail from IBKR."""
    today = date.today()
    if cache and not force:
        cached = cache.bars_get(symbol)
        if not cached.empty:
            last = cached.index.max().date()
            stale_days = (today - last).days
            if stale_days <= cfg.cache_bars_ttl_days:
                return cached
            # Fetch only the missing tail (with a small overlap buffer).
            dur_days = min(max(stale_days + 5, 10), 365)
            duration = f"{dur_days} D"
            delta = await client.historical_bars(contract, duration=duration, bar_size="1 day")
            if not delta.empty:
                cache.bars_upsert(symbol, delta)
                return cache.bars_get(symbol)
            return cached

    bars = await client.historical_bars(contract, duration="2 Y", bar_size="1 day")
    if cache and not bars.empty:
        cache.bars_upsert(symbol, bars)
    return bars


async def _load_iv_cached(
    client: IBKRClient,
    contract,
    symbol: str,
    cache: Optional[ScannerCache],
    cfg: ScannerConfig,
    force: bool = False,
) -> pd.Series:
    """Return ~1y daily ATM IV series, pulling only the missing tail."""
    today = date.today()
    if cache and not force:
        cached = cache.iv_get(symbol)
        if not cached.empty:
            last = cached.index.max().date()
            stale_days = (today - last).days
            if stale_days <= cfg.cache_iv_ttl_days:
                return cached
            dur_days = min(max(stale_days + 5, 10), 365)
            delta = await client.historical_iv(contract, duration=f"{dur_days} D")
            if not delta.empty:
                cache.iv_upsert(symbol, delta)
                return cache.iv_get(symbol)
            return cached

    series = await client.historical_iv(contract, duration="1 Y")
    if cache and not series.empty:
        cache.iv_upsert(symbol, series)
    return series


async def _load_earnings_cached(
    client: IBKRClient,
    contract,
    symbol: str,
    local_cache: EarningsCache,
    db_cache: Optional[ScannerCache],
    cfg: ScannerConfig,
    force: bool = False,
):
    """Resolve next earnings date. Priority: CSV > DB cache > IBKR fundamentals.
    Returns (date|None, source_str)."""
    csv_date = local_cache.get(symbol)
    if csv_date is not None:
        return (csv_date, "csv")

    if db_cache and not force:
        hit = db_cache.earnings_get(symbol, cfg.cache_earnings_ttl_hours * 3600)
        if hit is not None:
            d, src = hit
            # Re-label so the UI knows where it came from.
            return (d, f"cached/{src}" if src not in ("cache",) else "cached")

    # Only try IBKR if it hasn't been globally disabled for this scan.
    d = None
    source = "unknown"
    if cfg.earnings_from_ibkr and not getattr(client, "_fundamentals_disabled", False):
        xml = await client.fundamentals_calendar(contract)
        if xml:
            d = parse_next_earnings_from_xml(xml)
            if d is not None:
                source = "ibkr"
        await asyncio.sleep(cfg.request_pacing_seconds)

    if db_cache is not None:
        db_cache.earnings_set(symbol, d, source)
    return (d, source)


# ---------------------------------------------------------------------------
# Phase 1: per-symbol underlying analysis
#
# ``analyze_symbol_from_data`` is the pure, IBKR-free core. It does *no*
# clock lookups, *no* network calls, and no cache access — all inputs
# must be passed in by the caller. This is what powers the backtester
# (``backtest.bt_signal_walk``) and makes the "what would the scanner
# have seen on 2025-06-14?" question answerable.
#
# ``analyze_symbol`` (below) is a thin async wrapper that fetches the
# data from IBKR + the SQLite cache + the earnings resolver, then calls
# the pure function with ``as_of_date=None`` (meaning "use the last
# available bar").
# ---------------------------------------------------------------------------
def analyze_symbol_from_data(
    symbol: str,
    daily_bars: pd.DataFrame,
    iv_series: pd.Series,
    cfg: ScannerConfig,
    *,
    as_of_date: Optional[date] = None,
    stock_type: Optional[str] = None,
    next_earnings: Optional[date] = None,
    earnings_source: str = "unknown",
    bt_cfg: Optional["BacktestConfig"] = None,
) -> Optional[ScanRow]:
    """Pure point-in-time Phase-1 analysis.

    Parameters
    ----------
    symbol:
        Ticker being analyzed.
    daily_bars:
        2y daily OHLCV DataFrame, datetime-indexed (as produced by
        :meth:`ScannerCache.bars_get`).
    iv_series:
        ~1y daily ATM IV series, datetime-indexed. Can be empty if the
        cache has no IV history — ranks will simply be ``None``.
    cfg:
        Active :class:`ScannerConfig` (thresholds, weight profiles, etc.).
    as_of_date:
        If provided, *everything* is computed as if today were this date:
        ``daily_bars`` and ``iv_series`` are sliced via ``.loc[:as_of_date]``
        before any indicator runs. Pass ``None`` (default) for "use the
        most recent bar" — this is what the live scanner wants.
    stock_type:
        Pre-resolved IBKR ``contractDetails.stockType`` if the caller has
        it cached. Used to flag ETFs so the earnings penalty is skipped.
    next_earnings:
        Next-earnings date if known; ``None`` means "unknown".
    earnings_source:
        Free-text label shown in the UI ("csv", "ibkr", "cached/csv",
        "etf (no earnings)", etc.).
    bt_cfg:
        Backtest-mode overrides. When provided:
        * ``score_event`` forced to ``bt_cfg.earnings_score_neutral``
          (earnings cannot be reconstructed point-in-time without a
          vendor).
        * ``score_liquidity_{call,put}`` set to
          ``bt_cfg.option_score_neutral`` (no options-chain enrichment
          in backtest).
    """
    if daily_bars is None or daily_bars.empty or len(daily_bars) < 60:
        return None

    bars = daily_bars
    if as_of_date is not None:
        # Slice STRICTLY at/before the as-of date to prevent look-ahead.
        # pandas label slicing is inclusive on both ends which is what we
        # want here ("bars up to and including D's close").
        bars = bars.loc[:pd.Timestamp(as_of_date)]
        if bars.empty or len(bars) < 60:
            return None
    iv_hist = iv_series
    if iv_series is not None and not iv_series.empty and as_of_date is not None:
        iv_hist = iv_series.loc[:pd.Timestamp(as_of_date)]

    closes = bars["close"].astype(float)
    price = float(closes.iloc[-1])
    try:
        price_as_of = pd.Timestamp(bars.index[-1]).isoformat()
    except Exception:  # noqa: BLE001
        price_as_of = None

    # --- price / momentum indicators ---
    rsi_series = rsi(closes, cfg.rsi_period)
    rsi_val = float(rsi_series.iloc[-1]) if not rsi_series.empty else None
    atr_series = atr(bars, 14)
    atr_val = float(atr_series.iloc[-1]) if not atr_series.empty else None
    atr_pct = (atr_val / price) if (atr_val and price) else None
    rv20 = realized_vol(closes, cfg.realized_vol_window)
    adv20 = average_dollar_volume(bars, 20)

    tr = trend_regime(
        closes,
        sma_period=cfg.trend_sma_period,
        slope_window=cfg.trend_slope_window,
        min_slope_pct=cfg.trend_min_slope_pct,
    )
    sr = support_resistance(
        bars,
        price=price,
        pivot_window=5,
        cluster_tol_pct=0.015,
        max_levels_per_side=5,
    )
    bb = bollinger_squeeze(
        closes,
        period=cfg.bb_period,
        stddev=cfg.bb_stddev,
        lookback=cfg.bb_lookback,
        squeeze_pctl=cfg.bb_squeeze_pctl,
    )
    bo = breakout_signals(bars, lookback=cfg.breakout_lookback)

    if iv_hist is None or iv_hist.empty:
        iv_stats = IVStats()
    else:
        iv_stats = compute_iv_stats(iv_hist)
    iv_flat = iv_stats.as_flat()
    iv_hv_ratio = None
    if iv_flat.get("iv_current") and rv20 and rv20 > 0:
        iv_hv_ratio = iv_flat["iv_current"] / rv20

    is_etf = (stock_type or "").upper() in ("ETF", "ETN", "ADR")
    # Earnings context — callers that have no resolver should pass
    # ``next_earnings=None`` and we'll default to neutral scoring.
    if is_etf:
        next_ed, ed_source = None, "etf (no earnings)"
        dte_earn = None
    else:
        next_ed = next_earnings
        ed_source = earnings_source
        # For the backtest we intentionally cannot reconstruct the
        # point-in-time "next earnings" without a vendor feed. Caller
        # passes ``next_earnings=None`` and we treat the component as
        # neutral via ``bt_cfg`` below.
        dte_earn = days_until(next_ed) if next_ed else None

    primary_rank = iv_flat.get(f"iv_rank_{cfg.primary_iv_lookback_weeks}w")
    row = ScanRow(
        symbol=symbol,
        price=round(price, 4),
        price_as_of=price_as_of,
        rsi=round(rsi_val, 2) if rsi_val is not None else None,
        atr_pct=round(atr_pct, 5) if atr_pct is not None else None,
        rv20=round(rv20, 4) if rv20 is not None else None,
        adv_usd_20=round(adv20, 0) if adv20 is not None else None,
        trend_label=tr.label,
        trend_sma=round(tr.sma_value, 2) if tr.sma_value else None,
        trend_slope=round(tr.sma_slope, 6) if tr.sma_slope is not None else None,
        trend_price_vs_sma=round(tr.price_vs_sma_pct, 4) if tr.price_vs_sma_pct is not None else None,
        nearest_support=round(sr.nearest_support, 2) if sr.nearest_support else None,
        nearest_resistance=round(sr.nearest_resistance, 2) if sr.nearest_resistance else None,
        dist_to_support_pct=round(sr.dist_to_support_pct, 5) if sr.dist_to_support_pct is not None else None,
        dist_to_resistance_pct=round(sr.dist_to_resistance_pct, 5) if sr.dist_to_resistance_pct is not None else None,
        supports=[round(x, 2) for x in sr.supports],
        resistances=[round(x, 2) for x in sr.resistances],
        iv_current=iv_flat.get("iv_current"),
        iv_current_source=("historical" if iv_flat.get("iv_current") is not None else None),
        iv_rank_8w=iv_flat.get("iv_rank_8w"),
        iv_rank_13w=iv_flat.get("iv_rank_13w"),
        iv_rank_26w=iv_flat.get("iv_rank_26w"),
        iv_rank_52w=iv_flat.get("iv_rank_52w"),
        iv_pct_8w=iv_flat.get("iv_pct_8w"),
        iv_pct_13w=iv_flat.get("iv_pct_13w"),
        iv_pct_26w=iv_flat.get("iv_pct_26w"),
        iv_pct_52w=iv_flat.get("iv_pct_52w"),
        iv_hv_ratio=round(iv_hv_ratio, 3) if iv_hv_ratio else None,
        next_earnings=next_ed.isoformat() if next_ed else None,
        days_to_earnings=dte_earn,
        earnings_source=ed_source or "unknown",
        is_etf=is_etf,
        stock_type=stock_type,
        bb_bandwidth=bb.bandwidth,
        bb_bandwidth_pctl=bb.bandwidth_pctl,
        bb_upper=round(bb.upper, 4) if bb.upper is not None else None,
        bb_lower=round(bb.lower, 4) if bb.lower is not None else None,
        bb_squeezed=bb.is_squeezed,
        breakout_up=bo.up,
        breakout_down=bo.down,
        breakout_recent_high=bo.recent_high,
        breakout_recent_low=bo.recent_low,
        breakout_pct_up=bo.break_pct_up,
        breakout_pct_down=bo.break_pct_down,
        breakout_volume_ratio=bo.volume_ratio,
        sector_etf=sector_for(symbol),
        sector=(SECTOR_NAME.get(sector_for(symbol) or "")),
    )

    # --- component scores ---
    row.score_trend_call = round(tr.score_call * 100.0, 2)
    row.score_trend_put = round(tr.score_put * 100.0, 2)
    row.score_rsi_call = round(_score_rsi(rsi_val, "call", cfg), 2)
    row.score_rsi_put = round(_score_rsi(rsi_val, "put", cfg), 2)
    row.score_sr_call = round(_score_sr(row.dist_to_support_pct, cfg), 2)
    row.score_sr_put = round(_score_sr(row.dist_to_resistance_pct, cfg), 2)
    row.score_iv = round(_score_iv(primary_rank, iv_hv_ratio), 2)
    if bt_cfg is not None:
        # Neutral earnings in backtest — cannot reconstruct the
        # point-in-time next-earnings date without a vendor. ETFs still
        # short-circuit to 100 via ``_score_event`` even in live mode;
        # the neutral-60 is only for non-ETFs with unknown earnings.
        if is_etf:
            row.score_event = round(_score_event(None, cfg, is_etf=True), 2)
        else:
            row.score_event = float(bt_cfg.earnings_score_neutral)
    else:
        row.score_event = round(_score_event(dte_earn, cfg, is_etf=is_etf), 2)
    row.score_squeeze = round(_score_squeeze(bb.bandwidth_pctl, cfg), 2)
    row.score_breakout_call = round(
        _score_breakout("call", bo, rsi_val, tr.label, cfg), 2
    )
    row.score_breakout_put = round(
        _score_breakout("put", bo, rsi_val, tr.label, cfg), 2
    )

    # Option-liquidity component: neutralized in backtest because the
    # historical option chain is not available. _compute_totals will
    # then blend this into the weighted total the same way a real
    # enriched row does.
    if bt_cfg is not None:
        row.score_liquidity_call = float(bt_cfg.option_score_neutral)
        row.score_liquidity_put = float(bt_cfg.option_score_neutral)

    _compute_totals(row, cfg)
    return row


async def analyze_symbol(
    client: IBKRClient,
    symbol: str,
    cfg: ScannerConfig,
    earnings_cache: EarningsCache,
    db_cache: Optional[ScannerCache],
    sem: asyncio.Semaphore,
    force_refresh: bool = False,
) -> Optional[ScanRow]:
    async with sem:
        try:
            contract = await client.qualify_stock(symbol)
            if contract is None:
                return None

            bars = await _load_bars_cached(client, contract, symbol, db_cache, cfg, force=force_refresh)
            if bars.empty or len(bars) < 60:
                log.info("%s: not enough bars", symbol)
                return None
            await asyncio.sleep(cfg.request_pacing_seconds * 0.25)

            iv_hist = await _load_iv_cached(client, contract, symbol, db_cache, cfg, force=force_refresh)
            await asyncio.sleep(cfg.request_pacing_seconds * 0.25)

            if iv_hist is None or iv_hist.empty:
                log.info(
                    "%s: empty OPTION_IMPLIED_VOLATILITY series — "
                    "IV ranks will be unavailable this scan",
                    symbol,
                )

            stock_type = await client.stock_type(contract)
            is_etf = (stock_type or "").upper() in ("ETF", "ETN", "ADR")

            if is_etf:
                next_ed, ed_source = None, "etf (no earnings)"
            else:
                next_ed, ed_source = await _load_earnings_cached(
                    client, contract, symbol, earnings_cache, db_cache, cfg, force=force_refresh
                )

            # Delegate the pure analysis to ``analyze_symbol_from_data``
            # so live + backtest walk through the exact same code path.
            return analyze_symbol_from_data(
                symbol=symbol,
                daily_bars=bars,
                iv_series=iv_hist,
                cfg=cfg,
                as_of_date=None,
                stock_type=stock_type,
                next_earnings=next_ed,
                earnings_source=ed_source or "unknown",
                bt_cfg=None,
            )

        except Exception as e:  # noqa: BLE001
            log.exception("Failed to analyze %s: %s", symbol, e)
            return None


# ---------------------------------------------------------------------------
# Phase 2: option liquidity enrichment
# ---------------------------------------------------------------------------
async def enrich_row_with_options(
    client: IBKRClient,
    row: ScanRow,
    cfg: ScannerConfig,
    side: str,       # "call" | "put"
    db_cache: Optional[ScannerCache] = None,
    force_refresh: bool = False,
) -> None:
    contract = await client.qualify_stock(row.symbol)
    if contract is None:
        return
    right = "C" if side == "call" else "P"

    # Option chain params cached for cfg.cache_chain_ttl_hours.
    chain_params = None
    if db_cache and not force_refresh:
        chain_params = db_cache.chain_get(row.symbol, "SMART", cfg.cache_chain_ttl_hours * 3600)
    if chain_params is None:
        chain_params = await client.get_option_chain_params(contract)
        if chain_params and db_cache:
            db_cache.chain_set(
                row.symbol,
                chain_params.get("exchange", "SMART"),
                chain_params.get("trading_class"),
                chain_params.get("expirations", []),
                chain_params.get("strikes", []),
            )
        await asyncio.sleep(cfg.request_pacing_seconds * 0.5)

    snap = await client.atm_option_snapshot(
        contract,
        underlying_price=row.price,
        right=right,
        dte_target=cfg.option_dte_target,
        dte_min=cfg.option_dte_min,
        dte_max=cfg.option_dte_max,
        wait_seconds=cfg.option_tick_wait_s,
        chain_params=chain_params,
        liquidity_aware=cfg.option_strike_liquidity_aware,
        n_strike_candidates=cfg.option_strike_candidates,
        max_strike_drift_pct=cfg.option_strike_max_drift_pct,
        min_open_interest=cfg.min_option_open_interest,
    )
    await asyncio.sleep(cfg.request_pacing_seconds)
    if snap is None:
        return

    if side == "call":
        row.opt_call_bid = snap.bid
        row.opt_call_ask = snap.ask
        row.opt_call_mid = snap.mid
        row.opt_call_iv = snap.iv
        row.opt_call_delta = snap.delta
        row.opt_call_oi = snap.open_interest
        row.opt_call_volume = snap.volume
        row.opt_call_spread_pct = snap.spread_pct
        row.opt_call_strike = snap.strike
        row.opt_call_expiry = snap.expiry
        row.opt_call_dte = snap.dte
        row.score_liquidity_call = round(_score_liquidity(snap, row.adv_usd_20, cfg) or 0.0, 2)
    else:
        row.opt_put_bid = snap.bid
        row.opt_put_ask = snap.ask
        row.opt_put_mid = snap.mid
        row.opt_put_iv = snap.iv
        row.opt_put_delta = snap.delta
        row.opt_put_oi = snap.open_interest
        row.opt_put_volume = snap.volume
        row.opt_put_spread_pct = snap.spread_pct
        row.opt_put_strike = snap.strike
        row.opt_put_expiry = snap.expiry
        row.opt_put_dte = snap.dte
        row.score_liquidity_put = round(_score_liquidity(snap, row.adv_usd_20, cfg) or 0.0, 2)

    # Prefer the live ATM IV as "IV now" once available. The historical
    # ``OPTION_IMPLIED_VOLATILITY`` series that feeds iv_current/iv_rank
    # is a continuous 30-day ATM-forward estimate from IBKR and its
    # trailing value can be stale or a zero placeholder. The fresh ATM
    # snapshot is a real, just-queried contract IV, so it's a better
    # "right-now" number for the card and for the iv/hv ratio.
    if snap.iv is not None and snap.iv >= 0.05:
        row.iv_current = float(snap.iv)
        row.iv_current_source = "live_atm"
        if row.rv20 and row.rv20 > 0:
            row.iv_hv_ratio = round(row.iv_current / row.rv20, 3)

    _compute_option_rr(row, side, cfg)
    row.enriched = True
    _compute_totals(row, cfg)


def _pick_swing_target(
    levels: List[float],
    entry_level: float,
    atr_abs: float,
    *,
    direction: str,
    min_atr: float,
    max_atr: float,
) -> Optional[float]:
    """Pick the furthest realistically-reachable S/R level as a swing target.

    The trivially-close nearest level is a poor target for a 30-45 DTE
    option because the extrinsic premium paid wouldn't be recovered by
    such a small move. We instead look for a level that is:

    * at least ``min_atr * ATR`` away from entry (skip chop),
    * at most ``max_atr * ATR`` away (stay inside a realistic hold horizon),

    and return the *furthest* level within that band (most reward for
    the time premium paid). Returns None when no level qualifies so
    the caller can fall back to a fixed ATR projection.

    Parameters
    ----------
    direction : "down" for a PUT target (levels below entry), "up" for
        a CALL target (levels above entry).
    """
    if not levels or atr_abs <= 0:
        return None
    min_dist = min_atr * atr_abs
    max_dist = max_atr * atr_abs
    in_band: List[float] = []
    for lvl in levels:
        try:
            v = float(lvl)
        except (TypeError, ValueError):
            continue
        if v <= 0:
            continue
        if direction == "down":
            dist = entry_level - v
        else:
            dist = v - entry_level
        if min_dist <= dist <= max_dist:
            in_band.append(v)
    if not in_band:
        return None
    # Furthest within the band = most reward room.
    return min(in_band) if direction == "down" else max(in_band)


def _compute_option_rr(row: "ScanRow", side: str, cfg: ScannerConfig) -> None:
    """Populate the risk/reward trade plan for the enriched option.

    The R/R is framed around the *intended trade structure*, not the
    current spot, and uses a *swing target* rather than the mechanical
    "nearest S/R" level. Anatomy:

    * **Entry** = the trigger level (nearest resistance for a PUT,
      nearest support for a CALL). This is where the trade actually
      activates.
    * **Target** = the furthest S/R level that lies in the band
      ``[cfg.rr_target_min_atr * ATR, cfg.rr_target_max_atr * ATR]``
      from entry, in the correct direction. Falls back to an
      ``cfg.rr_target_fallback_atr`` projection if nothing qualifies
      (e.g. a price sitting on an isolated support with no further
      levels inside the hold horizon).
    * **Stop** = entry ± ``cfg.rr_stop_buffer_atr * ATR``.

    Why a band instead of "nearest S/R"? Buying a 30-45 DTE ATM
    option, you pay mostly for *time*. Exiting at the first support
    (say 0.5% away) would rarely produce enough delta P&L to recover
    the spread plus theta; it's not a real swing target. Requiring the
    target to be at least ~1 ATR away forces the projection to reflect
    the actual trade thesis.

    The option premium at entry is projected linearly from the current
    mid via ``|delta|``. Accurate for modest spot-to-entry distances,
    increasingly conservative on the reward side for calls as the move
    grows (gamma is ignored). All outputs are rounded; when any input
    is missing the R/R fields stay as None.
    """
    price = row.price
    if not price or price <= 0:
        return
    atr_abs = (row.atr_pct or 0.0) * price
    if atr_abs <= 0:
        return

    stop_buffer = cfg.rr_stop_buffer_atr * atr_abs
    fallback = cfg.rr_target_fallback_atr * atr_abs
    max_reach = cfg.rr_target_max_atr * atr_abs

    if side == "call":
        entry_mid = row.opt_call_mid
        delta = row.opt_call_delta if row.opt_call_delta is not None else 0.50
        delta = abs(float(delta)) or 0.50
        if entry_mid is None or entry_mid <= 0:
            return

        sup = row.nearest_support

        # Entry = nearest support (the pullback trigger). If no support
        # below current price, fall back to spot minus half an ATR.
        if sup is not None and sup > 0 and sup <= price:
            entry_level = float(sup)
        else:
            entry_level = price - 0.5 * atr_abs
        # Cap how far the projection can reach from current spot.
        entry_level = max(entry_level, price - max_reach)
        entry_level = max(0.01, entry_level)

        # Target: furthest resistance in the realistic reach band; else
        # a 2-ATR fallback from entry.
        picked = _pick_swing_target(
            row.resistances or ([row.nearest_resistance] if row.nearest_resistance else []),
            entry_level,
            atr_abs,
            direction="up",
            min_atr=cfg.rr_target_min_atr,
            max_atr=cfg.rr_target_max_atr,
        )
        target_level = picked if picked is not None else (entry_level + fallback)
        target_level = min(target_level, entry_level + max_reach)

        stop_level = max(0.01, entry_level - stop_buffer)

        if not (target_level > entry_level > stop_level):
            return

        # Re-project the option mid from current spot to the planned
        # entry level. A call loses value as price pulls back to
        # support, so entry_option < current mid.
        entry_option = max(0.0, entry_mid - delta * (price - entry_level))
        if entry_option < max(0.05, 0.1 * entry_mid):
            entry_option = max(0.05, 0.1 * entry_mid)

        opt_at_target = max(0.0, entry_option + delta * (target_level - entry_level))
        opt_at_stop = max(0.0, entry_option + delta * (stop_level - entry_level))
        reward = opt_at_target - entry_option
        risk = entry_option - opt_at_stop
        if risk <= 0 or reward <= 0:
            return

        rr_value = min(reward / risk, 10.0)

        row.call_entry = round(entry_level, 2)
        row.call_target = round(target_level, 2)
        row.call_stop = round(stop_level, 2)
        row.opt_call_price_at_entry = round(entry_option, 2)
        row.opt_call_price_at_target = round(opt_at_target, 2)
        row.opt_call_price_at_stop = round(opt_at_stop, 2)
        row.call_rr = round(rr_value, 2)

    else:  # put
        entry_mid = row.opt_put_mid
        delta = row.opt_put_delta if row.opt_put_delta is not None else -0.50
        delta = abs(float(delta)) or 0.50
        if entry_mid is None or entry_mid <= 0:
            return

        res = row.nearest_resistance

        # Entry = nearest resistance (the rejection trigger).
        if res is not None and res > 0 and res >= price:
            entry_level = float(res)
        else:
            entry_level = price + 0.5 * atr_abs
        entry_level = min(entry_level, price + max_reach)
        entry_level = max(0.01, entry_level)

        # Target: furthest support in the realistic reach band.
        picked = _pick_swing_target(
            row.supports or ([row.nearest_support] if row.nearest_support else []),
            entry_level,
            atr_abs,
            direction="down",
            min_atr=cfg.rr_target_min_atr,
            max_atr=cfg.rr_target_max_atr,
        )
        target_level = picked if picked is not None else (entry_level - fallback)
        target_level = max(target_level, entry_level - max_reach)
        target_level = max(0.01, target_level)

        stop_level = entry_level + stop_buffer

        if not (stop_level > entry_level > target_level):
            return

        entry_option = max(0.0, entry_mid - delta * (entry_level - price))
        if entry_option < max(0.05, 0.1 * entry_mid):
            entry_option = max(0.05, 0.1 * entry_mid)

        opt_at_target = max(0.0, entry_option + delta * (entry_level - target_level))
        opt_at_stop = max(0.0, entry_option - delta * (stop_level - entry_level))
        reward = opt_at_target - entry_option
        risk = entry_option - opt_at_stop
        if risk <= 0 or reward <= 0:
            return

        rr_value = min(reward / risk, 10.0)

        row.put_entry = round(entry_level, 2)
        row.put_target = round(target_level, 2)
        row.put_stop = round(stop_level, 2)
        row.opt_put_price_at_entry = round(entry_option, 2)
        row.opt_put_price_at_target = round(opt_at_target, 2)
        row.opt_put_price_at_stop = round(opt_at_stop, 2)
        row.put_rr = round(rr_value, 2)


# ---------------------------------------------------------------------------
# Sector relative-strength pass
# ---------------------------------------------------------------------------
def apply_sector_rs_from_bars(
    rows: List[ScanRow],
    sector_bars_by_etf: Dict[str, pd.DataFrame],
    cfg: ScannerConfig,
    *,
    as_of_date: Optional[date] = None,
) -> None:
    """Pure sector-RS gate.

    Computes each sector ETF's N-day return as of ``as_of_date``, ranks
    the 11 ETFs, and tags every row with the corresponding sector-RS
    score. Identical to the live :func:`_apply_sector_rs` but fed from a
    ``dict[etf_ticker -> daily_bars_df]`` instead of from IBKR, so the
    backtester can drive it with cached data.
    """
    sector_returns: Dict[str, float] = {}
    window = max(2, int(cfg.sector_rs_window))

    for etf, bars in sector_bars_by_etf.items():
        if bars is None or bars.empty:
            continue
        b = bars
        if as_of_date is not None:
            b = b.loc[:pd.Timestamp(as_of_date)]
        closes = b["close"].dropna() if "close" in b.columns else None
        if closes is None or len(closes) < window + 1:
            continue
        try:
            ret = float(closes.iloc[-1] / closes.iloc[-(window + 1)] - 1.0)
        except Exception:  # noqa: BLE001
            continue
        sector_returns[etf] = ret

    if not sector_returns:
        return

    ranked = sorted(sector_returns.items(), key=lambda kv: kv[1], reverse=True)
    rank_by_etf: Dict[str, int] = {etf: i + 1 for i, (etf, _) in enumerate(ranked)}
    total = len(ranked)

    for r in rows:
        etf = r.sector_etf
        if not etf or etf not in rank_by_etf:
            r.score_sector_call = None
            r.score_sector_put = None
            continue
        r.sector_return = round(sector_returns[etf], 5)
        r.sector_rank = rank_by_etf[etf]
        r.sector_total = total
        r.score_sector_call = _score_sector(r.sector_rank, total, "call")
        r.score_sector_put = _score_sector(r.sector_rank, total, "put")
        _compute_totals(r, cfg)


async def _apply_sector_rs(
    client: IBKRClient,
    rows: List[ScanRow],
    cfg: ScannerConfig,
    db_cache: Optional[ScannerCache],
    force_refresh: bool,
) -> None:
    """Live wrapper: fetch sector-ETF bars then call ``apply_sector_rs_from_bars``."""
    sector_bars: Dict[str, pd.DataFrame] = {}

    async def _fetch(etf: str) -> None:
        try:
            contract = await client.qualify_stock(etf)
            if contract is None:
                return
            bars = await _load_bars_cached(
                client, contract, etf, db_cache, cfg, force=force_refresh
            )
            if bars is not None and not bars.empty:
                sector_bars[etf] = bars
        except Exception:  # noqa: BLE001
            log.debug("sector RS fetch failed for %s", etf, exc_info=True)

    await asyncio.gather(*(_fetch(s) for s in SECTOR_ETFS))
    apply_sector_rs_from_bars(rows, sector_bars, cfg, as_of_date=None)


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------
async def run_scan(
    symbols: List[str],
    cfg: ScannerConfig,
    progress_cb: ProgressCB = None,
    force_refresh: bool = False,
    db_cache: Optional[ScannerCache] = None,
) -> pd.DataFrame:
    total = len(symbols)
    earnings_cache = EarningsCache.load(cfg.earnings_csv)

    if db_cache is None and cfg.cache_enabled:
        db_cache = ScannerCache(cfg.cache_db_path)

    started_at = datetime.now()

    client = IBKRClient(cfg.ib_host, cfg.ib_port, cfg.ib_client_id, cfg.market_data_type)
    await client.connect()

    done_counter = {"n": 0}
    results: List[Optional[ScanRow]] = []
    sem = asyncio.Semaphore(cfg.max_concurrent_requests)

    async def _emit(sym: str, row: Optional[ScanRow]) -> None:
        done_counter["n"] += 1
        if progress_cb is not None:
            try:
                await progress_cb(
                    sym, done_counter["n"], total, row,
                    {"phase": "analyze"},
                )
            except Exception:  # noqa: BLE001
                log.exception("progress_cb failed for %s", sym)

    async def _wrap(sym: str) -> Optional[ScanRow]:
        row = await analyze_symbol(
            client, sym, cfg, earnings_cache, db_cache, sem, force_refresh=force_refresh
        )
        await _emit(sym, row)
        return row

    try:
        results = await asyncio.gather(*[_wrap(s) for s in symbols])

        rows = [r for r in results if r is not None]

        # --- Sector relative-strength pass ---
        # Fetch N-day returns for the 11 SPDR sector ETFs (cheap: one
        # historical-bars request per sector, typically cached), rank
        # them, then tag every symbol with its sector's rank so the
        # score_sector_* components can be filled before the final
        # ranking for enrichment happens.
        if rows:
            try:
                await _apply_sector_rs(client, rows, cfg, db_cache, force_refresh)
            except Exception:  # noqa: BLE001
                log.exception("sector relative-strength pass failed — scoring without it")

        if cfg.enrich_options and rows:
            # Pre-select the top K per side based on phase-1 scores, then
            # enrich each unique row once with whichever side(s) it needs.
            ranked_calls = sorted(rows, key=lambda r: r.call_score, reverse=True)[: cfg.enrichment_top_k]
            ranked_puts = sorted(rows, key=lambda r: r.put_score, reverse=True)[: cfg.enrichment_top_k]

            call_ids = {id(r) for r in ranked_calls}
            put_ids = {id(r) for r in ranked_puts}

            enrichment_plan: List[ScanRow] = []
            seen: set[int] = set()
            for r in ranked_calls + ranked_puts:
                if id(r) in seen:
                    continue
                seen.add(id(r))
                enrichment_plan.append(r)

            enrich_done = 0
            enrich_total = len(enrichment_plan)
            # Announce the start of Phase 2 so the UI can swap its
            # progress bar over to the enrichment counter before the
            # first (potentially slow) IBKR round-trip finishes.
            if progress_cb is not None:
                try:
                    await progress_cb(
                        enrichment_plan[0].symbol if enrichment_plan else "",
                        done_counter["n"], total, None,
                        {
                            "phase": "enrich",
                            "enrich_done": 0,
                            "enrich_total": enrich_total,
                        },
                    )
                except Exception:  # noqa: BLE001
                    log.exception("progress_cb failed on phase-2 start")

            # Serial — IBKR rejects many concurrent option-chain / market-data
            # requests from the same client.
            for r in enrichment_plan:
                # Kick off chain-wide put/call aggregates IN PARALLEL
                # with the option snapshot. The P/C request goes against
                # the underlying stock ticker (different subscription
                # from the option contracts), so it doesn't contend with
                # the option-chain requests, and its ~1-3s tick wait
                # overlaps with the heavier option enrichment wait.
                pc_task: asyncio.Task | None = None
                try:
                    stock = await client.qualify_stock(r.symbol)
                    if stock is not None:
                        pc_task = asyncio.create_task(
                            client.put_call_aggregates(stock)
                        )
                except Exception:  # noqa: BLE001
                    log.debug("qualify_stock for P/C failed on %s", r.symbol, exc_info=True)

                if id(r) in call_ids:
                    await enrich_row_with_options(
                        client, r, cfg, side="call",
                        db_cache=db_cache, force_refresh=force_refresh,
                    )
                if id(r) in put_ids:
                    await enrich_row_with_options(
                        client, r, cfg, side="put",
                        db_cache=db_cache, force_refresh=force_refresh,
                    )

                if pc_task is not None:
                    try:
                        agg = await pc_task
                        if agg is not None:
                            r.call_option_volume = agg.call_volume
                            r.put_option_volume = agg.put_volume
                            r.call_option_oi = agg.call_oi
                            r.put_option_oi = agg.put_oi
                            r.pc_volume_ratio = agg.pc_volume_ratio
                            r.pc_oi_ratio = agg.pc_oi_ratio
                            # Contrarian scoring gate. Prefer volume
                            # (intraday sentiment) over OI (slow moving
                            # positioning), but fall back to OI when
                            # volume isn't populated (premarket, etc.).
                            pc_for_score = (
                                r.pc_volume_ratio
                                if r.pc_volume_ratio is not None
                                else r.pc_oi_ratio
                            )
                            r.score_pc_call = _score_pc(pc_for_score, "call", cfg)
                            r.score_pc_put = _score_pc(pc_for_score, "put", cfg)
                            _compute_totals(r, cfg)
                    except Exception:  # noqa: BLE001
                        log.debug("put_call_aggregates failed for %s", r.symbol, exc_info=True)

                enrich_done += 1
                if progress_cb is not None:
                    log.info("enriched %s (%d/%d)", r.symbol, enrich_done, enrich_total)
                    await progress_cb(
                        r.symbol, done_counter["n"], total, r,
                        {
                            "phase": "enrich",
                            "enrich_done": enrich_done,
                            "enrich_total": enrich_total,
                        },
                    )

    finally:
        await client.disconnect()

    rows = [r for r in results if r is not None]
    if not rows:
        return pd.DataFrame()

    # Defensive de-dup by symbol; identical ScanRow objects are fine but we
    # never want two rows with the same ticker in the final frame.
    unique: Dict[str, ScanRow] = {}
    for r in rows:
        unique[r.symbol] = r
    df = pd.DataFrame([asdict(r) for r in unique.values()])

    # Log this scan run.
    if db_cache is not None:
        try:
            put_df = filter_put_candidates(df, cfg) if not df.empty else pd.DataFrame()
            call_df = filter_call_candidates(df, cfg) if not df.empty else pd.DataFrame()
            put_top = put_df["symbol"].tolist() if not put_df.empty else []
            call_top = call_df["symbol"].tolist() if not call_df.empty else []
            scan_run_id = db_cache.log_scan_run(
                started_at=started_at,
                finished_at=datetime.now(),
                mode=cfg.scan_mode,
                symbols_n=len(symbols),
                put_top=put_top[: cfg.top_n],
                call_top=call_top[: cfg.top_n],
            )

            # Push top-N to the intraday trigger engine's watchlist, tagged
            # with the fresh scan_run_id so downstream consumers can tell
            # "same setup refreshed" apart from "materially new setup".
            if cfg.auto_push_to_watchlist:
                _push_watchlist(db_cache, cfg, put_df, call_df, scan_run_id=scan_run_id)
        except Exception:  # noqa: BLE001
            log.exception("failed to log scan run / push watchlist")

    return df


def _resolve_trigger_kind_and_level(
    r: pd.Series,
    side: str,
) -> Dict[str, Any]:
    """Decide what *kind* of intraday trigger applies to a scan row, and at
    which level the trigger engine should wait.

    Precedence (most specific wins):
        1. ``breakout`` — today's daily close has already cleared the prior
           N-day high/low. The intraday plan is "retest & hold" at that
           break level, not a pullback to S/R.
        2. ``squeeze`` — Bollinger bandwidth is in the bottom tier. The
           intraday plan is "band break on volume". Level = outer band on
           the side being watched; ``level_alt`` is the opposite band so
           the engine can detect a false break the other way.
        3. ``pullback`` — classic tag-and-reclaim of nearest S/R. Default.

    IMPORTANT: this precedence MUST match ``_profile_for_side`` in this
    same module, which picks the scoring weight profile. If the two
    ever disagree the UI will show inconsistent "kind" vs "profile"
    labels on the same card.

    Returns a dict with keys: ``kind``, ``level``, ``level_alt``.
    ``level`` is None if no appropriate level is available (in which case
    the caller should fall back to ``nearest_support/nearest_resistance``).
    """
    def _f(key: str) -> Optional[float]:
        v = r.get(key)
        return float(v) if v is not None and pd.notna(v) else None

    mode = (r.get("mode_call") if side == "call" else r.get("mode_put")) or "pullback"
    broke = bool(r.get("breakout_up") if side == "call" else r.get("breakout_down"))

    # 1) Breakout continuation — requires both the scorer to have tagged
    # the row AND today's close to have actually cleared the level.
    if mode == "breakout" and broke:
        level = _f("breakout_recent_high" if side == "call" else "breakout_recent_low")
        if level is not None:
            return {"kind": "breakout", "level": level, "level_alt": None}

    # 2) Squeeze — directionless compression; we arm both sides with the
    # corresponding outer band as the trigger level.
    if bool(r.get("bb_squeezed")):
        upper = _f("bb_upper")
        lower = _f("bb_lower")
        if upper is not None and lower is not None:
            if side == "call":
                return {"kind": "squeeze", "level": upper, "level_alt": lower}
            return {"kind": "squeeze", "level": lower, "level_alt": upper}

    # 3) Fallback: pullback on nearest S/R.
    level = _f("nearest_support" if side == "call" else "nearest_resistance")
    return {"kind": "pullback", "level": level, "level_alt": None}


def _push_watchlist(
    db_cache: "ScannerCache",
    cfg: ScannerConfig,
    put_df: pd.DataFrame,
    call_df: pd.DataFrame,
    scan_run_id: Optional[int] = None,
) -> None:
    """Upsert the top-N scan candidates into the watchlist table consumed by
    the intraday trigger engine. ``scan_run_id`` lets the engine version
    each watchlist entry — if a row's id changes but the underlying
    trigger level is identical, the engine treats it as a refresh (state
    preserved); if the level differs, it's a materially-new setup and
    state resets."""
    rows: List[Dict[str, Any]] = []
    primary_col = f"iv_rank_{cfg.primary_iv_lookback_weeks}w"

    def _row(frame: pd.DataFrame, side: str) -> None:
        if frame is None or frame.empty:
            return
        for _, r in frame.head(cfg.watchlist_top_n).iterrows():
            trig = _resolve_trigger_kind_and_level(r, side)
            # Quality re-check data (sector RS + P/C). Carried in meta so
            # the trigger engine can block a fire when these have moved
            # unfavorably since the scan; we don't need a schema change
            # for that.
            sector_rank = int(r["sector_rank"]) if pd.notna(r.get("sector_rank")) else None
            sector_total = int(r["sector_total"]) if pd.notna(r.get("sector_total")) else None
            pc_vol = float(r["pc_volume_ratio"]) if pd.notna(r.get("pc_volume_ratio")) else None
            bb_pctl = float(r["bb_bandwidth_pctl"]) if pd.notna(r.get("bb_bandwidth_pctl")) else None
            # ATR value in price units (not %) — useful for breakout/squeeze
            # retest bands when no live 5m ATR is available yet.
            atr_pct = float(r["atr_pct"]) if pd.notna(r.get("atr_pct")) else None
            price = float(r["price"]) if pd.notna(r["price"]) else None
            atr_abs = (atr_pct * price) if (atr_pct and price) else None

            rows.append({
                "symbol": r["symbol"],
                "side": side,
                "price": price,
                "rsi": float(r["rsi"]) if pd.notna(r.get("rsi")) else None,
                "atr_pct": atr_pct,
                "trend_label": r.get("trend_label"),
                "nearest_support": float(r["nearest_support"]) if pd.notna(r.get("nearest_support")) else None,
                "nearest_resistance": float(r["nearest_resistance"]) if pd.notna(r.get("nearest_resistance")) else None,
                "score": float(r["call_score" if side == "call" else "put_score"]) if pd.notna(r.get("call_score" if side == "call" else "put_score")) else None,
                "iv_rank_primary": float(r[primary_col]) if primary_col in r and pd.notna(r[primary_col]) else None,
                "days_to_earnings": int(r["days_to_earnings"]) if pd.notna(r.get("days_to_earnings")) else None,
                "meta": {
                    "scan_mode": cfg.scan_mode,
                    "primary_iv_lookback_weeks": cfg.primary_iv_lookback_weeks,
                    # Kind + levels — the heart of the per-strategy trigger
                    # routing. Consumed by TriggerEngine.watchlist_refresh.
                    "kind": trig["kind"],
                    "level": trig["level"],
                    "level_alt": trig["level_alt"],
                    "atr_abs_daily": atr_abs,
                    # Quality gates (re-check at fire time).
                    "sector_etf": r.get("sector_etf"),
                    "sector_rank": sector_rank,
                    "sector_total": sector_total,
                    "pc_volume_ratio": pc_vol,
                    "pc_oi_ratio": float(r["pc_oi_ratio"]) if pd.notna(r.get("pc_oi_ratio")) else None,
                    "bb_pctl": bb_pctl,
                    # Reference values for the UI so it can say
                    # "breakout ref 98.50" or "band upper 103.20".
                    "breakout_recent_high": float(r["breakout_recent_high"]) if pd.notna(r.get("breakout_recent_high")) else None,
                    "breakout_recent_low": float(r["breakout_recent_low"]) if pd.notna(r.get("breakout_recent_low")) else None,
                    "bb_upper": float(r["bb_upper"]) if pd.notna(r.get("bb_upper")) else None,
                    "bb_lower": float(r["bb_lower"]) if pd.notna(r.get("bb_lower")) else None,
                },
            })

    _row(call_df, "call")
    _row(put_df, "put")

    if rows:
        # Merge-aware replacement: preserve trigger state when the same
        # (symbol, side) reappears and its S/R level is essentially the
        # same. See ScannerCache.watchlist_refresh for the policy.
        summary = db_cache.watchlist_refresh(rows, scan_run_id=scan_run_id)
        log.info(
            "watchlist refreshed: total=%d preserved=%d reset=%d removed=%d (scan_run_id=%s)",
            summary.get("total", 0),
            summary.get("preserved", 0),
            summary.get("reset", 0),
            summary.get("removed", 0),
            scan_run_id,
        )


# ---------------------------------------------------------------------------
# Filtering
# ---------------------------------------------------------------------------
def _rsi_mask_for_side(df: pd.DataFrame, side: str, cfg: ScannerConfig) -> pd.Series:
    r = df["rsi"]
    if cfg.scan_mode == "extreme":
        if side == "put":
            return r.notna() & (r >= cfg.overbought_rsi)
        return r.notna() & (r <= cfg.oversold_rsi)
    if side == "put":
        return r.notna() & (r >= cfg.put_rsi_min) & (r <= cfg.put_rsi_max)
    return r.notna() & (r >= cfg.call_rsi_min) & (r <= cfg.call_rsi_max)


def _primary_gate_mask(df: pd.DataFrame, side: str, cfg: ScannerConfig) -> pd.Series:
    """Apply all non-option-liquidity filters (RSI/trend/ATR/ADV/IV/earnings)."""
    mask = _rsi_mask_for_side(df, side, cfg)
    if cfg.scan_mode == "pullback":
        wanted = "down" if side == "put" else "up"
        mask &= df["trend_label"].eq(wanted)
    if "atr_pct" in df.columns:
        mask &= df["atr_pct"].fillna(0) >= cfg.min_atr_pct
    if "adv_usd_20" in df.columns:
        mask &= df["adv_usd_20"].fillna(0) >= cfg.min_adv_usd
    primary_col = f"iv_rank_{cfg.primary_iv_lookback_weeks}w"
    if primary_col in df.columns:
        mask &= df[primary_col].isna() | (df[primary_col] <= cfg.max_iv_rank_for_buying)
    if "days_to_earnings" in df.columns:
        de = df["days_to_earnings"]
        mask &= de.isna() | (de < 0) | (de > cfg.earnings_cooldown_days)
    return mask


def _liquidity_reject_flags(f: pd.DataFrame, side: str, cfg: ScannerConfig) -> Dict[str, pd.Series]:
    """Per-row boolean masks for each specific liquidity rejection reason.

    Returns a dict with keys 'spread', 'oi', 'volume' — each a boolean
    Series aligned with ``f``. Only rows where the relevant field has
    been populated (Phase 2 ran) can trip a reject.
    """
    spread_col = f"opt_{side}_spread_pct"
    oi_col = f"opt_{side}_oi"
    vol_col = f"opt_{side}_volume"
    return {
        "spread": f[spread_col].notna() & (f[spread_col] > cfg.max_option_spread_pct),
        "oi":     f[oi_col].notna() & (f[oi_col] < cfg.min_option_open_interest),
        "volume": f[vol_col].notna() & (f[vol_col] < cfg.min_option_volume),
    }


def _filter_candidates(
    df: pd.DataFrame,
    side: str,
    cfg: ScannerConfig,
    *,
    bt_cfg: Optional["BacktestConfig"] = None,
    top_n: Optional[int] = None,
) -> pd.DataFrame:
    """Return rows that would display as passing candidates in the UI.

    When ``cfg.enrich_options`` is True and ``bt_cfg`` is None (live
    mode) the function additionally requires that Phase 2 enrichment
    has *already happened* for this side and passes all liquidity
    floors. Rows excluded for liquidity are surfaced separately via
    :func:`liquidity_rejects`.

    In backtest mode (``bt_cfg`` provided) the option-chain gate is
    skipped entirely — we only keep stock-level filters (RSI band,
    trend, ATR %, ADV, IV rank, earnings-cooldown).
    """
    if df.empty:
        return df
    mask = _primary_gate_mask(df, side, cfg)
    f = df[mask].copy()
    # Live-mode options liquidity gate — skipped whenever we're in
    # backtest mode regardless of ``cfg.enrich_options``.
    if bt_cfg is None and cfg.enrich_options:
        mid_col = f"opt_{side}_mid"
        if mid_col in f.columns:
            f = f[f[mid_col].notna() & (f[mid_col] > 0)]
        flags = _liquidity_reject_flags(f, side, cfg)
        f = f[~(flags["spread"] | flags["oi"] | flags["volume"])]
    score_col = f"{side}_score"
    n = int(top_n if top_n is not None else cfg.top_n)
    return f.sort_values(score_col, ascending=False).head(n)


def filter_put_candidates(
    df: pd.DataFrame,
    cfg: ScannerConfig,
    *,
    bt_cfg: Optional["BacktestConfig"] = None,
    top_n: Optional[int] = None,
) -> pd.DataFrame:
    return _filter_candidates(df, "put", cfg, bt_cfg=bt_cfg, top_n=top_n)


def filter_call_candidates(
    df: pd.DataFrame,
    cfg: ScannerConfig,
    *,
    bt_cfg: Optional["BacktestConfig"] = None,
    top_n: Optional[int] = None,
) -> pd.DataFrame:
    return _filter_candidates(df, "call", cfg, bt_cfg=bt_cfg, top_n=top_n)


def liquidity_rejects(df: pd.DataFrame, cfg: ScannerConfig, side: str) -> pd.DataFrame:
    """Return rows that cleared every primary gate AND completed Phase 2
    enrichment but got rejected for option liquidity.

    Each returned row gets an added ``reject_reason`` column naming the
    worst failure (spread / oi / volume, in that order of precedence)
    so the UI can show *why* the candidate isn't in the main list.
    """
    if df.empty or not cfg.enrich_options:
        return pd.DataFrame()
    mask = _primary_gate_mask(df, side, cfg)
    f = df[mask].copy()
    mid_col = f"opt_{side}_mid"
    if mid_col in f.columns:
        f = f[f[mid_col].notna() & (f[mid_col] > 0)]
    if f.empty:
        return f
    flags = _liquidity_reject_flags(f, side, cfg)
    rejected_mask = flags["spread"] | flags["oi"] | flags["volume"]
    rejected = f[rejected_mask].copy()
    if rejected.empty:
        return rejected

    # Precedence: spread > oi > volume (spread is the most common deal-breaker).
    reasons: List[str] = []
    for idx in rejected.index:
        if flags["spread"].get(idx, False):
            reasons.append("spread")
        elif flags["oi"].get(idx, False):
            reasons.append("oi")
        elif flags["volume"].get(idx, False):
            reasons.append("volume")
        else:
            reasons.append("other")
    rejected["reject_reason"] = reasons
    score_col = f"{side}_score"
    return rejected.sort_values(score_col, ascending=False)
