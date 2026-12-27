"""Live & Replay Runner for Kite Paper Trading (3M-Opt SHORT + 0.1%-0.2% VRZ Band on Daily FnO Universe)."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from htf_sr import Candle, SRState
from live_engine.config import LiveEngineConfig
from live_engine.engine import BOFLiveTradingEngine, CompletedTrade
from live_engine.fno_universe import fetch_live_fno_universe, load_cached_fno_universe
from live_engine.kite_feed import Bar1m
from live_engine.kite_realtime_feed import KiteHistoricalReplayFeed, KiteRealtimeFeed
from live_engine.openalgo_kite_bridge import OpenAlgoKiteBridge
from live_engine.precalc_and_eod import build_eod_trade_chart, run_eod_precalc, send_live_paper_eod_email

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_PRESET = "live_engine/presets/pdf_strict_3m_opt_vrz_band_paper.json"


class ChartingLiveEngine(BOFLiveTradingEngine):
    """Extends `BOFLiveTradingEngine` via hooks to record 5m SRStates, 1m session bars, and compounding."""

    def __init__(self, cfg: LiveEngineConfig, feed) -> None:
        super().__init__(cfg, feed)
        self.history_5m_states: dict[str, list[tuple[Candle, SRState]]] = {}
        self.day_1m_bars: dict[tuple[str, date], list[Bar1m]] = {}

    def _on_5m_state(self, sym: str, c5: Candle, htf_state: SRState) -> None:
        hist = self.history_5m_states.setdefault(sym, [])
        if not hist or hist[-1][0].timestamp != c5.timestamp:
            hist.append((c5, htf_state))
            if len(hist) > 4000:
                self.history_5m_states[sym] = hist[-3000:]

    def _on_1m_bar(self, sym: str, d_val: date, bar: Bar1m) -> None:
        self.day_1m_bars.setdefault((sym, d_val), []).append(bar)

    def _on_trade_closed(self, trade: CompletedTrade) -> None:
        if trade.slot_status == "TAKEN":
            if self.cfg.compound_yearly:
                self.cfg.capital = max(1000.0, round(self.cfg.capital + trade.net, 2))
            print(
                f"  [PAPER EXIT] {trade.symbol} {trade.side} {trade.outcome} @ {trade.exit_px:.2f} "
                f"({trade.out_time}) | Max/Min: {trade.max_fav_pct:+.2f}%/{trade.min_adv_pct:+.2f}% "
                f"| Net Rs.{trade.net:,.2f} | Equity Rs.{self.cfg.capital:,.2f}",
                flush=True,
            )


def _load_and_init_equity(cfg: LiveEngineConfig, run_date: date) -> float:
    state_p = Path(cfg.live_state_dir) / "paper_state.json"
    if state_p.exists() and cfg.compound_yearly:
        st = json.loads(state_p.read_text(encoding="utf-8"))
        if int(st.get("year", run_date.year)) == run_date.year:
            return float(st.get("equity", cfg.capital))
    return cfg.capital


def _persist_session_results(cfg: LiveEngineConfig, run_date: date, trades: list[CompletedTrade], equity_after: float) -> None:
    state_dir = Path(cfg.live_state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    state_p = state_dir / "paper_state.json"
    state_p.write_text(
        json.dumps({"year": run_date.year, "last_date": run_date.isoformat(), "equity": round(equity_after, 2)}, indent=2),
        encoding="utf-8",
    )

    if trades:
        csv_p = state_dir / "paper_trades.csv"
        exists = csv_p.exists()
        fields = list(asdict(trades[0]).keys())
        with open(csv_p, "a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=fields)
            if not exists:
                w.writeheader()
            for t in trades:
                w.writerow(asdict(t))


def main() -> None:
    p = argparse.ArgumentParser(description="BOF 30m VRZ Kite Paper Trading & EOD Precalc Runner")
    p.add_argument("--task", choices=["session", "eod-prep", "replay"], default="session")
    p.add_argument("--config", default=DEFAULT_PRESET)
    p.add_argument("--date", default="", help="Target YYYY-MM-DD (defaults to today IST)")
    p.add_argument("--symbols", default="", help="Optional comma-separated symbol subset for smoke testing")
    p.add_argument("--entry-vrz-min-pct", type=float, default=None)
    p.add_argument("--entry-vrz-max-pct", type=float, default=None)
    p.add_argument("--cutoff-time", default=None)
    p.add_argument("--eod-time", default=None)
    p.add_argument("--dry-run-email", action="store_true", default=False)
    p.add_argument("--skip-post-eod-prep", action="store_true", default=False)
    args = p.parse_args()

    cfg = LiveEngineConfig.from_json(ROOT / args.config if not Path(args.config).is_absolute() else args.config)
    if args.entry_vrz_min_pct is not None:
        cfg.entry_vrz_min_pct = args.entry_vrz_min_pct
    if args.entry_vrz_max_pct is not None:
        cfg.entry_vrz_max_pct = args.entry_vrz_max_pct
    if args.cutoff_time is not None:
        cfg.cutoff_time = args.cutoff_time
    if args.eod_time is not None:
        cfg.eod_time = args.eod_time

    run_d = date.fromisoformat(args.date) if args.date else datetime.now(IST).date()
    bridge = OpenAlgoKiteBridge(
        openalgo_dir=cfg.openalgo_dir,
        env_path=cfg.openalgo_env_path,
        db_path=cfg.openalgo_db_path,
        username=cfg.kite_username,
    )

    if args.task == "eod-prep":
        print(f"[Task: eod-prep] Refreshing FnO list & precomputing VRZ/swings/trends for {run_d}...", flush=True)
        run_eod_precalc(cfg, target_date=run_d, bridge=bridge)
        return

    try:
        instruments = fetch_live_fno_universe(cfg.live_state_dir, cfg.fno_instruments_url, cfg.nse_instruments_url, save_date=run_d)
    except Exception:
        instruments = load_cached_fno_universe(cfg.live_state_dir)
    if args.symbols.strip():
        want = {s.strip().upper() for s in args.symbols.split(",") if s.strip()}
        instruments = [x for x in instruments if x.symbol in want]
    symbols = [x.symbol for x in instruments]
    print(
        f"[KitePaper] Task={args.task} | Date={run_d} | FnO Symbols={len(symbols)} "
        f"| Band={cfg.entry_vrz_min_pct*100:.2f}%-{cfg.entry_vrz_max_pct*100:.2f}%",
        flush=True,
    )

    if args.task == "session":
        cfg.capital = _load_and_init_equity(cfg, run_d)
        feed = KiteRealtimeFeed(cfg, instruments, bridge=bridge)
    else:
        feed = KiteHistoricalReplayFeed(cfg, instruments, bridge=bridge)

    eng = ChartingLiveEngine(cfg, feed)
    trades = eng.run(symbols, run_d, run_d)
    taken = [t for t in trades if t.slot_status == "TAKEN"]

    charts_dir = Path(cfg.live_state_dir) / "charts"
    chart_paths: list[Path] = []
    for t in taken:
        cp = build_eod_trade_chart(
            t,
            eng.history_5m_states.get(t.symbol, []),
            eng.day_1m_bars.get((t.symbol, run_d), []),
            charts_dir,
            cfg,
        )
        if cp is not None:
            chart_paths.append(cp)

    if args.task == "session":
        _persist_session_results(cfg, run_d, taken, cfg.capital)

    send_live_paper_eod_email(
        cfg,
        taken,
        chart_paths,
        run_d,
        universe_count=len(symbols),
        equity_after=cfg.capital,
        bridge=bridge,
        dry_run=args.dry_run_email,
    )

    if args.task == "session" and not args.skip_post_eod_prep:
        print("[Post-Session] Refreshing FnO universe & running EOD precalculation for next session...", flush=True)
        run_eod_precalc(cfg, target_date=run_d, instruments=instruments, bridge=bridge)


if __name__ == "__main__":
    main()
