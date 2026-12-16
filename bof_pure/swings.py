"""Causal (zero-lookahead) 5-minute visual swing detectors for BOF_Pure targets.

Provides two volatility-aware methods designed to match human chart reading
without lookahead bias:
  1. ATR-Filtered ZigZag: locks in a swing high/low only once price reverses
     away by at least ``max(atr * atr_mult, extreme_price * min_pct)``.
  2. ATR-Prominent Fractal: requires a bar to be the highest/lowest in a
     ``(2 * depth + 1)`` window AND stand out above/below its neighbors by at
     least ``atr * atr_mult``.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from bof_pure.models import BOFPureConfig
from htf_sr.models import Candle


@dataclass(frozen=True, slots=True)
class Swing5mPivot:
    """A confirmed 5-minute swing high or low."""

    kind: Literal["high", "low"]
    price: float
    pivot_time: datetime
    confirmed_at: datetime
    bar_index: int


class _RollingATR:
    """Simple causal rolling ATR over closed 5m bars."""

    def __init__(self, period: int = 14) -> None:
        self._period = max(1, period)
        self._trs: deque[float] = deque(maxlen=self._period)
        self._prev_close: float | None = None
        self.value: float = 0.0

    def update(self, candle: Candle) -> float:
        if self._prev_close is None:
            tr = candle.high - candle.low
        else:
            tr = max(
                candle.high - candle.low,
                abs(candle.high - self._prev_close),
                abs(candle.low - self._prev_close),
            )
        self._prev_close = candle.close
        self._trs.append(tr)
        self.value = sum(self._trs) / len(self._trs)
        return self.value


class Causal5mSwingDetector:
    """Tracks confirmed, uncrossed 5m swing highs and lows without lookahead."""

    def __init__(self, config: BOFPureConfig) -> None:
        self._config = config
        self._atr = _RollingATR(period=config.swing_atr_period)
        self._bar_index = 0

        self.high_pivots: list[Swing5mPivot] = []
        self.low_pivots: list[Swing5mPivot] = []
        self._crossed_keys: set[tuple[str, int]] = set()

        # ZigZag state
        self._zz_trend: int = 0  # 0 = init, 1 = up, -1 = down
        self._zz_ext_price: float | None = None
        self._zz_ext_time: datetime | None = None
        self._zz_ext_idx: int = 0
        self._zz_hi_price: float | None = None
        self._zz_hi_time: datetime | None = None
        self._zz_hi_idx: int = 0
        self._zz_lo_price: float | None = None
        self._zz_lo_time: datetime | None = None
        self._zz_lo_idx: int = 0

        # ATR-Prominent Fractal rolling buffer
        self._depth = max(1, config.swing_fractal_depth)
        self._window: deque[tuple[int, Candle, float]] = deque(maxlen=2 * self._depth + 1)

    def update(self, candle: Candle) -> None:
        """Ingest one closed 5m candle. Newly confirmed swings apply to subsequent bars."""
        self._mark_crossed(candle)
        atr = self._atr.update(candle)
        idx = self._bar_index
        self._bar_index += 1

        if self._config.target_mode == "swing_5m_zigzag":
            self._update_zigzag(idx, candle, atr)
        elif self._config.target_mode == "swing_5m_atr_fractal":
            self._update_fractal(idx, candle, atr)

    def _mark_crossed(self, candle: Candle) -> None:
        for p in self.high_pivots:
            key = (p.kind, p.bar_index)
            if key not in self._crossed_keys and candle.high > p.price:
                self._crossed_keys.add(key)
        for p in self.low_pivots:
            key = (p.kind, p.bar_index)
            if key not in self._crossed_keys and candle.low < p.price:
                self._crossed_keys.add(key)

    def _threshold(self, ref_price: float, atr: float) -> float:
        return max(
            atr * self._config.swing_zigzag_atr_mult,
            ref_price * self._config.swing_zigzag_min_pct,
        )

    def _record(self, pivot: Swing5mPivot) -> None:
        if pivot.kind == "high":
            self.high_pivots.append(pivot)
        else:
            self.low_pivots.append(pivot)

    def _update_zigzag(self, idx: int, candle: Candle, atr: float) -> None:
        if self._zz_trend == 0:
            if self._zz_hi_price is None or candle.high >= self._zz_hi_price:
                self._zz_hi_price = candle.high
                self._zz_hi_time = candle.timestamp
                self._zz_hi_idx = idx
            if self._zz_lo_price is None or candle.low <= self._zz_lo_price:
                self._zz_lo_price = candle.low
                self._zz_lo_time = candle.timestamp
                self._zz_lo_idx = idx
            if self._zz_hi_price is not None and self._zz_lo_price is not None:
                thresh = self._threshold(candle.close, atr)
                if self._zz_hi_price - self._zz_lo_price >= thresh:
                    if self._zz_hi_idx > self._zz_lo_idx:
                        self._record(
                            Swing5mPivot("low", self._zz_lo_price, self._zz_lo_time, candle.timestamp, self._zz_lo_idx)  # type: ignore[arg-type]
                        )
                        self._zz_trend = 1
                        self._zz_ext_price = self._zz_hi_price
                        self._zz_ext_time = self._zz_hi_time
                        self._zz_ext_idx = self._zz_hi_idx
                    else:
                        self._record(
                            Swing5mPivot("high", self._zz_hi_price, self._zz_hi_time, candle.timestamp, self._zz_hi_idx)  # type: ignore[arg-type]
                        )
                        self._zz_trend = -1
                        self._zz_ext_price = self._zz_lo_price
                        self._zz_ext_time = self._zz_lo_time
                        self._zz_ext_idx = self._zz_lo_idx
            return

        if self._zz_trend == 1:
            assert self._zz_ext_price is not None and self._zz_ext_time is not None
            if candle.high >= self._zz_ext_price:
                self._zz_ext_price = candle.high
                self._zz_ext_time = candle.timestamp
                self._zz_ext_idx = idx
            elif self._zz_ext_price - candle.low >= self._threshold(self._zz_ext_price, atr):
                self._record(
                    Swing5mPivot("high", self._zz_ext_price, self._zz_ext_time, candle.timestamp, self._zz_ext_idx)
                )
                self._zz_trend = -1
                self._zz_ext_price = candle.low
                self._zz_ext_time = candle.timestamp
                self._zz_ext_idx = idx
        else:
            assert self._zz_ext_price is not None and self._zz_ext_time is not None
            if candle.low <= self._zz_ext_price:
                self._zz_ext_price = candle.low
                self._zz_ext_time = candle.timestamp
                self._zz_ext_idx = idx
            elif candle.high - self._zz_ext_price >= self._threshold(self._zz_ext_price, atr):
                self._record(
                    Swing5mPivot("low", self._zz_ext_price, self._zz_ext_time, candle.timestamp, self._zz_ext_idx)
                )
                self._zz_trend = 1
                self._zz_ext_price = candle.high
                self._zz_ext_time = candle.timestamp
                self._zz_ext_idx = idx

    def _update_fractal(self, idx: int, candle: Candle, atr: float) -> None:
        self._window.append((idx, candle, atr))
        if len(self._window) < 2 * self._depth + 1:
            return
        d = self._depth
        items = list(self._window)
        mid_idx, mid_bar, mid_atr = items[d]
        neighbors = [it[1] for i, it in enumerate(items) if i != d]
        min_prom = mid_atr * self._config.swing_fractal_atr_mult

        if all(mid_bar.high >= nb.high for nb in neighbors) and any(mid_bar.high > nb.high for nb in neighbors):
            avg_nb_high = sum(nb.high for nb in neighbors) / len(neighbors)
            if mid_bar.high - avg_nb_high >= min_prom:
                self._record(Swing5mPivot("high", mid_bar.high, mid_bar.timestamp, candle.timestamp, mid_idx))

        if all(mid_bar.low <= nb.low for nb in neighbors) and any(mid_bar.low < nb.low for nb in neighbors):
            avg_nb_low = sum(nb.low for nb in neighbors) / len(neighbors)
            if avg_nb_low - mid_bar.low >= min_prom:
                self._record(Swing5mPivot("low", mid_bar.low, mid_bar.timestamp, candle.timestamp, mid_idx))

    def _uncrossed(self, kind: Literal["high", "low"]) -> list[Swing5mPivot]:
        src = self.high_pivots if kind == "high" else self.low_pivots
        return [p for p in src if (p.kind, p.bar_index) not in self._crossed_keys]

    def find_target(
        self,
        direction: Literal["LONG", "SHORT"],
        entry_price: float,
        min_target_pct: float,
    ) -> float | None:
        """Return nearest uncrossed confirmed 5m swing >= min_target_pct from entry."""
        n = self._config.swing_pool_size
        if direction == "LONG":
            pool = self._uncrossed("high")
            if n is not None and n > 0:
                pool = pool[-n:]
            min_price = entry_price * (1.0 + min_target_pct)
            cands = [p.price for p in pool if p.price >= min_price]
            return min(cands) if cands else None
        pool = self._uncrossed("low")
        if n is not None and n > 0:
            pool = pool[-n:]
        max_price = entry_price * (1.0 - min_target_pct)
        cands = [p.price for p in pool if p.price <= max_price]
        return max(cands) if cands else None
