"""Experiment: Adding a 3rd 5m Confirmation Candle (Bar 3) on top of [Winner] C=3 | tr6.

Does NOT touch FINAL_WINNER_C3_TR6_10Y.html. Saves separate comparison HTML to:
- strategy_analysis/FINAL_WINNER_C3_TR6_3BAR_10Y.html
- strategy_analysis/exp_3rd_confirm_scorecard.csv
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live_engine.ledger_server import MicroCacheEngine, _hhmm_to_min
from strategy_analysis.build_final_winner_html import _build_html_with_controls
from strategy_analysis.build_hedge_variants_factsheet import BASE_PARAMS, _load_next50_monthly
from strategy_analysis.build_realistic_hedge_factsheet import _simulate_realistic
from strategy_analysis.institutional_evaluator import M1_PATH, SIG_PATH

OUT_CSV = ROOT / "strategy_analysis" / "exp_3rd_confirm_scorecard.csv"
OUT_HTML = ROOT / "strategy_analysis" / "FINAL_WINNER_C3_TR6_3BAR_10Y.html"


def _replay_from_bar3(
    c: dict,
    bars: list[tuple[int, float, float, float, float]],
    require_lower_close: bool = False,
    max_wait_mins: int = 20,
) -> dict | None:
    """Construct Bar 3 (5m) from 1m bars after Bar 2, check confirmation, then replay entry/exit."""
    if not bars:
        return None
    fc_min = _hhmm_to_min(c["fail_time"]) + 5
    b3_end = fc_min + 5
    cutoff_min = _hhmm_to_min("14:00")
    eod_min = _hhmm_to_min("15:10")
    if b3_end >= cutoff_min:
        return None

    b3_bars = [b for b in bars if fc_min <= b[0] < b3_end]
    if len(b3_bars) < 1:
        return None
    b3_o = b3_bars[0][1]
    b3_h = max(b[2] for b in b3_bars)
    b3_l = min(b[3] for b in b3_bars)
    b3_c = b3_bars[-1][4]

    vrz = float(c["vrz"])
    sl = float(c["sl"])
    # Bar 3 must confirm SHORT: bearish (close < open), still below VRZ, and didn't hit SL
    if not (b3_c < b3_o and b3_c < vrz and b3_h < sl):
        return None
    if require_lower_close:
        # Bar 2 close is the close of the 1m bar at fc_min - 1
        b2_bars = [b for b in bars if fc_min - 5 <= b[0] < fc_min]
        if not b2_bars or b3_c >= b2_bars[-1][4]:
            return None

    # Now watch 1m bars from b3_end for 0.00-0.10% band fill
    n_lo = round(vrz * 0.999, 2)
    n_hi = round(vrz, 2)
    fill_min = fill_px = None
    for mi, o, h, l, _cl in bars:
        if mi < b3_end:
            continue
        if mi >= cutoff_min or (max_wait_mins > 0 and mi >= b3_end + max_wait_mins):
            break
        if h >= sl:
            break
        if n_lo <= o <= n_hi:
            fill_min, fill_px = mi, round(o, 2)
            break
        if max(l, n_lo) <= min(h, n_hi):
            fill_min = mi
            fill_px = n_hi if o > n_hi else n_lo
            break
    if fill_min is None or fill_px is None:
        return None

    risk_ps = sl - fill_px
    if risk_ps <= 0:
        return None
    tgt = round(fill_px * 0.97, 2)
    out_min = exit_px = outcome = None
    for mi, o, h, l, cl in bars:
        if mi < fill_min:
            continue
        if mi > fill_min and mi >= eod_min:
            out_min, exit_px, outcome = mi, round(cl, 2), "EOD"
            break
        if h >= sl:
            out_min, exit_px, outcome = mi, sl, "SL"
            break
        if l <= tgt:
            out_min, exit_px, outcome = mi, tgt, "TP_FIX"
            break
    if out_min is None:
        return None

    def _fmt(m: int) -> str:
        return f"{9 + (15 + m) // 60:02d}:{(15 + m) % 60:02d}"

    nc = dict(c)
    nc["in_time"] = _fmt(fill_min)
    nc["out_time"] = _fmt(out_min)
    nc["entry"] = fill_px
    nc["tgt"] = tgt
    nc["exit_px"] = exit_px
    nc["outcome"] = outcome
    nc["r_val"] = round((fill_px - exit_px) / risk_ps, 2)
    return nc


def main() -> None:
    next50_m = _load_next50_monthly("2016-01", "2026-11")
    sig_tbl = pq.read_table(
        SIG_PATH, columns=["symbol", "date", "bo_time", "fail_time", "side", "tr6"]
    ).to_pandas()
    sig_tbl = sig_tbl[sig_tbl["side"] == "SHORT"]
    tr6_map = {
        (str(r.symbol), str(r.date), str(r.bo_time), str(r.fail_time)): str(r.tr6)
        for r in sig_tbl.itertuples(index=False)
    }

    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    cands_2bar_wait20 = [
        c for c in eng.recalculate({**BASE_PARAMS, "variant": "all", "max_wait_mins": 20})["trades"]
        if tr6_map.get((c["symbol"], c["date"], c["bo_time"], c["fail_time"]), "OTHER") in ("DN", "OTHER")
    ]
    cands_2bar_raw = [
        c for c in eng.recalculate({**BASE_PARAMS, "variant": "all", "max_wait_mins": 0})["trades"]
        if tr6_map.get((c["symbol"], c["date"], c["bo_time"], c["fail_time"]), "OTHER") in ("DN", "OTHER")
    ]

    cands_3bar_red = []
    cands_3bar_low = []
    for c in cands_2bar_raw:
        bars = eng.m1_by_key.get((c["symbol"], c["date"]), [])
        r1 = _replay_from_bar3(c, bars, require_lower_close=False, max_wait_mins=20)
        if r1 is not None:
            cands_3bar_red.append(r1)
        r2 = _replay_from_bar3(c, bars, require_lower_close=True, max_wait_mins=20)
        if r2 is not None:
            cands_3bar_low.append(r2)

    print(
        f"Candidates -> 2-Bar (Wait=20m)={len(cands_2bar_wait20):,} | "
        f"3-Bar Red (Wait=20m)={len(cands_3bar_red):,} | 3-Bar LowerClose (Wait=20m)={len(cands_3bar_low):,}",
        flush=True,
    )

    rows = []
    for lbl, sub in [
        ("2-Bar Base (Wait=20m, Max1/Day)", cands_2bar_wait20),
        ("3-Bar Red Confirm (Wait=20m, Max1/Day)", cands_3bar_red),
        ("3-Bar LowerClose Confirm (Wait=20m, Max1/Day)", cands_3bar_low),
    ]:
        kw = dict(max_concurrent=3, risk_pct=0.005, mo_cb_pct=5.0, use_hedge=True, post_cb_scale=0.0, max_topup_rs=10000.0, max_per_sym_day=1)
        s16 = _simulate_realistic(sub, next50_m, start_ym="2016-01", **kw)["metrics"]
        s21 = _simulate_realistic(sub, next50_m, start_ym="2021-01", **kw)["metrics"]
        s25 = _simulate_realistic(sub, next50_m, start_ym="2025-01", **kw)["metrics"]
        # Count 2Y positive windows
        cagrs_2y = []
        for y in range(2016, 2026):
            s_ym, e_ym = f"{y}-01", f"{y+1}-12"
            bm = {k: v for k, v in next50_m.items() if s_ym <= k <= e_ym}
            cw = [x for x in sub if s_ym <= x["date"][:7] <= e_ym]
            cagrs_2y.append(_simulate_realistic(cw, bm, start_ym=s_ym, **kw)["metrics"]["cagr_pct"])
        pos2y = sum(1 for x in cagrs_2y if x > 0)
        rows.append({
            "rule": lbl,
            "cands": len(sub),
            "pos_2y": f"{pos2y}/10",
            "min_2y_cagr": round(min(cagrs_2y), 1),
            "avg_2y_cagr": round(sum(cagrs_2y) / len(cagrs_2y), 1),
            "cagr_2016": s16["cagr_pct"],
            "dd_2016": s16["max_dd_pct"],
            "sh_2016": s16["sharpe"],
            "cagr_2021": s21["cagr_pct"],
            "dd_2021": s21["max_dd_pct"],
            "cagr_2025": s25["cagr_pct"],
            "dd_2025": s25["max_dd_pct"],
        })
        print(
            f"  {lbl:44s} | Pos2Y={pos2y}/10 Min={min(cagrs_2y):+.1f}% Avg={sum(cagrs_2y)/10:+.1f}% | "
            f"2016: {s16['cagr_pct']:>5.1f}% DD={s16['max_dd_pct']:>4.1f}% Sh={s16['sharpe']:.2f} | "
            f"2021: {s21['cagr_pct']:>5.1f}% | 2025: {s25['cagr_pct']:>+5.1f}%",
            flush=True,
        )

    with OUT_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    # Save separate copy HTML comparing 3-Bar Red, 3-Bar LowerClose, and 2-Bar Base
    payload = []
    for cid, title, sub in [
        ("bar3_red", "[3-Bar Red] C=3 | tr6 | Bar3 Close<Open | Wait 20m", cands_3bar_red),
        ("bar3_low", "[3-Bar LowerClose] C=3 | tr6 | Bar3<Bar2 | Wait 20m", cands_3bar_low),
        ("bar2_base", "[2-Bar Base] C=3 | tr6 | Wait 20m", cands_2bar_wait20),
    ]:
        by_wait = {"20": {}}
        for syr in [str(y) for y in range(2016, 2027)]:
            by_wait["20"][syr] = {"0": {}}
            for mk, uh in (("hedged", True), ("unhedged", False)):
                sim = _simulate_realistic(
                    sub, next50_m, max_concurrent=3, risk_pct=0.005, mo_cb_pct=5.0,
                    use_hedge=uh, start_ym=f"{syr}-01", post_cb_scale=0.0, max_topup_rs=10000.0, max_per_sym_day=1,
                )
                m = sim["metrics"]
                by_wait["20"][syr]["0"][mk] = {
                    "title": f"{title} | Start {syr}",
                    "hedge_label": "Nifty Next 50",
                    "verdict": f"Start {syr} (Rs.1L) | Post-Tax: Rs.{m['final_equity']:,.0f} ({m['cagr_pct']}% CAGR) | Max DD {m['max_dd_pct']}% | Sharpe {m['sharpe']}",
                    "rules": {"Rule": title, "TopUp": "Max Rs.10k/mo | Max 1/Stock/Day | Zerodha 50:50"},
                    **sim,
                }
        payload.append({"id": cid, "title": title, "by_wait": by_wait})

    html = _build_html_with_controls(payload).replace('value="10000"', 'value="10000"').replace("Max Wait: 20m (Sweet Spot)", "Max Wait: 20m")
    OUT_HTML.write_text(html, encoding="utf-8")
    print(f"Saved separate 3-Bar copy HTML -> {OUT_HTML} ({OUT_HTML.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
