"""Generate TradingView-style offline interactive HTML charts for BOF_Pure trades.

Matches the full feature set of visualizer/chart_builder.py:
  - Top bar: 5m / 30m toggle, Fit View, Auto Y, Jump to Latest, Draw Y Line, trade selector
  - Causal Bar Replay sidebar: slider, -1/+1 Bar (Arrow keys), Play/Pause, step size (1/2/3/5/10),
    Hide Future Candles, Focus Trade Candle (till Trade End), -1/+1 Day, Prev/Next Trade
  - Yellow User Lines card: draw click-to-place horizontal reference lines, Show/Hide, Snap OHLC, Clear, List
  - Trade Decision Audit card: exact BOF_Pure rule-by-rule breakdown for the selected trade
  - Manual Review card (localStorage): Decision dropdown, reason notes with word counter, Save, Export CSV
  - Active VRZ Levels card: shows latest confirmed VRZ High & VRZ Low known at the replay bar
  - Zero external CDN dependencies (pure HTML5 Canvas, works offline from file:///)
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
                    "risk_per_share": float(r["risk_per_share"]),
                    "exit_price": float(r["exit_price"]) if r["exit_price"] else 0.0,
                    "exit_reason": r["exit_reason"],
                    "qty": int(r["quantity"]),
                    "pnl": float(r["pnl"]),
                    "r_multiple": float(r["r_multiple"]),
                    "bem_pct": float(r["bem_pct"]) * 100.0,
                    "bo_wick_pct": float(r["breakout_wick_ratio"]) * 100.0,
                    "fail_wick_pct": float(r["failure_wick_ratio"]) * 100.0,
                    "fail_body_pct": float(r["failure_body_ratio"]) * 100.0,
                    "amb": r["same_bar_conflict"].strip().lower() == "true",
                    "trend": r["trend_state"],
                }
            )
    for sym in grouped:
        grouped[sym].sort(key=lambda x: x["entry_ts"])
    return dict(grouped)


def _render_symbol_html(
    symbol: str,
    bars_5m: list[list],
    bars_30m: list[list],
    pivots_30m: list[dict],
    trades: list[dict],
    variant_label: str,
) -> str:
    safe_sym = html.escape(symbol)
    safe_var = html.escape(variant_label)
    payload = json.dumps(
        {"s": symbol, "v": variant_label, "b5": bars_5m, "b30": bars_30m, "p30": pivots_30m, "t": trades},
        separators=(",", ":"),
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>{safe_sym} — BOF_Pure ({safe_var})</title>
<style>
  :root {{ --bg:#131722; --panel:#1e222d; --border:#2a2e39; --txt:#d1d4dc; --muted:#787b86; --up:#26a69a; --dn:#ef5350; --acc:#2962ff; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--txt); font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; height:100vh; display:flex; flex-direction:column; overflow:hidden; }}
  .topbar {{ display:flex; align-items:center; gap:7px; padding:7px 12px; background:var(--panel); border-bottom:1px solid var(--border); flex-wrap:wrap; }}
  .symbol-badge {{ font-size:15px; font-weight:700; color:#fff; margin-right:4px; }}
  .btn {{ background:#131722; color:var(--txt); border:1px solid #363a45; border-radius:5px; padding:4px 9px; font-size:11.5px; cursor:pointer; }}
  .btn:hover {{ border-color:#4ea1ff; color:#fff; }}
  .btn.active, .btn-primary {{ background:var(--acc); border-color:#4ea1ff; color:#fff; font-weight:600; }}
  .btn-group {{ display:flex; gap:3px; }}
  .meta-pill {{ font-size:11px; color:#9aa0ad; background:#131722; border:1px solid var(--border); border-radius:4px; padding:3px 7px; font-variant-numeric:tabular-nums; }}
  .workspace {{ flex:1; min-height:0; display:flex; overflow:hidden; }}
  .chart-wrap {{ position:relative; flex:1; min-width:0; min-height:0; }}
  canvas {{ width:100%; height:100%; display:block; cursor:crosshair; }}
  .ohlc-hud {{ position:absolute; top:8px; left:10px; font-size:11.5px; font-variant-numeric:tabular-nums; background:rgba(19,23,34,0.86); padding:3px 8px; border-radius:4px; pointer-events:none; border:1px solid rgba(42,46,57,0.7); }}
  .sidebar {{ width:300px; min-width:270px; max-width:340px; background:#181c27; border-left:1px solid var(--border); overflow-y:auto; padding:8px; display:flex; flex-direction:column; gap:8px; }}
  .card {{ background:var(--panel); border:1px solid var(--border); border-radius:6px; padding:8px 10px; }}
  .card-title {{ display:flex; align-items:center; justify-content:space-between; font-size:11px; font-weight:700; text-transform:uppercase; color:#d1d4dc; margin-bottom:6px; letter-spacing:0.3px; }}
  .replay-row {{ display:flex; gap:4px; align-items:center; margin-top:5px; flex-wrap:wrap; }}
  .replay-row .btn {{ flex:1; text-align:center; padding:4px 5px; font-size:11px; }}
  .step-btn {{ min-width:26px; padding:2px 4px !important; }}
  .chk-row {{ display:flex; align-items:center; gap:6px; font-size:11.5px; color:var(--txt); margin-top:5px; cursor:pointer; user-select:none; }}
  .chk-row input {{ margin:0; cursor:pointer; }}
  input[type="range"] {{ width:100%; accent-color:var(--acc); }}
  .pos {{ color:var(--up); }} .neg {{ color:var(--dn); }} .warn {{ color:#f5c542; }} .muted {{ color:var(--muted); }}
  .kv {{ display:flex; justify-content:space-between; font-size:11.5px; padding:2px 0; border-bottom:1px solid rgba(42,46,57,0.45); font-variant-numeric:tabular-nums; }}
  .kv:last-child {{ border-bottom:none; }}
  .line-item {{ display:flex; align-items:center; justify-content:space-between; font-size:11px; background:#131722; padding:3px 6px; border-radius:4px; font-variant-numeric:tabular-nums; }}
  .line-del {{ color:#ef5350; cursor:pointer; font-weight:700; padding:0 4px; }}
  textarea, select {{ background:#131722; color:var(--txt); border:1px solid #363a45; border-radius:4px; padding:4px 6px; font-size:11.5px; }}
  .badge {{ display:inline-block; padding:1px 6px; border-radius:4px; font-size:10px; font-weight:700; }}
  .b-long {{ background:#1b4d3e; color:#26a69a; }} .b-short {{ background:#4a2026; color:#ef5350; }}
</style>
</head>
<body>
  <div class="topbar">
    <span class="symbol-badge" id="symLabel">{safe_sym}</span>
    <div class="btn-group">
      <button class="btn active" id="btn5m" data-tf="5m">5m</button>
      <button class="btn" id="btn30m" data-tf="30m">30m</button>
    </div>
    <button class="btn" id="fitBtn">Fit View</button>
    <button class="btn active" id="autoYBtn" title="Auto-scale Y axis to visible candles">Auto Y</button>
    <button class="btn" id="latestBtn">Jump to Latest</button>
    <button class="btn" id="drawYLineBtn" title="Click chart to add yellow horizontal reference line">Draw Y Line</button>
    <button class="btn active" id="poolVrzBtn" title="Toggle between 3-High/3-Low VRZ Pool and Trade VRZ Only">VRZ Pool (3)</button>
    <select id="tradeSel" style="max-width:260px;"></select>
    <span class="meta-pill" id="cfgPill">{safe_var}</span>
    <span class="meta-pill" id="asOfPill">As of: —</span>
  </div>

  <div class="workspace">
    <div class="chart-wrap">
      <canvas id="cv"></canvas>
      <div class="ohlc-hud" id="hud">Hover candles to inspect OHLC</div>
    </div>

    <aside class="sidebar">
      <!-- Causal Bar Replay Card -->
      <div class="card">
        <div class="card-title">
          <span>Causal Replay</span>
          <span id="replayPct" class="muted">100%</span>
        </div>
        <input type="range" id="replaySlider" min="0" max="0" value="0" />
        <div class="replay-row">
          <button class="btn" id="prevBarBtn" title="Left Arrow">&larr; -1 Bar</button>
          <button class="btn" id="nextBarBtn" title="Right Arrow">+1 Bar &rarr;</button>
          <button class="btn" id="playBtn">Play</button>
        </div>
        <div class="replay-row" id="stepSizeRow">
          <span class="muted" style="font-size:10.5px;">Step:</span>
          <button class="btn step-btn active" data-step="1">1</button>
          <button class="btn step-btn" data-step="2">2</button>
          <button class="btn step-btn" data-step="3">3</button>
          <button class="btn step-btn" data-step="5">5</button>
          <button class="btn step-btn" data-step="10">10</button>
        </div>
        <label class="chk-row"><input type="checkbox" id="hideFutureChk" checked /><span>Hide future candles</span></label>
        <label class="chk-row"><input type="checkbox" id="focusTradeChk" /><span>Focus Trade Candle (till Trade End)</span></label>
        <label class="chk-row"><input type="checkbox" id="clickAuditChk" checked /><span>Click candle to jump Replay</span></label>
        <div class="replay-row">
          <button class="btn" id="prevDayBtn">&larr; -1 Day</button>
          <button class="btn" id="nextDayBtn">+1 Day &rarr;</button>
        </div>
        <div class="replay-row">
          <button class="btn" id="prevTradeBtn">&larr; Prev Trade</button>
          <button class="btn" id="nextTradeBtn">Next Trade &rarr;</button>
        </div>
      </div>

      <!-- Yellow User Lines Card -->
      <div class="card">
        <div class="card-title">
          <span style="color:#f5c542;">User Y Lines</span>
          <span id="userLinesCount" class="muted">0</span>
        </div>
        <div class="replay-row" style="margin-top:0;margin-bottom:5px;">
          <label class="chk-row" style="margin-top:0;"><input type="checkbox" id="showUserLinesChk" checked /><span>Show</span></label>
          <label class="chk-row" style="margin-top:0;"><input type="checkbox" id="snapUserLineChk" checked /><span>Snap OHLC</span></label>
          <button class="btn" id="clearUserLinesBtn" style="flex:0;padding:2px 7px;margin-left:auto;">Clear</button>
        </div>
        <div id="userLinesList" style="display:flex;flex-direction:column;gap:4px;max-height:110px;overflow-y:auto;"></div>
      </div>

      <!-- Active VRZ Levels Card -->
      <div class="card">
        <div class="card-title">
          <span>Active 30m VRZ (Causal)</span>
          <span id="vrzZoneBadge" class="muted">—</span>
        </div>
        <div id="vrzLevelsBody"></div>
      </div>

      <!-- Trade Decision Audit Card -->
      <div class="card">
        <div class="card-title">
          <span style="color:#4ea1ff;">Trade Decision Audit</span>
          <span id="tradeAuditBadge"></span>
        </div>
        <div id="tradeAuditBody"></div>
      </div>

      <!-- Manual Review Card (localStorage) -->
      <div class="card">
        <div class="card-title">
          <span>Manual Review</span>
          <span id="manualSaveStatus" class="pos"></span>
        </div>
        <div class="replay-row" style="margin-top:0;">
          <select id="manualDecisionSel" style="width:100%;">
            <option value="Pending">Pending</option>
            <option value="Valid">Valid (Follows Rules)</option>
            <option value="Invalid">Invalid (Rule Deviation)</option>
            <option value="Skip">Skip / Ambiguous</option>
          </select>
        </div>
        <div style="display:flex;justify-content:space-between;margin-top:6px;font-size:10.5px;">
          <span class="muted">Notes</span>
          <span id="manualWordCount" class="muted">0 / 50 words</span>
        </div>
        <textarea id="manualReasonTxt" rows="3" style="width:100%;margin-top:3px;" placeholder="Enter audit note (e.g. C3 checked OK)..."></textarea>
        <div class="replay-row">
          <button class="btn btn-primary" id="saveManualBtn">Save Review</button>
          <button class="btn" id="exportManualCsvBtn">Export CSV</button>
        </div>
      </div>
    </aside>
  </div>

<script>
const D = {payload};
const REVIEW_PREFIX = "bof_pure_review::";
const LINES_KEY = "bof_pure_lines::" + D.s;

const cv = document.getElementById("cv");
const ctx = cv.getContext("2d");
const hud = document.getElementById("hud");
const sel = document.getElementById("tradeSel");
const slider = document.getElementById("replaySlider");

let tf = "5m";
let tradeIdx = 0;
let replayIdx = 0;
let stepSize = 1;
let startIdx = 0.0;
let viewCount = 80.0;
let autoY = true;
let showVrzPool = true;
let manualYMin = 0, manualYMax = 100;
let lastAutoMin = 0, lastAutoMax = 100;
let hoverX = null, hoverY = null;
let hoverIdx = -1;
let isDragging = false, isYDragging = false, dragMoved = false;
let dragX = 0, dragY = 0, dragStartIdx = 0, dragYMin = 0, dragYMax = 0;
let drawMode = false;
let playTimer = null;
let rafPending = false;
let lastCW = 0, lastCH = 0, lastDPR = 0;
const PAD = {{ left: 8, right: 68, top: 28, bottom: 24 }};
let userLines = [];
try {{ userLines = JSON.parse(localStorage.getItem(LINES_KEY) || "[]"); }} catch {{ userLines = []; }}

function scheduleDraw() {{
  if (rafPending) return;
  rafPending = true;
  requestAnimationFrame(() => {{ rafPending = false; draw(); }});
}}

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
  opt.textContent = `${{tr.date}} ${{tr.entry_hhmm}} · ${{tr.direction}} · ${{tr.exit_reason}} (${{tr.r_multiple>=0?'+':''}}${{tr.r_multiple.toFixed(2)}}R)`;
  sel.appendChild(opt);
}});

const qs = new URLSearchParams(location.search);
const qDate = qs.get("date"), qEntry = qs.get("entry");
if (qDate) {{
  const m = D.t.findIndex(tr => tr.date === qDate && (!qEntry || tr.entry_hhmm === qEntry));
  if (m >= 0) tradeIdx = m;
}}
sel.value = tradeIdx;

function syncSliderBounds() {{
  const arr = bars();
  slider.max = Math.max(0, arr.length - 1);
  replayIdx = Math.max(0, Math.min(arr.length - 1, replayIdx));
  slider.value = replayIdx;
  const pct = arr.length > 1 ? Math.round((replayIdx / (arr.length - 1)) * 100) : 100;
  document.getElementById("replayPct").textContent = pct + "%";
  document.getElementById("asOfPill").textContent = arr[replayIdx] ? `As of: ${{arr[replayIdx][0]}}` : "As of: —";
}}

function latestCausalPivots(asOfTs) {{
  let hi = null, lo = null;
  for (const p of D.p30) {{
    if (p.conf <= asOfTs) {{
      if (p.kind === "high") hi = p;
      else lo = p;
    }}
  }}
  return {{ hi, lo }};
}}

function latestCausalPool(asOfTs, n = 3, minSpacingPct = 0.003) {{
  const highs = [], lows = [];
  for (let i = D.p30.length - 1; i >= 0; i--) {{
    const p = D.p30[i];
    if (p.conf > asOfTs) continue;
    const arr = p.kind === "high" ? highs : lows;
    if (arr.length >= n) continue;
    if (minSpacingPct > 0 && arr.some(x => Math.abs(p.price - x.price) / x.price < minSpacingPct)) continue;
    arr.push(p);
  }}
  return {{ highs, lows }};
}}

function updateSidebarPanels() {{
  const arr = bars();
  const asOfTs = arr[replayIdx] ? arr[replayIdx][0] : "9999-99-99 99:99";
  const {{ highs, lows }} = latestCausalPool(asOfTs, 3, 0.003);
  const hi = highs[0] || null, lo = lows[0] || null;
  document.getElementById("vrzZoneBadge").textContent = (hi && lo) ? `${{highs.length}}H / ${{lows.length}}L` : "NONE";
  let vrzHtml = "";
  highs.forEach((p, i) => {{
    vrzHtml += `<div class="kv"><span class="muted">VRZ H${{i+1}} <small>(${{p.ts.slice(5)}})</small></span><span class="neg"><b>${{p.price.toFixed(2)}}</b></span></div>`;
  }});
  lows.forEach((p, i) => {{
    vrzHtml += `<div class="kv"><span class="muted">VRZ L${{i+1}} <small>(${{p.ts.slice(5)}})</small></span><span class="pos"><b>${{p.price.toFixed(2)}}</b></span></div>`;
  }});
  document.getElementById("vrzLevelsBody").innerHTML = vrzHtml || '<div class="muted" style="font-size:11px;">No confirmed pivots yet</div>';

  const tr = D.t[tradeIdx];
  if (!tr) {{ document.getElementById("tradeAuditBody").innerHTML = "No trades"; return; }}
  document.getElementById("tradeAuditBadge").innerHTML = `<span class="badge ${{tr.direction==='LONG'?'b-long':'b-short'}}">${{tr.direction}}</span>`;
  document.getElementById("tradeAuditBody").innerHTML =
    `<div class="kv"><span class="muted">VRZ ID</span><span><b>${{tr.zone_id}}</b></span></div>` +
    `<div class="kv"><span class="muted">Trade VRZ Band</span><span>[${{tr.vrz_low.toFixed(2)}} – ${{tr.vrz_high.toFixed(2)}}]</span></div>` +
    `<div class="kv"><span class="muted">Breakout (t)</span><span>${{tr.bo_ts.slice(5)}}</span></div>` +
    `<div class="kv"><span class="muted">Failure (t+1)</span><span>${{tr.fail_ts.slice(5)}}</span></div>` +
    `<div class="kv"><span class="muted">Entry (t+2/3 Open)</span><span>${{tr.entry_ts.slice(5)}} @ <b>${{tr.entry_price.toFixed(2)}}</b></span></div>` +
    `<div class="kv"><span class="muted">SL (Fail Extreme)</span><span class="neg">${{tr.sl_price.toFixed(2)}}</span></div>` +
    `<div class="kv"><span class="muted">Target</span><span class="pos">${{tr.target_price.toFixed(2)}}</span></div>` +
    `<div class="kv"><span class="muted">Exit (${{tr.exit_reason}})</span><span>${{tr.exit_hhmm}} @ ${{tr.exit_price.toFixed(2)}}</span></div>` +
    `<div class="kv"><span class="muted">Result</span><span class="${{tr.r_multiple>=0?'pos':'neg'}}"><b>${{tr.r_multiple>=0?'+':''}}${{tr.r_multiple.toFixed(2)}}R</b> (${{tr.pnl>=0?'+':''}}₹${{tr.pnl.toFixed(0)}})</span></div>` +
    `<div class="kv"><span class="muted">AMB (SL-first)</span><span class="${{tr.amb?'warn':'muted'}}">${{tr.amb ? 'YES (Conflict)' : 'No'}}</span></div>` +
    `<div class="kv"><span class="muted">BEM %</span><span>${{tr.bem_pct.toFixed(3)}}%</span></div>` +
    `<div class="kv"><span class="muted">BO / Fail Wick%</span><span>${{tr.bo_wick_pct.toFixed(1)}}% / ${{tr.fail_wick_pct.toFixed(1)}}%</span></div>` +
    `<div class="kv"><span class="muted">Regime</span><span>${{tr.trend}}</span></div>`;
}}

function renderUserLinesList() {{
  document.getElementById("userLinesCount").textContent = userLines.length;
  document.getElementById("userLinesList").innerHTML = userLines.map((p, idx) =>
    `<div class="line-item"><span style="color:#f5c542;">Y = ${{Number(p).toFixed(2)}}</span><span class="line-del" data-i="${{idx}}">&times;</span></div>`
  ).join("");
  document.querySelectorAll(".line-del").forEach(el => {{
    el.onclick = () => {{
      userLines.splice(parseInt(el.dataset.i, 10), 1);
      localStorage.setItem(LINES_KEY, JSON.stringify(userLines));
      renderUserLinesList(); draw();
    }};
  }});
}}

function focusTrade() {{
  const tr = D.t[tradeIdx];
  const arr = bars();
  if (!tr || !arr.length) return;
  const focusOnly = document.getElementById("focusTradeChk").checked;
  const bi = findBarIdx(tr.bo_ts, arr);
  const ei = findBarIdx(tr.exit_ts || tr.entry_ts, arr);
  if (tf === "5m") {{
    if (focusOnly) {{
      viewCount = Math.max(18, Math.min(arr.length, ei - bi + 8));
      startIdx = Math.max(0, Math.min(arr.length - viewCount, bi - 3));
    }} else {{
      const span = Math.max(48, ei - bi + 36);
      viewCount = Math.min(arr.length, Math.max(60, span));
      startIdx = Math.max(0, Math.min(arr.length - viewCount, bi - 18));
    }}
    replayIdx = Math.max(ei, Math.min(arr.length - 1, ei + (focusOnly ? 0 : 12)));
  }} else {{
    viewCount = Math.min(arr.length, 90);
    startIdx = Math.max(0, Math.min(arr.length - viewCount, bi - 65));
    replayIdx = Math.min(arr.length - 1, bi + 5);
  }}
  syncSliderBounds();
  updateSidebarPanels();
  loadManualReview();
  draw();
}}

function getBounds(slice) {{
  let minP = Infinity, maxP = -Infinity;
  for (const b of slice) {{ if (b[3] < minP) minP = b[3]; if (b[2] > maxP) maxP = b[2]; }}
  const tr = D.t[tradeIdx];
  if (tr && tf === "5m" && slice.length) {{
    if (tr.entry_ts >= slice[0][0] && tr.bo_ts <= slice[slice.length - 1][0]) {{
      minP = Math.min(minP, tr.vrz_low, tr.sl_price, tr.target_price);
      maxP = Math.max(maxP, tr.vrz_high, tr.sl_price, tr.target_price);
    }}
  }}
  const pad = (maxP - minP) * 0.08 || 1;
  return [minP - pad, maxP + pad];
}}

function draw() {{
  const rect = cv.parentElement.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  const W = rect.width, H = rect.height;
  if (W !== lastCW || H !== lastCH || dpr !== lastDPR) {{
    cv.width = Math.max(1, Math.round(W * dpr));
    cv.height = Math.max(1, Math.round(H * dpr));
    lastCW = W; lastCH = H; lastDPR = dpr;
  }}
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const padL = PAD.left, padR = PAD.right, padT = PAD.top, padB = PAD.bottom;
  const pW = Math.max(10, W - padL - padR), pH = Math.max(10, H - padT - padB);

  ctx.fillStyle = "#131722"; ctx.fillRect(0, 0, W, H);
  const full = bars();
  if (!full.length) return;
  const hideFut = document.getElementById("hideFutureChk").checked;
  const limitLen = hideFut ? Math.min(full.length, replayIdx + 1) : full.length;
  const arr = full.slice(0, limitLen);
  if (!arr.length) return;

  viewCount = Math.max(10, Math.min(Math.max(15, arr.length + 10), viewCount));
  startIdx = Math.max(-5, Math.min(Math.max(0, arr.length - 5), startIdx));
  const visFirst = Math.max(0, Math.floor(startIdx));
  const visLast = Math.min(arr.length - 1, Math.ceil(startIdx + viewCount));
  const visSlice = arr.slice(visFirst, visLast + 1);

  let minP, maxP;
  [lastAutoMin, lastAutoMax] = getBounds(visSlice.length ? visSlice : arr.slice(-1));
  if (autoY) {{ minP = lastAutoMin; maxP = lastAutoMax; manualYMin = minP; manualYMax = maxP; }}
  else {{ minP = manualYMin; maxP = manualYMax; }}

  const yOf = (p) => padT + (maxP - p) / Math.max(1e-6, maxP - minP) * pH;
  const stepX = pW / Math.max(1, viewCount);
  const xOfGlobal = (gi) => padL + (gi - startIdx + 0.5) * stepX;

  // Clip plot area
  ctx.save();
  ctx.beginPath(); ctx.rect(padL, padT, pW, pH); ctx.clip();

  // Horizontal grid
  ctx.strokeStyle = "#1e222d"; ctx.lineWidth = 1;
  for (let i = 0; i <= 7; i++) {{
    const p = minP + (maxP - minP) * (i / 7), y = yOf(p);
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(W - padR, y); ctx.stroke();
  }}

  // Day dividers
  let lastDay = "";
  for (let gi = visFirst; gi <= visLast; gi++) {{
    const d = arr[gi][0].slice(0, 10), x = xOfGlobal(gi);
    if (d !== lastDay) {{ lastDay = d; ctx.strokeStyle = "#262b38"; ctx.beginPath(); ctx.moveTo(x, padT); ctx.lineTo(x, H - padB); ctx.stroke(); }}
  }}

  // VRZ band + optional 3-High/3-Low Pool on 5m view (lines start at exact pivot candle)
  const pivotStartX = (ts) => {{
    if (!ts || !arr.length) return padL;
    if (ts < arr[0][0]) return padL;
    const gi = findBarIdx(ts, arr);
    return Math.max(padL, xOfGlobal(gi));
  }};
  const findTradePivotTs = (kind, price, boTs) => {{
    for (let i = D.p30.length - 1; i >= 0; i--) {{
      const p = D.p30[i];
      if (p.kind === kind && Math.abs(p.price - price) < 0.02 && (!boTs || p.conf <= boTs)) return p.ts;
    }}
    return null;
  }};
  const tr = D.t[tradeIdx];
  if (tf === "5m") {{
    if (showVrzPool) {{
      const asOfTs = arr[replayIdx] ? arr[replayIdx][0] : "9999-99-99 99:99";
      const {{ highs, lows }} = latestCausalPool(asOfTs, 3, 0.003);
      ctx.setLineDash([3, 4]); ctx.lineWidth = 1.0; ctx.font = "10px sans-serif"; ctx.textAlign = "right";
      highs.forEach((p, i) => {{
        if (tr && Math.abs(p.price - tr.vrz_high) < 0.01) return;
        const y = yOf(p.price), x0 = pivotStartX(p.ts);
        if (y >= padT && y <= H - padB && x0 < W - padR) {{
          ctx.strokeStyle = "rgba(239,83,80,0.45)"; ctx.beginPath(); ctx.moveTo(x0, y); ctx.lineTo(W - padR, y); ctx.stroke();
          ctx.fillStyle = "rgba(239,83,80,0.75)"; ctx.fillText(`H${{i+1}} ${{p.price.toFixed(2)}}`, W - padR - 4, y - 3);
        }}
      }});
      lows.forEach((p, i) => {{
        if (tr && Math.abs(p.price - tr.vrz_low) < 0.01) return;
        const y = yOf(p.price), x0 = pivotStartX(p.ts);
        if (y >= padT && y <= H - padB && x0 < W - padR) {{
          ctx.strokeStyle = "rgba(38,166,154,0.45)"; ctx.beginPath(); ctx.moveTo(x0, y); ctx.lineTo(W - padR, y); ctx.stroke();
          ctx.fillStyle = "rgba(38,166,154,0.75)"; ctx.fillText(`L${{i+1}} ${{p.price.toFixed(2)}}`, W - padR - 4, y + 10);
        }}
      }});
      ctx.setLineDash([]);
    }}
    if (tr) {{
      const yHi = yOf(tr.vrz_high), yLo = yOf(tr.vrz_low);
      const xHi0 = pivotStartX(findTradePivotTs("high", tr.vrz_high, tr.bo_ts));
      const xLo0 = pivotStartX(findTradePivotTs("low", tr.vrz_low, tr.bo_ts));
      const xBand0 = Math.max(xHi0, xLo0);
      if (xBand0 < W - padR) {{
        ctx.fillStyle = "rgba(41,98,255,0.08)"; ctx.fillRect(xBand0, yHi, (W - padR) - xBand0, yLo - yHi);
      }}
      ctx.setLineDash([5, 4]); ctx.lineWidth = 1.3;
      if (xHi0 < W - padR) {{
        ctx.strokeStyle = "#ef5350"; ctx.beginPath(); ctx.moveTo(xHi0, yHi); ctx.lineTo(W - padR, yHi); ctx.stroke();
      }}
      if (xLo0 < W - padR) {{
        ctx.strokeStyle = "#26a69a"; ctx.beginPath(); ctx.moveTo(xLo0, yLo); ctx.lineTo(W - padR, yLo); ctx.stroke();
      }}
      ctx.setLineDash([]);
      ctx.font = "10px sans-serif"; ctx.textAlign = "left";
      ctx.fillStyle = "#ef5350"; ctx.fillText(`VRZ H ${{tr.vrz_high.toFixed(2)}}`, Math.min(W - padR - 90, xHi0 + 4), yHi - 3);
      ctx.fillStyle = "#26a69a"; ctx.fillText(`VRZ L ${{tr.vrz_low.toFixed(2)}}`, Math.min(W - padR - 90, xLo0 + 4), yLo + 11);
    }}
  }}

  // Yellow user horizontal lines
  if (document.getElementById("showUserLinesChk").checked) {{
    ctx.strokeStyle = "#f5c542"; ctx.lineWidth = 1.4; ctx.setLineDash([4, 3]);
    ctx.font = "bold 10px sans-serif"; ctx.fillStyle = "#f5c542"; ctx.textAlign = "left";
    for (const p of userLines) {{
      const y = yOf(p);
      if (y < padT || y > H - padB) continue;
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(W - padR, y); ctx.stroke();
      ctx.fillText(Number(p).toFixed(2), padL + 6, y - 3);
    }}
    ctx.setLineDash([]);
  }}

  // Candles (floating-point x positions for silky-smooth drag/zoom)
  const bodyW = Math.max(1.5, Math.min(14, stepX * 0.68));
  for (let gi = visFirst; gi <= visLast; gi++) {{
    const [, o, h, l, c] = arr[gi];
    const col = c >= o ? "#26a69a" : "#ef5350";
    const x = xOfGlobal(gi);
    ctx.strokeStyle = col; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(x, yOf(h)); ctx.lineTo(x, yOf(l)); ctx.stroke();
    const yt = yOf(Math.max(o, c)), yb = yOf(Math.min(o, c));
    ctx.fillStyle = col; ctx.fillRect(x - bodyW / 2, yt, bodyW, Math.max(1, yb - yt));
  }}

  // 30m VRZ pivot markers
  if (tf === "30m") {{
    ctx.font = "bold 10px sans-serif"; ctx.textAlign = "center";
    const asOf = arr[arr.length - 1][0];
    for (const p of D.p30) {{
      if (hideFut && p.conf > asOf) continue;
      const gi = findBarIdx(p.ts, arr);
      if (arr[gi]?.[0] !== p.ts || gi < visFirst || gi > visLast) continue;
      const x = xOfGlobal(gi), y = yOf(p.price);
      if (p.kind === "high") {{ ctx.fillStyle = "#ef5350"; ctx.fillText("▼ H", x, y - 6); }}
      else {{ ctx.fillStyle = "#26a69a"; ctx.fillText("▲ L", x, y + 13); }}
    }}
  }}

  // Trade markers & Entry/SL/Target lines on 5m view
  if (tr && tf === "5m") {{
    const drawTag = (ts, price, text, bg, above) => {{
      const gi = findBarIdx(ts, arr);
      if (arr[gi]?.[0] !== ts || gi < visFirst - 2 || gi > visLast + 2) return;
      const x = xOfGlobal(gi), y = yOf(price) + (above ? -16 : 16);
      ctx.font = "bold 10px sans-serif";
      const tw = ctx.measureText(text).width + 8;
      ctx.fillStyle = bg; ctx.fillRect(x - tw / 2, y - 7, tw, 14);
      ctx.fillStyle = "#fff"; ctx.textAlign = "center"; ctx.fillText(text, x, y + 3.5);
    }};
    const boGi = findBarIdx(tr.bo_ts, arr), flGi = findBarIdx(tr.fail_ts, arr);
    const enGi = findBarIdx(tr.entry_ts, arr), exGi = tr.exit_ts ? findBarIdx(tr.exit_ts, arr) : enGi;
    if (arr[boGi]?.[0] === tr.bo_ts) drawTag(tr.bo_ts, tr.direction==="SHORT" ? arr[boGi][2] : arr[boGi][3], "BO", "#5c6bc0", tr.direction==="SHORT");
    if (arr[flGi]?.[0] === tr.fail_ts) drawTag(tr.fail_ts, tr.direction==="SHORT" ? arr[flGi][2] : arr[flGi][3], "FAIL", "#ff9800", tr.direction==="SHORT");
    if (arr[enGi]?.[0] === tr.entry_ts) drawTag(tr.entry_ts, tr.entry_price, tr.direction==="LONG" ? "BUY" : "SELL", tr.direction==="LONG" ? "#26a69a" : "#ef5350", tr.direction==="SHORT");
    if (tr.exit_ts && arr[exGi]?.[0] === tr.exit_ts) drawTag(tr.exit_ts, tr.exit_price, tr.exit_reason, tr.r_multiple>=0 ? "#1b5e20" : "#b71c1c", tr.direction==="LONG");

    if (arr[enGi]?.[0] === tr.entry_ts) {{
      const x1 = Math.max(padL, xOfGlobal(enGi));
      const x2 = Math.min(W - padR, xOfGlobal(Math.max(enGi, exGi) + 2));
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
        drawLvl(tr.target_price, "#26a69a", `TGT ${{tr.target_price.toFixed(2)}}`);
      }}
    }}
  }}
  ctx.restore();

  // Axes backgrounds & labels
  ctx.fillStyle = "#787b86"; ctx.font = "11px sans-serif"; ctx.textAlign = "left";
  for (let i = 0; i <= 7; i++) {{
    const p = minP + (maxP - minP) * (i / 7), y = yOf(p);
    ctx.fillText(p.toFixed(2), W - padR + 6, y + 4);
  }}
  ctx.textAlign = "center";
  const lblEvery = Math.max(1, Math.floor(viewCount / 8));
  for (let gi = visFirst; gi <= visLast; gi++) {{
    if (gi % lblEvery === 0) ctx.fillText(arr[gi][0].slice(5, 16), xOfGlobal(gi), H - 7);
  }}

  // Crosshair (vertical + horizontal + floating price & time pills)
  if (hoverX !== null && hoverY !== null && hoverX >= padL && hoverX <= padL + pW && hoverY >= padT && hoverY <= padT + pH) {{
    const gi = Math.max(0, Math.min(arr.length - 1, Math.round((hoverX - padL) / stepX + startIdx - 0.5)));
    hoverIdx = gi;
    const cx = xOfGlobal(gi);
    ctx.strokeStyle = "rgba(209,212,220,0.35)"; ctx.setLineDash([3, 3]); ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(cx, padT); ctx.lineTo(cx, padT + pH); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(padL, hoverY); ctx.lineTo(padL + pW, hoverY); ctx.stroke();
    ctx.setLineDash([]);

    const hoverP = maxP - ((hoverY - padT) / pH) * (maxP - minP);
    ctx.fillStyle = "#2962ff"; ctx.fillRect(W - padR + 1, hoverY - 9, padR - 2, 18);
    ctx.fillStyle = "#fff"; ctx.font = "10.5px sans-serif"; ctx.textAlign = "left";
    ctx.fillText(hoverP.toFixed(2), W - padR + 5, hoverY + 4);

    const b = arr[gi];
    if (b) {{
      const tLbl = b[0].slice(5, 16);
      const tw = ctx.measureText(tLbl).width + 10;
      ctx.fillStyle = "#2962ff"; ctx.fillRect(cx - tw / 2, H - padB + 2, tw, 17);
      ctx.fillStyle = "#fff"; ctx.textAlign = "center"; ctx.fillText(tLbl, cx, H - padB + 14);
      hud.innerHTML = `<span class="muted">${{b[0]}}</span> &nbsp;O:<b>${{b[1].toFixed(2)}}</b> &nbsp;H:<b class="pos">${{b[2].toFixed(2)}}</b> &nbsp;L:<b class="neg">${{b[3].toFixed(2)}}</b> &nbsp;C:<b>${{b[4].toFixed(2)}}</b>`;
    }}
  }}
}}

// --- Manual Review Persistence ---
function reviewKey() {{
  const tr = D.t[tradeIdx];
  return tr ? `${{REVIEW_PREFIX}}${{D.s}}::${{tr.date}}::${{tr.entry_hhmm}}` : "";
}}
function updateWordCount() {{
  const txt = document.getElementById("manualReasonTxt").value.trim();
  const n = txt ? txt.split(/\\s+/).length : 0;
  document.getElementById("manualWordCount").textContent = `${{n}} / 50 words`;
}}
function loadManualReview() {{
  const k = reviewKey();
  if (!k) return;
  let obj = {{ decision: "Pending", reason: "" }};
  try {{ const raw = localStorage.getItem(k); if (raw) obj = JSON.parse(raw); }} catch {{}}
  document.getElementById("manualDecisionSel").value = obj.decision || "Pending";
  document.getElementById("manualReasonTxt").value = obj.reason || "";
  document.getElementById("manualSaveStatus").textContent = "";
  updateWordCount();
}}
document.getElementById("manualReasonTxt").oninput = updateWordCount;
document.getElementById("saveManualBtn").onclick = () => {{
  const k = reviewKey(); if (!k) return;
  const tr = D.t[tradeIdx];
  const obj = {{
    symbol: D.s, date: tr.date, entry: tr.entry_hhmm, direction: tr.direction,
    decision: document.getElementById("manualDecisionSel").value,
    reason: document.getElementById("manualReasonTxt").value.trim(),
    saved_at: new Date().toISOString(),
  }};
  localStorage.setItem(k, JSON.stringify(obj));
  document.getElementById("manualSaveStatus").textContent = "Saved!";
}};
document.getElementById("exportManualCsvBtn").onclick = () => {{
  const lines = ["symbol,date,entry,direction,decision,reason,saved_at"];
  for (let i = 0; i < localStorage.length; i++) {{
    const k = localStorage.key(i);
    if (!k || !k.startsWith(REVIEW_PREFIX)) continue;
    try {{
      const o = JSON.parse(localStorage.getItem(k));
      lines.push([o.symbol, o.date, o.entry, o.direction, o.decision, JSON.stringify(o.reason || ""), o.saved_at].join(","));
    }} catch {{}}
  }}
  const blob = new Blob([lines.join("\\n")], {{ type: "text/csv;charset=utf-8;" }});
  const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = "bof_pure_manual_reviews.csv"; a.click();
}};

// --- Canvas interactions (Cursor-anchored zoom, Y-axis drag/zoom, smooth XY pan, click-to-replay) ---
cv.addEventListener("mousedown", (e) => {{
  const rect = cv.getBoundingClientRect();
  const cx = e.clientX - rect.left;
  const plotW = Math.max(10, rect.width - PAD.left - PAD.right);
  dragMoved = false; dragX = e.clientX; dragY = e.clientY;
  if (autoY) {{ manualYMin = lastAutoMin; manualYMax = lastAutoMax; }}
  dragYMin = manualYMin; dragYMax = manualYMax;
  if (cx > PAD.left + plotW) {{ isYDragging = true; autoY = false; document.getElementById("autoYBtn").classList.remove("active"); }}
  else {{ isDragging = true; dragStartIdx = startIdx; }}
}});
window.addEventListener("mousemove", (e) => {{
  const rect = cv.getBoundingClientRect();
  hoverX = e.clientX - rect.left;
  hoverY = e.clientY - rect.top;
  const plotW = Math.max(10, rect.width - PAD.left - PAD.right);
  const plotH = Math.max(10, rect.height - PAD.top - PAD.bottom);
  cv.style.cursor = drawMode ? "cell" : (hoverX > PAD.left + plotW ? "ns-resize" : (isDragging ? "grabbing" : "crosshair"));

  if (isYDragging) {{
    const dy = e.clientY - dragY;
    if (Math.abs(dy) > 2) dragMoved = true;
    const mid = (dragYMin + dragYMax) / 2;
    const half = Math.max(1e-4, (dragYMax - dragYMin) / 2);
    const scale = Math.exp(dy * 0.011);
    manualYMin = mid - half * scale;
    manualYMax = mid + half * scale;
    scheduleDraw(); return;
  }}
  if (isDragging && !drawMode) {{
    const dx = e.clientX - dragX, dy = e.clientY - dragY;
    if (Math.abs(dx) > 3 || Math.abs(dy) > 3) dragMoved = true;
    const barStep = plotW / Math.max(1, viewCount);
    const arrLen = bars().length;
    startIdx = Math.max(-5, Math.min(Math.max(0, arrLen - 5), dragStartIdx - dx / barStep));
    if (!autoY) {{
      const pricePerPx = (dragYMax - dragYMin) / plotH;
      manualYMin = dragYMin + dy * pricePerPx;
      manualYMax = dragYMax + dy * pricePerPx;
    }}
  }}
  scheduleDraw();
}});
document.getElementById("poolVrzBtn").onclick = (e) => {{
  showVrzPool = !showVrzPool;
  e.target.classList.toggle("active", showVrzPool);
  e.target.textContent = showVrzPool ? "VRZ Pool (3)" : "Trade VRZ Only";
  scheduleDraw();
}};
window.addEventListener("mouseup", (e) => {{
  if (isDragging && !dragMoved) {{
    const rect = cv.getBoundingClientRect();
    const cx = e.clientX - rect.left, cy = e.clientY - rect.top;
    const plotW = Math.max(10, rect.width - PAD.left - PAD.right);
    const plotH = Math.max(10, rect.height - PAD.top - PAD.bottom);
    if (cx >= PAD.left && cx <= PAD.left + plotW && cy >= PAD.top && cy <= PAD.top + plotH) {{
      const full = bars();
      const hideFut = document.getElementById("hideFutureChk").checked;
      const arr = full.slice(0, hideFut ? Math.min(full.length, replayIdx + 1) : full.length);
      const barStep = plotW / Math.max(1, viewCount);
      const clickedGi = Math.max(0, Math.min(arr.length - 1, Math.round((cx - PAD.left) / barStep + startIdx - 0.5)));
      if (drawMode) {{
        const effMin = autoY ? lastAutoMin : manualYMin, effMax = autoY ? lastAutoMax : manualYMax;
        let price = effMax - ((cy - PAD.top) / plotH) * (effMax - effMin);
        if (document.getElementById("snapUserLineChk").checked && arr[clickedGi]) {{
          const [, o, h, l, c] = arr[clickedGi];
          price = [o, h, l, c].reduce((best, v) => Math.abs(v - price) < Math.abs(best - price) ? v : best, c);
        }}
        userLines.push(Number(price.toFixed(2)));
        localStorage.setItem(LINES_KEY, JSON.stringify(userLines));
        renderUserLinesList(); scheduleDraw();
      }} else if (document.getElementById("clickAuditChk").checked) {{
        replayIdx = clickedGi;
        syncSliderBounds(); updateSidebarPanels(); scheduleDraw();
      }}
    }}
  }}
  isDragging = false; isYDragging = false;
}});
cv.addEventListener("dblclick", (e) => {{
  const rect = cv.getBoundingClientRect();
  if ((e.clientX - rect.left) > rect.width - PAD.right) {{
    autoY = true; document.getElementById("autoYBtn").classList.add("active"); scheduleDraw();
  }}
}});
cv.addEventListener("mouseleave", () => {{ hoverX = null; hoverY = null; scheduleDraw(); }});
cv.addEventListener("wheel", (e) => {{
  e.preventDefault();
  const rect = cv.getBoundingClientRect();
  const cx = e.clientX - rect.left, cy = e.clientY - rect.top;
  const plotW = Math.max(10, rect.width - PAD.left - PAD.right);
  const plotH = Math.max(10, rect.height - PAD.top - PAD.bottom);
  const normDelta = Math.max(-120, Math.min(120, e.deltaY));

  // Vertical Y-axis zoom over price scale or with Shift/Alt
  if (cx > PAD.left + plotW || e.shiftKey || e.altKey) {{
    if (autoY) {{ manualYMin = lastAutoMin; manualYMax = lastAutoMax; autoY = false; document.getElementById("autoYBtn").classList.remove("active"); }}
    const yRatio = Math.max(0, Math.min(1, (cy - PAD.top) / plotH));
    const anchorP = manualYMax - yRatio * (manualYMax - manualYMin);
    const factor = Math.exp(normDelta * 0.0012);
    const newSpan = Math.max(1e-4, (manualYMax - manualYMin) * factor);
    manualYMax = anchorP + yRatio * newSpan;
    manualYMin = manualYMax - newSpan;
    scheduleDraw(); return;
  }}

  // Cursor-anchored horizontal X zoom (slightly boosted sensitivity: 0.0014)
  const mouseRatio = Math.max(0, Math.min(1, (cx - PAD.left) / plotW));
  const anchorBar = startIdx + mouseRatio * viewCount;
  const factor = Math.exp(normDelta * 0.0014);
  const maxView = Math.max(20, bars().length + 10);
  viewCount = Math.max(10, Math.min(maxView, viewCount * factor));
  startIdx = anchorBar - mouseRatio * viewCount;
  scheduleDraw();
}}, {{ passive: false }});

// --- Controls wiring ---
function stepReplay(delta) {{
  const arr = bars();
  replayIdx = Math.max(0, Math.min(arr.length - 1, replayIdx + delta));
  if (replayIdx >= startIdx + viewCount) startIdx = replayIdx - viewCount + 2;
  if (replayIdx < startIdx) startIdx = replayIdx;
  syncSliderBounds(); updateSidebarPanels(); draw();
}}
slider.oninput = () => {{ replayIdx = parseInt(slider.value, 10) || 0; syncSliderBounds(); updateSidebarPanels(); draw(); }};
document.getElementById("prevBarBtn").onclick = () => stepReplay(-stepSize);
document.getElementById("nextBarBtn").onclick = () => stepReplay(stepSize);
document.getElementById("playBtn").onclick = (e) => {{
  if (playTimer) {{ clearInterval(playTimer); playTimer = null; e.target.textContent = "Play"; }}
  else {{
    e.target.textContent = "Pause";
    playTimer = setInterval(() => {{
      if (replayIdx >= bars().length - 1) {{ clearInterval(playTimer); playTimer = null; e.target.textContent = "Play"; return; }}
      stepReplay(stepSize);
    }}, 350);
  }}
}};
document.querySelectorAll(".step-btn").forEach(btn => {{
  btn.onclick = () => {{
    document.querySelectorAll(".step-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    stepSize = parseInt(btn.dataset.step, 10) || 1;
  }};
}});
function jumpDay(dir) {{
  const arr = bars();
  const curDay = arr[replayIdx]?.[0].slice(0, 10);
  if (!curDay) return;
  let i = replayIdx;
  while (i >= 0 && i < arr.length && arr[i][0].slice(0, 10) === curDay) i += dir;
  if (i >= 0 && i < arr.length) {{
    replayIdx = i;
    startIdx = Math.max(0, i - 5);
    syncSliderBounds(); updateSidebarPanels(); draw();
  }}
}}
document.getElementById("prevDayBtn").onclick = () => jumpDay(-1);
document.getElementById("nextDayBtn").onclick = () => jumpDay(1);
document.getElementById("prevTradeBtn").onclick = () => {{ if (tradeIdx > 0) {{ tradeIdx--; sel.value = tradeIdx; focusTrade(); }} }};
document.getElementById("nextTradeBtn").onclick = () => {{ if (tradeIdx < D.t.length - 1) {{ tradeIdx++; sel.value = tradeIdx; focusTrade(); }} }};
document.getElementById("hideFutureChk").onchange = draw;
document.getElementById("focusTradeChk").onchange = focusTrade;
document.getElementById("showUserLinesChk").onchange = draw;
document.getElementById("clearUserLinesBtn").onclick = () => {{ userLines = []; localStorage.setItem(LINES_KEY, "[]"); renderUserLinesList(); draw(); }};
document.getElementById("drawYLineBtn").onclick = (e) => {{ drawMode = !drawMode; e.target.classList.toggle("active", drawMode); cv.style.cursor = drawMode ? "cell" : "crosshair"; }};
document.getElementById("fitBtn").onclick = focusTrade;
document.getElementById("autoYBtn").onclick = (e) => {{ autoY = !autoY; e.target.classList.toggle("active", autoY); draw(); }};
document.getElementById("latestBtn").onclick = () => {{ const arr = bars(); replayIdx = arr.length - 1; startIdx = Math.max(0, arr.length - viewCount); syncSliderBounds(); updateSidebarPanels(); draw(); }};
document.getElementById("btn5m").onclick = () => {{ tf = "5m"; btn5m.classList.add("active"); btn30m.classList.remove("active"); focusTrade(); }};
document.getElementById("btn30m").onclick = () => {{ tf = "30m"; btn30m.classList.add("active"); btn5m.classList.remove("active"); focusTrade(); }};
sel.onchange = () => {{ tradeIdx = parseInt(sel.value, 10) || 0; focusTrade(); }};
window.addEventListener("keydown", (e) => {{
  if (e.target.tagName === "TEXTAREA" || e.target.tagName === "INPUT" || e.target.tagName === "SELECT") return;
  if (e.key === "ArrowLeft") stepReplay(-stepSize);
  if (e.key === "ArrowRight") stepReplay(stepSize);
}});
window.onresize = draw;

renderUserLinesList();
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
    variant_label: str,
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

    bars_5m = [
        [c.timestamp.strftime("%Y-%m-%d %H:%M"), round(c.open, 2), round(c.high, 2), round(c.low, 2), round(c.close, 2)]
        for c in candles
        if c.timestamp.strftime("%Y-%m-%d") >= warmup_start
    ]
    bars_30m = [
        [b.timestamp.strftime("%Y-%m-%d %H:%M"), round(b.open, 2), round(b.high, 2), round(b.low, 2), round(b.close, 2)]
        for b in det.bars_30m
    ]
    pivots_30m = [
        {
            "ts": p.pivot_open_time.strftime("%Y-%m-%d %H:%M"),
            "conf": p.confirmed_at.strftime("%Y-%m-%d %H:%M"),
            "kind": p.kind,
            "price": round(p.price, 2),
        }
        for p in det.pivots
    ]

    html_doc = _render_symbol_html(sym, bars_5m, bars_30m, pivots_30m, trades, variant_label)
    (Path(out_dir) / f"{sym}.html").write_text(html_doc, encoding="utf-8")
    return sym, len(trades)


def main() -> None:
    p = argparse.ArgumentParser(description="Generate TradingView-style BOF_Pure per-symbol HTML charts.")
    p.add_argument("--csv", required=True, help="Input BOF_Pure trade ledger CSV")
    p.add_argument("--data-root", default="Data")
    p.add_argument("--warmup-start", default="2025-12-01")
    p.add_argument("--end", default="2026-03-31")
    p.add_argument("--out-dir", default="output/BOF_Pure/charts")
    p.add_argument("--variant-label", default="SSRN-5851462 Pure")
    p.add_argument("--workers", type=int, default=6)
    args = p.parse_args()

    grouped = _load_trades_by_symbol(Path(args.csv))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"Generating charts for {len(grouped)} symbols -> {out_dir} (workers={args.workers})", flush=True)

    done = 0
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futs = [
            pool.submit(_build_one_symbol, sym, trs, args.data_root, args.warmup_start, args.end, str(out_dir), args.variant_label)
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
