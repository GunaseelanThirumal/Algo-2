"""Unified Real-Time Paper & Live Trading Engine for BOF 30m-Only VRZ Strategy."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from htf_sr import Candle, HTFLevel, HTFSREngine, SRState
from live_engine.config import LiveEngineConfig
from live_engine.indicators import (
    Candle5mAggregator,
    MomentumMetrics,
    calculate_zerodha_friction,
    compute_momentum_metrics,
    compute_trend,
    create_htf_engine,
    detect_confirmed_swings_2bar,
    min_idx_to_hhmm,
)
from live_engine.kite_feed import Bar1m, MarketDataFeed


@dataclass
class PendingSignal:
    symbol: str
    d_val: date
    bo_hhmm: str
    bo_close_min: int
    b1_high: float
    b1_low: float
    side: str
    vrz: float
    tr2: str
    tr5: str
    tr6: str
    mom: MomentumMetrics
    entry: float
    sl: float
    tgt: float
    fail_hhmm: str = "-"
    conf_hhmm: str = "-"
    stage: str = "WAIT_FAIL"  # WAIT_FAIL -> WAIT_CONF -> WAIT_FILL | PDF_ENTER | WAIT_VRZ_BAND
    near_lo: float = 0.0
    near_hi: float = 0.0
    vrz_raw: float = 0.0


@dataclass
class ActivePosition:
    symbol: str
    d_val: date
    side: str
    bo_hhmm: str
    fail_hhmm: str
    conf_hhmm: str
    in_hhmm: str
    in_min: int
    vrz: float
    entry: float
    sl: float
    tgt: float
    qty: int
    mom: MomentumMetrics
    order_id: str
    tr2: str = ""
    tr5: str = ""
    tr6: str = ""
    b1_high: float = 0.0
    b1_low: float = 0.0
    check_entry_bar_exit: bool = False
    max_high_seen: float = 0.0
    min_low_seen: float = 0.0


@dataclass
class CompletedTrade:
    symbol: str
    date: str
    bo_time: str
    fail_time: str
    conf_time: str
    side: str
    vrz: float
    entry: float
    sl: float
    tgt: float
    in_time: str
    out_time: str
    exit_px: float
    qty: int
    outcome: str
    slot_status: str
    skip_reason: str
    r_val: float
    gross: float
    fric: float
    net: float
    rel_mom: float
    ctrl_ratio: float
    ext_ratio: float
    last_pb: float
    priority_score: float = 1.0
    tr2: str = ""
    tr5: str = ""
    tr6: str = ""
    trend_label: str = ""
    b1_high: float = 0.0
    b1_low: float = 0.0
    max_fav_pct: float = 0.0
    min_adv_pct: float = 0.0
    max_high_pct: float = 0.0
    min_low_pct: float = 0.0


def format_trend_label(tr_code: str) -> str:
    """Convert internal swing trend code (`UP`/`DN`/`OTHER`/`INIT`) to plain label."""
    if tr_code == "UP":
        return "Up"
    if tr_code == "DN":
        return "Down"
    return "Sideways"


@dataclass
class PdfPendingBreakout:
    b1: Candle
    lv: HTFLevel
    side: str
    vrz: float


@dataclass
class SymbolOnlineState:
    symbol: str
    agg_5m: Candle5mAggregator = field(default_factory=Candle5mAggregator)
    htf_eng: HTFSREngine = field(default_factory=lambda: create_htf_engine(False))
    htf_state: SRState | None = None
    candles_5m: list[Candle] = field(default_factory=list)
    pending_list: list[PendingSignal] = field(default_factory=list)
    prev_c5: Candle | None = None
    pdf_pending: list[PdfPendingBreakout] = field(default_factory=list)
    bof_counts: dict[tuple, int] = field(default_factory=dict)


class BOFLiveTradingEngine:
    """Strictly causal 1-minute real-time engine supporting `paper` and `live` execution modes."""

    def __init__(self, cfg: LiveEngineConfig, feed: MarketDataFeed) -> None:
        self.cfg = cfg
        self.feed = feed
        self.sym_states: dict[str, SymbolOnlineState] = {}
        self.active_positions: dict[str, ActivePosition] = {}
        self.completed_trades: list[CompletedTrade] = []
        self._cur_day: date | None = None
        self.stock_leverage_cache: dict[str, float] = {}

    def _on_5m_state(self, sym: str, c5: Candle, htf_state: SRState) -> None:
        pass

    def _on_1m_bar(self, sym: str, d_val: date, bar: Bar1m) -> None:
        pass

    def _on_trade_closed(self, trade: CompletedTrade) -> None:
        pass

    def _init_symbols(self, symbols: list[str], warmup_end_before: date) -> None:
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
                        if st_obj.htf_state is not None:
                            self._on_5m_state(s, c5, st_obj.htf_state)
                c5_end = st_obj.agg_5m.flush()
                if c5_end is not None:
                    st_obj.htf_state = st_obj.htf_eng.update(c5_end)
                    st_obj.candles_5m.append(c5_end)
                    st_obj.prev_c5 = c5_end
                    if st_obj.htf_state is not None:
                        self._on_5m_state(s, c5_end, st_obj.htf_state)

    def _variant_allows(self, side: str, tr2: str, tr5: str, tr6: str) -> bool:
        if self.cfg.side != "ALL" and side != self.cfg.side:
            return False
        v = self.cfg.variant
        if v == "a2":
            return (side == "LONG" and tr2 == "UP") or (side == "SHORT" and tr2 == "DN")
        if v == "a5":
            return (side == "LONG" and tr5 == "UP") or (side == "SHORT" and tr5 == "DN")
        if v == "a6":
            return (side == "LONG" and tr6 == "UP") or (side == "SHORT" and tr6 == "DN")
        if v in ("pdf_regime", "pdf_regime_5", "pdf_regime_6"):
            tr = tr2 if v == "pdf_regime" else (tr5 if v == "pdf_regime_5" else tr6)
            if tr == "UP":
                return side == "LONG"
            if tr == "DN":
                return side == "SHORT"
            return tr == "OTHER"
        return True

    def _passes_momentum_filters(self, mom: MomentumMetrics) -> bool:
        if self.cfg.min_trend_control > 0 and mom.ctrl_ratio < self.cfg.min_trend_control:
            return False
        if self.cfg.min_breakout_speed > 0 and mom.rel_mom < self.cfg.min_breakout_speed:
            return False
        if self.cfg.max_breakout_speed > 0 and mom.rel_mom > self.cfg.max_breakout_speed:
            return False
        if self.cfg.min_ext_ratio > 0 and mom.ext_ratio < self.cfg.min_ext_ratio:
            return False
        if self.cfg.max_pullback_pct > 0 and mom.last_pb > self.cfg.max_pullback_pct:
            return False
        return True

    def _resolve_pdf_target(self, candles_5m: list[Candle], side: str, fill_px: float, risk_ps: float) -> float | None:
        is_long = side == "LONG"
        if self.cfg.target_mode == "swing_prev":
            swings = detect_confirmed_swings_2bar(candles_5m, len(candles_5m) - 1, lookback=self.cfg.lookback_bars)
            want_type = "SH" if is_long else "SL"
            lo_pct = self.cfg.target_swing_min_pct
            hi_pct = self.cfg.target_swing_max_pct
            for typ, _, px in reversed(swings):
                if typ != want_type or px <= 0:
                    continue
                dist_pct = ((px - fill_px) if is_long else (fill_px - px)) / fill_px * 100.0
                if lo_pct <= dist_pct <= hi_pct:
                    return round(px, 2)
            return None
        if self.cfg.fixed_target_pct > 0:
            return round(fill_px * (1.0 + self.cfg.fixed_target_pct / 100.0) if is_long else fill_px * (1.0 - self.cfg.fixed_target_pct / 100.0), 2)
        return round(fill_px + self.cfg.reward_r * risk_ps if is_long else fill_px - self.cfg.reward_r * risk_ps, 2)
    def _compute_qty(self, entry: float, sl: float, side: str, symbol: str = "") -> int:
        risk_ps = (entry - sl) if side == "LONG" else (sl - entry)
        if risk_ps <= 0 or entry <= 0:
            return 0
        lev = self.stock_leverage_cache.get(symbol, self.cfg.leverage) if symbol else self.cfg.leverage
        max_qty = int((self.cfg.capital * lev) // entry)
        if self.cfg.sizing_mode == "full":
            return max_qty
        return min(max_qty, int((self.cfg.capital * self.cfg.risk_pct) // max(1e-6, risk_ps)))

    def _detect_pdf_strict_on_5m_close(
        self, st_obj: SymbolOnlineState, c5: Candle, hhmm: str
    ) -> tuple[PendingSignal | None, str]:
        """Exact ssrn-5851462.pdf BOF rule on closed 5m candle:
        1) Breakout t: C_t > VRZ_high & C_{t-1} <= VRZ_high (SHORT), or C_t < VRZ_low & C_{t-1} >= VRZ_low (LONG).
        2) Failure t+1: closes back inside VRZ AND breaks breakout extreme (C_{t+1} < L_t for SHORT; > H_t for LONG).
        """
        pending = list(st_obj.pdf_pending)
        st_obj.pdf_pending.clear()
        triggered: PendingSignal | None = None

        i = len(st_obj.candles_5m) - 1
        for item in pending:
            b1, lv, side, p = item.b1, item.lv, item.side, item.vrz
            if c5.timestamp.date() != b1.timestamp.date():
                continue
            closed_inside = (c5.close < p) if side == "SHORT" else (c5.close > p)
            if not closed_inside:
                continue
            struct_ok = (c5.close < b1.low) if side == "SHORT" else (c5.close > b1.high)
            if not struct_ok:
                continue
            cap_key = (lv.kind, round(p, 6), lv.pivot_time_30m, side)
            if self.cfg.pdf_max_bof_per_level > 0 and st_obj.bof_counts.get(cap_key, 0) >= self.cfg.pdf_max_bof_per_level:
                continue
            if hhmm >= self.cfg.cutoff_time or hhmm < self.cfg.start_time:
                continue

            tr2 = compute_trend(st_obj.candles_5m, i, 2, self.cfg.lookback_bars)
            tr5 = compute_trend(st_obj.candles_5m, i, 5, self.cfg.lookback_bars)
            tr6 = compute_trend(st_obj.candles_5m, i, 6, self.cfg.lookback_bars)
            if not self._variant_allows(side, tr2, tr5, tr6):
                continue
            mom = compute_momentum_metrics(
                st_obj.candles_5m, i, side,
                num_swings=self.cfg.num_swings,
                min_swing_pct=self.cfg.ignore_swings_lt_pct,
                lookback=self.cfg.lookback_bars,
            )
            if not self._passes_momentum_filters(mom):
                continue

            st_obj.bof_counts[cap_key] = st_obj.bof_counts.get(cap_key, 0) + 1
            is_long = side == "LONG"
            ex_hi = max(b1.high, c5.high)
            ex_lo = min(b1.low, c5.low)
            off = self.cfg.sl_pct / 100.0
            if self.cfg.pdf_sl_mode == "extreme":
                sl = round(ex_lo * (1.0 - off) if is_long else ex_hi * (1.0 + off), 2)
            else:
                anchor_px = round(p, 2) if self.cfg.sl_anchor == "vrz" else (b1.low if is_long else b1.high)
                sl = round(anchor_px * (1.0 - off) if is_long else anchor_px * (1.0 + off), 2)
            use_band = self.cfg.entry_vrz_max_pct > 0.0
            if use_band:
                lo_off = self.cfg.entry_vrz_min_pct
                hi_off = self.cfg.entry_vrz_max_pct
                if is_long:
                    n_lo = round(p * (1.0 + lo_off), 2)
                    n_hi = round(p * (1.0 + hi_off), 2)
                else:
                    n_lo = round(p * (1.0 - hi_off), 2)
                    n_hi = round(p * (1.0 - lo_off), 2)
            else:
                n_lo = n_hi = 0.0
            triggered = PendingSignal(
                symbol=st_obj.symbol,
                d_val=c5.timestamp.date(),
                bo_hhmm=b1.timestamp.strftime("%H:%M"),
                bo_close_min=(b1.timestamp.hour - 9) * 60 + (b1.timestamp.minute - 15) + 5,
                b1_high=b1.high,
                b1_low=b1.low,
                side=side,
                vrz=round(p, 2),
                tr2=tr2,
                tr5=tr5,
                tr6=tr6,
                mom=mom,
                entry=round(c5.close, 2),
                sl=sl,
                tgt=0.0,
                fail_hhmm=c5.timestamp.strftime("%H:%M"),
                conf_hhmm=hhmm,
                stage="WAIT_VRZ_BAND" if use_band else "PDF_ENTER",
                near_lo=n_lo,
                near_hi=n_hi,
                vrz_raw=p,
            )
            break

        # Detect fresh 5m breakouts on c5 against prior closed 5m candle close
        prev_c5 = st_obj.prev_c5
        st = st_obj.htf_state
        if prev_c5 is not None and st is not None:
            for lv in st.highest_levels[:3]:
                p = lv.price
                cap_key = (lv.kind, round(p, 6), lv.pivot_time_30m, "SHORT")
                if self.cfg.pdf_max_bof_per_level > 0 and st_obj.bof_counts.get(cap_key, 0) >= self.cfg.pdf_max_bof_per_level:
                    continue
                if c5.close > p and prev_c5.close <= p:
                    if self.cfg.pdf_max_bem_pct > 0.0 and p > 0.0 and (abs(c5.close - p) / p) > self.cfg.pdf_max_bem_pct:
                        continue
                    st_obj.pdf_pending.append(PdfPendingBreakout(c5, lv, "SHORT", p))
            for lv in st.lowest_levels[:3]:
                p = lv.price
                cap_key = (lv.kind, round(p, 6), lv.pivot_time_30m, "LONG")
                if self.cfg.pdf_max_bof_per_level > 0 and st_obj.bof_counts.get(cap_key, 0) >= self.cfg.pdf_max_bof_per_level:
                    continue
                if c5.close < p and prev_c5.close >= p:
                    if self.cfg.pdf_max_bem_pct > 0.0 and p > 0.0 and (abs(c5.close - p) / p) > self.cfg.pdf_max_bem_pct:
                        continue
                    st_obj.pdf_pending.append(PdfPendingBreakout(c5, lv, "LONG", p))

        st_obj.prev_c5 = c5
        return triggered, hhmm

    def _passes_variant_and_filters(self, b1: Candle, st: SRState, candles_5m: list[Candle], i: int) -> PendingSignal | None:
        side = None
        vrz = 0.0
        for lv in st.highest_levels[:3]:
            p = lv.price
            if b1.close < b1.open and b1.open > p and b1.close < p:
                side, vrz = "LONG", p
                break
        if side is None:
            for lv in st.lowest_levels[:3]:
                p = lv.price
                if b1.close > b1.open and b1.open < p and b1.close > p:
                    side, vrz = "SHORT", p
                    break
        if side is None:
            return None

        tr2 = compute_trend(candles_5m, i, 2, self.cfg.lookback_bars)
        tr5 = compute_trend(candles_5m, i, 5, self.cfg.lookback_bars)
        tr6 = compute_trend(candles_5m, i, 6, self.cfg.lookback_bars)
        if not self._variant_allows(side, tr2, tr5, tr6):
            return None

        mom = compute_momentum_metrics(
            candles_5m, i, side,
            num_swings=self.cfg.num_swings,
            min_swing_pct=self.cfg.ignore_swings_lt_pct,
            lookback=self.cfg.lookback_bars,
        )
        if not self._passes_momentum_filters(mom):
            return None

        is_long = side == "LONG"
        entry = round(vrz * (1.0 + self.cfg.entry_offset_pct) if is_long else vrz * (1.0 - self.cfg.entry_offset_pct), 2)
        anchor_px = round(vrz, 2) if self.cfg.sl_anchor == "vrz" else (b1.low if is_long else b1.high)
        off = self.cfg.sl_pct / 100.0
        sl = round(anchor_px * (1.0 - off) if is_long else anchor_px * (1.0 + off), 2)
        risk_ps = (entry - sl) if is_long else (sl - entry)
        if risk_ps <= 0:
            return None
        if self.cfg.min_risk_pct > 0.0 and entry > 0.0 and (risk_ps / entry * 100.0) < self.cfg.min_risk_pct:
            return None
        tgt = (
            round(entry * (1.0 + self.cfg.fixed_target_pct / 100.0) if is_long else entry * (1.0 - self.cfg.fixed_target_pct / 100.0), 2)
            if self.cfg.fixed_target_pct > 0
            else round(entry + self.cfg.reward_r * risk_ps if is_long else entry - self.cfg.reward_r * risk_ps, 2)
        )
        bo_start_min = (b1.timestamp.hour - 9) * 60 + (b1.timestamp.minute - 15)
        return PendingSignal(
            symbol=b1.symbol if hasattr(b1, "symbol") else "",
            d_val=b1.timestamp.date(),
            bo_hhmm=b1.timestamp.strftime("%H:%M"),
            bo_close_min=bo_start_min + 5,
            b1_high=b1.high,
            b1_low=b1.low,
            side=side,
            vrz=round(vrz, 2),
            tr2=tr2,
            tr5=tr5,
            tr6=tr6,
            mom=mom,
            entry=entry,
            sl=sl,
            tgt=tgt,
        )

    def _close_position(self, pos: ActivePosition, out_hhmm: str, exit_px: float, outcome: str) -> None:
        is_long = pos.side == "LONG"
        exit_side = "SELL" if is_long else "BUY"
        self.feed.place_order(pos.symbol, exit_side, pos.qty, order_type="MARKET", tag="BOF30M_EXIT")
        risk_ps = (pos.entry - pos.sl) if is_long else (pos.sl - pos.entry)
        pnl_ps = (exit_px - pos.entry) if is_long else (pos.entry - exit_px)
        r_val = round(pnl_ps / risk_ps, 2) if risk_ps > 0 else 0.0
        gross = round(pnl_ps * pos.qty, 2)
        fric = round(
            calculate_zerodha_friction(pos.entry, pos.qty, "BUY" if is_long else "SELL")
            + calculate_zerodha_friction(exit_px, pos.qty, exit_side),
            2,
        )
        net = round(gross - fric, 2)
        max_hi = pos.max_high_seen if pos.max_high_seen > 0 else max(pos.entry, exit_px)
        min_lo = pos.min_low_seen if pos.min_low_seen > 0 else min(pos.entry, exit_px)
        if pos.entry > 0:
            max_high_pct = round((max_hi - pos.entry) / pos.entry * 100.0, 2)
            min_low_pct = round((min_lo - pos.entry) / pos.entry * 100.0, 2)
            if is_long:
                max_fav_pct = round((max_hi - pos.entry) / pos.entry * 100.0, 2)
                min_adv_pct = round((min_lo - pos.entry) / pos.entry * 100.0, 2)
            else:
                max_fav_pct = round((pos.entry - min_lo) / pos.entry * 100.0, 2)
                min_adv_pct = round((pos.entry - max_hi) / pos.entry * 100.0, 2)
        else:
            max_high_pct = min_low_pct = max_fav_pct = min_adv_pct = 0.0
        self.completed_trades.append(CompletedTrade(
            symbol=pos.symbol,
            date=pos.d_val.isoformat(),
            bo_time=pos.bo_hhmm,
            fail_time=pos.fail_hhmm,
            conf_time=pos.conf_hhmm,
            side=pos.side,
            vrz=pos.vrz,
            entry=pos.entry,
            sl=pos.sl,
            tgt=pos.tgt,
            in_time=pos.in_hhmm,
            out_time=out_hhmm,
            exit_px=round(exit_px, 2),
            qty=pos.qty,
            outcome=outcome,
            slot_status="TAKEN",
            skip_reason="",
            r_val=r_val,
            gross=gross,
            fric=fric,
            net=net,
            rel_mom=round(pos.mom.rel_mom, 3),
            ctrl_ratio=round(pos.mom.ctrl_ratio, 3),
            ext_ratio=round(pos.mom.ext_ratio, 3),
            last_pb=round(pos.mom.last_pb, 3),
            priority_score=pos.mom.priority_score,
            tr2=pos.tr2,
            tr5=pos.tr5,
            tr6=pos.tr6,
            trend_label=format_trend_label(pos.tr2),
            b1_high=pos.b1_high,
            b1_low=pos.b1_low,
            max_fav_pct=max_fav_pct,
            min_adv_pct=min_adv_pct,
            max_high_pct=max_high_pct,
            min_low_pct=min_low_pct,
        ))
        self._on_trade_closed(self.completed_trades[-1])

    def _flush_day(self, last_bars: dict[str, Bar1m]) -> None:
        # Square off any lingering active position at last known bar
        for sym, pos in list(self.active_positions.items()):
            b = last_bars.get(sym)
            out_hhmm = b.hhmm if b else self.cfg.eod_time
            exit_px = b.close if b else pos.entry
            self._close_position(pos, out_hhmm, exit_px, "EOD")
            del self.active_positions[sym]
        # Flush final 5m bars into HTF S&R engine for TD+1 levels (`AGENTS.md` Rule 3)
        for st_obj in self.sym_states.values():
            c5_end = st_obj.agg_5m.flush()
            if c5_end is not None:
                st_obj.htf_state = st_obj.htf_eng.update(c5_end)
                st_obj.candles_5m.append(c5_end)
                st_obj.prev_c5 = c5_end
                if st_obj.htf_state is not None:
                    self._on_5m_state(st_obj.symbol, c5_end, st_obj.htf_state)
            st_obj.pending_list.clear()
            st_obj.pdf_pending.clear()

    def run(self, symbols: list[str], start_date: date, end_date: date) -> list[CompletedTrade]:
        self._init_symbols(symbols, start_date)
        eod_h, eod_m = map(int, self.cfg.eod_time.split(":"))
        eod_min_idx = (eod_h - 9) * 60 + (eod_m - 15)
        last_bars: dict[str, Bar1m] = {}

        for d_val, m_idx, hhmm, tick in self.feed.iter_minute_ticks(symbols, start_date, end_date):
            if self._cur_day is not None and d_val != self._cur_day:
                self._flush_day(last_bars)
                last_bars = {}
                if d_val.month != self._cur_day.month and len(symbols) > 1:
                    print(f"  [LiveEngine] {d_val.strftime('%Y-%m')} | trades={len(self.completed_trades)}", flush=True)
            self._cur_day = d_val
            last_bars.update(tick)

            # 0) Close any completed 5m bars when bucket advances
            pdf_entries: list[tuple[PendingSignal, Bar1m]] = []
            for sym, bar in tick.items():
                self._on_1m_bar(sym, d_val, bar)
                st_obj = self.sym_states[sym]
                c5 = st_obj.agg_5m.push_1m(bar.d_val, bar.m_idx, bar.open, bar.high, bar.low, bar.close, bar.volume)
                if c5 is not None:
                    st_obj.htf_state = st_obj.htf_eng.update(c5)
                    st_obj.candles_5m.append(c5)
                    if st_obj.htf_state is not None:
                        self._on_5m_state(sym, c5, st_obj.htf_state)
                    if len(st_obj.candles_5m) > 800:
                        st_obj.candles_5m = st_obj.candles_5m[-400:]
                    if self.cfg.bof_rule == "pdf_strict":
                        if m_idx < eod_min_idx:
                            sig, _ = self._detect_pdf_strict_on_5m_close(st_obj, c5, hhmm)
                            if sig is not None:
                                sig.symbol = sym
                                if sig.stage == "WAIT_VRZ_BAND":
                                    st_obj.pending_list.append(sig)
                                else:
                                    pdf_entries.append((sig, bar))
                        else:
                            st_obj.pdf_pending.clear()
                            st_obj.prev_c5 = c5
                    elif st_obj.htf_state is not None and m_idx < eod_min_idx:
                        sig = self._passes_variant_and_filters(c5, st_obj.htf_state, st_obj.candles_5m, len(st_obj.candles_5m) - 1)
                        if sig is not None:
                            sig.symbol = sym
                            st_obj.pending_list.append(sig)

            # 1) Check exits on active positions
            for sym in list(self.active_positions.keys()):
                pos = self.active_positions[sym]
                bar = tick.get(sym)
                if bar is None or (bar.m_idx <= pos.in_min and not pos.check_entry_bar_exit):
                    continue
                pos.max_high_seen = max(pos.max_high_seen, bar.high) if pos.max_high_seen > 0 else bar.high
                pos.min_low_seen = min(pos.min_low_seen, bar.low) if pos.min_low_seen > 0 else bar.low
                is_long = pos.side == "LONG"
                if bar.m_idx >= eod_min_idx:
                    self._close_position(pos, hhmm, bar.close, "EOD")
                    del self.active_positions[sym]
                elif is_long:
                    if bar.low <= pos.sl:
                        self._close_position(pos, hhmm, pos.sl, "SL")
                        del self.active_positions[sym]
                    elif bar.high >= pos.tgt:
                        self._close_position(pos, hhmm, pos.tgt, "TP_FIX" if self.cfg.fixed_target_pct > 0 else "TP")
                        del self.active_positions[sym]
                else:
                    if bar.high >= pos.sl:
                        self._close_position(pos, hhmm, pos.sl, "SL")
                        del self.active_positions[sym]
                    elif bar.low <= pos.tgt:
                        self._close_position(pos, hhmm, pos.tgt, "TP_FIX" if self.cfg.fixed_target_pct > 0 else "TP")
                        del self.active_positions[sym]

            # 2) Collect all pending entries triggered on this 1m bar, then rank by Priority Score
            entry_candidates: list[tuple[PendingSignal, Bar1m]] = []
            for pend, bar in pdf_entries:
                is_long = pend.side == "LONG"
                fill_px = round(bar.open, 2)
                risk_ps = (fill_px - pend.sl) if is_long else (pend.sl - fill_px)
                if risk_ps <= 0:
                    continue
                if self.cfg.min_risk_pct > 0.0 and fill_px > 0.0 and (risk_ps / fill_px * 100.0) < self.cfg.min_risk_pct:
                    continue
                tgt_px = self._resolve_pdf_target(self.sym_states[pend.symbol].candles_5m, pend.side, fill_px, risk_ps)
                if tgt_px is None:
                    continue
                pend.entry = fill_px
                pend.tgt = tgt_px
                entry_candidates.append((pend, bar))

            for sym, bar in tick.items():
                st_obj = self.sym_states[sym]
                keep_p: list[PendingSignal] = []
                for pend in st_obj.pending_list:
                    if pend.stage == "WAIT_VRZ_BAND":
                        if hhmm >= self.cfg.cutoff_time:
                            continue
                        if self.cfg.max_wait_mins > 0 and bar.m_idx >= (pend.bo_close_min + 5) + self.cfg.max_wait_mins:
                            continue
                        is_long = pend.side == "LONG"
                        if (is_long and bar.low <= pend.sl) or (not is_long and bar.high >= pend.sl):
                            continue
                        if hhmm < self.cfg.start_time:
                            keep_p.append(pend)
                            continue
                        fill_px = None
                        if pend.near_lo <= bar.open <= pend.near_hi:
                            fill_px = round(bar.open, 2)
                        elif max(bar.low, pend.near_lo) <= min(bar.high, pend.near_hi):
                            fill_px = pend.near_hi if bar.open > pend.near_hi else pend.near_lo
                        if fill_px is not None:
                            risk_ps = (fill_px - pend.sl) if is_long else (pend.sl - fill_px)
                            if risk_ps <= 0:
                                continue
                            if self.cfg.min_risk_pct > 0.0 and fill_px > 0.0 and (risk_ps / fill_px * 100.0) < self.cfg.min_risk_pct:
                                continue
                            tgt_px = self._resolve_pdf_target(st_obj.candles_5m, pend.side, fill_px, risk_ps)
                            if tgt_px is None:
                                continue
                            pend.entry = fill_px
                            pend.tgt = tgt_px
                            entry_candidates.append((pend, bar))
                        else:
                            keep_p.append(pend)
                        continue
                    if pend.stage != "WAIT_FILL":
                        keep_p.append(pend)
                        continue
                    if hhmm >= self.cfg.cutoff_time:
                        continue
                    if hhmm < self.cfg.start_time:
                        keep_p.append(pend)
                        continue
                    is_long = pend.side == "LONG"
                    if self.cfg.fill_mode == "touch":
                        filled_now = (bar.low <= pend.entry <= bar.high)
                    else:
                        filled_now = (is_long and bar.high >= pend.entry) or (not is_long and bar.low <= pend.entry)
                    if filled_now:
                        entry_candidates.append((pend, bar))
                    else:
                        keep_p.append(pend)
                st_obj.pending_list = keep_p

            entry_candidates.sort(key=lambda x: x[0].mom.priority_score, reverse=True)
            if getattr(self.feed, "in_backfill", False) and not self.cfg.allow_backfill_trades:
                entry_candidates = []
            for pend, bar in entry_candidates:
                if self.cfg.max_trades_per_symbol_per_day > 0:
                    d_iso = pend.d_val.isoformat()
                    taken_today = sum(
                        1 for t in self.completed_trades
                        if t.symbol == pend.symbol and t.date == d_iso and t.outcome != "SKIPPED"
                    )
                    if taken_today >= self.cfg.max_trades_per_symbol_per_day:
                        continue
                if self.cfg.max_concurrent > 0 and len(self.active_positions) >= self.cfg.max_concurrent:
                    self.completed_trades.append(CompletedTrade(
                        symbol=pend.symbol, date=pend.d_val.isoformat(), bo_time=pend.bo_hhmm,
                        fail_time=pend.fail_hhmm, conf_time=pend.conf_hhmm, side=pend.side,
                        vrz=pend.vrz, entry=pend.entry, sl=pend.sl, tgt=pend.tgt,
                        in_time=hhmm, out_time="-", exit_px=0.0, qty=0, outcome="SKIPPED",
                        slot_status="SKIPPED", skip_reason="Conc", r_val=0.0, gross=0.0,
                        fric=0.0, net=0.0, rel_mom=round(pend.mom.rel_mom, 3),
                        ctrl_ratio=round(pend.mom.ctrl_ratio, 3), ext_ratio=round(pend.mom.ext_ratio, 3),
                        last_pb=round(pend.mom.last_pb, 3), priority_score=pend.mom.priority_score,
                        tr2=pend.tr2,
                    ))
                    continue
                if pend.symbol in self.active_positions:
                    continue

                is_long = pend.side == "LONG"
                qty = self._compute_qty(pend.entry, pend.sl, pend.side, symbol=pend.symbol)
                if qty <= 0:
                    continue

                oid = self.feed.place_order(pend.symbol, "BUY" if is_long else "SELL", qty, order_type="MARKET", tag="BOF30M_ENTRY")
                pos = ActivePosition(
                    symbol=pend.symbol, d_val=pend.d_val, side=pend.side, bo_hhmm=pend.bo_hhmm,
                    fail_hhmm=pend.fail_hhmm, conf_hhmm=pend.conf_hhmm, in_hhmm=hhmm, in_min=bar.m_idx,
                    vrz=pend.vrz, entry=pend.entry, sl=pend.sl, tgt=pend.tgt, qty=qty, mom=pend.mom,
                    order_id=oid, tr2=pend.tr2, tr5=pend.tr5, tr6=pend.tr6,
                    b1_high=pend.b1_high, b1_low=pend.b1_low,
                    max_high_seen=max(pend.entry, bar.high), min_low_seen=min(pend.entry, bar.low),
                )
                if pend.stage in ("PDF_ENTER", "WAIT_VRZ_BAND") and self.cfg.pdf_check_entry_bar_exit:
                    # Conservatively check SL/TP on the entry 1m bar (SL-first)
                    if is_long:
                        if bar.low <= pos.sl:
                            self._close_position(pos, hhmm, pos.sl, "SL")
                            continue
                        if bar.high >= pos.tgt:
                            self._close_position(pos, hhmm, pos.tgt, "TP_FIX" if self.cfg.fixed_target_pct > 0 else "TP")
                            continue
                    else:
                        if bar.high >= pos.sl:
                            self._close_position(pos, hhmm, pos.sl, "SL")
                            continue
                        if bar.low <= pos.tgt:
                            self._close_position(pos, hhmm, pos.tgt, "TP_FIX" if self.cfg.fixed_target_pct > 0 else "TP")
                            continue
                self.active_positions[pend.symbol] = pos

            # 3) Advance WAIT_CONF -> WAIT_FILL and WAIT_FAIL -> WAIT_CONF
            for sym, bar in tick.items():
                st_obj = self.sym_states[sym]
                next_p: list[PendingSignal] = []
                for pend in st_obj.pending_list:
                    if pend.stage == "WAIT_CONF":
                        if bar.m_idx >= pend.bo_close_min + self.cfg.confirm_window_mins or bar.m_idx >= eod_min_idx:
                            continue
                        is_long = pend.side == "LONG"
                        if (is_long and bar.close > bar.open) or (not is_long and bar.close < bar.open):
                            if hhmm < self.cfg.cutoff_time:
                                pend.conf_hhmm = hhmm
                                pend.stage = "WAIT_FILL"
                                next_p.append(pend)
                        else:
                            next_p.append(pend)
                    elif pend.stage == "WAIT_FAIL":
                        if bar.m_idx >= pend.bo_close_min + self.cfg.fail_window_mins or bar.m_idx >= eod_min_idx:
                            continue
                        is_long = pend.side == "LONG"
                        if (is_long and bar.close > bar.open and bar.close > pend.b1_high) or (not is_long and bar.close < bar.open and bar.close < pend.b1_low):
                            pend.fail_hhmm = hhmm
                            pend.stage = "WAIT_CONF"
                            next_p.append(pend)
                        else:
                            next_p.append(pend)
                    else:
                        next_p.append(pend)
                st_obj.pending_list = next_p

        if self._cur_day is not None:
            self._flush_day(last_bars)

        return self.completed_trades


def _worker_replay_chunk(task: tuple[LiveEngineConfig, list[str], date, date]) -> list[CompletedTrade]:
    cfg, syms, start_date, end_date = task
    from copy import copy
    from datetime import timedelta
    from live_engine.kite_feed import KiteFeedSimulator, MarketDataFeed

    base_feed = KiteFeedSimulator(cfg)
    min_warm = start_date - timedelta(days=int(cfg.warmup_days * 2.2) + 10)
    end_warm = start_date - timedelta(days=1)
    hhmm_lut = [min_idx_to_hhmm(m) for m in range(375)]

    warm_by_sym: dict[str, dict[date, list[Bar1m]]] = {s: {} for s in syms}
    for y in range(min_warm.year, end_warm.year + 1):
        lo, hi = max(min_warm, date(y, 1, 1)), min(end_warm, date(y, 12, 31))
        if lo <= hi:
            c_y, ds_y = base_feed._load_range_compact(syms, y, lo, hi)
            for d_val in ds_y:
                for s in syms:
                    dm = c_y.get((s, d_val))
                    if dm:
                        warm_by_sym[s][d_val] = [Bar1m(s, d_val, mi, hhmm_lut[mi], *dm[mi]) for mi in sorted(dm.keys())]

    trade_by_sym: dict[str, dict[date, dict[int, tuple[float, float, float, float, float]]]] = {s: {} for s in syms}
    trade_days_all: list[date] = []
    for y in range(start_date.year, end_date.year + 1):
        lo, hi = max(start_date, date(y, 1, 1)), min(end_date, date(y, 12, 31))
        if lo <= hi:
            c_y, ds_y = base_feed._load_range_compact(syms, y, lo, hi)
            trade_days_all.extend(ds_y)
            for d_val in ds_y:
                for s in syms:
                    dm = c_y.get((s, d_val))
                    if dm:
                        trade_by_sym[s][d_val] = dm
    trade_days_all = sorted(set(trade_days_all))

    class _ChunkSymFeed(MarketDataFeed):
        def __init__(self, s: str) -> None:
            self.s = s
        def load_warmup_1m(self, symbols: list[str], end_before: date, warmup_days: int = 20):
            ds = sorted(warm_by_sym[self.s].keys())[-max(warmup_days + 10, 35):]
            return {self.s: {d: warm_by_sym[self.s][d] for d in ds}}
        def iter_minute_ticks(self, symbols: list[str], s_dt: date, e_dt: date):
            td = trade_by_sym[self.s]
            for d_val in trade_days_all:
                dm = td.get(d_val)
                if not dm:
                    continue
                for mi in sorted(dm.keys()):
                    o, h, l, c, v = dm[mi]
                    yield d_val, mi, hhmm_lut[mi], {self.s: Bar1m(self.s, d_val, mi, hhmm_lut[mi], o, h, l, c, v)}
        def place_order(self, symbol: str, transaction_type: str, qty: int, order_type: str = "MARKET", price: float | None = None, tag: str = "BOF30M") -> str:
            return f"SIM-{symbol}-{transaction_type}-{qty}"

    sym_cfg = copy(cfg)
    sym_cfg.max_concurrent = 0
    out: list[CompletedTrade] = []
    for s in syms:
        eng = BOFLiveTradingEngine(sym_cfg, _ChunkSymFeed(s))
        out.extend(eng.run([s], start_date, end_date))
    return out


def allocate_portfolio_slots(raw_trades: list[CompletedTrade], cfg: LiveEngineConfig) -> list[CompletedTrade]:
    """Allocate strict portfolio slots and optional within-year compounding chronologically."""
    raw_trades = sorted(raw_trades, key=lambda t: (t.date, t.in_time, -t.priority_score, t.symbol))
    if cfg.max_concurrent <= 0 and not cfg.compound_yearly:
        return raw_trades

    active_exits: list[str] = []
    out: list[CompletedTrade] = []
    cur_yr: str | None = None
    cur_eq: float = cfg.capital
    for t in raw_trades:
        in_k = f"{t.date} {t.in_time}"
        out_k = f"{t.date} {t.out_time if t.out_time != '-' else cfg.eod_time}"
        active_exits = [ex_k for ex_k in active_exits if ex_k > in_k]
        if cfg.max_concurrent <= 0 or len(active_exits) < cfg.max_concurrent:
            active_exits.append(out_k)
            if cfg.compound_yearly:
                yr = t.date[:4]
                if yr != cur_yr:
                    cur_yr = yr
                    cur_eq = cfg.capital
                is_long = t.side == "LONG"
                risk_ps = (t.entry - t.sl) if is_long else (t.sl - t.entry)
                max_q = int((cur_eq * cfg.leverage) // t.entry) if t.entry > 0 else 0
                qty = max_q if cfg.sizing_mode == "full" else min(max_q, int((cur_eq * cfg.risk_pct) // max(1e-6, risk_ps)))
                qty = max(0, qty)
                pnl_ps = (t.exit_px - t.entry) if is_long else (t.entry - t.exit_px)
                gross = round(pnl_ps * qty, 2)
                fric = round(
                    calculate_zerodha_friction(t.entry, qty, "BUY" if is_long else "SELL")
                    + calculate_zerodha_friction(t.exit_px, qty, "SELL" if is_long else "BUY"),
                    2,
                ) if qty > 0 else 0.0
                net = round(gross - fric, 2)
                cur_eq = max(1000.0, cur_eq + net)
                out.append(CompletedTrade(
                    symbol=t.symbol, date=t.date, bo_time=t.bo_time, fail_time=t.fail_time,
                    conf_time=t.conf_time, side=t.side, vrz=t.vrz, entry=t.entry, sl=t.sl,
                    tgt=t.tgt, in_time=t.in_time, out_time=t.out_time, exit_px=t.exit_px,
                    qty=qty, outcome=t.outcome, slot_status="TAKEN", skip_reason="",
                    r_val=t.r_val, gross=gross, fric=fric, net=net,
                    rel_mom=t.rel_mom, ctrl_ratio=t.ctrl_ratio, ext_ratio=t.ext_ratio,
                    last_pb=t.last_pb, priority_score=t.priority_score, tr2=t.tr2,
                ))
            else:
                out.append(t)
        else:
            out.append(CompletedTrade(
                symbol=t.symbol, date=t.date, bo_time=t.bo_time, fail_time=t.fail_time,
                conf_time=t.conf_time, side=t.side, vrz=t.vrz, entry=t.entry, sl=t.sl,
                tgt=t.tgt, in_time=t.in_time, out_time="-", exit_px=0.0, qty=0,
                outcome="SKIPPED", slot_status="SKIPPED", skip_reason="Conc",
                r_val=0.0, gross=0.0, fric=0.0, net=0.0,
                rel_mom=t.rel_mom, ctrl_ratio=t.ctrl_ratio, ext_ratio=t.ext_ratio,
                last_pb=t.last_pb, priority_score=t.priority_score, tr2=t.tr2,
            ))
    return out


def run_parallel_paper_sim(
    cfg: LiveEngineConfig, symbols: list[str], start_date: date, end_date: date, workers: int = 6
) -> list[CompletedTrade]:
    """Run BOFLiveTradingEngine strictly 1m bar-by-bar per symbol across `workers`, then allocate portfolio slots."""
    from concurrent.futures import ProcessPoolExecutor, as_completed
    import time

    raw_trades: list[CompletedTrade] = []
    chunks = [symbols[i::workers] for i in range(workers) if symbols[i::workers]]
    t0 = time.time()
    with ProcessPoolExecutor(max_workers=len(chunks)) as ex:
        done_syms = 0
        futs = {ex.submit(_worker_replay_chunk, (cfg, ch, start_date, end_date)): len(ch) for ch in chunks}
        for fut in as_completed(futs):
            raw_trades.extend(fut.result())
            done_syms += futs[fut]
            print(f"  [PaperSim] {done_syms}/{len(symbols)} symbols done ({time.time()-t0:.0f}s) | raw_candidates={len(raw_trades)}", flush=True)

    return allocate_portfolio_slots(raw_trades, cfg)
