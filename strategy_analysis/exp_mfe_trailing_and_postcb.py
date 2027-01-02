"""Three-Part Experiment on Final Winner [C=3 | tr6 | 50% Next50 | 0.50% Risk | -5% CB]:
1. MFE (% reached in favorable SHORT direction before exit): Min, Max, Mean, Median, Mode, Percentiles.
2. Causal 1m Trailing Stop-Loss / Breakeven & Ratchet ablation.
3. Continuing trading at reduced capital (60%, 50%, 40%, 30%, 20%) after -5% Monthly DD instead of 0% halt.

Outputs:
- strategy_analysis/exp_trailing_sl_scorecard.csv
- strategy_analysis/exp_post_cb_scale_scorecard.csv
"""

from __future__ import annotations

import csv
import math
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live_engine.indicators import calculate_zerodha_friction
from live_engine.ledger_server import MicroCacheEngine, _hhmm_to_min
from strategy_analysis.build_hedge_variants_factsheet import BASE_PARAMS, _load_next50_monthly
from strategy_analysis.build_mf_factsheet import _fy_label
from strategy_analysis.build_realistic_hedge_factsheet import (
    ETF_BUY_COST_PCT,
    PLEDGE_FEE_RS,
    _simulate_realistic,
)
from strategy_analysis.institutional_evaluator import BASE_CAPITAL, M1_PATH, SIG_PATH

OUT_TRAIL_CSV = ROOT / "strategy_analysis" / "exp_trailing_sl_scorecard.csv"
OUT_CB_CSV = ROOT / "strategy_analysis" / "exp_post_cb_scale_scorecard.csv"


def _stats_summary(vals: list[float]) -> dict:
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return {"n": 0}
    bins = [round(round(v / 0.05) * 0.05, 2) for v in s]
    mode_val, mode_cnt = Counter(bins).most_common(1)[0]
    return {
        "n": n,
        "min": round(s[0], 2),
        "p25": round(s[int(0.25 * (n - 1))], 2),
        "median": round(statistics.median(s), 2),
        "mean": round(sum(s) / n, 2),
        "mode_005": mode_val,
        "mode_pct": round(mode_cnt / n * 100.0, 1),
        "p75": round(s[int(0.75 * (n - 1))], 2),
        "p90": round(s[int(0.90 * (n - 1))], 2),
        "max": round(s[-1], 2),
    }


def _reprice_short_with_trailing(
    c: dict,
    m1_bars: list[tuple[int, float, float, float, float]],
    steps: list[tuple[float, float]],
) -> dict:
    """Strictly causal 1m trailing SL replay for SHORT trades.

    `steps` is sorted ascending list of (trigger_mfe_pct, lock_profit_pct), e.g. [(0.75, 0.0)]
    meaning once a bar's favorable move hits +0.75%, SL moves to entry * (1 - 0.0/100) from NEXT bar.
    """
    if not m1_bars or not steps:
        return c
    in_m = _hhmm_to_min(c["in_time"])
    eod_m = _hhmm_to_min("15:10")
    entry = float(c["entry"])
    cur_sl = float(c["sl"])
    tgt = float(c["tgt"])
    max_fav_pct = 0.0
    exit_px = float(c["exit_px"])
    out_m = _hhmm_to_min(c["out_time"])

    for m_idx, _o, h, l, cl in m1_bars:
        if m_idx <= in_m or m_idx > eod_m:
            continue
        # Conservative SL-first on current bar using SL active before this bar
        if h >= cur_sl:
            exit_px = cur_sl
            out_m = m_idx
            break
        if l <= tgt:
            exit_px = tgt
            out_m = m_idx
            break
        fav_pct = (entry - l) / entry * 100.0
        if fav_pct > max_fav_pct:
            max_fav_pct = fav_pct
            for trig, lock in steps:
                if max_fav_pct >= trig:
                    new_sl = round(entry * (1.0 - lock / 100.0), 2)
                    if new_sl < cur_sl:
                        cur_sl = new_sl
        if m_idx == eod_m:
            exit_px = cl
            out_m = m_idx
            break

    out_hh = 9 + (15 + out_m) // 60
    out_mm = (15 + out_m) % 60
    nc = dict(c)
    nc["exit_px"] = round(exit_px, 2)
    nc["out_time"] = f"{out_hh:02d}:{out_mm:02d}"
    risk_ps = abs(entry - float(c["sl"]))
    if risk_ps > 0:
        nc["r_val"] = round((entry - exit_px) / risk_ps, 2)
    return nc


def _sim_with_post_cb_scale(
    candidates: list[dict],
    bench_m: dict[str, float],
    max_concurrent: int = 3,
    risk_pct: float = 0.005,
    mo_cb_pct: float = 5.0,
    post_cb_scale: float = 0.0,
    tax_rate: float = 0.312,
) -> dict:
    """Realistic one-way Cash->ETF simulation allowing post_cb_scale (e.g. 0.50 = 50% capital) after -5% DD."""
    all_months = sorted(bench_m.keys())
    all_years = sorted({m[:4] for m in all_months})
    by_month_cands: dict[str, list[dict]] = defaultdict(list)
    for c in candidates:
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
    cb_months = 0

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
                carry_fwd_loss += abs(fy_bof_profit)
            cur_fy = fy_now
            fy_bof_profit = 0.0

        yr = ym[:4]
        if yr not in yr_start_eq:
            yr_start_eq[yr] = cash_eq + hedge_eq
        mo_start_eq = cash_eq + hedge_eq
        cb_triggered = False
        mo_outside = 0.0

        for c in by_month_cands.get(ym, []):
            if cb_triggered and post_cb_scale <= 0.0:
                continue
            scale = post_cb_scale if cb_triggered else 1.0
            in_k = f"{c['date']} {c['in_time']}"
            out_k = f"{c['date']} {c['out_time']}"
            active = [(ok, sm) for (ok, sm) in active if ok > in_k]
            if any(sm == c["symbol"] for _, sm in active) or len(active) >= max_concurrent:
                continue
            active.append((out_k, c["symbol"]))

            total_eq = cash_eq + hedge_eq
            risk_ps = abs(c["entry"] - c["sl"])
            if risk_ps <= 0 or c["entry"] <= 0:
                continue
            eff_cap = (cash_eq + 0.90 * hedge_eq) * scale
            max_q = int((eff_cap * 4.5 / max_concurrent) // c["entry"])
            qty = min(max_q, int((total_eq * scale * risk_pct) // risk_ps))
            if qty <= 0:
                continue
            pnl_ps = c["entry"] - c["exit_px"]
            gross = round(pnl_ps * qty, 2)
            fric = round(
                calculate_zerodha_friction(c["entry"], qty, "SELL")
                + calculate_zerodha_friction(c["exit_px"], qty, "BUY"),
                2,
            )
            net = round(gross - fric, 2)
            cash_eq = max(500.0, cash_eq + net)
            fy_bof_profit += net
            total_eq = cash_eq + hedge_eq
            if total_eq > peak_eq:
                peak_eq = total_eq
            dd_p = (peak_eq - total_eq) / peak_eq * 100.0
            if dd_p > max_dd_pct:
                max_dd_pct = dd_p

            if not cb_triggered and (total_eq - mo_start_eq) / mo_start_eq * 100.0 <= -mo_cb_pct:
                cb_triggered = True
                cb_months += 1

        br = bench_m[ym]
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
        if total_eq > peak_eq:
            peak_eq = total_eq
        dd_p = (peak_eq - total_eq) / peak_eq * 100.0
        if dd_p > max_dd_pct:
            max_dd_pct = dd_p
        yr_end_eq[yr] = total_eq
        strat_m_rets.append(((total_eq - mo_outside) / mo_start_eq - 1.0) if mo_start_eq > 0 else 0.0)

    yearly_rets = [round((yr_end_eq[y] / yr_start_eq[y] - 1.0) * 100.0, 1) for y in all_years]
    roll_3y = [
        round(((yr_end_eq[all_years[i + 2]] / yr_start_eq[all_years[i]]) ** (1.0 / 3.0) - 1.0) * 100.0, 1)
        for i in range(len(all_years) - 2)
    ]
    n_m = len(all_months)
    cagr = ((total_eq / (BASE_CAPITAL + total_outside)) ** (12.0 / n_m) - 1.0) * 100.0
    rf_m = 0.06 / 12.0
    ex = [s - rf_m for s in strat_m_rets]
    mean_ex = sum(ex) / n_m
    std_m = math.sqrt(sum((x - mean_ex) ** 2 for x in ex) / max(1, n_m - 1))
    sharpe = (mean_ex / std_m * math.sqrt(12.0)) if std_m > 0 else 0.0
    calmar = cagr / max_dd_pct if max_dd_pct > 0 else 0.0
    return {
        "final_eq": round(total_eq, 0),
        "cagr_pct": round(cagr, 1),
        "max_dd_pct": round(max_dd_pct, 1),
        "worst_yr_pct": min(yearly_rets),
        "roll_3y_min_pct": min(roll_3y),
        "sharpe": round(sharpe, 2),
        "calmar": round(calmar, 2),
        "cb_months": cb_months,
    }


def main() -> None:
    next50_m = _load_next50_monthly("2016-01", "2026-11")
    sig_tbl = pq.read_table(
        SIG_PATH, columns=["symbol", "date", "bo_time", "fail_time", "side", "tr6"]
    ).to_pandas()
    sig_tbl = sig_tbl[sig_tbl["side"] == "SHORT"]
    tr6_map = {
        (str(r.symbol), str(r.date), str(r.bo_time), str(r.fail_time)): str(r.tr6)
        for r in sig_tbl.itertuples(index=False)
    }

    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    all_cands = eng.recalculate({**BASE_PARAMS, "variant": "all"})["trades"]
    cands_tr6 = [
        c for c in all_cands
        if tr6_map.get((c["symbol"], c["date"], c["bo_time"], c["fail_time"]), "OTHER") in ("DN", "OTHER")
    ]

    # --- EXP 1: MFE Distribution on taken trades of Winner [C=3 | tr6] ---
    active: list[tuple[str, str]] = []
    mfe_all, mfe_loss, mfe_sl, mfe_win = [], [], [], []
    for c in cands_tr6:
        in_k = f"{c['date']} {c['in_time']}"
        out_k = f"{c['date']} {c['out_time']}"
        active = [(ok, sm) for (ok, sm) in active if ok > in_k]
        if any(sm == c["symbol"] for _, sm in active) or len(active) >= 3:
            continue
        active.append((out_k, c["symbol"]))

        bars = eng.m1_by_key.get((c["symbol"], c["date"]), [])
        in_m = _hhmm_to_min(c["in_time"])
        out_m = _hhmm_to_min(c["out_time"])
        entry = float(c["entry"])
        min_l = entry
        for m_idx, _o, _h, l, _cl in bars:
            if in_m < m_idx <= out_m and l < min_l:
                min_l = l
        mfe = max(0.0, (entry - min_l) / entry * 100.0)
        mfe_all.append(mfe)
        if float(c["r_val"]) > 0:
            mfe_win.append(mfe)
        else:
            mfe_loss.append(mfe)
            if c["outcome"] == "SL":
                mfe_sl.append(mfe)

    print("\n=== EXP 1: MFE (% Reached in Favorable SHORT Direction Before Exit) ===")
    for lbl, arr in [("ALL TAKEN", mfe_all), ("LOSING TRADES", mfe_loss), ("SL-HIT ONLY", mfe_sl), ("WINNING TRADES", mfe_win)]:
        st = _stats_summary(arr)
        print(
            f"  {lbl:15s} (N={st['n']:5d}): Min={st['min']:.2f}% | P25={st['p25']:.2f}% | "
            f"Median={st['median']:.2f}% | Mean={st['mean']:.2f}% | Mode={st['mode_005']:.2f}% ({st['mode_pct']}%) | "
            f"P75={st['p75']:.2f}% | P90={st['p90']:.2f}% | Max={st['max']:.2f}%",
            flush=True,
        )

    # --- EXP 2: Causal 1m Trailing Stop-Loss Ablation ---
    print("\n=== EXP 2: Causal 1m Trailing Stop-Loss Ablation (on Winner C=3 | tr6) ===")
    trail_configs = [
        ("Base (No Trailing SL)", []),
        ("BE @ +0.40%", [(0.40, 0.0)]),
        ("BE @ +0.50%", [(0.50, 0.0)]),
        ("BE @ +0.75%", [(0.75, 0.0)]),
        ("BE @ +1.00%", [(1.00, 0.0)]),
        ("BE @ +1.25%", [(1.25, 0.0)]),
        ("BE @ +1.50%", [(1.50, 0.0)]),
        ("Ratchet A (+0.75->BE, +1.5->+0.5, +2.25->+1.25)", [(0.75, 0.0), (1.50, 0.50), (2.25, 1.25)]),
        ("Ratchet B (+1.0->+0.25, +1.5->+0.75, +2.0->+1.25)", [(1.00, 0.25), (1.50, 0.75), (2.00, 1.25)]),
    ]
    trail_rows = []
    for name, steps in trail_configs:
        if not steps:
            repriced = cands_tr6
        else:
            repriced = [
                _reprice_short_with_trailing(c, eng.m1_by_key.get((c["symbol"], c["date"]), []), steps)
                for c in cands_tr6
            ]
        sim = _simulate_realistic(repriced, bench_m=next50_m, max_concurrent=3, risk_pct=0.005, mo_cb_pct=5.0)
        m = sim["metrics"]
        row = {
            "rule": name,
            "final_eq": round(m["final_equity"], 0),
            "cagr_pct": m["cagr_pct"],
            "max_dd_pct": m["max_dd_pct"],
            "worst_yr_pct": m["worst_yr_pct"],
            "roll_3y_min_pct": m["roll_3y_min_pct"],
            "sharpe": m["sharpe"],
        }
        trail_rows.append(row)
        print(
            f"  {name:48s} | Eq=Rs.{row['final_eq']:>11,.0f} ({row['cagr_pct']:>4.1f}%) | "
            f"DD={row['max_dd_pct']:>4.1f}% | WorstYr={row['worst_yr_pct']:>+5.1f}% | "
            f"3YMin={row['roll_3y_min_pct']:>+5.1f}% | Sh={row['sharpe']:.2f}",
            flush=True,
        )
    with OUT_TRAIL_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(trail_rows[0].keys()))
        w.writeheader()
        w.writerows(trail_rows)

    # --- EXP 3: Continue Trading with Reduced Capital After -5% Monthly DD ---
    print("\n=== EXP 3: Reduced Capital After -5% Monthly DD (Instead of 0% Halt) ===")
    cb_rows = []
    for scale in (0.0, 0.60, 0.50, 0.40, 0.30, 0.20, 1.00):
        lbl = "Base (0% = Full Halt)" if scale == 0.0 else ("No CB (100%)" if scale == 1.0 else f"Continue @ {int(scale*100)}% Cap")
        m = _sim_with_post_cb_scale(cands_tr6, next50_m, post_cb_scale=scale)
        cb_rows.append({"mode": lbl, "post_cb_scale": scale, **m})
        print(
            f"  {lbl:25s} | Eq=Rs.{m['final_eq']:>11,.0f} ({m['cagr_pct']:>4.1f}%) | "
            f"DD={m['max_dd_pct']:>4.1f}% | WorstYr={m['worst_yr_pct']:>+5.1f}% | "
            f"3YMin={m['roll_3y_min_pct']:>+5.1f}% | Sh={m['sharpe']:.2f} | Cal={m['calmar']:.2f} | CB_Mo={m['cb_months']}",
            flush=True,
        )
    with OUT_CB_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(cb_rows[0].keys()))
        w.writeheader()
        w.writerows(cb_rows)
    print(f"Saved -> {OUT_TRAIL_CSV} & {OUT_CB_CSV}")


if __name__ == "__main__":
    main()
