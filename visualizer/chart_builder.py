"""Generates a self-contained TradingView-style HTML chart from Core HTF S&R outputs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Sequence

from htf_sr.models import Candle, HTFLevel, HTFSRConfig, SRState
from htf_sr.resampler import CausalHTFResampler, HTFBar
from ttf_reversal.models import ReversalSignal, TTFState


def _serialize_5m_candles(candles: Sequence[Candle]) -> list[dict]:
    return [
        {
            "t": int(c.timestamp.timestamp()),
            "ts": c.timestamp.strftime("%Y-%m-%d %H:%M"),
            "o": c.open,
            "h": c.high,
            "l": c.low,
            "c": c.close,
            "v": c.volume,
        }
        for c in candles
    ]


def _serialize_htf_bars(bars: Sequence[HTFBar]) -> list[dict]:
    return [
        {
            "t": int(b.timestamp.timestamp()),
            "ts": b.timestamp.strftime("%Y-%m-%d %H:%M"),
            "ct": int(b.close_time.timestamp()),
            "cts": b.close_time.strftime("%Y-%m-%d %H:%M"),
            "o": b.open,
            "h": b.high,
            "l": b.low,
            "c": b.close,
            "v": b.volume,
        }
        for b in bars
    ]


def _level_key(lv: HTFLevel) -> tuple:
    return (
        lv.kind,
        lv.price,
        lv.pivot_time_30m,
        lv.pivot_time_2h,
        lv.confirmed_at,
        lv.window_days_used,
        lv.fractal_depth,
    )


def _serialize_level(lv: HTFLevel) -> dict:
    return {
        "kind": lv.kind,
        "price": lv.price,
        "t30": int(lv.pivot_time_30m.timestamp()),
        "ts30": lv.pivot_time_30m.strftime("%Y-%m-%d %H:%M"),
        "t2h": int(lv.pivot_time_2h.timestamp()),
        "ts2h": lv.pivot_time_2h.strftime("%Y-%m-%d %H:%M"),
        "tconf": int(lv.confirmed_at.timestamp()),
        "tsconf": lv.confirmed_at.strftime("%Y-%m-%d %H:%M"),
        "win": lv.window_days_used,
        "depth": lv.fractal_depth,
    }


def _compress_states(states: Sequence[SRState]) -> tuple[list[dict], list[int]]:
    """Deduplicate identical consecutive/recurring S&R snapshots for compact HTML."""
    unique_states: list[dict] = []
    state_indices: list[int] = []
    key_to_idx: dict[tuple, int] = {}

    for st in states:
        sig = (
            tuple(_level_key(lv) for lv in st.highest_levels),
            tuple(_level_key(lv) for lv in st.lowest_levels),
            st.window_days_highest,
            st.window_days_lowest,
            st.market_regime.value,
            st.regime_swing.value,
            st.regime_ema_adx.value,
        )
        idx = key_to_idx.get(sig)
        if idx is None:
            idx = len(unique_states)
            key_to_idx[sig] = idx
            unique_states.append(
                {
                    "hi": [_serialize_level(lv) for lv in st.highest_levels],
                    "lo": [_serialize_level(lv) for lv in st.lowest_levels],
                    "win_hi": st.window_days_highest,
                    "win_lo": st.window_days_lowest,
                    "reg": st.market_regime.value,
                    "regSw": st.regime_swing.value,
                    "regAdx": st.regime_ema_adx.value,
                }
            )
        state_indices.append(idx)

    return unique_states, state_indices


def _serialize_ttf_signal(sig: ReversalSignal) -> dict:
    return {
        "scenario": sig.scenario.value,
        "kind": sig.level.kind,
        "levelPrice": sig.level.price,
        "depth": sig.level.fractal_depth,
        "tTouch": int(sig.touch_time.timestamp()),
        "tsTouch": sig.touch_time.strftime("%Y-%m-%d %H:%M"),
        "tRev": int(sig.reversal_time.timestamp()),
        "tsRev": sig.reversal_time.strftime("%Y-%m-%d %H:%M"),
        "revHigh": sig.reversed_candle_high,
        "revLow": sig.reversed_candle_low,
        "revClose": sig.reversed_candle_close,
        "boHigh": sig.breakout_candle_high,
        "boLow": sig.breakout_candle_low,
        "boClose": sig.breakout_candle_close,
        "bemPct": round(sig.bem_pct * 100.0, 4),
        "atr5m": round(sig.atr_5m, 4) if sig.atr_5m is not None else None,
        "regime": sig.market_regime,
        "tgtPrice": sig.target_price,
        "tTgt": int(sig.target_pivot_time.timestamp()) if sig.target_pivot_time else None,
        "tsTgt": sig.target_pivot_time.strftime("%Y-%m-%d %H:%M") if sig.target_pivot_time else None,
    }


def build_verification_html(
    symbol: str,
    candles_5m: Sequence[Candle],
    states: Sequence[SRState],
    config: HTFSRConfig,
    output_path: str | Path,
    ttf_states: Sequence[TTFState] | None = None,
    candles_1m: Sequence[Candle] | None = None,
    swing_points: Sequence[dict] | None = None,
    trend_note: str | None = None,
    trade_overlay: dict | None = None,
) -> Path:
    """Build a self-contained TradingView-style HTML chart for visual S&R auditing.

    This module is strictly decoupled from S&R calculation: it consumes the
    5m candle stream and the already-computed `SRState` sequence produced by
    `HTFSREngine`.
    """
    if len(candles_5m) != len(states):
        raise ValueError(
            f"Length mismatch: got {len(candles_5m)} candles and {len(states)} states."
        )
    if not candles_5m:
        raise ValueError("Cannot build verification chart from empty candles.")

    # Build 30m and 2h bars purely for multi-timeframe visual inspection using the
    # same session anchor config (including any final forming HTF bar at the end).
    htf_resampler = CausalHTFResampler(
        session_start_hour=config.session_start_hour,
        session_start_minute=config.session_start_minute,
        include_partial_eod_bar=config.include_partial_eod_bar,
        exclude_evening_sessions=config.exclude_evening_sessions,
        max_session_open_delay_minutes=config.max_session_open_delay_minutes,
    )
    for c in candles_5m:
        htf_resampler.update(c)

    bars_30m = list(htf_resampler.bars_30m)
    if htf_resampler.current_30m is not None:
        bars_30m.append(htf_resampler.current_30m)
    bars_2h = list(htf_resampler.bars_2h)
    if htf_resampler.current_2h is not None:
        bars_2h.append(htf_resampler.current_2h)

    unique_states, state_map = _compress_states(states)

    ttf_signals_serialized: list[dict] = []
    if ttf_states is not None:
        if len(ttf_states) != len(candles_5m):
            raise ValueError(
                f"Length mismatch: got {len(candles_5m)} candles and {len(ttf_states)} ttf_states."
            )
        seen_sigs: set[tuple] = set()
        for st in ttf_states:
            for sig in st.new_signals:
                sig_key = (sig.reversal_time, sig.level.kind, sig.level.price)
                if sig_key in seen_sigs:
                    continue
                seen_sigs.add(sig_key)
                ttf_signals_serialized.append(_serialize_ttf_signal(sig))

    payload = {
        "symbol": symbol,
        "config": {
            "target_count": config.target_count,
            "window_step_days": config.window_step_days,
            "proximity_pct": config.proximity_pct,
            "uncrossed_mode": config.uncrossed_mode.value,
        },
        "c1m": _serialize_5m_candles(candles_1m) if candles_1m else [],
        "c5m": _serialize_5m_candles(candles_5m),
        "c30m": _serialize_htf_bars(bars_30m),
        "c2h": _serialize_htf_bars(bars_2h),
        "states": unique_states,
        "stateMap": state_map,
        "ttfSignals": ttf_signals_serialized,
        "swingPoints": list(swing_points) if swing_points else [],
        "trendNote": trend_note or "",
        "tradeOverlay": trade_overlay or None,
    }

    html = _HTML_TEMPLATE.replace("__CHART_DATA_JSON__", json.dumps(payload, separators=(",", ":")))
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return out


_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>HTF S&amp;R Visual Verifier</title>
<style>
  :root {
    --bg: #131722;
    --panel: #1e222d;
    --border: #2a2e39;
    --text: #d1d4dc;
    --muted: #787b86;
    --up: #26a69a;
    --down: #ef5350;
    --hi: #f23645;
    --lo: #089981;
    --accent: #2962ff;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Trebuchet MS", Roboto, Ubuntu, sans-serif;
    height: 100vh;
    display: flex;
    flex-direction: column;
    overflow: hidden;
    user-select: none;
  }
  .topbar {
    height: 44px;
    background: var(--panel);
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    gap: 12px;
    padding: 0 14px;
    font-size: 13px;
  }
  .symbol-badge {
    font-weight: 700;
    font-size: 15px;
    color: #ffffff;
    letter-spacing: 0.3px;
  }
  .tf-group {
    display: flex;
    gap: 4px;
    background: #131722;
    padding: 3px;
    border-radius: 6px;
    border: 1px solid var(--border);
  }
  .btn {
    background: transparent;
    color: var(--text);
    border: 1px solid transparent;
    padding: 4px 10px;
    border-radius: 4px;
    cursor: pointer;
    font-size: 12px;
    font-weight: 600;
  }
  .btn:hover { background: #2a2e39; }
  .btn.active { background: var(--accent); color: #fff; }
  .btn-outline {
    border: 1px solid var(--border);
    background: #131722;
  }
  .meta-pill {
    font-size: 11px;
    color: var(--muted);
    background: #131722;
    border: 1px solid var(--border);
    padding: 3px 8px;
    border-radius: 4px;
  }
  .spacer { flex: 1; }
  .main {
    flex: 1;
    display: flex;
    min-height: 0;
  }
  .chart-wrap {
    flex: 1;
    position: relative;
    min-width: 0;
  }
  canvas {
    display: block;
    width: 100%;
    height: 100%;
    cursor: crosshair;
  }
  .ohlc-hud {
    position: absolute;
    top: 10px;
    left: 14px;
    pointer-events: none;
    background: rgba(19, 23, 34, 0.82);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 6px 10px;
    font-size: 12px;
    line-height: 1.5;
    font-variant-numeric: tabular-nums;
  }
  .sidebar {
    width: 320px;
    background: var(--panel);
    border-left: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    overflow-y: auto;
    padding: 12px;
    gap: 14px;
    font-size: 12px;
  }
  .card {
    background: #131722;
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 10px;
  }
  .card-title {
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.6px;
    color: var(--muted);
    margin-bottom: 8px;
    display: flex;
    justify-content: space-between;
    align-items: center;
  }
  .level-row {
    display: flex;
    flex-direction: column;
    gap: 2px;
    padding: 7px 8px;
    border-radius: 4px;
    margin-bottom: 6px;
    background: rgba(255, 255, 255, 0.02);
    border-left: 3px solid transparent;
    font-variant-numeric: tabular-nums;
  }
  .level-row.hi { border-left-color: var(--hi); }
  .level-row.lo { border-left-color: var(--lo); }
  .level-price {
    font-weight: 700;
    font-size: 13px;
    display: flex;
    justify-content: space-between;
  }
  .level-sub {
    color: var(--muted);
    font-size: 11px;
  }
  .replay-controls {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .replay-row {
    display: flex;
    gap: 6px;
    align-items: center;
  }
  .step-btn {
    padding: 3px 8px;
    font-size: 11px;
    min-width: 28px;
  }
  .step-btn.active {
    background: var(--accent);
    border-color: var(--accent);
    color: #fff;
    font-weight: 600;
  }
  input[type="range"] {
    width: 100%;
    accent-color: var(--accent);
  }
  .hint {
    font-size: 11px;
    color: var(--muted);
    line-height: 1.4;
  }
</style>
</head>
<body>
  <div class="topbar">
    <span class="symbol-badge" id="symLabel"></span>
    <div class="tf-group">
      <button class="btn" data-tf="c1m" id="tf1mBtn">1m</button>
      <button class="btn active" data-tf="c5m">5m</button>
      <button class="btn" data-tf="c30m">30m</button>
      <button class="btn" data-tf="c2h">2h</button>
    </div>
    <button class="btn btn-outline" id="fitBtn">Fit View</button>
    <button class="btn btn-outline" id="autoYBtn" title="Double-click Y-axis to reset">Auto Y</button>
    <button class="btn btn-outline" id="latestBtn">Jump to Latest</button>
    <label style="display:flex;align-items:center;gap:5px;font-size:12px;cursor:pointer;">
      <input type="checkbox" id="tfLinesChk" />
      <span>Show TF 2L/2R Lines</span>
    </label>
    <label id="swingsLbl" style="display:flex;align-items:center;gap:5px;font-size:12px;cursor:pointer;">
      <input type="checkbox" id="swingsChk" checked />
      <span>Show Swings</span>
    </label>
    <span class="meta-pill" id="trendPill" style="display:none;color:#f5c542;font-weight:700;"></span>
    <button class="btn btn-outline" id="drawYLineBtn" title="Toggle Draw Mode: click chart to add yellow horizontal lines">+ Yellow Line</button>
    <span class="meta-pill" id="cfgPill"></span>
    <div class="spacer"></div>
    <span class="meta-pill" id="asOfPill"></span>
  </div>

  <div class="main">
    <div class="chart-wrap">
      <canvas id="chart"></canvas>
      <div class="ohlc-hud" id="hud">Hover candles to inspect OHLCV</div>
      <div id="noTtfBanner" style="display:none;position:absolute;top:12px;left:50%;transform:translateX(-50%);background:rgba(239,83,80,0.92);color:#fff;padding:6px 14px;border-radius:6px;font-size:12px;font-weight:700;letter-spacing:0.3px;pointer-events:none;box-shadow:0 2px 10px rgba(0,0,0,0.4);">No valid TTF scenario at this point</div>
    </div>

    <aside class="sidebar">
      <div class="card">
        <div class="card-title">
          <span>Zero-Lookahead Replay</span>
          <span id="replayPct">100%</span>
        </div>
        <div class="replay-controls">
          <input type="range" id="replaySlider" min="0" max="0" value="0" />
          <div class="replay-row">
            <button class="btn btn-outline" id="prevBarBtn" title="Left Arrow">&larr; -1 Bar</button>
            <button class="btn btn-outline" id="nextBarBtn" title="Right Arrow">+1 Bar &rarr;</button>
            <button class="btn btn-outline" id="playBtn">Play</button>
          </div>
          <div class="replay-row" id="stepSizeRow">
            <span style="font-size:11px;color:var(--muted);">Step:</span>
            <button class="btn btn-outline step-btn active" data-step="1">1</button>
            <button class="btn btn-outline step-btn" data-step="2">2</button>
            <button class="btn btn-outline step-btn" data-step="3">3</button>
            <button class="btn btn-outline step-btn" data-step="5">5</button>
            <button class="btn btn-outline step-btn" data-step="10">10</button>
          </div>
          <label class="replay-row" style="cursor:pointer;justify-content:flex-start;">
            <input type="checkbox" id="hideFutureChk" />
            <span>Hide candles after blue line</span>
          </label>
          <label class="replay-row" style="cursor:pointer;justify-content:flex-start;">
            <input type="checkbox" id="startDayOpenChk" />
            <span>Start at 09:15 (blind replay)</span>
          </label>
          <label class="replay-row" style="cursor:pointer;justify-content:flex-start;">
            <input type="checkbox" id="hideResChartChk" />
            <span>Hide trade outcome &amp; PnL</span>
          </label>
          <label class="replay-row" style="cursor:pointer;justify-content:flex-start;">
            <input type="checkbox" id="focusTradeChk" />
            <span>Focus Trade Candle (till Trade End)</span>
          </label>
          <div class="replay-row">
            <button class="btn btn-outline" id="prevDayBtn" title="Previous trading day">&larr; -1 Day</button>
            <button class="btn btn-outline" id="nextDayBtn" title="Next trading day">+1 Day &rarr;</button>
          </div>
          <div class="replay-row" id="tradeNavRow" style="display:none;">
            <button class="btn btn-outline" id="prevTradeBtn" title="Previous TTF trade">&larr; Prev Trade</button>
            <button class="btn btn-outline" id="nextTradeBtn" title="Next TTF trade">Next Trade &rarr;</button>
          </div>
          <label class="replay-row" style="cursor:pointer;">
            <input type="checkbox" id="clickAuditChk" checked />
            <span>Click chart bar to set As-Of candle</span>
          </label>
          <div class="hint">
            Scrub or click any candle to audit the exact 3 Highest &amp; 3 Lowest lines known at that 5m close.
          </div>
        </div>
      </div>

      <div class="card" id="userLinesCard">
        <div class="card-title">
          <span style="color:#00e5ff;">H</span><span style="color:var(--muted);"> / </span><span style="color:#ffeb3b;">L Lines</span>
          <span id="userLinesCount" style="font-size:10.5px;color:var(--muted);">0</span>
        </div>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;font-size:11.5px;margin-bottom:6px;">
          <label style="display:flex;align-items:center;gap:4px;cursor:pointer;">
            <input type="checkbox" id="showUserLinesChk" checked />
            <span>Show</span>
          </label>
          <label style="display:flex;align-items:center;gap:4px;cursor:pointer;" title="Snap to hovered candle High or Low">
            <input type="checkbox" id="snapUserLineChk" checked />
            <span>Snap H/L</span>
          </label>
          <button class="btn btn-outline" id="clearUserLinesBtn" style="margin-left:auto;padding:2px 7px;font-size:10.5px;border-color:#ef5350;color:#ff8a80;">Clear All</button>
        </div>
        <div id="userLinesList" style="display:flex;flex-direction:column;gap:4px;max-height:130px;overflow-y:auto;font-size:11px;"></div>
      </div>

      <div class="card" id="tradeAuditCard" style="display:none;">
        <div class="card-title">
          <span style="color:#4ea1ff;">Trade Decision Audit</span>
          <span id="tradeAuditBadge"></span>
        </div>
        <div id="tradeAuditBody" style="font-size:11.5px;line-height:1.5;"></div>
      </div>

      <div class="card" id="manualReviewCard" style="display:none;">
        <div class="card-title">
          <span style="color:#f5c542;">Manual Analysis</span>
          <span id="manualSaveStatus" style="font-size:10.5px;color:#26a69a;"></span>
        </div>
        <div style="display:flex;flex-direction:column;gap:8px;font-size:11.5px;">
          <label style="display:flex;flex-direction:column;gap:3px;">
            <span style="color:var(--muted);font-size:11px;">Manual Analysis Decision</span>
            <select id="manualDecisionSel" style="background:#131722;color:#d1d4dc;border:1px solid #363a45;border-radius:4px;padding:5px 7px;font-size:12px;">
              <option value="">-- Select --</option>
              <option value="Take">Take</option>
              <option value="Skip">Skip</option>
            </select>
          </label>
          <label style="display:flex;flex-direction:column;gap:3px;">
            <div style="display:flex;justify-content:space-between;">
              <span style="color:var(--muted);font-size:11px;">Reason for Decision</span>
              <span id="manualWordCount" style="color:var(--muted);font-size:10.5px;">0 / 50 words</span>
            </div>
            <textarea id="manualReasonTxt" rows="3" placeholder="Enter reason (up to ~50 words)..." style="background:#131722;color:#d1d4dc;border:1px solid #363a45;border-radius:4px;padding:6px 7px;font-size:11.5px;resize:vertical;font-family:inherit;"></textarea>
          </label>
          <div style="display:flex;gap:6px;align-items:center;">
            <button type="button" class="btn btn-primary" id="saveManualBtn" style="flex:1;padding:6px 10px;">Save</button>
            <button type="button" class="btn btn-outline" id="exportManualCsvBtn" title="Export all saved manual reviews as CSV" style="padding:6px 8px;">Export CSV</button>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-title">
          <span style="color:#f23645;">Highest (Resistance)</span>
          <span id="winHiBadge"></span>
        </div>
        <div id="hiList"></div>
      </div>

      <div class="card">
        <div class="card-title">
          <span style="color:#089981;">Lowest (Support)</span>
          <span id="winLoBadge"></span>
        </div>
        <div id="loList"></div>
      </div>

      <div class="card" id="ttfCard" style="display:none;">
        <div class="card-title">
          <span style="color:#f5c542;">Reversal TTF Signals</span>
          <span id="ttfCountBadge"></span>
        </div>
        <div id="ttfList"></div>
      </div>
    </aside>
  </div>

<script>
const DATA = __CHART_DATA_JSON__;

const canvas = document.getElementById("chart");
const ctx = canvas.getContext("2d");
const hud = document.getElementById("hud");
const symLabel = document.getElementById("symLabel");
const cfgPill = document.getElementById("cfgPill");
const asOfPill = document.getElementById("asOfPill");
const replaySlider = document.getElementById("replaySlider");
const replayPct = document.getElementById("replayPct");
const hiList = document.getElementById("hiList");
const loList = document.getElementById("loList");
const winHiBadge = document.getElementById("winHiBadge");
const winLoBadge = document.getElementById("winLoBadge");
const ttfCard = document.getElementById("ttfCard");
const ttfList = document.getElementById("ttfList");
const ttfCountBadge = document.getElementById("ttfCountBadge");
const tradeAuditCard = document.getElementById("tradeAuditCard");
const tradeAuditBadge = document.getElementById("tradeAuditBadge");
const tradeAuditBody = document.getElementById("tradeAuditBody");
const manualReviewCard = document.getElementById("manualReviewCard");
const manualDecisionSel = document.getElementById("manualDecisionSel");
const manualReasonTxt = document.getElementById("manualReasonTxt");
const manualWordCount = document.getElementById("manualWordCount");
const manualSaveStatus = document.getElementById("manualSaveStatus");
const saveManualBtn = document.getElementById("saveManualBtn");
const exportManualCsvBtn = document.getElementById("exportManualCsvBtn");
const MANUAL_STORE_KEY = "bof_manual_analysis_v1";
DATA.manualNotes = DATA.manualNotes || {};

function _readManualStore() {
  try {
    return JSON.parse(localStorage.getItem(MANUAL_STORE_KEY) || "{}");
  } catch (e) {
    return {};
  }
}
function _writeManualStore(obj) {
  try {
    localStorage.setItem(MANUAL_STORE_KEY, JSON.stringify(obj));
    return true;
  } catch (e) {
    return false;
  }
}
function _updateWordCount() {
  if (!manualReasonTxt || !manualWordCount) return;
  const words = manualReasonTxt.value.trim() ? manualReasonTxt.value.trim().split(/\s+/).length : 0;
  manualWordCount.textContent = `${words} / 50 words`;
  manualWordCount.style.color = words > 50 ? "#ff9800" : "#787b86";
}
function _loadManualNote(tradeKey) {
  if (!manualReviewCard) return;
  if (manualReviewCard.dataset.loadedKey === tradeKey) return;
  manualReviewCard.dataset.loadedKey = tradeKey;
  const store = _readManualStore();
  const fullKey = `${DATA.symbol}::${tradeKey}`;
  const rec = store[fullKey] || DATA.manualNotes[tradeKey] || {};
  manualDecisionSel.value = rec.decision || "";
  manualReasonTxt.value = rec.reason || "";
  manualSaveStatus.textContent = rec.savedAt ? `Loaded (${rec.savedAt})` : "";
  _updateWordCount();
}
function _saveCurrentManualNote() {
  const tradeKey = manualReviewCard ? manualReviewCard.dataset.loadedKey : "";
  if (!tradeKey) return;
  const decision = manualDecisionSel.value || "";
  const reason = manualReasonTxt.value.trim();
  const savedAt = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const payload = { symbol: DATA.symbol, tradeKey, decision, reason, savedAt };
  DATA.manualNotes[tradeKey] = payload;
  const store = _readManualStore();
  store[`${DATA.symbol}::${tradeKey}`] = payload;
  const okLocal = _writeManualStore(store);
  manualSaveStatus.textContent = okLocal ? `Saved (${savedAt})` : "Saved (mem)";
  // Also attempt direct disk save if served by a local review server
  if (window.location.protocol.startsWith("http")) {
    fetch("/api/save_manual_note", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }).then((r) => { if (r.ok) manualSaveStatus.textContent = `Saved to file (${savedAt})`; }).catch(() => {});
  }
}
if (manualReasonTxt) {
  manualReasonTxt.addEventListener("input", () => {
    _updateWordCount();
    manualSaveStatus.textContent = "Unsaved edits";
  });
}
if (manualDecisionSel) {
  manualDecisionSel.addEventListener("change", () => {
    manualSaveStatus.textContent = "Unsaved edits";
  });
}
if (saveManualBtn) saveManualBtn.addEventListener("click", _saveCurrentManualNote);
if (exportManualCsvBtn) {
  exportManualCsvBtn.addEventListener("click", () => {
    const store = _readManualStore();
    const lines = ["Symbol,TradeKey,Manual Analysis Decision,Reason for Decision,SavedAt"];
    Object.values(store).forEach((r) => {
      const esc = (s) => `"${String(s || "").replace(/"/g, '""')}"`;
      lines.push([esc(r.symbol), esc(r.tradeKey), esc(r.decision), esc(r.reason), esc(r.savedAt)].join(","));
    });
    const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8;" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "manual_analysis_decisions.csv";
    a.click();
  });
}
const noTtfBanner = document.getElementById("noTtfBanner");
const clickAuditChk = document.getElementById("clickAuditChk");
const tfLinesChk = document.getElementById("tfLinesChk");
const swingsChk = document.getElementById("swingsChk");
const swingsLbl = document.getElementById("swingsLbl");
const trendPill = document.getElementById("trendPill");
if (swingsLbl && !(DATA.swingPoints && DATA.swingPoints.length)) swingsLbl.style.display = "none";
if (trendPill && DATA.trendNote) { trendPill.style.display = "inline-block"; trendPill.textContent = DATA.trendNote; }
if (swingsChk) swingsChk.addEventListener("change", () => draw());
const playBtn = document.getElementById("playBtn");

symLabel.textContent = DATA.symbol + " · NSE 5m";
cfgPill.textContent = `0.25% dedup · ${DATA.config.uncrossed_mode} · ${DATA.config.window_step_days}d step`;

let currentTF = "c5m";
let asOf5mIdx = DATA.c5m.length - 1;
let selectedSigRevTs = null;
const _urlParams = new URLSearchParams(window.location.search);
const _ov = DATA.tradeOverlay || {};
const _maxSrLines = Math.max(1, parseInt(_urlParams.get("max_sr") || "3", 10) || 3);
const _deepTs = _urlParams.get("ts") ? parseInt(_urlParams.get("ts"), 10) : (_ov.ts ?? null);
const _deepEntry = _urlParams.get("entry") ? parseFloat(_urlParams.get("entry")) : (_ov.entry ?? null);
const _deepSl = _urlParams.get("sl") ? parseFloat(_urlParams.get("sl")) : (_ov.sl ?? null);
const _deepTgt = _urlParams.get("tgt") ? parseFloat(_urlParams.get("tgt")) : (_ov.tgt ?? null);
const _deepInTs = _urlParams.get("in_ts") ? parseInt(_urlParams.get("in_ts"), 10) : (_ov.inTs ?? null);
const _deepOutTs = _urlParams.get("out_ts") ? parseInt(_urlParams.get("out_ts"), 10) : (_ov.outTs ?? null);
const _deepFailTs = _urlParams.get("fail_ts") ? parseInt(_urlParams.get("fail_ts"), 10) : (_ov.failTs ?? null);
const _deepConfTs = _urlParams.get("conf_ts") ? parseInt(_urlParams.get("conf_ts"), 10) : null;
const _deepOut = _urlParams.get("out") || _ov.out || null;
const _deepHideRes = _urlParams.get("hide_res") === "1" || (_urlParams.get("hide_res") === null && (localStorage.getItem("bof_hide_results") === "1"));
const _deepMeta = {
  dir: _urlParams.get("dir") || _ov.dir || null,
  prevC: _urlParams.get("prev_c"),
  boC: _urlParams.get("bo_c"),
  boH: _urlParams.get("bo_h"),
  boL: _urlParams.get("bo_l"),
  revC: _urlParams.get("rev_c"),
  bem: _urlParams.get("bem"),
  br1: _urlParams.get("br1"),
  br2: _urlParams.get("br2"),
  ra1: _urlParams.get("ra1"),
  ra2: _urlParams.get("ra2"),
  atr: _urlParams.get("atr"),
  reg: _urlParams.get("reg"),
  regSw: _urlParams.get("reg_sw"),
  regAdx: _urlParams.get("reg_adx"),
  depth: _urlParams.get("depth"),
  rPts: _urlParams.get("r_pts"),
  slPct: _urlParams.get("sl_pct"),
  rmult: _urlParams.get("rmult"),
  qty: _urlParams.get("qty"),
  gross: _urlParams.get("gross"),
  fric: _urlParams.get("fric"),
  net: _urlParams.get("net"),
  to20: _urlParams.get("to20"),
  rvol: _urlParams.get("rvol"),
  note: _urlParams.get("note"),
  exitPx: _urlParams.get("exit_px"),
};
replaySlider.max = String(DATA.c5m.length - 1);
replaySlider.value = String(asOf5mIdx);

// Viewport state in bar index space for the active timeframe
let viewStart = 0;
let viewCount = 180;
let autoY = true;
let yMinManual = 0;
let yMaxManual = 100;
let lastAutoMin = 0;
let lastAutoMax = 100;
let hoverCanvasX = null;
let hoverCanvasY = null;
let isDragging = false;
let isYDragging = false;
let dragMoved = false;
let dragStartX = 0;
let dragStartY = 0;
let dragStartViewStart = 0;
let dragStartYMin = 0;
let dragStartYMax = 0;
let playTimer = null;

const PAD = { top: 18, right: 82, bottom: 30, left: 10 };

function getActiveBars() {
  return DATA[currentTF];
}

function getAsOfState() {
  const stIdx = DATA.stateMap[asOf5mIdx];
  return DATA.states[stIdx];
}

function computeTimeframeLevels(bars, asOfTs, targetCount = 3) {
  // Compute 2L/2R staircase Highest & Lowest lines for the active timeframe up to asOfTs.
  const completed = [];
  for (let i = 0; i < bars.length; i++) {
    const endT = bars[i].ct !== undefined ? bars[i].ct : (bars[i].t + 300);
    if (endT <= asOfTs + 300) completed.push(bars[i]);
    else break;
  }
  const n = completed.length;
  if (n < 5) return { hi: [], lo: [] };

  const hi = [];
  const lo = [];
  let maxPivotSeen = -Infinity;
  let minPivotSeen = Infinity;

  for (let i = n - 3; i >= 2; i--) {
    const b = completed[i];
    if (
      b.h > completed[i - 2].h &&
      b.h > completed[i - 1].h &&
      b.h > completed[i + 1].h &&
      b.h > completed[i + 2].h
    ) {
      if (b.h > maxPivotSeen) {
        maxPivotSeen = b.h;
        if (hi.length < targetCount && (hi.length === 0 || b.h > hi[hi.length - 1].price)) {
          hi.push({ price: b.h, tPivot: b.t, ts: b.ts });
        }
      }
    }
    if (
      b.l < completed[i - 2].l &&
      b.l < completed[i - 1].l &&
      b.l < completed[i + 1].l &&
      b.l < completed[i + 2].l
    ) {
      if (b.l < minPivotSeen) {
        minPivotSeen = b.l;
        if (lo.length < targetCount && (lo.length === 0 || b.l < lo[lo.length - 1].price)) {
          lo.push({ price: b.l, tPivot: b.t, ts: b.ts });
        }
      }
    }
    if (hi.length >= targetCount && lo.length >= targetCount) break;
  }
  return { hi: hi.reverse(), lo: lo.reverse() };
}

function fitView() {
  const bars = getActiveBars();
  const targetVisible = currentTF === "c1m" ? 180 : (currentTF === "c5m" ? 220 : (currentTF === "c30m" ? 130 : 80));
  viewCount = Math.min(bars.length, targetVisible);
  viewStart = Math.max(0, bars.length - viewCount);
  autoY = true;
  draw();
}

function setAsOf(idx5m) {
  asOf5mIdx = Math.max(0, Math.min(DATA.c5m.length - 1, idx5m));
  replaySlider.value = String(asOf5mIdx);
  const pct = Math.round((asOf5mIdx / Math.max(1, DATA.c5m.length - 1)) * 100);
  replayPct.textContent = `${pct}%`;
  const bars = getActiveBars();
  if (bars.length) {
    const asOfTs = DATA.c5m[asOf5mIdx].t;
    let bIdx = 0;
    for (let i = 0; i < bars.length; i++) {
      if (bars[i].t <= asOfTs) bIdx = i;
      else break;
    }
    if (bIdx >= viewStart + viewCount - 3) {
      viewStart = Math.max(0, Math.min(bars.length - 1, bIdx - Math.floor(viewCount * 0.72)));
    } else if (bIdx < viewStart + 2) {
      viewStart = Math.max(0, bIdx - Math.floor(viewCount * 0.25));
    }
  }
  updateSidebar();
  draw();
}

function jumpToSignal(revTs) {
  selectedSigRevTs = revTs;
  // Move Replay As-Of slider to the signal's reversal candle so T-1 HTF lines match that day
  let lo = 0, hi = DATA.c5m.length - 1, best = 0;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (DATA.c5m[mid].t <= revTs) {
      best = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  setAsOf(best);
  const bars = getActiveBars();
  let bIdx = 0;
  for (let i = 0; i < bars.length; i++) {
    if (bars[i].t <= revTs) bIdx = i;
    else break;
  }
  viewStart = Math.max(0, bIdx - Math.floor(viewCount * 0.65));
  autoY = true;
  draw();
}

function formatNum(v) {
  return Number(v).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function updateSidebar() {
  const bar5 = DATA.c5m[asOf5mIdx];
  const st = getAsOfState();
  const hiTop = st.hi.slice(0, _maxSrLines);
  const loTop = st.lo.slice(0, _maxSrLines);
  const regBadge = st.reg ? ` · Regime: ${st.reg}` : "";
  asOfPill.textContent = `As-Of 5m: ${bar5.ts} IST${regBadge}`;
  winHiBadge.textContent = `Win: ${st.win_hi}d`;
  winLoBadge.textContent = `Win: ${st.win_lo}d`;

  hiList.innerHTML = hiTop.length
    ? hiTop.map((lv, i) => `
        <div class="level-row hi">
          <div class="level-price"><span>H${i + 1} (${lv.depth || 2}L/${lv.depth || 2}R)</span><span>${formatNum(lv.price)}</span></div>
          <div class="level-sub">30m: ${lv.ts30} · 2h: ${lv.ts2h}</div>
          <div class="level-sub">Confirmed: ${lv.tsconf} (${lv.win}d)</div>
        </div>`).join("")
    : `<div class="hint">No confirmed Highest levels yet at this timestamp.</div>`;

  loList.innerHTML = loTop.length
    ? loTop.map((lv, i) => `
        <div class="level-row lo">
          <div class="level-price"><span>L${i + 1} (${lv.depth || 2}L/${lv.depth || 2}R)</span><span>${formatNum(lv.price)}</span></div>
          <div class="level-sub">30m: ${lv.ts30} · 2h: ${lv.ts2h}</div>
          <div class="level-sub">Confirmed: ${lv.tsconf} (${lv.win}d)</div>
        </div>`).join("")
    : `<div class="hint">No confirmed Lowest levels yet at this timestamp.</div>`;

  const allSigs = DATA.ttfSignals || [];
  const barDay = bar5.ts.slice(0, 10);
  const visibleSigs = allSigs.filter((s) => s.tRev <= bar5.t);
  const daySigs = visibleSigs.filter((s) => s.tsRev.slice(0, 10) === barDay);
  let activeSig = daySigs.find((s) => s.tRev === selectedSigRevTs) || null;
  if (!activeSig && daySigs.length > 0) {
    activeSig = daySigs[daySigs.length - 1];
  }
  if (activeSig && ((_deepTs !== null && activeSig.tRev === _deepTs) || activeSig.scenario === "bof_strict")) {
    tradeAuditCard.style.display = "block";
    const m = _deepMeta;
    const isDeep = (_deepTs !== null && activeSig.tRev === _deepTs);
    const dir = (isDeep && m.dir) ? m.dir : (activeSig.kind === "highest" ? "SHORT" : "LONG");
    const tgtShow = (isDeep && _deepTgt !== null && !isNaN(_deepTgt)) ? _deepTgt : activeSig.tgtPrice;
    const entShow = (isDeep && _deepEntry !== null && !isNaN(_deepEntry)) ? _deepEntry : activeSig.revClose;
    const slShow = (isDeep && _deepSl !== null && !isNaN(_deepSl)) ? _deepSl : (dir === "SHORT" ? Math.max(activeSig.revHigh, activeSig.boHigh || 0) : Math.min(activeSig.revLow, activeSig.boLow || 1e12));
    const hideRes = hideResChartChk && hideResChartChk.checked;
    tradeAuditBadge.textContent = (!hideRes && isDeep && _deepOut) ? _deepOut : dir;
    tradeAuditBadge.style.color = (!hideRes && isDeep && _deepOut)
      ? (_deepOut === "WIN" ? "#26a69a" : (_deepOut === "LOSS" ? "#ef5350" : "#f5c542"))
      : (dir === "SHORT" ? "#ef5350" : "#26a69a");
    const row = (k, v, c) => `<div style="display:flex;justify-content:space-between;gap:8px;border-bottom:1px solid rgba(255,255,255,0.05);padding:2px 0;"><span style="color:#787b86;">${k}</span><span style="font-weight:600;color:${c || '#d1d4dc'};">${v}</span></div>`;
    let htmlRows = "";
    htmlRows += row("Direction / Rule", `${dir} · ${activeSig.scenario === "bof_strict" ? "BOF Strict" : activeSig.scenario}`, dir === "SHORT" ? "#ef5350" : "#26a69a");
    htmlRows += row("VRZ Level / Depth", `${formatNum(activeSig.levelPrice)} (${(isDeep && m.depth) ? m.depth : (activeSig.depth || 2)}L/R)`);
    htmlRows += row("HTF Regime (Sw2h / ADX)", `${(isDeep && m.regSw) ? m.regSw : (st.regSw || activeSig.regime || "-")} / ${(isDeep && m.regAdx) ? m.regAdx : (st.regAdx || "-")}`);
    htmlRows += row("Breakout t (PrevC → C_t)", `${activeSig.tsTouch.slice(11)} · ${(isDeep && m.prevC) ? m.prevC : "-"} &rarr; ${activeSig.boClose ? formatNum(activeSig.boClose) : (m.boC || "-")}`);
    htmlRows += row("BEM % (<=1.00%)", `${(activeSig.bemPct !== undefined && activeSig.bemPct !== null) ? Number(activeSig.bemPct).toFixed(3) : (m.bem || "-")}%`);
    if (activeSig.boHigh || m.boH) htmlRows += row("BO Extreme H_t / L_t", `${activeSig.boHigh ? formatNum(activeSig.boHigh) : m.boH} / ${activeSig.boLow ? formatNum(activeSig.boLow) : m.boL}`);
    if (isDeep && m.br1) htmlRows += row("Candle t Body% / ATRx", `${m.br1}% / ${m.ra1 || "-"}x`);
    htmlRows += row("Failure t+1 (RevC)", `${activeSig.tsRev.slice(11)} · ${activeSig.revClose ? formatNum(activeSig.revClose) : (m.revC || "-")}`);
    if (isDeep && m.br2) htmlRows += row("Candle t+1 Body% / ATRx", `${m.br2}% / ${m.ra2 || "-"}x`);
    htmlRows += row("5m ATR(14)", activeSig.atr5m ? Number(activeSig.atr5m).toFixed(2) : (m.atr || "-"));
    if (entShow) htmlRows += row("Entry (t+2 Open)", formatNum(entShow), "#4ea1ff");
    if (slShow) htmlRows += row("SL (2-Bar Extreme)", `${formatNum(slShow)}${(isDeep && m.slPct) ? ` (${m.slPct}%)` : ""}`, "#ff9800");
    if (tgtShow !== null && tgtShow !== undefined) htmlRows += row("Target (3R)", formatNum(tgtShow), "#f5c542");
    if (isDeep && m.rPts) htmlRows += row("Risk R / Qty", `&#8377;${m.rPts} × ${m.qty || 0} sh`);
    if (!hideRes && isDeep && _deepOut) htmlRows += row("Exit / Realized R", `${m.exitPx || "-"} (${m.rmult ? Number(m.rmult).toFixed(2) + "R" : "-"})`, _deepOut === "WIN" ? "#26a69a" : "#ef5350");
    if (!hideRes && isDeep && m.net) htmlRows += row("Gross / Fric / Net ₹", `${m.gross} / ${m.fric} / ${m.net}`, Number(m.net) >= 0 ? "#26a69a" : "#ef5350");
    if (isDeep && (m.to20 || m.rvol)) htmlRows += row("20D TO / RVol", `&#8377;${m.to20 || "-"}Cr / ${m.rvol || "-"}x`);
    if (!hideRes && isDeep && m.note) htmlRows += row("Exit Note", m.note);
    tradeAuditBody.innerHTML = htmlRows;
    if (manualReviewCard) {
      manualReviewCard.style.display = "block";
      _loadManualNote(String(activeSig.tRev));
    }
  } else {
    tradeAuditCard.style.display = "none";
    if (manualReviewCard) {
      manualReviewCard.style.display = "block";
      _loadManualNote(String(_deepTs !== null && !isNaN(_deepTs) ? _deepTs : bar5.t));
    }
  }

  if (allSigs.length > 0) {
    ttfCard.style.display = "block";
    ttfCountBadge.textContent = `${visibleSigs.length}/${allSigs.length}`;
    noTtfBanner.style.display = activeSig ? "none" : "block";
    const statusHeader = activeSig
      ? ""
      : `<div style="background:rgba(239,83,80,0.16);border:1px solid #ef5350;color:#ff8a80;padding:6px 8px;border-radius:4px;margin-bottom:8px;font-weight:600;">No valid TTF/BOF signal on ${barDay} up to ${bar5.ts.slice(11)}</div>`;
    ttfList.innerHTML = statusHeader + (visibleSigs.length
      ? visibleSigs.slice().reverse().map((s) => {
          const scLabel = s.scenario === "bof_strict" ? "BOF Strict" : s.scenario.replace("scenario_", "Scenario ");
          const dir = s.kind === "highest" ? "SHORT" : "LONG";
          const tgtTxt = s.tgtPrice !== null ? `${formatNum(s.tgtPrice)}${s.tsTgt ? ` (${s.tsTgt})` : " (3R)"}` : "None";
          const isSel = activeSig && activeSig.tRev === s.tRev && activeSig.levelPrice === s.levelPrice;
          const bgStyle = isSel ? "background:rgba(245,197,66,0.14);" : "";
          return `
            <div class="level-row" onclick="jumpToSignal(${s.tRev})" style="border-left-color:#f5c542;cursor:pointer;${bgStyle}" title="Click to inspect this signal & its target line">
              <div class="level-price"><span>${scLabel} · ${dir}</span><span>@${formatNum(s.levelPrice)}</span></div>
              <div class="level-sub">Break: ${s.tsTouch} · Rev: ${s.tsRev}${s.bemPct ? ` · BEM ${Number(s.bemPct).toFixed(2)}%` : ""}</div>
              <div class="level-sub" style="color:#f5c542;">Target: ${tgtTxt}</div>
            </div>`;
        }).join("")
      : `<div class="hint">No reversal signals triggered up to this candle.</div>`);
  } else {
    noTtfBanner.style.display = "none";
  }
}

function resizeCanvas() {
  const rect = canvas.parentElement.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.max(1, Math.floor(rect.width * dpr));
  canvas.height = Math.max(1, Math.floor(rect.height * dpr));
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  draw();
}

function draw() {
  const rect = canvas.parentElement.getBoundingClientRect();
  const W = rect.width;
  const H = rect.height;
  const plotW = Math.max(10, W - PAD.left - PAD.right);
  const plotH = Math.max(10, H - PAD.top - PAD.bottom);

  ctx.clearRect(0, 0, W, H);
  ctx.fillStyle = "#131722";
  ctx.fillRect(0, 0, W, H);

  const bars = getActiveBars();
  if (!bars.length) return;

  const startIdx = Math.max(0, Math.floor(viewStart));
  const endIdx = Math.min(bars.length - 1, Math.ceil(viewStart + viewCount));
  const visible = bars.slice(startIdx, endIdx + 1);
  if (!visible.length) return;

  const st = getAsOfState();
  const asOfTs = DATA.c5m[asOf5mIdx].t;

  let asOfBarIdx = -1;
  for (let i = 0; i < bars.length; i++) {
    if (bars[i].t <= asOfTs) asOfBarIdx = i;
    else break;
  }
  const hideFuture = hideFutureChk && hideFutureChk.checked;
  const drawEndIdx = (hideFuture && asOfBarIdx >= 0) ? Math.min(endIdx, asOfBarIdx) : endIdx;

  let minP = Infinity;
  let maxP = -Infinity;
  for (let idx = startIdx; idx <= drawEndIdx; idx++) {
    const b = bars[idx];
    if (b.l < minP) minP = b.l;
    if (b.h > maxP) maxP = b.h;
  }
  for (const lv of st.hi.slice(0, _maxSrLines)) {
    if (lv.price < minP) minP = lv.price;
    if (lv.price > maxP) maxP = lv.price;
  }
  for (const lv of st.lo.slice(0, _maxSrLines)) {
    if (lv.price < minP) minP = lv.price;
    if (lv.price > maxP) maxP = lv.price;
  }
  if (!isFinite(minP) || !isFinite(maxP)) return;
  const span = Math.max(1e-6, maxP - minP);
  minP -= span * 0.06;
  maxP += span * 0.06;
  lastAutoMin = minP;
  lastAutoMax = maxP;
  if (!autoY) {
    minP = yMinManual;
    maxP = yMaxManual;
  }

  const barStep = plotW / Math.max(1, viewCount);
  const xForIdx = (i) => PAD.left + (i - viewStart + 0.5) * barStep;
  const yForPrice = (p) => PAD.top + ((maxP - p) / (maxP - minP)) * plotH;

  // Grid & Y-axis labels
  ctx.strokeStyle = "#1e222d";
  ctx.lineWidth = 1;
  ctx.fillStyle = "#787b86";
  ctx.font = "11px -apple-system, sans-serif";
  const gridRows = 7;
  for (let r = 0; r <= gridRows; r++) {
    const p = minP + ((maxP - minP) * r) / gridRows;
    const y = yForPrice(p);
    ctx.beginPath();
    ctx.moveTo(PAD.left, y);
    ctx.lineTo(PAD.left + plotW, y);
    ctx.stroke();
    ctx.fillText(p.toFixed(2), PAD.left + plotW + 6, y + 4);
  }

  // Vertical time grid & X-axis labels
  const labelStride = Math.max(1, Math.floor(visible.length / 8));
  for (let k = 0; k < visible.length; k += labelStride) {
    const idx = startIdx + k;
    const x = xForIdx(idx);
    ctx.strokeStyle = "#1e222d";
    ctx.beginPath();
    ctx.moveTo(x, PAD.top);
    ctx.lineTo(x, PAD.top + plotH);
    ctx.stroke();
    ctx.fillStyle = "#787b86";
    ctx.fillText(visible[k].ts.slice(5), Math.max(PAD.left, x - 34), H - 10);
  }

  // Thin subtle white vertical separator where each trading day ends
  ctx.save();
  ctx.strokeStyle = "rgba(255, 255, 255, 0.45)";
  ctx.lineWidth = 1;
  for (let idx = Math.max(1, startIdx); idx <= drawEndIdx; idx++) {
    if (bars[idx].ts.slice(0, 10) !== bars[idx - 1].ts.slice(0, 10)) {
      const sepX = xForIdx(idx) - barStep * 0.5;
      if (sepX >= PAD.left && sepX <= PAD.left + plotW) {
        ctx.beginPath();
        ctx.moveTo(sepX, PAD.top);
        ctx.lineTo(sepX, PAD.top + plotH);
        ctx.stroke();
      }
    }
  }
  if (asOfBarIdx >= 0 && asOfBarIdx < bars.length - 1 && bars[asOfBarIdx + 1].ts.slice(0, 10) !== bars[asOfBarIdx].ts.slice(0, 10)) {
    const sepX = xForIdx(asOfBarIdx) + barStep * 0.5;
    if (sepX >= PAD.left && sepX <= PAD.left + plotW) {
      ctx.beginPath();
      ctx.moveTo(sepX, PAD.top);
      ctx.lineTo(sepX, PAD.top + plotH);
      ctx.stroke();
    }
  }
  ctx.restore();

  // Dim region strictly AFTER asOfTs when replaying historical bars
  if (asOfBarIdx < bars.length - 1) {
    const dimX = Math.max(PAD.left, xForIdx(asOfBarIdx) + barStep * 0.5);
    if (dimX < PAD.left + plotW) {
      ctx.fillStyle = hideFuture ? "rgba(19, 23, 34, 0.92)" : "rgba(10, 12, 18, 0.55)";
      ctx.fillRect(dimX, PAD.top, PAD.left + plotW - dimX, plotH);
      ctx.strokeStyle = "#2962ff";
      ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(dimX, PAD.top);
      ctx.lineTo(dimX, PAD.top + plotH);
      ctx.stroke();
      ctx.setLineDash([]);
    }
  }

  // Draw candles (hide future candles beyond asOfBarIdx when hideFuture is active)
  const bodyW = Math.max(1, Math.min(14, barStep * 0.7));
  for (let idx = startIdx; idx <= drawEndIdx; idx++) {
    const b = bars[idx];
    const x = xForIdx(idx);
    const isUp = b.c >= b.o;
    const color = isUp ? "#26a69a" : "#ef5350";
    ctx.strokeStyle = color;
    ctx.fillStyle = color;
    ctx.lineWidth = 1;

    // Wick
    ctx.beginPath();
    ctx.moveTo(x, yForPrice(b.h));
    ctx.lineTo(x, yForPrice(b.l));
    ctx.stroke();

    // Body
    const yOpen = yForPrice(b.o);
    const yClose = yForPrice(b.c);
    const yTop = Math.min(yOpen, yClose);
    const bh = Math.max(1, Math.abs(yClose - yOpen));
    ctx.fillRect(x - bodyW / 2, yTop, bodyW, bh);
  }

  // Helper to locate bar index for a pivot timestamp
  function findPivotX(targetTs) {
    let lo = 0, hi = bars.length - 1, best = 0;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (bars[mid].t <= targetTs) {
        best = mid;
        lo = mid + 1;
      } else {
        hi = mid - 1;
      }
    }
    return xForIdx(best);
  }

  const rayEndX = Math.min(PAD.left + plotW, xForIdx(Math.max(0, asOfBarIdx)) + barStep * 0.5);

  function drawLevels(levels, color, prefix) {
    levels.forEach((lv, i) => {
      const y = yForPrice(lv.price);
      const pivotT = currentTF === "c2h" ? lv.t2h : lv.t30;
      const rawStartX = findPivotX(pivotT);
      const x1 = Math.max(PAD.left, Math.min(rayEndX, rawStartX));
      const x2 = rayEndX;

      ctx.strokeStyle = color;
      ctx.lineWidth = 1.6;
      ctx.setLineDash([6, 4]);
      ctx.beginPath();
      ctx.moveTo(x1, y);
      ctx.lineTo(x2, y);
      ctx.stroke();
      ctx.setLineDash([]);

      // Pivot dot if inside visible viewport
      if (rawStartX >= PAD.left && rawStartX <= PAD.left + plotW) {
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.arc(rawStartX, y, 4, 0, Math.PI * 2);
        ctx.fill();
      }

      // Price tag on right Y-axis
      ctx.fillStyle = color;
      ctx.fillRect(PAD.left + plotW + 2, y - 9, PAD.right - 4, 18);
      ctx.fillStyle = "#ffffff";
      ctx.font = "bold 11px -apple-system, sans-serif";
      ctx.fillText(`${prefix}${i + 1} ${lv.price.toFixed(1)}`, PAD.left + plotW + 5, y + 4);
    });
  }

  drawLevels(st.hi.slice(0, _maxSrLines), "#f23645", "H");
  drawLevels(st.lo.slice(0, _maxSrLines), "#089981", "L");

  if (swingsChk && swingsChk.checked && DATA.swingPoints && DATA.swingPoints.length) {
    ctx.font = "bold 9px -apple-system, sans-serif";
    for (const sw of DATA.swingPoints) {
      if (sw.t > asOfTs) continue;
      const sx = findPivotX(sw.t);
      if (sx < PAD.left || sx > PAD.left + plotW) continue;
      const sy = yForPrice(sw.price);
      const isSH = sw.kind === "SH";
      ctx.fillStyle = isSH ? "#ff7043" : "#26c6da";
      ctx.beginPath();
      ctx.arc(sx, sy, 3.2, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillText(sw.kind, sx - 7, isSH ? sy - 6 : sy + 11);
    }
  }

  if (tfLinesChk.checked) {
    const tfLv = computeTimeframeLevels(bars, asOfTs, _maxSrLines);
    const tfTag = currentTF.slice(1);
    const drawTfSub = (arr, color, prefix) => {
      arr.forEach((lv, i) => {
        const y = yForPrice(lv.price);
        const x1 = Math.max(PAD.left, Math.min(rayEndX, findPivotX(lv.tPivot)));
        ctx.strokeStyle = color;
        ctx.lineWidth = 1.1;
        ctx.setLineDash([2, 3]);
        ctx.beginPath();
        ctx.moveTo(x1, y);
        ctx.lineTo(rayEndX, y);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.fillStyle = color;
        ctx.font = "10px -apple-system, sans-serif";
        ctx.fillText(`${tfTag}-${prefix}${i + 1} ${lv.price.toFixed(1)}`, x1 + 4, y - 4);
      });
    };
    drawTfSub(tfLv.hi, "rgba(255, 138, 128, 0.85)", "H");
    drawTfSub(tfLv.lo, "rgba(105, 240, 174, 0.85)", "L");
  }

  // Helper: causal 5m swing momentum (price % move per bar) for previous N swings + ongoing swing at bo5mIdx
  function computeBreakoutMomentum(c5mBars, bo5mIdx, minPivot = 2, numSwings = 5, minPctSkip = 0.0) {
    if (bo5mIdx < minPivot * 2 + 1) return null;
    const w0 = Math.max(0, bo5mIdx - 300);
    const swings = [];
    for (let p = w0 + minPivot; p <= bo5mIdx - minPivot; p++) {
      const bh = c5mBars[p].h, bl = c5mBars[p].l;
      let isPH = true, isPL = true;
      for (let j = p - minPivot; j <= p + minPivot; j++) {
        if (j === p) continue;
        if (c5mBars[j].h > bh || (j < p && c5mBars[j].h === bh)) isPH = false;
        if (c5mBars[j].l < bl || (j < p && c5mBars[j].l === bl)) isPL = false;
        if (!isPH && !isPL) break;
      }
      if (isPH) {
        if (!swings.length) swings.push({ type: "SH", idx: p, price: bh });
        else if (swings[swings.length - 1].type === "SH") {
          if (bh > swings[swings.length - 1].price) { swings[swings.length - 1].idx = p; swings[swings.length - 1].price = bh; }
        } else swings.push({ type: "SH", idx: p, price: bh });
      } else if (isPL) {
        if (!swings.length) swings.push({ type: "SL", idx: p, price: bl });
        else if (swings[swings.length - 1].type === "SL") {
          if (bl < swings[swings.length - 1].price) { swings[swings.length - 1].idx = p; swings[swings.length - 1].price = bl; }
        } else swings.push({ type: "SL", idx: p, price: bl });
      }
    }
    if (swings.length < 2) return null;
    const legs = [];
    for (let k = 1; k < swings.length; k++) {
      const a = swings[k - 1], b = swings[k];
      const barsCnt = Math.max(1, b.idx - a.idx);
      const pctMove = Math.abs(b.price - a.price) / a.price * 100;
      if (minPctSkip > 0 && pctMove < minPctSkip) continue;
      legs.push({
        type: b.type,
        startIdx: a.idx,
        endIdx: b.idx,
        endPrice: b.price,
        bars: barsCnt,
        pct: pctMove,
        mom: pctMove / barsCnt,
      });
    }
    if (!legs.length) return null;
    const prevN = legs.slice(-numSwings);
    const avgPrev = prevN.reduce((s, x) => s + x.mom, 0) / prevN.length;
    const upLegs = prevN.filter((x) => x.type === "SH");
    const dnLegs = prevN.filter((x) => x.type === "SL");
    const avgUp = upLegs.length ? upLegs.reduce((s, x) => s + x.mom, 0) / upLegs.length : 0;
    const avgDn = dnLegs.length ? dnLegs.reduce((s, x) => s + x.mom, 0) / dnLegs.length : 0;
    const lastSw = swings[swings.length - 1];
    const curBars = Math.max(1, bo5mIdx - lastSw.idx);
    const curPct = Math.abs(c5mBars[bo5mIdx].c - lastSw.price) / lastSw.price * 100;
    const curMom = curPct / curBars;
    const relMom = avgPrev > 0 ? (curMom / avgPrev) : 1.0;
    return { prev5: prevN, avgPrev, avgUp, avgDn, curMom, curBars, curPct, relMom };
  }

  // Draw TTF Reversal markers (all visible up to asOfTs) and ONLY 1 Target line if valid on asOf day
  const asOfDay = DATA.c5m[asOf5mIdx].ts.slice(0, 10);
  const visSigs = (DATA.ttfSignals || []).filter((s) => s.tRev <= asOfTs);
  const daySigs = visSigs.filter((s) => s.tsRev.slice(0, 10) === asOfDay);
  let targetSig = daySigs.find((s) => s.tRev === selectedSigRevTs) || null;
  if (!targetSig && daySigs.length > 0) {
    targetSig = daySigs[daySigs.length - 1];
  }
  for (const s of visSigs) {
    const scShort = s.scenario === "bof_strict" ? "BOF" : s.scenario.replace("scenario_", "S");
    const touchX = findPivotX(s.tTouch);
    const revX = findPivotX(s.tRev);
    const revBarIdx = bars.findIndex((b) => b.t >= s.tRev);
    const markerY = revBarIdx >= 0
      ? (yForPrice(bars[revBarIdx].h) - 14)
      : yForPrice(s.levelPrice);

    // Touch / Breakout candle marker (blue dot)
    if (touchX >= PAD.left && touchX <= PAD.left + plotW) {
      ctx.fillStyle = "#4ea1ff";
      ctx.beginPath();
      ctx.arc(touchX, yForPrice(s.levelPrice), 5, 0, Math.PI * 2);
      ctx.fill();
    }

    // Relative Momentum tag on top of breakout candle + previous 5 swing momentum values
    const isSelected = targetSig && targetSig.tRev === s.tRev && targetSig.levelPrice === s.levelPrice;
    const bo5mIdx = DATA.c5m.findIndex((b) => b.t >= s.tTouch);
    if (bo5mIdx >= 0 && touchX >= PAD.left && touchX <= PAD.left + plotW) {
      const momInfo = computeBreakoutMomentum(DATA.c5m, bo5mIdx, 2);
      if (momInfo) {
        const boBarIdx = bars.findIndex((b) => b.t >= s.tTouch);
        const boTopY = boBarIdx >= 0 ? (yForPrice(bars[boBarIdx].h) - 22) : (markerY - 22);
        const isLongSig = s.kind === "highest";
        const ctrlRatio = isLongSig
          ? (momInfo.avgDn > 0 ? momInfo.avgUp / momInfo.avgDn : 1.0)
          : (momInfo.avgUp > 0 ? momInfo.avgDn / momInfo.avgUp : 1.0);
        const mLbl = `MOM ${momInfo.relMom.toFixed(1)}x | CTRL ${ctrlRatio.toFixed(1)}x`;
        ctx.font = "bold 9px -apple-system, sans-serif";
        const mw = ctx.measureText(mLbl).width + 8;
        ctx.fillStyle = "rgba(19, 23, 34, 0.9)";
        ctx.fillRect(touchX - mw / 2, boTopY - 11, mw, 13);
        ctx.strokeStyle = momInfo.relMom >= 1.2 ? "#26a69a" : (momInfo.relMom >= 0.8 ? "#f5c542" : "#ef5350");
        ctx.lineWidth = 1;
        ctx.strokeRect(touchX - mw / 2, boTopY - 11, mw, 13);
        ctx.fillStyle = "#e0e3eb";
        ctx.fillText(mLbl, touchX - mw / 2 + 4, boTopY - 1);

        if (isSelected) {
          momInfo.prev5.forEach((leg, idx) => {
            const sx = findPivotX(DATA.c5m[leg.endIdx].t);
            if (sx < PAD.left || sx > PAD.left + plotW) return;
            const sy = yForPrice(leg.endPrice);
            ctx.fillStyle = leg.type === "SH" ? "#ef5350" : "#26a69a";
            ctx.beginPath();
            ctx.arc(sx, sy, 3.5, 0, Math.PI * 2);
            ctx.fill();
            const swLbl = `S${idx + 1}:${leg.mom.toFixed(2)}%(${leg.bars}b)`;
            ctx.font = "bold 9px -apple-system, sans-serif";
            ctx.fillText(swLbl, sx - 18, leg.type === "SH" ? sy - 7 : sy + 13);
          });
        }
      }
    }

    // Reversal / BOF badge
    const failTsUse = (currentTF === "c1m" && isSelected && _deepFailTs) ? _deepFailTs : s.tRev;
    const failX = findPivotX(failTsUse);
    const failBarIdx = bars.findIndex((b) => b.t >= failTsUse);
    const failY = failBarIdx >= 0 ? (yForPrice(bars[failBarIdx].h) - 14) : markerY;
    if (failX >= PAD.left && failX <= PAD.left + plotW) {
      const failLbl = (isSelected && _deepFailTs) ? "FAIL" : scShort;
      const bw = failLbl.length > 2 ? 34 : 26;
      ctx.fillStyle = isSelected ? "#f5c542" : "#2962ff";
      ctx.fillRect(failX - bw / 2, failY - 11, bw, 16);
      ctx.fillStyle = isSelected ? "#131722" : "#ffffff";
      ctx.font = "bold 10px -apple-system, sans-serif";
      ctx.fillText(failLbl, failX - bw / 2 + 5, failY + 1);
    }

    // 3rd confirmation candle badge (on both 1m and 5m)
    if (isSelected && _deepConfTs) {
      const confX = findPivotX(_deepConfTs);
      if (confX >= PAD.left && confX <= PAD.left + plotW) {
        let confBarIdx = -1;
        for (let k = 0; k < bars.length; k++) {
          if (bars[k].t <= _deepConfTs) confBarIdx = k;
          else break;
        }
        const confY = confBarIdx >= 0 ? (yForPrice(bars[confBarIdx].l) + 18) : (markerY + 24);
        const cw = 36;
        ctx.fillStyle = "#26a69a";
        ctx.fillRect(confX - cw / 2, confY - 10, cw, 15);
        ctx.fillStyle = "#ffffff";
        ctx.font = "bold 9px -apple-system, sans-serif";
        ctx.fillText("CONF", confX - cw / 2 + 5, confY + 1);
      }
    }
  }

  // Draw Target line (yellow dashed) — supports both Step 3 5m pivot targets (tTgt) and V3 fixed 3R targets (_deepTgt / tRev)
  const activeTgtPrice = (targetSig && _deepTgt !== null && !isNaN(_deepTgt) && targetSig.tRev === _deepTs)
    ? _deepTgt
    : (targetSig ? targetSig.tgtPrice : null);
  if (targetSig && activeTgtPrice !== null) {
    const ty = yForPrice(activeTgtPrice);
    const tgtStartTs = targetSig.tTgt !== null ? targetSig.tTgt : targetSig.tRev;
    const tx1 = Math.max(PAD.left, Math.min(rayEndX, findPivotX(tgtStartTs)));
    ctx.strokeStyle = "#f5c542";
    ctx.lineWidth = 1.8;
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.moveTo(tx1, ty);
    ctx.lineTo(rayEndX, ty);
    ctx.stroke();
    ctx.setLineDash([]);

    if (targetSig.tTgt !== null) {
      const rawTgtX = findPivotX(targetSig.tTgt);
      if (rawTgtX >= PAD.left && rawTgtX <= PAD.left + plotW) {
        ctx.fillStyle = "#f5c542";
        ctx.beginPath();
        ctx.arc(rawTgtX, ty, 4, 0, Math.PI * 2);
        ctx.fill();
      }
    }
    ctx.fillStyle = "#f5c542";
    ctx.fillRect(PAD.left + plotW + 2, ty - 9, PAD.right - 4, 18);
    ctx.fillStyle = "#131722";
    ctx.font = "bold 11px -apple-system, sans-serif";
    ctx.fillText(`TGT ${activeTgtPrice.toFixed(1)}`, PAD.left + plotW + 4, ty + 4);
  }

  // Draw Entry & SL lines when opened via Trade Ledger deep-link (?ts=...&entry=...&sl=...)
  if (_deepEntry !== null && !isNaN(_deepEntry) && targetSig && targetSig.tRev === _deepTs) {
    const drawOrderLine = (price, color, label) => {
      const oy = yForPrice(price);
      const ox1 = Math.max(PAD.left, Math.min(rayEndX, findPivotX(targetSig.tRev)));
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.6;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(ox1, oy);
      ctx.lineTo(rayEndX, oy);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = color;
      ctx.fillRect(PAD.left + plotW + 2, oy - 9, PAD.right - 4, 18);
      ctx.fillStyle = "#131722";
      ctx.font = "bold 11px -apple-system, sans-serif";
      ctx.fillText(`${label} ${price.toFixed(1)}`, PAD.left + plotW + 4, oy + 4);
    };
    drawOrderLine(_deepEntry, "#4ea1ff", "ENT");
    if (_deepSl !== null && !isNaN(_deepSl)) {
      drawOrderLine(_deepSl, "#ff9800", "SL");
    }

    const drawTradeBadge = (ts, price, bg, fg, label, stackLevel) => {
      if (!ts || ts > asOfTs) return;
      const bx = findPivotX(ts);
      if (bx < PAD.left || bx > PAD.left + plotW) return;
      const bIdx = bars.findIndex((b) => b.t >= ts);
      const yOffset = 14 + stackLevel * 18;
      const by = bIdx >= 0
        ? (yForPrice(bars[bIdx].h) - yOffset)
        : (yForPrice(price) - yOffset);
      const w = Math.max(20, label.length * 8 + 10);
      ctx.fillStyle = bg;
      ctx.fillRect(bx - w / 2, by - 11, w, 16);
      ctx.fillStyle = fg;
      ctx.font = "bold 10px -apple-system, sans-serif";
      ctx.fillText(label, bx - w / 2 + 5, by + 1);
    };

    if (_deepInTs !== null && !isNaN(_deepInTs)) {
      const eStack = (_deepInTs === targetSig.tRev) ? 1 : 0;
      drawTradeBadge(_deepInTs, _deepEntry, "#4ea1ff", "#131722", "E", eStack);
    }
    if (_deepOutTs !== null && !isNaN(_deepOutTs) && _deepOut) {
      let outStack = 0;
      if (_deepOutTs === targetSig.tRev) outStack += 1;
      if (_deepInTs !== null && _deepOutTs === _deepInTs) outStack += 1;
      if (_deepOut === "WIN" && activeTgtPrice !== null) {
        drawTradeBadge(_deepOutTs, activeTgtPrice, "#f5c542", "#131722", "T", outStack);
      } else if (_deepOut === "LOSS" && _deepSl !== null && !isNaN(_deepSl)) {
        drawTradeBadge(_deepOutTs, _deepSl, "#ff9800", "#131722", "SL", outStack);
      } else if (_deepOut === "EOD_EXIT") {
        drawTradeBadge(_deepOutTs, _deepEntry, "#787b86", "#ffffff", "EOD", outStack);
      }
    }
  }

  // User-drawn Horizontal Lines (High = Cyan, Low = Yellow) + Magenta vertical marker on marked candle
  if (showUserLinesChk && showUserLinesChk.checked && userHLines.length > 0) {
    for (const ln of userHLines) {
      if (ln.ts !== undefined && ln.ts !== null) {
        const vx = findPivotX(ln.ts);
        if (vx >= PAD.left && vx <= PAD.left + plotW) {
          ctx.strokeStyle = "rgba(255, 64, 129, 0.78)";
          ctx.lineWidth = 1.2;
          ctx.setLineDash([3, 3]);
          ctx.beginPath();
          ctx.moveTo(vx, PAD.top);
          ctx.lineTo(vx, PAD.top + plotH);
          ctx.stroke();
          ctx.setLineDash([]);
        }
      }
      if (ln.price < minP || ln.price > maxP) continue;
      const ly = yForPrice(ln.price);
      const col = ln.tag === "H" ? "#00e5ff" : "#ffeb3b";
      ctx.strokeStyle = col;
      ctx.lineWidth = 1.5;
      ctx.setLineDash([]);
      ctx.beginPath();
      ctx.moveTo(PAD.left, ly);
      ctx.lineTo(PAD.left + plotW, ly);
      ctx.stroke();

      ctx.fillStyle = col;
      ctx.fillRect(PAD.left + plotW + 2, ly - 8, PAD.right - 4, 16);
      ctx.fillStyle = "#131722";
      ctx.font = "bold 10px -apple-system, sans-serif";
      ctx.fillText(ln.price.toFixed(2), PAD.left + plotW + 6, ly + 3.5);
    }
  }

  // Preview line when Draw mode is active
  if (
    drawYLineMode &&
    hoverCanvasX !== null &&
    hoverCanvasY !== null &&
    hoverCanvasX >= PAD.left &&
    hoverCanvasX <= PAD.left + plotW &&
    hoverCanvasY >= PAD.top &&
    hoverCanvasY <= PAD.top + plotH
  ) {
    const pInfo = computeUserLinePrice(hoverCanvasX, hoverCanvasY, bars, barStep, plotH, minP, maxP);
    if (pInfo) {
      if (pInfo.ts !== undefined && pInfo.ts !== null) {
        const pvx = findPivotX(pInfo.ts);
        if (pvx >= PAD.left && pvx <= PAD.left + plotW) {
          ctx.strokeStyle = "rgba(255, 64, 129, 0.45)";
          ctx.lineWidth = 1.2;
          ctx.setLineDash([3, 3]);
          ctx.beginPath();
          ctx.moveTo(pvx, PAD.top);
          ctx.lineTo(pvx, PAD.top + plotH);
          ctx.stroke();
          ctx.setLineDash([]);
        }
      }
      const py = yForPrice(pInfo.price);
      const isH = pInfo.tag === "H";
      ctx.strokeStyle = isH ? "rgba(0, 229, 255, 0.72)" : "rgba(255, 235, 59, 0.72)";
      ctx.lineWidth = 1.3;
      ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(PAD.left, py);
      ctx.lineTo(PAD.left + plotW, py);
      ctx.stroke();
      ctx.setLineDash([]);

      ctx.fillStyle = isH ? "rgba(0, 229, 255, 0.88)" : "rgba(255, 235, 59, 0.88)";
      ctx.fillRect(PAD.left + plotW + 2, py - 8, PAD.right - 4, 16);
      ctx.fillStyle = "#131722";
      ctx.font = "bold 10px -apple-system, sans-serif";
      ctx.fillText(pInfo.price.toFixed(2) + (pInfo.tag ? " " + pInfo.tag : ""), PAD.left + plotW + 5, py + 3.5);
    }
  }

  // Crosshair + OHLC HUD
  if (
    hoverCanvasX !== null &&
    hoverCanvasY !== null &&
    hoverCanvasX >= PAD.left &&
    hoverCanvasX <= PAD.left + plotW &&
    hoverCanvasY >= PAD.top &&
    hoverCanvasY <= PAD.top + plotH
  ) {
    const hoverIdx = Math.max(0, Math.min(bars.length - 1, Math.round((hoverCanvasX - PAD.left) / barStep + viewStart - 0.5)));
    const hb = bars[hoverIdx];
    const hx = xForIdx(hoverIdx);

    ctx.strokeStyle = "rgba(180, 186, 200, 0.4)";
    ctx.lineWidth = 1;
    ctx.setLineDash([3, 3]);
    ctx.beginPath();
    ctx.moveTo(hx, PAD.top);
    ctx.lineTo(hx, PAD.top + plotH);
    ctx.moveTo(PAD.left, hoverCanvasY);
    ctx.lineTo(PAD.left + plotW, hoverCanvasY);
    ctx.stroke();
    ctx.setLineDash([]);

    const hoverPrice = maxP - ((hoverCanvasY - PAD.top) / plotH) * (maxP - minP);
    ctx.fillStyle = "#363a45";
    ctx.fillRect(PAD.left + plotW + 2, hoverCanvasY - 9, PAD.right - 4, 18);
    ctx.fillStyle = "#ffffff";
    ctx.font = "11px -apple-system, sans-serif";
    ctx.fillText(hoverPrice.toFixed(2), PAD.left + plotW + 6, hoverCanvasY + 4);

    const chg = hb.c - hb.o;
    const chgColor = chg >= 0 ? "#26a69a" : "#ef5350";
    hud.innerHTML = `
      <div><strong>${hb.ts} IST</strong> (${currentTF.slice(1)})</div>
      <div>O: <span style="color:${chgColor}">${hb.o.toFixed(2)}</span>
           H: <span style="color:${chgColor}">${hb.h.toFixed(2)}</span>
           L: <span style="color:${chgColor}">${hb.l.toFixed(2)}</span>
           C: <span style="color:${chgColor}">${hb.c.toFixed(2)}</span>
           V: ${Math.round(hb.v)}</div>`;
  }
}

// Mouse / Wheel / Keyboard interactions
canvas.addEventListener("mousedown", (e) => {
  const rect = canvas.getBoundingClientRect();
  const cx = e.clientX - rect.left;
  const plotW = Math.max(10, rect.width - PAD.left - PAD.right);
  dragMoved = false;
  dragStartX = e.clientX;
  dragStartY = e.clientY;
  if (autoY) {
    yMinManual = lastAutoMin;
    yMaxManual = lastAutoMax;
  }
  dragStartYMin = yMinManual;
  dragStartYMax = yMaxManual;
  if (cx > PAD.left + plotW) {
    isYDragging = true;
    autoY = false;
  } else {
    isDragging = true;
    dragStartViewStart = viewStart;
  }
});

window.addEventListener("mousemove", (e) => {
  const rect = canvas.getBoundingClientRect();
  hoverCanvasX = e.clientX - rect.left;
  hoverCanvasY = e.clientY - rect.top;
  const plotW = Math.max(10, rect.width - PAD.left - PAD.right);
  const plotH = Math.max(10, rect.height - PAD.top - PAD.bottom);
  canvas.style.cursor = (hoverCanvasX > PAD.left + plotW) ? "ns-resize" : "crosshair";

  if (isYDragging) {
    const dy = e.clientY - dragStartY;
    if (Math.abs(dy) > 2) dragMoved = true;
    const mid = (dragStartYMin + dragStartYMax) / 2;
    const half = Math.max(1e-4, (dragStartYMax - dragStartYMin) / 2);
    const scale = Math.exp(dy * 0.008);
    yMinManual = mid - half * scale;
    yMaxManual = mid + half * scale;
    draw();
    return;
  }

  if (isDragging) {
    const dx = e.clientX - dragStartX;
    const dy = e.clientY - dragStartY;
    if (Math.abs(dx) > 3 || Math.abs(dy) > 3) dragMoved = true;
    const barStep = plotW / Math.max(1, viewCount);
    const bars = getActiveBars();
    viewStart = Math.max(-5, Math.min(bars.length - 5, dragStartViewStart - dx / barStep));
    if (!autoY) {
      const pricePerPx = (dragStartYMax - dragStartYMin) / plotH;
      yMinManual = dragStartYMin + dy * pricePerPx;
      yMaxManual = dragStartYMax + dy * pricePerPx;
    }
  }
  draw();
});

window.addEventListener("mouseup", (e) => {
  if (isDragging && !dragMoved) {
    const rect = canvas.getBoundingClientRect();
    const cx = e.clientX - rect.left;
    const cy = e.clientY - rect.top;
    const plotW = Math.max(10, rect.width - PAD.left - PAD.right);
    const plotH = Math.max(10, rect.height - PAD.top - PAD.bottom);
    if (cx >= PAD.left && cx <= PAD.left + plotW && cy >= PAD.top && cy <= rect.height - PAD.bottom) {
      const bars = getActiveBars();
      const barStep = plotW / Math.max(1, viewCount);
      if (drawYLineMode) {
        const effMin = autoY ? lastAutoMin : yMinManual;
        const effMax = autoY ? lastAutoMax : yMaxManual;
        const pInfo = computeUserLinePrice(cx, cy, bars, barStep, plotH, effMin, effMax);
        if (pInfo && !isNaN(pInfo.price)) {
          userHLines.push({ price: Number(pInfo.price.toFixed(2)), tag: pInfo.tag, ts: pInfo.ts });
          userHLines.sort((a, b) => b.price - a.price);
          _saveUserHLines();
          renderUserHLinesList();
          draw();
        }
      } else if (clickAuditChk.checked) {
        const clickedIdx = Math.max(0, Math.min(bars.length - 1, Math.round((cx - PAD.left) / barStep + viewStart - 0.5)));
        const targetTs = currentTF === "c5m" ? bars[clickedIdx].t : (bars[clickedIdx].ct - 300);
        // Find matching 5m bar index
        let lo = 0, hi = DATA.c5m.length - 1, best = 0;
        while (lo <= hi) {
          const mid = (lo + hi) >> 1;
          if (DATA.c5m[mid].t <= targetTs) {
            best = mid;
            lo = mid + 1;
          } else {
            hi = mid - 1;
          }
        }
        setAsOf(best);
      }
    }
  }
  isDragging = false;
  isYDragging = false;
});

canvas.addEventListener("dblclick", (e) => {
  const rect = canvas.getBoundingClientRect();
  const cx = e.clientX - rect.left;
  const plotW = Math.max(10, rect.width - PAD.left - PAD.right);
  if (cx > PAD.left + plotW) {
    autoY = true;
    draw();
  }
});

canvas.addEventListener("mouseleave", () => {
  hoverCanvasX = null;
  hoverCanvasY = null;
  draw();
});

canvas.addEventListener("wheel", (e) => {
  e.preventDefault();
  const rect = canvas.getBoundingClientRect();
  const cx = e.clientX - rect.left;
  const cy = e.clientY - rect.top;
  const plotW = Math.max(10, rect.width - PAD.left - PAD.right);
  const plotH = Math.max(10, rect.height - PAD.top - PAD.bottom);

  // Vertical zoom when scrolling over Y-axis OR holding Shift/Alt
  if (cx > PAD.left + plotW || e.shiftKey || e.altKey) {
    if (autoY) {
      yMinManual = lastAutoMin;
      yMaxManual = lastAutoMax;
      autoY = false;
    }
    const yRatio = Math.max(0, Math.min(1, (cy - PAD.top) / plotH));
    const anchorP = yMaxManual - yRatio * (yMaxManual - yMinManual);
    const normDelta = Math.max(-120, Math.min(120, e.deltaY));
    const factor = Math.exp(normDelta * 0.0008);
    const newSpan = Math.max(1e-4, (yMaxManual - yMinManual) * factor);
    yMaxManual = anchorP + yRatio * newSpan;
    yMinManual = yMaxManual - newSpan;
    draw();
    return;
  }

  const mouseRatio = Math.max(0, Math.min(1, (cx - PAD.left) / plotW));
  const bars = getActiveBars();
  const anchorBar = viewStart + mouseRatio * viewCount;
  const normDelta = Math.max(-120, Math.min(120, e.deltaY));
  const factor = Math.exp(normDelta * 0.0008);
  const nextCount = Math.max(20, Math.min(bars.length + 20, viewCount * factor));
  viewCount = nextCount;
  viewStart = Math.max(-5, Math.min(bars.length - 5, anchorBar - mouseRatio * viewCount));
  draw();
}, { passive: false });

const tf1mBtn = document.getElementById("tf1mBtn");
if (tf1mBtn && !(DATA.c1m && DATA.c1m.length)) tf1mBtn.style.display = "none";

document.querySelectorAll("[data-tf]").forEach((btn) => {
  btn.addEventListener("click", () => {
    const oldBars = getActiveBars();
    const anchorIdx = Math.min(oldBars.length - 1, Math.max(0, Math.round(viewStart + viewCount * 0.5)));
    const anchorTs = oldBars.length ? oldBars[anchorIdx].t : null;
    document.querySelectorAll("[data-tf]").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    currentTF = btn.dataset.tf;
    const newBars = getActiveBars();
    const targetVisible = currentTF === "c1m" ? 180 : (currentTF === "c5m" ? 220 : (currentTF === "c30m" ? 130 : 80));
    viewCount = Math.min(newBars.length, targetVisible);
    if (anchorTs !== null && newBars.length) {
      let newIdx = 0;
      for (let i = 0; i < newBars.length; i++) {
        if (newBars[i].t <= anchorTs) newIdx = i;
        else break;
      }
      viewStart = Math.max(0, Math.min(newBars.length - viewCount, newIdx - Math.floor(viewCount * 0.5)));
    } else {
      viewStart = Math.max(0, newBars.length - viewCount);
    }
    autoY = true;
    draw();
  });
});

document.getElementById("fitBtn").addEventListener("click", fitView);
document.getElementById("autoYBtn").addEventListener("click", () => { autoY = true; draw(); });
document.getElementById("latestBtn").addEventListener("click", () => setAsOf(DATA.c5m.length - 1));
tfLinesChk.addEventListener("change", draw);
let replayStep = 1;
const prevBarBtn = document.getElementById("prevBarBtn");
const nextBarBtn = document.getElementById("nextBarBtn");
const hideFutureChk = document.getElementById("hideFutureChk");
const hideResChartChk = document.getElementById("hideResChartChk");
if (hideResChartChk) {
  hideResChartChk.checked = _deepHideRes;
  hideResChartChk.addEventListener("change", updateSidebar);
}
document.querySelectorAll(".step-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".step-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    replayStep = parseInt(btn.dataset.step, 10) || 1;
    const unit = replayStep === 1 ? "Bar" : "Bars";
    prevBarBtn.innerHTML = `&larr; -${replayStep} ${unit}`;
    nextBarBtn.innerHTML = `+${replayStep} ${unit} &rarr;`;
  });
});
if (hideFutureChk) hideFutureChk.addEventListener("change", draw);
prevBarBtn.addEventListener("click", () => setAsOf(asOf5mIdx - replayStep));
nextBarBtn.addEventListener("click", () => setAsOf(asOf5mIdx + replayStep));

function stepTradingDay(delta) {
  const curDay = DATA.c5m[asOf5mIdx].ts.slice(0, 10);
  if (delta > 0) {
    let targetIdx = -1;
    let nextDay = null;
    for (let i = asOf5mIdx + 1; i < DATA.c5m.length; i++) {
      const d = DATA.c5m[i].ts.slice(0, 10);
      if (d !== curDay) {
        if (nextDay === null) nextDay = d;
        if (d === nextDay) targetIdx = i;
        else break;
      }
    }
    if (targetIdx >= 0) {
      setAsOf(targetIdx);
      jumpToTimestampOnly(DATA.c5m[targetIdx].t);
    }
  } else {
    let targetIdx = -1;
    for (let i = asOf5mIdx - 1; i >= 0; i--) {
      const d = DATA.c5m[i].ts.slice(0, 10);
      if (d !== curDay) {
        targetIdx = i;
        break;
      }
    }
    if (targetIdx >= 0) {
      setAsOf(targetIdx);
      jumpToTimestampOnly(DATA.c5m[targetIdx].t);
    }
  }
}

function jumpToTimestampOnly(targetTs) {
  const bars = getActiveBars();
  let bIdx = 0;
  for (let i = 0; i < bars.length; i++) {
    if (bars[i].t <= targetTs) bIdx = i;
    else break;
  }
  viewStart = Math.max(0, bIdx - Math.floor(viewCount * 0.75));
  autoY = true;
  draw();
}

const focusTradeChk = document.getElementById("focusTradeChk");

function find5mIdxAtOrBefore(targetTs) {
  let lo = 0, hi = DATA.c5m.length - 1, best = 0;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (DATA.c5m[mid].t <= targetTs) { best = mid; lo = mid + 1; }
    else { hi = mid - 1; }
  }
  return best;
}

function findDayStart5mIdx(refTs) {
  const refIdx = find5mIdxAtOrBefore(refTs);
  const dStr = DATA.c5m[refIdx].ts.slice(0, 10);
  let startIdx = refIdx;
  for (let i = refIdx - 1; i >= 0; i--) {
    if (DATA.c5m[i].ts.slice(0, 10) === dStr) startIdx = i;
    else break;
  }
  return startIdx;
}

function findDayEnd5mIdx(refTs) {
  const refIdx = find5mIdxAtOrBefore(refTs);
  const dStr = DATA.c5m[refIdx].ts.slice(0, 10);
  let endIdx = refIdx;
  for (let i = refIdx + 1; i < DATA.c5m.length; i++) {
    if (DATA.c5m[i].ts.slice(0, 10) === dStr) endIdx = i;
    else break;
  }
  return endIdx;
}

function applyTradeFocusView() {
  const refTs = selectedSigRevTs !== null ? selectedSigRevTs : ((_deepTs !== null && !isNaN(_deepTs)) ? _deepTs : DATA.c5m[asOf5mIdx].t);
  if (focusTradeChk.checked) {
    const endIdx = (_deepOutTs !== null && !isNaN(_deepOutTs) && refTs === _deepTs)
      ? find5mIdxAtOrBefore(_deepOutTs)
      : findDayEnd5mIdx(refTs);
    setAsOf(endIdx);
    const bars = getActiveBars();
    let bIdx = 0;
    for (let i = 0; i < bars.length; i++) {
      if (bars[i].t <= refTs) bIdx = i;
      else break;
    }
    const focusBars = currentTF === "c5m" ? 45 : (currentTF === "c30m" ? 30 : 20);
    viewCount = Math.min(bars.length, focusBars);
    viewStart = Math.max(0, Math.min(bars.length - viewCount, bIdx - Math.floor(viewCount * 0.25)));
    autoY = true;
    draw();
  } else {
    fitView();
    if (_deepTs !== null && !isNaN(_deepTs) && refTs === _deepTs) {
      jumpToSignal(_deepTs);
      if (_deepOutTs !== null && !isNaN(_deepOutTs)) {
        selectedSigRevTs = _deepTs;
        setAsOf(find5mIdxAtOrBefore(_deepOutTs));
      }
    } else if (selectedSigRevTs !== null) {
      jumpToSignal(selectedSigRevTs);
    }
  }
}

focusTradeChk.addEventListener("change", applyTradeFocusView);

document.getElementById("prevDayBtn").addEventListener("click", () => stepTradingDay(-1));
document.getElementById("nextDayBtn").addEventListener("click", () => stepTradingDay(1));

const tradeNavRow = document.getElementById("tradeNavRow");
if ((DATA.ttfSignals || []).length > 0) {
  tradeNavRow.style.display = "flex";
}
function stepTrade(delta) {
  const sigs = DATA.ttfSignals || [];
  if (!sigs.length) return;
  const refTs = selectedSigRevTs !== null ? selectedSigRevTs : DATA.c5m[asOf5mIdx].t;
  let target = null;
  if (delta < 0) {
    for (let i = sigs.length - 1; i >= 0; i--) {
      if (sigs[i].tRev < refTs) { target = sigs[i]; break; }
    }
    if (!target && selectedSigRevTs === null) target = sigs[sigs.length - 1];
  } else {
    for (let i = 0; i < sigs.length; i++) {
      if (sigs[i].tRev > refTs) { target = sigs[i]; break; }
    }
    if (!target && selectedSigRevTs === null) target = sigs[0];
  }
  if (target) {
    jumpToSignal(target.tRev);
    if (focusTradeChk.checked) applyTradeFocusView();
  }
}
document.getElementById("prevTradeBtn").addEventListener("click", () => stepTrade(-1));
document.getElementById("nextTradeBtn").addEventListener("click", () => stepTrade(1));

replaySlider.addEventListener("input", (e) => {
  setAsOf(parseInt(e.target.value, 10));
});

playBtn.addEventListener("click", () => {
  if (playTimer !== null) {
    clearInterval(playTimer);
    playTimer = null;
    playBtn.textContent = "Play";
    return;
  }
  playBtn.textContent = "Pause";
  playTimer = setInterval(() => {
    if (asOf5mIdx >= DATA.c5m.length - 1) {
      clearInterval(playTimer);
      playTimer = null;
      playBtn.textContent = "Play";
      return;
    }
    setAsOf(Math.min(DATA.c5m.length - 1, asOf5mIdx + replayStep));
  }, 120);
});

window.addEventListener("keydown", (e) => {
  if (document.activeElement && ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) return;
  if (e.key === "Escape" && drawYLineMode) {
    drawYLineMode = false;
    updateDrawYLineBtn();
    draw();
    return;
  }
  if (e.key === "ArrowLeft") setAsOf(asOf5mIdx - replayStep);
  else if (e.key === "ArrowRight") setAsOf(asOf5mIdx + replayStep);
});

const drawYLineBtn = document.getElementById("drawYLineBtn");
const showUserLinesChk = document.getElementById("showUserLinesChk");
const snapUserLineChk = document.getElementById("snapUserLineChk");
const clearUserLinesBtn = document.getElementById("clearUserLinesBtn");
const userLinesList = document.getElementById("userLinesList");
const userLinesCount = document.getElementById("userLinesCount");
const _userHLinesKey = "bof_user_hlines_" + DATA.symbol;
let drawYLineMode = false;
let userHLines = [];

try {
  const _rawLines = localStorage.getItem(_userHLinesKey);
  if (_rawLines) {
    const _parsed = JSON.parse(_rawLines);
    if (Array.isArray(_parsed)) userHLines = _parsed;
  }
} catch (_) {}

if (showUserLinesChk) {
  const _savedShow = localStorage.getItem("bof_show_user_hlines");
  if (_savedShow === "0") showUserLinesChk.checked = false;
  showUserLinesChk.addEventListener("change", () => {
    localStorage.setItem("bof_show_user_hlines", showUserLinesChk.checked ? "1" : "0");
    draw();
  });
}
if (snapUserLineChk) {
  const _savedSnap = localStorage.getItem("bof_snap_user_hlines");
  if (_savedSnap === "0") snapUserLineChk.checked = false;
  snapUserLineChk.addEventListener("change", () => {
    localStorage.setItem("bof_snap_user_hlines", snapUserLineChk.checked ? "1" : "0");
    draw();
  });
}

function _saveUserHLines() {
  try {
    localStorage.setItem(_userHLinesKey, JSON.stringify(userHLines));
  } catch (_) {}
}

function updateDrawYLineBtn() {
  if (!drawYLineBtn) return;
  if (drawYLineMode) {
    drawYLineBtn.style.background = "#ffeb3b";
    drawYLineBtn.style.color = "#131722";
    drawYLineBtn.style.borderColor = "#ffeb3b";
    drawYLineBtn.style.fontWeight = "700";
    drawYLineBtn.textContent = "Drawing Line (Esc)";
    canvas.style.cursor = "crosshair";
  } else {
    drawYLineBtn.style.background = "";
    drawYLineBtn.style.color = "";
    drawYLineBtn.style.borderColor = "";
    drawYLineBtn.style.fontWeight = "";
    drawYLineBtn.textContent = "+ Yellow Line";
    canvas.style.cursor = "";
  }
}

function computeUserLinePrice(cx, cy, bars, barStep, plotH, minP, maxP) {
  if (!bars || bars.length === 0 || plotH <= 0 || maxP <= minP) return null;
  const rawPrice = maxP - ((cy - PAD.top) / plotH) * (maxP - minP);
  const idx = Math.max(0, Math.min(bars.length - 1, Math.round((cx - PAD.left) / barStep + viewStart - 0.5)));
  const hb = bars[idx];
  if (snapUserLineChk && snapUserLineChk.checked && hb) {
    const dH = Math.abs(hb.h - rawPrice);
    const dL = Math.abs(hb.l - rawPrice);
    return dH <= dL ? { price: hb.h, tag: "H", ts: hb.t } : { price: hb.l, tag: "L", ts: hb.t };
  }
  return { price: rawPrice, tag: "", ts: hb ? hb.t : null };
}

function renderUserHLinesList() {
  if (!userLinesList || !userLinesCount) return;
  userLinesCount.textContent = String(userHLines.length);
  if (userHLines.length === 0) {
    userLinesList.innerHTML = `<div style="color:var(--muted);font-size:10.5px;">Click <strong>+ Yellow Line</strong>, then click a candle top/bottom.</div>`;
    return;
  }
  userLinesList.innerHTML = userHLines.map((ln, idx) => {
    const col = ln.tag === "H" ? "#00e5ff" : "#ffeb3b";
    return `
    <div style="display:flex;align-items:center;gap:6px;background:#131722;border:1px solid #2b2f3a;border-radius:4px;padding:3px 6px;">
      <span style="display:inline-block;width:10px;height:3px;background:${col};border-radius:1px;"></span>
      <span style="font-weight:600;color:${col};">${Number(ln.price).toFixed(2)}</span>
      <span style="color:var(--muted);font-size:10px;">${ln.tag || "px"}</span>
      <button type="button" data-del-hline="${idx}" title="Delete line" style="margin-left:auto;background:none;border:none;color:#ff8a80;cursor:pointer;font-size:13px;line-height:1;padding:0 3px;">&times;</button>
    </div>
  `;
  }).join("");
  userLinesList.querySelectorAll("[data-del-hline]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const i = parseInt(btn.getAttribute("data-del-hline"), 10);
      if (!isNaN(i) && i >= 0 && i < userHLines.length) {
        userHLines.splice(i, 1);
        _saveUserHLines();
        renderUserHLinesList();
        draw();
      }
    });
  });
}

if (drawYLineBtn) {
  drawYLineBtn.addEventListener("click", () => {
    drawYLineMode = !drawYLineMode;
    updateDrawYLineBtn();
    draw();
  });
}
if (clearUserLinesBtn) {
  clearUserLinesBtn.addEventListener("click", () => {
    if (userHLines.length === 0) return;
    userHLines = [];
    _saveUserHLines();
    renderUserHLinesList();
    draw();
  });
}
renderUserHLinesList();

window.addEventListener("resize", resizeCanvas);
updateSidebar();
fitView();
resizeCanvas();
const startDayOpenChk = document.getElementById("startDayOpenChk");
const _urlStartOpen = _urlParams.get("start_open");
if (startDayOpenChk) {
  if (_urlStartOpen === "1") startDayOpenChk.checked = true;
  else if (_urlStartOpen === "0") startDayOpenChk.checked = false;
  else {
    const _savedOpen = localStorage.getItem("bof_start_0915");
    if (_savedOpen === "0") startDayOpenChk.checked = false;
    else startDayOpenChk.checked = true;
  }
  startDayOpenChk.addEventListener("change", () => {
    localStorage.setItem("bof_start_0915", startDayOpenChk.checked ? "1" : "0");
    if (_deepTs !== null && !isNaN(_deepTs)) {
      if (startDayOpenChk.checked) {
        const openIdx = findDayStart5mIdx(_deepTs);
        selectedSigRevTs = null;
        setAsOf(openIdx);
        jumpToTimestampOnly(DATA.c5m[openIdx].t);
      } else {
        jumpToSignal(_deepTs);
        selectedSigRevTs = _deepTs;
      }
    }
  });
}

if (_deepTs !== null && !isNaN(_deepTs)) {
  if (startDayOpenChk && startDayOpenChk.checked) {
    const openIdx = findDayStart5mIdx(_deepTs);
    selectedSigRevTs = null;
    setAsOf(openIdx);
    jumpToTimestampOnly(DATA.c5m[openIdx].t);
  } else {
    jumpToSignal(_deepTs);
    selectedSigRevTs = _deepTs;
  }
}
</script>
</body>
</html>
"""
