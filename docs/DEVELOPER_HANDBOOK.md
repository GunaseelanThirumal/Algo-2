# `bof_trend_pure` Developer Handbook

This handbook documents the clean **`bof_trend_pure`** branch architecture, strategy rules, modules, classes, functions, CLI flags, and verification workflow.

---

## 1. Repository Layout (`bof_trend_pure` Branch)

```text
Algo-2/
├── AGENTS.md                         # Operational rules, zero-lookahead & EOD (15:10 IST) invariants
├── Implemented_Items                 # Implementation & backtest log (from swing-detection fresh start)
├── bof_trend_pure/
│   ├── README.md                     # Quick-start rules, CLI usage, and 10y Nifty 100 summary
│   └── run_bof_trend_pure.py         # Main 3-candle BOF + swing-trend backtester & chart runner
├── docs/
│   ├── DEVELOPER_HANDBOOK.md         # This handbook
│   ├── SWING_HIGH_LOW_RULES.md       # Causal 5m SH/SL pivot & ATR(14) rules
│   └── TREND_IDENTIFICATION_RULES.md # 3-SH / 3-SL market structure trend classification rules
├── data_loader/
│   ├── __init__.py
│   └── csv_loader.py                 # 5m OHLCV CSV loader across 2016–2026 (IST)
├── htf_sr/
│   ├── __init__.py
│   ├── models.py                     # Candle, HTFLevel, HTFSRConfig, SRState, MarketRegime
│   ├── resampler.py                  # Causal 5m -> 30m & 2h session-anchored resampler
│   └── engine.py                     # HTFSREngine (30m+2h VRZ levels, uncrossed staircase)
├── ttf_reversal/
│   ├── __init__.py
│   ├── models.py                     # ReversalSignal, ReversalScenario, TTFState (chart markers)
│   └── engine.py                     # Legacy V2/V3 engine (retained alongside models.py)
└── visualizer/
    ├── __init__.py
    └── chart_builder.py              # Self-contained TradingView-style HTML chart generator
```

---

## 2. Strategy & Execution Logic

1. **Higher-Timeframe VRZ Levels (`htf_sr`):**
   - Uses `HTFSRConfig.v3_bof_preset(regime_method="none")` on `5m` bars resampled causally to `30m` and `2h`.
   - Tracks up to `3` uncrossed Highest (VRZ High) and `3` uncrossed Lowest (VRZ Low) levels.
2. **Causal Market Structure Trend (`bof_trend_pure/run_bof_trend_pure.py`):**
   - Computed at the **breakout (`b1`) candle** with zero lookahead over a `300`-bar lookback window.
   - Detects alternating `SH`/`SL` pivots (`2`-, `5`-, or `6`-bar) and inspects the **last 3 `SH`** and **last 3 `SL`**:
     - `UP`: `SH3 > SH2 > SH1` and `SL3 > SL2 > SL1`
     - `DN`: `SL3 < SL2 < SL1` and `SH3 < SH2 < SH1`
     - `INIT`: Fewer than `3` `SH` or `3` `SL`
     - `OTHER`: Otherwise (`SIDEWAYS` / `TRANSITION` in chart view)
3. **3-Candle BOF Pattern:**
   - **Long (at VRZ High in `UP` trend):** `b1` Red (`open > VRZ > close`), immediate `b2` Green (`close > b1.high`), `b3` Green close confirmation (`< 15:10 IST`).
   - **Short (at VRZ Low in `DN` trend):** `b1` Green (`open < VRZ < close`), immediate `b2` Red (`close < b1.low`), `b3` Red close confirmation (`< 15:10 IST`).
4. **Order Fill, Stop Loss, Target & Sizing:**
   - **Entry:** `0.1%` past VRZ (`VRZ * 1.001` Long / `VRZ * 0.999` Short) from `b4` (`i+3`) onward before `15:10 IST`.
   - **Stop Loss:** `0.1%` beyond `b1` Low/High (`b1.low * 0.999` Long / `b1.high * 1.001` Short).
   - **Target:** `3.0R` (`reward_r`).
   - **EOD Cutoff:** `15:10 IST` for both new entries and open-trade square-off.
   - **Position Sizing & Friction:** `₹100,000` capital, `4.5×` leverage, `1%` max risk (`min(bp // entry, risk_rs // risk)`), Zerodha MIS statutory friction (`calculate_order_friction`).

---

## 3. Module & Function Reference

### `bof_trend_pure/run_bof_trend_pure.py`
- **`BOFTrendConfig`** — Frozen dataclass holding all configurable rule parameters (`min_pivot`, `ext_pivot`, `use_4bar`, `use_atr_2`, `use_atr_4`, `atr_mult_2`, `atr_mult_4`, `entry_offset_pct`, `sl_offset_pct`, `reward_r`, `eod_time`, `capital`, `leverage`, `risk_pct`, `warmup_days`, `lookback_bars`).
- **`calculate_order_friction(price, quantity, order_side)`** — Computes Zerodha MIS brokerage, exchange charges, SEBI fee, GST, stamp duty, and STT.
- **`get_trend(bars, end_idx, min_pivot, lookback_bars=300)`** — Causal `5m` swing detection and `UP`/`DN`/`OTHER`/`INIT` trend classification up to `end_idx`.
- **`process_symbol(task)`** — Loads 5m bars, runs `HTFSREngine`, scans 3-candle BOF setups, simulates fills/exits, and builds per-symbol HTML charts when `--build-charts` is enabled.
- **`main()`** — Parses CLI flags, runs `ProcessPoolExecutor` in configurable batches with a 30s progress ticker, and writes the output CSV.

### `data_loader/csv_loader.py`
- `_normalize_symbol`, `_extract_symbol_from_filename`, `_iter_year_dirs`, `_find_symbol_file`, `_parse_datetime_series_to_ist`
- **`list_available_symbols(data_root)`** — Lists all available stock symbols under `data/`.
- **`load_symbol_5m_dataframe(data_root, symbol, years, ...)`** / **`load_symbol_5m_candles(...)`** — Loads IST-normalized 5m OHLCV bars as a DataFrame or `list[Candle]`.

### `htf_sr/`
- **`models.py`**: `UncrossedMode`, `MarketRegime`, `Candle`, `HTFLevel`, `HTFSRConfig` (`v3_bof_preset`), `SRState`.
- **`resampler.py`**: `HTFBar`, `_OpenBucket` (`to_htf_bar`), `CausalHTFResampler` (`__init__`, `current_30m`, `current_2h`, `_get_session_anchor`, `_compute_bucket_bounds`, `_flush_30m`, `_flush_2h`, `update`).
- **`engine.py`**: `HTFSREngine` (`__init__`, `last_state`, `update`, `process_stream`, `compute_latest`, `_is_fractal`, `_compute_fractal_depth`, `_passes_2h_confirmation`, `_select_side`, `_classify_swing_regime`, `_classify_ema_adx_regime`, `_compute_state`).

### `ttf_reversal/`
- **`models.py`**: `ReversalScenario`, `TTFConfig` (`v3_bof_preset`), `BreakoutEvent`, `TouchTracker`, `ReversalSignal`, `TTFState`.
- **`engine.py`**: `_ActiveSetup`, `_ActiveBOFSetup`, `TTFReversalEngine` (legacy V2/V3 engine retained alongside `models.py`).

### `visualizer/chart_builder.py`
- `_serialize_5m_candles`, `_serialize_htf_bars`, `_level_key`, `_serialize_level`, `_compress_states`, `_serialize_ttf_signal`
- **`build_verification_html(symbol, candles_5m, states, config, output_path, ttf_states=None)`** — Renders interactive HTML charts supporting `5m`/`30m`/`2h` timeframe switching, `?ts=<epoch>` deep-linking, and optional candle/result hiding (`hideFutureChk` and `startDayOpenChk` unchecked by default).

---

## 4. Running the Backtester

```powershell
# Default Nifty 100 (2016-2026) with 10 workers and 10y charts
python bof_trend_pure/run_bof_trend_pure.py --years 2016-2026 --workers 10

# Quick test on specific symbols without building charts
python bof_trend_pure/run_bof_trend_pure.py --years 2025-2026 --symbols INFY,AXISBANK --no-build-charts
```

---

## 5. Zero-Lookahead Verification Checklist
- `HTFSREngine` only exposes `30m` + `2h` levels after their `2R` right-side confirmation bars close.
- `get_trend()` only evaluates pivots whose `min_pivot` right-side bars are closed at or before `b1` (`i`).
- Entry orders (`0.1%` past VRZ) only begin filling at `i + 3` (after `b3` closes), never intrabar on `b1`–`b3`.
- Same-bar SL vs Target checks evaluate SL conservatively before Target.
