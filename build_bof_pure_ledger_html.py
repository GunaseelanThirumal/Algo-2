"""Build an interactive dark-theme HTML Trade Ledger for BOF_Pure (SSRN-5851462).

Implements the full feature set of output/trade_ledger_2026_Jan_Mar.html:
  - KPI strip with Gross PnL, side-aware Zerodha MIS friction, Post-Tax PnL, Max DD
  - Side-by-side Experiments Comparison table (#expTable) with one-click Apply
  - Plain-language Strategy & Experiment Summary Box (#expDescBox, Rule 13)
  - Sticky dual-row thead (column headers + Excel-style per-column filter row)
  - Excel-style filter popups: searchable checkbox multi-select for text columns
    and AND/OR operator filters (=, !=, >, >=, <, <=, between) for numeric columns
  - Collapsible Columns visibility picker (Show All / Reset) on ALL tables
  - Live Fixed Risk vs Cap × Leverage (= Buying Power) sizing + Max Slots selector
  - Monthly & Daily Breakdown tables + filtered CSV Download + Pagination
  - Clickable Symbol hyperlinks to charts/<SYMBOL>.html?date=YYYY-MM-DD&entry=HH:MM
  - Zero external CDN dependencies (works offline from file:///)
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
        for r in csv.DictReader(fh):
            entry_dt = r["entry_time"]
            exit_dt = r["exit_time"]
            trade_date = entry_dt[:10]
            ep = float(r["entry_price"])
            rps = float(r["risk_per_share"])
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
                    "entry_price": ep,
                    "sl_price": float(r["sl_price"]),
                    "target_price": float(r["target_price"]),
                    "risk_per_share": rps,
                    "risk_pct": (rps / ep * 100.0) if ep > 0 else 0.0,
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
    charts_dir: str = "charts",
) -> None:
    data_json = json.dumps(trades, separators=(",", ":"))
    safe_title = html.escape(title)
    safe_sub = html.escape(subtitle)
    total_count = len(trades)
    charts_dir_json = json.dumps(charts_dir)

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>{safe_title} ({total_count} Trades)</title>
<style>
  body {{ background:#131722; color:#d1d4dc; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; margin:0; padding:20px; }}
  h1 {{ font-size:20px; margin:0 0 4px 0; color:#fff; }}
  h2 {{ font-size:15px; margin:0; color:#fff; }}
  .sub {{ color:#787b86; font-size:12px; margin-bottom:14px; }}
  .kpis {{ display:flex; gap:10px; flex-wrap:wrap; margin-bottom:16px; }}
  .kpi {{ background:#1e222d; border:1px solid #2a2e39; border-radius:6px; padding:10px 14px; min-width:118px; }}
  .kpi-lbl {{ font-size:10.5px; color:#787b86; text-transform:uppercase; }}
  .kpi-val {{ font-size:17px; font-weight:700; color:#fff; margin-top:2px; font-variant-numeric:tabular-nums; }}
  .kpi-sub {{ font-size:10.5px; color:#787b86; margin-top:3px; font-variant-numeric:tabular-nums; min-height:13px; }}
  .controls {{ display:flex; gap:8px; align-items:center; margin-bottom:10px; flex-wrap:wrap; }}
  .toggle-pill {{ display:flex; align-items:center; gap:6px; background:#1e222d; border:1px solid #2a2e39; padding:5px 9px; border-radius:6px; font-size:12.5px; cursor:pointer; user-select:none; }}
  input, select {{ background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; padding:6px 9px; border-radius:6px; font-size:12.5px; }}
  .reset-btn {{ background:#262b38; color:#d1d4dc; border:1px solid #363a45; padding:6px 11px; border-radius:6px; font-size:12.5px; cursor:pointer; }}
  .reset-btn:hover {{ background:#323848; color:#fff; }}
  .download-btn {{ background:#1b4d3e; color:#e0f2f1; border:1px solid #26a69a; padding:6px 11px; border-radius:6px; font-size:12.5px; font-weight:600; cursor:pointer; }}
  .download-btn:hover {{ background:#22634f; color:#fff; }}
  .apply-btn {{ background:#262b38; color:#d1d4dc; border:1px solid #363a45; border-radius:4px; padding:3px 9px; font-size:11.5px; cursor:pointer; }}
  .apply-btn:hover {{ border-color:#4ea1ff; color:#fff; }}
  .apply-btn.active {{ background:#2962ff; border-color:#4ea1ff; color:#fff; font-weight:600; }}
  .h2-row {{ display:flex; align-items:center; justify-content:space-between; margin:16px 0 8px 0; }}
  .cols-btn {{ background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; border-radius:5px; padding:3px 9px; font-size:11.5px; cursor:pointer; }}
  .cols-btn:hover {{ border-color:#4ea1ff; color:#fff; }}
  .cols-btn.has-hidden {{ border-color:#ff9800; color:#ff9800; }}
  .table-wrap {{ max-height:62vh; overflow:auto; border:1px solid #2a2e39; border-radius:8px; background:#1e222d; margin-bottom:16px; }}
  .daily-wrap {{ max-height:36vh; }}
  .compact-wrap {{ max-height:none; }}
  table {{ width:100%; border-collapse:separate; border-spacing:0; background:#1e222d; font-size:12px; font-variant-numeric:tabular-nums; }}
  th, td {{ padding:6px 8px; border-bottom:1px solid #2a2e39; text-align:right; white-space:nowrap; }}
  th:first-child, td:first-child {{ text-align:left; font-weight:600; }}
  thead th {{ position:sticky; top:0; z-index:4; background:#181c27; color:#787b86; font-size:10.5px; text-transform:uppercase; border-bottom:1px solid #363a45; cursor:pointer; user-select:none; }}
  thead th:hover {{ color:#fff; }}
  thead tr.filter-row th {{ position:sticky; top:27px; z-index:3; background:#131722; padding:4px; border-bottom:1px solid #363a45; cursor:default; }}
  .cf-btn {{ width:100%; min-width:54px; padding:3px 6px; font-size:11px; border-radius:4px; background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; cursor:pointer; text-align:left; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; display:flex; justify-content:space-between; align-items:center; gap:4px; }}
  .cf-btn:hover {{ border-color:#4ea1ff; }}
  .cf-btn.active-filter {{ border-color:#4ea1ff; background:#1a2639; color:#fff; font-weight:600; }}
  .cf-menu {{ position:fixed; z-index:9999; width:235px; max-height:340px; background:#1e222d; border:1px solid #363a45; border-radius:8px; box-shadow:0 8px 24px rgba(0,0,0,0.55); display:none; flex-direction:column; padding:8px; gap:6px; }}
  .cf-menu input[type="text"], .cf-menu input[type="number"], .cf-menu select {{ width:100%; box-sizing:border-box; padding:5px 7px; font-size:12px; background:#131722; border:1px solid #2a2e39; border-radius:4px; color:#fff; }}
  .cf-actions {{ display:flex; justify-content:space-between; gap:6px; font-size:11px; }}
  .cf-actions button {{ flex:1; background:#262b38; color:#d1d4dc; border:1px solid #363a45; border-radius:4px; padding:3px 6px; cursor:pointer; font-size:11px; }}
  .cf-actions button:hover {{ background:#323848; color:#fff; }}
  .cf-list {{ overflow-y:auto; max-height:210px; display:flex; flex-direction:column; gap:2px; border-top:1px solid #2a2e39; padding-top:4px; }}
  .cf-item {{ display:flex; align-items:center; gap:6px; padding:3px 4px; border-radius:4px; font-size:12px; cursor:pointer; user-select:none; color:#d1d4dc; }}
  .cf-item:hover {{ background:#262b38; }}
  .cf-item input {{ margin:0; cursor:pointer; }}
  .cf-footer {{ display:flex; justify-content:flex-end; gap:6px; border-top:1px solid #2a2e39; padding-top:6px; }}
  .cf-footer button {{ background:#262b38; color:#d1d4dc; border:1px solid #363a45; border-radius:4px; padding:4px 10px; cursor:pointer; font-size:12px; }}
  .cf-footer button.cf-apply {{ background:#2962ff; border-color:#4ea1ff; color:#fff; font-weight:600; }}
  .exp-desc {{ background:#181c27; border:1px solid #2a2e39; border-left:4px solid #2962ff; border-radius:6px; padding:10px 14px; margin-bottom:14px; font-size:12.5px; line-height:1.5; }}
  .pager {{ display:flex; align-items:center; gap:8px; margin:6px 0 12px 0; font-size:12.5px; color:#787b86; flex-wrap:wrap; }}
  tr:hover td {{ background:#262b38; }}
  tr.exp-active td {{ background:#1a2639; }}
  .pos {{ color:#26a69a; }}
  .neg {{ color:#ef5350; }}
  .warn {{ color:#f5c542; }}
  .badge {{ display:inline-block; padding:1px 6px; border-radius:4px; font-size:10.5px; font-weight:700; }}
  .b-long {{ background:#1b4d3e; color:#26a69a; }}
  .b-short {{ background:#4a2026; color:#ef5350; }}
  .b-tgt {{ background:#1b4d3e; color:#26a69a; }}
  .b-sl {{ background:#4a2026; color:#ef5350; }}
  .b-eod {{ background:#363a45; color:#d1d4dc; }}
  a {{ color:#4ea1ff; text-decoration:none; }}
  a:hover {{ text-decoration:underline; }}
</style>
<style id="colVisStyles"></style>
</head>
<body>
  <h1>{safe_title}</h1>
  <div class="sub">{safe_sub} &middot; Click any Symbol to open its interactive 5m / 30m VRZ chart directly on that trade</div>

  <div class="kpis">
    <div class="kpi"><div class="kpi-lbl">Trades</div><div class="kpi-val" id="kpiTotal">0</div><div class="kpi-sub" id="kpiTotalSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Win : Loss</div><div class="kpi-val" id="kpiWL">0 : 0</div><div class="kpi-sub" id="kpiWLSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">EOD Exits</div><div class="kpi-val" id="kpiEod">0</div><div class="kpi-sub" id="kpiEodSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Win Rate</div><div class="kpi-val" id="kpiWR">0.0%</div><div class="kpi-sub">Target &gt;25% for 3R</div></div>
    <div class="kpi"><div class="kpi-lbl">Expectancy (3R)</div><div class="kpi-val" id="kpiExp">0.00R</div><div class="kpi-sub" id="kpiExpSub">Realized: 0.00R</div></div>
    <div class="kpi"><div class="kpi-lbl">Profit Factor</div><div class="kpi-val" id="kpiPF">0.00</div><div class="kpi-sub" id="kpiPFSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Peak Concurrent</div><div class="kpi-val" id="kpiPeak">0</div><div class="kpi-sub" id="kpiDDSub">Max DD: &#8377;0</div></div>
    <div class="kpi"><div class="kpi-lbl">Gross PnL (&#8377;)</div><div class="kpi-val" id="kpiPnlRs">&#8377;0</div><div class="kpi-sub" id="kpiPnlRsSub"></div></div>
    <div class="kpi"><div class="kpi-lbl">Zerodha Friction</div><div class="kpi-val" id="kpiFricRs" style="color:#f5c542;">&#8377;0</div><div class="kpi-sub">MIS + STT + Taxes</div></div>
    <div class="kpi"><div class="kpi-lbl">Net Post-Tax (&#8377;)</div><div class="kpi-val" id="kpiPostTaxRs">&#8377;0</div><div class="kpi-sub" id="kpiPostTaxSub"></div></div>
  </div>

  <div class="h2-row">
    <h2>Proposal Experiments: SSRN-5851462 Noise Filters &amp; Slot Execution</h2>
    <button type="button" class="cols-btn" data-table="expTable">Columns &#9662;</button>
  </div>
  <div class="table-wrap compact-wrap">
    <table id="expTable">
      <thead>
        <tr>
          <th>Experiment</th>
          <th>Trades (/day)</th>
          <th>W : L : EOD</th>
          <th>Win Rate</th>
          <th>AMB</th>
          <th>Gross PnL (&#8377;)</th>
          <th>Friction (&#8377;)</th>
          <th>Post-Tax (&#8377;)</th>
          <th>Avg / Trade</th>
          <th>PF</th>
          <th>Max DD (&#8377; | % Cap)</th>
          <th>2026-01</th>
          <th>2026-02</th>
          <th>2026-03</th>
          <th>Action</th>
        </tr>
      </thead>
      <tbody id="expTbody"></tbody>
    </table>
  </div>
  <div class="exp-desc" id="expDescBox"></div>

  <div class="h2-row">
    <h2>Trade Ledger</h2>
    <button type="button" class="cols-btn" data-table="ledgerTable">Columns &#9662;</button>
  </div>
  <div class="controls">
    <input id="search" type="text" placeholder="Filter symbol (e.g. RELIANCE, ABB)..." />
    <label class="toggle-pill">
      <input id="ambToggle" type="checkbox" checked />
      <span>Show Ambiguity Trades (<span id="ambCount">0</span>)</span>
    </label>
    <label class="toggle-pill">
      <input id="minPxToggle" type="checkbox" />
      <span>Min Price &ge; &#8377;</span>
      <input id="minPxInput" type="number" value="100" min="0" step="10" style="width:60px;padding:2px 4px;font-size:12px;" />
    </label>
    <label class="toggle-pill">
      <span>Sizing:</span>
      <select id="sizeMode" style="padding:2px 4px;font-size:12px;">
        <option value="paper">Fixed Risk (&#8377;)</option>
        <option value="capital">Cap &times; Lev</option>
      </select>
      <input id="riskInput" type="number" value="1000" min="100" step="100" style="width:70px;padding:2px 4px;font-size:12px;" />
    </label>
    <label class="toggle-pill" id="capPill" style="display:none;">
      <span>Cap &#8377;</span>
      <input id="capInput" type="number" value="100000" min="1000" step="10000" style="width:80px;padding:2px 4px;font-size:12px;" />
      <span>&times; Lev</span>
      <input id="levInput" type="number" value="4.50" min="1" max="20" step="0.5" style="width:50px;padding:2px 4px;font-size:12px;" />
      <span>= <b id="bpLabel">&#8377;450,000</b></span>
    </label>
    <label class="toggle-pill">
      <span>Max Slots:</span>
      <select id="slotsSelect" style="padding:2px 6px;font-size:12px;">
        <option value="0">Unlimited</option>
        <option value="1">1 Slot</option>
        <option value="2">2 Slots</option>
        <option value="3">3 Slots</option>
        <option value="5">5 Slots</option>
        <option value="10">10 Slots</option>
        <option value="20">20 Slots</option>
      </select>
    </label>
    <button type="button" class="reset-btn" id="resetFiltersBtn">Reset Column Filters</button>
    <button type="button" class="download-btn" id="downloadCsvBtn">Download CSV</button>
    <span id="shownCount" style="color:#787b86;font-size:12.5px;"></span>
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

  <div class="h2-row">
    <h2>Monthly Summary</h2>
    <button type="button" class="cols-btn" data-table="monthTable">Columns &#9662;</button>
  </div>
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

  <div class="h2-row">
    <h2>Daily Breakdown (<span id="dailyDayCount">0</span> Trading Days)</h2>
    <button type="button" class="cols-btn" data-table="dailyTable">Columns &#9662;</button>
  </div>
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

  <!-- Excel-style Column Filter Popup -->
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
      <select id="cfNumOp">
        <option value="none">(No Filter)</option>
        <option value="eq">Equals (=)</option>
        <option value="neq">Not Equal (&ne;)</option>
        <option value="gt">Greater Than (&gt;)</option>
        <option value="gte">Greater or Equal (&ge;)</option>
        <option value="lt">Less Than (&lt;)</option>
        <option value="lte">Less or Equal (&le;)</option>
        <option value="between">Between</option>
      </select>
      <input id="cfNumVal1" type="number" step="any" placeholder="Value..." />
      <input id="cfNumVal2" type="number" step="any" placeholder="Max value..." style="display:none;" />
      <div id="cfNumJoinWrap" style="display:none;gap:12px;align-items:center;font-size:11px;color:#d1d4dc;">
        <label><input type="radio" name="cfNumJoin" value="AND" checked /> AND</label>
        <label><input type="radio" name="cfNumJoin" value="OR" /> OR</label>
      </div>
      <select id="cfNumOp2" style="display:none;">
        <option value="none">(No 2nd Condition)</option>
        <option value="eq">Equals (=)</option>
        <option value="neq">Not Equal (&ne;)</option>
        <option value="gt">Greater Than (&gt;)</option>
        <option value="gte">Greater or Equal (&ge;)</option>
        <option value="lt">Less Than (&lt;)</option>
        <option value="lte">Less or Equal (&le;)</option>
        <option value="between">Between</option>
      </select>
      <input id="cfNumVal2_1" type="number" step="any" placeholder="2nd value..." style="display:none;" />
      <input id="cfNumVal2_2" type="number" step="any" placeholder="2nd max value..." style="display:none;" />
      <button type="button" id="cfNumClearBtn" class="reset-btn" style="padding:3px 6px;font-size:11px;">Clear Condition</button>
    </div>
    <div class="cf-footer">
      <button type="button" id="cfCancelBtn">Cancel</button>
      <button type="button" id="cfApplyBtn" class="cf-apply">Apply</button>
    </div>
  </div>

  <!-- Collapsible Column Visibility Picker -->
  <div id="colVisMenu" class="cf-menu">
    <div class="cf-actions">
      <button type="button" id="cvShowAll">Show All</button>
      <button type="button" id="cvReset">Reset</button>
    </div>
    <div id="cvList" class="cf-list"></div>
  </div>

<script>
const RAW = {data_json};
const START = {json.dumps(start)};
const END = {json.dumps(end)};
const CHARTS_DIR = {charts_dir_json};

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
  {{ key: "eff_qty", label: "Qty", type: "num", visible: true, dec: 0 }},
  {{ key: "exit_reason", label: "Reason", type: "str", visible: true }},
  {{ key: "eff_pnl", label: "Gross PnL", type: "num", visible: true, fmt: "inr" }},
  {{ key: "eff_fric", label: "Friction", type: "num", visible: true, fmt: "fric" }},
  {{ key: "eff_net", label: "Post-Tax", type: "num", visible: true, fmt: "inr" }},
  {{ key: "r_multiple", label: "R Mult", type: "num", visible: true, dec: 2, fmt: "rmult" }},
  {{ key: "bem_pct", label: "BEM %", type: "num", visible: true, dec: 3 }},
  {{ key: "bo_wick_ratio", label: "BO Wick%", type: "num", visible: false, dec: 1 }},
  {{ key: "fail_wick_ratio", label: "Fail Wick%", type: "num", visible: true, dec: 1 }},
  {{ key: "fail_body_ratio", label: "Fail Body%", type: "num", visible: false, dec: 1 }},
  {{ key: "trend_state", label: "Regime", type: "str", visible: true }},
  {{ key: "amb_str", label: "AMB", type: "str", visible: true }},
];

const EXPERIMENTS = [
  {{
    id: "baseline",
    name: "Baseline (Pure SSRN-5851462)",
    desc: `<b>Baseline (Pure SSRN-5851462 BOF):</b> Pure indicator-free model using <b>30m 5-candle V-shaped VRZ pivots</b> (confirmed after bar t+2 closes) and <b>5m closed-bar signals</b>. Fresh breakout close outside VRZ (wicks ignored), immediate next-bar failure closing back inside VRZ and breaking breakout extreme (Short &lt; L<sub>t</sub>, Long &gt; H<sub>t</sub>). Next 5m open fill, SL at failure candle extreme (SL-first on conflict), fixed <b>3R</b> target, max <b>1 BOF per VRZ per side</b>, and <b>15:10 IST</b> EOD cutoff.`,
    filter: () => true,
    slots: 0,
  }},
  {{
    id: "small_bem_030",
    name: "Small BEM (<= 0.30%)",
    desc: `<b>Small BEM Filter (&le; 0.30%):</b> Tests the paper's Sec. 10.5 / 12.3 guideline that small breakout extensions past the VRZ boundary show weak conviction and fail more often than large momentum breakouts.`,
    filter: (t) => t.bem_pct <= 0.30,
    slots: 0,
  }},
  {{
    id: "small_bem_015",
    name: "Tight BEM (<= 0.15%)",
    desc: `<b>Tight BEM Filter (&le; 0.15%):</b> Stricter version of Sec. 12.3 keeping only breakouts that barely poked past the VRZ boundary before snapping back inside on the very next candle.`,
    filter: (t) => t.bem_pct <= 0.15,
    slots: 0,
  }},
  {{
    id: "clean_wick_40",
    name: "Clean Body (BOF Wick <= 40%)",
    desc: `<b>Clean Body Filter (Sec. 10.6):</b> Keeps only failure candles with total wick share &le; 40% of candle range (strong, clean reversal body closes without noisy long wicks).`,
    filter: (t) => t.fail_wick_ratio <= 40.0,
    slots: 0,
  }},
  {{
    id: "trend_aligned",
    name: "Regime-Aligned (Sec. 17.1)",
    desc: `<b>Regime-Aligned Filter (Sec. 17.1):</b> Keeps only <b>LONG</b> BOFs in 30m UPTREND, <b>SHORT</b> BOFs in 30m DOWNTREND, and both sides in RANGING markets (30m HH/HL vs LH/LL structure).`,
    filter: (t) => t.trend_state === "RANGING" || (t.trend_state === "UPTREND" && t.direction === "LONG") || (t.trend_state === "DOWNTREND" && t.direction === "SHORT"),
    slots: 0,
  }},
  {{
    id: "slot1",
    name: "1-Slot Non-Overlapping",
    desc: `<b>1-Slot Non-Overlapping:</b> Chronological execution across the entire market allowing only <b>1 open trade at a time</b> (skips signals while a trade is active).`,
    filter: () => true,
    slots: 1,
  }},
  {{
    id: "slot5",
    name: "5-Slot Non-Overlapping",
    desc: `<b>5-Slot Non-Overlapping:</b> Chronological execution capping concurrent open positions at <b>5 trades</b> across the market.`,
    filter: () => true,
    slots: 5,
  }},
];

let activeExpId = "baseline";
let sortCol = "entry_time";
let sortAsc = true;
let colFilters = {{}}; // {{ key: {{ type:'str', set:Set }} | {{ type:'num', op, v1, v2, join, op2, v2_1, v2_2 }} }}
let currentPage = 1;
let lastFiltered = [];
const tableHiddenCols = {{ expTable: new Set(), ledgerTable: new Set(), monthTable: new Set(), dailyTable: new Set() }};

const fmtINR = (v) => (v < 0 ? "-₹" : "₹") + Math.abs(v).toLocaleString("en-IN", {{ maximumFractionDigits: 0 }});

// Side-aware Zerodha Equity Intraday (MIS) friction
function calcOrderFrictionJS(price, qty, side) {{
  const val = price * qty;
  const brok = Math.min(20, val * 0.0003);
  const stt = side === "SELL" ? val * 0.00025 : 0;
  const exch = val * 0.0000297;
  const sebi = val * 0.000001;
  const stamp = side === "BUY" ? val * 0.00003 : 0;
  const gst = (brok + exch + sebi) * 0.18;
  return brok + stt + exch + sebi + stamp + gst;
}}
function calcTradeFrictionJS(entryPx, exitPx, qty, dir) {{
  if (dir === "LONG") return calcOrderFrictionJS(entryPx, qty, "BUY") + calcOrderFrictionJS(exitPx, qty, "SELL");
  return calcOrderFrictionJS(entryPx, qty, "SELL") + calcOrderFrictionJS(exitPx, qty, "BUY");
}}

function evalSingleNumCond(val, op, v1, v2) {{
  if (op === "none" || v1 === "" || isNaN(Number(v1))) return true;
  const a = Number(v1);
  if (op === "eq") return val === a;
  if (op === "neq") return val !== a;
  if (op === "gt") return val > a;
  if (op === "gte") return val >= a;
  if (op === "lt") return val < a;
  if (op === "lte") return val <= a;
  if (op === "between") {{
    if (v2 === "" || isNaN(Number(v2))) return val >= a;
    const b = Number(v2);
    return val >= Math.min(a, b) && val <= Math.max(a, b);
  }}
  return true;
}}
function matchesNumRule(val, rule) {{
  const c1 = evalSingleNumCond(val, rule.op, rule.v1, rule.v2);
  if (!rule.op2 || rule.op2 === "none" || rule.v2_1 === "") return c1;
  const c2 = evalSingleNumCond(val, rule.op2, rule.v2_1, rule.v2_2);
  return rule.join === "OR" ? (c1 || c2) : (c1 && c2);
}}

function applySizing(rows) {{
  const mode = document.getElementById("sizeMode").value;
  const fixedRisk = Math.max(1, parseFloat(document.getElementById("riskInput").value) || 1000);
  const cap = Math.max(1000, parseFloat(document.getElementById("capInput").value) || 100000);
  const lev = Math.max(1, parseFloat(document.getElementById("levInput").value) || 4.5);
  document.getElementById("bpLabel").textContent = fmtINR(cap * lev);
  const out = [];
  for (const r of rows) {{
    const qty = mode === "paper"
      ? (r.risk_per_share > 0 ? Math.floor(fixedRisk / r.risk_per_share) : 0)
      : (r.entry_price > 0 ? Math.floor((cap * lev) / r.entry_price) : 0);
    if (qty <= 0) continue;
    const move = r.direction === "LONG" ? (r.exit_price - r.entry_price) : (r.entry_price - r.exit_price);
    const pnl = move * qty;
    const fric = calcTradeFrictionJS(r.entry_price, r.exit_price, qty, r.direction);
    out.push(Object.assign({{}}, r, {{ eff_qty: qty, eff_pnl: pnl, eff_fric: fric, eff_net: pnl - fric, amb_str: r.same_bar_conflict ? "AMB" : "" }}));
  }}
  return out;
}}

function applySlots(arr, maxSlots) {{
  if (!maxSlots || maxSlots <= 0) return arr;
  const sorted = [...arr].sort((a, b) => a.entry_time.localeCompare(b.entry_time) || a.symbol.localeCompare(b.symbol));
  const exits = [], kept = [];
  for (const t of sorted) {{
    for (let i = exits.length - 1; i >= 0; i--) if (exits[i] <= t.entry_time) exits.splice(i, 1);
    if (exits.length < maxSlots) {{
      exits.push(t.exit_time || "9999-99-99 99:99");
      kept.push(t);
    }}
  }}
  return kept;
}}

function calcMetrics(arr) {{
  const n = arr.length;
  let w = 0, l = 0, eod = 0, amb = 0, gp = 0, gl = 0, pnl = 0, fric = 0, net = 0, rSum = 0;
  const byM = {{}}, days = new Set();
  const sorted = [...arr].sort((a, b) => (a.exit_time || a.entry_time).localeCompare(b.exit_time || b.entry_time));
  let eq = 0, peakEq = 0, maxDD = 0;
  for (const t of sorted) {{
    if (t.eff_pnl > 0) {{ w++; gp += t.eff_pnl; }}
    else {{ l++; gl += Math.abs(t.eff_pnl); }}
    if (t.exit_reason === "EOD") eod++;
    if (t.same_bar_conflict) amb++;
    pnl += t.eff_pnl; fric += t.eff_fric; net += t.eff_net; rSum += t.r_multiple;
    eq += t.eff_net; if (eq > peakEq) peakEq = eq; if (peakEq - eq > maxDD) maxDD = peakEq - eq;
    byM[t.month] = (byM[t.month] || 0) + t.eff_net;
    days.add(t.trade_date);
  }}
  const cap = Math.max(1000, parseFloat(document.getElementById("capInput").value) || 100000);
  return {{ n, w, l, eod, amb, gp, gl, pnl, fric, net, rSum, maxDD, ddPct: maxDD / cap * 100, byM, days: days.size }};
}}

function peakConcurrent(trades) {{
  const ev = [];
  for (const t of trades) {{
    ev.push([t.entry_time, 1]);
    if (t.exit_time) ev.push([t.exit_time, -1]);
  }}
  ev.sort((a, b) => a[0].localeCompare(b[0]) || a[1] - b[1]);
  let cur = 0, peak = 0;
  for (const [, d] of ev) {{ cur += d; if (cur > peak) peak = cur; }}
  return peak;
}}

function renderExperiments() {{
  const sized = applySizing(RAW);
  const totalDays = new Set(sized.map(t => t.trade_date)).size || 1;
  const html = EXPERIMENTS.map(exp => {{
    const rows = applySlots(sized.filter(exp.filter), exp.slots);
    const m = calcMetrics(rows);
    const wr = m.n ? (m.w / m.n * 100).toFixed(1) + "%" : "0.0%";
    const pf = m.gl > 0 ? (m.gp / m.gl).toFixed(2) : (m.gp > 0 ? "Inf" : "0.00");
    const avg = m.n ? fmtINR(m.net / m.n) : "₹0";
    const active = exp.id === activeExpId;
    const mCell = (k) => {{
      const v = m.byM[k] || 0;
      return `<td class="${{v >= 0 ? 'pos' : 'neg'}}">${{fmtINR(v)}}</td>`;
    }};
    return `<tr class="${{active ? 'exp-active' : ''}}">
      <td>${{exp.name}}</td>
      <td>${{m.n}} (${{(m.n / totalDays).toFixed(1)}})</td>
      <td>${{m.w}} : ${{m.l}} : ${{m.eod}}</td>
      <td>${{wr}}</td>
      <td>${{m.amb}}</td>
      <td class="${{m.pnl >= 0 ? 'pos' : 'neg'}}">${{fmtINR(m.pnl)}}</td>
      <td class="warn">${{fmtINR(m.fric)}}</td>
      <td class="${{m.net >= 0 ? 'pos' : 'neg'}}">${{fmtINR(m.net)}}</td>
      <td class="${{m.net >= 0 ? 'pos' : 'neg'}}">${{avg}}</td>
      <td>${{pf}}</td>
      <td>${{fmtINR(m.maxDD)}} (${{m.ddPct.toFixed(1)}}%)</td>
      ${{mCell("2026-01")}}${{mCell("2026-02")}}${{mCell("2026-03")}}
      <td><button type="button" class="apply-btn ${{active ? 'active' : ''}}" data-exp="${{exp.id}}">${{active ? 'Active' : 'Apply'}}</button></td>
    </tr>`;
  }}).join("");
  document.getElementById("expTbody").innerHTML = html;
  const activeExp = EXPERIMENTS.find(e => e.id === activeExpId) || EXPERIMENTS[0];
  document.getElementById("expDescBox").innerHTML = activeExp.desc;
  document.querySelectorAll("#expTbody .apply-btn").forEach(btn => {{
    btn.onclick = () => {{
      activeExpId = btn.dataset.exp;
      const exp = EXPERIMENTS.find(e => e.id === activeExpId);
      document.getElementById("slotsSelect").value = String(exp.slots || 0);
      currentPage = 1;
      renderAll();
    }};
  }});
}}

function computeFiltered() {{
  const exp = EXPERIMENTS.find(e => e.id === activeExpId) || EXPERIMENTS[0];
  const q = document.getElementById("search").value.trim().toUpperCase();
  const showAmb = document.getElementById("ambToggle").checked;
  const useMinPx = document.getElementById("minPxToggle").checked;
  const minPx = parseFloat(document.getElementById("minPxInput").value) || 0;
  const maxSlots = parseInt(document.getElementById("slotsSelect").value, 10) || 0;

  let ambTotal = 0;
  for (const r of RAW) if (r.same_bar_conflict) ambTotal++;
  document.getElementById("ambCount").textContent = ambTotal;

  let arr = applySizing(RAW).filter(r => {{
    if (!exp.filter(r)) return false;
    if (q && !r.symbol.includes(q)) return false;
    if (!showAmb && r.same_bar_conflict) return false;
    if (useMinPx && r.entry_price < minPx) return false;
    for (const [k, rule] of Object.entries(colFilters)) {{
      if (rule.type === "str") {{
        if (!rule.set.has(String(r[k] ?? ""))) return false;
      }} else {{
        if (!matchesNumRule(Number(r[k]), rule)) return false;
      }}
    }}
    return true;
  }});

  return applySlots(arr, maxSlots);
}}

function renderHeader() {{
  const hidden = tableHiddenCols.ledgerTable;
  const hRow = `<tr>` + COLS.map((c, idx) => {{
    if (hidden.has(idx)) return "";
    const arrow = sortCol === c.key ? (sortAsc ? " ▲" : " ▼") : "";
    return `<th data-sort="${{c.key}}">${{c.label}}${{arrow}}</th>`;
  }}).join("") + `</tr>`;
  const fRow = `<tr class="filter-row">` + COLS.map((c, idx) => {{
    if (hidden.has(idx)) return "";
    const active = !!colFilters[c.key];
    const lbl = active ? (colFilters[c.key].type === "str" ? `${{colFilters[c.key].set.size}} sel` : "Filtered") : "All";
    return `<th><button type="button" class="cf-btn ${{active ? 'active-filter' : ''}}" data-key="${{c.key}}" data-type="${{c.type}}"><span>${{lbl}}</span><span>&#9662;</span></button></th>`;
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
  document.querySelectorAll("#ledgerThead .cf-btn").forEach(btn => {{
    btn.onclick = (e) => {{
      e.stopPropagation();
      openColFilter(btn, btn.dataset.key, btn.dataset.type);
    }};
  }});
}}

function renderTableOnly() {{
  const hidden = tableHiddenCols.ledgerTable;
  const visCols = COLS.filter((_, i) => !hidden.has(i));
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
  document.getElementById("shownCount").textContent = `Showing ${{sorted.length}} rows`;

  const body = slice.map(t => {{
    const tds = visCols.map(c => {{
      const v = t[c.key];
      if (c.key === "symbol") {{
        const href = `${{CHARTS_DIR}}/${{encodeURIComponent(v)}}.html?date=${{encodeURIComponent(t.trade_date)}}&entry=${{encodeURIComponent(t.entry_hhmm)}}`;
        return `<td><a href="${{href}}" target="_blank" rel="noopener">${{v}}</a></td>`;
      }}
      if (c.key === "direction") return `<td><span class="badge ${{v === 'LONG' ? 'b-long' : 'b-short'}}">${{v}}</span></td>`;
      if (c.key === "exit_reason") {{
        const cls = v === "TARGET" ? "b-tgt" : (v === "SL" ? "b-sl" : "b-eod");
        return `<td><span class="badge ${{cls}}">${{v}}</span></td>`;
      }}
      if (c.key === "amb_str") return `<td class="warn">${{v}}</td>`;
      if (c.fmt === "inr") return `<td class="${{v >= 0 ? 'pos' : 'neg'}}">${{fmtINR(v)}}</td>`;
      if (c.fmt === "fric") return `<td class="warn">${{fmtINR(v)}}</td>`;
      if (c.fmt === "rmult") return `<td class="${{v >= 0 ? 'pos' : 'neg'}}">${{Number(v).toFixed(2)}}R</td>`;
      if (c.type === "num") return `<td>${{c.dec === 0 ? Math.round(v).toLocaleString("en-IN") : Number(v).toFixed(c.dec)}}</td>`;
      return `<td>${{v}}</td>`;
    }}).join("");
    return `<tr>${{tds}}</tr>`;
  }}).join("");
  document.getElementById("ledgerTbody").innerHTML = body || `<tr><td colspan="${{visCols.length}}" style="text-align:center;color:#787b86;padding:18px;">No matching trades</td></tr>`;
}}

function renderSummaryTables(trades) {{
  const byM = {{}}, byD = {{}};
  for (const t of trades) {{
    for (const [mp, k] of [[byM, t.month], [byD, t.trade_date]]) {{
      if (!mp[k]) mp[k] = {{ n:0, w:0, l:0, eod:0, rSum:0, gp:0, gl:0, pnl:0, fric:0, net:0 }};
      const b = mp[k]; b.n++;
      if (t.eff_pnl > 0) {{ b.w++; b.gp += t.eff_pnl; }} else {{ b.l++; b.gl += Math.abs(t.eff_pnl); }}
      if (t.exit_reason === "EOD") b.eod++;
      b.rSum += t.r_multiple; b.pnl += t.eff_pnl; b.fric += t.eff_fric; b.net += t.eff_net;
    }}
  }}
  document.getElementById("monthTbody").innerHTML = Object.keys(byM).sort().map(k => {{
    const b = byM[k];
    const pf = b.gl > 0 ? (b.gp / b.gl).toFixed(2) : (b.gp > 0 ? "Inf" : "0.00");
    return `<tr><td>${{k}}</td><td>${{b.n}}</td><td>${{b.w}} : ${{b.l}} : ${{b.eod}}</td><td>${{(b.w/b.n*100).toFixed(1)}}%</td><td class="${{b.rSum>=0?'pos':'neg'}}">${{(b.rSum/b.n).toFixed(3)}}R</td><td>${{pf}}</td><td class="${{b.pnl>=0?'pos':'neg'}}">${{fmtINR(b.pnl)}}</td><td class="warn">${{fmtINR(b.fric)}}</td><td class="${{b.net>=0?'pos':'neg'}}">${{fmtINR(b.net)}}</td></tr>`;
  }}).join("") || `<tr><td colspan="9" style="text-align:center;color:#787b86;">No trades</td></tr>`;

  const dayKeys = Object.keys(byD).sort();
  document.getElementById("dailyDayCount").textContent = dayKeys.length;
  document.getElementById("dailyTbody").innerHTML = dayKeys.map(k => {{
    const b = byD[k];
    return `<tr><td>${{k}}</td><td>${{b.n}}</td><td>${{b.w}} : ${{b.l}} : ${{b.eod}}</td><td>${{(b.w/b.n*100).toFixed(1)}}%</td><td class="${{b.rSum>=0?'pos':'neg'}}">${{(b.rSum/b.n).toFixed(3)}}R</td><td class="${{b.pnl>=0?'pos':'neg'}}">${{fmtINR(b.pnl)}}</td><td class="warn">${{fmtINR(b.fric)}}</td><td class="${{b.net>=0?'pos':'neg'}}">${{fmtINR(b.net)}}</td></tr>`;
  }}).join("") || `<tr><td colspan="8" style="text-align:center;color:#787b86;">No trades</td></tr>`;
  applyTableColVisStyles();
}}

function renderAll() {{
  renderExperiments();
  const trades = computeFiltered();
  lastFiltered = trades;
  const m = calcMetrics(trades);
  const wr = m.n ? m.w / m.n : 0, lr = m.n ? m.l / m.n : 0;
  const expF = wr * 3.0 - lr * 1.0, expR = m.n ? m.rSum / m.n : 0;
  const pf = m.gl > 0 ? m.gp / m.gl : (m.gp > 0 ? Infinity : 0);

  document.getElementById("kpiTotal").textContent = m.n.toLocaleString("en-IN");
  document.getElementById("kpiTotalSub").textContent = `${{START}} → ${{END}}`;
  document.getElementById("kpiWL").textContent = `${{m.w}} : ${{m.l}}`;
  document.getElementById("kpiWLSub").textContent = m.n ? `${{(wr*100).toFixed(1)}}% W / ${{(lr*100).toFixed(1)}}% L` : "";
  document.getElementById("kpiEod").textContent = m.eod;
  document.getElementById("kpiEodSub").textContent = m.n ? `${{(m.eod/m.n*100).toFixed(1)}}%` : "";
  document.getElementById("kpiWR").textContent = `${{(wr*100).toFixed(2)}}%`;
  const expEl = document.getElementById("kpiExp");
  expEl.textContent = `${{expF>=0?'+':''}}${{expF.toFixed(3)}}R`;
  expEl.style.color = expF >= 0 ? "#26a69a" : "#ef5350";
  document.getElementById("kpiExpSub").textContent = `Realized: ${{expR>=0?'+':''}}${{expR.toFixed(3)}}R`;
  document.getElementById("kpiPF").textContent = pf === Infinity ? "Inf" : pf.toFixed(2);
  document.getElementById("kpiPeak").textContent = peakConcurrent(trades);
  document.getElementById("kpiDDSub").textContent = `Max DD: ${{fmtINR(m.maxDD)}}`;
  const pnlEl = document.getElementById("kpiPnlRs");
  pnlEl.textContent = fmtINR(m.pnl); pnlEl.style.color = m.pnl >= 0 ? "#26a69a" : "#ef5350";
  document.getElementById("kpiFricRs").textContent = fmtINR(m.fric);
  const netEl = document.getElementById("kpiPostTaxRs");
  netEl.textContent = fmtINR(m.net); netEl.style.color = m.net >= 0 ? "#26a69a" : "#ef5350";
  document.getElementById("kpiPostTaxSub").textContent = m.n ? `Avg: ${{fmtINR(m.net/m.n)}} / trade` : "";

  renderHeader();
  renderTableOnly();
  renderSummaryTables(trades);
}}

// --- Excel-style Column Filter Popup ---
const cfMenu = document.getElementById("colFilterMenu");
let cfActiveKey = null, cfActiveType = null;

function openColFilter(btn, key, type) {{
  cfActiveKey = key; cfActiveType = type;
  const rect = btn.getBoundingClientRect();
  cfMenu.style.display = "flex";
  cfMenu.style.top = Math.min(window.innerHeight - 340, rect.bottom + 4) + "px";
  cfMenu.style.left = Math.min(window.innerWidth - 245, Math.max(8, rect.left)) + "px";
  const strSec = document.getElementById("cfStrSection");
  const numSec = document.getElementById("cfNumSection");

  if (type === "str") {{
    strSec.style.display = "flex"; numSec.style.display = "none";
    const vals = [...new Set(applySizing(RAW).map(r => String(r[key] ?? "")))].sort();
    const sel = colFilters[key]?.set || new Set(vals);
    const list = document.getElementById("cfList");
    document.getElementById("cfSearch").value = "";
    list.innerHTML = vals.map(v => `<label class="cf-item"><input type="checkbox" value="${{v.replace(/"/g,'&quot;')}}" ${{sel.has(v)?'checked':''}} /><span>${{v === "" ? "(blank)" : v}}</span></label>`).join("");
    document.getElementById("cfSearch").oninput = (e) => {{
      const q = e.target.value.trim().toUpperCase();
      list.querySelectorAll(".cf-item").forEach(el => {{ el.style.display = el.textContent.toUpperCase().includes(q) ? "flex" : "none"; }});
    }};
    document.getElementById("cfSelectAll").onclick = () => list.querySelectorAll(".cf-item").forEach(el => {{ if (el.style.display !== "none") el.querySelector("input").checked = true; }});
    document.getElementById("cfClearAll").onclick = () => list.querySelectorAll(".cf-item").forEach(el => {{ if (el.style.display !== "none") el.querySelector("input").checked = false; }});
  }} else {{
    strSec.style.display = "none"; numSec.style.display = "flex";
    const cur = colFilters[key] || {{ op: "none", v1: "", v2: "", join: "AND", op2: "none", v2_1: "", v2_2: "" }};
    const op1 = document.getElementById("cfNumOp"), v1 = document.getElementById("cfNumVal1"), v2 = document.getElementById("cfNumVal2");
    const jWrap = document.getElementById("cfNumJoinWrap"), op2 = document.getElementById("cfNumOp2"), v21 = document.getElementById("cfNumVal2_1"), v22 = document.getElementById("cfNumVal2_2");
    op1.value = cur.op; v1.value = cur.v1; v2.value = cur.v2; op2.value = cur.op2 || "none"; v21.value = cur.v2_1 || ""; v22.value = cur.v2_2 || "";
    document.querySelectorAll('input[name="cfNumJoin"]').forEach(r => {{ r.checked = r.value === (cur.join || "AND"); }});
    const sync = () => {{
      const has1 = op1.value !== "none";
      v1.style.display = has1 ? "block" : "none";
      v2.style.display = op1.value === "between" ? "block" : "none";
      jWrap.style.display = has1 ? "flex" : "none";
      op2.style.display = has1 ? "block" : "none";
      v21.style.display = (has1 && op2.value !== "none") ? "block" : "none";
      v22.style.display = (has1 && op2.value === "between") ? "block" : "none";
    }};
    op1.onchange = sync; op2.onchange = sync; sync();
    document.getElementById("cfNumClearBtn").onclick = () => {{ op1.value = "none"; v1.value = ""; v2.value = ""; op2.value = "none"; v21.value = ""; v22.value = ""; sync(); }};
  }}
}}
document.getElementById("cfApplyBtn").onclick = () => {{
  if (cfActiveType === "str") {{
    const all = [...document.querySelectorAll("#cfList input")];
    const checked = all.filter(i => i.checked).map(i => i.value);
    if (checked.length === all.length) delete colFilters[cfActiveKey];
    else colFilters[cfActiveKey] = {{ type: "str", set: new Set(checked) }};
  }} else {{
    const op = document.getElementById("cfNumOp").value;
    if (op === "none") delete colFilters[cfActiveKey];
    else {{
      const join = document.querySelector('input[name="cfNumJoin"]:checked')?.value || "AND";
      colFilters[cfActiveKey] = {{
        type: "num", op,
        v1: document.getElementById("cfNumVal1").value,
        v2: document.getElementById("cfNumVal2").value,
        join,
        op2: document.getElementById("cfNumOp2").value,
        v2_1: document.getElementById("cfNumVal2_1").value,
        v2_2: document.getElementById("cfNumVal2_2").value,
      }};
    }}
  }}
  cfMenu.style.display = "none";
  currentPage = 1;
  renderAll();
}};
document.getElementById("cfCancelBtn").onclick = () => {{ cfMenu.style.display = "none"; }};
cfMenu.onclick = (e) => e.stopPropagation();

// --- Collapsible Columns Visibility Picker on ALL tables ---
const cvMenu = document.getElementById("colVisMenu");
let cvTableId = null;

function applyTableColVisStyles() {{
  const css = [];
  for (const tid of ["expTable", "monthTable", "dailyTable"]) {{
    const hid = tableHiddenCols[tid];
    for (const idx of hid) {{
      css.push(`#${{tid}} th:nth-child(${{idx + 1}}), #${{tid}} td:nth-child(${{idx + 1}}) {{ display:none; }}`);
    }}
    const btn = document.querySelector(`.cols-btn[data-table="${{tid}}"]`);
    if (btn) btn.classList.toggle("has-hidden", hid.size > 0);
  }}
  const lBtn = document.querySelector('.cols-btn[data-table="ledgerTable"]');
  if (lBtn) lBtn.classList.toggle("has-hidden", tableHiddenCols.ledgerTable.size > 0);
  document.getElementById("colVisStyles").textContent = css.join("\\n");
}}

document.querySelectorAll(".cols-btn").forEach(btn => {{
  btn.onclick = (e) => {{
    e.stopPropagation();
    cvTableId = btn.dataset.table;
    const rect = btn.getBoundingClientRect();
    cvMenu.style.display = "flex";
    cvMenu.style.top = Math.min(window.innerHeight - 330, rect.bottom + 4) + "px";
    cvMenu.style.left = Math.max(8, rect.right - 235) + "px";
    const list = document.getElementById("cvList");
    const hid = tableHiddenCols[cvTableId];
    const labels = cvTableId === "ledgerTable"
      ? COLS.map(c => c.label)
      : [...document.querySelectorAll(`#${{cvTableId}} thead th`)].map(th => th.textContent);
    list.innerHTML = labels.map((lbl, idx) => `<label class="cf-item"><input type="checkbox" data-idx="${{idx}}" ${{!hid.has(idx)?'checked':''}} /><span>${{lbl}}</span></label>`).join("");
    list.querySelectorAll("input").forEach(cb => {{
      cb.onchange = () => {{
        const i = parseInt(cb.dataset.idx, 10);
        if (cb.checked) hid.delete(i); else hid.add(i);
        applyTableColVisStyles();
        if (cvTableId === "ledgerTable") {{ renderHeader(); renderTableOnly(); }}
      }};
    }});
  }};
}});
document.getElementById("cvShowAll").onclick = () => {{
  if (!cvTableId) return;
  tableHiddenCols[cvTableId].clear();
  cvMenu.querySelectorAll("input").forEach(cb => cb.checked = true);
  applyTableColVisStyles();
  if (cvTableId === "ledgerTable") {{ renderHeader(); renderTableOnly(); }}
}};
document.getElementById("cvReset").onclick = () => {{
  if (!cvTableId) return;
  tableHiddenCols[cvTableId].clear();
  if (cvTableId === "ledgerTable") COLS.forEach((c, i) => {{ if (!c.visible) tableHiddenCols.ledgerTable.add(i); }});
  applyTableColVisStyles();
  if (cvTableId === "ledgerTable") {{ renderHeader(); renderTableOnly(); }}
  cvMenu.style.display = "none";
}};
cvMenu.onclick = (e) => e.stopPropagation();
document.addEventListener("click", () => {{ cfMenu.style.display = "none"; cvMenu.style.display = "none"; }});

// Init default hidden columns for ledgerTable
COLS.forEach((c, i) => {{ if (!c.visible) tableHiddenCols.ledgerTable.add(i); }});

// Wire controls
["search","ambToggle","minPxToggle","minPxInput","sizeMode","riskInput","capInput","levInput","slotsSelect"].forEach(id => {{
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
document.getElementById("resetFiltersBtn").onclick = () => {{
  colFilters = {{}};
  document.getElementById("search").value = "";
  document.getElementById("ambToggle").checked = true;
  document.getElementById("minPxToggle").checked = false;
  currentPage = 1;
  renderAll();
}};
document.getElementById("downloadCsvBtn").onclick = () => {{
  const hidden = tableHiddenCols.ledgerTable;
  const vis = COLS.filter((_, i) => !hidden.has(i));
  const lines = [vis.map(c => c.label).join(",")];
  for (const t of lastFiltered) lines.push(vis.map(c => JSON.stringify(t[c.key] ?? "")).join(","));
  const blob = new Blob([lines.join("\\n")], {{ type: "text/csv;charset=utf-8;" }});
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url; a.download = "bof_pure_ledger_filtered.csv"; a.click();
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
    p.add_argument("--charts-dir", default="charts", help="Relative path to per-symbol charts directory")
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
        charts_dir=args.charts_dir,
    )


if __name__ == "__main__":
    main()
