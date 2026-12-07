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
    """Compute Entry, SL, and Target from a confirmed ReversalSignal.

    Returns (TradePlan, None) if valid, or (None, invalid_reason) otherwise.
    """
    cfg = config or ExecutionConfig()
    if signal.target_price is None:
        return None, "missing_step3_target"

    htf_p = signal.level.price
    tgt = signal.target_price

    if signal.level.kind == "highest":
        direction: Literal["SHORT", "LONG"] = "SHORT"
        entry = htf_p * (1.0 - cfg.entry_offset_pct)
        sl = signal.reversed_candle_high * (1.0 + cfg.sl_offset_pct)
        if not (tgt < entry < sl):
            return None, f"invalid_short_geometry(tgt={tgt:.2f},entry={entry:.2f},sl={sl:.2f})"
    else:
        direction = "LONG"
        entry = htf_p * (1.0 + cfg.entry_offset_pct)
        sl = signal.reversed_candle_low * (1.0 - cfg.sl_offset_pct)
        if not (sl < entry < tgt):
            return None, f"invalid_long_geometry(sl={sl:.2f},entry={entry:.2f},tgt={tgt:.2f})"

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
        if plan.direction == "SHORT":
            self._stagnation_level = plan.entry_price - self.config.stagnation_target_pct * (
                plan.entry_price - plan.target_price
            )
        else:
            self._stagnation_level = plan.entry_price + self.config.stagnation_target_pct * (
                plan.target_price - plan.entry_price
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
        elif self.plan.direction == "SHORT":
            pnl_pts = self.plan.entry_price - exit_price
            pnl_pct = (pnl_pts / self.plan.entry_price) * 100.0
        else:
            pnl_pts = exit_price - self.plan.entry_price
            pnl_pct = (pnl_pts / self.plan.entry_price) * 100.0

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
        )
        self.record = rec
        return rec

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
            touched_entry = candle.low <= p.entry_price <= candle.high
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
                (candle.high >= p.sl_price)
                if p.direction == "SHORT"
                else (candle.low <= p.sl_price)
            )
            if hit_sl_same_bar:
                return self._finish(
                    TradeOutcome.LOSS,
                    exit_time=candle.timestamp,
                    exit_price=p.sl_price,
                    note="same_bar_entry_and_sl",
                )

            self.status = "OPEN"
            return None

        # self.status == "OPEN"
        if p.direction == "SHORT":
            hit_sl = candle.high >= p.sl_price
            hit_tgt = candle.low <= p.target_price
        else:
            hit_sl = candle.low <= p.sl_price
            hit_tgt = candle.high >= p.target_price

        if hit_sl:
            note = "same_bar_target_and_sl" if hit_tgt else "stop_loss_hit"
            return self._finish(
                TradeOutcome.LOSS,
                exit_time=candle.timestamp,
                exit_price=p.sl_price,
                note=note,
            )
        if hit_tgt:
            return self._finish(
                TradeOutcome.WIN,
                exit_time=candle.timestamp,
                exit_price=p.target_price,
                note="target_hit",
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
