"""Unit and zero-lookahead tests for Trading Instruction V3 (BOF-Aligned) rules."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from data_loader import load_symbol_5m_candles
from execution import ExecutionConfig, IntradayTradeExecutor, TradeOutcome, compute_trade_plan
from htf_sr import Candle, HTFLevel, HTFSRConfig, HTFSREngine, MarketRegime, SRState
from resolve_amb_1m import resolve_trade_1m
from ttf_reversal import ReversalScenario, TTFConfig, TTFReversalEngine

IST = ZoneInfo("Asia/Kolkata")


def _c(ts: datetime, o: float, h: float, l: float, c: float, v: float = 1000.0) -> Candle:
    return Candle(timestamp=ts, open=o, high=h, low=l, close=c, volume=v)


def _make_sr(
    as_of: datetime,
    high_price: float | None = None,
    low_price: float | None = None,
    regime: MarketRegime = MarketRegime.RANGING,
    pivot_t: datetime | None = None,
) -> SRState:
    pt = pivot_t or (as_of - timedelta(days=1))
    hi = (
        (
            HTFLevel(
                kind="highest",
                price=high_price,
                pivot_time_30m=pt,
                pivot_time_2h=pt,
                confirmed_at=as_of,
                window_days_used=5,
                fractal_depth=3,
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
                pivot_time_30m=pt,
                pivot_time_2h=pt,
                confirmed_at=as_of,
                window_days_used=5,
                fractal_depth=3,
            ),
        )
        if low_price is not None
        else ()
    )
    return SRState(
        as_of=as_of,
        highest_levels=hi,
        lowest_levels=lo,
        market_regime=regime,
        regime_swing=regime,
        regime_ema_adx=regime,
    )


def _make_seed_5m(t0: datetime, count: int = 20, base: float = 995.0) -> list[Candle]:
    bars: list[Candle] = []
    for i in range(count, 0, -1):
        ts = t0 - timedelta(minutes=5 * i)
        bars.append(_c(ts, base - 1.0, base + 2.0, base - 2.0, base))
    return bars


class TestBOFV3Causal(unittest.TestCase):
    def test_v3_close_breakout_structural_break_and_wick_rejection(self) -> None:
        t0 = datetime(2026, 2, 26, 9, 15, tzinfo=IST)
        sr = _make_sr(t0 - timedelta(minutes=5), high_price=1000.0, low_price=980.0)
        seed = _make_seed_5m(t0, count=20, base=995.0)
        cfg = TTFConfig.v3_bof_preset(
            require_full_htf_levels=False,
            max_session_open_delay_minutes=None,
        )

        # 1. Wick-only break does NOT increment N_BO or trigger BOF
        eng = TTFReversalEngine(sr, config=cfg)
        eng.seed_history(seed)
        st = eng.update(_c(t0, 996.0, 1003.0, 995.0, 997.0))
        self.assertEqual(st.n_bo, 0)
        self.assertEqual(len(st.new_signals), 0)

        # 2. Close above 1000 increments N_BO; failure inside 1000 WITHOUT breaking L_t is rejected
        st_bo = eng.update(_c(t0 + timedelta(minutes=5), 997.0, 1005.0, 996.5, 1004.0))
        self.assertEqual(st_bo.n_bo, 1)
        self.assertEqual(len(st_bo.active_trackers), 1)
        st_fail_weak = eng.update(_c(t0 + timedelta(minutes=10), 1004.0, 1004.5, 997.0, 997.5))
        self.assertEqual(len(st_fail_weak.new_signals), 0)
        self.assertTrue(any(r == "bof_no_structural_break" for _, _, r in st_fail_weak.ignored_touches))

        # 3. Valid Short BOF: C_t > 1000, C_{t+1} < 1000 AND C_{t+1} < L_t (996.0)
        st_bo2 = eng.update(_c(t0 + timedelta(minutes=15), 998.0, 1004.0, 996.0, 1003.0))
        self.assertEqual(st_bo2.n_bo, 2)
        st_ok = eng.update(_c(t0 + timedelta(minutes=20), 1003.0, 1006.0, 994.0, 994.5))
        self.assertEqual(len(st_ok.new_signals), 1)
        sig = st_ok.new_signals[0]
        self.assertEqual(sig.scenario, ReversalScenario.BOF_STRICT)
        self.assertAlmostEqual(sig.breakout_candle_high, 1004.0)
        self.assertAlmostEqual(sig.reversed_candle_high, 1006.0)
        self.assertAlmostEqual(sig.reversed_candle_close, 994.5)
        self.assertEqual(st_ok.n_bof, 1)

        # 4. Second breakout on same VRZ side is blocked by max_bof_per_level_per_side=1
        st_bo3 = eng.update(_c(t0 + timedelta(minutes=25), 995.0, 1003.0, 995.0, 1002.0))
        self.assertEqual(st_bo3.n_bo, 2)  # capped VRZ does not inflate N_BO
        self.assertEqual(len(st_bo3.active_trackers), 0)

    def test_v3_long_bof_bem_body_atr_and_time_cutoff(self) -> None:
        t0 = datetime(2026, 2, 26, 9, 15, tzinfo=IST)
        sr = _make_sr(t0 - timedelta(minutes=5), high_price=1020.0, low_price=1000.0)
        seed = _make_seed_5m(t0, count=20, base=1005.0)  # ATR = 4.0
        cfg = TTFConfig.v3_bof_preset(
            require_full_htf_levels=False,
            max_bem_pct=0.01,  # 1% => close <= 990 rejected
            min_body_to_range_ratio=0.35,
            max_candle_atr_mult=2.5,  # max range = 2.5 * 4 = 10.0
            no_new_entry_after_time="14:45",
        )
        eng = TTFReversalEngine(sr, config=cfg)
        eng.seed_history(seed)

        # 1. Oversized BEM (> 1% below 1000 => close 988) is rejected at breakout
        st_big_bem = eng.update(_c(t0, 1002.0, 1003.0, 987.0, 988.0))
        self.assertEqual(st_big_bem.n_bo, 1)
        self.assertEqual(len(st_big_bem.active_trackers), 0)
        self.assertEqual(st_big_bem.new_breakouts[0].reject_reason, "bem_pct_exceeded")

        # 2. Valid Long BOF: C_t < 1000 (996.0, BEM=0.4%), C_{t+1} > H_t (1001.0) and > 1000
        eng.update(_c(t0 + timedelta(minutes=5), 1002.0, 1003.0, 1000.5, 1002.0))  # reset prev_c >= 1000
        st_lbo = eng.update(_c(t0 + timedelta(minutes=10), 1001.5, 1002.0, 995.0, 996.0))
        self.assertEqual(len(st_lbo.active_trackers), 1)
        st_lok = eng.update(_c(t0 + timedelta(minutes=15), 996.0, 1004.0, 995.5, 1003.0))
        self.assertEqual(len(st_lok.new_signals), 1)
        self.assertAlmostEqual(st_lok.new_signals[0].bem_pct, 0.004)

        # 3. Low body/range indecision failure candle rejected
        sr2 = _make_sr(t0 - timedelta(minutes=5), high_price=1020.0, low_price=1000.0)
        eng2 = TTFReversalEngine(sr2, config=cfg)
        eng2.seed_history(seed)
        eng2.update(_c(t0, 1001.0, 1002.0, 995.0, 996.0))  # body/rng = 5/7 = 0.71
        # Failure candle: range 10, body 2 => 0.20 < 0.35
        st_indec = eng2.update(_c(t0 + timedelta(minutes=5), 1001.0, 1006.0, 996.0, 1003.0))
        self.assertEqual(len(st_indec.new_signals), 0)
        self.assertTrue(any(r == "bof_low_body_ratio" for _, _, r in st_indec.ignored_touches))

    def test_regime_filter_and_lifetime_vrz_cap(self) -> None:
        t0 = datetime(2026, 2, 26, 9, 15, tzinfo=IST)
        seed = _make_seed_5m(t0, count=20, base=1000.0)
        pivot_time = t0 - timedelta(days=2)

        # Uptrend blocks SHORT BOF at VRZ_High (candle ranges <= 2.5 * ATR=10.0)
        sr_up = _make_sr(t0 - timedelta(minutes=5), high_price=1005.0, low_price=990.0, regime=MarketRegime.UPTREND, pivot_t=pivot_time)
        cfg_up = TTFConfig.v3_bof_preset(require_full_htf_levels=False, max_session_open_delay_minutes=None)
        eng_up = TTFReversalEngine(sr_up, config=cfg_up)
        eng_up.seed_history(seed)
        eng_up.update(_c(t0, 1000.0, 1008.0, 999.5, 1007.0))
        st_up = eng_up.update(_c(t0 + timedelta(minutes=5), 1007.0, 1007.0, 998.0, 998.5))
        self.assertEqual(len(st_up.new_signals), 0)
        self.assertEqual(st_up.n_bof_raw, 1)
        self.assertTrue(any(r == "regime_uptrend_blocks_short" for _, _, r in st_up.ignored_touches))

        # Per-VRZ lifetime cap persists across days when exported
        cfg_life = TTFConfig.v3_bof_preset(
            require_full_htf_levels=False,
            bof_cap_scope="per_vrz_lifetime",
            max_session_open_delay_minutes=None,
        )
        sr_rng = _make_sr(t0 - timedelta(minutes=5), high_price=1005.0, low_price=990.0, regime=MarketRegime.RANGING, pivot_t=pivot_time)
        eng_d1 = TTFReversalEngine(sr_rng, config=cfg_life)
        eng_d1.seed_history(seed)
        eng_d1.update(_c(t0, 1000.0, 1008.0, 999.5, 1007.0))
        st_d1 = eng_d1.update(_c(t0 + timedelta(minutes=5), 1007.0, 1007.0, 998.0, 998.5))
        self.assertEqual(len(st_d1.new_signals), 1)
        counts = eng_d1.export_bof_counts()

        t_next = t0 + timedelta(days=1)
        sr_d2 = _make_sr(t_next - timedelta(minutes=5), high_price=1005.0, low_price=990.0, regime=MarketRegime.RANGING, pivot_t=pivot_time)
        eng_d2 = TTFReversalEngine(sr_d2, config=cfg_life, prior_bof_counts=counts)
        eng_d2.seed_history(_make_seed_5m(t_next, count=20, base=1000.0))
        st_d2_bo = eng_d2.update(_c(t_next, 1000.0, 1008.0, 999.0, 1007.0))
        self.assertEqual(st_d2_bo.n_bo, 0)
        self.assertEqual(len(st_d2_bo.active_trackers), 0)

    def test_v3_execution_open_fill_sequence_sl_3r_and_risk_sizing(self) -> None:
        t0 = datetime(2026, 2, 26, 9, 15, tzinfo=IST)
        sr = _make_sr(t0 - timedelta(minutes=5), high_price=1000.0, low_price=980.0)
        seed = _make_seed_5m(t0, count=20, base=995.0)
        ttf_cfg = TTFConfig.v3_bof_preset(require_full_htf_levels=False, max_session_open_delay_minutes=None)
        eng = TTFReversalEngine(sr, config=ttf_cfg)
        eng.seed_history(seed)

        # Breakout candle t has H_t=1007 (higher than t+1 H_{t+1}=1004)
        eng.update(_c(t0, 998.0, 1007.0, 997.0, 1003.0))
        st = eng.update(_c(t0 + timedelta(minutes=5), 1003.0, 1004.0, 994.0, 995.0))
        sig = st.new_signals[0]

        exec_cfg = ExecutionConfig.v3_bof_preset(fixed_risk_per_trade=1000.0, max_notional_cap=450000.0)
        plan, err = compute_trade_plan("TEST", sig, exec_cfg)
        self.assertIsNone(err)
        assert plan is not None
        self.assertAlmostEqual(plan.entry_price, 995.0)
        self.assertAlmostEqual(plan.sl_price, 1007.0)  # max(H_t=1007, H_{t+1}=1004)
        self.assertAlmostEqual(plan.target_price, 995.0 - 3.0 * 12.0)  # 959.0

        # Fill at t+2 Open = 997.0 (slightly different from C_{t+1}=995.0 => R=10.0, Target=967.0, Qty=100)
        ex = IntradayTradeExecutor(plan, exec_cfg)
        rec_open = ex.on_candle(_c(t0 + timedelta(minutes=10), 997.0, 999.0, 990.0, 991.0))
        self.assertIsNone(rec_open)
        self.assertEqual(ex.status, "OPEN")

        rec_win = ex.on_candle(_c(t0 + timedelta(minutes=15), 991.0, 992.0, 966.0, 968.0))
        assert rec_win is not None
        self.assertEqual(rec_win.outcome, TradeOutcome.WIN)
        self.assertAlmostEqual(rec_win.actual_entry_price or 0.0, 997.0)
        self.assertAlmostEqual(rec_win.actual_target_price or 0.0, 967.0)
        self.assertAlmostEqual(rec_win.r_multiple, 3.0)
        self.assertEqual(rec_win.actual_qty, 100)  # floor(1000 / 10) = 100

    def test_v3_htf_regime_depth_and_real_csv_zero_lookahead(self) -> None:
        data_root = Path(r"C:\Guna\Antigravity\Algo-2\Data")
        if not data_root.exists():
            self.skipTest("Dataset folder not present")

        candles = load_symbol_5m_candles(
            data_root=data_root,
            symbol="ABB",
            years=[2026],
            start="2025-12-01",
            end="2026-01-25",
        )
        cfg = HTFSRConfig.v3_bof_preset(regime_method="swing_structure")
        engine = HTFSREngine(config=cfg)
        states = engine.process_stream(candles)

        checkpoints = [len(candles) - 300, len(candles) - 100, len(candles) - 1]
        for idx in checkpoints:
            stateless = HTFSREngine.compute_latest(candles[: idx + 1], config=cfg)
            self.assertEqual(states[idx], stateless)
            for lv in states[idx].highest_levels + states[idx].lowest_levels:
                self.assertGreaterEqual(lv.fractal_depth, 2)

        # Future mutation invariance
        split_idx = len(candles) - 150
        mutated = list(candles)
        for j in range(split_idx + 1, len(mutated)):
            c = mutated[j]
            mutated[j] = Candle(
                timestamp=c.timestamp,
                open=c.open * 2.5,
                high=c.high * 3.0,
                low=c.low * 0.3,
                close=c.close * 2.5,
                volume=c.volume,
            )
        mut_states = HTFSREngine(config=cfg).process_stream(mutated)
        self.assertEqual(mut_states[split_idx], states[split_idx])

    def test_ema_adx_regime_special_session_hygiene_and_1m_failure_close(self) -> None:
        # 1. Build 50 rising 30m bars (6 bars per 30m) and verify EMA+ADX classifies UPTREND
        base_day = datetime(2026, 1, 5, 9, 15, tzinfo=IST)
        candles: list[Candle] = []
        price = 100.0
        for d_off in range(5):
            cur = base_day + timedelta(days=d_off)
            for b in range(75):
                ts = cur + timedelta(minutes=5 * b)
                candles.append(_c(ts, price, price + 0.8, price - 0.3, price + 0.5))
                price += 0.3
        # Add evening Muhurat-style bars >= 15:30 that must be excluded by V3 preset
        ev_day = base_day + timedelta(days=5)
        for b in range(6):
            ts = ev_day.replace(hour=18, minute=15) + timedelta(minutes=5 * b)
            candles.append(_c(ts, 50.0, 60.0, 40.0, 50.0))

        cfg_adx = HTFSRConfig.v3_bof_preset(regime_method="ema_adx", regime_adx_timeframe="30m")
        st = HTFSREngine.compute_latest(candles, config=cfg_adx)
        self.assertEqual(st.market_regime, MarketRegime.UPTREND)
        # Evening bars were excluded from 30m count (5 regular days * 13 = 65 30m bars)
        self.assertEqual(st.completed_30m_count, 65)

        # 2. Test 1m AMB resolution under failure_close entry_mode
        rev_ts = datetime(2026, 2, 26, 10, 0, tzinfo=IST)
        rev_ep = int(rev_ts.timestamp())
        # First 1m bar hits Target (970) BEFORE second 1m bar hits SL (1010) -> WIN
        bars_1m = [
            (rev_ep + 300, 1000.0, 1002.0, 969.0, 972.0),
            (rev_ep + 360, 972.0, 1012.0, 971.0, 1011.0),
        ]
        out, in_ep, out_ep, exit_px, note = resolve_trade_1m(
            "SHORT", 1000.0, 1010.0, 970.0, rev_ep, "15:10", bars_1m, entry_mode="failure_close"
        )
        self.assertEqual(out, "WIN")
        self.assertEqual(in_ep, rev_ep + 300)
        self.assertEqual(out_ep, rev_ep + 300)
        self.assertAlmostEqual(exit_px or 0.0, 970.0)
        self.assertEqual(note, "target_hit_1m")


if __name__ == "__main__":
    unittest.main()
