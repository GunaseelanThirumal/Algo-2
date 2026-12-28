"""Launch lean AWS EC2 instance (t3.micro, 12 GB gp3) & deploy BOF 30m Kite Paper Trading."""

from __future__ import annotations

import argparse
import io
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_KEY_PEM = Path(r"C:\Guna\Antigravity\AlgoTrading-OpenAlgo\deploy\openalgo-key.pem")
OPENALGO_ENV = Path(r"C:\Guna\Antigravity\AlgoTrading-OpenAlgo\openalgo\.env")
OPENALGO_DB = Path(r"C:\Guna\Antigravity\AlgoTrading-OpenAlgo\openalgo\db\openalgo.db")
OPENALGO_WS = Path(r"C:\Guna\Antigravity\AlgoTrading-OpenAlgo\openalgo\broker\zerodha\streaming\zerodha_websocket.py")

REGION = "ap-south-1"
KEY_NAME = "openalgo-ec2-key"
SG_ID = "sg-02d3614490921953a"


def get_ubuntu_ami(ec2) -> str:
    resp = ec2.describe_images(
        Filters=[
            {"Name": "name", "Values": ["ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*"]},
            {"Name": "virtualization-type", "Values": ["hvm"]},
            {"Name": "architecture", "Values": ["x86_64"]},
        ],
        Owners=["099720109477"],
    )
    imgs = sorted(resp["Images"], key=lambda x: x["CreationDate"], reverse=True)
    return imgs[0]["ImageId"] if imgs else "ami-00bb6a80f01f03502"


def ensure_elastic_ip(ec2, instance_id: str) -> str:
    """Reuse tagged `BOF30M-Kite-Paper-EIP` Elastic IP (or allocate one) and bind to `instance_id`."""
    addrs = ec2.describe_addresses(Filters=[{"Name": "tag:Name", "Values": ["BOF30M-Kite-Paper-EIP"]}])["Addresses"]
    if addrs:
        alloc_id = addrs[0]["AllocationId"]
        eip = addrs[0]["PublicIp"]
    else:
        alloc = ec2.allocate_address(
            Domain="vpc",
            TagSpecifications=[{"ResourceType": "elastic-ip", "Tags": [{"Key": "Name", "Value": "BOF30M-Kite-Paper-EIP"}]}],
        )
        alloc_id = alloc["AllocationId"]
        eip = alloc["PublicIp"]
    ec2.associate_address(InstanceId=instance_id, AllocationId=alloc_id, AllowReassociation=True)
    print(f"[EIP] Associated permanent Elastic IP {eip} ({alloc_id}) -> {instance_id}", flush=True)
    return eip


def launch_or_reuse_ec2(region: str = REGION, volume_gb: int = 12, instance_type: str = "t3.micro") -> tuple[str, str]:
    ec2 = boto3.client("ec2", region_name=region)
    existing = [
        i
        for r in ec2.describe_instances(Filters=[{"Name": "tag:Name", "Values": ["BOF30M-Kite-Paper"]}])["Reservations"]
        for i in r["Instances"]
        if i["State"]["Name"] in ("running", "stopped", "pending")
    ]
    if existing:
        inst = existing[0]
        iid = inst["InstanceId"]
        if inst["State"]["Name"] == "stopped":
            ec2.start_instances(InstanceIds=[iid])
        ec2.get_waiter("instance_running").wait(InstanceIds=[iid])
        ip = ensure_elastic_ip(ec2, iid)
        print(f"[EC2] Reusing existing instance {iid} ({ip})", flush=True)
        return iid, ip

    ami = get_ubuntu_ami(ec2)
    print(f"[EC2] Launching {instance_type} ({ami}) with {volume_gb} GB gp3 volume...", flush=True)
    res = ec2.run_instances(
        ImageId=ami,
        InstanceType=instance_type,
        MinCount=1,
        MaxCount=1,
        KeyName=KEY_NAME,
        SecurityGroupIds=[SG_ID],
        BlockDeviceMappings=[
            {
                "DeviceName": "/dev/sda1",
                "Ebs": {"VolumeSize": volume_gb, "VolumeType": "gp3", "DeleteOnTermination": True},
            }
        ],
        TagSpecifications=[
            {
                "ResourceType": "instance",
                "Tags": [
                    {"Key": "Name", "Value": "BOF30M-Kite-Paper"},
                    {"Key": "Project", "Value": "Algo-2"},
                ],
            }
        ],
    )
    iid = res["Instances"][0]["InstanceId"]
    ec2.get_waiter("instance_running").wait(InstanceIds=[iid])
    ip = ensure_elastic_ip(ec2, iid)
    print(f"[EC2] Instance {iid} running at {ip}", flush=True)
    return iid, ip


def _ssh(ip: str, key_pem: Path, cmd: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "ssh", "-i", str(key_pem),
            "-o", "StrictHostKeyChecking=no",
            "-o", "ConnectTimeout=10",
            f"ubuntu@{ip}",
            cmd,
        ],
        check=check,
        text=True,
    )


def _scp(ip: str, key_pem: Path, local: Path, remote: str) -> None:
    subprocess.run(
        [
            "scp", "-i", str(key_pem),
            "-o", "StrictHostKeyChecking=no",
            "-o", "ConnectTimeout=10",
            str(local),
            f"ubuntu@{ip}:{remote}",
        ],
        check=True,
    )


def wait_for_ssh(ip: str, key_pem: Path, timeout_sec: int = 180) -> None:
    t0 = time.time()
    while time.time() - t0 < timeout_sec:
        r = _ssh(ip, key_pem, "echo SSH_OK", check=False)
        if r.returncode == 0:
            print("[EC2] SSH ready.", flush=True)
            return
        time.sleep(5)
    raise TimeoutError(f"SSH not reachable on {ip} within {timeout_sec}s")


def build_code_bundle(bundle_path: Path) -> None:
    include_dirs = ["paper_trading", "live_engine", "htf_sr", "ttf_reversal", "bof_trend_pure", "data_loader", "visualizer", "docs"]
    allowed_ext = {".py", ".json", ".md", ".service"}
    with tarfile.open(bundle_path, "w:gz") as tf:
        for d in include_dirs:
            dp = ROOT / d
            if not dp.exists():
                continue
            for fp in dp.rglob("*"):
                if fp.is_dir() or "__pycache__" in fp.parts or ".ipynb_checkpoints" in fp.parts:
                    continue
                if fp.suffix.lower() not in allowed_ext:
                    continue
                tf.add(fp, arcname=str(fp.relative_to(ROOT)))


def build_minimal_auth_db(src_db: Path, dst_db: Path) -> None:
    """Create a tiny (~12 KB) SQLite DB containing only the `auth` table for EC2."""
    import sqlite3
    if dst_db.exists():
        dst_db.unlink()
    s_conn = sqlite3.connect(str(src_db))
    d_conn = sqlite3.connect(str(dst_db))
    try:
        schema = s_conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='auth'").fetchone()
        if schema and schema[0]:
            d_conn.execute(schema[0])
            rows = s_conn.execute("SELECT * FROM auth").fetchall()
            if rows:
                ph = ",".join(["?"] * len(rows[0]))
                d_conn.executemany(f"INSERT INTO auth VALUES ({ph})", rows)
        d_conn.commit()
    finally:
        s_conn.close()
        d_conn.close()


def deploy_to_ec2(ip: str, key_pem: Path) -> None:
    wait_for_ssh(ip, key_pem)
    bundle = ROOT / "output" / "live_paper" / "algo2_deploy.tar.gz"
    auth_db_min = ROOT / "output" / "live_paper" / "openalgo_auth_min.db"
    bundle.parent.mkdir(parents=True, exist_ok=True)
    build_code_bundle(bundle)

    _ssh(
        ip, key_pem,
        "mkdir -p /home/ubuntu/Algo-2 /home/ubuntu/AlgoTrading-OpenAlgo/openalgo/db "
        "/home/ubuntu/AlgoTrading-OpenAlgo/openalgo/broker/zerodha/streaming /home/ubuntu/Algo-2/output/live_paper",
    )
    _scp(ip, key_pem, bundle, "/tmp/algo2_deploy.tar.gz")
    if OPENALGO_ENV.exists():
        _scp(ip, key_pem, OPENALGO_ENV, "/home/ubuntu/AlgoTrading-OpenAlgo/openalgo/.env")
    if OPENALGO_DB.exists():
        build_minimal_auth_db(OPENALGO_DB, auth_db_min)
        _scp(ip, key_pem, auth_db_min, "/home/ubuntu/AlgoTrading-OpenAlgo/openalgo/db/openalgo.db")
        if auth_db_min.exists():
            auth_db_min.unlink()
    if OPENALGO_WS.exists():
        _scp(ip, key_pem, OPENALGO_WS, "/home/ubuntu/AlgoTrading-OpenAlgo/openalgo/broker/zerodha/streaming/zerodha_websocket.py")

    setup_cmd = (
        "set -e; "
        "tar -xzf /tmp/algo2_deploy.tar.gz -C /home/ubuntu/Algo-2 && rm -f /tmp/algo2_deploy.tar.gz; "
        "if [ ! -f /swapfile ]; then sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile; fi; "
        "sudo timedatectl set-timezone Asia/Kolkata || true; "
        "sudo apt-get update -y && sudo apt-get install -y python3-venv python3-pip; "
        "if [ ! -d /home/ubuntu/Algo-2/.venv ]; then python3 -m venv /home/ubuntu/Algo-2/.venv; fi; "
        "/home/ubuntu/Algo-2/.venv/bin/pip install --upgrade pip; "
        "/home/ubuntu/Algo-2/.venv/bin/pip install pandas pyarrow requests websocket-client cryptography python-dotenv boto3; "
        "sudo cp /home/ubuntu/Algo-2/paper_trading/deploy/bof-kite-paper.service /etc/systemd/system/bof-kite-paper.service; "
        "sudo cp /home/ubuntu/Algo-2/paper_trading/deploy/bof-monitor.service /etc/systemd/system/bof-monitor.service; "
        "sudo systemctl daemon-reload && sudo systemctl enable bof-kite-paper.service bof-monitor.service; "
        "echo DEPLOY_DONE"
    )
    _ssh(ip, key_pem, setup_cmd)
    if bundle.exists():
        bundle.unlink()
    print(f"[EC2] Deployment complete on {ip}! Systemd service `bof-kite-paper.service` enabled.", flush=True)


def main() -> None:
    p = argparse.ArgumentParser(description="Provision lean EC2 and deploy BOF 30m Kite Paper Trading")
    p.add_argument("--region", default=REGION)
    p.add_argument("--volume-gb", type=int, default=12)
    p.add_argument("--instance-type", default="t3.micro")
    p.add_argument("--key-pem", default=str(DEFAULT_KEY_PEM))
    args = p.parse_args()

    iid, ip = launch_or_reuse_ec2(region=args.region, volume_gb=args.volume_gb, instance_type=args.instance_type)
    deploy_to_ec2(ip, Path(args.key_pem))
    print(f"[SUMMARY] InstanceId={iid} | PublicIP={ip} | Volume={args.volume_gb}GB gp3", flush=True)


if __name__ == "__main__":
    main()
