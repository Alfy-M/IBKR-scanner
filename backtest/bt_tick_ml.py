"""Tick-level ML research/backtest for the SPY scalper.

This module is intentionally research-first. It builds labels from the
exact future quote tick sequence, trains only with time-based walk-forward
splits, and writes simulated trades to ``backtest_trades`` with
``kind='scalper_ml'``.

The model predicts three classes:

* ``LONG_WIN``  -> long target touched before long stop
* ``SHORT_WIN`` -> short target touched before short stop
* ``NO_TRADE``  -> neither side wins within the hold window

CLI
---
.. code-block:: shell

    python -m backtest.bt_tick_ml --symbol SPY --start 2026-04-01 --end 2026-04-24
    python -m backtest.bt_tick_ml --target-cents 0.30 --stop-cents 0.15 --hold 90
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import asdict, dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cache import ScannerCache  # noqa: E402
from config import ScannerConfig  # noqa: E402

log = logging.getLogger("bt_tick_ml")

try:
    ET = ZoneInfo("America/New_York") if ZoneInfo is not None else None
except Exception:  # pragma: no cover
    ET = None
RTH_OPEN = dtime(9, 30)
RTH_CLOSE = dtime(16, 0)

LABEL_NO_TRADE = "NO_TRADE"
LABEL_LONG = "LONG_WIN"
LABEL_SHORT = "SHORT_WIN"
FEATURE_EXCLUDE = {
    "label", "entry_price", "entry_ts", "long_exit_ts", "short_exit_ts",
    "long_exit_price", "short_exit_price", "long_exit_reason",
    "short_exit_reason", "session_date",
}


@dataclass
class TickMLParams:
    target_cents: float = 0.25
    stop_cents: float = 0.12
    max_hold_seconds: int = 90
    min_probability_threshold: float = 0.62
    min_probability_edge: float = 0.08
    max_spread: float = 0.03
    decision_interval_seconds: int = 5
    cooldown_seconds: int = 30
    train_days: int = 10
    test_days: int = 1
    skip_first_n_minutes: int = 5
    skip_last_n_minutes: int = 5
    slippage_cents: float = 0.01
    commission_usd: float = 0.0


@dataclass
class TickMLData:
    rows: pd.DataFrame
    quote_ticks: pd.DataFrame


def params_from_config(cfg: ScannerConfig) -> TickMLParams:
    return TickMLParams(
        target_cents=cfg.scalper_tick_ml_target_cents,
        stop_cents=cfg.scalper_tick_ml_stop_cents,
        max_hold_seconds=cfg.scalper_tick_ml_max_hold_seconds,
        min_probability_threshold=cfg.scalper_tick_ml_min_probability_threshold,
        min_probability_edge=cfg.scalper_tick_ml_min_probability_edge,
        max_spread=cfg.scalper_tick_ml_max_spread,
        decision_interval_seconds=cfg.scalper_tick_ml_decision_interval_seconds,
        cooldown_seconds=cfg.scalper_tick_ml_cooldown_seconds,
        train_days=cfg.scalper_tick_ml_train_days,
        test_days=cfg.scalper_tick_ml_test_days,
        skip_first_n_minutes=cfg.scalper_tick_ml_skip_first_n_minutes,
        skip_last_n_minutes=cfg.scalper_tick_ml_skip_last_n_minutes,
    )


def _load_model_class():
    try:
        from sklearn.ensemble import HistGradientBoostingClassifier
    except ImportError as e:  # pragma: no cover - depends on local env
        raise RuntimeError(
            "scikit-learn is required for TickMLReplay. Install dependencies "
            "after pulling requirements.txt, then rerun this command."
        ) from e
    return HistGradientBoostingClassifier


def _date_bounds(start: date, end: date) -> Tuple[datetime, datetime]:
    start_dt = datetime.combine(start, dtime(0, 0), tzinfo=timezone.utc)
    end_dt = datetime.combine(end + timedelta(days=1), dtime(0, 0), tzinfo=timezone.utc)
    return start_dt, end_dt


def _et_session(idx: pd.DatetimeIndex) -> pd.Series:
    if ET is None:
        return pd.Series(idx.date, index=idx)
    return pd.Series(idx.tz_convert(ET).date, index=idx)


def _rth_mask(idx: pd.DatetimeIndex, params: TickMLParams) -> np.ndarray:
    if ET is None:
        local = idx
    else:
        local = idx.tz_convert(ET)
    mins = local.hour * 60 + local.minute + local.second / 60.0
    open_m = 9 * 60 + 30 + max(0, params.skip_first_n_minutes)
    close_m = 16 * 60 - max(0, params.skip_last_n_minutes)
    weekdays = local.dayofweek < 5
    return np.asarray((mins >= open_m) & (mins < close_m) & weekdays)


def _rolling_z(s: pd.Series, window: int) -> pd.Series:
    mean = s.rolling(window, min_periods=max(3, window // 3)).mean()
    std = s.rolling(window, min_periods=max(3, window // 3)).std()
    return (s - mean) / std.replace(0, np.nan)


def _prepare_quotes(cache: ScannerCache, symbol: str, start: datetime, end: datetime) -> pd.DataFrame:
    frames: List[pd.DataFrame] = []
    bidask = cache.ticks_get(symbol, "bidask", start=start, end=end)
    if not bidask.empty:
        ba = bidask.copy()
        if "price" in ba.columns:
            ba["mid"] = ba["price"]
        else:
            ba["mid"] = (ba["bid"] + ba["ask"]) / 2.0
        ba["spread"] = ba["ask"] - ba["bid"]
        frames.append(ba[["mid", "bid", "ask", "spread", "bid_size", "ask_size"]])
    midpoint = cache.ticks_get(symbol, "midpoint", start=start, end=end)
    if not midpoint.empty:
        mp = midpoint.rename(columns={"price": "mid"})
        for col in ("bid", "ask", "spread", "bid_size", "ask_size"):
            mp[col] = np.nan
        frames.append(mp[["mid", "bid", "ask", "spread", "bid_size", "ask_size"]])
    if not frames:
        return pd.DataFrame()
    quotes = pd.concat(frames).sort_index()
    quotes = quotes.groupby(level=0).last().sort_index()
    quotes["mid"] = quotes["mid"].ffill()
    quotes[["bid", "ask", "spread", "bid_size", "ask_size"]] = (
        quotes[["bid", "ask", "spread", "bid_size", "ask_size"]].ffill()
    )
    return quotes.dropna(subset=["mid"])


def _quote_1s(quotes: pd.DataFrame) -> pd.DataFrame:
    q = quotes.resample("1s").last().ffill()
    return q.dropna(subset=["mid"])


def _trade_features(
    quote_1s: pd.DataFrame,
    trades: pd.DataFrame,
) -> pd.DataFrame:
    idx = quote_1s.index
    out = pd.DataFrame(index=idx)
    if trades.empty:
        for w in (1, 3, 5, 10, 30):
            out[f"tick_count_{w}s"] = 0.0
            out[f"trade_volume_{w}s"] = 0.0
        out["cvd_10s"] = 0.0
        out["cvd_30s"] = 0.0
        out["time_since_large_trade_s"] = 9999.0
        out["vwap_dist"] = np.nan
        return out

    tr = trades[[c for c in ("price", "size") if c in trades.columns]].copy()
    tr["size"] = pd.to_numeric(tr.get("size"), errors="coerce").fillna(0.0)
    tr["price"] = pd.to_numeric(tr.get("price"), errors="coerce")
    count_1s = tr["price"].resample("1s").count().reindex(idx).fillna(0.0)
    vol_1s = tr["size"].resample("1s").sum().reindex(idx).fillna(0.0)
    for w in (1, 3, 5, 10, 30):
        out[f"tick_count_{w}s"] = count_1s.rolling(w, min_periods=1).sum()
        out[f"trade_volume_{w}s"] = vol_1s.rolling(w, min_periods=1).sum()
    out["volume_accel_5v30"] = (
        out["trade_volume_5s"] / out["trade_volume_30s"].replace(0, np.nan)
    )

    quote_reset = quote_1s[["bid", "ask"]].reset_index(names="ts")
    tr_reset = tr.reset_index(names="ts")
    signed = pd.merge_asof(
        tr_reset.sort_values("ts"),
        quote_reset.sort_values("ts"),
        on="ts",
        direction="backward",
    )
    sign = np.where(
        signed["price"] >= signed["ask"], 1.0,
        np.where(signed["price"] <= signed["bid"], -1.0, 0.0),
    )
    signed["signed_volume"] = sign * signed["size"].fillna(0.0)
    cvd_1s = (
        signed.set_index("ts")["signed_volume"]
        .resample("1s").sum().reindex(idx).fillna(0.0)
    )
    out["cvd_10s"] = cvd_1s.rolling(10, min_periods=1).sum()
    out["cvd_30s"] = cvd_1s.rolling(30, min_periods=1).sum()

    large = tr[tr["size"] >= 1000]
    if large.empty:
        out["time_since_large_trade_s"] = 9999.0
    else:
        marker = pd.Series(pd.NaT, index=idx, dtype="datetime64[ns, UTC]")
        large_sec = pd.Series(large.index, index=large.index).resample("1s").last()
        marker.loc[marker.index.intersection(large_sec.index)] = large_sec.dropna()
        last_large = marker.ffill()
        out["time_since_large_trade_s"] = (
            (idx.to_series(index=idx) - last_large).dt.total_seconds()
        ).fillna(9999.0)

    tr["pv"] = tr["price"] * tr["size"]
    session = _et_session(tr.index)
    cum_pv = tr["pv"].groupby(session).cumsum()
    cum_vol = tr["size"].groupby(session).cumsum()
    vwap = (cum_pv / cum_vol.replace(0, np.nan)).reindex(idx, method="ffill")
    out["vwap_dist"] = quote_1s["mid"] - vwap
    return out


def _bar_5s_features(cache: ScannerCache, symbol: str, start: datetime, end: datetime) -> pd.DataFrame:
    df = cache.bars_5s_get(symbol, start=start, end=end)
    if df.empty:
        return pd.DataFrame()
    b = df.copy()
    b.index = b.index + pd.Timedelta(seconds=5)
    rng = (b["high"] - b["low"]).replace(0, np.nan)
    body = (b["close"] - b["open"]).abs()
    out = pd.DataFrame(index=b.index)
    for n in (1, 3, 6, 12):
        out[f"bar5s_ret_{n}"] = b["close"].pct_change(n)
    out["bar5s_body_ratio"] = body / rng
    out["bar5s_upper_wick_ratio"] = (b["high"] - b[["open", "close"]].max(axis=1)) / rng
    out["bar5s_lower_wick_ratio"] = (b[["open", "close"]].min(axis=1) - b["low"]) / rng
    out["bar5s_vol_z"] = _rolling_z(b["volume"], 60)
    out["bar5s_range_z"] = _rolling_z(rng, 60)
    roll_high = b["high"].rolling(60, min_periods=10).max()
    roll_low = b["low"].rolling(60, min_periods=10).min()
    out["bar5s_dist_high_60"] = b["close"] - roll_high
    out["bar5s_dist_low_60"] = b["close"] - roll_low
    return out


def _bar_5m_features(cache: ScannerCache, symbol: str, start: datetime, end: datetime) -> pd.DataFrame:
    df = cache.bars_5m_get(symbol, start=start, end=end)
    if df.empty:
        return pd.DataFrame()
    b = df.copy()
    b.index = b.index + pd.Timedelta(minutes=5)
    rng = (b["high"] - b["low"]).replace(0, np.nan)
    ema = b["close"].ewm(span=20, adjust=False).mean()
    roll_high = b["high"].rolling(12, min_periods=3).max()
    roll_low = b["low"].rolling(12, min_periods=3).min()
    out = pd.DataFrame(index=b.index)
    out["bar5m_ema_slope"] = ema.diff(3)
    out["bar5m_trend_dir"] = np.sign(out["bar5m_ema_slope"])
    out["bar5m_dist_resistance_12"] = b["close"] - roll_high
    out["bar5m_dist_support_12"] = b["close"] - roll_low
    out["bar5m_prev_body_ratio"] = ((b["close"] - b["open"]).abs() / rng).shift(1)
    out["bar5m_prev_range"] = rng.shift(1)
    return out


def _add_tick_features(
    quote_1s: pd.DataFrame,
    trades: pd.DataFrame,
    cache: ScannerCache,
    symbol: str,
    start: datetime,
    end: datetime,
) -> pd.DataFrame:
    q = quote_1s
    out = pd.DataFrame(index=q.index)
    out["entry_price"] = q["mid"]
    out["spread"] = q["spread"]
    out["bid_ask_imbalance"] = (
        (q["bid_size"] - q["ask_size"])
        / (q["bid_size"] + q["ask_size"]).replace(0, np.nan)
    )
    for w in (1, 3, 5, 10, 30):
        out[f"mid_ret_{w}s"] = q["mid"].pct_change(w)
    ret_1s = q["mid"].pct_change()
    out["realized_vol_10s"] = ret_1s.rolling(10, min_periods=3).std()
    out["realized_vol_30s"] = ret_1s.rolling(30, min_periods=5).std()
    for w in (10, 30):
        hi = q["mid"].rolling(w, min_periods=3).max()
        lo = q["mid"].rolling(w, min_periods=3).min()
        out[f"dist_tick_high_{w}s"] = q["mid"] - hi
        out[f"dist_tick_low_{w}s"] = q["mid"] - lo

    out = out.join(_trade_features(q, trades), how="left")
    for bar_df in (
        _bar_5s_features(cache, symbol, start, end),
        _bar_5m_features(cache, symbol, start, end),
    ):
        if not bar_df.empty:
            out = pd.merge_asof(
                out.reset_index(names="ts").sort_values("ts"),
                bar_df.reset_index(names="ts").sort_values("ts"),
                on="ts",
                direction="backward",
            ).set_index("ts")

    local = out.index.tz_convert(ET) if ET is not None else out.index
    mins = local.hour * 60 + local.minute + local.second / 60.0
    open_m = 9 * 60 + 30
    close_m = 16 * 60
    out["minutes_since_open"] = mins - open_m
    out["minutes_to_close"] = close_m - mins
    out["tod_sin"] = np.sin(2 * np.pi * out["minutes_since_open"] / 390.0)
    out["tod_cos"] = np.cos(2 * np.pi * out["minutes_since_open"] / 390.0)
    out["session_date"] = _et_session(out.index).astype(str)
    return out


def _first_hit(
    prices: np.ndarray,
    times: np.ndarray,
    *,
    entry: float,
    direction: str,
    target_cents: float,
    stop_cents: float,
) -> Tuple[str, Optional[pd.Timestamp], Optional[float]]:
    if len(prices) == 0:
        return ("timeout", None, None)
    if direction == "LONG":
        target = entry + target_cents
        stop = entry - stop_cents
        target_hits = np.flatnonzero(prices >= target)
        stop_hits = np.flatnonzero(prices <= stop)
    else:
        target = entry - target_cents
        stop = entry + stop_cents
        target_hits = np.flatnonzero(prices <= target)
        stop_hits = np.flatnonzero(prices >= stop)
    first_target = target_hits[0] if len(target_hits) else None
    first_stop = stop_hits[0] if len(stop_hits) else None
    if first_target is not None and (first_stop is None or first_target < first_stop):
        return ("target", pd.Timestamp(times[first_target]), float(target))
    if first_stop is not None:
        return ("stop", pd.Timestamp(times[first_stop]), float(stop))
    return ("timeout", pd.Timestamp(times[-1]), float(prices[-1]))


def _label_dataset(rows: pd.DataFrame, quote_ticks: pd.DataFrame, params: TickMLParams) -> pd.DataFrame:
    if rows.empty:
        return rows
    ticks = quote_ticks.dropna(subset=["mid"])
    tick_times = ticks.index.to_numpy()
    tick_ns = ticks.index.view("int64")
    tick_prices = ticks["mid"].to_numpy(dtype=float)
    labels: List[str] = []
    long_exit_ts: List[Optional[pd.Timestamp]] = []
    short_exit_ts: List[Optional[pd.Timestamp]] = []
    long_exit_px: List[Optional[float]] = []
    short_exit_px: List[Optional[float]] = []
    long_reasons: List[str] = []
    short_reasons: List[str] = []

    hold_ns = int(params.max_hold_seconds * 1_000_000_000)
    for ts, row in rows.iterrows():
        ts_ns = int(pd.Timestamp(ts).value)
        start_i = np.searchsorted(tick_ns, ts_ns, side="right")
        end_i = np.searchsorted(tick_ns, ts_ns + hold_ns, side="right")
        prices = tick_prices[start_i:end_i]
        times = tick_times[start_i:end_i]
        entry = float(row["entry_price"])
        long_reason, long_ts, long_px = _first_hit(
            prices, times, entry=entry, direction="LONG",
            target_cents=params.target_cents, stop_cents=params.stop_cents,
        )
        short_reason, short_ts, short_px = _first_hit(
            prices, times, entry=entry, direction="SHORT",
            target_cents=params.target_cents, stop_cents=params.stop_cents,
        )
        long_win = long_reason == "target"
        short_win = short_reason == "target"
        if long_win and not short_win:
            label = LABEL_LONG
        elif short_win and not long_win:
            label = LABEL_SHORT
        else:
            label = LABEL_NO_TRADE
        labels.append(label)
        long_exit_ts.append(long_ts)
        short_exit_ts.append(short_ts)
        long_exit_px.append(long_px)
        short_exit_px.append(short_px)
        long_reasons.append(long_reason)
        short_reasons.append(short_reason)

    out = rows.copy()
    out["label"] = labels
    out["long_exit_ts"] = long_exit_ts
    out["short_exit_ts"] = short_exit_ts
    out["long_exit_price"] = long_exit_px
    out["short_exit_price"] = short_exit_px
    out["long_exit_reason"] = long_reasons
    out["short_exit_reason"] = short_reasons
    return out


def build_tick_ml_dataset(
    *,
    cache: ScannerCache,
    symbol: str,
    start: date,
    end: date,
    params: TickMLParams,
) -> TickMLData:
    start_dt, end_dt = _date_bounds(start, end)
    quote_ticks = _prepare_quotes(cache, symbol, start_dt, end_dt)
    if quote_ticks.empty:
        return TickMLData(pd.DataFrame(), pd.DataFrame())
    quote_1 = _quote_1s(quote_ticks)
    trades = cache.ticks_get(symbol, "last", start=start_dt, end=end_dt)
    features = _add_tick_features(quote_1, trades, cache, symbol, start_dt, end_dt)
    interval = max(int(params.decision_interval_seconds), 1)
    sec = (features.index.view("int64") // 1_000_000_000)
    mask = (sec % interval == 0) & _rth_mask(features.index, params)
    decisions = features.loc[mask].copy()
    decisions["entry_ts"] = decisions.index
    decisions = decisions.dropna(subset=["entry_price"])
    labeled = _label_dataset(decisions, quote_ticks, params)
    return TickMLData(labeled, quote_ticks)


def _feature_columns(df: pd.DataFrame) -> List[str]:
    cols = []
    for c in df.columns:
        if c in FEATURE_EXCLUDE:
            continue
        if pd.api.types.is_numeric_dtype(df[c]):
            cols.append(c)
    return cols


def walk_forward_predict(df: pd.DataFrame, params: TickMLParams) -> pd.DataFrame:
    if df.empty:
        return df
    Model = _load_model_class()
    feature_cols = _feature_columns(df)
    if not feature_cols:
        raise ValueError("no numeric feature columns available")
    out = df.copy()
    for label in (LABEL_LONG, LABEL_SHORT, LABEL_NO_TRADE):
        out[f"prob_{label}"] = np.nan
    sessions = sorted(str(x) for x in out["session_date"].dropna().unique())
    train_days = max(int(params.train_days), 1)
    test_days = max(int(params.test_days), 1)
    for test_start in range(train_days, len(sessions), test_days):
        train_sessions = sessions[test_start - train_days:test_start]
        test_sessions = sessions[test_start:test_start + test_days]
        train = out[out["session_date"].isin(train_sessions)]
        test_idx = out.index[out["session_date"].isin(test_sessions)]
        if train.empty or len(test_idx) == 0 or train["label"].nunique() < 2:
            continue
        model = Model(
            learning_rate=0.05,
            max_leaf_nodes=31,
            min_samples_leaf=50,
            l2_regularization=0.05,
            random_state=42,
        )
        model.fit(train[feature_cols], train["label"])
        probs = model.predict_proba(out.loc[test_idx, feature_cols])
        for i, cls in enumerate(model.classes_):
            out.loc[test_idx, f"prob_{cls}"] = probs[:, i]
    return out


def _simulate_ml_trades(
    pred: pd.DataFrame,
    params: TickMLParams,
    *,
    run_id: int,
    symbol: str,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    cooldown_until: Optional[pd.Timestamp] = None
    profile = (
        f"tick_ml_t{params.target_cents:.2f}_s{params.stop_cents:.2f}"
        f"_h{params.max_hold_seconds}"
    )
    def _prob(v: Any) -> float:
        try:
            f = float(v)
        except (TypeError, ValueError):
            return 0.0
        return 0.0 if pd.isna(f) else f

    for ts, row in pred.sort_index().iterrows():
        if cooldown_until is not None and pd.Timestamp(ts) < cooldown_until:
            continue
        spread = row.get("spread")
        if pd.notna(spread) and float(spread) > params.max_spread:
            continue
        p_long = _prob(row.get(f"prob_{LABEL_LONG}"))
        p_short = _prob(row.get(f"prob_{LABEL_SHORT}"))
        if max(p_long, p_short) < params.min_probability_threshold:
            continue
        if abs(p_long - p_short) < params.min_probability_edge:
            continue
        direction = "LONG" if p_long > p_short else "SHORT"
        reason_col = "long_exit_reason" if direction == "LONG" else "short_exit_reason"
        ts_col = "long_exit_ts" if direction == "LONG" else "short_exit_ts"
        px_col = "long_exit_price" if direction == "LONG" else "short_exit_price"
        exit_reason = str(row.get(reason_col) or "timeout")
        exit_ts = row.get(ts_col)
        exit_px = row.get(px_col)
        if pd.isna(exit_ts) or pd.isna(exit_px):
            continue
        entry = float(row["entry_price"])
        exit_price = float(exit_px)
        gross_move = (
            exit_price - entry if direction == "LONG"
            else entry - exit_price
        )
        net_move = gross_move - (2.0 * float(params.slippage_cents))
        hold_s = max(0.0, (pd.Timestamp(exit_ts) - pd.Timestamp(ts)).total_seconds())
        rows.append({
            "run_id": run_id,
            "as_of_date": str(row.get("session_date") or pd.Timestamp(ts).date()),
            "symbol": symbol.upper(),
            "side": "call" if direction == "LONG" else "put",
            "kind": "scalper_ml",
            "profile": profile,
            "fire_ts": pd.Timestamp(ts).isoformat(),
            "entry_price": entry,
            "target_price": (
                entry + params.target_cents if direction == "LONG"
                else entry - params.target_cents
            ),
            "stop_price": (
                entry - params.stop_cents if direction == "LONG"
                else entry + params.stop_cents
            ),
            "exit_ts": pd.Timestamp(exit_ts).isoformat(),
            "exit_price": exit_price,
            "exit_reason": exit_reason,
            "holding_bars": int(round(hold_s)),
            "pct_return": net_move / entry if entry else 0.0,
            "signal_score_at_fire": max(p_long, p_short),
            "meta": {
                "direction": direction,
                "target_cents": params.target_cents,
                "stop_cents": params.stop_cents,
                "max_hold_seconds": params.max_hold_seconds,
                "prob_long": p_long,
                "prob_short": p_short,
                "prob_no_trade": _prob(row.get(f"prob_{LABEL_NO_TRADE}")),
                "spread": None if pd.isna(spread) else float(spread),
                "gross_move": gross_move,
                "net_move": net_move,
                "slippage_cents_round_trip": 2.0 * params.slippage_cents,
                "commission_usd": params.commission_usd,
            },
        })
        cooldown_until = pd.Timestamp(exit_ts) + pd.Timedelta(seconds=params.cooldown_seconds)
    return rows


def _max_drawdown(values: List[float]) -> float:
    if not values:
        return 0.0
    arr = np.cumsum(np.asarray(values, dtype=float))
    peak = np.maximum.accumulate(arr)
    dd = arr - peak
    return float(dd.min())


def _trade_report(trades: List[Dict[str, Any]], pred: pd.DataFrame) -> Dict[str, Any]:
    if not trades:
        return {
            "trades": 0,
            "win_rate": 0.0,
            "expectancy": 0.0,
            "profit_factor": 0.0,
            "max_drawdown": 0.0,
            "avg_hold_seconds": 0.0,
            "trades_per_day": 0.0,
            "by_time_of_day": {},
            "by_volatility_regime": {},
        }
    moves = [float(t["meta"]["net_move"]) for t in trades]
    wins = [m for m in moves if m > 0]
    losses = [-m for m in moves if m <= 0]
    sessions = {str(t["as_of_date"]) for t in trades}
    out = {
        "trades": len(trades),
        "win_rate": len(wins) / len(trades),
        "expectancy": float(np.mean(moves)),
        "profit_factor": (
            float(sum(wins) / sum(losses)) if sum(losses) > 0
            else (None if wins else 0.0)
        ),
        "max_drawdown": _max_drawdown(moves),
        "avg_hold_seconds": float(np.mean([t.get("holding_bars") or 0 for t in trades])),
        "trades_per_day": len(trades) / max(len(sessions), 1),
    }
    by_tod: Dict[str, List[float]] = {}
    by_vol: Dict[str, List[float]] = {}
    vol = pred["realized_vol_30s"].dropna() if "realized_vol_30s" in pred else pd.Series(dtype=float)
    q1 = vol.quantile(0.33) if not vol.empty else np.nan
    q2 = vol.quantile(0.66) if not vol.empty else np.nan
    for t, move in zip(trades, moves):
        fire = pd.Timestamp(t["fire_ts"])
        local = fire.tz_convert(ET) if ET is not None else fire
        bucket = f"{local.hour:02d}:{(local.minute // 30) * 30:02d}"
        by_tod.setdefault(bucket, []).append(move)
        regime = "unknown"
        if not vol.empty and fire in pred.index:
            v = pred.loc[fire, "realized_vol_30s"]
            if pd.notna(v):
                regime = "low" if v <= q1 else ("mid" if v <= q2 else "high")
        by_vol.setdefault(regime, []).append(move)
    out["by_time_of_day"] = {
        k: {"n": len(v), "expectancy": float(np.mean(v)), "win_rate": sum(x > 0 for x in v) / len(v)}
        for k, v in sorted(by_tod.items())
    }
    out["by_volatility_regime"] = {
        k: {"n": len(v), "expectancy": float(np.mean(v)), "win_rate": sum(x > 0 for x in v) / len(v)}
        for k, v in sorted(by_vol.items())
    }
    return out


def _pct_report(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    rets = [
        float(r["pct_return"])
        for r in rows
        if r.get("pct_return") is not None
    ]
    if not rets:
        return {
            "trades": 0,
            "win_rate": 0.0,
            "avg_return": 0.0,
            "profit_factor": 0.0,
        }
    wins = [r for r in rets if r > 0]
    losses = [-r for r in rets if r <= 0]
    return {
        "trades": len(rets),
        "win_rate": len(wins) / len(rets),
        "avg_return": float(np.mean(rets)),
        "profit_factor": (
            float(sum(wins) / sum(losses)) if sum(losses) > 0
            else (None if wins else 0.0)
        ),
    }


def run_tick_ml_replay(
    *,
    symbol: str,
    start: date,
    end: date,
    params: TickMLParams,
    run_id: Optional[int] = None,
    cache: Optional[ScannerCache] = None,
) -> Dict[str, Any]:
    cache = cache or ScannerCache()
    symbol = symbol.upper()
    if run_id is None:
        run_id = cache.bt_run_create(
            label=f"{symbol} tick ML scalper",
            start_date=start,
            end_date=end,
            universe=[symbol],
            cfg_summary={"tick_ml": asdict(params)},
            notes="tick ML scalper replay",
        )
    cache.bt_run_update(int(run_id), status="replay_running")
    cache.bt_trades_clear(int(run_id), kind="scalper_ml")

    data = build_tick_ml_dataset(
        cache=cache,
        symbol=symbol,
        start=start,
        end=end,
        params=params,
    )
    if data.rows.empty:
        summary = {
            "run_id": int(run_id),
            "symbol": symbol,
            "rows": 0,
            "trades": 0,
            "error": "no tick quote data found",
        }
        cache.bt_run_update(int(run_id), status="failed", notes=json.dumps(summary), finished=True)
        return summary

    pred = walk_forward_predict(data.rows, params)
    trades = _simulate_ml_trades(pred, params, run_id=int(run_id), symbol=symbol)
    inserted = cache.bt_trades_insert(trades) if trades else 0
    label_counts = data.rows["label"].value_counts().to_dict()
    report = _trade_report(trades, pred)
    existing_scalper = cache.bt_trades_list_by_kind_date(
        symbol=symbol,
        kind="scalper",
        start_date=start.isoformat(),
        end_date=end.isoformat(),
    )
    summary = {
        "run_id": int(run_id),
        "symbol": symbol,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "rows": int(len(data.rows)),
        "ticks": int(len(data.quote_ticks)),
        "label_counts": label_counts,
        "trades": int(inserted),
        "report": report,
        "comparison": {
            "existing_vwap_breakout_scalper": _pct_report(existing_scalper),
        },
        "params": asdict(params),
    }
    cache.bt_run_update(
        int(run_id),
        status="replay_done",
        notes=(
            f"tick_ml rows={len(data.rows)} ticks={len(data.quote_ticks)} "
            f"trades={inserted} win_rate={report.get('win_rate', 0):.2f} "
            f"expectancy={report.get('expectancy', 0):.4f}"
        ),
        finished=True,
    )
    return summary


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = ScannerConfig()
    defaults = params_from_config(cfg)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default=cfg.scalper_symbol or "SPY")
    parser.add_argument("--start", required=True, help="YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="YYYY-MM-DD")
    parser.add_argument("--run-id", type=int, default=None)
    parser.add_argument("--target-cents", type=float, default=defaults.target_cents)
    parser.add_argument("--stop-cents", type=float, default=defaults.stop_cents)
    parser.add_argument("--hold", type=int, default=defaults.max_hold_seconds)
    parser.add_argument("--threshold", type=float, default=defaults.min_probability_threshold)
    parser.add_argument("--edge", type=float, default=defaults.min_probability_edge)
    parser.add_argument("--max-spread", type=float, default=defaults.max_spread)
    parser.add_argument("--decision-seconds", type=int, default=defaults.decision_interval_seconds)
    parser.add_argument("--cooldown", type=int, default=defaults.cooldown_seconds)
    parser.add_argument("--train-days", type=int, default=defaults.train_days)
    parser.add_argument("--test-days", type=int, default=defaults.test_days)
    parser.add_argument("--slippage-cents", type=float, default=defaults.slippage_cents)
    args = parser.parse_args(argv)

    params = TickMLParams(
        target_cents=float(args.target_cents),
        stop_cents=float(args.stop_cents),
        max_hold_seconds=int(args.hold),
        min_probability_threshold=float(args.threshold),
        min_probability_edge=float(args.edge),
        max_spread=float(args.max_spread),
        decision_interval_seconds=int(args.decision_seconds),
        cooldown_seconds=int(args.cooldown),
        train_days=int(args.train_days),
        test_days=int(args.test_days),
        skip_first_n_minutes=defaults.skip_first_n_minutes,
        skip_last_n_minutes=defaults.skip_last_n_minutes,
        slippage_cents=float(args.slippage_cents),
        commission_usd=defaults.commission_usd,
    )
    summary = run_tick_ml_replay(
        symbol=str(args.symbol),
        start=date.fromisoformat(args.start),
        end=date.fromisoformat(args.end),
        params=params,
        run_id=args.run_id,
    )
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
