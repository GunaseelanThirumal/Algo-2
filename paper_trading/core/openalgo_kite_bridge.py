"""OpenAlgo Kite Connect Integration Bridge (Auth, Fernet DB, Headless TOTP, WebSocket & SMTP).

Reuses credentials, encrypted OpenAlgo SQLite auth storage, and ZerodhaWebSocket
from `C:\\Guna\\Antigravity\\AlgoTrading-OpenAlgo` without any Yahoo Finance dependencies.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import sqlite3
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from dotenv import dotenv_values

KITE_API_BASE = "https://api.kite.trade"


def _totp_rfc6238(secret_b32: str, step: int = 30, digits: int = 6) -> str:
    """Pure-stdlib RFC 6238 TOTP generator (fallback when pyotp is absent)."""
    clean = secret_b32.strip().replace(" ", "").upper()
    pad = (-len(clean)) % 8
    key = base64.b32decode(clean + ("=" * pad), casefold=True)
    counter = int(time.time() // step)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return f"{code:0{digits}d}"


@dataclass(frozen=True)
class SMTPSettings:
    host: str
    port: int
    user: str
    password: str
    sender: str


class OpenAlgoKiteBridge:
    """Handles OpenAlgo `.env`, encrypted `openalgo.db` Kite session tokens, and WebSocket loading."""

    def __init__(
        self,
        openalgo_dir: str | Path = r"C:\Guna\Antigravity\AlgoTrading-OpenAlgo\openalgo",
        env_path: str | Path = r"C:\Guna\Antigravity\AlgoTrading-OpenAlgo\openalgo\.env",
        db_path: str | Path = r"C:\Guna\Antigravity\AlgoTrading-OpenAlgo\openalgo\db\openalgo.db",
        username: str = "Gunaseelan",
    ) -> None:
        self.openalgo_dir = self._resolve_path(openalgo_dir, "/home/ubuntu/AlgoTrading-OpenAlgo/openalgo")
        self.env_path = self._resolve_path(env_path, "/home/ubuntu/AlgoTrading-OpenAlgo/openalgo/.env")
        self.db_path = self._resolve_path(db_path, "/home/ubuntu/AlgoTrading-OpenAlgo/openalgo/db/openalgo.db")
        self.username = username
        self.env = dotenv_values(self.env_path) if self.env_path.exists() else {}

    @staticmethod
    def _resolve_path(primary: str | Path, linux_fallback: str) -> Path:
        p = Path(primary)
        if p.exists():
            return p
        fb = Path(linux_fallback)
        return fb if fb.exists() else p

    def _fernet(self) -> Fernet:
        pepper = (self.env.get("API_KEY_PEPPER") or "").strip()
        if not pepper:
            raise RuntimeError(f"API_KEY_PEPPER not found in {self.env_path}")
        salt_hex = (self.env.get("FERNET_SALT") or "").strip()
        salt = bytes.fromhex(salt_hex) if salt_hex and len(salt_hex) >= 32 else b"openalgo_static_salt"
        kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=100000)
        return Fernet(base64.urlsafe_b64encode(kdf.derive(pepper.encode())))

    def _decrypt_if_needed(self, raw: str | None) -> str:
        if not raw:
            return ""
        s = raw.strip()
        if s.startswith("gAAAAA"):
            return self._fernet().decrypt(s.encode()).decode().strip()
        return s

    def load_smtp_settings(self) -> SMTPSettings:
        host = (self.env.get("SMTP_HOST") or "smtp.gmail.com").strip()
        port = int((self.env.get("SMTP_PORT") or "587").strip())
        user = (self.env.get("SMTP_USER") or "").strip()
        password = (self.env.get("SMTP_PASSWORD") or "").strip()
        sender = user or "bof-paper@algo2.local"
        return SMTPSettings(host=host, port=port, user=user, password=password, sender=sender)

    def read_token_from_db(self) -> tuple[str, str]:
        """Decrypt `(api_key, access_token)` from OpenAlgo SQLite `auth` table."""
        if not self.db_path.exists():
            return "", ""
        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute(
                "SELECT auth FROM auth WHERE name=? OR broker='zerodha' LIMIT 1",
                (self.username,),
            ).fetchone()
        finally:
            conn.close()
        if not row or not row[0]:
            return "", ""
        dec = self._fernet().decrypt(row[0].encode()).decode().strip()
        if ":" in dec:
            ak, at = dec.split(":", 1)
            return ak.strip(), at.strip()
        return (self.env.get("BROKER_API_KEY") or "").strip(), dec

    def save_token_to_db(self, api_key: str, access_token: str) -> None:
        """Persist encrypted `api_key:access_token` back into OpenAlgo SQLite `auth` table."""
        enc = self._fernet().encrypt(f"{api_key}:{access_token}".encode()).decode()
        conn = sqlite3.connect(str(self.db_path))
        try:
            cur = conn.cursor()
            row = cur.execute(
                "SELECT id FROM auth WHERE name=? OR broker='zerodha' LIMIT 1",
                (self.username,),
            ).fetchone()
            if row:
                cur.execute(
                    "UPDATE auth SET auth=?, feed_token=? WHERE id=?",
                    (enc, access_token, row[0]),
                )
            else:
                cur.execute(
                    "INSERT INTO auth (name, broker, auth, feed_token, is_revoked) VALUES (?, 'zerodha', ?, ?, 0)",
                    (self.username, enc, access_token),
                )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def validate_session(api_key: str, access_token: str) -> bool:
        if not api_key or not access_token:
            return False
        try:
            r = requests.get(
                f"{KITE_API_BASE}/user/profile",
                headers={"X-Kite-Version": "3", "Authorization": f"token {api_key}:{access_token}"},
                timeout=10,
            )
            return r.status_code == 200 and r.json().get("status") == "success"
        except Exception:
            return False

    def headless_auto_login(self, retries: int = 3) -> tuple[str, str]:
        """Execute Zerodha headless OAuth + TOTP login matching OpenAlgo `kite_auto_login.py`."""
        api_key = (self.env.get("BROKER_API_KEY") or "").strip()
        api_secret = (self.env.get("BROKER_API_SECRET") or "").strip()
        user_id = (self.env.get("ZERODHA_USER_ID") or "").strip()
        password = self._decrypt_if_needed(self.env.get("ZERODHA_PASSWORD"))
        totp_key = self._decrypt_if_needed(self.env.get("ZERODHA_TOTP_KEY"))

        if not all([api_key, api_secret, user_id, password, totp_key]):
            raise RuntimeError("Missing Kite headless login credentials in OpenAlgo .env")

        for attempt in range(1, retries + 1):
            try:
                sess = requests.Session()
                sess.headers.update({"User-Agent": "Mozilla/5.0", "X-Kite-Version": "3"})
                sess.get(f"https://kite.zerodha.com/connect/login?v=3&api_key={api_key}", timeout=10)

                r1 = sess.post(
                    "https://kite.zerodha.com/api/login",
                    data={"user_id": user_id, "password": password, "type": "user_id"},
                    timeout=10,
                )
                r1.raise_for_status()
                req_id = r1.json().get("data", {}).get("request_id")
                if not req_id:
                    raise RuntimeError("No request_id returned by Kite login")

                totp_val = _totp_rfc6238(totp_key)
                r2 = sess.post(
                    "https://kite.zerodha.com/api/twofa",
                    data={"request_id": req_id, "twofa_value": totp_val, "user_id": user_id, "twofa_type": "totp"},
                    timeout=10,
                )
                r2.raise_for_status()

                redirect_loc = ""
                try:
                    c_resp = sess.get(
                        f"https://kite.zerodha.com/connect/login?v=3&api_key={api_key}&skip_session=true",
                        allow_redirects=True,
                        timeout=10,
                    )
                    for hist in c_resp.history:
                        loc = hist.headers.get("Location", "")
                        if "request_token" in loc:
                            redirect_loc = loc
                            break
                    if not redirect_loc:
                        redirect_loc = c_resp.url
                except requests.exceptions.ConnectionError as ce:
                    redirect_loc = ce.request.url if getattr(ce, "request", None) else str(ce)

                req_token = parse_qs(urlparse(redirect_loc).query).get("request_token", [None])[0]
                if not req_token:
                    raise RuntimeError(f"Could not extract request_token from {redirect_loc}")

                checksum = hashlib.sha256(f"{api_key}{req_token}{api_secret}".encode()).hexdigest()
                t_resp = requests.post(
                    f"{KITE_API_BASE}/session/token",
                    data={"api_key": api_key, "request_token": req_token, "checksum": checksum},
                    headers={"X-Kite-Version": "3"},
                    timeout=10,
                )
                t_resp.raise_for_status()
                access_token = t_resp.json().get("data", {}).get("access_token", "")
                if access_token:
                    self.save_token_to_db(api_key, access_token)
                    return api_key, access_token
            except Exception as exc:
                if attempt == retries:
                    raise RuntimeError(f"Kite headless auto-login failed after {retries} attempts: {exc}") from exc
                time.sleep(2.5)
        raise RuntimeError("Kite headless auto-login failed")

    def ensure_active_credentials(
        self, api_key: str = "", access_token: str = "", auto_login: bool = True
    ) -> tuple[str, str]:
        """Return valid `(api_key, access_token)` from CLI/DB or via headless auto-login."""
        if api_key and access_token and self.validate_session(api_key, access_token):
            return api_key, access_token
        db_key, db_tok = self.read_token_from_db()
        if db_key and db_tok and self.validate_session(db_key, db_tok):
            return db_key, db_tok
        if auto_login:
            return self.headless_auto_login()
        raise RuntimeError("Kite session token is missing/expired and auto_login is disabled.")

    def load_zerodha_websocket_class(self):
        """Load OpenAlgo's `ZerodhaWebSocket` streaming client (with lean shims if OpenAlgo utils/db absent)."""
        import logging
        import threading
        import types

        ws_file = self.openalgo_dir / "broker" / "zerodha" / "streaming" / "zerodha_websocket.py"
        if not ws_file.exists():
            raise FileNotFoundError(f"OpenAlgo ZerodhaWebSocket not found at {ws_file}")
        oa_str = str(self.openalgo_dir)
        if oa_str not in sys.path:
            sys.path.insert(0, oa_str)

        # Provide lean stdlib shims when deployed without full OpenAlgo utils/database packages
        if not (self.openalgo_dir / "utils").exists():
            utils_pkg = types.ModuleType("utils")
            utils_log = types.ModuleType("utils.logging")
            utils_log.get_logger = lambda name: logging.getLogger(name)
            utils_rt = types.ModuleType("utils.runtime")
            utils_rt.original = lambda mod_name: threading if mod_name == "threading" else __import__(mod_name)
            utils_pkg.logging = utils_log
            utils_pkg.runtime = utils_rt
            sys.modules.setdefault("utils", utils_pkg)
            sys.modules.setdefault("utils.logging", utils_log)
            sys.modules.setdefault("utils.runtime", utils_rt)

        if not (self.openalgo_dir / "database").exists():
            db_pkg = types.ModuleType("database")
            auth_db = types.ModuleType("database.auth_db")
            auth_db.get_auth_token = lambda user_id=None, bypass_cache=False: ":".join(self.read_token_from_db())
            db_pkg.auth_db = auth_db
            sys.modules.setdefault("database", db_pkg)
            sys.modules.setdefault("database.auth_db", auth_db)

        spec = importlib.util.spec_from_file_location("openalgo_zerodha_ws", str(ws_file))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return getattr(mod, "ZerodhaWebSocket")
