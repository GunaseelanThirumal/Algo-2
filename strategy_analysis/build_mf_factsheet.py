"""Generate Mutual-Fund-Style Institutional Factsheet with TRUE 100% Continuous Compounding (2016-2026).

Reinvests 100% of returns continuously (no Jan 1 reset) across:
- [Phase 2 Best] C3 Fixed 3.0% | 0.50% Risk | -5% Monthly CB | 50% Nifty 50 Hedge
- [Phase 2 Standalone] C3 Fixed 3.0% | 0.50% Risk | -5% Monthly CB
- #1 Top Overall (full 4.5x), #3 Highest Sharpe (full 4.5x), #6 Lowest DD (full 4.5x), #7 Live Baseline (full 4.5x)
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
from strategy_analysis.institutional_evaluator import (
    BASE_CAPITAL,
    M1_PATH,
    RISK_FREE_ANNUAL,
    SIG_PATH,
    _load_nifty_monthly,
)

OUT_HTML = ROOT / "strategy_analysis" / "MUTUAL_FUND_FACTSHEET_10Y.html"

FINALISTS = [
    {
        "id": "p2_c3_hedged",
        "sizing": "risk",
        "risk_pct": 0.005,
        "mo_cb_pct": 5.0,
        "hedge_nifty": 0.5,
        "title": "[Phase 2 Best] C3 Fixed 3.0% | 0.50% Risk | -5% Monthly CB | 50% Nifty 50 Hedge",
        "rules": {
            "Compounding": "100% Continuous Reinvestment (no Jan 1 reset)",
            "Side & Trend": "SHORT only | pdf_regime (Down & Sideways)",
            "Entry & SL": "Band 0.00-0.10% | VRZ + 0.25% fixed SL | Fixed 3.0% Target",
            "Risk & Circuit Breaker": "0.50% Risk/Trade | -5% Monthly DD Circuit Breaker | Cutoff 14:00",
            "Hedge Overlay": "50% Passive Nifty 50 Core + BOF Intraday Overlay",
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
        "sizing": "risk",
        "risk_pct": 0.005,
        "mo_cb_pct": 5.0,
        "hedge_nifty": 0.0,
        "title": "[Phase 2 Standalone] C3 Fixed 3.0% | 0.50% Risk | -5% Monthly CB (No Hedge)",
        "rules": {
            "Compounding": "100% Continuous Reinvestment (no Jan 1 reset)",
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
        "sizing": "full",
        "risk_pct": 0.01,
        "mo_cb_pct": 0.0,
        "hedge_nifty": 0.0,
        "title": "#1 Full-Margin (SHORT pdf_regime | Band 0.00-0.10% | VRZ+0.25% | Fixed 2.0%)",
        "rules": {
            "Compounding": "100% Continuous Reinvestment (no Jan 1 reset)",
            "Side & Trend": "SHORT only | pdf_regime (Down & Sideways)",
            "Entry & SL": "Band 0.00-0.10% | VRZ + 0.25% fixed SL | Fixed 2.0% Target",
            "Sizing": "Full 4.5x Leverage | Max Conc = 1 | Cutoff 14:00",
        },
        "params": {
            "from_date": "2016-01-01", "to_date": "2026-12-01", "variant": "pdf_regime", "side": "SHORT",
            "entry_mode": "vrz_band", "entry_vrz_min_pct": 0.0, "entry_vrz_max_pct": 0.10,
            "sl_mode": "vrz", "sl_pct": 0.25, "target_mode": "fixed_pct", "fixed_target_pct": 2.0,
            "cutoff_time": "14:00", "eod_time": "15:10", "min_risk_pct": 0.0, "min_speed": 0.0,
            "max_concurrent": 0, "compound_yearly": False, "capital": BASE_CAPITAL, "leverage": 4.5,
        },
    },
    {
        "id": "cand_3",
        "sizing": "full",
        "risk_pct": 0.01,
        "mo_cb_pct": 0.0,
        "hedge_nifty": 0.0,
        "title": "#3 Full-Margin (SHORT pdf_regime | Band 0.00-0.10% | VRZ+0.25% | Fixed 3.0%)",
        "rules": {
            "Compounding": "100% Continuous Reinvestment (no Jan 1 reset)",
            "Side & Trend": "SHORT only | pdf_regime (Down & Sideways)",
            "Entry & SL": "Band 0.00-0.10% | VRZ + 0.25% fixed SL | Fixed 3.0% Target",
            "Sizing": "Full 4.5x Leverage | Max Conc = 1 | Cutoff 14:00",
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
        "id": "cand_6",
        "sizing": "full",
        "risk_pct": 0.01,
        "mo_cb_pct": 0.0,
        "hedge_nifty": 0.0,
        "title": "#6 Full-Margin (SHORT pdf_regime | Band 0.10-0.30% | VRZ+0.25% | Fixed 3.0% | Spd>=0.7x)",
        "rules": {
            "Compounding": "100% Continuous Reinvestment (no Jan 1 reset)",
            "Side & Trend": "SHORT only | pdf_regime (Down & Sideways)",
            "Entry & SL": "Band 0.10-0.30% | VRZ + 0.25% fixed SL | Fixed 3.0% Target",
            "Sizing": "Full 4.5x Leverage | Min Speed 0.70x | Max Conc = 1 | Cutoff 14:00",
        },
        "params": {
            "from_date": "2016-01-01", "to_date": "2026-12-01", "variant": "pdf_regime", "side": "SHORT",
            "entry_mode": "vrz_band", "entry_vrz_min_pct": 0.10, "entry_vrz_max_pct": 0.30,
            "sl_mode": "vrz", "sl_pct": 0.25, "target_mode": "fixed_pct", "fixed_target_pct": 3.0,
            "cutoff_time": "14:00", "eod_time": "15:10", "min_risk_pct": 0.0, "min_speed": 0.7,
            "max_concurrent": 0, "compound_yearly": False, "capital": BASE_CAPITAL, "leverage": 4.5,
        },
    },
    {
        "id": "live_base",
        "sizing": "full",
        "risk_pct": 0.01,
        "mo_cb_pct": 0.0,
        "hedge_nifty": 0.0,
        "title": "#7 Current Live EC2 Baseline (SHORT all | Band 0.10-0.20% | Extreme | 3.0R | Rk>=0.5% | Spd>=0.7x)",
        "rules": {
            "Compounding": "100% Continuous Reinvestment (no Jan 1 reset)",
            "Side & Trend": "SHORT only | all (Up, Down, Sideways)",
            "Entry & SL": "Band 0.10-0.20% | Extreme Candle SL | 3.0R Target",
            "Sizing": "Full 4.5x Leverage | Min Risk 0.50% | Min Speed 0.70x | Cutoff 14:00",
        },
        "params": {
            "from_date": "2016-01-01", "to_date": "2026-12-01", "variant": "all", "side": "SHORT",
            "entry_mode": "vrz_band", "entry_vrz_min_pct": 0.10, "entry_vrz_max_pct": 0.20,
            "sl_mode": "extreme", "sl_pct": 0.0, "target_mode": "r_mult", "reward_r": 3.0,
            "cutoff_time": "14:00", "eod_time": "15:10", "min_risk_pct": 0.5, "min_speed": 0.7,
            "max_concurrent": 0, "compound_yearly": False, "capital": BASE_CAPITAL, "leverage": 4.5,
        },
    },
]


def _fy_label(ym: str) -> str:
    yr, mo = int(ym[:4]), int(ym[5:7])
    fy_start = yr if mo >= 4 else yr - 1
    return f"FY{fy_start}-{str(fy_start + 1)[2:]}"


def _simulate_continuous(
    candidates: list[dict],
    nifty_m: dict[str, float],
    sizing: str,
    risk_pct: float,
    mo_cb_pct: float,
    hedge_nifty: float,
    tax_rate: float = 0.312,
) -> dict:
    """True 100% continuous compounding simulation with Zerodha friction + Indian FY (Apr-Mar) tax cut."""
    all_months = sorted(nifty_m.keys())
    all_years = sorted({m[:4] for m in all_months})
    by_month_cands: dict[str, list[dict]] = defaultdict(list)
    for c in candidates:
        by_month_cands[c["date"][:7]].append(c)

    eq = BASE_CAPITAL
    peak_eq = BASE_CAPITAL
    max_dd_pct = 0.0
    max_dd_rs = 0.0
    cum_nifty = BASE_CAPITAL

    total_taken = 0
    total_wins = 0
    total_fric = 0.0
    total_tax = 0.0
    gross_wins = 0.0
    gross_losses = 0.0
    active: list[tuple[str, str]] = []

    cur_fy = _fy_label(all_months[0])
    fy_profit = 0.0
    carry_fwd_loss = 0.0

    monthly_rows: list[dict] = []
    yr_start_eq: dict[str, float] = {}
    yr_end_eq: dict[str, float] = {}
    yr_nifty_comp: dict[str, float] = defaultdict(lambda: 1.0)
    strat_m_rets: list[float] = []
    bench_m_rets: list[float] = []

    for idx_m, ym in enumerate(all_months):
        fy_now = _fy_label(ym)
        if fy_now != cur_fy:
            # Deduct FY tax at end of March (or FY boundary) with speculative loss carry-forward
            if fy_profit > 0:
                taxable = max(0.0, fy_profit - carry_fwd_loss)
                carry_fwd_loss = max(0.0, carry_fwd_loss - fy_profit)
                tax_cut = round(taxable * tax_rate, 2)
                if tax_cut > 0:
                    eq = max(1000.0, eq - tax_cut)
                    total_tax += tax_cut
                    if monthly_rows:
                        monthly_rows[-1]["tax"] = tax_cut
                        monthly_rows[-1]["cum_s"] = round(eq, 2)
            else:
                carry_fwd_loss += abs(fy_profit)
            cur_fy = fy_now
            fy_profit = 0.0

        yr = ym[:4]
        if yr not in yr_start_eq:
            yr_start_eq[yr] = eq
        mo_start_eq = eq
        mo_halted = False
        mo_t = mo_w = 0
        mo_r = mo_g = mo_f = mo_n = 0.0

        for c in by_month_cands.get(ym, []):
            if mo_halted:
                continue
            in_k = f"{c['date']} {c['in_time']}"
            out_k = f"{c['date']} {c['out_time']}"
            active = [(ok, sm) for (ok, sm) in active if ok > in_k]
            if any(sm == c["symbol"] for _, sm in active) or len(active) >= 1:
                continue
            active.append((out_k, c["symbol"]))

            is_long = c["side"] == "LONG"
            risk_ps = abs(c["entry"] - c["sl"])
            if risk_ps <= 0 or c["entry"] <= 0:
                continue
            max_q = int((eq * 4.5) // c["entry"])
            qty = max_q if sizing == "full" else min(max_q, int((eq * risk_pct) // risk_ps))
            if qty <= 0:
                continue
            pnl_ps = (c["exit_px"] - c["entry"]) if is_long else (c["entry"] - c["exit_px"])
            gross = round(pnl_ps * qty, 2)
            fric = round(
                calculate_zerodha_friction(c["entry"], qty, "BUY" if is_long else "SELL")
                + calculate_zerodha_friction(c["exit_px"], qty, "SELL" if is_long else "BUY"),
                2,
            )
            net = round(gross - fric, 2)
            eq = max(1000.0, eq + net)
            mo_t += 1
            total_taken += 1
            if net > 0:
                mo_w += 1
                total_wins += 1
                gross_wins += net
            elif net < 0:
                gross_losses += abs(net)
            mo_r += float(c["r_val"])
            mo_g += gross
            mo_f += fric
            mo_n += net
            total_fric += fric
            fy_profit += net

            if eq > peak_eq:
                peak_eq = eq
            dd_rs = peak_eq - eq
            dd_p = dd_rs / peak_eq * 100.0 if peak_eq > 0 else 0.0
            if dd_p > max_dd_pct:
                max_dd_pct = dd_p
            if dd_rs > max_dd_rs:
                max_dd_rs = dd_rs

            if mo_cb_pct > 0 and mo_start_eq > 0:
                if (eq - mo_start_eq) / mo_start_eq * 100.0 <= -mo_cb_pct:
                    mo_halted = True

        # Apply passive Nifty hedge return on month-start equity at month end
        nr = nifty_m[ym]
        if hedge_nifty > 0:
            h_pnl = round(mo_start_eq * hedge_nifty * nr, 2)
            eq = max(1000.0, eq + h_pnl)
            mo_n += h_pnl
            mo_g += h_pnl
            fy_profit += h_pnl
            if eq > peak_eq:
                peak_eq = eq
            dd_rs = peak_eq - eq
            dd_p = dd_rs / peak_eq * 100.0 if peak_eq > 0 else 0.0
            if dd_p > max_dd_pct:
                max_dd_pct = dd_p
            if dd_rs > max_dd_rs:
                max_dd_rs = dd_rs

        cum_nifty *= (1.0 + nr)
        yr_nifty_comp[yr] *= (1.0 + nr)
        yr_end_eq[yr] = eq

        s_ret = (eq / mo_start_eq - 1.0) if mo_start_eq > 0 else 0.0
        strat_m_rets.append(s_ret)
        bench_m_rets.append(nr)
        cur_dd_pct = round((peak_eq - eq) / peak_eq * 100.0, 2) if peak_eq > 0 else 0.0

        monthly_rows.append({
            "ym": ym,
            "t": mo_t,
            "w": mo_w,
            "wr": round(mo_w / max(1, mo_t) * 100.0, 1),
            "r": round(mo_r, 2),
            "g": round(mo_g, 2),
            "f": round(mo_f, 2),
            "n": round(mo_n, 2),
            "tax": 0.0,
            "s_ret": round(s_ret * 100.0, 2),
            "n_ret": round(nr * 100.0, 2),
            "alpha": round((s_ret - nr) * 100.0, 2),
            "cum_s": round(eq, 2),
            "cum_n": round(cum_nifty, 2),
            "dd_pct": cur_dd_pct,
        })

    yearly_rows = []
    for y in all_years:
        s_yr_pct = round((yr_end_eq[y] / yr_start_eq[y] - 1.0) * 100.0, 1)
        n_yr_pct = round((yr_nifty_comp[y] - 1.0) * 100.0, 1)
        yearly_rows.append({
            "yr": y,
            "s_pct": s_yr_pct,
            "n_pct": n_yr_pct,
            "net": round(yr_end_eq[y] - yr_start_eq[y], 2),
        })

    # True 3-Year Rolling CAGR across calendar 3Y windows
    roll_3y = []
    for i in range(len(all_years) - 2):
        y0, y2 = all_years[i], all_years[i + 2]
        s3 = round(((yr_end_eq[y2] / yr_start_eq[y0]) ** (1.0 / 3.0) - 1.0) * 100.0, 1)
        n3 = round((math.prod(1.0 + yr_nifty_comp[all_years[j]] - 1.0 for j in range(i, i + 3)) ** (1.0 / 3.0) - 1.0) * 100.0, 1)
        roll_3y.append({"lbl": f"{y0}-{y2}", "s_pct": s3, "n_pct": n3})

    cagr = ((eq / BASE_CAPITAL) ** (12.0 / len(all_months)) - 1.0) * 100.0
    mean_m = sum(strat_m_rets) / len(strat_m_rets)
    rf_m = RISK_FREE_ANNUAL / 12.0
    std_m = math.sqrt(sum((r - mean_m) ** 2 for r in strat_m_rets) / max(1, len(strat_m_rets) - 1))
    sharpe = ((mean_m - rf_m) / std_m * math.sqrt(12.0)) if std_m > 0 else 0.0
    down_dev = math.sqrt(sum(min(0.0, r - rf_m) ** 2 for r in strat_m_rets) / len(strat_m_rets))
    sortino = ((mean_m - rf_m) / down_dev * math.sqrt(12.0)) if down_dev > 0 else 0.0

    up_s = [s for s, b in zip(strat_m_rets, bench_m_rets) if b > 0]
    up_b = [b for b in bench_m_rets if b > 0]
    dn_s = [s for s, b in zip(strat_m_rets, bench_m_rets) if b < 0]
    dn_b = [b for b in bench_m_rets if b < 0]
    up_cap = (sum(up_s) / sum(up_b) * 100.0) if sum(up_b) != 0 else 0.0
    dn_cap = (sum(dn_s) / sum(dn_b) * 100.0) if sum(dn_b) != 0 else 0.0

    mean_b = sum(bench_m_rets) / len(bench_m_rets)
    var_b = sum((b - mean_b) ** 2 for b in bench_m_rets)
    cov_sb = sum((s - mean_m) * (b - mean_b) for s, b in zip(strat_m_rets, bench_m_rets))
    beta = (cov_sb / var_b) if var_b > 0 else 0.0
    alpha_ann = ((mean_m - rf_m) - beta * (mean_b - rf_m)) * 12.0 * 100.0

    pos_yrs = sum(1 for y in yearly_rows if y["s_pct"] > 0)
    worst_yr = min(y["s_pct"] for y in yearly_rows)
    pf = gross_wins / gross_losses if gross_losses > 0 else 99.0

    metrics = {
        "final_equity": round(eq, 2),
        "total_net": round(eq - BASE_CAPITAL, 2),
        "cagr_pct": round(cagr, 1),
        "roll_3y_avg_pct": round(sum(r["s_pct"] for r in roll_3y) / len(roll_3y), 1),
        "roll_3y_min_pct": round(min(r["s_pct"] for r in roll_3y), 1),
        "max_dd_pct": round(max_dd_pct, 1),
        "max_dd_rs": round(max_dd_rs, 2),
        "worst_yr_pct": round(worst_yr, 1),
        "sharpe": round(sharpe, 2),
        "sortino": round(sortino, 2),
        "profit_factor": round(pf, 2),
        "up_capture_pct": round(up_cap, 1),
        "dn_capture_pct": round(dn_cap, 1),
        "alpha_ann_pct": round(alpha_ann, 1),
        "beta": round(beta, 3),
        "pos_years": f"{pos_yrs}/{len(all_years)}",
        "taken": total_taken,
        "win_pct": round(total_wins / max(1, total_taken) * 100.0, 1),
        "total_fric": round(total_fric, 2),
        "total_tax": round(total_tax, 2),
    }
    verdict = (
        f"Post-Tax (31.2% FY) Compounded: Rs.{eq:,.0f} ({cagr:.1f}% CAGR) | Max DD {max_dd_pct:.1f}% | "
        f"Worst Year {worst_yr:+.1f}% | 3Y Roll Min {metrics['roll_3y_min_pct']:+.1f}% | "
        f"Friction Paid: Rs.{total_fric:,.0f} | Tax Paid: Rs.{total_tax:,.0f}"
    )
    return {"verdict": verdict, "metrics": metrics, "monthly": monthly_rows, "yearly": yearly_rows, "roll_3y": roll_3y}


HTML_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>BOF 30m True 100% Compounding Factsheet (2016–2026)</title>
<style>
  :root { --bg:#f8fafc; --card:#ffffff; --border:#e2e8f0; --text:#0f172a; --muted:#475569; --blue:#1d4ed8; --slate:#64748b; --green:#15803d; --red:#b91c1c; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:Segoe UI,system-ui,sans-serif; background:var(--bg); color:var(--text); padding:20px; }
  .wrap { max-width:1320px; margin:0 auto; }
  .hdr { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; background:#0f172a; color:#fff; padding:18px 22px; border-radius:12px; margin-bottom:16px; }
  .hdr h1 { margin:0; font-size:20px; }
  .hdr select { background:#1e293b; color:#fff; border:1px solid #334155; border-radius:8px; padding:8px 12px; font-size:13px; max-width:600px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:16px; margin-bottom:16px; box-shadow:0 1px 2px rgba(15,23,42,.04); }
  .card h3 { margin:0 0 10px; font-size:15px; border-bottom:1px solid var(--border); padding-bottom:6px; }
  .kpis { display:grid; grid-template-columns:repeat(auto-fit, minmax(155px, 1fr)); gap:10px; margin-bottom:14px; }
  .kpi { background:#f1f5f9; border:1px solid var(--border); border-radius:8px; padding:10px 12px; }
  .kpi .lbl { font-size:11px; color:var(--muted); text-transform:uppercase; }
  .kpi .val { font-size:16px; font-weight:700; margin-top:3px; }
  .pos { color:var(--green); } .neg { color:var(--red); }
  .rules-grid { display:grid; grid-template-columns:repeat(auto-fit, minmax(250px, 1fr)); gap:8px; font-size:12px; }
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
      <h1>BOF 30m True 100% Continuous Compounding Factsheet (2016–2026)</h1>
      <div style="font-size:12px;color:#94a3b8;margin-top:4px;">100% Reinvested Post-Friction &amp; Post-Tax (31.2% = 30% Slab + 4% Cess per Indian FY Apr–Mar) &middot; Benchmark: Nifty 50 (11.5% CAGR)</div>
    </div>
    <div><select id="candSel" onchange="renderAll()"></select></div>
  </div>

  <div class="card">
    <h3 id="stratTitle">Strategy Details</h3>
    <div id="verdictBadge" style="font-size:13px;font-weight:700;color:#1d4ed8;margin-bottom:10px;"></div>
    <div class="rules-grid" id="rulesGrid"></div>
  </div>

  <div class="kpis" id="kpiGrid"></div>

  <div class="charts-2">
    <div class="card"><h3>Growth of Rs.1,00,000 (Log/Linear Equity): Strategy vs Nifty 50</h3><div id="chGrowth"></div></div>
    <div class="card"><h3>Underwater / True Peak-to-Trough Drawdown (%)</h3><div id="chDD"></div></div>
    <div class="card"><h3>3-Year Rolling CAGR (%) vs Nifty 50</h3><div id="chRoll3Y"></div></div>
    <div class="card"><h3>Calendar-Year Compounded Returns (%) vs Nifty 50</h3><div id="chYearly"></div></div>
  </div>

  <div class="card">
    <h3>Monthly Compounded Return Heatmap (%)</h3>
    <div style="overflow-x:auto;"><table id="hmTable"></table></div>
  </div>

  <div class="card">
    <h3>Month-by-Month Compounded Performance Ledger (2016-01 – 2026-11)</h3>
    <div class="scroll-tbl">
      <table>
        <thead><tr><th class="tal">Month</th><th>Trades</th><th>Wins</th><th>Win%</th><th>Sum R</th><th>Gross (Rs)</th><th>Friction (Rs)</th><th>Net PnL (Rs)</th><th>FY Tax (Rs)</th><th>Strat %</th><th>Nifty %</th><th>Alpha %</th><th>Equity (Rs)</th><th>DD %</th></tr></thead>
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

function fmtRs(v) {
  if (Math.abs(v) >= 1e7) return (v / 1e7).toFixed(2) + ' Cr';
  if (Math.abs(v) >= 1e5) return (v / 1e5).toFixed(1) + ' L';
  return v.toFixed(0);
}

function svgLine(pts1, pts2, labels, yFmt, color1, color2, lbl1, lbl2, zeroLine=false) {
  const W = 580, H = 220, P = 48;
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
  const W = 580, H = 220, P = 44;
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
    <div class="kpi"><div class="lbl">Final Equity (Rs.1L Start)</div><div class="val pos">Rs.${m.final_equity.toLocaleString('en-IN')}</div></div>
    <div class="kpi"><div class="lbl">True CAGR (10.9 Yrs)</div><div class="val pos">${m.cagr_pct}%</div></div>
    <div class="kpi"><div class="lbl">3Y Roll CAGR Avg / Min</div><div class="val ${m.roll_3y_min_pct>=0?'pos':'neg'}">${m.roll_3y_avg_pct}% / ${m.roll_3y_min_pct}%</div></div>
    <div class="kpi"><div class="lbl">True Max Drawdown</div><div class="val neg">${m.max_dd_pct}% (WorstYr ${m.worst_yr_pct}%)</div></div>
    <div class="kpi"><div class="lbl">Sharpe / Sortino</div><div class="val">${m.sharpe} / ${m.sortino}</div></div>
    <div class="kpi"><div class="lbl">Up / Down Capture</div><div class="val">${m.up_capture_pct}% / ${m.dn_capture_pct}%</div></div>
    <div class="kpi"><div class="lbl">Alpha / Beta (Nifty)</div><div class="val pos">${m.alpha_ann_pct}% / ${m.beta}</div></div>
    <div class="kpi"><div class="lbl">Positive Years / PF</div><div class="val">${m.pos_years} / ${m.profit_factor}</div></div>`;

  const lbls = d.monthly.map(x => x.ym);
  document.getElementById('chGrowth').innerHTML = svgLine(d.monthly.map(x => x.cum_s), d.monthly.map(x => x.cum_n), lbls, fmtRs, '#1d4ed8', '#64748b', 'Strategy (Rs)', 'Nifty 50 (Rs)');
  document.getElementById('chDD').innerHTML = svgLine(d.monthly.map(x => -x.dd_pct), null, lbls, v => v.toFixed(0)+'%', '#dc2626', null, 'Drawdown %', null, true);
  document.getElementById('chRoll3Y').innerHTML = svgBars(d.roll_3y, 'Strategy 3Y CAGR %', 'Nifty 50 3Y CAGR %');
  document.getElementById('chYearly').innerHTML = svgBars(d.yearly, 'Strategy Yearly %', 'Nifty 50 Yearly %');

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
      const bg = v > 0 ? `rgba(22,163,74,${Math.min(0.65, 0.1 + v/40)})` : (v < 0 ? `rgba(220,38,38,${Math.min(0.65, 0.1 + Math.abs(v)/30)})` : '#f8fafc');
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
      <td class="neg">${r.tax > 0 ? '-'+r.tax.toLocaleString('en-IN') : '-'}</td>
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
    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    payload = []
    for f in FINALISTS:
        res = eng.recalculate(f["params"])
        sim = _simulate_continuous(
            res["trades"], nifty_m,
            sizing=f["sizing"], risk_pct=f["risk_pct"],
            mo_cb_pct=f["mo_cb_pct"], hedge_nifty=f["hedge_nifty"],
        )
        print(f"  [{f['id']}] {sim['verdict']}", flush=True)
        payload.append({"id": f["id"], "title": f["title"], "rules": f["rules"], **sim})
    OUT_HTML.write_text(HTML_TEMPLATE.replace("__DATA_JSON__", json.dumps(payload)), encoding="utf-8")
    print(f"Saved Continuous-Compounding Mutual-Fund Factsheet -> {OUT_HTML} ({OUT_HTML.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
