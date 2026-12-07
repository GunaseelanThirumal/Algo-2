"""3-month (or custom range) decoupled backtest runner & Trade Ledger HTML builder."""

from __future__ import annotations

import argparse
import csv
import html
import os
import time
from collections import defaultdict, deque
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path

from data_loader import list_available_symbols, load_symbol_5m_candles
from execution import ExecutionConfig, IntradayTradeExecutor, TradeOutcome, compute_trade_plan
from htf_sr import Candle, HTFSREngine, HTFSRConfig, SRState
from ttf_reversal import TTFConfig, TTFReversalEngine


def _run_symbol_backtest(
    task: tuple[str, str, int, str, str, str, int | None, bool, float, float, str, int, int, float]
) -> tuple[str, list[dict[str, object]], str | None]:
    (
        sym,
        data_root,
        year,
        warmup_start,
        eval_start,
        eval_end,
        max_lookback_days,
        require_full_htf,
        entry_offset_pct,
        sl_offset_pct,
        eod_time,
        max_entry_candles,
        stagnation_minutes,
        stagnation_target_pct,
    ) = task
    try:
        candles = load_symbol_5m_candles(
            data_root=data_root,
            symbol=sym,
            years=[year],
            start=warmup_start,
            end=eval_end,
        )
        if not candles:
            return (sym, [], None)

        d_start = datetime.strptime(eval_start, "%Y-%m-%d").date()
        d_end = datetime.strptime(eval_end[:10], "%Y-%m-%d").date()

        by_day: dict[date, list[Candle]] = defaultdict(list)
        for c in candles:
            by_day[c.timestamp.date()].append(c)

        ordered_days = sorted(by_day.keys())
        htf_engine = HTFSREngine(config=HTFSRConfig(max_window_days=max_lookback_days))
        ttf_cfg = TTFConfig(require_full_htf_levels=require_full_htf)
        exec_cfg = ExecutionConfig(
            entry_offset_pct=entry_offset_pct,
            sl_offset_pct=sl_offset_pct,
            max_entry_candles=max_entry_candles,
            stagnation_minutes=stagnation_minutes,
            stagnation_target_pct=stagnation_target_pct,
        )

        recent_5m: list[Candle] = []
        daily_turnovers: list[float] = []
        daily_avg_bar_vols: list[float] = []
        ema9: float | None = None
        ema20: float | None = None
        k9 = 2.0 / (9.0 + 1.0)
        k20 = 2.0 / (20.0 + 1.0)
        vwap_buf: deque[tuple[float, float]] = deque(maxlen=20)
        last_c: Candle | None = None
        for d in ordered_days:
            if d >= d_start:
                break
            d_bars = by_day[d]
            for c in d_bars:
                htf_engine.resampler.update(c)
                last_c = c
                ema9 = c.close if ema9 is None else (c.close * k9 + ema9 * (1.0 - k9))
                ema20 = c.close if ema20 is None else (c.close * k20 + ema20 * (1.0 - k20))
                tp = (c.high + c.low + c.close) / 3.0
                vwap_buf.append((tp * c.volume, c.volume))
            if d_bars:
                daily_turnovers.append(sum(c.close * c.volume for c in d_bars))
                daily_avg_bar_vols.append(sum(c.volume for c in d_bars) / len(d_bars))
            recent_5m.extend(d_bars)
            if len(recent_5m) > 150:
                recent_5m = recent_5m[-150:]

        rows: list[dict[str, object]] = []
        for d in ordered_days:
            if d < d_start or d > d_end:
                continue
            day_candles = by_day[d]
            to_20d_cr = (
                sum(daily_turnovers[-20:]) / len(daily_turnovers[-20:]) / 1e7
                if len(daily_turnovers) >= 5
                else None
            )
            avg_bar_vol_10d = (
                sum(daily_avg_bar_vols[-10:]) / len(daily_avg_bar_vols[-10:])
                if len(daily_avg_bar_vols) >= 3
                else None
            )
            if last_c is not None:
                htf_eod = htf_engine._compute_state(as_of=last_c.timestamp + timedelta(minutes=5))
            else:
                htf_eod = SRState(as_of=day_candles[0].timestamp)

            ttf = TTFReversalEngine(htf_levels=htf_eod, config=ttf_cfg)
            if recent_5m:
                ttf.seed_history(recent_5m[-150:])
            day_ttf_states = ttf.process_day(day_candles)

            # Take the first valid TTF signal of the day before EOD cutoff that has valid execution geometry.
            chosen_sig = None
            chosen_plan = None
            for st in day_ttf_states:
                for sig in st.new_signals:
                    if sig.reversal_time.strftime("%H:%M") >= eod_time:
                        continue
                    plan, _ = compute_trade_plan(sym, sig, exec_cfg)
                    if plan is not None:
                        chosen_sig = sig
                        chosen_plan = plan
                        break
                if chosen_plan is not None:
                    break

            if chosen_sig is not None and chosen_plan is not None:
                ex = IntradayTradeExecutor(chosen_plan, exec_cfg)
                rec = None
                intraday_bars = [c for c in day_candles if c.timestamp.strftime("%H:%M") < eod_time]
                for c in intraday_bars:
                    if c.timestamp <= chosen_sig.reversal_time:
                        continue
                    rec = ex.on_candle(c)
                    if rec is not None:
                        break
                if rec is None:
                    eod_bar = intraday_bars[-1] if intraday_bars else day_candles[-1]
                    rec = ex.close_eod(eod_bar)

                rev_vol = 0.0
                rev_ema9: float | None = None
                rev_ema20: float | None = None
                rev_vwap20: float | None = None
                rev_close: float | None = None
                cur_ema9 = ema9
                cur_ema20 = ema20
                cur_vwap_buf = deque(vwap_buf, maxlen=20)
                for c in day_candles:
                    cur_ema9 = c.close if cur_ema9 is None else (c.close * k9 + cur_ema9 * (1.0 - k9))
                    cur_ema20 = c.close if cur_ema20 is None else (c.close * k20 + cur_ema20 * (1.0 - k20))
                    tp = (c.high + c.low + c.close) / 3.0
                    cur_vwap_buf.append((tp * c.volume, c.volume))
                    if c.timestamp == chosen_sig.reversal_time:
                        rev_vol = c.volume
                        rev_close = c.close
                        rev_ema9 = cur_ema9
                        rev_ema20 = cur_ema20
                        tot_v = sum(v for _, v in cur_vwap_buf)
                        rev_vwap20 = (sum(pv for pv, _ in cur_vwap_buf) / tot_v) if tot_v > 0 else c.close
                        break

                rvol = (
                    rev_vol / avg_bar_vol_10d
                    if avg_bar_vol_10d is not None and avg_bar_vol_10d > 0
                    else None
                )
                vs_vwap20 = (
                    ("ABOVE" if rev_close >= rev_vwap20 else "BELOW")
                    if (rev_close is not None and rev_vwap20 is not None)
                    else ""
                )

                rows.append(
                    {
                        "Symbol": sym,
                        "Date": d.strftime("%Y-%m-%d"),
                        "Scenario": chosen_plan.scenario.value,
                        "Direction": chosen_plan.direction,
                        "HTF_Level": f"{chosen_plan.htf_price:.2f}",
                        "Rev_Time": chosen_plan.reversal_time.strftime("%Y-%m-%d %H:%M"),
                        "Rev_Epoch": int(chosen_plan.reversal_time.timestamp()),
                        "Order_Time": rec.order_placed_time.strftime("%H:%M") if rec.order_placed_time else "",
                        "Entry_Price": f"{chosen_plan.entry_price:.2f}",
                        "SL_Price": f"{chosen_plan.sl_price:.2f}",
                        "Target_Price": f"{chosen_plan.target_price:.2f}",
                        "Entry_Time": rec.entry_time.strftime("%H:%M") if rec.entry_time else "",
                        "Exit_Time": rec.exit_time.strftime("%H:%M") if rec.exit_time else "",
                        "Entry_Epoch": int(rec.entry_time.timestamp()) if rec.entry_time else None,
                        "Exit_Epoch": int(rec.exit_time.timestamp()) if rec.exit_time else None,
                        "Exit_Price": f"{rec.exit_price:.2f}" if rec.exit_price is not None else "",
                        "Outcome": rec.outcome.value,
                        "PnL_Pts": f"{rec.pnl_points:.2f}",
                        "PnL_Pct": f"{rec.pnl_pct:.3f}",
                        "TO_20D_Cr": f"{to_20d_cr:.2f}" if to_20d_cr is not None else "",
                        "RVol": f"{rvol:.2f}" if rvol is not None else "",
                        "EMA_9": f"{rev_ema9:.2f}" if rev_ema9 is not None else "",
                        "EMA_20": f"{rev_ema20:.2f}" if rev_ema20 is not None else "",
                        "VWAP_20": f"{rev_vwap20:.2f}" if rev_vwap20 is not None else "",
                        "vs_VWAP_20": vs_vwap20,
                        "Note": rec.note,
                    }
                )

            for c in day_candles:
                htf_engine.resampler.update(c)
                last_c = c
                ema9 = c.close if ema9 is None else (c.close * k9 + ema9 * (1.0 - k9))
                ema20 = c.close if ema20 is None else (c.close * k20 + ema20 * (1.0 - k20))
                tp = (c.high + c.low + c.close) / 3.0
                vwap_buf.append((tp * c.volume, c.volume))
            if day_candles:
                daily_turnovers.append(sum(c.close * c.volume for c in day_candles))
                daily_avg_bar_vols.append(sum(c.volume for c in day_candles) / len(day_candles))
            recent_5m.extend(day_candles)
            if len(recent_5m) > 150:
                recent_5m = recent_5m[-150:]

        return (sym, rows, None)
    except Exception as exc:
        return (sym, [], str(exc))


def _compute_daily_stats(rows: list[dict[str, object]]) -> tuple[list[dict[str, object]], float, int]:
    """Compute per-day trade count, Win:Loss, Win Rate, Profit Factor, and interval overlap."""
    by_day: dict[str, list[dict[str, object]]] = defaultdict(list)
    for r in rows:
        by_day[str(r["Date"])].append(r)

    daily_rows: list[dict[str, object]] = []
    overall_gross_win = 0.0
    overall_gross_loss = 0.0
    overall_max_concurrent = 0

    for d_str in sorted(by_day.keys()):
        day_list = by_day[d_str]
        filled = [r for r in day_list if r["Outcome"] != TradeOutcome.UNFILLED.value]
        wins = sum(1 for r in filled if r["Outcome"] == TradeOutcome.WIN.value)
        losses = sum(1 for r in filled if r["Outcome"] == TradeOutcome.LOSS.value)
        eods = sum(1 for r in filled if r["Outcome"] == TradeOutcome.EOD_EXIT.value)
        unfilled = len(day_list) - len(filled)

        win_rate = (wins / len(filled) * 100.0) if filled else 0.0
        gross_win = sum(float(r["PnL_Pct"]) for r in filled if float(r["PnL_Pct"]) > 0)
        gross_loss = sum(-float(r["PnL_Pct"]) for r in filled if float(r["PnL_Pct"]) < 0)
        overall_gross_win += gross_win
        overall_gross_loss += gross_loss

        if gross_loss > 0:
            pf_str = f"{gross_win / gross_loss:.2f}"
        elif gross_win > 0:
            pf_str = "INF"
        else:
            pf_str = "0.00"

        # Interval sweep-line for exact non-overlapping vs overlapping trades:
        # Process exits (-1) before entries (+1) at the same timestamp so touching
        # endpoints [t1, t2] and [t2, t3] do NOT count as overlapping.
        intervals: list[tuple[int, int]] = []
        events: list[tuple[int, int]] = []
        for r in filled:
            s_ep = r.get("Entry_Epoch")
            e_ep = r.get("Exit_Epoch")
            if s_ep is not None and e_ep is not None:
                s_i, e_i = int(s_ep), int(e_ep)
                intervals.append((s_i, e_i))
                events.append((s_i, 1))
                events.append((e_i, -1))
        events.sort(key=lambda x: (x[0], x[1]))

        cur_open = 0
        max_concurrent = 0
        for _, delta in events:
            cur_open += delta
            if cur_open > max_concurrent:
                max_concurrent = cur_open

        overlap_trades = 0
        for i, (s1, e1) in enumerate(intervals):
            for j, (s2, e2) in enumerate(intervals):
                if i != j and s1 < e2 and s2 < e1:
                    overlap_trades += 1
                    break

        if max_concurrent > overall_max_concurrent:
            overall_max_concurrent = max_concurrent

        daily_rows.append(
            {
                "Date": d_str,
                "Filled": len(filled),
                "Unfilled": unfilled,
                "Wins": wins,
                "Losses": losses,
                "EOD": eods,
                "WinRate": win_rate,
                "ProfitFactor": pf_str,
                "MaxConcurrent": max_concurrent,
                "OverlappingTrades": overlap_trades,
                "DayPnLPct": sum(float(r["PnL_Pct"]) for r in filled),
            }
        )

    overall_pf = (overall_gross_win / overall_gross_loss) if overall_gross_loss > 0 else 0.0
    return daily_rows, overall_pf, overall_max_concurrent


def _tag_rule1_h2h_l2l(rows: list[dict[str, object]]) -> dict[tuple[str, str], str]:
    """Identify TD-1 -> TD same-direction line breaks (High->High / Low->Low).

    Returns a mapping of (Symbol, Date) -> 'H2H' | 'L2L' for rows eliminated by Rule 1.
    """
    all_dates = sorted({str(r["Date"]) for r in rows})
    date_to_idx = {d: i for i, d in enumerate(all_dates)}
    by_sym_td: dict[tuple[str, int], str] = {}
    for r in rows:
        sym = str(r["Symbol"])
        td = date_to_idx[str(r["Date"])]
        by_sym_td[(sym, td)] = str(r["Direction"])

    tags: dict[tuple[str, str], str] = {}
    for r in rows:
        sym = str(r["Symbol"])
        d_str = str(r["Date"])
        td = date_to_idx[d_str]
        cur_dir = str(r["Direction"])
        prev_dir = by_sym_td.get((sym, td - 1))
        if prev_dir == cur_dir:
            tags[(sym, d_str)] = "H2H" if cur_dir == "SHORT" else "L2L"
    return tags


def _write_ledger_html(
    rows: list[dict[str, object]],
    ledger_html_path: Path,
    charts_dir: Path,
    title: str,
    entry_pct: float,
    sl_pct: float,
    default_capital: float = 100000.0,
    default_leverage: float = 4.5,
    default_min_price: float = 100.0,
    default_max_slots: int = 0,
) -> Path:
    wins = sum(1 for r in rows if r["Outcome"] == TradeOutcome.WIN.value)
    losses = sum(1 for r in rows if r["Outcome"] == TradeOutcome.LOSS.value)
    eods = sum(1 for r in rows if r["Outcome"] == TradeOutcome.EOD_EXIT.value)
    unfilled = sum(1 for r in rows if r["Outcome"] == TradeOutcome.UNFILLED.value)
    filled = wins + losses + eods
    win_rate = (wins / filled * 100.0) if filled > 0 else 0.0
    total_pnl_pct = sum(float(r["PnL_Pct"]) for r in rows if r["Outcome"] != TradeOutcome.UNFILLED.value)
    daily_stats, overall_pf, peak_concurrent = _compute_daily_stats(rows)
    r1_tags = _tag_rule1_h2h_l2l(rows)

    rel_charts = Path(os.path.relpath(charts_dir.resolve(), ledger_html_path.parent.resolve())).as_posix()

    daily_table_rows = []
    for d in daily_stats:
        pnl = float(d["DayPnLPct"])
        pnl_color = "#26a69a" if pnl >= 0 else "#ef5350"
        daily_table_rows.append(
            f"<tr>"
            f"<td>{html.escape(str(d['Date']))}</td>"
            f"<td>{d['Filled']}</td>"
            f"<td>{d['Wins']} : {d['Losses']}</td>"
            f"<td>{d['EOD']}</td>"
            f"<td>{d['Unfilled']}</td>"
            f"<td>{d['WinRate']:.1f}%</td>"
            f"<td>{d['ProfitFactor']}</td>"
            f"<td>{d['OverlappingTrades']}</td>"
            f"<td>{d['MaxConcurrent']}</td>"
            f"<td style='color:{pnl_color};font-weight:600;'>{pnl:+.2f}%</td>"
            f"<td>-</td>"
            f"</tr>"
        )

    init_notional = (default_capital * default_leverage) / (default_max_slots if default_max_slots > 0 else 1)
    table_rows = []
    for r in rows:
        sym = str(r["Symbol"])
        out = str(r["Outcome"])
        sc = str(r["Scenario"])
        direction = str(r["Direction"])
        note = str(r.get("Note") or "")
        is_amb = "1" if note in ("same_bar_entry_and_sl", "same_bar_target_and_sl", "same_1m_entry_and_sl", "same_1m_target_and_sl") else "0"
        entry_px = float(r["Entry_Price"])
        pnl_pts = float(r["PnL_Pts"])
        pnl_pct = float(r["PnL_Pct"])
        init_qty = int(init_notional // entry_px) if entry_px > 0 else 0
        init_pnl_rs = (init_qty * pnl_pts) if out != "UNFILLED" else 0.0
        in_ep = r.get("Entry_Epoch") if r.get("Entry_Epoch") is not None else ""
        out_ep = r.get("Exit_Epoch") if r.get("Exit_Epoch") is not None else ""
        out_color = {
            "WIN": "#26a69a",
            "LOSS": "#ef5350",
            "EOD_EXIT": "#f5c542",
            "UNFILLED": "#787b86",
        }.get(out, "#d1d4dc")
        in_q = f"&in_ts={r['Entry_Epoch']}" if r.get("Entry_Epoch") is not None else ""
        out_q = f"&out_ts={r['Exit_Epoch']}&out={out}" if r.get("Exit_Epoch") is not None else ""
        href = (
            f"{rel_charts}/{html.escape(sym)}.html"
            f"?ts={r['Rev_Epoch']}&entry={r['Entry_Price']}&sl={r['SL_Price']}{in_q}{out_q}"
        )
        r1_tag = r1_tags.get((sym, str(r["Date"])), "")
        is_r1 = "1" if r1_tag else "0"
        amb_cell = (
            '<span style="background:#ff9800;color:#131722;font-size:10px;padding:1px 5px;border-radius:3px;font-weight:700;">AMB</span>'
            if is_amb == "1"
            else '<span style="color:#787b86;">-</span>'
        )
        r1_cell = (
            f'<span style="background:#7e57c2;color:#fff;font-size:10px;padding:1px 5px;border-radius:3px;font-weight:700;" title="Rule 1: {r1_tag} (same-direction break as TD-1)">'
            f'{"H&rarr;H" if r1_tag == "H2H" else "L&rarr;L"}</span>'
            if r1_tag
            else '<span style="color:#787b86;">-</span>'
        )
        to_20d_str = str(r.get("TO_20D_Cr") or "").strip() or "-"
        rvol_str = str(r.get("RVol") or "").strip() or "-"
        ema9_str = str(r.get("EMA_9") or "").strip() or "-"
        ema20_str = str(r.get("EMA_20") or "").strip() or "-"
        vwap20_str = str(r.get("VWAP_20") or "").strip() or "-"
        vs_vwap_str = str(r.get("vs_VWAP_20") or "").strip() or "-"
        vs_vwap_color = "#26a69a" if vs_vwap_str == "ABOVE" else ("#ef5350" if vs_vwap_str == "BELOW" else "#787b86")
        sl_px = float(r["SL_Price"])
        tgt_px = float(r["Target_Price"])
        exit_px_num = float(r["Exit_Price"]) if r.get("Exit_Price") not in (None, "") else 0.0
        sl_dist = abs(entry_px - sl_px)
        sl_pct_val = (sl_dist / entry_px) if entry_px > 0 else 0.0
        rr_val = (abs(tgt_px - entry_px) / sl_dist) if sl_dist > 0 else 0.0
        rev_hm = str(r["Rev_Time"])[11:16]
        table_rows.append(
            f'<tr data-sym="{html.escape(sym)}" data-date="{html.escape(str(r["Date"]))}" '
            f'data-out="{out}" data-sc="{sc}" data-dir="{direction}" '
            f'data-amb="{is_amb}" data-r1="{is_r1}" data-r1tag="{r1_tag}" '
            f'data-entrypx="{entry_px:.4f}" data-exitpx="{exit_px_num:.4f}" data-pnlpts="{pnl_pts:.6f}" '
            f'data-slpct="{sl_pct_val:.6f}" data-rr="{rr_val:.4f}" '
            f'data-rvol="{rvol_str if rvol_str != "-" else "0"}" '
            f'data-to20="{to_20d_str if to_20d_str != "-" else "0"}" '
            f'data-revtime="{html.escape(rev_hm)}" '
            f'data-pnl="{pnl_pct:.6f}" data-inep="{in_ep}" data-outep="{out_ep}">'
            f'<td><a href="{href}" target="_blank">{html.escape(sym)} &rarr;</a></td>'
            f'<td>{html.escape(str(r["Date"]))}</td>'
            f'<td>{html.escape(sc.replace("scenario_", "S"))}</td>'
            f'<td style="color:{"#ef5350" if direction=="SHORT" else "#26a69a"};font-weight:600;">{direction}</td>'
            f'<td>{r["HTF_Level"]}</td>'
            f'<td>{html.escape(str(r["Rev_Time"])[11:])}</td>'
            f'<td>{r["Entry_Price"]}</td>'
            f'<td>{r["SL_Price"]}</td>'
            f'<td>{r["Target_Price"]}</td>'
            f'<td>{r["Entry_Time"] or "-"}</td>'
            f'<td>{r["Exit_Time"] or "-"}</td>'
            f'<td>{r["Exit_Price"] or "-"}</td>'
            f'<td style="color:{out_color};font-weight:700;">{out}</td>'
            f'<td style="text-align:center;">{amb_cell}</td>'
            f'<td style="text-align:center;">{r1_cell}</td>'
            f'<td class="cell-qty">{init_qty}</td>'
            f'<td style="color:{out_color};">{pnl_pct:+.2f}%</td>'
            f'<td class="cell-pnlrs" style="color:{out_color};font-weight:600;">{init_pnl_rs:+,.0f}</td>'
            f'<td>{html.escape(to_20d_str)}</td>'
            f'<td>{html.escape(rvol_str)}</td>'
            f'<td>{html.escape(ema9_str)}</td>'
            f'<td>{html.escape(ema20_str)}</td>'
            f'<td>{html.escape(vwap20_str)}</td>'
            f'<td style="color:{vs_vwap_color};font-weight:600;">{html.escape(vs_vwap_str)}</td>'
            f"</tr>"
        )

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
  .kpis {{ display:flex; gap:12px; flex-wrap:wrap; margin-bottom:16px; }}
  .kpi {{ background:#1e222d; border:1px solid #2a2e39; border-radius:6px; padding:10px 14px; min-width:120px; }}
  .kpi-lbl {{ font-size:11px; color:#787b86; text-transform:uppercase; }}
  .kpi-val {{ font-size:18px; font-weight:700; color:#fff; margin-top:2px; font-variant-numeric:tabular-nums; }}
  .kpi-sub {{ font-size:11px; color:#787b86; margin-top:3px; font-variant-numeric:tabular-nums; min-height:14px; }}
  .controls {{ display:flex; gap:10px; align-items:center; margin-bottom:14px; flex-wrap:wrap; }}
  .toggle-pill {{ display:flex; align-items:center; gap:6px; background:#1e222d; border:1px solid #2a2e39; padding:6px 10px; border-radius:6px; font-size:13px; cursor:pointer; user-select:none; }}
  .toggle-pill.r1-active {{ border-color:#7e57c2; background:#231e33; }}
  input, select {{ background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; padding:7px 10px; border-radius:6px; font-size:13px; }}
  .reset-btn {{ background:#262b38; color:#d1d4dc; border:1px solid #363a45; padding:7px 12px; border-radius:6px; font-size:13px; cursor:pointer; }}
  .reset-btn:hover {{ background:#323848; color:#fff; }}
  .download-btn {{ background:#1b4d3e; color:#e0f2f1; border:1px solid #26a69a; padding:7px 12px; border-radius:6px; font-size:13px; font-weight:600; cursor:pointer; }}
  .download-btn:hover {{ background:#22634f; color:#fff; }}
  .table-wrap {{ max-height:62vh; overflow:auto; border:1px solid #2a2e39; border-radius:8px; background:#1e222d; margin-bottom:20px; }}
  .daily-wrap {{ max-height:36vh; }}
  .r1-wrap {{ max-height:none; }}
  table {{ width:100%; border-collapse:separate; border-spacing:0; background:#1e222d; font-size:12.5px; font-variant-numeric:tabular-nums; }}
  th, td {{ padding:7px 9px; border-bottom:1px solid #2a2e39; text-align:right; }}
  th:first-child, td:first-child {{ text-align:left; font-weight:600; }}
  thead {{ position:sticky; top:0; z-index:3; }}
  thead th {{ background:#181c27; color:#787b86; font-size:11px; text-transform:uppercase; white-space:nowrap; border-bottom:1px solid #363a45; }}
  thead tr.filter-row th {{ background:#131722; padding:4px 5px; border-bottom:1px solid #363a45; }}
  .cf-btn {{ width:100%; min-width:54px; padding:3px 6px; font-size:11px; border-radius:4px; background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; cursor:pointer; text-align:left; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; display:flex; justify-content:space-between; align-items:center; gap:4px; }}
  .cf-btn:hover {{ border-color:#4ea1ff; }}
  .cf-btn.active-filter {{ border-color:#4ea1ff; background:#1a2639; color:#fff; font-weight:600; }}
  .cf-menu {{ position:fixed; z-index:9999; width:230px; max-height:320px; background:#1e222d; border:1px solid #363a45; border-radius:8px; box-shadow:0 8px 24px rgba(0,0,0,0.55); display:none; flex-direction:column; padding:8px; gap:6px; }}
  .cf-menu input[type="text"] {{ width:100%; box-sizing:border-box; padding:5px 8px; font-size:12px; background:#131722; border:1px solid #2a2e39; border-radius:4px; color:#fff; }}
  .cf-actions {{ display:flex; justify-content:space-between; gap:6px; font-size:11px; }}
  .cf-actions button {{ flex:1; background:#262b38; color:#d1d4dc; border:1px solid #363a45; border-radius:4px; padding:3px 6px; cursor:pointer; font-size:11px; }}
  .cf-actions button:hover {{ background:#323848; color:#fff; }}
  .cf-list {{ overflow-y:auto; max-height:210px; display:flex; flex-direction:column; gap:2px; border-top:1px solid #2a2e39; padding-top:4px; }}
  .cf-item {{ display:flex; align-items:center; gap:6px; padding:3px 4px; border-radius:4px; font-size:12px; cursor:pointer; user-select:none; color:#d1d4dc; }}
  .cf-item:hover {{ background:#262b38; }}
  .cf-item input {{ margin:0; cursor:pointer; }}
  .cf-footer {{ display:flex; justify-content:flex-end; gap:6px; border-top:1px solid #2a2e39; padding-top:6px; }}
  .cf-footer button {{ background:#262b38; color:#d1d4dc; border:1px solid #363a45; border-radius:4px; padding:4px 10px; cursor:pointer; font-size:12px; }}
  .cf-footer button:hover {{ background:#323848; color:#fff; }}
  .cf-footer button.cf-apply {{ background:#2962ff; border-color:#4ea1ff; color:#fff; font-weight:600; }}
  .cf-footer button.cf-apply:hover {{ background:#1e53e5; }}
  .h2-row {{ display:flex; align-items:center; justify-content:space-between; margin:18px 0 10px 0; }}
  .h2-row h2 {{ margin:0; }}
  .cols-btn {{ background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; border-radius:5px; padding:3px 9px; font-size:11.5px; cursor:pointer; }}
  .cols-btn:hover {{ border-color:#4ea1ff; color:#fff; }}
  .cols-btn.has-hidden {{ border-color:#ff9800; color:#ff9800; }}
  tr:hover td {{ background:#262b38; }}
  a {{ color:#4ea1ff; text-decoration:none; }}
  a:hover {{ text-decoration:underline; }}
</style>
</head>
<body>
  <h1>{html.escape(title)}</h1>
  <div class="sub">Entry offset: {entry_pct*100:.2f}% · SL offset: {sl_pct*100:.2f}% · Click any Symbol to open its chart directly on that trade day with Entry / SL / Target lines</div>
  <div class="kpis">
    <div class="kpi"><div class="kpi-lbl">Total Setups</div><div class="kpi-val" id="kpiTotal">{len(rows)}</div><div class="kpi-sub" id="kpiTotalSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Filled Trades</div><div class="kpi-val" id="kpiFilled">{filled}</div><div class="kpi-sub" id="kpiFilledSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Win : Loss</div><div class="kpi-val" id="kpiWL">{wins} : {losses}</div><div class="kpi-sub" id="kpiWLSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">EOD / Unfilled</div><div class="kpi-val" id="kpiEodUnf">{eods} / {unfilled}</div><div class="kpi-sub" id="kpiEodSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Win Rate (Filled)</div><div class="kpi-val" id="kpiWR">{win_rate:.1f}%</div><div class="kpi-sub" id="kpiWRSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Profit Factor</div><div class="kpi-val" id="kpiPF">{overall_pf:.2f}</div><div class="kpi-sub" id="kpiPFSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Peak Concurrent</div><div class="kpi-val" id="kpiPeak">{peak_concurrent}</div><div class="kpi-sub" id="kpiPeakSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Sum PnL %</div><div class="kpi-val" id="kpiPnl" style="color:{"#26a69a" if total_pnl_pct>=0 else "#ef5350"};">{total_pnl_pct:+.2f}%</div><div class="kpi-sub" id="kpiPnlSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Sum PnL (&#8377;)</div><div class="kpi-val" id="kpiPnlRs">&#8377;0</div><div class="kpi-sub" id="kpiPnlRsSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Zerodha Friction</div><div class="kpi-val" id="kpiFricRs" style="color:#f5c542;">&#8377;0</div><div class="kpi-sub" id="kpiFricSub">MIS + STT + Taxes</div></div>
    <div class="kpi"><div class="kpi-lbl">Net Post-Tax (&#8377;)</div><div class="kpi-val" id="kpiPostTaxRs">&#8377;0</div><div class="kpi-sub" id="kpiPostTaxSub"></div></div>
  </div>

  <div class="h2-row">
    <h2>Proposal Experiments: Noise Filters &amp; 1-Slot Non-Overlapping Execution</h2>
    <button type="button" class="cols-btn" data-table="expTable">Columns &#9662;</button>
  </div>
  <div class="table-wrap r1-wrap">
    <table id="expTable">
      <thead>
        <tr>
          <th>Experiment</th>
          <th>Trades (/day)</th>
          <th>W : L : EOD</th>
          <th>Win Rate</th>
          <th>AMB</th>
          <th>Net PnL (&#8377;)</th>
          <th>Friction (&#8377;)</th>
          <th>Post-Tax (&#8377;)</th>
          <th>Avg / Trade</th>
          <th>PF</th>
          <th>Max DD (&#8377; | % of Cap)</th>
          <th>Jan</th>
          <th>Feb</th>
          <th>Mar</th>
          <th>Action</th>
        </tr>
      </thead>
      <tbody id="expTbody"></tbody>
    </table>
  </div>
  <div id="expDescBox" style="background:#181c27;border:1px solid #2a2e39;border-left:4px solid #2962ff;border-radius:6px;padding:10px 14px;margin-bottom:16px;font-size:13px;line-height:1.45;"></div>

  <div class="h2-row">
    <h2>Rule 1 Net Effect: Avoid High&rarr;High / Low&rarr;Low (<span id="r1ScopeLabel">All Trades</span>)</h2>
    <button type="button" class="cols-btn" data-table="r1OverallTable">Columns &#9662;</button>
  </div>
  <div class="table-wrap r1-wrap">
    <table id="r1OverallTable">
      <thead>
        <tr>
          <th>Breakdown</th>
          <th>Baseline Setups (Filled)</th>
          <th>Baseline W : L</th>
          <th>Baseline PnL</th>
          <th>Eliminated (W : L | EOD | Unf)</th>
          <th>Eliminated PnL</th>
          <th>After Rule 1 (W : L)</th>
          <th>Win Rate (Before &rarr; After)</th>
          <th>PF (Before &rarr; After)</th>
          <th>After Rule 1 PnL</th>
          <th>Net PnL Impact</th>
        </tr>
      </thead>
      <tbody id="r1OverallTbody"></tbody>
    </table>
  </div>

  <div class="h2-row">
    <h2>Trade Ledger</h2>
    <button type="button" class="cols-btn" data-table="ledgerTable">Columns &#9662;</button>
  </div>
  <div class="controls">
    <input id="search" type="text" placeholder="Filter symbol (e.g. 360ONE, ABB)..." />
    <label class="toggle-pill">
      <input id="ambToggle" type="checkbox" checked />
      <span>Show Ambiguity Trades (<span id="ambCount">0</span>)</span>
    </label>
    <label class="toggle-pill" id="r1Pill">
      <input id="r1Toggle" type="checkbox" />
      <span>Avoid High&rarr;High / Low&rarr;Low (Rule 1: <span id="r1Count">0</span>)</span>
    </label>
    <label class="toggle-pill" id="minPxPill">
      <input id="minPxToggle" type="checkbox" {"checked" if default_min_price > 0 else ""} />
      <span>Min Price &ge; &#8377;</span>
      <input id="minPxInput" type="number" value="{default_min_price:.0f}" min="0" step="10" style="width:62px;padding:2px 5px;font-size:12px;" />
      <span>(<span id="minPxCount">0</span>)</span>
    </label>
    <label class="toggle-pill">
      <span>Cap &#8377;</span>
      <input id="capInput" type="number" value="{default_capital:.0f}" min="1000" step="10000" style="width:80px;padding:2px 5px;font-size:12px;" />
      <span>&times; Lev</span>
      <input id="levInput" type="number" value="{default_leverage:.2f}" min="1" max="20" step="0.5" style="width:52px;padding:2px 5px;font-size:12px;" />
      <span>= <b id="bpLabel">&#8377;{default_capital*default_leverage:,.0f}</b></span>
    </label>
    <label class="toggle-pill">
      <span>Max Slots:</span>
      <select id="slotsSelect" style="padding:2px 6px;font-size:12px;">
        <option value="0" {"selected" if default_max_slots==0 else ""}>All (Unconstrained)</option>
        <option value="1" {"selected" if default_max_slots==1 else ""}>1 Slot</option>
        <option value="3" {"selected" if default_max_slots==3 else ""}>3 Slots</option>
        <option value="5" {"selected" if default_max_slots==5 else ""}>5 Slots</option>
        <option value="10" {"selected" if default_max_slots==10 else ""}>10 Slots</option>
        <option value="20" {"selected" if default_max_slots==20 else ""}>20 Slots</option>
      </select>
    </label>
    <button type="button" class="reset-btn" id="resetFiltersBtn">Reset Column Filters</button>
    <button type="button" class="download-btn" id="downloadCsvBtn">Download CSV</button>
    <span id="shownCount" style="color:#787b86;font-size:13px;">Showing {len(rows)} rows</span>
  </div>
  <div class="table-wrap">
    <table id="ledgerTable">
      <thead>
        <tr>
          <th>Symbol (Chart)</th><th>Date</th><th>Sc</th><th>Dir</th>
          <th>HTF</th><th>Rev</th><th>Entry</th><th>SL</th><th>Target</th>
          <th>In</th><th>Out</th><th>Exit Px</th><th>Outcome</th><th>Ambiguity</th><th>Rule 1</th><th>Qty</th><th>PnL %</th><th>PnL (&#8377;)</th><th>20D TO (Cr)</th><th>RVol</th><th>EMA 9</th><th>EMA 20</th><th>VWAP 20</th><th>vs VWAP 20</th>
        </tr>
        <tr class="filter-row">
          <th><button type="button" class="cf-btn" data-col="0" data-type="str">All</button></th>
          <th><button type="button" class="cf-btn" data-col="1" data-type="str">All</button></th>
          <th><button type="button" class="cf-btn" data-col="2" data-type="str">All</button></th>
          <th><button type="button" class="cf-btn" data-col="3" data-type="str">All</button></th>
          <th><button type="button" class="cf-btn" data-col="4" data-type="num">All</button></th>
          <th><button type="button" class="cf-btn" data-col="5" data-type="str">All</button></th>
          <th><button type="button" class="cf-btn" data-col="6" data-type="num">All</button></th>
          <th><button type="button" class="cf-btn" data-col="7" data-type="num">All</button></th>
          <th><button type="button" class="cf-btn" data-col="8" data-type="num">All</button></th>
          <th><button type="button" class="cf-btn" data-col="9" data-type="str">All</button></th>
          <th><button type="button" class="cf-btn" data-col="10" data-type="str">All</button></th>
          <th><button type="button" class="cf-btn" data-col="11" data-type="num">All</button></th>
          <th><button type="button" class="cf-btn" data-col="12" data-type="out">All</button></th>
          <th><button type="button" class="cf-btn" data-col="13" data-type="str">All</button></th>
          <th><button type="button" class="cf-btn" data-col="14" data-type="str">All</button></th>
          <th><button type="button" class="cf-btn" data-col="15" data-type="num">All</button></th>
          <th><button type="button" class="cf-btn" data-col="16" data-type="num">All</button></th>
          <th><button type="button" class="cf-btn" data-col="17" data-type="num">All</button></th>
          <th><button type="button" class="cf-btn" data-col="18" data-type="num">All</button></th>
          <th><button type="button" class="cf-btn" data-col="19" data-type="num">All</button></th>
          <th><button type="button" class="cf-btn" data-col="20" data-type="num">All</button></th>
          <th><button type="button" class="cf-btn" data-col="21" data-type="num">All</button></th>
          <th><button type="button" class="cf-btn" data-col="22" data-type="num">All</button></th>
          <th><button type="button" class="cf-btn" data-col="23" data-type="str">All</button></th>
        </tr>
      </thead>
      <tbody id="tbody">
        {"".join(table_rows)}
      </tbody>
    </table>
  </div>

  <div class="h2-row">
    <h2>Rule 1 Breakdown by Direction, Scenario &amp; Month</h2>
    <button type="button" class="cols-btn" data-table="r1SplitsTable">Columns &#9662;</button>
  </div>
  <div class="table-wrap r1-wrap">
    <table id="r1SplitsTable">
      <thead>
        <tr>
          <th>Breakdown</th>
          <th>Baseline Setups (Filled)</th>
          <th>Baseline W : L</th>
          <th>Baseline PnL</th>
          <th>Eliminated (W : L | EOD | Unf)</th>
          <th>Eliminated PnL</th>
          <th>After Rule 1 (W : L)</th>
          <th>Win Rate (Before &rarr; After)</th>
          <th>PF (Before &rarr; After)</th>
          <th>After Rule 1 PnL</th>
          <th>Net PnL Impact</th>
        </tr>
      </thead>
      <tbody id="r1SplitsTbody"></tbody>
    </table>
  </div>

  <div class="h2-row">
    <h2>Daily Breakdown (<span id="dailyDayCount">{len(daily_stats)}</span> Trading Days)</h2>
    <button type="button" class="cols-btn" data-table="dailyTable">Columns &#9662;</button>
  </div>
  <div class="table-wrap daily-wrap">
    <table id="dailyTable">
      <thead>
        <tr>
          <th>Date</th><th>Trades (Filled)</th><th>Win : Loss</th><th>EOD</th><th>Unfilled</th>
          <th>Win Rate</th><th>Profit Factor</th><th>Overlapping Trades</th><th>Max Concurrent</th><th>Day PnL %</th><th>Day PnL (&#8377;)</th>
        </tr>
      </thead>
      <tbody id="dailyTbody">
        {"".join(daily_table_rows)}
      </tbody>
    </table>
  </div>

  <div id="colFilterMenu" class="cf-menu">
    <div id="cfStrSection" style="display:flex;flex-direction:column;gap:6px;">
      <input id="cfSearch" type="text" placeholder="Search values..." />
      <div class="cf-actions">
        <button type="button" id="cfSelectAll">Select All</button>
        <button type="button" id="cfClearAll">Clear</button>
      </div>
      <div id="cfList" class="cf-list"></div>
    </div>
    <div id="cfNumSection" style="display:none;flex-direction:column;gap:6px;">
      <select id="cfNumOp" style="width:100%;padding:5px 8px;font-size:12px;">
        <option value="all">All (No filter)</option>
        <option value="eq">Equals (=)</option>
        <option value="neq">Does not equal (!=)</option>
        <option value="gt">Greater than (&gt;)</option>
        <option value="gte">Greater than or equal (&gt;=)</option>
        <option value="lt">Less than (&lt;)</option>
        <option value="lte">Less than or equal (&lt;=)</option>
        <option value="between">Between</option>
        <option value="not_between">Not between</option>
        <option value="blank">Is blank (-)</option>
        <option value="not_blank">Is not blank</option>
      </select>
      <input id="cfNumVal1" type="number" step="any" placeholder="Value..." style="width:100%;box-sizing:border-box;padding:5px 8px;font-size:12px;" />
      <input id="cfNumVal2" type="number" step="any" placeholder="Max value..." style="display:none;width:100%;box-sizing:border-box;padding:5px 8px;font-size:12px;" />
      <div id="cfNumJoinWrap" style="display:none;gap:12px;align-items:center;font-size:11px;color:#d1d4dc;padding:2px 0;">
        <label style="display:flex;align-items:center;gap:4px;cursor:pointer;"><input type="radio" name="cfNumJoin" value="and" checked /> AND</label>
        <label style="display:flex;align-items:center;gap:4px;cursor:pointer;"><input type="radio" name="cfNumJoin" value="or" /> OR</label>
      </div>
      <select id="cfNumOp2" style="display:none;width:100%;padding:5px 8px;font-size:12px;">
        <option value="none">(Optional 2nd condition)</option>
        <option value="eq">Equals (=)</option>
        <option value="neq">Does not equal (!=)</option>
        <option value="gt">Greater than (&gt;)</option>
        <option value="gte">Greater than or equal (&gt;=)</option>
        <option value="lt">Less than (&lt;)</option>
        <option value="lte">Less than or equal (&lt;=)</option>
        <option value="between">Between</option>
        <option value="not_between">Not between</option>
        <option value="blank">Is blank (-)</option>
        <option value="not_blank">Is not blank</option>
      </select>
      <input id="cfNumVal2_1" type="number" step="any" placeholder="2nd value..." style="display:none;width:100%;box-sizing:border-box;padding:5px 8px;font-size:12px;" />
      <input id="cfNumVal2_2" type="number" step="any" placeholder="2nd max value..." style="display:none;width:100%;box-sizing:border-box;padding:5px 8px;font-size:12px;" />
      <button type="button" id="cfNumClearBtn" style="background:#262b38;color:#d1d4dc;border:1px solid #363a45;border-radius:4px;padding:4px 8px;cursor:pointer;font-size:11px;">Clear Condition</button>
    </div>
    <div class="cf-footer">
      <button type="button" id="cfCancelBtn">Cancel</button>
      <button type="button" id="cfApplyBtn" class="cf-apply">Apply</button>
    </div>
  </div>
  <div id="colVisMenu" class="cf-menu">
    <div class="cf-actions">
      <button type="button" id="cvShowAll">Show All</button>
      <button type="button" id="cvReset">Reset</button>
    </div>
    <div id="cvList" class="cf-list"></div>
  </div>
  <style id="colVisStyles"></style>
<script>
const search = document.getElementById("search");
const ambToggle = document.getElementById("ambToggle");
const ambCountEl = document.getElementById("ambCount");
const r1Toggle = document.getElementById("r1Toggle");
const r1CountEl = document.getElementById("r1Count");
const r1Pill = document.getElementById("r1Pill");
const minPxToggle = document.getElementById("minPxToggle");
const minPxInput = document.getElementById("minPxInput");
const minPxCountEl = document.getElementById("minPxCount");
const minPxPill = document.getElementById("minPxPill");
const capInput = document.getElementById("capInput");
const levInput = document.getElementById("levInput");
const bpLabel = document.getElementById("bpLabel");
const slotsSelect = document.getElementById("slotsSelect");
const resetFiltersBtn = document.getElementById("resetFiltersBtn");
const downloadCsvBtn = document.getElementById("downloadCsvBtn");
const colFilterBtns = Array.from(document.querySelectorAll(".cf-btn"));
const colFilterMenu = document.getElementById("colFilterMenu");
const cfSearch = document.getElementById("cfSearch");
const cfStrSection = document.getElementById("cfStrSection");
const cfNumSection = document.getElementById("cfNumSection");
const cfNumOp = document.getElementById("cfNumOp");
const cfNumVal1 = document.getElementById("cfNumVal1");
const cfNumVal2 = document.getElementById("cfNumVal2");
const cfNumJoinWrap = document.getElementById("cfNumJoinWrap");
const cfNumOp2 = document.getElementById("cfNumOp2");
const cfNumVal2_1 = document.getElementById("cfNumVal2_1");
const cfNumVal2_2 = document.getElementById("cfNumVal2_2");
const cfNumClearBtn = document.getElementById("cfNumClearBtn");
const cfSelectAll = document.getElementById("cfSelectAll");
const cfClearAll = document.getElementById("cfClearAll");
const cfList = document.getElementById("cfList");
const cfApplyBtn = document.getElementById("cfApplyBtn");
const cfCancelBtn = document.getElementById("cfCancelBtn");
const expTbody = document.getElementById("expTbody");
const expDescBox = document.getElementById("expDescBox");
const r1OverallTbody = document.getElementById("r1OverallTbody");
let activeExpId = "baseline";
const r1SplitsTbody = document.getElementById("r1SplitsTbody");
const r1ScopeLabel = document.getElementById("r1ScopeLabel");
const tbody = document.getElementById("tbody");
const dailyTbody = document.getElementById("dailyTbody");
const shownCount = document.getElementById("shownCount");

const allRows = Array.from(tbody.rows);
ambCountEl.textContent = String(allRows.filter((tr) => tr.dataset.amb === "1").length);
r1CountEl.textContent = String(allRows.filter((tr) => tr.dataset.r1 === "1").length);

const colDistinctVals = new Map();
const colSelectedSets = new Map(); // colIdx -> Set<string> | null (for str/out columns)
const colNumRules = new Map(); // colIdx -> numeric filter rule or null
let openFilterCol = null;
let openFilterType = null;
let draftSelectedSet = null; // pending Set<string> | null while popover is open

function getCellFilterVal(tr, colIdx, colType) {{
  if (colIdx === 0) return tr.dataset.sym;
  if (colType === "out") return tr.dataset.out;
  return tr.cells[colIdx].textContent.trim();
}}

function getCellNumericVal(tr, colIdx) {{
  if (colIdx === 15) return parseFloat(tr.dataset.qty || "0");
  if (colIdx === 16) return parseFloat(tr.dataset.pnl || "0");
  if (colIdx === 17) return parseFloat(tr.dataset.pnlrs || "0");
  const raw = tr.cells[colIdx].textContent.trim().replace(/[%,₹\u20b9]/g, "");
  return parseFloat(raw);
}}

function evalSingleNumCond(val, op, v1, v2) {{
  if (op === "all" || op === "none") return true;
  if (op === "blank") return isNaN(val);
  if (op === "not_blank") return !isNaN(val);
  if (isNaN(val)) return false;
  if (isNaN(v1)) return true;
  if (op === "gte") return val >= v1;
  if (op === "gt") return val > v1;
  if (op === "lte") return val <= v1;
  if (op === "lt") return val < v1;
  if (op === "eq") return Math.abs(val - v1) < 1e-9;
  if (op === "neq") return Math.abs(val - v1) >= 1e-9;
  if (op === "between" || op === "not_between") {{
    const lo = isNaN(v2) ? v1 : Math.min(v1, v2);
    const hi = isNaN(v2) ? v1 : Math.max(v1, v2);
    const inside = val >= lo && val <= hi;
    return op === "between" ? inside : !inside;
  }}
  return true;
}}

function isNumCondActive(op, v1) {{
  if (!op || op === "all" || op === "none") return false;
  if (op === "blank" || op === "not_blank") return true;
  return !isNaN(v1);
}}

function matchesNumRule(val, rule) {{
  if (!rule || !isNumCondActive(rule.op1, rule.v1)) return true;
  const r1 = evalSingleNumCond(val, rule.op1, rule.v1, rule.v2);
  if (!isNumCondActive(rule.op2, rule.v2_1)) return r1;
  const r2 = evalSingleNumCond(val, rule.op2, rule.v2_1, rule.v2_2);
  return rule.join === "or" ? (r1 || r2) : (r1 && r2);
}}

function fmtSingleCond(op, v1, v2) {{
  const sym = {{ gte: ">=", gt: ">", lte: "<=", lt: "<", eq: "=", neq: "!=" }};
  if (op === "blank") return "blank";
  if (op === "not_blank") return "!blank";
  if (op === "between") return `${{v1}}..${{isNaN(v2) ? "" : v2}}`;
  if (op === "not_between") return `!(${{v1}}..${{isNaN(v2) ? "" : v2}})`;
  return `${{sym[op] || ""}} ${{v1}}`;
}}

function formatNumRuleLabel(rule) {{
  const s1 = fmtSingleCond(rule.op1, rule.v1, rule.v2);
  if (!isNumCondActive(rule.op2, rule.v2_1)) return s1;
  const s2 = fmtSingleCond(rule.op2, rule.v2_1, rule.v2_2);
  return `${{s1}} ${{rule.join.toUpperCase()}} ${{s2}}`;
}}

function formatINR(v) {{
  const sign = v >= 0 ? "+" : "-";
  return `${{sign}}&#8377;${{Math.round(Math.abs(v)).toLocaleString("en-IN")}}`;
}}

function calcOrderFrictionJS(price, qty, side) {{
  const to = price * qty;
  const brok = Math.min(20.0, 0.0003 * to);
  const exch = 0.0000297 * to;
  const sebi = 0.000001 * to;
  const gst = 0.18 * (brok + exch + sebi);
  const stamp = side === "BUY" ? 0.00003 * to : 0.0;
  const stt = side === "SELL" ? 0.00025 * to : 0.0;
  return brok + exch + sebi + gst + stamp + stt;
}}

function calcTradeFrictionJS(entryPx, exitPx, qty, dir) {{
  if (qty <= 0 || entryPx <= 0 || exitPx <= 0) return 0.0;
  if (dir === "LONG") {{
    return calcOrderFrictionJS(entryPx, qty, "BUY") + calcOrderFrictionJS(exitPx, qty, "SELL");
  }}
  return calcOrderFrictionJS(entryPx, qty, "SELL") + calcOrderFrictionJS(exitPx, qty, "BUY");
}}

function getNotionalPerTrade() {{
  const cap = Math.max(1000, parseFloat(capInput.value) || 100000);
  const lev = Math.max(1, parseFloat(levInput.value) || 4.5);
  const slots = parseInt(slotsSelect.value, 10) || 0;
  const bp = cap * lev;
  bpLabel.innerHTML = `&#8377;${{Math.round(bp).toLocaleString("en-IN")}}`;
  return slots > 0 ? bp / slots : bp;
}}

function recomputeQuantities() {{
  const notional = getNotionalPerTrade();
  for (const tr of allRows) {{
    const entryPx = parseFloat(tr.dataset.entrypx || "0");
    const pnlPts = parseFloat(tr.dataset.pnlpts || "0");
    const out = tr.dataset.out;
    const qty = entryPx > 0 ? Math.floor(notional / entryPx) : 0;
    const pnlRs = out !== "UNFILLED" ? qty * pnlPts : 0;
    tr.dataset.qty = String(qty);
    tr.dataset.pnlrs = pnlRs.toFixed(2);
    tr.querySelector(".cell-qty").textContent = String(qty);
    const rsCell = tr.querySelector(".cell-pnlrs");
    rsCell.innerHTML = out === "UNFILLED" ? "0" : `${{pnlRs >= 0 ? "+" : "-"}}&#8377;${{Math.round(Math.abs(pnlRs)).toLocaleString("en-IN")}}`;
  }}
}}

function updateFilterBtnLabels() {{
  for (const btn of colFilterBtns) {{
    const colIdx = parseInt(btn.dataset.col, 10);
    const colType = btn.dataset.type;
    if (colType === "num") {{
      const rule = colNumRules.get(colIdx);
      if (!rule || !isNumCondActive(rule.op1, rule.v1)) {{
        btn.textContent = "All";
        btn.classList.remove("active-filter");
      }} else {{
        btn.textContent = formatNumRuleLabel(rule);
        btn.classList.add("active-filter");
      }}
    }} else {{
      const vals = colDistinctVals.get(colIdx) || [];
      const selSet = colSelectedSets.get(colIdx);
      if (!selSet) {{
        btn.textContent = `All (${{vals.length}})`;
        btn.classList.remove("active-filter");
      }} else {{
        btn.textContent = `${{selSet.size}} / ${{vals.length}}`;
        btn.classList.add("active-filter");
      }}
    }}
  }}
}}

function populateColFilters() {{
  for (const btn of colFilterBtns) {{
    const colIdx = parseInt(btn.dataset.col, 10);
    const colType = btn.dataset.type;
    if (colType === "num") {{
      if (!colNumRules.has(colIdx)) colNumRules.set(colIdx, null);
      continue;
    }}
    const distinct = new Set();
    for (const tr of allRows) {{
      distinct.add(getCellFilterVal(tr, colIdx, colType));
    }}
    const vals = Array.from(distinct).sort((a, b) => a.localeCompare(b));
    colDistinctVals.set(colIdx, vals);
    if (!colSelectedSets.has(colIdx)) colSelectedSets.set(colIdx, null);
  }}
  updateFilterBtnLabels();
}}

function renderFilterMenuList() {{
  if (openFilterCol === null) return;
  const vals = colDistinctVals.get(openFilterCol) || [];
  const q = cfSearch.value.trim().toLowerCase();
  const frag = document.createDocumentFragment();
  for (const v of vals) {{
    if (q && !v.toLowerCase().includes(q)) continue;
    const lbl = document.createElement("label");
    lbl.className = "cf-item";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = !draftSelectedSet || draftSelectedSet.has(v);
    cb.addEventListener("change", () => {{
      if (!draftSelectedSet) draftSelectedSet = new Set(vals);
      if (cb.checked) draftSelectedSet.add(v);
      else draftSelectedSet.delete(v);
      if (draftSelectedSet.size === vals.length) draftSelectedSet = null;
    }});
    const span = document.createElement("span");
    span.textContent = v;
    lbl.appendChild(cb);
    lbl.appendChild(span);
    frag.appendChild(lbl);
  }}
  cfList.innerHTML = "";
  cfList.appendChild(frag);
}}

function closeColFilterMenu() {{
  colFilterMenu.style.display = "none";
  openFilterCol = null;
  openFilterType = null;
  draftSelectedSet = null;
}}

function openColFilterMenu(btn) {{
  const colIdx = parseInt(btn.dataset.col, 10);
  const colType = btn.dataset.type;
  if (openFilterCol === colIdx && colFilterMenu.style.display === "flex") {{
    closeColFilterMenu();
    return;
  }}
  openFilterCol = colIdx;
  openFilterType = colType;

  if (colType === "num") {{
    cfStrSection.style.display = "none";
    cfNumSection.style.display = "flex";
    const rule = colNumRules.get(colIdx);
    cfNumOp.value = rule ? rule.op1 : "all";
    cfNumVal1.value = (rule && !isNaN(rule.v1)) ? String(rule.v1) : "";
    cfNumVal2.value = (rule && !isNaN(rule.v2)) ? String(rule.v2) : "";
    cfNumOp2.value = (rule && rule.op2) ? rule.op2 : "none";
    cfNumVal2_1.value = (rule && !isNaN(rule.v2_1)) ? String(rule.v2_1) : "";
    cfNumVal2_2.value = (rule && !isNaN(rule.v2_2)) ? String(rule.v2_2) : "";
    const joinVal = (rule && rule.join) ? rule.join : "and";
    document.querySelectorAll('input[name="cfNumJoin"]').forEach((r) => {{ r.checked = (r.value === joinVal); }});
    syncNumInputsUI();
  }} else {{
    cfNumSection.style.display = "none";
    cfStrSection.style.display = "flex";
    const existing = colSelectedSets.get(colIdx);
    draftSelectedSet = existing ? new Set(existing) : null;
    cfSearch.value = "";
    renderFilterMenuList();
  }}

  const rect = btn.getBoundingClientRect();
  colFilterMenu.style.display = "flex";
  const menuW = 230;
  const left = Math.min(Math.max(8, rect.left), window.innerWidth - menuW - 8);
  const top = Math.min(rect.bottom + 4, window.innerHeight - 360);
  colFilterMenu.style.left = `${{left}}px`;
  colFilterMenu.style.top = `${{top}}px`;
  if (colType === "num") cfNumVal1.focus();
  else cfSearch.focus();
}}

function allocateSlots(rowsList, maxSlots, rankKey = "", lockBufSec = 0) {{
  if (!maxSlots || maxSlots <= 0) return rowsList;
  const filled = [];
  for (const tr of rowsList) {{
    if (tr.dataset.out !== "UNFILLED") filled.push(tr);
  }}
  filled.sort((a, b) => {{
    const epDiff = parseInt(a.dataset.inep || "0", 10) - parseInt(b.dataset.inep || "0", 10);
    if (epDiff !== 0) return epDiff;
    if (rankKey === "rr") {{
      const rrDiff = parseFloat(b.dataset.rr || "0") - parseFloat(a.dataset.rr || "0");
      if (rrDiff !== 0) return rrDiff;
    }} else if (rankKey === "rvol") {{
      const rvDiff = parseFloat(b.dataset.rvol || "0") - parseFloat(a.dataset.rvol || "0");
      if (rvDiff !== 0) return rvDiff;
    }}
    return a.dataset.sym.localeCompare(b.dataset.sym);
  }});
  let openExits = [];
  const taken = [];
  for (const tr of filled) {{
    const tIn = parseInt(tr.dataset.inep || "0", 10);
    const tOut = parseInt(tr.dataset.outep || "0", 10);
    const qty = parseInt(tr.dataset.qty || "0", 10);
    openExits = openExits.filter((ex) => (ex + lockBufSec) > tIn);
    if (openExits.length >= maxSlots || qty <= 0) continue;
    openExits.push(tOut);
    taken.push(tr);
  }}
  return taken;
}}

const EXPERIMENTS = [
  {{
    id: "baseline",
    label: "1. Baseline (Unfiltered + Overlapping)",
    slots: 0, rank: "", buf: 0, varName: "none",
    desc: "Takes every valid intraday setup before 15:10 IST with no quality filters and no position limit (multiple trades can be open at the same time)."
  }},
  {{
    id: "ctrl_rvol",
    label: "2a. Control: Unfiltered + 1-Slot (Rank RVol)",
    slots: 1, rank: "rvol", buf: 60, varName: "none",
    desc: "No quality filters — tests taking only 1 trade at a time (waits 1 min after exit before the next entry). If multiple signals fire together, picks the one with the highest Relative Volume (RVol)."
  }},
  {{
    id: "ctrl_rr",
    label: "2b. Control: Unfiltered + 1-Slot (Rank RR)",
    slots: 1, rank: "rr", buf: 60, varName: "none",
    desc: "No quality filters — tests taking only 1 trade at a time (waits 1 min after exit before the next entry). If multiple signals fire together, picks the one with the best Reward-to-Risk ratio (RR)."
  }},
  {{
    id: "exp1_rr",
    label: "3a. Exp 1: Var A (Moderate) + 1-Slot (Rank RR)",
    slots: 1, rank: "rr", buf: 60, varName: "A",
    desc: "Variant A (Moderate): Keeps only S2/S3 setups from 09:25 AM onward with SL >= 0.22%, active volume (RVol >= 1.25x), and liquid stocks (20D Avg Turnover >= ₹40 Cr). Takes 1 trade at a time (1-min cooldown after exit), picking ties by best Reward-to-Risk (RR)."
  }},
  {{
    id: "exp1_rvol",
    label: "3b. Exp 1: Var A (Moderate) + 1-Slot (Rank RVol)",
    slots: 1, rank: "rvol", buf: 60, varName: "A",
    desc: "Variant A (Moderate): Keeps only S2/S3 setups from 09:25 AM onward with SL >= 0.22%, active volume (RVol >= 1.25x), and liquid stocks (20D Avg Turnover >= ₹40 Cr). Takes 1 trade at a time (1-min cooldown after exit), picking ties by highest Relative Volume (RVol)."
  }},
  {{
    id: "exp2_rr",
    label: "4a. Exp 2: Var B (Strict) + 1-Slot (Rank RR)",
    slots: 1, rank: "rr", buf: 60, varName: "B",
    desc: "Variant B (Strict): Keeps only S2/S3 setups from 09:25 AM onward with SL >= 0.25%, strong volume (RVol >= 1.50x), and liquid stocks (20D Avg Turnover >= ₹50 Cr), while avoiding Low-to-Low (L→L) consecutive-day support breaks. Takes 1 trade at a time (1-min cooldown after exit), picking ties by best Reward-to-Risk (RR)."
  }},
  {{
    id: "exp2_rvol",
    label: "4b. Exp 2: Var B (Strict) + 1-Slot (Rank RVol)",
    slots: 1, rank: "rvol", buf: 60, varName: "B",
    desc: "Variant B (Strict): Keeps only S2/S3 setups from 09:25 AM onward with SL >= 0.25%, strong volume (RVol >= 1.50x), and liquid stocks (20D Avg Turnover >= ₹50 Cr), while avoiding Low-to-Low (L→L) consecutive-day support breaks. Takes 1 trade at a time (1-min cooldown after exit), picking ties by highest Relative Volume (RVol)."
  }},
];

function passExpFilter(tr, varName) {{
  if (varName === "none") return true;
  const slPct = parseFloat(tr.dataset.slpct || "0");
  const rvol = parseFloat(tr.dataset.rvol || "0");
  const to20 = parseFloat(tr.dataset.to20 || "0");
  const revTime = tr.dataset.revtime || "";
  const sc = tr.dataset.sc || "";
  if (varName === "A") {{
    return slPct >= 0.0022 && rvol >= 1.25 && to20 >= 40.0 && revTime >= "09:25" && sc !== "scenario_1";
  }}
  if (varName === "B") {{
    return slPct >= 0.0025 && rvol >= 1.50 && to20 >= 50.0 && revTime >= "09:25" && sc !== "scenario_1" && tr.dataset.r1tag !== "L2L";
  }}
  return true;
}}

function calcExpMetrics(rowsList, notional) {{
  const ordered = [...rowsList].sort((a, b) => (parseInt(a.dataset.outep || "0", 10) - parseInt(b.dataset.outep || "0", 10)) || (parseInt(a.dataset.inep || "0", 10) - parseInt(b.dataset.inep || "0", 10)));
  const cap = Math.max(1000, parseFloat(capInput.value) || 100000);
  let eq = cap, peak = cap, maxDdRs = 0;
  let wins = 0, losses = 0, eods = 0, amb = 0, gwRs = 0, glRs = 0, netRs = 0, fricRs = 0;
  const mRs = {{ "2026-01": 0, "2026-02": 0, "2026-03": 0 }};
  for (const tr of ordered) {{
    const out = tr.dataset.out;
    if (out === "UNFILLED") continue;
    const entryPx = parseFloat(tr.dataset.entrypx || "0");
    const exitPx = parseFloat(tr.dataset.exitpx || "0");
    const pnlPts = parseFloat(tr.dataset.pnlpts || "0");
    const qty = entryPx > 0 ? Math.floor(notional / entryPx) : 0;
    const gross = qty * pnlPts;
    const f = calcTradeFrictionJS(entryPx, exitPx, qty, tr.dataset.dir);
    const rs = gross - f;
    if (out === "WIN") wins++;
    else if (out === "LOSS") losses++;
    else if (out === "EOD_EXIT") eods++;
    if (tr.dataset.amb === "1") amb++;
    netRs += gross;
    fricRs += f;
    if (gross > 0) gwRs += gross;
    else if (gross < 0) glRs += -gross;
    const ym = tr.dataset.date.slice(0, 7);
    if (ym in mRs) mRs[ym] += rs;
    eq += rs;
    if (eq > peak) peak = eq;
    const dd = peak - eq;
    if (dd > maxDdRs) maxDdRs = dd;
  }}
  const n = wins + losses + eods;
  const wr = n > 0 ? (wins / n) * 100 : 0;
  const preTaxRs = netRs - fricRs;
  const taxRs = preTaxRs > 0 ? preTaxRs * 0.30 : 0;
  const postTaxRs = preTaxRs - taxRs;
  const avgRs = n > 0 ? netRs / n : 0;
  const pf = glRs > 0 ? (gwRs / glRs).toFixed(2) : (gwRs > 0 ? "INF" : "0.00");
  const ddPct = (maxDdRs / cap) * 100;
  return {{ n, wins, losses, eods, wr, amb, netRs, fricRs, postTaxRs, avgRs, pf, maxDdRs, ddPct, mRs }};
}}

function renderProposalMatrix() {{
  const filledOnly = allRows.filter((tr) => tr.dataset.out !== "UNFILLED");
  const cap = Math.max(1000, parseFloat(capInput.value) || 100000);
  const lev = Math.max(1, parseFloat(levInput.value) || 4.5);
  const bp = cap * lev;
  const htmlRows = [];
  for (const exp of EXPERIMENTS) {{
    const pre = filledOnly.filter((tr) => passExpFilter(tr, exp.varName));
    const notional = exp.slots > 0 ? bp / exp.slots : bp;
    // temporarily compute rs at this experiment's notional
    const preSized = pre.map((tr) => {{
      const entryPx = parseFloat(tr.dataset.entrypx || "0");
      const pnlPts = parseFloat(tr.dataset.pnlpts || "0");
      const qty = entryPx > 0 ? Math.floor(notional / entryPx) : 0;
      const rs = qty * pnlPts;
      return {{ tr, rs, qty }};
    }});
    // run slot allocation with exp.slots, exp.rank, exp.buf
    const takenTrs = exp.slots > 0 ? allocateSlots(pre, exp.slots, exp.rank, exp.buf) : pre;
    const m = calcExpMetrics(takenTrs, notional);
    const isAct = activeExpId === exp.id;
    const rowStyle = isAct ? ' style="background:#1a2639;font-weight:600;"' : "";
    const btnStyle = isAct
      ? 'background:#2962ff;color:#fff;border:1px solid #4ea1ff;'
      : 'background:#262b38;color:#d1d4dc;border:1px solid #363a45;';
    htmlRows.push(
      `<tr${{rowStyle}}>` +
      `<td>${{exp.label}}</td>` +
      `<td>${{m.n}} (${{(m.n / 60).toFixed(2)}})</td>` +
      `<td>${{m.wins}} : ${{m.losses}} : ${{m.eods}}</td>` +
      `<td>${{m.wr.toFixed(1)}}%</td>` +
      `<td>${{m.amb}}</td>` +
      `<td style="color:${{m.netRs >= 0 ? "#26a69a" : "#ef5350"}};font-weight:700;">${{formatINR(m.netRs)}}</td>` +
      `<td style="color:#f5c542;">&#8377;${{Math.round(m.fricRs).toLocaleString("en-IN")}}</td>` +
      `<td style="color:${{m.postTaxRs >= 0 ? "#26a69a" : "#ef5350"}};font-weight:700;">${{formatINR(m.postTaxRs)}}</td>` +
      `<td style="color:${{m.avgRs >= 0 ? "#26a69a" : "#ef5350"}};">${{formatINR(m.avgRs)}}</td>` +
      `<td><b>${{m.pf}}</b></td>` +
      `<td>&#8377;${{Math.round(m.maxDdRs).toLocaleString("en-IN")}} (${{m.ddPct.toFixed(1)}}%)</td>` +
      `<td style="color:${{m.mRs["2026-01"] >= 0 ? "#26a69a" : "#ef5350"}};">${{formatINR(m.mRs["2026-01"])}}</td>` +
      `<td style="color:${{m.mRs["2026-02"] >= 0 ? "#26a69a" : "#ef5350"}};">${{formatINR(m.mRs["2026-02"])}}</td>` +
      `<td style="color:${{m.mRs["2026-03"] >= 0 ? "#26a69a" : "#ef5350"}};">${{formatINR(m.mRs["2026-03"])}}</td>` +
      `<td><button type="button" onclick="selectExperiment('${{exp.id}}')" style="${{btnStyle}}border-radius:4px;padding:3px 9px;cursor:pointer;font-size:11px;">${{isAct ? "Active" : "Visualise"}}</button></td>` +
      `</tr>`
    );
  }}
  expTbody.innerHTML = htmlRows.join("");
}}

window.selectExperiment = function(expId) {{
  activeExpId = expId;
  const exp = EXPERIMENTS.find((e) => e.id === expId) || EXPERIMENTS[0];
  ambToggle.checked = true;
  r1Toggle.checked = false;
  minPxToggle.checked = false;
  slotsSelect.value = String(exp.slots);
  search.value = "";
  for (const btn of colFilterBtns) {{
    const colIdx = parseInt(btn.dataset.col, 10);
    colSelectedSets.set(colIdx, null);
    colNumRules.set(colIdx, null);
  }}
  recomputeQuantities();
  updateFilterBtnLabels();
  applyFilter();
}};

function summarizeSlice(sliceRows) {{
  let wins = 0, losses = 0, eods = 0, unfilled = 0;
  let grossWin = 0, grossLoss = 0, totalPnl = 0, totalPnlRs = 0;
  for (const tr of sliceRows) {{
    const out = tr.dataset.out;
    const pnl = parseFloat(tr.dataset.pnl || "0");
    const pnlRs = parseFloat(tr.dataset.pnlrs || "0");
    if (out === "WIN") wins++;
    else if (out === "LOSS") losses++;
    else if (out === "EOD_EXIT") eods++;
    else if (out === "UNFILLED") unfilled++;
    if (out !== "UNFILLED") {{
      totalPnl += pnl;
      totalPnlRs += pnlRs;
      if (pnl > 0) grossWin += pnl;
      else if (pnl < 0) grossLoss += -pnl;
    }}
  }}
  const filled = wins + losses + eods;
  const wr = filled > 0 ? (wins / filled) * 100 : 0;
  const pf = grossLoss > 0 ? (grossWin / grossLoss).toFixed(2) : (grossWin > 0 ? "INF" : "0.00");
  return {{ setups: sliceRows.length, filled, wins, losses, eods, unfilled, wr, pf, totalPnl, totalPnlRs }};
}}

function fmtPnlBoth(pct, rs) {{
  const color = rs >= 0 ? "#26a69a" : "#ef5350";
  return `<span style="color:${{color}};font-weight:600;">${{pct >= 0 ? "+" : ""}}${{pct.toFixed(2)}}% (${{formatINR(rs)}})</span>`;
}}

function renderR1Summary(scopeRows, includeAmb) {{
  const minPxOn = minPxToggle.checked;
  const minPxVal = parseFloat(minPxInput.value) || 0;
  const tags = [includeAmb ? "All Trades" : "Clean Only"];
  if (minPxOn && minPxVal > 0) tags.push(`Entry &ge; &#8377;${{minPxVal.toFixed(0)}}`);
  r1ScopeLabel.innerHTML = tags.join(" &middot; ");

  const months = Array.from(new Set(scopeRows.map((tr) => tr.dataset.date.slice(0, 7)))).sort();
  const groups = [
    ["Overall", scopeRows],
    ["Direction: LONG (Low→Low)", scopeRows.filter((tr) => tr.dataset.dir === "LONG")],
    ["Direction: SHORT (High→High)", scopeRows.filter((tr) => tr.dataset.dir === "SHORT")],
    ["Scenario: S1", scopeRows.filter((tr) => tr.dataset.sc === "scenario_1")],
    ["Scenario: S2", scopeRows.filter((tr) => tr.dataset.sc === "scenario_2")],
    ["Scenario: S3", scopeRows.filter((tr) => tr.dataset.sc === "scenario_3")],
    ...months.map((m) => [`Month: ${{m}}`, scopeRows.filter((tr) => tr.dataset.date.startsWith(m))]),
  ];

  const overallRows = [];
  const splitRows = [];
  for (const [label, rowsSlice] of groups) {{
    const base = summarizeSlice(rowsSlice);
    const elim = summarizeSlice(rowsSlice.filter((tr) => tr.dataset.r1 === "1"));
    const after = summarizeSlice(rowsSlice.filter((tr) => tr.dataset.r1 === "0"));
    const deltaPct = after.totalPnl - base.totalPnl;
    const deltaRs = after.totalPnlRs - base.totalPnlRs;
    const isOverall = label === "Overall";
    const rowStyle = isOverall ? ' style="background:#181c27;font-weight:600;"' : "";
    const rowHtml =
      `<tr${{rowStyle}}>` +
      `<td>${{label}}</td>` +
      `<td>${{base.setups}} (${{base.filled}})</td>` +
      `<td>${{base.wins}} : ${{base.losses}}</td>` +
      `<td>${{fmtPnlBoth(base.totalPnl, base.totalPnlRs)}}</td>` +
      `<td>${{elim.wins}} : ${{elim.losses}} | ${{elim.eods}} | ${{elim.unfilled}}</td>` +
      `<td>${{fmtPnlBoth(elim.totalPnl, elim.totalPnlRs)}}</td>` +
      `<td>${{after.wins}} : ${{after.losses}}</td>` +
      `<td>${{base.wr.toFixed(1)}}% &rarr; <b>${{after.wr.toFixed(1)}}%</b></td>` +
      `<td>${{base.pf}} &rarr; <b>${{after.pf}}</b></td>` +
      `<td>${{fmtPnlBoth(after.totalPnl, after.totalPnlRs)}}</td>` +
      `<td>${{fmtPnlBoth(deltaPct, deltaRs)}}</td>` +
      `</tr>`;
    if (isOverall) overallRows.push(rowHtml);
    else splitRows.push(rowHtml);
  }}
  r1OverallTbody.innerHTML = overallRows.join("");
  r1SplitsTbody.innerHTML = splitRows.join("");
}}

function recalcStats(activeRows) {{
  let wins = 0, losses = 0, eods = 0, unfilled = 0;
  let grossWin = 0, grossLoss = 0, totalPnl = 0, totalPnlRs = 0, totalFricRs = 0;
  const byDay = new Map();

  for (const tr of activeRows) {{
    const d = tr.dataset.date;
    const out = tr.dataset.out;
    const pnl = parseFloat(tr.dataset.pnl || "0");
    const pnlRs = parseFloat(tr.dataset.pnlrs || "0");
    if (!byDay.has(d)) byDay.set(d, []);
    byDay.get(d).push(tr);

    if (out === "WIN") wins++;
    else if (out === "LOSS") losses++;
    else if (out === "EOD_EXIT") eods++;
    else if (out === "UNFILLED") unfilled++;

    if (out !== "UNFILLED") {{
      totalPnl += pnl;
      totalPnlRs += pnlRs;
      totalFricRs += calcTradeFrictionJS(
        parseFloat(tr.dataset.entrypx || "0"),
        parseFloat(tr.dataset.exitpx || "0"),
        parseInt(tr.dataset.qty || "0", 10),
        tr.dataset.dir
      );
      if (pnl > 0) grossWin += pnl;
      else if (pnl < 0) grossLoss += -pnl;
    }}
  }}

  const filled = wins + losses + eods;
  const wr = filled > 0 ? (wins / filled) * 100 : 0;
  const pf = grossLoss > 0 ? (grossWin / grossLoss).toFixed(2) : (grossWin > 0 ? "INF" : "0.00");

  let peakConcurrent = 0;
  const dailyHtml = [];
  const sortedDates = Array.from(byDay.keys()).sort();
  for (const d of sortedDates) {{
    const dRows = byDay.get(d);
    let dw = 0, dl = 0, de = 0, du = 0, dgw = 0, dgl = 0, dpnl = 0, dpnlRs = 0;
    const intervals = [];
    const events = [];
    for (const tr of dRows) {{
      const out = tr.dataset.out;
      const pnl = parseFloat(tr.dataset.pnl || "0");
      const pnlRs = parseFloat(tr.dataset.pnlrs || "0");
      if (out === "WIN") dw++;
      else if (out === "LOSS") dl++;
      else if (out === "EOD_EXIT") de++;
      else if (out === "UNFILLED") du++;
      if (out !== "UNFILLED") {{
        dpnl += pnl;
        dpnlRs += pnlRs;
        if (pnl > 0) dgw += pnl;
        else if (pnl < 0) dgl += -pnl;
        const sEp = tr.dataset.inep ? parseInt(tr.dataset.inep, 10) : NaN;
        const eEp = tr.dataset.outep ? parseInt(tr.dataset.outep, 10) : NaN;
        if (!isNaN(sEp) && !isNaN(eEp)) {{
          intervals.push([sEp, eEp]);
          events.push([sEp, 1]);
          events.push([eEp, -1]);
        }}
      }}
    }}
    events.sort((a, b) => (a[0] - b[0]) || (a[1] - b[1]));
    let cur = 0, maxC = 0;
    for (const ev of events) {{
      cur += ev[1];
      if (cur > maxC) maxC = cur;
    }}
    if (maxC > peakConcurrent) peakConcurrent = maxC;

    let overlapCnt = 0;
    for (let i = 0; i < intervals.length; i++) {{
      for (let j = 0; j < intervals.length; j++) {{
        if (i !== j && intervals[i][0] < intervals[j][1] && intervals[j][0] < intervals[i][1]) {{
          overlapCnt++;
          break;
        }}
      }}
    }}

    const dFilled = dw + dl + de;
    const dWr = dFilled > 0 ? (dw / dFilled) * 100 : 0;
    const dPf = dgl > 0 ? (dgw / dgl).toFixed(2) : (dgw > 0 ? "INF" : "0.00");
    const dColor = dpnl >= 0 ? "#26a69a" : "#ef5350";
    const dRsColor = dpnlRs >= 0 ? "#26a69a" : "#ef5350";
    dailyHtml.push(
      `<tr><td>${{d}}</td><td>${{dFilled}}</td><td>${{dw}} : ${{dl}}</td><td>${{de}}</td><td>${{du}}</td>` +
      `<td>${{dWr.toFixed(1)}}%</td><td>${{dPf}}</td><td>${{overlapCnt}}</td><td>${{maxC}}</td>` +
      `<td style="color:${{dColor}};font-weight:600;">${{dpnl >= 0 ? "+" : ""}}${{dpnl.toFixed(2)}}%</td>` +
      `<td style="color:${{dRsColor}};font-weight:600;">${{formatINR(dpnlRs)}}</td></tr>`
    );
  }}

  document.getElementById("kpiTotal").textContent = String(activeRows.length);
  document.getElementById("kpiFilled").textContent = String(filled);
  document.getElementById("kpiWL").textContent = `${{wins}} : ${{losses}}`;
  document.getElementById("kpiEodUnf").textContent = `${{eods}} / ${{unfilled}}`;
  document.getElementById("kpiWR").textContent = `${{wr.toFixed(1)}}%`;
  document.getElementById("kpiPF").textContent = String(pf);
  document.getElementById("kpiPeak").textContent = String(peakConcurrent);
  const kpiPnl = document.getElementById("kpiPnl");
  kpiPnl.textContent = `${{totalPnl >= 0 ? "+" : ""}}${{totalPnl.toFixed(2)}}%`;
  kpiPnl.style.color = totalPnl >= 0 ? "#26a69a" : "#ef5350";
  const kpiPnlRs = document.getElementById("kpiPnlRs");
  kpiPnlRs.innerHTML = formatINR(totalPnlRs);
  kpiPnlRs.style.color = totalPnlRs >= 0 ? "#26a69a" : "#ef5350";
  const cap = Math.max(1000, parseFloat(capInput.value) || 100000);
  const roi = (totalPnlRs / cap) * 100;
  document.getElementById("kpiPnlRsSub").textContent = `ROI on Cap: ${{roi >= 0 ? "+" : ""}}${{roi.toFixed(2)}}%`;
  document.getElementById("kpiFricRs").innerHTML = `&#8377;${{Math.round(totalFricRs).toLocaleString("en-IN")}}`;
  const preTaxRs = totalPnlRs - totalFricRs;
  const tax30Rs = preTaxRs > 0 ? preTaxRs * 0.30 : 0;
  const postTaxRs = preTaxRs - tax30Rs;
  const kpiPostTax = document.getElementById("kpiPostTaxRs");
  kpiPostTax.innerHTML = formatINR(postTaxRs);
  kpiPostTax.style.color = postTaxRs >= 0 ? "#26a69a" : "#ef5350";
  document.getElementById("kpiPostTaxSub").innerHTML = `Pre-tax: ${{formatINR(preTaxRs)}} &middot; Tax 30%: &#8377;${{Math.round(tax30Rs).toLocaleString("en-IN")}}`;
  document.getElementById("dailyDayCount").textContent = String(sortedDates.length);
  dailyTbody.innerHTML = dailyHtml.join("");
}}

function applyFilter() {{
  const q = search.value.trim().toUpperCase();
  const includeAmb = ambToggle.checked;
  const avoidR1 = r1Toggle.checked;
  const useMinPx = minPxToggle.checked;
  const minPx = parseFloat(minPxInput.value) || 0;
  const maxSlots = parseInt(slotsSelect.value, 10) || 0;

  r1Pill.classList.toggle("r1-active", avoidR1);
  minPxPill.classList.toggle("r1-active", useMinPx);
  minPxCountEl.textContent = String(allRows.filter((tr) => parseFloat(tr.dataset.entrypx || "0") < minPx).length);

  const activeStrFilters = [];
  const activeNumFilters = [];
  for (const btn of colFilterBtns) {{
    const colIdx = parseInt(btn.dataset.col, 10);
    const colType = btn.dataset.type;
    if (colType === "num") {{
      const rule = colNumRules.get(colIdx);
      if (rule && isNumCondActive(rule.op1, rule.v1)) {{
        activeNumFilters.push([colIdx, rule]);
      }}
    }} else {{
      const selSet = colSelectedSets.get(colIdx);
      if (selSet) {{
        activeStrFilters.push([colIdx, colType, selSet]);
      }}
    }}
  }}

  const expObj = EXPERIMENTS.find((e) => e.id === activeExpId) || EXPERIMENTS[0];
  const scopeRows = [];
  const postR1Rows = [];
  for (const tr of allRows) {{
    const okExp = passExpFilter(tr, expObj.varName);
    const okAmb = includeAmb || tr.dataset.amb === "0";
    const okMinPx = !useMinPx || parseFloat(tr.dataset.entrypx || "0") >= minPx;
    const okSym = !q || tr.dataset.sym.includes(q);
    let okCols = true;
    for (const [colIdx, colType, selSet] of activeStrFilters) {{
      if (!selSet.has(getCellFilterVal(tr, colIdx, colType))) {{
        okCols = false;
        break;
      }}
    }}
    if (okCols) {{
      for (const [colIdx, rule] of activeNumFilters) {{
        if (!matchesNumRule(getCellNumericVal(tr, colIdx), rule)) {{
          okCols = false;
          break;
        }}
      }}
    }}
    if (!okExp || !okAmb || !okMinPx || !okSym || !okCols) {{
      tr.style.display = "none";
      continue;
    }}
    scopeRows.push(tr);

    const okR1 = !avoidR1 || tr.dataset.r1 === "0";
    if (!okR1) {{
      tr.style.display = "none";
      continue;
    }}
    postR1Rows.push(tr);
  }}

  const statsRows = maxSlots > 0 ? allocateSlots(postR1Rows, maxSlots, expObj.rank, expObj.buf) : postR1Rows;
  const takenSet = new Set(statsRows);
  for (const tr of postR1Rows) {{
    tr.style.display = takenSet.has(tr) ? "" : "none";
  }}

  recalcStats(statsRows);
  renderR1Summary(scopeRows, includeAmb);
  renderProposalMatrix();
  expDescBox.innerHTML = `<span style="color:#4ea1ff;font-weight:700;">Selected Experiment:</span> <b>${{expObj.label}}</b> &mdash; ${{expObj.desc}}`;

  if (avoidR1) {{
    const base = summarizeSlice(maxSlots > 0 ? allocateSlots(scopeRows, maxSlots) : scopeRows);
    const after = summarizeSlice(statsRows);
    const dPnl = after.totalPnl - base.totalPnl;
    const dPnlRs = after.totalPnlRs - base.totalPnlRs;
    const dWr = after.wr - base.wr;
    document.getElementById("kpiTotalSub").textContent = `${{after.setups - base.setups}} vs base`;
    document.getElementById("kpiFilledSub").textContent = `${{after.filled - base.filled}} vs base`;
    document.getElementById("kpiWLSub").textContent = `${{after.wins - base.wins}} W / ${{after.losses - base.losses}} L`;
    document.getElementById("kpiEodSub").textContent = `${{after.eods - base.eods}} / ${{after.unfilled - base.unfilled}}`;
    document.getElementById("kpiWRSub").textContent = `${{dWr >= 0 ? "+" : ""}}${{dWr.toFixed(1)}}% vs base`;
    document.getElementById("kpiPFSub").textContent = `base: ${{base.pf}}`;
    document.getElementById("kpiPeakSub").textContent = "Rule 1 active";
    const pnlSub = document.getElementById("kpiPnlSub");
    pnlSub.textContent = `${{dPnl >= 0 ? "+" : ""}}${{dPnl.toFixed(2)}}% vs base`;
    pnlSub.style.color = dPnl >= 0 ? "#26a69a" : "#ef5350";
    const pnlRsSub = document.getElementById("kpiPnlRsSub");
    pnlRsSub.innerHTML = `${{formatINR(dPnlRs)}} vs base`;
    pnlRsSub.style.color = dPnlRs >= 0 ? "#26a69a" : "#ef5350";
  }} else {{
    ["kpiTotalSub","kpiFilledSub","kpiWLSub","kpiEodSub","kpiWRSub","kpiPFSub","kpiPeakSub","kpiPnlSub"]
      .forEach((id) => {{
        const el = document.getElementById(id);
        el.textContent = "";
        el.style.color = "#787b86";
      }});
  }}
  shownCount.textContent = `Showing ${{statsRows.length}} rows`;
}}

for (const btn of colFilterBtns) {{
  btn.addEventListener("click", (ev) => {{
    ev.stopPropagation();
    openColFilterMenu(btn);
  }});
}}
cfSearch.addEventListener("input", renderFilterMenuList);
cfSelectAll.addEventListener("click", () => {{
  if (openFilterCol === null) return;
  const vals = colDistinctVals.get(openFilterCol) || [];
  const q = cfSearch.value.trim().toLowerCase();
  if (!q) {{
    draftSelectedSet = null;
  }} else {{
    if (!draftSelectedSet) draftSelectedSet = new Set();
    for (const v of vals) {{
      if (v.toLowerCase().includes(q)) draftSelectedSet.add(v);
    }}
    if (draftSelectedSet.size === vals.length) draftSelectedSet = null;
  }}
  renderFilterMenuList();
}});
cfClearAll.addEventListener("click", () => {{
  if (openFilterCol === null) return;
  const vals = colDistinctVals.get(openFilterCol) || [];
  const q = cfSearch.value.trim().toLowerCase();
  if (!q) {{
    draftSelectedSet = new Set();
  }} else {{
    if (!draftSelectedSet) draftSelectedSet = new Set(vals);
    for (const v of vals) {{
      if (v.toLowerCase().includes(q)) draftSelectedSet.delete(v);
    }}
  }}
  renderFilterMenuList();
}});
function syncNumInputsUI() {{
  const op1 = cfNumOp.value;
  const needV1 = op1 !== "all" && op1 !== "blank" && op1 !== "not_blank";
  const needV2 = op1 === "between" || op1 === "not_between";
  cfNumVal1.style.display = needV1 ? "" : "none";
  cfNumVal2.style.display = needV2 ? "" : "none";
  const showSecond = op1 !== "all";
  cfNumJoinWrap.style.display = showSecond ? "flex" : "none";
  cfNumOp2.style.display = showSecond ? "" : "none";
  const op2 = cfNumOp2.value;
  const need2_1 = showSecond && op2 !== "none" && op2 !== "blank" && op2 !== "not_blank";
  const need2_2 = showSecond && (op2 === "between" || op2 === "not_between");
  cfNumVal2_1.style.display = need2_1 ? "" : "none";
  cfNumVal2_2.style.display = need2_2 ? "" : "none";
}}
cfNumOp.addEventListener("change", syncNumInputsUI);
cfNumOp2.addEventListener("change", syncNumInputsUI);
cfNumClearBtn.addEventListener("click", () => {{
  cfNumOp.value = "all";
  cfNumVal1.value = "";
  cfNumVal2.value = "";
  cfNumOp2.value = "none";
  cfNumVal2_1.value = "";
  cfNumVal2_2.value = "";
  syncNumInputsUI();
}});
cfApplyBtn.addEventListener("click", () => {{
  if (openFilterCol === null) return;
  if (openFilterType === "num") {{
    const op1 = cfNumOp.value;
    const v1 = parseFloat(cfNumVal1.value);
    const v2 = parseFloat(cfNumVal2.value);
    const op2 = cfNumOp2.value;
    const v2_1 = parseFloat(cfNumVal2_1.value);
    const v2_2 = parseFloat(cfNumVal2_2.value);
    const joinEl = document.querySelector('input[name="cfNumJoin"]:checked');
    const join = joinEl ? joinEl.value : "and";
    if (!isNumCondActive(op1, v1)) {{
      colNumRules.set(openFilterCol, null);
    }} else {{
      colNumRules.set(openFilterCol, {{ op1, v1, v2, join, op2, v2_1, v2_2 }});
    }}
  }} else {{
    colSelectedSets.set(openFilterCol, draftSelectedSet ? new Set(draftSelectedSet) : null);
  }}
  closeColFilterMenu();
  updateFilterBtnLabels();
  applyFilter();
}});
cfCancelBtn.addEventListener("click", closeColFilterMenu);
document.addEventListener("click", (ev) => {{
  if (colFilterMenu.style.display === "flex" && !colFilterMenu.contains(ev.target) && !ev.target.classList.contains("cf-btn")) {{
    closeColFilterMenu();
  }}
}});

resetFiltersBtn.addEventListener("click", () => {{
  activeExpId = "baseline";
  search.value = "";
  for (const btn of colFilterBtns) {{
    const colIdx = parseInt(btn.dataset.col, 10);
    colSelectedSets.set(colIdx, null);
    colNumRules.set(colIdx, null);
  }}
  updateFilterBtnLabels();
  applyFilter();
}});

downloadCsvBtn.addEventListener("click", () => {{
  const headers = ["Symbol","Date","Scenario","Direction","HTF","Rev_Time","Entry","SL","Target","In_Time","Out_Time","Exit_Px","Outcome","Ambiguity","Rule_1","Qty","PnL_Pct","PnL_INR","TO_20D_Cr","RVol","EMA_9","EMA_20","VWAP_20","vs_VWAP_20"];
  const csvEsc = (s) => {{
    const str = String(s).replace(/"/g, '""');
    return /[",\\n]/.test(str) ? `"${{str}}"` : str;
  }};
  const lines = [headers.join(",")];
  for (const tr of allRows) {{
    if (tr.style.display === "none") continue;
    const rowVals = [
      tr.dataset.sym,
      tr.cells[1].textContent.trim(),
      tr.cells[2].textContent.trim(),
      tr.cells[3].textContent.trim(),
      tr.cells[4].textContent.trim(),
      tr.cells[5].textContent.trim(),
      tr.cells[6].textContent.trim(),
      tr.cells[7].textContent.trim(),
      tr.cells[8].textContent.trim(),
      tr.cells[9].textContent.trim(),
      tr.cells[10].textContent.trim(),
      tr.cells[11].textContent.trim(),
      tr.dataset.out,
      tr.cells[13].textContent.trim(),
      tr.cells[14].textContent.trim(),
      tr.dataset.qty || tr.cells[15].textContent.trim(),
      tr.cells[16].textContent.trim(),
      tr.dataset.pnlrs || "0",
      tr.cells[18].textContent.trim(),
      tr.cells[19].textContent.trim(),
      tr.cells[20].textContent.trim(),
      tr.cells[21].textContent.trim(),
      tr.cells[22].textContent.trim(),
      tr.cells[23].textContent.trim(),
    ];
    lines.push(rowVals.map(csvEsc).join(","));
  }}
  const blob = new Blob([lines.join("\\n")], {{ type: "text/csv;charset=utf-8;" }});
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "filtered_trade_ledger.csv";
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}});

// Collapsible Column Visibility (ColVis) for all tables
const colVisMenu = document.getElementById("colVisMenu");
const cvList = document.getElementById("cvList");
const cvShowAll = document.getElementById("cvShowAll");
const cvReset = document.getElementById("cvReset");
const colVisStyles = document.getElementById("colVisStyles");
const colsBtns = Array.from(document.querySelectorAll(".cols-btn"));
const hiddenColsByTable = new Map(); // tableId -> Set<number>
let openColVisTable = null;

function applyColVisStyles() {{
  const cssRules = [];
  for (const btn of colsBtns) {{
    const tblId = btn.dataset.table;
    const hSet = hiddenColsByTable.get(tblId);
    if (hSet && hSet.size > 0) {{
      btn.textContent = `Columns (${{hSet.size}} hidden) ▾`;
      btn.classList.add("has-hidden");
      for (const cIdx of hSet) {{
        cssRules.push(`#${{tblId}} tr > *:nth-child(${{cIdx + 1}}) {{ display: none; }}`);
      }}
    }} else {{
      btn.textContent = "Columns ▾";
      btn.classList.remove("has-hidden");
    }}
  }}
  colVisStyles.textContent = cssRules.join("\\n");
}}

function renderColVisList() {{
  if (!openColVisTable) return;
  const tbl = document.getElementById(openColVisTable);
  const ths = Array.from(tbl.tHead.rows[0].cells);
  const hSet = hiddenColsByTable.get(openColVisTable) || new Set();
  const frag = document.createDocumentFragment();
  ths.forEach((th, idx) => {{
    const lbl = document.createElement("label");
    lbl.className = "cf-item";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = !hSet.has(idx);
    cb.addEventListener("change", () => {{
      let cur = hiddenColsByTable.get(openColVisTable);
      if (!cur) {{ cur = new Set(); hiddenColsByTable.set(openColVisTable, cur); }}
      if (cb.checked) cur.delete(idx);
      else cur.add(idx);
      applyColVisStyles();
    }});
    const sp = document.createElement("span");
    sp.textContent = th.textContent.trim();
    lbl.appendChild(cb);
    lbl.appendChild(sp);
    frag.appendChild(lbl);
  }});
  cvList.innerHTML = "";
  cvList.appendChild(frag);
}}

for (const btn of colsBtns) {{
  btn.addEventListener("click", (ev) => {{
    ev.stopPropagation();
    const tblId = btn.dataset.table;
    if (openColVisTable === tblId && colVisMenu.style.display === "flex") {{
      colVisMenu.style.display = "none";
      openColVisTable = null;
      return;
    }}
    openColVisTable = tblId;
    renderColVisList();
    const rect = btn.getBoundingClientRect();
    colVisMenu.style.display = "flex";
    const left = Math.min(Math.max(8, rect.right - 230), window.innerWidth - 238);
    const top = Math.min(rect.bottom + 4, window.innerHeight - 330);
    colVisMenu.style.left = `${{left}}px`;
    colVisMenu.style.top = `${{top}}px`;
  }});
}}
cvShowAll.addEventListener("click", () => {{
  if (!openColVisTable) return;
  hiddenColsByTable.set(openColVisTable, new Set());
  renderColVisList();
  applyColVisStyles();
}});
cvReset.addEventListener("click", () => {{
  if (!openColVisTable) return;
  hiddenColsByTable.set(openColVisTable, new Set());
  renderColVisList();
  applyColVisStyles();
}});
document.addEventListener("click", (ev) => {{
  if (colVisMenu.style.display === "flex" && !colVisMenu.contains(ev.target) && !ev.target.classList.contains("cols-btn")) {{
    colVisMenu.style.display = "none";
    openColVisTable = null;
  }}
}});

function onSizingChange() {{
  recomputeQuantities();
  populateColFilters();
  applyFilter();
}}

recomputeQuantities();
populateColFilters();
search.addEventListener("input", applyFilter);
minPxInput.addEventListener("input", applyFilter);
capInput.addEventListener("change", onSizingChange);
levInput.addEventListener("change", onSizingChange);
slotsSelect.addEventListener("change", onSizingChange);
[ambToggle, r1Toggle, minPxToggle].forEach((el) => el.addEventListener("change", applyFilter));
applyFilter();
</script>
</body>
</html>
"""
    ledger_html_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_html_path.write_text(doc, encoding="utf-8")
    return ledger_html_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Run 3-month intraday backtest and generate Trade Ledger HTML.")
    parser.add_argument("--data-root", default=r"C:\Guna\Antigravity\Algo-2\Data")
    parser.add_argument("--year", type=int, default=2026)
    parser.add_argument("--warmup-start", default="2025-12-01")
    parser.add_argument("--start", default="2026-01-01")
    parser.add_argument("--end", default="2026-03-31 23:59:59")
    parser.add_argument("--max-lookback-days", type=int, default=None)
    parser.add_argument("--require-full-htf", action="store_true", default=True)
    parser.add_argument("--entry-offset-pct", type=float, default=0.001)
    parser.add_argument("--sl-offset-pct", type=float, default=0.001)
    parser.add_argument("--eod-time", default="15:10", help="Intraday EOD square-off & cutoff time HH:MM IST (default 15:10).")
    parser.add_argument("--max-entry-candles", type=int, default=0, help="Skip trade if entry not hit within N candles after reversal (0=disabled).")
    parser.add_argument("--stagnation-minutes", type=int, default=0, help="Stagnation exit if stagnation-target-pct not reached within M minutes (0=disabled).")
    parser.add_argument("--stagnation-target-pct", type=float, default=0.50, help="Fraction of Entry->Target distance required within stagnation-minutes (default 0.50).")
    parser.add_argument("--capital", type=float, default=100000.0)
    parser.add_argument("--leverage", type=float, default=4.5)
    parser.add_argument("--min-entry-price", type=float, default=100.0)
    parser.add_argument("--max-slots", type=int, default=0)
    parser.add_argument("--out-csv", default=r"output\trade_ledger_2026_Jan_Mar.csv")
    parser.add_argument("--out-html", default=r"output\trade_ledger_2026_Jan_Mar.html")
    parser.add_argument("--charts-dir", default=r"charts\ttf_2026_Jan_Mar")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--html-only", action="store_true", help="Regenerate HTML directly from existing --out-csv without re-running backtest.")
    args = parser.parse_args()

    t0 = time.perf_counter()
    out_csv = Path(args.out_csv)
    if args.html_only:
        all_rows = []
        with out_csv.open("r", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                row["Rev_Epoch"] = int(float(row["Rev_Epoch"])) if row.get("Rev_Epoch") else None
                row["Entry_Epoch"] = int(float(row["Entry_Epoch"])) if row.get("Entry_Epoch") else None
                row["Exit_Epoch"] = int(float(row["Exit_Epoch"])) if row.get("Exit_Epoch") else None
                all_rows.append(row)
        ledger_html = _write_ledger_html(
            all_rows,
            Path(args.out_html),
            Path(args.charts_dir),
            f"Trade Ledger — {args.start} to {args.end[:10]} ({len(all_rows)} Setups)",
            args.entry_offset_pct,
            args.sl_offset_pct,
            default_capital=args.capital,
            default_leverage=args.leverage,
            default_min_price=args.min_entry_price,
            default_max_slots=args.max_slots,
        )
        print(f"Regenerated Ledger HTML from {out_csv.resolve()} in {time.perf_counter()-t0:.2f}s")
        print(f"Saved Ledger HTML: {ledger_html.resolve()}")
        return
    year_dir = Path(args.data_root) / f"nifty_total_market_5m_{args.year}"
    symbols = list_available_symbols(args.data_root)
    year_symbols = [
        s
        for s in symbols
        if any(
            (year_dir / name).exists()
            for name in (f"{s}.NS_5m.csv", f"{s}_5m.csv", f"{s}.csv")
        )
    ]

    tasks = [
        (
            sym,
            args.data_root,
            args.year,
            args.warmup_start,
            args.start,
            args.end,
            args.max_lookback_days,
            args.require_full_htf,
            args.entry_offset_pct,
            args.sl_offset_pct,
            args.eod_time,
            args.max_entry_candles,
            args.stagnation_minutes,
            args.stagnation_target_pct,
        )
        for sym in year_symbols
    ]

    all_rows: list[dict[str, object]] = []
    errors: list[tuple[str, str]] = []
    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(_run_symbol_backtest, t) for t in tasks]
        for fut in as_completed(futures):
            sym, rows, err = fut.result()
            if err is not None:
                errors.append((sym, err))
            else:
                all_rows.extend(rows)

    all_rows.sort(key=lambda r: (str(r["Date"]), str(r["Rev_Time"]), str(r["Symbol"])))

    out_csv = Path(args.out_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    if all_rows:
        with out_csv.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(all_rows[0].keys()))
            writer.writeheader()
            writer.writerows(all_rows)

    ledger_html = _write_ledger_html(
        all_rows,
        Path(args.out_html),
        Path(args.charts_dir),
        f"Trade Ledger — {args.start} to {args.end[:10]} ({len(all_rows)} Setups)",
        args.entry_offset_pct,
        args.sl_offset_pct,
        default_capital=args.capital,
        default_leverage=args.leverage,
        default_min_price=args.min_entry_price,
        default_max_slots=args.max_slots,
    )

    elapsed = time.perf_counter() - t0
    wins = sum(1 for r in all_rows if r["Outcome"] == "WIN")
    losses = sum(1 for r in all_rows if r["Outcome"] == "LOSS")
    eods = sum(1 for r in all_rows if r["Outcome"] == "EOD_EXIT")
    unfilled = sum(1 for r in all_rows if r["Outcome"] == "UNFILLED")
    filled = wins + losses + eods
    wr = (wins / filled * 100.0) if filled else 0.0
    print(f"Processed {len(year_symbols)} symbols in {elapsed:.2f}s (errors={len(errors)})")
    print(f"Setups={len(all_rows)} | Filled={filled} (WIN={wins}, LOSS={losses}, EOD_EXIT={eods}) | UNFILLED={unfilled} | WinRate={wr:.1f}%")
    print(f"Saved CSV: {out_csv.resolve()}")
    print(f"Saved Ledger HTML: {ledger_html.resolve()}")


if __name__ == "__main__":
    main()
