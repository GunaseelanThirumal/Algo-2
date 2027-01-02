"""Generate Mutual-Fund Factsheet HTML for the Finalized Winner Candidate
with interactive controls in the HTML topbar:
1. Start Year selector (2016..2026, always starting with fresh Rs.1,00,000 capital)
2. Post-CB Capital Scale after -5% Monthly DD (0% Full Halt, 20%, 30%, 40%, 50%, 60%, 100% No CB)
3. 50% Nifty Next 50 Hedge Enable/Disable toggle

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
START_YEARS = [str(y) for y in range(2016, 2027)]
CB_SCALES = [
    ("0", 0.0, "After -5% DD: 0% (Full Halt)"),
    ("20", 0.20, "After -5% DD: 20% Cap"),
    ("30", 0.30, "After -5% DD: 30% Cap"),
    ("40", 0.40, "After -5% DD: 40% Cap"),
    ("50", 0.50, "After -5% DD: 50% Cap"),
    ("60", 0.60, "After -5% DD: 60% Cap"),
    ("100", 1.00, "After -5% DD: 100% (No CB)"),
]


def _build_html_with_controls(payload: list[dict]) -> str:
    html = HTML_TEMPLATE
    old_sel = '<select id="stratSel" onchange="render()"></select>'
    yr_opts = "".join(f'<option value="{y}">Start: {y}</option>' for y in START_YEARS)
    cb_opts = "".join(f'<option value="{k}">{lbl}</option>' for k, _, lbl in CB_SCALES)
    new_sel = (
        '<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">'
        f'<select id="yrSel" onchange="render()" style="min-width:120px;">{yr_opts}</select>'
        f'<select id="cbSel" onchange="render()" style="min-width:210px;">{cb_opts}</select>'
        '<label style="display:flex;align-items:center;gap:6px;font-size:13px;background:#1e293b;'
        'padding:7px 12px;border-radius:6px;border:1px solid #475569;cursor:pointer;">'
        '<input type="checkbox" id="hedgeToggle" checked onchange="render()" style="width:16px;height:16px;cursor:pointer;">'
        '<span>50% Nifty Next 50 Hedge</span></label>'
        '<select id="stratSel" onchange="render()"></select></div>'
    )
    html = html.replace(old_sel, new_sel)

    old_pick = "const d = DATA[parseInt(sel.value, 10) || 0], m = d.metrics;"
    new_pick = (
        "const item = DATA[parseInt(sel.value, 10) || 0];\n"
        "  const syr = document.getElementById('yrSel').value || '2016';\n"
        "  const cbk = document.getElementById('cbSel').value || '0';\n"
        "  const useHedge = document.getElementById('hedgeToggle').checked;\n"
        "  const d = item.by_year[syr][cbk][useHedge ? 'hedged' : 'unhedged'], m = d.metrics;"
    )
    html = html.replace(old_pick, new_pick)

    old_bars = "function svgBars(items, lblS, lblB) {"
    new_bars = (
        "function svgBars(items, lblS, lblB) {\n"
        "  if (!items || !items.length) return '<div style=\"color:#64748b;font-size:12px;padding:24px 0;\">Needs 3+ years of data from selected Start Year.</div>';"
    )
    html = html.replace(old_bars, new_bars)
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
        ("win_c3_tr6", "tr6", 3, "[Winner] C=3 | 6-Candle Trend (tr6) | 0.50% Risk"),
        ("alt_c3_tr5", "tr5", 3, "[Alt Low-DD] C=3 | 5-Candle Trend (tr5) | 0.50% Risk"),
        ("prev_c2_tr2", "tr2", 2, "[Prev Base] C=2 | 2-Candle Trend (tr2) | 0.50% Risk"),
    ]

    payload = []
    for cid, tr_col, cc, title in configs:
        sub = [c for c in all_cands if c[tr_col] in ("DN", "OTHER")]
        by_year = {}
        for syr in START_YEARS:
            by_cb = {}
            for cb_k, cb_scale, cb_lbl in CB_SCALES:
                modes = {}
                for mode_key, use_h in (("hedged", True), ("unhedged", False)):
                    sim = _simulate_realistic(
                        sub,
                        bench_m=next50_m,
                        max_concurrent=cc,
                        risk_pct=0.005,
                        mo_cb_pct=5.0,
                        use_hedge=use_h,
                        start_ym=f"{syr}-01",
                        post_cb_scale=cb_scale,
                    )
                    m = sim["metrics"]
                    verdict = (
                        f"Start {syr} (Rs.1L) | {cb_lbl} | {'HEDGED (50% Next50)' if use_h else 'UNHEDGED'} | "
                        f"Post-Tax: Rs.{m['final_equity']:,.0f} ({m['cagr_pct']}% CAGR on Rs.{m['total_invested']:,.0f}) | "
                        f"Max DD {m['max_dd_pct']}% | WorstYr {m['worst_yr_pct']:+.1f}% | Sharpe {m['sharpe']}"
                    )
                    if cid == "win_c3_tr6" and syr == "2016" and use_h:
                        print(f"  [{cid} | cb={cb_k}%] {verdict}", flush=True)
                    modes[mode_key] = {
                        "title": f"{title} | {cb_lbl} | Start {syr}",
                        "hedge_label": "Nifty Next 50",
                        "verdict": verdict,
                        "rules": {
                            "Start & Capital": f"Starts {syr}-01 with Rs.1,00,000 | One-Way Cash->ETF (>10% diff)" if use_h else f"Starts {syr}-01 with Rs.1,00,000 (No Hedge)",
                            "Side & Trend": f"SHORT only | {tr_col} pdf_regime (Down & Sideways, last 3 SH + 3 SL)",
                            "Entry & SL": "Band 0.00-0.10% | VRZ + 0.25% fixed SL | Fixed 3.0% Target | 14:00 Cutoff",
                            "Concurrency & CB": f"Max Concurrent = {cc} | 0.50% Risk/Trade | {cb_lbl} | 31.2% FY Tax",
                            "Hedge Overlay": "50% Passive Nifty Next 50 ETF (Pledged, Never Sold)" if use_h else "Disabled (0% Hedge, 100% Cash BOF)",
                        },
                        **sim,
                    }
                by_cb[cb_k] = modes
            by_year[syr] = by_cb
        payload.append({"id": cid, "title": title, "by_year": by_year})

    OUT_HTML.write_text(_build_html_with_controls(payload), encoding="utf-8")
    print(f"Saved Final Winner Factsheet with Post-CB, Start-Year & Hedge Controls -> {OUT_HTML} ({OUT_HTML.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
