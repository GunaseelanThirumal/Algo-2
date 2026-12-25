"""Kite Connect Live Data/Order Client & 1-Minute Kite Feed Simulator."""

from __future__ import annotations

import csv
import time as time_mod
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterator
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from live_engine.config import LiveEngineConfig
from live_engine.indicators import min_idx_to_hhmm

IST = ZoneInfo("Asia/Kolkata")
KITE_API_BASE = "https://api.kite.trade"


@dataclass(frozen=True, slots=True)
class Bar1m:
    symbol: str
    d_val: date
    m_idx: int
    hhmm: str
    open: float
    high: float
    low: float
    close: float
    volume: float


class MarketDataFeed:
    """Common interface shared by KiteLiveClient and KiteFeedSimulator."""

    def load_warmup_1m(self, symbols: list[str], end_before: date, warmup_days: int = 20) -> dict[str, dict[date, list[Bar1m]]]:
        raise NotImplementedError

    def iter_minute_ticks(self, symbols: list[str], start_date: date, end_date: date) -> Iterator[tuple[date, int, str, dict[str, Bar1m]]]:
        raise NotImplementedError

    def place_order(self, symbol: str, transaction_type: str, qty: int, order_type: str = "MARKET", price: float | None = None, tag: str = "BOF30M") -> str:
        raise NotImplementedError


class KiteLiveClient(MarketDataFeed):
    """Zerodha Kite Connect v3 live client (1m historical warmup, 1m live bar polling, MIS order execution)."""

    def __init__(self, cfg: LiveEngineConfig) -> None:
        self.cfg = cfg
        self.api_key = cfg.kite_api_key
        self.access_token = cfg.kite_access_token
        self.token_map: dict[str, int] = self._load_instrument_tokens(cfg.kite_instruments_csv)
        self._session = requests.Session()
        if self.api_key and self.access_token:
            self._session.headers.update({
                "X-Kite-Version": "3",
                "Authorization": f"token {self.api_key}:{self.access_token}",
            })

    @staticmethod
    def _load_instrument_tokens(csv_path: str) -> dict[str, int]:
        out: dict[str, int] = {}
        p = Path(csv_path)
        if not p.exists():
            return out
        with open(p, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                exch = (row.get("exchange") or "").strip().upper()
                seg = (row.get("segment") or "").strip().upper()
                sym = (row.get("tradingsymbol") or "").strip().upper()
                tok = row.get("instrument_token")
                if sym and tok and (exch == "NSE" or seg == "NSE"):
                    try:
                        out[sym] = int(tok)
                    except ValueError:
                        pass
        return out

    def _require_auth(self) -> None:
        if not self.api_key or not self.access_token:
            raise RuntimeError("Kite API key and access token are required for KiteLiveClient.")

    def fetch_historical_1m(self, sym: str, dt_from: datetime, dt_to: datetime) -> list[Bar1m]:
        """Fetch completed 1m candles from Kite Connect Historical API."""
        self._require_auth()
        tok = self.token_map.get(sym)
        if tok is None:
            raise KeyError(f"Instrument token not found for NSE symbol: {sym}")
        url = f"{KITE_API_BASE}/instruments/historical/{tok}/minute"
        params = {
            "from": dt_from.strftime("%Y-%m-%d %H:%M:%S"),
            "to": dt_to.strftime("%Y-%m-%d %H:%M:%S"),
            "continuous": 0,
            "oi": 0,
        }
        resp = self._session.get(url, params=params, timeout=10)
        resp.raise_for_status()
        candles = resp.json().get("data", {}).get("candles", [])
        out: list[Bar1m] = []
        for c in candles:
            ts = datetime.fromisoformat(c[0])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=IST)
            else:
                ts = ts.astimezone(IST)
            m_idx = (ts.hour * 60 + ts.minute) - (9 * 60 + 15)
            if 0 <= m_idx < 375:
                out.append(Bar1m(sym, ts.date(), m_idx, min_idx_to_hhmm(m_idx), float(c[1]), float(c[2]), float(c[3]), float(c[4]), float(c[5])))
        return out

    def load_warmup_1m(self, symbols: list[str], end_before: date, warmup_days: int = 20) -> dict[str, dict[date, list[Bar1m]]]:
        """Fetch prior warmup calendar days (~warmup_days*1.6 calendar days) of 1m bars from Kite."""
        dt_to = datetime(end_before.year, end_before.month, end_before.day, 9, 14, 0, tzinfo=IST)
        dt_from = dt_to - timedelta(days=int(warmup_days * 1.8) + 5)
        res: dict[str, dict[date, list[Bar1m]]] = defaultdict(lambda: defaultdict(list))
        for sym in symbols:
            bars = self.fetch_historical_1m(sym, dt_from, dt_to)
            for b in bars:
                if b.d_val < end_before:
                    res[sym][b.d_val].append(b)
            time_mod.sleep(0.35)  # Respect Kite 3 req/sec rate limit
        return res

    def iter_minute_ticks(self, symbols: list[str], start_date: date, end_date: date) -> Iterator[tuple[date, int, str, dict[str, Bar1m]]]:
        """Poll Kite every 1 minute for the latest completed 1m candle across all symbols."""
        self._require_auth()
        last_emitted_m = -1
        while True:
            now = datetime.now(IST)
            if now.date() > end_date or (now.hour > 15 or (now.hour == 15 and now.minute >= 31)):
                break
            cur_m_idx = (now.hour * 60 + now.minute) - (9 * 60 + 15) - 1  # Last completed 1m candle
            if cur_m_idx >= 0 and cur_m_idx > last_emitted_m and cur_m_idx < 375:
                d_val = now.date()
                hhmm = min_idx_to_hhmm(cur_m_idx)
                bar_dt = datetime(d_val.year, d_val.month, d_val.day, int(hhmm[:2]), int(hhmm[3:]), 0, tzinfo=IST)
                tick: dict[str, Bar1m] = {}
                for sym in symbols:
                    try:
                        bars = self.fetch_historical_1m(sym, bar_dt - timedelta(minutes=1), bar_dt)
                        for b in bars:
                            if b.d_val == d_val and b.m_idx == cur_m_idx:
                                tick[sym] = b
                    except Exception:
                        continue
                    time_mod.sleep(0.35)
                last_emitted_m = cur_m_idx
                yield d_val, cur_m_idx, hhmm, tick
            time_mod.sleep(self.cfg.poll_interval_sec)

    def place_order(self, symbol: str, transaction_type: str, qty: int, order_type: str = "MARKET", price: float | None = None, tag: str = "BOF30M") -> str:
        if self.cfg.mode != "live" or not self.cfg.confirm_live:
            return f"PAPER-{symbol}-{transaction_type}-{qty}"
        self._require_auth()
        payload = {
            "tradingsymbol": symbol,
            "exchange": "NSE",
            "transaction_type": transaction_type,
            "order_type": order_type,
            "quantity": qty,
            "product": "MIS",
            "validity": "DAY",
            "tag": tag,
        }
        if price is not None and order_type == "LIMIT":
            payload["price"] = round(price, 2)
        resp = self._session.post(f"{KITE_API_BASE}/orders/regular", data=payload, timeout=10)
        resp.raise_for_status()
        return str(resp.json().get("data", {}).get("order_id", ""))


class KiteFeedSimulator(MarketDataFeed):
    """Acts identically to KiteLiveClient, streaming 1m bars chronologically from local m1 parquet files."""

    def __init__(self, cfg: LiveEngineConfig) -> None:
        self.cfg = cfg
        self.m1_dir = Path(cfg.m1_dir)

    def _load_range_compact(
        self, symbols: list[str], year: int, min_date: date, max_date: date
    ) -> tuple[dict[tuple[str, date], dict[int, tuple[float, float, float, float, float]]], list[date]]:
        pq = self.m1_dir / f"m1_bars_{year}.parquet"
        if not pq.exists():
            return {}, []
        df = pd.read_parquet(
            pq,
            columns=["symbol", "dt", "minute_idx", "open", "high", "low", "close", "volume"],
            filters=[("symbol", "in", sorted(set(symbols))), ("dt", ">=", min_date), ("dt", "<=", max_date)],
        )
        if df.empty:
            return {}, []

        cache: dict[tuple[str, date], dict[int, tuple[float, float, float, float, float]]] = {}
        dates_set: set[date] = set()
        for (sym, d_val), grp in df.groupby(["symbol", "dt"], sort=False):
            day_map: dict[int, tuple[float, float, float, float, float]] = {}
            for m, o, h, l, c, v in zip(grp["minute_idx"], grp["open"], grp["high"], grp["low"], grp["close"], grp["volume"]):
                mi = int(m)
                if 0 <= mi < 375 and o > 0 and h > 0 and l > 0 and c > 0:
                    day_map[mi] = (float(o), float(h), float(l), float(c), float(v))
            if day_map:
                cache[(sym, d_val)] = day_map
                dates_set.add(d_val)
        return cache, sorted(dates_set)

    def load_warmup_1m(self, symbols: list[str], end_before: date, warmup_days: int = 20) -> dict[str, dict[date, list[Bar1m]]]:
        min_warm = end_before - timedelta(days=int(warmup_days * 2.2) + 10)
        end_warm = end_before - timedelta(days=1)
        years = sorted({min_warm.year, end_warm.year})
        res: dict[str, dict[date, list[Bar1m]]] = defaultdict(lambda: defaultdict(list))
        all_cache: dict[tuple[str, date], dict[int, tuple[float, float, float, float, float]]] = {}
        all_dates: list[date] = []
        for y in years:
            y_lo = max(min_warm, date(y, 1, 1))
            y_hi = min(end_warm, date(y, 12, 31))
            if y_lo <= y_hi:
                c, ds = self._load_range_compact(symbols, y, y_lo, y_hi)
                all_cache.update(c)
                all_dates.extend(ds)
        warm_dates = sorted(set(all_dates))[-max(warmup_days + 10, 35):]
        for d_val in warm_dates:
            for sym in symbols:
                dm = all_cache.get((sym, d_val))
                if dm:
                    res[sym][d_val] = [
                        Bar1m(sym, d_val, mi, min_idx_to_hhmm(mi), *dm[mi]) for mi in sorted(dm.keys())
                    ]
        return res

    def iter_minute_ticks(self, symbols: list[str], start_date: date, end_date: date) -> Iterator[tuple[date, int, str, dict[str, Bar1m]]]:
        # Load 6-month chunks per year to minimize parquet I/O while keeping RAM bounded
        chunks: list[tuple[int, date, date]] = []
        for yr in range(start_date.year, end_date.year + 1):
            for c_lo, c_hi in [(date(yr, 1, 1), date(yr, 6, 30)), (date(yr, 7, 1), date(yr, 12, 31))]:
                lo = max(start_date, c_lo)
                hi = min(end_date, c_hi)
                if lo <= hi:
                    chunks.append((yr, lo, hi))
        for yr, lo, hi in chunks:
            cache, trading_days = self._load_range_compact(symbols, yr, lo, hi)
            # Re-index by (d_val, m_idx) once per chunk instead of 375*285 misses/day
            by_day_min: dict[date, list[dict[str, Bar1m]]] = {}
            hhmm_lut = [min_idx_to_hhmm(m) for m in range(375)]
            for d_val in trading_days:
                by_day_min[d_val] = [{} for _ in range(375)]
            for (sym, d_val), dm in cache.items():
                buckets = by_day_min[d_val]
                for mi, (o, h, l, c, v) in dm.items():
                    buckets[mi][sym] = Bar1m(sym, d_val, mi, hhmm_lut[mi], o, h, l, c, v)
            cache.clear()
            for d_val in trading_days:
                buckets = by_day_min[d_val]
                for m_idx in range(375):
                    tick = buckets[m_idx]
                    if tick:
                        yield d_val, m_idx, hhmm_lut[m_idx], tick
                del by_day_min[d_val]

    def place_order(self, symbol: str, transaction_type: str, qty: int, order_type: str = "MARKET", price: float | None = None, tag: str = "BOF30M") -> str:
        return f"SIM-{symbol}-{transaction_type}-{qty}"
