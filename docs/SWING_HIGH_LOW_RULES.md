# Swing High & Swing Low Identification Rules (5-Minute Chart)

*Note: This document covers only Swing High (`SH`) and Swing Low (`SL`) detection. Trend classification rules are excluded.*

---

## 1. Timeframe & Causal Lookback (Zero Lookahead)
- **Timeframe:** 5-minute (`5m`) candles.
- **Lookback Window:** Up to **300 bars** before the `BOF` failure candle (`revBarIdx`).
- **Zero Lookahead:** Only candles at or before `revBarIdx` are used. A pivot at bar `p` is only valid if its required right-side confirmation bars are already closed at or before `revBarIdx`.

---

## 2. ATR(14) Volatility Calculation
- **Metric:** 14-period Wilder-smoothed **Average True Range (`ATR(14)`)** computed from True Range:
  - `TR = max(High - Low, |High - PrevClose|, |Low - PrevClose|)`
  - First 14 valid bars use simple average; subsequent bars use `(PrevATR * 13 + TR) / 14`.
- **Opening & Closing Candle Exclusion:**
  - The **first candle (`09:15`)** and **last candle (`15:25`)** of every trading day are **skipped** in the `ATR(14)` calculation so opening/closing volatility spikes do not inflate `ATR`.
  - On `09:15` and `15:25`, the previous `ATR(14)` value is carried forward unchanged.

---

## 3. Pivot Bar Rules (Minimum 2 Bars + Minimum 3.0 × ATR(14))
- **Pivot (`2` bars each side):**
  - **Swing High (`SH`) candidate at bar `p`:** `High[p]` is strictly greater than the **2 bars to its left** (`p-2`, `p-1`) and greater than or equal to the **2 bars to its right** (`p+1`, `p+2`). *(Requires `p + 2 <= revBarIdx`.)*
  - **Swing Low (`SL`) candidate at bar `p`:** `Low[p]` is strictly less than the **2 bars to its left** (`p-2`, `p-1`) and less than or equal to the **2 bars to its right** (`p+1`, `p+2`). *(Requires `p + 2 <= revBarIdx`.)*
- **ATR Distance Filter (`3.0 × ATR(14)` — Required for All Swings):**
  - When a candidate is the **opposite** type from the previous swing (`SH` after `SL`, or `SL` after `SH`):
    - Measure `move = |CandidatePrice - LastSwingPrice|`.
    - Accept the swing **only if `move >= 3.0 × ATR(14)`** at bar `p` (whether it is a `2`-bar pivot or a `4`-bar pivot).
    - If **`move < 3.0 × ATR(14)`**, ignore the candidate.

---

## 4. Alternating Swing Rule (`SH → SL → SH → SL`)
- Swings strictly alternate between `SH` and `SL`.
- **First Swing:** The first valid `2`-bar pivot in the lookback window starts the sequence.
- **Same-Side Replacement:**
  - If a new `SH` occurs while the latest swing is already `SH` (no `SL` confirmed in between), replace the previous `SH` with the new one **only if** `NewHigh > LastSH`.
  - If a new `SL` occurs while the latest swing is already `SL` (no `SH` confirmed in between), replace the previous `SL` with the new one **only if** `NewLow < LastSL`.

---

## 5. Summary of Current Parameters
| Parameter | Current Value |
|---|---|
| Timeframe | `5m` |
| Lookback Window | `300` bars |
| Minimum Pivot Bars | `2` each side |
| Fallback Pivot Bars (when `< 3x ATR`) | `4` each side |
| ATR Period | `14` |
| ATR Multiplier | `3.0x` |
| Excluded ATR Candles | `09:15` and `15:25` |
