"""Unit and zero-lookahead causal tests for the FVG + Liquidity + BOS engine."""

from __future__ import annotations

import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from fvg_liq_bos import FvgLiqBosConfig, FvgLiqBosEngine
from htf_sr.models import Candle

IST = ZoneInfo("Asia/Kolkata")


def _bar(ts_str: str, o: float, h: float, l: float, c: float, v: float = 1000.0) -> Candle:
    dt = datetime.strptime(ts_str, "%Y-%m-%d %H:%M").replace(tzinfo=IST)
    return Candle(timestamp=dt, open=o, high=h, low=l, close=c, volume=v)


class TestFvgLiqBosCausal(unittest.TestCase):
    def test_causal_prefix_invariance_no_lookahead(self) -> None:
        """Truncating future candles must never alter signals/trades that already completed."""
        candles = [
            _bar("2026-01-05 09:15", 100.0, 101.0, 99.8, 100.8),
            _bar("2026-01-05 09:20", 100.8, 102.5, 100.7, 102.2),
            _bar("2026-01-05 09:25", 102.2, 103.5, 102.0, 103.2),
            _bar("2026-01-05 09:30", 103.2, 104.0, 103.0, 103.6),
            _bar("2026-01-05 09:35", 103.6, 103.7, 102.5, 102.8),
            _bar("2026-01-05 09:40", 102.8, 103.8, 102.7, 103.5),
            _bar("2026-01-05 09:45", 103.5, 104.5, 103.4, 104.3),
            _bar("2026-01-05 09:50", 103.0, 103.1, 101.5, 102.3),
            _bar("2026-01-05 09:55", 102.3, 102.9, 102.1, 102.8),
            _bar("2026-01-05 10:00", 102.8, 103.5, 102.5, 103.4),
            _bar("2026-01-05 10:05", 103.4, 109.0, 103.3, 108.8),
            _bar("2026-01-05 10:10", 108.8, 109.5, 108.0, 108.2),
            _bar("2026-01-05 10:15", 108.2, 108.5, 107.0, 107.5),
        ]

        cfg = FvgLiqBosConfig(
            fvg_tf="5m",
            confirm_tf="5m",
            min_fvg_pct=0.0005,
            min_impulse_body_pct=0.001,
            liq_pivot_left=1,
            liq_pivot_right=1,
            be_trigger_rr=1.5,
            target_rr=3.0,
        )

        full_trades = FvgLiqBosEngine("TEST", cfg).run(candles)
        prefix_trades = FvgLiqBosEngine("TEST", cfg).run(candles[:-2])

        self.assertEqual(len(full_trades), 1)
        self.assertEqual(len(prefix_trades), 1)
        self.assertEqual(full_trades[0].entry_time, candles[9].timestamp)
        self.assertEqual(full_trades[0].entry_price, candles[9].open)
        self.assertEqual(full_trades[0].exit_reason, "TARGET")
        self.assertEqual(full_trades[0], prefix_trades[0])

    def test_conservative_sl_first_same_bar_ordering(self) -> None:
        """If a single 5m bar hits both SL and Target, SL must trigger first."""
        candles = [
            _bar("2026-01-05 09:15", 100.0, 101.0, 99.8, 100.8),
            _bar("2026-01-05 09:20", 100.8, 102.5, 100.7, 102.2),
            _bar("2026-01-05 09:25", 102.2, 103.5, 102.0, 103.2),
            _bar("2026-01-05 09:30", 103.2, 104.0, 103.0, 103.6),
            _bar("2026-01-05 09:35", 103.6, 103.7, 102.5, 102.8),
            _bar("2026-01-05 09:40", 102.8, 103.8, 102.7, 103.5),
            _bar("2026-01-05 09:45", 103.5, 104.5, 103.4, 104.3),
            _bar("2026-01-05 09:50", 103.0, 103.1, 101.5, 102.3),
            _bar("2026-01-05 09:55", 102.3, 102.9, 102.1, 102.8),
            _bar("2026-01-05 10:00", 102.8, 110.0, 99.0, 105.0),
        ]
        cfg = FvgLiqBosConfig(fvg_tf="5m", confirm_tf="5m", be_trigger_rr=1.5, target_rr=3.0)
        trades = FvgLiqBosEngine("TEST", cfg).run(candles)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0].exit_reason, "SL")

    def test_eod_cutoff_1510_ist(self) -> None:
        """Open positions must square off at 15:10 IST."""
        candles = [
            _bar("2026-01-05 09:15", 100.0, 101.0, 99.8, 100.8),
            _bar("2026-01-05 09:20", 100.8, 102.5, 100.7, 102.2),
            _bar("2026-01-05 09:25", 102.2, 103.5, 102.0, 103.2),
            _bar("2026-01-05 09:30", 103.2, 104.0, 103.0, 103.6),
            _bar("2026-01-05 09:35", 103.6, 103.7, 102.5, 102.8),
            _bar("2026-01-05 09:40", 102.8, 103.8, 102.7, 103.5),
            _bar("2026-01-05 09:45", 103.5, 104.5, 103.4, 104.3),
            _bar("2026-01-05 09:50", 103.0, 103.1, 101.5, 102.3),
            _bar("2026-01-05 09:55", 102.3, 102.9, 102.1, 102.8),
            _bar("2026-01-05 10:00", 102.8, 103.2, 102.6, 103.0),
            _bar("2026-01-05 15:10", 103.5, 104.0, 103.2, 103.8),
        ]
        cfg = FvgLiqBosConfig(fvg_tf="5m", confirm_tf="5m", eod_time="15:10")
        trades = FvgLiqBosEngine("TEST", cfg).run(candles)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0].exit_reason, "EOD")
        self.assertEqual(trades[0].exit_time.strftime("%H:%M"), "15:10")
        self.assertEqual(trades[0].exit_price, 103.5)


if __name__ == "__main__":
    unittest.main()
