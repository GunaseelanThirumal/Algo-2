"""CLI Runner for Real-Time Paper/Live Trading Engine & 3-Year Ledger Validation."""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from collections import defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live_engine.config import LiveEngineConfig
from live_engine.engine import BOFLiveTradingEngine, run_parallel_paper_sim
from live_engine.kite_feed import KiteFeedSimulator, KiteLiveClient


def load_symbols_from_ledger(ledger_path: str) -> list[str]:
    html = Path(ledger_path).read_text(encoding="utf-8")
    data = json.loads(re.search(r"const DATA = (\[.*?\]);", html).group(1))
    return sorted({r[0] for r in data})


def main() -> None:
    p = argparse.ArgumentParser(description="BOF 30m-Only VRZ Real-Time Paper/Live Trading Engine")
    p.add_argument("--mode", choices=["paper", "live"], default="paper")
    p.add_argument("--feed", choices=["sim", "kite"], default="sim")
    p.add_argument("--confirm-live", action="store_true", default=False)
    p.add_argument("--config", default="", help="Optional JSON config path")
    p.add_argument("--symbols", default="", help="Comma-separated symbols")
    p.add_argument("--ledger", default="output/combined_n100_fno_10y_30m_only_lens.html")
    p.add_argument("--start-date", default="2024-01-01")
    p.add_argument("--end-date", default="2026-12-01")
    p.add_argument("--out-csv", default="output/live_engine_paper_trades.csv")
    # Explicit overrides for every rule (`AGENTS.md` Rule 1)
    p.add_argument("--bof-rule", choices=["custom_retest", "pdf_strict"], default=None)
    p.add_argument("--variant", default=None)
    p.add_argument("--side", choices=["ALL", "LONG", "SHORT"], default=None)
    p.add_argument("--sizing-mode", choices=["full", "risk1"], default=None)
    p.add_argument("--compound-yearly", action=argparse.BooleanOptionalAction, default=None)
    p.add_argument("--sl-anchor", choices=["bo", "vrz"], default=None)
    p.add_argument("--sl-pct", type=float, default=None)
    p.add_argument("--entry-vrz-min-pct", type=float, default=None)
    p.add_argument("--entry-vrz-max-pct", type=float, default=None)
    p.add_argument("--target-mode", choices=["fixed_or_r", "swing_prev"], default=None)
    p.add_argument("--target-swing-min-pct", type=float, default=None)
    p.add_argument("--target-swing-max-pct", type=float, default=None)
    p.add_argument("--fixed-target-pct", type=float, default=None)
    p.add_argument("--reward-r", type=float, default=None)
    p.add_argument("--start-time", default=None)
    p.add_argument("--cutoff-time", default=None)
    p.add_argument("--eod-time", default=None)
    p.add_argument("--max-concurrent", type=int, default=None)
    p.add_argument("--require-2h", action=argparse.BooleanOptionalAction, default=None)
    p.add_argument("--min-trend-control", type=float, default=None)
    p.add_argument("--min-breakout-speed", type=float, default=None)
    p.add_argument("--max-breakout-speed", type=float, default=None)
    p.add_argument("--min-ext-ratio", type=float, default=None)
    p.add_argument("--max-pullback-pct", type=float, default=None)
    p.add_argument("--min-risk-pct", type=float, default=None)
    p.add_argument("--pdf-sl-mode", choices=["extreme", "anchor_pct"], default=None)
    p.add_argument("--pdf-max-bem-pct", type=float, default=None)
    p.add_argument("--pdf-max-bof-per-level", type=int, default=None)
    p.add_argument("--workers", type=int, default=6, help="Parallel symbol workers for paper sim (>1 uses KiteFeedSimulator)")
    p.add_argument("--kite-api-key", default="")
    p.add_argument("--kite-access-token", default="")
    args = p.parse_args()

    cfg = LiveEngineConfig.from_json(args.config) if args.config else LiveEngineConfig()
    cfg.mode = args.mode
    cfg.feed_source = args.feed
    cfg.confirm_live = args.confirm_live
    if args.bof_rule is not None:
        cfg.bof_rule = args.bof_rule
    if args.variant is not None:
        cfg.variant = args.variant
    if args.side is not None:
        cfg.side = args.side
    if args.sizing_mode is not None:
        cfg.sizing_mode = args.sizing_mode
    if args.compound_yearly is not None:
        cfg.compound_yearly = args.compound_yearly
    if args.sl_anchor is not None:
        cfg.sl_anchor = args.sl_anchor
    if args.sl_pct is not None:
        cfg.sl_pct = args.sl_pct
    if args.entry_vrz_min_pct is not None:
        cfg.entry_vrz_min_pct = args.entry_vrz_min_pct
    if args.entry_vrz_max_pct is not None:
        cfg.entry_vrz_max_pct = args.entry_vrz_max_pct
    if args.target_mode is not None:
        cfg.target_mode = args.target_mode
    if args.target_swing_min_pct is not None:
        cfg.target_swing_min_pct = args.target_swing_min_pct
    if args.target_swing_max_pct is not None:
        cfg.target_swing_max_pct = args.target_swing_max_pct
    if args.fixed_target_pct is not None:
        cfg.fixed_target_pct = args.fixed_target_pct
    if args.reward_r is not None:
        cfg.reward_r = args.reward_r
    if args.start_time is not None:
        cfg.start_time = args.start_time
    if args.cutoff_time is not None:
        cfg.cutoff_time = args.cutoff_time
    if args.eod_time is not None:
        cfg.eod_time = args.eod_time
    if args.max_concurrent is not None:
        cfg.max_concurrent = args.max_concurrent
    if args.require_2h is not None:
        cfg.require_2h = args.require_2h
    if args.min_trend_control is not None:
        cfg.min_trend_control = args.min_trend_control
    if args.min_breakout_speed is not None:
        cfg.min_breakout_speed = args.min_breakout_speed
    if args.max_breakout_speed is not None:
        cfg.max_breakout_speed = args.max_breakout_speed
    if args.min_ext_ratio is not None:
        cfg.min_ext_ratio = args.min_ext_ratio
    if args.max_pullback_pct is not None:
        cfg.max_pullback_pct = args.max_pullback_pct
    if args.min_risk_pct is not None:
        cfg.min_risk_pct = args.min_risk_pct
    if args.pdf_sl_mode is not None:
        cfg.pdf_sl_mode = args.pdf_sl_mode
    if args.pdf_max_bem_pct is not None:
        cfg.pdf_max_bem_pct = args.pdf_max_bem_pct
    if args.pdf_max_bof_per_level is not None:
        cfg.pdf_max_bof_per_level = args.pdf_max_bof_per_level
    if args.kite_api_key:
        cfg.kite_api_key = args.kite_api_key
    if args.kite_access_token:
        cfg.kite_access_token = args.kite_access_token

    symbols = (
        [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
        if args.symbols.strip()
        else load_symbols_from_ledger(args.ledger)
    )
    feed = KiteLiveClient(cfg) if cfg.feed_source == "kite" else KiteFeedSimulator(cfg)
    engine = BOFLiveTradingEngine(cfg, feed)

    s_date = date.fromisoformat(args.start_date)
    e_date = date.fromisoformat(args.end_date)
    print(
        f"Starting BOFLiveTradingEngine | rule={cfg.bof_rule} | variant={cfg.variant} | sizing={cfg.sizing_mode} | mode={cfg.mode} | feed={cfg.feed_source} | workers={args.workers if cfg.feed_source=='sim' else 1} | syms={len(symbols)} | {s_date}..{e_date}",
        flush=True,
    )
    t0 = time.time()
    if cfg.mode == "paper" and cfg.feed_source == "sim" and args.workers > 1:
        trades = run_parallel_paper_sim(cfg, symbols, s_date, e_date, workers=args.workers)
    else:
        trades = engine.run(symbols, s_date, e_date)
    elapsed = time.time() - t0

    taken = [t for t in trades if t.slot_status == "TAKEN"]
    skipped = [t for t in trades if t.slot_status == "SKIPPED"]
    wins = [t for t in taken if t.net > 0]
    net_sum = sum(t.net for t in taken)
    gross_sum = sum(t.gross for t in taken)
    fric_sum = sum(t.fric for t in taken)
    r_sum = sum(t.r_val for t in taken)

    print(f"\n=== PAPER/LIVE ENGINE SUMMARY ({elapsed:.1f}s) ===", flush=True)
    print(f"Taken={len(taken)} | Skipped(Conc)={len(skipped)} | Wins={len(wins)} ({len(wins)/max(1,len(taken))*100:.1f}%) | SumR={r_sum:+.2f}R | Gross=Rs {gross_sum:,.2f} | Fric=Rs {fric_sum:,.2f} | Net=Rs {net_sum:,.2f}")

    by_yr = defaultdict(lambda: [0, 0, 0.0, 0.0])
    by_mo = defaultdict(lambda: [0, 0, 0.0, 0.0])
    by_side = defaultdict(lambda: [0, 0, 0.0, 0.0])
    by_out = defaultdict(int)
    by_tr = defaultdict(lambda: [0, 0, 0.0, 0.0])
    for t in taken:
        for bucket, k in ((by_yr, t.date[:4]), (by_mo, t.date[:7]), (by_side, t.side), (by_tr, f"{t.tr2 or 'NA'}->{t.side}")):
            bucket[k][0] += 1
            if t.net > 0:
                bucket[k][1] += 1
            bucket[k][2] += t.r_val
            bucket[k][3] += t.net
        by_out[t.outcome] += 1
    if len(by_yr) > 1:
        print("  --- Year-by-Year ---")
        for y in sorted(by_yr.keys()):
            n, w, rs, nt = by_yr[y]
            print(f"  {y}: Taken={n:3d} Wins={w:3d} ({w/max(1,n)*100:5.1f}%) R={rs:+6.2f}R Net=Rs {nt:10,.2f}")
    print("  --- Month-by-Month ---")
    for m in sorted(by_mo.keys()):
        n, w, rs, nt = by_mo[m]
        print(f"  {m}: Taken={n:3d} Wins={w:3d} ({w/max(1,n)*100:5.1f}%) R={rs:+6.2f}R Net=Rs {nt:10,.2f}")
    print("  By Side:", ", ".join(f"{k}: {v[0]} ({v[1]}W {v[1]/max(1,v[0])*100:.1f}%, {v[2]:+.2f}R, Rs {v[3]:,.0f})" for k, v in sorted(by_side.items())))
    print("  By Outcome:", ", ".join(f"{k}={v}" for k, v in sorted(by_out.items())))
    if any(t.tr2 for t in taken):
        print("  By Trend->Side:", ", ".join(f"{k}: {v[0]} ({v[1]}W, {v[2]:+.2f}R, Rs {v[3]:,.0f})" for k, v in sorted(by_tr.items())))

    out_p = Path(args.out_csv)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    if trades:
        with open(out_p, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(trades[0].__dict__.keys()))
            w.writeheader()
            w.writerows([t.__dict__ for t in trades])
        print(f"Saved {len(trades)} rows to {out_p}")


if __name__ == "__main__":
    main()
