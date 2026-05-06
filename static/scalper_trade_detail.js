(function () {
  const pid = document.body?.dataset?.positionId?.trim() || "";

  function esc(s) {
    return String(s)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;");
  }

  function fmtUsd(n) {
    const x = Number(n);
    if (!Number.isFinite(x)) return "—";
    const sign = x < 0 ? "−" : "";
    return `${sign}$${Math.abs(x).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }

  function fmtNum(n) {
    const x = Number(n);
    if (!Number.isFinite(x)) return "—";
    return x.toLocaleString(undefined, { maximumFractionDigits: 4 });
  }

  function row(label, valueHtml) {
    return `<tr><th>${esc(label)}</th><td>${valueHtml}</td></tr>`;
  }

  function render(c) {
    const contract = c.contract || {};
    const contrLine = [contract.expiry, contract.strike, contract.right]
      .filter((x) => x != null && x !== "")
      .join(" ");
    const pnl = Number(c.realized_pnl_usd);
    const pnlCls = !Number.isFinite(pnl) ? "" : pnl >= 0 ? "pos" : "neg";
    const manual = c.manual ? "yes" : "no";
    const closed = c.closed ? "yes" : "no";

    const body = [
      row("Contract", esc(contrLine || "—")),
      row("Strategy", esc(String(c.strategy || "—"))),
      row("Direction", `<span class="${String(c.direction) === "LONG" ? "long" : "short"}">${esc(String(c.direction || "—"))}</span>`),
      row("Manual", esc(manual)),
      row("Closed", esc(closed)),
      row("Entry (SPY)", `<span class="num">${fmtNum(c.underlying_at_entry)}</span>`),
      row("Stop / TP (SPY)", `<span class="num">${fmtNum(c.underlying_stop)}</span> / <span class="num">${fmtNum(c.underlying_target1)}</span>`),
      row("Initial R", `<span class="num">${fmtNum(c.initial_R)}</span>`),
      row("Option entry", `<span class="num">${fmtNum(c.entry_fill_price)}</span>`),
      row("Qty (init → open at snapshot)", `${esc(String(c.qty_initial ?? "—"))} → ${esc(String(c.qty_open ?? "—"))}`),
      row("Entry time", esc(String(c.entry_ts || "—").slice(0, 19))),
      row("Close time", esc(String(c.close_ts || "—").slice(0, 19))),
      row("Exit reason", esc(String(c.close_reason || "—"))),
      row("Realized P&amp;L", `<span class="num ${pnlCls}">${fmtUsd(c.realized_pnl_usd)}</span>`),
    ].join("");

    const raw = `<details class="std-raw"><summary>Raw JSON</summary><pre>${esc(JSON.stringify(c, null, 2))}</pre></details>`;

    return `<table class="tbl std-kv"><tbody>${body}</tbody></table>${raw}`;
  }

  async function run() {
    const loading = document.getElementById("stdLoading");
    const errEl = document.getElementById("stdError");
    const content = document.getElementById("stdContent");
    if (!pid) {
      loading.hidden = true;
      errEl.hidden = false;
      errEl.textContent = "Missing position id.";
      return;
    }
    try {
      const res = await fetch(`/api/scalper/trade/${encodeURIComponent(pid)}`);
      const text = await res.text();
      let data;
      try {
        data = JSON.parse(text);
      } catch (_) {
        throw new Error(text || res.statusText);
      }
      if (!res.ok) {
        throw new Error(data?.detail || data?.error || text || res.statusText);
      }
      const p = data.position;
      if (!p) {
        throw new Error("No position in response");
      }
      loading.hidden = true;
      content.hidden = false;
      content.innerHTML = render(p);
      document.title = `Scalper ${p.id || pid}`;
      const tid = document.getElementById("stdTitleId");
      if (tid) tid.textContent = p.id || pid;
    } catch (e) {
      loading.hidden = true;
      errEl.hidden = false;
      errEl.textContent = String(e.message || e);
    }
  }

  run();
})();
