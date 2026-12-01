"""Token encryption and log redaction.

Square access/refresh tokens are encrypted with TOKEN_ENCRYPTION_KEY before they are
written to the database. That key lives only in the hosting platform's secrets
manager, so a copy of the database file alone cannot be used to reach Square."""
import logging
import re

from cryptography.fernet import Fernet, InvalidToken

from . import config

_fernet = None


def _f():
    global _fernet
    if _fernet is None:
        if not config.TOKEN_ENCRYPTION_KEY:
            raise RuntimeError("TOKEN_ENCRYPTION_KEY is not set")
        k = config.TOKEN_ENCRYPTION_KEY; _fernet = Fernet(k.encode() if re.fullmatch(r"[A-Za-z0-9_-]{43}=", k) else __import__("base64").urlsafe_b64encode(__import__("hashlib").sha256(k.encode()).digest()))  # any long random secret works
    return _fernet


def encrypt(value):
    if not value:
        return None
    return _f().encrypt(value.encode()).decode()


def decrypt(value):
    if not value:
        return None
    try:
        return _f().decrypt(value.encode()).decode()
    except InvalidToken:
        raise RuntimeError("Stored token cannot be decrypted (TOKEN_ENCRYPTION_KEY changed?). Reconnect the account.")


def generate_key():
    return Fernet.generate_key().decode()


# ---- redaction ---------------------------------------------------------------
_PATTERNS = [
    re.compile(r"(EAAA|EQAA|sq0[a-z]{3}-|github_pat_|ghp_)[A-Za-z0-9_\-]{8,}"),  # Square / GitHub tokens
    re.compile(r"(?i)(bearer|client)\s+[A-Za-z0-9_\-\.]{8,}"),           # auth headers
    re.compile(r'(?i)("?(access_token|refresh_token|client_secret|code)"?\s*[:=]\s*"?)[^",&\s]+'),
    re.compile(r"(/(?:verify|reset|l)/)[A-Za-z0-9_\-]{16,}"),                # email / reset / live-link secrets in URLs
    re.compile(r"\b(MSAT-|MSRT-|re_)[A-Za-z0-9_\-]{8,}"),                      # Microsoft (tests) / Resend keys
]
_known_secrets = set()


def register_secret(value):
    if value and len(value) >= 8:
        _known_secrets.add(value)


def redact(text):
    if text is None:
        return text
    text = str(text)
    for s in list(_known_secrets):
        if s in text:
            text = text.replace(s, "[REDACTED]")
    text = _PATTERNS[0].sub("[REDACTED]", text)
    text = _PATTERNS[1].sub(lambda m: m.group(1) + " [REDACTED]", text)
    text = _PATTERNS[2].sub(lambda m: m.group(1) + "[REDACTED]", text)
    text = _PATTERNS[3].sub(lambda m: m.group(1) + "[REDACTED]", text)
    text = _PATTERNS[4].sub("[REDACTED]", text)
    return text


class RedactingFilter(logging.Filter):
    def filter(self, record):
        record.msg = redact(record.getMessage())
        record.args = ()
        return True


def install_log_redaction():
    f = RedactingFilter()
    root = logging.getLogger()
    for h in root.handlers:
        h.addFilter(f)
    root.addFilter(f)
    for name in ("werkzeug", "urllib3", "requests", "gunicorn.error", "gunicorn.access"):
        logging.getLogger(name).addFilter(f)


register_secret(config.SQUARE_APPLICATION_SECRET)
