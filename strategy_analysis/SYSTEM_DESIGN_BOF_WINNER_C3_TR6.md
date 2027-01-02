# System Design: BOF 30m Winner Strategy (`bof_c3_tr6_next50`)

**Status:** Finalized Phase 2 Winner Candidate (**Pending explicit user approval before modifying live EC2 preset** per `AGENTS.md` Rules 9 & 17)  
**Git Branch:** `bof_trend_pure`  
**Parent Predecessor:** [`pdf_strict_3m_opt_vrz_band_paper.json`](file:///c:/Guna/Antigravity/Algo-2/paper_trading/presets/pdf_strict_3m_opt_vrz_band_paper.json) (Current Live EC2 Baseline) & `[V3] Next50 C2 tr2`  
**Universe:** `fno_n100` (228 NSE F&O + Nifty 100 Stocks)  
**Broker / Execution Model:** Zerodha Kite MIS (`4.5x` cap in 10Y audit / Dynamic Kite MIS in daily sim)  
**Interactive Factsheet:** [FINAL_WINNER_C3_TR6_10Y.html](file:///c:/Guna/Antigravity/Algo-2/strategy_analysis/FINAL_WINNER_C3_TR6_10Y.html)

---

## 0. Chronological Trade Selection & Execution Pipeline (Plain-Language Guide)

This section outlines in strict chronological order how `bof_c3_tr6_next50` prepares levels, screens failed breakouts, sizes risk across 3 concurrent slots, and manages the 50% Nifty Next 50 hedge from pre-market to close:

### Step 1: Pre-Market Warmup & Frozen HTF S&R (`08:30 – 09:15 IST`)
- **Zero-Lookahead HTF Levels:** The engine warms up `30m` bars (`warmup_30m_days = 90`) and `5m` bars (`lookback_bars = 300`) up to `TD - 1` (`15:30 IST` of the previous trading day).
- **VRZ Resistance Zones (`30m` S&R):** All `30m` Resistance (`VRZ High`) levels `p` are frozen before `09:15 IST` on trading day `TD` (`htf_sr.py`), ensuring zero intraday lookahead.

### Step 2: Breakout Candle — "Bar 1" (`09:15 – 14:00 IST`, `5m` Bars)
- As each `5m` candle closes (`Candle5mAggregator` from `1m` bars), the engine checks for an upward pierce above a frozen `VRZ High` level `p` (`SHORT`-only strategy).
- If a `5m` bar pierces above `p`, it is queued as a pending **Bar 1 (`b1`)** candidate for the next `5m` candle.

### Step 3: Failure Confirmation — "Bar 2" (`5m` Close)
The engine never shorts Bar 1 immediately. On the very next `5m` candle (`c5` on the same trading date):
1. **Closed Back Inside:** `c5.close < p` (price failed to hold above `VRZ High`).
2. **Structure Break:** `c5.close < b1.low` (bearish failure close below Bar 1's low).
3. **Time Gate:** `09:15 <= hhmm < 14:00 IST` (`cutoff_time = "14:00"`).

### Step 4: Structural 6-Candle Trend Filter (`tr6`, `pdf_regime_6`)
Before accepting the failed breakout, the engine classifies the stock's `5m` market structure causally up to `c5` ([`get_trend`](file:///c:/Guna/Antigravity/Algo-2/bof_trend_pure/run_bof_trend_pure.py#L62-L102)):
1. **6-Bar Pivot Detection (`min_pivot = 6`):** Scans the trailing `300` `5m` bars. A candle `p` is a **Swing High (`SH`)** only if its high is strictly above the **6 candles to its left** and `>=` the **6 candles to its right** (13-candle window); mirrored for **Swing Low (`SL`)**. Consecutive same-type pivots merge to keep the more extreme high/low.
2. **3-Swing Classification:** Examines the last **`3` `SH`** and last **`3` `SL`**:
   - **`UP`:** `SH3 > SH2 > SH1` **and** `SL3 > SL2 > SL1` → **BLOCKED** (never shorts an uptrend).
   - **`DN`:** `SL3 < SL2 < SL1` **and** `SH3 < SH2 < SH1` → **ALLOWED**.
   - **`OTHER` (Sideways):** Mixed highs/lows → **ALLOWED**.
   - **`INIT`:** Fewer than 3 `SH` or 3 `SL` → **BLOCKED**.
3. **No Extra Speed / Min-Risk Filters:** `min_breakout_speed = 0.0`, `min_risk_pct = 0.0`.

### Step 5: Entry Band Fill, Stop-Loss & Target (`1m` Precision)
Once Bar 2 confirms and passes `tr6`:
1. **VRZ Retest Entry Band (`0.00% – 0.10%`):** Places a limit/band watch below `VRZ High` between:
   $$[\,p \times (1 - 0.001),\ p \times (1 - 0.000)\,]$$
   Waiting on `1m` bars for a causal touch inside the `[0.00%, 0.10%]` band below `p`.
2. **Fixed VRZ Stop-Loss (`VRZ + 0.25%`):**
   $$\text{SL} = \text{round}\big(p \times 1.0025,\ 2\big)$$
3. **Fixed Percentage Target (`3.0%`):**
   $$\text{Target} = \text{round}\big(\text{Entry} \times 0.97,\ 2\big)$$
4. **Same-Bar Conservative Ordering:** If both SL and Target are touched in the same `1m` bar, **SL is processed first**.
5. **EOD Square-Off:** Any still-open trade is closed at **`15:10 IST`** (`eod_time = "15:10"`).

### Step 6: 3-Slot Concurrency, `0.50%` Risk Sizing & `-5%` Monthly Circuit Breaker
1. **Shared Single Capital (`50:50` Cash + Pledge ETF):** Starts with `₹1,00,000` (`₹50,000` Cash + `₹50,000` Nifty Next 50 ETF pledged for `90%` collateral margin).
2. **Max Concurrency = `3`:** Up to **3 simultaneous open trades** across different symbols (never 2 open trades in the same symbol).
3. **`0.50%` Risk per Trade & Shared `4.5x` Margin Cap:**
   $$\text{Max Qty} = \left\lfloor \frac{(\text{Cash} + 0.90 \times \text{ETF}) \times 4.5 / 3}{\text{Entry}} \right\rfloor, \quad \text{Risk Qty} = \left\lfloor \frac{\text{Total Equity} \times 0.005}{|\text{Entry} - \text{SL}|} \right\rfloor$$
   $$\text{Qty} = \min(\text{Max Qty},\ \text{Risk Qty})$$
4. **`-5.0%` Monthly Drawdown Circuit Breaker:** If `Total Equity` drops **`>= 5.0%`** below `Month-Start Equity`, intraday BOF entries **halt for the remainder of that calendar month** and automatically resume on the 1st of the next month. *(Passive Nifty Next 50 ETF remains held.)*

### Step 7: Realistic One-Way `Cash → ETF` Rebalancing & Taxation
1. **One-Way Sweep Only (`> 10%` Imbalance):** At month-end, if `(Cash% - ETF%) > 10%` (i.e. Cash `> 55%` vs ETF `< 45%`), sweep `(Cash - ETF) / 2` from **Cash → Nifty Next 50 ETF**, deducting `0.12%` ETF buy charges + `₹35.40` pledge fee.
2. **Never Sell ETF:** ETF units are **never** sold during BOF drawdowns (eliminating ETF STCG/LTCG tax and sell/unpledge fees).
3. **Small Outside Cash Top-Up (`< ₹20,000`):** If `ETF - Cash` is positive and `< ₹20,000`, top up Intraday Cash externally (occurs mainly in early years).
4. **Friction & Indian FY Tax (`31.2%`):** Every intraday trade deducts Zerodha BUY + SELL friction (`calculate_zerodha_friction`). At every **March 31** FY close, `31.2%` (`30%` slab + `4%` cess) is deducted from Cash on net FY speculative profits, carrying forward prior FY speculative losses.

---

## 1. Pictorial System Architecture & Decision Flowchart

```mermaid
flowchart TD
    A["Pre-Market 08:30 IST: Warmup 30m/5m Bars up to TD-1 15:30 IST"] --> B["Freeze 30m VRZ Resistance Levels p for TD"]
    B --> C{"Monthly CB Active? (Total Eq <= -5% from Month Start)"}
    C -- Yes --> HALT["Halt Intraday BOF until 1st of Next Month (Keep 50% Next50 ETF)"]
    C -- No --> D["Watch Closed 5m Bars (09:15 - 14:00 IST)"]
    D --> E{"Bar 1: Pierced Above VRZ High p?"}
    E -- No --> D
    E -- Yes --> F{"Bar 2 (Next 5m): Close < p AND Close < Bar 1 Low?"}
    F -- No --> D
    F -- Yes --> G{"tr6 Trend Filter (6 Candles Each Side, 3 SH + 3 SL)"}
    G -- "UP or INIT" --> D
    G -- "DN or OTHER" --> H{"Open Slots < 3 AND Symbol Not Open?"}
    H -- No --> D
    H -- Yes --> I["Watch 1m Bars for Fill in 0.00% - 0.10% Below p"]
    I --> J["Enter SHORT | SL = p + 0.25% | Target = Entry - 3.0%"]
    J --> K["Size: min(4.5x*(Cash+0.9*ETF)/3, 0.50% Total Eq / SL_Dist)"]
    K --> L{"1m Exit Check (SL First on Same Bar)"}
    L -- "Hit SL" --> M["Close at SL (-0.50% Risk + Friction)"]
    L -- "Hit Target (-3%)" --> N["Close at TP_FIX (+~8R to 10R - Friction)"]
    L -- "15:10 IST" --> O["Close at EOD Price"]
    M --> P["Update Cash & Check -5% Monthly CB"]
    N --> P
    O --> P
    P --> Q["Month End: Apply Next50 ETF Return | Sweep Cash->ETF if (Cash%-ETF%) > 10% | Mar 31: 31.2% FY Tax"]
```

---

## 2. Mathematical Parameter Ledger

| Parameter Name | Tuned Value | Research / Audit Source | Quantitative Purpose |
| :--- | :---: | :--- | :--- |
| **`bof_rule`** | `pdf_strict` | Baseline Architecture | Two-candle (Bar 1 pierce + Bar 2 inside & structure break) failed-breakout engine |
| **`side`** | `SHORT` | 10Y Master Sweep (`sweep_10y_master.py`) | Restricts trades to failed upside breakouts at `30m` `VRZ High` |
| **`variant`** | `pdf_regime_6` (`tr6`) | Trend Filter Research (`research_trend_filters.py`) | `6`-candle `5m` pivot (`13`-bar window); blocks `UP` trends, trades `DN` & `OTHER` |
| **`lookback_bars`** | `300` (`5m` bars) | Engine Default (`config.py`) | Trailing `5m` window scanned for last `3 SH + 3 SL` swings |
| **`entry_mode`** | `vrz_band` | 10Y Master Sweep | Retest limit watch strictly inside a percentage band below `VRZ High` |
| **`entry_vrz_min_pct`** | `0.00%` (`0.0`) | `C3` Winner (`sweep_10y_master.py`) | Allows fills right up to the `VRZ High` line |
| **`entry_vrz_max_pct`** | `0.10%` (`0.001`) | `C3` Winner (`sweep_10y_master.py`) | Caps entry depth at `0.10%` below `VRZ High` for tight risk |
| **`sl_mode` / `sl_anchor`** | `anchor_pct` / `vrz` | Phase 1–2 Ablation | Anchors stop-loss directly to `VRZ High` rather than noisy candle extreme |
| **`sl_pct`** | **`0.25%`** | SL Sensitivity Sweep (`0.25–0.80%`) | `SL = VRZ * 1.0025`; preserves `~8R–10R` payoff on `3.0%` targets |
| **`target_mode`** | `fixed_pct` | 10Y Master Sweep | Fixed percentage profit target from actual fill price |
| **`fixed_target_pct`** | **`3.0%`** | `C3` Winner | `Target = Entry * 0.97`; captures full intraday breakdown swings |
| **`min_risk_pct` / `min_speed`** | `0.0%` / `0.0x` | Speed & Risk Ablations | Disabled so quiet mean-reverting VRZ failures are not filtered out |
| **`cutoff_time` / `eod_time`** | `14:00` / `15:10` IST | `AGENTS.md` Rule 3 & Sweep | Rejects late entries; closes all open positions before broker RMS |
| **`max_concurrent`** | **`3`** | Concurrency `1–4` Sweep | Matches `4.5x / 3 = 1.50x` per-slot cap to `1.46x` average trade size |
| **`risk_pct`** | **`0.50%`** (`0.005`) | Phase 2 Survival Study | Caps SL loss per trade at `0.50%` of total equity (vs `4.5x` full margin) |
| **`mo_cb_pct`** | **`-5.0%`** | Phase 2 Survival Study | Halts intraday BOF for the rest of the calendar month after `-5%` drawdown |
| **`hedge_benchmark`** | **50% Nifty Next 50** | Hedge Comparison Study | `^NSMIDCP` / `JUNIORBEES` pledged for `90%` collateral margin (`12.74%` CAGR) |
| **`rebalance_rule`** | One-way `> 10%` diff | Realistic Zerodha Model | Sweeps `Cash → ETF` only when `(Cash% - ETF%) > 10%`; never sells ETF |
| **`outside_topup_cap`** | `< ₹20,000` | Realistic Cash Top-Up Rule | Adds external cash to Cash only when `ETF - Cash` is `< ₹20,000` |
| **`tax_rate`** | **`31.2%` FY** | Indian Speculative Income Tax | `30%` slab + `4%` cess deducted every March 31 with loss carry-forward |

### Key Differences vs Current Live Paper EC2 Baseline
| Rule | Live EC2 (`pdf_strict_3m_opt_vrz_band_paper.json`) | Winner Candidate (`bof_c3_tr6_next50`) |
| :--- | :--- | :--- |
| **Trend Filter** | `all` (includes `UP` trends) | `pdf_regime_6` (**`tr6` 6-bar pivot, `DN + OTHER`**) |
| **Entry VRZ Band** | `0.10% – 0.20%` | **`0.00% – 0.10%`** |
| **Stop-Loss** | Candle `extreme` (`min_risk >= 0.50%`) | **`VRZ + 0.25%`** (`min_risk = 0.0`) |
| **Target** | `3.0R` | **`Fixed 3.0%`** |
| **Speed Filter** | `min_breakout_speed = 0.70x` | `0.0` (disabled) |
| **Concurrency & Sizing** | `C = 1`, `full` (`4.5x` margin) | **`C = 3`**, **`0.50%` risk/trade** |
| **Circuit Breaker & Hedge** | None / `0%` Hedge | **`-5.0%` Monthly CB** / **`50%` Nifty Next 50 ETF** |

---

## 3. Master 10.9-Year Continuous Decade Results (`2016-01` – `2026-11`)

- **Initial Capital:** `₹1,00,000` (`₹50,000` Cash + `₹50,000` Nifty Next 50 ETF) + `₹60,139` small early-year `< ₹20k` top-ups = **`₹1,60,139` Total Invested**
- **Evaluated Under:** Exact `1m` causal fills, conservative SL-first same-bar ordering, Zerodha intraday friction, `25` one-way `Cash → ETF` sweeps (`₹48,295` total fees), and `31.2%` Indian FY speculative tax (`Apr 1 – Mar 31` with loss carry-forward)

### A. Calendar-Year Decade Breakdown (`[Winner] C=3 | tr6 | Hedged`, 100% Continuous Compounding)
| Calendar Year | Trades | Win Rate (%) | Yearly Return (%) | Post-Tax Net PnL (₹) | Year-End Total Equity (₹) | Month-End Max DD (%) |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **2016** | `906` | `32.0%` | **`+319.9%`** | `+₹3,19,921` | `₹4,19,921` | `10.1%` |
| **2017** | `694` | `33.2%` | **`+62.8%`** | `+₹2,63,828` | `₹6,83,749` | `29.4%` |
| **2018** | `853` | `28.4%` | **`+21.5%`** | `+₹1,47,006` | `₹8,30,755` | `34.0%` |
| **2019** | `892` | `31.4%` | **`+126.0%`** | `+₹10,46,635` | `₹18,77,390` | `14.4%` |
| **2020** | `1,205` | `26.5%` | **`+466.1%`** | `+₹87,49,827` | `₹1,06,27,217` | `11.7%` |
| **2021** | `1,154` | `27.5%` | **`+113.5%`** | `+₹1,20,57,816` | `₹2,26,85,033` | `20.9%` |
| **2022** | `772` | `24.7%` | **`-12.8%`** | `-₹29,06,900` | `₹1,97,78,133` | `24.0%` |
| **2023** | `1,073` | `29.2%` | **`+29.9%`** | `+₹59,05,909` | `₹2,56,84,042` | `33.0%` |
| **2024** | `1,449` | `29.8%` | **`+295.8%`** | `+₹7,59,63,666` | `₹10,16,47,708` | `11.8%` |
| **2025** | `1,015` | `28.5%` | **`-26.3%`** | `-₹2,67,61,941` | `₹7,48,85,767` | `51.8%` |
| **2026 (Jan–Nov)** | `1,217` | `30.0%` | **`+51.5%`** | `+₹3,85,83,389` | `₹11,34,69,156` | `37.8%` |
| **10.9-YEAR TOTAL** | **`11,230`** | **`29.1%`** | **`82.4% CAGR`** | **`+₹11,33,09,017`** | **`₹11,34,69,156`** | **`53.9%` (Peak DD)** |

### B. Strategy & Hedge Comparison (Post-Friction & Post-`31.2%` FY Tax)
| Candidate | Mode | Post-Tax Final Equity | Total Invested | True CAGR | Max DD | Worst Year | 3Y Roll Min | Sharpe |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`[Winner] C=3 \| tr6`** | **Hedged (`50% Next50`)** | **₹11,34,69,156** (`₹5.82Cr / ₹5.53Cr`) | ₹1,60,139 | **`82.4%`** | `53.9%` | **`-26.3%`** | `+34.2%` | **`1.63`** |
| **`[Winner] C=3 \| tr6`** | Unhedged (`0% Hedge`) | ₹1,38,85,532 (`100%` Cash) | ₹1,00,000 | `57.1%` | `54.8%` | `-31.4%` | `+19.6%` | `1.24` |
| **`[Alt] C=3 \| tr5`** | Hedged (`50% Next50`) | ₹9,22,56,791 (`₹3.93Cr / ₹5.29Cr`) | ₹2,06,869 | `74.9%` | **`50.4%`** | `-28.5%` | **`+43.1%`** | `1.54` |
| **`[Prev] C=2 \| tr2`** | Hedged (`50% Next50`) | ₹2,81,38,340 (`₹1.48Cr / ₹1.33Cr`) | ₹2,34,300 | `55.1%` | `52.9%` | `-34.9%` | `+17.0%` | `1.41` |

### C. Start-Year Sensitivity (`[Winner] C=3 | tr6 | Hedged`, Fresh `₹1,00,000` Start)
| Start Year | Post-Tax Equity | Total Invested | True CAGR | Max DD | Sharpe |
| :---: | :---: | :---: | :---: | :---: | :---: |
| `2016` | ₹11,34,69,156 | ₹1,60,139 | **`82.4%`** | `53.9%` | `1.63` |
| `2018` | ₹1,92,47,643 | ₹2,67,031 | **`61.6%`** | `53.9%` | `1.34` |
| `2020` | ₹45,11,711 | ₹1,50,572 | **`63.5%`** | `53.9%` | `1.36` |
| `2022` | ₹7,19,779 | ₹2,72,233 | **`21.9%`** | `50.8%` | `0.57` |
| `2024` | ₹2,01,536 | ₹1,47,806 | **`11.2%`** | `50.6%` | `0.44` |
| `2025` | ₹1,89,224 | ₹2,08,951 | **`-5.0%`** | `24.5%` | `-0.49` |
| `2026` | ₹1,39,747 | ₹1,39,951 | **`-0.2%`** | `25.5%` | `-0.17` |

### D. Recent Live Paper Window Parity Check (`2026-12-28` – `2027-01-01`, Unhedged Intraday BOF)
- **`bof_c3_tr6` (`0.50%` Risk/Trade):** `36` trades (`10W`, `27.8%`, `+22.01R`), Gross `₹10,981.61`, Friction `₹3,504.76`, **Net `+₹7,476.85` (`+7.48%`)** — vs Current Live EC2 Paper (`4` trades, `₹87,461.95`, **`-12.54%`**).

---

## 4. Production Live Architecture & Deployment Guide

The `Algo-2` paper/live trading stack runs via Zerodha Kite + OpenAlgo bridge and local/EC2 parity verification:

```text
[Zerodha Kite API / WebSocket] <---> [openalgo_kite_bridge.py / kite_realtime_feed.py]
                                              |
                                              v
                                     [run_kite_paper.py] <---> [live_engine/engine.py]
                                              |
                                              +---> [precalc_and_eod.py] (TD-1 30m/5m Warmup)
                                              +---> [s3_ledger.py] (AWS S3 Trade & Equity Sync)
                                              +---> [monitor_dashboard.py] (Live Status UI)
                                              +---> [daily_simulator.py / daily_sim_ui.py] (Local Parity)
```

### Key Deployment & Promotion Notes:
1. **Current Live EC2 Preset Unchanged:** [`pdf_strict_3m_opt_vrz_band_paper.json`](file:///c:/Guna/Antigravity/Algo-2/paper_trading/presets/pdf_strict_3m_opt_vrz_band_paper.json) remains active on EC2 until you explicitly approve promoting `bof_c3_tr6_next50` (`AGENTS.md` Rules 9 & 17).
2. **Engine Support Ready:** `live_engine/engine.py` already supports `variant="pdf_regime_6"` (`tr6`), `sl_anchor="vrz"`, `pdf_sl_mode="anchor_pct"`, `target_mode="fixed_or_r"` (`fixed_target_pct=3.0`), `sizing_mode="risk1"` (`risk_pct=0.005`), and `max_concurrent=3`.
3. **Portfolio-Level Additions Needed for Live Promotion:** Implementing the **`-5.0%` Monthly Drawdown Circuit Breaker** and **`50%` Nifty Next 50 ETF (`JUNIORBEES`) pledge** workflow in `run_kite_paper.py` when promoting to EC2.

---

## 5. Authoritative Test & Validation Script Registry

| Artifact / Script | Type | Exact Path | Description |
| :--- | :--- | :--- | :--- |
| **Core Signal Engine** | Engine | [live_engine/engine.py](file:///c:/Guna/Antigravity/Algo-2/live_engine/engine.py) | Causal `5m` BOF Bar 1/Bar 2 detection, `pdf_regime_6` (`tr6`), `1m` fills & exits |
| **Indicators & Trend** | Indicators | [live_engine/indicators.py](file:///c:/Guna/Antigravity/Algo-2/live_engine/indicators.py) | `Candle5mAggregator`, `compute_trend`, `calculate_zerodha_friction` |
| **Trend Classifier** | Core Logic | [run_bof_trend_pure.py](file:///c:/Guna/Antigravity/Algo-2/bof_trend_pure/run_bof_trend_pure.py) | Authoritative `get_trend(bars, end_idx, min_pivot=6)` (`3 SH + 3 SL`) |
| **10Y MicroCache Engine** | Fast Evaluator | [ledger_server.py](file:///c:/Guna/Antigravity/Algo-2/live_engine/ledger_server.py) | `MicroCacheEngine` running `110,549` cached signals on `1m` bars |
| **Realistic Rebalance Sim** | Simulator | [build_realistic_hedge_factsheet.py](file:///c:/Guna/Antigravity/Algo-2/strategy_analysis/build_realistic_hedge_factsheet.py) | One-way `Cash → ETF` (`>10%` diff), `<20k` top-up, `31.2%` FY tax |
| **Winner HTML Builder** | Report Generator | [build_final_winner_html.py](file:///c:/Guna/Antigravity/Algo-2/strategy_analysis/build_final_winner_html.py) | Builds interactive `Start Year` (`2016–2026`) + `Hedge` toggle HTML |
| **Winner Factsheet HTML** | Interactive Report | [FINAL_WINNER_C3_TR6_10Y.html](file:///c:/Guna/Antigravity/Algo-2/strategy_analysis/FINAL_WINNER_C3_TR6_10Y.html) | Self-contained 10.9-year factsheet (`2.3 MB`) with charts & monthly ledger |
| **Trend Research Scorecard** | CSV Audit | [trend_filter_research_v3.csv](file:///c:/Guna/Antigravity/Algo-2/strategy_analysis/trend_filter_research_v3.csv) | `tr2` vs `tr5` vs `tr6` vs `ctrl_ratio` across `13` trend rules |
| **Concur. & CB Scorecard** | CSV Audit | [v3_c2_improvement_scorecard.csv](file:///c:/Guna/Antigravity/Algo-2/strategy_analysis/v3_c2_improvement_scorecard.csv) | Monthly/Weekly CBs, SL `0.25–0.80%`, and DD-throttle experiments |
| **Nifty Next 50 Cache** | Benchmark Data | [nifty_next50_daily.csv](file:///c:/Guna/Antigravity/Algo-2/strategy_analysis/nifty_next50_daily.csv) | Cached `^NSMIDCP` daily OHLCV (`2015-12-01`–`2026-12-04`) |
| **Daily Parity Simulator** | Parity Runner | [daily_simulator.py](file:///c:/Guna/Antigravity/Algo-2/paper_trading/core/daily_simulator.py) | Local 1m parity simulator & EC2 trade comparator |
| **Paper Window Report** | HTML Report | [sim_report.html](file:///c:/Guna/Antigravity/Algo-2/output/daily_sim/executions/winner_c3_tr6_dec28_jan01_r05/sim_report.html) | `2026-12-28`–`2027-01-01` simulation report (`+7.48%` vs EC2 `-12.54%`) |
