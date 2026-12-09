"""Live-ready & backtest-faithful Rules For Trading Execution engine."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal

from htf_sr.models import Candle
from ttf_reversal.models import ReversalSignal

from .models import ExecutionConfig, TradeOutcome, TradePlan, TradeRecord


def compute_trade_plan(
    symbol: str,
    signal: ReversalSignal,
    config: ExecutionConfig | None = None,
) -> tuple[TradePlan | None, str | None]:
    """Compute Entry, SL, Target, and Risk-based Qty from a confirmed ReversalSignal.

    Returns (TradePlan, None) if valid, or (None, invalid_reason) otherwise.
    """
    cfg = config or ExecutionConfig()
    htf_p = signal.level.price
    direction: Literal["SHORT", "LONG"] = "SHORT" if signal.level.kind == "highest" else "LONG"

    if cfg.entry_mode == "failure_close":
        if signal.reversed_candle_close <= 0.0:
            return None, "missing_reversed_candle_close"
        entry = signal.reversed_candle_close
    else:
        entry = htf_p * (1.0 - cfg.entry_offset_pct) if direction == "SHORT" else htf_p * (1.0 + cfg.entry_offset_pct)

    if cfg.sl_mode == "sequence_extreme":
        if direction == "SHORT":
            extreme_hi = (
                max(signal.reversed_candle_high, signal.breakout_candle_high)
                if signal.breakout_candle_high > 0.0
                else signal.reversed_candle_high
            )
            sl = extreme_hi * (1.0 + cfg.sl_buffer_pct)
        else:
            extreme_lo = (
                min(signal.reversed_candle_low, signal.breakout_candle_low)
                if signal.breakout_candle_low > 0.0
                else signal.reversed_candle_low
            )
            sl = extreme_lo * (1.0 - cfg.sl_buffer_pct)
    else:
        sl = (
            signal.reversed_candle_high * (1.0 + cfg.sl_offset_pct)
            if direction == "SHORT"
            else signal.reversed_candle_low * (1.0 - cfg.sl_offset_pct)
        )

    risk_per_share = (sl - entry) if direction == "SHORT" else (entry - sl)
    if risk_per_share <= 0.0:
        return None, f"non_positive_risk(entry={entry:.2f},sl={sl:.2f})"
    if cfg.min_sl_pct > 0.0 and (risk_per_share / entry) < cfg.min_sl_pct:
        return None, f"sl_below_min_pct({risk_per_share / entry:.5f})"

    if cfg.target_mode == "fixed_3r":
        tgt = (
            entry - cfg.reward_r_multiple * risk_per_share
            if direction == "SHORT"
            else entry + cfg.reward_r_multiple * risk_per_share
        )
        if tgt <= 0.0:
            return None, f"non_positive_target(tgt={tgt:.2f})"
    else:
        if signal.target_price is None:
            return None, "missing_step3_target"
        tgt = signal.target_price

    if direction == "SHORT":
        if not (tgt < entry < sl):
            return None, f"invalid_short_geometry(tgt={tgt:.2f},entry={entry:.2f},sl={sl:.2f})"
    else:
        if not (sl < entry < tgt):
            return None, f"invalid_long_geometry(sl={sl:.2f},entry={entry:.2f},tgt={tgt:.2f})"

    planned_qty = 0
    if cfg.fixed_risk_per_trade > 0.0 and risk_per_share > 0.0:
        planned_qty = int(cfg.fixed_risk_per_trade // risk_per_share)
        if cfg.max_notional_cap > 0.0 and entry > 0.0:
            planned_qty = min(planned_qty, int(cfg.max_notional_cap // entry))

    return (
        TradePlan(
            symbol=symbol,
            direction=direction,
            scenario=signal.scenario,
            htf_price=htf_p,
            touch_time=signal.touch_time,
            reversal_time=signal.reversal_time,
            entry_price=entry,
            sl_price=sl,
            target_price=tgt,
            entry_mode=cfg.entry_mode,
            target_mode=cfg.target_mode,
            risk_per_share=risk_per_share,
            planned_qty=planned_qty,
            bem_pct=signal.bem_pct,
            fractal_depth=signal.level.fractal_depth,
            market_regime=signal.market_regime,
        ),
        None,
    )


class IntradayTradeExecutor:
    """State machine for a single intraday TradePlan starting on the candle after reversal."""

    def __init__(self, plan: TradePlan, config: ExecutionConfig | None = None) -> None:
        self.plan = plan
        self.config = config or ExecutionConfig()
        self.status: Literal["PENDING_ENTRY", "OPEN", "CLOSED"] = "PENDING_ENTRY"
        self.order_placed_time: datetime | None = None
        self.entry_time: datetime | None = None
        self.record: TradeRecord | None = None
        self._last_candle: Candle | None = None
        self._pending_candles: int = 0
        self._reached_stagnation_target: bool = False
        self._active_entry = plan.entry_price
        self._active_sl = plan.sl_price
        self._active_target = plan.target_price
        self._active_r = abs(plan.sl_price - plan.entry_price)
        self._active_qty = plan.planned_qty
        self._update_stagnation_level()

    def _update_stagnation_level(self) -> None:
        if self.plan.direction == "SHORT":
            self._stagnation_level = self._active_entry - self.config.stagnation_target_pct * (
                self._active_entry - self._active_target
            )
        else:
            self._stagnation_level = self._active_entry + self.config.stagnation_target_pct * (
                self._active_target - self._active_entry
            )

    def _finish(
        self,
        outcome: TradeOutcome,
        exit_time: datetime | None,
        exit_price: float | None,
        note: str = "",
    ) -> TradeRecord:
        self.status = "CLOSED"
        if outcome in (TradeOutcome.UNFILLED, TradeOutcome.INVALID) or exit_price is None:
            pnl_pts = 0.0
            pnl_pct = 0.0
            r_mult = 0.0
        elif self.plan.direction == "SHORT":
            pnl_pts = self._active_entry - exit_price
            pnl_pct = (pnl_pts / self._active_entry) * 100.0 if self._active_entry > 0.0 else 0.0
            r_mult = (pnl_pts / self._active_r) if self._active_r > 0.0 else 0.0
        else:
            pnl_pts = exit_price - self._active_entry
            pnl_pct = (pnl_pts / self._active_entry) * 100.0 if self._active_entry > 0.0 else 0.0
            r_mult = (pnl_pts / self._active_r) if self._active_r > 0.0 else 0.0

        is_filled = outcome not in (TradeOutcome.UNFILLED, TradeOutcome.INVALID) and exit_price is not None
        rec = TradeRecord(
            plan=self.plan,
            outcome=outcome,
            order_placed_time=self.order_placed_time,
            entry_time=self.entry_time,
            exit_time=exit_time,
            exit_price=exit_price,
            pnl_points=pnl_pts,
            pnl_pct=pnl_pct,
            note=note,
            actual_entry_price=self._active_entry if is_filled else None,
            actual_sl_price=self._active_sl if is_filled else None,
            actual_target_price=self._active_target if is_filled else None,
            actual_risk_per_share=self._active_r if is_filled else 0.0,
            actual_qty=self._active_qty if is_filled else 0,
            r_multiple=r_mult,
        )
        self.record = rec
        return rec

    def _eval_open_bar(self, candle: Candle, on_entry_bar: bool = False) -> TradeRecord | None:
        p = self.plan
        if p.direction == "SHORT":
            hit_sl = candle.high >= self._active_sl
            hit_tgt = candle.low <= self._active_target
        else:
            hit_sl = candle.low <= self._active_sl
            hit_tgt = candle.high >= self._active_target

        if hit_sl:
            if hit_tgt:
                note = "same_bar_target_and_sl"
            else:
                note = "stop_loss_hit_entry_bar" if on_entry_bar else "stop_loss_hit"
            return self._finish(
                TradeOutcome.LOSS,
                exit_time=candle.timestamp,
                exit_price=self._active_sl,
                note=note,
            )
        if hit_tgt:
            return self._finish(
                TradeOutcome.WIN,
                exit_time=candle.timestamp,
                exit_price=self._active_target,
                note="target_hit_entry_bar" if on_entry_bar else "target_hit",
            )
        if self.config.stagnation_minutes > 0 and self.entry_time is not None:
            if p.direction == "SHORT":
                if candle.low <= self._stagnation_level:
                    self._reached_stagnation_target = True
            else:
                if candle.high >= self._stagnation_level:
                    self._reached_stagnation_target = True
            if (
                not self._reached_stagnation_target
                and (candle.timestamp - self.entry_time) >= timedelta(minutes=self.config.stagnation_minutes)
            ):
                return self._finish(
                    TradeOutcome.EOD_EXIT,
                    exit_time=candle.timestamp,
                    exit_price=candle.close,
                    note="stagnation_exit",
                )
        return None

    def on_candle(self, candle: Candle) -> TradeRecord | None:
        """Process one 5m candle strictly AFTER `plan.reversal_time`."""
        if self.status == "CLOSED":
            return self.record
        if candle.timestamp <= self.plan.reversal_time:
            raise ValueError(
                f"Order placement must start strictly after reversal candle {self.plan.reversal_time}, got {candle.timestamp}"
            )

        self._last_candle = candle
        if self.order_placed_time is None:
            self.order_placed_time = candle.timestamp

        p = self.plan
        if self.status == "PENDING_ENTRY":
            self._pending_candles += 1
            if self.config.entry_mode == "failure_close" or p.entry_mode == "failure_close":
                fill_px = candle.open
                sl_breached_at_open = (
                    (fill_px >= self._active_sl)
                    if p.direction == "SHORT"
                    else (fill_px <= self._active_sl)
                )
                if sl_breached_at_open:
                    return self._finish(
                        TradeOutcome.INVALID,
                        exit_time=candle.timestamp,
                        exit_price=None,
                        note="gap_past_sl_at_open",
                    )

                if self.config.recalc_r_at_fill:
                    self._active_entry = fill_px
                    self._active_r = abs(self._active_sl - fill_px)
                    if self.config.min_sl_pct > 0.0 and fill_px > 0.0 and (self._active_r / fill_px) < self.config.min_sl_pct:
                        return self._finish(
                            TradeOutcome.INVALID,
                            exit_time=candle.timestamp,
                            exit_price=None,
                            note="sl_below_min_pct_at_open",
                        )
                    if p.target_mode == "fixed_3r" or self.config.target_mode == "fixed_3r":
                        self._active_target = (
                            fill_px - self.config.reward_r_multiple * self._active_r
                            if p.direction == "SHORT"
                            else fill_px + self.config.reward_r_multiple * self._active_r
                        )
                        if self._active_target <= 0.0:
                            return self._finish(
                                TradeOutcome.INVALID,
                                exit_time=candle.timestamp,
                                exit_price=None,
                                note="non_positive_target_at_open",
                            )
                    else:
                        tgt_ok = (
                            (self._active_target < fill_px < self._active_sl)
                            if p.direction == "SHORT"
                            else (self._active_sl < fill_px < self._active_target)
                        )
                        if not tgt_ok:
                            return self._finish(
                                TradeOutcome.INVALID,
                                exit_time=candle.timestamp,
                                exit_price=None,
                                note="gap_past_target_at_open",
                            )

                    if self.config.fixed_risk_per_trade > 0.0 and self._active_r > 0.0:
                        q = int(self.config.fixed_risk_per_trade // self._active_r)
                        if self.config.max_notional_cap > 0.0 and fill_px > 0.0:
                            q = min(q, int(self.config.max_notional_cap // fill_px))
                        self._active_qty = q
                    self._update_stagnation_level()

                self.entry_time = candle.timestamp
                self.status = "OPEN"
                return self._eval_open_bar(candle, on_entry_bar=True)

            touched_entry = candle.low <= self._active_entry <= candle.high
            if not touched_entry:
                if (
                    self.config.max_entry_candles > 0
                    and self._pending_candles >= self.config.max_entry_candles
                ):
                    return self._finish(
                        TradeOutcome.UNFILLED,
                        exit_time=candle.timestamp,
                        exit_price=None,
                        note="entry_timeout_candles",
                    )
                return None

            self.entry_time = candle.timestamp
            # Backtest rule: if the same 5m candle touches both Entry and SL, count as LOSS.
            hit_sl_same_bar = (
                (candle.high >= self._active_sl)
                if p.direction == "SHORT"
                else (candle.low <= self._active_sl)
            )
            if hit_sl_same_bar:
                return self._finish(
                    TradeOutcome.LOSS,
                    exit_time=candle.timestamp,
                    exit_price=self._active_sl,
                    note="same_bar_entry_and_sl",
                )

            self.status = "OPEN"
            return None

        # self.status == "OPEN"
        return self._eval_open_bar(candle, on_entry_bar=False)

    def close_eod(self, eod_candle: Candle | None = None) -> TradeRecord:
        """Finalize any remaining pending order or open position at end of trade day."""
        if self.status == "CLOSED" and self.record is not None:
            return self.record
        ref = eod_candle or self._last_candle
        if self.status == "PENDING_ENTRY":
            return self._finish(
                TradeOutcome.UNFILLED,
                exit_time=ref.timestamp if ref else None,
                exit_price=None,
                note="entry_not_filled_eod",
            )
        if ref is None:
            return self._finish(TradeOutcome.UNFILLED, exit_time=None, exit_price=None, note="no_candles")
        return self._finish(
            TradeOutcome.EOD_EXIT,
            exit_time=ref.timestamp,
            exit_price=ref.close,
            note="squared_off_eod",
        )
