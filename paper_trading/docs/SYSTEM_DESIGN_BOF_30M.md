# System Design: BOF 30m VRZ Kite Paper Trading (`pdf_strict_3m_opt_vrz_band`)

**Strategy Preset:** `paper_trading/presets/pdf_strict_3m_opt_vrz_band_paper.json`  
**Core Engine:** `live_engine/engine.py` (`BOFLiveTradingEngine`) + `paper_trading/core/run_kite_paper.py` (`ChartingLiveEngine`)  
**Broker / Market Data:** Zerodha Kite Connect v3 (`ZerodhaWebSocket` + Kite Historical + `/charges/orders`, **zero Yahoo Finance**)  
**Universe:** Live Daily NSE **F&O + Nifty 100** (`~222` NSE EQ stocks)

---

## 0. Chronological Trade Selection & Execution Pipeline (Plain-Language Guide)

### Step 1: EOD / Pre-Market Preparation (`15:35 IST` on `T-1`, or `08:30–09:10 IST` on `T`)
1. **Fresh Daily Universe Fetch (`paper_trading/core/fno_universe.py`):**
   - Downloads active equity futures (`NFO-FUT`) from `https://api.kite.trade/instruments/NFO` and Nifty 100 constituents from `https://archives.nseindia.com/content/indices/ind_nifty100list.csv`, then maps them to NSE `EQ` `instrument_token`s via `https://api.kite.trade/instruments/NSE`.
   - Excludes index futures (`NIFTY`, `BANKNIFTY`, etc.) and saves daily snapshots to `output/live_paper/fno_universe_YYYY-MM-DD.json`.
2. **Incremental `5m` Kite Warmup (`paper_trading/core/kite_realtime_feed.py`):**
   - Uses Kite Historical API (`/instruments/historical/{token}/5minute`) paced at `<= 2.8 req/s` (`0.36s` spacing) to keep `250` trading days of `5m` bars synced through `15:30 IST` (`cache_5m/`).
3. **Precalculations (`paper_trading/core/precalc_and_eod.py`):**
   - Runs `HTFSREngine(require_2h=False)` (`30m`-only VRZ), `detect_confirmed_swings_2bar`, and `compute_trend` (`Up`/`Down`/`Sideways`) across all `~222` stocks, saving `output/live_paper/precalc_levels_latest.json`.
4. **Startup Confirmation Email:**
   - Sends an immediate **"Engine is LIVE"** alert to `guna7thirumal@gmail.com` and `srikarthikeyan92@gmail.com` once Kite auth, warmup, and WebSocket subscription succeed.

### Step 2: Rate-Limit-Free Real-Time Market Stream (`09:15–15:30 IST`)
- **Primary Stream:** One OpenAlgo `ZerodhaWebSocket` (`wss://ws.kite.trade`, `MODE_QUOTE`) subscribes all `~222` tokens on a single socket (`< 8%` of Kite's `3,000`-token limit) with **0 REST calls per minute**.
- **Fallback:** If WebSocket is silent for `> 30s`, a single `GET /quote` HTTP call fetches all `~222` symbols at once (well within Kite's `500`-symbol batch limit).

### Step 3: `5m` Breakout & Failure Funnel (`SHORT` Only)
1. **30m VRZ Levels (Frozen `T-1` + Newly Confirmed Intraday):**
   - Starts the day with `T-1` `highest_levels[:3]` (`VRZ High`) and dynamically adds any new `30m` `2L/2R` resistance pivots once their 2nd right-side `30m` candle closes (`confirmed_at <= as_of`).
2. **Candle 1 — Breakout (`b1`):**
   - On each closed `5m` bar (`09:20–13:55 IST`), checks if `b1.close > VRZ_High` while `prev_5m.close <= VRZ_High`.
3. **Candle 2 — Failure (`b2`) & Causal Quality Gates:**
   - On the very next `5m` bar close (`b2`), confirms:
     - `b2.close < VRZ_High` (closed back inside VRZ)
     - `b2.close < b1.low` (broke breakout candle low)
     - `time < 14:00 IST` (`cutoff_time`)
     - `Breakout Speed >= 0.7x` (`min_breakout_speed`)
     - `<= 1` BOF per VRZ level (`pdf_max_bof_per_level = 1`)
   - **Stop Loss (`SL`):** `max(b1.high, b2.high)` (2-bar extreme candle high).

### Step 4: Sub-Second Near-VRZ Band Execution (`0.1%–0.2%`)
- Passing signals enter `WAIT_VRZ_BAND` with entry zone:
  $$[\text{VRZ\_High} \times (1 - 0.002),\; \text{VRZ\_High} \times (1 - 0.001)]$$
- **Fraction-of-a-Second Tick Monitoring (`on_live_tick`):**
  - Every incoming Kite WebSocket tick checks `WAIT_VRZ_BAND`:
    - If `price >= SL` before filling → signal is cancelled immediately.
    - If `price` enters the `0.1%–0.2%` band (`09:15–14:00 IST`) and `Risk % >= 0.50%` and `active_positions < 1` (`max_concurrent = 1`), the engine enters immediately with protective `SL` and `3R` target:
      $$\text{Risk} = \text{SL} - \text{Entry}, \qquad \text{Target} = \text{Entry} - 3.0 \times \text{Risk}$$
- **Position Sizing (Within-Year Compounding):**
  $$\text{Qty} = \left\lfloor \frac{\text{Active Equity} \times 4.5}{\text{Entry}} \right\rfloor \quad (\text{starts at ₹1,00,000, resets Jan 1})$$

### Step 5: Sub-Second Exit, Real Kite Charges, EOD Charts & Auto-Shutdown
1. **Exits:** Monitored on every sub-second tick (SL-first) and closed at **`15:10 IST`** if still open. `5m` bars keep ingesting through `15:30 IST` for `TD+1` VRZ levels.
2. **Real Kite Friction (`POST /charges/orders`):** Queries Zerodha's live Charges API for exact Brokerage, STT, Exchange, SEBI, Stamp Duty, and GST for every taken trade.
3. **EOD Charts & Email (`15:35 IST`):**
   - Generates a self-contained TradingView HTML chart **only for taken trades**, spanning from the **earliest active VRZ pivot day** through `15:30 IST`, with all VRZ lines, `5m` swing points (`SH`/`SL`), `Trend (Up/Down/Sideways)`, and Entry/SL/Target/Exit markers.
   - Emails the itemized EOD report (including **Max % / Min % reached before close**) + attached HTML charts to `guna7thirumal@gmail.com` and `srikarthikeyan92@gmail.com`.
4. **Post-EOD Prep & Auto-Shutdown:** Refreshes `FnO + Nifty 100` & `TD+1` precalc, then shuts down EC2 (`sudo /sbin/shutdown -h +1`).

---

## 1. Architecture Flowchart

```mermaid
flowchart TD
    A["08:30 IST EventBridge Starts EC2"] --> B["Kite Auto-Login + FnO & Nifty 100 Fetch (~222 Stocks)"]
    B --> C["Sync 5m Warmup (<=2.8 req/s) + Send LIVE Email"]
    C --> D["09:15 IST: 1 Kite WebSocket (MODE_QUOTE, 0 REST/min)"]
    D --> E["5m Bar Close: Breakout b1 > VRZ High"]
    E --> F["Next 5m Close: Failure b2 < VRZ High & b2 < b1.low + Speed >= 0.7x"]
    F --> G["Sub-Second Tick Sniper: Band 0.1%-0.2% below VRZ High"]
    G -- "Price >= Extreme SL" --> X1["Cancel Signal"]
    G -- "Fill & Risk >= 0.5% & Conc < 1" --> H["Enter SHORT + Extreme SL + 3R Target"]
    H --> I["Sub-Second SL / 3R Target / 15:10 EOD Square-Off"]
    I --> J["15:30 IST: Kite /charges/orders Friction + EOD Charts + Email"]
    J --> K["Refresh FnO+N100 & TD+1 Precalc -> EC2 Auto-Shutdown"]
```

---

## 2. Folder Organization (`paper_trading/`)
- `paper_trading/core/` — `openalgo_kite_bridge.py`, `fno_universe.py`, `kite_realtime_feed.py`, `precalc_and_eod.py`, `run_kite_paper.py`
- `paper_trading/presets/` — `pdf_strict_3m_opt_vrz_band_paper.json`
- `paper_trading/deploy/` — `bof-kite-paper.service`, `setup_eventbridge_and_ec2.py`, `provision_ec2.py`
- `paper_trading/docs/` — `SYSTEM_DESIGN_BOF_30M.md` (mirrored in `docs/SYSTEM_DESIGN_BOF_30M.md`)
