"""Stepwise BOF V3 ablation & Q1/Q2 comparative backtest runner (Q1 2026 & Multi-Year/10Y).

Reuses verified `HTFSREngine`, `TTFReversalEngine`, `compute_trade_plan`,
`IntradayTradeExecutor`, `calculate_order_friction`, and `resolve_amb_1m`
without re-implementing core rules.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

from data_loader import list_available_symbols, load_symbol_5m_candles
from execution import ExecutionConfig, IntradayTradeExecutor, TradeOutcome, compute_trade_plan
from htf_sr import Candle, HTFSRConfig, HTFSREngine, SRState
from resolve_amb_1m import load_1m_bars_for_amb_days, resolve_trade_1m
from run_10y_simulation import calculate_order_friction, get_financial_year
from ttf_reversal import TTFConfig, TTFReversalEngine


@dataclass(frozen=True, slots=True)
class VariantSpec:
    """Single experiment configuration in the V2 -> V3 BOF ablation matrix."""

    variant_id: str
    label: str
    description: str
    htf_config: HTFSRConfig
    ttf_config: TTFConfig
    exec_config: ExecutionConfig
    eod_time: str = "15:10"
    max_trades_per_symbol_per_day: int = 0  # 0 = 1 per VRZ per side (sequential per symbol); 1 = first valid only


def _build_q1_variants(eod_time: str = "15:10") -> list[VariantSpec]:
    """Build the V2 -> V3 stepwise ablation + Q1/Q2 comparative matrix."""
    htf_v2 = HTFSRConfig()
    htf_v3_swing = HTFSRConfig.v3_bof_preset(regime_method="swing_structure", regime_swing_timeframe="2h")
    htf_v3_swing30 = HTFSRConfig.v3_bof_preset(regime_method="swing_structure", regime_swing_timeframe="30m")
    htf_v3_adx = HTFSRConfig.v3_bof_preset(regime_method="ema_adx", regime_adx_timeframe="30m", regime_adx_threshold=20.0)
    htf_v3_30m_only = HTFSRConfig.v3_bof_preset(require_2h_confirmation=False, regime_method="swing_structure")

    return [
        VariantSpec(
            variant_id="s0_v2_baseline",
            label="0. V2 Baseline (15:10 EOD)",
            description="Current V2 rules: wick/body touch trigger, Scenarios 1-3, colour change, 0.1% pullback limit entry, reversed-candle SL, nearest 5m 2L/2R pivot target, 1 trade/symbol/day.",
            htf_config=htf_v2,
            ttf_config=TTFConfig(require_full_htf_levels=True),
            exec_config=ExecutionConfig(entry_offset_pct=0.001, sl_offset_pct=0.001, one_trade_per_day=True),
            eod_time=eod_time,
            max_trades_per_symbol_per_day=1,
        ),
        VariantSpec(
            variant_id="s1_v3_signal_only",
            label="1. + V3 Signal Only (Close BO + t+1 Struct Break)",
            description="Replaces Scenarios 1-3 with strict 2-candle BOF (close outside VRZ, t+1 close back inside + structural break C_{t+1} < L_t / > H_t), keeping V2 0.1% limit entry, reversed-candle SL, and 5m pivot target.",
            htf_config=htf_v2,
            ttf_config=TTFConfig.v3_bof_preset(
                require_full_htf_levels=True,
                target_mode="pivot_5m",
                regime_filter_enabled=False,
                min_body_to_range_ratio=0.0,
                max_candle_atr_mult=0.0,
                no_new_entry_after_time="",
                exclude_evening_sessions=False,
                max_session_open_delay_minutes=None,
            ),
            exec_config=ExecutionConfig(entry_offset_pct=0.001, sl_offset_pct=0.001, one_trade_per_day=True),
            eod_time=eod_time,
            max_trades_per_symbol_per_day=1,
        ),
        VariantSpec(
            variant_id="s2_v3_exec_3r",
            label="2. + V3 Execution (t+2 Open + 2-Bar Extreme SL + 3R)",
            description="Adds V3 execution on top of strict 2-candle BOF signals: market fill at t+2 Open, structural 2-candle extreme SL, fixed 1:3 RR target, and ₹1,000 fixed-risk sizing (capped at ₹4.5L notional).",
            htf_config=htf_v2,
            ttf_config=TTFConfig.v3_bof_preset(
                require_full_htf_levels=True,
                target_mode="fixed_3r",
                regime_filter_enabled=False,
                min_body_to_range_ratio=0.0,
                max_candle_atr_mult=0.0,
                no_new_entry_after_time="",
                exclude_evening_sessions=False,
                max_session_open_delay_minutes=None,
            ),
            exec_config=ExecutionConfig.v3_bof_preset(
                fixed_risk_per_trade=1000.0,
                max_notional_cap=450000.0,
                one_trade_per_day=False,
            ),
            eod_time=eod_time,
            max_trades_per_symbol_per_day=0,
        ),
        VariantSpec(
            variant_id="s3_v3_quality_bem",
            label="3. + Quality (Body>=0.35, ATR<=2.5x, BEM<=1%, 1/VRZ/Day)",
            description="Adds clean-candle body/range >= 0.35, max candle range <= 2.5x ATR(14), close-based BEM <= 1%, 14:45 new-entry cutoff, and special-session hygiene (no regime filter yet).",
            htf_config=htf_v3_swing,
            ttf_config=TTFConfig.v3_bof_preset(
                require_full_htf_levels=True,
                regime_filter_enabled=False,
                bof_cap_scope="per_day",
            ),
            exec_config=ExecutionConfig.v3_bof_preset(
                fixed_risk_per_trade=1000.0,
                max_notional_cap=450000.0,
                one_trade_per_day=False,
            ),
            eod_time=eod_time,
            max_trades_per_symbol_per_day=0,
        ),
        VariantSpec(
            variant_id="s4a_v3_perday_swing2h",
            label="4a. V3 Full: Per-Day Cap + Regime Swing(2h)",
            description="Full V3 BOF-Strict with per-trading-day 1-BOF-per-VRZ-side cap and pure price-action 2h HH/HL vs LH/LL regime filter (Uptrend=Long only, Downtrend=Short only, Ranging=Both).",
            htf_config=htf_v3_swing,
            ttf_config=TTFConfig.v3_bof_preset(
                require_full_htf_levels=True,
                regime_filter_enabled=True,
                bof_cap_scope="per_day",
            ),
            exec_config=ExecutionConfig.v3_bof_preset(
                fixed_risk_per_trade=1000.0,
                max_notional_cap=450000.0,
                one_trade_per_day=False,
            ),
            eod_time=eod_time,
            max_trades_per_symbol_per_day=0,
        ),
        VariantSpec(
            variant_id="s4b_v3_perday_swing30m",
            label="4b. V3 Full: Per-Day Cap + Regime Swing(30m)",
            description="Full V3 BOF-Strict with per-trading-day 1-BOF-per-VRZ-side cap and faster 30m HH/HL vs LH/LL swing regime filter.",
            htf_config=htf_v3_swing30,
            ttf_config=TTFConfig.v3_bof_preset(
                require_full_htf_levels=True,
                regime_filter_enabled=True,
                bof_cap_scope="per_day",
            ),
            exec_config=ExecutionConfig.v3_bof_preset(
                fixed_risk_per_trade=1000.0,
                max_notional_cap=450000.0,
                one_trade_per_day=False,
            ),
            eod_time=eod_time,
            max_trades_per_symbol_per_day=0,
        ),
        VariantSpec(
            variant_id="s4c_v3_perday_ema_adx",
            label="4c. V3 Full: Per-Day Cap + Regime EMA20/ADX14(30m)",
            description="Full V3 BOF-Strict with per-trading-day 1-BOF-per-VRZ-side cap and 30m EMA(20) slope + ADX(14)>=20 indicator regime filter.",
            htf_config=htf_v3_adx,
            ttf_config=TTFConfig.v3_bof_preset(
                require_full_htf_levels=True,
                regime_filter_enabled=True,
                bof_cap_scope="per_day",
            ),
            exec_config=ExecutionConfig.v3_bof_preset(
                fixed_risk_per_trade=1000.0,
                max_notional_cap=450000.0,
                one_trade_per_day=False,
            ),
            eod_time=eod_time,
            max_trades_per_symbol_per_day=0,
        ),
        VariantSpec(
            variant_id="s5a_v3_life_swing2h",
            label="5a. V3 Full: Lifetime VRZ Cap + Regime Swing(2h)",
            description="Question 1 vs Question 2: locks each persistent VRZ (kind, price, pivot_time_30m) per side across consecutive days (literal PDF Sec. 14.6) + 2h Swing regime.",
            htf_config=htf_v3_swing,
            ttf_config=TTFConfig.v3_bof_preset(
                require_full_htf_levels=True,
                regime_filter_enabled=True,
                bof_cap_scope="per_vrz_lifetime",
            ),
            exec_config=ExecutionConfig.v3_bof_preset(
                fixed_risk_per_trade=1000.0,
                max_notional_cap=450000.0,
                one_trade_per_day=False,
            ),
            eod_time=eod_time,
            max_trades_per_symbol_per_day=0,
        ),
        VariantSpec(
            variant_id="s5b_v3_life_ema_adx",
            label="5b. V3 Full: Lifetime VRZ Cap + Regime EMA20/ADX14(30m)",
            description="Question 1 vs Question 2: lifetime VRZ lock per side across consecutive days + 30m EMA(20) slope & ADX(14)>=20 regime filter.",
            htf_config=htf_v3_adx,
            ttf_config=TTFConfig.v3_bof_preset(
                require_full_htf_levels=True,
                regime_filter_enabled=True,
                bof_cap_scope="per_vrz_lifetime",
            ),
            exec_config=ExecutionConfig.v3_bof_preset(
                fixed_risk_per_trade=1000.0,
                max_notional_cap=450000.0,
                one_trade_per_day=False,
            ),
            eod_time=eod_time,
            max_trades_per_symbol_per_day=0,
        ),
        VariantSpec(
            variant_id="s6_v3_30m_only_vrz",
            label="6. Ablation: V3 Pure 30m VRZ (No 2h Conf) + Per-Day + Swing(2h)",
            description="Tests ssrn-5851462 literal 30m-only VRZ identification (disables V2 2h fractal confirmation) with full V3 BOF rules.",
            htf_config=htf_v3_30m_only,
            ttf_config=TTFConfig.v3_bof_preset(
                require_full_htf_levels=True,
                regime_filter_enabled=True,
                bof_cap_scope="per_day",
            ),
            exec_config=ExecutionConfig.v3_bof_preset(
                fixed_risk_per_trade=1000.0,
                max_notional_cap=450000.0,
                one_trade_per_day=False,
            ),
            eod_time=eod_time,
            max_trades_per_symbol_per_day=0,
        ),
    ]


def _evaluate_symbol_for_variants(
    task: tuple[str, str, list[int], str, str, str, list[VariantSpec]]
) -> tuple[str, dict[str, dict[str, object]], str | None]:
    sym, data_root, years, warmup_start, eval_start, eval_end, variants = task
    try:
        candles = load_symbol_5m_candles(
            data_root=data_root,
            symbol=sym,
            years=years,
            start=warmup_start,
            end=eval_end,
        )
        if not candles:
            return sym, {}, None

        d_start = datetime.strptime(eval_start, "%Y-%m-%d").date()
        d_end = datetime.strptime(eval_end[:10], "%Y-%m-%d").date()

        by_day: dict[date, list[Candle]] = defaultdict(list)
        for c in candles:
            by_day[c.timestamp.date()].append(c)
        ordered_days = sorted(by_day.keys())

        # Group variants by HTFSRConfig so identical HTF pipelines only run once per symbol!
        htf_groups: dict[HTFSRConfig, list[VariantSpec]] = defaultdict(list)
        for v in variants:
            htf_groups[v.htf_config].append(v)

        results: dict[str, dict[str, object]] = {
            v.variant_id: {
                "rows": [],
                "n_bo": 0,
                "n_bof": 0,
                "n_bof_raw": 0,
            }
            for v in variants
        }

        for htf_cfg, v_list in htf_groups.items():
            htf_engine = HTFSREngine(config=htf_cfg)
            recent_5m: list[Candle] = []
            daily_turnovers: list[float] = []
            daily_avg_bar_vols: list[float] = []
            last_c: Candle | None = None

            # Warmup phase strictly prior to d_start
            for d in ordered_days:
                if d >= d_start:
                    break
                d_bars = by_day[d]
                for c in d_bars:
                    htf_engine.resampler.update(c)
                    last_c = c
                if d_bars:
                    daily_turnovers.append(sum(c.close * c.volume for c in d_bars))
                    daily_avg_bar_vols.append(sum(c.volume for c in d_bars) / len(d_bars))
                recent_5m.extend(d_bars)
                if len(recent_5m) > 150:
                    recent_5m = recent_5m[-150:]

            bof_counts_by_var: dict[str, dict[tuple[str, float, datetime, str], int]] = {
                v.variant_id: {} for v in v_list
            }

            for d in ordered_days:
                if d < d_start or d > d_end:
                    continue
                day_candles = by_day[d]
                to_20d_cr = (
                    sum(daily_turnovers[-20:]) / len(daily_turnovers[-20:]) / 1e7
                    if len(daily_turnovers) >= 5
                    else 0.0
                )
                avg_bar_vol_10d = (
                    sum(daily_avg_bar_vols[-10:]) / len(daily_avg_bar_vols[-10:])
                    if len(daily_avg_bar_vols) >= 3
                    else 0.0
                )

                htf_eod = (
                    htf_engine._compute_state(as_of=last_c.timestamp + timedelta(minutes=5))
                    if last_c is not None
                    else SRState(as_of=day_candles[0].timestamp)
                )
                vol_by_ts = {c.timestamp: c.volume for c in day_candles}

                for v in v_list:
                    ttf = TTFReversalEngine(
                        htf_levels=htf_eod,
                        config=v.ttf_config,
                        prior_bof_counts=bof_counts_by_var[v.variant_id],
                    )
                    if recent_5m:
                        ttf.seed_history(recent_5m[-150:])
                    day_ttf_states = ttf.process_day(day_candles)
                    bof_counts_by_var[v.variant_id] = ttf.export_bof_counts()

                    v_res = results[v.variant_id]
                    v_res["n_bo"] = int(v_res["n_bo"]) + ttf.n_bo
                    v_res["n_bof"] = int(v_res["n_bof"]) + ttf.n_bof
                    v_res["n_bof_raw"] = int(v_res["n_bof_raw"]) + ttf.n_bof_raw

                    intraday_bars = [c for c in day_candles if c.timestamp.strftime("%H:%M") < v.eod_time]
                    all_day_sigs = [
                        sig
                        for st in day_ttf_states
                        for sig in st.new_signals
                        if sig.reversal_time.strftime("%H:%M") < v.eod_time
                    ]

                    taken_today = 0
                    busy_until_ts: datetime | None = None
                    for sig in all_day_sigs:
                        if v.max_trades_per_symbol_per_day > 0 and taken_today >= v.max_trades_per_symbol_per_day:
                            break
                        if busy_until_ts is not None and sig.reversal_time < busy_until_ts:
                            continue

                        plan, _ = compute_trade_plan(sym, sig, v.exec_config)
                        if plan is None:
                            continue

                        ex = IntradayTradeExecutor(plan, v.exec_config)
                        rec = None
                        for c in intraday_bars:
                            if c.timestamp <= sig.reversal_time:
                                continue
                            rec = ex.on_candle(c)
                            if rec is not None:
                                break
                        if rec is None:
                            eod_bar = intraday_bars[-1] if intraday_bars else day_candles[-1]
                            rec = ex.close_eod(eod_bar)

                        taken_today += 1
                        if rec.exit_time is not None and rec.outcome not in (TradeOutcome.UNFILLED, TradeOutcome.INVALID):
                            busy_until_ts = rec.exit_time

                        entry_px = rec.actual_entry_price if rec.actual_entry_price is not None else plan.entry_price
                        sl_px = rec.actual_sl_price if rec.actual_sl_price is not None else plan.sl_price
                        tgt_px = rec.actual_target_price if rec.actual_target_price is not None else plan.target_price
                        r_pts = rec.actual_risk_per_share if rec.actual_risk_per_share > 0 else plan.risk_per_share
                        qty = rec.actual_qty if rec.actual_qty > 0 else (
                            int(450000.0 // entry_px) if entry_px > 0 else 0
                        )
                        is_filled = rec.outcome not in (TradeOutcome.UNFILLED, TradeOutcome.INVALID)
                        gross_rs = (qty * rec.pnl_points) if is_filled else 0.0
                        fric_rs = 0.0
                        if is_filled and qty > 0 and rec.exit_price is not None:
                            if plan.direction == "LONG":
                                fric_rs = calculate_order_friction(entry_px, qty, "BUY") + calculate_order_friction(rec.exit_price, qty, "SELL")
                            else:
                                fric_rs = calculate_order_friction(entry_px, qty, "SELL") + calculate_order_friction(rec.exit_price, qty, "BUY")

                        rev_vol = vol_by_ts.get(sig.reversal_time, 0.0)
                        rvol = (rev_vol / avg_bar_vol_10d) if avg_bar_vol_10d > 0 else 0.0

                        v_res["rows"].append({
                            "Symbol": sym,
                            "Date": d.strftime("%Y-%m-%d"),
                            "Scenario": plan.scenario.value,
                            "Direction": plan.direction,
                            "HTF_Level": round(plan.htf_price, 4),
                            "Fractal_Depth": plan.fractal_depth,
                            "Market_Regime": plan.market_regime,
                            "Regime_Swing": htf_eod.regime_swing.value,
                            "Regime_ADX": htf_eod.regime_ema_adx.value,
                            "BEM_Pct": round(plan.bem_pct * 100.0, 4),
                            "Rev_Time": plan.reversal_time.strftime("%Y-%m-%d %H:%M"),
                            "Rev_Epoch": int(plan.reversal_time.timestamp()),
                            "Entry_Mode": plan.entry_mode,
                            "Target_Mode": plan.target_mode,
                            "Entry_Price": round(entry_px, 4),
                            "SL_Price": round(sl_px, 4),
                            "Target_Price": round(tgt_px, 4),
                            "R_Pts": round(r_pts, 4),
                            "Entry_Time": rec.entry_time.strftime("%H:%M") if rec.entry_time else "",
                            "Exit_Time": rec.exit_time.strftime("%H:%M") if rec.exit_time else "",
                            "Entry_Epoch": int(rec.entry_time.timestamp()) if rec.entry_time else None,
                            "Exit_Epoch": int(rec.exit_time.timestamp()) if rec.exit_time else None,
                            "Exit_Price": round(rec.exit_price, 4) if rec.exit_price is not None else "",
                            "Outcome": rec.outcome.value,
                            "Note": rec.note,
                            "PnL_Pts": round(rec.pnl_points, 4),
                            "PnL_Pct": round(rec.pnl_pct, 4),
                            "R_Multiple": round(rec.r_multiple, 4),
                            "Qty": qty,
                            "Gross_Rs": round(gross_rs, 2),
                            "Friction_Rs": round(fric_rs, 2),
                            "Net_PreTax_Rs": round(gross_rs - fric_rs, 2),
                            "TO_20D_Cr": round(to_20d_cr, 2),
                            "RVol": round(rvol, 2),
                            "Is_Amb": 1 if rec.note in ("same_bar_entry_and_sl", "same_bar_target_and_sl") else 0,
                        })

                for c in day_candles:
                    htf_engine.resampler.update(c)
                    last_c = c
                if day_candles:
                    daily_turnovers.append(sum(c.close * c.volume for c in day_candles))
                    daily_avg_bar_vols.append(sum(c.volume for c in day_candles) / len(day_candles))
                recent_5m.extend(day_candles)
                if len(recent_5m) > 150:
                    recent_5m = recent_5m[-150:]

        return sym, results, None
    except Exception as exc:
        return sym, {}, str(exc)


def _build_isolation_variants(eod_time: str = "15:10") -> list[VariantSpec]:
    """Isolate each V3 rule individually on top of s2_v3_exec_3r to see what helps vs hurts."""
    htf_v3_sw2h = HTFSRConfig.v3_bof_preset(regime_method="swing_structure", regime_swing_timeframe="2h")
    htf_v3_adx = HTFSRConfig.v3_bof_preset(regime_method="ema_adx", regime_adx_timeframe="30m", regime_adx_threshold=20.0)
    exec_v3 = ExecutionConfig.v3_bof_preset(fixed_risk_per_trade=1000.0, max_notional_cap=450000.0, one_trade_per_day=False)

    def _ttf(**kw) -> TTFConfig:
        base = dict(
            require_full_htf_levels=True,
            target_mode="fixed_3r",
            regime_filter_enabled=False,
            min_body_to_range_ratio=0.0,
            max_candle_atr_mult=0.0,
            no_new_entry_after_time="",
            exclude_evening_sessions=True,
            max_session_open_delay_minutes=15,
        )
        base.update(kw)
        return TTFConfig.v3_bof_preset(**base)

    return [
        VariantSpec("iso_base_s2", "A0. Base V3 (Close BO + StructBrk + t+2 Open + 2BarSL + 3R)", "Base V3 without body/ATR/14:45/regime filters.", htf_v3_sw2h, _ttf(), exec_v3, eod_time, 0),
        VariantSpec("iso_cutoff_1445", "A1. Base V3 + 14:45 Entry Cutoff", "Isolates only no_new_entry_after_time=14:45.", htf_v3_sw2h, _ttf(no_new_entry_after_time="14:45"), exec_v3, eod_time, 0),
        VariantSpec("iso_body_035", "A2. Base V3 + Body/Range >= 0.35", "Isolates only min_body_to_range_ratio=0.35 on t & t+1.", htf_v3_sw2h, _ttf(min_body_to_range_ratio=0.35), exec_v3, eod_time, 0),
        VariantSpec("iso_atr_25", "A3. Base V3 + Max Candle <= 2.5x ATR", "Isolates only max_candle_atr_mult=2.5 on t & t+1.", htf_v3_sw2h, _ttf(max_candle_atr_mult=2.5), exec_v3, eod_time, 0),
        VariantSpec("iso_regime_sw2h", "A4. Base V3 + Regime Swing(2h)", "Isolates only pure price-action Swing(2h) regime filter.", htf_v3_sw2h, _ttf(regime_filter_enabled=True), exec_v3, eod_time, 0),
        VariantSpec("iso_regime_adx", "A5. Base V3 + Regime EMA20/ADX14(30m)", "Isolates only EMA20/ADX14(30m) regime filter.", htf_v3_adx, _ttf(regime_filter_enabled=True), exec_v3, eod_time, 0),
        VariantSpec("iso_sl_buf_01", "A6. Base V3 + SL Buffer 0.10%", "Isolates adding 0.10% buffer beyond max(H_t,H_{t+1})/min(L_t,L_{t+1}).", htf_v3_sw2h, _ttf(), ExecutionConfig.v3_bof_preset(sl_buffer_pct=0.001, fixed_risk_per_trade=1000.0, max_notional_cap=450000.0, one_trade_per_day=False), eod_time, 0),
        VariantSpec("iso_min_sl_025", "A7. Base V3 + Min SL >= 0.25%", "Isolates requiring R/Entry >= 0.25% so noise & Zerodha friction don't dominate.", htf_v3_sw2h, _ttf(), ExecutionConfig.v3_bof_preset(min_sl_pct=0.0025, fixed_risk_per_trade=1000.0, max_notional_cap=450000.0, one_trade_per_day=False), eod_time, 0),
        VariantSpec("iso_pivot_exec_v3", "A8. V3 Signal + t+2 Open + 2BarSL + 5m Pivot Target", "Compares 5m_pivot target vs fixed_3r when using t+2 Open fill & 2-bar extreme SL.", htf_v3_sw2h, _ttf(target_mode="pivot_5m"), ExecutionConfig.v3_bof_preset(target_mode="pivot_5m", fixed_risk_per_trade=1000.0, max_notional_cap=450000.0, one_trade_per_day=False), eod_time, 0),
        VariantSpec("iso_1trade_day", "A9. Base V3 + 1 Trade/Symbol/Day", "Compares 1 trade/symbol/day vs 1 per VRZ per side.", htf_v3_sw2h, _ttf(), exec_v3, eod_time, 1),
    ]


def _resolve_rows_1m_inplace(
    rows: list[dict[str, object]],
    eod_time: str,
    fixed_risk_per_trade: float,
    max_notional_cap: float,
    bars_map: dict[tuple[str, str], list[tuple[int, float, float, float, float]]] | None = None,
) -> dict[str, int]:
    """Resolve 5m AMB rows using local 1m bars and recompute Friction / R_Multiple."""
    amb_indices = [
        idx
        for idx, r in enumerate(rows)
        if str(r.get("Note", "")) in ("same_bar_entry_and_sl", "same_bar_target_and_sl", "same_1m_entry_and_sl")
    ]
    if not amb_indices:
        return {}
    if bars_map is None:
        amb_pairs = {(str(rows[i]["Symbol"]), str(rows[i]["Date"])) for i in amb_indices}
        bars_map, _ = load_1m_bars_for_amb_days(amb_pairs)
    counts: dict[str, int] = defaultdict(int)
    for idx in amb_indices:
        r = rows[idx]
        bars = bars_map.get((str(r["Symbol"]), str(r["Date"])))
        if not bars:
            counts["missing_1m"] += 1
            continue
        direction = str(r["Direction"])
        entry_px = float(r["Entry_Price"])
        sl_px = float(r["SL_Price"])
        tgt_px = float(r["Target_Price"])
        rev_ep = int(r["Rev_Epoch"])
        entry_mode = str(r.get("Entry_Mode", "level_limit_offset"))

        out, in_ep, out_ep, exit_px, note = resolve_trade_1m(
            direction, entry_px, sl_px, tgt_px, rev_ep, eod_time, bars, entry_mode=entry_mode
        )
        counts[note] += 1
        r["Outcome"] = out
        r["Note"] = note
        r["Entry_Epoch"] = in_ep
        r["Exit_Epoch"] = out_ep
        r["Entry_Time"] = datetime.fromtimestamp(in_ep).strftime("%H:%M") if in_ep is not None else ""
        r["Exit_Time"] = datetime.fromtimestamp(out_ep).strftime("%H:%M") if out_ep is not None else ""
        r["Is_Amb"] = 1 if note in ("same_1m_entry_and_sl", "same_1m_target_and_sl") else 0

        if exit_px is not None and out not in ("UNFILLED", "INVALID"):
            r["Exit_Price"] = round(exit_px, 4)
            pts = (entry_px - exit_px) if direction == "SHORT" else (exit_px - entry_px)
            r_pts = float(r["R_Pts"])
            qty = int(r["Qty"])
            if fixed_risk_per_trade > 0 and r_pts > 0:
                qty = int(fixed_risk_per_trade // r_pts)
                if max_notional_cap > 0 and entry_px > 0:
                    qty = min(qty, int(max_notional_cap // entry_px))
            gross_rs = qty * pts
            if direction == "LONG":
                fric_rs = calculate_order_friction(entry_px, qty, "BUY") + calculate_order_friction(exit_px, qty, "SELL")
            else:
                fric_rs = calculate_order_friction(entry_px, qty, "SELL") + calculate_order_friction(exit_px, qty, "BUY")
            r["PnL_Pts"] = round(pts, 4)
            r["PnL_Pct"] = round((pts / entry_px) * 100.0, 4) if entry_px > 0 else 0.0
            r["R_Multiple"] = round((pts / r_pts), 4) if r_pts > 0 else 0.0
            r["Qty"] = qty
            r["Gross_Rs"] = round(gross_rs, 2)
            r["Friction_Rs"] = round(fric_rs, 2)
            r["Net_PreTax_Rs"] = round(gross_rs - fric_rs, 2)
        else:
            r["Exit_Price"] = ""
            r["PnL_Pts"] = 0.0
            r["PnL_Pct"] = 0.0
            r["R_Multiple"] = 0.0
            r["Gross_Rs"] = 0.0
            r["Friction_Rs"] = 0.0
            r["Net_PreTax_Rs"] = 0.0
    return dict(counts)


def _summarize_variant(
    v: VariantSpec,
    rows: list[dict[str, object]],
    n_bo: int,
    n_bof: int,
    n_bof_raw: int,
    min_entry_price: float = 100.0,
) -> dict[str, object]:
    """Compute unconstrained R-multiple, PDF expectancy, and rupee metrics for a variant."""
    elig = [
        r
        for r in rows
        if float(r["Entry_Price"]) >= min_entry_price
        and str(r["Outcome"]) not in ("UNFILLED", "INVALID")
    ]
    unfilled = sum(
        1 for r in rows if float(r["Entry_Price"]) >= min_entry_price and str(r["Outcome"]) == "UNFILLED"
    )
    invalid = sum(
        1 for r in rows if float(r["Entry_Price"]) >= min_entry_price and str(r["Outcome"]) == "INVALID"
    )
    wins = sum(1 for r in elig if r["Outcome"] == "WIN")
    losses = sum(1 for r in elig if r["Outcome"] == "LOSS")
    eods = sum(1 for r in elig if r["Outcome"] == "EOD_EXIT")
    amb = sum(1 for r in elig if int(r["Is_Amb"]) == 1)
    filled = len(elig)

    wr = (wins / filled) if filled > 0 else 0.0
    lr = (losses / filled) if filled > 0 else 0.0
    avg_win_r = (
        sum(float(r["R_Multiple"]) for r in elig if float(r["R_Multiple"]) > 0)
        / max(1, sum(1 for r in elig if float(r["R_Multiple"]) > 0))
    )
    avg_loss_r = (
        sum(-float(r["R_Multiple"]) for r in elig if float(r["R_Multiple"]) < 0)
        / max(1, sum(1 for r in elig if float(r["R_Multiple"]) < 0))
    )
    total_r = sum(float(r["R_Multiple"]) for r in elig)
    realized_expectancy_r = (total_r / filled) if filled > 0 else 0.0
    pdf_expectancy_r = (wr * avg_win_r) - ((1.0 - wr) * (avg_loss_r if avg_loss_r > 0 else 1.0))
    p_bof = (n_bof / n_bo * 100.0) if n_bo > 0 else 0.0
    p_bof_raw = (n_bof_raw / n_bo * 100.0) if n_bo > 0 else 0.0

    gross_rs = sum(float(r["Gross_Rs"]) for r in elig)
    fric_rs = sum(float(r["Friction_Rs"]) for r in elig)
    pretax_rs = gross_rs - fric_rs
    tax_rs = 0.30 * pretax_rs if pretax_rs > 0 else 0.0
    posttax_rs = pretax_rs - tax_rs

    gross_pos = sum(float(r["Gross_Rs"]) for r in elig if float(r["Gross_Rs"]) > 0)
    gross_neg = sum(-float(r["Gross_Rs"]) for r in elig if float(r["Gross_Rs"]) < 0)
    pf = (gross_pos / gross_neg) if gross_neg > 0 else 0.0

    return {
        "variant_id": v.variant_id,
        "label": v.label,
        "description": v.description,
        "n_bo": n_bo,
        "n_bof": n_bof,
        "n_bof_raw": n_bof_raw,
        "p_bof_pct": p_bof,
        "p_bof_raw_pct": p_bof_raw,
        "filled": filled,
        "unfilled": unfilled,
        "invalid": invalid,
        "wins": wins,
        "losses": losses,
        "eods": eods,
        "amb": amb,
        "win_rate_pct": wr * 100.0,
        "avg_win_r": avg_win_r,
        "avg_loss_r": avg_loss_r,
        "total_r": total_r,
        "realized_exp_r": realized_expectancy_r,
        "pdf_exp_r": pdf_expectancy_r,
        "pf": pf,
        "gross_rs": gross_rs,
        "fric_rs": fric_rs,
        "pretax_rs": pretax_rs,
        "tax_rs": tax_rs,
        "posttax_rs": posttax_rs,
    }


def _simulate_slot_portfolio(
    rows: list[dict[str, object]],
    max_slots: int = 1,
    capital: float = 100000.0,
    leverage: float = 4.5,
    risk_pct_of_equity: float = 0.01,
    use_risk_sizing: bool = True,
    min_entry_price: float = 100.0,
    tie_key: Literal["bem", "rvol", "depth"] = "bem",
) -> dict[str, object]:
    """Chronological monthly-reset compounded slot simulation with Zerodha friction & 30% FY tax."""
    elig = [
        r
        for r in rows
        if float(r["Entry_Price"]) >= min_entry_price
        and str(r["Outcome"]) not in ("UNFILLED", "INVALID")
        and r.get("Entry_Epoch") is not None
        and r.get("Exit_Epoch") is not None
    ]

    def _sort_k(r: dict[str, object]) -> tuple:
        ep = int(r["Entry_Epoch"])
        if tie_key == "bem":
            return (ep, float(r["BEM_Pct"]), -int(r["Fractal_Depth"]), str(r["Symbol"]))
        if tie_key == "rvol":
            return (ep, -float(r["RVol"]), str(r["Symbol"]))
        return (ep, -int(r["Fractal_Depth"]), float(r["BEM_Pct"]), str(r["Symbol"]))

    elig.sort(key=_sort_k)
    by_day: dict[str, list[dict[str, object]]] = defaultdict(list)
    for r in elig:
        by_day[str(r["Date"])].append(r)

    cur_month = None
    month_eq = capital
    peak_eq = capital
    max_dd_rs = 0.0
    max_dd_pct = 0.0
    fy_pretax: dict[str, float] = defaultdict(float)
    fy_gross: dict[str, float] = defaultdict(float)
    fy_fric: dict[str, float] = defaultdict(float)
    fy_trades: dict[str, int] = defaultdict(int)
    fy_wins: dict[str, int] = defaultdict(int)

    total_trades = 0
    total_wins = 0
    total_losses = 0
    total_eods = 0
    total_amb = 0
    total_r = 0.0

    for d_str in sorted(by_day.keys()):
        ym = d_str[:7]
        if ym != cur_month:
            cur_month = ym
            month_eq = capital
            peak_eq = capital
        start_day_eq = month_eq
        if start_day_eq <= 0:
            continue

        day_list = by_day[d_str]
        active_exits: list[int] = []
        day_pnl_net = 0.0
        fy = get_financial_year(datetime.strptime(d_str, "%Y-%m-%d").date())

        for r in day_list:
            in_ep = int(r["Entry_Epoch"])
            out_ep = int(r["Exit_Epoch"])
            active_exits = [e for e in active_exits if e > in_ep]
            if max_slots > 0 and len(active_exits) >= max_slots:
                continue

            entry_px = float(r["Entry_Price"])
            exit_px = float(r["Exit_Price"]) if r["Exit_Price"] != "" else entry_px
            r_pts = float(r["R_Pts"])
            if entry_px <= 0 or r_pts <= 0:
                continue

            slot_notional = (start_day_eq * leverage) / (max_slots if max_slots > 0 else 1)
            if use_risk_sizing:
                risk_rs = start_day_eq * risk_pct_of_equity
                qty = min(int(risk_rs // r_pts), int(slot_notional // entry_px))
            else:
                qty = int(slot_notional // entry_px)
            if qty <= 0:
                continue

            active_exits.append(out_ep)
            pts = float(r["PnL_Pts"])
            gross_rs = qty * pts
            if str(r["Direction"]) == "LONG":
                fric_rs = calculate_order_friction(entry_px, qty, "BUY") + calculate_order_friction(exit_px, qty, "SELL")
            else:
                fric_rs = calculate_order_friction(entry_px, qty, "SELL") + calculate_order_friction(exit_px, qty, "BUY")
            net_rs = gross_rs - fric_rs
            day_pnl_net += net_rs

            fy_gross[fy] += gross_rs
            fy_fric[fy] += fric_rs
            fy_pretax[fy] += net_rs
            fy_trades[fy] += 1
            total_trades += 1
            total_r += float(r["R_Multiple"])
            if r["Outcome"] == "WIN":
                total_wins += 1
                fy_wins[fy] += 1
            elif r["Outcome"] == "LOSS":
                total_losses += 1
            else:
                total_eods += 1
            if int(r["Is_Amb"]) == 1:
                total_amb += 1

        month_eq += day_pnl_net
        if month_eq > peak_eq:
            peak_eq = month_eq
        dd = peak_eq - month_eq
        if dd > max_dd_rs:
            max_dd_rs = dd
            max_dd_pct = (dd / peak_eq * 100.0) if peak_eq > 0 else 0.0

    tot_gross = sum(fy_gross.values())
    tot_fric = sum(fy_fric.values())
    tot_pretax = sum(fy_pretax.values())
    tot_tax = sum(0.30 * v for v in fy_pretax.values() if v > 0)
    tot_posttax = tot_pretax - tot_tax
    fy_rows = []
    for fy in sorted(fy_pretax.keys()):
        pt = fy_pretax[fy]
        tx = 0.30 * pt if pt > 0 else 0.0
        fy_rows.append({
            "fy": fy,
            "trades": fy_trades[fy],
            "wr": (fy_wins[fy] / fy_trades[fy] * 100.0) if fy_trades[fy] else 0.0,
            "gross": fy_gross[fy],
            "fric": fy_fric[fy],
            "pretax": pt,
            "tax": tx,
            "posttax": pt - tx,
        })

    return {
        "max_slots": max_slots,
        "trades": total_trades,
        "wins": total_wins,
        "losses": total_losses,
        "eods": total_eods,
        "amb": total_amb,
        "wr_pct": (total_wins / total_trades * 100.0) if total_trades else 0.0,
        "total_r": total_r,
        "avg_r": (total_r / total_trades) if total_trades else 0.0,
        "gross_rs": tot_gross,
        "fric_rs": tot_fric,
        "pretax_rs": tot_pretax,
        "tax_rs": tot_tax,
        "posttax_rs": tot_posttax,
        "max_dd_rs": max_dd_rs,
        "max_dd_pct": max_dd_pct,
        "fy_rows": fy_rows,
    }


def _segment_breakdown(rows: list[dict[str, object]], min_entry_price: float = 100.0) -> dict[str, list[dict[str, object]]]:
    elig = [
        r
        for r in rows
        if float(r["Entry_Price"]) >= min_entry_price and str(r["Outcome"]) not in ("UNFILLED", "INVALID")
    ]

    def _agg(groups: dict[str, list[dict[str, object]]], order: list[str] | None = None) -> list[dict[str, object]]:
        keys = order if order is not None else sorted(groups.keys())
        out = []
        for k in keys:
            grp = groups.get(k, [])
            if not grp:
                continue
            w = sum(1 for r in grp if r["Outcome"] == "WIN")
            l = sum(1 for r in grp if r["Outcome"] == "LOSS")
            e = sum(1 for r in grp if r["Outcome"] == "EOD_EXIT")
            tot_r = sum(float(r["R_Multiple"]) for r in grp)
            net_rs = sum(float(r["Net_PreTax_Rs"]) for r in grp)
            out.append({
                "bucket": k,
                "trades": len(grp),
                "w": w,
                "l": l,
                "e": e,
                "wr": (w / len(grp) * 100.0),
                "avg_r": tot_r / len(grp),
                "total_r": tot_r,
                "pretax_rs": net_rs,
            })
        return out

    by_reg: dict[str, list[dict[str, object]]] = defaultdict(list)
    by_bem: dict[str, list[dict[str, object]]] = defaultdict(list)
    by_depth: dict[str, list[dict[str, object]]] = defaultdict(list)
    by_dir: dict[str, list[dict[str, object]]] = defaultdict(list)

    for r in elig:
        by_reg[str(r["Market_Regime"])].append(r)
        bem = float(r["BEM_Pct"])
        if bem <= 0.15:
            bk = "0.00-0.15%"
        elif bem <= 0.30:
            bk = "0.15-0.30%"
        elif bem <= 0.50:
            bk = "0.30-0.50%"
        else:
            bk = "0.50-1.00%+"
        by_bem[bk].append(r)
        d_val = int(r["Fractal_Depth"])
        by_depth[f"{d_val}L/{d_val}R" if d_val < 5 else "5+L/5+R"].append(r)
        by_dir[str(r["Direction"])].append(r)

    return {
        "regime": _agg(by_reg, ["RANGING", "UPTREND", "DOWNTREND"]),
        "bem": _agg(by_bem, ["0.00-0.15%", "0.15-0.30%", "0.30-0.50%", "0.50-1.00%+"]),
        "depth": _agg(by_depth, ["2L/2R", "3L/3R", "4L/4R", "5+L/5+R"]),
        "direction": _agg(by_dir, ["LONG", "SHORT"]),
    }


def _write_ablation_html(
    summaries: list[dict[str, object]],
    slot_summaries: dict[str, dict[str, object]],
    breakdowns: dict[str, dict[str, list[dict[str, object]]]],
    out_html: Path,
    title: str,
) -> Path:
    """Generate standalone interactive HTML ablation dashboard with plain-language summary box."""
    payload = {
        "summaries": summaries,
        "slots": slot_summaries,
        "breakdowns": breakdowns,
    }
    data_json = json.dumps(payload, separators=(",", ":"))
    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>{html.escape(title)}</title>
<style>
  body {{ background:#131722; color:#d1d4dc; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; margin:0; padding:20px; }}
  h1 {{ font-size:20px; margin:0 0 4px 0; color:#fff; }}
  h2 {{ font-size:15px; margin:18px 0 8px 0; color:#fff; }}
  .sub {{ color:#787b86; font-size:12px; margin-bottom:14px; }}
  .table-wrap {{ overflow:auto; border:1px solid #2a2e39; border-radius:8px; background:#1e222d; margin-bottom:14px; }}
  table {{ width:100%; border-collapse:collapse; font-size:12.5px; font-variant-numeric:tabular-nums; }}
  th, td {{ padding:7px 9px; border-bottom:1px solid #2a2e39; text-align:right; white-space:nowrap; }}
  th:first-child, td:first-child {{ text-align:left; font-weight:600; }}
  thead th {{ background:#181c27; color:#787b86; font-size:11px; text-transform:uppercase; }}
  tr.selected {{ background:#1a2639; }}
  tr:hover td {{ background:#262b38; }}
  .btn {{ background:#262b38; color:#d1d4dc; border:1px solid #363a45; border-radius:4px; padding:3px 9px; cursor:pointer; font-size:11.5px; }}
  .btn.active {{ background:#2962ff; border-color:#4ea1ff; color:#fff; font-weight:600; }}
  #expDescBox {{ background:#181c27; border:1px solid #2a2e39; border-left:4px solid #2962ff; border-radius:6px; padding:10px 14px; margin-bottom:16px; font-size:13px; line-height:1.45; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(380px, 1fr)); gap:14px; }}
</style>
</head>
<body>
  <h1>{html.escape(title)}</h1>
  <div class="sub">Trading Instruction V3 (BOF-Aligned) vs. V2 Baseline · Zerodha MIS Friction &amp; 30% Tax · 1m AMB Resolved</div>

  <h2>1. Stepwise Ablation &amp; Q1/Q2 Comparison (Unconstrained Per-Signal Summary)</h2>
  <div class="table-wrap">
    <table id="sumTable">
      <thead>
        <tr>
          <th>Variant</th><th>N_BO</th><th>N_BOF</th><th>P(BOF)</th>
          <th>Filled (Unf/Inv)</th><th>W : L : EOD</th><th>WR %</th><th>AMB</th>
          <th>Total R</th><th>Avg R / Trade</th><th>PDF Exp E</th>
          <th>Gross (&#8377;)</th><th>Friction (&#8377;)</th><th>Post-Tax (&#8377;)</th><th>Inspect</th>
        </tr>
      </thead>
      <tbody id="sumBody"></tbody>
    </table>
  </div>

  <div id="expDescBox"></div>

  <h2>2. Realistic Portfolio Slot Simulation (&#8377;1L Monthly Reset &times; 4.5x MIS, 1% Risk/Trade, Zerodha Friction &amp; 30% FY Tax)</h2>
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th>Variant</th><th>1-Slot Trades (WR)</th><th>1-Slot Avg R</th><th>1-Slot Post-Tax (&#8377;)</th><th>1-Slot Max DD</th>
          <th>5-Slot Trades (WR)</th><th>5-Slot Avg R</th><th>5-Slot Post-Tax (&#8377;)</th><th>5-Slot Max DD</th>
        </tr>
      </thead>
      <tbody id="slotBody"></tbody>
    </table>
  </div>

  <h2>3. Diagnostic Breakdowns for Selected Variant: <span id="selTitle" style="color:#4ea1ff;"></span></h2>
  <div class="grid">
    <div class="table-wrap"><table><thead><tr><th>Market Regime</th><th>Trades</th><th>W:L:E</th><th>WR %</th><th>Avg R</th><th>Total R</th><th>Pre-Tax &#8377;</th></tr></thead><tbody id="bkRegime"></tbody></table></div>
    <div class="table-wrap"><table><thead><tr><th>BEM % Bucket</th><th>Trades</th><th>W:L:E</th><th>WR %</th><th>Avg R</th><th>Total R</th><th>Pre-Tax &#8377;</th></tr></thead><tbody id="bkBem"></tbody></table></div>
    <div class="table-wrap"><table><thead><tr><th>VRZ Fractal Depth</th><th>Trades</th><th>W:L:E</th><th>WR %</th><th>Avg R</th><th>Total R</th><th>Pre-Tax &#8377;</th></tr></thead><tbody id="bkDepth"></tbody></table></div>
    <div class="table-wrap"><table><thead><tr><th>Direction</th><th>Trades</th><th>W:L:E</th><th>WR %</th><th>Avg R</th><th>Total R</th><th>Pre-Tax &#8377;</th></tr></thead><tbody id="bkDir"></tbody></table></div>
  </div>

<script>
const DATA = {data_json};
const sumBody = document.getElementById("sumBody");
const slotBody = document.getElementById("slotBody");
const expDescBox = document.getElementById("expDescBox");
const selTitle = document.getElementById("selTitle");
let selectedId = DATA.summaries[DATA.summaries.length > 4 ? 4 : 0].variant_id;

function fmtRs(v) {{
  const s = v >= 0 ? "+" : "-";
  return s + "&#8377;" + Math.round(Math.abs(v)).toLocaleString("en-IN");
}}
function clr(v) {{ return v >= 0 ? "#26a69a" : "#ef5350"; }}

function render() {{
  sumBody.innerHTML = DATA.summaries.map(s => `
    <tr class="${{s.variant_id === selectedId ? "selected" : ""}}">
      <td>${{s.label}}</td>
      <td>${{s.n_bo.toLocaleString()}}</td>
      <td>${{s.n_bof.toLocaleString()}}</td>
      <td>${{s.p_bof_pct.toFixed(1)}}%</td>
      <td>${{s.filled.toLocaleString()}} (${{s.unfilled}}/${{s.invalid}})</td>
      <td>${{s.wins}} : ${{s.losses}} : ${{s.eods}}</td>
      <td>${{s.win_rate_pct.toFixed(1)}}%</td>
      <td>${{s.amb}}</td>
      <td style="color:${{clr(s.total_r)}};font-weight:700;">${{s.total_r >= 0 ? "+" : ""}}${{s.total_r.toFixed(1)}}R</td>
      <td style="color:${{clr(s.realized_exp_r)}};font-weight:700;">${{s.realized_exp_r >= 0 ? "+" : ""}}${{s.realized_exp_r.toFixed(3)}}R</td>
      <td style="color:${{clr(s.pdf_exp_r)}};">${{s.pdf_exp_r >= 0 ? "+" : ""}}${{s.pdf_exp_r.toFixed(3)}}R</td>
      <td style="color:${{clr(s.gross_rs)}};">${{fmtRs(s.gross_rs)}}</td>
      <td style="color:#f5c542;">&#8377;${{Math.round(s.fric_rs).toLocaleString("en-IN")}}</td>
      <td style="color:${{clr(s.posttax_rs)}};font-weight:700;">${{fmtRs(s.posttax_rs)}}</td>
      <td><button class="btn ${{s.variant_id === selectedId ? "active" : ""}}" onclick="selectVar('${{s.variant_id}}')">Inspect</button></td>
    </tr>
  `).join("");

  slotBody.innerHTML = DATA.summaries.map(s => {{
    const sl = DATA.slots[s.variant_id];
    const s1 = sl["slot1"];
    const s5 = sl["slot5"];
    return `<tr>
      <td>${{s.label}}</td>
      <td>${{s1.trades}} (${{s1.wr_pct.toFixed(1)}}%)</td>
      <td style="color:${{clr(s1.avg_r)}};font-weight:600;">${{s1.avg_r >= 0 ? "+" : ""}}${{s1.avg_r.toFixed(3)}}R</td>
      <td style="color:${{clr(s1.posttax_rs)}};font-weight:700;">${{fmtRs(s1.posttax_rs)}}</td>
      <td>&#8377;${{Math.round(s1.max_dd_rs).toLocaleString("en-IN")}} (${{s1.max_dd_pct.toFixed(1)}}%)</td>
      <td>${{s5.trades}} (${{s5.wr_pct.toFixed(1)}}%)</td>
      <td style="color:${{clr(s5.avg_r)}};font-weight:600;">${{s5.avg_r >= 0 ? "+" : ""}}${{s5.avg_r.toFixed(3)}}R</td>
      <td style="color:${{clr(s5.posttax_rs)}};font-weight:700;">${{fmtRs(s5.posttax_rs)}}</td>
      <td>&#8377;${{Math.round(s5.max_dd_rs).toLocaleString("en-IN")}} (${{s5.max_dd_pct.toFixed(1)}}%)</td>
    </tr>`;
  }}).join("");

  const cur = DATA.summaries.find(s => s.variant_id === selectedId) || DATA.summaries[0];
  expDescBox.innerHTML = `<b>Selected Experiment — ${{cur.label}}:</b> ${{cur.description}} <br><span style="color:#787b86;">Breakout Statistics: ${{cur.n_bo.toLocaleString()}} valid close breakouts &rarr; ${{cur.n_bof_raw.toLocaleString()}} structural BOFs (${{cur.p_bof_raw_pct.toFixed(1)}}%) &rarr; ${{cur.n_bof.toLocaleString()}} strategy-eligible BOFs (${{cur.p_bof_pct.toFixed(1)}}%).</span>`;
  selTitle.textContent = cur.label;

  const bk = DATA.breakdowns[selectedId] || {{}};
  const fillBk = (elId, arr) => {{
    document.getElementById(elId).innerHTML = (arr || []).map(x => `
      <tr>
        <td>${{x.bucket}}</td>
        <td>${{x.trades}}</td>
        <td>${{x.w}}:${{x.l}}:${{x.e}}</td>
        <td>${{x.wr.toFixed(1)}}%</td>
        <td style="color:${{clr(x.avg_r)}};font-weight:600;">${{x.avg_r >= 0 ? "+" : ""}}${{x.avg_r.toFixed(3)}}R</td>
        <td style="color:${{clr(x.total_r)}};">${{x.total_r >= 0 ? "+" : ""}}${{x.total_r.toFixed(1)}}R</td>
        <td style="color:${{clr(x.pretax_rs)}};">${{fmtRs(x.pretax_rs)}}</td>
      </tr>
    `).join("");
  }};
  fillBk("bkRegime", bk.regime);
  fillBk("bkBem", bk.bem);
  fillBk("bkDepth", bk.depth);
  fillBk("bkDir", bk.direction);
}}

window.selectVar = (id) => {{ selectedId = id; render(); }};
render();
</script>
</body>
</html>
"""
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(doc, encoding="utf-8")
    return out_html


def main() -> None:
    parser = argparse.ArgumentParser(description="Run V2 -> V3 BOF stepwise ablation & Q1/Q2 evaluation.")
    parser.add_argument("--data-root", default=r"C:\Guna\Antigravity\Algo-2\Data")
    parser.add_argument("--years", nargs="+", type=int, default=[2026])
    parser.add_argument("--warmup-start", default="2025-12-01")
    parser.add_argument("--start", default="2026-01-01")
    parser.add_argument("--end", default="2026-03-31 23:59:59")
    parser.add_argument("--eod-time", default="15:10")
    parser.add_argument("--min-entry-price", type=float, default=100.0)
    parser.add_argument("--resolve-1m", action="store_true", default=True)
    parser.add_argument("--no-resolve-1m", dest="resolve_1m", action="store_false")
    parser.add_argument("--mode", choices=["ablation", "isolation"], default="ablation")
    parser.add_argument("--out-html", default=r"output\bof_v3_q1_2026_report.html")
    parser.add_argument("--out-csv", default=r"output\bof_v3_q1_2026_best_trades.csv")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    t0 = time.perf_counter()
    variants = _build_isolation_variants(eod_time=args.eod_time) if args.mode == "isolation" else _build_q1_variants(eod_time=args.eod_time)

    # Discover symbols that exist in at least one target year folder
    symbols = list_available_symbols(args.data_root)
    active_symbols: list[str] = []
    for sym in symbols:
        for y in args.years:
            ydir = Path(args.data_root) / f"nifty_total_market_5m_{y}"
            if any((ydir / nm).exists() for nm in (f"{sym}.NS_5m.csv", f"{sym}_5m.csv", f"{sym}.csv")):
                active_symbols.append(sym)
                break

    print(f"Running {len(variants)} variants across {len(active_symbols)} symbols ({args.start} to {args.end[:10]}, eod={args.eod_time})...", flush=True)
    tasks = [
        (sym, args.data_root, args.years, args.warmup_start, args.start, args.end, variants)
        for sym in active_symbols
    ]

    agg_rows: dict[str, list[dict[str, object]]] = {v.variant_id: [] for v in variants}
    agg_n_bo: dict[str, int] = {v.variant_id: 0 for v in variants}
    agg_n_bof: dict[str, int] = {v.variant_id: 0 for v in variants}
    agg_n_bof_raw: dict[str, int] = {v.variant_id: 0 for v in variants}
    errors: list[tuple[str, str]] = []

    done_cnt = 0
    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(_evaluate_symbol_for_variants, t) for t in tasks]
        for fut in as_completed(futures):
            sym, res_map, err = fut.result()
            done_cnt += 1
            if done_cnt % 100 == 0 or done_cnt == len(tasks):
                print(f"  Progress: {done_cnt}/{len(tasks)} symbols ({time.perf_counter()-t0:.1f}s)", flush=True)
            if err is not None:
                errors.append((sym, err))
                continue
            for vid, d_res in res_map.items():
                agg_rows[vid].extend(d_res["rows"])
                agg_n_bo[vid] += int(d_res["n_bo"])
                agg_n_bof[vid] += int(d_res["n_bof"])
                agg_n_bof_raw[vid] += int(d_res["n_bof_raw"])

    if args.resolve_1m:
        print("Resolving 5m same-bar AMB rows on 1-minute bars (single batch)...", flush=True)
        union_amb_pairs: set[tuple[str, str]] = set()
        for v in variants:
            for r in agg_rows[v.variant_id]:
                if str(r.get("Note", "")) in ("same_bar_entry_and_sl", "same_bar_target_and_sl", "same_1m_entry_and_sl"):
                    union_amb_pairs.add((str(r["Symbol"]), str(r["Date"])))
        shared_bars_map, _ = load_1m_bars_for_amb_days(union_amb_pairs) if union_amb_pairs else ({}, set())
        for v in variants:
            rows = agg_rows[v.variant_id]
            cnts = _resolve_rows_1m_inplace(
                rows,
                eod_time=args.eod_time,
                fixed_risk_per_trade=v.exec_config.fixed_risk_per_trade,
                max_notional_cap=v.exec_config.max_notional_cap,
                bars_map=shared_bars_map,
            )
            if cnts:
                print(f"  {v.variant_id}: 1m resolved {cnts}", flush=True)

    summaries: list[dict[str, object]] = []
    slot_summaries: dict[str, dict[str, object]] = {}
    breakdowns: dict[str, dict[str, list[dict[str, object]]]] = {}

    for v in variants:
        rows = agg_rows[v.variant_id]
        rows.sort(key=lambda r: (str(r["Date"]), str(r["Rev_Time"]), str(r["Symbol"])))
        sm = _summarize_variant(
            v,
            rows,
            n_bo=agg_n_bo[v.variant_id],
            n_bof=agg_n_bof[v.variant_id],
            n_bof_raw=agg_n_bof_raw[v.variant_id],
            min_entry_price=args.min_entry_price,
        )
        summaries.append(sm)
        tie = "rvol" if v.variant_id.startswith("s0_") or v.variant_id.startswith("s1_") else "bem"
        use_rs = not (v.variant_id.startswith("s0_") or v.variant_id.startswith("s1_"))
        slot_summaries[v.variant_id] = {
            "slot1": _simulate_slot_portfolio(rows, max_slots=1, use_risk_sizing=use_rs, min_entry_price=args.min_entry_price, tie_key=tie),
            "slot5": _simulate_slot_portfolio(rows, max_slots=5, use_risk_sizing=use_rs, min_entry_price=args.min_entry_price, tie_key=tie),
        }
        breakdowns[v.variant_id] = _segment_breakdown(rows, min_entry_price=args.min_entry_price)

    print("\n=== STEPWISE ABLATION SUMMARY ===")
    for sm in summaries:
        sl = slot_summaries[sm["variant_id"]]
        print(
            f"{sm['label']:<58} | N_BO={sm['n_bo']:5d} N_BOF={sm['n_bof']:4d} P={sm['p_bof_pct']:4.1f}% | "
            f"Fill={sm['filled']:4d} (W:L:E={sm['wins']}:{sm['losses']}:{sm['eods']}) WR={sm['win_rate_pct']:4.1f}% AMB={sm['amb']:3d} | "
            f"TotR={sm['total_r']:+7.1f}R AvgR={sm['realized_exp_r']:+.3f}R | "
            f"UncappedPostTax=Rs.{sm['posttax_rs']:+10,.0f} | "
            f"1Slot={sl['slot1']['posttax_rs']:+8,.0f} (DD {sl['slot1']['max_dd_pct']:.1f}%) | "
            f"5Slot={sl['slot5']['posttax_rs']:+8,.0f} (DD {sl['slot5']['max_dd_pct']:.1f}%)"
        )

    # Export CSV for primary V3 full variant (s4a_v3_perday_swing2h) or best variant
    best_sm = max(summaries, key=lambda s: float(s["realized_exp_r"]))
    best_rows = agg_rows[str(best_sm["variant_id"])]
    out_csv = Path(args.out_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    if best_rows:
        with out_csv.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(best_rows[0].keys()))
            writer.writeheader()
            writer.writerows(best_rows)

    out_html = _write_ablation_html(
        summaries=summaries,
        slot_summaries=slot_summaries,
        breakdowns=breakdowns,
        out_html=Path(args.out_html),
        title=f"BOF V3 Ablation Report — {args.start} to {args.end[:10]}",
    )
    print(f"\nCompleted in {time.perf_counter()-t0:.2f}s (errors={len(errors)})")
    print(f"Best AvgR Variant: {best_sm['label']} -> CSV: {out_csv.resolve()}")
    print(f"HTML Dashboard: {out_html.resolve()}")


if __name__ == "__main__":
    main()
