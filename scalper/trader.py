"""SPY scalper paper-trader (PR3).

Hooks into :class:`ScalperEngine` FIRE events and turns them into real
(paper-account) IBKR option orders. Manages each open position's
exits — half-off at 1R, trailing stop on 5s swings, hard option-price
stop, and a catch-all time stop. Tracks realized P&L per ET trading
date and blocks new entries once the daily loss cap is hit.

Design notes:

* Stops/targets are tracked against the SPY UNDERLYING price. When
  the underlying breaches a level we close the OPTION at market.
  Exits stay underlying-led; entry sizing uses option delta when
  available so risk can be capped before the order is sent.
* The trader runs entirely inside the same FastAPI process as the
  feed + engine (a "third client_id" already established in PR1).
* Order placement uses the existing :meth:`IBKRClient.place_limit` /
  :meth:`place_market` wrappers added in this PR.
"""
from __future__ import annotations

import asyncio
import logging
import math
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Deque, List, Optional

from ib_async import Option

from .feed import Bar, SpyFeed
from .signals import Direction, FireSignal

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Position model
# --------------------------------------------------------------------------- #
@dataclass
class PositionLeg:
    id: str
    qty_initial: int
    qty_open: int
    underlying_stop: float
    underlying_target1: float
    closed: bool = False
    manual_trail_swings: bool = False
    trail_active: bool = False
    realized_pnl_usd: float = 0.0
    close_reason: Optional[str] = None
    close_ts: Optional[datetime] = None
    entry_underlying: Optional[float] = None
    initial_R: Optional[float] = None


@dataclass
class Position:
    id: str
    direction: Direction
    strategy: str
    contract: Any                  # ib_async.Option (qualified)
    snapshot: dict                 # OptionSnapshot dict at entry
    qty_initial: int
    qty_open: int
    entry_ts: datetime
    entry_fill_price: float        # avg option price (per contract)
    underlying_at_entry: float
    entry_vwap: Optional[float]
    underlying_stop: float         # current stop (mutable)
    underlying_target1: float
    underlying_target2: Optional[float]
    initial_R: float               # |trigger - underlying_stop|
    stop_buffer: float
    max_hold_seconds: Optional[int] = None
    fail_fast_seconds: Optional[int] = None
    fail_fast_min_r: Optional[float] = None
    half_taken: bool = False
    trail_active: bool = False
    closed: bool = False
    realized_pnl_usd: float = 0.0  # cumulative for this position
    close_reason: Optional[str] = None
    close_ts: Optional[datetime] = None  # wall time when last contracts closed
    last_underlying: float = 0.0
    best_underlying: float = 0.0
    manual: bool = False
    manual_trail_swings: bool = False  # manual-only: 5s swing trailing when True
    legs: List[PositionLeg] = field(default_factory=list)
    last_option_bid: Optional[float] = None
    last_option_ask: Optional[float] = None
    last_option_mid: Optional[float] = None
    last_option_quote_ts: Optional[datetime] = None
    last_option_mark_source: Optional[str] = None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["direction"] = self.direction.value
        d["entry_ts"] = self.entry_ts.isoformat()
        d["close_ts"] = self.close_ts.isoformat() if self.close_ts else None
        d["last_option_quote_ts"] = (
            self.last_option_quote_ts.isoformat()
            if self.last_option_quote_ts else None
        )
        d["legs"] = []
        for leg in self.legs:
            leg_d = asdict(leg)
            leg_d["close_ts"] = leg.close_ts.isoformat() if leg.close_ts else None
            d["legs"].append(leg_d)
        if self.last_option_quote_ts is not None:
            now = datetime.now(self.last_option_quote_ts.tzinfo)
            d["last_option_quote_age_s"] = max(
                0.0,
                (now - self.last_option_quote_ts).total_seconds(),
            )
        else:
            d["last_option_quote_age_s"] = None
        if self.last_option_mid is not None and self.qty_open > 0:
            unrealized = (
                (self.last_option_mid - self.entry_fill_price)
                * self.qty_open
                * 100.0
            )
            d["unrealized_pnl_usd"] = unrealized
            d["open_pnl_usd"] = self.realized_pnl_usd + unrealized
        else:
            d["unrealized_pnl_usd"] = None
            d["open_pnl_usd"] = self.realized_pnl_usd
        if self.last_option_bid is not None and self.qty_open > 0:
            bid_unrealized = (
                (self.last_option_bid - self.entry_fill_price)
                * self.qty_open
                * 100.0
            )
            d["unrealized_pnl_bid_usd"] = bid_unrealized
            d["open_pnl_bid_usd"] = self.realized_pnl_usd + bid_unrealized
        else:
            d["unrealized_pnl_bid_usd"] = None
            d["open_pnl_bid_usd"] = None
        d["contract"] = {
            "symbol": getattr(self.contract, "symbol", None),
            "expiry": getattr(self.contract, "lastTradeDateOrContractMonth", None),
            "strike": getattr(self.contract, "strike", None),
            "right": getattr(self.contract, "right", None),
        }
        return d


# --------------------------------------------------------------------------- #
# Trader
# --------------------------------------------------------------------------- #
class PaperTrader:
    """Manages one concurrent position per direction. Stateless across
    restarts — open positions are NOT persisted and will be orphaned if
    the process dies mid-trade. Acceptable for paper. PR4 (live) would
    want a position store.
    """

    def __init__(
        self,
        client,                    # IBKRClient (scalper-dedicated)
        feed: SpyFeed,
        cfg,                       # ScannerConfig
        telegram=None,
        store=None,                # ScalperStore (optional, persistence)
    ) -> None:
        self.client = client
        self.feed = feed
        self.cfg = cfg
        self.telegram = telegram
        self.store = store

        self.open_positions: List[Position] = []
        self.closed_positions: Deque[Position] = deque(maxlen=200)
        self._realized_pnl_today: float = 0.0
        self._pnl_session_date: Optional[str] = None
        self._last_entry_skip: Optional[dict] = None
        self._loss_cooldown_until: dict[Direction, datetime] = {}
        self._same_direction_losses: dict[Direction, int] = {
            Direction.LONG: 0,
            Direction.SHORT: 0,
        }
        self._direction_locked: dict[Direction, bool] = {
            Direction.LONG: False,
            Direction.SHORT: False,
        }
        self._quote_tickers: dict[str, Any] = {}
        self._quote_handlers: dict[str, Callable[[Any], None]] = {}
        self._quote_subscribe_attempt_ts: dict[str, datetime] = {}
        self._last_monitor_heartbeat_ts: Optional[datetime] = None
        self._last_order_ack_ts: Optional[datetime] = None

        self._manage_lock: Optional[asyncio.Lock] = None
        self._started = False
        # 5s swing buffer for trailing stop. Lazily populated.
        self._recent_lows: Deque[float] = deque(
            maxlen=max(cfg.scalper_trail_swing_bars, 1)
        )
        self._recent_highs: Deque[float] = deque(
            maxlen=max(cfg.scalper_trail_swing_bars, 1)
        )

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        if self._started:
            return
        self.feed.on_bar_5s(self._on_bar_5s)
        self._started = True
        log.info(
            "PaperTrader started - qty=%d, risk_sizing=%s, max_risk=$%.2f, "
            "max_contracts=%d, target1=%.1fR, target2=%.1fR, "
            "trail_bars=%d, trail_lock=%s, trail_giveback=%.2fR, "
            "max_hold=%ds, fail_fast=%ds/%.2fR, "
            "stop_mode=%s, target_mode=%s, daily_loss_cap=%.2f",
            self.cfg.scalper_trade_qty,
            self.cfg.scalper_risk_sizing_enabled,
            self.cfg.scalper_max_risk_per_trade_usd,
            self.cfg.scalper_max_trade_contracts,
            self.cfg.scalper_target1_r_multiple,
            self.cfg.scalper_target2_r_multiple,
            self.cfg.scalper_trail_swing_bars,
            getattr(self.cfg, "scalper_trail_r_lock_enabled", True),
            getattr(self.cfg, "scalper_trail_chandelier_r_mult", 1.0),
            self.cfg.scalper_max_hold_seconds,
            self.cfg.scalper_fail_fast_seconds,
            self.cfg.scalper_fail_fast_min_r,
            self._underlying_stop_mode(),
            self._underlying_target_mode(),
            self.cfg.scalper_daily_loss_cap_usd,
        )

    async def stop(self) -> None:
        if bool(getattr(self.cfg, "scalper_close_positions_on_shutdown", False)):
            for pos in list(self.open_positions):
                try:
                    await self._close_at_market(
                        pos, "engine shutdown", qty=pos.qty_open
                    )
                except Exception:  # noqa: BLE001
                    log.exception("close-on-stop failed")
        elif self.open_positions:
            log.warning(
                "PaperTrader shutdown: leaving %d open IBKR position(s) untouched; "
                "app-managed SL/TP/trailing are inactive while the app is closed",
                len(self.open_positions),
            )
            for pos in list(self.open_positions):
                self._persist_position(pos)
        for pos in list(self.open_positions):
            self._unsubscribe_position_quote(pos)
        self._started = False

    # ------------------------------------------------------------------ #
    # entry path (called from ScalperEngine)
    # ------------------------------------------------------------------ #
    def can_enter(self) -> tuple[bool, str]:
        self._roll_session()
        if not self.cfg.scalper_trade_enabled:
            return False, "trading disabled"
        if self._realized_pnl_today <= self.cfg.scalper_daily_loss_cap_usd:
            return False, (
                f"daily loss cap hit "
                f"({self._realized_pnl_today:.2f} <= "
                f"{self.cfg.scalper_daily_loss_cap_usd:.2f})"
            )
        return True, ""

    async def on_fire(
        self, sig: FireSignal, snapshot: Optional[dict]
    ) -> Optional[str]:
        """Process one FIRE signal. Returns ``None`` if a position was
        opened, or a short string describing why no trade was placed."""
        ok, reason = self.can_enter()
        if not ok:
            self._record_skip(sig, reason)
            log.info("PaperTrader skipping FIRE: %s", reason)
            return reason
        # Block pyramiding into the same direction.
        if any(p.direction == sig.direction and not p.closed
               for p in self.open_positions):
            msg = f"already open {sig.direction.value} position"
            self._record_skip(sig, msg)
            log.info("Already long %s — skipping new entry", sig.direction.value)
            return msg
        if not snapshot or snapshot.get("mid") in (None, 0):
            msg = "no usable option snapshot/mid"
            self._record_skip(sig, msg)
            log.warning("PaperTrader skipping FIRE: no usable mid in snapshot")
            return msg
        cooldown_reason = self._direction_cooldown_reason(sig)
        if cooldown_reason:
            self._record_skip(sig, cooldown_reason)
            log.info("PaperTrader skipping FIRE: %s", cooldown_reason)
            return cooldown_reason

        try:
            return await self._enter(sig, snapshot)
        except Exception as e:  # noqa: BLE001
            log.exception("PaperTrader entry failed")
            err_msg = f"entry exception: {e}"
            self._record_skip(sig, err_msg)
            return err_msg

    # ------------------------------------------------------------------ #
    # 5s bar processor — drives exits for all open positions
    # ------------------------------------------------------------------ #
    async def manual_buy_option(
        self,
        *,
        direction: Direction,
        snapshot: dict,
        quantity: int,
        underlying_price: float,
        vwap: Optional[float] = None,
        manual_trail_swings: bool = False,
        level_points: Optional[float] = None,
        underlying_stop: Optional[float] = None,
        underlying_target1: Optional[float] = None,
        reason: Optional[str] = None,
    ) -> dict:
        """Manually buy an option and track it in the scalper position list."""
        sig = self._manual_signal(
            direction=direction,
            underlying_price=underlying_price,
            vwap=vwap,
            reason=reason or f"Manual chart BUY {direction.value}",
        )
        if not self._started:
            self._record_skip(sig, "trader stopped")
            return {"ok": False, "error": "trader stopped"}

        ok, reason = self.can_enter()
        if not ok:
            self._record_skip(sig, reason)
            return {"ok": False, "error": reason}

        try:
            qty = int(quantity)
        except (TypeError, ValueError):
            qty = 0
        if qty <= 0:
            return {"ok": False, "error": "quantity must be >= 1"}

        max_manual = max(int(getattr(self.cfg, "scalper_manual_max_trade_contracts", 10)), 1)
        if qty > max_manual:
            return {
                "ok": False,
                "error": f"quantity {qty} exceeds manual max contracts {max_manual}",
                "max_contracts": max_manual,
            }

        if any(p.direction == direction and not p.closed for p in self.open_positions):
            msg = f"already open {direction.value} position"
            self._record_skip(sig, msg)
            return {"ok": False, "error": msg}

        try:
            entry_price = float(underlying_price)
        except (TypeError, ValueError):
            msg = "invalid SPY entry price"
            self._record_skip(sig, msg)
            return {"ok": False, "error": msg}
        if entry_price <= 0:
            msg = "invalid SPY entry price"
            self._record_skip(sig, msg)
            return {"ok": False, "error": msg}

        explicit_stop: Optional[float] = None
        explicit_tp: Optional[float] = None
        if underlying_stop is not None or underlying_target1 is not None:
            if underlying_stop is None or underlying_target1 is None:
                msg = "chart limit requires both SL and TP"
                self._record_skip(sig, msg)
                return {"ok": False, "error": msg}
            try:
                explicit_stop = float(underlying_stop)
                explicit_tp = float(underlying_target1)
            except (TypeError, ValueError):
                msg = "chart SL and TP must be numeric"
                self._record_skip(sig, msg)
                return {"ok": False, "error": msg}
            if explicit_stop <= 0 or explicit_tp <= 0:
                msg = "chart SL and TP must be positive SPY prices"
                self._record_skip(sig, msg)
                return {"ok": False, "error": msg}
            if direction == Direction.LONG:
                if explicit_stop >= entry_price:
                    msg = "long stop must be below entry SPY price"
                    self._record_skip(sig, msg)
                    return {"ok": False, "error": msg}
                if explicit_tp <= entry_price:
                    msg = "long TP must be above entry SPY price"
                    self._record_skip(sig, msg)
                    return {"ok": False, "error": msg}
            else:
                if explicit_stop <= entry_price:
                    msg = "short stop must be above entry SPY price"
                    self._record_skip(sig, msg)
                    return {"ok": False, "error": msg}
                if explicit_tp >= entry_price:
                    msg = "short TP must be below entry SPY price"
                    self._record_skip(sig, msg)
                    return {"ok": False, "error": msg}

        try:
            mid = float(snapshot.get("mid"))
        except (TypeError, ValueError, AttributeError):
            mid = 0.0
        if mid <= 0:
            msg = "no usable option snapshot/mid"
            self._record_skip(sig, msg)
            return {"ok": False, "error": msg}

        contract, qualify_error = await self._qualified_option_from_snapshot(snapshot)
        if qualify_error:
            self._record_skip(sig, qualify_error)
            return {"ok": False, "error": qualify_error}

        fill_price, fill_error = await self._buy_with_reprice(
            contract,
            qty,
            mid,
            sig=sig,
            underlying_r=0.0,
            enforce_quote_filters=False,
            initial_bid=snapshot.get("bid"),
            initial_ask=snapshot.get("ask"),
            price_mode=getattr(self.cfg, "scalper_manual_entry_price_mode", "ask"),
        )
        if fill_price is None:
            msg = fill_error or "manual entry limit not filled"
            self._record_skip(sig, msg)
            return {"ok": False, "error": msg}
        self._last_order_ack_ts = self._now_like_feed()

        spread = max(
            float(getattr(self.cfg, "scalper_manual_default_level_points", 0.40)),
            5e-3,
        )
        if level_points is not None:
            try:
                lp = float(level_points)
                if lp > 0:
                    spread = max(min(lp, 50.0), 5e-3)
            except (TypeError, ValueError):
                pass
        if direction == Direction.LONG:
            init_stop = entry_price - spread
            init_tp = entry_price + spread
        else:
            init_stop = entry_price + spread
            init_tp = entry_price - spread
        if explicit_stop is not None:
            init_stop = explicit_stop
        if explicit_tp is not None:
            init_tp = explicit_tp
        initial_r = abs(entry_price - float(init_stop))

        pos_id = uuid.uuid4().hex[:8]
        legs = [
            PositionLeg(
                id=f"L{i}",
                qty_initial=1,
                qty_open=1,
                underlying_stop=init_stop,
                underlying_target1=init_tp,
                manual_trail_swings=bool(manual_trail_swings),
                entry_underlying=entry_price,
                initial_R=initial_r,
            )
            for i in range(1, qty + 1)
        ]

        pos = Position(
            id=pos_id,
            direction=direction,
            strategy="manual",
            contract=contract,
            snapshot=snapshot,
            qty_initial=qty,
            qty_open=qty,
            entry_ts=sig.ts,
            entry_fill_price=fill_price,
            underlying_at_entry=entry_price,
            entry_vwap=vwap,
            underlying_stop=init_stop,
            underlying_target1=init_tp,
            underlying_target2=None,
            initial_R=initial_r,
            stop_buffer=0.0,
            last_underlying=entry_price,
            best_underlying=entry_price,
            manual=True,
            manual_trail_swings=bool(manual_trail_swings),
            legs=legs,
            last_option_bid=snapshot.get("bid"),
            last_option_ask=snapshot.get("ask"),
            last_option_mid=fill_price,
            last_option_quote_ts=sig.ts,
            last_option_mark_source="entry_fill",
        )
        self.open_positions.append(pos)
        self._subscribe_position_quote(pos)
        self._last_entry_skip = None
        self._persist_position(pos)
        right = self._position_right(pos)
        log.info(
            "MANUAL ENTRY %s id=%s qty=%d %s%s @ option=%.2f SPY=%.2f",
            pos.direction.value,
            pos.id,
            qty,
            snapshot.get("strike"),
            right or "",
            fill_price,
            entry_price,
        )
        await self._notify(
            f"<b>MANUAL ENTRY {pos.direction.value}</b> {qty}x SPY "
            f"{snapshot.get('expiry')} {float(snapshot.get('strike', 0)):.2f}{right or ''} "
            f"@ {fill_price:.2f}\nSPY {entry_price:.2f}"
        )
        return {
            "ok": True,
            "action": "BUY",
            "quantity": qty,
            "fill_price": fill_price,
            "position": pos.to_dict(),
        }

    async def manual_close(
        self,
        *,
        quantity: int,
        right: Optional[str] = None,
    ) -> dict:
        """Close up to ``quantity`` contracts from tracked open positions."""
        try:
            qty_left = int(quantity)
        except (TypeError, ValueError):
            qty_left = 0
        if qty_left <= 0:
            return {"ok": False, "error": "quantity must be >= 1"}

        normalized_right = self._normalize_right(right)
        candidates = [
            p for p in reversed(self.open_positions)
            if not p.closed and p.qty_open > 0
        ]
        if normalized_right:
            candidates = [
                p for p in candidates
                if self._position_right(p) == normalized_right
            ]

        if not candidates:
            leg = f" {normalized_right}" if normalized_right else ""
            return {"ok": False, "error": f"no open{leg} scalper position to close"}

        closed: list[dict] = []
        # ``unfilled_attempts`` captures positions where we placed a
        # close order but the broker did not fill any contracts in
        # time (timeout, rejected, etc.). These are exposed to the
        # caller so the UI can show "close pending" / "close failed"
        # rather than silently dropping the request.
        unfilled_attempts: list[dict] = []
        for pos in candidates:
            if qty_left <= 0:
                break
            before = pos.qty_open
            close_qty = min(qty_left, before)
            result = await self._close_at_market(
                pos,
                "manual close",
                qty=close_qty,
                full=close_qty >= before,
            )
            after = 0 if pos.closed else pos.qty_open
            filled = max(0, before - after)
            if filled <= 0:
                # No contracts changed hands. Record the failed attempt
                # but keep iterating in case another candidate fills.
                unfilled_attempts.append({
                    "id": pos.id,
                    "direction": pos.direction.value,
                    "right": self._position_right(pos),
                    "requested": close_qty,
                    "status": result.get("status"),
                    "error": result.get("error"),
                })
                continue
            qty_left -= filled
            closed.append({
                "id": pos.id,
                "direction": pos.direction.value,
                "right": self._position_right(pos),
                "quantity": filled,
                "remaining": after,
                "realized_pnl_usd": pos.realized_pnl_usd,
                "closed": pos.closed,
            })

        if not closed:
            err_detail = (
                "; ".join(
                    f"{a['id']}: {a.get('error') or a.get('status') or 'unfilled'}"
                    for a in unfilled_attempts
                )
                if unfilled_attempts else None
            )
            return {
                "ok": False,
                "error": (
                    f"manual close order did not fill ({err_detail})"
                    if err_detail else "manual close order did not fill"
                ),
                "unfilled": unfilled_attempts,
            }

        out = {
            "ok": True,
            "action": "SELL",
            "requested_quantity": quantity,
            "closed_quantity": sum(c["quantity"] for c in closed),
            "remaining_request": qty_left,
            "closed": closed,
        }
        # Partial successes — some legs filled, others didn't. Mark
        # ok=True but expose the misses so the UI can offer a retry.
        if unfilled_attempts:
            out["unfilled"] = unfilled_attempts
            out["warning"] = (
                f"{len(unfilled_attempts)} close leg(s) did not fill"
            )
        return out

    async def flatten_manual_positions(
        self,
        *,
        reason: str = "manual safety flatten",
    ) -> dict:
        """Close all tracked manual positions. Used only by the opt-in
        manual deadman switch; automated strategy positions are ignored.
        """
        candidates = [
            p for p in list(self.open_positions)
            if p.manual and not p.closed and p.qty_open > 0
        ]
        if not candidates:
            return {"ok": True, "closed_quantity": 0, "closed": []}
        closed: list[dict] = []
        unfilled: list[dict] = []
        for pos in candidates:
            before = pos.qty_open
            result = await self._close_at_market(
                pos,
                reason,
                qty=before,
                full=True,
            )
            after = 0 if pos.closed else pos.qty_open
            filled = max(0, before - after)
            if filled > 0:
                closed.append({
                    "id": pos.id,
                    "direction": pos.direction.value,
                    "right": self._position_right(pos),
                    "quantity": filled,
                    "remaining": after,
                    "closed": pos.closed,
                })
            else:
                unfilled.append({
                    "id": pos.id,
                    "direction": pos.direction.value,
                    "right": self._position_right(pos),
                    "requested": before,
                    "status": result.get("status"),
                    "error": result.get("error"),
                })
        return {
            "ok": len(unfilled) == 0,
            "closed_quantity": sum(row["quantity"] for row in closed),
            "closed": closed,
            "unfilled": unfilled,
        }

    def _validate_underlying_levels(
        self,
        pos: Position,
        *,
        underlying_stop: Optional[float],
        underlying_target1: Optional[float],
    ) -> Optional[str]:
        eps = 5e-3
        entry = float(pos.underlying_at_entry)
        current = self._position_reference_underlying_price(pos)
        if pos.direction == Direction.LONG:
            if (
                underlying_stop is not None
                and current is not None
                and float(underlying_stop) >= current - eps
            ):
                return "for a long, stop must be below current SPY"
            if underlying_target1 is not None and float(underlying_target1) <= entry + eps:
                return "for a long, TP must be above entry SPY"
        else:
            if (
                underlying_stop is not None
                and current is not None
                and float(underlying_stop) <= current + eps
            ):
                return "for a short/put, stop must be above current SPY"
            if underlying_target1 is not None and float(underlying_target1) >= entry - eps:
                return "for a short/put, TP must be below entry SPY"
        return None

    def _position_reference_underlying_price(self, pos: Position) -> Optional[float]:
        """Best available current SPY price for validating chart edits."""
        latest = self._latest_underlying_price()
        if latest is not None and latest > 0:
            return latest
        try:
            value = float(pos.last_underlying)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    def update_position_underlying_levels(
        self,
        position_id: str,
        *,
        leg_id: Optional[str] = None,
        underlying_stop: Optional[float] = None,
        underlying_target1: Optional[float] = None,
        manual_trail_swings: Optional[bool] = None,
    ) -> dict:
        pid = str(position_id or "").strip()
        if not pid:
            return {"ok": False, "error": "position_id required"}
        pos = next(
            (p for p in self.open_positions if p.id == pid and not p.closed),
            None,
        )
        if pos is None:
            return {"ok": False, "error": "position not found or closed"}
        target_leg: Optional[PositionLeg] = None
        lid = str(leg_id or "").strip()
        if lid:
            if not pos.manual:
                return {"ok": False, "error": "contract legs apply only to manual positions"}
            target_leg = next(
                (
                    leg for leg in pos.legs
                    if leg.id == lid and not leg.closed and leg.qty_open > 0
                ),
                None,
            )
            if target_leg is None:
                return {"ok": False, "error": "manual contract leg not found or closed"}

        if manual_trail_swings is not None:
            if not pos.manual:
                return {
                    "ok": False,
                    "error": "swing trail applies only to manual positions",
                }
            enabled = bool(manual_trail_swings)
            if target_leg is not None:
                target_leg.manual_trail_swings = enabled
                if not enabled:
                    target_leg.trail_active = False
                if target_leg.entry_underlying is None:
                    target_leg.entry_underlying = float(pos.underlying_at_entry)
                if target_leg.initial_R is None or float(target_leg.initial_R or 0.0) <= 0:
                    target_leg.initial_R = abs(
                        float(target_leg.entry_underlying) - float(target_leg.underlying_stop)
                    )
            else:
                pos.manual_trail_swings = enabled
                for leg in self._open_manual_legs(pos):
                    leg.manual_trail_swings = enabled
                    if not enabled:
                        leg.trail_active = False
                    if leg.entry_underlying is None:
                        leg.entry_underlying = float(pos.underlying_at_entry)
                    if leg.initial_R is None or float(leg.initial_R or 0.0) <= 0:
                        leg.initial_R = abs(
                            float(leg.entry_underlying) - float(leg.underlying_stop)
                        )

        if underlying_stop is not None or underlying_target1 is not None:
            err = self._validate_underlying_levels(
                pos,
                underlying_stop=underlying_stop,
                underlying_target1=underlying_target1,
            )
            if err:
                return {"ok": False, "error": err}
        if target_leg is not None:
            if underlying_stop is not None:
                target_leg.underlying_stop = float(underlying_stop)
                if not target_leg.trail_active:
                    target_leg.entry_underlying = float(pos.underlying_at_entry)
                    target_leg.initial_R = abs(
                        float(pos.underlying_at_entry) - float(target_leg.underlying_stop)
                    )
            if underlying_target1 is not None:
                target_leg.underlying_target1 = float(underlying_target1)
            self._sync_manual_aggregate_levels(pos)
            self._persist_position(pos)
            log.info(
                "chart leg levels id=%s leg=%s SPY stop=%.2f TP=%.2f manual_trail=%s",
                pos.id,
                target_leg.id,
                target_leg.underlying_stop,
                target_leg.underlying_target1,
                getattr(target_leg, "manual_trail_swings", False),
            )
            return {"ok": True, "position": pos.to_dict()}

        if underlying_stop is not None:
            pos.underlying_stop = float(underlying_stop)
        if underlying_target1 is not None:
            pos.underlying_target1 = float(underlying_target1)
        if pos.manual and pos.legs and (underlying_stop is not None or underlying_target1 is not None):
            for leg in pos.legs:
                if leg.closed or leg.qty_open <= 0:
                    continue
                if underlying_stop is not None:
                    leg.underlying_stop = float(underlying_stop)
                    if not leg.trail_active:
                        leg.entry_underlying = float(pos.underlying_at_entry)
                        leg.initial_R = abs(
                            float(pos.underlying_at_entry) - float(leg.underlying_stop)
                        )
                if underlying_target1 is not None:
                    leg.underlying_target1 = float(underlying_target1)
        if pos.manual and pos.legs:
            self._sync_manual_aggregate_levels(pos)
        self._persist_position(pos)
        log.info(
            "chart levels id=%s SPY stop=%.2f TP=%.2f manual_trail=%s",
            pos.id,
            pos.underlying_stop,
            pos.underlying_target1,
            getattr(pos, "manual_trail_swings", False),
        )
        return {"ok": True, "position": pos.to_dict()}

    def _open_manual_legs(self, pos: Position) -> list[PositionLeg]:
        return [
            leg for leg in pos.legs
            if not leg.closed and int(leg.qty_open or 0) > 0
        ]

    def _sync_manual_aggregate_levels(self, pos: Position) -> None:
        """Keep legacy position-level fields useful when manual legs differ.

        For a legged manual position the row-level SL/TP represent the
        nearest still-open exit levels. The per-leg values remain the
        source of truth for actual exits.
        """
        legs = self._open_manual_legs(pos)
        if not legs:
            return
        if pos.direction == Direction.LONG:
            pos.underlying_stop = max(float(leg.underlying_stop) for leg in legs)
            pos.underlying_target1 = min(float(leg.underlying_target1) for leg in legs)
        else:
            pos.underlying_stop = min(float(leg.underlying_stop) for leg in legs)
            pos.underlying_target1 = max(float(leg.underlying_target1) for leg in legs)

    @staticmethod
    def _normalise_underlying_trigger_mode(value: object) -> str:
        mode = str(
            value or "touch"
        ).strip().lower()
        if mode in {"close", "closed", "confirm", "confirmed", "safer", "safe"}:
            return "close"
        return "touch"

    def _underlying_stop_mode(self) -> str:
        return self._normalise_underlying_trigger_mode(
            getattr(
                self.cfg,
                "scalper_underlying_stop_trigger_mode",
                getattr(self.cfg, "scalper_underlying_exit_trigger_mode", "touch"),
            )
        )

    def _underlying_target_mode(self) -> str:
        return self._normalise_underlying_trigger_mode(
            getattr(self.cfg, "scalper_underlying_target_trigger_mode", "touch")
        )

    def _bar_low_high_for_mode(self, bar: Bar, mode: str) -> tuple[float, float]:
        if self._normalise_underlying_trigger_mode(mode) == "close":
            close = float(bar.close)
            return close, close
        return float(bar.low), float(bar.high)

    def _safe_bar_low_high(self, bar: Bar) -> tuple[float, float]:
        return self._bar_low_high_for_mode(bar, self._underlying_stop_mode())

    def _favorable_bar_price(self, direction: Direction, bar: Bar) -> float:
        low, high = self._safe_bar_low_high(bar)
        return high if direction == Direction.LONG else low

    def _stop_hit(self, direction: Direction, bar: Bar, stop: float) -> bool:
        low, high = self._bar_low_high_for_mode(bar, self._underlying_stop_mode())
        if direction == Direction.LONG:
            return low <= float(stop)
        return high >= float(stop)

    def _target_hit(self, direction: Direction, bar: Bar, target: float) -> bool:
        low, high = self._bar_low_high_for_mode(bar, self._underlying_target_mode())
        if direction == Direction.LONG:
            return high >= float(target)
        return low <= float(target)

    # ------------------------------------------------------------------ #
    # 5s bar processor
    # ------------------------------------------------------------------ #
    def _on_bar_5s(self, bar: Bar) -> None:
        self._last_monitor_heartbeat_ts = self._now_like_feed()
        safe_low, safe_high = self._safe_bar_low_high(bar)
        self._recent_lows.append(safe_low)
        self._recent_highs.append(safe_high)
        self._maybe_reset_direction_locks(bar)
        if not self.open_positions:
            return
        try:
            asyncio.get_running_loop().create_task(self._locked_manage(bar))
        except RuntimeError:
            log.warning("PaperTrader: no running loop on bar")

    async def _locked_manage(self, bar: Bar) -> None:
        """Serialize exit logic: overlapping 5s bars used to spawn concurrent
        :meth:`_manage` tasks, so two runs could each SELL a full lot before
        either decremented ``qty_open`` — the second sell becomes sell-to-open
        (short) if IB already closed the long on the first order."""
        if self._manage_lock is None:
            self._manage_lock = asyncio.Lock()
        async with self._manage_lock:
            await self._manage(bar)

    async def _manage(self, bar: Bar) -> None:
        for pos in list(self.open_positions):
            if pos.closed:
                continue
            pos.last_underlying = bar.close
            if pos.direction == Direction.LONG:
                pos.best_underlying = max(
                    pos.best_underlying or pos.underlying_at_entry,
                    self._favorable_bar_price(pos.direction, bar),
                )
            else:
                pos.best_underlying = min(
                    pos.best_underlying or pos.underlying_at_entry,
                    self._favorable_bar_price(pos.direction, bar),
                )
            if pos.manual:
                await self._mark_position_quote(pos)
                hard_stop_reason = self._option_hard_stop_reason(pos)
                if hard_stop_reason is not None:
                    await self._close_at_market(
                        pos, hard_stop_reason, qty=pos.qty_open
                    )
                    continue
                if self._open_manual_legs(pos):
                    await self._manage_manual_legs(pos, bar)
                    if pos.closed:
                        continue
                    await self._mark_position_quote(pos)
                    continue
                stop_reason = "trail stop" if pos.half_taken else "stop hit"
                if self._stop_hit(pos.direction, bar, pos.underlying_stop):
                    await self._close_at_market(
                        pos, stop_reason, qty=pos.qty_open
                    )
                    continue
                # Mirror the legged early-arm in the legacy (non-legged)
                # manual path so behaviour is consistent across both.
                self._maybe_arm_manual_position_trail_early(pos)
                if not pos.half_taken:
                    if self._target_hit(pos.direction, bar, pos.underlying_target1):
                        await self._partial_exit_target1(pos)
                    if pos.closed:
                        continue
                if pos.half_taken and pos.underlying_target2 is not None:
                    if self._target_hit(pos.direction, bar, pos.underlying_target2):
                        await self._close_at_market(pos, "target2 final", qty=pos.qty_open)
                        continue
                if pos.trail_active and (
                    not pos.manual or pos.manual_trail_swings
                ):
                    self._update_trailing_stop(pos)
                await self._mark_position_quote(pos)
                continue
            now = bar.ts
            elapsed_s = (now - pos.entry_ts).total_seconds()
            await self._mark_position_quote(pos)

            hard_stop_reason = self._option_hard_stop_reason(pos)
            if hard_stop_reason is not None:
                await self._close_at_market(pos, hard_stop_reason, qty=pos.qty_open)
                continue

            # --- 1. Time stop ----------------------------------------------
            max_hold = (
                pos.max_hold_seconds
                if pos.max_hold_seconds is not None
                else self.cfg.scalper_max_hold_seconds
            )
            if elapsed_s >= max_hold:
                await self._close_at_market(pos, "time stop", qty=pos.qty_open)
                continue

            # --- 2. Stop hit (touch or close-confirmed, per config) --------
            # Distinguish a post-T1 trail-stop exit so observability /
            # alerts can show whether the stop closed in profit
            # (trail_stop) or at the original loss level (stop hit).
            stop_reason = "trail stop" if pos.half_taken else "stop hit"
            if self._stop_hit(pos.direction, bar, pos.underlying_stop):
                await self._close_at_market(pos, stop_reason, qty=pos.qty_open)
                continue

            # --- 3. Target1 → half-off + breakeven stop --------------------
            if (
                not pos.half_taken
                and (
                    pos.fail_fast_seconds
                    if pos.fail_fast_seconds is not None
                    else self.cfg.scalper_fail_fast_seconds
                ) > 0
                and elapsed_s >= (
                    pos.fail_fast_seconds
                    if pos.fail_fast_seconds is not None
                    else self.cfg.scalper_fail_fast_seconds
                )
                and not self._has_min_favorable_move(pos)
            ):
                await self._close_at_market(
                    pos,
                    "fail-fast no follow-through",
                    qty=pos.qty_open,
                )
                continue

            if not pos.half_taken:
                if self._target_hit(pos.direction, bar, pos.underlying_target1):
                    await self._partial_exit_target1(pos)
                if pos.closed:
                    continue

            if pos.half_taken and pos.underlying_target2 is not None:
                if self._target_hit(pos.direction, bar, pos.underlying_target2):
                    await self._close_at_market(pos, "target2 final", qty=pos.qty_open)
                    continue

            # --- 4. Trailing stop on recent 5s swings ----------------------
            if pos.trail_active:
                self._update_trailing_stop(pos)

            await self._mark_position_quote(pos)

    # ------------------------------------------------------------------ #
    # manual leg exits
    # ------------------------------------------------------------------ #
    async def _manage_manual_legs(self, pos: Position, bar: Bar) -> None:
        for leg in list(self._open_manual_legs(pos)):
            if pos.closed:
                return
            stop = float(leg.underlying_stop)
            target = float(leg.underlying_target1)
            if pos.direction == Direction.LONG:
                if self._stop_hit(pos.direction, bar, stop):
                    await self._close_at_market(
                        pos,
                        f"manual leg {leg.id} stop hit",
                        qty=leg.qty_open,
                        full=leg.qty_open >= pos.qty_open,
                        leg=leg,
                    )
                    continue
                # Early-arm trail before TP1: if MFE has reached
                # ``manual_trail_arm_at_r`` × leg.initial_R and
                # trailing is enabled, flip ``trail_active`` so
                # subsequent ratchets can pull the stop up while the
                # trade is still developing. The TP-anchored bump
                # still fires below when target1 actually touches.
                self._maybe_arm_manual_leg_trail_early(pos, leg)
                if not leg.trail_active and self._target_hit(pos.direction, bar, target):
                    if self._manual_leg_trail_enabled(pos, leg):
                        self._activate_manual_leg_trail(pos, leg)
                        self._update_manual_leg_trailing_stop(pos, leg)
                        continue
                    await self._close_at_market(
                        pos,
                        f"manual leg {leg.id} TP hit",
                        qty=leg.qty_open,
                        full=leg.qty_open >= pos.qty_open,
                        leg=leg,
                    )
                    continue
                if leg.trail_active:
                    # On the bar that touches target1 while trail was
                    # already armed (early-arm path), preserve the
                    # legacy TP-ratchet behaviour by anchoring the
                    # stop at TP if it isn't there yet.
                    if self._target_hit(pos.direction, bar, target):
                        self._ratchet_manual_leg_stop_to_tp(pos, leg)
                    self._update_manual_leg_trailing_stop(pos, leg)
            else:
                if self._stop_hit(pos.direction, bar, stop):
                    await self._close_at_market(
                        pos,
                        f"manual leg {leg.id} stop hit",
                        qty=leg.qty_open,
                        full=leg.qty_open >= pos.qty_open,
                        leg=leg,
                    )
                    continue
                self._maybe_arm_manual_leg_trail_early(pos, leg)
                if not leg.trail_active and self._target_hit(pos.direction, bar, target):
                    if self._manual_leg_trail_enabled(pos, leg):
                        self._activate_manual_leg_trail(pos, leg)
                        self._update_manual_leg_trailing_stop(pos, leg)
                        continue
                    await self._close_at_market(
                        pos,
                        f"manual leg {leg.id} TP hit",
                        qty=leg.qty_open,
                        full=leg.qty_open >= pos.qty_open,
                        leg=leg,
                    )
                    continue
                if leg.trail_active:
                    if self._target_hit(pos.direction, bar, target):
                        self._ratchet_manual_leg_stop_to_tp(pos, leg)
                    self._update_manual_leg_trailing_stop(pos, leg)
        if not pos.closed:
            self._sync_manual_aggregate_levels(pos)
            self._persist_position(pos)

    # ---------------- early-arm trail helpers (issue #1 fix) ----------------
    def _manual_leg_initial_r(self, pos: Position, leg: PositionLeg) -> float:
        """Resolve the leg's initial-R (entry → stop distance) defensively.

        Prefers ``leg.initial_R`` (set at entry). Falls back to
        ``|leg.entry_underlying − leg.underlying_stop|`` if the field
        is missing/zero (e.g. legs reloaded from a stale persistence
        store). Returns 0 when nothing usable is available.
        """
        try:
            r = float(leg.initial_R or 0.0)
        except (TypeError, ValueError):
            r = 0.0
        if r > 0:
            return r
        entry = (
            float(leg.entry_underlying)
            if leg.entry_underlying is not None
            else float(pos.underlying_at_entry)
        )
        return abs(entry - float(leg.underlying_stop))

    def _manual_leg_mfe_r(self, pos: Position, leg: PositionLeg) -> float:
        """Per-leg max favourable excursion in R-multiples.

        Uses ``pos.best_underlying`` (the position-level MFE — fine for
        the legged manual flow because all legs share an entry) and the
        leg's own initial_R. Returns 0 when R is unknown.
        """
        r = self._manual_leg_initial_r(pos, leg)
        if r <= 0:
            return 0.0
        entry = (
            float(leg.entry_underlying)
            if leg.entry_underlying is not None
            else float(pos.underlying_at_entry)
        )
        best = float(
            pos.best_underlying or pos.last_underlying or entry
        )
        if pos.direction == Direction.LONG:
            return max((best - entry) / r, 0.0)
        return max((entry - best) / r, 0.0)

    def _maybe_arm_manual_leg_trail_early(
        self, pos: Position, leg: PositionLeg,
    ) -> None:
        """Arm trailing on the leg WITHOUT ratcheting stop to TP.

        No-op if trail is disabled, already armed, R unknown, MFE
        below threshold, or the knob is set to 0 (legacy mode).
        """
        if leg.trail_active:
            return
        if not self._manual_leg_trail_enabled(pos, leg):
            return
        try:
            arm_r = float(getattr(self.cfg, "scalper_manual_trail_arm_at_r", 0.0) or 0.0)
        except (TypeError, ValueError):
            arm_r = 0.0
        if arm_r <= 0:
            return
        if self._manual_leg_mfe_r(pos, leg) < arm_r:
            return

        # Backfill leg fields the trail-update math relies on.
        if leg.entry_underlying is None:
            leg.entry_underlying = float(pos.underlying_at_entry)
        if leg.initial_R is None or float(leg.initial_R or 0.0) <= 0:
            leg.initial_R = abs(
                float(leg.entry_underlying) - float(leg.underlying_stop)
            )
        leg.trail_active = True
        log.info(
            "manual leg trail EARLY-ARM id=%s leg=%s mfe_r=%.2f stop=%.2f "
            "(swing/R-lock/chandelier will now ratchet)",
            pos.id, leg.id,
            self._manual_leg_mfe_r(pos, leg),
            leg.underlying_stop,
        )

    def _maybe_arm_manual_position_trail_early(self, pos: Position) -> None:
        """Position-level analogue of ``_maybe_arm_manual_leg_trail_early``
        for legacy non-legged manual positions. No-op if not manual,
        not trail-enabled, already past T1, or below the threshold."""
        if not pos.manual:
            return
        if not pos.manual_trail_swings:
            return
        if pos.half_taken or pos.trail_active:
            return
        try:
            arm_r = float(getattr(self.cfg, "scalper_manual_trail_arm_at_r", 0.0) or 0.0)
        except (TypeError, ValueError):
            arm_r = 0.0
        if arm_r <= 0:
            return
        r_value = float(pos.initial_R or 0.0)
        if r_value <= 0:
            return
        entry = float(pos.underlying_at_entry)
        best = float(pos.best_underlying or pos.last_underlying or entry)
        if pos.direction == Direction.LONG:
            mfe_r = max((best - entry) / r_value, 0.0)
        else:
            mfe_r = max((entry - best) / r_value, 0.0)
        if mfe_r < arm_r:
            return
        pos.trail_active = True
        log.info(
            "manual position trail EARLY-ARM id=%s mfe_r=%.2f stop=%.2f",
            pos.id, mfe_r, pos.underlying_stop,
        )

    def _ratchet_manual_leg_stop_to_tp(
        self, pos: Position, leg: PositionLeg,
    ) -> None:
        """Bump the leg stop to TP when TP touches and the leg is
        already trailing (e.g. from early-arm). Idempotent — only
        moves the stop if it isn't already at/past TP."""
        if pos.direction == Direction.LONG:
            if float(leg.underlying_stop) < float(leg.underlying_target1):
                leg.underlying_stop = float(leg.underlying_target1)
                log.info(
                    "manual leg TP-ratchet id=%s leg=%s stop→TP @ %.2f",
                    pos.id, leg.id, leg.underlying_stop,
                )
        else:
            if float(leg.underlying_stop) > float(leg.underlying_target1):
                leg.underlying_stop = float(leg.underlying_target1)
                log.info(
                    "manual leg TP-ratchet id=%s leg=%s stop→TP @ %.2f",
                    pos.id, leg.id, leg.underlying_stop,
                )

    def _manual_leg_trail_enabled(self, pos: Position, leg: PositionLeg) -> bool:
        return bool(
            getattr(leg, "manual_trail_swings", False)
            or getattr(pos, "manual_trail_swings", False)
        )

    def _activate_manual_leg_trail(self, pos: Position, leg: PositionLeg) -> None:
        leg.trail_active = True
        if leg.entry_underlying is None:
            leg.entry_underlying = float(pos.underlying_at_entry)
        if leg.initial_R is None or float(leg.initial_R or 0.0) <= 0:
            leg.initial_R = abs(float(leg.entry_underlying) - float(leg.underlying_stop))
        if pos.direction == Direction.LONG:
            leg.underlying_stop = max(
                float(leg.underlying_stop),
                float(leg.underlying_target1),
            )
        else:
            leg.underlying_stop = min(
                float(leg.underlying_stop),
                float(leg.underlying_target1),
            )
        log.info(
            "manual leg trail active id=%s leg=%s stop=%.2f",
            pos.id,
            leg.id,
            leg.underlying_stop,
        )

    def _trail_min_step(self) -> float:
        return max(
            float(getattr(self.cfg, "scalper_trail_min_improvement_points", 0.01)),
            0.0,
        )

    def _trail_buffer(self, pos: Position) -> float:
        return max(
            float(pos.stop_buffer or 0.0),
            float(getattr(self.cfg, "scalper_stop_buffer_cents", 0.05)),
            0.0,
        )

    @staticmethod
    def _trail_favorable_r(pos: Position, r_value: float) -> float:
        if r_value <= 0:
            return 0.0
        if pos.direction == Direction.LONG:
            best = float(pos.best_underlying or pos.last_underlying or pos.underlying_at_entry)
            return max((best - float(pos.underlying_at_entry)) / r_value, 0.0)
        best = float(pos.best_underlying or pos.last_underlying or pos.underlying_at_entry)
        return max((float(pos.underlying_at_entry) - best) / r_value, 0.0)

    def _trail_r_lock_candidate(self, pos: Position, r_value: float) -> Optional[float]:
        if not bool(getattr(self.cfg, "scalper_trail_r_lock_enabled", True)):
            return None
        if r_value <= 0:
            return None
        fav_r = self._trail_favorable_r(pos, r_value)
        lock_r: Optional[float] = None
        step2_trigger = float(getattr(self.cfg, "scalper_trail_lock_step2_trigger_r", 2.0))
        step2_stop = float(getattr(self.cfg, "scalper_trail_lock_step2_stop_r", 1.0))
        step1_trigger = float(getattr(self.cfg, "scalper_trail_lock_step1_trigger_r", 1.5))
        step1_stop = float(getattr(self.cfg, "scalper_trail_lock_step1_stop_r", 0.5))
        if step2_trigger > 0 and fav_r >= step2_trigger:
            lock_r = max(step2_stop, 0.0)
        elif step1_trigger > 0 and fav_r >= step1_trigger:
            lock_r = max(step1_stop, 0.0)
        if lock_r is None:
            return None
        entry = float(pos.underlying_at_entry)
        if pos.direction == Direction.LONG:
            return entry + lock_r * r_value
        return entry - lock_r * r_value

    def _trail_chandelier_candidate(self, pos: Position, r_value: float) -> Optional[float]:
        if not bool(getattr(self.cfg, "scalper_trail_chandelier_enabled", True)):
            return None
        if r_value <= 0:
            return None
        mult = max(float(getattr(self.cfg, "scalper_trail_chandelier_r_mult", 1.0)), 0.0)
        if mult <= 0:
            return None
        giveback = max(r_value * mult, self._trail_buffer(pos))
        best = float(pos.best_underlying or pos.last_underlying or pos.underlying_at_entry)
        if pos.direction == Direction.LONG:
            return best - giveback
        return best + giveback

    def _trail_swing_candidate(self, pos: Position) -> Optional[float]:
        buf = self._trail_buffer(pos)
        if pos.direction == Direction.LONG:
            if not self._recent_lows:
                return None
            return min(self._recent_lows) - buf
        if not self._recent_highs:
            return None
        return max(self._recent_highs) + buf

    def _best_trail_candidate(self, pos: Position, r_value: float) -> Optional[float]:
        candidates = [
            self._trail_swing_candidate(pos),
            self._trail_r_lock_candidate(pos, r_value),
            self._trail_chandelier_candidate(pos, r_value),
        ]
        valid = [float(c) for c in candidates if c is not None]
        if not valid:
            return None
        if pos.direction == Direction.LONG:
            return max(valid)
        return min(valid)

    def _apply_trailing_stop(self, pos: Position, current_stop: float, candidate: Optional[float]) -> Optional[float]:
        if candidate is None:
            return None
        step = self._trail_min_step()
        if pos.direction == Direction.LONG:
            if candidate > current_stop + step:
                return float(candidate)
        else:
            if candidate < current_stop - step:
                return float(candidate)
        return None

    def _update_manual_leg_trailing_stop(self, pos: Position, leg: PositionLeg) -> None:
        if leg.entry_underlying is None:
            leg.entry_underlying = float(pos.underlying_at_entry)
        r_value = float(leg.initial_R or 0.0)
        if r_value <= 0:
            r_value = abs(float(leg.entry_underlying) - float(leg.underlying_stop))
        if r_value <= 0:
            r_value = abs(float(leg.underlying_target1) - float(leg.entry_underlying))
        if r_value <= 0:
            return
        original_entry = pos.underlying_at_entry
        original_r = pos.initial_R
        pos.underlying_at_entry = float(leg.entry_underlying)
        pos.initial_R = r_value
        try:
            candidate = self._best_trail_candidate(pos, r_value)
        finally:
            pos.underlying_at_entry = original_entry
            pos.initial_R = original_r
        new_stop = self._apply_trailing_stop(pos, float(leg.underlying_stop), candidate)
        if new_stop is not None:
            leg.underlying_stop = new_stop

    # ------------------------------------------------------------------ #
    # entry / exit primitives
    # ------------------------------------------------------------------ #
    async def _enter(self, sig: FireSignal, snap: dict) -> Optional[str]:
        # Build & qualify the option contract from snapshot.
        right = snap["right"]
        contract = Option(
            symbol=snap["symbol"],
            lastTradeDateOrContractMonth=snap["expiry"],
            strike=float(snap["strike"]),
            right=right,
            exchange="SMART",
            currency="USD",
        )
        try:
            await self.client.ib.qualifyContractsAsync(contract)
        except Exception as e:  # noqa: BLE001
            msg = f"option qualify failed: {e}"
            self._record_skip(sig, msg)
            log.warning("qualify option failed: %s", e)
            return msg

        # Stop = the structural pullback extreme +/- a volatility-aware buffer.
        buf = self._stop_buffer(sig)
        target1_mult = float(
            sig.target1_r_mult
            if sig.target1_r_mult is not None
            else self.cfg.scalper_target1_r_multiple
        )
        if sig.stop_underlying_price is not None:
            stop = float(sig.stop_underlying_price)
            if sig.direction == Direction.LONG:
                R = sig.trigger_price - stop
                target1 = (
                    float(sig.target1_underlying_price)
                    if sig.target1_underlying_price is not None
                    else sig.trigger_price + R * target1_mult
                )
            else:
                R = stop - sig.trigger_price
                target1 = (
                    float(sig.target1_underlying_price)
                    if sig.target1_underlying_price is not None
                    else sig.trigger_price - R * target1_mult
                )
        elif sig.direction == Direction.LONG:
            stop = min(sig.pullback_extreme, sig.impulse_low) - buf
            R = sig.trigger_price - stop
            target1 = sig.trigger_price + R * target1_mult
        else:
            stop = max(sig.pullback_extreme, sig.impulse_high) + buf
            R = stop - sig.trigger_price
            target1 = sig.trigger_price - R * target1_mult

        stop_reject = self._stop_reject_reason(sig, R)
        if stop_reject is not None:
            self._record_skip(sig, stop_reject)
            log.info("PaperTrader skipping FIRE: %s", stop_reject)
            return stop_reject
        target2 = (
            float(sig.target2_underlying_price)
            if sig.target2_underlying_price is not None
            else self._target2(sig, R, target1)
        )

        qty = self._size_contracts(sig=sig, snap=snap, underlying_r=R)
        if qty <= 0:
            msg = "risk sizing returned qty=0"
            self._record_skip(sig, msg)
            log.info("PaperTrader skipping FIRE: %s", msg)
            return msg

        mid = float(snap["mid"])
        fill_price, fill_error = await self._buy_with_reprice(
            contract,
            qty,
            mid,
            sig=sig,
            underlying_r=R,
        )
        if fill_price is None:
            msg = (
                fill_error
                or f"entry limit not filled after {self.cfg.scalper_max_reprice_attempts} attempts"
            )
            self._record_skip(sig, msg)
            log.info(
                "Entry not filled/rejected after %d reprice attempts: %s",
                self.cfg.scalper_max_reprice_attempts,
                fill_error or "not filled",
            )
            return msg
        self._last_order_ack_ts = self._now_like_feed()

        pos = Position(
            id=uuid.uuid4().hex[:8],
            direction=sig.direction,
            strategy=sig.strategy,
            contract=contract,
            snapshot=snap,
            qty_initial=qty,
            qty_open=qty,
            entry_ts=sig.ts,
            entry_fill_price=fill_price,
            underlying_at_entry=sig.trigger_price,
            entry_vwap=sig.vwap,
            underlying_stop=stop,
            underlying_target1=target1,
            underlying_target2=target2,
            initial_R=R,
            stop_buffer=buf,
            max_hold_seconds=(
                int(sig.max_hold_seconds)
                if sig.max_hold_seconds is not None
                else int(self.cfg.scalper_max_hold_seconds)
            ),
            fail_fast_seconds=(
                int(sig.fail_fast_seconds)
                if sig.fail_fast_seconds is not None
                else int(self.cfg.scalper_fail_fast_seconds)
            ),
            fail_fast_min_r=(
                float(sig.fail_fast_min_r)
                if sig.fail_fast_min_r is not None
                else float(self.cfg.scalper_fail_fast_min_r)
            ),
            last_underlying=sig.trigger_price,
            best_underlying=sig.trigger_price,
            last_option_bid=snap.get("bid"),
            last_option_ask=snap.get("ask"),
            last_option_mid=fill_price,
            last_option_quote_ts=sig.ts,
            last_option_mark_source="entry_fill",
        )
        self.open_positions.append(pos)
        self._subscribe_position_quote(pos)
        self._last_entry_skip = None
        self._persist_position(pos)
        est_risk_total = self._estimated_risk_per_contract(snap, R) * qty
        log.info(
            "ENTRY %s id=%s %d×%s%s @ option=%.2f, SPY=%.2f, "
            "stop=%.2f, T1=%.2f, T2=%s (R=%.2f, est_risk=$%.2f)",
            pos.direction.value, pos.id, qty,
            snap["strike"], right,
            fill_price, sig.trigger_price, stop, target1,
            f"{target2:.2f}" if target2 is not None else "n/a",
            R, est_risk_total,
        )
        await self._notify(
            f"📥 <b>ENTRY {pos.direction.value}</b> {qty}× SPY "
            f"{snap['expiry']} {snap['strike']:.2f}{right} "
            f"@ {fill_price:.2f}\n"
            f"SPY {sig.trigger_price:.2f} · stop {stop:.2f} · T1 {target1:.2f} "
            f"(R={R:.2f}, risk~${est_risk_total:.0f})"
        )
        return None

    def _manual_signal(
        self,
        *,
        direction: Direction,
        underlying_price: float,
        vwap: Optional[float],
        reason: str,
    ) -> FireSignal:
        return FireSignal(
            ts=self._now_like_feed(),
            direction=direction,
            trigger_price=underlying_price,
            impulse_low=underlying_price,
            impulse_high=underlying_price,
            pullback_extreme=underlying_price,
            vwap=vwap,
            bias_ema_5m=None,
            reason=reason,
            strategy="manual",
        )

    def _now_like_feed(self) -> datetime:
        try:
            if self.feed.bars_5s:
                tz = self.feed.bars_5s[-1].ts.tzinfo
                if tz is not None:
                    return datetime.now(tz)
        except Exception:  # noqa: BLE001
            pass
        return datetime.now()

    async def _qualified_option_from_snapshot(
        self,
        snap: dict,
    ) -> tuple[Optional[Any], Optional[str]]:
        try:
            right = self._normalize_right(snap.get("right"))
            if right is None:
                return None, "option snapshot missing right"
            contract = Option(
                symbol=snap["symbol"],
                lastTradeDateOrContractMonth=snap["expiry"],
                strike=float(snap["strike"]),
                right=right,
                exchange="SMART",
                currency="USD",
            )
        except Exception as e:  # noqa: BLE001
            return None, f"invalid option snapshot: {e}"

        try:
            qualified = await self.client.ib.qualifyContractsAsync(contract)
        except Exception as e:  # noqa: BLE001
            log.warning("manual option qualify failed: %s", e)
            return None, f"option qualify failed: {e}"
        if not qualified:
            return None, "option qualify returned no contract"
        return qualified[0], None

    def _normalize_right(self, right: Optional[str]) -> Optional[str]:
        value = str(right or "").strip().upper()
        if value in ("C", "CALL", "LONG"):
            return "C"
        if value in ("P", "PUT", "SHORT"):
            return "P"
        return None

    def _position_right(self, pos: Position) -> Optional[str]:
        right = getattr(pos.contract, "right", None) or pos.snapshot.get("right")
        return self._normalize_right(right)

    def _stop_buffer(self, sig: FireSignal) -> float:
        base = max(
            float(
                sig.stop_buffer_points
                if sig.stop_buffer_points is not None
                else getattr(self.cfg, "scalper_stop_buffer_cents", 0.0)
            ),
            0.0,
        )
        atr = getattr(sig, "atr_1m", None)
        atr_mult = max(
            float(
                sig.stop_buffer_atr_mult
                if sig.stop_buffer_atr_mult is not None
                else getattr(self.cfg, "scalper_stop_buffer_atr_mult", 0.0)
            ),
            0.0,
        )
        if atr is None or atr <= 0 or atr_mult <= 0:
            return base
        return max(base, float(atr) * atr_mult)

    def _stop_reject_reason(self, sig: FireSignal, underlying_r: float) -> Optional[str]:
        if underlying_r <= 0:
            return f"invalid stop distance {underlying_r:.2f}"
        min_r = max(
            float(
                sig.min_stop_distance_points
                if sig.min_stop_distance_points is not None
                else getattr(self.cfg, "scalper_min_stop_distance_points", 0.0)
            ),
            0.0,
        )
        max_r = max(
            float(
                sig.max_stop_distance_points
                if sig.max_stop_distance_points is not None
                else getattr(self.cfg, "scalper_max_stop_distance_points", 0.0)
            ),
            0.0,
        )
        if min_r > 0 and underlying_r < min_r:
            return f"stop distance {underlying_r:.2f} < min {min_r:.2f}"
        if max_r > 0 and underlying_r > max_r:
            return f"stop distance {underlying_r:.2f} > max {max_r:.2f}"
        return None

    def _target2(
        self,
        sig: FireSignal,
        underlying_r: float,
        target1: float,
    ) -> Optional[float]:
        if underlying_r <= 0:
            return None
        target1_mult = float(
            sig.target1_r_mult
            if sig.target1_r_mult is not None
            else getattr(self.cfg, "scalper_target1_r_multiple", 1.0)
        )
        target2_mult = float(
            sig.target2_r_mult
            if sig.target2_r_mult is not None
            else getattr(self.cfg, "scalper_target2_r_multiple", 0.0)
        )
        r_mult = max(target2_mult, target1_mult)
        if sig.direction == Direction.LONG:
            r_target = sig.trigger_price + underlying_r * r_mult
            target = r_target
            if (
                getattr(self.cfg, "scalper_use_vwap_as_final_target", False)
                and sig.vwap is not None
                and sig.vwap > sig.trigger_price
            ):
                target = min(target, sig.vwap)
            return max(target, target1)

        r_target = sig.trigger_price - underlying_r * r_mult
        target = r_target
        if (
            getattr(self.cfg, "scalper_use_vwap_as_final_target", False)
            and sig.vwap is not None
            and sig.vwap < sig.trigger_price
        ):
            target = max(target, sig.vwap)
        return min(target, target1)

    def _has_min_favorable_move(self, pos: Position) -> bool:
        min_r = max(
            float(
                pos.fail_fast_min_r
                if pos.fail_fast_min_r is not None
                else getattr(self.cfg, "scalper_fail_fast_min_r", 0.0)
            ),
            0.0,
        )
        required = pos.initial_R * min_r
        if required <= 0:
            return True
        if pos.direction == Direction.LONG:
            return (pos.best_underlying - pos.underlying_at_entry) >= required
        return (pos.underlying_at_entry - pos.best_underlying) >= required

    def _estimated_risk_per_contract(self, snap: dict, underlying_r: float) -> float:
        try:
            delta = abs(float(snap.get("delta") or 0.0))
        except (TypeError, ValueError):
            delta = 0.0
        if delta <= 0 or underlying_r <= 0:
            return 0.0
        return float(underlying_r) * delta * 100.0

    def _size_contracts(self, *, sig: FireSignal, snap: dict, underlying_r: float) -> int:
        fallback_qty = max(int(self.cfg.scalper_trade_qty), 1)
        max_contracts = max(int(self.cfg.scalper_max_trade_contracts), 1)
        if not self.cfg.scalper_risk_sizing_enabled:
            return min(fallback_qty, max_contracts)

        risk_budget = float(self.cfg.scalper_max_risk_per_trade_usd)
        risk_per_contract = self._estimated_risk_per_contract(snap, underlying_r)
        if risk_budget <= 0 or risk_per_contract <= 0:
            log.info(
                "Risk sizing fallback %s: budget=%.2f risk_per_contract=%.2f",
                sig.direction.value, risk_budget, risk_per_contract,
            )
            return min(fallback_qty, max_contracts)

        qty = int(math.floor(risk_budget / risk_per_contract))
        if qty < 1:
            self._record_skip(
                sig,
                (
                    f"one contract risk ${risk_per_contract:.2f} exceeds "
                    f"budget ${risk_budget:.2f}"
                ),
            )
            log.info(
                "PaperTrader skipping %s: one contract risk %.2f exceeds "
                "budget %.2f",
                sig.direction.value, risk_per_contract, risk_budget,
            )
            return 0
        return min(qty, max_contracts)

    async def _buy_with_reprice(
        self,
        contract,
        qty: int,
        mid: float,
        *,
        sig: FireSignal,
        underlying_r: float,
        enforce_quote_filters: bool = True,
        initial_bid: Optional[float] = None,
        initial_ask: Optional[float] = None,
        price_mode: Optional[str] = None,
    ) -> tuple[Optional[float], Optional[str]]:
        attempts = max(self.cfg.scalper_max_reprice_attempts, 1)
        wait_s = max(
            float(
                getattr(
                    self.cfg,
                    "scalper_entry_reprice_seconds",
                    getattr(self.cfg, "scalper_option_max_fill_wait_seconds", 0.0),
                )
            ),
            0.5,
        )
        offset = max(float(getattr(self.cfg, "scalper_option_entry_limit_offset_cents", 0.0)), 0.0)
        max_chase = max(float(getattr(self.cfg, "scalper_option_max_chase_cents", 0.0)), 0.0)
        original_mid = float(mid)
        bid: Optional[float]
        ask: Optional[float]
        try:
            bid = float(initial_bid) if initial_bid is not None else None
        except (TypeError, ValueError):
            bid = None
        try:
            ask = float(initial_ask) if initial_ask is not None else None
        except (TypeError, ValueError):
            ask = None
        mode = str(price_mode or "mid").strip().lower()
        last_limit_px: Optional[float] = None
        last_status: Optional[str] = None
        for i in range(1, attempts + 1):
            move_reject = self._underlying_fill_move_reject(sig, underlying_r)
            if move_reject:
                return None, move_reject
            if max_chase > 0 and float(mid) - original_mid > max_chase:
                return None, (
                    f"option chase {float(mid) - original_mid:.2f} "
                    f"> {max_chase:.2f}"
                )
            base_px = float(mid)
            if mode in ("ask", "at_ask", "marketable", "marketable_limit"):
                if ask is not None and ask > 0:
                    base_px = max(base_px, float(ask))
            limit_px = round(base_px + offset, 2)
            if limit_px <= 0:
                return None, "entry limit price <= 0"
            last_limit_px = limit_px
            log.info(
                "Entry limit attempt %d/%d %s qty=%d limit=%.2f "
                "(mode=%s bid=%s mid=%.2f ask=%s)",
                i,
                attempts,
                getattr(contract, "localSymbol", None) or getattr(contract, "symbol", ""),
                qty,
                limit_px,
                mode,
                f"{bid:.2f}" if bid is not None else "n/a",
                float(mid),
                f"{ask:.2f}" if ask is not None else "n/a",
            )
            trade = self.client.place_limit(contract, "BUY", qty, limit_px)
            deadline = asyncio.get_event_loop().time() + wait_s
            while asyncio.get_event_loop().time() < deadline:
                move_reject = self._underlying_fill_move_reject(sig, underlying_r)
                if move_reject:
                    self.client.cancel_order(trade)
                    return None, move_reject
                status = getattr(trade.orderStatus, "status", "")
                last_status = status
                if status == "Filled":
                    return float(trade.orderStatus.avgFillPrice), None
                if status == "Inactive":
                    detail = self._trade_status_detail(trade)
                    self.client.cancel_order(trade)
                    if detail:
                        return None, f"IBKR order inactive: {detail}"
                    return None, "IBKR order inactive"
                if status in ("Cancelled", "ApiCancelled"):
                    break
                await asyncio.sleep(0.1)
            # Not filled — cancel and refresh mid.
            self.client.cancel_order(trade)
            await asyncio.sleep(0.2)
            quote = await self._refresh_quote(contract)
            if quote is None:
                continue
            new_mid, bid, ask = quote
            if enforce_quote_filters:
                quote_reject = self._quote_reject_reason(bid, ask)
                if quote_reject:
                    return None, quote_reject
            mid = new_mid
            log.debug("Entry reprice attempt %d/%d at mid=%.2f",
                     i + 1, attempts, mid)
        bid_s = f"{bid:.2f}" if bid is not None else "n/a"
        ask_s = f"{ask:.2f}" if ask is not None else "n/a"
        limit_s = f"{last_limit_px:.2f}" if last_limit_px is not None else "n/a"
        return (
            None,
            "entry limit not filled "
            f"(mode={mode} attempts={attempts} last_limit={limit_s} "
            f"bid={bid_s} mid={float(mid):.2f} ask={ask_s} "
            f"status={last_status or 'n/a'})",
        )

    @staticmethod
    def _trade_status_detail(trade) -> str:
        """Return broker details attached to an IBKR Trade, when available."""
        details: list[str] = []
        advanced = getattr(trade, "advancedError", None)
        if advanced:
            details.append(str(advanced))
        for entry in reversed(list(getattr(trade, "log", []) or [])[-3:]):
            code = getattr(entry, "errorCode", None)
            message = getattr(entry, "message", None)
            status = getattr(entry, "status", None)
            text = str(message or "").strip()
            if code is not None and text:
                details.append(f"{code}: {text}")
            elif text:
                details.append(text)
            elif status:
                details.append(str(status))
        unique: list[str] = []
        for detail in details:
            if detail and detail not in unique:
                unique.append(detail)
        return "; ".join(unique)

    async def _refresh_quote(
        self,
        contract,
    ) -> Optional[tuple[float, float, float]]:
        """Pull a fresh option quote and return (mid, bid, ask), or None."""
        for pos in self.open_positions:
            if pos.contract is contract:
                ticker = self._quote_tickers.get(pos.id)
                if ticker is not None:
                    self._apply_ticker_mark(pos, ticker)
                    if (
                        pos.last_option_mid is not None
                        and pos.last_option_bid is not None
                        and pos.last_option_ask is not None
                    ):
                        return (
                            float(pos.last_option_mid),
                            float(pos.last_option_bid),
                            float(pos.last_option_ask),
                        )
        try:
            ticker = self.client.ib.reqMktData(contract, "", False, False)
            for _ in range(20):  # up to ~2s
                await asyncio.sleep(0.1)
                bid = getattr(ticker, "bid", None)
                ask = getattr(ticker, "ask", None)
                if bid and ask and bid > 0 and ask > 0:
                    self.client.ib.cancelMktData(contract)
                    return round((bid + ask) / 2, 2), float(bid), float(ask)
            self.client.ib.cancelMktData(contract)
        except Exception as e:  # noqa: BLE001
            log.debug("refresh_quote failed: %s", e)
        return None

    def _subscribe_position_quote(self, pos: Position) -> None:
        if pos.id in self._quote_tickers or pos.closed or pos.qty_open <= 0:
            return
        now = datetime.now(pos.entry_ts.tzinfo)
        last_attempt = self._quote_subscribe_attempt_ts.get(pos.id)
        if last_attempt is not None and (now - last_attempt).total_seconds() < 5.0:
            return
        self._quote_subscribe_attempt_ts[pos.id] = now
        try:
            ticker = self.client.ib.reqMktData(pos.contract, "", False, False)
        except Exception as e:  # noqa: BLE001
            log.debug("open PnL quote subscription failed for %s: %s", pos.id, e)
            return

        def _handler(ticker_obj, *, position=pos) -> None:
            self._apply_ticker_mark(position, ticker_obj)

        try:
            ticker.updateEvent += _handler
        except Exception as e:  # noqa: BLE001
            log.debug("open PnL quote handler attach failed for %s: %s", pos.id, e)
        self._quote_tickers[pos.id] = ticker
        self._quote_handlers[pos.id] = _handler
        self._apply_ticker_mark(pos, ticker)
        log.info("open PnL quote subscribed id=%s %s", pos.id, self._contract_label(pos))

    def _unsubscribe_position_quote(self, pos: Position) -> None:
        ticker = self._quote_tickers.pop(pos.id, None)
        handler = self._quote_handlers.pop(pos.id, None)
        self._quote_subscribe_attempt_ts.pop(pos.id, None)
        if ticker is not None and handler is not None:
            try:
                ticker.updateEvent -= handler
            except Exception:  # noqa: BLE001
                pass
        if ticker is not None:
            try:
                self.client.ib.cancelMktData(pos.contract)
            except Exception as e:  # noqa: BLE001
                log.debug("cancel open PnL quote failed for %s: %s", pos.id, e)

    def _contract_label(self, pos: Position) -> str:
        return (
            f"{getattr(pos.contract, 'symbol', 'SPY')} "
            f"{getattr(pos.contract, 'lastTradeDateOrContractMonth', '-')} "
            f"{float(getattr(pos.contract, 'strike', 0) or 0):.2f}"
            f"{getattr(pos.contract, 'right', '')}"
        )

    def _clean_quote_value(self, value: Any) -> Optional[float]:
        try:
            out = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(out) or out <= 0:
            return None
        return out

    def _apply_ticker_mark(self, pos: Position, ticker: Any) -> None:
        if pos.closed or pos.qty_open <= 0:
            return
        bid = self._clean_quote_value(getattr(ticker, "bid", None))
        ask = self._clean_quote_value(getattr(ticker, "ask", None))
        last = self._clean_quote_value(getattr(ticker, "last", None))
        mark = self._clean_quote_value(getattr(ticker, "markPrice", None))
        market = None
        try:
            market = self._clean_quote_value(ticker.marketPrice())
        except Exception:  # noqa: BLE001
            market = None

        mid = (bid + ask) / 2.0 if bid is not None and ask is not None else None
        chosen = mid
        source = "bid_ask_mid" if mid is not None else None
        if chosen is None:
            for name, value in (
                ("market_price", market),
                ("mark_price", mark),
                ("last", last),
                ("bid", bid),
                ("ask", ask),
            ):
                if value is not None:
                    chosen = value
                    source = name
                    break
        if chosen is None:
            return

        pos.last_option_bid = bid
        pos.last_option_ask = ask
        pos.last_option_mid = round(float(chosen), 4)
        pos.last_option_mark_source = source
        tick_time = getattr(ticker, "time", None)
        if isinstance(tick_time, datetime):
            pos.last_option_quote_ts = tick_time
        else:
            pos.last_option_quote_ts = datetime.now(pos.entry_ts.tzinfo)

    async def _mark_position_quote(self, pos: Position) -> None:
        """Refresh the option mark used for open-position P&L display."""
        ticker = self._quote_tickers.get(pos.id)
        if ticker is not None:
            self._apply_ticker_mark(pos, ticker)
            return
        self._subscribe_position_quote(pos)
        ticker = self._quote_tickers.get(pos.id)
        if ticker is not None:
            self._apply_ticker_mark(pos, ticker)
            return
        now = datetime.now(pos.entry_ts.tzinfo)
        if (
            pos.last_option_quote_ts is not None
            and (now - pos.last_option_quote_ts).total_seconds() < 0.75
        ):
            return
        quote = await self._refresh_quote(pos.contract)
        if quote is None:
            return
        mid, bid, ask = quote
        pos.last_option_mid = mid
        pos.last_option_bid = bid
        pos.last_option_ask = ask
        pos.last_option_quote_ts = now
        pos.last_option_mark_source = "snapshot_mid"

    def _normalise_pct(self, value: float) -> float:
        value = float(value)
        return value / 100.0 if value > 1.0 else value

    def _quote_reject_reason(self, bid: float, ask: float) -> Optional[str]:
        if bid <= 0 or ask <= 0 or ask < bid:
            return "invalid refreshed option quote"
        abs_spread = ask - bid
        max_abs = max(float(getattr(self.cfg, "scalper_option_max_spread_cents", 0.0)), 0.0)
        if max_abs > 0 and abs_spread > max_abs:
            return f"refreshed spread ${abs_spread:.2f} > ${max_abs:.2f}"
        mid = (bid + ask) / 2.0
        spread_pct = abs_spread / mid if mid > 0 else 0.0
        max_pct = self._normalise_pct(
            float(getattr(self.cfg, "scalper_option_max_spread_pct", 0.0))
        )
        if max_pct > 0 and spread_pct > max_pct:
            return f"refreshed spread {spread_pct:.1%} > {max_pct:.1%}"
        return None

    def _underlying_fill_move_reject(
        self,
        sig: FireSignal,
        underlying_r: float,
    ) -> Optional[str]:
        max_move_r = max(
            float(getattr(self.cfg, "scalper_reject_if_underlying_moved_r_before_fill", 0.0)),
            0.0,
        )
        if max_move_r <= 0 or underlying_r <= 0:
            return None
        price = self._latest_underlying_price()
        if price is None:
            return None
        if sig.direction == Direction.LONG:
            move_r = (price - sig.trigger_price) / underlying_r
        else:
            move_r = (sig.trigger_price - price) / underlying_r
        if move_r > max_move_r:
            return f"underlying moved {move_r:.2f}R before fill"
        return None

    def _latest_underlying_price(self) -> Optional[float]:
        try:
            if self.feed.bars_5s:
                return float(self.feed.bars_5s[-1].close)
        except Exception:  # noqa: BLE001
            return None
        return None

    def _option_hard_stop_reason(self, pos: Position) -> Optional[str]:
        threshold = max(float(getattr(self.cfg, "scalper_option_hard_stop_pct", 0.0)), 0.0)
        if threshold <= 0 or pos.entry_fill_price <= 0:
            return None
        mark = pos.last_option_bid if pos.last_option_bid is not None else pos.last_option_mid
        if mark is None or mark <= 0:
            return None
        stop_price = pos.entry_fill_price * threshold
        if float(mark) <= stop_price:
            return f"option hard stop {float(mark):.2f}<={stop_price:.2f}"
        return None

    async def _partial_exit_target1(self, pos: Position) -> None:
        # SINGLE-CONTRACT FIX: with qty_initial == 1 there is nothing to
        # physically trim, so closing "half" closes the whole thing and
        # blows the after-T1 trail upside. Treat T1 as a "ratchet" event
        # instead: lock the stop at T1 (booking that R as the worst-case
        # outcome) and let the trailing stop carry the runner past T1.
        if pos.qty_initial <= 1 or pos.qty_open <= 1:
            pos.half_taken = True
            pos.trail_active = True
            pos.underlying_stop = pos.underlying_target1   # locked floor at +T1_R
            self._persist_position(pos)
            log.info(
                "T1 ratchet on %s (qty=1) — stop→T1 @ %.2f, trailing engaged",
                pos.id, pos.underlying_stop,
            )
            return

        half = max(pos.qty_open // 2, 1)
        if half >= pos.qty_open:
            half = pos.qty_open - 1   # leave a runner
        result = await self._close_at_market(
            pos, "T1 half-off", qty=half, full=False,
        )
        if pos.closed:
            return
        # Only flip the position into "half-taken / trail-active" mode
        # when the broker actually trimmed contracts. A timed-out or
        # rejected close should leave us re-armed to retry T1 on the
        # next bar — without it, we'd advance the position state
        # while the broker still holds the full size.
        if not result.get("ok") or result.get("filled", 0) <= 0:
            log.warning(
                "T1 half-off DID NOT fill on %s (status=%s) — staying "
                "pre-T1, will retry next bar",
                pos.id, result.get("status"),
            )
            return
        pos.half_taken = True
        pos.trail_active = True
        # Move runner stop to breakeven (entry underlying).
        pos.underlying_stop = pos.underlying_at_entry
        self._persist_position(pos)
        log.info(
            "T1 hit on %s — trimmed %d, stop→BE @ %.2f",
            pos.id, result.get("filled", half), pos.underlying_stop,
        )

    def _update_trailing_stop(self, pos: Position) -> None:
        r_value = float(pos.initial_R or 0.0)
        if r_value <= 0:
            return
        candidate = self._best_trail_candidate(pos, r_value)
        new_stop = self._apply_trailing_stop(pos, float(pos.underlying_stop), candidate)
        if new_stop is not None:
            pos.underlying_stop = new_stop
            self._persist_position(pos)

    _TERMINAL_ORDER_STATUSES = ("Cancelled", "ApiCancelled", "Inactive")

    async def _close_at_market(
        self,
        pos: Position,
        reason: str,
        *,
        qty: int,
        full: bool = True,
        leg: Optional[PositionLeg] = None,
    ) -> dict:
        """Close ``qty`` contracts at market. ``full`` controls whether
        we mark the position as closed once the contracts physically
        fill.

        Returns a dict ``{"ok": bool, "filled": int, "status": str,
        "exit_price": float|None, "error": str|None}`` describing what
        actually happened. Callers that drive automated exits (stop /
        target / time-stop) can ignore the return value — they re-check
        ``pos.closed`` / ``pos.qty_open`` on the next 5s bar and will
        retry naturally if the fill failed.

        IMPORTANT: this method NEVER decrements ``pos.qty_open`` or
        marks the position closed unless the broker actually reports
        contracts filled. A timed-out or rejected order leaves the
        position state untouched (no phantom P&L, no orphan close).
        """
        qty = max(min(qty, pos.qty_open), 1)
        try:
            # ib_async defaults MarketOrder to openClose='O'. A naked SELL is
            # sell-to-open (short the option); long exits must be sell-to-close.
            trade = self.client.place_market(
                pos.contract, "SELL", qty, open_close="C"
            )
        except Exception as e:  # noqa: BLE001
            log.exception("place_market failed: %s", e)
            return {
                "ok": False, "filled": 0, "status": "place_failed",
                "exit_price": None, "error": str(e),
            }

        timeout = max(
            float(getattr(self.cfg, "scalper_close_fill_timeout_seconds", 5.0)),
            0.1,
        )
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            status = getattr(trade.orderStatus, "status", "")
            if status == "Filled":
                break
            if status in self._TERMINAL_ORDER_STATUSES:
                break
            await asyncio.sleep(0.1)

        status = str(getattr(trade.orderStatus, "status", "") or "")
        try:
            filled = int(getattr(trade.orderStatus, "filled", 0) or 0)
        except (TypeError, ValueError):
            filled = 0
        try:
            avg_fill = float(getattr(trade.orderStatus, "avgFillPrice", 0) or 0)
        except (TypeError, ValueError):
            avg_fill = 0.0

        # ----- Happy path: full fill -----
        if status == "Filled" and filled >= qty and avg_fill > 0:
            self._book_close_fill(
                pos, reason, fill_qty=qty, fill_px=avg_fill, full=full, leg=leg
            )
            return {
                "ok": True, "filled": qty, "status": status,
                "exit_price": avg_fill, "error": None,
            }

        # ----- Partial fill: book what filled, cancel the remainder -----
        if filled > 0 and avg_fill > 0:
            log.warning(
                "Close partial fill on %s: requested=%d filled=%d status=%s "
                "avg=%.2f — booking partial, cancelling remainder",
                pos.id, qty, filled, status, avg_fill,
            )
            if status not in self._TERMINAL_ORDER_STATUSES and status != "Filled":
                try:
                    self.client.cancel_order(trade)
                except Exception:  # noqa: BLE001
                    log.debug("cancel of partial-filled close failed", exc_info=True)
            # ``full=False`` because we did NOT close the requested qty,
            # so the runner remains tracked.
            self._book_close_fill(
                pos, reason, fill_qty=filled, fill_px=avg_fill, full=False, leg=leg
            )
            return {
                "ok": True, "filled": filled, "status": status,
                "exit_price": avg_fill,
                "error": "partial fill — remainder cancelled",
            }

        # ----- Nothing filled: cancel and leave position state untouched -----
        if status not in self._TERMINAL_ORDER_STATUSES:
            try:
                self.client.cancel_order(trade)
            except Exception:  # noqa: BLE001
                log.debug("cancel of unfilled close failed", exc_info=True)
        log.warning(
            "Close order did NOT fill on %s: requested=%d status=%s — "
            "position state unchanged (qty_open=%d)",
            pos.id, qty, status, pos.qty_open,
        )
        return {
            "ok": False, "filled": 0, "status": status,
            "exit_price": None,
            "error": f"close order not filled (status={status or 'unknown'})",
        }

    def _book_close_fill(
        self,
        pos: Position,
        reason: str,
        *,
        fill_qty: int,
        fill_px: float,
        full: bool,
        leg: Optional[PositionLeg] = None,
    ) -> None:
        """Apply a confirmed close fill to a position.

        Called only after the broker reports an actual fill (full or
        partial). All of the side-effects that previously fired
        unconditionally — qty_open decrement, realized-P&L bookkeeping,
        Telegram notify, persistence, mark-source flip — live here so
        a phantom (no-fill) close cannot reach them.
        """
        fill_qty = max(min(int(fill_qty), pos.qty_open), 1)
        pos.last_option_bid = None
        pos.last_option_ask = None
        pos.last_option_mid = fill_px
        pos.last_option_quote_ts = datetime.now(pos.entry_ts.tzinfo)
        pos.last_option_mark_source = "exit_fill"
        self._last_order_ack_ts = self._now_like_feed()
        leg_pnl = (fill_px - pos.entry_fill_price) * fill_qty * 100.0
        # Puts: bought premium just like calls — same sign on fill_px;
        # the directional P&L is captured by the option price itself.
        pos.qty_open -= fill_qty
        if pos.manual and pos.legs:
            self._book_manual_leg_fill(
                pos,
                reason,
                fill_qty=fill_qty,
                fill_px=fill_px,
                leg=leg,
            )
        if pos.qty_open <= 0:
            pos.qty_open = 0
            if pos.close_ts is None:
                pos.close_ts = self._now_like_feed()
        pos.realized_pnl_usd += leg_pnl
        self._realized_pnl_today += leg_pnl
        log.info(
            "EXIT %s id=%s qty=%d @ %.2f (%s) — leg P&L=$%.2f, "
            "pos cumulative=$%.2f, day=$%.2f",
            pos.direction.value, pos.id, fill_qty, fill_px, reason,
            leg_pnl, pos.realized_pnl_usd, self._realized_pnl_today,
        )
        # Schedule the Telegram notification on the running loop so
        # _book_close_fill stays sync-callable from tests.
        try:
            asyncio.get_running_loop().create_task(
                self._notify(
                    f"📤 <b>EXIT</b> {pos.direction.value} {fill_qty}× "
                    f"@ {fill_px:.2f} ({reason})\n"
                    f"P&L this leg: <b>${leg_pnl:,.2f}</b> · "
                    f"day: ${self._realized_pnl_today:,.2f}"
                )
            )
        except RuntimeError:
            # No event loop (e.g., in unit tests) — just skip.
            pass
        if pos.qty_open <= 0 or full:
            if pos.manual and pos.legs:
                for open_leg in self._open_manual_legs(pos):
                    open_leg.qty_open = 0
                    open_leg.closed = True
                    open_leg.close_reason = reason
                    open_leg.close_ts = pos.close_ts or self._now_like_feed()
            pos.closed = True
            pos.close_reason = reason
            self._unsubscribe_position_quote(pos)
            self._record_position_result(pos, reason)
            try:
                self.open_positions.remove(pos)
            except ValueError:
                pass
            self.closed_positions.append(pos)
        # Persist whether we just closed fully or shrunk a partial.
        if pos.manual and pos.legs and not pos.closed:
            self._sync_manual_aggregate_levels(pos)
        self._persist_position(pos)

    def _book_manual_leg_fill(
        self,
        pos: Position,
        reason: str,
        *,
        fill_qty: int,
        fill_px: float,
        leg: Optional[PositionLeg] = None,
    ) -> None:
        remaining = max(int(fill_qty), 0)
        if remaining <= 0:
            return
        leg_pnl_total = (fill_px - pos.entry_fill_price) * fill_qty * 100.0
        close_ts = self._now_like_feed()

        if leg is not None:
            applied = min(remaining, int(leg.qty_open or 0))
            if applied <= 0:
                return
            leg.qty_open -= applied
            leg.realized_pnl_usd += (fill_px - pos.entry_fill_price) * applied * 100.0
            if leg.qty_open <= 0:
                leg.qty_open = 0
                leg.closed = True
                leg.close_reason = reason
                leg.close_ts = close_ts
            return

        for open_leg in self._open_manual_legs(pos):
            if remaining <= 0:
                break
            applied = min(remaining, int(open_leg.qty_open or 0))
            if applied <= 0:
                continue
            open_leg.qty_open -= applied
            open_leg.realized_pnl_usd += (
                (fill_px - pos.entry_fill_price) * applied * 100.0
            )
            if open_leg.qty_open <= 0:
                open_leg.qty_open = 0
                open_leg.closed = True
                open_leg.close_reason = reason
                open_leg.close_ts = close_ts
            remaining -= applied
        if remaining > 0:
            log.debug(
                "manual leg bookkeeping left %d unassigned contracts on %s "
                "(booked total P&L %.2f)",
                remaining,
                pos.id,
                leg_pnl_total,
            )

    # ------------------------------------------------------------------ #
    # plumbing
    # ------------------------------------------------------------------ #
    def _roll_session(self) -> None:
        # Use the feed's VWAP session date as the canonical ET date so
        # we stay consistent with the alert/risk session definition.
        today = (
            self.feed.vwap.session_date.isoformat()
            if self.feed.vwap.session_date else datetime.utcnow().date().isoformat()
        )
        if self._pnl_session_date != today:
            self._pnl_session_date = today
            self._realized_pnl_today = 0.0

    def _record_skip(self, sig: FireSignal, reason: str) -> None:
        self._last_entry_skip = {
            "ts": sig.ts.isoformat(),
            "direction": sig.direction.value,
            "strategy": sig.strategy,
            "spy_price": sig.trigger_price,
            "reason": reason,
        }

    def _direction_cooldown_reason(self, sig: FireSignal) -> Optional[str]:
        if sig.strategy != "vwap_band_reversal":
            return None
        now = sig.ts
        cooldown_until = self._loss_cooldown_until.get(sig.direction)
        if cooldown_until is not None and now < cooldown_until:
            return (
                f"{sig.direction.value} loss cooldown until "
                f"{cooldown_until.isoformat()}"
            )
        if self._direction_locked.get(sig.direction, False):
            return f"{sig.direction.value} locked after repeated failed VWAP reversals"
        return None

    def _record_position_result(self, pos: Position, reason: str) -> None:
        if pos.strategy != "vwap_band_reversal":
            return
        failed = pos.realized_pnl_usd <= 0
        if not failed:
            self._same_direction_losses[pos.direction] = 0
            self._loss_cooldown_until.pop(pos.direction, None)
            self._direction_locked[pos.direction] = False
            return

        self._same_direction_losses[pos.direction] = (
            self._same_direction_losses.get(pos.direction, 0) + 1
        )
        cooldown_s = max(int(getattr(self.cfg, "scalper_cooldown_after_loss_seconds", 0)), 0)
        if cooldown_s > 0:
            now = datetime.now(pos.entry_ts.tzinfo)
            self._loss_cooldown_until[pos.direction] = now + timedelta(seconds=cooldown_s)
        max_losses = max(int(getattr(self.cfg, "scalper_max_same_direction_losses", 0)), 0)
        if max_losses > 0 and self._same_direction_losses[pos.direction] >= max_losses:
            self._direction_locked[pos.direction] = True

    def _maybe_reset_direction_locks(self, bar: Bar) -> None:
        if not getattr(self.cfg, "scalper_reset_direction_lock_on_vwap_touch", True):
            return
        vwap = getattr(self.feed.vwap, "value", None)
        if vwap is None:
            return
        if bar.low <= vwap <= bar.high:
            for direction in (Direction.LONG, Direction.SHORT):
                self._direction_locked[direction] = False
                self._same_direction_losses[direction] = 0
                self._loss_cooldown_until.pop(direction, None)

    async def _notify(self, msg: str) -> None:
        if self.telegram is None or not getattr(self.telegram, "active", False):
            return
        try:
            await self.telegram.send(msg)
        except Exception:  # noqa: BLE001
            log.exception("trader notify failed")

    def _persist_position(self, pos: Position) -> None:
        if self.store is None:
            return
        try:
            status = "closed" if pos.closed else "open"
            self.store.save_position(pos.to_dict(), status=status)
        except Exception:  # noqa: BLE001
            log.exception("persist position failed (id=%s)", pos.id)

    # ------------------------------------------------------------------ #
    # warmup / crash-recovery
    # ------------------------------------------------------------------ #
    async def warmup_from_store(self, *, session_date: str) -> dict:
        """Rebuild today's position state from the store after a restart.

        Loads:
        * **closed positions** for ``session_date`` so the closed-deque
          and the day's realized P&L are reflected on the dashboard.
        * **open positions** (across all sessions, since IBKR keeps them
          open across calendar rollover); each option contract is
          re-qualified so the trader can place exit orders against it.
          Any position whose contract can't be re-qualified is logged
          and dropped — IBKR will still hold the underlying broker-side
          position; the user has to close it manually.
        """
        out = {"open_loaded": 0, "open_dropped": 0, "closed_loaded": 0}
        if self.store is None:
            return out
        try:
            # Pin the P&L session before adding persisted closed trades.
            # Otherwise the next state_summary() call can roll from None
            # to today's date and zero out the just-restored P&L.
            self._pnl_session_date = session_date
            self._realized_pnl_today = 0.0
            for raw in self.store.load_positions(
                closed_date=session_date, status="closed",
            ):
                pos = self._position_from_dict(raw, contract=None)
                if pos is None:
                    continue
                pos.closed = True
                self.closed_positions.append(pos)
                self._realized_pnl_today += float(pos.realized_pnl_usd or 0.0)
                out["closed_loaded"] += 1

            for raw in self.store.load_positions(status="open"):
                contract = await self._reconstitute_contract(raw)
                if contract is None:
                    out["open_dropped"] += 1
                    log.warning(
                        "warmup: dropping open position id=%s — could not "
                        "re-qualify contract %s",
                        raw.get("id"), raw.get("contract"),
                    )
                    continue
                pos = self._position_from_dict(raw, contract=contract)
                if pos is None:
                    out["open_dropped"] += 1
                    continue
                self.open_positions.append(pos)
                self._subscribe_position_quote(pos)
                out["open_loaded"] += 1
            log.info(
                "PaperTrader warmup: open=%d (dropped=%d) closed=%d "
                "realized_pnl_today=%.2f",
                out["open_loaded"], out["open_dropped"],
                out["closed_loaded"], self._realized_pnl_today,
            )
        except Exception:  # noqa: BLE001
            log.exception("PaperTrader warmup_from_store failed")
        return out

    def _position_from_dict(
        self, raw: dict, *, contract,
    ) -> Optional[Position]:
        try:
            direction = Direction(raw.get("direction", "LONG"))
            entry_ts_raw = raw.get("entry_ts")
            entry_ts = (
                datetime.fromisoformat(entry_ts_raw)
                if isinstance(entry_ts_raw, str) else self._now_like_feed()
            )
            close_ts_parsed: Optional[datetime] = None
            ct_raw = raw.get("close_ts")
            if ct_raw:
                try:
                    close_ts_parsed = datetime.fromisoformat(
                        str(ct_raw).replace("Z", "+00:00")
                    )
                except Exception:  # noqa: BLE001
                    close_ts_parsed = None
            legs: list[PositionLeg] = []
            for idx, raw_leg in enumerate(raw.get("legs") or [], start=1):
                try:
                    leg_close_ts = None
                    leg_ct_raw = raw_leg.get("close_ts")
                    if leg_ct_raw:
                        leg_close_ts = datetime.fromisoformat(
                            str(leg_ct_raw).replace("Z", "+00:00")
                        )
                    legs.append(
                        PositionLeg(
                            id=str(raw_leg.get("id") or f"L{idx}"),
                            qty_initial=int(raw_leg.get("qty_initial") or 1),
                            qty_open=int(raw_leg.get("qty_open") or 0),
                            underlying_stop=float(raw_leg.get("underlying_stop") or 0.0),
                            underlying_target1=float(raw_leg.get("underlying_target1") or 0.0),
                            closed=bool(raw_leg.get("closed", False)),
                            manual_trail_swings=bool(
                                raw_leg.get(
                                    "manual_trail_swings",
                                    raw.get("manual_trail_swings", False),
                                )
                            ),
                            trail_active=bool(raw_leg.get("trail_active", False)),
                            realized_pnl_usd=float(raw_leg.get("realized_pnl_usd") or 0.0),
                            close_reason=raw_leg.get("close_reason"),
                            close_ts=leg_close_ts,
                            entry_underlying=(
                                float(raw_leg["entry_underlying"])
                                if raw_leg.get("entry_underlying") is not None
                                else None
                            ),
                            initial_R=(
                                float(raw_leg["initial_R"])
                                if raw_leg.get("initial_R") is not None
                                else None
                            ),
                        )
                    )
                except Exception:  # noqa: BLE001
                    log.debug("warmup: invalid manual leg payload", exc_info=True)
            return Position(
                id=raw.get("id") or uuid.uuid4().hex[:8],
                direction=direction,
                strategy=raw.get("strategy", "impulse_pullback"),
                contract=contract,
                snapshot=raw.get("snapshot") or {},
                qty_initial=int(raw.get("qty_initial") or 0),
                qty_open=int(raw.get("qty_open") or 0),
                entry_ts=entry_ts,
                entry_fill_price=float(raw.get("entry_fill_price") or 0.0),
                underlying_at_entry=float(raw.get("underlying_at_entry") or 0.0),
                entry_vwap=raw.get("entry_vwap"),
                underlying_stop=float(raw.get("underlying_stop") or 0.0),
                underlying_target1=float(raw.get("underlying_target1") or 0.0),
                underlying_target2=raw.get("underlying_target2"),
                initial_R=float(raw.get("initial_R") or 0.0),
                stop_buffer=float(raw.get("stop_buffer") or 0.0),
                max_hold_seconds=(
                    int(raw["max_hold_seconds"])
                    if raw.get("max_hold_seconds") is not None else None
                ),
                fail_fast_seconds=(
                    int(raw["fail_fast_seconds"])
                    if raw.get("fail_fast_seconds") is not None else None
                ),
                fail_fast_min_r=(
                    float(raw["fail_fast_min_r"])
                    if raw.get("fail_fast_min_r") is not None else None
                ),
                half_taken=bool(raw.get("half_taken", False)),
                trail_active=bool(raw.get("trail_active", False)),
                closed=bool(raw.get("closed", False)),
                realized_pnl_usd=float(raw.get("realized_pnl_usd") or 0.0),
                close_reason=raw.get("close_reason"),
                close_ts=close_ts_parsed,
                last_underlying=float(raw.get("last_underlying") or 0.0),
                best_underlying=float(raw.get("best_underlying") or 0.0),
                manual=bool(raw.get("manual", False)),
                manual_trail_swings=bool(raw.get("manual_trail_swings", False)),
                legs=legs,
                last_option_bid=raw.get("last_option_bid"),
                last_option_ask=raw.get("last_option_ask"),
                last_option_mid=raw.get("last_option_mid"),
                last_option_quote_ts=None,
            )
        except Exception:  # noqa: BLE001
            log.exception("warmup: invalid position payload")
            return None

    async def _reconstitute_contract(self, raw: dict):
        """Rebuild and re-qualify the IBKR Option contract from the
        persisted snapshot. Returns None on failure."""
        try:
            spec = raw.get("contract") or {}
            symbol = spec.get("symbol") or self.cfg.scalper_symbol
            expiry = spec.get("expiry")
            strike = spec.get("strike")
            right = self._normalize_right(spec.get("right"))
            if not (expiry and strike and right):
                return None
            contract = Option(
                symbol=symbol,
                lastTradeDateOrContractMonth=expiry,
                strike=float(strike),
                right=right,
                exchange="SMART",
                currency="USD",
            )
            qualified = await self.client.ib.qualifyContractsAsync(contract)
            if not qualified:
                return None
            return qualified[0]
        except Exception:  # noqa: BLE001
            log.exception("warmup: contract reconstitution failed")
            return None

    # ------------------------------------------------------------------ #
    # observability
    # ------------------------------------------------------------------ #
    def state_summary(self) -> dict:
        self._roll_session()
        now = self._now_like_feed()

        def age_seconds(ts: Optional[datetime]) -> Optional[float]:
            if ts is None:
                return None
            try:
                if ts.tzinfo is not None and now.tzinfo is not None:
                    return max(0.0, (now - ts).total_seconds())
                return max(0.0, (datetime.now() - ts.replace(tzinfo=None)).total_seconds())
            except Exception:  # noqa: BLE001
                return None

        quote_ages = [
            age_seconds(p.last_option_quote_ts)
            for p in self.open_positions
            if p.last_option_quote_ts is not None and p.qty_open > 0
        ]
        quote_ages = [a for a in quote_ages if a is not None]
        quote_max_age = max(quote_ages) if quote_ages else None
        quote_fresh_threshold = max(
            float(getattr(self.cfg, "scalper_manual_max_spy_feed_age_seconds", 10.0)),
            3.0,
        )
        monitor_age = age_seconds(self._last_monitor_heartbeat_ts)
        monitor_threshold = max(
            float(getattr(self.cfg, "scalper_manual_max_spy_feed_age_seconds", 10.0)) * 2.0,
            20.0,
        )
        return {
            "running": self._started,
            "trade_enabled": self.cfg.scalper_trade_enabled,
            "risk_sizing_enabled": self.cfg.scalper_risk_sizing_enabled,
            "max_risk_per_trade_usd": self.cfg.scalper_max_risk_per_trade_usd,
            "max_trade_contracts": self.cfg.scalper_max_trade_contracts,
            "manual_max_trade_contracts": getattr(
                self.cfg, "scalper_manual_max_trade_contracts", 10
            ),
            "open_positions": [p.to_dict() for p in self.open_positions],
            "closed_today": sum(
                1 for p in self.closed_positions
                if (p.close_ts or p.entry_ts).date().isoformat() == self._pnl_session_date
            ),
            "realized_pnl_today": self._realized_pnl_today,
            "daily_loss_cap_usd": self.cfg.scalper_daily_loss_cap_usd,
            "underlying_stop_trigger_mode": self._underlying_stop_mode(),
            "underlying_target_trigger_mode": self._underlying_target_mode(),
            "vwap_reversal_cooldowns": {
                direction.value: (
                    self._loss_cooldown_until[direction].isoformat()
                    if direction in self._loss_cooldown_until else None
                )
                for direction in (Direction.LONG, Direction.SHORT)
            },
            "vwap_reversal_loss_counts": {
                direction.value: self._same_direction_losses.get(direction, 0)
                for direction in (Direction.LONG, Direction.SHORT)
            },
            "vwap_reversal_locks": {
                direction.value: self._direction_locked.get(direction, False)
                for direction in (Direction.LONG, Direction.SHORT)
            },
            "last_entry_skip": self._last_entry_skip,
            "position_monitor": {
                "active": bool(
                    self._started
                    and (
                        not self.open_positions
                        or (
                            monitor_age is not None
                            and monitor_age <= monitor_threshold
                        )
                    )
                ),
                "last_heartbeat_ts": (
                    self._last_monitor_heartbeat_ts.isoformat()
                    if self._last_monitor_heartbeat_ts else None
                ),
                "last_heartbeat_age_s": monitor_age,
                "threshold_s": monitor_threshold,
            },
            "option_quotes": {
                "open_positions": len(self.open_positions),
                "streams": len(self._quote_tickers),
                "max_quote_age_s": quote_max_age,
                "fresh": (
                    None
                    if not self.open_positions
                    else (
                        quote_max_age is not None
                        and quote_max_age <= quote_fresh_threshold
                    )
                ),
                "threshold_s": quote_fresh_threshold,
            },
            "last_order_ack_ts": (
                self._last_order_ack_ts.isoformat()
                if self._last_order_ack_ts else None
            ),
            "last_order_ack_age_s": age_seconds(self._last_order_ack_ts),
        }

    def positions_snapshot(self) -> dict:
        for pos in list(self.open_positions):
            self._subscribe_position_quote(pos)
            ticker = self._quote_tickers.get(pos.id)
            if ticker is not None:
                self._apply_ticker_mark(pos, ticker)
        return {
            "open": [p.to_dict() for p in self.open_positions],
            "closed": [p.to_dict() for p in list(self.closed_positions)[-50:]],
            "quote_streams": len(self._quote_tickers),
            "pnl_source": "streaming_option_quotes",
        }
