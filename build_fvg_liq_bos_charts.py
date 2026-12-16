"""Generate offline TradingView-style HTML5 Canvas charts for FVG + Liquidity + BOS trades.

Each symbol gets `charts/fvg_liq_bos_q1_2026/<SYMBOL>.html`, supporting:
  - Deep-linking via ?date=YYYY-MM-DD&entry=HH:MM
  - 5m / 15m timeframe toggle
  - Shaded FVG Zone box, Liquidity level, BOS level, Entry / SL / 1:1.5 BE / 3R Target lines
  - Trade selector, zoom/pan, Fit View, crosshair OHLC tooltip
  - Zero external CDN dependencies (works offline from file:///)
"""

from __future__ import annotations

import argparse
import csv
import html
import json
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from data_loader.csv_loader import load_symbol_5m_candles

CSV_SOURCES = [
    ("15m/15m (2-Bar)", "output/fvg_liq_bos_15m_p2_q1_2026.csv"),
    ("15m/15m", "output/fvg_liq_bos_15m_q1_2026.csv"),
    ("15m/5m", "output/fvg_liq_bos_15m5m_q1_2026.csv"),
    ("5m/5m", "output/fvg_liq_bos_5m_q1_2026.csv"),
    ("15m-Raw", "output/fvg_raw_15m_q1_2026.csv"),
]


def _load_all_trades() -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for var_label, path_str in CSV_SOURCES:
        p = Path(path_str)
        if not p.exists():
            continue
        with p.open("r", encoding="utf-8", newline="") as fh:
            for r in csv.DictReader(fh):
                grouped[r["Symbol"]].append(
                    {
                        "var": var_label,
                        "side": r["Side"],
                        "fvg_time": r["FVG_Time"],
                        "bos_time": r["BOS_Time"],
                        "confirm_time": r["Confirm_Time"],
                        "entry_time": r["Entry_Time"],
                        "exit_time": r["Exit_Time"],
                        "date": r["Entry_Time"][:10],
                        "entry_hhmm": r["Entry_Time"][11:16],
                        "fvg_low": float(r["FVG_Low"]),
                        "fvg_high": float(r["FVG_High"]),
                        "liq_level": float(r["Liq_Level"]),
                        "bos_level": float(r["BOS_Level"]),
                        "entry_price": float(r["Entry_Price"]),
                        "initial_sl": float(r["Initial_SL"]),
                        "target_price": float(r["Target_Price"]),
                        "exit_price": float(r["Exit_Price"]),
                        "be": r["BE_Triggered"].strip().lower() == "true",
                        "exit_reason": r["Exit_Reason"],
                        "pnl_pct": float(r["PnL_Pct"]),
                        "r_mult": float(r["R_Multiple"]),
                        "pnl_rs": float(r["PnL_Rs"]),
                    }
                )
    for sym in grouped:
        grouped[sym].sort(key=lambda x: (x["entry_time"], x["var"]))
    return dict(grouped)


def _resample_15m(bars_5m: list[list]) -> list[list]:
    """Aggregate [ts_sec, o, h, l, c, v, label] into 15m buckets."""
    out: list[list] = []
    cur_key = None
    cur = None
    for b in bars_5m:
        dt_str = b[6]  # "YYYY-MM-DD HH:MM"
        minute = int(dt_str[14:16])
        bmin = (minute // 15) * 15
        key = f"{dt_str[:14]}{bmin:02d}"
        if cur is None or key != cur_key:
            if cur is not None:
                out.append(cur)
            cur_key = key
            cur = [b[0], b[1], b[2], b[3], b[4], b[5], key]
        else:
            if b[2] > cur[2]:
                cur[2] = b[2]
            if b[3] < cur[3]:
                cur[3] = b[3]
            cur[4] = b[4]
            cur[5] += b[5]
    if cur is not None:
        out.append(cur)
    return out


def _render_chart_html(symbol: str, bars_5m: list[list], bars_15m: list[list], trades: list[dict]) -> str:
    safe_sym = html.escape(symbol)
    payload = json.dumps({"s": symbol, "b5": bars_5m, "b15": bars_15m, "t": trades}, separators=(",", ":"))
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>{safe_sym} — FVG + LIQ + BOS Chart</title>
<style>
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:#131722; color:#d1d4dc; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; height:100vh; display:flex; flex-direction:column; overflow:hidden; }}
  .topbar {{ display:flex; align-items:center; gap:10px; padding:8px 14px; background:#1e222d; border-bottom:1px solid #2a2e39; flex-wrap:wrap; }}
  .sym {{ font-size:16px; font-weight:700; color:#fff; }}
  button, select {{ background:#262b38; color:#d1d4dc; border:1px solid #363a45; border-radius:5px; padding:4px 10px; font-size:12px; cursor:pointer; }}
  button:hover {{ border-color:#4ea1ff; color:#fff; }}
  button.active {{ background:#2962ff; border-color:#4ea1ff; color:#fff; font-weight:600; }}
  .main {{ flex:1; display:flex; min-height:0; }}
  .chart-wrap {{ flex:1; position:relative; min-width:0; }}
  canvas {{ width:100%; height:100%; display:block; cursor:crosshair; }}
  .side {{ width:290px; background:#1e222d; border-left:1px solid #2a2e39; padding:12px; overflow:auto; font-size:12px; }}
  .card {{ background:#131722; border:1px solid #2a2e39; border-radius:6px; padding:10px; margin-bottom:10px; }}
  .card h3 {{ margin:0 0 8px 0; font-size:12px; text-transform:uppercase; color:#787b86; }}
  .kv {{ display:flex; justify-content:space-between; margin:4px 0; font-variant-numeric:tabular-nums; }}
  .k {{ color:#787b86; }}
  .v {{ color:#fff; font-weight:600; }}
  .pos {{ color:#26a69a; }}
  .neg {{ color:#ef5350; }}
  #hud {{ position:absolute; left:12px; top:10px; background:rgba(19,23,34,0.82); padding:5px 9px; border-radius:5px; font-size:11.5px; pointer-events:none; font-variant-numeric:tabular-nums; }}
</style>
</head>
<body>
<div class="topbar">
  <span class="sym">{safe_sym} · NSE</span>
  <button id="btn5m" onclick="setTf('5m')">5m</button>
  <button id="btn15m" class="active" onclick="setTf('15m')">15m</button>
  <select id="tradeSel" onchange="selectTrade(this.value)"></select>
  <button onclick="focusSelectedTrade()">Focus Trade</button>
  <button onclick="zoom(0.75)">Zoom +</button>
  <button onclick="zoom(1.33)">Zoom -</button>
</div>
<div class="main">
  <div class="chart-wrap">
    <canvas id="cv"></canvas>
    <div id="hud">Move cursor over candles</div>
  </div>
  <div class="side">
    <div class="card" id="auditCard"><h3>Trade Audit</h3></div>
    <div class="card">
      <h3>Overlay Legend</h3>
      <div class="kv"><span class="k">Purple Box</span><span class="v" style="color:#ab47bc;">FVG Zone</span></div>
      <div class="kv"><span class="k">Amber Dashed</span><span class="v" style="color:#ffb74d;">Liquidity Level</span></div>
      <div class="kv"><span class="k">Cyan Dashed</span><span class="v" style="color:#26c6da;">BOS Level</span></div>
      <div class="kv"><span class="k">Blue Line</span><span class="v" style="color:#4ea1ff;">Entry</span></div>
      <div class="kv"><span class="k">Red Line</span><span class="v" style="color:#ef5350;">Initial SL</span></div>
      <div class="kv"><span class="k">Green Line</span><span class="v" style="color:#26a69a;">3R Target</span></div>
    </div>
  </div>
</div>
<script>
const D = {payload};
let tf = '15m';
let bars = D.b15;
let curIdx = 0;
let viewStart = 0, viewEnd = 0;
let mouseX = -1, mouseY = -1;
let dragging = false, dragX = 0, dragStart = 0;
const cv = document.getElementById('cv');
const ctx = cv.getContext('2d');

function init() {{
  const sel = document.getElementById('tradeSel');
  D.t.forEach((t, i) => {{
    const opt = document.createElement('option');
    opt.value = i;
    opt.textContent = `[${{t.var}}] ${{t.entry_time}} ${{t.side}} (${{t.exit_reason}} ${{t.r_mult>=0?'+':''}}${{t.r_mult.toFixed(2)}}R)`;
    sel.appendChild(opt);
  }});
  const q = new URLSearchParams(location.search);
  const qDate = q.get('date'), qEntry = q.get('entry');
  let startIdx = 0;
  if (qDate) {{
    const found = D.t.findIndex(t => t.date === qDate && (!qEntry || t.entry_hhmm === qEntry));
    if (found >= 0) startIdx = found;
  }}
  window.addEventListener('resize', draw);
  cv.addEventListener('wheel', e => {{
    e.preventDefault();
    zoom(e.deltaY > 0 ? 1.15 : 0.87);
  }}, {{passive:false}});
  cv.addEventListener('mousedown', e => {{ dragging = true; dragX = e.clientX; dragStart = viewStart; }});
  window.addEventListener('mouseup', () => dragging = false);
  window.addEventListener('mousemove', e => {{
    const r = cv.getBoundingClientRect();
    mouseX = e.clientX - r.left;
    mouseY = e.clientY - r.top;
    if (dragging) {{
      const span = viewEnd - viewStart;
      const shift = Math.round((dragX - e.clientX) / cv.width * span);
      viewStart = Math.max(0, Math.min(bars.length - span, dragStart + shift));
      viewEnd = viewStart + span;
    }}
    draw();
  }});
  selectTrade(startIdx);
}}

function setTf(newTf) {{
  tf = newTf;
  bars = tf === '15m' ? D.b15 : D.b5;
  document.getElementById('btn5m').classList.toggle('active', tf === '5m');
  document.getElementById('btn15m').classList.toggle('active', tf === '15m');
  focusSelectedTrade();
}}

function selectTrade(idx) {{
  curIdx = Number(idx) || 0;
  document.getElementById('tradeSel').value = curIdx;
  renderAudit();
  focusSelectedTrade();
}}

function focusSelectedTrade() {{
  const t = D.t[curIdx];
  if (!t || !bars.length) return;
  const fvgDt = t.fvg_time;
  const exitDt = t.exit_time || t.entry_time;
  let i0 = bars.findIndex(b => b[6] >= fvgDt);
  let i1 = bars.findIndex(b => b[6] >= exitDt);
  if (i0 < 0) i0 = 0;
  if (i1 < 0) i1 = bars.length - 1;
  const pad = tf === '15m' ? 14 : 30;
  viewStart = Math.max(0, i0 - pad);
  viewEnd = Math.min(bars.length, i1 + pad);
  if (viewEnd - viewStart < 25) viewEnd = Math.min(bars.length, viewStart + 25);
  draw();
}}

function zoom(factor) {{
  const span = Math.max(15, Math.min(bars.length, Math.round((viewEnd - viewStart) * factor)));
  const mid = Math.round((viewStart + viewEnd) / 2);
  viewStart = Math.max(0, mid - Math.floor(span / 2));
  viewEnd = Math.min(bars.length, viewStart + span);
  draw();
}}

function renderAudit() {{
  const t = D.t[curIdx];
  if (!t) return;
  const cls = t.pnl_rs >= 0 ? 'pos' : 'neg';
  document.getElementById('auditCard').innerHTML = `
    <h3>Trade Audit (${{t.var}})</h3>
    <div class="kv"><span class="k">Side</span><span class="v">${{t.side}}</span></div>
    <div class="kv"><span class="k">FVG Time</span><span class="v">${{t.fvg_time}}</span></div>
    <div class="kv"><span class="k">FVG Zone</span><span class="v">${{t.fvg_low.toFixed(2)}} – ${{t.fvg_high.toFixed(2)}}</span></div>
    <div class="kv"><span class="k">Liquidity</span><span class="v">${{t.liq_level.toFixed(2)}}</span></div>
    <div class="kv"><span class="k">BOS Level</span><span class="v">${{t.bos_level.toFixed(2)}}</span></div>
    <div class="kv"><span class="k">Entry Time</span><span class="v">${{t.entry_time}}</span></div>
    <div class="kv"><span class="k">Entry Price</span><span class="v">${{t.entry_price.toFixed(2)}}</span></div>
    <div class="kv"><span class="k">Initial SL</span><span class="v">${{t.initial_sl.toFixed(2)}}</span></div>
    <div class="kv"><span class="k">3R Target</span><span class="v">${{t.target_price.toFixed(2)}}</span></div>
    <div class="kv"><span class="k">Exit</span><span class="v">${{t.exit_reason}} @ ${{t.exit_price.toFixed(2)}}</span></div>
    <div class="kv"><span class="k">PnL / R</span><span class="v ${{cls}}">${{t.r_mult>=0?'+':''}}${{t.r_mult.toFixed(2)}}R (₹${{Math.round(t.pnl_rs).toLocaleString('en-IN')}})</span></div>
  `;
}}

function draw() {{
  const rect = cv.parentElement.getBoundingClientRect();
  cv.width = rect.width;
  cv.height = rect.height;
  const W = cv.width, H = cv.height;
  ctx.fillStyle = '#131722';
  ctx.fillRect(0, 0, W, H);
  const vis = bars.slice(viewStart, viewEnd);
  if (!vis.length) return;

  const t = D.t[curIdx];
  let lo = Infinity, hi = -Infinity;
  for (const b of vis) {{ if (b[3] < lo) lo = b[3]; if (b[2] > hi) hi = b[2]; }}
  if (t) {{
    lo = Math.min(lo, t.fvg_low, t.initial_sl);
    hi = Math.max(hi, t.fvg_high, t.target_price);
  }}
  const padY = (hi - lo) * 0.08 || 1;
  lo -= padY; hi += padY;
  const padL = 12, padR = 66, padT = 24, padB = 26;
  const cw = W - padL - padR, ch = H - padT - padB;
  const yOf = p => padT + (hi - p) / (hi - lo) * ch;
  const stepX = cw / vis.length;
  const bw = Math.max(2, stepX * 0.65);

  // Price grid
  ctx.strokeStyle = '#1e222d'; ctx.fillStyle = '#787b86'; ctx.font = '11px sans-serif';
  for (let g = 0; g <= 5; g++) {{
    const p = lo + (hi - lo) * g / 5;
    const y = yOf(p);
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(W - padR, y); ctx.stroke();
    ctx.fillText(p.toFixed(2), W - padR + 6, y + 4);
  }}

  // FVG Box & Trade Levels
  if (t) {{
    const xStartIdx = vis.findIndex(b => b[6] >= t.fvg_time);
    const x0 = xStartIdx >= 0 ? padL + xStartIdx * stepX : padL;
    const yTop = yOf(t.fvg_high), yBot = yOf(t.fvg_low);
    ctx.fillStyle = 'rgba(171, 71, 188, 0.22)';
    ctx.fillRect(x0, yTop, (W - padR) - x0, Math.max(2, yBot - yTop));
    ctx.strokeStyle = '#ab47bc'; ctx.lineWidth = 1;
    ctx.strokeRect(x0, yTop, (W - padR) - x0, Math.max(2, yBot - yTop));

    const hLine = (p, color, dash, label) => {{
      if (!p) return;
      const y = yOf(p);
      ctx.save(); ctx.strokeStyle = color; ctx.setLineDash(dash);
      ctx.beginPath(); ctx.moveTo(x0, y); ctx.lineTo(W - padR, y); ctx.stroke();
      ctx.fillStyle = color; ctx.font = '10px sans-serif';
      ctx.fillText(`${{label}} ${{p.toFixed(2)}}`, x0 + 4, y - 3);
      ctx.restore();
    }};
    ctx.fillStyle = '#ce93d8'; ctx.font = '10px sans-serif';
    ctx.fillText('FVG', x0 + 4, yTop + 11);
    hLine(t.liq_level, '#ffb74d', [5,4], 'LIQ');
    hLine(t.bos_level, '#26c6da', [5,4], 'BOS');
    hLine(t.entry_price, '#4ea1ff', [], 'ENTRY');
    hLine(t.initial_sl, '#ef5350', [], 'SL');
    hLine(t.target_price, '#26a69a', [], '3R');
  }}

  // Candles
  vis.forEach((b, i) => {{
    const x = padL + i * stepX + stepX / 2;
    const up = b[4] >= b[1];
    ctx.strokeStyle = up ? '#26a69a' : '#ef5350';
    ctx.fillStyle = up ? '#26a69a' : '#ef5350';
    ctx.beginPath(); ctx.moveTo(x, yOf(b[2])); ctx.lineTo(x, yOf(b[3])); ctx.stroke();
    const yO = yOf(b[1]), yC = yOf(b[4]);
    ctx.fillRect(x - bw / 2, Math.min(yO, yC), bw, Math.max(1.5, Math.abs(yC - yO)));
  }});

  // Entry & Exit vertical markers
  if (t) {{
    const mark = (dt, label, color) => {{
      const idx = vis.findIndex(b => b[6] >= dt);
      if (idx < 0) return;
      const x = padL + idx * stepX + stepX / 2;
      ctx.save(); ctx.strokeStyle = color; ctx.setLineDash([3,3]);
      ctx.beginPath(); ctx.moveTo(x, padT); ctx.lineTo(x, H - padB); ctx.stroke();
      ctx.fillStyle = color; ctx.fillText(label, x + 3, padT + 12);
      ctx.restore();
    }};
    mark(t.entry_time, 'ENTRY', '#4ea1ff');
    mark(t.exit_time, t.exit_reason, t.pnl_rs >= 0 ? '#26a69a' : '#ef5350');
  }}

  // Crosshair HUD
  if (mouseX >= padL && mouseX <= W - padR) {{
    const bi = Math.floor((mouseX - padL) / stepX);
    if (bi >= 0 && bi < vis.length) {{
      const b = vis[bi];
      document.getElementById('hud').textContent = `${{b[6]}} | O:${{b[1]}} H:${{b[2]}} L:${{b[3]}} C:${{b[4]}}`;
    }}
  }}
}}
init();
</script>
</body>
</html>"""


def _build_symbol_task(sym: str, trades: list[dict], data_root: str, out_dir: str) -> str:
    candles = load_symbol_5m_candles(
        data_root=data_root,
        symbol=sym,
        years=[2025, 2026],
        start="2025-12-20",
        end="2026-04-01 23:59:59",
    )
    bars_5m = [
        [int(c.timestamp.timestamp()), c.open, c.high, c.low, c.close, c.volume, c.timestamp.strftime("%Y-%m-%d %H:%M")]
        for c in candles
    ]
    bars_15m = _resample_15m(bars_5m)
    out_path = Path(out_dir) / f"{sym}.html"
    out_path.write_text(_render_chart_html(sym, bars_5m, bars_15m, trades), encoding="utf-8")
    return sym


def main() -> None:
    p = argparse.ArgumentParser(description="Build interactive FVG + LIQ + BOS symbol charts.")
    p.add_argument("--data-root", default="Data")
    p.add_argument("--out-dir", default="charts/fvg_liq_bos_q1_2026")
    p.add_argument("--workers", type=int, default=4)
    args = p.parse_args()

    grouped = _load_all_trades()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"Generating charts for {len(grouped)} symbols -> {out_dir}")

    done = 0
    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = [pool.submit(_build_symbol_task, sym, tr, args.data_root, str(out_dir)) for sym, tr in grouped.items()]
        for fut in as_completed(futs):
            fut.result()
            done += 1
            if done % 100 == 0 or done == len(grouped):
                print(f"  Charts built: {done}/{len(grouped)}")


if __name__ == "__main__":
    main()
