"""Unit and zero-lookahead tests for the pure SSRN-5851462 BOF package."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from bof_pure import BOFPureConfig, BOFPureEngine, CausalVRZDetector, compute_bof_metrics
from htf_sr.models import Candle

IST = ZoneInfo("Asia/Kolkata")


def _make_30m_as_5m(start: datetime, o: float, h: float, l: float, c: float) -> list[Candle]:
    """Build 6 x 5m candles forming one exact 30m OHLC bar."""
    bars: list[Candle] = []
    for i in range(6):
        ts = start + timedelta(minutes=5 * i)
        if i == 0:
            bars.append(Candle(ts, o, max(o, c), min(o, c), c))
        elif i == 1:
            bars.append(Candle(ts, c, h, c, c))
        elif i == 2:
            bars.append(Candle(ts, c, c, l, c))
        else:
            bars.append(Candle(ts, c, c, c, c))
    return bars


def _seed_vrz_pair_candles() -> tuple[list[Candle], datetime]:
    """Create 30m bars confirming a VRZ Low=90 and VRZ High=110 on Day 1.

    30m bars (Day 1):
      09:15: H=102, L=98
      09:45: H=101, L=95
      10:15: H=100, L=90  <-- VRZ Low = 90 (confirmed at 11:45 when 11:15 bar closes)
      10:45: H=103, L=94
      11:15: H=106, L=97
      11:45: H=110, L=101 <-- VRZ High = 110 (confirmed at 13:15 when 12:45 bar closes)
      12:15: H=108, L=100
      12:45: H=105, L=99
    """
    d1 = datetime(2026, 1, 2, 9, 15, tzinfo=IST)
    ohlcs = [
        (100, 102, 98, 99),
        (99, 101, 95, 96),
        (96, 100, 90, 98),  # VRZ Low = 90
        (98, 103, 94, 102),
        (102, 106, 97, 105),
        (105, 110, 101, 107),  # VRZ High = 110
        (107, 108, 100, 103),
        (103, 105, 99, 102),
    ]
    candles: list[Candle] = []
    for idx, (o, h, l, c) in enumerate(ohlcs):
        candles.extend(_make_30m_as_5m(d1 + timedelta(minutes=30 * idx), o, h, l, c))
    next_ts = d1 + timedelta(minutes=30 * len(ohlcs))  # 13:15
    return candles, next_ts


class TestBOFPureCausal(unittest.TestCase):
    def test_vrz_causal_confirmation_timing(self) -> None:
        cfg = BOFPureConfig(vrz_fractal_depth=2, vrz_zone_mode="pivot_pair")
        det = CausalVRZDetector(cfg)
        candles, _ = _seed_vrz_pair_candles()

        # First 4 complete 30m bars (24 x 5m bars) -> VRZ Low NOT confirmed yet
        for c in candles[:24]:
            det.update(c)
        self.assertEqual(det.low_pivots, [])
        self.assertEqual(det.high_pivots, [])

        # 5th 30m bar (bars 24..29) -> VRZ Low=90 confirms only on its final 5m bar
        for c in candles[24:29]:
            det.update(c)
        self.assertEqual(det.low_pivots, [])
        det.update(candles[29])
        self.assertEqual(len(det.low_pivots), 1)
        self.assertEqual(det.low_pivots[0].price, 90.0)
        self.assertEqual(det.active_zones, [])

        # Remaining bars through 8th 30m bar -> VRZ High=110 confirms at bar 47
        for c in candles[30:47]:
            det.update(c)
        self.assertEqual(det.high_pivots, [])
        det.update(candles[47])
        self.assertEqual(len(det.high_pivots), 1)
        self.assertEqual(det.high_pivots[0].price, 110.0)
        self.assertEqual(len(det.active_zones), 1)
        self.assertEqual(det.active_zones[0].low, 90.0)
        self.assertEqual(det.active_zones[0].high, 110.0)

    def test_short_bof_full_lifecycle_next_open_3r_target(self) -> None:
        seed, t = _seed_vrz_pair_candles()
        cfg = BOFPureConfig(
            vrz_zone_mode="pivot_pair",
            entry_fill_mode="next_open",
            sl_anchor="failure_candle",
            reward_r_multiple=3.0,
            fixed_money_risk=1000.0,
        )
        # 13:15: prev close inside VRZ [90, 110]
        # 13:20: upside breakout close=112 > 110, low=109
        # 13:25: failure candle close=107 (<110, >90, <109), high=113
        # 13:30: next_open entry at 107.0; SL=113.0 -> R=6.0 -> Target=89.0; qty=floor(1000/6)=166
        # 13:35: drops to low=88.5 -> TARGET hit at 89.0
        extra = [
            Candle(t, 102, 108, 101, 107),
            Candle(t + timedelta(minutes=5), 107, 113, 109, 112),
            Candle(t + timedelta(minutes=10), 112, 113, 106, 107),
            Candle(t + timedelta(minutes=15), 107, 108, 102, 103),
            Candle(t + timedelta(minutes=20), 103, 104, 88.5, 90),
        ]
        engine = BOFPureEngine("TEST", cfg)
        trades = engine.run(seed + extra)

        self.assertEqual(len(trades), 1)
        tr = trades[0]
        self.assertEqual(tr.direction, "SHORT")
        self.assertEqual(tr.entry_time, t + timedelta(minutes=15))
        self.assertAlmostEqual(tr.entry_price, 107.0)
        self.assertAlmostEqual(tr.sl_price, 113.0)
        self.assertAlmostEqual(tr.target_price, 89.0)
        self.assertAlmostEqual(tr.risk_per_share, 6.0)
        self.assertEqual(tr.quantity, 166)
        self.assertEqual(tr.exit_reason, "TARGET")
        self.assertAlmostEqual(tr.exit_price, 89.0)
        self.assertAlmostEqual(tr.r_multiple, 3.0)
        self.assertAlmostEqual(tr.pnl, 166 * 18.0)

        m = compute_bof_metrics(
            trades,
            total_breakouts=engine.total_breakouts,
            total_bof_signals=len(engine.signals),
        )
        self.assertAlmostEqual(m.p_bof, 1.0)
        self.assertAlmostEqual(m.expectancy_r, 3.0)

    def test_wick_only_breakout_and_missing_structure_break_rejected(self) -> None:
        seed, t = _seed_vrz_pair_candles()
        extra = [
            Candle(t, 102, 108, 101, 107),
            # Wick-only spike above 110 (close=109 <= 110) -> NOT a breakout
            Candle(t + timedelta(minutes=5), 107, 114, 106, 109),
            Candle(t + timedelta(minutes=10), 109, 109, 103, 104),
            # Genuine upside breakout: close=112 > 110, low=108
            Candle(t + timedelta(minutes=15), 104, 113, 108, 112),
            # Closes back inside VRZ (109 < 110), BUT fails structure break (109 >= 108)
            Candle(t + timedelta(minutes=20), 112, 112, 108.5, 109),
        ]
        engine = BOFPureEngine("TEST", BOFPureConfig(vrz_zone_mode="pivot_pair"))
        trades = engine.run(seed + extra)
        self.assertEqual(engine.total_breakouts, 1)
        self.assertEqual(trades, [])

    def test_one_bof_per_vrz_per_side(self) -> None:
        seed, t = _seed_vrz_pair_candles()
        extra = [
            Candle(t, 102, 108, 101, 107),
            Candle(t + timedelta(minutes=5), 107, 113, 109, 112),
            Candle(t + timedelta(minutes=10), 112, 113, 106, 107),
            # Hit SL quickly at 113.5 so trade slot frees up
            Candle(t + timedelta(minutes=15), 107, 113.5, 106, 108),
            # Second upside breakout & failure on SAME VRZ -> blocked
            Candle(t + timedelta(minutes=20), 108, 113, 109, 112),
            Candle(t + timedelta(minutes=25), 112, 113, 106, 107),
            Candle(t + timedelta(minutes=30), 107, 108, 100, 101),
        ]
        engine = BOFPureEngine("TEST", BOFPureConfig(max_bof_per_vrz_side=1))
        trades = engine.run(seed + extra)
        self.assertEqual(len(trades), 1)

    def test_long_bof_same_bar_conflict_is_sl_first(self) -> None:
        seed, t = _seed_vrz_pair_candles()
        extra = [
            Candle(t, 95, 96, 91, 92),
            Candle(t + timedelta(minutes=5), 92, 91, 87, 88),
            Candle(t + timedelta(minutes=10), 88, 93, 86, 92),
            # Entry at 92.0, SL=86.0 (R=6.0), Target=110.0; touches BOTH 85 and 112
            Candle(t + timedelta(minutes=15), 92, 112, 85, 100),
        ]
        engine = BOFPureEngine("TEST", BOFPureConfig(entry_fill_mode="next_open"))
        trades = engine.run(seed + extra)
        self.assertEqual(len(trades), 1)
        tr = trades[0]
        self.assertEqual(tr.direction, "LONG")
        self.assertTrue(tr.same_bar_conflict)
        self.assertEqual(tr.exit_reason, "SL")
        self.assertAlmostEqual(tr.exit_price, 86.0)
        self.assertAlmostEqual(tr.r_multiple, -1.0)

    def test_eod_1510_cutoff_blocks_new_entry(self) -> None:
        seed, _ = _seed_vrz_pair_candles()
        t = datetime(2026, 1, 2, 14, 55, tzinfo=IST)
        extra = [
            Candle(t, 102, 108, 101, 107),
            Candle(t + timedelta(minutes=5), 107, 113, 109, 112),  # 15:00 BO
            Candle(t + timedelta(minutes=10), 112, 113, 106, 107),  # 15:05 failure
            Candle(t + timedelta(minutes=15), 107, 108, 105, 106),  # 15:10 EOD cutoff
        ]
        engine = BOFPureEngine("TEST", BOFPureConfig(eod_time="15:10", entry_fill_mode="next_open"))
        trades = engine.run(seed + extra)
        self.assertEqual(trades, [])

    def test_optional_bem_filter(self) -> None:
        seed, t = _seed_vrz_pair_candles()
        extra = [
            Candle(t, 102, 108, 101, 107),
            Candle(t + timedelta(minutes=5), 107, 121, 109, 120),  # BEM=10 / 110 = 9.09%
            Candle(t + timedelta(minutes=10), 120, 121, 106, 107),
            Candle(t + timedelta(minutes=15), 107, 108, 100, 101),
        ]
        eng_open = BOFPureEngine("TEST", BOFPureConfig(max_bem_pct=None))
        self.assertEqual(len(eng_open.run(seed + extra)), 1)
        eng_bem = BOFPureEngine("TEST", BOFPureConfig(max_bem_pct=0.05))
        self.assertEqual(eng_bem.run(seed + extra), [])

    def test_optional_max_failure_range_pct_filter(self) -> None:
        seed, t = _seed_vrz_pair_candles()
        extra = [
            Candle(t, 102, 108, 101, 107),
            Candle(t + timedelta(minutes=5), 107, 113, 109, 112),
            # Failure candle range = 115 - 105 = 10; 10 / 107 = 9.35%
            Candle(t + timedelta(minutes=10), 112, 115, 105, 107),
            Candle(t + timedelta(minutes=15), 107, 108, 100, 101),
        ]
        eng_open = BOFPureEngine("TEST", BOFPureConfig(max_failure_range_pct=None))
        self.assertEqual(len(eng_open.run(seed + extra)), 1)
        eng_cap = BOFPureEngine("TEST", BOFPureConfig(max_failure_range_pct=0.05))
        self.assertEqual(eng_cap.run(seed + extra), [])

    def test_fail_no_beyond_bo_extreme_and_third_no_vrz_touch(self) -> None:
        seed, t = _seed_vrz_pair_candles()  # VRZ [90, 110]
        # Long BOF where failure candle pokes BELOW breakout low (86 < 87)
        long_poke = [
            Candle(t, 95, 96, 91, 92),
            Candle(t + timedelta(minutes=5), 92, 91, 87, 88),   # BO: low=87, high=91
            Candle(t + timedelta(minutes=10), 88, 93, 86, 92),  # FAIL: low=86 < 87
            Candle(t + timedelta(minutes=15), 92, 95, 91, 94),  # 3rd: low=91 > 90
            Candle(t + timedelta(minutes=20), 94, 96, 93, 95),
        ]
        self.assertEqual(len(BOFPureEngine("TEST", BOFPureConfig(require_fail_no_beyond_bo_extreme=False)).run(seed + long_poke)), 1)
        self.assertEqual(BOFPureEngine("TEST", BOFPureConfig(require_fail_no_beyond_bo_extreme=True)).run(seed + long_poke), [])

        # Long BOF where 3rd candle wick touches VRZ Low (89.5 <= 90)
        third_touch = [
            Candle(t, 95, 96, 91, 92),
            Candle(t + timedelta(minutes=5), 92, 91, 87, 88),
            Candle(t + timedelta(minutes=10), 88, 93, 87.5, 92),  # clean FAIL: low=87.5 >= 87
            Candle(t + timedelta(minutes=15), 92, 95, 89.5, 94),  # 3rd wick dips below 90!
            Candle(t + timedelta(minutes=20), 94, 96, 93, 95),
        ]
        cfg_3rd = BOFPureConfig(require_fail_no_beyond_bo_extreme=True, require_third_candle_confirm=True, require_third_candle_no_vrz_touch=False)
        self.assertEqual(len(BOFPureEngine("TEST", cfg_3rd).run(seed + third_touch)), 1)
        cfg_3rd_strict = BOFPureConfig(require_fail_no_beyond_bo_extreme=True, require_third_candle_confirm=True, require_third_candle_no_vrz_touch=True)
        self.assertEqual(BOFPureEngine("TEST", cfg_3rd_strict).run(seed + third_touch), [])

    def test_vrz_offset_mode_target_pct_and_min_vrz_width(self) -> None:
        seed, t = _seed_vrz_pair_candles()  # VRZ [90, 110], width = 20 / 90 = 22.2%
        extra = [
            Candle(t, 95, 96, 91, 92),
            Candle(t + timedelta(minutes=5), 92, 91, 87, 88),   # downside BO
            Candle(t + timedelta(minutes=10), 88, 93, 86, 92),  # failure back inside VRZ
            # Next bar pulls back down to touch Entry = 90 * 1.001 = 90.09 (low=90.05)
            Candle(t + timedelta(minutes=15), 92, 92, 90.05, 90.5),
            # Following bar rallies past Target = 90.09 * 1.01 = 90.9909
            Candle(t + timedelta(minutes=20), 90.5, 91.2, 90.4, 91.1),
        ]
        cfg = BOFPureConfig(
            execution_mode="vrz_offset",
            entry_offset_pct=0.001,
            sl_offset_pct=0.001,
            target_pct=0.01,
            min_vrz_width_pct=0.015,
        )
        trades = BOFPureEngine("TEST", cfg).run(seed + extra)
        self.assertEqual(len(trades), 1)
        tr = trades[0]
        self.assertEqual(tr.direction, "LONG")
        self.assertAlmostEqual(tr.entry_price, 90.0 * 1.001)
        self.assertAlmostEqual(tr.sl_price, 90.0 * 0.999)
        self.assertAlmostEqual(tr.target_price, 90.0 * 1.001 * 1.01)
        self.assertEqual(tr.exit_reason, "TARGET")

        # Unreasonably high min_vrz_width_pct blocks the trade (22.2% < 30%)
        cfg_block = BOFPureConfig(
            execution_mode="vrz_offset",
            entry_offset_pct=0.001,
            sl_offset_pct=0.001,
            target_pct=0.01,
            min_vrz_width_pct=0.30,
        )
        self.assertEqual(BOFPureEngine("TEST", cfg_block).run(seed + extra), [])

    def test_max_entry_wait_bars_timeout(self) -> None:
        seed, t = _seed_vrz_pair_candles()  # VRZ [90, 110]
        extra = [
            Candle(t, 95, 96, 91, 92),
            Candle(t + timedelta(minutes=5), 92, 91, 87, 88),
            Candle(t + timedelta(minutes=10), 88, 93, 86, 92),
        ]
        # 10 bars staying strictly above Entry = 90.09
        for i in range(1, 11):
            extra.append(Candle(t + timedelta(minutes=10 + 5 * i), 92, 93, 91, 92))
        # Bar 11 finally dips to 90.05 -> should fill ONLY if max_entry_wait_bars is None or > 10
        extra.append(Candle(t + timedelta(minutes=10 + 5 * 11), 92, 92, 90.05, 91))
        cfg_timeout = BOFPureConfig(execution_mode="vrz_offset", entry_offset_pct=0.001, sl_offset_pct=0.001, target_pct=0.01, max_entry_wait_bars=10)
        self.assertEqual(BOFPureEngine("TEST", cfg_timeout).run(seed + extra), [])
        cfg_unlimited = BOFPureConfig(execution_mode="vrz_offset", entry_offset_pct=0.001, sl_offset_pct=0.001, target_pct=0.01, max_entry_wait_bars=None)
        self.assertEqual(len(BOFPureEngine("TEST", cfg_unlimited).run(seed + extra)), 1)

    def test_multi_pivot_and_prev_pivot_target(self) -> None:
        seed, t = _seed_vrz_pair_candles()  # confirmed Low=90, High=110
        cfg = BOFPureConfig(
            vrz_zone_mode="multi_pivot",
            vrz_pool_size=3,
            target_mode="prev_pivot",
            min_target_pct=0.005,
            execution_mode="vrz_offset",
            entry_offset_pct=0.001,
            sl_offset_pct=0.001,
        )
        extra = [
            Candle(t, 95, 96, 91, 92),
            Candle(t + timedelta(minutes=5), 92, 91, 87, 88),
            Candle(t + timedelta(minutes=10), 88, 93, 86, 92),
            # Pull back to touch Entry = 90 * 1.001 = 90.09
            Candle(t + timedelta(minutes=15), 92, 92, 90.05, 91),
            # Rally to touch prev VRZ High target = 110.0
            Candle(t + timedelta(minutes=20), 91, 110.5, 91, 110.2),
        ]
        trades = BOFPureEngine("TEST", cfg).run(seed + extra)
        self.assertGreaterEqual(len(trades), 1)
        tr = trades[0]
        self.assertEqual(tr.direction, "LONG")
        self.assertAlmostEqual(tr.entry_price, 90.09)
        self.assertAlmostEqual(tr.target_price, 110.0)
        self.assertEqual(tr.exit_reason, "TARGET")

    def test_require_bo_close_beyond_prev_extreme(self) -> None:
        seed, t = _seed_vrz_pair_candles()  # VRZ [90, 110]
        # LONG BOF where prev candle low (87.5) < BO close (88.0) -> blocked when enabled
        long_case = [
            Candle(t, 95, 96, 87.5, 92),  # prev: low=87.5, close=92 >= 90
            Candle(t + timedelta(minutes=5), 92, 91, 87, 88),   # BO close=88 > 87.5
            Candle(t + timedelta(minutes=10), 88, 93, 86, 92),
            Candle(t + timedelta(minutes=15), 92, 94, 91, 93),
        ]
        self.assertEqual(len(BOFPureEngine("TEST", BOFPureConfig(require_bo_close_beyond_prev_extreme=False)).run(seed + long_case)), 1)
        self.assertEqual(BOFPureEngine("TEST", BOFPureConfig(require_bo_close_beyond_prev_extreme=True)).run(seed + long_case), [])

        # SHORT BOF where prev candle high (113.0) > BO close (112.0) -> blocked when enabled
        short_case = [
            Candle(t, 102, 113.0, 101, 107),  # prev: high=113.0, close=107 <= 110
            Candle(t + timedelta(minutes=5), 107, 113.5, 109, 112.0),  # BO close=112 < 113
            Candle(t + timedelta(minutes=10), 112, 114, 106, 107),
            Candle(t + timedelta(minutes=15), 107, 108, 104, 105),
        ]
        self.assertEqual(len(BOFPureEngine("TEST", BOFPureConfig(require_bo_close_beyond_prev_extreme=False)).run(seed + short_case)), 1)
        self.assertEqual(BOFPureEngine("TEST", BOFPureConfig(require_bo_close_beyond_prev_extreme=True)).run(seed + short_case), [])

    def test_block_rebreak_after_failed_bof_same_day(self) -> None:
        seed, t = _seed_vrz_pair_candles()  # VRZ [90, 110]
        seq = [
            # 1st upside BO that does NOT reverse (next bar stays above 110)
            Candle(t, 102, 108, 101, 107),
            Candle(t + timedelta(minutes=5), 107, 113, 109, 112),
            Candle(t + timedelta(minutes=10), 112, 115, 111, 114),
            # Drops back inside VRZ
            Candle(t + timedelta(minutes=15), 114, 114, 106, 107),
            # 2nd upside BO + valid failure SAME day -> blocked when flag enabled!
            Candle(t + timedelta(minutes=20), 107, 113, 109, 112),
            Candle(t + timedelta(minutes=25), 112, 113, 106, 107),
            Candle(t + timedelta(minutes=30), 107, 108, 102, 103),
        ]
        self.assertEqual(len(BOFPureEngine("TEST", BOFPureConfig(block_rebreak_after_failed_bof_same_day=False)).run(seed + seq)), 1)
        self.assertEqual(BOFPureEngine("TEST", BOFPureConfig(block_rebreak_after_failed_bof_same_day=True)).run(seed + seq), [])

    def test_min_bars_inside_before_bo(self) -> None:
        seed, t = _seed_vrz_pair_candles()  # VRZ [90, 110]
        # Start with a candle already above 110 at t+0, then drop inside for only 2 bars, then BO at t+15
        seq = [
            Candle(t, 115, 116, 111, 112),  # above 110 (fresh BO on 13:15 blocked by checking eval_start or starting above)
            Candle(t + timedelta(minutes=5), 112, 112, 106, 107),   # inside (1)
            Candle(t + timedelta(minutes=10), 107, 108, 105, 106),  # inside (2)
            Candle(t + timedelta(minutes=15), 106, 113, 109, 112),  # BO above 110 (low=109)
            Candle(t + timedelta(minutes=20), 112, 113, 104, 107),  # FAIL back inside & < 109
            Candle(t + timedelta(minutes=25), 107, 108, 102, 103),
        ]
        # Verify the 13:30 BO signal is allowed at N=2 and blocked at N=3
        e2 = BOFPureEngine("TEST", BOFPureConfig(min_bars_inside_before_bo=2, max_bof_per_vrz_side=2))
        e2.run(seed + seq)
        e3 = BOFPureEngine("TEST", BOFPureConfig(min_bars_inside_before_bo=3, max_bof_per_vrz_side=2))
        e3.run(seed + seq)
        self.assertIn(t + timedelta(minutes=15), {s.breakout_bar_time for s in e2.signals})
        self.assertNotIn(t + timedelta(minutes=15), {s.breakout_bar_time for s in e3.signals})

    def test_uncrossed_vrz_mode_drops_crossed_pivots(self) -> None:
        seed, t = _seed_vrz_pair_candles()  # VRZ Low=90, High=110
        # Price breaks above 110 (no reversal), returns inside, then breaks & fails again
        seq = [
            Candle(t, 102, 108, 101, 107),
            Candle(t + timedelta(minutes=5), 107, 113, 109, 112),   # closes > 110 (crosses!)
            Candle(t + timedelta(minutes=10), 112, 115, 111, 114),  # stays above
            Candle(t + timedelta(minutes=15), 114, 114, 106, 107),  # returns inside
            Candle(t + timedelta(minutes=20), 107, 113, 109, 112),  # 2nd BO
            Candle(t + timedelta(minutes=25), 112, 113, 104, 107),  # FAIL
            Candle(t + timedelta(minutes=30), 107, 108, 102, 103),
        ]
        # Default "none" allows the 2nd BO on the chewed-up pivot
        self.assertEqual(len(BOFPureEngine("TEST", BOFPureConfig(uncrossed_vrz_mode="none")).run(seed + seq)), 1)
        # "close" and "wick" permanently drop 110 after it's crossed -> 0 trades!
        self.assertEqual(BOFPureEngine("TEST", BOFPureConfig(uncrossed_vrz_mode="close")).run(seed + seq), [])
        self.assertEqual(BOFPureEngine("TEST", BOFPureConfig(uncrossed_vrz_mode="wick")).run(seed + seq), [])

    def test_max_pre_entry_target_progress_cancels_missed_takeoff(self) -> None:
        seed, t = _seed_vrz_pair_candles()  # VRZ Low=90, High=110
        # Entry = 90 * 1.001 = 90.09, Target = 90.09 * 1.01 = 90.9909, 50% mark = 90.54045
        seq = [
            Candle(t, 95, 96, 91, 92),
            Candle(t + timedelta(minutes=5), 92, 91, 87, 88),   # downside BO
            Candle(t + timedelta(minutes=10), 88, 93, 86, 92),  # FAIL back inside
            # Next bar stays above Entry (low=90.20 > 90.09) AND crosses 50% mark (high=90.80 >= 90.54)
            Candle(t + timedelta(minutes=15), 90.30, 90.80, 90.20, 90.70),
            # Following bar pulls back to Entry (90.05) -> MUST be cancelled when progress=0.50!
            Candle(t + timedelta(minutes=20), 90.70, 90.70, 90.05, 90.10),
        ]
        cfg_open = BOFPureConfig(execution_mode="vrz_offset", entry_offset_pct=0.001, sl_offset_pct=0.001, target_pct=0.01, max_entry_wait_bars=3, max_pre_entry_target_progress=None)
        self.assertEqual(len(BOFPureEngine("TEST", cfg_open).run(seed + seq)), 1)
        cfg_cancel = BOFPureConfig(execution_mode="vrz_offset", entry_offset_pct=0.001, sl_offset_pct=0.001, target_pct=0.01, max_entry_wait_bars=3, max_pre_entry_target_progress=0.50)
        self.assertEqual(BOFPureEngine("TEST", cfg_cancel).run(seed + seq), [])

    def test_pageind_gap_chop_acceptance_filters(self) -> None:
        seed, _ = _seed_vrz_pair_candles()  # VRZ [90, 110]
        # Next trading day opens GAP DOWN below 90 (O=88), chops across 90 twice, then BO -> FAIL
        d2 = datetime(2026, 1, 3, 9, 15, tzinfo=IST)
        seq = [
            Candle(d2, 88, 89, 80, 86),                              # 09:15 gap down (-2.22% outside), low=80 (excursion=10)
            Candle(d2 + timedelta(minutes=5), 86, 92, 85, 91),       # 09:20 cross #1 above 90
            Candle(d2 + timedelta(minutes=10), 91, 91, 87, 88),      # 09:25 cross #2 below 90
            Candle(d2 + timedelta(minutes=15), 88, 92, 88, 91),      # 09:30 cross #3 above 90
            Candle(d2 + timedelta(minutes=20), 91, 91, 87, 88),      # 09:35 BO below 90
            Candle(d2 + timedelta(minutes=25), 88, 93, 87, 92),      # 09:40 FAIL above 90
            Candle(d2 + timedelta(minutes=30), 92, 93, 91, 92),
        ]
        # Unfiltered allows it
        self.assertEqual(len(BOFPureEngine("TEST", BOFPureConfig()).run(seed + seq)), 1)
        # Opening gap outside VRZ (2.22% > 0.25%) blocks it
        self.assertEqual(BOFPureEngine("TEST", BOFPureConfig(max_opening_gap_outside_vrz_pct=0.0025)).run(seed + seq), [])
        # Line-cross count (3 crosses >= 2) blocks it
        self.assertEqual(BOFPureEngine("TEST", BOFPureConfig(max_line_crosses_today=2)).run(seed + seq), [])
        # Prior bars closed outside (2 bars > 1) blocks it
        self.assertEqual(BOFPureEngine("TEST", BOFPureConfig(max_prior_bars_outside_today=1)).run(seed + seq), [])
        # Prior excursion (10) >= 0.5 * target_dist (18) blocks it
        self.assertEqual(BOFPureEngine("TEST", BOFPureConfig(max_prior_excursion_target_ratio=0.50)).run(seed + seq), [])

    def test_prefix_invariance_zero_lookahead(self) -> None:
        seed, t = _seed_vrz_pair_candles()
        prefix = seed + [
            Candle(t, 102, 108, 101, 107),
            Candle(t + timedelta(minutes=5), 107, 113, 109, 112),
            Candle(t + timedelta(minutes=10), 112, 113, 106, 107),
            Candle(t + timedelta(minutes=15), 107, 108, 102, 103),
        ]
        suffix = [
            Candle(t + timedelta(minutes=20), 103, 120, 100, 118),
            Candle(t + timedelta(minutes=25), 118, 125, 115, 122),
        ]
        e1 = BOFPureEngine("TEST")
        e1.run(prefix)
        e2 = BOFPureEngine("TEST")
        e2.run(prefix + suffix)

        self.assertEqual(len(e1.signals), 1)
        self.assertEqual(len(e2.signals), 1)
        self.assertEqual(e1.signals[0], e2.signals[0])
        self.assertEqual(e1.trades[0].entry_time, e2.trades[0].entry_time)
        self.assertEqual(e1.trades[0].entry_price, e2.trades[0].entry_price)
        self.assertEqual(e1.trades[0].sl_price, e2.trades[0].sl_price)
        self.assertEqual(e1.trades[0].target_price, e2.trades[0].target_price)

    def test_swing_5m_zigzag_and_fractal_zero_lookahead(self) -> None:
        from bof_pure.swings import Causal5mSwingDetector

        t0 = datetime(2026, 1, 5, 9, 15, tzinfo=IST)
        # Build a clean up-move to 110 followed by a reversal down to 102
        bars = [
            Candle(t0 + timedelta(minutes=5 * i), 100 + i * 0.5, 101 + i * 0.5, 99.5 + i * 0.5, 100.5 + i * 0.5)
            for i in range(10)
        ]  # reaches high 105.5
        bars += [
            Candle(t0 + timedelta(minutes=5 * 10), 105, 110, 105, 109),   # peak 110
            Candle(t0 + timedelta(minutes=5 * 11), 109, 109, 107, 107.5),
            Candle(t0 + timedelta(minutes=5 * 12), 107.5, 108, 104, 104.5),  # > 2*ATR drop locks 110
            Candle(t0 + timedelta(minutes=5 * 13), 104.5, 105, 102, 103),
            Candle(t0 + timedelta(minutes=5 * 14), 103, 104, 102.5, 103.5),
        ]
        # ZigZag: peak 110 not locked on bar 10, locked on bar 12
        zz = Causal5mSwingDetector(BOFPureConfig(target_mode="swing_5m_zigzag", swing_zigzag_atr_mult=2.0))
        for b in bars[:11]:
            zz.update(b)
        self.assertEqual([p.price for p in zz.high_pivots], [])
        for b in bars[11:]:
            zz.update(b)
        self.assertIn(110.0, [p.price for p in zz.high_pivots])
        self.assertEqual(zz.find_target("LONG", 103.5, 0.005), 110.0)

        # ATR Fractal (depth=2, atr_mult=0.5): peak 110 confirmed only when bar 12 closes
        fr = Causal5mSwingDetector(BOFPureConfig(target_mode="swing_5m_atr_fractal", swing_fractal_depth=2, swing_fractal_atr_mult=0.5))
        for b in bars[:12]:
            fr.update(b)
        self.assertEqual([p.price for p in fr.high_pivots], [])
        fr.update(bars[12])
        self.assertIn(110.0, [p.price for p in fr.high_pivots])
        self.assertEqual(fr.find_target("LONG", 103.5, 0.005), 110.0)

    def test_max_opening_gap_pct_blocks_abnormal_open_day(self) -> None:
        seed, t = _seed_vrz_pair_candles()
        # Next day opens at 105 vs prev close 102 (~2.94% gap > 1.0%)
        next_day = t + timedelta(days=1)
        seq = [
            Candle(next_day, 105.0, 105.5, 101.0, 102.0),
            Candle(next_day + timedelta(minutes=5), 102.0, 108.0, 101.5, 107.0),
            Candle(next_day + timedelta(minutes=10), 107.0, 113.0, 109.0, 112.0),
            Candle(next_day + timedelta(minutes=15), 112.0, 113.0, 106.0, 107.0),
            Candle(next_day + timedelta(minutes=20), 107.0, 108.0, 102.0, 103.0),
        ]
        # Without cap -> trade happens; with 1% cap -> blocked
        self.assertEqual(len(BOFPureEngine("TEST").run(seed + seq)), 1)
        self.assertEqual(BOFPureEngine("TEST", BOFPureConfig(max_opening_gap_pct=0.01)).run(seed + seq), [])

    def test_record_diagnostics_populates_filter_metrics(self) -> None:
        seed, t = _seed_vrz_pair_candles()
        next_day = t + timedelta(days=1)
        seq = [
            Candle(next_day, 105.0, 105.5, 101.0, 102.0),
            Candle(next_day + timedelta(minutes=5), 102.0, 108.0, 101.5, 107.0),
            Candle(next_day + timedelta(minutes=10), 107.0, 113.0, 109.0, 112.0),
            Candle(next_day + timedelta(minutes=15), 112.0, 113.0, 106.0, 107.0),
            Candle(next_day + timedelta(minutes=20), 107.0, 108.0, 102.0, 103.0),
        ]
        trs = BOFPureEngine("TEST", BOFPureConfig(record_diagnostics=True)).run(seed + seq)
        self.assertEqual(len(trs), 1)
        d = trs[0].diagnostics
        self.assertIsNotNone(d)
        assert d is not None
        self.assertGreater(d["open_gap_pct"], 2.0)
        self.assertGreater(d["vrz_width_pct"], 0.0)
        self.assertIn("wait_bars", d)
        self.assertIn("prior_excursion_tgt_pct", d)
        self.assertEqual(d["open_gap_dir"], "Gap Up")
        self.assertAlmostEqual(d["open_bar_move_pct"], (102.0 - 105.0) / 105.0 * 100.0, places=2)

    def test_vrz_min_pivot_spacing_cancels_close_pivots(self) -> None:
        from bof_pure.vrz import CausalVRZDetector, VRZPivot

        cfg = BOFPureConfig(vrz_zone_mode="multi_pivot", vrz_pool_size=3, vrz_min_pivot_spacing_pct=0.005)
        det = CausalVRZDetector(cfg)
        t0 = datetime(2026, 1, 2, 9, 15, tzinfo=IST)
        pivs = [
            VRZPivot("high", 100.0, 99.0, 100.0, t0, t0, t0, 1),
            VRZPivot("high", 105.0, 104.0, 105.0, t0, t0, t0, 2),
            VRZPivot("high", 105.2, 104.0, 105.2, t0, t0, t0, 3),  # within 0.5% of 105.0 -> 105.0 cancelled
            VRZPivot("high", 110.0, 109.0, 110.0, t0, t0, t0, 4),
        ]
        selected = det._select_recent_pivots(pivs, 3)
        self.assertEqual([p.price for p in selected], [100.0, 105.2, 110.0])

    def test_vrz_alternate_pivots_enforces_high_low_alternation(self) -> None:
        from bof_pure.vrz import CausalVRZDetector, VRZPivot

        cfg = BOFPureConfig(vrz_zone_mode="multi_pivot", vrz_pool_size=3, vrz_alternate_pivots=True)
        det = CausalVRZDetector(cfg)
        t0 = datetime(2026, 1, 2, 9, 15, tzinfo=IST)
        det._record_pivot(VRZPivot("high", 110.0, 109.0, 110.0, t0, t0, t0, 1))
        det._record_pivot(VRZPivot("high", 112.0, 111.0, 112.0, t0, t0, t0, 2))  # higher high replaces 110
        det._record_pivot(VRZPivot("high", 111.0, 110.0, 111.0, t0, t0, t0, 3))  # lower high ignored
        det._record_pivot(VRZPivot("low", 104.0, 104.0, 105.0, t0, t0, t0, 4))
        det._record_pivot(VRZPivot("low", 102.0, 102.0, 103.0, t0, t0, t0, 5))   # lower low replaces 104
        self.assertEqual([(p.kind, p.price) for p in det.pivots], [("high", 112.0), ("low", 102.0)])

    def test_approach_ratio_and_max_opposite_spike_filter(self) -> None:
        seed, t = _seed_vrz_pair_candles()
        # VRZ High = 110, VRZ Low = 100.
        # Prior opposite excursion above 110 up to 113 (+3 pts = 2.73% > 1.0% cap)
        # followed by dip to 105 (5 pts below 110 -> ratio 5/3 = 1.67x)
        seq = [
            Candle(t, 109.0, 113.0, 108.5, 112.0),                         # above 110 (+3.0 = 2.73%)
            Candle(t + timedelta(minutes=5), 112.0, 112.5, 110.5, 111.0),  # stays above 110 (no BOF)
            Candle(t + timedelta(minutes=10), 111.0, 111.2, 105.0, 106.0), # inside (-5.0)
            Candle(t + timedelta(minutes=15), 108.5, 112.0, 108.0, 111.5), # BO above 110
            Candle(t + timedelta(minutes=20), 111.5, 112.0, 105.0, 107.0), # FAIL
            Candle(t + timedelta(minutes=25), 107.0, 107.5, 103.0, 104.0), # Exit/fill
        ]
        # Ratio=1.5 alone passes (5.0 >= 1.5*3.0), but max_opposite_spike_pct=0.01 (1%) blocks the 2.73% spike
        self.assertEqual(len(BOFPureEngine("TEST", BOFPureConfig(approach_min_ratio=1.5)).run(seed + seq)), 1)
        self.assertEqual(BOFPureEngine("TEST", BOFPureConfig(approach_min_ratio=1.5, max_opposite_spike_pct=0.01)).run(seed + seq), [])


if __name__ == "__main__":
    unittest.main()
