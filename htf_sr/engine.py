"""Core HTF Support/Resistance Engine implementing 'Rules For Analysis HTF'."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Iterable, Literal

from .models import Candle, HTFLevel, HTFSRConfig, SRState, UncrossedMode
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

        if len(bars_30m) < 5 or len(bars_2h) < 5 or not trading_days:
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

        # For ALL_CANDLES mode: running extreme of all candles strictly to the right of `i`.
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

        # Precompute 30m fractals and right-side fractal extremes.
        is_30m_fractal = [self._is_fractal(bars_30m, i, kind) for i in range(n30)]

        # Scan right-to-left once across the full available history; record at what
        # `window_days` milestone we first reach `target` surviving levels.
        selected: list[HTFLevel] = []  # Ordered newest (rightmost) -> oldest (leftmost)
        highest_30m_pivot_seen = float("-inf")
        lowest_30m_pivot_seen = float("inf")

        day_to_rank_from_end: dict[date, int] = {
            d: total_days - idx for idx, d in enumerate(trading_days)
        }

        window_days_used = step
        for i in range(n30 - 3, 1, -1):
            rank_from_end = day_to_rank_from_end[bars_30m[i].trading_date]
            if rank_from_end > max_days:
                break

            # Advance window_days in multiples of `step` to cover this bar's trading day.
            needed_window = ((rank_from_end - 1) // step + 1) * step
            if needed_window > window_days_used:
                window_days_used = needed_window

            if not is_30m_fractal[i]:
                continue

            bar_30m = bars_30m[i]
            price = bar_30m.high if kind == "highest" else bar_30m.low

            # Step 3: Uncrossed on the right side.
            if mode == UncrossedMode.ALL_CANDLES:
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

            # Step 4a: 2h fractal confirmation.
            ok_2h, bar_2h = self._passes_2h_confirmation(bar_30m, kind)
            if not ok_2h or bar_2h is None:
                continue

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
            idx_2h = self.resampler.completed_2h_index[bar_30m.bucket_key_2h]
            confirmed_at = max(
                bars_30m[i + 2].close_time,
                bars_2h[idx_2h + 2].close_time,
            )
            level = HTFLevel(
                kind=kind,
                price=price,
                pivot_time_30m=bar_30m.timestamp,
                pivot_time_2h=bar_2h.timestamp,
                confirmed_at=min(confirmed_at, as_of),
                window_days_used=window_days_used,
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

    def _compute_state(self, as_of: datetime) -> SRState:
        highest, win_hi = self._select_side("highest", as_of=as_of)
        lowest, win_lo = self._select_side("lowest", as_of=as_of)
        return SRState(
            as_of=as_of,
            highest_levels=highest,
            lowest_levels=lowest,
            window_days_highest=win_hi,
            window_days_lowest=win_lo,
            completed_30m_count=len(self.resampler.bars_30m),
            completed_2h_count=len(self.resampler.bars_2h),
        )
