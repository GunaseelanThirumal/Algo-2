# Trend Identification Rules (5-Minute Market Structure)

*Companion to [SWING_HIGH_LOW_RULES.md](file:///C:/Guna/Antigravity/Algo-2/docs/SWING_HIGH_LOW_RULES.md).*

---

## 1. Evaluation Point & Display (Zero Lookahead)
- **Evaluated At:** The **breakout candle** (`s.tTouch`) using only swings confirmed up to that candle (up to `300` bars lookback, zero lookahead).
- **Displayed At:** The trend badge is drawn just above the **failure (`BOF`) candle** (`markerY - 26`).
- **Inputs:** The **last 3 Swing Highs** (`SH0, SH1, SH2` from oldest to newest) and **last 3 Swing Lows** (`SL0, SL1, SL2` from oldest to newest) from the causal 5-minute swing list.
- **Price Comparison:** Strict price comparisons (`>`, `<`, `<=`, `>=`) with **no ATR noise buffer** applied during trend comparison.

---

## 2. Classification Rules

1. **`INIT` (Insufficient Swings)**
   - Fewer than `3` Swing Highs **or** fewer than `3` Swing Lows exist in the lookback window up to the breakout candle.

2. **`UP` (Uptrend)**
   - All 3 Swing Highs are strictly rising: `SH2 > SH1 > SH0`
   - **AND** all 3 Swing Lows are strictly rising: `SL2 > SL1 > SL0`.

3. **`DN` (Downtrend)**
   - All 3 Swing Lows are strictly falling: `SL2 < SL1 < SL0`
   - **AND** all 3 Swing Highs are strictly falling: `SH2 < SH1 < SH0`.

4. **`SIDEWAYS` (4-Swing Range)**
   - Neither `UP` nor `DN`, **and** at least `6` swings exist, **and** all of the **last 4 swings** stay inside the prior `SH` and `SL` (`baseSH` and `baseSL`, the most recent `SH` and `SL` before those 4 swings):
     - Every `SH` in the last 4 swings satisfies `SH <= baseSH`
     - Every `SL` in the last 4 swings satisfies `SL >= baseSL`

5. **`TRANSITION` (4-Swing / Unconfirmed Reversal)**
   - Neither `UP`, `DN`, nor `SIDEWAYS` (structure broke or is mixed, and the 4-swing window has not yet formed 3 clean `SH` + 3 clean `SL` in the new direction).
