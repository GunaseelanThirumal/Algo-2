"""3-month (or custom range) batch runner for Stage 1 (T-1 HTF S&R) + Stage 2 (Day-T TTF Reversal)."""

from __future__ import annotations

import argparse
import csv
import html
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path

from data_loader import list_available_symbols, load_symbol_5m_candles
from htf_sr import Candle, HTFSREngine, HTFSRConfig, SRState
from ttf_reversal import ReversalSignal, TTFConfig, TTFReversalEngine, TTFState
from visualizer import build_verification_html


def _signal_to_row(symbol: str, sig: ReversalSignal) -> dict[str, object]:
    direction = "SHORT" if sig.level.kind == "highest" else "LONG"
    return {
        "Symbol": symbol,
        "Date": sig.reversal_time.strftime("%Y-%m-%d"),
        "Scenario": sig.scenario.value,
        "Direction": direction,
        "HTF_Kind": sig.level.kind,
        "HTF_Price": f"{sig.level.price:.2f}",
        "Touch_Time": sig.touch_time.strftime("%Y-%m-%d %H:%M"),
        "Reversal_Time": sig.reversal_time.strftime("%Y-%m-%d %H:%M"),
        "Rev_High": f"{sig.reversed_candle_high:.2f}",
        "Rev_Low": f"{sig.reversed_candle_low:.2f}",
        "Target_Price": f"{sig.target_price:.2f}" if sig.target_price is not None else "",
        "Target_Pivot_Time": (
            sig.target_pivot_time.strftime("%Y-%m-%d %H:%M")
            if sig.target_pivot_time is not None
            else ""
        ),
    }


def _process_one_symbol(
    task: tuple[str, str, int, str, str, str, str | None, int | None, bool]
) -> tuple[str, list[dict[str, object]], str | None]:
    sym, data_root, year, warmup_start, eval_start, eval_end, charts_dir_str, max_lookback_days, require_full_htf = task
    try:
        candles = load_symbol_5m_candles(
            data_root=data_root,
            symbol=sym,
            years=[year],
            start=warmup_start,
            end=eval_end,
        )
        if not candles:
            return (sym, [], None)

        d_start = datetime.strptime(eval_start, "%Y-%m-%d").date()
        d_end = datetime.strptime(eval_end[:10], "%Y-%m-%d").date()

        by_day: dict[date, list[Candle]] = defaultdict(list)
        for c in candles:
            by_day[c.timestamp.date()].append(c)

        ordered_days = sorted(by_day.keys())
        htf_config = HTFSRConfig(max_window_days=max_lookback_days)
        ttf_config = TTFConfig(require_full_htf_levels=require_full_htf)
        htf_engine = HTFSREngine(config=htf_config)

        signal_rows: list[dict[str, object]] = []
        plot_candles: list[Candle] = []
        plot_sr_states: list[SRState] = []
        plot_ttf_states: list[TTFState] = []

        # Warm up HTF resampler on pre-evaluation days (e.g., Dec 2025) and include them in the chart
        recent_5m_history: list[Candle] = []
        last_c: Candle | None = None
        for d in ordered_days:
            if d >= d_start:
                break
            day_c = by_day[d]
            for c in day_c:
                st_w = htf_engine.update(c)
                last_c = c
                if charts_dir_str is not None:
                    plot_candles.append(c)
                    plot_sr_states.append(st_w)
                    plot_ttf_states.append(TTFState(as_of=c.timestamp + timedelta(minutes=5)))
            recent_5m_history.extend(day_c)
            if len(recent_5m_history) > 150:
                recent_5m_history = recent_5m_history[-150:]

        for d in ordered_days:
            if d < d_start or d > d_end:
                continue
            day_candles = by_day[d]

            # Stage 1 (T-1 EOD): freeze HTF S&R levels before Day T opens
            if last_c is not None:
                htf_eod = htf_engine._compute_state(as_of=last_c.timestamp + timedelta(minutes=5))
            else:
                htf_eod = SRState(as_of=day_candles[0].timestamp)

            # Stage 2 (Trade Day T): run TTF Reversal Engine
            ttf = TTFReversalEngine(htf_levels=htf_eod, config=ttf_config)
            if recent_5m_history:
                ttf.seed_history(recent_5m_history[-150:])
            day_ttf_states = ttf.process_day(day_candles)

            for st in day_ttf_states:
                for sig in st.new_signals:
                    signal_rows.append(_signal_to_row(sym, sig))

            if charts_dir_str is not None:
                plot_candles.extend(day_candles)
                plot_sr_states.extend([htf_eod] * len(day_candles))
                plot_ttf_states.extend(day_ttf_states)

            # Advance HTF resampler through Day T so it is ready for T+1
            for c in day_candles:
                htf_engine.resampler.update(c)
                last_c = c
            recent_5m_history.extend(day_candles)
            if len(recent_5m_history) > 150:
                recent_5m_history = recent_5m_history[-150:]

        if charts_dir_str is not None and signal_rows and plot_candles:
            chart_path = Path(charts_dir_str) / f"{sym}.html"
            build_verification_html(
                symbol=f"{sym} ({eval_start} to {eval_end[:10]})",
                candles_5m=plot_candles,
                states=plot_sr_states,
                config=htf_config,
                output_path=chart_path,
                ttf_states=plot_ttf_states,
            )

        return (sym, signal_rows, None)
    except Exception as exc:
        return (sym, [], str(exc))


def _write_index_html(rows: list[dict[str, object]], charts_dir: Path, title: str) -> Path:
    table_rows = []
    for r in rows:
        sym = str(r["Symbol"])
        sc = str(r["Scenario"])
        direction = str(r["Direction"])
        table_rows.append(
            f'<tr data-sym="{html.escape(sym)}" data-sc="{html.escape(sc)}" data-dir="{html.escape(direction)}">'
            f'<td><a href="{html.escape(sym)}.html">{html.escape(sym)}</a></td>'
            f'<td>{html.escape(str(r["Date"]))}</td>'
            f'<td>{html.escape(sc.replace("scenario_", "Scenario "))}</td>'
            f'<td style="color:{"#ef5350" if direction=="SHORT" else "#26a69a"};font-weight:600;">{direction}</td>'
            f'<td>{r["HTF_Price"]}</td>'
            f'<td>{html.escape(str(r["Touch_Time"])[11:])}</td>'
            f'<td>{html.escape(str(r["Reversal_Time"])[11:])}</td>'
            f'<td style="color:#f5c542;font-weight:600;">{r["Target_Price"] or "-"}</td>'
            f'<td>{html.escape(str(r["Target_Pivot_Time"]) or "-")}</td>'
            f"</tr>"
        )

    s1_cnt = sum(1 for r in rows if r["Scenario"] == "scenario_1")
    s2_cnt = sum(1 for r in rows if r["Scenario"] == "scenario_2")
    s3_cnt = sum(1 for r in rows if r["Scenario"] == "scenario_3")

    index_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>{html.escape(title)}</title>
<style>
  body {{ background:#131722; color:#d1d4dc; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; margin:0; padding:20px; }}
  h1 {{ font-size:20px; margin:0 0 8px 0; color:#fff; }}
  .controls {{ display:flex; gap:12px; align-items:center; margin:12px 0 16px 0; flex-wrap:wrap; }}
  input, select {{ background:#1e222d; color:#d1d4dc; border:1px solid #2a2e39; padding:7px 10px; border-radius:6px; font-size:13px; }}
  .stats {{ color:#787b86; font-size:13px; }}
  table {{ width:100%; border-collapse:collapse; background:#1e222d; border-radius:8px; overflow:hidden; font-size:13px; font-variant-numeric:tabular-nums; }}
  th, td {{ padding:8px 10px; border-bottom:1px solid #2a2e39; text-align:right; }}
  th:first-child, td:first-child {{ text-align:left; font-weight:600; }}
  th {{ background:#181c27; color:#787b86; font-size:11px; text-transform:uppercase; position:sticky; top:0; }}
  tr:hover {{ background:#262b38; }}
  a {{ color:#4ea1ff; text-decoration:none; }}
  a:hover {{ text-decoration:underline; }}
</style>
</head>
<body>
  <h1>{html.escape(title)}</h1>
  <div class="controls">
    <input id="search" type="text" placeholder="Filter symbol (e.g. 360ONE, ABB)..." />
    <select id="scFilter">
      <option value="all">All Scenarios ({len(rows)})</option>
      <option value="scenario_1">Scenario 1 ({s1_cnt})</option>
      <option value="scenario_2">Scenario 2 ({s2_cnt})</option>
      <option value="scenario_3">Scenario 3 ({s3_cnt})</option>
    </select>
    <select id="dirFilter">
      <option value="all">All Directions</option>
      <option value="SHORT">SHORT (Highest Break)</option>
      <option value="LONG">LONG (Lowest Break)</option>
    </select>
    <span class="stats" id="shownCount">Showing {len(rows)} signals</span>
  </div>
  <table>
    <thead>
      <tr>
        <th>Symbol (Open Chart)</th><th>Date</th><th>Scenario</th><th>Dir</th>
        <th>HTF Level</th><th>Break</th><th>Reversal</th><th>5m Target</th><th>Target Pivot</th>
      </tr>
    </thead>
    <tbody id="tbody">
      {"".join(table_rows)}
    </tbody>
  </table>
<script>
const search = document.getElementById("search");
const scFilter = document.getElementById("scFilter");
const dirFilter = document.getElementById("dirFilter");
const tbody = document.getElementById("tbody");
const shownCount = document.getElementById("shownCount");
function applyFilter() {{
  const q = search.value.trim().toUpperCase();
  const sc = scFilter.value;
  const dir = dirFilter.value;
  let visible = 0;
  for (const tr of tbody.rows) {{
    const okSym = !q || tr.dataset.sym.includes(q);
    const okSc = sc === "all" || tr.dataset.sc === sc;
    const okDir = dir === "all" || tr.dataset.dir === dir;
    const show = okSym && okSc && okDir;
    tr.style.display = show ? "" : "none";
    if (show) visible++;
  }}
  shownCount.textContent = `Showing ${{visible}} signals`;
}}
search.addEventListener("input", applyFilter);
scFilter.addEventListener("change", applyFilter);
dirFilter.addEventListener("change", applyFilter);
</script>
</body>
</html>
"""
    index_path = charts_dir / "index.html"
    index_path.write_text(index_html, encoding="utf-8")
    return index_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Batch T-1 HTF + Day-T TTF Reversal verification.")
    parser.add_argument("--data-root", default=r"C:\Guna\Antigravity\Algo-2\Data")
    parser.add_argument("--year", type=int, default=2026)
    parser.add_argument("--warmup-start", default="2025-12-01")
    parser.add_argument("--start", default="2026-01-01")
    parser.add_argument("--end", default="2026-03-31 23:59:59")
    parser.add_argument("--out-csv", default=r"output\ttf_signals_2026_Jan_Mar.csv")
    parser.add_argument("--charts-dir", default=r"charts\ttf_2026_Jan_Mar")
    parser.add_argument("--max-lookback-days", type=int, default=None, help="Max trading days to search for 3H/3L in HTF")
    parser.add_argument("--require-full-htf", action="store_true", help="Skip TD if TD-1 lacks 3 Highest and 3 Lowest levels")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    t0 = time.perf_counter()
    year_dir = Path(args.data_root) / f"nifty_total_market_5m_{args.year}"
    symbols = list_available_symbols(args.data_root)
    year_symbols = [
        s
        for s in symbols
        if any(
            (year_dir / name).exists()
            for name in (f"{s}.NS_5m.csv", f"{s}_5m.csv", f"{s}.csv")
        )
    ]

    charts_dir_str: str | None = None
    if args.charts_dir:
        charts_dir = Path(args.charts_dir)
        charts_dir.mkdir(parents=True, exist_ok=True)
        charts_dir_str = str(charts_dir)

    tasks = [
        (
            sym,
            args.data_root,
            args.year,
            args.warmup_start,
            args.start,
            args.end,
            charts_dir_str,
            args.max_lookback_days,
            args.require_full_htf,
        )
        for sym in year_symbols
    ]

    all_rows: list[dict[str, object]] = []
    errors: list[tuple[str, str]] = []
    symbols_with_signals: set[str] = set()

    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(_process_one_symbol, t) for t in tasks]
        for fut in as_completed(futures):
            sym, rows, err = fut.result()
            if err is not None:
                errors.append((sym, err))
            elif rows:
                symbols_with_signals.add(sym)
                all_rows.extend(rows)

    all_rows.sort(key=lambda r: (str(r["Date"]), str(r["Reversal_Time"]), str(r["Symbol"])))

    out_csv = Path(args.out_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    if all_rows:
        with out_csv.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(all_rows[0].keys()))
            writer.writeheader()
            writer.writerows(all_rows)

    index_path: Path | None = None
    if charts_dir_str is not None and all_rows:
        index_path = _write_index_html(
            all_rows,
            Path(charts_dir_str),
            f"TTF Reversal Signals — {args.start} to {args.end[:10]} ({len(all_rows)} Signals / {len(symbols_with_signals)} Stocks)",
        )

    elapsed = time.perf_counter() - t0
    s1 = sum(1 for r in all_rows if r["Scenario"] == "scenario_1")
    s2 = sum(1 for r in all_rows if r["Scenario"] == "scenario_2")
    s3 = sum(1 for r in all_rows if r["Scenario"] == "scenario_3")

    print(f"Processed {len(year_symbols)} symbols in {elapsed:.2f}s (errors={len(errors)})")
    print(f"Total valid TTF signals: {len(all_rows)} across {len(symbols_with_signals)} stocks")
    print(f"Breakdown: Scenario 1={s1} | Scenario 2={s2} | Scenario 3={s3}")
    print(f"Saved CSV: {out_csv.resolve()}")
    if index_path is not None:
        print(f"Saved HTML index + charts: {index_path.resolve()}")
    if errors:
        print("Sample errors:", errors[:5])


if __name__ == "__main__":
    main()
