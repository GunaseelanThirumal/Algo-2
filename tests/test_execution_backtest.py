"""Unit and real-data regression tests for Rules For Trading Execution."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from data_loader import load_symbol_5m_candles
from execution import ExecutionConfig, IntradayTradeExecutor, TradeOutcome, compute_trade_plan
from htf_sr import Candle, HTFLevel, HTFSREngine
from ttf_reversal import ReversalScenario, ReversalSignal, TTFReversalEngine

IST = ZoneInfo("Asia/Kolkata")


def _sig(kind: str, htf_p: float, rev_hi: float, rev_lo: float, tgt: float, rev_ts: datetime) -> ReversalSignal:
    lv = HTFLevel(
        kind=kind,
        price=htf_p,
        pivot_time_30m=rev_ts - timedelta(days=1),
        pivot_time_2h=rev_ts - timedelta(days=1),
        confirmed_at=rev_ts - timedelta(hours=12),
        window_days_used=5,
    )
    return ReversalSignal(
        level=lv,
        scenario=ReversalScenario.SCENARIO_2,
        touch_time=rev_ts - timedelta(minutes=5),
        reversal_time=rev_ts,
        reversed_candle_high=rev_hi,
        reversed_candle_low=rev_lo,
        target_price=tgt,
        target_pivot_time=rev_ts - timedelta(hours=2),
        target_confirmed_at=rev_ts - timedelta(hours=1),
    )


class TestExecutionEngine(unittest.TestCase):
    def test_short_win_and_same_bar_entry_sl_loss(self) -> None:
        rev_ts = datetime(2026, 2, 26, 9, 25, tzinfo=IST)
        cfg = ExecutionConfig(entry_offset_pct=0.002, sl_offset_pct=0.002)
        sig = _sig("highest", 1000.0, 1002.0, 995.0, 980.0, rev_ts)
        plan, err = compute_trade_plan("TEST", sig, cfg)
        self.assertIsNone(err)
        assert plan is not None
        self.assertAlmostEqual(plan.entry_price, 998.0)
        self.assertAlmostEqual(plan.sl_price, 1002.0 * 1.002)

        # Case A: Clean fill on C3, then Target hit on C4 -> WIN
        ex = IntradayTradeExecutor(plan)
        self.assertIsNone(ex.on_candle(Candle(rev_ts + timedelta(minutes=5), 996, 998.5, 995, 997)))
        self.assertEqual(ex.status, "OPEN")
        rec = ex.on_candle(Candle(rev_ts + timedelta(minutes=10), 997, 997, 979, 981))
        assert rec is not None
        self.assertEqual(rec.outcome, TradeOutcome.WIN)
        self.assertAlmostEqual(rec.pnl_points, 18.0)

        # Case B: Same candle touches both Entry and SL -> LOSS
        ex2 = IntradayTradeExecutor(plan)
        rec2 = ex2.on_candle(Candle(rev_ts + timedelta(minutes=5), 996, 1005.0, 995, 997))
        assert rec2 is not None
        self.assertEqual(rec2.outcome, TradeOutcome.LOSS)
        self.assertEqual(rec2.note, "same_bar_entry_and_sl")

        # Case C: Unfilled at EOD -> UNFILLED
        ex3 = IntradayTradeExecutor(plan)
        self.assertIsNone(ex3.on_candle(Candle(rev_ts + timedelta(minutes=5), 994, 996, 990, 992)))
        rec3 = ex3.close_eod()
        self.assertEqual(rec3.outcome, TradeOutcome.UNFILLED)

    def test_360one_feb26_2026_execution_win(self) -> None:
        """With 0.2% offset, 360ONE 2026-02-26 enters at 09:40 and hits 1125.70 target at 10:20."""
        data_root = Path(r"C:\Guna\Antigravity\Algo-2\Data")
        if not data_root.exists():
            self.skipTest("Dataset folder not present")

        pre = load_symbol_5m_candles(data_root, "360ONE", years=[2026], start="2026-01-01", end="2026-02-25 15:30:00")
        day = load_symbol_5m_candles(data_root, "360ONE", years=[2026], start="2026-02-26 09:15:00", end="2026-02-26 15:30:00")

        htf = HTFSREngine.compute_latest(pre)
        ttf = TTFReversalEngine(htf)
        ttf.seed_history(pre[-150:])
        signals = [s for st in ttf.process_day(day) for s in st.new_signals]
        self.assertTrue(len(signals) >= 1)

        sig = signals[0]
        plan, err = compute_trade_plan("360ONE", sig, ExecutionConfig(entry_offset_pct=0.002, sl_offset_pct=0.002))
        self.assertIsNone(err)
        assert plan is not None

        ex = IntradayTradeExecutor(plan)
        rec = None
        for c in day:
            if c.timestamp <= sig.reversal_time:
                continue
            rec = ex.on_candle(c)
            if rec is not None:
                break
        if rec is None:
            rec = ex.close_eod(day[-1])

        self.assertEqual(rec.outcome, TradeOutcome.WIN)
        self.assertEqual(rec.entry_time, datetime(2026, 2, 26, 9, 40, tzinfo=IST))
        self.assertEqual(rec.exit_time, datetime(2026, 2, 26, 10, 20, tzinfo=IST))
        self.assertAlmostEqual(rec.exit_price, 1125.70)


if __name__ == "__main__":
    unittest.main()
