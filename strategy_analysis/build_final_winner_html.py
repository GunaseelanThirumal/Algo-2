"""Generate Mutual-Fund Factsheet HTML for the Finalized Winner Candidate
with full interactive controls in the HTML topbar:
1. Start Year selector (2016..2026, fresh Rs.1,00,000 capital)
2. Max Wait Time before fill (Unlimited, 10m, 15m, 20m Sweet Spot, 30m)
3. After -5% Monthly DD scale (0% Full Halt, 30% Cap, 50% Cap, 100% No CB)
4. 50% Nifty Next 50 Hedge Enable/Disable toggle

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
WAIT_MINS = [
    ("20", 20, "Max Wait: 20m (Sweet Spot)"),
    ("0", 0, "Max Wait: Unlimited (0m)"),
    ("10", 10, "Max Wait: 10m"),
    ("15", 15, "Max Wait: 15m"),
    ("30", 30, "Max Wait: 30m"),
]
CB_SCALES = [
    ("0", 0.0, "After -5% DD: 0% (Full Halt)"),
    ("30", 0.30, "After -5% DD: 30% Cap"),
    ("50", 0.50, "After -5% DD: 50% Cap"),
    ("100", 1.00, "After -5% DD: 100% (No CB)"),
]


def _build_html_with_controls(payload: list[dict]) -> str:
    html = HTML_TEMPLATE
    old_sel = '<select id="stratSel" onchange="render()"></select>'
    yr_opts = "".join(f'<option value="{y}">Start: {y}</option>' for y in START_YEARS)
    wait_opts = "".join(f'<option value="{k}">{lbl}</option>' for k, _, lbl in WAIT_MINS)
    cb_opts = "".join(f'<option value="{k}">{lbl}</option>' for k, _, lbl in CB_SCALES)
    new_sel = (
        '<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">'
        f'<select id="yrSel" onchange="render()" style="min-width:110px;">{yr_opts}</select>'
        f'<select id="waitSel" onchange="render()" style="min-width:190px;">{wait_opts}</select>'
        f'<select id="cbSel" onchange="render()" style="min-width:205px;">{cb_opts}</select>'
        '<label style="display:flex;align-items:center;gap:6px;font-size:13px;background:#1e293b;'
        'padding:7px 11px;border-radius:6px;border:1px solid #475569;cursor:pointer;">'
        '<input type="checkbox" id="hedgeToggle" checked onchange="render()" style="width:16px;height:16px;cursor:pointer;">'
        '<span>50% Nifty Next 50 Hedge</span></label>'
        '<select id="stratSel" onchange="render()" style="min-width:340px;"></select></div>'
    )
    html = html.replace(old_sel, new_sel)

    old_pick = "const d = DATA[parseInt(sel.value, 10) || 0], m = d.metrics;"
    new_pick = (
        "const item = DATA[parseInt(sel.value, 10) || 0];\n"
        "  const syr = document.getElementById('yrSel').value || '2016';\n"
        "  const wk = document.getElementById('waitSel').value || '20';\n"
        "  const cbk = document.getElementById('cbSel').value || '0';\n"
        "  const useHedge = document.getElementById('hedgeToggle').checked;\n"
        "  const d = item.by_wait[wk][syr][cbk][useHedge ? 'hedged' : 'unhedged'], m = d.metrics;"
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
        SIG_PATH, columns=["symbol", "date", "bo_time", "fail_time", "side", "tr5", "tr6"]
    ).to_pandas()
    sig_tbl = sig_tbl[sig_tbl["side"] == "SHORT"]
    meta_map = {
        (str(r.symbol), str(r.date), str(r.bo_time), str(r.fail_time)): (str(r.tr5), str(r.tr6))
        for r in sig_tbl.itertuples(index=False)
    }

    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    cands_by_wait: dict[str, list[dict]] = {}
    for wk, mw, _ in WAIT_MINS:
        raw = eng.recalculate({**BASE_PARAMS, "variant": "all", "max_wait_mins": mw})["trades"]
        for c in raw:
            c["tr5"], c["tr6"] = meta_map.get(
                (c["symbol"], c["date"], c["bo_time"], c["fail_time"]), ("OTHER", "OTHER")
            )
        cands_by_wait[wk] = raw

    configs = [
        ("win_c3_tr6", "tr6", 3, "[Winner] C=3 | 6-Candle Trend (tr6) | 0.50% Risk"),
        ("alt_c3_tr5", "tr5", 3, "[Alt Low-DD] C=3 | 5-Candle Trend (tr5) | 0.50% Risk"),
    ]

    payload = []
    for cid, tr_col, cc, title in configs:
        by_wait = {}
        for wk, mw, wlbl in WAIT_MINS:
            sub = [c for c in cands_by_wait[wk] if c[tr_col] in ("DN", "OTHER")]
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
                            f"Start {syr} (Rs.1L) | {wlbl} | {cb_lbl} | {'HEDGED (50% Next50)' if use_h else 'UNHEDGED'} | "
                            f"Post-Tax: Rs.{m['final_equity']:,.0f} ({m['cagr_pct']}% CAGR on Rs.{m['total_invested']:,.0f}) | "
                            f"Max DD {m['max_dd_pct']}% | WorstYr {m['worst_yr_pct']:+.1f}% | Sharpe {m['sharpe']}"
                        )
                        if cid == "win_c3_tr6" and syr in ("2016", "2025") and cb_k == "0" and use_h:
                            print(f"  [{cid} | w={wk} | syr={syr}] {verdict}", flush=True)
                        modes[mode_key] = {
                            "title": f"{title} | {wlbl} | {cb_lbl} | Start {syr}",
                            "hedge_label": "Nifty Next 50",
                            "verdict": verdict,
                            "rules": {
                                "Start & Capital": f"Starts {syr}-01 with Rs.1,00,000 | Max Rs.20k/mo Top-Up" if use_h else f"Starts {syr}-01 with Rs.1,00,000 (No Hedge)",
                                "Side & Trend": f"SHORT only | {tr_col} pdf_regime (Down & Sideways, last 3 SH + 3 SL)",
                                "Entry & SL": f"Band 0.00-0.10% | {wlbl} | VRZ + 0.25% SL | Fixed 3.0% Target",
                                "Concurrency & CB": f"Max Concurrent = {cc} | 0.50% Risk/Trade | {cb_lbl} | 31.2% FY Tax",
                                "Hedge Overlay": "50% Passive Nifty Next 50 ETF (Pledged, Never Sold)" if use_h else "Disabled (0% Hedge, 100% Cash BOF)",
                            },
                            **sim,
                        }
                    by_cb[cb_k] = modes
                by_year[syr] = by_cb
            by_wait[wk] = by_year
        payload.append({"id": cid, "title": title, "by_wait": by_wait})

    OUT_HTML.write_text(_build_html_with_controls(payload), encoding="utf-8")
    print(f"Saved Interactive Playground Factsheet -> {OUT_HTML} ({OUT_HTML.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
