"""Configuration loader for the IBKR swing-trading options scanner."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, List

from dotenv import load_dotenv

load_dotenv()


def _getenv(name: str, default: str) -> str:
    val = os.getenv(name)
    return val if val not in (None, "") else default


def _getint(name: str, default: int) -> int:
    try:
        return int(_getenv(name, str(default)))
    except ValueError:
        return default


def _getfloat(name: str, default: float) -> float:
    try:
        return float(_getenv(name, str(default)))
    except ValueError:
        return default


def _getbool(name: str, default: bool) -> bool:
    raw = _getenv(name, str(default)).strip().lower()
    return raw in ("1", "true", "yes", "on", "y")


@dataclass
class ScannerConfig:
    # -------------------- IBKR connection --------------------
    ib_host: str = _getenv("IB_HOST", "127.0.0.1")
    ib_port: int = _getint("IB_PORT", 7497)
    ib_client_id: int = _getint("IB_CLIENT_ID", 42)

    # 1 = live, 2 = frozen, 3 = delayed, 4 = delayed-frozen.
    # Note: API historical data generally still requires Level 1 real-time
    # subscriptions; delayed mode only affects streaming reqMktData.
    market_data_type: int = _getint("MARKET_DATA_TYPE", 3)

    # -------------------- Scan mode --------------------
    # "pullback" = trend-following: buy CALLS on mild RSI weakness inside an
    #              uptrend, buy PUTS on mild RSI strength inside a downtrend.
    # "extreme"  = original contrarian mode (RSI>=70 / <=30).
    scan_mode: str = _getenv("SCAN_MODE", "pullback").lower()

    # -------------------- RSI (daily) --------------------
    rsi_period: int = _getint("RSI_PERIOD", 14)

    # Extreme mode thresholds.
    overbought_rsi: float = _getfloat("OVERBOUGHT_RSI", 70.0)
    oversold_rsi: float = _getfloat("OVERSOLD_RSI", 30.0)

    # Pullback-mode bands.
    call_rsi_min: float = _getfloat("CALL_RSI_MIN", 35.0)
    call_rsi_max: float = _getfloat("CALL_RSI_MAX", 50.0)
    put_rsi_min: float = _getfloat("PUT_RSI_MIN", 50.0)
    put_rsi_max: float = _getfloat("PUT_RSI_MAX", 65.0)

    # -------------------- Trend filter --------------------
    trend_sma_period: int = _getint("TREND_SMA_PERIOD", 50)
    # Slope window (bars) used to measure whether the SMA is rising / falling.
    trend_slope_window: int = _getint("TREND_SLOPE_WINDOW", 10)
    # Minimum absolute slope (% per bar) to qualify as a "real" trend.
    trend_min_slope_pct: float = _getfloat("TREND_MIN_SLOPE_PCT", 0.0003)

    # -------------------- S/R --------------------
    sr_proximity_pct: float = _getfloat("SR_PROXIMITY_PCT", 0.03)

    # -------------------- IV / RV --------------------
    max_iv_rank_for_buying: float = _getfloat("MAX_IV_RANK_FOR_BUYING", 60.0)
    primary_iv_lookback_weeks: int = _getint("PRIMARY_IV_LOOKBACK_WEEKS", 26)
    # Realized-vol window (trading days).
    realized_vol_window: int = _getint("REALIZED_VOL_WINDOW", 20)
    # Reject dead names whose ATR% is below this floor.
    min_atr_pct: float = _getfloat("MIN_ATR_PCT", 0.012)

    # -------------------- Stock liquidity --------------------
    min_adv_usd: float = _getfloat("MIN_ADV_USD", 25_000_000.0)

    # -------------------- Options enrichment (phase 2) --------------------
    enrich_options: bool = _getbool("ENRICH_OPTIONS", True)
    # DTE window used to pick the enrichment option (ATM).
    option_dte_target: int = _getint("OPTION_DTE_TARGET", 35)
    option_dte_min: int = _getint("OPTION_DTE_MIN", 21)
    option_dte_max: int = _getint("OPTION_DTE_MAX", 60)
    # Max enrichment candidates per side (after underlying scoring).
    enrichment_top_k: int = _getint("ENRICHMENT_TOP_K", 20)
    # Tradability floors applied AFTER enrichment.
    max_option_spread_pct: float = _getfloat("MAX_OPTION_SPREAD_PCT", 0.08)  # 8 % of mid
    min_option_open_interest: int = _getint("MIN_OPTION_OPEN_INTEREST", 500)
    min_option_volume: int = _getint("MIN_OPTION_VOLUME", 100)
    # Seconds to wait for option tick data to populate.
    option_tick_wait_s: float = _getfloat("OPTION_TICK_WAIT_S", 5.0)
    # --- Liquidity-aware ATM strike selection ---
    # When True the enrichment doesn't just take the single nearest
    # strike; it probes a few strikes around the money in parallel and
    # picks the one with the best OI within a drift budget. This helps
    # on freshly split names (NFLX etc.) where the literal ATM strike
    # may have very low OI while a strike 1-2 steps away is much more
    # liquid. Set to False to fall back to the legacy "first qualifying
    # nearest strike" behaviour.
    option_strike_liquidity_aware: bool = _getbool("OPTION_STRIKE_LIQUIDITY_AWARE", True)
    # How many strikes around the money to snapshot in parallel.
    # Default 5 because high-$ ETFs (GLD, SPX-tracking, QQQ at high
    # prices) have sparse chains where the round "liquidity hub"
    # strikes (multiples of 5 or 10) live a few points away from ATM.
    # Probing only 3 often misses them and leaves us with the
    # low-OI strikes immediately next to spot.
    option_strike_candidates: int = _getint("OPTION_STRIKE_CANDIDATES", 5)
    # Max distance (as % of underlying) we're willing to go from ATM
    # in exchange for more OI. 0.03 = 3 % — a ~$3 move on a $100 stock,
    # which for 30-45 DTE options typically still keeps delta near 0.5.
    option_strike_max_drift_pct: float = _getfloat("OPTION_STRIKE_MAX_DRIFT_PCT", 0.03)

    # -------------------- Risk/reward trade plan --------------------
    # The R/R engine picks a swing *target* S/R level within a band of
    # [min, max] ATR distances from the planned entry. Levels closer
    # than min_atr are treated as "chop" (not tradeable targets with a
    # 30-45 DTE option — the extrinsic cost outweighs such a move).
    # Levels farther than max_atr are unrealistic inside the hold
    # horizon. If no S/R sits in the valid band we fall back to a
    # fixed ATR-multiple projection (``rr_target_fallback_atr``).
    rr_target_min_atr: float = _getfloat("RR_TARGET_MIN_ATR", 1.0)
    rr_target_max_atr: float = _getfloat("RR_TARGET_MAX_ATR", 3.0)
    rr_target_fallback_atr: float = _getfloat("RR_TARGET_FALLBACK_ATR", 2.0)
    # ATR buffer placed beyond the entry level for the stop.
    rr_stop_buffer_atr: float = _getfloat("RR_STOP_BUFFER_ATR", 0.5)

    # -------------------- Earnings filter --------------------
    # Reject names whose earnings are inside this window (days).
    earnings_cooldown_days: int = _getint("EARNINGS_COOLDOWN_DAYS", 7)
    # Local CSV fallback: symbol,earnings_date (YYYY-MM-DD).
    earnings_csv: str = _getenv("EARNINGS_CSV", "earnings.csv")
    # Whether to attempt IBKR's reqFundamentalData. Requires a Wall Street
    # Horizon (or equivalent) subscription; default OFF because most retail
    # IBKR accounts don't have it. The scanner auto-disables this after the
    # first 10358 error in any case.
    earnings_from_ibkr: bool = _getbool("EARNINGS_FROM_IBKR", False)

    # -------------------- Output / general --------------------
    top_n: int = _getint("TOP_N", 15)
    max_concurrent_requests: int = _getint("MAX_CONCURRENT_REQUESTS", 5)
    output_dir: str = _getenv("OUTPUT_DIR", "reports")
    universe_file: str = _getenv("UNIVERSE_FILE", "universe.txt")
    request_pacing_seconds: float = _getfloat("REQUEST_PACING_SECONDS", 0.25)

    # -------------------- Scheduled scans --------------------
    # Auto-run the swing scanner at specific America/New_York times so the
    # watchlist stays fresh for the intraday trigger engine.
    # Recommended cadence for swings: premarket, mid-morning, lunch, mid-
    # afternoon, one near close.
    scheduler_enabled: bool = _getbool("SCHEDULER_ENABLED", False)
    scheduler_autostart: bool = _getbool("SCHEDULER_AUTOSTART", True)
    # Comma-separated HH:MM America/New_York times.
    scheduler_times: str = _getenv(
        "SCHEDULER_TIMES", "08:00,10:00,12:00,14:00,15:00"
    )
    scheduler_skip_weekends: bool = _getbool("SCHEDULER_SKIP_WEEKENDS", True)
    # Universe file used for scheduled scans (defaults to the main one).
    scheduler_universe_file: str = _getenv("SCHEDULER_UNIVERSE_FILE", _getenv("UNIVERSE_FILE", "universe.txt"))
    # Skip a scheduled run if less than this many seconds have elapsed
    # since the last successful scan (protects against clock drift + overlap).
    scheduler_min_gap_seconds: int = _getint("SCHEDULER_MIN_GAP_SECONDS", 300)

    # -------------------- Telegram --------------------
    telegram_enabled: bool = _getbool("TELEGRAM_ENABLED", True)
    telegram_bot_token: str = _getenv("TELEGRAM_BOT_TOKEN", "")
    telegram_chat_id: str = _getenv("TELEGRAM_CHAT_ID", "")

    # -------------------- Intraday trigger engine --------------------
    triggers_enabled: bool = _getbool("TRIGGERS_ENABLED", True)
    triggers_autostart: bool = _getbool("TRIGGERS_AUTOSTART", True)
    trigger_client_id: int = _getint("TRIGGER_CLIENT_ID", _getint("IB_CLIENT_ID", 42) + 1)
    trigger_bar_size: str = _getenv("TRIGGER_BAR_SIZE", "5 mins")
    trigger_bars_duration: str = _getenv("TRIGGER_BARS_DURATION", "1 D")
    trigger_rsi_period: int = _getint("TRIGGER_RSI_PERIOD", 14)

    # Bar-close confirmation model (preferred).
    # When True, the engine opens a *streaming* keepUpToDate subscription
    # per symbol and fires only when a new 5-minute bar completes, never
    # on the still-moving partial bar. Set to False to fall back to the
    # simple polling model using trigger_poll_seconds.
    trigger_use_keepuptodate: bool = _getbool("TRIGGER_USE_KEEPUPTODATE", True)
    trigger_confirm_on_bar_close: bool = _getbool("TRIGGER_CONFIRM_ON_BAR_CLOSE", True)
    trigger_evaluate_only_on_new_bar: bool = _getbool("TRIGGER_EVALUATE_ONLY_ON_NEW_BAR", True)

    # Polling fallback cadence (only used when keepUpToDate is off).
    trigger_poll_seconds: int = _getint("TRIGGER_POLL_SECONDS", 60)

    # "Near level" tolerance for the tag gate. We compute the actual
    # tolerance as ``max(pct * level, atr_mult * atr5m)`` so that
    # liquid, low-vol products don't use an excessively wide % window
    # (1% of a 70$ stock ≈ 0.70 — way more than a typical 5m ATR).
    # Set ``trigger_proximity_atr_mult`` to 0.0 to fall back to the
    # percentage-only behaviour.
    trigger_proximity_pct: float = _getfloat("TRIGGER_PROXIMITY_PCT", 0.01)
    trigger_proximity_atr_mult: float = _getfloat("TRIGGER_PROXIMITY_ATR_MULT", 0.35)

    # --- Quality gates ---
    trigger_atr_period: int = _getint("TRIGGER_ATR_PERIOD", 14)
    # Minimum reclaim distance on close, expressed in multiples of 5m ATR.
    # 0.10 means the close must be at least 10% of one 5m ATR above support
    # (for calls) or below resistance (for puts). Cuts fake reclaims.
    trigger_reclaim_atr_mult: float = _getfloat("TRIGGER_RECLAIM_ATR_MULT", 0.10)
    # Level-break invalidation: if a bar *closes* past the level by this
    # many 5m ATRs, the (symbol, side) is INVALIDATED until next scan.
    # Because invalidation requires a bar CLOSE (not a wick excursion),
    # 0.75 is a reasonable default — tight enough to kill stale setups
    # when the level clearly breaks, loose enough to survive noise.
    trigger_invalidate_atr_mult: float = _getfloat("TRIGGER_INVALIDATE_ATR_MULT", 0.75)
    # Relative-volume gate: current-bar volume / avg(last N bars) >= this.
    # Set to 0 to disable.
    trigger_min_rel_volume: float = _getfloat("TRIGGER_MIN_REL_VOLUME", 1.0)
    trigger_rel_volume_window: int = _getint("TRIGGER_REL_VOLUME_WINDOW", 20)
    # Breakout / squeeze confirmation usually deserves a higher rel-vol
    # bar than a classic pullback reclaim. When set >0 this overrides
    # ``trigger_min_rel_volume`` specifically for state.kind ∈
    # {breakout, squeeze}. Leave 0 to use the same threshold everywhere.
    trigger_breakout_rel_volume_min: float = _getfloat("TRIGGER_BREAKOUT_REL_VOLUME_MIN", 1.3)
    # Number of consecutive confirming bars required (1 or 2).
    trigger_confirm_bars: int = _getint("TRIGGER_CONFIRM_BARS", 1)
    # ARMED window: how many bars after a level-tag we still accept a confirm.
    trigger_armed_bars: int = _getint("TRIGGER_ARMED_BARS", 4)

    # --- Live quality-gate re-check at fire time ---
    # When True, the trigger engine re-checks sector relative strength
    # and put/call volume extremes on every confirmation bar using the
    # metadata attached by the scanner. Fail-soft: a failing quality
    # check keeps the setup ARMED (it does not invalidate), so a later
    # bar with friendlier context can still fire.
    trigger_quality_gate_enabled: bool = _getbool("TRIGGER_QUALITY_GATE_ENABLED", True)
    # Require the symbol's sector ETF to be in the upper half of the
    # 11-sector relative-strength ranking for calls, lower half for
    # puts. Disable if you'd rather not force a sector alignment.
    trigger_quality_require_sector_rs: bool = _getbool("TRIGGER_QUALITY_REQUIRE_SECTOR_RS", True)
    # Block fires when the chain-wide P/C volume ratio is extreme in the
    # wrong direction — i.e. the crowd is heavily long on a call fire
    # (contrarian no-go) or heavily short on a put fire.
    trigger_quality_block_pc_extremes: bool = _getbool("TRIGGER_QUALITY_BLOCK_PC_EXTREMES", True)
    trigger_pc_block_call_below: float = _getfloat("TRIGGER_PC_BLOCK_CALL_BELOW", 0.5)
    trigger_pc_block_put_above: float = _getfloat("TRIGGER_PC_BLOCK_PUT_ABOVE", 1.5)

    # --- Time-of-day gates ---
    trigger_rth_only: bool = _getbool("TRIGGER_RTH_ONLY", True)
    trigger_skip_first_n_minutes: int = _getint("TRIGGER_SKIP_FIRST_N_MINUTES", 10)
    trigger_skip_last_n_minutes: int = _getint("TRIGGER_SKIP_LAST_N_MINUTES", 10)

    # --- Cooldown ---
    trigger_cooldown_seconds: int = _getint("TRIGGER_COOLDOWN_SECONDS", 3600)

    # --- Live execution re-check at alert time ---
    # Refetch an ATM option snapshot right before sending the alert so the
    # Telegram message includes fresh bid/ask/mid/spread%/IV.
    trigger_exec_recheck: bool = _getbool("TRIGGER_EXEC_RECHECK", True)

    # --- Scan -> watchlist handoff ---
    auto_push_to_watchlist: bool = _getbool("AUTO_PUSH_TO_WATCHLIST", True)
    watchlist_top_n: int = _getint("WATCHLIST_TOP_N", 10)

    # -------------------- Cache --------------------
    cache_enabled: bool = _getbool("CACHE_ENABLED", True)
    cache_db_path: str = _getenv("CACHE_DB_PATH", "cache.db")
    # Refresh daily bars if the newest cached bar is older than this many
    # calendar days (accounts for weekends/holidays).
    cache_bars_ttl_days: int = _getint("CACHE_BARS_TTL_DAYS", 1)
    cache_iv_ttl_days: int = _getint("CACHE_IV_TTL_DAYS", 1)
    # Option chain params (expirations + strikes) change rarely.
    cache_chain_ttl_hours: int = _getint("CACHE_CHAIN_TTL_HOURS", 24)
    cache_earnings_ttl_hours: int = _getint("CACHE_EARNINGS_TTL_HOURS", 24)

    # -------------------- Scoring weights (sum <= 100) --------------------
    # Ten scoring factors grouped into three families:
    #   * core setup       — trend, rsi, sr
    #   * options quality  — iv, liquidity, event
    #   * context overlays — breakout, squeeze, sector, pc
    #
    # Only *pullback* and *breakout* have dedicated trigger-engine logic;
    # the others primarily influence ranking + live quality-gating. To
    # stop scoring "how good is this stock on a universal yardstick" and
    # start answering "how good is this specific trade type", we run
    # THREE weight profiles and apply the one matching the row's
    # dominant kind (pullback / breakout / squeeze). A row whose
    # breakout score dominates its pullback components is scored under
    # the ``breakout`` profile, which (correctly) de-emphasizes
    # nearest-S/R distance because the break already cleared it.
    #
    # Profile precedence when multiple overlays are active:
    #   breakout > squeeze > pullback
    # i.e. once price action has resolved, the breakout profile wins
    # over a lingering squeeze tag.
    #
    # Env overrides are grouped per profile:
    #   W_PULLBACK_TREND, W_BREAKOUT_LIQUIDITY, W_SQUEEZE_IV, ...
    # The legacy flat ``W_*`` variables still override the ``pullback``
    # profile for back-compat.
    # ---------------------------------------------------------------
    # Legacy flat ``weights`` — kept for back-compat with callers that
    # don't yet know about profiles. Mirrors the old defaults, with
    # overrides via ``W_TREND`` etc.  The profile-aware code uses
    # ``weight_profiles`` below instead.
    weights: Dict[str, float] = field(default_factory=lambda: {
        "trend":     _getfloat("W_TREND", 15.0),
        "rsi":       _getfloat("W_RSI", 15.0),
        "sr":        _getfloat("W_SR", 10.0),
        "iv":        _getfloat("W_IV", 12.0),
        "liquidity": _getfloat("W_LIQUIDITY", 16.0),
        "event":     _getfloat("W_EVENT", 7.0),
        "breakout":  _getfloat("W_BREAKOUT", 8.0),
        "squeeze":   _getfloat("W_SQUEEZE", 5.0),
        "sector":    _getfloat("W_SECTOR", 7.0),
        "pc":        _getfloat("W_PC", 5.0),
    })

    # Per-profile weight maps. Each dict sums to 100 (not required by
    # the math — ``_weighted_total`` normalizes — but kept tidy for
    # human inspection). Override individually via
    # ``W_{PROFILE}_{FACTOR}`` environment variables, e.g.
    # ``W_BREAKOUT_LIQUIDITY=20``.
    weight_profiles: Dict[str, Dict[str, float]] = field(default_factory=lambda: {
        "pullback": {
            # Core-setup-heavy; context overlays are tiebreakers.
            "trend":     _getfloat("W_PULLBACK_TREND",     _getfloat("W_TREND", 18.0)),
            "rsi":       _getfloat("W_PULLBACK_RSI",       _getfloat("W_RSI", 15.0)),
            "sr":        _getfloat("W_PULLBACK_SR",        _getfloat("W_SR", 14.0)),
            "iv":        _getfloat("W_PULLBACK_IV",        _getfloat("W_IV", 12.0)),
            "liquidity": _getfloat("W_PULLBACK_LIQUIDITY", _getfloat("W_LIQUIDITY", 16.0)),
            "event":     _getfloat("W_PULLBACK_EVENT",     _getfloat("W_EVENT", 7.0)),
            "breakout":  _getfloat("W_PULLBACK_BREAKOUT",  2.0),
            "squeeze":   _getfloat("W_PULLBACK_SQUEEZE",   2.0),
            "sector":    _getfloat("W_PULLBACK_SECTOR",    9.0),
            "pc":        _getfloat("W_PULLBACK_PC",        5.0),
        },
        "breakout": {
            # Break + liquidity dominate; S/R largely irrelevant (cleared).
            "trend":     _getfloat("W_BREAKOUT_TREND",     10.0),
            "rsi":       _getfloat("W_BREAKOUT_RSI",       6.0),
            "sr":        _getfloat("W_BREAKOUT_SR",        5.0),
            "iv":        _getfloat("W_BREAKOUT_IV",        10.0),
            "liquidity": _getfloat("W_BREAKOUT_LIQUIDITY", 18.0),
            "event":     _getfloat("W_BREAKOUT_EVENT",     7.0),
            "breakout":  _getfloat("W_BREAKOUT_BREAKOUT",  20.0),
            "squeeze":   _getfloat("W_BREAKOUT_SQUEEZE",   8.0),
            "sector":    _getfloat("W_BREAKOUT_SECTOR",    10.0),
            "pc":        _getfloat("W_BREAKOUT_PC",        6.0),
        },
        "squeeze": {
            # Compression + cheap IV + liquidity are the thesis.
            "trend":     _getfloat("W_SQUEEZE_TREND",     8.0),
            "rsi":       _getfloat("W_SQUEEZE_RSI",       5.0),
            "sr":        _getfloat("W_SQUEEZE_SR",        5.0),
            "iv":        _getfloat("W_SQUEEZE_IV",        16.0),
            "liquidity": _getfloat("W_SQUEEZE_LIQUIDITY", 18.0),
            "event":     _getfloat("W_SQUEEZE_EVENT",     7.0),
            "breakout":  _getfloat("W_SQUEEZE_BREAKOUT",  12.0),
            "squeeze":   _getfloat("W_SQUEEZE_SQUEEZE",   20.0),
            "sector":    _getfloat("W_SQUEEZE_SECTOR",    5.0),
            "pc":        _getfloat("W_SQUEEZE_PC",        4.0),
        },
    })

    # -------------------- v2 strategy overlays --------------------
    # Bollinger-squeeze detector. `bb_period`/`bb_stddev` are the standard
    # (20,2) band definition. `bb_squeeze_pctl` is the percentile (0..100) in
    # the lookback window below which bandwidth is considered "squeezed"; a
    # lower number = rarer / more extreme compression required.
    bb_period: int = _getint("BB_PERIOD", 20)
    bb_stddev: float = _getfloat("BB_STDDEV", 2.0)
    bb_lookback: int = _getint("BB_LOOKBACK", 120)
    bb_squeeze_pctl: float = _getfloat("BB_SQUEEZE_PCTL", 15.0)

    # Breakout continuation detector. We look at the last `lookback` DAILY
    # bars (excluding today) for the reference high/low. `vol_min_ratio` is
    # the minimum today_volume / 20d_avg_volume we require before awarding
    # a full breakout score — true continuation breaks usually come with
    # >= 1.5x average daily volume.
    breakout_lookback: int = _getint("BREAKOUT_LOOKBACK", 20)
    breakout_vol_min_ratio: float = _getfloat("BREAKOUT_VOL_MIN_RATIO", 1.3)

    # Sector relative-strength window. 20 trading days ≈ 1 month of rolling
    # price action, which is long enough to smooth single-day noise and
    # short enough that sector leadership changes can be detected.
    sector_rs_window: int = _getint("SECTOR_RS_WINDOW", 20)

    # P/C extremes gate. Treated as *contrarian*: pc_ratio >= ``pc_bullish_extreme``
    # is crowd-fearful (bullish for calls), pc_ratio <= ``pc_bearish_extreme``
    # is crowd-euphoric (bearish for calls / bullish for puts). Ratios in
    # between score ~neutral.
    pc_bullish_extreme: float = _getfloat("PC_BULLISH_EXTREME", 1.4)
    pc_bearish_extreme: float = _getfloat("PC_BEARISH_EXTREME", 0.5)


CONFIG = ScannerConfig()
