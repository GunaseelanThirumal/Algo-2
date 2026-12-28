"""AWS S3 Ledger & State Sync for BOF 30m VRZ Strategy (Separate `paper/` and `live/` Folders)."""

from __future__ import annotations

import csv
import json
from datetime import date
from pathlib import Path

import boto3
from botocore.config import Config

DEFAULT_BUCKET = "openalgo-ledger-955259371091"
DEFAULT_PREFIX = "bof_30m_vrz"


def _s3_client(region: str = "ap-south-1"):
    cfg = Config(connect_timeout=5, read_timeout=15, retries={"max_attempts": 3})
    return boto3.client("s3", region_name=region, config=cfg)


def init_s3_strategy_folders(
    bucket: str = DEFAULT_BUCKET,
    strategy_prefix: str = DEFAULT_PREFIX,
    region: str = "ap-south-1",
) -> None:
    """Ensure `bof_30m_vrz/paper/` and `bof_30m_vrz/live/` ledger folders & header CSVs exist in S3."""
    s3 = _s3_client(region)
    header = (
        "symbol,date,bo_time,fail_time,conf_time,side,vrz,entry,sl,tgt,in_time,out_time,"
        "exit_px,qty,outcome,slot_status,skip_reason,r_val,gross,fric,net,rel_mom,"
        "ctrl_ratio,ext_ratio,last_pb,priority_score,tr2,tr5,tr6,trend_label,"
        "b1_high,b1_low,max_fav_pct,min_adv_pct,max_high_pct,min_low_pct\n"
    )
    for sub in ("paper", "live"):
        key = f"{strategy_prefix}/{sub}/ledger.csv"
        try:
            s3.head_object(Bucket=bucket, Key=key)
        except Exception:
            s3.put_object(Bucket=bucket, Key=key, Body=header.encode("utf-8"), ContentType="text/csv")
        s_key = f"{strategy_prefix}/{sub}/state.json"
        try:
            s3.head_object(Bucket=bucket, Key=s_key)
        except Exception:
            init_state = json.dumps({"mode": sub, "equity": 100000.0, "last_date": ""}, indent=2)
            s3.put_object(Bucket=bucket, Key=s_key, Body=init_state.encode("utf-8"), ContentType="application/json")


def hydrate_from_s3(
    state_dir: str | Path,
    mode: str = "paper",
    bucket: str = DEFAULT_BUCKET,
    strategy_prefix: str = DEFAULT_PREFIX,
    region: str = "ap-south-1",
) -> None:
    """Download master `ledger.csv` & `state.json` from S3 if local files are missing (EC2 recycle recovery)."""
    sub = "live" if mode == "live" else "paper"
    local_dir = Path(state_dir)
    local_dir.mkdir(parents=True, exist_ok=True)
    s3 = _s3_client(region)
    for remote_name, local_name in (("ledger.csv", "paper_trades.csv" if sub == "paper" else "live_trades.csv"), ("state.json", "paper_state.json" if sub == "paper" else "live_state.json")):
        lp = local_dir / local_name
        if not lp.exists():
            try:
                s3.download_file(bucket, f"{strategy_prefix}/{sub}/{remote_name}", str(lp))
                print(f"  [S3] Hydrated {local_name} from s3://{bucket}/{strategy_prefix}/{sub}/{remote_name}", flush=True)
            except Exception:
                pass


def sync_to_s3(
    state_dir: str | Path,
    run_date: date,
    mode: str = "paper",
    bucket: str = DEFAULT_BUCKET,
    strategy_prefix: str = DEFAULT_PREFIX,
    region: str = "ap-south-1",
    chart_paths: list[Path] | None = None,
) -> bool:
    """Upload master ledger, state, EOD report, charts, and precalc snapshot to S3."""
    sub = "live" if mode == "live" else "paper"
    local_dir = Path(state_dir)
    d_str = run_date.isoformat()
    s3 = _s3_client(region)

    init_s3_strategy_folders(bucket=bucket, strategy_prefix=strategy_prefix, region=region)
    uploaded = 0

    ledger_local = local_dir / ("paper_trades.csv" if sub == "paper" else "live_trades.csv")
    if ledger_local.exists() and ledger_local.stat().st_size > 0:
        s3.upload_file(str(ledger_local), bucket, f"{strategy_prefix}/{sub}/ledger.csv")
        s3.upload_file(str(ledger_local), bucket, f"{strategy_prefix}/{sub}/daily/{d_str}/ledger.csv")
        uploaded += 1

    state_local = local_dir / ("paper_state.json" if sub == "paper" else "live_state.json")
    if state_local.exists():
        s3.upload_file(str(state_local), bucket, f"{strategy_prefix}/{sub}/state.json")
        uploaded += 1

    for rp in (local_dir / "reports" / f"eod_report_{d_str}.html", local_dir / "reports" / f"eod_report_{d_str}.txt"):
        if rp.exists():
            s3.upload_file(str(rp), bucket, f"{strategy_prefix}/{sub}/daily/{d_str}/{rp.name}")
            uploaded += 1

    for cp in chart_paths or []:
        if cp.exists():
            s3.upload_file(str(cp), bucket, f"{strategy_prefix}/{sub}/daily/{d_str}/charts/{cp.name}")
            uploaded += 1

    for meta_p in (local_dir / f"precalc_levels_{d_str}.json", local_dir / f"fno_universe_{d_str}.json"):
        if meta_p.exists():
            s3.upload_file(str(meta_p), bucket, f"{strategy_prefix}/{sub}/daily/{d_str}/{meta_p.name}")
            uploaded += 1

    print(f"  [S3] Synced {uploaded} file(s) to s3://{bucket}/{strategy_prefix}/{sub}/", flush=True)
    return True


def hydrate_cache_5m_from_s3(
    cache_dir: str | Path,
    bucket: str = DEFAULT_BUCKET,
    strategy_prefix: str = DEFAULT_PREFIX,
    region: str = "ap-south-1",
    min_local_files: int = 50,
) -> int:
    """Download `cache_5m/*.parquet` from S3 if local cache is empty/sparse (e.g., fresh EC2)."""
    cdir = Path(cache_dir)
    cdir30 = cdir.parent / "cache_30m"
    cdir.mkdir(parents=True, exist_ok=True)
    cdir30.mkdir(parents=True, exist_ok=True)
    if len(list(cdir.glob("*.parquet"))) >= min_local_files and len(list(cdir30.glob("*.parquet"))) >= min_local_files:
        return 0
    s3 = _s3_client(region)
    prefix = f"{strategy_prefix}/cache_5m/"
    pkl_lp = cdir.parent / "precalc_states_latest.pkl"
    if not pkl_lp.exists():
        try:
            s3.download_file(bucket, f"{strategy_prefix}/cache_5m/precalc_states_latest.pkl", str(pkl_lp))
            print("  [S3] Hydrated fast boot snapshot precalc_states_latest.pkl", flush=True)
        except Exception:
            pass
    downloaded = 0
    for sub_pfx, target_dir in ((f"{strategy_prefix}/cache_5m/", cdir), (f"{strategy_prefix}/cache_30m/", cdir30)):
        paginator = s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=sub_pfx):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                if not key.endswith(".parquet"):
                    continue
                dst = target_dir / Path(key).name
                if not dst.exists():
                    s3.download_file(bucket, key, str(dst))
                    downloaded += 1
    if downloaded:
        print(f"  [S3] Hydrated {downloaded} cache files from s3://{bucket}/{strategy_prefix}/", flush=True)
    return downloaded


def sync_cache_5m_to_s3(
    cache_dir: str | Path,
    bucket: str = DEFAULT_BUCKET,
    strategy_prefix: str = DEFAULT_PREFIX,
    region: str = "ap-south-1",
) -> int:
    """Upload updated `cache_5m/*.parquet` files to S3 after EOD precalc."""
    cdir = Path(cache_dir)
    if not cdir.exists():
        return 0
    s3 = _s3_client(region)
    uploaded = 0
    for sub_pfx, src_dir in ((f"{strategy_prefix}/cache_5m/", cdir), (f"{strategy_prefix}/cache_30m/", cdir.parent / "cache_30m")):
        if src_dir.exists():
            for fp in sorted(src_dir.glob("*.parquet")):
                s3.upload_file(str(fp), bucket, f"{sub_pfx}{fp.name}")
                uploaded += 1
    pkl_lp = cdir.parent / "precalc_states_latest.pkl"
    if pkl_lp.exists():
        s3.upload_file(str(pkl_lp), bucket, f"{strategy_prefix}/cache_5m/precalc_states_latest.pkl")
        uploaded += 1
    print(f"  [S3] Synced {uploaded} cache files (30m+5m+snapshot) to s3://{bucket}/{strategy_prefix}/", flush=True)
    return uploaded
