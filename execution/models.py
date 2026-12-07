"""Data models and configuration for Rules For Trading Execution."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Literal

from ttf_reversal.models import ReversalScenario


class TradeOutcome(str, Enum):
    WIN = "WIN"
    LOSS = "LOSS"
    EOD_EXIT = "EOD_EXIT"
    UNFILLED = "UNFILLED"
    INVALID = "INVALID"


@dataclass(frozen=True, slots=True)
class ExecutionConfig:
    """Configurable parameters for Entry, Stop Loss, and intraday backtest rules."""

    entry_offset_pct: float = 0.001   # 0.10% (preferred start of 0.1% - 0.2%)
    sl_offset_pct: float = 0.001      # 0.10% (preferred start of 0.1% - 0.2%)
    one_trade_per_day: bool = True
    max_entry_candles: int = 0        # 0 = disabled; >0 skips if unfilled within N candles
    stagnation_minutes: int = 0       # 0 = disabled; >0 exits if target % not reached in M mins
    stagnation_target_pct: float = 0.50  # 0.50 = 50% of distance from entry to target


@dataclass(frozen=True, slots=True)
class TradePlan:
    """Exact limit Entry, Stop Loss, and Target derived from a TTF ReversalSignal."""

    symbol: str
    direction: Literal["SHORT", "LONG"]
    scenario: ReversalScenario
    htf_price: float
    touch_time: datetime
    reversal_time: datetime
    entry_price: float
    sl_price: float
    target_price: float


@dataclass(frozen=True, slots=True)
class TradeRecord:
    """Completed intraday trade (or unfilled/invalid setup) for the trade ledger."""

    plan: TradePlan
    outcome: TradeOutcome
    order_placed_time: datetime | None
    entry_time: datetime | None
    exit_time: datetime | None
    exit_price: float | None
    pnl_points: float
    pnl_pct: float
    note: str = ""
