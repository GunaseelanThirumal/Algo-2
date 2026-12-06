"""Data models and configuration for the Core HTF Support/Resistance Engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Literal


class UncrossedMode(str, Enum):
    """How Step 3 ("not crossed on the right side") is evaluated.

    - ALL_CANDLES: Disqualifies a candidate level if any subsequent completed
      30m candle (or current forming candle) to its right exceeds its high
      (for Highest) or breaks below its low (for Lowest).
    - PIVOTS_ONLY: Disqualifies a candidate level only if a subsequent 30m
      highest/lowest point (2L/2R) to its right crosses it (enforced naturally
      by the right-to-left staircase scan).
    """

    ALL_CANDLES = "all_candles"
    PIVOTS_ONLY = "pivots_only"


@dataclass(frozen=True, slots=True)
class Candle:
    """Immutable OHLCV candle bar.

    `timestamp` is the bar OPEN time (e.g., 09:15:00 IST for the 09:15-09:20 bar).
    """

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass(frozen=True, slots=True)
class HTFLevel:
    """A confirmed Support (Lowest) or Resistance (Highest) level."""

    kind: Literal["highest", "lowest"]
    price: float
    pivot_time_30m: datetime
    pivot_time_2h: datetime
    confirmed_at: datetime
    window_days_used: int


@dataclass(frozen=True, slots=True)
class HTFSRConfig:
    """Configuration parameters for the HTF S&R rules."""

    target_count: int = 3
    window_step_days: int = 5
    max_window_days: int | None = None
    proximity_pct: float = 0.0025  # 0.25%
    strict_fractal_inequality: bool = True
    uncrossed_mode: UncrossedMode = UncrossedMode.PIVOTS_ONLY
    session_start_hour: int = 9
    session_start_minute: int = 15
    include_partial_eod_bar: bool = True


@dataclass(frozen=True, slots=True)
class SRState:
    """Output state emitted at the close of each 5-minute candle."""

    as_of: datetime
    highest_levels: tuple[HTFLevel, ...] = field(default_factory=tuple)
    lowest_levels: tuple[HTFLevel, ...] = field(default_factory=tuple)
    window_days_highest: int = 5
    window_days_lowest: int = 5
    completed_30m_count: int = 0
    completed_2h_count: int = 0
