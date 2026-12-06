"""Loads and normalizes multi-year 5m CSV candle files into IST Candle streams."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Sequence
from zoneinfo import ZoneInfo

import pandas as pd

from htf_sr.models import Candle

IST = ZoneInfo("Asia/Kolkata")
_YEAR_DIR_RE = re.compile(r"^nifty_total_market_5m_(\d{4})$")


def _normalize_symbol(symbol: str) -> str:
    clean = symbol.strip().upper()
    for suffix in (".NS_5M.CSV", "_5M.CSV", ".CSV", ".NS"):
        if clean.endswith(suffix):
            clean = clean[: -len(suffix)]
    return clean


def _extract_symbol_from_filename(filename: str) -> str | None:
    upper = filename.upper()
    for suffix in (".NS_5M.CSV", "_5M.CSV", ".CSV"):
        if upper.endswith(suffix):
            return filename[: -len(suffix)].upper()
    return None


def _iter_year_dirs(data_root: str | Path, years: Sequence[int] | None = None) -> list[tuple[int, Path]]:
    root = Path(data_root)
    if not root.exists():
        raise FileNotFoundError(f"Data directory not found: {root}")
    year_filter = set(years) if years is not None else None
    found: list[tuple[int, Path]] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        m = _YEAR_DIR_RE.match(entry.name)
        if not m:
            continue
        yr = int(m.group(1))
        if year_filter is None or yr in year_filter:
            found.append((yr, entry))
    found.sort(key=lambda item: item[0])
    return found


def _find_symbol_file(year_dir: Path, symbol_base: str) -> Path | None:
    candidates = (
        f"{symbol_base}.NS_5m.csv",
        f"{symbol_base}_5m.csv",
        f"{symbol_base}.csv",
    )
    for name in candidates:
        p = year_dir / name
        if p.exists():
            return p
    return None


def list_available_symbols(data_root: str | Path) -> list[str]:
    """Return sorted unique base ticker symbols available across all year folders."""
    symbols: set[str] = set()
    for _, year_dir in _iter_year_dirs(data_root):
        for p in year_dir.iterdir():
            if p.is_file() and p.suffix.lower() == ".csv":
                sym = _extract_symbol_from_filename(p.name)
                if sym:
                    symbols.add(sym)
    return sorted(symbols)


def _parse_datetime_series_to_ist(series: pd.Series) -> pd.Series:
    """Normalize mixed tz-aware (+0530) and naive IST strings to Asia/Kolkata."""
    raw = series.astype(str).str.strip()
    has_tz = raw.str.contains(r"(?:Z|[+-]\d{2}:?\d{2})$", regex=True)

    result = pd.Series(pd.NaT, index=series.index, dtype="datetime64[ns, Asia/Kolkata]")
    if has_tz.any():
        parsed_tz = pd.to_datetime(raw[has_tz], format="ISO8601", utc=True).dt.tz_convert(IST)
        result.loc[has_tz] = parsed_tz
    if (~has_tz).any():
        parsed_naive = pd.to_datetime(raw[~has_tz], format="mixed").dt.tz_localize(IST)
        result.loc[~has_tz] = parsed_naive
    return result


def load_symbol_5m_dataframe(
    data_root: str | Path,
    symbol: str,
    years: Sequence[int] | None = None,
    start: str | pd.Timestamp | None = None,
    end: str | pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Load, normalize to IST, sort, and deduplicate 5m OHLCV data for `symbol`."""
    symbol_base = _normalize_symbol(symbol)
    frames: list[pd.DataFrame] = []

    for yr, year_dir in _iter_year_dirs(data_root, years=years):
        csv_path = _find_symbol_file(year_dir, symbol_base)
        if csv_path is None:
            continue
        df = pd.read_csv(csv_path)
        if df.empty:
            continue
        df["Datetime"] = _parse_datetime_series_to_ist(df["Datetime"])
        df["_source_year"] = yr
        frames.append(df)

    if not frames:
        raise FileNotFoundError(
            f"No CSV files found for symbol '{symbol_base}' under {os.fspath(data_root)}"
        )

    combined = pd.concat(frames, ignore_index=True)
    combined = combined.dropna(subset=["Datetime", "Open", "High", "Low", "Close"])
    # On overlapping boundaries between consecutive annual folders, prefer the newer folder.
    combined = combined.sort_values(["Datetime", "_source_year"], kind="mergesort")
    combined = combined.drop_duplicates(subset=["Datetime"], keep="last")
    combined = combined.drop(columns=["_source_year"]).reset_index(drop=True)

    if start is not None:
        start_ts = pd.Timestamp(start)
        if start_ts.tzinfo is None:
            start_ts = start_ts.tz_localize(IST)
        else:
            start_ts = start_ts.tz_convert(IST)
        combined = combined[combined["Datetime"] >= start_ts]

    if end is not None:
        end_ts = pd.Timestamp(end)
        if end_ts.tzinfo is None:
            end_ts = end_ts.tz_localize(IST)
        else:
            end_ts = end_ts.tz_convert(IST)
        combined = combined[combined["Datetime"] <= end_ts]

    return combined.reset_index(drop=True)


def load_symbol_5m_candles(
    data_root: str | Path,
    symbol: str,
    years: Sequence[int] | None = None,
    start: str | pd.Timestamp | None = None,
    end: str | pd.Timestamp | None = None,
) -> list[Candle]:
    """Load normalized 5m data for `symbol` as chronological `Candle` objects."""
    df = load_symbol_5m_dataframe(
        data_root=data_root,
        symbol=symbol,
        years=years,
        start=start,
        end=end,
    )
    has_volume = "Volume" in df.columns
    candles: list[Candle] = []
    for row in df.itertuples(index=False):
        ts = row.Datetime.to_pydatetime()
        vol = float(row.Volume) if has_volume and pd.notna(row.Volume) else 0.0
        candles.append(
            Candle(
                timestamp=ts,
                open=float(row.Open),
                high=float(row.High),
                low=float(row.Low),
                close=float(row.Close),
                volume=vol,
            )
        )
    return candles
