"""Institutional Strategy Evaluator (`2016-2026` vs Nifty 50 Benchmark).

Evaluates top candidate rules from `output/sweep_10y_pdf_regime_1400.csv` plus the
current Live Paper EC2 baseline across:
1. 3-Year Rolling Average Returns (all 9 rolling 3Y windows: Min, Avg, Positive X/9)
2. Max Drawdown (Rs. & %) and Return/MaxDD Ratio
3. Upside Capture Ratio & Downside Capture Ratio vs Nifty 50
4. Benchmark Comparison vs Nifty 50 (Annualized Return, Alpha, Beta)
5. Risk-Adjusted Ratios (Sharpe, Sortino, Profit Factor, Positive Years X/11, Worst Year)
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

from live_engine.ledger_server import MicroCacheEngine

SIG_PATH = ROOT / "output" / "pdf_strict_10y_signals.parquet"
M1_PATH = ROOT / "output" / "pdf_strict_10y_m1_bars.parquet"
SWEEP_CSV = ROOT / "output" / "sweep_10y_pdf_regime_1400.csv"
NIFTY_CSV = Path(r"c:\Guna\Antigravity\AlgoTrading-OpenAlgo\data\nifty50_clean_2015_2026.csv")
OUT_CSV = ROOT / "strategy_analysis" / "institutional_scorecard_10y.csv"

BASE_CAPITAL = 100000.0
RISK_FREE_ANNUAL = 0.06  # 6% Indian T-Bill proxy


def _load_nifty_monthly(start_ym: str = "2016-01", end_ym: str = "2026-11") -> dict[str, float]:
    df = pd.read_csv(NIFTY_CSV)
    df["Date"] = pd.to_datetime(df["Date"])
    df = df.sort_values("Date")
    df["ym"] = df["Date"].dt.strftime("%Y-%m")
    month_close = df.groupby("ym", sort=True)["Close"].last()
    rets = month_close.pct_change().dropna()
    return {ym: float(val) for ym, val in rets.items() if start_ym <= ym <= end_ym}


def _select_candidates(sweep_path: Path) -> list[dict]:
    rows = list(csv.DictReader(open(sweep_path, encoding="utf-8")))
    for r in rows:
        r["net_f"] = float(r["net"])
        r["dd_f"] = float(r["max_dd"])
        r["pos_y"] = int(r["pos_years"].split("/")[0])
        r["taken_i"] = int(r["taken"])

    selected: list[dict] = []
    seen: set[tuple] = set()

    def _add(item: dict, tag: str) -> None:
        k = (item["side"], item["variant"], item["entry"], item["sl"], item["target"], float(item["min_risk_pct"]), float(item["min_speed"]))
        if k not in seen:
            seen.add(k)
            item["pool_tag"] = tag
            selected.append(item)

    # 1. Baseline: Live EC2 Paper Strategy (variant=all, SHORT, Band 0.10-0.20%, Extreme, 3.0R, Rk>=0.50%, Spd>=0.70x)
    _add({
        "side": "SHORT", "variant": "all", "entry": "Band 0.10-0.20%", "sl": "Extreme",
        "target": "3.0R", "min_risk_pct": "0.5", "min_speed": "0.7", "cutoff": "14:00",
    }, "LIVE_BASELINE")

    all_rows = [r for r in rows if r["side"] == "ALL"]
    short_rows = [r for r in rows if r["side"] == "SHORT"]
    long_rows = [r for r in rows if r["side"] == "LONG"]

    # Top by Net and Top by Consistency (pos_y >= 6) in ALL (pdf_regime)
    for r in sorted(all_rows, key=lambda x: x["net_f"], reverse=True)[:10]:
        _add(r, "ALL_TOP_NET")
    for r in sorted([x for x in all_rows if x["pos_y"] >= 6], key=lambda x: x["net_f"] / max(1.0, x["dd_f"]), reverse=True)[:10]:
        _add(r, "ALL_CONSISTENT")

    # Top by Net and Top by Consistency (pos_y >= 8) in SHORT (pdf_regime)
    for r in sorted(short_rows, key=lambda x: x["net_f"], reverse=True)[:10]:
        _add(r, "SHORT_TOP_NET")
    for r in sorted([x for x in short_rows if x["pos_y"] >= 8], key=lambda x: x["net_f"] / max(1.0, x["dd_f"]), reverse=True)[:10]:
        _add(r, "SHORT_CONSISTENT")

    # Top 3 LONG (pdf_regime) for completeness
    for r in sorted(long_rows, key=lambda x: x["net_f"], reverse=True)[:3]:
        _add(r, "LONG_TOP")

    return selected


def _parse_entry(lbl: str) -> tuple[str, float, float]:
    if lbl == "ImmediateOpen":
        return "immediate_open", 0.0, 0.0
    if lbl == "Band 0.00-0.10%":
        return "vrz_band", 0.0, 0.10
    if lbl == "Band 0.10-0.20%":
        return "vrz_band", 0.10, 0.20
    if lbl == "Band 0.10-0.30%":
        return "vrz_band", 0.10, 0.30
    raise ValueError(lbl)


def _parse_sl(lbl: str) -> tuple[str, float]:
    if lbl == "Extreme":
        return "extreme", 0.0
    if lbl.startswith("VRZ+"):
        return "vrz", float(lbl[4:-1])
    if lbl.startswith("BO+"):
        return "bo", float(lbl[3:-1])
    raise ValueError(lbl)


def _parse_tgt(lbl: str) -> tuple[str, float, float]:
    if lbl.endswith("R"):
        return "r_mult", float(lbl[:-1]), 0.0
    if lbl.startswith("Fixed "):
        return "fixed_pct", 3.0, float(lbl[6:-1])
    return "swing_prev", 3.0, 0.0


def _compute_metrics(trades: list[dict], nifty_m: dict[str, float]) -> dict:
    all_months = sorted(nifty_m.keys())
    all_years = sorted({m[:4] for m in all_months})

    yr_net: dict[str, float] = defaultdict(float)
    mo_net: dict[str, float] = defaultdict(float)
    gross_wins = 0.0
    gross_losses = 0.0
    cum_eq = BASE_CAPITAL
    peak_eq = BASE_CAPITAL
    max_dd_rs = 0.0
    max_dd_pct = 0.0
    # Track true within-year equity & drawdown % on active Rs.1L trading capital
    cur_yr_dd: str | None = None
    yr_eq = BASE_CAPITAL
    yr_peak = BASE_CAPITAL
    worst_yr_dd_pct = 0.0
    wins = 0
    r_sum = 0.0

    for t in trades:
        yr = t["date"][:4]
        ym = t["date"][:7]
        net = float(t["net"])
        yr_net[yr] += net
        mo_net[ym] += net
        if net > 0:
            wins += 1
            gross_wins += net
        elif net < 0:
            gross_losses += abs(net)
        r_sum += float(t["r_val"])

        if yr != cur_yr_dd:
            cur_yr_dd = yr
            yr_eq = BASE_CAPITAL
            yr_peak = BASE_CAPITAL
        yr_eq = max(1000.0, yr_eq + net)
        if yr_eq > yr_peak:
            yr_peak = yr_eq
        y_dd = (yr_peak - yr_eq) / yr_peak * 100.0 if yr_peak > 0 else 0.0
        if y_dd > worst_yr_dd_pct:
            worst_yr_dd_pct = y_dd

        cum_eq += net
        if cum_eq > peak_eq:
            peak_eq = cum_eq
        dd_rs = peak_eq - cum_eq
        if dd_rs > max_dd_rs:
            max_dd_rs = dd_rs
        dd_pct = dd_rs / peak_eq * 100.0 if peak_eq > 0 else 0.0
        if dd_pct > max_dd_pct:
            max_dd_pct = dd_pct

    # Monthly returns as % of BASE_CAPITAL (since profits are swept/reset yearly in compound_yearly mode)
    strat_m_rets = [mo_net[m] / BASE_CAPITAL for m in all_months]
    bench_m_rets = [nifty_m[m] for m in all_months]

    # Yearly % returns (relative to Rs.1L starting capital each year)
    yr_rets = [yr_net[y] / BASE_CAPITAL * 100.0 for y in all_years]
    avg_ann_ret = sum(yr_rets) / len(all_years)
    pos_years = sum(1 for y in all_years if yr_net[y] > 0)
    worst_yr_rs = min(yr_net[y] for y in all_years)
    best_yr_rs = max(yr_net[y] for y in all_years)

    # 3-Year Rolling Average Annual Returns (9 windows: 2016-18 .. 2024-26)
    roll_3y = [sum(yr_rets[i : i + 3]) / 3.0 for i in range(len(all_years) - 2)]
    roll_3y_min = min(roll_3y)
    roll_3y_avg = sum(roll_3y) / len(roll_3y)
    roll_3y_pos = sum(1 for v in roll_3y if v > 0)

    # Sharpe & Sortino (annualized from monthly returns)
    mean_m = sum(strat_m_rets) / len(strat_m_rets)
    rf_m = RISK_FREE_ANNUAL / 12.0
    excess_m = [r - rf_m for r in strat_m_rets]
    mean_ex = sum(excess_m) / len(excess_m)
    std_m = math.sqrt(sum((r - mean_m) ** 2 for r in strat_m_rets) / max(1, len(strat_m_rets) - 1))
    sharpe = (mean_ex / std_m * math.sqrt(12.0)) if std_m > 0 else 0.0
    downside_sq = [min(0.0, r - rf_m) ** 2 for r in strat_m_rets]
    down_dev = math.sqrt(sum(downside_sq) / len(strat_m_rets))
    sortino = (mean_ex / down_dev * math.sqrt(12.0)) if down_dev > 0 else 0.0

    # Upside & Downside Capture vs Nifty 50
    up_s = [s for s, b in zip(strat_m_rets, bench_m_rets) if b > 0]
    up_b = [b for b in bench_m_rets if b > 0]
    dn_s = [s for s, b in zip(strat_m_rets, bench_m_rets) if b < 0]
    dn_b = [b for b in bench_m_rets if b < 0]
    up_capture = (sum(up_s) / sum(up_b) * 100.0) if sum(up_b) != 0 else 0.0
    dn_capture = (sum(dn_s) / sum(dn_b) * 100.0) if sum(dn_b) != 0 else 0.0

    # Beta & Annualized Alpha vs Nifty 50
    mean_b = sum(bench_m_rets) / len(bench_m_rets)
    var_b = sum((b - mean_b) ** 2 for b in bench_m_rets)
    cov_sb = sum((s - mean_m) * (b - mean_b) for s, b in zip(strat_m_rets, bench_m_rets))
    beta = (cov_sb / var_b) if var_b > 0 else 0.0
    alpha_ann = ((mean_m - rf_m) - beta * (mean_b - rf_m)) * 12.0 * 100.0

    total_net = sum(yr_net.values())
    pf = gross_wins / gross_losses if gross_losses > 0 else 99.0
    calmar_rs = total_net / max(1.0, max_dd_rs)

    return {
        "taken": len(trades),
        "win_pct": round(wins / max(1, len(trades)) * 100.0, 1),
        "r_sum": round(r_sum, 2),
        "total_net": round(total_net, 2),
        "avg_ann_ret_pct": round(avg_ann_ret, 1),
        "roll_3y_avg_pct": round(roll_3y_avg, 1),
        "roll_3y_min_pct": round(roll_3y_min, 1),
        "roll_3y_pos": f"{roll_3y_pos}/{len(roll_3y)}",
        "max_dd_rs": round(max_dd_rs, 2),
        "max_dd_pct": round(max_dd_pct, 1),
        "worst_yr_dd_pct": round(worst_yr_dd_pct, 1),
        "worst_yr_pct": round(min(yr_rets), 1),
        "calmar_rs": round(calmar_rs, 2),
        "sharpe": round(sharpe, 2),
        "sortino": round(sortino, 2),
        "profit_factor": round(pf, 2),
        "up_capture_pct": round(up_capture, 1),
        "dn_capture_pct": round(dn_capture, 1),
        "beta": round(beta, 3),
        "alpha_ann_pct": round(alpha_ann, 1),
        "pos_years": f"{pos_years}/{len(all_years)}",
        "worst_yr_rs": round(worst_yr_rs, 2),
        "best_yr_rs": round(best_yr_rs, 2),
    }


def main() -> None:
    t0 = time.time()
    nifty_m = _load_nifty_monthly("2016-01", "2026-11")
    all_months = sorted(nifty_m.keys())
    all_years = sorted({m[:4] for m in all_months})
    nifty_yr_rets = []
    for y in all_years:
        comp = 1.0
        for m in all_months:
            if m.startswith(y):
                comp *= (1.0 + nifty_m[m])
        nifty_yr_rets.append((comp - 1.0) * 100.0)
    nifty_3y = [sum(nifty_yr_rets[i : i + 3]) / 3.0 for i in range(len(all_years) - 2)]
    nifty_cagr = ((math.prod(1.0 + nifty_m[m] for m in all_months)) ** (12.0 / len(all_months)) - 1.0) * 100.0
    print(
        f"[Benchmark: Nifty 50 2016-01..2026-11] CAGR={nifty_cagr:.1f}% | AvgAnn={sum(nifty_yr_rets)/len(all_years):.1f}% | "
        f"3Y_Roll_Avg={sum(nifty_3y)/len(nifty_3y):.1f}% | 3Y_Roll_Min={min(nifty_3y):.1f}% | PosYrs={sum(1 for r in nifty_yr_rets if r>0)}/{len(all_years)}",
        flush=True,
    )

    candidates = _select_candidates(SWEEP_CSV)
    print(f"Evaluating {len(candidates)} candidate strategies in MicroCacheEngine...", flush=True)
    eng = MicroCacheEngine(SIG_PATH, M1_PATH)

    out_rows: list[dict] = []
    for idx, c in enumerate(candidates, start=1):
        emode, vmin, vmax = _parse_entry(c["entry"])
        slm, slp = _parse_sl(c["sl"])
        tm, rr, fp = _parse_tgt(c["target"])
        for sz_mode, rk_cap in (("full", 0.01), ("risk1", 0.01), ("risk1", 0.015)):
            if sz_mode == "full" and rk_cap != 0.01:
                continue
            res = eng.recalculate({
                "from_date": "2016-01-01",
                "to_date": "2026-12-01",
                "variant": c["variant"],
                "side": c["side"],
                "entry_mode": emode,
                "entry_vrz_min_pct": vmin,
                "entry_vrz_max_pct": vmax,
                "sl_mode": slm,
                "sl_pct": slp,
                "target_mode": tm,
                "reward_r": rr,
                "fixed_target_pct": fp,
                "swing_min_pct": 0.7,
                "swing_max_pct": 4.0,
                "cutoff_time": c.get("cutoff", "14:00"),
                "eod_time": "15:10",
                "min_risk_pct": float(c["min_risk_pct"]),
                "min_speed": float(c["min_speed"]),
                "max_concurrent": 1,
                "sizing_mode": sz_mode,
                "risk_pct": rk_cap * 100.0,
                "compound_yearly": True,
                "capital": BASE_CAPITAL,
                "leverage": 4.5,
            })
            m = _compute_metrics(res["trades"], nifty_m)
            sz_lbl = "full_4.5x" if sz_mode == "full" else f"risk_{rk_cap*100:.1f}%"
            gate = "PASS" if (m["worst_yr_dd_pct"] <= 35.0 and m["roll_3y_min_pct"] > 0) else "FAIL_DD"
            out_rows.append({
                "pool": c["pool_tag"],
                "sizing": sz_lbl,
                "gate": gate,
                "side": c["side"],
                "variant": c["variant"],
                "entry": c["entry"],
                "sl": c["sl"],
                "target": c["target"],
                "min_risk": float(c["min_risk_pct"]),
                "min_speed": float(c["min_speed"]),
                **m,
            })

    # Rank PASS candidates first (true within-year DD <= 35% and positive 3Y rolling min)
    def _inst_rank(r: dict) -> float:
        pass_bonus = 1000.0 if r["gate"] == "PASS" else 0.0
        py = int(r["pos_years"].split("/")[0]) / 11.0
        r3_pen = 1.0 if r["roll_3y_min_pct"] > 0 else 0.25
        return pass_bonus + r["sharpe"] * py * r3_pen * math.log1p(max(0.0, r["total_net"] / BASE_CAPITAL))

    out_rows.sort(key=_inst_rank, reverse=True)
    OUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT_CSV, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(out_rows[0].keys()))
        w.writeheader()
        w.writerows(out_rows)

    pass_rows = [r for r in out_rows if r["gate"] == "PASS"]
    print(f"\n=== INSTITUTIONAL SURVIVABLE SCORECARD (PASS={len(pass_rows)} / {len(out_rows)} | True Within-Year DD <= 35%) ({time.time()-t0:.1f}s) ===")
    for i, r in enumerate(out_rows[:25], start=1):
        print(
            f"{i:2d}. [{r['gate']:7s}] [{r['sizing']:9s}] {r['side']:5s} {r['variant']:10s} | {r['entry']:15s} | {r['sl']:9s} | {r['target']:12s} | "
            f"Net=Rs.{r['total_net']:10,.0f} | AvgAnn={r['avg_ann_ret_pct']:5.1f}% 3YMin={r['roll_3y_min_pct']:5.1f}% | "
            f"TrueYrDD={r['worst_yr_dd_pct']:4.1f}% WorstYr={r['worst_yr_pct']:+5.1f}% | Sharpe={r['sharpe']:.2f} PF={r['profit_factor']:.2f} | "
            f"DnCap={r['dn_capture_pct']:6.1f}% | Yrs={r['pos_years']}"
        )
    print(f"\nSaved {len(out_rows)} rows -> {OUT_CSV}")


if __name__ == "__main__":
    main()
