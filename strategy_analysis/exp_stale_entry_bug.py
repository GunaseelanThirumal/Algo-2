"""Diagnose and fix the 'Stale / Runaway Before Fill' entry bug on [Winner] C=3 | tr6:
1. Measure how many trades waited >15m/30m/60m/120m or ran away >0.5%/1.0%/1.5%/2.0%
   in the SHORT direction BEFORE returning to fill.
2. Compare Win Rate and Net R of clean vs stale/runaway trades.
3. Test causal fixes: max_runaway_pct (cancel if stock already ran X% below VRZ before fill)
   and max_wait_mins (cancel if not filled within M minutes of fail_close_min).

Output: strategy_analysis/exp_stale_entry_bug.csv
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

OUT_CSV = ROOT / "strategy_analysis" / "exp_stale_entry_bug.csv"


def _analyze_pending_excursion(
    c: dict,
    bars: list[tuple[int, float, float, float, float]],
) -> tuple[int, float]:
    """Return (wait_mins, max_runaway_pct_below_vrz_before_fill) for a SHORT trade."""
    fail_m = _hhmm_to_min(c["fail_time"]) + 5  # fail_close_min
    in_m = _hhmm_to_min(c["in_time"])
    vrz = float(c["vrz"])
    wait_mins = max(0, in_m - fail_m)
    min_l = vrz
    for mi, _o, _h, l, _cl in bars:
        if fail_m <= mi < in_m and l < min_l:
            min_l = l
    runaway_pct = max(0.0, (vrz - min_l) / vrz * 100.0) if vrz > 0 else 0.0
    return wait_mins, runaway_pct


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
    all_cands = eng.recalculate({**BASE_PARAMS, "variant": "all"})["trades"]
    cands_tr6 = [
        c for c in all_cands
        if tr6_map.get((c["symbol"], c["date"], c["bo_time"], c["fail_time"]), "OTHER") in ("DN", "OTHER")
    ]

    # Annotate every candidate with (wait_mins, runaway_pct)
    for c in cands_tr6:
        bars = eng.m1_by_key.get((c["symbol"], c["date"]), [])
        w_m, r_p = _analyze_pending_excursion(c, bars)
        c["wait_mins"] = w_m
        c["runaway_pct"] = r_p

    # Diagnostic breakdown on all cands_tr6
    n_tot = len(cands_tr6)
    print(f"\n=== DIAGNOSTIC ON ALL {n_tot:,} tr6 CANDIDATES ===")
    for lbl, pred in [
        ("Wait == 0m (Immediate fill)", lambda c: c["wait_mins"] == 0),
        ("Wait 1-15m", lambda c: 1 <= c["wait_mins"] <= 15),
        ("Wait 16-30m", lambda c: 16 <= c["wait_mins"] <= 30),
        ("Wait 31-60m", lambda c: 31 <= c["wait_mins"] <= 60),
        ("Wait > 60m (Stale > 1h!)", lambda c: c["wait_mins"] > 60),
        ("Wait > 120m (Stale > 2h!)", lambda c: c["wait_mins"] > 120),
        ("Runaway <= 0.30% before fill", lambda c: c["runaway_pct"] <= 0.30),
        ("Runaway > 0.50% before fill", lambda c: c["runaway_pct"] > 0.50),
        ("Runaway > 1.00% before fill", lambda c: c["runaway_pct"] > 1.00),
        ("Runaway > 1.50% before fill", lambda c: c["runaway_pct"] > 1.50),
        ("Runaway > 2.00% before fill", lambda c: c["runaway_pct"] > 2.00),
    ]:
        sub = [c for c in cands_tr6 if pred(c)]
        wr = sum(1 for c in sub if float(c["r_val"]) > 0) / max(1, len(sub)) * 100.0
        rsum = sum(float(c["r_val"]) for c in sub)
        avg_r = rsum / max(1, len(sub))
        print(f"  {lbl:34s}: N={len(sub):5d} ({len(sub)/n_tot*100:5.1f}%) | WR={wr:4.1f}% | SumR={rsum:+8.1f}R | AvgR={avg_r:+.3f}R", flush=True)

    # Test fixes on [Winner] C=3 | tr6 | 50% Next50 | 0.50% Risk | -5% Full Halt
    print("\n=== FIX ABLATION ON [Winner] C=3 | tr6 (2016-2026 & 2021-2026) ===")
    fixes = [
        ("Base (No wait/runaway limit)", lambda c: True),
        ("Runaway <= 0.30%", lambda c: c["runaway_pct"] <= 0.30),
        ("Runaway <= 0.50%", lambda c: c["runaway_pct"] <= 0.50),
        ("Runaway <= 0.75%", lambda c: c["runaway_pct"] <= 0.75),
        ("Runaway <= 1.00%", lambda c: c["runaway_pct"] <= 1.00),
        ("Runaway <= 1.50%", lambda c: c["runaway_pct"] <= 1.50),
        ("Wait <= 10m", lambda c: c["wait_mins"] <= 10),
        ("Wait <= 15m", lambda c: c["wait_mins"] <= 15),
        ("Wait <= 30m", lambda c: c["wait_mins"] <= 30),
        ("Wait <= 60m", lambda c: c["wait_mins"] <= 60),
        ("Wait <= 30m & Runaway <= 0.50%", lambda c: c["wait_mins"] <= 30 and c["runaway_pct"] <= 0.50),
        ("Wait <= 60m & Runaway <= 0.75%", lambda c: c["wait_mins"] <= 60 and c["runaway_pct"] <= 0.75),
    ]

    rows = []
    for name, pred in fixes:
        sub = [c for c in cands_tr6 if pred(c)]
        s16 = _simulate_realistic(sub, bench_m=next50_m, max_concurrent=3, risk_pct=0.005, mo_cb_pct=5.0, start_ym="2016-01")["metrics"]
        s21 = _simulate_realistic(sub, bench_m=next50_m, max_concurrent=3, risk_pct=0.005, mo_cb_pct=5.0, start_ym="2021-01")["metrics"]
        rows.append({
            "fix": name,
            "cands": len(sub),
            "cagr_2016": s16["cagr_pct"],
            "eq_2016": round(s16["final_equity"], 0),
            "dd_2016": s16["max_dd_pct"],
            "sh_2016": s16["sharpe"],
            "cagr_2021": s21["cagr_pct"],
            "eq_2021": round(s21["final_equity"], 0),
            "dd_2021": s21["max_dd_pct"],
            "sh_2021": s21["sharpe"],
        })
        print(
            f"  {name:34s} ({len(sub):5d}) | 2016: {s16['cagr_pct']:>5.1f}% DD={s16['max_dd_pct']:>4.1f}% Sh={s16['sharpe']:.2f} | "
            f"2021: {s21['cagr_pct']:>5.1f}% DD={s21['max_dd_pct']:>4.1f}% Sh={s21['sharpe']:.2f}",
            flush=True,
        )

    with OUT_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"Saved -> {OUT_CSV}")


if __name__ == "__main__":
    main()
