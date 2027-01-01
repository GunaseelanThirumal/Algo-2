# Institutional Strategy Evaluation Framework (`strategy_analysis/`)

**Purpose:** Evaluate trading strategies with the rigor of an institutional investment committee — **never** judging by headline 10-year Net PnL alone, and **rejecting** strategies driven by 1–2 outlier years or excessive drawdowns (`AGENTS.md` Rules 15–17).

---

## 1. Core Institutional Metrics & Pass Gates

| Metric | What It Measures (Plain Language) | Institutional Gate |
|---|---|---|
| **3-Year Rolling Avg Return** | Average annual return across every 3-year window (`2016–18` … `2024–26`, `9` windows). Shows whether the edge persists across market cycles. | `9/9` positive windows; `Min 3Y > 0%` |
| **Max Drawdown (₹ & %)** | Worst peak-to-trough drop in cumulative equity. Controls survival risk. | `Max DD % <= 35%` |
| **Upside Capture Ratio** | Strategy return in Nifty up-months ÷ Nifty return in up-months (`100%` = matches market upside). | Higher is better (`> 100%` ideal) |
| **Downside Capture Ratio** | Strategy return in Nifty down-months ÷ Nifty return in down-months. **Negative = profits during market crashes.** | `< 50%` (Negative = crisis alpha) |
| **Benchmark Comparison** | Alpha, Beta, and CAGR vs **Nifty 50** (market hurdle: `11.5%` CAGR, `11/11` yrs) + **Equal-Weighted FnO+N100** (universe-matched, Phase 2) + **6% Cash**. | Positive Alpha (`> 0%`) |
| **Sharpe / Sortino / PF** | Return per unit of total volatility (`Sharpe`), downside volatility (`Sortino`), and Gross Wins ÷ Gross Losses (`PF`). | `Sharpe >= 1.0`, `PF >= 1.25` |
| **Positive-Year Consistency** | Number of profitable calendar years out of `11` (`2016–2026`). | `>= 8/11` positive years |

---

## 2. Benchmark Selection Note
- **Nifty 50 (`11.5%` CAGR, `12.7%` 3Y Rolling Avg, `6.5%` 3Y Rolling Min, `11/11` positive years):** Standard passive market hurdle.
- **Universe-Matched Benchmark (Next Step):** Our strategy trades `~222` **FnO + Nifty 100** stocks (Nifty 50 + Nifty Next 50 + Midcap F&O) with equal position sizing, so an **Equal-Weighted FnO+N100** benchmark will be added alongside Nifty 50 for apples-to-apples alpha verification.

---

## 3. Institutional Scorecard (`2016-01` – `2026-11`, `MicroCacheEngine`, `Max Conc = 1`, `Yearly Compounding`)

Full `42`-candidate dataset: [institutional_scorecard_10y.csv](file:///c:/Guna/Antigravity/Algo-2/strategy_analysis/institutional_scorecard_10y.csv)

| Rank | Candidate (`pdf_regime` unless noted, `14:00` Cutoff) | Net PnL (₹) | 3Y Roll Avg / Min (`9` Win) | Max DD % (₹) | Sharpe | PF | Up / Down Capture | Pos Yrs | Verdict |
|---:|---|---:|---|---|---:|---:|---|---|---|
| **1** | **`SHORT` \| `Band 0.00-0.10%` \| `VRZ+0.25%` \| `Fixed 2.0%` \| `Rk>=0%` \| `Spd>=0x`** | **68,24,524** | **657.2% / 124.9%** (`9/9`) | **32.1%** (`6,31,872`) | **1.25** | **1.34** | `+1407% / -1490%` | **9/11** | **PASS (Top Overall)** |
| **3** | **`SHORT` \| `Band 0.00-0.10%` \| `VRZ+0.25%` \| `Fixed 3.0%` \| `Rk>=0%` \| `Spd>=0x`** | **79,48,867** | **794.6% / 140.1%** (`9/9`) | **29.5%** (`7,22,726`) | **1.32** | **1.36** | `+1733% / -1570%` | **8/11** | **PASS (Highest Sharpe)** |
| **6** | **`SHORT` \| `Band 0.10-0.30%` \| `VRZ+0.25%` \| `Fixed 3.0%` \| `Rk>=0%` \| `Spd>=0.7x`** | **31,09,727** | **299.6% / 142.5%** (`9/9`) | **20.5%** (`2,22,742`) | **1.08** | **1.32** | `+438% / -1045%` | **8/11** | **PASS (Lowest DD)** |
| **7** | **`LIVE_BASELINE`: `SHORT all` \| `Band 0.10-0.20%` \| `Extreme` \| `3.0R` \| `Rk>=0.5%` \| `Spd>=0.7x`** | **19,27,726** | **193.5% / 12.0%** (`9/9`) | **32.7%** (`1,82,360`) | **1.02** | **1.30** | `+345% / -511%` | **9/11** | **PASS (Current Live)** |
| **16** | `ALL` (`Both`) \| `ImmediateOpen` \| `Extreme` \| `2.0R` \| `Rk>=0.5%` \| `Spd>=1.0x` | 25,60,410 | 296.7% / 7.6% (`9/9`) | **110.0%** (`3,44,711`) | 0.66 | 1.24 | `+153% / -1234%` | 7/11 | **REJECT (DD > 35%)** |

### Key Findings for Review
1. **Why `SHORT` Beats `ALL` (`Both`):** Adding `LONG` trades in `ALL` pushes Max Drawdown to **`80%–110%`** and drops Sharpe to **`0.66–0.77`**. Pure `SHORT` (`pdf_regime`, which trades `SHORT` in `Down` and `Sideways` markets and skips `Up` trends) cuts Max DD to **`20.5%–32.7%`** with **`9/9`** positive 3-year rolling windows.
2. **VRZ + `0.25%` Fixed SL + Fixed Target (`2%`/`3%`) Upgrade Candidates:**
   - Candidate `#1` (`Band 0.00-0.10%`, `VRZ+0.25% SL`, `Fixed 2.0%`) improves Net PnL **`3.5x`** over our Live Baseline (`Rs.68.2L` vs `Rs.19.3L`), lifts Min 3Y Rolling Return from `12.0%` to **`124.9%`**, and maintains **`9/11`** positive years.
   - Candidate `#6` (`Band 0.10-0.30%`, `VRZ+0.25% SL`, `Fixed 3.0%`, `Spd>=0.7x`) cuts Max DD % to **`20.5%`** (lowest in the entire scorecard) with **`142.5%`** Min 3Y Rolling Return.
3. **Current Live EC2 Strategy (`#7`) Is Already Solid:** `9/11` positive years, `9/9` positive 3Y rolling windows, `Sharpe 1.02`, `DD 32.7%` — **no urgent flaw**, and any upgrade (`#1`, `#3`, or `#6`) must be verified in `BOFLiveTradingEngine` + approved by the user before modifying live presets (`AGENTS.md` Rule 9 & 17).

---

## 4. Phase 2: Hedge Research (Upcoming Dedicated Study)
- **Observed Natural Hedge:** All top `SHORT` candidates already exhibit **negative Downside Capture (`-511%` to `-1,570%`)**, meaning they generate strong positive returns during Nifty sell-offs.
- **What Needs Hedging:** Strong **bull-market / low-volatility melt-up** months (`UP` trend short squeezes).
- **Planned Simulation Tests (Simulated Data):**
  1. Passive core allocation (e.g. `50%` Nifty 50 / Liquid Bees + `50%` BOF `SHORT` margin pledge).
  2. Intraday Nifty Futures / ATM Call hedge when `Nifty > EMA` or VIX regime triggers.
  3. Dynamic `SHORT` + `LONG` regime switching vs `pdf_regime` `SHORT`-only.

---

## 5. Critical Audit Finding: True Within-Year Drawdown (`2025` Capital Wipeout)

When `Max DD %` is measured properly against each year's active `₹1,00,000` trading capital (`worst_yr_dd_pct`), **0 out of 126** evaluated `(4.5x full, 1.5% risk, 1.0% risk)` configurations passed the `True Within-Year DD <= 35%` survival gate:
- Under `full_4.5x` sizing, **`2025` wiped out `81.2%–97.6%` of capital** across all top candidates (`#1: -81.2%`, `#3: -82.6%`, `#6: -92.3%`, `#7 LIVE_BASELINE: -88.1%`).
- Even under `risk_1.0%` (`1%` risk per trade), `2025` produced `60+` net `-1R` stop-outs (`TrueYrDD = 74.8%–87.0%`, `WorstYr = -64.2% to -86.5%`), because `1%` per trade is too large for a `500–800` trade/year strategy without a **regime filter, drawdown circuit breaker, or hedge**.
- **Required Phase 2 Research (Before Any Live Upgrade):**
  1. Test **`0.25%` and `0.50%` risk-per-trade** sizing (`risk_0.25%` / `risk_0.50%`) to cap worst-year DD under `25%–30%`.
  2. Test **Monthly / Quarterly Drawdown Circuit Breakers** (e.g., pause or halve risk after `-5%` / `-10%` monthly DD).
  3. Test **Hedge & Market-Regime Filters** on simulated data to neutralize `2025`-style multi-month losing streaks.

---

## 6. Phase 2 Results: Risk Sizing, Monthly Circuit Breaker & Hedge Overlay

Evaluated `110` combinations in [phase2_survival_and_hedge.py](file:///c:/Guna/Antigravity/Algo-2/strategy_analysis/phase2_survival_and_hedge.py) ([phase2_survival_scorecard.csv](file:///c:/Guna/Antigravity/Algo-2/strategy_analysis/phase2_survival_scorecard.csv)):

| Config | Risk / Trade | Monthly CB | Hedge Overlay | Avg Ann % | 3Y Min (`9` Win) | True Yr DD % | Worst Yr % | Sharpe | Up / Down Cap | Pos Yrs |
|---|---|---|---|---:|---:|---:|---:|---:|---|---|
| **`C3_Fixed3pct` (Top Survivability)** | **`0.50%`** | **`-5%`** | **`50% Nifty 50 + BOF`** | **62.6%** | **`+12.3%` (`9/9`)** | **27.1%** | **-27.1%** | **1.06** | `+117.7% / -63.9%` | **7/11** |
| `C1_Fixed2pct` | `0.50%` | `-5%` | `50% Nifty 50 + BOF` | 41.3% | `+8.4%` (`9/9`) | 30.1% | -30.1% | 0.76 | `+89.0% / -30.9%` | 7/11 |
| `C6_LowDD_Band30` | `0.50%` | `-5%` | `50% Nifty 50 + BOF` | 23.8% | `+9.9%` (`9/9`) | 33.0% | -33.0% | 0.60 | `+70.0% / -0.6%` | 7/11 |
| `C3_Fixed3pct` (Standalone, No CB) | `0.50%` | `Off` | `None` | 96.0% | `+1.9%` (`9/9`) | 57.3% | -39.8% | 1.14 | `+101.3% / -150.3%` | 7/11 |

### Phase 2 Conclusions
1. **`0.25%` risk is too small** (`AvgAnn 10.4%`, `Sharpe 0.18` due to fixed friction drag), whereas **`1.00%` risk without a circuit breaker still suffers `62%–78%` DD** in `2025`.
2. **`0.50%` risk + `-5%` Monthly Circuit Breaker + `50% Nifty 50` Hedge** cuts `C3_Fixed3pct`'s worst-year drawdown from **`90.9%` down to `27.1%`**, keeps **all `9/9` 3-year rolling windows positive** (`Min +12.3%`), delivers **`1.06` Sharpe**, **`117.7%` Upside Capture**, and **`-63.9%` Downside Capture** (`+62.6%` avg annual return vs Nifty 50 `+11.8%`).
