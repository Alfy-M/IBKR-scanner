"""CLI entry point for the IBKR swing-trading options scanner."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import List, Optional

import pandas as pd
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

from config import CONFIG, ScannerConfig
from scanner import filter_call_candidates, filter_put_candidates, run_scan

console = Console()


# ---------------------------------------------------------------------------
# Universe loading
# ---------------------------------------------------------------------------
def load_universe(path: str) -> List[str]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Universe file not found: {path}")
    symbols: List[str] = []
    seen = set()
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        sym = line.upper().split()[0]
        if sym not in seen:
            seen.add(sym)
            symbols.append(sym)
    return symbols


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
def _fmt(val: Optional[float], digits: int = 2, pct: bool = False) -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return "-"
    if pct:
        return f"{val * 100:.{digits}f}%"
    return f"{val:.{digits}f}"


def _render_table(df: pd.DataFrame, title: str, side: str, primary_lb: int) -> Table:
    table = Table(title=title, expand=True)
    table.add_column("Symbol", style="bold cyan")
    table.add_column("Price", justify="right")
    table.add_column("Trend", justify="center")
    table.add_column("RSI", justify="right")
    table.add_column("ATR%", justify="right")
    table.add_column("HV20", justify="right")

    if side == "put":
        table.add_column("Nearest Res", justify="right")
        table.add_column("Dist→Res", justify="right")
    else:
        table.add_column("Nearest Sup", justify="right")
        table.add_column("Dist→Sup", justify="right")

    table.add_column(f"IV Rk {primary_lb}w", justify="right")
    table.add_column("IV/HV", justify="right")
    table.add_column("Earn in", justify="right")
    table.add_column("Spr%", justify="right")
    table.add_column("OI", justify="right")
    table.add_column("Score", justify="right", style="bold")

    if df.empty:
        table.add_row(*["-"] * (len(table.columns)))
        return table

    score_col = "put_score" if side == "put" else "call_score"
    spread_col = "opt_put_spread_pct" if side == "put" else "opt_call_spread_pct"
    oi_col = "opt_put_oi" if side == "put" else "opt_call_oi"

    for _, r in df.iterrows():
        trend_str = {
            "up": "[green]▲ up[/green]",
            "down": "[red]▼ down[/red]",
            "flat": "[yellow]─ flat[/yellow]",
        }.get(str(r.get("trend_label", "flat")), "─")

        row = [
            str(r["symbol"]),
            _fmt(r["price"], 2),
            trend_str,
            _fmt(r["rsi"], 1),
            _fmt(r["atr_pct"], 2, pct=True),
            _fmt(r.get("rv20"), 2, pct=True),
        ]
        if side == "put":
            row += [_fmt(r["nearest_resistance"], 2), _fmt(r["dist_to_resistance_pct"], 2, pct=True)]
        else:
            row += [_fmt(r["nearest_support"], 2), _fmt(r["dist_to_support_pct"], 2, pct=True)]

        iv_primary = r.get(f"iv_rank_{primary_lb}w")
        dte_earn = r.get("days_to_earnings")
        earn_str = "-" if dte_earn is None or (isinstance(dte_earn, float) and pd.isna(dte_earn)) else (
            f"{int(dte_earn)}d" if dte_earn >= 0 else "past"
        )

        row += [
            _fmt(iv_primary, 1),
            _fmt(r.get("iv_hv_ratio"), 2),
            earn_str,
            _fmt(r.get(spread_col), 1, pct=True),
            _fmt(r.get(oi_col), 0),
            _fmt(r[score_col], 1),
        ]
        table.add_row(*row)

    return table


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=(
            "IBKR swing-trading options scanner. Finds overbought stocks near "
            "resistance (PUT candidates) and oversold stocks near support "
            "(CALL candidates), ranked with IV context over 8/13/26/52 weeks."
        )
    )
    ap.add_argument("--symbols", nargs="*", help="Explicit symbols to scan (overrides universe file).")
    ap.add_argument("--universe", default=CONFIG.universe_file, help="Path to universe file.")
    ap.add_argument("--top", type=int, default=CONFIG.top_n, help="Top-N per side to report.")
    ap.add_argument("--no-save", action="store_true", help="Do not write CSV output.")
    ap.add_argument("--force-refresh", action="store_true", help="Skip cache; pull everything fresh from IBKR.")
    ap.add_argument("--clear-cache", action="store_true", help="Clear the cache DB and exit.")
    ap.add_argument("--cache-stats", action="store_true", help="Show cache stats and exit.")
    ap.add_argument("--verbose", "-v", action="store_true", help="Verbose logging.")
    return ap.parse_args()


async def _main_async(args: argparse.Namespace) -> None:
    cfg = CONFIG
    if args.top:
        cfg.top_n = args.top

    symbols = args.symbols or load_universe(args.universe)
    if not symbols:
        console.print("[red]No symbols to scan.[/red]")
        return

    console.print(
        f"[bold]Scanning {len(symbols)} symbols on {cfg.ib_host}:{cfg.ib_port}"
        f"{' (force-refresh)' if getattr(args, 'force_refresh', False) else ''}...[/bold]"
    )

    df = await run_scan(symbols, cfg, force_refresh=getattr(args, "force_refresh", False))
    if df.empty:
        console.print("[yellow]No results (check IBKR connection, market data permissions).[/yellow]")
        return

    puts = filter_put_candidates(df, cfg)
    calls = filter_call_candidates(df, cfg)

    console.print()
    console.print(
        _render_table(
            puts,
            title=f"[bold red]PUT candidates[/bold red]  (overbought, near resistance, low IV rank @ {cfg.primary_iv_lookback_weeks}w)",
            side="put",
            primary_lb=cfg.primary_iv_lookback_weeks,
        )
    )
    console.print()
    console.print(
        _render_table(
            calls,
            title=f"[bold green]CALL candidates[/bold green]  (oversold, near support, low IV rank @ {cfg.primary_iv_lookback_weeks}w)",
            side="call",
            primary_lb=cfg.primary_iv_lookback_weeks,
        )
    )

    if not args.no_save:
        os.makedirs(cfg.output_dir, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        full_path = Path(cfg.output_dir) / f"scan_{ts}_full.csv"
        puts_path = Path(cfg.output_dir) / f"scan_{ts}_puts.csv"
        calls_path = Path(cfg.output_dir) / f"scan_{ts}_calls.csv"
        df.to_csv(full_path, index=False)
        puts.to_csv(puts_path, index=False)
        calls.to_csv(calls_path, index=False)
        console.print(f"\n[dim]Saved:[/dim] {full_path}\n[dim]      [/dim] {puts_path}\n[dim]      [/dim] {calls_path}")


def main() -> None:
    args = parse_args()
    level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[RichHandler(console=console, rich_tracebacks=True, show_path=False)],
    )
    if not args.verbose:
        logging.getLogger("ib_async").setLevel(logging.WARNING)

    # Cache-management shortcuts (no scan).
    if args.clear_cache or args.cache_stats:
        from cache import ScannerCache
        cache = ScannerCache(CONFIG.cache_db_path)
        if args.clear_cache:
            cache.clear("all")
            console.print("[green]Cache cleared.[/green]")
        stats = cache.stats().as_dict()
        console.print(stats)
        return

    try:
        asyncio.run(_main_async(args))
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted.[/yellow]")


if __name__ == "__main__":
    main()
