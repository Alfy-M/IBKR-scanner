"""Backtest-mode knobs.

These switches are *not* part of the live ``ScannerConfig`` so that
accidentally running the live scanner with them cannot silently
weaken the production filtering. They are consumed exclusively by
``analyze_symbol_from_data`` and the signal-walk / replay drivers.

Rationale per knob
------------------
* ``earnings_score_neutral`` - we cannot reproduce "next-earnings
  date as of D" reliably from historical data without a dedicated
  vendor. Score events neutral so the earnings component neither
  helps nor hurts any symbol in backtests. Documented as a bias in
  the final UI.
* ``enrich_options`` - option-chain enrichment is impossible after
  the fact (we have no historical IVs at arbitrary expiries or
  historical OI / spreads). Turn it off; gate scoring on the
  underlying only.
* ``option_score_neutral`` - when ``enrich_options`` is off, score
  components that are normally populated from option-chain data
  (liquidity) get this neutral value rather than being dropped.
* ``liquidity_floor_adv_only`` - the live filter rejects names
  without option liquidity (``opt_mid``, ``opt_volume``,
  ``opt_spread_pct``). In backtest we still keep the stock-level
  ADV and ATR floors.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class BacktestConfig:
    # --- Scoring overrides --------------------------------------------
    earnings_score_neutral: float = 60.0
    enrich_options: bool = False
    option_score_neutral: float = 60.0

    # --- Liquidity filter overrides -----------------------------------
    liquidity_floor_adv_only: bool = True
    # If the user wants an even more permissive run (e.g. to explore
    # small caps), override this multiplier. 1.0 keeps ``cfg.min_adv_usd``.
    adv_floor_multiplier: float = 1.0

    # --- Signal-walk knobs --------------------------------------------
    top_n_per_side: int = 10
    # Skip the first N bars of each symbol's history - indicators are
    # warming up (need 50 for SMA, 120 for Bollinger history, etc.).
    warmup_bars: int = 220

    # --- Trend classifier overrides -----------------------------------
    # When set, replace the equivalent live ``ScannerConfig`` knob for
    # the duration of the backtest. Leaving them ``None`` means "use
    # whatever ScannerConfig / .env provide". Allows exploring longer
    # trend horizons (e.g. SMA100) per-run from the UI without touching
    # the live config.
    trend_sma_period: Optional[int] = None
    trend_slope_window: Optional[int] = None
    trend_min_slope_pct: Optional[float] = None
