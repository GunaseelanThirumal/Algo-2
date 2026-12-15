# BOF_Pure Open Doubts & Decisions Log

Track open strategy questions and ambiguities here so we can resolve and test each one systematically later.

---

## Doubt 1 — Fresh Breakout Check on Candle `t-1`: Close-Only vs. Full Body (`Open` & `Close`)
- **Status:** Open (Deferred)
- **PDF Reference:** `ssrn-5851462.pdf`, Sec. 12.1 (p. 17)
- **Current Implementation (`BOF_Pure`):**
  - Checks **only `Close(t-1)`**:
    - Upside Breakout: `C_t > VRZ_high` AND `C_{t-1} <= VRZ_high`
    - Downside Breakout: `C_t < VRZ_low` AND `C_{t-1} >= VRZ_low`
- **Example Observed:** `DATAMATICS`, `2026-01-01`, `entry=09:35` (`VRZ High = 808.50`, `SHORT BOF`)
  - `09:15 (t-1)`: `O = 811.00`, `H = 811.05`, `L = 807.70`, `C = 807.70` *(opened above `808.50`, body crossed down through the line, closed below)*
  - `09:20 (t)`: `C = 809.10` *(closed above `808.50`)*
- **Options to Decide / Test Later:**
  1. Keep strict PDF rule (`Close(t-1)` only).
  2. Add optional `--require-prev-body-inside-vrz` requiring **both `Open(t-1)` and `Close(t-1)`** (ignoring wicks) to be inside/at the VRZ boundary.

---

## Doubt 2 — Exact Entry Point, Stop-Loss & Target Definition
- **Status:** Open (Deferred)
- **PDF References:** Sec. 4.4 (p. 7), Sec. 12.5–12.6 (pp. 18–19), Sec. 13.4–13.6 (p. 22), Sec. 15.2 & 15.4 (pp. 26–27)
- **Core Ambiguities to Decide / Test Later:**
  1. **Where to enter?**
     - Option A (`next_open`, current default): Open of bar `t+2` (or `t+3` with 3rd-candle confirm) — realistic zero-lookahead fill.
     - Option B (`failure_close`, literal PDF formula): Close of failure candle `t+1`.
     - Option C (limit / pullback / trigger offset): Enter only on a break/retest of `Close(t+1)` or `Low/High(t+1)` with an offset.
  2. **Where to place Stop-Loss?**
     - Option A (`failure_candle`, current default): High/Low of failure candle `t+1`.
     - Option B (`two_bar_extreme`): `max(H_t, H_{t+1})` for Short / `min(L_t, L_{t+1})` for Long.
     - Option C: Add a small buffer (`--sl-buffer-pct`).
  3. **What should the Target be?**
     - Option A (`3R`, current default): Fixed `Entry ± 3 × Risk` — note Q1 2026 baseline had `19.1%` EOD exits (`32.0%` with 3rd-candle confirm) because `3R` is often too far intraday.
     - Option B (lower fixed R): Test `1.5R`, `2R`, or `2.5R` to reduce `15:10 IST` EOD truncation.
     - Option C (structural VRZ target, Sec. 15.4): Target the opposite boundary of the VRZ (`VRZ_Low` for Short, `VRZ_High` for Long).
     - Option D (time/stagnation exit or partial profit-taking).


---

## Doubt 3 — Clarifying "Prior Same-Day Breakout Without Reversal" (Excursion & Return)
- **Status:** Open (Deferred — do not change implementation yet)
- **Clarified Meaning:** Suppose earlier in the same trading day, price **broke out** beyond a VRZ line, **stayed / moved beyond the line** for one or more candles, and **later came back inside** before attempting to break out of that same line again.
- **Note on Existing Flag:** `--block-rebreak-after-failed-bof-same-day` was tested in Q1 2026 (`multi_pivot(3)` + `prev_pivot(>=0.5%)` + `clean_combo` + `vrz_offset 0.1%/0.1%` + `w10`) and **dropped PF from `1.116 → 0.728`**. Keep default `False`; revisit later whether a **distance/duration-based excursion rule** (e.g., how many bars or `%` beyond the line it moved before returning) behaves differently from blocking *any* non-BOF breakout.
