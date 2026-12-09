"""10+ Year (2016-2026) BOF V3 Comparative Runner: Documented PDF & V3 Variants Only.

Runs V2 Baseline plus all variations documented in `ssrn-5851462.pdf` and
`Trading_Instruction_V3_BOF_Aligned` across the full multi-year universe (2016-2026),
evaluates Question 1 (per-day vs lifetime VRZ cap) and Question 2 (Swing 2h/30m vs
EMA20/ADX14 vs no regime), resolves 5m AMB rows on 1m bars, applies Zerodha MIS
friction + 30% FY tax, and outputs `output/bof_v3_10y_report.html`.
"""

from __future__ import annotations

import argparse
import html
import json
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

from data_loader import list_available_symbols, load_symbol_5m_candles
from execution import ExecutionConfig, IntradayTradeExecutor, TradeOutcome, compute_trade_plan
from htf_sr import Candle, HTFSRConfig, HTFSREngine, MarketRegime, SRState
from resolve_amb_1m import load_1m_bars_for_amb_days, resolve_trade_1m
from run_10y_simulation import calculate_order_friction, get_financial_year
from ttf_reversal import TTFConfig, TTFReversalEngine


@dataclass(frozen=True, slots=True)
class TenYearVariant:
    variant_id: str
    group: str
    label: str
    description: str
    htf_mode: Literal["v2", "v3", "v3_30m_only"]
    regime_source: Literal["none", "swing_2h", "swing_30m", "ema_adx"]
    ttf_config: TTFConfig
    exec_config: ExecutionConfig
    max_trades_per_symbol_per_day: int = 0
    eod_time: str = "15:10"


def _build_10y_variants(eod_time: str = "15:10") -> list[TenYearVariant]:
    """Strictly the unified BOF strategy from ssrn-5851462.pdf (+ V3 30m/2h HTF & V2 Baseline)."""
    ttf_pdf = TTFConfig.v3_bof_preset(
        require_full_htf_levels=True,
        bof_cap_scope="per_vrz_lifetime",
        regime_filter_enabled=True,
        target_mode="fixed_3r",
        min_body_to_range_ratio=0.35,
        max_candle_atr_mult=2.5,
        no_new_entry_after_time="14:45",
    )
    exec_v2 = ExecutionConfig(entry_offset_pct=0.001, sl_offset_pct=0.001, one_trade_per_day=True)
    exec_pdf = ExecutionConfig.v3_bof_preset(
        sl_buffer_pct=0.0,
        target_mode="fixed_3r",
        fixed_risk_per_trade=1000.0,
        max_notional_cap=450000.0,
        one_trade_per_day=False,
    )

    return [
        TenYearVariant(
            "v2_baseline",
            "Control (V2)",
            "0. V2 Baseline (15:10 EOD)",
            "Current V2 rules (30m+2h HTF, Scenarios 1-3, 0.1% limit entry, reversed-candle SL, 5m pivot target, 1 trade/symbol/day).",
            "v2",
            "none",
            TTFConfig(require_full_htf_levels=True),
            exec_v2,
            1,
            eod_time,
        ),
        TenYearVariant(
            "v3_bof_unified",
            "V3 Unified (30m+2h HTF)",
            "1. Unified V3 BOF-Strict (30m+2h VRZ, Pure Price Regime, 3R)",
            "All PDF BOF rules combined as one strategy on V3's 30m+2h HTF VRZ engine: close breakout, BEM<=1%, immediate t+1 failure + struct break, body>=0.35, ATR<=2.5x, 1 BOF/VRZ/side, indicator-free 2h swing regime, t+2 Open fill, 2-bar extreme SL, fixed 3R, 14:45 cutoff, risk sizing.",
            "v3",
            "swing_2h",
            ttf_pdf,
            exec_pdf,
            0,
            eod_time,
        ),
        TenYearVariant(
            "pdf_bof_literal_30m",
            "PDF Literal (30m-Only VRZ)",
            "2. Literal PDF BOF (30m-Only VRZ, 30m Swing Regime, 3R)",
            "Exact ssrn-5851462 unified strategy on 30m-only VRZs (no 2h confirmation) + indicator-free 30m swing regime + all PDF BOF, BEM, structural break, 1-BOF/VRZ/side, t+2 Open, extreme SL, fixed 3R, and risk sizing rules.",
            "v3_30m_only",
            "swing_30m",
            ttf_pdf,
            exec_pdf,
            0,
            eod_time,
        ),
    ]


def _run_symbol_10y(
    task: tuple[str, str, list[int], list[TenYearVariant], float]
) -> tuple[str, dict[str, dict[str, object]], str | None]:
    sym, data_root, years, variants, min_entry_price = task
    try:
        candles = load_symbol_5m_candles(data_root=data_root, symbol=sym, years=years)
        if not candles:
            return sym, {}, None

        by_day: dict[date, list[Candle]] = defaultdict(list)
        for c in candles:
            by_day[c.timestamp.date()].append(c)
        ordered_days = sorted(by_day.keys())

        has_v2 = any(v.htf_mode == "v2" for v in variants)
        has_v3 = any(v.htf_mode == "v3" for v in variants)
        has_v3_30m = any(v.htf_mode == "v3_30m_only" for v in variants)

        htf_v2 = HTFSREngine(config=HTFSRConfig()) if has_v2 else None
        htf_v3 = HTFSREngine(config=HTFSRConfig.v3_bof_preset(regime_method="swing_structure")) if has_v3 else None
        htf_v3_30m = (
            HTFSREngine(config=HTFSRConfig.v3_bof_preset(require_2h_confirmation=False, regime_method="swing_structure"))
            if has_v3_30m
            else None
        )

        recent_5m: list[Candle] = []
        last_c_v2: Candle | None = None
        last_c_v3: Candle | None = None
        last_c_30m: Candle | None = None

        bof_counts_by_var: dict[str, dict[tuple[str, float, datetime, str], int]] = {
            v.variant_id: {} for v in variants
        }
        results: dict[str, dict[str, object]] = {
            v.variant_id: {"rows": [], "n_bo": 0, "n_bof": 0, "n_bof_raw": 0}
            for v in variants
        }

        for idx_d, d in enumerate(ordered_days):
            day_candles = by_day[d]
            if idx_d >= 20:
                intraday_by_eod: dict[tuple[int, int], list[Candle]] = {}

                state_v2 = (
                    htf_v2._compute_state(as_of=last_c_v2.timestamp + timedelta(minutes=5))
                    if (htf_v2 is not None and last_c_v2 is not None)
                    else None
                )
                state_v3_by_reg: dict[str, SRState] = {}
                if htf_v3 is not None and last_c_v3 is not None:
                    base_st = htf_v3._compute_state(as_of=last_c_v3.timestamp + timedelta(minutes=5))
                    reg_sw30 = htf_v3._classify_swing_regime(timeframe="30m")
                    state_v3_by_reg = {
                        "swing_2h": replace(base_st, market_regime=base_st.regime_swing),
                        "swing_30m": replace(base_st, market_regime=reg_sw30),
                        "ema_adx": replace(base_st, market_regime=base_st.regime_ema_adx),
                        "none": replace(base_st, market_regime=MarketRegime.RANGING),
                    }
                state_30m_by_reg: dict[str, SRState] = {}
                if htf_v3_30m is not None and last_c_30m is not None:
                    base_30 = htf_v3_30m._compute_state(as_of=last_c_30m.timestamp + timedelta(minutes=5))
                    reg_30_sw30 = htf_v3_30m._classify_swing_regime(timeframe="30m")
                    state_30m_by_reg = {
                        "swing_2h": replace(base_30, market_regime=base_30.regime_swing),
                        "swing_30m": replace(base_30, market_regime=reg_30_sw30),
                        "ema_adx": replace(base_30, market_regime=base_30.regime_ema_adx),
                        "none": replace(base_30, market_regime=MarketRegime.RANGING),
                    }

                for v in variants:
                    if v.htf_mode == "v2":
                        htf_state = state_v2
                    elif v.htf_mode == "v3_30m_only":
                        htf_state = state_30m_by_reg.get(v.regime_source)
                    else:
                        htf_state = state_v3_by_reg.get(v.regime_source)
                    if htf_state is None:
                        continue

                    ttf = TTFReversalEngine(
                        htf_levels=htf_state,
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

                    eh, em = map(int, v.eod_time.split(":"))
                    eod_hm = (eh, em)
                    intraday_bars = intraday_by_eod.get(eod_hm)
                    if intraday_bars is None:
                        intraday_bars = [c for c in day_candles if (c.timestamp.hour, c.timestamp.minute) < eod_hm]
                        intraday_by_eod[eod_hm] = intraday_bars
                    if not intraday_bars:
                        continue
                    all_day_sigs = [
                        sig
                        for st in day_ttf_states
                        for sig in st.new_signals
                        if (sig.reversal_time.hour, sig.reversal_time.minute) < eod_hm
                    ]

                    taken_today = 0
                    busy_until_ts: datetime | None = None
                    for sig in all_day_sigs:
                        if v.max_trades_per_symbol_per_day > 0 and taken_today >= v.max_trades_per_symbol_per_day:
                            break
                        if busy_until_ts is not None and sig.reversal_time < busy_until_ts:
                            continue

                        plan, _ = compute_trade_plan(sym, sig, v.exec_config)
                        if plan is None or plan.entry_price < min_entry_price:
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
                            rec = ex.close_eod(intraday_bars[-1])

                        taken_today += 1
                        if (
                            rec.outcome in (TradeOutcome.UNFILLED, TradeOutcome.INVALID)
                            or rec.entry_time is None
                            or rec.exit_time is None
                            or rec.exit_price is None
                        ):
                            continue
                        busy_until_ts = rec.exit_time

                        entry_px = rec.actual_entry_price if rec.actual_entry_price is not None else plan.entry_price
                        if entry_px < min_entry_price:
                            continue
                        sl_px = rec.actual_sl_price if rec.actual_sl_price is not None else plan.sl_price
                        tgt_px = rec.actual_target_price if rec.actual_target_price is not None else plan.target_price
                        r_pts = rec.actual_risk_per_share if rec.actual_risk_per_share > 0 else plan.risk_per_share
                        qty = rec.actual_qty if rec.actual_qty > 0 else (int(450000.0 // entry_px) if entry_px > 0 else 0)
                        gross_rs = qty * rec.pnl_points
                        if plan.direction == "LONG":
                            fric_rs = calculate_order_friction(entry_px, qty, "BUY") + calculate_order_friction(rec.exit_price, qty, "SELL")
                        else:
                            fric_rs = calculate_order_friction(entry_px, qty, "SELL") + calculate_order_friction(rec.exit_price, qty, "BUY")

                        v_res["rows"].append({
                            "Symbol": sym,
                            "Date": d.strftime("%Y-%m-%d"),
                            "Direction": plan.direction,
                            "Market_Regime": plan.market_regime,
                            "BEM_Pct": round(plan.bem_pct * 100.0, 4),
                            "Fractal_Depth": plan.fractal_depth,
                            "Rev_Epoch": int(plan.reversal_time.timestamp()),
                            "Entry_Mode": plan.entry_mode,
                            "Entry_Price": round(entry_px, 4),
                            "SL_Price": round(sl_px, 4),
                            "Target_Price": round(tgt_px, 4),
                            "Exit_Price": round(rec.exit_price, 4),
                            "R_Pts": round(r_pts, 4),
                            "Entry_Epoch": int(rec.entry_time.timestamp()),
                            "Exit_Epoch": int(rec.exit_time.timestamp()),
                            "Outcome": rec.outcome.value,
                            "Note": rec.note,
                            "PnL_Pts": round(rec.pnl_points, 4),
                            "R_Multiple": round(rec.r_multiple, 4),
                            "Qty": qty,
                            "Gross_Rs": round(gross_rs, 2),
                            "Friction_Rs": round(fric_rs, 2),
                            "Net_PreTax_Rs": round(gross_rs - fric_rs, 2),
                            "Is_Amb": 1 if rec.note in ("same_bar_entry_and_sl", "same_bar_target_and_sl") else 0,
                        })

            for c in day_candles:
                if htf_v2 is not None:
                    htf_v2.resampler.update(c)
                    last_c_v2 = c
                if htf_v3 is not None:
                    htf_v3.resampler.update(c)
                    last_c_v3 = c
                if htf_v3_30m is not None:
                    htf_v3_30m.resampler.update(c)
                    last_c_30m = c
            recent_5m.extend(day_candles)
            if len(recent_5m) > 150:
                recent_5m = recent_5m[-150:]

        return sym, results, None
    except Exception as exc:
        return sym, {}, str(exc)


def _resolve_v3_1m_rows(
    variants: list[TenYearVariant],
    agg_rows: dict[str, list[dict[str, object]]],
    eod_time: str,
) -> None:
    """Resolve 5m AMB rows across all V3 variants in one batched 1m DuckDB query."""
    union_pairs: set[tuple[str, str]] = set()
    for v in variants:
        if v.htf_mode == "v2":
            continue
        for r in agg_rows[v.variant_id]:
            if str(r.get("Note", "")) in ("same_bar_entry_and_sl", "same_bar_target_and_sl"):
                union_pairs.add((str(r["Symbol"]), str(r["Date"])))
    if not union_pairs:
        return

    print(f"Resolving {len(union_pairs)} V3 5m AMB (Symbol, Date) pairs on 1-minute bars...", flush=True)
    bars_map, missing = load_1m_bars_for_amb_days(union_pairs)
    print(f"  Loaded 1m data for {len(union_pairs) - len(missing)}/{len(union_pairs)} pairs.", flush=True)

    for v in variants:
        if v.htf_mode == "v2":
            continue
        rows = agg_rows[v.variant_id]
        kept: list[dict[str, object]] = []
        cnts: dict[str, int] = defaultdict(int)
        for r in rows:
            if str(r.get("Note", "")) not in ("same_bar_entry_and_sl", "same_bar_target_and_sl"):
                kept.append(r)
                continue
            bars = bars_map.get((str(r["Symbol"]), str(r["Date"])))
            if not bars:
                cnts["missing_1m"] += 1
                kept.append(r)
                continue
            direction = str(r["Direction"])
            entry_px = float(r["Entry_Price"])
            sl_px = float(r["SL_Price"])
            tgt_px = float(r["Target_Price"])
            rev_ep = int(r["Rev_Epoch"])
            out, in_ep, out_ep, exit_px, note = resolve_trade_1m(
                direction, entry_px, sl_px, tgt_px, rev_ep, eod_time, bars, entry_mode=str(r["Entry_Mode"])
            )
            cnts[note] += 1
            if out in ("UNFILLED", "INVALID") or exit_px is None or in_ep is None or out_ep is None:
                continue
            pts = (entry_px - exit_px) if direction == "SHORT" else (exit_px - entry_px)
            r_pts = float(r["R_Pts"])
            qty = int(r["Qty"])
            gross_rs = qty * pts
            if direction == "LONG":
                fric_rs = calculate_order_friction(entry_px, qty, "BUY") + calculate_order_friction(exit_px, qty, "SELL")
            else:
                fric_rs = calculate_order_friction(entry_px, qty, "SELL") + calculate_order_friction(exit_px, qty, "BUY")
            r["Outcome"] = out
            r["Note"] = note
            r["Entry_Epoch"] = in_ep
            r["Exit_Epoch"] = out_ep
            r["Exit_Price"] = round(exit_px, 4)
            r["PnL_Pts"] = round(pts, 4)
            r["R_Multiple"] = round((pts / r_pts), 4) if r_pts > 0 else 0.0
            r["Gross_Rs"] = round(gross_rs, 2)
            r["Friction_Rs"] = round(fric_rs, 2)
            r["Net_PreTax_Rs"] = round(gross_rs - fric_rs, 2)
            r["Is_Amb"] = 1 if note in ("same_1m_entry_and_sl", "same_1m_target_and_sl") else 0
            kept.append(r)
        agg_rows[v.variant_id] = kept
        if cnts:
            print(f"  {v.variant_id}: {dict(cnts)}", flush=True)


def _eval_portfolio_10y(
    rows: list[dict[str, object]],
    max_slots: int,
    use_risk_sizing: bool,
    capital: float = 100000.0,
    leverage: float = 4.5,
    risk_pct: float = 0.01,
) -> dict[str, object]:
    """Monthly-reset compounded 10Y portfolio simulation with Zerodha friction & 30% FY tax."""
    elig = sorted(
        rows,
        key=lambda r: (int(r["Entry_Epoch"]), float(r["BEM_Pct"]), -int(r["Fractal_Depth"]), str(r["Symbol"])),
    )

    by_day: dict[str, list[dict[str, object]]] = defaultdict(list)
    for r in elig:
        by_day[str(r["Date"])].append(r)

    cur_month = None
    month_eq = capital
    peak_eq = capital
    max_dd_rs = 0.0
    max_dd_pct = 0.0

    fy_gross: dict[str, float] = defaultdict(float)
    fy_fric: dict[str, float] = defaultdict(float)
    fy_pretax: dict[str, float] = defaultdict(float)
    fy_trades: dict[str, int] = defaultdict(int)
    fy_wins: dict[str, int] = defaultdict(int)
    fy_r: dict[str, float] = defaultdict(float)

    tot_trades = 0
    tot_wins = 0
    tot_losses = 0
    tot_eods = 0
    tot_amb = 0
    tot_r = 0.0

    for d_str in sorted(by_day.keys()):
        ym = d_str[:7]
        if ym != cur_month:
            cur_month = ym
            month_eq = capital
            peak_eq = capital
        start_day_eq = month_eq
        if start_day_eq <= 0:
            continue

        active_exits: list[int] = []
        day_net = 0.0
        fy = get_financial_year(datetime.strptime(d_str, "%Y-%m-%d").date())

        for r in by_day[d_str]:
            in_ep = int(r["Entry_Epoch"])
            out_ep = int(r["Exit_Epoch"])
            active_exits = [e for e in active_exits if e > in_ep]
            if max_slots > 0 and len(active_exits) >= max_slots:
                continue

            entry_px = float(r["Entry_Price"])
            exit_px = float(r["Exit_Price"])
            r_pts = float(r["R_Pts"])
            if entry_px <= 0 or r_pts <= 0:
                continue

            slot_notional = (start_day_eq * leverage) / (max_slots if max_slots > 0 else 1)
            if use_risk_sizing:
                qty = min(int((start_day_eq * risk_pct) // r_pts), int(slot_notional // entry_px))
            else:
                qty = int(slot_notional // entry_px)
            if qty <= 0:
                continue

            active_exits.append(out_ep)
            gross_rs = qty * float(r["PnL_Pts"])
            if str(r["Direction"]) == "LONG":
                fric_rs = calculate_order_friction(entry_px, qty, "BUY") + calculate_order_friction(exit_px, qty, "SELL")
            else:
                fric_rs = calculate_order_friction(entry_px, qty, "SELL") + calculate_order_friction(exit_px, qty, "BUY")
            net_rs = gross_rs - fric_rs
            day_net += net_rs

            r_mult = float(r["R_Multiple"])
            fy_gross[fy] += gross_rs
            fy_fric[fy] += fric_rs
            fy_pretax[fy] += net_rs
            fy_trades[fy] += 1
            fy_r[fy] += r_mult
            tot_trades += 1
            tot_r += r_mult
            if r["Outcome"] == "WIN":
                tot_wins += 1
                fy_wins[fy] += 1
            elif r["Outcome"] == "LOSS":
                tot_losses += 1
            else:
                tot_eods += 1
            if int(r["Is_Amb"]) == 1:
                tot_amb += 1

        month_eq += day_net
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
    fy_list = []
    for fy in sorted(fy_pretax.keys()):
        pt = fy_pretax[fy]
        tx = 0.30 * pt if pt > 0 else 0.0
        fy_list.append({
            "fy": fy,
            "trades": fy_trades[fy],
            "wr_pct": (fy_wins[fy] / fy_trades[fy] * 100.0) if fy_trades[fy] else 0.0,
            "tot_r": fy_r[fy],
            "gross": fy_gross[fy],
            "fric": fy_fric[fy],
            "pretax": pt,
            "tax": tx,
            "posttax": pt - tx,
        })

    return {
        "trades": tot_trades,
        "wins": tot_wins,
        "losses": tot_losses,
        "eods": tot_eods,
        "amb": tot_amb,
        "wr_pct": (tot_wins / tot_trades * 100.0) if tot_trades else 0.0,
        "tot_r": tot_r,
        "avg_r": (tot_r / tot_trades) if tot_trades else 0.0,
        "gross_rs": tot_gross,
        "fric_rs": tot_fric,
        "pretax_rs": tot_pretax,
        "tax_rs": tot_tax,
        "posttax_rs": tot_posttax,
        "max_dd_rs": max_dd_rs,
        "max_dd_pct": max_dd_pct,
        "fy_rows": fy_list,
    }


def _unconstrained_stats(
    v: TenYearVariant,
    rows: list[dict[str, object]],
    n_bo: int,
    n_bof: int,
    n_bof_raw: int,
) -> dict[str, object]:
    n = len(rows)
    w = sum(1 for r in rows if r["Outcome"] == "WIN")
    l = sum(1 for r in rows if r["Outcome"] == "LOSS")
    e = sum(1 for r in rows if r["Outcome"] == "EOD_EXIT")
    amb = sum(1 for r in rows if int(r["Is_Amb"]) == 1)
    tot_r = sum(float(r["R_Multiple"]) for r in rows)
    avg_r = (tot_r / n) if n else 0.0
    wr = (w / n) if n else 0.0
    avg_w_r = sum(float(r["R_Multiple"]) for r in rows if float(r["R_Multiple"]) > 0) / max(1, sum(1 for r in rows if float(r["R_Multiple"]) > 0))
    avg_l_r = sum(-float(r["R_Multiple"]) for r in rows if float(r["R_Multiple"]) < 0) / max(1, sum(1 for r in rows if float(r["R_Multiple"]) < 0))
    pdf_exp_r = (wr * avg_w_r) - ((1.0 - wr) * (avg_l_r if avg_l_r > 0 else 1.0))

    gross = sum(float(r["Gross_Rs"]) for r in rows)
    fric = sum(float(r["Friction_Rs"]) for r in rows)
    pretax = gross - fric
    tax = 0.30 * pretax if pretax > 0 else 0.0
    posttax = pretax - tax

    return {
        "variant_id": v.variant_id,
        "group": v.group,
        "label": v.label,
        "description": v.description,
        "n_bo": n_bo,
        "n_bof": n_bof,
        "n_bof_raw": n_bof_raw,
        "p_bof_pct": (n_bof / n_bo * 100.0) if n_bo else 0.0,
        "filled": n,
        "wins": w,
        "losses": l,
        "eods": e,
        "amb": amb,
        "wr_pct": wr * 100.0,
        "tot_r": tot_r,
        "avg_r": avg_r,
        "pdf_exp_r": pdf_exp_r,
        "gross_rs": gross,
        "fric_rs": fric,
        "pretax_rs": pretax,
        "posttax_rs": posttax,
    }


def _write_10y_html(
    summaries: list[dict[str, object]],
    portfolios: dict[str, dict[str, dict[str, object]]],
    out_html: Path,
    title: str,
) -> Path:
    data_json = json.dumps({"summaries": summaries, "portfolios": portfolios}, separators=(",", ":"))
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
  .controls {{ display:flex; gap:10px; margin-bottom:12px; align-items:center; flex-wrap:wrap; }}
  select {{ background:#1e222d; color:#fff; border:1px solid #363a45; padding:6px 10px; border-radius:6px; font-size:13px; }}
  .table-wrap {{ overflow:auto; border:1px solid #2a2e39; border-radius:8px; background:#1e222d; margin-bottom:16px; }}
  table {{ width:100%; border-collapse:collapse; font-size:12.5px; font-variant-numeric:tabular-nums; }}
  th, td {{ padding:7px 9px; border-bottom:1px solid #2a2e39; text-align:right; white-space:nowrap; }}
  th:first-child, td:first-child {{ text-align:left; font-weight:600; }}
  thead th {{ background:#181c27; color:#787b86; font-size:11px; text-transform:uppercase; }}
  tr.selected {{ background:#1a2639; }}
  tr:hover td {{ background:#262b38; }}
  .btn {{ background:#262b38; color:#d1d4dc; border:1px solid #363a45; border-radius:4px; padding:3px 8px; cursor:pointer; font-size:11.5px; }}
  .btn.active {{ background:#2962ff; border-color:#4ea1ff; color:#fff; font-weight:600; }}
  #expDescBox {{ background:#181c27; border:1px solid #2a2e39; border-left:4px solid #2962ff; border-radius:6px; padding:10px 14px; margin-bottom:16px; font-size:13px; line-height:1.45; }}
</style>
</head>
<body>
  <h1>{html.escape(title)}</h1>
  <div class="sub">10+ Year Evaluation (2016–2026) · Unified PDF BOF Strategy (`ssrn-5851462.pdf`) vs. V2 Baseline · Monthly ₹1L Reset + 4.5x MIS + Zerodha Friction + 30% FY Tax</div>

  <div class="controls">
    <label>Portfolio Mode (FY Table):
      <select id="slotSel">
        <option value="slot1">1-Slot Non-Overlapping</option>
        <option value="slot5">5-Slot Non-Overlapping</option>
      </select>
    </label>
  </div>

  <h2>1. 10-Year Overall Comparison (Unified PDF BOF vs. V2 Baseline)</h2>
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th>Variant</th><th>N_BO</th><th>N_BOF</th><th>P(BOF)</th>
          <th>Filled</th><th>W : L : EOD</th><th>WR %</th><th>AMB</th>
          <th>Total R</th><th>Avg R</th><th>PDF Exp E</th>
          <th>Unconst. Gross (&#8377;)</th><th>Unconst. Post-Tax (&#8377;)</th>
          <th>1-Slot Post-Tax (DD)</th><th>5-Slot Post-Tax (DD)</th><th>FY Detail</th>
        </tr>
      </thead>
      <tbody id="mainBody"></tbody>
    </table>
  </div>

  <div id="expDescBox"></div>

  <h2>2. Financial Year (FY) Breakdown: <span id="fyTitle" style="color:#4ea1ff;"></span></h2>
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th>Financial Year</th><th>Trades</th><th>Win Rate</th><th>Total R</th>
          <th>Gross (&#8377;)</th><th>Zerodha Friction (&#8377;)</th><th>Pre-Tax (&#8377;)</th><th>30% Tax (&#8377;)</th><th>Post-Tax (&#8377;)</th>
        </tr>
      </thead>
      <tbody id="fyBody"></tbody>
    </table>
  </div>

<script>
const DATA = {data_json};
const slotSel = document.getElementById("slotSel");
const mainBody = document.getElementById("mainBody");
const fyBody = document.getElementById("fyBody");
const expDescBox = document.getElementById("expDescBox");
const fyTitle = document.getElementById("fyTitle");
let selVid = DATA.summaries[1] ? DATA.summaries[1].variant_id : DATA.summaries[0].variant_id;

function fmtRs(v) {{
  const s = v >= 0 ? "+" : "-";
  return s + "&#8377;" + Math.round(Math.abs(v)).toLocaleString("en-IN");
}}
function clr(v) {{ return v >= 0 ? "#26a69a" : "#ef5350"; }}

function render() {{
  const slotMode = slotSel.value;
  const sums = DATA.summaries;
  const ports = DATA.portfolios;
  mainBody.innerHTML = sums.map(s => {{
    const p1 = ports[s.variant_id].slot1;
    const p5 = ports[s.variant_id].slot5;
    return `<tr class="${{s.variant_id === selVid ? "selected" : ""}}">
      <td>${{s.label}}</td>
      <td>${{s.n_bo.toLocaleString()}}</td>
      <td>${{s.n_bof.toLocaleString()}}</td>
      <td>${{s.p_bof_pct.toFixed(1)}}%</td>
      <td>${{s.filled.toLocaleString()}}</td>
      <td>${{s.wins.toLocaleString()}} : ${{s.losses.toLocaleString()}} : ${{s.eods.toLocaleString()}}</td>
      <td>${{s.wr_pct.toFixed(1)}}%</td>
      <td>${{s.amb}}</td>
      <td style="color:${{clr(s.tot_r)}};font-weight:700;">${{s.tot_r >= 0 ? "+" : ""}}${{s.tot_r.toFixed(1)}}R</td>
      <td style="color:${{clr(s.avg_r)}};font-weight:700;">${{s.avg_r >= 0 ? "+" : ""}}${{s.avg_r.toFixed(3)}}R</td>
      <td style="color:${{clr(s.pdf_exp_r)}};">${{s.pdf_exp_r >= 0 ? "+" : ""}}${{s.pdf_exp_r.toFixed(3)}}R</td>
      <td style="color:${{clr(s.gross_rs)}};">${{fmtRs(s.gross_rs)}}</td>
      <td style="color:${{clr(s.posttax_rs)}};">${{fmtRs(s.posttax_rs)}}</td>
      <td style="color:${{clr(p1.posttax_rs)}};font-weight:700;">${{fmtRs(p1.posttax_rs)}} (${{p1.max_dd_pct.toFixed(1)}}%)</td>
      <td style="color:${{clr(p5.posttax_rs)}};font-weight:700;">${{fmtRs(p5.posttax_rs)}} (${{p5.max_dd_pct.toFixed(1)}}%)</td>
      <td><button class="btn ${{s.variant_id === selVid ? "active" : ""}}" onclick="pickVar('${{s.variant_id}}')">FY</button></td>
    </tr>`;
  }}).join("");

  const cur = sums.find(s => s.variant_id === selVid) || sums[0];
  expDescBox.innerHTML = `<b>Selected Variant — ${{cur.label}}:</b> ${{cur.description}} <br><span style="color:#787b86;">Group: ${{cur.group}} | Slot Mode: ${{slotSel.options[slotSel.selectedIndex].text}} | Stock Filter: Entry &ge; &#8377;100.</span>`;
  fyTitle.textContent = `${{cur.label}} (${{slotSel.options[slotSel.selectedIndex].text}})`;

  const fyRows = ports[cur.variant_id][slotMode].fy_rows || [];
  fyBody.innerHTML = fyRows.map(f => `
    <tr>
      <td>${{f.fy}}</td>
      <td>${{f.trades}}</td>
      <td>${{f.wr_pct.toFixed(1)}}%</td>
      <td style="color:${{clr(f.tot_r)}};">${{f.tot_r >= 0 ? "+" : ""}}${{f.tot_r.toFixed(1)}}R</td>
      <td style="color:${{clr(f.gross)}};">${{fmtRs(f.gross)}}</td>
      <td style="color:#f5c542;">&#8377;${{Math.round(f.fric).toLocaleString("en-IN")}}</td>
      <td style="color:${{clr(f.pretax)}};">${{fmtRs(f.pretax)}}</td>
      <td>&#8377;${{Math.round(f.tax).toLocaleString("en-IN")}}</td>
      <td style="color:${{clr(f.posttax)}};font-weight:700;">${{fmtRs(f.posttax)}}</td>
    </tr>
  `).join("");
}}
window.pickVar = (id) => {{ selVid = id; render(); }};
slotSel.addEventListener("change", render);
render();
</script>
</body>
</html>
"""
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(doc, encoding="utf-8")
    return out_html


def main() -> None:
    parser = argparse.ArgumentParser(description="Run 10+ Year BOF V3 comparative evaluation.")
    parser.add_argument("--data-root", default=r"C:\Guna\Antigravity\Algo-2\Data")
    parser.add_argument("--years", nargs="+", type=int, default=list(range(2016, 2027)))
    parser.add_argument("--eod-time", default="15:10")
    parser.add_argument("--min-entry-price", type=float, default=100.0)
    parser.add_argument("--max-symbols", type=int, default=0, help="0=all symbols; >0 limits symbol count.")
    parser.add_argument("--resolve-1m", action="store_true", default=True)
    parser.add_argument("--no-resolve-1m", dest="resolve_1m", action="store_false")
    parser.add_argument("--out-html", default=r"output\bof_v3_10y_report.html")
    parser.add_argument("--workers", type=int, default=10)
    args = parser.parse_args()

    t0 = time.perf_counter()
    symbols = list_available_symbols(args.data_root)
    if args.max_symbols > 0:
        symbols = symbols[: args.max_symbols]
    variants = _build_10y_variants(eod_time=args.eod_time)

    print(f"Running {len(variants)} documented variants across {len(symbols)} symbols ({args.years[0]}-{args.years[-1]}, eod={args.eod_time}, workers={args.workers})...", flush=True)
    tasks = [(sym, args.data_root, args.years, variants, args.min_entry_price) for sym in symbols]

    agg_rows: dict[str, list[dict[str, object]]] = {v.variant_id: [] for v in variants}
    agg_n_bo: dict[str, int] = {v.variant_id: 0 for v in variants}
    agg_n_bof: dict[str, int] = {v.variant_id: 0 for v in variants}
    agg_n_bof_raw: dict[str, int] = {v.variant_id: 0 for v in variants}
    errors: list[tuple[str, str]] = []

    done_cnt = 0
    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(_run_symbol_10y, t) for t in tasks]
        for fut in as_completed(futures):
            sym, res_map, err = fut.result()
            done_cnt += 1
            if done_cnt % 50 == 0 or done_cnt == len(tasks):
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
        _resolve_v3_1m_rows(variants, agg_rows, args.eod_time)

    summaries: list[dict[str, object]] = []
    portfolios: dict[str, dict[str, dict[str, object]]] = {}

    print("\n=== 10Y DOCUMENTED BOF V3 SUMMARY ===")
    for v in variants:
        rows = agg_rows[v.variant_id]
        sm = _unconstrained_stats(
            v,
            rows,
            n_bo=agg_n_bo[v.variant_id],
            n_bof=agg_n_bof[v.variant_id],
            n_bof_raw=agg_n_bof_raw[v.variant_id],
        )
        summaries.append(sm)
        use_rs = v.htf_mode != "v2"
        p1 = _eval_portfolio_10y(rows, 1, use_rs)
        p5 = _eval_portfolio_10y(rows, 5, use_rs)
        portfolios[v.variant_id] = {"slot1": p1, "slot5": p5}
        print(
            f"{v.label:<48} | N_BO={sm['n_bo']:6d} N_BOF={sm['n_bof']:5d} P={sm['p_bof_pct']:4.1f}% | "
            f"Fill={sm['filled']:6d} WR={sm['wr_pct']:4.1f}% AMB={sm['amb']:4d} | "
            f"TotR={sm['tot_r']:+8.1f}R AvgR={sm['avg_r']:+.3f}R | "
            f"1Slot={p1['posttax_rs']:+10,.0f} (DD {p1['max_dd_pct']:4.1f}%) | "
            f"5Slot={p5['posttax_rs']:+10,.0f} (DD {p5['max_dd_pct']:4.1f}%)"
        )

    out_html = _write_10y_html(
        summaries=summaries,
        portfolios=portfolios,
        out_html=Path(args.out_html),
        title=f"BOF V3 10-Year Evaluation ({args.years[0]}-{args.years[-1]}, {len(symbols)} Symbols)",
    )
    print(f"\nCompleted in {time.perf_counter()-t0:.2f}s (errors={len(errors)}) | HTML: {out_html.resolve()}")


if __name__ == "__main__":
    main()
