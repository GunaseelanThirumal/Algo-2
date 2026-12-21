# `bof_trend_pure` — 3-Candle BOF + Swing Structure Trend

## Strategy Rules
1. **VRZ Levels (`30m + 2h`):** 3 Highest & 3 Lowest levels (`HTFSRConfig.v3_bof_preset`), zero lookahead.
2. **Trend (`5m` Swing Structure):** Evaluated causally up to the breakout (`b1`) candle using strictly the last 3 Swing Highs and 3 Swing Lows (`UP` = rising SH & SL; `DN` = falling SH & SL; `SIDEWAYS` = 4 swings inside prior SH/SL; `TRANSITION` = otherwise). See [SWING_HIGH_LOW_RULES.md](../docs/SWING_HIGH_LOW_RULES.md) and [TREND_IDENTIFICATION_RULES.md](../docs/TREND_IDENTIFICATION_RULES.md).
3. **3-Candle BOF Pattern:**
   - **Long (`UP` trend on VRZ High):** `b1` Red (`open > VRZ > close`), immediate `b2` Green (`close > b1.high`), `b3` Green close confirmation (`< 15:10 IST`).
   - **Short (`DN` trend on VRZ Low):** `b1` Green (`open < VRZ < close`), immediate `b2` Red (`close < b1.low`), `b3` Red close confirmation (`< 15:10 IST`).
4. **Execution:** Entry `0.1%` past VRZ, Stop Loss `0.1%` beyond `b1` Low/High, `3R` Target, `15:10 IST` EOD square-off, `₹100,000` capital, `4.5×` leverage, `1%` max risk per trade.

## Usage
```powershell
python bof_trend_pure/run_bof_trend_pure.py --years 2016-2026 --workers 10
```

## Verified Backtest Results (Nifty 100, `2016–2026`)
- **All Signals (no trend filter):** `5,250` signals, `3,865` filled, `32.2%` WR, `-43.60R`, Net `-₹6,11,565.14`
- **Trend-Aligned (`2-Bar Pivot`):** `1,352` signals, `972` filled, `31.8%` WR, `-44.85R`, Net `-₹1,90,151.23`
- **Trend-Aligned (`5-Bar Pivot`):** `1,124` signals, `837` filled, `32.5%` WR, `-25.77R`, Net `-₹1,49,435.11`
- **Trend-Aligned (`6-Bar Pivot`):** `1,046` signals, `785` filled, `33.0%` WR, `-22.72R`, Net `-₹1,38,801.88`
