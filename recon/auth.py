"""Password hashing (hashlib.scrypt), signed session cookies and CSRF tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 1
SESSION_COOKIE = "recon_session"
SESSION_MAX_AGE = 12 * 3600


def hash_password(password: str, salt: bytes | None = None) -> tuple[str, str]:
    """Return (hash_hex, salt_hex). Plain text is never stored."""
    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=64)
    return digest.hex(), salt.hex()


def verify_password(password: str, hash_hex: str, salt_hex: str) -> bool:
    candidate, _ = hash_password(password, bytes.fromhex(salt_hex))
    return hmac.compare_digest(candidate, hash_hex)


def secret_key() -> bytes:
    from recon.config import load_dotenv

    load_dotenv()
    key = os.environ.get("RECON_SECRET_KEY")
    if not key or key == "change-me":
        # No configured key: use a per-process random key (sessions reset on restart).
        key = os.environ.setdefault("RECON_EPHEMERAL_KEY", secrets.token_hex(32))
    return key.encode("utf-8")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_session(data: dict, key: bytes | None = None) -> str:
    payload = _b64(json.dumps({**data, "iat": int(time.time())}, separators=(",", ":")).encode())
    sig = _b64(hmac.new(key or secret_key(), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def read_session(token: str | None, key: bytes | None = None) -> dict | None:
    if not token or "." not in token:
        return None
    payload, sig = token.rsplit(".", 1)
    expected = _b64(hmac.new(key or secret_key(), payload.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(_unb64(payload))
    except ValueError:
        return None
    if int(time.time()) - int(data.get("iat", 0)) > SESSION_MAX_AGE:
        return None
    return data


def new_csrf() -> str:
    return secrets.token_urlsafe(24)
