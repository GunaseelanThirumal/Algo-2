"""10-Year (2016-2026) Master Parameter Permutation Sweep using MicroCacheEngine.

Reuses `MicroCacheEngine` (`live_engine/ledger_server.py`) in RAM:
1. Evaluates the 168 Master (Entry Band x Stop-Loss x Target) combinations once with
   `max_concurrent=0`, `variant='pdf_regime'`, `cutoff_time='14:00'`, `min_risk=0`, `min_speed=0`.
2. Filters each Master trade list across `min_risk_pct`, `min_breakout_speed`, and `side`
   and runs chronological `max_concurrent=1` + `compound_yearly=True` slot allocation.
3. Saves full ranked results to `output/sweep_10y_pdf_regime_1400.csv` and prints Top 25.
"""

from __future__ import annotations

import csv
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live_engine.indicators import calculate_zerodha_friction
from live_engine.ledger_server import MicroCacheEngine

SIG_PATH = ROOT / "output" / "pdf_strict_10y_signals.parquet"
M1_PATH = ROOT / "output" / "pdf_strict_10y_m1_bars.parquet"
OUT_CSV = ROOT / "output" / "sweep_10y_pdf_regime_1400.csv"


def _allocate_slots_fast(
    candidates: list[dict],
    capital: float = 100000.0,
    leverage: float = 4.5,
    max_conc: int = 1,
    compound_yearly: bool = True,
) -> dict:
    active: list[tuple[str, str]] = []
    cur_yr: str | None = None
    cur_eq: float = capital
    taken = 0
    wins = 0
    r_sum = 0.0
    gross_sum = 0.0
    fric_sum = 0.0
    net_sum = 0.0
    eq_curve: list[float] = [capital]
    yr_nets: dict[str, float] = {}

    for c in candidates:
        in_k = f"{c['date']} {c['in_time']}"
        out_k = f"{c['date']} {c['out_time']}"
        active = [(ok, sm) for (ok, sm) in active if ok > in_k]
        if any(sm == c["symbol"] for _, sm in active):
            continue
        if max_conc <= 0 or len(active) < max_conc:
            active.append((out_k, c["symbol"]))
            yr = c["date"][:4]
            if yr != cur_yr:
                cur_yr = yr
                cur_eq = capital
            eq_use = cur_eq if compound_yearly else capital
            is_long = c["side"] == "LONG"
            qty = max(0, int((eq_use * leverage) // c["entry"]))
            if qty <= 0:
                continue
            gross = round(c["pnl_ps"] * qty, 2)
            fric = round(
                calculate_zerodha_friction(c["entry"], qty, "BUY" if is_long else "SELL")
                + calculate_zerodha_friction(c["exit_px"], qty, "SELL" if is_long else "BUY"),
                2,
            )
            net = round(gross - fric, 2)
            if compound_yearly:
                cur_eq = max(1000.0, cur_eq + net)
            taken += 1
            if net > 0:
                wins += 1
            r_sum += c["r_val"]
            gross_sum += gross
            fric_sum += fric
            net_sum += net
            yr_nets[yr] = yr_nets.get(yr, 0.0) + net
            eq_curve.append(eq_curve[-1] + net)

    peak = eq_curve[0]
    max_dd = 0.0
    for v in eq_curve:
        if v > peak:
            peak = v
        dd = peak - v
        if dd > max_dd:
            max_dd = dd

    pos_yrs = sum(1 for v in yr_nets.values() if v > 0)
    return {
        "taken": taken,
        "wins": wins,
        "win_pct": round(wins / max(1, taken) * 100.0, 1),
        "r_sum": round(r_sum, 2),
        "gross": round(gross_sum, 2),
        "fric": round(fric_sum, 2),
        "net": round(net_sum, 2),
        "max_dd": round(max_dd, 2),
        "pos_years": f"{pos_yrs}/{len(yr_nets)}",
    }


def main() -> None:
    t0 = time.time()
    eng = MicroCacheEngine(SIG_PATH, M1_PATH)

    entry_specs = [
        ("immediate_open", 0.0, 0.0, "ImmediateOpen"),
        ("vrz_band", 0.0, 0.10, "Band 0.00-0.10%"),
        ("vrz_band", 0.10, 0.20, "Band 0.10-0.20%"),
        ("vrz_band", 0.10, 0.30, "Band 0.10-0.30%"),
    ]
    sl_specs = [
        ("extreme", 0.0, "Extreme"),
        ("vrz", 0.25, "VRZ+0.25%"),
        ("vrz", 0.50, "VRZ+0.50%"),
        ("vrz", 1.00, "VRZ+1.00%"),
        ("bo", 0.25, "BO+0.25%"),
        ("bo", 0.50, "BO+0.50%"),
    ]
    tgt_specs = [
        ("r_mult", 2.0, 0.0, "2.0R"),
        ("r_mult", 3.0, 0.0, "3.0R"),
        ("r_mult", 4.0, 0.0, "4.0R"),
        ("fixed_pct", 3.0, 1.0, "Fixed 1.0%"),
        ("fixed_pct", 3.0, 2.0, "Fixed 2.0%"),
        ("fixed_pct", 3.0, 3.0, "Fixed 3.0%"),
        ("swing_prev", 3.0, 0.0, "Swing 0.7-4%"),
    ]
    min_risks = [0.0, 0.50, 0.75]
    min_speeds = [0.0, 0.70, 1.00]
    sides = ["ALL", "SHORT", "LONG"]

    results_constrained: list[dict] = []
    results_all: list[dict] = []
    master_total = len(entry_specs) * len(sl_specs) * len(tgt_specs)
    master_idx = 0

    for emode, vmin, vmax, elbl in entry_specs:
        for slm, slp, sllbl in sl_specs:
            for tm, rr, fp, tlbl in tgt_specs:
                master_idx += 1
                res = eng.recalculate({
                    "from_date": "2016-01-01",
                    "to_date": "2026-12-01",
                    "variant": "pdf_regime",
                    "side": "ALL",
                    "entry_mode": emode,
                    "entry_vrz_min_pct": vmin,
                    "entry_vrz_max_pct": vmax,
                    "sl_mode": slm,
                    "sl_pct": slp,
                    "target_mode": tm,
                    "reward_r": rr,
                    "fixed_target_pct": fp,
                    "swing_min_pct": 0.7,
                    "swing_max_pct": 4.0,
                    "cutoff_time": "14:00",
                    "eod_time": "15:10",
                    "max_concurrent": 0,
                    "compound_yearly": False,
                })
                base_trades = res["trades"]

                for mr in min_risks:
                    for ms in min_speeds:
                        sub_ms = [
                            c for c in base_trades
                            if (mr <= 0 or c["risk_pct"] >= mr) and (ms <= 0 or c["rel_mom"] >= ms)
                        ]
                        for sd in sides:
                            sub = sub_ms if sd == "ALL" else [c for c in sub_ms if c["side"] == sd]
                            metrics = _allocate_slots_fast(sub, capital=100000.0, leverage=4.5, max_conc=1, compound_yearly=True)
                            row = {
                                "side": sd,
                                "variant": "pdf_regime",
                                "entry": elbl,
                                "sl": sllbl,
                                "target": tlbl,
                                "min_risk_pct": mr,
                                "min_speed": ms,
                                "cutoff": "14:00",
                                **metrics,
                            }
                            results_all.append(row)
                            if sd == "ALL":
                                results_constrained.append(row)

                if master_idx % 24 == 0 or master_idx == master_total:
                    print(f"  [Sweep] {master_idx}/{master_total} master runs done ({time.time() - t0:.1f}s) | combos={len(results_all)}", flush=True)

    results_constrained.sort(key=lambda r: r["net"], reverse=True)
    results_all.sort(key=lambda r: r["net"], reverse=True)

    with open(OUT_CSV, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(results_all[0].keys()))
        w.writeheader()
        w.writerows(results_all)

    print(f"\n=== TOP 25 (CONSTRAINED: side=ALL/Both, variant=pdf_regime, cutoff=14:00, max_conc=1 | {len(results_constrained)} combos) ===")
    for i, r in enumerate(results_constrained[:25], start=1):
        print(
            f"{i:2d}. {r['entry']:15s} | {r['sl']:9s} | {r['target']:12s} | Rk>={r['min_risk_pct']:.2f}% Spd>={r['min_speed']:.2f}x | "
            f"T={r['taken']:4d} W={r['win_pct']:4.1f}% R={r['r_sum']:+7.2f}R Net=Rs.{r['net']:11,.2f} DD=Rs.{r['max_dd']:9,.2f} Yrs={r['pos_years']}"
        )

    print(f"\n=== TOP 25 (INCLUDING SHORT/LONG/ALL SPLIT | {len(results_all)} combos) ===")
    for i, r in enumerate(results_all[:25], start=1):
        print(
            f"{i:2d}. {r['side']:5s} | {r['entry']:15s} | {r['sl']:9s} | {r['target']:12s} | Rk>={r['min_risk_pct']:.2f}% Spd>={r['min_speed']:.2f}x | "
            f"T={r['taken']:4d} W={r['win_pct']:4.1f}% R={r['r_sum']:+7.2f}R Net=Rs.{r['net']:11,.2f} DD=Rs.{r['max_dd']:9,.2f} Yrs={r['pos_years']}"
        )
    print(f"\nSaved {len(results_all)} rows -> {OUT_CSV} ({time.time() - t0:.1f}s)")


if __name__ == "__main__":
    main()
