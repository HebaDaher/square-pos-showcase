"""Automatic daily collection on your own schedule: a separate time for each day of the
week (or no collection on a given day). Checks every 30 seconds; the date of the last
run is stored, so a restart never runs it twice and a run missed while the app was
offline happens as soon as it is back. A failed run is retried up to 3 times, 30 minutes
apart. Each run collects the previous business day's completed sales plus today so far."""
import json
import logging
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import db, sync

log = logging.getLogger("scheduler")
RETRY_EVERY = timedelta(minutes=30)
MAX_RETRIES = 3
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_started = False


def schedule():
    """{0: "06:00", ..., 6: ""}  Monday=0. Empty string = no automatic collection that day."""
    try:
        raw = json.loads(db.get_setting("schedule") or "{}")
    except ValueError:
        raw = {}
    default = db.get_setting("sync_time") or "06:00"
    return {d: (raw.get(str(d), default) or "") for d in range(7)}


def _tz():
    return ZoneInfo(db.get_setting("sync_timezone") or "UTC")


def next_run_text():
    tz = _tz()
    now = datetime.now(tz)
    sched = schedule()
    for offset in range(8):
        day = (now + timedelta(days=offset)).date()
        t = sched[day.weekday()]
        if not t:
            continue
        if offset == 0 and db.get_setting("last_scheduled_run") == day.isoformat():
            continue
        h, m = sync.parse_hhmm(t)
        run = datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
        if offset == 0 and run <= now:
            return "due now (starts within a minute)"
        return run.strftime("%A %d %b %Y, %H:%M ") + (db.get_setting("sync_timezone") or "UTC")
    return "no automatic collection scheduled — set a time in Settings"


def tick(now=None):
    """One scheduler check for every user (or only the user this code runs as).
    Returns what it did for the last user checked (used by tests)."""
    uid = db.current_user()
    if uid is None:
        _daily_housekeeping(now)
        _recurring_expenses()
    if uid is not None:
        users = [uid]
    else:
        users = db.user_ids_with_accounts()
        if db.conn().execute("SELECT 1 FROM accounts WHERE user_id IS NULL LIMIT 1").fetchone():
            users.append(None)            # accounts from before sign-up, until the owner claims them
    result = "idle"
    for u in users:
        with db.as_user(u):
            r = _tick_user(now)
        result = r if r != "idle" else result
    return result


def _daily_housekeeping(now=None):
    """Once a day: test that the latest backup can be restored, and tidy old sessions,
    unconfirmed sign-ups and audit entries."""
    from . import audit, auth, backup
    today = (now or datetime.now(_tz())).date().isoformat() if not (now and now.tzinfo is None) else now.date().isoformat()
    try:
        auth.prune_unconfirmed()
        auth.prune_sessions()
        auth.prune_limits()
    except Exception:
        log.exception("Tidying sessions / sign-ups failed")
    if db.get_setting("housekeeping_date") == today:
        return
    db.set_setting("housekeeping_date", today)
    try:
        audit.prune()
        if backup.enabled() and backup.ready():
            ok = backup.verify_restore()
            if not ok:
                audit.record("backup_restore_check_failed", backup.state.get("restore_check_detail", ""), workspace_id=None)
    except Exception:
        log.exception("Daily backup check failed")


def _recurring_expenses():
    """Recurring expenses (rent, salaries...) due today become drafts even if nobody opens the
    expense pages. Safe to run every 30 seconds and after a restart: an occurrence is made
    once, and one that can't be made is kept with its reason for follow-up. Only while the
    expense module is switched on."""
    from . import config, finance
    if not config.EXPENSES_ENABLED:
        return 0
    try:
        return finance.run_all_recurring()
    except Exception:
        log.exception("Recurring expenses check failed")
        return 0


def _tick_user(now=None):
    tz = _tz()
    now = now.astimezone(tz) if now and now.tzinfo else (now or datetime.now(tz))
    today = now.date().isoformat()
    t = schedule()[now.weekday()]
    uid = db.current_user()

    if t and db.get_setting("last_scheduled_run") != today:
        h, m = sync.parse_hhmm(t)
        if now >= now.replace(hour=h, minute=m, second=0, microsecond=0):
            db.set_setting("last_scheduled_run", today)
            db.set_setting("retry_count", "0")
            ok, msg = sync.sync_all(f"scheduled ({DAYS[now.weekday()]} {t})", user_id=uid, wait=True)
            db.set_setting("retry_at", "" if ok else (now + RETRY_EVERY).isoformat())
            return "ran"

    retry_at = db.get_setting("retry_at") or ""
    if retry_at and now >= datetime.fromisoformat(retry_at):
        n = int(db.get_setting("retry_count") or 0) + 1
        db.set_setting("retry_count", str(n))
        ok, msg = sync.sync_all("automatic retry", user_id=uid, wait=True)
        db.set_setting("retry_at", "" if ok or n >= MAX_RETRIES else (now + RETRY_EVERY).isoformat())
        return "retried"
    return "idle"


def _loop():
    db.init()
    while True:
        try:
            tick()
        except Exception:
            log.exception("Scheduler check failed")
        time.sleep(30)


def start():
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, daemon=True, name="daily-collection-scheduler").start()
