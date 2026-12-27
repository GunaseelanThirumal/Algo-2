"""Daily NSE FnO Equity Universe Fetcher (Free Kite Public Instruments API — Zero Yahoo Finance)."""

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


def fetch_live_fno_universe(
    state_dir: str | Path = "output/live_paper",
    nfo_url: str = "https://api.kite.trade/instruments/NFO",
    nse_url: str = "https://api.kite.trade/instruments/NSE",
    save_date: date | None = None,
) -> list[FnOInstrument]:
    """Fetch active NSE F&O stock equities from free Kite public instrument CSVs.

    1) Downloads `NFO` instruments and extracts unique active equity futures underlyings (`NFO-FUT` / `FUT`).
    2) Downloads `NSE` instruments and maps matching `EQ` equities (`segment == 'NSE'` and `instrument_type == 'EQ'`),
       automatically excluding index derivatives (`NIFTY`, `BANKNIFTY`, `FINNIFTY`, etc.).
    3) Persists dated and `latest` JSON snapshots in `state_dir`.
    """
    state_p = Path(state_dir)
    state_p.mkdir(parents=True, exist_ok=True)
    snap_date = save_date or datetime.now(IST).date()

    r_nfo = requests.get(nfo_url, timeout=25)
    r_nfo.raise_for_status()
    nfo_lots: dict[str, int] = {}
    for row in csv.DictReader(io.StringIO(r_nfo.text)):
        if (row.get("segment") or "").strip().upper() == "NFO-FUT" and (row.get("instrument_type") or "").strip().upper() == "FUT":
            name = (row.get("name") or "").strip().upper()
            if name and name not in nfo_lots:
                try:
                    nfo_lots[name] = int(float(row.get("lot_size") or 1))
                except ValueError:
                    nfo_lots[name] = 1

    r_nse = requests.get(nse_url, timeout=25)
    r_nse.raise_for_status()
    instruments: list[FnOInstrument] = []
    seen: set[str] = set()
    for row in csv.DictReader(io.StringIO(r_nse.text)):
        seg = (row.get("segment") or "").strip().upper()
        itype = (row.get("instrument_type") or "").strip().upper()
        sym = (row.get("tradingsymbol") or "").strip().upper()
        if seg == "NSE" and itype == "EQ" and sym in nfo_lots and sym not in seen:
            try:
                tok = int(row["instrument_token"])
                tick = float(row.get("tick_size") or 0.05)
                instruments.append(FnOInstrument(symbol=sym, instrument_token=tok, tick_size=tick, lot_size=nfo_lots[sym]))
                seen.add(sym)
            except (KeyError, ValueError):
                continue

    instruments.sort(key=lambda x: x.symbol)
    if not instruments:
        raise RuntimeError("Fetched empty FnO equity list from Kite public instruments API.")

    payload = {
        "fetched_at_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "date": snap_date.isoformat(),
        "source": f"{nfo_url} + {nse_url}",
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
    """Load the latest cached FnO instrument list from disk."""
    latest_p = Path(state_dir) / "fno_universe_latest.json"
    if not latest_p.exists():
        return []
    raw = json.loads(latest_p.read_text(encoding="utf-8"))
    return [FnOInstrument(**x) for x in raw.get("instruments", [])]
