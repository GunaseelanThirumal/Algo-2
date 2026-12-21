"""Experimental 5m-Breakout + 1m-Failure/Confirmation BOF + Swing Trend Backtester."""

from __future__ import annotations

import argparse
import csv
import json
import sys
import threading
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from bof_trend_pure.run_bof_trend_pure import calculate_order_friction, get_trend
from data_loader import list_available_symbols, load_symbol_5m_candles
from htf_sr import Candle, HTFSRConfig, HTFSREngine
from ttf_reversal.models import ReversalScenario, ReversalSignal, TTFState
from visualizer import build_verification_html

IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class BOFTrend1mConfig:
    """Explicit configuration for 5m-breakout + 1m-failure/confirmation BOF rules."""

    m1_dir: str = r"c:\Guna\Antigravity\AlgoTrading-OpenAlgo\data\research_fresh_cache"
    fail_window_mins: int = 5
    confirm_window_mins: int = 10
    min_pivot: int = 2
    entry_offset_pct: float = 0.001
    sl_offset_pct: float = 0.001
    reward_r: float = 3.0
    eod_time: str = "15:10"
    capital: float = 100000.0
    leverage: float = 4.5
    risk_pct: float = 0.01
    warmup_days: int = 20
    lookback_bars: int = 300


def _load_symbol_1m_by_day(m1_dir: str, sym: str, years: list[int]) -> dict[date, dict[int, tuple[float, float, float, float, float]]]:
    """Load 1-minute OHLCV bars indexed by {date: {minute_idx: (o, h, l, c, v)}}."""
    by_day: dict[date, dict[int, tuple[float, float, float, float, float]]] = {}
    base = Path(m1_dir)
    for y in years:
        pq = base / f"m1_bars_{y}.parquet"
        if not pq.exists():
            continue
        df = pd.read_parquet(pq, filters=[("symbol", "==", sym)])
        if df.empty:
            continue
        df["dt_d"] = pd.to_datetime(df["dt"]).dt.date
        for d_val, grp in df.groupby("dt_d", sort=False):
            by_day[d_val] = {
                int(m): (float(o), float(h), float(l), float(c), float(v))
                for m, o, h, l, c, v in zip(grp["minute_idx"], grp["open"], grp["high"], grp["low"], grp["close"], grp["volume"])
            }
    return by_day


def _min_idx_to_hhmm(m_idx: int) -> str:
    tot = 9 * 60 + 15 + m_idx
    return f"{tot // 60:02d}:{tot % 60:02d}"


def _min_idx_to_dt(d_val: date, m_idx: int) -> datetime:
    tot = 9 * 60 + 15 + m_idx
    return datetime(d_val.year, d_val.month, d_val.day, tot // 60, tot % 60, tzinfo=IST)


def _get_confirmed_swings_2bar(bars: list[Candle], end_idx: int, lookback: int = 300) -> list[tuple[str, int, float]]:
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


def process_symbol(task: tuple[str, int, BOFTrend1mConfig, bool, str, str]) -> list[dict]:
    sym, eval_year, cfg, build_charts, charts_dir_str, data_root = task
    load_years = [eval_year - 1, eval_year] if eval_year > 2016 else [eval_year]
    try:
        candles = load_symbol_5m_candles(data_root, sym, load_years)
    except FileNotFoundError:
        return []
    candles = [c for c in candles if c.low > 0 and c.open > 0 and c.high > 0 and c.close > 0]
    if not candles:
        return []

    m1_by_day = _load_symbol_1m_by_day(cfg.m1_dir, sym, [eval_year])
    if not m1_by_day:
        return []

    htf_cfg = HTFSRConfig.v3_bof_preset(regime_method="none")
    eng = HTFSREngine(htf_cfg)
    n = len(candles)
    states = [eng.update(c) for c in candles]

    seen_days = set()
    eval_start_idx = n
    for idx, c in enumerate(candles):
        seen_days.add(c.timestamp.date())
        if eval_year > 2016:
            if c.timestamp.year == eval_year:
                eval_start_idx = idx
                break
        elif len(seen_days) > cfg.warmup_days:
            eval_start_idx = idx
            break

    eod_h, eod_m = map(int, cfg.eod_time.split(":"))
    eod_min_idx = (eod_h - 9) * 60 + (eod_m - 15)
    risk_rs = cfg.capital * cfg.risk_pct
    sig_by_rev_idx: dict[int, list[ReversalSignal]] = {}
    sig_days: set[date] = set()
    rows: list[dict] = []

    for i in range(eval_start_idx, n):
        b1 = candles[i]
        d1 = b1.timestamp.date()
        if d1.year != eval_year:
            continue
        day_m1 = m1_by_day.get(d1)
        if not day_m1:
            continue

        bo_start_min = (b1.timestamp.hour - 9) * 60 + (b1.timestamp.minute - 15)
        bo_close_min = bo_start_min + 5
        if bo_close_min >= eod_min_idx:
            continue

        st = states[i]
        side = None
        vrz = 0.0
        lv_hit = None
        for lv in st.highest_levels[:3]:
            p = lv.price
            if b1.close < b1.open and b1.open > p and b1.close < p:
                side, vrz, lv_hit = "LONG", p, lv
                break
        if side is None:
            for lv in st.lowest_levels[:3]:
                p = lv.price
                if b1.close > b1.open and b1.open < p and b1.close > p:
                    side, vrz, lv_hit = "SHORT", p, lv
                    break
        if side is None or lv_hit is None:
            continue

        # Step 2: 1m breakout failure within `fail_window_mins` after 5m breakout close
        fail_min = None
        fail_bar = None
        for m_idx in range(bo_close_min, bo_close_min + cfg.fail_window_mins):
            if m_idx >= eod_min_idx:
                break
            bar = day_m1.get(m_idx)
            if bar is None:
                continue
            mo, _, _, mc, _ = bar
            if side == "LONG" and mc > mo and mc > b1.high:
                fail_min, fail_bar = m_idx, bar
                break
            if side == "SHORT" and mc < mo and mc < b1.low:
                fail_min, fail_bar = m_idx, bar
                break
        if fail_min is None or fail_bar is None:
            continue

        # Step 3: 1m 3rd confirmation candle within `confirm_window_mins` from breakout close, strictly after `fail_min`
        conf_min = None
        for c_idx in range(fail_min + 1, bo_close_min + cfg.confirm_window_mins):
            if c_idx >= eod_min_idx:
                break
            bar = day_m1.get(c_idx)
            if bar is None:
                continue
            co, _, _, cc, _ = bar
            if (side == "LONG" and cc > co) or (side == "SHORT" and cc < co):
                conf_min = c_idx
                break
        if conf_min is None:
            continue

        tr2 = get_trend(candles, i, 2, cfg.lookback_bars)
        tr5 = get_trend(candles, i, 5, cfg.lookback_bars)
        tr6 = get_trend(candles, i, 6, cfg.lookback_bars)

        entry = round(vrz * ((1.0 + cfg.entry_offset_pct) if side == "LONG" else (1.0 - cfg.entry_offset_pct)), 2)
        sl = round(b1.low * (1.0 - cfg.sl_offset_pct) if side == "LONG" else b1.high * (1.0 + cfg.sl_offset_pct), 2)
        risk = (entry - sl) if side == "LONG" else (sl - entry)
        if risk <= 0:
            continue
        tgt = round(entry + cfg.reward_r * risk if side == "LONG" else entry - cfg.reward_r * risk, 2)
        qty = max(1, min(int((cfg.capital * cfg.leverage) // entry), int(risk_rs // risk)))

        # Step 4: Fill, MFE (before exit), Day Max (up to 15:10), & exit on 1m bars starting at `conf_min + 1`
        filled = False
        in_min = None
        in_ts = out_ts = "-"
        exit_px = 0.0
        outcome = "UNFILLED"
        pnl_r = 0.0
        mfe_pts = 0.0
        day_max_pts = 0.0
        max_m1 = max(day_m1.keys())

        for k_min in range(conf_min + 1, max_m1 + 1):
            bar = day_m1.get(k_min)
            if bar is None:
                continue
            _, kh, kl, kc, _ = bar
            if not filled:
                if k_min >= eod_min_idx:
                    break
                if kl <= entry <= kh:
                    filled = True
                    in_min = k_min
                    in_ts = f"{d1} {_min_idx_to_hhmm(k_min)}"
                    if (side == "LONG" and kl <= sl) or (side == "SHORT" and kh >= sl):
                        outcome, exit_px, out_ts, pnl_r = "SL", sl, in_ts, -1.0
                        break
                    fav = max(0.0, (kh - entry) if side == "LONG" else (entry - kl))
                    mfe_pts = max(mfe_pts, fav)
                continue
            if side == "LONG":
                if kl <= sl:
                    outcome, exit_px, out_ts, pnl_r = "SL", sl, f"{d1} {_min_idx_to_hhmm(k_min)}", -1.0
                    break
                if kh >= tgt:
                    mfe_pts = max(mfe_pts, abs(tgt - entry))
                    outcome, exit_px, out_ts, pnl_r = "TP", tgt, f"{d1} {_min_idx_to_hhmm(k_min)}", cfg.reward_r
                    break
                mfe_pts = max(mfe_pts, max(0.0, kh - entry))
                if k_min >= eod_min_idx:
                    outcome, exit_px, out_ts, pnl_r = "EOD", kc, f"{d1} {_min_idx_to_hhmm(k_min)}", (kc - entry) / risk
                    break
            else:
                if kh >= sl:
                    outcome, exit_px, out_ts, pnl_r = "SL", sl, f"{d1} {_min_idx_to_hhmm(k_min)}", -1.0
                    break
                if kl <= tgt:
                    mfe_pts = max(mfe_pts, abs(tgt - entry))
                    outcome, exit_px, out_ts, pnl_r = "TP", tgt, f"{d1} {_min_idx_to_hhmm(k_min)}", cfg.reward_r
                    break
                mfe_pts = max(mfe_pts, max(0.0, entry - kl))
                if k_min >= eod_min_idx:
                    outcome, exit_px, out_ts, pnl_r = "EOD", kc, f"{d1} {_min_idx_to_hhmm(k_min)}", (entry - kc) / risk
                    break

        if filled and outcome == "UNFILLED":
            last_bar = day_m1[max_m1]
            outcome = "EOD"
            exit_px = last_bar[3]
            out_ts = f"{d1} {_min_idx_to_hhmm(max_m1)}"
            pnl_r = ((exit_px - entry) / risk) if side == "LONG" else ((entry - exit_px) / risk)

        if filled and in_min is not None:
            for k_min in range(in_min, min(max_m1, eod_min_idx) + 1):
                bar = day_m1.get(k_min)
                if bar is None:
                    continue
                _, kh, kl, _, _ = bar
                fav = (kh - entry) if side == "LONG" else (entry - kl)
                if fav > day_max_pts:
                    day_max_pts = fav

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

        # Previous immediate swing targets (zero lookahead from breakout candle b1)
        prev_sw1 = prev_sw1_pct = prev_sw2 = prev_sw2_pct = None
        swings = _get_confirmed_swings_2bar(candles, i, lookback=cfg.lookback_bars)
        want_type = "SH" if side == "LONG" else "SL"
        cands = [px for (typ, _, px) in reversed(swings) if typ == want_type and ((side == "LONG" and px > entry) or (side == "SHORT" and px < entry))]
        if cands:
            prev_sw1 = round(cands[0], 2)
            dist1 = ((prev_sw1 - entry) if side == "LONG" else (entry - prev_sw1)) / entry * 100.0
            prev_sw1_pct = round(dist1, 4)
            if dist1 < 0.5:
                for p2 in cands[1:]:
                    if (side == "LONG" and p2 > prev_sw1) or (side == "SHORT" and p2 < prev_sw1):
                        prev_sw2 = round(p2, 2)
                        dist2 = ((prev_sw2 - entry) if side == "LONG" else (entry - prev_sw2)) / entry * 100.0
                        prev_sw2_pct = round(dist2, 4)
                        break

        rev_5m_idx = min(i + 1, n - 1)
        rev_ts = candles[rev_5m_idx].timestamp
        sig_days.add(d1)
        sig_by_rev_idx.setdefault(rev_5m_idx, []).append(
            ReversalSignal(
                level=lv_hit,
                scenario=ReversalScenario.BOF_STRICT,
                touch_time=b1.timestamp,
                reversal_time=rev_ts,
                reversed_candle_high=fail_bar[1],
                reversed_candle_low=fail_bar[2],
                target_price=tgt,
                target_pivot_time=None,
                target_confirmed_at=None,
                breakout_candle_high=b1.high,
                breakout_candle_low=b1.low,
                breakout_candle_close=b1.close,
                reversed_candle_close=fail_bar[3],
            )
        )

        a2 = int((side == "LONG" and tr2 == "UP") or (side == "SHORT" and tr2 == "DN"))
        a5 = int((side == "LONG" and tr5 == "UP") or (side == "SHORT" and tr5 == "DN"))
        a6 = int((side == "LONG" and tr6 == "UP") or (side == "SHORT" and tr6 == "DN"))
        tags = [lbl for flag, lbl in ((a2, "2"), (a5, "5"), (a6, "6")) if flag]
        aligned_label = f"YES ({','.join(tags)})" if tags else "NO"
        risk_pct = round(risk / entry * 100.0, 4)
        tgt_pct = round(abs(tgt - entry) / entry * 100.0, 4)

        rows.append(
            {
                "symbol": sym,
                "date": d1.strftime("%Y-%m-%d"),
                "year": d1.year,
                "bo_ts": b1.timestamp.strftime("%Y-%m-%d %H:%M"),
                "ts_epoch": int(rev_ts.timestamp()),
                "fail_epoch": int(_min_idx_to_dt(d1, fail_min).timestamp()),
                "conf_epoch": int(_min_idx_to_dt(d1, conf_min).timestamp()),
                "fail_1m_ts": f"{d1} {_min_idx_to_hhmm(fail_min)}",
                "conf_1m_ts": f"{d1} {_min_idx_to_hhmm(conf_min)}",
                "side": side,
                "tr2": tr2,
                "tr5": tr5,
                "tr6": tr6,
                "a2": a2,
                "a5": a5,
                "a6": a6,
                "aligned": aligned_label,
                "vrz": round(vrz, 2),
                "entry": entry,
                "sl": sl,
                "tgt": tgt,
                "risk_pct": risk_pct,
                "tgt_pct": tgt_pct,
                "mfe_r": round(mfe_pts / risk, 3),
                "mfe_pct": round(mfe_pts / entry * 100.0, 4),
                "day_max_r": round(day_max_pts / risk, 3),
                "day_max_pct": round(day_max_pts / entry * 100.0, 4),
                "prev_swing_1": prev_sw1,
                "prev_swing_1_pct": prev_sw1_pct,
                "prev_swing_2": prev_sw2,
                "prev_swing_2_pct": prev_sw2_pct,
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
        out_chart = Path(charts_dir_str) / str(eval_year) / f"{sym}.html"
        if not out_chart.exists():
            plot_start = f"{eval_year - 1}-12-01" if eval_year > 2016 else f"{eval_year}-01-01"
            plot_c, plot_s, plot_t = [], [], []
            for idx, (c, st) in enumerate(zip(candles, states)):
                if c.timestamp.strftime("%Y-%m-%d") >= plot_start:
                    plot_c.append(c)
                    plot_s.append(st)
                    plot_t.append(TTFState(as_of=c.timestamp + timedelta(minutes=5), new_signals=tuple(sig_by_rev_idx.get(idx, ()))))
            plot_1m: list[Candle] = []
            for d_sig in sorted(sig_days):
                dm = m1_by_day.get(d_sig, {})
                for m_idx in sorted(dm.keys()):
                    mo, mh, ml, mc, mv = dm[m_idx]
                    plot_1m.append(Candle(timestamp=_min_idx_to_dt(d_sig, m_idx), open=mo, high=mh, low=ml, close=mc, volume=mv))
            build_verification_html(f"{sym} ({eval_year})", plot_c, plot_s, htf_cfg, out_chart, ttf_states=plot_t, candles_1m=plot_1m)

    return rows


def build_lens_html(rows: list[dict], out_html: Path, charts_rel: str, years_done: list[int], n_syms: int) -> None:
    compact = [
        [
            r["symbol"], r["date"], r["bo_ts"][11:], r["fail_1m_ts"][11:], r["conf_1m_ts"][11:], r["side"],
            r["tr2"], r["tr5"], r["tr6"], r["a2"], r["a5"], r["a6"], r["aligned"],
            r["vrz"], r["entry"], r["sl"], r["tgt"],
            r["risk_pct"], r["tgt_pct"], r["mfe_r"], r["mfe_pct"], r["day_max_r"], r["day_max_pct"],
            r["prev_swing_1"], r["prev_swing_1_pct"], r["prev_swing_2"], r["prev_swing_2_pct"],
            r["in_ts"][11:] if r["in_ts"] != "-" else "-",
            r["out_ts"][11:] if r["out_ts"] != "-" else "-",
            r["exit_px"], r["qty"], r["outcome"], r["r"], r["gross"], r["fric"], r["net"],
            r["year"], r["ts_epoch"], r["fail_epoch"], r["conf_epoch"],
        ]
        for r in rows
    ]
    yrs_lbl = f"{min(years_done)}–{max(years_done)}" if years_done else "None"
    html_doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>5m-BO + 1m-Failure/Confirm Period Lens Ledger ({n_syms} Stocks, {yrs_lbl})</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background:#0f141e; color:#e0e3eb; margin:0; padding:20px 24px; }}
  h1 {{ margin:0 0 4px; font-size:20px; }}
  .sub {{ color:#8b949e; font-size:12.5px; margin-bottom:14px; }}
  .panel {{ background:#161b26; border:1px solid #2d3748; border-radius:8px; padding:12px 14px; margin-bottom:14px; }}
  .row-flex {{ display:flex; gap:10px; flex-wrap:wrap; align-items:center; }}
  .tabs {{ display:flex; gap:8px; flex-wrap:wrap; margin-bottom:10px; align-items:center; }}
  .tab, .ypill, .dl-btn {{ background:#1b2230; color:#c9d1d9; border:1px solid #2d3748; padding:6px 12px; border-radius:6px; cursor:pointer; font-weight:600; font-size:12.5px; }}
  .tab.active, .ypill.active {{ background:#2962ff; color:#fff; border-color:#2962ff; }}
  .ypill {{ padding:4px 9px; font-size:12px; }}
  .dl-btn {{ background:#196f3d; color:#fff; border-color:#26a69a; }}
  .dl-btn:hover {{ background:#218c4d; }}
  .col-wrap {{ position:relative; display:inline-block; margin-left:auto; }}
  .col-menu {{ display:none; position:absolute; right:0; top:36px; z-index:50; background:#161b26; border:1px solid #2d3748; border-radius:8px; padding:10px 12px; width:340px; box-shadow:0 8px 24px rgba(0,0,0,0.5); }}
  .col-menu.open {{ display:block; }}
  .col-grid {{ display:grid; grid-template-columns:1fr 1fr; gap:5px 10px; max-height:280px; overflow-y:auto; margin-top:8px; }}
  .col-grid label {{ font-size:12px; color:#c9d1d9; cursor:pointer; }}
  input, select {{ background:#0f141e; color:#e0e3eb; border:1px solid #2d3748; border-radius:5px; padding:5px 8px; font-size:12.5px; }}
  label {{ font-size:12px; color:#9ba3b0; display:flex; align-items:center; gap:5px; }}
  .summary-box {{ background:#161b26; border:1px solid #2d3748; border-left:4px solid #2962ff; border-radius:6px; padding:10px 14px; margin-bottom:14px; font-size:13px; line-height:1.45; }}
  .kpis {{ display:grid; grid-template-columns: repeat(auto-fit, minmax(135px, 1fr)); gap:10px; margin-bottom:14px; }}
  .kpi {{ background:#161b26; border:1px solid #2d3748; border-radius:6px; padding:10px 12px; }}
  .kpi .lbl {{ font-size:11px; color:#8b949e; text-transform:uppercase; }}
  .kpi .val {{ font-size:17px; font-weight:700; margin-top:4px; }}
  .pos {{ color:#26a69a; }} .neg {{ color:#ef5350; }}
  .tbl-wrap {{ overflow-x:auto; }}
  table {{ width:100%; border-collapse:collapse; background:#161b26; border:1px solid #2d3748; font-size:12px; }}
  th, td {{ padding:7px 9px; border-bottom:1px solid #232b3a; text-align:right; white-space:nowrap; }}
  th {{ background:#1b2230; color:#9ba3b0; font-weight:600; position:sticky; top:0; }}
  .tal {{ text-align:left !important; }}
  tr:hover {{ background:#1e2636; }}
  a.sym-link {{ color:#4ea1ff; font-weight:700; text-decoration:none; }}
  a.sym-link:hover {{ text-decoration:underline; }}
  .badge {{ padding:2px 6px; border-radius:4px; font-weight:700; font-size:11px; }}
  .b-tp {{ background:rgba(38,166,154,0.2); color:#26a69a; }}
  .b-sl {{ background:rgba(239,83,80,0.2); color:#ef5350; }}
  .b-eod {{ background:rgba(245,197,66,0.2); color:#f5c542; }}
  .b-unf {{ background:rgba(132,142,156,0.2); color:#848e9c; }}
  .pager {{ display:flex; justify-content:space-between; align-items:center; margin:10px 0; font-size:12.5px; color:#9ba3b0; }}
  .pager button {{ background:#1b2230; color:#e0e3eb; border:1px solid #2d3748; padding:5px 10px; border-radius:5px; cursor:pointer; }}
  .pager button:disabled {{ opacity:0.4; cursor:default; }}
</style>
</head>
<body>
  <h1>5m-Breakout + 1m-Failure/Confirm Period Lens Ledger — {n_syms} Stocks ({yrs_lbl})</h1>
  <div class="sub">5m BO &rarr; 1m Failure (&le;5m) &rarr; 1m Confirm (&le;10m) &rarr; Immediate 0.1% VRZ Entry &middot; SL: 0.1% BO &middot; 3R Target &middot; 15:10 EOD</div>

  <div class="panel">
    <div class="tabs">
      <button class="tab active" data-v="all">All Signals</button>
      <button class="tab" data-v="a2">Trend-Aligned (2-Bar)</button>
      <button class="tab" data-v="a5">Trend-Aligned (5-Bar)</button>
      <button class="tab" data-v="a6">Trend-Aligned (6-Bar)</button>
      <div class="col-wrap">
        <button class="tab" id="colToggleBtn">Columns &#9662;</button>
        <div class="col-menu" id="colMenu">
          <div class="row-flex" style="justify-content:space-between;">
            <b style="font-size:12.5px;">Show / Hide Columns</b>
            <div><button class="ypill" id="colAllBtn">All</button> <button class="ypill" id="colNoneBtn">Minimal</button></div>
          </div>
          <div class="col-grid" id="colGrid"></div>
        </div>
      </div>
      <button class="dl-btn" id="dlCsvBtn">&#11015; Download Filtered CSV</button>
    </div>
    <div class="row-flex" style="margin-bottom:8px;">
      <label>From <input type="date" id="fromDate" value="2016-01-01" /></label>
      <label>To <input type="date" id="toDate" value="2026-12-31" /></label>
      <label>Side <select id="sideSel"><option value="ALL">ALL</option><option value="LONG">LONG</option><option value="SHORT">SHORT</option></select></label>
      <label>Outcome <select id="outSel"><option value="ALL">ALL</option><option value="TP">TP</option><option value="SL">SL</option><option value="EOD">EOD</option><option value="UNFILLED">UNFILLED</option></select></label>
      <label>Min MFE R <input type="number" id="minMfeR" placeholder="e.g. 1.0" step="0.5" style="width:75px;" /></label>
      <label>Max Target % <input type="number" id="maxTgtPct" placeholder="None" step="0.25" min="0.1" style="width:75px;" /></label>
      <label>No Entry After <input type="time" id="cutoffTime" value="15:10" style="width:95px;" /></label>
      <label>Symbol <input type="text" id="symSearch" placeholder="e.g. INFY" style="width:95px;" /></label>
    </div>
    <div class="row-flex" id="yearPills"></div>
  </div>

  <div class="summary-box" id="summaryBox"></div>
  <div class="kpis" id="kpiGrid"></div>

  <div style="margin-bottom:14px;">
    <h3 style="margin:0 0 6px;font-size:14px;">Pivot Version Comparison (Live for Active Date Lens, Max Target %, &amp; Cutoff)</h3>
    <div class="tbl-wrap">
      <table>
        <thead><tr><th class="tal">Pivot Version</th><th>Signals</th><th>Filled</th><th>Wins</th><th>Win Rate</th><th>Total R</th><th>Gross &#8377;</th><th>Fric &#8377;</th><th>Net &#8377;</th></tr></thead>
        <tbody id="pivotCmpBody"></tbody>
      </table>
    </div>
  </div>

  <div style="margin-bottom:14px;">
    <h3 style="margin:0 0 6px;font-size:14px;">Year-by-Year Summary (Active Lens &amp; Variant)</h3>
    <div class="tbl-wrap">
      <table>
        <thead><tr><th class="tal">Year</th><th>Signals</th><th>Filled</th><th>Wins</th><th>Win Rate</th><th>Total R</th><th>Gross &#8377;</th><th>Fric &#8377;</th><th>Net &#8377;</th></tr></thead>
        <tbody id="yrBody"></tbody>
      </table>
    </div>
  </div>

  <div class="pager">
    <span id="pageInfo"></span>
    <div><button id="prevBtn">&larr; Prev</button> <button id="nextBtn">Next &rarr;</button></div>
  </div>

  <div class="tbl-wrap">
    <table id="tradeTable">
      <thead>
        <tr>
          <th class="tal">Symbol</th><th class="tal">Date</th><th class="tal">5m BO</th><th class="tal">1m Fail</th><th class="tal">1m Conf</th><th class="tal">Side</th>
          <th class="tal">Trend (2/5/6)</th><th class="tal">Aligned</th>
          <th>VRZ</th><th>Entry</th><th>SL</th><th>Target</th>
          <th>Risk %</th><th>3R Tgt %</th><th>MFE R</th><th>MFE %</th><th>Day Max R</th><th>Day Max %</th>
          <th>Prev SW1</th><th>SW1 %</th><th>Prev SW2</th><th>SW2 %</th>
          <th>In</th><th>Out</th><th>Exit Px</th><th>Qty</th>
          <th class="tal">Outcome</th><th>R</th><th>Gross &#8377;</th><th>Fric &#8377;</th><th>Net &#8377;</th>
        </tr>
      </thead>
      <tbody id="tbody"></tbody>
    </table>
  </div>

<script>
const DATA = {json.dumps(compact, separators=(",", ":"))};
// 0:sym,1:date,2:bo_t,3:fail_t,4:conf_t,5:side,6:tr2,7:tr5,8:tr6,9:a2,10:a5,11:a6,12:aligned,
// 13:vrz,14:entry,15:sl,16:tgt,17:risk_pct,18:tgt_pct,19:mfe_r,20:mfe_pct,21:day_max_r,22:day_max_pct,
// 23:sw1,24:sw1_pct,25:sw2,26:sw2_pct,27:in_t,28:out_t,29:exit_px,30:qty,31:out,32:r,33:gross,34:fric,35:net,36:year,37:ts_epoch,38:fail_epoch,39:conf_epoch
let variant = "all";
let page = 0;
let lastFiltered = [];
const PAGE_SIZE = 150;

const META = {{
  all: "<b>All Signals:</b> 5m breakout &rarr; 1m failure (&le;5m) &rarr; 1m confirmation (&le;10m) &rarr; immediate 0.1% VRZ entry, with MFE, Day Max Height, and Previous Swing Targets.",
  a2: "<b>Trend-Aligned (2-Bar Pivot):</b> Filtered to 2-bar pivot <code>UP</code> (Long) / <code>DN</code> (Short).",
  a5: "<b>Trend-Aligned (5-Bar Pivot):</b> Filtered to 5-bar pivot <code>UP</code> (Long) / <code>DN</code> (Short).",
  a6: "<b>Trend-Aligned (6-Bar Pivot):</b> Filtered to 6-bar pivot <code>UP</code> (Long) / <code>DN</code> (Short)."
}};

const pills = [["All","2016-01-01","2026-12-31"]];
for (const y of {json.dumps(sorted(years_done))}) pills.push([String(y), `${{y}}-01-01`, `${{y}}-12-31`]);
document.getElementById("yearPills").innerHTML = pills.map((p,i) =>
  `<button class="ypill ${{i===0?'active':''}}" data-f="${{p[1]}}" data-t="${{p[2]}}">${{p[0]}}</button>`
).join("");

document.querySelectorAll(".ypill").forEach(b => b.addEventListener("click", () => {{
  document.querySelectorAll(".ypill").forEach(x => x.classList.remove("active"));
  b.classList.add("active");
  document.getElementById("fromDate").value = b.dataset.f;
  document.getElementById("toDate").value = b.dataset.t;
  page = 0; render();
}}));

function evalRow(r, capPct) {{
  let rVal = r[32], grossVal = r[33], fricVal = r[34], netVal = r[35], outVal = r[31];
  if (!isNaN(capPct) && capPct > 0 && outVal !== "UNFILLED" && capPct < r[18] && r[19] >= capPct) {{
    rVal = r[17] > 0 ? +(capPct / r[17]).toFixed(2) : r[32];
    grossVal = +((capPct / 100.0 * r[14]) * r[30]).toFixed(2);
    netVal = +(grossVal - fricVal).toFixed(2);
    outVal = "TP_CAP";
  }}
  return {{ r: rVal, gross: grossVal, fric: fricVal, net: netVal, outcome: outVal }};
}}

function render() {{
  const fD = document.getElementById("fromDate").value;
  const tD = document.getElementById("toDate").value;
  const sF = document.getElementById("sideSel").value;
  const oF = document.getElementById("outSel").value;
  const mfeVal = parseFloat(document.getElementById("minMfeR").value);
  const capPct = parseFloat(document.getElementById("maxTgtPct").value);
  const cutoffHM = document.getElementById("cutoffTime").value || "15:10";
  const qF = document.getElementById("symSearch").value.trim().toUpperCase();
  document.getElementById("summaryBox").innerHTML = `${{META[variant]}} <br><span style="color:#8b949e;">Active Controls: Max Target % = <b>${{!isNaN(capPct) && capPct > 0 ? capPct + '%' : '3R (No Cap)'}}</b> &middot; No Entry After = <b>${{cutoffHM}} IST</b></span>`;

  const baseRows = DATA.filter(r => {{
    if (r[1] < fD || r[1] > tD) return false;
    if (r[27] !== "-" && r[27] >= cutoffHM) return false;
    if (r[27] === "-" && r[4] >= cutoffHM) return false;
    if (sF !== "ALL" && r[5] !== sF) return false;
    if (!isNaN(mfeVal) && r[19] < mfeVal) return false;
    if (qF && !r[0].includes(qF)) return false;
    return true;
  }});

  // Live Pivot Comparison Table (All, 2-Bar, 5-Bar, 6-Bar)
  const cmpDefs = [["All Signals", null], ["Trend-Aligned (2-Bar)", 9], ["Trend-Aligned (5-Bar)", 10], ["Trend-Aligned (6-Bar)", 11]];
  document.getElementById("pivotCmpBody").innerHTML = cmpDefs.map(([lbl, kIdx]) => {{
    const sub = kIdx === null ? baseRows : baseRows.filter(r => r[kIdx] === 1);
    let fl = 0, wn = 0, tr = 0, tg = 0, tf = 0, tn = 0;
    for (const r of sub) {{
      if (r[31] === "UNFILLED") continue;
      const ev = evalRow(r, capPct);
      if (oF !== "ALL" && ev.outcome !== oF && !(oF === "TP" && ev.outcome === "TP_CAP")) continue;
      fl++; if (ev.r > 0) wn++;
      tr += ev.r; tg += ev.gross; tf += ev.fric; tn += ev.net;
    }}
    const wr = fl ? (wn / fl * 100).toFixed(1) : "0.0";
    const nc = tn > 0 ? "pos" : (tn < 0 ? "neg" : "");
    return `<tr><td class="tal"><b>${{lbl}}</b></td><td>${{sub.length}}</td><td>${{fl}}</td><td>${{wn}}</td><td>${{wr}}%</td><td class="${{nc}}">${{tr>=0?'+':''}}${{tr.toFixed(2)}}R</td><td>${{tg.toFixed(2)}}</td><td>${{tf.toFixed(2)}}</td><td class="${{nc}}"><b>${{tn.toFixed(2)}}</b></td></tr>`;
  }}).join("");

  const rows = baseRows.filter(r => {{
    if (variant === "a2" && !r[9]) return false;
    if (variant === "a5" && !r[10]) return false;
    if (variant === "a6" && !r[11]) return false;
    const ev = evalRow(r, capPct);
    if (oF !== "ALL" && ev.outcome !== oF && !(oF === "TP" && ev.outcome === "TP_CAP")) return false;
    return true;
  }});
  lastFiltered = rows;

  const filled = rows.filter(r => r[31] !== "UNFILLED");
  const evals = filled.map(r => evalRow(r, capPct));
  const wins = evals.filter(e => e.r > 0);
  const totR = evals.reduce((a, b) => a + b.r, 0);
  const gross = evals.reduce((a, b) => a + b.gross, 0);
  const fric = evals.reduce((a, b) => a + b.fric, 0);
  const net = evals.reduce((a, b) => a + b.net, 0);
  const wr = filled.length ? (wins.length / filled.length * 100).toFixed(1) : "0.0";

  document.getElementById("kpiGrid").innerHTML = `
    <div class="kpi"><div class="lbl">Signals / Filled</div><div class="val">${{rows.length}} / ${{filled.length}}</div></div>
    <div class="kpi"><div class="lbl">Wins / Win Rate</div><div class="val">${{wins.length}} (${{wr}}%)</div></div>
    <div class="kpi"><div class="lbl">Total R</div><div class="val ${{totR>=0?'pos':'neg'}}">${{totR>=0?'+':''}}${{totR.toFixed(2)}}R</div></div>
    <div class="kpi"><div class="lbl">Gross PnL</div><div class="val ${{gross>=0?'pos':'neg'}}">&#8377;${{gross.toLocaleString('en-IN',{{minimumFractionDigits:2,maximumFractionDigits:2}})}}</div></div>
    <div class="kpi"><div class="lbl">Friction</div><div class="val">&#8377;${{fric.toLocaleString('en-IN',{{minimumFractionDigits:2,maximumFractionDigits:2}})}}</div></div>
    <div class="kpi"><div class="lbl">Net PnL</div><div class="val ${{net>=0?'pos':'neg'}}">&#8377;${{net.toLocaleString('en-IN',{{minimumFractionDigits:2,maximumFractionDigits:2}})}}</div></div>
  `;

  const byY = {{}};
  for (const r of rows) {{
    const y = String(r[36]);
    if (!byY[y]) byY[y] = {{ sig:0, fill:0, win:0, r:0, g:0, f:0, n:0 }};
    byY[y].sig++;
    if (r[31] !== "UNFILLED") {{
      const ev = evalRow(r, capPct);
      byY[y].fill++;
      if (ev.r > 0) byY[y].win++;
      byY[y].r += ev.r; byY[y].g += ev.gross; byY[y].f += ev.fric; byY[y].n += ev.net;
    }}
  }}
  document.getElementById("yrBody").innerHTML = Object.keys(byY).sort().map(y => {{
    const d = byY[y];
    const ywr = d.fill ? (d.win / d.fill * 100).toFixed(1) : "0.0";
    const nc = d.n > 0 ? "pos" : (d.n < 0 ? "neg" : "");
    return `<tr><td class="tal"><b>${{y}}</b></td><td>${{d.sig}}</td><td>${{d.fill}}</td><td>${{d.win}}</td><td>${{ywr}}%</td><td class="${{nc}}">${{d.r.toFixed(2)}}R</td><td>${{d.g.toFixed(2)}}</td><td>${{d.f.toFixed(2)}}</td><td class="${{nc}}"><b>${{d.n.toFixed(2)}}</b></td></tr>`;
  }}).join("");

  const maxPage = Math.max(0, Math.ceil(rows.length / PAGE_SIZE) - 1);
  if (page > maxPage) page = maxPage;
  const slice = rows.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE);
  document.getElementById("pageInfo").textContent = `Showing ${{rows.length ? page*PAGE_SIZE+1 : 0}}–${{Math.min(rows.length,(page+1)*PAGE_SIZE)}} of ${{rows.length}} signals (Page ${{page+1}} / ${{maxPage+1}})`;
  document.getElementById("prevBtn").disabled = page <= 0;
  document.getElementById("nextBtn").disabled = page >= maxPage;

  const fmt = (v, d=2) => (v === null || v === undefined) ? "-" : Number(v).toFixed(d);
  document.getElementById("tbody").innerHTML = slice.map(r => {{
    const ev = evalRow(r, capPct);
    const bc = (ev.outcome==="TP"||ev.outcome==="TP_CAP")?"b-tp":(ev.outcome==="SL"?"b-sl":(ev.outcome==="EOD"?"b-eod":"b-unf"));
    const nc = ev.net > 0 ? "pos" : (ev.net < 0 ? "neg" : "");
    const ac = r[12].startsWith("YES") ? "pos" : "neg";
    return `<tr>
      <td class="tal"><a class="sym-link" href="{charts_rel}/${{r[36]}}/${{encodeURIComponent(r[0])}}.html?ts=${{r[37]}}&fail_ts=${{r[38]}}&conf_ts=${{r[39]}}&entry=${{r[14]}}&sl=${{r[15]}}&tgt=${{r[16]}}&dir=${{r[5]}}&out=${{ev.outcome}}&hide_res=0" target="_blank">${{r[0]}} &rarr;</a></td>
      <td class="tal">${{r[1]}}</td><td class="tal">${{r[2]}}</td><td class="tal">${{r[3]}}</td><td class="tal">${{r[4]}}</td><td class="tal">${{r[5]}}</td>
      <td class="tal">${{r[6]}} / ${{r[7]}} / ${{r[8]}}</td><td class="tal ${{ac}}"><b>${{r[12]}}</b></td>
      <td>${{r[13].toFixed(1)}}</td><td>${{r[14].toFixed(2)}}</td><td>${{r[15].toFixed(2)}}</td><td>${{r[16].toFixed(2)}}</td>
      <td>${{fmt(r[17],2)}}%</td><td>${{fmt(r[18],2)}}%</td><td>${{fmt(r[19],2)}}R</td><td>${{fmt(r[20],2)}}%</td><td>${{fmt(r[21],2)}}R</td><td>${{fmt(r[22],2)}}%</td>
      <td>${{fmt(r[23],2)}}</td><td>${{r[24]!==null?fmt(r[24],2)+'%':'-'}}</td><td>${{fmt(r[25],2)}}</td><td>${{r[26]!==null?fmt(r[26],2)+'%':'-'}}</td>
      <td>${{r[27]}}</td><td>${{r[28]}}</td><td>${{r[29]?r[29].toFixed(2):'-'}}</td><td>${{r[30]}}</td>
      <td class="tal"><span class="badge ${{bc}}">${{ev.outcome}}</span></td>
      <td class="${{nc}}">${{ev.r.toFixed(2)}}R</td><td>${{ev.gross.toFixed(2)}}</td><td>${{ev.fric.toFixed(2)}}</td><td class="${{nc}}"><b>${{ev.net.toFixed(2)}}</b></td>
    </tr>`;
  }}).join("");
}}

document.getElementById("dlCsvBtn").addEventListener("click", () => {{
  const headers = ["Symbol","Date","5m_BO","1m_Fail","1m_Conf","Side","Trend_2","Trend_5","Trend_6","Aligned","VRZ","Entry","SL","Target","Risk_Pct","Tgt_Pct","MFE_R","MFE_Pct","Day_Max_R","Day_Max_Pct","Prev_SW1","Prev_SW1_Pct","Prev_SW2","Prev_SW2_Pct","In","Out","Exit_Px","Qty","Outcome","R","Gross_Rs","Fric_Rs","Net_Rs"];
  const order = [0,1,2,3,4,5,6,7,8,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31,32,33,34,35];
  const lines = [headers.join(",")];
  for (const r of lastFiltered) lines.push(order.map(idx => r[idx] ?? "").join(","));
  const blob = new Blob([lines.join("\\n")], {{ type: "text/csv;charset=utf-8;" }});
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `bof_trend_1m_exp_${{variant}}.csv`;
  document.body.appendChild(a); a.click(); document.body.removeChild(a); URL.revokeObjectURL(url);
}});

document.querySelectorAll(".tab[data-v]").forEach(b => b.addEventListener("click", () => {{
  document.querySelectorAll(".tab[data-v]").forEach(x => x.classList.remove("active"));
  b.classList.add("active"); variant = b.dataset.v; page = 0; render();
}}));
["fromDate","toDate","sideSel","outSel","minMfeR","maxTgtPct","cutoffTime","symSearch"].forEach(id => document.getElementById(id).addEventListener("input", () => {{ page = 0; render(); }}));
document.getElementById("prevBtn").addEventListener("click", () => {{ if (page > 0) {{ page--; render(); }} }});
document.getElementById("nextBtn").addEventListener("click", () => {{ page++; render(); }});

const colStyle = document.createElement("style");
document.head.appendChild(colStyle);
const ths = Array.from(document.querySelectorAll("#tradeTable thead th"));
const LS_KEY = "bof_1m_exp_hidden_cols_v1";
let hiddenCols = new Set(JSON.parse(localStorage.getItem(LS_KEY) || "[]"));
function applyColVisibility() {{
  colStyle.textContent = Array.from(hiddenCols).map(i => `#tradeTable th:nth-child(${{i+1}}), #tradeTable td:nth-child(${{i+1}}) {{ display:none; }}`).join("\\n");
  localStorage.setItem(LS_KEY, JSON.stringify(Array.from(hiddenCols)));
}}
function renderColMenu() {{
  document.getElementById("colGrid").innerHTML = ths.map((th, idx) =>
    `<label><input type="checkbox" data-cidx="${{idx}}" ${{hiddenCols.has(idx) ? "" : "checked"}} /> ${{th.textContent}}</label>`
  ).join("");
  document.querySelectorAll("#colGrid input[data-cidx]").forEach(chk => chk.addEventListener("change", () => {{
    const idx = parseInt(chk.dataset.cidx, 10);
    if (chk.checked) hiddenCols.delete(idx); else hiddenCols.add(idx);
    applyColVisibility();
  }}));
}}
document.getElementById("colToggleBtn").addEventListener("click", (e) => {{ e.stopPropagation(); document.getElementById("colMenu").classList.toggle("open"); }});
document.addEventListener("click", (e) => {{ const m = document.getElementById("colMenu"); if (!m.contains(e.target) && e.target.id !== "colToggleBtn") m.classList.remove("open"); }});
document.getElementById("colAllBtn").addEventListener("click", () => {{ hiddenCols.clear(); applyColVisibility(); renderColMenu(); }});
document.getElementById("colNoneBtn").addEventListener("click", () => {{
  const keep = new Set([0,1,3,4,5,7,9,10,11,14,16,26,27,30]);
  hiddenCols = new Set(ths.map((_, i) => i).filter(i => !keep.has(i)));
  applyColVisibility(); renderColMenu();
}});
applyColVisibility(); renderColMenu(); render();
</script>
</body>
</html>
"""
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(html_doc, encoding="utf-8")


def main() -> None:
    p = argparse.ArgumentParser(description="Experimental 5m-BO + 1m-Failure/Confirmation BOF Backtester.")
    p.add_argument("--data-root", default="data")
    p.add_argument("--m1-dir", default=r"c:\Guna\Antigravity\AlgoTrading-OpenAlgo\data\research_fresh_cache")
    p.add_argument("--years", default="2016-2026")
    p.add_argument("--symbols", default="", help="Comma-separated symbols; blank uses universe-dir or all.")
    p.add_argument("--universe-dir", default="charts/bof_raw30_1bar_n50_next50_bank_2026_Nov_02_13")
    p.add_argument("--fail-window-mins", type=int, default=5)
    p.add_argument("--confirm-window-mins", type=int, default=10)
    p.add_argument("--min-pivot", type=int, default=2)
    p.add_argument("--entry-offset-pct", type=float, default=0.001)
    p.add_argument("--sl-offset-pct", type=float, default=0.001)
    p.add_argument("--reward-r", type=float, default=3.0)
    p.add_argument("--eod-time", default="15:10")
    p.add_argument("--capital", type=float, default=100000.0)
    p.add_argument("--leverage", type=float, default=4.5)
    p.add_argument("--risk-pct", type=float, default=0.01)
    p.add_argument("--workers", type=int, default=10)
    p.add_argument("--build-charts", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--charts-dir", default="charts/bof_trend_1m_exp_10y_nifty100")
    p.add_argument("--out-csv", default="output/bof_trend_1m_exp_10y_nifty100.csv")
    p.add_argument("--out-html", default="output/bof_trend_1m_exp_10y_nifty100_lens.html")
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

    cfg = BOFTrend1mConfig(
        m1_dir=args.m1_dir,
        fail_window_mins=args.fail_window_mins,
        confirm_window_mins=args.confirm_window_mins,
        min_pivot=args.min_pivot,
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
    years_done: list[int] = []
    out_csv = Path(args.out_csv)
    out_html = Path(args.out_html)
    charts_rel = "../" + args.charts_dir.replace("\\", "/").lstrip("./")

    for yr in years:
        done_cnt = 0
        stop_evt = threading.Event()
        yr_rows: list[dict] = []

        def _ticker(cur_y=yr) -> None:
            while not stop_evt.wait(30.0):
                pct = done_cnt / max(1, len(syms)) * 100
                bar = "#" * int(pct // 5) + "-" * (20 - int(pct // 5))
                print(f"  [Year {cur_y}] [{bar}] {done_cnt}/{len(syms)} ({pct:5.1f}%) | {time.time()-t0:.0f}s | total_signals={len(all_rows)+len(yr_rows)}", flush=True)

        threading.Thread(target=_ticker, daemon=True).start()
        try:
            tasks = [(s, yr, cfg, args.build_charts, args.charts_dir, args.data_root) for s in syms]
            with ProcessPoolExecutor(max_workers=args.workers) as ex:
                for f in as_completed([ex.submit(process_symbol, t) for t in tasks]):
                    done_cnt += 1
                    yr_rows.extend(f.result())
        finally:
            stop_evt.set()

        all_rows.extend(yr_rows)
        years_done.append(yr)
        all_rows.sort(key=lambda r: (r["bo_ts"], r["symbol"]))
        out_csv.parent.mkdir(parents=True, exist_ok=True)
        if all_rows:
            with open(out_csv, "w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=list(all_rows[0].keys()))
                w.writeheader()
                w.writerows(all_rows)
        build_lens_html(all_rows, out_html, charts_rel, years_done, len(syms))
        print(f"Year {yr} complete ({len(yr_rows)} signals) -> updated {out_html.name} (total={len(all_rows)}, {time.time()-t0:.0f}s)", flush=True)

    print(f"Finished all years {years_done[0]}-{years_done[-1]}: {len(all_rows)} signals")
    for label, key in [("ALL", None), ("TREND_2", "a2"), ("TREND_5", "a5"), ("TREND_6", "a6")]:
        sub = [r for r in all_rows if (key is None or r[key] == 1)]
        filled = [r for r in sub if r["outcome"] != "UNFILLED"]
        wins = [r for r in filled if r["r"] > 0]
        print(f"  {label}: signals={len(sub)}, filled={len(filled)}, wins={len(wins)} ({len(wins)/max(1,len(filled))*100:.1f}%), R={sum(r['r'] for r in filled):.2f}R, Net=Rs {sum(r['net'] for r in filled):.2f}")


if __name__ == "__main__":
    main()
