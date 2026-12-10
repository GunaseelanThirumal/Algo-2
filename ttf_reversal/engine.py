"""Day-of-trading 5m Reversal TTF Engine implementing 'Rules For Reversal TTF'."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Iterable, Literal

from htf_sr.models import Candle, HTFLevel, MarketRegime, SRState

from .models import (
    BreakoutEvent,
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


@dataclass(slots=True)
class _ActiveBOFSetup:
    level: HTFLevel
    breakout_candle: Candle
    bem_pct: float
    bem_atr: float | None
    atr_at_breakout: float | None
    bars_outside: int = 1
    extreme_high: float = 0.0
    extreme_low: float = 0.0


class TTFReversalEngine:
    """Zero-lookahead 5-minute Reversal TTF / BOF engine for day-of-trading execution.

    Takes frozen HTF S&R levels computed at T-1 EOD (`SRState`) and processes
    5-minute candles bar by bar. Prior-day 5m candles can be seeded via
    `seed_history()` so Step 3 (5m target lookup) and causal 5m ATR have
    prior-session history available from 09:15 AM on trade day T without
    emitting signals on T-1.
    """

    def __init__(
        self,
        htf_levels: SRState,
        config: TTFConfig | None = None,
        prior_bof_counts: dict[tuple[str, float, datetime, str], int] | None = None,
    ) -> None:
        self.htf_levels = htf_levels
        self.config = config or TTFConfig()
        self._candles_5m: list[Candle] = []
        self._active_setups: dict[tuple[str, float, datetime], _ActiveSetup] = {}
        self._active_bof_setups: dict[tuple[str, float, datetime], _ActiveBOFSetup] = {}
        self._triggered_levels: set[tuple[str, float, datetime]] = set()
        self._bof_counts: dict[tuple[str, float, datetime, str], int] = (
            dict(prior_bof_counts)
            if (prior_bof_counts and self.config.bof_cap_scope == "per_vrz_lifetime")
            else {}
        )
        self._last_ts: datetime | None = None
        self._tr_maxlen: int = max(1, self.config.atr_period)
        self._tr_window: deque[float] = deque()
        self._tr_sum: float = 0.0
        self._n_bo: int = 0
        self._n_bof: int = 0
        self._n_bof_raw: int = 0
        self._day_first_bar_checked: set[date] = set()
        self._skipped_session_days: set[date] = set()
        if self.config.no_new_entry_after_time:
            hh, mm = map(int, self.config.no_new_entry_after_time.split(":"))
            self._cutoff_hm: tuple[int, int] | None = (hh, mm)
        else:
            self._cutoff_hm = None
        self._cached_levels = tuple(
            (
                lv,
                self._level_key(lv),
                "SHORT" if lv.kind == "highest" else "LONG",
                self._bof_cap_key(lv, "SHORT" if lv.kind == "highest" else "LONG"),
            )
            for lv in (self.htf_levels.highest_levels + self.htf_levels.lowest_levels)
        )

    @property
    def n_bo(self) -> int:
        return self._n_bo

    @property
    def n_bof(self) -> int:
        return self._n_bof

    @property
    def n_bof_raw(self) -> int:
        return self._n_bof_raw

    def export_bof_counts(self) -> dict[tuple[str, float, datetime, str], int]:
        """Return a copy of per-(VRZ, side) confirmed BOF counts."""
        return dict(self._bof_counts)

    def _current_atr_before_append(self) -> float | None:
        min_bars = max(3, self.config.atr_period // 2)
        n = len(self._tr_window)
        if n < min_bars:
            return None
        return self._tr_sum / n

    def _push_tr(self, candle: Candle, prev_candle: Candle | None) -> None:
        if prev_candle is None:
            tr = candle.high - candle.low
        else:
            tr = max(
                candle.high - candle.low,
                abs(candle.high - prev_candle.close),
                abs(candle.low - prev_candle.close),
            )
        if tr < 0.0:
            tr = 0.0
        if len(self._tr_window) == self._tr_maxlen:
            self._tr_sum -= self._tr_window.popleft()
        self._tr_window.append(tr)
        self._tr_sum += tr

    def seed_history(self, prior_candles: Iterable[Candle]) -> None:
        """Load T-1 (or earlier) 5m candles purely for Step 3 5m target & ATR history."""
        for c in prior_candles:
            if self._last_ts is not None and c.timestamp <= self._last_ts:
                raise ValueError(
                    f"Seed 5m candles must be strictly chronological: {c.timestamp} <= {self._last_ts}"
                )
            prev_c = self._candles_5m[-1] if self._candles_5m else None
            self._push_tr(c, prev_c)
            self._last_ts = c.timestamp
            self._candles_5m.append(c)

    def _level_key(self, lv: HTFLevel) -> tuple[str, float, datetime]:
        return (lv.kind, lv.price, lv.pivot_time_30m)

    def _bof_cap_key(
        self, lv: HTFLevel, direction: Literal["SHORT", "LONG"]
    ) -> tuple[str, float, datetime, str]:
        return (lv.kind, round(lv.price, 6), lv.pivot_time_30m, direction)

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

    def _body_to_range_ratio(self, c: Candle) -> float:
        rng = c.high - c.low
        if rng <= 0.0:
            return 0.0
        return abs(c.close - c.open) / rng

    def _is_session_blocked(self, candle_5m: Candle) -> bool:
        if self.config.exclude_evening_sessions and candle_5m.timestamp.time() >= time(15, 30):
            return True
        d = candle_5m.timestamp.date()
        if d in self._skipped_session_days:
            return True
        if self.config.max_session_open_delay_minutes is not None and d not in self._day_first_bar_checked:
            self._day_first_bar_checked.add(d)
            nominal_open = candle_5m.timestamp.replace(hour=9, minute=15, second=0, microsecond=0)
            if (candle_5m.timestamp - nominal_open).total_seconds() > self.config.max_session_open_delay_minutes * 60:
                self._skipped_session_days.add(d)
                return True
        return False

    def _regime_allows_direction(self, direction: Literal["SHORT", "LONG"]) -> tuple[bool, str | None]:
        if not self.config.regime_filter_enabled:
            return True, None
        reg = self.htf_levels.market_regime
        if reg == MarketRegime.UPTREND and direction == "SHORT":
            return False, "regime_uptrend_blocks_short"
        if reg == MarketRegime.DOWNTREND and direction == "LONG":
            return False, "regime_downtrend_blocks_long"
        return True, None

    def _update_v3_bof(
        self,
        candle_5m: Candle,
        prev_candle: Candle | None,
        atr_before_current: float | None,
        as_of: datetime,
    ) -> TTFState:
        """Process one closed 5m candle under Trading Instruction V3 BOF-Strict rules."""
        cfg = self.config
        if self._is_session_blocked(candle_5m):
            self._active_bof_setups.clear()
            return TTFState(
                as_of=as_of,
                n_bo=self._n_bo,
                n_bof=self._n_bof,
                n_bof_raw=self._n_bof_raw,
            )

        if cfg.require_full_htf_levels and (
            len(self.htf_levels.highest_levels) < cfg.required_htf_count_per_side
            or len(self.htf_levels.lowest_levels) < cfg.required_htf_count_per_side
        ):
            return TTFState(
                as_of=as_of,
                n_bo=self._n_bo,
                n_bof=self._n_bof,
                n_bof_raw=self._n_bof_raw,
            )

        new_signals: list[ReversalSignal] = []
        ignored: list[tuple[HTFLevel, datetime, str]] = []
        new_breakouts: list[BreakoutEvent] = []

        # 1. Evaluate failure (or multi-candle continuation) for pending breakout(s).
        pending = list(self._active_bof_setups.items())
        self._active_bof_setups.clear()
        max_bo_bars = max(1, cfg.max_breakout_bars)
        for p_key, setup in pending:
            lv = setup.level
            p = lv.price
            bt = setup.breakout_candle
            direction: Literal["SHORT", "LONG"] = "SHORT" if lv.kind == "highest" else "LONG"

            # 1a. Failure candle must close back inside VRZ.
            closed_inside = (candle_5m.close < p) if direction == "SHORT" else (candle_5m.close > p)
            if not closed_inside:
                if setup.bars_outside < max_bo_bars:
                    setup.bars_outside += 1
                    setup.extreme_high = max(setup.extreme_high, candle_5m.high)
                    setup.extreme_low = min(setup.extreme_low, candle_5m.low)
                    self._active_bof_setups[p_key] = setup
                else:
                    ignored.append((lv, candle_5m.timestamp, "bof_did_not_close_inside_vrz"))
                continue

            # 1b. Critical structural break filter: C_{t+1} < L_t (Short) / C_{t+1} > H_t (Long).
            if cfg.require_structural_break:
                struct_ok = (candle_5m.close < bt.low) if direction == "SHORT" else (candle_5m.close > bt.high)
                if not struct_ok:
                    ignored.append((lv, candle_5m.timestamp, "bof_no_structural_break"))
                    continue

            self._n_bof_raw += 1

            # 1c. Clean candle body-to-range filter on both candle t and t+1.
            if cfg.min_body_to_range_ratio > 0.0:
                if (
                    self._body_to_range_ratio(bt) < cfg.min_body_to_range_ratio
                    or self._body_to_range_ratio(candle_5m) < cfg.min_body_to_range_ratio
                ):
                    ignored.append((lv, candle_5m.timestamp, "bof_low_body_ratio"))
                    continue

            # 1d. Volatility cap: reject abnormally large candles vs 5m ATR.
            if (
                cfg.max_candle_atr_mult > 0.0
                and setup.atr_at_breakout is not None
                and setup.atr_at_breakout > 0.0
            ):
                max_range = cfg.max_candle_atr_mult * setup.atr_at_breakout
                if (bt.high - bt.low) > max_range or (candle_5m.high - candle_5m.low) > max_range:
                    ignored.append((lv, candle_5m.timestamp, "bof_candle_atr_exceeded"))
                    continue

            # 1e. Late-session entry cutoff.
            if self._cutoff_hm is not None and (candle_5m.timestamp.hour, candle_5m.timestamp.minute) >= self._cutoff_hm:
                ignored.append((lv, candle_5m.timestamp, "bof_after_entry_cutoff"))
                continue

            # 1f. HTF Market Regime filter.
            reg_ok, reg_reason = self._regime_allows_direction(direction)
            if not reg_ok and reg_reason is not None:
                ignored.append((lv, candle_5m.timestamp, reg_reason))
                continue

            # 1g. One BOF per VRZ per side cap.
            cap_key = self._bof_cap_key(lv, direction)
            if (
                cfg.max_bof_per_level_per_side > 0
                and self._bof_counts.get(cap_key, 0) >= cfg.max_bof_per_level_per_side
            ):
                ignored.append((lv, candle_5m.timestamp, "bof_level_side_cap_reached"))
                continue

            self._bof_counts[cap_key] = self._bof_counts.get(cap_key, 0) + 1
            self._n_bof += 1

            if cfg.target_mode == "pivot_5m":
                tgt, t_piv, t_conf = self._find_step3_target(lv.kind, candle_5m.close)
            else:
                ex_hi = max(bt.high, setup.extreme_high)
                ex_lo = min(bt.low, setup.extreme_low) if setup.extreme_low > 0.0 else bt.low
                sl_est = max(ex_hi, candle_5m.high) if direction == "SHORT" else min(ex_lo, candle_5m.low)
                r_est = abs(sl_est - candle_5m.close)
                tgt = (
                    candle_5m.close - cfg.reward_r_multiple * r_est
                    if direction == "SHORT"
                    else candle_5m.close + cfg.reward_r_multiple * r_est
                )
                t_piv = None
                t_conf = None

            ex_hi = max(bt.high, setup.extreme_high)
            ex_lo = min(bt.low, setup.extreme_low) if setup.extreme_low > 0.0 else bt.low
            new_signals.append(
                ReversalSignal(
                    level=lv,
                    scenario=ReversalScenario.BOF_STRICT,
                    touch_time=bt.timestamp,
                    reversal_time=candle_5m.timestamp,
                    reversed_candle_high=candle_5m.high,
                    reversed_candle_low=candle_5m.low,
                    target_price=tgt,
                    target_pivot_time=t_piv,
                    target_confirmed_at=t_conf,
                    breakout_candle_high=ex_hi,
                    breakout_candle_low=ex_lo,
                    breakout_candle_close=bt.close,
                    reversed_candle_close=candle_5m.close,
                    bem_pct=setup.bem_pct,
                    bem_atr=setup.bem_atr,
                    atr_5m=setup.atr_at_breakout,
                    market_regime=self.htf_levels.market_regime.value,
                )
            )

        # 2. Detect fresh valid candle-close breakouts on candle_5m (candle t).
        if prev_candle is not None and self._cached_levels:
            prev_close = prev_candle.close
            cur_close = candle_5m.close
            for lv, key, direction, cap_key in self._cached_levels:
                p = lv.price
                if (
                    cfg.max_bof_per_level_per_side > 0
                    and self._bof_counts.get(cap_key, 0) >= cfg.max_bof_per_level_per_side
                ):
                    continue

                if direction == "SHORT":
                    is_break = cur_close > p and prev_close <= p
                else:
                    is_break = cur_close < p and prev_close >= p
                if not is_break:
                    continue

                bem_abs = abs(cur_close - p)
                bem_pct = (bem_abs / p) if p > 0.0 else 0.0
                bem_atr = (
                    (bem_abs / atr_before_current)
                    if (atr_before_current is not None and atr_before_current > 0.0)
                    else None
                )
                self._n_bo += 1

                reject_reason: str | None = None
                if cfg.max_bem_pct > 0.0 and bem_pct > cfg.max_bem_pct:
                    reject_reason = "bem_pct_exceeded"
                elif (
                    cfg.max_bem_atr_mult > 0.0
                    and bem_atr is not None
                    and bem_atr > cfg.max_bem_atr_mult
                ):
                    reject_reason = "bem_atr_exceeded"

                if reject_reason is not None:
                    new_breakouts.append(
                        BreakoutEvent(
                            level=lv,
                            direction=direction,
                            breakout_time=candle_5m.timestamp,
                            breakout_close=cur_close,
                            bem_abs=bem_abs,
                            bem_pct=bem_pct,
                            bem_atr=bem_atr,
                            accepted=False,
                            reject_reason=reject_reason,
                        )
                    )
                    ignored.append((lv, candle_5m.timestamp, reject_reason))
                    continue

                new_breakouts.append(
                    BreakoutEvent(
                        level=lv,
                        direction=direction,
                        breakout_time=candle_5m.timestamp,
                        breakout_close=cur_close,
                        bem_abs=bem_abs,
                        bem_pct=bem_pct,
                        bem_atr=bem_atr,
                        accepted=True,
                    )
                )
                self._active_bof_setups[key] = _ActiveBOFSetup(
                    level=lv,
                    breakout_candle=candle_5m,
                    bem_pct=bem_pct,
                    bem_atr=bem_atr,
                    atr_at_breakout=atr_before_current,
                    bars_outside=1,
                    extreme_high=candle_5m.high,
                    extreme_low=candle_5m.low,
                )

        trackers = tuple(
            TouchTracker(
                level=s.level,
                candle_1_time=s.breakout_candle.timestamp,
                candle_1_high=s.breakout_candle.high,
                candle_1_low=s.breakout_candle.low,
                candles_elapsed=1,
                status="watching_c2",
            )
            for s in self._active_bof_setups.values()
        )

        return TTFState(
            as_of=as_of,
            active_trackers=trackers,
            new_signals=tuple(new_signals),
            ignored_touches=tuple(ignored),
            new_breakouts=tuple(new_breakouts),
            n_bo=self._n_bo,
            n_bof=self._n_bof,
            n_bof_raw=self._n_bof_raw,
        )

    def update(self, candle_5m: Candle) -> TTFState:
        """Process one newly closed 5m candle on trade day T."""
        if self._last_ts is not None and candle_5m.timestamp <= self._last_ts:
            raise ValueError(
                f"5m candles must be strictly chronological: {candle_5m.timestamp} <= {self._last_ts}"
            )
        prev_candle = self._candles_5m[-1] if self._candles_5m else None
        atr_before_current = self._current_atr_before_append()
        self._push_tr(candle_5m, prev_candle)
        self._last_ts = candle_5m.timestamp
        self._candles_5m.append(candle_5m)
        as_of = candle_5m.timestamp + timedelta(minutes=5)

        if self.config.bof_mode == "v3_bof_strict":
            return self._update_v3_bof(
                candle_5m=candle_5m,
                prev_candle=prev_candle,
                atr_before_current=atr_before_current,
                as_of=as_of,
            )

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
