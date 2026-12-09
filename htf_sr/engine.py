"""Core HTF Support/Resistance Engine implementing 'Rules For Analysis HTF'."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Iterable, Literal

from .models import Candle, HTFLevel, HTFSRConfig, MarketRegime, SRState, UncrossedMode
from .resampler import CausalHTFResampler, HTFBar


class HTFSREngine:
    """Live-ready, zero-lookahead HTF Support/Resistance engine.

    Ingests 5-minute candles one by one via `update(candle)` (for live trading
    or causal backtest replay) and computes active Highest (Resistance) and
    Lowest (Support) lines strictly from completed HTF bars available up to
    the current candle's close.
    """

    def __init__(self, config: HTFSRConfig | None = None) -> None:
        self.config = config or HTFSRConfig()
        self.resampler = CausalHTFResampler(
            session_start_hour=self.config.session_start_hour,
            session_start_minute=self.config.session_start_minute,
            include_partial_eod_bar=self.config.include_partial_eod_bar,
            exclude_evening_sessions=self.config.exclude_evening_sessions,
            max_session_open_delay_minutes=self.config.max_session_open_delay_minutes,
        )
        self._last_state: SRState | None = None
        self._last_cache_key: tuple[int, int, int] | None = None

    @property
    def last_state(self) -> SRState | None:
        return self._last_state

    def update(self, candle_5m: Candle) -> SRState:
        """Process one newly closed 5m candle and return the active S&R state."""
        self.resampler.update(candle_5m)
        as_of = candle_5m.timestamp + timedelta(minutes=5)
        cache_key = (
            len(self.resampler.bars_30m),
            len(self.resampler.bars_2h),
            len(self.resampler.trading_days),
        )
        if (
            self.config.uncrossed_mode == UncrossedMode.PIVOTS_ONLY
            and self._last_state is not None
            and self._last_cache_key == cache_key
            and all(
                lv.confirmed_at <= as_of
                for lv in (
                    self._last_state.highest_levels + self._last_state.lowest_levels
                )
            )
        ):
            state = SRState(
                as_of=as_of,
                highest_levels=self._last_state.highest_levels,
                lowest_levels=self._last_state.lowest_levels,
                window_days_highest=self._last_state.window_days_highest,
                window_days_lowest=self._last_state.window_days_lowest,
                completed_30m_count=self._last_state.completed_30m_count,
                completed_2h_count=self._last_state.completed_2h_count,
                market_regime=self._last_state.market_regime,
                regime_swing=self._last_state.regime_swing,
                regime_ema_adx=self._last_state.regime_ema_adx,
            )
            self._last_state = state
            return state

        state = self._compute_state(as_of=as_of)
        self._last_state = state
        self._last_cache_key = cache_key
        return state

    def process_stream(self, candles: Iterable[Candle]) -> list[SRState]:
        """Run causally over an iterable of 5m candles, returning state per candle."""
        return [self.update(c) for c in candles]

    @classmethod
    def compute_latest(
        cls, candles: Iterable[Candle], config: HTFSRConfig | None = None
    ) -> SRState:
        """Stateless helper: ingest candles up to `t` and return the final SRState."""
        engine = cls(config=config)
        last_c: Candle | None = None
        for c in candles:
            engine.resampler.update(c)
            last_c = c
        if last_c is None:
            raise ValueError("Cannot compute HTF S&R levels from an empty candle sequence.")
        return engine._compute_state(as_of=last_c.timestamp + timedelta(minutes=5))

    def _is_fractal(
        self, bars: list[HTFBar], idx: int, kind: Literal["highest", "lowest"]
    ) -> bool:
        """Step 1: 2 candles left and 2 candles right strictly below/above."""
        if idx < 2 or idx > len(bars) - 3:
            return False
        strict = self.config.strict_fractal_inequality
        if kind == "highest":
            p = bars[idx].high
            neighbors = (
                bars[idx - 2].high,
                bars[idx - 1].high,
                bars[idx + 1].high,
                bars[idx + 2].high,
            )
            return all(p > n for n in neighbors) if strict else all(p >= n for n in neighbors)
        p = bars[idx].low
        neighbors = (
            bars[idx - 2].low,
            bars[idx - 1].low,
            bars[idx + 1].low,
            bars[idx + 2].low,
        )
        return all(p < n for n in neighbors) if strict else all(p <= n for n in neighbors)

    def _compute_fractal_depth(
        self, bars: list[HTFBar], idx: int, kind: Literal["highest", "lowest"]
    ) -> int:
        """Count symmetric confirming candles (>= 2) on both sides of `idx`."""
        strict = self.config.strict_fractal_inequality
        depth = 2
        max_possible = min(idx, len(bars) - 1 - idx)
        if kind == "highest":
            p = bars[idx].high
            for d in range(3, max_possible + 1):
                if strict:
                    ok = bars[idx - d].high < p and bars[idx + d].high < p
                else:
                    ok = bars[idx - d].high <= p and bars[idx + d].high <= p
                if not ok:
                    break
                depth = d
        else:
            p = bars[idx].low
            for d in range(3, max_possible + 1):
                if strict:
                    ok = bars[idx - d].low > p and bars[idx + d].low > p
                else:
                    ok = bars[idx - d].low >= p and bars[idx + d].low >= p
                if not ok:
                    break
                depth = d
        return depth

    def _passes_2h_confirmation(
        self, bar_30m: HTFBar, kind: Literal["highest", "lowest"]
    ) -> tuple[bool, HTFBar | None]:
        """Step 4: Enclosing 2h bar must also be a confirmed 2L/2R fractal at same extreme."""
        bars_2h = self.resampler.bars_2h
        idx_2h = self.resampler.completed_2h_index.get(bar_30m.bucket_key_2h)
        if idx_2h is None:
            return False, None
        if not self._is_fractal(bars_2h, idx_2h, kind):
            return False, None
        bar_2h = bars_2h[idx_2h]
        if kind == "highest" and bar_30m.high != bar_2h.high:
            return False, None
        if kind == "lowest" and bar_30m.low != bar_2h.low:
            return False, None
        return True, bar_2h

    def _select_side(
        self,
        kind: Literal["highest", "lowest"],
        as_of: datetime,
    ) -> tuple[tuple[HTFLevel, ...], int]:
        """Right-to-left scan with staircase, Step 2 window expansion, Step 3, and Step 4."""
        bars_30m = self.resampler.bars_30m
        bars_2h = self.resampler.bars_2h
        trading_days = self.resampler.trading_days

        if len(bars_30m) < 5 or (self.config.require_2h_confirmation and len(bars_2h) < 5) or not trading_days:
            return (), self.config.window_step_days

        total_days = len(trading_days)
        max_days = (
            min(total_days, self.config.max_window_days)
            if self.config.max_window_days is not None
            else total_days
        )
        target = self.config.target_count
        step = self.config.window_step_days
        prox = self.config.proximity_pct
        mode = self.config.uncrossed_mode

        # Precompute right-side running extremes over completed 30m bars (plus forming 30m bar).
        n30 = len(bars_30m)
        current_30m = self.resampler.current_30m

        # For ALL_CANDLES mode only: running extreme of all candles strictly to the right of `i`.
        candle_max_right: list[float] | None = None
        candle_min_right: list[float] | None = None
        if mode == UncrossedMode.ALL_CANDLES:
            candle_max_right = [float("-inf")] * n30
            candle_min_right = [float("inf")] * n30
            running_hi = current_30m.high if current_30m is not None else float("-inf")
            running_lo = current_30m.low if current_30m is not None else float("inf")
            for i in range(n30 - 1, -1, -1):
                candle_max_right[i] = running_hi
                candle_min_right[i] = running_lo
                if bars_30m[i].high > running_hi:
                    running_hi = bars_30m[i].high
                if bars_30m[i].low < running_lo:
                    running_lo = bars_30m[i].low

        # Scan right-to-left across completed bars lazily; stops as soon as `target` levels survive.
        selected: list[HTFLevel] = []  # Ordered newest (rightmost) -> oldest (leftmost)
        highest_30m_pivot_seen = float("-inf")
        lowest_30m_pivot_seen = float("inf")

        day_to_idx = self.resampler.day_to_idx
        strict = self.config.strict_fractal_inequality

        window_days_used = step
        for i in range(n30 - 3, 1, -1):
            bar_30m = bars_30m[i]
            rank_from_end = total_days - day_to_idx[bar_30m.trading_date]
            if rank_from_end > max_days:
                break

            # Advance window_days in multiples of `step` to cover this bar's trading day.
            needed_window = ((rank_from_end - 1) // step + 1) * step
            if needed_window > window_days_used:
                window_days_used = needed_window

            price = bar_30m.high if kind == "highest" else bar_30m.low
            if mode == UncrossedMode.PIVOTS_ONLY and strict:
                if kind == "highest" and highest_30m_pivot_seen >= price:
                    continue
                if kind == "lowest" and lowest_30m_pivot_seen <= price:
                    continue

            if not self._is_fractal(bars_30m, i, kind):
                continue

            # Step 3: Uncrossed on the right side.
            if mode == UncrossedMode.ALL_CANDLES and candle_max_right is not None and candle_min_right is not None:
                if kind == "highest" and candle_max_right[i] >= price:
                    continue
                if kind == "lowest" and candle_min_right[i] <= price:
                    continue
            elif mode == UncrossedMode.PIVOTS_ONLY:
                if kind == "highest" and highest_30m_pivot_seen >= price:
                    continue
                if kind == "lowest" and lowest_30m_pivot_seen <= price:
                    continue

            if kind == "highest" and price > highest_30m_pivot_seen:
                highest_30m_pivot_seen = price
            if kind == "lowest" and price < lowest_30m_pivot_seen:
                lowest_30m_pivot_seen = price

            # Step 4a: optional 2h fractal confirmation.
            if self.config.require_2h_confirmation:
                ok_2h, bar_2h = self._passes_2h_confirmation(bar_30m, kind)
                if not ok_2h or bar_2h is None:
                    continue
                idx_2h = self.resampler.completed_2h_index[bar_30m.bucket_key_2h]
                pivot_2h_ts = bar_2h.timestamp
                confirmed_at = max(
                    bars_30m[i + 2].close_time,
                    bars_2h[idx_2h + 2].close_time,
                )
            else:
                idx_2h = self.resampler.completed_2h_index.get(bar_30m.bucket_key_2h)
                pivot_2h_ts = bars_2h[idx_2h].timestamp if idx_2h is not None else bar_30m.timestamp
                confirmed_at = bars_30m[i + 2].close_time

            # Step 1 staircase check against already-selected points on the right.
            if selected:
                prev_price = selected[-1].price
                if kind == "highest" and price <= prev_price:
                    continue
                if kind == "lowest" and price >= prev_price:
                    continue

            # Step 4b: 0.25% proximity check against rightmost neighbor in `selected`.
            # Because staircase guarantees strict monotonicity, the closest existing
            # line to `price` is always `selected[-1]`.
            depth = self._compute_fractal_depth(bars_30m, i, kind)
            level = HTFLevel(
                kind=kind,
                price=price,
                pivot_time_30m=bar_30m.timestamp,
                pivot_time_2h=pivot_2h_ts,
                confirmed_at=min(confirmed_at, as_of),
                window_days_used=window_days_used,
                fractal_depth=depth,
            )

            if selected:
                prev = selected[-1]
                rel_diff = abs(price - prev.price) / min(price, prev.price)
                if rel_diff <= prox:
                    # Keep highest (for resistance) or lowest (for support) and delete the other.
                    # Since staircase ensured `price > prev.price` (highest) or
                    # `price < prev.price` (lowest), the newer candidate `level` wins.
                    selected[-1] = level
                    continue

            selected.append(level)
            if len(selected) >= target:
                break

        # Ensure final output is ordered chronologically left-to-right (oldest -> newest),
        # matching the ascending lowest / descending highest staircase.
        selected_chronological = tuple(reversed(selected))
        return selected_chronological, window_days_used

    def _classify_swing_regime(self, timeframe: Literal["2h", "30m"] | None = None) -> MarketRegime:
        """Pure price-action HTF regime using latest 2 confirmed swing highs & lows."""
        tf = timeframe or self.config.regime_swing_timeframe
        bars_pref = (
            self.resampler.bars_2h
            if tf == "2h"
            else self.resampler.bars_30m
        )
        bars_fallback = self.resampler.bars_30m

        def _extract_last2(bars: list[HTFBar]) -> tuple[list[float], list[float], float | None]:
            if len(bars) < 7:
                return [], [], (bars[-1].close if bars else None)
            highs: list[float] = []
            lows: list[float] = []
            for idx in range(len(bars) - 3, 1, -1):
                if len(highs) < 2 and self._is_fractal(bars, idx, "highest"):
                    highs.append(bars[idx].high)
                if len(lows) < 2 and self._is_fractal(bars, idx, "lowest"):
                    lows.append(bars[idx].low)
                if len(highs) >= 2 and len(lows) >= 2:
                    break
            return highs, lows, bars[-1].close

        highs, lows, last_close = _extract_last2(bars_pref)
        if (len(highs) < 2 or len(lows) < 2) and bars_pref is not bars_fallback:
            highs, lows, last_close = _extract_last2(bars_fallback)
        if len(highs) < 2 or len(lows) < 2 or last_close is None:
            return MarketRegime.RANGING

        ph_last, ph_prev = highs[0], highs[1]
        pl_last, pl_prev = lows[0], lows[1]
        if ph_last > ph_prev and pl_last > pl_prev and last_close >= pl_last:
            return MarketRegime.UPTREND
        if ph_last < ph_prev and pl_last < pl_prev and last_close <= ph_last:
            return MarketRegime.DOWNTREND
        return MarketRegime.RANGING

    def _classify_ema_adx_regime(self) -> MarketRegime:
        """Indicator-based HTF regime using EMA slope + Wilder ADX (tail-windowed for O(1) speed)."""
        bars = (
            self.resampler.bars_30m
            if self.config.regime_adx_timeframe == "30m"
            else self.resampler.bars_2h
        )
        if self.config.regime_adx_timeframe == "2h" and len(bars) < (
            max(self.config.regime_ema_period + self.config.regime_ema_slope_bars, 2 * self.config.regime_adx_period + 1)
        ):
            bars = self.resampler.bars_30m

        ema_p = max(2, self.config.regime_ema_period)
        slope_n = max(1, self.config.regime_ema_slope_bars)
        adx_p = max(2, self.config.regime_adx_period)
        min_bars = max(ema_p + slope_n, 2 * adx_p + 1)
        if len(bars) < min_bars:
            return MarketRegime.RANGING

        # Evaluate over recent 300 bars (>> 10x period for complete EMA/Wilder convergence)
        # so multi-year compute_state stays O(1) while matching streaming & stateless identically.
        tail = bars[-max(300, min_bars + 20) :]

        # Causal EMA over completed HTF bar closes
        k = 2.0 / (ema_p + 1.0)
        ema_val = sum(b.close for b in tail[:ema_p]) / ema_p
        emas: list[float] = [ema_val] * ema_p
        for b in tail[ema_p:]:
            ema_val = b.close * k + ema_val * (1.0 - k)
            emas.append(ema_val)
        ema_now = emas[-1]
        ema_prev = emas[-1 - slope_n]

        # Causal Wilder ADX
        trs: list[float] = []
        pdms: list[float] = []
        ndms: list[float] = []
        for idx in range(1, len(tail)):
            cur = tail[idx]
            prev = tail[idx - 1]
            tr = max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close))
            up_move = cur.high - prev.high
            dn_move = prev.low - cur.low
            pdm = up_move if (up_move > dn_move and up_move > 0.0) else 0.0
            ndm = dn_move if (dn_move > up_move and dn_move > 0.0) else 0.0
            trs.append(tr)
            pdms.append(pdm)
            ndms.append(ndm)

        if len(trs) < 2 * adx_p:
            return MarketRegime.RANGING

        sm_tr = sum(trs[:adx_p])
        sm_pdm = sum(pdms[:adx_p])
        sm_ndm = sum(ndms[:adx_p])
        dxs: list[float] = []
        plus_di = 0.0
        minus_di = 0.0
        for idx in range(adx_p, len(trs)):
            if idx > adx_p:
                sm_tr = sm_tr - (sm_tr / adx_p) + trs[idx]
                sm_pdm = sm_pdm - (sm_pdm / adx_p) + pdms[idx]
                sm_ndm = sm_ndm - (sm_ndm / adx_p) + ndms[idx]
            if sm_tr > 0.0:
                plus_di = 100.0 * (sm_pdm / sm_tr)
                minus_di = 100.0 * (sm_ndm / sm_tr)
            else:
                plus_di = 0.0
                minus_di = 0.0
            di_sum = plus_di + minus_di
            dxs.append((100.0 * abs(plus_di - minus_di) / di_sum) if di_sum > 0.0 else 0.0)

        if len(dxs) < adx_p:
            return MarketRegime.RANGING
        adx = sum(dxs[:adx_p]) / adx_p
        for dx in dxs[adx_p:]:
            adx = ((adx * (adx_p - 1)) + dx) / adx_p

        last_close = tail[-1].close
        if adx >= self.config.regime_adx_threshold:
            if last_close > ema_now and ema_now > ema_prev and plus_di >= minus_di:
                return MarketRegime.UPTREND
            if last_close < ema_now and ema_now < ema_prev and minus_di >= plus_di:
                return MarketRegime.DOWNTREND
        return MarketRegime.RANGING

    def _compute_state(self, as_of: datetime) -> SRState:
        highest, win_hi = self._select_side("highest", as_of=as_of)
        lowest, win_lo = self._select_side("lowest", as_of=as_of)
        reg_swing = self._classify_swing_regime()
        reg_adx = self._classify_ema_adx_regime()
        if self.config.regime_method == "swing_structure":
            active_regime = reg_swing
        elif self.config.regime_method == "ema_adx":
            active_regime = reg_adx
        else:
            active_regime = MarketRegime.RANGING
        return SRState(
            as_of=as_of,
            highest_levels=highest,
            lowest_levels=lowest,
            window_days_highest=win_hi,
            window_days_lowest=win_lo,
            completed_30m_count=len(self.resampler.bars_30m),
            completed_2h_count=len(self.resampler.bars_2h),
            market_regime=active_regime,
            regime_swing=reg_swing,
            regime_ema_adx=reg_adx,
        )
