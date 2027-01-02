"""Test Live EC2 Strategy (SHORT all | Band 0.10-0.20% | Extreme SL | 3.0R | Rk>=0.5% | Spd>=0.7x)
with Concurrency 1/2/3, 0.5%/1.0% Risk, Monthly CB (-3%, -5%, -8%, No CB), and 50% Nifty Next 50 Hedge
across 2016-2026, 2021-2026, and 2024-2026.

Output: strategy_analysis/exp_live_ec2_upgrades.csv
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live_engine.ledger_server import MicroCacheEngine
from strategy_analysis.build_hedge_variants_factsheet import _load_next50_monthly
from strategy_analysis.build_realistic_hedge_factsheet import _simulate_realistic
from strategy_analysis.institutional_evaluator import BASE_CAPITAL, M1_PATH, SIG_PATH

OUT_CSV = ROOT / "strategy_analysis" / "exp_live_ec2_upgrades.csv"

LIVE_EC2_PARAMS = {
    "from_date": "2016-01-01",
    "to_date": "2026-12-01",
    "variant": "all",
    "side": "SHORT",
    "entry_mode": "vrz_band",
    "entry_vrz_min_pct": 0.10,
    "entry_vrz_max_pct": 0.20,
    "sl_mode": "extreme",
    "sl_pct": 0.0,
    "target_mode": "r_mult",
    "reward_r": 3.0,
    "cutoff_time": "14:00",
    "eod_time": "15:10",
    "min_risk_pct": 0.5,
    "min_speed": 0.7,
    "max_concurrent": 0,
    "compound_yearly": False,
    "capital": BASE_CAPITAL,
    "leverage": 4.5,
}


def main() -> None:
    next50_m = _load_next50_monthly("2016-01", "2026-11")
    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    cands = eng.recalculate(LIVE_EC2_PARAMS)["trades"]
    wins = sum(1 for c in cands if float(c["r_val"]) > 0)
    print(f"Live EC2 raw candidates: {len(cands):,} | WinRate={wins/max(1,len(cands))*100:.1f}%", flush=True)

    configs = [
        ("Live C=1 | 0.5% Risk | No CB | No Hedge", 1, 0.005, 0.0, False),
        ("Live C=1 | 0.5% Risk | -5% CB | 50% Next50", 1, 0.005, 5.0, True),
        ("Live C=3 | 0.5% Risk | No CB | No Hedge", 3, 0.005, 0.0, False),
        ("Live C=3 | 0.5% Risk | No CB | 50% Next50", 3, 0.005, 0.0, True),
        ("Live C=3 | 0.5% Risk | -3% CB | 50% Next50", 3, 0.005, 3.0, True),
        ("Live C=3 | 0.5% Risk | -5% CB | 50% Next50", 3, 0.005, 5.0, True),
        ("Live C=3 | 0.5% Risk | -8% CB | 50% Next50", 3, 0.005, 8.0, True),
        ("Live C=3 | 1.0% Risk | -5% CB | 50% Next50", 3, 0.010, 5.0, True),
        ("Live C=3 | 1.0% Risk | -8% CB | 50% Next50", 3, 0.010, 8.0, True),
    ]

    rows = []
    for syr in ("2016", "2021", "2024"):
        print(f"\n=== START YEAR: {syr} (Fresh Rs.1,00,000) ===", flush=True)
        for name, cc, rk, cb, use_h in configs:
            sim = _simulate_realistic(
                cands,
                bench_m=next50_m,
                max_concurrent=cc,
                risk_pct=rk,
                mo_cb_pct=cb,
                use_hedge=use_h,
                start_ym=f"{syr}-01",
            )
            m = sim["metrics"]
            tot_t = sum(r["t"] for r in sim["monthly"])
            tot_w = sum(r["w"] for r in sim["monthly"])
            wr = tot_w / max(1, tot_t) * 100.0
            rows.append({
                "start_yr": syr,
                "config": name,
                "trades": tot_t,
                "win_pct": round(wr, 1),
                "final_eq": round(m["final_equity"], 0),
                "cagr_pct": m["cagr_pct"],
                "max_dd_pct": m["max_dd_pct"],
                "worst_yr_pct": m["worst_yr_pct"],
                "sharpe": m["sharpe"],
            })
            print(
                f"  {name:44s} | T={tot_t:5d} WR={wr:4.1f}% | Eq=Rs.{m['final_equity']:>10,.0f} ({m['cagr_pct']:>5.1f}%) | "
                f"DD={m['max_dd_pct']:>4.1f}% | WorstYr={m['worst_yr_pct']:>+5.1f}% | Sh={m['sharpe']:>5.2f}",
                flush=True,
            )

    with OUT_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"Saved -> {OUT_CSV}")


if __name__ == "__main__":
    main()
