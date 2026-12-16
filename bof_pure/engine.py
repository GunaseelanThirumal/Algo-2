"""Causal 5-minute BOF (Breakout Failure) detection & execution engine (SSRN-5851462)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, time
from math import floor
from typing import Sequence

from htf_sr.models import Candle

from .models import (
    BOFPureConfig,
    BOFPureMetrics,
    BOFPureSignal,
    BOFPureTrade,
    Direction,
    TrendState,
    VRZZone,
)
from .swings import Causal5mSwingDetector
from .vrz import CausalVRZDetector


def _parse_hhmm(value: str) -> time:
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid HH:MM time format: {value!r}")
    return time(int(parts[0]), int(parts[1]))


def _candle_ratios(c: Candle) -> tuple[float, float]:
    """Return (body_ratio, wick_ratio) relative to full candle range."""
    rng = c.high - c.low
    if rng <= 0:
        return 0.0, 0.0
    body = abs(c.close - c.open)
    wick = rng - body
    return body / rng, wick / rng


@dataclass(slots=True)
class _PendingBreakout:
    direction: Direction  # "SHORT" after upside BO, "LONG" after downside BO
    zone: VRZZone
    breakout_bar: Candle
    bem_points: float
    bem_pct: float
    bem_vrz_ratio: float
    bo_body_ratio: float
    bo_wick_ratio: float
    bars_inside: int = 0


@dataclass(slots=True)
class _PendingThirdBarConfirm:
    signal: BOFPureSignal
    failure_bar: Candle


@dataclass(slots=True)
class _PendingLimitOrder:
    signal: BOFPureSignal
    bars_waited: int = 0


class BOFPureEngine:
    """Single-symbol causal engine implementing ssrn-5851462.pdf strictly."""

    def __init__(self, symbol: str, config: BOFPureConfig | None = None) -> None:
        self.symbol = symbol
        self.config = config or BOFPureConfig()
        self._eod_time = _parse_hhmm(self.config.eod_time)
        self.vrz = CausalVRZDetector(self.config)
        self.swings = (
            Causal5mSwingDetector(self.config)
            if self.config.target_mode in ("swing_5m_zigzag", "swing_5m_atr_fractal")
            else None
        )

        # State tracking
        self._prev_candle: Candle | None = None
        self._day_closes: list[float] = []
        self._recent_bars: deque[Candle] = deque(maxlen=150)
        self._today_bars: list[Candle] = []
        self._today_open: float | None = None
        self._prev_day_close: float | None = None
        self._today_gap_pct: float = 0.0
        self._today_gap_dir: str = "Flat"
        self._today_open_bar_range_pct: float = 0.0
        self._today_open_bar_move_pct: float = 0.0
        self._pending_breakouts: list[_PendingBreakout] = []
        self._pending_third_confirms: list[_PendingThirdBarConfirm] = []
        self._pending_entry_signal: BOFPureSignal | None = None
        self._pending_limit_signals: list[_PendingLimitOrder] = []

        # One BOF per VRZ per side (Sec. 14.6): {(zone_id, direction): count}
        self._bof_counts_by_zone_side: dict[tuple[str, Direction], int] = {}
        # Same-day breakout-without-reversal tracker: {(zone_id, direction)}
        self._broken_no_bof_today: set[tuple[str, Direction]] = set()

        # Active & closed trades
        self.open_trades: list[BOFPureTrade] = []
        self.signals: list[BOFPureSignal] = []
        self.trades: list[BOFPureTrade] = []
        self.total_breakouts: int = 0

    def _in_eval_window(self, ts: datetime, eval_start_date: date | None) -> bool:
        return eval_start_date is None or ts.date() >= eval_start_date

    def _is_before_eod_cutoff(self, ts: datetime) -> bool:
        return ts.time() < self._eod_time

    def run(
        self,
        candles: Sequence[Candle],
        eval_start_date: date | None = None,
    ) -> list[BOFPureTrade]:
        """Process a chronologically sorted sequence of closed 5m candles."""
        for candle in candles:
            self.on_5m_bar(candle, eval_start_date=eval_start_date)
        return list(self.trades)

    def on_5m_bar(
        self,
        candle: Candle,
        eval_start_date: date | None = None,
    ) -> None:
        """Process one closed 5m bar with strict zero-lookahead ordering.

        Order inside each 5m bar:
          1. If session day rolled over, clear intraday pending states and close any stale trade.
          2. Fill pending next-bar-open entry signal at ``candle.open``.
          3. Check exits on open trades (SL-first if both SL and Target hit; EOD square-off).
          4. If evaluating (>= eval_start_date) and before EOD cutoff:
               a. Check pending 3rd-candle confirmations (only if enabled).
               b. Check pending breakouts from t-1 against current failure candle t.
               c. Detect fresh breakouts on current candle t against active confirmed VRZ zones.
          5. Update the 30m VRZ detector with the closed ``candle`` so newly confirmed
             VRZ pivots take effect on **subsequent** 5m bars only.
        """
        cfg = self.config

        # 1. Day rollover hygiene
        if self._prev_candle is not None and candle.timestamp.date() != self._prev_candle.timestamp.date():
            self._close_open_trades(
                exit_time=self._prev_candle.timestamp,
                exit_price=self._prev_candle.close,
                reason="EOD",
            )
            self._pending_breakouts.clear()
            self._pending_third_confirms.clear()
            self._pending_entry_signal = None
            self._pending_limit_signals.clear()
            self._broken_no_bof_today.clear()
            self._today_bars.clear()
            self._prev_day_close = self._prev_candle.close
            self._today_open = None
            self._today_gap_pct = 0.0
            self._today_gap_dir = "Flat"
            self._today_open_bar_range_pct = 0.0
            self._today_open_bar_move_pct = 0.0
            if not cfg.cross_day_inside_lookback:
                self._day_closes.clear()

        if self._today_open is None:
            self._today_open = candle.open
            if self._prev_day_close is not None and self._prev_day_close > 0:
                diff = self._today_open - self._prev_day_close
                self._today_gap_pct = abs(diff) / self._prev_day_close
                self._today_gap_dir = "Gap Up" if diff > 0 else ("Gap Down" if diff < 0 else "Flat")
            else:
                self._today_gap_pct = 0.0
                self._today_gap_dir = "Flat"
            if candle.close > 0:
                self._today_open_bar_range_pct = (candle.high - candle.low) / candle.close
            if candle.open > 0:
                self._today_open_bar_move_pct = (candle.close - candle.open) / candle.open

        # 2. Fill pending next-bar-open entry signal at this bar's open
        if self._pending_entry_signal is not None:
            sig = self._pending_entry_signal
            self._pending_entry_signal = None
            if (
                self._in_eval_window(candle.timestamp, eval_start_date)
                and self._is_before_eod_cutoff(candle.timestamp)
            ):
                self._open_trade(sig, entry_time=candle.timestamp, entry_price=candle.open)

        # 2b. Check pending VRZ-offset limit orders (execution_mode == "vrz_offset")
        if self._pending_limit_signals:
            if (
                self._in_eval_window(candle.timestamp, eval_start_date)
                and self._is_before_eod_cutoff(candle.timestamp)
            ):
                still_pending: list[_PendingLimitOrder] = []
                for lorder in self._pending_limit_signals:
                    lsig = lorder.signal
                    if lsig.failure_bar_time.date() != candle.timestamp.date():
                        continue
                    lorder.bars_waited += 1
                    if cfg.record_diagnostics and lsig.diagnostics is not None:
                        if lorder.bars_waited == 1:
                            c_ok = (
                                candle.close > lsig.failure_close
                                if lsig.direction == "LONG"
                                else candle.close < lsig.failure_close
                            )
                            nt_ok = (
                                candle.low > lsig.zone.low
                                if lsig.direction == "LONG"
                                else candle.high < lsig.zone.high
                            )
                            lsig.diagnostics["third_confirm_ok"] = c_ok
                            lsig.diagnostics["third_no_vrz_touch"] = nt_ok
                    touched = (
                        candle.low <= lsig.planned_entry
                        if lsig.direction == "LONG"
                        else candle.high >= lsig.planned_entry
                    )
                    if touched:
                        self._open_trade(lsig, entry_time=candle.timestamp, entry_price=lsig.planned_entry)
                    else:
                        if cfg.record_diagnostics and lsig.diagnostics is not None:
                            tdist = abs(lsig.planned_target - lsig.planned_entry)
                            if tdist > 0:
                                prog = (
                                    (candle.high - lsig.planned_entry) / tdist
                                    if lsig.direction == "LONG"
                                    else (lsig.planned_entry - candle.low) / tdist
                                )
                                prev_p = float(lsig.diagnostics.get("pre_entry_progress_pct", 0.0))
                                lsig.diagnostics["pre_entry_progress_pct"] = round(max(prev_p, prog * 100.0), 1)
                        missed_takeoff = False
                        if cfg.max_pre_entry_target_progress is not None:
                            frac = cfg.max_pre_entry_target_progress
                            if lsig.direction == "LONG":
                                cutoff_px = lsig.planned_entry + frac * (lsig.planned_target - lsig.planned_entry)
                                missed_takeoff = candle.high >= cutoff_px
                            else:
                                cutoff_px = lsig.planned_entry - frac * (lsig.planned_entry - lsig.planned_target)
                                missed_takeoff = candle.low <= cutoff_px
                        if not missed_takeoff and (
                            cfg.max_entry_wait_bars is None
                            or lorder.bars_waited < cfg.max_entry_wait_bars
                        ):
                            still_pending.append(lorder)
                self._pending_limit_signals = still_pending
            else:
                self._pending_limit_signals.clear()

        # 3. Manage open trades (conservative SL-first same-bar resolution)
        self._check_exits(candle)

        # 4. Evaluate signals using ONLY already-confirmed VRZ zones
        in_eval = self._in_eval_window(candle.timestamp, eval_start_date)
        before_eod = self._is_before_eod_cutoff(candle.timestamp)

        if in_eval and before_eod:
            # 4a. Pending 3rd-candle confirmation (optional Sec. 4.4)
            if self._pending_third_confirms:
                confirm_list = self._pending_third_confirms
                self._pending_third_confirms = []
                for pending in confirm_list:
                    if pending.failure_bar.timestamp.date() != candle.timestamp.date():
                        continue
                    ok = (
                        candle.close < pending.failure_bar.close
                        if pending.signal.direction == "SHORT"
                        else candle.close > pending.failure_bar.close
                    )
                    if ok and cfg.require_third_candle_no_vrz_touch:
                        if pending.signal.direction == "SHORT":
                            ok = candle.high < pending.signal.zone.high
                        else:
                            ok = candle.low > pending.signal.zone.low
                    if ok and cfg.max_pre_entry_target_progress is not None and cfg.execution_mode == "vrz_offset":
                        frac = cfg.max_pre_entry_target_progress
                        sig0 = pending.signal
                        if sig0.direction == "LONG":
                            cutoff_px = sig0.planned_entry + frac * (sig0.planned_target - sig0.planned_entry)
                            if candle.high >= cutoff_px:
                                ok = False
                        else:
                            cutoff_px = sig0.planned_entry - frac * (sig0.planned_entry - sig0.planned_target)
                            if candle.low <= cutoff_px:
                                ok = False
                    if ok:
                        updated_sig = BOFPureSignal(
                            **{
                                **{
                                    k: getattr(pending.signal, k)
                                    for k in pending.signal.__slots__
                                },
                                "third_bar_time": candle.timestamp,
                            }
                        )
                        self._emit_signal(updated_sig, fill_bar=candle)
                    else:
                        self._broken_no_bof_today.add(
                            (pending.signal.zone.zone_id, pending.signal.direction)
                        )

            # 4b. Check pending breakouts from VERY PREVIOUS bar (t-1)
            prev_breakouts = self._pending_breakouts
            self._pending_breakouts = []
            for pb in prev_breakouts:
                if pb.breakout_bar.timestamp.date() != candle.timestamp.date():
                    continue
                sig = self._evaluate_failure_candle(pb, candle)
                if sig is not None:
                    if cfg.require_third_candle_confirm:
                        self._pending_third_confirms.append(
                            _PendingThirdBarConfirm(signal=sig, failure_bar=candle)
                        )
                    else:
                        self._emit_signal(sig, fill_bar=candle)
                else:
                    self._broken_no_bof_today.add((pb.zone.zone_id, pb.direction))

            # 4c. Detect fresh breakouts on current closed bar against active VRZs
            self._detect_breakouts(candle)
        else:
            # Outside eval window or at/past EOD cutoff: expire intraday pending states
            self._pending_breakouts.clear()
            self._pending_third_confirms.clear()

        # 5. Update 30m VRZ detector & optional 5m swing detector (causal: affects future bars only)
        self.vrz.update(candle)
        if self.swings is not None:
            self.swings.update(candle)
        self._day_closes.append(candle.close)
        self._recent_bars.append(candle)
        self._today_bars.append(candle)
        if len(self._day_closes) > 200:
            del self._day_closes[:-100]
        self._prev_candle = candle

    def _detect_breakouts(self, candle: Candle) -> None:
        cfg = self.config
        prev = self._prev_candle
        if prev is None or prev.timestamp.date() != candle.timestamp.date():
            return
        if cfg.max_opening_gap_pct is not None and self._today_gap_pct > cfg.max_opening_gap_pct:
            return

        # Optional breakout candle range filter (Sec. 15.6)
        if cfg.max_breakout_range_pct is not None and candle.close > 0:
            if (candle.high - candle.low) / candle.close > cfg.max_breakout_range_pct:
                return

        bo_body_ratio, bo_wick_ratio = _candle_ratios(candle)
        if cfg.max_breakout_wick_ratio is not None and bo_wick_ratio > cfg.max_breakout_wick_ratio:
            return
        if cfg.min_breakout_body_ratio is not None and bo_body_ratio < cfg.min_breakout_body_ratio:
            return

        n_inside = max(1, cfg.min_bars_inside_before_bo)
        for zone in self.vrz.active_zones:
            # Upside breakout -> candidate SHORT BOF
            if cfg.require_fresh_breakout:
                if len(self._day_closes) < n_inside:
                    fresh_up = False
                    fresh_dn = False
                else:
                    recent = self._day_closes[-n_inside:]
                    fresh_up = all(c <= zone.high for c in recent)
                    fresh_dn = all(c >= zone.low for c in recent)
            else:
                fresh_up = True
                fresh_dn = True

            upside_bo = (
                candle.close > zone.high
                and fresh_up
                and ((not cfg.require_bo_close_beyond_prev_extreme) or candle.close >= prev.high)
            )
            if (
                upside_bo
                and self._can_take_zone_side(zone.zone_id, "SHORT")
                and self._passes_same_day_structure_filters(zone, "SHORT")
            ):
                bem = candle.close - zone.high
                bem_pct = bem / zone.high if zone.high > 0 else 0.0
                bem_vrz = bem / zone.width if zone.width > 0 else 0.0
                if self._passes_bem_and_regime(bem_pct, bem_vrz, "SHORT"):
                    self.total_breakouts += 1
                    b_in = 0
                    if cfg.record_diagnostics:
                        for c_val in reversed(self._day_closes):
                            if c_val <= zone.high:
                                b_in += 1
                            else:
                                break
                    self._pending_breakouts.append(
                        _PendingBreakout(
                            direction="SHORT",
                            zone=zone,
                            breakout_bar=candle,
                            bem_points=bem,
                            bem_pct=bem_pct,
                            bem_vrz_ratio=bem_vrz,
                            bo_body_ratio=bo_body_ratio,
                            bo_wick_ratio=bo_wick_ratio,
                            bars_inside=b_in,
                        )
                    )

            # Downside breakout -> candidate LONG BOF
            # Note: PDF p. 17 has a typo (`C_t > VRZ_low`); prose on p. 6, 12, 13, 17, 21
            # explicitly defines downside breakout as closing BELOW VRZ_low.
            downside_bo = (
                candle.close < zone.low
                and fresh_dn
                and ((not cfg.require_bo_close_beyond_prev_extreme) or candle.close <= prev.low)
            )
            if (
                downside_bo
                and self._can_take_zone_side(zone.zone_id, "LONG")
                and self._passes_same_day_structure_filters(zone, "LONG")
            ):
                bem = zone.low - candle.close
                bem_pct = bem / zone.low if zone.low > 0 else 0.0
                bem_vrz = bem / zone.width if zone.width > 0 else 0.0
                if self._passes_bem_and_regime(bem_pct, bem_vrz, "LONG"):
                    self.total_breakouts += 1
                    b_in = 0
                    if cfg.record_diagnostics:
                        for c_val in reversed(self._day_closes):
                            if c_val >= zone.low:
                                b_in += 1
                            else:
                                break
                    self._pending_breakouts.append(
                        _PendingBreakout(
                            direction="LONG",
                            zone=zone,
                            breakout_bar=candle,
                            bem_points=bem,
                            bem_pct=bem_pct,
                            bem_vrz_ratio=bem_vrz,
                            bo_body_ratio=bo_body_ratio,
                            bo_wick_ratio=bo_wick_ratio,
                            bars_inside=b_in,
                        )
                    )

    def _passes_same_day_structure_filters(self, zone: VRZZone, direction: Direction) -> bool:
        """Apply causal chop/acceptance/gap filters using ONLY bars strictly before breakout."""
        cfg = self.config
        line = zone.high if direction == "SHORT" else zone.low

        if cfg.max_opening_gap_outside_vrz_pct is not None and self._today_open is not None and line > 0:
            gap_frac = (
                (self._today_open - line) / line
                if direction == "SHORT"
                else (line - self._today_open) / line
            )
            if gap_frac > cfg.max_opening_gap_outside_vrz_pct:
                return False

        if cfg.max_prior_bars_outside_today is not None:
            out_cnt = sum(
                1 for b in self._today_bars
                if (b.close > line if direction == "SHORT" else b.close < line)
            )
            if out_cnt > cfg.max_prior_bars_outside_today:
                return False

        if cfg.max_line_crosses_today is not None and len(self._today_bars) >= 2:
            crosses = 0
            for i in range(1, len(self._today_bars)):
                prev_above = self._today_bars[i - 1].close > line
                cur_above = self._today_bars[i].close > line
                if prev_above != cur_above:
                    crosses += 1
            if crosses >= cfg.max_line_crosses_today:
                return False

        if cfg.approach_min_ratio is not None or cfg.max_opposite_spike_pct is not None:
            d_approach = 0.0
            d_opposite = 0.0
            # Phase 0 (Step A): any immediate opposite-side wick/poke right before BO (e.g. t-1)
            # Phase 1 (Step B): contiguous inside/approach excursion (farthest point inside)
            # Phase 2 (Step C): if no Phase-0 poke, immediate prior opposite-side excursion (Option A)
            phase = 0
            for b in reversed(self._recent_bars):
                is_opp_close = (b.close > line) if direction == "SHORT" else (b.close < line)
                is_opp_wick = (b.high > line) if direction == "SHORT" else (b.low < line)
                app_d = (line - b.low) if direction == "SHORT" else (b.high - line)
                opp_d = (b.high - line) if direction == "SHORT" else (line - b.low)

                if phase == 0:
                    if is_opp_wick:
                        if opp_d > d_opposite:
                            d_opposite = opp_d
                        if not is_opp_close and app_d > d_approach:
                            d_approach = app_d
                        if is_opp_close:
                            continue
                        phase = 1
                    else:
                        phase = 1
                        if app_d > d_approach:
                            d_approach = app_d
                elif phase == 1:
                    if is_opp_close:
                        if d_opposite > 0:
                            break  # Already found immediate opposite poke in Phase 0
                        phase = 2
                        if opp_d > d_opposite:
                            d_opposite = opp_d
                    else:
                        if app_d > d_approach:
                            d_approach = app_d
                else:
                    if not is_opp_close:
                        break
                    if opp_d > d_opposite:
                        d_opposite = opp_d
            if d_opposite > 0:
                if cfg.max_opposite_spike_pct is not None and line > 0:
                    if (d_opposite / line) > cfg.max_opposite_spike_pct:
                        return False
                if cfg.approach_min_ratio is not None:
                    if d_approach < cfg.approach_min_ratio * d_opposite:
                        return False

        return True

    def _can_take_zone_side(self, zone_id: str, direction: Direction) -> bool:
        key = (zone_id, direction)
        if self.config.block_rebreak_after_failed_bof_same_day and key in self._broken_no_bof_today:
            return False
        count = self._bof_counts_by_zone_side.get(key, 0)
        return count < self.config.max_bof_per_vrz_side

    def _passes_bem_and_regime(
        self,
        bem_pct: float,
        bem_vrz_ratio: float,
        direction: Direction,
    ) -> bool:
        cfg = self.config
        if cfg.max_bem_pct is not None and bem_pct > cfg.max_bem_pct:
            return False
        if cfg.max_bem_vrz_ratio is not None and bem_vrz_ratio > cfg.max_bem_vrz_ratio:
            return False
        if cfg.regime_filter == "swing_structure":
            trend = self.vrz.get_trend_state()
            if trend == "UPTREND" and direction != "LONG":
                return False
            if trend == "DOWNTREND" and direction != "SHORT":
                return False
        return True

    def _evaluate_failure_candle(
        self,
        pb: _PendingBreakout,
        fail: Candle,
    ) -> BOFPureSignal | None:
        cfg = self.config
        bo = pb.breakout_bar
        zone = pb.zone

        if pb.direction == "SHORT":
            inside_vrz = fail.close < zone.high and (
                (not cfg.require_strict_inside_vrz) or fail.close > zone.low
            )
            if not inside_vrz:
                return None
            if cfg.require_structure_break and not (fail.close < bo.low):
                return None
            if cfg.require_fail_no_beyond_bo_extreme and not (fail.high <= bo.high):
                return None
            if cfg.require_bof_candle_color and not (fail.close < fail.open):
                return None
        else:
            inside_vrz = fail.close > zone.low and (
                (not cfg.require_strict_inside_vrz) or fail.close < zone.high
            )
            if not inside_vrz:
                return None
            if cfg.require_structure_break and not (fail.close > bo.high):
                return None
            if cfg.require_fail_no_beyond_bo_extreme and not (fail.low >= bo.low):
                return None
            if cfg.require_bof_candle_color and not (fail.close > fail.open):
                return None

        fail_body_ratio, fail_wick_ratio = _candle_ratios(fail)
        if cfg.max_failure_range_pct is not None and fail.close > 0:
            if (fail.high - fail.low) / fail.close > cfg.max_failure_range_pct:
                return None
        if cfg.max_bof_wick_ratio is not None and fail_wick_ratio > cfg.max_bof_wick_ratio:
            return None
        if cfg.min_bof_body_ratio is not None and fail_body_ratio < cfg.min_bof_body_ratio:
            return None

        if fail.close < cfg.min_entry_price:
            return None

        # Optional minimum VRZ band width check (e.g. >= 1.5%)
        if cfg.min_vrz_width_pct is not None:
            broken_line = zone.high if pb.direction == "SHORT" else zone.low
            if broken_line <= 0 or (zone.width / broken_line) < cfg.min_vrz_width_pct:
                return None

        # Compute planned Entry / SL / Target based on execution_mode and target_mode
        if cfg.execution_mode == "vrz_offset":
            if pb.direction == "SHORT":
                planned_entry = zone.high * (1.0 - cfg.entry_offset_pct)
                planned_sl = zone.high * (1.0 + cfg.sl_offset_pct)
                risk = planned_sl - planned_entry
            else:
                planned_entry = zone.low * (1.0 + cfg.entry_offset_pct)
                planned_sl = zone.low * (1.0 - cfg.sl_offset_pct)
                risk = planned_entry - planned_sl
        else:
            planned_entry = fail.close
            if pb.direction == "SHORT":
                base_sl = (
                    fail.high
                    if cfg.sl_anchor == "failure_candle"
                    else max(bo.high, fail.high)
                )
                planned_sl = base_sl * (1.0 + cfg.sl_buffer_pct)
                risk = planned_sl - fail.close
            else:
                base_sl = (
                    fail.low
                    if cfg.sl_anchor == "failure_candle"
                    else min(bo.low, fail.low)
                )
                planned_sl = base_sl * (1.0 - cfg.sl_buffer_pct)
                risk = fail.close - planned_sl

        if risk <= 0:
            return None

        planned_target = self._compute_target(pb.direction, planned_entry, risk)
        if planned_target is None:
            return None

        # Optional prior-excursion vs target-distance filter (checked strictly before BO bar)
        if cfg.max_prior_excursion_target_ratio is not None and len(self._today_bars) >= 2:
            prior_bars = [b for b in self._today_bars if b.timestamp < bo.timestamp]
            if prior_bars:
                target_dist = abs(planned_target - planned_entry)
                if target_dist > 0:
                    if pb.direction == "SHORT":
                        excursion = max(0.0, max(b.high for b in prior_bars) - zone.high)
                    else:
                        excursion = max(0.0, zone.low - min(b.low for b in prior_bars))
                    if excursion >= cfg.max_prior_excursion_target_ratio * target_dist:
                        return None

        diag: dict[str, object] | None = None
        if cfg.record_diagnostics:
            broken_line = zone.high if pb.direction == "SHORT" else zone.low
            vrz_w_pct = (zone.width / broken_line * 100.0) if broken_line > 0 else 0.0
            fail_beyond_bo = (fail.high > bo.high) if pb.direction == "SHORT" else (fail.low < bo.low)
            prior_bars = [b for b in self._today_bars if b.timestamp < bo.timestamp]
            prior_out = sum(
                1 for b in prior_bars
                if (b.close > broken_line if pb.direction == "SHORT" else b.close < broken_line)
            )
            crosses = 0
            for i in range(1, len(prior_bars)):
                if (prior_bars[i - 1].close > broken_line) != (prior_bars[i].close > broken_line):
                    crosses += 1
            exc_pct = 0.0
            tdist = abs(planned_target - planned_entry)
            if prior_bars and tdist > 0:
                if pb.direction == "SHORT":
                    exc = max(0.0, max(b.high for b in prior_bars) - zone.high)
                else:
                    exc = max(0.0, zone.low - min(b.low for b in prior_bars))
                exc_pct = exc / tdist * 100.0
            diag = {
                "open_gap_pct": round(self._today_gap_pct * 100.0, 3),
                "open_gap_dir": self._today_gap_dir,
                "open_bar_range_pct": round(self._today_open_bar_range_pct * 100.0, 3),
                "open_bar_move_pct": round(self._today_open_bar_move_pct * 100.0, 3),
                "vrz_width_pct": round(vrz_w_pct, 3),
                "bars_inside_before_bo": pb.bars_inside,
                "fail_beyond_bo": fail_beyond_bo,
                "third_confirm_ok": False,
                "third_no_vrz_touch": False,
                "pre_entry_progress_pct": 0.0,
                "prior_bars_outside": prior_out,
                "line_crosses_today": crosses,
                "prior_excursion_tgt_pct": round(exc_pct, 1),
            }

        return BOFPureSignal(
            symbol=self.symbol,
            direction=pb.direction,
            zone=zone,
            breakout_bar_time=bo.timestamp,
            breakout_open=bo.open,
            breakout_high=bo.high,
            breakout_low=bo.low,
            breakout_close=bo.close,
            failure_bar_time=fail.timestamp,
            failure_open=fail.open,
            failure_high=fail.high,
            failure_low=fail.low,
            failure_close=fail.close,
            third_bar_time=None,
            bem_points=pb.bem_points,
            bem_pct=pb.bem_pct,
            bem_vrz_ratio=pb.bem_vrz_ratio,
            breakout_body_ratio=pb.bo_body_ratio,
            breakout_wick_ratio=pb.bo_wick_ratio,
            failure_body_ratio=fail_body_ratio,
            failure_wick_ratio=fail_wick_ratio,
            trend_state=self.vrz.get_trend_state(),
            planned_entry=planned_entry,
            planned_sl=planned_sl,
            planned_risk_per_share=risk,
            planned_target=planned_target,
            diagnostics=diag,
        )

    def _compute_target(self, direction: Direction, entry_price: float, risk: float) -> float | None:
        cfg = self.config
        if cfg.target_mode == "prev_pivot":
            return self.vrz.find_prev_pivot_target(direction, entry_price, cfg.min_target_pct)
        if cfg.target_mode in ("swing_5m_zigzag", "swing_5m_atr_fractal"):
            assert self.swings is not None
            return self.swings.find_target(direction, entry_price, cfg.min_target_pct)
        if cfg.target_mode == "fixed_pct" or (cfg.target_mode == "fixed_r" and cfg.target_pct is not None):
            pct = cfg.target_pct if cfg.target_pct is not None else 0.01
            return entry_price * (1.0 - pct) if direction == "SHORT" else entry_price * (1.0 + pct)
        return entry_price - cfg.reward_r_multiple * risk if direction == "SHORT" else entry_price + cfg.reward_r_multiple * risk

    def _emit_signal(self, signal: BOFPureSignal, fill_bar: Candle) -> None:
        # Mark one BOF consumed for this (VRZ zone, direction) pair (Sec. 14.6)
        key = (signal.zone.zone_id, signal.direction)
        self._bof_counts_by_zone_side[key] = self._bof_counts_by_zone_side.get(key, 0) + 1
        self.signals.append(signal)

        if self.config.execution_mode == "vrz_offset":
            self._pending_limit_signals.append(_PendingLimitOrder(signal=signal))
        elif self.config.entry_fill_mode == "failure_close":
            self._open_trade(signal, entry_time=fill_bar.timestamp, entry_price=fill_bar.close)
        else:
            # Realistic zero-lookahead fill at next 5m bar open
            self._pending_entry_signal = signal

    def _open_trade(
        self,
        signal: BOFPureSignal,
        entry_time: datetime,
        entry_price: float,
    ) -> None:
        cfg = self.config
        if (not cfg.allow_multiple_open_positions) and self.open_trades:
            return
        if entry_price < cfg.min_entry_price:
            return

        sl_price = signal.planned_sl
        if signal.direction == "SHORT":
            risk = sl_price - entry_price
        else:
            risk = entry_price - sl_price
        if risk <= 0:
            return

        if cfg.target_mode in ("prev_pivot", "swing_5m_zigzag", "swing_5m_atr_fractal"):
            target_price = signal.planned_target
            if signal.direction == "SHORT" and target_price >= entry_price:
                return
            if signal.direction == "LONG" and target_price <= entry_price:
                return
        else:
            target_price = self._compute_target(signal.direction, entry_price, risk)
            if target_price is None:
                return

        # Position Size = (Fixed Money Risk) / (Stop-Loss Distance) (Sec. 14.3)
        qty = floor(cfg.fixed_money_risk / risk)
        if cfg.max_capital is not None and entry_price > 0:
            max_qty = floor((cfg.max_capital * cfg.leverage) / entry_price)
            qty = min(qty, max_qty)
        if qty <= 0:
            return

        trade_diag: dict[str, object] | None = None
        if cfg.record_diagnostics and signal.diagnostics is not None:
            trade_diag = dict(signal.diagnostics)
            trade_diag["wait_bars"] = int((entry_time - signal.failure_bar_time).total_seconds() // 300)

        trade = BOFPureTrade(
            symbol=self.symbol,
            direction=signal.direction,
            zone_id=signal.zone.zone_id,
            vrz_low=signal.zone.low,
            vrz_high=signal.zone.high,
            breakout_bar_time=signal.breakout_bar_time,
            failure_bar_time=signal.failure_bar_time,
            entry_time=entry_time,
            entry_price=entry_price,
            sl_price=sl_price,
            target_price=target_price,
            risk_per_share=risk,
            quantity=qty,
            bem_points=signal.bem_points,
            bem_pct=signal.bem_pct,
            bem_vrz_ratio=signal.bem_vrz_ratio,
            breakout_body_ratio=signal.breakout_body_ratio,
            breakout_wick_ratio=signal.breakout_wick_ratio,
            failure_body_ratio=signal.failure_body_ratio,
            failure_wick_ratio=signal.failure_wick_ratio,
            trend_state=signal.trend_state,
            diagnostics=trade_diag,
        )
        self.open_trades.append(trade)
        self.trades.append(trade)

    def _check_exits(self, candle: Candle) -> None:
        if not self.open_trades:
            return
        remaining: list[BOFPureTrade] = []
        is_eod = candle.timestamp.time() >= self._eod_time

        for trade in self.open_trades:
            if trade.direction == "LONG":
                sl_hit = candle.low <= trade.sl_price
                tgt_hit = candle.high >= trade.target_price
            else:
                sl_hit = candle.high >= trade.sl_price
                tgt_hit = candle.low <= trade.target_price

            # Conservative SL-first ordering on same-bar conflict (Rule 12)
            if sl_hit and tgt_hit:
                trade.same_bar_conflict = True
                self._finalize_trade(trade, candle.timestamp, trade.sl_price, "SL")
            elif sl_hit:
                self._finalize_trade(trade, candle.timestamp, trade.sl_price, "SL")
            elif tgt_hit:
                self._finalize_trade(trade, candle.timestamp, trade.target_price, "TARGET")
            elif is_eod:
                self._finalize_trade(trade, candle.timestamp, candle.close, "EOD")
            else:
                remaining.append(trade)

        self.open_trades = remaining

    def _close_open_trades(self, exit_time: datetime, exit_price: float, reason: str) -> None:
        for trade in self.open_trades:
            self._finalize_trade(trade, exit_time, exit_price, reason)  # type: ignore[arg-type]
        self.open_trades.clear()

    @staticmethod
    def _finalize_trade(
        trade: BOFPureTrade,
        exit_time: datetime,
        exit_price: float,
        reason: str,
    ) -> None:
        trade.exit_time = exit_time
        trade.exit_price = exit_price
        trade.exit_reason = reason  # type: ignore[assignment]
        if trade.direction == "LONG":
            raw_move = exit_price - trade.entry_price
        else:
            raw_move = trade.entry_price - exit_price
        trade.pnl = raw_move * trade.quantity
        trade.r_multiple = raw_move / trade.risk_per_share if trade.risk_per_share > 0 else 0.0


def compute_bof_metrics(
    trades: Sequence[BOFPureTrade],
    *,
    total_breakouts: int = 0,
    total_bof_signals: int = 0,
    reward_r_multiple: float = 3.0,
) -> BOFPureMetrics:
    """Compute paper metrics including P(BOF) and Expectancy E = (W * RR) - (L * 1)."""
    closed = [t for t in trades if t.exit_reason != "OPEN"]
    n = len(closed)
    wins = sum(1 for t in closed if t.pnl > 0)
    losses = sum(1 for t in closed if t.pnl <= 0)
    eod_exits = sum(1 for t in closed if t.exit_reason == "EOD")

    win_rate = wins / n if n > 0 else 0.0
    loss_rate = losses / n if n > 0 else 0.0

    win_rs = [t.r_multiple for t in closed if t.pnl > 0]
    loss_rs = [t.r_multiple for t in closed if t.pnl <= 0]
    avg_win_r = sum(win_rs) / len(win_rs) if win_rs else 0.0
    avg_loss_r = sum(loss_rs) / len(loss_rs) if loss_rs else 0.0

    expectancy_r = (win_rate * reward_r_multiple) - (loss_rate * 1.0)
    realized_expectancy_r = sum(t.r_multiple for t in closed) / n if n > 0 else 0.0

    gross_profit = sum(t.pnl for t in closed if t.pnl > 0)
    gross_loss = abs(sum(t.pnl for t in closed if t.pnl < 0))
    total_pnl = sum(t.pnl for t in closed)
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (float("inf") if gross_profit > 0 else 0.0)
    p_bof = (total_bof_signals / total_breakouts) if total_breakouts > 0 else 0.0

    return BOFPureMetrics(
        total_breakouts=total_breakouts,
        total_bof_signals=total_bof_signals,
        p_bof=p_bof,
        total_trades=n,
        wins=wins,
        losses=losses,
        eod_exits=eod_exits,
        win_rate=win_rate,
        loss_rate=loss_rate,
        avg_win_r=avg_win_r,
        avg_loss_r=avg_loss_r,
        expectancy_r=expectancy_r,
        realized_expectancy_r=realized_expectancy_r,
        total_pnl=total_pnl,
        gross_profit=gross_profit,
        gross_loss=gross_loss,
        profit_factor=profit_factor,
    )
