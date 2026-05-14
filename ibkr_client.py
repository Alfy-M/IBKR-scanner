"""Thin async wrapper around ib_async for the scanner."""
from __future__ import annotations

import asyncio
import logging
import math
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterator, List, Optional, Tuple

import pandas as pd
from ib_async import IB, LimitOrder, MarketOrder, Option, Stock, util

log = logging.getLogger(__name__)


# --- Error codes we want to handle specially -------------------------------
# 10358 = "Fundamentals data is not allowed" (no subscription)
# 200   = "No security definition found"  (e.g. option chain empty)
# 354   = "Requested market data is not subscribed"
ERR_NO_FUNDAMENTALS = 10358

# Logging filter that hides IBKR error-code noise once we've already
# reacted to it once in code. Installed on the ``ib_async.wrapper`` logger.
class _ErrorCodeFilter(logging.Filter):
    def __init__(self, codes_to_hide: set[int]) -> None:
        super().__init__()
        self.codes = codes_to_hide

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return not any(f"Error {code}" in msg for code in self.codes)


_ERROR_FILTER = _ErrorCodeFilter(set())


def _install_error_filter_once() -> None:
    wrapper_log = logging.getLogger("ib_async.wrapper")
    if _ERROR_FILTER not in wrapper_log.filters:
        wrapper_log.addFilter(_ERROR_FILTER)


def _suppress_error_code(code: int) -> None:
    _install_error_filter_once()
    _ERROR_FILTER.codes.add(code)


@contextmanager
def suppress_error_codes(*codes: int) -> Iterator[None]:
    """Temporarily hide IBKR wrapper error log lines for the given codes.

    Useful during sequences like "try several ATM strikes until one
    qualifies", where Error 200 ("No security definition found") is
    expected-and-handled noise, not a real problem.
    """
    _install_error_filter_once()
    added: List[int] = []
    for c in codes:
        if c not in _ERROR_FILTER.codes:
            _ERROR_FILTER.codes.add(c)
            added.append(c)
    try:
        yield
    finally:
        for c in added:
            _ERROR_FILTER.codes.discard(c)


@dataclass
class OptionSnapshot:
    symbol: str
    expiry: str              # YYYYMMDD
    dte: int
    right: str               # "C" or "P"
    strike: float
    underlying_price: float
    bid: Optional[float]
    ask: Optional[float]
    mid: Optional[float]
    last: Optional[float]
    iv: Optional[float]
    delta: Optional[float]
    volume: Optional[int]
    open_interest: Optional[int]
    spread_pct: Optional[float]   # (ask - bid) / mid


@dataclass
class PutCallAggregates:
    """Aggregated options stats across the ENTIRE option chain of an
    underlying, obtained via generic-tick 100 (Option Volume) and 101
    (Option Open Interest) on the stock ticker. Useful as a sentiment /
    positioning overlay on top of the per-contract ATM snapshot."""
    call_volume: Optional[int]
    put_volume: Optional[int]
    call_oi: Optional[int]
    put_oi: Optional[int]
    pc_volume_ratio: Optional[float]   # puts / calls, intraday
    pc_oi_ratio: Optional[float]       # puts / calls, total positioning


class IBKRClient:
    """Small convenience wrapper on top of ``ib_async.IB``."""

    def __init__(
        self,
        host: str,
        port: int,
        client_id: int,
        market_data_type: int = 3,
    ) -> None:
        self.host = host
        self.port = port
        self.client_id = client_id
        self.market_data_type = market_data_type
        self.ib = IB()
        self._fundamentals_disabled = False
        self._fundamentals_warned = False
        # Cache per-symbol stock type ("COMMON" / "ETF" / ...) from
        # ``reqContractDetails`` so the scanner doesn't re-request it
        # for every scan. Lives for the process, which is fine.
        self._stock_type_cache: dict[str, str] = {}

    # ------------------------------------------------------------------ #
    # connection
    # ------------------------------------------------------------------ #
    async def connect(self) -> None:
        log.info("Connecting to IBKR %s:%s (clientId=%s)", self.host, self.port, self.client_id)
        await self.ib.connectAsync(self.host, self.port, clientId=self.client_id, timeout=15)
        self.ib.reqMarketDataType(self.market_data_type)
        # Listen for subscription errors so we can trip circuit breakers
        # without relying on exception timing.
        try:
            self.ib.errorEvent += self._on_ib_error
        except Exception:  # noqa: BLE001
            pass
        log.info("Connected. Market data type = %s", self.market_data_type)

    def _on_ib_error(self, reqId, errorCode, errorString, contract=None) -> None:  # noqa: N803
        if errorCode == ERR_NO_FUNDAMENTALS and not self._fundamentals_disabled:
            sym = getattr(contract, "symbol", "?")
            log.warning(
                "Fundamentals data not permitted on this IBKR account "
                "(got error 10358 on %s). Skipping earnings lookups for the "
                "rest of this scan. Populate earnings.csv for deterministic "
                "earnings dates.",
                sym,
            )
            self._fundamentals_disabled = True
            self._fundamentals_warned = True
            # Hide further 10358 spam from ib_async.wrapper.
            _suppress_error_code(ERR_NO_FUNDAMENTALS)

    async def disconnect(self) -> None:
        if self.ib.isConnected():
            self.ib.disconnect()

    # ------------------------------------------------------------------ #
    # streaming subscriptions (used by the SPY scalper)
    # ------------------------------------------------------------------ #
    def subscribe_realtime_bars(
        self,
        contract,
        *,
        bar_size: int = 5,
        what_to_show: str = "TRADES",
        use_rth: bool = False,
    ):
        """Open a real-time-bars stream. Returns the live ``RealTimeBarList``;
        attach handlers via ``.updateEvent += fn(bars, hasNewBar)``.

        IBKR only supports ``bar_size=5`` for real-time bars; we expose the
        argument anyway so callers can be explicit about intent.
        """
        return self.ib.reqRealTimeBars(contract, bar_size, what_to_show, use_rth)

    def cancel_realtime_bars(self, bars) -> None:
        try:
            self.ib.cancelRealTimeBars(bars)
        except Exception as e:  # noqa: BLE001
            log.debug("cancelRealTimeBars failed: %s", e)

    def subscribe_tick_by_tick(
        self,
        contract,
        *,
        tick_type: str = "AllLast",
        number_of_ticks: int = 0,
        ignore_size: bool = False,
    ):
        """Open a tick-by-tick stream. ``tick_type`` is one of ``"Last"``,
        ``"AllLast"``, ``"BidAsk"``, ``"MidPoint"``. Returns the ``Ticker``;
        attach handlers via ``.updateEvent += fn(ticker)`` and read fresh
        ticks from ``ticker.tickByTicks``.
        """
        return self.ib.reqTickByTickData(
            contract, tick_type, number_of_ticks, ignore_size
        )

    def cancel_tick_by_tick(self, contract, tick_type: str = "AllLast") -> None:
        try:
            self.ib.cancelTickByTickData(contract, tick_type)
        except Exception as e:  # noqa: BLE001
            log.debug("cancelTickByTickData failed: %s", e)

    # ------------------------------------------------------------------ #
    # orders (PR3 — paper-trading scalper)
    # ------------------------------------------------------------------ #
    def place_limit(
        self,
        contract,
        action: str,                # "BUY" or "SELL"
        quantity: int,
        limit_price: float,
        *,
        tif: str = "DAY",
        outside_rth: bool = False,
    ):
        """Place a limit order and return the live ``Trade`` object.
        Caller subscribes to ``trade.statusEvent`` / ``trade.fillEvent``
        for fills. Use :meth:`cancel_order` to cancel."""
        order = LimitOrder(action, quantity, limit_price, tif=tif,
                           outsideRth=outside_rth)
        return self.ib.placeOrder(contract, order)

    def place_market(
        self,
        contract,
        action: str,
        quantity: int,
        *,
        tif: str = "DAY",
        outside_rth: bool = False,
        open_close: Optional[str] = None,
    ):
        """``open_close``: IB ``O`` = open, ``C`` = close. Defaults unset so IB
        legacy behaviour applies — for options exits always pass ``open_close='C'``
        or a SELL becomes sell-to-open (short)."""
        kw: dict = {"tif": tif, "outsideRth": outside_rth}
        if open_close is not None:
            kw["openClose"] = open_close
        order = MarketOrder(action, quantity, **kw)
        return self.ib.placeOrder(contract, order)

    def cancel_order(self, trade_or_order) -> None:
        try:
            order = getattr(trade_or_order, "order", trade_or_order)
            self.ib.cancelOrder(order)
        except Exception as e:  # noqa: BLE001
            log.debug("cancelOrder failed: %s", e)

    # ------------------------------------------------------------------ #
    # contracts
    # ------------------------------------------------------------------ #
    async def qualify_stock(self, symbol: str) -> Optional[Stock]:
        contract = Stock(symbol, "SMART", "USD")
        try:
            qualified = await self.ib.qualifyContractsAsync(contract)
        except Exception as e:  # noqa: BLE001
            log.warning("Qualify failed for %s: %s", symbol, e)
            return None
        if not qualified:
            log.warning("Could not qualify %s", symbol)
            return None
        return qualified[0]

    async def stock_type(self, contract: Stock) -> Optional[str]:
        """Return ``ContractDetails.stockType`` for a qualified stock,
        e.g. ``"COMMON"`` for equities or ``"ETF"`` / ``"ETN"`` /
        ``"ADR"``. Cached per process."""
        sym = (contract.symbol or "").upper()
        if not sym:
            return None
        if sym in self._stock_type_cache:
            return self._stock_type_cache[sym]
        try:
            details = await self.ib.reqContractDetailsAsync(contract)
        except Exception as e:  # noqa: BLE001
            log.debug("reqContractDetails failed for %s: %s", sym, e)
            return None
        if not details:
            return None
        st = getattr(details[0], "stockType", None) or None
        if st:
            self._stock_type_cache[sym] = st
        return st

    async def put_call_aggregates(
        self,
        contract: Stock,
        wait_seconds: float = 5.0,
    ) -> Optional[PutCallAggregates]:
        """Subscribe to the UNDERLYING with generic ticks 100 + 101 and
        return chain-wide call/put volume and OI aggregates.

        IBKR reports these directly on the stock ticker as
        ``callVolume`` / ``putVolume`` / ``callOpenInterest`` /
        ``putOpenInterest`` once the corresponding ticks arrive. Values
        default to ``NaN``; we convert to ``None`` and to ratios.

        Returns ``None`` only if the request itself fails (no
        subscription, wrong contract, etc.). Individual fields can still
        be ``None`` if a tick hasn't arrived within ``wait_seconds``.
        """
        try:
            ticker = self.ib.reqMktData(
                contract, "100,101", snapshot=False, regulatorySnapshot=False,
            )
        except Exception as e:  # noqa: BLE001
            log.debug("reqMktData(100,101) failed for %s: %s", contract.symbol, e)
            return None

        def _clean(x) -> Optional[int]:
            if x is None:
                return None
            try:
                v = float(x)
            except (TypeError, ValueError):
                return None
            if math.isnan(v) or math.isinf(v) or v < 0:
                return None
            return int(v)

        try:
            # Wait primarily for OI — volume can legitimately arrive as
            # 0 (premarket, just-after-open, illiquid names) and
            # shouldn't cause early exit. OI is the "yesterday's
            # rollup" value and is the anchor signal. We keep waiting
            # until OI is populated OR we run out of time.
            deadline = asyncio.get_event_loop().time() + wait_seconds
            while asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.25)
                coi = _clean(getattr(ticker, "callOpenInterest", None))
                poi = _clean(getattr(ticker, "putOpenInterest", None))
                if coi is not None and poi is not None:
                    break
        finally:
            try:
                self.ib.cancelMktData(contract)
            except Exception:  # noqa: BLE001
                pass

        cv = _clean(getattr(ticker, "callVolume", None))
        pv = _clean(getattr(ticker, "putVolume", None))
        coi = _clean(getattr(ticker, "callOpenInterest", None))
        poi = _clean(getattr(ticker, "putOpenInterest", None))

        def _ratio(p: Optional[int], c: Optional[int]) -> Optional[float]:
            # Require at least a handful of calls to avoid division
            # artefacts (a name with 2 calls and 500 puts isn't really
            # "P/C = 250"; it just has an empty call side).
            if p is None or c is None or c < 10:
                return None
            return round(p / c, 3)

        return PutCallAggregates(
            call_volume=cv,
            put_volume=pv,
            call_oi=coi,
            put_oi=poi,
            pc_volume_ratio=_ratio(pv, cv),
            pc_oi_ratio=_ratio(poi, coi),
        )

    # ------------------------------------------------------------------ #
    # historical data
    # ------------------------------------------------------------------ #
    async def historical_bars(
        self,
        contract: Stock,
        duration: str = "1 Y",
        bar_size: str = "1 day",
        what_to_show: str = "TRADES",
        use_rth: bool = True,
    ) -> pd.DataFrame:
        try:
            bars = await self.ib.reqHistoricalDataAsync(
                contract,
                endDateTime="",
                durationStr=duration,
                barSizeSetting=bar_size,
                whatToShow=what_to_show,
                useRTH=use_rth,
                formatDate=1,
                keepUpToDate=False,
            )
        except Exception as e:  # noqa: BLE001
            log.warning("Historical %s failed for %s: %s", what_to_show, contract.symbol, e)
            return pd.DataFrame()

        if not bars:
            return pd.DataFrame()

        df = util.df(bars)
        if "date" in df.columns:
            df["date"] = pd.to_datetime(df["date"])
            df = df.set_index("date").sort_index()
        return df

    async def historical_iv(
        self,
        contract: Stock,
        duration: str = "1 Y",
    ) -> pd.Series:
        df = await self.historical_bars(
            contract,
            duration=duration,
            bar_size="1 day",
            what_to_show="OPTION_IMPLIED_VOLATILITY",
        )
        if df.empty or "close" not in df.columns:
            return pd.Series(dtype=float)
        return df["close"].astype(float).dropna()

    # ------------------------------------------------------------------ #
    # fundamentals (earnings date)
    # ------------------------------------------------------------------ #
    async def fundamentals_calendar(self, contract: Stock) -> Optional[str]:
        """Return raw ``CalendarReport`` XML or None if unavailable.

        If an earlier call already failed with error 10358
        ("Fundamentals data is not allowed"), this is a no-op so we don't
        hammer the gateway with doomed requests.
        """
        if self._fundamentals_disabled:
            return None
        try:
            xml = await self.ib.reqFundamentalDataAsync(contract, "CalendarReport")
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            # Belt & braces in case the error arrives as an exception rather
            # than via the errorEvent handler.
            if "10358" in msg or "Fundamentals data is not allowed" in msg:
                if not self._fundamentals_disabled:
                    log.warning(
                        "Fundamentals data not permitted on this IBKR account. "
                        "Disabling earnings lookups for the rest of this scan."
                    )
                self._fundamentals_disabled = True
                _suppress_error_code(ERR_NO_FUNDAMENTALS)
            else:
                log.debug("Fundamentals failed for %s: %s", contract.symbol, e)
            return None
        return xml

    # ------------------------------------------------------------------ #
    # option chain params (expirations + strikes)
    # ------------------------------------------------------------------ #
    async def get_option_chain_params(self, contract: Stock) -> Optional[dict]:
        """Fetch the raw option-chain parameters (expirations + strikes).

        Returned dict has keys: ``exchange``, ``trading_class``,
        ``expirations`` (YYYYMMDD strings), ``strikes`` (floats).
        Chain structure changes rarely, so the caller typically caches this.
        """
        try:
            chains = await self.ib.reqSecDefOptParamsAsync(
                contract.symbol, "", contract.secType, contract.conId
            )
        except Exception as e:  # noqa: BLE001
            log.debug("Chain fetch failed for %s: %s", contract.symbol, e)
            return None

        if not chains:
            return None

        # IBKR can return multiple chain rows: one per (exchange, tradingClass)
        # combination. For listed US equities you typically see SMART plus the
        # primary exchange, and for names with both standard and weekly option
        # listings you may see multiple tradingClass values (e.g. NFLX,
        # NFLX1). Any single row can be missing strikes that exist on another.
        # To avoid picking an artificially narrow strike list (which breaks
        # ATM selection for high-priced stocks), we:
        #   1. Prefer the SMART chain whose tradingClass matches the symbol
        #      (this is the "standard" monthly chain).
        #   2. Union its strikes with every other chain that shares the same
        #      tradingClass, across all exchanges.
        # We also union expirations the same way.
        smart_same_class = [
            c for c in chains
            if c.exchange == "SMART" and c.tradingClass == contract.symbol
        ]
        if smart_same_class:
            primary = smart_same_class[0]
        else:
            primary = next((c for c in chains if c.exchange == "SMART"), chains[0])

        merged_strikes: set[float] = set()
        merged_expirations: set[str] = set()
        for c in chains:
            if c.tradingClass != primary.tradingClass:
                continue
            for s in c.strikes or ():
                try:
                    merged_strikes.add(float(s))
                except (TypeError, ValueError):
                    pass
            for e in c.expirations or ():
                if e:
                    merged_expirations.add(str(e))

        if not merged_expirations or not merged_strikes:
            return None

        return {
            "exchange": primary.exchange,
            "trading_class": primary.tradingClass,
            "expirations": sorted(merged_expirations),
            "strikes": sorted(merged_strikes),
        }

    # ------------------------------------------------------------------ #
    # option snapshot (ATM, ~target DTE)
    # ------------------------------------------------------------------ #
    async def atm_option_snapshot(
        self,
        contract: Stock,
        underlying_price: float,
        right: str,                 # "C" or "P"
        dte_target: int = 35,
        dte_min: int = 21,
        dte_max: int = 60,
        wait_seconds: float = 5.0,
        chain_params: Optional[dict] = None,
        liquidity_aware: bool = True,
        n_strike_candidates: int = 3,
        max_strike_drift_pct: float = 0.03,
        min_open_interest: int = 500,
        selection_mode: str = "liquidity",
        target_delta: float = 0.50,
        max_spread_pct: Optional[float] = None,
        max_spread_points: Optional[float] = None,
        min_volume: int = 0,
        delta_min: Optional[float] = None,
        delta_max: Optional[float] = None,
    ) -> Optional[OptionSnapshot]:
        """Pick the expiry closest to ``dte_target`` (bounded by min/max),
        then select a near-ATM strike and return a :class:`OptionSnapshot`.

        When ``liquidity_aware`` is True we probe up to
        ``n_strike_candidates`` nearest strikes (within
        ``max_strike_drift_pct`` of the underlying) in parallel and pick
        the best "close + liquid" combination:

        1. Keep only strikes that returned a two-sided quote.
        2. Among those with ``open_interest >= min_open_interest``,
           pick the one closest to ATM.
        3. Otherwise, pick the one with the highest OI overall.

        Passing ``chain_params`` avoids re-fetching the chain structure.

        ``selection_mode="delta"`` is intended for fast 0DTE scalping:
        it probes the nearest strikes by true distance, keeps only
        candidates that pass the supplied liquidity filters, and picks
        the contract whose absolute delta is closest to ``target_delta``.
        """
        if chain_params is None:
            chain_params = await self.get_option_chain_params(contract)
        if not chain_params:
            return None

        today = datetime.utcnow().date()

        def _dte(yyyymmdd: str) -> int:
            try:
                d = datetime.strptime(yyyymmdd, "%Y%m%d").date()
            except ValueError:
                return -1
            return (d - today).days

        expiries = [(e, _dte(e)) for e in chain_params["expirations"]]
        expiries = [(e, d) for e, d in expiries if dte_min <= d <= dte_max]
        if not expiries:
            return None
        expiry, dte = min(expiries, key=lambda t: abs(t[1] - dte_target))

        # Strikes sorted by distance to underlying.
        # reqSecDefOptParams returns every strike across every expiry for
        # the tradingClass, so not all (strike, expiry) pairs exist. Try
        # several nearest strikes and stop at the first one that qualifies.
        strikes_sorted = sorted(
            chain_params["strikes"], key=lambda s: abs(float(s) - underlying_price)
        )
        MAX_STRIKE_ATTEMPTS = 6

        # Hard guard: if the single closest strike in the whole chain is
        # more than 25% away from the underlying, the chain is clearly not
        # usable (stale/partial/wrong tradingClass). Bail out instead of
        # returning a nonsense ATM at e.g. strike 95 for a $950 stock.
        if underlying_price and strikes_sorted:
            best = float(strikes_sorted[0])
            drift = abs(best - float(underlying_price)) / float(underlying_price)
            if drift > 0.25:
                log.warning(
                    "Option chain for %s looks wrong: closest strike=%.2f is "
                    "%.1f%% from underlying=%.2f (chain has %d strikes, "
                    "range %.2f-%.2f, tradingClass=%s). Refusing to return "
                    "an ATM snapshot. Run `python main.py --clear-cache` and "
                    "rescan, or delete the row from option_chains in cache.db.",
                    contract.symbol, best, drift * 100, underlying_price,
                    len(strikes_sorted),
                    min(strikes_sorted), max(strikes_sorted),
                    chain_params.get("trading_class"),
                )
                return None

        selection_mode_norm = (selection_mode or "liquidity").strip().lower()
        delta_selection = selection_mode_norm in {
            "delta",
            "delta_target",
            "target_delta",
            "delta_near_50",
        }

        # ---- Strike shortlist ----
        # Build the list of strikes we're willing to probe. In
        # liquidity-aware mode we take the N strikes with the best
        # effective distance within ``max_strike_drift_pct`` of the
        # underlying, where "effective distance" = raw distance minus a
        # roundness bonus. Real institutional OI concentrates at
        # multiples of 5 and 10, especially on higher-priced underlyings
        # (GLD@432 has strikes every 1 point but the 1,700-OI liquidity
        # hubs sit at 425 / 430 / 440). A pure-distance probe on a 1-pt
        # grid will always pick non-round strikes with 2-100 OI instead.
        #
        # Legacy mode (liquidity_aware=False) keeps the old behaviour
        # (up to 6 nearest strikes, first qualifying wins).
        if liquidity_aware:
            n_probe = max(1, int(n_strike_candidates))
            drift_cap = max_strike_drift_pct if max_strike_drift_pct > 0 else 1.0
            price = float(underlying_price)

            in_range = [
                float(s) for s in chain_params["strikes"]
                if abs(float(s) - price) / max(price, 1e-9) <= drift_cap
            ]

            if delta_selection:
                # For 0DTE scalping we want true near-the-money contracts.
                # Do not let a round-number OI hub pull the selected put/call
                # away from spot before delta is even evaluated.
                in_range.sort(key=lambda s: abs(s - price))
            else:
                # Roundness bonus scales with the underlying so a 0.5 % nudge
                # on a $430 ETF is enough to prefer strike 430 over strike
                # 433, but doesn't overpower a truly-at-the-money non-round
                # strike on a cheap stock.
                round5_bonus = 0.005 * price
                round10_bonus = 0.010 * price

                def _round_key(s: float) -> float:
                    dist = abs(s - price)
                    # float-safe "is multiple of N" via round-trip compare
                    if abs(s - 10.0 * round(s / 10.0)) < 1e-3:
                        return dist - round10_bonus
                    if abs(s - 5.0 * round(s / 5.0)) < 1e-3:
                        return dist - round5_bonus
                    return dist

                in_range.sort(key=_round_key)
            shortlist = in_range[:n_probe]
            # Always include the single nearest strike — if nothing in
            # the drift budget qualified we still want a fallback.
            if not shortlist and strikes_sorted:
                shortlist = [float(strikes_sorted[0])]
        else:
            shortlist = [float(s) for s in strikes_sorted[:MAX_STRIKE_ATTEMPTS]]

        # ---- Qualify candidates (sequential — qualify is cheap) ----
        qualified_candidates: list[Tuple[float, Option]] = []
        with suppress_error_codes(200):
            for candidate_strike in shortlist:
                probe = Option(
                    contract.symbol,
                    expiry,
                    candidate_strike,
                    right,
                    "SMART",
                    tradingClass=chain_params.get("trading_class"),
                )
                probe.currency = "USD"
                try:
                    qualified = await self.ib.qualifyContractsAsync(probe)
                except Exception as e:  # noqa: BLE001
                    log.debug(
                        "Option qualify raised for %s %s %s %s: %s",
                        contract.symbol, expiry, candidate_strike, right, e,
                    )
                    continue
                if qualified:
                    qualified_candidates.append((candidate_strike, qualified[0]))
                    # In legacy (non-liquidity-aware) mode we stop at
                    # the first success, matching previous behaviour.
                    if not liquidity_aware:
                        break

        if not qualified_candidates:
            log.debug(
                "No valid ATM %s strike for %s @ %s (tried %d nearest)",
                right, contract.symbol, expiry, len(shortlist),
            )
            return None

        # ---- Snapshot all qualified candidates in parallel ----
        snapshots: List[Tuple[float, Optional[OptionSnapshot]]] = []
        if len(qualified_candidates) == 1:
            k, opt = qualified_candidates[0]
            snap = await self._quote_one_option(
                opt, expiry, dte, right, k, underlying_price, wait_seconds
            )
            snapshots.append((k, snap))
        else:
            log.info(
                "%s %s: probing %d strikes for %s: %s",
                contract.symbol, right, len(qualified_candidates),
                "target delta" if delta_selection else "best liquidity",
                [f"{k:g}" for k, _ in qualified_candidates],
            )
            results = await asyncio.gather(*[
                self._quote_one_option(opt, expiry, dte, right, k, underlying_price, wait_seconds)
                for k, opt in qualified_candidates
            ], return_exceptions=False)
            for (k, _), snap in zip(qualified_candidates, results):
                snapshots.append((k, snap))

        # ---- Pick the best: prefer close-to-ATM among liquid, else max OI ----
        tradable: List[Tuple[float, OptionSnapshot]] = [
            (k, s) for k, s in snapshots
            if s is not None and s.bid is not None and s.ask is not None
        ]
        if not tradable:
            # Nothing had a two-sided quote — fall back to whichever
            # snapshot we got back at all so we at least record OI/IV.
            any_snap = [(k, s) for k, s in snapshots if s is not None]
            if any_snap:
                any_snap.sort(key=lambda ks: abs(ks[0] - float(underlying_price)))
                return any_snap[0][1]
            return None

        def _oi(s: OptionSnapshot) -> int:
            return int(s.open_interest) if s.open_interest is not None else 0

        def _vol(s: OptionSnapshot) -> int:
            return int(s.volume) if s.volume is not None else 0

        def _abs_delta(s: OptionSnapshot) -> Optional[float]:
            if s.delta is None:
                return None
            return abs(float(s.delta))

        def _spread_points(s: OptionSnapshot) -> Optional[float]:
            if s.bid is None or s.ask is None:
                return None
            return float(s.ask) - float(s.bid)

        def _pct_limit(v: Optional[float]) -> Optional[float]:
            if v is None:
                return None
            v = float(v)
            return v / 100.0 if v > 1.0 else v

        def _passes_delta_selector_filters(s: OptionSnapshot) -> bool:
            if int(min_open_interest) > 0 and _oi(s) < int(min_open_interest):
                return False
            if int(min_volume) > 0 and _vol(s) < int(min_volume):
                return False
            spread_limit = _pct_limit(max_spread_pct)
            if (
                spread_limit is not None
                and s.spread_pct is not None
                and s.spread_pct > spread_limit
            ):
                return False
            point_limit = float(max_spread_points) if max_spread_points is not None else 0.0
            sp = _spread_points(s)
            if point_limit > 0 and sp is not None and sp > point_limit:
                return False
            d = _abs_delta(s)
            if d is not None:
                if delta_min is not None and d < float(delta_min):
                    return False
                if delta_max is not None and d > float(delta_max):
                    return False
            return True

        best_k: Optional[float] = None
        best_snap: Optional[OptionSnapshot] = None

        if delta_selection:
            eligible = [
                (k, s) for k, s in tradable
                if _passes_delta_selector_filters(s)
            ]
            with_delta = [(k, s) for k, s in eligible if _abs_delta(s) is not None]
            if with_delta:
                target = min(max(float(target_delta), 0.0), 1.0)
                with_delta.sort(
                    key=lambda ks: (
                        abs(float(_abs_delta(ks[1]) or 0.0) - target),
                        abs(ks[0] - float(underlying_price)),
                        ks[1].spread_pct if ks[1].spread_pct is not None else 999.0,
                        -_oi(ks[1]),
                    )
                )
                best_k, best_snap = with_delta[0]
                log.info(
                    "%s %s: picked strike %g (delta %.2f, OI %d, vol %d, spread %s) "
                    "closest to target delta %.2f",
                    contract.symbol, right, best_k, _abs_delta(best_snap) or 0.0,
                    _oi(best_snap), _vol(best_snap),
                    f"{best_snap.spread_pct:.2%}" if best_snap.spread_pct is not None else "n/a",
                    target,
                )
            elif eligible:
                eligible.sort(key=lambda ks: abs(ks[0] - float(underlying_price)))
                best_k, best_snap = eligible[0]
                log.info(
                    "%s %s: no usable delta in filtered candidates; picked nearest strike %g",
                    contract.symbol, right, best_k,
                )
            else:
                log.info(
                    "%s %s: no candidates passed target-delta selector filters "
                    "(min OI %d, min vol %d)",
                    contract.symbol, right, int(min_open_interest), int(min_volume),
                )
                return None

        liquid = [(k, s) for k, s in tradable if _oi(s) >= int(min_open_interest)]
        if best_snap is None and liquid:
            # Closest-to-ATM among those that meet the OI floor.
            liquid.sort(key=lambda ks: abs(ks[0] - float(underlying_price)))
            best_k, best_snap = liquid[0]
            log.info(
                "%s %s: picked strike %g (OI %d, %.2f%% from ATM) — closest within OI floor (%d)",
                contract.symbol, right, best_k, _oi(best_snap),
                abs(best_k - float(underlying_price)) / max(float(underlying_price), 1e-9) * 100,
                int(min_open_interest),
            )
        elif best_snap is None:
            # Nothing meets the floor → take the highest-OI contract
            # in the drift budget. Fall back to closest-to-ATM as a
            # tie-break when OI is zero/unknown.
            tradable.sort(
                key=lambda ks: (
                    -_oi(ks[1]),
                    abs(ks[0] - float(underlying_price)),
                )
            )
            best_k, best_snap = tradable[0]
            log.info(
                "%s %s: no strike met OI floor %d; picked strike %g (OI %d) by fallback",
                contract.symbol, right, int(min_open_interest), best_k, _oi(best_snap),
            )
            # Also dump the full shortlist so you can tell at a glance
            # whether the feed simply didn't return OI for any strike.
            log.info(
                "%s %s: shortlist OI report: %s",
                contract.symbol, right,
                [f"{k:g}:OI={_oi(s)}" for k, s in tradable],
            )

        strike = best_k
        # Sanity warning: if the resolved ATM strike is wildly off from the
        # underlying price, something is almost certainly wrong upstream
        # (stale cached bars pre-split, corrupted chain, etc.).
        if underlying_price and strike is not None:
            drift_pct = abs(float(strike) - float(underlying_price)) / float(underlying_price)
            if drift_pct > 0.25:
                log.warning(
                    "ATM strike %s for %s is %.1f%% from underlying_price=%.2f. "
                    "Likely causes: stale cached bars (pre-split), corrupted "
                    "option chain, or wrong price row. Run `python main.py "
                    "--clear-cache` and rescan if this looks wrong.",
                    strike, contract.symbol, drift_pct * 100, underlying_price,
                )
        return best_snap

    async def option_snapshot_for_strike(
        self,
        contract: Stock,
        *,
        underlying_price: float,
        right: str,
        strike: float,
        dte_target: int = 0,
        dte_min: int = 0,
        dte_max: int = 1,
        wait_seconds: float = 5.0,
        chain_params: Optional[dict] = None,
    ) -> Optional[OptionSnapshot]:
        """Return a market snapshot for one explicit option strike.

        This is used by the manual scalper UI. Automatic strategy
        selection still goes through ``atm_option_snapshot`` so an
        override cannot accidentally affect strategy modules.
        """
        if chain_params is None:
            chain_params = await self.get_option_chain_params(contract)
        if not chain_params:
            return None

        today = datetime.utcnow().date()

        def _dte(yyyymmdd: str) -> int:
            try:
                d = datetime.strptime(yyyymmdd, "%Y%m%d").date()
            except ValueError:
                return -1
            return (d - today).days

        expiries = [(e, _dte(e)) for e in chain_params["expirations"]]
        expiries = [(e, d) for e, d in expiries if dte_min <= d <= dte_max]
        if not expiries:
            return None
        expiry, dte = min(expiries, key=lambda t: abs(t[1] - dte_target))

        strike_f = float(strike)
        option_right = str(right or "").strip().upper()
        if option_right not in ("C", "P"):
            return None

        opt = Option(
            contract.symbol,
            expiry,
            strike_f,
            option_right,
            "SMART",
            tradingClass=chain_params.get("trading_class"),
        )
        opt.currency = "USD"
        with suppress_error_codes(200):
            try:
                qualified = await self.ib.qualifyContractsAsync(opt)
            except Exception as e:  # noqa: BLE001
                log.debug(
                    "Manual option strike qualify raised for %s %s %.2f%s: %s",
                    contract.symbol, expiry, strike_f, option_right, e,
                )
                return None
        if not qualified:
            return None
        return await self._quote_one_option(
            qualified[0],
            expiry,
            dte,
            option_right,
            strike_f,
            underlying_price,
            wait_seconds,
        )

    async def _quote_one_option(
        self,
        opt: Option,
        expiry: str,
        dte: int,
        right: str,
        strike: float,
        underlying_price: float,
        wait_seconds: float,
    ) -> Optional[OptionSnapshot]:
        """Subscribe to market data for one already-qualified option,
        wait briefly for ticks + Greeks to populate, then return an
        :class:`OptionSnapshot`. Factored out of ``atm_option_snapshot``
        so multiple strikes can be quoted in parallel via
        ``asyncio.gather``.
        """
        # Subscribe to market data (ask for volume, OI, and IV via generic ticks).
        # Contract-specific volume is read from the option ticker's own
        # ``volume`` field, not generic ``callVolume``/``putVolume``.
        # 100 = Option Volume, 101 = Option Open Interest, 106 = Option IV.
        def _subscribe_and_wait(snapshot_mode: bool):
            return self.ib.reqMktData(
                opt, "100,101,106",
                snapshot=snapshot_mode, regulatorySnapshot=False,
            )

        def _pick(tkr, *names):
            """First positive-float attribute across names (handles delayed
            fields like ``delayedBid`` / ``delayedAsk`` / ``delayedLast``)."""
            for n in names:
                v = getattr(tkr, n, None)
                if v is None:
                    continue
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    continue
                if fv > 0 and not math.isnan(fv) and not math.isinf(fv):
                    return fv
            return None

        def _pick_nonnegative(tkr, *names):
            for n in names:
                v = getattr(tkr, n, None)
                if v is None:
                    continue
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    continue
                if fv >= 0 and not math.isnan(fv) and not math.isinf(fv):
                    return fv
            return None

        # Wait long enough for either live or delayed ticks to settle.
        # We want three things from IBKR before we stop listening:
        #   1. two-sided quote (bid + ask)
        #   2. IV / modelGreeks
        #   3. open interest (callOpenInterest / putOpenInterest)
        #   4. exact contract volume (Ticker.volume / delayedVolume)
        # The OI tick in particular often arrives 1-2 seconds AFTER prices
        # and IV. If we exit too early, the liquidity-aware chooser
        # sees OI=None for every candidate strike and falls back to
        # "closest ATM" instead of "most liquid".
        effective_wait = max(wait_seconds, 10.0)

        ticker = _subscribe_and_wait(snapshot_mode=False)
        received_any = False
        # Once we've seen prices, keep waiting up to this long to let
        # IV + OI arrive. Most chains deliver all three within 2-4s.
        GRACE_AFTER_PRICES_S = 4.0
        first_seen_at: Optional[float] = None
        oi_key = "callOpenInterest" if right == "C" else "putOpenInterest"
        try:
            deadline = asyncio.get_event_loop().time() + effective_wait
            while asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.25)
                bid = _pick(ticker, "bid", "delayedBid")
                ask = _pick(ticker, "ask", "delayedAsk")
                last = _pick(ticker, "last", "delayedLast", "close", "delayedClose")
                if (bid is not None and ask is not None) or last is not None:
                    if not received_any:
                        received_any = True
                        first_seen_at = asyncio.get_event_loop().time()

                    iv_seen = False
                    mg = getattr(ticker, "modelGreeks", None)
                    if mg and getattr(mg, "impliedVol", None):
                        iv_seen = True
                    if not iv_seen:
                        ivv = getattr(ticker, "impliedVolatility", None)
                        try:
                            if ivv is not None and not math.isnan(float(ivv)):
                                iv_seen = True
                        except (TypeError, ValueError):
                            pass

                    # OI ticks: ib_async exposes them as plain attrs on
                    # the Ticker object. A value of -1 means "not yet
                    # reported", so treat it like None.
                    oi_raw = getattr(ticker, oi_key, None)
                    oi_seen = False
                    if oi_raw is not None:
                        try:
                            oi_val = float(oi_raw)
                            if not math.isnan(oi_val) and oi_val >= 0:
                                oi_seen = True
                        except (TypeError, ValueError):
                            pass
                    volume_seen = (
                        _pick_nonnegative(ticker, "volume", "delayedVolume")
                        is not None
                    )

                    # Stop as soon as we have IV, OI, and exact contract
                    # volume, or once the grace window has elapsed.
                    if iv_seen and oi_seen and volume_seen:
                        break
                    if (
                        first_seen_at is not None
                        and asyncio.get_event_loop().time() - first_seen_at >= GRACE_AFTER_PRICES_S
                    ):
                        break
        finally:
            self.ib.cancelMktData(opt)

        # Fallback to one-shot snapshot if streaming returned nothing.
        if not received_any:
            try:
                snap_ticker = _subscribe_and_wait(snapshot_mode=True)
                deadline = asyncio.get_event_loop().time() + max(4.0, effective_wait / 2)
                while asyncio.get_event_loop().time() < deadline:
                    await asyncio.sleep(0.25)
                    if (
                        _pick(snap_ticker, "bid", "delayedBid") is not None
                        or _pick(snap_ticker, "ask", "delayedAsk") is not None
                        or _pick(snap_ticker, "last", "delayedLast", "close", "delayedClose") is not None
                    ):
                        received_any = True
                        ticker = snap_ticker
                        break
            except Exception:  # noqa: BLE001
                pass

        if not received_any:
            dump_attrs = (
                "bid", "ask", "last", "close",
                "delayedBid", "delayedAsk", "delayedLast", "delayedClose",
                "delayedVolume",
                "bidSize", "askSize", "lastSize",
                "high", "low", "volume",
                "impliedVolatility", "modelGreeks",
                "callOpenInterest", "putOpenInterest",
                "callVolume", "putVolume",
                "halted", "marketDataType",
            )
            snapshot_dump = {}
            for attr in dump_attrs:
                try:
                    v = getattr(ticker, attr, None)
                    if v is None:
                        continue
                    if attr == "modelGreeks" and v is not None:
                        snapshot_dump[attr] = {
                            "iv": getattr(v, "impliedVol", None),
                            "delta": getattr(v, "delta", None),
                            "gamma": getattr(v, "gamma", None),
                        }
                    else:
                        snapshot_dump[attr] = v
                except Exception:  # noqa: BLE001
                    pass
            con_id = getattr(opt, "conId", None)
            log.warning(
                "No option market data for %s %s %s %s after %.1fs "
                "(MARKET_DATA_TYPE=%d, conId=%s). Ticker state: %s.",
                opt.symbol, expiry, strike, right, effective_wait,
                self.market_data_type, con_id, snapshot_dump or "empty",
            )
        else:
            log.debug(
                "Option ticks for %s %s %s %s: bid=%s ask=%s last=%s vol=%s iv=%s",
                opt.symbol, expiry, strike, right,
                _pick(ticker, "bid", "delayedBid"),
                _pick(ticker, "ask", "delayedAsk"),
                _pick(ticker, "last", "delayedLast"),
                _pick_nonnegative(ticker, "volume", "delayedVolume"),
                getattr(ticker, "impliedVolatility", None),
            )

        bid = _pick(ticker, "bid", "delayedBid")
        ask = _pick(ticker, "ask", "delayedAsk")
        last = _pick(ticker, "last", "delayedLast", "close", "delayedClose")
        mid = None
        if bid is not None and ask is not None:
            mid = (bid + ask) / 2.0
        spread_pct = None
        if mid and mid > 0 and bid is not None and ask is not None:
            spread_pct = (ask - bid) / mid

        oi = None
        if right == "C":
            oi = getattr(ticker, "callOpenInterest", None)
        else:
            oi = getattr(ticker, "putOpenInterest", None)
        vol = _pick_nonnegative(ticker, "volume", "delayedVolume")

        iv = None
        delta = None
        mg = getattr(ticker, "modelGreeks", None)
        if mg:
            iv = getattr(mg, "impliedVol", None)
            delta = getattr(mg, "delta", None)
        if iv is None:
            iv = getattr(ticker, "impliedVolatility", None)

        def _clean(v):
            if v is None:
                return None
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            if math.isnan(f) or math.isinf(f):
                return None
            return f

        def _clean_int(v):
            if v is None:
                return None
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            if math.isnan(f) or math.isinf(f) or f < 0:
                return None
            return int(f)

        return OptionSnapshot(
            symbol=opt.symbol,
            expiry=expiry,
            dte=dte,
            right=right,
            strike=float(strike),
            underlying_price=float(underlying_price),
            bid=_clean(bid),
            ask=_clean(ask),
            mid=_clean(mid),
            last=_clean(last),
            iv=_clean(iv),
            delta=_clean(delta),
            volume=_clean_int(vol),
            open_interest=_clean_int(oi),
            spread_pct=_clean(spread_pct),
        )
