"""Dual-Engine Research: Separate SHORT Engine (tr6 DN+OTHER) + LONG Engine (tr6 UP+OTHER).

Tests standalone LONG, standalone SHORT, and combined Dual-Engine (shared capital)
across 2016-2026, 2021-2026, and 2024-2026 (all starting fresh at Rs.1,00,000,
with Zerodha friction + 31.2% FY tax + realistic one-way Cash->ETF when hedged).

Output: strategy_analysis/exp_dual_engine_scorecard.csv
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live_engine.ledger_server import MicroCacheEngine
from strategy_analysis.build_hedge_variants_factsheet import BASE_PARAMS, _load_next50_monthly
from strategy_analysis.build_realistic_hedge_factsheet import _simulate_realistic
from strategy_analysis.institutional_evaluator import M1_PATH, SIG_PATH

OUT_CSV = ROOT / "strategy_analysis" / "exp_dual_engine_scorecard.csv"


def main() -> None:
    next50_m = _load_next50_monthly("2016-01", "2026-11")
    sig_tbl = pq.read_table(
        SIG_PATH, columns=["symbol", "date", "bo_time", "fail_time", "side", "tr6"]
    ).to_pandas()
    tr6_map = {
        (str(r.symbol), str(r.date), str(r.bo_time), str(r.fail_time), str(r.side)): str(r.tr6)
        for r in sig_tbl.itertuples(index=False)
    }

    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    all_cands = eng.recalculate({**BASE_PARAMS, "variant": "all", "side": "ALL"})["trades"]

    short_cands = []
    long_cands = []
    for c in all_cands:
        tr6 = tr6_map.get((c["symbol"], c["date"], c["bo_time"], c["fail_time"], c["side"]), "OTHER")
        if c["side"] == "SHORT" and tr6 in ("DN", "OTHER"):
            short_cands.append(c)
        elif c["side"] == "LONG" and tr6 in ("UP", "OTHER"):
            long_cands.append(c)

    dual_cands = sorted(short_cands + long_cands, key=lambda x: (x["date"], x["in_time"], x["symbol"]))
    print(f"Signals -> SHORT(tr6 DN+OTHER)={len(short_cands):,} | LONG(tr6 UP+OTHER)={len(long_cands):,} | DUAL={len(dual_cands):,}", flush=True)

    configs = [
        ("E1: SHORT-Only (C=3 | 50% Next50)", short_cands, 3, True),
        ("E2: LONG-Only  (C=3 | 50% Next50)", long_cands, 3, True),
        ("E3: LONG-Only  (C=3 | No Hedge)", long_cands, 3, False),
        ("E4: DUAL L+S   (C=3 | 50% Next50)", dual_cands, 3, True),
        ("E5: DUAL L+S   (C=4 | 50% Next50)", dual_cands, 4, True),
        ("E6: DUAL L+S   (C=4 | No Hedge)", dual_cands, 4, False),
    ]

    rows = []
    for start_yr in ("2016", "2021", "2024"):
        print(f"\n=== START YEAR: {start_yr} (Fresh Rs.1,00,000) ===", flush=True)
        for name, cands, cc, use_h in configs:
            sim = _simulate_realistic(
                cands,
                bench_m=next50_m,
                max_concurrent=cc,
                risk_pct=0.005,
                mo_cb_pct=5.0,
                use_hedge=use_h,
                start_ym=f"{start_yr}-01",
                post_cb_scale=0.0,
            )
            m = sim["metrics"]
            rows.append({
                "start_yr": start_yr,
                "engine": name,
                "final_eq": round(m["final_equity"], 0),
                "invested": round(m["total_invested"], 0),
                "cagr_pct": m["cagr_pct"],
                "max_dd_pct": m["max_dd_pct"],
                "worst_yr_pct": m["worst_yr_pct"],
                "roll_3y_min_pct": m["roll_3y_min_pct"],
                "sharpe": m["sharpe"],
            })
            print(
                f"  {name:36s} | Eq=Rs.{m['final_equity']:>11,.0f} ({m['cagr_pct']:>5.1f}% CAGR) | "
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
