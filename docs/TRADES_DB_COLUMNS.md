# `trades` Table Column Reference (`output/bof_trend_pure.db`)

All `39` columns in the `trades` table explained in plain language.

---

## 1. Trade Identification & Signal Timing
| Column | Meaning |
|---|---|
| `symbol` | Stock ticker (e.g., `INFY`, `AXISBANK`). |
| `date` | Trading date (`YYYY-MM-DD`). |
| `year` | Trading year (`2016`–`2026`). |
| `bo_ts` | Timestamp of the **1st (breakout) candle** (`YYYY-MM-DD HH:MM`). |
| `ts_epoch` | Unix epoch timestamp of the **2nd (failure) candle** (used for chart deep-links `?ts=`). |
| `side` | Trade direction: `LONG` (at VRZ High) or `SHORT` (at VRZ Low). |
| `vrz` | The 30m+2h VRZ High/Low price level that was broken and failed. |

---

## 2. Trend & Alignment Columns
| Column | Meaning |
|---|---|
| `tr2` | `5m` swing trend at the breakout candle using **2-bar pivots**: `UP`, `DN`, `OTHER`, or `INIT`. |
| `tr5` | `5m` swing trend at the breakout candle using **5-bar pivots**: `UP`, `DN`, `OTHER`, or `INIT`. |
| `tr6` | `5m` swing trend at the breakout candle using **6-bar pivots**: `UP`, `DN`, `OTHER`, or `INIT`. |
| `a2` | **`1` if trend-aligned with 2-bar pivot, else `0`** (`1` when `LONG` + `tr2='UP'`, or `SHORT` + `tr2='DN'`). |
| `a5` | **`1` if trend-aligned with 5-bar pivot, else `0`** (`1` when `LONG` + `tr5='UP'`, or `SHORT` + `tr5='DN'`). |
| `a6` | **`1` if trend-aligned with 6-bar pivot, else `0`** (`1` when `LONG` + `tr6='UP'`, or `SHORT` + `tr6='DN'`). |
| `aligned` | Human-readable summary of which pivot sizes aligned (e.g., `YES (2,5,6)`, `YES (2)`, or `NO`). |

---

## 3. Order Prices, Fill, & Exit
| Column | Meaning |
|---|---|
| `entry` | Planned entry price (`0.1%` past VRZ: `vrz * 1.001` for `LONG`, `vrz * 0.999` for `SHORT`). |
| `sl` | Stop-loss price (`0.1%` beyond breakout candle: `b1.low * 0.999` for `LONG`, `b1.high * 1.001` for `SHORT`). |
| `tgt` | Fixed `3R` target price (`entry ± 3 * |entry - sl|`). |
| `in_ts` | Timestamp when the entry order filled (`-` if `UNFILLED`). |
| `out_ts` | Timestamp when the trade exited (`-` if `UNFILLED`). |
| `exit_px` | Actual exit price (`sl`, `tgt`, or `15:10` close for `EOD`; `0.0` if `UNFILLED`). |
| `qty` | Position size (shares), capped by `₹450,000` buying power and `₹1,000` max risk (`0` if `UNFILLED`). |
| `outcome` | Trade result: `TP` (hit `3R` target), `SL` (stopped out), `EOD` (squared off at `15:10 IST`), or `UNFILLED`. |

---

## 4. PnL & Friction
| Column | Meaning |
|---|---|
| `r` | Realized return in R-multiples (`+3.0` for `TP`, `-1.0` for `SL`, partial R for `EOD`, `0.0` for `UNFILLED`). |
| `gross` | Gross profit/loss in `₹` before charges. |
| `fric` | Total Zerodha MIS brokerage + statutory taxes/charges in `₹` (entry + exit). |
| `net` | Net profit/loss in `₹` (`gross - fric`). |

---

## 5. Risk, MFE (Before Exit), & Same-Day Max Height
| Column | Meaning |
|---|---|
| `risk_pts` | Stop-loss distance in points (`|entry - sl|`). |
| `risk_pct` | Stop-loss distance as `%` of entry (`risk_pts / entry * 100`). |
| `tgt_pct` | `3R` target distance as `%` of entry (`3 * risk_pct`). |
| `mfe_pts` | Max favorable height in points reached **while the trade was open** (before `SL`/`EOD`/`TP`). |
| `mfe_r` | Max favorable height in R-multiples **before exit** (`mfe_pts / risk_pts`). |
| `mfe_pct` | Max favorable height as `%` of entry **before exit** (`mfe_pts / entry * 100`). |
| `day_max_pts` | Max favorable height in points reached **across the entire trading day up to `15:10 IST`** (even if `TP` or `SL` hit earlier). |
| `day_max_r` | Same-day max favorable height in R-multiples (`day_max_pts / risk_pts`). |
| `day_max_pct` | Same-day max favorable height as `%` of entry (`day_max_pts / entry * 100`). |

---

## 6. Previous Immediate Swing Targets (Zero Lookahead from Breakout Candle)
| Column | Meaning |
|---|---|
| `prev_swing_1` | Nearest confirmed prior `2`-bar Swing High above `entry` (for `LONG`) or Swing Low below `entry` (for `SHORT`), evaluated strictly at `b1` (zero lookahead). `NULL` if none exists in the 300-bar lookback. |
| `prev_swing_1_pct` | Distance from `entry` to `prev_swing_1` in `%` (`|prev_swing_1 - entry| / entry * 100`). |
| `prev_swing_2` | Populated **only when `prev_swing_1_pct < 0.5%`**: next earlier confirmed Swing High `> prev_swing_1` (for `LONG`) or Swing Low `< prev_swing_1` (for `SHORT`). `NULL` otherwise. |
| `prev_swing_2_pct` | Distance from `entry` to `prev_swing_2` in `%` (`|prev_swing_2 - entry| / entry * 100`). |
