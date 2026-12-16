"""Data models and configuration for the FVG + Liquidity + BOS strategy."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal


@dataclass(frozen=True, slots=True)
class FvgLiqBosConfig:
    """Explicit configuration for FVG + Liquidity + BOS detection and execution."""

    # Timeframes
    fvg_tf: Literal["5m", "15m"] = "15m"
    confirm_tf: Literal["5m", "15m"] = "15m"
    direction: Literal["both", "long", "short"] = "both"

    # FVG detection
    min_fvg_pct: float = 0.0005  # 0.05% minimum gap height relative to price
    min_impulse_body_pct: float = 0.0010  # 0.10% minimum middle-candle body
    max_fvg_age_bars: int = 40  # max bars on fvg_tf before an armed/untriggered FVG expires
    allow_overnight_fvg: bool = False  # if False, only trade FVGs formed on the same trading day

    # Liquidity & BOS structure (on fvg_tf)
    liq_pivot_left: int = 1
    liq_pivot_right: int = 1
    require_liq_and_bos: bool = True  # False allows ablation vs raw FVG retest

    # Entry confirmation & execution
    sl_buffer_pct: float = 0.0005  # 0.05% buffer beyond far edge of FVG
    min_sl_pct: float = 0.0015  # 0.15% minimum SL distance
    max_sl_pct: float = 0.0250  # 2.50% maximum SL distance
    target_rr: float = 3.0  # 1:3 R:R target
    be_trigger_rr: float = 1.5  # Move SL to breakeven at 1:1.5 R:R (<=0 disables)
    eod_time: str = "15:10"  # Intraday square-off & new-entry cutoff (IST)
    no_new_entry_after: str = "14:45"  # Latest confirmation bar close time for new entries
    min_entry_price: float = 100.0  # Minimum stock price filter


@dataclass(slots=True)
class FvgZone:
    """Tracks a detected 3-candle FVG through Liquidity -> BOS -> Retest lifecycle."""

    side: Literal["LONG", "SHORT"]
    low: float
    high: float
    created_bar_idx: int
    created_time: datetime
    created_date_str: str
    # Structural tracking on fvg_tf
    pre_liq_extreme: float  # Highest high (LONG) or lowest low (SHORT) before liquidity pullback
    liq_formed: bool = False
    liq_level: float = 0.0
    bos_level: float = 0.0
    bos_confirmed: bool = False
    bos_time: datetime | None = None
    retested: bool = False
    retest_time: datetime | None = None
    invalidated: bool = False
    triggered: bool = False


@dataclass(slots=True)
class FvgLiqBosTrade:
    """Executed trade record for FVG + Liquidity + BOS."""

    symbol: str
    side: Literal["LONG", "SHORT"]
    fvg_time: datetime
    bos_time: datetime | None
    confirm_time: datetime
    entry_time: datetime
    exit_time: datetime
    fvg_low: float
    fvg_high: float
    liq_level: float
    bos_level: float
    entry_price: float
    initial_sl: float
    target_price: float
    exit_price: float
    sl_pct: float
    be_triggered: bool
    exit_reason: Literal["TARGET", "SL", "BE", "EOD"]
    pnl_pct: float
    r_multiple: float
