"""CLI runner for the FVG + Liquidity + Break of Structure (BOS) strategy."""

from __future__ import annotations

import argparse
import csv
import math
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, datetime
from pathlib import Path

from data_loader.csv_loader import list_available_symbols, load_symbol_5m_candles
from fvg_liq_bos import FvgLiqBosConfig, FvgLiqBosEngine, FvgLiqBosTrade, compute_fvg_metrics


def _run_symbol_task(
    sym: str,
    data_root: str,
    years_needed: list[int],
    warmup_start_str: str,
    end_str: str,
    eval_start: date,
    cfg: FvgLiqBosConfig,
) -> tuple[list[FvgLiqBosTrade], int, int, int, bool]:
    try:
        candles = load_symbol_5m_candles(
            data_root=data_root,
            symbol=sym,
            years=years_needed,
            start=warmup_start_str,
            end=f"{end_str} 23:59:59",
        )
    except FileNotFoundError:
        return [], 0, 0, 0, True
    if not candles:
        return [], 0, 0, 0, False

    engine = FvgLiqBosEngine(symbol=sym, config=cfg)
    trades = engine.run(candles, eval_start_date=eval_start)
    return trades, engine.total_fvgs, engine.total_bos_armed, engine.total_signals, False


def _simulate_slots(
    trades: list[FvgLiqBosTrade],
    capital: float,
    leverage: float,
    max_slots: int,
) -> tuple[list[dict], float, float]:
    """Chronological slot allocation with fixed capital & leverage."""
    ordered = sorted(trades, key=lambda t: (t.entry_time, t.symbol))
    buying_power = capital * leverage
    active_exits: list[datetime] = []
    rows: list[dict] = []
    total_net_rs = 0.0
    peak_eq = capital
    cur_eq = capital
    max_dd_rs = 0.0

    slot_div = max_slots if max_slots > 0 else 1
    per_slot_bp = buying_power / slot_div

    for t in ordered:
        active_exits = [ex for ex in active_exits if ex > t.entry_time]
        if max_slots > 0 and len(active_exits) >= max_slots:
            continue
        qty = math.floor(per_slot_bp / t.entry_price) if t.entry_price > 0 else 0
        if qty <= 0:
            continue

        if max_slots > 0:
            active_exits.append(t.exit_time)

        pnl_pts = (t.exit_price - t.entry_price) if t.side == "LONG" else (t.entry_price - t.exit_price)
        pnl_rs = qty * pnl_pts
        total_net_rs += pnl_rs
        cur_eq += pnl_rs
        if cur_eq > peak_eq:
            peak_eq = cur_eq
        dd = peak_eq - cur_eq
        if dd > max_dd_rs:
            max_dd_rs = dd

        rows.append(
            {
                "Symbol": t.symbol,
                "Side": t.side,
                "FVG_Time": t.fvg_time.strftime("%Y-%m-%d %H:%M"),
                "BOS_Time": t.bos_time.strftime("%Y-%m-%d %H:%M") if t.bos_time else "",
                "Confirm_Time": t.confirm_time.strftime("%Y-%m-%d %H:%M"),
                "Entry_Time": t.entry_time.strftime("%Y-%m-%d %H:%M"),
                "Exit_Time": t.exit_time.strftime("%Y-%m-%d %H:%M"),
                "FVG_Low": round(t.fvg_low, 2),
                "FVG_High": round(t.fvg_high, 2),
                "Liq_Level": round(t.liq_level, 2),
                "BOS_Level": round(t.bos_level, 2),
                "Entry_Price": round(t.entry_price, 2),
                "Initial_SL": round(t.initial_sl, 2),
                "Target_Price": round(t.target_price, 2),
                "Exit_Price": round(t.exit_price, 2),
                "SL_Pct": round(t.sl_pct, 3),
                "BE_Triggered": t.be_triggered,
                "Exit_Reason": t.exit_reason,
                "PnL_Pct": round(t.pnl_pct, 3),
                "R_Multiple": round(t.r_multiple, 3),
                "Qty": qty,
                "PnL_Rs": round(pnl_rs, 2),
            }
        )

    return rows, total_net_rs, max_dd_rs


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Backtest FVG + Liquidity + BOS intraday strategy.")
    p.add_argument("--data-root", default="Data", help="Root folder containing nifty_total_market_5m_YYYY dirs")
    p.add_argument("--symbols", nargs="*", default=None, help="Symbols to run (default: all available)")
    p.add_argument("--max-symbols", type=int, default=None, help="Limit number of symbols for quick runs")
    p.add_argument("--warmup-start", default="2025-12-01", help="Warmup load start date (YYYY-MM-DD)")
    p.add_argument("--start", default="2026-01-01", help="Evaluation start date (YYYY-MM-DD)")
    p.add_argument("--end", default="2026-03-31", help="Evaluation end date (YYYY-MM-DD)")
    p.add_argument("--out-csv", default="output/fvg_liq_bos_ledger.csv", help="Output CSV ledger path")
    p.add_argument("--workers", type=int, default=4, help="Parallel worker processes")

    # Strategy parameters (Rule 1: every rule configurable)
    p.add_argument("--fvg-tf", choices=["5m", "15m"], default="15m")
    p.add_argument("--confirm-tf", choices=["5m", "15m"], default="15m")
    p.add_argument("--direction", choices=["both", "long", "short"], default="both")
    p.add_argument("--min-fvg-pct", type=float, default=0.0005)
    p.add_argument("--min-impulse-body-pct", type=float, default=0.0010)
    p.add_argument("--max-fvg-age-bars", type=int, default=40)
    p.add_argument("--allow-overnight-fvg", action="store_true")
    p.add_argument("--liq-pivot-left", type=int, default=1)
    p.add_argument("--liq-pivot-right", type=int, default=1)
    p.add_argument("--no-liq-bos-filter", action="store_true", help="Disable LIQ+BOS requirement (raw FVG ablation)")
    p.add_argument("--sl-buffer-pct", type=float, default=0.0005)
    p.add_argument("--min-sl-pct", type=float, default=0.0015)
    p.add_argument("--max-sl-pct", type=float, default=0.0250)
    p.add_argument("--target-rr", type=float, default=3.0)
    p.add_argument("--be-trigger-rr", type=float, default=1.5)
    p.add_argument("--eod-time", default="15:10")
    p.add_argument("--no-new-entry-after", default="14:45")
    p.add_argument("--min-entry-price", type=float, default=100.0)

    # Capital & slot sizing
    p.add_argument("--capital", type=float, default=100000.0)
    p.add_argument("--leverage", type=float, default=4.5)
    p.add_argument("--max-slots", type=int, default=5)
    return p.parse_args()


def main() -> None:
    args = _parse_args()
    warmup_start = date.fromisoformat(args.warmup_start)
    eval_start = date.fromisoformat(args.start)
    eval_end = date.fromisoformat(args.end)
    years_needed = list(range(warmup_start.year, eval_end.year + 1))

    if args.symbols:
        symbols = [s.strip().upper() for s in args.symbols]
    else:
        symbols = list_available_symbols(args.data_root)
    if args.max_symbols:
        symbols = symbols[: args.max_symbols]

    cfg = FvgLiqBosConfig(
        fvg_tf=args.fvg_tf,
        confirm_tf=args.confirm_tf,
        direction=args.direction,
        min_fvg_pct=args.min_fvg_pct,
        min_impulse_body_pct=args.min_impulse_body_pct,
        max_fvg_age_bars=args.max_fvg_age_bars,
        allow_overnight_fvg=args.allow_overnight_fvg,
        liq_pivot_left=args.liq_pivot_left,
        liq_pivot_right=args.liq_pivot_right,
        require_liq_and_bos=not args.no_liq_bos_filter,
        sl_buffer_pct=args.sl_buffer_pct,
        min_sl_pct=args.min_sl_pct,
        max_sl_pct=args.max_sl_pct,
        target_rr=args.target_rr,
        be_trigger_rr=args.be_trigger_rr,
        eod_time=args.eod_time,
        no_new_entry_after=args.no_new_entry_after,
        min_entry_price=args.min_entry_price,
    )

    print(
        f"Running FVG+LIQ+BOS | fvg_tf={cfg.fvg_tf} confirm_tf={cfg.confirm_tf} "
        f"liq_bos={cfg.require_liq_and_bos} RR=1:{cfg.target_rr} BE=1:{cfg.be_trigger_rr} | "
        f"{len(symbols)} symbols ({args.start} -> {args.end})"
    )

    all_trades: list[FvgLiqBosTrade] = []
    tot_fvgs = 0
    tot_bos = 0
    tot_sigs = 0
    done = 0

    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {
            pool.submit(
                _run_symbol_task,
                sym,
                args.data_root,
                years_needed,
                args.warmup_start,
                args.end,
                eval_start,
                cfg,
            ): sym
            for sym in symbols
        }
        for fut in as_completed(futs):
            done += 1
            trades, nf, nb, ns, _ = fut.result()
            all_trades.extend(trades)
            tot_fvgs += nf
            tot_bos += nb
            tot_sigs += ns
            if done % 100 == 0 or done == len(symbols):
                print(f"  Progress: {done}/{len(symbols)} symbols | Trades so far: {len(all_trades)}")

    m = compute_fvg_metrics(all_trades)
    slot_rows, net_rs, max_dd_rs = _simulate_slots(all_trades, args.capital, args.leverage, args.max_slots)

    out_path = Path(args.out_csv)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if slot_rows:
        with out_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(slot_rows[0].keys()))
            writer.writeheader()
            writer.writerows(slot_rows)

    print("\n=== Unconstrained Signal & Trade Metrics ===")
    print(f"  FVGs detected : {tot_fvgs}")
    print(f"  BOS armed     : {tot_bos}")
    print(f"  Confirm sigs  : {tot_sigs}")
    print(
        f"  Trades        : {m['trades']} (W:{m['wins']} | L:{m['losses']} | BE:{m['be']} | EOD:{m['eod']})"
    )
    print(f"  Target WinRate: {m['win_rate_pct']:.2f}%")
    print(f"  Sum PnL %     : {m['sum_pnl_pct']:+.2f}% | Avg PnL %: {m['avg_pnl_pct']:+.4f}%")
    print(f"  Sum R         : {m['sum_r']:+.2f}R | Avg R: {m['avg_r']:+.4f}R | PF: {m['profit_factor']:.2f}")

    slot_label = f"{args.max_slots}-Slot" if args.max_slots > 0 else "Unconstrained"
    print(f"\n=== Portfolio Simulation ({slot_label}, Capital ₹{args.capital:,.0f}, {args.leverage}x) ===")
    print(f"  Executed      : {len(slot_rows)} trades")
    print(f"  Net PnL (Rs)  : Rs {net_rs:+,.2f} ({(net_rs / args.capital) * 100.0:+.2f}% ROI)")
    print(f"  Max DD (Rs)   : Rs {max_dd_rs:,.2f} ({(max_dd_rs / args.capital) * 100.0:.2f}%)")
    print(f"  Saved CSV     : {out_path}")


if __name__ == "__main__":
    main()
