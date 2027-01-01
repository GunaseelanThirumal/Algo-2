"""Generate Mutual-Fund Factsheet HTML for the Finalized Winner Candidate:
[Winner] C=3 | tr6 (6-bar pivot) | 50% Nifty Next 50 | 0.50% Risk/Trade | -5% Monthly CB.

Reuses _simulate_realistic and HTML_TEMPLATE from build_realistic_hedge_factsheet.py.
Output: strategy_analysis/FINAL_WINNER_C3_TR6_10Y.html
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live_engine.ledger_server import MicroCacheEngine
from strategy_analysis.build_hedge_variants_factsheet import BASE_PARAMS, _load_next50_monthly
from strategy_analysis.build_realistic_hedge_factsheet import HTML_TEMPLATE, _simulate_realistic
from strategy_analysis.institutional_evaluator import M1_PATH, SIG_PATH

OUT_HTML = ROOT / "strategy_analysis" / "FINAL_WINNER_C3_TR6_10Y.html"


def main() -> None:
    next50_m = _load_next50_monthly("2016-01", "2026-11")
    sig_tbl = pq.read_table(
        SIG_PATH, columns=["symbol", "date", "bo_time", "fail_time", "side", "tr2", "tr5", "tr6"]
    ).to_pandas()
    sig_tbl = sig_tbl[sig_tbl["side"] == "SHORT"]
    meta_map = {
        (str(r.symbol), str(r.date), str(r.bo_time), str(r.fail_time)): (str(r.tr2), str(r.tr5), str(r.tr6))
        for r in sig_tbl.itertuples(index=False)
    }

    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    all_cands = eng.recalculate({**BASE_PARAMS, "variant": "all"})["trades"]
    for c in all_cands:
        c["tr2"], c["tr5"], c["tr6"] = meta_map.get(
            (c["symbol"], c["date"], c["bo_time"], c["fail_time"]),
            (c.get("tr2", "OTHER"), "OTHER", "OTHER"),
        )

    configs = [
        ("win_c3_tr6", "tr6", 3, "[Winner] C=3 | 6-Candle Trend (tr6) | 50% Next50 | 0.50% Risk | -5% CB"),
        ("alt_c3_tr5", "tr5", 3, "[Alt Low-DD] C=3 | 5-Candle Trend (tr5) | 50% Next50 | 0.50% Risk | -5% CB"),
        ("prev_c3_tr2", "tr2", 3, "[Compare] C=3 | 2-Candle Trend (tr2) | 50% Next50 | 0.50% Risk | -5% CB"),
        ("prev_c2_tr2", "tr2", 2, "[Prev Base] C=2 | 2-Candle Trend (tr2) | 50% Next50 | 0.50% Risk | -5% CB"),
    ]

    payload = []
    for cid, tr_col, cc, title in configs:
        sub = [c for c in all_cands if c[tr_col] in ("DN", "OTHER")]
        sim = _simulate_realistic(sub, bench_m=next50_m, max_concurrent=cc, risk_pct=0.005, mo_cb_pct=5.0)
        m = sim["metrics"]
        verdict = (
            f"Post-Tax Realistic: Rs.{m['final_equity']:,.0f} ({m['cagr_pct']}% CAGR on Rs.{m['total_invested']:,.0f} invested) | "
            f"Cash: Rs.{m['final_cash']:,.0f} | ETF: Rs.{m['final_hedge']:,.0f} | "
            f"Max DD {m['max_dd_pct']}% | WorstYr {m['worst_yr_pct']:+.1f}% | 3Y Min {m['roll_3y_min_pct']:+.1f}% | "
            f"Sharpe {m['sharpe']} | Sweeps: {m['rebal_count']}x (Fee Rs.{m['rebal_fee']:,.0f})"
        )
        print(f"  [{cid}] {verdict}", flush=True)
        payload.append({
            "id": cid,
            "title": title,
            "hedge_label": "Nifty Next 50",
            "verdict": verdict,
            "rules": {
                "Compounding": "100% Continuous Reinvestment + One-Way Cash->ETF (>10% diff) + <20k TopUp",
                "Side & Trend": f"SHORT only | {tr_col} pdf_regime (Down & Sideways, last 3 SH + 3 SL)",
                "Entry & SL": "Band 0.00-0.10% | VRZ + 0.25% fixed SL | Fixed 3.0% Target | 14:00 Cutoff",
                "Concurrency & Risk": f"Max Concurrent = {cc} | 0.50% Risk/Trade | -5% Monthly CB | 31.2% FY Tax",
                "Hedge Overlay": "50% Passive Nifty Next 50 ETF (Pledged, Never Sold)",
            },
            **sim,
        })

    OUT_HTML.write_text(HTML_TEMPLATE.replace("__DATA_JSON__", json.dumps(payload)), encoding="utf-8")
    print(f"Saved Final Winner Factsheet -> {OUT_HTML} ({OUT_HTML.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
