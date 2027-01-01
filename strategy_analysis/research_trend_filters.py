"""Trend Filter Research Study on [V3] (Next50 | C2 | 0.50% Risk/Trade | -5% CB).

Compares swing pivot widths (tr2, tr5, tr6 = 2, 5, 6 candles each side),
regime subsets (DN+OTHER vs DN only vs OTHER only vs ALL), multi-scale consensus
(tr2 + tr5), and trend-control momentum (ctrl_ratio) using the realistic
one-way Cash->ETF model (no ETF selling, <20k topup, 31.2% FY tax).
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
from strategy_analysis.improve_v3_c2 import _run_v3_variant
from strategy_analysis.institutional_evaluator import M1_PATH, SIG_PATH

OUT_CSV = ROOT / "strategy_analysis" / "trend_filter_research_v3.csv"


def main() -> None:
    next50_m = _load_next50_monthly("2016-01", "2026-11")

    # Load tr2, tr5, tr6, ctrl_ratio from signals parquet for exact lookup
    sig_tbl = pq.read_table(
        SIG_PATH,
        columns=["symbol", "date", "bo_time", "fail_time", "side", "tr2", "tr5", "tr6", "ctrl_ratio"],
    ).to_pandas()
    sig_tbl = sig_tbl[sig_tbl["side"] == "SHORT"]
    meta_map: dict[tuple[str, str, str, str], tuple[str, str, str, float]] = {}
    for row in sig_tbl.itertuples(index=False):
        meta_map[(str(row.symbol), str(row.date), str(row.bo_time), str(row.fail_time))] = (
            str(row.tr2),
            str(row.tr5),
            str(row.tr6),
            float(row.ctrl_ratio),
        )

    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    all_cands = eng.recalculate({**BASE_PARAMS, "variant": "all"})["trades"]
    for c in all_cands:
        tr2, tr5, tr6, ctrl = meta_map.get(
            (c["symbol"], c["date"], c["bo_time"], c["fail_time"]),
            (c.get("tr2", "OTHER"), "OTHER", "OTHER", float(c.get("ctrl_ratio", 1.0))),
        )
        c["tr2"] = tr2
        c["tr5"] = tr5
        c["tr6"] = tr6
        c["ctrl"] = ctrl

    filters = [
        ("V3_Base: tr2 pdf_regime (DN+OTHER)", lambda c: c["tr2"] in ("DN", "OTHER")),
        ("F1: tr2 DN only (a2, strict downtrend)", lambda c: c["tr2"] == "DN"),
        ("F2: tr2 OTHER only (sideways only)", lambda c: c["tr2"] == "OTHER"),
        ("F3: tr2 ALL (incl UP, no trend filter)", lambda c: True),
        ("F4: tr5 (5-bar) pdf_regime (DN+OTHER)", lambda c: c["tr5"] in ("DN", "OTHER")),
        ("F5: tr5 (5-bar) DN only (a5)", lambda c: c["tr5"] == "DN"),
        ("F6: tr5 (5-bar) OTHER only", lambda c: c["tr5"] == "OTHER"),
        ("F7: tr6 (6-bar) pdf_regime (DN+OTHER)", lambda c: c["tr6"] in ("DN", "OTHER")),
        ("F8: tr6 (6-bar) DN only (a6)", lambda c: c["tr6"] == "DN"),
        ("F9: Consensus (tr2!=UP & tr5!=UP & !=INIT)", lambda c: c["tr2"] in ("DN", "OTHER") and c["tr5"] in ("DN", "OTHER")),
        ("F10: Either DN (tr2==DN or tr5==DN, no UP)", lambda c: (c["tr2"] == "DN" or c["tr5"] == "DN") and c["tr2"] != "UP" and c["tr5"] != "UP"),
        ("F11: tr2 pdf_regime + ctrl_ratio >= 1.0", lambda c: c["tr2"] in ("DN", "OTHER") and c["ctrl"] >= 1.0),
        ("F12: tr5 pdf_regime + ctrl_ratio >= 1.0", lambda c: c["tr5"] in ("DN", "OTHER") and c["ctrl"] >= 1.0),
    ]

    rows = []
    for name, pred in filters:
        sub = [c for c in all_cands if pred(c)]
        m = _run_v3_variant(sub, next50_m, max_concurrent=2, mo_cb_pct=5.0)
        rows.append({"filter": name, "cands": len(sub), **m})
        print(
            f"  {name:46s} ({len(sub):5d}) | Eq=Rs.{m['final_eq']:>10,.0f} ({m['cagr_pct']:>4.1f}%) | "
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
