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


class MarketRegime(str, Enum):
    """Causal HTF market regime classification computed at TD-1 close."""

    UPTREND = "UPTREND"
    DOWNTREND = "DOWNTREND"
    RANGING = "RANGING"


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
    fractal_depth: int = 2


@dataclass(frozen=True, slots=True)
class HTFSRConfig:
    """Configuration parameters for the HTF S&R and V3 VRZ/Regime rules."""

    target_count: int = 3
    window_step_days: int = 5
    max_window_days: int | None = None
    proximity_pct: float = 0.0025  # 0.25%
    strict_fractal_inequality: bool = True
    uncrossed_mode: UncrossedMode = UncrossedMode.PIVOTS_ONLY
    session_start_hour: int = 9
    session_start_minute: int = 15
    include_partial_eod_bar: bool = True
    require_2h_confirmation: bool = True
    require_staircase: bool = True
    exclude_evening_sessions: bool = False
    max_session_open_delay_minutes: int | None = None
    regime_method: Literal["swing_structure", "ema_adx", "none"] = "swing_structure"
    regime_swing_timeframe: Literal["2h", "30m"] = "2h"
    regime_adx_timeframe: Literal["30m", "2h"] = "30m"
    regime_ema_period: int = 20
    regime_ema_slope_bars: int = 3
    regime_adx_period: int = 14
    regime_adx_threshold: float = 20.0

    @classmethod
    def v3_bof_preset(
        cls,
        *,
        max_window_days: int | None = None,
        require_2h_confirmation: bool = True,
        require_staircase: bool = True,
        regime_method: Literal["swing_structure", "ema_adx", "none"] = "swing_structure",
        regime_swing_timeframe: Literal["2h", "30m"] = "2h",
        regime_adx_timeframe: Literal["30m", "2h"] = "30m",
        regime_adx_threshold: float = 20.0,
    ) -> HTFSRConfig:
        """Preset aligned with Trading Instruction V3 (BOF + session hygiene)."""
        return cls(
            max_window_days=max_window_days,
            require_2h_confirmation=require_2h_confirmation,
            require_staircase=require_staircase,
            exclude_evening_sessions=True,
            max_session_open_delay_minutes=15,
            regime_method=regime_method,
            regime_swing_timeframe=regime_swing_timeframe,
            regime_adx_timeframe=regime_adx_timeframe,
            regime_adx_threshold=regime_adx_threshold,
        )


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
    market_regime: MarketRegime = MarketRegime.RANGING
    regime_swing: MarketRegime = MarketRegime.RANGING
    regime_ema_adx: MarketRegime = MarketRegime.RANGING
