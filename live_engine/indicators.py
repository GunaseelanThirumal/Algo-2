"""Strictly causal online HTF VRZ, 5m bar aggregation, swing pivots, momentum, and friction."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from bof_trend_pure.run_bof_trend_pure import calculate_order_friction, get_trend
from htf_sr import Candle, HTFSRConfig, HTFSREngine, SRState

IST = ZoneInfo("Asia/Kolkata")


def min_idx_to_hhmm(m_idx: int) -> str:
    tot = 9 * 60 + 15 + m_idx
    return f"{tot // 60:02d}:{tot % 60:02d}"


def min_idx_to_dt(d_val: date, m_idx: int) -> datetime:
    tot = 9 * 60 + 15 + m_idx
    return datetime(d_val.year, d_val.month, d_val.day, tot // 60, tot % 60, tzinfo=IST)


@dataclass
class MomentumMetrics:
    rel_mom: float
    ctrl_ratio: float
    ext_ratio: float
    last_pb: float
    priority_score: float
    txt: str


class Candle5mAggregator:
    """Aggregates 1m OHLCV bars into closed 5m Candle objects strictly as each 5m bar finishes."""

    def __init__(self) -> None:
        self._cur_date: date | None = None
        self._cur_bucket: int = -1
        self._o: float = 0.0
        self._h: float = 0.0
        self._l: float = 0.0
        self._c: float = 0.0
        self._v: float = 0.0

    def push_1m(self, d_val: date, m_idx: int, o: float, h: float, l: float, c: float, v: float) -> Candle | None:
        """Push a 1m bar; returns a completed 5m Candle only when the previous 5m bucket closes."""
        b = m_idx // 5
        closed: Candle | None = None
        if self._cur_bucket != -1 and (d_val != self._cur_date or b != self._cur_bucket):
            closed = self.flush()
        if self._cur_bucket == -1 or d_val != self._cur_date or b != self._cur_bucket:
            self._cur_date = d_val
            self._cur_bucket = b
            self._o = o
            self._h = h
            self._l = l
            self._c = c
            self._v = v
        else:
            if h > self._h:
                self._h = h
            if l < self._l:
                self._l = l
            self._c = c
            self._v += v
        return closed

    def flush(self) -> Candle | None:
        if self._cur_bucket < 0 or self._cur_date is None:
            return None
        if self._o <= 0 or self._h <= 0 or self._l <= 0 or self._c <= 0:
            self._cur_bucket = -1
            return None
        candle = Candle(
            timestamp=min_idx_to_dt(self._cur_date, self._cur_bucket * 5),
            open=round(self._o, 2),
            high=round(self._h, 2),
            low=round(self._l, 2),
            close=round(self._c, 2),
            volume=float(self._v),
        )
        self._cur_bucket = -1
        return candle


def create_htf_engine(require_2h: bool = False) -> HTFSREngine:
    cfg = HTFSRConfig.v3_bof_preset(regime_method="none", require_2h_confirmation=require_2h)
    return HTFSREngine(cfg)


def detect_confirmed_swings_2bar(bars: list[Candle], end_idx: int, lookback: int = 300) -> list[tuple[str, int, float]]:
    """Strictly causal 2-bar pivot detector using bars <= end_idx."""
    w0 = max(0, end_idx - lookback)
    if end_idx - w0 < 5:
        return []
    swings: list[tuple[str, int, float]] = []
    for p in range(w0 + 2, end_idx - 1):
        bh, bl = bars[p].high, bars[p].low
        is_ph = bars[p - 2].high < bh and bars[p - 1].high < bh and bars[p + 1].high <= bh and bars[p + 2].high <= bh
        is_pl = bars[p - 2].low > bl and bars[p - 1].low > bl and bars[p + 1].low >= bl and bars[p + 2].low >= bl
        if is_ph:
            if not swings:
                swings.append(("SH", p, bh))
            elif swings[-1][0] == "SH":
                if bh > swings[-1][2]:
                    swings[-1] = ("SH", p, bh)
            else:
                swings.append(("SH", p, bh))
        elif is_pl:
            if not swings:
                swings.append(("SL", p, bl))
            elif swings[-1][0] == "SL":
                if bl < swings[-1][2]:
                    swings[-1] = ("SL", p, bl)
            else:
                swings.append(("SL", p, bl))
    return swings


def compute_trend(bars: list[Candle], bo_idx: int, min_pivot: int = 2, lookback: int = 300) -> str:
    return get_trend(bars, bo_idx, min_pivot, lookback)


def compute_momentum_metrics(
    bars: list[Candle],
    bo_idx: int,
    side: str,
    num_swings: int = 6,
    min_swing_pct: float = 0.3,
    lookback: int = 300,
) -> MomentumMetrics:
    """Compute exact ledger-aligned Breakout Speed, Trend Control, Ext Ratio, and Last PB %."""
    swings = detect_confirmed_swings_2bar(bars, bo_idx, lookback=lookback)
    if len(swings) < 2:
        return MomentumMetrics(1.0, 1.0, 1.0, 0.0, 1.0, "-")

    raw_legs: list[tuple[int, float, int]] = []
    for k in range(1, len(swings)):
        _, idx0, p0 = swings[k - 1]
        typ1, idx1, p1 = swings[k]
        pct_move = round(abs(p1 - p0) / p0 * 100.0, 3)
        bars_cnt = max(1, idx1 - idx0)
        raw_legs.append((1 if typ1 == "SH" else 0, pct_move, bars_cnt))

    legs_all = raw_legs[-10:]
    filtered = [lg for lg in legs_all if min_swing_pct <= 0.0 or lg[1] >= min_swing_pct]
    used = filtered[-num_swings:]

    _, last_idx, last_px = swings[-1]
    cur_bars = max(1, bo_idx - last_idx)
    cur_pct = round(abs(bars[bo_idx].close - last_px) / last_px * 100.0, 3)
    cur_mom = cur_pct / cur_bars

    if not used:
        return MomentumMetrics(1.0, 1.0, 1.0, 0.0, 1.0, "-")

    moms = [lg[1] / max(1, lg[2]) for lg in used]
    avg_prev = sum(moms) / len(moms)
    up_m = [moms[i] for i, lg in enumerate(used) if lg[0] == 1]
    dn_m = [moms[i] for i, lg in enumerate(used) if lg[0] == 0]
    avg_up = sum(up_m) / len(up_m) if up_m else 0.0
    avg_dn = sum(dn_m) / len(dn_m) if dn_m else 0.0
    ctrl = (avg_up / avg_dn if avg_dn > 0 else 1.0) if side == "LONG" else (avg_dn / avg_up if avg_up > 0 else 1.0)
    rel_mom = cur_mom / avg_prev if avg_prev > 0 else 1.0

    dir_flag = 1 if side == "LONG" else 0
    imp_p = [lg[1] for lg in used if lg[0] == dir_flag]
    pb_p = [lg[1] for lg in used if lg[0] != dir_flag]
    avg_imp = sum(imp_p) / len(imp_p) if imp_p else 0.0
    avg_pb = sum(pb_p) / len(pb_p) if pb_p else 0.0
    ext_ratio = (avg_imp / max(0.01, avg_pb)) if (imp_p and pb_p) else 1.0
    last_pb = pb_p[-1] if pb_p else 0.0
    p_score = ctrl / max(0.1, rel_mom)
    txt = " | ".join(f"{'H' if lg[0] == 1 else 'L'}{idx+1}:{moms[idx]:.2f}%({lg[2]}b)" for idx, lg in enumerate(used))
    return MomentumMetrics(rel_mom, ctrl, ext_ratio, last_pb, p_score, txt)


def calculate_zerodha_friction(px: float, qty: int, order_side: str) -> float:
    return calculate_order_friction(px, qty, order_side)
