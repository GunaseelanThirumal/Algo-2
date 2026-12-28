"""Lightweight Live Log & Paper Trading Monitor Dashboard (http://<EC2_EIP>:5000/)."""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
ROOT = Path(__file__).resolve().parents[2]
STATE_DIR = ROOT / "output" / "live_paper"

HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>BOF 30m Live Paper Monitor</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background:#0d1117; color:#e6edf3; margin:0; padding:16px; }
  .hdr { display:flex; flex-wrap:wrap; gap:10px; align-items:center; justify-content:space-between; margin-bottom:12px; }
  h1 { font-size:18px; margin:0; }
  .cards { display:grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap:10px; margin-bottom:12px; }
  .card { background:#161b22; border:1px solid #30363d; border-radius:8px; padding:10px 12px; }
  .lbl { font-size:11px; color:#8b949e; text-transform:uppercase; }
  .val { font-size:17px; font-weight:700; margin-top:3px; }
  .ok { color:#3fb950; } .warn { color:#d29922; } .err { color:#f85149; }
  .bar { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-bottom:10px; }
  .btn { background:#21262d; color:#c9d1d9; border:1px solid #30363d; padding:5px 11px; border-radius:6px; cursor:pointer; font-size:12px; font-weight:600; }
  .btn.active { background:#1f6feb; border-color:#1f6feb; color:#fff; }
  #term { background:#010409; border:1px solid #30363d; border-radius:8px; padding:12px; height:430px; overflow-y:auto; font-family:Consolas, monospace; font-size:12px; line-height:1.45; white-space:pre-wrap; }
  .tbl-wrap { background:#161b22; border:1px solid #30363d; border-radius:8px; padding:10px; margin-top:12px; overflow-x:auto; }
  table { width:100%; border-collapse:collapse; font-size:12px; }
  th, td { padding:6px 8px; border-bottom:1px solid #21262d; text-align:left; }
  th { color:#8b949e; }
</style>
</head>
<body>
  <div class="hdr">
    <h1>BOF 30m VRZ Kite Paper Monitor <span id="svcBadge" style="font-size:13px;"></span></h1>
    <div style="font-size:12px;color:#8b949e;" id="clockTxt"></div>
  </div>
  <div class="cards" id="cards"></div>
  <div class="bar">
    <button class="btn active" onclick="setCat('ALL', this)">All Logs</button>
    <button class="btn" onclick="setCat('TRADE', this)">Band / Entries / Exits</button>
    <button class="btn" onclick="setCat('KITE', this)">Kite / WS / Charges</button>
    <button class="btn" onclick="setCat('ERR', this)">Errors</button>
    <label style="font-size:12px;margin-left:auto;"><input type="checkbox" id="autoScr" checked /> Auto-scroll</label>
    <button class="btn" onclick="refresh()">Refresh Now</button>
  </div>
  <div id="term">Loading logs...</div>
  <div class="tbl-wrap">
    <h3 style="margin:0 0 8px;font-size:14px;">Recent Paper Trades</h3>
    <table>
      <thead><tr><th>Date</th><th>Symbol</th><th>Side</th><th>In</th><th>Out</th><th>Entry</th><th>SL</th><th>Target</th><th>Exit</th><th>Max/Min %</th><th>Outcome</th><th>Net PnL</th></tr></thead>
      <tbody id="tbody"></tbody>
    </table>
  </div>
<script>
let cat = 'ALL';
function setCat(c, el) {
  cat = c;
  document.querySelectorAll('.bar .btn').forEach(b => b.classList.remove('active'));
  if (el) el.classList.add('active');
  refresh();
}
function matchCat(line) {
  if (cat === 'ALL') return true;
  if (cat === 'TRADE') return /BAND WATCH|TICK ENTRY|PAPER ENTRY|PAPER EXIT/.test(line);
  if (cat === 'KITE') return /KiteWS|KiteBackfill|KiteCharges|KiteWarmup|S3|Email/.test(line);
  if (cat === 'ERR') return /Error|Exception|Traceback|FAIL|403|429/i.test(line);
  return true;
}
async function refresh() {
  try {
    const r = await fetch('/api/status?lines=250');
    const d = await r.json();
    document.getElementById('clockTxt').textContent = 'Updated: ' + d.now_ist;
    const sb = document.getElementById('svcBadge');
    sb.textContent = '[' + d.service_status.toUpperCase() + ']';
    sb.className = d.service_status === 'active' ? 'ok' : 'warn';
    document.getElementById('cards').innerHTML = `
      <div class="card"><div class="lbl">Active Equity</div><div class="val">Rs.${Number(d.equity).toLocaleString('en-IN')}</div></div>
      <div class="card"><div class="lbl">Universe</div><div class="val">${d.universe_count} Stocks</div></div>
      <div class="card"><div class="lbl">5m Cache</div><div class="val">${d.cache_count} Files</div></div>
      <div class="card"><div class="lbl">RAM / Disk</div><div class="val">${d.mem_info}</div></div>`;
    const term = document.getElementById('term');
    term.textContent = d.log_lines.filter(matchCat).join('\\n') || '(No matching log lines yet)';
    if (document.getElementById('autoScr').checked) term.scrollTop = term.scrollHeight;
    document.getElementById('tbody').innerHTML = d.trades.slice(-25).reverse().map(t => {
      const cls = Number(t.net) >= 0 ? 'ok' : 'err';
      return `<tr><td>${t.date}</td><td><b>${t.symbol}</b></td><td>${t.side}</td><td>${t.in_time}</td><td>${t.out_time}</td><td>${t.entry}</td><td>${t.sl}</td><td>${t.tgt}</td><td>${t.exit_px}</td><td>${t.max_fav_pct}% / ${t.min_adv_pct}%</td><td>${t.outcome}</td><td class="${cls}"><b>Rs.${t.net}</b></td></tr>`;
    }).join('') || '<tr><td colspan="12" style="color:#8b949e;">No paper trades recorded yet.</td></tr>';
  } catch (e) {}
}
refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>"""


def _read_tail(path: Path, n: int) -> list[str]:
    if not path.exists():
        return []
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return [l.rstrip("\r\n") for l in deque(fh, maxlen=n)]


def _get_status(lines_n: int = 250) -> dict:
    st_p = STATE_DIR / "paper_state.json"
    eq = 100000.0
    if st_p.exists():
        try:
            eq = float(json.loads(st_p.read_text(encoding="utf-8")).get("equity", 100000.0))
        except Exception:
            pass
    uni_p = STATE_DIR / "fno_universe_latest.json"
    uni_cnt = 0
    if uni_p.exists():
        try:
            uni_cnt = int(json.loads(uni_p.read_text(encoding="utf-8")).get("count", 0))
        except Exception:
            pass
    cache_cnt = len(list((STATE_DIR / "cache_5m").glob("*.parquet"))) if (STATE_DIR / "cache_5m").exists() else 0

    svc = "unknown"
    mem_info = "-"
    try:
        svc = subprocess.check_output(["systemctl", "is-active", "bof-kite-paper.service"], text=True, timeout=2).strip()
    except Exception:
        svc = "inactive"
    try:
        mem_out = subprocess.check_output(["free", "-m"], text=True, timeout=2).splitlines()[1].split()
        mem_info = f"{mem_out[2]}/{mem_out[1]} MB"
    except Exception:
        pass

    trades: list[dict] = []
    csv_p = STATE_DIR / "paper_trades.csv"
    if csv_p.exists():
        try:
            with open(csv_p, newline="", encoding="utf-8") as fh:
                trades = list(csv.DictReader(fh))
        except Exception:
            pass

    return {
        "now_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "service_status": svc,
        "equity": eq,
        "universe_count": uni_cnt,
        "cache_count": cache_cnt,
        "mem_info": mem_info,
        "log_lines": _read_tail(STATE_DIR / "service.log", lines_n),
        "trades": trades,
    }


def main() -> None:
    p = argparse.ArgumentParser(description="BOF 30m Live Paper Monitor Web Server")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=5000)
    args = p.parse_args()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *a):
            pass

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/api/status":
                qs = parse_qs(u.query)
                n = min(1000, max(20, int(qs.get("lines", ["250"])[0])))
                body = json.dumps(_get_status(n)).encode("utf-8")
                ctype = "application/json"
            else:
                body = HTML_PAGE.encode("utf-8")
                ctype = "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    print(f"BOF Live Monitor listening on http://{args.host}:{args.port}/", flush=True)
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
