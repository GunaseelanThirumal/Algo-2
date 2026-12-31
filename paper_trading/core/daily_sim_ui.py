"""Local Web UI for Daily Strategy Simulator, EC2 Parity Checker & Reusable Tools Hub.

Starts a zero-dependency local HTTP server (`http://127.0.0.1:8780/`) where you can:
1. Run `paper_trading/core/daily_simulator.py` for any single date or date range with
   configurable strategy/execution/sizing parameters and live streaming console output.
2. View generated HTML reports, CSV ledgers, EC2 S3 parity status, and TradingView charts.
3. Launch or run reusable workspace tools (`live_engine/ledger_server.py`,
   `live_engine/run_engine.py`, EC2 S3 ledger viewer, `eod-prep`, and `pytest tests/`).
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import gc
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live_engine.config import LiveEngineConfig
from paper_trading.core.daily_simulator import build_arg_parser, run_simulation

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_PRESET = ROOT / "paper_trading" / "presets" / "pdf_strict_3m_opt_vrz_band_paper.json"
OUT_DIR = ROOT / "output" / "daily_sim"
SAVED_RULES_PATH = OUT_DIR / "saved_rules.json"


def _cfg_to_ui_rule(cfg: LiveEngineConfig, name: str, rule_id: str, compare_ec2: bool = True) -> dict:
    if cfg.pdf_sl_mode == "extreme":
        sl_rule = "extreme"
    elif cfg.sl_anchor == "vrz":
        sl_rule = "vrz_pct"
    else:
        sl_rule = "bo_pct"

    if cfg.target_mode == "swing_prev":
        tgt_ui_mode = "swing_prev"
        tgt_val = cfg.reward_r
    elif cfg.fixed_target_pct > 0:
        tgt_ui_mode = "fixed_pct"
        tgt_val = cfg.fixed_target_pct
    else:
        tgt_ui_mode = "r_mult"
        tgt_val = cfg.reward_r

    return {
        "id": rule_id,
        "name": name,
        "universe_source": cfg.universe_source,
        "side": cfg.side,
        "variant": cfg.variant,
        "vrz_min_pct": round(cfg.entry_vrz_min_pct * 100.0, 4),
        "vrz_max_pct": round(cfg.entry_vrz_max_pct * 100.0, 4),
        "sl_rule": sl_rule,
        "sl_pct": cfg.sl_pct,
        "target_ui_mode": tgt_ui_mode,
        "target_val": tgt_val,
        "swing_min_pct": cfg.target_swing_min_pct,
        "swing_max_pct": cfg.target_swing_max_pct,
        "min_risk_pct": cfg.min_risk_pct,
        "min_breakout_speed": cfg.min_breakout_speed,
        "cutoff_time": cfg.cutoff_time,
        "eod_time": cfg.eod_time,
        "capital": cfg.capital,
        "max_concurrent": cfg.max_concurrent,
        "use_kite_dynamic_leverage": cfg.use_kite_dynamic_leverage,
        "compound_yearly": cfg.compound_yearly,
        "use_kite_charges": True,
        "compare_ec2": compare_ec2,
    }


def _load_all_presets() -> list[dict]:
    live_cfg = LiveEngineConfig.from_json(DEFAULT_PRESET)
    presets = [
        _cfg_to_ui_rule(live_cfg, "Live Strategy (EC2 Paper — 3M Opt 3R + 0.1%-0.2% VRZ)", "live_ec2", compare_ec2=True),
        {
            **_cfg_to_ui_rule(live_cfg, "VRZ Line + 0.50% Fixed SL (SHORT, 3R)", "vrz_sl_05pct", compare_ec2=False),
            "sl_rule": "vrz_pct",
            "sl_pct": 0.50,
        },
        {
            **_cfg_to_ui_rule(live_cfg, "All-Sides Fixed 3.0% Target (15:00 Cutoff)", "all_fixed_3pct", compare_ec2=False),
            "side": "ALL",
            "target_ui_mode": "fixed_pct",
            "target_val": 3.0,
            "cutoff_time": "15:00",
        },
        {
            **_cfg_to_ui_rule(live_cfg, "All-Sides Previous 5m Swing Target (0.7%-4.0%)", "all_swing_prev", compare_ec2=False),
            "side": "ALL",
            "target_ui_mode": "swing_prev",
            "swing_min_pct": 0.7,
            "swing_max_pct": 4.0,
            "cutoff_time": "15:00",
        },
    ]
    if SAVED_RULES_PATH.exists():
        try:
            custom = json.loads(SAVED_RULES_PATH.read_text(encoding="utf-8"))
            if isinstance(custom, list):
                presets.extend(custom)
        except Exception:
            pass
    return presets


class TaskRunnerState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.running: bool = False
        self.task_name: str = ""
        self.started_at: str = ""
        self.exit_code: int | None = None
        self.logs: deque[str] = deque(maxlen=1500)
        self.ledger_proc: subprocess.Popen | None = None
        self.ram_cache: dict = {}

    def _ram_summary(self) -> dict:
        key = self.ram_cache.get("key")
        if not key:
            return {"held": False, "label": "RAM: Empty", "est_mb": 0.0}
        warm_bars = sum(len(v[0]) + len(v[1]) for v in self.ram_cache.get("warmup", {}).values())
        m1_bars = sum(len(t[3]) for t in self.ram_cache.get("ticks", []))
        est_mb = round((warm_bars + m1_bars) * 160 / (1024 * 1024), 1)
        return {
            "held": True,
            "label": f"RAM: Holding {key[0]}..{key[1]} ({len(key[-1])} stocks, {m1_bars:,} 1m bars, ~{est_mb} MB)",
            "est_mb": est_mb,
        }

    def release_ram(self) -> dict:
        with self.lock:
            if self.running:
                return {"ok": False, "msg": "Cannot release RAM while a simulation is running."}
            self.ram_cache.clear()
        gc.collect()
        return {"ok": True, "msg": "RAM released."}

    def start_inprocess_sim(self, cli_args: list[str]) -> tuple[bool, str]:
        with self.lock:
            if self.running and self.proc is not None and self.proc.poll() is None:
                return False, f"Job '{self.task_name}' is already running."
            if self.running:
                return False, f"Job '{self.task_name}' is already running."
            self.running = True
            self.proc = None
            self.task_name = "Daily Simulator (RAM)"
            self.started_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
            self.exit_code = None
            self.logs.clear()
            self.logs.append(f"$ python paper_trading/core/daily_simulator.py {' '.join(cli_args)}  [Keep in RAM]")

        ui_state = self

        class _LogStream(io.TextIOBase):
            def __init__(self) -> None:
                self._buf = ""

            def write(self, s: str) -> int:
                self._buf += s
                while "\n" in self._buf:
                    line, self._buf = self._buf.split("\n", 1)
                    with ui_state.lock:
                        ui_state.logs.append(line.rstrip("\r"))
                return len(s)

            def flush(self) -> None:
                if self._buf:
                    with ui_state.lock:
                        ui_state.logs.append(self._buf.rstrip("\r"))
                    self._buf = ""

        def _worker() -> None:
            stream = _LogStream()
            rc = 0
            try:
                parsed = build_arg_parser().parse_args(cli_args)
                with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
                    run_simulation(parsed, ram_holder=ui_state.ram_cache)
                stream.flush()
            except SystemExit as exc:
                stream.flush()
                rc = int(exc.code) if isinstance(exc.code, int) else 1
                with ui_state.lock:
                    ui_state.logs.append(f"[EXIT] {exc}")
            except Exception as exc:
                stream.flush()
                rc = 1
                with ui_state.lock:
                    ui_state.logs.append(f"[ERROR] {exc}")
            finally:
                with ui_state.lock:
                    ui_state.exit_code = rc
                    ui_state.running = False
                    ui_state.logs.append(f"[DONE] Exit code={rc} | {ui_state._ram_summary()['label']}")

        threading.Thread(target=_worker, daemon=True).start()
        return True, "Started in-process RAM simulation"

    def start_job(self, name: str, cmd: list[str]) -> tuple[bool, str]:
        with self.lock:
            if self.running and self.proc is not None and self.proc.poll() is None:
                return False, f"Job '{self.task_name}' is already running."
            self.running = True
            self.task_name = name
            self.started_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
            self.exit_code = None
            self.logs.clear()
            self.logs.append(f"$ {' '.join(cmd)}")

        def _reader() -> None:
            try:
                env = dict(os.environ)
                env["PYTHONUNBUFFERED"] = "1"
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(ROOT),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=env,
                )
                with self.lock:
                    self.proc = proc
                assert proc.stdout is not None
                for line in proc.stdout:
                    with self.lock:
                        self.logs.append(line.rstrip("\r\n"))
                rc = proc.wait()
                with self.lock:
                    self.exit_code = rc
                    self.running = False
                    self.logs.append(f"[DONE] Exit code={rc}")
            except Exception as exc:
                with self.lock:
                    self.exit_code = -1
                    self.running = False
                    self.logs.append(f"[ERROR] {exc}")

        threading.Thread(target=_reader, daemon=True).start()
        return True, "Started"

    def stop_job(self) -> tuple[bool, str]:
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                self.proc.terminate()
                self.logs.append("[STOPPED] Terminated by user.")
                self.running = False
                return True, "Stopped"
            return False, "No active job."

    def start_ledger_server(self) -> tuple[bool, str]:
        with self.lock:
            if self.ledger_proc is not None and self.ledger_proc.poll() is None:
                return True, "Already running on http://127.0.0.1:8765/"
            self.ledger_proc = subprocess.Popen(
                [sys.executable, "live_engine/ledger_server.py"],
                cwd=str(ROOT),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True, "Started on http://127.0.0.1:8765/"

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "running": self.running,
                "task_name": self.task_name,
                "started_at": self.started_at,
                "exit_code": self.exit_code,
                "logs": list(self.logs),
                "ledger_running": self.ledger_proc is not None and self.ledger_proc.poll() is None,
                "ram": self._ram_summary(),
            }


STATE = TaskRunnerState()


def _validate_exec_name(name: str) -> tuple[bool, str]:
    clean = " ".join(name.strip().split())
    bad = set('<>:"/\\|?*')
    if not clean or any(c in bad for c in clean) or clean in (".", ".."):
        return False, "Please enter a valid Execution Name (no \\ / : * ? \" < > |)."
    if (OUT_DIR / "executions" / clean).exists():
        return False, f"Execution name '{clean}' already exists. Please choose a unique name."
    return True, clean


def _validate_custom_rule_name(name: str) -> tuple[bool, str]:
    clean = " ".join(name.strip().split())
    if not clean:
        return False, "Please enter a custom rule name."
    low = clean.lower()
    if (
        "live strategy" in low
        or "live ec2" in low
        or low in {"live", "ec2", "ec2 paper", "live paper"}
    ):
        return False, "Cannot save using the Live Strategy name. Please enter a different custom name."
    for p in _load_all_presets():
        if " ".join(str(p.get("name", "")).strip().lower().split()) == low:
            return False, f"A rule named '{clean}' already exists. Please choose a new name."
    return True, clean


def _dir_stats(path: Path) -> tuple[int, int]:
    if not path.exists():
        return 0, 0
    files = [p for p in path.rglob("*") if p.is_file()]
    return len(files), sum(p.stat().st_size for p in files)


def _list_sim_artifacts() -> dict:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    items: list[dict] = []
    report_bytes = 0
    report_cnt = 0

    for p in sorted(
        [*OUT_DIR.glob("sim_report_*.html"), *OUT_DIR.glob("sim_trades_*.csv"), *OUT_DIR.glob("ref_backtest_*.csv")],
        key=lambda x: x.stat().st_mtime,
        reverse=True,
    ):
        st = p.stat()
        report_bytes += st.st_size
        report_cnt += 1
        kind = "HTML Report" if p.suffix == ".html" else "Trade CSV"
        items.append({
            "name": p.name,
            "rel_path": p.name,
            "kind": kind,
            "generated_at": datetime.fromtimestamp(st.st_mtime, tz=IST).strftime("%Y-%m-%d %H:%M:%S IST"),
            "size_bytes": st.st_size,
        })

    cdir = OUT_DIR / "charts"
    charts_cnt, charts_bytes = _dir_stats(cdir)
    if cdir.exists():
        for p in sorted(cdir.rglob("*.html"), key=lambda x: x.stat().st_mtime, reverse=True):
            st = p.stat()
            rel = str(p.relative_to(OUT_DIR)).replace("\\", "/")
            items.append({
                "name": p.name,
                "rel_path": rel,
                "kind": "Trade Chart",
                "generated_at": datetime.fromtimestamp(st.st_mtime, tz=IST).strftime("%Y-%m-%d %H:%M:%S IST"),
                "size_bytes": st.st_size,
            })

    executions: list[dict] = []
    exec_root = OUT_DIR / "executions"
    exec_bytes = 0
    if exec_root.exists():
        for edir in sorted((d for d in exec_root.iterdir() if d.is_dir()), key=lambda x: x.stat().st_mtime, reverse=True):
            cnt_e, sz_e = _dir_stats(edir)
            exec_bytes += sz_e
            meta = {}
            mp = edir / "run_meta.json"
            if mp.exists():
                try:
                    meta = json.loads(mp.read_text(encoding="utf-8"))
                except Exception:
                    meta = {}
            cdir_e = edir / "charts"
            ch_list = sorted((str(p.relative_to(OUT_DIR)).replace("\\", "/") for p in cdir_e.rglob("*.html")), reverse=True) if cdir_e.exists() else []
            executions.append({
                "name": edir.name,
                "created_at": meta.get("created_at_ist") or datetime.fromtimestamp(edir.stat().st_mtime, tz=IST).strftime("%Y-%m-%d %H:%M:%S IST"),
                "date_range": f"{meta.get('start_date', '?')} .. {meta.get('end_date', '?')}",
                "taken": meta.get("taken", 0),
                "net": meta.get("net", 0.0),
                "size_bytes": sz_e,
                "has_report": (edir / "sim_report.html").exists(),
                "has_csv": (edir / "sim_trades.csv").exists(),
                "charts": ch_list,
            })

    c1m_cnt, c1m_bytes = _dir_stats(OUT_DIR / "cache_1m")
    c30_cnt, c30_bytes = _dir_stats(OUT_DIR / "cache_30m")
    c5_cnt, c5_bytes = _dir_stats(OUT_DIR / "cache_5m")
    warm_cnt = c30_cnt + c5_cnt
    warm_bytes = c30_bytes + c5_bytes
    total_bytes = report_bytes + charts_bytes + exec_bytes + c1m_bytes + warm_bytes

    return {
        "executions": executions[:100],
        "items": items[:120],
        "usage": {
            "exec_cnt": len(executions),
            "exec_bytes": exec_bytes,
            "reports_cnt": report_cnt,
            "reports_bytes": report_bytes,
            "charts_cnt": charts_cnt,
            "charts_bytes": charts_bytes,
            "cache_1m_cnt": c1m_cnt,
            "cache_1m_bytes": c1m_bytes,
            "cache_warm_cnt": warm_cnt,
            "cache_warm_bytes": warm_bytes,
            "total_bytes": total_bytes,
        },
    }


def _cleanup_artifacts(action: str, rel_path: str = "") -> tuple[bool, str]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    deleted = 0
    if action == "delete_exec":
        target = (OUT_DIR / "executions" / rel_path.strip("/")).resolve()
        exec_root = (OUT_DIR / "executions").resolve()
        if target.parent != exec_root or not target.is_dir():
            return False, "Invalid execution folder."
        cnt, _ = _dir_stats(target)
        shutil.rmtree(target, ignore_errors=True)
        return True, f"Deleted execution '{rel_path}' ({cnt} files)."

    if action == "delete_file":
        target = (OUT_DIR / rel_path.lstrip("/")).resolve()
        if not str(target).startswith(str(OUT_DIR.resolve())) or not target.is_file() or target == SAVED_RULES_PATH.resolve():
            return False, "Invalid or protected file path."
        target.unlink()
        return True, f"Deleted {rel_path}"

    if action in ("clean_reports", "clean_all"):
        for pat in ("sim_report_*.html", "sim_trades_*.csv", "ref_backtest_*.csv"):
            for p in OUT_DIR.glob(pat):
                p.unlink(missing_ok=True)
                deleted += 1
        exec_root = OUT_DIR / "executions"
        if action == "clean_all" and exec_root.exists():
            cnt, _ = _dir_stats(exec_root)
            shutil.rmtree(exec_root, ignore_errors=True)
            deleted += cnt

    if action in ("clean_charts", "clean_all"):
        cdir = OUT_DIR / "charts"
        if cdir.exists():
            cnt, _ = _dir_stats(cdir)
            shutil.rmtree(cdir, ignore_errors=True)
            deleted += cnt

    if action in ("clean_1m", "clean_all_caches", "clean_all"):
        c1m = OUT_DIR / "cache_1m"
        if c1m.exists():
            cnt, _ = _dir_stats(c1m)
            shutil.rmtree(c1m, ignore_errors=True)
            deleted += cnt

    if action in ("clean_all_caches", "clean_all"):
        for sub in ("cache_30m", "cache_5m"):
            sp = OUT_DIR / sub
            if sp.exists():
                cnt, _ = _dir_stats(sp)
                shutil.rmtree(sp, ignore_errors=True)
                deleted += cnt
        for fp in OUT_DIR.glob("fno_universe_*.json"):
            fp.unlink(missing_ok=True)
            deleted += 1

    return True, f"Cleanup '{action}' completed ({deleted} file(s) removed)."


def _fetch_ec2_snapshot(cfg: LiveEngineConfig) -> dict:
    try:
        import boto3
        from botocore.config import Config as BotoConfig

        s3 = boto3.client("s3", region_name="ap-south-1", config=BotoConfig(connect_timeout=5, read_timeout=10, retries={"max_attempts": 2}))
        pfx = f"{cfg.s3_strategy_prefix}/paper"
        state_obj = json.loads(s3.get_object(Bucket=cfg.s3_bucket, Key=f"{pfx}/state.json")["Body"].read().decode("utf-8"))
        ledger_raw = s3.get_object(Bucket=cfg.s3_bucket, Key=f"{pfx}/ledger.csv")["Body"].read().decode("utf-8")
        rows = list(csv.DictReader(io.StringIO(ledger_raw)))
        last_d = state_obj.get("last_date", "")
        eod_txt = ""
        if last_d:
            try:
                eod_txt = s3.get_object(Bucket=cfg.s3_bucket, Key=f"{pfx}/daily/{last_d}/eod_report_{last_d}.txt")["Body"].read().decode("utf-8")
            except Exception:
                pass
        return {"ok": True, "state": state_obj, "trades": rows[-30:], "eod_txt": eod_txt}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


HTML_UI = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>BOF 30m Daily Simulator &amp; Tools Hub</title>
<style>
  :root { --bg:#0b1120; --panel:#111827; --border:#1f2937; --text:#e5e7eb; --muted:#9ca3af; --accent:#2563eb; --ok:#16a34a; --err:#dc2626; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:Segoe UI,system-ui,sans-serif; background:var(--bg); color:var(--text); padding:16px; }
  .wrap { max-width:1360px; margin:0 auto; }
  .hdr { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:10px; margin-bottom:14px; }
  h1 { font-size:20px; margin:0; }
  .tabs { display:flex; gap:8px; margin-bottom:14px; }
  .tab { background:var(--panel); border:1px solid var(--border); color:var(--text); padding:8px 14px; border-radius:8px; cursor:pointer; font-weight:600; font-size:13px; }
  .tab.active { background:var(--accent); border-color:var(--accent); color:#fff; }
  .grid { display:grid; grid-template-columns: 380px 1fr; gap:14px; }
  @media (max-width: 980px) { .grid { grid-template-columns:1fr; } }
  .card { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:14px; margin-bottom:14px; }
  .card h3 { margin:0 0 10px; font-size:14px; color:#f9fafb; border-bottom:1px solid var(--border); padding-bottom:6px; }
  .row { display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-bottom:8px; }
  label { display:block; font-size:11px; color:var(--muted); margin-bottom:3px; }
  input, select { width:100%; background:#030712; color:var(--text); border:1px solid #374151; border-radius:6px; padding:6px 8px; font-size:12px; }
  .chks { display:grid; grid-template-columns:1fr 1fr; gap:6px; margin:8px 0; font-size:12px; }
  .chks label { display:flex; align-items:center; gap:6px; color:var(--text); font-size:12px; margin:0; cursor:pointer; }
  .chks input { width:auto; }
  .btn { background:#1f2937; color:#fff; border:1px solid #374151; border-radius:7px; padding:8px 12px; cursor:pointer; font-size:12px; font-weight:600; text-decoration:none; display:inline-block; }
  .btn.primary { background:var(--accent); border-color:var(--accent); }
  .btn.danger { background:var(--err); border-color:var(--err); }
  .btn.ok { background:var(--ok); border-color:var(--ok); }
  .btn:disabled { opacity:.5; cursor:not-allowed; }
  #console { background:#020617; border:1px solid var(--border); border-radius:8px; padding:10px; height:640px; overflow-y:auto; font-family:Consolas,monospace; font-size:12px; line-height:1.45; white-space:pre-wrap; }
  .usage-grid { display:grid; grid-template-columns:repeat(auto-fit, minmax(180px, 1fr)); gap:10px; margin-bottom:14px; }
  .u-card { background:#030712; border:1px solid var(--border); border-radius:8px; padding:10px 12px; }
  .u-lbl { font-size:11px; color:var(--muted); text-transform:uppercase; }
  .u-val { font-size:16px; font-weight:700; margin-top:4px; }
  table.rep-tbl { width:100%; border-collapse:collapse; font-size:12px; }
  table.rep-tbl th, table.rep-tbl td { border-bottom:1px solid var(--border); padding:7px 8px; text-align:left; }
  table.rep-tbl th { color:var(--muted); }
  table.rep-tbl a { color:#93c5fd; text-decoration:none; }
  table.rep-tbl a:hover { text-decoration:underline; }
  .tool-grid { display:grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap:12px; }
  pre.box { background:#020617; border:1px solid var(--border); border-radius:8px; padding:10px; font-size:12px; overflow-x:auto; white-space:pre-wrap; }
</style></head><body><div class="wrap">
  <div class="hdr">
    <h1>BOF 30m Daily Simulator &amp; Strategy Tools Hub</h1>
    <div style="font-size:12px;color:var(--muted);display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
      <span id="statusBadge">Idle</span>
      <span>|</span>
      <span id="ramBadge" style="color:#9ca3af;">RAM: Empty</span>
      <button class="btn" id="releaseRamBtn" onclick="releaseRam()" style="padding:4px 9px;display:none;">Release RAM</button>
      <a class="btn" href="http://13.206.150.21:5000/" target="_blank">EC2 Live Monitor</a>
    </div>
  </div>
  <div class="tabs">
    <button class="tab active" onclick="showTab('sim', this)">Daily Simulator &amp; EC2 Parity</button>
    <button class="tab" onclick="showTab('reports', this)">Reports &amp; Cleanup</button>
    <button class="tab" onclick="showTab('tools', this)">Reusable Scripts &amp; EC2 S3</button>
  </div>

  <div id="tab-sim">
    <div class="grid">
      <div class="card">
        <h3>Simulation Parameters</h3>
        <div style="margin-bottom:8px;">
          <label>Execution Name (Required &amp; Unique)</label>
          <input id="run_name" placeholder="e.g. dec29_live_check">
          <div id="run_name_err" style="font-size:11px;color:#f87171;margin-top:3px;display:none;"></div>
        </div>
        <div style="margin-bottom:8px;">
          <label>Saved Strategy Rule (Default = Live EC2 Strategy)</label>
          <select id="preset_select" onchange="applySelectedPreset()"></select>
          <div style="display:flex;gap:6px;margin-top:6px;">
            <input id="new_rule_name" placeholder="Custom rule name (not Live Strategy)..." style="flex:1;">
            <button class="btn" type="button" onclick="saveCurrentRule()">Save As New Rule</button>
          </div>
          <div id="rule_save_msg" style="font-size:11px;margin-top:4px;display:none;"></div>
        </div>
        <div class="row">
          <div><label>Date Mode</label>
            <select id="date_mode" onchange="toggleDateMode()">
              <option value="single">Single Date</option>
              <option value="range" selected>Date Range</option>
            </select>
          </div>
          <div><label>Universe</label>
            <select id="universe_source">
              <option value="fno_n100" selected>FnO + Nifty 100</option>
              <option value="fno">FnO Only</option>
              <option value="ec2_s3">EC2 S3 Snapshot</option>
            </select>
          </div>
        </div>
        <div id="single_box" style="display:none;margin-bottom:8px;">
          <label>Date</label><input type="date" id="single_date">
        </div>
        <div id="range_box" class="row">
          <div><label>Start Date</label><input type="date" id="start_date"></div>
          <div><label>End Date</label><input type="date" id="end_date"></div>
        </div>
        <div style="margin-bottom:8px;"><label>Symbols (optional comma-separated, blank = full universe)</label><input id="symbols" placeholder="e.g. YESBANK,HDFCAMC"></div>
        <div class="row">
          <div><label>Side</label><select id="side"><option value="SHORT">SHORT</option><option value="ALL">ALL</option><option value="LONG">LONG</option></select></div>
          <div><label>Variant</label><select id="variant" onchange="updateVariantDesc()"><option value="all">all</option><option value="a2">a2</option><option value="a5">a5</option><option value="a6">a6</option><option value="pdf_regime">pdf_regime</option></select></div>
        </div>
        <div id="variant_desc" style="font-size:11px;color:#93c5fd;background:#030712;border:1px solid #1e3a8a;border-radius:6px;padding:6px 8px;margin-bottom:8px;line-height:1.4;"></div>
        <div class="row">
          <div><label>VRZ Band Min %</label><input type="number" step="0.01" id="vrz_min" value="0.10"></div>
          <div><label>VRZ Band Max %</label><input type="number" step="0.01" id="vrz_max" value="0.20"></div>
        </div>
        <div class="row">
          <div><label>Stop-Loss Rule</label>
            <select id="sl_rule" onchange="updateSlLabel()">
              <option value="extreme">Extreme Candle (Live Default)</option>
              <option value="vrz_pct">VRZ Line + Fixed %</option>
              <option value="bo_pct">Breakout Candle + Fixed %</option>
            </select>
          </div>
          <div><label id="sl_pct_lbl">SL Buffer (%)</label><input type="number" step="0.05" id="sl_pct" value="0.00"></div>
        </div>
        <div class="row">
          <div><label>Target Type (Convertible)</label>
            <select id="target_ui_mode" onchange="updateTargetInputs()">
              <option value="r_mult">Risk Multiple (R)</option>
              <option value="fixed_pct">Fixed Target (%)</option>
              <option value="swing_prev">Previous 5m Swing</option>
            </select>
          </div>
          <div id="tgt_val_box"><label id="tgt_val_lbl">Reward Multiple (R)</label><input type="number" step="0.25" id="target_val" value="3.0"></div>
        </div>
        <div id="swing_box" class="row" style="display:none;">
          <div><label>Swing Target Min %</label><input type="number" step="0.1" id="swing_min_pct" value="0.7"></div>
          <div><label>Swing Target Max %</label><input type="number" step="0.1" id="swing_max_pct" value="4.0"></div>
        </div>
        <div class="row">
          <div><label>Min Risk %</label><input type="number" step="0.05" id="min_risk_pct" value="0.50"></div>
          <div><label>Min Speed (x)</label><input type="number" step="0.1" id="min_breakout_speed" value="0.70"></div>
        </div>
        <div class="row">
          <div><label>Cutoff Time</label><input id="cutoff_time" value="14:00"></div>
          <div><label>EOD Time</label><input id="eod_time" value="15:10"></div>
        </div>
        <div class="row">
          <div><label>Capital (Rs)</label><input type="number" step="1000" id="capital" value="100000"></div>
          <div><label>Max Concurrent</label><input type="number" id="max_concurrent" value="1"></div>
        </div>
        <div style="margin-bottom:8px;">
          <label>Warmup Mode</label>
          <select id="warmup_mode"><option value="30m_5m">30m_5m (90d+7d EC2)</option><option value="full_5m">full_5m (250d)</option></select>
        </div>
        <div class="chks">
          <label><input type="checkbox" id="use_kite_dynamic_leverage" checked> Dynamic Kite Lev</label>
          <label><input type="checkbox" id="compound_yearly" checked> Compound Yearly</label>
          <label><input type="checkbox" id="use_kite_charges" checked> Real Kite Charges</label>
          <label><input type="checkbox" id="compare_ec2" checked> Compare EC2 S3</label>
          <label><input type="checkbox" id="check_consistency"> Backtest Consistency</label>
          <label><input type="checkbox" id="charts"> Generate Charts</label>
          <label><input type="checkbox" id="refresh_1m"> Refresh 1m Cache</label>
          <label><input type="checkbox" id="offline"> Offline Cache Only</label>
          <label><input type="checkbox" id="keep_in_ram" checked> Keep Data in RAM</label>
        </div>
        <div style="display:flex;gap:8px;margin-top:10px;">
          <button class="btn primary" id="runBtn" onclick="runDailySim()" style="flex:1;">Run Daily Simulation</button>
          <button class="btn danger" onclick="stopJob()">Stop</button>
        </div>
      </div>

      <div>
        <div class="card">
          <h3>Live Execution Console</h3>
          <div id="progWrap" style="margin-bottom:8px;display:none;">
            <div style="display:flex;justify-content:space-between;font-size:11px;color:#93c5fd;margin-bottom:4px;">
              <span id="progLabel">0 / 0</span>
              <span id="progPct">0%</span>
            </div>
            <div style="width:100%;height:10px;background:#020617;border:1px solid var(--border);border-radius:6px;overflow:hidden;">
              <div id="progFill" style="height:100%;width:0%;background:linear-gradient(90deg,#2563eb,#16a34a);transition:width 0.3s ease;"></div>
            </div>
          </div>
          <div id="console">Ready. Configure date or range and click "Run Daily Simulation".</div>
        </div>
      </div>
    </div>
  </div>

  <div id="tab-reports" style="display:none;">
    <div class="card">
      <h3>Local Storage Usage (<code>output/daily_sim/</code>) &amp; Cleanup</h3>
      <div class="usage-grid" id="usageGrid"></div>
      <div style="display:flex;flex-wrap:wrap;gap:8px;">
        <button class="btn" onclick="cleanupAction('clean_reports', 'Delete all generated HTML reports & CSVs?')">Clean Reports &amp; CSVs</button>
        <button class="btn" onclick="cleanupAction('clean_charts', 'Delete all generated HTML trade charts?')">Clean Trade Charts</button>
        <button class="btn" onclick="cleanupAction('clean_1m', 'Delete cached 1m day files? (Future runs will re-download missing days from Kite)')">Clean 1m Day Cache</button>
        <button class="btn" onclick="cleanupAction('clean_all_caches', 'Delete ALL cached market data (1m + 30m + 5m)?')">Clean All Market Caches</button>
        <button class="btn danger" onclick="cleanupAction('clean_all', 'Delete ALL reports, charts, and cached market data? (Saved rules are kept)')">Clean Everything</button>
      </div>
    </div>
    <div class="card">
      <h3>Named Executions (<code>output/daily_sim/executions/</code>)</h3>
      <table class="rep-tbl">
        <thead><tr><th>Execution Name</th><th>Date Range</th><th>Taken / Net PnL</th><th>Generated At</th><th>Size</th><th>Actions</th></tr></thead>
        <tbody id="execTableBody"></tbody>
      </table>
    </div>
    <div class="card">
      <h3>Legacy Root Reports, CSVs &amp; Trade Charts</h3>
      <table class="rep-tbl">
        <thead><tr><th>File</th><th>Type</th><th>Generated At</th><th>Size</th><th>Action</th></tr></thead>
        <tbody id="reportsTableBody"></tbody>
      </table>
    </div>
  </div>

  <div id="tab-tools" style="display:none;">
    <div class="tool-grid">
      <div class="card">
        <h3>10Y Micro-Cache Ledger Server</h3>
        <p style="font-size:12px;color:var(--muted);">Starts <code>live_engine/ledger_server.py</code> (port 8765) for 10-year strategy exploration &amp; charts.</p>
        <button class="btn primary" onclick="startLedger()">Start / Open Ledger UI (:8765)</button>
      </div>
      <div class="card">
        <h3>Backtest Engine (<code>live_engine/run_engine.py</code>)</h3>
        <div class="row">
          <div><label>Start Date</label><input type="date" id="bt_start" value="2026-11-01"></div>
          <div><label>End Date</label><input type="date" id="bt_end" value="2026-12-01"></div>
        </div>
        <button class="btn primary" onclick="runTool('backtest')">Run Backtest (Parquet)</button>
      </div>
      <div class="card">
        <h3>EC2 Paper S3 Snapshot &amp; EOD Precalc</h3>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button class="btn ok" onclick="loadEc2Snapshot()">Fetch EC2 S3 Ledger</button>
          <button class="btn" onclick="runTool('eod_prep')">Run Local EOD Precalc</button>
          <button class="btn" onclick="runTool('pytest')">Run Causal Tests (pytest)</button>
        </div>
      </div>
    </div>
    <div class="card">
      <h3>Tool Output / EC2 S3 Snapshot</h3>
      <pre class="box" id="ec2Box">Click "Fetch EC2 S3 Ledger" or run any tool above.</pre>
    </div>
  </div>
</div>

<script>
const todayIso = new Date(Date.now() + 5.5*3600*1000).toISOString().slice(0,10);
const yestIso = new Date(Date.now() + 5.5*3600*1000 - 86400*1000).toISOString().slice(0,10);
document.getElementById('single_date').value = todayIso;
document.getElementById('start_date').value = yestIso;
document.getElementById('end_date').value = todayIso;

function showTab(name, el) {
  document.getElementById('tab-sim').style.display = name === 'sim' ? 'block' : 'none';
  document.getElementById('tab-reports').style.display = name === 'reports' ? 'block' : 'none';
  document.getElementById('tab-tools').style.display = name === 'tools' ? 'block' : 'none';
  document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
  if (el) el.classList.add('active');
  if (name === 'reports') refreshArtifacts();
}
function toggleDateMode() {
  const m = document.getElementById('date_mode').value;
  document.getElementById('single_box').style.display = m === 'single' ? 'block' : 'none';
  document.getElementById('range_box').style.display = m === 'range' ? 'grid' : 'none';
}
function updateSlLabel() {
  const r = document.getElementById('sl_rule').value;
  document.getElementById('sl_pct_lbl').textContent = r === 'vrz_pct' ? 'Fixed SL % from VRZ' : (r === 'bo_pct' ? 'Fixed SL % from BO' : 'Extra SL Buffer (%)');
}
const VARIANT_DESCS = {
  all: 'All Trends (Live Default): No trend filter — allows qualifying trades in Up, Down, or Sideways 5m market structure.',
  a2: 'Trend-Aligned (Fast, 2-Swing): Takes LONG only in an UP trend and SHORT only in a DOWN trend (2-swing 5m structure). Skips Sideways.',
  a5: 'Trend-Aligned (Medium, 5-Swing): Stricter trend filter — requires 5 consecutive 5m swings confirming UP (for LONG) or DOWN (for SHORT).',
  a6: 'Trend-Aligned (Strict, 6-Swing): Strictest trend filter — requires 6 consecutive 5m swings confirming UP (for LONG) or DOWN (for SHORT).',
  pdf_regime: 'Regime-Matched: Takes LONG only in UP trend, SHORT only in DOWN trend, and allows both LONG & SHORT when Sideways (OTHER).'
};
function updateVariantDesc() {
  const v = document.getElementById('variant').value;
  document.getElementById('variant_desc').textContent = VARIANT_DESCS[v] || '';
}
function updateTargetInputs() {
  const tm = document.getElementById('target_ui_mode').value;
  const valBox = document.getElementById('tgt_val_box');
  const swBox = document.getElementById('swing_box');
  const lbl = document.getElementById('tgt_val_lbl');
  if (tm === 'swing_prev') {
    valBox.style.display = 'none';
    swBox.style.display = 'grid';
  } else {
    valBox.style.display = 'block';
    swBox.style.display = 'none';
    lbl.textContent = tm === 'fixed_pct' ? 'Fixed Target Move (%)' : 'Reward Multiple (R)';
  }
}
let PRESETS = [];
async function loadPresets(selectId = 'live_ec2') {
  const r = await fetch('/api/presets');
  const d = await r.json();
  PRESETS = d.presets || [];
  const sel = document.getElementById('preset_select');
  sel.innerHTML = PRESETS.map(p => `<option value="${p.id}">${p.name}</option>`).join('');
  sel.value = PRESETS.some(p => p.id === selectId) ? selectId : (PRESETS[0]?.id || 'live_ec2');
  applySelectedPreset();
}
function applySelectedPreset() {
  const id = document.getElementById('preset_select').value;
  const p = PRESETS.find(x => x.id === id);
  if (!p) return;
  document.getElementById('universe_source').value = p.universe_source || 'fno_n100';
  document.getElementById('side').value = p.side || 'SHORT';
  document.getElementById('variant').value = p.variant || 'all';
  document.getElementById('vrz_min').value = p.vrz_min_pct ?? 0.10;
  document.getElementById('vrz_max').value = p.vrz_max_pct ?? 0.20;
  document.getElementById('sl_rule').value = p.sl_rule || 'extreme';
  document.getElementById('sl_pct').value = p.sl_pct ?? 0.0;
  document.getElementById('target_ui_mode').value = p.target_ui_mode || 'r_mult';
  document.getElementById('target_val').value = p.target_val ?? 3.0;
  document.getElementById('swing_min_pct').value = p.swing_min_pct ?? 0.7;
  document.getElementById('swing_max_pct').value = p.swing_max_pct ?? 4.0;
  document.getElementById('min_risk_pct').value = p.min_risk_pct ?? 0.50;
  document.getElementById('min_breakout_speed').value = p.min_breakout_speed ?? 0.70;
  document.getElementById('cutoff_time').value = p.cutoff_time || '14:00';
  document.getElementById('eod_time').value = p.eod_time || '15:10';
  document.getElementById('capital').value = p.capital ?? 100000;
  document.getElementById('max_concurrent').value = p.max_concurrent ?? 1;
  document.getElementById('use_kite_dynamic_leverage').checked = p.use_kite_dynamic_leverage !== false;
  document.getElementById('compound_yearly').checked = p.compound_yearly !== false;
  document.getElementById('use_kite_charges').checked = p.use_kite_charges !== false;
  document.getElementById('compare_ec2').checked = p.compare_ec2 !== false;
  updateSlLabel();
  updateTargetInputs();
  updateVariantDesc();
}
async function saveCurrentRule() {
  const nameEl = document.getElementById('new_rule_name');
  const msgEl = document.getElementById('rule_save_msg');
  const name = (nameEl.value || '').trim();
  const showMsg = (txt, isErr) => {
    msgEl.textContent = txt;
    msgEl.style.color = isErr ? '#f87171' : '#4ade80';
    msgEl.style.display = 'block';
  };
  if (!name) {
    showMsg('Please enter a custom rule name.', true);
    return;
  }
  const low = name.toLowerCase().replace(/\\s+/g, ' ');
  if (low.includes('live strategy') || low.includes('live ec2') || ['live', 'ec2', 'ec2 paper', 'live paper'].includes(low)) {
    showMsg('Cannot save using the Live Strategy name. Please choose a custom name.', true);
    return;
  }
  const rule = {
    name,
    universe_source: document.getElementById('universe_source').value,
    side: document.getElementById('side').value,
    variant: document.getElementById('variant').value,
    vrz_min_pct: parseFloat(document.getElementById('vrz_min').value),
    vrz_max_pct: parseFloat(document.getElementById('vrz_max').value),
    sl_rule: document.getElementById('sl_rule').value,
    sl_pct: parseFloat(document.getElementById('sl_pct').value),
    target_ui_mode: document.getElementById('target_ui_mode').value,
    target_val: parseFloat(document.getElementById('target_val').value),
    swing_min_pct: parseFloat(document.getElementById('swing_min_pct').value),
    swing_max_pct: parseFloat(document.getElementById('swing_max_pct').value),
    min_risk_pct: parseFloat(document.getElementById('min_risk_pct').value),
    min_breakout_speed: parseFloat(document.getElementById('min_breakout_speed').value),
    cutoff_time: document.getElementById('cutoff_time').value,
    eod_time: document.getElementById('eod_time').value,
    capital: parseFloat(document.getElementById('capital').value),
    max_concurrent: parseInt(document.getElementById('max_concurrent').value, 10),
    use_kite_dynamic_leverage: document.getElementById('use_kite_dynamic_leverage').checked,
    compound_yearly: document.getElementById('compound_yearly').checked,
    use_kite_charges: document.getElementById('use_kite_charges').checked,
    compare_ec2: document.getElementById('compare_ec2').checked,
  };
  const r = await fetch('/api/presets', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(rule) });
  const d = await r.json();
  if (d.ok) {
    nameEl.value = '';
    showMsg(`Saved new rule: "${name}"`, false);
    await loadPresets(d.id);
  } else {
    showMsg(d.msg || 'Could not save rule.', true);
  }
}
async function runDailySim() {
  const runNameEl = document.getElementById('run_name');
  const runErrEl = document.getElementById('run_name_err');
  const runName = (runNameEl.value || '').trim();
  runErrEl.style.display = 'none';
  if (!runName) {
    runErrEl.textContent = 'Please enter a unique Execution Name before running.';
    runErrEl.style.display = 'block';
    return;
  }
  const slRule = document.getElementById('sl_rule').value;
  const pdf_sl_mode = slRule === 'extreme' ? 'extreme' : 'anchor_pct';
  const sl_anchor = slRule === 'vrz_pct' ? 'vrz' : 'bo';
  const tgtModeUi = document.getElementById('target_ui_mode').value;
  const tgtVal = parseFloat(document.getElementById('target_val').value) || 0;
  const target_mode = tgtModeUi === 'swing_prev' ? 'swing_prev' : 'fixed_or_r';
  const fixed_target_pct = tgtModeUi === 'fixed_pct' ? tgtVal : 0.0;
  const reward_r = tgtModeUi === 'r_mult' ? tgtVal : 3.0;
  const payload = {
    run_name: runName,
    date_mode: document.getElementById('date_mode').value,
    single_date: document.getElementById('single_date').value,
    start_date: document.getElementById('start_date').value,
    end_date: document.getElementById('end_date').value,
    universe_source: document.getElementById('universe_source').value,
    symbols: document.getElementById('symbols').value,
    side: document.getElementById('side').value,
    variant: document.getElementById('variant').value,
    vrz_min_pct: parseFloat(document.getElementById('vrz_min').value) / 100.0,
    vrz_max_pct: parseFloat(document.getElementById('vrz_max').value) / 100.0,
    pdf_sl_mode,
    sl_anchor,
    sl_pct: parseFloat(document.getElementById('sl_pct').value) || 0.0,
    target_mode,
    reward_r,
    fixed_target_pct,
    swing_min_pct: parseFloat(document.getElementById('swing_min_pct').value) || 0.7,
    swing_max_pct: parseFloat(document.getElementById('swing_max_pct').value) || 4.0,
    min_risk_pct: parseFloat(document.getElementById('min_risk_pct').value),
    min_breakout_speed: parseFloat(document.getElementById('min_breakout_speed').value),
    cutoff_time: document.getElementById('cutoff_time').value,
    eod_time: document.getElementById('eod_time').value,
    capital: parseFloat(document.getElementById('capital').value),
    max_concurrent: parseInt(document.getElementById('max_concurrent').value, 10),
    warmup_mode: document.getElementById('warmup_mode').value,
    use_kite_dynamic_leverage: document.getElementById('use_kite_dynamic_leverage').checked,
    compound_yearly: document.getElementById('compound_yearly').checked,
    use_kite_charges: document.getElementById('use_kite_charges').checked,
    compare_ec2: document.getElementById('compare_ec2').checked,
    check_consistency: document.getElementById('check_consistency').checked,
    charts: document.getElementById('charts').checked,
    refresh_1m: document.getElementById('refresh_1m').checked,
    offline: document.getElementById('offline').checked,
    keep_in_ram: document.getElementById('keep_in_ram').checked,
  };
  const r = await fetch('/api/run_sim', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload) });
  const d = await r.json();
  if (!d.ok) {
    runErrEl.textContent = d.msg || 'Could not start simulation.';
    runErrEl.style.display = 'block';
  }
  pollStatus();
}
async function runTool(kind) {
  const payload = { kind, bt_start: document.getElementById('bt_start').value, bt_end: document.getElementById('bt_end').value };
  const r = await fetch('/api/run_tool', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload) });
  const d = await r.json();
  if (!d.ok) alert(d.msg);
  else { showTab('sim', document.querySelectorAll('.tab')[0]); pollStatus(); }
}
function updateProgressBar(d) {
  const wrap = document.getElementById('progWrap');
  const lbl = document.getElementById('progLabel');
  const pctEl = document.getElementById('progPct');
  const fill = document.getElementById('progFill');
  const logs = d.logs || [];
  if (!d.running && d.exit_code === null) { wrap.style.display = 'none'; return; }
  wrap.style.display = 'block';
  if (!d.running && d.exit_code === 0) {
    lbl.textContent = `Completed (${d.task_name})`;
    pctEl.textContent = '100%';
    fill.style.width = '100%';
    return;
  }
  let pct = 0, txt = 'Running...';
  for (let i = logs.length - 1; i >= 0; i--) {
    const ln = logs[i];
    const mFrac = ln.match(/(\\d+)\\s*\\/\\s*(\\d+)/);
    const mPct = ln.match(/\\(\\s*(\\d+(?:\\.\\d+)?)%\\)/);
    if (mPct) {
      pct = Math.min(100, Math.max(0, parseFloat(mPct[1])));
      txt = ln.trim();
      break;
    }
    if (mFrac && !ln.includes('http')) {
      const a = parseInt(mFrac[1], 10), b = parseInt(mFrac[2], 10);
      if (b > 0 && a <= b) {
        pct = Math.min(100, Math.round(a / b * 1000) / 10);
        txt = `${a} / ${b} — ${ln.trim()}`;
        break;
      }
    }
  }
  lbl.textContent = txt.slice(0, 90);
  pctEl.textContent = pct.toFixed(1) + '%';
  fill.style.width = pct + '%';
}
async function stopJob() { await fetch('/api/stop', { method:'POST' }); pollStatus(); }
async function releaseRam() {
  const r = await fetch('/api/release_ram', { method:'POST' });
  const d = await r.json();
  if (!d.ok) alert(d.msg);
  pollStatus();
}
async function startLedger() {
  const r = await fetch('/api/start_ledger', { method:'POST' });
  const d = await r.json();
  if (d.ok) window.open('http://127.0.0.1:8765/', '_blank');
  else alert(d.msg);
}
async function loadEc2Snapshot() {
  document.getElementById('ec2Box').textContent = 'Fetching EC2 S3 ledger...';
  const r = await fetch('/api/ec2_s3');
  const d = await r.json();
  if (!d.ok) { document.getElementById('ec2Box').textContent = 'Error: ' + d.error; return; }
  document.getElementById('ec2Box').textContent =
    '=== EC2 state.json ===\\n' + JSON.stringify(d.state, null, 2) +
    '\\n\\n=== Latest EOD Report ===\\n' + (d.eod_txt || '(none)') +
    '\\n\\n=== Recent Ledger Rows ===\\n' + JSON.stringify(d.trades, null, 2);
}
async function pollStatus() {
  try {
    const r = await fetch('/api/status');
    const d = await r.json();
    const sb = document.getElementById('statusBadge');
    sb.textContent = d.running ? ('RUNNING: ' + d.task_name) : (d.exit_code !== null ? ('Last: ' + d.task_name + ' (exit=' + d.exit_code + ')') : 'Idle');
    sb.style.color = d.running ? '#60a5fa' : (d.exit_code === 0 ? '#4ade80' : '#9ca3af');
    document.getElementById('runBtn').disabled = d.running;
    const rb = document.getElementById('ramBadge');
    const rbtn = document.getElementById('releaseRamBtn');
    if (d.ram && d.ram.held) {
      rb.textContent = d.ram.label;
      rb.style.color = '#fbbf24';
      rbtn.style.display = 'inline-block';
      rbtn.disabled = d.running;
    } else {
      rb.textContent = 'RAM: Empty';
      rb.style.color = '#9ca3af';
      rbtn.style.display = 'none';
    }
    const c = document.getElementById('console');
    c.textContent = d.logs.join('\\n') || 'Ready.';
    c.scrollTop = c.scrollHeight;
    updateProgressBar(d);
  } catch (e) {}
}
function fmtBytes(b) {
  if (b < 1024) return b + ' B';
  if (b < 1048576) return (b / 1024).toFixed(1) + ' KB';
  return (b / 1048576).toFixed(2) + ' MB';
}
async function cleanupAction(action, confirmMsg, relPath = '') {
  if (confirmMsg && !confirm(confirmMsg)) return;
  const r = await fetch('/api/cleanup', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({ action, rel_path: relPath }) });
  const d = await r.json();
  if (!d.ok) alert(d.msg);
  refreshArtifacts();
}
async function generateChartsFor(execName) {
  const r = await fetch('/api/generate_charts', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({ exec_name: execName, offline: document.getElementById('offline').checked }) });
  const d = await r.json();
  if (!d.ok) alert(d.msg);
  else { showTab('sim', document.querySelectorAll('.tab')[0]); pollStatus(); }
}
async function refreshArtifacts() {
  try {
    const r = await fetch('/api/artifacts');
    const d = await r.json();
    const u = d.usage || {};
    document.getElementById('usageGrid').innerHTML = `
      <div class="u-card"><div class="u-lbl">Named Executions</div><div class="u-val">${u.exec_cnt || 0} (${fmtBytes(u.exec_bytes || 0)})</div></div>
      <div class="u-card"><div class="u-lbl">Legacy Reports</div><div class="u-val">${u.reports_cnt || 0} files (${fmtBytes(u.reports_bytes || 0)})</div></div>
      <div class="u-card"><div class="u-lbl">1m Day Cache</div><div class="u-val">${u.cache_1m_cnt || 0} files (${fmtBytes(u.cache_1m_bytes || 0)})</div></div>
      <div class="u-card"><div class="u-lbl">30m+5m Warmup Cache</div><div class="u-val">${u.cache_warm_cnt || 0} files (${fmtBytes(u.cache_warm_bytes || 0)})</div></div>
      <div class="u-card"><div class="u-lbl">Total Local Data</div><div class="u-val">${fmtBytes(u.total_bytes || 0)}</div></div>`;
    const erows = (d.executions || []).map(ex => {
      const repLink = ex.has_report ? `<a class="btn" style="padding:3px 7px;font-size:11px;" href="/files/executions/${encodeURIComponent(ex.name)}/sim_report.html" target="_blank">Report</a>` : '';
      const csvLink = ex.has_csv ? `<a class="btn" style="padding:3px 7px;font-size:11px;" href="/files/executions/${encodeURIComponent(ex.name)}/sim_trades.csv" target="_blank">CSV</a>` : '';
      const chBtn = ex.taken > 0 ? `<button class="btn primary" style="padding:3px 7px;font-size:11px;" onclick="generateChartsFor('${ex.name}')">Generate Charts (${ex.charts.length}/${ex.taken})</button>` : '';
      const chLinks = ex.charts.map(cp => `<a href="/files/${cp}" target="_blank" style="margin-right:6px;font-size:11px;">${cp.split('/').pop()}</a>`).join('');
      return `<tr>
        <td><b>${ex.name}</b>${chLinks ? `<div style="margin-top:4px;">${chLinks}</div>` : ''}</td>
        <td>${ex.date_range}</td>
        <td>${ex.taken} | Rs.${Number(ex.net).toLocaleString('en-IN')}</td>
        <td>${ex.created_at}</td>
        <td>${fmtBytes(ex.size_bytes)}</td>
        <td style="display:flex;gap:5px;flex-wrap:wrap;">${repLink}${csvLink}${chBtn}<button class="btn danger" style="padding:3px 7px;font-size:11px;" onclick="cleanupAction('delete_exec', 'Delete execution ${ex.name}?', '${ex.name}')">Delete</button></td>
      </tr>`;
    }).join('');
    document.getElementById('execTableBody').innerHTML = erows || '<tr><td colspan="6" style="text-align:center;color:#6b7280;padding:12px;">No named executions yet.</td></tr>';
    const rows = (d.items || []).map(it => `
      <tr>
        <td><a href="/files/${it.rel_path}" target="_blank">${it.name}</a></td>
        <td>${it.kind}</td>
        <td>${it.generated_at}</td>
        <td>${fmtBytes(it.size_bytes)}</td>
        <td><button class="btn danger" style="padding:3px 8px;font-size:11px;" onclick="cleanupAction('delete_file', 'Delete ${it.name}?', '${it.rel_path}')">Delete</button></td>
      </tr>`).join('');
    document.getElementById('reportsTableBody').innerHTML = rows || '<tr><td colspan="5" style="text-align:center;color:#6b7280;padding:12px;">No generated reports or charts found.</td></tr>';
  } catch (e) {}
}
setInterval(() => { pollStatus(); refreshArtifacts(); }, 1500);
loadPresets('live_ec2');
pollStatus(); refreshArtifacts();
</script>
</body></html>"""


class DailySimUIHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return

    def _send_json(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/":
            body = HTML_UI.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/api/status":
            self._send_json(200, STATE.snapshot())
            return
        if parsed.path == "/api/artifacts":
            self._send_json(200, _list_sim_artifacts())
            return
        if parsed.path == "/api/ec2_s3":
            cfg = LiveEngineConfig.from_json(DEFAULT_PRESET)
            self._send_json(200, _fetch_ec2_snapshot(cfg))
            return
        if parsed.path == "/api/presets":
            self._send_json(200, {"presets": _load_all_presets()})
            return
        if parsed.path.startswith("/files/"):
            rel = parsed.path[len("/files/") :].lstrip("/")
            target = (OUT_DIR / rel).resolve()
            if not str(target).startswith(str(OUT_DIR.resolve())) or not target.is_file():
                self.send_error(404)
                return
            ctype = "text/html; charset=utf-8" if target.suffix == ".html" else "text/csv; charset=utf-8"
            raw = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self.send_error(404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
        body = json.loads(raw) if raw.strip() else {}

        if parsed.path == "/api/stop":
            ok, msg = STATE.stop_job()
            self._send_json(200, {"ok": ok, "msg": msg})
            return
        if parsed.path == "/api/start_ledger":
            ok, msg = STATE.start_ledger_server()
            self._send_json(200, {"ok": ok, "msg": msg})
            return
        if parsed.path == "/api/cleanup":
            ok, msg = _cleanup_artifacts(str(body.get("action", "")), str(body.get("rel_path", "")))
            self._send_json(200, {"ok": ok, "msg": msg})
            return
        if parsed.path == "/api/release_ram":
            self._send_json(200, STATE.release_ram())
            return
        if parsed.path == "/api/presets":
            ok, msg_or_clean = _validate_custom_rule_name(str(body.get("name", "")))
            if not ok:
                self._send_json(400, {"ok": False, "msg": msg_or_clean})
                return
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            existing = []
            if SAVED_RULES_PATH.exists():
                try:
                    existing = json.loads(SAVED_RULES_PATH.read_text(encoding="utf-8"))
                except Exception:
                    existing = []
            rid = f"custom_{int(time.time())}"
            body["id"] = rid
            body["name"] = msg_or_clean
            existing.append(body)
            SAVED_RULES_PATH.write_text(json.dumps(existing, indent=2), encoding="utf-8")
            self._send_json(200, {"ok": True, "id": rid})
            return
        if parsed.path == "/api/generate_charts":
            exec_name = str(body.get("exec_name", "")).strip()
            if not exec_name:
                self._send_json(400, {"ok": False, "msg": "Missing execution name."})
                return
            cmd = [sys.executable, "paper_trading/core/daily_simulator.py", "--generate-charts-for", exec_name]
            if body.get("offline"):
                cmd.append("--offline")
            ok, msg = STATE.start_job(f"Charts: {exec_name}", cmd)
            self._send_json(200, {"ok": ok, "msg": msg})
            return
        if parsed.path == "/api/run_sim":
            ok_name, clean_name_or_err = _validate_exec_name(str(body.get("run_name", "")))
            if not ok_name:
                self._send_json(400, {"ok": False, "msg": clean_name_or_err})
                return
            cli_args: list[str] = ["--run-name", clean_name_or_err]
            if body.get("date_mode") == "single":
                cli_args += ["--date", str(body.get("single_date", ""))]
            else:
                cli_args += ["--start-date", str(body.get("start_date", "")), "--end-date", str(body.get("end_date", ""))]
            cli_args += [
                "--universe-source", str(body.get("universe_source", "fno_n100")),
                "--side", str(body.get("side", "SHORT")),
                "--variant", str(body.get("variant", "all")),
                "--entry-vrz-min-pct", str(body.get("vrz_min_pct", 0.001)),
                "--entry-vrz-max-pct", str(body.get("vrz_max_pct", 0.002)),
                "--pdf-sl-mode", str(body.get("pdf_sl_mode", "extreme")),
                "--sl-anchor", str(body.get("sl_anchor", "bo")),
                "--sl-pct", str(body.get("sl_pct", 0.0)),
                "--target-mode", str(body.get("target_mode", "fixed_or_r")),
                "--reward-r", str(body.get("reward_r", 3.0)),
                "--fixed-target-pct", str(body.get("fixed_target_pct", 0.0)),
                "--target-swing-min-pct", str(body.get("swing_min_pct", 0.7)),
                "--target-swing-max-pct", str(body.get("swing_max_pct", 4.0)),
                "--min-risk-pct", str(body.get("min_risk_pct", 0.5)),
                "--min-breakout-speed", str(body.get("min_breakout_speed", 0.7)),
                "--cutoff-time", str(body.get("cutoff_time", "14:00")),
                "--eod-time", str(body.get("eod_time", "15:10")),
                "--capital", str(body.get("capital", 100000.0)),
                "--max-concurrent", str(body.get("max_concurrent", 1)),
                "--warmup-mode", str(body.get("warmup_mode", "30m_5m")),
            ]
            if str(body.get("symbols", "")).strip():
                cli_args += ["--symbols", str(body["symbols"]).strip()]
            cli_args.append("--use-kite-dynamic-leverage" if body.get("use_kite_dynamic_leverage", True) else "--no-use-kite-dynamic-leverage")
            cli_args.append("--compound-yearly" if body.get("compound_yearly", True) else "--no-compound-yearly")
            cli_args.append("--use-kite-charges" if body.get("use_kite_charges", True) else "--no-use-kite-charges")
            cli_args.append("--compare-ec2" if body.get("compare_ec2", True) else "--no-compare-ec2")
            cli_args.append("--check-backtest-consistency" if body.get("check_consistency", True) else "--no-check-backtest-consistency")
            if body.get("charts"):
                cli_args.append("--charts")
            if body.get("refresh_1m"):
                cli_args.append("--refresh-1m")
            if body.get("offline"):
                cli_args.append("--offline")
            if body.get("keep_in_ram", False):
                ok, msg = STATE.start_inprocess_sim(cli_args)
            else:
                ok, msg = STATE.start_job("Daily Simulator", [sys.executable, "paper_trading/core/daily_simulator.py", *cli_args])
            self._send_json(200, {"ok": ok, "msg": msg})
            return

        if parsed.path == "/api/run_tool":
            kind = body.get("kind")
            if kind == "backtest":
                cmd = [
                    sys.executable, "live_engine/run_engine.py",
                    "--config", "paper_trading/presets/pdf_strict_3m_opt_vrz_band_paper.json",
                    "--start-date", str(body.get("bt_start", "2026-11-01")),
                    "--end-date", str(body.get("bt_end", "2026-12-01")),
                ]
                ok, msg = STATE.start_job("Backtest Engine (run_engine.py)", cmd)
            elif kind == "eod_prep":
                cmd = [sys.executable, "paper_trading/core/run_kite_paper.py", "--task", "eod-prep"]
                ok, msg = STATE.start_job("EOD Precalc", cmd)
            elif kind == "pytest":
                cmd = [sys.executable, "-m", "pytest", "-q", "tests"]
                ok, msg = STATE.start_job("Causal Tests (pytest)", cmd)
            else:
                ok, msg = False, f"Unknown tool: {kind}"
            self._send_json(200, {"ok": ok, "msg": msg})
            return

        self.send_error(404)


def main() -> None:
    p = argparse.ArgumentParser(description="Local Web UI for Daily Simulator & Strategy Tools")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8780)
    p.add_argument("--no-browser", action="store_true", default=False)
    args = p.parse_args()

    srv = ThreadingHTTPServer((args.host, args.port), DailySimUIHandler)
    url = f"http://{args.host}:{args.port}/"
    print(f"[DailySimUI] Listening on {url}", flush=True)
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[DailySimUI] Shutting down...", flush=True)
        srv.server_close()


if __name__ == "__main__":
    main()
