"""Live & Replay Runner for Kite Paper Trading (3M-Opt SHORT + 0.1%-0.2% VRZ Band on FnO + Nifty 100)."""

from __future__ import annotations

import argparse
import csv
import gc
import json
import pickle
import subprocess
import sys
import threading
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from htf_sr import Candle, SRState
from live_engine.config import LiveEngineConfig
from live_engine.engine import ActivePosition, BOFLiveTradingEngine, CompletedTrade, format_trend_label
from paper_trading.core.fno_universe import fetch_live_fno_universe, load_cached_fno_universe
from live_engine.kite_feed import Bar1m
from paper_trading.core.kite_realtime_feed import (
    KiteHistoricalReplayFeed,
    KiteRealtimeFeed,
    sync_symbol_30m_and_recent_5m,
)
from paper_trading.core.openalgo_kite_bridge import OpenAlgoKiteBridge
from paper_trading.core.precalc_and_eod import (
    annotate_band_watches,
    apply_real_kite_order_charges,
    build_eod_trade_chart,
    run_eod_precalc,
    send_engine_live_email,
    send_live_paper_eod_email,
)
from paper_trading.core.s3_ledger import (
    hydrate_cache_5m_from_s3,
    hydrate_from_s3,
    sync_cache_5m_to_s3,
    sync_to_s3,
)

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_PRESET = "paper_trading/presets/pdf_strict_3m_opt_vrz_band_paper.json"


class ChartingLiveEngine(BOFLiveTradingEngine):
    """Extends `BOFLiveTradingEngine` with sub-second WebSocket tick execution, 5m SRState recording, and compounding."""

    def __init__(self, cfg: LiveEngineConfig, feed) -> None:
        super().__init__(cfg, feed)
        self.history_5m_states: dict[str, list[tuple[Candle, SRState]]] = {}
        self.day_1m_bars: dict[tuple[str, date], list[Bar1m]] = {}
        self.band_watches: list[dict] = []
        self._trade_lock = threading.RLock()
        eod_h, eod_m = map(int, self.cfg.eod_time.split(":"))
        self._eod_min_idx = (eod_h - 9) * 60 + (eod_m - 15)

    def _init_symbols(self, symbols: list[str], warmup_end_before: date) -> None:
        """Fast precalc snapshot boot (~2s) or memory-lean per-symbol warmup."""
        from datetime import timedelta
        from live_engine.engine import SymbolOnlineState
        from live_engine.indicators import create_htf_engine

        if self.cfg.use_kite_dynamic_leverage and hasattr(self.feed, "client") and hasattr(self.feed.client, "fetch_batch_leverages"):
            try:
                self.stock_leverage_cache = self.feed.client.fetch_batch_leverages(symbols)
                sample = ", ".join(f"{s}:{self.stock_leverage_cache[s]}x" for s in symbols[:4] if s in self.stock_leverage_cache)
                print(f"  [KiteMargin] Loaded dynamic MIS leverage for {len(self.stock_leverage_cache)} stocks ({sample})", flush=True)
            except Exception as exc:
                print(f"  [KiteMargin] Fallback to {self.cfg.leverage}x ({exc})", flush=True)

        # Fast-boot path: reuse EOD-precalculated SymbolOnlineState snapshot if <10 days old and symbols covered
        pkl_p = Path(self.cfg.live_state_dir) / "precalc_states_latest.pkl"
        if pkl_p.exists():
            try:
                snap = pickle.loads(pkl_p.read_bytes())
                as_of_d = date.fromisoformat(str(snap.get("as_of_date", "")))
                states_map = snap.get("states", {})
                # Only use directly when snapshot is up-to-date right before today (or latest gap <= 4 days)
                if (warmup_end_before - as_of_d).days in (1, 2, 3, 4) and all(s in states_map for s in symbols):
                    has_cache_mgr = hasattr(self.feed, "cache_mgr")
                    end_incl = warmup_end_before - timedelta(days=1)
                    for s in symbols:
                        st_obj = states_map[s]
                        if has_cache_mgr and as_of_d < end_incl and s in getattr(self.feed, "inst_by_sym", {}):
                            delta_bars = self.feed.cache_mgr.sync_symbol_5m(
                                self.feed.inst_by_sym[s], end_incl, warmup_calendar_days=(end_incl - as_of_d).days + 2
                            )
                            for b in delta_bars:
                                if as_of_d < b.d_val <= end_incl:
                                    c5 = st_obj.agg_5m.push_1m(b.d_val, b.m_idx, b.open, b.high, b.low, b.close, b.volume)
                                    if c5 is not None:
                                        st_obj.htf_state = st_obj.htf_eng.update(c5)
                                        st_obj.candles_5m.append(c5)
                                        st_obj.prev_c5 = c5
                            ce = st_obj.agg_5m.flush()
                            if ce is not None:
                                st_obj.htf_state = st_obj.htf_eng.update(ce)
                                st_obj.candles_5m.append(ce)
                                st_obj.prev_c5 = ce
                        st_obj.candles_5m = st_obj.candles_5m[-400:]
                        self.sym_states[s] = st_obj
                    print(f"  [KiteWarmup] Fast-loaded {len(symbols)} precalc states (as_of={as_of_d}) in <2s!", flush=True)
                    return
            except Exception as exc:
                print(f"  [KiteWarmup] Fast snapshot skipped ({exc}); falling back to full stream.", flush=True)

        has_30m_mgr = hasattr(self.feed, "cache_30m_mgr") and hasattr(self.feed, "cache_mgr")
        end_incl = warmup_end_before - timedelta(days=1)

        for idx, s in enumerate(symbols, start=1):
            st_obj = SymbolOnlineState(symbol=s, htf_eng=create_htf_engine(self.cfg.require_2h))
            self.sym_states[s] = st_obj
            if has_30m_mgr and s in getattr(self.feed, "inst_by_sym", {}):
                bars_30m, bars_5m = sync_symbol_30m_and_recent_5m(
                    self.feed.inst_by_sym[s],
                    self.feed.cache_30m_mgr,
                    self.feed.cache_mgr,
                    end_incl,
                    warmup_30m_days=self.cfg.warmup_30m_days,
                    warmup_5m_days=self.cfg.warmup_5m_days,
                )
                from live_engine.indicators import min_idx_to_dt
                for b30 in bars_30m:
                    c30 = Candle(min_idx_to_dt(b30.d_val, b30.m_idx), b30.open, b30.high, b30.low, b30.close, b30.volume)
                    st_obj.htf_state = st_obj.htf_eng.update(c30)
                bars_by_day: dict[date, list[Bar1m]] = {}
                for b in bars_5m:
                    if b.d_val < warmup_end_before:
                        bars_by_day.setdefault(b.d_val, []).append(b)
            else:
                bars_by_day = self.feed.load_warmup_1m([s], warmup_end_before, self.cfg.warmup_days).get(s, {})

            for d_val in sorted(bars_by_day.keys()):
                for b in bars_by_day[d_val]:
                    c5 = st_obj.agg_5m.push_1m(b.d_val, b.m_idx, b.open, b.high, b.low, b.close, b.volume)
                    if c5 is not None:
                        st_obj.htf_state = st_obj.htf_eng.update(c5)
                        st_obj.candles_5m.append(c5)
                        st_obj.prev_c5 = c5
                c5_end = st_obj.agg_5m.flush()
                if c5_end is not None:
                    st_obj.htf_state = st_obj.htf_eng.update(c5_end)
                    st_obj.candles_5m.append(c5_end)
                    st_obj.prev_c5 = c5_end
                if len(st_obj.candles_5m) > 800:
                    st_obj.candles_5m = st_obj.candles_5m[-400:]

            if idx % 25 == 0 or idx == len(symbols):
                gc.collect()
                print(f"  [KiteWarmup] Primed {idx}/{len(symbols)} stocks (30m={self.cfg.warmup_30m_days}d + 5m={self.cfg.warmup_5m_days}d)", flush=True)

    def _on_5m_state(self, sym: str, c5: Candle, htf_state: SRState) -> None:
        # Only retain today's intraday 5m states in RAM; EOD chart rebuilds prior days from cache_5m on disk
        if self._cur_day is not None and c5.timestamp.date() == self._cur_day:
            hist = self.history_5m_states.setdefault(sym, [])
            if not hist or hist[-1][0].timestamp != c5.timestamp:
                hist.append((c5, htf_state))

    def _on_1m_bar(self, sym: str, d_val: date, bar: Bar1m) -> None:
        self.day_1m_bars.setdefault((sym, d_val), []).append(bar)

    def _detect_pdf_strict_on_5m_close(self, st_obj, c5: Candle, hhmm: str):
        sig, h_out = super()._detect_pdf_strict_on_5m_close(st_obj, c5, hhmm)
        if sig is not None and not getattr(self.feed, "in_backfill", False):
            self.band_watches.append({
                "date": sig.d_val.isoformat(),
                "symbol": st_obj.symbol,
                "time": hhmm,
                "bo_time": sig.bo_hhmm,
                "fail_close_min": (int(hhmm[:2]) * 60 + int(hhmm[3:])) - (9 * 60 + 15),
                "side": sig.side,
                "vrz": sig.vrz,
                "near_lo": sig.near_lo,
                "near_hi": sig.near_hi,
                "sl": sig.sl,
                "trend": format_trend_label(sig.tr2),
            })
            print(
                f"  [BAND WATCH] {st_obj.symbol} {hhmm} VRZ={sig.vrz:.2f} "
                f"band=[{sig.near_lo:.2f}..{sig.near_hi:.2f}] SL={sig.sl:.2f}",
                flush=True,
            )
        return sig, h_out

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

    def _close_position(self, pos: ActivePosition, out_hhmm: str, exit_px: float, outcome: str) -> None:
        with self._trade_lock:
            super()._close_position(pos, out_hhmm, exit_px, outcome)

    def on_live_tick(self, sym: str, price: float, ts_dt: datetime) -> None:
        """Sub-second real-time check for WAIT_VRZ_BAND entry and ActivePosition SL/TP."""
        if not self.cfg.tick_band_execution or price <= 0 or self._cur_day is None:
            return
        if ts_dt.date() != self._cur_day:
            return
        m_idx = (ts_dt.hour * 60 + ts_dt.minute) - (9 * 60 + 15)
        if m_idx < 0 or m_idx >= 375:
            return
        hhmm = ts_dt.strftime("%H:%M")

        with self._trade_lock:
            # 1) Sub-second SL / TP / EOD check on open position
            pos = self.active_positions.get(sym)
            if pos is not None:
                pos.max_high_seen = max(pos.max_high_seen, price) if pos.max_high_seen > 0 else price
                pos.min_low_seen = min(pos.min_low_seen, price) if pos.min_low_seen > 0 else price
                is_long = pos.side == "LONG"
                if m_idx >= self._eod_min_idx:
                    self._close_position(pos, hhmm, price, "EOD")
                    del self.active_positions[sym]
                elif is_long:
                    if price <= pos.sl:
                        self._close_position(pos, hhmm, pos.sl, "SL")
                        del self.active_positions[sym]
                    elif price >= pos.tgt:
                        self._close_position(pos, hhmm, pos.tgt, "TP_FIX" if self.cfg.fixed_target_pct > 0 else "TP")
                        del self.active_positions[sym]
                else:
                    if price >= pos.sl:
                        self._close_position(pos, hhmm, pos.sl, "SL")
                        del self.active_positions[sym]
                    elif price <= pos.tgt:
                        self._close_position(pos, hhmm, pos.tgt, "TP_FIX" if self.cfg.fixed_target_pct > 0 else "TP")
                        del self.active_positions[sym]
                return

            # 2) Sub-second WAIT_VRZ_BAND entry check
            st_obj = self.sym_states.get(sym)
            if st_obj is None or not st_obj.pending_list:
                return
            keep_p = []
            for pend in st_obj.pending_list:
                if pend.stage != "WAIT_VRZ_BAND":
                    keep_p.append(pend)
                    continue
                if hhmm >= self.cfg.cutoff_time:
                    continue
                is_long = pend.side == "LONG"
                if (is_long and price <= pend.sl) or (not is_long and price >= pend.sl):
                    continue
                if hhmm < self.cfg.start_time:
                    keep_p.append(pend)
                    continue
                if pend.near_lo <= price <= pend.near_hi:
                    if self.cfg.max_concurrent > 0 and len(self.active_positions) >= self.cfg.max_concurrent:
                        continue
                    fill_px = round(price, 2)
                    risk_ps = (fill_px - pend.sl) if is_long else (pend.sl - fill_px)
                    if risk_ps <= 0 or (self.cfg.min_risk_pct > 0 and fill_px > 0 and (risk_ps / fill_px * 100.0) < self.cfg.min_risk_pct):
                        continue
                    tgt_px = self._resolve_pdf_target(st_obj.candles_5m, pend.side, fill_px, risk_ps)
                    if tgt_px is None:
                        continue
                    qty = self._compute_qty(fill_px, pend.sl, pend.side, symbol=sym)
                    if qty <= 0:
                        continue
                    oid = self.feed.place_order(sym, "BUY" if is_long else "SELL", qty, order_type="MARKET", tag="BOF30M_TICK")
                    self.active_positions[sym] = ActivePosition(
                        symbol=sym, d_val=pend.d_val, side=pend.side, bo_hhmm=pend.bo_hhmm,
                        fail_hhmm=pend.fail_hhmm, conf_hhmm=pend.conf_hhmm, in_hhmm=hhmm, in_min=m_idx,
                        vrz=pend.vrz, entry=fill_px, sl=pend.sl, tgt=tgt_px, qty=qty, mom=pend.mom,
                        order_id=oid, tr2=pend.tr2, tr5=pend.tr5, tr6=pend.tr6,
                        b1_high=pend.b1_high, b1_low=pend.b1_low,
                        max_high_seen=fill_px, min_low_seen=fill_px,
                    )
                    print(
                        f"  [TICK ENTRY] {sym} {pend.side} qty={qty} @ {fill_px:.2f} ({ts_dt.strftime('%H:%M:%S')}) "
                        f"| SL={pend.sl:.2f} TGT={tgt_px:.2f} VRZ={pend.vrz:.2f}",
                        flush=True,
                    )
                else:
                    keep_p.append(pend)
            st_obj.pending_list = keep_p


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


def _trigger_auto_shutdown() -> None:
    if sys.platform.startswith("linux"):
        print("[Auto-Shutdown] EOD email & next-day precalc finished. Issuing `sudo /sbin/shutdown -h +1`...", flush=True)
        subprocess.run(["sudo", "/sbin/shutdown", "-h", "+1", "BOF30M daily session complete"], check=False)
    else:
        print("[Auto-Shutdown] Requested, skipped on non-Linux local host.", flush=True)


def main() -> None:
    p = argparse.ArgumentParser(description="BOF 30m VRZ Kite Paper Trading & EOD Precalc Runner")
    p.add_argument("--task", choices=["session", "eod-prep", "replay"], default="session")
    p.add_argument("--config", default=DEFAULT_PRESET)
    p.add_argument("--date", default="", help="Target YYYY-MM-DD (defaults to today IST)")
    p.add_argument("--symbols", default="", help="Optional comma-separated symbol subset for smoke testing")
    p.add_argument("--universe-source", choices=["fno", "fno_n100"], default=None)
    p.add_argument("--entry-vrz-min-pct", type=float, default=None)
    p.add_argument("--entry-vrz-max-pct", type=float, default=None)
    p.add_argument("--tick-band-execution", action=argparse.BooleanOptionalAction, default=None)
    p.add_argument("--cutoff-time", default=None)
    p.add_argument("--eod-time", default=None)
    p.add_argument("--dry-run-email", action="store_true", default=False)
    p.add_argument("--skip-post-eod-prep", action="store_true", default=False)
    p.add_argument("--auto-shutdown", action=argparse.BooleanOptionalAction, default=None)
    args = p.parse_args()

    cfg = LiveEngineConfig.from_json(ROOT / args.config if not Path(args.config).is_absolute() else args.config)
    if args.universe_source is not None:
        cfg.universe_source = args.universe_source
    if args.entry_vrz_min_pct is not None:
        cfg.entry_vrz_min_pct = args.entry_vrz_min_pct
    if args.entry_vrz_max_pct is not None:
        cfg.entry_vrz_max_pct = args.entry_vrz_max_pct
    if args.tick_band_execution is not None:
        cfg.tick_band_execution = args.tick_band_execution
    if args.cutoff_time is not None:
        cfg.cutoff_time = args.cutoff_time
    if args.eod_time is not None:
        cfg.eod_time = args.eod_time
    if args.auto_shutdown is not None:
        cfg.auto_shutdown_after_eod = args.auto_shutdown

    run_d = date.fromisoformat(args.date) if args.date else datetime.now(IST).date()
    bridge = OpenAlgoKiteBridge(
        openalgo_dir=cfg.openalgo_dir,
        env_path=cfg.openalgo_env_path,
        db_path=cfg.openalgo_db_path,
        username=cfg.kite_username,
    )

    if args.task == "eod-prep":
        print(f"[Task: eod-prep] Refreshing {cfg.universe_source} list & precomputing VRZ/swings/trends for {run_d}...", flush=True)
        run_eod_precalc(cfg, target_date=run_d, bridge=bridge)
        return

    try:
        instruments = fetch_live_fno_universe(
            cfg.live_state_dir,
            cfg.fno_instruments_url,
            cfg.nse_instruments_url,
            save_date=run_d,
            include_nifty100=(cfg.universe_source == "fno_n100"),
            nifty100_url=cfg.nifty100_csv_url,
        )
    except Exception:
        instruments = load_cached_fno_universe(cfg.live_state_dir)
    if args.symbols.strip():
        want = {s.strip().upper() for s in args.symbols.split(",") if s.strip()}
        instruments = [x for x in instruments if x.symbol in want]
    symbols = [x.symbol for x in instruments]
    print(
        f"[KitePaper] Task={args.task} | Date={run_d} | Universe={cfg.universe_source} ({len(symbols)}) "
        f"| Band={cfg.entry_vrz_min_pct*100:.2f}%-{cfg.entry_vrz_max_pct*100:.2f}% | SubSecTick={cfg.tick_band_execution}",
        flush=True,
    )

    if args.task == "session":
        if cfg.s3_enabled:
            hydrate_from_s3(cfg.live_state_dir, mode=cfg.mode, bucket=cfg.s3_bucket, strategy_prefix=cfg.s3_strategy_prefix)
            if cfg.s3_sync_cache:
                hydrate_cache_5m_from_s3(Path(cfg.live_state_dir) / "cache_5m", bucket=cfg.s3_bucket, strategy_prefix=cfg.s3_strategy_prefix)
        cfg.capital = _load_and_init_equity(cfg, run_d)
        feed = KiteRealtimeFeed(cfg, instruments, bridge=bridge)
        eng = ChartingLiveEngine(cfg, feed)
        if cfg.tick_band_execution:
            feed.set_tick_callback(eng.on_live_tick)
        send_engine_live_email(cfg, len(symbols), cfg.capital, bridge=bridge, dry_run=args.dry_run_email)
    else:
        feed = KiteHistoricalReplayFeed(cfg, instruments, bridge=bridge)
        eng = ChartingLiveEngine(cfg, feed)

    trades = eng.run(symbols, run_d, run_d)
    taken = [t for t in trades if t.slot_status == "TAKEN"]

    charges_summary = apply_real_kite_order_charges(cfg, taken, bridge=bridge)
    # Re-sync compounding capital if real Kite API charges differed from local estimate
    if cfg.compound_yearly and taken:
        base_eq = _load_and_init_equity(cfg, run_d)
        cfg.capital = max(1000.0, round(base_eq + sum(t.net for t in taken), 2))

    charts_dir = Path(cfg.live_state_dir) / "charts"
    chart_paths: list[Path] = []
    for t in taken:
        hist_pairs = eng.history_5m_states.get(t.symbol, [])
        # Reconstruct prior warmup 5m SRStates from cache_5m on disk if not kept in RAM
        if hist_pairs and all(c.timestamp.date() == run_d for c, _ in hist_pairs) and hasattr(feed, "client"):
            from datetime import timedelta
            from live_engine.indicators import Candle5mAggregator, create_htf_engine
            inst = getattr(feed, "inst_by_sym", {}).get(t.symbol)
            if inst is not None:
                # Reconstruct full 5m bars from earliest VRZ pivot day (up to 90d) for complete trade chart
                st_last = eng.sym_states[t.symbol].htf_state
                lvs = [*(st_last.highest_levels[:3] if st_last else ()), *(st_last.lowest_levels[:3] if st_last else ())]
                first_d = min((lv.pivot_time_30m.date() for lv in lvs), default=run_d - timedelta(days=10))
                dt_from = datetime(first_d.year, first_d.month, first_d.day, 9, 15, 0, tzinfo=IST)
                dt_to = datetime(run_d.year, run_d.month, run_d.day, 15, 30, 0, tzinfo=IST) - timedelta(days=1)
                warm_bars = feed.client.fetch_candles(t.symbol, inst.instrument_token, "5minute", dt_from, dt_to) if first_d < run_d else []
                agg_tmp = Candle5mAggregator()
                htf_tmp = create_htf_engine(cfg.require_2h)
                rebuilt = []
                last_d_tmp = None
                for b in warm_bars:
                    if last_d_tmp is not None and b.d_val != last_d_tmp:
                        ce = agg_tmp.flush()
                        if ce is not None:
                            st_tmp = htf_tmp.update(ce)
                            rebuilt.append((ce, st_tmp))
                    last_d_tmp = b.d_val
                    c5_tmp = agg_tmp.push_1m(b.d_val, b.m_idx, b.open, b.high, b.low, b.close, b.volume)
                    if c5_tmp is not None:
                        st_tmp = htf_tmp.update(c5_tmp)
                        rebuilt.append((c5_tmp, st_tmp))
                ce = agg_tmp.flush()
                if ce is not None:
                    st_tmp = htf_tmp.update(ce)
                    rebuilt.append((ce, st_tmp))
                hist_pairs = rebuilt + hist_pairs

        cp = build_eod_trade_chart(
            t,
            hist_pairs,
            eng.day_1m_bars.get((t.symbol, run_d), []),
            charts_dir,
            cfg,
        )
        if cp is not None:
            chart_paths.append(cp)

    if args.task == "session":
        _persist_session_results(cfg, run_d, taken, cfg.capital)

    annotated_watches = annotate_band_watches(eng.band_watches, trades, eng.day_1m_bars, cfg)
    send_live_paper_eod_email(
        cfg,
        taken,
        chart_paths,
        run_d,
        universe_count=len(symbols),
        equity_after=cfg.capital,
        bridge=bridge,
        dry_run=args.dry_run_email,
        charges_summary=charges_summary,
        band_watches=annotated_watches,
    )

    if args.task == "session" and not args.skip_post_eod_prep:
        print("[Post-Session] Refreshing universe & running EOD precalculation for next session...", flush=True)
        run_eod_precalc(cfg, target_date=run_d, instruments=instruments, bridge=bridge)
        if cfg.s3_enabled:
            sync_to_s3(
                cfg.live_state_dir, run_d, mode=cfg.mode,
                bucket=cfg.s3_bucket, strategy_prefix=cfg.s3_strategy_prefix,
                chart_paths=chart_paths,
            )
            if cfg.s3_sync_cache:
                sync_cache_5m_to_s3(Path(cfg.live_state_dir) / "cache_5m", bucket=cfg.s3_bucket, strategy_prefix=cfg.s3_strategy_prefix)
        if cfg.auto_shutdown_after_eod:
            _trigger_auto_shutdown()


if __name__ == "__main__":
    main()
