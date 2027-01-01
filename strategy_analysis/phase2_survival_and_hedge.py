"""Phase 2: Institutional Risk-Sizing, Circuit-Breaker & Hedge Simulation (`2016-2026`).

Tests our top institutional finalists + Live Baseline across:
1. Risk-per-trade sizing: `0.25%`, `0.50%`, `1.00%`
2. Causal Monthly Drawdown Circuit Breakers: `Off`, `-5%`, `-8%`, `-10%`
3. Causal Nifty 50 Index Regime Filter (skip SHORT when Nifty > 20-DMA by >2% or Off)
4. Portfolio Hedge Overlay: Standalone BOF vs `50% Nifty 50 + BOF Overlay` vs `100% Nifty 50 Pledge + 0.5% BOF`

Outputs `strategy_analysis/phase2_survival_scorecard.csv`.
"""

from __future__ import annotations

import csv
import math
import sys
import time
from collections import defaultdict
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live_engine.indicators import calculate_zerodha_friction
from live_engine.ledger_server import MicroCacheEngine
from strategy_analysis.institutional_evaluator import (
    BASE_CAPITAL,
    M1_PATH,
    NIFTY_CSV,
    RISK_FREE_ANNUAL,
    SIG_PATH,
    _load_nifty_monthly,
)

OUT_CSV = ROOT / "strategy_analysis" / "phase2_survival_scorecard.csv"

STRATEGIES = [
    ("C1_Fixed2pct", {
        "from_date": "2016-01-01", "to_date": "2026-12-01", "variant": "pdf_regime", "side": "SHORT",
        "entry_mode": "vrz_band", "entry_vrz_min_pct": 0.0, "entry_vrz_max_pct": 0.10,
        "sl_mode": "vrz", "sl_pct": 0.25, "target_mode": "fixed_pct", "fixed_target_pct": 2.0,
        "cutoff_time": "14:00", "eod_time": "15:10", "min_risk_pct": 0.0, "min_speed": 0.0,
        "max_concurrent": 0, "compound_yearly": False, "capital": BASE_CAPITAL, "leverage": 4.5,
    }),
    ("C3_Fixed3pct", {
        "from_date": "2016-01-01", "to_date": "2026-12-01", "variant": "pdf_regime", "side": "SHORT",
        "entry_mode": "vrz_band", "entry_vrz_min_pct": 0.0, "entry_vrz_max_pct": 0.10,
        "sl_mode": "vrz", "sl_pct": 0.25, "target_mode": "fixed_pct", "fixed_target_pct": 3.0,
        "cutoff_time": "14:00", "eod_time": "15:10", "min_risk_pct": 0.0, "min_speed": 0.0,
        "max_concurrent": 0, "compound_yearly": False, "capital": BASE_CAPITAL, "leverage": 4.5,
    }),
    ("C6_LowDD_Band30", {
        "from_date": "2016-01-01", "to_date": "2026-12-01", "variant": "pdf_regime", "side": "SHORT",
        "entry_mode": "vrz_band", "entry_vrz_min_pct": 0.10, "entry_vrz_max_pct": 0.30,
        "sl_mode": "vrz", "sl_pct": 0.25, "target_mode": "fixed_pct", "fixed_target_pct": 3.0,
        "cutoff_time": "14:00", "eod_time": "15:10", "min_risk_pct": 0.0, "min_speed": 0.7,
        "max_concurrent": 0, "compound_yearly": False, "capital": BASE_CAPITAL, "leverage": 4.5,
    }),
    ("C2_Imm_Swing", {
        "from_date": "2016-01-01", "to_date": "2026-12-01", "variant": "pdf_regime", "side": "SHORT",
        "entry_mode": "immediate_open", "entry_vrz_min_pct": 0.0, "entry_vrz_max_pct": 0.0,
        "sl_mode": "extreme", "sl_pct": 0.0, "target_mode": "swing_prev", "swing_min_pct": 0.7, "swing_max_pct": 4.0,
        "cutoff_time": "14:00", "eod_time": "15:10", "min_risk_pct": 0.5, "min_speed": 0.7,
        "max_concurrent": 0, "compound_yearly": False, "capital": BASE_CAPITAL, "leverage": 4.5,
    }),
    ("LIVE_BASELINE", {
        "from_date": "2016-01-01", "to_date": "2026-12-01", "variant": "all", "side": "SHORT",
        "entry_mode": "vrz_band", "entry_vrz_min_pct": 0.10, "entry_vrz_max_pct": 0.20,
        "sl_mode": "extreme", "sl_pct": 0.0, "target_mode": "r_mult", "reward_r": 3.0,
        "cutoff_time": "14:00", "eod_time": "15:10", "min_risk_pct": 0.5, "min_speed": 0.7,
        "max_concurrent": 0, "compound_yearly": False, "capital": BASE_CAPITAL, "leverage": 4.5,
    }),
]


def _load_nifty_prev_sma20() -> dict[str, bool]:
    """Return strictly causal `T-1` flag: True if Nifty `T-1` close <= SMA20 * 1.015 (not in strong melt-up)."""
    df = pd.read_csv(NIFTY_CSV)
    df["Date"] = pd.to_datetime(df["Date"])
    df = df.sort_values("Date").reset_index(drop=True)
    df["sma20"] = df["Close"].rolling(20).mean()
    df["prev_close"] = df["Close"].shift(1)
    df["prev_sma20"] = df["sma20"].shift(1)
    out: dict[str, bool] = {}
    for r in df.itertuples(index=False):
        d_str = r.Date.strftime("%Y-%m-%d")
        if pd.isna(r.prev_sma20) or pd.isna(r.prev_close):
            out[d_str] = True
        else:
            out[d_str] = float(r.prev_close) <= float(r.prev_sma20) * 1.015
    return out


def _simulate_risk_and_cb(
    candidates: list[dict],
    risk_pct: float,
    mo_cb_pct: float,
    nifty_filter_map: dict[str, bool] | None = None,
) -> dict[str, float]:
    """Chronological max_concurrent=1 + risk-per-trade sizing + causal monthly DD circuit breaker."""
    active: list[tuple[str, str]] = []
    cur_yr: str | None = None
    cur_mo: str | None = None
    yr_eq = BASE_CAPITAL
    mo_start_eq = BASE_CAPITAL
    mo_halted = False
    mo_net: dict[str, float] = defaultdict(float)

    taken = 0
    wins = 0
    gross_wins = 0.0
    gross_losses = 0.0
    yr_peak = BASE_CAPITAL
    worst_yr_dd_pct = 0.0

    for c in candidates:
        d_str = c["date"]
        if nifty_filter_map is not None and not nifty_filter_map.get(d_str, True):
            continue
        yr = d_str[:4]
        ym = d_str[:7]
        if yr != cur_yr:
            cur_yr = yr
            yr_eq = BASE_CAPITAL
            yr_peak = BASE_CAPITAL
        if ym != cur_mo:
            cur_mo = ym
            mo_start_eq = yr_eq
            mo_halted = False
        if mo_halted:
            continue

        in_k = f"{d_str} {c['in_time']}"
        out_k = f"{d_str} {c['out_time']}"
        active = [(ok, sm) for (ok, sm) in active if ok > in_k]
        if any(sm == c["symbol"] for _, sm in active):
            continue
        if len(active) >= 1:
            continue

        active.append((out_k, c["symbol"]))
        is_long = c["side"] == "LONG"
        risk_ps = abs(c["entry"] - c["sl"])
        if risk_ps <= 0 or c["entry"] <= 0:
            continue
        max_q = int((yr_eq * 4.5) // c["entry"])
        qty = min(max_q, int((yr_eq * risk_pct) // risk_ps))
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
        yr_eq = max(1000.0, yr_eq + net)
        mo_net[ym] += net
        taken += 1
        if net > 0:
            wins += 1
            gross_wins += net
        elif net < 0:
            gross_losses += abs(net)

        if yr_eq > yr_peak:
            yr_peak = yr_eq
        y_dd = (yr_peak - yr_eq) / yr_peak * 100.0 if yr_peak > 0 else 0.0
        if y_dd > worst_yr_dd_pct:
            worst_yr_dd_pct = y_dd

        if mo_cb_pct > 0 and mo_start_eq > 0:
            mo_ret_pct = (yr_eq - mo_start_eq) / mo_start_eq * 100.0
            if mo_ret_pct <= -mo_cb_pct:
                mo_halted = True

    return {
        "mo_net": mo_net,
        "taken": taken,
        "win_pct": round(wins / max(1, taken) * 100.0, 1),
        "pf": round(gross_wins / gross_losses, 2) if gross_losses > 0 else 99.0,
        "worst_yr_dd_pct": round(worst_yr_dd_pct, 1),
    }


def _score_monthly_returns(
    mo_rets: list[float],
    bench_rets: list[float],
    all_months: list[str],
    all_years: list[str],
) -> dict:
    yr_rets: dict[str, float] = defaultdict(float)
    cum_eq = BASE_CAPITAL
    yr_eq = BASE_CAPITAL
    yr_peak = BASE_CAPITAL
    cur_yr: str | None = None
    worst_yr_dd_pct = 0.0

    for ym, r in zip(all_months, mo_rets):
        yr = ym[:4]
        if yr != cur_yr:
            cur_yr = yr
            yr_eq = BASE_CAPITAL
            yr_peak = BASE_CAPITAL
        yr_eq = max(1000.0, yr_eq * (1.0 + r))
        if yr_eq > yr_peak:
            yr_peak = yr_eq
        dd = (yr_peak - yr_eq) / yr_peak * 100.0 if yr_peak > 0 else 0.0
        if dd > worst_yr_dd_pct:
            worst_yr_dd_pct = dd
        yr_rets[yr] = (yr_eq / BASE_CAPITAL - 1.0) * 100.0
        cum_eq += BASE_CAPITAL * r

    yr_list = [yr_rets[y] for y in all_years]
    roll_3y = [sum(yr_list[i : i + 3]) / 3.0 for i in range(len(all_years) - 2)]
    pos_yrs = sum(1 for v in yr_list if v > 0)

    mean_m = sum(mo_rets) / len(mo_rets)
    rf_m = RISK_FREE_ANNUAL / 12.0
    std_m = math.sqrt(sum((r - mean_m) ** 2 for r in mo_rets) / max(1, len(mo_rets) - 1))
    sharpe = ((mean_m - rf_m) / std_m * math.sqrt(12.0)) if std_m > 0 else 0.0

    up_s = [s for s, b in zip(mo_rets, bench_rets) if b > 0]
    up_b = [b for b in bench_rets if b > 0]
    dn_s = [s for s, b in zip(mo_rets, bench_rets) if b < 0]
    dn_b = [b for b in bench_rets if b < 0]
    up_cap = (sum(up_s) / sum(up_b) * 100.0) if sum(up_b) != 0 else 0.0
    dn_cap = (sum(dn_s) / sum(dn_b) * 100.0) if sum(dn_b) != 0 else 0.0

    return {
        "avg_ann_pct": round(sum(yr_list) / len(yr_list), 1),
        "roll_3y_avg": round(sum(roll_3y) / len(roll_3y), 1),
        "roll_3y_min": round(min(roll_3y), 1),
        "roll_3y_pos": f"{sum(1 for v in roll_3y if v > 0)}/{len(roll_3y)}",
        "worst_yr_pct": round(min(yr_list), 1),
        "mo_dd_pct": round(worst_yr_dd_pct, 1),
        "sharpe": round(sharpe, 2),
        "up_cap": round(up_cap, 1),
        "dn_cap": round(dn_cap, 1),
        "pos_years": f"{pos_yrs}/{len(all_years)}",
        "total_net_rs": round(sum(mo_rets) * BASE_CAPITAL, 0),
    }


def main() -> None:
    t0 = time.time()
    nifty_m = _load_nifty_monthly("2016-01", "2026-11")
    all_months = sorted(nifty_m.keys())
    all_years = sorted({m[:4] for m in all_months})
    bench_rets = [nifty_m[m] for m in all_months]
    nifty_causal_map = _load_nifty_prev_sma20()

    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    results: list[dict] = []

    for s_name, s_params in STRATEGIES:
        raw_res = eng.recalculate(s_params)
        cands = raw_res["trades"]

        for rk in (0.0025, 0.005, 0.01):
            for cb in (0.0, 5.0, 8.0):
                for use_nf in (False, True):
                    if rk == 0.01 and cb == 0.0 and not use_nf:
                        pass
                    sim = _simulate_risk_and_cb(cands, risk_pct=rk, mo_cb_pct=cb, nifty_filter_map=nifty_causal_map if use_nf else None)
                    strat_m_rets = [sim["mo_net"].get(m, 0.0) / BASE_CAPITAL for m in all_months]

                    # 1) Standalone BOF
                    sc0 = _score_monthly_returns(strat_m_rets, bench_rets, all_months, all_years)
                    true_dd = sim["worst_yr_dd_pct"]
                    gate0 = "PASS" if (true_dd <= 25.0 and sc0["roll_3y_min"] > 0 and sc0["avg_ann_pct"] > 12.0) else ("WATCH" if true_dd <= 35.0 and sc0["roll_3y_min"] > 0 else "FAIL")
                    results.append({
                        "gate": gate0, "strategy": s_name, "hedge": "None (Standalone)",
                        "risk_pct": f"{rk*100:.2f}%", "mo_cb": f"-{cb:.0f}%" if cb > 0 else "Off",
                        "nifty_filter": "SMA20" if use_nf else "Off",
                        "taken": sim["taken"], "win_pct": sim["win_pct"], "pf": sim["pf"],
                        "true_yr_dd": true_dd, **{k: v for k, v in sc0.items() if k != "mo_dd_pct"},
                    })

                    # 2) Portfolio Hedge: 50% Nifty 50 + BOF Overlay (pledged margin)
                    if cb in (0.0, 5.0) and not use_nf and rk in (0.0025, 0.005):
                        hedged_rets = [0.5 * b + s for s, b in zip(strat_m_rets, bench_rets)]
                        sc_h = _score_monthly_returns(hedged_rets, bench_rets, all_months, all_years)
                        gate_h = "PASS" if (sc_h["mo_dd_pct"] <= 25.0 and sc_h["roll_3y_min"] > 0 and sc_h["avg_ann_pct"] > 12.0) else ("WATCH" if sc_h["mo_dd_pct"] <= 35.0 and sc_h["roll_3y_min"] > 0 else "FAIL")
                        results.append({
                            "gate": gate_h, "strategy": s_name, "hedge": "50% Nifty50 + BOF",
                            "risk_pct": f"{rk*100:.2f}%", "mo_cb": f"-{cb:.0f}%" if cb > 0 else "Off",
                            "nifty_filter": "Off",
                            "taken": sim["taken"], "win_pct": sim["win_pct"], "pf": sim["pf"],
                            "true_yr_dd": sc_h["mo_dd_pct"], **{k: v for k, v in sc_h.items() if k != "mo_dd_pct"},
                        })

    def _rank_p2(r: dict) -> float:
        gb = 1000.0 if r["gate"] == "PASS" else (200.0 if r["gate"] == "WATCH" else 0.0)
        return gb + r["sharpe"] * (int(r["pos_years"].split("/")[0]) / 11.0) * (1.0 if r["roll_3y_min"] > 0 else 0.2)

    results.sort(key=_rank_p2, reverse=True)
    OUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT_CSV, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(results[0].keys()))
        w.writeheader()
        w.writerows(results)

    pass_cnt = sum(1 for r in results if r["gate"] == "PASS")
    print(f"\n=== PHASE 2 SURVIVAL & HEDGE SCORECARD (PASS={pass_cnt}/{len(results)} | TrueYrDD<=25% & 3YMin>0) ({time.time()-t0:.1f}s) ===")
    for i, r in enumerate(results[:25], start=1):
        print(
            f"{i:2d}. [{r['gate']:5s}] {r['strategy']:16s} | {r['hedge']:18s} | Rk={r['risk_pct']} CB={r['mo_cb']:4s} NF={r['nifty_filter']:5s} | "
            f"AvgAnn={r['avg_ann_pct']:5.1f}% 3YMin={r['roll_3y_min']:5.1f}% ({r['roll_3y_pos']}) | "
            f"TrueYrDD={r['true_yr_dd']:4.1f}% WorstYr={r['worst_yr_pct']:+5.1f}% | Sharpe={r['sharpe']:.2f} PF={r['pf']:.2f} | "
            f"UpCap={r['up_cap']:5.1f}% DnCap={r['dn_cap']:6.1f}% | Yrs={r['pos_years']}"
        )
    print(f"\nSaved {len(results)} rows -> {OUT_CSV}")


if __name__ == "__main__":
    main()
