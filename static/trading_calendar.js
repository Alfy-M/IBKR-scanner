(function () {
  const MONTH_NAMES = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
  ];
  const DOW = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

  let viewYear = new Date().getFullYear();
  let viewMonth = new Date().getMonth() + 1;
  let dayMap = {};
  let selectedIso = null;

  const $ = (id) => document.getElementById(id);

  function fmtUsd(n) {
    const x = Number(n);
    if (!Number.isFinite(x)) return "-";
    const sign = x < 0 ? "-" : "";
    return `${sign}$${Math.abs(x).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }

  function fmtPct(n) {
    const x = Number(n);
    if (!Number.isFinite(x)) return "-";
    const sign = x > 0 ? "+" : x < 0 ? "-" : "";
    return `${sign}${Math.abs(x).toLocaleString(undefined, { minimumFractionDigits: 1, maximumFractionDigits: 1 })}%`;
  }

  function isoDate(y, m, d) {
    return `${y}-${String(m).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
  }

  async function fetchCalendar(y, m) {
    const res = await fetch(`/api/scalper/trades/calendar?year=${y}&month=${m}`);
    if (!res.ok) throw new Error(await res.text());
    return res.json();
  }

  async function fetchDay(dateIso) {
    const res = await fetch(`/api/scalper/trades/day?date=${encodeURIComponent(dateIso)}`);
    if (!res.ok) throw new Error(await res.text());
    return res.json();
  }

  function renderGrid() {
    const wrap = $("tcGridWrap");
    const y = viewYear;
    const mo = viewMonth;
    const dim = new Date(y, mo, 0).getDate();
    const firstDow = new Date(y, mo - 1, 1).getDay();

    $("tcTitle").textContent = `${MONTH_NAMES[mo - 1]} ${y}`;

    const rows = [];
    rows.push("<table class='tc-cal'><thead><tr>");
    DOW.forEach((h) => {
      rows.push(`<th>${h}</th>`);
    });
    rows.push("</tr></thead><tbody>");

    let cells = [];
    for (let i = 0; i < firstDow; i += 1) cells.push(null);
    for (let d = 1; d <= dim; d += 1) cells.push(d);
    while (cells.length % 7 !== 0) cells.push(null);

    for (let r = 0; r < cells.length / 7; r += 1) {
      rows.push("<tr>");
      for (let c = 0; c < 7; c += 1) {
        const d = cells[r * 7 + c];
        if (d == null) {
          rows.push("<td class='tc-out'><div class='tc-cell-inner'></div></td>");
          continue;
        }
        const iso = isoDate(y, mo, d);
        const info = dayMap[iso];
        const has = info && (info.trades > 0 || Number(info.pnl) !== 0);
        const pnl = info ? Number(info.pnl) : 0;
        const n = info ? Number(info.trades) : 0;
        const avgRet = info ? Number(info.avg_return_pct) : NaN;
        const pnlCls = !has ? "" : pnl >= 0 ? "pos" : "neg";
        const retCls = !Number.isFinite(avgRet) ? "" : avgRet >= 0 ? "pos" : "neg";
        const sel = selectedIso === iso ? " tc-selected" : "";
        const dataCls = has ? " tc-has-data" : "";
        rows.push(`<td class='tc-day${dataCls}${sel}' data-iso='${iso}'>`);
        rows.push("<div class='tc-cell-inner'>");
        rows.push(`<span class='tc-day-num'>${d}</span>`);
        if (has) {
          rows.push(`<span class='tc-day-pnl ${pnlCls}'>${fmtUsd(pnl)}</span>`);
          if (Number.isFinite(avgRet)) {
            rows.push(`<span class='tc-day-return ${retCls}'>avg ${fmtPct(avgRet)}</span>`);
          }
          rows.push(`<span class='tc-day-n'>${n} trade${n === 1 ? "" : "s"}</span>`);
        } else {
          rows.push("<span class='tc-day-pnl tc-muted'>-</span>");
        }
        rows.push("</div></td>");
      }
      rows.push("</tr>");
    }
    rows.push("</tbody></table>");
    wrap.innerHTML = rows.join("");

    wrap.querySelectorAll("td.tc-day[data-iso]").forEach((td) => {
      td.addEventListener("click", () => {
        const iso = td.getAttribute("data-iso");
        if (!iso) return;
        selectDay(iso);
      });
    });
  }

  async function selectDay(iso) {
    selectedIso = iso;
    renderGrid();
    const detail = $("tcDetail");
    const title = $("tcDetailTitle");
    const body = $("tcDetailBody");
    detail.hidden = false;
    title.textContent = `Trades - ${iso}`;
    body.innerHTML = "<div class='tc-loading'>Loading...</div>";

    try {
      const data = await fetchDay(iso);
      const trades = data.trades || [];
      if (!trades.length) {
        body.innerHTML = "<div class='tc-empty-day'>No trades found for this date.</div>";
        return;
      }
      const head = "<tr><th>Contract</th><th>Side</th><th>Strategy</th><th class='right'>P&amp;L</th><th class='right'>Ret %</th><th>Exit</th><th class='mono'>Close</th></tr>";
      const rows = trades.map((t) => {
        const side = String(t.direction || "");
        const manual = t.manual ? " - manual" : "";
        const strat = `${escapeHtml(String(t.strategy || "-"))}${manual}`;
        const pnl = Number(t.realized_pnl_usd);
        const ret = Number(t.return_pct);
        const pCls = pnl >= 0 ? "pos" : "neg";
        const rCls = !Number.isFinite(ret) ? "muted" : ret >= 0 ? "pos" : "neg";
        const tid = t.id != null && t.id !== "" ? String(t.id) : "";
        const href = tid ? `/scalper/trade/${encodeURIComponent(tid)}` : "";
        const hrefAttr = href ? ` data-trade-href="${escapeAttr(href)}"` : "";
        return `<tr class="tc-trade-row"${hrefAttr} tabindex="0" role="link">
          <td>${escapeHtml(String(t.contract_label || t.id))}</td>
          <td><span class="${side === "LONG" ? "long" : "short"}">${escapeHtml(side)}</span></td>
          <td>${strat}</td>
          <td class="right ${pCls} mono">${fmtUsd(pnl)}</td>
          <td class="right ${rCls} mono">${fmtPct(ret)}</td>
          <td>${escapeHtml(String(t.close_reason || "-"))}</td>
          <td class="mono muted small">${escapeHtml(String(t.close_ts || t.entry_ts || "-").slice(0, 19))}</td>
        </tr>`;
      });
      body.innerHTML = `<table class='tbl tc-table'><thead>${head}</thead><tbody>${rows.join("")}</tbody></table>`;
      body.querySelectorAll("tr.tc-trade-row[data-trade-href]").forEach((tr) => {
        tr.addEventListener("click", () => {
          const h = tr.getAttribute("data-trade-href");
          if (h) window.location.assign(h);
        });
        tr.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            const h = tr.getAttribute("data-trade-href");
            if (h) window.location.assign(h);
          }
        });
      });
    } catch (e) {
      body.innerHTML = `<div class='tc-empty-day'>${escapeHtml(String(e.message || e))}</div>`;
    }
  }

  function escapeHtml(s) {
    return String(s)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }

  function escapeAttr(s) {
    return String(s)
      .replaceAll("&", "&amp;")
      .replaceAll('"', "&quot;");
  }

  async function loadMonth() {
    $("tcGridWrap").innerHTML = "<div class='tc-loading'>Loading calendar...</div>";
    $("tcPersistHint").textContent = "";
    try {
      const data = await fetchCalendar(viewYear, viewMonth);
      dayMap = data.days || {};
      if (data.persisted === false) {
        $("tcPersistHint").textContent =
          "Persistence is off - calendar will stay empty until scalper SQLite store is enabled.";
      } else {
        $("tcPersistHint").textContent =
          "Totals use stored closed trades. Days before close_ts was added fall back to entry date.";
      }
      renderGrid();
    } catch (e) {
      $("tcGridWrap").innerHTML = `<div class='tc-empty-day'>${escapeHtml(String(e.message || e))}</div>`;
    }
  }

  $("tcPrev").addEventListener("click", () => {
    viewMonth -= 1;
    if (viewMonth < 1) {
      viewMonth = 12;
      viewYear -= 1;
    }
    selectedIso = null;
    loadMonth();
  });

  $("tcNext").addEventListener("click", () => {
    viewMonth += 1;
    if (viewMonth > 12) {
      viewMonth = 1;
      viewYear += 1;
    }
    selectedIso = null;
    loadMonth();
  });

  $("tcToday").addEventListener("click", () => {
    const now = new Date();
    viewYear = now.getFullYear();
    viewMonth = now.getMonth() + 1;
    selectedIso = null;
    loadMonth();
  });

  loadMonth();
})();
