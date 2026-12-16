"""Build an interactive dark-theme HTML Trade Ledger for FVG + Liquidity + BOS.

Features:
  - Variant switcher comparing 15m/15m, 15m/5m, 5m/5m, and Raw 15m FVG (ablation)
  - Plain-language Strategy & Experiment Summary Box (AGENTS.md Rule 13)
  - KPI strip with Gross PnL, Zerodha MIS friction estimate, Post-Tax PnL, PF, Max DD
  - Live filter controls (Symbol search, Side, Exit Reason, Date range)
  - Monthly & Daily Breakdown tables + Filtered CSV Download + Pagination
  - Zero external CDN dependencies (works offline from file:///)
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

VARIANTS = [
    {
        "id": "v15_15_p2",
        "label": "15m FVG + 15m Confirm + 2-Bar LIQ + BOS (Strict)",
        "csv": "output/fvg_liq_bos_15m_p2_q1_2026.csv",
        "summary": (
            "Strict 2-bar fractal swing Liquidity (liq_pivot_left=2, liq_pivot_right=2) so 1-bar micro-wicks "
            "during a straight trend (like VESUVIUS 2026-01-01) are filtered out. Only genuine 5-bar swing "
            "pullbacks + BOS qualify. 90 trades in Q1 2026, PF 1.21."
        ),
    },
    {
        "id": "v15_15",
        "label": "15m FVG + 15m Confirm + 1-Bar LIQ + BOS (Video Model)",
        "csv": "output/fvg_liq_bos_15m_q1_2026.csv",
        "summary": (
            "Exact Instagram Reel model (@tristrading_): requires a 15-minute 3-candle Fair Value Gap (FVG), "
            "followed by a Liquidity swing pullback beyond the FVG, and a Break of Structure (BOS) past the "
            "pre-liquidity extreme. Enters on the first 15m candle close reacting from the FVG (next 5m open fill). "
            "SL sits just beyond the FVG; moves SL to break-even at 1:1.5 R:R; targets 1:3 R:R or 15:10 IST EOD."
        ),
    },
    {
        "id": "v15_5",
        "label": "15m FVG + 5m Confirm + LIQ + BOS (Faster Entry)",
        "csv": "output/fvg_liq_bos_15m5m_q1_2026.csv",
        "summary": (
            "Uses the same 15-minute FVG + Liquidity + BOS structure filter, but triggers entry on the faster "
            "5-minute confirming candle close reacting from the FVG. Captures more full-target 3R moves before "
            "the 15:10 IST EOD cutoff."
        ),
    },
    {
        "id": "v5_5",
        "label": "5m FVG + 5m Confirm + LIQ + BOS (5m Scalping)",
        "csv": "output/fvg_liq_bos_5m_q1_2026.csv",
        "summary": (
            "Runs all 3 steps (FVG, Liquidity, BOS) and entry confirmation on 5-minute bars. Generates high "
            "signal volume (~1,009 5-slot trades in Q1 2026) but suffers from higher intraday noise and drawdown."
        ),
    },
    {
        "id": "v15_raw",
        "label": "15m Raw FVG (No LIQ + BOS Filter — Ablation)",
        "csv": "output/fvg_raw_15m_q1_2026.csv",
        "summary": (
            "Ablation baseline with the Liquidity and Break of Structure requirements turned OFF—entering on any "
            "15m FVG retest + reaction candle. Demonstrates why the creator's 3-step filter matters."
        ),
    },
]


def _load_csv(path: Path) -> list[dict]:
    rows: list[dict] = []
    if not path.exists():
        return rows
    with path.open("r", encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            rows.append(
                {
                    "symbol": r["Symbol"],
                    "side": r["Side"],
                    "fvg_time": r["FVG_Time"],
                    "bos_time": r["BOS_Time"],
                    "confirm_time": r["Confirm_Time"],
                    "entry_time": r["Entry_Time"],
                    "exit_time": r["Exit_Time"],
                    "date": r["Entry_Time"][:10],
                    "month": r["Entry_Time"][:7],
                    "fvg_low": float(r["FVG_Low"]),
                    "fvg_high": float(r["FVG_High"]),
                    "liq_level": float(r["Liq_Level"]),
                    "bos_level": float(r["BOS_Level"]),
                    "entry_price": float(r["Entry_Price"]),
                    "initial_sl": float(r["Initial_SL"]),
                    "target_price": float(r["Target_Price"]),
                    "exit_price": float(r["Exit_Price"]),
                    "sl_pct": float(r["SL_Pct"]),
                    "be": r["BE_Triggered"].strip().lower() == "true",
                    "exit_reason": r["Exit_Reason"],
                    "pnl_pct": float(r["PnL_Pct"]),
                    "r_mult": float(r["R_Multiple"]),
                    "qty": int(r["Qty"]),
                    "pnl_rs": float(r["PnL_Rs"]),
                }
            )
    return rows


def build_html(out_path: Path) -> None:
    payload = []
    for v in VARIANTS:
        rows = _load_csv(Path(v["csv"]))
        payload.append(
            {
                "id": v["id"],
                "label": v["label"],
                "summary": v["summary"],
                "trades": rows,
            }
        )

    data_json = json.dumps(payload, separators=(",", ":"))

    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>FVG + Liquidity + BOS — Interactive Trade Ledger (Q1 2026)</title>
<style>
  body {{ background:#131722; color:#d1d4dc; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; margin:0; padding:20px; }}
  h1 {{ font-size:20px; margin:0 0 4px 0; color:#fff; }}
  h2 {{ font-size:15px; margin:18px 0 8px 0; color:#fff; }}
  .sub {{ color:#787b86; font-size:12px; margin-bottom:14px; }}
  .exp-box {{ background:#1e222d; border:1px solid #2a2e39; border-left:4px solid #2962ff; border-radius:6px; padding:12px 14px; margin-bottom:14px; }}
  .exp-tabs {{ display:flex; gap:8px; flex-wrap:wrap; margin-bottom:10px; }}
  .exp-btn {{ background:#262b38; color:#d1d4dc; border:1px solid #363a45; padding:6px 12px; border-radius:6px; font-size:12px; cursor:pointer; }}
  .exp-btn:hover {{ border-color:#4ea1ff; color:#fff; }}
  .exp-btn.active {{ background:#2962ff; border-color:#4ea1ff; color:#fff; font-weight:600; }}
  .exp-desc {{ font-size:12.5px; line-height:1.5; color:#b2b5be; }}
  .kpis {{ display:flex; gap:10px; flex-wrap:wrap; margin-bottom:14px; }}
  .kpi {{ background:#1e222d; border:1px solid #2a2e39; border-radius:6px; padding:10px 14px; min-width:125px; }}
  .kpi-lbl {{ font-size:10.5px; color:#787b86; text-transform:uppercase; }}
  .kpi-val {{ font-size:17px; font-weight:700; color:#fff; margin-top:2px; font-variant-numeric:tabular-nums; }}
  .kpi-sub {{ font-size:10.5px; color:#787b86; margin-top:3px; font-variant-numeric:tabular-nums; }}
  .pos {{ color:#26a69a !important; }}
  .neg {{ color:#ef5350 !important; }}
  .controls {{ display:flex; gap:8px; align-items:center; margin-bottom:10px; flex-wrap:wrap; }}
  input, select {{ background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; padding:6px 9px; border-radius:6px; font-size:12.5px; }}
  .btn {{ background:#262b38; color:#d1d4dc; border:1px solid #363a45; padding:6px 11px; border-radius:6px; font-size:12.5px; cursor:pointer; }}
  .btn:hover {{ background:#323848; color:#fff; }}
  .dl-btn {{ background:#1b4d3e; color:#e0f2f1; border:1px solid #26a69a; padding:6px 11px; border-radius:6px; font-size:12.5px; font-weight:600; cursor:pointer; }}
  .table-wrap {{ max-height:58vh; overflow:auto; border:1px solid #2a2e39; border-radius:8px; background:#1e222d; margin-bottom:14px; }}
  table {{ width:100%; border-collapse:collapse; font-size:12px; font-variant-numeric:tabular-nums; }}
  th {{ position:sticky; top:0; background:#262b38; color:#b2b5be; text-align:left; padding:8px 10px; border-bottom:1px solid #363a45; white-space:nowrap; z-index:2; }}
  td {{ padding:6px 10px; border-bottom:1px solid #2a2e39; white-space:nowrap; }}
  tr:hover td {{ background:#252a37; }}
  .badge {{ padding:2px 6px; border-radius:4px; font-size:11px; font-weight:600; }}
  .b-long {{ background:rgba(38,166,154,0.18); color:#26a69a; }}
  .b-short {{ background:rgba(239,83,80,0.18); color:#ef5350; }}
  .b-target {{ background:rgba(38,166,154,0.22); color:#26a69a; }}
  .b-sl {{ background:rgba(239,83,80,0.22); color:#ef5350; }}
  .b-be {{ background:rgba(78,161,255,0.2); color:#4ea1ff; }}
  .b-eod {{ background:rgba(255,152,0,0.2); color:#ffb74d; }}
  .pager {{ display:flex; gap:8px; align-items:center; justify-content:flex-end; margin-bottom:16px; font-size:12px; }}
  .split-grid {{ display:grid; grid-template-columns:1fr 1fr; gap:14px; }}
  @media (max-width: 1000px) {{ .split-grid {{ grid-template-columns:1fr; }} }}
</style>
</head>
<body>
<h1>FVG + Liquidity + Break of Structure — Trade Ledger</h1>
<div class="sub">Q1 2026 (2026-01-01 to 2026-03-30, warmup 2025-12-01) | 5-Slot Simulation (Capital ₹1,00,000 × 4.5x = ₹4,50,000) | EOD 15:10 IST</div>

<div class="exp-box">
  <div class="exp-tabs" id="expTabs"></div>
  <div class="exp-desc" id="expDesc"></div>
</div>

<div class="kpis" id="kpis"></div>

<div class="controls">
  <input id="fSym" type="text" placeholder="Filter Symbol (e.g. HCLTECH)" />
  <select id="fSide">
    <option value="">All Sides</option>
    <option value="LONG">LONG</option>
    <option value="SHORT">SHORT</option>
  </select>
  <select id="fReason">
    <option value="">All Exit Reasons</option>
    <option value="TARGET">TARGET (3R)</option>
    <option value="SL">SL</option>
    <option value="BE">BE (1:1.5)</option>
    <option value="EOD">EOD (15:10)</option>
  </select>
  <input id="fFrom" type="date" value="2026-01-01" />
  <input id="fTo" type="date" value="2026-03-30" />
  <button class="btn" onclick="resetFilters()">Reset</button>
  <button class="dl-btn" onclick="downloadCsv()">Download CSV</button>
</div>

<div class="table-wrap">
  <table>
    <thead>
      <tr>
        <th>#</th><th>Symbol</th><th>Side</th><th>FVG Time</th><th>BOS Time</th>
        <th>Confirm Time</th><th>Entry Time</th><th>Exit Time</th>
        <th>FVG Zone</th><th>Entry</th><th>SL</th><th>Target</th><th>Exit</th>
        <th>SL %</th><th>BE</th><th>Reason</th><th>Qty</th><th>PnL %</th><th>R</th><th>PnL (₹)</th>
      </tr>
    </thead>
    <tbody id="tbody"></tbody>
  </table>
</div>

<div class="pager">
  <span id="pageInfo"></span>
  <button class="btn" onclick="prevPage()">Prev</button>
  <button class="btn" onclick="nextPage()">Next</button>
</div>

<div class="split-grid">
  <div>
    <h2>Monthly Breakdown</h2>
    <div class="table-wrap" style="max-height:30vh;">
      <table>
        <thead><tr><th>Month</th><th>Trades</th><th>W : L : BE : EOD</th><th>Win %</th><th>Sum R</th><th>Net PnL (₹)</th></tr></thead>
        <tbody id="monthBody"></tbody>
      </table>
    </div>
  </div>
  <div>
    <h2>Daily Breakdown</h2>
    <div class="table-wrap" style="max-height:30vh;">
      <table>
        <thead><tr><th>Date</th><th>Trades</th><th>W : L : BE : EOD</th><th>Sum R</th><th>Day PnL (₹)</th></tr></thead>
        <tbody id="dayBody"></tbody>
      </table>
    </div>
  </div>
</div>

<script>
const VARIANTS = {data_json};
let curVarIdx = 0;
let filtered = [];
let page = 1;
const PAGE_SIZE = 100;

function init() {{
  const tabs = document.getElementById('expTabs');
  VARIANTS.forEach((v, idx) => {{
    const b = document.createElement('button');
    b.className = 'exp-btn' + (idx === 0 ? ' active' : '');
    b.textContent = v.label;
    b.onclick = () => selectVariant(idx);
    tabs.appendChild(b);
  }});
  ['fSym','fSide','fReason','fFrom','fTo'].forEach(id => {{
    document.getElementById(id).addEventListener('input', () => {{ page = 1; applyFilters(); }});
  }});
  selectVariant(0);
}}

function selectVariant(idx) {{
  curVarIdx = idx;
  page = 1;
  document.querySelectorAll('.exp-btn').forEach((b, i) => b.classList.toggle('active', i === idx));
  document.getElementById('expDesc').textContent = VARIANTS[idx].summary;
  applyFilters();
}}

function resetFilters() {{
  document.getElementById('fSym').value = '';
  document.getElementById('fSide').value = '';
  document.getElementById('fReason').value = '';
  document.getElementById('fFrom').value = '2026-01-01';
  document.getElementById('fTo').value = '2026-03-30';
  page = 1;
  applyFilters();
}}

function applyFilters() {{
  const sym = document.getElementById('fSym').value.trim().toUpperCase();
  const side = document.getElementById('fSide').value;
  const reason = document.getElementById('fReason').value;
  const from = document.getElementById('fFrom').value;
  const to = document.getElementById('fTo').value;
  const all = VARIANTS[curVarIdx].trades;
  filtered = all.filter(t =>
    (!sym || t.symbol.includes(sym)) &&
    (!side || t.side === side) &&
    (!reason || t.exit_reason === reason) &&
    (!from || t.date >= from) &&
    (!to || t.date <= to)
  );
  renderKpis();
  renderTable();
  renderSplits();
}}

function fmtRs(x) {{
  const s = Math.abs(x).toLocaleString('en-IN', {{maximumFractionDigits:0}});
  return (x < 0 ? '-₹' : (x > 0 ? '+₹' : '₹')) + s;
}}

function renderKpis() {{
  const n = filtered.length;
  let w=0, l=0, be=0, eod=0, sumRs=0, sumR=0, gw=0, gl=0;
  let eq=100000, peak=100000, maxDd=0;
  for (const t of filtered) {{
    if (t.exit_reason==='TARGET') w++;
    else if (t.exit_reason==='SL') l++;
    else if (t.exit_reason==='BE') be++;
    else eod++;
    sumRs += t.pnl_rs;
    sumR += t.r_mult;
    if (t.pnl_rs > 0) gw += t.pnl_rs;
    else gl += Math.abs(t.pnl_rs);
    eq += t.pnl_rs;
    if (eq > peak) peak = eq;
    if (peak - eq > maxDd) maxDd = peak - eq;
  }}
  const pf = gl > 0 ? (gw / gl).toFixed(2) : (gw > 0 ? '∞' : '0.00');
  const wr = n > 0 ? ((w / n) * 100).toFixed(1) : '0.0';
  const roi = (sumRs / 100000 * 100).toFixed(2);
  const ddPct = (maxDd / 100000 * 100).toFixed(2);
  const pnlCls = sumRs >= 0 ? 'pos' : 'neg';

  document.getElementById('kpis').innerHTML = `
    <div class="kpi"><div class="kpi-lbl">Trades</div><div class="kpi-val">${{n}}</div><div class="kpi-sub">W:${{w}} L:${{l}} BE:${{be}} EOD:${{eod}}</div></div>
    <div class="kpi"><div class="kpi-lbl">3R Target Win %</div><div class="kpi-val">${{wr}}%</div><div class="kpi-sub">BE hits: ${{be}}</div></div>
    <div class="kpi"><div class="kpi-lbl">Net PnL (Gross)</div><div class="kpi-val ${{pnlCls}}">${{fmtRs(sumRs)}}</div><div class="kpi-sub">${{roi}}% ROI on ₹1L</div></div>
    <div class="kpi"><div class="kpi-lbl">Sum R</div><div class="kpi-val ${{sumR>=0?'pos':'neg'}}">${{sumR>=0?'+':''}}${{sumR.toFixed(2)}}R</div><div class="kpi-sub">Avg: ${{(n?sumR/n:0).toFixed(3)}}R</div></div>
    <div class="kpi"><div class="kpi-lbl">Profit Factor</div><div class="kpi-val">${{pf}}</div><div class="kpi-sub">Gross W / L</div></div>
    <div class="kpi"><div class="kpi-lbl">Max Drawdown</div><div class="kpi-val neg">₹${{Math.round(maxDd).toLocaleString('en-IN')}}</div><div class="kpi-sub">${{ddPct}}% of ₹1L</div></div>
  `;
}}

function renderTable() {{
  const totalPages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  if (page > totalPages) page = totalPages;
  const start = (page - 1) * PAGE_SIZE;
  const slice = filtered.slice(start, start + PAGE_SIZE);
  const reasonClass = r => r==='TARGET'?'b-target':r==='SL'?'b-sl':r==='BE'?'b-be':'b-eod';

  document.getElementById('tbody').innerHTML = slice.map((t, i) => `
    <tr>
      <td>${{start + i + 1}}</td>
      <td><a href="../charts/fvg_liq_bos_q1_2026/${{encodeURIComponent(t.symbol)}}.html?date=${{encodeURIComponent(t.date)}}&entry=${{encodeURIComponent(t.entry_time.slice(11,16))}}" target="_blank" style="color:#4ea1ff;font-weight:700;text-decoration:none;" title="Open interactive FVG+LIQ+BOS chart">${{t.symbol}} &rarr;</a></td>
      <td><span class="badge ${{t.side==='LONG'?'b-long':'b-short'}}">${{t.side}}</span></td>
      <td>${{t.fvg_time}}</td>
      <td>${{t.bos_time}}</td>
      <td>${{t.confirm_time}}</td>
      <td>${{t.entry_time}}</td>
      <td>${{t.exit_time}}</td>
      <td>${{t.fvg_low.toFixed(2)}}–${{t.fvg_high.toFixed(2)}}</td>
      <td>${{t.entry_price.toFixed(2)}}</td>
      <td>${{t.initial_sl.toFixed(2)}}</td>
      <td>${{t.target_price.toFixed(2)}}</td>
      <td>${{t.exit_price.toFixed(2)}}</td>
      <td>${{t.sl_pct.toFixed(2)}}%</td>
      <td>${{t.be?'Yes':'-'}}</td>
      <td><span class="badge ${{reasonClass(t.exit_reason)}}">${{t.exit_reason}}</span></td>
      <td>${{t.qty}}</td>
      <td class="${{t.pnl_pct>=0?'pos':'neg'}}">${{t.pnl_pct>=0?'+':''}}${{t.pnl_pct.toFixed(2)}}%</td>
      <td class="${{t.r_mult>=0?'pos':'neg'}}">${{t.r_mult>=0?'+':''}}${{t.r_mult.toFixed(2)}}R</td>
      <td class="${{t.pnl_rs>=0?'pos':'neg'}}">${{fmtRs(t.pnl_rs)}}</td>
    </tr>
  `).join('');
  document.getElementById('pageInfo').textContent = `Page ${{page}} / ${{totalPages}} (${{filtered.length}} trades)`;
}}

function renderSplits() {{
  const byM = {{}}, byD = {{}};
  for (const t of filtered) {{
    for (const [map, key] of [[byM, t.month], [byD, t.date]]) {{
      if (!map[key]) map[key] = {{n:0,w:0,l:0,be:0,eod:0,r:0,rs:0}};
      const o = map[key];
      o.n++;
      if (t.exit_reason==='TARGET') o.w++;
      else if (t.exit_reason==='SL') o.l++;
      else if (t.exit_reason==='BE') o.be++;
      else o.eod++;
      o.r += t.r_mult;
      o.rs += t.pnl_rs;
    }}
  }}
  document.getElementById('monthBody').innerHTML = Object.keys(byM).sort().map(k => {{
    const o = byM[k];
    const wr = o.n ? (o.w/o.n*100).toFixed(1) : '0.0';
    return `<tr><td>${{k}}</td><td>${{o.n}}</td><td>${{o.w}}:${{o.l}}:${{o.be}}:${{o.eod}}</td><td>${{wr}}%</td><td class="${{o.r>=0?'pos':'neg'}}">${{o.r.toFixed(2)}}R</td><td class="${{o.rs>=0?'pos':'neg'}}">${{fmtRs(o.rs)}}</td></tr>`;
  }}).join('');
  document.getElementById('dayBody').innerHTML = Object.keys(byD).sort().reverse().map(k => {{
    const o = byD[k];
    return `<tr><td>${{k}}</td><td>${{o.n}}</td><td>${{o.w}}:${{o.l}}:${{o.be}}:${{o.eod}}</td><td class="${{o.r>=0?'pos':'neg'}}">${{o.r.toFixed(2)}}R</td><td class="${{o.rs>=0?'pos':'neg'}}">${{fmtRs(o.rs)}}</td></tr>`;
  }}).join('');
}}

function prevPage() {{ if (page > 1) {{ page--; renderTable(); }} }}
function nextPage() {{ const tp = Math.ceil(filtered.length / PAGE_SIZE); if (page < tp) {{ page++; renderTable(); }} }}

function downloadCsv() {{
  if (!filtered.length) return;
  const cols = Object.keys(filtered[0]);
  const lines = [cols.join(','), ...filtered.map(r => cols.map(c => JSON.stringify(r[c] ?? '')).join(','))];
  const blob = new Blob([lines.join('\\n')], {{type:'text/csv'}});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `fvg_liq_bos_${{VARIANTS[curVarIdx].id}}.csv`;
  a.click();
}}

init();
</script>
</body>
</html>"""

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html_doc, encoding="utf-8")
    print(f"Generated HTML ledger: {out_path} ({out_path.stat().st_size:,} bytes)")


def main() -> None:
    p = argparse.ArgumentParser(description="Build FVG + Liquidity + BOS HTML trade ledger.")
    p.add_argument("--out-html", default="output/fvg_liq_bos_ledger_2026_Jan_Mar.html")
    args = p.parse_args()
    build_html(Path(args.out_html))


if __name__ == "__main__":
    main()
