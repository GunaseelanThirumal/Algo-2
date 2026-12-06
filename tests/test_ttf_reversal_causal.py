"""Unit and real-data regression tests for the 5m Rules For Reversal TTF Engine."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from data_loader import load_symbol_5m_candles
from htf_sr import Candle, HTFLevel, HTFSREngine, SRState
from ttf_reversal import ReversalScenario, TTFConfig, TTFReversalEngine

IST = ZoneInfo("Asia/Kolkata")


def _make_sr_state(as_of: datetime, high_price: float | None = None, low_price: float | None = None) -> SRState:
    hi = (
        (
            HTFLevel(
                kind="highest",
                price=high_price,
                pivot_time_30m=as_of - timedelta(days=1),
                pivot_time_2h=as_of - timedelta(days=1),
                confirmed_at=as_of,
                window_days_used=5,
            ),
        )
        if high_price is not None
        else ()
    )
    lo = (
        (
            HTFLevel(
                kind="lowest",
                price=low_price,
                pivot_time_30m=as_of - timedelta(days=1),
                pivot_time_2h=as_of - timedelta(days=1),
                confirmed_at=as_of,
                window_days_used=5,
            ),
        )
        if low_price is not None
        else ()
    )
    return SRState(as_of=as_of, highest_levels=hi, lowest_levels=lo)


def _c(ts: datetime, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(timestamp=ts, open=o, high=h, low=l, close=c, volume=100.0)


class TestTTFReversalEngine(unittest.TestCase):
    def test_scenario_1_2_3_and_rule1_1pct_filter(self) -> None:
        t0 = datetime(2026, 2, 26, 9, 15, tzinfo=IST)
        sr = _make_sr_state(t0 - timedelta(minutes=15), high_price=1000.0)

        # Seed a 5m lowest pivot at 980.0 (with 2L/2R completed before t0)
        seed = [
            _c(t0 - timedelta(minutes=30), 990, 991, 985, 988),
            _c(t0 - timedelta(minutes=25), 988, 989, 983, 986),
            _c(t0 - timedelta(minutes=20), 986, 987, 980, 984),  # 5m pivot low = 980
            _c(t0 - timedelta(minutes=15), 984, 988, 982, 987),
            _c(t0 - timedelta(minutes=10), 987, 992, 985, 991),
        ]

        # 1. Rule 1: Candle 1 breaks >= 1% above 1000.0 (>= 1010.0) -> ignored
        eng1 = TTFReversalEngine(sr)
        eng1.seed_history(seed)
        st1 = eng1.update(_c(t0, 995, 1010.5, 994, 998))
        self.assertEqual(len(st1.new_signals), 0)
        self.assertEqual(len(st1.ignored_touches), 1)
        self.assertEqual(st1.ignored_touches[0][2], "candle_1_broke_1pct_above")

        # 2. Scenario 1: Candle 1 breaks 1000 (< 1%), changes colour from green prev candle, closes red below 1000
        eng_s1 = TTFReversalEngine(sr)
        eng_s1.seed_history(seed)  # last seed bar is green (987 -> 991)
        st_s1 = eng_s1.update(_c(t0, 996, 1002, 993, 994))
        self.assertEqual(len(st_s1.new_signals), 1)
        self.assertEqual(st_s1.new_signals[0].scenario, ReversalScenario.SCENARIO_1)
        self.assertEqual(st_s1.new_signals[0].target_price, 980.0)

        # 2b. V2 colour-change check: if previous candle is already red, red Candle 1 is NOT Scenario 1
        seed_red = list(seed)
        seed_red[-1] = _c(t0 - timedelta(minutes=10), 993, 994, 985, 991)
        eng_s1_red = TTFReversalEngine(sr)
        eng_s1_red.seed_history(seed_red)
        st_s1_red = eng_s1_red.update(_c(t0, 996, 1002, 993, 994))
        self.assertEqual(len(st_s1_red.new_signals), 0)

        # 3. Scenario 2: Candle 1 touches & closes bullish, Candle 2 reverses bearish below 1000
        eng_s2 = TTFReversalEngine(sr)
        eng_s2.seed_history(seed)
        s2_1 = eng_s2.update(_c(t0, 995, 1003, 995, 1001))
        self.assertEqual(len(s2_1.new_signals), 0)
        self.assertEqual(s2_1.active_trackers[0].status, "watching_c2")
        s2_2 = eng_s2.update(_c(t0 + timedelta(minutes=5), 1001, 1012, 997, 998))  # >1% on C2 still eligible!
        self.assertEqual(len(s2_2.new_signals), 1)
        self.assertEqual(s2_2.new_signals[0].scenario, ReversalScenario.SCENARIO_2)
        self.assertEqual(s2_2.new_signals[0].target_price, 980.0)

        # 4. Scenario 3: C1 touches, C2 continues >1% above 1000, C3 reverses below 1000
        eng_s3 = TTFReversalEngine(sr)
        eng_s3.seed_history(seed)
        eng_s3.update(_c(t0, 995, 1002, 995, 1001))
        s3_2 = eng_s3.update(_c(t0 + timedelta(minutes=5), 1001, 1015, 1000, 1012))  # >1% on C2
        self.assertEqual(s3_2.active_trackers[0].status, "watching_c3")
        s3_3 = eng_s3.update(_c(t0 + timedelta(minutes=10), 1012, 1013, 996, 997))
        self.assertEqual(len(s3_3.new_signals), 1)
        self.assertEqual(s3_3.new_signals[0].scenario, ReversalScenario.SCENARIO_3)
        self.assertEqual(s3_3.new_signals[0].target_price, 980.0)

        # 5. require_full_htf_levels=True skips TD when TD-1 lacks 3 Highest + 3 Lowest
        eng_full = TTFReversalEngine(sr, config=TTFConfig(require_full_htf_levels=True))
        eng_full.seed_history(seed)
        st_full = eng_full.update(_c(t0, 996, 1002, 993, 994))
        self.assertEqual(len(st_full.new_signals), 0)

    def test_360one_feb26_2026_regression(self) -> None:
        """Verify 360ONE on 2026-02-26 detects H3=1142.00 touch at 09:20, S2 at 09:25, Target=1125.70."""
        data_root = Path(r"C:\Guna\Antigravity\Algo-2\Data")
        if not data_root.exists():
            self.skipTest("Dataset folder not present")

        pre_candles = load_symbol_5m_candles(
            data_root=data_root,
            symbol="360ONE",
            years=[2026],
            start="2026-01-01",
            end="2026-02-25 15:30:00",
        )
        day_candles = load_symbol_5m_candles(
            data_root=data_root,
            symbol="360ONE",
            years=[2026],
            start="2026-02-26 09:15:00",
            end="2026-02-26 15:30:00",
        )

        # T-1 EOD HTF S&R engine
        htf_state = HTFSREngine.compute_latest(pre_candles)
        self.assertEqual([round(lv.price, 2) for lv in htf_state.highest_levels], [1170.30, 1146.80, 1142.00])

        # Day T Reversal TTF engine seeded with T-1 5m history
        ttf = TTFReversalEngine(htf_levels=htf_state)
        ttf.seed_history(pre_candles[-75:])
        day_states = ttf.process_day(day_candles)

        signals = [sig for st in day_states for sig in st.new_signals]
        self.assertTrue(any(
            s.level.price == 1142.00
            and s.scenario == ReversalScenario.SCENARIO_2
            and s.touch_time == datetime(2026, 2, 26, 9, 20, tzinfo=IST)
            and s.reversal_time == datetime(2026, 2, 26, 9, 25, tzinfo=IST)
            and s.target_price == 1125.70
            and s.target_pivot_time == datetime(2026, 2, 25, 14, 50, tzinfo=IST)
            for s in signals
        ), f"Expected 360ONE 09:25 signal not found in {signals}")


if __name__ == "__main__":
    unittest.main()
