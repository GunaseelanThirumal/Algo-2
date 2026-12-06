# Antigravity Agent Guidelines & Operational Constraints (`Algo-2`)

## 1. Always Make Every Rule Configurable
- Every strategy, filter, execution, or sizing rule (e.g., `avoid_h2h_l2l`, `min_entry_price`, `eod_time`, `capital`, `leverage`, `max_slots`, `entry_offset_pct`, `sl_offset_pct`) must be exposed as an explicit config field and CLI flag (and UI toggle where applicable) — never hardcoded.

## 2. Mandatory Implementation & Test Documentation
- Every implementation update, including any tests, diagnostics, and backtest results, must be documented in `Implemented_Items` (and relevant docs when requested) and committed to Git.

## 3. Intraday EOD Cutoff (`15:10 IST`)
- Intraday EOD square-off and new-entry cutoff is **`15:10 IST` (3:10 PM IST)**, not `15:30 IST`, configurable via `--eod-time` (default `"15:10"`).
- HTF S&R resampling at end-of-day still ingests all session bars up to `15:30 IST` for `TD+1` levels.

## 4. Strict Scope Adherence (No Scope Creep)
- Implement **only** what the user explicitly requests; do not add unsolicited refactors or unrequested changes to unrelated modules.

## 5. Direct Answers First
- Answer conceptual, comparative, or data-lookup questions directly and concisely without unnecessary tool runs.

## 6. Strategy Baseline Invariants
- Never alter entry, stop-loss, target, or sizing rules unless explicitly instructed; preserve verified baseline behavior when adding optional rules.

## 7. Concise & Plain-Language Communication
- Keep explanations clear, direct, and easy for a non-trader to follow without unnecessary jargon.

## 8. Mandatory Historical Warmup Buffer
- Always load prior warmup data (e.g., `2025-12-01` before `2026-01-01`) before evaluating `TD` so HTF S&R levels, EMAs, and rolling indicators are fully primed.

## 9. Side-by-Side Comparison & Approval Before Core Strategy Changes
- Any new strategy/filter rule must be tested side-by-side against the baseline and explicitly approved by the user before modifying core strategy/execution defaults.

## 10. Copy-First Testing Rule
- Diagnostic/ablation scripts must reuse or copy the verified engine/ledger logic rather than re-implementing strategy rules from scratch.

## 11. Temporary File Cleanup & Progress Visibility
- Keep temporary scripts in scratch and clean up after tasks; multi-symbol backtests and batch runners should report progress.

## 12. Mandatory Zero-Lookahead Confirmation Gate
- After building or modifying any rule or backtester, verify: `TD-1` frozen HTF levels, chronological intraday signal/slot order, realistic next-bar fill timing, and conservative SL-first same-bar ordering.

## 13. HTML Experiment & Feature Clarity Rule
- Whenever strategy experiments or variants are selectable in an HTML ledger/report, always display a clear, plain-language summary box explaining what the currently selected experiment version is about (its active filters, slot/tie-breaker rules, and goal).
