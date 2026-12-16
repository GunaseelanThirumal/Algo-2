"""CLI runner for the pure SSRN-5851462 BOF (Breakout Failure) strategy."""

from __future__ import annotations

import argparse
import csv
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
from datetime import date
from pathlib import Path

from bof_pure import BOFPureConfig, BOFPureEngine, BOFPureTrade, compute_bof_metrics
from data_loader.csv_loader import list_available_symbols, load_symbol_5m_candles


def _run_symbol_task(
    sym: str,
    data_root: str,
    years_needed: list[int],
    warmup_start_str: str,
    end_str: str,
    eval_start: date,
    cfg: BOFPureConfig,
) -> tuple[list[BOFPureTrade], int, int, bool]:
    try:
        candles = load_symbol_5m_candles(
            data_root=data_root,
            symbol=sym,
            years=years_needed,
            start=warmup_start_str,
            end=f"{end_str} 23:59:59",
        )
    except FileNotFoundError:
        return [], 0, 0, True
    if not candles:
        return [], 0, 0, False
    engine = BOFPureEngine(symbol=sym, config=cfg)
    trades = engine.run(candles, eval_start_date=eval_start)
    return trades, engine.total_breakouts, len(engine.signals), False


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Run pure SSRN-5851462 BOF (VRZ + Breakout Failure) backtest."
    )
    p.add_argument("--data-root", default="Data", help="Root folder containing nifty_total_market_5m_YYYY dirs")
    p.add_argument("--symbols", nargs="*", default=None, help="Symbols to run (default: all available)")
    p.add_argument("--max-symbols", type=int, default=None, help="Limit number of symbols for quick runs")
    p.add_argument("--warmup-start", default="2025-12-01", help="Warmup load start date (YYYY-MM-DD)")
    p.add_argument("--start", default="2026-01-01", help="Evaluation start date (YYYY-MM-DD)")
    p.add_argument("--end", default="2026-03-31", help="Evaluation end date (YYYY-MM-DD)")
    p.add_argument("--out-csv", default="output/bof_pure_ledger.csv", help="Output CSV ledger path")

    # VRZ rules
    p.add_argument("--vrz-fractal-depth", type=int, default=2)
    p.add_argument("--vrz-non-strict", action="store_true", help="Allow <= / >= instead of strict < / >")
    p.add_argument("--vrz-zone-mode", choices=["pivot_pair", "middle_candle", "pct_band", "multi_pivot"], default="pivot_pair")
    p.add_argument("--vrz-pool-size", type=int, default=3)
    p.add_argument("--vrz-min-pivot-spacing-pct", type=float, default=None)
    p.add_argument("--vrz-alternate-pivots", action="store_true")
    p.add_argument("--vrz-keep-intraday-additions", action="store_true")
    p.add_argument("--vrz-pair-within-pool", action="store_true")
    p.add_argument("--uncrossed-vrz-mode", choices=["none", "close", "wick"], default="none")
    p.add_argument("--vrz-band-pct", type=float, default=0.001)
    p.add_argument("--no-partial-eod-bar", action="store_true")
    p.add_argument("--exclude-evening-sessions", action="store_true")

    # Breakout & failure rules
    p.add_argument("--allow-non-fresh-breakout", action="store_true")
    p.add_argument("--min-bars-inside-before-bo", type=int, default=1)
    p.add_argument("--no-cross-day-inside-lookback", action="store_true")
    p.add_argument("--require-bo-close-beyond-prev-extreme", action="store_true")
    p.add_argument("--allow-outside-opposite-vrz", action="store_true")
    p.add_argument("--no-structure-break", action="store_true")
    p.add_argument("--require-fail-no-beyond-bo-extreme", action="store_true")
    p.add_argument("--require-third-candle-confirm", action="store_true")
    p.add_argument("--require-third-candle-no-vrz-touch", action="store_true")

    # Optional candle quality & BEM filters
    p.add_argument("--require-bof-candle-color", action="store_true")
    p.add_argument("--max-bof-wick-ratio", type=float, default=None)
    p.add_argument("--min-bof-body-ratio", type=float, default=None)
    p.add_argument("--max-breakout-wick-ratio", type=float, default=None)
    p.add_argument("--min-breakout-body-ratio", type=float, default=None)
    p.add_argument("--max-bem-pct", type=float, default=None)
    p.add_argument("--max-bem-vrz-ratio", type=float, default=None)
    p.add_argument("--max-breakout-range-pct", type=float, default=None)
    p.add_argument("--max-failure-range-pct", type=float, default=None)

    # Overtrading & Regime rules
    p.add_argument("--max-bof-per-vrz-side", type=int, default=1)
    p.add_argument("--block-rebreak-after-failed-bof-same-day", action="store_true")
    p.add_argument("--max-line-crosses-today", type=int, default=None)
    p.add_argument("--max-prior-bars-outside-today", type=int, default=None)
    p.add_argument("--max-prior-excursion-target-ratio", type=float, default=None)
    p.add_argument("--max-opening-gap-outside-vrz-pct", type=float, default=None)
    p.add_argument("--max-opening-gap-pct", type=float, default=None)
    p.add_argument("--approach-min-ratio", type=float, default=None)
    p.add_argument("--max-opposite-spike-pct", type=float, default=None)
    p.add_argument("--regime-filter", choices=["none", "swing_structure"], default="none")

    # Execution, Risk, Reward & Session rules
    p.add_argument("--execution-mode", choices=["candle", "vrz_offset"], default="candle")
    p.add_argument("--entry-offset-pct", type=float, default=0.001)
    p.add_argument("--sl-offset-pct", type=float, default=0.001)
    p.add_argument(
        "--target-mode",
        choices=["fixed_r", "fixed_pct", "prev_pivot", "swing_5m_zigzag", "swing_5m_atr_fractal"],
        default="fixed_r",
    )
    p.add_argument("--target-pct", type=float, default=None)
    p.add_argument("--min-target-pct", type=float, default=0.005)
    p.add_argument("--swing-atr-period", type=int, default=14)
    p.add_argument("--swing-zigzag-atr-mult", type=float, default=2.0)
    p.add_argument("--swing-zigzag-min-pct", type=float, default=0.0)
    p.add_argument("--swing-fractal-depth", type=int, default=4)
    p.add_argument("--swing-fractal-atr-mult", type=float, default=1.0)
    p.add_argument("--swing-pool-size", type=int, default=6)
    p.add_argument("--min-vrz-width-pct", type=float, default=None)
    p.add_argument("--max-entry-wait-bars", type=int, default=None)
    p.add_argument("--max-pre-entry-target-progress", type=float, default=None)
    p.add_argument("--entry-fill-mode", choices=["next_open", "failure_close"], default="next_open")
    p.add_argument("--sl-anchor", choices=["failure_candle", "two_bar_extreme"], default="failure_candle")
    p.add_argument("--sl-buffer-pct", type=float, default=0.0)
    p.add_argument("--reward-r-multiple", type=float, default=3.0)
    p.add_argument("--fixed-money-risk", type=float, default=1000.0)
    p.add_argument("--max-capital", type=float, default=None)
    p.add_argument("--leverage", type=float, default=1.0)
    p.add_argument("--allow-multiple-open-positions", action="store_true")
    p.add_argument("--eod-time", default="15:10", help="IST cutoff HH:MM (default: 15:10)")
    p.add_argument("--min-entry-price", type=float, default=0.0)
    p.add_argument("--record-diagnostics", action="store_true")
    p.add_argument("--workers", type=int, default=1, help="Parallel worker processes (default: 1)")
    return p.parse_args()


def _build_config(args: argparse.Namespace) -> BOFPureConfig:
    return BOFPureConfig(
        vrz_fractal_depth=args.vrz_fractal_depth,
        vrz_strict_inequality=not args.vrz_non_strict,
        vrz_zone_mode=args.vrz_zone_mode,
        vrz_pool_size=args.vrz_pool_size,
        vrz_min_pivot_spacing_pct=args.vrz_min_pivot_spacing_pct,
        vrz_alternate_pivots=args.vrz_alternate_pivots,
        vrz_keep_intraday_additions=args.vrz_keep_intraday_additions,
        vrz_pair_within_pool_only=args.vrz_pair_within_pool,
        uncrossed_vrz_mode=args.uncrossed_vrz_mode,
        vrz_band_pct=args.vrz_band_pct,
        include_partial_eod_bar=not args.no_partial_eod_bar,
        exclude_evening_sessions=args.exclude_evening_sessions,
        require_fresh_breakout=not args.allow_non_fresh_breakout,
        min_bars_inside_before_bo=args.min_bars_inside_before_bo,
        cross_day_inside_lookback=not args.no_cross_day_inside_lookback,
        require_bo_close_beyond_prev_extreme=args.require_bo_close_beyond_prev_extreme,
        require_strict_inside_vrz=not args.allow_outside_opposite_vrz,
        require_structure_break=not args.no_structure_break,
        require_fail_no_beyond_bo_extreme=args.require_fail_no_beyond_bo_extreme,
        require_third_candle_confirm=args.require_third_candle_confirm,
        require_third_candle_no_vrz_touch=args.require_third_candle_no_vrz_touch,
        require_bof_candle_color=args.require_bof_candle_color,
        max_bof_wick_ratio=args.max_bof_wick_ratio,
        min_bof_body_ratio=args.min_bof_body_ratio,
        max_breakout_wick_ratio=args.max_breakout_wick_ratio,
        min_breakout_body_ratio=args.min_breakout_body_ratio,
        max_bem_pct=args.max_bem_pct,
        max_bem_vrz_ratio=args.max_bem_vrz_ratio,
        max_breakout_range_pct=args.max_breakout_range_pct,
        max_failure_range_pct=args.max_failure_range_pct,
        max_bof_per_vrz_side=args.max_bof_per_vrz_side,
        block_rebreak_after_failed_bof_same_day=args.block_rebreak_after_failed_bof_same_day,
        max_line_crosses_today=args.max_line_crosses_today,
        max_prior_bars_outside_today=args.max_prior_bars_outside_today,
        max_prior_excursion_target_ratio=args.max_prior_excursion_target_ratio,
        max_opening_gap_outside_vrz_pct=args.max_opening_gap_outside_vrz_pct,
        max_opening_gap_pct=args.max_opening_gap_pct,
        approach_min_ratio=args.approach_min_ratio,
        max_opposite_spike_pct=args.max_opposite_spike_pct,
        regime_filter=args.regime_filter,
        execution_mode=args.execution_mode,
        entry_offset_pct=args.entry_offset_pct,
        sl_offset_pct=args.sl_offset_pct,
        target_mode=args.target_mode,
        target_pct=args.target_pct,
        min_target_pct=args.min_target_pct,
        swing_atr_period=args.swing_atr_period,
        swing_zigzag_atr_mult=args.swing_zigzag_atr_mult,
        swing_zigzag_min_pct=args.swing_zigzag_min_pct,
        swing_fractal_depth=args.swing_fractal_depth,
        swing_fractal_atr_mult=args.swing_fractal_atr_mult,
        swing_pool_size=args.swing_pool_size,
        min_vrz_width_pct=args.min_vrz_width_pct,
        max_entry_wait_bars=args.max_entry_wait_bars,
        max_pre_entry_target_progress=args.max_pre_entry_target_progress,
        entry_fill_mode=args.entry_fill_mode,
        sl_anchor=args.sl_anchor,
        sl_buffer_pct=args.sl_buffer_pct,
        reward_r_multiple=args.reward_r_multiple,
        fixed_money_risk=args.fixed_money_risk,
        max_capital=args.max_capital,
        leverage=args.leverage,
        allow_multiple_open_positions=args.allow_multiple_open_positions,
        eod_time=args.eod_time,
        min_entry_price=args.min_entry_price,
        record_diagnostics=args.record_diagnostics,
    )


def _write_csv(trades: list[BOFPureTrade], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "symbol",
        "direction",
        "zone_id",
        "vrz_low",
        "vrz_high",
        "breakout_bar_time",
        "failure_bar_time",
        "entry_time",
        "entry_price",
        "sl_price",
        "target_price",
        "risk_per_share",
        "quantity",
        "exit_time",
        "exit_price",
        "exit_reason",
        "pnl",
        "r_multiple",
        "same_bar_conflict",
        "bem_points",
        "bem_pct",
        "bem_vrz_ratio",
        "breakout_body_ratio",
        "breakout_wick_ratio",
        "failure_body_ratio",
        "failure_wick_ratio",
        "trend_state",
    ]
    diag_cols = [
        "open_gap_pct",
        "open_gap_dir",
        "open_bar_range_pct",
        "open_bar_move_pct",
        "vrz_width_pct",
        "bars_inside_before_bo",
        "fail_beyond_bo",
        "third_confirm_ok",
        "third_no_vrz_touch",
        "wait_bars",
        "pre_entry_progress_pct",
        "prior_bars_outside",
        "line_crosses_today",
        "prior_excursion_tgt_pct",
    ]
    has_diag = any(t.diagnostics is not None for t in trades)
    if has_diag:
        fieldnames.extend(diag_cols)
    with out_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for t in trades:
            writer.writerow(
                {
                    "symbol": t.symbol,
                    "direction": t.direction,
                    "zone_id": t.zone_id,
                    "vrz_low": f"{t.vrz_low:.4f}",
                    "vrz_high": f"{t.vrz_high:.4f}",
                    "breakout_bar_time": t.breakout_bar_time.isoformat(),
                    "failure_bar_time": t.failure_bar_time.isoformat(),
                    "entry_time": t.entry_time.isoformat(),
                    "entry_price": f"{t.entry_price:.4f}",
                    "sl_price": f"{t.sl_price:.4f}",
                    "target_price": f"{t.target_price:.4f}",
                    "risk_per_share": f"{t.risk_per_share:.4f}",
                    "quantity": t.quantity,
                    "exit_time": t.exit_time.isoformat() if t.exit_time else "",
                    "exit_price": f"{t.exit_price:.4f}" if t.exit_price is not None else "",
                    "exit_reason": t.exit_reason,
                    "pnl": f"{t.pnl:.2f}",
                    "r_multiple": f"{t.r_multiple:.4f}",
                    "same_bar_conflict": t.same_bar_conflict,
                    "bem_points": f"{t.bem_points:.4f}",
                    "bem_pct": f"{t.bem_pct:.6f}",
                    "bem_vrz_ratio": f"{t.bem_vrz_ratio:.4f}",
                    "breakout_body_ratio": f"{t.breakout_body_ratio:.4f}",
                    "breakout_wick_ratio": f"{t.breakout_wick_ratio:.4f}",
                    "failure_body_ratio": f"{t.failure_body_ratio:.4f}",
                    "failure_wick_ratio": f"{t.failure_wick_ratio:.4f}",
                    "trend_state": t.trend_state,
                    **({c: t.diagnostics.get(c, "") for c in diag_cols} if (has_diag and t.diagnostics) else ({c: "" for c in diag_cols} if has_diag else {})),
                }
            )


def main() -> None:
    args = _parse_args()
    cfg = _build_config(args)

    eval_start = date.fromisoformat(args.start)
    warmup_start_str = args.warmup_start
    end_str = args.end

    if args.symbols:
        symbols = [s.strip().upper() for s in args.symbols]
    else:
        symbols = list_available_symbols(args.data_root)
    if args.max_symbols is not None:
        symbols = symbols[: args.max_symbols]

    years_needed = list(range(int(warmup_start_str[:4]), int(end_str[:4]) + 1))
    all_trades: list[BOFPureTrade] = []
    total_breakouts = 0
    total_signals = 0

    print(
        f"Running BOF_Pure on {len(symbols)} symbols | workers={args.workers} | warmup={warmup_start_str} | "
        f"eval={args.start}..{args.end} | eod={cfg.eod_time} IST | "
        f"zone={cfg.vrz_zone_mode} | fill={cfg.entry_fill_mode} | sl={cfg.sl_anchor} | RR={cfg.reward_r_multiple}",
        flush=True,
    )

    skipped_missing = 0
    if args.workers > 1:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            futs = {
                pool.submit(
                    _run_symbol_task,
                    sym,
                    args.data_root,
                    years_needed,
                    warmup_start_str,
                    end_str,
                    eval_start,
                    cfg,
                ): sym
                for sym in symbols
            }
            for idx, fut in enumerate(as_completed(futs), start=1):
                sym = futs[fut]
                trades, nbo, nbof, missing = fut.result()
                if missing:
                    skipped_missing += 1
                else:
                    all_trades.extend(trades)
                    total_breakouts += nbo
                    total_signals += nbof
                if idx % 50 == 0 or idx == len(symbols):
                    print(
                        f"  [{idx}/{len(symbols)}] {sym}: trades={len(all_trades)} "
                        f"signals={total_signals} breakouts={total_breakouts} skipped={skipped_missing}",
                        flush=True,
                    )
    else:
        for idx, sym in enumerate(symbols, start=1):
            trades, nbo, nbof, missing = _run_symbol_task(
                sym,
                args.data_root,
                years_needed,
                warmup_start_str,
                end_str,
                eval_start,
                cfg,
            )
            if missing:
                skipped_missing += 1
            else:
                all_trades.extend(trades)
                total_breakouts += nbo
                total_signals += nbof
            if idx % 25 == 0 or idx == len(symbols):
                print(
                    f"  [{idx}/{len(symbols)}] {sym}: trades={len(all_trades)} "
                    f"signals={total_signals} breakouts={total_breakouts} skipped={skipped_missing}",
                    flush=True,
                )

    metrics = compute_bof_metrics(
        all_trades,
        total_breakouts=total_breakouts,
        total_bof_signals=total_signals,
        reward_r_multiple=cfg.reward_r_multiple,
    )
    out_path = Path(args.out_csv)
    _write_csv(all_trades, out_path)

    print("\n=== BOF_Pure Summary (SSRN-5851462) ===")
    print(f"Breakouts (NBO):        {metrics.total_breakouts}")
    print(f"BOF Signals (NBOF):     {metrics.total_bof_signals}")
    print(f"P(BOF) = NBOF/NBO:      {metrics.p_bof:.2%}")
    print(f"Closed Trades:          {metrics.total_trades} (Wins={metrics.wins}, Losses={metrics.losses}, EOD={metrics.eod_exits})")
    print(f"Win Rate:               {metrics.win_rate:.2%}")
    print(f"Formula Expectancy (R): {metrics.expectancy_r:+.4f}R  [E = W*{cfg.reward_r_multiple} - L*1]")
    print(f"Realized Avg R/Trade:   {metrics.realized_expectancy_r:+.4f}R")
    print(f"Total PnL:              {metrics.total_pnl:+,.2f}")
    print(f"Profit Factor:          {metrics.profit_factor:.3f}")
    print(f"Saved ledger CSV:       {out_path}")
    print(f"Active config:          {asdict(cfg)}")


if __name__ == "__main__":
    main()
