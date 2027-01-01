"""Systematic Improvement Sweep for [V3] (Concurrency 2 | 0.50% Risk/Trade | 50% Next50 Hedge).

Tests causal risk-control, weekly/monthly circuit-breakers, DD-throttling,
speed filter, and All-Weather hedge upgrades on [V3] using the realistic
one-way Cash->ETF model (no ETF selling, <20k topup, 31.2% FY tax).
"""

from __future__ import annotations

import csv
import math
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live_engine.indicators import calculate_zerodha_friction
from live_engine.ledger_server import MicroCacheEngine
from strategy_analysis.build_better_hedges_factsheet import _load_gold_monthly
from strategy_analysis.build_hedge_variants_factsheet import BASE_PARAMS, _load_next50_monthly
from strategy_analysis.build_mf_factsheet import _fy_label
from strategy_analysis.institutional_evaluator import BASE_CAPITAL, M1_PATH, SIG_PATH

OUT_CSV = ROOT / "strategy_analysis" / "v3_c2_improvement_scorecard.csv"
ETF_BUY_COST_PCT = 0.0012
PLEDGE_FEE_RS = 35.40


def _run_v3_variant(
    candidates: list[dict],
    hedge_m: dict[str, float],
    max_concurrent: int = 2,
    risk_pct: float = 0.005,
    mo_cb_pct: float = 5.0,
    wk_cb_pct: float = 0.0,
    dd_throttle_pct: float = 0.0,
    dd_throttle_cc: int = 1,
    dd_throttle_risk: float = 0.0035,
    min_speed: float = 0.0,
    tax_rate: float = 0.312,
) -> dict:
    all_months = sorted(hedge_m.keys())
    all_years = sorted({m[:4] for m in all_months})
    by_month_cands: dict[str, list[dict]] = defaultdict(list)
    for c in candidates:
        if min_speed > 0 and float(c.get("speed", 0.0)) < min_speed:
            continue
        by_month_cands[c["date"][:7]].append(c)

    cash_eq = BASE_CAPITAL * 0.5
    hedge_eq = BASE_CAPITAL * 0.5
    peak_eq = cash_eq + hedge_eq
    max_dd_pct = 0.0
    total_outside = 0.0
    active: list[tuple[str, str]] = []

    cur_fy = _fy_label(all_months[0])
    fy_bof_profit = 0.0
    carry_fwd_loss = 0.0

    yr_start_eq: dict[str, float] = {}
    yr_end_eq: dict[str, float] = {}
    strat_m_rets: list[float] = []
    bench_m_rets: list[float] = []
    max_uw_months = 0
    cur_uw_months = 0

    import datetime as dt

    for ym in all_months:
        fy_now = _fy_label(ym)
        if fy_now != cur_fy:
            if fy_bof_profit > 0:
                taxable = max(0.0, fy_bof_profit - carry_fwd_loss)
                carry_fwd_loss = max(0.0, carry_fwd_loss - fy_bof_profit)
                tax_cut = round(taxable * tax_rate, 2)
                if tax_cut > 0:
                    cash_eq = max(500.0, cash_eq - tax_cut)
            else:
                carry_fwd_loss += abs(fy_profit if False else fy_bof_profit)
            cur_fy = fy_now
            fy_bof_profit = 0.0

        yr = ym[:4]
        if yr not in yr_start_eq:
            yr_start_eq[yr] = cash_eq + hedge_eq
        mo_start_eq = cash_eq + hedge_eq
        mo_halted = False
        cur_wk = None
        wk_start_eq = mo_start_eq
        wk_halted = False
        mo_outside = 0.0

        for c in by_month_cands.get(ym, []):
            if mo_halted:
                continue
            wk_id = dt.date.fromisoformat(c["date"]).isocalendar()[:2]
            if wk_id != cur_wk:
                cur_wk = wk_id
                wk_start_eq = cash_eq + hedge_eq
                wk_halted = False
            if wk_halted:
                continue

            total_eq = cash_eq + hedge_eq
            cur_dd = (peak_eq - total_eq) / peak_eq * 100.0 if peak_eq > 0 else 0.0
            eff_cc = dd_throttle_cc if (dd_throttle_pct > 0 and cur_dd >= dd_throttle_pct) else max_concurrent
            eff_risk = dd_throttle_risk if (dd_throttle_pct > 0 and cur_dd >= dd_throttle_pct) else risk_pct

            in_k = f"{c['date']} {c['in_time']}"
            out_k = f"{c['date']} {c['out_time']}"
            active = [(ok, sm) for (ok, sm) in active if ok > in_k]
            if any(sm == c["symbol"] for _, sm in active) or len(active) >= eff_cc:
                continue
            active.append((out_k, c["symbol"]))

            is_long = c["side"] == "LONG"
            risk_ps = abs(c["entry"] - c["sl"])
            if risk_ps <= 0 or c["entry"] <= 0:
                continue
            eff_cap = cash_eq + 0.90 * hedge_eq
            max_q = int((eff_cap * 4.5 / eff_cc) // c["entry"])
            qty = min(max_q, int((total_eq * eff_risk) // risk_ps))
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
            cash_eq = max(500.0, cash_eq + net)
            fy_bof_profit += net
            total_eq = cash_eq + hedge_eq

            if total_eq > peak_eq:
                peak_eq = total_eq
            dd_p = (peak_eq - total_eq) / peak_eq * 100.0 if peak_eq > 0 else 0.0
            if dd_p > max_dd_pct:
                max_dd_pct = dd_p

            if mo_cb_pct > 0 and (total_eq - mo_start_eq) / mo_start_eq * 100.0 <= -mo_cb_pct:
                mo_halted = True
            if wk_cb_pct > 0 and (total_eq - wk_start_eq) / wk_start_eq * 100.0 <= -wk_cb_pct:
                wk_halted = True

        br = hedge_m[ym]
        hedge_eq = max(0.0, hedge_eq + round(hedge_eq * br, 2))
        total_eq = cash_eq + hedge_eq

        if total_eq > 0 and (cash_eq / total_eq - hedge_eq / total_eq) > 0.10:
            move_amt = round((cash_eq - hedge_eq) / 2.0, 2)
            fee = round(move_amt * ETF_BUY_COST_PCT + PLEDGE_FEE_RS, 2)
            if move_amt > fee:
                cash_eq -= move_amt
                hedge_eq += (move_amt - fee)
                total_eq = cash_eq + hedge_eq

        shortfall = round(hedge_eq - cash_eq, 2)
        if 0 < shortfall < 20000.0:
            cash_eq += shortfall
            mo_outside = shortfall
            total_outside += shortfall
            total_eq = cash_eq + hedge_eq

        if total_eq >= peak_eq:
            peak_eq = total_eq
            cur_uw_months = 0
        else:
            cur_uw_months += 1
            if cur_uw_months > max_uw_months:
                max_uw_months = cur_uw_months
            dd_p = (peak_eq - total_eq) / peak_eq * 100.0
            if dd_p > max_dd_pct:
                max_dd_pct = dd_p

        yr_end_eq[yr] = total_eq
        organic_end = total_eq - mo_outside
        strat_m_rets.append((organic_end / mo_start_eq - 1.0) if mo_start_eq > 0 else 0.0)
        bench_m_rets.append(br)

    yearly_rets = [round((yr_end_eq[y] / yr_start_eq[y] - 1.0) * 100.0, 1) for y in all_years]
    roll_3y = [
        round(((yr_end_eq[all_years[i + 2]] / yr_start_eq[all_years[i]]) ** (1.0 / 3.0) - 1.0) * 100.0, 1)
        for i in range(len(all_years) - 2)
    ]
    n_m = len(all_months)
    total_inv = BASE_CAPITAL + total_outside
    cagr = ((total_eq / total_inv) ** (12.0 / n_m) - 1.0) * 100.0
    rf_m = 0.06 / 12.0
    ex = [s - rf_m for s in strat_m_rets]
    mean_ex = sum(ex) / n_m
    std_m = math.sqrt(sum((x - mean_ex) ** 2 for x in ex) / max(1, n_m - 1))
    sharpe = (mean_ex / std_m * math.sqrt(12.0)) if std_m > 0 else 0.0
    down_dev = math.sqrt(sum(min(0.0, x) ** 2 for x in ex) / n_m)
    sortino = (mean_ex / down_dev * math.sqrt(12.0)) if down_dev > 0 else 0.0
    calmar = cagr / max_dd_pct if max_dd_pct > 0 else 0.0

    return {
        "final_eq": round(total_eq, 0),
        "cagr_pct": round(cagr, 1),
        "max_dd_pct": round(max_dd_pct, 1),
        "worst_yr_pct": min(yearly_rets),
        "roll_3y_min_pct": min(roll_3y),
        "roll_3y_avg_pct": round(sum(roll_3y) / len(roll_3y), 1),
        "sharpe": round(sharpe, 2),
        "sortino": round(sortino, 2),
        "calmar": round(calmar, 2),
        "max_uw_mo": max_uw_months,
        "pos_yrs": f"{sum(1 for r in yearly_rets if r > 0)}/{len(all_years)}",
    }


def main() -> None:
    next50_m = _load_next50_monthly("2016-01", "2026-11")
    liq_m_rate = (1.0675 ** (1.0 / 12.0)) - 1.0
    next50_liq_m = {m: 0.5 * next50_m[m] + 0.5 * liq_m_rate for m in sorted(next50_m.keys())}

    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    cands_30 = eng.recalculate(BASE_PARAMS)["trades"]
    cands_25 = eng.recalculate({**BASE_PARAMS, "fixed_target_pct": 2.5})["trades"]
    cands_sl030 = eng.recalculate({**BASE_PARAMS, "sl_pct": 0.30})["trades"]
    cands_sl035 = eng.recalculate({**BASE_PARAMS, "sl_pct": 0.35})["trades"]
    cands_sl040 = eng.recalculate({**BASE_PARAMS, "sl_pct": 0.40})["trades"]

    tests = [
        ("V3_Base (SL=0.25% | Next50 | C2 | -5% CB)", cands_30, next50_m, dict(max_concurrent=2, mo_cb_pct=5.0)),
        ("SL=0.30% | Next50 | C2 | -5% CB", cands_sl030, next50_m, dict(max_concurrent=2, mo_cb_pct=5.0)),
        ("SL=0.35% | Next50 | C2 | -5% CB", cands_sl035, next50_m, dict(max_concurrent=2, mo_cb_pct=5.0)),
        ("SL=0.40% | Next50 | C2 | -5% CB", cands_sl040, next50_m, dict(max_concurrent=2, mo_cb_pct=5.0)),
        ("SL=0.30% | Next50 | C2 | Wk -2.5% + Mo -5%", cands_sl030, next50_m, dict(max_concurrent=2, mo_cb_pct=5.0, wk_cb_pct=2.5)),
        ("SL=0.35% | Next50 | C2 | Wk -2.5% + Mo -5%", cands_sl035, next50_m, dict(max_concurrent=2, mo_cb_pct=5.0, wk_cb_pct=2.5)),
        ("SL=0.40% | Next50 | C2 | Wk -2.5% + Mo -5%", cands_sl040, next50_m, dict(max_concurrent=2, mo_cb_pct=5.0, wk_cb_pct=2.5)),
        ("T1: Tighter -4% Monthly CB", cands_30, next50_m, dict(max_concurrent=2, mo_cb_pct=4.0)),
        ("T2: Tighter -3.5% Monthly CB", cands_30, next50_m, dict(max_concurrent=2, mo_cb_pct=3.5)),
        ("T3: Weekly -2.5% CB + Monthly -5% CB", cands_30, next50_m, dict(max_concurrent=2, mo_cb_pct=5.0, wk_cb_pct=2.5)),
        ("T4: DD Throttle (>15% DD -> C1 & 0.35%)", cands_30, next50_m, dict(max_concurrent=2, mo_cb_pct=5.0, dd_throttle_pct=15.0, dd_throttle_cc=1, dd_throttle_risk=0.0035)),
        ("T5: DD Throttle (>15% DD -> C1 & 0.50%)", cands_30, next50_m, dict(max_concurrent=2, mo_cb_pct=5.0, dd_throttle_pct=15.0, dd_throttle_cc=1, dd_throttle_risk=0.005)),
        ("T6: Weekly -2.5% + DD Throttle (>15% -> C1)", cands_30, next50_m, dict(max_concurrent=2, mo_cb_pct=5.0, wk_cb_pct=2.5, dd_throttle_pct=15.0, dd_throttle_cc=1, dd_throttle_risk=0.005)),
        ("T7: Speed >= 0.50x on C2", cands_30, next50_m, dict(max_concurrent=2, mo_cb_pct=5.0, min_speed=0.5)),
        ("T8: Fixed 2.5% Target on C2", cands_25, next50_m, dict(max_concurrent=2, mo_cb_pct=5.0)),
        ("T9: Next50 + -4% CB + DD>15%->C1 (0.50%)", cands_30, next50_m, dict(max_concurrent=2, mo_cb_pct=4.0, dd_throttle_pct=15.0, dd_throttle_cc=1, dd_throttle_risk=0.005)),
        ("T10: Next50 + Weekly -2.5% + -4% Monthly CB", cands_30, next50_m, dict(max_concurrent=2, mo_cb_pct=4.0, wk_cb_pct=2.5)),
        ("T11: 25% Next50 + 25% Liquid(6.75%) | C2 | -5% CB", cands_30, next50_liq_m, dict(max_concurrent=2, mo_cb_pct=5.0)),
        ("T12: 25% Next50 + 25% Liquid | -4% CB | DD>15%->C1", cands_30, next50_liq_m, dict(max_concurrent=2, mo_cb_pct=4.0, dd_throttle_pct=15.0, dd_throttle_cc=1, dd_throttle_risk=0.005)),
    ]

    rows = []
    for name, cands, hm, kw in tests:
        m = _run_v3_variant(cands, hm, **kw)
        rows.append({"variant": name, **m})
        print(
            f"  {name:48s} | Eq=Rs.{m['final_eq']:>10,.0f} ({m['cagr_pct']:>4.1f}%) | "
            f"DD={m['max_dd_pct']:>4.1f}% | WorstYr={m['worst_yr_pct']:>+5.1f}% | "
            f"3YMin={m['roll_3y_min_pct']:>+5.1f}% | Sh={m['sharpe']:.2f} | Cal={m['calmar']:.2f} | UW={m['max_uw_mo']}m",
            flush=True,
        )

    with OUT_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"Saved -> {OUT_CSV}")


if __name__ == "__main__":
    main()
