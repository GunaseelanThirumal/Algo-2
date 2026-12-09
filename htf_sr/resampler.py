"""Causal 5m -> 30m and 2h HTF resampler anchored at 09:15 IST."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .models import Candle


@dataclass(frozen=True, slots=True)
class HTFBar:
    """Completed higher-timeframe bar with its 2h bucket key for Step 4 mapping."""

    timestamp: datetime  # Bar open time
    close_time: datetime  # Nominal bar close time
    trading_date: date
    bucket_key: tuple[date, int]
    bucket_key_2h: tuple[date, int]
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(slots=True)
class _OpenBucket:
    timestamp: datetime
    close_time: datetime
    trading_date: date
    bucket_key: tuple[date, int]
    bucket_key_2h: tuple[date, int]
    open: float
    high: float
    low: float
    close: float
    volume: float

    def to_htf_bar(self) -> HTFBar:
        return HTFBar(
            timestamp=self.timestamp,
            close_time=self.close_time,
            trading_date=self.trading_date,
            bucket_key=self.bucket_key,
            bucket_key_2h=self.bucket_key_2h,
            open=self.open,
            high=self.high,
            low=self.low,
            close=self.close,
            volume=self.volume,
        )


class CausalHTFResampler:
    """Incrementally aggregates 5-minute candles into completed 30m and 2h bars.

    Zero lookahead: a bar is emitted to `bars_30m` / `bars_2h` only when its
    closing 5-minute candle has completed or when a later bucket begins.
    """

    def __init__(
        self,
        session_start_hour: int = 9,
        session_start_minute: int = 15,
        include_partial_eod_bar: bool = True,
        exclude_evening_sessions: bool = False,
        max_session_open_delay_minutes: int | None = None,
    ) -> None:
        self._session_start_time = time(session_start_hour, session_start_minute)
        self._regular_eod_time = time(15, 30)
        self._include_partial_eod_bar = include_partial_eod_bar
        self._exclude_evening_sessions = exclude_evening_sessions
        self._max_session_open_delay_minutes = max_session_open_delay_minutes

        self.bars_30m: list[HTFBar] = []
        self.bars_2h: list[HTFBar] = []
        self.completed_2h_index: dict[tuple[date, int], int] = {}
        self.trading_days: list[date] = []
        self.day_to_idx: dict[date, int] = {}

        self._day_anchors: dict[date, datetime] = {}
        self._skipped_days: set[date] = set()
        self._open_30m: _OpenBucket | None = None
        self._open_2h: _OpenBucket | None = None
        self._last_5m_ts: datetime | None = None

    @property
    def current_30m(self) -> HTFBar | None:
        """Currently forming (incomplete) 30m bar, if any."""
        return self._open_30m.to_htf_bar() if self._open_30m is not None else None

    @property
    def current_2h(self) -> HTFBar | None:
        """Currently forming (incomplete) 2h bar, if any."""
        return self._open_2h.to_htf_bar() if self._open_2h is not None else None

    def _get_session_anchor(self, ts: datetime) -> tuple[datetime, datetime | None]:
        d = ts.date()
        if d not in self._day_anchors:
            self.day_to_idx[d] = len(self.trading_days)
            self.trading_days.append(d)
            if ts.time() >= self._regular_eod_time:
                # Special evening session (e.g., Muhurat trading): anchor to first bar.
                self._day_anchors[d] = ts.replace(second=0, microsecond=0)
            else:
                self._day_anchors[d] = ts.replace(
                    hour=self._session_start_time.hour,
                    minute=self._session_start_time.minute,
                    second=0,
                    microsecond=0,
                )

        anchor = self._day_anchors[d]
        if anchor.time() < self._regular_eod_time:
            eod = anchor.replace(
                hour=self._regular_eod_time.hour,
                minute=self._regular_eod_time.minute,
            )
        else:
            eod = None
        return anchor, eod

    def _compute_bucket_bounds(
        self, ts: datetime, period_minutes: int
    ) -> tuple[tuple[date, int], datetime, datetime]:
        anchor, eod = self._get_session_anchor(ts)
        delta_mins = int((ts - anchor).total_seconds() // 60)
        if delta_mins < 0:
            delta_mins = 0
        idx = delta_mins // period_minutes
        b_start = anchor + timedelta(minutes=idx * period_minutes)
        b_end = anchor + timedelta(minutes=(idx + 1) * period_minutes)
        if eod is not None and b_end > eod:
            b_end = eod
        return (ts.date(), idx), b_start, b_end

    def _flush_30m(self) -> None:
        if self._open_30m is None:
            return
        bar = self._open_30m.to_htf_bar()
        duration_mins = int((bar.close_time - bar.timestamp).total_seconds() // 60)
        if self._include_partial_eod_bar or duration_mins >= 30:
            self.bars_30m.append(bar)
        self._open_30m = None

    def _flush_2h(self) -> None:
        if self._open_2h is None:
            return
        bar = self._open_2h.to_htf_bar()
        duration_mins = int((bar.close_time - bar.timestamp).total_seconds() // 60)
        if self._include_partial_eod_bar or duration_mins >= 120:
            idx = len(self.bars_2h)
            self.bars_2h.append(bar)
            self.completed_2h_index[bar.bucket_key_2h] = idx
        self._open_2h = None

    def update(self, candle: Candle) -> None:
        """Ingest one closed 5-minute candle in strict chronological order."""
        ts = candle.timestamp
        if self._last_5m_ts is not None and ts <= self._last_5m_ts:
            raise ValueError(
                f"5m candles must be strictly chronological: got {ts} after {self._last_5m_ts}"
            )
        self._last_5m_ts = ts
        d = ts.date()

        if self._exclude_evening_sessions and ts.time() >= self._regular_eod_time:
            if self._open_30m is not None and self._open_30m.trading_date != d:
                self._flush_30m()
            if self._open_2h is not None and self._open_2h.trading_date != d:
                self._flush_2h()
            return

        if d in self._skipped_days:
            return

        if self._max_session_open_delay_minutes is not None and d not in self._day_anchors:
            nominal_open = ts.replace(
                hour=self._session_start_time.hour,
                minute=self._session_start_time.minute,
                second=0,
                microsecond=0,
            )
            if (ts - nominal_open).total_seconds() > self._max_session_open_delay_minutes * 60:
                if self._open_30m is not None:
                    self._flush_30m()
                if self._open_2h is not None:
                    self._flush_2h()
                self._skipped_days.add(d)
                return

        bar_close_ts = ts + timedelta(minutes=5)

        key_30m, start_30m, end_30m = self._compute_bucket_bounds(ts, 30)
        key_2h, start_2h, end_2h = self._compute_bucket_bounds(ts, 120)

        # Flush prior open buckets if a new bucket has started (handles gaps/early closes).
        if self._open_30m is not None and self._open_30m.bucket_key != key_30m:
            self._flush_30m()
        if self._open_2h is not None and self._open_2h.bucket_key != key_2h:
            self._flush_2h()

        # Update or open 30m bucket.
        if self._open_30m is None:
            self._open_30m = _OpenBucket(
                timestamp=start_30m,
                close_time=end_30m,
                trading_date=ts.date(),
                bucket_key=key_30m,
                bucket_key_2h=key_2h,
                open=candle.open,
                high=candle.high,
                low=candle.low,
                close=candle.close,
                volume=candle.volume,
            )
        else:
            self._open_30m.high = max(self._open_30m.high, candle.high)
            self._open_30m.low = min(self._open_30m.low, candle.low)
            self._open_30m.close = candle.close
            self._open_30m.volume += candle.volume

        # Update or open 2h bucket.
        if self._open_2h is None:
            self._open_2h = _OpenBucket(
                timestamp=start_2h,
                close_time=end_2h,
                trading_date=ts.date(),
                bucket_key=key_2h,
                bucket_key_2h=key_2h,
                open=candle.open,
                high=candle.high,
                low=candle.low,
                close=candle.close,
                volume=candle.volume,
            )
        else:
            self._open_2h.high = max(self._open_2h.high, candle.high)
            self._open_2h.low = min(self._open_2h.low, candle.low)
            self._open_2h.close = candle.close
            self._open_2h.volume += candle.volume

        # Close buckets immediately when their closing 5m bar finishes.
        if bar_close_ts >= end_30m:
            self._flush_30m()
        if bar_close_ts >= end_2h:
            self._flush_2h()
