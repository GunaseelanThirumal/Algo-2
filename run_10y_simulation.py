"""10+ Year (2016-2026) Backtest & Monthly-Reset Compounded Zerodha/FY-Tax Simulator."""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
import time
from collections import defaultdict, deque
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path

from data_loader import list_available_symbols, load_symbol_5m_candles
from execution import ExecutionConfig, IntradayTradeExecutor, TradeOutcome, compute_trade_plan
from htf_sr import Candle, HTFSREngine, HTFSRConfig, SRState
from ttf_reversal import TTFConfig, TTFReversalEngine


def calculate_order_friction(price: float, quantity: int, order_side: str) -> float:
    """Zerodha MIS exact statutory taxes, exchange fees, and brokerage."""
    turnover = price * quantity
    brokerage = min(20.0, 0.0003 * turnover)
    exchange_charges = 0.0000297 * turnover
    sebi_charges = 0.000001 * turnover
    gst = 0.18 * (brokerage + exchange_charges + sebi_charges)
    stamp_duty = (0.00003 * turnover) if order_side == "BUY" else 0.0
    stt = (0.00025 * turnover) if order_side == "SELL" else 0.0
    return brokerage + exchange_charges + sebi_charges + gst + stamp_duty + stt


def get_financial_year(d: date) -> str:
    y = d.year
    if d.month >= 4:
        return f"FY {y}-{str(y + 1)[-2:]}"
    return f"FY {y - 1}-{str(y)[-2:]}"


def _run_symbol_multiyear(
    task: tuple[str, str, list[int], int | None, bool, float, float, str]
) -> tuple[str, list[dict[str, object]], str | None]:
    (
        sym,
        data_root,
        years,
        max_lookback_days,
        require_full_htf,
        entry_offset_pct,
        sl_offset_pct,
        eod_time,
    ) = task
    try:
        candles = load_symbol_5m_candles(
            data_root=data_root,
            symbol=sym,
            years=years,
        )
        if not candles:
            return (sym, [], None)

        by_day: dict[date, list[Candle]] = defaultdict(list)
        for c in candles:
            by_day[c.timestamp.date()].append(c)

        ordered_days = sorted(by_day.keys())
        htf_engine = HTFSREngine(config=HTFSRConfig(max_window_days=max_lookback_days))
        ttf_cfg = TTFConfig(require_full_htf_levels=require_full_htf)
        exec_cfg = ExecutionConfig(entry_offset_pct=entry_offset_pct, sl_offset_pct=sl_offset_pct)

        recent_5m: list[Candle] = []
        daily_turnovers: list[float] = []
        daily_avg_bar_vols: list[float] = []
        last_c: Candle | None = None
        rows: list[dict[str, object]] = []

        for idx_d, d in enumerate(ordered_days):
            day_candles = by_day[d]
            # Require at least 20 trading days of warmup before evaluating trades
            if idx_d >= 20:
                to_20d_cr = sum(daily_turnovers[-20:]) / len(daily_turnovers[-20:]) / 1e7
                avg_bar_vol_10d = sum(daily_avg_bar_vols[-10:]) / len(daily_avg_bar_vols[-10:])
                htf_eod = htf_engine._compute_state(as_of=last_c.timestamp + timedelta(minutes=5)) if last_c else SRState(as_of=day_candles[0].timestamp)

                ttf = TTFReversalEngine(htf_levels=htf_eod, config=ttf_cfg)
                if recent_5m:
                    ttf.seed_history(recent_5m[-150:])
                day_ttf_states = ttf.process_day(day_candles)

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
                    ex = IntradayTradeExecutor(chosen_plan)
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

                    if rec.outcome != TradeOutcome.UNFILLED and rec.entry_time and rec.exit_time and rec.exit_price is not None:
                        rev_vol = next((c.volume for c in day_candles if c.timestamp == chosen_sig.reversal_time), 0.0)
                        rvol = (rev_vol / avg_bar_vol_10d) if avg_bar_vol_10d > 0 else 0.0
                        sl_dist = abs(chosen_plan.entry_price - chosen_plan.sl_price)
                        sl_pct = sl_dist / chosen_plan.entry_price if chosen_plan.entry_price > 0 else 0.0
                        rr = abs(chosen_plan.target_price - chosen_plan.entry_price) / sl_dist if sl_dist > 0 else 0.0
                        rows.append({
                            "Symbol": sym,
                            "Date": d.strftime("%Y-%m-%d"),
                            "Scenario": chosen_plan.scenario.value,
                            "Direction": chosen_plan.direction,
                            "Rev_HHMM": chosen_plan.reversal_time.strftime("%H:%M"),
                            "Entry_Price": round(chosen_plan.entry_price, 4),
                            "Exit_Price": round(rec.exit_price, 4),
                            "Entry_Epoch": int(rec.entry_time.timestamp()),
                            "Exit_Epoch": int(rec.exit_time.timestamp()),
                            "Outcome": rec.outcome.value,
                            "PnL_Pts": round(rec.pnl_points, 4),
                            "TO_20D_Cr": round(to_20d_cr, 2),
                            "RVol": round(rvol, 2),
                            "SL_Pct": round(sl_pct, 6),
                            "RR": round(rr, 4),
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

        return (sym, rows, None)
    except Exception as exc:
        return (sym, [], str(exc))


def simulate_monthly_reset_compounded(
    rows: list[dict[str, object]],
    variant_name: str,
    rank_key: str = "RR",
    capital_per_month: float = 100_000.0,
    leverage: float = 4.5,
    tax_rate: float = 0.30,
) -> dict[str, object]:
    """Compound daily within each month, reset capital to Rs.1L every month, deduct Zerodha friction per trade & 30% FY tax."""
    # Tag Rule 1 (H2H / L2L on TD-1 -> TD) on full rows first
    all_dates = sorted({str(r["Date"]) for r in rows})
    date_to_idx = {d: i for i, d in enumerate(all_dates)}
    by_sym_td: dict[tuple[str, int], str] = {}
    for r in rows:
        by_sym_td[(str(r["Symbol"]), date_to_idx[str(r["Date"])])] = str(r["Direction"])

    elig: list[dict[str, object]] = []
    for r in rows:
        sym = str(r["Symbol"])
        d_str = str(r["Date"])
        td = date_to_idx[d_str]
        cur_dir = str(r["Direction"])
        prev_dir = by_sym_td.get((sym, td - 1))
        r1_tag = ("H2H" if cur_dir == "SHORT" else "L2L") if prev_dir == cur_dir else ""

        if variant_name == "A":
            ok = (
                float(r["SL_Pct"]) >= 0.0022
                and float(r["RVol"]) >= 1.25
                and float(r["TO_20D_Cr"]) >= 40.0
                and str(r["Rev_HHMM"]) >= "09:25"
                and str(r["Scenario"]) != "scenario_1"
            )
        elif variant_name == "B":
            ok = (
                float(r["SL_Pct"]) >= 0.0025
                and float(r["RVol"]) >= 1.50
                and float(r["TO_20D_Cr"]) >= 50.0
                and str(r["Rev_HHMM"]) >= "09:25"
                and str(r["Scenario"]) != "scenario_1"
                and r1_tag != "L2L"
            )
        else:
            ok = True
        if ok:
            elig.append(r)

    # Sort chronologically by Entry_Epoch asc, rank_key desc, Symbol asc
    elig.sort(key=lambda r: (int(r["Entry_Epoch"]), -float(r[rank_key]), str(r["Symbol"])))

    # Group by month for monthly capital reset, with 1-slot lock & daily compounding within month
    by_month: dict[str, list[dict[str, object]]] = defaultdict(list)
    for r in elig:
        by_month[str(r["Date"])[:7]].append(r)

    fy_stats: dict[str, dict[str, float]] = defaultdict(lambda: {
        "trades": 0, "wins": 0, "losses": 0, "eods": 0, "amb": 0,
        "gross_pnl": 0.0, "friction": 0.0, "net_pre_tax": 0.0,
    })

    total_trades = total_wins = total_losses = total_eods = total_amb = 0
    total_gross = total_friction = total_net_pre_tax = total_tax = 0.0

    for ym in sorted(by_month.keys()):
        month_rows = by_month[ym]
        # Daily compounding within the month: equity updates at end of each trading day
        eq = capital_per_month
        lock_until = -1
        by_day: dict[str, list[dict[str, object]]] = defaultdict(list)
        for r in month_rows:
            by_day[str(r["Date"])].append(r)

        for d_str in sorted(by_day.keys()):
            d_obj = datetime.strptime(d_str, "%Y-%m-%d").date()
            fy = get_financial_year(d_obj)
            day_notional = max(0.0, eq * leverage)
            day_net_rs = 0.0
            for r in by_day[d_str]:
                t_in = int(r["Entry_Epoch"])
                t_out = int(r["Exit_Epoch"])
                if t_in < lock_until:
                    continue
                entry_px = float(r["Entry_Price"])
                exit_px = float(r["Exit_Price"])
                qty = int(math.floor(day_notional / entry_px)) if entry_px > 0 else 0
                if qty <= 0:
                    continue

                lock_until = t_out + 60
                gross_rs = qty * float(r["PnL_Pts"])
                if str(r["Direction"]) == "LONG":
                    fric = calculate_order_friction(entry_px, qty, "BUY") + calculate_order_friction(exit_px, qty, "SELL")
                else:
                    fric = calculate_order_friction(entry_px, qty, "SELL") + calculate_order_friction(exit_px, qty, "BUY")
                net_rs = gross_rs - fric
                day_net_rs += net_rs

                out = str(r["Outcome"])
                total_trades += 1
                fy_stats[fy]["trades"] += 1
                if out == "WIN":
                    total_wins += 1
                    fy_stats[fy]["wins"] += 1
                elif out == "LOSS":
                    total_losses += 1
                    fy_stats[fy]["losses"] += 1
                else:
                    total_eods += 1
                    fy_stats[fy]["eods"] += 1
                if int(r["Is_Amb"]) == 1:
                    total_amb += 1
                    fy_stats[fy]["amb"] += 1

                total_gross += gross_rs
                total_friction += fric
                total_net_pre_tax += net_rs
                fy_stats[fy]["gross_pnl"] += gross_rs
                fy_stats[fy]["friction"] += fric
                fy_stats[fy]["net_pre_tax"] += net_rs

            eq += day_net_rs

    fy_rows = []
    for fy in sorted(fy_stats.keys()):
        s = fy_stats[fy]
        tax = max(0.0, s["net_pre_tax"] * tax_rate)
        post_tax = s["net_pre_tax"] - tax
        total_tax += tax
        fy_rows.append({
            "FY": fy,
            "Trades": int(s["trades"]),
            "W": int(s["wins"]),
            "L": int(s["losses"]),
            "EOD": int(s["eods"]),
            "AMB": int(s["amb"]),
            "Gross_INR": s["gross_pnl"],
            "Friction_INR": s["friction"],
            "PreTax_INR": s["net_pre_tax"],
            "Tax_30_INR": tax,
            "PostTax_INR": post_tax,
        })

    return {
        "trades": total_trades,
        "wins": total_wins,
        "losses": total_losses,
        "eods": total_eods,
        "amb": total_amb,
        "gross_rs": total_gross,
        "friction_rs": total_friction,
        "pre_tax_rs": total_net_pre_tax,
        "tax_rs": total_tax,
        "post_tax_rs": total_net_pre_tax - total_tax,
        "fy_rows": fy_rows,
    }


def _write_10y_html(
    all_rows: list[dict[str, object]],
    out_html_path: Path,
    csv_filename: str,
    capital: float,
    leverage: float,
) -> Path:
    variants = [
        ("ctrl_rr", "Control (Unfiltered + 1-Slot, Rank RR)", "none", "RR",
         "No quality filters — takes 1 trade at a time (1-min cooldown after exit) across 2016–2026, breaking ties by highest Reward-to-Risk (RR)."),
        ("exp1_rr", "Exp 1: Var A (Moderate) + 1-Slot (Rank RR)", "A", "RR",
         "Variant A (Moderate): Keeps only S2/S3 setups from 09:25 AM onward with SL >= 0.22%, RVol >= 1.25x, and 20D Avg Turnover >= ₹40 Cr. 1 trade at a time, tie-breaker = RR."),
        ("exp2_rr", "Exp 2: Var B (Strict) + 1-Slot (Rank RR)", "B", "RR",
         "Variant B (Strict): Keeps only S2/S3 setups from 09:25 AM onward with SL >= 0.25%, RVol >= 1.50x, and 20D Avg Turnover >= ₹50 Cr, avoiding L→L repeats. 1 trade at a time, tie-breaker = RR."),
        ("exp2_rvol", "Exp 2: Var B (Strict) + 1-Slot (Rank RVol)", "B", "RVol",
         "Variant B (Strict): Keeps only S2/S3 setups from 09:25 AM onward with SL >= 0.25%, RVol >= 1.50x, and 20D Avg Turnover >= ₹50 Cr, avoiding L→L repeats. 1 trade at a time, tie-breaker = RVol."),
    ]
    precomputed = {}
    for vid, label, vname, rkey, desc in variants:
        res = simulate_monthly_reset_compounded(all_rows, vname, rkey, capital, leverage)
        precomputed[vid] = {"id": vid, "label": label, "varName": vname, "rankKey": rkey, "desc": desc, **res}

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>10+ Year Backtest &amp; Compounded Zerodha/FY-Tax Ledger (2016–2026)</title>
<style>
  body {{ background:#131722; color:#d1d4dc; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; margin:0; padding:20px; }}
  h1 {{ font-size:20px; margin:0 0 4px 0; color:#fff; }}
  h2 {{ font-size:15px; margin:0; color:#fff; }}
  .sub {{ color:#787b86; font-size:12px; margin-bottom:14px; }}
  .h2-row {{ display:flex; align-items:center; justify-content:space-between; margin:18px 0 10px 0; }}
  .cols-btn {{ background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; border-radius:5px; padding:3px 9px; font-size:11.5px; cursor:pointer; }}
  .cols-btn:hover {{ border-color:#4ea1ff; color:#fff; }}
  .cols-btn.has-hidden {{ border-color:#ff9800; color:#ff9800; }}
  .controls {{ display:flex; gap:10px; align-items:center; margin-bottom:12px; flex-wrap:wrap; }}
  input, select {{ background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; padding:6px 10px; border-radius:6px; font-size:13px; }}
  .btn {{ background:#262b38; color:#d1d4dc; border:1px solid #363a45; padding:6px 12px; border-radius:6px; font-size:13px; cursor:pointer; }}
  .btn:hover {{ background:#323848; color:#fff; }}
  .btn-primary {{ background:#2962ff; border-color:#4ea1ff; color:#fff; font-weight:600; }}
  .table-wrap {{ max-height:56vh; overflow:auto; border:1px solid #2a2e39; border-radius:8px; background:#1e222d; margin-bottom:16px; }}
  .r1-wrap {{ max-height:none; }}
  table {{ width:100%; border-collapse:separate; border-spacing:0; background:#1e222d; font-size:12.5px; font-variant-numeric:tabular-nums; }}
  th, td {{ padding:7px 9px; border-bottom:1px solid #2a2e39; text-align:right; }}
  th:first-child, td:first-child {{ text-align:left; font-weight:600; }}
  thead {{ position:sticky; top:0; z-index:3; }}
  thead th {{ background:#181c27; color:#787b86; font-size:11px; text-transform:uppercase; white-space:nowrap; border-bottom:1px solid #363a45; }}
  tr:hover td {{ background:#262b38; }}
  .cf-menu {{ position:fixed; z-index:9999; width:230px; max-height:320px; background:#1e222d; border:1px solid #363a45; border-radius:8px; box-shadow:0 8px 24px rgba(0,0,0,0.55); display:none; flex-direction:column; padding:8px; gap:6px; }}
  .cf-actions {{ display:flex; gap:6px; }}
  .cf-actions button {{ flex:1; background:#262b38; color:#d1d4dc; border:1px solid #363a45; border-radius:4px; padding:3px 6px; cursor:pointer; font-size:11px; }}
  .cf-list {{ overflow-y:auto; max-height:220px; display:flex; flex-direction:column; gap:2px; border-top:1px solid #2a2e39; padding-top:4px; }}
  .cf-item {{ display:flex; align-items:center; gap:6px; padding:3px 4px; border-radius:4px; font-size:12px; cursor:pointer; }}
</style>
</head>
<body>
  <h1>10+ Year Backtest &amp; Compounded Zerodha/FY-Tax Ledger (2016–2026)</h1>
  <div class="sub">EOD: 15:10 IST · Monthly Reset: &#8377;{capital:,.0f} × {leverage}x · Daily Compounding within Month · Zerodha MIS Friction per Trade · 30% FY Tax at March 31</div>

  <div class="h2-row">
    <h2>10+ Year Experiment Summary</h2>
    <button type="button" class="cols-btn" data-table="expTable">Columns &#9662;</button>
  </div>
  <div class="table-wrap r1-wrap">
    <table id="expTable">
      <thead>
        <tr>
          <th>Variant</th><th>Trades</th><th>W : L : EOD</th><th>WR</th><th>AMB</th>
          <th>Gross PnL (&#8377;)</th><th>Zerodha Friction (&#8377;)</th><th>Pre-Tax (&#8377;)</th><th>30% FY Tax (&#8377;)</th><th>Post-Tax (&#8377;)</th><th>Action</th>
        </tr>
      </thead>
      <tbody id="expTbody"></tbody>
    </table>
  </div>
  <div id="expDescBox" style="background:#181c27;border:1px solid #2a2e39;border-left:4px solid #2962ff;border-radius:6px;padding:10px 14px;margin-bottom:16px;font-size:13px;line-height:1.45;"></div>

  <div class="h2-row">
    <h2>On-Demand Trade Ledger (<span id="csvStatus">CSV not loaded yet</span>)</h2>
    <button type="button" class="cols-btn" data-table="ledgerTable">Columns &#9662;</button>
  </div>
  <div class="controls">
    <button type="button" class="btn btn-primary" id="fetchCsvBtn">Fetch Local CSV ({html.escape(csv_filename)})</button>
    <label class="btn" style="cursor:pointer;">
      Select Local CSV File
      <input type="file" id="csvFileInput" accept=".csv" style="display:none;" />
    </label>
    <input id="searchSym" type="text" placeholder="Symbol..." style="width:120px;" />
    <select id="yearFilter"><option value="all">All Years</option></select>
    <select id="outFilter">
      <option value="all">All Outcomes</option>
      <option value="WIN">WIN</option>
      <option value="LOSS">LOSS</option>
      <option value="EOD_EXIT">EOD_EXIT</option>
    </select>
    <button type="button" class="btn" id="prevPageBtn">&larr; Prev</button>
    <span id="pageInfo" style="font-size:12.5px;color:#787b86;">Page 0 / 0</span>
    <button type="button" class="btn" id="nextPageBtn">Next &rarr;</button>
  </div>
  <div class="table-wrap">
    <table id="ledgerTable">
      <thead>
        <tr>
          <th>Symbol</th><th>Date</th><th>Sc</th><th>Dir</th><th>Rev</th>
          <th>Entry</th><th>Exit</th><th>Outcome</th><th>AMB</th><th>PnL Pts</th>
          <th>TO 20D (Cr)</th><th>RVol</th><th>SL %</th><th>RR</th>
        </tr>
      </thead>
      <tbody id="ledgerTbody">
        <tr><td colspan="14" style="text-align:center;color:#787b86;padding:24px;">Click <b>Fetch Local CSV</b> (when served via HTTP) or <b>Select Local CSV File</b> (<code>output/{html.escape(csv_filename)}</code>) to inspect trades on demand.</td></tr>
      </tbody>
    </table>
  </div>

  <div class="h2-row">
    <h2>Yearly Financial Year (FY) Summary — <span id="fyVariantLabel"></span></h2>
    <button type="button" class="cols-btn" data-table="fyTable">Columns &#9662;</button>
  </div>
  <div class="table-wrap r1-wrap">
    <table id="fyTable">
      <thead>
        <tr>
          <th>Financial Year</th><th>Trades</th><th>W : L : EOD</th><th>WR</th><th>AMB</th>
          <th>Gross PnL (&#8377;)</th><th>Zerodha Friction (&#8377;)</th><th>Pre-Tax (&#8377;)</th><th>30% Tax (&#8377;)</th><th>Post-Tax (&#8377;)</th>
        </tr>
      </thead>
      <tbody id="fyTbody"></tbody>
    </table>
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
const PRECOMPUTED = {json.dumps(precomputed)};
let activeVarId = "exp2_rvol";
let rawTrades = [];
let filteredTrades = [];
let curPage = 1;
const PAGE_SIZE = 200;

const fmtINR = (v) => `${{v >= 0 ? "+" : "-"}}&#8377;${{Math.round(Math.abs(v)).toLocaleString("en-IN")}}`;
const clr = (v) => v >= 0 ? "#26a69a" : "#ef5350";

function renderSummaries() {{
  const expTbody = document.getElementById("expTbody");
  expTbody.innerHTML = Object.values(PRECOMPUTED).map((s) => {{
    const wr = s.trades > 0 ? (s.wins / s.trades * 100) : 0;
    const isAct = s.id === activeVarId;
    const rs = isAct ? ' style="background:#1a2639;font-weight:600;"' : "";
    const bs = isAct ? "background:#2962ff;color:#fff;border-color:#4ea1ff;" : "";
    return `<tr${{rs}}><td>${{s.label}}</td><td>${{s.trades.toLocaleString("en-IN")}}</td><td>${{s.wins}} : ${{s.losses}} : ${{s.eods}}</td>` +
      `<td>${{wr.toFixed(1)}}%</td><td>${{s.amb}}</td>` +
      `<td style="color:${{clr(s.gross_rs)}}">${{fmtINR(s.gross_rs)}}</td>` +
      `<td>&#8377;${{Math.round(s.friction_rs).toLocaleString("en-IN")}}</td>` +
      `<td style="color:${{clr(s.pre_tax_rs)}}">${{fmtINR(s.pre_tax_rs)}}</td>` +
      `<td>&#8377;${{Math.round(s.tax_rs).toLocaleString("en-IN")}}</td>` +
      `<td style="color:${{clr(s.post_tax_rs)}};font-weight:700;">${{fmtINR(s.post_tax_rs)}}</td>` +
      `<td><button type="button" class="btn" style="${{bs}}padding:3px 9px;font-size:11px;" onclick="selectVar('${{s.id}}')">${{isAct ? "Active" : "Visualise"}}</button></td></tr>`;
  }}).join("");

  const cur = PRECOMPUTED[activeVarId];
  document.getElementById("expDescBox").innerHTML = `<span style="color:#4ea1ff;font-weight:700;">Selected Experiment:</span> <b>${{cur.label}}</b> &mdash; ${{cur.desc}}`;
  document.getElementById("fyVariantLabel").textContent = cur.label;
  document.getElementById("fyTbody").innerHTML = cur.fy_rows.map((f) => {{
    const wr = f.Trades > 0 ? (f.W / f.Trades * 100) : 0;
    return `<tr><td>${{f.FY}}</td><td>${{f.Trades}}</td><td>${{f.W}} : ${{f.L}} : ${{f.EOD}}</td><td>${{wr.toFixed(1)}}%</td><td>${{f.AMB}}</td>` +
      `<td style="color:${{clr(f.Gross_INR)}}">${{fmtINR(f.Gross_INR)}}</td>` +
      `<td>&#8377;${{Math.round(f.Friction_INR).toLocaleString("en-IN")}}</td>` +
      `<td style="color:${{clr(f.PreTax_INR)}}">${{fmtINR(f.PreTax_INR)}}</td>` +
      `<td>&#8377;${{Math.round(f.Tax_30_INR).toLocaleString("en-IN")}}</td>` +
      `<td style="color:${{clr(f.PostTax_INR)}};font-weight:700;">${{fmtINR(f.PostTax_INR)}}</td></tr>`;
  }}).join("");
}}

window.selectVar = function(vid) {{
  activeVarId = vid;
  renderSummaries();
  if (rawTrades.length > 0) applyLedgerFilters();
}};

function parseCsvText(text) {{
  const lines = text.trim().split(/\\r?\\n/);
  const hdr = lines[0].split(",");
  const idx = Object.fromEntries(hdr.map((h, i) => [h.trim(), i]));
  const parsed = [];
  const years = new Set();
  for (let i = 1; i < lines.length; i++) {{
    const c = lines[i].split(",");
    if (c.length < hdr.length) continue;
    const dt = c[idx.Date];
    years.add(dt.slice(0, 4));
    parsed.push({{
      sym: c[idx.Symbol], date: dt, sc: c[idx.Scenario], dir: c[idx.Direction],
      rev: c[idx.Rev_HHMM], entry: parseFloat(c[idx.Entry_Price]), exit: parseFloat(c[idx.Exit_Price]),
      inEp: parseInt(c[idx.Entry_Epoch], 10), outEp: parseInt(c[idx.Exit_Epoch], 10),
      out: c[idx.Outcome], pts: parseFloat(c[idx.PnL_Pts]), to20: parseFloat(c[idx.TO_20D_Cr]),
      rvol: parseFloat(c[idx.RVol]), slPct: parseFloat(c[idx.SL_Pct]), rr: parseFloat(c[idx.RR]),
      amb: parseInt(c[idx.Is_Amb], 10)
    }});
  }}
  rawTrades = parsed;
  const yf = document.getElementById("yearFilter");
  yf.innerHTML = '<option value="all">All Years</option>' + Array.from(years).sort().map((y) => `<option value="${{y}}">${{y}}</option>`).join("");
  document.getElementById("csvStatus").textContent = `${{rawTrades.length.toLocaleString("en-IN")}} trades loaded`;
  applyLedgerFilters();
}}

function applyLedgerFilters() {{
  if (!rawTrades.length) return;
  const cur = PRECOMPUTED[activeVarId];
  const symQ = document.getElementById("searchSym").value.trim().toUpperCase();
  const yr = document.getElementById("yearFilter").value;
  const outQ = document.getElementById("outFilter").value;
  filteredTrades = rawTrades.filter((r) => {{
    if (cur.varName === "A") {{
      if (!(r.slPct >= 0.0022 && r.rvol >= 1.25 && r.to20 >= 40 && r.rev >= "09:25" && r.sc !== "scenario_1")) return false;
    }} else if (cur.varName === "B") {{
      if (!(r.slPct >= 0.0025 && r.rvol >= 1.50 && r.to20 >= 50 && r.rev >= "09:25" && r.sc !== "scenario_1")) return false;
    }}
    if (symQ && !r.sym.includes(symQ)) return false;
    if (yr !== "all" && !r.date.startsWith(yr)) return false;
    if (outQ !== "all" && r.out !== outQ) return false;
    return true;
  }});
  curPage = 1;
  renderLedgerPage();
}}

function renderLedgerPage() {{
  const totalPages = Math.max(1, Math.ceil(filteredTrades.length / PAGE_SIZE));
  curPage = Math.min(Math.max(1, curPage), totalPages);
  const slice = filteredTrades.slice((curPage - 1) * PAGE_SIZE, curPage * PAGE_SIZE);
  document.getElementById("pageInfo").textContent = `Page ${{curPage}} / ${{totalPages}} (${{filteredTrades.length.toLocaleString("en-IN")}} rows)`;
  document.getElementById("ledgerTbody").innerHTML = slice.map((r) =>
    `<tr><td>${{r.sym}}</td><td>${{r.date}}</td><td>${{r.sc.replace("scenario_","S")}}</td><td>${{r.dir}}</td><td>${{r.rev}}</td>` +
    `<td>${{r.entry.toFixed(2)}}</td><td>${{r.exit.toFixed(2)}}</td><td>${{r.out}}</td><td>${{r.amb ? "AMB" : "-"}}</td>` +
    `<td style="color:${{clr(r.pts)}}">${{r.pts >= 0 ? "+" : ""}}${{r.pts.toFixed(2)}}</td>` +
    `<td>${{r.to20.toFixed(2)}}</td><td>${{r.rvol.toFixed(2)}}</td><td>${{(r.slPct*100).toFixed(2)}}%</td><td>${{r.rr.toFixed(2)}}</td></tr>`
  ).join("") || '<tr><td colspan="14" style="text-align:center;color:#787b86;padding:18px;">No matching trades</td></tr>';
}}

document.getElementById("fetchCsvBtn").addEventListener("click", async () => {{
  try {{
    document.getElementById("csvStatus").textContent = "Fetching CSV...";
    const resp = await fetch("{html.escape(csv_filename)}");
    if (!resp.ok) throw new Error(resp.statusText);
    parseCsvText(await resp.text());
  }} catch (e) {{
    document.getElementById("csvStatus").textContent = "Fetch blocked on file:// — use Select Local CSV File";
  }}
}});
document.getElementById("csvFileInput").addEventListener("change", (ev) => {{
  const file = ev.target.files[0];
  if (!file) return;
  document.getElementById("csvStatus").textContent = "Reading local CSV...";
  const reader = new FileReader();
  reader.onload = () => parseCsvText(reader.result);
  reader.readAsText(file);
}});
["searchSym","yearFilter","outFilter"].forEach((id) => {{
  document.getElementById(id).addEventListener("input", applyLedgerFilters);
  document.getElementById(id).addEventListener("change", applyLedgerFilters);
}});
document.getElementById("prevPageBtn").addEventListener("click", () => {{ curPage--; renderLedgerPage(); }});
document.getElementById("nextPageBtn").addEventListener("click", () => {{ curPage++; renderLedgerPage(); }});

// ColVis
const colVisMenu = document.getElementById("colVisMenu");
const cvList = document.getElementById("cvList");
const colVisStyles = document.getElementById("colVisStyles");
const colsBtns = Array.from(document.querySelectorAll(".cols-btn"));
const hiddenColsByTable = new Map();
let openColVisTable = null;
function applyColVisStyles() {{
  const rules = [];
  for (const btn of colsBtns) {{
    const id = btn.dataset.table, h = hiddenColsByTable.get(id);
    if (h && h.size > 0) {{
      btn.textContent = `Columns (${{h.size}} hidden) ▾`; btn.classList.add("has-hidden");
      for (const c of h) rules.push(`#${{id}} tr > *:nth-child(${{c + 1}}) {{ display: none; }}`);
    }} else {{
      btn.textContent = "Columns ▾"; btn.classList.remove("has-hidden");
    }}
  }}
  colVisStyles.textContent = rules.join("\\n");
}}
function renderColVisList() {{
  if (!openColVisTable) return;
  const ths = Array.from(document.getElementById(openColVisTable).tHead.rows[0].cells);
  const h = hiddenColsByTable.get(openColVisTable) || new Set();
  cvList.innerHTML = "";
  ths.forEach((th, i) => {{
    const lbl = document.createElement("label"); lbl.className = "cf-item";
    const cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = !h.has(i);
    cb.addEventListener("change", () => {{
      let cur = hiddenColsByTable.get(openColVisTable);
      if (!cur) {{ cur = new Set(); hiddenColsByTable.set(openColVisTable, cur); }}
      if (cb.checked) cur.delete(i); else cur.add(i);
      applyColVisStyles();
    }});
    const sp = document.createElement("span"); sp.textContent = th.textContent.trim();
    lbl.appendChild(cb); lbl.appendChild(sp); cvList.appendChild(lbl);
  }});
}}
for (const btn of colsBtns) {{
  btn.addEventListener("click", (ev) => {{
    ev.stopPropagation();
    const id = btn.dataset.table;
    if (openColVisTable === id && colVisMenu.style.display === "flex") {{ colVisMenu.style.display = "none"; openColVisTable = null; return; }}
    openColVisTable = id; renderColVisList();
    const r = btn.getBoundingClientRect(); colVisMenu.style.display = "flex";
    colVisMenu.style.left = `${{Math.min(Math.max(8, r.right - 230), window.innerWidth - 238)}}px`;
    colVisMenu.style.top = `${{Math.min(r.bottom + 4, window.innerHeight - 330)}}px`;
  }});
}}
document.getElementById("cvShowAll").addEventListener("click", () => {{ if (openColVisTable) {{ hiddenColsByTable.set(openColVisTable, new Set()); renderColVisList(); applyColVisStyles(); }} }});
document.getElementById("cvReset").addEventListener("click", () => {{ if (openColVisTable) {{ hiddenColsByTable.set(openColVisTable, new Set()); renderColVisList(); applyColVisStyles(); }} }});
document.addEventListener("click", (ev) => {{ if (colVisMenu.style.display === "flex" && !colVisMenu.contains(ev.target) && !ev.target.classList.contains("cols-btn")) {{ colVisMenu.style.display = "none"; openColVisTable = null; }} }});

renderSummaries();
</script>
</body>
</html>"""
    out_html_path.parent.mkdir(parents=True, exist_ok=True)
    out_html_path.write_text(doc, encoding="utf-8")
    return out_html_path


def main() -> None:
    parser = argparse.ArgumentParser(description="10+ Year Backtest & Monthly-Reset Compounded Zerodha/FY-Tax Simulator.")
    parser.add_argument("--data-root", default=r"C:\Guna\Antigravity\Algo-2\Data")
    parser.add_argument("--start-year", type=int, default=2016)
    parser.add_argument("--end-year", type=int, default=2026)
    parser.add_argument("--eod-time", default="15:10")
    parser.add_argument("--capital", type=float, default=100000.0)
    parser.add_argument("--leverage", type=float, default=4.5)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--out-csv", default=r"output\trade_ledger_10y_2016_2026.csv")
    parser.add_argument("--out-html", default=r"output\trade_ledger_10y_2016_2026.html")
    parser.add_argument("--html-only", action="store_true", help="Build 10Y HTML viewer directly from --out-csv.")
    args = parser.parse_args()

    out_csv = Path(args.out_csv)
    if args.html_only:
        all_rows: list[dict[str, object]] = []
        with out_csv.open("r", encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                all_rows.append(r)
        html_path = _write_10y_html(all_rows, Path(args.out_html), out_csv.name, args.capital, args.leverage)
        print(f"Saved 10Y HTML Viewer: {html_path.resolve()} ({len(all_rows)} CSV rows)")
        return

    t0 = time.perf_counter()
    years = list(range(args.start_year, args.end_year + 1))
    symbols = list_available_symbols(args.data_root)
    tasks = [
        (sym, args.data_root, years, None, True, 0.001, 0.001, args.eod_time)
        for sym in symbols
    ]

    all_rows: list[dict[str, object]] = []
    errors = 0
    done = 0
    total = len(tasks)
    print(f"Starting 10+ year simulation ({args.start_year}-{args.end_year}) across {total} symbols (EOD={args.eod_time})...", flush=True)
    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(_run_symbol_multiyear, t) for t in tasks]
        for fut in as_completed(futures):
            sym, rows, err = fut.result()
            done += 1
            if err is not None:
                errors += 1
            else:
                all_rows.extend(rows)
            elapsed = time.perf_counter() - t0
            rate = done / elapsed if elapsed > 0 else 0.0
            eta_s = (total - done) / rate if rate > 0 else 0.0
            eta_m, eta_rem = divmod(int(eta_s), 60)
            bar_w = 24
            filled_w = int(bar_w * done / total)
            bar = "#" * filled_w + "-" * (bar_w - filled_w)
            print(f"  [{bar}] {done}/{total} ({done/total*100:.1f}%) | {sym} | {elapsed:.1f}s | ETA {eta_m}m{eta_rem:02d}s | rows={len(all_rows)}", flush=True)

    all_rows.sort(key=lambda r: (str(r["Date"]), int(r["Entry_Epoch"]), str(r["Symbol"])))
    out_csv = Path(args.out_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    if all_rows:
        with out_csv.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(all_rows[0].keys()))
            writer.writeheader()
            writer.writerows(all_rows)
    print(f"\nSaved {len(all_rows)} filled trades to {out_csv.resolve()} (errors={errors})", flush=True)

    for label, var_name, rank_key in [
        ("Control (Unfiltered + 1-Slot, Rank RR)", "none", "RR"),
        ("Exp 1: Var A (Moderate) + 1-Slot (Rank RR)", "A", "RR"),
        ("Exp 2: Var B (Strict) + 1-Slot (Rank RR)", "B", "RR"),
        ("Exp 2: Var B (Strict) + 1-Slot (Rank RVol)", "B", "RVol"),
    ]:
        res = simulate_monthly_reset_compounded(all_rows, var_name, rank_key, args.capital, args.leverage)
        wr = (res["wins"] / res["trades"] * 100.0) if res["trades"] else 0.0
        print(f"\n=========================================================================")
        print(f"{label}")
        print(f"  Trades={res['trades']} (W={res['wins']}, L={res['losses']}, EOD={res['eods']}, WR={wr:.1f}%, AMB={res['amb']})")
        print(f"  Gross=Rs.{res['gross_rs']:+,.0f} | Zerodha Friction=Rs.{res['friction_rs']:,.0f} | Pre-Tax=Rs.{res['pre_tax_rs']:+,.0f} | 30% FY Tax=Rs.{res['tax_rs']:,.0f} | Net Post-Tax=Rs.{res['post_tax_rs']:+,.0f}")
        print("  --- Financial Year Summary ---")
        for fy in res["fy_rows"]:
            fwr = (fy["W"] / fy["Trades"] * 100.0) if fy["Trades"] else 0.0
            print(f"  {fy['FY']} | Trades={fy['Trades']:4d} (WR={fwr:4.1f}%) | Gross={fy['Gross_INR']:+9,.0f} | Fric={fy['Friction_INR']:7,.0f} | PreTax={fy['PreTax_INR']:+9,.0f} | Tax30%={fy['Tax_30_INR']:8,.0f} | PostTax={fy['PostTax_INR']:+9,.0f}")

    html_path = _write_10y_html(all_rows, Path(args.out_html), out_csv.name, args.capital, args.leverage)
    print(f"\nSaved 10Y HTML Viewer: {html_path.resolve()}")


if __name__ == "__main__":
    main()
