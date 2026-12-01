"""OneDrive: keeps one Excel file per month in the user's OneDrive, updated by itself.

How it works
  * The user clicks "Connect OneDrive" once and allows access. The permission asked for is
    Files.ReadWrite.AppFolder: this website can only see and write ITS OWN folder in the
    user's OneDrive ("Apps/<app name>"), nothing else.
  * Every minute the website works out each month file's contents; when the numbers changed
    (and at least ONEDRIVE_MIN_GAP_MINUTES passed since the last upload) it uploads the new
    file. Right after a full collection (e.g. 23:59) it uploads at once.
  * Files: "Square POS - November 2026.xlsx" for the current month; during the first 3 days of a
    month last month's file is still kept up to date too (late refunds / corrections).
  * The OneDrive app on the Mac (or phone) downloads each new version by itself, so the user just
    opens the file in Finder.
  * If the file is open and OneDrive reports it locked, the upload is retried a minute later.
Tokens are stored encrypted, like the Square ones, and never shown."""
import json
import logging
import secrets
import threading
import time
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import hashlib
import requests

from . import config, db, export, security

log = logging.getLogger("onedrive")
SCOPES = "offline_access User.Read Files.ReadWrite.AppFolder"
REFRESH_MARGIN = timedelta(minutes=5)
KEEP_LAST_MONTH_DAYS = 3
FILE_PREFIX = "Square POS"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_state = {"started": False}
_locks = {}
_locks_guard = threading.Lock()


def _user_lock(uid):
    with _locks_guard:
        return _locks.setdefault(uid, threading.Lock())


class OneDriveError(Exception):
    def __init__(self, msg, status=None, auth=False, temporary=False):
        super().__init__(msg)
        self.status, self.auth, self.temporary = status, auth, temporary


def redirect_uri():
    return f"{config.PUBLIC_BASE_URL}/onedrive/callback"


def authorize_url(state):
    return f"{config.MS_AUTH_BASE}/authorize?" + urlencode({
        "client_id": config.MS_CLIENT_ID, "response_type": "code", "redirect_uri": redirect_uri(),
        "response_mode": "query", "scope": SCOPES, "state": state, "prompt": "select_account"})


def _token_call(data):
    try:
        r = requests.post(f"{config.MS_AUTH_BASE}/token", timeout=30, data={
            "client_id": config.MS_CLIENT_ID, "client_secret": config.MS_CLIENT_SECRET,
            "redirect_uri": redirect_uri(), "scope": SCOPES, **data})
    except requests.RequestException as e:
        raise OneDriveError("Microsoft could not be reached. Please try again.", temporary=True) from e
    if r.status_code >= 500:
        raise OneDriveError("Microsoft is temporarily unavailable.", status=r.status_code, temporary=True)
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code != 200 or "access_token" not in body:
        raise OneDriveError("Microsoft did not accept the OneDrive connection — please connect OneDrive again.",
                            status=r.status_code, auth=True)
    security.register_secret(body["access_token"])
    if body.get("refresh_token"):
        security.register_secret(body["refresh_token"])
    return body


def _save_tokens(uid, body):
    exp = (db.now_utc() + timedelta(seconds=int(body.get("expires_in", 3600)))).isoformat()
    c = db.conn()
    c.execute("UPDATE onedrive SET access_token_enc=?, token_expires_at=? WHERE user_id=?",
              (security.encrypt(body["access_token"]), exp, uid))
    if body.get("refresh_token"):            # Microsoft gives a new refresh token each time: keep the newest
        c.execute("UPDATE onedrive SET refresh_token_enc=? WHERE user_id=?",
                  (security.encrypt(body["refresh_token"]), uid))


def connect(uid, code):
    body = _token_call({"grant_type": "authorization_code", "code": code})
    name = ""
    try:
        me = requests.get(f"{config.MS_GRAPH_BASE}/me", timeout=20,
                          headers={"Authorization": f"Bearer {body['access_token']}"})
        if me.status_code == 200:
            j = me.json()
            name = j.get("userPrincipalName") or j.get("mail") or j.get("displayName") or ""
    except requests.RequestException:
        pass
    c = db.conn()
    c.execute("INSERT INTO onedrive(user_id, ms_name, connected_at) VALUES (?,?,?) "
              "ON CONFLICT(user_id) DO UPDATE SET ms_name=excluded.ms_name, connected_at=excluded.connected_at, "
              "last_error=NULL, last_hashes='{}'", (uid, name[:200], db.now_iso()))
    _save_tokens(uid, body)


def status(uid):
    return db.conn().execute("SELECT user_id, ms_name, connected_at, last_upload_at, last_attempt_at, last_error, "
                             "folder_url FROM onedrive WHERE user_id=?", (uid,)).fetchone()


def disconnect(uid):
    """Forgets the OneDrive connection (the files already in OneDrive stay there)."""
    db.conn().execute("DELETE FROM onedrive WHERE user_id=?", (uid,))


def _access_token(uid, force=False):
    row = db.conn().execute("SELECT * FROM onedrive WHERE user_id=?", (uid,)).fetchone()
    if not row:
        raise OneDriveError("OneDrive is not connected.", auth=True)
    tok = security.decrypt(row["access_token_enc"])
    security.register_secret(tok)
    exp = row["token_expires_at"]
    if force or not tok or not exp or datetime.fromisoformat(exp) - db.now_utc() < REFRESH_MARGIN:
        refresh = security.decrypt(row["refresh_token_enc"])
        security.register_secret(refresh)
        if not refresh:
            raise OneDriveError("OneDrive needs to be connected again.", auth=True)
        body = _token_call({"grant_type": "refresh_token", "refresh_token": refresh})
        _save_tokens(uid, body)
        tok = body["access_token"]
    return tok


def _put(uid, name, data):
    url = f"{config.MS_GRAPH_BASE}/me/drive/special/approot:/{quote(name)}:/content"
    for attempt in (1, 2):
        tok = _access_token(uid, force=attempt == 2)
        try:
            r = requests.put(url, data=data, timeout=60,
                             headers={"Authorization": f"Bearer {tok}", "Content-Type": XLSX})
        except requests.RequestException as e:
            raise OneDriveError("OneDrive could not be reached; trying again in a minute.", temporary=True) from e
        if r.status_code == 401 and attempt == 1:
            continue
        if r.status_code in (200, 201):
            return r.json()
        if r.status_code == 423:
            raise OneDriveError("The file is open and locked in OneDrive; it will update when it's closed.",
                                status=423, temporary=True)
        if r.status_code in (429, 500, 502, 503, 504):
            raise OneDriveError("OneDrive is busy; trying again in a minute.", status=r.status_code, temporary=True)
        if r.status_code in (401, 403):
            raise OneDriveError("OneDrive refused access — please connect OneDrive again.", status=r.status_code, auth=True)
        if r.status_code == 507:
            raise OneDriveError("Your OneDrive is full. Free up space so the Excel files can be updated.", status=507)
        raise OneDriveError(f"OneDrive answered {r.status_code}; trying again later.", status=r.status_code, temporary=True)
    raise OneDriveError("OneDrive refused access — please connect OneDrive again.", auth=True)


def file_name(month_start):
    return f"{FILE_PREFIX} - {month_start.strftime('%B %Y')}.xlsx"


def _today():
    return datetime.now(ZoneInfo(db.get_setting("sync_timezone") or "Asia/Dubai")).date()


def months_to_write(today):
    first = today.replace(day=1)
    out = [first]
    if today.day <= KEEP_LAST_MONTH_DAYS:
        out.insert(0, (first - timedelta(days=1)).replace(day=1))
    return out


def month_file(month_start, today):
    """(file name, function making the xlsx bytes, fingerprint) for one month; None if the user has no shops."""
    shops = [s["id"] for s in db.my_shops("AND s.in_reports=1")]
    if not shops:
        return None
    nxt = export.next_period(month_start, "month")
    last = min(today, nxt - timedelta(days=1))
    d = export.compute(shops, "day", month_start.isoformat(), last.isoformat())
    fp = hashlib.sha256(json.dumps([d["groups"], [(l, [str(v) for v in vals]) for l, vals in d["table"]],
                                    [str(v) for v in d["totals"]]], default=str).encode()).hexdigest()
    build = lambda: export.build(shops, "day", month_start.isoformat(), last.isoformat())[0]
    return file_name(month_start), build, fp


def upload_for_user(uid, force=False, now=None):
    """Uploads this user's month files whose numbers changed. Returns a short result."""
    if not config.onedrive_configured():
        return "not set up"
    with _user_lock(uid), db.as_user(uid):
        row = db.conn().execute("SELECT * FROM onedrive WHERE user_id=?", (uid,)).fetchone()
        if not row:
            return "not connected"
        now = now or db.now_utc()
        if not force and row["last_attempt_at"]:
            gap = timedelta(minutes=config.ONEDRIVE_MIN_GAP_MINUTES)
            if datetime.fromisoformat(row["last_attempt_at"]) + gap > now and not row["last_error"]:
                return "waiting"
            if row["last_error"] and datetime.fromisoformat(row["last_attempt_at"]) + timedelta(seconds=55) > now:
                return "waiting"
        if not force and row["last_error"] and "connect OneDrive again" in row["last_error"]:
            return "needs reconnecting"               # stops retrying until the user reconnects
        hashes = json.loads(row["last_hashes"] or "{}")
        today = _today()
        changed = []
        c = db.conn()
        try:
            for m in months_to_write(today):
                f = month_file(m, today)
                if not f:
                    continue
                name, build, fp = f
                if hashes.get(name) == fp:
                    continue
                c.execute("UPDATE onedrive SET last_attempt_at=? WHERE user_id=?", (now.isoformat(), uid))
                item = _put(uid, name, build())
                hashes[name] = fp
                changed.append(name)
                folder = (item.get("parentReference") or {}).get("id")
                web = item.get("webUrl") or ""
                c.execute("UPDATE onedrive SET last_upload_at=?, last_error=NULL, last_hashes=?, folder_url=? "
                          "WHERE user_id=?", (now.isoformat(), json.dumps(dict(list(hashes.items())[-24:])),
                                              web.rsplit("/", 1)[0] if web else row["folder_url"], uid))
        except OneDriveError as e:
            msg = str(e)
            if e.auth and "connect OneDrive again" not in msg:
                msg += " — please connect OneDrive again."
            c.execute("UPDATE onedrive SET last_error=?, last_attempt_at=? WHERE user_id=?",
                      (msg, now.isoformat(), uid))
            log.warning("OneDrive upload for user %s: %s", uid, e)
            return "error: " + str(e)
        if not changed:
            return "unchanged"
        return "uploaded " + ", ".join(changed)


def check_all(now=None):
    for (uid,) in db.conn().execute("SELECT user_id FROM onedrive").fetchall():
        try:
            upload_for_user(uid, now=now)
        except Exception:
            log.exception("OneDrive update failed for user %s", uid)


def _loop():
    while True:
        try:
            check_all()
        except Exception:
            log.exception("OneDrive loop crashed (will try again in a minute)")
        time.sleep(60)


def start():
    if _state["started"] or not config.onedrive_configured():
        return
    _state["started"] = True
    threading.Thread(target=_loop, daemon=True, name="onedrive-updates").start()


def new_state():
    return secrets.token_urlsafe(24)
