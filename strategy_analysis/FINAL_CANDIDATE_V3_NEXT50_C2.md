# Final Selected Strategy Candidate: `[V3] BOF 30m Short + 50% Nifty Next 50 Hedge (C2)`

> **Status:** Selected Phase 2 Research Candidate (**Pending explicit user approval before modifying live EC2 preset** per `AGENTS.md` Rules 9 & 17).  
> **Reference Reports:** [PHASE2_REALISTIC_HEDGE_10Y.html](file:///c:/Guna/Antigravity/Algo-2/strategy_analysis/PHASE2_REALISTIC_HEDGE_10Y.html) | [PHASE2_HEDGE_VARIANTS_10Y.html](file:///c:/Guna/Antigravity/Algo-2/strategy_analysis/PHASE2_HEDGE_VARIANTS_10Y.html) | [v3_c2_improvement_scorecard.csv](file:///c:/Guna/Antigravity/Algo-2/strategy_analysis/v3_c2_improvement_scorecard.csv)

---

## 1. Exact Strategy Rules

### A. Intraday BOF Signal & Trade Rules
| Parameter | Setting | Plain-Language Meaning |
| :--- | :--- | :--- |
| **Direction (`side`)** | `SHORT` only | Enters short when an upward breakout above Resistance (`VRZ High`) fails. |
| **Trend Filter (`variant`)** | `pdf_regime` | Only trades when the stock's higher-timeframe trend is **Down** or **Sideways** (skips Uptrends). |
| **Entry Zone (`entry_mode`)** | `vrz_band`: **`0.00% – 0.10%`** | Breakout must occur within `0.00%` to `0.10%` above the `VRZ High` line. |
| **Stop-Loss (`sl_mode`, `sl_pct`)** | `vrz`: **`VRZ High + 0.25%`** | Fixed `0.25%` stop-loss buffer above the `VRZ High` line. |
| **Target (`target_mode`)** | `fixed_pct`: **`3.0%`** | Exits at a fixed `3.0%` drop from entry price (or `15:10 IST` EOD). |
| **Speed / Min-Risk Filters** | `min_speed = 0.0`, `min_risk_pct = 0.0` | No extra speed or min-risk filter applied. |
| **Entry Cutoff & EOD Square-Off** | `14:00 IST` / `15:10 IST` | No new entries after `14:00 IST`; all open trades closed by `15:10 IST`. |

### B. Position Sizing, Concurrency & Risk Controls
- **Max Concurrency:** **`2`** simultaneous open trades (never 2 trades in the same symbol).
- **Risk per Trade:** **`0.50%`** of total equity per trade (`Qty = min(Max_Margin_Qty, (Total_Equity × 0.50%) / SL_Distance)`).
- **Margin Cap:** `4.5x` MIS leverage shared across open slots (`(Cash + 90% Pledged ETF) × 4.5 / 2` per slot).
- **Monthly Circuit Breaker:** **`-5.0%` Monthly Halt** — if total trading equity drops `5.0%` or more from month-start, intraday BOF trading halts until the 1st of the next month.

### C. Capital Split & One-Way Rebalancing (`50% Cash + 50% Nifty Next 50 ETF`)
1. **Initial Setup (`50:50`):** `50%` in Intraday Cash + `50%` in **Nifty Next 50 ETF** (`JUNIORBEES` / `NIFTYBEES` equivalent, **pledged** in Zerodha for `~90%` collateral margin).
2. **One-Way `Cash → ETF` Sweep Only:** Move excess Cash into ETF **only** when `(Cash% - ETF%) > 10%` (Cash `> 55%` vs ETF `< 45%`), bringing the split back to `50:50` (with `0.12%` ETF buy charges + `₹35.40` pledge fee).
3. **Never Sell ETF:** ETF is never sold during intraday drawdowns (avoids STCG/LTCG tax and sell/unpledge fees).
4. **Outside Cash Top-Up (`< ₹20,000`):** If `ETF - Cash` is positive and `< ₹20,000`, top up Intraday Cash externally (mostly in early years).

---

## 2. Verified 10.9-Year Performance (`2016-01` – `2026-11`, `₹1,00,000` Start)

*Includes Zerodha intraday friction on every trade + `31.2%` Indian FY speculative income tax (March-end with loss carry-forward).*

| Model | Post-Tax Final Equity | Total Invested | True CAGR | Max DD | Worst Year | 3Y Roll Min | Sharpe / Calmar |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Realistic One-Way Rebalance** | **₹2,82,33,646** (`₹1.49Cr` Cash / `₹1.34Cr` ETF) | ₹2,34,300 (`12x` top-ups) | **`55.1%`** | `52.9%` | `-34.9%` | `+17.1%` | `1.41` / `1.04` |
| **Idealized Monthly `50:50` Reset** | **₹80,78,568** | ₹1,00,000 | **`49.5%`** | `57.7%` | `-46.1%` | `+10.7%` | — |

- **Realistic Rebalance Costs (`2016–2026`):** `21` one-way `Cash → ETF` sweeps total, costing **`₹11,665` total** over 10.9 years (`₹0` ETF capital gains tax).

---

## 3. Optional Conservative Variants Noted for Future Reference
- **`T3` (Lower Drawdown):** Adding a `-2.5%` Weekly CB cut Max DD from `52.9% → 39.5%` and Worst Year from `-34.9% → -19.9%` (`₹1.31 Cr`, `47.3%` CAGR, `Calmar 1.20`).
- **`SL = 0.30%` (Higher Sharpe):** Widening SL slightly to `VRZ + 0.30%` lifted Sharpe to `1.50` (`₹1.49 Cr`, `47.6%` CAGR, `Max DD 49.3%`).
