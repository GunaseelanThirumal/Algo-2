"""Q2 & Q3 Experiment:
1. Event-Day Performance (Union Budget, Election Results, Weekend/Special NSE sessions) vs Normal Days (2016-2026).
2. Monthly-Start CB (-5% from month start) vs Monthly-Peak Trailing CB (-5% from intra-month peak)
   with 0% halt, 50% step-down, and 30% step-down on 45% JB + 45% LB + 10% Cash.
"""

from __future__ import annotations

import datetime as dt
import sys
from collections import defaultdict
from pathlib import Path

import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live_engine.indicators import calculate_zerodha_friction
from live_engine.ledger_server import MicroCacheEngine
from strategy_analysis.build_hedge_variants_factsheet import BASE_PARAMS, _load_next50_monthly
from strategy_analysis.build_mf_factsheet import _fy_label
from strategy_analysis.build_realistic_hedge_factsheet import ETF_BUY_COST_PCT, PLEDGE_FEE_RS
from strategy_analysis.institutional_evaluator import BASE_CAPITAL, M1_PATH, SIG_PATH

BUDGET_DATES = {
    "2016-02-29", "2017-02-01", "2018-02-01", "2019-02-01", "2019-07-05",
    "2020-02-01", "2021-02-01", "2022-02-01", "2023-02-01", "2024-02-01",
    "2024-07-23", "2025-02-01", "2026-02-01",
}
ELECTION_DATES = {"2019-05-23", "2024-06-04"}


def _sim_trailing_cb(
    cands: list[dict],
    next50_m: dict[str, float],
    start_ym: str = "2016-01",
    end_ym: str = "2026-11",
    cb_mode: str = "mo_start",  # "mo_start" | "mo_peak"
    post_cb_scale: float = 0.0,
    max_topup: float = 10000.0,
) -> dict:
    all_months = sorted(m for m in next50_m if start_ym <= m <= end_ym)
    by_m = defaultdict(list)
    for c in cands:
        ym = c["date"][:7]
        if start_ym <= ym <= end_ym:
            by_m[ym].append(c)

    cash, liq, hedge = BASE_CAPITAL * 0.10, BASE_CAPITAL * 0.45, BASE_CAPITAL * 0.45
    peak = BASE_CAPITAL
    max_dd = 0.0
    tot_out = 0.0
    active = []
    cur_fy = _fy_label(all_months[0])
    fy_prof = loss_cf = 0.0
    liq_m = (1.065 ** (1.0 / 12.0)) - 1.0
    cb_months = 0

    for ym in all_months:
        fn = _fy_label(ym)
        if fn != cur_fy:
            if fy_prof > 0:
                tx = max(0.0, fy_prof - loss_cf)
                loss_cf = max(0.0, loss_cf - fy_prof)
                tcut = round(tx * 0.312, 2)
                if tcut > 0:
                    cash = max(500.0, cash - tcut)
            else:
                loss_cf += abs(fy_prof)
            cur_fy, fy_prof = fn, 0.0

        mo_start = cash + liq + hedge
        mo_peak = mo_start
        cb_hit = False
        sym_day = set()

        for c in by_m.get(ym, []):
            if (cb_hit and post_cb_scale <= 0.0) or (c["symbol"], c["date"]) in sym_day:
                continue
            scale = post_cb_scale if cb_hit else 1.0
            in_k, out_k = f"{c['date']} {c['in_time']}", f"{c['date']} {c['out_time']}"
            active = [(ok, sm) for (ok, sm) in active if ok > in_k]
            if any(sm == c["symbol"] for _, sm in active) or len(active) >= 3:
                continue
            active.append((out_k, c["symbol"]))
            tot = cash + liq + hedge
            rps = abs(c["entry"] - c["sl"])
            if rps <= 0 or c["entry"] <= 0:
                continue
            cash_eqv = cash + 0.90 * liq
            eff_cap = (cash_eqv + min(0.90 * hedge, cash_eqv)) * scale
            qty = min(int((eff_cap * 4.5 / 3) // c["entry"]), int((tot * scale * 0.005) // rps))
            if qty <= 0:
                continue
            sym_day.add((c["symbol"], c["date"]))
            gross = round((c["entry"] - c["exit_px"]) * qty, 2)
            fric = round(calculate_zerodha_friction(c["entry"], qty, "SELL") + calculate_zerodha_friction(c["exit_px"], qty, "BUY"), 2)
            net = round(gross - fric, 2)
            cash += net
            fy_prof += net
            tot = cash + liq + hedge
            if tot > peak:
                peak = tot
            max_dd = max(max_dd, (peak - tot) / peak * 100.0)
            if tot > mo_peak:
                mo_peak = tot

            ref_eq = mo_peak if cb_mode == "mo_peak" else mo_start
            if not cb_hit and (tot - ref_eq) / ref_eq * 100.0 <= -5.0:
                cb_hit = True
                cb_months += 1

        l_ret = round(liq * liq_m, 2)
        liq += l_ret
        fy_prof += l_ret
        hedge = max(0.0, hedge + round(hedge * next50_m[ym], 2))
        tot = cash + liq + hedge
        if tot > 0 and (cash / tot - 0.10) > 0.10:
            mv = round(cash - tot * 0.10, 2)
            mv_jb, mv_lb = round(mv * 0.5, 2), round(mv * 0.5, 2)
            cash -= mv
            hedge += max(0.0, mv_jb - round(mv_jb * ETF_BUY_COST_PCT + PLEDGE_FEE_RS, 2))
            liq += max(0.0, mv_lb - PLEDGE_FEE_RS)
            tot = cash + liq + hedge
        sf = round(tot * 0.10 - cash, 2)
        if sf > 0 and max_topup > 0:
            tu = round(min(sf, max_topup), 2)
            cash += tu
            tot_out += tu
            tot = cash + liq + hedge
        if tot > peak:
            peak = tot
        max_dd = max(max_dd, (peak - tot) / peak * 100.0)

    cagr = ((tot / (BASE_CAPITAL + tot_out)) ** (12.0 / len(all_months)) - 1.0) * 100.0
    return {"eq": tot, "inv": BASE_CAPITAL + tot_out, "cagr": cagr, "dd": max_dd, "cb_mo": cb_months}


def main() -> None:
    next50_m = _load_next50_monthly("2016-01", "2026-11")
    sig_tbl = pq.read_table(SIG_PATH, columns=["symbol", "date", "bo_time", "fail_time", "side", "tr6"]).to_pandas()
    sig_tbl = sig_tbl[sig_tbl["side"] == "SHORT"]
    tr6_map = {(str(r.symbol), str(r.date), str(r.bo_time), str(r.fail_time)): str(r.tr6) for r in sig_tbl.itertuples(index=False)}

    eng = MicroCacheEngine(SIG_PATH, M1_PATH)
    cands = [
        c for c in eng.recalculate({**BASE_PARAMS, "variant": "all", "max_wait_mins": 20})["trades"]
        if tr6_map.get((c["symbol"], c["date"], c["bo_time"], c["fail_time"]), "OTHER") in ("DN", "OTHER")
    ]

    # --- Q2: Event Days vs Normal Days ---
    budget_c, elect_c, wknd_c, norm_c = [], [], [], []
    for c in cands:
        d_str = c["date"]
        wd = dt.date.fromisoformat(d_str).weekday()
        if d_str in BUDGET_DATES:
            budget_c.append(c)
        elif d_str in ELECTION_DATES:
            elect_c.append(c)
        elif wd >= 5:
            wknd_c.append(c)
        else:
            norm_c.append(c)

    print("\n=== Q2: EVENT / SPECIAL DAYS vs NORMAL DAYS (tr6, Wait=20m) ===")
    for lbl, sub in [("Union Budget Days", budget_c), ("Election Result Days", elect_c), ("Other Weekend/Muhurat", wknd_c), ("Normal Trading Days", norm_c)]:
        n = len(sub)
        days = len({c["date"] for c in sub})
        wr = sum(1 for c in sub if float(c["r_val"]) > 0) / max(1, n) * 100.0
        rsum = sum(float(c["r_val"]) for c in sub)
        avgr = rsum / max(1, n)
        print(f"  {lbl:22s}: Days={days:4d} | Cands={n:5d} | WR={wr:4.1f}% | SumR={rsum:+8.1f}R | AvgR={avgr:+.3f}R", flush=True)

    # --- Q3: Monthly-Start CB vs Monthly-Peak Trailing CB ---
    print("\n=== Q3: MONTHLY-START CB vs MONTHLY-PEAK (-5% FROM HIGH) CB (45/45/10, TopUp=10k) ===")
    for lbl, mode, sc in [
        ("Mo-Start -5% -> 0% Halt (Base)", "mo_start", 0.0),
        ("Mo-Peak  -5% -> 0% Halt", "mo_peak", 0.0),
        ("Mo-Peak  -5% -> 50% Step-Down", "mo_peak", 0.50),
        ("Mo-Peak  -5% -> 30% Step-Down", "mo_peak", 0.30),
        ("Mo-Start -5% -> 50% Step-Down", "mo_start", 0.50),
    ]:
        r16 = _sim_trailing_cb(cands, next50_m, "2016-01", "2026-11", mode, sc)
        r21 = _sim_trailing_cb(cands, next50_m, "2021-01", "2026-11", mode, sc)
        r25 = _sim_trailing_cb(cands, next50_m, "2025-01", "2026-11", mode, sc)
        c2y = [_sim_trailing_cb(cands, next50_m, f"{y}-01", f"{y+1}-12", mode, sc)["cagr"] for y in range(2016, 2026)]
        print(
            f"  {lbl:32s} | Pos2Y={sum(1 for x in c2y if x>0):2d}/10 Min={min(c2y):>+5.1f}% | "
            f"2016: {r16['cagr']:>5.1f}% DD={r16['dd']:>4.1f}% (CB={r16['cb_mo']}m) | "
            f"2021: {r21['cagr']:>5.1f}% DD={r21['dd']:>4.1f}% | 2025: {r25['cagr']:>+5.1f}% DD={r25['dd']:>4.1f}%",
            flush=True,
        )


if __name__ == "__main__":
    main()
