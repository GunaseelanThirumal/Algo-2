"""CLI runner for two-stage HTF S&R (T-1 EOD) + TTF Reversal (Day T) verification."""

from __future__ import annotations

import argparse
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from data_loader import load_symbol_5m_candles
from htf_sr import HTFSREngine, HTFSRConfig, SRState
from ttf_reversal import TTFReversalEngine, TTFState
from visualizer import build_verification_html

IST = ZoneInfo("Asia/Kolkata")


def run_symbol_trade_day(
    symbol: str,
    trade_date: str,
    data_root: str = r"C:\Guna\Antigravity\Algo-2\Data",
    year: int = 2026,
    lookback_days: int = 60,
    out_path: str | Path | None = None,
) -> tuple[Path, list]:
    """Run T-1 EOD HTF S&R and Day-T TTF Reversal for `symbol` on `trade_date`."""
    t_date = datetime.strptime(trade_date, "%Y-%m-%d").date()
    start_dt = (t_date - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    end_dt = f"{trade_date} 23:59:59"

    all_candles = load_symbol_5m_candles(
        data_root=data_root,
        symbol=symbol,
        years=[year],
        start=start_dt,
        end=end_dt,
    )
    pre_candles = [c for c in all_candles if c.timestamp.date() < t_date]
    day_candles = [c for c in all_candles if c.timestamp.date() == t_date]
    if not pre_candles or not day_candles:
        raise ValueError(f"Insufficient pre/day candles for {symbol} on {trade_date}")

    # Stage 1 (T-1 EOD): Compute frozen HTF S&R levels after prior session close.
    config = HTFSRConfig()
    htf_eod_state = HTFSREngine.compute_latest(pre_candles, config=config)

    # Stage 2 (Trade Day T): Run TTF Reversal using frozen T-1 HTF levels.
    ttf = TTFReversalEngine(htf_levels=htf_eod_state)
    ttf.seed_history(pre_candles[-150:])
    day_ttf_states = ttf.process_day(day_candles)

    # Include last 75 bars of T-1 in the chart so 5m Step 3 targets on T-1 are visible.
    plot_pre = pre_candles[-75:]
    plot_candles = plot_pre + day_candles
    plot_sr_states: list[SRState] = [htf_eod_state] * len(plot_candles)
    plot_ttf_states: list[TTFState] = [
        TTFState(as_of=c.timestamp + timedelta(minutes=5)) for c in plot_pre
    ] + day_ttf_states

    target_out = (
        Path(out_path)
        if out_path
        else Path("charts") / "ttf_examples" / f"{symbol.upper()}_{trade_date}.html"
    )
    html_file = build_verification_html(
        symbol=f"{symbol.upper()} ({trade_date})",
        candles_5m=plot_candles,
        states=plot_sr_states,
        config=config,
        output_path=target_out,
        ttf_states=plot_ttf_states,
    )
    signals = [sig for st in day_ttf_states for sig in st.new_signals]
    return html_file, signals


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify T-1 HTF S&R + Day-T TTF Reversal on a trade date.")
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--date", required=True, help="Trade date YYYY-MM-DD")
    parser.add_argument("--data-root", default=r"C:\Guna\Antigravity\Algo-2\Data")
    parser.add_argument("--year", type=int, default=2026)
    parser.add_argument("--out", default=None)
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args()

    html_file, signals = run_symbol_trade_day(
        symbol=args.symbol,
        trade_date=args.date,
        data_root=args.data_root,
        year=args.year,
        out_path=args.out,
    )
    print(f"{args.symbol.upper()} {args.date}: {len(signals)} TTF reversal signal(s)")
    for s in signals:
        print(
            f"  {s.scenario.value} | {s.level.kind}@{s.level.price:.2f} | "
            f"touch={s.touch_time:%H:%M} | rev={s.reversal_time:%H:%M} | "
            f"target={s.target_price} ({s.target_pivot_time})"
        )
    print(f"Chart: {html_file.resolve()}")
    if args.open:
        webbrowser.open(html_file.resolve().as_uri())


if __name__ == "__main__":
    main()
