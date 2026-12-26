"""Build 3-month (plus 1-month Aug buffer) charts using BOFLiveTradingEngine directly and run Zero-Lookahead Proof."""

from __future__ import annotations

import csv
import json
import re
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from htf_sr import Candle, HTFLevel, HTFSRConfig, SRState
from live_engine.config import LiveEngineConfig
from live_engine.engine import BOFLiveTradingEngine
from live_engine.indicators import create_htf_engine, min_idx_to_dt, min_idx_to_hhmm
from live_engine.kite_feed import Bar1m, KiteFeedSimulator
from ttf_reversal.models import ReversalScenario, ReversalSignal, TTFState
from visualizer import build_verification_html

IST = ZoneInfo("Asia/Kolkata")
PLOT_START = date(2026, 8, 1)
TRADE_START = date(2026, 9, 1)
TRADE_END = date(2026, 12, 1)
CHARTS_DIR = ROOT / "charts" / "pdf_strict_3m_2026"


def _make_pdf_raw_cfg() -> LiveEngineConfig:
    return LiveEngineConfig(
        bof_rule="pdf_strict",
        variant="all",
        side="ALL",
        sizing_mode="risk1",
        sl_pct=0.0,
        fixed_target_pct=0.0,
        reward_r=3.0,
        min_trend_control=0.0,
        min_breakout_speed=0.0,
        max_breakout_speed=0.0,
        min_ext_ratio=0.0,
        max_pullback_pct=0.0,
        min_risk_pct=0.0,
        max_concurrent=0,
        pdf_sl_mode="extreme",
        pdf_max_bof_per_level=1,
    )


class InMemorySymbolFeed(KiteFeedSimulator):
    """Pre-sliced per-symbol feed matching KiteFeedSimulator semantics with zero repeated parquet reads."""

    def __init__(self, cfg: LiveEngineConfig, warm_sym: dict[date, list[Bar1m]], trade_cache: dict[date, dict[int, tuple[float, float, float, float, float]]], trade_days: list[date]) -> None:
        super().__init__(cfg)
        self._warm_sym = warm_sym
        self._trade_cache = trade_cache
        self._trade_days = trade_days

    def load_warmup_1m(self, symbols: list[str], end_before: date, warmup_days: int = 20) -> dict[str, dict[date, list[Bar1m]]]:
        sym = symbols[0]
        ds = sorted(self._warm_sym.keys())[-max(warmup_days + 10, 35):]
        return {sym: {d: self._warm_sym[d] for d in ds}}

    def iter_minute_ticks(self, symbols: list[str], start_date: date, end_date: date):
        sym = symbols[0]
        hhmm_lut = [min_idx_to_hhmm(m) for m in range(375)]
        for d_val in self._trade_days:
            if d_val < start_date or d_val > end_date:
                continue
            dm = self._trade_cache.get(d_val)
            if not dm:
                continue
            for m_idx in sorted(dm.keys()):
                o, h, l, c, v = dm[m_idx]
                yield d_val, m_idx, hhmm_lut[m_idx], {sym: Bar1m(sym, d_val, m_idx, hhmm_lut[m_idx], o, h, l, c, v)}


class ChartRecordingEngine(BOFLiveTradingEngine):
    """Runs exact BOFLiveTradingEngine logic while capturing Aug-Nov 5m bars, SRStates, 1m signal-day bars, and accepted signals."""

    def __init__(self, cfg: LiveEngineConfig, feed: InMemorySymbolFeed) -> None:
        super().__init__(cfg, feed)
        self.plot_c: list[Candle] = []
        self.plot_s: list[SRState] = []
        self.sig_meta: dict[tuple[str, str], tuple[Candle, Candle, HTFLevel, float]] = {}

    def _init_symbols(self, symbols: list[str], warmup_end_before: date) -> None:
        from live_engine.engine import SymbolOnlineState
        for s in symbols:
            self.sym_states[s] = SymbolOnlineState(symbol=s, htf_eng=create_htf_engine(self.cfg.require_2h))
        warm = self.feed.load_warmup_1m(symbols, warmup_end_before, self.cfg.warmup_days)
        for s in symbols:
            st_obj = self.sym_states[s]
            for d_val in sorted(warm.get(s, {}).keys()):
                for b in warm[s][d_val]:
                    c5 = st_obj.agg_5m.push_1m(b.d_val, b.m_idx, b.open, b.high, b.low, b.close, b.volume)
                    if c5 is not None:
                        st_obj.htf_state = st_obj.htf_eng.update(c5)
                        st_obj.candles_5m.append(c5)
                        st_obj.prev_c5 = c5
                        if c5.timestamp.date() >= PLOT_START and st_obj.htf_state is not None:
                            self.plot_c.append(c5)
                            self.plot_s.append(st_obj.htf_state)
                c5_end = st_obj.agg_5m.flush()
                if c5_end is not None:
                    st_obj.htf_state = st_obj.htf_eng.update(c5_end)
                    st_obj.candles_5m.append(c5_end)
                    st_obj.prev_c5 = c5_end
                    if c5_end.timestamp.date() >= PLOT_START and st_obj.htf_state is not None:
                        self.plot_c.append(c5_end)
                        self.plot_s.append(st_obj.htf_state)

    def _detect_pdf_strict_on_5m_close(self, st_obj, c5: Candle, hhmm: str):
        # Capture (c5, htf_state) for every closed 5m bar in the trade window
        if st_obj.htf_state is not None:
            self.plot_c.append(c5)
            self.plot_s.append(st_obj.htf_state)
        # Snapshot pending list before base method clears it so we know exact b1 & lv
        prev_pending = list(st_obj.pdf_pending)
        sig, h_out = super()._detect_pdf_strict_on_5m_close(st_obj, c5, hhmm)
        if sig is not None:
            for item in prev_pending:
                if item.side == sig.side and item.b1.timestamp.strftime("%H:%M") == sig.bo_hhmm and round(item.vrz, 2) == sig.vrz:
                    self.sig_meta[(sig.d_val.isoformat(), sig.fail_hhmm)] = (item.b1, c5, item.lv, item.vrz)
                    break
        return sig, h_out

    def _flush_day(self, last_bars: dict[str, Bar1m]) -> None:
        # Flush final 5m bar into plot_c/plot_s too before base flush clears agg
        for st_obj in self.sym_states.values():
            c5_end = st_obj.agg_5m.flush()
            if c5_end is not None:
                st_obj.htf_state = st_obj.htf_eng.update(c5_end)
                st_obj.candles_5m.append(c5_end)
                st_obj.prev_c5 = c5_end
                if st_obj.htf_state is not None:
                    self.plot_c.append(c5_end)
                    self.plot_s.append(st_obj.htf_state)
        super()._flush_day(last_bars)

    def run(self, symbols: list[str], start_date: date, end_date: date):
        self._init_symbols(symbols, start_date)
        eod_h, eod_m = map(int, self.cfg.eod_time.split(":"))
        eod_min_idx = (eod_h - 9) * 60 + (eod_m - 15)
        last_bars: dict[str, Bar1m] = {}
        for d_val, m_idx, hhmm, tick in self.feed.iter_minute_ticks(symbols, start_date, end_date):
            if self._cur_day is not None and d_val != self._cur_day:
                self._flush_day(last_bars)
                last_bars = {}
            self._cur_day = d_val
            last_bars.update(tick)
            pdf_entries = []
            for sym, bar in tick.items():
                st_obj = self.sym_states[sym]
                c5 = st_obj.agg_5m.push_1m(bar.d_val, bar.m_idx, bar.open, bar.high, bar.low, bar.close, bar.volume)
                if c5 is not None:
                    st_obj.htf_state = st_obj.htf_eng.update(c5)
                    st_obj.candles_5m.append(c5)
                    if len(st_obj.candles_5m) > 800:
                        st_obj.candles_5m = st_obj.candles_5m[-400:]
                    if m_idx < eod_min_idx:
                        sig, _ = self._detect_pdf_strict_on_5m_close(st_obj, c5, hhmm)
                        if sig is not None:
                            sig.symbol = sym
                            pdf_entries.append((sig, bar))
                    else:
                        if st_obj.htf_state is not None:
                            self.plot_c.append(c5)
                            self.plot_s.append(st_obj.htf_state)
                        st_obj.pdf_pending.clear()
                        st_obj.prev_c5 = c5

            for sym in list(self.active_positions.keys()):
                pos = self.active_positions[sym]
                bar = tick.get(sym)
                if bar is None or (bar.m_idx <= pos.in_min and not pos.check_entry_bar_exit):
                    continue
                is_long = pos.side == "LONG"
                if bar.m_idx >= eod_min_idx:
                    self._close_position(pos, hhmm, bar.close, "EOD")
                    del self.active_positions[sym]
                elif is_long:
                    if bar.low <= pos.sl:
                        self._close_position(pos, hhmm, pos.sl, "SL")
                        del self.active_positions[sym]
                    elif bar.high >= pos.tgt:
                        self._close_position(pos, hhmm, pos.tgt, "TP")
                        del self.active_positions[sym]
                else:
                    if bar.high >= pos.sl:
                        self._close_position(pos, hhmm, pos.sl, "SL")
                        del self.active_positions[sym]
                    elif bar.low <= pos.tgt:
                        self._close_position(pos, hhmm, pos.tgt, "TP")
                        del self.active_positions[sym]

            for pend, bar in pdf_entries:
                if pend.symbol in self.active_positions:
                    continue
                is_long = pend.side == "LONG"
                fill_px = round(bar.open, 2)
                risk_ps = (fill_px - pend.sl) if is_long else (pend.sl - fill_px)
                if risk_ps <= 0:
                    continue
                pend.entry = fill_px
                pend.tgt = round(fill_px + self.cfg.reward_r * risk_ps if is_long else fill_px - self.cfg.reward_r * risk_ps, 2)
                qty = self._compute_qty(pend.entry, pend.sl, pend.side)
                if qty <= 0:
                    continue
                oid = self.feed.place_order(pend.symbol, "BUY" if is_long else "SELL", qty, order_type="MARKET", tag="BOF30M_ENTRY")
                from live_engine.engine import ActivePosition
                pos = ActivePosition(
                    symbol=pend.symbol, d_val=pend.d_val, side=pend.side, bo_hhmm=pend.bo_hhmm,
                    fail_hhmm=pend.fail_hhmm, conf_hhmm=pend.conf_hhmm, in_hhmm=hhmm, in_min=bar.m_idx,
                    vrz=pend.vrz, entry=pend.entry, sl=pend.sl, tgt=pend.tgt, qty=qty, mom=pend.mom,
                    order_id=oid, tr2=pend.tr2,
                )
                if self.cfg.pdf_check_entry_bar_exit:
                    if is_long:
                        if bar.low <= pos.sl:
                            self._close_position(pos, hhmm, pos.sl, "SL")
                            continue
                        if bar.high >= pos.tgt:
                            self._close_position(pos, hhmm, pos.tgt, "TP")
                            continue
                    else:
                        if bar.high >= pos.sl:
                            self._close_position(pos, hhmm, pos.sl, "SL")
                            continue
                        if bar.low <= pos.tgt:
                            self._close_position(pos, hhmm, pos.tgt, "TP")
                            continue
                self.active_positions[pend.symbol] = pos
        if self._cur_day is not None:
            self._flush_day(last_bars)
        return self.completed_trades


def _worker_build_chart_chunk(syms: list[str]) -> list[tuple[str, int, int]]:
    cfg = _make_pdf_raw_cfg()
    base_feed = KiteFeedSimulator(cfg)

    # Load batch parquet ONCE for all symbols in chunk
    min_warm = TRADE_START - timedelta(days=int(cfg.warmup_days * 2.2) + 10)
    end_warm = TRADE_START - timedelta(days=1)
    warm_25, ds_25 = base_feed._load_range_compact(syms, 2025, max(min_warm, date(2025, 1, 1)), date(2025, 12, 31))
    warm_26, ds_26 = base_feed._load_range_compact(syms, 2026, date(2026, 1, 1), end_warm)
    trade_cache_all, trade_days = base_feed._load_range_compact(syms, 2026, TRADE_START, TRADE_END)
    htf_cfg = HTFSRConfig.v3_bof_preset(regime_method="none", require_2h_confirmation=False)
    hhmm_lut = [min_idx_to_hhmm(m) for m in range(375)]

    out_stats: list[tuple[str, int, int]] = []
    for sym in syms:
        warm_sym: dict[date, list[Bar1m]] = {}
        for d_val in ds_25:
            dm = warm_25.get((sym, d_val))
            if dm:
                warm_sym[d_val] = [Bar1m(sym, d_val, mi, hhmm_lut[mi], *dm[mi]) for mi in sorted(dm.keys())]
        for d_val in ds_26:
            dm = warm_26.get((sym, d_val))
            if dm:
                warm_sym[d_val] = [Bar1m(sym, d_val, mi, hhmm_lut[mi], *dm[mi]) for mi in sorted(dm.keys())]
        trade_sym = {d_val: trade_cache_all[(sym, d_val)] for d_val in trade_days if (sym, d_val) in trade_cache_all}

        sfeed = InMemorySymbolFeed(cfg, warm_sym, trade_sym, trade_days)
        eng = ChartRecordingEngine(cfg, sfeed)
        trades = eng.run([sym], TRADE_START, TRADE_END)
        if not trades or not eng.plot_c:
            continue

        # Map each completed trade cleanly onto its exact b2 index in plot_c
        idx_by_ts = {c.timestamp: i for i, c in enumerate(eng.plot_c)}
        sig_by_idx: dict[int, list[ReversalSignal]] = defaultdict(list)
        sig_days: set[date] = set()
        for t in trades:
            meta = eng.sig_meta.get((t.date, t.fail_time))
            if meta is None:
                continue
            b1, b2, lv, vrz = meta
            idx = idx_by_ts.get(b2.timestamp)
            if idx is None:
                continue
            sig_days.add(date.fromisoformat(t.date))
            sig_by_idx[idx].append(
                ReversalSignal(
                    level=lv,
                    scenario=ReversalScenario.BOF_STRICT,
                    touch_time=b1.timestamp,
                    reversal_time=b2.timestamp,
                    reversed_candle_high=b2.high,
                    reversed_candle_low=b2.low,
                    target_price=t.tgt,
                    target_pivot_time=None,
                    target_confirmed_at=None,
                    breakout_candle_high=b1.high,
                    breakout_candle_low=b1.low,
                    breakout_candle_close=b1.close,
                    reversed_candle_close=b2.close,
                    bem_pct=abs(b1.close - vrz) / vrz if vrz > 0 else 0.0,
                )
            )

        plot_t = [
            TTFState(as_of=c.timestamp + timedelta(minutes=5), new_signals=tuple(sig_by_idx.get(i, ())))
            for i, c in enumerate(eng.plot_c)
        ]
        plot_1m: list[Candle] = []
        for d_sig in sorted(sig_days):
            dm = trade_sym.get(d_sig, {})
            for mi in sorted(dm.keys()):
                o, h, l, c, v = dm[mi]
                plot_1m.append(Candle(timestamp=min_idx_to_dt(d_sig, mi), open=o, high=h, low=l, close=c, volume=v))

        out_chart = CHARTS_DIR / f"{sym}.html"
        build_verification_html(
            f"{sym} (Aug–Nov 2026 PDF)",
            eng.plot_c,
            eng.plot_s,
            htf_cfg,
            out_chart,
            ttf_states=plot_t,
            candles_1m=plot_1m,
        )
        out_stats.append((sym, len(eng.plot_c), len(trades)))

    return out_stats


class TruncatedFeed(KiteFeedSimulator):
    """Feed truncated strictly at `(cutoff_date, cutoff_min_idx)` so zero future bars exist in RAM."""

    def __init__(self, cfg: LiveEngineConfig, cutoff_date: date, cutoff_min_idx: int) -> None:
        super().__init__(cfg)
        self.cutoff_date = cutoff_date
        self.cutoff_min_idx = cutoff_min_idx

    def iter_minute_ticks(self, symbols: list[str], start_date: date, end_date: date):
        for d_val, m_idx, hhmm, tick in super().iter_minute_ticks(symbols, start_date, self.cutoff_date):
            if d_val > self.cutoff_date or (d_val == self.cutoff_date and m_idx > self.cutoff_min_idx):
                break
            yield d_val, m_idx, hhmm, tick


def _make_pdf_opt_cfg() -> LiveEngineConfig:
    return LiveEngineConfig(
        bof_rule="pdf_strict",
        variant="all",
        side="SHORT",
        sizing_mode="full",
        sl_pct=0.0,
        fixed_target_pct=0.0,
        reward_r=3.0,
        start_time="09:15",
        cutoff_time="14:00",
        min_trend_control=0.0,
        min_breakout_speed=0.7,
        max_breakout_speed=0.0,
        min_ext_ratio=0.0,
        max_pullback_pct=0.0,
        min_risk_pct=0.5,
        max_concurrent=1,
        pdf_sl_mode="extreme",
        pdf_max_bof_per_level=1,
    )


def run_zero_lookahead_proof(all_rows: list[dict], opt_rows: list[dict]) -> dict:
    """Execute 4 hard mathematical Zero-Lookahead Proofs across engine, raw 1m bars, and chart HTMLs."""
    print("\n=== RUNNING ZERO-LOOKAHEAD PROOF SUITE ===", flush=True)
    cfg_raw = _make_pdf_raw_cfg()
    cfg_opt = _make_pdf_opt_cfg()
    feed = KiteFeedSimulator(cfg_raw)

    # 1. Proof 1: Prefix-Cutoff Invariance across 15 diverse trades (12 from opt + 3 LONG from all)
    taken_opt = [r for r in opt_rows if r["slot_status"] == "TAKEN"]
    sample_pairs = [(r, cfg_opt) for r in (taken_opt[:4] + taken_opt[len(taken_opt)//2 : len(taken_opt)//2 + 4] + taken_opt[-4:])]
    long_samples = [r for r in all_rows if r["side"] == "LONG"]
    if long_samples:
        sample_pairs += [(r, cfg_raw) for r in (long_samples[0], long_samples[len(long_samples)//2], long_samples[-1])]

    p1_pass = 0
    for r, use_cfg in sample_pairs:
        sym = r["symbol"]
        d_val = date.fromisoformat(r["date"])
        hh, mm = map(int, r["in_time"].split(":"))
        in_min = (hh * 60 + mm) - (9 * 60 + 15)
        tfeed = TruncatedFeed(use_cfg, d_val, in_min)
        eng = BOFLiveTradingEngine(use_cfg, tfeed)
        tr_list = eng.run([sym], TRADE_START, d_val)
        match = None
        if sym in eng.active_positions:
            p = eng.active_positions[sym]
            if p.d_val == d_val and p.in_hhmm == r["in_time"]:
                match = ("ACTIVE", p.bo_hhmm, p.fail_hhmm, p.side, p.vrz, p.entry, p.sl, p.tr2)
        if match is None:
            for ct in tr_list:
                if ct.date == r["date"] and ct.in_time == r["in_time"]:
                    match = ("CLOSED", ct.bo_time, ct.fail_time, ct.side, ct.vrz, ct.entry, ct.sl, ct.tr2)
                    break
        assert match is not None, f"Missing trade in truncated run: {sym} {r['date']} {r['in_time']}"
        assert match[1] == r["bo_time"] and match[2] == r["fail_time"], f"BO/Fail mismatch for {sym}"
        assert match[3] == r["side"] and abs(match[4] - float(r["vrz"])) < 1e-6, f"Side/VRZ mismatch for {sym}"
        assert abs(match[5] - float(r["entry"])) < 1e-6 and abs(match[6] - float(r["sl"])) < 1e-6, f"Entry/SL mismatch for {sym}"
        p1_pass += 1
    print(f"  [Proof 1 PASS] Prefix-Cutoff Invariance: {p1_pass}/{len(sample_pairs)} trades bit-for-bit identical when feed is deleted after entry minute.", flush=True)

    # 2. Proof 2: Raw 1m Bar Entry/SL/Target/SL-First Audit across ALL 3,273 signals
    syms_all = sorted({r["symbol"] for r in all_rows})
    cache_1m, _ = feed._load_range_compact(syms_all, 2026, TRADE_START, TRADE_END)
    p2_checked = 0
    for r in all_rows:
        sym = r["symbol"]
        d_val = date.fromisoformat(r["date"])
        dm = cache_1m[(sym, d_val)]
        fh, fm = map(int, r["fail_time"].split(":"))
        ih, im = map(int, r["in_time"].split(":"))
        oh, om = map(int, r["out_time"].split(":"))
        fail_min = (fh * 60 + fm) - (9 * 60 + 15)
        in_min = (ih * 60 + im) - (9 * 60 + 15)
        out_min = (oh * 60 + om) - (9 * 60 + 15)
        assert in_min == fail_min + 5, f"Entry not right after b2 close: {sym} {r['date']} {r['fail_time']} -> {r['in_time']}"
        assert out_min >= in_min, f"Exit before entry: {sym} {r['date']}"
        entry_bar = dm[in_min]
        assert abs(round(entry_bar[0], 2) - float(r["entry"])) < 1e-6, f"Entry != next 1m open: {sym}"

        sl = float(r["sl"])
        tgt = float(r["tgt"])
        is_long = r["side"] == "LONG"
        eod_min = (15 - 9) * 60 + (10 - 15)
        exp_out, exp_min = None, None
        for km in sorted(dm.keys()):
            if km < in_min:
                continue
            _, kh, kl, kc, _ = dm[km]
            if km > in_min and km >= eod_min:
                exp_out, exp_min = "EOD", km
                break
            if is_long:
                if kl <= sl:
                    exp_out, exp_min = "SL", km
                    break
                if kh >= tgt:
                    exp_out, exp_min = "TP", km
                    break
            else:
                if kh >= sl:
                    exp_out, exp_min = "SL", km
                    break
                if kl <= tgt:
                    exp_out, exp_min = "TP", km
                    break
        if exp_out is None:
            exp_out, exp_min = "EOD", max(dm.keys())
        assert exp_out == r["outcome"] and exp_min == out_min, f"Exit mismatch {sym} {r['date']}: got {exp_out}@{exp_min}, expected {r['outcome']}@{out_min}"
        p2_checked += 1
    print(f"  [Proof 2 PASS] Exact 1m Entry & SL-First Exit Audit: {p2_checked}/{len(all_rows)} signals verified against raw m1_bars_2026.parquet.", flush=True)

    # 3. Proof 3: Chart HTML SRState Temporal Causality Audit across ALL 278 charts
    charts_checked = 0
    states_checked = 0
    chart_sig_total = 0
    for html_p in sorted(CHARTS_DIR.glob("*.html")):
        txt = html_p.read_text(encoding="utf-8")
        marker = "const DATA = "
        pos = txt.find(marker)
        assert pos >= 0, f"Missing DATA in {html_p}"
        end_pos = txt.find(";\n", pos)
        assert end_pos > pos, f"Missing DATA terminator in {html_p}"
        d = json.loads(txt[pos + len(marker) : end_pos])
        c5m = d["c5m"]
        ustates = d["states"]
        sidx = d["stateMap"]
        assert len(c5m) == len(sidx)
        assert c5m[0]["ts"].startswith("2026-08-"), f"Buffer month missing in {html_p.name}: {c5m[0]['ts']}"
        for bar, si in zip(c5m, sidx):
            bar_close_t = bar["t"] + 300
            st = ustates[si]
            for lv in st["hi"] + st["lo"]:
                assert lv["tconf"] <= bar_close_t, f"LOOKAHEAD in {html_p.name}: level tconf={lv['tsconf']} > bar close {bar['ts']}+5m"
            states_checked += 1
        for s in d.get("ttfSignals", []):
            assert s["tTouch"] < s["tRev"], f"Signal tTouch >= tRev in {html_p.name}"
            chart_sig_total += 1
        charts_checked += 1
    print(f"  [Proof 3 PASS] Chart Causal SRState Audit: {charts_checked} charts, {states_checked:,} 5m-bar states, {chart_sig_total} signals — 0 future-level leaks.", flush=True)

    # 4. Proof 4: Slot Chronological Priority & Causal Ordering Check on opt_rows
    taken = [r for r in opt_rows if r["slot_status"] == "TAKEN"]
    prev_end = ""
    for r in taken:
        in_k = f"{r['date']} {r['in_time']}"
        out_k = f"{r['date']} {r['out_time']}"
        assert in_k >= prev_end, f"Overlapping 1-concurrent slot: {in_k} < {prev_end}"
        prev_end = out_k
    print(f"  [Proof 4 PASS] Strict 1-Concurrent Slot Invariant: {len(taken)}/{len(taken)} taken trades strictly non-overlapping.", flush=True)

    return {
        "proof1_truncated": p1_pass,
        "proof2_signals": p2_checked,
        "proof3_charts": charts_checked,
        "proof3_states": states_checked,
        "proof3_chart_signals": chart_sig_total,
        "proof4_taken_non_overlap": len(taken),
    }


def add_chart_links_to_ledger() -> None:
    """Update output/pdf_strict_3m_2026_lens.html so every symbol links to its chart deep-link."""
    lens_path = ROOT / "output" / "pdf_strict_3m_2026_lens.html"
    html = lens_path.read_text(encoding="utf-8")
    old_cell = 'return `<tr><td class="tal"><b>${r[0]}</b></td>'
    new_helper = """const OUT_MAP = { TP: "WIN", SL: "LOSS", EOD: "EOD_EXIT" };
function toEpoch(dStr, hmStr) {
  if (!dStr || !hmStr || hmStr === "-") return "";
  return Math.floor(new Date(dStr + "T" + hmStr + ":00+05:30").getTime() / 1000);
}
"""
    if "function toEpoch(" not in html:
        html = html.replace("const DATA = ", new_helper + "const DATA = ")
    new_cell = (
        'const tsEp = toEpoch(r[1], r[3]); const inEp = toEpoch(r[1], r[4]); const outEp = toEpoch(r[1], r[5]); '
        'const chUrl = `../charts/pdf_strict_3m_2026/${encodeURIComponent(r[0])}.html?ts=${tsEp}&entry=${r[10]}&sl=${r[11]}&tgt=${r[12]}&dir=${r[6]}&in_ts=${inEp}&out_ts=${outEp}&out=${OUT_MAP[r[15]]||r[15]}&hide_res=0`; '
        'return `<tr><td class="tal"><a style="color:#4ea1ff;font-weight:700;text-decoration:none;" href="${chUrl}" target="_blank">${r[0]} &rarr;</a></td>'
    )
    if old_cell in html:
        html = html.replace(old_cell, new_cell)
    lens_path.write_text(html, encoding="utf-8")
    print(f"Updated chart deep-links in {lens_path}", flush=True)


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--proof-only", action="store_true", default=False)
    args = ap.parse_args()

    t0 = time.time()
    all_rows = list(csv.DictReader(open(ROOT / "output" / "pdf_strict_all_2026_sep_nov.csv", newline="", encoding="utf-8")))
    opt_rows = list(csv.DictReader(open(ROOT / "output" / "pdf_strict_opt_2026_sep_nov.csv", newline="", encoding="utf-8")))
    syms = sorted({r["symbol"] for r in all_rows})
    CHARTS_DIR.mkdir(parents=True, exist_ok=True)

    if not args.proof_only:
        n_workers = 8
        chunks = [syms[i::n_workers] for i in range(n_workers) if syms[i::n_workers]]
        print(f"Building {len(syms)} charts via ChartRecordingEngine (2026-08-01..2026-12-01, 250d warmup)...", flush=True)
        built = []
        with ProcessPoolExecutor(max_workers=len(chunks)) as ex:
            for fut in as_completed([ex.submit(_worker_build_chart_chunk, ch) for ch in chunks]):
                res = fut.result()
                built.extend(res)
                print(f"  Built {len(built)}/{len(syms)} charts ({time.time()-t0:.1f}s)", flush=True)

        total_chart_sigs = sum(x[2] for x in built)
        print(f"Chart build complete: {len(built)} charts, {total_chart_sigs} embedded signals in {time.time()-t0:.1f}s", flush=True)
        assert total_chart_sigs == len(all_rows), f"Signal count mismatch: {total_chart_sigs} vs {len(all_rows)}"

        add_chart_links_to_ledger()

    proof = run_zero_lookahead_proof(all_rows, opt_rows)
    print("\nALL PROOFS PASSED:", proof, flush=True)


if __name__ == "__main__":
    main()
