"""Data models and fully configurable parameters for pure SSRN-5851462 BOF."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

Direction = Literal["LONG", "SHORT"]
VRZZoneMode = Literal["pivot_pair", "middle_candle", "pct_band", "multi_pivot"]
TargetMode = Literal["fixed_r", "fixed_pct", "prev_pivot", "swing_5m_zigzag", "swing_5m_atr_fractal"]
UncrossedVRZMode = Literal["none", "close", "wick"]
SLAnchorMode = Literal["failure_candle", "two_bar_extreme"]
EntryFillMode = Literal["next_open", "failure_close"]
ExecutionMode = Literal["candle", "vrz_offset"]
RegimeFilter = Literal["none", "swing_structure"]
TrendState = Literal["UPTREND", "DOWNTREND", "RANGING"]
ExitReason = Literal["TARGET", "SL", "EOD", "OPEN"]


@dataclass(frozen=True, slots=True)
class BOFPureConfig:
    """Every rule from ssrn-5851462.pdf exposed as an explicit config field."""

    # --- VRZ (30-minute Visible Reversal Zone) rules (Sec. 8, Sec. 12.8) ---
    vrz_fractal_depth: int = 2  # 2 left + 1 middle + 2 right = 5-candle V-shape
    vrz_strict_inequality: bool = True  # Strict < for Low, strict > for High
    vrz_zone_mode: VRZZoneMode = "pivot_pair"  # [VRZ_Low, VRZ_High] band or "multi_pivot"
    vrz_pool_size: int = 3  # Used when vrz_zone_mode == "multi_pivot" (latest N highs & N lows)
    vrz_min_pivot_spacing_pct: float | None = None  # Cancel older pivot if within X fraction of a fresher one
    vrz_alternate_pivots: bool = False  # Enforce strict High<->Low alternation (no High between two Lows)
    vrz_keep_intraday_additions: bool = False  # Reset pool to vrz_pool_size at EOD, add intraday 30m pivots live
    vrz_pair_within_pool_only: bool = False  # Pair recent_highs/lows only within pool (avoid stale pivots)
    uncrossed_vrz_mode: UncrossedVRZMode = "none"  # "none" | "close" | "wick" (drop crossed pivots)
    vrz_band_pct: float = 0.001  # Used only when vrz_zone_mode == "pct_band" (0.10%)
    session_start_hour: int = 9
    session_start_minute: int = 15
    include_partial_eod_bar: bool = True
    exclude_evening_sessions: bool = False

    # --- Breakout & Failure rules (Sec. 5, 9, 10, 12.1-12.2, 13.2-13.3) ---
    require_fresh_breakout: bool = True  # C_{t-1} must be inside/at boundary
    min_bars_inside_before_bo: int = 1  # Min consecutive prior closes inside/at line before BO
    cross_day_inside_lookback: bool = True  # Allow min_bars_inside_before_bo to span prior session bars
    require_bo_close_beyond_prev_extreme: bool = False  # LONG: C_t <= L_{t-1}; SHORT: C_t >= H_{t-1}
    require_strict_inside_vrz: bool = True  # Failure close fully inside [low, high]
    require_structure_break: bool = True  # C_{t+1} < L_t (Short) / > H_t (Long)
    require_fail_no_beyond_bo_extreme: bool = False  # Short: H_{t+1} <= H_t; Long: L_{t+1} >= L_t
    require_third_candle_confirm: bool = False  # Optional Sec. 4.4 3rd candle check
    require_third_candle_no_vrz_touch: bool = False  # Short: H_{t+2} < VRZ_high; Long: L_{t+2} > VRZ_low

    # --- Optional candle-quality & BEM filters (Sec. 10.5-10.6, 12.3, 15.6) ---
    require_bof_candle_color: bool = False  # Optional: bearish for Short, bullish for Long
    max_bof_wick_ratio: float | None = None  # Max (total_wick / range) on failure candle
    min_bof_body_ratio: float | None = None  # Min (body / range) on failure candle
    max_breakout_wick_ratio: float | None = None  # Max (total_wick / range) on breakout candle
    min_breakout_body_ratio: float | None = None  # Min (body / range) on breakout candle
    max_bem_pct: float | None = None  # Max |C_t - boundary| / boundary
    max_bem_vrz_ratio: float | None = None  # Max |C_t - boundary| / (vrz_high - vrz_low)
    max_breakout_range_pct: float | None = None  # Max (H_t - L_t) / C_t
    max_failure_range_pct: float | None = None  # Max (H_{t+1} - L_{t+1}) / C_{t+1}

    # --- Overtrading & Regime rules (Sec. 14.6, Sec. 17.1) ---
    max_bof_per_vrz_side: int = 1  # 1 upside (Short) + 1 downside (Long) per VRZ
    block_rebreak_after_failed_bof_same_day: bool = False  # Skip same VRZ+side if earlier BO today had no reversal
    max_line_crosses_today: int | None = None  # Chop filter: skip if today's closes crossed VRZ line >= K times before BO
    max_prior_bars_outside_today: int | None = None  # Acceptance filter: skip if > K earlier bars today closed outside VRZ line
    max_prior_excursion_target_ratio: float | None = None  # Skip if prior excursion outside VRZ today >= R * |Target - Entry|
    max_opening_gap_outside_vrz_pct: float | None = None  # Skip if day open gapped > X fraction outside VRZ line
    max_opening_gap_pct: float | None = None  # Skip whole day if |today_open - prev_day_close| / prev_day_close > X
    approach_min_ratio: float | None = None  # Require D_approach >= ratio * D_opposite (Option A)
    max_opposite_spike_pct: float | None = None  # Skip if D_opposite / line > X (not a tiny spike)
    regime_filter: RegimeFilter = "none"  # Default "none" (pure indicator-free)

    # --- Execution, Risk & Reward rules (Sec. 12.5-12.6, 13.4-13.6, 14.1-14.3) ---
    execution_mode: ExecutionMode = "candle"  # "candle" (baseline) or "vrz_offset" (limit at VRZ±offset)
    entry_offset_pct: float = 0.001  # Used in vrz_offset: 0.1% inside VRZ line
    sl_offset_pct: float = 0.001  # Used in vrz_offset: 0.1% outside VRZ line
    target_mode: TargetMode = "fixed_r"  # "fixed_r" | "fixed_pct" | "prev_pivot" | "swing_5m_zigzag" | "swing_5m_atr_fractal"
    target_pct: float | None = None  # Optional fixed % target from Entry (e.g. 0.01 = 1.0%)
    min_target_pct: float = 0.005  # Used when target_mode is pivot/swing (>= 0.5% from Entry)
    swing_atr_period: int = 14  # ATR period for 5m visual swing detectors
    swing_zigzag_atr_mult: float = 2.0  # Reversal multiple of ATR to confirm a 5m ZigZag swing
    swing_zigzag_min_pct: float = 0.0  # Optional minimum % reversal floor for 5m ZigZag (e.g. 0.005)
    swing_fractal_depth: int = 4  # Bars each side for 5m ATR-prominent fractal
    swing_fractal_atr_mult: float = 1.0  # Min peak height above neighbor average in ATR units
    swing_pool_size: int = 6  # Recent uncrossed 5m swings to scan for target (0 = all)
    min_vrz_width_pct: float | None = None  # Optional min (VRZ_high - VRZ_low) / broken_line (e.g. 0.015 = 1.5%)
    max_entry_wait_bars: int | None = None  # Max 5m bars to wait for vrz_offset limit fill (None = EOD)
    max_pre_entry_target_progress: float | None = None  # Cancel limit order if price hits X fraction (e.g. 0.5) of target before fill
    entry_fill_mode: EntryFillMode = "next_open"  # Zero-lookahead default: open of t+2
    sl_anchor: SLAnchorMode = "failure_candle"  # Sec. 12.5 & 14.8 summary
    sl_buffer_pct: float = 0.0  # Optional buffer outside extreme candle
    reward_r_multiple: float = 3.0  # Fixed 3R target
    fixed_money_risk: float = 1000.0  # Position Size = fixed_money_risk / SL distance
    max_capital: float | None = None  # Optional notional cap per trade
    leverage: float = 1.0  # Used only when max_capital is set
    allow_multiple_open_positions: bool = False  # Max 1 active trade per symbol by default

    # --- Session timing (workspace Rule 3) ---
    eod_time: str = "15:10"  # IST cutoff for new entries and intraday square-off
    min_entry_price: float = 0.0  # Optional minimum share price filter
    record_diagnostics: bool = False  # Record per-trade filter metrics for Period Lens audit


@dataclass(frozen=True, slots=True)
class VRZPivot:
    """A confirmed 30-minute V-shaped (low) or Inverse V-shaped (high) pivot."""

    kind: Literal["high", "low"]
    price: float
    candle_low: float
    candle_high: float
    pivot_open_time: datetime
    pivot_close_time: datetime
    confirmed_at: datetime  # Close time of the (t + fractal_depth) bar
    bar_index_30m: int


@dataclass(frozen=True, slots=True)
class VRZZone:
    """Active Visible Reversal Zone band [low, high]."""

    zone_id: str
    low: float
    high: float
    formed_at: datetime
    high_pivot_time: datetime | None
    low_pivot_time: datetime | None

    @property
    def width(self) -> float:
        return self.high - self.low


@dataclass(frozen=True, slots=True)
class BOFPureSignal:
    """A confirmed Breakout Failure signal detected on closed 5m bars."""

    symbol: str
    direction: Direction
    zone: VRZZone
    breakout_bar_time: datetime
    breakout_open: float
    breakout_high: float
    breakout_low: float
    breakout_close: float
    failure_bar_time: datetime
    failure_open: float
    failure_high: float
    failure_low: float
    failure_close: float
    third_bar_time: datetime | None
    bem_points: float
    bem_pct: float
    bem_vrz_ratio: float
    breakout_body_ratio: float
    breakout_wick_ratio: float
    failure_body_ratio: float
    failure_wick_ratio: float
    trend_state: TrendState
    planned_entry: float
    planned_sl: float
    planned_risk_per_share: float
    planned_target: float
    diagnostics: dict[str, object] | None = None


@dataclass(slots=True)
class BOFPureTrade:
    """Executed (simulated) pure BOF trade record."""

    symbol: str
    direction: Direction
    zone_id: str
    vrz_low: float
    vrz_high: float
    breakout_bar_time: datetime
    failure_bar_time: datetime
    entry_time: datetime
    entry_price: float
    sl_price: float
    target_price: float
    risk_per_share: float
    quantity: int
    bem_points: float
    bem_pct: float
    bem_vrz_ratio: float
    breakout_body_ratio: float
    breakout_wick_ratio: float
    failure_body_ratio: float
    failure_wick_ratio: float
    trend_state: TrendState
    exit_time: datetime | None = None
    exit_price: float | None = None
    exit_reason: ExitReason = "OPEN"
    pnl: float = 0.0
    r_multiple: float = 0.0
    same_bar_conflict: bool = False
    diagnostics: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class BOFPureMetrics:
    """Summary performance metrics including paper Expectancy (Sec. 12.7, 16.2)."""

    total_breakouts: int
    total_bof_signals: int
    p_bof: float  # NBOF / NBO (Sec. 12.4)
    total_trades: int
    wins: int
    losses: int
    eod_exits: int
    win_rate: float
    loss_rate: float
    avg_win_r: float
    avg_loss_r: float
    expectancy_r: float  # E = (W * RR) - (L * 1) using fixed/configured RR
    realized_expectancy_r: float  # Average realized R per closed trade
    total_pnl: float
    gross_profit: float
    gross_loss: float
    profit_factor: float
