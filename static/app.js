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
  const activeTab = $$(".tab.active")[0]?.dataset.tab || "puts";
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

refreshTriggerStatus();
refreshWatchlist();
refreshAlerts();
refreshSchedulerStatus();
setInterval(refreshTriggerStatus, 5000);
setInterval(refreshWatchlist, 15000);
setInterval(refreshAlerts, 10000);
setInterval(refreshSchedulerStatus, 10000);

$$(".tab").forEach((t) => {
  t.addEventListener("click", () => {
    $$(".tab").forEach((x) => x.classList.remove("active"));
    t.classList.add("active");
    const which = t.dataset.tab;
    $$(".tab-pane").forEach((p) => p.classList.remove("active"));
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
          const pfTxt = p.profit_factor == null ? "∞" : btFmtNum(p.profit_factor, 2);
          const retCls = (p.avg_return || 0) > 0 ? "bt-win" : "bt-loss";
          const sumCls = (p.sum_return || 0) > 0 ? "bt-win" : "bt-loss";
          return `<tr>
            <td><b>${btEscape(k)}</b></td>
            <td>${p.n}</td>
            <td>${btFmtPct(p.win_rate, 1)}</td>
            <td class="${retCls}">${btFmtPct(p.avg_return, 2)}</td>
            <td>${pfTxt}</td>
            <td class="${sumCls}">${btFmtPct(p.sum_return, 2)}</td>
          </tr>`;
        }).join("");
      profTable = `<div class="bt-summary-profiles">
        <h5>Per-profile performance</h5>
        <table class="bt-table bt-summary-table"><thead>${head}</thead><tbody>${rows}</tbody></table>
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

    body.innerHTML = header + tilesRow + candBreak + profTable + coverage + notesLine;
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
      $("#btAggTables").innerHTML = `<p class="muted small">No trades yet. Fetch 5m bars (CLI) and click <i>Run intraday replay</i>.</p>`;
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
  const tpNote = tpOnly
    ? "\n\nTP-only mode: stop-loss will NOT exit trades (target / timestop / end-of-data only)."
    : "";
  if (!confirm(`Run intraday replay over run #${rid} (forward ${fwd} days)?${tpNote}\n\n` +
               `Make sure 5m bars are cached first via:\n` +
               `python -m backtest.bt_fetch_5m --run-id ${rid} --forward-days ${fwd}`)) {
    return;
  }
  try {
    const r = await fetch(`/api/backtest/runs/${rid}/replay`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ forward_days: fwd, take_profit_only: tpOnly }),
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

btRefreshRuns();
setInterval(btRefreshRuns, 15000);
