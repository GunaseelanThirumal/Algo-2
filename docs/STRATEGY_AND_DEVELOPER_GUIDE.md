# Algo-2: HTF S&R & TTF Reversal — Strategy Design, Configuration & Developer Guide

---

## 1. Design Strategy

The system implements the two-stage intraday reversal architecture from `Trading Instruction V2.docx` with strict **zero-lookahead bias** and **decoupled modules** ready for live trading.

### 1.1 Stage 1 — HTF Support/Resistance Engine (`htf_sr/`)
Implements **"Rules For Analysis HTF"** to identify up to **3 Highest (Resistance)** and **3 Lowest (Support)** levels:

1. **Causal HTF Aggregation (`09:15 AM` IST anchor):**
   - Aggregates 5-minute OHLCV candles into **30m** and **2h** bars anchored daily at `09:15 AM` IST.
   - The end-of-day `15:15–15:30` 15-minute NSE session block is treated as a valid final 30m and 2h candle.
   - Evening special sessions (e.g., Muhurat trading `>= 15:30`) anchor to the session's first bar.
   - An HTF bar is only marked completed once its closing 5m bar finishes (or a newer bucket starts).
2. **Step 1 — 5-Bar Fractal & Staircase (Right-to-Left Scan):**
   - Scans completed 30m bars from **rightmost to left**.
   - **Highest point:** `High[i]` strictly greater than 2 candles left (`i-2, i-1`) and 2 candles right (`i+1, i+2`).
   - **Lowest point:** `Low[i]` strictly lower than 2 candles left and 2 candles right.
   - **Staircase rule (left-to-right):**
     - Highest points descend left-to-right (`H1 > H2 > H3`).
     - Lowest points ascend left-to-right (`L1 < L2 < L3`).
3. **Step 2 — Expanding 5-Trading-Day Window:**
   - Starts at the last `5` trading days and expands in `+5` trading-day increments (`5, 10, 15, ...`) until `3` Highest and `3` Lowest points survive Step 4 (or `max_window_days` / available history is reached).
4. **Step 3 — Uncrossed on the Right Side:**
   - Disqualifies any candidate level crossed by another point on its right side (configurable via `UncrossedMode.PIVOTS_ONLY` or `UncrossedMode.ALL_CANDLES`).
5. **Step 4 — 2-Hour Confirmation & `0.25%` Proximity Deduplication:**
   - A 30m candidate is kept only if its enclosing **completed** 2h candle is also a confirmed 2L/2R fractal on the 2h timeframe (`j <= len(bars_2h) - 3`) and shares the exact High/Low extreme.
   - If two surviving same-side lines are within `0.25%` (`|P1 - P2| / min(P1, P2) <= 0.0025`), the higher one is kept for Resistance (lower one for Support) and the other is deleted; the scan continues expanding if needed until 3 levels remain.

### 1.2 Stage 2 — Reversal TTF Engine (`ttf_reversal/`)
Implements **"Rules For Reversal TTF"** (V2) on the **5-minute** timeframe on trade day `TD` using the frozen levels from `TD-1`:

1. **Step 1 (5m Timeframe):** Evaluates closed 5-minute candles in chronological order.
2. **Step 2 — Break & Rule 1 (`1%` Filter):**
   - **Highest (`P_hi`) break:** Price approaches from below (`Open < P_hi` or `prev.Close < P_hi`) and `High > P_hi`. Ignored if Candle 1 breaks `>= 1%` above (`High >= P_hi * 1.01`).
   - **Lowest (`P_lo`) break:** Price approaches from above (`Open > P_lo` or `prev.Close > P_lo`) and `Low < P_lo`. Ignored if Candle 1 breaks `>= 1%` below (`Low <= P_lo * 0.99`).
   - *(Per V2, if Candle 2 or Candle 3 moves `>= 1%`, the setup remains eligible.)*
3. **Step 2 — Rule 2 (Colour-Change Reversal Scenarios):**
   - *"Reversal means, candle should change colour."*
   - **Scenario 1 (`scenario_1`):** Candle 1 breaks the level, reverses in the same candle, changes colour from the previous candle (`red` for Highest, `green` for Lowest), and closes on the reversed side (`Close < P_hi` / `Close > P_lo`).
   - **Scenario 2 (`scenario_2`):** Candle 1 breaks without Scenario 1; Candle 2 changes colour from Candle 1 and closes on the reversed side (`Close < P_hi` / `Close > P_lo`).
   - **Scenario 3 (`scenario_3`):** Candle 1 breaks without Scenario 1; Candle 2 closes beyond the level (`Close > P_hi` / `Close < P_lo`); Candle 3 changes colour from Candle 2 and closes on the reversed side (`Close < P_hi` / `Close > P_lo`).
   - Any other pattern after Candle 1..3 is ignored.
4. **Step 3 — 5m Target Value (Parallel):**
   - Repeats HTF Step 1 (`2 candles left, 2 candles right`) on completed 5m candles up to the reversal bar, scanning right-to-left for the **single immediate nearest opposite 5m pivot** (`5m Lowest < Close` for a Highest break; `5m Highest > Close` for a Lowest break).

### 1.3 Chronological Order of Execution (`TD-1` → `TD`)

```text
[TD-1 Post-Session (15:30 IST)]
  ├─ Load / ingest 5m candles up to TD-1 15:30
  └─ Run HTFSREngine.compute_latest(...)
       └─ Freeze TD-1 SRState (up to 3 Highest + 3 Lowest lines) for TD

[TD Intraday Session (09:15 .. 15:30 IST)]
  ├─ Initialize TTFReversalEngine(htf_levels=TD_minus_1_SRState)
  ├─ Seed recent TD-1 5m candles via seed_history(...) for Step 3 target lookback
  └─ For each closed 5m candle on TD:
       └─ TTFReversalEngine.update(candle_5m)
            ├─ Advance active 1-2 candle setups (Scenario 2 / Scenario 3)
            ├─ Check fresh Candle 1 breaks against frozen TD-1 HTF levels
            └─ On Scenario 1/2/3 trigger -> compute Step 3 5m Target (zero lookahead)
```

---

## 2. Strategy Config (All Configurable Variables)

### 2.1 `HTFSRConfig` (`htf_sr/models.py`)

| Variable | Type | Default | Purpose |
|---|---|---:|---|
| `target_count` | `int` | `3` | Number of Highest and Lowest levels to collect per side. |
| `window_step_days` | `int` | `5` | Step 2 lookback expansion increment in trading days. |
| `max_window_days` | `int \| None` | `None` | Maximum trading days to search (`None` = unlimited). |
| `proximity_pct` | `float` | `0.0025` | Step 4 proximity threshold (`0.25%`) for keeping extreme line & deleting closer one. |
| `strict_fractal_inequality` | `bool` | `True` | `True` uses strict `>` / `<` for 2L/2R fractals; `False` uses `>=` / `<=`. |
| `uncrossed_mode` | `UncrossedMode` | `PIVOTS_ONLY` | `PIVOTS_ONLY` (uncrossed by other 30m pivots on right) or `ALL_CANDLES` (uncrossed by any 30m candle high/low on right). |
| `session_start_hour` | `int` | `9` | Regular session anchor hour (IST). |
| `session_start_minute` | `int` | `15` | Regular session anchor minute (IST). |
| `include_partial_eod_bar` | `bool` | `True` | Include the `15:15–15:30` partial EOD candle as a valid 30m and 2h bar. |

### 2.2 `TTFConfig` (`ttf_reversal/models.py`)

| Variable | Type | Default | Purpose |
|---|---|---:|---|
| `max_break_pct_candle1` | `float` | `0.01` | Rule 1: ignore if Candle 1 breaks `>= 1%` past the HTF level. |
| `strict_5m_fractal_inequality` | `bool` | `True` | `True` uses strict `>` / `<` for 5m Step 3 target fractals. |
| `require_uncrossed_target` | `bool` | `False` | `False` = Step 1 only (2L/2R on 5m); `True` = also require target pivot uncrossed by later 5m bars. |
| `require_full_htf_levels` | `bool` | `False` | `True` skips `TD` completely unless `TD-1` has `>= required_htf_count_per_side` on both sides. |
| `required_htf_count_per_side` | `int` | `3` | Minimum Highest & Lowest count required when `require_full_htf_levels=True`. |
| `entry_offset_min_pct` | `float` | `0.001` | Reserved execution offset lower bound (`0.1%`). |
| `entry_offset_max_pct` | `float` | `0.002` | Reserved execution offset upper bound (`0.2%`). |

### 2.3 CLI Flags (`run_verify.py`, `run_batch.py`, `run_ttf_verify.py`, `run_ttf_batch.py`)
- `--symbol`, `--data-root`, `--years` / `--year`, `--warmup-start`, `--start`, `--end`
- `--uncrossed-mode` (`pivots_only` | `all_candles`)
- `--max-lookback-days <N>` (maps to `HTFSRConfig.max_window_days`)
- `--require-full-htf` (maps to `TTFConfig.require_full_htf_levels=True`)
- `--plot-last-bars <N>`, `--out` / `--out-csv`, `--charts-dir`, `--workers <N>`, `--open`

---

## 3. Developer's Guide

### 3.1 Repository File Map

| Path | Purpose |
|---|---|
| `htf_sr/__init__.py` | Public exports for the Core HTF S&R Engine. |
| `htf_sr/models.py` | Immutable dataclasses & enums: `Candle`, `HTFLevel`, `HTFSRConfig`, `SRState`, `UncrossedMode`. |
| `htf_sr/resampler.py` | `CausalHTFResampler` & `HTFBar`: zero-lookahead 5m → 30m & 2h aggregation anchored at `09:15` IST. |
| `htf_sr/engine.py` | `HTFSREngine`: implements Steps 1–4 of Rules For Analysis HTF. |
| `ttf_reversal/__init__.py` | Public exports for the 5m Reversal TTF Engine. |
| `ttf_reversal/models.py` | `ReversalScenario`, `TTFConfig`, `TouchTracker`, `ReversalSignal`, `TTFState`. |
| `ttf_reversal/engine.py` | `TTFReversalEngine`: implements V2 Rules For Reversal TTF (Scenarios 1–3 & Step 3 target). |
| `data_loader/__init__.py` | Public exports for CSV loading utilities. |
| `data_loader/csv_loader.py` | Multi-year symbol discovery, filename normalization, IST timezone normalization, and deduplication. |
| `visualizer/__init__.py` | Public export `build_verification_html`. |
| `visualizer/chart_builder.py` | Standalone HTML5 Canvas TradingView-style chart generator (5m/30m/2h switch, vertical zoom, Replay slider, single-signal target & empty-state banner). |
| `run_verify.py` | Single-symbol HTF S&R CLI + HTML chart generator. |
| `run_batch.py` | Multi-symbol HTF S&R batch runner (CSV + optional bulk HTML charts & `index.html`). |
| `run_ttf_verify.py` | Single-symbol `TD-1` HTF + `TD` TTF Reversal CLI + HTML chart generator. |
| `run_ttf_batch.py` | Multi-symbol `TD-1` HTF + `TD` TTF Reversal batch runner (`output/ttf_signals_2026_Jan_Mar.csv` + `charts/ttf_2026_Jan_Mar/`). |
| `tests/test_htf_sr_causal.py` | Unit tests for HTF resampling, confirmation delay, staircase/dedup/window expansion, and zero-lookahead equivalence. |
| `tests/test_ttf_reversal_causal.py` | Unit tests for V2 Scenarios 1–3, Rule 1 `1%` filter, `require_full_htf_levels`, and `360ONE` `2026-02-26` regression. |

---

### 3.2 Module Functions, Inputs & Outputs

#### `htf_sr/resampler.py`
- `CausalHTFResampler(session_start_hour=9, session_start_minute=15, include_partial_eod_bar=True)`
  - `update(candle: Candle) -> None`: Ingests one chronological 5m `Candle`; updates open 30m/2h buckets and flushes completed bars to `bars_30m`, `bars_2h`, and `completed_2h_index`.
  - Properties `current_30m -> HTFBar | None`, `current_2h -> HTFBar | None`: Expose currently forming (incomplete) HTF bars.

#### `htf_sr/engine.py`
- `HTFSREngine(config: HTFSRConfig | None = None)`
  - `update(candle_5m: Candle) -> SRState`: Live bar-by-bar ingestion; returns `SRState` with `highest_levels`, `lowest_levels`, `window_days_highest`, `window_days_lowest`, and completed HTF bar counts.
  - `process_stream(candles: Iterable[Candle]) -> list[SRState]`: Runs `update()` over a sequence of 5m candles, returning one `SRState` per candle.
  - `compute_latest(candles: Iterable[Candle], config: HTFSRConfig | None = None) -> SRState` *(classmethod)*: Stateless batch helper; ingests all candles up to `t` and computes the final `SRState` once at the end.

#### `ttf_reversal/engine.py`
- `TTFReversalEngine(htf_levels: SRState, config: TTFConfig | None = None)`
  - `seed_history(prior_candles: Iterable[Candle]) -> None`: Loads `TD-1` 5m candles chronologically for Step 3 5m target lookup without emitting signals.
  - `update(candle_5m: Candle) -> TTFState`: Processes one closed 5m candle on `TD`; returns `TTFState(as_of, active_trackers, new_signals, ignored_touches)`.
  - `process_day(day_candles: Iterable[Candle]) -> list[TTFState]`: Runs `update()` across all 5m candles of `TD`.

#### `data_loader/csv_loader.py`
- `list_available_symbols(data_root: str | Path) -> list[str]`: Scans `nifty_total_market_5m_<year>` folders and returns sorted unique base ticker symbols.
- `load_symbol_5m_dataframe(data_root, symbol, years=None, start=None, end=None) -> pd.DataFrame`: Loads CSVs across `.NS_5m.csv` / `_5m.csv` / `.csv`, normalizes timestamps to `Asia/Kolkata`, deduplicates overlaps, and filters `[start, end]`.
- `load_symbol_5m_candles(data_root, symbol, years=None, start=None, end=None) -> list[Candle]`: Converts the normalized DataFrame into chronological `Candle` objects.

#### `visualizer/chart_builder.py`
- `build_verification_html(symbol: str, candles_5m: Sequence[Candle], states: Sequence[SRState], config: HTFSRConfig, output_path: str | Path, ttf_states: Sequence[TTFState] | None = None) -> Path`: Serializes 5m/30m/2h bars, compressed `SRState` snapshots, and optional `TTFState` signals into a self-contained TradingView-style HTML file and returns its `Path`.

#### CLI Entrypoints
- `run_verify.py`: `parse_args() -> argparse.Namespace`, `main() -> None`.
- `run_batch.py`: `main() -> None` (parallelizes `HTFSREngine` + optional `build_verification_html` via `ProcessPoolExecutor`).
- `run_ttf_verify.py`: `run_symbol_trade_day(symbol, trade_date, data_root, year, lookback_days, out_path) -> tuple[Path, list[ReversalSignal]]`, `main() -> None`.
- `run_ttf_batch.py`: `main() -> None` (runs `TD-1` HTF + `TD` TTF across all symbols in a year folder, writing signals CSV + Replay HTML charts + `index.html`).
