"""Every-minute check for new sales, so today's totals are always up to date.

How it stays correct:
  * No duplicates: every payment and refund is saved under its Square ID (insert-or-update),
    so seeing the same sale again on the next check only updates it, never adds it twice.
  * No missed payments: each check asks Square for everything CHANGED since the previous
    successful check, minus a 5-minute overlap (new sales count as changes too). Square can
    take a few seconds to list a new payment, and the overlap covers that.
  * After any gap (app restarted, woke up, or a check failed for a while) the shop gets a
    full re-check of the last few days instead, exactly like the daily collection.
  * Every 15 minutes, and at the 23:59 final collection, today's and yesterday's sales are
    re-checked by creation time as a second safety net.
  * Square rate limits: Square does not publish fixed numbers and answers "429 Too many
    requests" when busy. This makes about 2 small requests per shop per minute. If Square
    answers 429 or is unavailable, the check waits longer before trying again (2, 4, 8 ...
    up to 15 minutes) and the client honours Square's Retry-After header.
  * Only one sync runs at a time: it shares the lock with the daily collection / Sync now.
  * The database is only written when Square's data actually changed, and the GitHub
    backup is made at most every 10 minutes (and only if something changed).
All times and business days use the time zone in Settings (Asia/Dubai)."""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import backup, db, security, sync
from . import square_client as sq

log = logging.getLogger("live")

INTERVAL = 60                      # seconds between checks
OVERLAP = timedelta(minutes=5)     # re-read this much before the previous check
MAX_GAP = timedelta(minutes=30)    # longer gap than this -> full re-check of recent days
SAFETY_EVERY = timedelta(minutes=15)
BACKUP_EVERY = timedelta(minutes=10)
MAX_BACKOFF = 15 * 60

state = {
    "started": False,
    "last_check": None,            # UTC datetime of the last completed check (any result)
    "last_ok": None,               # UTC datetime of the last check where every shop succeeded
    "shops_ok": 0,
    "shops_failed": 0,
    "last_message": "not started yet",
    "backoff_until": None,
    "backoff": 0,
    "last_backup_try": None,
    "last_safety": None,
    "workbook_dirty": False,
}
_since = {}                         # shop id -> UTC time the shop was last fully up to date


def enabled():
    return (db.get_setting("live_sync_enabled") or "1") == "1"


def _tz():
    return ZoneInfo(db.get_setting("sync_timezone") or "Asia/Dubai")


def day_start_utc(now_utc, days_back=0):
    """Midnight (UAE) at the start of today minus days_back, in UTC."""
    local = now_utc.astimezone(_tz())
    start = local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days_back)
    return start.astimezone(timezone.utc)


def windows_for(shop, account, now, safety=False):
    """The Square time windows one check must read for this shop."""
    since = _since.get(shop["id"])
    if since is None or now - since > MAX_GAP:
        return None                                    # gap -> normal full re-check (sync._windows)
    wins = [("updated", since - OVERLAP, now)]
    if safety:
        wins.append(("created", day_start_utc(now, 1) - timedelta(hours=1), now))
    return wins


def _check_account(account, now, safety):
    """Returns (ok shops, failed shops, rows changed, temporary problem seen)."""
    c = db.conn()
    ok = failed = changed = 0
    temporary = False
    try:
        token = sync.valid_token(account)              # refreshes the Square login only when needed
    except Exception as e:
        msg = security.redact(str(e))
        c.execute("UPDATE accounts SET status='error', last_error=? WHERE id=?", (msg, account["id"]))
        n = c.execute("SELECT COUNT(*) FROM shops WHERE account_id=? AND status!='disconnected'",
                      (account["id"],)).fetchone()[0]
        return 0, n, 0, bool(getattr(e, "temporary", False))
    shops = c.execute("SELECT * FROM shops WHERE account_id=? AND status!='disconnected' AND in_reports=1",
                      (account["id"],)).fetchall()
    for shop in shops:
        try:
            try:
                _, _, n = sync._sync_shop(account, shop, token, windows_for(shop, account, now, safety), light=True)
            except sq.SquareError as e:
                if not e.auth:
                    raise
                token = sync.valid_token(account, force_refresh=True)    # 401 -> refresh once and retry
                _, _, n = sync._sync_shop(account, shop, token, windows_for(shop, account, now, safety), light=True)
            _since[shop["id"]] = now
            changed += n
            ok += 1
        except Exception as e:
            failed += 1
            temporary = temporary or bool(getattr(e, "temporary", False))
            msg = security.redact(str(e))
            if getattr(e, "temporary", False):
                msg += " — temporary problem; the every-minute check keeps retrying."
            c.execute("UPDATE shops SET status='error', last_error=?, last_sync_at=? WHERE id=?",
                      (msg, sync.iso(now), shop["id"]))
            log.error("Live check failed for %s: %s", shop["display_name"], msg)
    if ok and not failed and account["status"] == "error":
        c.execute("UPDATE accounts SET status='active', last_error=NULL WHERE id=?", (account["id"],))
    return ok, failed, changed, temporary


def check_once(now=None, safety=None):
    """One check of every collected shop. Returns a short result (used by tests)."""
    now = now or db.now_utc()
    if not backup.ready():
        return "off"
    if state["backoff_until"] and now < state["backoff_until"]:
        return "waiting (Square asked us to slow down)"
    if not sync._lock.acquire(blocking=False):
        return "busy (another sync is running)"
    try:
        if safety is None:
            safety = state["last_safety"] is None or now - state["last_safety"] >= SAFETY_EVERY
        c = db.conn()
        accounts = db.my_accounts("AND status!='disconnected' AND sync_enabled=1 "
                                  "AND backfill_done=1")              # first import is left to the full sync
        ok = failed = changed = 0
        temporary = False
        for acc in accounts:
            with db.as_user(acc["user_id"]):            # this account owner's time zone and settings
                if not enabled():
                    continue
                o, f, n, t = _check_account(acc, now, safety)
            ok, failed, changed, temporary = ok + o, failed + f, changed + n, temporary or t
        state.update(last_check=now, shops_ok=ok, shops_failed=failed)
        if safety:
            state["last_safety"] = now                 # failed shops get a full re-check after a gap anyway
        if failed:
            state["last_message"] = f"{failed} shop(s) failed — see Sync status by shop"
        else:
            state["last_ok"] = now
            state["last_message"] = f"{ok} shop(s) up to date"
        if temporary:
            state["backoff"] = min(max(state["backoff"] * 2, 120), MAX_BACKOFF)
            state["backoff_until"] = now + timedelta(seconds=state["backoff"])
        else:
            state["backoff"], state["backoff_until"] = 0, None
        if changed:
            state["workbook_dirty"] = True
        return f"checked {ok} ok, {failed} failed, {changed} changed"
    finally:
        sync._lock.release()


def _maybe_backup(now):
    last = state["last_backup_try"]
    if backup.enabled() and (last is None or now - last >= BACKUP_EVERY):
        state["last_backup_try"] = now
        backup.backup_now("live sales check")       # uploads only if the data changed


def status():
    """Public, secret-free summary for /healthz and the dashboard."""
    tz = _tz()
    fmt = lambda d: d.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S") if d else None
    out = {"enabled": enabled(), "running": state["started"], "last_check_uae": fmt(state["last_check"]),
           "last_ok_uae": fmt(state["last_ok"]), "shops_ok": state["shops_ok"],
           "shops_failed": state["shops_failed"], "message": state["last_message"]}
    if db.current_user():                      # a logged-in user only sees their own shops
        shops = db.my_shops("AND s.status!='disconnected' AND s.in_reports=1")
        bad = sum(1 for x in shops if x["last_error"])
        out.update(shops_ok=len(shops) - bad, shops_failed=bad,
                   message=f"{bad} shop(s) failed — see Sync status by shop" if bad else f"{len(shops)} shop(s) up to date")
    return out


def _loop():
    while True:
        started = time.monotonic()
        try:
            check_once()
            _maybe_backup(db.now_utc())
        except Exception:
            log.exception("Live sales check crashed (will try again in a minute)")
        time.sleep(max(5, INTERVAL - (time.monotonic() - started)))


def start():
    if state["started"]:
        return
    state["started"] = True
    threading.Thread(target=_loop, daemon=True, name="live-sales-check").start()
