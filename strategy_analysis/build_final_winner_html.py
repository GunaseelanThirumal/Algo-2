"""Generate Mutual-Fund Factsheet HTML for the Finalized Winner Candidate
with full interactive controls in the HTML topbar:
1. Start Year selector (2016..2026, fresh Rs.1,00,000 capital)
2. Max Wait Time before fill (Unlimited, 10m, 15m, 20m Sweet Spot, 30m)
3. After -5% Monthly DD scale (0% Full Halt, 30% Cap, 50% Cap, 100% No CB)
4. 50% Nifty Next 50 Hedge Enable/Disable toggle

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

from live_engine.ledger_server import MicroCacheEngine
from strategy_analysis.build_hedge_variants_factsheet import BASE_PARAMS, _load_next50_monthly
from strategy_analysis.build_realistic_hedge_factsheet import HTML_TEMPLATE, _simulate_realistic
from strategy_analysis.institutional_evaluator import M1_PATH, SIG_PATH

OUT_HTML = ROOT / "strategy_analysis" / "FINAL_WINNER_C3_TR6_10Y.html"
START_YEARS = [str(y) for y in range(2016, 2027)]
WAIT_MINS = [
    ("20", 20, "Max Wait: 20m (Sweet Spot)"),
    ("0", 0, "Max Wait: Unlimited (0m)"),
    ("10", 10, "Max Wait: 10m"),
    ("15", 15, "Max Wait: 15m"),
    ("30", 30, "Max Wait: 30m"),
]
CB_SCALES = [
    ("0", 0.0, "After -5% DD: 0% (Full Halt)"),
    ("30", 0.30, "After -5% DD: 30% Cap"),
    ("50", 0.50, "After -5% DD: 50% Cap"),
    ("100", 1.00, "After -5% DD: 100% (No CB)"),
]


def _build_html_with_controls(payload: list[dict]) -> str:
    html = HTML_TEMPLATE
    old_sel = '<select id="stratSel" onchange="render()"></select>'
    yr_opts = "".join(f'<option value="{y}">Start: {y}</option>' for y in START_YEARS)
    wait_opts = "".join(f'<option value="{k}">{lbl}</option>' for k, _, lbl in WAIT_MINS)
    cb_opts = "".join(f'<option value="{k}">{lbl}</option>' for k, _, lbl in CB_SCALES)
    new_sel = (
        '<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">'
        f'<select id="yrSel" onchange="render()" style="min-width:110px;">{yr_opts}</select>'
        f'<select id="waitSel" onchange="render()" style="min-width:190px;">{wait_opts}</select>'
        f'<select id="cbSel" onchange="render()" style="min-width:205px;">{cb_opts}</select>'
        '<label style="display:flex;align-items:center;gap:5px;font-size:12px;background:#1e293b;'
        'padding:5px 10px;border-radius:6px;border:1px solid #475569;">'
        '<span>TopUp Max Rs.</span>'
        '<input id="topupInput" type="number" value="10000" min="0" step="1000" onchange="render()" '
        'style="width:76px;padding:3px 6px;border-radius:4px;border:1px solid #64748b;background:#0f172a;color:#fff;font-size:12px;">'
        '<button type="button" onclick="render()" style="padding:3px 8px;border-radius:4px;border:none;background:#2563eb;color:#fff;font-size:11px;font-weight:600;cursor:pointer;">Recalc</button>'
        '</label>'
        '<label style="display:flex;align-items:center;gap:6px;font-size:13px;background:#1e293b;'
        'padding:7px 11px;border-radius:6px;border:1px solid #475569;cursor:pointer;">'
        '<input type="checkbox" id="hedgeToggle" checked onchange="render()" style="width:16px;height:16px;cursor:pointer;">'
        '<span>Nifty Next 50 Hedge</span></label>'
        '<label style="display:flex;align-items:center;gap:5px;font-size:12px;background:#1e293b;'
        'padding:5px 9px;border-radius:6px;border:1px solid #475569;cursor:pointer;">'
        '<input type="checkbox" id="liqToggle" onchange="onLiqToggle()" style="width:15px;height:15px;cursor:pointer;">'
        '<span>LiquidBees</span>'
        '<span style="margin-left:4px;">JB%</span><input id="jbInput" type="number" value="50" min="0" max="100" step="5" onchange="render()" style="width:44px;padding:2px 4px;border-radius:4px;border:1px solid #64748b;background:#0f172a;color:#fff;font-size:12px;">'
        '<span>LB%</span><input id="lbInput" type="number" value="0" min="0" max="100" step="5" onchange="render()" style="width:44px;padding:2px 4px;border-radius:4px;border:1px solid #64748b;background:#0f172a;color:#fff;font-size:12px;">'
        '<span id="cashPctLbl" style="color:#94a3b8;">Cash:50%</span>'
        '</label>'
        '<select id="stratSel" onchange="render()" style="min-width:340px;"></select></div>'
    )
    html = html.replace(old_sel, new_sel)

    old_pick = "const d = DATA[parseInt(sel.value, 10) || 0], m = d.metrics;"
    new_pick = (
        "const item = DATA[parseInt(sel.value, 10) || 0];\n"
        "  const syr = document.getElementById('yrSel').value || '2016';\n"
        "  const wk = document.getElementById('waitSel').value || '20';\n"
        "  const cbk = document.getElementById('cbSel').value || '0';\n"
        "  const useHedge = document.getElementById('hedgeToggle').checked;\n"
        "  let jbPct = useHedge ? Math.max(0, Math.min(100, parseFloat(document.getElementById('jbInput').value || '50') || 0)) : 0;\n"
        "  let lbPct = document.getElementById('liqToggle').checked ? Math.max(0, Math.min(100 - jbPct, parseFloat(document.getElementById('lbInput').value || '0') || 0)) : 0;\n"
        "  const cashPct = Math.max(0, 100 - jbPct - lbPct);\n"
        "  document.getElementById('cashPctLbl').textContent = `Cash:${cashPct.toFixed(0)}%`;\n"
        "  const topupCap = Math.max(0, parseFloat(document.getElementById('topupInput').value || '0') || 0);\n"
        "  const rawD = item.by_wait[wk][syr][cbk][useHedge ? 'hedged' : 'unhedged'];\n"
        "  const d = recalcWithTopup(rawD, topupCap, useHedge, false, jbPct/100, lbPct/100), m = d.metrics;"
    )
    html = html.replace(old_pick, new_pick)

    recalc_js = """
function onLiqToggle() {
  const on = document.getElementById('liqToggle').checked;
  const jb = document.getElementById('jbInput'), lb = document.getElementById('lbInput');
  if (on && parseFloat(lb.value || '0') === 0) { jb.value = '45'; lb.value = '45'; }
  else if (!on) { jb.value = '50'; lb.value = '0'; }
  render();
}
function fyOf(ym) {
  const [y, m] = ym.split('-').map(Number);
  const fs = m >= 4 ? y : y - 1;
  return `FY${fs}-${String(fs+1).slice(2)}`;
}
function recalcWithTopup(raw, maxTopup, useHedge, forceRecalc=false, jbPct=0.50, lbPct=0.0) {
  const isDefaultMix = useHedge && Math.abs(jbPct - 0.50) < 1e-6 && Math.abs(lbPct) < 1e-6;
  if (!forceRecalc && ((!useHedge && lbPct === 0) || (isDefaultMix && Math.abs(maxTopup - 20000) < 1e-6))) return raw;
  const cashPct = Math.max(0, 1.0 - jbPct - lbPct), liqM = Math.pow(1.065, 1/12) - 1;
  let cash = 100000.0 * cashPct, liq = 100000.0 * lbPct, hedge = 100000.0 * jbPct, peak = 100000.0, maxDD = 0.0;
  let curFy = fyOf(raw.monthly[0].ym), fyProf = 0.0, lossCF = 0.0;
  let totOut = 0.0, topCnt = 0, rebCnt = 0, rebFee = 0.0, totTax = 0.0, totBof = 0.0, totH = 0.0;
  const monthly = [], yrStart = {}, yrEnd = {}, yrBench = {}, sRets = [], bRets = [];
  raw.monthly.forEach((r, idx) => {
    const fn = fyOf(r.ym);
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
    const yr = r.ym.slice(0, 4);
    if (!(yr in yrStart)) { yrStart[yr] = cash + liq + hedge; yrBench[yr] = 1.0; }
    const moStart = cash + liq + hedge;
    const origStart = idx === 0 ? 100000.0 : raw.monthly[idx - 1].cum_s;
    const scale = origStart > 0 ? moStart / origStart : 1.0;
    const bofN = Math.round(r.bof_n * scale * 100) / 100;
    cash = cash + bofN;
    fyProf += bofN; totBof += bofN;
    const lRet = lbPct > 0 ? Math.round(liq * liqM * 100) / 100 : 0.0;
    if (lbPct > 0) { liq += lRet; fyProf += lRet; }
    const hStart = hedge + liq, br = r.h_pct / 100.0;
    const hN = jbPct > 0 ? Math.round(hedge * br * 100) / 100 : 0.0;
    if (jbPct > 0) { hedge = Math.max(0, hedge + hN); totH += hN; }
    let moved = 0.0, fee = 0.0, out = 0.0;
    let tot = cash + liq + hedge;
    if ((jbPct + lbPct) > 0 && tot > 0 && (cash / tot - cashPct) > 0.10) {
      const mv = isDefaultMix ? Math.round(((cash - hedge) / 2) * 100) / 100 : Math.round((cash - tot * cashPct) * 100) / 100;
      const wJb = jbPct / (jbPct + lbPct), wLb = lbPct / (jbPct + lbPct);
      const mvJb = Math.round(mv * wJb * 100) / 100, mvLb = Math.round(mv * wLb * 100) / 100;
      fee = Math.round(((mvJb > 0 ? mvJb * 0.0012 + 35.40 : 0) + (mvLb > 0 ? 35.40 : 0)) * 100) / 100;
      if (mv > fee) { cash -= mv; hedge += Math.max(0, mvJb - (mvJb > 0 ? mvJb*0.0012+35.40 : 0)); liq += Math.max(0, mvLb - (mvLb > 0 ? 35.40 : 0)); moved = mv; rebFee += fee; rebCnt += 1; tot = cash + liq + hedge; }
    }
    const sf = isDefaultMix ? Math.round((hedge - cash) * 100) / 100 : ((jbPct + lbPct) > 0 ? Math.round((tot * cashPct - cash) * 100) / 100 : 0.0);
    if ((jbPct + lbPct) > 0 && sf > 0 && maxTopup > 0) {
      out = Math.round(Math.min(sf, maxTopup) * 100) / 100;
      cash += out; totOut += out; topCnt += 1; tot = cash + liq + hedge;
    }
    if (tot > peak) peak = tot;
    const ddP = peak > 0 ? (peak - tot) / peak * 100.0 : 0.0;
    if (ddP > maxDD) maxDD = ddP;
    yrBench[yr] *= (1.0 + br); yrEnd[yr] = tot;
    const sRet = moStart > 0 ? ((tot - out) / moStart - 1.0) : 0.0;
    sRets.push(sRet); bRets.push(br);
    monthly.push({
      ...r, bof_n: bofN, bof_pct: moStart > 0 ? Math.round(bofN / moStart * 10000) / 100 : 0,
      h_cap: Math.round(hStart * 100) / 100, h_n: hN, moved_etf: moved, rebal_fee: fee, outside: out,
      tax: 0.0, s_ret: Math.round(sRet * 10000) / 100, alpha: Math.round((sRet - br) * 10000) / 100,
      cash_eq: Math.round(cash), hedge_eq: Math.round(hedge + liq), cum_inv: Math.round(100000 + totOut), cum_s: Math.round(tot * 100) / 100,
      dd_pct: Math.round(ddP * 100) / 100
    });
  });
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
  const worstYr = Math.min(...yearly.map(y=>y.s_pct));
  const verdict = `Start ${yrs[0]} (Rs.1L) | JB:${Math.round(jbPct*100)}% LB:${Math.round(lbPct*100)}% Cash:${Math.round(cashPct*100)}% | TopUp Max Rs.${maxTopup.toLocaleString('en-IN')}/mo (${topCnt}x) | Post-Tax: Rs.${Math.round(finEq).toLocaleString('en-IN')} (${cagr.toFixed(1)}% CAGR on Rs.${Math.round(totInv).toLocaleString('en-IN')}) | Max DD ${maxDD.toFixed(1)}% | WorstYr ${worstYr>=0?'+':''}${worstYr}% | Sharpe ${sharpe.toFixed(2)}`;
  return {
    ...raw, verdict, monthly, yearly, roll_3y,
    metrics: {
      ...raw.metrics, final_equity: Math.round(finEq), final_cash: Math.round(cash), final_hedge: Math.round(hedge + liq),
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
"""
    html = html.replace("function render() {", recalc_js + "\nfunction render() {")

    html = html.replace(
        '  <div class="card">\n    <h3>Month-by-Month Realistic Cash + ETF Ledger</h3>',
        '  <div class="card">\n'
        '    <h3>2-Year Rolling Windows Table (Fresh Rs.1,00,000 Start per Window &mdash; Live for Selected Filters)</h3>\n'
        '    <table>\n'
        '      <thead><tr><th class="tal">2-Year Window</th><th>Months</th><th>Total Invested</th><th>Post-Tax Final Equity</th><th>2Y Total Return %</th><th>2Y CAGR %</th><th>Next50 2Y CAGR %</th><th>2Y Max DD %</th></tr></thead>\n'
        '      <tbody id="roll2yBody"></tbody>\n'
        '      <tfoot id="roll2yFoot" style="background:#f8fafc;font-weight:700;"></tfoot>\n'
        '    </table>\n'
        '  </div>\n\n'
        '  <div class="card">\n    <h3>Month-by-Month Realistic Cash + ETF Ledger</h3>',
    )
    roll2y_js = """
  document.getElementById('hmTable').innerHTML = hm + `</tbody>`;
  const w2Rows = [];
  for (let y = 2016; y <= 2025; y++) {
    const sy = String(y), ey = String(y + 1).slice(2);
    const base2y = item.by_wait[wk][sy][cbk][useHedge ? 'hedged' : 'unhedged'];
    const slice2y = { ...base2y, monthly: base2y.monthly.slice(0, 24) };
    const res2y = recalcWithTopup(slice2y, topupCap, useHedge, true, jbPct/100, lbPct/100);
    const m2 = res2y.metrics;
    const bComp = res2y.monthly.reduce((acc, r) => acc * (1 + r.h_pct / 100.0), 1.0);
    const bCagr = (Math.pow(bComp, 12 / res2y.monthly.length) - 1) * 100.0;
    const totRet = (m2.final_equity / m2.total_invested - 1) * 100.0;
    w2Rows.push({ lbl: `${sy}-${ey}`, n: res2y.monthly.length, inv: m2.total_invested, eq: m2.final_equity, totRet, cagr: m2.cagr_pct, bCagr, dd: m2.max_dd_pct });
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
"""
    html = html.replace("  document.getElementById('hmTable').innerHTML = hm + `</tbody>`;", roll2y_js)

    old_bars = "function svgBars(items, lblS, lblB) {"
    new_bars = (
        "function svgBars(items, lblS, lblB) {\n"
        "  if (!items || !items.length) return '<div style=\"color:#64748b;font-size:12px;padding:24px 0;\">Needs 3+ years of data from selected Start Year.</div>';"
    )
    html = html.replace(old_bars, new_bars)
    return html.replace("__DATA_JSON__", json.dumps(payload))


def main() -> None:
    next50_m = _load_next50_monthly("2016-01", "2026-11")
    sig_tbl = pq.read_table(
        SIG_PATH, columns=["symbol", "date", "bo_time", "fail_time", "side", "tr5", "tr6"]
    ).to_pandas()
    sig_tbl = sig_tbl[sig_tbl["side"] == "SHORT"]
    meta_map = {
        (str(r.symbol), str(r.date), str(r.bo_time), str(r.fail_time)): (str(r.tr5), str(r.tr6))
        for r in sig_tbl.itertuples(index=False)
    }

    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    cands_by_wait: dict[str, list[dict]] = {}
    for wk, mw, _ in WAIT_MINS:
        raw = eng.recalculate({**BASE_PARAMS, "variant": "all", "max_wait_mins": mw})["trades"]
        for c in raw:
            c["tr5"], c["tr6"] = meta_map.get(
                (c["symbol"], c["date"], c["bo_time"], c["fail_time"]), ("OTHER", "OTHER")
            )
        cands_by_wait[wk] = raw

    configs = [
        ("win_c3_tr6", "tr6", 3, "[Winner] C=3 | 6-Candle Trend (tr6) | 0.50% Risk"),
        ("alt_c3_tr5", "tr5", 3, "[Alt Low-DD] C=3 | 5-Candle Trend (tr5) | 0.50% Risk"),
    ]

    payload = []
    for cid, tr_col, cc, title in configs:
        by_wait = {}
        for wk, mw, wlbl in WAIT_MINS:
            sub = [c for c in cands_by_wait[wk] if c[tr_col] in ("DN", "OTHER")]
            by_year = {}
            for syr in START_YEARS:
                by_cb = {}
                for cb_k, cb_scale, cb_lbl in CB_SCALES:
                    modes = {}
                    for mode_key, use_h in (("hedged", True), ("unhedged", False)):
                        sim = _simulate_realistic(
                            sub,
                            bench_m=next50_m,
                            max_concurrent=cc,
                            risk_pct=0.005,
                            mo_cb_pct=5.0,
                            use_hedge=use_h,
                            start_ym=f"{syr}-01",
                            post_cb_scale=cb_scale,
                            max_per_sym_day=1,
                        )
                        m = sim["metrics"]
                        verdict = (
                            f"Start {syr} (Rs.1L) | {wlbl} | {cb_lbl} | {'HEDGED (50% Next50)' if use_h else 'UNHEDGED'} | "
                            f"Post-Tax: Rs.{m['final_equity']:,.0f} ({m['cagr_pct']}% CAGR on Rs.{m['total_invested']:,.0f}) | "
                            f"Max DD {m['max_dd_pct']}% | WorstYr {m['worst_yr_pct']:+.1f}% | Sharpe {m['sharpe']}"
                        )
                        if cid == "win_c3_tr6" and syr in ("2016", "2025") and cb_k == "0" and use_h:
                            print(f"  [{cid} | w={wk} | syr={syr}] {verdict}", flush=True)
                        modes[mode_key] = {
                            "title": f"{title} | {wlbl} | {cb_lbl} | Start {syr}",
                            "hedge_label": "Nifty Next 50",
                            "verdict": verdict,
                            "rules": {
                                "Start & Capital": f"Starts {syr}-01 with Rs.1,00,000 | Max Rs.20k/mo Top-Up" if use_h else f"Starts {syr}-01 with Rs.1,00,000 (No Hedge)",
                                "Side & Trend": f"SHORT only | {tr_col} pdf_regime (Down & Sideways, last 3 SH + 3 SL)",
                                "Entry & SL": f"Band 0.00-0.10% | {wlbl} | VRZ + 0.25% SL | Fixed 3.0% Target",
                                "Concurrency & CB": f"Max Concurrent = {cc} | Max 1/Stock/Day | 0.50% Risk | {cb_lbl} | 31.2% FY Tax",
                                "Hedge Overlay": "50% Next50 ETF (Zerodha 50:50 Margin Cap, Never Sold)" if use_h else "Disabled (0% Hedge, 100% Cash BOF)",
                            },
                            **sim,
                        }
                    by_cb[cb_k] = modes
                by_year[syr] = by_cb
            by_wait[wk] = by_year
        payload.append({"id": cid, "title": title, "by_wait": by_wait})

    OUT_HTML.write_text(_build_html_with_controls(payload), encoding="utf-8")
    print(f"Saved Interactive Playground Factsheet -> {OUT_HTML} ({OUT_HTML.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
