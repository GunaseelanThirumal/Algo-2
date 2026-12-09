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
    """Configurable parameters for Entry, Stop Loss, Target, Sizing, and intraday rules."""

    entry_offset_pct: float = 0.001   # 0.10% (preferred start of 0.1% - 0.2%)
    sl_offset_pct: float = 0.001      # 0.10% (preferred start of 0.1% - 0.2%)
    one_trade_per_day: bool = True
    max_entry_candles: int = 0        # 0 = disabled; >0 skips if unfilled within N candles
    stagnation_minutes: int = 0       # 0 = disabled; >0 exits if target % not reached in M mins
    stagnation_target_pct: float = 0.50  # 0.50 = 50% of distance from entry to target
    # Trading Instruction V3 (BOF-Aligned) execution & risk sizing fields
    entry_mode: Literal["level_limit_offset", "failure_close"] = "level_limit_offset"
    sl_mode: Literal["reversed_candle", "sequence_extreme"] = "reversed_candle"
    target_mode: Literal["pivot_5m", "fixed_3r"] = "pivot_5m"
    reward_r_multiple: float = 3.0
    sl_buffer_pct: float = 0.0
    fixed_risk_per_trade: float = 0.0
    max_notional_cap: float = 0.0
    min_sl_pct: float = 0.0
    recalc_r_at_fill: bool = True

    @classmethod
    def v3_bof_preset(
        cls,
        *,
        entry_mode: Literal["level_limit_offset", "failure_close"] = "failure_close",
        sl_mode: Literal["reversed_candle", "sequence_extreme"] = "sequence_extreme",
        target_mode: Literal["pivot_5m", "fixed_3r"] = "fixed_3r",
        reward_r_multiple: float = 3.0,
        sl_buffer_pct: float = 0.0,
        fixed_risk_per_trade: float = 1000.0,
        max_notional_cap: float = 0.0,
        min_sl_pct: float = 0.0,
        one_trade_per_day: bool = False,
    ) -> ExecutionConfig:
        """Preset aligned with Trading Instruction V3 BOF execution & sizing."""
        return cls(
            one_trade_per_day=one_trade_per_day,
            entry_mode=entry_mode,
            sl_mode=sl_mode,
            target_mode=target_mode,
            reward_r_multiple=reward_r_multiple,
            sl_buffer_pct=sl_buffer_pct,
            fixed_risk_per_trade=fixed_risk_per_trade,
            max_notional_cap=max_notional_cap,
            min_sl_pct=min_sl_pct,
        )


@dataclass(frozen=True, slots=True)
class TradePlan:
    """Exact Entry, Stop Loss, and Target derived from a TTF/BOF ReversalSignal."""

    symbol: str
    direction: Literal["SHORT", "LONG"]
    scenario: ReversalScenario
    htf_price: float
    touch_time: datetime
    reversal_time: datetime
    entry_price: float
    sl_price: float
    target_price: float
    entry_mode: Literal["level_limit_offset", "failure_close"] = "level_limit_offset"
    target_mode: Literal["pivot_5m", "fixed_3r"] = "pivot_5m"
    risk_per_share: float = 0.0
    planned_qty: int = 0
    bem_pct: float = 0.0
    fractal_depth: int = 2
    market_regime: str = "RANGING"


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
    actual_entry_price: float | None = None
    actual_sl_price: float | None = None
    actual_target_price: float | None = None
    actual_risk_per_share: float = 0.0
    actual_qty: int = 0
    r_multiple: float = 0.0
