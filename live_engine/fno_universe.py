"""Daily NSE FnO + Nifty 100 Equity Universe Fetcher (Free Kite + NSE APIs — Zero Yahoo Finance)."""

from __future__ import annotations

import csv
import io
import json
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class FnOInstrument:
    symbol: str
    instrument_token: int
    tick_size: float
    lot_size: int = 1
    in_fno: bool = True
    in_nifty100: bool = False


def _get_text_with_retry(url: str, retries: int = 3) -> str:
    import time
    for attempt in range(retries):
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=25)
            r.raise_for_status()
            return r.text
        except Exception:
            if attempt + 1 == retries:
                raise
            time.sleep(1.5 * (attempt + 1))
    return ""


def _fetch_nifty100_symbols(nifty100_url: str) -> set[str]:
    """Fetch official NSE Nifty 100 equity constituent symbols (zero Yahoo Finance)."""
    try:
        txt = _get_text_with_retry(nifty100_url, retries=3)
        out: set[str] = set()
        for row in csv.DictReader(io.StringIO(txt)):
            sym = (row.get("Symbol") or row.get("SYMBOL") or "").strip().upper()
            if sym and sym != "DUMMY":
                out.add(sym)
        return out
    except Exception:
        return set()


def fetch_live_fno_universe(
    state_dir: str | Path = "output/live_paper",
    nfo_url: str = "https://api.kite.trade/instruments/NFO",
    nse_url: str = "https://api.kite.trade/instruments/NSE",
    save_date: date | None = None,
    include_nifty100: bool = False,
    nifty100_url: str = "https://archives.nseindia.com/content/indices/ind_nifty100list.csv",
) -> list[FnOInstrument]:
    """Fetch active NSE F&O (and optionally Nifty 100) equity symbols + Kite instrument tokens.

    1) Downloads `NFO` instruments and extracts active equity futures underlyings (`NFO-FUT` / `FUT`).
    2) Optionally fetches live Nifty 100 constituents from NSE India's official index CSV.
    3) Downloads `NSE` instruments and maps matching `EQ` equities (`segment == 'NSE'` and `instrument_type == 'EQ'`),
       automatically excluding index derivatives (`NIFTY`, `BANKNIFTY`, `FINNIFTY`, etc.).
    4) Persists dated and `latest` JSON snapshots in `state_dir`.
    """
    state_p = Path(state_dir)
    state_p.mkdir(parents=True, exist_ok=True)
    snap_date = save_date or datetime.now(IST).date()

    nfo_txt = _get_text_with_retry(nfo_url, retries=3)
    nfo_lots: dict[str, int] = {}
    for row in csv.DictReader(io.StringIO(nfo_txt)):
        if (row.get("segment") or "").strip().upper() == "NFO-FUT" and (row.get("instrument_type") or "").strip().upper() == "FUT":
            name = (row.get("name") or "").strip().upper()
            if name and name not in nfo_lots:
                try:
                    nfo_lots[name] = int(float(row.get("lot_size") or 1))
                except ValueError:
                    nfo_lots[name] = 1

    n100_syms = _fetch_nifty100_symbols(nifty100_url) if include_nifty100 else set()

    nse_txt = _get_text_with_retry(nse_url, retries=3)
    instruments: list[FnOInstrument] = []
    seen: set[str] = set()
    for row in csv.DictReader(io.StringIO(nse_txt)):
        seg = (row.get("segment") or "").strip().upper()
        itype = (row.get("instrument_type") or "").strip().upper()
        sym = (row.get("tradingsymbol") or "").strip().upper()
        is_fno = sym in nfo_lots
        is_n100 = sym in n100_syms
        if seg == "NSE" and itype == "EQ" and (is_fno or is_n100) and sym not in seen:
            try:
                tok = int(row["instrument_token"])
                tick = float(row.get("tick_size") or 0.05)
                instruments.append(
                    FnOInstrument(
                        symbol=sym,
                        instrument_token=tok,
                        tick_size=tick,
                        lot_size=nfo_lots.get(sym, 1),
                        in_fno=is_fno,
                        in_nifty100=is_n100,
                    )
                )
                seen.add(sym)
            except (KeyError, ValueError):
                continue

    instruments.sort(key=lambda x: x.symbol)
    if not instruments:
        raise RuntimeError("Fetched empty FnO/Nifty100 equity list from Kite public instruments API.")

    payload = {
        "fetched_at_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "date": snap_date.isoformat(),
        "include_nifty100": include_nifty100,
        "fno_count": sum(1 for x in instruments if x.in_fno),
        "nifty100_count": sum(1 for x in instruments if x.in_nifty100),
        "count": len(instruments),
        "symbols": [x.symbol for x in instruments],
        "instruments": [asdict(x) for x in instruments],
    }
    dated_p = state_p / f"fno_universe_{snap_date.isoformat()}.json"
    latest_p = state_p / "fno_universe_latest.json"
    txt = json.dumps(payload, indent=2)
    dated_p.write_text(txt, encoding="utf-8")
    latest_p.write_text(txt, encoding="utf-8")
    return instruments


def load_cached_fno_universe(state_dir: str | Path = "output/live_paper") -> list[FnOInstrument]:
    """Load the latest cached FnO/Nifty100 instrument list from disk."""
    latest_p = Path(state_dir) / "fno_universe_latest.json"
    if not latest_p.exists():
        return []
    raw = json.loads(latest_p.read_text(encoding="utf-8"))
    return [FnOInstrument(**x) for x in raw.get("instruments", [])]
