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
  let chart, candleSeries, vwapSeries, upperBandSeries, lowerBandSeries;
  let ema9Series, ema21Series, volumeSeries, rsiSeries, atrSeries;
  let currentTf = "5s";
  // Cache the last payload so switching TF doesn't require a refetch.
  let lastPayload = null;
  // Reference-line handles for RSI 30/70 so we can clear them on redraw.
  let rsiRefLines = [];
  let hoverValuesByTime = new Map();
  // Drive right-scale autoscale from visible OHLC + overlays (fixes squashed Y-axis
  // after TF switches when v4 merges stale full-series extents).
  let lastScaleBars = [];
  let lastIndicators = [];
  let lastTradeForScale = {};
  // Y-axis must ignore the full series until the time scale has narrowed:
  // getVisibleLogicalRange() is often still "all bars" during setData, which
  // produced min/max across months (e.g. $0–$800) on 5m/15m trade-detail views.
  let lastRightScaleI0 = 0;
  let lastRightScaleI1 = 0;

  /** Indices for price-scale autoscale: prefer live viewport; avoid stale "all bars" range. */
  function rightScaleBarIndices() {
    const bars = lastScaleBars;
    const n = bars.length;
    if (!n) return { i0: 0, i1: 0 };
    const f0 = Math.max(0, Math.min(lastRightScaleI0, n - 1));
    const f1 = Math.max(f0, Math.min(lastRightScaleI1, n - 1));
    const fSpan = f1 - f0 + 1;
    if (!chart) return { i0: f0, i1: f1 };
    const vr = chart.timeScale().getVisibleLogicalRange();
    if (!vr || vr.from == null || vr.to == null) return { i0: f0, i1: f1 };
    const vi0 = Math.max(0, Math.min(n - 1, Math.floor(vr.from)));
    const vi1 = Math.max(vi0, Math.min(n - 1, Math.ceil(vr.to)));
    const vSpan = vi1 - vi0 + 1;
    // After setData, visible range can still span ~all bars while trade focus is tight — Y would
    // merge months of history (or unrelated scales) and squash intraday candles on 5m/15m.
    if (vSpan >= n * 0.75 && fSpan < n * 0.85 && vSpan > fSpan * 1.2) return { i0: f0, i1: f1 };
    return { i0: vi0, i1: vi1 };
  }

  /** Fractal swing highs / lows (local extrema); radius adapts to window length. */
  function swingHighLowEnvelope(bars, i0, i1) {
    const nWin = i1 - i0 + 1;
    const r = nWin >= 48 ? 4 : nWin >= 28 ? 3 : nWin >= 14 ? 2 : 1;
    const swingHighs = [];
    const swingLows = [];
    let absMin = Infinity;
    let absMax = -Infinity;
    const iLo = Math.max(i0, r);
    const iHi = Math.min(i1, bars.length - 1 - r);
    for (let i = i0; i <= i1; i++) {
      const b = bars[i];
      const lo = numOrNull(b.low);
      const hi = numOrNull(b.high);
      if (lo != null) absMin = Math.min(absMin, lo);
      if (hi != null) absMax = Math.max(absMax, hi);
    }
    for (let i = iLo; i <= iHi; i++) {
      const hi = numOrNull(bars[i].high);
      const lo = numOrNull(bars[i].low);
      if (hi == null || lo == null) continue;
      let isHigh = true;
      let isLow = true;
      for (let j = i - r; j <= i + r; j++) {
        if (j === i) continue;
        const hj = numOrNull(bars[j].high);
        const lj = numOrNull(bars[j].low);
        if (hj != null && hj > hi) isHigh = false;
        if (lj != null && lj < lo) isLow = false;
      }
      if (isHigh) swingHighs.push(hi);
      if (isLow) swingLows.push(lo);
    }
    return { swingHighs, swingLows, absMin, absMax, r };
  }

  function rightPaneAutoscaleProvider(original) {
    const bars = lastScaleBars;
    if (!bars || !bars.length) return original();

    const { i0: ri0, i1: ri1 } = rightScaleBarIndices();
    const i0 = ri0;
    const i1 = Math.max(i0, ri1);
    if (i1 < i0) return original();

    const env = swingHighLowEnvelope(bars, i0, i1);
    if (!Number.isFinite(env.absMin) || !Number.isFinite(env.absMax)) return original();

    const edgeL = [numOrNull(bars[i0].low), numOrNull(bars[i1].low)].filter((x) => x != null);
    const edgeH = [numOrNull(bars[i0].high), numOrNull(bars[i1].high)].filter((x) => x != null);
    let minP;
    let maxP;
    if (env.swingHighs.length >= 1 && env.swingLows.length >= 1) {
      // Y-axis from fractal swings; always include left/right bar wicks so edges are not clipped.
      minP = Math.min(Math.min(...env.swingLows), ...edgeL);
      maxP = Math.max(Math.max(...env.swingHighs), ...edgeH);
    } else {
      minP = env.absMin;
      maxP = env.absMax;
    }

    const t = lastTradeForScale || {};
    const bump = (v) => {
      const x = numOrNull(v);
      if (x != null && Number.isFinite(x)) {
        minP = Math.min(minP, x);
        maxP = Math.max(maxP, x);
      }
    };
    bump(t.entry_price);
    bump(t.stop_price);
    bump(t.target_price);

    if (!Number.isFinite(minP) || !Number.isFinite(maxP)) return original();

    const mid = (minP + maxP) / 2;
    const span = Math.max(maxP - minP, Math.abs(mid) * 1e-9);
    const pad = Math.max(span * 0.06, Math.abs(mid) * 1e-6);

    return {
      priceRange: {
        minValue: minP - pad,
        maxValue: maxP + pad,
      },
    };
  }

  function attachRightPaneAutoscale() {
    const opt = { autoscaleInfoProvider: rightPaneAutoscaleProvider };
    candleSeries.applyOptions(opt);
    vwapSeries.applyOptions(opt);
    upperBandSeries.applyOptions(opt);
    lowerBandSeries.applyOptions(opt);
    ema9Series.applyOptions(opt);
    ema21Series.applyOptions(opt);
  }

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
      leftPriceScale: {
        visible: true,
        borderColor: "rgba(255,255,255,0.1)",
      },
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
      priceScaleId: "right",
      priceLineVisible: false,
    });
    vwapSeries = chart.addLineSeries({
      color: "#e6d36f",
      lineWidth: 2,
      priceScaleId: "right",
      priceLineVisible: false,
      lastValueVisible: true,
      title: "VWAP",
    });
    upperBandSeries = chart.addLineSeries({
      color: "#7ec3ff",
      lineWidth: 1,
      lineStyle: LightweightCharts.LineStyle.Dashed,
      priceScaleId: "right",
      priceLineVisible: false,
      lastValueVisible: true,
      title: "Upper band",
    });
    lowerBandSeries = chart.addLineSeries({
      color: "#7ec3ff",
      lineWidth: 1,
      lineStyle: LightweightCharts.LineStyle.Dashed,
      priceScaleId: "right",
      priceLineVisible: false,
      lastValueVisible: true,
      title: "Lower band",
    });
    ema9Series = chart.addLineSeries({
      color: "#c084fc",
      lineWidth: 1,
      priceScaleId: "right",
      priceLineVisible: false,
      lastValueVisible: true,
      title: "EMA 9",
    });
    ema21Series = chart.addLineSeries({
      color: "#fb7185",
      lineWidth: 1,
      priceScaleId: "right",
      priceLineVisible: false,
      lastValueVisible: true,
      title: "EMA 21",
    });
    // RSI / ATR — left scales only (0–100 and ~0–5) so they never share the $ price axis.
    rsiSeries = chart.addLineSeries({
      color: "#f5b342",
      lineWidth: 1,
      priceScaleId: "lrsi",
      priceLineVisible: false,
      lastValueVisible: true,
      title: "RSI(14)",
      priceFormat: { type: "price", precision: 0, minMove: 0.1 },
    });
    atrSeries = chart.addLineSeries({
      color: "#7ecbff",
      lineWidth: 1,
      priceScaleId: "latr",
      priceLineVisible: false,
      lastValueVisible: true,
      title: "ATR(14)",
      priceFormat: { type: "price", precision: 3, minMove: 0.001 },
    });
    volumeSeries = chart.addHistogramSeries({
      priceFormat: { type: "volume" },
      priceScaleId: "vol",
      color: "rgba(255,255,255,0.25)",
    });
    // Vertical layout (fractions of the pane height). Price on the right; RSI/ATR on
    // the left with their own numeric axes so ranges never merge with OHLC.
    //   price : 0.00 .. 0.55
    //   lrsi  : 0.57 .. 0.72
    //   latr  : 0.74 .. 0.86
    //   volume: 0.88 .. 1.00
    chart.priceScale("right").applyOptions({
      scaleMargins: { top: 0.02, bottom: 0.45 },
    });
    chart.priceScale("lrsi").applyOptions({
      scaleMargins: { top: 0.57, bottom: 0.28 },
      borderColor: "rgba(255,255,255,0.1)",
    });
    chart.priceScale("latr").applyOptions({
      scaleMargins: { top: 0.74, bottom: 0.14 },
      borderColor: "rgba(255,255,255,0.1)",
    });
    chart.priceScale("vol").applyOptions({
      scaleMargins: { top: 0.88, bottom: 0 },
    });
    chart.timeScale().subscribeVisibleLogicalRangeChange(() => {
      refitPriceScales();
    });
    chart.subscribeCrosshairMove(updateHoverReadout);
    attachRightPaneAutoscale();
  }

  // --- Indicators (computed client-side from the bar array) ---------
  function computeRSI(closes, period = 14) {
    const out = new Array(closes.length).fill(null);
    if (closes.length < period + 1) return out;
    let gain = 0, loss = 0;
    for (let i = 1; i <= period; i++) {
      const d = closes[i] - closes[i - 1];
      if (d >= 0) gain += d; else loss -= d;
    }
    let avgG = gain / period;
    let avgL = loss / period;
    out[period] = avgL === 0 ? (avgG === 0 ? 50 : 100)
                             : 100 - 100 / (1 + avgG / avgL);
    for (let i = period + 1; i < closes.length; i++) {
      const d = closes[i] - closes[i - 1];
      const g = d > 0 ? d : 0;
      const l = d < 0 ? -d : 0;
      avgG = (avgG * (period - 1) + g) / period;
      avgL = (avgL * (period - 1) + l) / period;
      out[i] = avgL === 0 ? (avgG === 0 ? 50 : 100)
                          : 100 - 100 / (1 + avgG / avgL);
    }
    return out;
  }

  function computeATR(bars, period = 14) {
    const out = new Array(bars.length).fill(null);
    if (bars.length < period + 1) return out;
    const tr = new Array(bars.length).fill(0);
    for (let i = 1; i < bars.length; i++) {
      const h = bars[i].high, l = bars[i].low, pc = bars[i - 1].close;
      if (h == null || l == null || pc == null) { tr[i] = 0; continue; }
      tr[i] = Math.max(h - l, Math.abs(h - pc), Math.abs(l - pc));
    }
    let sum = 0;
    for (let i = 1; i <= period; i++) sum += tr[i];
    let cur = sum / period;
    out[period] = cur;
    for (let i = period + 1; i < bars.length; i++) {
      cur = (cur * (period - 1) + tr[i]) / period;
      out[i] = cur;
    }
    return out;
  }

  function numOrNull(v) {
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }

  function barSessionKey(b) {
    if (b.session) return String(b.session);
    if (typeof b.time === "string") return b.time.slice(0, 10);
    const t = Number(b.time);
    return Number.isFinite(t)
      ? new Date(t * 1000).toISOString().slice(0, 10)
      : "";
  }

  function computeDecisionIndicators(bars) {
    let session = null;
    let volSum = 0, pvSum = 0, p2vSum = 0;
    let ema9 = null, ema21 = null;
    const seed9 = [], seed21 = [];
    const alpha9 = 2 / (9 + 1);
    const alpha21 = 2 / (21 + 1);

    return bars.map((b) => {
      const key = barSessionKey(b);
      if (key !== session) {
        session = key;
        volSum = 0; pvSum = 0; p2vSum = 0;
        ema9 = null; ema21 = null;
        seed9.length = 0; seed21.length = 0;
      }

      const high = numOrNull(b.high);
      const low = numOrNull(b.low);
      const close = numOrNull(b.close);
      const volume = numOrNull(b.volume) ?? 0;

      let fallbackVwap = null;
      let fallbackUpper = null;
      let fallbackLower = null;
      if (high != null && low != null && close != null) {
        const source = (high + low + close) / 3;
        const weight = volume > 0 ? volume : 1;
        volSum += weight;
        pvSum += source * weight;
        p2vSum += source * source * weight;
        fallbackVwap = pvSum / Math.max(volSum, 1e-9);
        const variance = Math.max((p2vSum / Math.max(volSum, 1e-9)) - fallbackVwap * fallbackVwap, 0);
        const stdev = Math.sqrt(variance);
        fallbackUpper = fallbackVwap + stdev;
        fallbackLower = fallbackVwap - stdev;
      }

      if (close != null) {
        if (ema9 == null) {
          seed9.push(close);
          if (seed9.length >= 9) ema9 = seed9.reduce((a, x) => a + x, 0) / seed9.length;
        } else {
          ema9 = alpha9 * close + (1 - alpha9) * ema9;
        }
        if (ema21 == null) {
          seed21.push(close);
          if (seed21.length >= 21) ema21 = seed21.reduce((a, x) => a + x, 0) / seed21.length;
        } else {
          ema21 = alpha21 * close + (1 - alpha21) * ema21;
        }
      }

      const vwap = numOrNull(b.vwap) ?? fallbackVwap;
      return {
        time: b.time,
        vwap,
        upper: numOrNull(b.upper) ?? fallbackUpper,
        lower: numOrNull(b.lower) ?? fallbackLower,
        ema9: numOrNull(b.ema9) ?? ema9,
        ema21: numOrNull(b.ema21) ?? ema21,
      };
    });
  }

  function lineData(indicators, field) {
    return indicators
      .filter((b) => b[field] !== null && b[field] !== undefined && Number.isFinite(Number(b[field])))
      .map((b) => ({ time: b.time, value: Number(b[field]) }));
  }

  function chartTimeKey(time) {
    if (time === null || time === undefined) return "";
    if (typeof time === "string" || typeof time === "number") return String(time);
    if (typeof time === "object" && time.year && time.month && time.day) {
      const m = String(time.month).padStart(2, "0");
      const d = String(time.day).padStart(2, "0");
      return `${time.year}-${m}-${d}`;
    }
    return String(time);
  }

  function formatChartTime(time) {
    if (time === null || time === undefined) return "-";
    if (typeof time === "string") return time;
    if (typeof time === "object" && time.year && time.month && time.day) {
      const m = String(time.month).padStart(2, "0");
      const d = String(time.day).padStart(2, "0");
      return `${time.year}-${m}-${d}`;
    }
    const n = Number(time);
    if (!Number.isFinite(n)) return String(time);
    return new Date(n * 1000).toLocaleString(undefined, {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: currentTf === "5s" ? "2-digit" : undefined,
    });
  }

  function seriesValue(param, series) {
    if (!param || !param.seriesData || !series) return null;
    const point = param.seriesData.get(series);
    if (point == null) return null;
    if (point.value !== undefined) return Number(point.value);
    return null;
  }

  function updateHoverReadout(param) {
    const el = $("#tdChartHover");
    if (!el) return;
    if (!param || param.time === undefined) {
      el.textContent = "hover for OHLC / RSI / ATR";
      return;
    }
    const key = chartTimeKey(param.time);
    const saved = hoverValuesByTime.get(key) || {};
    const candle = param.seriesData?.get(candleSeries) || saved;
    const rsi = seriesValue(param, rsiSeries) ?? saved.rsi;
    const atr = seriesValue(param, atrSeries) ?? saved.atr;
    const o = candle.open ?? saved.open;
    const h = candle.high ?? saved.high;
    const l = candle.low ?? saved.low;
    const c = candle.close ?? saved.close;
    el.textContent = [
      formatChartTime(param.time),
      `O ${fmt(o, 2)}`,
      `H ${fmt(h, 2)}`,
      `L ${fmt(l, 2)}`,
      `C ${fmt(c, 2)}`,
      `RSI ${fmt(rsi, 1)}`,
      `ATR ${fmt(atr, 3)}`,
    ].join(" | ");
  }

  function timestampSeconds(value) {
    if (value === null || value === undefined || value === "") return null;
    const n = Number(value);
    if (Number.isFinite(n)) return n;
    const ms = Date.parse(String(value));
    return Number.isFinite(ms) ? Math.floor(ms / 1000) : null;
  }

  // Bucket size in seconds for each rendered timeframe. Used to align
  // marker timestamps to the underlying bar's time key — Lightweight
  // Charts requires marker.time to exactly match a bar.time.
  function timeframeBucketSeconds(tf) {
    if (tf === "5s") return 5;
    if (tf === "1m") return 60;
    if (tf === "5m") return 300;
    if (tf === "15m") return 900;
    return 60;
  }

  // Align trade timestamps to chart ``bar.time`` keys (markers must match
  // exactly). See ``app.py`` api_trade_detail:
  // - 1m / 5s JSON uses BAR CLOSE times (bucket end): ts_start + 1m / +5s.
  // - 5m / 15m uses the cached dataframe index (BAR OPEN / left edge).
  // Using floor for 1m was wrong: it snapped to minute *start*, one candle
  // behind the OHLC the API attaches to ``time``.
  function bucketTime(value, tf) {
    if (value == null) return null;
    if (tf === "daily") return String(value).slice(0, 10);
    const seconds = timestampSeconds(value);
    if (seconds == null) return null;
    const bucket = timeframeBucketSeconds(tf);
    if (tf === "1m" || tf === "5s") {
      return Math.ceil(seconds / bucket) * bucket;
    }
    return Math.floor(seconds / bucket) * bucket;
  }

  // If rounding misses a session gap, snap to the nearest real bar time.
  function snapMarkerTime(raw, tf, bars) {
    const aligned = bucketTime(raw, tf);
    if (aligned == null) return null;
    if (tf === "daily") return aligned;
    if (!bars.length) return aligned;
    const want = timestampSeconds(aligned);
    if (want == null) return aligned;
    for (const b of bars) {
      const t = timestampSeconds(b.time);
      if (t === want) return b.time;
    }
    const evt = timestampSeconds(raw) ?? want;
    let best = bars[0].time;
    let bestD = Infinity;
    for (const b of bars) {
      const t = timestampSeconds(b.time);
      if (t == null) continue;
      const d = Math.abs(t - evt);
      if (d < bestD) {
        bestD = d;
        best = b.time;
      }
    }
    return best;
  }

  function nearestBarIndex(bars, seconds, preferAfter = true) {
    if (!bars.length || seconds == null) return null;
    let best = 0;
    let bestDelta = Infinity;
    for (let i = 0; i < bars.length; i++) {
      const t = timestampSeconds(bars[i].time);
      if (t == null) continue;
      if (preferAfter && t >= seconds) return i;
      const delta = Math.abs(t - seconds);
      if (delta < bestDelta) {
        best = i;
        bestDelta = delta;
      }
    }
    return best;
  }

  /** Bar index that contains fire/exit for this TF (see bucketTime comment). */
  function eventAnchorBarIndex(bars, seconds, tf) {
    if (!bars.length || seconds == null) return null;
    // 5m / 15m bar.time = bucket OPEN (left edge). Event during [t, t+bucket) belongs on that bar.
    if (tf === "5m" || tf === "15m") {
      let idx = 0;
      for (let i = 0; i < bars.length; i++) {
        const t = timestampSeconds(bars[i].time);
        if (t == null) continue;
        if (t <= seconds) idx = i;
        else break;
      }
      return idx;
    }
    // 5s / 1m: bar.time = bucket CLOSE (right edge). First bar with time >= event.
    return nearestBarIndex(bars, seconds, true);
  }

  function tradeFocusPadding(tf) {
    if (tf === "5s") return { before: 60, after: 60, fallbackAfter: 180, minVisible: 80, maxVisible: 180 };
    if (tf === "1m") return { before: 45, after: 20, fallbackAfter: 60, minVisible: 50, maxVisible: 100 };
    if (tf === "5m") return { before: 20, after: 10, fallbackAfter: 20, minVisible: 22, maxVisible: 48 };
    if (tf === "15m") return { before: 10, after: 6, fallbackAfter: 10, minVisible: 14, maxVisible: 28 };
    if (tf === "daily") return { before: 45, after: 20, fallbackAfter: 20, minVisible: 60, maxVisible: 90 };
    return { before: 30, after: 15, fallbackAfter: 30, minVisible: 30, maxVisible: 80 };
  }

  /** Same window as the time-axis zoom; indices drive right-scale autoscale. */
  function computeTradeFocusWindow(bars, payload, tf) {
    const n = bars.length;
    const full = () => ({ fitContent: true, from: null, to: null, i0: 0, i1: Math.max(0, n - 1) });
    if (!n) return { fitContent: true, from: null, to: null, i0: 0, i1: 0 };

    const t = payload.trade || {};
    const fireSec = timestampSeconds(t.fire_ts);
    if (fireSec == null) return full();

    const pad = tradeFocusPadding(tf);
    const fireIdx = eventAnchorBarIndex(bars, fireSec, tf);
    if (fireIdx == null) return full();

    const exitSec = timestampSeconds(t.exit_ts);
    const exitIdx = exitSec == null ? null : eventAnchorBarIndex(bars, exitSec, tf);

    const anchorEnd = exitIdx == null
      ? Math.min(n - 1, fireIdx + pad.fallbackAfter)
      : Math.max(fireIdx, exitIdx);
    let from = Math.max(0, fireIdx - pad.before) - 0.5;
    let to = Math.min(n - 1, anchorEnd + pad.after) + 0.5;
    if (to - from > pad.maxVisible) {
      const after = Math.max(pad.after, pad.maxVisible - pad.before);
      to = Math.min(n - 1, fireIdx + after) + 0.5;
      from = Math.max(0, Math.min(fireIdx - pad.before, to - pad.maxVisible)) - 0.5;
    }
    if (to - from < pad.minVisible && n > pad.minVisible) {
      const missing = pad.minVisible - (to - from);
      from = Math.max(0, from - missing * 0.6);
      to = Math.min(n - 1, to + missing * 0.4);
    }

    let i0 = Math.max(0, Math.ceil(from));
    let i1 = Math.min(n - 1, Math.floor(to));
    if (i1 < i0) i1 = Math.min(n - 1, i0);

    return { fitContent: false, from, to, i0, i1 };
  }

  function applyTradeFocusWindow(fw) {
    const timeScale = chart.timeScale();
    if (!lastScaleBars.length) return;

    if (fw.fitContent) {
      timeScale.fitContent();
    } else {
      timeScale.setVisibleLogicalRange({ from: fw.from, to: fw.to });
    }

    requestAnimationFrame(() => {
      requestAnimationFrame(() => refitPriceScales());
    });
  }

  function refitPriceScales() {
    if (!chart) return;
    for (const id of ["right", "lrsi", "latr", "vol"]) {
      try {
        chart.priceScale(id).applyOptions({ autoScale: true });
      } catch (_) {
        /* a scale may not exist (e.g. before its series is set) */
      }
    }
  }

  function barsForTimeframe(payload, tf) {
    if (tf === "daily") return payload.bars_daily || [];
    if (tf === "5s") return payload.bars_5s || [];
    if (tf === "1m") return payload.bars_1m || [];
    if (tf === "15m") return payload.bars_15m || [];
    return payload.bars_5m || [];
  }

  function timeframeLabel(tf) {
    if (tf === "1m") return "1m setup";
    if (tf === "5m") return "5m intraday";
    if (tf === "15m") return "15m macro";
    return tf;
  }

  function timeframeSource(payload, tf) {
    if (tf === "1m" && payload.bars_1m_source) return ` - ${payload.bars_1m_source}`;
    if (tf === "15m" && payload.bars_15m_source) return ` - ${payload.bars_15m_source}`;
    return "";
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

  function clearRsiRefLines() {
    if (!rsiSeries) return;
    rsiRefLines.forEach((h) => {
      try { rsiSeries.removePriceLine(h); } catch (_) {}
    });
    rsiRefLines = [];
  }

  function renderChart(payload) {
    const bars = barsForTimeframe(payload, currentTf);
    lastScaleBars = bars;
    lastTradeForScale = payload.trade || {};
    if (!bars.length) {
      lastIndicators = [];
      lastRightScaleI0 = 0;
      lastRightScaleI1 = 0;
      $("#tdChartMeta").textContent = currentTf === "daily"
        ? "no daily bars cached for this symbol"
        : currentTf === "5s"
          ? "no 5s bars cached for this trade window"
          : currentTf === "1m"
            ? "no 1m setup bars cached for this trade window"
            : currentTf === "15m"
              ? "no 15m macro bars cached for this symbol"
              : "no 5m bars cached for this symbol";
      candleSeries.setData([]);
      vwapSeries.setData([]);
      upperBandSeries.setData([]);
      lowerBandSeries.setData([]);
      ema9Series.setData([]);
      ema21Series.setData([]);
      volumeSeries.setData([]);
      rsiSeries.setData([]);
      atrSeries.setData([]);
      clearRsiRefLines();
      clearOverlays();
      hoverValuesByTime = new Map();
      const hoverEl = $("#tdChartHover");
      if (hoverEl) hoverEl.textContent = "";
      return;
    }
    chart.applyOptions({
      timeScale: {
        timeVisible: currentTf !== "daily",
        secondsVisible: currentTf === "5s",
      },
    });

    const focusWin = computeTradeFocusWindow(bars, payload, currentTf);
    lastRightScaleI0 = focusWin.i0;
    lastRightScaleI1 = focusWin.i1;

    const decisionIndicators = currentTf === "daily" ? [] : computeDecisionIndicators(bars);
    lastIndicators = decisionIndicators;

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
    vwapSeries.setData(lineData(decisionIndicators, "vwap"));
    upperBandSeries.setData(lineData(decisionIndicators, "upper"));
    lowerBandSeries.setData(lineData(decisionIndicators, "lower"));
    ema9Series.setData(lineData(decisionIndicators, "ema9"));
    ema21Series.setData(lineData(decisionIndicators, "ema21"));
    volumeSeries.setData(volumes);

    // RSI / ATR series (computed from the same candle array so they
    // stay aligned across TF switches).
    const closes = bars.map((b) => Number(b.close));
    const rsiVals = computeRSI(closes, 14);
    const atrVals = computeATR(bars, 14);
    const rsiData = [];
    const atrData = [];
    hoverValuesByTime = new Map();
    for (let i = 0; i < bars.length; i++) {
      if (rsiVals[i] != null && Number.isFinite(rsiVals[i])) {
        rsiData.push({ time: bars[i].time, value: rsiVals[i] });
      }
      if (atrVals[i] != null && Number.isFinite(atrVals[i])) {
        atrData.push({ time: bars[i].time, value: atrVals[i] });
      }
      hoverValuesByTime.set(chartTimeKey(bars[i].time), {
        open: bars[i].open,
        high: bars[i].high,
        low: bars[i].low,
        close: bars[i].close,
        rsi: rsiVals[i],
        atr: atrVals[i],
      });
    }
    rsiSeries.setData(rsiData);
    atrSeries.setData(atrData);

    // RSI 30 / 70 reference lines — repaint on every redraw so they
    // survive TF switches.
    clearRsiRefLines();
    rsiRefLines.push(rsiSeries.createPriceLine({
      price: 70, color: "rgba(217,106,120,0.45)", lineWidth: 1,
      lineStyle: LightweightCharts.LineStyle.Dotted,
      axisLabelVisible: true, title: "70",
    }));
    rsiRefLines.push(rsiSeries.createPriceLine({
      price: 30, color: "rgba(78,201,122,0.45)", lineWidth: 1,
      lineStyle: LightweightCharts.LineStyle.Dotted,
      axisLabelVisible: true, title: "30",
    }));

    clearOverlays();
    const t = payload.trade || {};
    addLevelLine(t.entry_price,  "Entry",  "#8ab4ff", LightweightCharts.LineStyle.Solid);
    addLevelLine(t.stop_price,   "Stop",   "#d96a78", LightweightCharts.LineStyle.Dashed);
    addLevelLine(t.target_price, "Target", "#4ec97a", LightweightCharts.LineStyle.Dashed);

    // Fire / exit markers: times must match a bar's ``time`` field.
    // 1m/5s use bar-close keys; 5m/15m use bar-open keys (see bucketTime).
    const markers = [];
    if (t.fire_ts) {
      markers.push({
        time: snapMarkerTime(t.fire_ts, currentTf, bars),
        position: "belowBar",
        color: "#8ab4ff",
        shape: "arrowUp",
        text: `FIRE ${fmt(t.entry_price, 2)}`,
      });
    }
    if (t.exit_ts) {
      const win = (t.pct_return || 0) > 0;
      markers.push({
        time: snapMarkerTime(t.exit_ts, currentTf, bars),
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

    const simTf = payload.exit_sim_timeframe;
    const simHint =
      simTf && currentTf === "1m" && simTf !== "1m"
        ? ` · exit logic on ${simTf} bars`
        : "";
    $("#tdChartMeta").textContent =
      `${bars.length} bars - ${timeframeLabel(currentTf)}${timeframeSource(payload, currentTf)}${simHint}`;
    const hoverEl = $("#tdChartHover");
    if (hoverEl) hoverEl.textContent = "hover for OHLC / RSI / ATR";
    applyTradeFocusWindow(focusWin);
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

    // RSI / ATR — promoted from the collapsed Context block to the
    // primary stats grid since users want them at-a-glance.
    $("#tdRSI").textContent = cmeta.rsi != null ? fmt(cmeta.rsi, 1) : "—";
    $("#tdATR").textContent = c.atr     != null ? fmt(c.atr, 2)   : "—";

    // Context details from scan.meta — trend, sector, IV, etc.
    const ctxEl = $("#tdContext");
    const ctx = [];
    const push = (label, val) => {
      if (val === null || val === undefined || val === "") return;
      ctx.push(`<div><span class="muted">${esc(label)}</span> <b>${esc(String(val))}</b></div>`);
    };
    push("Sector ETF",  cmeta.sector_etf);
    push("Sector rank", cmeta.sector_rank != null ? `${cmeta.sector_rank}/${cmeta.sector_total ?? "-"}` : null);
    push("Trend",       cmeta.trend_label);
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
      // Default timeframe: the 1m VWAP strategies trigger on closed 1m
      // candles, while 5s remains useful for exit replay detail.
      const profile = String(payload.trade?.profile || "");
      const prefers1m = (
        profile === "vwap_band_reversal"
        || profile === "vwap_trend_continuation"
        || profile === "vwap_trend_start"
      );
      if (prefers1m && (payload.bars_1m || []).length) {
        currentTf = "1m";
      } else if ((payload.bars_5s || []).length) {
        currentTf = "5s";
      } else if ((payload.bars_1m || []).length) {
        currentTf = "1m";
      } else if ((payload.bars_5m || []).length) {
        currentTf = "5m";
      } else if ((payload.bars_15m || []).length) {
        currentTf = "15m";
      } else if ((payload.bars_daily || []).length) {
        currentTf = "daily";
      }
      document.querySelectorAll(".td-tab").forEach((b) =>
        b.classList.toggle("td-tab-active", b.dataset.tf === currentTf));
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
