"""Connecting accounts and syncing payments/refunds from Square.

Safety rules built in:
  * Payments/refunds are upserted by Square ID -> re-running a sync never duplicates.
  * Every sync re-checks the last few days (by creation time) AND everything Square
    changed since the last successful sync (by update time), so late completions and
    new refunds are picked up.
  * Rows are never deleted; disconnecting an account keeps its history.
"""
import logging
import threading
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import config, db, security
from . import square_client as sq

log = logging.getLogger("sync")
_lock = threading.Lock()

TOKEN_REFRESH_MARGIN = timedelta(days=7)
CHUNK_DAYS = 30


# ---- helpers ----------------------------------------------------------------
def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_hhmm(s):
    h, m = s.strip().split(":")
    return int(h), int(m)


def business_date(created_at, tz_name, closing):
    """Sales before the cut-off time (local shop time) belong to the previous day.
    Example: cut-off 03:00 -> a sale at 01:30 on 31 Oct counts for 30 Oct."""
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except Exception:
        tz = ZoneInfo("UTC")
    local = parse_ts(created_at).astimezone(tz)
    h, m = parse_hhmm(closing or "00:00")
    cutoff = local.replace(hour=h, minute=m, second=0, microsecond=0)
    d = local.date()
    if local < cutoff:
        d -= timedelta(days=1)
    return d.isoformat()


def _names(key):
    raw = db.get_setting(key) or ""
    return {n.strip().lower() for n in raw.replace("\n", ",").split(",") if n.strip()}


def name_rules():
    """Your own list of "Other" payment names that are card or cash money (Settings).
    In the UAE, Visa taken on a bank terminal is recorded in Square as an "Other" payment,
    so this is how it is counted as card. Matching is exact (not case-sensitive)."""
    return _names("card_other_names"), _names("cash_other_names")


def classify_payment(p, rules=None):
    """Uses only what Square reports plus your own name list. Returns (category, detail)."""
    st = p.get("source_type")
    if st == "CASH":
        return "cash", None
    if st == "CARD":
        brand = ((p.get("card_details") or {}).get("card") or {}).get("card_brand")
        if brand == "SQUARE_GIFT_CARD":
            return "other", "Square gift card"          # not money collected by card
        return "card", brand
    if st == "EXTERNAL":
        ext = p.get("external_details") or {}
        et, src = ext.get("type"), (ext.get("source") or "").strip()
        card_names, cash_names = rules if rules is not None else name_rules()
        if src and src.lower() in card_names:
            return "card", f"Other payment named “{src}” (your card list)"
        if src and src.lower() in cash_names:
            return "cash", f"Other payment named “{src}” (your cash list)"
        if et == "CARD":
            return "card", "External card"
        return "other", f"Other payment: {src or et or 'unnamed'}"
    if st in ("WALLET", "BANK_ACCOUNT", "BUY_NOW_PAY_LATER", "SQUARE_ACCOUNT"):
        return "other", st.replace("_", " ").title()
    return "unclassified", st or "No payment type reported"


REFUND_DESTINATION = {"CASH": "cash", "CARD": "card"}


UTC_NAMES = {"UTC", "Etc/UTC", "GMT", "Etc/GMT", "Etc/UCT", "UCT", "Zulu", "Etc/Zulu", ""}


def shop_tz(shop):
    """The time zone used to decide a sale's business day:
    1) the one you chose for this shop, else 2) Square's location time zone, else
    3) if Square has none set (it then reports UTC), the time zone from your Settings.
    By default ("one_timezone_for_all" = 1) every shop simply uses the Settings time zone
    (Asia/Dubai), so all business days are UAE days."""
    if (db.get_setting("one_timezone_for_all") or "1") == "1":
        return db.get_setting("sync_timezone") or "Asia/Dubai"
    if shop["tz_override"]:
        return shop["tz_override"]
    if (shop["timezone"] or "") not in UTC_NAMES:
        return shop["timezone"]
    return db.get_setting("sync_timezone") or "UTC"


def _shops_with_owner(shop_id=None):
    w, a = db.owner_sql()
    q = f"SELECT s.*, a.user_id AS owner_id FROM shops s JOIN accounts a ON a.id=s.account_id WHERE 1=1{w}"
    if shop_id:
        q += " AND s.id=?"; a = a + [shop_id]
    return db.conn().execute(q, a).fetchall()


def ensure_business_dates():
    """Re-dates stored sales for any shop whose effective time zone changed."""
    for shop in _shops_with_owner():
        with db.as_user(shop["owner_id"]):
            if shop["tz_used"] != shop_tz(shop):
                recompute_business_dates(shop["id"])


def shop_closing(shop):
    return shop["closing_time"] or db.get_setting("default_closing_time") or "00:00"


# ---- tokens -----------------------------------------------------------------
def _save_tokens(account_id, data):
    c = db.conn()
    c.execute("UPDATE accounts SET access_token_enc=?, token_expires_at=? WHERE id=?",
              (security.encrypt(data["access_token"]), data.get("expires_at"), account_id))
    if data.get("refresh_token"):
        c.execute("UPDATE accounts SET refresh_token_enc=? WHERE id=?",
                  (security.encrypt(data["refresh_token"]), account_id))


def valid_token(account, force_refresh=False):
    token = security.decrypt(account["access_token_enc"])
    security.register_secret(token)
    exp = account["token_expires_at"]
    needs = force_refresh or not token or (exp and parse_ts(exp) - db.now_utc() < TOKEN_REFRESH_MARGIN)
    if needs:
        refresh = security.decrypt(account["refresh_token_enc"])
        security.register_secret(refresh)
        if not refresh:
            raise sq.SquareError("No refresh token stored. Reconnect this account.", auth=True)
        try:
            data = sq.refresh_token(refresh)
        except sq.SquareError as e:
            if e.temporary:
                raise
            raise sq.SquareError("Square no longer accepts this connection (access was revoked "
                                 "or expired). Reconnect the account.", auth=True)
        _save_tokens(account["id"], data)
        token = data["access_token"]
    return token


# ---- connect / disconnect ---------------------------------------------------
class AlreadyConnected(Exception):
    pass


def connect_account(code, backfill_days, user_id=None):
    user_id = user_id if user_id is not None else db.current_user()
    data = sq.obtain_token(code)
    token = data["access_token"]
    security.register_secret(token)
    merchant = sq.merchant_me(token)
    merchant_id = data.get("merchant_id") or merchant.get("id")
    name = merchant.get("business_name") or merchant_id
    c = db.conn()
    row = c.execute("SELECT id, user_id FROM accounts WHERE merchant_id=?", (merchant_id,)).fetchone()
    legacy_not_mine = bool(row and row["user_id"] is None and user_id is not None)   # the owner's pre-sign-up account
    if row and ((row["user_id"] is not None and user_id is not None and row["user_id"] != user_id) or legacy_not_mine):
        # Square gives one connection per Square account for this website; another user has it.
        # Nothing is saved, and the other user's connection keeps working.
        raise AlreadyConnected(f"The Square account “{name}” is already connected by another user of this website. "
                               "It can only be connected to one user at a time — ask that person to remove it first.")
    # First business date to import (whole days only — never a partial first day)
    start = (db.now_utc().date() - timedelta(days=backfill_days)).isoformat()
    if row:
        account_id = row["id"]
        c.execute("UPDATE accounts SET business_name=?, status='active', last_error=NULL, user_id=COALESCE(user_id, ?), "
                  "backfill_days=?, backfill_done=CASE WHEN ?<history_start THEN 0 ELSE backfill_done END, "
                  "history_start=MIN(history_start, ?) WHERE id=?",
                  (name, user_id, backfill_days, start, start, account_id))
    else:
        cur = c.execute("INSERT INTO accounts(merchant_id, business_name, display_name, backfill_days, "
                        "backfill_done, history_start, created_at, user_id) VALUES (?,?,?,?,?,?,?,?)",
                        (merchant_id, name, name, backfill_days, 0 if backfill_days > 0 else 1, start, db.now_iso(),
                         user_id))
        account_id = cur.lastrowid
    _save_tokens(account_id, data)
    refresh_locations(account_id, token)
    return account_id


def refresh_locations(account_id, token):
    c = db.conn()
    for loc in sq.list_locations(token):
        existing = c.execute("SELECT id FROM shops WHERE location_id=?", (loc["id"],)).fetchone()
        if existing:
            c.execute("UPDATE shops SET square_name=?, timezone=?, currency=?, location_status=?, "
                      "status=CASE WHEN status='disconnected' THEN 'active' ELSE status END WHERE id=?",
                      (loc.get("name"), loc.get("timezone") or "UTC", loc.get("currency"),
                       loc.get("status"), existing["id"]))
        else:
            acc_name = (c.execute("SELECT business_name FROM accounts WHERE id=?", (account_id,)).fetchone() or [""])[0] or ""
            is_test = ((loc.get("name") or "").strip().lower() in db.TEST_SHOP_NAMES
                       or acc_name.strip().lower() in db.TEST_SHOP_NAMES)
            c.execute("INSERT INTO shops(account_id, location_id, square_name, display_name, timezone, "
                      "currency, location_status, in_reports) VALUES (?,?,?,?,?,?,?,?)",
                      (account_id, loc["id"], loc.get("name"), loc.get("name"),
                       loc.get("timezone") or "UTC", loc.get("currency"), loc.get("status"), 0 if is_test else 1))
    ensure_business_dates()            # Square's time zone for a shop may have changed


def disconnect_account(account_id):
    """Revoke access at Square, then erase the stored tokens. Sales history is kept."""
    c = db.conn()
    acc = db.my_account(account_id)
    if not acc:
        return "Account not found."
    message = "Access revoked at Square and tokens deleted from this app."
    try:
        sq.revoke(acc["merchant_id"])
    except sq.SquareError as e:
        if e.status in (400, 401, 404):
            message = ("Square reported the access was already revoked. Tokens deleted from this app.")
        else:
            return f"Could not reach Square to revoke access ({e}). Nothing was changed — please try again."
    c.execute("UPDATE accounts SET access_token_enc=NULL, refresh_token_enc=NULL, token_expires_at=NULL, "
              "status='disconnected', last_error=NULL WHERE id=?", (account_id,))
    c.execute("UPDATE shops SET status='disconnected' WHERE account_id=?", (account_id,))
    return message


def delete_account(account_id, revoke_required=True):
    """Removes a Square account completely: revokes access at Square (if still connected),
    then deletes its shops and every stored sale and refund. Returns a list of problems.
    revoke_required=True: if Square can't be reached, nothing is deleted (try again later)."""
    acc = db.my_account(account_id)
    if not acc:
        return ["Account not found."]
    # Wait for any running sync, so sales it downloaded can't be written back after deleting.
    if not _lock.acquire(timeout=120):
        return ["A sync is running for the website right now — please try again in a minute. Nothing was deleted."]
    try:
        return _delete_account_locked(acc, revoke_required)
    finally:
        _lock.release()


def _delete_account_locked(acc, revoke_required):
    c = db.conn()
    account_id = acc["id"]
    problems = []
    if acc["status"] != "disconnected" and (acc["access_token_enc"] or acc["refresh_token_enc"]):
        try:
            sq.revoke(acc["merchant_id"])
        except sq.SquareError as e:
            if e.status not in (400, 401, 404):
                if revoke_required:
                    return [f"Could not reach Square to revoke access ({e}). Nothing was deleted — please try again."]
                problems.append(f"“{acc['display_name']}”: Square could not be reached to revoke access; "
                                "the stored login was deleted anyway. You can also remove the app in your Square Dashboard.")
    _queue_drop_account(account_id)
    c.execute("BEGIN IMMEDIATE")
    try:
        locs = [r[0] for r in c.execute("SELECT location_id FROM shops WHERE account_id=?", (account_id,))]
        c.execute("DELETE FROM payments WHERE account_id=?", (account_id,))
        c.execute("DELETE FROM refunds WHERE account_id=?", (account_id,))
        for loc in locs:                                   # rows saved under the shop, just in case
            c.execute("DELETE FROM payments WHERE location_id=?", (loc,))
            c.execute("DELETE FROM refunds WHERE location_id=?", (loc,))
        c.execute("DELETE FROM shops WHERE account_id=?", (account_id,))
        c.execute("DELETE FROM accounts WHERE id=?", (account_id,))
        c.execute("COMMIT")
    except Exception:
        c.execute("ROLLBACK")
        raise
    return problems


# ---- syncing ----------------------------------------------------------------
def _upsert_payment(account_id, shop, p, now):
    amt = (p.get("total_money") or p.get("amount_money") or {})
    category, detail = classify_payment(p)
    ext = p.get("external_details") or {}
    db.conn().execute(
        "INSERT INTO payments(payment_id, account_id, location_id, created_at, updated_at, status, source_type, "
        "detail, category, amount, currency, business_date, synced_at, ext_type, ext_source) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(payment_id) DO UPDATE SET updated_at=excluded.updated_at, status=excluded.status, "
        "source_type=excluded.source_type, detail=excluded.detail, category=excluded.category, "
        "ext_type=excluded.ext_type, ext_source=excluded.ext_source, "
        "amount=excluded.amount, currency=excluded.currency, business_date=excluded.business_date, "
        "synced_at=excluded.synced_at "
        "WHERE payments.updated_at IS NOT excluded.updated_at OR payments.status IS NOT excluded.status "
        "OR payments.amount IS NOT excluded.amount OR payments.category IS NOT excluded.category "
        "OR payments.business_date IS NOT excluded.business_date OR payments.currency IS NOT excluded.currency",
        (p["id"], account_id, shop["location_id"], p["created_at"], p.get("updated_at"), p.get("status"),
         p.get("source_type"), detail, category, int(amt.get("amount") or 0),
         amt.get("currency") or shop["currency"] or "", business_date(p["created_at"], shop_tz(shop), shop_closing(shop)), now,
         ext.get("type"), (ext.get("source") or "").strip() or None))


def reclassify_other_payments():
    """Re-applies your card/cash name lists to stored "Other" payments and their refunds
    (runs when you change those lists in Settings). History is updated, never deleted."""
    c = db.conn()
    rules = name_rules()
    w, a = db.owner_sql("user_id")
    mine = f"account_id IN (SELECT id FROM accounts WHERE 1=1{w})"
    rows = c.execute(f"SELECT payment_id, ext_type, ext_source FROM payments WHERE source_type='EXTERNAL' AND {mine}",
                     a).fetchall()
    for r in rows:
        p = {"source_type": "EXTERNAL", "external_details": {"type": r["ext_type"], "source": r["ext_source"]}}
        cat, detail = classify_payment(p, rules)
        c.execute("UPDATE payments SET category=?, detail=? WHERE payment_id=?", (cat, detail, r["payment_id"]))
    c.execute("UPDATE refunds SET category=(SELECT category FROM payments p WHERE p.payment_id=refunds.payment_id) "
              f"WHERE payment_id IN (SELECT payment_id FROM payments WHERE source_type='EXTERNAL' AND {mine})", a)
    return len(rows)


def other_payment_names():
    """The "Other" payment names found in your Square data, with counts — shown in Settings."""
    w, a = db.owner_sql("user_id")
    return db.conn().execute(
        "SELECT COALESCE(ext_source, ext_type, 'unnamed') AS name, category, COUNT(*) AS n, currency, SUM(amount) AS total "
        f"FROM payments WHERE source_type='EXTERNAL' AND status='COMPLETED' "
        f"AND account_id IN (SELECT id FROM accounts WHERE 1=1{w}) GROUP BY 1, 2, 4 ORDER BY n DESC", a).fetchall()


def _refund_category(token, r, cache):
    pid = r.get("payment_id")
    if pid:
        if cache.get(pid):
            return cache[pid]
        row = db.conn().execute("SELECT category FROM payments WHERE payment_id=?", (pid,)).fetchone()
        if row:
            return row["category"]
        if pid not in cache:
            try:
                p = sq.get_payment(token, pid)
                cache[pid] = classify_payment(p)[0] if p else None
            except sq.SquareError as e:
                if e.temporary or e.auth:
                    raise
                cache[pid] = None
        if cache[pid]:
            return cache[pid]
    return REFUND_DESTINATION.get(r.get("destination_type"), "other" if r.get("destination_type") else "unclassified")


def _upsert_refund(account_id, shop, r, category, now):
    amt = r.get("amount_money") or {}
    db.conn().execute(
        "INSERT INTO refunds(refund_id, account_id, location_id, payment_id, created_at, updated_at, status, "
        "destination_type, category, amount, currency, business_date, synced_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(refund_id) DO UPDATE SET updated_at=excluded.updated_at, status=excluded.status, "
        "destination_type=excluded.destination_type, category=excluded.category, amount=excluded.amount, "
        "currency=excluded.currency, business_date=excluded.business_date, synced_at=excluded.synced_at "
        "WHERE refunds.updated_at IS NOT excluded.updated_at OR refunds.status IS NOT excluded.status "
        "OR refunds.amount IS NOT excluded.amount OR refunds.category IS NOT excluded.category "
        "OR refunds.business_date IS NOT excluded.business_date OR refunds.currency IS NOT excluded.currency",
        (r["id"], account_id, shop["location_id"], r.get("payment_id"), r["created_at"], r.get("updated_at"),
         r.get("status"), r.get("destination_type"), category, int(amt.get("amount") or 0),
         amt.get("currency") or shop["currency"] or "", business_date(r["created_at"], shop_tz(shop), shop_closing(shop)), now))


# Progress of "import older sales" per account, for the progress bars on Square accounts.
# In memory on purpose: it only describes the import running in this process right now.
PROGRESS = {}            # account_id -> {"state": queued|importing|done|error, "done": n, "total": n, ...}
_plock = threading.Lock()


def set_progress(account_id, **kw):
    with _plock:
        cur = PROGRESS.setdefault(account_id, {"state": "queued", "done": 0, "total": 0})
        cur.update(kw)
        cur["at"] = db.now_iso()


def progress_of(account_id):
    with _plock:
        p = PROGRESS.get(account_id)
        return dict(p) if p else None


def repair_after_restart():
    """Run once when the website starts. A restart stops any sync that was running:
    - such runs are marked as stopped (not "running" forever);
    - an unfinished import of older sales keeps its "stored from" date at what is really stored, so the
      Dashboard says those days aren't imported yet instead of showing 0. (The import itself carries on
      with the next collection, or when "Import older sales" is pressed again.)"""
    c = db.conn()
    c.execute("UPDATE sync_runs SET status='error', finished_at=?, message=? WHERE finished_at IS NULL",
              (db.now_iso(), "Stopped because the website restarted. It continues with the next collection."))
    for a in c.execute("SELECT id, history_start FROM accounts WHERE backfill_done=0").fetchall():
        row = c.execute("SELECT MIN(business_date) d FROM payments WHERE account_id=? AND status='COMPLETED'",
                        (a["id"],)).fetchone()
        if row["d"] and a["history_start"] and row["d"] > a["history_start"]:
            c.execute("UPDATE accounts SET history_start=? WHERE id=?", (row["d"], a["id"]))
            log.warning("Account %s: import of older sales did not finish; stored-from kept at %s", a["id"], row["d"])


def _backfill_start(account):
    """First business day a running import of older sales goes back to (None = no import running)."""
    if account["backfill_done"] or not account["backfill_days"]:
        return None
    return (db.now_utc().date() - timedelta(days=account["backfill_days"])).isoformat()


def _windows(account, shop, now):
    """(kind, begin, end) time windows this sync must cover for one shop."""
    wins = []
    if not account["backfill_done"] and account["backfill_days"] > 0:
        # +3 days so time zones and the cut-off time never clip the first business day
        start = now - timedelta(days=account["backfill_days"] + 3)
        while start < now:
            end = min(start + timedelta(days=CHUNK_DAYS), now)
            wins.append(("created", start, end))
            start = end
    else:
        resync = int(db.get_setting("resync_days") or 3)
        wins.append(("created", now - timedelta(days=resync + 1), now))
    last_ok = shop["last_success_at"]
    if last_ok:
        wins.append(("updated", parse_ts(last_ok) - timedelta(days=2), now))
    return wins


def _sync_shop(account, shop, token, windows=None, light=False, on_window=None):
    """Downloads one shop's payments/refunds for the given time windows and saves them.
    light=True is the every-minute check: it only records the shop as OK when something
    is wrong to clear, so an unchanged day causes no database writes at all.
    Returns (payments checked, refunds checked, rows changed)."""
    now = db.now_utc()
    stamp = iso(now)
    loc = shop["location_id"]
    first_day = account["history_start"] or ""
    bf = _backfill_start(account)                   # an import of older sales reaches back further
    if bf and (not first_day or bf < first_day):
        first_day = bf
    closing = shop_closing(shop)
    in_range = lambda x: business_date(x["created_at"], shop_tz(shop), closing) >= first_day
    wins = list(windows if windows is not None else _windows(account, shop, now))
    # A long import (many 30-day pieces) is downloaded and saved one piece at a time, so memory stays
    # small however many years are imported. Normal syncs stay a single all-or-nothing step.
    groups = [[w] for w in wins] if len(wins) > 3 else [wins]
    n_pay = n_ref = changed = 0
    for gi, group in enumerate(groups):
        payments, refunds = {}, {}
        # 1) Download (network), de-duplicating by Square ID.
        for kind, b, e in group:
            end = None if e >= now else iso(e)          # open-ended = "up to Square's current time"
            kw = {"begin": iso(b), "end": end} if kind == "created" else {"updated_begin": iso(b), "updated_end": end}
            for p in sq.list_payments(token, loc, **kw):
                # Skip payments older than the chosen import period (e.g. an old sale that was
                # refunded today) so history never contains partial days.
                if p.get("location_id", loc) == loc and in_range(p):
                    payments[p["id"]] = p
            for r in sq.list_refunds(token, loc, **kw):
                if r.get("location_id", loc) == loc and in_range(r):
                    refunds[r["id"]] = r
        # 2) Work out each refund's original payment type (may call Square, so before writing).
        cache = {pid: classify_payment(p)[0] for pid, p in payments.items()}
        ref_cats = {rid: _refund_category(token, r, cache) for rid, r in refunds.items()}
        # 3) Write in one short transaction: all-or-nothing per step.
        last = gi == len(groups) - 1
        c = db.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            before = c.total_changes
            for p in payments.values():
                _upsert_payment(account["id"], shop, p, stamp)
            for rid, r in refunds.items():
                _upsert_refund(account["id"], shop, r, ref_cats[rid], stamp)
            changed += c.total_changes - before
            if last and not light:
                c.execute("UPDATE shops SET last_sync_at=?, last_success_at=?, last_error=NULL, status='active' WHERE id=?",
                          (stamp, stamp, shop["id"]))
            elif last and (shop["last_error"] or shop["status"] == "error"):
                c.execute("UPDATE shops SET last_error=NULL, status='active' WHERE id=?", (shop["id"],))
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
        n_pay += len(payments); n_ref += len(refunds)
        if on_window:
            on_window(len(group))
    return n_pay, n_ref, changed


def sync_account(account_id):
    """Returns (ok, message). Never raises. Runs with the account owner's settings."""
    account = db.my_account(account_id)
    if not account or account["status"] == "disconnected":
        return True, "skipped (disconnected)"
    with db.as_user(account["user_id"]):
        return _sync_account(account)


def _sync_account(account):
    c = db.conn()
    account_id = account["id"]
    stamp = db.now_iso()
    try:
        token = valid_token(account)
        try:
            refresh_locations(account_id, token)
        except sq.SquareError as e:
            if not e.auth:
                raise
            token = valid_token(account, force_refresh=True)   # 401 -> refresh once, then retry
            refresh_locations(account_id, token)
    except Exception as e:
        msg = security.redact(str(e))
        c.execute("UPDATE accounts SET status='error', last_error=?, last_sync_at=? WHERE id=?", (msg, stamp, account_id))
        c.execute("UPDATE shops SET last_error=?, last_sync_at=? WHERE account_id=? AND status!='disconnected'",
                  (msg, stamp, account_id))
        log.error("Account %s (%s) failed: %s", account_id, account["display_name"], msg)
        return False, msg

    errors = []
    shops = c.execute("SELECT * FROM shops WHERE account_id=? AND status!='disconnected'", (account_id,)).fetchall()
    bf = _backfill_start(account)
    hook = None
    if bf:
        now = db.now_utc()
        set_progress(account_id, state="importing", done=0, since=bf,
                     total=sum(len(_windows(account, s_, now)) for s_ in shops) or 1)
        def hook(n):
            with _plock:
                PROGRESS[account_id]["done"] = PROGRESS[account_id].get("done", 0) + n
    for shop in shops:
        try:
            n_pay, n_ref, _ = _sync_shop(account, shop, token, on_window=hook)
            log.info("Synced %s: %d payments, %d refunds checked", shop["display_name"], n_pay, n_ref)
        except Exception as e:
            msg = security.redact(str(e))
            if getattr(e, "temporary", False):
                msg += " — temporary problem; it will be retried automatically."
            c.execute("UPDATE shops SET status='error', last_error=?, last_sync_at=? WHERE id=?", (msg, stamp, shop["id"]))
            errors.append(f"{shop['display_name']}: {msg}")
            log.error("Shop %s failed: %s", shop["display_name"], msg)

    if errors:
        c.execute("UPDATE accounts SET status='error', last_error=?, last_sync_at=? WHERE id=?",
                  ("; ".join(errors), stamp, account_id))
        if bf:
            set_progress(account_id, state="error", message="; ".join(errors))
        return False, "; ".join(errors)
    # Only now do the older days count as complete (until then the dashboard says they aren't stored).
    c.execute("UPDATE accounts SET status='active', last_error=NULL, last_sync_at=?, last_success_at=?, backfill_done=1, "
              "history_start=CASE WHEN ? IS NOT NULL AND (history_start IS NULL OR ? < history_start) THEN ? "
              "ELSE history_start END WHERE id=?", (stamp, stamp, bf, bf, bf, account_id))
    if bf:
        with _plock:
            total = PROGRESS.get(account_id, {}).get("total", 1)
        set_progress(account_id, state="done", done=total, total=total, since=bf)
    return True, "ok"


def sync_all(trigger="manual", account_ids=None, user_id=None, wait=False):
    """Sync the accounts of one user (or of the user this code runs as). Run as the system
    (no user), it syncs only accounts that don't belong to a user yet (from before sign-up).
    Only one sync runs at a time on the whole website."""
    uid = user_id if user_id is not None else db.current_user()
    if not _lock.acquire(blocking=wait, timeout=-1 if not wait else 900):
        return False, "A sync is already running."
    try:
        result = _run_job(trigger, account_ids, uid)
    finally:
        _lock.release()
    _after_job(uid)
    return result


def _after_job(uid):
    """Outside the sync lock, so live checks and other users aren't held up."""
    if uid:
        try:
            from . import onedrive
            onedrive.upload_for_user(uid, force=True)       # new numbers -> the OneDrive Excel files
        except Exception:
            log.exception("OneDrive update after sync failed")


def _run_job(trigger, account_ids, uid):
    c = db.conn()
    with db.as_user(uid):
        run = c.execute("INSERT INTO sync_runs(trigger, started_at, status, user_id) VALUES (?,?, 'running', ?)",
                        (trigger, db.now_iso(), uid)).lastrowid
        _running["user"] = uid
        try:
            if account_ids:
                ids = account_ids
            elif uid is None:
                ids = [r["id"] for r in db.conn().execute("SELECT id FROM accounts WHERE user_id IS NULL "
                                                          "AND status!='disconnected' AND sync_enabled=1")]
            else:
                ids = [r["id"] for r in db.my_accounts("AND status!='disconnected' AND sync_enabled=1")]
            results = [(i,) + sync_account(i) for i in ids]
            failed = [r for r in results if not r[1]]
            from . import backup
            if backup.enabled() and not backup.backup_now("collection"):
                log.error("Backup after collection failed: %s", backup.state["message"])   # shown to the site owner
            status = "ok" if not failed else "error"
            msg = "All shops synced." if not failed else " | ".join(r[2] for r in failed)
            c.execute("UPDATE sync_runs SET finished_at=?, status=?, message=? WHERE id=?",
                      (db.now_iso(), status, msg, run))
            if failed:
                from . import audit
                audit.record("sync_failed", msg, user=None, workspace_id=uid)
        finally:
            _running["user"] = None
    return not failed, msg


# ---- background queue: "Sync now" / first import, one job at a time ------------------
_queue = []                     # [(user_id, trigger, account_ids)]
_qlock = threading.Lock()
_running = {"user": None}
_worker_busy = {"on": False}                 # True while the first queued job is being worked on
_worker = {"thread": None}


def _queue_drop_account(account_id):
    """A deleted account is taken out of waiting jobs (a job left with no accounts is dropped)."""
    with _qlock:
        start = 1 if _worker_busy["on"] else 0
        keep = _queue[:start]
        for u, t, ids in _queue[start:]:
            if ids and account_id in ids:
                ids = [x for x in ids if x != account_id]
                if not ids:
                    continue
            keep.append((u, t, ids))
        _queue[:] = keep


def sync_in_background(trigger, account_ids=None, user_id=None):
    """Queues a sync for this user (a user never has two queued). Returns True if queued."""
    uid = user_id if user_id is not None else db.current_user()
    with _qlock:
        # the same job is never waiting twice; a different one (e.g. a newly connected account) is queued
        waiting = _queue[1:] if _worker_busy["on"] else _queue
        if any(u == uid and (ids or None) == (account_ids or None) for u, _, ids in waiting):
            return False
        _queue.append((uid, trigger, account_ids))
        if not (_worker["thread"] and _worker["thread"].is_alive()):
            _worker["thread"] = threading.Thread(target=_work, daemon=True, name="sync-queue")
            _worker["thread"].start()
    return True


def _work():
    while True:
        with _qlock:
            if not _queue:
                _worker["thread"] = None
                return
            uid, trigger, ids = _queue[0]
            _worker_busy["on"] = True
        try:
            with _lock:
                _run_job(trigger, ids, uid)
            _after_job(uid)
        except Exception:
            log.exception("Background sync failed")
        finally:
            with _qlock:
                _queue.pop(0)
                _worker_busy["on"] = False


def is_running(user_id=None):
    """Is a sync running or waiting (for this user; None = anyone)?"""
    with _qlock:
        queued = [u for u, _, _ in _queue]
    if user_id is None:
        return bool(queued) or _lock.locked()
    return user_id in queued or _running["user"] == user_id


def recompute_business_dates(shop_id=None):
    """Re-assign business dates after a closing-time change (uses stored timestamps)."""
    c = db.conn()
    for shop in _shops_with_owner(shop_id):
        with db.as_user(shop["owner_id"]):
            closing = shop_closing(shop)
            tz = shop_tz(shop)
        for table, key in (("payments", "payment_id"), ("refunds", "refund_id")):
            rows = c.execute(f"SELECT {key} AS k, created_at FROM {table} WHERE location_id=?", (shop["location_id"],)).fetchall()
            c.executemany(f"UPDATE {table} SET business_date=? WHERE {key}=?",
                          [(business_date(r["created_at"], tz, closing), r["k"]) for r in rows])
        c.execute("UPDATE shops SET tz_used=? WHERE id=?", (tz, shop["id"]))
