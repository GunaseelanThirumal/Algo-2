# BOF_Pure Strategy Documentation & Parameter Reference (SSRN-5851462)

> **Source Paper:** *BOF - Breakout Failure in Financial Markets: A Behavioural and Structural Analysis Using Visible Reversal Zones - VRZ* — Suresh Duraisamy (`ssrn-5851462.pdf`).
> **Branch:** `BOF_Pure` (completely independent of all prior `HTF S&R` / `TTF` / `V3` ideas).
> **Companion Audit Doc:** [BOF_PURE_MANUAL_CHECKLIST.md](BOF_PURE_MANUAL_CHECKLIST.md).

---

## 1. Core Strategy Concept (Plain Language)

Many breakouts beyond a well-known turning point are caused by emotional chasing (FOMO), stop-loss clusters, or short-lived liquidity spikes — not genuine institutional strength. When price breaks out of a **Visible Reversal Zone (VRZ)** and **immediately** snaps back inside on the very next candle while engulfing the breakout candle's opposite extreme, breakout traders are trapped. Their forced exits fuel a sharp reversal in the opposite direction, creating an asymmetric **`3R`** reward-to-risk opportunity.

The core model is **100% indicator-free**: it uses only **price structure, candle closes, and wick extremes** across two timeframes:
- **`30-minute` chart:** identifies meaningful historical turning points (**VRZ**).
- **`5-minute` chart:** detects the fresh breakout, immediate failure, entry, stop-loss, and target.

---

## 2. Step-by-Step Strategy Rules (Exact Mathematical Specification)

### Step 1 — Build 30-Minute Bars & Identify VRZ Pivots (Sec. 4.2, 8, 12.8)
5-minute session candles are causally aggregated into 30-minute bars anchored at `09:15 IST` (`09:15–09:45`, `09:45–10:15`, …, `14:45–15:15`, `15:15–15:30`).

Using `vrz_fractal_depth = d` (default **`d = 2`**, i.e., 5-candle formation: 2 left + 1 middle + 2 right):
- **VRZ Low (V-shaped support pivot):**
  - `L(mid) < L(mid-2)`, `L(mid) < L(mid-1)`, `L(mid) < L(mid+1)`, `L(mid) < L(mid+2)`
  - Uses **full candle Low (including wick)**.
- **VRZ High (Inverse V-shaped resistance pivot):**
  - `H(mid) > H(mid-2)`, `H(mid) > H(mid-1)`, `H(mid) > H(mid+1)`, `H(mid) > H(mid+2)`
  - Uses **full candle High (including wick)**.
  - *(PDF typo note: p. 20 prints `<` instead of `>`; prose on pp. 11 and 20 explicitly defines "highest high among all five candles.")*
- **Zero-lookahead confirmation:** A pivot at index `mid` becomes active **only after 30m bar `mid + d` closes**, and is visible only to **subsequent** 5-minute bars.
- **No fixed count of VRZ points:** Unlike external S&R systems, the paper sets **no** rule requiring 3 highs + 3 lows.
- **Zone construction (`vrz_zone_mode`):**
  - `"pivot_pair"` *(default)*: One active band `[latest confirmed VRZ Low, latest confirmed VRZ High]`, valid when `VRZ Low < VRZ High`.
  - `"middle_candle"`: Two active bands — the `[Low, High]` of the latest VRZ Low pivot candle and the `[Low, High]` of the latest VRZ High pivot candle.
  - `"pct_band"`: Two thin bands `pivot ± (pivot × vrz_band_pct)` around the latest VRZ Low and latest VRZ High.

### Step 2 — Detect Fresh Breakout on 5m Candle `t` (Sec. 4.3, 5, 9.1, 10.1, 12.1)
Evaluated only on **closed** 5-minute bars strictly before `eod_time` (`15:10 IST`). Candle `t-1` must belong to the same trading day.

- **Upside Breakout (candidate `SHORT` BOF):**
  - `Close(t) > VRZ_High` AND *(if `require_fresh_breakout`)* `Close(t-1) <= VRZ_High`
- **Downside Breakout (candidate `LONG` BOF):**
  - `Close(t) < VRZ_Low` AND *(if `require_fresh_breakout`)* `Close(t-1) >= VRZ_Low`
  - *(PDF typo note: p. 17 prints `C_t > VRZ_low`; prose on pp. 6, 12, 13, 17, 21 explicitly says closing **below** `VRZ_low`.)*
- **Wick rule:** Both `Close(t)` and `Close(t-1)` are **strictly closing prices — wicks are ignored**. A wick spike poking outside the VRZ does **not** trigger a breakout (and a wick on `t-1` does **not** disqualify a fresh breakout on `t`).

### Step 3 — Confirm Immediate Next-Bar Failure on 5m Candle `t+1` (Sec. 4.4, 9.2–9.3, 10.2–10.3, 12.2, 13.3)
Must occur on the **exact next 5-minute candle (`t+1`)** of the same trading day.

1. **Close back inside VRZ:**
   - **SHORT BOF:** `Close(t+1) < VRZ_High` *(and if `require_strict_inside_vrz=True`, also `> VRZ_Low`)*
   - **LONG BOF:** `Close(t+1) > VRZ_Low` *(and if `require_strict_inside_vrz=True`, also `< VRZ_High`)*
2. **Structure break against breakout candle `t` (uses full wick extreme of `t`!):**
   - **SHORT BOF:** `Close(t+1) < Low(t)` *(failure **close** strictly below breakout candle's full **low**, incl. lower wick)*
   - **LONG BOF:** `Close(t+1) > High(t)` *(failure **close** strictly above breakout candle's full **high**, incl. upper wick)*
3. **One BOF per VRZ per side (Sec. 14.6, 16.5.B):** Max `1` `SHORT` BOF and `1` `LONG` BOF per `zone_id` (configurable via `max_bof_per_vrz_side`).

### Step 4 — Optional 3rd-Candle Confirmation (Sec. 4.4, p. 7)
When `require_third_candle_confirm = True`:
- **SHORT BOF:** Candle `t+2` must close strictly below `Close(t+1)`.
- **LONG BOF:** Candle `t+2` must close strictly above `Close(t+1)`.
- Entry shifts one bar forward to the **open of candle `t+3`** (zero lookahead).

### Step 5 — Entry, Stop-Loss, Target & Position Sizing (Sec. 12.5–12.6, 13.4–13.6, 14.1–14.3)
- **Entry Fill:**
  - `"next_open"` *(default, zero-lookahead)*: exact **Open** of the next 5m candle (`t+2`, or `t+3` if 3rd-candle confirm is enabled).
  - `"failure_close"`: literal paper formula, fills at `Close(t+1)` (or `Close(t+2)` with 3rd-candle confirm).
- **Stop-Loss (never widened):**
  - `"failure_candle"` *(default, Sec. 12.5 & 14.8 summary)*: `High(t+1)` for Short, `Low(t+1)` for Long.
  - `"two_bar_extreme"` *(optional)*: `max(High(t), High(t+1))` for Short, `min(Low(t), Low(t+1))` for Long.
  - Optional percentage buffer: `sl_buffer_pct` widens SL away from the extreme by `× (1 ± sl_buffer_pct)`.
- **Risk per Share:** `R = |Entry − SL|` (skip trade if `R <= 0`).
- **Fixed Target:**
  - **SHORT:** `Target = Entry − (reward_r_multiple × R)` *(default `3R`)*
  - **LONG:** `Target = Entry + (reward_r_multiple × R)` *(default `3R`)*
- **Position Size (Sec. 14.3):**
  - `Qty = floor(fixed_money_risk ÷ R)` *(default `₹1,000` fixed risk per trade)*
  - If `max_capital` is set, also capped at `floor((max_capital × leverage) ÷ Entry)`.

### Step 6 — Exit Rules & Intraday Cutoff
Evaluated on every 5m bar from the entry bar onward:
1. **Same-bar conflict (`AMB`):** If a bar touches **both** SL and Target, exit conservatively at **SL** (`same_bar_conflict = True`).
2. **Stop-Loss:** Short `High >= SL`, Long `Low <= SL` → exit at `SL`.
3. **Target:** Short `Low <= Target`, Long `High >= Target` → exit at `Target`.
4. **EOD Square-Off (`15:10 IST`):** Any open trade is closed at the **`15:10`** bar's Close price (`exit_reason = "EOD"`). No new entries allowed at/after `15:10 IST`.
5. **15:10–15:30 IST:** No trading; bars are still ingested into the 30m resampler so `TD+1` VRZ pivots remain accurate.

---

## 3. Candle Quality Details & Paper Nuances

| Aspect | Explicit in Paper? | What the Paper Says | Exposed Config |
| :--- | :--- | :--- | :--- |
| **Candle Color** | No hard rule | Implied by structure break (`C_{t+1} < L_t` / `> H_t`) | `require_bof_candle_color` (default `False`) |
| **Wicks (Breakout)** | Yes — **ignored** | Wicks alone do not count as breakouts | Hard core rule (`Close` only) |
| **Wick Size (Quality)** | Qualitative only | Sec. 10.6: prefer *"clean body closes, not candles filled with long wicks"* | `max_bof_wick_ratio`, `min_bof_body_ratio`, `max_breakout_wick_ratio`, `min_breakout_body_ratio` |
| **Breakout Extension (`BEM`)** | Formula only (no cutoff) | `BEM(t) = \|Close(t) − VRZ_boundary\|`; smaller = higher failure odds (Sec. 12.3, 14.4) | `max_bem_pct`, `max_bem_vrz_ratio` |
| **Candle Length** | Qualitative only | Sec. 15.6: avoid unusually large breakout candles | `max_breakout_range_pct` |
| **Market Regime** | Qualitative only | Sec. 17.1: Uptrend → Long only; Downtrend → Short only; Ranging → both | `regime_filter` (`"none"` / `"swing_structure"`) |

---

## 4. Key Performance Metrics (Sec. 12.4, 12.7, 16.2)

- **Probability of Breakout Failure:** `P(BOF) = NBOF / NBO`
- **Paper Formula Expectancy:** `E = (Win Rate × RR) − (Loss Rate × 1)` *(assumes every win reaches full `+RR` and every loss hits `-1R`)*
- **Realized Avg R / Trade:** `mean(trade.r_multiple)` *(true average accounting for EOD exits that close below `+3R` or above `-1R`)*

> **Why Formula Expectancy and Realized Avg R can diverge:** In Q1 2026 baseline, `E = +0.1627R` (WR `29.07%`), while Realized Avg R was **`-0.0649R`** because `787 / 4,118` (`19.1%`) trades hit the `15:10 IST` EOD cutoff before reaching `+3R`. Always judge experiments by **Realized Avg R, Profit Factor, Post-Tax PnL, and Max DD** — not Formula Expectancy alone.

---

## 5. Chronological Execution Flowchart (IST)

```mermaid
flowchart TD
    A["Warmup (2025-12-01..2025-12-31) + Live 09:15 IST<br/>Ingest closed 5m bars into 30m resampler"] --> B["Every 30m close (09:45..15:30)<br/>Confirm 5-bar V-shape VRZ Low &amp; High<br/>(active only after bar t+2 closes)"]
    B --> C["5m bar close t (&lt; 15:10 IST)<br/>Fresh breakout close outside VRZ?<br/>(wicks ignored; optional BEM/wick/range/regime filters)"]
    C --> D["Next 5m bar close t+1 (&lt; 15:10 IST)<br/>Close back inside VRZ AND break BO extreme?<br/>(Short &lt; L_t, Long &gt; H_t; max 1 BOF/VRZ/side)"]
    D --> E{"3rd-candle confirm<br/>enabled?"}
    E -- No --> F["Next 5m bar OPEN t+2 (&lt; 15:10 IST)<br/>Fill trade · Size = Risk ÷ |Entry − SL|"]
    E -- Yes --> E2["5m bar close t+2: continues past t+1 close?<br/>If yes → fill at t+3 OPEN"]
    E2 --> F
    F --> G["Each 5m bar: SL-first conflict check<br/>SL = failure extreme · Target = Entry ± 3R"]
    G --> H["15:10 IST Cutoff<br/>Block new entries · Square off open trades"]
    H --> I["15:10–15:30 IST<br/>No trading · Resample remaining bars for TD+1 VRZ"]
```

---

## 6. Complete Configurable Parameter Reference (All 32 Fields)

Every field in `BOFPureConfig` (`bof_pure/models.py`) and its CLI flag in `run_bof_pure.py`:

### A. 30-Minute VRZ & Session Resampling (8 Fields)

| Config Field | CLI Flag | Type / Values | Default | Effect | Paper Ref |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `vrz_fractal_depth` | `--vrz-fractal-depth` | `int >= 1` | `2` | Candles required on each side of pivot (`2` = 5-bar V-shape, `3` = 7-bar wider V-shape) | Sec. 8, 12.8 |
| `vrz_strict_inequality` | `--vrz-non-strict` *(sets False)* | `bool` | `True` | `True`: strict `<` / `>`; `False`: allows `<=` / `>=` ties | Sec. 12.8 |
| `vrz_zone_mode` | `--vrz-zone-mode` | `pivot_pair` \| `middle_candle` \| `pct_band` | `pivot_pair` | How active VRZ band `[low, high]` is constructed from confirmed 30m pivots | Sec. 4.2, 8, 12.1 |
| `vrz_band_pct` | `--vrz-band-pct` | `float` | `0.001` | Half-width fraction around pivot (`0.001` = ±0.10%); used only with `pct_band` | Sec. 8 |
| `session_start_hour` | *(config field)* | `int` | `9` | Session open hour (IST) for 30m bucket anchoring | — |
| `session_start_minute` | *(config field)* | `int` | `15` | Session open minute (IST) for 30m bucket anchoring | — |
| `include_partial_eod_bar` | `--no-partial-eod-bar` *(sets False)* | `bool` | `True` | Include the `15:15–15:30 IST` partial 30m bar in VRZ pivot detection | Rule 3 |
| `exclude_evening_sessions` | `--exclude-evening-sessions` | `bool` | `False` | Skip special evening sessions (e.g., Muhurat trading) | — |

### B. Breakout & Failure Logic (4 Fields)

| Config Field | CLI Flag | Type / Values | Default | Effect | Paper Ref |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `require_fresh_breakout` | `--allow-non-fresh-breakout` *(sets False)* | `bool` | `True` | Require `Close(t-1)` inside/at boundary so `t` is the *first* close outside | Sec. 5, 12.1 |
| `require_strict_inside_vrz` | `--allow-outside-opposite-vrz` *(sets False)* | `bool` | `True` | Require failure close strictly inside both boundaries (`low < C_{t+1} < high`) | Sec. 9.2, 10.2 |
| `require_structure_break` | `--no-structure-break` *(sets False)* | `bool` | `True` | Require `C_{t+1} < L_t` (Short) / `C_{t+1} > H_t` (Long) | Sec. 9.3, 12.2 |
| `require_third_candle_confirm` | `--require-third-candle-confirm` | `bool` | `False` | Require `t+2` close past `t+1` close; enters at `t+3` open | Sec. 4.4 |

### C. Optional Candle Quality, Wick & BEM Filters (8 Fields)

| Config Field | CLI Flag | Type / Values | Default | Effect | Paper Ref |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `require_bof_candle_color` | `--require-bof-candle-color` | `bool` | `False` | Force bearish failure candle for Short (`C<O`) and bullish for Long (`C>O`) | Sec. 10.6 |
| `max_bof_wick_ratio` | `--max-bof-wick-ratio` | `float \| None` | `None` | Max `(range − body) / range` allowed on failure candle (e.g. `0.40`) | Sec. 10.6 |
| `min_bof_body_ratio` | `--min-bof-body-ratio` | `float \| None` | `None` | Min `body / range` required on failure candle (e.g. `0.50`) | Sec. 10.6 |
| `max_breakout_wick_ratio` | `--max-breakout-wick-ratio` | `float \| None` | `None` | Max `(range − body) / range` allowed on breakout candle | Sec. 10.6 |
| `min_breakout_body_ratio` | `--min-breakout-body-ratio` | `float \| None` | `None` | Min `body / range` required on breakout candle | Sec. 10.6 |
| `max_bem_pct` | `--max-bem-pct` | `float \| None` | `None` | Max `\|C_t − boundary\| / boundary` (e.g. `0.003` = `0.30%`) | Sec. 12.3, 14.4 |
| `max_bem_vrz_ratio` | `--max-bem-vrz-ratio` | `float \| None` | `None` | Max `\|C_t − boundary\| / (VRZ_high − VRZ_low)` (e.g. `0.25`) | Sec. 12.3, 15.4 |
| `max_breakout_range_pct` | `--max-breakout-range-pct` | `float \| None` | `None` | Max `(H_t − L_t) / C_t` on breakout candle (e.g. `0.01` = `1.0%`) | Sec. 15.6 |

### D. Overtrading & Market Regime (2 Fields)

| Config Field | CLI Flag | Type / Values | Default | Effect | Paper Ref |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `max_bof_per_vrz_side` | `--max-bof-per-vrz-side` | `int` | `1` | Max BOF signals allowed per `(VRZ zone, direction)` pair | Sec. 14.6, 16.5.B |
| `regime_filter` | `--regime-filter` | `none` \| `swing_structure` | `none` | `swing_structure`: 30m HH+HL → Long only; LH+LL → Short only; Ranging → both | Sec. 17.1 |

### E. Execution, Risk, Reward & Session Timing (10 Fields)

| Config Field | CLI Flag | Type / Values | Default | Effect | Paper Ref |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `entry_fill_mode` | `--entry-fill-mode` | `next_open` \| `failure_close` | `next_open` | Fill at next 5m bar open (realistic) or failure bar close (literal paper) | Sec. 13.4, Rule 12 |
| `sl_anchor` | `--sl-anchor` | `failure_candle` \| `two_bar_extreme` | `failure_candle` | Place SL at `t+1` extreme or `max/min(t, t+1)` extreme | Sec. 12.5, 14.8 |
| `sl_buffer_pct` | `--sl-buffer-pct` | `float` | `0.0` | Optional fraction buffer outside SL extreme (e.g. `0.0005` = `0.05%`) | — |
| `reward_r_multiple` | `--reward-r-multiple` | `float` | `3.0` | Fixed target multiple (`Entry ± RR × R`) | Sec. 12.6, 15.2 |
| `fixed_money_risk` | `--fixed-money-risk` | `float` | `1000.0` | Fixed ₹ risk per trade used in `Qty = floor(risk / \|Entry − SL\|)` | Sec. 14.3 |
| `max_capital` | `--max-capital` | `float \| None` | `None` | Optional notional cap per trade (`max_capital × leverage / Entry`) | — |
| `leverage` | `--leverage` | `float` | `1.0` | Leverage multiplier used only when `max_capital` is set | — |
| `allow_multiple_open_positions` | `--allow-multiple-open-positions` | `bool` | `False` | Allow >1 simultaneous trade on the same symbol | — |
| `eod_time` | `--eod-time` | `HH:MM` (IST) | `"15:10"` | Intraday new-entry cutoff and forced square-off time | Rule 3 |
| `min_entry_price` | `--min-entry-price` | `float` | `0.0` | Skip entries below this share price (e.g. `100`) | Rule 1 |

---

## 7. Completed Q1 2026 Benchmarks (Full Universe, 730 Active Symbols)

| Variant | NBO | NBOF (`P(BOF)`) | Trades | W : L (EOD) | Win Rate | Realized Avg R | Gross PnL (₹1k Risk) | PF |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Baseline** (`next_open`, `3R`, no 3rd candle) | 54,301 | 4,261 (7.85%) | 4,118 | 1,197 : 2,921 (787) | 29.07% | `-0.0649R` | `-₹266,417` | **0.903** |
| **3rd-Candle Confirm** (`t+2` confirm, `t+3` open) | 56,264 | 1,915 (3.40%) | 1,827 | 619 : 1,208 (584) | **33.88%** | `-0.0700R` | `-₹128,459` | 0.882 |

---

## 8. One-by-One Experimentation Playbook

Run **one change at a time** against the Baseline and record `Trades`, `Win Rate`, `EOD %`, `Realized Avg R`, `PF`, and `Gross/Post-Tax PnL`:

```powershell
# 1. Small BEM (0.30% max extension)
python run_bof_pure.py --max-bem-pct 0.003 --workers 6 --out-csv output/BOF_Pure/exp_bem_030.csv

# 2. Tight BEM (0.15% max extension)
python run_bof_pure.py --max-bem-pct 0.0015 --workers 6 --out-csv output/BOF_Pure/exp_bem_015.csv

# 3. Clean Failure Candle (wick <= 40%)
python run_bof_pure.py --max-bof-wick-ratio 0.40 --workers 6 --out-csv output/BOF_Pure/exp_bof_wick_40.csv

# 4. Two-bar Extreme Stop-Loss (protects against breakout candle spike)
python run_bof_pure.py --sl-anchor two_bar_extreme --workers 6 --out-csv output/BOF_Pure/exp_sl_2bar.csv

# 5. Lower Target Multiple (2R instead of 3R to reduce 15:10 EOD truncation)
python run_bof_pure.py --reward-r-multiple 2.0 --workers 6 --out-csv output/BOF_Pure/exp_rr_2.csv

# 6. Regime-Aligned Only (Sec. 17.1)
python run_bof_pure.py --regime-filter swing_structure --workers 6 --out-csv output/BOF_Pure/exp_regime.csv

# 7. Wider VRZ Pivot (7-bar fractal: 3 left + 1 mid + 3 right)
python run_bof_pure.py --vrz-fractal-depth 3 --workers 6 --out-csv output/BOF_Pure/exp_vrz_d3.csv

# 8. Alternate VRZ Zone Mode (middle_candle or pct_band)
python run_bof_pure.py --vrz-zone-mode middle_candle --workers 6 --out-csv output/BOF_Pure/exp_zone_mid.csv
python run_bof_pure.py --vrz-zone-mode pct_band --vrz-band-pct 0.001 --workers 6 --out-csv output/BOF_Pure/exp_zone_pct.csv

# 9. Minimum Share Price >= Rs 100
python run_bof_pure.py --min-entry-price 100 --workers 6 --out-csv output/BOF_Pure/exp_minpx_100.csv

# 10. Max Breakout Candle Range <= 1.0% (Sec. 15.6)
python run_bof_pure.py --max-breakout-range-pct 0.01 --workers 6 --out-csv output/BOF_Pure/exp_bo_rng_1pct.csv
```

After any run, build its interactive ledger & charts with:
```powershell
python build_bof_pure_ledger_html.py --csv output/BOF_Pure/<exp>.csv --out-html output/BOF_Pure/<exp>.html --charts-dir charts_<exp>
python build_bof_pure_charts.py --csv output/BOF_Pure/<exp>.csv --out-dir output/BOF_Pure/charts_<exp> --workers 6
```

---

## 9. Zero-Lookahead Confirmation Gate & File Map

- **Verified:** `t+2` 30m pivot confirmation (no future VRZ), chronological intraday signal order, `next_open` realistic fill timing, conservative **SL-first** same-bar conflict resolution, and prefix-invariance unit tests (`python -m unittest tests/test_bof_pure_causal.py -v` → **8/8 passing**).
- **Codebase Files:**
  - `bof_pure/models.py` — Config & data models (all 32 parameters)
  - `bof_pure/vrz.py` — Causal 30m VRZ pivot detector & swing regime classifier
  - `bof_pure/engine.py` — 5m breakout/failure engine, sizing, exits, metrics
  - `run_bof_pure.py` — Parallel CLI runner
  - `build_bof_pure_ledger_html.py` — Interactive dark-theme HTML ledger builder
  - `build_bof_pure_charts.py` — Offline TradingView-style Canvas chart builder with replay, audit, yellow lines, and manual review
  - `tests/test_bof_pure_causal.py` — Unit & zero-lookahead tests
