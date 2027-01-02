"""Evaluate all combinations (tr5/tr6 x Max Wait x Post-CB x Hedge) across every
2-year rolling window (2016-17, 2017-18, ..., 2025-26), each starting fresh at Rs.1,00,000.

Output: strategy_analysis/best_2y_combos.csv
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

OUT_CSV = ROOT / "strategy_analysis" / "best_2y_combos.csv"
WINDOWS_2Y = [(f"{y}-01", f"{y+1}-12", f"{y}-{str(y+1)[2:]}") for y in range(2016, 2026)]


def main() -> None:
    next50_full = _load_next50_monthly("2016-01", "2026-11")
    sig_tbl = pq.read_table(
        SIG_PATH, columns=["symbol", "date", "bo_time", "fail_time", "side", "tr5", "tr6"]
    ).to_pandas()
    sig_tbl = sig_tbl[sig_tbl["side"] == "SHORT"]
    meta_map = {
        (str(r.symbol), str(r.date), str(r.bo_time), str(r.fail_time)): (str(r.tr5), str(r.tr6))
        for r in sig_tbl.itertuples(index=False)
    }

    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    cands_by_wait = {}
    for mw in (0, 10, 15, 20, 30):
        raw = eng.recalculate({**BASE_PARAMS, "variant": "all", "max_wait_mins": mw})["trades"]
        for c in raw:
            c["tr5"], c["tr6"] = meta_map.get(
                (c["symbol"], c["date"], c["bo_time"], c["fail_time"]), ("OTHER", "OTHER")
            )
        cands_by_wait[mw] = raw

    results = []
    for tr_col in ("tr6", "tr5"):
        for mw in (0, 10, 15, 20, 30):
            sub_all = [c for c in cands_by_wait[mw] if c[tr_col] in ("DN", "OTHER")]
            for cb_scale in (0.0, 0.30, 0.50, 1.00):
                for use_h in (True, False):
                    cagrs, dds, win_details = [], [], {}
                    for s_ym, e_ym, w_lbl in WINDOWS_2Y:
                        bm = {k: v for k, v in next50_full.items() if s_ym <= k <= e_ym}
                        c_win = [c for c in sub_all if s_ym <= c["date"][:7] <= e_ym]
                        m = _simulate_realistic(
                            c_win,
                            bench_m=bm,
                            max_concurrent=3,
                            risk_pct=0.005,
                            mo_cb_pct=5.0,
                            use_hedge=use_h,
                            start_ym=s_ym,
                            post_cb_scale=cb_scale,
                        )["metrics"]
                        cagrs.append(m["cagr_pct"])
                        dds.append(m["max_dd_pct"])
                        win_details[w_lbl] = m["cagr_pct"]

                    pos_cnt = sum(1 for x in cagrs if x > 0)
                    results.append({
                        "trend": tr_col,
                        "max_wait": mw,
                        "cb_pct": int(cb_scale * 100),
                        "hedge": "Next50_50%" if use_h else "NoHedge",
                        "pos_2y": f"{pos_cnt}/10",
                        "pos_cnt": pos_cnt,
                        "min_2y_cagr": round(min(cagrs), 1),
                        "avg_2y_cagr": round(sum(cagrs) / len(cagrs), 1),
                        "max_2y_dd": round(max(dds), 1),
                        **win_details,
                    })

    # Rank by: most positive 2Y windows, then highest worst-2Y CAGR, then lowest worst-2Y DD
    results.sort(key=lambda r: (r["pos_cnt"], r["min_2y_cagr"], r["avg_2y_cagr"]), reverse=True)

    print("\n=== TOP 15 COMBINATIONS ACROSS ALL 10 TWO-YEAR WINDOWS (2016-17 .. 2025-26) ===")
    for i, r in enumerate(results[:15], start=1):
        print(
            f"  {i:2d}. {r['trend']} | Wait={r['max_wait']:2d}m | CB={r['cb_pct']:3d}% | {r['hedge']:10s} | "
            f"Pos={r['pos_2y']:5s} | Min2Y={r['min_2y_cagr']:>+5.1f}% | Avg2Y={r['avg_2y_cagr']:>+5.1f}% | "
            f"MaxDD={r['max_2y_dd']:>4.1f}% | 24-25={r['2024-25']:>+5.1f}% 25-26={r['2025-26']:>+5.1f}%",
            flush=True,
        )

    with OUT_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(results[0].keys()))
        w.writeheader()
        w.writerows(results)
    print(f"Saved all {len(results)} combos -> {OUT_CSV}")


if __name__ == "__main__":
    main()
