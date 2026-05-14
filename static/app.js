// ---------------------------------------------------------------------------
// IBKR Swing Options Scanner - Frontend
// ---------------------------------------------------------------------------

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const state = {
  jobId: null,
  poll: null,
  sortBy: {
    puts: { col: "put_score", dir: -1 },
    calls: { col: "call_score", dir: -1 },
    all: { col: "symbol", dir: 1 },
  },
  data: { puts: [], calls: [], all: [], putsFiltered: [], callsFiltered: [] },
  cfg: null,
  // Map `${symbol}_${side}` -> state snapshot from /api/triggers/states.
  // Lets the UI show the current lifecycle state (NEW / ARMED / TRIGGERED /
  // COOLDOWN / INVALIDATED) and, for ARMED / NEW rows, which gates are
  // still missing before the trigger fires.
  triggerStates: new Map(),
  triggerStatesPoll: null,
  scalperPoll: null,
  scalperPositionsPoll: null,
  scalperTestOrderBusy: false,
  scalperManualOrderBusy: false,
  scalperManualStrikeRefreshAt: 0,
  scalperManualStrikePoll: null,
  scalperStrategyBusy: new Set(),
  scalperChartPoll: null,
  scalperChart: null,
  scalperChartSeries: null,
  scalperChartHasData: false,
  scalperChartBarCount: 0,
  scalperChartUserLocked: false,
  scalperChartProgrammaticRange: false,
  scalperChartVisibleLogicalRange: null,
  scalperOpenPositions: [],
  scalperChartLevelMode: null,
  scalperChartTpSlHandles: null,
  scalperChartOrderHandles: null,
  scalperChartFibHandles: null,
  scalperVolumeProfilePayload: null,
  scalper1mHyst: null,
  scalperChartOrderPlan: { entry: null, sl: null, tp: null },
  scalperPendingLimitOrders: [],
};

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
const fmt = {
  num: (v, d = 2) => v == null || Number.isNaN(v) ? "-" : Number(v).toFixed(d),
  pct: (v, d = 2) => v == null || Number.isNaN(v) ? "-" : (v * 100).toFixed(d) + "%",
  ivPct: (v, d = 1) => v == null || Number.isNaN(v) ? "-" : (v * 100).toFixed(d) + "%",
  rank: (v, d = 1) => v == null || Number.isNaN(v) ? "-" : Number(v).toFixed(d),
  int: (v) => v == null || Number.isNaN(v) ? "-" : Number(v).toLocaleString(),
  usdM: (v) => v == null || Number.isNaN(v) ? "-" : (v >= 1e9 ? (v/1e9).toFixed(1)+"B" : (v/1e6).toFixed(0)+"M"),
  usd: (v, d = 2) => {
    if (v == null || Number.isNaN(v)) return "-";
    const n = Number(v);
    return `${n < 0 ? "-" : ""}$${Math.abs(n).toFixed(d)}`;
  },
  signedUsd: (v, d = 2) => {
    if (v == null || Number.isNaN(v)) return "-";
    const n = Number(v);
    return `${n >= 0 ? "+" : "-"}$${Math.abs(n).toFixed(d)}`;
  },
  dte: (v) => {
    if (v == null || Number.isNaN(v)) return "-";
    if (v < 0) return "past";
    return Math.round(v) + "d";
  },
};

function scoreBadge(v) {
  if (v == null) return `<span class="badge score-lo">-</span>`;
  const cls = v >= 75 ? "score-hi" : v >= 50 ? "score-mid" : "score-lo";
  return `<span class="badge ${cls}">${fmt.num(v, 1)}</span>`;
}

// "as of" marker shown next to the scanner price. Scanner price comes
// from the last completed daily bar, so during a live session it's
// always yesterday's close — users were (rightly) confused by that
// when the live 5m bar price was several percent away.
function priceAsOfShort(iso) {
  if (!iso) return "";
  try {
    const d = new Date(iso);
    const s = d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
    return `<span class="asof-pill">as of ${s}</span>`;
  } catch (_) { return ""; }
}

// Optional row showing the live 5m bar close from the trigger engine,
// so the user can compare the scanner's daily-close price against the
// intraday tape. Only shown when we have a trigger state for this side.
function liveCloseRow(r, isCall) {
  const key = `${r.symbol}_${isCall ? "call" : "put"}`;
  const st = state.triggerStates.get(key);
  const liveClose = st && st.last_gates && st.last_gates.bar_close;
  const barTs = st && st.last_gates && st.last_gates.bar_ts;
  if (liveClose == null) return "";
  const barStr = barTs ? new Date(barTs).toLocaleTimeString() : "";
  const delta = (r.price != null && liveClose != null)
    ? ((liveClose - r.price) / r.price) : null;
  const deltaStr = delta == null ? "" :
    `<span class="live-delta ${delta >= 0 ? "up" : "down"}" title="Change vs scanner daily close">${delta >= 0 ? "+" : ""}${(delta*100).toFixed(2)}%</span>`;
  return `
    <div class="kv"><span class="k">Live 5m close</span>
      <span class="v">${fmt.num(liveClose)} <span class="asof-pill" title="Timestamp of the last 5m bar evaluated by the trigger engine.">${barStr}</span> ${deltaStr}</span>
    </div>`;
}

// Small marker next to "IV now" so the user can see at a glance whether
// the number comes from the continuous 30-day historical IV series or
// from a fresh ATM option snapshot. The latter is trusted more because
// IBKR's historical series occasionally emits stale / placeholder
// values on the trailing row (3% for a stock with 50% HV20 etc).
function ivSourcePill(source) {
  if (!source) return "";
  if (source === "live_atm") {
    return ` <span class="iv-src iv-live" title="Live ATM option IV from the most recent enrichment snapshot (preferred).">live</span>`;
  }
  if (source === "historical") {
    return ` <span class="iv-src iv-hist" title="Last plausible value from IBKR's OPTION_IMPLIED_VOLATILITY historical series. Enrichment hasn't provided a live ATM snapshot yet.">hist</span>`;
  }
  return "";
}

// Classify and format a put/call ratio. High = more puts traded/open than
// calls (bearish/defensive). Low = call-heavy (bullish/speculative).
// Extremes at both ends are often read as contrarian signals.
function pcRatioCell(v) {
  if (v == null || Number.isNaN(v)) return "-";
  let cls = "val", label = "neutral";
  if (v >= 1.5)      { cls = "val hi-iv";  label = "bearish extreme"; }
  else if (v >= 1.0) { cls = "val rsi-ob"; label = "defensive"; }
  else if (v >= 0.7) { cls = "val";        label = "balanced"; }
  else if (v >= 0.4) { cls = "val pos";    label = "bullish"; }
  else               { cls = "val lo-iv";  label = "bullish extreme"; }
  return `<span class="${cls}" title="${label} — puts/calls = ${v.toFixed(2)}">${v.toFixed(2)}</span>`;
}

function pcRatioBlock(r) {
  const hasAny = r.pc_volume_ratio != null || r.pc_oi_ratio != null
              || r.call_option_oi != null || r.put_option_oi != null
              || r.call_option_volume != null || r.put_option_volume != null;
  if (!hasAny) return "";
  const volStr = (r.call_option_volume != null || r.put_option_volume != null)
    ? `${fmt.int(r.put_option_volume)} / ${fmt.int(r.call_option_volume)}` : "-";
  const oiStr = (r.call_option_oi != null || r.put_option_oi != null)
    ? `${fmt.int(r.put_option_oi)} / ${fmt.int(r.call_option_oi)}` : "-";
  return `
        <h4 style="margin-top:14px">Put/Call sentiment <span class="hint" title="Chain-wide aggregates from IBKR generic ticks 100 (volume) and 101 (open interest). Ratios are puts/calls. &gt;1.5 = bearish extreme (often contrarian bullish); &lt;0.4 = bullish extreme (often contrarian bearish); ~0.7-1.0 = balanced.">(chain-wide)</span></h4>
        <div class="kv"><span class="k">P/C volume</span><span class="v">${pcRatioCell(r.pc_volume_ratio)}</span></div>
        <div class="kv"><span class="k">P/C open int.</span><span class="v">${pcRatioCell(r.pc_oi_ratio)}</span></div>
        <div class="kv"><span class="k">Put / Call vol</span><span class="v">${volStr}</span></div>
        <div class="kv"><span class="k">Put / Call OI</span><span class="v">${oiStr}</span></div>`;
}

// Signal overlays — Bollinger squeeze, breakout continuation, sector RS.
// These are contextual signal overlays (not standalone strategies) that
// tilt the score for / against a candidate. Grouped here so users can
// see which overlays fired on a given name and why the scoring factor
// breakdown looks the way it does.
function signalOverlaysBlock(r, isCall) {
  const hasBB = r.bb_bandwidth_pctl != null;
  const hasBO = r.breakout_up || r.breakout_down
             || r.breakout_recent_high != null || r.breakout_recent_low != null;
  const hasSector = r.sector_etf || r.sector_rank != null;
  if (!hasBB && !hasBO && !hasSector) return "";

  const bbCell = () => {
    if (r.bb_bandwidth_pctl == null) return "-";
    const pctl = Number(r.bb_bandwidth_pctl);
    const cls = r.bb_squeezed ? "val lo-iv"
              : pctl <= 25 ? "val pos"
              : pctl >= 75 ? "val hi-iv" : "val";
    const tag = r.bb_squeezed ? "SQUEEZE" : (pctl <= 25 ? "tight" : (pctl >= 75 ? "expanded" : "normal"));
    return `<span class="${cls}" title="Bollinger bandwidth percentile vs. last 120 trading days. SQUEEZE = in the bottom tier (rare compression). Tight bands historically precede directional expansions.">${pctl.toFixed(0)}% · ${tag}</span>`;
  };

  const boCell = () => {
    const side = isCall ? "up" : "down";
    const did = isCall ? r.breakout_up : r.breakout_down;
    const pct = isCall ? r.breakout_pct_up : r.breakout_pct_down;
    const lvl = isCall ? r.breakout_recent_high : r.breakout_recent_low;
    if (lvl == null) return "-";
    const cls = did ? "val pos" : "val";
    const label = did
      ? (isCall ? "BREAKOUT ↑" : "BREAKDOWN ↓")
      : "within range";
    const pctStr = pct == null ? "" : ` · ${(pct * 100).toFixed(2)}%`;
    return `<span class="${cls}" title="Has today's close ${isCall ? "cleared the prior 20-day high" : "broken the prior 20-day low"}? Full breakout score requires volume ≥ 1.3× average.">${label} · ref ${fmt.num(lvl)}${pctStr}</span>`;
  };

  const volCell = () => {
    if (r.breakout_volume_ratio == null) return "-";
    const v = Number(r.breakout_volume_ratio);
    const cls = v >= 1.5 ? "val pos" : v >= 1.0 ? "val" : "val lo-iv";
    return `<span class="${cls}" title="Today's volume / 20-day average daily volume. Healthy continuation breaks usually happen on ≥ 1.5× average.">${v.toFixed(2)}×</span>`;
  };

  const sectorCell = () => {
    if (!r.sector_etf) {
      return `<span class="val" title="Symbol is not in the sector map — sector score is treated as neutral (40).">unmapped</span>`;
    }
    const rank = r.sector_rank;
    const total = r.sector_total;
    const ret = r.sector_return;
    if (rank == null || total == null) {
      return `<span class="val">${r.sector_etf}</span>`;
    }
    // CALL likes top-ranked sectors, PUT likes bottom-ranked.
    const isFavorable = isCall ? rank <= Math.ceil(total / 3) : rank >= total - Math.floor(total / 3) + 1;
    const cls = isFavorable ? "val pos" : (isCall ? (rank >= total - 2 ? "val lo-iv" : "val") : (rank <= 3 ? "val lo-iv" : "val"));
    const retStr = ret == null ? "" : ` · ${(ret * 100).toFixed(2)}%`;
    return `<span class="${cls}" title="${r.sector || r.sector_etf} ranked ${rank}/${total} over the last 20d. ${isCall ? "Calls favor top-ranked sectors" : "Puts favor bottom-ranked sectors"} for tailwind.">${r.sector_etf} #${rank}/${total}${retStr}</span>`;
  };

  const modeTag = () => {
    const m = isCall ? r.mode_call : r.mode_put;
    if (m === "breakout") {
      return `<span class="iv-src iv-live" style="margin-left:6px" title="Directional score dominated by the breakout-continuation signal rather than the classic pullback setup.">breakout signal</span>`;
    }
    return "";
  };

  const rows = [];
  if (hasBB) rows.push(`<div class="kv"><span class="k">Bollinger bandwidth <span class="hint" title="Percentile of current bandwidth in the last 120 trading days. Low = squeezed.">(pctl)</span></span><span class="v">${bbCell()}</span></div>`);
  if (hasBO) {
    rows.push(`<div class="kv"><span class="k">${isCall ? "Break above 20d high" : "Break below 20d low"}</span><span class="v">${boCell()}</span></div>`);
    rows.push(`<div class="kv"><span class="k">Volume vs 20d avg</span><span class="v">${volCell()}</span></div>`);
  }
  if (hasSector) rows.push(`<div class="kv"><span class="k">Sector RS</span><span class="v">${sectorCell()}</span></div>`);

  return `
        <h4 style="margin-top:14px">Signal overlays ${modeTag()}</h4>
        ${rows.join("")}`;
}

function trendCell(label) {
  const L = String(label || "flat");
  if (L === "up") return `<span class="trend-up">▲ up</span>`;
  if (L === "down") return `<span class="trend-down">▼ down</span>`;
  return `<span class="trend-flat">─ flat</span>`;
}

function rsiCell(v, side, cfg) {
  if (v == null) return "-";
  let cls = "";
  if (cfg) {
    if (side === "put" && v >= (cfg.overbought_rsi ?? 70)) cls = "rsi-ob";
    if (side === "call" && v <= (cfg.oversold_rsi ?? 30)) cls = "rsi-os";
  }
  return `<span class="val ${cls}">${fmt.num(v, 1)}</span>`;
}

function ivBadge(rank) {
  if (rank == null) return "-";
  let cls = "val";
  if (rank <= 30) cls += " lo-iv";
  else if (rank >= 70) cls += " hi-iv";
  return `<span class="${cls}">${fmt.rank(rank)}</span>`;
}

function proxCell(pct, kind) {
  if (pct == null) return "-";
  const close = pct <= 0.02;
  const medium = pct <= 0.05;
  const cls = close ? (kind === "sup" ? "pos" : "neg") : medium ? "" : "val";
  return `<span class="val ${cls}">${fmt.pct(pct)}</span>`;
}

function earningsCell(days) {
  if (days == null) return `<span class="val">-</span>`;
  if (days < 0) return `<span class="val">past</span>`;
  if (days <= 7) return `<span class="val neg">${Math.round(days)}d</span>`;
  if (days <= 14) return `<span class="val hi-iv">${Math.round(days)}d</span>`;
  return `<span class="val pos">${Math.round(days)}d</span>`;
}

function spreadCell(pct) {
  if (pct == null) return "-";
  const cls = pct > 0.08 ? "neg" : pct > 0.04 ? "hi-iv" : "pos";
  return `<span class="val ${cls}">${fmt.pct(pct, 1)}</span>`;
}

function rrCell(rr) {
  if (rr == null) return "-";
  const cls = rr >= 2.0 ? "pos" : rr >= 1.2 ? "hi-iv" : "neg";
  return `<span class="val ${cls}">${Number(rr).toFixed(2)}</span>`;
}

// ---------------------------------------------------------------------------
// Scan lifecycle
// ---------------------------------------------------------------------------
async function startScan() {
  const body = {
    symbols: splitSymbols($("#symbols").value),
    force_refresh: $("#force_refresh").checked,
    scan_mode: $("#scan_mode").value,
    call_rsi_min: numOrNull($("#call_rsi_min").value),
    call_rsi_max: numOrNull($("#call_rsi_max").value),
    put_rsi_min: numOrNull($("#put_rsi_min").value),
    put_rsi_max: numOrNull($("#put_rsi_max").value),
    sr_proximity_pct: numOrNull($("#sr_proximity_pct").value),
    max_iv_rank_for_buying: numOrNull($("#max_iv_rank_for_buying").value),
    primary_iv_lookback_weeks: parseInt($("#primary_iv_lookback_weeks").value, 10),
    min_atr_pct: numOrNull($("#min_atr_pct").value),
    min_adv_usd: numOrNull($("#min_adv_usd").value),
    earnings_cooldown_days: numOrNull($("#earnings_cooldown_days").value),
    enrich_options: $("#enrich_options").checked,
    top_n: parseInt($("#top_n").value, 10),
  };

  $("#scanBtn").disabled = true;
  $("#cancelBtn").disabled = false;
  $("#progressWrap").hidden = false;
  $("#progressPhase").textContent = "Connecting to IBKR…";
  $("#progressDetail").textContent = "";
  $("#log").innerHTML = "";
  setProgress(0, 0);
  setEnrichProgress(false, 0, 0, null);

  try {
    const r = await fetch("/api/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!r.ok) throw new Error(await r.text());
    const json = await r.json();
    state.jobId = json.job_id;
    $("#progressPhase").textContent = "Running";
    $("#progressDetail").textContent = `job ${state.jobId}`;
    setConn(true);
    startPolling();
  } catch (e) {
    setConn(false);
    $("#progressPhase").textContent = "Error";
    $("#progressDetail").textContent = String(e);
    $("#scanBtn").disabled = false;
    $("#cancelBtn").disabled = true;
  }
}

function splitSymbols(raw) {
  const toks = (raw || "").trim().split(/[\s,;]+/).filter(Boolean);
  return toks.length ? toks.map((t) => t.toUpperCase()) : null;
}
function numOrNull(v) { if (v === "" || v == null) return null; const n = Number(v); return Number.isFinite(n) ? n : null; }

function startPolling() {
  if (state.poll) clearInterval(state.poll);
  state.poll = setInterval(pollStatus, 900);
  pollStatus();
}

async function pollStatus() {
  if (!state.jobId) return;
  try {
    const r = await fetch(`/api/scan/${state.jobId}/status`);
    if (!r.ok) throw new Error("status " + r.status);
    const s = await r.json();

    // Single live progress bar whose label + counters swap between the
    // two phases so the user always sees ONE active bar at a time:
    //   Phase 1 (parallel per-symbol analyze): bar = done/total symbols.
    //   Phase 2 (serial option-chain enrichment on top-K): bar =
    //     enrich_done/enrich_total, and Phase 1's completion is shown
    //     inline as a small "P1 ✓ N/N" hint in the detail slot.
    const inEnrich = s.phase === "enrich" && s.enrich_total > 0;
    let label, barDone, barTotal, detail;
    if (s.status !== "running") {
      label = s.status;
      barDone = s.done; barTotal = s.total;
      detail = s.finished_at ? `finished ${s.finished_at}` : "";
    } else if (inEnrich) {
      label = "Phase 2 · Enriching options";
      barDone = s.enrich_done || 0;
      barTotal = s.enrich_total || 0;
      const p1 = `P1 ✓ ${s.done}/${s.total}`;
      detail = s.current ? `${p1}  ·  current: ${s.current}` : p1;
    } else {
      label = "Phase 1 · Analyzing";
      barDone = s.done; barTotal = s.total;
      detail = s.current ? `current: ${s.current}` : "";
    }
    setProgress(barDone, barTotal);
    $("#progressPhase").textContent = label;
    $("#progressDetail").textContent = detail;

    // Secondary enrichment bar is retired; keep it hidden for any lingering DOM.
    setEnrichProgress(false, 0, 0, null);

    renderLog(s.recent_log);

    if (s.status === "done" || s.status === "error") {
      clearInterval(state.poll);
      state.poll = null;
      $("#scanBtn").disabled = false;
      $("#cancelBtn").disabled = true;
      if (s.status === "done") {
        await loadResults();
        refreshCacheStats();
      } else {
        $("#progressDetail").textContent = "error: " + (s.error || "unknown");
        setConn(false);
      }
    } else if (s.done > 0 && (s.done % 5 === 0)) {
      await loadResults();
    }
  } catch (e) {
    console.warn(e);
  }
}

async function loadResults() {
  if (!state.jobId) return;
  const r = await fetch(`/api/scan/${state.jobId}/results`);
  if (!r.ok) return;
  const j = await r.json();
  applyResults(j, /*label*/ null);
}

function applyResults(j, label) {
  state.data.puts = j.put_candidates || [];
  state.data.calls = j.call_candidates || [];
  // Rows that were enriched but excluded for poor option liquidity.
  state.data.putsFiltered = j.put_filtered || [];
  state.data.callsFiltered = j.call_filtered || [];
  state.data.all = j.all || [];
  state.cfg = j.cfg;

  $("#putsCount").textContent = state.data.puts.length;
  $("#callsCount").textContent = state.data.calls.length;
  $("#allCount").textContent = state.data.all.length;
  $("#primaryLbLabel").textContent = (j.cfg?.primary_iv_lookback_weeks ?? 26) + "w";
  const ts = j.scanned_at ? new Date(j.scanned_at).toLocaleString() : new Date().toLocaleTimeString();
  const src = j.source ? ` (${j.source})` : "";
  $("#lastScanTs").textContent = (label ? label : "Updated") + " " + ts + src;

  $("#results").hidden = false;
  renderAll();
  renderFilteredBanners();
}

/** Load the most recent scan (manual or scheduled) so the tables appear
 *  even if this browser didn't kick off the scan.                      */
async function loadLatest(opts = {}) {
  // Don't clobber an active manual scan's progressive updates.
  if (state.poll) return;
  try {
    const r = await fetch("/api/scan/latest");
    if (!r.ok) return;
    const j = await r.json();
    if (!j.available) return;
    // Avoid rerendering if nothing has actually changed (same scanned_at).
    if (!opts.force && state.latestScannedAt === j.scanned_at) return;
    state.latestScannedAt = j.scanned_at;
    applyResults(j, "Last scan");
  } catch (_) { /* ignore */ }
}

function setProgress(done, total) {
  const pct = total > 0 ? Math.max(0, Math.min(100, (done / total) * 100)) : 0;
  $("#progressFill").style.width = pct + "%";
  $("#progressCount").textContent = `${done} / ${total}`;
}

// --------------------------------------------------------------------------- //
// Trigger state loader                                                        //
// --------------------------------------------------------------------------- //
async function loadTriggerStates() {
  try {
    const r = await fetch("/api/triggers/states");
    if (!r.ok) return;
    const j = await r.json();
    const map = new Map();
    for (const s of (j.states || [])) {
      if (!s || !s.symbol || !s.side) continue;
      map.set(`${s.symbol}_${s.side}`, s);
    }
    state.triggerStates = map;
    // Cheap, idempotent UI refresh: re-render tables to update state
    // pills without rebuilding scroll/sort. The detail card for the
    // currently-expanded row is re-built on every click, so we just
    // update the visible pills here.
    refreshStatePillsInTables();
  } catch (_) { /* ignore transient errors */ }
}

function refreshStatePillsInTables() {
  $$("td.state-pill-cell").forEach((td) => {
    const sym = td.dataset.sym;
    const side = td.dataset.side;
    if (!sym || !side) return;
    td.innerHTML = statePillHtml(state.triggerStates.get(`${sym}_${side}`));
  });
}

function startTriggerStatesPolling() {
  if (state.triggerStatesPoll) return;
  loadTriggerStates();
  state.triggerStatesPoll = setInterval(loadTriggerStates, 20000);
}

function statePillHtml(st) {
  if (!st) return `<span class="state-pill state-idle" title="Not on the trigger watchlist yet (or engine is warming up).">–</span>`;
  const s = String(st.state || "NEW").toUpperCase();
  const cls =
    s === "TRIGGERED" ? "state-triggered" :
    s === "ARMED"     ? "state-armed"     :
    s === "COOLDOWN"  ? "state-cooldown"  :
    s === "INVALIDATED" ? "state-invalid" : "state-new";
  const missing = (st.last_gates && st.last_gates.missing) || [];
  const tip = missing.length
    ? `Missing: ${missing.join("; ")}`
    : (s === "TRIGGERED" ? "Fired recently"
       : s === "COOLDOWN" ? "In cooldown after a recent trigger"
       : s === "INVALIDATED" ? "Level broken — setup invalidated"
       : s === "ARMED" ? "Level tagged, waiting for confirmation"
       : "Waiting for price to tag the trigger level");
  return `<span class="state-pill ${cls}" title="${escapeAttr(tip)}">${s}</span>`;
}

function escapeAttr(s) {
  return String(s).replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function escapeHtml(s) {
  return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

// Legacy no-op: the dedicated Phase 2 bar was replaced by a single
// progress bar that swaps its label/counters between phases. Kept so
// existing call sites don't need changes.
function setEnrichProgress(_active, _done, _total, _current) {}

function setConn(ok) {
  const dot = $("#connDot");
  dot.classList.remove("on", "err");
  dot.classList.add(ok ? "on" : "err");
}

function renderLog(events) {
  if (!events?.length) return;
  const html = events.map((e) => {
    const cls = e.ok ? "ok" : "bad";
    const rk = e.primary_iv_rank == null ? "-" : Number(e.primary_iv_rank).toFixed(1);
    const rsiV = e.rsi == null ? "-" : Number(e.rsi).toFixed(1);
    return `<div class="${cls}">[${e.ts}] <span class="sym">${e.symbol}</span> rsi=${rsiV} iv_rk=${rk} ${e.ok ? "✓" : "skip"}</div>`;
  }).join("");
  const el = $("#log");
  el.innerHTML = html;
  el.scrollTop = el.scrollHeight;
}

// ---------------------------------------------------------------------------
// Column sets
// ---------------------------------------------------------------------------
function ivColumnKey(cfg) { return `iv_rank_${cfg?.primary_iv_lookback_weeks ?? 26}w`; }

function symbolCell(r, side) {
  // Prepend a tiny breakout pill on rows where the directional score is
  // dominated by the breakout-continuation engine rather than the
  // classic pullback setup, so the user can spot them in the table.
  const mode = side === "call" ? r.mode_call : r.mode_put;
  const squeezeTag = r.bb_squeezed
    ? `<span class="iv-src iv-hist" title="Bollinger squeeze — in the bottom ${"~"}15% of bandwidth over the last 120 days. Often precedes directional expansions." style="margin-left:4px">SQZ</span>`
    : "";
  const bkTag = mode === "breakout"
    ? `<span class="iv-src iv-live" title="Breakout-continuation mode: the directional score is driven by today's close ${side === "call" ? "clearing the prior 20-day high" : "breaking the prior 20-day low"} with supportive trend and volume." style="margin-left:4px">BRK</span>`
    : "";
  return `<td class="sym left">${r.symbol}${bkTag}${squeezeTag}</td>`;
}

function puttCols(cfg) {
  const ivKey = ivColumnKey(cfg);
  return [
    { k: "symbol", h: "Sym", align: "left", render: (r) => symbolCell(r, "put") },
    { k: "price", h: "Px", render: (r) => `<td>${fmt.num(r.price)}</td>` },
    { k: "trend_label", h: "Trend", render: (r) => `<td>${trendCell(r.trend_label)}</td>` },
    { k: "rsi", h: "RSI", render: (r) => `<td>${rsiCell(r.rsi, "put", cfg)}</td>` },
    { k: "atr_pct", h: "ATR%", render: (r) => `<td>${fmt.pct(r.atr_pct)}</td>` },
    { k: "rv20", h: "HV20", render: (r) => `<td>${fmt.pct(r.rv20)}</td>` },
    { k: "nearest_resistance", h: "Res", render: (r) => `<td>${fmt.num(r.nearest_resistance)}</td>` },
    { k: "dist_to_resistance_pct", h: "→Res", render: (r) => `<td>${proxCell(r.dist_to_resistance_pct, "res")}</td>` },
    { k: ivKey, h: `IV ${cfg?.primary_iv_lookback_weeks ?? 26}w`, render: (r) => `<td>${ivBadge(r[ivKey])}</td>` },
    { k: "iv_hv_ratio", h: "IV/HV", render: (r) => `<td>${fmt.num(r.iv_hv_ratio, 2)}</td>` },
    { k: "days_to_earnings", h: "Earn", render: (r) => `<td>${earningsCell(r.days_to_earnings)}</td>` },
    { k: "opt_put_spread_pct", h: "Spr%", render: (r) => `<td>${spreadCell(r.opt_put_spread_pct)}</td>` },
    { k: "opt_put_oi", h: "OI", render: (r) => `<td>${fmt.int(r.opt_put_oi)}</td>` },
    { k: "put_rr", h: "R/R", render: (r) => `<td>${rrCell(r.put_rr)}</td>` },
    { k: "put_score", h: "Score", render: (r) => `<td>${scoreBadge(r.put_score)}</td>` },
    { k: "trigger_state", h: "Trig",
      render: (r) => `<td class="state-pill-cell" data-sym="${r.symbol}" data-side="put">${statePillHtml(state.triggerStates.get(`${r.symbol}_put`))}</td>` },
  ];
}

function callCols(cfg) {
  const ivKey = ivColumnKey(cfg);
  return [
    { k: "symbol", h: "Sym", align: "left", render: (r) => symbolCell(r, "call") },
    { k: "price", h: "Px", render: (r) => `<td>${fmt.num(r.price)}</td>` },
    { k: "trend_label", h: "Trend", render: (r) => `<td>${trendCell(r.trend_label)}</td>` },
    { k: "rsi", h: "RSI", render: (r) => `<td>${rsiCell(r.rsi, "call", cfg)}</td>` },
    { k: "atr_pct", h: "ATR%", render: (r) => `<td>${fmt.pct(r.atr_pct)}</td>` },
    { k: "rv20", h: "HV20", render: (r) => `<td>${fmt.pct(r.rv20)}</td>` },
    { k: "nearest_support", h: "Sup", render: (r) => `<td>${fmt.num(r.nearest_support)}</td>` },
    { k: "dist_to_support_pct", h: "→Sup", render: (r) => `<td>${proxCell(r.dist_to_support_pct, "sup")}</td>` },
    { k: ivKey, h: `IV ${cfg?.primary_iv_lookback_weeks ?? 26}w`, render: (r) => `<td>${ivBadge(r[ivKey])}</td>` },
    { k: "iv_hv_ratio", h: "IV/HV", render: (r) => `<td>${fmt.num(r.iv_hv_ratio, 2)}</td>` },
    { k: "days_to_earnings", h: "Earn", render: (r) => `<td>${earningsCell(r.days_to_earnings)}</td>` },
    { k: "opt_call_spread_pct", h: "Spr%", render: (r) => `<td>${spreadCell(r.opt_call_spread_pct)}</td>` },
    { k: "opt_call_oi", h: "OI", render: (r) => `<td>${fmt.int(r.opt_call_oi)}</td>` },
    { k: "call_rr", h: "R/R", render: (r) => `<td>${rrCell(r.call_rr)}</td>` },
    { k: "call_score", h: "Score", render: (r) => `<td>${scoreBadge(r.call_score)}</td>` },
    { k: "trigger_state", h: "Trig",
      render: (r) => `<td class="state-pill-cell" data-sym="${r.symbol}" data-side="call">${statePillHtml(state.triggerStates.get(`${r.symbol}_call`))}</td>` },
  ];
}

function allCols(cfg) {
  const ivKey = ivColumnKey(cfg);
  return [
    { k: "symbol", h: "Sym", align: "left", render: (r) => `<td class="sym left">${r.symbol}</td>` },
    { k: "price", h: "Px", render: (r) => `<td>${fmt.num(r.price)}</td>` },
    { k: "trend_label", h: "Trend", render: (r) => `<td>${trendCell(r.trend_label)}</td>` },
    { k: "rsi", h: "RSI", render: (r) => `<td>${fmt.num(r.rsi, 1)}</td>` },
    { k: "atr_pct", h: "ATR%", render: (r) => `<td>${fmt.pct(r.atr_pct)}</td>` },
    { k: "adv_usd_20", h: "ADV", render: (r) => `<td>${fmt.usdM(r.adv_usd_20)}</td>` },
    { k: "nearest_support", h: "Sup", render: (r) => `<td>${fmt.num(r.nearest_support)}</td>` },
    { k: "nearest_resistance", h: "Res", render: (r) => `<td>${fmt.num(r.nearest_resistance)}</td>` },
    { k: ivKey, h: `IV ${cfg?.primary_iv_lookback_weeks ?? 26}w`, render: (r) => `<td>${ivBadge(r[ivKey])}</td>` },
    { k: "iv_hv_ratio", h: "IV/HV", render: (r) => `<td>${fmt.num(r.iv_hv_ratio, 2)}</td>` },
    { k: "days_to_earnings", h: "Earn", render: (r) => `<td>${earningsCell(r.days_to_earnings)}</td>` },
    { k: "put_score", h: "PUT", render: (r) => `<td>${scoreBadge(r.put_score)}</td>` },
    { k: "call_score", h: "CALL", render: (r) => `<td>${scoreBadge(r.call_score)}</td>` },
  ];
}

function sortRows(rows, sortState) {
  if (!sortState?.col) return rows;
  const { col, dir } = sortState;
  return [...rows].sort((a, b) => {
    const av = a[col], bv = b[col];
    if (av == null && bv == null) return 0;
    if (av == null) return 1;
    if (bv == null) return -1;
    if (typeof av === "number" && typeof bv === "number") return (av - bv) * dir;
    return String(av).localeCompare(String(bv)) * dir;
  });
}

function renderTable(containerId, rows, cols, which) {
  const host = $("#" + containerId);
  if (!rows.length) {
    host.innerHTML = `<div class="empty">No candidates match the current filters.</div>`;
    return;
  }
  const sortState = state.sortBy[which];
  const sorted = sortRows(rows, sortState);

  const thead = cols.map((c) => {
    const alignCls = c.align === "left" ? "left" : "";
    const ind = sortState.col === c.k ? `<span class="ind">${sortState.dir === 1 ? "▲" : "▼"}</span>` : "";
    return `<th class="sortable ${alignCls}" data-col="${c.k}">${c.h}${ind}</th>`;
  }).join("");

  const tbody = sorted.map((r) => {
    const tds = cols.map((c) => c.render(r)).join("");
    return `<tr class="row" data-sym="${r.symbol}">${tds}</tr>`;
  }).join("");

  host.innerHTML = `
    <table class="tbl">
      <thead><tr>${thead}</tr></thead>
      <tbody>${tbody}</tbody>
    </table>
  `;

  host.querySelectorAll("th.sortable").forEach((th) => {
    th.addEventListener("click", () => {
      const col = th.dataset.col;
      const cur = state.sortBy[which];
      state.sortBy[which] = { col, dir: cur.col === col ? -cur.dir : -1 };
      renderTable(containerId, rows, cols, which);
    });
  });

  host.querySelectorAll("tr.row").forEach((tr) => {
    tr.addEventListener("click", () => toggleExpand(tr, rows, cols, which));
  });
}

function toggleExpand(tr, rows, cols, which) {
  const sym = tr.dataset.sym;
  const existing = tr.nextElementSibling;
  if (existing && existing.classList.contains("detail-row")) {
    existing.remove();
    tr.classList.remove("expanded");
    return;
  }
  tr.parentElement.querySelectorAll("tr.detail-row").forEach((e) => e.remove());
  tr.parentElement.querySelectorAll("tr.expanded").forEach((e) => e.classList.remove("expanded"));

  const row = rows.find((r) => r.symbol === sym);
  if (!row) return;

  const detail = document.createElement("tr");
  detail.className = "detail-row";
  const td = document.createElement("td");
  td.colSpan = cols.length;
  td.innerHTML = renderDetail(row, which);
  detail.appendChild(td);
  tr.after(detail);
  tr.classList.add("expanded");

  // Kick off the peer/sector confirmation fetch after the DOM node is
  // in place. Fire-and-forget: errors are rendered inline, so we don't
  // want to block or await here.
  const peerBlock = td.querySelector(".peer-block");
  if (peerBlock) loadPeerBlock(peerBlock);
}

function ivRail(label, rank) {
  const pct = rank == null ? 0 : Math.max(0, Math.min(100, rank));
  return `
    <div class="iv-rail">
      <span class="lab">${label}</span>
      <div class="bar"><div class="fill" style="width:${pct}%"></div></div>
      <span class="num">${rank == null ? "-" : rank.toFixed(1)}</span>
    </div>
  `;
}

function componentRail(label, score) {
  const pct = score == null ? 0 : Math.max(0, Math.min(100, score));
  return `
    <div class="iv-rail">
      <span class="lab">${label}</span>
      <div class="bar"><div class="fill" style="width:${pct}%; background:linear-gradient(90deg, var(--put), var(--warn), var(--call));"></div></div>
      <span class="num">${score == null ? "-" : score.toFixed(0)}</span>
    </div>
  `;
}

function renderDetail(r, which) {
  const isCall = which === "calls";
  const supports = (r.supports || []);
  const resistances = (r.resistances || []);

  const supHtml = supports.length
    ? supports.map((lvl, i) => {
        const nearest = i === supports.length - 1;
        return `<span class="level sup ${nearest ? "nearest" : ""}">${lvl}</span>`;
      }).join("")
    : `<span class="level">—</span>`;

  const resHtml = resistances.length
    ? resistances.map((lvl, i) => {
        const nearest = i === 0;
        return `<span class="level res ${nearest ? "nearest" : ""}">${lvl}</span>`;
      }).join("")
    : `<span class="level">—</span>`;

  const compPut = [
    ["Trend",     r.score_trend_put],
    ["RSI",       r.score_rsi_put],
    ["S/R",       r.score_sr_put],
    ["IV",        r.score_iv],
    ["Event",     r.score_event],
    ["Liquidity", r.score_liquidity_put],
    ["Breakout",  r.score_breakout_put],
    ["Squeeze",   r.score_squeeze],
    ["Sector RS", r.score_sector_put],
    ["P/C gate",  r.score_pc_put],
  ];
  const compCall = [
    ["Trend",     r.score_trend_call],
    ["RSI",       r.score_rsi_call],
    ["S/R",       r.score_sr_call],
    ["IV",        r.score_iv],
    ["Event",     r.score_event],
    ["Liquidity", r.score_liquidity_call],
    ["Breakout",  r.score_breakout_call],
    ["Squeeze",   r.score_squeeze],
    ["Sector RS", r.score_sector_call],
    ["P/C gate",  r.score_pc_call],
  ];
  const componentRails = (pairs) => pairs.map(([l, v]) => componentRail(l, v)).join("");

  const optSide = isCall ? {
    strike: r.opt_call_strike, expiry: r.opt_call_expiry, dte: r.opt_call_dte,
    bid: r.opt_call_bid, ask: r.opt_call_ask, mid: r.opt_call_mid, iv: r.opt_call_iv,
    delta: r.opt_call_delta,
    oi: r.opt_call_oi, vol: r.opt_call_volume, spread: r.opt_call_spread_pct,
    entry: r.call_entry, target: r.call_target, stop: r.call_stop,
    priceAtEntry: r.opt_call_price_at_entry,
    priceAtTarget: r.opt_call_price_at_target,
    priceAtStop: r.opt_call_price_at_stop,
    rr: r.call_rr,
  } : {
    strike: r.opt_put_strike, expiry: r.opt_put_expiry, dte: r.opt_put_dte,
    bid: r.opt_put_bid, ask: r.opt_put_ask, mid: r.opt_put_mid, iv: r.opt_put_iv,
    delta: r.opt_put_delta,
    oi: r.opt_put_oi, vol: r.opt_put_volume, spread: r.opt_put_spread_pct,
    entry: r.put_entry, target: r.put_target, stop: r.put_stop,
    priceAtEntry: r.opt_put_price_at_entry,
    priceAtTarget: r.opt_put_price_at_target,
    priceAtStop: r.opt_put_price_at_stop,
    rr: r.put_rr,
  };
  const sideLbl = isCall ? "CALL" : "PUT";
  const rrCls = optSide.rr == null ? "rr-none"
              : optSide.rr >= 2.0 ? "rr-good"
              : optSide.rr >= 1.2 ? "rr-ok" : "rr-bad";
  const rrLbl = optSide.rr == null ? "-" : `${Number(optSide.rr).toFixed(2)}:1`;
  // R/R is computed from the intended trade structure (entry at the
  // trigger level), so "reward" and "risk" are measured off the
  // projected option price at entry, not the current mid.
  const rewardPerContract = (optSide.priceAtTarget != null && optSide.priceAtEntry != null)
    ? ((optSide.priceAtTarget - optSide.priceAtEntry) * 100) : null;
  const riskPerContract = (optSide.priceAtStop != null && optSide.priceAtEntry != null)
    ? ((optSide.priceAtEntry - optSide.priceAtStop) * 100) : null;
  // Flag when the current spot is far from the planned entry so the
  // user understands the trade is "waiting for trigger".
  const spotVsEntryPct = (optSide.entry != null && r.price)
    ? Math.abs(r.price - optSide.entry) / r.price : null;
  const spotHint = (spotVsEntryPct != null && spotVsEntryPct > 0.02)
    ? `<span class="rr-pill rr-none" title="Current spot is ${(spotVsEntryPct*100).toFixed(1)}% away from the planned entry level. The R/R assumes you enter at the trigger level, not at current spot.">spot ${(spotVsEntryPct*100).toFixed(1)}% from entry</span>`
    : "";

  const triggerKey = `${r.symbol}_${isCall ? "call" : "put"}`;
  const triggerSt = state.triggerStates.get(triggerKey);
  const triggerHtml = renderTriggerStatusBlock(triggerSt);

  const peerBlock = `
    <div class="peer-block" data-peer-sym="${escapeAttr(r.symbol)}" data-peer-side="${isCall ? "call" : "put"}">
      <div class="peer-header">
        <h4 class="peer-title">Peer / sector confirmation</h4>
        <span class="peer-status muted small" data-peer-status>loading…</span>
      </div>
      <div class="peer-body" data-peer-body>
        <div class="muted small" style="padding:10px 0">Fetching peer data…</div>
      </div>
    </div>
  `;

  return `
    <div class="detail-grid">
      <div class="detail-block">
        <h4>Price, trend &amp; momentum</h4>
        <div class="kv"><span class="k">Price <span class="hint" title="Close of the most recent completed daily bar used by the scanner. During RTH this is yesterday's close, not the live tape, so it can differ from the live 5m close shown by the trigger engine below.">(daily close)</span></span><span class="v">${fmt.num(r.price)} <span class="price-asof" title="${escapeAttr(r.price_as_of || "")}">${priceAsOfShort(r.price_as_of)}</span></span></div>
        ${liveCloseRow(r, isCall)}
        <div class="kv"><span class="k">Trend</span><span class="v">${trendCell(r.trend_label)}</span></div>
        <div class="kv"><span class="k">SMA50</span><span class="v">${fmt.num(r.trend_sma)}</span></div>
        <div class="kv"><span class="k">Slope/bar</span><span class="v">${fmt.pct(r.trend_slope, 3)}</span></div>
        <div class="kv"><span class="k">Px vs SMA</span><span class="v">${fmt.pct(r.trend_price_vs_sma)}</span></div>
        <div class="kv"><span class="k">RSI(14)</span><span class="v">${fmt.num(r.rsi, 1)}</span></div>
        <div class="kv"><span class="k">ATR%</span><span class="v">${fmt.pct(r.atr_pct)}</span></div>
        <div class="kv"><span class="k">HV20</span><span class="v">${fmt.pct(r.rv20)}</span></div>
        <div class="kv"><span class="k">ADV20</span><span class="v">${fmt.usdM(r.adv_usd_20)}</span></div>
      </div>

      <div class="detail-block">
        <h4>Support levels</h4>
        <div class="levels">${supHtml}</div>
        <div class="kv" style="margin-top:10px"><span class="k">Nearest</span><span class="v">${fmt.num(r.nearest_support)}</span></div>
        <div class="kv"><span class="k">Dist</span><span class="v">${fmt.pct(r.dist_to_support_pct)}</span></div>

        <h4 style="margin-top:14px">Resistance levels</h4>
        <div class="levels">${resHtml}</div>
        <div class="kv" style="margin-top:10px"><span class="k">Nearest</span><span class="v">${fmt.num(r.nearest_resistance)}</span></div>
        <div class="kv"><span class="k">Dist</span><span class="v">${fmt.pct(r.dist_to_resistance_pct)}</span></div>
      </div>

      <div class="detail-block">
        <h4>Implied vol</h4>
        <div class="kv"><span class="k">IV now</span><span class="v">${fmt.ivPct(r.iv_current)}${ivSourcePill(r.iv_current_source)}</span></div>
        <div class="kv"><span class="k">IV/HV ratio</span><span class="v">${fmt.num(r.iv_hv_ratio, 2)}</span></div>
        ${ivRail("8w", r.iv_rank_8w)}
        ${ivRail("13w", r.iv_rank_13w)}
        ${ivRail("26w", r.iv_rank_26w)}
        ${ivRail("52w", r.iv_rank_52w)}
        ${pcRatioBlock(r)}
        ${signalOverlaysBlock(r, isCall)}

        <h4 style="margin-top:14px">Event ${r.is_etf ? `<span class="iv-src iv-hist" title="Instrument is an ETF/ETN/ADR — has no earnings. Event score is treated as neutral (100), not soft-penalized.">ETF · no earnings</span>` : ""}</h4>
        <div class="kv"><span class="k">Next earnings</span><span class="v">${r.is_etf ? "n/a" : (r.next_earnings || "-")}</span></div>
        <div class="kv"><span class="k">Days to</span><span class="v">${r.is_etf ? "—" : earningsCell(r.days_to_earnings)}</span></div>
        <div class="kv"><span class="k">Source</span><span class="v">${r.earnings_source || "-"}</span></div>
      </div>

      <div class="detail-block">
        <h4>ATM ${sideLbl} @ ${optSide.expiry || "-"} (${optSide.dte == null ? "-" : optSide.dte + "d"})</h4>
        <div class="kv"><span class="k">Strike</span><span class="v">${fmt.num(optSide.strike)}</span></div>
        <div class="kv"><span class="k">Bid / Ask</span><span class="v">${fmt.num(optSide.bid)} / ${fmt.num(optSide.ask)}</span></div>
        <div class="kv"><span class="k">Mid</span><span class="v">${fmt.num(optSide.mid)}</span></div>
        <div class="kv"><span class="k">Spread%</span><span class="v">${fmt.pct(optSide.spread, 1)}</span></div>
        <div class="kv"><span class="k">IV</span><span class="v">${fmt.ivPct(optSide.iv)}</span></div>
        <div class="kv"><span class="k">Delta</span><span class="v">${fmt.num(optSide.delta, 2)}</span></div>
        <div class="kv"><span class="k">OI</span><span class="v">${fmt.int(optSide.oi)}</span></div>
        <div class="kv"><span class="k">Volume</span><span class="v">${fmt.int(optSide.vol)}</span></div>

        <h4 style="margin-top:14px">Trade plan &amp; R/R
          <span class="rr-pill ${rrCls}" title="Reward / risk for the intended trade: entry at the ${isCall ? "support" : "resistance"} trigger, target at the opposite S/R level, stop = entry ± 0.5×ATR. Option premium projected linearly via |delta|.">R/R ${rrLbl}</span>
          ${spotHint}
        </h4>
        <div class="kv"><span class="k">Entry (underlying)</span><span class="v">${fmt.num(optSide.entry)}</span></div>
        <div class="kv"><span class="k">Target (underlying)</span><span class="v">${fmt.num(optSide.target)}</span></div>
        <div class="kv"><span class="k">Stop (underlying)</span><span class="v">${fmt.num(optSide.stop)}</span></div>
        <div class="kv"><span class="k">Opt @ entry (est.)</span><span class="v">${fmt.num(optSide.priceAtEntry)}</span></div>
        <div class="kv"><span class="k">Opt @ target</span><span class="v">${fmt.num(optSide.priceAtTarget)}</span></div>
        <div class="kv"><span class="k">Opt @ stop</span><span class="v">${fmt.num(optSide.priceAtStop)}</span></div>
        <div class="kv"><span class="k">Reward / contract</span><span class="v">${rewardPerContract == null ? "-" : "$" + rewardPerContract.toFixed(0)}</span></div>
        <div class="kv"><span class="k">Risk / contract</span><span class="v">${riskPerContract == null ? "-" : "$" + riskPerContract.toFixed(0)}</span></div>

        ${triggerHtml}

        <h4 style="margin-top:14px">Scoring factors (${sideLbl}) ${profilePill(r, isCall)}</h4>
        ${componentRails(isCall ? compCall : compPut)}
      </div>
    </div>
    ${peerBlock}
  `;
}

// ---------------------------------------------------------------------------
// Peer / sector confirmation (lazy-loaded when a detail row is expanded)
// ---------------------------------------------------------------------------
// Cache across expand/collapse cycles so users can toggle the same row
// without re-hitting the endpoint. Keyed by symbol only (the payload
// is side-agnostic — the aggregate stats include both call_confirm_pct
// and put_confirm_pct, so the UI just picks the relevant one).
const _peerCache = new Map();

async function loadPeerBlock(block) {
  if (!block) return;
  const sym = block.dataset.peerSym;
  const side = block.dataset.peerSide;
  const body = block.querySelector("[data-peer-body]");
  const status = block.querySelector("[data-peer-status]");
  if (!sym || !body) return;

  let data = _peerCache.get(sym);
  if (!data) {
    try {
      const r = await fetch(`/api/peers/${encodeURIComponent(sym)}`);
      if (!r.ok) throw new Error(`http ${r.status}`);
      data = await r.json();
      _peerCache.set(sym, data);
    } catch (e) {
      body.innerHTML = `<div class="muted small" style="padding:8px 0">Peer lookup failed: ${escapeAttr(String(e.message || e))}</div>`;
      if (status) status.textContent = "error";
      return;
    }
  }
  renderPeerBlock(block, data, side);
}

function renderPeerBlock(block, data, side) {
  const body = block.querySelector("[data-peer-body]");
  const status = block.querySelector("[data-peer-status]");
  if (!body) return;

  if (!data || !data.sector_etf) {
    const reason = (data && data.reason) || "no sector mapping available for this symbol";
    body.innerHTML = `<div class="muted small" style="padding:8px 0">${escapeAttr(reason)}.</div>`;
    if (status) status.textContent = "n/a";
    return;
  }

  const agg = data.aggregate || {};
  const lookbacks = data.lookbacks || [7, 14, 30, 60, 90];
  const isCall = side === "call";
  const confirmPct = isCall ? agg.call_confirm_pct : agg.put_confirm_pct;
  const confirmCount = isCall ? (agg.up || 0) : (agg.down || 0);
  const oppCount = isCall ? (agg.down || 0) : (agg.up || 0);
  const total = agg.total || 0;

  // Confirmation badge — green when >=60% of peers agree with the trade
  // direction, amber 40-60 %, red <40 %. The threshold is deliberately
  // loose: sector peers drifting sideways are normal, we just flag the
  // cases where the sector is *actively fighting* the trade.
  let badgeCls = "peer-badge-warn";
  if (confirmPct != null) {
    if (confirmPct >= 60) badgeCls = "peer-badge-ok";
    else if (confirmPct < 40) badgeCls = "peer-badge-bad";
  }
  const dirLbl = isCall ? "up" : "down";
  const badgeText = total > 0
    ? `${confirmCount}/${total} peers ${dirLbl} (${confirmPct == null ? "—" : confirmPct.toFixed(0) + "%"})`
    : "no peers in cache";
  const oppText = total > 0 ? ` · ${oppCount} opposing` : "";

  const rowHtml = data.peers.map((p) => peerRowHtml(p, lookbacks, isCall)).join("");
  const colgroup = `
    <colgroup>
      <col class="peer-col-sym"/>
      <col class="peer-col-trend"/>
      ${lookbacks.map(() => `<col class="peer-col-pct"/>`).join("")}
    </colgroup>`;
  const head = `
    <thead>
      <tr>
        <th class="peer-th-sym">Ticker</th>
        <th class="peer-th-trend">Trend</th>
        ${lookbacks.map((n) => `<th class="peer-th-pct">${n}d</th>`).join("")}
      </tr>
    </thead>`;

  const sectorLabel = data.sector_name
    ? `${data.sector_name} · ${data.sector_etf}`
    : data.sector_etf;

  body.innerHTML = `
    <div class="peer-summary">
      <span class="peer-sector">${escapeAttr(sectorLabel)}</span>
      <span class="peer-badge ${badgeCls}" title="Fraction of sector peers whose trend matches the trade direction (SMA${50} up for CALL, SMA${50} down for PUT). Focal symbol excluded from the count.">${escapeAttr(badgeText)}${escapeAttr(oppText)}</span>
    </div>
    <div class="peer-table-wrap">
      <table class="peer-table">
        ${colgroup}
        ${head}
        <tbody>${rowHtml || `<tr><td colspan="${2 + lookbacks.length}" class="muted small">No peers with cached bars.</td></tr>`}</tbody>
      </table>
    </div>
  `;
  if (status) status.textContent = total ? `${total} peers` : "no peers";
}

function peerRowHtml(p, lookbacks, isCall) {
  const focalCls = p.is_focal ? "peer-focal" : "";
  const label = p.label || "unknown";
  const trendCls =
    label === "up"   ? "peer-trend-up"   :
    label === "down" ? "peer-trend-down" :
    label === "flat" ? "peer-trend-flat" : "peer-trend-unknown";

  // Slope annotation: small up/down arrow tacked onto the label so the
  // user gets both the discrete regime and a sense of momentum at a
  // glance. Slope is per-bar pct change of the SMA.
  const slope = p.sma_slope;
  let slopeGlyph = "";
  if (typeof slope === "number" && isFinite(slope)) {
    if (slope > 0.0005) slopeGlyph = " ↑";
    else if (slope < -0.0005) slopeGlyph = " ↓";
    else slopeGlyph = " →";
  }

  // Price vs SMA50 is a compact way to communicate "how extended the
  // peer is vs its own SMA" — shown as tooltip on the trend pill.
  const pvs = p.price_vs_sma_pct;
  const pvsTxt = (typeof pvs === "number" && isFinite(pvs))
    ? `price ${pvs >= 0 ? "+" : ""}${(pvs * 100).toFixed(1)}% vs SMA50`
    : "insufficient history for SMA50";
  const slopeTxt = (typeof slope === "number" && isFinite(slope))
    ? `SMA slope ${(slope * 100).toFixed(3)}%/bar`
    : "slope unknown";

  const pctCells = lookbacks.map((n) => {
    const v = p.pct_change ? p.pct_change[String(n)] : null;
    if (v == null) return `<td class="peer-pct muted">—</td>`;
    const sign = v > 0 ? "pos" : v < 0 ? "neg" : "zero";
    // Soft intensity: saturate color at +/- 10 % so an extreme outlier
    // doesn't wash out the rest of the row.
    const intensity = Math.min(1, Math.abs(v) / 0.10);
    const alpha = (0.08 + intensity * 0.42).toFixed(2);
    const bg = v > 0
      ? `rgba(80, 210, 140, ${alpha})`
      : v < 0
        ? `rgba(230, 90, 90, ${alpha})`
        : "transparent";
    return `<td class="peer-pct peer-pct-${sign}" style="background:${bg}">${(v * 100).toFixed(2)}%</td>`;
  }).join("");

  const focalTag = p.is_focal ? `<span class="peer-focal-tag" title="Focal symbol for this candidate (excluded from the aggregate confirmation count)">focal</span>` : "";

  return `
    <tr class="${focalCls}">
      <td class="peer-sym">${escapeAttr(p.symbol)}${focalTag}</td>
      <td class="peer-trend">
        <span class="peer-trend-pill ${trendCls}" title="${escapeAttr(pvsTxt + " · " + slopeTxt)}">
          ${escapeAttr(label)}${slopeGlyph}
        </span>
      </td>
      ${pctCells}
    </tr>
  `;
}

// Small pill next to "Scoring factors" showing WHICH weight profile
// was applied to this row. Reveals the per-kind weight-set
// personalization introduced in config.weight_profiles: a breakout
// candidate is scored under the breakout profile (liquidity+breakout
// heavy, S/R light), so surfacing the profile helps the user
// interpret the component bars that follow.
function profilePill(r, isCall) {
  const p = (isCall ? r.profile_call : r.profile_put) || "pullback";
  const label = {
    pullback: "profile: pullback",
    breakout: "profile: breakout",
    squeeze:  "profile: squeeze",
  }[p] || `profile: ${p}`;
  const tip = {
    pullback: "Core-setup weights: trend + RSI + S/R dominate. Classic tag-and-reclaim scoring.",
    breakout: "Breakout-weighted set: liquidity + breakout take the top slots; S/R nearly zero (already cleared).",
    squeeze:  "Compression-weighted set: squeeze + cheap IV + liquidity are the thesis.",
  }[p] || "";
  return `<span class="rr-pill kind-${p}" title="${escapeAttr(tip)}">${escapeAttr(label)}</span>`;
}

// Groups in the order the trigger engine evaluates them. Each entry is
// [groupKey, displayLabel]. The UI renders one mini-section per group
// with a small header so the user can see the full pipeline at a
// glance, from "is this setup still alive?" all the way down to
// "confirmation bars accumulated".
const GATE_GROUPS = [
  ["lifecycle", "Lifecycle"],
  ["time",      "Time window"],
  ["setup",     "Setup (level tag)"],
  ["confirm",   "Confirmation bar"],
  ["quality",   "Quality filter"],
  ["commit",    "Commit (N-bar streak)"],
];

// The gate pipeline is strictly staged: you cannot get to `confirm`
// until you've tagged the level, you cannot get to `commit` until
// a confirming bar has closed. So for each lifecycle state, only a
// subset of groups is actually relevant for the "what do we need
// next?" question. The rest are shown as a muted summary so the
// panel isn't a wall of text.
const GATE_GROUPS_ACTIVE_BY_STATE = {
  NEW:         new Set(["lifecycle", "time", "setup"]),
  ARMED:       new Set(["lifecycle", "time", "setup", "confirm", "quality", "commit"]),
  TRIGGERED:   new Set(["lifecycle"]),
  COOLDOWN:    new Set(["lifecycle"]),
  INVALIDATED: new Set(["lifecycle"]),
};

function renderTriggerStatusBlock(st) {
  if (!st) {
    return `
      <h4 style="margin-top:14px">Signal conditions
        <span class="state-pill state-idle">not watched</span>
      </h4>
      <div class="muted" style="font-size: 11px; opacity: 0.7; margin-top: 4px;">
        Not on the trigger watchlist yet, or the engine hasn't evaluated a 5m bar since startup.
      </div>
    `;
  }

  const gates = (st.last_gates && st.last_gates.gates) || [];
  const missing = (st.last_gates && st.last_gates.missing) || [];
  const passing = (st.last_gates && st.last_gates.passing) || [];
  const nextStep = st.last_gates && st.last_gates.next_step;

  const nextLbl = (() => {
    switch (nextStep) {
      case "tag": return "waiting for bar to tag the trigger level";
      case "confirm": return "waiting for confirmation bar";
      case "cooldown_expiry": return "in cooldown after recent trigger";
      case "invalidated": return "setup invalidated — level broken";
      case "fired": return "fired on this bar";
      default: return "—";
    }
  })();

  const barTs = st.last_gates && st.last_gates.bar_ts;
  const barStr = barTs ? new Date(barTs).toLocaleString() : "—";

  const summaryTip =
    missing.length ? `Missing: ${missing.join("; ")}`
    : passing.length ? "All conditions satisfied for the next transition."
    : "No 5m bar evaluated yet.";

  // Count only the failing gates in the *active* groups — a NEW
  // candidate isn't actually "missing" the confirmation-bar gate
  // yet, because that gate is pending, not failing.

  const stateKey = String(st.state || "NEW").toUpperCase();
  const activeGroups = GATE_GROUPS_ACTIVE_BY_STATE[stateKey] || GATE_GROUPS_ACTIVE_BY_STATE.ARMED;

  const renderGateRow = (g) => {
    const status = g.status || (g.ok ? "ok" : "fail");
    const cls = `gate-${status}`;
    const mark =
      status === "ok"      ? "✓" :
      status === "fail"    ? "✗" :
      status === "pending" ? "…" : "—";
    const reqTag = g.required === false
      ? `<span class="gate-tag" title="Not strictly required (config disabled this condition).">optional</span>`
      : "";
    return `
      <div class="gate-row ${cls}">
        <span class="gate-mark">${mark}</span>
        <span class="gate-label">${escapeAttr(g.label)}${reqTag}</span>
        <span class="gate-detail">${escapeAttr(g.detail || "")}</span>
      </div>`;
  };

  // Split gates into the ones that matter right now (active groups
  // for this lifecycle state) and the ones that will be evaluated
  // later. The "later" bucket is shown collapsed so the panel stays
  // readable for NEW candidates (most of them) while still letting
  // a user expand and see the full pipeline.
  const activeGates = [];
  const laterGates = [];
  for (const g of gates) {
    if (activeGroups.has(g.group)) activeGates.push(g);
    else laterGates.push(g);
  }

  const activeGroupsHtml = GATE_GROUPS.map(([gkey, glabel]) => {
    if (!activeGroups.has(gkey)) return "";
    const items = activeGates.filter((g) => g.group === gkey);
    if (!items.length) return "";
    return `
      <div class="gate-group">
        <div class="gate-group-title">${escapeAttr(glabel)}</div>
        ${items.map(renderGateRow).join("")}
      </div>`;
  }).join("");

  let laterHtml = "";
  if (laterGates.length) {
    const laterGroupsHtml = GATE_GROUPS.map(([gkey, glabel]) => {
      if (activeGroups.has(gkey)) return "";
      const items = laterGates.filter((g) => g.group === gkey);
      if (!items.length) return "";
      return `
        <div class="gate-group">
          <div class="gate-group-title">${escapeAttr(glabel)}</div>
          ${items.map(renderGateRow).join("")}
        </div>`;
    }).join("");
    const groupNames = GATE_GROUPS
      .filter(([k]) => !activeGroups.has(k) && laterGates.some((g) => g.group === k))
      .map(([, l]) => l).join(" · ");
    laterHtml = `
      <details class="gate-later">
        <summary>Later in the pipeline <span class="muted">(${escapeAttr(groupNames)})</span></summary>
        ${laterGroupsHtml}
      </details>`;
  }

  const gatesHtml = gates.length
    ? (activeGroupsHtml + laterHtml)
    : `<div class="muted" style="font-size: 11px; opacity: 0.7;">No 5m bar has been evaluated yet for this symbol.</div>`;

  // For the header badge, count only the *actually failing* gates in
  // groups relevant to the current lifecycle state. A NEW candidate
  // with just the tag-gate failing should read "missing 1", not
  // "missing 6 of the whole pipeline".
  const activeFailCount = activeGates.filter((g) =>
    g.required !== false && (g.status === "fail" || (!g.status && g.ok === false))
  ).length;

  // Signal "kind" pill — tells the user which playbook is active for
  // this candidate. Without this it's hard to read the trigger level:
  // "91.46" is a support for a pullback but a prior high for a
  // breakout, and the confirmation rules differ accordingly.
  const kindRaw = (st.kind || "pullback").toLowerCase();
  const kindPretty = {
    pullback: "pullback",
    breakout: st.side === "put" ? "breakdown retest" : "breakout retest",
    squeeze: st.side === "put" ? "squeeze break down" : "squeeze break up",
  }[kindRaw] || kindRaw;
  const kindTip = {
    pullback: "Tag nearest support/resistance, then wait for a reclaim close.",
    breakout: "Daily close cleared the 20-day high/low — wait for retest + hold.",
    squeeze: "Bollinger bandwidth compressed — wait for close through the band + expansion.",
  }[kindRaw] || "";
  const kindPillHtml = `<span class="rr-pill kind-${kindRaw}" title="${escapeAttr(kindTip)}">${escapeAttr(kindPretty)}</span>`;

  const levelLabel = {
    pullback: "Trigger level",
    breakout: st.side === "put" ? "Breakdown level" : "Breakout level",
    squeeze: st.side === "put" ? "Lower band" : "Upper band",
  }[kindRaw] || "Trigger level";

  // For a squeeze we also surface the opposite band — a close through
  // it is what invalidates this side of the setup.
  const altRow = (kindRaw === "squeeze" && st.level_alt != null)
    ? `<div class="kv"><span class="k">${st.side === "put" ? "Upper band (invalidation)" : "Lower band (invalidation)"}</span>
         <span class="v">${fmt.num(st.level_alt)}</span></div>`
    : "";

  return `
    <h4 style="margin-top:14px">Signal conditions
      ${statePillHtml(st)}
      ${kindPillHtml}
      ${activeFailCount
          ? `<span class="rr-pill rr-none" title="${escapeAttr(summaryTip)}">missing ${activeFailCount}</span>`
          : `<span class="rr-pill rr-good" title="${escapeAttr(summaryTip)}">all met${laterGates.length ? " for now" : ""}</span>`}
    </h4>
    <div class="kv"><span class="k">State</span><span class="v">${escapeAttr(String(st.state || "-"))}</span></div>
    <div class="kv"><span class="k">Next step</span><span class="v">${escapeAttr(nextLbl)}</span></div>
    <div class="kv"><span class="k">${escapeAttr(levelLabel)}</span><span class="v">${fmt.num(st.level)}</span></div>
    ${altRow}
    <div class="kv"><span class="k">Invalidation</span><span class="v">${fmt.num(st.invalidation_level)}</span></div>
    <div class="kv"><span class="k">Last bar</span><span class="v">${escapeAttr(barStr)}</span></div>
    <div class="gate-list" style="margin-top:8px">${gatesHtml}</div>
    <div class="muted" style="font-size: 11px; opacity: 0.7; margin-top: 6px;">
      Legend: <span class="gate-legend gate-ok">✓ met</span>
      <span class="gate-legend gate-fail">✗ failing</span>
      <span class="gate-legend gate-pending">… pending (will be evaluated after current phase)</span>
    </div>
  `;
}

function renderAll() {
  renderTable("putsTable", state.data.puts, puttCols(state.cfg), "puts");
  renderTable("callsTable", state.data.calls, callCols(state.cfg), "calls");
  renderTable("allTable", state.data.all, allCols(state.cfg), "all");
}

/** Surface candidates that cleared all primary gates and completed
 *  Phase-2 enrichment but were rejected for poor option liquidity.
 *  Without this, such rows would silently disappear between polls
 *  during a live scan ("candidate flickers in, then vanishes"). */
function renderFilteredBanners() {
  renderFilteredBanner("putsFilteredBanner", state.data.putsFiltered, "put");
  renderFilteredBanner("callsFilteredBanner", state.data.callsFiltered, "call");
}

function renderFilteredBanner(mountId, rows, side) {
  const el = document.getElementById(mountId);
  if (!el) return;
  if (!rows || !rows.length) {
    el.hidden = true;
    el.innerHTML = "";
    return;
  }
  const byReason = rows.reduce((acc, r) => {
    const k = r.reject_reason || "other";
    (acc[k] = acc[k] || []).push(r);
    return acc;
  }, {});
  const reasonLabel = {
    spread: "wide spread",
    oi: "low open interest",
    volume: "low volume",
    other: "other",
  };
  const pills = Object.entries(byReason)
    .map(([k, arr]) => `<span class="reject-pill reject-${k}">${arr.length} · ${reasonLabel[k] || k}</span>`)
    .join("");

  const detailRows = rows.map((r) => {
    const mid = r[`opt_${side}_mid`];
    const spread = r[`opt_${side}_spread_pct`];
    const oi = r[`opt_${side}_oi`];
    const vol = r[`opt_${side}_volume`];
    const score = r[`${side}_score`];
    return `<tr>
      <td class="sym left">${r.symbol}</td>
      <td>${fmt.num(r.price)}</td>
      <td>${fmt.num(mid)}</td>
      <td>${spread == null ? "-" : (spread * 100).toFixed(1) + "%"}</td>
      <td>${fmt.int(oi)}</td>
      <td>${fmt.int(vol)}</td>
      <td>${fmt.num(score, 0)}</td>
      <td><span class="reject-pill reject-${r.reject_reason || "other"}">${reasonLabel[r.reject_reason] || r.reject_reason || "other"}</span></td>
    </tr>`;
  }).join("");

  el.hidden = false;
  el.innerHTML = `
    <div class="filtered-head">
      <span class="filtered-title">${rows.length} also matched but excluded for liquidity:</span>
      ${pills}
      <button class="btn ghost small filtered-toggle">Show details</button>
    </div>
    <div class="filtered-body" hidden>
      <table class="tbl">
        <thead><tr>
          <th class="left">Sym</th>
          <th>Px</th>
          <th>Opt mid</th>
          <th>Spread%</th>
          <th>OI</th>
          <th>Vol</th>
          <th>Score</th>
          <th>Reason</th>
        </tr></thead>
        <tbody>${detailRows}</tbody>
      </table>
    </div>
  `;

  const toggle = el.querySelector(".filtered-toggle");
  const body = el.querySelector(".filtered-body");
  toggle.addEventListener("click", () => {
    body.hidden = !body.hidden;
    toggle.textContent = body.hidden ? "Show details" : "Hide details";
  });
}

// ---------------------------------------------------------------------------
// CSV export
// ---------------------------------------------------------------------------
function toCsv(rows) {
  if (!rows.length) return "";
  const keys = Object.keys(rows[0]).filter((k) => !Array.isArray(rows[0][k]));
  const header = keys.join(",");
  const lines = rows.map((r) => keys.map((k) => {
    const v = r[k];
    if (v == null) return "";
    const s = String(v).replace(/"/g, '""');
    return /[,"\n]/.test(s) ? `"${s}"` : s;
  }).join(","));
  return [header, ...lines].join("\n");
}

function downloadCsv() {
  const activeTab = $("#results .tab.active")?.dataset.tab || "puts";
  const rows = state.data[activeTab] || [];
  if (!rows.length) return;
  const csv = toCsv(rows);
  const blob = new Blob([csv], { type: "text/csv" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `scan_${activeTab}_${new Date().toISOString().slice(0, 16).replace(/[T:]/g, "-")}.csv`;
  a.click();
  URL.revokeObjectURL(a.href);
}

// ---------------------------------------------------------------------------
// Wire up
// ---------------------------------------------------------------------------
$("#scanBtn").addEventListener("click", startScan);
$("#cancelBtn").addEventListener("click", () => {
  if (state.poll) clearInterval(state.poll);
  $("#scanBtn").disabled = false;
  $("#cancelBtn").disabled = true;
  $("#progressPhase").textContent = "Aborted (client)";
});
$("#exportBtn").addEventListener("click", downloadCsv);

// ---------------------------------------------------------------------------
// Cache panel
// ---------------------------------------------------------------------------
function fmtBytes(n) {
  if (n == null || !Number.isFinite(n)) return "-";
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(0) + " KB";
  return (n / (1024 * 1024)).toFixed(1) + " MB";
}

async function refreshCacheStats() {
  try {
    const r = await fetch("/api/cache/stats");
    if (!r.ok) return;
    const s = await r.json();
    const el = $("#cacheStats");
    if (!s.enabled) {
      el.textContent = "cache: disabled";
      return;
    }
    el.innerHTML =
      `cache: <b>${s.symbols_with_bars}</b> sym &middot; ` +
      `<b>${Number(s.bars_rows || 0).toLocaleString()}</b> bars &middot; ` +
      `<b>${Number(s.iv_rows || 0).toLocaleString()}</b> IV &middot; ` +
      `<b>${s.chain_rows || 0}</b> chains &middot; ` +
      `<b>${s.earnings_rows || 0}</b> earnings &middot; ` +
      `<b>${fmtBytes(s.db_size_bytes)}</b>` +
      (s.newest_bar ? ` &middot; newest <b>${String(s.newest_bar).slice(0, 10)}</b>` : "");
  } catch (_) { /* ignore */ }
}

$("#clearCacheBtn")?.addEventListener("click", async () => {
  if (!confirm("Clear the entire scanner cache?")) return;
  await fetch("/api/cache/clear?scope=all", { method: "POST" });
  refreshCacheStats();
});

refreshCacheStats();
setInterval(refreshCacheStats, 15000);

// ---------------------------------------------------------------------------
// Health bar (degraded-mode indicators)
// ---------------------------------------------------------------------------
function pill(label, value, kind = "idle") {
  return `<span class="pill ${kind}"><span class="pdot"></span>${label} <b>${value}</b></span>`;
}

async function refreshHealth() {
  try {
    const r = await fetch("/api/health");
    if (!r.ok) return;
    const h = await r.json();
    const bar = $("#healthBar");
    const pills = [];

    // IBKR (trigger engine)
    if (!h.engine?.enabled) {
      pills.push(pill("IBKR trigger", "disabled", "idle"));
    } else if (h.engine?.running && h.ibkr?.trigger_connected) {
      pills.push(pill("IBKR trigger", `connected (id ${h.ibkr.trigger_client_id})`, "ok"));
    } else if (h.engine?.running) {
      pills.push(pill("IBKR trigger", "reconnecting", "warn"));
    } else {
      pills.push(pill("IBKR trigger", "stopped", "err"));
    }

    // Live bars
    const lb = h.engine?.live_bars || "unknown";
    const age = h.engine?.last_bar_age_s;
    const within = h.engine?.within_eval_window;
    const wl = h.engine?.watchlist_size ?? 0;
    const ageStr = (age == null) ? "—" : (age < 120 ? `${age}s ago` : `${Math.round(age / 60)}m ago`);

    let lbLabel = lb;
    let lbKind = "idle";
    if (lb === "healthy") {
      lbKind = "ok";
      lbLabel = `healthy · ${ageStr}`;
    } else if (lb === "stale") {
      lbKind = "warn";
      lbLabel = `stale · ${ageStr}`;
    } else if (lb === "degraded") {
      lbKind = "err";
      lbLabel = `degraded · ${ageStr}`;
    } else if (lb === "waiting") {
      lbKind = "idle";
      lbLabel = "waiting for first bar";
    } else if (lb === "idle") {
      lbKind = "idle";
      if (!within) lbLabel = "idle · outside RTH / skip window";
      else if (wl === 0) lbLabel = "idle · empty watchlist";
      else lbLabel = "idle";
    }
    pills.push(pill("Live bars", lbLabel, lbKind));

    // Telegram
    if (!h.telegram?.configured) {
      pills.push(pill("Telegram", "not configured", "warn"));
    } else if (!h.telegram?.enabled) {
      pills.push(pill("Telegram", "disabled", "idle"));
    } else {
      pills.push(pill("Telegram", "on", "ok"));
    }

    // Scheduler
    if (!h.scheduler?.enabled) {
      pills.push(pill("Scheduler", "disabled", "idle"));
    } else if (h.scheduler?.running) {
      const next = h.scheduler.next_run_at ? new Date(h.scheduler.next_run_at) : null;
      const when = next
        ? next.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
        : "-";
      pills.push(pill("Scheduler", `next ${when}`, h.scheduler.last_run_ok === false ? "warn" : "ok"));
    } else {
      pills.push(pill("Scheduler", "stopped", "warn"));
    }

    // Earnings sources
    const es = h.earnings_sources || {};
    const total = (es.csv || 0) + (es.cached || 0) + (es.ibkr || 0) + (es.unknown || 0);
    if (total > 0) {
      const unk = es.unknown || 0;
      const kind = unk / Math.max(1, total) > 0.5 ? "warn" : "ok";
      pills.push(pill("Earnings", `${total - unk}/${total} known`, kind));
    }

    // Cache newest bar
    if (h.cache?.enabled && h.cache?.newest_bar) {
      pills.push(pill("Cache newest", String(h.cache.newest_bar).slice(0, 10), "ok"));
    }

    bar.innerHTML = pills.join("");
  } catch (_) { /* ignore */ }
}

refreshHealth();
setInterval(refreshHealth, 10000);

// Latest-scan poll: show tables from any completed scan (manual or scheduled)
// even if this browser didn't issue it.
loadLatest({ force: true });
setInterval(() => loadLatest(), 30000);

// Per-candidate trigger state (NEW/ARMED/TRIGGERED/COOLDOWN/INVALIDATED)
// plus the "which gates are still missing?" snapshot.
startTriggerStatesPolling();

// ---------------------------------------------------------------------------
// Trigger engine panel
// ---------------------------------------------------------------------------
async function refreshTriggerStatus() {
  try {
    const r = await fetch("/api/triggers/status");
    const s = await r.json();
    const dot = $("#trigDot");
    dot.classList.remove("on", "err");
    if (!s.enabled) {
      dot.classList.add("err");
      $("#trigSubtitle").textContent = "disabled";
      return;
    }
    if (s.running) dot.classList.add("on");
    else if (s.error) dot.classList.add("err");
    const bits = [];
    bits.push(s.running ? "running" : "stopped");
    if (s.connected) bits.push("IBKR ok");
    if (s.telegram_active) bits.push("telegram on"); else if (!s.telegram_configured) bits.push("telegram not set");
    bits.push(`${s.bar_size}`);
    bits.push(`poll ${s.poll_seconds}s`);
    bits.push(`watching ${s.last_tick_symbols ?? 0}`);
    bits.push(`alerts ${s.alerts_total ?? 0}`);
    if (s.rth_only) bits.push("RTH only");
    if (s.error) bits.push(`err: ${s.error.slice(0, 60)}`);
    $("#trigSubtitle").textContent = bits.join(" · ");
  } catch (_) { /* ignore */ }
}

function stateBadge(state) {
  const cls = {
    "NEW":         "state-new",
    "ARMED":       "state-armed",
    "TRIGGERED":   "state-triggered",
    "COOLDOWN":    "state-cooldown",
    "INVALIDATED": "state-invalidated",
  }[state] || "state-new";
  return `<span class="state-badge ${cls}">${state || "NEW"}</span>`;
}

async function refreshWatchlist() {
  try {
    const r = await fetch("/api/watchlist");
    const j = await r.json();
    const host = $("#watchlistTable");
    const rows = j.rows || [];
    $("#wlCount").textContent = rows.length;
    if (!rows.length) {
      host.innerHTML = `<div class="empty" style="padding:14px">Run a scan — its top candidates auto-populate here.</div>`;
      return;
    }
    host.innerHTML = rows.map((r) => {
      const level = r.side === "call" ? r.nearest_support : r.nearest_resistance;
      const levelLabel = r.side === "call" ? "sup" : "res";
      const score = r.score == null ? "-" : Number(r.score).toFixed(0);
      const rsi = r.rsi == null ? "-" : Number(r.rsi).toFixed(1);
      const reason = r.state_reason ? ` <small title="${r.state_reason}">· ${r.state_reason}</small>` : "";
      const streakN = Number(r.appearance_streak || 1);
      const streakTitle = `Appeared in ${streakN} consecutive scan${streakN === 1 ? "" : "s"}${r.first_seen_at ? ` (first at ${new Date(r.first_seen_at).toLocaleString()})` : ""}`;
      const streakCls = streakN >= 3 ? "streak-high" : streakN === 2 ? "streak-mid" : "streak-low";
      const streakBadge = `<span class="streak-badge ${streakCls}" title="${streakTitle}">×${streakN}</span>`;
      return `<div class="wl-row ${r.side}">
        <div>
          <span class="sym">${r.symbol}</span>
          <span class="lvl">${r.side.toUpperCase()} · ${r.trend_label || "-"} · RSI ${rsi}</span>
          ${stateBadge(r.state)}${streakBadge}${reason}
        </div>
        <div class="lvl">@ ${r.price == null ? "-" : Number(r.price).toFixed(2)} &middot; ${levelLabel} ${level == null ? "-" : Number(level).toFixed(2)} &middot; score ${score}</div>
      </div>`;
    }).join("");
  } catch (_) { /* ignore */ }
}

function relTime(isoStr) {
  if (!isoStr) return "-";
  const d = new Date(isoStr);
  const diffSec = (Date.now() - d.getTime()) / 1000;
  if (diffSec < 60) return `${Math.floor(diffSec)}s ago`;
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m ago`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h ago`;
  return d.toLocaleString();
}

async function refreshAlerts() {
  try {
    const r = await fetch("/api/alerts/recent?limit=50");
    const j = await r.json();
    const alerts = j.alerts || [];
    $("#alertsCount").textContent = alerts.length;
    const host = $("#alertsFeed");
    if (!alerts.length) {
      host.innerHTML = `<div class="empty" style="padding:14px">No alerts yet. When the engine fires a trigger it'll appear here and on Telegram.</div>`;
      return;
    }
    host.innerHTML = alerts.map((a) => {
      const cls = a.side === "call" ? "call" : "put";
      const msg = (a.message || "").replace(/<[^>]+>/g, ""); // strip HTML for the UI
      const deliv = a.delivered ? "" : `<div class="nodeliver">(not delivered)</div>`;
      return `<div class="alert ${cls}">
        <div class="hdr"><span class="sym">${a.symbol} ${a.side.toUpperCase()} · ${a.kind}</span><span class="ts">${relTime(a.triggered_at)}</span></div>
        <div class="msg">${msg}</div>
        ${deliv}
      </div>`;
    }).join("");
  } catch (_) { /* ignore */ }
}

// ---------------------------------------------------------------------------
// SPY scalper monitor
// ---------------------------------------------------------------------------
function scalpPill(text, kind = "off") {
  return `<span class="scalp-pill ${kind}">${escapeHtml(text)}</span>`;
}

function scalpSetDot(kind) {
  const dot = $("#scalpDot");
  if (!dot) return;
  dot.classList.remove("on", "err", "warn");
  if (kind) dot.classList.add(kind);
}

function scalpTime(iso) {
  if (!iso) return "-";
  try {
    return new Date(iso).toLocaleTimeString([], {
      hour: "2-digit", minute: "2-digit", second: "2-digit",
    });
  } catch (_) {
    return "-";
  }
}

function scalpAgeSecondsText(seconds) {
  const n = Number(seconds);
  if (!Number.isFinite(n)) return "-";
  if (n < 60) return `${n.toFixed(n < 10 ? 1 : 0)}s`;
  return `${Math.round(n / 60)}m`;
}

function scalpKvs(rows) {
  return `<div class="scalp-kv">${rows.map(([k, v]) => (
    `<span class="k">${escapeHtml(k)}</span><span class="v">${v}</span>`
  )).join("")}</div>`;
}

function scalpContract(p) {
  const c = p.contract || {};
  const right = c.right || (String(p.direction).toUpperCase() === "LONG" ? "C" : "P");
  const strike = c.strike == null ? "-" : Number(c.strike).toFixed(2);
  return `${c.symbol || "SPY"} ${c.expiry || "-"} ${strike}${right}`;
}

function scalpSide(p) {
  const d = String(p.direction || "").toUpperCase();
  return d === "LONG" ? "LONG" : "SHORT";
}

function scalpMoneyClass(v) {
  const n = Number(v || 0);
  return n >= 0 ? "pos" : "neg";
}

function renderScalpChartOpenPnl(openRows = []) {
  const el = $("#scalpChartOpenPnl");
  if (!el) return;
  if (!openRows.length) {
    el.className = "scalp-chart-open-pnl";
    el.textContent = "Open P&L -";
    return;
  }

  let marked = false;
  const total = openRows.reduce((sum, p) => {
    const pnl = p.open_pnl_usd ?? p.unrealized_pnl_usd;
    const n = Number(pnl);
    if (Number.isFinite(n)) {
      marked = true;
      return sum + n;
    }
    return sum;
  }, 0);
  const qty = openRows.reduce((sum, p) => sum + Number(p.qty_open || 0), 0);
  const first = openRows[0];
  const contract = openRows.length === 1 ? ` ${scalpContract(first)}` : ` ${openRows.length} positions`;
  const ages = openRows
    .map((p) => Number(p.last_option_quote_age_s))
    .filter(Number.isFinite);
  const ageText = ages.length ? ` | quote ${Math.round(Math.max(...ages) * 10) / 10}s` : "";
  el.className = `scalp-chart-open-pnl ${marked ? scalpMoneyClass(total) : ""}`.trim();
  el.textContent = marked
    ? `Open P&L ${fmt.signedUsd(total)} | ${qty}x${contract}${ageText}`
    : `Open P&L mark pending | ${qty}x${contract}`;
}

function scalpQuoteAgeText(p) {
  const age = Number(p.last_option_quote_age_s);
  if (!Number.isFinite(age)) return "-";
  const cls = age <= 1 ? "on" : age <= 3 ? "warn" : "off";
  return `${scalpPill(`${age.toFixed(age < 10 ? 1 : 0)}s`, cls)}`;
}

/** Underlying reward:risk as `1:x` (TP vs SL distances from entry). */
function scalpRiskRewardParts(p, stopOverride = null, targetOverride = null) {
  const u0 = Number(p.underlying_at_entry);
  const s = Number(stopOverride ?? p.underlying_stop);
  const t = Number(targetOverride ?? p.underlying_target1);
  const side = scalpSide(p);
  if (!Number.isFinite(u0)) {
    return { rrStr: null, riskPts: null, rewardPts: null };
  }
  if (side === "LONG") {
    const riskPts = u0 - s;
    const rewardPts = t - u0;
    if (!Number.isFinite(riskPts) || !Number.isFinite(rewardPts) || riskPts <= 0 || rewardPts <= 0) {
      return { rrStr: null, riskPts, rewardPts };
    }
    return {
      rrStr: `1:${(rewardPts / riskPts).toFixed(2)}`,
      riskPts,
      rewardPts,
    };
  }
  const riskPts = s - u0;
  const rewardPts = u0 - t;
  if (!Number.isFinite(riskPts) || !Number.isFinite(rewardPts) || riskPts <= 0 || rewardPts <= 0) {
    return { rrStr: null, riskPts, rewardPts };
  }
  return {
    rrStr: `1:${(rewardPts / riskPts).toFixed(2)}`,
    riskPts,
    rewardPts,
  };
}

/** First-order est.: snapshot Δ × (underlying level − entry SPY) × 100 × qty */
function scalpOptionRight(p) {
  return String(p?.contract?.right || p?.snapshot?.right || "").trim().toUpperCase();
}

function scalpSignedOptionDelta(p) {
  const right = scalpOptionRight(p);
  let delta = Number(p?.snapshot?.delta);
  if (!Number.isFinite(delta) || delta === 0) return null;
  if (right === "C") delta = Math.abs(delta);
  if (right === "P") delta = -Math.abs(delta);
  return delta;
}

function scalpOptionIntrinsicAtUnderlying(p, underlyingLevel) {
  const right = scalpOptionRight(p);
  const strike = Number(p?.contract?.strike ?? p?.snapshot?.strike);
  const u = Number(underlyingLevel);
  if (!Number.isFinite(strike) || !Number.isFinite(u)) return 0;
  if (right === "C") return Math.max(u - strike, 0);
  if (right === "P") return Math.max(strike - u, 0);
  return 0;
}

function scalpCurrentExitMark(p) {
  const bid = Number(p?.last_option_bid);
  if (Number.isFinite(bid) && bid > 0) {
    return { price: bid, source: "live bid" };
  }
  const mid = Number(p?.last_option_mid);
  if (Number.isFinite(mid) && mid > 0) {
    return { price: mid, source: "live mid" };
  }
  const entry = Number(p?.entry_fill_price);
  if (Number.isFinite(entry) && entry > 0) {
    return { price: entry, source: "entry fill" };
  }
  return null;
}

function scalpEstOptionPnlAtUnderlying(p, underlyingLevel, qtyOverride = null, realizedOverride = null) {
  const qty = Number(qtyOverride ?? p.qty_open ?? p.qty_initial ?? 0);
  const u0 = Number(p.last_underlying ?? p.underlying_at_entry);
  const u1 = Number(underlyingLevel);
  const d = scalpSignedOptionDelta(p);
  const mark = scalpCurrentExitMark(p);
  const entry = Number(p.entry_fill_price);
  if (
    !Number.isFinite(qty)
    || qty <= 0
    || !Number.isFinite(u0)
    || !Number.isFinite(u1)
    || !Number.isFinite(d)
    || !mark
    || !Number.isFinite(entry)
    || entry <= 0
  ) {
    return null;
  }
  const intrinsicFloor = scalpOptionIntrinsicAtUnderlying(p, u1);
  const projectedRaw = mark.price + d * (u1 - u0);
  const projectedExit = Math.max(0, intrinsicFloor, projectedRaw);
  const realized = Number(realizedOverride ?? p.realized_pnl_usd ?? 0);
  const quoteAge = Number(p.last_option_quote_age_s);
  const pnl = realized + (projectedExit - entry) * 100 * qty;
  return {
    pnl,
    projectedExit,
    projectedRaw,
    intrinsicFloor,
    qty,
    realized,
    delta: d,
    baseMark: mark.price,
    source: mark.source,
    fromUnderlying: u0,
    toUnderlying: u1,
    quoteAge: Number.isFinite(quoteAge) ? quoteAge : null,
  };
}

function scalpFmtEstPnl(v) {
  if (v == null || !Number.isFinite(v)) {
    return `<div class="scalp-cell-est muted" title="Est. needs snapshot delta from entry">—</div>`;
  }
  return `<div class="scalp-cell-est ${scalpMoneyClass(v)}" title="Approx. option P&amp;L if SPY touches level (Δ×ΔSPY×100×qty)">${fmt.signedUsd(v)}</div>`;
}

function scalpEstimateTitle(est) {
  if (!est) return "Estimate unavailable: needs option quote, entry fill, and delta";
  const age = est.quoteAge == null ? "" : `, quote age ${est.quoteAge.toFixed(est.quoteAge < 10 ? 1 : 0)}s`;
  return (
    `Est. total P&L ${fmt.signedUsd(est.pnl)}; projected exit ${fmt.usd(est.projectedExit)} ` +
    `from ${est.source} ${fmt.usd(est.baseMark)} + delta ${est.delta.toFixed(2)} ` +
    `on SPY ${fmt.num(est.fromUnderlying)} -> ${fmt.num(est.toUnderlying)}${age}. ` +
    "Includes realized P&L; excludes IV/theta changes and fill slippage."
  );
}

function scalpFmtEstPnl(est) {
  if (!est || !Number.isFinite(est.pnl)) {
    return `<div class="scalp-cell-est muted" title="Estimate needs live option mark, entry fill, and delta">-</div>`;
  }
  const sub = Number.isFinite(est.projectedExit)
    ? `<span class="muted">@ ${fmt.usd(est.projectedExit)}</span>`
    : "";
  return `<div class="scalp-cell-est ${scalpMoneyClass(est.pnl)}" title="${escapeAttr(scalpEstimateTitle(est))}">${fmt.signedUsd(est.pnl)}${sub}</div>`;
}

function scalpEstLineBit(est) {
  if (!est || !Number.isFinite(est.pnl)) return "";
  return ` | est ${fmt.signedUsd(est.pnl)} @ ${fmt.usd(est.projectedExit)}`;
}

function scalpLineRiskRewardBit(kind, est, points = null) {
  const isStop = kind === "sl";
  if (est && Number.isFinite(est.pnl)) {
    const label = isStop
      ? est.pnl >= 0 ? "lock" : "risk"
      : "reward";
    return ` | ${label} ${fmt.signedUsd(est.pnl)} @ ${fmt.usd(est.projectedExit)}`;
  }
  const pts = Number(points);
  if (Number.isFinite(pts) && pts > 0) {
    return ` | ${isStop ? "risk" : "reward"} ${fmt.num(pts)} SPY`;
  }
  return "";
}

/** Stable id for API + chart lines (JSON uses ``id``). */
function scalpPositionId(p) {
  const id = p?.id ?? p?.position_id;
  if (id == null) return "";
  const s = String(id).trim();
  return s;
}

function scalpOpenLegs(p) {
  return (p?.legs || []).filter((leg) => {
    const q = Number(leg.qty_open ?? 0);
    return q > 0 && !leg.closed;
  });
}

function scalpLegLabel(leg, idx = 0) {
  const raw = String(leg?.id || "").trim();
  if (/^L\d+$/i.test(raw)) return `Contract ${raw.slice(1)}`;
  return raw || `Contract ${idx + 1}`;
}

function renderScalpPositionTable(host, rows, closed = false) {
  if (!host) return;
  if (!rows.length) {
    host.innerHTML = `<div class="empty" style="padding:18px">No ${closed ? "closed" : "open"} scalper positions.</div>`;
    return;
  }
  const head = closed
    ? `<tr><th class="left">ID</th><th>Side</th><th class="left">Contract</th><th>Qty</th><th>Entry</th><th>SPY in</th><th>Stop</th><th>T1</th><th>P&L</th><th class="left">Reason</th></tr>`
    : `<tr><th class="left">ID</th><th>Side</th><th class="left">Contract</th><th>Qty</th><th>Entry</th><th>Mark</th><th>P&L</th><th>Quote</th><th>SPY in</th><th>Last SPY</th><th>Stop</th><th>Est @SL</th><th>T1</th><th>Est @TP</th><th class="right">R:R</th><th>R</th><th>Status</th></tr>`;
  const body = rows.map((p) => {
    const side = scalpSide(p);
    const sideCls = side === "LONG" ? "long" : "short";
    const qty = `${p.qty_open ?? 0}/${p.qty_initial ?? 0}`;
    if (closed) {
      return `<tr>
        <td class="left">${escapeHtml(p.id || "-")}</td>
        <td class="${sideCls}">${side}</td>
        <td class="left">${escapeHtml(scalpContract(p))}</td>
        <td>${qty}</td>
        <td>${fmt.usd(p.entry_fill_price)}</td>
        <td>${fmt.num(p.underlying_at_entry)}</td>
        <td>${fmt.num(p.underlying_stop)}</td>
        <td>${fmt.num(p.underlying_target1)}</td>
        <td class="${scalpMoneyClass(p.realized_pnl_usd)}">${fmt.signedUsd(p.realized_pnl_usd)}</td>
        <td class="left">${escapeHtml(p.close_reason || "-")}</td>
      </tr>`;
    }
    const status = p.manual
      ? "manual"
      : p.half_taken
      ? (p.trail_active ? "trail" : "half")
      : "initial";
    const pnl = p.open_pnl_usd ?? p.unrealized_pnl_usd;
    const bidPnl = p.open_pnl_bid_usd;
    const pnlTitle = bidPnl == null
      ? ""
      : ` title="Bid liquidation P&L: ${fmt.signedUsd(bidPnl)}"`;
    const mark = p.last_option_mid == null
      ? "-"
      : `${fmt.usd(p.last_option_mid)}${p.last_option_bid != null && p.last_option_ask != null ? ` <span class="muted">${fmt.usd(p.last_option_bid)}/${fmt.usd(p.last_option_ask)}</span>` : ""}`;
    const estSl = scalpEstOptionPnlAtUnderlying(p, p.underlying_stop);
    const estTp = scalpEstOptionPnlAtUnderlying(p, p.underlying_target1);
    const rr = scalpRiskRewardParts(p);
    const rrCell = rr.rrStr
      ? `<td class="right scalp-rr-cell" title="Underlying reward : risk (distance TP vs SL from entry)">${rr.rrStr}</td>`
      : `<td class="muted right scalp-rr-cell">—</td>`;
    return `<tr>
      <td class="left">${escapeHtml(p.id || "-")}</td>
      <td class="${sideCls}">${side}</td>
      <td class="left">${escapeHtml(scalpContract(p))}</td>
      <td>${qty}</td>
      <td>${fmt.usd(p.entry_fill_price)}</td>
      <td>${mark}</td>
      <td class="${scalpMoneyClass(pnl)}"${pnlTitle}>${fmt.signedUsd(pnl)}</td>
      <td>${scalpQuoteAgeText(p)}</td>
      <td>${fmt.num(p.underlying_at_entry)}</td>
      <td>${fmt.num(p.last_underlying)}</td>
      <td>${fmt.num(p.underlying_stop)}</td>
      <td class="scalp-est-cell">${scalpFmtEstPnl(estSl)}</td>
      <td>${fmt.num(p.underlying_target1)}</td>
      <td class="scalp-est-cell">${scalpFmtEstPnl(estTp)}</td>
      ${rrCell}
      <td>${fmt.num(p.initial_R)}</td>
      <td>${escapeHtml(status)}</td>
    </tr>`;
  }).join("");
  host.innerHTML = `<div class="scalp-table-wrap"><table class="tbl scalp-table"><thead>${head}</thead><tbody>${body}</tbody></table></div>`;
}

function renderScalpAlerts(host, alerts) {
  if (!host) return;
  if (!alerts.length) {
    host.innerHTML = `<div class="empty" style="padding:18px">No scalper alerts yet.</div>`;
    return;
  }
  host.innerHTML = alerts.map((a) => {
    const direction = String(a.direction || "").toUpperCase();
    const cls = direction === "LONG" ? "call" : "put";
    const option = a.option
      ? `${a.option.expiry || "-"} ${fmt.num(a.option.strike)}${a.side || ""} @ ${fmt.usd(a.option.mid)}`
      : `no option snapshot${a.option_error ? ": " + a.option_error : ""}`;
    const delivered = a.delivered
      ? ""
      : `<div class="nodeliver">${escapeHtml(a.delivery_error || "not delivered")}</div>`;
    return `<div class="alert ${cls}">
      <div class="hdr">
        <span class="sym">${direction} · ${escapeHtml(a.strategy || "-")} · SPY ${fmt.num(a.spy_price)}</span>
        <span class="ts">${relTime(a.ts)}</span>
      </div>
      <div class="msg">${escapeHtml(option)} · VWAP ${fmt.num(a.vwap)} · EMA ${fmt.num(a.bias_ema_5m)}
${escapeHtml(a.reason || "")}</div>
      ${delivered}
    </div>`;
  }).join("");
}

function renderScalpStrategies(strategies, toggles = {}) {
  const host = $("#scalpStrategies");
  if (!host) return;
  const labels = {
    impulse_pullback: "Impulse",
    big_candle: "Big candle",
    breakout_retest: "Breakout retest",
    vwap_band_reversal: "VWAP 1m bands",
    vwap_trend_continuation: "VWAP/EMA trend",
    vwap_trend_start: "VWAP/EMA start",
    vwap_gain: "VWAP gain",
    vwap_loss: "VWAP loss",
    vwap_reclaim: "VWAP reclaim",
  };
  const keys = Object.keys(labels);
  if ((!strategies || !keys.some((k) => strategies[k])) && !keys.some((k) => toggles[k])) {
    host.innerHTML = `<div class="empty" style="padding:18px">No strategy state yet.</div>`;
    return;
  }
  host.innerHTML = `<div class="scalp-strategies">${keys.map((key) => {
    const toggle = toggles[key] || {};
    const s = strategies[key] || toggle || {};
    const enabled = s.enabled !== false;
    const busy = state.scalperStrategyBusy.has(key);
    let detail = "";
    if (key === "big_candle") {
      detail = `ready ${s.ready ? "yes" : "no"}<br>L pending ${s.long_pending ? "yes" : "no"} · S pending ${s.short_pending ? "yes" : "no"}`;
    } else if (key === "breakout_retest") {
      detail = `L ${s.long || "-"} @ ${fmt.num(s.long_level)}<br>S ${s.short || "-"} @ ${fmt.num(s.short_level)}`;
    } else if (key === "vwap_reclaim") {
      detail = `L ready ${s.long_ready ? "yes" : "no"}<br>S ready ${s.short_ready ? "yes" : "no"}`;
    } else if (key === "vwap_gain" || key === "vwap_loss") {
      detail = `prev ${fmt.num(s.prev_close)}<br>vwap ${fmt.num(s.prev_vwap)}`;
    } else if (key === "vwap_band_reversal") {
      const slope = s.vwap_slope_pct == null ? "-" : `${(Number(s.vwap_slope_pct) * 100).toFixed(3)}%`;
      detail = `lower ${fmt.num(s.lower)} / upper ${fmt.num(s.upper)}<br>bars ${s.session_bars ?? 0} / ATR ${fmt.num(s.atr_1m)}<br>slope ${slope} / buffer ${fmt.num(s.reclaim_buffer)}`;
    } else if (key === "vwap_trend_continuation") {
      const rej = s.last_rejection?.rejection_reason || "-";
      detail = `vwap ${fmt.num(s.vwap)} / slope ${fmt.num(s.vwap_slope)}<br>EMA9 ${fmt.num(s.ema9)} / EMA21 ${fmt.num(s.ema21)}<br>bars ${s.session_bars ?? 0} / reject ${escapeHtml(String(rej)).slice(0, 36)}`;
    } else if (key === "vwap_trend_start") {
      const rej = s.last_rejection?.rejection_reason || "-";
      detail = `vwap ${fmt.num(s.vwap)} / slope ${fmt.num(s.vwap_slope)}<br>EMA9 ${fmt.num(s.ema9)} / EMA21 ${fmt.num(s.ema21)}<br>macro >= ${fmt.num(s.min_macro_score)} / reject ${escapeHtml(String(rej)).slice(0, 36)}`;
    } else {
      detail = `L ${s.long || "-"}<br>S ${s.short || "-"}`;
    }
    return `<div class="scalp-strategy">
      <div class="name">
        <span>${labels[key]}</span>
        <label class="scalp-switch" title="${enabled ? "Disable" : "Enable"} ${labels[key]}">
          <input type="checkbox" data-scalp-strategy="${key}" ${enabled ? "checked" : ""} ${busy ? "disabled" : ""} aria-label="Toggle ${labels[key]}">
          <span></span>
        </label>
      </div>
      <div class="detail">${detail}</div>
    </div>`;
  }).join("")}</div>`;
}

function scalpOptionCacheText(cache) {
  if (!cache || cache.enabled === false) return scalpPill("off", "off");
  const fmtLeg = (leg, label) => {
    if (!leg || !leg.ready) {
      const err = leg?.error ? ` ${escapeHtml(String(leg.error).slice(0, 36))}` : "";
      return `${label}:${scalpPill("empty", "off")}${err}`;
    }
    const age = leg.age_s == null ? "?" : `${Math.round(Number(leg.age_s))}s`;
    const stale = leg.age_s != null && cache.ttl_s != null && Number(leg.age_s) > Number(cache.ttl_s);
    const txt = `${fmt.num(leg.strike, 0)}${leg.right || ""} ${fmt.usd(leg.mid)} ${age}`;
    return `${label}:${scalpPill(txt, stale ? "warn" : "on")}`;
  };
  return `${fmtLeg(cache.calls, "C")} ${fmtLeg(cache.puts, "P")}`;
}

function renderScalperMonitor(s, positions, alertPayload) {
  const enabled = s && s.enabled !== false;
  const open = positions?.open || [];
  const closed = positions?.closed || [];
  const alerts = alertPayload?.alerts || [];
  state.scalperPendingLimitOrders = s?.engine?.pending_manual_limits || [];
  $("#scalpOpenCount").textContent = open.length;
  $("#scalpClosedCount").textContent = closed.length;
  $("#scalpAlertsCount").textContent = alerts.length;
  state.scalperOpenPositions = open;
  updateScalpChartPositionSelect(open);

  if (!enabled) {
    scalpSetDot("err");
    $("#scalpSubtitle").textContent = "disabled";
    $("#scalpMetricFeed").textContent = "disabled";
    $("#scalpMetricSpy").textContent = "-";
    $("#scalpMetricVwap").textContent = "-";
    $("#scalpMetricOpen").textContent = "0";
    $("#scalpMetricPnl").textContent = "-";
    renderScalpChartOpenPnl([]);
    $("#scalpSignalState").innerHTML = scalpKvs([["Engine", scalpPill("disabled", "err")]]);
    $("#scalpRiskState").innerHTML = scalpKvs([["Trader", scalpPill("off", "off")]]);
    renderScalpStrategies(null, s.strategy_toggles || {});
    renderScalpPositionTable($("#scalpOpenPositions"), [], false);
    renderScalpPositionTable($("#scalpClosedPositions"), [], true);
    renderScalpAlerts($("#scalpAlertsFeed"), []);
    syncScalpChartTpSlLines([]);
    syncScalpChartOrderLines();
    return;
  }

  const feedRunning = !!s.running;
  const engineRunning = !!s.engine?.running;
  const trader = s.trader || {};
  const traderRunning = !!trader.running;
  const tradeEnabled = !!trader.trade_enabled;
  const risk = s.engine?.risk || {};
  const optionCache = s.engine?.option_cache || {};
  const signals = s.engine?.signals || {};
  const evalWindow = s.engine?.eval_window || {};
  const structure = signals.structure_5m || {};
  const pnl = Number(trader.realized_pnl_today || 0);
  const lastSkip = trader.last_entry_skip || null;
  const buffers = s.buffers || {};
  const withinEval = evalWindow.within_eval_window;
  const outsideEval = withinEval === false;
  const manualSafety = s.manual_safety || {};
  const manualArmed = manualSafety.state === "ARMED" || manualSafety.armed === true;
  const manualReason = manualSafety.reason || (manualArmed ? "ready" : "blocked");
  state.scalperManualTradingArmed = manualArmed;
  state.scalperManualBlockReason = manualReason;
  const dotKind = feedRunning && engineRunning
    ? (outsideEval ? "" : "on")
    : (s.reason ? "err" : "warn");
  scalpSetDot(dotKind);

  const bits = [];
  bits.push(feedRunning && engineRunning
    ? (outsideEval ? "idle outside RTH / skip window" : "running")
    : "stopped");
  if (s.symbol) bits.push(s.symbol);
  if (buffers["5s"] != null) bits.push(`5s ${buffers["5s"]}`);
  if (s.last_5s_ts) bits.push(`last ${relTime(s.last_5s_ts)}`);
  bits.push(tradeEnabled ? "paper trading on" : "alerts only");
  bits.push(`manual ${manualArmed ? "armed" : "blocked"}`);
  if (s.reason) bits.push(String(s.reason).slice(0, 80));
  $("#scalpSubtitle").textContent = bits.join(" · ");

  const manualBuyBtn = $("#scalpManualBuyBtn");
  if (manualBuyBtn && !state.scalperManualOrderBusy) {
    manualBuyBtn.disabled = !manualArmed;
    manualBuyBtn.title = manualArmed
      ? "Buy the selected SPY option"
      : `Manual Trading BLOCKED: ${manualReason}`;
  }
  const manualLimitBtn = $("#scalpChartPlaceLimitBtn");
  if (manualLimitBtn && !state.scalperManualOrderBusy) {
    manualLimitBtn.disabled = !manualArmed;
    manualLimitBtn.title = manualArmed
      ? "Place app-managed SPY limit trigger using chart entry/SL/TP"
      : `Manual Trading BLOCKED: ${manualReason}`;
  }

  $("#scalpMetricFeed").innerHTML = feedRunning ? `<span class="pos">running</span>` : `<span class="neg">stopped</span>`;
  $("#scalpMetricSpy").textContent = s.last_5s_close == null ? "-" : fmt.num(s.last_5s_close);
  $("#scalpMetricVwap").textContent = s.vwap == null ? "-" : fmt.num(s.vwap);
  $("#scalpMetricOpen").textContent = String(open.length);
  $("#scalpMetricPnl").innerHTML = `<span class="${pnl >= 0 ? "pos" : "neg"}">${fmt.signedUsd(pnl)}</span>`;

  $("#scalpSignalState").innerHTML = scalpKvs([
    ["Feed", scalpPill(feedRunning ? "running" : "stopped", feedRunning ? "on" : "warn")],
    ["Engine", scalpPill(
      engineRunning ? (outsideEval ? "idle" : "running") : "stopped",
      engineRunning ? (outsideEval ? "off" : "on") : "warn",
    )],
    ["Eval window", outsideEval
      ? `${scalpPill("outside", "off")} ${escapeHtml(evalWindow.open_time || "-")}-${escapeHtml(evalWindow.close_time || "-")} ET`
      : scalpPill("active", "on")],
    ["Last 5s", `${fmt.num(s.last_5s_close)} <span class="scalp-pill off">${escapeHtml(scalpTime(s.last_5s_ts))}</span>`],
    ["VWAP", fmt.num(s.vwap)],
    ["5m EMA", fmt.num(signals.bias_ema_5m)],
    ["Option cache", scalpOptionCacheText(optionCache)],
    ["Long machine", scalpPill(signals.long || "-", signals.long === "ARMED" ? "warn" : "off")],
    ["Short machine", scalpPill(signals.short || "-", signals.short === "ARMED" ? "warn" : "off")],
    ["5m structure", `${scalpPill(structure.bias || "none", structure.bias ? "on" : "off")} @ ${fmt.num(structure.break_level)}`],
  ]);

  $("#scalpRiskState").innerHTML = scalpKvs([
    ["Manual trading", `${scalpPill(manualArmed ? "ARMED" : "BLOCKED", manualArmed ? "on" : "warn")} ${escapeHtml(manualReason)}`],
    ["IBKR", scalpPill(
      manualSafety.ibkr?.connected ? "connected" : "disconnected",
      manualSafety.ibkr?.connected ? "on" : "warn",
    )],
    ["SPY feed", `${scalpPill(
      manualSafety.spy_feed?.fresh ? "fresh" : "stale",
      manualSafety.spy_feed?.fresh ? "on" : "warn",
    )} ${escapeHtml(scalpAgeSecondsText(manualSafety.spy_feed?.last_5s_age_s))} / ${escapeHtml(scalpAgeSecondsText(manualSafety.spy_feed?.max_age_s))}`],
    ["Option quotes", scalpPill(
      manualSafety.option_quotes?.state || "n/a",
      manualSafety.option_quotes?.fresh === false ? "warn" : (manualSafety.option_quotes?.fresh === true ? "on" : "off"),
    )],
    ["Position monitor", `${scalpPill(
      manualSafety.position_monitor?.active ? "active" : "inactive",
      manualSafety.position_monitor?.active ? "on" : "warn",
    )} ${escapeHtml(scalpAgeSecondsText(manualSafety.position_monitor?.last_heartbeat_age_s))}`],
    ["Last order ack", manualSafety.last_order_ack_ts
      ? `${escapeHtml(relTime(manualSafety.last_order_ack_ts))}`
      : "-"],
    ["Trader", scalpPill(traderRunning ? "running" : "stopped", traderRunning ? "on" : "warn")],
    ["Mode", scalpPill(tradeEnabled ? "paper orders" : "alerts only", tradeEnabled ? "warn" : "off")],
    ["Risk sizing", scalpPill(trader.risk_sizing_enabled ? "on" : "off", trader.risk_sizing_enabled ? "on" : "off")],
    ["Max risk", trader.max_risk_per_trade_usd == null ? "-" : fmt.usd(trader.max_risk_per_trade_usd)],
    ["Max contracts (signals)", trader.max_trade_contracts == null ? "-" : String(trader.max_trade_contracts)],
    ["Manual buy max", trader.manual_max_trade_contracts == null ? "-" : String(trader.manual_max_trade_contracts)],
    ["Alerts today", `${risk.alerts_today ?? 0}/${risk.max_alerts_per_day ?? "-"}`],
    ["Lockout", risk.lockout_until ? fmtWhen(risk.lockout_until) : "-"],
    ["Last skip", lastSkip
      ? `${escapeHtml(lastSkip.reason || "-")} <span class="scalp-pill off">${escapeHtml(relTime(lastSkip.ts))}</span>`
      : "-"],
    ["Daily P&L", `<span class="${pnl >= 0 ? "pos" : "neg"}">${fmt.signedUsd(pnl)}</span> / loss cap ${fmt.usd(trader.daily_loss_cap_usd)}`],
  ]);

  renderScalpStrategies(signals.strategies || {}, s.strategy_toggles || {});
  renderScalpChartOpenPnl(open);
  renderScalpPositionTable($("#scalpOpenPositions"), open, false);
  renderScalpPositionTable($("#scalpClosedPositions"), closed.slice().reverse(), true);
  renderScalpAlerts($("#scalpAlertsFeed"), alerts);
  syncScalpChartTpSlLines(open);
  syncScalpChartOrderLines();
}

async function setScalperStrategy(strategy, enabled) {
  if (!strategy || state.scalperStrategyBusy.has(strategy)) return;
  state.scalperStrategyBusy.add(strategy);
  const input = document.querySelector(`input[data-scalp-strategy="${strategy}"]`);
  if (input) input.disabled = true;
  try {
    const res = await fetch("/api/scalper/strategy", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ strategy, enabled, persist: true }),
    });
    if (!res.ok) {
      throw new Error(await res.text());
    }
  } catch (e) {
    if (input) input.checked = !enabled;
    alert(`Scalper strategy toggle failed: ${e?.message || e}`);
  } finally {
    state.scalperStrategyBusy.delete(strategy);
    await refreshScalperMonitor();
  }
}

/** SPY price from chart Y (px). LC returns null outside the candle pane when ATR/volume share the canvas — interpolate within margin band. */
function scalpChartPixelToSpyPrice(y) {
  const candle = state.scalperChartSeries?.candle;
  const el = $("#scalpLiveChart");
  const ext = state.scalpChartSpyExtents;
  if (!candle || !el) return null;
  const direct = candle.coordinateToPrice(y);
  if (direct != null && Number.isFinite(Number(direct))) return Number(direct);
  if (!ext || !Number.isFinite(ext.min) || !Number.isFinite(ext.max)) return null;
  const h = el.clientHeight || 1;
  const topM = 0.02;
  const botM = 0.30;
  const topPx = h * topM;
  const botPx = h * (1 - botM);
  const yClamped = Math.min(Math.max(y, topPx), botPx);
  const t = (yClamped - topPx) / Math.max(botPx - topPx, 1e-9);
  return ext.max - t * (ext.max - ext.min);
}

function initScalperLiveChart() {
  if (state.scalperChart) return true;
  const el = $("#scalpLiveChart");
  if (!el) return false;
  if (!window.LightweightCharts) {
    $("#scalpChartMeta").textContent = "chart library unavailable";
    return false;
  }

  const chart = LightweightCharts.createChart(el, {
    layout: {
      background: { color: "#0f0f12" },
      textColor: "#d0d0d5",
    },
    grid: {
      vertLines: { color: "rgba(255,255,255,0.04)" },
      horzLines: { color: "rgba(255,255,255,0.04)" },
    },
    rightPriceScale: { borderColor: "rgba(255,255,255,0.1)" },
    timeScale: {
      borderColor: "rgba(255,255,255,0.1)",
      timeVisible: true,
      secondsVisible: false,
    },
    crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
    autoSize: true,
  });
  const candle = chart.addCandlestickSeries({
    upColor: "#4ec97a",
    downColor: "#d96a78",
    borderUpColor: "#4ec97a",
    borderDownColor: "#d96a78",
    wickUpColor: "#4ec97a",
    wickDownColor: "#d96a78",
    priceLineVisible: false,
  });
  const vwapSession = chart.addLineSeries({
    color: "#8b8b98",
    lineWidth: 1,
    lineStyle: LightweightCharts.LineStyle.Dotted,
    priceLineVisible: false,
    lastValueVisible: true,
    title: "VWAP session",
  });
  const vwap = chart.addLineSeries({
    color: "#e6d36f",
    lineWidth: 2,
    priceLineVisible: false,
    lastValueVisible: true,
    title: "VWAP RTH",
  });
  const upper = chart.addLineSeries({
    color: "#7ec3ff",
    lineWidth: 1,
    lineStyle: LightweightCharts.LineStyle.Dashed,
    priceLineVisible: false,
    lastValueVisible: true,
    title: "Upper band",
  });
  const lower = chart.addLineSeries({
    color: "#7ec3ff",
    lineWidth: 1,
    lineStyle: LightweightCharts.LineStyle.Dashed,
    priceLineVisible: false,
    lastValueVisible: true,
    title: "Lower band",
  });
  const ema9 = chart.addLineSeries({
    color: "#c084fc",
    lineWidth: 1,
    priceLineVisible: false,
    lastValueVisible: true,
    title: "EMA 9",
  });
  const ema21 = chart.addLineSeries({
    color: "#fb7185",
    lineWidth: 1,
    priceLineVisible: false,
    lastValueVisible: true,
    title: "EMA 21",
  });
  const atr = chart.addLineSeries({
    color: "#7ecbff",
    lineWidth: 1,
    priceScaleId: "atr",
    priceLineVisible: false,
    lastValueVisible: true,
    title: "ATR(14)",
  });
  const adx = chart.addLineSeries({
    color: "#a78bfa",
    lineWidth: 1,
    priceScaleId: "adx",
    priceLineVisible: false,
    lastValueVisible: true,
    title: "ADX(14)",
  });
  const volume = chart.addHistogramSeries({
    priceFormat: { type: "volume" },
    priceScaleId: "",
    color: "rgba(255,255,255,0.25)",
  });

  chart.priceScale("right").applyOptions({
    scaleMargins: { top: 0.02, bottom: 0.30 },
  });
  chart.priceScale("atr").applyOptions({
    scaleMargins: { top: 0.71, bottom: 0.17 },
    borderColor: "rgba(255,255,255,0.1)",
  });
  chart.priceScale("adx").applyOptions({
    scaleMargins: { top: 0.77, bottom: 0.08 },
    borderColor: "rgba(255,255,255,0.1)",
  });
  chart.priceScale("").applyOptions({
    scaleMargins: { top: 0.88, bottom: 0 },
  });

  const lockChartRange = () => {
    if (!state.scalperChartProgrammaticRange && state.scalperChartHasData) {
      state.scalperChartUserLocked = true;
    }
  };
  el.addEventListener("pointerdown", lockChartRange);
  el.addEventListener("wheel", lockChartRange, { passive: true });
  el.addEventListener("touchstart", lockChartRange, { passive: true });
  chart.timeScale().subscribeVisibleLogicalRangeChange((range) => {
    if (!state.scalperChartProgrammaticRange && range) {
      state.scalperChartVisibleLogicalRange = {
        from: Number(range.from),
        to: Number(range.to),
      };
    }
    requestAnimationFrame(() => drawScalpVolumeProfile(state.scalperVolumeProfilePayload));
  });

  state.scalperChart = chart;
  state.scalperChartSeries = { candle, vwapSession, vwap, upper, lower, ema9, ema21, atr, adx, volume };
  if (!state._scalpVolumeProfileResizeBound) {
    state._scalpVolumeProfileResizeBound = true;
    window.addEventListener("resize", () => {
      requestAnimationFrame(() => drawScalpVolumeProfile(state.scalperVolumeProfilePayload));
    });
  }
  if (!state._scalpCrosshairBound) {
    state._scalpCrosshairBound = true;
    chart.subscribeCrosshairMove((param) => {
      if (!param?.point) return;
      const n = scalpChartPixelToSpyPrice(param.point.y);
      if (n != null && Number.isFinite(n)) state.scalpChartCrosshairSpy = n;
    });
  }
  if (!state._scalpChartClickBound) {
    state._scalpChartClickBound = true;
    chart.subscribeClick((param) => {
      if (!state.scalperChartLevelMode || !param?.point) return;
      let n = scalpChartPixelToSpyPrice(param.point.y);
      if (n == null || !Number.isFinite(n)) {
        n = state.scalpChartCrosshairSpy;
      }
      if (n == null || !Number.isFinite(n)) {
        const h = $("#scalpChartLevelHint");
        if (h) {
          h.textContent = "Could not read SPY price — click in the upper candle area, or hover price with crosshair first.";
        }
        return;
      }
      if (["entry", "order_sl", "order_tp"].includes(state.scalperChartLevelMode)) {
        setScalpChartOrderPlanLevel(state.scalperChartLevelMode, n);
        return;
      }
      const pid = $("#scalpChartLevelPos")?.value;
      if (!pid) {
        const h = $("#scalpChartLevelHint");
        if (h) h.textContent = "Select an open position in the dropdown first.";
        return;
      }
      sendScalpChartLevels(pid, state.scalperChartLevelMode, n);
    });
  }
  return true;
}

function updateScalpChartPositionSelect(open) {
  const sel = $("#scalpChartLevelPos");
  if (!sel) return;
  const prev = sel.value;
  sel.innerHTML = '<option value="">— open trade —</option>';
  (open || []).forEach((p) => {
    const pid = scalpPositionId(p);
    if (!pid) return;
    const opt = document.createElement("option");
    opt.value = pid;
    const q = p.qty_open ?? p.qty_initial ?? 1;
    const legs = scalpOpenLegs(p);
    const legBit = legs.length > 1 ? ` · ${legs.length} contracts` : "";
    opt.textContent = `${scalpContract(p)} ×${q}${legBit}`;
    sel.appendChild(opt);
  });
  const ok = [...sel.options].some((o) => o.value === prev);
  if (ok) sel.value = prev;
  updateScalpChartLegSelect();
  syncScalpChartManualTrailUI();
}

function updateScalpChartLegSelect() {
  const sel = $("#scalpChartLevelLeg");
  if (!sel) return;
  const prev = sel.value;
  const p = selectedScalpChartPosition();
  const legs = scalpOpenLegs(p);
  sel.innerHTML = '<option value="">All</option>';
  legs.forEach((leg, idx) => {
    const opt = document.createElement("option");
    opt.value = String(leg.id || "");
    const q = Number(leg.qty_open ?? 0);
    const sl = Number(leg.underlying_stop);
    const tp = Number(leg.underlying_target1);
    const trail = leg.trail_active
      ? " · trailing"
      : leg.manual_trail_swings
      ? " · trail on"
      : "";
    opt.textContent = `${scalpLegLabel(leg, idx)} ×${q} · SL ${fmt.num(sl)} · TP ${fmt.num(tp)}${trail}`;
    sel.appendChild(opt);
  });
  const ok = [...sel.options].some((o) => o.value === prev);
  sel.value = ok ? prev : "";
  sel.disabled = legs.length <= 0;
}

function selectedScalpChartPosition() {
  const pid = $("#scalpChartLevelPos")?.value;
  if (!pid) return null;
  return (state.scalperOpenPositions || []).find((p) => scalpPositionId(p) === pid) || null;
}

function selectedScalpChartLegId() {
  const p = selectedScalpChartPosition();
  if (!p) return "";
  const legId = String($("#scalpChartLevelLeg")?.value || "").trim();
  return scalpOpenLegs(p).some((leg) => String(leg.id || "") === legId) ? legId : "";
}

function selectedScalpChartLeg() {
  const p = selectedScalpChartPosition();
  const legId = selectedScalpChartLegId();
  if (!p || !legId) return null;
  return scalpOpenLegs(p).find((leg) => String(leg.id || "") === legId) || null;
}

function syncScalpChartManualTrailUI() {
  const wrap = $("#scalpChartTrailWrap");
  const cb = $("#scalpChartTrailSwingsPos");
  if (!wrap || !cb) return;
  const p = selectedScalpChartPosition();
  if (!p || !p.manual) {
    wrap.hidden = true;
    return;
  }
  wrap.hidden = false;
  const leg = selectedScalpChartLeg();
  if (leg) {
    cb.indeterminate = false;
    cb.checked = Boolean(leg.manual_trail_swings);
    return;
  }
  const legs = scalpOpenLegs(p);
  if (legs.length) {
    const enabled = legs.filter((item) => Boolean(item.manual_trail_swings));
    cb.checked = enabled.length === legs.length;
    cb.indeterminate = enabled.length > 0 && enabled.length < legs.length;
    return;
  }
  cb.indeterminate = false;
  cb.checked = Boolean(p.manual_trail_swings);
}

async function saveScalpChartManualTrail(checked) {
  const pid = $("#scalpChartLevelPos")?.value;
  const hint = $("#scalpChartLevelHint");
  if (!pid) return;
  const p = selectedScalpChartPosition();
  if (!p?.manual) return;
  if (hint) hint.textContent = "Saving trail setting…";
  const body = { position_id: pid, manual_trail_swings: Boolean(checked) };
  const legId = selectedScalpChartLegId();
  if (legId) body.leg_id = legId;
  try {
    const res = await fetch("/api/scalper/position-levels", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const payload = await res.json().catch(async () => ({
      ok: false,
      error: await res.text(),
    }));
    if (!res.ok || !payload.ok) {
      throw new Error(payload?.error || payload?.detail || res.statusText);
    }
    if (hint) {
      const legBit = legId ? ` ${legId}` : "";
      hint.textContent = checked ? `Swing trail${legBit} on` : `Swing trail${legBit} off`;
    }
    await refreshScalperPositionsFast();
    syncScalpChartManualTrailUI();
  } catch (e) {
    if (hint) hint.textContent = String(e?.message || e);
    syncScalpChartManualTrailUI();
  }
}

function setScalpChartOrderMode(mode) {
  state.scalperChartLevelMode = mode;
  const cancel = $("#scalpChartClearLevelBtn");
  if (cancel) cancel.hidden = false;
  const hint = $("#scalpChartLevelHint");
  const labels = {
    entry: "Click chart at SPY limit entry...",
    order_sl: "Click chart at SPY stop-loss for pending limit...",
    order_tp: "Click chart at SPY take-profit for pending limit...",
  };
  if (hint) hint.textContent = labels[mode] || "Click chart...";
}

function setScalpChartOrderPlanLevel(mode, price) {
  const p = Number(price);
  if (!Number.isFinite(p)) return;
  if (!state.scalperChartOrderPlan) {
    state.scalperChartOrderPlan = { entry: null, sl: null, tp: null };
  }
  if (mode === "entry") state.scalperChartOrderPlan.entry = p;
  if (mode === "order_sl") state.scalperChartOrderPlan.sl = p;
  if (mode === "order_tp") state.scalperChartOrderPlan.tp = p;
  const hint = $("#scalpChartLevelHint");
  if (hint) {
    const label = mode === "entry" ? "Entry" : mode === "order_sl" ? "SL" : "TP";
    hint.textContent = `${label} plan -> SPY ${fmt.num(p)}. Set all three, then Place limit.`;
  }
  state.scalperChartLevelMode = null;
  syncScalpChartOrderLines();
}

function scalpChartOrderPlanValidation() {
  const plan = state.scalperChartOrderPlan || {};
  const entry = Number(plan.entry);
  const sl = Number(plan.sl);
  const tp = Number(plan.tp);
  if (![entry, sl, tp].every(Number.isFinite)) {
    return { ok: false, error: "set Entry, SL, and TP on the chart first" };
  }
  const side = $("#scalpManualSide")?.value || "C";
  if (side === "C" && !(sl < entry && entry < tp)) {
    return { ok: false, error: "Call limit needs SL below entry and TP above entry" };
  }
  if (side === "P" && !(tp < entry && entry < sl)) {
    return { ok: false, error: "Put limit needs TP below entry and SL above entry" };
  }
  return { ok: true, entry, sl, tp, side };
}

function scalpPlanSide(value = null) {
  const raw = value == null ? $("#scalpManualSide")?.value : value;
  const upper = String(raw || "C").toUpperCase();
  return upper === "P" || upper === "PUT" || upper === "SHORT" ? "P" : "C";
}

function scalpPlanRiskRewardParts(entry, sl, tp, side = null) {
  const e = Number(entry);
  const s = Number(sl);
  const t = Number(tp);
  const isPut = scalpPlanSide(side) === "P";
  const riskPts = Number.isFinite(e) && Number.isFinite(s)
    ? (isPut ? s - e : e - s)
    : NaN;
  const rewardPts = Number.isFinite(e) && Number.isFinite(t)
    ? (isPut ? e - t : t - e)
    : NaN;
  const riskOk = Number.isFinite(riskPts) && riskPts > 0;
  const rewardOk = Number.isFinite(rewardPts) && rewardPts > 0;
  return {
    side: isPut ? "P" : "C",
    riskPts,
    rewardPts,
    riskOk,
    rewardOk,
    rrStr: riskOk && rewardOk ? `1:${(rewardPts / riskPts).toFixed(2)}` : "",
  };
}

function scalpPlanLineRiskRewardBit(kind, rr) {
  if (!rr) return "";
  const parts = [];
  if ((kind === "entry" || kind === "sl") && rr.riskOk) {
    parts.push(`risk ${fmt.num(rr.riskPts)} SPY`);
  }
  if ((kind === "entry" || kind === "tp") && rr.rewardOk) {
    parts.push(`reward ${fmt.num(rr.rewardPts)} SPY`);
  }
  if (rr.rrStr) parts.push(`R:R ${rr.rrStr}`);
  return parts.length ? ` | ${parts.join(" | ")}` : "";
}

function clearScalpChartOrderPlan() {
  state.scalperChartLevelMode = null;
  state.scalperChartOrderPlan = { entry: null, sl: null, tp: null };
  syncScalpChartOrderLines();
  const hint = $("#scalpChartLevelHint");
  if (hint) hint.textContent = "Limit plan cleared";
}

async function placeScalpChartLimitOrder() {
  if (state.scalperManualOrderBusy) return;
  const v = scalpChartOrderPlanValidation();
  if (!v.ok) {
    renderScalperManualOrderStatus(v.error, "err");
    return;
  }
  state.scalperManualOrderBusy = true;
  renderScalperManualOrderStatus("Placing limit trigger...");
  try {
    const strike = scalpManualStrikeOverride();
    const res = await fetch("/api/scalper/manual-order", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        action: "BUY",
        order_type: "LIMIT",
        side: v.side,
        quantity: scalpManualQuantity(),
        trail_sl: Boolean($("#scalpManualTrailSwings")?.checked),
        entry_underlying_price: v.entry,
        underlying_stop: v.sl,
        underlying_target1: v.tp,
        ...(strike != null ? { strike_override: strike } : {}),
      }),
    });
    const payload = await res.json().catch(async () => ({
      ok: false,
      error: await res.text(),
    }));
    if (!res.ok || !payload.ok) {
      throw new Error(payload?.error || payload?.detail || res.statusText);
    }
    const o = payload.order || {};
    renderScalperManualOrderStatus(`Limit armed ${o.direction || ""} @ SPY ${fmt.num(o.entry_underlying_price)}`, "ok");
    clearScalpChartOrderPlan();
    await refreshScalperMonitor();
    await refreshScalperLiveChart();
  } catch (e) {
    renderScalperManualOrderStatus(e?.message || String(e), "err");
  } finally {
    state.scalperManualOrderBusy = false;
  }
}

async function cancelScalpChartLimitOrders() {
  renderScalperManualOrderStatus("Cancelling limits...");
  try {
    const res = await fetch("/api/scalper/manual-order", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "CANCEL_LIMIT" }),
    });
    const payload = await res.json().catch(async () => ({
      ok: false,
      error: await res.text(),
    }));
    if (!res.ok || !payload.ok) {
      throw new Error(payload?.error || payload?.detail || res.statusText);
    }
    const n = (payload.cancelled || []).length;
    renderScalperManualOrderStatus(`Cancelled ${n} pending limit${n === 1 ? "" : "s"}`, "ok");
    state.scalperPendingLimitOrders = payload.remaining || [];
    syncScalpChartOrderLines();
    await refreshScalperLiveChart();
  } catch (e) {
    renderScalperManualOrderStatus(e?.message || String(e), "err");
  }
}

function clearScalpChartLevelMode() {
  state.scalperChartLevelMode = null;
  const cancel = $("#scalpChartClearLevelBtn");
  if (cancel) cancel.hidden = true;
  const hint = $("#scalpChartLevelHint");
  if (hint && /Click chart|^Saving/i.test(hint.textContent)) hint.textContent = "";
}

async function sendScalpChartLevels(positionId, mode, price) {
  const body = { position_id: positionId };
  const legId = selectedScalpChartLegId();
  if (legId) body.leg_id = legId;
  if (mode === "sl") body.underlying_stop = price;
  else body.underlying_target1 = price;
  const hint = $("#scalpChartLevelHint");
  if (hint) hint.textContent = "Saving…";
  try {
    const res = await fetch("/api/scalper/position-levels", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const payload = await res.json().catch(async () => ({
      ok: false,
      error: await res.text(),
    }));
    if (!res.ok || !payload.ok) {
      throw new Error(payload?.error || payload?.detail || res.statusText);
    }
    clearScalpChartLevelMode();
    const legBit = legId ? ` ${legId}` : "";
    if (hint) hint.textContent = `${mode === "sl" ? "SL" : "TP"}${legBit} → SPY ${fmt.num(price)}`;
    await refreshScalperPositionsFast();
    await refreshScalperLiveChart();
  } catch (e) {
    if (hint) hint.textContent = String(e?.message || e);
  }
}

function syncScalpChartOrderLines() {
  if (!initScalperLiveChart()) return;
  const candle = state.scalperChartSeries?.candle;
  if (!candle) return;
  if (!state.scalperChartOrderHandles) state.scalperChartOrderHandles = {};
  const handles = state.scalperChartOrderHandles;
  const keep = new Set();

  const upsert = (key, price, opts) => {
    const p = Number(price);
    if (!Number.isFinite(p)) return;
    keep.add(key);
    const full = {
      price: p,
      color: opts.color,
      lineWidth: opts.lineWidth ?? 2,
      lineStyle: opts.lineStyle ?? LightweightCharts.LineStyle.Dashed,
      axisLabelVisible: true,
      title: opts.title,
    };
    if (!handles[key]) handles[key] = candle.createPriceLine(full);
    else handles[key].applyOptions(full);
  };

  const plan = state.scalperChartOrderPlan || {};
  const planSide = scalpPlanSide();
  const planLabel = planSide === "P" ? "PUT" : "CALL";
  const planRr = scalpPlanRiskRewardParts(plan.entry, plan.sl, plan.tp, planSide);
  upsert("plan:entry", plan.entry, {
    color: "rgba(56,189,248,0.95)",
    lineStyle: LightweightCharts.LineStyle.Solid,
    title: `Plan entry ${planLabel}${scalpPlanLineRiskRewardBit("entry", planRr)}`,
  });
  upsert("plan:sl", plan.sl, {
    color: "rgba(248,113,113,0.9)",
    lineStyle: LightweightCharts.LineStyle.Dashed,
    title: `Plan SL ${planLabel}${scalpPlanLineRiskRewardBit("sl", planRr)}`,
  });
  upsert("plan:tp", plan.tp, {
    color: "rgba(52,211,153,0.9)",
    lineStyle: LightweightCharts.LineStyle.Dotted,
    title: `Plan TP ${planLabel}${scalpPlanLineRiskRewardBit("tp", planRr)}`,
  });

  (state.scalperPendingLimitOrders || []).forEach((o) => {
    const id = String(o.id || "");
    if (!id) return;
    const strike = Number(o.strike_override);
    const strikeBit = Number.isFinite(strike) ? `${scalpStrikeText(strike)}` : "";
    const label = `${strikeBit}${o.right || ""} ${o.direction || ""}`.trim();
    const pendingRr = scalpPlanRiskRewardParts(
      o.entry_underlying_price,
      o.underlying_stop,
      o.underlying_target1,
      o.right,
    );
    upsert(`pending:${id}:entry`, o.entry_underlying_price, {
      color: "rgba(14,165,233,0.95)",
      lineStyle: LightweightCharts.LineStyle.Solid,
      title: `Limit ${label}${scalpPlanLineRiskRewardBit("entry", pendingRr)}`,
    });
    upsert(`pending:${id}:sl`, o.underlying_stop, {
      color: "rgba(239,68,68,0.9)",
      lineStyle: LightweightCharts.LineStyle.Dashed,
      title: `Limit SL ${label}${scalpPlanLineRiskRewardBit("sl", pendingRr)}`,
      lineWidth: 1,
    });
    upsert(`pending:${id}:tp`, o.underlying_target1, {
      color: "rgba(34,197,94,0.9)",
      lineStyle: LightweightCharts.LineStyle.Dotted,
      title: `Limit TP ${label}${scalpPlanLineRiskRewardBit("tp", pendingRr)}`,
      lineWidth: 1,
    });
  });

  Object.keys(handles).forEach((key) => {
    if (!keep.has(key)) {
      try { candle.removePriceLine(handles[key]); } catch (_) {}
      delete handles[key];
    }
  });
}

function syncScalpChartTpSlLines(open) {
  if (!initScalperLiveChart()) return;
  const candle = state.scalperChartSeries?.candle;
  if (!candle) return;
  if (!state.scalperChartTpSlHandles) state.scalperChartTpSlHandles = {};
  const handles = state.scalperChartTpSlHandles;
  const keep = new Set();
  (open || []).forEach((p) => {
    const id = scalpPositionId(p);
    if (!id) return;
    keep.add(id);
    scalpOpenLegs(p).forEach((leg, legIdx) => {
      keep.add(`${id}:leg:${leg.id || legIdx}`);
    });
  });
  Object.keys(handles).forEach((id) => {
    if (!keep.has(id)) {
      const h = handles[id];
      try { if (h.sl) candle.removePriceLine(h.sl); } catch (_) {}
      try { if (h.tp) candle.removePriceLine(h.tp); } catch (_) {}
      try { if (h.entry) candle.removePriceLine(h.entry); } catch (_) {}
      delete handles[id];
    }
  });
  (open || []).forEach((p, idx) => {
    const id = scalpPositionId(p);
    if (!id) return;
    const pair = idx % 2;
    const slCol = pair ? "rgba(251,113,133,0.95)" : "rgba(239,68,68,0.95)";
    const tpCol = pair ? "rgba(52,211,153,0.95)" : "rgba(34,197,94,0.95)";
    const entryCol = pair ? "rgba(56, 189, 248, 0.95)" : "rgba(14, 165, 233, 0.95)";
    const legsForLines = scalpOpenLegs(p);
    const stop = Number(legsForLines.length ? NaN : p.underlying_stop);
    const tp = Number(legsForLines.length ? NaN : p.underlying_target1);
    const entryPx = Number(p.underlying_at_entry);
    const lab = scalpContract(p);
    const estSl = scalpEstOptionPnlAtUnderlying(p, stop);
    const estTp = scalpEstOptionPnlAtUnderlying(p, tp);
    const rr = scalpRiskRewardParts(p);
    const rrLabelSuffix = rr.rrStr ? ` | R:R ${rr.rrStr}` : "";
    const slTitle = `SL ${lab}${Number.isFinite(stop) ? scalpLineRiskRewardBit("sl", estSl, rr.riskPts) : ""}${rrLabelSuffix}`;
    const tpTitle = `TP ${lab}${Number.isFinite(tp) ? scalpLineRiskRewardBit("tp", estTp, rr.rewardPts) : ""}${rrLabelSuffix}`;
    const entryTitle = Number.isFinite(entryPx)
      ? `Entry ${lab} @ ${fmt.num(entryPx)}`
      : `Entry ${lab}`;
    if (!handles[id]) handles[id] = {};
    const h = handles[id];
    if (Number.isFinite(entryPx)) {
      if (!h.entry) {
        h.entry = candle.createPriceLine({
          price: entryPx,
          color: entryCol,
          lineWidth: 2,
          lineStyle: LightweightCharts.LineStyle.Solid,
          axisLabelVisible: true,
          title: entryTitle,
        });
      } else {
        h.entry.applyOptions({
          price: entryPx,
          title: entryTitle,
          color: entryCol,
        });
      }
    } else if (h.entry) {
      try { candle.removePriceLine(h.entry); } catch (_) {}
      h.entry = null;
    }
    if (Number.isFinite(stop)) {
      if (!h.sl) {
        h.sl = candle.createPriceLine({
          price: stop,
          color: slCol,
          lineWidth: 2,
          lineStyle: LightweightCharts.LineStyle.Dashed,
          axisLabelVisible: true,
          title: slTitle,
        });
      } else {
        h.sl.applyOptions({ price: stop, title: slTitle, color: slCol });
      }
    } else if (h.sl) {
      try { candle.removePriceLine(h.sl); } catch (_) {}
      h.sl = null;
    }
    if (Number.isFinite(tp)) {
      if (!h.tp) {
        h.tp = candle.createPriceLine({
          price: tp,
          color: tpCol,
          lineWidth: 2,
          lineStyle: LightweightCharts.LineStyle.Dotted,
          axisLabelVisible: true,
          title: tpTitle,
        });
      } else {
        h.tp.applyOptions({ price: tp, title: tpTitle, color: tpCol });
      }
    } else if (h.tp) {
      try { candle.removePriceLine(h.tp); } catch (_) {}
      h.tp = null;
    }
    legsForLines.forEach((leg, legIdx) => {
      const key = `${id}:leg:${leg.id || legIdx}`;
      if (!handles[key]) handles[key] = {};
      const lh = handles[key];
      const legStop = Number(leg.underlying_stop);
      const legTp = Number(leg.underlying_target1);
      const legQty = Number(leg.qty_open ?? 1);
      const legLab = `${lab} ${scalpLegLabel(leg, legIdx)}`;
      const legTrailBit = leg.trail_active
        ? " · trailing"
        : leg.manual_trail_swings
        ? " · trail armed"
        : "";
      const legEstSl = scalpEstOptionPnlAtUnderlying(p, legStop, legQty, leg.realized_pnl_usd);
      const legEstTp = scalpEstOptionPnlAtUnderlying(p, legTp, legQty, leg.realized_pnl_usd);
      const legRr = scalpRiskRewardParts(p, legStop, legTp);
      const legRrLabelSuffix = legRr.rrStr ? ` | R:R ${legRr.rrStr}` : "";
      const legSlTitle = `SL ${legLab}${legTrailBit}${Number.isFinite(legStop) ? scalpLineRiskRewardBit("sl", legEstSl, legRr.riskPts) : ""}${legRrLabelSuffix}`;
      const legTpTitle = `TP ${legLab}${legTrailBit}${Number.isFinite(legTp) ? scalpLineRiskRewardBit("tp", legEstTp, legRr.rewardPts) : ""}${legRrLabelSuffix}`;
      if (Number.isFinite(legStop)) {
        if (!lh.sl) {
          lh.sl = candle.createPriceLine({
            price: legStop,
            color: slCol,
            lineWidth: 1,
            lineStyle: LightweightCharts.LineStyle.Dashed,
            axisLabelVisible: true,
            title: legSlTitle,
          });
        } else {
          lh.sl.applyOptions({ price: legStop, title: legSlTitle, color: slCol });
        }
      } else if (lh.sl) {
        try { candle.removePriceLine(lh.sl); } catch (_) {}
        lh.sl = null;
      }
      if (Number.isFinite(legTp)) {
        if (!lh.tp) {
          lh.tp = candle.createPriceLine({
            price: legTp,
            color: tpCol,
            lineWidth: 1,
            lineStyle: LightweightCharts.LineStyle.Dotted,
            axisLabelVisible: true,
            title: legTpTitle,
          });
        } else {
          lh.tp.applyOptions({ price: legTp, title: legTpTitle, color: tpCol });
        }
      } else if (lh.tp) {
        try { candle.removePriceLine(lh.tp); } catch (_) {}
        lh.tp = null;
      }
    });
  });
}

function syncScalpChartFibLines(fib) {
  if (!initScalperLiveChart()) return;
  const candle = state.scalperChartSeries?.candle;
  if (!candle) return;
  if (!state.scalperChartFibHandles) state.scalperChartFibHandles = {};
  const handles = state.scalperChartFibHandles;

  const clearAll = () => {
    Object.keys(handles).forEach((key) => {
      try { candle.removePriceLine(handles[key]); } catch (_) {}
      delete handles[key];
    });
  };

  if (!fib?.enabled) {
    clearAll();
    return;
  }

  const groups = Array.isArray(fib.groups)
    ? fib.groups
    : (fib.ready && Array.isArray(fib.levels) ? [fib] : []);
  const drawableGroups = groups.filter((group) => (
    group?.ready && Array.isArray(group.levels) && group.levels.length
  ));
  if (!drawableGroups.length) {
    clearAll();
    return;
  }

  const keep = new Set();
  const anchorColor = "rgba(226,232,240,0.58)";

  drawableGroups.forEach((group) => {
    const source = String(group.source_timeframe || fib.source_timeframe || "15m");
    const role = String(group.role || (source === "15m" ? "context" : "primary"));
    const isPrimary = role === "primary";
    const swing = group.swing || {};
    const direction = String(swing.direction || "").toLowerCase();
    const fibStatus = String(group.fib_status || "ACTIVE").toUpperCase();
    const isContext = role === "context" || group.style === "context";
    const macroDg = Boolean(group.macro_downgraded);
    let mainColor = isContext
      ? "rgba(148,163,184,0.52)"
      : direction === "down"
        ? "rgba(248,113,113,0.82)"
        : "rgba(250,204,21,0.86)";
    if (!isPrimary) {
      mainColor = isContext
        ? "rgba(148,163,184,0.42)"
        : direction === "down"
          ? "rgba(248,113,113,0.62)"
          : "rgba(250,204,21,0.62)";
    }
    if (fibStatus === "STALE") {
      mainColor = isContext || !isPrimary
        ? "rgba(148,163,184,0.22)"
        : direction === "down"
          ? "rgba(248,113,113,0.45)"
          : "rgba(250,204,21,0.48)";
    } else if (fibStatus === "WAITING_FOR_CONFIRMATION") {
      mainColor = isContext || !isPrimary
        ? "rgba(148,163,184,0.30)"
        : direction === "down"
          ? "rgba(248,113,113,0.55)"
          : "rgba(250,204,21,0.55)";
    }
    if (macroDg && fibStatus === "ACTIVE") {
      mainColor = "rgba(148,163,184,0.46)";
    }

    group.levels.forEach((level) => {
      const price = Number(level.price);
      const pct = Number(level.pct);
      if (!Number.isFinite(price) || !Number.isFinite(pct)) return;
      const key = `${role}:${source}:${pct}:${fibStatus}`;
      keep.add(key);
      const isAnchor = Math.abs(pct) < 1e-9 || Math.abs(pct - 100) < 1e-9;
      const shortStatus = fibStatus === "WAITING_FOR_CONFIRMATION" ? "WAIT" : fibStatus.slice(0, 4);
      const title = `${isContext ? "Ctx" : "Fib"} ${source} ${shortStatus} ${level.label || `${pct}%`}`;
      let lineWidth = isAnchor ? 1 : 2;
      let lineStyle = LightweightCharts.LineStyle.Dashed;
      if (isPrimary && fibStatus === "ACTIVE" && !isAnchor && !isContext) {
        lineStyle = LightweightCharts.LineStyle.Solid;
        lineWidth = 2;
      } else if (!isPrimary && fibStatus === "ACTIVE" && !isAnchor) {
        lineStyle = LightweightCharts.LineStyle.Dashed;
        lineWidth = 1;
      } else if (isAnchor || isContext) {
        lineWidth = 1;
        lineStyle = LightweightCharts.LineStyle.Dotted;
      }
      if (fibStatus === "STALE") {
        lineStyle = LightweightCharts.LineStyle.Dashed;
        lineWidth = Math.min(lineWidth, 1);
      }
      if (fibStatus === "WAITING_FOR_CONFIRMATION") {
        lineStyle = LightweightCharts.LineStyle.Dotted;
        lineWidth = 1;
      }
      const opts = {
        price,
        color: isAnchor ? anchorColor : mainColor,
        lineWidth,
        lineStyle,
        axisLabelVisible: true,
        title,
      };
      if (!handles[key]) {
        handles[key] = candle.createPriceLine(opts);
      } else {
        handles[key].applyOptions(opts);
      }
    });
  });

  Object.keys(handles).forEach((key) => {
    if (!keep.has(key)) {
      try { candle.removePriceLine(handles[key]); } catch (_) {}
      delete handles[key];
    }
  });
}

function clearScalpVolumeProfile() {
  const canvas = $("#scalpVolumeProfileOverlay");
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.clearRect(0, 0, canvas.width || 0, canvas.height || 0);
}

function scalpVolumeProfileMetaText(profile) {
  if (!profile?.enabled) return "";
  if (!profile.ready) return " | VP building";
  const poc = profile.poc == null ? "-" : fmt.num(profile.poc);
  const val = profile.val == null ? "-" : fmt.num(profile.val);
  const vah = profile.vah == null ? "-" : fmt.num(profile.vah);
  const src = profile.source ? ` ${String(profile.source).slice(0, 12)}` : "";
  return ` | VP POC ${poc} VA ${val}-${vah}${src}`;
}

function drawScalpVolumeProfile(profile) {
  const canvas = $("#scalpVolumeProfileOverlay");
  const plot = canvas?.parentElement;
  const candle = state.scalperChartSeries?.candle;
  if (!canvas || !plot || !candle) return;

  const cssW = Math.max(0, Math.floor(plot.clientWidth || 0));
  const cssH = Math.max(0, Math.floor(plot.clientHeight || 0));
  const dpr = Math.max(window.devicePixelRatio || 1, 1);
  if (canvas.width !== Math.floor(cssW * dpr) || canvas.height !== Math.floor(cssH * dpr)) {
    canvas.width = Math.floor(cssW * dpr);
    canvas.height = Math.floor(cssH * dpr);
    canvas.style.width = `${cssW}px`;
    canvas.style.height = `${cssH}px`;
  }

  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cssW, cssH);
  if (!profile?.enabled || !profile.ready || !Array.isArray(profile.bins) || !profile.bins.length) {
    return;
  }

  const bins = profile.bins
    .map((b) => ({
      price: Number(b.price),
      volume: Number(b.volume || 0),
      pct: Math.max(0, Math.min(1, Number(b.pct || 0))),
    }))
    .filter((b) => Number.isFinite(b.price) && Number.isFinite(b.volume) && b.volume > 0)
    .sort((a, b) => a.price - b.price);
  if (!bins.length) return;

  const leftPad = 12;
  const maxWidth = Math.min(145, Math.max(58, cssW * 0.20));
  const xBase = leftPad;
  const binSize = Math.max(Number(profile.bin_size || 0.05), 0.01);
  const poc = Number(profile.poc);
  const val = Number(profile.val);
  const vah = Number(profile.vah);
  const valueAreaLo = Math.min(val, vah);
  const valueAreaHi = Math.max(val, vah);

  const priceToY = (price) => {
    const y = candle.priceToCoordinate(price);
    const n = Number(y);
    return Number.isFinite(n) ? n : null;
  };
  const lineForPrice = (price, color, label) => {
    const y = priceToY(price);
    if (y == null || y < 0 || y > cssH) return;
    ctx.save();
    ctx.strokeStyle = color;
    ctx.lineWidth = 1;
    ctx.setLineDash(label === "POC" ? [] : [4, 4]);
    ctx.beginPath();
    ctx.moveTo(xBase, y);
    ctx.lineTo(Math.min(cssW - 92, xBase + maxWidth + 22), y);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = color;
    ctx.font = "10px JetBrains Mono, ui-monospace, monospace";
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.fillText(label, Math.min(cssW - 118, xBase + maxWidth + 28), y);
    ctx.restore();
  };

  bins.forEach((bin) => {
    const y = priceToY(bin.price);
    if (y == null || y < -12 || y > cssH + 12) return;
    const y2 = priceToY(bin.price + binSize);
    const h = Math.max(2, Math.min(10, Math.abs((y2 ?? y - 4) - y) * 0.88 || 4));
    const width = Math.max(1, bin.pct * maxWidth);
    const inValueArea = Number.isFinite(valueAreaLo)
      && Number.isFinite(valueAreaHi)
      && bin.price >= valueAreaLo
      && bin.price <= valueAreaHi;
    const isPoc = Number.isFinite(poc) && Math.abs(bin.price - poc) <= binSize / 2;
    ctx.fillStyle = isPoc
      ? "rgba(250,204,21,0.52)"
      : inValueArea
        ? "rgba(56,189,248,0.24)"
        : "rgba(148,163,184,0.16)";
    ctx.fillRect(xBase, y - h / 2, width, h);
  });

  if (Number.isFinite(val)) lineForPrice(val, "rgba(56,189,248,0.55)", "VAL");
  if (Number.isFinite(vah)) lineForPrice(vah, "rgba(56,189,248,0.55)", "VAH");
  if (Number.isFinite(poc)) lineForPrice(poc, "rgba(250,204,21,0.82)", "POC");
}

function scalpFibMetaText(fib) {
  if (!fib?.enabled) return "";
  const groups = Array.isArray(fib.groups)
    ? fib.groups
    : (fib.ready && Array.isArray(fib.levels) ? [fib] : []);
  const parts = groups.map((group) => {
    const source = String(group?.source_timeframe || "15m");
    const role = group?.role === "context" ? "ctx" : "fib";
    const st = String(group?.fib_status || (group?.ready ? "ACTIVE" : "BUILDING"));
    const dbg = group?.fib_debug || {};
    const pc = dbg.pending_confirm_bars ? ` ${dbg.pending_confirm_bars}` : "";
    if (group?.ready) {
      const swing = group.swing || {};
      const dg = group.macro_downgraded ? " macro" : "";
      const nr = dbg.not_replaced_reason
        ? ` ${String(dbg.not_replaced_reason).slice(0, 32)}`
        : "";
      return `${role} ${source} ${st}${dg}${pc} ${String(swing.direction || "-")} ${fmt.num(swing.size_points)}pts${nr}`;
    }
    const reason = group?.reason || dbg.attempt_reason || "building";
    return `${role} ${source} ${st}${pc} ${String(reason).slice(0, 38)}`;
  }).filter(Boolean);
  if (parts.length) return ` | ${parts.join(" | ")}`;
  return ` | Fib ${String(fib.reason || "building").slice(0, 48)}`;
}

function scalpChartTime(iso) {
  const t = new Date(iso).getTime();
  return Number.isFinite(t) ? Math.floor(t / 1000) : null;
}

/** Bar end clock minute in America/New_York (for 1m bars). */
const SCALP_RTH_OPEN_MIN = 9 * 60 + 30;
const SCALP_RTH_CLOSE_MIN = 16 * 60;

function scalpBarEtMinutes(tsIso) {
  if (!tsIso) return null;
  const d = new Date(tsIso);
  if (Number.isNaN(d.getTime())) return null;
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York",
    hour: "numeric",
    minute: "numeric",
    hour12: false,
  }).formatToParts(d);
  const hi = parts.find((p) => p.type === "hour");
  const mi = parts.find((p) => p.type === "minute");
  if (!hi || !mi) return null;
  return parseInt(hi.value, 10) * 60 + parseInt(mi.value, 10);
}

/** Matches scalper feed: RTH_OPEN < bar_end <= RTH_CLOSE (ET). */
function scalpBarIsRthEt(tsIso) {
  const m = scalpBarEtMinutes(tsIso);
  if (m == null) return false;
  return m > SCALP_RTH_OPEN_MIN && m <= SCALP_RTH_CLOSE_MIN;
}

function scalpStrategyLabel(strategy) {
  const labels = {
    impulse_pullback: "Impulse",
    big_candle: "Big candle",
    breakout_retest: "Breakout",
    vwap_reclaim: "VWAP reclaim",
    vwap_gain: "VWAP gain",
    vwap_loss: "VWAP loss",
    vwap_band_reversal: "VWAP bands",
    vwap_trend_continuation: "VWAP/EMA trend",
    vwap_trend_start: "VWAP/EMA start",
  };
  return labels[strategy] || String(strategy || "Signal").replaceAll("_", " ");
}

function normalizeScalpChartBars(rawBars) {
  const byTime = new Map();
  (rawBars || []).forEach((b) => {
    const time = scalpChartTime(b.ts);
    if (time == null) return;
    const open = Number(b.open);
    const high = Number(b.high);
    const low = Number(b.low);
    const close = Number(b.close);
    if (![open, high, low, close].every(Number.isFinite)) return;
    byTime.set(time, {
      time,
      session: String(b.ts || "").slice(0, 10),
      tsIso: String(b.ts || ""),
      open,
      high,
      low,
      close,
      volume: Number(b.volume || 0),
    });
  });
  return Array.from(byTime.values()).sort((a, b) => a.time - b.time);
}

function computeScalpChartIndicators(bars) {
  let session = null;
  let volAll = 0, pvAll = 0;
  let pvRth = 0, volRth = 0, p2Rth = 0;
  let lastRthVwap = null;
  const trWindow = [];
  const adxTrWindow = [];
  const plusDmWindow = [];
  const minusDmWindow = [];
  const dxWindow = [];
  let lastClose = null;
  let lastHigh = null;
  let lastLow = null;
  let ema9 = null, ema21 = null;
  const seed9 = [], seed21 = [];
  const alpha9 = 2 / (9 + 1);
  const alpha21 = 2 / (21 + 1);

  return bars.map((b) => {
    if (b.session !== session) {
      session = b.session;
      volAll = 0; pvAll = 0;
      pvRth = 0; volRth = 0; p2Rth = 0;
      lastRthVwap = null;
      trWindow.length = 0;
      adxTrWindow.length = 0;
      plusDmWindow.length = 0;
      minusDmWindow.length = 0;
      dxWindow.length = 0;
      lastClose = null;
      lastHigh = null;
      lastLow = null;
      ema9 = null; ema21 = null;
      seed9.length = 0; seed21.length = 0;
    }

    const source = (b.high + b.low + b.close) / 3;
    const weight = b.volume > 0 ? b.volume : 1;
    volAll += weight;
    pvAll += source * weight;
    const vwapSession = pvAll / Math.max(volAll, 1e-9);

    const isRth = scalpBarIsRthEt(b.tsIso);
    if (isRth) {
      pvRth += source * weight;
      volRth += weight;
      p2Rth += source * source * weight;
      lastRthVwap = pvRth / volRth;
    }
    const vwap = lastRthVwap;

    let stdev = 0;
    if (volRth > 0 && lastRthVwap != null) {
      const variance = Math.max(p2Rth / volRth - lastRthVwap * lastRthVwap, 0);
      stdev = Math.sqrt(variance);
    }
    const upper = lastRthVwap != null ? lastRthVwap + stdev : null;
    const lower = lastRthVwap != null ? lastRthVwap - stdev : null;

    let tr = b.high - b.low;
    if (lastClose != null) {
      tr = Math.max(tr, Math.abs(b.high - lastClose), Math.abs(b.low - lastClose));
    }
    lastClose = b.close;
    if (tr > 0) {
      trWindow.push(tr);
      if (trWindow.length > 14) trWindow.shift();
    }
    const atr = trWindow.length ? trWindow.reduce((a, x) => a + x, 0) / trWindow.length : null;

    let plusDi = null;
    let minusDi = null;
    let adx = null;
    if (lastHigh != null && lastLow != null) {
      const upMove = b.high - lastHigh;
      const downMove = lastLow - b.low;
      const plusDm = upMove > downMove && upMove > 0 ? upMove : 0;
      const minusDm = downMove > upMove && downMove > 0 ? downMove : 0;
      if (tr > 0) {
        adxTrWindow.push(tr);
        plusDmWindow.push(plusDm);
        minusDmWindow.push(minusDm);
        if (adxTrWindow.length > 14) {
          adxTrWindow.shift();
          plusDmWindow.shift();
          minusDmWindow.shift();
        }
      }
      if (adxTrWindow.length >= 14) {
        const trSum = adxTrWindow.reduce((a, x) => a + x, 0);
        const plusSum = plusDmWindow.reduce((a, x) => a + x, 0);
        const minusSum = minusDmWindow.reduce((a, x) => a + x, 0);
        if (trSum > 0) {
          plusDi = 100 * plusSum / trSum;
          minusDi = 100 * minusSum / trSum;
          const diSum = plusDi + minusDi;
          const dx = diSum > 0 ? 100 * Math.abs(plusDi - minusDi) / diSum : 0;
          dxWindow.push(dx);
          if (dxWindow.length > 14) dxWindow.shift();
          if (dxWindow.length >= 14) {
            adx = dxWindow.reduce((a, x) => a + x, 0) / dxWindow.length;
          }
        }
      }
    }
    lastHigh = b.high;
    lastLow = b.low;

    if (ema9 == null) {
      seed9.push(b.close);
      if (seed9.length >= 9) ema9 = seed9.reduce((a, x) => a + x, 0) / seed9.length;
    } else {
      ema9 = alpha9 * b.close + (1 - alpha9) * ema9;
    }
    if (ema21 == null) {
      seed21.push(b.close);
      if (seed21.length >= 21) ema21 = seed21.reduce((a, x) => a + x, 0) / seed21.length;
    } else {
      ema21 = alpha21 * b.close + (1 - alpha21) * ema21;
    }

    return {
      ...b,
      vwap,
      vwap_session: vwapSession,
      upper,
      lower,
      atr,
      adx,
      plus_di: plusDi,
      minus_di: minusDi,
      ema9,
      ema21,
    };
  });
}

function mergeChart1mPressureCfg(payload) {
  const p = payload?.chart_1m_pressure || {};
  const num = (k, def) => {
    if (p[k] == null || p[k] === "") return def;
    const n = Number(p[k]);
    return Number.isFinite(n) ? n : def;
  };
  const bool = (k, def) => (p[k] == null ? def : Boolean(p[k]));
  return {
    vwap_slope_lookback_bars: Math.max(1, Math.trunc(num("vwap_slope_lookback_bars", 6))),
    closes_lookback: Math.max(1, Math.trunc(num("closes_lookback", 5))),
    required_closes: Math.max(1, Math.trunc(num("required_closes", 4))),
    use_atr: bool("use_atr_thresholds", true),
    min_vwap_slope_atr_mult: num("min_vwap_slope_atr_mult", 0.18),
    min_ema_separation_atr_mult: num("min_ema_separation_atr_mult", 0.12),
    min_vwap_slope_points: num("min_vwap_slope_points", 0.03),
    min_ema_separation_points: num("min_ema_separation_points", 0.03),
    hysteresis_confirm_bars: Math.max(1, Math.trunc(num("hysteresis_confirm_bars", 2))),
    hysteresis_bull_entry_score: Math.trunc(num("hysteresis_bull_entry_score", 3)),
    hysteresis_bear_entry_score: Math.trunc(num("hysteresis_bear_entry_score", -3)),
    hysteresis_bull_exit_below_score: Math.trunc(num("hysteresis_bull_exit_below_score", 2)),
    hysteresis_bear_exit_above_score: Math.trunc(num("hysteresis_bear_exit_above_score", -2)),
    freeze_hysteresis_while_forming: bool("freeze_hysteresis_while_forming", true),
  };
}

function scalp1mRawTierLabel(score) {
  if (score >= 4) return "strong bull pressure";
  if (score === 3) return "bull pressure";
  if (score === 2) return "bull lean";
  if (score <= -4) return "strong bear pressure";
  if (score === -3) return "bear pressure";
  if (score === -2) return "bear lean";
  if (score === 1) return "mild bull lean";
  if (score === -1) return "mild bear lean";
  return "neutral / mixed";
}

function scalp1mStickyLabel(mode) {
  if (mode === "bull") return "bull zone";
  if (mode === "bear") return "bear zone";
  return "neutral zone";
}

function computeScalp1mPressureMetrics(bars, payload) {
  const cfg = mergeChart1mPressureCfg(payload);
  const latest = bars.length ? bars[bars.length - 1] : null;
  if (!latest) return { ready: false };
  const lookbackCloses = Math.min(cfg.closes_lookback, bars.length);
  const recent = bars.slice(-lookbackCloses);
  const slopeBack = Math.min(cfg.vwap_slope_lookback_bars, Math.max(0, bars.length - 1));
  const slopeRef = slopeBack > 0 ? bars[bars.length - 1 - slopeBack] : null;
  const slope = slopeRef && latest.vwap != null && slopeRef.vwap != null
    ? latest.vwap - slopeRef.vwap
    : null;
  const atr = latest.atr != null && Number.isFinite(Number(latest.atr)) ? Number(latest.atr) : null;
  let minSlopeEff;
  let minEmaEff;
  if (cfg.use_atr && atr && atr > 0) {
    minSlopeEff = cfg.min_vwap_slope_atr_mult * atr;
    minEmaEff = cfg.min_ema_separation_atr_mult * atr;
  } else {
    minSlopeEff = cfg.min_vwap_slope_points;
    minEmaEff = cfg.min_ema_separation_points;
  }
  const slopeNorm = atr && atr > 0 && slope != null ? slope / atr : null;
  const emaSep = latest.ema9 != null && latest.ema21 != null ? latest.ema9 - latest.ema21 : null;
  const emaNorm = atr && atr > 0 && emaSep != null ? emaSep / atr : null;

  let score = 0;
  if (latest.vwap != null) {
    if (latest.close > latest.vwap) score += 1;
    else if (latest.close < latest.vwap) score -= 1;
  }
  if (slope != null) {
    if (slope >= minSlopeEff) score += 1;
    else if (slope <= -minSlopeEff) score -= 1;
  }
  if (emaSep != null) {
    if (emaSep >= minEmaEff) score += 1;
    else if (emaSep <= -minEmaEff) score -= 1;
  }
  const above = recent.filter((b) => b.vwap != null && b.close > b.vwap).length;
  const below = recent.filter((b) => b.vwap != null && b.close < b.vwap).length;
  if (above >= cfg.required_closes) score += 1;
  if (below >= cfg.required_closes) score -= 1;

  return {
    ready: true,
    cfg,
    latest,
    score,
    slope,
    slopeNorm,
    emaSep,
    emaNorm,
    atr,
    minSlopeEff,
    minEmaEff,
    above,
    below,
    lookbackCloses,
    slopeBack,
  };
}

function computeScalpChartTrend(bars, payload = {}) {
  const macro = payload?.macro_trend || {};
  const macroTrend = String(macro.trend || "NEUTRAL");
  const macroKind = macroTrend === "BULL_TREND"
    ? "bull"
    : macroTrend === "BEAR_TREND"
      ? "bear"
      : "neutral";
  const macroLabel = macroTrend === "BULL_TREND"
    ? "macro bull"
    : macroTrend === "BEAR_TREND"
      ? "macro bear"
      : "macro neutral";
  const macroDebug = macro.debug || {};
  const macroBits = [
    `score ${fmt.num(macro.score)}`,
    `5m ${macro.bars_5m ?? 0}`,
    `15m ${macro.bars_15m ?? 0}`,
  ];
  if (macroDebug.rejection_reason) {
    macroBits.push(String(macroDebug.rejection_reason).slice(0, 32));
  }

  if (!bars.length) {
    return {
      kind: "neutral",
      label: "1m waiting",
      macroKind,
      macroLabel,
      detail: `Need closed 1m bars | ${macroBits.join(" | ")}`,
    };
  }

  const m = computeScalp1mPressureMetrics(bars, payload);
  const latest = m.latest;
  const forming = Boolean(payload?.latest_is_forming);
  const liveText = forming ? "live candle" : "closed candle";

  if (!m.ready || !latest) {
    return {
      kind: "neutral",
      label: "1m —",
      macroKind,
      macroLabel,
      detail: macroBits.join(" | "),
    };
  }

  if (latest.vwap == null || m.slope == null || m.emaSep == null) {
    const bits = [
      `${bars.length} bars`,
      latest.vwap == null ? "VWAP building" : `VWAP ${fmt.num(latest.vwap)}`,
      m.slope == null ? "slope building" : `slope ${fmt.num(m.slope)}`,
      latest.ema9 != null && latest.ema21 != null
        ? `EMA9/21 ${fmt.num(latest.ema9)} / ${fmt.num(latest.ema21)}`
        : "EMA9/21 building",
    ];
    return {
      kind: "neutral",
      label: "1m building",
      macroKind,
      macroLabel,
      detail: `${macroBits.join(" | ")} | ${bits.join(" | ")}`,
    };
  }

  const cfg = m.cfg;
  const rawScore = m.score;
  const freeze = cfg.freeze_hysteresis_while_forming && forming;
  const barKey = latest.time;

  if (!state.scalper1mHyst) {
    state.scalper1mHyst = {
      mode: "neutral",
      bullEntryAccum: 0,
      bearEntryAccum: 0,
      bullWeakAccum: 0,
      bearWeakAccum: 0,
      lastProcessedBarKey: null,
    };
  }
  const h = state.scalper1mHyst;

  if (!freeze && !forming && barKey != null && barKey !== h.lastProcessedBarKey) {
    h.lastProcessedBarKey = barKey;
    const n = cfg.hysteresis_confirm_bars;
    const bullIn = cfg.hysteresis_bull_entry_score;
    const bearIn = cfg.hysteresis_bear_entry_score;
    const bullExit = cfg.hysteresis_bull_exit_below_score;
    const bearExit = cfg.hysteresis_bear_exit_above_score;
    const raw = rawScore;

    if (h.mode === "neutral") {
      if (raw >= bullIn) h.bullEntryAccum += 1;
      else h.bullEntryAccum = 0;
      if (raw <= bearIn) h.bearEntryAccum += 1;
      else h.bearEntryAccum = 0;
      if (h.bullEntryAccum >= n) {
        h.mode = "bull";
        h.bullEntryAccum = 0;
        h.bearEntryAccum = 0;
      } else if (h.bearEntryAccum >= n) {
        h.mode = "bear";
        h.bullEntryAccum = 0;
        h.bearEntryAccum = 0;
      }
    } else if (h.mode === "bull") {
      if (raw < bullExit) h.bullWeakAccum += 1;
      else h.bullWeakAccum = 0;
      if (h.bullWeakAccum >= n) {
        h.mode = "neutral";
        h.bullWeakAccum = 0;
        h.bullEntryAccum = 0;
        h.bearEntryAccum = 0;
      }
    } else if (h.mode === "bear") {
      if (raw > bearExit) h.bearWeakAccum += 1;
      else h.bearWeakAccum = 0;
      if (h.bearWeakAccum >= n) {
        h.mode = "neutral";
        h.bearWeakAccum = 0;
        h.bullEntryAccum = 0;
        h.bearEntryAccum = 0;
      }
    }
  }

  const pillKind = h.mode === "bull" ? "bull" : h.mode === "bear" ? "bear" : "neutral";
  const scoreSigned = rawScore >= 0 ? `+${rawScore}` : String(rawScore);
  const label = `1m ${scalp1mStickyLabel(h.mode)} · ${scalp1mRawTierLabel(rawScore)} (${scoreSigned})`;
  const thrNote = m.atr && m.atr > 0 && cfg.use_atr ? "ATR-norm thresholds" : "fixed pt thresholds";
  const detail = `${macroBits.join(" | ")} | sticky ${scalp1mStickyLabel(h.mode)} | instant ${scalp1mRawTierLabel(rawScore)} (score ${scoreSigned}) | ${thrNote} | VWAP Δ ${fmt.num(m.slope)}${m.slopeNorm != null ? ` (${fmt.num(m.slopeNorm)}×ATR)` : ""} vs ±${fmt.num(m.minSlopeEff)} | EMA sep ${fmt.num(m.emaSep)}${m.emaNorm != null ? ` (${fmt.num(m.emaNorm)}×ATR)` : ""} vs ±${fmt.num(m.minEmaEff)} | closes ${m.above}/${m.lookbackCloses}↑ ${m.below}/${m.lookbackCloses}↓ (need ${cfg.required_closes}) | ${liveText}`;

  return {
    kind: pillKind,
    label,
    macroKind,
    macroLabel,
    detail,
    pressureMode: h.mode,
    rawScore,
    rawTier: scalp1mRawTierLabel(rawScore),
  };
}

function renderScalpChartTrend(bars, payload = {}) {
  const host = $("#scalpChartTrend");
  if (!host) return;
  const trend = computeScalpChartTrend(bars, payload);
  host.innerHTML = `
    <span class="scalp-chart-trend-label">Macro trend</span>
    <span class="scalp-chart-trend-pill ${trend.macroKind}">${escapeHtml(trend.macroLabel)}</span>
    <span class="scalp-chart-trend-label">1m pressure</span>
    <span class="scalp-chart-trend-pill ${trend.kind}">${escapeHtml(trend.label)}</span>
    <span class="scalp-chart-trend-detail">${escapeHtml(trend.detail)}</span>
  `;
}

function scalpReasonKind(ok, warn = false) {
  if (ok == null) return "warn";
  if (warn) return "warn";
  return ok ? "ok" : "bad";
}

function scalpReasonPillForTrend(trend) {
  const t = String(trend || "NEUTRAL");
  if (t === "BULL_TREND") return scalpPill("BULL", "on");
  if (t === "BEAR_TREND") return scalpPill("BEAR", "err");
  return scalpPill("NEUTRAL", "off");
}

function scalpReasonRow(label, value, kind = "") {
  const cls = kind ? `v ${kind}` : "v";
  return `<span class="k">${escapeHtml(label)}</span><span class="${cls}">${value}</span>`;
}

function scalpReasonNum(v, d = 2) {
  return v == null || Number.isNaN(Number(v)) ? "-" : fmt.num(Number(v), d);
}

function scalpReasonSide(value, ref, bullText = "above", bearText = "below") {
  if (value == null || ref == null || Number.isNaN(Number(value)) || Number.isNaN(Number(ref))) {
    return { text: "-", side: "none" };
  }
  const v = Number(value);
  const r = Number(ref);
  if (v > r) return { text: `${bullText} by ${fmt.num(v - r)}`, side: "bull" };
  if (v < r) return { text: `${bearText} by ${fmt.num(r - v)}`, side: "bear" };
  return { text: "at level", side: "none" };
}

function scalpMacroEmaStack(debug, minSep) {
  const e9 = Number(debug.ema9_5m);
  const e21 = Number(debug.ema21_5m);
  const e50 = Number(debug.ema50_5m);
  if (![e9, e21, e50].every(Number.isFinite)) {
    return { text: "building", side: "none" };
  }
  const sep = Number.isFinite(Number(minSep)) ? Number(minSep) : 0;
  if (e9 > e21 + sep && e21 > e50 + sep) {
    return { text: `bull stack ${fmt.num(e9)} > ${fmt.num(e21)} > ${fmt.num(e50)}`, side: "bull" };
  }
  if (e9 < e21 - sep && e21 < e50 - sep) {
    return { text: `bear stack ${fmt.num(e9)} < ${fmt.num(e21)} < ${fmt.num(e50)}`, side: "bear" };
  }
  return { text: `mixed ${fmt.num(e9)} / ${fmt.num(e21)} / ${fmt.num(e50)}`, side: "none" };
}

function scalpFavorsTrend(side, macroTrend) {
  if (macroTrend === "BULL_TREND") return side === "bull";
  if (macroTrend === "BEAR_TREND") return side === "bear";
  return null;
}

function scalpMacroStructure(debug = {}) {
  const bull = Boolean(debug.bullish_structure_5m);
  const bear = Boolean(debug.bearish_structure_5m);
  const mode = String(debug.structure_mode_5m || "neutral");
  const side = String(debug.structure_side_5m || "neutral");
  const midpoint = Number(debug.structure_prior_midpoint_5m);
  const rangeText = Number.isFinite(midpoint) ? `mid ${fmt.num(midpoint)}` : "range";
  if (bull && !bear) {
    return {
      text: mode === "range_hold" ? `range hold above ${rangeText}` : "recent HH breakout",
      side: "bull",
    };
  }
  if (bear && !bull) {
    return {
      text: mode === "range_hold" ? `range hold below ${rangeText}` : "recent LL breakout",
      side: "bear",
    };
  }
  if (bull && bear) return { text: `mixed ${mode}`, side: "none" };

  const bits = [];
  if (debug.recent_higher_high_detected_5m) bits.push("recent HH");
  if (debug.recent_lower_low_detected_5m) bits.push("recent LL");
  if (debug.held_prior_range_low_5m) bits.push("held low");
  if (debug.held_prior_range_high_5m) bits.push("held high");
  if (bits.length) return { text: `${side}: ${bits.join(" + ")}`, side: "none" };
  return { text: "mixed", side: "none" };
}

function renderScalpTrendReasons(bars, payload = {}) {
  const host = $("#scalpTrendReasons");
  if (!host) return;
  const macro = payload?.macro_trend || {};
  const debug = macro.debug || {};
  const trend = String(macro.trend || "NEUTRAL");
  const trendUi = computeScalpChartTrend(bars, payload);
  const score = Number(macro.score);
  const scoreThreshold = Number(macro.score_threshold ?? debug.score_threshold ?? 5);
  const scoreKind = Number.isFinite(score) && Number.isFinite(scoreThreshold)
    ? (score >= scoreThreshold ? "ok" : score <= -scoreThreshold ? "bad" : "warn")
    : "warn";
  const min5m = Number(macro.min_5m_session_bars);
  const bars5m = Number(macro.bars_5m);
  const min15m = Number(macro.min_15m_session_bars);
  const bars15m = Number(macro.bars_15m);
  const minMacroSlope = Number(macro.min_vwap_slope_points);
  const minMacroSep = Number(macro.min_ema_separation_points);
  const required5m = Number(macro.required_5m_closes_above_below_vwap);
  const lookback5m = Number(macro["5m_closes_lookback"]);

  const closeVsVwap = scalpReasonSide(debug.close_5m, debug.vwap_5m);
  const slope5m = Number(debug.vwap_slope_5m);
  const slopeSide = Number.isFinite(slope5m)
    ? (slope5m >= minMacroSlope ? "bull" : slope5m <= -minMacroSlope ? "bear" : "none")
    : "none";
  const emaStack = scalpMacroEmaStack(debug, minMacroSep);
  const structure = scalpMacroStructure(debug);
  const confirm15 = (() => {
    if (!macro.use_15m_confirmation) return { text: "disabled", side: "none", kind: "warn" };
    const close = Number(debug.close_15m);
    const vwap = Number(debug.vwap_15m);
    const e9 = Number(debug.ema9_15m);
    const e21 = Number(debug.ema21_15m);
    if (![close, vwap, e9, e21].every(Number.isFinite)) {
      return { text: "building", side: "none", kind: "warn" };
    }
    if (close > vwap && e9 > e21) {
      return { text: `bull ${fmt.num(close)} > VWAP ${fmt.num(vwap)}`, side: "bull", kind: scalpReasonKind(scalpFavorsTrend("bull", trend)) };
    }
    if (close < vwap && e9 < e21) {
      return { text: `bear ${fmt.num(close)} < VWAP ${fmt.num(vwap)}`, side: "bear", kind: scalpReasonKind(scalpFavorsTrend("bear", trend)) };
    }
    return { text: "mixed", side: "none", kind: "warn" };
  })();

  const trendState = payload?.trend_strategy_state || {};
  const lastReject = trendState.last_rejection || {};
  const rejectReason = lastReject.rejection_reason || "-";

  const pm = computeScalp1mPressureMetrics(bars, payload);
  const latest1m = pm.latest;

  let trendRows;
  if (!latest1m || !pm.ready) {
    trendRows = [scalpReasonRow("1m", "waiting for bars", "warn")];
  } else if (latest1m.vwap == null || pm.slope == null || pm.emaSep == null) {
    trendRows = [
      scalpReasonRow("VWAP", latest1m.vwap == null ? "building" : scalpReasonNum(latest1m.vwap), latest1m.vwap == null ? "warn" : "ok"),
      scalpReasonRow("VWAP slope", pm.slope == null ? "building" : scalpReasonNum(pm.slope), "warn"),
      scalpReasonRow(
        "EMA9 / 21",
        latest1m.ema9 != null && latest1m.ema21 != null
          ? `${scalpReasonNum(latest1m.ema9)} / ${scalpReasonNum(latest1m.ema21)}`
          : "building",
        latest1m.ema9 != null && latest1m.ema21 != null ? "ok" : "warn",
      ),
    ];
  } else {
    const cfg1 = pm.cfg;
    const thrNote = pm.atr && pm.atr > 0 && cfg1.use_atr ? "ATR-normalized thresholds" : "fixed point thresholds";
    const rawScore1 = pm.score;
    const closeVs = scalpReasonSide(latest1m.close, latest1m.vwap);
    const slopeSide1m = pm.slope >= pm.minSlopeEff ? "bull" : pm.slope <= -pm.minSlopeEff ? "bear" : "none";
    const emaSide1m = pm.emaSep >= pm.minEmaEff ? "bull" : pm.emaSep <= -pm.minEmaEff ? "bear" : "none";
    const stickyMode = trendUi.pressureMode != null ? trendUi.pressureMode : "neutral";
    trendRows = [
      scalpReasonRow(
        "Raw score",
        `${rawScore1 >= 0 ? "+" : ""}${rawScore1} · ${scalp1mRawTierLabel(rawScore1)}`,
        "ok",
      ),
      scalpReasonRow(
        "Sticky zone",
        `${scalp1mStickyLabel(stickyMode)} (hysteresis on closed bars)`,
        trendUi.kind === "bull" ? "ok" : trendUi.kind === "bear" ? "bad" : "warn",
      ),
      scalpReasonRow(
        "Close vs VWAP",
        closeVs.text,
        scalpReasonKind(closeVs.side !== "none", closeVs.side === "none"),
      ),
      scalpReasonRow(
        `VWAP slope (${pm.slopeBack}×1m)`,
        `${scalpReasonNum(pm.slope)}${pm.slopeNorm != null ? ` (${scalpReasonNum(pm.slopeNorm)}×ATR)` : ""} vs ±${scalpReasonNum(pm.minSlopeEff)} · ${thrNote}`,
        scalpReasonKind(slopeSide1m !== "none", slopeSide1m === "none"),
      ),
      scalpReasonRow(
        "EMA9 − EMA21",
        `${scalpReasonNum(pm.emaSep)}${pm.emaNorm != null ? ` (${scalpReasonNum(pm.emaNorm)}×ATR)` : ""} vs ±${scalpReasonNum(pm.minEmaEff)}`,
        scalpReasonKind(emaSide1m !== "none", emaSide1m === "none"),
      ),
      scalpReasonRow(
        "Closes vs VWAP",
        `${pm.above}/${pm.lookbackCloses} above · ${pm.below}/${pm.lookbackCloses} below (need ${cfg1.required_closes} on one side for ±1)`,
        "warn",
      ),
      scalpReasonRow("ATR (1m)", scalpReasonNum(pm.atr), Number.isFinite(Number(pm.atr)) ? "ok" : "warn"),
      scalpReasonRow(
        "ADX (1m)",
        Number.isFinite(Number(latest1m.adx))
          ? `${scalpReasonNum(latest1m.adx, 1)} (+DI ${scalpReasonNum(latest1m.plus_di, 1)} / -DI ${scalpReasonNum(latest1m.minus_di, 1)})`
          : "building",
        Number.isFinite(Number(latest1m.adx))
          ? (Number(latest1m.adx) >= 25 ? "ok" : Number(latest1m.adx) >= 18 ? "warn" : "bad")
          : "warn",
      ),
    ];
    const pbBits = [];
    if (lastReject.pullback_detected != null) {
      pbBits.push(lastReject.pullback_detected ? "pullback seen" : "no pullback");
    }
    if (lastReject.near_vwap != null) pbBits.push(lastReject.near_vwap ? "near VWAP" : "away from VWAP");
    if (lastReject.touched_ema21 != null) {
      pbBits.push(lastReject.touched_ema21 ? "touched EMA21" : "no EMA21 touch");
    }
    if (lastReject.distance_from_vwap_atr != null && Number.isFinite(Number(lastReject.distance_from_vwap_atr))) {
      pbBits.push(`dist ${scalpReasonNum(lastReject.distance_from_vwap_atr)} ATR`);
    }
    if (pbBits.length) {
      trendRows.push(scalpReasonRow("Last auto pullback", escapeHtml(pbBits.join(" · ")), "warn"));
    }
  }

  const macroRows = [
    scalpReasonRow("State", scalpReasonPillForTrend(trend)),
    scalpReasonRow(
      "Score",
      Number.isFinite(score) && Number.isFinite(scoreThreshold)
        ? `${fmt.num(score, 0)} / ${fmt.num(scoreThreshold, 0)}`
        : "-",
      scoreKind,
    ),
    scalpReasonRow(
      "5m bars",
      Number.isFinite(bars5m) && Number.isFinite(min5m) ? `${bars5m} / ${min5m}` : `${macro.bars_5m ?? 0}`,
      Number.isFinite(bars5m) && Number.isFinite(min5m) ? scalpReasonKind(bars5m >= min5m) : "warn",
    ),
    scalpReasonRow(
      "15m bars",
      macro.use_15m_confirmation
        ? (Number.isFinite(bars15m) && Number.isFinite(min15m) ? `${bars15m} / ${min15m}` : `${macro.bars_15m ?? 0}`)
        : "confirmation off",
      macro.use_15m_confirmation && Number.isFinite(bars15m) && Number.isFinite(min15m)
        ? scalpReasonKind(bars15m >= min15m)
        : "warn",
    ),
    scalpReasonRow("5m close", closeVsVwap.text, scalpReasonKind(scalpFavorsTrend(closeVsVwap.side, trend))),
    scalpReasonRow(
      "5m VWAP slope",
      Number.isFinite(slope5m) ? `${fmt.num(slope5m)} pts / min ${fmt.num(minMacroSlope)}` : "building",
      scalpReasonKind(scalpFavorsTrend(slopeSide, trend), slopeSide === "none"),
    ),
    scalpReasonRow("5m EMA stack", escapeHtml(emaStack.text), scalpReasonKind(scalpFavorsTrend(emaStack.side, trend), emaStack.side === "none")),
    scalpReasonRow(
      "5m closes",
      `${debug.closes_above_vwap_5m ?? 0}/${Number.isFinite(lookback5m) ? lookback5m : "-"} above, ${debug.closes_below_vwap_5m ?? 0}/${Number.isFinite(lookback5m) ? lookback5m : "-"} below`,
      "warn",
    ),
    scalpReasonRow(
      "5m structure",
      structure.text,
      scalpReasonKind(scalpFavorsTrend(structure.side, trend), structure.side === "none"),
    ),
    scalpReasonRow("15m confirm", escapeHtml(confirm15.text), confirm15.kind),
  ];

  const decision = trend === "BULL_TREND"
    ? "Module 2 can only look for long pullback continuation."
    : trend === "BEAR_TREND"
      ? "Module 2 can only look for short pullback continuation."
      : "Module 2 is gated off; Module 1 can still handle range signals.";

  host.innerHTML = `
    <div class="scalp-reason-section">
      <div class="scalp-reason-head">
        <strong>Macro Engine</strong>
        ${scalpReasonPillForTrend(trend)}
      </div>
      <div class="scalp-reason-grid">${macroRows.join("")}</div>
      <div class="scalp-reason-note">${escapeHtml(debug.rejection_reason ? `Macro note: ${debug.rejection_reason}` : decision)}</div>
    </div>
    <div class="scalp-reason-section">
      <div class="scalp-reason-head">
        <strong>1m pressure</strong>
        <span class="scalp-chart-trend-pill ${trendUi.kind}">${escapeHtml(trendUi.label)}</span>
      </div>
      <div class="scalp-reason-grid">${trendRows.join("")}</div>
      <div class="scalp-reason-note">
        Display-only short-horizon readout (same score / thresholds as the chart strip). Module 2 uses server-side 1m continuation rules — values may differ.
      </div>
      <div class="scalp-reason-note">
        Manual Buy / Sell are not gated by the rows above. Last auto reject:
        <b>${escapeHtml(String(rejectReason).slice(0, 120))}</b>
      </div>
    </div>
  `;
}

function snapMarkerTime(signalTime, bars) {
  if (!bars.length) return signalTime;
  let best = bars[0].time;
  let bestDist = Math.abs(signalTime - best);
  for (const b of bars) {
    const dist = Math.abs(signalTime - b.time);
    if (dist < bestDist) {
      best = b.time;
      bestDist = dist;
    }
  }
  return best;
}

function applyScalperChartLogicalRange(timeScale, range) {
  if (!range || range.from == null || range.to == null) return;
  const logicalRange = {
    from: Number(range.from),
    to: Number(range.to),
  };
  if (!Number.isFinite(logicalRange.from) || !Number.isFinite(logicalRange.to)) return;

  const apply = () => {
    state.scalperChartProgrammaticRange = true;
    state.scalperChartVisibleLogicalRange = { ...logicalRange };
    try {
      timeScale.setVisibleLogicalRange(logicalRange);
    } catch (_) {
      // The chart may reject very early ranges during initialization.
    } finally {
      setTimeout(() => {
        state.scalperChartProgrammaticRange = false;
      }, 0);
    }
  };

  apply();
  requestAnimationFrame(apply);
}

function renderScalperLiveChart(payload) {
  if (!initScalperLiveChart()) return;
  const series = state.scalperChartSeries;
  const chart = state.scalperChart;
  const timeScale = chart.timeScale();
  const prevLogicalRange = state.scalperChartHasData ? timeScale.getVisibleLogicalRange() : null;
  const scrollPosition = Number(timeScale.scrollPosition?.() ?? 0);
  const lockedRange = state.scalperChartUserLocked
    ? (state.scalperChartVisibleLogicalRange || prevLogicalRange)
    : null;
  const wasFollowingLatest = !state.scalperChartUserLocked
    && (!state.scalperChartHasData
    || Math.abs(scrollPosition) < 0.5
    || (!prevLogicalRange && state.scalperChartBarCount <= 0));
  const empty = $("#scalpChartEmpty");
  const bars = computeScalpChartIndicators(normalizeScalpChartBars(payload?.bars_1m || []));
  if (!bars.length) {
    renderScalpChartTrend([], payload);
    renderScalpTrendReasons([], payload);
    Object.values(series).forEach((s) => s.setData ? s.setData([]) : null);
    series.candle.setMarkers([]);
    state.scalperChartHasData = false;
    state.scalperChartBarCount = 0;
    state.scalpChartSpyExtents = null;
    syncScalpChartFibLines(null);
    state.scalperVolumeProfilePayload = null;
    clearScalpVolumeProfile();
    if (empty) empty.hidden = false;
    $("#scalpChartMeta").textContent = payload?.enabled === false
      ? "scalper disabled"
      : "waiting for closed 1m bars";
    return;
  }
  if (empty) empty.hidden = true;
  let spyLo = Infinity;
  let spyHi = -Infinity;
  for (const b of bars) {
    if (Number.isFinite(b.low)) spyLo = Math.min(spyLo, b.low);
    if (Number.isFinite(b.high)) spyHi = Math.max(spyHi, b.high);
  }
  state.scalpChartSpyExtents = Number.isFinite(spyLo) && Number.isFinite(spyHi)
    ? { min: spyLo, max: spyHi }
    : null;
  renderScalpChartTrend(bars, payload);
  renderScalpTrendReasons(bars, payload);

  series.candle.setData(bars.map((b) => ({
    time: b.time,
    open: b.open,
    high: b.high,
    low: b.low,
    close: b.close,
  })));
  series.vwapSession.setData(bars.map((b) => ({ time: b.time, value: b.vwap_session })));
  series.vwap.setData(
    bars.filter((b) => b.vwap != null).map((b) => ({ time: b.time, value: b.vwap })),
  );
  series.upper.setData(
    bars.filter((b) => b.upper != null).map((b) => ({ time: b.time, value: b.upper })),
  );
  series.lower.setData(
    bars.filter((b) => b.lower != null).map((b) => ({ time: b.time, value: b.lower })),
  );
  series.ema9.setData(bars.filter((b) => b.ema9 != null).map((b) => ({ time: b.time, value: b.ema9 })));
  series.ema21.setData(bars.filter((b) => b.ema21 != null).map((b) => ({ time: b.time, value: b.ema21 })));
  series.atr.setData(bars.filter((b) => b.atr != null).map((b) => ({ time: b.time, value: b.atr })));
  series.adx.setData(bars.filter((b) => b.adx != null).map((b) => ({ time: b.time, value: b.adx })));
  series.volume.setData(bars.map((b) => ({
    time: b.time,
    value: b.volume || 0,
    color: b.close >= b.open ? "rgba(78,201,122,0.35)" : "rgba(217,106,120,0.35)",
  })));

  const first = bars[0].time;
  const last = bars[bars.length - 1].time;
  const markers = (payload?.signals || [])
    .map((sig) => {
      const rawTime = scalpChartTime(sig.ts);
      if (rawTime == null || rawTime < first - 60 || rawTime > last + 60) return null;
      const isLong = String(sig.direction || "").toUpperCase() === "LONG";
      return {
        time: snapMarkerTime(rawTime, bars),
        position: isLong ? "belowBar" : "aboveBar",
        color: isLong ? "#4ec97a" : "#d96a78",
        shape: isLong ? "arrowUp" : "arrowDown",
        text: `${isLong ? "BUY" : "SHORT"} ${scalpStrategyLabel(sig.strategy)}`,
      };
    })
    .filter(Boolean)
    .sort((a, b) => a.time - b.time);
  series.candle.setMarkers(markers);

  const latest = bars[bars.length - 1];
  const latestSlope = payload?.strategy_state?.vwap_slope_pct;
  const slopeText = latestSlope == null ? "slope -" : `slope ${(Number(latestSlope) * 100).toFixed(3)}%`;
  const liveText = payload?.latest_is_forming ? "live" : "closed";
  const repair = payload?.bar_backfill || {};
  const repairText = repair.last_error
    ? ` | repair err ${String(repair.last_error).slice(0, 40)}`
    : Number(repair.last_added || 0) > 0
      ? ` | repaired ${repair.last_added}m`
      : "";
  const fib = payload?.fibonacci;
  if (Array.isArray(payload?.pending_manual_limits)) {
    state.scalperPendingLimitOrders = payload.pending_manual_limits;
  }
  syncScalpChartFibLines(fib);
  state.scalperVolumeProfilePayload = payload?.volume_profile || null;
  const fibText = scalpFibMetaText(fib);
  const vpText = scalpVolumeProfileMetaText(state.scalperVolumeProfilePayload);
  const sessHint = payload?.chart_extended_hours === false ? " | chart RTH only" : " | chart incl. extended hrs";

  const vwRth = latest.vwap != null ? fmt.num(latest.vwap) : "-";
  const vwSess = latest.vwap_session != null ? fmt.num(latest.vwap_session) : "-";
  const latestAdxText = latest.adx != null ? ` | ADX ${fmt.num(latest.adx, 1)}` : " | ADX building";
  $("#scalpChartMeta").textContent = `${bars.length} bars | ${liveText} | last ${fmt.num(latest.close)} | VWAP RTH ${vwRth} · sess ${vwSess} | ATR ${fmt.num(latest.atr)} | ${slopeText}${repairText}${fibText}${vpText}${sessHint}`;

  if ($("#scalpChartMeta")) $("#scalpChartMeta").textContent += latestAdxText;

  if (!state.scalperChartHasData) {
    timeScale.fitContent();
  } else if (lockedRange) {
    applyScalperChartLogicalRange(timeScale, lockedRange);
  } else if (wasFollowingLatest) {
    timeScale.scrollToRealTime();
  } else if (prevLogicalRange?.from != null && prevLogicalRange?.to != null) {
    applyScalperChartLogicalRange(timeScale, prevLogicalRange);
  }
  state.scalperChartHasData = true;
  state.scalperChartBarCount = bars.length;
  syncScalpChartTpSlLines(state.scalperOpenPositions || []);
  syncScalpChartOrderLines();
  requestAnimationFrame(() => drawScalpVolumeProfile(state.scalperVolumeProfilePayload));
}

async function refreshScalperLiveChart() {
  try {
    const res = await fetch("/api/scalper/chart", { cache: "no-store" });
    if (!res.ok) throw new Error(await res.text());
    renderScalperLiveChart(await res.json());
  } catch (e) {
    $("#scalpChartMeta").textContent = `chart unavailable: ${String(e?.message || e).slice(0, 80)}`;
    renderScalpChartTrend([], { latest_is_forming: false });
    state.scalperVolumeProfilePayload = null;
    clearScalpVolumeProfile();
  }
}

async function refreshScalperMonitor() {
  try {
    const [stateRes, posRes, alertsRes] = await Promise.all([
      fetch("/api/scalper/state"),
      fetch("/api/scalper/positions", { cache: "no-store" }),
      fetch("/api/scalper/alerts?limit=50"),
    ]);
    const s = stateRes.ok ? await stateRes.json() : { enabled: false };
    const positions = posRes.ok ? await posRes.json() : { open: [], closed: [] };
    const alerts = alertsRes.ok ? await alertsRes.json() : { alerts: [] };
    renderScalperMonitor(s, positions, alerts);
  } catch (_) {
    scalpSetDot("err");
    $("#scalpSubtitle").textContent = "unreachable";
  }
}

async function refreshScalperPositionsFast() {
  try {
    const res = await fetch("/api/scalper/positions", { cache: "no-store" });
    if (!res.ok) return;
    const positions = await res.json();
    const open = positions?.open || [];
    const closed = positions?.closed || [];
    $("#scalpOpenCount").textContent = open.length;
    $("#scalpClosedCount").textContent = closed.length;
    $("#scalpMetricOpen").textContent = String(open.length);
    state.scalperOpenPositions = open;
    updateScalpChartPositionSelect(open);
    syncScalpChartTpSlLines(open);
    renderScalpChartOpenPnl(open);
    renderScalpPositionTable($("#scalpOpenPositions"), open, false);
    renderScalpPositionTable($("#scalpClosedPositions"), closed.slice().reverse(), true);
  } catch (_) {
    // Keep the main monitor responsible for connection state/errors.
  }
}

function scalpOrderMoney(v) {
  if (v == null || Number.isNaN(Number(v))) return "-";
  const n = Number(v);
  return fmt.usd(n, Math.abs(n) < 0.1 ? 3 : 2);
}

function renderScalperTestOrderStatus(payload, errorText = "") {
  const host = $("#scalpTestOrderStatus");
  if (!host) return;
  if (errorText) {
    host.innerHTML = `<div class="scalp-test-order-box err">
      <strong>What-if failed</strong>
      <span>${escapeHtml(errorText)}</span>
    </div>`;
    return;
  }
  if (!payload) {
    host.innerHTML = "";
    return;
  }

  const stock = payload.stock || {};
  const option = payload.option || {};
  const ok = !!option.ok || !!stock.ok;
  const cls = option.ok ? "ok" : (ok ? "warn" : "err");
  const primary = option.ok ? option : stock;
  const headline = option.ok ? "Option what-if validated" : (stock.ok ? "SPY what-if validated" : "What-if failed");
  const status = primary.status ? ` ${escapeHtml(primary.status)}` : "";
  const rows = [];

  if (option.ok) {
    rows.push(`${escapeHtml(option.contract || "SPY option")} BUY ${option.quantity || 1} @ ${scalpOrderMoney(option.limit_price)}`);
    rows.push(`bid ${scalpOrderMoney(option.bid)} / ask ${scalpOrderMoney(option.ask)} / mid ${scalpOrderMoney(option.mid)}`);
  } else if (option.error) {
    rows.push(`Option: ${escapeHtml(option.error)}`);
  }

  if (stock.ok) {
    rows.push(`SPY stock BUY ${stock.quantity || 1} @ ${scalpOrderMoney(stock.limit_price)}`);
  } else if (stock.error) {
    rows.push(`Stock: ${escapeHtml(stock.error)}`);
  }

  const margin = primary.init_margin_change == null ? "-" : scalpOrderMoney(primary.init_margin_change);
  const commission = primary.min_commission == null && primary.max_commission == null
    ? "-"
    : `${scalpOrderMoney(primary.min_commission)}-${scalpOrderMoney(primary.max_commission)}`;
  rows.push(`margin ${margin} / commission ${commission}`);

  if (primary.warning_text) rows.push(`Warning: ${escapeHtml(primary.warning_text)}`);

  host.innerHTML = `<div class="scalp-test-order-box ${cls}">
    <strong>${headline}${status}</strong>
    <span>${rows.join("<br>")}</span>
  </div>`;
}

async function sendScalperTestOrder() {
  if (state.scalperTestOrderBusy) return;
  const btn = $("#scalpTestOrderBtn");
  state.scalperTestOrderBusy = true;
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Testing...";
  }
  renderScalperTestOrderStatus({
    stock: { ok: true, contract: "SPY", quantity: 1, limit_price: 1.00, status: "checking" },
  });
  try {
    const res = await fetch("/api/scalper/test-order", { method: "POST" });
    if (!res.ok) {
      throw new Error(await res.text());
    }
    renderScalperTestOrderStatus(await res.json());
  } catch (e) {
    renderScalperTestOrderStatus(null, e?.message || String(e));
  } finally {
    state.scalperTestOrderBusy = false;
    if (btn) {
      btn.disabled = false;
      btn.textContent = "Test order";
    }
  }
}

function renderScalperManualOrderStatus(text, kind = "") {
  const el = $("#scalpManualOrderStatus");
  if (!el) return;
  el.className = `scalp-manual-status ${kind}`.trim();
  el.textContent = text || "";
}

function scalpManualQuantity() {
  const input = $("#scalpManualQty");
  const qty = Math.max(1, Math.floor(Number(input?.value || 1)));
  if (input) input.value = String(qty);
  return qty;
}

/** Optional SPY half-width for manual entry SL/TP; omit when blank (server default). */
function scalpManualLevelPoints() {
  const input = $("#scalpManualLevelPts");
  const raw = String(input?.value ?? "").trim();
  if (raw === "") return undefined;
  const n = Number(raw);
  if (!Number.isFinite(n) || n <= 0) return undefined;
  return Math.min(n, 50);
}

function scalpManualStrikeOverride() {
  const raw = String($("#scalpManualStrike")?.value ?? "").trim();
  if (!raw) return undefined;
  const n = Number(raw);
  return Number.isFinite(n) && n > 0 ? n : undefined;
}

function scalpStrikeText(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "-";
  return fmt.num(n, Math.abs(n - Math.round(n)) < 1e-9 ? 0 : 1);
}

async function refreshScalperManualStrikeChoices(force = false) {
  const sel = $("#scalpManualStrike");
  if (!sel) return;
  const now = Date.now();
  if (!force && now - Number(state.scalperManualStrikeRefreshAt || 0) < 15000) {
    return;
  }
  state.scalperManualStrikeRefreshAt = now;
  const side = $("#scalpManualSide")?.value || "C";
  const prev = sel.value;
  sel.disabled = true;
  sel.innerHTML = '<option value="">Loading...</option>';
  try {
    const res = await fetch(`/api/scalper/manual-strikes?side=${encodeURIComponent(side)}`, {
      cache: "no-store",
    });
    const payload = await res.json().catch(async () => ({
      ok: false,
      error: await res.text(),
    }));
    if (!res.ok || !payload.ok) {
      throw new Error(payload?.error || payload?.detail || res.statusText);
    }
    const auto = document.createElement("option");
    auto.value = "";
    const autoStrike = Number(payload.auto_strike);
    auto.textContent = Number.isFinite(autoStrike)
      ? `Auto (${fmt.num(autoStrike, 0)})`
      : "Auto";
    sel.innerHTML = "";
    sel.appendChild(auto);
    (payload.strikes || []).forEach((strike) => {
      const n = Number(strike);
      if (!Number.isFinite(n)) return;
      const opt = document.createElement("option");
      opt.value = String(n);
      opt.textContent = scalpStrikeText(n);
      sel.appendChild(opt);
    });
    const stillExists = Array.from(sel.options).some((opt) => opt.value === prev);
    sel.value = stillExists ? prev : "";
    const expiry = payload.expiry ? ` exp ${payload.expiry}` : "";
    const spot = Number(payload.underlying_price);
    sel.title = `Manual strike override${expiry}${Number.isFinite(spot) ? ` | SPY ${fmt.num(spot)}` : ""}`;
  } catch (e) {
    sel.innerHTML = '<option value="">Auto</option>';
    sel.title = String(e?.message || e);
  } finally {
    sel.disabled = false;
  }
}

function scalpManualOrderSummary(payload) {
  if (!payload?.ok) return payload?.error || "order rejected";
  if (payload.action === "PLACE_LIMIT") {
    const o = payload.order || {};
    const strike = o.strike_override == null ? "auto" : scalpStrikeText(o.strike_override);
    return `Limit armed ${o.direction || ""} ${o.right || ""} ${strike} @ SPY ${fmt.num(o.entry_underlying_price)}`;
  }
  if (payload.action === "BUY") {
    const pos = payload.position || {};
  const contract = pos.contract
      ? scalpContract(pos)
      : `SPY ${payload.option?.expiry || "-"} ${fmt.num(payload.option?.strike)}${payload.option?.right || ""}`;
    const warning = payload.warning ? ` | warning: ${payload.warning}` : "";
    return `Bought ${payload.quantity || 0} ${contract} @ ${fmt.usd(payload.fill_price)}${warning}`;
  }
  const closedQty = payload.closed_quantity ?? 0;
  const openLeft = (payload.closed || []).reduce((sum, row) => sum + Number(row.remaining || 0), 0);
  const suffix = openLeft > 0 ? `, ${openLeft} still open` : "";
  return `Sold ${closedQty} contract${closedQty === 1 ? "" : "s"}${suffix}`;
}

async function sendScalperManualOrder(action) {
  if (state.scalperManualOrderBusy) return;
  const buyBtn = $("#scalpManualBuyBtn");
  const sellBtn = $("#scalpManualSellBtn");
  const qty = scalpManualQuantity();
  const side = $("#scalpManualSide")?.value || "C";
  state.scalperManualOrderBusy = true;
  if (buyBtn) buyBtn.disabled = true;
  if (sellBtn) sellBtn.disabled = true;
  renderScalperManualOrderStatus(action === "BUY" ? "Buying..." : "Selling...");
  try {
    const lp = action === "BUY" ? scalpManualLevelPoints() : undefined;
    const strike = action === "BUY" ? scalpManualStrikeOverride() : undefined;
    const res = await fetch("/api/scalper/manual-order", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        action,
        side,
        quantity: qty,
        trail_sl: action === "BUY" ? Boolean($("#scalpManualTrailSwings")?.checked) : false,
        ...(lp != null ? { level_points: lp } : {}),
        ...(strike != null ? { strike_override: strike } : {}),
      }),
    });
    const payload = await res.json().catch(async () => ({
      ok: false,
      error: await res.text(),
    }));
    if (!res.ok) {
      throw new Error(payload?.error || payload?.detail || res.statusText);
    }
    const summary = scalpManualOrderSummary(payload);
    renderScalperManualOrderStatus(summary, payload?.ok ? "ok" : "err");
    await refreshScalperMonitor();
    await refreshScalperLiveChart();
  } catch (e) {
    renderScalperManualOrderStatus(e?.message || String(e), "err");
  } finally {
    state.scalperManualOrderBusy = false;
    if (buyBtn) {
      buyBtn.disabled = !state.scalperManualTradingArmed;
      buyBtn.title = state.scalperManualTradingArmed
        ? "Buy the selected SPY option"
        : `Manual Trading BLOCKED: ${state.scalperManualBlockReason || "blocked"}`;
    }
    if (sellBtn) sellBtn.disabled = false;
  }
}

async function startScalperMonitorPolling() {
  if (state.scalperPoll) return;
  await refreshScalperMonitor();
  await refreshScalperLiveChart();
  await refreshScalperManualStrikeChoices(true);
  state.scalperPoll = setInterval(refreshScalperMonitor, 5000);
  state.scalperPositionsPoll = setInterval(refreshScalperPositionsFast, 500);
  state.scalperChartPoll = setInterval(refreshScalperLiveChart, 500);
  state.scalperManualStrikePoll = setInterval(
    () => refreshScalperManualStrikeChoices(false),
    15000,
  );
}

async function triggerAction(path) {
  try {
    await fetch(path, { method: "POST" });
  } catch (_) { /* ignore */ }
  await refreshTriggerStatus();
}

$("#trigStartBtn")?.addEventListener("click", () => triggerAction("/api/triggers/start"));
$("#trigStopBtn")?.addEventListener("click", () => triggerAction("/api/triggers/stop"));
$("#trigTestTgBtn")?.addEventListener("click", async () => {
  try {
    const r = await fetch("/api/telegram/test", { method: "POST" });
    if (!r.ok) alert("Telegram test failed: " + (await r.text()));
    else alert("Telegram test sent.");
  } catch (e) { alert("Error: " + e); }
});
$("#trigClearWlBtn")?.addEventListener("click", async () => {
  if (!confirm("Clear the entire watchlist?")) return;
  await fetch("/api/watchlist/clear", { method: "POST" });
  await refreshWatchlist();
});

// ---------- Scheduler ----------
function fmtWhen(iso) {
  if (!iso) return "-";
  const d = new Date(iso);
  const diff = (d.getTime() - Date.now()) / 1000;
  const s = d.toLocaleString([], { hour: "2-digit", minute: "2-digit", month: "short", day: "numeric" });
  if (diff > 0) {
    if (diff < 60) return `${s} (in <1m)`;
    if (diff < 3600) return `${s} (in ${Math.round(diff / 60)}m)`;
    if (diff < 86400) return `${s} (in ${Math.round(diff / 3600)}h)`;
    return `${s}`;
  }
  return s;
}

async function refreshSchedulerStatus() {
  try {
    const r = await fetch("/api/scheduler/status");
    if (!r.ok) return;
    const s = await r.json();
    // If a fresh scheduler run just finished, pull the new scan tables in.
    if (s.last_run_finished_at && s.last_run_finished_at !== state.lastSchedFinishedAt) {
      state.lastSchedFinishedAt = s.last_run_finished_at;
      loadLatest({ force: true });
    }
    const dot = $("#schedDot");
    dot.classList.remove("on", "err");
    if (!s.enabled) {
      dot.classList.add("err");
      $("#schedSubtitle").textContent = "disabled  (set SCHEDULER_ENABLED=true in .env)";
      return;
    }
    if (s.running) dot.classList.add("on");
    const times = (s.times || []).join(" · ") || "(no times)";
    const bits = [];
    bits.push(s.running ? "running" : "stopped");
    bits.push(`ET ${times}`);
    if (s.skip_weekends) bits.push("wknds off");
    if (s.next_run_at) bits.push(`next ${fmtWhen(s.next_run_at)}`);
    if (s.last_run_finished_at) {
      const badge = s.last_run_ok === false ? "❌" : "✓";
      bits.push(`last ${badge} ${fmtWhen(s.last_run_finished_at)} (${s.last_run_symbols} sym)`);
    }
    if (s.runs_done) bits.push(`runs ${s.runs_done}`);
    if (s.last_run_error) bits.push(`err: ${String(s.last_run_error).slice(0, 60)}`);
    $("#schedSubtitle").textContent = bits.join(" · ");
  } catch (_) { /* ignore */ }
}

async function schedAction(path, notifyOnErr = true) {
  try {
    const r = await fetch(path, { method: "POST" });
    if (!r.ok && notifyOnErr) alert(`${path}: ${await r.text()}`);
  } catch (_) { /* ignore */ }
  await refreshSchedulerStatus();
}

$("#schedStartBtn")?.addEventListener("click", () => schedAction("/api/scheduler/start"));
$("#schedStopBtn")?.addEventListener("click", () => schedAction("/api/scheduler/stop"));
$("#schedRunBtn")?.addEventListener("click", () => schedAction("/api/scheduler/run-now"));

$("#scalpRefreshBtn")?.addEventListener("click", refreshScalperMonitor);
$("#scalpChartRefreshBtn")?.addEventListener("click", refreshScalperLiveChart);
$("#scalpChartSetSlBtn")?.addEventListener("click", () => {
  state.scalperChartLevelMode = "sl";
  const hint = $("#scalpChartLevelHint");
  const cancel = $("#scalpChartClearLevelBtn");
  if (hint) hint.textContent = "Click chart at SPY stop…";
  if (cancel) cancel.hidden = false;
});
$("#scalpChartSetTpBtn")?.addEventListener("click", () => {
  state.scalperChartLevelMode = "tp";
  const hint = $("#scalpChartLevelHint");
  const cancel = $("#scalpChartClearLevelBtn");
  if (hint) hint.textContent = "Click chart at SPY take-profit…";
  if (cancel) cancel.hidden = false;
});
$("#scalpChartClearLevelBtn")?.addEventListener("click", () => {
  clearScalpChartLevelMode();
});
$("#scalpChartLevelPos")?.addEventListener("change", () => {
  updateScalpChartLegSelect();
  syncScalpChartManualTrailUI();
});
$("#scalpChartLevelLeg")?.addEventListener("change", syncScalpChartManualTrailUI);
$("#scalpChartTrailSwingsPos")?.addEventListener("change", (e) => {
  saveScalpChartManualTrail(e.target?.checked);
});
$("#scalpTestOrderBtn")?.addEventListener("click", sendScalperTestOrder);
$("#scalpManualBuyBtn")?.addEventListener("click", () => sendScalperManualOrder("BUY"));
$("#scalpManualSellBtn")?.addEventListener("click", () => sendScalperManualOrder("SELL"));
$("#scalpManualSide")?.addEventListener("change", () => {
  const sel = $("#scalpManualStrike");
  if (sel) sel.value = "";
  refreshScalperManualStrikeChoices(true);
  syncScalpChartOrderLines();
});
$("#scalpChartSetEntryBtn")?.addEventListener("click", () => setScalpChartOrderMode("entry"));
$("#scalpChartPlanSlBtn")?.addEventListener("click", () => setScalpChartOrderMode("order_sl"));
$("#scalpChartPlanTpBtn")?.addEventListener("click", () => setScalpChartOrderMode("order_tp"));
$("#scalpChartPlaceLimitBtn")?.addEventListener("click", placeScalpChartLimitOrder);
$("#scalpChartClearOrderBtn")?.addEventListener("click", clearScalpChartOrderPlan);
$("#scalpChartCancelLimitsBtn")?.addEventListener("click", cancelScalpChartLimitOrders);
$("#scalpStrategies")?.addEventListener("change", (e) => {
  const input = e.target?.closest?.("input[data-scalp-strategy]");
  if (!input) return;
  setScalperStrategy(input.dataset.scalpStrategy, input.checked);
});
$$(".scalp-tabs .tab").forEach((t) => {
  t.addEventListener("click", () => {
    $$(".scalp-tabs .tab").forEach((x) => x.classList.remove("active"));
    t.classList.add("active");
    const which = t.dataset.scalpTab;
    $$(".scalp-pane").forEach((p) => p.classList.remove("active"));
    $("#scalp-pane-" + which)?.classList.add("active");
  });
});

refreshTriggerStatus();
refreshWatchlist();
refreshAlerts();
refreshSchedulerStatus();
void startScalperMonitorPolling();
setInterval(refreshTriggerStatus, 5000);
setInterval(refreshWatchlist, 15000);
setInterval(refreshAlerts, 10000);
setInterval(refreshSchedulerStatus, 10000);

// --- Market pulse / news panel -------------------------------------------

function mnEscape(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function mnFmtNum(v, digits = 2) {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return Number(v).toLocaleString(undefined, {
    minimumFractionDigits: digits, maximumFractionDigits: digits,
  });
}

function mnFmtPct(v, digits = 2) {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  const sign = v > 0 ? "+" : "";
  return `${sign}${Number(v).toFixed(digits)}%`;
}

function mnFmtAgo(iso) {
  if (!iso) return "";
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "";
  const mins = Math.floor((Date.now() - t) / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  const days = Math.floor(hrs / 24);
  return `${days}d ago`;
}

function renderMarketNews(payload) {
  const subtitle = $("#mnSubtitle");
  const sources = $("#mnSources");
  if (!payload) {
    if (subtitle) subtitle.textContent = "unavailable";
    return;
  }
  if (subtitle) {
    subtitle.textContent = payload.fetched_at
      ? `updated ${mnFmtAgo(payload.fetched_at)}`
      : "no data";
  }
  if (sources) {
    const ibkr = (payload.ibkr_providers || [])
      .map((p) => p.code)
      .join("+");
    const ibkrTag = ibkr
      ? `IBKR news: ${mnEscape(ibkr)}`
      : "IBKR news: none entitled";
    sources.innerHTML = (payload.sources || []).map(mnEscape).join(" · ")
      + ` · <span class="mn-ibkr-tag ${ibkr ? "ok" : "off"}">${ibkrTag}</span>`;
  }

  // SPY trend
  const spy = payload.spy || {};
  const priceEl = $("#mnSpyPrice");
  const changeEl = $("#mnSpyChange");
  const rangeEl = $("#mnSpyRange");
  if (priceEl) priceEl.textContent = spy.last != null ? `$${mnFmtNum(spy.last)}` : "—";
  if (changeEl) {
    const pct = spy.change_pct;
    changeEl.textContent = pct != null
      ? `${mnFmtPct(pct)}  (${spy.change > 0 ? "+" : ""}${mnFmtNum(spy.change)})`
      : "—";
    changeEl.classList.remove("up", "down", "flat");
    changeEl.classList.add(spy.trend || "flat");
  }
  if (rangeEl) {
    const parts = [];
    if (spy.open != null) parts.push(`open ${mnFmtNum(spy.open)}`);
    if (spy.day_low != null && spy.day_high != null) {
      parts.push(`day ${mnFmtNum(spy.day_low)} – ${mnFmtNum(spy.day_high)}`);
    }
    if (spy.prior_close != null) parts.push(`prev ${mnFmtNum(spy.prior_close)}`);
    rangeEl.textContent = parts.length ? parts.join(" · ") : "—";
  }

  // Sentiment
  const sent = payload.sentiment || {};
  const pill = $("#mnSentPill");
  const scoreEl = $("#mnSentScore");
  const breakdownEl = $("#mnSentBreakdown");
  if (pill) {
    pill.textContent = (sent.label || "neutral").toUpperCase();
    pill.classList.remove("bullish", "bearish", "neutral");
    pill.classList.add(sent.label || "neutral");
  }
  if (scoreEl) {
    scoreEl.textContent = sent.score != null
      ? `score ${sent.score > 0 ? "+" : ""}${sent.score.toFixed(2)}`
      : "—";
  }
  if (breakdownEl) {
    const parts = [];
    if (sent.news_score != null) {
      parts.push(`news ${sent.news_score > 0 ? "+" : ""}${sent.news_score.toFixed(2)}`);
    }
    if (sent.spy_score != null) {
      parts.push(`SPY ${sent.spy_score > 0 ? "+" : ""}${sent.spy_score.toFixed(2)}`);
    }
    if (sent.headline_count != null) parts.push(`${sent.headline_count} headlines`);
    breakdownEl.textContent = parts.length ? parts.join(" · ") : "—";
  }

  // Economic calendar
  const calEl = $("#mnCalendar");
  if (calEl) {
    const events = payload.economic || [];
    if (!events.length) {
      calEl.innerHTML = '<div class="mn-empty muted small">No USD releases scheduled today.</div>';
    } else {
      const rows = events.map((e) => `
        <tr class="mn-cal-row impact-${mnEscape(e.impact || "low")}">
          <td class="mn-cal-time">${mnEscape(e.time_et || "all day")}</td>
          <td class="mn-cal-title">
            <span class="mn-cal-impact ${mnEscape(e.impact || "low")}" title="${mnEscape(e.impact || "low")} impact"></span>
            ${mnEscape(e.title)}
          </td>
          <td class="mn-cal-val">${e.actual ? mnEscape(e.actual) : "—"}</td>
          <td class="mn-cal-val muted">${e.forecast ? mnEscape(e.forecast) : "—"}</td>
          <td class="mn-cal-val muted">${e.previous ? mnEscape(e.previous) : "—"}</td>
        </tr>
      `).join("");
      calEl.innerHTML = `
        <table class="mn-cal-table">
          <thead>
            <tr>
              <th>Time (ET)</th><th>Event</th><th>Actual</th><th>Forecast</th><th>Prev</th>
            </tr>
          </thead>
          <tbody>${rows}</tbody>
        </table>
      `;
    }
  }

  // Headlines (filter handled separately in renderMnHeadlines)
  mnState.lastPayload = payload;
  renderMnHeadlines();
}

const mnState = {
  lastPayload: null,
  minRelevancy: 0,
};

function mnRelBucket(score) {
  if (score == null) return "unknown";
  if (score >= 70) return "high";
  if (score >= 40) return "mid";
  return "low";
}

function renderMnHeadlines() {
  const payload = mnState.lastPayload;
  const headlinesEl = $("#mnHeadlinesList");
  const countEl = $("#mnHeadlinesCount");
  if (!payload || !headlinesEl) return;

  const all = payload.headlines || [];
  const min = mnState.minRelevancy || 0;
  // Treat null relevancy as 0 so the filter still works when Ollama is off.
  const filtered = min > 0
    ? all.filter((h) => (h.relevancy ?? 0) >= min)
    : all;

  if (countEl) {
    countEl.textContent = min > 0
      ? `${filtered.length} of ${all.length}`
      : `${all.length}`;
  }

  if (!filtered.length) {
    headlinesEl.innerHTML = '<li class="mn-empty muted small">No headlines pass filter.</li>';
    return;
  }
  headlinesEl.innerHTML = filtered.map((h) => {
    let kind = "neutral";
    if (h.sentiment > 0.05) kind = "bullish";
    else if (h.sentiment < -0.05) kind = "bearish";
    const inner = h.url
      ? `<a href="${mnEscape(h.url)}" target="_blank" rel="noopener">${mnEscape(h.title)}</a>`
      : mnEscape(h.title);
    const relBadge = h.relevancy != null
      ? `<span class="mn-rel-badge ${mnRelBucket(h.relevancy)}" title="Relevancy score">${h.relevancy}</span>`
      : "";
    return `
      <li class="mn-headline">
        <span class="mn-headline-pill ${kind}"></span>
        <div class="mn-headline-body">
          <div class="mn-headline-title">${relBadge}${inner}</div>
          <div class="mn-headline-meta muted small">
            ${mnEscape(h.source || "")} ${h.published ? `· ${mnFmtAgo(h.published)}` : ""}
          </div>
        </div>
      </li>
    `;
  }).join("");
}

async function refreshMarketNews(force = false) {
  try {
    const url = force ? "/api/market-news?refresh=1" : "/api/market-news";
    const r = await fetch(url);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const data = await r.json();
    renderMarketNews(data);
  } catch (e) {
    const subtitle = $("#mnSubtitle");
    if (subtitle) subtitle.textContent = `error: ${e.message || e}`;
  }
}

const mnRefreshBtn = $("#mnRefreshBtn");
if (mnRefreshBtn) {
  mnRefreshBtn.addEventListener("click", () => {
    mnRefreshBtn.disabled = true;
    refreshMarketNews(true).finally(() => {
      mnRefreshBtn.disabled = false;
    });
  });
}

const mnRelMin = $("#mnRelMin");
const mnRelMinLabel = $("#mnRelMinLabel");
if (mnRelMin) {
  mnRelMin.addEventListener("input", () => {
    mnState.minRelevancy = Number(mnRelMin.value) || 0;
    if (mnRelMinLabel) mnRelMinLabel.textContent = String(mnState.minRelevancy);
    renderMnHeadlines();
  });
}

refreshMarketNews();
setInterval(() => refreshMarketNews(false), 5 * 60 * 1000);

$$("#results .tab").forEach((t) => {
  t.addEventListener("click", () => {
    $$("#results .tab").forEach((x) => x.classList.remove("active"));
    t.classList.add("active");
    const which = t.dataset.tab;
    $$("#results .tab-pane").forEach((p) => p.classList.remove("active"));
    $("#pane-" + which).classList.add("active");
  });
});

// ---------------------------------------------------------------------------
// Backtest panel (Phase 3 checkpoint: signal-walk only).
// Later phases add trades + aggregates; this view is the "what would the
// scanner have surfaced on date D?" inspector.
// ---------------------------------------------------------------------------
const btState = {
  activeRunId: null,
  activeDate: null,
  activeSide: "",
  pollTimer: null,
  // Pagination for the Candidates and Trades tables. ``pageSize=0``
  // means "show all" (the endpoint accepts 0 and dumps everything up
  // to a 100k ceiling). Offsets reset to 0 whenever any filter that
  // changes the underlying rowset changes (run, date, side, profile).
  candPager:  { offset: 0, pageSize: 100, totalAll: 0 },
  tradePager: { offset: 0, pageSize: 100, totalAll: 0 },
};

const BT_PAGE_SIZES = [50, 100, 250, 500, 1000, 0]; // 0 == "all"

function _btPagerRender(containerSel, state, onChange) {
  const el = document.querySelector(containerSel);
  if (!el) return;
  const { offset, pageSize, totalAll } = state;
  if (!totalAll) {
    el.hidden = true;
    el.innerHTML = "";
    return;
  }
  el.hidden = false;

  // pageSize=0 is "show all" -> everything lives on a single logical page.
  const effSize = pageSize > 0 ? pageSize : totalAll;
  const page = Math.floor(offset / effSize) + 1;
  const pages = Math.max(1, Math.ceil(totalAll / effSize));
  const first = totalAll ? offset + 1 : 0;
  const last = Math.min(offset + effSize, totalAll);

  const prevDisabled = offset <= 0 ? "disabled" : "";
  const nextDisabled = (offset + effSize >= totalAll) ? "disabled" : "";

  const sizeOpts = BT_PAGE_SIZES.map((sz) => {
    const label = sz === 0 ? "all" : String(sz);
    const sel = sz === pageSize ? "selected" : "";
    return `<option value="${sz}" ${sel}>${label}</option>`;
  }).join("");

  el.innerHTML = `
    <button class="btn ghost small" data-act="first" ${prevDisabled}>«</button>
    <button class="btn ghost small" data-act="prev"  ${prevDisabled}>‹ Prev</button>
    <span class="bt-pager-info">
      <b>${first.toLocaleString()}</b>–<b>${last.toLocaleString()}</b>
      of <b>${totalAll.toLocaleString()}</b>
      <span class="muted">· page ${page} / ${pages}</span>
    </span>
    <button class="btn ghost small" data-act="next"  ${nextDisabled}>Next ›</button>
    <button class="btn ghost small" data-act="last"  ${nextDisabled}>»</button>
    <span class="bt-pager-size">
      rows / page
      <select data-act="size">${sizeOpts}</select>
    </span>
  `;

  el.querySelectorAll("button[data-act]").forEach((b) => {
    b.addEventListener("click", () => {
      const act = b.dataset.act;
      const sz = pageSize > 0 ? pageSize : totalAll;
      if (act === "first") state.offset = 0;
      else if (act === "prev") state.offset = Math.max(0, offset - sz);
      else if (act === "next") state.offset = Math.min(totalAll - 1, offset + sz);
      else if (act === "last") state.offset = Math.max(0, (pages - 1) * sz);
      onChange();
    });
  });
  el.querySelector("select[data-act=size]").addEventListener("change", (ev) => {
    state.pageSize = Number(ev.target.value);
    state.offset = 0; // resize -> reset to first page
    onChange();
  });
}

function btFmtNum(v, digits = 2) {
  if (v === null || v === undefined || Number.isNaN(v)) return "-";
  const n = Number(v);
  return Number.isFinite(n) ? n.toFixed(digits) : "-";
}

function btEscape(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}

async function btRefreshRuns() {
  try {
    const r = await fetch("/api/backtest/runs");
    const j = await r.json();
    const runs = j.runs || [];
    $("#btRunsCount").textContent = String(runs.length);
    const container = $("#btRunsList");
    if (!runs.length) {
      container.innerHTML = `<p class="muted small">No backtest runs yet. Set dates + click Run.</p>`;
      return;
    }
    container.innerHTML = runs.map((r) => {
      const prog = r.progress || {};
      const pct = prog.total ? Math.round((prog.done / prog.total) * 100) : null;
      const status = r.status || "-";
      const label = r.label ? btEscape(r.label) : `run ${r.id}`;
      const progLine = (status === "running" && pct !== null)
        ? `<span class="muted">running ${prog.done}/${prog.total} (${pct}%) · ${btEscape(prog.current_date || "")}</span>`
        : `<span class="muted">${btEscape(status)}${r.notes ? " · " + btEscape(r.notes) : ""}</span>`;
      const active = btState.activeRunId === r.id ? ' bt-row-active' : '';
      return `<div class="bt-row${active}" data-run="${r.id}">
        <div class="bt-row-main">
          <b>#${r.id}</b> · ${label}
          <span class="muted"> ${btEscape(r.start_date)} → ${btEscape(r.end_date)}</span>
        </div>
        <div class="bt-row-sub">${progLine}</div>
      </div>`;
    }).join("");
    $$("#btRunsList .bt-row").forEach((el) => {
      el.addEventListener("click", () => btSelectRun(Number(el.dataset.run)));
    });
  } catch (e) {
    console.error("btRefreshRuns failed:", e);
  }
}

async function btSelectRun(runId) {
  btState.activeRunId = runId;
  // null = "no selection yet, show the full run once dates are loaded".
  // After first load this flips to "" (All dates) or a specific ISO date.
  btState.activeDate = null;
  btState.candPager.offset = 0;
  btState.tradePager.offset = 0;
  const replayBtn = $("#btReplayBtn");
  if (replayBtn) {
    replayBtn.disabled = false;
    replayBtn.title = `Run intraday replay over run #${runId}`;
  }
  await btLoadCandidates();
  await btLoadResults();
  btRefreshRuns();
}

async function btLoadCandidates() {
  const rid = btState.activeRunId;
  if (!rid) return;
  const qs = new URLSearchParams();
  if (btState.activeDate) qs.set("date", btState.activeDate);
  if (btState.activeSide) qs.set("side", btState.activeSide);
  qs.set("limit", String(btState.candPager.pageSize));
  qs.set("offset", String(btState.candPager.offset));
  try {
    const r = await fetch(`/api/backtest/runs/${rid}/candidates?${qs.toString()}`);
    const j = await r.json();
    const dateSel = $("#btDateSel");
    const dates = j.dates || [];
    // Default to the full run view so it's obvious how many dates were
    // actually walked — the old behavior silently pinned us to the last
    // date in the range, which made multi-month runs look like
    // single-day runs.
    if (btState.activeDate === null) {
      btState.activeDate = "";
    }
    const cur = btState.activeDate;
    const allLabel = `All dates (${dates.length})`;
    const opts = [`<option value="" ${cur === "" ? "selected" : ""}>${allLabel}</option>`]
      .concat(dates.slice().reverse().map((d) =>
        `<option value="${d}" ${d === cur ? "selected" : ""}>${d}</option>`));
    dateSel.innerHTML = opts.join("");
    const rows = j.candidates || [];
    const totalAll = (j.total_all != null) ? j.total_all : rows.length;
    btState.candPager.totalAll = totalAll;
    // If filters shrank the set below the current offset (e.g. you
    // paged to row 2000 then switched to "calls only"), snap back to
    // the first page instead of showing an empty table.
    if (btState.candPager.offset >= totalAll && totalAll > 0) {
      btState.candPager.offset = 0;
      return btLoadCandidates();
    }
    $("#btCandMeta").textContent = totalAll
      ? `run #${rid} · ${rows.length} of ${totalAll.toLocaleString()} rows`
      : `run #${rid} · no candidates`;
    const header = `<tr>
      <th>Date</th><th>Sym</th><th>Side</th><th>Kind</th><th>Profile</th>
      <th>Score</th><th>Level</th><th>Invalidation</th><th>Sector</th><th>Trend / RSI</th>
    </tr>`;
    const body = rows.map((c) => {
      const meta = c.meta || {};
      const trend = meta.trend_label || "-";
      const rsi = btFmtNum(meta.rsi, 1);
      const sector = `${meta.sector_etf || "-"} ${meta.sector_rank ?? "-"}/${meta.sector_total ?? "-"}`;
      return `<tr class="bt-cand-row ${c.side === "call" ? "row-call" : "row-put"}">
        <td>${btEscape(c.as_of_date)}</td>
        <td><b>${btEscape(c.symbol)}</b></td>
        <td>${btEscape(c.side)}</td>
        <td>${btEscape(c.kind || "-")}</td>
        <td>${btEscape(c.profile || "-")}</td>
        <td>${btFmtNum(c.score, 1)}</td>
        <td>${btFmtNum(c.level, 2)}</td>
        <td>${btFmtNum(c.invalidation_level, 2)}</td>
        <td>${btEscape(sector)}</td>
        <td>${btEscape(trend)} · ${rsi}</td>
      </tr>`;
    }).join("");
    $("#btCandTable").innerHTML = `<table class="bt-table"><thead>${header}</thead><tbody>${body || ""}</tbody></table>`;
    _btPagerRender("#btCandPager", btState.candPager, btLoadCandidates);
  } catch (e) {
    console.error("btLoadCandidates failed:", e);
  }
}

function btFmtPct(v, digits = 2) {
  if (v === null || v === undefined || Number.isNaN(v)) return "-";
  const n = Number(v);
  if (!Number.isFinite(n)) return "-";
  return (n * 100).toFixed(digits) + "%";
}

async function btLoadResults() {
  const rid = btState.activeRunId;
  const block = $("#btResultsBlock");
  if (!rid || !block) return;
  block.hidden = false;
  const summaryBlock = $("#btSummaryBlock");
  if (summaryBlock) summaryBlock.hidden = false;
  await Promise.all([btLoadSummary(), btLoadAggregates(), btLoadTrades()]);
}

function _btPctOf(part, total) {
  const p = Number(part || 0);
  const t = Number(total || 0);
  if (!t) return "";
  return `${((p / t) * 100).toFixed(1)}%`;
}

function _btStatusBadge(status) {
  const st = String(status || "-");
  const map = {
    pending: "bt-badge-pending",
    running: "bt-badge-running",
    signal_walk_done: "bt-badge-walked",
    replay_running: "bt-badge-running",
    replay_done: "bt-badge-done",
    failed: "bt-badge-failed",
  };
  const cls = map[st] || "bt-badge-pending";
  return `<span class="bt-badge ${cls}">${btEscape(st)}</span>`;
}

function _btSummaryTile(label, value, sub) {
  return `<div class="bt-tile">
    <div class="bt-tile-label">${btEscape(label)}</div>
    <div class="bt-tile-value">${value}</div>
    ${sub ? `<div class="bt-tile-sub muted">${sub}</div>` : ""}
  </div>`;
}

async function btLoadSummary() {
  const rid = btState.activeRunId;
  const body = $("#btSummaryBody");
  const meta = $("#btSummaryMeta");
  if (!rid || !body) return;
  try {
    const r = await fetch(`/api/backtest/runs/${rid}/summary`);
    if (!r.ok) {
      body.innerHTML = `<p class="muted small">Unable to load summary (HTTP ${r.status}).</p>`;
      return;
    }
    const j = await r.json();
    const cfg = j.cfg || {};
    const cand = j.candidates || {};
    const trades = j.trades || {};
    const scalperReplay = j.scalper_replay || {};
    const outcomes = trades.by_exit_reason || {};
    const bars = j.bars_5m_coverage || {};
    const total = Number(trades.total || 0);
    const targetN = Number(outcomes.target || 0);
    const stopN = Number(outcomes.stop || 0);
    const timeN = Number(outcomes.timestop || 0);
    const openN = total - targetN - stopN - timeN; // still-open (rare)
    const winRate = total ? (targetN / total) * 100 : 0;

    const firstDate = cand.first_date || j.start_date || "-";
    const lastDate = cand.last_date || j.end_date || "-";

    if (meta) {
      const label = j.label ? ` · ${btEscape(j.label)}` : "";
      meta.innerHTML = `run #${rid}${label} · ${_btStatusBadge(j.status)}`;
    }

    // Config line.
    const cfgBits = [
      cfg.scan_mode ? `mode <b>${btEscape(cfg.scan_mode)}</b>` : "",
      cfg.top_n ? `top-N <b>${btEscape(String(cfg.top_n))}</b>` : "",
      cfg.trend_sma_period ? `SMA <b>${btEscape(String(cfg.trend_sma_period))}</b>` : "",
      cfg.trend_slope_window ? `slope <b>${btEscape(String(cfg.trend_slope_window))}</b>` : "",
      cfg.trend_min_slope_pct != null ? `min-slope <b>${btFmtPct(cfg.trend_min_slope_pct, 2)}</b>` : "",
    ].filter(Boolean).join(" &nbsp;·&nbsp; ");

    const rangeBits = [
      `<b>${btEscape(firstDate)}</b> → <b>${btEscape(lastDate)}</b>`,
      `${cand.unique_dates || 0} dates`,
      `${j.universe_size || cand.unique_symbols || 0} syms`,
    ].join(" &nbsp;·&nbsp; ");

    // Per-profile perf table.
    const profiles = trades.by_profile || {};
    const profKeys = Object.keys(profiles);
    let profTable = "";
    if (profKeys.length) {
      const head = `<tr>
        <th>profile</th><th>n</th><th>win%</th><th>avg ret</th><th>PF</th><th>sum</th>
      </tr>`;
      const rows = profKeys
        .sort((a, b) => (profiles[b].n || 0) - (profiles[a].n || 0))
        .map((k) => {
          const p = profiles[k];
          const zero = !Number(p.n || 0);
          const pfTxt = p.profit_factor == null ? "∞" : btFmtNum(p.profit_factor, 2);
          const pfDisplay = zero ? "-" : pfTxt;
          const retCls = (p.avg_return || 0) > 0 ? "bt-win" : "bt-loss";
          const sumCls = (p.sum_return || 0) > 0 ? "bt-win" : "bt-loss";
          return `<tr>
            <td><b>${btEscape(k)}</b>${zero ? ' <span class="muted small">enabled</span>' : ''}</td>
            <td>${p.n}</td>
            <td>${zero ? "-" : btFmtPct(p.win_rate, 1)}</td>
            <td class="${retCls}">${btFmtPct(p.avg_return, 2)}</td>
            <td>${pfDisplay}</td>
            <td class="${sumCls}">${btFmtPct(p.sum_return, 2)}</td>
          </tr>`;
        }).join("");
      profTable = `<div class="bt-summary-profiles">
        <h5>Per-profile performance</h5>
        <table class="bt-table bt-summary-table"><thead>${head}</thead><tbody>${rows}</tbody></table>
      </div>`;
    }

    const signalCounts = scalperReplay.signals_by_strategy || {};
    const rejections = scalperReplay.rejections_by_strategy || {};
    const rejectionKeys = Object.keys(rejections);
    let rejectionTable = "";
    if (rejectionKeys.length || Object.keys(signalCounts).length) {
      const rows = Array.from(new Set(Object.keys(signalCounts).concat(rejectionKeys)))
        .sort((a, b) => Number(signalCounts[b] || 0) - Number(signalCounts[a] || 0))
        .map((strategy) => {
          const info = rejections[strategy] || {};
          const reasons = Object.entries(info.by_reason || {})
            .sort((a, b) => Number(b[1] || 0) - Number(a[1] || 0))
            .slice(0, 4)
            .map(([reason, n]) => `${btEscape(reason)} <b>${Number(n || 0)}</b>`)
            .join("<br>");
          return `<tr>
            <td><b>${btEscape(strategy)}</b></td>
            <td>${Number(signalCounts[strategy] || 0)}</td>
            <td>${Number(info.total || 0)}</td>
            <td>${reasons || '<span class="muted">-</span>'}</td>
          </tr>`;
        }).join("");
      rejectionTable = `<div class="bt-summary-profiles">
        <h5>Scalper signal / rejection breakdown</h5>
        <table class="bt-table bt-summary-table">
          <thead><tr><th>strategy</th><th>signals</th><th>rejections</th><th>top rejection reasons</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>`;
    }

    // Candidate breakdown (by side + by profile).
    const bySide = cand.by_side || {};
    const byProf = cand.by_profile || {};
    const candBreak = `<div class="bt-summary-candbreak">
      <span class="muted">Candidates:</span>
      ${Object.entries(bySide).map(([k, v]) => `<span class="bt-chip">${btEscape(k)} <b>${v}</b></span>`).join("")}
      <span class="bt-sep">·</span>
      ${Object.entries(byProf).map(([k, v]) => `<span class="bt-chip">${btEscape(k)} <b>${v}</b></span>`).join("")}
    </div>`;

    const tilesRow = `<div class="bt-tiles">
      ${_btSummaryTile("Candidates", `<b>${cand.total || 0}</b>`, `${cand.unique_symbols || 0} syms / ${cand.unique_dates || 0} dates`)}
      ${_btSummaryTile("Trades", `<b>${total}</b>`, total ? `${_btPctOf(total, cand.total)} of candidates` : "run replay to populate")}
      ${_btSummaryTile("Targets hit", `<b class="bt-win">${targetN}</b>`, `${_btPctOf(targetN, total)}`)}
      ${_btSummaryTile("Stops hit",   `<b class="bt-loss">${stopN}</b>`, `${_btPctOf(stopN, total)}`)}
      ${_btSummaryTile("Time-stops",  `<b>${timeN}</b>`, `${_btPctOf(timeN, total)}`)}
      ${_btSummaryTile("Win rate",    `<b>${winRate.toFixed(1)}%</b>`, "targets ÷ trades")}
    </div>`;

    const coverage = bars.symbols_in_run
      ? `<div class="bt-summary-coverage muted small">
          5m bars cache: <b>${bars.symbols_with_bars || 0}</b> / ${bars.symbols_in_run} symbols
          ${bars.symbols_with_bars < bars.symbols_in_run ? ' · <i>run <code>bt_fetch_5m</code> for missing symbols</i>' : ''}
        </div>`
      : "";

    const notesLine = j.notes
      ? `<div class="bt-summary-notes muted small">notes: <code>${btEscape(j.notes)}</code></div>`
      : "";

    const header = `<div class="bt-summary-header">
      <div class="bt-summary-range">${rangeBits}</div>
      <div class="bt-summary-cfg">${cfgBits || '<span class="muted small">no cfg overrides</span>'}</div>
    </div>`;

    const coverageClean = coverage.replace(
      /run <code>bt_fetch_5m<\/code> for missing symbols/,
      "click replay with Fetch 5m enabled",
    );
    body.innerHTML = header + tilesRow + candBreak + profTable + rejectionTable + coverageClean + notesLine;
  } catch (e) {
    console.error("btLoadSummary failed:", e);
    body.innerHTML = `<p class="muted small">Failed to load summary: ${btEscape(String(e))}</p>`;
  }
}

function _btAggSubTable(title, buckets) {
  const keys = Object.keys(buckets || {}).filter((k) => buckets[k] && buckets[k].n);
  if (!keys.length) return "";
  const head = `<tr><th>${btEscape(title)}</th><th>n</th><th>win%</th>
    <th>avg ret</th><th>median</th><th>PF</th><th>avg bars</th></tr>`;
  const body = keys.map((k) => {
    const b = buckets[k];
    return `<tr>
      <td><b>${btEscape(k || "—")}</b></td>
      <td>${b.n}</td>
      <td>${btFmtPct(b.win_rate, 1)}</td>
      <td>${btFmtPct(b.avg_return, 2)}</td>
      <td>${btFmtPct(b.median_return, 2)}</td>
      <td>${b.profit_factor === null || b.profit_factor === undefined ? "∞" : btFmtNum(b.profit_factor, 2)}</td>
      <td>${btFmtNum(b.avg_holding_bars, 1)}</td>
    </tr>`;
  }).join("");
  return `<table class="bt-table bt-agg-table"><thead>${head}</thead><tbody>${body}</tbody></table>`;
}

async function btLoadAggregates() {
  const rid = btState.activeRunId;
  if (!rid) return;
  try {
    const r = await fetch(`/api/backtest/runs/${rid}/aggregates`);
    const j = await r.json();
    const total = j.total || 0;
    $("#btAggMeta").textContent = total ? `run #${rid} · ${total} trades` : `run #${rid} · no trades`;
    if (!total) {
      $("#btAggTables").innerHTML = `<p class="muted small">No trades yet. Click <i>Run intraday replay</i>.</p>`;
      return;
    }
    const overall = j.overall || {};
    const overallTbl = `<div class="bt-overall">
      <div><span class="muted">Trades</span> <b>${overall.n || 0}</b></div>
      <div><span class="muted">Win%</span> <b>${btFmtPct(overall.win_rate, 1)}</b></div>
      <div><span class="muted">Avg ret</span> <b>${btFmtPct(overall.avg_return, 2)}</b></div>
      <div><span class="muted">Median</span> <b>${btFmtPct(overall.median_return, 2)}</b></div>
      <div><span class="muted">PF</span> <b>${overall.profit_factor === null || overall.profit_factor === undefined ? "∞" : btFmtNum(overall.profit_factor, 2)}</b></div>
      <div><span class="muted">Avg bars</span> <b>${btFmtNum(overall.avg_holding_bars, 1)}</b></div>
    </div>`;
    const html = [
      overallTbl,
      _btAggSubTable("by profile", j.by_profile),
      _btAggSubTable("by side", j.by_side),
      _btAggSubTable("by kind", j.by_kind),
      _btAggSubTable("by exit reason", j.by_exit_reason),
    ].join("");
    $("#btAggTables").innerHTML = html;
  } catch (e) {
    console.error("btLoadAggregates failed:", e);
  }
}

async function btLoadTrades() {
  const rid = btState.activeRunId;
  if (!rid) return;
  const qs = new URLSearchParams();
  const side = $("#btTradeSideSel")?.value || "";
  const profile = $("#btTradeProfileSel")?.value || "";
  if (side) qs.set("side", side);
  if (profile) qs.set("profile", profile);
  qs.set("limit", String(btState.tradePager.pageSize));
  qs.set("offset", String(btState.tradePager.offset));
  try {
    const r = await fetch(`/api/backtest/runs/${rid}/trades?${qs.toString()}`);
    const j = await r.json();
    const rows = j.trades || [];
    const totalAll = (j.total_all != null) ? j.total_all : rows.length;
    btState.tradePager.totalAll = totalAll;
    // Filter change might have shrunk the set below our current offset.
    if (btState.tradePager.offset >= totalAll && totalAll > 0) {
      btState.tradePager.offset = 0;
      return btLoadTrades();
    }
    const meta = $("#btTradesMeta");
    const first = totalAll ? btState.tradePager.offset + 1 : 0;
    const last = btState.tradePager.offset + rows.length;
    meta.textContent = totalAll
      ? `${first}–${last} of ${totalAll.toLocaleString()} rows`
      : "no trades";
    if (!rows.length) {
      $("#btTradesTable").innerHTML = `<p class="muted small">No trades for this filter.</p>`;
      _btPagerRender("#btTradesPager", btState.tradePager, btLoadTrades);
      return;
    }
    const head = `<tr>
      <th>Date</th><th>Sym</th><th>Side</th><th>Kind</th><th>Profile</th>
      <th>Fire</th><th>Entry</th><th>Target</th><th>Stop</th>
      <th>Exit</th><th>Exit px</th><th>Reason</th><th>Bars</th><th>Return</th>
    </tr>`;
    const body = rows.map((t) => {
      const cls = (t.pct_return ?? 0) > 0 ? "bt-trade-win" : "bt-trade-loss";
      const sideCls = t.side === "call" ? "row-call" : "row-put";
      // ``data-trade-id`` is what the row-click handler reads to open
      // the detail page. Rows without an id (shouldn't happen, but be
      // defensive) render as non-clickable.
      const clickable = t.id != null ? "bt-trade-clickable" : "";
      const titleAttr = t.id != null ? `title="Click to open trade #${t.id} detail"` : "";
      return `<tr class="${sideCls} ${cls} ${clickable}" data-trade-id="${t.id ?? ""}" ${titleAttr}>
        <td>${btEscape(t.as_of_date)}</td>
        <td><b>${btEscape(t.symbol)}</b></td>
        <td>${btEscape(t.side)}</td>
        <td>${btEscape(t.kind || "-")}</td>
        <td>${btEscape(t.profile || "-")}</td>
        <td class="muted">${btEscape((t.fire_ts || "").replace("T", " ").slice(0, 16))}</td>
        <td>${btFmtNum(t.entry_price, 2)}</td>
        <td>${btFmtNum(t.target_price, 2)}</td>
        <td>${btFmtNum(t.stop_price, 2)}</td>
        <td class="muted">${btEscape((t.exit_ts || "").replace("T", " ").slice(0, 16))}</td>
        <td>${btFmtNum(t.exit_price, 2)}</td>
        <td><b>${btEscape(t.exit_reason || "-")}</b></td>
        <td>${t.holding_bars ?? "-"}</td>
        <td><b>${btFmtPct(t.pct_return, 2)}</b></td>
      </tr>`;
    }).join("");
    $("#btTradesTable").innerHTML = `<table class="bt-table"><thead>${head}</thead><tbody>${body}</tbody></table>`;
    // Wire row click -> open the dedicated trade-detail page in a new
    // tab. We deliberately open a new window so the user can line up
    // multiple trades side-by-side when reviewing a run.
    $("#btTradesTable").querySelectorAll("tr[data-trade-id]").forEach((tr) => {
      const tid = tr.getAttribute("data-trade-id");
      if (!tid) return;
      tr.addEventListener("click", () => {
        window.open(`/trade/${encodeURIComponent(tid)}`, "_blank", "noopener");
      });
    });
    _btPagerRender("#btTradesPager", btState.tradePager, btLoadTrades);
  } catch (e) {
    console.error("btLoadTrades failed:", e);
  }
}

async function btStartPolling(runId) {
  if (btState.pollTimer) clearInterval(btState.pollTimer);
  const prog = $("#btProgress");
  prog.hidden = false;
  const poll = async () => {
    try {
      const r = await fetch(`/api/backtest/runs/${runId}/status`);
      const j = await r.json();
      const p = j.progress || {};
      const done = p.done || 0;
      const total = p.total || 0;
      const pct = total ? Math.round((done / total) * 100) : 0;
      $("#btProgCount").textContent = `${done} / ${total}`;
      $("#btProgDetail").textContent = p.current_date ? `as_of ${p.current_date}` : "";
      $("#btProgFill").style.width = `${pct}%`;
      const st = j.status || j.db_status || "-";
      $("#btProgPhase").textContent = (st === "running") ? (j.stage || "running") : st;
      if (st === "signal_walk_done" || st === "replay_done" || st === "failed") {
        clearInterval(btState.pollTimer);
        btState.pollTimer = null;
        setTimeout(() => { prog.hidden = true; }, 1500);
        btRefreshRuns();
        if (btState.activeRunId === runId) {
          btLoadCandidates();
          btLoadResults();
        }
      }
    } catch (e) {
      console.error("btStatus poll failed:", e);
    }
  };
  btState.pollTimer = setInterval(poll, 1500);
  poll();
}

$("#btRunBtn")?.addEventListener("click", async () => {
  const start = $("#btStart").value;
  const end = $("#btEnd").value;
  if (!start || !end) {
    alert("Pick both a start and end date.");
    return;
  }
  const body = {
    start,
    end,
    top_n: Number($("#btTopN").value) || 10,
    label: $("#btLabel").value || null,
  };
  const smaVal = $("#btTrendSma")?.value;
  if (smaVal !== undefined && smaVal !== "") {
    const n = Number(smaVal);
    if (Number.isFinite(n) && n >= 10 && n <= 400) body.trend_sma_period = n;
  }
  const slopeVal = $("#btTrendSlope")?.value;
  if (slopeVal !== undefined && slopeVal !== "") {
    const n = Number(slopeVal);
    if (Number.isFinite(n) && n >= 3 && n <= 60) body.trend_slope_window = n;
  }
  try {
    const r = await fetch("/api/backtest/runs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const j = await r.json();
    if (!r.ok) {
      alert("Backtest failed to start: " + (j.detail || r.status));
      return;
    }
    btState.activeRunId = j.run_id;
    btState.activeDate = null;
    const replayBtn = $("#btReplayBtn");
    if (replayBtn) { replayBtn.disabled = false; replayBtn.title = `Run intraday replay over run #${j.run_id}`; }
    btRefreshRuns();
    btStartPolling(j.run_id);
  } catch (e) {
    alert("Network error: " + e.message);
  }
});

$("#btRefreshBtn")?.addEventListener("click", btRefreshRuns);
$("#btDateSel")?.addEventListener("change", (e) => {
  btState.activeDate = e.target.value;
  btState.candPager.offset = 0;
  btLoadCandidates();
});
$("#btSideSel")?.addEventListener("change", (e) => {
  btState.activeSide = e.target.value;
  btState.candPager.offset = 0;
  btLoadCandidates();
});
$("#btTradeSideSel")?.addEventListener("change", () => {
  btState.tradePager.offset = 0;
  btLoadTrades();
});
$("#btTradeProfileSel")?.addEventListener("change", () => {
  btState.tradePager.offset = 0;
  btLoadTrades();
});

$("#btReplayBtn")?.addEventListener("click", async () => {
  const rid = btState.activeRunId;
  if (!rid) {
    alert("Pick a run from the Runs list first.");
    return;
  }
  const fwd = Number($("#btFwdDays").value) || 30;
  const tpOnly = Boolean($("#btReplayTpOnly")?.checked);
  const autoFetch5m = Boolean($("#btAutoFetch5m")?.checked);
  const tpNote = tpOnly
    ? "\n\nTP-only mode: stop-loss will NOT exit trades (target / timestop / end-of-data only)."
    : "";
  const fetchNote = autoFetch5m
    ? "\n\nMissing 5m bars will be fetched from IBKR first."
    : "\n\nFetch 5m is off; replay will use only currently cached bars.";
  if (!confirm(`Run intraday replay over run #${rid} (forward ${fwd} days)?${tpNote}\n\n` +
               fetchNote)) {
    return;
  }
  try {
    const r = await fetch(`/api/backtest/runs/${rid}/replay`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        forward_days: fwd,
        take_profit_only: tpOnly,
        auto_fetch_5m: autoFetch5m,
      }),
    });
    const j = await r.json();
    if (!r.ok) {
      alert("Replay failed to start: " + (j.detail || r.status));
      return;
    }
    btStartPolling(rid);
  } catch (e) {
    alert("Network error: " + e.message);
  }
});

$("#btScalperReplayBtn")?.addEventListener("click", async () => {
  const start = $("#btStart").value;
  const end = $("#btEnd").value;
  if (!start || !end) {
    alert("Pick both a start and end date.");
    return;
  }
  const fetch1m = Boolean($("#btScalperFetch1m")?.checked);
  const fetch15m = Boolean($("#btScalperFetch15m")?.checked);
  const fetch5s = Boolean($("#btScalperFetch5s")?.checked);
  const fetchBits = ["5m"];
  if (fetch1m) fetchBits.push("1m");
  if (fetch15m) fetchBits.push("15m");
  if (fetch5s) fetchBits.push("5s");
  const msg = `Run SPY scalper replay from ${start} to ${end}?\n\nMissing ${fetchBits.join(", ")} bars will be fetched from IBKR first.`;
  if (!confirm(msg)) return;
  try {
    const r = await fetch("/api/backtest/scalper/replay", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        symbol: "SPY",
        start,
        end,
        fetch_missing: true,
        fetch_1m: fetch1m,
        fetch_5m: true,
        fetch_15m: fetch15m,
        fetch_5s: fetch5s,
      }),
    });
    const j = await r.json();
    if (!r.ok) {
      alert("Scalper replay failed to start: " + (j.detail || r.status));
      return;
    }
    btState.activeRunId = j.run_id;
    btState.activeDate = null;
    const replayBtn = $("#btReplayBtn");
    if (replayBtn) { replayBtn.disabled = false; replayBtn.title = `Run intraday replay over run #${j.run_id}`; }
    btRefreshRuns();
    btStartPolling(j.run_id);
  } catch (e) {
    alert("Network error: " + e.message);
  }
});

btRefreshRuns();
setInterval(btRefreshRuns, 15000);
