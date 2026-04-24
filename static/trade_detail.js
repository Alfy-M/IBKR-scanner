// Trade-detail page client.
//
// Everything renders from a single /api/backtest/trades/{id} payload so
// the page can be opened standalone (shared URL, new tab, etc.) and the
// server side stays dumb.
(() => {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const tradeId = window.TRADE_ID;

  const fmt = (v, d = 2) => {
    if (v === null || v === undefined || Number.isNaN(v)) return "-";
    const n = Number(v);
    return Number.isFinite(n) ? n.toFixed(d) : "-";
  };
  const fmtPct = (v, d = 2) => {
    if (v === null || v === undefined || Number.isNaN(v)) return "-";
    return `${(Number(v) * 100).toFixed(d)}%`;
  };
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  // --- Chart state ---------------------------------------------------
  let chart, candleSeries, volumeSeries;
  let currentTf = "5m";
  // Cache the last payload so switching TF doesn't require a refetch.
  let lastPayload = null;

  function initChart() {
    const el = $("#tdChart");
    chart = LightweightCharts.createChart(el, {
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
    candleSeries = chart.addCandlestickSeries({
      upColor: "#4ec97a", downColor: "#d96a78",
      borderUpColor: "#4ec97a", borderDownColor: "#d96a78",
      wickUpColor: "#4ec97a", wickDownColor: "#d96a78",
      priceLineVisible: false,
    });
    volumeSeries = chart.addHistogramSeries({
      priceFormat: { type: "volume" },
      priceScaleId: "",
      color: "rgba(255,255,255,0.25)",
    });
    // Pin volume to the bottom 25% of the pane.
    chart.priceScale("").applyOptions({
      scaleMargins: { top: 0.8, bottom: 0 },
    });
  }

  function clearOverlays() {
    // Lightweight Charts manages price lines & markers per-series; we
    // remove them by re-setting markers/lines via the series API.
    if (!candleSeries) return;
    // Price lines require explicit removal via the returned handles.
    (candleSeries._overlayLines || []).forEach((h) => {
      try { candleSeries.removePriceLine(h); } catch (_) {}
    });
    candleSeries._overlayLines = [];
    candleSeries.setMarkers([]);
  }

  function addLevelLine(price, title, color, style) {
    if (price === null || price === undefined || !Number.isFinite(Number(price))) return;
    const handle = candleSeries.createPriceLine({
      price: Number(price),
      color,
      lineWidth: 2,
      lineStyle: style != null ? style : LightweightCharts.LineStyle.Dashed,
      axisLabelVisible: true,
      title,
    });
    (candleSeries._overlayLines = candleSeries._overlayLines || []).push(handle);
  }

  function renderChart(payload) {
    const bars = currentTf === "daily" ? (payload.bars_daily || []) : (payload.bars_5m || []);
    if (!bars.length) {
      $("#tdChartMeta").textContent = currentTf === "daily"
        ? "no daily bars cached for this symbol"
        : "no 5m bars cached for this symbol (run bt_fetch_5m)";
      candleSeries.setData([]);
      volumeSeries.setData([]);
      clearOverlays();
      return;
    }

    // Lightweight Charts requires strictly-ascending, unique time keys.
    const candles = bars.map((b) => ({
      time: b.time,
      open: b.open, high: b.high, low: b.low, close: b.close,
    }));
    const volumes = bars.map((b) => {
      const up = (b.close != null && b.open != null) ? b.close >= b.open : true;
      return {
        time: b.time,
        value: b.volume || 0,
        color: up ? "rgba(78,201,122,0.35)" : "rgba(217,106,120,0.35)",
      };
    });

    candleSeries.setData(candles);
    volumeSeries.setData(volumes);

    clearOverlays();
    const t = payload.trade || {};
    addLevelLine(t.entry_price,  "Entry",  "#8ab4ff", LightweightCharts.LineStyle.Solid);
    addLevelLine(t.stop_price,   "Stop",   "#d96a78", LightweightCharts.LineStyle.Dashed);
    addLevelLine(t.target_price, "Target", "#4ec97a", LightweightCharts.LineStyle.Dashed);

    // Fire / exit markers. For 5m bars we use the exact fire_ts /
    // exit_ts (UNIX seconds). For daily we snap to the session date.
    const markers = [];
    if (t.fire_ts) {
      const firePt = currentTf === "daily"
        ? String(t.fire_ts).slice(0, 10)
        : Math.floor(new Date(t.fire_ts).getTime() / 1000);
      markers.push({
        time: firePt,
        position: "belowBar",
        color: "#8ab4ff",
        shape: "arrowUp",
        text: `FIRE ${fmt(t.entry_price, 2)}`,
      });
    }
    if (t.exit_ts) {
      const exitPt = currentTf === "daily"
        ? String(t.exit_ts).slice(0, 10)
        : Math.floor(new Date(t.exit_ts).getTime() / 1000);
      const win = (t.pct_return || 0) > 0;
      markers.push({
        time: exitPt,
        position: "aboveBar",
        color: win ? "#4ec97a" : "#d96a78",
        shape: "arrowDown",
        text: `EXIT ${esc(t.exit_reason || "")} ${fmt(t.exit_price, 2)}`,
      });
    }
    // Markers must be sorted ascending by time.
    markers.sort((a, b) => {
      const ta = typeof a.time === "string" ? a.time : Number(a.time);
      const tb = typeof b.time === "string" ? b.time : Number(b.time);
      if (ta < tb) return -1; if (ta > tb) return 1; return 0;
    });
    candleSeries.setMarkers(markers);

    $("#tdChartMeta").textContent = `${bars.length} bars · ${currentTf}`;
    chart.timeScale().fitContent();
  }

  // --- Metadata panel ------------------------------------------------
  function renderMeta(payload) {
    const t = payload.trade || {};
    const c = payload.candidate || {};
    const cmeta = c.meta || {};
    const side = (t.side || "").toLowerCase();
    const sideLabel = side === "call" ? "CALL" : side === "put" ? "PUT" : "—";
    const returnVal = t.pct_return;
    const win = (returnVal ?? 0) > 0;

    document.title = `${t.symbol || ""} ${sideLabel} · trade #${t.id || tradeId}`;
    $("#tdTitle").innerHTML =
      `${esc(t.symbol || "—")} <span class="td-side-title td-side-${side}">${sideLabel}</span>`;
    $("#tdSubtitle").innerHTML =
      `trade <b>#${t.id ?? tradeId}</b> · run #${t.run_id ?? "-"} · as-of ${esc(t.as_of_date || "-")}`;

    // Badges
    const sideBadge = $("#tdSideBadge");
    sideBadge.textContent = sideLabel;
    sideBadge.className = `td-side-badge td-side-${side}`;

    const exitBadge = $("#tdExitBadge");
    if (t.exit_reason) {
      exitBadge.textContent = t.exit_reason;
      const cls = t.exit_reason === "target" ? "win"
                : t.exit_reason === "stop"   ? "loss"
                : "neutral";
      exitBadge.className = `td-exit-badge td-exit-${cls}`;
    } else {
      exitBadge.textContent = "open";
      exitBadge.className = "td-exit-badge td-exit-neutral";
    }

    // Stats grid
    $("#tdSymbol").textContent = t.symbol || "—";

    const cur = payload.current_price;
    $("#tdCurrent").innerHTML = cur != null
      ? `<b>${fmt(cur, 2)}</b>`
      : "<span class='muted'>no bars cached</span>";

    $("#tdEntry").innerHTML  = `<b>${fmt(t.entry_price, 2)}</b>`;
    $("#tdStop").innerHTML   = `<b>${fmt(t.stop_price, 2)}</b>`;
    $("#tdTarget").innerHTML = `<b>${fmt(t.target_price, 2)}</b>`;
    $("#tdRR").innerHTML = payload.risk_reward != null
      ? `<b>${fmt(payload.risk_reward, 2)} : 1</b>`
      : "—";

    const score = c.score ?? cmeta.score;
    $("#tdScore").innerHTML = score != null ? `<b>${fmt(score, 1)}</b>` : "—";
    $("#tdProfile").innerHTML = t.profile
      ? `<b>${esc(t.profile)}</b>`
      : "—";

    const retEl = $("#tdReturn");
    retEl.innerHTML = returnVal != null
      ? `<b class="${win ? 'td-win' : 'td-loss'}">${fmtPct(returnVal, 2)}</b>`
      : "—";

    $("#tdAsOf").textContent = t.as_of_date || "—";
    $("#tdFire").textContent  = (t.fire_ts || "").replace("T", " ").slice(0, 16) || "—";
    $("#tdExit").textContent  = (t.exit_ts || "").replace("T", " ").slice(0, 16) || "—";
    $("#tdKind").textContent  = t.kind || "—";
    $("#tdBars").textContent  = t.holding_bars ?? "—";
    $("#tdRun").textContent   = t.run_id ?? "—";

    // Context details from scan.meta — trend, RSI, sector, ATR, etc.
    const ctxEl = $("#tdContext");
    const ctx = [];
    const push = (label, val) => {
      if (val === null || val === undefined || val === "") return;
      ctx.push(`<div><span class="muted">${esc(label)}</span> <b>${esc(String(val))}</b></div>`);
    };
    push("Sector ETF",  cmeta.sector_etf);
    push("Sector rank", cmeta.sector_rank != null ? `${cmeta.sector_rank}/${cmeta.sector_total ?? "-"}` : null);
    push("Trend",       cmeta.trend_label);
    push("RSI(14)",     cmeta.rsi != null ? fmt(cmeta.rsi, 1) : null);
    push("ATR",         c.atr != null ? fmt(c.atr, 2) : null);
    push("Level",       c.level != null ? fmt(c.level, 2) : null);
    push("Invalidation",c.invalidation_level != null ? fmt(c.invalidation_level, 2) : null);
    push("Target level",c.target_level != null ? fmt(c.target_level, 2) : null);
    push("IV rank",     cmeta.iv_rank != null ? fmt(cmeta.iv_rank, 1) : null);
    push("ADV (USD)",   cmeta.adv_usd != null ? Number(cmeta.adv_usd).toLocaleString() : null);
    push("Earnings days", cmeta.days_to_earnings);
    ctxEl.innerHTML = ctx.length ? ctx.join("") : '<div class="muted small">no extra context</div>';
  }

  // --- Prev / Next navigation ---------------------------------------
  function renderNav(payload) {
    const nav = payload.nav || {};
    const prevBtn = $("#tdPrevBtn");
    const nextBtn = $("#tdNextBtn");
    const pos = $("#tdNavPos");

    const go = (id) => {
      if (id == null) return;
      // Replace so the browser Back button steps out of the whole
      // trade-browsing session in one click instead of unwinding every
      // prev/next hop. Most users want "back to scanner", not
      // "back to trade #982".
      window.location.href = `/trade/${encodeURIComponent(id)}`;
    };

    if (nav.prev_id != null) {
      prevBtn.disabled = false;
      prevBtn.onclick = () => go(nav.prev_id);
    } else {
      prevBtn.disabled = true;
      prevBtn.onclick = null;
    }
    if (nav.next_id != null) {
      nextBtn.disabled = false;
      nextBtn.onclick = () => go(nav.next_id);
    } else {
      nextBtn.disabled = true;
      nextBtn.onclick = null;
    }
    if (nav.total_in_run) {
      pos.textContent = `${nav.position} / ${nav.total_in_run}`;
    } else {
      pos.textContent = "—";
    }

    // Arrow-key navigation for power users. Ignore when a form control
    // has focus so the keys keep working inside <input>/<select>.
    document.onkeydown = (e) => {
      const tag = (document.activeElement && document.activeElement.tagName) || "";
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (e.key === "ArrowLeft"  && nav.prev_id != null) { e.preventDefault(); go(nav.prev_id); }
      if (e.key === "ArrowRight" && nav.next_id != null) { e.preventDefault(); go(nav.next_id); }
    };
  }

  // --- TF tabs -------------------------------------------------------
  document.querySelectorAll(".td-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tf = btn.dataset.tf;
      if (tf === currentTf) return;
      currentTf = tf;
      document.querySelectorAll(".td-tab").forEach((b) =>
        b.classList.toggle("td-tab-active", b.dataset.tf === tf));
      if (lastPayload) renderChart(lastPayload);
    });
  });

  // --- Init ----------------------------------------------------------
  async function load() {
    try {
      const r = await fetch(`/api/backtest/trades/${tradeId}`);
      if (!r.ok) {
        $("#tdSubtitle").innerHTML =
          `<span class="td-loss">Unable to load trade ${tradeId} (HTTP ${r.status})</span>`;
        return;
      }
      const payload = await r.json();
      lastPayload = payload;
      initChart();
      renderMeta(payload);
      renderNav(payload);
      // Default timeframe: 5m if we have bars, else daily.
      if (!(payload.bars_5m || []).length && (payload.bars_daily || []).length) {
        currentTf = "daily";
        document.querySelectorAll(".td-tab").forEach((b) =>
          b.classList.toggle("td-tab-active", b.dataset.tf === "daily"));
      }
      renderChart(payload);
      $("#tdChartTitle").textContent =
        `${payload.trade.symbol} · ${(payload.trade.side || "").toUpperCase()} · ${payload.trade.profile || ""}`;
    } catch (e) {
      console.error("Failed to load trade detail:", e);
      $("#tdSubtitle").innerHTML =
        `<span class="td-loss">Error: ${esc(String(e))}</span>`;
    }
  }

  load();
})();
