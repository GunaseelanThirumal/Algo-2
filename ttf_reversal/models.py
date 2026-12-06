"""Data models for the 5-minute Rules For Reversal TTF Engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Literal

from htf_sr.models import HTFLevel


class ReversalScenario(str, Enum):
    SCENARIO_1 = "scenario_1"
    SCENARIO_2 = "scenario_2"
    SCENARIO_3 = "scenario_3"


@dataclass(frozen=True, slots=True)
class TTFConfig:
    """Configuration for 5-minute Reversal TTF detection and Step 3 targeting."""

    max_break_pct_candle1: float = 0.01  # Rule 1: ignore if Candle 1 breaks >= 1%
    strict_5m_fractal_inequality: bool = True
    require_uncrossed_target: bool = False
    require_full_htf_levels: bool = False
    required_htf_count_per_side: int = 3
    entry_offset_min_pct: float = 0.001  # 0.1%
    entry_offset_max_pct: float = 0.002  # 0.2%


@dataclass(frozen=True, slots=True)
class TouchTracker:
    """In-progress 1-to-3 candle touch state against a specific HTF level."""

    level: HTFLevel
    candle_1_time: datetime
    candle_1_high: float
    candle_1_low: float
    candles_elapsed: int
    status: Literal["watching_c2", "watching_c3"]


@dataclass(frozen=True, slots=True)
class ReversalSignal:
    """Confirmed Scenario 1, 2, or 3 reversal signal with Step 3 5m target."""

    level: HTFLevel
    scenario: ReversalScenario
    touch_time: datetime
    reversal_time: datetime
    reversed_candle_high: float
    reversed_candle_low: float
    target_price: float | None
    target_pivot_time: datetime | None
    target_confirmed_at: datetime | None


@dataclass(frozen=True, slots=True)
class TTFState:
    """Output emitted at the close of each 5-minute candle on the trading day."""

    as_of: datetime
    active_trackers: tuple[TouchTracker, ...] = field(default_factory=tuple)
    new_signals: tuple[ReversalSignal, ...] = field(default_factory=tuple)
    ignored_touches: tuple[tuple[HTFLevel, datetime, str], ...] = field(default_factory=tuple)
