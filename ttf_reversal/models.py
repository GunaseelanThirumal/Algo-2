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
    BOF_STRICT = "bof_strict"


@dataclass(frozen=True, slots=True)
class TTFConfig:
    """Configuration for 5-minute Reversal TTF / V3 BOF detection and targeting."""

    max_break_pct_candle1: float = 0.01  # V2 Rule 1: ignore if Candle 1 breaks >= 1%
    strict_5m_fractal_inequality: bool = True
    require_uncrossed_target: bool = False
    require_full_htf_levels: bool = False
    required_htf_count_per_side: int = 3
    entry_offset_min_pct: float = 0.001  # 0.1%
    entry_offset_max_pct: float = 0.002  # 0.2%
    # Trading Instruction V3 (BOF-Aligned) parameters (V2 defaults kept above)
    bof_mode: Literal["v2_colour_change", "v3_bof_strict"] = "v2_colour_change"
    max_breakout_bars: int = 1
    require_structural_break: bool = True
    max_bem_pct: float = 0.01
    max_bem_atr_mult: float = 0.0
    max_bof_per_level_per_side: int = 1
    bof_cap_scope: Literal["per_day", "per_vrz_lifetime"] = "per_day"
    target_mode: Literal["pivot_5m", "fixed_3r"] = "pivot_5m"
    reward_r_multiple: float = 3.0
    regime_filter_enabled: bool = False
    min_body_to_range_ratio: float = 0.0
    max_candle_atr_mult: float = 0.0
    atr_period: int = 14
    no_new_entry_after_time: str = ""
    exclude_evening_sessions: bool = False
    max_session_open_delay_minutes: int | None = None

    @classmethod
    def v3_bof_preset(
        cls,
        *,
        require_full_htf_levels: bool = True,
        max_breakout_bars: int = 1,
        require_structural_break: bool = True,
        max_bem_pct: float = 0.01,
        max_bem_atr_mult: float = 0.0,
        max_bof_per_level_per_side: int = 1,
        bof_cap_scope: Literal["per_day", "per_vrz_lifetime"] = "per_day",
        target_mode: Literal["pivot_5m", "fixed_3r"] = "fixed_3r",
        reward_r_multiple: float = 3.0,
        regime_filter_enabled: bool = True,
        min_body_to_range_ratio: float = 0.35,
        max_candle_atr_mult: float = 2.5,
        atr_period: int = 14,
        no_new_entry_after_time: str = "14:45",
        exclude_evening_sessions: bool = True,
        max_session_open_delay_minutes: int | None = 15,
    ) -> TTFConfig:
        """Preset aligned with Trading Instruction V3 (BOF-Strict)."""
        return cls(
            require_full_htf_levels=require_full_htf_levels,
            bof_mode="v3_bof_strict",
            max_breakout_bars=max_breakout_bars,
            require_structural_break=require_structural_break,
            max_bem_pct=max_bem_pct,
            max_bem_atr_mult=max_bem_atr_mult,
            max_bof_per_level_per_side=max_bof_per_level_per_side,
            bof_cap_scope=bof_cap_scope,
            target_mode=target_mode,
            reward_r_multiple=reward_r_multiple,
            regime_filter_enabled=regime_filter_enabled,
            min_body_to_range_ratio=min_body_to_range_ratio,
            max_candle_atr_mult=max_candle_atr_mult,
            atr_period=atr_period,
            no_new_entry_after_time=no_new_entry_after_time,
            exclude_evening_sessions=exclude_evening_sessions,
            max_session_open_delay_minutes=max_session_open_delay_minutes,
        )


@dataclass(frozen=True, slots=True)
class BreakoutEvent:
    """Valid candle-close breakout beyond a VRZ boundary (for N_BO and BEM analytics)."""

    level: HTFLevel
    direction: Literal["SHORT", "LONG"]
    breakout_time: datetime
    breakout_close: float
    bem_abs: float
    bem_pct: float
    bem_atr: float | None
    accepted: bool
    reject_reason: str | None = None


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
    """Confirmed V2 Scenario 1-3 or V3 BOF_STRICT reversal signal."""

    level: HTFLevel
    scenario: ReversalScenario
    touch_time: datetime
    reversal_time: datetime
    reversed_candle_high: float
    reversed_candle_low: float
    target_price: float | None
    target_pivot_time: datetime | None
    target_confirmed_at: datetime | None
    breakout_candle_high: float = 0.0
    breakout_candle_low: float = 0.0
    breakout_candle_close: float = 0.0
    reversed_candle_close: float = 0.0
    bem_pct: float = 0.0
    bem_atr: float | None = None
    atr_5m: float | None = None
    market_regime: str = "RANGING"


@dataclass(frozen=True, slots=True)
class TTFState:
    """Output emitted at the close of each 5-minute candle on the trading day."""

    as_of: datetime
    active_trackers: tuple[TouchTracker, ...] = field(default_factory=tuple)
    new_signals: tuple[ReversalSignal, ...] = field(default_factory=tuple)
    ignored_touches: tuple[tuple[HTFLevel, datetime, str], ...] = field(default_factory=tuple)
    new_breakouts: tuple[BreakoutEvent, ...] = field(default_factory=tuple)
    n_bo: int = 0
    n_bof: int = 0
    n_bof_raw: int = 0
