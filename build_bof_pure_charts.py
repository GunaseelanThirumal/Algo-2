"""Generate lightweight offline interactive HTML charts for BOF_Pure trades.

Each symbol gets one self-contained HTML file at:
  <out-dir>/<SYMBOL>.html

Supports URL query params:
  ?date=YYYY-MM-DD&entry=HH:MM   (jumps straight to that trade & highlights it)

Features:
  - Pure HTML5 Canvas (zero external CDN dependencies; works offline)
  - 5m Trade View (VRZ band, BO/FAIL labels, Entry/SL/Target lines, Exit marker)
  - 30m VRZ Context View (shows 30m candles with V-shaped Low / Inv-V High pivots)
  - Mouse-wheel zoom, click-drag pan, OHLC crosshair readout, trade selector dropdown
"""

from __future__ import annotations

import argparse
import csv
import html
import json
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from bof_pure import BOFPureConfig, CausalVRZDetector
from data_loader.csv_loader import load_symbol_5m_candles


def _load_trades_by_symbol(csv_path: Path) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            entry_dt = r["entry_time"]
            exit_dt = r["exit_time"]
            grouped[r["symbol"]].append(
                {
                    "direction": r["direction"],
                    "zone_id": r["zone_id"],
                    "vrz_low": float(r["vrz_low"]),
                    "vrz_high": float(r["vrz_high"]),
                    "bo_ts": r["breakout_bar_time"][:16].replace("T", " "),
                    "fail_ts": r["failure_bar_time"][:16].replace("T", " "),
                    "entry_ts": entry_dt[:16].replace("T", " "),
                    "exit_ts": exit_dt[:16].replace("T", " ") if exit_dt else "",
                    "date": entry_dt[:10],
                    "entry_hhmm": entry_dt[11:16],
                    "exit_hhmm": exit_dt[11:16] if exit_dt else "",
                    "entry_price": float(r["entry_price"]),
                    "sl_price": float(r["sl_price"]),
                    "target_price": float(r["target_price"]),
                    "exit_price": float(r["exit_price"]) if r["exit_price"] else 0.0,
                    "exit_reason": r["exit_reason"],
                    "qty": int(r["quantity"]),
                    "pnl": float(r["pnl"]),
                    "r_multiple": float(r["r_multiple"]),
                    "bem_pct": float(r["bem_pct"]) * 100.0,
                    "amb": r["same_bar_conflict"].strip().lower() == "true",
                    "trend": r["trend_state"],
                }
            )
    for sym in grouped:
        grouped[sym].sort(key=lambda x: x["entry_ts"])
    return dict(grouped)


def _render_symbol_html(symbol: str, bars_5m: list[list], bars_30m: list[list], pivots_30m: list[dict], trades: list[dict]) -> str:
    safe_sym = html.escape(symbol)
    payload = json.dumps(
        {"s": symbol, "b5": bars_5m, "b30": bars_30m, "p30": pivots_30m, "t": trades},
        separators=(",", ":"),
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>{safe_sym} — BOF_Pure Trade Chart (SSRN-5851462)</title>
<style>
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:#131722; color:#d1d4dc; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; height:100vh; display:flex; flex-direction:column; overflow:hidden; }}
  .topbar {{ display:flex; align-items:center; gap:10px; padding:8px 14px; background:#1e222d; border-bottom:1px solid #2a2e39; flex-wrap:wrap; }}
  .sym {{ font-size:16px; font-weight:700; color:#fff; margin-right:6px; }}
  select, button {{ background:#131722; color:#d1d4dc; border:1px solid #363a45; border-radius:5px; padding:4px 9px; font-size:12px; cursor:pointer; }}
  button:hover {{ border-color:#4ea1ff; color:#fff; }}
  button.active {{ background:#2962ff; border-color:#4ea1ff; color:#fff; font-weight:600; }}
  .info {{ font-size:12px; color:#d1d4dc; padding:5px 14px; background:#181c27; border-bottom:1px solid #2a2e39; display:flex; gap:14px; flex-wrap:wrap; font-variant-numeric:tabular-nums; }}
  .pos {{ color:#26a69a; }} .neg {{ color:#ef5350; }} .warn {{ color:#f5c542; }} .muted {{ color:#787b86; }}
  .chart-wrap {{ position:relative; flex:1; min-height:0; }}
  canvas {{ width:100%; height:100%; display:block; cursor:crosshair; }}
  .ohlc {{ position:absolute; top:8px; left:12px; font-size:12px; font-variant-numeric:tabular-nums; background:rgba(19,23,34,0.82); padding:3px 8px; border-radius:4px; pointer-events:none; }}
  .legend {{ position:absolute; top:8px; right:76px; font-size:11px; color:#9aa0ad; background:rgba(19,23,34,0.82); padding:3px 8px; border-radius:4px; pointer-events:none; }}
</style>
</head>
<body>
  <div class="topbar">
    <span class="sym">{safe_sym}</span>
    <button id="btn5m" class="active">5m Trade View</button>
    <button id="btn30m">30m VRZ View</button>
    <label class="muted" style="font-size:12px;">Trade:</label>
    <select id="tradeSel"></select>
    <button id="btnFocus">Focus Trade</button>
    <button id="btnZoomIn">+</button>
    <button id="btnZoomOut">&minus;</button>
  </div>
  <div class="info" id="tradeInfo"></div>
  <div class="chart-wrap">
    <canvas id="cv"></canvas>
    <div class="ohlc" id="ohlc">Hover over a candle…</div>
    <div class="legend" id="legend">Wheel: Zoom · Drag: Pan</div>
  </div>
<script>
const D = {payload};
// b5/b30 items: [ts_str, open, high, low, close]
const cv = document.getElementById("cv");
const ctx = cv.getContext("2d");
const ohlcEl = document.getElementById("ohlc");
const infoEl = document.getElementById("tradeInfo");
const sel = document.getElementById("tradeSel");

let tf = "5m";
let tradeIdx = 0;
let startIdx = 0;
let viewCount = 80;
let hoverIdx = -1;
let dragging = false, dragX = 0, dragStartIdx = 0;

function bars() {{ return tf === "5m" ? D.b5 : D.b30; }}
function findBarIdx(tsStr, arr) {{
  let lo = 0, hi = arr.length - 1, best = 0;
  while (lo <= hi) {{
    const mid = (lo + hi) >> 1;
    if (arr[mid][0] <= tsStr) {{ best = mid; lo = mid + 1; }}
    else hi = mid - 1;
  }}
  return best;
}}

D.t.forEach((tr, i) => {{
  const opt = document.createElement("option");
  opt.value = i;
  opt.textContent = `${{tr.date}} ${{tr.entry_hhmm}} · ${{tr.direction}} · ${{tr.exit_reason}} (${{tr.r_multiple >= 0 ? "+" : ""}}${{tr.r_multiple.toFixed(2)}}R)`;
  sel.appendChild(opt);
}});

// Read URL params ?date=YYYY-MM-DD&entry=HH:MM
const qs = new URLSearchParams(location.search);
const qDate = qs.get("date");
const qEntry = qs.get("entry");
if (qDate) {{
  const match = D.t.findIndex(tr => tr.date === qDate && (!qEntry || tr.entry_hhmm === qEntry));
  if (match >= 0) tradeIdx = match;
}}
sel.value = tradeIdx;

function updateInfo() {{
  const tr = D.t[tradeIdx];
  if (!tr) {{ infoEl.textContent = "No trades"; return; }}
  const rCls = tr.r_multiple >= 0 ? "pos" : "neg";
  const ambTag = tr.amb ? ` <span class="warn">[AMB · SL-first]</span>` : "";
  infoEl.innerHTML =
    `<span><b>${{tr.direction}}</b>${{ambTag}}</span>` +
    `<span><span class="muted">VRZ:</span> <b>${{tr.zone_id}}</b> [${{tr.vrz_low.toFixed(2)}} – ${{tr.vrz_high.toFixed(2)}}]</span>` +
    `<span><span class="muted">BO:</span> ${{tr.bo_ts.slice(11)}} → <span class="muted">Fail:</span> ${{tr.fail_ts.slice(11)}}</span>` +
    `<span><span class="muted">Entry:</span> ${{tr.entry_hhmm}} @ <b>${{tr.entry_price.toFixed(2)}}</b></span>` +
    `<span><span class="muted">SL:</span> <span class="neg">${{tr.sl_price.toFixed(2)}}</span></span>` +
    `<span><span class="muted">Tgt(3R):</span> <span class="pos">${{tr.target_price.toFixed(2)}}</span></span>` +
    `<span><span class="muted">Exit:</span> ${{tr.exit_hhmm}} @ ${{tr.exit_price.toFixed(2)}} (<b>${{tr.exit_reason}}</b>)</span>` +
    `<span class="${{rCls}}"><b>${{tr.r_multiple >= 0 ? "+" : ""}}${{tr.r_multiple.toFixed(2)}}R</b> (${{tr.pnl >= 0 ? "+" : ""}}₹${{tr.pnl.toFixed(0)}})</span>` +
    `<span><span class="muted">BEM:</span> ${{tr.bem_pct.toFixed(3)}}%</span>` +
    `<span><span class="muted">Regime:</span> ${{tr.trend}}</span>`;
}}

function focusTrade() {{
  const tr = D.t[tradeIdx];
  const arr = bars();
  if (!tr || !arr.length) return;
  if (tf === "5m") {{
    const bi = findBarIdx(tr.bo_ts, arr);
    const ei = findBarIdx(tr.exit_ts || tr.entry_ts, arr);
    const span = Math.max(40, ei - bi + 36);
    viewCount = Math.min(arr.length, Math.max(55, span));
    startIdx = Math.max(0, Math.min(arr.length - viewCount, bi - 18));
  }} else {{
    const bi = findBarIdx(tr.bo_ts, arr);
    viewCount = Math.min(arr.length, 90);
    startIdx = Math.max(0, Math.min(arr.length - viewCount, bi - 65));
  }}
  draw();
}}

function draw() {{
  const rect = cv.parentElement.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  cv.width = rect.width * dpr;
  cv.height = rect.height * dpr;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const W = rect.width, H = rect.height;
  const padL = 10, padR = 68, padT = 28, padB = 26;
  const pW = W - padL - padR, pH = H - padT - padB;

  ctx.fillStyle = "#131722";
  ctx.fillRect(0, 0, W, H);

  const arr = bars();
  if (!arr.length) return;
  viewCount = Math.max(15, Math.min(arr.length, viewCount));
  startIdx = Math.max(0, Math.min(arr.length - viewCount, startIdx));
  const slice = arr.slice(startIdx, startIdx + viewCount);

  let minP = Infinity, maxP = -Infinity;
  for (const b of slice) {{
    if (b[3] < minP) minP = b[3];
    if (b[2] > maxP) maxP = b[2];
  }}
  const tr = D.t[tradeIdx];
  if (tr && tf === "5m") {{
    const b0 = slice[0][0], b1 = slice[slice.length - 1][0];
    if (tr.entry_ts >= b0 && tr.bo_ts <= b1) {{
      minP = Math.min(minP, tr.vrz_low, tr.sl_price, tr.target_price);
      maxP = Math.max(maxP, tr.vrz_high, tr.sl_price, tr.target_price);
    }}
  }}
  const pad = (maxP - minP) * 0.08 || 1;
  minP -= pad; maxP += pad;

  const yOf = (p) => padT + (maxP - p) / (maxP - minP) * pH;
  const stepX = pW / slice.length;
  const xOf = (i) => padL + (i + 0.5) * stepX;

  // Grid & price axis
  ctx.strokeStyle = "#1e222d";
  ctx.lineWidth = 1;
  ctx.fillStyle = "#787b86";
  ctx.font = "11px sans-serif";
  ctx.textAlign = "left";
  const ticks = 7;
  for (let i = 0; i <= ticks; i++) {{
    const p = minP + (maxP - minP) * (i / ticks);
    const y = yOf(p);
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(W - padR, y); ctx.stroke();
    ctx.fillText(p.toFixed(2), W - padR + 6, y + 4);
  }}

  // Vertical day dividers + time labels
  ctx.textAlign = "center";
  let lastDay = "";
  const labelEvery = Math.max(1, Math.floor(slice.length / 8));
  for (let i = 0; i < slice.length; i++) {{
    const ts = slice[i][0];
    const day = ts.slice(0, 10);
    const x = xOf(i);
    if (day !== lastDay) {{
      lastDay = day;
      ctx.strokeStyle = "#262b38";
      ctx.beginPath(); ctx.moveTo(x, padT); ctx.lineTo(x, H - padB); ctx.stroke();
    }}
    if (i % labelEvery === 0) {{
      ctx.fillStyle = "#787b86";
      ctx.fillText(ts.slice(5, 16), x, H - 8);
    }}
  }}

  // Shaded VRZ band on 5m view
  if (tr && tf === "5m") {{
    const yHi = yOf(tr.vrz_high), yLo = yOf(tr.vrz_low);
    ctx.fillStyle = "rgba(41, 98, 255, 0.08)";
    ctx.fillRect(padL, yHi, pW, yLo - yHi);
    ctx.setLineDash([5, 4]);
    ctx.lineWidth = 1.2;
    ctx.strokeStyle = "#ef5350";
    ctx.beginPath(); ctx.moveTo(padL, yHi); ctx.lineTo(W - padR, yHi); ctx.stroke();
    ctx.strokeStyle = "#26a69a";
    ctx.beginPath(); ctx.moveTo(padL, yLo); ctx.lineTo(W - padR, yLo); ctx.stroke();
    ctx.setLineDash([]);
    ctx.font = "10px sans-serif";
    ctx.textAlign = "left";
    ctx.fillStyle = "#ef5350"; ctx.fillText(`VRZ High ${{tr.vrz_high.toFixed(2)}}`, padL + 4, yHi - 3);
    ctx.fillStyle = "#26a69a"; ctx.fillText(`VRZ Low ${{tr.vrz_low.toFixed(2)}}`, padL + 4, yLo + 11);
  }}

  // Candles
  const bodyW = Math.max(1.5, Math.min(12, stepX * 0.65));
  for (let i = 0; i < slice.length; i++) {{
    const [, o, h, l, c] = slice[i];
    const up = c >= o;
    const col = up ? "#26a69a" : "#ef5350";
    const x = xOf(i);
    ctx.strokeStyle = col;
    ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(x, yOf(h)); ctx.lineTo(x, yOf(l)); ctx.stroke();
    const yTop = yOf(Math.max(o, c));
    const yBot = yOf(Math.min(o, c));
    ctx.fillStyle = col;
    ctx.fillRect(x - bodyW / 2, yTop, bodyW, Math.max(1, yBot - yTop));
  }}

  // 30m VRZ pivot markers
  if (tf === "30m") {{
    ctx.font = "bold 10px sans-serif";
    ctx.textAlign = "center";
    for (const p of D.p30) {{
      const idx = findBarIdx(p.ts, arr) - startIdx;
      if (idx < 0 || idx >= slice.length || arr[startIdx + idx][0] !== p.ts) continue;
      const x = xOf(idx);
      const y = yOf(p.price);
      if (p.kind === "high") {{
        ctx.fillStyle = "#ef5350";
        ctx.fillText("▼ H", x, y - 6);
      }} else {{
        ctx.fillStyle = "#26a69a";
        ctx.fillText("▲ L", x, y + 13);
      }}
    }}
  }}

  // Trade overlays on 5m view
  if (tr && tf === "5m") {{
    const drawTag = (ts, price, text, bg, above) => {{
      const gi = findBarIdx(ts, arr);
      if (arr[gi]?.[0] !== ts) return;
      const idx = gi - startIdx;
      if (idx < 0 || idx >= slice.length) return;
      const x = xOf(idx), y = yOf(price) + (above ? -16 : 16);
      ctx.font = "bold 10px sans-serif";
      const tw = ctx.measureText(text).width + 8;
      ctx.fillStyle = bg;
      ctx.fillRect(x - tw / 2, y - 7, tw, 14);
      ctx.fillStyle = "#fff";
      ctx.textAlign = "center";
      ctx.fillText(text, x, y + 3.5);
    }};
    const boGi = findBarIdx(tr.bo_ts, arr);
    const flGi = findBarIdx(tr.fail_ts, arr);
    const enGi = findBarIdx(tr.entry_ts, arr);
    const exGi = tr.exit_ts ? findBarIdx(tr.exit_ts, arr) : enGi;
    if (arr[boGi]) drawTag(tr.bo_ts, tr.direction === "SHORT" ? arr[boGi][2] : arr[boGi][3], "BO", "#5c6bc0", tr.direction === "SHORT");
    if (arr[flGi]) drawTag(tr.fail_ts, tr.direction === "SHORT" ? arr[flGi][2] : arr[flGi][3], "FAIL", "#ff9800", tr.direction === "SHORT");
    if (arr[enGi]) drawTag(tr.entry_ts, tr.entry_price, tr.direction === "LONG" ? "BUY" : "SELL", tr.direction === "LONG" ? "#26a69a" : "#ef5350", tr.direction === "SHORT");
    if (tr.exit_ts && arr[exGi]) drawTag(tr.exit_ts, tr.exit_price, tr.exit_reason, tr.r_multiple >= 0 ? "#1b5e20" : "#b71c1c", tr.direction === "LONG");

    // Entry / SL / Target horizontal segments
    const x1 = Math.max(padL, xOf(enGi - startIdx));
    const x2 = Math.min(W - padR, xOf(exGi - startIdx + 2));
    if (x2 > padL && x1 < W - padR) {{
      const drawLvl = (p, col, lbl) => {{
        const y = yOf(p);
        ctx.strokeStyle = col; ctx.lineWidth = 1.6;
        ctx.beginPath(); ctx.moveTo(x1, y); ctx.lineTo(x2, y); ctx.stroke();
        ctx.fillStyle = col; ctx.font = "bold 10px sans-serif"; ctx.textAlign = "left";
        ctx.fillText(lbl, x2 + 3, y + 3.5);
      }};
      drawLvl(tr.entry_price, "#4ea1ff", `E ${{tr.entry_price.toFixed(2)}}`);
      drawLvl(tr.sl_price, "#ef5350", `SL ${{tr.sl_price.toFixed(2)}}`);
      drawLvl(tr.target_price, "#26a69a", `3R ${{tr.target_price.toFixed(2)}}`);
    }}
  }}

  // Crosshair
  if (hoverIdx >= 0 && hoverIdx < slice.length) {{
    const x = xOf(hoverIdx);
    ctx.strokeStyle = "rgba(209,212,220,0.35)";
    ctx.setLineDash([3, 3]);
    ctx.beginPath(); ctx.moveTo(x, padT); ctx.lineTo(x, H - padB); ctx.stroke();
    ctx.setLineDash([]);
    const b = slice[hoverIdx];
    ohlcEl.innerHTML = `<span class="muted">${{b[0]}}</span> &nbsp;O:<b>${{b[1].toFixed(2)}}</b> &nbsp;H:<b class="pos">${{b[2].toFixed(2)}}</b> &nbsp;L:<b class="neg">${{b[3].toFixed(2)}}</b> &nbsp;C:<b>${{b[4].toFixed(2)}}</b>`;
  }}
}}

cv.onmousemove = (e) => {{
  const rect = cv.getBoundingClientRect();
  const x = e.clientX - rect.left;
  if (dragging) {{
    const dx = x - dragX;
    const stepX = (rect.width - 78) / viewCount;
    startIdx = Math.round(dragStartIdx - dx / stepX);
    draw();
    return;
  }}
  const stepX = (rect.width - 78) / viewCount;
  hoverIdx = Math.floor((x - 10) / stepX);
  draw();
}};
cv.onmousedown = (e) => {{ dragging = true; dragX = e.clientX - cv.getBoundingClientRect().left; dragStartIdx = startIdx; }};
window.onmouseup = () => {{ dragging = false; }};
cv.onwheel = (e) => {{
  e.preventDefault();
  const factor = e.deltaY > 0 ? 1.2 : 0.82;
  const newCount = Math.round(viewCount * factor);
  const delta = newCount - viewCount;
  viewCount = newCount;
  startIdx -= Math.round(delta / 2);
  draw();
}};
window.onresize = draw;
document.getElementById("btn5m").onclick = () => {{ tf = "5m"; btn5m.classList.add("active"); btn30m.classList.remove("active"); focusTrade(); }};
document.getElementById("btn30m").onclick = () => {{ tf = "30m"; btn30m.classList.add("active"); btn5m.classList.remove("active"); focusTrade(); }};
document.getElementById("btnFocus").onclick = focusTrade;
document.getElementById("btnZoomIn").onclick = () => {{ viewCount = Math.max(15, Math.round(viewCount * 0.78)); draw(); }};
document.getElementById("btnZoomOut").onclick = () => {{ viewCount = Math.round(viewCount * 1.28); draw(); }};
sel.onchange = () => {{ tradeIdx = parseInt(sel.value, 10) || 0; updateInfo(); focusTrade(); }};

updateInfo();
focusTrade();
</script>
</body>
</html>
"""


def _build_one_symbol(
    sym: str,
    trades: list[dict],
    data_root: str,
    warmup_start: str,
    end: str,
    out_dir: str,
) -> tuple[str, int]:
    years = list(range(int(warmup_start[:4]), int(end[:4]) + 1))
    candles = load_symbol_5m_candles(
        data_root=data_root,
        symbol=sym,
        years=years,
        start=warmup_start,
        end=f"{end} 23:59:59",
    )
    det = CausalVRZDetector(BOFPureConfig())
    for c in candles:
        det.update(c)

    # Keep 5m bars from 2025-12-26 onward to stay compact while preserving context
    bars_5m = [
        [c.timestamp.strftime("%Y-%m-%d %H:%M"), round(c.open, 2), round(c.high, 2), round(c.low, 2), round(c.close, 2)]
        for c in candles
        if c.timestamp.strftime("%Y-%m-%d") >= "2025-12-26"
    ]
    bars_30m = [
        [b.timestamp.strftime("%Y-%m-%d %H:%M"), round(b.open, 2), round(b.high, 2), round(b.low, 2), round(b.close, 2)]
        for b in det.bars_30m
    ]
    pivots_30m = [
        {
            "ts": p.pivot_open_time.strftime("%Y-%m-%d %H:%M"),
            "kind": p.kind,
            "price": round(p.price, 2),
        }
        for p in det.pivots
    ]

    html_doc = _render_symbol_html(sym, bars_5m, bars_30m, pivots_30m, trades)
    out_path = Path(out_dir) / f"{sym}.html"
    out_path.write_text(html_doc, encoding="utf-8")
    return sym, len(trades)


def main() -> None:
    p = argparse.ArgumentParser(description="Generate interactive BOF_Pure per-symbol HTML charts.")
    p.add_argument("--csv", required=True, help="Input BOF_Pure trade ledger CSV")
    p.add_argument("--data-root", default="Data")
    p.add_argument("--warmup-start", default="2025-12-01")
    p.add_argument("--end", default="2026-03-31")
    p.add_argument("--out-dir", default="output/BOF_Pure/charts")
    p.add_argument("--workers", type=int, default=6)
    args = p.parse_args()

    grouped = _load_trades_by_symbol(Path(args.csv))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"Generating charts for {len(grouped)} symbols -> {out_dir} (workers={args.workers})", flush=True)

    done = 0
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futs = [
            pool.submit(_build_one_symbol, sym, trs, args.data_root, args.warmup_start, args.end, str(out_dir))
            for sym, trs in sorted(grouped.items())
        ]
        for fut in as_completed(futs):
            sym, _ = fut.result()
            done += 1
            if done % 100 == 0 or done == len(grouped):
                print(f"  [{done}/{len(grouped)}] {sym}", flush=True)
    print(f"Done! Wrote {done} symbol chart HTML files in {out_dir}", flush=True)


if __name__ == "__main__":
    main()
