"""2-step verification with an authenticator app (TOTP, RFC 6238: 6 digits, 30 seconds).
Works with Google Authenticator, Microsoft Authenticator, 1Password, Authy, etc.
The secret is stored encrypted; each code works once; 10 one-time recovery codes are
given when it's switched on (only their hashes are stored)."""
import base64
import hashlib
import hmac
import json
import secrets
import struct
import time
from urllib.parse import quote

from . import config, security

STEP = 30
DIGITS = 6
WINDOW = 1                      # accept the previous / next 30-second code (phone clocks drift)


def new_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _code(secret, counter):
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    h = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    return str((struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % 10 ** DIGITS).zfill(DIGITS)


def check(secret, code, last_step=None, now=None):
    """Returns the time step that matched (to remember, so it can't be used again) or None."""
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(code) != DIGITS or not secret:
        return None
    step = int((now or time.time()) // STEP)
    for s in range(step - WINDOW, step + WINDOW + 1):
        if last_step is not None and s <= last_step:
            continue
        if hmac.compare_digest(_code(secret, s), code):
            return s
    return None


def current_code(secret, now=None):            # used by tests
    return _code(secret, int((now or time.time()) // STEP))


def setup_uri(secret, email):
    issuer = config.WORKBOOK_NAME
    return (f"otpauth://totp/{quote(issuer)}:{quote(email)}?secret={secret}&issuer={quote(issuer)}"
            f"&algorithm=SHA1&digits={DIGITS}&period={STEP}")


def pretty(secret):
    return " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))


def _rc_hash(code):
    return hashlib.sha256(("rc:" + code.replace("-", "").replace(" ", "").lower()).encode()).hexdigest()


def new_recovery_codes(n=10):
    codes = [f"{secrets.token_hex(3)}-{secrets.token_hex(3)}" for _ in range(n)]
    return codes, json.dumps([_rc_hash(c) for c in codes])


def use_recovery_code(stored_json, code):
    """Returns the new JSON (code removed) if the code is valid, else None."""
    try:
        hashes = json.loads(stored_json or "[]")
    except ValueError:
        return None
    h = _rc_hash(code or "")
    for x in hashes:
        if hmac.compare_digest(x, h):
            hashes.remove(x)
            return json.dumps(hashes)
    return None


def encrypt(secret):
    return security.encrypt(secret)


def decrypt(enc):
    return security.decrypt(enc)
