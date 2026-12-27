"""10-Year (2016-2026) 1m Simulator Runner for PDF-Strict BOF across 4 Target Modes + Within-Year Compounding + 1-Prev-Day Charts."""

from __future__ import annotations

import csv
import json
import re
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from copy import copy
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from htf_sr import Candle, HTFSRConfig
from live_engine.config import LiveEngineConfig
from live_engine.engine import BOFLiveTradingEngine, CompletedTrade, allocate_portfolio_slots
from live_engine.indicators import Candle5mAggregator, create_htf_engine, min_idx_to_dt, min_idx_to_hhmm
from live_engine.kite_feed import Bar1m, KiteFeedSimulator, MarketDataFeed
from live_engine.run_engine import load_symbols_from_ledger
from visualizer import build_verification_html

START_DATE = date(2016, 1, 1)
END_DATE = date(2026, 12, 1)

TARGET_SPECS = [
    ("swing_prev", "Swing (0.7%-4%)", "swing_prev", 0.0),
    ("tgt1pct", "Fixed 1.0%", "fixed_or_r", 1.0),
    ("tgt2pct", "Fixed 2.0%", "fixed_or_r", 2.0),
    ("tgt3pct", "Fixed 3.0%", "fixed_or_r", 3.0),
]


def _base_cfg() -> LiveEngineConfig:
    return LiveEngineConfig(
        mode="paper",
        feed_source="sim",
        bof_rule="pdf_strict",
        variant="all",
        side="ALL",
        require_2h=False,
        entry_vrz_min_pct=0.001,
        entry_vrz_max_pct=0.002,
        sl_pct=0.0,
        pdf_sl_mode="extreme",
        pdf_max_bof_per_level=1,
        start_time="09:15",
        cutoff_time="15:00",
        eod_time="15:10",
        min_trend_control=0.0,
        min_breakout_speed=0.7,
        max_breakout_speed=0.0,
        min_ext_ratio=0.0,
        max_pullback_pct=0.0,
        min_risk_pct=0.5,
        sizing_mode="full",
        compound_yearly=True,
        max_concurrent=1,
        warmup_days=250,
    )


def _worker_10y_chunk(syms: list[str]) -> dict[str, list[CompletedTrade]]:
    """Load 2016-2026 1m data ONCE for `syms` and run all 4 target modes via BOFLiveTradingEngine."""
    cfg0 = _base_cfg()
    base_feed = KiteFeedSimulator(cfg0)
    hhmm_lut = [min_idx_to_hhmm(m) for m in range(375)]

    warm_by_sym: dict[str, dict[date, list[Bar1m]]] = {s: {} for s in syms}
    # Load 2016-2026 in 11 yearly reads for this chunk
    trade_by_sym: dict[str, dict[date, dict[int, tuple[float, float, float, float, float]]]] = {s: {} for s in syms}
    trade_days_all: list[date] = []
    for y in range(2016, 2027):
        c_y, ds_y = base_feed._load_range_compact(syms, y, date(y, 1, 1), min(END_DATE, date(y, 12, 31)))
        trade_days_all.extend(ds_y)
        for d_val in ds_y:
            for s in syms:
                dm = c_y.get((s, d_val))
                if dm:
                    trade_by_sym[s][d_val] = dm
    trade_days_all = sorted(set(trade_days_all))

    class _SymFeed(MarketDataFeed):
        def __init__(self, s: str) -> None:
            self.s = s
            td = trade_by_sym[s]
            self._ticks = [
                (d_val, mi, hhmm_lut[mi], {s: Bar1m(s, d_val, mi, hhmm_lut[mi], *td[d_val][mi])})
                for d_val in trade_days_all
                if d_val in td
                for mi in sorted(td[d_val].keys())
            ]
        def load_warmup_1m(self, symbols: list[str], end_before: date, warmup_days: int = 20):
            return {self.s: {}}
        def iter_minute_ticks(self, symbols: list[str], s_dt: date, e_dt: date):
            return iter(self._ticks)
        def place_order(self, symbol: str, transaction_type: str, qty: int, order_type: str = "MARKET", price: float | None = None, tag: str = "BOF30M") -> str:
            return f"SIM-{symbol}-{transaction_type}-{qty}"

    out: dict[str, list[CompletedTrade]] = {k: [] for k, _, _, _ in TARGET_SPECS}
    for s in syms:
        s_feed = _SymFeed(s)
        for key, _, tmode, fix_pct in TARGET_SPECS:
            tcfg = copy(cfg0)
            tcfg.max_concurrent = 0
            tcfg.compound_yearly = False
            tcfg.target_mode = tmode
            tcfg.fixed_target_pct = fix_pct
            eng = BOFLiveTradingEngine(tcfg, s_feed)
            out[key].extend(eng.run([s], START_DATE, END_DATE))
    return out


def _worker_chart_sym_batch(task: tuple[str, list[dict], Path]) -> int:
    sym, trs, out_dir = task
    cfg = _base_cfg()
    feed = KiteFeedSimulator(cfg)
    htf_cfg = HTFSRConfig.v3_bof_preset(regime_method="none", require_2h_confirmation=False)
    yrs_needed = sorted({int(t["date"][:4]) for t in trs})
    load_yrs = sorted({y for yr in yrs_needed for y in (yr - 1, yr) if 2016 <= y <= 2026})
    sym_days: dict[date, dict[int, tuple[float, float, float, float, float]]] = {}
    for y in load_yrs:
        c_y, _ = feed._load_range_compact([sym], y, date(y, 1, 1), min(END_DATE, date(y, 12, 31)))
        for (s, d_val), dm in c_y.items():
            if s == sym:
                sym_days[d_val] = dm
    all_ds = sorted(sym_days.keys())
    ds_idx = {d: i for i, d in enumerate(all_ds)}
    built = 0
    for t in trs:
        out_p = out_dir / f"{sym}_{t['date']}.html"
        if out_p.exists():
            built += 1
            continue
        td = date.fromisoformat(t["date"])
        idx = ds_idx.get(td)
        if idx is None:
            continue
        prev_d = all_ds[idx - 1] if idx > 0 else td
        warm_ds = all_ds[max(0, idx - 260) : idx + 1]
        agg = Candle5mAggregator()
        htf_eng = create_htf_engine(False)
        htf_state = None
        plot_c, plot_s, plot_1m = [], [], []
        for d_val in warm_ds:
            dm = sym_days[d_val]
            for mi in sorted(dm.keys()):
                o, h, l, c, v = dm[mi]
                if d_val == td:
                    plot_1m.append(Candle(timestamp=min_idx_to_dt(d_val, mi), open=o, high=h, low=l, close=c, volume=v))
                c5 = agg.push_1m(d_val, mi, o, h, l, c, v)
                if c5 is not None:
                    htf_state = htf_eng.update(c5)
                    if d_val >= prev_d and htf_state is not None:
                        plot_c.append(c5)
                        plot_s.append(htf_state)
            c5_end = agg.flush()
            if c5_end is not None:
                htf_state = htf_eng.update(c5_end)
                if d_val >= prev_d and htf_state is not None:
                    plot_c.append(c5_end)
                    plot_s.append(htf_state)
        if plot_c:
            build_verification_html(f"{sym} {t['date']}", plot_c, plot_s, htf_cfg, out_p, candles_1m=plot_1m)
            built += 1
    return built


def _build_taken_charts(taken_trades: list[CompletedTrade] | list[dict], out_dir: Path, workers: int = 8) -> int:
    """Build compact 1-prev-day + trade-day charts ONLY for taken trades in parallel across `workers`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    by_sym: dict[str, list[dict]] = defaultdict(list)
    for t in taken_trades:
        d = t if isinstance(t, dict) else t.__dict__
        by_sym[d["symbol"]].append(d)

    tasks = [(sym, trs, out_dir) for sym, trs in sorted(by_sym.items())]
    total = sum(len(trs) for _, trs, _ in tasks)
    built = 0
    t0 = time.time()
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for fut in as_completed([ex.submit(_worker_chart_sym_batch, tk) for tk in tasks]):
            built += fut.result()
            if built % 200 < 20 or built == total:
                pct = built / max(1, total) * 100.0
                print(f"  [Charts 8x] {built}/{total} ({pct:5.1f}%) | {time.time()-t0:.0f}s", flush=True)
    return built


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--charts-only", action="store_true", default=False)
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args()

    t0 = time.time()
    if args.charts_only:
        taken = [r for r in csv.DictReader(open(ROOT / "output" / "pdf_strict_10y_tgt3pct.csv", newline="", encoding="utf-8")) if r["slot_status"] == "TAKEN"]
        charts_dir = ROOT / "charts" / "pdf_strict_10y_taken"
        print(f"Building {len(taken)} taken-trade charts in {args.workers}x parallel mode...", flush=True)
        n_built = _build_taken_charts(taken, charts_dir, workers=args.workers)
        print(f"Done: {n_built} charts in {charts_dir} ({time.time()-t0:.0f}s)", flush=True)
        return

    syms = load_symbols_from_ledger(str(ROOT / "output" / "combined_n100_fno_10y_30m_only_lens.html"))
    workers = 6
    chunk_size = 2
    chunks = [syms[i : i + chunk_size] for i in range(0, len(syms), chunk_size)]
    print(f"Starting 10Y (2016-2026) 1m Simulator across {len(syms)} symbols & 4 target modes ({len(chunks)} batches, {workers} workers)...", flush=True)

    raw_by_mode: dict[str, list[CompletedTrade]] = {k: [] for k, _, _, _ in TARGET_SPECS}
    done_syms = 0
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_worker_10y_chunk, ch): len(ch) for ch in chunks}
        for fut in as_completed(futs):
            res = fut.result()
            for k, lst in res.items():
                raw_by_mode[k].extend(lst)
            done_syms += futs[fut]
            pct = done_syms / max(1, len(syms)) * 100.0
            bar = "#" * int(pct // 5) + "-" * (20 - int(pct // 5))
            print(
                f"  [10Y Sim] [{bar}] {done_syms:3d}/{len(syms)} ({pct:5.1f}%) | {time.time()-t0:5.0f}s | raw={len(raw_by_mode['tgt2pct'])}",
                flush=True,
            )

    cfg0 = _base_cfg()
    best_key, best_net, best_taken = "", -1e18, []

    print("\n=== 10-YEAR (2016-2026) TARGET COMPARISON (Within-Year Compounding, Strict 1-Slot, ALL Sides) ===", flush=True)
    for key, label, tmode, fix_pct in TARGET_SPECS:
        tcfg = copy(cfg0)
        tcfg.target_mode = tmode
        tcfg.fixed_target_pct = fix_pct
        trades = allocate_portfolio_slots(raw_by_mode[key], tcfg)
        out_csv = ROOT / "output" / f"pdf_strict_10y_{key}.csv"
        if trades:
            with open(out_csv, "w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=list(trades[0].__dict__.keys()))
                w.writeheader()
                w.writerows([t.__dict__ for t in trades])
        taken = [t for t in trades if t.slot_status == "TAKEN"]
        wins = [t for t in taken if t.net > 0]
        net_sum = sum(t.net for t in taken)
        r_sum = sum(t.r_val for t in taken)
        print(f"\n[{label}] Taken={len(taken)} | Wins={len(wins)} ({len(wins)/max(1,len(taken))*100:.1f}%) | SumR={r_sum:+.2f}R | Total Net=Rs {net_sum:,.2f} -> {out_csv.name}")

        by_yr = defaultdict(lambda: [0, 0, 0.0, 0.0])
        for t in taken:
            b = by_yr[t.date[:4]]
            b[0] += 1; b[1] += int(t.net > 0); b[2] += t.r_val; b[3] += t.net
        for y in sorted(by_yr.keys()):
            n, w, rs, nt = by_yr[y]
            print(f"    {y}: Taken={n:3d} Wins={w:3d} ({w/max(1,n)*100:5.1f}%) R={rs:+6.2f}R Net=Rs {nt:10,.2f}")

        if net_sum > best_net:
            best_net, best_key, best_taken = net_sum, key, taken

    print(f"\n=== BEST TARGET: {best_key} (Net=Rs {best_net:,.2f}) — MONTH-BY-MONTH SUMMARY ===", flush=True)
    by_mo = defaultdict(lambda: [0, 0, 0.0, 0.0])
    for t in best_taken:
        b = by_mo[t.date[:7]]
        b[0] += 1; b[1] += int(t.net > 0); b[2] += t.r_val; b[3] += t.net
    for m in sorted(by_mo.keys()):
        n, w, rs, nt = by_mo[m]
        print(f"  {m}: Taken={n:2d} Wins={w:2d} ({w/max(1,n)*100:5.1f}%) R={rs:+6.2f}R Net=Rs {nt:10,.2f}")

    charts_dir = ROOT / "charts" / "pdf_strict_10y_taken"
    n_built = _build_taken_charts(best_taken, charts_dir)
    print(f"\nBuilt {n_built} compact 1-prev-day + trade-day charts in {charts_dir} ({time.time()-t0:.0f}s total)", flush=True)


if __name__ == "__main__":
    main()
