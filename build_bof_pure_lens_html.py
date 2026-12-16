"""Build an offline dynamic Period Lens HTML Trade Ledger backed by monthly JS shards.

Allows keeping a huge multi-year unfiltered BOF_Pure dataset on disk (split into
lightweight monthly ``lens_data/YYYY-MM.js`` files) while loading only the
user-selected date range into the browser on demand — with full Excel-style
column filtering over all strategy & diagnostic metrics.
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path

from build_bof_pure_ledger_html import build_html


DIAG_COLS_JS = """
  { key: "bo_wick_ratio", label: "BO Wick%", type: "num", visible: true, dec: 1 },
  { key: "open_gap_pct", label: "Open Gap%", type: "num", visible: true, dec: 2 },
  { key: "open_gap_dir", label: "09:15 Gap", type: "str", visible: true },
  { key: "open_bar_range_pct", label: "09:15 Rng%", type: "num", visible: true, dec: 2 },
  { key: "open_bar_move_pct", label: "09:15 Move%", type: "num", visible: true, dec: 2 },
  { key: "vrz_width_pct", label: "VRZ W%", type: "num", visible: true, dec: 2 },
  { key: "bars_inside_before_bo", label: "Bars In", type: "num", visible: true, dec: 0 },
  { key: "fail_beyond_bo_str", label: "Fail>BO", type: "str", visible: true },
  { key: "third_confirm_str", label: "3rd Conf", type: "str", visible: true },
  { key: "third_no_touch_str", label: "3rd NoTch", type: "str", visible: true },
  { key: "wait_bars", label: "Wait Bars", type: "num", visible: true, dec: 0 },
  { key: "pre_entry_progress_pct", label: "Pre-Prog%", type: "num", visible: true, dec: 1 },
  { key: "prior_bars_outside", label: "Prior Out", type: "num", visible: true, dec: 0 },
  { key: "line_crosses_today", label: "Crosses", type: "num", visible: false, dec: 0 },
  { key: "prior_excursion_tgt_pct", label: "Prior Exc%", type: "num", visible: true, dec: 1 },
"""

LENS_EXPERIMENTS_JS = """const EXPERIMENTS = [
  {
    id: "unfiltered",
    name: "Unfiltered (Period Lens)",
    desc: `<b>Unfiltered Period Lens:</b> Shows all 2-bar BOF trades for the loaded date range with zero noise filters applied. Use the column filters below (or click Apply on a preset row) to test any rule live.`,
    filter: () => true,
    slots: 0,
  },
  {
    id: "clean_combo",
    name: "Clean Combo (No Fail>BO + 3rd Conf + NoTouch)",
    desc: `<b>Clean Combo:</b> Keeps only trades where the failure candle did not exceed the breakout extreme, the 3rd candle confirmed, and the 3rd candle did not touch the VRZ line.`,
    filter: (t) => t.fail_beyond_bo_str === "No" && t.third_confirm_str === "Yes" && t.third_no_touch_str === "Yes",
    slots: 0,
  },
  {
    id: "champion_filters",
    name: "Champion Rules (Clean + W>=1.5% + Wait<=3 + Miss<50% + Exc<75%)",
    desc: `<b>Champion Filter Stack:</b> Clean Combo + VRZ Width &ge; 1.5% + Fill Wait &le; 3 bars + Pre-Entry Progress &lt; 50% + Prior Excursion &lt; 75% of target.`,
    filter: (t) => t.fail_beyond_bo_str === "No" && t.third_confirm_str === "Yes" && t.third_no_touch_str === "Yes" && t.vrz_width_pct >= 1.5 && t.wait_bars >= 2 && t.wait_bars <= 3 && t.pre_entry_progress_pct < 50.0 && t.prior_excursion_tgt_pct < 75.0,
    slots: 0,
  },
  {
    id: "champion_gap1",
    name: "Champion + Open Gap <= 1.0%",
    desc: `<b>Champion + Open Gap &le; 1.0%:</b> Adds the abnormal opening gap filter (skips days with &gt; 1.0% opening gap vs prior close).`,
    filter: (t) => t.fail_beyond_bo_str === "No" && t.third_confirm_str === "Yes" && t.third_no_touch_str === "Yes" && t.vrz_width_pct >= 1.5 && t.wait_bars >= 2 && t.wait_bars <= 3 && t.pre_entry_progress_pct < 50.0 && t.prior_excursion_tgt_pct < 75.0 && t.open_gap_pct <= 1.0,
    slots: 0,
  },
  {
    id: "champion_gap1_bowick50",
    name: "Champion + Gap <= 1.0% + BO Wick <= 50%",
    desc: `<b>Champion + Gap &le; 1.0% + BO Wick &le; 50%:</b> Adds solid breakout-body conviction (total breakout wicks &le; 50% of range).`,
    filter: (t) => t.fail_beyond_bo_str === "No" && t.third_confirm_str === "Yes" && t.third_no_touch_str === "Yes" && t.vrz_width_pct >= 1.5 && t.wait_bars >= 2 && t.wait_bars <= 3 && t.pre_entry_progress_pct < 50.0 && t.prior_excursion_tgt_pct < 75.0 && t.open_gap_pct <= 1.0 && t.bo_wick_ratio <= 50.0,
    slots: 0,
  },
  {
    id: "slot1",
    name: "1-Slot Non-Overlapping",
    desc: `<b>1-Slot Non-Overlapping:</b> Chronological execution allowing only 1 open trade at a time.`,
    filter: () => true,
    slots: 1,
  },
  {
    id: "slot5",
    name: "5-Slot Non-Overlapping",
    desc: `<b>5-Slot Non-Overlapping:</b> Chronological execution capped at 5 concurrent trades.`,
    filter: () => true,
    slots: 5,
  },
];"""


def _parse_bool(val: str) -> str:
    return "Yes" if str(val).strip().lower() == "true" else "No"


def _load_diag_trades_by_month(csv_path: Path) -> tuple[dict[str, list[dict]], list[str]]:
    by_month: dict[str, list[dict]] = defaultdict(list)
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            entry_dt = r["entry_time"]
            exit_dt = r["exit_time"]
            trade_date = entry_dt[:10]
            month = trade_date[:7]
            ep = float(r["entry_price"])
            rps = float(r["risk_per_share"])
            by_month[month].append(
                {
                    "symbol": r["symbol"],
                    "direction": r["direction"],
                    "zone_id": r["zone_id"],
                    "vrz_low": float(r["vrz_low"]),
                    "vrz_high": float(r["vrz_high"]),
                    "breakout_time": r["breakout_bar_time"][:16].replace("T", " "),
                    "failure_time": r["failure_bar_time"][:16].replace("T", " "),
                    "entry_time": entry_dt[:16].replace("T", " "),
                    "exit_time": exit_dt[:16].replace("T", " ") if exit_dt else "",
                    "trade_date": trade_date,
                    "month": month,
                    "entry_hhmm": entry_dt[11:16],
                    "exit_hhmm": exit_dt[11:16] if exit_dt else "",
                    "entry_price": ep,
                    "sl_price": float(r["sl_price"]),
                    "target_price": float(r["target_price"]),
                    "risk_per_share": rps,
                    "risk_pct": (rps / ep * 100.0) if ep > 0 else 0.0,
                    "quantity": int(r["quantity"]),
                    "exit_price": float(r["exit_price"]) if r["exit_price"] else 0.0,
                    "exit_reason": r["exit_reason"],
                    "pnl": float(r["pnl"]),
                    "r_multiple": float(r["r_multiple"]),
                    "same_bar_conflict": r["same_bar_conflict"].strip().lower() == "true",
                    "bem_points": float(r["bem_points"]),
                    "bem_pct": float(r["bem_pct"]) * 100.0,
                    "bem_vrz_ratio": float(r["bem_vrz_ratio"]),
                    "bo_body_ratio": float(r["breakout_body_ratio"]) * 100.0,
                    "bo_wick_ratio": float(r["breakout_wick_ratio"]) * 100.0,
                    "fail_body_ratio": float(r["failure_body_ratio"]) * 100.0,
                    "fail_wick_ratio": float(r["failure_wick_ratio"]) * 100.0,
                    "trend_state": r["trend_state"],
                    # Diagnostic filter columns
                    "open_gap_pct": float(r.get("open_gap_pct") or 0.0),
                    "open_gap_dir": r.get("open_gap_dir") or "Flat",
                    "open_bar_range_pct": float(r.get("open_bar_range_pct") or 0.0),
                    "open_bar_move_pct": float(r.get("open_bar_move_pct") or 0.0),
                    "vrz_width_pct": float(r.get("vrz_width_pct") or 0.0),
                    "bars_inside_before_bo": int(float(r.get("bars_inside_before_bo") or 0)),
                    "fail_beyond_bo_str": _parse_bool(r.get("fail_beyond_bo", "false")),
                    "third_confirm_str": _parse_bool(r.get("third_confirm_ok", "false")),
                    "third_no_touch_str": _parse_bool(r.get("third_no_vrz_touch", "false")),
                    "wait_bars": int(float(r.get("wait_bars") or 0)),
                    "pre_entry_progress_pct": float(r.get("pre_entry_progress_pct") or 0.0),
                    "prior_bars_outside": int(float(r.get("prior_bars_outside") or 0)),
                    "line_crosses_today": int(float(r.get("line_crosses_today") or 0)),
                    "prior_excursion_tgt_pct": float(r.get("prior_excursion_tgt_pct") or 0.0),
                }
            )
    for m in by_month:
        by_month[m].sort(key=lambda x: (x["entry_time"], x["symbol"]))
    return dict(by_month), sorted(by_month.keys())


def build_lens(
    *,
    csv_path: Path,
    out_html: Path,
    shard_dir: Path,
    charts_dir: str,
    default_start: str,
    default_end: str,
    title: str,
    subtitle: str,
) -> None:
    by_month, months = _load_diag_trades_by_month(csv_path)
    shard_dir.mkdir(parents=True, exist_ok=True)
    total_trades = sum(len(v) for v in by_month.values())
    for m in months:
        shard_path = shard_dir / f"{m}.js"
        payload = json.dumps(by_month[m], separators=(",", ":"))
        shard_path.write_text(
            f'window.__BOF_LENS_SHARDS = window.__BOF_LENS_SHARDS || {{}};\n'
            f'window.__BOF_LENS_SHARDS["{m}"] = {payload};\n',
            encoding="utf-8",
        )

    # Generate base HTML template with empty trades, then patch in Period Lens & diagnostic columns
    build_html(
        [],
        title=title,
        start=default_start,
        end=default_end,
        subtitle=subtitle,
        out_path=out_html,
        charts_dir=charts_dir,
    )
    doc = out_html.read_text(encoding="utf-8")

    # 1. Replace static RAW/START/END with mutable variables + shard metadata
    rel_shard_dir = shard_dir.name if shard_dir.parent == out_html.parent else str(shard_dir)
    doc = doc.replace(
        f'const RAW = [];\nconst START = {json.dumps(default_start)};\nconst END = {json.dumps(default_end)};',
        f'let RAW = [];\nlet START = {json.dumps(default_start)};\nlet END = {json.dumps(default_end)};\n'
        f'const LENS_SHARD_DIR = {json.dumps(rel_shard_dir)};\n'
        f'const AVAILABLE_MONTHS = {json.dumps(months)};\n'
        f'window.__BOF_LENS_SHARDS = window.__BOF_LENS_SHARDS || {{}};',
        1,
    )

    # 2. Replace BO Wick% (hidden) with all visible diagnostic columns
    doc = doc.replace(
        '  { key: "bo_wick_ratio", label: "BO Wick%", type: "num", visible: false, dec: 1 },',
        DIAG_COLS_JS.strip("\n"),
        1,
    )

    # 3. Replace EXPERIMENTS array with Period Lens experiments
    exp_start = doc.index("const EXPERIMENTS = [")
    exp_end = doc.index('];\n\nlet activeExpId = "baseline";', exp_start) + 2
    doc = doc[:exp_start] + LENS_EXPERIMENTS_JS + doc[exp_end:]
    doc = doc.replace('let activeExpId = "baseline";', 'let activeExpId = "unfiltered";', 1)

    # 4. Insert Period Lens UI bar right above KPI strip
    lens_ui = f"""  <div class="controls" style="background:#1e222d;border:1px solid #2962ff;border-radius:8px;padding:10px 12px;margin-bottom:14px;">
    <b style="color:#4ea1ff;font-size:13px;">Period Lens ({total_trades:,} total trades across {len(months)} months):</b>
    <label style="font-size:12px;">From <input id="lensStart" type="date" value="{default_start}" /></label>
    <label style="font-size:12px;">To <input id="lensEnd" type="date" value="{default_end}" /></label>
    <button type="button" class="apply-btn active" id="lensLoadBtn" style="padding:6px 12px;font-size:12.5px;">Load Period</button>
    <button type="button" class="reset-btn" onclick="setLensPreset('2026-03-01','2026-03-31')">Mar 2026</button>
    <button type="button" class="reset-btn" onclick="setLensPreset('2026-01-01','2026-03-31')">Q1 2026</button>
    <button type="button" class="reset-btn" onclick="setLensPreset('2026-01-01','2026-11-13')">2026 YTD</button>
    <button type="button" class="reset-btn" onclick="setLensPreset('2025-07-01','2025-12-31')">H2 2025</button>
    <button type="button" class="reset-btn" onclick="setLensPreset('2025-01-01','2025-12-31')">Full 2025</button>
    <button type="button" class="reset-btn" onclick="setLensPreset('2025-01-01','2026-11-13')">All 2025-2026</button>
    <span id="lensStatus" style="font-size:12px;color:#9aa0ad;"></span>
  </div>

  <div class="kpis">"""
    doc = doc.replace('  <div class="kpis">', lens_ui, 1)

    # 5. Replace final `renderAll();` with dynamic shard loader + auto-load default period
    loader_js = """
function monthsBetween(s, e) {
  const ym1 = s.slice(0, 7), ym2 = e.slice(0, 7);
  return AVAILABLE_MONTHS.filter(m => m >= ym1 && m <= ym2);
}

function loadScriptShard(m) {
  if (window.__BOF_LENS_SHARDS[m]) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const sc = document.createElement("script");
    sc.src = LENS_SHARD_DIR + "/" + m + ".js";
    sc.onload = () => resolve();
    sc.onerror = () => reject(new Error("Failed to load shard " + m));
    document.head.appendChild(sc);
  });
}

async function loadLensPeriod(s, e) {
  const st = document.getElementById("lensStatus");
  const months = monthsBetween(s, e);
  st.textContent = `Loading ${months.length} month shard(s)...`;
  await Promise.all(months.map(loadScriptShard));
  const merged = [];
  for (const m of months) {
    for (const r of (window.__BOF_LENS_SHARDS[m] || [])) {
      if (r.trade_date >= s && r.trade_date <= e) merged.push(r);
    }
  }
  merged.sort((a, b) => a.entry_time.localeCompare(b.entry_time) || a.symbol.localeCompare(b.symbol));
  RAW = merged;
  START = s;
  END = e;
  currentPage = 1;
  st.textContent = `Loaded ${RAW.length.toLocaleString()} unfiltered trades (${s} to ${e})`;
  renderAll();
}

function setLensPreset(s, e) {
  document.getElementById("lensStart").value = s;
  document.getElementById("lensEnd").value = e;
  loadLensPeriod(s, e);
}

document.getElementById("lensLoadBtn").onclick = () => {
  loadLensPeriod(
    document.getElementById("lensStart").value,
    document.getElementById("lensEnd").value
  );
};

loadLensPeriod(START, END);
"""
    doc = doc.replace("\nrenderAll();\n</script>", "\n" + loader_js + "\n</script>", 1)

    out_html.write_text(doc, encoding="utf-8")
    print(f"Wrote Period Lens HTML: {out_html} ({len(months)} shards in {shard_dir}, {total_trades:,} total trades)")


def main() -> None:
    p = argparse.ArgumentParser(description="Build dynamic Period Lens HTML ledger from diagnostic CSV.")
    p.add_argument("--csv", required=True)
    p.add_argument("--out-html", required=True)
    p.add_argument("--shard-dir", required=True)
    p.add_argument("--charts-dir", default="charts")
    p.add_argument("--default-start", default="2026-03-01")
    p.add_argument("--default-end", default="2026-03-31")
    p.add_argument("--title", default="BOF_Pure Unfiltered Period Lens — 2025-2026")
    p.add_argument(
        "--subtitle",
        default="Unfiltered BOF_Pure · VRZ±0.1% E/SL · 5m ZigZag 2xATR TGT · All noise filters exposed as live columns",
    )
    args = p.parse_args()
    build_lens(
        csv_path=Path(args.csv),
        out_html=Path(args.out_html),
        shard_dir=Path(args.shard_dir),
        charts_dir=args.charts_dir,
        default_start=args.default_start,
        default_end=args.default_end,
        title=args.title,
        subtitle=args.subtitle,
    )


if __name__ == "__main__":
    main()
