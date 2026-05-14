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


def _getfloatlist(name: str, default: str) -> List[float]:
    raw = _getenv(name, default)
    out: List[float] = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(float(part))
        except ValueError:
            continue
    return out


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

    # -------------------- Market-news relevancy scoring (Ollama) --------------
    # When enabled, the /api/market-news endpoint asks a local Ollama model
    # to rate each headline 0-100 for relevance to SPY day-trading. Falls
    # back silently to the keyword heuristic if Ollama is unreachable.
    news_relevancy_enabled: bool = _getbool("NEWS_RELEVANCY_ENABLED", True)
    ollama_base_url: str = _getenv("OLLAMA_BASE_URL", "http://localhost:11434")
    ollama_model: str = _getenv("OLLAMA_MODEL", "qwen2.5:3b")
    ollama_timeout_s: float = float(_getenv("OLLAMA_TIMEOUT_S", "20"))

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

    # -------------------- SPY scalper (5s underlying-led pullback) --------
    # Off by default — flip SCALPER_ENABLED=true to start the SPY feed.
    # Uses its own dedicated IBKR client_id so reqId routing stays clean
    # alongside the scanner / trigger engine.
    scalper_enabled: bool = _getbool("SCALPER_ENABLED", False)
    scalper_autostart: bool = _getbool("SCALPER_AUTOSTART", True)
    scalper_client_id: int = _getint(
        "SCALPER_CLIENT_ID", _getint("IB_CLIENT_ID", 42) + 2
    )
    scalper_symbol: str = _getenv("SCALPER_SYMBOL", "SPY")
    # Buffer sizes for in-memory bar deques.
    scalper_buf_5s: int = _getint("SCALPER_BUF_5S", 720)    # ~1 hour
    scalper_buf_1m: int = _getint("SCALPER_BUF_1M", 240)    # ~4 hours
    scalper_buf_5m: int = _getint("SCALPER_BUF_5M", 156)    # ~2 RTH sessions
    scalper_buf_15m: int = _getint("SCALPER_BUF_15M", 96)   # ~3 RTH sessions

    # --- Signal engine (PR2) ---
    # Strategy switches.
    scalper_impulse_pullback_enabled: bool = _getbool("SCALPER_IMPULSE_PULLBACK_ENABLED", True)
    scalper_breakout_retest_enabled: bool = _getbool("SCALPER_BREAKOUT_RETEST_ENABLED", True)
    scalper_vwap_reclaim_enabled: bool = _getbool("SCALPER_VWAP_RECLAIM_ENABLED", True)
    scalper_vwap_gain_enabled: bool = _getbool("SCALPER_VWAP_GAIN_ENABLED", True)
    scalper_vwap_loss_enabled: bool = _getbool("SCALPER_VWAP_LOSS_ENABLED", True)
    scalper_vwap_band_reversal_enabled: bool = _getbool("SCALPER_VWAP_BAND_REVERSAL_ENABLED", True)
    scalper_vwap_trend_continuation_enabled: bool = _getbool("SCALPER_VWAP_TREND_CONTINUATION_ENABLED", True)
    scalper_vwap_trend_start_enabled: bool = _getbool("SCALPER_VWAP_TREND_START_ENABLED", True)
    scalper_big_candle_enabled: bool = _getbool("SCALPER_BIG_CANDLE_ENABLED", True)
    # Impulse: minimum % move over the last `impulse_lookback_bars` 5s
    # bars to qualify as a leg worth pulling back from.
    scalper_impulse_min_pct: float = _getfloat("SCALPER_IMPULSE_MIN_PCT", 0.0020)  # 0.20%
    scalper_impulse_lookback_bars: int = _getint("SCALPER_IMPULSE_LOOKBACK_BARS", 4)
    # Pullback retracement window (fraction of the impulse leg).
    scalper_pullback_min_pct: float = _getfloat("SCALPER_PULLBACK_MIN_PCT", 0.25)
    scalper_pullback_max_pct: float = _getfloat("SCALPER_PULLBACK_MAX_PCT", 0.45)
    # ARMED state must trigger within this many seconds or we reset.
    scalper_arm_timeout_s: int = _getint("SCALPER_ARM_TIMEOUT_S", 60)
    # Cooldown after a FIRE before we re-arm the same direction.
    scalper_fire_cooldown_s: int = _getint("SCALPER_FIRE_COOLDOWN_S", 30)
    # 5m bias filter: require last 5m close on the right side of an
    # EMA(period). Set period to 0 to disable the filter entirely.
    scalper_bias_ema_period: int = _getint("SCALPER_BIAS_EMA_PERIOD", 20)
    # 5m structure filter: require a recent closed-5m breakout in the
    # trade direction before the 5s pullback engine can arm.
    scalper_structure_filter_enabled: bool = _getbool("SCALPER_STRUCTURE_FILTER_ENABLED", True)
    scalper_structure_lookback_bars: int = _getint("SCALPER_STRUCTURE_LOOKBACK_BARS", 6)
    scalper_structure_break_buffer_pct: float = _getfloat("SCALPER_STRUCTURE_BREAK_BUFFER_PCT", 0.0003)
    scalper_structure_valid_bars: int = _getint("SCALPER_STRUCTURE_VALID_BARS", 6)
    # Big 5s candle continuation: detect a relative range/volume impulse,
    # then enter only after the next 5s candle confirms through its high/low.
    scalper_big_candle_lookback_bars: int = _getint("SCALPER_BIG_CANDLE_LOOKBACK_BARS", 60)
    scalper_big_candle_range_mult: float = _getfloat("SCALPER_BIG_CANDLE_RANGE_MULT", 2.2)
    scalper_big_candle_volume_mult: float = _getfloat("SCALPER_BIG_CANDLE_VOLUME_MULT", 1.8)
    scalper_big_candle_body_min_ratio: float = _getfloat("SCALPER_BIG_CANDLE_BODY_MIN_RATIO", 0.65)
    scalper_big_candle_close_near_extreme_ratio: float = _getfloat("SCALPER_BIG_CANDLE_CLOSE_NEAR_EXTREME_RATIO", 0.20)
    scalper_big_candle_vwap_atr_max_mult: float = _getfloat("SCALPER_BIG_CANDLE_VWAP_ATR_MAX_MULT", 1.5)
    scalper_big_candle_vwap_min_distance_pct: float = _getfloat("SCALPER_BIG_CANDLE_VWAP_MIN_DISTANCE_PCT", 0.0015)
    scalper_big_candle_ema_period_5s: int = _getint("SCALPER_BIG_CANDLE_EMA_PERIOD_5S", 20)
    scalper_big_candle_atr_period_5s: int = _getint("SCALPER_BIG_CANDLE_ATR_PERIOD_5S", 14)
    scalper_big_candle_breakout_buffer_ticks: int = _getint("SCALPER_BIG_CANDLE_BREAKOUT_BUFFER_TICKS", 1)
    scalper_big_candle_tick_size: float = _getfloat("SCALPER_BIG_CANDLE_TICK_SIZE", 0.01)
    scalper_big_candle_timeout_bars: int = _getint("SCALPER_BIG_CANDLE_TIMEOUT_BARS", 1)
    scalper_big_candle_require_structure: bool = _getbool("SCALPER_BIG_CANDLE_REQUIRE_STRUCTURE", False)
    # Breakout-retest: after a 5m structure break, wait for a retest of
    # the broken level and enter on a 5s reclaim/reject.
    scalper_breakout_retest_tolerance_pct: float = _getfloat("SCALPER_BREAKOUT_RETEST_TOLERANCE_PCT", 0.0008)
    scalper_breakout_retest_fail_pct: float = _getfloat("SCALPER_BREAKOUT_RETEST_FAIL_PCT", 0.0012)
    scalper_breakout_retest_timeout_s: int = _getint("SCALPER_BREAKOUT_RETEST_TIMEOUT_S", 300)
    # VWAP reclaim/reject: require an adverse VWAP pierce, then a 5s
    # reclaim/reject. Structure confirmation is optional for this module.
    scalper_vwap_reclaim_min_excursion_pct: float = _getfloat("SCALPER_VWAP_RECLAIM_MIN_EXCURSION_PCT", 0.0004)
    scalper_vwap_reclaim_buffer_pct: float = _getfloat("SCALPER_VWAP_RECLAIM_BUFFER_PCT", 0.0001)
    scalper_vwap_reclaim_timeout_s: int = _getint("SCALPER_VWAP_RECLAIM_TIMEOUT_S", 120)
    scalper_vwap_reclaim_require_structure: bool = _getbool("SCALPER_VWAP_RECLAIM_REQUIRE_STRUCTURE", False)
    # VWAP gain: long a direct cross from below VWAP to above VWAP.
    scalper_vwap_gain_buffer_pct: float = _getfloat("SCALPER_VWAP_GAIN_BUFFER_PCT", 0.0001)
    scalper_vwap_gain_min_prior_distance_pct: float = _getfloat("SCALPER_VWAP_GAIN_MIN_PRIOR_DISTANCE_PCT", 0.0001)
    scalper_vwap_gain_min_body_ratio: float = _getfloat("SCALPER_VWAP_GAIN_MIN_BODY_RATIO", 0.50)
    scalper_vwap_gain_require_structure: bool = _getbool("SCALPER_VWAP_GAIN_REQUIRE_STRUCTURE", False)
    # VWAP loss: short a direct cross from above VWAP to below VWAP.
    scalper_vwap_loss_buffer_pct: float = _getfloat("SCALPER_VWAP_LOSS_BUFFER_PCT", 0.0001)
    scalper_vwap_loss_min_prior_distance_pct: float = _getfloat("SCALPER_VWAP_LOSS_MIN_PRIOR_DISTANCE_PCT", 0.0001)
    scalper_vwap_loss_min_body_ratio: float = _getfloat("SCALPER_VWAP_LOSS_MIN_BODY_RATIO", 0.50)
    scalper_vwap_loss_require_structure: bool = _getbool("SCALPER_VWAP_LOSS_REQUIRE_STRUCTURE", False)
    # 1m VWAP session band reversal: long when a closed 1m candle crosses
    # upward through the lower VWAP band, short when it crosses downward
    # through the upper VWAP band. Bands are session VWAP +/- weighted
    # standard deviation * multiplier.
    scalper_vwap_band_reversal_band_mult: float = _getfloat("SCALPER_VWAP_BAND_REVERSAL_BAND_MULT", 1.25)
    scalper_vwap_band_reversal_buffer_pct: float = _getfloat("SCALPER_VWAP_BAND_REVERSAL_BUFFER_PCT", 0.0)
    scalper_vwap_band_reversal_buffer_cents: float = _getfloat(
        "SCALPER_VWAP_BAND_REVERSAL_RECLAIM_BUFFER_CENTS",
        _getfloat("SCALPER_VWAP_BAND_REVERSAL_BUFFER_CENTS", 0.03),
    )
    scalper_vwap_band_reversal_min_prior_distance_pct: float = _getfloat("SCALPER_VWAP_BAND_REVERSAL_MIN_PRIOR_DISTANCE_PCT", 0.0)
    scalper_vwap_band_reversal_min_prior_distance_cents: float = _getfloat("SCALPER_VWAP_BAND_REVERSAL_MIN_PRIOR_DISTANCE_CENTS", 0.05)
    scalper_vwap_band_reversal_min_prior_atr_mult: float = _getfloat(
        "SCALPER_VWAP_BAND_REVERSAL_MIN_PRIOR_DISTANCE_ATR_MULT",
        _getfloat("SCALPER_VWAP_BAND_REVERSAL_MIN_PRIOR_ATR_MULT", 0.15),
    )
    scalper_vwap_band_reversal_atr_period_1m: int = _getint("SCALPER_VWAP_BAND_REVERSAL_ATR_PERIOD_1M", 14)
    scalper_vwap_band_reversal_min_body_ratio: float = _getfloat("SCALPER_VWAP_BAND_REVERSAL_MIN_BODY_RATIO", 0.35)
    scalper_vwap_band_reversal_min_session_bars: int = _getint("SCALPER_VWAP_BAND_REVERSAL_MIN_SESSION_BARS", 15)
    scalper_vwap_band_reversal_min_reward_to_vwap_r: float = _getfloat("SCALPER_MIN_REWARD_TO_VWAP_R", 0.80)
    scalper_vwap_band_reversal_min_band_width_points: float = _getfloat(
        "SCALPER_MIN_VWAP_BAND_WIDTH_POINTS",
        _getfloat("SCALPER_MIN_VWAP_BAND_WIDTH_CENTS", 0.25),
    )
    scalper_vwap_band_reversal_require_body_direction: bool = _getbool("SCALPER_VWAP_BAND_REVERSAL_REQUIRE_BODY_DIRECTION", True)
    scalper_vwap_band_reversal_require_strong_close: bool = _getbool("SCALPER_VWAP_BAND_REVERSAL_REQUIRE_STRONG_CLOSE", True)
    scalper_vwap_band_reversal_min_close_location: float = _getfloat("SCALPER_VWAP_BAND_REVERSAL_MIN_CLOSE_LOCATION", 0.60)
    scalper_vwap_band_reversal_require_structure: bool = _getbool("SCALPER_VWAP_BAND_REVERSAL_REQUIRE_STRUCTURE", False)
    scalper_vwap_band_reversal_require_regime_filter: bool = _getbool(
        "SCALPER_VWAP_BAND_REVERSAL_REQUIRE_TREND_FILTER",
        _getbool("SCALPER_VWAP_BAND_REVERSAL_REQUIRE_REGIME_FILTER", True),
    )
    scalper_vwap_band_reversal_require_vwap_slope_filter: bool = _getbool("SCALPER_VWAP_BAND_REVERSAL_REQUIRE_VWAP_SLOPE_FILTER", True)
    scalper_vwap_band_reversal_max_vwap_slope_pct: float = _getfloat("SCALPER_VWAP_BAND_REVERSAL_MAX_VWAP_SLOPE_PCT", 0.03)
    scalper_vwap_band_reversal_require_ema_filter: bool = _getbool("SCALPER_VWAP_BAND_REVERSAL_REQUIRE_EMA_FILTER", True)
    scalper_vwap_band_reversal_fast_ema: int = _getint("SCALPER_VWAP_BAND_REVERSAL_FAST_EMA", 9)
    scalper_vwap_band_reversal_slow_ema: int = _getint("SCALPER_VWAP_BAND_REVERSAL_SLOW_EMA", 21)
    scalper_vwap_band_reversal_ema_separation_min_pct: float = _getfloat("SCALPER_VWAP_BAND_REVERSAL_EMA_SEPARATION_MIN_PCT", 0.0002)
    scalper_vwap_band_reversal_trend_lookback_bars: int = _getint("SCALPER_VWAP_BAND_REVERSAL_TREND_LOOKBACK_BARS", 3)
    scalper_vwap_band_reversal_seed_history: bool = _getbool("SCALPER_VWAP_BAND_REVERSAL_SEED_HISTORY", True)
    scalper_vwap_band_reversal_history_duration: str = _getenv("SCALPER_VWAP_BAND_REVERSAL_HISTORY_DURATION", "1 D")
    # Stop tuning for Module 1 (vwap_band_reversal). When unset, the
    # strategy falls back to the global SCALPER_STOP_BUFFER_* values.
    # Lookback >= 2 anchors the structural stop to the swing extreme
    # over the last N 1m bars instead of just the firing bar's wick.
    scalper_vwap_band_reversal_stop_buffer_points: float = _getfloat(
        "SCALPER_VWAP_BAND_REVERSAL_STOP_BUFFER_POINTS",
        _getfloat("SCALPER_VWAP_BAND_REVERSAL_STOP_BUFFER_CENTS", -1.0),
    )
    scalper_vwap_band_reversal_stop_buffer_atr_mult: float = _getfloat(
        "SCALPER_VWAP_BAND_REVERSAL_STOP_BUFFER_ATR_MULT", -1.0,
    )
    scalper_vwap_band_reversal_stop_lookback_bars: int = _getint(
        "SCALPER_VWAP_BAND_REVERSAL_STOP_LOOKBACK_BARS", 3,
    )
    # Strategy 2: 1m VWAP/EMA trend continuation. POINTS means decimal
    # SPY points, e.g. 0.05 = five cents.
    scalper_macro_trend_enabled: bool = _getbool("SCALPER_MACRO_TREND_ENABLED", True)
    scalper_macro_trend_use_15m_confirmation: bool = _getbool("SCALPER_MACRO_TREND_USE_15M_CONFIRMATION", True)
    scalper_macro_trend_5m_fast_ema: int = _getint("SCALPER_MACRO_TREND_5M_FAST_EMA", 9)
    scalper_macro_trend_5m_mid_ema: int = _getint("SCALPER_MACRO_TREND_5M_MID_EMA", 21)
    scalper_macro_trend_5m_slow_ema: int = _getint("SCALPER_MACRO_TREND_5M_SLOW_EMA", 50)
    scalper_macro_trend_15m_fast_ema: int = _getint("SCALPER_MACRO_TREND_15M_FAST_EMA", 9)
    scalper_macro_trend_15m_slow_ema: int = _getint("SCALPER_MACRO_TREND_15M_SLOW_EMA", 21)
    scalper_macro_trend_min_5m_session_bars: int = _getint("SCALPER_MACRO_TREND_MIN_5M_SESSION_BARS", 12)
    scalper_macro_trend_min_15m_session_bars: int = _getint("SCALPER_MACRO_TREND_MIN_15M_SESSION_BARS", 4)
    # Slope and close-count windows bumped per the macro-trend
    # stability upgrade (30-min slope, 4 of last 5 closes, 6-bar
    # structure window).
    scalper_macro_trend_vwap_slope_lookback_bars: int = _getint("SCALPER_MACRO_TREND_VWAP_SLOPE_LOOKBACK_BARS", 6)
    scalper_macro_trend_min_vwap_slope_points: float = _getfloat("SCALPER_MACRO_TREND_MIN_VWAP_SLOPE_POINTS", 0.03)
    scalper_macro_trend_min_ema_separation_points: float = _getfloat("SCALPER_MACRO_TREND_MIN_EMA_SEPARATION_POINTS", 0.03)
    scalper_macro_trend_required_5m_closes_above_below_vwap: int = _getint("SCALPER_MACRO_TREND_REQUIRED_5M_CLOSES_ABOVE_BELOW_VWAP", 4)
    scalper_macro_trend_5m_closes_lookback: int = _getint("SCALPER_MACRO_TREND_5M_CLOSES_LOOKBACK", 5)
    scalper_macro_trend_5m_structure_lookback_bars: int = _getint("SCALPER_MACRO_TREND_5M_STRUCTURE_LOOKBACK_BARS", 6)
    scalper_macro_trend_score_threshold: int = _getint("SCALPER_MACRO_TREND_SCORE_THRESHOLD", 5)
    # ATR normalization (new — per macro-trend upgrade review).
    scalper_macro_trend_use_atr_normalized_thresholds: bool = _getbool(
        "SCALPER_MACRO_TREND_USE_ATR_NORMALIZED_THRESHOLDS", True,
    )
    scalper_macro_trend_atr_period_5m: int = _getint(
        "SCALPER_MACRO_TREND_ATR_PERIOD_5M", 14,
    )
    scalper_macro_trend_min_vwap_slope_atr_mult: float = _getfloat(
        "SCALPER_MACRO_TREND_MIN_VWAP_SLOPE_ATR_MULT", 0.20,
    )
    scalper_macro_trend_min_ema9_21_sep_atr_mult: float = _getfloat(
        "SCALPER_MACRO_TREND_MIN_EMA9_21_SEP_ATR_MULT", 0.08,
    )
    scalper_macro_trend_min_ema21_50_sep_atr_mult: float = _getfloat(
        "SCALPER_MACRO_TREND_MIN_EMA21_50_SEP_ATR_MULT", 0.12,
    )
    # Stateful regime FSM (new). Hysteresis via separate ENTER/EXIT
    # scores, plus consecutive-bars confirmation in both directions.
    scalper_macro_trend_enter_score: int = _getint(
        "SCALPER_MACRO_TREND_ENTER_SCORE", 5,
    )
    scalper_macro_trend_exit_score: int = _getint(
        "SCALPER_MACRO_TREND_EXIT_SCORE", 3,
    )
    scalper_macro_trend_confirm_bars: int = _getint(
        "SCALPER_MACRO_TREND_CONFIRM_BARS", 2,
    )
    scalper_macro_trend_exit_confirm_bars: int = _getint(
        "SCALPER_MACRO_TREND_EXIT_CONFIRM_BARS", 2,
    )
    scalper_macro_trend_score_smoothing_bars: int = _getint(
        "SCALPER_MACRO_TREND_SCORE_SMOOTHING_BARS", 3,
    )
    scalper_macro_trend_score_smoothing_method: str = _getenv(
        "SCALPER_MACRO_TREND_SCORE_SMOOTHING_METHOD", "median",
    )
    # Structure: prefer close-break + ATR buffer over wick-break.
    scalper_macro_trend_structure_use_close_break: bool = _getbool(
        "SCALPER_MACRO_TREND_STRUCTURE_USE_CLOSE_BREAK", True,
    )
    scalper_macro_trend_structure_break_buffer_atr_mult: float = _getfloat(
        "SCALPER_MACRO_TREND_STRUCTURE_BREAK_BUFFER_ATR_MULT", 0.05,
    )
    # 15m: "always_required" (legacy) | "confirm_or_contradict" (new).
    scalper_macro_trend_15m_mode: str = _getenv(
        "SCALPER_MACRO_TREND_15M_MODE", "confirm_or_contradict",
    )
    scalper_vwap_trend_continuation_require_macro_trend: bool = _getbool("SCALPER_VWAP_TREND_CONTINUATION_REQUIRE_MACRO_TREND", True)
    scalper_vwap_trend_continuation_min_session_bars: int = _getint("SCALPER_VWAP_TREND_CONTINUATION_MIN_SESSION_BARS", 15)
    scalper_vwap_trend_continuation_fast_ema: int = _getint("SCALPER_VWAP_TREND_CONTINUATION_FAST_EMA", 9)
    scalper_vwap_trend_continuation_slow_ema: int = _getint("SCALPER_VWAP_TREND_CONTINUATION_SLOW_EMA", 21)
    scalper_vwap_trend_continuation_vwap_slope_lookback_bars: int = _getint("SCALPER_VWAP_TREND_CONTINUATION_VWAP_SLOPE_LOOKBACK_BARS", 4)
    scalper_vwap_trend_continuation_min_vwap_slope_points: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_MIN_VWAP_SLOPE_POINTS", 0.03)
    scalper_vwap_trend_continuation_required_closes_above_below_vwap: int = _getint("SCALPER_VWAP_TREND_CONTINUATION_REQUIRED_CLOSES_ABOVE_BELOW_VWAP", 3)
    scalper_vwap_trend_continuation_closes_lookback: int = _getint("SCALPER_VWAP_TREND_CONTINUATION_CLOSES_LOOKBACK", 4)
    scalper_vwap_trend_continuation_structure_lookback_bars: int = _getint("SCALPER_VWAP_TREND_CONTINUATION_STRUCTURE_LOOKBACK_BARS", 4)
    scalper_vwap_trend_continuation_pullback_lookback_bars: int = _getint("SCALPER_VWAP_TREND_CONTINUATION_PULLBACK_LOOKBACK_BARS", 5)
    scalper_vwap_trend_continuation_pullback_tolerance_points: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_PULLBACK_TOLERANCE_POINTS", 0.05)
    scalper_vwap_trend_continuation_pullback_max_distance_from_vwap_points: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_PULLBACK_MAX_DISTANCE_FROM_VWAP_POINTS", 0.40)
    scalper_vwap_trend_continuation_pullback_max_distance_from_ema21_points: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_PULLBACK_MAX_DISTANCE_FROM_EMA21_POINTS", 0.30)
    scalper_vwap_trend_continuation_require_pullback_touch: bool = _getbool("SCALPER_VWAP_TREND_CONTINUATION_REQUIRE_PULLBACK_TOUCH", True)
    scalper_vwap_trend_continuation_max_break_beyond_vwap_points: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_MAX_BREAK_BEYOND_VWAP_POINTS", 0.08)
    scalper_vwap_trend_continuation_reclaim_buffer_points: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_RECLAIM_BUFFER_POINTS", 0.03)
    scalper_vwap_trend_continuation_min_body_ratio: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_MIN_BODY_RATIO", 0.35)
    scalper_vwap_trend_continuation_min_close_location: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_MIN_CLOSE_LOCATION", 0.60)
    scalper_vwap_trend_continuation_min_ema_separation_points: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_MIN_EMA_SEPARATION_POINTS", 0.03)
    scalper_vwap_trend_continuation_atr_period_1m: int = _getint("SCALPER_VWAP_TREND_CONTINUATION_ATR_PERIOD_1M", 14)
    scalper_vwap_trend_continuation_stop_buffer_points: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_STOP_BUFFER_POINTS", 0.05)
    scalper_vwap_trend_continuation_stop_buffer_atr_mult: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_STOP_BUFFER_ATR_MULT", 0.10)
    scalper_vwap_trend_continuation_min_stop_distance_points: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_MIN_STOP_DISTANCE_POINTS", 0.08)
    scalper_vwap_trend_continuation_max_stop_distance_points: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_MAX_STOP_DISTANCE_POINTS", 0.35)
    scalper_vwap_trend_continuation_target1_r_mult: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_TARGET1_R_MULT", 1.0)
    scalper_vwap_trend_continuation_target2_r_mult: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_TARGET2_R_MULT", 1.5)
    scalper_vwap_trend_continuation_use_recent_extreme_target: bool = _getbool("SCALPER_VWAP_TREND_CONTINUATION_USE_RECENT_EXTREME_TARGET", True)
    scalper_vwap_trend_continuation_fail_fast_seconds: int = _getint("SCALPER_VWAP_TREND_CONTINUATION_FAIL_FAST_SECONDS", 45)
    scalper_vwap_trend_continuation_fail_fast_min_r: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_FAIL_FAST_MIN_R", 0.25)
    scalper_vwap_trend_continuation_max_hold_seconds: int = _getint("SCALPER_VWAP_TREND_CONTINUATION_MAX_HOLD_SECONDS", 120)
    scalper_vwap_trend_continuation_max_distance_from_vwap_points: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_MAX_DISTANCE_FROM_VWAP_POINTS", 1.25)
    scalper_vwap_trend_continuation_max_distance_from_vwap_atr_mult: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_MAX_DISTANCE_FROM_VWAP_ATR_MULT", 6.0)
    scalper_vwap_trend_continuation_require_deep_pullback_when_extended: bool = _getbool("SCALPER_VWAP_TREND_CONTINUATION_REQUIRE_DEEP_PULLBACK_WHEN_EXTENDED", True)
    scalper_vwap_trend_continuation_shallow_pullback_max_vwap_distance_atr: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_SHALLOW_PULLBACK_MAX_VWAP_DISTANCE_ATR", 4.0)
    scalper_vwap_trend_continuation_use_headroom_filter: bool = _getbool("SCALPER_VWAP_TREND_CONTINUATION_USE_HEADROOM_FILTER", True)
    scalper_vwap_trend_continuation_min_headroom_r: float = _getfloat("SCALPER_VWAP_TREND_CONTINUATION_MIN_HEADROOM_R", 0.80)
    scalper_vwap_trend_continuation_headroom_lookback_bars: int = _getint("SCALPER_VWAP_TREND_CONTINUATION_HEADROOM_LOOKBACK_BARS", 20)
    # Live chart-only 1m VWAP/EMA *pressure* (browser). Not strategy gating.
    # Env aliases SCALPER_1M_* match common shorthand.
    scalper_chart_1m_vwap_slope_lookback_bars: int = _getint(
        "SCALPER_CHART_1M_VWAP_SLOPE_LOOKBACK_BARS",
        _getint("SCALPER_1M_TREND_VWAP_SLOPE_LOOKBACK_BARS", 6),
    )
    scalper_chart_1m_closes_lookback: int = _getint(
        "SCALPER_CHART_1M_CLOSES_LOOKBACK",
        _getint("SCALPER_1M_TREND_CLOSES_LOOKBACK", 5),
    )
    scalper_chart_1m_required_closes: int = _getint(
        "SCALPER_CHART_1M_REQUIRED_CLOSES",
        _getint("SCALPER_1M_TREND_REQUIRED_CLOSES", 4),
    )
    scalper_chart_1m_use_atr_thresholds: bool = _getbool(
        "SCALPER_CHART_1M_USE_ATR_THRESHOLDS", True,
    )
    scalper_chart_1m_min_vwap_slope_atr_mult: float = _getfloat(
        "SCALPER_CHART_1M_MIN_VWAP_SLOPE_ATR_MULT", 0.18,
    )
    scalper_chart_1m_min_ema_separation_atr_mult: float = _getfloat(
        "SCALPER_CHART_1M_MIN_EMA_SEPARATION_ATR_MULT", 0.12,
    )
    scalper_chart_1m_min_vwap_slope_points: float = _getfloat(
        "SCALPER_CHART_1M_MIN_VWAP_SLOPE_POINTS", 0.03,
    )
    scalper_chart_1m_min_ema_separation_points: float = _getfloat(
        "SCALPER_CHART_1M_MIN_EMA_SEPARATION_POINTS", 0.03,
    )
    scalper_chart_1m_hysteresis_confirm_bars: int = _getint(
        "SCALPER_CHART_1M_HYSTERESIS_CONFIRM_BARS", 2,
    )
    scalper_chart_1m_hysteresis_bull_entry_score: int = _getint(
        "SCALPER_CHART_1M_HYSTERESIS_BULL_ENTRY_SCORE", 3,
    )
    scalper_chart_1m_hysteresis_bear_entry_score: int = _getint(
        "SCALPER_CHART_1M_HYSTERESIS_BEAR_ENTRY_SCORE", -3,
    )
    scalper_chart_1m_hysteresis_bull_exit_below_score: int = _getint(
        "SCALPER_CHART_1M_HYSTERESIS_BULL_EXIT_BELOW_SCORE", 2,
    )
    scalper_chart_1m_hysteresis_bear_exit_above_score: int = _getint(
        "SCALPER_CHART_1M_HYSTERESIS_BEAR_EXIT_ABOVE_SCORE", -2,
    )
    scalper_chart_1m_freeze_hysteresis_while_forming: bool = _getbool(
        "SCALPER_CHART_1M_FREEZE_HYSTERESIS_WHILE_FORMING", True,
    )
    # Strategy 3: early VWAP/EMA trend start. This catches the first
    # continuation attempt after a fresh 1m EMA cross while the macro
    # detector is leaning but not necessarily fully confirmed.
    scalper_vwap_trend_start_min_session_bars: int = _getint("SCALPER_VWAP_TREND_START_MIN_SESSION_BARS", 15)
    scalper_vwap_trend_start_fast_ema: int = _getint("SCALPER_VWAP_TREND_START_FAST_EMA", 9)
    scalper_vwap_trend_start_slow_ema: int = _getint("SCALPER_VWAP_TREND_START_SLOW_EMA", 21)
    scalper_vwap_trend_start_atr_period_1m: int = _getint("SCALPER_VWAP_TREND_START_ATR_PERIOD_1M", 14)
    scalper_vwap_trend_start_band_mult: float = _getfloat("SCALPER_VWAP_TREND_START_BAND_MULT", 1.0)
    scalper_vwap_trend_start_min_macro_score: float = _getfloat("SCALPER_VWAP_TREND_START_MIN_MACRO_SCORE", 3.0)
    scalper_vwap_trend_start_require_5m_vwap_side: bool = _getbool("SCALPER_VWAP_TREND_START_REQUIRE_5M_VWAP_SIDE", True)
    scalper_vwap_trend_start_cross_lookback_bars: int = _getint("SCALPER_VWAP_TREND_START_CROSS_LOOKBACK_BARS", 15)
    scalper_vwap_trend_start_vwap_slope_lookback_bars: int = _getint("SCALPER_VWAP_TREND_START_VWAP_SLOPE_LOOKBACK_BARS", 4)
    scalper_vwap_trend_start_min_vwap_slope_points: float = _getfloat("SCALPER_VWAP_TREND_START_MIN_VWAP_SLOPE_POINTS", 0.0)
    scalper_vwap_trend_start_min_ema_separation_points: float = _getfloat("SCALPER_VWAP_TREND_START_MIN_EMA_SEPARATION_POINTS", 0.03)
    scalper_vwap_trend_start_required_closes_above_below_vwap: int = _getint("SCALPER_VWAP_TREND_START_REQUIRED_CLOSES_ABOVE_BELOW_VWAP", 2)
    scalper_vwap_trend_start_closes_lookback: int = _getint("SCALPER_VWAP_TREND_START_CLOSES_LOOKBACK", 4)
    scalper_vwap_trend_start_structure_lookback_bars: int = _getint("SCALPER_VWAP_TREND_START_STRUCTURE_LOOKBACK_BARS", 4)
    scalper_vwap_trend_start_pullback_lookback_bars: int = _getint("SCALPER_VWAP_TREND_START_PULLBACK_LOOKBACK_BARS", 6)
    scalper_vwap_trend_start_pullback_tolerance_points: float = _getfloat("SCALPER_VWAP_TREND_START_PULLBACK_TOLERANCE_POINTS", 0.05)
    scalper_vwap_trend_start_max_break_beyond_vwap_points: float = _getfloat("SCALPER_VWAP_TREND_START_MAX_BREAK_BEYOND_VWAP_POINTS", 0.08)
    scalper_vwap_trend_start_reclaim_buffer_points: float = _getfloat("SCALPER_VWAP_TREND_START_RECLAIM_BUFFER_POINTS", 0.03)
    scalper_vwap_trend_start_min_body_ratio: float = _getfloat("SCALPER_VWAP_TREND_START_MIN_BODY_RATIO", 0.35)
    scalper_vwap_trend_start_min_close_location: float = _getfloat("SCALPER_VWAP_TREND_START_MIN_CLOSE_LOCATION", 0.60)
    scalper_vwap_trend_start_stop_buffer_points: float = _getfloat("SCALPER_VWAP_TREND_START_STOP_BUFFER_POINTS", 0.05)
    scalper_vwap_trend_start_stop_buffer_atr_mult: float = _getfloat("SCALPER_VWAP_TREND_START_STOP_BUFFER_ATR_MULT", 0.0)
    scalper_vwap_trend_start_use_support_stop: bool = _getbool("SCALPER_VWAP_TREND_START_USE_SUPPORT_STOP", True)
    scalper_vwap_trend_start_min_stop_distance_points: float = _getfloat("SCALPER_VWAP_TREND_START_MIN_STOP_DISTANCE_POINTS", 0.08)
    scalper_vwap_trend_start_max_stop_distance_points: float = _getfloat("SCALPER_VWAP_TREND_START_MAX_STOP_DISTANCE_POINTS", 0.45)
    scalper_vwap_trend_start_target1_r_mult: float = _getfloat("SCALPER_VWAP_TREND_START_TARGET1_R_MULT", 1.0)
    scalper_vwap_trend_start_target2_r_mult: float = _getfloat("SCALPER_VWAP_TREND_START_TARGET2_R_MULT", 1.5)
    scalper_vwap_trend_start_use_band_target: bool = _getbool("SCALPER_VWAP_TREND_START_USE_BAND_TARGET", True)
    scalper_vwap_trend_start_fail_fast_seconds: int = _getint("SCALPER_VWAP_TREND_START_FAIL_FAST_SECONDS", 45)
    scalper_vwap_trend_start_fail_fast_min_r: float = _getfloat("SCALPER_VWAP_TREND_START_FAIL_FAST_MIN_R", 0.25)
    scalper_vwap_trend_start_max_hold_seconds: int = _getint("SCALPER_VWAP_TREND_START_MAX_HOLD_SECONDS", 120)
    # Native IBKR 1m chart bars. When enabled, completed 1m candles come
    # from reqHistoricalData(..., barSize="1 min", keepUpToDate=True)
    # instead of being locally rolled up from 5s real-time bars.
    scalper_native_1m_bars_enabled: bool = _getbool("SCALPER_NATIVE_1M_BARS_ENABLED", True)
    scalper_native_1m_duration: str = _getenv("SCALPER_NATIVE_1M_DURATION", "1 D")
    scalper_native_1m_use_rth: bool = _getbool("SCALPER_NATIVE_1M_USE_RTH", True)
    # Live 1m chart: include pre-market / after-hours candles. When True and
    # native 1m streaming is enabled, the feed uses IB useRTH=False so candles
    # exist outside 09:30–16:00 ET (requires appropriate market data).
    scalper_chart_extended_hours: bool = _getbool("SCALPER_CHART_EXTENDED_HOURS", True)
    scalper_1m_backfill_enabled: bool = _getbool("SCALPER_1M_BACKFILL_ENABLED", True)
    scalper_1m_backfill_interval_seconds: float = _getfloat("SCALPER_1M_BACKFILL_INTERVAL_SECONDS", 20.0)
    scalper_1m_backfill_max_lookback_minutes: int = _getint("SCALPER_1M_BACKFILL_MAX_LOOKBACK_MINUTES", 45)
    # Live 1m chart volume-by-price overlay. Tick prints update this in
    # real time; cached 1m bars seed an approximate profile on restart.
    scalper_volume_profile_enabled: bool = _getbool("SCALPER_VOLUME_PROFILE_ENABLED", True)
    scalper_volume_profile_bin_size_points: float = _getfloat(
        "SCALPER_VOLUME_PROFILE_BIN_SIZE_POINTS", 0.05
    )
    scalper_volume_profile_value_area_pct: float = _getfloat(
        "SCALPER_VOLUME_PROFILE_VALUE_AREA_PCT", 0.70
    )
    scalper_volume_profile_rth_only: bool = _getbool(
        "SCALPER_VOLUME_PROFILE_RTH_ONLY", True
    )
    scalper_volume_profile_fallback_to_chart_session: bool = _getbool(
        "SCALPER_VOLUME_PROFILE_FALLBACK_TO_CHART_SESSION", True
    )
    scalper_volume_profile_seed_from_bars: bool = _getbool(
        "SCALPER_VOLUME_PROFILE_SEED_FROM_BARS", True
    )
    scalper_volume_profile_max_bins: int = _getint("SCALPER_VOLUME_PROFILE_MAX_BINS", 180)
    # Time-of-day gate (RTH only, with first/last skip in minutes).
    scalper_rth_only: bool = _getbool("SCALPER_RTH_ONLY", True)
    scalper_skip_first_n_minutes: int = _getint("SCALPER_SKIP_FIRST_N_MINUTES", 0)
    scalper_skip_last_n_minutes: int = _getint("SCALPER_SKIP_LAST_N_MINUTES", 5)

    # --- Risk caps (alerts-only mode; PR3 will hook P&L caps too) ---
    scalper_max_alerts_per_day: int = _getint("SCALPER_MAX_ALERTS_PER_DAY", 30)
    scalper_max_consecutive_alerts: int = _getint("SCALPER_MAX_CONSECUTIVE_ALERTS", 5)
    scalper_lockout_minutes: int = _getint("SCALPER_LOCKOUT_MINUTES", 15)

    # --- Contract picker ---
    # 0DTE by default; raise to 1 for "today or next session" if 0DTE
    # is unavailable for the symbol on a given day.
    scalper_dte_target: int = _getint("SCALPER_DTE_TARGET", 0)
    scalper_dte_max: int = _getint("SCALPER_DTE_MAX", 1)

    # --- Persistence (PR4) ---
    # When True (default), every 1m / 5m bar, alert, and position
    # lifecycle event is written to ``cache.db`` so the scalper can
    # cleanly resume after a crash or restart. On boot, the feed/engine/
    # trader pre-populate their in-memory state from today's persisted
    # rows so the chart, alert log and open positions survive a reboot.
    scalper_persistence_enabled: bool = _getbool("SCALPER_PERSISTENCE_ENABLED", True)
    scalper_option_tick_wait_s: float = _getfloat("SCALPER_OPTION_TICK_WAIT_S", 8.0)
    scalper_option_snapshot_retries: int = _getint("SCALPER_OPTION_SNAPSHOT_RETRIES", 2)
    scalper_option_snapshot_retry_delay_s: float = _getfloat("SCALPER_OPTION_SNAPSHOT_RETRY_DELAY_S", 1.0)
    scalper_option_prewarm_enabled: bool = _getbool("SCALPER_OPTION_PREWARM_ENABLED", True)
    scalper_option_prewarm_interval_s: float = _getfloat("SCALPER_OPTION_PREWARM_INTERVAL_S", 15.0)
    scalper_option_cache_ttl_s: float = _getfloat("SCALPER_OPTION_CACHE_TTL_S", 30.0)
    scalper_option_cache_max_underlying_drift_pct: float = _getfloat(
        "SCALPER_OPTION_CACHE_MAX_UNDERLYING_DRIFT_PCT",
        0.0015,
    )
    scalper_option_max_spread_pct: float = _getfloat(
        "SCALPER_OPTION_MAX_SPREAD_PCT",
        _getfloat("MAX_OPTION_SPREAD_PCT", 0.08),
    )
    scalper_option_max_spread_cents: float = _getfloat("SCALPER_OPTION_MAX_SPREAD_CENTS", 0.05)
    scalper_option_min_volume: int = _getint("SCALPER_OPTION_MIN_VOLUME", 0)
    scalper_option_min_open_interest: int = _getint("SCALPER_OPTION_MIN_OPEN_INTEREST", 100)
    scalper_option_delta_min: float = _getfloat("SCALPER_OPTION_DELTA_MIN", 0.0)
    scalper_option_delta_max: float = _getfloat("SCALPER_OPTION_DELTA_MAX", 1.0)
    scalper_option_selection_mode: str = _getenv("SCALPER_OPTION_SELECTION_MODE", "delta")
    scalper_option_target_delta: float = _getfloat("SCALPER_OPTION_TARGET_DELTA", 0.50)
    scalper_option_strike_candidates: int = _getint("SCALPER_OPTION_STRIKE_CANDIDATES", 6)
    scalper_option_max_strike_drift_pct: float = _getfloat(
        "SCALPER_OPTION_MAX_STRIKE_DRIFT_PCT",
        0.01,
    )

    # --- PR3 paper-trader ---
    # Master switch — alerts only when False, real (paper) orders when True.
    scalper_trade_enabled: bool = _getbool("SCALPER_TRADE_ENABLED", False)
    # Graceful app shutdown policy. When False, open IBKR option
    # positions are left untouched if FastAPI/TWS client is stopped.
    # App-managed SL/TP/trailing will be inactive until the app is
    # restarted, so use broker-side/manual monitoring for real money.
    scalper_close_positions_on_shutdown: bool = _getbool(
        "SCALPER_CLOSE_POSITIONS_ON_SHUTDOWN", False
    )
    # Default contract qty per fire.
    scalper_trade_qty: int = _getint("SCALPER_TRADE_QTY", 1)
    # Risk-based sizing for scalps. When enabled and option delta is
    # available, contracts = floor(max_risk / estimated risk per contract),
    # capped by ``SCALPER_MAX_TRADE_CONTRACTS``. Falls back to
    # ``SCALPER_TRADE_QTY`` when risk cannot be estimated.
    scalper_risk_sizing_enabled: bool = _getbool("SCALPER_RISK_SIZING_ENABLED", True)
    scalper_max_risk_per_trade_usd: float = _getfloat("SCALPER_MAX_RISK_PER_TRADE_USD", 15.0)
    scalper_max_trade_contracts: int = _getint("SCALPER_MAX_TRADE_CONTRACTS", 3)
    # Manual chart BUY qty cap (independent of ``scalper_max_trade_contracts``).
    scalper_manual_max_trade_contracts: int = _getint(
        "SCALPER_MANUAL_MAX_TRADE_CONTRACTS", 10
    )
    scalper_manual_strike_picker_count: int = _getint(
        "SCALPER_MANUAL_STRIKE_PICKER_COUNT", 31
    )
    scalper_manual_strike_picker_max_drift_pct: float = _getfloat(
        "SCALPER_MANUAL_STRIKE_PICKER_MAX_DRIFT_PCT", 0.03
    )
    # Manual chart BUY: initial SPY stop / TP are entry ± this many points.
    # Must not be 0 — placing both at entry makes the next 5s bar hit the stop immediately.
    scalper_manual_default_level_points: float = _getfloat(
        "SCALPER_MANUAL_DEFAULT_LEVEL_POINTS", 0.40
    )
    # Manual trail-stop ARM threshold (R-multiples of leg.initial_R).
    # When a leg's MFE crosses this multiple of R *and* trailing is
    # enabled (manual_trail_swings=True), the trail flips on BEFORE
    # target1 is hit so the swing/R-lock/chandelier candidates can
    # ratchet the stop up while the trade is still developing. Set to
    # 0 to disable early-arm and revert to the legacy "trail only
    # activates on TP touch" behaviour.
    scalper_manual_trail_arm_at_r: float = _getfloat(
        "SCALPER_MANUAL_TRAIL_ARM_AT_R", 0.50,
    )
    # Manual chart orders are app-managed: the app must stay connected
    # and keep receiving 5s SPY bars to trigger chart SL/TP exits.
    scalper_manual_block_if_spy_feed_stale: bool = _getbool(
        "SCALPER_MANUAL_BLOCK_IF_SPY_FEED_STALE", True,
    )
    scalper_manual_max_spy_feed_age_seconds: float = _getfloat(
        "SCALPER_MANUAL_MAX_SPY_FEED_AGE_SECONDS", 10.0,
    )
    scalper_manual_block_if_ibkr_disconnected: bool = _getbool(
        "SCALPER_MANUAL_BLOCK_IF_IBKR_DISCONNECTED", True,
    )
    scalper_manual_flatten_on_engine_error: bool = _getbool(
        "SCALPER_MANUAL_FLATTEN_ON_ENGINE_ERROR", False,
    )
    scalper_risk_sizing_fallback_delta: float = _getfloat("SCALPER_RISK_SIZING_FALLBACK_DELTA", 0.60)
    # Limit reprice loop. Automated entries default to mid+offset; manual
    # chart buys can use an ask-based marketable limit via
    # SCALPER_MANUAL_ENTRY_PRICE_MODE=ask.
    scalper_entry_reprice_seconds: float = _getfloat("SCALPER_ENTRY_REPRICE_SECONDS", 2.0)
    scalper_max_reprice_attempts: int = _getint("SCALPER_MAX_REPRICE_ATTEMPTS", 4)
    scalper_option_entry_limit_offset_cents: float = _getfloat("SCALPER_OPTION_ENTRY_LIMIT_OFFSET_CENTS", 0.02)
    scalper_manual_entry_price_mode: str = _getenv(
        "SCALPER_MANUAL_ENTRY_PRICE_MODE", "ask"
    )
    scalper_option_max_fill_wait_seconds: float = _getfloat("SCALPER_OPTION_MAX_FILL_WAIT_SECONDS", 2.0)
    # How long the trader waits for a market-close fill before giving
    # up. On timeout the order is cancelled and the position state is
    # left UNCHANGED (no phantom realized P&L, no orphan close). The
    # next 5s bar will retry naturally for automated exits; manual
    # closes will surface the unfilled status to the API caller.
    scalper_close_fill_timeout_seconds: float = _getfloat(
        "SCALPER_CLOSE_FILL_TIMEOUT_SECONDS", 5.0,
    )
    # Underlying-led SL/TP confirmation modes:
    # - "touch": legacy behavior, a 5s high/low touch fires the exit.
    # - "close": safer behavior, the 5s close must confirm beyond the level.
    # ``SCALPER_UNDERLYING_EXIT_TRIGGER_MODE`` is kept as a back-compat
    # default. New configs can split stops and targets independently.
    scalper_underlying_exit_trigger_mode: str = _getenv(
        "SCALPER_UNDERLYING_EXIT_TRIGGER_MODE",
        "touch",
    )
    scalper_underlying_stop_trigger_mode: str = _getenv(
        "SCALPER_UNDERLYING_STOP_TRIGGER_MODE",
        scalper_underlying_exit_trigger_mode,
    )
    scalper_underlying_target_trigger_mode: str = _getenv(
        "SCALPER_UNDERLYING_TARGET_TRIGGER_MODE",
        "touch",
    )

    # ----- Fibonacci retracement overlay on the live 1m chart -----
    # The fib levels are extracted from the most recent significant
    # swing on the SOURCE timeframe (15m by default). 15m gives swings
    # ~30-80c on SPY, which sit within 1-3R of a typical 0DTE scalp;
    # 1h swings ($1.50+) are usually too far to interact. Override
    # to "1h" if you want macro-context only.
    scalper_fib_enabled: bool = _getbool("SCALPER_FIB_ENABLED", True)
    scalper_fib_source_timeframe: str = _getenv(
        "SCALPER_FIB_SOURCE_TIMEFRAME", "15m",   # Back-compat fallback.
    )
    # Number of source-timeframe bars to scan for the swing high/low.
    # 10 × 15m = 2.5 hours; 6 × 1h = 6 hours.
    scalper_fib_primary_timeframe: str = _getenv(
        "SCALPER_FIB_PRIMARY_TIMEFRAME",
        _getenv("SCALPER_FIB_SOURCE_TIMEFRAME", "5m"),
    )
    scalper_fib_context_timeframe: str = _getenv("SCALPER_FIB_CONTEXT_TIMEFRAME", "15m")
    scalper_fib_lookback_bars: int = _getint("SCALPER_FIB_LOOKBACK_BARS", 20)
    # Comma-separated retracement percentages. Defaults cover the
    # canonical 0/23.6/38.2/50/61.8/78.6/100 set; 127.2 + 161.8 give
    # the standard upside extensions if you want them.
    scalper_fib_levels: str = _getenv(
        "SCALPER_FIB_LEVELS",
        "38.2,50,61.8,78.6",
    )
    scalper_fib_show_anchors: bool = _getbool("SCALPER_FIB_SHOW_ANCHORS", False)
    scalper_fib_show_23_6: bool = _getbool("SCALPER_FIB_SHOW_23_6", False)
    scalper_fib_use_pivots: bool = _getbool("SCALPER_FIB_USE_PIVOTS", True)
    scalper_fib_pivot_left_bars: int = _getint("SCALPER_FIB_PIVOT_LEFT_BARS", 2)
    scalper_fib_pivot_right_bars: int = _getint("SCALPER_FIB_PIVOT_RIGHT_BARS", 2)
    # When a wide-range outside bar satisfies BOTH "lowest low among
    # neighbours" AND "highest high among neighbours", how to resolve
    # the ambiguity:
    #   - "by_close" (default) — close above midpoint => bullish tail
    #     (pivot LOW); close below midpoint => bearish tail (pivot
    #     HIGH); close exactly at midpoint => drop both. Preserves the
    #     pivot information using the bar's directional bias.
    #   - "skip" — drop both; treat the bar as not-a-pivot. Conservative;
    #     a wide outside bar isn't a clean swing point anyway.
    #   - "both" — emit both (legacy behaviour). Can confuse swing
    #     selection because the same bar appears twice with opposite
    #     kinds.
    scalper_fib_pivot_collision_mode: str = _getenv(
        "SCALPER_FIB_PIVOT_COLLISION_MODE", "by_close",
    )
    scalper_fib_min_swing_points: float = _getfloat("SCALPER_FIB_MIN_SWING_POINTS", 1.0)
    scalper_fib_min_swing_atr_mult: float = _getfloat("SCALPER_FIB_MIN_SWING_ATR_MULT", 2.5)
    scalper_fib_use_macro_direction: bool = _getbool("SCALPER_FIB_USE_MACRO_DIRECTION", True)
    scalper_fib_allow_countertrend_in_neutral: bool = _getbool(
        "SCALPER_FIB_ALLOW_COUNTERTREND_IN_NEUTRAL", True,
    )
    scalper_fib_invalidate_if_breaks_100: bool = _getbool(
        "SCALPER_FIB_INVALIDATE_IF_BREAKS_100", True,
    )
    scalper_fib_max_swing_age_bars: int = _getint("SCALPER_FIB_MAX_SWING_AGE_BARS", 12)
    scalper_fib_max_extension_beyond_zero_points: float = _getfloat(
        "SCALPER_FIB_MAX_EXTENSION_BEYOND_ZERO_POINTS", 0.50,
    )
    # Stateful chart Fib: persist swings until buffered invalidation or confirmed replace.
    scalper_fib_stateful: bool = _getbool("SCALPER_FIB_STATEFUL", True)
    scalper_fib_min_display_bars: int = _getint("SCALPER_FIB_MIN_DISPLAY_BARS", 6)
    scalper_fib_stale_grace_bars: int = _getint("SCALPER_FIB_STALE_GRACE_BARS", 4)
    scalper_fib_replacement_confirm_bars: int = _getint(
        "SCALPER_FIB_REPLACEMENT_CONFIRM_BARS", 2,
    )
    scalper_fib_replacement_min_quality_improvement: float = _getfloat(
        "SCALPER_FIB_REPLACEMENT_MIN_QUALITY_IMPROVEMENT", 1.0,
    )
    scalper_fib_macro_alignment_quality_bonus: float = _getfloat(
        "SCALPER_FIB_MACRO_ALIGNMENT_QUALITY_BONUS", 2.0,
    )
    scalper_fib_invalidation_use_close: bool = _getbool(
        "SCALPER_FIB_INVALIDATION_USE_CLOSE", True,
    )
    scalper_fib_invalidation_buffer_points: float = _getfloat(
        "SCALPER_FIB_INVALIDATION_BUFFER_POINTS", 0.10,
    )
    scalper_fib_invalidation_buffer_atr_mult: float = _getfloat(
        "SCALPER_FIB_INVALIDATION_BUFFER_ATR_MULT", 0.25,
    )
    scalper_fib_keep_on_macro_neutral: bool = _getbool(
        "SCALPER_FIB_KEEP_ON_MACRO_NEUTRAL", True,
    )
    scalper_fib_downgrade_to_context_on_macro_neutral: bool = _getbool(
        "SCALPER_FIB_DOWNGRADE_TO_CONTEXT_ON_MACRO_NEUTRAL", True,
    )
    scalper_fib_show_candidate_levels: bool = _getbool(
        "SCALPER_FIB_SHOW_CANDIDATE_LEVELS", False,
    )
    scalper_fib_use_previous_swing_fallback: bool = _getbool(
        "SCALPER_FIB_USE_PREVIOUS_SWING_FALLBACK", True,
    )
    scalper_fib_always_show: bool = _getbool("SCALPER_FIB_ALWAYS_SHOW", True)
    scalper_fib_allow_session_range_fallback: bool = _getbool(
        "SCALPER_FIB_ALLOW_SESSION_RANGE_FALLBACK", True,
    )
    scalper_fib_allow_previous_session_fallback: bool = _getbool(
        "SCALPER_FIB_ALLOW_PREVIOUS_SESSION_FALLBACK", True,
    )
    scalper_fib_allow_lookback_range_fallback: bool = _getbool(
        "SCALPER_FIB_ALLOW_LOOKBACK_RANGE_FALLBACK", True,
    )
    scalper_fib_fallback_min_range_points: float = _getfloat(
        "SCALPER_FIB_FALLBACK_MIN_RANGE_POINTS", 0.50,
    )
    scalper_fib_fallback_lookback_bars: int = _getint(
        "SCALPER_FIB_FALLBACK_LOOKBACK_BARS", 80,
    )
    scalper_fib_fallback_max_age_bars: int = _getint(
        "SCALPER_FIB_FALLBACK_MAX_AGE_BARS", 80,
    )
    # Cap how long a Fib may persist while macro is NEUTRAL (source TF bars
    # since activation). 0 disables. Per-role overrides fall back to max_absolute.
    scalper_fib_max_absolute_age_bars: int = _getint(
        "SCALPER_FIB_MAX_ABSOLUTE_AGE_BARS", 24,
    )
    scalper_fib_primary_max_absolute_age_bars: int = _getint(
        "SCALPER_FIB_PRIMARY_MAX_ABSOLUTE_AGE_BARS", 24,
    )
    scalper_fib_context_max_absolute_age_bars: int = _getint(
        "SCALPER_FIB_CONTEXT_MAX_ABSOLUTE_AGE_BARS", 16,
    )
    # When the active overlay is already STALE, allow replacing with a newer
    # same-direction swing if quality is within this relaxation of active.
    scalper_fib_stale_replacement_quality_relaxation: float = _getfloat(
        "SCALPER_FIB_STALE_REPLACEMENT_QUALITY_RELAXATION", 0.5,
    )
    scalper_fib_confluence_enabled: bool = _getbool("SCALPER_FIB_CONFLUENCE_ENABLED", True)
    scalper_fib_confluence_tolerance_points: float = _getfloat(
        "SCALPER_FIB_CONFLUENCE_TOLERANCE_POINTS", 0.08,
    )
    scalper_fib_confluence_tolerance_atr_mult: float = _getfloat(
        "SCALPER_FIB_CONFLUENCE_TOLERANCE_ATR_MULT", 0.25,
    )
    scalper_fib_score_bonus: float = _getfloat("SCALPER_FIB_SCORE_BONUS", 1.0)
    scalper_option_max_chase_cents: float = _getfloat("SCALPER_OPTION_MAX_CHASE_CENTS", 0.03)
    scalper_reject_if_underlying_moved_r_before_fill: float = _getfloat("SCALPER_REJECT_IF_UNDERLYING_MOVED_R_BEFORE_FILL", 0.25)
    scalper_cooldown_after_loss_seconds: int = _getint("SCALPER_COOLDOWN_AFTER_LOSS_SECONDS", 180)
    scalper_max_same_direction_losses: int = _getint("SCALPER_MAX_SAME_DIRECTION_LOSSES", 2)
    scalper_reset_direction_lock_on_vwap_touch: bool = _getbool("SCALPER_RESET_DIRECTION_LOCK_ON_VWAP_TOUCH", True)
    # Stop / target are expressed against the SPY underlying. The trader
    # closes the option at market when the underlying breaches them.
    # ``stop_buffer_ticks`` is added beyond the structural pullback
    # extreme (cents on SPY).
    scalper_stop_buffer_cents: float = _getfloat("SCALPER_STOP_BUFFER_CENTS", 0.05)
    scalper_stop_buffer_atr_mult: float = _getfloat("SCALPER_STOP_BUFFER_ATR_MULT", 0.10)
    scalper_min_stop_distance_points: float = _getfloat(
        "SCALPER_MIN_STOP_DISTANCE_POINTS",
        _getfloat("SCALPER_MIN_STOP_DISTANCE_CENTS", 0.08),
    )
    scalper_max_stop_distance_points: float = _getfloat(
        "SCALPER_MAX_STOP_DISTANCE_POINTS",
        _getfloat("SCALPER_MAX_STOP_DISTANCE_CENTS", 0.35),
    )
    scalper_min_stop_distance_cents: float = scalper_min_stop_distance_points
    scalper_max_stop_distance_cents: float = scalper_max_stop_distance_points
    # Half-off at 1R (R = trigger - stop_underlying for longs).
    scalper_target1_r_multiple: float = _getfloat("SCALPER_TARGET1_R_MULT", 1.0)
    scalper_target2_r_multiple: float = _getfloat("SCALPER_TARGET2_R_MULT", 1.5)
    scalper_use_vwap_as_final_target: bool = _getbool("SCALPER_USE_VWAP_AS_FINAL_TARGET", True)
    # After half-off, trail the remainder under recent N-bar 5s swings.
    scalper_trail_swing_bars: int = _getint("SCALPER_TRAIL_SWING_BARS", 6)
    # Hybrid trailing: keep the swing trail, but also ratchet the stop
    # by R milestones and optionally follow best price by an R giveback.
    scalper_trail_r_lock_enabled: bool = _getbool("SCALPER_TRAIL_R_LOCK_ENABLED", True)
    scalper_trail_lock_step1_trigger_r: float = _getfloat("SCALPER_TRAIL_LOCK_STEP1_TRIGGER_R", 1.5)
    scalper_trail_lock_step1_stop_r: float = _getfloat("SCALPER_TRAIL_LOCK_STEP1_STOP_R", 0.5)
    scalper_trail_lock_step2_trigger_r: float = _getfloat("SCALPER_TRAIL_LOCK_STEP2_TRIGGER_R", 2.0)
    scalper_trail_lock_step2_stop_r: float = _getfloat("SCALPER_TRAIL_LOCK_STEP2_STOP_R", 1.0)
    scalper_trail_chandelier_enabled: bool = _getbool("SCALPER_TRAIL_CHANDELIER_ENABLED", True)
    scalper_trail_chandelier_r_mult: float = _getfloat("SCALPER_TRAIL_CHANDELIER_R_MULT", 1.0)
    scalper_trail_min_improvement_points: float = _getfloat("SCALPER_TRAIL_MIN_IMPROVEMENT_POINTS", 0.01)
    # Force-close after this many seconds in the trade (catch-all time stop).
    scalper_max_hold_seconds: int = _getint("SCALPER_MAX_HOLD_SECONDS", 120)
    scalper_fail_fast_seconds: int = _getint("SCALPER_FAIL_FAST_SECONDS", 45)
    scalper_fail_fast_min_r: float = _getfloat("SCALPER_FAIL_FAST_MIN_R", 0.25)
    # Daily realized-P&L floor (USD). Negative numbers represent a loss
    # cap. New entries blocked once realized P&L drops below this.
    scalper_daily_loss_cap_usd: float = _getfloat("SCALPER_DAILY_LOSS_CAP_USD", -300.0)
    # Per-trade hard stop on option price drawdown (multiple of entry
    # mid). 0.5 = bail if option price drops to half of entry. Acts as
    # a fail-safe alongside the underlying-based stop. Set to 0 to disable.
    scalper_option_hard_stop_pct: float = _getfloat("SCALPER_OPTION_HARD_STOP_PCT", 0.5)

    # --- Tick ML scalper research ---
    # These settings are used by backtest.bt_tick_ml. Values named
    # ``*_CENTS`` are SPY dollar moves, e.g. 0.25 = 25 cents.
    scalper_tick_ml_enabled: bool = _getbool("SCALPER_TICK_ML_ENABLED", False)
    scalper_tick_ml_target_cents: float = _getfloat("SCALPER_TICK_ML_TARGET_CENTS", 0.25)
    scalper_tick_ml_stop_cents: float = _getfloat("SCALPER_TICK_ML_STOP_CENTS", 0.12)
    scalper_tick_ml_max_hold_seconds: int = _getint("SCALPER_TICK_ML_MAX_HOLD_SECONDS", 90)
    scalper_tick_ml_target_grid: List[float] = field(
        default_factory=lambda: _getfloatlist("SCALPER_TICK_ML_TARGET_GRID", "0.20,0.25,0.30")
    )
    scalper_tick_ml_stop_grid: List[float] = field(
        default_factory=lambda: _getfloatlist("SCALPER_TICK_ML_STOP_GRID", "0.10,0.12,0.15,0.18")
    )
    scalper_tick_ml_hold_grid: List[float] = field(
        default_factory=lambda: _getfloatlist("SCALPER_TICK_ML_HOLD_GRID", "30,60,90,120")
    )
    scalper_tick_ml_min_probability_threshold: float = _getfloat("SCALPER_TICK_ML_MIN_PROBABILITY_THRESHOLD", 0.62)
    scalper_tick_ml_min_probability_edge: float = _getfloat("SCALPER_TICK_ML_MIN_PROBABILITY_EDGE", 0.08)
    scalper_tick_ml_max_spread: float = _getfloat("SCALPER_TICK_ML_MAX_SPREAD", 0.03)
    scalper_tick_ml_decision_interval_seconds: int = _getint("SCALPER_TICK_ML_DECISION_INTERVAL_SECONDS", 5)
    scalper_tick_ml_cooldown_seconds: int = _getint("SCALPER_TICK_ML_COOLDOWN_SECONDS", 30)
    scalper_tick_ml_train_days: int = _getint("SCALPER_TICK_ML_TRAIN_DAYS", 10)
    scalper_tick_ml_test_days: int = _getint("SCALPER_TICK_ML_TEST_DAYS", 1)
    scalper_tick_ml_skip_first_n_minutes: int = _getint("SCALPER_TICK_ML_SKIP_FIRST_N_MINUTES", 5)
    scalper_tick_ml_skip_last_n_minutes: int = _getint("SCALPER_TICK_ML_SKIP_LAST_N_MINUTES", 5)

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
