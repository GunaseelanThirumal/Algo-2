"""CLI runner to execute the Core HTF S&R Engine and build the HTML audit chart."""

from __future__ import annotations

import argparse
import webbrowser
from pathlib import Path

from data_loader import load_symbol_5m_candles
from htf_sr import HTFSREngine, HTFSRConfig, UncrossedMode
from visualizer import build_verification_html


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the causal HTF S&R engine on 5m CSV data and generate a TradingView-style HTML audit chart."
    )
    parser.add_argument("--symbol", default="ABB", help="Ticker symbol (e.g., ABB, RELIANCE, 360ONE)")
    parser.add_argument(
        "--data-root",
        default=r"C:\Guna\Antigravity\Algo-2\Data",
        help="Path to Data directory containing nifty_total_market_5m_<year> folders",
    )
    parser.add_argument("--years", type=int, nargs="*", default=None, help="Optional list of year folders to load")
    parser.add_argument("--start", default=None, help="Optional start date/datetime (IST), e.g. 2026-09-01")
    parser.add_argument("--end", default=None, help="Optional end date/datetime (IST), e.g. 2026-11-15")
    parser.add_argument(
        "--uncrossed-mode",
        choices=[m.value for m in UncrossedMode],
        default=UncrossedMode.PIVOTS_ONLY.value,
        help="Step 3 crossing check mode: pivots_only (default) or all_candles",
    )
    parser.add_argument(
        "--plot-last-bars",
        type=int,
        default=4000,
        help="Maximum trailing 5m bars to embed in the HTML viewer (engine still runs on all loaded bars)",
    )
    parser.add_argument("--out", default=None, help="Output HTML path (defaults to charts/<SYMBOL>_htf_sr.html)")
    parser.add_argument("--open", action="store_true", help="Open the generated HTML file in the default browser")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    candles = load_symbol_5m_candles(
        data_root=args.data_root,
        symbol=args.symbol,
        years=args.years,
        start=args.start,
        end=args.end,
    )

    config = HTFSRConfig(uncrossed_mode=UncrossedMode(args.uncrossed_mode))
    engine = HTFSREngine(config=config)
    states = engine.process_stream(candles)
    latest = states[-1]

    print(f"Symbol: {args.symbol.upper()} | 5m bars processed: {len(candles)}")
    print(f"Latest As-Of: {latest.as_of.strftime('%Y-%m-%d %H:%M %Z')}")
    print(f"Completed HTF bars: 30m={latest.completed_30m_count}, 2h={latest.completed_2h_count}")
    print(f"\nHighest (Resistance) [window={latest.window_days_highest}d]:")
    for idx, lv in enumerate(latest.highest_levels, 1):
        print(
            f"  H{idx}: {lv.price:.2f} | 30m={lv.pivot_time_30m:%Y-%m-%d %H:%M} "
            f"| 2h={lv.pivot_time_2h:%Y-%m-%d %H:%M} | confirmed={lv.confirmed_at:%Y-%m-%d %H:%M}"
        )

    print(f"\nLowest (Support) [window={latest.window_days_lowest}d]:")
    for idx, lv in enumerate(latest.lowest_levels, 1):
        print(
            f"  L{idx}: {lv.price:.2f} | 30m={lv.pivot_time_30m:%Y-%m-%d %H:%M} "
            f"| 2h={lv.pivot_time_2h:%Y-%m-%d %H:%M} | confirmed={lv.confirmed_at:%Y-%m-%d %H:%M}"
        )

    out_path = Path(args.out) if args.out else Path("charts") / f"{args.symbol.upper()}_htf_sr.html"
    if args.plot_last_bars > 0 and len(candles) > args.plot_last_bars:
        plot_candles = candles[-args.plot_last_bars :]
        plot_states = states[-args.plot_last_bars :]
    else:
        plot_candles = candles
        plot_states = states

    html_file = build_verification_html(
        symbol=args.symbol.upper(),
        candles_5m=plot_candles,
        states=plot_states,
        config=config,
        output_path=out_path,
    )
    print(f"\nGenerated verification chart: {html_file.resolve()}")
    if args.open:
        webbrowser.open(html_file.resolve().as_uri())


if __name__ == "__main__":
    main()
