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
  daily + 5-minute/5-second bars, producing per-profile win-rate / profit-factor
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

## 8b. SPY 5-second scalper — *Underlying-Led Pullback Engine*

A second, fully independent live engine targets **intraday 0DTE/1DTE SPY
options** by reading the SPY underlying tape rather than the option
itself. The thesis is simple: SPY's 5-second OHLCV stream gives a
much cleaner signal than any individual options contract (where bid/ask
noise, theta drag, and thin OI muddy short-horizon price action). We
detect a directional impulse on the underlying, wait for a controlled
pullback, then fire on the resumption — and *only at fire time* pick
the option contract used to express the trade.

The scalper runs inside the same FastAPI process as the swing scanner
and the intraday trigger engine, but it owns a **dedicated IBKR
client_id** so reqId routing stays clean across all three.

### Current scalper map

The live scalper is now a multi-module SPY 0DTE engine. Each strategy
can be enabled or disabled independently from `.env`.

| Family | Strategy/profile | Timeframe | Purpose |
|---|---|---:|---|
| Legacy 5s | `impulse_pullback` | 5s + 5m bias | Directional impulse, controlled pullback, then continuation. |
| Legacy 5s | `big_candle` | 5s | Relative range/volume impulse, then next-candle breakout confirmation. |
| Legacy 5s | `breakout_retest` | 5s + 5m | 5m range break, retest of broken level, 5s reclaim/reject. |
| Legacy 5s | `vwap_reclaim` / `vwap_reject` | 5s | Adverse VWAP pierce followed by reclaim/reject. |
| Legacy 5s | `vwap_gain` / `vwap_loss` | 5s | Direct cross above or below session VWAP. |
| Module 1 | `vwap_band_reversal` | closed 1m | Mean reversion from VWAP session bands. Best in balanced/range sessions. |
| Module 2 | `vwap_trend_continuation` | 5m/15m macro + closed 1m trigger | Pullback continuation in a confirmed intraday trend. |
| Module 3 | `vwap_trend_start` | macro lean + closed 1m trigger | Earlier trend-start entry after a fresh 1m EMA cross. |
| Research | `tick_ml` | ticks + 5s/5m context | Offline ML backtest for +20/25/30 cent SPY moves. Not live execution yet. |

The important regime model is:

```text
Range day: Module 1 fades VWAP-band extremes.
Trend day: Module 2 buys calls / puts on pullbacks in the macro trend.
Early transition: Module 3 catches the first clean pullback after a fresh EMA cross.
Mixed signals: skip.
No signal: no trade.
```

To run it, start the web app normally:

```powershell
.\.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 8000
```

With `SCALPER_ENABLED=true` and `SCALPER_AUTOSTART=true`, the scalper
starts during FastAPI lifespan startup. With `SCALPER_TRADE_ENABLED=false`
it only alerts and tracks signals. With `SCALPER_TRADE_ENABLED=true`, it
can submit paper-account IBKR option orders.

Live 1m strategies use **closed 1-minute candles**. By default the app
uses IBKR's native `1 min` historical keep-up-to-date stream, with a
periodic 1m backfill repair loop. If native 1m fails, it falls back to
local 5s rollups, but native 1m is preferred because it should match the
IBKR chart family more closely.

### Pipeline

```
                ┌──────────────────────────────────────────┐
                │  IBKR client_id = SCALPER_CLIENT_ID      │
                │  (default IB_CLIENT_ID + 2)              │
                └──────────────────────────────────────────┘
                               │
            reqTickByTickData(SPY, AllLast)         reqRealTimeBars(SPY, 5s, TRADES)
                               │                                │
                  ┌────────────┴────────────┐                   │
                  ▼                         ▼                   ▼
              session VWAP            tick callbacks     5s OHLCV deque
              (RTH only)                                  → 1m rollup
                                                          → 5m rollup
                                       │
                                       ▼
                            ┌──────────────────────┐
                            │   SignalEngine       │
                            │   (long + short)     │
                            └──────────┬───────────┘
                                       │
                                       ▼
                            ┌──────────────────────┐
                            │   RiskGate (alerts)  │
                            └──────────┬───────────┘
                                       │
                       ┌───────────────┼───────────────┐
                       ▼               ▼               ▼
              atm_option_snapshot  Telegram alert  PaperTrader
              (0/1 DTE ATM)        (HTML)          (entry / exits)
```

### Strategy (long side; short is the mirror)

1. **Impulse**. On every closed 5s bar, compare `close` to the close
   `SCALPER_IMPULSE_LOOKBACK_BARS` bars ago. If the move is at least
   `SCALPER_IMPULSE_MIN_PCT` (default **0.20 % over 4 bars**, i.e. ~20 s),
   we have an impulse leg. Record `leg_low` / `leg_high` from the
   lookback window.
2. **Pullback**. Watch each subsequent 5s bar's adverse extreme
   (low for longs, high for shorts) and update the deepest retracement.
   If the pullback breaks through the leg origin (`bar.low < leg_low`
   for longs), the leg is invalidated — back to IDLE.
3. **Arm**. The machine arms when the retracement falls inside the
   `[SCALPER_PULLBACK_MIN_PCT, SCALPER_PULLBACK_MAX_PCT]` band of the
   leg (default **25 – 45 %**), AND three macro filters agree:
    * Price is on the impulse side of session **VWAP**.
    * Last 5m close is on the impulse side of a 20-period **5m EMA**
      (`SCALPER_BIAS_EMA_PERIOD`, set to 0 to disable).
    * A recent closed-5m structure break agrees with the trade direction
      (`SCALPER_STRUCTURE_FILTER_ENABLED`, default on).
4. **Fire**. While ARMED, the next 5s bar that closes back in the
   impulse direction (close > pullback extreme for longs, with
   `close > open` confirming the bar) emits a `FireSignal`. If we sit
   ARMED past `SCALPER_ARM_TIMEOUT_S` (default **60 s**) without
   confirmation, the machine resets.
5. **Cooldown**. After a fire we ignore the same direction for
   `SCALPER_FIRE_COOLDOWN_S` (default **30 s**) to avoid spamming on a
   single leg.

Long and short machines run in parallel — a sustained chop session
just leaves both in IDLE.

### 5m structure filter

The 5m structure filter blocks the 5s scalper unless the higher
timeframe has already broken out. On every closed 5m candle it compares
the close to the prior `SCALPER_STRUCTURE_LOOKBACK_BARS` high/low range:

* close above the prior range high plus
  `SCALPER_STRUCTURE_BREAK_BUFFER_PCT` creates a **LONG** bias;
* close below the prior range low minus the buffer creates a **SHORT**
  bias;
* closes back inside the broken range clear the bias;
* the bias also expires after `SCALPER_STRUCTURE_VALID_BARS` closed 5m
  candles, unless set to `0`.

When enabled, the 5s pullback machines can only arm and fire in the
current 5m structure direction. Inside-range chop has no structure bias,
so no new scalper trade is allowed.

### Big-candle 5s continuation

This module looks for a candle that is large relative to recent 5s
activity, then waits for confirmation instead of entering inside the
impulse candle.

A big candle requires:

* range at least `SCALPER_BIG_CANDLE_RANGE_MULT` times the average range
  of the last `SCALPER_BIG_CANDLE_LOOKBACK_BARS` 5s candles;
* volume at least `SCALPER_BIG_CANDLE_VOLUME_MULT` times the average
  volume over that same lookback;
* body ratio at least `SCALPER_BIG_CANDLE_BODY_MIN_RATIO`;
* close near the candle high for longs, or near the low for shorts;
* price on the right side of VWAP and the 5s EMA
  (`SCALPER_BIG_CANDLE_EMA_PERIOD_5S`);
* distance from VWAP no more than
  the larger of `SCALPER_BIG_CANDLE_VWAP_ATR_MAX_MULT` times 5s ATR
  and `SCALPER_BIG_CANDLE_VWAP_MIN_DISTANCE_PCT` of price.
Live alerts also reject ATM option snapshots whose spread exceeds
`MAX_OPTION_SPREAD_PCT`.

After a qualifying green candle, the next 5s candle must close through
the big candle high plus `SCALPER_BIG_CANDLE_BREAKOUT_BUFFER_TICKS`.
Shorts mirror that through the low. The setup expires after
`SCALPER_BIG_CANDLE_TIMEOUT_BARS`, defaulting to the next candle only.
`SCALPER_BIG_CANDLE_REQUIRE_STRUCTURE` can require a matching 5m
structure break, but it is off by default.

### Breakout-retest continuation

This module waits for the 5m structure filter to create a LONG or SHORT
bias, then uses the broken 5m range boundary as the retest level.

For a long setup, SPY must pull back into the broken high within
`SCALPER_BREAKOUT_RETEST_TOLERANCE_PCT`, hold above the failure band
`SCALPER_BREAKOUT_RETEST_FAIL_PCT`, and print a bullish 5s close back
above the level. Shorts mirror that logic at the broken 5m low. The
setup expires after `SCALPER_BREAKOUT_RETEST_TIMEOUT_S`.

Breakout-retest signals still respect VWAP side and the 5m EMA bias.
When several modules fire in the same direction on the same 5s bar,
big-candle has top priority, followed by breakout-retest, VWAP gain/loss,
VWAP 1m band reversal, VWAP reclaim, and impulse-pullback.

### VWAP reclaim / reject

This module is less structure-dependent and is meant to catch trend-day
VWAP saves. For a long setup, SPY first needs to pierce below VWAP by at
least `SCALPER_VWAP_RECLAIM_MIN_EXCURSION_PCT`, then reclaim VWAP by
`SCALPER_VWAP_RECLAIM_BUFFER_PCT` on a bullish 5s candle. Shorts mirror
that as a squeeze above VWAP followed by a bearish reject.

The setup expires after `SCALPER_VWAP_RECLAIM_TIMEOUT_S`. By default it
does not require an active 5m structure bias
(`SCALPER_VWAP_RECLAIM_REQUIRE_STRUCTURE=false`), but it still respects
the 5m EMA bias when that EMA is available.

### VWAP gain

This module is the direct long-side cross above VWAP. It fires when the
prior 5s close was below VWAP by
`SCALPER_VWAP_GAIN_MIN_PRIOR_DISTANCE_PCT`, then the current bullish 5s
candle closes above VWAP by `SCALPER_VWAP_GAIN_BUFFER_PCT`.

The cross candle also needs a real body
(`SCALPER_VWAP_GAIN_MIN_BODY_RATIO`) so tiny doji crosses are ignored.
`SCALPER_VWAP_GAIN_REQUIRE_STRUCTURE` can require matching 5m structure,
but it is off by default.

### VWAP loss

This module is the direct short-side cross the user usually means by
"losing VWAP." It fires when the prior 5s close was above VWAP by
`SCALPER_VWAP_LOSS_MIN_PRIOR_DISTANCE_PCT`, then the current bearish 5s
candle closes below VWAP by `SCALPER_VWAP_LOSS_BUFFER_PCT`.

The cross candle also needs a real body
(`SCALPER_VWAP_LOSS_MIN_BODY_RATIO`) so tiny doji crosses are ignored.
`SCALPER_VWAP_LOSS_REQUIRE_STRUCTURE` can require matching 5m structure,
but it is off by default.

### VWAP 1m band reversal

This module mirrors the TradingView **VWAP Session** idea on closed
1-minute SPY candles. It is designed for the band-touch reversal setup
shown on a 1-minute chart:

* source is `HLC3 = (high + low + close) / 3`;
* anchor is the current RTH session;
* VWAP is volume-weighted from the session open;
* band 1 is `VWAP +/- weighted standard deviation * multiplier`;
* the default multiplier is `SCALPER_VWAP_BAND_REVERSAL_BAND_MULT=1.25`.

For a long setup, the prior 1-minute close must stretch below the lower
band, then the current 1-minute candle must reclaim that lower band with
a strong bullish close. For a short setup, the prior close must stretch
above the upper band, then the current candle must reject back below the
upper band with a strong bearish close.

The cross candle and market regime are filtered with:

* `SCALPER_VWAP_BAND_REVERSAL_MIN_PRIOR_DISTANCE_CENTS` and
  `SCALPER_VWAP_BAND_REVERSAL_MIN_PRIOR_DISTANCE_ATR_MULT` - require a real
  stretch outside the band, defaulting to max(5 cents, 15% of 1m ATR);
* `SCALPER_VWAP_BAND_REVERSAL_RECLAIM_BUFFER_CENTS` - require a real reclaim or
  reject beyond the band, defaulting to 3 cents;
* `SCALPER_MIN_REWARD_TO_VWAP_R` - require the move back to VWAP to offer
  at least 0.8R of room before the signal is allowed;
* `SCALPER_MIN_VWAP_BAND_WIDTH_POINTS` - reject compressed sessions where
  the upper/lower VWAP bands are too close together;
* `SCALPER_VWAP_BAND_REVERSAL_MIN_BODY_RATIO` - avoid tiny doji crosses;
* `SCALPER_VWAP_BAND_REVERSAL_REQUIRE_BODY_DIRECTION` - require bullish
  body for longs and bearish body for shorts;
* `SCALPER_VWAP_BAND_REVERSAL_REQUIRE_STRONG_CLOSE` and
  `SCALPER_VWAP_BAND_REVERSAL_MIN_CLOSE_LOCATION` - require longs to
  close in the upper part of the candle and shorts in the lower part;
* `SCALPER_VWAP_BAND_REVERSAL_REQUIRE_TREND_FILTER` - enables the
  strong-trend kill switch;
* `SCALPER_VWAP_BAND_REVERSAL_REQUIRE_VWAP_SLOPE_FILTER` - requires VWAP
  slope to participate in the trend-day block;
* `SCALPER_VWAP_BAND_REVERSAL_REQUIRE_EMA_FILTER` plus
  `SCALPER_VWAP_BAND_REVERSAL_EMA_SEPARATION_MIN_PCT` - uses EMA 9/21
  only when the separation is meaningful, not as a standalone blocker;
* `SCALPER_VWAP_BAND_REVERSAL_TREND_LOOKBACK_BARS` - requires recent closes
  and lows/highs to confirm a clean trend against the reversal;
* `SCALPER_VWAP_BAND_REVERSAL_REQUIRE_STRUCTURE` - optionally require a
  matching 5m structure bias.

The trend filter deliberately does **not** reject a long just because
price is below VWAP and EMA 9 is below EMA 21. That condition is normal
for lower-band mean reversion. A long is blocked only when the downtrend
is confirmed by strongly negative VWAP slope, EMA 9 below EMA 21 with
meaningful separation, recent closes below VWAP, and lower lows. Shorts
mirror that logic with positive VWAP slope, EMA 9 above EMA 21, recent
closes above VWAP, and higher highs.

On live startup, the strategy can seed itself from IBKR historical
1-minute RTH bars before listening to the live 1-minute rollup. This is
controlled by `SCALPER_VWAP_BAND_REVERSAL_SEED_HISTORY=true` and
`SCALPER_VWAP_BAND_REVERSAL_HISTORY_DURATION=1 D`. Seeding prevents the
band from starting with only a few bars after an app restart, which is
the usual reason it differs from TradingView.

### Macro trend engine and Module 2

The 1-minute scalper is split into three independent modules:

| Module | Strategy | Best environment | Question it asks |
|---|---|---|---|
| Module 1 | `vwap_band_reversal` | balanced / range / mean-reversion sessions | Did SPY stretch outside a VWAP band and fail back inside? |
| Module 2 | `vwap_trend_continuation` | clean intraday trend sessions | Is the trend intact, and did a pullback hold VWAP/EMA support or resistance? |
| Module 3 | `vwap_trend_start` | early trend-transition sessions | Did a fresh 1m EMA cross start holding VWAP/EMA support before macro reaches full trend? |

The macro engine exists so Module 2 does **not** decide the trend from
the 1-minute chart alone. The engine uses higher-timeframe context for
regime detection, then uses the 1-minute chart only for the entry
trigger:

| Timeframe | Role |
|---|---|
| 5m | Primary macro trend state: VWAP, VWAP slope, EMA stack, closes above/below VWAP, and recent structure. |
| 15m | Optional confirmation layer. It must agree when `SCALPER_MACRO_TREND_USE_15M_CONFIRMATION=true`. |
| 1m | Entry trigger only: pullback, candle quality, reclaim/reject, stop, and targets. |

The macro engine consumes **closed 5-minute bars**. It also derives
15-minute bars from groups of three closed 5-minute bars when native 15m
bars are not passed separately. Like the 1m VWAP modules, the macro VWAP
uses session HLC3:

```text
source = (high + low + close) / 3
session_vwap = cumulative(source * volume) / cumulative(volume)
```

If a bar has no volume, the internal VWAP helper falls back to weight
`1.0` so the indicator can still advance deterministically in tests or
bad data snapshots.

#### Macro classifications

The detector returns one of three states:

| State | Meaning | Trading impact |
|---|---|---|
| `BULL_TREND` | 5m context is cleanly bullish, and optional 15m confirmation agrees if enabled. | Module 2 may evaluate **long continuation** only. |
| `BEAR_TREND` | 5m context is cleanly bearish, and optional 15m confirmation agrees if enabled. | Module 2 may evaluate **short continuation** only. |
| `NEUTRAL` | Trend is not clean enough, indicators are not ready, score is below threshold, or 15m confirmation is missing. | Module 2 produces no trade. Module 1 can still work as the range engine. Module 3 may evaluate only if the macro score is already leaning enough in one direction. |

If Module 2 is configured with
`SCALPER_VWAP_TREND_CONTINUATION_REQUIRE_MACRO_TREND=true` (default),
then:

```text
macro BULL_TREND + valid 1m continuation trigger = Module 2 long
macro BEAR_TREND + valid 1m continuation trigger = Module 2 short
macro NEUTRAL = no Module 2 trade
macro unavailable = no Module 2 trade
```

There is no separate "no-trade module". No signal simply means no trade.

Module 3 uses the same macro score but does not require full
`BULL_TREND` or `BEAR_TREND`. It exists for the moment just before a
clean trend is formally confirmed. For a long start, macro must not be
bearish, the score must be at least
`SCALPER_VWAP_TREND_START_MIN_MACRO_SCORE`, and the 5m close must be
above 5m VWAP when
`SCALPER_VWAP_TREND_START_REQUIRE_5M_VWAP_SIDE=true`. Shorts mirror the
same logic with a negative score and 5m close below VWAP.

#### Macro score

The macro detector uses a transparent score instead of one giant binary
condition. Bullish evidence adds points; bearish evidence subtracts
points.

Bullish components:

* `+1` when the latest 5m close is above 5m session VWAP.
* `+1` when 5m EMA fast is above 5m EMA mid by at least the configured
  minimum separation.
* `+1` when 5m EMA mid is above 5m EMA slow by at least the configured
  minimum separation.
* `+1` when 5m VWAP slope is greater than the configured minimum slope.
* `+1` when at least the required number of recent 5m closes are above
  5m VWAP.
* `+1` when recent 5m structure is bullish. This can come from a true
  recent higher-high breakout or from a pullback that held the prior
  range low and reclaimed above the prior range midpoint plus EMA9.
* `+1` when optional 15m confirmation is bullish.

Bearish components mirror the same logic:

* `-1` when the latest 5m close is below 5m session VWAP.
* `-1` when 5m EMA fast is below 5m EMA mid by at least the configured
  minimum separation.
* `-1` when 5m EMA mid is below 5m EMA slow by at least the configured
  minimum separation.
* `-1` when 5m VWAP slope is less than the negative configured minimum
  slope.
* `-1` when at least the required number of recent 5m closes are below
  5m VWAP.
* `-1` when recent 5m structure is bearish. This can come from a true
  recent lower-low breakdown or from a pullback that held below the
  prior range high and rejected below the prior range midpoint plus EMA9.
* `-1` when optional 15m confirmation is bearish.

The threshold is configurable:

```text
score >= SCALPER_MACRO_TREND_SCORE_THRESHOLD  -> BULL_TREND
score <= -SCALPER_MACRO_TREND_SCORE_THRESHOLD -> BEAR_TREND
otherwise                                     -> NEUTRAL
```

The default threshold is `5`. This means the detector needs several
pieces of trend evidence to agree before it lets Module 2 trade.

#### Structure model

The structure code deliberately separates **breakouts** from **range
holds**:

| Field | Meaning |
|---|---|
| `higher_high` | Latest candle high broke above the prior lookback range high. |
| `lower_low` | Latest candle low broke below the prior lookback range low. |
| `held_prior_range_low` | Latest candle did not break the prior range low. This is a hold, not a true higher low. |
| `held_prior_range_high` | Latest candle did not break the prior range high. This is a hold, not a true lower high. |
| `recent_higher_high_detected` | Any candle inside the configured structure lookback made a higher-high breakout. |
| `recent_lower_low_detected` | Any candle inside the configured structure lookback made a lower-low breakdown. |
| `bullish_range_hold` | Pullback held the prior range low, closed above the prior range midpoint, and closed above EMA9. |
| `bearish_range_hold` | Pullback held below the prior range high, closed below the prior range midpoint, and closed below EMA9. |
| `structure_mode` | `breakout`, `range_hold`, or `neutral`. |

This matters for Module 2. A trend-continuation entry often fires after a
pullback, before price makes a fresh high or low. The signal candle does
not need to be the breakout candle. Module 2 accepts either recent
structure breakout inside the lookback window or a valid range-hold
reclaim/reject context.

#### 5m and 15m readiness

The macro engine refuses to classify a clean trend too early:

* It needs at least `SCALPER_MACRO_TREND_MIN_5M_SESSION_BARS` closed 5m
  bars.
* If 15m confirmation is enabled, it also needs at least
  `SCALPER_MACRO_TREND_MIN_15M_SESSION_BARS` closed 15m bars.

Before those counts are ready, the macro state remains `NEUTRAL` and the
debug payload shows a rejection reason such as
`insufficient_5m_session_bars` or `insufficient_15m_session_bars`.

#### Module 2 long continuation

Module 2 long is only allowed in `BULL_TREND`. After macro approval, the
1m trigger must still prove the pullback held:

1. The 1m module is enabled.
2. The bar is inside the existing scalper trading window.
3. At least `SCALPER_VWAP_TREND_CONTINUATION_MIN_SESSION_BARS` closed 1m
   bars exist.
4. Current 1m close is above 1m session VWAP.
5. 1m VWAP slope is rising by at least the configured point threshold.
6. 1m EMA fast is above 1m EMA slow by at least the configured point
   separation.
7. The required count of recent 1m closes are above VWAP.
8. Recent 1m structure is bullish: either a higher-high breakout
   occurred within the configured lookback, or the pullback held the
   prior range low and reclaimed above the prior range midpoint plus
   EMA fast.
9. A recent pullback touched or came near VWAP, EMA fast, or EMA slow.
10. The pullback did not close decisively below VWAP or EMA slow.
11. Current candle is bullish.
12. Body ratio is at least the configured minimum.
13. Close location is strong, meaning the candle closes in the upper
    part of its range.
14. Current candle closes above EMA fast or above the prior candle high
    by the reclaim buffer.
15. Stop distance is inside the configured min/max range.

Plain English: in a bullish macro trend, SPY must pull back into VWAP or
EMA support without breaking the trend, then print a strong 1m bullish
confirmation candle.

#### Module 2 short continuation

Module 2 short is the mirror image and is only allowed in `BEAR_TREND`:

1. Current 1m close is below 1m session VWAP.
2. 1m VWAP slope is falling by at least the configured point threshold.
3. 1m EMA fast is below 1m EMA slow by at least the configured point
   separation.
4. The required count of recent 1m closes are below VWAP.
5. Recent 1m structure is bearish: either a lower-low breakdown
   occurred within the configured lookback, or the pullback held below
   the prior range high and rejected below the prior range midpoint plus
   EMA fast.
6. A recent pullback touched or came near VWAP, EMA fast, or EMA slow.
7. The pullback did not close decisively above VWAP or EMA slow.
8. Current candle is bearish.
9. Body ratio and close location pass.
10. Current candle closes below EMA fast or below the prior candle low
    by the reclaim/reject buffer.
11. Stop distance is inside the configured min/max range.

Plain English: in a bearish macro trend, SPY must pull back into VWAP or
EMA resistance without breaking the trend, then print a strong 1m bearish
confirmation candle.

#### Module 3 trend start

Module 3 is a separate early trend-start strategy. It does **not** change
Module 2. It is more permissive on macro trend, but stricter about a
fresh 1m EMA cross:

* Long start: macro is not `BEAR_TREND`, macro score is above the start
  threshold, 1m close is above VWAP, VWAP slope is not negative beyond
  the configured threshold, EMA fast is above EMA slow with separation,
  and a bullish EMA cross happened within the recent lookback.
* Short start: macro is not `BULL_TREND`, macro score is below the
  negative start threshold, 1m close is below VWAP, VWAP slope is not
  positive beyond the configured threshold, EMA fast is below EMA slow
  with separation, and a bearish EMA cross happened within the recent
  lookback.

After the fresh cross, price must pull back into the VWAP/EMA/band area
without decisively breaking VWAP or EMA slow. The confirmation candle
must have the configured body ratio, close location, and reclaim/reject
buffer. Stops and targets use the same underlying-point R model as the
other 1m modules, but Module 3 has its own stop buffer, min/max stop
distance, fail-fast, and max-hold settings.

#### Pullback logic

For longs, the pullback detector looks back over recent closed 1m bars
before the signal candle and checks whether price touched or came near:

* 1m VWAP,
* 1m EMA fast,
* 1m EMA slow.

It rejects the pullback if any candle closes more than
`SCALPER_VWAP_TREND_CONTINUATION_MAX_BREAK_BEYOND_VWAP_POINTS` below
VWAP or EMA slow. Shorts use the same logic above VWAP/EMA resistance.

The debug payload records:

* `pullback_detected`
* `touched_vwap`
* `touched_ema9`
* `touched_ema21`
* `near_vwap`
* `near_ema21`
* `invalid_pullback_break`
* pullback swing low/high used for the stop

Structure debug records the lookback range used by the decision:

* `structure_lookback_bars`
* `structure_prior_high`
* `structure_prior_low`
* `structure_prior_midpoint`
* `latest_high`, `latest_low`, `latest_close`
* `recent_higher_high_detected`, `recent_lower_low_detected`
* `held_prior_range_low`, `held_prior_range_high`
* `bullish_structure`, `bearish_structure`, `structure_mode`

#### Stops, targets, and exits

Module 2 builds the trade in SPY underlying points, then the shared
scalper trader manages the selected 0DTE option.

| Item | Long | Short |
|---|---|---|
| Entry | signal candle close | signal candle close |
| Stop | `min(signal low, pullback swing low) - dynamic_buffer` | `max(signal high, pullback swing high) + dynamic_buffer` |
| Dynamic buffer | `max(STOP_BUFFER_POINTS, STOP_BUFFER_ATR_MULT * ATR_1M)` | same |
| Reject if risk too small | below `SCALPER_VWAP_TREND_CONTINUATION_MIN_STOP_DISTANCE_POINTS` | same |
| Reject if risk too large | above `SCALPER_VWAP_TREND_CONTINUATION_MAX_STOP_DISTANCE_POINTS` | same |
| Target 1 | entry + `1R` by default | entry - `1R` by default |
| Target 2 | entry + `1.5R` by default | entry - `1.5R` by default |
| Fail-fast | exit if price has not moved enough in favor after the configured seconds | same |
| Max hold | force exit after configured seconds | same |

`POINTS` means decimal SPY points. For example, `0.05` means five cents
on SPY.

Fail-fast is optional. Set `SCALPER_FAIL_FAST_SECONDS=0` or the
module-specific fail-fast seconds to `0` to disable that early exit and
let the trade rely on stop/target plus the hard time stop. The current
paper-trading `.env` uses `0` for fail-fast, so the practical catch-all
exit is the time stop.

#### Module 2 anti-extension filters

Module 2 also rejects technically valid continuation signals when the
entry is too late in an already stretched trend:

* Longs reject when `entry - 1m VWAP` is greater than
  `max(MAX_DISTANCE_FROM_VWAP_POINTS, MAX_DISTANCE_FROM_VWAP_ATR_MULT *
  ATR_1M)`. Shorts mirror the same rule below VWAP.
* If the pullback only touched EMA9, and did not touch EMA21 or VWAP,
  Module 2 can require a deeper pullback once distance from VWAP is more
  than the configured ATR threshold.
* The optional headroom filter rejects longs when recent upside headroom
  is less than the configured R multiple, and rejects shorts when recent
  downside headroom is too small.

The debug payload records `distance_from_vwap_points`,
`distance_from_vwap_atr`, `max_allowed_distance_from_vwap`,
`ema9_only_pullback`, `headroom_r`, and `module2_trend_phase`
(`NORMAL`, `MATURE`, or `EXTENDED`).

#### Module resolution

All 1m modules are evaluated on the same closed 1m bar. The resolver is
intentionally simple:

| Signals on the bar | Engine action |
|---|---|---|
| no module signal | no trade |
| one module signal | use that signal if option/risk gates pass |
| two or more same-direction signals | choose the higher regime-adjusted score |
| any opposite-direction signals | skip and log `conflicting_modules` |

Regime adjustment is only a tie-breaker when both modules produce valid
same-direction signals:

* In `NEUTRAL`, Module 1 receives a small preference and Module 2 gets a
  small penalty. Module 3 receives a smaller neutral preference because
  it is designed for early trend starts.
* In `BULL_TREND`, Module 2 long continuation receives a boost.
* In `BEAR_TREND`, Module 2 short continuation receives a boost.
* Module 3 receives a smaller boost when it agrees with a confirmed macro
  trend.
* Module 1 signals that fight the macro trend receive a penalty.

This score does **not** predict a win. It only chooses between already
valid same-direction signals and improves logging/backtest analysis.

#### Debug and UI

The scalper chart exposes both regime layers:

* macro trend pill: `BULL_TREND`, `BEAR_TREND`, or `NEUTRAL`;
* 1m trend-continuation state: ready/not ready, VWAP, VWAP slope, EMA
  values, ATR, and the last rejection reason.
* the trend-reason panel, which explains the 5m close vs VWAP, 5m VWAP
  slope, EMA stack, 5m closes above/below VWAP, 5m structure mode, 15m
  confirmation, and the live 1m continuation state.

Module 2 accepted/rejected debug includes:

* `macro_trend`, `macro_trend_score`, and full `macro_debug`;
* `vwap_1m`, `vwap_5m`, `vwap_15m`;
* `vwap_slope` and `vwap_slope_5m`;
* `ema9_1m`, `ema21_1m`, `ema9_5m`, `ema21_5m`, `ema50_5m`;
* `atr_1m`, `body_ratio`, `close_location`;
* pullback fields, structure fields, stop distance, target 1, target 2;
* `rejection_reason` when blocked.

The live scalper chart also shows open-position P&L near the graph from
streaming option quotes. Manual chart controls can buy a selected SPY
call/put, leave strike selection on `Auto`, or override the strike from
the nearby-strike dropdown before buying or arming a chart limit trigger.
Manual positions are marked for P&L but skip automated strategy exits,
so they should be closed manually from the UI or IBKR.

Trade detail pages include 5s, 1m, 5m, 15m, and daily charts. The 1m
chart is the relevant setup chart for Module 1/2/3 entries, while the 5s
chart is the execution/exit detail. Hovering a trade-detail chart shows
the candle OHLC plus ATR and RSI for the hovered bar when available.

Common Module 2 rejection reasons:

| Reason | Meaning |
|---|---|
| `macro_trend_unavailable` | Module 2 requires macro but no macro result was available. |
| `macro_not_trending:NEUTRAL` | Macro score is not strong enough for trend continuation. |
| `macro_not_bull:*` | A long was checked but macro was not `BULL_TREND`. |
| `macro_not_bear:*` | A short was checked but macro was not `BEAR_TREND`. |
| `insufficient_1m_session_bars` | The 1m module is still warming up. |
| `vwap_slope_not_rising` / `vwap_slope_not_falling` | 1m VWAP slope does not confirm continuation. |
| `ema9_not_cleanly_above_ema21` / `ema9_not_cleanly_below_ema21` | EMA separation is not meaningful enough. |
| `no_pullback` | Price did not pull back into VWAP/EMA support or resistance. |
| `body_ratio_too_small` | The confirmation candle body is too weak. |
| `close_location_too_weak` | The confirmation candle did not close strongly enough. |
| `stop_distance_too_small` / `stop_distance_too_large` | The underlying stop is outside the allowed risk envelope. |

#### Macro and Module 2 configuration

```bash
# --- macro trend engine ---
SCALPER_MACRO_TREND_ENABLED=true
SCALPER_MACRO_TREND_USE_15M_CONFIRMATION=true
SCALPER_MACRO_TREND_5M_FAST_EMA=9
SCALPER_MACRO_TREND_5M_MID_EMA=21
SCALPER_MACRO_TREND_5M_SLOW_EMA=50
SCALPER_MACRO_TREND_15M_FAST_EMA=9
SCALPER_MACRO_TREND_15M_SLOW_EMA=21
SCALPER_MACRO_TREND_MIN_5M_SESSION_BARS=12
SCALPER_MACRO_TREND_MIN_15M_SESSION_BARS=4
SCALPER_MACRO_TREND_VWAP_SLOPE_LOOKBACK_BARS=4
SCALPER_MACRO_TREND_MIN_VWAP_SLOPE_POINTS=0.03
SCALPER_MACRO_TREND_MIN_EMA_SEPARATION_POINTS=0.03
SCALPER_MACRO_TREND_REQUIRED_5M_CLOSES_ABOVE_BELOW_VWAP=3
SCALPER_MACRO_TREND_5M_CLOSES_LOOKBACK=4
SCALPER_MACRO_TREND_5M_STRUCTURE_LOOKBACK_BARS=4
SCALPER_MACRO_TREND_SCORE_THRESHOLD=5

# --- Module 2: 1m VWAP/EMA trend continuation ---
SCALPER_VWAP_TREND_CONTINUATION_ENABLED=true
SCALPER_VWAP_TREND_CONTINUATION_REQUIRE_MACRO_TREND=true
SCALPER_VWAP_TREND_CONTINUATION_MIN_SESSION_BARS=15
SCALPER_VWAP_TREND_CONTINUATION_FAST_EMA=9
SCALPER_VWAP_TREND_CONTINUATION_SLOW_EMA=21
SCALPER_VWAP_TREND_CONTINUATION_ATR_PERIOD_1M=14
SCALPER_VWAP_TREND_CONTINUATION_VWAP_SLOPE_LOOKBACK_BARS=4
SCALPER_VWAP_TREND_CONTINUATION_MIN_VWAP_SLOPE_POINTS=0.03
SCALPER_VWAP_TREND_CONTINUATION_MIN_EMA_SEPARATION_POINTS=0.03
SCALPER_VWAP_TREND_CONTINUATION_REQUIRED_CLOSES_ABOVE_BELOW_VWAP=3
SCALPER_VWAP_TREND_CONTINUATION_CLOSES_LOOKBACK=4
SCALPER_VWAP_TREND_CONTINUATION_STRUCTURE_LOOKBACK_BARS=4
SCALPER_VWAP_TREND_CONTINUATION_PULLBACK_LOOKBACK_BARS=5
SCALPER_VWAP_TREND_CONTINUATION_PULLBACK_TOLERANCE_POINTS=0.05
SCALPER_VWAP_TREND_CONTINUATION_PULLBACK_MAX_DISTANCE_FROM_VWAP_POINTS=0.40
SCALPER_VWAP_TREND_CONTINUATION_PULLBACK_MAX_DISTANCE_FROM_EMA21_POINTS=0.30
SCALPER_VWAP_TREND_CONTINUATION_REQUIRE_PULLBACK_TOUCH=true
SCALPER_VWAP_TREND_CONTINUATION_MAX_BREAK_BEYOND_VWAP_POINTS=0.08
SCALPER_VWAP_TREND_CONTINUATION_RECLAIM_BUFFER_POINTS=0.03
SCALPER_VWAP_TREND_CONTINUATION_MIN_BODY_RATIO=0.35
SCALPER_VWAP_TREND_CONTINUATION_MIN_CLOSE_LOCATION=0.60
SCALPER_VWAP_TREND_CONTINUATION_STOP_BUFFER_POINTS=0.05
SCALPER_VWAP_TREND_CONTINUATION_STOP_BUFFER_ATR_MULT=0.10
SCALPER_VWAP_TREND_CONTINUATION_MIN_STOP_DISTANCE_POINTS=0.08
SCALPER_VWAP_TREND_CONTINUATION_MAX_STOP_DISTANCE_POINTS=0.35
SCALPER_VWAP_TREND_CONTINUATION_TARGET1_R_MULT=1.0
SCALPER_VWAP_TREND_CONTINUATION_TARGET2_R_MULT=1.5
SCALPER_VWAP_TREND_CONTINUATION_FAIL_FAST_SECONDS=0
SCALPER_VWAP_TREND_CONTINUATION_FAIL_FAST_MIN_R=0.25
SCALPER_VWAP_TREND_CONTINUATION_MAX_HOLD_SECONDS=120
SCALPER_VWAP_TREND_CONTINUATION_MAX_DISTANCE_FROM_VWAP_POINTS=1.25
SCALPER_VWAP_TREND_CONTINUATION_MAX_DISTANCE_FROM_VWAP_ATR_MULT=6.0
SCALPER_VWAP_TREND_CONTINUATION_REQUIRE_DEEP_PULLBACK_WHEN_EXTENDED=true
SCALPER_VWAP_TREND_CONTINUATION_SHALLOW_PULLBACK_MAX_VWAP_DISTANCE_ATR=4.0
SCALPER_VWAP_TREND_CONTINUATION_USE_HEADROOM_FILTER=true
SCALPER_VWAP_TREND_CONTINUATION_MIN_HEADROOM_R=0.80
SCALPER_VWAP_TREND_CONTINUATION_HEADROOM_LOOKBACK_BARS=20

# --- Module 3: early VWAP/EMA trend start ---
SCALPER_VWAP_TREND_START_ENABLED=true
SCALPER_VWAP_TREND_START_MIN_SESSION_BARS=15
SCALPER_VWAP_TREND_START_FAST_EMA=9
SCALPER_VWAP_TREND_START_SLOW_EMA=21
SCALPER_VWAP_TREND_START_ATR_PERIOD_1M=14
SCALPER_VWAP_TREND_START_BAND_MULT=1.0
SCALPER_VWAP_TREND_START_MIN_MACRO_SCORE=3.0
SCALPER_VWAP_TREND_START_REQUIRE_5M_VWAP_SIDE=true
SCALPER_VWAP_TREND_START_CROSS_LOOKBACK_BARS=15
SCALPER_VWAP_TREND_START_VWAP_SLOPE_LOOKBACK_BARS=4
SCALPER_VWAP_TREND_START_MIN_VWAP_SLOPE_POINTS=0.0
SCALPER_VWAP_TREND_START_MIN_EMA_SEPARATION_POINTS=0.03
SCALPER_VWAP_TREND_START_REQUIRED_CLOSES_ABOVE_BELOW_VWAP=2
SCALPER_VWAP_TREND_START_CLOSES_LOOKBACK=4
SCALPER_VWAP_TREND_START_STRUCTURE_LOOKBACK_BARS=4
SCALPER_VWAP_TREND_START_PULLBACK_LOOKBACK_BARS=6
SCALPER_VWAP_TREND_START_PULLBACK_TOLERANCE_POINTS=0.05
SCALPER_VWAP_TREND_START_MAX_BREAK_BEYOND_VWAP_POINTS=0.08
SCALPER_VWAP_TREND_START_RECLAIM_BUFFER_POINTS=0.03
SCALPER_VWAP_TREND_START_MIN_BODY_RATIO=0.35
SCALPER_VWAP_TREND_START_MIN_CLOSE_LOCATION=0.60
SCALPER_VWAP_TREND_START_STOP_BUFFER_POINTS=0.05
SCALPER_VWAP_TREND_START_STOP_BUFFER_ATR_MULT=0.0
SCALPER_VWAP_TREND_START_USE_SUPPORT_STOP=true
SCALPER_VWAP_TREND_START_MIN_STOP_DISTANCE_POINTS=0.08
SCALPER_VWAP_TREND_START_MAX_STOP_DISTANCE_POINTS=0.45
SCALPER_VWAP_TREND_START_TARGET1_R_MULT=1.0
SCALPER_VWAP_TREND_START_TARGET2_R_MULT=1.5
SCALPER_VWAP_TREND_START_FAIL_FAST_SECONDS=0
SCALPER_VWAP_TREND_START_FAIL_FAST_MIN_R=0.25
SCALPER_VWAP_TREND_START_MAX_HOLD_SECONDS=120
```

The important mental model:

```text
Range day: Module 1 fades VWAP-band extremes.
Trend day: Module 2 buys or shorts pullbacks in the macro trend direction.
Early transition: Module 3 catches the first pullback after a fresh 1m EMA cross.
Mixed signals: skip.
No signal: no trade.
```

### Time-of-day gate

Outside RTH (09:30 – 16:00 ET) the bar gate refuses every bar and
**resets both state machines** so a leg that started in pre-market
can't bleed into the open. `SCALPER_SKIP_FIRST_N_MINUTES` /
`SCALPER_SKIP_LAST_N_MINUTES` shave off the front/back of RTH for
entries. Current default is **0 / 5**, so the scalper can evaluate from
the regular-session open while still avoiding the closing-cross drift.
The VWAP 1m band indicator still builds from the full RTH session,
including skipped minutes, but skipped minutes cannot emit trades.

### Risk gate (alerts-only mode)

Three caps protect against runaway alert spam:

* `SCALPER_MAX_ALERTS_PER_DAY` — daily budget (default **30**).
* `SCALPER_MAX_CONSECUTIVE_ALERTS` — N alerts in a row inside
  `SCALPER_LOCKOUT_MINUTES` triggers a self-imposed cool-down.
* `SCALPER_LOCKOUT_MINUTES` — duration of that lock-out (default
  **15 min**).

The session date rolls over on the ET trading date. A snapshot failure
on the option chain does **not** consume an alert slot.

### Contract picker (fire-time)

When a fire is approved, we ask `IBKRClient.atm_option_snapshot` for an
ATM 0DTE call (longs) or put (shorts), bounded by `dte_min=0,
dte_max=SCALPER_DTE_MAX` (default **1**). The snapshot returns
bid/ask/mid/IV/Δ/OI for the picked strike — those numbers ship in the
Telegram alert so you can sanity-check liquidity before clicking the
trade. Live fires are rejected when the selected contract fails the
scalper option filters: spread, minimum volume, minimum open interest,
and absolute delta range.

### Telegram alert format

```
🟢 SPY scalper · LONG
Strategy: breakout retest
Trigger: SPY 542.18 @ 2026-04-25T10:34:50-04:00
Leg: 541.61–542.30 → pullback 541.94
VWAP: 541.83
5m EMA: 541.50
Contract: SPY 20260425 542.00C (DTE 0)
Quote: bid 0.31 / ask 0.33 / mid 0.32
Greeks/Liq: Δ 0.49 · IV 23% · spread 6.3% · OI 18432
LONG pullback 35% of leg [541.61,542.30] confirmed @ 542.18
```

### Paper trader (PR3)

When `SCALPER_TRADE_ENABLED=true`, the `PaperTrader` turns FIRE events
into real (paper-account) IBKR option orders. Stops and targets are
tracked **on the SPY underlying**, not the option premium — when the
underlying breaches a level we close the option at market. This keeps
exits intuitive for an underlying-led strategy. Entry sizing uses the
option delta when available so risk can be capped before the order is
sent.

Lifecycle of one trade:

| Phase | Logic |
|---|---|
| **Entry** | Size is risk-based when option delta is available, capped by `SCALPER_MAX_TRADE_CONTRACTS`; otherwise it falls back to `SCALPER_TRADE_QTY`. Automated strategy entries post near the option mid plus `SCALPER_OPTION_ENTRY_LIMIT_OFFSET_CENTS`. Manual chart buys can be more aggressive with `SCALPER_MANUAL_ENTRY_PRICE_MODE=ask`, which posts at the current ask plus the same offset. If unfilled after `SCALPER_ENTRY_REPRICE_SECONDS` (default **2 s**), cancel, refresh the quote, re-post. Up to `SCALPER_MAX_REPRICE_ATTEMPTS` total (default **4**). If IBKR returns `Inactive`, the app stops retrying and surfaces the broker log message because that is an order-state rejection, not a normal limit miss. |
| **Stop v2 override** | VWAP-band trades use `max(SCALPER_STOP_BUFFER_CENTS, SCALPER_STOP_BUFFER_ATR_MULT * ATR_1M)` and reject stop distances outside `SCALPER_MIN_STOP_DISTANCE_POINTS` to `SCALPER_MAX_STOP_DISTANCE_POINTS`. |
| **Stop** | Initial stop = structural pullback extreme ± `SCALPER_STOP_BUFFER_CENTS` (default **5¢**), clamped by the leg origin. **R** = `|trigger − stop|`. |
| **Option hard stop** | If the option mark falls by `SCALPER_OPTION_HARD_STOP_PCT` from entry, close the remaining quantity even if the underlying stop has not printed. |
| **Target 1** | At `trigger + R × SCALPER_TARGET1_R_MULT` (default **1R**) we trim half the size at market. Stop moves to **breakeven** and trailing engages. |
| **Trailing stop** | Hybrid trail. The stop still uses recent `SCALPER_TRAIL_SWING_BARS` 5s swings, but it also locks profit by R milestones and can trail behind the best SPY print by a configurable R giveback. The final stop candidate only ratchets in our favor — it never loosens. |
| **Time stop** | Force-close the remainder after `SCALPER_MAX_HOLD_SECONDS` (default **120 s**). This is the catch-all exit and is currently the preferred safety exit. |
| **Fail-fast / runner** | Optional. If `SCALPER_FAIL_FAST_SECONDS > 0`, VWAP-band and 1m trend modules can exit early when price has not moved `SCALPER_FAIL_FAST_MIN_R` in favor. Set the seconds value to `0` to disable; the current `.env` does this. |
| **Loss cooldown** | After failed VWAP-band reversals, same-direction trades are cooled down with `SCALPER_COOLDOWN_AFTER_LOSS_SECONDS`; repeated failures can lock that direction until VWAP is touched. |
| **Daily P&L cap** | Realized P&L summed over the ET session date. Once it crosses `SCALPER_DAILY_LOSS_CAP_USD` (default **−$300**), new entries are blocked for the rest of the day. |
| **Shutdown** | Controlled by `SCALPER_CLOSE_POSITIONS_ON_SHUTDOWN`. Default is `false`: app shutdown leaves IBKR positions untouched and persists them for warmup. When `true`, graceful shutdown closes open scalper positions at market. |

Pyramiding is disabled — only **one open position per direction** at a
time. A long-side fire while we're already long is dropped. Manual UI
orders are tracked for quote/P&L display, but they intentionally skip
automated stop/target/time-stop handling and should be closed with the
manual Sell button or directly in IBKR.

### Configuration cheatsheet

```bash
# --- master switches ---
SCALPER_ENABLED=true            # turn the feed on (boots the scalper at lifespan)
SCALPER_AUTOSTART=true
SCALPER_CLIENT_ID=44            # defaults to IB_CLIENT_ID + 2
SCALPER_SYMBOL=SPY
SCALPER_TRADE_ENABLED=false     # alerts-only until you flip this to true
SCALPER_TRADE_QTY=1
SCALPER_CLOSE_POSITIONS_ON_SHUTDOWN=false # do not auto-close IBKR positions when app exits
SCALPER_RISK_SIZING_ENABLED=true
SCALPER_MAX_RISK_PER_TRADE_USD=15.0
SCALPER_MAX_TRADE_CONTRACTS=3
SCALPER_RISK_SIZING_FALLBACK_DELTA=0.60

# --- signal engine (5s) ---
SCALPER_IMPULSE_PULLBACK_ENABLED=true
SCALPER_BREAKOUT_RETEST_ENABLED=true
SCALPER_VWAP_RECLAIM_ENABLED=true
SCALPER_VWAP_GAIN_ENABLED=true
SCALPER_VWAP_LOSS_ENABLED=true
SCALPER_VWAP_BAND_REVERSAL_ENABLED=true
SCALPER_IMPULSE_MIN_PCT=0.0020         # 0.20%
SCALPER_IMPULSE_LOOKBACK_BARS=4        # 4×5s = 20s
SCALPER_PULLBACK_MIN_PCT=0.25
SCALPER_PULLBACK_MAX_PCT=0.45
SCALPER_ARM_TIMEOUT_S=60
SCALPER_FIRE_COOLDOWN_S=30
SCALPER_BIAS_EMA_PERIOD=20             # 5m EMA bias filter (0 disables)
SCALPER_STRUCTURE_FILTER_ENABLED=true  # require recent 5m break
SCALPER_STRUCTURE_LOOKBACK_BARS=6       # prior 30m range on 5m bars
SCALPER_STRUCTURE_BREAK_BUFFER_PCT=0.0003
SCALPER_STRUCTURE_VALID_BARS=6          # 0 keeps bias until failed/opposite break
SCALPER_BREAKOUT_RETEST_TOLERANCE_PCT=0.0008
SCALPER_BREAKOUT_RETEST_FAIL_PCT=0.0012
SCALPER_BREAKOUT_RETEST_TIMEOUT_S=300
SCALPER_VWAP_RECLAIM_MIN_EXCURSION_PCT=0.0004
SCALPER_VWAP_RECLAIM_BUFFER_PCT=0.0001
SCALPER_VWAP_RECLAIM_TIMEOUT_S=120
SCALPER_VWAP_RECLAIM_REQUIRE_STRUCTURE=false
SCALPER_VWAP_BAND_REVERSAL_BAND_MULT=1.25
SCALPER_VWAP_BAND_REVERSAL_BUFFER_PCT=0.0
SCALPER_VWAP_BAND_REVERSAL_RECLAIM_BUFFER_CENTS=0.03
SCALPER_VWAP_BAND_REVERSAL_MIN_PRIOR_DISTANCE_PCT=0.0
SCALPER_VWAP_BAND_REVERSAL_MIN_PRIOR_DISTANCE_CENTS=0.05
SCALPER_VWAP_BAND_REVERSAL_MIN_PRIOR_DISTANCE_ATR_MULT=0.15
SCALPER_VWAP_BAND_REVERSAL_ATR_PERIOD_1M=14
SCALPER_VWAP_BAND_REVERSAL_MIN_BODY_RATIO=0.35
SCALPER_VWAP_BAND_REVERSAL_MIN_SESSION_BARS=15
SCALPER_MIN_REWARD_TO_VWAP_R=0.80
SCALPER_MIN_VWAP_BAND_WIDTH_POINTS=0.25
SCALPER_VWAP_BAND_REVERSAL_REQUIRE_BODY_DIRECTION=true
SCALPER_VWAP_BAND_REVERSAL_REQUIRE_STRONG_CLOSE=true
SCALPER_VWAP_BAND_REVERSAL_MIN_CLOSE_LOCATION=0.60
SCALPER_VWAP_BAND_REVERSAL_REQUIRE_STRUCTURE=false
SCALPER_VWAP_BAND_REVERSAL_REQUIRE_TREND_FILTER=true
SCALPER_VWAP_BAND_REVERSAL_REQUIRE_VWAP_SLOPE_FILTER=true
SCALPER_VWAP_BAND_REVERSAL_MAX_VWAP_SLOPE_PCT=0.03
SCALPER_VWAP_BAND_REVERSAL_REQUIRE_EMA_FILTER=true
SCALPER_VWAP_BAND_REVERSAL_FAST_EMA=9
SCALPER_VWAP_BAND_REVERSAL_SLOW_EMA=21
SCALPER_VWAP_BAND_REVERSAL_EMA_SEPARATION_MIN_PCT=0.0002
SCALPER_VWAP_BAND_REVERSAL_TREND_LOOKBACK_BARS=3
SCALPER_VWAP_BAND_REVERSAL_SEED_HISTORY=true
SCALPER_VWAP_BAND_REVERSAL_HISTORY_DURATION=1 D

# --- macro trend + Module 2 (1m VWAP/EMA continuation) ---
SCALPER_MACRO_TREND_ENABLED=true
SCALPER_MACRO_TREND_USE_15M_CONFIRMATION=true
SCALPER_MACRO_TREND_5M_FAST_EMA=9
SCALPER_MACRO_TREND_5M_MID_EMA=21
SCALPER_MACRO_TREND_5M_SLOW_EMA=50
SCALPER_MACRO_TREND_15M_FAST_EMA=9
SCALPER_MACRO_TREND_15M_SLOW_EMA=21
SCALPER_MACRO_TREND_MIN_5M_SESSION_BARS=12
SCALPER_MACRO_TREND_MIN_15M_SESSION_BARS=4
SCALPER_MACRO_TREND_VWAP_SLOPE_LOOKBACK_BARS=4
SCALPER_MACRO_TREND_MIN_VWAP_SLOPE_POINTS=0.03
SCALPER_MACRO_TREND_MIN_EMA_SEPARATION_POINTS=0.03
SCALPER_MACRO_TREND_REQUIRED_5M_CLOSES_ABOVE_BELOW_VWAP=3
SCALPER_MACRO_TREND_5M_CLOSES_LOOKBACK=4
SCALPER_MACRO_TREND_5M_STRUCTURE_LOOKBACK_BARS=4
SCALPER_MACRO_TREND_SCORE_THRESHOLD=5
SCALPER_VWAP_TREND_CONTINUATION_ENABLED=true
SCALPER_VWAP_TREND_CONTINUATION_REQUIRE_MACRO_TREND=true
SCALPER_VWAP_TREND_CONTINUATION_MIN_SESSION_BARS=15
SCALPER_VWAP_TREND_CONTINUATION_FAST_EMA=9
SCALPER_VWAP_TREND_CONTINUATION_SLOW_EMA=21
SCALPER_VWAP_TREND_CONTINUATION_ATR_PERIOD_1M=14
SCALPER_VWAP_TREND_CONTINUATION_VWAP_SLOPE_LOOKBACK_BARS=4
SCALPER_VWAP_TREND_CONTINUATION_MIN_VWAP_SLOPE_POINTS=0.03
SCALPER_VWAP_TREND_CONTINUATION_MIN_EMA_SEPARATION_POINTS=0.03
SCALPER_VWAP_TREND_CONTINUATION_REQUIRED_CLOSES_ABOVE_BELOW_VWAP=3
SCALPER_VWAP_TREND_CONTINUATION_CLOSES_LOOKBACK=4
SCALPER_VWAP_TREND_CONTINUATION_STRUCTURE_LOOKBACK_BARS=4
SCALPER_VWAP_TREND_CONTINUATION_PULLBACK_LOOKBACK_BARS=5
SCALPER_VWAP_TREND_CONTINUATION_PULLBACK_TOLERANCE_POINTS=0.05
SCALPER_VWAP_TREND_CONTINUATION_PULLBACK_MAX_DISTANCE_FROM_VWAP_POINTS=0.40
SCALPER_VWAP_TREND_CONTINUATION_PULLBACK_MAX_DISTANCE_FROM_EMA21_POINTS=0.30
SCALPER_VWAP_TREND_CONTINUATION_REQUIRE_PULLBACK_TOUCH=true
SCALPER_VWAP_TREND_CONTINUATION_MAX_BREAK_BEYOND_VWAP_POINTS=0.08
SCALPER_VWAP_TREND_CONTINUATION_RECLAIM_BUFFER_POINTS=0.03
SCALPER_VWAP_TREND_CONTINUATION_MIN_BODY_RATIO=0.35
SCALPER_VWAP_TREND_CONTINUATION_MIN_CLOSE_LOCATION=0.60
SCALPER_VWAP_TREND_CONTINUATION_STOP_BUFFER_POINTS=0.05
SCALPER_VWAP_TREND_CONTINUATION_STOP_BUFFER_ATR_MULT=0.10
SCALPER_VWAP_TREND_CONTINUATION_MIN_STOP_DISTANCE_POINTS=0.08
SCALPER_VWAP_TREND_CONTINUATION_MAX_STOP_DISTANCE_POINTS=0.35
SCALPER_VWAP_TREND_CONTINUATION_TARGET1_R_MULT=1.0
SCALPER_VWAP_TREND_CONTINUATION_TARGET2_R_MULT=1.5
SCALPER_VWAP_TREND_CONTINUATION_MAX_HOLD_SECONDS=120
SCALPER_VWAP_TREND_CONTINUATION_FAIL_FAST_SECONDS=0
SCALPER_VWAP_TREND_CONTINUATION_FAIL_FAST_MIN_R=0.25
SCALPER_VWAP_TREND_CONTINUATION_MAX_DISTANCE_FROM_VWAP_POINTS=1.25
SCALPER_VWAP_TREND_CONTINUATION_MAX_DISTANCE_FROM_VWAP_ATR_MULT=6.0
SCALPER_VWAP_TREND_CONTINUATION_REQUIRE_DEEP_PULLBACK_WHEN_EXTENDED=true
SCALPER_VWAP_TREND_CONTINUATION_SHALLOW_PULLBACK_MAX_VWAP_DISTANCE_ATR=4.0
SCALPER_VWAP_TREND_CONTINUATION_USE_HEADROOM_FILTER=true
SCALPER_VWAP_TREND_CONTINUATION_MIN_HEADROOM_R=0.80
SCALPER_VWAP_TREND_CONTINUATION_HEADROOM_LOOKBACK_BARS=20

# --- Module 3: early VWAP/EMA trend start ---
SCALPER_VWAP_TREND_START_ENABLED=true
SCALPER_VWAP_TREND_START_MIN_SESSION_BARS=15
SCALPER_VWAP_TREND_START_FAST_EMA=9
SCALPER_VWAP_TREND_START_SLOW_EMA=21
SCALPER_VWAP_TREND_START_MIN_MACRO_SCORE=3.0
SCALPER_VWAP_TREND_START_REQUIRE_5M_VWAP_SIDE=true
SCALPER_VWAP_TREND_START_CROSS_LOOKBACK_BARS=15
SCALPER_VWAP_TREND_START_STRUCTURE_LOOKBACK_BARS=4
SCALPER_VWAP_TREND_START_PULLBACK_LOOKBACK_BARS=6
SCALPER_VWAP_TREND_START_STOP_BUFFER_POINTS=0.05
SCALPER_VWAP_TREND_START_STOP_BUFFER_ATR_MULT=0.10
SCALPER_VWAP_TREND_START_MAX_HOLD_SECONDS=120
SCALPER_VWAP_TREND_START_FAIL_FAST_SECONDS=0

# --- canonical 1m chart bars ---
SCALPER_NATIVE_1M_BARS_ENABLED=true
SCALPER_NATIVE_1M_DURATION=1 D
SCALPER_NATIVE_1M_USE_RTH=true
SCALPER_1M_BACKFILL_ENABLED=true
SCALPER_1M_BACKFILL_INTERVAL_SECONDS=20.0
SCALPER_1M_BACKFILL_MAX_LOOKBACK_MINUTES=45
SCALPER_RTH_ONLY=true
SCALPER_SKIP_FIRST_N_MINUTES=0
SCALPER_SKIP_LAST_N_MINUTES=5
SCALPER_MANUAL_STRIKE_PICKER_COUNT=31
SCALPER_MANUAL_STRIKE_PICKER_MAX_DRIFT_PCT=0.03

# --- risk caps (alerts) ---
SCALPER_MAX_ALERTS_PER_DAY=30
SCALPER_MAX_CONSECUTIVE_ALERTS=5
SCALPER_LOCKOUT_MINUTES=15

# --- contract picker ---
SCALPER_DTE_TARGET=0
SCALPER_DTE_MAX=1
SCALPER_OPTION_MAX_SPREAD_PCT=8
SCALPER_OPTION_MAX_SPREAD_CENTS=0.05
SCALPER_OPTION_ENTRY_LIMIT_OFFSET_CENTS=0.02
SCALPER_MANUAL_ENTRY_PRICE_MODE=ask       # manual chart buy: ask+offset; automated entries stay mid+offset
SCALPER_OPTION_MAX_FILL_WAIT_SECONDS=2
SCALPER_OPTION_MAX_CHASE_CENTS=0.03
SCALPER_REJECT_IF_UNDERLYING_MOVED_R_BEFORE_FILL=0.25
SCALPER_OPTION_MIN_VOLUME=500
SCALPER_OPTION_MIN_OPEN_INTEREST=0      # 0DTE OI can be stale intraday; use volume/spread first
SCALPER_OPTION_DELTA_MIN=0.40
SCALPER_OPTION_DELTA_MAX=0.60
SCALPER_OPTION_SELECTION_MODE=delta       # scalper picker: target delta before OI hubs
SCALPER_OPTION_TARGET_DELTA=0.50
SCALPER_OPTION_STRIKE_CANDIDATES=6
SCALPER_OPTION_MAX_STRIKE_DRIFT_PCT=0.01

# --- paper trader (PR3) ---
SCALPER_ENTRY_REPRICE_SECONDS=2.0
SCALPER_MAX_REPRICE_ATTEMPTS=4
SCALPER_STOP_BUFFER_CENTS=0.05
SCALPER_STOP_BUFFER_ATR_MULT=0.10
SCALPER_MIN_STOP_DISTANCE_POINTS=0.08
SCALPER_MAX_STOP_DISTANCE_POINTS=0.35
SCALPER_TARGET1_R_MULT=1.0
SCALPER_TARGET2_R_MULT=1.5
SCALPER_USE_VWAP_AS_FINAL_TARGET=true
SCALPER_OPTION_HARD_STOP_PCT=0.65
SCALPER_TRAIL_SWING_BARS=6             # 30s trailing window
SCALPER_TRAIL_R_LOCK_ENABLED=true
SCALPER_TRAIL_LOCK_STEP1_TRIGGER_R=1.5 # once best move >= 1.5R, lock +0.5R
SCALPER_TRAIL_LOCK_STEP1_STOP_R=0.5
SCALPER_TRAIL_LOCK_STEP2_TRIGGER_R=2.0 # once best move >= 2.0R, lock +1.0R
SCALPER_TRAIL_LOCK_STEP2_STOP_R=1.0
SCALPER_TRAIL_CHANDELIER_ENABLED=true
SCALPER_TRAIL_CHANDELIER_R_MULT=1.0    # trail best SPY print by 1R
SCALPER_TRAIL_MIN_IMPROVEMENT_POINTS=0.01
SCALPER_MAX_HOLD_SECONDS=120           # 2 min catch-all time stop
SCALPER_UNDERLYING_EXIT_TRIGGER_MODE=close   # back-compat default
SCALPER_UNDERLYING_STOP_TRIGGER_MODE=close   # safer: require 5s close beyond SL
SCALPER_UNDERLYING_TARGET_TRIGGER_MODE=touch # fast TP: 5s high/low touch, legacy behavior
SCALPER_FAIL_FAST_SECONDS=0            # 0 disables fail-fast
SCALPER_FAIL_FAST_MIN_R=0.25
SCALPER_COOLDOWN_AFTER_LOSS_SECONDS=180
SCALPER_MAX_SAME_DIRECTION_LOSSES=2
SCALPER_RESET_DIRECTION_LOCK_ON_VWAP_TOUCH=true
SCALPER_DAILY_LOSS_CAP_USD=-300.0

# Live 1m chart Fibonacci overlay
SCALPER_FIB_ENABLED=true
SCALPER_FIB_PRIMARY_TIMEFRAME=5m      # actionable 1m scalp context
SCALPER_FIB_CONTEXT_TIMEFRAME=15m     # faded larger intraday context
SCALPER_FIB_USE_PIVOTS=true
SCALPER_FIB_PIVOT_LEFT_BARS=2
SCALPER_FIB_PIVOT_RIGHT_BARS=2
SCALPER_FIB_LOOKBACK_BARS=20
SCALPER_FIB_MIN_SWING_POINTS=1.00
SCALPER_FIB_MIN_SWING_ATR_MULT=2.5
SCALPER_FIB_LEVELS=38.2,50,61.8,78.6
SCALPER_FIB_SHOW_ANCHORS=false
SCALPER_FIB_SHOW_23_6=false
SCALPER_FIB_CONFLUENCE_ENABLED=true
SCALPER_FIB_CONFLUENCE_TOLERANCE_POINTS=0.08
SCALPER_FIB_CONFLUENCE_TOLERANCE_ATR_MULT=0.25
SCALPER_FIB_SCORE_BONUS=1.0
SCALPER_FIB_USE_MACRO_DIRECTION=true
SCALPER_FIB_ALLOW_COUNTERTREND_IN_NEUTRAL=true
SCALPER_FIB_INVALIDATE_IF_BREAKS_100=true
SCALPER_FIB_MAX_SWING_AGE_BARS=12
SCALPER_FIB_MAX_EXTENSION_BEYOND_ZERO_POINTS=0.50
SCALPER_FIB_USE_PREVIOUS_SWING_FALLBACK=true
SCALPER_FIB_ALWAYS_SHOW=true
SCALPER_FIB_ALLOW_SESSION_RANGE_FALLBACK=true
SCALPER_FIB_ALLOW_PREVIOUS_SESSION_FALLBACK=true
SCALPER_FIB_ALLOW_LOOKBACK_RANGE_FALLBACK=true
SCALPER_FIB_FALLBACK_MIN_RANGE_POINTS=0.50
SCALPER_FIB_FALLBACK_LOOKBACK_BARS=80
SCALPER_FIB_FALLBACK_MAX_AGE_BARS=80

# Live 1m chart volume profile
SCALPER_VOLUME_PROFILE_ENABLED=true
SCALPER_VOLUME_PROFILE_BIN_SIZE_POINTS=0.05
SCALPER_VOLUME_PROFILE_VALUE_AREA_PCT=0.70
SCALPER_VOLUME_PROFILE_RTH_ONLY=true
SCALPER_VOLUME_PROFILE_FALLBACK_TO_CHART_SESSION=true
SCALPER_VOLUME_PROFILE_SEED_FROM_BARS=true
SCALPER_VOLUME_PROFILE_MAX_BINS=180
```

The Fibonacci overlay on the live 1m scalper chart is chart context
only. It does not create signals, change scores, submit orders, or
modify stops/targets.

The overlay draws two contexts:

* `5m` primary fib: actionable scalping context, drawn brighter.
* `15m` context fib: larger intraday structure, drawn faded.

Swings are detected from confirmed pivots instead of the raw highest
high / lowest low in the lookback window. A confirmed pivot low must
have higher lows on both sides; a confirmed pivot high must have lower
highs on both sides. The chart only draws the fib if the swing is large
enough:

```
swing_size >= max(SCALPER_FIB_MIN_SWING_POINTS,
                  SCALPER_FIB_MIN_SWING_ATR_MULT * ATR_source_timeframe)
```

When the macro engine is bullish, the fib selector prefers a recent
low-to-high impulse. When bearish, it prefers a recent high-to-low
impulse. In neutral regimes, the fib is shown as context only.

If the newest swing is still waiting for pivot confirmation or no valid
new swing exists, the chart can fall back to the most recent older valid
confirmed swing. That fallback is labeled `PRIOR_FALLBACK` in the chart
payload and is still only visual context.

If no confirmed pivot swing is available, `SCALPER_FIB_ALWAYS_SHOW=true`
keeps the live chart populated with logical chart-only fibs using this
fallback ladder:

1. `SESSION_RANGE`: current RTH session high/low.
2. `PREVIOUS_SESSION`: prior RTH session high/low, if present in buffers.
3. `LOOKBACK_RANGE`: high/low across the last fallback lookback bars.

These range fallbacks are explicitly marked `confluence_eligible=false`.
They keep useful levels visible, but they do not count as confirmed pivot
confluence and should not be treated as trade signals.

The confluence settings are documented for chart/debug use. In the
current chart-only implementation, Fibonacci levels do not alter module
scores or trade selection.

The live 1m chart also draws a chart-only volume profile on the right
side of the candle pane. It aggregates SPY volume by price, not by time:

* On restart, `SCALPER_VOLUME_PROFILE_SEED_FROM_BARS=true` seeds an
  approximate profile from cached 1m bars by spreading each bar's volume
  across its high-low range.
* While the feed is live, tick-by-tick last prints update the profile
  at the actual traded price.
* `SCALPER_VOLUME_PROFILE_BIN_SIZE_POINTS=0.05` groups SPY prints into
  five-cent price buckets.
* `SCALPER_VOLUME_PROFILE_VALUE_AREA_PCT=0.70` calculates the 70% value
  area around the point of control.
* `SCALPER_VOLUME_PROFILE_RTH_ONLY=true` keeps the profile anchored to
  regular trading hours even when the chart itself shows extended hours.
* `SCALPER_VOLUME_PROFILE_FALLBACK_TO_CHART_SESSION=true` draws an
  extended-hours profile before the first RTH bar exists; once RTH bars
  arrive, the profile resets to the regular-session profile.

The overlay highlights `POC` (point of control), `VAH`, and `VAL`. It
is visual context only; it does not create signals, change scores,
submit orders, or modify stops/targets.

### API surface

```
GET  /api/scalper/state         # feed + signal-machine + risk + trader summary
GET  /api/scalper/alerts?limit  # rolling 200-deep alert ring (newest first)
GET  /api/scalper/positions     # open + recently-closed paper positions w/ P&L
GET  /api/scalper/chart         # live 1m chart bars + indicators + signals + fibs + volume profile
GET  /api/scalper/manual-strikes # nearby option strikes for manual override
POST /api/scalper/manual-order  # manual UI buy/sell controls for tracked scalps
```

### What this scalper is *not*

* Not one single strategy. It is a module family: 5s momentum/retest
  modules, 1m mean reversion, 1m trend continuation, and 1m trend start.
* Not a prediction engine. The score classifies regime and resolves
  same-direction module ties; it is not a win-probability model.
* Not stat-arb / market-making. There is no quoting and no resting
  liquidity. Every automated entry is an active option order after a
  confirmed underlying signal.
* Not live-ready just because a backtest looks good. 0DTE option fills,
  spread widening, quote freshness, and slippage remain the main live
  risks.

### Module layout

```
scalper/
  __init__.py
  feed.py        # SpyFeed + SessionVWAP + native 1m stream + 1m/5m rollups
  signals.py     # SignalEngine (5s modules, 1m VWAP modules, macro trend)
  risk.py        # RiskGate (daily / consecutive caps, lockout)
  engine.py      # ScalperEngine (orchestrator + Telegram alerts)
  trader.py      # PaperTrader (entry, exits, trailing, P&L cap)
```

Everything is wired into [`app.py`](app.py)'s `lifespan` so a `uvicorn`
restart is a clean "stop everything → flush positions → reconnect →
re-arm".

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
- The SPY scalper replay is separate from the swing replay. It uses
  native 1m candles for Module 1/2/3 entries when available, native 5m
  and 15m candles for macro context, and real 5s bars for execution and
  exits. If native 1m/5m/15m data is missing, `--fetch-missing` can
  request it from IBKR before replay.

### Data model (SQLite tables added to `cache.db`)

| Table | What's stored |
| ----- | ------------- |
| `bars_1m` | Native historical 1-minute OHLCV for SPY closed-candle scalper entries. Used by Module 1/2/3 backtests and trade-detail setup charts. |
| `bars_5m` | Historical 5-minute OHLCV for each `(symbol, date)` inside the signal window + the forward window. Keyed `(symbol, ts_utc)`. |
| `bars_15m` | Native historical 15-minute OHLCV for macro confirmation when fetched. If missing, 15m macro bars can be derived from 5m data. |
| `bars_5s` | Historical 5-second OHLCV for SPY scalper replay. Keyed `(symbol, ts_utc)` and fetched in small RTH chunks to respect IBKR pacing. |
| `ticks` | Historical SPY tick streams for ML scalper research: Last trades, BidAsk quotes, and MidPoint ticks when IBKR provides them. Keyed by a deterministic tick hash and indexed by `(symbol, kind, ts_utc)`. |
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

# Scalper replay data: native 1m candles drive closed-candle entries,
# native 5m/15m candles drive macro trend, and 5s bars drive exits.
python -m backtest.bt_fetch_intraday --symbol SPY --timeframe 1m --start 2026-04-01 --end 2026-04-24
python -m backtest.bt_fetch_intraday --symbol SPY --timeframe 15m --start 2026-04-01 --end 2026-04-24
python -m backtest.bt_fetch_5m --symbol SPY --start 2026-04-01 --end 2026-04-24
python -m backtest.bt_fetch_5s --symbol SPY --start 2026-04-01 --end 2026-04-24

# Or let scalper replay fetch missing native 1m/5m/15m plus 5s bars first.
python -m backtest.bt_scalper_replay --symbol SPY --start 2026-04-01 --end 2026-04-24 --fetch-missing

# Tick ML research replay: fetch exact SPY Last/BidAsk/MidPoint ticks,
# label future target/stop outcomes from the tick sequence, then train
# and replay a walk-forward HistGradientBoostingClassifier.
python -m backtest.bt_fetch_ticks --symbol SPY --start 2026-04-01 --end 2026-04-24
python -m backtest.bt_tick_ml --symbol SPY --start 2026-04-01 --end 2026-04-24 --target-cents 0.25 --stop-cents 0.12 --hold 90
```

### Tick ML scalper architecture

The tick ML scalper is a **research/backtest strategy**, not a live
paper-trading trigger yet. Its purpose is to answer a narrow question:

> Given the tape state now, is SPY more likely to move +20/25/30 cents
> or -20/25/30 cents before hitting a tight stop inside 30-120 seconds?

It predicts the **SPY underlying**, then stores simulated trades as
`kind='scalper_ml'` in `backtest_trades`. Options are not traded by this
module yet; option P&L can be layered later by using quote snapshots
after the underlying signal proves out.

#### Data flow

```
IBKR historical ticks
  ├─ TRADES    -> ticks(kind='last')
  ├─ BID_ASK   -> ticks(kind='bidask')
  └─ MIDPOINT  -> ticks(kind='midpoint')

Cached context
  ├─ bars_5s   -> short-term candle structure
  └─ bars_5m   -> higher-timeframe regime

bt_tick_ml
  ├─ build past-only features at decision timestamps
  ├─ label target/stop outcome from future quote ticks
  ├─ train HistGradientBoostingClassifier with walk-forward splits
  └─ replay predicted trades tick by tick
```

#### Labeling

Each decision timestamp is evaluated against the exact future quote tick
sequence. The entry price is the current SPY midprice.

For a long label:

```
target = entry + target_cents
stop   = entry - stop_cents
LONG_WIN if target is touched before stop within max_hold_seconds
```

For a short label:

```
target = entry - target_cents
stop   = entry + stop_cents
SHORT_WIN if target is touched before stop within max_hold_seconds
```

If neither side wins cleanly, or both sides are ambiguous inside the
same future window, the row is labeled `NO_TRADE`. This intentionally
keeps the model conservative: it learns to fire only when one side has a
cleaner path than the other.

Config grid:

| Parameter | Default / choices | Meaning |
| --------- | ----------------- | ------- |
| `SCALPER_TICK_ML_TARGET_CENTS` | `0.25` | Main target in SPY dollars. `0.25` means 25 cents. |
| `SCALPER_TICK_ML_TARGET_GRID` | `0.20,0.25,0.30` | Research grid for target sensitivity. |
| `SCALPER_TICK_ML_STOP_CENTS` | `0.12` | Main stop in SPY dollars. |
| `SCALPER_TICK_ML_STOP_GRID` | `0.10,0.12,0.15,0.18` | Research grid for stop sensitivity. |
| `SCALPER_TICK_ML_MAX_HOLD_SECONDS` | `90` | Main max hold. |
| `SCALPER_TICK_ML_HOLD_GRID` | `30,60,90,120` | Research grid for holding window sensitivity. |

#### Features

All features are computed from information available **at or before**
the decision timestamp.

Tick/quote features:

| Feature family | Examples |
| -------------- | -------- |
| Spread and book pressure | bid/ask spread, bid size vs ask size imbalance |
| Midprice momentum | 1s, 3s, 5s, 10s, 30s midprice returns |
| Tape activity | rolling tick counts, rolling trade volume |
| Volume pressure | volume acceleration, cumulative volume delta |
| Aggression proxy | buy/sell imbalance inferred from prints at bid/ask |
| Volatility | 10s and 30s realized volatility |
| Location | distance from recent tick high/low, distance from tick VWAP |
| Event timing | time since last large trade |

5-second bar features:

| Feature family | Examples |
| -------------- | -------- |
| Candle momentum | recent 5s returns |
| Candle quality | body/range ratio, upper/lower wick ratios |
| Compression/expansion | rolling range z-score, rolling volatility |
| Volume context | 5s volume z-score |
| Local breakout location | distance from last 60-bar high/low |

5-minute context features:

| Feature family | Examples |
| -------------- | -------- |
| Trend regime | 20 EMA slope, trend direction |
| Higher-timeframe location | distance from rolling support/resistance |
| Candle context | previous 5m body/range and range |
| Session timing | minutes since open, minutes to close, cyclic time-of-day |

#### Model choice

The first model is `sklearn.ensemble.HistGradientBoostingClassifier`.
That choice is deliberate:

| Choice | Reason |
| ------ | ------ |
| Gradient-boosted trees | Work well on tabular market microstructure features without needing deep-learning scale. |
| Histogram implementation | Fast enough for many tick rows and repeated walk-forward experiments. |
| Class probabilities | Needed for threshold + long/short edge filters. |
| No sequence model first | Easier to audit for leakage and feature importance before trying LSTM/Transformer-style models. |

The model predicts three classes: `LONG_WIN`, `SHORT_WIN`, `NO_TRADE`.

#### Validation

Only **time-based walk-forward validation** is allowed.

The replay trains on the previous `SCALPER_TICK_ML_TRAIN_DAYS` sessions
and predicts the next `SCALPER_TICK_ML_TEST_DAYS` sessions. It never uses
random row splits because random splits would leak market regimes from
the future into the training set.

Leakage rules:

| Rule | Implementation |
| ---- | -------------- |
| No future features | Feature columns are built from rolling/as-of tick and bar state only. |
| Future only for labels | Future quote ticks are used only to decide target/stop outcome. |
| Date-based splits | Training and test sets are selected by session date. |
| No random shuffle | Rows remain in chronological order. |
| Replay cooldown | After a simulated trade, no new trade is allowed until cooldown expires. |

#### Replay / trade selection

At each decision timestamp, the model can enter only if all filters pass:

```
max(prob_long, prob_short) >= min_probability_threshold
abs(prob_long - prob_short) >= min_probability_edge
spread <= max_spread
inside allowed trading window
not inside cooldown
```

Defaults:

| Parameter | Default | Meaning |
| --------- | ------- | ------- |
| `SCALPER_TICK_ML_MIN_PROBABILITY_THRESHOLD` | `0.62` | Minimum confidence before any trade. |
| `SCALPER_TICK_ML_MIN_PROBABILITY_EDGE` | `0.08` | Minimum separation between long and short probabilities. |
| `SCALPER_TICK_ML_MAX_SPREAD` | `0.03` | Max SPY quote spread in dollars. |
| `SCALPER_TICK_ML_DECISION_INTERVAL_SECONDS` | `5` | Evaluate every N seconds instead of every tick. |
| `SCALPER_TICK_ML_COOLDOWN_SECONDS` | `30` | Cooldown after a simulated trade. |

Execution assumptions:

| Layer | Assumption |
| ----- | ---------- |
| Underlying signal | Entry and target/stop simulation use SPY midprice. |
| Spread filter | Wide SPY quotes block entries. |
| Slippage | Replay subtracts round-trip slippage from the underlying move. |
| Commissions | Configured placeholder exists; currently reports underlying move net of slippage. |
| Options | Not modeled yet. Future option replay should buy at ask and sell at bid unless better quote data is available. |

#### Reports

`bt_tick_ml` prints and persists a summary with:

| Report | Meaning |
| ------ | ------- |
| `label_counts` | How many rows became `LONG_WIN`, `SHORT_WIN`, `NO_TRADE`. |
| `win_rate` | Fraction of simulated ML trades with positive net move. |
| `expectancy` | Average net SPY move per trade after slippage. |
| `profit_factor` | Gross wins divided by gross losses. |
| `max_drawdown` | Max cumulative drawdown in SPY dollars. |
| `avg_hold_seconds` | Average simulated hold time. |
| `trades_per_day` | Trade frequency by active session. |
| `by_time_of_day` | Performance grouped in 30-minute buckets. |
| `by_volatility_regime` | Performance grouped by low/mid/high 30s realized volatility. |
| `comparison.existing_vwap_breakout_scalper` | Same-window summary of existing `kind='scalper'` trades, when present. |

#### Promotion path to live paper trading

The ML strategy should move to live paper trading only after these gates:

1. Multiple date ranges show positive out-of-sample expectancy.
2. Performance survives target/stop/hold grid changes.
3. It beats or complements the existing VWAP/breakout scalper.
4. Trade count is high enough to be meaningful but not spammy.
5. Time-of-day and volatility-regime reports do not show one fragile pocket carrying all results.
6. Option-level bid/ask execution assumptions are added before any live option order path.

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
- **Scalper replay isolation.** Re-running `bt_scalper_replay` clears
  only `kind='scalper'` rows for its run, so it cannot erase a normal
  candidate replay attached to the same `run_id`.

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
- **Scalper 5s fidelity.** `bt_scalper_replay` uses real cached `bars_5s`
  when available. Without that cache, it expands each cached 5m candle into
  a deterministic 5s path (`open -> low/high -> high/low -> close`). That
  fallback is useful for relative strategy tuning, but not a tick-accurate
  fill model.
- **Tick ML scalper.** `bt_tick_ml` uses cached Last/BidAsk/MidPoint ticks
  and time-based walk-forward validation only. Labels are built from future
  quote ticks, while features are computed from past ticks/bars only. It is
  a research replay, not a live trigger, until out-of-sample reports justify
  paper-trading integration.
- **Neutral earnings.** Real earnings risk is invisible; expect live
  performance to differ for names with frequent catalysts.
- **Survivorship.** `universe/sp100.py` is the *current* SP100. Names
  that exited the index during the backtest window don't appear.
- **Sector RS is recomputed per day** from the same sector ETF bars
  used live, so it's point-in-time correct.

See `backtest/` for the full module layout
(`bt_fetch_daily.py`, `bt_signal_walk.py`, `bt_fetch_5m.py`,
`bt_fetch_5s.py`, `bt_fetch_ticks.py`, `bt_replay.py`,
`bt_scalper_replay.py`, `bt_tick_ml.py`, `bt_config.py`,
`pure_triggers.py`, `clock.py`),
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
  bt_fetch_5s.py        # SPY 5s bars for scalper replay (RTH chunks, resumable)
  bt_fetch_ticks.py     # SPY historical Last/BidAsk/MidPoint ticks for ML scalper research
  bt_replay.py          # pure trigger replay + target/stop/timestop simulation;
                        # idempotent, dedupes concurrent fires, per-profile summary
  bt_scalper_replay.py  # SPY scalper replay over cached real 5s bars, with 5m fallback
  bt_tick_ml.py         # tick-level ML labels, walk-forward training, replay, reports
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
