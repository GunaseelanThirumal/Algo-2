"""Generate Mutual-Fund Factsheet HTML for the Finalized Winner Candidate
with an interactive Hedge Enable/Disable toggle in the HTML topbar:
- Hedge Enabled: 50% Nifty Next 50 ETF (One-Way Cash->ETF >10% diff, <20k top-up)
- Hedge Disabled: 0% Hedge (100% Standalone BOF Intraday)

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


def _build_html_with_hedge_toggle(payload: list[dict]) -> str:
    html = HTML_TEMPLATE
    # Add Hedge Enable/Disable toggle next to strategy selector
    old_sel = '<select id="stratSel" onchange="render()"></select>'
    new_sel = (
        '<div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;">'
        '<label style="display:flex;align-items:center;gap:6px;font-size:13px;background:#1e293b;'
        'padding:7px 12px;border-radius:6px;border:1px solid #475569;cursor:pointer;">'
        '<input type="checkbox" id="hedgeToggle" checked onchange="render()" style="width:16px;height:16px;cursor:pointer;">'
        '<span>50% Nifty Next 50 Hedge</span></label>'
        '<select id="stratSel" onchange="render()"></select></div>'
    )
    html = html.replace(old_sel, new_sel)

    # Update JS render() to pick hedged vs unhedged variant dynamically
    old_pick = "const d = DATA[parseInt(sel.value, 10) || 0], m = d.metrics;"
    new_pick = (
        "const item = DATA[parseInt(sel.value, 10) || 0];\n"
        "  const useHedge = document.getElementById('hedgeToggle').checked;\n"
        "  const d = useHedge ? item.hedged : item.unhedged, m = d.metrics;"
    )
    html = html.replace(old_pick, new_pick)
    return html.replace("__DATA_JSON__", json.dumps(payload))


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
        ("win_c3_tr6", "tr6", 3, "[Winner] C=3 | 6-Candle Trend (tr6) | 0.50% Risk | -5% CB"),
        ("alt_c3_tr5", "tr5", 3, "[Alt Low-DD] C=3 | 5-Candle Trend (tr5) | 0.50% Risk | -5% CB"),
        ("prev_c3_tr2", "tr2", 3, "[Compare] C=3 | 2-Candle Trend (tr2) | 0.50% Risk | -5% CB"),
        ("prev_c2_tr2", "tr2", 2, "[Prev Base] C=2 | 2-Candle Trend (tr2) | 0.50% Risk | -5% CB"),
    ]

    payload = []
    for cid, tr_col, cc, title in configs:
        sub = [c for c in all_cands if c[tr_col] in ("DN", "OTHER")]
        modes = {}
        for mode_key, use_h in (("hedged", True), ("unhedged", False)):
            sim = _simulate_realistic(
                sub, bench_m=next50_m, max_concurrent=cc, risk_pct=0.005, mo_cb_pct=5.0, use_hedge=use_h
            )
            m = sim["metrics"]
            verdict = (
                f"{'HEDGED (50% Next50)' if use_h else 'UNHEDGED (100% Standalone BOF)'} | "
                f"Post-Tax: Rs.{m['final_equity']:,.0f} ({m['cagr_pct']}% CAGR on Rs.{m['total_invested']:,.0f}) | "
                f"Cash: Rs.{m['final_cash']:,.0f} | ETF: Rs.{m['final_hedge']:,.0f} | "
                f"Max DD {m['max_dd_pct']}% | WorstYr {m['worst_yr_pct']:+.1f}% | 3Y Min {m['roll_3y_min_pct']:+.1f}% | "
                f"Sharpe {m['sharpe']}"
            )
            print(f"  [{cid} | {mode_key}] {verdict}", flush=True)
            modes[mode_key] = {
                "title": f"{title} ({'50% Next50 Hedge' if use_h else 'No Hedge'})",
                "hedge_label": "Nifty Next 50",
                "verdict": verdict,
                "rules": {
                    "Compounding": "100% Continuous + One-Way Cash->ETF (>10% diff)" if use_h else "100% Continuous Reinvestment (No Hedge)",
                    "Side & Trend": f"SHORT only | {tr_col} pdf_regime (Down & Sideways, last 3 SH + 3 SL)",
                    "Entry & SL": "Band 0.00-0.10% | VRZ + 0.25% fixed SL | Fixed 3.0% Target | 14:00 Cutoff",
                    "Concurrency & Risk": f"Max Concurrent = {cc} | 0.50% Risk/Trade | -5% Monthly CB | 31.2% FY Tax",
                    "Hedge Overlay": "50% Passive Nifty Next 50 ETF (Pledged, Never Sold)" if use_h else "Disabled (0% Hedge, 100% Cash BOF)",
                },
                **sim,
            }
        payload.append({"id": cid, "title": title, **modes})

    OUT_HTML.write_text(_build_html_with_hedge_toggle(payload), encoding="utf-8")
    print(f"Saved Final Winner Factsheet with Hedge Toggle -> {OUT_HTML} ({OUT_HTML.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
