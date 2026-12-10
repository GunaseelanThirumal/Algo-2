"""10+ Year (2016-2026) Side-by-Side Comparison: `fixed_3r` vs `pivot_5m` & Quality Filters.

Reuses `run_bof_10y` and the core `htf_sr`, `ttf_reversal`, `execution`, and `resolve_amb_1m`
modules to test `fixed_3r` vs `pivot_5m`, `sl_buffer_pct`, `max_candle_atr_mult`, `RVol`,
`SL %`, and `BEM %` filters across all available symbols (2016-2026) with Zerodha MIS
friction + 30% FY tax, outputting `output/bof_v3_10y_filters_report.html`.
"""

from __future__ import annotations

import argparse
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

from data_loader import list_available_symbols, load_symbol_5m_candles
from execution import ExecutionConfig, IntradayTradeExecutor, TradeOutcome, compute_trade_plan
from htf_sr import Candle, HTFSRConfig, HTFSREngine
from run_10y_simulation import calculate_order_friction
from run_bof_10y import (
    TenYearVariant,
    _eval_portfolio_10y,
    _resolve_v3_1m_rows,
    _unconstrained_stats,
    _write_10y_html,
)
from ttf_reversal import TTFConfig, TTFReversalEngine


def _build_base_variants(eod_time: str = "15:10") -> list[TenYearVariant]:
    """Four base V3 BOF-Strict engine configurations (3R vs 5m-Pivot, with/without SL buffer + no ATR cap)."""
    ttf_3r = TTFConfig.v3_bof_preset(
        require_full_htf_levels=True,
        bof_cap_scope="per_vrz_lifetime",
        regime_filter_enabled=True,
        target_mode="fixed_3r",
        min_body_to_range_ratio=0.35,
        max_candle_atr_mult=2.5,
        no_new_entry_after_time="14:45",
    )
    ttf_piv = TTFConfig.v3_bof_preset(
        require_full_htf_levels=True,
        bof_cap_scope="per_vrz_lifetime",
        regime_filter_enabled=True,
        target_mode="pivot_5m",
        min_body_to_range_ratio=0.35,
        max_candle_atr_mult=2.5,
        no_new_entry_after_time="14:45",
    )
    ttf_3r_noatr = replace(ttf_3r, max_candle_atr_mult=0.0)
    ttf_piv_noatr = replace(ttf_piv, max_candle_atr_mult=0.0)

    exec_3r = ExecutionConfig.v3_bof_preset(
        sl_buffer_pct=0.0,
        target_mode="fixed_3r",
        fixed_risk_per_trade=1000.0,
        max_notional_cap=450000.0,
        one_trade_per_day=False,
    )
    exec_3r_buf = ExecutionConfig.v3_bof_preset(
        sl_buffer_pct=0.001,
        target_mode="fixed_3r",
        fixed_risk_per_trade=1000.0,
        max_notional_cap=450000.0,
        one_trade_per_day=False,
    )
    exec_piv = ExecutionConfig.v3_bof_preset(
        sl_buffer_pct=0.0,
        target_mode="pivot_5m",
        fixed_risk_per_trade=1000.0,
        max_notional_cap=450000.0,
        one_trade_per_day=False,
    )
    exec_piv_buf = ExecutionConfig.v3_bof_preset(
        sl_buffer_pct=0.001,
        target_mode="pivot_5m",
        fixed_risk_per_trade=1000.0,
        max_notional_cap=450000.0,
        one_trade_per_day=False,
    )

    return [
        TenYearVariant(
            "v3_3r_ctrl",
            "1. Fixed 3R (PDF Target)",
            "0. V3 3R Control (Unfiltered)",
            "Unified V3 BOF-Strict (30m+2h VRZ, 2h Swing, fixed 3R, 0% SL buffer, ATR<=2.5x).",
            "v3",
            "swing_2h",
            ttf_3r,
            exec_3r,
            0,
            eod_time,
        ),
        TenYearVariant(
            "v3_3r_buf",
            "1. Fixed 3R (PDF Target)",
            "5. V3 3R + 0.10% SL Buf + No ATR Cap",
            "V3 BOF-Strict with 0.10% SL buffer and max_candle_atr_mult=0 (no 2.5x ATR cap).",
            "v3",
            "swing_2h",
            ttf_3r_noatr,
            exec_3r_buf,
            0,
            eod_time,
        ),
        TenYearVariant(
            "v3_piv5m",
            "2. 5m Pivot Target (V2-Style Target)",
            "7. V3 + 5m Pivot Target (Unfiltered)",
            "V3 BOF-Strict signal/entry/SL with nearest prior 5m pivot target (0% SL buffer, ATR<=2.5x).",
            "v3",
            "swing_2h",
            ttf_piv,
            exec_piv,
            0,
            eod_time,
        ),
        TenYearVariant(
            "v3_piv5m_buf",
            "2. 5m Pivot Target (V2-Style Target)",
            "11. V3 + 5m Pivot + 0.10% SL Buf + No ATR Cap",
            "V3 BOF-Strict with 5m pivot target, 0.10% SL buffer, and no 2.5x ATR cap.",
            "v3",
            "swing_2h",
            ttf_piv_noatr,
            exec_piv_buf,
            0,
            eod_time,
        ),
    ]


def _run_symbol_10y_filters(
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

        htf_v3 = HTFSREngine(config=HTFSRConfig.v3_bof_preset(regime_method="swing_structure"))
        recent_5m: list[Candle] = []
        daily_turnovers: list[float] = []
        daily_avg_bar_vols: list[float] = []
        last_c: Candle | None = None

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
                bar_vol_by_ts = {c.timestamp: c.volume for c in day_candles}

                state_v3 = (
                    htf_v3._compute_state(as_of=last_c.timestamp + timedelta(minutes=5))
                    if last_c is not None
                    else None
                )
                if state_v3 is not None:
                    htf_state = replace(state_v3, market_regime=state_v3.regime_swing)
                    intraday_by_eod: dict[tuple[int, int], list[Candle]] = {}

                    for v in variants:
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
                        busy_until_ts: datetime | None = None
                        for sig in all_day_sigs:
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
                            sl_pct = (r_pts / entry_px * 100.0) if entry_px > 0 else 0.0
                            qty = rec.actual_qty if rec.actual_qty > 0 else (int(450000.0 // entry_px) if entry_px > 0 else 0)
                            gross_rs = qty * rec.pnl_points
                            if plan.direction == "LONG":
                                fric_rs = calculate_order_friction(entry_px, qty, "BUY") + calculate_order_friction(rec.exit_price, qty, "SELL")
                            else:
                                fric_rs = calculate_order_friction(entry_px, qty, "SELL") + calculate_order_friction(rec.exit_price, qty, "BUY")

                            rev_vol = bar_vol_by_ts.get(sig.reversal_time, 0.0)
                            rvol = (rev_vol / avg_bar_vol_10d) if avg_bar_vol_10d > 0 else 0.0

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
                                "SL_Pct": round(sl_pct, 4),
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
                                "TO_20D_Cr": round(to_20d_cr, 2),
                                "RVol": round(rvol, 2),
                                "Is_Amb": 1 if rec.note in ("same_bar_entry_and_sl", "same_bar_target_and_sl") else 0,
                            })

            for c in day_candles:
                htf_v3.resampler.update(c)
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


def main() -> None:
    parser = argparse.ArgumentParser(description="10-Year Side-by-Side Comparison: 3R vs 5m-Pivot & Quality Filters")
    parser.add_argument("--data-root", default=r"C:\Guna\Antigravity\Algo-2\Data")
    parser.add_argument("--years", nargs="+", type=int, default=list(range(2016, 2027)))
    parser.add_argument("--eod-time", default="15:10")
    parser.add_argument("--min-entry-price", type=float, default=100.0)
    parser.add_argument("--workers", type=int, default=10)
    parser.add_argument("--max-symbols", type=int, default=0)
    parser.add_argument("--resolve-1m", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--out-html", default="output/bof_v3_10y_filters_report.html")
    args = parser.parse_args()

    t0 = time.perf_counter()
    symbols = list_available_symbols(args.data_root)
    if args.max_symbols > 0:
        symbols = symbols[: args.max_symbols]
    base_variants = _build_base_variants(eod_time=args.eod_time)

    print(
        f"Running {len(base_variants)} base configs across {len(symbols)} symbols "
        f"({args.years[0]}-{args.years[-1]}, eod={args.eod_time}, workers={args.workers})...",
        flush=True,
    )
    tasks = [(sym, args.data_root, args.years, base_variants, args.min_entry_price) for sym in symbols]

    agg_rows: dict[str, list[dict[str, object]]] = {v.variant_id: [] for v in base_variants}
    agg_n_bo: dict[str, int] = {v.variant_id: 0 for v in base_variants}
    agg_n_bof: dict[str, int] = {v.variant_id: 0 for v in base_variants}
    agg_n_bof_raw: dict[str, int] = {v.variant_id: 0 for v in base_variants}
    errors: list[tuple[str, str]] = []

    done_cnt = 0
    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(_run_symbol_10y_filters, t) for t in tasks]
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
        _resolve_v3_1m_rows(base_variants, agg_rows, args.eod_time)

    base_map = {v.variant_id: v for v in base_variants}
    # Build side-by-side filter comparisons from 1m-resolved rows
    specs = [
        ("v3_3r_ctrl", "v3_3r_ctrl", "0. V3 3R Control (Unfiltered)", "Baseline PDF/V3 3R unfiltered.", lambda r: True),
        ("v3_3r_rvol08", "v3_3r_ctrl", "1. V3 3R + RVol >= 0.8", "Skip low-volume breakouts (RVol < 0.8).", lambda r: float(r["RVol"]) >= 0.8),
        ("v3_3r_rvol10", "v3_3r_ctrl", "2. V3 3R + RVol >= 1.0", "Only above-average volume breakouts (RVol >= 1.0).", lambda r: float(r["RVol"]) >= 1.0),
        ("v3_3r_sl040", "v3_3r_ctrl", "3. V3 3R + SL >= 0.40%", "Skip tight-SL trades (< 0.40%) that amplify friction.", lambda r: float(r["SL_Pct"]) >= 0.40),
        ("v3_3r_rvol08_sl040", "v3_3r_ctrl", "4. V3 3R + RVol >= 0.8 & SL >= 0.40%", "Liquidity + minimum SL width filter on 3R.", lambda r: float(r["RVol"]) >= 0.8 and float(r["SL_Pct"]) >= 0.40),
        ("v3_3r_rvol10_bem010", "v3_3r_ctrl", "5. V3 3R + RVol >= 1.0 & BEM >= 0.10%", "Volume + meaningful breakout extension (>= 0.10%).", lambda r: float(r["RVol"]) >= 1.0 and float(r["BEM_Pct"]) >= 0.10),
        ("v3_3r_buf", "v3_3r_buf", "6. V3 3R + 0.10% SL Buf + No ATR Cap", "0.10% SL buffer and no 2.5x ATR cap (unfiltered).", lambda r: True),
        ("v3_3r_buf_filt", "v3_3r_buf", "7. V3 3R Buf/NoATR + RVol>=0.8 & SL>=0.40%", "SL buffer + no ATR cap + RVol>=0.8 + SL>=0.40%.", lambda r: float(r["RVol"]) >= 0.8 and float(r["SL_Pct"]) >= 0.40),
        ("v3_piv5m", "v3_piv5m", "8. V3 + 5m Pivot Target (Unfiltered)", "V3 signal/entry/SL with nearest prior 5m pivot target.", lambda r: True),
        ("v3_piv5m_rvol08", "v3_piv5m", "9. 5m Pivot + RVol >= 0.8", "5m pivot target + RVol >= 0.8.", lambda r: float(r["RVol"]) >= 0.8),
        ("v3_piv5m_sl040", "v3_piv5m", "10. 5m Pivot + SL >= 0.40%", "5m pivot target + SL >= 0.40%.", lambda r: float(r["SL_Pct"]) >= 0.40),
        ("v3_piv5m_rvol08_sl040", "v3_piv5m", "11. 5m Pivot + RVol >= 0.8 & SL >= 0.40%", "5m pivot target + RVol >= 0.8 + SL >= 0.40%.", lambda r: float(r["RVol"]) >= 0.8 and float(r["SL_Pct"]) >= 0.40),
        ("v3_piv5m_buf", "v3_piv5m_buf", "12. 5m Pivot + 0.10% SL Buf + No ATR Cap", "5m pivot target + 0.10% SL buffer + no ATR cap.", lambda r: True),
        ("v3_piv5m_buf_filt", "v3_piv5m_buf", "13. 5m Pivot Buf/NoATR + RVol>=0.8 & SL>=0.40%", "5m pivot + SL buffer + no ATR cap + RVol>=0.8 + SL>=0.40%.", lambda r: float(r["RVol"]) >= 0.8 and float(r["SL_Pct"]) >= 0.40),
    ]

    summaries: list[dict[str, object]] = []
    portfolios: dict[str, dict[str, dict[str, object]]] = {}

    print("\n=== 10Y SIDE-BY-SIDE FILTER & TARGET COMPARISON ===")
    for sid, base_id, label, desc, pred in specs:
        bv = base_map[base_id]
        v_spec = replace(bv, variant_id=sid, label=label, description=desc)
        f_rows = [r for r in agg_rows[base_id] if pred(r)]
        sm = _unconstrained_stats(
            v_spec,
            f_rows,
            n_bo=agg_n_bo[base_id],
            n_bof=agg_n_bof[base_id],
            n_bof_raw=agg_n_bof_raw[base_id],
        )
        summaries.append(sm)
        p1 = _eval_portfolio_10y(f_rows, 1, True)
        p5 = _eval_portfolio_10y(f_rows, 5, True)
        portfolios[sid] = {"slot1": p1, "slot5": p5}
        print(
            f"{label:<46} | Fill={sm['filled']:6d} WR={sm['wr_pct']:4.1f}% | "
            f"TotR={sm['tot_r']:+8.1f}R AvgR={sm['avg_r']:+.3f}R | "
            f"UnconstNet={sm['posttax_rs']:+11,.0f} | "
            f"1Slot={p1['posttax_rs']:+10,.0f} (DD {p1['max_dd_pct']:4.1f}%) | "
            f"5Slot={p5['posttax_rs']:+10,.0f} (DD {p5['max_dd_pct']:4.1f}%)"
        )

    out_html = _write_10y_html(
        summaries=summaries,
        portfolios=portfolios,
        out_html=Path(args.out_html),
        title=f"BOF V3 10-Year Target & Filter Comparison ({args.years[0]}-{args.years[-1]}, {len(symbols)} Symbols)",
    )
    print(f"\nCompleted in {time.perf_counter()-t0:.2f}s (errors={len(errors)}) | HTML: {out_html.resolve()}")


if __name__ == "__main__":
    main()
