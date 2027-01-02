"""Build Self-Contained Interactive Trade-Level Simulator HTML (FINAL_WINNER_C3_TR6_10Y.html).

Replays all trades live in JavaScript (<20ms) so the user can type ANY number for:
- After -5% DD Step-Down % (no dropdown: type 0, 50, 85, 90, 100, etc.)
- CB Mode: Mo-Start -5% vs Mo-Peak -5%
- Start Year (2016..2026, fresh Rs.1,00,000)
- Max Wait (20m, 0m, 10m, 15m, 30m)
- TopUp Max Rs. (any rupee amount)
- Nifty Next 50 Hedge + LiquidBees toggle + editable JB% / LB% / Cash%
- Strategy: [Winner] C=3 | tr6 vs [Alt Low-DD] C=3 | tr5

Output: strategy_analysis/FINAL_WINNER_C3_TR6_10Y.html
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live_engine.ledger_server import MicroCacheEngine, _hhmm_to_min
from strategy_analysis.build_hedge_variants_factsheet import BASE_PARAMS, _load_next50_monthly
from strategy_analysis.institutional_evaluator import M1_PATH, SIG_PATH

OUT_HTML = ROOT / "strategy_analysis" / "FINAL_WINNER_C3_TR6_10Y.html"

HTML_DOC = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>BOF Phase 2 Interactive Trade Simulator (2016-2026)</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; background: #f4f6f9; color: #1e293b; }
  .topbar { background: #0f172a; color: #fff; padding: 14px 22px; display: flex; flex-direction: column; gap: 10px; }
  .topbar h1 { margin: 0; font-size: 18px; font-weight: 700; }
  .topbar .sub { font-size: 12px; color: #94a3b8; }
  .controls { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  select, input[type=number] { padding: 6px 9px; border-radius: 6px; border: 1px solid #475569; background: #1e293b; color: #fff; font-size: 12px; }
  .ctrl-box { display: flex; align-items: center; gap: 5px; font-size: 12px; background: #1e293b; padding: 4px 9px; border-radius: 6px; border: 1px solid #475569; }
  .btn { padding: 5px 10px; border-radius: 5px; border: none; background: #2563eb; color: #fff; font-size: 12px; font-weight: 600; cursor: pointer; }
  .btn:hover { background: #1d4ed8; }
  .wrap { max-width: 1540px; margin: 16px auto; padding: 0 18px 36px; }
  .card { background: #fff; border-radius: 10px; padding: 16px 18px; box-shadow: 0 1px 4px rgba(15,23,42,0.08); margin-bottom: 16px; }
  .card h3 { margin: 0 0 10px; font-size: 15px; color: #0f172a; }
  .rules-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; }
  .rule-item { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 8px 10px; font-size: 12px; }
  .kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(155px, 1fr)); gap: 10px; margin-bottom: 16px; }
  .kpi { background: #fff; border-radius: 8px; padding: 11px 13px; box-shadow: 0 1px 3px rgba(15,23,42,0.07); }
  .kpi .lbl { font-size: 11px; color: #64748b; text-transform: uppercase; letter-spacing: .3px; }
  .kpi .val { font-size: 16px; font-weight: 700; margin-top: 3px; color: #0f172a; }
  .pos { color: #047857 !important; }
  .neg { color: #b91c1c !important; }
  .charts-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 16px; }
  @media (max-width: 980px) { .charts-2 { grid-template-columns: 1fr; } }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th, td { padding: 6px 7px; border-bottom: 1px solid #e2e8f0; text-align: right; white-space: nowrap; }
  th { background: #f8fafc; color: #475569; font-weight: 600; position: sticky; top: 0; }
  td.tal, th.tal { text-align: left; }
  .scroll-tbl { max-height: 540px; overflow-y: auto; border: 1px solid #e2e8f0; border-radius: 8px; }
  .hm td { text-align: center; font-size: 11px; font-weight: 600; padding: 6px 4px; }
  .legend { display: flex; gap: 14px; font-size: 11px; color: #475569; margin-bottom: 6px; }
  .dot { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 4px; vertical-align: middle; }
</style>
</head>
<body>
<div class="topbar">
  <div>
    <h1>BOF Phase 2 Interactive Trade-Level Simulator (2016-2026)</h1>
    <div class="sub">Live Trade-by-Trade Replay in Browser | Zerodha Friction + 50:50 Margin + 31.2% FY Tax | Type ANY Step-Down %, TopUp, or Asset %</div>
  </div>
  <div class="controls">
    <select id="yrSel" onchange="render()">
      <option value="2016">Start: 2016</option><option value="2017">Start: 2017</option><option value="2018">Start: 2018</option>
      <option value="2019">Start: 2019</option><option value="2020">Start: 2020</option><option value="2021">Start: 2021</option>
      <option value="2022">Start: 2022</option><option value="2023">Start: 2023</option><option value="2024">Start: 2024</option>
      <option value="2025">Start: 2025</option><option value="2026">Start: 2026</option>
    </select>
    <select id="waitSel" onchange="render()">
      <option value="20">Max Wait: 20m (Sweet Spot)</option>
      <option value="0">Max Wait: Unlimited (0m)</option>
      <option value="10">Max Wait: 10m</option>
      <option value="15">Max Wait: 15m</option>
      <option value="30">Max Wait: 30m</option>
    </select>
    <select id="cbModeSel" onchange="render()">
      <option value="mo_start">CB: Mo-Start -5%</option>
      <option value="mo_peak">CB: Mo-Peak -5%</option>
    </select>
    <label class="ctrl-box">
      <span>After -5% DD %</span>
      <input id="cbScaleInput" type="number" value="0" min="0" max="100" step="5" onchange="render()" style="width:52px;">
    </label>
    <label class="ctrl-box">
      <span>TopUp Max Rs.</span>
      <input id="topupInput" type="number" value="10000" min="0" step="1000" onchange="render()" style="width:74px;">
    </label>
    <label class="ctrl-box" style="cursor:pointer;">
      <input type="checkbox" id="hedgeToggle" checked onchange="render()">
      <span>Next50</span>
    </label>
    <label class="ctrl-box" style="cursor:pointer;">
      <input type="checkbox" id="liqToggle" onchange="onLiqToggle()">
      <span>LiquidBees</span>
      <span>JB%</span><input id="jbInput" type="number" value="50" min="0" max="100" step="5" onchange="render()" style="width:46px;">
      <span>LB%</span><input id="lbInput" type="number" value="0" min="0" max="100" step="5" onchange="render()" style="width:46px;">
      <span id="cashPctLbl" style="color:#94a3b8;">Cash:50%</span>
    </label>
    <select id="stratSel" onchange="render()" style="min-width:270px;">
      <option value="tr6">[Winner] C=3 | 6-Candle Trend (tr6) | 0.50% Risk</option>
      <option value="tr5">[Alt Low-DD] C=3 | 5-Candle Trend (tr5) | 0.50% Risk</option>
    </select>
    <button class="btn" type="button" onclick="render()">Recalc</button>
  </div>
</div>

<div class="wrap">
  <div class="card">
    <h3 id="stratTitle">Strategy Details</h3>
    <div id="verdictBadge" style="font-size:13px;font-weight:700;color:#1d4ed8;margin-bottom:10px;"></div>
    <div class="rules-grid" id="rulesGrid"></div>
  </div>

  <div class="kpi-grid" id="kpiGrid"></div>

  <div class="charts-2">
    <div class="card"><h3>Total Wealth Growth vs Nifty Next 50</h3><div id="chGrowth"></div></div>
    <div class="card"><h3>Underwater / True Peak-to-Trough Drawdown (%)</h3><div id="chDD"></div></div>
    <div class="card"><h3>3-Year Rolling CAGR (%) vs Nifty Next 50</h3><div id="chRoll3Y"></div></div>
    <div class="card"><h3>Calendar-Year Returns (%) vs Nifty Next 50</h3><div id="chYearly"></div></div>
  </div>

  <div class="card">
    <h3>Monthly Return Heatmap (%)</h3>
    <div style="overflow-x:auto;"><table class="hm" id="hmTable"></table></div>
  </div>

  <div class="card">
    <h3>2-Year Rolling Windows Table (Fresh Rs.1,00,000 Start per Window &mdash; Live for Selected Filters)</h3>
    <table>
      <thead><tr><th class="tal">2-Year Window</th><th>Months</th><th>Total Invested</th><th>Post-Tax Final Equity</th><th>2Y Total Return %</th><th>2Y CAGR %</th><th>Next50 2Y CAGR %</th><th>2Y Max DD %</th></tr></thead>
      <tbody id="roll2yBody"></tbody>
      <tfoot id="roll2yFoot" style="background:#f8fafc;font-weight:700;"></tfoot>
    </table>
  </div>

  <div class="card">
    <h3>Month-by-Month Realistic Cash + ETF Ledger</h3>
    <div class="scroll-tbl">
      <table>
        <thead><tr><th class="tal">Month</th><th>Trades</th><th>Win%</th><th>BOF Net</th><th>BOF %</th><th>Hedge Cap</th><th>Hedge Ret</th><th>Hedge %</th><th>Cash->ETF</th><th>Outside TopUp</th><th>FY Tax</th><th>Total %</th><th>Cash End</th><th>ETF+LB End</th><th>Invested</th><th>Total Equity</th><th>DD %</th></tr></thead>
        <tbody id="moBody"></tbody>
      </table>
    </div>
  </div>
</div>

<script>
const SIM_DATA = __DATA_JSON__;
// Tuple format per trade: [ym_idx, day_int, sym_id, in_min, out_min, wait_mins, entry, sl, exit_px, r_val]
const MONTHS = SIM_DATA.months;
const BENCH = SIM_DATA.bench;
const LIQ_M = Math.pow(1.065, 1/12) - 1;

function onLiqToggle() {
  const on = document.getElementById('liqToggle').checked;
  const jb = document.getElementById('jbInput'), lb = document.getElementById('lbInput');
  if (on && parseFloat(lb.value || '0') === 0) { jb.value = '45'; lb.value = '45'; }
  else if (!on) { jb.value = '50'; lb.value = '0'; }
  render();
}

function zerodhaFric(px, qty, side) {
  const turn = px * qty;
  const brok = Math.min(20.0, turn * 0.0003);
  const stt = side === 'SELL' ? Math.round(turn * 0.00025) : 0.0;
  const exch = turn * 0.0000297;
  const sebi = turn * 0.000001;
  const stamp = side === 'BUY' ? Math.round(turn * 0.00003) : 0.0;
  const gst = 0.18 * (brok + exch + sebi);
  return brok + stt + exch + sebi + stamp + gst;
}

function fyOf(ym) {
  const [y, m] = ym.split('-').map(Number);
  const fs = m >= 4 ? y : y - 1;
  return `FY${fs}-${String(fs+1).slice(2)}`;
}

function runSim(trKey, startIdx, endIdx, maxWait, cbMode, cbScale, maxTopup, jbPct, lbPct) {
  const trades = SIM_DATA[trKey];
  const cashPct = Math.max(0, 1.0 - jbPct - lbPct);
  const isDefault5050 = Math.abs(jbPct - 0.50) < 1e-6 && Math.abs(lbPct) < 1e-6;
  let cash = 100000.0 * cashPct, liq = 100000.0 * lbPct, hedge = 100000.0 * jbPct;
  let peak = 100000.0, maxDD = 0.0, cumBench = 100000.0;
  let totOut = 0.0, topCnt = 0, rebCnt = 0, rebFee = 0.0, totTax = 0.0, totBof = 0.0, totH = 0.0;
  let curFy = fyOf(MONTHS[startIdx]), fyProf = 0.0, lossCF = 0.0;
  const monthly = [], yrStart = {}, yrEnd = {}, yrBench = {}, sRets = [], bRets = [];
  let active = []; // [out_key, sym_id]

  // Group indices by month for fast replay
  let ptr = 0;
  while (ptr < trades.length && trades[ptr][0] < startIdx) ptr++;

  for (let mIdx = startIdx; mIdx <= endIdx; mIdx++) {
    const ym = MONTHS[mIdx];
    const fn = fyOf(ym);
    if (fn !== curFy) {
      if (fyProf > 0) {
        const txbl = Math.max(0, fyProf - lossCF);
        lossCF = Math.max(0, lossCF - fyProf);
        const tcut = Math.round(txbl * 0.312 * 100) / 100;
        if (tcut > 0) {
          cash = Math.max(500, cash - tcut);
          totTax += tcut;
          if (monthly.length) {
            monthly[monthly.length - 1].tax = tcut;
            monthly[monthly.length - 1].cash_eq = Math.round(cash);
            monthly[monthly.length - 1].cum_s = Math.round((cash + liq + hedge) * 100) / 100;
          }
        }
      } else { lossCF += Math.abs(fyProf); }
      curFy = fn; fyProf = 0.0;
    }

    const yr = ym.slice(0, 4);
    if (!(yr in yrStart)) { yrStart[yr] = cash + liq + hedge; yrBench[yr] = 1.0; }
    const moStart = cash + liq + hedge, moStartHedge = hedge + liq;
    let moPeak = moStart, cbHit = false;
    let moT = 0, moW = 0, moBof = 0.0;
    const symDay = new Set();

    while (ptr < trades.length && trades[ptr][0] === mIdx) {
      const t = trades[ptr++];
      if (maxWait > 0 && t[5] > maxWait) continue;
      if (cbHit && cbScale <= 0) continue;
      const sdKey = t[1] * 1000 + t[2];
      if (symDay.has(sdKey)) continue;
      const inKey = (mIdx * 100 + t[1]) * 1000 + t[3];
      const outKey = (mIdx * 100 + t[1]) * 1000 + t[4];
      active = active.filter(a => a[0] > inKey);
      if (active.some(a => a[1] === t[2]) || active.length >= 3) continue;
      active.push([outKey, t[2]]);

      const scale = cbHit ? cbScale : 1.0;
      const tot = cash + liq + hedge;
      const entry = t[6], sl = t[7], exitPx = t[8];
      const rps = Math.abs(entry - sl);
      if (rps <= 0 || entry <= 0) continue;
      const cashEqv = cash + 0.90 * liq;
      const effCap = (cashEqv + Math.min(0.90 * hedge, cashEqv)) * scale;
      const maxQ = Math.floor((effCap * 4.5 / 3) / entry);
      const rkQ = Math.floor((tot * scale * 0.005) / rps);
      const qty = Math.min(maxQ, rkQ);
      if (qty <= 0) continue;
      symDay.add(sdKey);

      const gross = Math.round((entry - exitPx) * qty * 100) / 100;
      const fric = Math.round((zerodhaFric(entry, qty, 'SELL') + zerodhaFric(exitPx, qty, 'BUY')) * 100) / 100;
      const net = Math.round((gross - fric) * 100) / 100;
      cash += net; fyProf += net; moBof += net; totBof += net; moT++;
      if (net > 0) moW++;
      const nTot = cash + liq + hedge;
      if (nTot > peak) peak = nTot;
      const ddNow = peak > 0 ? (peak - nTot) / peak * 100.0 : 0.0;
      if (ddNow > maxDD) maxDD = ddNow;
      if (nTot > moPeak) moPeak = nTot;
      const refEq = cbMode === 'mo_peak' ? moPeak : moStart;
      if (!cbHit && refEq > 0 && ((nTot - refEq) / refEq * 100.0) <= -5.0) cbHit = true;
    }

    const lRet = lbPct > 0 ? Math.round(liq * LIQ_M * 100) / 100 : 0.0;
    if (lbPct > 0) { liq += lRet; fyProf += lRet; }
    const br = BENCH[mIdx];
    const hN = jbPct > 0 ? Math.round(hedge * br * 100) / 100 : 0.0;
    if (jbPct > 0) { hedge = Math.max(0, hedge + hN); totH += hN; }

    let moved = 0.0, fee = 0.0, out = 0.0;
    let tot = cash + liq + hedge;
    if ((jbPct + lbPct) > 0 && tot > 0 && (cash / tot - cashPct) > 0.10) {
      const mv = isDefault5050 ? Math.round(((cash - hedge) / 2) * 100) / 100 : Math.round((cash - tot * cashPct) * 100) / 100;
      const wJb = jbPct / (jbPct + lbPct), wLb = lbPct / (jbPct + lbPct);
      const mvJb = Math.round(mv * wJb * 100) / 100, mvLb = Math.round(mv * wLb * 100) / 100;
      const fJb = mvJb > 0 ? Math.round((mvJb * 0.0012 + 35.40) * 100) / 100 : 0.0;
      const fLb = mvLb > 0 ? 35.40 : 0.0;
      fee = Math.round((fJb + fLb) * 100) / 100;
      if (mv > fee) { cash -= mv; hedge += Math.max(0, mvJb - fJb); liq += Math.max(0, mvLb - fLb); moved = mv; rebFee += fee; rebCnt++; tot = cash + liq + hedge; }
    }
    const sf = isDefault5050 ? Math.round((hedge - cash) * 100) / 100 : ((jbPct + lbPct) > 0 ? Math.round((tot * cashPct - cash) * 100) / 100 : 0.0);
    if ((jbPct + lbPct) > 0 && sf > 0 && maxTopup > 0) {
      out = Math.round(Math.min(sf, maxTopup) * 100) / 100;
      cash += out; totOut += out; topCnt++; tot = cash + liq + hedge;
    }
    if (tot > peak) peak = tot;
    const ddP = peak > 0 ? (peak - tot) / peak * 100.0 : 0.0;
    if (ddP > maxDD) maxDD = ddP;

    cumBench *= (1 + br); yrBench[yr] *= (1 + br); yrEnd[yr] = tot;
    const sRet = moStart > 0 ? ((tot - out) / moStart - 1.0) : 0.0;
    sRets.push(sRet); bRets.push(br);
    monthly.push({
      ym, t: moT, wr: Math.round(moW / Math.max(1, moT) * 1000) / 10,
      bof_n: Math.round(moBof * 100) / 100, bof_pct: moStart > 0 ? Math.round(moBof / moStart * 10000) / 100 : 0,
      h_cap: Math.round(moStartHedge * 100) / 100, h_n: Math.round((hN + lRet) * 100) / 100, h_pct: Math.round(br * 10000) / 100,
      moved_etf: moved, outside: out, tax: 0.0, s_ret: Math.round(sRet * 10000) / 100,
      cash_eq: Math.round(cash), hedge_eq: Math.round(hedge + liq),
      cum_inv: Math.round(100000 + totOut), cum_s: Math.round(tot * 100) / 100, cum_b: Math.round(cumBench * 100) / 100,
      dd_pct: Math.round(ddP * 100) / 100
    });
  }

  const yrs = Object.keys(yrStart).sort();
  const yearly = yrs.map(y => ({ yr: y, s_pct: Math.round((yrEnd[y] / yrStart[y] - 1) * 1000) / 10, b_pct: Math.round((yrBench[y] - 1) * 1000) / 10 }));
  const roll_3y = [];
  for (let i = 0; i <= yrs.length - 3; i++) {
    const s3 = (Math.pow(yrEnd[yrs[i+2]] / yrStart[yrs[i]], 1/3) - 1) * 100;
    const b3 = (Math.pow(yrBench[yrs[i]] * yrBench[yrs[i+1]] * yrBench[yrs[i+2]], 1/3) - 1) * 100;
    roll_3y.push({ win: `${yrs[i].slice(2)}-${yrs[i+2].slice(2)}`, s_pct: Math.round(s3*10)/10, b_pct: Math.round(b3*10)/10 });
  }
  const nM = monthly.length, totInv = 100000 + totOut, finEq = monthly[nM-1].cum_s;
  const cagr = (Math.pow(finEq / totInv, 12 / nM) - 1) * 100;
  const rf = 0.06 / 12, ex = sRets.map(s => s - rf), meanEx = ex.reduce((a,b)=>a+b,0)/nM;
  const stdM = Math.sqrt(ex.reduce((a,x)=>a+(x-meanEx)**2,0)/Math.max(1, nM-1));
  const sharpe = stdM > 0 ? meanEx / stdM * Math.sqrt(12) : 0;
  const dDev = Math.sqrt(ex.reduce((a,x)=>a+Math.min(0,x)**2,0)/nM);
  const sortino = dDev > 0 ? meanEx / dDev * Math.sqrt(12) : 0;
  const worstYr = Math.min(...yearly.map(y => y.s_pct));
  return {
    monthly, yearly, roll_3y,
    metrics: {
      final_equity: Math.round(finEq), final_cash: Math.round(cash), final_hedge: Math.round(hedge + liq),
      total_invested: Math.round(totInv), outside_added: Math.round(totOut), topup_count: topCnt,
      rebal_count: rebCnt, rebal_fee: Math.round(rebFee), cagr_pct: Math.round(cagr*10)/10,
      max_dd_pct: Math.round(maxDD*10)/10, worst_yr_pct: worstYr,
      roll_3y_avg_pct: roll_3y.length ? Math.round(roll_3y.reduce((a,r)=>a+r.s_pct,0)/roll_3y.length*10)/10 : 0,
      roll_3y_min_pct: roll_3y.length ? Math.min(...roll_3y.map(r=>r.s_pct)) : 0,
      sharpe: Math.round(sharpe*100)/100, sortino: Math.round(sortino*100)/100,
      pos_years: `${yearly.filter(y=>y.s_pct>0).length}/${yrs.length}`,
      total_tax: Math.round(totTax), total_bof_net: Math.round(totBof), total_hedge_net: Math.round(totH)
    }
  };
}

function fmtRs(v) {
  if (Math.abs(v) >= 1e7) return 'Rs.' + (v/1e7).toFixed(2) + 'Cr';
  if (Math.abs(v) >= 1e5) return 'Rs.' + (v/1e5).toFixed(1) + 'L';
  return 'Rs.' + v.toFixed(0);
}

function svgLine(seriesA, seriesB, labels, fmtY, colorA, colorB, labelA, labelB, isNeg=false) {
  const W=620, H=220, PL=58, PR=14, PT=14, PB=28;
  const all = seriesB ? seriesA.concat(seriesB) : seriesA.slice();
  let mn = Math.min(...all), mx = Math.max(...all);
  if (isNeg) { mx = 0; mn = Math.min(mn, -5); }
  if (mx === mn) mx = mn + 1;
  const x = i => PL + (i / Math.max(1, seriesA.length - 1)) * (W - PL - PR);
  const y = v => PT + (1 - (v - mn) / (mx - mn)) * (H - PT - PB);
  const pathA = seriesA.map((v,i) => (i?'L':'M') + x(i).toFixed(1) + ',' + y(v).toFixed(1)).join(' ');
  const pathB = seriesB ? seriesB.map((v,i) => (i?'L':'M') + x(i).toFixed(1) + ',' + y(v).toFixed(1)).join(' ') : '';
  let grid = '';
  for (let k=0; k<=4; k++) {
    const gv = mn + (k/4)*(mx-mn), gy = y(gv);
    grid += `<line x1="${PL}" y1="${gy.toFixed(1)}" x2="${W-PR}" y2="${gy.toFixed(1)}" stroke="#e2e8f0" stroke-width="1"/>`;
    grid += `<text x="${PL-6}" y="${(gy+4).toFixed(1)}" font-size="10" fill="#64748b" text-anchor="end">${fmtY(gv)}</text>`;
  }
  const step = Math.max(1, Math.floor(labels.length / 6));
  let xlbl = '';
  for (let i=0; i<labels.length; i+=step) xlbl += `<text x="${x(i).toFixed(1)}" y="${H-8}" font-size="10" fill="#64748b" text-anchor="middle">${labels[i].slice(0,7)}</text>`;
  const leg = `<div class="legend"><span><i class="dot" style="background:${colorA}"></i>${labelA}</span>` + (seriesB ? `<span><i class="dot" style="background:${colorB}"></i>${labelB}</span>` : '') + `</div>`;
  return leg + `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;">${grid}${xlbl}` +
         (seriesB ? `<path d="${pathB}" fill="none" stroke="${colorB}" stroke-width="1.8" stroke-dasharray="4 3"/>` : '') +
         `<path d="${pathA}" fill="none" stroke="${colorA}" stroke-width="2.2"/></svg>`;
}

function svgBars(items, lblS, lblB) {
  if (!items || !items.length) return '<div style="color:#64748b;font-size:12px;padding:24px 0;">Needs 3+ years of data from selected Start Year.</div>';
  const W=620, H=220, PL=46, PR=12, PT=14, PB=28;
  const vals = items.flatMap(d => [d.s_pct, d.b_pct, 0]);
  const mn = Math.min(...vals), mx = Math.max(...vals);
  const y0 = PT + (1 - (0 - mn)/Math.max(1, mx-mn))*(H-PT-PB);
  const y = v => PT + (1 - (v - mn)/Math.max(1, mx-mn))*(H-PT-PB);
  const gw = (W - PL - PR) / items.length, bw = Math.max(6, gw * 0.34);
  let bars = '', grid = '';
  for (let k=0; k<=4; k++) {
    const gv = mn + (k/4)*(mx-mn), gy = y(gv);
    grid += `<line x1="${PL}" y1="${gy.toFixed(1)}" x2="${W-PR}" y2="${gy.toFixed(1)}" stroke="#e2e8f0"/>`;
    grid += `<text x="${PL-5}" y="${(gy+4).toFixed(1)}" font-size="10" fill="#64748b" text-anchor="end">${gv.toFixed(0)}%</text>`;
  }
  items.forEach((d, i) => {
    const gx = PL + i * gw + gw * 0.14, ys = y(d.s_pct), yb = y(d.b_pct);
    bars += `<rect x="${gx.toFixed(1)}" y="${Math.min(y0,ys).toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(1,Math.abs(y0-ys)).toFixed(1)}" fill="${d.s_pct>=0?'#1d4ed8':'#dc2626'}" rx="2"/>`;
    bars += `<rect x="${(gx+bw+2).toFixed(1)}" y="${Math.min(y0,yb).toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(1,Math.abs(y0-yb)).toFixed(1)}" fill="#94a3b8" rx="2"/>`;
    bars += `<text x="${(gx+bw).toFixed(1)}" y="${H-8}" font-size="10" fill="#64748b" text-anchor="middle">${d.yr||d.win}</text>`;
  });
  return `<div class="legend"><span><i class="dot" style="background:#1d4ed8"></i>${lblS}</span><span><i class="dot" style="background:#94a3b8"></i>${lblB}</span></div>` +
         `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;">${grid}<line x1="${PL}" y1="${y0.toFixed(1)}" x2="${W-PR}" y2="${y0.toFixed(1)}" stroke="#64748b"/>${bars}</svg>`;
}

function render() {
  const syr = document.getElementById('yrSel').value || '2016';
  const maxWait = parseInt(document.getElementById('waitSel').value || '20', 10);
  const cbMode = document.getElementById('cbModeSel').value || 'mo_start';
  const cbScalePct = Math.max(0, Math.min(100, parseFloat(document.getElementById('cbScaleInput').value || '0') || 0));
  const topupCap = Math.max(0, parseFloat(document.getElementById('topupInput').value || '0') || 0);
  const useHedge = document.getElementById('hedgeToggle').checked;
  const jbPct = useHedge ? Math.max(0, Math.min(100, parseFloat(document.getElementById('jbInput').value || '50') || 0)) : 0;
  const lbPct = document.getElementById('liqToggle').checked ? Math.max(0, Math.min(100 - jbPct, parseFloat(document.getElementById('lbInput').value || '0') || 0)) : 0;
  const cashPct = Math.max(0, 100 - jbPct - lbPct);
  document.getElementById('cashPctLbl').textContent = `Cash:${cashPct.toFixed(0)}%`;
  const trKey = document.getElementById('stratSel').value || 'tr6';

  const startIdx = MONTHS.indexOf(`${syr}-01`);
  const d = runSim(trKey, startIdx, MONTHS.length - 1, maxWait, cbMode, cbScalePct/100, topupCap, jbPct/100, lbPct/100);
  const m = d.metrics;

  const trTitle = trKey === 'tr6' ? '[Winner] C=3 | 6-Candle Trend (tr6) | 0.50% Risk' : '[Alt Low-DD] C=3 | 5-Candle Trend (tr5) | 0.50% Risk';
  const cbDesc = `${cbMode === 'mo_peak' ? 'Mo-Peak' : 'Mo-Start'} -5% -> ${cbScalePct}% Cap`;
  document.getElementById('stratTitle').textContent = `${trTitle} | Max Wait ${maxWait||'Unlimited'}m | ${cbDesc} | Start ${syr}`;
  document.getElementById('verdictBadge').textContent =
    `Start ${syr} (Rs.1L) | JB:${jbPct}% LB:${lbPct}% Cash:${cashPct}% | TopUp Max Rs.${topupCap.toLocaleString('en-IN')}/mo (${m.topup_count}x) | ` +
    `Post-Tax: Rs.${m.final_equity.toLocaleString('en-IN')} (${m.cagr_pct}% CAGR on Rs.${m.total_invested.toLocaleString('en-IN')}) | ` +
    `Max DD ${m.max_dd_pct}% | WorstYr ${m.worst_yr_pct>=0?'+':''}${m.worst_yr_pct}% | Sharpe ${m.sharpe}`;

  document.getElementById('rulesGrid').innerHTML = [
    ['Start & Capital', `Starts ${syr}-01 with Rs.1,00,000 | TopUp Max Rs.${topupCap.toLocaleString('en-IN')}/mo`],
    ['Side & Trend', `SHORT only | ${trKey} pdf_regime (Down & Sideways, last 3 SH + 3 SL)`],
    ['Entry & SL', `Band 0.00-0.10% | Max Wait ${maxWait||'Unlimited'}m | VRZ + 0.25% SL | Fixed 3.0% Target`],
    ['Concurrency & CB', `Max Concurrent = 3 | Max 1/Stock/Day | 0.50% Risk | ${cbDesc}`],
    ['Asset Split', `JuniorBees ${jbPct}% | LiquidBees ${lbPct}% (6.5%) | Free Cash ${cashPct}% (Zerodha 50:50)`],
  ].map(([k, v]) => `<div class="rule-item"><b>${k}:</b> ${v}</div>`).join('');

  document.getElementById('kpiGrid').innerHTML = `
    <div class="kpi"><div class="lbl">Final Total Equity</div><div class="val pos">Rs.${m.final_equity.toLocaleString('en-IN')}</div></div>
    <div class="kpi"><div class="lbl">Cash / ETF+LB Split</div><div class="val" style="font-size:13px">${fmtRs(m.final_cash)} / ${fmtRs(m.final_hedge)}</div></div>
    <div class="kpi"><div class="lbl">Total Invested (1L+TopUp)</div><div class="val" style="font-size:13px">Rs.${m.total_invested.toLocaleString('en-IN')} (${m.topup_count}x)</div></div>
    <div class="kpi"><div class="lbl">True CAGR (on Inv)</div><div class="val pos">${m.cagr_pct}%</div></div>
    <div class="kpi"><div class="lbl">3Y Roll CAGR Avg / Min</div><div class="val ${m.roll_3y_min_pct>0?'pos':'neg'}">${m.roll_3y_avg_pct}% / ${m.roll_3y_min_pct}%</div></div>
    <div class="kpi"><div class="lbl">True Max Drawdown</div><div class="val neg">${m.max_dd_pct}% (WorstYr ${m.worst_yr_pct}%)</div></div>
    <div class="kpi"><div class="lbl">Sharpe / Sortino</div><div class="val">${m.sharpe} / ${m.sortino}</div></div>
    <div class="kpi"><div class="lbl">Positive Years</div><div class="val">${m.pos_years}</div></div>`;

  const lbls = d.monthly.map(x => x.ym);
  document.getElementById('chGrowth').innerHTML = svgLine(d.monthly.map(x => x.cum_s), d.monthly.map(x => x.cum_b), lbls, fmtRs, '#1d4ed8', '#64748b', 'Strategy Total (Rs)', 'Nifty Next 50 (Rs)');
  document.getElementById('chDD').innerHTML = svgLine(d.monthly.map(x => -x.dd_pct), null, lbls, v => v.toFixed(0)+'%', '#dc2626', null, 'Drawdown %', null, true);
  document.getElementById('chRoll3Y').innerHTML = svgBars(d.roll_3y, 'Strategy 3Y CAGR %', 'Next 50 3Y CAGR %');
  document.getElementById('chYearly').innerHTML = svgBars(d.yearly, 'Strategy Yearly %', 'Next 50 Yearly %');

  const monthsHdr = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  const byYr = {};
  d.monthly.forEach(r => { const [yr, mo] = r.ym.split('-'); (byYr[yr] = byYr[yr]||{})[parseInt(mo,10)] = r.s_ret; });
  const yrMap = Object.fromEntries(d.yearly.map(y => [y.yr, y.s_pct]));
  let hm = `<thead><tr><th class="tal">Year</th>` + monthsHdr.map(x=>`<th>${x}</th>`).join('') + `<th>Year Total</th></tr></thead><tbody>`;
  Object.keys(byYr).sort().forEach(yr => {
    hm += `<tr><td class="tal"><b>${yr}</b></td>`;
    for (let mo=1; mo<=12; mo++) {
      const v = byYr[yr][mo];
      if (v === undefined) hm += `<td>-</td>`;
      else {
        const bg = v >= 0 ? `rgba(16,185,129,${Math.min(0.55, 0.1+v/25)})` : `rgba(239,68,68,${Math.min(0.55, 0.1+Math.abs(v)/25)})`;
        hm += `<td style="background:${bg}">${v>=0?'+':''}${v.toFixed(1)}%</td>`;
      }
    }
    const yv = yrMap[yr] ?? 0;
    hm += `<td class="${yv>=0?'pos':'neg'}"><b>${yv>=0?'+':''}${yv}%</b></td></tr>`;
  });
  document.getElementById('hmTable').innerHTML = hm + `</tbody>`;

  // 2-Year Rolling Table
  const w2Rows = [];
  for (let y = 2016; y <= 2025; y++) {
    const sI = MONTHS.indexOf(`${y}-01`), eI = Math.min(MONTHS.length - 1, sI + 23);
    const res2y = runSim(trKey, sI, eI, maxWait, cbMode, cbScalePct/100, topupCap, jbPct/100, lbPct/100);
    const m2 = res2y.metrics;
    const bComp = res2y.monthly.reduce((acc, r) => acc * (1 + r.h_pct / 100.0), 1.0);
    const bCagr = (Math.pow(bComp, 12 / res2y.monthly.length) - 1) * 100.0;
    const totRet = (m2.final_equity / m2.total_invested - 1) * 100.0;
    w2Rows.push({ lbl: `${y}-${String(y+1).slice(2)}`, n: res2y.monthly.length, inv: m2.total_invested, eq: m2.final_equity, totRet, cagr: m2.cagr_pct, bCagr, dd: m2.max_dd_pct });
  }
  document.getElementById('roll2yBody').innerHTML = w2Rows.map(w => `
    <tr>
      <td class="tal"><b>${w.lbl}</b></td><td>${w.n}</td>
      <td>Rs.${w.inv.toLocaleString('en-IN')}</td><td><b>Rs.${w.eq.toLocaleString('en-IN')}</b></td>
      <td class="${w.totRet>=0?'pos':'neg'}">${w.totRet>=0?'+':''}${w.totRet.toFixed(1)}%</td>
      <td class="${w.cagr>=0?'pos':'neg'}"><b>${w.cagr>=0?'+':''}${w.cagr.toFixed(1)}%</b></td>
      <td class="${w.bCagr>=0?'pos':'neg'}">${w.bCagr>=0?'+':''}${w.bCagr.toFixed(1)}%</td>
      <td class="neg">-${w.dd.toFixed(1)}%</td>
    </tr>`).join('');
  const pos2y = w2Rows.filter(w => w.cagr > 0).length;
  const min2y = Math.min(...w2Rows.map(w => w.cagr));
  const avg2y = w2Rows.reduce((a, w) => a + w.cagr, 0) / w2Rows.length;
  const maxdd2y = Math.max(...w2Rows.map(w => w.dd));
  document.getElementById('roll2yFoot').innerHTML = `
    <tr>
      <td class="tal">SUMMARY (${pos2y}/10 Positive)</td><td>24m</td><td>-</td><td>-</td><td>-</td>
      <td class="${avg2y>=0?'pos':'neg'}">Avg ${avg2y>=0?'+':''}${avg2y.toFixed(1)}% | Min ${min2y>=0?'+':''}${min2y.toFixed(1)}%</td>
      <td>-</td><td class="neg">Worst -${maxdd2y.toFixed(1)}%</td>
    </tr>`;

  document.getElementById('moBody').innerHTML = d.monthly.map(r => `
    <tr>
      <td class="tal"><b>${r.ym}</b></td>
      <td>${r.t}</td><td>${r.wr}%</td>
      <td class="${r.bof_n>=0?'pos':'neg'}">${r.bof_n.toLocaleString('en-IN')}</td>
      <td class="${r.bof_pct>=0?'pos':'neg'}">${r.bof_pct>=0?'+':''}${r.bof_pct}%</td>
      <td>${r.h_cap.toLocaleString('en-IN')}</td>
      <td class="${r.h_n>=0?'pos':'neg'}">${r.h_n.toLocaleString('en-IN')}</td>
      <td class="${r.h_pct>=0?'pos':'neg'}">${r.h_pct>=0?'+':''}${r.h_pct}%</td>
      <td>${r.moved_etf>0?'Rs.'+r.moved_etf.toLocaleString('en-IN'):'-'}</td>
      <td>${r.outside>0?'+Rs.'+r.outside.toLocaleString('en-IN'):'-'}</td>
      <td class="neg">${r.tax>0?'-'+r.tax.toLocaleString('en-IN'):'-'}</td>
      <td class="${r.s_ret>=0?'pos':'neg'}"><b>${r.s_ret>=0?'+':''}${r.s_ret}%</b></td>
      <td>${r.cash_eq.toLocaleString('en-IN')}</td>
      <td>${r.hedge_eq.toLocaleString('en-IN')}</td>
      <td>Rs.${r.cum_inv.toLocaleString('en-IN')}</td>
      <td><b>Rs.${r.cum_s.toLocaleString('en-IN')}</b></td>
      <td class="neg">-${r.dd_pct}%</td>
    </tr>`).join('');
}
render();
</script>
</body>
</html>
"""


def main() -> None:
    next50_m = _load_next50_monthly("2016-01", "2026-11")
    months = sorted(next50_m.keys())
    m_to_idx = {m: i for i, m in enumerate(months)}
    bench = [round(next50_m[m], 6) for m in months]

    sig_tbl = pq.read_table(
        SIG_PATH, columns=["symbol", "date", "bo_time", "fail_time", "side", "tr5", "tr6"]
    ).to_pandas()
    sig_tbl = sig_tbl[sig_tbl["side"] == "SHORT"]
    meta_map = {
        (str(r.symbol), str(r.date), str(r.bo_time), str(r.fail_time)): (str(r.tr5), str(r.tr6))
        for r in sig_tbl.itertuples(index=False)
    }

    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    raw_all = eng.recalculate({**BASE_PARAMS, "variant": "all", "max_wait_mins": 0})["trades"]
    syms = sorted({c["symbol"] for c in raw_all})
    sym_to_id = {s: i for i, s in enumerate(syms)}

    tr6_list, tr5_list = [], []
    for c in raw_all:
        ym = c["date"][:7]
        if ym not in m_to_idx:
            continue
        tr5, tr6 = meta_map.get((c["symbol"], c["date"], c["bo_time"], c["fail_time"]), ("OTHER", "OTHER"))
        in_m = _hhmm_to_min(c["in_time"])
        out_m = _hhmm_to_min(c["out_time"])
        fc_m = _hhmm_to_min(c["fail_time"]) + 5
        wait_m = max(0, in_m - fc_m)
        tup = [
            m_to_idx[ym],
            int(c["date"][8:10]),
            sym_to_id[c["symbol"]],
            in_m,
            out_m,
            wait_m,
            float(c["entry"]),
            float(c["sl"]),
            float(c["exit_px"]),
            float(c["r_val"]),
        ]
        if tr6 in ("DN", "OTHER"):
            tr6_list.append(tup)
        if tr5 in ("DN", "OTHER"):
            tr5_list.append(tup)

    payload = {"months": months, "bench": bench, "tr6": tr6_list, "tr5": tr5_list}
    OUT_HTML.write_text(HTML_DOC.replace("__DATA_JSON__", json.dumps(payload)), encoding="utf-8")
    print(
        f"Saved Trade-Level Interactive HTML -> {OUT_HTML} ({OUT_HTML.stat().st_size // 1024} KB) | "
        f"tr6={len(tr6_list):,} | tr5={len(tr5_list):,}",
        flush=True,
    )


if __name__ == "__main__":
    main()
