"""Generate Mutual-Fund-Style Institutional Factsheet (`strategy_analysis/MUTUAL_FUND_FACTSHEET_10Y.html`).

Reuses `MicroCacheEngine` (`live_engine/ledger_server.py`) and Nifty 50 benchmark helpers
(`strategy_analysis/institutional_evaluator.py`) to produce a self-contained offline HTML
factsheet with:
- Strategy rule card & institutional KPIs
- 5 Mutual-fund-style SVG charts (Growth of Rs.1L vs Nifty 50, Drawdown %, 3Y Rolling Returns,
  Calendar-Year Returns vs Nifty 50, Monthly Return Heatmap)
- Full 131-month Month-by-Month Performance Table (2016-01 .. 2026-11)
- Instant switcher across Top Institutional Finalists (#1, #3, #6, and #7 Live Baseline)
"""

from __future__ import annotations

import json
import math
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live_engine.ledger_server import MicroCacheEngine
from strategy_analysis.institutional_evaluator import (
    BASE_CAPITAL,
    M1_PATH,
    SIG_PATH,
    _compute_metrics,
    _load_nifty_monthly,
)
from strategy_analysis.phase2_survival_and_hedge import _simulate_risk_and_cb

OUT_HTML = ROOT / "strategy_analysis" / "MUTUAL_FUND_FACTSHEET_10Y.html"

FINALISTS = [
    {
        "id": "p2_c3_hedged",
        "mode": "phase2",
        "risk_pct": 0.005,
        "mo_cb_pct": 5.0,
        "hedge_nifty": 0.5,
        "title": "[Phase 2 Best] C3 Fixed 3.0% | 0.50% Risk | -5% Monthly CB | 50% Nifty 50 Hedge",
        "verdict": "SURVIVABLE PORTFOLIO — AvgAnn +62.6% | 3Y Min +12.3% (9/9) | TrueYrDD 27.1% | Sharpe 1.06",
        "rules": {
            "Side & Trend": "SHORT only | pdf_regime (Down & Sideways)",
            "Entry & SL": "Band 0.00-0.10% | VRZ + 0.25% fixed SL | Fixed 3.0% Target",
            "Risk & Circuit Breaker": "0.50% Risk/Trade | -5% Monthly DD Circuit Breaker | Cutoff 14:00",
            "Hedge Overlay": "50% Passive Nifty 50 Core + BOF Intraday Overlay (pledged margin)",
        },
        "params": {
            "from_date": "2016-01-01", "to_date": "2026-12-01", "variant": "pdf_regime", "side": "SHORT",
            "entry_mode": "vrz_band", "entry_vrz_min_pct": 0.0, "entry_vrz_max_pct": 0.10,
            "sl_mode": "vrz", "sl_pct": 0.25, "target_mode": "fixed_pct", "fixed_target_pct": 3.0,
            "cutoff_time": "14:00", "eod_time": "15:10", "min_risk_pct": 0.0, "min_speed": 0.0,
            "max_concurrent": 0, "compound_yearly": False, "capital": BASE_CAPITAL, "leverage": 4.5,
        },
    },
    {
        "id": "p2_c3_standalone",
        "mode": "phase2",
        "risk_pct": 0.005,
        "mo_cb_pct": 5.0,
        "hedge_nifty": 0.0,
        "title": "[Phase 2 Standalone] C3 Fixed 3.0% | 0.50% Risk | -5% Monthly CB (No Hedge)",
        "verdict": "STANDALONE RISK-CAPPED — AvgAnn +53.4% | 3Y Min +5.4% (9/9) | TrueYrDD 44.2% | Sharpe 0.89",
        "rules": {
            "Side & Trend": "SHORT only | pdf_regime (Down & Sideways)",
            "Entry & SL": "Band 0.00-0.10% | VRZ + 0.25% fixed SL | Fixed 3.0% Target",
            "Risk & Circuit Breaker": "0.50% Risk/Trade | -5% Monthly DD Circuit Breaker | Cutoff 14:00",
            "Hedge Overlay": "None (100% Standalone BOF)",
        },
        "params": {
            "from_date": "2016-01-01", "to_date": "2026-12-01", "variant": "pdf_regime", "side": "SHORT",
            "entry_mode": "vrz_band", "entry_vrz_min_pct": 0.0, "entry_vrz_max_pct": 0.10,
            "sl_mode": "vrz", "sl_pct": 0.25, "target_mode": "fixed_pct", "fixed_target_pct": 3.0,
            "cutoff_time": "14:00", "eod_time": "15:10", "min_risk_pct": 0.0, "min_speed": 0.0,
            "max_concurrent": 0, "compound_yearly": False, "capital": BASE_CAPITAL, "leverage": 4.5,
        },
    },
    {
        "id": "cand_1",
        "title": "#1 Top Institutional Overall (SHORT pdf_regime | Band 0.00-0.10% | VRZ+0.25% | Fixed 2.0%)",
        "verdict": "PASS — Top Overall (9/11 Positive Yrs, 3Y Min +124.9%, Sharpe 1.25)",
        "rules": {
            "Side": "SHORT only",
            "Trend Filter": "pdf_regime (trades Down & Sideways; skips Up)",
            "Entry Rule": "Near-VRZ Band 0.00% – 0.10% below VRZ High",
            "Stop-Loss": "VRZ High + 0.25% fixed",
            "Target": "Fixed 2.0% move",
            "Causal Filters": "Min Risk >= 0.0%, Min Speed >= 0.0x, Cutoff 14:00, EOD 15:10",
            "Sizing & Slots": "Max Conc = 1, 4.5x Leverage, Yearly Compounding (Rs.1,00,000 base)",
        },
        "params": {
            "from_date": "2016-01-01", "to_date": "2026-12-01", "variant": "pdf_regime", "side": "SHORT",
            "entry_mode": "vrz_band", "entry_vrz_min_pct": 0.0, "entry_vrz_max_pct": 0.10,
            "sl_mode": "vrz", "sl_pct": 0.25, "target_mode": "fixed_pct", "fixed_target_pct": 2.0,
            "cutoff_time": "14:00", "eod_time": "15:10", "min_risk_pct": 0.0, "min_speed": 0.0,
            "max_concurrent": 1, "compound_yearly": True, "capital": BASE_CAPITAL, "leverage": 4.5,
        },
    },
    {
        "id": "cand_3",
        "title": "#3 Highest Sharpe & Net PnL (SHORT pdf_regime | Band 0.00-0.10% | VRZ+0.25% | Fixed 3.0%)",
        "verdict": "PASS — Highest Sharpe (1.32) & Net PnL (Rs.79.49L, 8/11 Positive Yrs)",
        "rules": {
            "Side": "SHORT only",
            "Trend Filter": "pdf_regime (trades Down & Sideways; skips Up)",
            "Entry Rule": "Near-VRZ Band 0.00% – 0.10% below VRZ High",
            "Stop-Loss": "VRZ High + 0.25% fixed",
            "Target": "Fixed 3.0% move",
            "Causal Filters": "Min Risk >= 0.0%, Min Speed >= 0.0x, Cutoff 14:00, EOD 15:10",
            "Sizing & Slots": "Max Conc = 1, 4.5x Leverage, Yearly Compounding (Rs.1,00,000 base)",
        },
        "params": {
            "from_date": "2016-01-01", "to_date": "2026-12-01", "variant": "pdf_regime", "side": "SHORT",
            "entry_mode": "vrz_band", "entry_vrz_min_pct": 0.0, "entry_vrz_max_pct": 0.10,
            "sl_mode": "vrz", "sl_pct": 0.25, "target_mode": "fixed_pct", "fixed_target_pct": 3.0,
            "cutoff_time": "14:00", "eod_time": "15:10", "min_risk_pct": 0.0, "min_speed": 0.0,
            "max_concurrent": 1, "compound_yearly": True, "capital": BASE_CAPITAL, "leverage": 4.5,
        },
    },
    {
        "id": "cand_6",
        "title": "#6 Lowest Drawdown (SHORT pdf_regime | Band 0.10-0.30% | VRZ+0.25% | Fixed 3.0% | Spd>=0.7x)",
        "verdict": "PASS — Lowest Max DD (20.5%, Rs.2.23L) & Highest Min 3Y Rolling (+142.5%)",
        "rules": {
            "Side": "SHORT only",
            "Trend Filter": "pdf_regime (trades Down & Sideways; skips Up)",
            "Entry Rule": "Near-VRZ Band 0.10% – 0.30% below VRZ High",
            "Stop-Loss": "VRZ High + 0.25% fixed",
            "Target": "Fixed 3.0% move",
            "Causal Filters": "Min Risk >= 0.0%, Min Speed >= 0.70x, Cutoff 14:00, EOD 15:10",
            "Sizing & Slots": "Max Conc = 1, 4.5x Leverage, Yearly Compounding (Rs.1,00,000 base)",
        },
        "params": {
            "from_date": "2016-01-01", "to_date": "2026-12-01", "variant": "pdf_regime", "side": "SHORT",
            "entry_mode": "vrz_band", "entry_vrz_min_pct": 0.10, "entry_vrz_max_pct": 0.30,
            "sl_mode": "vrz", "sl_pct": 0.25, "target_mode": "fixed_pct", "fixed_target_pct": 3.0,
            "cutoff_time": "14:00", "eod_time": "15:10", "min_risk_pct": 0.0, "min_speed": 0.7,
            "max_concurrent": 1, "compound_yearly": True, "capital": BASE_CAPITAL, "leverage": 4.5,
        },
    },
    {
        "id": "live_base",
        "title": "#7 Current Live EC2 Baseline (SHORT all | Band 0.10-0.20% | Extreme | 3.0R | Rk>=0.5% | Spd>=0.7x)",
        "verdict": "PASS — Current Live EC2 Strategy (9/11 Positive Yrs, Sharpe 1.02, DD 32.7%)",
        "rules": {
            "Side": "SHORT only",
            "Trend Filter": "all (Up, Down, Sideways)",
            "Entry Rule": "Near-VRZ Band 0.10% – 0.20% below VRZ High",
            "Stop-Loss": "Extreme Candle (2-bar BO+Fail high)",
            "Target": "3.0R Risk Multiple",
            "Causal Filters": "Min Risk >= 0.50%, Min Speed >= 0.70x, Cutoff 14:00, EOD 15:10",
            "Sizing & Slots": "Max Conc = 1, 4.5x Leverage, Yearly Compounding (Rs.1,00,000 base)",
        },
        "params": {
            "from_date": "2016-01-01", "to_date": "2026-12-01", "variant": "all", "side": "SHORT",
            "entry_mode": "vrz_band", "entry_vrz_min_pct": 0.10, "entry_vrz_max_pct": 0.20,
            "sl_mode": "extreme", "sl_pct": 0.0, "target_mode": "r_mult", "reward_r": 3.0,
            "cutoff_time": "14:00", "eod_time": "15:10", "min_risk_pct": 0.5, "min_speed": 0.7,
            "max_concurrent": 1, "compound_yearly": True, "capital": BASE_CAPITAL, "leverage": 4.5,
        },
    },
]


def _build_series(trades: list[dict], nifty_m: dict[str, float]) -> dict:
    all_months = sorted(nifty_m.keys())
    all_years = sorted({m[:4] for m in all_months})
    mo_stats: dict[str, dict] = {
        m: {"t": 0, "w": 0, "r": 0.0, "g": 0.0, "f": 0.0, "n": 0.0} for m in all_months
    }
    for t in trades:
        ym = t["date"][:7]
        if ym not in mo_stats:
            continue
        s = mo_stats[ym]
        s["t"] += 1
        if float(t["net"]) > 0:
            s["w"] += 1
        s["r"] += float(t["r_val"])
        s["g"] += float(t["gross"])
        s["f"] += float(t["fric"])
        s["n"] += float(t["net"])

    cum_strat = BASE_CAPITAL
    peak_strat = BASE_CAPITAL
    cum_nifty = BASE_CAPITAL
    monthly_rows: list[dict] = []
    yr_net: dict[str, float] = defaultdict(float)
    yr_nifty_comp: dict[str, float] = defaultdict(lambda: 1.0)

    for m in all_months:
        st = mo_stats[m]
        nr = nifty_m[m]
        cum_strat += st["n"]
        if cum_strat > peak_strat:
            peak_strat = cum_strat
        dd_pct = round((peak_strat - cum_strat) / peak_strat * 100.0, 2) if peak_strat > 0 else 0.0
        cum_nifty *= (1.0 + nr)
        yr = m[:4]
        yr_net[yr] += st["n"]
        yr_nifty_comp[yr] *= (1.0 + nr)
        s_ret_pct = round(st["n"] / BASE_CAPITAL * 100.0, 2)
        n_ret_pct = round(nr * 100.0, 2)
        monthly_rows.append({
            "ym": m,
            "t": st["t"],
            "w": st["w"],
            "wr": round(st["w"] / max(1, st["t"]) * 100.0, 1),
            "r": round(st["r"], 2),
            "g": round(st["g"], 2),
            "f": round(st["f"], 2),
            "n": round(st["n"], 2),
            "s_ret": s_ret_pct,
            "n_ret": n_ret_pct,
            "alpha": round(s_ret_pct - n_ret_pct, 2),
            "cum_s": round(cum_strat, 2),
            "cum_n": round(cum_nifty, 2),
            "dd_pct": dd_pct,
        })

    yearly_rows = []
    for y in all_years:
        s_yr_pct = round(yr_net[y] / BASE_CAPITAL * 100.0, 1)
        n_yr_pct = round((yr_nifty_comp[y] - 1.0) * 100.0, 1)
        yearly_rows.append({"yr": y, "s_pct": s_yr_pct, "n_pct": n_yr_pct, "net": round(yr_net[y], 2)})

    roll_3y = []
    for i in range(len(all_years) - 2):
        lbl = f"{all_years[i]}-{all_years[i+2]}"
        s3 = round(sum(yearly_rows[j]["s_pct"] for j in range(i, i + 3)) / 3.0, 1)
        n3 = round(sum(yearly_rows[j]["n_pct"] for j in range(i, i + 3)) / 3.0, 1)
        roll_3y.append({"lbl": lbl, "s_pct": s3, "n_pct": n3})

    return {
        "metrics": _compute_metrics(trades, nifty_m),
        "monthly": monthly_rows,
        "yearly": yearly_rows,
        "roll_3y": roll_3y,
    }


HTML_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>BOF 30m Institutional Mutual-Fund Factsheet (2016–2026)</title>
<style>
  :root { --bg:#f8fafc; --card:#ffffff; --border:#e2e8f0; --text:#0f172a; --muted:#475569; --blue:#1d4ed8; --slate:#64748b; --green:#15803d; --red:#b91c1c; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:Segoe UI,system-ui,sans-serif; background:var(--bg); color:var(--text); padding:20px; }
  .wrap { max-width:1320px; margin:0 auto; }
  .hdr { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; background:#0f172a; color:#fff; padding:18px 22px; border-radius:12px; margin-bottom:16px; }
  .hdr h1 { margin:0; font-size:20px; }
  .hdr select { background:#1e293b; color:#fff; border:1px solid #334155; border-radius:8px; padding:8px 12px; font-size:13px; max-width:580px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:16px; margin-bottom:16px; box-shadow:0 1px 2px rgba(15,23,42,.04); }
  .card h3 { margin:0 0 10px; font-size:15px; border-bottom:1px solid var(--border); padding-bottom:6px; }
  .kpis { display:grid; grid-template-columns:repeat(auto-fit, minmax(150px, 1fr)); gap:10px; margin-bottom:14px; }
  .kpi { background:#f1f5f9; border:1px solid var(--border); border-radius:8px; padding:10px 12px; }
  .kpi .lbl { font-size:11px; color:var(--muted); text-transform:uppercase; }
  .kpi .val { font-size:17px; font-weight:700; margin-top:3px; }
  .pos { color:var(--green); } .neg { color:var(--red); }
  .rules-grid { display:grid; grid-template-columns:repeat(auto-fit, minmax(260px, 1fr)); gap:8px; font-size:12px; }
  .rule-item { background:#f8fafc; border:1px solid var(--border); border-radius:6px; padding:8px 10px; }
  .charts-2 { display:grid; grid-template-columns:1fr 1fr; gap:14px; }
  @media (max-width: 960px) { .charts-2 { grid-template-columns:1fr; } }
  table { width:100%; border-collapse:collapse; font-size:12px; }
  th, td { border-bottom:1px solid var(--border); padding:6px 8px; text-align:right; }
  th { background:#0f172a; color:#fff; position:sticky; top:0; }
  .tal { text-align:left; }
  .hm-cell { text-align:center; font-weight:600; font-size:11px; border:1px solid #e2e8f0; }
  .scroll-tbl { max-height:480px; overflow-y:auto; border:1px solid var(--border); border-radius:8px; }
</style></head><body><div class="wrap">
  <div class="hdr">
    <div>
      <h1>BOF 30m Institutional Factsheet &amp; Monthly Performance (`2016–2026`)</h1>
      <div style="font-size:12px;color:#94a3b8;margin-top:4px;">Benchmark: Nifty 50 (`11.5%` CAGR, `11/11` Positive Years) &middot; Base Capital: Rs.1,00,000/yr</div>
    </div>
    <div>
      <select id="candSel" onchange="renderAll()"></select>
    </div>
  </div>

  <div class="card">
    <h3 id="stratTitle">Strategy Details</h3>
    <div id="verdictBadge" style="font-size:13px;font-weight:700;color:#15803d;margin-bottom:10px;"></div>
    <div class="rules-grid" id="rulesGrid"></div>
  </div>

  <div class="kpis" id="kpiGrid"></div>

  <div class="charts-2">
    <div class="card"><h3>Growth of Rs.1,00,000: Strategy vs Nifty 50</h3><div id="chGrowth"></div></div>
    <div class="card"><h3>Underwater / Drawdown Curve (%)</h3><div id="chDD"></div></div>
    <div class="card"><h3>3-Year Rolling Average Annual Returns (%) vs Nifty 50</h3><div id="chRoll3Y"></div></div>
    <div class="card"><h3>Calendar-Year Returns (%) vs Nifty 50</h3><div id="chYearly"></div></div>
  </div>

  <div class="card">
    <h3>Monthly Return Heatmap (% of Annual Base Capital)</h3>
    <div style="overflow-x:auto;"><table id="hmTable"></table></div>
  </div>

  <div class="card">
    <h3>Month-by-Month Performance Ledger (`2016-01` – `2026-11`)</h3>
    <div class="scroll-tbl">
      <table>
        <thead><tr><th class="tal">Month</th><th>Trades</th><th>Wins</th><th>Win%</th><th>Sum R</th><th>Gross (Rs)</th><th>Friction (Rs)</th><th>Net PnL (Rs)</th><th>Strat %</th><th>Nifty %</th><th>Alpha %</th><th>Cum Equity (Rs)</th><th>DD %</th></tr></thead>
        <tbody id="moBody"></tbody>
      </table>
    </div>
  </div>
</div>

<script>
const DATA = __DATA_JSON__;
const sel = document.getElementById('candSel');
DATA.forEach((d, i) => {
  const o = document.createElement('option');
  o.value = i; o.textContent = d.title;
  sel.appendChild(o);
});

function svgLine(pts1, pts2, labels, yFmt, color1, color2, lbl1, lbl2, zeroLine=false) {
  const W = 580, H = 220, P = 42;
  const allY = [...pts1, ...(pts2 || [])];
  let minY = Math.min(...allY), maxY = Math.max(...allY);
  if (minY === maxY) { minY -= 1; maxY += 1; }
  const sx = i => P + (i / Math.max(1, pts1.length - 1)) * (W - P - 14);
  const sy = v => H - 24 - ((v - minY) / (maxY - minY)) * (H - 40);
  const pathOf = arr => arr.map((v, i) => `${i===0?'M':'L'}${sx(i).toFixed(1)},${sy(v).toFixed(1)}`).join(' ');
  const grid = [0, 0.25, 0.5, 0.75, 1].map(t => {
    const val = minY + t * (maxY - minY), y = sy(val);
    return `<line x1="${P}" y1="${y}" x2="${W-14}" y2="${y}" stroke="#e2e8f0" stroke-width="1"/><text x="${P-4}" y="${y+3}" font-size="9" fill="#64748b" text-anchor="end">${yFmt(val)}</text>`;
  }).join('');
  const zLine = zeroLine ? `<line x1="${P}" y1="${sy(0)}" x2="${W-14}" y2="${sy(0)}" stroke="#94a3b8" stroke-dasharray="3,3"/>` : '';
  const stepX = Math.max(1, Math.floor(labels.length / 6));
  const xLbls = labels.map((l, i) => (i % stepX === 0 || i === labels.length - 1) ? `<text x="${sx(i)}" y="${H-6}" font-size="9" fill="#64748b" text-anchor="middle">${l}</text>` : '').join('');
  const p2 = pts2 ? `<path d="${pathOf(pts2)}" fill="none" stroke="${color2}" stroke-width="2" stroke-dasharray="4,2"/>` : '';
  const leg = `<text x="${P+4}" y="12" font-size="10" font-weight="700" fill="${color1}">&#9632; ${lbl1}</text>` + (lbl2 ? `<text x="${P+160}" y="12" font-size="10" font-weight="700" fill="${color2}">&#9632; ${lbl2}</text>` : '');
  return `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;">${grid}${zLine}${p2}<path d="${pathOf(pts1)}" fill="none" stroke="${color1}" stroke-width="2.2"/>${xLbls}${leg}</svg>`;
}

function svgBars(items, lbl1, lbl2) {
  const W = 580, H = 220, P = 42;
  const allY = [0, ...items.flatMap(x => [x.s_pct, x.n_pct])];
  const minY = Math.min(...allY), maxY = Math.max(...allY);
  const sy = v => H - 26 - ((v - minY) / Math.max(1e-6, maxY - minY)) * (H - 42);
  const y0 = sy(0);
  const gw = (W - P - 14) / items.length;
  const bw = Math.max(4, gw * 0.34);
  const bars = items.map((it, i) => {
    const x1 = P + i * gw + gw * 0.12, x2 = x1 + bw + 2;
    const h1 = Math.abs(sy(it.s_pct) - y0), top1 = Math.min(sy(it.s_pct), y0);
    const h2 = Math.abs(sy(it.n_pct) - y0), top2 = Math.min(sy(it.n_pct), y0);
    return `<rect x="${x1}" y="${top1}" width="${bw}" height="${Math.max(1,h1)}" fill="${it.s_pct>=0?'#1d4ed8':'#dc2626'}"/><rect x="${x2}" y="${top2}" width="${bw}" height="${Math.max(1,h2)}" fill="#94a3b8"/><text x="${x1+bw}" y="${H-6}" font-size="8.5" fill="#475569" text-anchor="middle">${it.lbl || it.yr}</text>`;
  }).join('');
  const grid = [minY, 0, maxY].map(v => `<line x1="${P}" y1="${sy(v)}" x2="${W-14}" y2="${sy(v)}" stroke="#e2e8f0"/><text x="${P-4}" y="${sy(v)+3}" font-size="9" fill="#64748b" text-anchor="end">${v.toFixed(0)}%</text>`).join('');
  const leg = `<text x="${P+4}" y="12" font-size="10" font-weight="700" fill="#1d4ed8">&#9632; ${lbl1}</text><text x="${P+160}" y="12" font-size="10" font-weight="700" fill="#64748b">&#9632; ${lbl2}</text>`;
  return `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;">${grid}${bars}${leg}</svg>`;
}

function renderAll() {
  const d = DATA[parseInt(sel.value, 10) || 0];
  const m = d.metrics;
  document.getElementById('stratTitle').textContent = d.title;
  document.getElementById('verdictBadge').textContent = d.verdict;
  document.getElementById('rulesGrid').innerHTML = Object.entries(d.rules).map(([k, v]) => `<div class="rule-item"><b>${k}:</b> ${v}</div>`).join('');
  document.getElementById('kpiGrid').innerHTML = `
    <div class="kpi"><div class="lbl">11Y Net PnL</div><div class="val pos">Rs.${m.total_net.toLocaleString('en-IN')}</div></div>
    <div class="kpi"><div class="lbl">Avg Annual Return</div><div class="val pos">${m.avg_ann_ret_pct}%</div></div>
    <div class="kpi"><div class="lbl">3Y Roll Avg / Min</div><div class="val pos">${m.roll_3y_avg_pct}% / ${m.roll_3y_min_pct}%</div></div>
    <div class="kpi"><div class="lbl">True Within-Year DD</div><div class="val neg">${m.get('worst_yr_dd_pct', m.max_dd_pct)}% (WorstYr ${m.get('worst_yr_pct', 0)}%)</div></div>
    <div class="kpi"><div class="lbl">Sharpe / Sortino</div><div class="val">${m.sharpe} / ${m.sortino}</div></div>
    <div class="kpi"><div class="lbl">Up / Down Capture</div><div class="val">${m.up_capture_pct}% / ${m.dn_capture_pct}%</div></div>
    <div class="kpi"><div class="lbl">Alpha / Beta (Nifty)</div><div class="val pos">${m.alpha_ann_pct}% / ${m.beta}</div></div>
    <div class="kpi"><div class="lbl">Positive Years / PF</div><div class="val">${m.pos_years} / ${m.profit_factor}</div></div>`;

  const lbls = d.monthly.map(x => x.ym);
  document.getElementById('chGrowth').innerHTML = svgLine(d.monthly.map(x => x.cum_s), d.monthly.map(x => x.cum_n), lbls, v => (v/100000).toFixed(1)+'L', '#1d4ed8', '#64748b', 'Strategy (Rs)', 'Nifty 50 (Rs)');
  document.getElementById('chDD').innerHTML = svgLine(d.monthly.map(x => -x.dd_pct), null, lbls, v => v.toFixed(0)+'%', '#dc2626', null, 'Drawdown %', null, true);
  document.getElementById('chRoll3Y').innerHTML = svgBars(d.roll_3y, 'Strategy 3Y Avg %', 'Nifty 50 3Y Avg %');
  document.getElementById('chYearly').innerHTML = svgBars(d.yearly, 'Strategy Yearly %', 'Nifty 50 Yearly %');

  // Heatmap
  const monthsHdr = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  const byYrMo = {};
  d.monthly.forEach(r => { byYrMo[r.ym] = r.s_ret; });
  let hmHtml = `<thead><tr><th class="tal">Year</th>${monthsHdr.map(x=>`<th>${x}</th>`).join('')}<th>Year Total</th></tr></thead><tbody>`;
  d.yearly.forEach(yrObj => {
    const y = yrObj.yr;
    const cells = monthsHdr.map((_, mi) => {
      const k = `${y}-${String(mi+1).padStart(2,'0')}`;
      if (!(k in byYrMo)) return `<td class="hm-cell" style="color:#94a3b8;">-</td>`;
      const v = byYrMo[k];
      const bg = v > 0 ? `rgba(22,163,74,${Math.min(0.65, 0.1 + v/120)})` : (v < 0 ? `rgba(220,38,38,${Math.min(0.65, 0.1 + Math.abs(v)/60)})` : '#f8fafc');
      return `<td class="hm-cell" style="background:${bg};">${v>=0?'+':''}${v.toFixed(1)}%</td>`;
    }).join('');
    hmHtml += `<tr><td class="tal"><b>${y}</b></td>${cells}<td class="hm-cell ${yrObj.s_pct>=0?'pos':'neg'}"><b>${yrObj.s_pct>=0?'+':''}${yrObj.s_pct}%</b></td></tr>`;
  });
  document.getElementById('hmTable').innerHTML = hmHtml + '</tbody>';

  document.getElementById('moBody').innerHTML = d.monthly.map(r => `
    <tr>
      <td class="tal"><b>${r.ym}</b></td><td>${r.t}</td><td>${r.w}</td><td>${r.wr}%</td>
      <td>${r.r>=0?'+':''}${r.r}R</td><td>${r.g.toLocaleString('en-IN')}</td><td>${r.f.toLocaleString('en-IN')}</td>
      <td class="${r.n>=0?'pos':'neg'}"><b>${r.n.toLocaleString('en-IN')}</b></td>
      <td class="${r.s_ret>=0?'pos':'neg'}">${r.s_ret>=0?'+':''}${r.s_ret}%</td>
      <td class="${r.n_ret>=0?'pos':'neg'}">${r.n_ret>=0?'+':''}${r.n_ret}%</td>
      <td class="${r.alpha>=0?'pos':'neg'}">${r.alpha>=0?'+':''}${r.alpha}%</td>
      <td><b>Rs.${r.cum_s.toLocaleString('en-IN')}</b></td>
      <td class="neg">-${r.dd_pct}%</td>
    </tr>`).join('');
}
renderAll();
</script>
</body></html>"""


def main() -> None:
    nifty_m = _load_nifty_monthly("2016-01", "2026-11")
    all_months = sorted(nifty_m.keys())
    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    payload = []
    for f in FINALISTS:
        res = eng.recalculate(f["params"])
        if f.get("mode") == "phase2":
            sim = _simulate_risk_and_cb(res["trades"], risk_pct=f["risk_pct"], mo_cb_pct=f["mo_cb_pct"])
            h_w = f.get("hedge_nifty", 0.0)
            synth_trades = []
            for ym in all_months:
                net_rs = sim["mo_net"].get(ym, 0.0) + h_w * BASE_CAPITAL * nifty_m[ym]
                synth_trades.append({"date": f"{ym}-15", "net": round(net_rs, 2), "r_val": 0.0, "gross": round(net_rs, 2), "fric": 0.0})
            series = _build_series(synth_trades, nifty_m)
            for idx_m, r_m in enumerate(series["monthly"]):
                r_m["t"] = sim["taken"] if idx_m == 0 else 0
            if h_w == 0.0:
                series["metrics"]["worst_yr_dd_pct"] = sim["worst_yr_dd_pct"]
        else:
            series = _build_series(res["trades"], nifty_m)
        payload.append({
            "id": f["id"],
            "title": f["title"],
            "verdict": f["verdict"],
            "rules": f["rules"],
            **series,
        })
    OUT_HTML.write_text(HTML_TEMPLATE.replace("__DATA_JSON__", json.dumps(payload)), encoding="utf-8")
    print(f"Saved Mutual-Fund Factsheet -> {OUT_HTML} ({OUT_HTML.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
