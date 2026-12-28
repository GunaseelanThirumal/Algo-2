"""Rate-Limit-Safe Kite Connect Real-Time WebSocket + Batch Quote + Historical Feed.

Zero Yahoo Finance usage:
- Historical warmup (`5minute`, incremental parquet cache) paced at <= 2.8 req/s (`hist_rate_limit_sec=0.36`).
- Real-time trading stream via OpenAlgo `ZerodhaWebSocket` (`wss://ws.kite.trade`, 1 socket for ~218 FnO tokens).
- Automatic batch `GET /quote` fallback (all ~218 NSE symbols in 1 HTTP call, well below Kite's 500-instrument limit).
"""

from __future__ import annotations

import threading
import time as time_mod
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterator
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from live_engine.config import LiveEngineConfig
from paper_trading.core.fno_universe import FnOInstrument
from live_engine.indicators import min_idx_to_hhmm
from live_engine.kite_feed import Bar1m, KITE_API_BASE, MarketDataFeed
from paper_trading.core.openalgo_kite_bridge import OpenAlgoKiteBridge

IST = ZoneInfo("Asia/Kolkata")


class KiteRateLimitedClient:
    """Kite Connect v3 HTTP client with strict rate-limit pacing and 429 retry."""

    def __init__(self, api_key: str, access_token: str, min_interval_sec: float = 0.36) -> None:
        self.api_key = api_key
        self.access_token = access_token
        self.min_interval_sec = max(0.34, float(min_interval_sec))
        self._lock = threading.Lock()
        self._last_req_ts = 0.0
        self._session = requests.Session()
        self._session.headers.update({
            "X-Kite-Version": "3",
            "Authorization": f"token {api_key}:{access_token}",
        })

    def _pace(self) -> None:
        with self._lock:
            elapsed = time_mod.monotonic() - self._last_req_ts
            if elapsed < self.min_interval_sec:
                time_mod.sleep(self.min_interval_sec - elapsed)
            self._last_req_ts = time_mod.monotonic()

    def _get_json(self, url: str, params: list[tuple[str, str]] | dict | None = None, retries: int = 4) -> dict:
        for attempt in range(retries):
            self._pace()
            try:
                resp = self._session.get(url, params=params, timeout=15)
                if resp.status_code == 429:
                    time_mod.sleep(1.2 * (attempt + 1))
                    continue
                if resp.status_code >= 500 and attempt + 1 < retries:
                    time_mod.sleep(1.0 * (attempt + 1))
                    continue
                resp.raise_for_status()
                return resp.json()
            except requests.RequestException:
                if attempt + 1 == retries:
                    raise
                time_mod.sleep(1.0 * (attempt + 1))
        return {}

    def fetch_candles(
        self, sym: str, token: int, interval: str, dt_from: datetime, dt_to: datetime
    ) -> list[Bar1m]:
        """Fetch completed `minute` or `5minute` bars cleanly in IST."""
        url = f"{KITE_API_BASE}/instruments/historical/{token}/{interval}"
        params = {
            "from": dt_from.strftime("%Y-%m-%d %H:%M:%S"),
            "to": dt_to.strftime("%Y-%m-%d %H:%M:%S"),
            "continuous": 0,
            "oi": 0,
        }
        payload = self._get_json(url, params=params)
        raw = payload.get("data", {}).get("candles", [])
        out: list[Bar1m] = []
        for c in raw:
            ts = datetime.fromisoformat(c[0])
            ts = ts.replace(tzinfo=IST) if ts.tzinfo is None else ts.astimezone(IST)
            m_idx = (ts.hour * 60 + ts.minute) - (9 * 60 + 15)
            if 0 <= m_idx < 375 and float(c[4]) > 0:
                out.append(
                    Bar1m(
                        symbol=sym,
                        d_val=ts.date(),
                        m_idx=m_idx,
                        hhmm=min_idx_to_hhmm(m_idx),
                        open=float(c[1]),
                        high=float(c[2]),
                        low=float(c[3]),
                        close=float(c[4]),
                        volume=float(c[5]),
                    )
                )
        return out

    def fetch_batch_quotes(self, symbols: list[str], chunk_size: int = 450) -> dict[str, dict]:
        """Fetch live quotes for up to 500 NSE equities in 1 single API call per chunk."""
        out: dict[str, dict] = {}
        for i in range(0, len(symbols), chunk_size):
            batch = symbols[i : i + chunk_size]
            params = [("i", f"NSE:{s}") for s in batch]
            payload = self._get_json(f"{KITE_API_BASE}/quote", params=params)
            data = payload.get("data", {})
            for key, val in data.items():
                sym = key.split(":", 1)[-1].upper()
                out[sym] = val
        return out

    def fetch_order_charges(self, order_payload: list[dict]) -> list[dict]:
        """Query official Zerodha Kite Charges API (`POST /charges/orders`) for real order cost cut details."""
        if not order_payload:
            return []
        self._pace()
        resp = self._session.post(f"{KITE_API_BASE}/charges/orders", json=order_payload, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        if data.get("status") != "success":
            raise RuntimeError(f"Kite /charges/orders failed: {data}")
        return data.get("data", [])

    def fetch_batch_leverages(self, symbols: list[str], chunk_size: int = 50) -> dict[str, float]:
        """Batch query Zerodha Kite `POST /margins/orders` for exact per-stock MIS leverage multipliers."""
        out: dict[str, float] = {}
        for i in range(0, len(symbols), chunk_size):
            batch = [s.strip().upper() for s in symbols[i : i + chunk_size] if s.strip()]
            if not batch:
                continue
            payload = [
                {
                    "exchange": "NSE",
                    "tradingsymbol": s,
                    "transaction_type": "BUY",
                    "variety": "regular",
                    "product": "MIS",
                    "order_type": "MARKET",
                    "quantity": 1,
                    "price": 0,
                }
                for s in batch
            ]
            self._pace()
            resp = self._session.post(f"{KITE_API_BASE}/margins/orders", json=payload, timeout=10)
            resp.raise_for_status()
            for item in resp.json().get("data", []):
                sym = str(item.get("tradingsymbol", "")).upper()
                lev = float(item.get("leverage") or 0.0)
                if sym and lev > 0:
                    out[sym] = round(lev, 2)
        return out


class Kite5mCacheManager:
    """Maintains incremental per-symbol parquet caches (30m for VRZ + recent 5m for swings/speed)."""

    def __init__(self, client: KiteRateLimitedClient, cache_dir: str | Path, interval: str = "5minute", chunk_days: int = 95) -> None:
        self.client = client
        self.cache_dir = Path(cache_dir)
        self.interval = interval
        self.chunk_days = chunk_days
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _sym_path(self, sym: str) -> Path:
        safe = sym.replace("&", "_AND_")
        return self.cache_dir / f"{safe}.parquet"

    def sync_symbol(
        self,
        inst: FnOInstrument,
        end_date_inclusive: date,
        warmup_calendar_days: int = 14,
        start_override: date | None = None,
    ) -> list[Bar1m]:
        """Incrementally fetch missing bars (`5minute` or `30minute`) up to `end_date_inclusive`."""
        p = self._sym_path(inst.symbol)
        existing_df = pd.read_parquet(p) if p.exists() else pd.DataFrame()
        min_keep_d = start_override if start_override is not None else (end_date_inclusive - timedelta(days=warmup_calendar_days))
        min_keep_str = min_keep_d.isoformat()

        last_cached_d: date | None = None
        if not existing_df.empty:
            existing_df = existing_df[existing_df["d_str"] >= min_keep_str]
            if not existing_df.empty:
                last_cached_d = date.fromisoformat(str(existing_df["d_str"].max()))

        target_start = (last_cached_d + timedelta(days=1)) if last_cached_d is not None else min_keep_d
        new_rows: list[dict] = []
        if target_start <= end_date_inclusive:
            cur = target_start
            while cur <= end_date_inclusive:
                chunk_end = min(end_date_inclusive, cur + timedelta(days=self.chunk_days))
                dt_from = datetime(cur.year, cur.month, cur.day, 9, 15, 0, tzinfo=IST)
                dt_to = datetime(chunk_end.year, chunk_end.month, chunk_end.day, 15, 30, 0, tzinfo=IST)
                try:
                    bars = self.client.fetch_candles(inst.symbol, inst.instrument_token, self.interval, dt_from, dt_to)
                    for b in bars:
                        new_rows.append({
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

        if new_rows:
            new_df = pd.DataFrame(new_rows)
            merged = pd.concat([existing_df, new_df], ignore_index=True) if not existing_df.empty else new_df
            merged = merged.drop_duplicates(subset=["d_str", "m_idx"], keep="last").sort_values(["d_str", "m_idx"])
            merged = merged[merged["d_str"] >= min_keep_str]
            merged.to_parquet(p, index=False)
            df_use = merged
        else:
            df_use = existing_df

        if df_use.empty:
            return []
        sub = df_use[(df_use["d_str"] >= min_keep_str) & (df_use["d_str"] <= end_date_inclusive.isoformat())]
        out: list[Bar1m] = []
        for r in sub.itertuples(index=False):
            d_val = date.fromisoformat(r.d_str)
            mi = int(r.m_idx)
            out.append(Bar1m(inst.symbol, d_val, mi, min_idx_to_hhmm(mi), float(r.open), float(r.high), float(r.low), float(r.close), float(r.volume)))
        return out

    def sync_symbol_5m(
        self, inst: FnOInstrument, end_date_inclusive: date, warmup_calendar_days: int = 14
    ) -> list[Bar1m]:
        return self.sync_symbol(inst, end_date_inclusive, warmup_calendar_days=warmup_calendar_days)


def sync_symbol_30m_and_recent_5m(
    inst: FnOInstrument,
    cache_30m: Kite5mCacheManager,
    cache_5m: Kite5mCacheManager,
    end_date_inclusive: date,
    warmup_30m_days: int = 90,
    warmup_5m_days: int = 7,
) -> tuple[list[Bar1m], list[Bar1m]]:
    """Fetch 90d of 30m bars (1 Kite call) for VRZ + last 7 trading days of 5m bars (1 Kite call) for swings/speed."""
    cal_30m = int(warmup_30m_days * 1.55) + 10
    cal_5m = int(warmup_5m_days * 1.7) + 4
    split_5m_start = end_date_inclusive - timedelta(days=cal_5m)
    bars_30m = cache_30m.sync_symbol(inst, split_5m_start - timedelta(days=1), warmup_calendar_days=cal_30m)
    bars_5m = cache_5m.sync_symbol(inst, end_date_inclusive, warmup_calendar_days=cal_5m, start_override=split_5m_start)
    return bars_30m, bars_5m


class KiteRealtimeFeed(MarketDataFeed):
    """Real-time Kite WebSocket + Batch Quote + Incremental 5m Warmup Feed (Zero Yahoo Finance)."""

    def __init__(
        self,
        cfg: LiveEngineConfig,
        instruments: list[FnOInstrument],
        bridge: OpenAlgoKiteBridge | None = None,
    ) -> None:
        self.cfg = cfg
        self.instruments = instruments
        self.inst_by_sym = {x.symbol: x for x in instruments}
        self.sym_by_tok = {x.instrument_token: x.symbol for x in instruments}
        self.bridge = bridge or OpenAlgoKiteBridge(
            openalgo_dir=cfg.openalgo_dir,
            env_path=cfg.openalgo_env_path,
            db_path=cfg.openalgo_db_path,
            username=cfg.kite_username,
        )
        ak, at = self.bridge.ensure_active_credentials(
            cfg.kite_api_key, cfg.kite_access_token, auto_login=cfg.kite_auto_login
        )
        self.api_key = ak
        self.access_token = at
        self.client = KiteRateLimitedClient(ak, at, min_interval_sec=cfg.hist_rate_limit_sec)
        self.cache_mgr = Kite5mCacheManager(self.client, Path(cfg.live_state_dir) / "cache_5m", interval="5minute", chunk_days=95)
        self.cache_30m_mgr = Kite5mCacheManager(self.client, Path(cfg.live_state_dir) / "cache_30m", interval="30minute", chunk_days=190)

        # Thread-safe live 1m bar accumulator: {(date, m_idx): {sym: [o,h,l,c,vol]}}
        self._lock = threading.Lock()
        self._live_bars: dict[tuple[date, int], dict[str, list[float]]] = defaultdict(dict)
        self._last_cum_vol: dict[tuple[str, date], float] = {}
        self._last_ltp: dict[str, float] = {}
        self._last_ws_tick_ts: float = 0.0
        self._ws_client = None
        self.in_backfill: bool = False
        self._on_live_tick: Callable[[str, float, datetime], None] | None = None

    def set_tick_callback(self, cb: Callable[[str, float, datetime], None] | None) -> None:
        """Register sub-second tick callback `(symbol, last_price, timestamp_ist)`."""
        self._on_live_tick = cb

    def load_warmup_1m(
        self, symbols: list[str], end_before: date, warmup_days: int = 20
    ) -> dict[str, dict[date, list[Bar1m]]]:
        """Load 250+ trading days (~380 calendar days) of 5m Kite warmup bars cleanly."""
        end_incl = end_before - timedelta(days=1)
        res: dict[str, dict[date, list[Bar1m]]] = defaultdict(lambda: defaultdict(list))
        t0 = time_mod.time()
        for idx, sym in enumerate(symbols, start=1):
            inst = self.inst_by_sym.get(sym)
            if inst is None:
                continue
            bars = self.cache_mgr.sync_symbol_5m(inst, end_incl, warmup_calendar_days=int(warmup_days * 1.55) + 15)
            for b in bars:
                if b.d_val < end_before:
                    res[sym][b.d_val].append(b)
            if idx % 25 == 0 or idx == len(symbols):
                print(f"  [KiteWarmup] Synced {idx}/{len(symbols)} FnO stocks ({time_mod.time()-t0:.1f}s)", flush=True)
        return res

    def _ingest_price_snapshot(self, sym: str, d_val: date, m_idx: int, price: float, cum_vol: float) -> None:
        if price <= 0 or m_idx < 0 or m_idx >= 375:
            return
        with self._lock:
            self._last_ltp[sym] = price
            v_key = (sym, d_val)
            prev_v = self._last_cum_vol.get(v_key)
            vol_delta = max(0.0, cum_vol - prev_v) if (prev_v is not None and cum_vol >= prev_v) else 0.0
            if cum_vol > 0:
                self._last_cum_vol[v_key] = cum_vol

            bucket = self._live_bars[(d_val, m_idx)]
            cur = bucket.get(sym)
            if cur is None:
                bucket[sym] = [price, price, price, price, vol_delta]
            else:
                if price > cur[1]:
                    cur[1] = price
                if price < cur[2]:
                    cur[2] = price
                cur[3] = price
                cur[4] += vol_delta

    def _on_ws_ticks(self, ticks: list[dict]) -> None:
        now = datetime.now(IST)
        self._last_ws_tick_ts = time_mod.monotonic()
        for tk in ticks:
            tok = tk.get("instrument_token")
            sym = self.sym_by_tok.get(tok)
            if not sym:
                continue
            ltp = float(tk.get("last_price") or 0.0)
            ts_raw = tk.get("exchange_timestamp") or tk.get("last_trade_time")
            ts_dt = now
            if isinstance(ts_raw, datetime):
                ts_dt = ts_raw.replace(tzinfo=IST) if ts_raw.tzinfo is None else ts_raw.astimezone(IST)
            m_idx = (ts_dt.hour * 60 + ts_dt.minute) - (9 * 60 + 15)
            cum_vol = float(tk.get("volume_traded") or tk.get("volume") or 0.0)
            self._ingest_price_snapshot(sym, ts_dt.date(), m_idx, ltp, cum_vol)
            if self._on_live_tick is not None and ltp > 0:
                try:
                    self._on_live_tick(sym, ltp, ts_dt)
                except Exception:
                    pass

    def _start_websocket(self, tokens: list[int]) -> None:
        if not self.cfg.ws_enabled:
            return
        WSCls = self.bridge.load_zerodha_websocket_class()
        self._ws_client = WSCls(
            api_key=self.api_key,
            access_token=self.access_token,
            on_ticks=self._on_ws_ticks,
            user_id=self.cfg.kite_username,
        )
        self._ws_client.set_token_exchange_mapping({t: "NSE" for t in tokens})
        self._ws_client.start()
        if self._ws_client.wait_for_connection(timeout=12.0):
            mode = getattr(WSCls, "MODE_QUOTE", "quote")
            if hasattr(self._ws_client, "subscribe_tokens"):
                self._ws_client.subscribe_tokens(tokens, mode=mode)
            else:
                self._ws_client.subscribe(tokens, mode=mode)
            print(f"  [KiteWS] Subscribed {len(tokens)} FnO tokens in `{mode}` mode (0 REST polling).", flush=True)
        else:
            print("  [KiteWS] Connection timeout; batch /quote fallback active.", flush=True)

    def _stop_websocket(self) -> None:
        if self._ws_client is not None:
            try:
                self._ws_client.stop()
            except Exception:
                pass
            self._ws_client = None

    def _backfill_today_if_late(self, symbols: list[str], today: date, up_to_m_idx: int) -> Iterator[tuple[date, int, str, dict[str, Bar1m]]]:
        if up_to_m_idx < 0:
            return
        print(f"  [KiteBackfill] Late start at m_idx={up_to_m_idx}; fetching today's 1m bars once...", flush=True)
        by_min: dict[int, dict[str, Bar1m]] = defaultdict(dict)
        dt_from = datetime(today.year, today.month, today.day, 9, 15, 0, tzinfo=IST)
        dt_to = datetime(today.year, today.month, today.day, 15, 30, 0, tzinfo=IST)
        for sym in symbols:
            inst = self.inst_by_sym.get(sym)
            if inst is None:
                continue
            try:
                for b in self.client.fetch_candles(sym, inst.instrument_token, "minute", dt_from, dt_to):
                    if b.d_val == today and b.m_idx <= up_to_m_idx:
                        by_min[b.m_idx][sym] = b
                        with self._lock:
                            self._last_ltp[sym] = b.close
            except Exception:
                continue
        for mi in sorted(by_min.keys()):
            yield today, mi, min_idx_to_hhmm(mi), by_min[mi]

    def iter_minute_ticks(
        self, symbols: list[str], start_date: date, end_date: date
    ) -> Iterator[tuple[date, int, str, dict[str, Bar1m]]]:
        tokens = [self.inst_by_sym[s].instrument_token for s in symbols if s in self.inst_by_sym]
        last_emitted_m = -1
        last_quote_poll = 0.0

        try:
            now_init = datetime.now(IST)
            cur_closed_init = (now_init.hour * 60 + now_init.minute) - (9 * 60 + 15) - 1
            if now_init.date() == start_date and cur_closed_init >= 0:
                self.in_backfill = True
                try:
                    for tup in self._backfill_today_if_late(symbols, start_date, min(374, cur_closed_init)):
                        last_emitted_m = tup[1]
                        yield tup
                finally:
                    self.in_backfill = False

            # Start WebSocket only after backfill finishes so live ticks never race historical replay
            self._start_websocket(tokens)

            while True:
                now = datetime.now(IST)
                if now.date() > end_date or (now.hour > 15 or (now.hour == 15 and now.minute >= 32)):
                    break

                cur_m_idx = (now.hour * 60 + now.minute) - (9 * 60 + 15)
                # Batch /quote fallback only if WS silent during market hours
                if 0 <= cur_m_idx < 375 and (
                    not self.cfg.ws_enabled
                    or (time_mod.monotonic() - self._last_ws_tick_ts > self.cfg.quote_fallback_sec)
                ):
                    if time_mod.monotonic() - last_quote_poll >= min(15.0, self.cfg.quote_fallback_sec):
                        try:
                            quotes = self.client.fetch_batch_quotes(symbols)
                            q_dt = datetime.now(IST)
                            q_m = (q_dt.hour * 60 + q_dt.minute) - (9 * 60 + 15)
                            for sym, q in quotes.items():
                                px = float(q.get("last_price") or 0.0)
                                self._ingest_price_snapshot(
                                    sym, q_dt.date(), q_m, px, float(q.get("volume") or 0.0)
                                )
                                if self._on_live_tick is not None and px > 0:
                                    try:
                                        self._on_live_tick(sym, px, q_dt)
                                    except Exception:
                                        pass
                            last_quote_poll = time_mod.monotonic()
                        except Exception:
                            last_quote_poll = time_mod.monotonic()

                # Wait 1.5s past minute boundary before finalizing closed bar
                closed_m = cur_m_idx - 1 if now.second >= 2 else cur_m_idx - 2
                if closed_m > last_emitted_m and 0 <= closed_m < 375 and now.date() >= start_date:
                    for mi in range(max(0, last_emitted_m + 1), min(375, closed_m + 1)):
                        d_val = now.date()
                        hhmm = min_idx_to_hhmm(mi)
                        with self._lock:
                            raw_map = dict(self._live_bars.pop((d_val, mi), {}))
                            ltps = dict(self._last_ltp)
                        tick: dict[str, Bar1m] = {}
                        for sym in symbols:
                            ohlcv = raw_map.get(sym)
                            if ohlcv is not None:
                                tick[sym] = Bar1m(sym, d_val, mi, hhmm, ohlcv[0], ohlcv[1], ohlcv[2], ohlcv[3], ohlcv[4])
                            elif sym in ltps and ltps[sym] > 0:
                                px = ltps[sym]
                                tick[sym] = Bar1m(sym, d_val, mi, hhmm, px, px, px, px, 0.0)
                        last_emitted_m = mi
                        if tick:
                            yield d_val, mi, hhmm, tick
                    if last_emitted_m >= 374:
                        break
                time_mod.sleep(min(1.0, self.cfg.poll_interval_sec))
        finally:
            self._stop_websocket()

    def place_order(
        self, symbol: str, transaction_type: str, qty: int, order_type: str = "MARKET", price: float | None = None, tag: str = "BOF30M"
    ) -> str:
        if self.cfg.mode != "live" or not self.cfg.confirm_live:
            return f"PAPER-KITE-{symbol}-{transaction_type}-{qty}"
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
        resp = self.client._session.post(f"{KITE_API_BASE}/orders/regular", data=payload, timeout=10)
        resp.raise_for_status()
        return str(resp.json().get("data", {}).get("order_id", ""))


class KiteHistoricalReplayFeed(MarketDataFeed):
    """Replays a real past trading day strictly using Kite Historical API (no local dataset, no Yahoo)."""

    def __init__(self, cfg: LiveEngineConfig, instruments: list[FnOInstrument], bridge: OpenAlgoKiteBridge | None = None) -> None:
        self.cfg = cfg
        self.instruments = instruments
        self.inst_by_sym = {x.symbol: x for x in instruments}
        self.bridge = bridge or OpenAlgoKiteBridge(
            openalgo_dir=cfg.openalgo_dir,
            env_path=cfg.openalgo_env_path,
            db_path=cfg.openalgo_db_path,
            username=cfg.kite_username,
        )
        ak, at = self.bridge.ensure_active_credentials(
            cfg.kite_api_key, cfg.kite_access_token, auto_login=cfg.kite_auto_login
        )
        self.client = KiteRateLimitedClient(ak, at, min_interval_sec=cfg.hist_rate_limit_sec)
        self.cache_5m = Kite5mCacheManager(self.client, Path(cfg.live_state_dir) / "cache_5m", interval="5minute", chunk_days=95)
        self.cache_30m_mgr = Kite5mCacheManager(self.client, Path(cfg.live_state_dir) / "cache_30m", interval="30minute", chunk_days=190)
        self.cache_mgr = self.cache_5m
        self.replay_1m_dir = Path(cfg.live_state_dir) / "cache_1m_replay"
        self.replay_1m_dir.mkdir(parents=True, exist_ok=True)

    def load_warmup_1m(self, symbols: list[str], end_before: date, warmup_days: int = 20) -> dict[str, dict[date, list[Bar1m]]]:
        end_incl = end_before - timedelta(days=1)
        res: dict[str, dict[date, list[Bar1m]]] = defaultdict(lambda: defaultdict(list))
        for idx, sym in enumerate(symbols, start=1):
            inst = self.inst_by_sym.get(sym)
            if inst is None:
                continue
            for b in self.cache_5m.sync_symbol_5m(inst, end_incl, warmup_calendar_days=int(warmup_days * 1.55) + 15):
                if b.d_val < end_before:
                    res[sym][b.d_val].append(b)
            if idx % 25 == 0 or idx == len(symbols):
                print(f"  [KiteReplayWarmup] {idx}/{len(symbols)} symbols synced", flush=True)
        return res

    def iter_minute_ticks(self, symbols: list[str], start_date: date, end_date: date) -> Iterator[tuple[date, int, str, dict[str, Bar1m]]]:
        cur_d = start_date
        while cur_d <= end_date:
            day_pq = self.replay_1m_dir / f"m1_{cur_d.isoformat()}.parquet"
            day_rows: list[dict] = []
            if day_pq.exists():
                df = pd.read_parquet(day_pq)
            else:
                dt_from = datetime(cur_d.year, cur_d.month, cur_d.day, 9, 15, 0, tzinfo=IST)
                dt_to = datetime(cur_d.year, cur_d.month, cur_d.day, 15, 30, 0, tzinfo=IST)
                for idx, sym in enumerate(symbols, start=1):
                    inst = self.inst_by_sym.get(sym)
                    if inst is None:
                        continue
                    try:
                        for b in self.client.fetch_candles(sym, inst.instrument_token, "minute", dt_from, dt_to):
                            if b.d_val == cur_d:
                                day_rows.append({
                                    "symbol": sym, "m_idx": b.m_idx,
                                    "open": b.open, "high": b.high, "low": b.low, "close": b.close, "volume": b.volume,
                                })
                    except Exception:
                        continue
                    if idx % 50 == 0 or idx == len(symbols):
                        print(f"  [KiteReplay1m {cur_d}] fetched {idx}/{len(symbols)} symbols", flush=True)
                df = pd.DataFrame(day_rows)
                if not df.empty:
                    df.to_parquet(day_pq, index=False)

            if not df.empty:
                by_min: list[dict[str, Bar1m]] = [{} for _ in range(375)]
                sym_set = set(symbols)
                for r in df.itertuples(index=False):
                    if r.symbol in sym_set and 0 <= int(r.m_idx) < 375:
                        mi = int(r.m_idx)
                        by_min[mi][r.symbol] = Bar1m(
                            r.symbol, cur_d, mi, min_idx_to_hhmm(mi),
                            float(r.open), float(r.high), float(r.low), float(r.close), float(r.volume)
                        )
                for mi in range(375):
                    if by_min[mi]:
                        yield cur_d, mi, min_idx_to_hhmm(mi), by_min[mi]
            cur_d += timedelta(days=1)

    def place_order(self, symbol: str, transaction_type: str, qty: int, order_type: str = "MARKET", price: float | None = None, tag: str = "BOF30M") -> str:
        return f"PAPER-KITE-REPLAY-{symbol}-{transaction_type}-{qty}"
