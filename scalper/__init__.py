"""SPY 5-second scalper — underlying-led pullback engine.

PR1 ships the streaming feed only (tape + 5s bars + 1m/5m rollups +
session VWAP). Signal logic and order placement land in PR2 / PR3.

Strategy reference: signal on SPY microstructure, execute via SPY
options chosen at fire time. See README for the full spec.
"""
from .engine import AlertRecord, ScalperEngine
from .feed import Bar, SessionVWAP, SpyFeed
from .risk import RiskConfig, RiskGate
from .signals import (
    BreakoutRetestStrategy,
    Direction,
    FireSignal,
    FiveMinuteStructure,
    SignalConfig,
    SignalEngine,
    State,
    VwapReclaimStrategy,
)
from .store import ScalperStore
from .trader import PaperTrader, Position

__all__ = [
    "AlertRecord",
    "Bar",
    "BreakoutRetestStrategy",
    "Direction",
    "FireSignal",
    "FiveMinuteStructure",
    "PaperTrader",
    "Position",
    "RiskConfig",
    "RiskGate",
    "ScalperEngine",
    "ScalperStore",
    "SessionVWAP",
    "SignalConfig",
    "SignalEngine",
    "SpyFeed",
    "State",
    "VwapReclaimStrategy",
]
