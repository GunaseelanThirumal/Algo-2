# PDF-Strict 30m VRZ Breakout Failure (`pdf_strict`) Strategy Specification

**Source Paper:** `ssrn-5851462.pdf` (*BOF - Breakout Failure in Financial Markets: A Behavioural and Structural Analysis Using Visible Reversal Zones - VRZ*)  
**Engine Implementation:** `live_engine/config.py`, `live_engine/engine.py` (`BOFLiveTradingEngine`), `live_engine/kite_feed.py` (`KiteFeedSimulator` / `KiteLiveClient`), `live_engine/run_engine.py`

---

## 1. Market Data & VRZ Construction (Zero Lookahead)
1. **1-Minute Stream → 5-Minute Aggregation:**
   - Live/simulated 1-minute OHLCV bars (`09:15`–`15:29 IST`) are aggregated online into closed `5m` candles (`Candle5mAggregator`).
   - All `HTF` resampling and `5m` signal checks occur strictly when a `5m` bar completes.
2. **30-Minute Visible Reversal Zones (`VRZ`):**
   - `HTFSRConfig.v3_bof_preset(regime_method="none", require_2h_confirmation=False)` (30m-only, no 2h confirmation).
   - **VRZ High:** 5-candle Inverse-V fractal on closed `30m` bars (`H_t > H_{t-1}, H_{t-2}, H_{t+1}, H_{t+2}`).
   - **VRZ Low:** 5-candle V fractal on closed `30m` bars (`L_t < L_{t-1}, L_{t-2}, L_{t+1}, L_{t+2}`).
   - **Strict Causality:** A level only becomes active after both right-side `30m` bars close (`tconf <= bar_close`). Up to the top `3` nearest active `VRZ High` and `VRZ Low` levels are tracked.
   - **Warmup:** `250` trading days of prior `1m` history loaded before `start_date` (`AGENTS.md` Rule 8).

---

## 2. Pattern Rules (`--bof-rule pdf_strict`)
1. **Breakout Candle (`b1`, closed `5m` candle `t`):**
   - **Short BOF Setup (at `VRZ High` `p`):** `b1.close > p` AND `prev_5m.close <= p` (upside breakout close outside VRZ).
   - **Long BOF Setup (at `VRZ Low` `p`):** `b1.close < p` AND `prev_5m.close >= p` (downside breakout close outside VRZ).
2. **Failure Candle (`b2`, very next closed `5m` candle `t+1`, same trading day):**
   - **Short BOF Confirmation:** `b2.close < p` (closes back inside VRZ) **AND** `b2.close < b1.low` (breaks breakout candle low).
   - **Long BOF Confirmation:** `b2.close > p` (closes back inside VRZ) **AND** `b2.close > b1.high` (breaks breakout candle high).
3. **One BOF per VRZ per Side (`pdf_max_bof_per_level = 1`):**
   - Maximum `1` BOF trade allowed per `(level_kind, price, pivot_time_30m, side)` to avoid choppy re-tests.

---

## 3. Trend & Causal Pre-Entry Filters (3-Month Optimized Preset)
Evaluated strictly causally on closed `5m` bars at `b2` (before entry):
1. **Side (`--side SHORT`):** Short BOFs at `VRZ High` only *(optional: `ALL` or `LONG` via `--side`)*.
2. **Entry Window (`--start-time 09:15`, `--cutoff-time 14:00`):** Entries permitted strictly between `09:15` and `13:59 IST` (avoids late-day setups with insufficient time to reach `3R`).
3. **Min Exhaustion / Approach Speed (`--min-breakout-speed 0.7`):**
   - `rel_mom = cur_mom / avg_prev_6_swings >= 0.7` (ignoring swings `< 0.3%` in `compute_momentum_metrics` over `300`-bar lookback).
   - Captures emotional exhaustion spikes into `VRZ` rather than slow, low-volatility drifts.
4. **Min Stop-Loss Distance (`--min-risk-pct 0.5`):**
   - `|entry - sl| / entry * 100 >= 0.50%`.
   - Filters out ultra-tight candles where normal 1m noise and brokerage/taxes erode expectancy.
5. **Swing Trend Tagging (`tr2`):**
   - Last 3 confirmed 2-bar `5m` Swing Highs (`SH`) & Swing Lows (`SL`): `UP` (rising SH & SL), `DN` (falling SH & SL), `OTHER` (sideways/ranging).
   - `--variant all` (default for 3M Best, capturing `OTHER` sideways + `DN` + `UP`), `--variant a2` (`UP->LONG, DN->SHORT`), `--variant pdf_regime` (`UP->LONG, DN->SHORT, OTHER->both`).

---

## 4. Execution, Risk, Sizing & Portfolio Rules
1. **Entry:** Immediate `MARKET` order at the **open of the `1m` bar immediately following `b2` close** (`b2.timestamp + 5m`).
2. **Stop-Loss (`--pdf-sl-mode extreme`, `--sl-pct 0.0`):**
   - **SHORT:** `max(b1.high, b2.high)` (extreme high of the 2-candle BOF structure).
   - **LONG:** `min(b1.low, b2.low)` (extreme low of the 2-candle BOF structure).
3. **Target (`--reward-r 3.0`, `--fixed-target-pct 0.0`):** `Entry ± 3 × Risk`.
4. **Same-Bar & Exit Ordering (Zero Lookahead):**
   - Entry minute (`m_idx == in_min`) is conservatively checked for SL/TP (`SL-first`).
   - Subsequent `1m` bars check `SL` before `TP` (`SL-first`).
   - Any open trade at or after **`15:10 IST`** (`--eod-time 15:10`) is squared off at `1m` close (`EOD`).
   - `30m` HTF resampling still ingests all bars through `15:30 IST` for `TD+1` levels (`AGENTS.md` Rule 3).
5. **Position Sizing & Strict 1-Slot Concurrency:**
   - **Capital:** `₹100,000` × `4.5×` leverage = `₹4,50,000` (`--sizing-mode full`, or `--sizing-mode risk1` for `1%` / `₹1,000` max risk).
   - **Max Concurrent (`--max-concurrent 1`):** Strictly `1` active position across the entire portfolio; same-minute ties are ranked by **Priority Score** (`ctrl_ratio / max(0.1, rel_mom)`).
   - **Friction:** Exact Zerodha MIS intraday brokerage, exchange, SEBI, GST, stamp duty, and STT.

---

## 5. Verified 3-Month Benchmark (`2026-09-01` – `2026-12-01`, `285` Stocks, `62` Trading Days)
- **Taken:** `66` (`167` skipped by 1-slot concurrency) | **Wins:** `37` (**`56.1%` WR**) | **Sum R:** `+26.95R`
- **Gross:** `+₹1,39,505.08` | **Friction:** `₹13,542.91` | **Net PnL:** **`+₹1,25,962.17`**
- **Monthly:** `2026-09`: `15` (`+₹25,277.04`, `80.0%` WR) | `2026-10`: `27` (`+₹59,979.17`) | `2026-11`: `23` (`+₹34,747.07`) | `2026-12-01`: `1` (`+₹5,958.89`)
- **Zero-Lookahead Proof:** Verified via `live_engine/build_3m_charts_and_proof.py --proof-only` (`15/15` prefix-cutoff invariance, `3,273/3,273` raw 1m bar replay, `278` charts / `1,661,015` 5m states causal audit, `66/66` non-overlapping slots).
