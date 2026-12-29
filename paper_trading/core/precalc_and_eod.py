"""EOD Precalculation, Trade Chart Generation (First VRZ Day -> EOD), and Email Notification."""

from __future__ import annotations

import json
import pickle
import smtplib
from datetime import date, datetime, timedelta
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email import encoders
from pathlib import Path
from zoneinfo import ZoneInfo

from htf_sr import Candle, HTFLevel, HTFSRConfig, SRState
from live_engine.config import LiveEngineConfig
from live_engine.engine import CompletedTrade, SymbolOnlineState, format_trend_label
from paper_trading.core.fno_universe import FnOInstrument, fetch_live_fno_universe
from live_engine.indicators import (
    Candle5mAggregator,
    compute_trend,
    create_htf_engine,
    detect_confirmed_swings_2bar,
    min_idx_to_dt,
)
from live_engine.kite_feed import Bar1m
from paper_trading.core.kite_realtime_feed import (
    Kite5mCacheManager,
    KiteRateLimitedClient,
    sync_symbol_30m_and_recent_5m,
)
from paper_trading.core.openalgo_kite_bridge import OpenAlgoKiteBridge
from ttf_reversal.models import ReversalScenario, ReversalSignal, TTFState
from visualizer import build_verification_html

IST = ZoneInfo("Asia/Kolkata")


def run_eod_precalc(
    cfg: LiveEngineConfig,
    target_date: date | None = None,
    instruments: list[FnOInstrument] | None = None,
    bridge: OpenAlgoKiteBridge | None = None,
) -> dict:
    """Refresh daily FnO list, sync 5m Kite bars up to 15:30 IST, and precalculate VRZ + swings + trends."""
    d_val = target_date or datetime.now(IST).date()
    state_dir = Path(cfg.live_state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)

    br = bridge or OpenAlgoKiteBridge(
        openalgo_dir=cfg.openalgo_dir,
        env_path=cfg.openalgo_env_path,
        db_path=cfg.openalgo_db_path,
        username=cfg.kite_username,
    )
    ak, at = br.ensure_active_credentials(cfg.kite_api_key, cfg.kite_access_token, auto_login=cfg.kite_auto_login)
    insts = instruments or fetch_live_fno_universe(
        state_dir=state_dir,
        nfo_url=cfg.fno_instruments_url,
        nse_url=cfg.nse_instruments_url,
        save_date=d_val,
        include_nifty100=(cfg.universe_source == "fno_n100"),
        nifty100_url=cfg.nifty100_csv_url,
    )

    client = KiteRateLimitedClient(ak, at, min_interval_sec=cfg.hist_rate_limit_sec)
    cache_30m = Kite5mCacheManager(client, state_dir / "cache_30m", interval="30minute", chunk_days=190)
    cache_5m = Kite5mCacheManager(client, state_dir / "cache_5m", interval="5minute", chunk_days=95)

    summary_rows: dict[str, dict] = {}
    precalc_states: dict[str, SymbolOnlineState] = {}
    for idx, inst in enumerate(insts, start=1):
        bars_30m, bars_5m = sync_symbol_30m_and_recent_5m(
            inst, cache_30m, cache_5m, d_val,
            warmup_30m_days=cfg.warmup_30m_days, warmup_5m_days=cfg.warmup_5m_days,
        )
        if not bars_30m and not bars_5m:
            continue
        agg = Candle5mAggregator()
        htf_eng = create_htf_engine(cfg.require_2h)
        htf_st: SRState | None = None
        c5_list: list[Candle] = []
        for b30 in bars_30m:
            c30 = Candle(min_idx_to_dt(b30.d_val, b30.m_idx), b30.open, b30.high, b30.low, b30.close, b30.volume)
            htf_st = htf_eng.update(c30)
        last_d: date | None = None
        for b in bars_5m:
            if last_d is not None and b.d_val != last_d:
                c_end = agg.flush()
                if c_end is not None:
                    htf_st = htf_eng.update(c_end)
                    c5_list.append(c_end)
            last_d = b.d_val
            c5 = agg.push_1m(b.d_val, b.m_idx, b.open, b.high, b.low, b.close, b.volume)
            if c5 is not None:
                htf_st = htf_eng.update(c5)
                c5_list.append(c5)
        c_end = agg.flush()
        if c_end is not None:
            htf_st = htf_eng.update(c_end)
            c5_list.append(c_end)

        if htf_st is None or not c5_list:
            continue

        precalc_states[inst.symbol] = SymbolOnlineState(
            symbol=inst.symbol,
            agg_5m=Candle5mAggregator(),
            htf_eng=htf_eng,
            htf_state=htf_st,
            candles_5m=c5_list[-400:],
            prev_c5=c5_list[-1],
        )

        last_px = c5_list[-1].close
        i_last = len(c5_list) - 1
        tr2 = compute_trend(c5_list, i_last, 2, cfg.lookback_bars)
        tr5 = compute_trend(c5_list, i_last, 5, cfg.lookback_bars)
        tr6 = compute_trend(c5_list, i_last, 6, cfg.lookback_bars)
        swings = detect_confirmed_swings_2bar(c5_list, i_last, lookback=cfg.lookback_bars)[-6:]
        hi_levels = [
            {
                "price": round(lv.price, 2),
                "pivot_30m": lv.pivot_time_30m.strftime("%Y-%m-%d %H:%M"),
                "confirmed_at": lv.confirmed_at.strftime("%Y-%m-%d %H:%M"),
                "dist_pct": round((lv.price - last_px) / last_px * 100.0, 2) if last_px > 0 else 0.0,
            }
            for lv in htf_st.highest_levels[:3]
        ]
        lo_levels = [
            {
                "price": round(lv.price, 2),
                "pivot_30m": lv.pivot_time_30m.strftime("%Y-%m-%d %H:%M"),
                "confirmed_at": lv.confirmed_at.strftime("%Y-%m-%d %H:%M"),
                "dist_pct": round((last_px - lv.price) / last_px * 100.0, 2) if last_px > 0 else 0.0,
            }
            for lv in htf_st.lowest_levels[:3]
        ]
        summary_rows[inst.symbol] = {
            "last_close": round(last_px, 2),
            "trend_2bar": format_trend_label(tr2),
            "trend_codes": {"tr2": tr2, "tr5": tr5, "tr6": tr6},
            "vrz_high": hi_levels,
            "vrz_low": lo_levels,
            "recent_swings": [
                {"kind": typ, "time": c5_list[p].timestamp.strftime("%Y-%m-%d %H:%M"), "price": round(px, 2)}
                for typ, p, px in swings
            ],
        }
        if idx % 25 == 0 or idx == len(insts):
            print(f"  [EOD Precalc] {idx}/{len(insts)} FnO stocks computed", flush=True)

    payload = {
        "as_of_date": d_val.isoformat(),
        "generated_at_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "universe_count": len(insts),
        "computed_count": len(summary_rows),
        "symbols": summary_rows,
    }
    txt = json.dumps(payload, indent=2)
    (state_dir / f"precalc_levels_{d_val.isoformat()}.json").write_text(txt, encoding="utf-8")
    (state_dir / "precalc_levels_latest.json").write_text(txt, encoding="utf-8")
    with open(state_dir / "precalc_states_latest.pkl", "wb") as pfh:
        pickle.dump({"as_of_date": d_val.isoformat(), "states": precalc_states}, pfh, protocol=pickle.HIGHEST_PROTOCOL)
    print(f"  [EOD Precalc] Saved precalculated VRZ/swings/trends + fast boot snapshot for {len(summary_rows)} stocks.", flush=True)
    return payload


def build_eod_trade_chart(
    trade: CompletedTrade,
    history_5m_states: list[tuple[Candle, SRState]],
    trade_day_1m: list[Bar1m],
    out_dir: str | Path,
    cfg: LiveEngineConfig,
) -> Path | None:
    """Prepare HTML chart starting from the earliest active VRZ pivot day through end of trading day,
    showing all VRZ lines, 5m swing points, trade entry/SL/target/exit markers, and trend note."""
    if not history_5m_states:
        return None
    td = date.fromisoformat(trade.date)
    day_pairs = [(c, st) for c, st in history_5m_states if c.timestamp.date() == td]
    if not day_pairs:
        return None

    # Find the earliest VRZ line origin date across active VRZ levels on trade day
    st_ref = day_pairs[-1][1]
    all_lvs: list[HTFLevel] = [*st_ref.highest_levels[:3], *st_ref.lowest_levels[:3]]
    for c, st in day_pairs:
        if c.timestamp.strftime("%H:%M") == trade.fail_time:
            all_lvs.extend(st.highest_levels[:3])
            all_lvs.extend(st.lowest_levels[:3])
            break
    earliest_vrz_day = min((lv.pivot_time_30m.date() for lv in all_lvs), default=td)
    # Include at least 1 prior trading day if VRZ formed intraday
    prior_days = sorted({c.timestamp.date() for c, _ in history_5m_states if c.timestamp.date() < td})
    if earliest_vrz_day >= td and prior_days:
        earliest_vrz_day = prior_days[-1]

    sliced = [(c, st) for c, st in history_5m_states if earliest_vrz_day <= c.timestamp.date() <= td]
    if not sliced:
        sliced = history_5m_states[-200:]
    plot_c = [c for c, _ in sliced]
    plot_s = [st for _, st in sliced]

    b1_candle = b2_candle = None
    b2_idx = None
    b2_lv = None
    for idx, (c5, st) in enumerate(sliced):
        if c5.timestamp.date() != td:
            continue
        hm = c5.timestamp.strftime("%H:%M")
        if hm == trade.bo_time:
            b1_candle = c5
        elif hm == trade.fail_time:
            b2_candle = c5
            b2_idx = idx
            pool = st.highest_levels if trade.side == "SHORT" else st.lowest_levels
            if pool:
                b2_lv = min(pool, key=lambda lv: abs(lv.price - trade.vrz))

    plot_t: list[TTFState] = []
    for idx, c5 in enumerate(plot_c):
        sigs = ()
        if idx == b2_idx and b1_candle is not None and b2_candle is not None and b2_lv is not None:
            sigs = (
                ReversalSignal(
                    level=b2_lv,
                    scenario=ReversalScenario.BOF_STRICT,
                    touch_time=b1_candle.timestamp,
                    reversal_time=b2_candle.timestamp,
                    reversed_candle_high=b2_candle.high,
                    reversed_candle_low=b2_candle.low,
                    target_price=trade.tgt,
                    target_pivot_time=None,
                    target_confirmed_at=None,
                    breakout_candle_high=b1_candle.high,
                    breakout_candle_low=b1_candle.low,
                    breakout_candle_close=b1_candle.close,
                    reversed_candle_close=b2_candle.close,
                ),
            )
        plot_t.append(TTFState(as_of=c5.timestamp + timedelta(minutes=5), new_signals=sigs))

    plot_1m = [
        Candle(
            timestamp=min_idx_to_dt(b.d_val, b.m_idx),
            open=b.open,
            high=b.high,
            low=b.low,
            close=b.close,
            volume=b.volume,
        )
        for b in sorted(trade_day_1m, key=lambda x: x.m_idx)
    ]

    swings_raw = detect_confirmed_swings_2bar(plot_c, len(plot_c) - 1, lookback=len(plot_c))
    swing_points = [
        {"t": int(plot_c[p_idx].timestamp.timestamp()), "kind": typ, "price": round(px, 2)}
        for typ, p_idx, px in swings_raw
    ]

    trend_lbl = trade.trend_label or format_trend_label(trade.tr2)
    trend_note = (
        f"Trend: {trend_lbl} (2b:{trade.tr2 or '-'} 5b:{trade.tr5 or '-'} 6b:{trade.tr6 or '-'})"
        f" | VRZ Start: {earliest_vrz_day.isoformat()}"
        f" | Max/Min: {trade.max_fav_pct:+.2f}% / {trade.min_adv_pct:+.2f}%"
    )
    htf_cfg = HTFSRConfig.v3_bof_preset(regime_method="none", require_2h_confirmation=cfg.require_2h)

    safe_in = trade.in_time.replace(":", "")
    chart_path = Path(out_dir) / trade.date / f"{trade.symbol}_{safe_in}.html"
    chart_path.parent.mkdir(parents=True, exist_ok=True)

    def _hhmm_ts(hhmm_val: str) -> int | None:
        if not hhmm_val or hhmm_val == "-":
            return None
        hh, mm = map(int, hhmm_val.split(":"))
        return int(datetime(td.year, td.month, td.day, hh, mm, tzinfo=IST).timestamp())

    out_map = {"TP": "WIN", "TP_FIX": "WIN", "SL": "LOSS", "EOD": "EOD_EXIT"}
    trade_overlay = {
        "ts": int(b2_candle.timestamp.timestamp()) if b2_candle else _hhmm_ts(trade.fail_time),
        "entry": trade.entry,
        "sl": trade.sl,
        "tgt": trade.tgt,
        "dir": trade.side,
        "inTs": _hhmm_ts(trade.in_time),
        "outTs": _hhmm_ts(trade.out_time),
        "out": out_map.get(trade.outcome, trade.outcome),
    }

    build_verification_html(
        f"{trade.symbol} ({trade.date} · {trend_lbl})",
        plot_c,
        plot_s,
        htf_cfg,
        chart_path,
        ttf_states=plot_t,
        candles_1m=plot_1m,
        swing_points=swing_points,
        trend_note=trend_note,
        trade_overlay=trade_overlay,
    )
    return chart_path


def apply_real_kite_order_charges(
    cfg: LiveEngineConfig,
    trades: list[CompletedTrade],
    bridge: OpenAlgoKiteBridge | None = None,
) -> dict:
    """Query official Zerodha Kite Charges API (`POST /charges/orders`) for every taken trade
    and replace engine friction/net values with real Kite cost-cut details."""
    taken = [t for t in trades if t.slot_status == "TAKEN" and t.qty > 0]
    totals = {
        "source": "Zerodha Kite Charges API (/charges/orders)",
        "brokerage": 0.0,
        "stt": 0.0,
        "exchange_charges": 0.0,
        "sebi_charges": 0.0,
        "stamp_duty": 0.0,
        "gst": 0.0,
        "total_friction": 0.0,
        "by_trade_idx": {},
    }
    if not taken:
        return totals

    order_payload: list[dict] = []
    idx_map: dict[str, int] = {}
    for i, t in enumerate(taken):
        is_long = t.side == "LONG"
        buy_px = t.entry if is_long else t.exit_px
        sell_px = t.exit_px if is_long else t.entry
        b_id = f"T{i}_BUY"
        s_id = f"T{i}_SELL"
        idx_map[b_id] = i
        idx_map[s_id] = i
        order_payload.append({
            "order_id": b_id, "exchange": "NSE", "tradingsymbol": t.symbol,
            "transaction_type": "BUY", "variety": "regular", "product": "MIS",
            "order_type": "MARKET", "quantity": t.qty, "average_price": round(buy_px, 2),
        })
        order_payload.append({
            "order_id": s_id, "exchange": "NSE", "tradingsymbol": t.symbol,
            "transaction_type": "SELL", "variety": "regular", "product": "MIS",
            "order_type": "MARKET", "quantity": t.qty, "average_price": round(sell_px, 2),
        })

    try:
        br = bridge or OpenAlgoKiteBridge(
            openalgo_dir=cfg.openalgo_dir,
            env_path=cfg.openalgo_env_path,
            db_path=cfg.openalgo_db_path,
            username=cfg.kite_username,
        )
        ak, at = br.ensure_active_credentials(cfg.kite_api_key, cfg.kite_access_token, auto_login=cfg.kite_auto_login)
        cli = KiteRateLimitedClient(ak, at, min_interval_sec=cfg.hist_rate_limit_sec)
        rows = cli.fetch_order_charges(order_payload)
        per_trade: dict[int, dict[str, float]] = {
            i: {"brokerage": 0.0, "stt": 0.0, "exchange_charges": 0.0, "sebi_charges": 0.0, "stamp_duty": 0.0, "gst": 0.0, "total": 0.0}
            for i in range(len(taken))
        }
        # Kite /charges/orders preserves request order and/or returns order_id
        for pos_idx, row in enumerate(rows):
            oid = str(row.get("order_id") or "")
            t_idx = idx_map.get(oid, pos_idx // 2)
            ch = row.get("charges", {})
            b = per_trade[t_idx]
            b["brokerage"] += float(ch.get("brokerage", 0.0))
            b["stt"] += float(ch.get("transaction_tax", 0.0))
            b["exchange_charges"] += float(ch.get("exchange_turnover_charge", 0.0))
            b["sebi_charges"] += float(ch.get("sebi_turnover_charge", 0.0))
            b["stamp_duty"] += float(ch.get("stamp_duty", 0.0))
            b["gst"] += float(ch.get("gst", {}).get("total", 0.0))
            b["total"] += float(ch.get("total", 0.0))

        for i, t in enumerate(taken):
            b = per_trade[i]
            real_fric = round(b["total"], 2)
            t.fric = real_fric
            t.net = round(t.gross - real_fric, 2)
            totals["by_trade_idx"][i] = {k: round(v, 2) for k, v in b.items()}
            for k in ("brokerage", "stt", "exchange_charges", "sebi_charges", "stamp_duty", "gst"):
                totals[k] = round(totals[k] + b[k], 2)
            totals["total_friction"] = round(totals["total_friction"] + real_fric, 2)
        print(f"  [KiteCharges] Verified real /charges/orders friction: Rs.{totals['total_friction']:.2f}", flush=True)
    except Exception as exc:
        totals["source"] = f"Local Formula Fallback (Kite API err: {exc})"
        totals["total_friction"] = round(sum(t.fric for t in taken), 2)
        print(f"  [KiteCharges] Fallback used ({exc}); friction=Rs.{totals['total_friction']:.2f}", flush=True)
    return totals


def annotate_band_watches(
    band_watches: list[dict],
    trades: list[CompletedTrade],
    day_1m_bars: dict[tuple[str, date], list[Bar1m]],
    cfg: LiveEngineConfig,
) -> list[dict]:
    """Attach a plain-language Status / Skip Reason to every qualifying 5m BOF Band Watch."""
    by_key = {(t.date, t.symbol, t.bo_time): t for t in trades}
    cut_h, cut_m = map(int, cfg.cutoff_time.split(":"))
    cut_min = (cut_h - 9) * 60 + (cut_m - 15)

    for w in band_watches:
        if w.get("reason"):
            continue
        d_str = w["date"]
        sym = w["symbol"]
        t_match = by_key.get((d_str, sym, w.get("bo_time", "")))
        if t_match is not None:
            if t_match.slot_status == "TAKEN":
                w["status"] = "TAKEN"
                w["reason"] = f"Entered @ {t_match.in_time} ({t_match.entry:.2f}) -> {t_match.outcome} ({t_match.r_val:+.2f}R)"
            else:
                w["status"] = "SKIPPED"
                w["reason"] = f"Skipped: Max Concurrent ({cfg.max_concurrent}) already in trade at {t_match.in_time}"
            continue

        td = date.fromisoformat(d_str)
        bars = sorted(
            (b for b in day_1m_bars.get((sym, td), []) if w.get("fail_close_min", 0) <= b.m_idx < cut_min),
            key=lambda x: x.m_idx,
        )
        is_long = w["side"] == "LONG"
        lo, hi, sl = float(w["near_lo"]), float(w["near_hi"]), float(w["sl"])
        reason = f"Expired at {cfg.cutoff_time} cutoff (price never reached band [{lo:.2f}..{hi:.2f}])"
        status = "EXPIRED"
        for b in bars:
            if (is_long and b.low <= sl) or (not is_long and b.high >= sl):
                status = "CANCELLED_SL"
                px_hit = b.low if is_long else b.high
                reason = f"Cancelled: SL ({sl:.2f}) hit at {b.hhmm} (px={px_hit:.2f}) before entering band"
                break
            fill_px = None
            if lo <= b.open <= hi:
                fill_px = round(b.open, 2)
            elif max(b.low, lo) <= min(b.high, hi):
                fill_px = hi if b.open > hi else lo
            if fill_px is not None:
                risk_ps = (fill_px - sl) if is_long else (sl - fill_px)
                risk_pct = (risk_ps / fill_px * 100.0) if fill_px > 0 else 0.0
                if risk_ps <= 0:
                    status = "SKIPPED_RISK"
                    reason = f"Skipped: Invalid risk <= 0 at {b.hhmm} (fill={fill_px:.2f}, SL={sl:.2f})"
                elif cfg.min_risk_pct > 0 and risk_pct < cfg.min_risk_pct:
                    status = "SKIPPED_RISK"
                    reason = f"Skipped: Risk {risk_pct:.2f}% < Min Risk {cfg.min_risk_pct:.2f}% at {b.hhmm} (fill={fill_px:.2f}, SL={sl:.2f})"
                else:
                    status = "SKIPPED_OTHER"
                    reason = f"Skipped at {b.hhmm} (target unavailable or max concurrent reached)"
                break
        if status == "EXPIRED" and bars:
            ext_px = min(b.low for b in bars) if is_long else max(b.high for b in bars)
            lbl = "min low" if is_long else "max high"
            reason = f"Expired at {cfg.cutoff_time}: price never entered band [{lo:.2f}..{hi:.2f}] ({lbl} {ext_px:.2f})"
        w["status"] = status
        w["reason"] = reason
    return band_watches


def send_live_paper_eod_email(
    cfg: LiveEngineConfig,
    trades: list[CompletedTrade],
    chart_paths: list[Path],
    target_date: date,
    universe_count: int = 0,
    equity_after: float | None = None,
    bridge: OpenAlgoKiteBridge | None = None,
    dry_run: bool = False,
    charges_summary: dict | None = None,
    band_watches: list[dict] | None = None,
) -> bool:
    """Send EOD Paper Trading notification + attached HTML charts to configured recipients."""
    state_dir = Path(cfg.live_state_dir)
    reports_dir = state_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    taken = [t for t in trades if t.slot_status == "TAKEN"]
    total_gross = round(sum(t.gross for t in taken), 2)
    total_fric = round(sum(t.fric for t in taken), 2)
    total_net = round(sum(t.net for t in taken), 2)
    wins = sum(1 for t in taken if t.net > 0)
    d_str = target_date.isoformat()

    subject = (
        f"[BOF 30m Paper · Kite] {d_str} | Trades: {len(taken)} | "
        f"Net PnL: {'+' if total_net >= 0 else ''}Rs.{total_net:,.2f}"
    )

    rows_html = []
    txt_lines = [
        f"BOF 30m VRZ Kite Paper Trading EOD Report — {d_str}",
        f"Strategy: PDF-Strict SHORT | 0.1%-0.2% VRZ Band | Extreme SL | 3R Target | Cutoff 14:00 | EOD {cfg.eod_time}",
        f"FnO Universe: {universe_count} stocks | Taken: {len(taken)} | Wins: {wins} | Net PnL: Rs.{total_net:,.2f}",
        "",
    ]
    for t in taken:
        trend_lbl = t.trend_label or format_trend_label(t.tr2)
        net_col = "#16a34a" if t.net >= 0 else "#dc2626"
        rows_html.append(
            f"<tr>"
            f"<td><b>{t.symbol}</b></td>"
            f"<td>{t.side}</td>"
            f"<td>{trend_lbl}</td>"
            f"<td>{t.in_time}</td>"
            f"<td>{t.out_time}</td>"
            f"<td>{t.entry:.2f}</td>"
            f"<td>{t.sl:.2f}</td>"
            f"<td>{t.tgt:.2f}</td>"
            f"<td>{t.exit_px:.2f}</td>"
            f"<td><b>{t.max_fav_pct:+.2f}%</b> / {t.min_adv_pct:+.2f}%<br><small style='color:#6b7280;'>Px Low/High: {t.min_low_pct:+.2f}%..{t.max_high_pct:+.2f}%</small></td>"
            f"<td>{t.qty}</td>"
            f"<td>{t.outcome} ({t.r_val:+.2f}R)</td>"
            f"<td style='color:{net_col};font-weight:700;'>Rs.{t.net:,.2f}</td>"
            f"</tr>"
        )
        txt_lines.append(
            f"- {t.symbol} [{t.side} | Trend: {trend_lbl}] | Entry {t.entry:.2f} @ {t.in_time} | "
            f"Exit {t.exit_px:.2f} @ {t.out_time} | SL {t.sl:.2f} | Target {t.tgt:.2f} | "
            f"Max Fav/Min Adv: {t.max_fav_pct:+.2f}% / {t.min_adv_pct:+.2f}% | "
            f"Outcome {t.outcome} ({t.r_val:+.2f}R) | Net Rs.{t.net:,.2f}"
        )

    if not taken:
        rows_html.append("<tr><td colspan='13' style='text-align:center;padding:16px;color:#6b7280;'>No qualifying SHORT BOF (0.1%-0.2% VRZ band) trades triggered today.</td></tr>")
        txt_lines.append("No qualifying trades triggered today.")

    watch_section_html = ""
    if band_watches:
        w_rows = "".join(
            f"<tr><td><b>{w['symbol']}</b></td><td>{w.get('time','-')}</td><td>{w['side']}</td><td>{w.get('trend','-')}</td>"
            f"<td>{w['vrz']:.2f}</td><td>{w['near_lo']:.2f}..{w['near_hi']:.2f}</td><td>{w['sl']:.2f}</td>"
            f"<td><b>{w.get('status','-')}</b></td><td>{w.get('reason','-')}</td></tr>"
            for w in band_watches
        )
        watch_section_html = (
            f"<h3 style='margin:16px 0 6px;font-size:14px;'>Qualifying 5m Breakouts (Band Watches) &amp; Skip Reasons ({len(band_watches)})</h3>"
            f"<table style='width:100%;border-collapse:collapse;font-size:12px;'>"
            f"<thead><tr style='background:#1f2937;color:#ffffff;text-align:left;'>"
            f"<th style='padding:6px;'>Stock</th><th>Time</th><th>Side</th><th>Trend</th><th>VRZ</th><th>Band</th><th>SL</th><th>Status</th><th>Reason</th>"
            f"</tr></thead><tbody>{w_rows}</tbody></table>"
        )
        txt_lines.append("")
        txt_lines.append(f"Qualifying 5m Breakouts ({len(band_watches)}):")
        for w in band_watches:
            txt_lines.append(f"- {w['symbol']} ({w.get('time','-')}, {w['side']}): {w.get('status','-')} — {w.get('reason','-')}")

    eq_line = f"<p><b>Active Compounding Equity:</b> Rs.{equity_after:,.2f}</p>" if equity_after is not None else ""
    ch_line = ""
    if charges_summary:
        ch_line = (
            f"<p style='font-size:12px;color:#374151;background:#f3f4f6;padding:8px 10px;border-radius:6px;'>"
            f"<b>Cost Breakdown ({charges_summary.get('source', 'Kite API')}):</b> "
            f"Brokerage Rs.{charges_summary.get('brokerage', 0):.2f} &middot; "
            f"STT Rs.{charges_summary.get('stt', 0):.2f} &middot; "
            f"Exchange Rs.{charges_summary.get('exchange_charges', 0):.2f} &middot; "
            f"SEBI Rs.{charges_summary.get('sebi_charges', 0):.2f} &middot; "
            f"Stamp Rs.{charges_summary.get('stamp_duty', 0):.2f} &middot; "
            f"GST Rs.{charges_summary.get('gst', 0):.2f} &middot; "
            f"<b>Total Rs.{charges_summary.get('total_friction', total_fric):.2f}</b></p>"
        )
    html_body = f"""<!doctype html>
<html><body style="font-family:Segoe UI,Arial,sans-serif;color:#111827;background:#f9fafb;padding:16px;">
<div style="max-width:1100px;margin:0 auto;background:#ffffff;border:1px solid #e5e7eb;border-radius:8px;padding:18px;">
  <h2 style="margin:0 0 6px;">BOF 30m VRZ Kite Paper Trading — EOD Report ({d_str})</h2>
  <p style="color:#4b5563;font-size:13px;margin:0 0 12px;">
    Preset: <b>3M Opt (SHORT, 3R, 14:00 Cutoff, Extreme SL)</b> + <b>Near-VRZ Band (0.1%–0.2%)</b> · Feed: <b>Zerodha Kite Live (Zero Yahoo)</b> · Universe: <b>{universe_count} FnO Stocks</b>
  </p>
  <p style="font-size:13px;">
    <b>Taken:</b> {len(taken)} &nbsp;|&nbsp; <b>Wins:</b> {wins} &nbsp;|&nbsp;
    <b>Gross:</b> Rs.{total_gross:,.2f} &nbsp;|&nbsp; <b>Friction:</b> Rs.{total_fric:,.2f} &nbsp;|&nbsp;
    <b>Net PnL:</b> <span style="color:{'#16a34a' if total_net >= 0 else '#dc2626'};font-weight:700;">Rs.{total_net:,.2f}</span>
  </p>
  {eq_line}
  {ch_line}
  <table style="width:100%;border-collapse:collapse;font-size:12px;margin-top:10px;">
    <thead>
      <tr style="background:#111827;color:#ffffff;text-align:left;">
        <th style="padding:7px;">Stock</th><th>Side</th><th>Trend</th><th>Entry Time</th><th>Exit Time</th>
        <th>Entry</th><th>SL</th><th>Target</th><th>Exit</th>
        <th>Max / Min % Before Close</th><th>Qty</th><th>Outcome</th><th>Net PnL</th>
      </tr>
    </thead>
    <tbody>
      {"".join(rows_html)}
    </tbody>
  </table>
  {watch_section_html}
  <p style="font-size:12px;color:#4b5563;margin-top:12px;">
    Attached HTML Charts ({len(chart_paths)}): start from each stock's first active VRZ pivot day through 15:30 IST close with VRZ lines, 5m swing points (SH/SL), trend classification, and entry/SL/target markers.
  </p>
</div>
</body></html>"""

    text_body = "\n".join(txt_lines)
    (reports_dir / f"eod_report_{d_str}.html").write_text(html_body, encoding="utf-8")
    (reports_dir / f"eod_report_{d_str}.txt").write_text(text_body, encoding="utf-8")

    recipients = list(cfg.email_recipients) if cfg.email_recipients else ["guna7thirumal@gmail.com", "srikarthikeyan92@gmail.com"]
    if dry_run or not cfg.send_eod_email:
        print(f"  [EOD Email] Saved offline reports to {reports_dir} (dry_run={dry_run}).", flush=True)
        return True

    br = bridge or OpenAlgoKiteBridge(
        openalgo_dir=cfg.openalgo_dir,
        env_path=cfg.openalgo_env_path,
        db_path=cfg.openalgo_db_path,
        username=cfg.kite_username,
    )
    smtp_cfg = br.load_smtp_settings()
    if not smtp_cfg.user or not smtp_cfg.password:
        print("  [EOD Email] SMTP credentials missing; offline report saved.", flush=True)
        return False

    msg = MIMEMultipart("mixed")
    msg["From"] = smtp_cfg.sender
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject
    msg["Date"] = datetime.now(IST).strftime("%a, %d %b %Y %H:%M:%S +0530")

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(text_body, "plain", "utf-8"))
    alt.attach(MIMEText(html_body, "html", "utf-8"))
    msg.attach(alt)

    for cp in chart_paths:
        if cp.exists():
            part = MIMEBase("text", "html")
            part.set_payload(cp.read_bytes())
            encoders.encode_base64(part)
            part.add_header("Content-Disposition", f'attachment; filename="{cp.name}"')
            msg.attach(part)

    try:
        server = smtplib.SMTP(smtp_cfg.host, smtp_cfg.port, timeout=20)
        server.ehlo()
        server.starttls()
        server.ehlo()
        server.login(smtp_cfg.user, smtp_cfg.password)
        server.sendmail(smtp_cfg.user, recipients, msg.as_string())
        server.quit()
        print(f"  [EOD Email] Sent report + {len(chart_paths)} chart(s) to {', '.join(recipients)}.", flush=True)
        return True
    except Exception as exc:
        print(f"  [EOD Email] SMTP failed ({exc}); offline report archived at {reports_dir}.", flush=True)
        return False


def send_engine_live_email(
    cfg: LiveEngineConfig,
    universe_count: int,
    equity: float,
    bridge: OpenAlgoKiteBridge | None = None,
    dry_run: bool = False,
) -> bool:
    """Send immediate startup notification confirming the Kite paper engine is live before market open."""
    now_ist = datetime.now(IST)
    subject = f"[BOF 30m Paper · LIVE] Engine Ready ({now_ist.strftime('%Y-%m-%d %H:%M IST')}) | {universe_count} Stocks"
    html_body = (
        f"<html><body style='font-family:Segoe UI,Arial,sans-serif;padding:16px;'>"
        f"<h3>BOF 30m VRZ Kite Paper Engine is LIVE</h3>"
        f"<p><b>Time:</b> {now_ist.strftime('%Y-%m-%d %H:%M:%S IST')}</p>"
        f"<p><b>Universe:</b> {universe_count} stocks ({cfg.universe_source})</p>"
        f"<p><b>Strategy:</b> SHORT | 3R | 0.1%-0.2% VRZ Band (Sub-Second Tick Execution={cfg.tick_band_execution}) | Cutoff {cfg.cutoff_time} | EOD {cfg.eod_time}</p>"
        f"<p><b>Active Equity:</b> Rs.{equity:,.2f} (4.5x leverage, Max Conc={cfg.max_concurrent})</p>"
        f"</body></html>"
    )
    text_body = (
        f"BOF 30m VRZ Kite Paper Engine is LIVE at {now_ist.strftime('%Y-%m-%d %H:%M:%S IST')}\n"
        f"Universe: {universe_count} stocks ({cfg.universe_source})\n"
        f"Active Equity: Rs.{equity:,.2f}\n"
    )
    if dry_run or not cfg.send_live_startup_email:
        print(f"  [Startup Email] Skipped/Dry-run ({universe_count} stocks).", flush=True)
        return True
    br = bridge or OpenAlgoKiteBridge(
        openalgo_dir=cfg.openalgo_dir,
        env_path=cfg.openalgo_env_path,
        db_path=cfg.openalgo_db_path,
        username=cfg.kite_username,
    )
    smtp_cfg = br.load_smtp_settings()
    if not smtp_cfg.user or not smtp_cfg.password:
        print("  [Startup Email] SMTP credentials missing.", flush=True)
        return False
    recipients = list(cfg.email_recipients) if cfg.email_recipients else ["guna7thirumal@gmail.com", "srikarthikeyan92@gmail.com"]
    msg = MIMEMultipart("alternative")
    msg["From"] = smtp_cfg.sender
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject
    msg["Date"] = now_ist.strftime("%a, %d %b %Y %H:%M:%S +0530")
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    try:
        server = smtplib.SMTP(smtp_cfg.host, smtp_cfg.port, timeout=20)
        server.ehlo()
        server.starttls()
        server.ehlo()
        server.login(smtp_cfg.user, smtp_cfg.password)
        server.sendmail(smtp_cfg.user, recipients, msg.as_string())
        server.quit()
        print(f"  [Startup Email] Sent LIVE alert to {', '.join(recipients)}.", flush=True)
        return True
    except Exception as exc:
        print(f"  [Startup Email] SMTP failed ({exc}).", flush=True)
        return False
