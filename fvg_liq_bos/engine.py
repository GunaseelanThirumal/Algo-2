"""Causal 5m/15m FVG + Liquidity + Break of Structure (BOS) backtest engine."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from htf_sr.models import Candle

from fvg_liq_bos.models import FvgLiqBosConfig, FvgLiqBosTrade, FvgZone


def _bucket_start_15m(ts: datetime) -> datetime:
    """Map an IST 5m candle timestamp to its 15m bucket start (09:15, 09:30, ...)."""
    minute_bucket = (ts.minute // 15) * 15
    return ts.replace(minute=minute_bucket, second=0, microsecond=0)


class _BarAggregator:
    """Incrementally aggregates 5m candles into 15m (or passthrough 5m) bars without lookahead."""

    def __init__(self, tf: Literal["5m", "15m"]) -> None:
        self.tf = tf
        self._cur_bucket: datetime | None = None
        self._cur_open: float = 0.0
        self._cur_high: float = 0.0
        self._cur_low: float = 0.0
        self._cur_close: float = 0.0
        self._cur_vol: float = 0.0

    def push(self, c: Candle, next_c: Candle | None) -> Candle | None:
        """Feed one 5m candle; returns a completed bar when the bucket closes."""
        if self.tf == "5m":
            return c

        b = _bucket_start_15m(c.timestamp)
        if self._cur_bucket is None or b != self._cur_bucket:
            self._cur_bucket = b
            self._cur_open = c.open
            self._cur_high = c.high
            self._cur_low = c.low
            self._cur_close = c.close
            self._cur_vol = c.volume
        else:
            if c.high > self._cur_high:
                self._cur_high = c.high
            if c.low < self._cur_low:
                self._cur_low = c.low
            self._cur_close = c.close
            self._cur_vol += c.volume

        # Bucket closes if next_c is None, next_c is on a different day, or next_c is in a new bucket
        is_closing = (
            next_c is None
            or next_c.timestamp.date() != c.timestamp.date()
            or _bucket_start_15m(next_c.timestamp) != b
        )
        if not is_closing:
            return None

        completed = Candle(
            timestamp=c.timestamp,  # close-time alignment for zero lookahead
            open=self._cur_open,
            high=self._cur_high,
            low=self._cur_low,
            close=self._cur_close,
            volume=self._cur_vol,
        )
        self._cur_bucket = None
        return completed


class FvgLiqBosEngine:
    """Causal intraday FVG + Liquidity + BOS engine."""

    def __init__(self, symbol: str, config: FvgLiqBosConfig | None = None) -> None:
        self.symbol = symbol
        self.cfg = config or FvgLiqBosConfig()
        self.total_fvgs: int = 0
        self.total_bos_armed: int = 0
        self.total_signals: int = 0

    def _is_causal_pivot_low(self, bars: list[Candle], idx: int) -> bool:
        left = self.cfg.liq_pivot_left
        right = self.cfg.liq_pivot_right
        if idx - left < 0 or idx + right >= len(bars):
            return False
        low = bars[idx].low
        for j in range(idx - left, idx + right + 1):
            if j != idx and bars[j].low <= low:
                return False
        return True

    def _is_causal_pivot_high(self, bars: list[Candle], idx: int) -> bool:
        left = self.cfg.liq_pivot_left
        right = self.cfg.liq_pivot_right
        if idx - left < 0 or idx + right >= len(bars):
            return False
        high = bars[idx].high
        for j in range(idx - left, idx + right + 1):
            if j != idx and bars[j].high >= high:
                return False
        return True

    def _update_zones_on_fvg_bar(self, fvg_bars: list[Candle], active_zones: list[FvgZone]) -> None:
        """Update existing zones for LIQ/BOS and detect newly completed 3-candle FVGs."""
        bar_idx = len(fvg_bars) - 1
        bar = fvg_bars[bar_idx]
        bar_date = bar.timestamp.date().isoformat()

        # 1. Advance existing zones
        kept: list[FvgZone] = []
        pivot_check_idx = bar_idx - self.cfg.liq_pivot_right
        has_pivot_low = self._is_causal_pivot_low(fvg_bars, pivot_check_idx)
        has_pivot_high = self._is_causal_pivot_high(fvg_bars, pivot_check_idx)

        for z in active_zones:
            if z.invalidated or z.triggered:
                continue
            if not self.cfg.allow_overnight_fvg and z.created_date_str != bar_date:
                continue
            if bar_idx - z.created_bar_idx > self.cfg.max_fvg_age_bars:
                continue

            if z.side == "LONG":
                if bar.close < z.low:
                    z.invalidated = True
                    continue
                if not z.liq_formed:
                    if bar.high > z.pre_liq_extreme:
                        z.pre_liq_extreme = bar.high
                    if has_pivot_low and pivot_check_idx > z.created_bar_idx:
                        piv = fvg_bars[pivot_check_idx]
                        if piv.low > z.high:
                            z.liq_formed = True
                            z.liq_level = piv.low
                            z.bos_level = z.pre_liq_extreme
                elif not z.bos_confirmed:
                    if bar.close > z.bos_level:
                        z.bos_confirmed = True
                        z.bos_time = bar.timestamp
                        self.total_bos_armed += 1
            else:
                if bar.close > z.high:
                    z.invalidated = True
                    continue
                if not z.liq_formed:
                    if bar.low < z.pre_liq_extreme:
                        z.pre_liq_extreme = bar.low
                    if has_pivot_high and pivot_check_idx > z.created_bar_idx:
                        piv = fvg_bars[pivot_check_idx]
                        if piv.high < z.low:
                            z.liq_formed = True
                            z.liq_level = piv.high
                            z.bos_level = z.pre_liq_extreme
                elif not z.bos_confirmed:
                    if bar.close < z.bos_level:
                        z.bos_confirmed = True
                        z.bos_time = bar.timestamp
                        self.total_bos_armed += 1

            kept.append(z)
        active_zones[:] = kept

        # 2. Detect new 3-candle FVG ending at bar_idx
        if bar_idx < 2:
            return
        c0, c1, c2 = fvg_bars[bar_idx - 2], fvg_bars[bar_idx - 1], fvg_bars[bar_idx]
        if not self.cfg.allow_overnight_fvg and c0.timestamp.date() != c2.timestamp.date():
            return

        mid = c1.close
        if mid <= 0:
            return

        allow_long = self.cfg.direction in ("both", "long")
        allow_short = self.cfg.direction in ("both", "short")

        # Bullish FVG: c2.low > c0.high
        if allow_long and c2.low > c0.high:
            gap_pct = (c2.low - c0.high) / mid
            body_pct = (c1.close - c1.open) / mid
            if gap_pct >= self.cfg.min_fvg_pct and body_pct >= self.cfg.min_impulse_body_pct:
                self.total_fvgs += 1
                zone = FvgZone(
                    side="LONG",
                    low=c0.high,
                    high=c2.low,
                    created_bar_idx=bar_idx,
                    created_time=c2.timestamp,
                    created_date_str=bar_date,
                    pre_liq_extreme=max(c1.high, c2.high),
                    bos_confirmed=not self.cfg.require_liq_and_bos,
                    bos_time=c2.timestamp if not self.cfg.require_liq_and_bos else None,
                )
                active_zones.append(zone)

        # Bearish FVG: c2.high < c0.low
        elif allow_short and c2.high < c0.low:
            gap_pct = (c0.low - c2.high) / mid
            body_pct = (c1.open - c1.close) / mid
            if gap_pct >= self.cfg.min_fvg_pct and body_pct >= self.cfg.min_impulse_body_pct:
                self.total_fvgs += 1
                zone = FvgZone(
                    side="SHORT",
                    low=c2.high,
                    high=c0.low,
                    created_bar_idx=bar_idx,
                    created_time=c2.timestamp,
                    created_date_str=bar_date,
                    pre_liq_extreme=min(c1.low, c2.low),
                    bos_confirmed=not self.cfg.require_liq_and_bos,
                    bos_time=c2.timestamp if not self.cfg.require_liq_and_bos else None,
                )
                active_zones.append(zone)

    def _check_confirm_bar(
        self,
        confirm_bar: Candle,
        active_zones: list[FvgZone],
    ) -> FvgZone | None:
        """Check if any armed FVG is tapped and produces a confirming candle close."""
        c_date = confirm_bar.timestamp.date().isoformat()
        for z in active_zones:
            if z.invalidated or z.triggered:
                continue
            if not z.bos_confirmed:
                continue
            if not self.cfg.allow_overnight_fvg and z.created_date_str != c_date:
                continue
            # Must be strictly after BOS confirmation (or FVG creation if BOS disabled)
            arm_time = z.bos_time or z.created_time
            if confirm_bar.timestamp <= arm_time:
                continue

            if z.side == "LONG":
                if confirm_bar.close < z.low:
                    z.invalidated = True
                    continue
                if confirm_bar.low <= z.high:
                    z.retested = True
                    if z.retest_time is None:
                        z.retest_time = confirm_bar.timestamp
                if z.retested and confirm_bar.close > confirm_bar.open and confirm_bar.close >= z.low:
                    z.triggered = True
                    return z
            else:
                if confirm_bar.close > z.high:
                    z.invalidated = True
                    continue
                if confirm_bar.high >= z.low:
                    z.retested = True
                    if z.retest_time is None:
                        z.retest_time = confirm_bar.timestamp
                if z.retested and confirm_bar.close < confirm_bar.open and confirm_bar.close <= z.high:
                    z.triggered = True
                    return z
        return None

    def run(
        self,
        candles: list[Candle],
        eval_start_date: date | None = None,
    ) -> list[FvgLiqBosTrade]:
        """Run causal backtest over 5m IST candles."""
        trades: list[FvgLiqBosTrade] = []
        if len(candles) < 5:
            return trades

        fvg_agg = _BarAggregator(self.cfg.fvg_tf)
        confirm_agg = _BarAggregator(self.cfg.confirm_tf)
        fvg_bars: list[Candle] = []
        active_zones: list[FvgZone] = []

        pending_signal: tuple[FvgZone, Candle] | None = None
        open_pos: dict | None = None

        n = len(candles)
        for i, bar in enumerate(candles):
            next_bar = candles[i + 1] if i + 1 < n else None
            bar_hhmm = bar.timestamp.strftime("%H:%M")
            bar_date = bar.timestamp.date()

            # 1. Execute pending signal at this 5m bar's open (zero-lookahead next-bar fill)
            if pending_signal is not None:
                sig_zone, sig_confirm_bar = pending_signal
                pending_signal = None
                if (
                    open_pos is None
                    and bar_date == sig_confirm_bar.timestamp.date()
                    and bar_hhmm < self.cfg.eod_time
                    and bar.open >= self.cfg.min_entry_price
                ):
                    entry_price = bar.open
                    if sig_zone.side == "LONG":
                        sl_price = sig_zone.low * (1.0 - self.cfg.sl_buffer_pct)
                        risk = entry_price - sl_price
                    else:
                        sl_price = sig_zone.high * (1.0 + self.cfg.sl_buffer_pct)
                        risk = sl_price - entry_price

                    sl_pct = risk / entry_price if entry_price > 0 else 0.0
                    if self.cfg.min_sl_pct <= sl_pct <= self.cfg.max_sl_pct and risk > 0:
                        if sig_zone.side == "LONG":
                            target_price = entry_price + risk * self.cfg.target_rr
                            be_price = entry_price + risk * self.cfg.be_trigger_rr
                        else:
                            target_price = entry_price - risk * self.cfg.target_rr
                            be_price = entry_price - risk * self.cfg.be_trigger_rr

                        open_pos = {
                            "zone": sig_zone,
                            "confirm_time": sig_confirm_bar.timestamp,
                            "entry_time": bar.timestamp,
                            "entry_price": entry_price,
                            "initial_sl": sl_price,
                            "active_sl": sl_price,
                            "target_price": target_price,
                            "be_price": be_price,
                            "risk": risk,
                            "sl_pct": sl_pct,
                            "be_triggered": False,
                        }

            # 2. Manage open position on this 5m bar (conservative SL-first same-bar ordering)
            if open_pos is not None:
                pos_zone: FvgZone = open_pos["zone"]
                exit_reason: Literal["TARGET", "SL", "BE", "EOD"] | None = None
                exit_price: float = 0.0

                # EOD square-off or overnight gap guard
                if bar_date != open_pos["entry_time"].date() or bar_hhmm >= self.cfg.eod_time:
                    exit_reason = "EOD"
                    exit_price = bar.open
                else:
                    if pos_zone.side == "LONG":
                        # Check SL/BE first
                        if bar.low <= open_pos["active_sl"]:
                            exit_price = open_pos["active_sl"]
                            exit_reason = "BE" if open_pos["be_triggered"] else "SL"
                        else:
                            if self.cfg.be_trigger_rr > 0 and not open_pos["be_triggered"]:
                                if bar.high >= open_pos["be_price"]:
                                    open_pos["be_triggered"] = True
                                    open_pos["active_sl"] = open_pos["entry_price"]
                            if bar.high >= open_pos["target_price"]:
                                exit_price = open_pos["target_price"]
                                exit_reason = "TARGET"
                    else:
                        if bar.high >= open_pos["active_sl"]:
                            exit_price = open_pos["active_sl"]
                            exit_reason = "BE" if open_pos["be_triggered"] else "SL"
                        else:
                            if self.cfg.be_trigger_rr > 0 and not open_pos["be_triggered"]:
                                if bar.low <= open_pos["be_price"]:
                                    open_pos["be_triggered"] = True
                                    open_pos["active_sl"] = open_pos["entry_price"]
                            if bar.low <= open_pos["target_price"]:
                                exit_price = open_pos["target_price"]
                                exit_reason = "TARGET"

                if exit_reason is not None:
                    entry_p = open_pos["entry_price"]
                    risk = open_pos["risk"]
                    if pos_zone.side == "LONG":
                        pnl_pct = (exit_price - entry_p) / entry_p * 100.0
                        r_mult = (exit_price - entry_p) / risk
                    else:
                        pnl_pct = (entry_p - exit_price) / entry_p * 100.0
                        r_mult = (entry_p - exit_price) / risk

                    if eval_start_date is None or open_pos["entry_time"].date() >= eval_start_date:
                        trades.append(
                            FvgLiqBosTrade(
                                symbol=self.symbol,
                                side=pos_zone.side,
                                fvg_time=pos_zone.created_time,
                                bos_time=pos_zone.bos_time,
                                confirm_time=open_pos["confirm_time"],
                                entry_time=open_pos["entry_time"],
                                exit_time=bar.timestamp,
                                fvg_low=pos_zone.low,
                                fvg_high=pos_zone.high,
                                liq_level=pos_zone.liq_level,
                                bos_level=pos_zone.bos_level,
                                entry_price=entry_p,
                                initial_sl=open_pos["initial_sl"],
                                target_price=open_pos["target_price"],
                                exit_price=exit_price,
                                sl_pct=open_pos["sl_pct"] * 100.0,
                                be_triggered=open_pos["be_triggered"],
                                exit_reason=exit_reason,
                                pnl_pct=pnl_pct,
                                r_multiple=r_mult,
                            )
                        )
                    open_pos = None

            # 3. Advance FVG/LIQ/BOS state on fvg_tf bar completion
            completed_fvg_bar = fvg_agg.push(bar, next_bar)
            if completed_fvg_bar is not None:
                fvg_bars.append(completed_fvg_bar)
                self._update_zones_on_fvg_bar(fvg_bars, active_zones)

            # 4. Check confirmation on confirm_tf bar completion (only if flat and before cutoff)
            completed_confirm_bar = confirm_agg.push(bar, next_bar)
            if completed_confirm_bar is not None and open_pos is None and pending_signal is None:
                if bar_hhmm <= self.cfg.no_new_entry_after:
                    if eval_start_date is None or bar_date >= eval_start_date:
                        hit_zone = self._check_confirm_bar(completed_confirm_bar, active_zones)
                        if hit_zone is not None:
                            self.total_signals += 1
                            pending_signal = (hit_zone, completed_confirm_bar)

        return trades


def compute_fvg_metrics(trades: list[FvgLiqBosTrade]) -> dict[str, float | int]:
    """Compute summary performance metrics for a list of FvgLiqBosTrade."""
    total = len(trades)
    if total == 0:
        return {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "be": 0,
            "eod": 0,
            "win_rate_pct": 0.0,
            "sum_pnl_pct": 0.0,
            "avg_pnl_pct": 0.0,
            "sum_r": 0.0,
            "avg_r": 0.0,
            "profit_factor": 0.0,
        }

    wins = sum(1 for t in trades if t.exit_reason == "TARGET")
    losses = sum(1 for t in trades if t.exit_reason == "SL")
    be = sum(1 for t in trades if t.exit_reason == "BE")
    eod = sum(1 for t in trades if t.exit_reason == "EOD")
    sum_pnl = sum(t.pnl_pct for t in trades)
    sum_r = sum(t.r_multiple for t in trades)
    gross_win = sum(t.pnl_pct for t in trades if t.pnl_pct > 0)
    gross_loss = abs(sum(t.pnl_pct for t in trades if t.pnl_pct < 0))
    pf = gross_win / gross_loss if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)

    return {
        "trades": total,
        "wins": wins,
        "losses": losses,
        "be": be,
        "eod": eod,
        "win_rate_pct": (wins / total) * 100.0,
        "sum_pnl_pct": sum_pnl,
        "avg_pnl_pct": sum_pnl / total,
        "sum_r": sum_r,
        "avg_r": sum_r / total,
        "profit_factor": pf,
    }
