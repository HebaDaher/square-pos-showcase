"""Owner alerts: an email to the owner for important events (new administrator privileges,
repeated access denials, failed backups). Everything is also kept in the activity history.
Emails never contain amounts, receipts or passwords."""
import logging
import threading
import time

from . import audit, auth, config, db, mailer

log = logging.getLogger("alerts")
DENIALS_LIMIT = 5             # this many refusals for one person ...
DENIALS_WINDOW = 15 * 60      # ... within 15 minutes -> one alert
_lock = threading.Lock()
_denials = {}                 # user id -> [timestamps]
_last_sent = {}               # (workspace, kind) -> time, so one problem sends at most one email an hour


def notify_owner(ws, kind, subject, text):
    """Emails the owner of workspace ws (at most once an hour per kind). Never raises."""
    try:
        audit.record("owner_alert", f"{kind}: {subject}", user=None, workspace_id=ws)
        with _lock:
            now = time.time()
            if now - _last_sent.get((ws, kind), 0) < 3600:
                return False
            _last_sent[(ws, kind)] = now
        owner = auth.get_user(ws) if ws else None
        to = owner["email"] if owner else config.OWNER_EMAIL
        if not to:
            return False
        mailer.send(to, f"[{config.WORKBOOK_NAME}] {subject}",
                    f"{text}\n\nSee the activity history on the website for details.")
        return True
    except Exception:
        log.exception("Could not send owner alert")
        return False


def access_denied(u, what):
    """Counts a refused request; alerts the owner when one person is refused repeatedly."""
    if not u:
        return
    ws = u["workspace_id"] if u["role"] == "member" else u["id"]
    audit.record("expense_access_denied", what, user=u, workspace_id=ws)
    with _lock:
        now = time.time()
        times = [t for t in _denials.get(u["id"], []) if now - t < DENIALS_WINDOW]
        times.append(now)
        _denials[u["id"]] = times
        hit = len(times) == DENIALS_LIMIT
    if hit:
        notify_owner(ws, f"denied-{u['id']}", "Repeated access denials",
                     f"{u['email']} was refused access {DENIALS_LIMIT} times in 15 minutes "
                     f"(last: {what}).")


def backup_failed(message):
    """Called by the backup when it fails: tells the website owner."""
    owner = auth.user_by_email(config.OWNER_EMAIL) if config.OWNER_EMAIL else None
    notify_owner(owner["id"] if owner else None, "backup", "Backup failed",
                 "The automatic backup of the website's data failed. Sales and expense records "
                 "entered since the last good backup are at risk until it works again.")


def reset():
    with _lock:
        _denials.clear()
        _last_sent.clear()
