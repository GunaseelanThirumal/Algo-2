"""Build an interactive dark-theme HTML Trade Ledger for BOF_Pure (SSRN-5851462).

Matches the layout, palette, KPI strip, interactive filters, live Zerodha MIS
friction/tax calculator, max-slot simulator, daily/monthly summary tables,
per-column filter dropdowns, and CSV download of output/trade_ledger_2026_Jan_Mar.html.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
from pathlib import Path


def _load_trades(csv_path: Path) -> list[dict]:
    rows: list[dict] = []
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for r in reader:
            entry_dt = r["entry_time"]
            exit_dt = r["exit_time"]
            trade_date = entry_dt[:10]
            rows.append(
                {
                    "symbol": r["symbol"],
                    "direction": r["direction"],
                    "zone_id": r["zone_id"],
                    "vrz_low": float(r["vrz_low"]),
                    "vrz_high": float(r["vrz_high"]),
                    "breakout_time": r["breakout_bar_time"][:16].replace("T", " "),
                    "failure_time": r["failure_bar_time"][:16].replace("T", " "),
                    "entry_time": entry_dt[:16].replace("T", " "),
                    "exit_time": exit_dt[:16].replace("T", " ") if exit_dt else "",
                    "trade_date": trade_date,
                    "month": trade_date[:7],
                    "entry_hhmm": entry_dt[11:16],
                    "exit_hhmm": exit_dt[11:16] if exit_dt else "",
                    "entry_price": float(r["entry_price"]),
                    "sl_price": float(r["sl_price"]),
                    "target_price": float(r["target_price"]),
                    "risk_per_share": float(r["risk_per_share"]),
                    "risk_pct": (float(r["risk_per_share"]) / float(r["entry_price"]) * 100.0)
                    if float(r["entry_price"]) > 0
                    else 0.0,
                    "quantity": int(r["quantity"]),
                    "exit_price": float(r["exit_price"]) if r["exit_price"] else 0.0,
                    "exit_reason": r["exit_reason"],
                    "pnl": float(r["pnl"]),
                    "r_multiple": float(r["r_multiple"]),
                    "same_bar_conflict": r["same_bar_conflict"].strip().lower() == "true",
                    "bem_points": float(r["bem_points"]),
                    "bem_pct": float(r["bem_pct"]) * 100.0,
                    "bem_vrz_ratio": float(r["bem_vrz_ratio"]),
                    "bo_body_ratio": float(r["breakout_body_ratio"]) * 100.0,
                    "bo_wick_ratio": float(r["breakout_wick_ratio"]) * 100.0,
                    "fail_body_ratio": float(r["failure_body_ratio"]) * 100.0,
                    "fail_wick_ratio": float(r["failure_wick_ratio"]) * 100.0,
                    "trend_state": r["trend_state"],
                }
            )
    rows.sort(key=lambda x: (x["entry_time"], x["symbol"]))
    return rows


def build_html(
    trades: list[dict],
    *,
    title: str,
    start: str,
    end: str,
    subtitle: str,
    out_path: Path,
) -> None:
    data_json = json.dumps(trades, separators=(",", ":"))
    safe_title = html.escape(title)
    safe_sub = html.escape(subtitle)
    total_count = len(trades)

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>{safe_title} ({total_count} Trades)</title>
<style>
  body {{ background:#131722; color:#d1d4dc; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; margin:0; padding:20px; }}
  h1 {{ font-size:20px; margin:0 0 4px 0; color:#fff; }}
  h2 {{ font-size:15px; margin:18px 0 10px 0; color:#fff; }}
  .sub {{ color:#787b86; font-size:12px; margin-bottom:14px; }}
  .summary-box {{ background:#181c27; border:1px solid #2a2e39; border-left:4px solid #2962ff; border-radius:6px; padding:10px 14px; margin-bottom:16px; font-size:12.5px; line-height:1.5; }}
  .summary-box b {{ color:#fff; }}
  .kpis {{ display:flex; gap:10px; flex-wrap:wrap; margin-bottom:16px; }}
  .kpi {{ background:#1e222d; border:1px solid #2a2e39; border-radius:6px; padding:10px 14px; min-width:120px; }}
  .kpi-lbl {{ font-size:10.5px; color:#787b86; text-transform:uppercase; letter-spacing:0.3px; }}
  .kpi-val {{ font-size:18px; font-weight:700; color:#fff; margin-top:2px; font-variant-numeric:tabular-nums; }}
  .kpi-sub {{ font-size:11px; color:#787b86; margin-top:3px; font-variant-numeric:tabular-nums; min-height:14px; }}
  .controls {{ display:flex; gap:8px; align-items:center; margin-bottom:12px; flex-wrap:wrap; }}
  .toggle-pill {{ display:flex; align-items:center; gap:6px; background:#1e222d; border:1px solid #2a2e39; padding:6px 10px; border-radius:6px; font-size:12.5px; cursor:pointer; user-select:none; }}
  input, select {{ background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; padding:6px 9px; border-radius:6px; font-size:12.5px; }}
  .reset-btn {{ background:#262b38; color:#d1d4dc; border:1px solid #363a45; padding:6px 12px; border-radius:6px; font-size:12.5px; cursor:pointer; }}
  .reset-btn:hover {{ background:#323848; color:#fff; }}
  .download-btn {{ background:#1b4d3e; color:#e0f2f1; border:1px solid #26a69a; padding:6px 12px; border-radius:6px; font-size:12.5px; font-weight:600; cursor:pointer; }}
  .download-btn:hover {{ background:#22634f; color:#fff; }}
  .table-wrap {{ max-height:62vh; overflow:auto; border:1px solid #2a2e39; border-radius:8px; background:#1e222d; margin-bottom:16px; }}
  .daily-wrap {{ max-height:36vh; }}
  .compact-wrap {{ max-height:none; }}
  table {{ width:100%; border-collapse:separate; border-spacing:0; background:#1e222d; font-size:12px; font-variant-numeric:tabular-nums; }}
  th, td {{ padding:6px 8px; border-bottom:1px solid #2a2e39; text-align:right; white-space:nowrap; }}
  th:first-child, td:first-child {{ text-align:left; font-weight:600; }}
  thead {{ position:sticky; top:0; z-index:3; }}
  thead th {{ background:#181c27; color:#787b86; font-size:10.5px; text-transform:uppercase; border-bottom:1px solid #363a45; cursor:pointer; user-select:none; }}
  thead th:hover {{ color:#fff; }}
  thead tr.filter-row th {{ background:#131722; padding:4px; border-bottom:1px solid #363a45; cursor:default; }}
  .cf-input {{ width:100%; min-width:48px; box-sizing:border-box; padding:3px 5px; font-size:11px; background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; border-radius:4px; }}
  tr:hover td {{ background:#262b38; }}
  .pos {{ color:#26a69a; }}
  .neg {{ color:#ef5350; }}
  .warn {{ color:#f5c542; }}
  .badge {{ display:inline-block; padding:1px 6px; border-radius:4px; font-size:10.5px; font-weight:700; }}
  a {{ color:#4ea1ff; text-decoration:none; }}
  a:hover {{ text-decoration:underline; }}
  .b-long {{ background:#1b4d3e; color:#26a69a; }}
  .b-short {{ background:#4a2026; color:#ef5350; }}
  .b-tgt {{ background:#1b4d3e; color:#26a69a; }}
  .b-sl {{ background:#4a2026; color:#ef5350; }}
  .b-eod {{ background:#363a45; color:#d1d4dc; }}
  .h2-row {{ display:flex; align-items:center; justify-content:space-between; margin:16px 0 8px 0; }}
  .h2-row h2 {{ margin:0; }}
  .pager {{ display:flex; align-items:center; gap:8px; margin:8px 0 16px 0; font-size:12.5px; color:#787b86; }}
  .cols-btn {{ background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; border-radius:5px; padding:3px 9px; font-size:11.5px; cursor:pointer; }}
  .cols-btn:hover {{ border-color:#4ea1ff; color:#fff; }}
  .cols-menu {{ position:fixed; z-index:9999; background:#1e222d; border:1px solid #363a45; border-radius:8px; box-shadow:0 8px 24px rgba(0,0,0,0.55); padding:8px; display:none; max-height:320px; overflow-y:auto; min-width:190px; }}
  .cols-menu label {{ display:flex; align-items:center; gap:6px; padding:3px 4px; font-size:12px; cursor:pointer; color:#d1d4dc; }}
  .cols-menu label:hover {{ background:#262b38; }}
  .preset-row {{ display:flex; gap:8px; flex-wrap:wrap; margin-bottom:12px; }}
  .preset-btn {{ background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; border-radius:6px; padding:5px 10px; font-size:12px; cursor:pointer; }}
  .preset-btn.active {{ border-color:#2962ff; background:#1a2639; color:#fff; font-weight:600; }}
</style>
</head>
<body>
  <h1>{safe_title}</h1>
  <div class="sub">{safe_sub}</div>

  <div class="summary-box" id="expDescBox">
    <b>Strategy Summary (Pure SSRN-5851462 BOF):</b> Indicator-free 2-timeframe Breakout Failure model using <b>30m 5-candle V-shaped VRZ pivots</b> (confirmed strictly after bar t+2 closes) and <b>5m closed-bar signals</b>.
    A fresh breakout must <i>close</i> outside the active VRZ band (wicks ignored); the <i>very next</i> 5m candle must close back inside the VRZ and break the breakout candle's extreme (Short &lt; L<sub>t</sub>, Long &gt; H<sub>t</sub>).
    Entries fill at the <b>next 5m bar open</b> (zero lookahead), Stop-Loss sits at the <b>failure candle extreme</b> (never widened, SL-first on same-bar conflict), Target is fixed <b>3R</b>, max <b>1 BOF per VRZ per side</b>, and EOD cutoff/square-off is <b>15:10 IST</b>.
  </div>

  <div class="kpis">
    <div class="kpi"><div class="kpi-lbl">Trades</div><div class="kpi-val" id="kpiTotal">0</div><div class="kpi-sub" id="kpiTotalSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Win : Loss</div><div class="kpi-val" id="kpiWL">0 : 0</div><div class="kpi-sub" id="kpiWLSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">EOD Exits</div><div class="kpi-val" id="kpiEod">0</div><div class="kpi-sub" id="kpiEodSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Win Rate</div><div class="kpi-val" id="kpiWR">0.0%</div><div class="kpi-sub" id="kpiWRSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Expectancy (3R)</div><div class="kpi-val" id="kpiExp">0.00R</div><div class="kpi-sub" id="kpiExpSub">Realized: 0.00R</div></div>
    <div class="kpi"><div class="kpi-lbl">Profit Factor</div><div class="kpi-val" id="kpiPF">0.00</div><div class="kpi-sub" id="kpiPFSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Peak Concurrent</div><div class="kpi-val" id="kpiPeak">0</div><div class="kpi-sub" id="kpiPeakSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Gross PnL (&#8377;)</div><div class="kpi-val" id="kpiPnlRs">&#8377;0</div><div class="kpi-sub" id="kpiPnlRsSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Zerodha Friction</div><div class="kpi-val" id="kpiFricRs" style="color:#f5c542;">&#8377;0</div><div class="kpi-sub">MIS + STT + Taxes</div></div>
    <div class="kpi"><div class="kpi-lbl">Net Post-Tax (&#8377;)</div><div class="kpi-val" id="kpiPostTaxRs">&#8377;0</div><div class="kpi-sub" id="kpiPostTaxSub"></div></div>
  </div>

  <div class="preset-row" id="presetRow">
    <button type="button" class="preset-btn active" data-preset="baseline">Baseline (All Pure BOF Trades)</button>
    <button type="button" class="preset-btn" data-preset="small_bem">Small BEM (&le; 0.30%)</button>
    <button type="button" class="preset-btn" data-preset="clean_body">Clean Body (BOF Wick &le; 40%)</button>
    <button type="button" class="preset-btn" data-preset="trend_aligned">Regime-Aligned Only (Sec. 17.1)</button>
    <button type="button" class="preset-btn" data-preset="slot1">1-Slot Non-Overlapping</button>
  </div>

  <div class="h2-row"><h2>Monthly Summary</h2></div>
  <div class="table-wrap compact-wrap">
    <table id="monthTable">
      <thead>
        <tr>
          <th>Month</th><th>Trades</th><th>W : L : EOD</th><th>Win Rate</th><th>Avg R</th><th>PF</th>
          <th>Gross PnL (&#8377;)</th><th>Friction (&#8377;)</th><th>Post-Tax (&#8377;)</th>
        </tr>
      </thead>
      <tbody id="monthTbody"></tbody>
    </table>
  </div>

  <div class="h2-row"><h2>Daily Summary</h2></div>
  <div class="table-wrap daily-wrap">
    <table id="dailyTable">
      <thead>
        <tr>
          <th>Date</th><th>Trades</th><th>W : L : EOD</th><th>Win Rate</th><th>Avg R</th>
          <th>Gross PnL (&#8377;)</th><th>Friction (&#8377;)</th><th>Post-Tax (&#8377;)</th>
        </tr>
      </thead>
      <tbody id="dailyTbody"></tbody>
    </table>
  </div>

  <div class="h2-row">
    <h2>Trade Ledger</h2>
    <button type="button" class="cols-btn" id="colsBtn">Columns &#9662;</button>
  </div>

  <div class="controls">
    <input id="search" type="text" placeholder="Filter symbol..." />
    <select id="dirFilter">
      <option value="ALL">All Directions</option>
      <option value="LONG">LONG only</option>
      <option value="SHORT">SHORT only</option>
    </select>
    <select id="reasonFilter">
      <option value="ALL">All Exits</option>
      <option value="TARGET">TARGET</option>
      <option value="SL">SL</option>
      <option value="EOD">EOD</option>
    </select>
    <select id="trendFilter">
      <option value="ALL">All Regimes</option>
      <option value="ALIGNED">Trend-Aligned</option>
      <option value="UPTREND">UPTREND</option>
      <option value="DOWNTREND">DOWNTREND</option>
      <option value="RANGING">RANGING</option>
    </select>
    <label class="toggle-pill">
      <input id="conflictToggle" type="checkbox" checked />
      <span>Include Same-Bar Conflicts (<span id="conflictCount">0</span>)</span>
    </label>
    <label class="toggle-pill">
      <input id="minPxToggle" type="checkbox" />
      <span>Price &ge; &#8377;</span>
      <input id="minPxInput" type="number" value="100" min="0" step="10" style="width:58px;padding:2px 4px;font-size:11.5px;" />
    </label>
    <label class="toggle-pill">
      <span>Max BEM %</span>
      <input id="maxBemInput" type="number" placeholder="Any" min="0" step="0.05" style="width:58px;padding:2px 4px;font-size:11.5px;" />
    </label>
    <label class="toggle-pill">
      <span>Max BOF Wick %</span>
      <input id="maxWickInput" type="number" placeholder="Any" min="0" max="100" step="5" style="width:54px;padding:2px 4px;font-size:11.5px;" />
    </label>
    <label class="toggle-pill">
      <span>Sizing:</span>
      <select id="sizeMode" style="padding:2px 4px;font-size:11.5px;">
        <option value="paper">Fixed Risk (&#8377;)</option>
        <option value="capital">Cap &times; Lev</option>
      </select>
      <input id="riskInput" type="number" value="1000" min="100" step="100" style="width:68px;padding:2px 4px;font-size:11.5px;" title="Fixed risk per trade (Rs)" />
    </label>
    <label class="toggle-pill" id="capPill" style="display:none;">
      <span>Cap &#8377;</span>
      <input id="capInput" type="number" value="100000" min="1000" step="10000" style="width:76px;padding:2px 4px;font-size:11.5px;" />
      <span>&times;</span>
      <input id="levInput" type="number" value="4.5" min="1" max="20" step="0.5" style="width:46px;padding:2px 4px;font-size:11.5px;" />
    </label>
    <label class="toggle-pill">
      <span>Max Slots:</span>
      <input id="slotsInput" type="number" value="0" min="0" step="1" style="width:46px;padding:2px 4px;font-size:11.5px;" title="0 = unlimited" />
    </label>
    <button type="button" class="reset-btn" id="resetBtn">Reset</button>
    <button type="button" class="download-btn" id="downloadBtn">Download CSV</button>
  </div>

  <div class="pager">
    <button type="button" class="reset-btn" id="prevPage">&laquo; Prev</button>
    <span id="pageInfo">Page 1</span>
    <button type="button" class="reset-btn" id="nextPage">Next &raquo;</button>
    <select id="pageSize">
      <option value="200">200 / page</option>
      <option value="500">500 / page</option>
      <option value="1000">1000 / page</option>
      <option value="0">Show All</option>
    </select>
  </div>

  <div class="table-wrap">
    <table id="ledgerTable">
      <thead id="ledgerThead"></thead>
      <tbody id="ledgerTbody"></tbody>
    </table>
  </div>

  <div class="cols-menu" id="colsMenu"></div>

<script>
const RAW = {data_json};
const START = {json.dumps(start)};
const END = {json.dumps(end)};

const COLS = [
  {{ key: "symbol", label: "Symbol", type: "str", visible: true }},
  {{ key: "trade_date", label: "Date", type: "str", visible: true }},
  {{ key: "direction", label: "Dir", type: "str", visible: true }},
  {{ key: "zone_id", label: "VRZ ID", type: "str", visible: true }},
  {{ key: "vrz_low", label: "VRZ Low", type: "num", visible: true, dec: 2 }},
  {{ key: "vrz_high", label: "VRZ High", type: "num", visible: true, dec: 2 }},
  {{ key: "breakout_time", label: "BO Time", type: "str", visible: false }},
  {{ key: "failure_time", label: "Fail Time", type: "str", visible: false }},
  {{ key: "entry_hhmm", label: "Entry", type: "str", visible: true }},
  {{ key: "exit_hhmm", label: "Exit", type: "str", visible: true }},
  {{ key: "entry_price", label: "Entry Px", type: "num", visible: true, dec: 2 }},
  {{ key: "sl_price", label: "SL Px", type: "num", visible: true, dec: 2 }},
  {{ key: "target_price", label: "Tgt (3R)", type: "num", visible: true, dec: 2 }},
  {{ key: "exit_price", label: "Exit Px", type: "num", visible: true, dec: 2 }},
  {{ key: "risk_pct", label: "Risk %", type: "num", visible: true, dec: 2 }},
  {{ key: "eff_qty", label: "Qty", type: "int", visible: true }},
  {{ key: "exit_reason", label: "Reason", type: "str", visible: true }},
  {{ key: "eff_pnl", label: "Gross PnL", type: "inr", visible: true }},
  {{ key: "eff_fric", label: "Friction", type: "inr", visible: true }},
  {{ key: "eff_net", label: "Post-Tax", type: "inr", visible: true }},
  {{ key: "r_multiple", label: "R Mult", type: "num", visible: true, dec: 2 }},
  {{ key: "bem_pct", label: "BEM %", type: "num", visible: true, dec: 3 }},
  {{ key: "bo_wick_ratio", label: "BO Wick%", type: "num", visible: false, dec: 1 }},
  {{ key: "fail_wick_ratio", label: "Fail Wick%", type: "num", visible: true, dec: 1 }},
  {{ key: "fail_body_ratio", label: "Fail Body%", type: "num", visible: false, dec: 1 }},
  {{ key: "trend_state", label: "Regime", type: "str", visible: true }},
  {{ key: "same_bar_conflict", label: "AMB", type: "bool", visible: true }},
];

const PRESET_DESC = {{
  baseline: `<b>Baseline (Pure SSRN-5851462 BOF):</b> All closed trades using strict 30m 5-bar V-shape VRZ pivots, fresh 5m close breakout (wicks ignored), immediate next-bar failure back inside VRZ breaking breakout candle's extreme, fixed 3R target, SL at failure candle extreme, 1 BOF per VRZ per side, and 15:10 IST EOD cutoff.`,
  small_bem: `<b>Small BEM Filter (&le; 0.30%):</b> Tests the paper's Sec. 10.5 / 12.3 guideline that smaller breakout extensions past the VRZ boundary reflect weaker conviction and higher failure probability.`,
  clean_body: `<b>Clean Body Filter (BOF Wick &le; 40%):</b> Tests the paper's Sec. 10.6 guideline preferring clean body closes on the failure candle without long noisy wicks.`,
  trend_aligned: `<b>Regime-Aligned Only (Sec. 17.1):</b> Keeps only Long BOFs in UPTREND, Short BOFs in DOWNTREND, and all BOFs in RANGING markets (30m HH/HL vs LH/LL structure).`,
  slot1: `<b>1-Slot Non-Overlapping:</b> Chronological single-position execution across the entire market (max 1 open trade at a time).`,
}};

let sortCol = "entry_time";
let sortAsc = true;
let colFilters = {{}};
let currentPage = 1;
let lastFiltered = [];

const fmtInr = (v) => (v < 0 ? "-₹" : "₹") + Math.abs(v).toLocaleString("en-IN", {{ maximumFractionDigits: 0 }});
const fmtNum = (v, d = 2) => Number(v).toFixed(d);

// Zerodha MIS Equity Intraday charges (both legs)
function zerodhaFriction(entryPx, exitPx, qty) {{
  const buyVal = entryPx * qty;
  const sellVal = exitPx * qty;
  const turnover = buyVal + sellVal;
  const brok = Math.min(20, buyVal * 0.0003) + Math.min(20, sellVal * 0.0003);
  const stt = sellVal * 0.00025;
  const exch = turnover * 0.0000297;
  const sebi = turnover * 0.000001;
  const stamp = buyVal * 0.00003;
  const gst = (brok + exch + sebi) * 0.18;
  return brok + stt + exch + sebi + stamp + gst;
}}

function isTrendAligned(t) {{
  if (t.trend_state === "RANGING") return true;
  if (t.trend_state === "UPTREND" && t.direction === "LONG") return true;
  if (t.trend_state === "DOWNTREND" && t.direction === "SHORT") return true;
  return false;
}}

function computeFiltered() {{
  const q = document.getElementById("search").value.trim().toUpperCase();
  const dir = document.getElementById("dirFilter").value;
  const reason = document.getElementById("reasonFilter").value;
  const trend = document.getElementById("trendFilter").value;
  const showAmb = document.getElementById("conflictToggle").checked;
  const useMinPx = document.getElementById("minPxToggle").checked;
  const minPx = parseFloat(document.getElementById("minPxInput").value) || 0;
  const maxBemRaw = document.getElementById("maxBemInput").value.trim();
  const maxBem = maxBemRaw === "" ? null : parseFloat(maxBemRaw);
  const maxWickRaw = document.getElementById("maxWickInput").value.trim();
  const maxWick = maxWickRaw === "" ? null : parseFloat(maxWickRaw);
  const sizeMode = document.getElementById("sizeMode").value;
  const fixedRisk = Math.max(1, parseFloat(document.getElementById("riskInput").value) || 1000);
  const cap = Math.max(1000, parseFloat(document.getElementById("capInput").value) || 100000);
  const lev = Math.max(1, parseFloat(document.getElementById("levInput").value) || 4.5);
  const maxSlots = Math.max(0, parseInt(document.getElementById("slotsInput").value, 10) || 0);

  let ambTotal = 0;
  let arr = [];
  for (const r of RAW) {{
    if (r.same_bar_conflict) ambTotal++;
    if (q && !r.symbol.includes(q)) continue;
    if (dir !== "ALL" && r.direction !== dir) continue;
    if (reason !== "ALL" && r.exit_reason !== reason) continue;
    if (trend === "ALIGNED" && !isTrendAligned(r)) continue;
    if (trend !== "ALL" && trend !== "ALIGNED" && r.trend_state !== trend) continue;
    if (!showAmb && r.same_bar_conflict) continue;
    if (useMinPx && r.entry_price < minPx) continue;
    if (maxBem !== null && r.bem_pct > maxBem) continue;
    if (maxWick !== null && r.fail_wick_ratio > maxWick) continue;

    // Sizing
    let effQty = r.quantity;
    if (sizeMode === "paper") {{
      effQty = r.risk_per_share > 0 ? Math.floor(fixedRisk / r.risk_per_share) : 0;
    }} else {{
      effQty = r.entry_price > 0 ? Math.floor((cap * lev) / r.entry_price) : 0;
    }}
    if (effQty <= 0) continue;

    const rawMove = r.direction === "LONG" ? (r.exit_price - r.entry_price) : (r.entry_price - r.exit_price);
    const effPnl = rawMove * effQty;
    const effFric = zerodhaFriction(r.entry_price, r.exit_price, effQty);
    const effNet = effPnl - effFric;

    const item = Object.assign({{}}, r, {{ eff_qty: effQty, eff_pnl: effPnl, eff_fric: effFric, eff_net: effNet }});

    // Per-column inline text filter
    let colOk = true;
    for (const [k, val] of Object.entries(colFilters)) {{
      if (!val) continue;
      if (!String(item[k]).toUpperCase().includes(val.toUpperCase())) {{
        colOk = false;
        break;
      }}
    }}
    if (!colOk) continue;
    arr.push(item);
  }}
  document.getElementById("conflictCount").textContent = ambTotal;

  // Apply non-overlapping slot limit chronologically if maxSlots > 0
  if (maxSlots > 0) {{
    arr.sort((a, b) => a.entry_time.localeCompare(b.entry_time) || a.symbol.localeCompare(b.symbol));
    const activeExits = [];
    const kept = [];
    for (const t of arr) {{
      for (let i = activeExits.length - 1; i >= 0; i--) {{
        if (activeExits[i] <= t.entry_time) activeExits.splice(i, 1);
      }}
      if (activeExits.length < maxSlots) {{
        activeExits.push(t.exit_time || "9999-99-99 99:99");
        kept.push(t);
      }}
    }}
    arr = kept;
  }}

  return arr;
}}

function peakConcurrent(trades) {{
  const events = [];
  for (const t of trades) {{
    events.push([t.entry_time, 1]);
    if (t.exit_time) events.push([t.exit_time, -1]);
  }}
  events.sort((a, b) => a[0].localeCompare(b[0]) || a[1] - b[1]);
  let cur = 0, peak = 0;
  for (const [, d] of events) {{
    cur += d;
    if (cur > peak) peak = cur;
  }}
  return peak;
}}

function renderSummaryTables(trades) {{
  const byMonth = {{}}, byDay = {{}};
  for (const t of trades) {{
    for (const [map, key] of [[byMonth, t.month], [byDay, t.trade_date]]) {{
      if (!map[key]) map[key] = {{ n:0, w:0, l:0, eod:0, rSum:0, gp:0, gl:0, pnl:0, fric:0, net:0 }};
      const b = map[key];
      b.n++;
      if (t.eff_pnl > 0) {{ b.w++; b.gp += t.eff_pnl; }}
      else {{ b.l++; b.gl += Math.abs(t.eff_pnl); }}
      if (t.exit_reason === "EOD") b.eod++;
      b.rSum += t.r_multiple;
      b.pnl += t.eff_pnl;
      b.fric += t.eff_fric;
      b.net += t.eff_net;
    }}
  }}

  const mHtml = Object.keys(byMonth).sort().map(k => {{
    const b = byMonth[k];
    const pf = b.gl > 0 ? (b.gp / b.gl).toFixed(2) : (b.gp > 0 ? "Inf" : "0.00");
    return `<tr>
      <td>${{k}}</td><td>${{b.n}}</td><td>${{b.w}} : ${{b.l}} : ${{b.eod}}</td>
      <td>${{(b.w / b.n * 100).toFixed(1)}}%</td>
      <td class="${{b.rSum >= 0 ? 'pos' : 'neg'}}">${{(b.rSum / b.n).toFixed(3)}}R</td>
      <td>${{pf}}</td>
      <td class="${{b.pnl >= 0 ? 'pos' : 'neg'}}">${{fmtInr(b.pnl)}}</td>
      <td class="warn">${{fmtInr(b.fric)}}</td>
      <td class="${{b.net >= 0 ? 'pos' : 'neg'}}">${{fmtInr(b.net)}}</td>
    </tr>`;
  }}).join("");
  document.getElementById("monthTbody").innerHTML = mHtml || `<tr><td colspan="9" style="text-align:center;color:#787b86;">No trades</td></tr>`;

  const dHtml = Object.keys(byDay).sort().map(k => {{
    const b = byDay[k];
    return `<tr>
      <td>${{k}}</td><td>${{b.n}}</td><td>${{b.w}} : ${{b.l}} : ${{b.eod}}</td>
      <td>${{(b.w / b.n * 100).toFixed(1)}}%</td>
      <td class="${{b.rSum >= 0 ? 'pos' : 'neg'}}">${{(b.rSum / b.n).toFixed(3)}}R</td>
      <td class="${{b.pnl >= 0 ? 'pos' : 'neg'}}">${{fmtInr(b.pnl)}}</td>
      <td class="warn">${{fmtInr(b.fric)}}</td>
      <td class="${{b.net >= 0 ? 'pos' : 'neg'}}">${{fmtInr(b.net)}}</td>
    </tr>`;
  }}).join("");
  document.getElementById("dailyTbody").innerHTML = dHtml || `<tr><td colspan="8" style="text-align:center;color:#787b86;">No trades</td></tr>`;
}}

function renderHeader() {{
  const vis = COLS.filter(c => c.visible);
  const hRow = `<tr>` + vis.map(c => {{
    const arrow = sortCol === c.key ? (sortAsc ? " ▲" : " ▼") : "";
    return `<th data-sort="${{c.key}}">${{c.label}}${{arrow}}</th>`;
  }}).join("") + `</tr>`;
  const fRow = `<tr class="filter-row">` + vis.map(c => {{
    const val = colFilters[c.key] || "";
    return `<th><input class="cf-input" data-col="${{c.key}}" value="${{val}}" placeholder="…" /></th>`;
  }}).join("") + `</tr>`;
  document.getElementById("ledgerThead").innerHTML = hRow + fRow;

  document.querySelectorAll("#ledgerThead th[data-sort]").forEach(th => {{
    th.onclick = () => {{
      const k = th.dataset.sort;
      if (sortCol === k) sortAsc = !sortAsc;
      else {{ sortCol = k; sortAsc = true; }}
      renderTableOnly();
    }};
  }});
  document.querySelectorAll("#ledgerThead .cf-input").forEach(inp => {{
    inp.oninput = () => {{
      colFilters[inp.dataset.col] = inp.value;
      currentPage = 1;
      renderAll();
    }};
  }});
}}

function renderTableOnly() {{
  const vis = COLS.filter(c => c.visible);
  const sorted = [...lastFiltered].sort((a, b) => {{
    const av = a[sortCol], bv = b[sortCol];
    if (typeof av === "number" && typeof bv === "number") return sortAsc ? av - bv : bv - av;
    return sortAsc ? String(av).localeCompare(String(bv)) : String(bv).localeCompare(String(av));
  }});

  const ps = parseInt(document.getElementById("pageSize").value, 10);
  const totalPages = ps > 0 ? Math.max(1, Math.ceil(sorted.length / ps)) : 1;
  if (currentPage > totalPages) currentPage = totalPages;
  const startIdx = ps > 0 ? (currentPage - 1) * ps : 0;
  const slice = ps > 0 ? sorted.slice(startIdx, startIdx + ps) : sorted;

  document.getElementById("pageInfo").textContent = ps > 0
    ? `Page ${{currentPage}} / ${{totalPages}} (${{sorted.length}} trades)`
    : `Showing all ${{sorted.length}} trades`;

  const bodyHtml = slice.map(t => {{
    const cells = vis.map(c => {{
      const v = t[c.key];
      if (c.key === "symbol") {{
        const href = `charts/${{encodeURIComponent(v)}}.html?date=${{encodeURIComponent(t.trade_date)}}&entry=${{encodeURIComponent(t.entry_hhmm)}}`;
        return `<td><a href="${{href}}" target="_blank" rel="noopener">${{v}}</a></td>`;
      }}
      if (c.key === "direction") return `<td><span class="badge ${{v === 'LONG' ? 'b-long' : 'b-short'}}">${{v}}</span></td>`;
      if (c.key === "exit_reason") {{
        const cls = v === "TARGET" ? "b-tgt" : (v === "SL" ? "b-sl" : "b-eod");
        return `<td><span class="badge ${{cls}}">${{v}}</span></td>`;
      }}
      if (c.key === "same_bar_conflict") return `<td class="${{v ? 'warn' : ''}}">${{v ? 'AMB' : ''}}</td>`;
      if (c.type === "inr") {{
        const cls = c.key === "eff_fric" ? "warn" : (v >= 0 ? "pos" : "neg");
        return `<td class="${{cls}}">${{fmtInr(v)}}</td>`;
      }}
      if (c.key === "r_multiple") return `<td class="${{v >= 0 ? 'pos' : 'neg'}}">${{fmtNum(v, c.dec)}}R</td>`;
      if (c.type === "num") return `<td>${{fmtNum(v, c.dec)}}</td>`;
      if (c.type === "int") return `<td>${{v.toLocaleString("en-IN")}}</td>`;
      return `<td>${{v}}</td>`;
    }}).join("");
    return `<tr>${{cells}}</tr>`;
  }}).join("");

  document.getElementById("ledgerTbody").innerHTML = bodyHtml || `<tr><td colspan="${{vis.length}}" style="text-align:center;color:#787b86;padding:18px;">No matching trades</td></tr>`;
}}

function renderAll() {{
  const trades = computeFiltered();
  lastFiltered = trades;

  const n = trades.length;
  let w = 0, l = 0, eod = 0, gp = 0, gl = 0, pnl = 0, fric = 0, net = 0, rSum = 0;
  for (const t of trades) {{
    if (t.eff_pnl > 0) {{ w++; gp += t.eff_pnl; }}
    else {{ l++; gl += Math.abs(t.eff_pnl); }}
    if (t.exit_reason === "EOD") eod++;
    pnl += t.eff_pnl;
    fric += t.eff_fric;
    net += t.eff_net;
    rSum += t.r_multiple;
  }}
  const wr = n > 0 ? w / n : 0;
  const lr = n > 0 ? l / n : 0;
  const expFormula = wr * 3.0 - lr * 1.0;
  const expReal = n > 0 ? rSum / n : 0;
  const pf = gl > 0 ? gp / gl : (gp > 0 ? Infinity : 0);

  document.getElementById("kpiTotal").textContent = n.toLocaleString("en-IN");
  document.getElementById("kpiTotalSub").textContent = `${{START}} → ${{END}}`;
  document.getElementById("kpiWL").textContent = `${{w}} : ${{l}}`;
  document.getElementById("kpiWLSub").textContent = n ? `${{(w/n*100).toFixed(1)}}% W / ${{(l/n*100).toFixed(1)}}% L` : "";
  document.getElementById("kpiEod").textContent = eod;
  document.getElementById("kpiEodSub").textContent = n ? `${{(eod/n*100).toFixed(1)}}% of trades` : "";
  document.getElementById("kpiWR").textContent = `${{(wr * 100).toFixed(2)}}%`;
  document.getElementById("kpiWRSub").textContent = "Target: >25% for 3R";
  const expEl = document.getElementById("kpiExp");
  expEl.textContent = `${{expFormula >= 0 ? "+" : ""}}${{expFormula.toFixed(3)}}R`;
  expEl.style.color = expFormula >= 0 ? "#26a69a" : "#ef5350";
  document.getElementById("kpiExpSub").textContent = `Realized: ${{expReal >= 0 ? "+" : ""}}${{expReal.toFixed(3)}}R`;
  document.getElementById("kpiPF").textContent = pf === Infinity ? "Inf" : pf.toFixed(2);
  document.getElementById("kpiPeak").textContent = peakConcurrent(trades);
  const pnlEl = document.getElementById("kpiPnlRs");
  pnlEl.textContent = fmtInr(pnl);
  pnlEl.style.color = pnl >= 0 ? "#26a69a" : "#ef5350";
  document.getElementById("kpiFricRs").textContent = fmtInr(fric);
  const netEl = document.getElementById("kpiPostTaxRs");
  netEl.textContent = fmtInr(net);
  netEl.style.color = net >= 0 ? "#26a69a" : "#ef5350";
  document.getElementById("kpiPostTaxSub").textContent = n ? `Avg: ${{fmtInr(net/n)}} / trade` : "";

  renderSummaryTables(trades);
  renderHeader();
  renderTableOnly();
}}

// Column picker
const colsBtn = document.getElementById("colsBtn");
const colsMenu = document.getElementById("colsMenu");
colsBtn.onclick = (e) => {{
  e.stopPropagation();
  const rect = colsBtn.getBoundingClientRect();
  colsMenu.style.top = (rect.bottom + 4) + "px";
  colsMenu.style.left = Math.max(8, rect.right - 190) + "px";
  colsMenu.style.display = colsMenu.style.display === "block" ? "none" : "block";
  colsMenu.innerHTML = COLS.map(c =>
    `<label><input type="checkbox" data-key="${{c.key}}" ${{c.visible ? "checked" : ""}} />${{c.label}}</label>`
  ).join("");
  colsMenu.querySelectorAll("input").forEach(cb => {{
    cb.onchange = () => {{
      const col = COLS.find(x => x.key === cb.dataset.key);
      if (col) col.visible = cb.checked;
      renderHeader();
      renderTableOnly();
    }};
  }});
}};
document.addEventListener("click", () => {{ colsMenu.style.display = "none"; }});
colsMenu.onclick = (e) => e.stopPropagation();

// Preset buttons
document.getElementById("expDescBox").innerHTML = PRESET_DESC.baseline;
document.querySelectorAll(".preset-btn").forEach(btn => {{
  btn.onclick = () => {{
    document.querySelectorAll(".preset-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    const p = btn.dataset.preset;
    document.getElementById("expDescBox").innerHTML = PRESET_DESC[p];
    document.getElementById("maxBemInput").value = p === "small_bem" ? "0.30" : "";
    document.getElementById("maxWickInput").value = p === "clean_body" ? "40" : "";
    document.getElementById("trendFilter").value = p === "trend_aligned" ? "ALIGNED" : "ALL";
    document.getElementById("slotsInput").value = p === "slot1" ? "1" : "0";
    currentPage = 1;
    renderAll();
  }};
}});

// Wire controls
["search","dirFilter","reasonFilter","trendFilter","conflictToggle","minPxToggle","minPxInput","maxBemInput","maxWickInput","sizeMode","riskInput","capInput","levInput","slotsInput"].forEach(id => {{
  const el = document.getElementById(id);
  el.oninput = () => {{
    document.getElementById("capPill").style.display = document.getElementById("sizeMode").value === "capital" ? "flex" : "none";
    currentPage = 1;
    renderAll();
  }};
  el.onchange = el.oninput;
}});
document.getElementById("pageSize").onchange = () => {{ currentPage = 1; renderTableOnly(); }};
document.getElementById("prevPage").onclick = () => {{ if (currentPage > 1) {{ currentPage--; renderTableOnly(); }} }};
document.getElementById("nextPage").onclick = () => {{ currentPage++; renderTableOnly(); }};
document.getElementById("resetBtn").onclick = () => {{
  document.getElementById("search").value = "";
  document.getElementById("dirFilter").value = "ALL";
  document.getElementById("reasonFilter").value = "ALL";
  document.getElementById("trendFilter").value = "ALL";
  document.getElementById("conflictToggle").checked = true;
  document.getElementById("minPxToggle").checked = false;
  document.getElementById("maxBemInput").value = "";
  document.getElementById("maxWickInput").value = "";
  document.getElementById("sizeMode").value = "paper";
  document.getElementById("capPill").style.display = "none";
  document.getElementById("riskInput").value = "1000";
  document.getElementById("slotsInput").value = "0";
  colFilters = {{}};
  currentPage = 1;
  renderAll();
}};
document.getElementById("downloadBtn").onclick = () => {{
  const vis = COLS.filter(c => c.visible);
  const lines = [vis.map(c => c.label).join(",")];
  for (const t of lastFiltered) {{
    lines.push(vis.map(c => JSON.stringify(t[c.key] ?? "")).join(","));
  }}
  const blob = new Blob([lines.join("\\n")], {{ type: "text/csv;charset=utf-8;" }});
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "bof_pure_ledger_filtered.csv";
  a.click();
  URL.revokeObjectURL(url);
}};

renderAll();
</script>
</body>
</html>
"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(doc, encoding="utf-8")
    print(f"Wrote HTML ledger: {out_path} ({total_count} trades, {out_path.stat().st_size:,} bytes)")


def main() -> None:
    p = argparse.ArgumentParser(description="Build interactive HTML ledger for BOF_Pure CSV.")
    p.add_argument("--csv", required=True, help="Input BOF_Pure CSV ledger path")
    p.add_argument("--out-html", required=True, help="Output HTML ledger path")
    p.add_argument("--start", default="2026-01-01")
    p.add_argument("--end", default="2026-03-31")
    p.add_argument("--title", default="BOF_Pure Trade Ledger (SSRN-5851462) — 2026-01-01 to 2026-03-31")
    p.add_argument(
        "--subtitle",
        default="Warmup: 2025-12-01 · 30m 5-bar VRZ · 5m fresh breakout + next-bar failure · Fill: next 5m open · SL: failure extreme (SL-first) · Target: 3R · EOD: 15:10 IST",
    )
    args = p.parse_args()
    trades = _load_trades(Path(args.csv))
    build_html(
        trades,
        title=args.title,
        start=args.start,
        end=args.end,
        subtitle=args.subtitle,
        out_path=Path(args.out_html),
    )


if __name__ == "__main__":
    main()
