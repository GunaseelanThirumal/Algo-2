"""Reusable Daily Strategy Simulator & Live Paper EC2 Consistency Verifier.

Reuses the verified `BOFLiveTradingEngine` (`live_engine/engine.py`) and `LiveEngineConfig`
(`live_engine/config.py`) so local backtest simulation and live EC2 paper trading share the
exact same signal detection, swing/momentum filters, near-VRZ band execution, sizing, and
zero-lookahead invariants.

Features:
- Accepts either a single `--date YYYY-MM-DD` or a date range `--start-date` .. `--end-date`.
- Resolves the strategy universe (NSE FnO + Nifty 100) and automatically downloads missing 1m
  bars (plus non-pruning 30m/5m warmup bars) from Zerodha Kite Historical API when not already
  cached locally.
- Supports all strategy/filter/execution/sizing overrides as explicit CLI flags.
- Reuses `BOFLiveTradingEngine` (and optional `allocate_portfolio_slots` backtest cross-check)
  and compares local simulated trades side-by-side against live Paper EC2 results from S3.
"""

from __future__ import annotations

import argparse
import copy as copy_mod
import csv
import gc
import io
import json
import sys
import time as time_mod
from copy import copy
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterator
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from htf_sr import Candle, SRState
from live_engine.config import LiveEngineConfig
from live_engine.engine import (
    BOFLiveTradingEngine,
    CompletedTrade,
    SymbolOnlineState,
    allocate_portfolio_slots,
    format_trend_label,
)
from live_engine.indicators import (
    Candle5mAggregator,
    create_htf_engine,
    min_idx_to_dt,
    min_idx_to_hhmm,
)
from live_engine.kite_feed import Bar1m, MarketDataFeed
from paper_trading.core.fno_universe import (
    FnOInstrument,
    fetch_live_fno_universe,
    load_cached_fno_universe,
)
from paper_trading.core.kite_realtime_feed import KiteRateLimitedClient
from paper_trading.core.openalgo_kite_bridge import OpenAlgoKiteBridge
from paper_trading.core.precalc_and_eod import (
    annotate_band_watches,
    apply_real_kite_order_charges,
    build_eod_trade_chart,
)

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_PRESET = "paper_trading/presets/pdf_strict_3m_opt_vrz_band_paper.json"


class SafeKiteIntervalCache:
    """Non-pruning incremental parquet cache for `30minute` / `5minute` Kite bars.

    Unlike `Kite5mCacheManager`, never drops older historical dates on write, making
    repeated single-date or out-of-order range simulations 100% idempotent and zero-lookahead.
    """

    def __init__(
        self,
        client: KiteRateLimitedClient | None,
        cache_dir: str | Path,
        interval: str,
        chunk_days: int = 95,
        seed_dirs: list[Path] | None = None,
    ) -> None:
        self.client = client
        self.cache_dir = Path(cache_dir)
        self.interval = interval
        self.chunk_days = chunk_days
        self.seed_dirs = [Path(d) for d in (seed_dirs or []) if Path(d).exists()]
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._meta_path = self.cache_dir / "_checked_spans.json"
        self._checked: dict[str, list[str]] = {}
        if self._meta_path.exists():
            try:
                self._checked = json.loads(self._meta_path.read_text(encoding="utf-8"))
            except Exception:
                self._checked = {}
        self._meta_dirty = False

    def save_meta(self) -> None:
        if self._meta_dirty:
            self._meta_path.write_text(json.dumps(self._checked), encoding="utf-8")
            self._meta_dirty = False

    def _sym_path(self, sym: str) -> Path:
        safe = sym.replace("&", "_AND_")
        return self.cache_dir / f"{safe}.parquet"

    def _read_existing(self, sym: str) -> pd.DataFrame:
        p = self._sym_path(sym)
        if p.exists():
            return pd.read_parquet(p)
        safe = sym.replace("&", "_AND_")
        for sd in self.seed_dirs:
            sp = sd / f"{safe}.parquet"
            if sp.exists():
                return pd.read_parquet(sp)
        return pd.DataFrame()

    def _fetch_span(self, inst: FnOInstrument, start_d: date, end_d: date) -> list[dict]:
        if self.client is None or start_d > end_d:
            return []
        rows: list[dict] = []
        cur = start_d
        while cur <= end_d:
            chunk_end = min(end_d, cur + timedelta(days=self.chunk_days))
            dt_from = datetime(cur.year, cur.month, cur.day, 9, 15, 0, tzinfo=IST)
            dt_to = datetime(chunk_end.year, chunk_end.month, chunk_end.day, 15, 30, 0, tzinfo=IST)
            try:
                bars = self.client.fetch_candles(inst.symbol, inst.instrument_token, self.interval, dt_from, dt_to)
                for b in bars:
                    rows.append({
                        "d_str": b.d_val.isoformat(),
                        "m_idx": b.m_idx,
                        "open": b.open,
                        "high": b.high,
                        "low": b.low,
                        "close": b.close,
                        "volume": b.volume,
                    })
            except Exception:
                pass
            cur = chunk_end + timedelta(days=1)
        return rows

    def get_bars(self, inst: FnOInstrument, start_d: date, end_d: date) -> list[Bar1m]:
        """Return bars strictly within `[start_d, end_d]`, fetching missing leading/trailing spans."""
        if start_d > end_d:
            return []
        p = self._sym_path(inst.symbol)
        existing_df = self._read_existing(inst.symbol)
        new_rows: list[dict] = []

        if existing_df.empty:
            prev_span = self._checked.get(inst.symbol)
            if not (prev_span and prev_span[0] <= start_d.isoformat() and prev_span[1] >= end_d.isoformat()):
                new_rows.extend(self._fetch_span(inst, start_d, end_d))
                self._checked[inst.symbol] = [
                    min(prev_span[0], start_d.isoformat()) if prev_span else start_d.isoformat(),
                    max(prev_span[1], end_d.isoformat()) if prev_span else end_d.isoformat(),
                ]
                self._meta_dirty = True
        else:
            min_cached = date.fromisoformat(str(existing_df["d_str"].min()))
            max_cached = date.fromisoformat(str(existing_df["d_str"].max()))
            prev_span = self._checked.get(inst.symbol)
            cov_lo = min(min_cached.isoformat(), prev_span[0]) if prev_span else min_cached.isoformat()
            cov_hi = max(max_cached.isoformat(), prev_span[1]) if prev_span else max_cached.isoformat()
            fetched_any = False
            # Allow 4-day calendar slack at leading edge (weekends/holidays) before re-fetching
            if start_d.isoformat() < cov_lo and start_d < min_cached - timedelta(days=4):
                fetch_hi = min(end_d, min_cached - timedelta(days=1))
                if start_d <= fetch_hi:
                    new_rows.extend(self._fetch_span(inst, start_d, fetch_hi))
                fetched_any = True
            if end_d.isoformat() > cov_hi and end_d > max_cached:
                fetch_lo = max(start_d, max_cached + timedelta(days=1))
                if fetch_lo <= end_d:
                    new_rows.extend(self._fetch_span(inst, fetch_lo, end_d))
                fetched_any = True
            if fetched_any:
                self._checked[inst.symbol] = [min(cov_lo, start_d.isoformat()), max(cov_hi, end_d.isoformat())]
                self._meta_dirty = True

        if new_rows:
            new_df = pd.DataFrame(new_rows)
            merged = pd.concat([existing_df, new_df], ignore_index=True) if not existing_df.empty else new_df
            merged = merged.drop_duplicates(subset=["d_str", "m_idx"], keep="last").sort_values(["d_str", "m_idx"])
            merged.to_parquet(p, index=False)
            df_use = merged
        else:
            df_use = existing_df
            if not df_use.empty and not p.exists():
                df_use.to_parquet(p, index=False)

        if df_use.empty:
            return []
        sub = df_use[(df_use["d_str"] >= start_d.isoformat()) & (df_use["d_str"] <= end_d.isoformat())]
        out: list[Bar1m] = []
        for r in sub.itertuples(index=False):
            o, h, l, c = float(r.open), float(r.high), float(r.low), float(r.close)
            if o <= 0 or h <= 0 or l <= 0 or c <= 0:
                continue
            d_val = date.fromisoformat(r.d_str)
            mi = int(r.m_idx)
            out.append(
                Bar1m(
                    inst.symbol, d_val, mi, min_idx_to_hhmm(mi),
                    o, h, l, c, float(r.volume),
                )
            )
        return out


class DailyKite1mFeed(MarketDataFeed):
    """Downloads missing 1m bars for the FnO + Nifty 100 universe and streams them chronologically."""

    def __init__(
        self,
        cfg: LiveEngineConfig,
        instruments: list[FnOInstrument],
        client: KiteRateLimitedClient | None,
        out_dir: Path,
        warmup_mode: str = "30m_5m",
        refresh_1m: bool = False,
        fallback_replay_dir: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self.instruments = instruments
        self.inst_by_sym = {x.symbol: x for x in instruments}
        self.client = client
        self.out_dir = Path(out_dir)
        self.warmup_mode = warmup_mode
        self.refresh_1m = refresh_1m
        self.cache_1m_dir = self.out_dir / "cache_1m"
        self.cache_1m_dir.mkdir(parents=True, exist_ok=True)
        self.fallback_replay_dir = fallback_replay_dir

        seed_30m = [Path(cfg.live_state_dir) / "cache_30m"]
        seed_5m = [Path(cfg.live_state_dir) / "cache_5m"]
        self.cache_30m = SafeKiteIntervalCache(client, self.out_dir / "cache_30m", "30minute", chunk_days=190, seed_dirs=seed_30m)
        self.cache_5m = SafeKiteIntervalCache(client, self.out_dir / "cache_5m", "5minute", chunk_days=95, seed_dirs=seed_5m)
        self._day_fetch_stats: dict[date, dict] = {}

    def load_warmup_30m_and_5m(
        self, sym: str, end_before: date
    ) -> tuple[list[Bar1m], list[Bar1m]]:
        """Load strictly `< end_before` warmup bars using either `90d 30m + 7d 5m` (EC2 parity) or `250d 5m`."""
        inst = self.inst_by_sym.get(sym)
        if inst is None:
            return [], []
        end_incl = end_before - timedelta(days=1)
        if self.warmup_mode == "full_5m":
            cal_5m = int(self.cfg.warmup_days * 1.55) + 15
            start_5m = end_incl - timedelta(days=cal_5m)
            return [], self.cache_5m.get_bars(inst, start_5m, end_incl)

        cal_30m = int(self.cfg.warmup_30m_days * 1.55) + 10
        cal_5m = int(self.cfg.warmup_5m_days * 1.7) + 4
        split_5m_start = end_incl - timedelta(days=cal_5m)
        start_30m = split_5m_start - timedelta(days=cal_30m)
        bars_30m = self.cache_30m.get_bars(inst, start_30m, split_5m_start - timedelta(days=1))
        bars_5m = self.cache_5m.get_bars(inst, split_5m_start, end_incl)
        return bars_30m, bars_5m

    def load_warmup_1m(self, symbols: list[str], end_before: date, warmup_days: int = 20) -> dict[str, dict[date, list[Bar1m]]]:
        """Fallback MarketDataFeed implementation for `BOFLiveTradingEngine` compatibility."""
        end_incl = end_before - timedelta(days=1)
        cal_days = int(warmup_days * 1.55) + 15
        start_d = end_incl - timedelta(days=cal_days)
        res: dict[str, dict[date, list[Bar1m]]] = {}
        for idx, sym in enumerate(symbols, start=1):
            inst = self.inst_by_sym.get(sym)
            if inst is None:
                continue
            by_d: dict[date, list[Bar1m]] = {}
            for b in self.cache_5m.get_bars(inst, start_d, end_incl):
                by_d.setdefault(b.d_val, []).append(b)
            res[sym] = by_d
            if idx % 25 == 0 or idx == len(symbols):
                print(f"  [Warmup 5m] {idx}/{len(symbols)} stocks", flush=True)
        return res

    def _load_local_m1_parquet_day(self, symbols: list[str], target_d: date) -> pd.DataFrame:
        """Optional fallback for historical dates covered by `cfg.m1_dir/m1_bars_{year}.parquet`."""
        pq = Path(self.cfg.m1_dir) / f"m1_bars_{target_d.year}.parquet"
        if not pq.exists():
            return pd.DataFrame()
        try:
            df = pd.read_parquet(
                pq,
                columns=["symbol", "dt", "minute_idx", "open", "high", "low", "close", "volume"],
                filters=[("symbol", "in", sorted(set(symbols))), ("dt", "==", target_d)],
            )
            if df.empty:
                return pd.DataFrame()
            return df.rename(columns={"minute_idx": "m_idx"})[["symbol", "m_idx", "open", "high", "low", "close", "volume"]]
        except Exception:
            return pd.DataFrame()

    def ensure_day_1m_data(self, symbols: list[str], cur_d: date) -> pd.DataFrame:
        """Ensure 1m data for all `symbols` on `cur_d` is cached locally, downloading missing ones from Kite."""
        day_pq = self.cache_1m_dir / f"m1_{cur_d.isoformat()}.parquet"
        meta_p = self.cache_1m_dir / f"m1_{cur_d.isoformat()}.meta.json"
        df = pd.DataFrame()
        checked_syms: set[str] = set()

        if not self.refresh_1m:
            if day_pq.exists():
                df = pd.read_parquet(day_pq)
            elif self.fallback_replay_dir is not None:
                fb_pq = self.fallback_replay_dir / f"m1_{cur_d.isoformat()}.parquet"
                if fb_pq.exists():
                    df = pd.read_parquet(fb_pq)
            if meta_p.exists():
                try:
                    checked_syms = set(json.loads(meta_p.read_text(encoding="utf-8")).get("checked_symbols", []))
                except Exception:
                    checked_syms = set()

        present_syms = set(df["symbol"].unique()) if not df.empty else set()
        missing_syms = [s for s in symbols if s not in present_syms and s not in checked_syms]

        if not missing_syms:
            self._day_fetch_stats[cur_d] = {"source": "local_cache", "downloaded": 0, "rows": len(df)}
            return df

        # Prefer local m1_bars_YYYY.parquet when available for historical dates (avoids Kite API calls)
        if not self.refresh_1m:
            local_df = self._load_local_m1_parquet_day(missing_syms, cur_d)
            if not local_df.empty:
                df = pd.concat([df, local_df], ignore_index=True) if not df.empty else local_df
                df = df.drop_duplicates(subset=["symbol", "m_idx"], keep="last")
                df.to_parquet(day_pq, index=False)
                self._day_fetch_stats[cur_d] = {"source": "local_m1_dir", "downloaded": 0, "rows": len(df)}
                return df

        if self.client is None:
            return df

        # Probe up to 3 liquid symbols first so NSE market holidays skip in ~1s instead of 222 API calls
        dt_from = datetime(cur_d.year, cur_d.month, cur_d.day, 9, 15, 0, tzinfo=IST)
        dt_to = datetime(cur_d.year, cur_d.month, cur_d.day, 15, 30, 0, tzinfo=IST)

        def _fetch_sym_rows(sym_name: str) -> list[dict]:
            inst = self.inst_by_sym.get(sym_name)
            if inst is None:
                return []
            out_r: list[dict] = []
            try:
                for b in self.client.fetch_candles(sym_name, inst.instrument_token, "minute", dt_from, dt_to):
                    if b.d_val == cur_d:
                        out_r.append({
                            "symbol": sym_name,
                            "m_idx": b.m_idx,
                            "open": b.open,
                            "high": b.high,
                            "low": b.low,
                            "close": b.close,
                            "volume": b.volume,
                        })
            except Exception:
                return []
            return out_r

        new_rows: list[dict] = []
        if df.empty and len(missing_syms) > 3:
            probe_syms = [s for s in ("RELIANCE", "HDFCBANK", "SBIN") if s in self.inst_by_sym] or missing_syms[:3]
            probe_hits = 0
            for ps in probe_syms:
                rows_p = _fetch_sym_rows(ps)
                if rows_p:
                    new_rows.extend(rows_p)
                    probe_hits += 1
                checked_syms.add(ps)
            if probe_hits == 0:
                # Fallback to local m1_bars_YYYY.parquet for older dates outside Kite's 1m retention window
                local_df = self._load_local_m1_parquet_day(missing_syms, cur_d)
                if not local_df.empty:
                    local_df.to_parquet(day_pq, index=False)
                    self._day_fetch_stats[cur_d] = {"source": "local_m1_dir", "downloaded": 0, "rows": len(local_df)}
                    return local_df
                print(f"  [1m Sync {cur_d}] Market holiday / no Kite 1m bars; skipping.", flush=True)
                self._day_fetch_stats[cur_d] = {"source": "holiday_or_empty", "downloaded": 0, "rows": 0}
                return df
            remaining = [s for s in missing_syms if s not in checked_syms]
        else:
            remaining = missing_syms

        total_to_fetch = len(remaining)
        if total_to_fetch > 0:
            probed_cnt = len(missing_syms) - total_to_fetch
            probe_note = f" ({probed_cnt} probed + {total_to_fetch} remaining)" if probed_cnt > 0 else ""
            print(f"  [1m Download {cur_d}] Fetching missing 1m bars for {len(missing_syms)} FnO+N100 stocks{probe_note} from Kite...", flush=True)
        for idx, sym in enumerate(remaining, start=1):
            new_rows.extend(_fetch_sym_rows(sym))
            checked_syms.add(sym)
            if idx % 25 == 0 or idx == total_to_fetch:
                print(f"  [1m Download {cur_d}] {idx}/{total_to_fetch} remaining stocks fetched", flush=True)

        if new_rows:
            new_df = pd.DataFrame(new_rows)
            df = pd.concat([df, new_df], ignore_index=True) if not df.empty else new_df
            df = df.drop_duplicates(subset=["symbol", "m_idx"], keep="last").sort_values(["symbol", "m_idx"])
            df.to_parquet(day_pq, index=False)

        # Only persist checked_syms once market close has passed for cur_d (avoid locking partial intraday data)
        now_ist = datetime.now(IST)
        if cur_d < now_ist.date() or (cur_d == now_ist.date() and (now_ist.hour > 15 or (now_ist.hour == 15 and now_ist.minute >= 31))):
            meta_p.write_text(
                json.dumps({"date": cur_d.isoformat(), "checked_symbols": sorted(checked_syms)}, indent=2),
                encoding="utf-8",
            )

        self._day_fetch_stats[cur_d] = {
            "source": "kite_downloaded",
            "downloaded": len(missing_syms),
            "rows": len(df),
        }
        return df

    def _local_m1_max_date(self, year: int) -> date | None:
        pq = Path(self.cfg.m1_dir) / f"m1_bars_{year}.parquet"
        if not pq.exists():
            return None
        try:
            df = pd.read_parquet(pq, columns=["dt"])
            return df["dt"].max() if not df.empty else None
        except Exception:
            return None

    def _iter_local_m1_chunk(
        self, symbols: list[str], yr: int, lo: date, hi: date, hhmm_lut: list[str]
    ) -> Iterator[tuple[date, int, str, dict[str, Bar1m]]]:
        """Batch-read up to 6 months from `m1_bars_{yr}.parquet` in 1 I/O call (125x faster than daily reads)."""
        pq = Path(self.cfg.m1_dir) / f"m1_bars_{yr}.parquet"
        if not pq.exists():
            return
        df = pd.read_parquet(
            pq,
            columns=["symbol", "dt", "minute_idx", "open", "high", "low", "close", "volume"],
            filters=[("symbol", "in", sorted(set(symbols))), ("dt", ">=", lo), ("dt", "<=", hi)],
        )
        if df.empty:
            return
        by_day_min: dict[date, list[dict[str, Bar1m]]] = {}
        for d_val, grp in df.groupby("dt", sort=True):
            buckets: list[dict[str, Bar1m]] = [{} for _ in range(375)]
            for sym, m, o, h, l, c, v in zip(
                grp["symbol"], grp["minute_idx"], grp["open"], grp["high"], grp["low"], grp["close"], grp["volume"]
            ):
                mi = int(m)
                if 0 <= mi < 375 and o > 0 and h > 0 and l > 0 and c > 0:
                    buckets[mi][sym] = Bar1m(sym, d_val, mi, hhmm_lut[mi], float(o), float(h), float(l), float(c), float(v))
            by_day_min[d_val] = buckets
        del df
        for d_val in sorted(by_day_min.keys()):
            buckets = by_day_min[d_val]
            for mi in range(375):
                tick = buckets[mi]
                if tick:
                    yield d_val, mi, hhmm_lut[mi], tick
            del by_day_min[d_val]

    def iter_minute_ticks(
        self, symbols: list[str], start_date: date, end_date: date
    ) -> Iterator[tuple[date, int, str, dict[str, Bar1m]]]:
        hhmm_lut = [min_idx_to_hhmm(m) for m in range(375)]
        sym_set = set(symbols)
        cur_d = start_date
        while cur_d <= end_date:
            # Fast batch-load path when `m1_bars_{year}.parquet` covers `cur_d`
            if not self.refresh_1m:
                local_max = self._local_m1_max_date(cur_d.year)
                if local_max is not None and cur_d <= local_max:
                    yr_end = min(end_date, local_max, date(cur_d.year, 12, 31))
                    for c_lo, c_hi in ((date(cur_d.year, 1, 1), date(cur_d.year, 6, 30)), (date(cur_d.year, 7, 1), date(cur_d.year, 12, 31))):
                        lo = max(cur_d, c_lo)
                        hi = min(yr_end, c_hi)
                        if lo <= hi:
                            yield from self._iter_local_m1_chunk(symbols, cur_d.year, lo, hi, hhmm_lut)
                    cur_d = yr_end + timedelta(days=1)
                    continue

            if cur_d.weekday() >= 5:
                cur_d += timedelta(days=1)
                continue
            df = self.ensure_day_1m_data(symbols, cur_d)
            if not df.empty:
                by_min: list[dict[str, Bar1m]] = [{} for _ in range(375)]
                for r in df.itertuples(index=False):
                    if r.symbol in sym_set:
                        mi = int(r.m_idx)
                        if 0 <= mi < 375 and r.open > 0 and r.high > 0 and r.low > 0 and r.close > 0:
                            by_min[mi][r.symbol] = Bar1m(
                                r.symbol, cur_d, mi, hhmm_lut[mi],
                                float(r.open), float(r.high), float(r.low), float(r.close), float(r.volume),
                            )
                for mi in range(375):
                    if by_min[mi]:
                        yield cur_d, mi, hhmm_lut[mi], by_min[mi]
            cur_d += timedelta(days=1)

    def place_order(
        self, symbol: str, transaction_type: str, qty: int, order_type: str = "MARKET", price: float | None = None, tag: str = "BOF30M"
    ) -> str:
        return f"SIM-DAILY-{symbol}-{transaction_type}-{qty}"


class RamPinnedFeed(DailyKite1mFeed):
    """Wraps `DailyKite1mFeed` to hold warmup (30m+5m) and 1m ticks in RAM across repeated runs."""

    def __init__(self, base_feed: DailyKite1mFeed, ram_holder: dict, cache_key: tuple) -> None:
        self.__dict__.update(base_feed.__dict__)
        self._ram = ram_holder
        self._cache_key = cache_key
        self._hit = ram_holder.get("key") == cache_key and not base_feed.refresh_1m
        if not self._hit:
            self._ram.clear()
            self._ram["key"] = cache_key
            self._ram["warmup"] = {}
            self._ram["ticks"] = []
            self._ram["leverage"] = {}

    def load_warmup_30m_and_5m(self, sym: str, end_before: date) -> tuple[list[Bar1m], list[Bar1m]]:
        if self._hit and sym in self._ram.get("warmup", {}):
            return self._ram["warmup"][sym]
        pair = super().load_warmup_30m_and_5m(sym, end_before)
        self._ram.setdefault("warmup", {})[sym] = pair
        return pair

    def iter_minute_ticks(
        self, symbols: list[str], start_date: date, end_date: date
    ) -> Iterator[tuple[date, int, str, dict[str, Bar1m]]]:
        if self._hit and self._ram.get("ticks"):
            for tup in self._ram["ticks"]:
                yield tup
            return
        ticks_buf: list[tuple[date, int, str, dict[str, Bar1m]]] = []
        for tup in super().iter_minute_ticks(symbols, start_date, end_date):
            ticks_buf.append(tup)
            yield tup
        self._ram["ticks"] = ticks_buf


class DailySimulatorEngine(BOFLiveTradingEngine):
    """Exact `BOFLiveTradingEngine` (`live_engine/engine.py`) wired for local EC2-parity replay."""

    def __init__(
        self,
        cfg: LiveEngineConfig,
        feed: DailyKite1mFeed,
        bridge: OpenAlgoKiteBridge | None = None,
        use_kite_charges: bool = True,
        reset_bof_counts_daily: bool = False,
        record_charts: bool = False,
        verbose_events: bool = True,
        quiet_warmup: bool = False,
        progress_interval_sec: float = 30.0,
        total_cal_days: int = 0,
        sim_start_date: date | None = None,
    ) -> None:
        super().__init__(cfg, feed)
        self.bridge = bridge
        self.use_kite_charges = use_kite_charges
        self.reset_bof_counts_daily = reset_bof_counts_daily
        self.record_charts = record_charts
        self.verbose_events = verbose_events
        self.quiet_warmup = quiet_warmup
        self.progress_interval_sec = max(0.0, float(progress_interval_sec))
        self._total_cal_days = max(1, total_cal_days)
        self._sim_start_date = sim_start_date
        self._sim_t0 = time_mod.monotonic()
        self._last_progress_ts = self._sim_t0
        self._base_capital = cfg.capital
        self._cur_year: int | None = None
        self._day_start_equity = cfg.capital
        self._day_trade_start_idx = 0
        self.history_5m_states: dict[str, list[tuple[Candle, SRState]]] = {}
        self.day_1m_bars: dict[tuple[str, date], list[Bar1m]] = {}
        self._watch_syms_by_day: dict[date, set[str]] = {}
        self.band_watches: list[dict] = []
        self.daily_equity_log: list[dict] = []

    def _init_symbols(self, symbols: list[str], warmup_end_before: date) -> None:
        ram_ref = getattr(self.feed, "_ram", None)
        if self.cfg.use_kite_dynamic_leverage:
            if ram_ref is not None and ram_ref.get("leverage"):
                self.stock_leverage_cache = dict(ram_ref["leverage"])
                print(f"  [KiteMargin] Reused RAM-pinned MIS leverage for {len(self.stock_leverage_cache)}/{len(symbols)} stocks", flush=True)
            elif self.feed.client is not None:
                try:
                    self.stock_leverage_cache = self.feed.client.fetch_batch_leverages(symbols)
                    if ram_ref is not None:
                        ram_ref["leverage"] = dict(self.stock_leverage_cache)
                    sample = ", ".join(f"{s}:{self.stock_leverage_cache[s]}x" for s in symbols[:4] if s in self.stock_leverage_cache)
                    print(f"  [KiteMargin] Loaded dynamic MIS leverage for {len(self.stock_leverage_cache)}/{len(symbols)} stocks ({sample})", flush=True)
                except Exception as exc:
                    print(f"  [KiteMargin] Fallback to fixed {self.cfg.leverage}x ({exc})", flush=True)

        t0 = time_mod.time()
        if ram_ref is not None and ram_ref.get("primed_states") and not self.record_charts:
            primed_map = ram_ref["primed_states"]
            if all(s in primed_map for s in symbols):
                for sym in symbols:
                    self.sym_states[sym] = copy_mod.deepcopy(primed_map[sym])
                print(f"  [Warmup] Cloned {len(symbols)}/{len(symbols)} pre-primed states from RAM ({time_mod.time() - t0:.2f}s)", flush=True)
                return

        for idx, sym in enumerate(symbols, start=1):
            st_obj = SymbolOnlineState(symbol=sym, htf_eng=create_htf_engine(self.cfg.require_2h))
            self.sym_states[sym] = st_obj
            bars_30m, bars_5m = self.feed.load_warmup_30m_and_5m(sym, warmup_end_before)
            for b30 in bars_30m:
                if b30.open <= 0 or b30.high <= 0 or b30.low <= 0 or b30.close <= 0:
                    continue
                c30 = Candle(min_idx_to_dt(b30.d_val, b30.m_idx), b30.open, b30.high, b30.low, b30.close, b30.volume)
                st_obj.htf_state = st_obj.htf_eng.update(c30)

            bars_by_day: dict[date, list[Bar1m]] = {}
            for b in bars_5m:
                if b.d_val < warmup_end_before:
                    bars_by_day.setdefault(b.d_val, []).append(b)
            for d_val in sorted(bars_by_day.keys()):
                for b in bars_by_day[d_val]:
                    c5 = st_obj.agg_5m.push_1m(b.d_val, b.m_idx, b.open, b.high, b.low, b.close, b.volume)
                    if c5 is not None:
                        st_obj.htf_state = st_obj.htf_eng.update(c5)
                        st_obj.candles_5m.append(c5)
                        st_obj.prev_c5 = c5
                        if self.record_charts and st_obj.htf_state is not None:
                            self.history_5m_states.setdefault(sym, []).append((c5, st_obj.htf_state))
                c5_end = st_obj.agg_5m.flush()
                if c5_end is not None:
                    st_obj.htf_state = st_obj.htf_eng.update(c5_end)
                    st_obj.candles_5m.append(c5_end)
                    st_obj.prev_c5 = c5_end
                    if self.record_charts and st_obj.htf_state is not None:
                        self.history_5m_states.setdefault(sym, []).append((c5_end, st_obj.htf_state))
                if len(st_obj.candles_5m) > 800:
                    st_obj.candles_5m = st_obj.candles_5m[-400:]

            if idx % 25 == 0 or idx == len(symbols):
                self.feed.cache_30m.save_meta()
                self.feed.cache_5m.save_meta()
                if not self.quiet_warmup:
                    gc.collect()
                    print(
                        f"  [Warmup] Primed {idx}/{len(symbols)} stocks ({self.feed.warmup_mode}, {time_mod.time() - t0:.1f}s)",
                        flush=True,
                    )

        if ram_ref is not None and not self.record_charts:
            ram_ref["primed_states"] = {s: copy_mod.deepcopy(self.sym_states[s]) for s in symbols}

    def _on_5m_state(self, sym: str, c5: Candle, htf_state: SRState) -> None:
        if self.record_charts:
            hist = self.history_5m_states.setdefault(sym, [])
            if not hist or hist[-1][0].timestamp != c5.timestamp:
                hist.append((c5, htf_state))

    def _on_1m_bar(self, sym: str, d_val: date, bar: Bar1m) -> None:
        if self._cur_year is None:
            self._cur_year = d_val.year
        elif d_val.year != self._cur_year:
            self._cur_year = d_val.year
            if self.cfg.compound_yearly:
                self.cfg.capital = self._base_capital
                self._day_start_equity = self._base_capital
        if self.record_charts or (self.verbose_events and self._watch_syms_by_day and sym in self._watch_syms_by_day.get(d_val, ())):
            self.day_1m_bars.setdefault((sym, d_val), []).append(bar)

    def _detect_pdf_strict_on_5m_close(self, st_obj: SymbolOnlineState, c5: Candle, hhmm: str):
        sig, h_out = super()._detect_pdf_strict_on_5m_close(st_obj, c5, hhmm)
        if sig is not None and self.verbose_events:
            self._watch_syms_by_day.setdefault(sig.d_val, set()).add(st_obj.symbol)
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
                "rel_mom": round(sig.mom.rel_mom, 3),
            })
            print(
                f"  [BAND WATCH] {sig.d_val} {hhmm} {st_obj.symbol} {sig.side} ({format_trend_label(sig.tr2)}) "
                f"VRZ={sig.vrz:.2f} band=[{sig.near_lo:.2f}..{sig.near_hi:.2f}] SL={sig.sl:.2f} spd={sig.mom.rel_mom:.2f}x",
                flush=True,
            )
        return sig, h_out

    def _on_trade_closed(self, trade: CompletedTrade) -> None:
        if trade.slot_status == "TAKEN":
            if self.cfg.compound_yearly:
                self.cfg.capital = max(1000.0, round(self.cfg.capital + trade.net, 2))
            if self.verbose_events:
                print(
                    f"  [SIM EXIT] {trade.date} {trade.symbol} {trade.side} {trade.outcome} "
                    f"in={trade.in_time}@{trade.entry:.2f} out={trade.out_time}@{trade.exit_px:.2f} "
                    f"qty={trade.qty} | Max/Min: {trade.max_fav_pct:+.2f}%/{trade.min_adv_pct:+.2f}% "
                    f"| Net Rs.{trade.net:,.2f}",
                    flush=True,
                )

    def _flush_day(self, last_bars: dict[str, Bar1m]) -> None:
        finishing_day = self._cur_day
        day_start_eq = self._day_start_equity
        super()._flush_day(last_bars)

        day_trades = self.completed_trades[self._day_trade_start_idx :]
        day_taken = [t for t in day_trades if t.slot_status == "TAKEN"]
        if self.use_kite_charges and day_taken:
            apply_real_kite_order_charges(self.cfg, day_taken, bridge=self.bridge)
            if self.cfg.compound_yearly:
                self.cfg.capital = max(1000.0, round(day_start_eq + sum(t.net for t in day_taken), 2))

        if self.reset_bof_counts_daily:
            for st_obj in self.sym_states.values():
                st_obj.bof_counts.clear()

        if finishing_day is not None:
            self.daily_equity_log.append({
                "date": finishing_day.isoformat(),
                "start_equity": round(day_start_eq, 2),
                "taken": len(day_taken),
                "skipped": sum(1 for t in day_trades if t.slot_status == "SKIPPED"),
                "gross": round(sum(t.gross for t in day_taken), 2),
                "fric": round(sum(t.fric for t in day_taken), 2),
                "net": round(sum(t.net for t in day_taken), 2),
                "end_equity": round(self.cfg.capital, 2),
            })

        self._day_trade_start_idx = len(self.completed_trades)
        self._day_start_equity = self.cfg.capital

        if finishing_day is not None and self.progress_interval_sec > 0 and not self.quiet_warmup:
            now_mono = time_mod.monotonic()
            if now_mono - self._last_progress_ts >= self.progress_interval_sec:
                self._last_progress_ts = now_mono
                pct = ((finishing_day - self._sim_start_date).days + 1) / self._total_cal_days * 100.0 if self._sim_start_date else 0.0
                pct = min(100.0, max(0.0, pct))
                taken_cnt = sum(1 for t in self.completed_trades if t.slot_status == "TAKEN")
                print(
                    f"  [Progress] {finishing_day} ({pct:4.1f}%) | Taken={taken_cnt} | "
                    f"Equity=Rs.{self.cfg.capital:,.2f} | Elapsed={now_mono - self._sim_t0:.0f}s",
                    flush=True,
                )


def _fetch_ec2_s3_comparison(
    cfg: LiveEngineConfig,
    start_d: date,
    end_d: date,
    sym_filter: set[str] | None = None,
) -> tuple[list[dict], dict | None, str]:
    """Fetch EC2 paper `ledger.csv` and `state.json` from S3 for parity verification."""
    try:
        import boto3
        from botocore.config import Config as BotoConfig

        s3 = boto3.client("s3", region_name="ap-south-1", config=BotoConfig(connect_timeout=5, read_timeout=10, retries={"max_attempts": 2}))
        prefix = f"{cfg.s3_strategy_prefix}/paper"
        ledger_raw = s3.get_object(Bucket=cfg.s3_bucket, Key=f"{prefix}/ledger.csv")["Body"].read().decode("utf-8")
        rows = list(csv.DictReader(io.StringIO(ledger_raw)))
        filtered = [
            r for r in rows
            if start_d.isoformat() <= r.get("date", "") <= end_d.isoformat()
            and (not sym_filter or r.get("symbol", "").upper() in sym_filter)
        ]
        state_obj = None
        try:
            state_raw = s3.get_object(Bucket=cfg.s3_bucket, Key=f"{prefix}/state.json")["Body"].read().decode("utf-8")
            state_obj = json.loads(state_raw)
        except Exception:
            pass
        return filtered, state_obj, ""
    except Exception as exc:
        return [], None, str(exc)


def _fetch_ec2_universe_for_date(cfg: LiveEngineConfig, target_d: date) -> list[FnOInstrument]:
    """Try loading EC2's exact saved `fno_universe_{date}.json` from S3."""
    try:
        import boto3
        from botocore.config import Config as BotoConfig

        s3 = boto3.client("s3", region_name="ap-south-1", config=BotoConfig(connect_timeout=5, read_timeout=10, retries={"max_attempts": 2}))
        key = f"{cfg.s3_strategy_prefix}/paper/daily/{target_d.isoformat()}/fno_universe_{target_d.isoformat()}.json"
        raw = json.loads(s3.get_object(Bucket=cfg.s3_bucket, Key=key)["Body"].read().decode("utf-8"))
        return [FnOInstrument(**x) for x in raw.get("instruments", [])]
    except Exception:
        return []


def _seed_warmup_from_s3_if_needed(cfg: LiveEngineConfig, out_dir: Path, min_local_files: int = 50) -> None:
    """Optionally seed local `cache_30m/` and `cache_5m/` from S3 so initial warmup avoids 440+ Kite API calls."""
    c30 = out_dir / "cache_30m"
    c5 = out_dir / "cache_5m"
    c30.mkdir(parents=True, exist_ok=True)
    c5.mkdir(parents=True, exist_ok=True)
    if len(list(c30.glob("*.parquet"))) >= min_local_files and len(list(c5.glob("*.parquet"))) >= min_local_files:
        return
    try:
        import boto3
        from botocore.config import Config as BotoConfig

        s3 = boto3.client("s3", region_name="ap-south-1", config=BotoConfig(connect_timeout=5, read_timeout=15, retries={"max_attempts": 2}))
        downloaded = 0
        for sub_pfx, target_dir in ((f"{cfg.s3_strategy_prefix}/cache_30m/", c30), (f"{cfg.s3_strategy_prefix}/cache_5m/", c5)):
            paginator = s3.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=cfg.s3_bucket, Prefix=sub_pfx):
                for obj in page.get("Contents", []):
                    key = obj["Key"]
                    if not key.endswith(".parquet"):
                        continue
                    dst = target_dir / Path(key).name
                    if not dst.exists():
                        s3.download_file(cfg.s3_bucket, key, str(dst))
                        downloaded += 1
        if downloaded:
            print(f"  [S3 Seed] Hydrated {downloaded} warmup parquet files (30m+5m) into {out_dir}", flush=True)
    except Exception:
        pass


def _run_parallel_backtest_consistency_check(
    cfg: LiveEngineConfig,
    feed: DailyKite1mFeed,
    symbols: list[str],
    start_d: date,
    end_d: date,
    chronological_taken: list[CompletedTrade],
) -> tuple[bool, str]:
    """Cross-check chronological `BOFLiveTradingEngine` against `allocate_portfolio_slots` (`live_engine/engine.py`)."""
    # Single-pass unconstrained run (reads each day's cached 1m parquet once) -> allocate_portfolio_slots
    scfg = copy(cfg)
    scfg.max_concurrent = 0
    scfg.compound_yearly = False
    scfg.use_kite_dynamic_leverage = False
    s_eng = DailySimulatorEngine(
        scfg,
        feed,
        bridge=None,
        use_kite_charges=False,
        reset_bof_counts_daily=False,
        record_charts=False,
        verbose_events=False,
        quiet_warmup=True,
    )
    unconstrained = s_eng.run(symbols, start_d, end_d)

    slot_cfg = copy(cfg)
    # Note: allocate_portfolio_slots uses fixed cfg.leverage (not dynamic MIS cache); compare trade identity & signal parity
    allocated = [t for t in allocate_portfolio_slots(unconstrained, slot_cfg) if t.slot_status == "TAKEN"]

    k_chrono = [(t.date, t.symbol, t.side, t.in_time, t.entry, t.sl, t.tgt, t.outcome) for t in chronological_taken]
    k_alloc = [(t.date, t.symbol, t.side, t.in_time, t.entry, t.sl, t.tgt, t.outcome) for t in allocated]
    if k_chrono == k_alloc:
        return True, f"PASS ({len(k_chrono)} taken trades identical between chronological BOFLiveTradingEngine & allocate_portfolio_slots)"
    return False, f"DIFF (chrono={len(k_chrono)} vs alloc={len(k_alloc)}): chrono={k_chrono} | alloc={k_alloc}"


def _print_and_build_parity_report(
    local_taken: list[CompletedTrade],
    ec2_rows: list[dict],
    ec2_state: dict | None,
    ec2_err: str,
    start_d: date,
    end_d: date,
) -> dict:
    """Compare local simulated trades against EC2 live paper S3 ledger."""
    print("\n=== LOCAL SIM vs EC2 PAPER PARITY CHECK ===", flush=True)
    if ec2_err:
        print(f"  [EC2 S3 Skipped] Could not fetch EC2 S3 ledger ({ec2_err})", flush=True)
        return {"status": "SKIPPED", "reason": ec2_err, "pairs": []}

    ec2_taken = [r for r in ec2_rows if r.get("slot_status", "TAKEN") == "TAKEN"]
    print(
        f"  Range: {start_d} .. {end_d} | Local Taken={len(local_taken)} | EC2 Taken={len(ec2_taken)}"
        + (f" | EC2 Latest Equity=Rs.{float(ec2_state['equity']):,.2f} ({ec2_state.get('last_date')})" if ec2_state and "equity" in ec2_state else ""),
        flush=True,
    )

    local_by_key = {(t.date, t.symbol, t.side, t.bo_time): t for t in local_taken}
    ec2_by_key = {(r["date"], r["symbol"], r["side"], r["bo_time"]): r for r in ec2_taken}
    all_keys = sorted(set(local_by_key.keys()) | set(ec2_by_key.keys()))

    pairs: list[dict] = []
    exact_core_matches = 0
    mismatches = 0
    for k in all_keys:
        lt = local_by_key.get(k)
        er = ec2_by_key.get(k)
        if lt is not None and er is not None:
            core_eq = (
                abs(lt.entry - float(er["entry"])) <= 0.05
                and abs(lt.sl - float(er["sl"])) <= 0.05
                and abs(lt.tgt - float(er["tgt"])) <= 0.05
                and lt.outcome == er["outcome"]
            )
            tick_notes: list[str] = []
            if lt.in_time != er["in_time"]:
                tick_notes.append(f"in_time {lt.in_time} vs {er['in_time']}")
            if lt.out_time != er["out_time"]:
                tick_notes.append(f"out_time {lt.out_time} vs {er['out_time']}")
            if lt.qty != int(er["qty"]):
                tick_notes.append(f"qty {lt.qty} vs {er['qty']}")
            if abs(lt.net - float(er["net"])) > 1.0:
                tick_notes.append(f"net Rs.{lt.net:,.2f} vs Rs.{float(er['net']):,.2f}")
            status = "MATCH" if core_eq else "DIFF"
            if core_eq:
                exact_core_matches += 1
            else:
                mismatches += 1
            note_txt = "; ".join(tick_notes) if tick_notes else "100% exact"
            print(
                f"  [{status}] {k[0]} {k[1]} {k[2]} | "
                f"Local: {lt.in_time}->{lt.out_time} E={lt.entry:.2f} SL={lt.sl:.2f} T={lt.tgt:.2f} Q={lt.qty} {lt.outcome} Rs.{lt.net:,.2f} | "
                f"EC2: {er['in_time']}->{er['out_time']} E={float(er['entry']):.2f} SL={float(er['sl']):.2f} T={float(er['tgt']):.2f} Q={er['qty']} {er['outcome']} Rs.{float(er['net']):,.2f} "
                f"({note_txt})",
                flush=True,
            )
            pairs.append({"key": k, "status": status, "local": asdict(lt), "ec2": er, "note": note_txt})
        elif lt is not None:
            mismatches += 1
            print(
                f"  [ONLY LOCAL] {k[0]} {k[1]} {k[2]} | "
                f"{lt.in_time}->{lt.out_time} E={lt.entry:.2f} SL={lt.sl:.2f} T={lt.tgt:.2f} Q={lt.qty} {lt.outcome} Rs.{lt.net:,.2f}",
                flush=True,
            )
            pairs.append({"key": k, "status": "ONLY_LOCAL", "local": asdict(lt), "ec2": None, "note": "Not in EC2 ledger"})
        else:
            mismatches += 1
            print(
                f"  [ONLY EC2] {k[0]} {k[1]} {k[2]} | "
                f"{er['in_time']}->{er['out_time']} E={float(er['entry']):.2f} SL={float(er['sl']):.2f} T={float(er['tgt']):.2f} Q={er['qty']} {er['outcome']} Rs.{float(er['net']):,.2f}",
                flush=True,
            )
            pairs.append({"key": k, "status": "ONLY_EC2", "local": None, "ec2": er, "note": "Not in Local sim"})

    overall = "MATCH" if mismatches == 0 else "MISMATCH"
    if not all_keys:
        print("  [MATCH] 0 trades in BOTH Local Sim and EC2 Live Paper for this period.", flush=True)
    else:
        print(f"  Parity Result: {overall} (core_matches={exact_core_matches}, diffs={mismatches})", flush=True)
    return {"status": overall, "core_matches": exact_core_matches, "mismatches": mismatches, "pairs": pairs}


def _build_monthly_log(taken: list[CompletedTrade], daily_log: list[dict]) -> list[dict]:
    """Aggregate daily equity log and taken trades into Month-by-Month rows (`YYYY-MM`)."""
    by_mo: dict[str, dict] = {}
    for d in daily_log:
        mo = d["date"][:7]
        row = by_mo.get(mo)
        if row is None:
            by_mo[mo] = {
                "month": mo,
                "start_equity": d["start_equity"],
                "taken": 0,
                "wins": 0,
                "skipped": d["skipped"],
                "r_sum": 0.0,
                "gross": 0.0,
                "fric": 0.0,
                "net": 0.0,
                "end_equity": d["end_equity"],
            }
        else:
            row["skipped"] += d["skipped"]
            row["end_equity"] = d["end_equity"]
    for t in taken:
        mo = t.date[:7]
        row = by_mo.setdefault(mo, {
            "month": mo, "start_equity": 0.0, "taken": 0, "wins": 0,
            "skipped": 0, "r_sum": 0.0, "gross": 0.0, "fric": 0.0, "net": 0.0, "end_equity": 0.0,
        })
        row["taken"] += 1
        if t.net > 0:
            row["wins"] += 1
        row["r_sum"] += t.r_val
        row["gross"] += t.gross
        row["fric"] += t.fric
        row["net"] += t.net
    return [by_mo[m] for m in sorted(by_mo.keys())]


def _sanitize_run_name(raw_name: str) -> str:
    clean = " ".join(raw_name.strip().split())
    bad = set('<>:"/\\|?*')
    if not clean or any(c in bad for c in clean) or clean in (".", ".."):
        raise SystemExit("Invalid execution name. Avoid empty names or \\ / : * ? \" < > | characters.")
    return clean


def _human_readable_params(
    cfg: LiveEngineConfig,
    args: argparse.Namespace,
    start_d: date,
    end_d: date,
    universe_count: int,
    run_name: str,
    quiet_events: bool,
    use_kite_charges: bool,
) -> list[dict[str, str]]:
    """Return every input parameter in plain human-readable form for reports & run_meta.json."""
    variant_desc = {
        "all": "All Trends (Up, Down, Sideways)",
        "a2": "Trend-Aligned (Fast, 2-Swing)",
        "a5": "Trend-Aligned (Medium, 5-Swing)",
        "a6": "Trend-Aligned (Strict, 6-Swing)",
        "pdf_regime": "Regime-Matched (Up->Long, Down->Short, Sideways->Both)",
    }.get(cfg.variant, cfg.variant)

    if cfg.pdf_sl_mode == "extreme":
        sl_desc = f"Extreme Candle (2-bar BO+Fail high/low) + {cfg.sl_pct:.2f}% buffer"
    elif cfg.sl_anchor == "vrz":
        sl_desc = f"VRZ Line + {cfg.sl_pct:.2f}% fixed distance"
    else:
        sl_desc = f"Breakout Candle + {cfg.sl_pct:.2f}% fixed distance"

    if cfg.target_mode == "swing_prev":
        tgt_desc = f"Previous 5m Swing ({cfg.target_swing_min_pct:.2f}% to {cfg.target_swing_max_pct:.2f}%)"
    elif cfg.fixed_target_pct > 0:
        tgt_desc = f"Fixed Target ({cfg.fixed_target_pct:.2f}%)"
    else:
        tgt_desc = f"Risk Multiple ({cfg.reward_r:.2f}R)"

    return [
        {"param": "Execution Name", "value": run_name},
        {"param": "Date Range", "value": f"{start_d.isoformat()} to {end_d.isoformat()}"},
        {"param": "Universe Source", "value": f"{cfg.universe_source} ({universe_count} stocks)"},
        {"param": "Custom Symbols Filter", "value": args.symbols.strip() or "None (Full Universe)"},
        {"param": "Warmup Mode", "value": f"{args.warmup_mode} (30m={cfg.warmup_30m_days}d, 5m={cfg.warmup_5m_days}d, fallback={cfg.warmup_days}d)"},
        {"param": "Strategy Rule", "value": cfg.bof_rule},
        {"param": "Trade Side", "value": cfg.side},
        {"param": "Trend Variant", "value": f"{cfg.variant} — {variant_desc}"},
        {"param": "2H HTF Confirmation", "value": "Enabled" if cfg.require_2h else "Disabled (30m-Only VRZ)"},
        {"param": "Near-VRZ Entry Band", "value": f"{cfg.entry_vrz_min_pct*100:.2f}% to {cfg.entry_vrz_max_pct*100:.2f}% inside VRZ"},
        {"param": "Entry Offset / Fill Mode", "value": f"Offset={cfg.entry_offset_pct*100:.2f}%, Fill={cfg.fill_mode}"},
        {"param": "Stop-Loss Rule", "value": sl_desc},
        {"param": "Max Breakout Extension (BEM %)", "value": f"{cfg.pdf_max_bem_pct:.2f}% (0 = Unlimited)" if cfg.pdf_max_bem_pct == 0 else f"{cfg.pdf_max_bem_pct:.2f}%"},
        {"param": "Max BOFs per VRZ Level", "value": str(cfg.pdf_max_bof_per_level)},
        {"param": "Entry-Bar SL/TP Check", "value": "Conservative SL-First" if cfg.pdf_check_entry_bar_exit else "Disabled"},
        {"param": "Target Rule", "value": tgt_desc},
        {"param": "Min Risk %", "value": f"{cfg.min_risk_pct:.2f}%"},
        {"param": "Breakout Speed Filter", "value": f"Min {cfg.min_breakout_speed:.2f}x | Max {cfg.max_breakout_speed:.2f}x (0 = Off)"},
        {"param": "Trend Control / Ext / Pullback", "value": f"MinCtrl={cfg.min_trend_control:.2f}, MinExt={cfg.min_ext_ratio:.2f}, MaxPB={cfg.max_pullback_pct:.2f}%"},
        {"param": "Swing Lookback & Min Swing %", "value": f"Lookback={cfg.lookback_bars} bars, NumSwings={cfg.num_swings}, Ignore<{cfg.ignore_swings_lt_pct:.2f}%"},
        {"param": "Session Window (IST)", "value": f"Start {cfg.start_time} | Cutoff {cfg.cutoff_time} | EOD {cfg.eod_time}"},
        {"param": "Initial Capital", "value": f"Rs.{cfg.capital:,.2f}"},
        {"param": "Leverage", "value": f"{'Dynamic Kite MIS (fallback ' + str(cfg.leverage) + 'x)' if cfg.use_kite_dynamic_leverage else f'Fixed {cfg.leverage}x'}"},
        {"param": "Sizing Mode & Risk %", "value": f"{cfg.sizing_mode} (Risk %={cfg.risk_pct*100:.2f}%)"},
        {"param": "Max Concurrent Positions", "value": str(cfg.max_concurrent)},
        {"param": "Yearly Compounding", "value": "Enabled (resets Jan 1)" if cfg.compound_yearly else "Disabled (flat capital)"},
        {"param": "Order Friction Source", "value": "Zerodha Kite /charges/orders API" if use_kite_charges else "Local Zerodha Friction Formula"},
        {"param": "Reset BOF Counts Daily", "value": "Yes" if args.reset_bof_counts_daily else "No (lifetime per VRZ)"},
        {"param": "EC2 S3 Parity Check", "value": "Enabled" if args.compare_ec2 else "Disabled"},
        {"param": "Backtest Consistency Check", "value": "Enabled" if args.check_backtest_consistency else "Disabled"},
        {"param": "Offline / Refresh 1m / Quiet", "value": f"Offline={args.offline}, Refresh1m={args.refresh_1m}, QuietLogs={quiet_events}"},
    ]


def _write_html_report(
    out_path: Path,
    cfg: LiveEngineConfig,
    start_d: date,
    end_d: date,
    universe_count: int,
    taken: list[CompletedTrade],
    daily_log: list[dict],
    monthly_log: list[dict],
    band_watches: list[dict],
    parity: dict,
    consistency_msg: str,
    param_rows_data: list[dict[str, str]] | None = None,
    run_name: str = "",
    is_long_range: bool = False,
) -> None:
    net_sum = sum(t.net for t in taken)
    gross_sum = sum(t.gross for t in taken)
    fric_sum = sum(t.fric for t in taken)
    wins = sum(1 for t in taken if t.net > 0)
    r_sum = sum(t.r_val for t in taken)

    month_rows = "".join(
        f"<tr><td><b>{m['month']}</b></td><td>Rs.{m['start_equity']:,.2f}</td><td>{m['taken']}</td>"
        f"<td>{m['wins']} ({m['wins']/max(1,m['taken'])*100:.1f}%)</td><td>{m['r_sum']:+.2f}R</td>"
        f"<td>Rs.{m['gross']:,.2f}</td><td>Rs.{m['fric']:,.2f}</td>"
        f"<td style='color:{'#16a34a' if m['net'] >= 0 else '#dc2626'};font-weight:700;'>Rs.{m['net']:,.2f}</td>"
        f"<td><b>Rs.{m['end_equity']:,.2f}</b></td></tr>"
        for m in monthly_log
    ) or "<tr><td colspan='9' style='text-align:center;color:#6b7280;padding:12px;'>No monthly data.</td></tr>"

    trade_rows = "".join(
        f"<tr><td>{t.date}</td><td><b>{t.symbol}</b></td><td>{t.side}</td><td>{t.trend_label or format_trend_label(t.tr2)}</td>"
        f"<td>{t.bo_time}/{t.fail_time}</td><td>{t.in_time}</td><td>{t.out_time}</td>"
        f"<td>{t.vrz:.2f}</td><td>{t.entry:.2f}</td><td>{t.sl:.2f}</td><td>{t.tgt:.2f}</td><td>{t.exit_px:.2f}</td>"
        f"<td>{t.max_fav_pct:+.2f}% / {t.min_adv_pct:+.2f}%</td><td>{t.qty}</td>"
        f"<td>{t.outcome} ({t.r_val:+.2f}R)</td><td style='color:{'#16a34a' if t.net >= 0 else '#dc2626'};font-weight:700;'>Rs.{t.net:,.2f}</td></tr>"
        for t in (taken[:500] if is_long_range else taken)
    ) or "<tr><td colspan='16' style='text-align:center;color:#6b7280;padding:12px;'>No qualifying trades in selected range.</td></tr>"

    day_rows = "".join(
        f"<tr><td>{d['date']}</td><td>Rs.{d['start_equity']:,.2f}</td><td>{d['taken']}</td><td>{d['skipped']}</td>"
        f"<td>Rs.{d['gross']:,.2f}</td><td>Rs.{d['fric']:,.2f}</td>"
        f"<td style='color:{'#16a34a' if d['net'] >= 0 else '#dc2626'};font-weight:700;'>Rs.{d['net']:,.2f}</td>"
        f"<td><b>Rs.{d['end_equity']:,.2f}</b></td></tr>"
        for d in daily_log
    ) or "<tr><td colspan='8' style='text-align:center;color:#6b7280;padding:12px;'>No trading days simulated.</td></tr>"

    parity_rows = "".join(
        f"<tr><td>{p['key'][0]}</td><td><b>{p['key'][1]}</b></td><td>{p['key'][2]}</td><td><b>{p['status']}</b></td><td>{p['note']}</td></tr>"
        for p in parity.get("pairs", [])
    ) or f"<tr><td colspan='5' style='text-align:center;color:#6b7280;padding:10px;'>Parity status: {parity.get('status')} ({parity.get('reason', '0 trades on both sides')})</td></tr>"

    watch_rows = "".join(
        f"<tr><td>{w['date']}</td><td>{w['time']}</td><td><b>{w['symbol']}</b></td><td>{w['side']}</td><td>{w['trend']}</td>"
        f"<td>{w['vrz']:.2f}</td><td>{w['near_lo']:.2f}..{w['near_hi']:.2f}</td><td>{w['sl']:.2f}</td><td>{w['rel_mom']:.2f}x</td>"
        f"<td><b>{w.get('status','-')}</b></td><td>{w.get('reason','-')}</td></tr>"
        for w in band_watches
    ) or "<tr><td colspan='11' style='text-align:center;color:#6b7280;padding:10px;'>No 5m BOF band watches triggered.</td></tr>"

    param_table_rows = "".join(
        f"<tr><td style='width:280px;font-weight:600;'>{r['param']}</td><td>{r['value']}</td></tr>"
        for r in (param_rows_data or [])
    )

    html = f"""<!doctype html>
<html><head><meta charset="utf-8"><title>{run_name or 'Daily Simulator'} ({start_d}..{end_d})</title>
<style>
  body {{ font-family: Segoe UI, Arial, sans-serif; background:#f8fafc; color:#0f172a; margin:0; padding:18px; }}
  .wrap {{ max-width:1280px; margin:0 auto; background:#fff; border:1px solid #e2e8f0; border-radius:10px; padding:20px; }}
  .summary-box {{ background:#eff6ff; border:1px solid #bfdbfe; border-radius:8px; padding:12px 14px; margin:12px 0; font-size:13px; }}
  h2, h3 {{ margin:14px 0 8px; }}
  table {{ width:100%; border-collapse:collapse; font-size:12px; margin-bottom:16px; }}
  th, td {{ border-bottom:1px solid #e2e8f0; padding:6px 8px; text-align:left; }}
  th {{ background:#0f172a; color:#fff; }}
</style></head><body><div class="wrap">
  <h2>BOF 30m VRZ Simulation — {run_name or f'{start_d} to {end_d}'}</h2>
  <div class="summary-box">
    <b>Range:</b> {start_d} to {end_d} | <b>Universe:</b> {universe_count} stocks ({cfg.universe_source}) |
    <b>Taken:</b> {len(taken)} | <b>Wins:</b> {wins} ({wins/max(1,len(taken))*100:.1f}%) |
    <b>SumR:</b> {r_sum:+.2f}R | <b>Gross:</b> Rs.{gross_sum:,.2f} | <b>Friction:</b> Rs.{fric_sum:,.2f} |
    <b>Net PnL:</b> Rs.{net_sum:,.2f} | <b>End Equity:</b> Rs.{cfg.capital:,.2f}<br>
    <b>EC2 Parity:</b> {parity.get('status')} | <b>Backtest Engine Consistency:</b> {consistency_msg or 'Not run'}
  </div>
  <h3>All Input Parameters (Human-Readable)</h3>
  <table><thead><tr><th>Parameter</th><th>Configured Value</th></tr></thead><tbody>{param_table_rows}</tbody></table>
  <h3>Month-by-Month Summary</h3>
  <table><thead><tr><th>Month</th><th>Start Equity</th><th>Taken</th><th>Wins</th><th>Sum R</th><th>Gross</th><th>Friction</th><th>Net PnL</th><th>End Equity</th></tr></thead><tbody>{month_rows}</tbody></table>
  <h3>Taken Trades{f' (First 500 of {len(taken)}; full list in CSV)' if is_long_range and len(taken) > 500 else ''}</h3>
  <table><thead><tr><th>Date</th><th>Stock</th><th>Side</th><th>Trend</th><th>BO/Fail</th><th>In</th><th>Out</th><th>VRZ</th><th>Entry</th><th>SL</th><th>Target</th><th>Exit</th><th>Max/Min %</th><th>Qty</th><th>Outcome</th><th>Net PnL</th></tr></thead><tbody>{trade_rows}</tbody></table>
  {'' if is_long_range else f"<h3>Day-by-Day Equity & PnL</h3><table><thead><tr><th>Date</th><th>Start Equity</th><th>Taken</th><th>Skipped</th><th>Gross</th><th>Friction</th><th>Net PnL</th><th>End Equity</th></tr></thead><tbody>{day_rows}</tbody></table><h3>Local Sim vs EC2 Live Paper Parity</h3><table><thead><tr><th>Date</th><th>Stock</th><th>Side</th><th>Status</th><th>Notes</th></tr></thead><tbody>{parity_rows}</tbody></table><h3>All Qualifying 5m BOF Band Watches &amp; Skip Reasons ({len(band_watches)})</h3><table><thead><tr><th>Date</th><th>Time</th><th>Stock</th><th>Side</th><th>Trend</th><th>VRZ</th><th>Band</th><th>SL</th><th>Speed</th><th>Status</th><th>Reason</th></tr></thead><tbody>{watch_rows}</tbody></table>"}
</div></body></html>"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")


def _parse_date_range(args: argparse.Namespace) -> tuple[date, date]:
    today_ist = datetime.now(IST).date()
    if args.date and (args.start_date or args.end_date):
        raise SystemExit("Pass either `--date` OR `--start-date`/`--end-date`, not both.")
    if args.date:
        d = date.fromisoformat(args.date)
        return d, d
    if args.start_date:
        s_d = date.fromisoformat(args.start_date)
        e_d = date.fromisoformat(args.end_date) if args.end_date else s_d
    elif args.end_date:
        e_d = date.fromisoformat(args.end_date)
        s_d = e_d
    else:
        s_d = e_d = today_ist
    if s_d > e_d:
        raise SystemExit(f"Invalid date range: start-date ({s_d}) > end-date ({e_d}).")
    return s_d, e_d


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Reusable Daily Strategy Simulator & EC2 Paper Parity Verifier")
    # Single date or date range
    p.add_argument("--date", default="", help="Single trading date YYYY-MM-DD (defaults to today IST if no range given)")
    p.add_argument("--start-date", default="", help="Range start YYYY-MM-DD")
    p.add_argument("--end-date", default="", help="Range end YYYY-MM-DD (defaults to start-date)")
    p.add_argument("--config", default=DEFAULT_PRESET, help="Preset JSON config path")
    p.add_argument("--out-dir", default="output/daily_sim", help="Isolated local simulation output & cache dir")
    # Universe & data controls
    p.add_argument("--symbols", default="", help="Optional comma-separated symbol subset")
    p.add_argument("--universe-source", choices=["fno", "fno_n100", "ec2_s3"], default=None)
    p.add_argument("--warmup-mode", choices=["30m_5m", "full_5m"], default="30m_5m")
    p.add_argument("--warmup-days", type=int, default=None)
    p.add_argument("--warmup-30m-days", type=int, default=None)
    p.add_argument("--warmup-5m-days", type=int, default=None)
    p.add_argument("--refresh-1m", action="store_true", default=False, help="Force re-download of 1m bars from Kite")
    p.add_argument("--offline", action="store_true", default=False, help="Skip Kite API login/download; use local cache only")
    # Explicit overrides for every strategy/execution rule (`AGENTS.md` Rule 1)
    p.add_argument("--capital", type=float, default=None)
    p.add_argument("--leverage", type=float, default=None)
    p.add_argument("--use-kite-dynamic-leverage", action=argparse.BooleanOptionalAction, default=None)
    p.add_argument("--sizing-mode", choices=["full", "risk1"], default=None)
    p.add_argument("--risk-pct", type=float, default=None)
    p.add_argument("--max-concurrent", type=int, default=None)
    p.add_argument("--compound-yearly", action=argparse.BooleanOptionalAction, default=None)
    p.add_argument("--bof-rule", choices=["custom_retest", "pdf_strict"], default=None)
    p.add_argument("--variant", default=None)
    p.add_argument("--side", choices=["ALL", "LONG", "SHORT"], default=None)
    p.add_argument("--require-2h", action=argparse.BooleanOptionalAction, default=None)
    p.add_argument("--entry-offset-pct", type=float, default=None)
    p.add_argument("--entry-vrz-min-pct", type=float, default=None)
    p.add_argument("--entry-vrz-max-pct", type=float, default=None)
    p.add_argument("--sl-anchor", choices=["bo", "vrz"], default=None)
    p.add_argument("--sl-pct", type=float, default=None)
    p.add_argument("--pdf-sl-mode", choices=["extreme", "anchor_pct"], default=None)
    p.add_argument("--pdf-max-bem-pct", type=float, default=None)
    p.add_argument("--pdf-max-bof-per-level", type=int, default=None)
    p.add_argument("--pdf-check-entry-bar-exit", action=argparse.BooleanOptionalAction, default=None)
    p.add_argument("--target-mode", choices=["fixed_or_r", "swing_prev"], default=None)
    p.add_argument("--target-swing-min-pct", type=float, default=None)
    p.add_argument("--target-swing-max-pct", type=float, default=None)
    p.add_argument("--fixed-target-pct", type=float, default=None)
    p.add_argument("--reward-r", type=float, default=None)
    p.add_argument("--min-risk-pct", type=float, default=None)
    p.add_argument("--min-trend-control", type=float, default=None)
    p.add_argument("--min-breakout-speed", type=float, default=None)
    p.add_argument("--max-breakout-speed", type=float, default=None)
    p.add_argument("--min-ext-ratio", type=float, default=None)
    p.add_argument("--max-pullback-pct", type=float, default=None)
    p.add_argument("--start-time", default=None)
    p.add_argument("--cutoff-time", default=None)
    p.add_argument("--eod-time", default=None)
    p.add_argument("--max-wait-mins", type=int, default=None)
    p.add_argument("--max-trades-per-symbol-per-day", type=int, default=None)
    # Charges, consistency & reporting controls
    p.add_argument("--use-kite-charges", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--reset-bof-counts-daily", action=argparse.BooleanOptionalAction, default=False)
    p.add_argument("--compare-ec2", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--seed-warmup-from-s3", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--check-backtest-consistency", action=argparse.BooleanOptionalAction, default=False)
    p.add_argument("--charts", action="store_true", default=False, help="Generate TradingView HTML trade charts")
    p.add_argument("--run-name", default="", help="Unique execution folder name under output/daily_sim/executions/")
    p.add_argument("--generate-charts-for", default="", help="Independently generate charts for an existing execution name")
    p.add_argument("--quiet-events", action="store_true", default=False, help="Suppress per-signal BAND WATCH / EXIT logs")
    p.add_argument("--progress-interval-sec", type=float, default=30.0, help="Print progress update every N seconds (0 = off)")
    return p


def _apply_cli_overrides(cfg: LiveEngineConfig, args: argparse.Namespace) -> LiveEngineConfig:
    override_fields = (
        "capital", "leverage", "use_kite_dynamic_leverage", "sizing_mode", "risk_pct",
        "max_concurrent", "compound_yearly", "bof_rule", "variant", "side", "require_2h",
        "entry_offset_pct", "entry_vrz_min_pct", "entry_vrz_max_pct", "sl_anchor", "sl_pct",
        "pdf_sl_mode", "pdf_max_bem_pct", "pdf_max_bof_per_level", "pdf_check_entry_bar_exit",
        "target_mode", "target_swing_min_pct", "target_swing_max_pct", "fixed_target_pct", "reward_r", "min_risk_pct", "min_trend_control",
        "min_breakout_speed", "max_breakout_speed", "min_ext_ratio", "max_pullback_pct",
        "start_time", "cutoff_time", "eod_time", "max_wait_mins", "max_trades_per_symbol_per_day", "warmup_days", "warmup_30m_days", "warmup_5m_days",
    )
    for f in override_fields:
        val = getattr(args, f, None)
        if val is not None:
            setattr(cfg, f, val)
    if args.universe_source is not None and args.universe_source != "ec2_s3":
        cfg.universe_source = args.universe_source
    return cfg


def generate_charts_for_execution(exec_name: str, out_dir: Path, offline: bool = False) -> list[Path]:
    """Independently generate TradingView HTML charts for all TAKEN trades in a saved execution."""
    clean_name = _sanitize_run_name(exec_name)
    exec_dir = out_dir / "executions" / clean_name
    meta_p = exec_dir / "run_meta.json"
    csv_p = exec_dir / "sim_trades.csv"
    if not meta_p.exists():
        raise SystemExit(f"Execution '{clean_name}' not found at {exec_dir}")
    if not csv_p.exists():
        print(f"[Charts] Execution '{clean_name}' has 0 trades (no sim_trades.csv).", flush=True)
        return []

    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    cfg = LiveEngineConfig(**{k: v for k, v in meta.get("config", {}).items() if k in LiveEngineConfig.__dataclass_fields__})
    rows = list(csv.DictReader(open(csv_p, encoding="utf-8")))
    taken_rows = [r for r in rows if r.get("slot_status") == "TAKEN"]
    if not taken_rows:
        print(f"[Charts] Execution '{clean_name}' has 0 TAKEN trades.", flush=True)
        return []

    instruments = load_cached_fno_universe(out_dir) or load_cached_fno_universe(cfg.live_state_dir)
    inst_by_sym = {x.symbol: x for x in instruments}
    client: KiteRateLimitedClient | None = None
    if not offline:
        try:
            bridge = OpenAlgoKiteBridge(
                openalgo_dir=cfg.openalgo_dir, env_path=cfg.openalgo_env_path,
                db_path=cfg.openalgo_db_path, username=cfg.kite_username,
            )
            ak, at = bridge.ensure_active_credentials(cfg.kite_api_key, cfg.kite_access_token, auto_login=cfg.kite_auto_login)
            client = KiteRateLimitedClient(ak, at, min_interval_sec=cfg.hist_rate_limit_sec)
        except Exception as exc:
            print(f"[Charts] Kite auth unavailable ({exc}); using local cache only.", flush=True)

    feed = DailyKite1mFeed(
        cfg=cfg, instruments=instruments, client=client, out_dir=out_dir,
        warmup_mode=meta.get("warmup_mode", "30m_5m"), refresh_1m=False,
        fallback_replay_dir=Path(cfg.live_state_dir) / "cache_1m_replay",
    )
    charts_dir = exec_dir / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)
    generated: list[Path] = []
    print(f"[Charts] Generating charts for '{clean_name}' ({len(taken_rows)} taken trade(s))...", flush=True)

    for idx, r in enumerate(taken_rows, start=1):
        sym = r["symbol"]
        td = date.fromisoformat(r["date"])
        trade_obj = CompletedTrade(
            symbol=sym, date=r["date"], bo_time=r["bo_time"], fail_time=r["fail_time"], conf_time=r["conf_time"],
            side=r["side"], vrz=float(r["vrz"]), entry=float(r["entry"]), sl=float(r["sl"]), tgt=float(r["tgt"]),
            in_time=r["in_time"], out_time=r["out_time"], exit_px=float(r["exit_px"]), qty=int(r["qty"]),
            outcome=r["outcome"], slot_status=r["slot_status"], skip_reason=r.get("skip_reason", ""),
            r_val=float(r["r_val"]), gross=float(r["gross"]), fric=float(r["fric"]), net=float(r["net"]),
            rel_mom=float(r["rel_mom"]), ctrl_ratio=float(r["ctrl_ratio"]), ext_ratio=float(r["ext_ratio"]),
            last_pb=float(r["last_pb"]), priority_score=float(r.get("priority_score", 1.0)),
            tr2=r.get("tr2", ""), tr5=r.get("tr5", ""), tr6=r.get("tr6", ""), trend_label=r.get("trend_label", ""),
            b1_high=float(r.get("b1_high", 0.0)), b1_low=float(r.get("b1_low", 0.0)),
            max_fav_pct=float(r.get("max_fav_pct", 0.0)), min_adv_pct=float(r.get("min_adv_pct", 0.0)),
            max_high_pct=float(r.get("max_high_pct", 0.0)), min_low_pct=float(r.get("min_low_pct", 0.0)),
        )
        safe_in = trade_obj.in_time.replace(":", "")
        expected_p = charts_dir / trade_obj.date / f"{sym}_{safe_in}.html"
        if expected_p.exists():
            generated.append(expected_p)
            continue

        htf_eng = create_htf_engine(cfg.require_2h)
        agg = Candle5mAggregator()
        hist_pairs: list[tuple[Candle, SRState]] = []
        if sym in inst_by_sym:
            bars_30m, bars_5m = feed.load_warmup_30m_and_5m(sym, td)
            for b30 in bars_30m:
                if b30.open > 0 and b30.high > 0 and b30.low > 0 and b30.close > 0:
                    htf_eng.update(Candle(min_idx_to_dt(b30.d_val, b30.m_idx), b30.open, b30.high, b30.low, b30.close, b30.volume))
            for b in bars_5m:
                if b.d_val < td:
                    c5 = agg.push_1m(b.d_val, b.m_idx, b.open, b.high, b.low, b.close, b.volume)
                    if c5 is not None:
                        st_tmp = htf_eng.update(c5)
                        hist_pairs.append((c5, st_tmp))
            ce = agg.flush()
            if ce is not None:
                st_tmp = htf_eng.update(ce)
                hist_pairs.append((ce, st_tmp))

        day_df = feed.ensure_day_1m_data([sym], td)
        day_1m: list[Bar1m] = []
        if not day_df.empty:
            sub = day_df[day_df["symbol"] == sym].sort_values("m_idx")
            for row_b in sub.itertuples(index=False):
                mi = int(row_b.m_idx)
                b1m = Bar1m(sym, td, mi, min_idx_to_hhmm(mi), float(row_b.open), float(row_b.high), float(row_b.low), float(row_b.close), float(row_b.volume))
                day_1m.append(b1m)
                c5 = agg.push_1m(td, mi, b1m.open, b1m.high, b1m.low, b1m.close, b1m.volume)
                if c5 is not None:
                    st_tmp = htf_eng.update(c5)
                    hist_pairs.append((c5, st_tmp))
            ce = agg.flush()
            if ce is not None:
                st_tmp = htf_eng.update(ce)
                hist_pairs.append((ce, st_tmp))

        cp = build_eod_trade_chart(trade_obj, hist_pairs, day_1m, charts_dir, cfg)
        if cp is not None:
            generated.append(cp)
            print(f"  [{idx}/{len(taken_rows)}] Saved chart -> {cp}", flush=True)
    return generated


def main() -> None:
    args = build_arg_parser().parse_args()
    if args.generate_charts_for:
        out_dir = ROOT / args.out_dir if not Path(args.out_dir).is_absolute() else Path(args.out_dir)
        generate_charts_for_execution(args.generate_charts_for, out_dir, offline=args.offline)
        return
    run_simulation(args)


def run_simulation(args: argparse.Namespace, ram_holder: dict | None = None) -> None:
    start_d, end_d = _parse_date_range(args)

    cfg_path = ROOT / args.config if not Path(args.config).is_absolute() else Path(args.config)
    cfg = LiveEngineConfig.from_json(cfg_path)
    cfg = _apply_cli_overrides(cfg, args)
    out_dir = ROOT / args.out_dir if not Path(args.out_dir).is_absolute() else Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    tag = start_d.isoformat() if start_d == end_d else f"{start_d.isoformat()}_to_{end_d.isoformat()}"
    raw_run_name = args.run_name.strip() if args.run_name.strip() else f"sim_{tag}_{datetime.now(IST).strftime('%Y%m%d_%H%M%S')}"
    run_name = _sanitize_run_name(raw_run_name)
    exec_dir = out_dir / "executions" / run_name
    if exec_dir.exists():
        raise SystemExit(f"Execution name '{run_name}' already exists at {exec_dir}. Please choose a unique name.")

    if args.seed_warmup_from_s3 and not args.offline:
        _seed_warmup_from_s3_if_needed(cfg, out_dir)

    # Resolve FnO + Nifty 100 universe
    instruments: list[FnOInstrument] = []
    if args.universe_source == "ec2_s3":
        instruments = _fetch_ec2_universe_for_date(cfg, end_d)
    if not instruments and not args.offline:
        try:
            instruments = fetch_live_fno_universe(
                out_dir,
                cfg.fno_instruments_url,
                cfg.nse_instruments_url,
                save_date=end_d,
                include_nifty100=(cfg.universe_source == "fno_n100"),
                nifty100_url=cfg.nifty100_csv_url,
            )
        except Exception:
            instruments = []
    if not instruments:
        instruments = load_cached_fno_universe(out_dir) or load_cached_fno_universe(cfg.live_state_dir)
    if not instruments:
        raise SystemExit("Unable to load FnO + Nifty 100 universe (live or cached).")

    if args.symbols.strip():
        want = {s.strip().upper() for s in args.symbols.split(",") if s.strip()}
        instruments = [x for x in instruments if x.symbol in want]
    symbols = [x.symbol for x in instruments]

    # Authenticate Kite Historical API unless offline
    bridge: OpenAlgoKiteBridge | None = None
    client: KiteRateLimitedClient | None = None
    if not args.offline:
        bridge = OpenAlgoKiteBridge(
            openalgo_dir=cfg.openalgo_dir,
            env_path=cfg.openalgo_env_path,
            db_path=cfg.openalgo_db_path,
            username=cfg.kite_username,
        )
        ak, at = bridge.ensure_active_credentials(
            cfg.kite_api_key, cfg.kite_access_token, auto_login=cfg.kite_auto_login
        )
        client = KiteRateLimitedClient(ak, at, min_interval_sec=cfg.hist_rate_limit_sec)

    print(
        f"[DailySim] Range={start_d}..{end_d} | Universe={cfg.universe_source} ({len(symbols)} stocks) | "
        f"Rule={cfg.bof_rule} {cfg.side} {cfg.reward_r}R Band={cfg.entry_vrz_min_pct*100:.2f}%-{cfg.entry_vrz_max_pct*100:.2f}% | "
        f"StartCapital=Rs.{cfg.capital:,.2f} | Warmup={args.warmup_mode}",
        flush=True,
    )

    base_feed = DailyKite1mFeed(
        cfg=cfg,
        instruments=instruments,
        client=client,
        out_dir=out_dir,
        warmup_mode=args.warmup_mode,
        refresh_1m=args.refresh_1m,
        fallback_replay_dir=Path(cfg.live_state_dir) / "cache_1m_replay",
    )
    if ram_holder is not None:
        ram_key = (start_d.isoformat(), end_d.isoformat(), cfg.universe_source, args.warmup_mode, cfg.require_2h, tuple(symbols))
        was_hit = ram_holder.get("key") == ram_key and not args.refresh_1m
        feed: DailyKite1mFeed = RamPinnedFeed(base_feed, ram_holder, ram_key)
        if was_hit:
            print(f"  [RAM Cache] Reusing pinned in-memory data for {start_d}..{end_d} ({len(symbols)} stocks)", flush=True)
    else:
        feed = base_feed
    is_long_range = (end_d - start_d).days >= 365
    quiet_events = args.quiet_events or is_long_range
    use_kite_charges = (args.use_kite_charges and not args.offline and not is_long_range)
    if is_long_range:
        print(f"  [LongRange >=1Y] Quiet per-trade logs enabled; outputting Month-by-Month summary (compound_yearly={cfg.compound_yearly}, fast local friction).", flush=True)

    eng = DailySimulatorEngine(
        cfg=cfg,
        feed=feed,
        bridge=bridge,
        use_kite_charges=use_kite_charges,
        reset_bof_counts_daily=args.reset_bof_counts_daily,
        record_charts=(args.charts and not is_long_range),
        verbose_events=not quiet_events,
        progress_interval_sec=args.progress_interval_sec,
        total_cal_days=(end_d - start_d).days + 1,
        sim_start_date=start_d,
    )

    t0 = time_mod.time()
    trades = eng.run(symbols, start_d, end_d)
    elapsed = time_mod.time() - t0
    taken = [t for t in trades if t.slot_status == "TAKEN"]
    skipped = [t for t in trades if t.slot_status == "SKIPPED"]
    wins = sum(1 for t in taken if t.net > 0)
    r_sum = sum(t.r_val for t in taken)
    gross_sum = sum(t.gross for t in taken)
    fric_sum = sum(t.fric for t in taken)
    net_sum = sum(t.net for t in taken)
    monthly_log = _build_monthly_log(taken, eng.daily_equity_log)

    print(f"\n=== LOCAL DAILY SIMULATION SUMMARY ({elapsed:.1f}s) ===", flush=True)
    print(
        f"Taken={len(taken)} | Skipped(Conc)={len(skipped)} | Wins={wins} ({wins/max(1,len(taken))*100:.1f}%) | "
        f"SumR={r_sum:+.2f}R | Gross=Rs.{gross_sum:,.2f} | Friction=Rs.{fric_sum:,.2f} | "
        f"Net=Rs.{net_sum:,.2f} | EndEquity=Rs.{cfg.capital:,.2f}",
        flush=True,
    )
    if is_long_range:
        print("  --- Month-by-Month Summary ---", flush=True)
        for m in monthly_log:
            wr = m["wins"] / max(1, m["taken"]) * 100.0
            print(
                f"  {m['month']}: Start=Rs.{m['start_equity']:,.2f} | Taken={m['taken']:3d} | "
                f"Wins={m['wins']:3d} ({wr:5.1f}%) | R={m['r_sum']:+6.2f}R | "
                f"Net=Rs.{m['net']:10,.2f} | End=Rs.{m['end_equity']:,.2f}",
                flush=True,
            )
    else:
        for d_row in eng.daily_equity_log:
            print(
                f"  {d_row['date']}: Start=Rs.{d_row['start_equity']:,.2f} | Taken={d_row['taken']} | "
                f"Skipped={d_row['skipped']} | Net=Rs.{d_row['net']:,.2f} | End=Rs.{d_row['end_equity']:,.2f}",
                flush=True,
            )

    consistency_msg = ""
    if args.check_backtest_consistency:
        ok, consistency_msg = _run_parallel_backtest_consistency_check(cfg, feed, symbols, start_d, end_d, taken)
        print(f"\n=== BACKTEST ENGINE CONSISTENCY (`live_engine/engine.py`) ===\n  {consistency_msg}", flush=True)

    parity = {"status": "SKIPPED", "reason": "--no-compare-ec2", "pairs": []}
    if args.compare_ec2:
        sym_f = {s.upper() for s in symbols} if args.symbols.strip() else None
        ec2_rows, ec2_state, ec2_err = _fetch_ec2_s3_comparison(cfg, start_d, end_d, sym_filter=sym_f)
        parity = _print_and_build_parity_report(taken, ec2_rows, ec2_state, ec2_err, start_d, end_d)

    exec_dir.mkdir(parents=True, exist_ok=True)
    csv_path = exec_dir / "sim_trades.csv"
    if trades:
        fields = list(asdict(trades[0]).keys())
        with open(csv_path, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=fields)
            w.writeheader()
            for t in trades:
                w.writerow(asdict(t))
        print(f"\nSaved {len(trades)} trade row(s) -> {csv_path}", flush=True)
    else:
        print(f"\n0 trades in range {start_d}..{end_d} (no trade CSV rows written).", flush=True)

    if not quiet_events:
        annotate_band_watches(eng.band_watches, trades, eng.day_1m_bars, cfg)
    param_rows_data = _human_readable_params(cfg, args, start_d, end_d, len(symbols), run_name, quiet_events, use_kite_charges)
    html_path = exec_dir / "sim_report.html"
    _write_html_report(
        html_path, cfg, start_d, end_d, len(symbols), taken, eng.daily_equity_log,
        monthly_log, eng.band_watches, parity, consistency_msg,
        param_rows_data=param_rows_data, run_name=run_name, is_long_range=is_long_range,
    )
    meta_payload = {
        "run_name": run_name,
        "created_at_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "start_date": start_d.isoformat(),
        "end_date": end_d.isoformat(),
        "universe_count": len(symbols),
        "warmup_mode": args.warmup_mode,
        "taken": len(taken),
        "wins": wins,
        "r_sum": round(r_sum, 2),
        "net": round(net_sum, 2),
        "end_equity": round(cfg.capital, 2),
        "params_human": param_rows_data,
        "config": cfg.to_dict(),
    }
    (exec_dir / "run_meta.json").write_text(json.dumps(meta_payload, indent=2), encoding="utf-8")
    print(f"Saved HTML report -> {html_path}", flush=True)

    if args.charts and taken:
        charts_dir = exec_dir / "charts"
        for t in taken:
            td = date.fromisoformat(t.date)
            cp = build_eod_trade_chart(
                t,
                eng.history_5m_states.get(t.symbol, []),
                eng.day_1m_bars.get((t.symbol, td), []),
                charts_dir,
                cfg,
            )
            if cp is not None:
                print(f"Saved chart -> {cp}", flush=True)


if __name__ == "__main__":
    main()
