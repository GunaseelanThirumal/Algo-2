"""3-Month (Q1 2026) Unified V3 BOF Interactive Trade Ledger & Per-Symbol Chart Generator.

Reuses verified `HTFSREngine`, `TTFReversalEngine`, `compute_trade_plan`,
`IntradayTradeExecutor`, `build_verification_html`, `resolve_amb_1m`, and
`calculate_order_friction` to generate:
  - Interactive per-symbol TradingView charts in `charts/bof_v3_2026_Jan_Mar/`
  - Complete decision-audit CSV (`output/bof_v3_ledger_2026_Jan_Mar.csv`)
  - Interactive HTML Trade Ledger (`output/bof_v3_ledger_2026_Jan_Mar.html`)
    with clickable chart deep-links carrying every trade decision data point.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import os
import time
import urllib.parse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path

from data_loader import list_available_symbols, load_symbol_5m_candles
from execution import ExecutionConfig, IntradayTradeExecutor, TradeOutcome, compute_trade_plan
from htf_sr import Candle, HTFSRConfig, HTFSREngine, SRState, UncrossedMode
from resolve_amb_1m import load_1m_bars_for_amb_days, resolve_trade_1m
from run_10y_simulation import calculate_order_friction
from ttf_reversal import TTFConfig, TTFReversalEngine, TTFState
from visualizer import build_verification_html


def _body_ratio_pct(c: Candle) -> float:
    rng = c.high - c.low
    return (abs(c.close - c.open) / rng * 100.0) if rng > 0.0 else 0.0


def _run_symbol_visual(
    task: tuple[str, str, int, str, str, str, str, str | None, HTFSRConfig, TTFConfig, ExecutionConfig, str]
) -> tuple[str, list[dict[str, object]], int, int, int, str | None]:
    sym, data_root, year, warmup_start, eval_start, eval_end, eod_time, charts_dir_str, htf_cfg, ttf_cfg, exec_cfg, rule_label = task
    try:
        candles = load_symbol_5m_candles(
            data_root=data_root,
            symbol=sym,
            years=[year],
            start=warmup_start,
            end=eval_end,
        )
        if not candles:
            return sym, [], 0, 0, 0, None

        d_start = datetime.strptime(eval_start, "%Y-%m-%d").date()
        d_end = datetime.strptime(eval_end[:10], "%Y-%m-%d").date()

        by_day: dict[date, list[Candle]] = defaultdict(list)
        for c in candles:
            by_day[c.timestamp.date()].append(c)
        ordered_days = sorted(by_day.keys())

        htf_engine = HTFSREngine(config=htf_cfg)
        recent_5m: list[Candle] = []
        daily_turnovers: list[float] = []
        daily_avg_bar_vols: list[float] = []
        last_c: Candle | None = None

        plot_candles: list[Candle] = []
        plot_sr_states: list[SRState] = []
        plot_ttf_states: list[TTFState] = []

        # Warmup phase strictly prior to d_start
        for d in ordered_days:
            if d >= d_start:
                break
            d_bars = by_day[d]
            for c in d_bars:
                st_w = htf_engine.update(c)
                last_c = c
                if charts_dir_str is not None:
                    plot_candles.append(c)
                    plot_sr_states.append(st_w)
                    plot_ttf_states.append(TTFState(as_of=c.timestamp + timedelta(minutes=5)))
            if d_bars:
                daily_turnovers.append(sum(c.close * c.volume for c in d_bars))
                daily_avg_bar_vols.append(sum(c.volume for c in d_bars) / len(d_bars))
            recent_5m.extend(d_bars)
            if len(recent_5m) > 150:
                recent_5m = recent_5m[-150:]

        bof_counts: dict[tuple[str, float, datetime, str], int] = {}
        rows: list[dict[str, object]] = []
        n_bo = 0
        n_bof = 0
        n_bof_raw = 0
        eh, em = map(int, eod_time.split(":"))
        eod_hm = (eh, em)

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
            ttf = TTFReversalEngine(htf_levels=htf_eod, config=ttf_cfg, prior_bof_counts=bof_counts)
            if recent_5m:
                ttf.seed_history(recent_5m[-150:])
            day_ttf_states = ttf.process_day(day_candles)
            bof_counts = ttf.export_bof_counts()
            n_bo += ttf.n_bo
            n_bof += ttf.n_bof
            n_bof_raw += ttf.n_bof_raw

            if charts_dir_str is not None:
                plot_candles.extend(day_candles)
                plot_sr_states.extend([htf_eod] * len(day_candles))
                plot_ttf_states.extend(day_ttf_states)

            # Build quick index of all 5m candles (prior tail + today) for prevC / body / range audit
            hist_window = recent_5m[-5:] + day_candles
            bar_by_ts = {c.timestamp: c for c in hist_window}
            idx_by_ts = {c.timestamp: i for i, c in enumerate(hist_window)}

            intraday_bars = [c for c in day_candles if (c.timestamp.hour, c.timestamp.minute) < eod_hm]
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
                plan, _ = compute_trade_plan(sym, sig, exec_cfg)
                if plan is None:
                    continue

                ex = IntradayTradeExecutor(plan, exec_cfg)
                rec = None
                for c in intraday_bars:
                    if c.timestamp <= sig.reversal_time:
                        continue
                    rec = ex.on_candle(c)
                    if rec is not None:
                        break
                if rec is None:
                    rec = ex.close_eod(intraday_bars[-1] if intraday_bars else day_candles[-1])

                if rec.exit_time is not None and rec.outcome not in (TradeOutcome.UNFILLED, TradeOutcome.INVALID):
                    busy_until_ts = rec.exit_time

                entry_px = rec.actual_entry_price if rec.actual_entry_price is not None else plan.entry_price
                sl_px = rec.actual_sl_price if rec.actual_sl_price is not None else plan.sl_price
                tgt_px = rec.actual_target_price if rec.actual_target_price is not None else plan.target_price
                r_pts = rec.actual_risk_per_share if rec.actual_risk_per_share > 0 else plan.risk_per_share
                sl_pct = (r_pts / entry_px * 100.0) if entry_px > 0 else 0.0
                qty = rec.actual_qty if rec.actual_qty > 0 else plan.planned_qty
                is_filled = rec.outcome not in (TradeOutcome.UNFILLED, TradeOutcome.INVALID)
                gross_rs = (qty * rec.pnl_points) if is_filled else 0.0
                fric_rs = 0.0
                if is_filled and qty > 0 and rec.exit_price is not None:
                    if plan.direction == "LONG":
                        fric_rs = calculate_order_friction(entry_px, qty, "BUY") + calculate_order_friction(rec.exit_price, qty, "SELL")
                    else:
                        fric_rs = calculate_order_friction(entry_px, qty, "SELL") + calculate_order_friction(rec.exit_price, qty, "BUY")

                bo_bar = bar_by_ts.get(sig.touch_time)
                rev_bar = bar_by_ts.get(sig.reversal_time)
                bo_idx = idx_by_ts.get(sig.touch_time)
                prev_bar = hist_window[bo_idx - 1] if (bo_idx is not None and bo_idx > 0) else None

                atr_val = sig.atr_5m if sig.atr_5m else 0.0
                br1 = _body_ratio_pct(bo_bar) if bo_bar else 0.0
                br2 = _body_ratio_pct(rev_bar) if rev_bar else 0.0
                ra1 = ((bo_bar.high - bo_bar.low) / atr_val) if (bo_bar and atr_val > 0) else 0.0
                ra2 = ((rev_bar.high - rev_bar.low) / atr_val) if (rev_bar and atr_val > 0) else 0.0
                rev_vol = rev_bar.volume if rev_bar else 0.0
                rvol = (rev_vol / avg_bar_vol_10d) if avg_bar_vol_10d > 0 else 0.0

                rows.append({
                    "Symbol": sym,
                    "Date": d.strftime("%Y-%m-%d"),
                    "Rule": rule_label,
                    "Direction": plan.direction,
                    "VRZ": f"{plan.htf_price:.2f}",
                    "Depth": plan.fractal_depth,
                    "Swing_2h": htf_eod.regime_swing.value,
                    "EMA_ADX": htf_eod.regime_ema_adx.value,
                    "BO_Time": sig.touch_time.strftime("%H:%M"),
                    "Prev_C": f"{prev_bar.close:.2f}" if prev_bar else "",
                    "BO_Close": f"{sig.breakout_candle_close:.2f}",
                    "BEM_Pct": f"{plan.bem_pct * 100.0:.3f}",
                    "BO_High": f"{sig.breakout_candle_high:.2f}",
                    "BO_Low": f"{sig.breakout_candle_low:.2f}",
                    "Body_Pct_t": f"{br1:.1f}",
                    "Rng_ATR_t": f"{ra1:.2f}",
                    "Rev_Time": plan.reversal_time.strftime("%Y-%m-%d %H:%M"),
                    "Rev_Epoch": int(plan.reversal_time.timestamp()),
                    "Rev_Close": f"{sig.reversed_candle_close:.2f}",
                    "Body_Pct_t1": f"{br2:.1f}",
                    "Rng_ATR_t1": f"{ra2:.2f}",
                    "ATR_14": f"{atr_val:.2f}",
                    "Entry_Mode": plan.entry_mode,
                    "Entry_Price": f"{entry_px:.2f}",
                    "SL_Price": f"{sl_px:.2f}",
                    "SL_Pct": f"{sl_pct:.3f}",
                    "Target_Price": f"{tgt_px:.2f}",
                    "R_Pts": f"{r_pts:.2f}",
                    "Entry_Time": rec.entry_time.strftime("%H:%M") if rec.entry_time else "",
                    "Exit_Time": rec.exit_time.strftime("%H:%M") if rec.exit_time else "",
                    "Entry_Epoch": int(rec.entry_time.timestamp()) if rec.entry_time else None,
                    "Exit_Epoch": int(rec.exit_time.timestamp()) if rec.exit_time else None,
                    "Exit_Price": f"{rec.exit_price:.2f}" if rec.exit_price is not None else "",
                    "Outcome": rec.outcome.value,
                    "Note": rec.note,
                    "PnL_Pts": f"{rec.pnl_points:.2f}",
                    "PnL_Pct": f"{rec.pnl_pct:.3f}",
                    "R_Multiple": f"{rec.r_multiple:.3f}",
                    "Qty": qty,
                    "Gross_Rs": f"{gross_rs:.2f}",
                    "Friction_Rs": f"{fric_rs:.2f}",
                    "Net_Rs": f"{gross_rs - fric_rs:.2f}",
                    "TO_20D_Cr": f"{to_20d_cr:.2f}",
                    "RVol": f"{rvol:.2f}",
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

        if charts_dir_str is not None and rows and plot_candles:
            chart_path = Path(charts_dir_str) / f"{sym}.html"
            build_verification_html(
                symbol=f"{sym} ({eval_start} to {eval_end[:10]})",
                candles_5m=plot_candles,
                states=plot_sr_states,
                config=htf_cfg,
                output_path=chart_path,
                ttf_states=plot_ttf_states,
            )

        return sym, rows, n_bo, n_bof, n_bof_raw, None
    except Exception as exc:
        return sym, [], 0, 0, 0, str(exc)


def _resolve_1m_visual_rows(rows: list[dict[str, object]], eod_time: str) -> None:
    amb_indices = [
        idx
        for idx, r in enumerate(rows)
        if str(r.get("Note", "")) in ("same_bar_entry_and_sl", "same_bar_target_and_sl", "same_1m_entry_and_sl")
    ]
    if not amb_indices:
        return
    amb_pairs = {(str(rows[i]["Symbol"]), str(rows[i]["Date"])) for i in amb_indices}
    bars_map, _ = load_1m_bars_for_amb_days(amb_pairs)
    for idx in amb_indices:
        r = rows[idx]
        bars = bars_map.get((str(r["Symbol"]), str(r["Date"])))
        if not bars:
            continue
        direction = str(r["Direction"])
        entry_px = float(r["Entry_Price"])
        sl_px = float(r["SL_Price"])
        tgt_px = float(r["Target_Price"])
        rev_ep = int(r["Rev_Epoch"])
        out, in_ep, out_ep, exit_px, note = resolve_trade_1m(
            direction, entry_px, sl_px, tgt_px, rev_ep, eod_time, bars, entry_mode=str(r["Entry_Mode"])
        )
        r["Outcome"] = out
        r["Note"] = note
        r["Entry_Epoch"] = in_ep
        r["Exit_Epoch"] = out_ep
        r["Entry_Time"] = datetime.fromtimestamp(in_ep).strftime("%H:%M") if in_ep is not None else ""
        r["Exit_Time"] = datetime.fromtimestamp(out_ep).strftime("%H:%M") if out_ep is not None else ""
        r["Is_Amb"] = 1 if note in ("same_1m_entry_and_sl", "same_1m_target_and_sl") else 0
        if exit_px is not None and out not in ("UNFILLED", "INVALID"):
            r["Exit_Price"] = f"{exit_px:.2f}"
            pts = (entry_px - exit_px) if direction == "SHORT" else (exit_px - entry_px)
            r_pts = float(r["R_Pts"])
            qty = int(r["Qty"])
            gross_rs = qty * pts
            if direction == "LONG":
                fric_rs = calculate_order_friction(entry_px, qty, "BUY") + calculate_order_friction(exit_px, qty, "SELL")
            else:
                fric_rs = calculate_order_friction(entry_px, qty, "SELL") + calculate_order_friction(exit_px, qty, "BUY")
            r["PnL_Pts"] = f"{pts:.2f}"
            r["PnL_Pct"] = f"{(pts / entry_px * 100.0) if entry_px > 0 else 0.0:.3f}"
            r["R_Multiple"] = f"{(pts / r_pts) if r_pts > 0 else 0.0:.3f}"
            r["Gross_Rs"] = f"{gross_rs:.2f}"
            r["Friction_Rs"] = f"{fric_rs:.2f}"
            r["Net_Rs"] = f"{gross_rs - fric_rs:.2f}"
        else:
            r["Exit_Price"] = ""
            r["PnL_Pts"] = "0.00"
            r["PnL_Pct"] = "0.000"
            r["R_Multiple"] = "0.000"
            r["Gross_Rs"] = "0.00"
            r["Friction_Rs"] = "0.00"
            r["Net_Rs"] = "0.00"


def _write_bof_ledger_html(
    rows: list[dict[str, object]],
    ledger_html_path: Path,
    charts_dir: Path,
    title: str,
    n_bo: int,
    n_bof: int,
    n_bof_raw: int,
    default_capital: float = 100000.0,
    default_leverage: float = 4.5,
    default_risk_pct: float = 1.0,
    default_min_price: float = 100.0,
    default_max_slots: int = 0,
) -> Path:
    rel_charts = Path(os.path.relpath(charts_dir.resolve(), ledger_html_path.parent.resolve())).as_posix()

    cols_meta = [
        ("Symbol (Chart)", "str"),
        ("Date", "str"),
        ("Rule", "str"),
        ("Dir", "str"),
        ("VRZ", "num"),
        ("Depth", "num"),
        ("Swing (2h)", "str"),
        ("EMA/ADX", "str"),
        ("BO Time", "str"),
        ("Prev C", "num"),
        ("BO Close", "num"),
        ("BEM %", "num"),
        ("BO High", "num"),
        ("BO Low", "num"),
        ("Body% (t)", "num"),
        ("Rng/ATR (t)", "num"),
        ("Rev Time", "str"),
        ("Rev Close", "num"),
        ("Body% (t+1)", "num"),
        ("Rng/ATR (t+1)", "num"),
        ("ATR(14)", "num"),
        ("Entry", "num"),
        ("SL", "num"),
        ("SL %", "num"),
        ("Target (3R)", "num"),
        ("R (Pts)", "num"),
        ("In", "str"),
        ("Out", "str"),
        ("Exit Px", "num"),
        ("Outcome", "out"),
        ("AMB", "str"),
        ("R Mult", "num"),
        ("Qty", "num"),
        ("PnL %", "num"),
        ("PnL (₹)", "num"),
        ("20D TO (Cr)", "num"),
        ("RVol", "num"),
    ]

    table_rows_html: list[str] = []
    for r in rows:
        sym = str(r["Symbol"])
        out = str(r["Outcome"])
        direction = str(r["Direction"])
        is_amb = int(r["Is_Amb"])
        in_ep = r["Entry_Epoch"] if r["Entry_Epoch"] is not None else ""
        out_ep = r["Exit_Epoch"] if r["Exit_Epoch"] is not None else ""
        out_color = {
            "WIN": "#26a69a",
            "LOSS": "#ef5350",
            "EOD_EXIT": "#f5c542",
            "INVALID": "#9c27b0",
            "UNFILLED": "#787b86",
        }.get(out, "#d1d4dc")

        q_params = {
            "ts": r["Rev_Epoch"],
            "entry": r["Entry_Price"],
            "sl": r["SL_Price"],
            "tgt": r["Target_Price"],
            "dir": direction,
            "prev_c": r["Prev_C"],
            "bo_c": r["BO_Close"],
            "bo_h": r["BO_High"],
            "bo_l": r["BO_Low"],
            "rev_c": r["Rev_Close"],
            "bem": r["BEM_Pct"],
            "br1": r["Body_Pct_t"],
            "br2": r["Body_Pct_t1"],
            "ra1": r["Rng_ATR_t"],
            "ra2": r["Rng_ATR_t1"],
            "atr": r["ATR_14"],
            "reg": r["Swing_2h"],
            "reg_sw": r["Swing_2h"],
            "reg_adx": r["EMA_ADX"],
            "depth": r["Depth"],
            "r_pts": r["R_Pts"],
            "sl_pct": r["SL_Pct"],
            "rmult": r["R_Multiple"],
            "qty": r["Qty"],
            "gross": r["Gross_Rs"],
            "fric": r["Friction_Rs"],
            "net": r["Net_Rs"],
            "to20": r["TO_20D_Cr"],
            "rvol": r["RVol"],
            "note": r["Note"],
            "exit_px": r["Exit_Price"],
        }
        if in_ep != "":
            q_params["in_ts"] = in_ep
        if out_ep != "":
            q_params["out_ts"] = out_ep
            q_params["out"] = out
        href = f"{rel_charts}/{html.escape(sym)}.html?{urllib.parse.urlencode(q_params)}"

        amb_cell = (
            '<span style="background:#ff9800;color:#131722;font-size:10px;padding:1px 5px;border-radius:3px;font-weight:700;">AMB</span>'
            if is_amb == 1
            else '<span style="color:#787b86;">-</span>'
        )
        reg_sw = str(r["Swing_2h"])
        reg_clr = "#26a69a" if reg_sw == "UPTREND" else ("#ef5350" if reg_sw == "DOWNTREND" else "#f5c542")
        rmult = float(r["R_Multiple"])
        pnl_pct = float(r["PnL_Pct"])
        net_rs = float(r["Net_Rs"])

        table_rows_html.append(
            f'<tr data-sym="{html.escape(sym)}" data-date="{html.escape(str(r["Date"]))}" '
            f'data-out="{out}" data-dir="{direction}" data-amb="{is_amb}" '
            f'data-regsw="{reg_sw}" data-regadx="{r["EMA_ADX"]}" '
            f'data-depth="{r["Depth"]}" data-bem="{r["BEM_Pct"]}" '
            f'data-entrypx="{r["Entry_Price"]}" data-exitpx="{r["Exit_Price"] or 0}" '
            f'data-rpts="{r["R_Pts"]}" data-pnlpts="{r["PnL_Pts"]}" '
            f'data-pnl="{pnl_pct:.4f}" data-rmult="{rmult:.4f}" '
            f'data-slpct="{r["SL_Pct"]}" data-rvol="{r["RVol"]}" data-to20="{r["TO_20D_Cr"]}" '
            f'data-inep="{in_ep}" data-outep="{out_ep}">'
            f'<td><a href="{href}" target="_blank" title="Open chart with all BOF decision overlays">{html.escape(sym)} &rarr;</a></td>'
            f'<td>{html.escape(str(r["Date"]))}</td>'
            f'<td>{html.escape(str(r["Rule"]))}</td>'
            f'<td style="color:{"#ef5350" if direction=="SHORT" else "#26a69a"};font-weight:600;">{direction}</td>'
            f'<td>{r["VRZ"]}</td>'
            f'<td>{r["Depth"]}</td>'
            f'<td style="color:{reg_clr};font-weight:600;">{reg_sw}</td>'
            f'<td>{r["EMA_ADX"]}</td>'
            f'<td>{r["BO_Time"]}</td>'
            f'<td>{r["Prev_C"] or "-"}</td>'
            f'<td>{r["BO_Close"]}</td>'
            f'<td>{r["BEM_Pct"]}%</td>'
            f'<td>{r["BO_High"]}</td>'
            f'<td>{r["BO_Low"]}</td>'
            f'<td>{r["Body_Pct_t"]}%</td>'
            f'<td>{r["Rng_ATR_t"]}x</td>'
            f'<td>{str(r["Rev_Time"])[11:]}</td>'
            f'<td>{r["Rev_Close"]}</td>'
            f'<td>{r["Body_Pct_t1"]}%</td>'
            f'<td>{r["Rng_ATR_t1"]}x</td>'
            f'<td>{r["ATR_14"]}</td>'
            f'<td>{r["Entry_Price"]}</td>'
            f'<td>{r["SL_Price"]}</td>'
            f'<td>{r["SL_Pct"]}%</td>'
            f'<td>{r["Target_Price"]}</td>'
            f'<td>{r["R_Pts"]}</td>'
            f'<td>{r["Entry_Time"] or "-"}</td>'
            f'<td>{r["Exit_Time"] or "-"}</td>'
            f'<td>{r["Exit_Price"] or "-"}</td>'
            f'<td style="color:{out_color};font-weight:700;">{out}</td>'
            f'<td style="text-align:center;">{amb_cell}</td>'
            f'<td style="color:{out_color};font-weight:600;">{rmult:+.2f}R</td>'
            f'<td class="cell-qty">{r["Qty"]}</td>'
            f'<td style="color:{out_color};">{pnl_pct:+.2f}%</td>'
            f'<td class="cell-pnlrs" style="color:{out_color};font-weight:600;">{net_rs:+,.0f}</td>'
            f'<td>{r["TO_20D_Cr"]}</td>'
            f'<td>{r["RVol"]}</td>'
            f"</tr>"
        )

    filter_ths = "".join(
        f'<th><button type="button" class="cf-btn" data-col="{i}" data-type="{ctype}">All</button></th>'
        for i, (_, ctype) in enumerate(cols_meta)
    )
    head_ths = "".join(f"<th>{html.escape(name)}</th>" for name, _ in cols_meta)
    p_bof = (n_bof / n_bo * 100.0) if n_bo > 0 else 0.0

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>{html.escape(title)}</title>
<style>
  body {{ background:#131722; color:#d1d4dc; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; margin:0; padding:20px; }}
  h1 {{ font-size:20px; margin:0 0 4px 0; color:#fff; }}
  h2 {{ font-size:15px; margin:18px 0 10px 0; color:#fff; }}
  .sub {{ color:#787b86; font-size:12px; margin-bottom:14px; }}
  .kpis {{ display:flex; gap:10px; flex-wrap:wrap; margin-bottom:16px; }}
  .kpi {{ background:#1e222d; border:1px solid #2a2e39; border-radius:6px; padding:9px 12px; min-width:112px; }}
  .kpi-lbl {{ font-size:10.5px; color:#787b86; text-transform:uppercase; }}
  .kpi-val {{ font-size:17px; font-weight:700; color:#fff; margin-top:2px; font-variant-numeric:tabular-nums; }}
  .kpi-sub {{ font-size:10.5px; color:#787b86; margin-top:2px; font-variant-numeric:tabular-nums; min-height:13px; }}
  .controls {{ display:flex; gap:8px; align-items:center; margin-bottom:12px; flex-wrap:wrap; }}
  .toggle-pill {{ display:flex; align-items:center; gap:6px; background:#1e222d; border:1px solid #2a2e39; padding:6px 10px; border-radius:6px; font-size:12.5px; cursor:pointer; user-select:none; }}
  input, select {{ background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; padding:6px 9px; border-radius:6px; font-size:12.5px; }}
  .reset-btn, .cols-btn {{ background:#262b38; color:#d1d4dc; border:1px solid #363a45; padding:6px 11px; border-radius:6px; font-size:12px; cursor:pointer; }}
  .reset-btn:hover, .cols-btn:hover {{ background:#323848; color:#fff; }}
  .download-btn {{ background:#1b4d3e; color:#e0f2f1; border:1px solid #26a69a; padding:6px 11px; border-radius:6px; font-size:12px; font-weight:600; cursor:pointer; }}
  .table-wrap {{ max-height:62vh; overflow:auto; border:1px solid #2a2e39; border-radius:8px; background:#1e222d; margin-bottom:18px; }}
  .compact-wrap {{ max-height:38vh; }}
  .r1-wrap {{ max-height:none; }}
  table {{ width:100%; border-collapse:separate; border-spacing:0; background:#1e222d; font-size:12px; font-variant-numeric:tabular-nums; }}
  th, td {{ padding:6px 8px; border-bottom:1px solid #2a2e39; text-align:right; white-space:nowrap; }}
  th:first-child, td:first-child {{ text-align:left; font-weight:600; }}
  thead {{ position:sticky; top:0; z-index:3; }}
  thead th {{ background:#181c27; color:#787b86; font-size:10.5px; text-transform:uppercase; border-bottom:1px solid #363a45; }}
  thead tr.filter-row th {{ background:#131722; padding:4px 5px; border-bottom:1px solid #363a45; }}
  .cf-btn {{ width:100%; min-width:48px; padding:3px 5px; font-size:10.5px; border-radius:4px; background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; cursor:pointer; text-align:left; display:flex; justify-content:space-between; }}
  .cf-btn.active-filter {{ border-color:#4ea1ff; background:#1a2639; color:#fff; font-weight:600; }}
  .cf-menu {{ position:fixed; z-index:9999; width:240px; max-height:340px; background:#1e222d; border:1px solid #363a45; border-radius:8px; box-shadow:0 8px 24px rgba(0,0,0,0.55); display:none; flex-direction:column; padding:8px; gap:6px; }}
  .cf-menu input[type="text"] {{ width:100%; box-sizing:border-box; padding:5px 8px; font-size:12px; background:#131722; border:1px solid #2a2e39; border-radius:4px; color:#fff; }}
  .cf-actions {{ display:flex; gap:6px; }}
  .cf-actions button {{ flex:1; background:#262b38; color:#d1d4dc; border:1px solid #363a45; border-radius:4px; padding:3px 6px; cursor:pointer; font-size:11px; }}
  .cf-list {{ overflow-y:auto; max-height:220px; display:flex; flex-direction:column; gap:2px; border-top:1px solid #2a2e39; padding-top:4px; }}
  .cf-item {{ display:flex; align-items:center; gap:6px; padding:3px 4px; border-radius:4px; font-size:12px; cursor:pointer; color:#d1d4dc; }}
  .cf-item:hover {{ background:#262b38; }}
  .cf-footer {{ display:flex; justify-content:flex-end; gap:6px; border-top:1px solid #2a2e39; padding-top:6px; }}
  .cf-footer button {{ background:#262b38; color:#d1d4dc; border:1px solid #363a45; border-radius:4px; padding:4px 10px; cursor:pointer; font-size:12px; }}
  .cf-footer button.cf-apply {{ background:#2962ff; border-color:#4ea1ff; color:#fff; font-weight:600; }}
  .h2-row {{ display:flex; align-items:center; justify-content:space-between; margin:16px 0 8px 0; }}
  .h2-row h2 {{ margin:0; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(380px, 1fr)); gap:12px; }}
  .exp-btn {{ background:#262b38; color:#d1d4dc; border:1px solid #363a45; border-radius:4px; padding:3px 9px; cursor:pointer; font-size:11.5px; }}
  .exp-btn.active {{ background:#2962ff; border-color:#4ea1ff; color:#fff; font-weight:600; }}
  tr:hover td {{ background:#262b38; }}
  a {{ color:#4ea1ff; text-decoration:none; }}
  a:hover {{ text-decoration:underline; }}
</style>
</head>
<body>
  <h1>{html.escape(title)}</h1>
  <div class="sub">Unified V3 BOF-Strict Strategy (`ssrn-5851462.pdf` + 30m/2h VRZ) · Click any Symbol hyperlink to open its interactive chart with EVERY decision overlay &amp; Trade Decision Audit sidebar</div>

  <div class="kpis">
    <div class="kpi"><div class="kpi-lbl">Valid Breakouts (N_BO)</div><div class="kpi-val">{n_bo:,}</div><div class="kpi-sub">N_BOF={n_bof:,} ({p_bof:.2f}%)</div></div>
    <div class="kpi"><div class="kpi-lbl">Setups Shown</div><div class="kpi-val" id="kpiTotal">{len(rows)}</div><div class="kpi-sub" id="kpiTotalSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Filled Trades</div><div class="kpi-val" id="kpiFilled">0</div><div class="kpi-sub" id="kpiFilledSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Win : Loss</div><div class="kpi-val" id="kpiWL">0 : 0</div><div class="kpi-sub" id="kpiWLSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">EOD / Invalid</div><div class="kpi-val" id="kpiEodInv">0 / 0</div><div class="kpi-sub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Win Rate</div><div class="kpi-val" id="kpiWR">0.0%</div><div class="kpi-sub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Total R</div><div class="kpi-val" id="kpiTotR">0.0R</div><div class="kpi-sub" id="kpiAvgR">AvgR: 0.000R</div></div>
    <div class="kpi"><div class="kpi-lbl">Profit Factor</div><div class="kpi-val" id="kpiPF">0.00</div><div class="kpi-sub" id="kpiPeak">Peak Conc: 0</div></div>
    <div class="kpi"><div class="kpi-lbl">Gross PnL (&#8377;)</div><div class="kpi-val" id="kpiGrossRs">&#8377;0</div><div class="kpi-sub" id="kpiPnlPctSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Zerodha Friction</div><div class="kpi-val" id="kpiFricRs" style="color:#f5c542;">&#8377;0</div><div class="kpi-sub">MIS + STT + Taxes</div></div>
    <div class="kpi"><div class="kpi-lbl">Net Post-Tax (&#8377;)</div><div class="kpi-val" id="kpiPostTaxRs">&#8377;0</div><div class="kpi-sub" id="kpiPostTaxSub"></div></div>
  </div>

  <div class="h2-row">
    <h2>BOF Strategy Views &amp; Portfolio Scenarios</h2>
    <button type="button" class="cols-btn" data-table="expTable">Columns &#9662;</button>
  </div>
  <div class="table-wrap r1-wrap">
    <table id="expTable">
      <thead>
        <tr>
          <th>Scenario View</th><th>Trades (/day)</th><th>W : L : EOD</th><th>WR %</th><th>AMB</th>
          <th>Total R</th><th>Avg R</th><th>Gross (&#8377;)</th><th>Friction (&#8377;)</th><th>Post-Tax (&#8377;)</th><th>Max DD</th><th>Action</th>
        </tr>
      </thead>
      <tbody id="expTbody"></tbody>
    </table>
  </div>
  <div id="expDescBox" style="background:#181c27;border:1px solid #2a2e39;border-left:4px solid #2962ff;border-radius:6px;padding:10px 14px;margin-bottom:16px;font-size:13px;line-height:1.45;"></div>

  <div class="h2-row">
    <h2>Full Decision-Point Trade Ledger (All 37 Rule Columns)</h2>
    <button type="button" class="cols-btn" data-table="ledgerTable">Columns &#9662;</button>
  </div>
  <div class="controls">
    <input id="search" type="text" placeholder="Filter symbol..." />
    <label class="toggle-pill"><input id="ambToggle" type="checkbox" checked /><span>Show AMB (<span id="ambCount">0</span>)</span></label>
    <label class="toggle-pill"><input id="minPxToggle" type="checkbox" {"checked" if default_min_price > 0 else ""} /><span>Min Px &ge; &#8377;</span><input id="minPxInput" type="number" value="{default_min_price:.0f}" min="0" step="10" style="width:58px;padding:2px 5px;" /> (<span id="minPxCount">0</span>)</label>
    <label class="toggle-pill"><span>Cap &#8377;</span><input id="capInput" type="number" value="{default_capital:.0f}" min="1000" step="10000" style="width:76px;padding:2px 5px;" /><span>&times; Lev</span><input id="levInput" type="number" value="{default_leverage:.2f}" min="1" max="20" step="0.5" style="width:46px;padding:2px 5px;" /><span>Risk%</span><input id="riskInput" type="number" value="{default_risk_pct:.2f}" min="0.1" max="10" step="0.25" style="width:46px;padding:2px 5px;" /><span>= <b id="bpLabel">&#8377;{default_capital*default_leverage:,.0f}</b></span></label>
    <label class="toggle-pill"><span>Slots:</span>
      <select id="slotsSelect" style="padding:2px 6px;">
        <option value="0" {"selected" if default_max_slots==0 else ""}>All (Unconstrained)</option>
        <option value="1" {"selected" if default_max_slots==1 else ""}>1 Slot</option>
        <option value="3" {"selected" if default_max_slots==3 else ""}>3 Slots</option>
        <option value="5" {"selected" if default_max_slots==5 else ""}>5 Slots</option>
        <option value="10" {"selected" if default_max_slots==10 else ""}>10 Slots</option>
      </select>
    </label>
    <button type="button" class="reset-btn" id="resetFiltersBtn">Reset Filters</button>
    <button type="button" class="download-btn" id="downloadCsvBtn">Download CSV</button>
    <span id="shownCount" style="color:#787b86;font-size:12.5px;">Showing {len(rows)} rows</span>
  </div>

  <div class="table-wrap">
    <table id="ledgerTable">
      <thead>
        <tr>{head_ths}</tr>
        <tr class="filter-row">{filter_ths}</tr>
      </thead>
      <tbody id="tbody">{"".join(table_rows_html)}</tbody>
    </table>
  </div>

  <h2>Diagnostic Breakdowns (Live Filtered)</h2>
  <div class="grid">
    <div class="table-wrap compact-wrap"><table><thead><tr><th>Swing (2h) Regime</th><th>Filled</th><th>W:L:E</th><th>WR %</th><th>Avg R</th><th>Total R</th><th>Net &#8377;</th></tr></thead><tbody id="bkRegime"></tbody></table></div>
    <div class="table-wrap compact-wrap"><table><thead><tr><th>BEM % Bucket</th><th>Filled</th><th>W:L:E</th><th>WR %</th><th>Avg R</th><th>Total R</th><th>Net &#8377;</th></tr></thead><tbody id="bkBem"></tbody></table></div>
    <div class="table-wrap compact-wrap"><table><thead><tr><th>VRZ Depth</th><th>Filled</th><th>W:L:E</th><th>WR %</th><th>Avg R</th><th>Total R</th><th>Net &#8377;</th></tr></thead><tbody id="bkDepth"></tbody></table></div>
    <div class="table-wrap compact-wrap"><table><thead><tr><th>Direction &amp; Month</th><th>Filled</th><th>W:L:E</th><th>WR %</th><th>Avg R</th><th>Total R</th><th>Net &#8377;</th></tr></thead><tbody id="bkDirMonth"></tbody></table></div>
  </div>

  <div class="h2-row">
    <h2>Daily Breakdown (<span id="dailyDayCount">0</span> Trading Days)</h2>
    <button type="button" class="cols-btn" data-table="dailyTable">Columns &#9662;</button>
  </div>
  <div class="table-wrap compact-wrap">
    <table id="dailyTable">
      <thead><tr><th>Date</th><th>Filled</th><th>W:L:E</th><th>WR %</th><th>Total R</th><th>Max Conc</th><th>Day PnL %</th><th>Day Net &#8377;</th></tr></thead>
      <tbody id="dailyTbody"></tbody>
    </table>
  </div>

  <div id="colFilterMenu" class="cf-menu">
    <div id="cfStrSection" style="display:flex;flex-direction:column;gap:6px;">
      <input id="cfSearch" type="text" placeholder="Search values..." />
      <div class="cf-actions"><button type="button" id="cfSelectAll">Select All</button><button type="button" id="cfClearAll">Clear</button></div>
      <div id="cfList" class="cf-list"></div>
    </div>
    <div id="cfNumSection" style="display:none;flex-direction:column;gap:6px;">
      <select id="cfNumOp" style="width:100%;">
        <option value="all">All</option><option value="eq">=</option><option value="neq">!=</option>
        <option value="gt">&gt;</option><option value="gte">&gt;=</option><option value="lt">&lt;</option><option value="lte">&lt;=</option>
        <option value="between">Between</option><option value="blank">Blank</option><option value="not_blank">Not Blank</option>
      </select>
      <input id="cfNumVal1" type="number" step="any" placeholder="Value..." style="width:100%;box-sizing:border-box;" />
      <input id="cfNumVal2" type="number" step="any" placeholder="Max value..." style="display:none;width:100%;box-sizing:border-box;" />
      <button type="button" id="cfNumClearBtn" class="reset-btn">Clear</button>
    </div>
    <div class="cf-footer"><button type="button" id="cfCancelBtn">Cancel</button><button type="button" id="cfApplyBtn" class="cf-apply">Apply</button></div>
  </div>
  <div id="colVisMenu" class="cf-menu"><div class="cf-actions"><button type="button" id="cvShowAll">Show All</button><button type="button" id="cvReset">Reset</button></div><div id="cvList" class="cf-list"></div></div>
  <style id="colVisStyles"></style>

<script>
const search = document.getElementById("search");
const ambToggle = document.getElementById("ambToggle");
const ambCountEl = document.getElementById("ambCount");
const minPxToggle = document.getElementById("minPxToggle");
const minPxInput = document.getElementById("minPxInput");
const minPxCountEl = document.getElementById("minPxCount");
const capInput = document.getElementById("capInput");
const levInput = document.getElementById("levInput");
const riskInput = document.getElementById("riskInput");
const bpLabel = document.getElementById("bpLabel");
const slotsSelect = document.getElementById("slotsSelect");
const tbody = document.getElementById("tbody");
const allRows = Array.from(tbody.rows);
ambCountEl.textContent = String(allRows.filter(tr => tr.dataset.amb === "1").length);

const colSelectedSets = new Map();
const colNumRules = new Map();
let openFilterCol = null, openFilterType = null, draftSelectedSet = null;
let activeExpId = "all";

function calcOrderFrictionJS(px, qty, side) {{
  const tov = px * qty;
  const brk = Math.min(20.0, 0.0003 * tov);
  const exch = 0.0000297 * tov;
  const sebi = 0.000001 * tov;
  const gst = 0.18 * (brk + exch + sebi);
  const stmp = side === "BUY" ? 0.00003 * tov : 0.0;
  const stt = side === "SELL" ? 0.00025 * tov : 0.0;
  return brk + exch + sebi + gst + stmp + stt;
}}

function calcRowEconomics(tr, cap, lev, riskPct, slotsDiv) {{
  const entryPx = parseFloat(tr.dataset.entrypx || "0");
  const exitPx = parseFloat(tr.dataset.exitpx || "0");
  const rPts = parseFloat(tr.dataset.rpts || "0");
  const pnlPts = parseFloat(tr.dataset.pnlpts || "0");
  const out = tr.dataset.out;
  const dir = tr.dataset.dir;
  const slotBP = (cap * lev) / Math.max(1, slotsDiv);
  const riskRs = cap * (riskPct / 100.0);
  let qty = 0;
  if (entryPx > 0) {{
    qty = riskPct > 0 && rPts > 0
      ? Math.min(Math.floor(riskRs / rPts), Math.floor(slotBP / entryPx))
      : Math.floor(slotBP / entryPx);
  }}
  let gross = 0, fric = 0, net = 0;
  if (out !== "UNFILLED" && out !== "INVALID" && qty > 0 && exitPx > 0) {{
    gross = qty * pnlPts;
    fric = dir === "LONG"
      ? calcOrderFrictionJS(entryPx, qty, "BUY") + calcOrderFrictionJS(exitPx, qty, "SELL")
      : calcOrderFrictionJS(entryPx, qty, "SELL") + calcOrderFrictionJS(exitPx, qty, "BUY");
    net = gross - fric;
  }}
  return {{ qty, gross, fric, net }};
}}

function recomputeQuantities() {{
  const cap = Math.max(1000, parseFloat(capInput.value) || 100000);
  const lev = Math.max(1, parseFloat(levInput.value) || 4.5);
  const riskPct = Math.max(0, parseFloat(riskInput.value) || 1.0);
  const slots = parseInt(slotsSelect.value, 10) || 0;
  bpLabel.textContent = "₹" + Math.round(cap * lev).toLocaleString("en-IN");
  const slotsDiv = slots > 0 ? slots : 1;
  for (const tr of allRows) {{
    const ec = calcRowEconomics(tr, cap, lev, riskPct, slotsDiv);
    tr._ec = ec;
    const qc = tr.querySelector(".cell-qty");
    const pc = tr.querySelector(".cell-pnlrs");
    if (qc) qc.textContent = String(ec.qty);
    if (pc) {{
      const s = ec.net >= 0 ? "+" : "-";
      pc.textContent = s + Math.round(Math.abs(ec.net)).toLocaleString("en-IN");
    }}
  }}
}}

function runSlotFilter(rows, maxSlots, cap, lev, riskPct, predicate) {{
  const sorted = rows.filter(tr => (!predicate || predicate(tr)) && tr.dataset.out !== "UNFILLED" && tr.dataset.out !== "INVALID")
    .sort((a, b) => (parseInt(a.dataset.inep || "0", 10) - parseInt(b.dataset.inep || "0", 10))
      || (parseFloat(a.dataset.bem || "0") - parseFloat(b.dataset.bem || "0"))
      || (parseInt(b.dataset.depth || "0", 10) - parseInt(a.dataset.depth || "0", 10)));
  const activeExits = [];
  const chosen = [];
  const slotsDiv = maxSlots > 0 ? maxSlots : 1;
  let eq = 0, peak = 0, maxDD = 0;
  for (const tr of sorted) {{
    const inEp = parseInt(tr.dataset.inep || "0", 10);
    const outEp = parseInt(tr.dataset.outep || "0", 10);
    if (!inEp || !outEp) continue;
    for (let i = activeExits.length - 1; i >= 0; i--) {{
      if (activeExits[i] <= inEp) activeExits.splice(i, 1);
    }}
    if (maxSlots > 0 && activeExits.length >= maxSlots) continue;
    activeExits.push(outEp);
    const ec = calcRowEconomics(tr, cap, lev, riskPct, slotsDiv);
    chosen.push({{ tr, ec }});
    eq += ec.net;
    if (eq > peak) peak = eq;
    if (peak - eq > maxDD) maxDD = peak - eq;
  }}
  let w = 0, l = 0, e = 0, amb = 0, totR = 0, gross = 0, fric = 0, netPre = 0;
  for (const {{ tr, ec }} of chosen) {{
    if (tr.dataset.out === "WIN") w++;
    else if (tr.dataset.out === "LOSS") l++;
    else e++;
    if (tr.dataset.amb === "1") amb++;
    totR += parseFloat(tr.dataset.rmult || "0");
    gross += ec.gross; fric += ec.fric; netPre += ec.net;
  }}
  const tax = netPre > 0 ? 0.30 * netPre : 0;
  const n = chosen.length;
  const days = new Set(chosen.map(x => x.tr.dataset.date)).size || 1;
  return {{ n, days, w, l, e, amb, wr: n ? (w/n*100) : 0, totR, avgR: n ? (totR/n) : 0, gross, fric, postTax: netPre - tax, maxDD, chosenSet: new Set(chosen.map(x => x.tr)) }};
}}

const EXP_PRESETS = [
  {{ id: "all", label: "0. All Unified V3 BOF Trades", slots: 0, pred: tr => parseFloat(tr.dataset.entrypx) >= 100, desc: "All confirmed V3 BOF trades (>= ₹100) with close breakout, t+1 structural break, BEM <= 1%, body >= 35%, ATR <= 2.5x, Swing(2h) regime alignment, 1 BOF/VRZ/side, t+2 Open fill, 2-bar SL, and fixed 3R." }},
  {{ id: "slot1", label: "1. Unified V3 + 1-Slot Lock (Tie: Lowest BEM)", slots: 1, pred: tr => parseFloat(tr.dataset.entrypx) >= 100, desc: "1 active position at a time across all 399 symbols; simultaneous BOFs ranked by lowest BEM % (highest failure probability per PDF) then highest VRZ depth." }},
  {{ id: "slot5", label: "2. Unified V3 + 5-Slot Lock (Tie: Lowest BEM)", slots: 5, pred: tr => parseFloat(tr.dataset.entrypx) >= 100, desc: "Up to 5 concurrent non-overlapping positions sharing ₹4.5L MIS buying power, sized by fixed 1% equity risk per trade." }},
  {{ id: "ranging", label: "3. Market Regime = RANGING Only", slots: 0, pred: tr => parseFloat(tr.dataset.entrypx) >= 100 && tr.dataset.regsw === "RANGING", desc: "Inspects only trades occurring when the TD-1 HTF 2h swing regime was RANGING (both Long and Short BOFs allowed per PDF Sec. 17.2)." }},
  {{ id: "trending", label: "4. Market Regime = TRENDING (UP/DOWN) Only", slots: 0, pred: tr => parseFloat(tr.dataset.entrypx) >= 100 && (tr.dataset.regsw === "UPTREND" || tr.dataset.regsw === "DOWNTREND"), desc: "Inspects only trend-aligned trades: Long BOFs at VRZ Low during UPTREND, and Short BOFs at VRZ High during DOWNTREND (PDF Sec. 17.1)." }},
  {{ id: "bem015_030", label: "5. Optimal BEM Window (0.15% – 0.30%)", slots: 0, pred: tr => parseFloat(tr.dataset.entrypx) >= 100 && parseFloat(tr.dataset.bem) >= 0.15 && parseFloat(tr.dataset.bem) <= 0.30, desc: "Moderate breakout extension (0.15% <= BEM <= 0.30%) showing clear trapped emotional participation without runaway momentum." }},
];

function renderExpTable() {{
  const cap = Math.max(1000, parseFloat(capInput.value) || 100000);
  const lev = Math.max(1, parseFloat(levInput.value) || 4.5);
  const riskPct = Math.max(0, parseFloat(riskInput.value) || 1.0);
  const expTbody = document.getElementById("expTbody");
  expTbody.innerHTML = EXP_PRESETS.map(p => {{
    const m = runSlotFilter(allRows, p.slots, cap, lev, riskPct, p.pred);
    const clr = v => v >= 0 ? "#26a69a" : "#ef5350";
    return `<tr style="${{p.id === activeExpId ? "background:#1a2639;" : ""}}">
      <td>${{p.label}}</td>
      <td>${{m.n}} (${{(m.n / 60).toFixed(2)}})</td>
      <td>${{m.w}} : ${{m.l}} : ${{m.e}}</td>
      <td>${{m.wr.toFixed(1)}}%</td>
      <td>${{m.amb}}</td>
      <td style="color:${{clr(m.totR)}};font-weight:700;">${{m.totR >= 0 ? "+" : ""}}${{m.totR.toFixed(1)}}R</td>
      <td style="color:${{clr(m.avgR)}};">${{m.avgR >= 0 ? "+" : ""}}${{m.avgR.toFixed(3)}}R</td>
      <td style="color:${{clr(m.gross)}};">${{m.gross >= 0 ? "+" : "-"}}₹${{Math.round(Math.abs(m.gross)).toLocaleString("en-IN")}}</td>
      <td style="color:#f5c542;">₹${{Math.round(m.fric).toLocaleString("en-IN")}}</td>
      <td style="color:${{clr(m.postTax)}};font-weight:700;">${{m.postTax >= 0 ? "+" : "-"}}₹${{Math.round(Math.abs(m.postTax)).toLocaleString("en-IN")}}</td>
      <td>₹${{Math.round(m.maxDD).toLocaleString("en-IN")}} (${{(m.maxDD/cap*100).toFixed(1)}}%)</td>
      <td><button type="button" class="exp-btn ${{p.id === activeExpId ? "active" : ""}}" onclick="selectExp('${{p.id}}')">Visualise</button></td>
    </tr>`;
  }}).join("");
  const cur = EXP_PRESETS.find(p => p.id === activeExpId) || EXP_PRESETS[0];
  document.getElementById("expDescBox").innerHTML = `<b>Selected View — ${{cur.label}}:</b> ${{cur.desc}}`;
}}

window.selectExp = (id) => {{
  activeExpId = id;
  const p = EXP_PRESETS.find(x => x.id === id) || EXP_PRESETS[0];
  slotsSelect.value = String(p.slots);
  recomputeQuantities();
  applyFilter();
}};

function getCellFilterVal(tr, colIdx, colType) {{
  const txt = tr.cells[colIdx].textContent.trim();
  if (colType === "num") {{
    if (txt === "-" || txt === "") return null;
    const v = parseFloat(txt.replace(/[^0-9.\\-]/g, ""));
    return isNaN(v) ? null : v;
  }}
  return txt === "" ? "-" : txt;
}}

function evalNumRule(val, r) {{
  if (!r || r.op === "all") return true;
  if (r.op === "blank") return val === null;
  if (r.op === "not_blank") return val !== null;
  if (val === null) return false;
  if (r.op === "eq") return val === r.v1;
  if (r.op === "neq") return val !== r.v1;
  if (r.op === "gt") return val > r.v1;
  if (r.op === "gte") return val >= r.v1;
  if (r.op === "lt") return val < r.v1;
  if (r.op === "lte") return val <= r.v1;
  if (r.op === "between") return val >= Math.min(r.v1, r.v2) && val <= Math.max(r.v1, r.v2);
  return true;
}}

function applyFilter() {{
  const q = search.value.trim().toUpperCase();
  const showAmb = ambToggle.checked;
  const useMinPx = minPxToggle.checked;
  const minPx = parseFloat(minPxInput.value) || 0;
  minPxCountEl.textContent = String(allRows.filter(tr => parseFloat(tr.dataset.entrypx) < minPx).length);
  const expObj = EXP_PRESETS.find(x => x.id === activeExpId) || EXP_PRESETS[0];
  const slots = parseInt(slotsSelect.value, 10) || 0;
  const cap = Math.max(1000, parseFloat(capInput.value) || 100000);
  const lev = Math.max(1, parseFloat(levInput.value) || 4.5);
  const riskPct = Math.max(0, parseFloat(riskInput.value) || 1.0);

  let candidateSet = null;
  if (slots > 0) {{
    const res = runSlotFilter(allRows, slots, cap, lev, riskPct, tr => {{
      if (useMinPx && parseFloat(tr.dataset.entrypx) < minPx) return false;
      if (!showAmb && tr.dataset.amb === "1") return false;
      return expObj.pred ? expObj.pred(tr) : true;
    }});
    candidateSet = res.chosenSet;
  }}

  const visibleRows = [];
  for (const tr of allRows) {{
    let ok = true;
    if (q && !tr.dataset.sym.includes(q)) ok = false;
    if (ok && !showAmb && tr.dataset.amb === "1") ok = false;
    if (ok && useMinPx && parseFloat(tr.dataset.entrypx) < minPx) ok = false;
    if (ok && expObj.pred && !expObj.pred(tr)) ok = false;
    if (ok && candidateSet && !candidateSet.has(tr)) ok = false;
    if (ok) {{
      for (const [colIdx, selSet] of colSelectedSets.entries()) {{
        if (selSet !== null && !selSet.has(getCellFilterVal(tr, colIdx, "str"))) {{ ok = false; break; }}
      }}
    }}
    if (ok) {{
      for (const [colIdx, rule] of colNumRules.entries()) {{
        if (rule !== null && !evalNumRule(getCellFilterVal(tr, colIdx, "num"), rule)) {{ ok = false; break; }}
      }}
    }}
    tr.style.display = ok ? "" : "none";
    if (ok) visibleRows.push(tr);
  }}
  document.getElementById("shownCount").textContent = `Showing ${{visibleRows.length}} rows`;
  recalcStats(visibleRows, cap);
  renderExpTable();
}}

function recalcStats(visibleRows, cap) {{
  const filled = visibleRows.filter(tr => tr.dataset.out !== "UNFILLED" && tr.dataset.out !== "INVALID");
  const inv = visibleRows.filter(tr => tr.dataset.out === "INVALID").length;
  let w = 0, l = 0, e = 0, totR = 0, gross = 0, fric = 0, netPre = 0, posPct = 0, negPct = 0, sumPct = 0;
  const byDay = new Map();
  for (const tr of filled) {{
    const out = tr.dataset.out;
    if (out === "WIN") w++; else if (out === "LOSS") l++; else e++;
    const rm = parseFloat(tr.dataset.rmult || "0");
    const pct = parseFloat(tr.dataset.pnl || "0");
    totR += rm; sumPct += pct;
    if (pct > 0) posPct += pct; else negPct += -pct;
    const ec = tr._ec || {{ gross: 0, fric: 0, net: 0 }};
    gross += ec.gross; fric += ec.fric; netPre += ec.net;
    const d = tr.dataset.date;
    if (!byDay.has(d)) byDay.set(d, []);
    byDay.get(d).push(tr);
  }}
  const n = filled.length;
  const wr = n ? (w / n * 100) : 0;
  const pf = negPct > 0 ? (posPct / negPct) : 0;
  const tax = netPre > 0 ? 0.30 * netPre : 0;
  const postTax = netPre - tax;

  // Peak concurrent across visible filled trades
  let peakConc = 0;
  for (const dRows of byDay.values()) {{
    const evs = [];
    for (const tr of dRows) {{
      const s = parseInt(tr.dataset.inep || "0", 10), ex = parseInt(tr.dataset.outep || "0", 10);
      if (s && ex) {{ evs.push([s, 1]); evs.push([ex, -1]); }}
    }}
    evs.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
    let cur = 0;
    for (const [, d] of evs) {{ cur += d; if (cur > peakConc) peakConc = cur; }}
  }}

  document.getElementById("kpiTotal").textContent = String(visibleRows.length);
  document.getElementById("kpiFilled").textContent = String(n);
  document.getElementById("kpiWL").textContent = `${{w}} : ${{l}}`;
  document.getElementById("kpiEodInv").textContent = `${{e}} / ${{inv}}`;
  document.getElementById("kpiWR").textContent = `${{wr.toFixed(1)}}%`;
  document.getElementById("kpiTotR").textContent = `${{totR >= 0 ? "+" : ""}}${{totR.toFixed(1)}}R`;
  document.getElementById("kpiTotR").style.color = totR >= 0 ? "#26a69a" : "#ef5350";
  document.getElementById("kpiAvgR").textContent = `AvgR: ${{n ? ((totR/n)>=0?"+":"") + (totR/n).toFixed(3) : "0.000"}}R`;
  document.getElementById("kpiPF").textContent = pf.toFixed(2);
  document.getElementById("kpiPeak").textContent = `Peak Conc: ${{peakConc}}`;
  document.getElementById("kpiGrossRs").textContent = `${{gross>=0?"+":"-"}}₹${{Math.round(Math.abs(gross)).toLocaleString("en-IN")}}`;
  document.getElementById("kpiGrossRs").style.color = gross >= 0 ? "#26a69a" : "#ef5350";
  document.getElementById("kpiPnlPctSub").textContent = `Sum PnL%: ${{sumPct>=0?"+":""}}${{sumPct.toFixed(1)}}%`;
  document.getElementById("kpiFricRs").textContent = `₹${{Math.round(fric).toLocaleString("en-IN")}}`;
  document.getElementById("kpiPostTaxRs").textContent = `${{postTax>=0?"+":"-"}}₹${{Math.round(Math.abs(postTax)).toLocaleString("en-IN")}}`;
  document.getElementById("kpiPostTaxRs").style.color = postTax >= 0 ? "#26a69a" : "#ef5350";
  document.getElementById("kpiPostTaxSub").textContent = `ROI: ${{((postTax/cap)*100)>=0?"+":""}}${{(postTax/cap*100).toFixed(1)}}% | Tax: ₹${{Math.round(tax).toLocaleString("en-IN")}}`;

  // Render breakdowns
  const aggGroups = (fn, keys) => {{
    const map = new Map();
    for (const tr of filled) {{
      const k = fn(tr);
      if (!map.has(k)) map.set(k, []);
      map.get(k).push(tr);
    }}
    const ks = keys ? keys.filter(k => map.has(k)) : Array.from(map.keys()).sort();
    return ks.map(k => {{
      const grp = map.get(k);
      let gw=0, gl=0, ge=0, gr=0, gnet=0;
      for (const tr of grp) {{
        if (tr.dataset.out==="WIN") gw++; else if (tr.dataset.out==="LOSS") gl++; else ge++;
        gr += parseFloat(tr.dataset.rmult || "0");
        gnet += (tr._ec ? tr._ec.net : 0);
      }}
      const clr = v => v >= 0 ? "#26a69a" : "#ef5350";
      return `<tr><td>${{k}}</td><td>${{grp.length}}</td><td>${{gw}}:${{gl}}:${{ge}}</td><td>${{(gw/grp.length*100).toFixed(1)}}%</td><td style="color:${{clr(gr)}};font-weight:600;">${{(gr/grp.length)>=0?"+":""}}${{(gr/grp.length).toFixed(3)}}R</td><td style="color:${{clr(gr)}};">${{gr>=0?"+":""}}${{gr.toFixed(1)}}R</td><td style="color:${{clr(gnet)}};">${{gnet>=0?"+":"-"}}₹${{Math.round(Math.abs(gnet)).toLocaleString("en-IN")}}</td></tr>`;
    }}).join("");
  }};
  document.getElementById("bkRegime").innerHTML = aggGroups(tr => tr.dataset.regsw, ["RANGING", "UPTREND", "DOWNTREND"]);
  document.getElementById("bkBem").innerHTML = aggGroups(tr => {{
    const b = parseFloat(tr.dataset.bem || "0");
    if (b <= 0.15) return "0.00-0.15%";
    if (b <= 0.30) return "0.15-0.30%";
    if (b <= 0.50) return "0.30-0.50%";
    return "0.50-1.00%+";
  }}, ["0.00-0.15%", "0.15-0.30%", "0.30-0.50%", "0.50-1.00%+"]);
  document.getElementById("bkDepth").innerHTML = aggGroups(tr => {{
    const d = parseInt(tr.dataset.depth || "2", 10);
    return d >= 5 ? "5+L/R" : `${{d}}L/${{d}}R`;
  }});
  document.getElementById("bkDirMonth").innerHTML = aggGroups(tr => `${{tr.dataset.dir}} (${{tr.dataset.date.slice(0,7)}})`);

  // Daily breakdown
  const sortedDays = Array.from(byDay.keys()).sort();
  document.getElementById("dailyDayCount").textContent = String(sortedDays.length);
  document.getElementById("dailyTbody").innerHTML = sortedDays.map(d => {{
    const grp = byDay.get(d);
    let dw=0, dl=0, de=0, dr=0, dp=0, dnet=0;
    const evs = [];
    for (const tr of grp) {{
      if (tr.dataset.out==="WIN") dw++; else if (tr.dataset.out==="LOSS") dl++; else de++;
      dr += parseFloat(tr.dataset.rmult || "0");
      dp += parseFloat(tr.dataset.pnl || "0");
      dnet += (tr._ec ? tr._ec.net : 0);
      const s = parseInt(tr.dataset.inep || "0", 10), ex = parseInt(tr.dataset.outep || "0", 10);
      if (s && ex) {{ evs.push([s, 1]); evs.push([ex, -1]); }}
    }}
    evs.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
    let cur=0, mconc=0;
    for (const [,delta] of evs) {{ cur += delta; if (cur > mconc) mconc = cur; }}
    const clr = v => v >= 0 ? "#26a69a" : "#ef5350";
    return `<tr><td>${{d}}</td><td>${{grp.length}}</td><td>${{dw}}:${{dl}}:${{de}}</td><td>${{(dw/grp.length*100).toFixed(1)}}%</td><td style="color:${{clr(dr)}};">${{dr>=0?"+":""}}${{dr.toFixed(1)}}R</td><td>${{mconc}}</td><td style="color:${{clr(dp)}};">${{dp>=0?"+":""}}${{dp.toFixed(2)}}%</td><td style="color:${{clr(dnet)}};font-weight:600;">${{dnet>=0?"+":"-"}}₹${{Math.round(Math.abs(dnet)).toLocaleString("en-IN")}}</td></tr>`;
  }}).join("");
}}

// Column Filter Popover Logic
const colFilterMenu = document.getElementById("colFilterMenu");
const cfSearch = document.getElementById("cfSearch");
const cfList = document.getElementById("cfList");
const cfStrSection = document.getElementById("cfStrSection");
const cfNumSection = document.getElementById("cfNumSection");
const cfNumOp = document.getElementById("cfNumOp");
const cfNumVal1 = document.getElementById("cfNumVal1");
const cfNumVal2 = document.getElementById("cfNumVal2");

function renderCfList() {{
  const vals = Array.from(new Set(allRows.map(tr => getCellFilterVal(tr, openFilterCol, "str")))).sort();
  const q = cfSearch.value.trim().toLowerCase();
  const sel = draftSelectedSet || new Set(vals);
  cfList.innerHTML = "";
  for (const v of vals) {{
    if (q && !v.toLowerCase().includes(q)) continue;
    const lbl = document.createElement("label"); lbl.className = "cf-item";
    const cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = sel.has(v);
    cb.onchange = () => {{ if (cb.checked) draftSelectedSet.add(v); else draftSelectedSet.delete(v); }};
    const sp = document.createElement("span"); sp.textContent = v;
    lbl.appendChild(cb); lbl.appendChild(sp); cfList.appendChild(lbl);
  }}
}}
for (const btn of document.querySelectorAll(".cf-btn")) {{
  btn.addEventListener("click", (ev) => {{
    ev.stopPropagation();
    openFilterCol = parseInt(btn.dataset.col, 10);
    openFilterType = btn.dataset.type;
    const rect = btn.getBoundingClientRect();
    colFilterMenu.style.display = "flex";
    colFilterMenu.style.left = Math.min(rect.left, window.innerWidth - 250) + "px";
    colFilterMenu.style.top = Math.min(rect.bottom + 4, window.innerHeight - 350) + "px";
    if (openFilterType === "num") {{
      cfStrSection.style.display = "none"; cfNumSection.style.display = "flex";
      const cur = colNumRules.get(openFilterCol) || {{ op: "all", v1: "", v2: "" }};
      cfNumOp.value = cur.op; cfNumVal1.value = cur.v1 ?? ""; cfNumVal2.value = cur.v2 ?? "";
      cfNumVal2.style.display = cur.op === "between" ? "" : "none";
    }} else {{
      cfNumSection.style.display = "none"; cfStrSection.style.display = "flex";
      const vals = Array.from(new Set(allRows.map(tr => getCellFilterVal(tr, openFilterCol, "str"))));
      draftSelectedSet = colSelectedSets.get(openFilterCol) ? new Set(colSelectedSets.get(openFilterCol)) : new Set(vals);
      cfSearch.value = ""; renderCfList();
    }}
  }});
}}
cfNumOp.addEventListener("change", () => {{ cfNumVal2.style.display = cfNumOp.value === "between" ? "" : "none"; }});
cfSearch.addEventListener("input", renderCfList);
document.getElementById("cfSelectAll").onclick = () => {{
  draftSelectedSet = new Set(allRows.map(tr => getCellFilterVal(tr, openFilterCol, "str"))); renderCfList();
}};
document.getElementById("cfClearAll").onclick = () => {{ draftSelectedSet = new Set(); renderCfList(); }};
document.getElementById("cfNumClearBtn").onclick = () => {{ cfNumOp.value = "all"; cfNumVal1.value = ""; cfNumVal2.value = ""; }};
document.getElementById("cfCancelBtn").onclick = () => {{ colFilterMenu.style.display = "none"; }};
document.getElementById("cfApplyBtn").onclick = () => {{
  const btn = document.querySelector(`.cf-btn[data-col="${{openFilterCol}}"]`);
  if (openFilterType === "num") {{
    const op = cfNumOp.value;
    if (op === "all") {{ colNumRules.set(openFilterCol, null); btn.classList.remove("active-filter"); btn.textContent = "All"; }}
    else {{ colNumRules.set(openFilterCol, {{ op, v1: parseFloat(cfNumVal1.value), v2: parseFloat(cfNumVal2.value) }}); btn.classList.add("active-filter"); btn.textContent = op; }}
  }} else {{
    const allV = new Set(allRows.map(tr => getCellFilterVal(tr, openFilterCol, "str")));
    if (draftSelectedSet.size === allV.size) {{ colSelectedSets.set(openFilterCol, null); btn.classList.remove("active-filter"); btn.textContent = "All"; }}
    else {{ colSelectedSets.set(openFilterCol, new Set(draftSelectedSet)); btn.classList.add("active-filter"); btn.textContent = `${{draftSelectedSet.size}} sel`; }}
  }}
  colFilterMenu.style.display = "none"; applyFilter();
}};

// Column Visibility Picker
const hiddenColsByTable = new Map();
const colVisMenu = document.getElementById("colVisMenu");
const cvList = document.getElementById("cvList");
let openColVisTable = null;
function applyColVisStyles() {{
  let css = "";
  for (const [tid, set] of hiddenColsByTable.entries()) {{
    for (const idx of set) css += `#${{tid}} th:nth-child(${{idx+1}}), #${{tid}} td:nth-child(${{idx+1}}) {{ display:none; }}\\n`;
  }}
  document.getElementById("colVisStyles").textContent = css;
}}
for (const btn of document.querySelectorAll(".cols-btn")) {{
  btn.addEventListener("click", (ev) => {{
    ev.stopPropagation();
    openColVisTable = btn.dataset.table;
    const ths = Array.from(document.getElementById(openColVisTable).tHead.rows[0].cells);
    const hSet = hiddenColsByTable.get(openColVisTable) || new Set();
    cvList.innerHTML = "";
    ths.forEach((th, idx) => {{
      const lbl = document.createElement("label"); lbl.className = "cf-item";
      const cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = !hSet.has(idx);
      cb.onchange = () => {{
        let cur = hiddenColsByTable.get(openColVisTable) || new Set();
        hiddenColsByTable.set(openColVisTable, cur);
        if (cb.checked) cur.delete(idx); else cur.add(idx);
        applyColVisStyles();
      }};
      const sp = document.createElement("span"); sp.textContent = th.textContent.trim();
      lbl.appendChild(cb); lbl.appendChild(sp); cvList.appendChild(lbl);
    }});
    const rect = btn.getBoundingClientRect();
    colVisMenu.style.display = "flex";
    colVisMenu.style.left = Math.min(rect.right - 230, window.innerWidth - 245) + "px";
    colVisMenu.style.top = Math.min(rect.bottom + 4, window.innerHeight - 340) + "px";
  }});
}}
document.getElementById("cvShowAll").onclick = () => {{ hiddenColsByTable.set(openColVisTable, new Set()); applyColVisStyles(); colVisMenu.style.display = "none"; }};
document.getElementById("cvReset").onclick = () => {{ hiddenColsByTable.set(openColVisTable, new Set()); applyColVisStyles(); colVisMenu.style.display = "none"; }};
document.addEventListener("click", (ev) => {{
  if (!colFilterMenu.contains(ev.target) && !ev.target.classList.contains("cf-btn")) colFilterMenu.style.display = "none";
  if (!colVisMenu.contains(ev.target) && !ev.target.classList.contains("cols-btn")) colVisMenu.style.display = "none";
}});

document.getElementById("resetFiltersBtn").onclick = () => {{
  search.value = ""; colSelectedSets.clear(); colNumRules.clear();
  document.querySelectorAll(".cf-btn").forEach(b => {{ b.classList.remove("active-filter"); b.textContent = "All"; }});
  activeExpId = "all"; slotsSelect.value = "0"; recomputeQuantities(); applyFilter();
}};
document.getElementById("downloadCsvBtn").onclick = () => {{
  const ths = Array.from(document.querySelectorAll("#ledgerTable thead tr:first-child th")).map(t => t.textContent.trim());
  const lines = [ths.join(",")];
  for (const tr of allRows) {{
    if (tr.style.display === "none") continue;
    lines.push(Array.from(tr.cells).map(td => `"${{td.textContent.trim().replace(/→/g,"").replace(/"/g,'""')}}"`).join(","));
  }}
  const blob = new Blob([lines.join("\\n")], {{ type: "text/csv;charset=utf-8;" }});
  const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = "bof_v3_filtered_ledger.csv"; a.click();
}};

function onConfigChange() {{ recomputeQuantities(); applyFilter(); }}
[search, minPxInput].forEach(el => el.addEventListener("input", onConfigChange));
[ambToggle, minPxToggle, capInput, levInput, riskInput, slotsSelect].forEach(el => el.addEventListener("change", onConfigChange));
recomputeQuantities();
applyFilter();
</script>
</body>
</html>
"""
    ledger_html_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_html_path.write_text(doc, encoding="utf-8")
    return ledger_html_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate Q1 2026 V3 BOF Trade Ledger HTML + per-symbol deep-linked charts.")
    parser.add_argument("--data-root", default=r"C:\Guna\Antigravity\Algo-2\Data")
    parser.add_argument("--year", type=int, default=2026)
    parser.add_argument("--warmup-start", default="2025-12-01")
    parser.add_argument("--start", default="2026-01-01")
    parser.add_argument("--end", default="2026-03-31 23:59:59")
    parser.add_argument("--eod-time", default="15:10")
    parser.add_argument("--out-csv", default=r"output\bof_v3_ledger_2026_Jan_Mar.csv")
    parser.add_argument("--out-html", default=r"output\bof_v3_ledger_2026_Jan_Mar.html")
    parser.add_argument("--charts-dir", default=r"charts\bof_v3_2026_Jan_Mar")
    parser.add_argument("--preset", choices=["v3_strict", "raw30_1bar", "raw30_3bar"], default="v3_strict")
    parser.add_argument("--require-2h-confirmation", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--require-staircase", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--target-count", type=int, default=None)
    parser.add_argument("--regime-filter", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--max-breakout-bars", type=int, default=None)
    parser.add_argument("--require-structural-break", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--min-body-ratio", type=float, default=None)
    parser.add_argument("--max-candle-atr", type=float, default=None)
    parser.add_argument("--max-bem-pct", type=float, default=None)
    parser.add_argument("--bof-cap-scope", choices=["per_day", "per_vrz_lifetime"], default=None)
    parser.add_argument("--rule-label", default=None)
    parser.add_argument("--workers", type=int, default=10)
    args = parser.parse_args()

    if args.preset == "v3_strict":
        htf_cfg = HTFSRConfig.v3_bof_preset(regime_method="swing_structure", regime_swing_timeframe="2h")
        ttf_cfg = TTFConfig.v3_bof_preset(
            require_full_htf_levels=True,
            bof_cap_scope="per_vrz_lifetime",
            regime_filter_enabled=True,
            target_mode="fixed_3r",
            min_body_to_range_ratio=0.35,
            max_candle_atr_mult=2.5,
            no_new_entry_after_time="14:45",
        )
        rule_label = "BOF Strict"
    else:
        bo_bars = 1 if args.preset == "raw30_1bar" else 3
        htf_cfg = HTFSRConfig(
            target_count=10,
            require_2h_confirmation=False,
            require_staircase=False,
            uncrossed_mode=UncrossedMode.PIVOTS_ONLY,
            exclude_evening_sessions=True,
            max_session_open_delay_minutes=15,
            regime_method="swing_structure",
        )
        ttf_cfg = TTFConfig.v3_bof_preset(
            require_full_htf_levels=False,
            bof_cap_scope="per_day",
            regime_filter_enabled=False,
            max_breakout_bars=bo_bars,
            require_structural_break=False,
            min_body_to_range_ratio=0.0,
            max_candle_atr_mult=0.0,
            max_bem_pct=0.0,
            target_mode="fixed_3r",
            no_new_entry_after_time="14:45",
        )
        rule_label = f"Raw30 {bo_bars}-Bar"

    from dataclasses import replace as _dc_replace
    if args.require_2h_confirmation is not None:
        htf_cfg = _dc_replace(htf_cfg, require_2h_confirmation=args.require_2h_confirmation)
    if args.require_staircase is not None:
        htf_cfg = _dc_replace(htf_cfg, require_staircase=args.require_staircase)
    if args.target_count is not None:
        htf_cfg = _dc_replace(htf_cfg, target_count=args.target_count)
    if args.regime_filter is not None:
        ttf_cfg = _dc_replace(ttf_cfg, regime_filter_enabled=args.regime_filter)
    if args.max_breakout_bars is not None:
        ttf_cfg = _dc_replace(ttf_cfg, max_breakout_bars=args.max_breakout_bars)
    if args.require_structural_break is not None:
        ttf_cfg = _dc_replace(ttf_cfg, require_structural_break=args.require_structural_break)
    if args.min_body_ratio is not None:
        ttf_cfg = _dc_replace(ttf_cfg, min_body_to_range_ratio=args.min_body_ratio)
    if args.max_candle_atr is not None:
        ttf_cfg = _dc_replace(ttf_cfg, max_candle_atr_mult=args.max_candle_atr)
    if args.max_bem_pct is not None:
        ttf_cfg = _dc_replace(ttf_cfg, max_bem_pct=args.max_bem_pct)
    if args.bof_cap_scope is not None:
        ttf_cfg = _dc_replace(ttf_cfg, bof_cap_scope=args.bof_cap_scope)
    if args.rule_label is not None:
        rule_label = args.rule_label

    exec_cfg = ExecutionConfig.v3_bof_preset(
        sl_buffer_pct=0.0,
        target_mode="fixed_3r",
        fixed_risk_per_trade=1000.0,
        max_notional_cap=450000.0,
        one_trade_per_day=False,
    )

    t0 = time.perf_counter()
    year_dir = Path(args.data_root) / f"nifty_total_market_5m_{args.year}"
    symbols = list_available_symbols(args.data_root)
    year_symbols = [
        s
        for s in symbols
        if any((year_dir / name).exists() for name in (f"{s}.NS_5m.csv", f"{s}_5m.csv", f"{s}.csv"))
    ]

    charts_dir = Path(args.charts_dir)
    charts_dir.mkdir(parents=True, exist_ok=True)
    tasks = [
        (sym, args.data_root, args.year, args.warmup_start, args.start, args.end, args.eod_time, str(charts_dir), htf_cfg, ttf_cfg, exec_cfg, rule_label)
        for sym in year_symbols
    ]

    all_rows: list[dict[str, object]] = []
    tot_n_bo = 0
    tot_n_bof = 0
    tot_n_bof_raw = 0
    errors: list[tuple[str, str]] = []
    done = 0

    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(_run_symbol_visual, t) for t in tasks]
        for fut in as_completed(futures):
            sym, rows, n_bo, n_bof, n_bof_raw, err = fut.result()
            done += 1
            if done % 100 == 0 or done == len(tasks):
                print(f"  Progress: {done}/{len(tasks)} symbols ({time.perf_counter()-t0:.1f}s)", flush=True)
            if err is not None:
                errors.append((sym, err))
                continue
            tot_n_bo += n_bo
            tot_n_bof += n_bof
            tot_n_bof_raw += n_bof_raw
            all_rows.extend(rows)

    all_rows.sort(key=lambda r: (str(r["Date"]), str(r["Rev_Time"]), str(r["Symbol"])))
    _resolve_1m_visual_rows(all_rows, args.eod_time)

    out_csv = Path(args.out_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    if all_rows:
        with out_csv.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(all_rows[0].keys()))
            writer.writeheader()
            writer.writerows(all_rows)

    out_html = _write_bof_ledger_html(
        rows=all_rows,
        ledger_html_path=Path(args.out_html),
        charts_dir=charts_dir,
        title=f"BOF Trade Ledger ({rule_label}) — {args.start} to {args.end[:10]} ({len(all_rows)} Setups)",
        n_bo=tot_n_bo,
        n_bof=tot_n_bof,
        n_bof_raw=tot_n_bof_raw,
    )
    chart_cnt = len({str(r["Symbol"]) for r in all_rows})
    print(f"Completed in {time.perf_counter()-t0:.2f}s (errors={len(errors)}) | Setups={len(all_rows)} | Charts={chart_cnt}")
    print(f"CSV: {out_csv.resolve()}")
    print(f"HTML: {out_html.resolve()}")


if __name__ == "__main__":
    main()
