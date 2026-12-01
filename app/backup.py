"""Keeps your data safe on hosts whose disk is wiped on restart (e.g. Render's free plan).

After every change the whole database is copied (compressed) into a PRIVATE GitHub
repository you own; when the app starts on a fresh machine it loads that copy back.
The repository keeps the latest copy plus the one before it (old copies are replaced,
so it never grows large).

The copies are ENCRYPTED (AES-256-GCM) with a key made from TOKEN_ENCRYPTION_KEY, which
lives only in the host's secret variables. Someone who gets the GitHub files without that
key sees only random bytes. Keep a private copy of TOKEN_ENCRYPTION_KEY: without it the
backup cannot be opened. Older unencrypted copies can still be read, and are replaced by
encrypted ones with the next backup.

Safety rule: the app never uploads a backup until it has successfully loaded (or
confirmed there is no) existing backup — so a temporary GitHub problem at start-up can
never overwrite your saved history with an empty database.

Settings (in the host's secret variables):
  BACKUP_GITHUB_REPO   e.g. your-user/your-private-backup-repo   (a private, separate repo)
  BACKUP_GITHUB_TOKEN  fine-grained token: that repo only, "Contents: read and write"
"""
import base64
import gzip
import hashlib
import logging
import os
import secrets
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timezone

import requests
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import config, security

log = logging.getLogger("backup")

REPO = os.environ.get("BACKUP_GITHUB_REPO", "").strip().strip("/")
TOKEN = os.environ.get("BACKUP_GITHUB_TOKEN", "").strip()
API = os.environ.get("BACKUP_GITHUB_API", "https://api.github.com").rstrip("/")
BRANCH = os.environ.get("BACKUP_GITHUB_BRANCH", "main")
FILE = "sales.db.gz"
PREV = "sales.prev.db.gz"
sleep = time.sleep                     # replaced in tests

security.register_secret(TOKEN)

state = {"status": "disabled" if not (REPO and TOKEN) else "starting",
         "message": "", "last_backup": None, "last_hash": None}
_lock = threading.Lock()
_pending = threading.Event()


def enabled():
    return bool(REPO and TOKEN)


def _h(raw=False):
    return {"Authorization": f"Bearer {TOKEN}", "X-GitHub-Api-Version": "2022-11-28",
            "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json"}


def _url(path):
    return f"{API}/repos/{REPO}/{path}"


def _err(resp):
    try:
        msg = resp.json().get("message", "")
    except ValueError:
        msg = ""
    hint = {401: " (the backup token is wrong or expired — create a new one)",
            403: " (the backup token is missing 'Contents: Read and write' for this repository)",
            404: " (repository not found — check BACKUP_GITHUB_REPO and that the token can access it)"}
    return f"GitHub backup error HTTP {resp.status_code}: {msg}{hint.get(resp.status_code, '')}"


# ---- encryption ----------------------------------------------------------------
MAGIC = b"SPOSBK1\n"                   # marks an encrypted copy (format version 1)


def _key():
    if not config.TOKEN_ENCRYPTION_KEY:
        raise RuntimeError("TOKEN_ENCRYPTION_KEY is not set, so the backup can't be encrypted")
    # A key of its own, made from the main secret (so the Square-token key is never used twice)
    return hashlib.sha256(b"square-pos-sales backup key v1|" + config.TOKEN_ENCRYPTION_KEY.encode()).digest()


def seal(gz):
    """Compressed database -> encrypted file contents."""
    nonce = secrets.token_bytes(12)
    return MAGIC + nonce + AESGCM(_key()).encrypt(nonce, gz, MAGIC)


def is_sealed(blob):
    return blob is not None and blob.startswith(MAGIC)


def unseal(blob):
    """Encrypted (or older unencrypted) file contents -> the database bytes."""
    if is_sealed(blob):
        body = blob[len(MAGIC):]
        try:
            blob = AESGCM(_key()).decrypt(body[:12], body[12:], MAGIC)
        except InvalidTag:
            raise RuntimeError("the backup can't be decrypted: TOKEN_ENCRYPTION_KEY is not the one it was saved with")
    return gzip.decompress(blob)


# ---- restore -------------------------------------------------------------------
def _download(name):
    r = requests.get(_url(f"contents/{name}"), headers=_h(raw=True), params={"ref": BRANCH}, timeout=60)
    if r.status_code == 404:
        return None
    if r.status_code >= 400:
        raise RuntimeError(_err(r))
    return r.content


def _repo_reachable():
    r = requests.get(f"{API}/repos/{REPO}", headers=_h(), timeout=30)
    if r.status_code >= 400:
        raise RuntimeError(_err(r))


def _valid_sqlite(data):
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        c = sqlite3.connect(tmp)
        ok = c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        c.close()
        return ok
    except sqlite3.DatabaseError:
        return False
    finally:
        os.unlink(tmp)


def verify_restore():
    """Restore test: downloads the latest backup, opens it as a database in a temporary
    place (never touching the live data), runs SQLite's integrity check and counts the rows.
    The result is shown on the Status page. Returns True/False."""
    from . import db as _db
    state["restore_check_at"] = _db.now_iso()
    try:
        blob = _download(FILE)
        if blob is None:
            raise RuntimeError("no backup file found in the repository")
        data = unseal(blob)
        fd, tmp = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            with open(tmp, "wb") as f:
                f.write(data)
            c = sqlite3.connect(tmp)
            try:
                ok = c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            except sqlite3.DatabaseError:
                ok = False
            if not ok:
                c.close()
                raise RuntimeError("the backup file is damaged (it can't be opened as a database)")
            counts = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                      for t in ("accounts", "shops", "payments", "refunds")}
            c.close()
        finally:
            os.unlink(tmp)
        live = _db.conn().execute("SELECT COUNT(*) FROM payments").fetchone()[0]
        if live and counts["payments"] < live * 0.9:
            raise RuntimeError(f"the backup has far fewer payments ({counts['payments']}) than the live data ({live})")
        state["restore_check_ok"] = True
        state["restore_check_detail"] = (f"{counts['accounts']} Square account(s), {counts['shops']} shop(s), "
                                         f"{counts['payments']} payments, {counts['refunds']} refunds")
        return True
    except Exception as e:
        state["restore_check_ok"] = False
        state["restore_check_detail"] = security.redact(str(e))
        log.error("Backup restore check failed: %s", state["restore_check_detail"])
        return False


def restore():
    """Load the saved database. Returns a short description. Raises on failure."""
    _repo_reachable()                              # a 404 for the FILE then truly means "no backup yet"
    for name in (FILE, PREV):
        blob = _download(name)
        if blob is None:
            continue
        try:
            data = unseal(blob)
        except (OSError, EOFError) as e:            # not a readable compressed file
            log.error("Backup %s is damaged (%s), trying the previous copy", name, e)
            continue
        if not _valid_sqlite(data):
            log.error("Backup %s is damaged, trying the previous copy", name)
            continue
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        with open(config.DB_PATH, "wb") as f:
            f.write(data)
        # An older unencrypted copy: leave the hash empty so the next backup replaces it at once
        state["last_hash"] = hashlib.sha256(data).hexdigest() if is_sealed(blob) else None
        return f"restored from {name} ({len(data) // 1024} KB)"
    return "no backup yet (first start)"


def startup(attempts=6):
    """Called once before the database is opened."""
    if not enabled():
        return
    if config.DB_PATH.exists():                     # same machine still has its data
        state.update(status="ok", message="local data present")
        return
    delay = 2
    for i in range(attempts):
        try:
            msg = restore()
            state.update(status="ok", message=msg)
            log.info("Backup: %s", msg)
            return
        except Exception as e:
            state.update(status="restore_failed", message=security.redact(str(e)))
            log.error("Backup restore failed (attempt %d/%d): %s", i + 1, attempts, state["message"])
            if i + 1 < attempts:
                sleep(delay)
                delay = min(delay * 2, 30)


def ready():
    """True when it is safe to use the database (backups off, or restore succeeded)."""
    return state["status"] in ("disabled", "ok")


# ---- backup --------------------------------------------------------------------
def _snapshot():
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        src = sqlite3.connect(config.DB_PATH)
        dst = sqlite3.connect(tmp)
        src.backup(dst)                             # consistent copy even while the app is writing
        dst.close(); src.close()
        with open(tmp, "rb") as f:
            return f.read()
    finally:
        os.unlink(tmp)


def _ref_sha():
    r = requests.get(_url(f"git/ref/heads/{BRANCH}"), headers=_h(), timeout=30)
    if r.status_code in (404, 409):
        return None                                 # empty repository
    if r.status_code >= 400:
        raise RuntimeError(_err(r))
    return r.json()["object"]["sha"]


def _upload(gz):
    """Replace the repository contents with [latest, previous] in one commit (no history kept)."""
    head = _ref_sha()
    if head is None:                                # brand-new empty repo: create first commit
        r = requests.put(_url(f"contents/{FILE}"), headers=_h(), timeout=120, json={
            "message": "Sales data backup", "content": base64.b64encode(gz).decode(), "branch": BRANCH})
        if r.status_code >= 400:
            raise RuntimeError(_err(r))
        return
    prev_blob = _download(FILE)
    if prev_blob is not None and not is_sealed(prev_blob):
        prev_blob = seal(prev_blob)                 # never keep an unencrypted copy
    tree = []
    for name, content in ((FILE, gz), (PREV, prev_blob)):
        if content is None:
            continue
        b = requests.post(_url("git/blobs"), headers=_h(), timeout=120,
                          json={"content": base64.b64encode(content).decode(), "encoding": "base64"})
        if b.status_code >= 400:
            raise RuntimeError(_err(b))
        tree.append({"path": name, "mode": "100644", "type": "blob", "sha": b.json()["sha"]})
    t = requests.post(_url("git/trees"), headers=_h(), timeout=60, json={"tree": tree})
    if t.status_code >= 400:
        raise RuntimeError(_err(t))
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    cm = requests.post(_url("git/commits"), headers=_h(), timeout=60,
                       json={"message": f"Sales data backup {stamp}", "tree": t.json()["sha"], "parents": []})
    if cm.status_code >= 400:
        raise RuntimeError(_err(cm))
    u = requests.patch(_url(f"git/refs/heads/{BRANCH}"), headers=_h(), timeout=60,
                       json={"sha": cm.json()["sha"], "force": True})
    if u.status_code >= 400:
        raise RuntimeError(_err(u))


failure_hooks = []


def backup_now(reason=""):
    """Upload the database if it changed. Never raises; returns True on success/no change."""
    if not enabled() or not ready() or not config.DB_PATH.exists():
        return False
    with _lock:
        try:
            data = _snapshot()
            h = hashlib.sha256(data).hexdigest()
            if h == state["last_hash"]:
                return True
            delay = 1
            for attempt in range(4):
                try:
                    _upload(seal(gzip.compress(data, 6)))
                    break
                except (requests.RequestException, RuntimeError) as e:
                    if attempt == 3 or (isinstance(e, RuntimeError) and any(f"HTTP {c}" in str(e) for c in (401, 403, 404))):
                        raise
                    sleep(delay); delay *= 2
            state.update(last_hash=h, last_backup=datetime.now(timezone.utc).isoformat(), status="ok",
                         message=f"backed up, encrypted ({len(data) // 1024} KB){' after ' + reason if reason else ''}")
            log.info("Backup saved: %s", state["message"])
            return True
        except Exception as e:
            state["message"] = "Last backup FAILED: " + security.redact(str(e))
            log.error(state["message"])
            for hook in failure_hooks:              # e.g. email the owner (app/alerts.py)
                try:
                    hook(state["message"])
                except Exception:
                    log.exception("Backup failure alert failed")
            return False


def request_backup(reason=""):
    """Back up in the background (does not slow down the page)."""
    if enabled() and ready():
        threading.Thread(target=backup_now, args=(reason,), daemon=True).start()


def retry_restore_loop():
    """If start-up restore failed, keep trying every minute (scheduler stays off until then)."""
    while not ready():
        sleep(60)
        try:
            msg = restore()
            state.update(status="ok", message=msg)
            log.info("Backup: %s", msg)
            from . import db, scheduler
            db.init()
            if config.ENABLE_SCHEDULER:
                scheduler.start()
        except Exception as e:
            state["message"] = security.redact(str(e))
