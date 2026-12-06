"""Unit tests for Core HTF S&R Engine rules and strict zero-lookahead behavior."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from data_loader import load_symbol_5m_candles
from htf_sr import Candle, HTFSREngine, HTFSRConfig, UncrossedMode

IST = ZoneInfo("Asia/Kolkata")


def _make_day_5m(
    day: datetime,
    bar_overrides: dict[str, tuple[float, float, float, float]] | None = None,
    base_price: float = 1000.0,
) -> list[Candle]:
    """Generate a full 75-bar NSE 5m session (09:15..15:25)."""
    bar_overrides = bar_overrides or {}
    candles: list[Candle] = []
    cur = day.replace(hour=9, minute=15, second=0, microsecond=0, tzinfo=IST)
    for _ in range(75):
        key = cur.strftime("%H:%M")
        if key in bar_overrides:
            o, h, l, c = bar_overrides[key]
        else:
            o, h, l, c = base_price, base_price + 1.0, base_price - 1.0, base_price
        candles.append(Candle(timestamp=cur, open=o, high=h, low=l, close=c, volume=100.0))
        cur += timedelta(minutes=5)
    return candles


def _make_day_from_2h_targets(
    day: datetime,
    highs_2h: list[float],
    lows_2h: list[float],
    pivot_30m_slot_in_2h: int = 1,
) -> list[Candle]:
    """Generate a 75-bar day whose four 2h bars hit exact highs/lows on a chosen 30m slot."""
    assert len(highs_2h) == 4 and len(lows_2h) == 4
    candles: list[Candle] = []
    cur = day.replace(hour=9, minute=15, second=0, microsecond=0, tzinfo=IST)
    for idx in range(75):
        mins = idx * 5
        b2h = mins // 120
        b30_in_2h = (mins % 120) // 30
        b5_in_30 = (mins % 30) // 5
        mid = (highs_2h[b2h] + lows_2h[b2h]) / 2.0
        # Keep non-target 30m slots comfortably inside the 2h bar so only the target
        # 30m slot achieves the 2h extreme and forms a 30m 2L/2R fractal.
        if b2h == 3:
            # 15:15..15:25 has only one 30m slot (0)
            hi = highs_2h[b2h] if b5_in_30 == 1 else mid + 0.5
            lo = lows_2h[b2h] if b5_in_30 == 1 else mid - 0.5
        elif b30_in_2h == pivot_30m_slot_in_2h and b5_in_30 == 2:
            hi = highs_2h[b2h]
            lo = lows_2h[b2h]
        else:
            hi = mid + 0.5
            lo = mid - 0.5
        candles.append(Candle(timestamp=cur, open=mid, high=hi, low=lo, close=mid, volume=100.0))
        cur += timedelta(minutes=5)
    return candles


class TestHTFSREngine(unittest.TestCase):
    def test_resampler_eod_bar_counts_and_close_timing(self) -> None:
        day = datetime(2026, 1, 5)
        candles = _make_day_5m(day)
        engine = HTFSREngine()
        states = engine.process_stream(candles)

        # At 09:40 close (index 5), first 30m bar (09:15-09:45) closes.
        self.assertEqual(states[4].completed_30m_count, 0)
        self.assertEqual(states[5].completed_30m_count, 1)

        # At 11:10 close (index 23), first 2h bar (09:15-11:15) closes.
        self.assertEqual(states[22].completed_2h_count, 0)
        self.assertEqual(states[23].completed_2h_count, 1)

        # Full day produces 13 30m bars and 4 2h bars (including 15:15-15:30).
        self.assertEqual(states[-1].completed_30m_count, 13)
        self.assertEqual(states[-1].completed_2h_count, 4)

    def test_zero_lookahead_pivot_confirmation_delay(self) -> None:
        """A 2h/30m pivot at 2h bar j must not appear until 2h bar j+2 closes."""
        # Build 3 days = 12 2h bars.
        # Day 1 2h bars: [100, 110, 120, 105] -> bar index 2 (13:15) is 120, needs bars 3 & 4!
        # Wait: bar 4 is Day 2 09:15-11:15 (closes at 11:15 on Day 2).
        d1 = datetime(2026, 1, 5)
        d2 = datetime(2026, 1, 6)
        d3 = datetime(2026, 1, 7)

        c1 = _make_day_from_2h_targets(d1, [100, 110, 150, 115], [90, 95, 92, 96], pivot_30m_slot_in_2h=2)
        c2 = _make_day_from_2h_targets(d2, [105, 102, 130, 108], [94, 93, 91, 95], pivot_30m_slot_in_2h=2)
        c3 = _make_day_from_2h_targets(d3, [101, 100, 99, 98], [97, 96, 98, 99], pivot_30m_slot_in_2h=2)

        all_candles = c1 + c2 + c3
        engine = HTFSREngine()
        states = engine.process_stream(all_candles)

        # 2h bar index 2 (d1 13:15, high=150) has j+1 = d1 15:15 (index 3) and j+2 = d2 09:15 (index 4).
        # Bar index 4 closes at d2 11:10 5m bar close -> index 75 + 23 = 98.
        idx_before = 75 + 22  # d2 11:05
        idx_at_close = 75 + 23  # d2 11:10 (2h bar closes at 11:15)
        self.assertEqual([lv.price for lv in states[idx_before].highest_levels], [])
        self.assertEqual([lv.price for lv in states[idx_at_close].highest_levels], [150.0])

    def test_staircase_window_expansion_and_proximity_dedup(self) -> None:
        """Verify descending highs, ascending lows, 0.25% dedup, and +5-day window expansion."""
        # Create 8 trading days so a 3rd level sits outside the first 5 trading days (days 6-8).
        base_day = datetime(2026, 1, 1)
        # Trading days 0..7 (chronological oldest -> newest):
        # Highest peaks (2h bar 1 = 11:15..13:15 on selected days) must descend left-to-right:
        # Day 0: 1200 (8 days from end -> forces window expansion from 5 to 10 days!)
        # Day 4: 1100
        # Day 5: 1002.0 and Day 6: 1000.0 -> within 0.25% -> keep 1002.0, delete 1000.0!
        candles: list[Candle] = []
        day_highs = {
            0: [1050, 1060, 1200, 1040],
            1: [1030, 1020, 1015, 1010],
            2: [1005, 1000, 995, 990],
            3: [985, 980, 975, 970],
            4: [965, 1100, 960, 955],
            5: [950, 1002.0, 945, 940],
            6: [935, 1000.0, 930, 925],
            7: [920, 915, 910, 905],
        }
        day_lows = {
            0: [800, 790, 700, 820],   # Day 0 bar 2 low 700 (has 2 bars left, window=10)
            1: [825, 830, 835, 840],
            2: [845, 850, 855, 860],
            3: [865, 780, 870, 875],   # Day 3 low 780
            4: [880, 885, 890, 895],
            5: [890, 849.0, 895, 900], # 849 vs 850 on day 6 -> within 0.25% -> keep 849!
            6: [885, 850.0, 888, 890],
            7: [895, 892, 894, 896],
        }

        for d_idx in range(8):
            d = base_day + timedelta(days=d_idx)
            candles.extend(
                _make_day_from_2h_targets(
                    d,
                    highs_2h=day_highs[d_idx],
                    lows_2h=day_lows[d_idx],
                    pivot_30m_slot_in_2h=1,
                )
            )

        state = HTFSREngine.compute_latest(candles)
        self.assertEqual([lv.price for lv in state.highest_levels], [1200.0, 1100.0, 1002.0])
        self.assertEqual([lv.price for lv in state.lowest_levels], [700.0, 780.0, 849.0])
        self.assertEqual(state.window_days_highest, 10)
        self.assertEqual(state.window_days_lowest, 10)

    def test_zero_lookahead_equivalence_on_real_csv(self) -> None:
        """Streaming state at t must equal stateless compute_latest(candles[:t+1]) and ignore future."""
        data_root = Path(r"C:\Guna\Antigravity\Algo-2\Data")
        if not data_root.exists():
            self.skipTest("Dataset folder not present")

        candles = load_symbol_5m_candles(
            data_root=data_root,
            symbol="ABB",
            years=[2026],
            start="2026-01-01",
            end="2026-01-25",
        )
        self.assertGreater(len(candles), 500)

        engine = HTFSREngine()
        stream_states = engine.process_stream(candles)

        # Sample across multiple session boundaries, 30m/2h closes, and mid-day bars.
        checkpoints = [0, 74, 250, 450, 700, len(candles) - 100, len(candles) - 1]
        for idx in checkpoints:
            stateless = HTFSREngine.compute_latest(candles[: idx + 1])
            self.assertEqual(stream_states[idx], stateless)
            for lv in stream_states[idx].highest_levels + stream_states[idx].lowest_levels:
                self.assertLessEqual(lv.confirmed_at, stream_states[idx].as_of)

        # Future mutation invariance: wildly mutating bars after `split_idx` cannot alter state at `split_idx`.
        split_idx = 500
        mutated = list(candles)
        for j in range(split_idx + 1, len(mutated)):
            c = mutated[j]
            mutated[j] = Candle(
                timestamp=c.timestamp,
                open=c.open * 3.0,
                high=c.high * 3.5,
                low=c.low * 0.2,
                close=c.close * 3.0,
                volume=c.volume,
            )
        mutated_states = HTFSREngine().process_stream(mutated)
        self.assertEqual(mutated_states[split_idx], stream_states[split_idx])


if __name__ == "__main__":
    unittest.main()
