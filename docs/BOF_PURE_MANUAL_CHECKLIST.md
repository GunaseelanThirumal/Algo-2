# BOF_Pure Manual Trade Verification Checklist (SSRN-5851462)

Use this checklist to manually verify **any single trade** from `output/BOF_Pure/bof_pure_ledger_2026_Jan_Mar.html` (or `.csv`) on a TradingView / broker chart.

If a trade fails **any** mandatory check (`[ ]`), flag the **Symbol, Date, Entry Time, and Check ID** (e.g., `B3`, `C2`, `E4`) so we can inspect and fix the algorithm.

---

## Quick Reference: Timeframes & Settings (Default Baseline)

| Setting | Baseline Value | Where in CSV / Ledger |
| :--- | :--- | :--- |
| **HTF (VRZ Zones)** | `30-minute` chart (anchored at `09:15 IST`) | `VRZ Low`, `VRZ High`, `VRZ ID` |
| **LTF (Signals & Trades)** | `5-minute` chart | `BO Time`, `Fail Time`, `Entry`, `Exit` |
| **Warmup Data** | Loaded from `2025-12-01` before `2026-01-01` | — |
| **Zone Mode** | `pivot_pair` (`[latest VRZ Low, latest VRZ High]`) | `VRZ Low`, `VRZ High` |
| **Entry Timing** | Next 5m bar **Open** (`t+2`) | `Entry`, `Entry Px` |
| **Stop-Loss Anchor** | Failure candle (`t+1`) extreme (**no buffer**) | `SL Px` |
| **Target** | Fixed **`3R`** (`Entry ± 3 × Risk`) | `Tgt (3R)` |
| **Same-Bar Conflict** | Conservative **SL-first** | `AMB` |
| **Position Sizing** | `floor(Fixed Money Risk ÷ |Entry − SL|)` (`₹1,000` default) | `Qty` |
| **Max Trades per VRZ** | `1` Long + `1` Short per `VRZ ID` | `VRZ ID`, `Dir` |
| **EOD Cutoff / Exit** | **`15:10 IST`** (no new entries at/after `15:10`) | `Entry`, `Exit`, `Reason` |

---

## Part A — 30-Minute VRZ Zone Verification (Check on `30m` Chart)

Open the **30-minute chart** anchored to NSE session start (`09:15–09:45`, `09:45–10:15`, ..., `14:45–15:15`, `15:15–15:30`).

- [ ] **A1. VRZ Low (V-Shaped Pivot):** Find the 30m candle whose **Low** equals `VRZ Low`. Its **Low** must be **strictly lower** than the **2 candles on the left** AND the **2 candles on the right**:
  - `L(mid) < L(mid-2)`, `L(mid) < L(mid-1)`, `L(mid) < L(mid+1)`, `L(mid) < L(mid+2)`
  - *Includes wicks (full candle Low).*
- [ ] **A2. VRZ High (Inverse V-Shaped Pivot):** Find the 30m candle whose **High** equals `VRZ High`. Its **High** must be **strictly higher** than the **2 candles on the left** AND the **2 candles on the right**:
  - `H(mid) > H(mid-2)`, `H(mid) > H(mid-1)`, `H(mid) > H(mid+1)`, `H(mid) > H(mid+2)`
  - *Includes wicks (full candle High).*
  - *(Note: SSRN-5851462 p. 20 has a printed typo `<`; the prose on pp. 11 & 20 specifies highest high.)*
- [ ] **A3. No Lookahead on Confirmation Time:** Both pivots must already be **completely confirmed strictly BEFORE** the 5m breakout candle starts.
  - Confirmation happens only when the **`mid + 2` (2nd right-side) 30m candle has CLOSED**.
- [ ] **A4. Latest Active Pair & Valid Band:** `VRZ Low` and `VRZ High` must be the **most recent** confirmed Low and High pivots as of the breakout candle, with `VRZ Low < VRZ High`.
- [ ] **A5. Prior-Day Warmup Allowed:** Pivots formed on earlier trading days (including the `15:15–15:30` partial bar) are valid for today.

---

## Part B — 5-Minute Breakout Candle `t` (Check on `5m` Chart)

Switch to the **5-minute chart**. Enable the hidden columns `BO Time` and `Fail Time` via **`Columns ▾`** in the HTML ledger if needed.

- [ ] **B1. Previous Candle (`t-1`) Was Same Session Day:** Candle `t-1` must be from the **same trading day** as candle `t` (no overnight gap-bar breakouts).
- [ ] **B2. Previous Candle (`t-1`) Closed Inside/At Boundary (`Fresh Breakout`):**
  - For **SHORT BOF** (upside breakout): `Close(t-1) <= VRZ High`
  - For **LONG BOF** (downside breakout): `Close(t-1) >= VRZ Low`
  - **Wicks on `t-1` are IGNORED.** Even if `t-1` poked outside with a wick, it still passes as long as its *close* was inside or at the boundary.
- [ ] **B3. Breakout Candle (`t`) Closed Strictly Outside VRZ:**
  - For **SHORT BOF** (upside breakout): `Close(t) > VRZ High`
  - For **LONG BOF** (downside breakout): `Close(t) < VRZ Low`
  - **Wicks alone do NOT qualify.** A spike above/below the boundary that closes back inside is NOT a breakout.
  - *(Note: SSRN-5851462 p. 17 has a printed typo `C_t > VRZ_low`; prose on pp. 6, 12, 13, 17, 21 specifies closing below VRZ Low.)*
- [ ] **B4. Before EOD Cutoff:** Breakout candle `t` open timestamp must be **strictly before `15:10 IST`**.

---

## Part C — 5-Minute Failure Candle `t+1` (Check on `5m` Chart)

Must be the **EXACT next 5-minute candle** immediately after breakout candle `t` (same trading day).

- [ ] **C1. Immediate Next Bar:** `Fail Time` = `BO Time + 5 minutes` (no gap of 1+ candles in between).
- [ ] **C2. Closes Strictly Back Inside VRZ Band (`require_strict_inside_vrz = True`):**
  - **SHORT BOF:** `VRZ Low < Close(t+1) < VRZ High`
  - **LONG BOF:** `VRZ Low < Close(t+1) < VRZ High`
  - *Strictly using closing price — touching inside with a wick is NOT enough.*
- [ ] **C3. Breaks Breakout Candle's Opposite Extreme (Structure Break):**
  - **SHORT BOF:** `Close(t+1) < Low(t)` — failure candle **close** strictly below breakout candle's **full low (including lower wick)**.
  - **LONG BOF:** `Close(t+1) > High(t)` — failure candle **close** strictly above breakout candle's **full high (including upper wick)**.
- [ ] **C4. Before EOD Cutoff:** Failure candle `t+1` open timestamp must be **strictly before `15:10 IST`**.
- [ ] **C5. One BOF per VRZ per Side:** Verify no **earlier** BOF signal with the **same `VRZ ID` AND same `Dir`** already fired before this trade. (One `LONG` and one `SHORT` *are* allowed on the same `VRZ ID`.)
- [ ] **C6. No Color Mandate (Baseline):** Candle color (red/green) is **not** strictly checked in baseline (though C3 naturally makes Short failures red and Long failures green almost always).

---

## Part D — Entry, Sizing, Stop-Loss & Target

- [ ] **D1. Entry Time & Price (`next_open`):**
  - `Entry Time` = `Fail Time + 5 minutes` (open of candle `t+2`), **strictly before `15:10 IST`**.
  - `Entry Price` = exact **Open** of candle `t+2`.
- [ ] **D2. Single Open Position per Symbol:** No other trade on the **same symbol** was already open at `Entry Time`.
- [ ] **D3. Stop-Loss Price (`SL Px`):**
  - **SHORT BOF:** `SL Px` = exact **High** of failure candle `t+1` *(includes upper wick)*.
  - **LONG BOF:** `SL Px` = exact **Low** of failure candle `t+1` *(includes lower wick)*.
  - SL is **never widened** after entry.
- [ ] **D4. Valid Positive Risk:**
  - **SHORT BOF:** `SL Px > Entry Px` (`Risk = SL Px − Entry Px > 0`)
  - **LONG BOF:** `Entry Px > SL Px` (`Risk = Entry Px − SL Px > 0`)
- [ ] **D5. Fixed `3R` Target (`Tgt (3R)`):**
  - **SHORT BOF:** `Target = Entry Px − (3 × Risk)`
  - **LONG BOF:** `Target = Entry Px + (3 × Risk)`
- [ ] **D6. Position Size (`Qty`):**
  - `Qty = floor(1000 ÷ Risk)` *(using baseline `fixed_money_risk = ₹1,000`; in the HTML ledger you can toggle `Cap × Lev` or change Fixed Risk live).*
  - If `Qty == 0`, trade is skipped.

---

## Part E — Exit Verification (Check Every Subsequent `5m` Candle From `t+2` Onward)

Walk forward bar-by-bar starting from the **entry bar (`t+2`) itself** (remember: SL/Target are checked on `t+2` after filling at `t+2` Open):

- [ ] **E1. Stop-Loss Trigger:**
  - **SHORT BOF:** `High(bar) >= SL Px` → Exit at **`SL Px`**, Reason = `SL`, `R Mult ≈ -1.00R`.
  - **LONG BOF:** `Low(bar) <= SL Px` → Exit at **`SL Px`**, Reason = `SL`, `R Mult ≈ -1.00R`.
- [ ] **E2. Target Trigger:**
  - **SHORT BOF:** `Low(bar) <= Target` → Exit at **`Target`**, Reason = `TARGET`, `R Mult ≈ +3.00R`.
  - **LONG BOF:** `High(bar) >= Target` → Exit at **`Target`**, Reason = `TARGET`, `R Mult ≈ +3.00R`.
- [ ] **E3. Same-Bar Conflict (`AMB`):** If a single 5m candle touches **both** `SL Px` and `Target`, the trade **must** exit as **`SL`** (conservative SL-first rule) and show **`AMB`** in the ledger.
- [ ] **E4. EOD Square-Off (`15:10 IST`):** If neither SL nor Target hit before `15:10 IST`, the trade exits on the **`15:10` candle** at its **Close price**, Reason = `EOD`.
- [ ] **E5. First Hit Wins:** Verify no earlier 5m bar between `Entry` and `Exit` already touched `SL Px` or `Target`.
- [ ] **E6. Gross PnL & R-Multiple Math:**
  - **SHORT:** `Gross PnL = (Entry Px − Exit Px) × Qty`
  - **LONG:** `Gross PnL = (Exit Px − Entry Px) × Qty`
  - `R Mult = (Exit move in trade direction) ÷ Risk`

---

## Part F — Optional Metrics / Filters (Informational in Baseline)

These are **computed & displayed** on every trade, but **turned OFF by default** in baseline unless you activate a preset/filter:

| Field | Formula | Paper Reference |
| :--- | :--- | :--- |
| **`BEM %`** | `\|Close(t) − VRZ_boundary\| ÷ VRZ_boundary × 100` *(Close only, no wick)* | Sec. 10.5, 12.3, 14.4 |
| **`BO Wick%`** | `(Range − \|Close − Open\|) ÷ Range × 100` on breakout candle `t` | Sec. 10.6 |
| **`Fail Wick%`** | `(Range − \|Close − Open\|) ÷ Range × 100` on failure candle `t+1` | Sec. 10.6 |
| **`Fail Body%`** | `\|Close − Open\| ÷ Range × 100` on failure candle `t+1` | Sec. 10.6 |
| **`Regime`** | 30m VRZ swing structure: `HH+HL` = `UPTREND`, `LH+LL` = `DOWNTREND`, else `RANGING` | Sec. 17.1 |

---

## Quick Issue Reporting Template

If you spot any trade that breaks a rule above, paste this back to me:

```text
Symbol:        <e.g. RELIANCE>
Date:          <e.g. 2026-01-15>
Entry Time:    <e.g. 11:25>
Direction:     <LONG / SHORT>
Failed Check:  <e.g. C3 — Close(t+1) did not break Low(t)>
What I saw:    <brief note with exact OHLC numbers from chart>
```
