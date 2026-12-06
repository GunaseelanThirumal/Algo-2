"""Day-of-trading 5m Reversal TTF Engine implementing 'Rules For Reversal TTF'."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, Literal

from htf_sr.models import Candle, HTFLevel, SRState

from .models import (
    ReversalScenario,
    ReversalSignal,
    TTFConfig,
    TTFState,
    TouchTracker,
)


@dataclass(slots=True)
class _ActiveSetup:
    level: HTFLevel
    candle_1: Candle
    candle_2: Candle | None = None
    candles_elapsed: int = 1


class TTFReversalEngine:
    """Zero-lookahead 5-minute Reversal TTF engine for day-of-trading execution.

    Takes frozen HTF S&R levels computed at T-1 EOD (`SRState`) and processes
    5-minute candles bar by bar. Prior-day 5m candles can be seeded via
    `seed_history()` so Step 3 (5m target lookup) has prior-session 5m pivots
    available from 09:15 AM on trade day T without emitting signals on T-1.
    """

    def __init__(
        self,
        htf_levels: SRState,
        config: TTFConfig | None = None,
    ) -> None:
        self.htf_levels = htf_levels
        self.config = config or TTFConfig()
        self._candles_5m: list[Candle] = []
        self._active_setups: dict[tuple[str, float, datetime], _ActiveSetup] = {}
        self._triggered_levels: set[tuple[str, float, datetime]] = set()
        self._last_ts: datetime | None = None

    def seed_history(self, prior_candles: Iterable[Candle]) -> None:
        """Load T-1 (or earlier) 5m candles purely for Step 3 5m target history."""
        for c in prior_candles:
            if self._last_ts is not None and c.timestamp <= self._last_ts:
                raise ValueError(
                    f"Seed 5m candles must be strictly chronological: {c.timestamp} <= {self._last_ts}"
                )
            self._last_ts = c.timestamp
            self._candles_5m.append(c)

    def _level_key(self, lv: HTFLevel) -> tuple[str, float, datetime]:
        return (lv.kind, lv.price, lv.pivot_time_30m)

    def _is_5m_fractal(self, idx: int, kind: Literal["highest", "lowest"]) -> bool:
        """Step 1 from HTF rules applied to 5m candles (2 left, 2 right)."""
        bars = self._candles_5m
        if idx < 2 or idx > len(bars) - 3:
            return False
        strict = self.config.strict_5m_fractal_inequality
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

    def _find_step3_target(
        self,
        touched_kind: Literal["highest", "lowest"],
        current_close: float,
    ) -> tuple[float | None, datetime | None, datetime | None]:
        """Step 3: immediate nearest 5m opposite pivot scanning right-to-left."""
        bars = self._candles_5m
        n = len(bars)
        if n < 5:
            return None, None, None

        target_kind: Literal["highest", "lowest"] = (
            "lowest" if touched_kind == "highest" else "highest"
        )

        # Precompute running extreme to the right of `i` if uncrossed filter is enabled.
        running_min_right = float("inf")
        running_max_right = float("-inf")
        for i in range(n - 1, 1, -1):
            if i <= n - 3 and self._is_5m_fractal(i, target_kind):
                p = bars[i].low if target_kind == "lowest" else bars[i].high
                uncrossed = True
                if self.config.require_uncrossed_target:
                    if target_kind == "lowest" and running_min_right <= p:
                        uncrossed = False
                    elif target_kind == "highest" and running_max_right >= p:
                        uncrossed = False

                direction_ok = (
                    (p < current_close) if target_kind == "lowest" else (p > current_close)
                )
                if uncrossed and direction_ok:
                    confirmed_at = bars[i + 2].timestamp + timedelta(minutes=5)
                    return p, bars[i].timestamp, confirmed_at

            if bars[i].low < running_min_right:
                running_min_right = bars[i].low
            if bars[i].high > running_max_right:
                running_max_right = bars[i].high

        return None, None, None

    def _candle_colour(self, c: Candle) -> Literal["green", "red", "doji"]:
        if c.close > c.open:
            return "green"
        if c.close < c.open:
            return "red"
        return "doji"

    def _is_bearish_reversal(
        self, c: Candle, prev_c: Candle | None, level_price: float
    ) -> bool:
        if c.close >= c.open or c.close >= level_price:
            return False
        if prev_c is not None and self._candle_colour(prev_c) == "red":
            return False
        return True

    def _is_bullish_reversal(
        self, c: Candle, prev_c: Candle | None, level_price: float
    ) -> bool:
        if c.close <= c.open or c.close <= level_price:
            return False
        if prev_c is not None and self._candle_colour(prev_c) == "green":
            return False
        return True

    def _evaluate_existing_setup(
        self,
        setup: _ActiveSetup,
        candle: Candle,
    ) -> tuple[ReversalSignal | None, str | None, bool]:
        """Advance an existing 1-candle or 2-candle setup with `candle`.

        Returns (signal_or_none, ignore_reason_or_none, keep_active).
        """
        lv = setup.level
        p = lv.price

        if setup.candles_elapsed == 1:
            # Evaluating Candle 2
            if lv.kind == "highest":
                if self._is_bearish_reversal(candle, setup.candle_1, p):
                    tgt, t_piv, t_conf = self._find_step3_target("highest", candle.close)
                    return (
                        ReversalSignal(
                            level=lv,
                            scenario=ReversalScenario.SCENARIO_2,
                            touch_time=setup.candle_1.timestamp,
                            reversal_time=candle.timestamp,
                            reversed_candle_high=candle.high,
                            reversed_candle_low=candle.low,
                            target_price=tgt,
                            target_pivot_time=t_piv,
                            target_confirmed_at=t_conf,
                        ),
                        None,
                        False,
                    )
                # V2 Scenario 3: Candle 2 closes above Highest point
                if candle.close > p:
                    setup.candle_2 = candle
                    setup.candles_elapsed = 2
                    return None, None, True
                return None, "candle_2_neither_reversed_nor_closed_above", False

            # lv.kind == "lowest"
            if self._is_bullish_reversal(candle, setup.candle_1, p):
                tgt, t_piv, t_conf = self._find_step3_target("lowest", candle.close)
                return (
                    ReversalSignal(
                        level=lv,
                        scenario=ReversalScenario.SCENARIO_2,
                        touch_time=setup.candle_1.timestamp,
                        reversal_time=candle.timestamp,
                        reversed_candle_high=candle.high,
                        reversed_candle_low=candle.low,
                        target_price=tgt,
                        target_pivot_time=t_piv,
                        target_confirmed_at=t_conf,
                    ),
                    None,
                    False,
                )
            # V2 Scenario 3: Candle 2 closes below Lowest point
            if candle.close < p:
                setup.candle_2 = candle
                setup.candles_elapsed = 2
                return None, None, True
            return None, "candle_2_neither_reversed_nor_closed_below", False

        # Evaluating Candle 3 (setup.candles_elapsed == 2)
        if lv.kind == "highest":
            if self._is_bearish_reversal(candle, setup.candle_2, p):
                tgt, t_piv, t_conf = self._find_step3_target("highest", candle.close)
                return (
                    ReversalSignal(
                        level=lv,
                        scenario=ReversalScenario.SCENARIO_3,
                        touch_time=setup.candle_1.timestamp,
                        reversal_time=candle.timestamp,
                        reversed_candle_high=candle.high,
                        reversed_candle_low=candle.low,
                        target_price=tgt,
                        target_pivot_time=t_piv,
                        target_confirmed_at=t_conf,
                    ),
                    None,
                    False,
                )
            return None, "candle_3_did_not_reverse_below", False

        if self._is_bullish_reversal(candle, setup.candle_2, p):
            tgt, t_piv, t_conf = self._find_step3_target("lowest", candle.close)
            return (
                ReversalSignal(
                    level=lv,
                    scenario=ReversalScenario.SCENARIO_3,
                    touch_time=setup.candle_1.timestamp,
                    reversal_time=candle.timestamp,
                    reversed_candle_high=candle.high,
                    reversed_candle_low=candle.low,
                    target_price=tgt,
                    target_pivot_time=t_piv,
                    target_confirmed_at=t_conf,
                ),
                None,
                False,
            )
        return None, "candle_3_did_not_reverse_above", False

    def update(self, candle_5m: Candle) -> TTFState:
        """Process one newly closed 5m candle on trade day T."""
        if self._last_ts is not None and candle_5m.timestamp <= self._last_ts:
            raise ValueError(
                f"5m candles must be strictly chronological: {candle_5m.timestamp} <= {self._last_ts}"
            )
        prev_candle = self._candles_5m[-1] if self._candles_5m else None
        self._last_ts = candle_5m.timestamp
        self._candles_5m.append(candle_5m)
        as_of = candle_5m.timestamp + timedelta(minutes=5)

        new_signals: list[ReversalSignal] = []
        ignored: list[tuple[HTFLevel, datetime, str]] = []

        if self.config.require_full_htf_levels and (
            len(self.htf_levels.highest_levels) < self.config.required_htf_count_per_side
            or len(self.htf_levels.lowest_levels) < self.config.required_htf_count_per_side
        ):
            return TTFState(as_of=as_of)

        # 1. Advance active multi-candle setups (Candle 2 / Candle 3).
        for key in list(self._active_setups.keys()):
            setup = self._active_setups[key]
            sig, reason, keep = self._evaluate_existing_setup(setup, candle_5m)
            if sig is not None:
                new_signals.append(sig)
                self._triggered_levels.add(key)
            if reason is not None:
                ignored.append((setup.level, candle_5m.timestamp, reason))
            if not keep:
                del self._active_setups[key]

        # 2. Check for fresh Candle 1 touches on frozen HTF Highest / Lowest levels.
        all_levels = self.htf_levels.highest_levels + self.htf_levels.lowest_levels
        max_brk = self.config.max_break_pct_candle1

        for lv in all_levels:
            key = self._level_key(lv)
            if key in self._active_setups or key in self._triggered_levels:
                continue

            p = lv.price
            if lv.kind == "highest":
                approached_from_below = candle_5m.open < p or (
                    prev_candle is not None and prev_candle.close < p
                )
                if not approached_from_below or candle_5m.high <= p:
                    continue
                # Rule 1: ignore if Candle 1 breaks >= 1% above
                if candle_5m.high >= p * (1.0 + max_brk):
                    ignored.append((lv, candle_5m.timestamp, "candle_1_broke_1pct_above"))
                    continue
                if self._is_bearish_reversal(candle_5m, prev_candle, p):
                    tgt, t_piv, t_conf = self._find_step3_target("highest", candle_5m.close)
                    new_signals.append(
                        ReversalSignal(
                            level=lv,
                            scenario=ReversalScenario.SCENARIO_1,
                            touch_time=candle_5m.timestamp,
                            reversal_time=candle_5m.timestamp,
                            reversed_candle_high=candle_5m.high,
                            reversed_candle_low=candle_5m.low,
                            target_price=tgt,
                            target_pivot_time=t_piv,
                            target_confirmed_at=t_conf,
                        )
                    )
                    self._triggered_levels.add(key)
                else:
                    self._active_setups[key] = _ActiveSetup(level=lv, candle_1=candle_5m)
            else:
                approached_from_above = candle_5m.open > p or (
                    prev_candle is not None and prev_candle.close > p
                )
                if not approached_from_above or candle_5m.low >= p:
                    continue
                # Rule 1: ignore if Candle 1 breaks >= 1% below
                if candle_5m.low <= p * (1.0 - max_brk):
                    ignored.append((lv, candle_5m.timestamp, "candle_1_broke_1pct_below"))
                    continue
                if self._is_bullish_reversal(candle_5m, prev_candle, p):
                    tgt, t_piv, t_conf = self._find_step3_target("lowest", candle_5m.close)
                    new_signals.append(
                        ReversalSignal(
                            level=lv,
                            scenario=ReversalScenario.SCENARIO_1,
                            touch_time=candle_5m.timestamp,
                            reversal_time=candle_5m.timestamp,
                            reversed_candle_high=candle_5m.high,
                            reversed_candle_low=candle_5m.low,
                            target_price=tgt,
                            target_pivot_time=t_piv,
                            target_confirmed_at=t_conf,
                        )
                    )
                    self._triggered_levels.add(key)
                else:
                    self._active_setups[key] = _ActiveSetup(level=lv, candle_1=candle_5m)

        trackers = tuple(
            TouchTracker(
                level=s.level,
                candle_1_time=s.candle_1.timestamp,
                candle_1_high=s.candle_1.high,
                candle_1_low=s.candle_1.low,
                candles_elapsed=s.candles_elapsed,
                status="watching_c2" if s.candles_elapsed == 1 else "watching_c3",
            )
            for s in self._active_setups.values()
        )

        return TTFState(
            as_of=as_of,
            active_trackers=trackers,
            new_signals=tuple(new_signals),
            ignored_touches=tuple(ignored),
        )

    def process_day(self, day_candles: Iterable[Candle]) -> list[TTFState]:
        """Run causally over all 5m candles of trade day T."""
        return [self.update(c) for c in day_candles]
