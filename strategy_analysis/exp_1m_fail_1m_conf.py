"""Experiment: 5m Breakout (Bar 1) -> 1m Failure (within 5 1m bars) -> 1m Confirmation (within 10 1m bars)
on [Winner] C=3 | tr6 | 0.00-0.10% VRZ Band | VRZ+0.25% SL | Fixed 3.0% Target | Max Wait 20m.

Tests both:
- 1m Conf A: close < open (bearish 1m candle strictly after failure 1m bar)
- 1m Conf B: close < open AND close < fail_1m_close (strong bearish 1m confirmation)

Output: strategy_analysis/exp_1m_fail_1m_conf.csv
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live_engine.ledger_server import MicroCacheEngine, _hhmm_to_min
from strategy_analysis.build_hedge_variants_factsheet import BASE_PARAMS, _load_next50_monthly
from strategy_analysis.build_realistic_hedge_factsheet import _simulate_realistic
from strategy_analysis.institutional_evaluator import M1_PATH, SIG_PATH

OUT_CSV = ROOT / "strategy_analysis" / "exp_1m_fail_1m_conf.csv"


def _replay_1m_fail_conf(
    c: dict,
    bars: list[tuple[int, float, float, float, float]],
    require_below_fail: bool = False,
    max_wait_mins: int = 20,
) -> dict | None:
    """5m Bar 1 -> 1m Failure within 5 bars -> 1m Conf within 10 bars -> 1m band fill & exit."""
    if not bars:
        return None
    bo_close_min = _hhmm_to_min(c["bo_time"]) + 5
    cutoff_min = _hhmm_to_min("14:00")
    eod_min = _hhmm_to_min("15:10")
    b1_low = float(c["b1_low"]) if "b1_low" in c else float(c["entry"])
    vrz = float(c["vrz"])
    sl = float(c["sl"])

    # 1. Find 1m Failure within next 5 1m bars after Bar 1 closes
    fail_min = fail_close = None
    for mi, o, h, l, cl in bars:
        if mi < bo_close_min:
            continue
        if mi >= bo_close_min + 5 or mi >= cutoff_min:
            break
        if cl < o and cl < b1_low and cl < vrz:
            fail_min, fail_close = mi, cl
            break
    if fail_min is None:
        return None

    # 2. Find 1m Confirmation within next 10 1m bars strictly after fail_min
    conf_min = None
    for mi, o, h, l, cl in bars:
        if mi <= fail_min:
            continue
        if mi > fail_min + 10 or mi >= cutoff_min:
            break
        if cl < o and (not require_below_fail or cl < fail_close):
            conf_min = mi
            break
    if conf_min is None:
        return None

    # 3. Watch 1m bars from conf_min + 1 for 0.00-0.10% band fill (with max_wait_mins)
    n_lo = round(vrz * 0.999, 2)
    n_hi = round(vrz, 2)
    fill_min = fill_px = None
    for mi, o, h, l, _cl in bars:
        if mi <= conf_min:
            continue
        if mi >= cutoff_min or (max_wait_mins > 0 and mi > conf_min + max_wait_mins):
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
        SIG_PATH, columns=["symbol", "date", "bo_time", "fail_time", "side", "tr6", "b1_low"]
    ).to_pandas()
    sig_tbl = sig_tbl[sig_tbl["side"] == "SHORT"]
    meta_map = {
        (str(r.symbol), str(r.date), str(r.bo_time), str(r.fail_time)): (str(r.tr6), float(r.b1_low))
        for r in sig_tbl.itertuples(index=False)
    }

    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    cands_base = [
        c for c in eng.recalculate({**BASE_PARAMS, "variant": "all", "max_wait_mins": 20})["trades"]
        if meta_map.get((c["symbol"], c["date"], c["bo_time"], c["fail_time"]), ("OTHER", 0.0))[0] in ("DN", "OTHER")
    ]
    raw_all = eng.recalculate({**BASE_PARAMS, "variant": "all", "max_wait_mins": 0})["trades"]
    cands_tr6 = []
    for c in raw_all:
        tr6, b1l = meta_map.get((c["symbol"], c["date"], c["bo_time"], c["fail_time"]), ("OTHER", 0.0))
        if tr6 in ("DN", "OTHER"):
            c["b1_low"] = b1l
            cands_tr6.append(c)

    cands_1m_a = []
    cands_1m_b = []
    for c in cands_tr6:
        bars = eng.m1_by_key.get((c["symbol"], c["date"]), [])
        ra = _replay_1m_fail_conf(c, bars, require_below_fail=False, max_wait_mins=20)
        if ra is not None:
            cands_1m_a.append(ra)
        rb = _replay_1m_fail_conf(c, bars, require_below_fail=True, max_wait_mins=20)
        if rb is not None:
            cands_1m_b.append(rb)

    print(
        f"Candidates -> 5m 2-Bar Base={len(cands_base):,} | 1m Fail+Conf(Red)={len(cands_1m_a):,} | "
        f"1m Fail+Conf(<FailClose)={len(cands_1m_b):,}",
        flush=True,
    )

    kw = dict(max_concurrent=3, risk_pct=0.005, mo_cb_pct=5.0, use_hedge=True, post_cb_scale=0.0, max_topup_rs=10000.0, max_per_sym_day=1)
    rows = []
    for lbl, sub in [
        ("5m 2-Bar Base (Wait=20m, Max1/Day)", cands_base),
        ("1m Fail(5m) + 1m Conf Red(10m)", cands_1m_a),
        ("1m Fail(5m) + 1m Conf <FailClose(10m)", cands_1m_b),
    ]:
        s16 = _simulate_realistic(sub, next50_m, start_ym="2016-01", **kw)["metrics"]
        s21 = _simulate_realistic(sub, next50_m, start_ym="2021-01", **kw)["metrics"]
        s25 = _simulate_realistic(sub, next50_m, start_ym="2025-01", **kw)["metrics"]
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
            "min_2y": round(min(cagrs_2y), 1),
            "avg_2y": round(sum(cagrs_2y) / len(cagrs_2y), 1),
            "cagr_2016": s16["cagr_pct"],
            "dd_2016": s16["max_dd_pct"],
            "sh_2016": s16["sharpe"],
            "cagr_2021": s21["cagr_pct"],
            "cagr_2025": s25["cagr_pct"],
        })
        print(
            f"  {lbl:40s} | Pos2Y={pos2y}/10 Min={min(cagrs_2y):+.1f}% Avg={sum(cagrs_2y)/10:+.1f}% | "
            f"2016: {s16['cagr_pct']:>5.1f}% DD={s16['max_dd_pct']:>4.1f}% Sh={s16['sharpe']:.2f} | "
            f"2021: {s21['cagr_pct']:>5.1f}% | 2025: {s25['cagr_pct']:>+5.1f}%",
            flush=True,
        )

    with OUT_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"Saved -> {OUT_CSV}")


if __name__ == "__main__":
    main()
