"""Batch runner to compute HTF S&R levels and optional HTML audit charts across all stocks."""

from __future__ import annotations

import argparse
import csv
import html
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from data_loader import list_available_symbols, load_symbol_5m_candles
from htf_sr import HTFSREngine, HTFSRConfig, SRState, UncrossedMode
from visualizer import build_verification_html


def _format_level(levels, idx: int) -> tuple[str, str, str]:
    if idx < len(levels):
        lv = levels[idx]
        return (
            f"{lv.price:.2f}",
            lv.pivot_time_30m.strftime("%Y-%m-%d %H:%M"),
            lv.pivot_time_2h.strftime("%Y-%m-%d %H:%M"),
        )
    return ("", "", "")


def _build_row(symbol: str, bar_count: int, last_close: float, st: SRState) -> dict[str, object]:
    row: dict[str, object] = {
        "Symbol": symbol,
        "Bars_5m": bar_count,
        "Bars_30m": st.completed_30m_count,
        "Bars_2h": st.completed_2h_count,
        "As_Of": st.as_of.strftime("%Y-%m-%d %H:%M"),
        "Last_Close": f"{last_close:.2f}",
        "Highest_Count": len(st.highest_levels),
        "Win_Hi_Days": st.window_days_highest,
        "Lowest_Count": len(st.lowest_levels),
        "Win_Lo_Days": st.window_days_lowest,
    }
    for i in range(3):
        p, t30, t2h = _format_level(st.highest_levels, i)
        row[f"H{i + 1}_Price"] = p
        row[f"H{i + 1}_30m"] = t30
        row[f"H{i + 1}_2h"] = t2h
    for i in range(3):
        p, t30, t2h = _format_level(st.lowest_levels, i)
        row[f"L{i + 1}_Price"] = p
        row[f"L{i + 1}_30m"] = t30
        row[f"L{i + 1}_2h"] = t2h
    return row


def _process_one_symbol(
    task: tuple[str, str, int, str, str, str, str | None, int]
) -> tuple[str, dict[str, object] | None, str | None]:
    sym, data_root, year, start, end, uncrossed_val, charts_dir_str, plot_last_bars = task
    try:
        candles = load_symbol_5m_candles(
            data_root=data_root,
            symbol=sym,
            years=[year],
            start=start,
            end=end,
        )
        if not candles:
            return (sym, None, None)

        config = HTFSRConfig(uncrossed_mode=UncrossedMode(uncrossed_val))
        if charts_dir_str is not None:
            engine = HTFSREngine(config=config)
            states = engine.process_stream(candles)
            state = states[-1]
            if plot_last_bars > 0 and len(candles) > plot_last_bars:
                plot_candles = candles[-plot_last_bars:]
                plot_states = states[-plot_last_bars:]
            else:
                plot_candles = candles
                plot_states = states
            chart_path = Path(charts_dir_str) / f"{sym}.html"
            build_verification_html(
                symbol=sym,
                candles_5m=plot_candles,
                states=plot_states,
                config=config,
                output_path=chart_path,
            )
        else:
            state = HTFSREngine.compute_latest(candles, config=config)

        return (sym, _build_row(sym, len(candles), candles[-1].close, state), None)
    except Exception as exc:
        return (sym, None, str(exc))


def _write_index_html(rows: list[dict[str, object]], charts_dir: Path, title: str) -> Path:
    table_rows = []
    for r in rows:
        sym = str(r["Symbol"])
        hi_cnt = int(r["Highest_Count"])
        lo_cnt = int(r["Lowest_Count"])
        both_badge = "both" if (hi_cnt == 3 and lo_cnt == 3) else "partial"
        table_rows.append(
            f'<tr data-sym="{html.escape(sym)}" data-status="{both_badge}">'
            f'<td><a href="{html.escape(sym)}.html">{html.escape(sym)}</a></td>'
            f'<td>{r["Last_Close"]}</td>'
            f'<td>{hi_cnt} ({r["Win_Hi_Days"]}d)</td>'
            f'<td>{r["H1_Price"] or "-"}</td><td>{r["H2_Price"] or "-"}</td><td>{r["H3_Price"] or "-"}</td>'
            f'<td>{lo_cnt} ({r["Win_Lo_Days"]}d)</td>'
            f'<td>{r["L1_Price"] or "-"}</td><td>{r["L2_Price"] or "-"}</td><td>{r["L3_Price"] or "-"}</td>'
            f"</tr>"
        )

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
    <input id="search" type="text" placeholder="Filter symbol (e.g. ABB, RELIANCE)..." />
    <select id="statusFilter">
      <option value="all">All Symbols ({len(rows)})</option>
      <option value="both">Only 3 Highest + 3 Lowest ({sum(1 for r in rows if int(r["Highest_Count"]) == 3 and int(r["Lowest_Count"]) == 3)})</option>
    </select>
    <span class="stats" id="shownCount">Showing {len(rows)} symbols</span>
  </div>
  <table>
    <thead>
      <tr>
        <th>Symbol (Open Chart)</th><th>Close</th>
        <th>Highest</th><th>H1</th><th>H2</th><th>H3</th>
        <th>Lowest</th><th>L1</th><th>L2</th><th>L3</th>
      </tr>
    </thead>
    <tbody id="tbody">
      {"".join(table_rows)}
    </tbody>
  </table>
<script>
const search = document.getElementById("search");
const statusFilter = document.getElementById("statusFilter");
const tbody = document.getElementById("tbody");
const shownCount = document.getElementById("shownCount");
function applyFilter() {{
  const q = search.value.trim().toUpperCase();
  const st = statusFilter.value;
  let visible = 0;
  for (const tr of tbody.rows) {{
    const sym = tr.dataset.sym;
    const okSym = !q || sym.includes(q);
    const okSt = st === "all" || tr.dataset.status === st;
    const show = okSym && okSt;
    tr.style.display = show ? "" : "none";
    if (show) visible++;
  }}
  shownCount.textContent = `Showing ${{visible}} symbols`;
}}
search.addEventListener("input", applyFilter);
statusFilter.addEventListener("change", applyFilter);
</script>
</body>
</html>
"""
    index_path = charts_dir / "index.html"
    index_path.write_text(index_html, encoding="utf-8")
    return index_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Batch HTF S&R evaluation across all symbols.")
    parser.add_argument("--data-root", default=r"C:\Guna\Antigravity\Algo-2\Data")
    parser.add_argument("--year", type=int, default=2026)
    parser.add_argument("--start", default="2026-01-01")
    parser.add_argument("--end", default="2026-03-31 23:59:59")
    parser.add_argument(
        "--uncrossed-mode",
        choices=[m.value for m in UncrossedMode],
        default=UncrossedMode.PIVOTS_ONLY.value,
    )
    parser.add_argument("--out-csv", default=r"output\htf_sr_2026_Jan_Mar.csv")
    parser.add_argument(
        "--charts-dir",
        default=None,
        help="Optional output directory to generate HTML verification charts for every symbol plus index.html",
    )
    parser.add_argument("--plot-last-bars", type=int, default=4500)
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
            args.start,
            args.end,
            args.uncrossed_mode,
            charts_dir_str,
            args.plot_last_bars,
        )
        for sym in year_symbols
    ]

    rows: list[dict[str, object]] = []
    errors: list[tuple[str, str]] = []
    empty_symbols: list[str] = []

    workers = max(1, args.workers)
    if workers == 1:
        results = [_process_one_symbol(t) for t in tasks]
    else:
        results = []
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_process_one_symbol, t) for t in tasks]
            for fut in as_completed(futures):
                results.append(fut.result())

    for sym, row, err in results:
        if err is not None:
            errors.append((sym, err))
        elif row is None:
            empty_symbols.append(sym)
        else:
            rows.append(row)

    rows.sort(key=lambda r: str(r["Symbol"]))

    out_path = Path(args.out_csv)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if rows:
        fieldnames = list(rows[0].keys())
        with out_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    index_path: Path | None = None
    if charts_dir_str is not None and rows:
        index_path = _write_index_html(
            rows,
            Path(charts_dir_str),
            f"HTF S&R Verification — {args.start} to {args.end[:10]} ({len(rows)} Stocks)",
        )

    elapsed = time.perf_counter() - t0
    full_3_3 = sum(1 for r in rows if r["Highest_Count"] == 3 and r["Lowest_Count"] == 3)
    hi_3 = sum(1 for r in rows if r["Highest_Count"] == 3)
    lo_3 = sum(1 for r in rows if r["Lowest_Count"] == 3)

    print(
        f"Processed {len(rows)}/{len(year_symbols)} symbols in {elapsed:.2f}s "
        f"(empty={len(empty_symbols)}, errors={len(errors)})"
    )
    print(f"Found 3 Highest: {hi_3}/{len(rows)} | Found 3 Lowest: {lo_3}/{len(rows)} | Found BOTH 3H+3L: {full_3_3}/{len(rows)}")
    print(f"Saved CSV: {out_path.resolve()}")
    if index_path is not None:
        print(f"Saved {len(rows)} HTML charts + index: {index_path.resolve()}")
    if errors:
        print("Sample errors:", errors[:5])


if __name__ == "__main__":
    main()
