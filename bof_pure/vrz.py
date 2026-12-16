"""Causal 30-minute Visible Reversal Zone (VRZ) detector (SSRN-5851462 Sec. 8, 12.8)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from htf_sr.models import Candle
from htf_sr.resampler import CausalHTFResampler, HTFBar

from .models import BOFPureConfig, TrendState, VRZPivot, VRZZone


class CausalVRZDetector:
    """Detects 5-candle V-shaped (Low) and Inverse V-shaped (High) 30m VRZ pivots.

    Zero lookahead:
      A pivot at 30m bar index ``mid`` with ``vrz_fractal_depth = d`` is confirmed
      only after 30m bar ``mid + d`` has completely closed.
    """

    def __init__(self, config: BOFPureConfig) -> None:
        if config.vrz_fractal_depth < 1:
            raise ValueError("vrz_fractal_depth must be >= 1")
        self._config = config
        self._resampler = CausalHTFResampler(
            session_start_hour=config.session_start_hour,
            session_start_minute=config.session_start_minute,
            include_partial_eod_bar=config.include_partial_eod_bar,
            exclude_evening_sessions=config.exclude_evening_sessions,
        )
        self._last_processed_30m_count = 0

        self.pivots: list[VRZPivot] = []
        self.high_pivots: list[VRZPivot] = []
        self.low_pivots: list[VRZPivot] = []
        self._crossed_pivot_keys: set[tuple[str, int]] = set()

        self.latest_high_pivot: VRZPivot | None = None
        self.latest_low_pivot: VRZPivot | None = None
        self.active_zones: list[VRZZone] = []
        self._zone_counter = 0
        self._current_day: object = None
        self._intraday_highs_today: int = 0
        self._intraday_lows_today: int = 0

    def _is_crossed(self, pivot: VRZPivot) -> bool:
        return (pivot.kind, pivot.bar_index_30m) in self._crossed_pivot_keys

    def _uncrossed_highs(self) -> list[VRZPivot]:
        if self._config.uncrossed_vrz_mode == "none":
            return self.high_pivots
        return [p for p in self.high_pivots if not self._is_crossed(p)]

    def _uncrossed_lows(self) -> list[VRZPivot]:
        if self._config.uncrossed_vrz_mode == "none":
            return self.low_pivots
        return [p for p in self.low_pivots if not self._is_crossed(p)]

    def _mark_crossed_by_candle(self, candle_5m: Candle) -> bool:
        """Mark any already-confirmed pivot crossed by this closed 5m candle."""
        mode = self._config.uncrossed_vrz_mode
        if mode == "none":
            return False
        changed = False
        for p in self.high_pivots:
            if self._is_crossed(p):
                continue
            hit = candle_5m.close > p.price if mode == "close" else candle_5m.high > p.price
            if hit:
                self._crossed_pivot_keys.add((p.kind, p.bar_index_30m))
                changed = True
        for p in self.low_pivots:
            if self._is_crossed(p):
                continue
            hit = candle_5m.close < p.price if mode == "close" else candle_5m.low < p.price
            if hit:
                self._crossed_pivot_keys.add((p.kind, p.bar_index_30m))
                changed = True
        return changed

    @property
    def bars_30m(self) -> list[HTFBar]:
        return self._resampler.bars_30m

    def update(self, candle_5m: Candle) -> list[VRZPivot]:
        """Feed one closed 5m candle and return any newly confirmed 30m VRZ pivots."""
        cur_day = candle_5m.timestamp.date()
        if self._current_day is not None and cur_day != self._current_day:
            self._intraday_highs_today = 0
            self._intraday_lows_today = 0
            if self._config.vrz_keep_intraday_additions:
                self._rebuild_active_zones_from_latest()
        self._current_day = cur_day

        # First mark existing confirmed pivots that this closed candle just crossed.
        crossed_any = self._mark_crossed_by_candle(candle_5m)
        self._resampler.update(candle_5m)
        newly_confirmed: list[VRZPivot] = []
        bars = self._resampler.bars_30m
        d = self._config.vrz_fractal_depth

        while self._last_processed_30m_count < len(bars):
            k = self._last_processed_30m_count
            self._last_processed_30m_count += 1
            mid = k - d
            if mid < d:
                continue

            center = bars[mid]
            confirm_bar = bars[k]
            neighbors = [bars[mid - i] for i in range(1, d + 1)] + [
                bars[mid + i] for i in range(1, d + 1)
            ]

            is_vrz_low = self._is_vrz_low(center, neighbors)
            is_vrz_high = self._is_vrz_high(center, neighbors)

            if is_vrz_low:
                p_low = VRZPivot(
                    kind="low",
                    price=center.low,
                    candle_low=center.low,
                    candle_high=center.high,
                    pivot_open_time=center.timestamp,
                    pivot_close_time=center.close_time,
                    confirmed_at=confirm_bar.close_time,
                    bar_index_30m=mid,
                )
                self._record_pivot(p_low)
                newly_confirmed.append(p_low)

            if is_vrz_high:
                p_high = VRZPivot(
                    kind="high",
                    price=center.high,
                    candle_low=center.low,
                    candle_high=center.high,
                    pivot_open_time=center.timestamp,
                    pivot_close_time=center.close_time,
                    confirmed_at=confirm_bar.close_time,
                    bar_index_30m=mid,
                )
                self._record_pivot(p_high)
                newly_confirmed.append(p_high)

        if crossed_any and not newly_confirmed:
            self._rebuild_active_zones_from_latest()
        return newly_confirmed

    def _is_vrz_low(self, center: HTFBar, neighbors: list[HTFBar]) -> bool:
        """V-shaped Low: middle candle has lowest low among (2d + 1) candles."""
        if self._config.vrz_strict_inequality:
            return all(center.low < nb.low for nb in neighbors)
        return all(center.low <= nb.low for nb in neighbors)

    def _is_vrz_high(self, center: HTFBar, neighbors: list[HTFBar]) -> bool:
        """Inverse V-shaped High: middle candle has highest high among (2d + 1) candles.

        Note: In ssrn-5851462.pdf p. 20, the printed formula has a typo (`<`),
        while both p. 11 and the sentence below it on p. 20 explicitly state
        "the middle candle must have the highest high among all five candles."
        """
        if self._config.vrz_strict_inequality:
            return all(center.high > nb.high for nb in neighbors)
        return all(center.high >= nb.high for nb in neighbors)

    def _record_pivot(self, pivot: VRZPivot) -> None:
        if self._config.vrz_alternate_pivots and self.pivots and self.pivots[-1].kind == pivot.kind:
            prev = self.pivots[-1]
            if pivot.kind == "high":
                if pivot.price > prev.price:
                    self.pivots[-1] = pivot
                    self.high_pivots[-1] = pivot
                    self.latest_high_pivot = pivot
                    self._rebuild_active_zones(pivot)
                return
            if pivot.price < prev.price:
                self.pivots[-1] = pivot
                self.low_pivots[-1] = pivot
                self.latest_low_pivot = pivot
                self._rebuild_active_zones(pivot)
            return

        self.pivots.append(pivot)
        if pivot.kind == "high":
            self.high_pivots.append(pivot)
            self.latest_high_pivot = pivot
            self._intraday_highs_today += 1
        else:
            self.low_pivots.append(pivot)
            self.latest_low_pivot = pivot
            self._intraday_lows_today += 1
        self._rebuild_active_zones(pivot)

    def _next_zone_id(self, prefix: Literal["VRZ", "VRZH", "VRZL"]) -> str:
        self._zone_counter += 1
        return f"{prefix}_{self._zone_counter}"

    def _select_recent_pivots(self, pivots: list[VRZPivot], n: int) -> list[VRZPivot]:
        """Select up to n most recent pivots, cancelling older ones that are too close."""
        min_sp = self._config.vrz_min_pivot_spacing_pct
        if min_sp is None or min_sp <= 0:
            return pivots[-n:]
        chosen: list[VRZPivot] = []
        for p in reversed(pivots):
            if any(abs(p.price - c.price) / c.price < min_sp for c in chosen if c.price > 0):
                continue
            chosen.append(p)
            if len(chosen) >= n:
                break
        chosen.reverse()
        return chosen

    def _rebuild_active_zones(self, new_pivot: VRZPivot) -> None:
        mode = self._config.vrz_zone_mode

        if mode == "pivot_pair":
            # Active VRZ band bounded by the latest confirmed VRZ Low and VRZ High.
            if self.latest_high_pivot is None or self.latest_low_pivot is None:
                self.active_zones = []
                return
            lo = self.latest_low_pivot.price
            hi = self.latest_high_pivot.price
            if lo >= hi:
                # Degenerate inverted pair: wait for a clean [low < high] zone.
                self.active_zones = []
                return
            zone = VRZZone(
                zone_id=self._next_zone_id("VRZ"),
                low=lo,
                high=hi,
                formed_at=new_pivot.confirmed_at,
                high_pivot_time=self.latest_high_pivot.pivot_open_time,
                low_pivot_time=self.latest_low_pivot.pivot_open_time,
            )
            self.active_zones = [zone]
            return

        if mode == "middle_candle":
            # Track the latest high-pivot candle band and latest low-pivot candle band.
            zones: list[VRZZone] = []
            if self.latest_low_pivot is not None:
                p = self.latest_low_pivot
                zones.append(
                    VRZZone(
                        zone_id=f"VRZL_{p.bar_index_30m}",
                        low=p.candle_low,
                        high=p.candle_high,
                        formed_at=p.confirmed_at,
                        high_pivot_time=None,
                        low_pivot_time=p.pivot_open_time,
                    )
                )
            if self.latest_high_pivot is not None:
                p = self.latest_high_pivot
                zones.append(
                    VRZZone(
                        zone_id=f"VRZH_{p.bar_index_30m}",
                        low=p.candle_low,
                        high=p.candle_high,
                        formed_at=p.confirmed_at,
                        high_pivot_time=p.pivot_open_time,
                        low_pivot_time=None,
                    )
                )
            self.active_zones = zones
            return

        if mode == "pct_band":
            pct = self._config.vrz_band_pct
            zones = []
            if self.latest_low_pivot is not None:
                p = self.latest_low_pivot
                half = p.price * pct
                zones.append(
                    VRZZone(
                        zone_id=f"VRZL_{p.bar_index_30m}",
                        low=p.price - half,
                        high=p.price + half,
                        formed_at=p.confirmed_at,
                        high_pivot_time=None,
                        low_pivot_time=p.pivot_open_time,
                    )
                )
            if self.latest_high_pivot is not None:
                p = self.latest_high_pivot
                half = p.price * pct
                zones.append(
                    VRZZone(
                        zone_id=f"VRZH_{p.bar_index_30m}",
                        low=p.price - half,
                        high=p.price + half,
                        formed_at=p.confirmed_at,
                        high_pivot_time=p.pivot_open_time,
                        low_pivot_time=None,
                    )
                )
            self.active_zones = zones
            return

        if mode == "multi_pivot":
            base_n = max(1, self._config.vrz_pool_size)
            n_hi = base_n + (self._intraday_highs_today if self._config.vrz_keep_intraday_additions else 0)
            n_lo = base_n + (self._intraday_lows_today if self._config.vrz_keep_intraday_additions else 0)
            all_highs = self._uncrossed_highs()
            all_lows = self._uncrossed_lows()
            recent_highs = self._select_recent_pivots(all_highs, n_hi)
            recent_lows = self._select_recent_pivots(all_lows, n_lo)
            zones = []
            src_lows = recent_lows if self._config.vrz_pair_within_pool_only else all_lows
            src_highs = recent_highs if self._config.vrz_pair_within_pool_only else all_highs
            # Each recent VRZ High paired with nearest VRZ Low below it
            for hp in recent_highs:
                below = [lp for lp in src_lows if lp.price < hp.price]
                if not below:
                    continue
                nearest_lo = max(below, key=lambda lp: lp.price)
                zones.append(
                    VRZZone(
                        zone_id=f"VRZH_{hp.bar_index_30m}",
                        low=nearest_lo.price,
                        high=hp.price,
                        formed_at=hp.confirmed_at,
                        high_pivot_time=hp.pivot_open_time,
                        low_pivot_time=nearest_lo.pivot_open_time,
                    )
                )
            # Each recent VRZ Low paired with nearest VRZ High above it
            for lp in recent_lows:
                above = [hp for hp in src_highs if hp.price > lp.price]
                if not above:
                    continue
                nearest_hi = min(above, key=lambda hp: hp.price)
                zones.append(
                    VRZZone(
                        zone_id=f"VRZL_{lp.bar_index_30m}",
                        low=lp.price,
                        high=nearest_hi.price,
                        formed_at=lp.confirmed_at,
                        high_pivot_time=nearest_hi.pivot_open_time,
                        low_pivot_time=lp.pivot_open_time,
                    )
                )
            self.active_zones = zones
            return

        raise ValueError(f"Unknown vrz_zone_mode: {mode!r}")

    def _rebuild_active_zones_from_latest(self) -> None:
        if self._config.vrz_zone_mode == "multi_pivot":
            if self.pivots:
                self._rebuild_active_zones(self.pivots[-1])
        else:
            uh = self._uncrossed_highs()
            ul = self._uncrossed_lows()
            self.latest_high_pivot = uh[-1] if uh else None
            self.latest_low_pivot = ul[-1] if ul else None
            if self.pivots:
                self._rebuild_active_zones(self.pivots[-1])

    def find_prev_pivot_target(
        self,
        direction: Literal["LONG", "SHORT"],
        entry_price: float,
        min_target_pct: float,
    ) -> float | None:
        """Return nearest confirmed active-pool 30m VRZ pivot >= min_target_pct from entry.

        Uses only the recent ``vrz_pool_size`` confirmed pivots (when ``multi_pivot``
        is active) so stale crossed pivots from days/weeks ago are never picked.
        """
        n = max(1, self._config.vrz_pool_size) if self._config.vrz_zone_mode == "multi_pivot" else None
        if direction == "LONG":
            all_h = self._uncrossed_highs()
            pool = self._select_recent_pivots(all_h, n) if n is not None else all_h
            min_price = entry_price * (1.0 + min_target_pct)
            cands = [hp.price for hp in pool if hp.price >= min_price]
            return min(cands) if cands else None
        all_l = self._uncrossed_lows()
        pool = self._select_recent_pivots(all_l, n) if n is not None else all_l
        max_price = entry_price * (1.0 - min_target_pct)
        cands = [lp.price for lp in pool if lp.price <= max_price]
        return max(cands) if cands else None

    def get_trend_state(self) -> TrendState:
        """Causal HH/HL vs LH/LL swing structure using confirmed 30m VRZ pivots (Sec. 17.1)."""
        if len(self.high_pivots) < 2 or len(self.low_pivots) < 2:
            return "RANGING"
        h1, h2 = self.high_pivots[-2].price, self.high_pivots[-1].price
        l1, l2 = self.low_pivots[-2].price, self.low_pivots[-1].price
        if h2 > h1 and l2 > l1:
            return "UPTREND"
        if h2 < h1 and l2 < l1:
            return "DOWNTREND"
        return "RANGING"
