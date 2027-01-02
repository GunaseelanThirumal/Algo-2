"""Fast Local Dynamic Ledger Server (`1-2s` recalculation for ANY entry/SL/target/filter/compounding rule)."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from htf_sr import Candle, HTFLevel, HTFSRConfig
from live_engine.config import LiveEngineConfig
from live_engine.indicators import (
    Candle5mAggregator,
    calculate_zerodha_friction,
    create_htf_engine,
    min_idx_to_dt,
    min_idx_to_hhmm,
)
from live_engine.kite_feed import KiteFeedSimulator
from ttf_reversal.models import ReversalScenario, ReversalSignal, TTFState
from visualizer import build_verification_html

HHMM_LUT = [min_idx_to_hhmm(m) for m in range(375)]


def _hhmm_to_min(hhmm: str) -> int:
    hh, mm = map(int, hhmm.split(":"))
    return (hh * 60 + mm) - (9 * 60 + 15)


class MicroCacheEngine:
    """Holds all 10Y raw PDF signals + signal-day 1m bars in RAM for ~1s full-10Y replay."""

    def __init__(self, sig_path: Path, m1_path: Path) -> None:
        t0 = time.time()
        sig_df = pd.read_parquet(sig_path)
        m1_df = pd.read_parquet(m1_path)

        # Index 1m bars by (symbol, date) -> sorted list of (m_idx, o, h, l, c)
        self.m1_by_key: dict[tuple[str, str], list[tuple[int, float, float, float, float]]] = {}
        for (sym, d_str), grp in m1_df.groupby(["symbol", "date"], sort=False):
            self.m1_by_key[(sym, d_str)] = list(
                zip(
                    grp["m_idx"].astype(int).tolist(),
                    grp["open"].astype(float).tolist(),
                    grp["high"].astype(float).tolist(),
                    grp["low"].astype(float).tolist(),
                    grp["close"].astype(float).tolist(),
                )
            )

        self.signals: list[dict] = []
        for r in sig_df.to_dict("records"):
            sws = [float(x) for x in str(r["swings_json"]).split(",") if x]
            r["swings"] = sws
            self.signals.append(r)

        self.progress = {"done": 0, "total": len(self.signals), "running": False}
        print(f"Loaded {len(self.signals):,} signals and {len(self.m1_by_key):,} signal-days in {time.time()-t0:.2f}s", flush=True)

    def recalculate(self, p: dict) -> dict:
        t0 = time.time()
        self.progress = {"done": 0, "total": len(self.signals), "running": True}
        from_d = p.get("from_date", "2016-01-01")
        to_d = p.get("to_date", "2026-12-01")
        variant = p.get("variant", "all")
        side_f = p.get("side", "ALL")
        sym_q = str(p.get("symbol", "")).strip().upper()

        entry_mode = p.get("entry_mode", "immediate_open")  # immediate_open | vrz_band | vrz_offset
        vrz_min_pct = float(p.get("entry_vrz_min_pct", 0.1)) / 100.0
        vrz_max_pct = float(p.get("entry_vrz_max_pct", 0.2)) / 100.0
        vrz_off_pct = float(p.get("entry_offset_pct", 0.1)) / 100.0

        sl_mode = p.get("sl_mode", "extreme")  # extreme | bo | vrz
        sl_pct = float(p.get("sl_pct", 0.0)) / 100.0

        target_mode = p.get("target_mode", "r_mult")  # r_mult | fixed_pct | swing_prev
        reward_r = float(p.get("reward_r", 3.0))
        fixed_tgt_pct = float(p.get("fixed_target_pct", 3.0)) / 100.0
        sw_min_pct = float(p.get("swing_min_pct", 0.7))
        sw_max_pct = float(p.get("swing_max_pct", 4.0))

        start_min = _hhmm_to_min(p.get("start_time", "09:15"))
        cutoff_min = _hhmm_to_min(p.get("cutoff_time", "15:00"))
        eod_min = _hhmm_to_min(p.get("eod_time", "15:10"))

        min_risk_pct = float(p.get("min_risk_pct", 0.0))
        max_risk_pct = float(p.get("max_risk_pct", 0.0))
        min_spd = float(p.get("min_speed", 0.0))
        max_spd = float(p.get("max_speed", 0.0))
        min_ctrl = float(p.get("min_ctrl", 0.0))
        min_ext = float(p.get("min_ext", 0.0))
        max_pb = float(p.get("max_pb", 0.0))

        max_conc = int(p.get("max_concurrent", 1))
        sizing_mode = p.get("sizing_mode", "full")
        capital = float(p.get("capital", 100000.0))
        leverage = float(p.get("leverage", 4.5))
        risk_pct_cap = float(p.get("risk_pct", 1.0)) / 100.0
        compound_yearly = bool(p.get("compound_yearly", True))
        max_wait_mins = int(p.get("max_wait_mins", 0) or 0)

        candidates: list[dict] = []
        for idx_s, s in enumerate(self.signals, start=1):
            if idx_s % 2000 == 0:
                self.progress["done"] = idx_s
            d_str = s["date"]
            if d_str < from_d or d_str > to_d:
                continue
            side = s["side"]
            if side_f != "ALL" and side != side_f:
                continue
            if sym_q and sym_q not in s["symbol"]:
                continue
            tr2 = s["tr2"]
            if variant == "a2" and not ((side == "LONG" and tr2 == "UP") or (side == "SHORT" and tr2 == "DN")):
                continue
            if variant == "pdf_regime":
                if tr2 == "UP" and side != "LONG":
                    continue
                if tr2 == "DN" and side != "SHORT":
                    continue
                if tr2 not in ("UP", "DN", "OTHER"):
                    continue
            if variant == "no_up_short" and tr2 == "UP" and side == "SHORT":
                continue

            if min_spd > 0 and s["rel_mom"] < min_spd:
                continue
            if max_spd > 0 and s["rel_mom"] > max_spd:
                continue
            if min_ctrl > 0 and s["ctrl_ratio"] < min_ctrl:
                continue
            if min_ext > 0 and s["ext_ratio"] < min_ext:
                continue
            if max_pb > 0 and s["last_pb"] > max_pb:
                continue

            bars = self.m1_by_key.get((s["symbol"], d_str))
            if not bars:
                continue

            is_long = side == "LONG"
            vrz = s["vrz"]
            if sl_mode == "extreme":
                anc = min(s["b1_low"], s["b2_low"]) if is_long else max(s["b1_high"], s["b2_high"])
            elif sl_mode == "bo":
                anc = s["b1_low"] if is_long else s["b1_high"]
            else:
                anc = vrz
            sl = round(anc * (1.0 - sl_pct) if is_long else anc * (1.0 + sl_pct), 2)

            fc_min = s["fail_close_min"]
            if fc_min >= cutoff_min:
                continue

            # Determine Entry on 1m bars starting at fc_min
            fill_min = None
            fill_px = None
            if entry_mode == "immediate_open":
                for mi, o, h, l, c in bars:
                    if mi == fc_min:
                        if mi >= start_min and mi < cutoff_min:
                            fill_min, fill_px = mi, round(o, 2)
                        break
            elif entry_mode == "vrz_band":
                n_lo = round(vrz * (1.0 + vrz_min_pct), 2) if is_long else round(vrz * (1.0 - vrz_max_pct), 2)
                n_hi = round(vrz * (1.0 + vrz_max_pct), 2) if is_long else round(vrz * (1.0 - vrz_min_pct), 2)
                for mi, o, h, l, c in bars:
                    if mi < fc_min:
                        continue
                    if mi >= cutoff_min or (max_wait_mins > 0 and mi >= fc_min + max_wait_mins):
                        break
                    if (is_long and l <= sl) or (not is_long and h >= sl):
                        break
                    if mi < start_min:
                        continue
                    if n_lo <= o <= n_hi:
                        fill_min, fill_px = mi, round(o, 2)
                        break
                    if max(l, n_lo) <= min(h, n_hi):
                        fill_min = mi
                        fill_px = n_hi if o > n_hi else n_lo
                        break
            else:  # vrz_offset
                lim = round(vrz * (1.0 + vrz_off_pct), 2) if is_long else round(vrz * (1.0 - vrz_off_pct), 2)
                for mi, o, h, l, c in bars:
                    if mi < fc_min:
                        continue
                    if mi >= cutoff_min or (max_wait_mins > 0 and mi >= fc_min + max_wait_mins):
                        break
                    if (is_long and l <= sl) or (not is_long and h >= sl):
                        break
                    if mi < start_min:
                        continue
                    if l <= lim <= h:
                        fill_min, fill_px = mi, lim
                        break

            if fill_min is None or fill_px is None:
                continue

            risk_ps = (fill_px - sl) if is_long else (sl - fill_px)
            if risk_ps <= 0 or fill_px <= 0:
                continue
            rk_pct = risk_ps / fill_px * 100.0
            if min_risk_pct > 0 and rk_pct < min_risk_pct:
                continue
            if max_risk_pct > 0 and rk_pct > max_risk_pct:
                continue

            # Resolve Target
            tgt = None
            if target_mode == "swing_prev":
                for sw_px in s["swings"]:
                    dist_pct = ((sw_px - fill_px) if is_long else (fill_px - sw_px)) / fill_px * 100.0
                    if sw_min_pct <= dist_pct <= sw_max_pct:
                        tgt = round(sw_px, 2)
                        break
                if tgt is None:
                    continue
            elif target_mode == "fixed_pct":
                tgt = round(fill_px * (1.0 + fixed_tgt_pct) if is_long else fill_px * (1.0 - fixed_tgt_pct), 2)
            else:
                tgt = round(fill_px + reward_r * risk_ps if is_long else fill_px - reward_r * risk_ps, 2)

            # Replay Exit strictly SL-first from fill_min onward
            out_min, exit_px, outcome = None, None, None
            for mi, o, h, l, c in bars:
                if mi < fill_min:
                    continue
                if mi > fill_min and mi >= eod_min:
                    out_min, exit_px, outcome = mi, round(c, 2), "EOD"
                    break
                if is_long:
                    if l <= sl:
                        out_min, exit_px, outcome = mi, sl, "SL"
                        break
                    if h >= tgt:
                        out_min, exit_px, outcome = mi, tgt, "TP"
                        break
                else:
                    if h >= sl:
                        out_min, exit_px, outcome = mi, sl, "SL"
                        break
                    if l <= tgt:
                        out_min, exit_px, outcome = mi, tgt, "TP"
                        break
            if outcome is None:
                last_b = bars[-1]
                out_min, exit_px, outcome = last_b[0], round(last_b[4], 2), "EOD"

            pnl_ps = (exit_px - fill_px) if is_long else (fill_px - exit_px)
            r_val = round(pnl_ps / risk_ps, 2)
            candidates.append({
                "symbol": s["symbol"],
                "date": d_str,
                "bo_time": s["bo_time"],
                "fail_time": s["fail_time"],
                "in_time": HHMM_LUT[fill_min],
                "out_time": HHMM_LUT[out_min],
                "side": side,
                "tr2": tr2,
                "vrz": round(vrz, 2),
                "entry": fill_px,
                "sl": sl,
                "risk_pct": round(rk_pct, 2),
                "tgt": tgt,
                "exit_px": exit_px,
                "outcome": outcome,
                "r_val": r_val,
                "pnl_ps": pnl_ps,
                "risk_ps": risk_ps,
                "rel_mom": round(s["rel_mom"], 2),
                "ctrl_ratio": round(s["ctrl_ratio"], 2),
                "priority_score": s["priority_score"],
            })

        # Chronological Slot Allocation (respecting same-symbol non-overlap too) & Within-Year Compounding
        candidates.sort(key=lambda x: (x["date"], x["in_time"], -x["priority_score"], x["symbol"]))
        active: list[tuple[str, str]] = []  # (out_key, symbol)
        cur_yr: str | None = None
        cur_eq: float = capital
        trades_out: list[dict] = []

        for c in candidates:
            in_k = f"{c['date']} {c['in_time']}"
            out_k = f"{c['date']} {c['out_time']}"
            active = [(ok, sm) for (ok, sm) in active if ok > in_k]
            if any(sm == c["symbol"] for _, sm in active):
                continue
            if max_conc <= 0 or len(active) < max_conc:
                active.append((out_k, c["symbol"]))
                yr = c["date"][:4]
                if yr != cur_yr:
                    cur_yr = yr
                    cur_eq = capital if compound_yearly else capital
                eq_use = cur_eq if compound_yearly else capital
                is_long = c["side"] == "LONG"
                max_q = int((eq_use * leverage) // c["entry"])
                qty = max_q if sizing_mode == "full" else min(max_q, int((eq_use * risk_pct_cap) // max(1e-6, c["risk_ps"])))
                qty = max(0, qty)
                gross = round(c["pnl_ps"] * qty, 2)
                fric = round(
                    calculate_zerodha_friction(c["entry"], qty, "BUY" if is_long else "SELL")
                    + calculate_zerodha_friction(c["exit_px"], qty, "SELL" if is_long else "BUY"),
                    2,
                ) if qty > 0 else 0.0
                net = round(gross - fric, 2)
                if compound_yearly:
                    cur_eq = max(1000.0, cur_eq + net)
                trades_out.append({**c, "slot": "TAKEN", "skip_reason": "", "qty": qty, "gross": gross, "fric": fric, "net": net})
            else:
                trades_out.append({**c, "slot": "SKIPPED", "skip_reason": "Conc", "qty": 0, "gross": 0.0, "fric": 0.0, "net": 0.0})

        taken = [t for t in trades_out if t["slot"] == "TAKEN"]
        wins = [t for t in taken if t["net"] > 0]
        by_yr = defaultdict(lambda: [0, 0, 0.0, 0.0, 0.0, 0.0])
        by_mo = defaultdict(lambda: [0, 0, 0.0, 0.0, 0.0, 0.0])
        for t in taken:
            for b, k in ((by_yr, t["date"][:4]), (by_mo, t["date"][:7])):
                b[k][0] += 1; b[k][1] += int(t["net"] > 0)
                b[k][2] += t["r_val"]; b[k][3] += t["gross"]; b[k][4] += t["fric"]; b[k][5] += t["net"]

        self.progress = {"done": len(self.signals), "total": len(self.signals), "running": False}
        return {
            "elapsed_ms": round((time.time() - t0) * 1000, 1),
            "kpis": {
                "signals": len(trades_out),
                "taken": len(taken),
                "wins": len(wins),
                "wr": round(len(wins) / max(1, len(taken)) * 100, 1),
                "sum_r": round(sum(t["r_val"] for t in taken), 2),
                "gross": round(sum(t["gross"] for t in taken), 2),
                "fric": round(sum(t["fric"] for t in taken), 2),
                "net": round(sum(t["net"] for t in taken), 2),
            },
            "yearly": [{"k": k, "t": v[0], "w": v[1], "r": round(v[2], 2), "g": round(v[3], 2), "f": round(v[4], 2), "n": round(v[5], 2)} for k, v in sorted(by_yr.items())],
            "monthly": [{"k": k, "t": v[0], "w": v[1], "r": round(v[2], 2), "g": round(v[3], 2), "f": round(v[4], 2), "n": round(v[5], 2)} for k, v in sorted(by_mo.items())],
            "trades": trades_out,
        }

    def build_chart_html(self, sym: str, d_str: str, bo_time: str, fail_time: str, side: str, vrz_px: float, tgt_px: float) -> str:
        """Build a compact 1-prev-day + trade-day TradingView chart on-demand for any ledger row."""
        td = date.fromisoformat(d_str)
        cfg = LiveEngineConfig(require_2h=False, warmup_days=250)
        feed = KiteFeedSimulator(cfg)
        warm = feed.load_warmup_1m([sym], td, cfg.warmup_days)
        c_td, _ = feed._load_range_compact([sym], td.year, td, td)
        dm_td = c_td.get((sym, td), {})

        sym_days: dict[date, dict[int, tuple[float, float, float, float, float]]] = {}
        for d_val, bars in warm.get(sym, {}).items():
            sym_days[d_val] = {b.m_idx: (b.open, b.high, b.low, b.close, b.volume) for b in bars}
        if dm_td:
            sym_days[td] = dm_td

        all_ds = sorted(sym_days.keys())
        if td not in sym_days:
            return f"<h3>No 1m data found for {sym} on {d_str}</h3>"
        td_idx = all_ds.index(td)
        prev_d = all_ds[td_idx - 1] if td_idx > 0 else td

        agg = Candle5mAggregator()
        htf_eng = create_htf_engine(False)
        htf_cfg = HTFSRConfig.v3_bof_preset(regime_method="none", require_2h_confirmation=False)
        plot_c, plot_s, plot_1m = [], [], []
        b1_candle = b2_candle = None
        b2_idx = None
        b2_lv = None

        for d_val in all_ds:
            dm = sym_days[d_val]
            for mi in sorted(dm.keys()):
                o, h, l, c, v = dm[mi]
                if d_val == td:
                    plot_1m.append(Candle(timestamp=min_idx_to_dt(d_val, mi), open=o, high=h, low=l, close=c, volume=v))
                c5 = agg.push_1m(d_val, mi, o, h, l, c, v)
                if c5 is not None:
                    htf_st = htf_eng.update(c5)
                    if d_val >= prev_d and htf_st is not None:
                        c5_i = len(plot_c)
                        plot_c.append(c5)
                        plot_s.append(htf_st)
                        if d_val == td:
                            hm = c5.timestamp.strftime("%H:%M")
                            if hm == bo_time:
                                b1_candle = c5
                            elif hm == fail_time:
                                b2_candle = c5
                                b2_idx = c5_i
                                pool = htf_st.highest_levels if side == "SHORT" else htf_st.lowest_levels
                                if pool:
                                    b2_lv = min(pool, key=lambda lv: abs(lv.price - vrz_px))
            c5_end = agg.flush()
            if c5_end is not None:
                htf_st = htf_eng.update(c5_end)
                if d_val >= prev_d and htf_st is not None:
                    plot_c.append(c5_end)
                    plot_s.append(htf_st)

        plot_t = []
        for i, c5 in enumerate(plot_c):
            sigs = ()
            if i == b2_idx and b1_candle is not None and b2_candle is not None and b2_lv is not None:
                sigs = (
                    ReversalSignal(
                        level=b2_lv,
                        scenario=ReversalScenario.BOF_STRICT,
                        touch_time=b1_candle.timestamp,
                        reversal_time=b2_candle.timestamp,
                        reversed_candle_high=b2_candle.high,
                        reversed_candle_low=b2_candle.low,
                        target_price=tgt_px,
                        target_pivot_time=None,
                        target_confirmed_at=None,
                        breakout_candle_high=b1_candle.high,
                        breakout_candle_low=b1_candle.low,
                        breakout_candle_close=b1_candle.close,
                        reversed_candle_close=b2_candle.close,
                    ),
                )
            plot_t.append(TTFState(as_of=c5.timestamp + timedelta(minutes=5), new_signals=sigs))

        tmp_p = Path(tempfile.gettempdir()) / f"bof_dyn_{sym}_{d_str}.html"
        build_verification_html(f"{sym} ({d_str})", plot_c, plot_s, htf_cfg, tmp_p, ttf_states=plot_t, candles_1m=plot_1m)
        return tmp_p.read_text(encoding="utf-8")


DYNAMIC_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>PDF Strict 10Y Dynamic Ledger (Live Python Micro-Cache)</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background:#0f141e; color:#e0e3eb; margin:0; padding:18px 22px; }
  h1 { margin:0 0 4px; font-size:20px; }
  .sub { color:#8b949e; font-size:12.5px; margin-bottom:12px; }
  .panel { background:#161b26; border:1px solid #2d3748; border-radius:8px; padding:12px 14px; margin-bottom:12px; }
  .row-flex { display:flex; gap:10px; flex-wrap:wrap; align-items:center; margin-bottom:8px; }
  .tab, .ypill, .dl-btn { background:#1b2230; color:#c9d1d9; border:1px solid #2d3748; padding:5px 11px; border-radius:6px; cursor:pointer; font-weight:600; font-size:12px; }
  .tab.active { background:#2962ff; color:#fff; border-color:#2962ff; }
  .dl-btn { background:#196f3d; color:#fff; border-color:#26a69a; margin-left:auto; }
  input, select { background:#0f141e; color:#e0e3eb; border:1px solid #2d3748; border-radius:5px; padding:4px 7px; font-size:12px; }
  label { font-size:12px; color:#9ba3b0; display:flex; align-items:center; gap:5px; }
  .summary-box { background:#161b26; border:1px solid #2d3748; border-left:4px solid #2962ff; border-radius:6px; padding:10px 14px; margin-bottom:12px; font-size:13px; line-height:1.45; }
  .kpis { display:grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap:10px; margin-bottom:12px; }
  .kpi { background:#161b26; border:1px solid #2d3748; border-radius:6px; padding:10px 12px; }
  .kpi .lbl { font-size:11px; color:#8b949e; text-transform:uppercase; }
  .kpi .val { font-size:17px; font-weight:700; margin-top:4px; }
  .pos { color:#26a69a; } .neg { color:#ef5350; }
  .tbl-wrap { overflow-x:auto; max-height:460px; overflow-y:auto; }
  table { width:100%; border-collapse:collapse; background:#161b26; border:1px solid #2d3748; font-size:12px; }
  th, td { padding:6px 8px; border-bottom:1px solid #232b3a; text-align:right; white-space:nowrap; }
  th { background:#1b2230; color:#9ba3b0; font-weight:600; position:sticky; top:0; }
  .tal { text-align:left !important; }
  .badge { padding:2px 6px; border-radius:4px; font-weight:700; font-size:11px; }
  .b-tp { background:rgba(38,166,154,0.2); color:#26a69a; }
  .b-sl { background:rgba(239,83,80,0.2); color:#ef5350; }
  .b-eod { background:rgba(245,197,66,0.2); color:#f5c542; }
  .b-skip { background:rgba(239,83,80,0.18); color:#ef9a9a; }
  .b-take { background:rgba(38,166,154,0.18); color:#26a69a; }
</style>
</head>
<body>
  <h1>PDF Strict 10-Year (2016–2026) Dynamic Simulator Ledger</h1>
  <div class="sub">Powered by 1m Signal-Day Micro-Cache &middot; Recalculates ANY Entry, SL, Target, Filter, Slot &amp; Compounding rule in ~1 second</div>

  <div class="panel">
    <div class="row-flex">
      <button class="tab active" onclick="applyPreset('3m_opt')">Preset: 3M Opt (SHORT, 3R, 14:00, Imm Open)</button>
      <button class="tab" onclick="applyPreset('both_3pct')">Preset: Both Sides Best (ALL, Fixed 3%, Imm Open)</button>
      <button class="tab" onclick="applyPreset('both_3r')">Preset: Both Sides 3R (ALL, 9/11 Pos Yrs)</button>
      <button class="tab" onclick="applyPreset('10y_3pct')">Preset: 10Y Fixed 3% (ALL, 0.1-0.2% VRZ, 15:00)</button>
      <button class="tab" onclick="applyPreset('raw_pdf')">Preset: Raw PDF (ALL, 3R, Imm Open, 15:10)</button>
      <button class="tab" onclick="applyPreset('sec17_1')">Preset: PDF Sec 17.1 (UP->L / DN->S)</button>
      <span id="statusTxt" style="font-size:12px;color:#26a69a;margin-left:8px;"></span>
      <button class="dl-btn" id="dlCsvBtn">&#11015; Download CSV</button>
    </div>
    <div class="row-flex">
      <label>From <input type="date" id="from_date" value="2016-01-01" /></label>
      <label>To <input type="date" id="to_date" value="2026-12-01" /></label>
      <label>Regime <select id="variant"><option value="all">All</option><option value="a2">Sec 17.1 (UP->L / DN->S)</option><option value="pdf_regime">Sec 17.1+17.2 (UP->L/DN->S/OTHER)</option><option value="no_up_short">Block UP->SHORT</option></select></label>
      <label>Side <select id="side"><option value="ALL">ALL</option><option value="LONG">LONG (VRZ Low)</option><option value="SHORT" selected>SHORT (VRZ High)</option></select></label>
      <label>Entry Mode <select id="entry_mode"><option value="immediate_open" selected>Immediate 1m Open</option><option value="vrz_band">Near-VRZ Band (%)</option><option value="vrz_offset">VRZ Offset Limit (%)</option></select></label>
      <label>Band Min% <input type="number" id="entry_vrz_min_pct" value="0.1" step="0.05" style="width:55px;" /></label>
      <label>Band Max% <input type="number" id="entry_vrz_max_pct" value="0.2" step="0.05" style="width:55px;" /></label>
      <label>Offset% <input type="number" id="entry_offset_pct" value="0.1" step="0.05" style="width:55px;" /></label>
    </div>
    <div class="row-flex">
      <label>SL Mode <select id="sl_mode"><option value="extreme" selected>Extreme Candle</option><option value="bo">Breakout Candle</option><option value="vrz">VRZ Line</option></select></label>
      <label>SL Buffer% <input type="number" id="sl_pct" value="0.0" step="0.05" style="width:55px;" /></label>
      <label>Target Mode <select id="target_mode"><option value="r_mult" selected>R Multiple</option><option value="fixed_pct">Fixed %</option><option value="swing_prev">Prev Swing (5m)</option></select></label>
      <label>R <input type="number" id="reward_r" value="3.0" step="0.5" style="width:50px;" /></label>
      <label>Fixed% <input type="number" id="fixed_target_pct" value="3.0" step="0.25" style="width:55px;" /></label>
      <label>SwMin% <input type="number" id="swing_min_pct" value="0.7" step="0.1" style="width:55px;" /></label>
      <label>SwMax% <input type="number" id="swing_max_pct" value="4.0" step="0.2" style="width:55px;" /></label>
      <label>Start <input type="time" id="start_time" value="09:15" style="width:84px;" /></label>
      <label>Cutoff <input type="time" id="cutoff_time" value="14:00" style="width:84px;" /></label>
    </div>
    <div class="row-flex" style="margin-bottom:0;">
      <label>MinRisk% <input type="number" id="min_risk_pct" value="0.5" step="0.05" style="width:55px;" /></label>
      <label>MinSpd <input type="number" id="min_speed" value="0.7" step="0.1" style="width:55px;" /></label>
      <label>MaxSpd <input type="number" id="max_speed" value="0" step="0.1" style="width:55px;" /></label>
      <label>MinCtrl <input type="number" id="min_ctrl" value="0" step="0.1" style="width:55px;" /></label>
      <label>MaxConc <input type="number" id="max_concurrent" value="1" min="0" style="width:48px;" /></label>
      <label>Sizing <select id="sizing_mode"><option value="full" selected>Full 4.5x</option><option value="risk1">1% Risk Cap</option></select></label>
      <label><input type="checkbox" id="compound_yearly" checked /> Compound Yearly</label>
      <label>Symbol <input type="text" id="symbol" placeholder="e.g. INFY" style="width:80px;" /></label>
      <button class="tab active" id="runBtn" style="padding:6px 16px;">Apply &amp; Recalculate</button>
    </div>
  </div>

  <div class="summary-box" id="summaryBox">Click <b>Apply &amp; Recalculate</b> to run your chosen parameters across 10 years of 1m bars.</div>
  <div id="progWrap" style="margin:8px 0;display:none;">
    <div style="display:flex;justify-content:space-between;font-size:11px;color:#93c5fd;margin-bottom:3px;">
      <span id="progLabel">0 / 0 signals</span>
      <span id="progPct">0%</span>
    </div>
    <div style="width:100%;height:8px;background:#0d1117;border:1px solid #30363d;border-radius:5px;overflow:hidden;">
      <div id="progFill" style="height:100%;width:0%;background:linear-gradient(90deg,#2563eb,#16a34a);transition:width 0.15s ease;"></div>
    </div>
  </div>
  <div class="kpis" id="kpiGrid"></div>

  <div class="panel">
    <h3 style="margin:0 0 8px;font-size:14px;">Year-by-Year Summary</h3>
    <div class="tbl-wrap"><table><thead><tr><th class="tal">Year</th><th>Taken</th><th>Wins</th><th>WR</th><th>Sum R</th><th>Gross</th><th>Friction</th><th>Net PnL</th></tr></thead><tbody id="yrBody"></tbody></table></div>
  </div>

  <div class="panel">
    <h3 style="margin:0 0 8px;font-size:14px;">Month-by-Month Summary</h3>
    <div class="tbl-wrap"><table><thead><tr><th class="tal">Month</th><th>Taken</th><th>Wins</th><th>WR</th><th>Sum R</th><th>Gross</th><th>Friction</th><th>Net PnL</th></tr></thead><tbody id="moBody"></tbody></table></div>
  </div>

  <div class="panel">
    <div class="row-flex" style="justify-content:space-between;">
      <span id="pageInfo" style="font-size:12px;color:#9ba3b0;"></span>
      <div class="row-flex" style="margin-bottom:0;">
        <label>Show <select id="slotFilter" onchange="renderTrades()"><option value="TAKEN" selected>TAKEN only</option><option value="ALL">ALL</option><option value="SKIPPED">SKIPPED</option></select></label>
        <button class="ypill" onclick="if(page>0){page--;renderTrades();}">&larr; Prev</button>
        <button class="ypill" onclick="page++;renderTrades();">Next &rarr;</button>
      </div>
    </div>
    <div class="tbl-wrap">
      <table>
        <thead><tr><th class="tal">Symbol</th><th class="tal">Slot</th><th class="tal">Date</th><th class="tal">BO</th><th class="tal">Fail</th><th class="tal">In</th><th class="tal">Out</th><th class="tal">Side</th><th class="tal">Tr2</th><th>VRZ</th><th>Entry</th><th>SL</th><th>Risk%</th><th>Target</th><th>ExitPx</th><th>Qty</th><th class="tal">Outcome</th><th>R</th><th>Gross</th><th>Fric</th><th>Net</th><th>Spd</th><th>Ctrl</th></tr></thead>
        <tbody id="tbody"></tbody>
      </table>
    </div>
  </div>

<script>
let lastData = null; let page = 0; const PAGE_SIZE = 100;
function val(id) { return document.getElementById(id).value; }
function setVal(id, v) { document.getElementById(id).value = v; }

function applyPreset(name) {
  if (name === '3m_opt') {
    setVal('variant','all'); setVal('side','SHORT'); setVal('entry_mode','immediate_open');
    setVal('sl_mode','extreme'); setVal('sl_pct','0'); setVal('target_mode','r_mult'); setVal('reward_r','3.0');
    setVal('start_time','09:15'); setVal('cutoff_time','14:00'); setVal('min_risk_pct','0.5'); setVal('min_speed','0.7');
    setVal('max_concurrent','1'); setVal('sizing_mode','full'); document.getElementById('compound_yearly').checked = true;
  } else if (name === 'both_3pct') {
    setVal('variant','all'); setVal('side','ALL'); setVal('entry_mode','immediate_open');
    setVal('sl_mode','extreme'); setVal('sl_pct','0'); setVal('target_mode','fixed_pct'); setVal('fixed_target_pct','3.0');
    setVal('start_time','09:15'); setVal('cutoff_time','15:00'); setVal('min_risk_pct','0.5'); setVal('min_speed','0.7');
    setVal('max_concurrent','1'); setVal('sizing_mode','full'); document.getElementById('compound_yearly').checked = false;
  } else if (name === 'both_3r') {
    setVal('variant','all'); setVal('side','ALL'); setVal('entry_mode','immediate_open');
    setVal('sl_mode','extreme'); setVal('sl_pct','0'); setVal('target_mode','r_mult'); setVal('reward_r','3.0');
    setVal('start_time','09:15'); setVal('cutoff_time','15:00'); setVal('min_risk_pct','0.5'); setVal('min_speed','0.7');
    setVal('max_concurrent','1'); setVal('sizing_mode','full'); document.getElementById('compound_yearly').checked = false;
  } else if (name === '10y_3pct') {
    setVal('variant','all'); setVal('side','ALL'); setVal('entry_mode','vrz_band'); setVal('entry_vrz_min_pct','0.1'); setVal('entry_vrz_max_pct','0.2');
    setVal('sl_mode','extreme'); setVal('sl_pct','0'); setVal('target_mode','fixed_pct'); setVal('fixed_target_pct','3.0');
    setVal('start_time','09:15'); setVal('cutoff_time','15:00'); setVal('min_risk_pct','0.5'); setVal('min_speed','0.7');
    setVal('max_concurrent','1'); setVal('sizing_mode','full'); document.getElementById('compound_yearly').checked = true;
  } else if (name === 'raw_pdf') {
    setVal('variant','all'); setVal('side','ALL'); setVal('entry_mode','immediate_open');
    setVal('sl_mode','extreme'); setVal('sl_pct','0'); setVal('target_mode','r_mult'); setVal('reward_r','3.0');
    setVal('start_time','09:15'); setVal('cutoff_time','15:10'); setVal('min_risk_pct','0'); setVal('min_speed','0');
    setVal('max_concurrent','1'); setVal('sizing_mode','risk1'); document.getElementById('compound_yearly').checked = false;
  } else if (name === 'sec17_1') {
    setVal('variant','a2'); setVal('side','ALL'); setVal('entry_mode','immediate_open');
    setVal('sl_mode','extreme'); setVal('sl_pct','0'); setVal('target_mode','r_mult'); setVal('reward_r','3.0');
    setVal('start_time','09:15'); setVal('cutoff_time','15:00'); setVal('min_risk_pct','0.5'); setVal('min_speed','0.7');
    setVal('max_concurrent','1'); setVal('sizing_mode','full'); document.getElementById('compound_yearly').checked = true;
  }
  runRecalc();
}

async function runRecalc() {
  document.getElementById('statusTxt').textContent = 'Recalculating...';
  const pw = document.getElementById('progWrap'), pl = document.getElementById('progLabel'), pp = document.getElementById('progPct'), pf = document.getElementById('progFill');
  pw.style.display = 'block'; pl.textContent = '0 / ... signals'; pp.textContent = '0%'; pf.style.width = '0%';
  const pollTmr = setInterval(async () => {
    try {
      const pr = await fetch('/progress'); const pg = await pr.json();
      if (pg.total > 0) {
        const pct = Math.min(100, Math.round(pg.done / pg.total * 1000) / 10);
        pl.textContent = `${pg.done.toLocaleString()} / ${pg.total.toLocaleString()} signals`;
        pp.textContent = pct.toFixed(1) + '%'; pf.style.width = pct + '%';
      }
    } catch (e) {}
  }, 150);
  const payload = {
    from_date: val('from_date'), to_date: val('to_date'), variant: val('variant'), side: val('side'),
    entry_mode: val('entry_mode'), entry_vrz_min_pct: val('entry_vrz_min_pct'), entry_vrz_max_pct: val('entry_vrz_max_pct'), entry_offset_pct: val('entry_offset_pct'),
    sl_mode: val('sl_mode'), sl_pct: val('sl_pct'), target_mode: val('target_mode'), reward_r: val('reward_r'), fixed_target_pct: val('fixed_target_pct'),
    swing_min_pct: val('swing_min_pct'), swing_max_pct: val('swing_max_pct'), start_time: val('start_time'), cutoff_time: val('cutoff_time'),
    min_risk_pct: val('min_risk_pct'), min_speed: val('min_speed'), max_speed: val('max_speed'), min_ctrl: val('min_ctrl'),
    max_concurrent: val('max_concurrent'), sizing_mode: val('sizing_mode'), compound_yearly: document.getElementById('compound_yearly').checked,
    symbol: val('symbol'),
  };
  let resp;
  try {
    resp = await fetch('/recalc', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload) });
    lastData = await resp.json(); page = 0;
  } finally {
    clearInterval(pollTmr);
    pl.textContent = `${(lastData?.kpis?.signals || 0).toLocaleString()} signals completed`;
    pp.textContent = '100%'; pf.style.width = '100%';
  }
  document.getElementById('statusTxt').textContent = `Done in ${lastData.elapsed_ms} ms`;
  document.getElementById('summaryBox').innerHTML = `<b>Active Rules:</b> ${payload.from_date}..${payload.to_date} &middot; Regime: <b>${payload.variant}</b> &middot; Side: <b>${payload.side}</b> &middot; Entry: <b>${payload.entry_mode}</b> &middot; SL: <b>${payload.sl_mode} (${payload.sl_pct}%)</b> &middot; Target: <b>${payload.target_mode}</b> &middot; Window: <b>${payload.start_time}–${payload.cutoff_time}</b> &middot; MaxConc: <b>${payload.max_concurrent}</b> &middot; CompoundYearly: <b>${payload.compound_yearly}</b>`;
  const k = lastData.kpis;
  document.getElementById('kpiGrid').innerHTML = `
    <div class="kpi"><div class="lbl">Signals / Taken</div><div class="val">${k.signals} / ${k.taken}</div></div>
    <div class="kpi"><div class="lbl">Wins / WR</div><div class="val">${k.wins} (${k.wr}%)</div></div>
    <div class="kpi"><div class="lbl">Sum R</div><div class="val ${k.sum_r>=0?'pos':'neg'}">${k.sum_r>=0?'+':''}${k.sum_r}R</div></div>
    <div class="kpi"><div class="lbl">Gross</div><div class="val ${k.gross>=0?'pos':'neg'}">&#8377;${k.gross.toLocaleString('en-IN')}</div></div>
    <div class="kpi"><div class="lbl">Friction</div><div class="val">&#8377;${k.fric.toLocaleString('en-IN')}</div></div>
    <div class="kpi"><div class="lbl">Net PnL</div><div class="val ${k.net>=0?'pos':'neg'}">&#8377;${k.net.toLocaleString('en-IN')}</div></div>`;
  const mkRows = arr => arr.map(d => { const wr=d.t?(d.w/d.t*100).toFixed(1):'0.0'; const nc=d.n>=0?'pos':'neg'; return `<tr><td class="tal"><b>${d.k}</b></td><td>${d.t}</td><td>${d.w}</td><td>${wr}%</td><td class="${nc}">${d.r}R</td><td>${d.g.toFixed(2)}</td><td>${d.f.toFixed(2)}</td><td class="${nc}"><b>${d.n.toFixed(2)}</b></td></tr>`; }).join('');
  document.getElementById('yrBody').innerHTML = mkRows(lastData.yearly);
  document.getElementById('moBody').innerHTML = mkRows(lastData.monthly);
  renderTrades();
}

const OUT_MAP = { TP: 'WIN', SL: 'LOSS', EOD: 'EOD_EXIT' };
function toEp(d, hm) { return (!d || !hm || hm === '-') ? '' : Math.floor(new Date(d+'T'+hm+':00+05:30').getTime()/1000); }

function renderTrades() {
  if (!lastData) return;
  const sf = val('slotFilter');
  const rows = sf === 'ALL' ? lastData.trades : lastData.trades.filter(t => t.slot === sf);
  const maxP = Math.max(0, Math.ceil(rows.length / PAGE_SIZE) - 1);
  if (page > maxP) page = maxP;
  document.getElementById('pageInfo').textContent = `Showing ${rows.length?page*PAGE_SIZE+1:0}–${Math.min(rows.length,(page+1)*PAGE_SIZE)} of ${rows.length} (Page ${page+1}/${maxP+1})`;
  document.getElementById('tbody').innerHTML = rows.slice(page*PAGE_SIZE,(page+1)*PAGE_SIZE).map(t => {
    const bc = t.outcome==='TP'?'b-tp':(t.outcome==='SL'?'b-sl':'b-eod');
    const sc = t.slot==='TAKEN'?'b-take':'b-skip';
    const nc = t.net>0?'pos':(t.net<0?'neg':'');
    const chUrl = `/chart?symbol=${encodeURIComponent(t.symbol)}&date=${t.date}&bo=${t.bo_time}&fail=${t.fail_time}&ts=${toEp(t.date,t.fail_time)}&entry=${t.entry}&sl=${t.sl}&tgt=${t.tgt}&dir=${t.side}&in_ts=${toEp(t.date,t.in_time)}&out_ts=${toEp(t.date,t.out_time)}&out=${OUT_MAP[t.outcome]||t.outcome}&vrz=${t.vrz}&hide_res=0`;
    return `<tr><td class="tal"><a style="color:#4ea1ff;font-weight:700;text-decoration:none;" href="${chUrl}" target="_blank">${t.symbol} &rarr;</a></td><td class="tal"><span class="badge ${sc}">${t.slot}${t.skip_reason?'('+t.skip_reason+')':''}</span></td><td class="tal">${t.date}</td><td class="tal">${t.bo_time}</td><td class="tal">${t.fail_time}</td><td class="tal">${t.in_time}</td><td class="tal">${t.out_time}</td><td class="tal">${t.side}</td><td class="tal">${t.tr2}</td><td>${t.vrz}</td><td>${t.entry}</td><td>${t.sl}</td><td>${t.risk_pct}%</td><td>${t.tgt}</td><td>${t.exit_px}</td><td>${t.qty}</td><td class="tal"><span class="badge ${bc}">${t.outcome}</span></td><td class="${nc}">${t.r_val}R</td><td>${t.gross}</td><td>${t.fric}</td><td class="${nc}"><b>${t.net}</b></td><td>${t.rel_mom}x</td><td>${t.ctrl_ratio}x</td></tr>`;
  }).join('');
}

document.getElementById('runBtn').addEventListener('click', runRecalc);
document.getElementById('dlCsvBtn').addEventListener('click', () => {
  if (!lastData) return;
  const hdr = ["symbol","slot","skip_reason","date","bo_time","fail_time","in_time","out_time","side","tr2","vrz","entry","sl","risk_pct","tgt","exit_px","qty","outcome","r_val","gross","fric","net","rel_mom","ctrl_ratio"];
  const lines = [hdr.join(","), ...lastData.trades.map(t => hdr.map(k => t[k]).join(","))];
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([lines.join("\\n")], {type:'text/csv;charset=utf-8;'}));
  a.download = 'pdf_strict_10y_dynamic.csv'; document.body.appendChild(a); a.click(); document.body.removeChild(a);
});
runRecalc();
</script>
</body>
</html>"""


def main() -> None:
    p = argparse.ArgumentParser(description="Dynamic 10Y PDF-Strict Ledger Server")
    p.add_argument("--sig-parquet", default="output/pdf_strict_10y_signals.parquet")
    p.add_argument("--m1-parquet", default="output/pdf_strict_10y_m1_bars.parquet")
    p.add_argument("--port", type=int, default=8765)
    args = p.parse_args()

    engine = MicroCacheEngine(ROOT / args.sig_parquet, ROOT / args.m1_parquet)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *a):
            pass

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/progress":
                body = json.dumps(engine.progress).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if u.path == "/chart":
                qs = parse_qs(u.query)
                sym = qs.get("symbol", [""])[0]
                d_str = qs.get("date", [""])[0]
                bo_t = qs.get("bo", [""])[0]
                fail_t = qs.get("fail", [""])[0]
                side = qs.get("dir", ["SHORT"])[0]
                vrz_px = float(qs.get("vrz", ["0"])[0] or 0)
                tgt_px = float(qs.get("tgt", ["0"])[0] or 0)
                html_out = engine.build_chart_html(sym, d_str, bo_t, fail_t, side, vrz_px, tgt_px)
                body = html_out.encode("utf-8")
            else:
                body = DYNAMIC_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path != "/recalc":
                self.send_response(404); self.end_headers(); return
            length = int(self.headers.get("Content-Length", "0"))
            params = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            res = engine.recalculate(params)
            body = json.dumps(res).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"Dynamic Ledger Server listening on http://127.0.0.1:{args.port}/", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
