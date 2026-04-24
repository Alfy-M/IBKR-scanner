"""Technical indicators: RSI, ATR, SMA/trend, realized vol, ADV,
and pivot-based support / resistance."""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np
import pandas as pd


# ---------------------------------------------------------------------------
# SMA + slope
# ---------------------------------------------------------------------------
def sma(series: pd.Series, period: int) -> pd.Series:
    return series.rolling(period, min_periods=period).mean()


def pct_slope(series: pd.Series, window: int) -> float:
    """Return the average per-bar % change of the series over the last N bars.

    Positive => rising, negative => falling. NaN-safe.
    """
    s = series.dropna()
    if len(s) < window + 1:
        return float("nan")
    tail = s.iloc[-(window + 1):]
    pct = tail.pct_change().dropna()
    if pct.empty:
        return float("nan")
    return float(pct.mean())


@dataclass
class TrendRegime:
    label: str                  # "up" | "down" | "flat"
    price_vs_sma_pct: Optional[float]   # (price - sma) / sma
    sma_slope: Optional[float]          # avg per-bar pct change of SMA
    sma_value: Optional[float]
    score_call: float           # 0..1, fitness as a CALL setup
    score_put: float            # 0..1, fitness as a PUT setup


def trend_regime(
    closes: pd.Series,
    sma_period: int = 50,
    slope_window: int = 10,
    min_slope_pct: float = 0.0003,
) -> TrendRegime:
    """Classify current regime and produce directional fitness scores.

    A stock is CALL-friendly when price > SMA and SMA is rising;
    PUT-friendly when price < SMA and SMA is falling.

    Scores are soft, so a mildly rising trend still gets partial credit,
    and a trend that has plateaued gets low credit on both sides.
    """
    sma_series = sma(closes, sma_period)
    sma_val = float(sma_series.iloc[-1]) if not np.isnan(sma_series.iloc[-1]) else None
    price = float(closes.iloc[-1])
    slope = pct_slope(sma_series, slope_window)

    if sma_val is None or np.isnan(slope):
        return TrendRegime("flat", None, None, None, 0.0, 0.0)

    price_vs = (price - sma_val) / sma_val

    # Normalize: slope / min_slope gives a 0..inf magnitude.
    slope_mag = slope / max(min_slope_pct, 1e-9)
    # Saturate at ~3x threshold so extreme slopes don't explode the score.
    slope_sat = max(-3.0, min(3.0, slope_mag)) / 3.0  # in [-1, 1]

    # Price-vs-SMA soft scaler (saturates at +/- 15 %).
    price_sat = max(-1.0, min(1.0, price_vs / 0.15))

    # CALL fitness: want price ABOVE sma AND sma RISING.
    call_fit = max(0.0, (price_sat + slope_sat) / 2.0)
    # PUT fitness: want price BELOW sma AND sma FALLING.
    put_fit = max(0.0, -(price_sat + slope_sat) / 2.0)

    if price_vs > 0 and slope > min_slope_pct:
        label = "up"
    elif price_vs < 0 and slope < -min_slope_pct:
        label = "down"
    else:
        label = "flat"

    return TrendRegime(
        label=label,
        price_vs_sma_pct=price_vs,
        sma_slope=slope,
        sma_value=sma_val,
        score_call=float(call_fit),
        score_put=float(put_fit),
    )


# ---------------------------------------------------------------------------
# Realized vol (annualised) & ADV
# ---------------------------------------------------------------------------
def realized_vol(closes: pd.Series, window: int = 20) -> Optional[float]:
    """Annualised stdev of daily log returns over the last ``window`` bars."""
    s = closes.dropna()
    if len(s) < window + 1:
        return None
    rets = np.log(s / s.shift(1)).dropna()
    if len(rets) < window:
        return None
    sd = float(rets.iloc[-window:].std(ddof=1))
    return sd * (252 ** 0.5)


def average_dollar_volume(df: pd.DataFrame, window: int = 20) -> Optional[float]:
    """Average 20-day dollar volume (volume * close)."""
    if df.empty or "volume" not in df.columns or "close" not in df.columns:
        return None
    dv = (df["volume"].astype(float) * df["close"].astype(float)).dropna()
    if len(dv) < max(5, window // 2):
        return None
    return float(dv.iloc[-window:].mean())


# ---------------------------------------------------------------------------
# RSI (Wilder smoothing)
# ---------------------------------------------------------------------------
def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    """Wilder's RSI, returns a pd.Series same-indexed as input."""
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)

    # Wilder smoothing = EMA with alpha = 1/period
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()

    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    out = 100.0 - (100.0 / (1.0 + rs))
    # When avg_loss == 0 and avg_gain > 0 -> RSI = 100
    out = out.where(~((avg_loss == 0) & (avg_gain > 0)), 100.0)
    out = out.where(~((avg_loss == 0) & (avg_gain == 0)), 50.0)
    return out


# ---------------------------------------------------------------------------
# ATR
# ---------------------------------------------------------------------------
def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Average True Range. df must contain high, low, close columns."""
    high = df["high"]
    low = df["low"]
    close = df["close"]
    prev_close = close.shift(1)

    tr = pd.concat(
        [
            (high - low).abs(),
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


# ---------------------------------------------------------------------------
# Support / Resistance via pivot points
# ---------------------------------------------------------------------------
@dataclass
class SRLevels:
    supports: List[float]           # sorted ascending
    resistances: List[float]        # sorted ascending
    nearest_support: Optional[float]
    nearest_resistance: Optional[float]
    dist_to_support_pct: Optional[float]       # (price - support) / price
    dist_to_resistance_pct: Optional[float]    # (resistance - price) / price


def _find_pivots(values: np.ndarray, left: int, right: int, mode: str) -> List[int]:
    """Return indices where values[i] is the strict max/min within +/- window."""
    out: List[int] = []
    n = len(values)
    for i in range(left, n - right):
        window = values[i - left : i + right + 1]
        v = values[i]
        if mode == "high":
            if v == window.max() and (window == v).sum() == 1:
                out.append(i)
        else:
            if v == window.min() and (window == v).sum() == 1:
                out.append(i)
    return out


def _cluster_levels(levels: List[float], tol_pct: float) -> List[float]:
    """Merge levels that are within tol_pct of each other (simple 1-pass cluster)."""
    if not levels:
        return []
    levels_sorted = sorted(levels)
    clusters: List[List[float]] = [[levels_sorted[0]]]
    for lvl in levels_sorted[1:]:
        ref = clusters[-1][-1]
        if abs(lvl - ref) / max(ref, 1e-9) <= tol_pct:
            clusters[-1].append(lvl)
        else:
            clusters.append([lvl])
    # Represent each cluster by its mean weighted by number of hits.
    return [float(np.mean(c)) for c in clusters]


@dataclass
class BollingerSqueeze:
    """Current Bollinger-Band state and its history percentile.

    `bandwidth` is the width of BB(period, std) as a fraction of the middle
    band (volatility-normalized). `bandwidth_pctl` is the percentile of
    that current value within the last ``lookback`` daily observations.
    A low percentile (≤ 15%) means the stock is in a "squeeze" — a
    volatility compression that historically precedes directional moves
    when released.
    """
    bandwidth: Optional[float]
    bandwidth_pctl: Optional[float]  # 0..100 (low = squeezed)
    upper: Optional[float]
    lower: Optional[float]
    middle: Optional[float]
    is_squeezed: bool


def bollinger_squeeze(
    closes: pd.Series,
    period: int = 20,
    stddev: float = 2.0,
    lookback: int = 120,
    squeeze_pctl: float = 15.0,
) -> BollingerSqueeze:
    """Compute Bollinger bands and locate current bandwidth in its history."""
    s = closes.dropna()
    if len(s) < max(period + 5, 30):
        return BollingerSqueeze(None, None, None, None, None, False)

    mid = s.rolling(period, min_periods=period).mean()
    std = s.rolling(period, min_periods=period).std(ddof=0)
    upper = mid + stddev * std
    lower = mid - stddev * std
    bandwidth = (upper - lower) / mid.replace(0.0, np.nan)
    bw = bandwidth.dropna()
    if bw.empty:
        return BollingerSqueeze(None, None, None, None, None, False)

    current = float(bw.iloc[-1])
    hist = bw.iloc[-lookback:] if len(bw) > lookback else bw
    # Percentile of the current bandwidth within the lookback window.
    pctl = float((hist <= current).sum()) / float(len(hist)) * 100.0

    return BollingerSqueeze(
        bandwidth=round(current, 5),
        bandwidth_pctl=round(pctl, 2),
        upper=float(upper.iloc[-1]) if not np.isnan(upper.iloc[-1]) else None,
        lower=float(lower.iloc[-1]) if not np.isnan(lower.iloc[-1]) else None,
        middle=float(mid.iloc[-1]) if not np.isnan(mid.iloc[-1]) else None,
        is_squeezed=pctl <= squeeze_pctl,
    )


# ---------------------------------------------------------------------------
# Breakout continuation detector
# ---------------------------------------------------------------------------
@dataclass
class BreakoutSignal:
    """Has price just cleared a recent swing high / low with volume?

    `up` is True when today's close is above the prior ``lookback``-day
    high (excluding today); `down` mirrors on the low side. We report the
    relative strength of the break (``break_pct``, signed, % above/below
    the reference extreme) and today's volume vs. the 20-day average so
    the scorer can reward breakouts that happen on expansion rather than
    drift.
    """
    up: bool
    down: bool
    recent_high: Optional[float]
    recent_low: Optional[float]
    break_pct_up: Optional[float]   # (close - recent_high) / recent_high  (can be negative)
    break_pct_down: Optional[float] # (recent_low - close) / recent_low
    volume_ratio: Optional[float]   # today's vol / 20-day avg vol


def breakout_signals(df: pd.DataFrame, lookback: int = 20) -> BreakoutSignal:
    """Identify a fresh breakout above resistance or breakdown below support."""
    if df.empty or "close" not in df.columns or "high" not in df.columns or "low" not in df.columns:
        return BreakoutSignal(False, False, None, None, None, None, None)
    if len(df) < lookback + 2:
        return BreakoutSignal(False, False, None, None, None, None, None)

    # Exclude the last bar from the rolling max/min — we want "the close
    # CLEARED the prior high", not "close is its own high".
    prior = df.iloc[:-1].tail(lookback)
    recent_high = float(prior["high"].max())
    recent_low = float(prior["low"].min())
    last_close = float(df["close"].iloc[-1])

    break_up = last_close > recent_high
    break_dn = last_close < recent_low

    break_pct_up = (last_close - recent_high) / recent_high if recent_high > 0 else None
    break_pct_dn = (recent_low - last_close) / recent_low if recent_low > 0 else None

    vol_ratio: Optional[float] = None
    if "volume" in df.columns and len(df) >= 20:
        avg20 = float(df["volume"].iloc[-21:-1].astype(float).mean())
        today_vol = float(df["volume"].iloc[-1])
        if avg20 > 0:
            vol_ratio = today_vol / avg20

    return BreakoutSignal(
        up=break_up,
        down=break_dn,
        recent_high=round(recent_high, 4),
        recent_low=round(recent_low, 4),
        break_pct_up=round(break_pct_up, 5) if break_pct_up is not None else None,
        break_pct_down=round(break_pct_dn, 5) if break_pct_dn is not None else None,
        volume_ratio=round(vol_ratio, 3) if vol_ratio is not None else None,
    )


def support_resistance(
    df: pd.DataFrame,
    price: float,
    pivot_window: int = 5,
    cluster_tol_pct: float = 0.01,
    max_levels_per_side: int = 5,
) -> SRLevels:
    """
    Detect S/R by locating swing highs and swing lows on daily bars
    (requires 'high' and 'low' columns) and clustering nearby levels.

    `price` is the current reference price; levels above -> resistance,
    levels below -> support.
    """
    if df.empty or "high" not in df.columns or "low" not in df.columns:
        return SRLevels([], [], None, None, None, None)

    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)

    high_pivots = [highs[i] for i in _find_pivots(highs, pivot_window, pivot_window, "high")]
    low_pivots = [lows[i] for i in _find_pivots(lows, pivot_window, pivot_window, "low")]

    clustered_highs = _cluster_levels(high_pivots, cluster_tol_pct)
    clustered_lows = _cluster_levels(low_pivots, cluster_tol_pct)

    # All pivots may land on either side of current price.
    all_levels = sorted(set(clustered_highs + clustered_lows))

    resistances = sorted([lvl for lvl in all_levels if lvl > price])
    supports = sorted([lvl for lvl in all_levels if lvl < price])

    # Keep the closest N on each side (strongest locally relevant).
    resistances_trim = resistances[:max_levels_per_side]
    supports_trim = supports[-max_levels_per_side:]

    nearest_res = resistances_trim[0] if resistances_trim else None
    nearest_sup = supports_trim[-1] if supports_trim else None

    dist_to_sup = (price - nearest_sup) / price if nearest_sup else None
    dist_to_res = (nearest_res - price) / price if nearest_res else None

    return SRLevels(
        supports=supports_trim,
        resistances=resistances_trim,
        nearest_support=nearest_sup,
        nearest_resistance=nearest_res,
        dist_to_support_pct=dist_to_sup,
        dist_to_resistance_pct=dist_to_res,
    )
