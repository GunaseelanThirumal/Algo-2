"""Resolve 5m same-bar ambiguity (AMB) trades using local 1-minute parquet data."""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
import time

import duckdb
import pandas as pd

from data_loader import load_symbol_5m_candles
from execution import TradeOutcome

HF_GLOB = r"C:\Guna\Antigravity\AlgoTrading-OpenAlgo\data\raw_parquet\minute\train-*.parquet"
KITE_DIR = Path(r"C:\Guna\Antigravity\AlgoTrading-OpenAlgo\data\raw_parquet\minute_kite_missing")
DATA_5M_ROOT = Path(r"C:\Guna\Antigravity\Algo-2\Data")


def load_1m_bars_for_amb_days(
    amb_pairs: set[tuple[str, str]],
) -> tuple[dict[tuple[str, str], list[tuple[int, float, float, float, float]]], set[tuple[str, str]]]:
    """Load 1m bars (epoch, open, high, low, close) for each (Symbol, Date) with AMB trades."""
    bars_map: dict[tuple[str, str], list[tuple[int, float, float, float, float]]] = defaultdict(list)
    if not amb_pairs:
        return bars_map, set()

    # 1. Check Kite per-symbol parquets first (covers 2016-2021 & Jan-Dec 2026)
    by_sym: dict[str, set[str]] = defaultdict(set)
    for sym, dt in amb_pairs:
        by_sym[sym].add(dt)

    con = duckdb.connect()
    missing_pairs: set[tuple[str, str]] = set()

    for sym, dates_set in by_sym.items():
        pq = KITE_DIR / f"{sym}.parquet"
        if pq.exists():
            dates_sql = ", ".join(f"'{d}'" for d in sorted(dates_set))
            q = f"""
                SELECT strftime(timestamp, '%Y-%m-%d') AS d_str,
                       CAST(epoch(timestamp) AS BIGINT) AS ep,
                       open, high, low, close
                FROM read_parquet('{pq.as_posix()}')
                WHERE strftime(timestamp, '%Y-%m-%d') IN ({dates_sql})
                ORDER BY timestamp
            """
            for d_str, ep, o, h, l, c in con.execute(q).fetchall():
                bars_map[(sym, d_str)].append((int(ep), float(o), float(h), float(l), float(c)))

        for d_str in dates_set:
            if not bars_map[(sym, d_str)]:
                missing_pairs.add((sym, d_str))

    # 2. For any pairs not found in Kite parquets (e.g. 2022 - Jan 2026), query HF minute shards in one batch
    hf_needed = {p for p in missing_pairs if "2022-01-01" <= p[1] <= "2026-01-21"}
    if hf_needed:
        syms_sql = ", ".join(f"'{s}'" for s in sorted({s for s, _ in hf_needed}))
        dates_sorted = sorted({d for _, d in hf_needed})
        min_d, max_d = dates_sorted[0], dates_sorted[-1]
        dates_sql = ", ".join(f"'{d}'" for d in dates_sorted)
        q = f"""
            SELECT symbol,
                   strftime(timestamp, '%Y-%m-%d') AS d_str,
                   CAST(epoch(timestamp) AS BIGINT) AS ep,
                   open, high, low, close
            FROM read_parquet('{HF_GLOB.replace(chr(92), "/")}')
            WHERE timestamp >= TIMESTAMPTZ '{min_d} 00:00:00+05:30'
              AND timestamp <= TIMESTAMPTZ '{max_d} 23:59:59+05:30'
              AND symbol IN ({syms_sql})
              AND strftime(timestamp, '%Y-%m-%d') IN ({dates_sql})
            ORDER BY symbol, timestamp
        """
        for sym, d_str, ep, o, h, l, c in con.execute(q).fetchall():
            if (sym, d_str) in hf_needed:
                bars_map[(sym, d_str)].append((int(ep), float(o), float(h), float(l), float(c)))

        for p in list(missing_pairs):
            if bars_map[p]:
                missing_pairs.discard(p)

    return bars_map, missing_pairs


def resolve_trade_1m(
    direction: str,
    entry_px: float,
    sl_px: float,
    tgt_px: float,
    rev_epoch: int,
    eod_hhmm: str,
    bars_1m: list[tuple[int, float, float, float, float]],
    entry_mode: str = "level_limit_offset",
) -> tuple[str, int | None, int | None, float | None, str]:
    """Replay trade after rev_epoch on 1m bars up to eod_hhmm.

    Returns (outcome, entry_epoch, exit_epoch, exit_price, note).
    """
    # Filter bars strictly after the 5m reversal candle (rev_epoch + 300s) and before eod_hhmm
    start_ep = rev_epoch + 300
    status = "PENDING"
    entry_ep: int | None = None
    last_bar = None

    for idx_b, (ep, o, h, l, c) in enumerate(bars_1m):
        if ep < start_ep:
            continue
        hhmm = datetime.fromtimestamp(ep).strftime("%H:%M")
        if hhmm >= eod_hhmm:
            break
        last_bar = (ep, o, h, l, c)

        if status == "PENDING":
            if entry_mode == "failure_close":
                # Market fill at t+2 Open: immediately open and evaluate this 1m bar.
                entry_ep = ep
                status = "OPEN"
            else:
                if l <= entry_px <= h:
                    entry_ep = ep
                    hit_sl = (h >= sl_px) if direction == "SHORT" else (l <= sl_px)
                    if hit_sl:
                        # Check if subsequent 1m bars before EOD hit SL before Target (confirming definite LOSS regardless of intrabar order)
                        sl_confirmed = False
                        for ep2, _, h2, l2, _ in bars_1m[idx_b + 1:]:
                            if datetime.fromtimestamp(ep2).strftime("%H:%M") >= eod_hhmm:
                                break
                            if direction == "SHORT":
                                if h2 >= sl_px:
                                    sl_confirmed = True
                                    break
                                if l2 <= tgt_px:
                                    break
                            else:
                                if l2 <= sl_px:
                                    sl_confirmed = True
                                    break
                                if h2 >= tgt_px:
                                    break
                        note = "stop_loss_hit_1m_confirmed" if sl_confirmed else "same_1m_entry_and_sl"
                        return ("LOSS", entry_ep, ep, sl_px, note)
                    status = "OPEN"
                continue

        # status == "OPEN"
        if direction == "SHORT":
            hit_sl = h >= sl_px
            hit_tgt = l <= tgt_px
        else:
            hit_sl = l <= sl_px
            hit_tgt = h >= tgt_px

        if hit_sl and hit_tgt:
            return ("LOSS", entry_ep, ep, sl_px, "same_1m_target_and_sl")
        if hit_sl:
            return ("LOSS", entry_ep, ep, sl_px, "stop_loss_hit_1m")
        if hit_tgt:
            return ("WIN", entry_ep, ep, tgt_px, "target_hit_1m")

    if status == "OPEN" and last_bar is not None:
        return ("EOD_EXIT", entry_ep, last_bar[0], last_bar[4], "squared_off_eod_1m")
    return ("UNFILLED", None, last_bar[0] if last_bar else None, None, "entry_not_filled_eod_1m")


def main() -> None:
    parser = argparse.ArgumentParser(description="Resolve 5m AMB trades using local 1m parquet data.")
    parser.add_argument("--csv", required=True, help="Path to ledger CSV (e.g. output/trade_ledger_2026_Jan_Mar.csv)")
    parser.add_argument("--out-csv", default=None, help="Output CSV path (defaults to overwriting --csv)")
    parser.add_argument("--eod-time", default="15:10")
    args = parser.parse_args()

    t0 = time.perf_counter()
    df = pd.read_csv(args.csv)
    amb_mask = df["Note"].isin(["same_bar_entry_and_sl", "same_bar_target_and_sl", "same_1m_entry_and_sl"])
    amb_df = df[amb_mask]
    print(f"Loaded {len(df)} rows | AMB rows to resolve: {len(amb_df)}", flush=True)

    amb_pairs = set(zip(amb_df["Symbol"].astype(str), amb_df["Date"].astype(str)))
    bars_map, missing = load_1m_bars_for_amb_days(amb_pairs)
    print(f"Loaded 1m bars for {len(amb_pairs) - len(missing)}/{len(amb_pairs)} (Symbol, Date) pairs in {time.perf_counter()-t0:.1f}s (missing={len(missing)})", flush=True)
    if missing:
        miss_syms = sorted({s for s, _ in missing})
        print(f"Missing 1m data symbols ({len(miss_syms)}): {miss_syms[:20]}", flush=True)

    resolved_counts = defaultdict(int)
    for idx in amb_df.index:
        sym = str(df.at[idx, "Symbol"])
        d_str = str(df.at[idx, "Date"])
        bars = bars_map.get((sym, d_str))
        if not bars:
            resolved_counts["missing_1m"] += 1
            continue
        direction = str(df.at[idx, "Direction"])
        entry_px = float(df.at[idx, "Entry_Price"])
        sl_px = float(df.at[idx, "SL_Price"])
        tgt_px = float(df.at[idx, "Target_Price"])
        rev_ep = int(df.at[idx, "Rev_Epoch"])
        entry_mode = str(df.at[idx, "Entry_Mode"]) if "Entry_Mode" in df.columns else "level_limit_offset"

        out, in_ep, out_ep, exit_px, note = resolve_trade_1m(
            direction, entry_px, sl_px, tgt_px, rev_ep, args.eod_time, bars, entry_mode=entry_mode
        )
        resolved_counts[note] += 1

        df.at[idx, "Outcome"] = out
        df.at[idx, "Note"] = note
        df.at[idx, "Entry_Epoch"] = in_ep if in_ep is not None else float("nan")
        df.at[idx, "Exit_Epoch"] = out_ep if out_ep is not None else float("nan")
        df.at[idx, "Entry_Time"] = datetime.fromtimestamp(in_ep).strftime("%H:%M") if in_ep is not None else ""
        df.at[idx, "Exit_Time"] = datetime.fromtimestamp(out_ep).strftime("%H:%M") if out_ep is not None else ""
        if exit_px is not None:
            df.at[idx, "Exit_Price"] = round(exit_px, 2)
            pts = (entry_px - exit_px) if direction == "SHORT" else (exit_px - entry_px)
            df.at[idx, "PnL_Pts"] = round(pts, 2)
            df.at[idx, "PnL_Pct"] = round(pts / entry_px * 100.0, 3)
            if "R_Pts" in df.columns and "R_Multiple" in df.columns:
                r_pts = float(df.at[idx, "R_Pts"])
                df.at[idx, "R_Multiple"] = round(pts / r_pts, 4) if r_pts > 0 else 0.0
        else:
            df.at[idx, "Exit_Price"] = float("nan")
            df.at[idx, "PnL_Pts"] = 0.0
            df.at[idx, "PnL_Pct"] = 0.0
            if "R_Multiple" in df.columns:
                df.at[idx, "R_Multiple"] = 0.0

    print("Resolution breakdown:", dict(resolved_counts), flush=True)
    out_path = Path(args.out_csv) if args.out_csv else Path(args.csv)
    df.to_csv(out_path, index=False)
    print(f"Saved resolved ledger to {out_path.resolve()}", flush=True)


if __name__ == "__main__":
    main()
