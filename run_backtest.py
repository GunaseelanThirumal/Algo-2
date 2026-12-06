"""3-month (or custom range) decoupled backtest runner & Trade Ledger HTML builder."""

from __future__ import annotations

import argparse
import csv
import html
import os
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path

from data_loader import list_available_symbols, load_symbol_5m_candles
from execution import ExecutionConfig, IntradayTradeExecutor, TradeOutcome, compute_trade_plan
from htf_sr import Candle, HTFSREngine, HTFSRConfig, SRState
from ttf_reversal import TTFConfig, TTFReversalEngine


def _run_symbol_backtest(
    task: tuple[str, str, int, str, str, str, int | None, bool, float, float]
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
        exec_cfg = ExecutionConfig(entry_offset_pct=entry_offset_pct, sl_offset_pct=sl_offset_pct)

        recent_5m: list[Candle] = []
        last_c: Candle | None = None
        for d in ordered_days:
            if d >= d_start:
                break
            for c in by_day[d]:
                htf_engine.resampler.update(c)
                last_c = c
            recent_5m.extend(by_day[d])
            if len(recent_5m) > 150:
                recent_5m = recent_5m[-150:]

        rows: list[dict[str, object]] = []
        for d in ordered_days:
            if d < d_start or d > d_end:
                continue
            day_candles = by_day[d]
            if last_c is not None:
                htf_eod = htf_engine._compute_state(as_of=last_c.timestamp + timedelta(minutes=5))
            else:
                htf_eod = SRState(as_of=day_candles[0].timestamp)

            ttf = TTFReversalEngine(htf_levels=htf_eod, config=ttf_cfg)
            if recent_5m:
                ttf.seed_history(recent_5m[-150:])
            day_ttf_states = ttf.process_day(day_candles)

            # Take the first valid TTF signal of the day that has valid execution geometry.
            chosen_sig = None
            chosen_plan = None
            for st in day_ttf_states:
                for sig in st.new_signals:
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
                for c in day_candles:
                    if c.timestamp <= chosen_sig.reversal_time:
                        continue
                    rec = ex.on_candle(c)
                    if rec is not None:
                        break
                if rec is None:
                    rec = ex.close_eod(day_candles[-1])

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
                        "Note": rec.note,
                    }
                )

            for c in day_candles:
                htf_engine.resampler.update(c)
                last_c = c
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


def _write_ledger_html(
    rows: list[dict[str, object]],
    ledger_html_path: Path,
    charts_dir: Path,
    title: str,
    entry_pct: float,
    sl_pct: float,
) -> Path:
    wins = sum(1 for r in rows if r["Outcome"] == TradeOutcome.WIN.value)
    losses = sum(1 for r in rows if r["Outcome"] == TradeOutcome.LOSS.value)
    eods = sum(1 for r in rows if r["Outcome"] == TradeOutcome.EOD_EXIT.value)
    unfilled = sum(1 for r in rows if r["Outcome"] == TradeOutcome.UNFILLED.value)
    filled = wins + losses + eods
    win_rate = (wins / filled * 100.0) if filled > 0 else 0.0
    total_pnl_pct = sum(float(r["PnL_Pct"]) for r in rows if r["Outcome"] != TradeOutcome.UNFILLED.value)
    daily_stats, overall_pf, peak_concurrent = _compute_daily_stats(rows)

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
            f"</tr>"
        )

    table_rows = []
    for r in rows:
        sym = str(r["Symbol"])
        out = str(r["Outcome"])
        sc = str(r["Scenario"])
        direction = str(r["Direction"])
        note = str(r.get("Note") or "")
        is_amb = "1" if note in ("same_bar_entry_and_sl", "same_bar_target_and_sl") else "0"
        pnl_pct = float(r["PnL_Pct"])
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
        amb_badge = ' <span style="background:#ff9800;color:#131722;font-size:10px;padding:1px 4px;border-radius:3px;font-weight:700;">AMB</span>' if is_amb == "1" else ""
        table_rows.append(
            f'<tr data-sym="{html.escape(sym)}" data-date="{html.escape(str(r["Date"]))}" '
            f'data-out="{out}" data-sc="{sc}" data-dir="{direction}" '
            f'data-amb="{is_amb}" data-pnl="{pnl_pct:.6f}" data-inep="{in_ep}" data-outep="{out_ep}">'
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
            f'<td style="color:{out_color};font-weight:700;">{out}{amb_badge}</td>'
            f'<td style="color:{out_color};">{pnl_pct:+.2f}%</td>'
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
  .controls {{ display:flex; gap:10px; align-items:center; margin-bottom:14px; flex-wrap:wrap; }}
  input, select {{ background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; padding:7px 10px; border-radius:6px; font-size:13px; }}
  .table-wrap {{ max-height:62vh; overflow:auto; border:1px solid #2a2e39; border-radius:8px; background:#1e222d; margin-bottom:20px; }}
  .daily-wrap {{ max-height:36vh; }}
  table {{ width:100%; border-collapse:separate; border-spacing:0; background:#1e222d; font-size:12.5px; font-variant-numeric:tabular-nums; }}
  th, td {{ padding:7px 9px; border-bottom:1px solid #2a2e39; text-align:right; }}
  th:first-child, td:first-child {{ text-align:left; font-weight:600; }}
  thead th {{ background:#181c27; color:#787b86; font-size:11px; text-transform:uppercase; position:sticky; top:0; z-index:2; border-bottom:1px solid #363a45; }}
  tr:hover td {{ background:#262b38; }}
  a {{ color:#4ea1ff; text-decoration:none; }}
  a:hover {{ text-decoration:underline; }}
</style>
</head>
<body>
  <h1>{html.escape(title)}</h1>
  <div class="sub">Entry offset: {entry_pct*100:.2f}% · SL offset: {sl_pct*100:.2f}% · Click any Symbol to open its chart directly on that trade day with Entry / SL / Target lines</div>
  <div class="kpis">
    <div class="kpi"><div class="kpi-lbl">Total Setups</div><div class="kpi-val" id="kpiTotal">{len(rows)}</div></div>
    <div class="kpi"><div class="kpi-lbl">Filled Trades</div><div class="kpi-val" id="kpiFilled">{filled}</div></div>
    <div class="kpi"><div class="kpi-lbl">Win : Loss</div><div class="kpi-val" id="kpiWL">{wins} : {losses}</div></div>
    <div class="kpi"><div class="kpi-lbl">EOD / Unfilled</div><div class="kpi-val" id="kpiEodUnf">{eods} / {unfilled}</div></div>
    <div class="kpi"><div class="kpi-lbl">Win Rate (Filled)</div><div class="kpi-val" id="kpiWR">{win_rate:.1f}%</div></div>
    <div class="kpi"><div class="kpi-lbl">Profit Factor</div><div class="kpi-val" id="kpiPF">{overall_pf:.2f}</div></div>
    <div class="kpi"><div class="kpi-lbl">Peak Concurrent</div><div class="kpi-val" id="kpiPeak">{peak_concurrent}</div></div>
    <div class="kpi"><div class="kpi-lbl">Sum PnL %</div><div class="kpi-val" id="kpiPnl" style="color:{"#26a69a" if total_pnl_pct>=0 else "#ef5350"};">{total_pnl_pct:+.2f}%</div></div>
  </div>

  <h2>Daily Breakdown (<span id="dailyDayCount">{len(daily_stats)}</span> Trading Days)</h2>
  <div class="table-wrap daily-wrap">
    <table>
      <thead>
        <tr>
          <th>Date</th><th>Trades (Filled)</th><th>Win : Loss</th><th>EOD</th><th>Unfilled</th>
          <th>Win Rate</th><th>Profit Factor</th><th>Overlapping Trades</th><th>Max Concurrent</th><th>Day PnL %</th>
        </tr>
      </thead>
      <tbody id="dailyTbody">
        {"".join(daily_table_rows)}
      </tbody>
    </table>
  </div>

  <h2>Trade Ledger</h2>
  <div class="controls">
    <input id="search" type="text" placeholder="Filter symbol (e.g. 360ONE, ABB)..." />
    <select id="outFilter">
      <option value="all">All Outcomes</option>
      <option value="WIN">WIN ({wins})</option>
      <option value="LOSS">LOSS ({losses})</option>
      <option value="EOD_EXIT">EOD_EXIT ({eods})</option>
      <option value="UNFILLED">UNFILLED ({unfilled})</option>
    </select>
    <select id="scFilter">
      <option value="all">All Scenarios</option>
      <option value="scenario_1">Scenario 1</option>
      <option value="scenario_2">Scenario 2</option>
      <option value="scenario_3">Scenario 3</option>
    </select>
    <select id="dirFilter">
      <option value="all">All Directions</option>
      <option value="SHORT">SHORT</option>
      <option value="LONG">LONG</option>
    </select>
    <label style="display:flex;align-items:center;gap:6px;background:#1e222d;border:1px solid #2a2e39;padding:6px 10px;border-radius:6px;font-size:13px;cursor:pointer;">
      <input id="ambToggle" type="checkbox" checked />
      <span>Show Ambiguity Trades (<span id="ambCount">0</span>)</span>
    </label>
    <span id="shownCount" style="color:#787b86;font-size:13px;">Showing {len(rows)} rows</span>
  </div>
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th>Symbol (Chart)</th><th>Date</th><th>Sc</th><th>Dir</th>
          <th>HTF</th><th>Rev</th><th>Entry</th><th>SL</th><th>Target</th>
          <th>In</th><th>Out</th><th>Exit Px</th><th>Outcome</th><th>PnL %</th>
        </tr>
      </thead>
      <tbody id="tbody">
        {"".join(table_rows)}
      </tbody>
    </table>
  </div>
<script>
const search = document.getElementById("search");
const outFilter = document.getElementById("outFilter");
const scFilter = document.getElementById("scFilter");
const dirFilter = document.getElementById("dirFilter");
const ambToggle = document.getElementById("ambToggle");
const ambCountEl = document.getElementById("ambCount");
const tbody = document.getElementById("tbody");
const dailyTbody = document.getElementById("dailyTbody");
const shownCount = document.getElementById("shownCount");

const allRows = Array.from(tbody.rows);
ambCountEl.textContent = String(allRows.filter((tr) => tr.dataset.amb === "1").length);

function recalcStats(activeRows) {{
  let wins = 0, losses = 0, eods = 0, unfilled = 0;
  let grossWin = 0, grossLoss = 0, totalPnl = 0;
  const byDay = new Map();

  for (const tr of activeRows) {{
    const d = tr.dataset.date;
    const out = tr.dataset.out;
    const pnl = parseFloat(tr.dataset.pnl || "0");
    if (!byDay.has(d)) byDay.set(d, []);
    byDay.get(d).push(tr);

    if (out === "WIN") wins++;
    else if (out === "LOSS") losses++;
    else if (out === "EOD_EXIT") eods++;
    else if (out === "UNFILLED") unfilled++;

    if (out !== "UNFILLED") {{
      totalPnl += pnl;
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
    let dw = 0, dl = 0, de = 0, du = 0, dgw = 0, dgl = 0, dpnl = 0;
    const intervals = [];
    const events = [];
    for (const tr of dRows) {{
      const out = tr.dataset.out;
      const pnl = parseFloat(tr.dataset.pnl || "0");
      if (out === "WIN") dw++;
      else if (out === "LOSS") dl++;
      else if (out === "EOD_EXIT") de++;
      else if (out === "UNFILLED") du++;
      if (out !== "UNFILLED") {{
        dpnl += pnl;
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
    dailyHtml.push(
      `<tr><td>${{d}}</td><td>${{dFilled}}</td><td>${{dw}} : ${{dl}}</td><td>${{de}}</td><td>${{du}}</td>` +
      `<td>${{dWr.toFixed(1)}}%</td><td>${{dPf}}</td><td>${{overlapCnt}}</td><td>${{maxC}}</td>` +
      `<td style="color:${{dColor}};font-weight:600;">${{dpnl >= 0 ? "+" : ""}}${{dpnl.toFixed(2)}}%</td></tr>`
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
  document.getElementById("dailyDayCount").textContent = String(sortedDates.length);
  dailyTbody.innerHTML = dailyHtml.join("");

  outFilter.options[1].textContent = `WIN (${{wins}})`;
  outFilter.options[2].textContent = `LOSS (${{losses}})`;
  outFilter.options[3].textContent = `EOD_EXIT (${{eods}})`;
  outFilter.options[4].textContent = `UNFILLED (${{unfilled}})`;
}}

function applyFilter() {{
  const q = search.value.trim().toUpperCase();
  const out = outFilter.value;
  const sc = scFilter.value;
  const dir = dirFilter.value;
  const includeAmb = ambToggle.checked;

  const statsRows = [];
  let visible = 0;
  for (const tr of allRows) {{
    const okAmb = includeAmb || tr.dataset.amb === "0";
    if (!okAmb) {{
      tr.style.display = "none";
      continue;
    }}
    statsRows.push(tr);
    const okSym = !q || tr.dataset.sym.includes(q);
    const okOut = out === "all" || tr.dataset.out === out;
    const okSc = sc === "all" || tr.dataset.sc === sc;
    const okDir = dir === "all" || tr.dataset.dir === dir;
    const show = okSym && okOut && okSc && okDir;
    tr.style.display = show ? "" : "none";
    if (show) visible++;
  }}
  recalcStats(statsRows);
  shownCount.textContent = `Showing ${{visible}} rows`;
}}
[search, outFilter, scFilter, dirFilter, ambToggle].forEach((el) => el.addEventListener("input", applyFilter));
[outFilter, scFilter, dirFilter, ambToggle].forEach((el) => el.addEventListener("change", applyFilter));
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
    parser.add_argument("--out-csv", default=r"output\trade_ledger_2026_Jan_Mar.csv")
    parser.add_argument("--out-html", default=r"output\trade_ledger_2026_Jan_Mar.html")
    parser.add_argument("--charts-dir", default=r"charts\ttf_2026_Jan_Mar")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    t0 = time.perf_counter()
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
