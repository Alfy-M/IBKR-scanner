# IBKR Swing-Trading Options Scanner

Scans a universe of US equities through Interactive Brokers and ranks them as
candidates for **buying calls** (long premium in an uptrend pullback) or
**buying puts** (long premium in a downtrend rally). Two scoring modes are
supported:

- **Pullback (default)** — trend-following: buy calls on mild RSI weakness
  inside an uptrend, buy puts on mild RSI strength inside a downtrend.
- **Extreme** — original contrarian logic: fade `RSI ≥ 70` / `RSI ≤ 30`.

Three engines run side-by-side on the same data:

- **Swing scanner** — ranks candidates on daily structure (trend, RSI, S/R,
  IV, liquidity, events). Runs on NY-time slots and on-demand.
- **Intraday trigger engine** — watches every 5-minute bar of the current
  watchlist, fires Telegram alerts when confirmation gates clear.
- **Backtest pipeline** — re-plays both engines against 2 years of cached
  daily + 5-minute bars, producing per-profile win-rate / profit-factor
  stats that tell you whether a config change actually helps (see §9).

Every candidate is scored on **six** weighted components:

| Component | Default weight | What it measures |
| --------- | :---: | ---------------- |
| **Trend regime** | 20 | Price vs SMA50 + SMA slope (rising/falling) |
| **RSI / stretch** | 20 | Pullback band or extremity depth |
| **S/R proximity** | 15 | Distance to the nearest swing-pivot level |
| **IV favorability** | 15 | Low IV rank AND healthy IV / HV ratio |
| **Options tradability** | 20 | ATM ~35 DTE spread %, OI, volume, stock ADV |
| **Event cleanliness** | 10 | Days to next earnings (cooldown applied) |

Edit `W_TREND`, `W_RSI`, … in `.env` to rebalance. The scanner also computes
ATR%, 20-day realized volatility (HV20), and IV rank / percentile on
**8, 13, 26 and 52-week** windows.

---

## 1. Requirements

- Python 3.10+
- **TWS** or **IB Gateway** logged in, API enabled, socket port matching
  `IB_PORT` in `.env` (7497 paper TWS, 7496 live TWS, 4002 paper GW, 4001 live GW).
- Some IBKR data notes (see §7 for details):
  - The API's historical-data endpoint generally requires Level 1 real-time
    subscriptions for the underlying. `MARKET_DATA_TYPE=3` (delayed) only
    affects streaming `reqMktData` — it does **not** waive the historical
    subscription. If `OPTION_IMPLIED_VOLATILITY` history comes back empty for
    a symbol, that's usually the reason.
  - `reqFundamentalData("CalendarReport")` requires a Wall Street Horizon
    (or equivalent) subscription. Missing data is handled gracefully.

---

## 2. Install

```powershell
cd "C:\Users\marti\Desktop\IBKR scanner"
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

If `Activate.ps1` is blocked:

```powershell
Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
```

…or always launch via the venv Python directly (no activation):

```powershell
.\.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 8000
```

## 3. Configure

`.env` holds connection + scanner defaults. Every knob can also be overridden
from the web UI per-scan. Highlights:

```ini
# Scan direction model
SCAN_MODE=pullback        # "pullback" (trend-following) or "extreme" (contrarian)

# Pullback bands (used when SCAN_MODE=pullback)
CALL_RSI_MIN=35
CALL_RSI_MAX=50
PUT_RSI_MIN=50
PUT_RSI_MAX=65

# Extreme thresholds (used when SCAN_MODE=extreme)
OVERBOUGHT_RSI=70
OVERSOLD_RSI=30

# Trend regime
TREND_SMA_PERIOD=50
TREND_SLOPE_WINDOW=10
TREND_MIN_SLOPE_PCT=0.0003

# S/R & IV / RV
SR_PROXIMITY_PCT=0.03
MAX_IV_RANK_FOR_BUYING=60
PRIMARY_IV_LOOKBACK_WEEKS=26
REALIZED_VOL_WINDOW=20
MIN_ATR_PCT=0.012

# Stock liquidity
MIN_ADV_USD=25000000

# Option enrichment (phase 2) + tradability floors
ENRICH_OPTIONS=true
OPTION_DTE_TARGET=35
OPTION_DTE_MIN=21
OPTION_DTE_MAX=60
ENRICHMENT_TOP_K=20
MAX_OPTION_SPREAD_PCT=0.08
MIN_OPTION_OPEN_INTEREST=500
MIN_OPTION_VOLUME=100

# Events
EARNINGS_COOLDOWN_DAYS=7
EARNINGS_CSV=earnings.csv
EARNINGS_FROM_IBKR=false

# --- Scheduled scans (runs swing scanner at configured NY times) ---
SCHEDULER_ENABLED=true
SCHEDULER_AUTOSTART=true
# Comma-separated HH:MM America/New_York (24h).
SCHEDULER_TIMES=08:00,10:00,12:00,14:00,15:00
SCHEDULER_SKIP_WEEKENDS=true
SCHEDULER_UNIVERSE_FILE=universe.txt
SCHEDULER_MIN_GAP_SECONDS=300

# --- Intraday trigger engine + Telegram ---
TELEGRAM_ENABLED=true
TELEGRAM_BOT_TOKEN=<your_token>
TELEGRAM_CHAT_ID=<your_chat_id>

TRIGGERS_ENABLED=true
TRIGGERS_AUTOSTART=true
TRIGGER_CLIENT_ID=18              # distinct from IB_CLIENT_ID

# Bar model
TRIGGER_BAR_SIZE=5 mins
TRIGGER_BARS_DURATION=1 D
TRIGGER_USE_KEEPUPTODATE=true     # stream via reqHistoricalData keepUpToDate
TRIGGER_CONFIRM_ON_BAR_CLOSE=true # fire only on completed bars
TRIGGER_EVALUATE_ONLY_ON_NEW_BAR=true
TRIGGER_POLL_SECONDS=60           # fallback polling cadence

# Quality gates
TRIGGER_RSI_PERIOD=14
TRIGGER_ATR_PERIOD=14
TRIGGER_PROXIMITY_PCT=0.01        # "near level" % tolerance
TRIGGER_RECLAIM_ATR_MULT=0.10     # close must reclaim by >= this * ATR(5m)
TRIGGER_INVALIDATE_ATR_MULT=0.5   # level broken -> INVALIDATED
TRIGGER_MIN_REL_VOLUME=1.0        # last-bar volume / 20-bar avg
TRIGGER_REL_VOLUME_WINDOW=20
TRIGGER_CONFIRM_BARS=1            # 2 = require 2 consecutive confirming bars
TRIGGER_ARMED_BARS=4              # armed window length after a level-tag

# Time-of-day
TRIGGER_RTH_ONLY=true
TRIGGER_SKIP_FIRST_N_MINUTES=10
TRIGGER_SKIP_LAST_N_MINUTES=10

# Cooldown + execution re-check
TRIGGER_COOLDOWN_SECONDS=3600
TRIGGER_EXEC_RECHECK=true

AUTO_PUSH_TO_WATCHLIST=true
WATCHLIST_TOP_N=10

# Cache (SQLite file, tail-only refresh)
CACHE_ENABLED=true
CACHE_DB_PATH=cache.db
CACHE_BARS_TTL_DAYS=1       # refresh daily bars if last bar older than this (calendar days)
CACHE_IV_TTL_DAYS=1
CACHE_CHAIN_TTL_HOURS=24
CACHE_EARNINGS_TTL_HOURS=24

# Scoring weights (auto-normalized)
W_TREND=20
W_RSI=20
W_SR=15
W_IV=15
W_LIQUIDITY=20
W_EVENT=10
```

`earnings.csv` is an optional local fallback — `SYMBOL,YYYY-MM-DD` one per line.
If it's empty and IBKR fundamentals aren't available, earnings status is
reported as *unknown* and soft-penalized (not hard-rejected).

The **universe** lives in `universe.txt` — lines starting with `#` ignored.

---

## 4. Run — CLI mode

```powershell
python main.py                          # full universe
python main.py --symbols AAPL TSLA NVDA # ad-hoc list
python main.py --top 20
python main.py -v                       # verbose logging
```

Console output: two ranked tables (PUT and CALL candidates) with trend,
RSI, ATR%, HV20, nearest S/R, IV rank, IV/HV ratio, days-to-earnings,
ATM spread% and OI, plus the composite score. CSVs are also written to
`reports/`.

## 5. Run — Web UI

```powershell
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

Open http://127.0.0.1:8000. The UI lets you:

- Switch mode (pullback / extreme) and tune every filter live.
- Watch a progress bar with a rolling symbol-by-symbol log.
- See ranked PUT / CALL tables with trend, HV, earnings, spread% and OI columns.
- Sort columns by clicking any header.
- **Click any row** to expand a detail panel showing all S/R levels,
  IV-rank rails (8 / 13 / 26 / 52w), the ATM option snapshot
  (strike, bid/ask/mid, spread%, IV, OI, volume), and **all six score
  component rails** so you can see exactly why a name ranked where it did.
- Export the active tab to CSV with one click.

---

## 6. Scoring detail

### Trend (0–100)

Soft scoring from price-vs-SMA50 and SMA slope (averaged per-bar % change
over `TREND_SLOPE_WINDOW`). Calls get credit when price is above SMA and
SMA is rising; puts get credit when price is below and SMA is falling.
Flat markets score low on both sides.

### RSI (0–100)

- **Pullback mode:** triangular inside `[CALL_RSI_MIN, CALL_RSI_MAX]` for calls
  and `[PUT_RSI_MIN, PUT_RSI_MAX]` for puts — peaks at 100 at the band center
  and drops to 40 at the edges. Outside the band scores 0.
- **Extreme mode:** linear above `OVERBOUGHT_RSI` / below `OVERSOLD_RSI`,
  saturating 15 RSI points past the threshold.

### IV favorability (0–100)

Half from **IV rank** (low = good) on the primary lookback, half from the
**IV/HV ratio**, triangular-centered at 1.1 (healthy premium over realized).
A ratio way below 0.8 or above 1.8 is penalized — that's the "don't buy
dead names" guard on top of IV rank.

### Event (0–100)

100 = earnings further than `cooldown + 14` days out.
Linear decay to 30 at cooldown + 1.
0 inside the cooldown window. Unknown gets a soft 60.

### Options tradability (0–100)

Computed after the ATM ~35 DTE snapshot is fetched.
`0.4 × spread + 0.25 × OI + 0.2 × option volume + 0.15 × stock ADV`.
Rows that exceed `MAX_OPTION_SPREAD_PCT` or fall below OI/volume floors
are dropped from the candidate list entirely (hard filter).

---

## 7. Scheduling model

A swing-options scanner's candidate quality is driven mostly by
*daily* structure — trend, RSI band, support/resistance, IV rank,
earnings distance — none of which change meaningfully every five
minutes. The trigger engine, by contrast, needs to re-evaluate every
new completed 5-minute bar. So the two engines run on very different
cadences:

| Engine | Cadence |
| ------ | ------- |
| **Swing scanner** (`ScannerScheduler`) | At each NY-time slot listed in `SCHEDULER_TIMES`. Default: `08:00 · 10:00 · 12:00 · 14:00 · 15:00 ET` — five scans per day. |
| **Trigger engine** (`TriggerEngine`) | One evaluation per *completed* 5-minute bar, per watched symbol, during RTH only. |

### Recommended daily rhythm

1. **08:00 ET** — premarket scan. Builds the day's initial watchlist.
2. **10:00 ET** — mid-morning refresh; catches names whose open improved / broke the setup.
3. **12:00 ET** — lunch refresh.
4. **14:00 ET** — mid-afternoon refresh.
5. **15:00 ET** — final refresh for names setting up into tomorrow.

The trigger engine continuously monitors the latest watchlist in the
background and fires Telegram alerts on every qualifying 5-minute
bar close.

Tune to taste:

- Small universe or short-hold swings → add more slots (`09:30, 10:30, 11:30, …`).
- Multi-day holds → drop to 2-3 slots (`08:00, 12:00, 15:45`).
- Weekends disabled via `SCHEDULER_SKIP_WEEKENDS=true` (default).

### Collision-free with manual scans

Both the scheduler and the `/api/scan` endpoint acquire the same
in-process `SCAN_LOCK` before starting work, so a manual click on
**Run Scan** and a scheduled run can never run at the same time —
whichever arrives second simply waits (IBKR would otherwise reject a
second connection with the same `clientId`). `SCHEDULER_MIN_GAP_SECONDS`
additionally suppresses a scheduled run if the previous successful
scan finished less than N seconds ago.

### UI + API

A secondary **Scheduled scans** strip sits at the top of the
**Intraday trigger engine** panel. It shows:

- Running / stopped (green/red dot).
- All configured NY times.
- "Next" timestamp with a countdown.
- "Last" timestamp with ✓ / ❌ and symbol count.
- **Start / Stop / Run now** buttons.

API:

```
GET  /api/scheduler/status     # live status
POST /api/scheduler/start
POST /api/scheduler/stop
POST /api/scheduler/run-now    # immediate one-off (non-blocking)
```

---

## 8. Intraday trigger engine + Telegram

A **second engine** runs alongside the swing scanner. Its job is to
watch the candidates produced by the scan for *actual* intraday entry
triggers, and send a short Telegram alert when one fires.

### Pipeline

```
scanner (daily / on-demand)
      │  auto-push top-N per side
      ▼
  watchlist  ──► trigger engine  ──► alerts (SQLite + Telegram)
  (SQLite)       (own IBKR conn)
```

### State machine (per `symbol`, `side`)

```
 NEW  ──tag──►  ARMED  ──all confirm gates──►  TRIGGERED  ──►  COOLDOWN
  ▲                │                                             │
  └─(arm window N bars expired)──────────────────────────────────┘
             any state ──close breaks level by ≥ M × ATR──►  INVALIDATED
```

- **NEW** — just armed from the scanner's watchlist. Waiting for the
  first intraday bar whose high/low *tags* the level.
- **ARMED** — level tagged within the last `TRIGGER_ARMED_BARS` bars.
  Waiting for a confirmation bar.
- **TRIGGERED** — confirmation gates all passed → alert fired.
- **COOLDOWN** — cooling off for `TRIGGER_COOLDOWN_SECONDS`. Another
  tag / confirm can re-arm once expired.
- **INVALIDATED** — a bar closed past the level by `TRIGGER_INVALIDATE_ATR_MULT × ATR(5m)`,
  so the daily setup is considered broken. Stays invalidated until the
  next scan replaces the watchlist row.

The current state is stored on each watchlist row (`state`, `state_at`,
`state_reason`) and rendered as a coloured badge in the UI.

### Confirmation gates

A bar confirms an **ARMED** setup only when **all** of these pass:

| Gate | CALL | PUT |
| ---- | ---- | --- |
| Candle direction | `close > open AND close > prev_close` | `close < open AND close < prev_close` |
| Position vs level | `close > level` | `close < level` |
| ATR reclaim buffer | `close − level ≥ TRIGGER_RECLAIM_ATR_MULT × ATR(5m)` | `level − close ≥ TRIGGER_RECLAIM_ATR_MULT × ATR(5m)` |
| RSI slope | `rsi(5m) > rsi(5m)[-1]` | `rsi(5m) < rsi(5m)[-1]` |
| Relative volume | `vol / avg20 ≥ TRIGGER_MIN_REL_VOLUME` | (same) |
| N-bar confirm | `TRIGGER_CONFIRM_BARS` consecutive confirming bars | (same) |

Set any mult/ratio to 0 to disable that gate. Defaults are sensible for
5-minute swing setups.

### Bar-close confirmation via `keepUpToDate`

By default the engine opens a persistent `reqHistoricalData(...,
keepUpToDate=True)` subscription per watched symbol. IBKR documents
that this mode delivers an ongoing update stream through
`historicalDataUpdate` (exposed in `ib_async` as `bars.updateEvent`).
On top of that stream, the engine **only evaluates the most recently
completed bar — never the still-forming bar**. That eliminates the
"fake trigger that disappears by bar close" failure mode of pure
polling.

When `TRIGGER_USE_KEEPUPTODATE=false`, a polling fallback is used with
`completed_idx=-2`, i.e. it still only evaluates the last *completed*
bar.

### Execution re-check at fire time

Just before sending the Telegram alert, the engine re-fetches an ATM
~35-DTE option snapshot (bid/ask/mid/spread%/IV) via its IBKR
connection. The message therefore contains **fresh** tradability numbers
and an **explicit invalidation level** derived from `ATR(5m) ×
TRIGGER_INVALIDATE_ATR_MULT`. Example:

```
🟢 CALL trigger: NFLX @ 932.70
Setup: bounce at support 930.00 (trend up)
5m bar: +0.34%  RSI: 42.1 → 48.3  ATR5m: 1.12  RelVol: 1.48
swing score 82 · IV rk 24 · earnings in 15d
Suggested call: 20260530 K=935.00 (35d)
Mid 11.40 · Bid/Ask 11.25/11.55 · Spread 2.6% · IV 31.2%
Invalidation: stock below 929.44 (≥ 0.50× ATR5m)
```

### Crash-safe persistence

Every state transition and every completed-bar evaluation writes the
relevant fields to the watchlist row:

- `state`, `state_at`, `state_reason`
- `last_evaluated_bar_ts`
- `armed_at_bar_ts`
- `last_trigger_at` and `cooldown_until`
- `invalidation_level` (once ATR has been computed for the symbol)
- `scan_run_id` (from the scanner's `scan_runs.id`)

So a restart picks up exactly where the engine left off — cooldowns
still tick down, ARMED setups continue observing, and INVALIDATED rows
stay invalidated until the next scan refreshes them.

### Two layers of dedup

- **Per-bar dedup.** Before a fire, the engine checks the `alerts` table
  for an existing row with the same `(symbol, side, kind, bar_end_ts)`.
  Reconnects / replays that deliver the same completed bar twice can't
  produce a duplicate alert.
- **Cooldown dedup.** On top of that, the cooldown window
  (`TRIGGER_COOLDOWN_SECONDS`) prevents re-fires across different
  bars in quick succession.

### Watchlist versioning

Each push from the scanner stamps every watchlist row with a fresh
`scan_run_id` (the autoincrement id from `scan_runs`). When the engine
re-syncs, for each `(symbol, side)` it compares the persisted level:

- **Same level** (setup refreshed) → state preserved, only metadata
  fields (trend, score, IV rank, DTE, run_id) are updated.
- **Different level** (materially new setup) → state reset to `NEW`,
  counters cleared.
- **Row absent** → streaming subscription cancelled, in-memory state
  dropped.
- **Previously INVALIDATED + new run_id** → given another chance at
  `NEW` (a fresh scan means fresh structure).

### Time-of-day gates

`TRIGGER_RTH_ONLY=true` restricts evaluation to US equity RTH
(09:30-16:00 ET weekdays). `TRIGGER_SKIP_FIRST_N_MINUTES` /
`TRIGGER_SKIP_LAST_N_MINUTES` (default 10 each) further skip the
opening-drive and closing-imbalance noise.

### Telegram

- Reads `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` from `.env`.
- Sends HTML-formatted messages (one per fire).
- If Telegram is not configured, alerts still get logged to SQLite
  — the engine just skips the network call.
- Test from the UI with **Test Telegram** or via `POST /api/telegram/test`.

### Web UI

At the bottom of the dashboard a **Intraday trigger engine** panel shows:

- A live status dot (green = running + connected, red = error / disabled).
- A summary line: `running · IBKR ok · telegram on · 5 mins · poll 60s · watching 14 · alerts 3 · RTH only`.
- Start / Stop / Test Telegram / Clear watchlist buttons.
- A **Watchlist** table (CALL / PUT color-coded rows with current level, trend, RSI, score).
- A rolling **Recent alerts** feed (auto-refreshes every 10 s).

### IBKR connection

The engine opens its own IBKR connection with a distinct
`TRIGGER_CLIENT_ID` (default `IB_CLIENT_ID + 1`) so it doesn't
collide with the scanner's connection. It stays connected while
running and reconnects automatically after an error.

### Market hours gate

`TRIGGER_RTH_ONLY=true` (default) skips evaluation outside
09:30-16:00 America/New_York on weekdays. Flip to `false` if you want
to experiment with extended-hours bars.

### Auto-push from scans

With `AUTO_PUSH_TO_WATCHLIST=true` (default), the swing scanner
refreshes the `watchlist` table after every run with the top
`WATCHLIST_TOP_N` entries per side — no manual wiring required.
You can also push a custom watchlist yourself via
`POST /api/watchlist/push` with `rows: [{symbol, side, price,
nearest_support, nearest_resistance, ...}]`.

### Health endpoint & degraded-mode UI banner

`GET /api/health` returns a one-call snapshot consumed by the UI
health bar at the top of the page:

```json
{
  "ibkr":    { "trigger_connected": true, "trigger_client_id": 18, "scanner_client_id": 17 },
  "engine":  { "running": true, "mode": "keepUpToDate", "live_bars": "healthy",
               "last_bar_age_s": 73, "newest_bar_ts": "2026-04-21T09:30:00-04:00" },
  "scheduler": { "enabled": true, "running": true, "next_run_at": "...", "last_run_ok": true },
  "telegram": { "enabled": true, "configured": true, "active": true },
  "cache":   { "enabled": true, "newest_bar": "2026-04-20", "symbols_with_bars": 97 },
  "earnings_sources": { "csv": 0, "cached": 14, "ibkr": 0, "unknown": 6 }
}
```

The UI renders the pills **IBKR trigger · Live bars · Telegram ·
Scheduler · Earnings · Cache newest** with ok / warn / err colouring
so you can tell at a glance if something is in degraded mode without
digging into logs.

### API surface

```
GET  /api/health               # one-call health snapshot used by the UI banner
GET  /api/triggers/status      # engine status + counters (mode, last tick, ...)
GET  /api/triggers/states      # in-memory per-(symbol, side) state snapshot
POST /api/triggers/start       # start engine
POST /api/triggers/stop        # stop engine
POST /api/telegram/test        # send a one-off test message
GET  /api/watchlist            # list watched candidates (with state column)
POST /api/watchlist/push       # replace or extend the watchlist
POST /api/watchlist/clear      # empty watchlist (optional ?side=call|put)
GET  /api/alerts/recent        # rolling feed of the last N alerts
GET  /api/scheduler/status     # scheduler state
POST /api/scheduler/start      #
POST /api/scheduler/stop       #
POST /api/scheduler/run-now    # force a one-off scheduled-style scan
```

The FastAPI app uses the recommended **lifespan** context manager to
start the engine on boot and stop it cleanly on shutdown — not
`@app.on_event`, which has been deprecated upstream.

---

## 9. Backtesting pipeline (Tier-3)

A full historical **backtest harness** sits next to the live pipeline. It
re-plays the scanner + trigger engine against cached historical data to
answer *"what would this system have done on, say, 2025-05-01 through
2026-04-21?"* — without touching IBKR from the UI and without any
look-ahead bias.

### What it does (and doesn't)

- **Simulates the underlying only.** Every trade is a long/short position
  on the stock with target / stop / 30-day time-stop. Options Greeks,
  theta, and roll costs are **not** modelled — options IV / OI at
  arbitrary historical strikes aren't reliably obtainable.
- **Earnings are scored neutral** in backtest because "next-earnings date
  as of day D" cannot be reconstructed without a dedicated vendor.
- **Liquidity filter relaxed** — stock-level ADV / ATR floors still
  apply, but the option-chain liquidity gate (spread, OI, option volume)
  is bypassed. Otherwise the overlap with live scans would be tiny.
- The scanner core is called through the exact same scoring + trigger
  logic the live engine uses, via a pure `analyze_symbol_from_data`
  function and a `pure_evaluate` replica of the trigger state machine
  with `Clock` / `StateStore` / `AlertSink` abstractions.

### Data model (SQLite tables added to `cache.db`)

| Table | What's stored |
| ----- | ------------- |
| `bars_5m` | Historical 5-minute OHLCV for each `(symbol, date)` inside the signal window + the forward window. Keyed `(symbol, ts_utc)`. |
| `backtest_runs` | One row per run: label, date range, universe, effective config summary, status lifecycle (`queued → running → signal_walk_done → replay_running → replay_done` or `failed`), and a compact summary in `notes`. |
| `backtest_candidates` | Top-N per side per day produced by the signal walk, with full `meta` blob (levels, trend label, S/R, profile, RSI, ATR, sector). |
| `backtest_trades` | Simulated trades produced by the replay: entry/exit timestamps, entry/target/stop prices, exit reason, holding bars, and `pct_return`. |

### Four-phase pipeline

```
 ┌────────────────────┐   ┌──────────────────┐   ┌────────────────┐   ┌──────────────┐
 │ bt_fetch_daily     │ → │ bt_signal_walk   │ → │ bt_fetch_5m    │ → │ bt_replay    │
 │ 2y daily + IV      │   │ point-in-time    │   │ 5m bars for    │   │ drives       │
 │ for SP100+sectors  │   │ scanner walk,    │   │ candidate days │   │ pure trigger │
 │ (resumable)        │   │ writes top-N     │   │ + 30d forward  │   │ state machine│
 └────────────────────┘   │ candidates       │   │ (resumable)    │   │ + exits      │
                          └──────────────────┘   └────────────────┘   └──────────────┘
```

Each phase is **resumable** and writes to cache before moving on, so you
can stop and restart without losing work.

### CLI

```powershell
# Phase 1: populate 2 years of daily bars + IV for SP100 + sector ETFs
python -m backtest.bt_fetch_daily

# Phase 2: walk trading dates, produce top-N candidates per side per day
python -m backtest.bt_signal_walk --start 2025-05-01 --end 2026-04-21
python -m backtest.bt_signal_walk --start 2025-05-01 --end 2026-04-21 --label "SP100 H2-2025"
python -m backtest.bt_signal_walk --resume 42             # continue an existing run

# Phase 3: fetch 5m bars for every distinct (symbol, as-of day) plus a
# 30-day forward window used by the replay
python -m backtest.bt_fetch_5m --run-id 3 --forward-days 30

# Phase 4: drive pure_evaluate with a FrozenClock, simulate target / stop /
# timestop exits on 5m bars, write backtest_trades
python -m backtest.bt_replay --run-id 3 --forward-days 30
```

### UI (Backtest tab)

The web UI has a dedicated **Backtest** tab with these controls:

| Field | Purpose |
| ----- | ------- |
| **Start / End** | Date window to walk (use any range covered by `bt_fetch_daily`). |
| **Top-N / side** | Max candidates kept per side per day. Default 10. |
| **Label** | Human-readable tag for the run (shown in the Runs list). |
| **Trend SMA** *(optional)* | Overrides `TREND_SMA_PERIOD` for this run only. Blank = inherit `.env`. Useful for comparing e.g. 50 vs 100-day trend horizons. |
| **Slope window** *(optional)* | Overrides `TREND_SLOPE_WINDOW` for this run only. Controls how many bars are averaged when deciding if the SMA is rising/falling. |
| **Forward days** | Max holding period in the replay. Trades that haven't hit target or stop within this many calendar days are force-exited as `timestop`. Default 30. |

After kicking off a run:

1. A **progress strip** shows the current phase (signal walk / replay)
   and the rolling symbol / date cursor.
2. The **Runs list** updates live with status (`running` →
   `signal_walk_done` → `replay_running` → `replay_done`).
3. Clicking a run opens the **Candidates inspector** with the per-date
   top-N per side and a meta viewer.
4. The **Aggregates + Trades** section renders per-profile
   breakdowns (win rate, avg return, median return, profit factor,
   avg holding bars) and a filterable trades table with target / stop /
   timestop outcomes colour-coded.

### Per-profile breakdown

Every replay emits (both to the API summary and the server log):

```
bt_replay per-profile breakdown:
  pullback  n=45   win= 37.8%  avg= +0.66%  med= -1.79%  pf=1.43  avg_bars=219.7
  squeeze   n=1    win=  0.0%  avg= -2.19%  med= -2.19%  pf=0.00  avg_bars=53.0
```

This tells you *which* scoring profile is carrying its weight without
clicking into the UI.

### Idempotency + dedup

- **Idempotent replay.** Re-running `bt_replay` for the same `run_id`
  wipes the prior `backtest_trades` rows for that run before inserting
  new ones, so retries can never inflate stats.
- **Concurrent-fire collapse.** When the same symbol qualifies as a
  candidate on consecutive as-of dates and both candidates fire on the
  *same* 5-minute bar (e.g. UPS 2026-03-03 and 2026-03-04 both firing
  at 2026-03-04 18:45), the replay keeps only the earliest as-of date.
  That matches "you'd have entered once, on the day the setup first
  appeared" and prevents persistent setups from double-counting.

### Trend-classifier tuning

Because the swing scanner's call-vs-put decision hinges heavily on the
`trend_label` (up / down / flat) produced by `trend_regime`, the two
knobs below can materially change which names qualify:

- **`TREND_SMA_PERIOD`** — how much history the trend line has
  (`50` = ~10 weeks, `100` = ~5 months).
- **`TREND_SLOPE_WINDOW`** — bars used to measure the SMA slope
  (`10` = last 2 weeks of SMA movement).

Both are now exposable **per-run from the UI** without touching `.env`,
so a typical workflow is:

1. Kick off a run with the defaults (`Trend SMA` / `Slope window` blank).
2. Kick off a second run on the *same* window with `Trend SMA=100` (or
   `Slope window=20`) and a distinctive `Label`.
3. Compare the two runs' per-profile breakdowns — whichever produces
   higher expectancy on your universe is the better default to promote
   to `.env`.

The effective trend values used by every run are recorded in
`backtest_runs.cfg_summary`, so browsing old runs later always shows
exactly which knobs produced which results.

### API surface

```
POST /api/backtest/runs                         # start a signal walk (body: start, end, top_n, label,
                                                #                            trend_sma_period?, trend_slope_window?)
GET  /api/backtest/runs                         # list recent runs (status + cfg_summary)
GET  /api/backtest/runs/{id}/status             # live progress (stage, done, total, current_date)
GET  /api/backtest/runs/{id}/candidates         # candidates inspector (filter by date / side)
POST /api/backtest/runs/{id}/replay             # kick off the intraday replay (body: forward_days)
GET  /api/backtest/runs/{id}/trades             # simulated trades (filter by side / profile)
GET  /api/backtest/runs/{id}/aggregates         # per-profile / per-side / per-kind / per-exit-reason stats
```

### Known biases

- **Underlying-only P&L.** No options decay, no Greeks, no skew — the
  backtest under-counts the impact of time on losing trades and
  over-counts outsized target hits that would have happened after IV
  crush.
- **Neutral earnings.** Real earnings risk is invisible; expect live
  performance to differ for names with frequent catalysts.
- **Survivorship.** `universe/sp100.py` is the *current* SP100. Names
  that exited the index during the backtest window don't appear.
- **Sector RS is recomputed per day** from the same sector ETF bars
  used live, so it's point-in-time correct.

See `backtest/` for the full module layout
(`bt_fetch_daily.py`, `bt_signal_walk.py`, `bt_fetch_5m.py`,
`bt_replay.py`, `bt_config.py`, `pure_triggers.py`, `clock.py`),
and `backtest/tests/` for the smoke tests that guarantee the pure
scanner + pure trigger produce the same numbers as the live engines.

---

## 10. Caching

A **SQLite** file (default `cache.db`) stores per-symbol data that changes
rarely, so successive scans only pull the new tail of each series from IBKR
instead of re-downloading everything. Tables:

| Table | What's stored | Refresh rule |
| ----- | ------------- | ------------ |
| `bars` | Daily OHLCV, keyed `(symbol, date)` | Fetch from `last_cached_date + 1` when older than `CACHE_BARS_TTL_DAYS` (calendar days, so it survives weekends / holidays). |
| `iv_history` | 30-day ATM IV series, keyed `(symbol, date)` | Same tail-fetch rule (`CACHE_IV_TTL_DAYS`). |
| `option_chains` | Expirations + strikes per `(symbol, exchange)` | Refetched after `CACHE_CHAIN_TTL_HOURS`. |
| `earnings_cache` | Resolved next-earnings date + source | Refetched after `CACHE_EARNINGS_TTL_HOURS`. `earnings.csv` always wins. |
| `scan_runs` | Summary of every scan (mode, top symbols) | Appended, never truncated. |

Writes use `INSERT OR REPLACE`, so requesting an overlapping tail simply
overwrites any still-moving intraday bar. Bars / IV deltas are requested
with a small buffer (e.g. `"10 D"` even for a 1-day gap) so IBKR's minimum
duration isn't an issue.

### Controls

- **Web UI.** The bottom-of-page footer shows live cache stats (symbols,
  bar rows, IV rows, chain rows, DB size, newest bar date). There's a
  **Force refresh (skip cache)** toggle next to the Scan button, and a
  **Clear cache** button in the footer.
- **CLI.**
  ```powershell
  python main.py --force-refresh    # ignore cache, pull everything fresh
  python main.py --cache-stats      # show cache stats and exit
  python main.py --clear-cache      # wipe cache and exit
  ```
- **API.** `GET /api/cache/stats` and `POST /api/cache/clear?scope=all|bars|iv|chains|earnings|scan_runs`.

### What does NOT get cached

- **Option snapshots** (bid/ask/OI/volume/IV of the ATM contract) — these
  are refreshed on every scan because they move by the second and OI
  updates daily.
- **Snapshot last / market price** — also always fresh.

On a warm cache (100-symbol universe, same day), a full scan is typically
**5-10× faster** than a cold run because almost all historical data and
chain params are read from SQLite instead of IBKR.

---

## 11. IBKR gotchas worth knowing

- **`reqMarketDataType`.** Switching to delayed (value 3) only affects
  streaming `reqMktData`. Historical-data API requests
  (`reqHistoricalData`) generally still need Level 1 real-time market-data
  permissions on the underlying. Missing subscriptions typically manifest
  as empty bars or empty IV history for specific symbols.
- **Historical-data pacing.** Per IBKR's published limits: up to 50
  *simultaneous* open historical requests, with specific pacing violations
  triggered by, e.g., more than 60 same-contract small-bar requests in
  10 minutes, identical requests within 15 seconds, or 6+ same-contract
  requests within 2 seconds. This scanner uses a small semaphore
  (`MAX_CONCURRENT_REQUESTS=5` by default) plus a per-request sleep
  (`REQUEST_PACING_SECONDS=0.25`) which stays well clear of those limits.
- **Option chains & snapshots.** Phase 2 fetches the chain via
  `reqSecDefOptParams`, qualifies a single ATM contract per side, opens a
  short streaming subscription with generic ticks `100,101,106`
  (option volume, option open interest, option IV), waits up to
  `OPTION_TICK_WAIT_S` seconds, then cancels. Errors / missing data degrade
  gracefully — those rows simply show `-` for spread/OI/volume.
- **Fundamentals.** `reqFundamentalData(contract, "CalendarReport")` is
  used best-effort for earnings. The response is parsed loosely (schema
  varies by provider). For deterministic dates, populate `earnings.csv`.

---

## 12. Files

```
config.py             # .env loader (scan + triggers + scheduler + telegram + cache)
universe.txt          # tickers to scan
earnings.csv          # optional local earnings-date cache
cache.py              # SQLite cache + watchlist + alerts + backtest_* tables
ibkr_client.py        # async wrapper: bars, IV, fundamentals, chain params, ATM option snapshot
indicators.py         # RSI, ATR, SMA+slope, trend regime, HV20, ADV, S/R clustering
iv_analyzer.py        # IV rank / percentile on 8/13/26/52-week windows
earnings.py           # local CSV + IBKR-fundamentals parsing
scanner.py            # two-phase scan pipeline + scoring + watchlist push
                      # + pure analyze_symbol_from_data / apply_sector_rs_from_bars
telegram_client.py    # minimal async Telegram bot client (httpx) + HTML escape
triggers.py           # intraday TriggerEngine: keepUpToDate, state machine, quality gates
scheduler.py          # ScannerScheduler: NY-time slots, SCAN_LOCK shared with manual scans
latest_store.py       # cross-process latest-scan pickle bridge
universe/sp100.py     # SP100 universe used by the backtest harness
backtest/
  bt_config.py          # BacktestConfig: neutral earnings, relaxed liquidity,
                        #                 trend SMA / slope overrides, warmup bars
  clock.py              # Clock protocol + FrozenClock used by the replay
  bt_fetch_daily.py     # 2y daily bars + IV for SP100 + sector ETFs (resumable)
  bt_signal_walk.py     # walks trading dates, writes top-N candidates per side per day
  bt_fetch_5m.py        # 5m bars for each (symbol, as-of) + forward window (resumable)
  bt_replay.py          # pure trigger replay + target/stop/timestop simulation;
                        # idempotent, dedupes concurrent fires, per-profile summary
  pure_triggers.py      # pure_evaluate + StateStore / AlertSink protocols
  tests/                # smoke tests for the pure pipeline
main.py               # CLI entrypoint (+ --force-refresh / --cache-stats / --clear-cache)
app.py                # FastAPI backend (lifespan starts engine + scheduler;
                      #                   /api/* + /api/backtest/* endpoints)
templates/index.html  # web UI shell (scanner + triggers + scheduler + backtest panels)
static/style.css      # dark terminal theme
static/app.js         # scanner + triggers + scheduler + backtest UI
```

---

## 13. Known limitations / ideas

- IBKR's 30-day IV series is ATM-forward, which is ideal for rank
  comparisons but not useful for skew / term-structure views — those would
  require a chain scrape.
- Earnings resolution relies on either a paid IBKR fundamentals subscription
  or a local CSV. A scheduled job that refreshes `earnings.csv` from any
  public source is a reasonable next addition.
- A short intraday confirmation timeframe (hourly RSI / 20-bar high-low)
  would help avoid catching failed-reversal setups.
- Comparing IV directly to realized vol on multiple horizons (20d / 60d)
  would strengthen the IV score versus the current single-ratio check.
- **Backtest P&L is underlying-only.** Adding a simple option-pricing
  overlay (Black-Scholes with a realistic IV decay schedule) would let
  the replay report option-level returns, not just stock returns.
- The backtest universe is currently the hard-coded `SP100`. A proper
  point-in-time SP500 constituents table would remove survivorship bias
  and roughly 5× the sample size.

**This is a research tool, not trade advice.** Always validate levels,
catalysts, and liquidity on each individual contract before trading.
