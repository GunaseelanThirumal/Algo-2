"""Build compact 10-Year (2016-2026) PDF-strict raw signals + signal-day 1m bars micro-cache.

Enables 1-2 second dynamic recalculation of ANY entry, SL, target, filter, or compounding rule.
"""

from __future__ import annotations

import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from htf_sr import Candle
from live_engine.config import LiveEngineConfig
from live_engine.engine import BOFLiveTradingEngine, SymbolOnlineState
from live_engine.indicators import (
    create_htf_engine,
    detect_confirmed_swings_2bar,
    min_idx_to_hhmm,
)
from live_engine.kite_feed import Bar1m, KiteFeedSimulator, MarketDataFeed
from live_engine.run_engine import load_symbols_from_ledger

START_DATE = date(2016, 1, 1)
END_DATE = date(2026, 12, 1)


def _raw_cfg() -> LiveEngineConfig:
    return LiveEngineConfig(
        mode="paper",
        feed_source="sim",
        bof_rule="pdf_strict",
        variant="all",
        side="ALL",
        require_2h=False,
        entry_vrz_min_pct=0.0,
        entry_vrz_max_pct=0.0,
        sl_pct=0.0,
        pdf_sl_mode="extreme",
        pdf_max_bof_per_level=1,
        start_time="09:15",
        cutoff_time="15:10",
        eod_time="15:10",
        min_trend_control=0.0,
        min_breakout_speed=0.0,
        max_breakout_speed=0.0,
        min_ext_ratio=0.0,
        max_pullback_pct=0.0,
        min_risk_pct=0.0,
        sizing_mode="risk1",
        max_concurrent=0,
        warmup_days=250,
    )


class _SignalCaptureEngine(BOFLiveTradingEngine):
    """Captures every raw causal b1/b2 PDF signal at b2 close without opening/blocking positions."""

    def __init__(self, cfg: LiveEngineConfig, feed: MarketDataFeed) -> None:
        super().__init__(cfg, feed)
        self.raw_events: list[dict] = []

    def _detect_pdf_strict_on_5m_close(self, st_obj: SymbolOnlineState, c5: Candle, hhmm: str):
        prev_pending = list(st_obj.pdf_pending)
        sig, h_out = super()._detect_pdf_strict_on_5m_close(st_obj, c5, hhmm)
        if sig is not None:
            b1_match = None
            for item in prev_pending:
                if item.side == sig.side and item.b1.timestamp.strftime("%H:%M") == sig.bo_hhmm and round(item.vrz, 2) == sig.vrz:
                    b1_match = item.b1
                    break
            if b1_match is not None:
                is_long = sig.side == "LONG"
                swings = detect_confirmed_swings_2bar(st_obj.candles_5m, len(st_obj.candles_5m) - 1, lookback=self.cfg.lookback_bars)
                want_type = "SH" if is_long else "SL"
                cand_swings = [round(px, 2) for (typ, _, px) in reversed(swings) if typ == want_type and px > 0][:12]
                m_hh, m_mm = map(int, hhmm.split(":"))
                fail_close_min = (m_hh * 60 + m_mm) - (9 * 60 + 15)
                self.raw_events.append({
                    "symbol": st_obj.symbol,
                    "date": sig.d_val.isoformat(),
                    "bo_time": sig.bo_hhmm,
                    "fail_time": sig.fail_hhmm,
                    "fail_close_time": hhmm,
                    "fail_close_min": fail_close_min,
                    "side": sig.side,
                    "vrz": round(item.vrz, 4),
                    "b1_high": round(b1_match.high, 2),
                    "b1_low": round(b1_match.low, 2),
                    "b2_high": round(c5.high, 2),
                    "b2_low": round(c5.low, 2),
                    "b2_close": round(c5.close, 2),
                    "tr2": sig.tr2,
                    "tr5": sig.tr5,
                    "tr6": sig.tr6,
                    "rel_mom": round(sig.mom.rel_mom, 4),
                    "ctrl_ratio": round(sig.mom.ctrl_ratio, 4),
                    "ext_ratio": round(sig.mom.ext_ratio, 4),
                    "last_pb": round(sig.mom.last_pb, 4),
                    "priority_score": round(sig.mom.priority_score, 6),
                    "swings_json": ",".join(str(x) for x in cand_swings),
                })
        return sig, h_out

    def run(self, symbols: list[str], start_date: date, end_date: date):
        self._init_symbols(symbols, start_date)
        eod_h, eod_m = map(int, self.cfg.eod_time.split(":"))
        eod_min_idx = (eod_h - 9) * 60 + (eod_m - 15)
        for d_val, m_idx, hhmm, tick in self.feed.iter_minute_ticks(symbols, start_date, end_date):
            if self._cur_day is not None and d_val != self._cur_day:
                for st_obj in self.sym_states.values():
                    c5_end = st_obj.agg_5m.flush()
                    if c5_end is not None:
                        st_obj.htf_state = st_obj.htf_eng.update(c5_end)
                        st_obj.candles_5m.append(c5_end)
                        st_obj.prev_c5 = c5_end
                    st_obj.pdf_pending.clear()
            self._cur_day = d_val
            for sym, bar in tick.items():
                st_obj = self.sym_states[sym]
                c5 = st_obj.agg_5m.push_1m(bar.d_val, bar.m_idx, bar.open, bar.high, bar.low, bar.close, bar.volume)
                if c5 is not None:
                    st_obj.htf_state = st_obj.htf_eng.update(c5)
                    st_obj.candles_5m.append(c5)
                    if len(st_obj.candles_5m) > 800:
                        st_obj.candles_5m = st_obj.candles_5m[-400:]
                    if m_idx < eod_min_idx:
                        self._detect_pdf_strict_on_5m_close(st_obj, c5, hhmm)
                    else:
                        st_obj.pdf_pending.clear()
                        st_obj.prev_c5 = c5
        return []


def _worker_capture_chunk(syms: list[str]) -> tuple[list[dict], list[tuple]]:
    cfg = _raw_cfg()
    base_feed = KiteFeedSimulator(cfg)
    hhmm_lut = [min_idx_to_hhmm(m) for m in range(375)]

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

    class _ChunkFeed(MarketDataFeed):
        def __init__(self, s: str) -> None:
            self.s = s
        def load_warmup_1m(self, symbols: list[str], end_before: date, warmup_days: int = 20):
            return {self.s: {}}
        def iter_minute_ticks(self, symbols: list[str], s_dt: date, e_dt: date):
            td = trade_by_sym[self.s]
            for d_val in trade_days_all:
                dm = td.get(d_val)
                if not dm:
                    continue
                for mi in sorted(dm.keys()):
                    yield d_val, mi, hhmm_lut[mi], {self.s: Bar1m(self.s, d_val, mi, hhmm_lut[mi], *dm[mi])}
        def place_order(self, *a, **kw) -> str:
            return "SIM"

    all_events: list[dict] = []
    sig_m1_rows: list[tuple] = []
    for s in syms:
        eng = _SignalCaptureEngine(cfg, _ChunkFeed(s))
        eng.run([s], START_DATE, END_DATE)
        all_events.extend(eng.raw_events)
        sig_dates = sorted({date.fromisoformat(ev["date"]) for ev in eng.raw_events})
        td = trade_by_sym[s]
        for d_val in sig_dates:
            dm = td.get(d_val)
            if not dm:
                continue
            d_str = d_val.isoformat()
            for mi in sorted(dm.keys()):
                o, h, l, c, _ = dm[mi]
                sig_m1_rows.append((s, d_str, mi, round(o, 2), round(h, 2), round(l, 2), round(c, 2)))
    return all_events, sig_m1_rows


def main() -> None:
    t0 = time.time()
    syms = load_symbols_from_ledger(str(ROOT / "output" / "combined_n100_fno_10y_30m_only_lens.html"))
    workers = 8
    chunk_size = 4
    chunks = [syms[i : i + chunk_size] for i in range(0, len(syms), chunk_size)]
    print(f"Extracting 10Y (2016-2026) PDF-strict raw signals & signal-day 1m cache ({len(syms)} symbols, {len(chunks)} batches, {workers} workers)...", flush=True)

    events_all: list[dict] = []
    m1_all: list[tuple] = []
    done = 0
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_worker_capture_chunk, ch): len(ch) for ch in chunks}
        for fut in as_completed(futs):
            evs, m1s = fut.result()
            events_all.extend(evs)
            m1_all.extend(m1s)
            done += futs[fut]
            pct = done / max(1, len(syms)) * 100.0
            bar = "#" * int(pct // 5) + "-" * (20 - int(pct // 5))
            print(f"  [MicroCache] [{bar}] {done:3d}/{len(syms)} ({pct:5.1f}%) | {time.time()-t0:5.0f}s | signals={len(events_all):,}", flush=True)

    sig_df = pd.DataFrame(events_all).sort_values(["date", "fail_close_min", "symbol"]).reset_index(drop=True)
    m1_df = pd.DataFrame(m1_all, columns=["symbol", "date", "m_idx", "open", "high", "low", "close"])

    sig_path = ROOT / "output" / "pdf_strict_10y_signals.parquet"
    m1_path = ROOT / "output" / "pdf_strict_10y_m1_bars.parquet"
    sig_df.to_parquet(sig_path, index=False, compression="snappy")
    m1_df.to_parquet(m1_path, index=False, compression="snappy")
    print(f"Saved {len(sig_df):,} signals -> {sig_path} ({sig_path.stat().st_size/1024/1024:.1f} MB)", flush=True)
    print(f"Saved {len(m1_df):,} signal-day 1m bars -> {m1_path} ({m1_path.stat().st_size/1024/1024:.1f} MB) in {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
