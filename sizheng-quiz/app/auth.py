"""Passcode configuration, KDF hashing, sessions, and login rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import sqlite3
import sys
import time
from functools import lru_cache
from pathlib import Path

COOKIE_NAME = "sz_session"

SCRYPT_PARAMS = {"n": 16384, "r": 8, "p": 1, "dklen": 32, "maxmem": 64 * 1024 * 1024}
PBKDF2_PARAMS = {"iterations": 600000, "hash": "sha256", "dklen": 32}

# Precomputed KDF material for the documented built-in default passcode, so
# that the plaintext never appears in source. (salt/dk only, never reversible.)
_DEFAULT_SCRYPT_SALT = bytes.fromhex("b7b9b879e7216f093e8643ed9be5f991")
_DEFAULT_SCRYPT_DK = bytes.fromhex("4ab2e801bd9e1927b3ea4d84a254b06fcb26ba0b9c97861e36375a8237ffac0e")
_DEFAULT_PBKDF2_SALT = bytes.fromhex("2a389b3fa57be62a144ffc1e40155c91")
_DEFAULT_PBKDF2_DK = bytes.fromhex("f7bfff82e2cf4e95f06c7c0eb0d07677491884061e36baff724e26ae37a76f9d")

LOGIN_WINDOW_SECONDS = 15 * 60
IP_FAILURE_LIMIT = 5
GLOBAL_FAILURE_LIMIT = 30
FAILURE_RETENTION_SECONDS = 30 * 86400
SLIDING_RENEW_SECONDS = 3600


def _canonical_params(params: dict) -> str:
    return json.dumps(params, sort_keys=True, separators=(",", ":"))


@lru_cache(maxsize=1)
def scrypt_available() -> bool:
    if not hasattr(hashlib, "scrypt"):
        return False
    try:
        hashlib.scrypt(b"probe", salt=b"0" * 16, n=16384, r=8, p=1, dklen=32, maxmem=64 * 1024 * 1024)
        return True
    except (ValueError, MemoryError, OSError, AttributeError):
        return False


def decode_passcode(passcode: str) -> bytes:
    if not isinstance(passcode, str):
        passcode = str(passcode)
    return passcode.encode("utf-8")


def hash_passcode(passcode: str, prefer_kdf: str | None = None) -> dict:
    """Derive a fresh salted hash for a passcode."""
    pw = decode_passcode(passcode)
    salt = secrets.token_bytes(16)
    if prefer_kdf != "pbkdf2_sha256" and scrypt_available():
        params = dict(SCRYPT_PARAMS)
        dk = hashlib.scrypt(
            pw, salt=salt, n=params["n"], r=params["r"], p=params["p"],
            dklen=params["dklen"], maxmem=params["maxmem"],
        )
        return {
            "kdf": "scrypt",
            "params_json": _canonical_params(params),
            "salt": salt,
            "dk": dk,
        }
    params = dict(PBKDF2_PARAMS)
    dk = hashlib.pbkdf2_hmac(params["hash"], pw, salt, params["iterations"], params["dklen"])
    return {
        "kdf": "pbkdf2_sha256",
        "params_json": _canonical_params(params),
        "salt": salt,
        "dk": dk,
    }


def _derive(passcode: str, kdf: str, params: dict, salt: bytes, dklen: int) -> bytes:
    pw = decode_passcode(passcode)
    if kdf == "scrypt":
        return hashlib.scrypt(
            pw, salt=salt, n=int(params["n"]), r=int(params["r"]), p=int(params["p"]),
            dklen=int(params.get("dklen", dklen)), maxmem=int(params.get("maxmem", 64 * 1024 * 1024)),
        )
    if kdf == "pbkdf2_sha256":
        return hashlib.pbkdf2_hmac(
            params.get("hash", "sha256"), pw, salt,
            int(params["iterations"]), int(params.get("dklen", dklen)),
        )
    raise ValueError("unknown kdf: %r" % (kdf,))


def verify_passcode(passcode: str, row) -> bool:
    """Verify a passcode against an auth row (kdf, params_json, salt, dk)."""
    try:
        params = json.loads(row["params_json"])
        expected = bytes(row["dk"])
        actual = _derive(passcode, row["kdf"], params, bytes(row["salt"]), len(expected))
    except Exception:
        return False
    return hmac.compare_digest(actual, expected)


def default_material(prefer_kdf: str | None = None) -> dict:
    if prefer_kdf != "pbkdf2_sha256" and scrypt_available():
        return {
            "kdf": "scrypt",
            "params_json": _canonical_params(SCRYPT_PARAMS),
            "salt": _DEFAULT_SCRYPT_SALT,
            "dk": _DEFAULT_SCRYPT_DK,
        }
    return {
        "kdf": "pbkdf2_sha256",
        "params_json": _canonical_params(PBKDF2_PARAMS),
        "salt": _DEFAULT_PBKDF2_SALT,
        "dk": _DEFAULT_PBKDF2_DK,
    }


def resolve_configured_passcode() -> str | None:
    """Return the configured custom passcode, or None to use the built-in default.

    Priority: SZ_QUIZ_PASSCODE > SZ_QUIZ_CONFIG (default
    ~/.config/sizheng-quiz/config.json, "passcode" field) > built-in default.
    """
    env_value = os.environ.get("SZ_QUIZ_PASSCODE")
    if env_value:
        return env_value
    raw_path = os.environ.get("SZ_QUIZ_CONFIG")
    if raw_path:
        cfg_path = Path(raw_path).expanduser()
    else:
        cfg_path = Path.home() / ".config" / "sizheng-quiz" / "config.json"
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            sys.stderr.write("warning: cannot read config %s: %s\n" % (cfg_path, exc))
            return None
        if isinstance(data, dict):
            value = data.get("passcode")
            if isinstance(value, str) and value != "":
                return value
    return None


def ensure_auth(conn: sqlite3.Connection, configured_passcode: str | None, now: int | None = None) -> dict:
    """Make the auth row match the configured passcode; wipe sessions on change."""
    if now is None:
        now = int(time.time())
    row = conn.execute("SELECT * FROM auth WHERE id = 1").fetchone()

    if configured_passcode is None:
        material = default_material()
        same = (
            row is not None
            and row["kdf"] == material["kdf"]
            and row["params_json"] == material["params_json"]
            and bytes(row["salt"]) == material["salt"]
            and bytes(row["dk"]) == material["dk"]
        )
    else:
        same = row is not None and verify_passcode(configured_passcode, row)
        if not same:
            material = hash_passcode(configured_passcode)

    if same:
        return {"changed": False, "kdf": row["kdf"]}

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """
            INSERT INTO auth(id, kdf, params_json, salt, dk, updated_at)
            VALUES (1, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                kdf = excluded.kdf,
                params_json = excluded.params_json,
                salt = excluded.salt,
                dk = excluded.dk,
                updated_at = excluded.updated_at
            """,
            (material["kdf"], material["params_json"], material["salt"], material["dk"], now),
        )
        conn.execute("DELETE FROM sessions")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"changed": True, "kdf": material["kdf"]}


def load_auth_row(conn: sqlite3.Connection):
    return conn.execute("SELECT * FROM auth WHERE id = 1").fetchone()


def session_seconds_from_days(days: float) -> int:
    try:
        value = float(days)
    except (TypeError, ValueError):
        raise ValueError("session days must be a number")
    if not math.isfinite(value) or value <= 0:
        raise ValueError("session days must be > 0")
    return max(1, int(round(value * 86400.0)))


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(conn: sqlite3.Connection, token_hash: str, now: int, expires_at: int,
                   ip: str | None, user_agent: str | None) -> None:
    conn.execute(
        "INSERT INTO sessions(token_hash, created_at, last_seen_at, expires_at, ip, user_agent) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (token_hash, now, now, expires_at, ip, user_agent),
    )


def lookup_session(conn: sqlite3.Connection, token_hash: str, now: int):
    """Return a live session row, deleting it when expired."""
    row = conn.execute("SELECT * FROM sessions WHERE token_hash = ?", (token_hash,)).fetchone()
    if row is None:
        return None
    if now >= row["expires_at"]:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        return None
    return row


def renew_session(conn: sqlite3.Connection, token_hash: str, now: int, new_expires_at: int) -> None:
    conn.execute(
        "UPDATE sessions SET last_seen_at = ?, expires_at = ? WHERE token_hash = ?",
        (now, new_expires_at, token_hash),
    )


def delete_session(conn: sqlite3.Connection, token_hash: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))


def cleanup_expired_sessions(conn: sqlite3.Connection, now: int) -> None:
    conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))


def cleanup_old_failures(conn: sqlite3.Connection, now: int) -> None:
    conn.execute(
        "DELETE FROM login_failures WHERE attempted_at < ?",
        (now - FAILURE_RETENTION_SECONDS,),
    )


def failure_state(conn: sqlite3.Connection, ip: str, now: int) -> dict:
    window_start = now - LOGIN_WINDOW_SECONDS
    ip_row = conn.execute(
        "SELECT COUNT(*) AS n, MIN(attempted_at) AS oldest FROM login_failures "
        "WHERE ip = ? AND attempted_at > ?",
        (ip, window_start),
    ).fetchone()
    global_row = conn.execute(
        "SELECT COUNT(*) AS n, MIN(attempted_at) AS oldest FROM login_failures "
        "WHERE attempted_at > ?",
        (window_start,),
    ).fetchone()
    return {
        "ip_count": int(ip_row["n"] or 0),
        "ip_oldest": ip_row["oldest"],
        "global_count": int(global_row["n"] or 0),
        "global_oldest": global_row["oldest"],
    }


def record_failure(conn: sqlite3.Connection, ip: str, now: int) -> None:
    conn.execute("INSERT INTO login_failures(ip, attempted_at) VALUES (?, ?)", (ip, now))


def clear_ip_failures(conn: sqlite3.Connection, ip: str) -> None:
    conn.execute("DELETE FROM login_failures WHERE ip = ?", (ip,))


def retry_after_seconds(state: dict, now: int) -> int:
    """Seconds until the triggered rate-limit window no longer applies."""
    candidates = []
    if state["ip_count"] >= IP_FAILURE_LIMIT and state["ip_oldest"] is not None:
        candidates.append(state["ip_oldest"] + LOGIN_WINDOW_SECONDS - now)
    if state["global_count"] >= GLOBAL_FAILURE_LIMIT and state["global_oldest"] is not None:
        candidates.append(state["global_oldest"] + LOGIN_WINDOW_SECONDS - now)
    if not candidates:
        return 1
    return max(1, int(math.ceil(max(candidates))))


def failure_delay_seconds(count: int) -> float:
    """Tiered response delay: 0.5s -> 1s -> 2s by in-window failure count."""
    if count >= 5:
        return 2.0
    if count >= 3:
        return 1.0
    return 0.5


def build_session_cookie(token: str, max_age: int, secure: bool = False) -> str:
    parts = [
        "%s=%s" % (COOKIE_NAME, token),
        "HttpOnly",
        "SameSite=Lax",
        "Path=/",
        "Max-Age=%d" % int(max_age),
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def build_clear_cookie(secure: bool = False) -> str:
    parts = [
        "%s=" % COOKIE_NAME,
        "HttpOnly",
        "SameSite=Lax",
        "Path=/",
        "Max-Age=0",
        "Expires=Thu, 01 Jan 1970 00:00:00 GMT",
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)
