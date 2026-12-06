"""10+ Year (2016-2026) Backtest & Monthly-Reset Compounded Zerodha/FY-Tax Simulator."""

from __future__ import annotations

import argparse
import csv
import math
import time
from collections import defaultdict, deque
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path

from data_loader import list_available_symbols, load_symbol_5m_candles
from execution import ExecutionConfig, IntradayTradeExecutor, TradeOutcome, compute_trade_plan
from htf_sr import Candle, HTFSREngine, HTFSRConfig, SRState
from ttf_reversal import TTFConfig, TTFReversalEngine


def calculate_order_friction(price: float, quantity: int, order_side: str) -> float:
    """Zerodha MIS exact statutory taxes, exchange fees, and brokerage."""
    turnover = price * quantity
    brokerage = min(20.0, 0.0003 * turnover)
    exchange_charges = 0.0000297 * turnover
    sebi_charges = 0.000001 * turnover
    gst = 0.18 * (brokerage + exchange_charges + sebi_charges)
    stamp_duty = (0.00003 * turnover) if order_side == "BUY" else 0.0
    stt = (0.00025 * turnover) if order_side == "SELL" else 0.0
    return brokerage + exchange_charges + sebi_charges + gst + stamp_duty + stt


def get_financial_year(d: date) -> str:
    y = d.year
    if d.month >= 4:
        return f"FY {y}-{str(y + 1)[-2:]}"
    return f"FY {y - 1}-{str(y)[-2:]}"


def _run_symbol_multiyear(
    task: tuple[str, str, list[int], int | None, bool, float, float, str]
) -> tuple[str, list[dict[str, object]], str | None]:
    (
        sym,
        data_root,
        years,
        max_lookback_days,
        require_full_htf,
        entry_offset_pct,
        sl_offset_pct,
        eod_time,
    ) = task
    try:
        candles = load_symbol_5m_candles(
            data_root=data_root,
            symbol=sym,
            years=years,
        )
        if not candles:
            return (sym, [], None)

        by_day: dict[date, list[Candle]] = defaultdict(list)
        for c in candles:
            by_day[c.timestamp.date()].append(c)

        ordered_days = sorted(by_day.keys())
        htf_engine = HTFSREngine(config=HTFSRConfig(max_window_days=max_lookback_days))
        ttf_cfg = TTFConfig(require_full_htf_levels=require_full_htf)
        exec_cfg = ExecutionConfig(entry_offset_pct=entry_offset_pct, sl_offset_pct=sl_offset_pct)

        recent_5m: list[Candle] = []
        daily_turnovers: list[float] = []
        daily_avg_bar_vols: list[float] = []
        last_c: Candle | None = None
        rows: list[dict[str, object]] = []

        for idx_d, d in enumerate(ordered_days):
            day_candles = by_day[d]
            # Require at least 20 trading days of warmup before evaluating trades
            if idx_d >= 20:
                to_20d_cr = sum(daily_turnovers[-20:]) / len(daily_turnovers[-20:]) / 1e7
                avg_bar_vol_10d = sum(daily_avg_bar_vols[-10:]) / len(daily_avg_bar_vols[-10:])
                htf_eod = htf_engine._compute_state(as_of=last_c.timestamp + timedelta(minutes=5)) if last_c else SRState(as_of=day_candles[0].timestamp)

                ttf = TTFReversalEngine(htf_levels=htf_eod, config=ttf_cfg)
                if recent_5m:
                    ttf.seed_history(recent_5m[-150:])
                day_ttf_states = ttf.process_day(day_candles)

                chosen_sig = None
                chosen_plan = None
                for st in day_ttf_states:
                    for sig in st.new_signals:
                        if sig.reversal_time.strftime("%H:%M") >= eod_time:
                            continue
                        plan, _ = compute_trade_plan(sym, sig, exec_cfg)
                        if plan is not None:
                            chosen_sig = sig
                            chosen_plan = plan
                            break
                    if chosen_plan is not None:
                        break

                if chosen_sig is not None and chosen_plan is not None:
                    ex = IntradayTradeExecutor(chosen_plan)
                    rec = None
                    intraday_bars = [c for c in day_candles if c.timestamp.strftime("%H:%M") < eod_time]
                    for c in intraday_bars:
                        if c.timestamp <= chosen_sig.reversal_time:
                            continue
                        rec = ex.on_candle(c)
                        if rec is not None:
                            break
                    if rec is None:
                        eod_bar = intraday_bars[-1] if intraday_bars else day_candles[-1]
                        rec = ex.close_eod(eod_bar)

                    if rec.outcome != TradeOutcome.UNFILLED and rec.entry_time and rec.exit_time and rec.exit_price is not None:
                        rev_vol = next((c.volume for c in day_candles if c.timestamp == chosen_sig.reversal_time), 0.0)
                        rvol = (rev_vol / avg_bar_vol_10d) if avg_bar_vol_10d > 0 else 0.0
                        sl_dist = abs(chosen_plan.entry_price - chosen_plan.sl_price)
                        sl_pct = sl_dist / chosen_plan.entry_price if chosen_plan.entry_price > 0 else 0.0
                        rr = abs(chosen_plan.target_price - chosen_plan.entry_price) / sl_dist if sl_dist > 0 else 0.0
                        rows.append({
                            "Symbol": sym,
                            "Date": d.strftime("%Y-%m-%d"),
                            "Scenario": chosen_plan.scenario.value,
                            "Direction": chosen_plan.direction,
                            "Rev_HHMM": chosen_plan.reversal_time.strftime("%H:%M"),
                            "Entry_Price": round(chosen_plan.entry_price, 4),
                            "Exit_Price": round(rec.exit_price, 4),
                            "Entry_Epoch": int(rec.entry_time.timestamp()),
                            "Exit_Epoch": int(rec.exit_time.timestamp()),
                            "Outcome": rec.outcome.value,
                            "PnL_Pts": round(rec.pnl_points, 4),
                            "TO_20D_Cr": round(to_20d_cr, 2),
                            "RVol": round(rvol, 2),
                            "SL_Pct": round(sl_pct, 6),
                            "RR": round(rr, 4),
                            "Is_Amb": 1 if rec.note in ("same_bar_entry_and_sl", "same_bar_target_and_sl") else 0,
                        })

            for c in day_candles:
                htf_engine.resampler.update(c)
                last_c = c
            if day_candles:
                daily_turnovers.append(sum(c.close * c.volume for c in day_candles))
                daily_avg_bar_vols.append(sum(c.volume for c in day_candles) / len(day_candles))
            recent_5m.extend(day_candles)
            if len(recent_5m) > 150:
                recent_5m = recent_5m[-150:]

        return (sym, rows, None)
    except Exception as exc:
        return (sym, [], str(exc))


def simulate_monthly_reset_compounded(
    rows: list[dict[str, object]],
    variant_name: str,
    rank_key: str = "RR",
    capital_per_month: float = 100_000.0,
    leverage: float = 4.5,
    tax_rate: float = 0.30,
) -> dict[str, object]:
    """Compound daily within each month, reset capital to Rs.1L every month, deduct Zerodha friction per trade & 30% FY tax."""
    # Tag Rule 1 (H2H / L2L on TD-1 -> TD) on full rows first
    all_dates = sorted({str(r["Date"]) for r in rows})
    date_to_idx = {d: i for i, d in enumerate(all_dates)}
    by_sym_td: dict[tuple[str, int], str] = {}
    for r in rows:
        by_sym_td[(str(r["Symbol"]), date_to_idx[str(r["Date"])])] = str(r["Direction"])

    elig: list[dict[str, object]] = []
    for r in rows:
        sym = str(r["Symbol"])
        d_str = str(r["Date"])
        td = date_to_idx[d_str]
        cur_dir = str(r["Direction"])
        prev_dir = by_sym_td.get((sym, td - 1))
        r1_tag = ("H2H" if cur_dir == "SHORT" else "L2L") if prev_dir == cur_dir else ""

        if variant_name == "A":
            ok = (
                float(r["SL_Pct"]) >= 0.0022
                and float(r["RVol"]) >= 1.25
                and float(r["TO_20D_Cr"]) >= 40.0
                and str(r["Rev_HHMM"]) >= "09:25"
                and str(r["Scenario"]) != "scenario_1"
            )
        elif variant_name == "B":
            ok = (
                float(r["SL_Pct"]) >= 0.0025
                and float(r["RVol"]) >= 1.50
                and float(r["TO_20D_Cr"]) >= 50.0
                and str(r["Rev_HHMM"]) >= "09:25"
                and str(r["Scenario"]) != "scenario_1"
                and r1_tag != "L2L"
            )
        else:
            ok = True
        if ok:
            elig.append(r)

    # Sort chronologically by Entry_Epoch asc, rank_key desc, Symbol asc
    elig.sort(key=lambda r: (int(r["Entry_Epoch"]), -float(r[rank_key]), str(r["Symbol"])))

    # Group by month for monthly capital reset, with 1-slot lock & daily compounding within month
    by_month: dict[str, list[dict[str, object]]] = defaultdict(list)
    for r in elig:
        by_month[str(r["Date"])[:7]].append(r)

    fy_stats: dict[str, dict[str, float]] = defaultdict(lambda: {
        "trades": 0, "wins": 0, "losses": 0, "eods": 0, "amb": 0,
        "gross_pnl": 0.0, "friction": 0.0, "net_pre_tax": 0.0,
    })

    total_trades = total_wins = total_losses = total_eods = total_amb = 0
    total_gross = total_friction = total_net_pre_tax = total_tax = 0.0

    for ym in sorted(by_month.keys()):
        month_rows = by_month[ym]
        # Daily compounding within the month: equity updates at end of each trading day
        eq = capital_per_month
        lock_until = -1
        by_day: dict[str, list[dict[str, object]]] = defaultdict(list)
        for r in month_rows:
            by_day[str(r["Date"])].append(r)

        for d_str in sorted(by_day.keys()):
            d_obj = datetime.strptime(d_str, "%Y-%m-%d").date()
            fy = get_financial_year(d_obj)
            day_notional = max(0.0, eq * leverage)
            day_net_rs = 0.0
            for r in by_day[d_str]:
                t_in = int(r["Entry_Epoch"])
                t_out = int(r["Exit_Epoch"])
                if t_in < lock_until:
                    continue
                entry_px = float(r["Entry_Price"])
                exit_px = float(r["Exit_Price"])
                qty = int(math.floor(day_notional / entry_px)) if entry_px > 0 else 0
                if qty <= 0:
                    continue

                lock_until = t_out + 60
                gross_rs = qty * float(r["PnL_Pts"])
                if str(r["Direction"]) == "LONG":
                    fric = calculate_order_friction(entry_px, qty, "BUY") + calculate_order_friction(exit_px, qty, "SELL")
                else:
                    fric = calculate_order_friction(entry_px, qty, "SELL") + calculate_order_friction(exit_px, qty, "BUY")
                net_rs = gross_rs - fric
                day_net_rs += net_rs

                out = str(r["Outcome"])
                total_trades += 1
                fy_stats[fy]["trades"] += 1
                if out == "WIN":
                    total_wins += 1
                    fy_stats[fy]["wins"] += 1
                elif out == "LOSS":
                    total_losses += 1
                    fy_stats[fy]["losses"] += 1
                else:
                    total_eods += 1
                    fy_stats[fy]["eods"] += 1
                if int(r["Is_Amb"]) == 1:
                    total_amb += 1
                    fy_stats[fy]["amb"] += 1

                total_gross += gross_rs
                total_friction += fric
                total_net_pre_tax += net_rs
                fy_stats[fy]["gross_pnl"] += gross_rs
                fy_stats[fy]["friction"] += fric
                fy_stats[fy]["net_pre_tax"] += net_rs

            eq += day_net_rs

    fy_rows = []
    for fy in sorted(fy_stats.keys()):
        s = fy_stats[fy]
        tax = max(0.0, s["net_pre_tax"] * tax_rate)
        post_tax = s["net_pre_tax"] - tax
        total_tax += tax
        fy_rows.append({
            "FY": fy,
            "Trades": int(s["trades"]),
            "W": int(s["wins"]),
            "L": int(s["losses"]),
            "EOD": int(s["eods"]),
            "AMB": int(s["amb"]),
            "Gross_INR": s["gross_pnl"],
            "Friction_INR": s["friction"],
            "PreTax_INR": s["net_pre_tax"],
            "Tax_30_INR": tax,
            "PostTax_INR": post_tax,
        })

    return {
        "trades": total_trades,
        "wins": total_wins,
        "losses": total_losses,
        "eods": total_eods,
        "amb": total_amb,
        "gross_rs": total_gross,
        "friction_rs": total_friction,
        "pre_tax_rs": total_net_pre_tax,
        "tax_rs": total_tax,
        "post_tax_rs": total_net_pre_tax - total_tax,
        "fy_rows": fy_rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="10+ Year Backtest & Monthly-Reset Compounded Zerodha/FY-Tax Simulator.")
    parser.add_argument("--data-root", default=r"C:\Guna\Antigravity\Algo-2\Data")
    parser.add_argument("--start-year", type=int, default=2016)
    parser.add_argument("--end-year", type=int, default=2026)
    parser.add_argument("--eod-time", default="15:10")
    parser.add_argument("--capital", type=float, default=100000.0)
    parser.add_argument("--leverage", type=float, default=4.5)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--out-csv", default=r"output\trade_ledger_10y_2016_2026.csv")
    args = parser.parse_args()

    t0 = time.perf_counter()
    years = list(range(args.start_year, args.end_year + 1))
    symbols = list_available_symbols(args.data_root)
    tasks = [
        (sym, args.data_root, years, None, True, 0.001, 0.001, args.eod_time)
        for sym in symbols
    ]

    all_rows: list[dict[str, object]] = []
    errors = 0
    done = 0
    total = len(tasks)
    print(f"Starting 10+ year simulation ({args.start_year}-{args.end_year}) across {total} symbols (EOD={args.eod_time})...", flush=True)
    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(_run_symbol_multiyear, t) for t in tasks]
        for fut in as_completed(futures):
            sym, rows, err = fut.result()
            done += 1
            if err is not None:
                errors += 1
            else:
                all_rows.extend(rows)
            elapsed = time.perf_counter() - t0
            rate = done / elapsed if elapsed > 0 else 0.0
            eta_s = (total - done) / rate if rate > 0 else 0.0
            eta_m, eta_rem = divmod(int(eta_s), 60)
            bar_w = 24
            filled_w = int(bar_w * done / total)
            bar = "#" * filled_w + "-" * (bar_w - filled_w)
            print(f"  [{bar}] {done}/{total} ({done/total*100:.1f}%) | {sym} | {elapsed:.1f}s | ETA {eta_m}m{eta_rem:02d}s | rows={len(all_rows)}", flush=True)

    all_rows.sort(key=lambda r: (str(r["Date"]), int(r["Entry_Epoch"]), str(r["Symbol"])))
    out_csv = Path(args.out_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    if all_rows:
        with out_csv.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(all_rows[0].keys()))
            writer.writeheader()
            writer.writerows(all_rows)
    print(f"\nSaved {len(all_rows)} filled trades to {out_csv.resolve()} (errors={errors})", flush=True)

    for label, var_name, rank_key in [
        ("Control (Unfiltered + 1-Slot, Rank RR)", "none", "RR"),
        ("Exp 1: Var A (Moderate) + 1-Slot (Rank RR)", "A", "RR"),
        ("Exp 2: Var B (Strict) + 1-Slot (Rank RR)", "B", "RR"),
        ("Exp 2: Var B (Strict) + 1-Slot (Rank RVol)", "B", "RVol"),
    ]:
        res = simulate_monthly_reset_compounded(all_rows, var_name, rank_key, args.capital, args.leverage)
        wr = (res["wins"] / res["trades"] * 100.0) if res["trades"] else 0.0
        print(f"\n=========================================================================")
        print(f"{label}")
        print(f"  Trades={res['trades']} (W={res['wins']}, L={res['losses']}, EOD={res['eods']}, WR={wr:.1f}%, AMB={res['amb']})")
        print(f"  Gross=Rs.{res['gross_rs']:+,.0f} | Zerodha Friction=Rs.{res['friction_rs']:,.0f} | Pre-Tax=Rs.{res['pre_tax_rs']:+,.0f} | 30% FY Tax=Rs.{res['tax_rs']:,.0f} | Net Post-Tax=Rs.{res['post_tax_rs']:+,.0f}")
        print("  --- Financial Year Summary ---")
        for fy in res["fy_rows"]:
            fwr = (fy["W"] / fy["Trades"] * 100.0) if fy["Trades"] else 0.0
            print(f"  {fy['FY']} | Trades={fy['Trades']:4d} (WR={fwr:4.1f}%) | Gross={fy['Gross_INR']:+9,.0f} | Fric={fy['Friction_INR']:7,.0f} | PreTax={fy['PreTax_INR']:+9,.0f} | Tax30%={fy['Tax_30_INR']:8,.0f} | PostTax={fy['PostTax_INR']:+9,.0f}")


if __name__ == "__main__":
    main()
