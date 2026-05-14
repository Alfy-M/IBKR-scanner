"""Manual-order tests for ``PaperTrader``.

Covers the three failure paths of ``_close_at_market`` (timeout / no
fill, partial fill, full fill), the side-filter behaviour of
``manual_close``, and the entry guards on ``manual_buy_option``.

The tests use a stub IBKR client whose ``place_market`` returns a
fake ``Trade`` with caller-controlled ``orderStatus``. No real broker
or event loop interactions.
"""
from __future__ import annotations

import asyncio
import sys
import types
import zoneinfo
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Stub ib_async so ``from ib_async import Option`` succeeds without the
# real package. We only need the constructor to swallow kwargs.
if "ib_async" not in sys.modules:
    ib_async_stub = types.ModuleType("ib_async")

    class _Contract:
        def __init__(self, *args, **kwargs) -> None:
            for k, v in kwargs.items():
                setattr(self, k, v)
            self.right = kwargs.get("right")
            self.symbol = kwargs.get("symbol")
            self.lastTradeDateOrContractMonth = kwargs.get(
                "lastTradeDateOrContractMonth"
            )
            self.strike = kwargs.get("strike")

    ib_async_stub.Option = _Contract
    ib_async_stub.Stock = _Contract
    ib_async_stub.LimitOrder = lambda *a, **kw: SimpleNamespace(*a, **kw)
    ib_async_stub.MarketOrder = lambda *a, **kw: SimpleNamespace(*a, **kw)
    sys.modules["ib_async"] = ib_async_stub

try:
    zoneinfo.ZoneInfo("America/New_York")
except Exception:  # noqa: BLE001
    zoneinfo.ZoneInfo = lambda _key: timezone.utc  # type: ignore[assignment]

from scalper.feed import Bar, SessionVWAP  # noqa: E402
from scalper.signals import Direction  # noqa: E402
from scalper.trader import PaperTrader, Position, PositionLeg  # noqa: E402

ET = timezone.utc


# --------------------------------------------------------------------------- #
# Stubs
# --------------------------------------------------------------------------- #
class _FakeOrderStatus:
    def __init__(self, status: str, filled: int = 0, avg: float = 0.0) -> None:
        self.status = status
        self.filled = filled
        self.avgFillPrice = avg


class _FakeTrade:
    """Mimics enough of an ``ib_async.Trade`` for ``_close_at_market``."""

    def __init__(
        self,
        status: str,
        filled: int = 0,
        avg: float = 0.0,
        *,
        log_message: Optional[str] = None,
    ) -> None:
        self.orderStatus = _FakeOrderStatus(status, filled, avg)
        self.order = SimpleNamespace()
        self.log = []
        if log_message:
            self.log.append(SimpleNamespace(errorCode=201, message=log_message))


class _FakeIB:
    def __init__(self) -> None:
        self.cancel_calls: list = []

    async def qualifyContractsAsync(self, contract):
        # Manual entry path qualifies the contract — return a list with
        # the contract as-is so the caller's `[0]` access works.
        return [contract]

    def cancelOrder(self, order) -> None:
        self.cancel_calls.append(order)


class _FakeClient:
    """Stub IBKRClient used by the trader. ``set_close_response`` lets a
    test queue the next ``place_market`` outcome (status / filled / avg).
    Successive close calls pop from the queue; if empty we return a
    ``Filled`` full fill at ``default_avg``."""

    def __init__(self) -> None:
        self.ib = _FakeIB()
        self._next_close_responses: deque = deque()
        self._next_limit_responses: deque = deque()
        self.default_avg = 1.20
        self.placed_orders: list = []

    def set_close_response(self, status: str, filled: int, avg: float) -> None:
        self._next_close_responses.append((status, filled, avg))

    def set_limit_response(
        self,
        status: str,
        filled: int = 0,
        avg: float = 0.0,
        log_message: Optional[str] = None,
    ) -> None:
        self._next_limit_responses.append((status, filled, avg, log_message))

    def place_market(self, contract, action, qty, *, open_close=None):
        self.placed_orders.append(
            {"contract": contract, "action": action, "qty": qty, "oc": open_close}
        )
        if self._next_close_responses:
            status, filled, avg = self._next_close_responses.popleft()
        else:
            status, filled, avg = "Filled", qty, self.default_avg
        return _FakeTrade(status, filled, avg)

    def place_limit(self, contract, action, qty, limit_px, *, tif="DAY", outside_rth=False):
        self.placed_orders.append(
            {"contract": contract, "action": action, "qty": qty,
             "lim": limit_px}
        )
        if self._next_limit_responses:
            status, filled, avg, log_message = self._next_limit_responses.popleft()
            return _FakeTrade(status, filled, avg, log_message=log_message)
        # Manual buy uses _buy_with_reprice — happy path means immediate
        # Filled at the requested limit price.
        return _FakeTrade("Filled", qty, limit_px)

    def cancel_order(self, trade_or_order) -> None:
        self.ib.cancel_calls.append(trade_or_order)


class _FakeFeed:
    """Tiny feed-like object for the trader. Only needs ``vwap``,
    ``bars_5s``, and ``on_bar_5s`` (the trader subscribes during
    ``start()``). We don't fire any 5s callbacks here."""

    def __init__(self, et_now: datetime) -> None:
        self.vwap = SessionVWAP()
        self.bars_5s: deque = deque(maxlen=10)
        self.bars_5s.append(
            Bar(ts=et_now, open=400.0, high=400.0, low=400.0, close=400.0, volume=100)
        )
        self._cb = []

    def on_bar_5s(self, cb):
        self._cb.append(cb)
        return cb


def _cfg(**overrides) -> SimpleNamespace:
    """Minimal cfg with the knobs the trader's manual paths read.

    The real ``ScannerConfig`` is huge — using a SimpleNamespace keeps
    the test self-contained and makes per-test overrides explicit.
    """
    values = dict(
        scalper_trade_enabled=True,
        scalper_trade_qty=1,
        scalper_max_trade_contracts=3,
        scalper_manual_max_trade_contracts=10,
        scalper_risk_sizing_enabled=False,
        scalper_max_risk_per_trade_usd=30.0,
        scalper_risk_sizing_fallback_delta=0.60,
        scalper_max_reprice_attempts=1,
        scalper_entry_reprice_seconds=0.5,
        scalper_option_max_fill_wait_seconds=0.5,
        scalper_option_entry_limit_offset_cents=0.0,
        scalper_manual_entry_price_mode="ask",
        scalper_option_max_chase_cents=10.0,
        scalper_option_max_spread_cents=0.10,
        scalper_option_max_spread_pct=0.10,
        scalper_reject_if_underlying_moved_r_before_fill=0.0,
        scalper_close_fill_timeout_seconds=0.5,
        scalper_max_hold_seconds=600,
        scalper_fail_fast_seconds=0,
        scalper_fail_fast_min_r=0.25,
        scalper_target1_r_multiple=1.0,
        scalper_target2_r_multiple=99.0,
        scalper_use_vwap_as_final_target=False,
        scalper_stop_buffer_cents=0.05,
        scalper_stop_buffer_atr_mult=0.10,
        scalper_min_stop_distance_points=0.0,
        scalper_max_stop_distance_points=0.0,
        scalper_trail_swing_bars=6,
        scalper_daily_loss_cap_usd=-300.0,
        scalper_cooldown_after_loss_seconds=0,
        scalper_max_same_direction_losses=0,
        scalper_reset_direction_lock_on_vwap_touch=False,
        scalper_manual_default_level_points=0.40,
        scalper_manual_trail_arm_at_r=0.50,
        scalper_trail_min_improvement_points=0.01,
        scalper_trail_r_lock_enabled=True,
        scalper_trail_lock_step1_trigger_r=1.5,
        scalper_trail_lock_step1_stop_r=0.5,
        scalper_trail_lock_step2_trigger_r=2.0,
        scalper_trail_lock_step2_stop_r=1.0,
        scalper_trail_chandelier_enabled=True,
        scalper_trail_chandelier_r_mult=1.0,
        scalper_symbol="SPY",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _make_trader(cfg=None) -> PaperTrader:
    cfg = cfg or _cfg()
    return PaperTrader(
        client=_FakeClient(),
        feed=_FakeFeed(datetime(2026, 5, 4, 14, 35, tzinfo=ET)),
        cfg=cfg,
        telegram=None,
        store=None,
    )


def _make_position(
    trader: PaperTrader,
    *,
    direction: Direction = Direction.LONG,
    right: str = "C",
    qty: int = 1,
    entry_fill: float = 1.00,
) -> Position:
    contract = SimpleNamespace(
        symbol="SPY",
        lastTradeDateOrContractMonth="20260507",
        strike=400.0,
        right=right,
    )
    pos = Position(
        id="testpos",
        direction=direction,
        strategy="manual",
        contract=contract,
        snapshot={"right": right, "symbol": "SPY", "expiry": "20260507",
                  "strike": 400.0, "mid": entry_fill, "bid": entry_fill - 0.02,
                  "ask": entry_fill + 0.02},
        qty_initial=qty,
        qty_open=qty,
        entry_ts=datetime(2026, 5, 4, 14, 35, tzinfo=ET),
        entry_fill_price=entry_fill,
        underlying_at_entry=400.0,
        entry_vwap=400.0,
        underlying_stop=399.5,
        underlying_target1=400.5,
        underlying_target2=None,
        initial_R=0.5,
        stop_buffer=0.05,
        manual=True,
    )
    trader.open_positions.append(pos)
    return pos


def _add_manual_legs(pos: Position) -> None:
    pos.legs = [
        PositionLeg(
            id=f"L{i}",
            qty_initial=1,
            qty_open=1,
            underlying_stop=pos.underlying_stop,
            underlying_target1=pos.underlying_target1,
        )
        for i in range(1, pos.qty_open + 1)
    ]


# --------------------------------------------------------------------------- #
# _close_at_market — fill outcomes
# --------------------------------------------------------------------------- #
def test_close_at_market_full_fill_decrements_qty_and_marks_closed():
    trader = _make_trader()
    pos = _make_position(trader, qty=2, entry_fill=1.00)
    trader.client.set_close_response("Filled", filled=2, avg=1.30)

    result = asyncio.run(
        trader._close_at_market(pos, "test exit", qty=2, full=True)
    )

    assert result["ok"] is True
    assert result["filled"] == 2
    assert result["exit_price"] == 1.30
    assert pos.qty_open == 0
    assert pos.closed is True
    # Realized P&L = (1.30 - 1.00) * 2 * 100 = $60 (float math gives ε)
    assert abs(pos.realized_pnl_usd - 60.0) < 1e-6
    # Position moved from open list to closed list
    assert pos not in trader.open_positions
    assert pos in trader.closed_positions


def test_close_at_market_partial_fill_books_partial_keeps_runner():
    trader = _make_trader()
    pos = _make_position(trader, qty=3, entry_fill=1.00)
    # Asked for 3, broker only fills 1 then sits in 'Submitted'.
    trader.client.set_close_response("Submitted", filled=1, avg=1.20)

    result = asyncio.run(
        trader._close_at_market(pos, "test exit", qty=3, full=True)
    )

    assert result["ok"] is True
    assert result["filled"] == 1
    assert result["exit_price"] == 1.20
    # 2 contracts still open
    assert pos.qty_open == 2
    assert pos.closed is False
    # (1.20 - 1.00) * 1 * 100 = $20 (float math gives ε)
    assert abs(pos.realized_pnl_usd - 20.0) < 1e-6
    # Trader cancelled the unfilled remainder
    assert len(trader.client.ib.cancel_calls) == 1


def test_close_at_market_no_fill_leaves_state_unchanged():
    trader = _make_trader()
    pos = _make_position(trader, qty=2, entry_fill=1.00)
    # Order placed but never fills before timeout.
    trader.client.set_close_response("Submitted", filled=0, avg=0.0)

    result = asyncio.run(
        trader._close_at_market(pos, "test exit", qty=2, full=True)
    )

    assert result["ok"] is False
    assert result["filled"] == 0
    assert result["exit_price"] is None
    assert "not filled" in result["error"]
    # Position state is UNTOUCHED — no phantom close.
    assert pos.qty_open == 2
    assert pos.closed is False
    assert pos.realized_pnl_usd == 0.0
    assert pos in trader.open_positions
    # Cancel was issued so the order doesn't fill later as an orphan.
    assert len(trader.client.ib.cancel_calls) == 1


def test_close_at_market_rejected_no_cancel_no_state_change():
    trader = _make_trader()
    pos = _make_position(trader, qty=2, entry_fill=1.00)
    # Broker rejected the order outright.
    trader.client.set_close_response("Cancelled", filled=0, avg=0.0)

    result = asyncio.run(
        trader._close_at_market(pos, "test exit", qty=2, full=True)
    )

    assert result["ok"] is False
    assert result["filled"] == 0
    # Already terminal — no extra cancel issued.
    assert trader.client.ib.cancel_calls == []
    assert pos.qty_open == 2
    assert pos.closed is False


# --------------------------------------------------------------------------- #
# manual_close — side filter + unfilled bookkeeping
# --------------------------------------------------------------------------- #
def test_manual_close_side_filter_targets_correct_leg():
    """User has BOTH a CALL and a PUT open; sending side='P' must only
    close the put leg, not the most-recently-opened position."""
    trader = _make_trader()
    call = _make_position(trader, direction=Direction.LONG, right="C", qty=1)
    call.id = "callpos"
    put = _make_position(trader, direction=Direction.SHORT, right="P", qty=1)
    put.id = "putpos"

    result = asyncio.run(trader.manual_close(quantity=1, right="P"))

    assert result["ok"] is True
    assert result["closed_quantity"] == 1
    assert len(result["closed"]) == 1
    assert result["closed"][0]["id"] == "putpos"
    assert result["closed"][0]["right"] == "P"
    # Call leg is untouched.
    assert call in trader.open_positions
    assert put not in trader.open_positions


def test_manual_close_no_filter_walks_lifo():
    """With no side filter, the LIFO order closes the most-recently-
    opened position first. (Tests current behaviour; the api handler
    now always forwards side, but the underlying contract still
    matters for tests / direct callers.)"""
    trader = _make_trader()
    first = _make_position(trader, direction=Direction.LONG, right="C", qty=1)
    first.id = "first"
    second = _make_position(trader, direction=Direction.SHORT, right="P", qty=1)
    second.id = "second"

    result = asyncio.run(trader.manual_close(quantity=1, right=None))

    assert result["ok"] is True
    assert result["closed"][0]["id"] == "second"   # newest first
    assert first in trader.open_positions


def test_manual_close_no_matching_position():
    trader = _make_trader()
    _make_position(trader, direction=Direction.LONG, right="C", qty=1)

    # No put leg open — request to close one should fail cleanly.
    result = asyncio.run(trader.manual_close(quantity=1, right="P"))

    assert result["ok"] is False
    assert "no open P" in result["error"]


def test_manual_close_surfaces_unfilled_attempt():
    trader = _make_trader()
    pos = _make_position(trader, direction=Direction.LONG, right="C", qty=1)
    trader.client.set_close_response("Submitted", filled=0, avg=0.0)

    result = asyncio.run(trader.manual_close(quantity=1, right="C"))

    assert result["ok"] is False
    assert "did not fill" in result["error"]
    assert "unfilled" in result
    assert len(result["unfilled"]) == 1
    assert result["unfilled"][0]["id"] == pos.id
    # Position state unchanged.
    assert pos.qty_open == 1
    assert pos.closed is False
    assert pos in trader.open_positions


def test_manual_close_partial_fill_reports_warning():
    trader = _make_trader()
    pos = _make_position(trader, direction=Direction.LONG, right="C", qty=3)
    trader.client.set_close_response("Submitted", filled=1, avg=1.20)

    result = asyncio.run(trader.manual_close(quantity=3, right="C"))

    assert result["ok"] is True
    assert result["closed_quantity"] == 1
    assert result["remaining_request"] == 2
    assert pos.qty_open == 2     # 1 closed, 2 still open
    assert pos.closed is False


def test_deadman_flatten_closes_only_manual_positions():
    trader = _make_trader()
    manual = _make_position(trader, direction=Direction.LONG, right="C", qty=1)
    manual.id = "manual"
    auto = _make_position(trader, direction=Direction.SHORT, right="P", qty=1)
    auto.id = "auto"
    auto.manual = False

    result = asyncio.run(trader.flatten_manual_positions(reason="test deadman"))

    assert result["ok"] is True
    assert result["closed_quantity"] == 1
    assert manual.closed is True
    assert auto.closed is False
    assert auto in trader.open_positions


def test_update_position_levels_can_target_one_manual_contract_leg():
    trader = _make_trader()
    pos = _make_position(trader, direction=Direction.LONG, right="C", qty=2)
    _add_manual_legs(pos)

    result = trader.update_position_underlying_levels(
        pos.id,
        leg_id="L2",
        underlying_stop=399.25,
        underlying_target1=401.25,
    )

    assert result["ok"] is True
    assert pos.legs[0].underlying_stop == 399.5
    assert pos.legs[0].underlying_target1 == 400.5
    assert pos.legs[1].underlying_stop == 399.25
    assert pos.legs[1].underlying_target1 == 401.25
    # Aggregate row uses nearest active levels, but each leg remains independent.
    assert pos.underlying_stop == 399.5
    assert pos.underlying_target1 == 400.5


def test_update_position_levels_without_leg_updates_all_manual_contracts():
    trader = _make_trader()
    pos = _make_position(trader, direction=Direction.SHORT, right="P", qty=2)
    _add_manual_legs(pos)

    result = trader.update_position_underlying_levels(
        pos.id,
        underlying_stop=400.75,
        underlying_target1=399.25,
    )

    assert result["ok"] is True
    assert all(leg.underlying_stop == 400.75 for leg in pos.legs)
    assert all(leg.underlying_target1 == 399.25 for leg in pos.legs)
    assert pos.underlying_stop == 400.75
    assert pos.underlying_target1 == 399.25


def test_update_position_levels_allows_long_profit_protecting_stop():
    trader = _make_trader()
    trader.feed.bars_5s.append(
        Bar(ts=datetime(2026, 5, 4, 14, 36, tzinfo=ET),
            open=401.0, high=401.0, low=401.0, close=401.0, volume=100)
    )
    pos = _make_position(trader, direction=Direction.LONG, right="C", qty=1)

    result = trader.update_position_underlying_levels(
        pos.id,
        underlying_stop=400.50,
        underlying_target1=401.50,
    )

    assert result["ok"] is True
    assert pos.underlying_stop == 400.50


def test_update_position_levels_rejects_long_stop_already_crossed():
    trader = _make_trader()
    trader.feed.bars_5s.append(
        Bar(ts=datetime(2026, 5, 4, 14, 36, tzinfo=ET),
            open=401.0, high=401.0, low=401.0, close=401.0, volume=100)
    )
    pos = _make_position(trader, direction=Direction.LONG, right="C", qty=1)

    result = trader.update_position_underlying_levels(
        pos.id,
        underlying_stop=401.10,
        underlying_target1=401.50,
    )

    assert result["ok"] is False
    assert "below current SPY" in result["error"]


def test_update_position_levels_allows_short_profit_protecting_stop():
    trader = _make_trader()
    trader.feed.bars_5s.append(
        Bar(ts=datetime(2026, 5, 4, 14, 36, tzinfo=ET),
            open=399.0, high=399.0, low=399.0, close=399.0, volume=100)
    )
    pos = _make_position(trader, direction=Direction.SHORT, right="P", qty=1)

    result = trader.update_position_underlying_levels(
        pos.id,
        underlying_stop=399.50,
        underlying_target1=398.50,
    )

    assert result["ok"] is True
    assert pos.underlying_stop == 399.50


def test_update_position_levels_rejects_short_stop_already_crossed():
    trader = _make_trader()
    trader.feed.bars_5s.append(
        Bar(ts=datetime(2026, 5, 4, 14, 36, tzinfo=ET),
            open=399.0, high=399.0, low=399.0, close=399.0, volume=100)
    )
    pos = _make_position(trader, direction=Direction.SHORT, right="P", qty=1)

    result = trader.update_position_underlying_levels(
        pos.id,
        underlying_stop=398.90,
        underlying_target1=398.50,
    )

    assert result["ok"] is False
    assert "above current SPY" in result["error"]


def test_update_position_trail_can_target_one_manual_contract_leg():
    trader = _make_trader()
    pos = _make_position(trader, direction=Direction.LONG, right="C", qty=2)
    _add_manual_legs(pos)

    result = trader.update_position_underlying_levels(
        pos.id,
        leg_id="L2",
        manual_trail_swings=True,
    )

    assert result["ok"] is True
    assert pos.legs[0].manual_trail_swings is False
    assert pos.legs[1].manual_trail_swings is True
    assert pos.manual_trail_swings is False


def test_update_position_trail_without_leg_updates_all_manual_contracts():
    trader = _make_trader()
    pos = _make_position(trader, direction=Direction.LONG, right="C", qty=2)
    _add_manual_legs(pos)

    result = trader.update_position_underlying_levels(
        pos.id,
        manual_trail_swings=True,
    )

    assert result["ok"] is True
    assert pos.manual_trail_swings is True
    assert all(leg.manual_trail_swings is True for leg in pos.legs)


def test_manual_leg_target_closes_only_that_contract():
    trader = _make_trader()
    pos = _make_position(trader, direction=Direction.LONG, right="C", qty=2)
    _add_manual_legs(pos)
    pos.legs[0].underlying_target1 = 400.20
    pos.legs[1].underlying_target1 = 400.80
    trader.client.set_close_response("Filled", filled=1, avg=1.20)

    asyncio.run(
        trader._manage(
            Bar(
                ts=datetime(2026, 5, 4, 14, 36, tzinfo=ET),
                open=400.0,
                high=400.25,
                low=399.90,
                close=400.18,
                volume=100,
            )
        )
    )

    assert pos.qty_open == 1
    assert pos.closed is False
    assert pos.legs[0].closed is True
    assert pos.legs[0].qty_open == 0
    assert pos.legs[0].close_reason == "manual leg L1 TP hit"
    assert pos.legs[1].closed is False
    assert pos.legs[1].qty_open == 1
    assert pos in trader.open_positions


def test_manual_leg_target_with_trail_ratchets_instead_of_closing():
    trader = _make_trader()
    pos = _make_position(trader, direction=Direction.LONG, right="C", qty=2)
    _add_manual_legs(pos)
    pos.legs[0].underlying_target1 = 400.20
    pos.legs[0].manual_trail_swings = True

    asyncio.run(
        trader._manage(
            Bar(
                ts=datetime(2026, 5, 4, 14, 36, tzinfo=ET),
                open=400.0,
                high=400.25,
                low=399.90,
                close=400.18,
                volume=100,
            )
        )
    )

    assert pos.qty_open == 2
    assert pos.legs[0].closed is False
    assert pos.legs[0].trail_active is True
    assert pos.legs[0].underlying_stop == 400.20
    assert trader.client.placed_orders == []


def test_manual_trailed_leg_stop_closes_only_that_contract():
    trader = _make_trader()
    pos = _make_position(trader, direction=Direction.LONG, right="C", qty=2)
    _add_manual_legs(pos)
    pos.legs[0].underlying_stop = 400.20
    pos.legs[0].underlying_target1 = 400.20
    pos.legs[0].manual_trail_swings = True
    pos.legs[0].trail_active = True
    trader.client.set_close_response("Filled", filled=1, avg=1.22)

    asyncio.run(
        trader._manage(
            Bar(
                ts=datetime(2026, 5, 4, 14, 37, tzinfo=ET),
                open=400.25,
                high=400.30,
                low=400.18,
                close=400.19,
                volume=100,
            )
        )
    )

    assert pos.qty_open == 1
    assert pos.legs[0].closed is True
    assert pos.legs[0].close_reason == "manual leg L1 stop hit"
    assert pos.legs[1].closed is False


# --------------------------------------------------------------------------- #
# manual_buy_option — entry guards
# --------------------------------------------------------------------------- #
def test_manual_buy_level_points_widens_initial_stop_and_tp():
    trader = _make_trader(_cfg(scalper_manual_default_level_points=0.40))
    asyncio.run(trader.start())
    snap = {"symbol": "SPY", "expiry": "20260507", "strike": 400.0,
            "right": "C", "mid": 1.30, "bid": 1.28, "ask": 1.32}
    result = asyncio.run(trader.manual_buy_option(
        direction=Direction.LONG,
        snapshot=snap,
        quantity=1,
        underlying_price=400.0,
        level_points=1.25,
    ))

    assert result["ok"] is True
    pos = result["position"]
    assert abs(float(pos["underlying_stop"]) - (400.0 - 1.25)) < 1e-6
    assert abs(float(pos["underlying_target1"]) - (400.0 + 1.25)) < 1e-6


def test_manual_buy_uses_ask_based_limit_when_configured():
    trader = _make_trader(_cfg(scalper_option_entry_limit_offset_cents=0.02))
    asyncio.run(trader.start())
    snap = {"symbol": "SPY", "expiry": "20260507", "strike": 400.0,
            "right": "C", "mid": 1.30, "bid": 1.28, "ask": 1.32}

    result = asyncio.run(trader.manual_buy_option(
        direction=Direction.LONG,
        snapshot=snap,
        quantity=1,
        underlying_price=400.0,
    ))

    assert result["ok"] is True
    assert trader.client.placed_orders[-1]["action"] == "BUY"
    assert abs(trader.client.placed_orders[-1]["lim"] - 1.34) < 1e-6


def test_manual_buy_inactive_order_surfaces_broker_reason():
    trader = _make_trader()
    asyncio.run(trader.start())
    trader.client.set_limit_response(
        "Inactive",
        log_message="order rejected by broker",
    )
    snap = {"symbol": "SPY", "expiry": "20260507", "strike": 400.0,
            "right": "C", "mid": 1.30, "bid": 1.28, "ask": 1.32}

    result = asyncio.run(trader.manual_buy_option(
        direction=Direction.LONG,
        snapshot=snap,
        quantity=1,
        underlying_price=400.0,
    ))

    assert result["ok"] is False
    assert "IBKR order inactive" in result["error"]
    assert "order rejected by broker" in result["error"]


def test_manual_buy_blocked_by_pyramid_guard():
    trader = _make_trader()
    asyncio.run(trader.start())  # subscribes 5s callback (no-op here)
    # Existing LONG already open.
    _make_position(trader, direction=Direction.LONG, right="C", qty=1)

    snap = {"symbol": "SPY", "expiry": "20260507", "strike": 400.0,
            "right": "C", "mid": 1.30, "bid": 1.28, "ask": 1.32}
    result = asyncio.run(trader.manual_buy_option(
        direction=Direction.LONG,
        snapshot=snap,
        quantity=1,
        underlying_price=400.0,
    ))

    assert result["ok"] is False
    assert "already open LONG" in result["error"]


def test_manual_buy_blocked_when_qty_exceeds_max():
    trader = _make_trader(_cfg(scalper_max_trade_contracts=2, scalper_manual_max_trade_contracts=2))
    asyncio.run(trader.start())
    snap = {"symbol": "SPY", "expiry": "20260507", "strike": 400.0,
            "right": "C", "mid": 1.30, "bid": 1.28, "ask": 1.32}
    result = asyncio.run(trader.manual_buy_option(
        direction=Direction.LONG,
        snapshot=snap,
        quantity=5,
        underlying_price=400.0,
    ))

    assert result["ok"] is False
    assert "manual max contracts 2" in result["error"]
    assert result["max_contracts"] == 2


def test_manual_buy_blocked_when_mid_unavailable():
    trader = _make_trader()
    asyncio.run(trader.start())
    snap = {"symbol": "SPY", "expiry": "20260507", "strike": 400.0,
            "right": "C", "mid": 0.0, "bid": 0.0, "ask": 0.0}
    result = asyncio.run(trader.manual_buy_option(
        direction=Direction.LONG,
        snapshot=snap,
        quantity=1,
        underlying_price=400.0,
    ))

    assert result["ok"] is False
    assert "no usable option snapshot/mid" in result["error"]


def test_manual_buy_blocked_when_daily_loss_cap_hit():
    trader = _make_trader(_cfg(scalper_daily_loss_cap_usd=-100.0))
    asyncio.run(trader.start())
    # Pin both the session-date marker AND the realized-P&L so the
    # trader's _roll_session(...) doesn't wipe our test state on the
    # first call from inside can_enter().
    trader._pnl_session_date = datetime.now(ET).date().isoformat()
    trader._realized_pnl_today = -150.0   # already past cap
    snap = {"symbol": "SPY", "expiry": "20260507", "strike": 400.0,
            "right": "C", "mid": 1.30, "bid": 1.28, "ask": 1.32}
    result = asyncio.run(trader.manual_buy_option(
        direction=Direction.LONG,
        snapshot=snap,
        quantity=1,
        underlying_price=400.0,
    ))

    assert result["ok"] is False
    assert "daily loss cap" in result["error"]


# --------------------------------------------------------------------------- #
# Manual trail early-arm (trader.py:_maybe_arm_manual_leg_trail_early)
# --------------------------------------------------------------------------- #
def _make_legged_position(
    trader: PaperTrader,
    *,
    direction: Direction = Direction.LONG,
    qty: int = 2,
    entry: float = 600.00,
    stop_distance: float = 0.40,
    manual_trail: bool = True,
) -> Position:
    """Build a manual position with N legs sharing entry, R, etc."""
    if direction == Direction.LONG:
        init_stop = entry - stop_distance
        init_tp = entry + stop_distance
    else:
        init_stop = entry + stop_distance
        init_tp = entry - stop_distance
    initial_R = abs(entry - init_stop)
    legs = [
        PositionLeg(
            id=f"L{i}",
            qty_initial=1, qty_open=1,
            underlying_stop=init_stop,
            underlying_target1=init_tp,
            manual_trail_swings=manual_trail,
            entry_underlying=entry,
            initial_R=initial_R,
        )
        for i in range(1, qty + 1)
    ]
    contract = SimpleNamespace(symbol="SPY", lastTradeDateOrContractMonth="20260507",
                                strike=400.0, right="C")
    pos = Position(
        id=uuid.uuid4().hex[:8],
        direction=direction,
        strategy="manual",
        contract=contract,
        snapshot={"right": "C", "symbol": "SPY", "expiry": "20260507",
                  "strike": 400.0, "mid": 1.20},
        qty_initial=qty, qty_open=qty,
        entry_ts=datetime(2026, 5, 4, 14, 35, tzinfo=ET),
        entry_fill_price=1.20,
        underlying_at_entry=entry,
        entry_vwap=entry,
        underlying_stop=init_stop,
        underlying_target1=init_tp,
        underlying_target2=None,
        initial_R=initial_R,
        stop_buffer=0.0,
        last_underlying=entry,
        best_underlying=entry,
        manual=True,
        manual_trail_swings=manual_trail,
        legs=legs,
    )
    trader.open_positions.append(pos)
    return pos


import uuid  # placed after the helper definitions to avoid disturbing earlier imports


def test_manual_leg_arms_when_mfe_crosses_threshold():
    trader = _make_trader()  # arm_at_r=0.50 by default
    pos = _make_legged_position(trader)        # entry 600.00, R=0.40
    leg = pos.legs[0]

    # Simulate MFE = 0.30 (= 0.75R). 0.75R >= 0.50R threshold → arm.
    pos.best_underlying = 600.30
    trader._maybe_arm_manual_leg_trail_early(pos, leg)
    assert leg.trail_active is True


def test_manual_leg_does_not_arm_below_threshold():
    trader = _make_trader()
    pos = _make_legged_position(trader)
    leg = pos.legs[0]

    # MFE = 0.10 = 0.25R. Below 0.50R threshold → don't arm.
    pos.best_underlying = 600.10
    trader._maybe_arm_manual_leg_trail_early(pos, leg)
    assert leg.trail_active is False


def test_manual_leg_does_not_arm_when_trail_disabled():
    trader = _make_trader()
    pos = _make_legged_position(trader, manual_trail=False)
    leg = pos.legs[0]

    # MFE well above threshold but trailing disabled → never arm.
    pos.best_underlying = 600.50
    trader._maybe_arm_manual_leg_trail_early(pos, leg)
    assert leg.trail_active is False


def test_manual_leg_does_not_arm_when_already_active():
    trader = _make_trader()
    pos = _make_legged_position(trader)
    leg = pos.legs[0]
    leg.trail_active = True
    original_stop = float(leg.underlying_stop)

    pos.best_underlying = 600.50    # well past threshold
    trader._maybe_arm_manual_leg_trail_early(pos, leg)
    # Idempotent: nothing about the leg changes.
    assert leg.trail_active is True
    assert leg.underlying_stop == original_stop


def test_manual_leg_arm_disabled_when_knob_zero():
    trader = _make_trader(_cfg(scalper_manual_trail_arm_at_r=0.0))
    pos = _make_legged_position(trader)
    leg = pos.legs[0]

    pos.best_underlying = 600.50
    trader._maybe_arm_manual_leg_trail_early(pos, leg)
    # arm_at_r=0 → legacy "arm only on TP touch" behaviour.
    assert leg.trail_active is False


def test_manual_leg_arm_short_direction():
    trader = _make_trader()
    pos = _make_legged_position(
        trader, direction=Direction.SHORT, entry=600.00, stop_distance=0.40,
    )
    leg = pos.legs[0]
    # SHORT MFE = entry - best (price moves DOWN in our favour).
    # MFE = 0.30 = 0.75R → should arm.
    pos.best_underlying = 599.70
    trader._maybe_arm_manual_leg_trail_early(pos, leg)
    assert leg.trail_active is True


def test_manual_leg_initial_r_falls_back_when_unset():
    trader = _make_trader()
    pos = _make_legged_position(trader)
    leg = pos.legs[0]
    leg.initial_R = None     # simulate stale persisted leg
    leg.entry_underlying = 600.00
    leg.underlying_stop = 599.60
    # Helper should compute |600 - 599.60| = 0.40
    r = trader._manual_leg_initial_r(pos, leg)
    assert abs(r - 0.40) < 1e-9


def test_ratchet_to_tp_idempotent():
    trader = _make_trader()
    pos = _make_legged_position(trader)
    leg = pos.legs[0]
    # Already at TP → no further movement.
    leg.underlying_stop = float(leg.underlying_target1)
    before = leg.underlying_stop
    trader._ratchet_manual_leg_stop_to_tp(pos, leg)
    assert leg.underlying_stop == before


def test_ratchet_to_tp_moves_stop_when_below():
    trader = _make_trader()
    pos = _make_legged_position(trader)        # LONG entry 600, TP 600.40, stop 599.60
    leg = pos.legs[0]
    trader._ratchet_manual_leg_stop_to_tp(pos, leg)
    assert leg.underlying_stop == leg.underlying_target1   # 600.40


# --------------------------------------------------------------------------- #
# Position-level early-arm (legacy non-legged path)
# --------------------------------------------------------------------------- #
def test_manual_position_arms_when_mfe_crosses_threshold():
    trader = _make_trader()
    pos = _make_position(trader, direction=Direction.LONG, qty=1, entry_fill=1.20)
    pos.manual = True
    pos.manual_trail_swings = True
    pos.underlying_at_entry = 600.00
    pos.underlying_stop = 599.60          # R = 0.40
    pos.underlying_target1 = 600.40
    pos.initial_R = 0.40
    pos.best_underlying = 600.30          # 0.75R

    trader._maybe_arm_manual_position_trail_early(pos)
    assert pos.trail_active is True


def test_manual_position_no_arm_after_t1_taken():
    trader = _make_trader()
    pos = _make_position(trader, direction=Direction.LONG, qty=1, entry_fill=1.20)
    pos.manual = True
    pos.manual_trail_swings = True
    pos.half_taken = True                # already past T1 — strategy ratchet handled it
    pos.underlying_at_entry = 600.00
    pos.initial_R = 0.40
    pos.best_underlying = 601.00         # well past

    trader._maybe_arm_manual_position_trail_early(pos)
    # Once half_taken is True the strategy-side ratchet owns trail
    # state — we do nothing.
    assert pos.trail_active is False
