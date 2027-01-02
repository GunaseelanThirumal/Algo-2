"""Realistic One-Way Cash->ETF Rebalance & Outside Top-Up Factsheet (2016-2026).

Models real-world Zerodha constraints requested by user:
1. Separate Intraday Cash (`cash_eq`) and Hedge ETF (`hedge_eq`, never sold).
2. One-way Cash -> ETF transfer ONLY when (Cash% - Hedge%) > 10% (i.e. >55% Cash vs <45% ETF),
   restoring 50:50 and deducting 0.12% ETF buy charges (STT+Stamp+GST) + Rs.35.40 pledge fee.
3. NEVER sell ETF (hedge_eq) to refill intraday cash (zero STCG/LTCG on ETF).
4. Add outside cash into intraday capital (`cash_eq`) ONLY if shortfall (hedge_eq - cash_eq) is
   positive and < Rs.20,000.
5. Zerodha intraday friction + 31.2% Indian FY tax (deducted from cash_eq at March-end with
   speculative loss carry-forward).

Output: strategy_analysis/PHASE2_REALISTIC_HEDGE_10Y.html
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

from live_engine.indicators import calculate_zerodha_friction
from live_engine.ledger_server import MicroCacheEngine
from strategy_analysis.build_hedge_variants_factsheet import (
    BASE_PARAMS,
    VARIANTS,
    _load_next50_monthly,
)
from strategy_analysis.build_mf_factsheet import _fy_label
from strategy_analysis.institutional_evaluator import (
    BASE_CAPITAL,
    M1_PATH,
    SIG_PATH,
    _load_nifty_monthly,
)

OUT_HTML = ROOT / "strategy_analysis" / "PHASE2_REALISTIC_HEDGE_10Y.html"
ETF_BUY_COST_PCT = 0.0012  # ~0.10% STT + 0.015% Stamp + Exchange/GST
PLEDGE_FEE_RS = 35.40      # Rs.30 + 18% GST per pledge


def _simulate_realistic(
    candidates: list[dict],
    bench_m: dict[str, float],
    max_concurrent: int,
    risk_pct: float,
    mo_cb_pct: float,
    tax_rate: float = 0.312,
    diff_thresh: float = 0.10,
    max_topup_rs: float = 20000.0,
    use_hedge: bool = True,
    start_ym: str = "2016-01",
    post_cb_scale: float = 0.0,
    max_per_sym_day: int = 0,
) -> dict:
    all_months = sorted(m for m in bench_m.keys() if m >= start_ym)
    all_years = sorted({m[:4] for m in all_months})
    by_month_cands: dict[str, list[dict]] = defaultdict(list)
    for c in candidates:
        ym_c = c["date"][:7]
        if ym_c >= start_ym:
            by_month_cands[ym_c].append(c)

    cash_eq = BASE_CAPITAL * 0.5 if use_hedge else BASE_CAPITAL
    hedge_eq = BASE_CAPITAL * 0.5 if use_hedge else 0.0
    total_eq = cash_eq + hedge_eq
    peak_eq = total_eq
    max_dd_pct = 0.0
    max_dd_rs = 0.0
    cum_bench = BASE_CAPITAL

    total_taken = 0
    total_wins = 0
    total_fric = 0.0
    total_tax = 0.0
    total_bof_net = 0.0
    total_hedge_net = 0.0
    total_rebal_fee = 0.0
    total_outside_added = 0.0
    rebal_count = 0
    topup_count = 0
    gross_wins = 0.0
    gross_losses = 0.0
    active: list[tuple[str, str]] = []

    cur_fy = _fy_label(all_months[0])
    fy_bof_profit = 0.0
    carry_fwd_loss = 0.0

    monthly_rows: list[dict] = []
    yr_start_eq: dict[str, float] = {}
    yr_end_eq: dict[str, float] = {}
    yr_bench_comp: dict[str, float] = defaultdict(lambda: 1.0)
    strat_m_rets: list[float] = []
    bench_m_rets: list[float] = []

    for ym in all_months:
        fy_now = _fy_label(ym)
        if fy_now != cur_fy:
            if fy_bof_profit > 0:
                taxable = max(0.0, fy_bof_profit - carry_fwd_loss)
                carry_fwd_loss = max(0.0, carry_fwd_loss - fy_bof_profit)
                tax_cut = round(taxable * tax_rate, 2)
                if tax_cut > 0:
                    cash_eq = max(500.0, cash_eq - tax_cut)
                    total_eq = cash_eq + hedge_eq
                    total_tax += tax_cut
                    if monthly_rows:
                        monthly_rows[-1]["tax"] = tax_cut
                        monthly_rows[-1]["cash_eq"] = round(cash_eq, 2)
                        monthly_rows[-1]["cum_s"] = round(total_eq, 2)
            else:
                carry_fwd_loss += abs(fy_bof_profit)
            cur_fy = fy_now
            fy_bof_profit = 0.0

        yr = ym[:4]
        if yr not in yr_start_eq:
            yr_start_eq[yr] = cash_eq + hedge_eq
        mo_start_eq = cash_eq + hedge_eq
        mo_start_cash = cash_eq
        mo_start_hedge = hedge_eq
        mo_halted = False
        mo_t = mo_w = 0
        mo_r = mo_f = mo_bof_n = 0.0
        mo_rebal_fee = 0.0
        mo_moved_etf = 0.0
        mo_outside = 0.0

        mo_fd_note = 0
        sym_day_counts: dict[tuple[str, str], int] = defaultdict(int)
        for c in by_month_cands.get(ym, []):
            if mo_halted and post_cb_scale <= 0.0:
                continue
            if max_per_sym_day > 0 and sym_day_counts[(c["symbol"], c["date"])] >= max_per_sym_day:
                continue
            scale = post_cb_scale if mo_halted else 1.0
            in_k = f"{c['date']} {c['in_time']}"
            out_k = f"{c['date']} {c['out_time']}"
            active = [(ok, sm) for (ok, sm) in active if ok > in_k]
            if any(sm == c["symbol"] for _, sm in active) or len(active) >= max_concurrent:
                continue
            active.append((out_k, c["symbol"]))

            total_eq = cash_eq + hedge_eq
            is_long = c["side"] == "LONG"
            risk_ps = abs(c["entry"] - c["sl"])
            if risk_ps <= 0 or c["entry"] <= 0:
                continue
            # Zerodha 50:50 cash-to-collateral rule caps usable collateral at cash_eq
            eff_cap = (min(cash_eq + 0.90 * hedge_eq, 2.0 * cash_eq) if use_hedge else cash_eq) * scale
            max_q = int((eff_cap * 4.5 / max_concurrent) // c["entry"])
            qty = min(max_q, int((total_eq * scale * risk_pct) // risk_ps))
            if qty <= 0:
                continue
            sym_day_counts[(c["symbol"], c["date"])] += 1
            pnl_ps = (c["exit_px"] - c["entry"]) if is_long else (c["entry"] - c["exit_px"])
            gross = round(pnl_ps * qty, 2)
            fric = round(
                calculate_zerodha_friction(c["entry"], qty, "BUY" if is_long else "SELL")
                + calculate_zerodha_friction(c["exit_px"], qty, "SELL" if is_long else "BUY"),
                2,
            )
            net = round(gross - fric, 2)
            cash_eq = max(500.0, cash_eq + net)
            total_eq = cash_eq + hedge_eq

            mo_t += 1
            total_taken += 1
            if net > 0:
                mo_w += 1
                total_wins += 1
                gross_wins += net
            elif net < 0:
                gross_losses += abs(net)
            mo_r += float(c["r_val"])
            mo_f += fric
            mo_bof_n += net
            total_fric += fric
            total_bof_net += net
            fy_bof_profit += net

            if total_eq > peak_eq:
                peak_eq = total_eq
            dd_rs = peak_eq - total_eq
            dd_p = dd_rs / peak_eq * 100.0 if peak_eq > 0 else 0.0
            if dd_p > max_dd_pct:
                max_dd_pct = dd_p
            if dd_rs > max_dd_rs:
                max_dd_rs = dd_rs

            if mo_cb_pct > 0 and mo_start_eq > 0:
                if (total_eq - mo_start_eq) / mo_start_eq * 100.0 <= -mo_cb_pct:
                    mo_halted = True

        # Apply Hedge ETF return on current hedge_eq (ETF is never sold)
        br = bench_m[ym]
        h_pnl = round(hedge_eq * br, 2) if use_hedge else 0.0
        if use_hedge:
            hedge_eq = max(0.0, hedge_eq + h_pnl)
            total_hedge_net += h_pnl
        total_eq = cash_eq + hedge_eq

        # Rule 1: One-way Cash -> ETF sweep ONLY if (cash% - hedge%) > 10%
        if use_hedge and total_eq > 0:
            cash_sh = cash_eq / total_eq
            hedge_sh = hedge_eq / total_eq
            if (cash_sh - hedge_sh) > diff_thresh:
                move_amt = round((cash_eq - hedge_eq) / 2.0, 2)
                fee = round(move_amt * ETF_BUY_COST_PCT + PLEDGE_FEE_RS, 2)
                if move_amt > fee:
                    cash_eq -= move_amt
                    hedge_eq += (move_amt - fee)
                    mo_moved_etf = move_amt
                    mo_rebal_fee = fee
                    total_rebal_fee += fee
                    rebal_count += 1
                    total_eq = cash_eq + hedge_eq

        # Rule 2: Cap outside cash top-up into intraday capital at max Rs.20,000/month
        shortfall = round(hedge_eq - cash_eq, 2) if use_hedge else 0.0
        if use_hedge and shortfall > 0:
            topup = round(min(shortfall, max_topup_rs), 2)
            cash_eq += topup
            mo_outside = topup
            total_outside_added += topup
            topup_count += 1
            total_eq = cash_eq + hedge_eq

        if total_eq > peak_eq:
            peak_eq = total_eq
        dd_rs = peak_eq - total_eq
        dd_p = dd_rs / peak_eq * 100.0 if peak_eq > 0 else 0.0
        if dd_p > max_dd_pct:
            max_dd_pct = dd_p
        if dd_rs > max_dd_rs:
            max_dd_rs = dd_rs

        cum_bench *= (1.0 + br)
        yr_bench_comp[yr] *= (1.0 + br)
        yr_end_eq[yr] = total_eq

        # Organic monthly return (excludes outside cash injection)
        organic_end = total_eq - mo_outside
        tot_ret = (organic_end / mo_start_eq - 1.0) if mo_start_eq > 0 else 0.0
        bof_ret = (mo_bof_n / mo_start_eq * 100.0) if mo_start_eq > 0 else 0.0
        strat_m_rets.append(tot_ret)
        bench_m_rets.append(br)
        cur_dd_pct = round((peak_eq - total_eq) / peak_eq * 100.0, 2) if peak_eq > 0 else 0.0

        monthly_rows.append({
            "ym": ym,
            "t": mo_t,
            "w": mo_w,
            "wr": round(mo_w / max(1, mo_t) * 100.0, 1),
            "r": round(mo_r, 2),
            "f": round(mo_f, 2),
            "bof_n": round(mo_bof_n, 2),
            "bof_pct": round(bof_ret, 2),
            "h_cap": round(mo_start_hedge, 2),
            "h_n": h_pnl,
            "h_pct": round(br * 100.0, 2),
            "moved_etf": mo_moved_etf,
            "rebal_fee": mo_rebal_fee,
            "outside": mo_outside,
            "tax": 0.0,
            "s_ret": round(tot_ret * 100.0, 2),
            "alpha": round((tot_ret - br) * 100.0, 2),
            "cash_eq": round(cash_eq, 2),
            "hedge_eq": round(hedge_eq, 2),
            "cum_inv": round(BASE_CAPITAL + total_outside_added, 2),
            "cum_s": round(total_eq, 2),
            "cum_b": round(cum_bench, 2),
            "dd_pct": cur_dd_pct,
        })

    yearly_rows = []
    for y in all_years:
        s_yr_pct = round((yr_end_eq[y] / yr_start_eq[y] - 1.0) * 100.0, 1)
        b_yr_pct = round((yr_bench_comp[y] - 1.0) * 100.0, 1)
        yearly_rows.append({
            "yr": y,
            "s_pct": s_yr_pct,
            "b_pct": b_yr_pct,
            "net": round(yr_end_eq[y] - yr_start_eq[y], 2),
        })

    roll_3y = []
    for i in range(len(all_years) - 2):
        y0, y2 = all_years[i], all_years[i + 2]
        s_3y_cagr = ((yr_end_eq[y2] / yr_start_eq[y0]) ** (1.0 / 3.0) - 1.0) * 100.0
        b_3y = ((yr_bench_comp[all_years[i]] * yr_bench_comp[all_years[i + 1]] * yr_bench_comp[all_years[i + 2]]) ** (1.0 / 3.0) - 1.0) * 100.0
        roll_3y.append({
            "win": f"{y0[2:]}-{y2[2:]}",
            "s_pct": round(s_3y_cagr, 1),
            "b_pct": round(b_3y, 1),
        })

    n_m = len(all_months)
    total_invested = BASE_CAPITAL + total_outside_added
    cagr = ((total_eq / total_invested) ** (12.0 / n_m) - 1.0) * 100.0
    rf_m = 0.06 / 12.0
    ex = [s - rf_m for s in strat_m_rets]
    mean_ex = sum(ex) / n_m
    std_m = math.sqrt(sum((x - mean_ex) ** 2 for x in ex) / max(1, n_m - 1))
    sharpe = (mean_ex / std_m * math.sqrt(12.0)) if std_m > 0 else 0.0
    down_m = [min(0.0, x) for x in ex]
    down_dev = math.sqrt(sum(x * x for x in down_m) / n_m)
    sortino = (mean_ex / down_dev * math.sqrt(12.0)) if down_dev > 0 else 0.0

    up_s = [s for s, b in zip(strat_m_rets, bench_m_rets) if b > 0]
    up_b = [b for b in bench_m_rets if b > 0]
    dn_s = [s for s, b in zip(strat_m_rets, bench_m_rets) if b < 0]
    dn_b = [b for b in bench_m_rets if b < 0]
    up_cap = (sum(up_s) / sum(up_b) * 100.0) if sum(up_b) != 0 else 0.0
    dn_cap = (sum(dn_s) / sum(dn_b) * 100.0) if sum(dn_b) != 0 else 0.0

    mean_s = sum(strat_m_rets) / n_m
    mean_b = sum(bench_m_rets) / n_m
    var_b = sum((b - mean_b) ** 2 for b in bench_m_rets)
    cov_sb = sum((s - mean_s) * (b - mean_b) for s, b in zip(strat_m_rets, bench_m_rets))
    beta = (cov_sb / var_b) if var_b > 0 else 0.0
    alpha_ann = ((mean_s - rf_m) - beta * (mean_b - rf_m)) * 12.0 * 100.0

    worst_yr = min(r["s_pct"] for r in yearly_rows)
    pos_yrs = sum(1 for r in yearly_rows if r["s_pct"] > 0)
    pf = gross_wins / gross_losses if gross_losses > 0 else 99.0

    return {
        "metrics": {
            "final_equity": round(total_eq, 2),
            "final_cash": round(cash_eq, 2),
            "final_hedge": round(hedge_eq, 2),
            "total_invested": round(total_invested, 2),
            "outside_added": round(total_outside_added, 2),
            "topup_count": topup_count,
            "rebal_count": rebal_count,
            "rebal_fee": round(total_rebal_fee, 2),
            "cagr_pct": round(cagr, 1),
            "max_dd_pct": round(max_dd_pct, 1),
            "worst_yr_pct": round(worst_yr, 1),
            "roll_3y_avg_pct": round(sum(r["s_pct"] for r in roll_3y) / len(roll_3y), 1) if roll_3y else 0.0,
            "roll_3y_min_pct": round(min(r["s_pct"] for r in roll_3y), 1) if roll_3y else 0.0,
            "sharpe": round(sharpe, 2),
            "sortino": round(sortino, 2),
            "up_capture_pct": round(up_cap, 1),
            "dn_capture_pct": round(dn_cap, 1),
            "alpha_ann_pct": round(alpha_ann, 1),
            "beta": round(beta, 3),
            "pos_years": f"{pos_yrs}/{len(all_years)}",
            "profit_factor": round(pf, 2),
            "total_fric": round(total_fric, 0),
            "total_tax": round(total_tax, 0),
            "total_bof_net": round(total_bof_net, 0),
            "total_hedge_net": round(total_hedge_net, 0),
        },
        "monthly": monthly_rows,
        "yearly": yearly_rows,
        "roll_3y": roll_3y,
    }


HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>BOF Phase 2 Realistic One-Way Rebalance Factsheet (2016-2026)</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; background: #f4f6f9; color: #1e293b; }
  .topbar { background: #0f172a; color: #fff; padding: 16px 24px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
  .topbar h1 { margin: 0; font-size: 19px; font-weight: 700; }
  .topbar .sub { font-size: 12px; color: #94a3b8; margin-top: 2px; }
  select { padding: 8px 12px; border-radius: 6px; border: 1px solid #475569; background: #1e293b; color: #fff; font-size: 13px; min-width: 440px; }
  .wrap { max-width: 1520px; margin: 18px auto; padding: 0 18px 36px; }
  .card { background: #fff; border-radius: 10px; padding: 16px 18px; box-shadow: 0 1px 4px rgba(15,23,42,0.08); margin-bottom: 16px; }
  .card h3 { margin: 0 0 10px; font-size: 15px; color: #0f172a; }
  .rules-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; }
  .rule-item { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 8px 10px; font-size: 12px; }
  .rule-item b { color: #0f172a; }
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
  .scroll-tbl { max-height: 560px; overflow-y: auto; border: 1px solid #e2e8f0; border-radius: 8px; }
  .hm td { text-align: center; font-size: 11px; font-weight: 600; padding: 6px 4px; }
  .legend { display: flex; gap: 14px; font-size: 11px; color: #475569; margin-bottom: 6px; }
  .dot { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 4px; vertical-align: middle; }
</style>
</head>
<body>
<div class="topbar">
  <div>
    <h1>BOF Phase 2 Realistic One-Way Rebalance Factsheet (2016-2026)</h1>
    <div class="sub">Cash->ETF Sweep Only if (Cash%-Hedge%)&gt;10% (0.12% + Rs.35.40 fee) | Never Sell ETF | Outside Top-Up &lt;Rs.20k | 31.2% FY Tax</div>
  </div>
  <select id="stratSel" onchange="render()"></select>
</div>

<div class="wrap">
  <div class="card">
    <h3 id="stratTitle">Strategy Details</h3>
    <div id="verdictBadge" style="font-size:13px;font-weight:700;color:#1d4ed8;margin-bottom:10px;"></div>
    <div class="rules-grid" id="rulesGrid"></div>
  </div>

  <div class="kpi-grid" id="kpiGrid"></div>

  <div class="charts-2">
    <div class="card"><h3>Growth of Capital: Strategy Total vs Hedge Benchmark</h3><div id="chGrowth"></div></div>
    <div class="card"><h3>Underwater / True Peak-to-Trough Drawdown (%)</h3><div id="chDD"></div></div>
    <div class="card"><h3>3-Year Rolling CAGR (%) vs Benchmark</h3><div id="chRoll3Y"></div></div>
    <div class="card"><h3>Calendar-Year Returns (%) vs Benchmark</h3><div id="chYearly"></div></div>
  </div>

  <div class="card">
    <h3>Monthly Return Heatmap (%)</h3>
    <div style="overflow-x:auto;"><table class="hm" id="hmTable"></table></div>
  </div>

  <div class="card">
    <h3>Month-by-Month Realistic Cash + ETF Ledger</h3>
    <div class="scroll-tbl">
      <table>
        <thead><tr><th class="tal">Month</th><th>Trades</th><th>Win%</th><th>BOF Net</th><th>BOF %</th><th>Hedge Cap</th><th>Hedge Ret</th><th>Hedge %</th><th>Cash->ETF</th><th>Outside TopUp</th><th>FY Tax</th><th>Total %</th><th>Cash End</th><th>ETF End</th><th>Invested</th><th>Total Equity</th><th>DD %</th></tr></thead>
        <tbody id="moBody"></tbody>
      </table>
    </div>
  </div>
</div>

<script>
const DATA = __DATA_JSON__;
const sel = document.getElementById('stratSel');
DATA.forEach((d, idx) => { const o = document.createElement('option'); o.value = idx; o.textContent = d.title; sel.appendChild(o); });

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
  const d = DATA[parseInt(sel.value, 10) || 0], m = d.metrics;
  document.getElementById('stratTitle').textContent = d.title;
  document.getElementById('verdictBadge').textContent = d.verdict;
  document.getElementById('rulesGrid').innerHTML = Object.entries(d.rules).map(([k, v]) => `<div class="rule-item"><b>${k}:</b> ${v}</div>`).join('');

  document.getElementById('kpiGrid').innerHTML = `
    <div class="kpi"><div class="lbl">Final Total Equity</div><div class="val pos">Rs.${m.final_equity.toLocaleString('en-IN')}</div></div>
    <div class="kpi"><div class="lbl">Cash / ETF Split</div><div class="val" style="font-size:13px">${fmtRs(m.final_cash)} / ${fmtRs(m.final_hedge)}</div></div>
    <div class="kpi"><div class="lbl">Total Invested (1L+TopUp)</div><div class="val" style="font-size:13px">Rs.${m.total_invested.toLocaleString('en-IN')} (${m.topup_count}x)</div></div>
    <div class="kpi"><div class="lbl">True CAGR (10.9 Yrs)</div><div class="val pos">${m.cagr_pct}%</div></div>
    <div class="kpi"><div class="lbl">3Y Roll CAGR Avg / Min</div><div class="val ${m.roll_3y_min_pct>0?'pos':'neg'}">${m.roll_3y_avg_pct}% / ${m.roll_3y_min_pct}%</div></div>
    <div class="kpi"><div class="lbl">True Max Drawdown</div><div class="val neg">${m.max_dd_pct}% (WorstYr ${m.worst_yr_pct}%)</div></div>
    <div class="kpi"><div class="lbl">Sharpe / Sortino</div><div class="val">${m.sharpe} / ${m.sortino}</div></div>
    <div class="kpi"><div class="lbl">ETF Sweeps / Fee</div><div class="val" style="font-size:13px">${m.rebal_count}x / Rs.${m.rebal_fee.toLocaleString('en-IN')}</div></div>`;

  const lbls = d.monthly.map(x => x.ym);
  document.getElementById('chGrowth').innerHTML = svgLine(d.monthly.map(x => x.cum_s), d.monthly.map(x => x.cum_b), lbls, fmtRs, '#1d4ed8', '#64748b', 'Strategy Total (Rs)', `${d.hedge_label} (Rs)`);
  document.getElementById('chDD').innerHTML = svgLine(d.monthly.map(x => -x.dd_pct), null, lbls, v => v.toFixed(0)+'%', '#dc2626', null, 'Drawdown %', null, true);
  document.getElementById('chRoll3Y').innerHTML = svgBars(d.roll_3y, 'Strategy 3Y CAGR %', `${d.hedge_label} 3Y CAGR %`);
  document.getElementById('chYearly').innerHTML = svgBars(d.yearly, 'Strategy Yearly %', `${d.hedge_label} Yearly %`);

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
      <td>Rs.${(r.cum_inv||100000).toLocaleString('en-IN')}</td>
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
    nifty50_m = _load_nifty_monthly("2016-01", "2026-11")
    next50_m = _load_next50_monthly("2016-01", "2026-11")
    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    res = eng.recalculate(BASE_PARAMS)
    candidates = res["trades"]

    payload = []
    for v in VARIANTS:
        bench_m = next50_m if v["hedge_bench"] == "next50" else nifty50_m
        sim = _simulate_realistic(
            candidates,
            bench_m=bench_m,
            max_concurrent=v["max_concurrent"],
            risk_pct=v["risk_pct"],
            mo_cb_pct=v["mo_cb_pct"],
        )
        m = sim["metrics"]
        verdict = (
            f"Post-Tax Realistic: Rs.{m['final_equity']:,.0f} ({m['cagr_pct']}% CAGR on Rs.{m['total_invested']:,.0f} invested) | "
            f"Cash: Rs.{m['final_cash']:,.0f} | ETF: Rs.{m['final_hedge']:,.0f} | "
            f"Max DD {m['max_dd_pct']}% | WorstYr {m['worst_yr_pct']:+.1f}% | "
            f"Sweeps: {m['rebal_count']}x (Fee Rs.{m['rebal_fee']:,.0f}) | Outside TopUp: Rs.{m['outside_added']:,.0f} ({m['topup_count']}x)"
        )
        print(f"  [{v['id']}] {verdict}", flush=True)
        payload.append({
            "id": v["id"],
            "title": v["title"],
            "hedge_label": v["hedge_label"],
            "verdict": verdict,
            "rules": v["rules"],
            **sim,
        })

    OUT_HTML.write_text(HTML_TEMPLATE.replace("__DATA_JSON__", json.dumps(payload)), encoding="utf-8")
    print(f"Saved Realistic One-Way Rebalance Factsheet -> {OUT_HTML} ({OUT_HTML.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
