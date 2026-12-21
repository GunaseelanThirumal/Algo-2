"""Configurable 3-Candle BOF + Market Structure Trend Backtester & Lens Ledger Builder."""

from __future__ import annotations

import argparse
import csv
import json
import sys
import threading
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from data_loader import list_available_symbols, load_symbol_5m_candles
from htf_sr import HTFSRConfig, HTFSREngine
from ttf_reversal.models import ReversalScenario, ReversalSignal, TTFState
from visualizer import build_verification_html


def calculate_order_friction(price: float, quantity: int, order_side: str) -> float:
    """Zerodha MIS exact statutory taxes, exchange fees, and brokerage."""
    turnover = price * quantity
    brokerage = min(20.0, 0.0003 * turnover)
    exchange_charges = 0.0000297 * turnover
    sebi_charges = 0.000001 * turnover
    gst = 0.18 * (brokerage + exchange_charges + sebi_charges)
    stamp_duty = (0.00003 * turnover) if order_side == "BUY" else 0.0
    stt = (0.00025 * turnover) if order_side == "SELL" else 0.0
    return brokerage + exchange_charges + sebi_charges + gst + stamp_duty + stt


@dataclass(frozen=True)
class BOFTrendConfig:
    """Explicit configuration for 3-candle BOF and causal swing-trend rules."""

    min_pivot: int = 2
    ext_pivot: int = 4
    use_4bar: bool = False
    use_atr_2: bool = False
    use_atr_4: bool = False
    atr_mult_2: float = 3.0
    atr_mult_4: float = 1.5
    entry_offset_pct: float = 0.001
    sl_offset_pct: float = 0.001
    reward_r: float = 3.0
    eod_time: str = "15:10"
    capital: float = 100000.0
    leverage: float = 4.5
    risk_pct: float = 0.01
    warmup_days: int = 20
    lookback_bars: int = 300


def get_trend(bars, end_idx: int, min_pivot: int, lookback_bars: int = 300) -> str:
    """Classify causal 5m swing trend up to `end_idx` using last 3 SH & 3 SL."""
    w0 = max(0, end_idx - lookback_bars)
    if end_idx - w0 < 2 * min_pivot + 1:
        return "INIT"
    swings: list[tuple[str, int, float]] = []
    for p in range(w0 + min_pivot, end_idx - min_pivot + 1):
        bh, bl = bars[p].high, bars[p].low
        is_ph = is_pl = True
        for j in range(p - min_pivot, p + min_pivot + 1):
            if j == p:
                continue
            if bars[j].high > bh or (j < p and bars[j].high == bh):
                is_ph = False
            if bars[j].low < bl or (j < p and bars[j].low == bl):
                is_pl = False
            if not is_ph and not is_pl:
                break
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
    shs = [x[2] for x in swings if x[0] == "SH"][-3:]
    sls = [x[2] for x in swings if x[0] == "SL"][-3:]
    if len(shs) < 3 or len(sls) < 3:
        return "INIT"
    if shs[2] > shs[1] > shs[0] and sls[2] > sls[1] > sls[0]:
        return "UP"
    if sls[2] < sls[1] < sls[0] and shs[2] < shs[1] < shs[0]:
        return "DN"
    return "OTHER"


def process_symbol(task: tuple[str, list[int], BOFTrendConfig, bool, str, str]) -> list[dict]:
    sym, years, tcfg, build_charts, charts_dir_str, data_root = task
    candles = load_symbol_5m_candles(data_root, sym, years)
    candles = [c for c in candles if c.low > 0 and c.open > 0 and c.high > 0 and c.close > 0]
    if not candles:
        return []

    htf_cfg = HTFSRConfig.v3_bof_preset(regime_method="none")
    eng = HTFSREngine(htf_cfg)
    n = len(candles)
    states = [eng.update(c) for c in candles]

    seen_days = set()
    eval_start_idx = n
    for idx, c in enumerate(candles):
        seen_days.add(c.timestamp.date())
        if len(seen_days) > tcfg.warmup_days:
            eval_start_idx = idx
            break

    eod_h, eod_m = map(int, tcfg.eod_time.split(":"))
    eod_hm = (eod_h, eod_m)
    risk_rs = tcfg.capital * tcfg.risk_pct

    sig_by_rev_idx: dict[int, list[ReversalSignal]] = {}
    rows: list[dict] = []

    for i in range(eval_start_idx, n - 3):
        b1, b2, b3 = candles[i], candles[i + 1], candles[i + 2]
        d1 = b1.timestamp.date()
        if b2.timestamp.date() != d1 or b3.timestamp.date() != d1:
            continue
        if (b3.timestamp.hour, b3.timestamp.minute) >= eod_hm:
            continue

        st = states[i]
        side = None
        vrz = 0.0
        lv_hit = None
        for lv in st.highest_levels[:3]:
            p = lv.price
            if b1.close < b1.open and b1.open > p and b1.close < p and b2.close > b2.open and b2.close > b1.high and b3.close > b3.open:
                side, vrz, lv_hit = "LONG", p, lv
                break
        if side is None:
            for lv in st.lowest_levels[:3]:
                p = lv.price
                if b1.close > b1.open and b1.open < p and b1.close > p and b2.close < b2.open and b2.close < b1.low and b3.close < b3.open:
                    side, vrz, lv_hit = "SHORT", p, lv
                    break
        if side is None or lv_hit is None:
            continue

        tr2 = get_trend(candles, i, 2, tcfg.lookback_bars)
        tr5 = get_trend(candles, i, 5, tcfg.lookback_bars)
        tr6 = get_trend(candles, i, 6, tcfg.lookback_bars)

        entry = round(vrz * ((1.0 + tcfg.entry_offset_pct) if side == "LONG" else (1.0 - tcfg.entry_offset_pct)), 2)
        sl = round(b1.low * (1.0 - tcfg.sl_offset_pct) if side == "LONG" else b1.high * (1.0 + tcfg.sl_offset_pct), 2)
        risk = (entry - sl) if side == "LONG" else (sl - entry)
        if risk <= 0:
            continue
        tgt = round(entry + tcfg.reward_r * risk if side == "LONG" else entry - tcfg.reward_r * risk, 2)
        qty = max(1, min(int((tcfg.capital * tcfg.leverage) // entry), int(risk_rs // risk)))

        filled = False
        in_ts = out_ts = "-"
        exit_px = 0.0
        outcome = "UNFILLED"
        pnl_r = 0.0

        for k in range(i + 3, n):
            bk = candles[k]
            if bk.timestamp.date() != d1:
                break
            hm = (bk.timestamp.hour, bk.timestamp.minute)
            if not filled:
                if hm >= eod_hm:
                    break
                if bk.low <= entry <= bk.high:
                    filled = True
                    in_ts = bk.timestamp.strftime("%Y-%m-%d %H:%M")
                    if (side == "LONG" and bk.low <= sl) or (side == "SHORT" and bk.high >= sl):
                        outcome, exit_px, out_ts, pnl_r = "SL", sl, in_ts, -1.0
                        break
                continue
            if side == "LONG":
                if bk.low <= sl:
                    outcome, exit_px, out_ts, pnl_r = "SL", sl, bk.timestamp.strftime("%Y-%m-%d %H:%M"), -1.0
                    break
                if bk.high >= tgt:
                    outcome, exit_px, out_ts, pnl_r = "TP", tgt, bk.timestamp.strftime("%Y-%m-%d %H:%M"), tcfg.reward_r
                    break
                if hm >= eod_hm:
                    outcome, exit_px, out_ts, pnl_r = "EOD", bk.close, bk.timestamp.strftime("%Y-%m-%d %H:%M"), (bk.close - entry) / risk
                    break
            else:
                if bk.high >= sl:
                    outcome, exit_px, out_ts, pnl_r = "SL", sl, bk.timestamp.strftime("%Y-%m-%d %H:%M"), -1.0
                    break
                if bk.low <= tgt:
                    outcome, exit_px, out_ts, pnl_r = "TP", tgt, bk.timestamp.strftime("%Y-%m-%d %H:%M"), tcfg.reward_r
                    break
                if hm >= eod_hm:
                    outcome, exit_px, out_ts, pnl_r = "EOD", bk.close, bk.timestamp.strftime("%Y-%m-%d %H:%M"), (entry - bk.close) / risk
                    break

        if filled:
            gross = ((exit_px - entry) if side == "LONG" else (entry - exit_px)) * qty
            fric = (
                (calculate_order_friction(entry, qty, "BUY") + calculate_order_friction(exit_px, qty, "SELL"))
                if side == "LONG"
                else (calculate_order_friction(entry, qty, "SELL") + calculate_order_friction(exit_px, qty, "BUY"))
            )
            net = gross - fric
        else:
            qty = 0
            gross = fric = net = 0.0

        sig_by_rev_idx.setdefault(i + 1, []).append(
            ReversalSignal(
                level=lv_hit,
                scenario=ReversalScenario.BOF_STRICT,
                touch_time=b1.timestamp,
                reversal_time=b2.timestamp,
                reversed_candle_high=b2.high,
                reversed_candle_low=b2.low,
                target_price=tgt,
                target_pivot_time=None,
                target_confirmed_at=None,
                breakout_candle_high=b1.high,
                breakout_candle_low=b1.low,
                breakout_candle_close=b1.close,
                reversed_candle_close=b2.close,
            )
        )

        a2 = (side == "LONG" and tr2 == "UP") or (side == "SHORT" and tr2 == "DN")
        a5 = (side == "LONG" and tr5 == "UP") or (side == "SHORT" and tr5 == "DN")
        a6 = (side == "LONG" and tr6 == "UP") or (side == "SHORT" and tr6 == "DN")
        tags = [lbl for flag, lbl in ((a2, "2"), (a5, "5"), (a6, "6")) if flag]
        aligned_label = f"YES ({','.join(tags)})" if tags else "NO"

        rows.append(
            {
                "symbol": sym,
                "date": d1.strftime("%Y-%m-%d"),
                "year": d1.year,
                "bo_ts": b1.timestamp.strftime("%Y-%m-%d %H:%M"),
                "ts_epoch": int(b2.timestamp.timestamp()),
                "side": side,
                "tr2": tr2,
                "tr5": tr5,
                "tr6": tr6,
                "a2": int(a2),
                "a5": int(a5),
                "a6": int(a6),
                "aligned": aligned_label,
                "vrz": round(vrz, 2),
                "entry": entry,
                "sl": sl,
                "tgt": tgt,
                "in_ts": in_ts,
                "out_ts": out_ts,
                "exit_px": round(exit_px, 2),
                "qty": qty,
                "outcome": outcome,
                "r": round(pnl_r, 2),
                "gross": round(gross, 2),
                "fric": round(fric, 2),
                "net": round(net, 2),
            }
        )

    if build_charts and rows:
        out_chart = Path(charts_dir_str) / f"{sym}.html"
        if not out_chart.exists():
            ttf_s = [
                TTFState(as_of=c.timestamp + timedelta(minutes=5), new_signals=tuple(sig_by_rev_idx.get(idx, ())))
                for idx, c in enumerate(candles)
            ]
            build_verification_html(f"{sym} ({years[0]}-{years[-1]})", candles, states, htf_cfg, out_chart, ttf_states=ttf_s)

    return rows


def main() -> None:
    p = argparse.ArgumentParser(description="Run 3-Candle BOF + Swing Trend backtest.")
    p.add_argument("--data-root", default="data")
    p.add_argument("--years", default="2016-2026")
    p.add_argument("--symbols", default="", help="Comma-separated symbols; blank uses universe-dir or all.")
    p.add_argument("--universe-dir", default="charts/bof_raw30_1bar_n50_next50_bank_2026_Nov_02_13")
    p.add_argument("--min-pivot", type=int, default=2)
    p.add_argument("--ext-pivot", type=int, default=4)
    p.add_argument("--use-4bar", action=argparse.BooleanOptionalAction, default=False)
    p.add_argument("--use-atr-2", action=argparse.BooleanOptionalAction, default=False)
    p.add_argument("--use-atr-4", action=argparse.BooleanOptionalAction, default=False)
    p.add_argument("--atr-mult-2", type=float, default=3.0)
    p.add_argument("--atr-mult-4", type=float, default=1.5)
    p.add_argument("--entry-offset-pct", type=float, default=0.001)
    p.add_argument("--sl-offset-pct", type=float, default=0.001)
    p.add_argument("--reward-r", type=float, default=3.0)
    p.add_argument("--eod-time", default="15:10")
    p.add_argument("--capital", type=float, default=100000.0)
    p.add_argument("--leverage", type=float, default=4.5)
    p.add_argument("--risk-pct", type=float, default=0.01)
    p.add_argument("--workers", type=int, default=10)
    p.add_argument("--batch-size", type=int, default=20)
    p.add_argument("--build-charts", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--charts-dir", default="charts/bof_new_3bar_10y_nifty100")
    p.add_argument("--out-csv", default="output/bof_new_3bar_10y_nifty100.csv")
    args = p.parse_args()

    if "-" in args.years:
        y0, y1 = map(int, args.years.split("-"))
        years = list(range(y0, y1 + 1))
    else:
        years = [int(y) for y in args.years.split(",")]

    if args.symbols.strip():
        syms = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    elif Path(args.universe_dir).exists():
        syms = sorted(p.stem for p in Path(args.universe_dir).glob("*.html"))
    else:
        syms = list_available_symbols(args.data_root)

    tcfg = BOFTrendConfig(
        min_pivot=args.min_pivot,
        ext_pivot=args.ext_pivot,
        use_4bar=args.use_4bar,
        use_atr_2=args.use_atr_2,
        use_atr_4=args.use_atr_4,
        atr_mult_2=args.atr_mult_2,
        atr_mult_4=args.atr_mult_4,
        entry_offset_pct=args.entry_offset_pct,
        sl_offset_pct=args.sl_offset_pct,
        reward_r=args.reward_r,
        eod_time=args.eod_time,
        capital=args.capital,
        leverage=args.leverage,
        risk_pct=args.risk_pct,
    )

    t0 = time.time()
    all_rows: list[dict] = []
    done_cnt = 0
    stop_evt = threading.Event()

    def _ticker() -> None:
        while not stop_evt.wait(30.0):
            pct = done_cnt / max(1, len(syms)) * 100
            bar = "#" * int(pct // 5) + "-" * (20 - int(pct // 5))
            print(f"  [{bar}] {done_cnt}/{len(syms)} ({pct:5.1f}%) | {time.time()-t0:.0f}s | signals={len(all_rows)}", flush=True)

    threading.Thread(target=_ticker, daemon=True).start()
    try:
        for b_idx in range(0, len(syms), args.batch_size):
            batch = syms[b_idx : b_idx + args.batch_size]
            tasks = [(s, years, tcfg, args.build_charts, args.charts_dir, args.data_root) for s in batch]
            with ProcessPoolExecutor(max_workers=args.workers) as ex:
                for f in as_completed([ex.submit(process_symbol, t) for t in tasks]):
                    done_cnt += 1
                    all_rows.extend(f.result())
    finally:
        stop_evt.set()

    all_rows.sort(key=lambda r: (r["bo_ts"], r["symbol"]))
    out_csv = Path(args.out_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    if all_rows:
        with open(out_csv, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(all_rows[0].keys()))
            w.writeheader()
            w.writerows(all_rows)
    print(f"Done: {len(all_rows)} signals -> {out_csv}")


if __name__ == "__main__":
    main()
