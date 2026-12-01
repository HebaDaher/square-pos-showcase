"""SQLite storage. Payments and refunds are stored by their Square ID (primary key),
so repeating a sync updates rows instead of adding duplicates. Nothing here ever
deletes sales history."""
import contextvars
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

from . import config

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS oauth_states (
    state TEXT PRIMARY KEY, created_at TEXT NOT NULL, backfill_days INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    merchant_id TEXT UNIQUE NOT NULL,
    business_name TEXT,
    display_name TEXT,
    access_token_enc TEXT,
    refresh_token_enc TEXT,
    token_expires_at TEXT,
    status TEXT NOT NULL DEFAULT 'active',      -- active | error | disconnected
    last_error TEXT,
    last_sync_at TEXT,
    last_success_at TEXT,
    backfill_days INTEGER NOT NULL DEFAULT 0,
    backfill_done INTEGER NOT NULL DEFAULT 0,
    sync_enabled INTEGER NOT NULL DEFAULT 1,     -- 0 = keep history but stop collecting
    history_start TEXT,                          -- first business date imported (YYYY-MM-DD)
    created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS shops (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    location_id TEXT UNIQUE NOT NULL,
    square_name TEXT,
    display_name TEXT,
    timezone TEXT NOT NULL DEFAULT 'UTC',
    currency TEXT,
    closing_time TEXT,                           -- NULL = use default setting
    tz_override TEXT,                            -- your choice; NULL = Square's time zone
    tz_used TEXT,                                -- time zone the stored business dates were computed with
    location_status TEXT,
    status TEXT NOT NULL DEFAULT 'active',       -- active | error | disconnected
    last_error TEXT,
    last_sync_at TEXT,
    last_success_at TEXT);

CREATE TABLE IF NOT EXISTS payments (
    payment_id TEXT PRIMARY KEY,
    account_id INTEGER NOT NULL,
    location_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT,
    status TEXT,
    source_type TEXT,
    detail TEXT,                                 -- e.g. external type / card brand
    ext_type TEXT,                               -- EXTERNAL payments: Square's type (CARD, OTHER, ...)
    ext_source TEXT,                             -- EXTERNAL payments: the payment name staff picked, e.g. "Visa"
    category TEXT NOT NULL,                      -- cash | card | other | unclassified
    amount INTEGER NOT NULL,                     -- smallest currency unit (cents)
    currency TEXT NOT NULL,
    business_date TEXT NOT NULL,
    synced_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_pay_loc_date ON payments(location_id, business_date);

CREATE TABLE IF NOT EXISTS refunds (
    refund_id TEXT PRIMARY KEY,
    account_id INTEGER NOT NULL,
    location_id TEXT NOT NULL,
    payment_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT,
    status TEXT,
    destination_type TEXT,
    category TEXT NOT NULL,                      -- cash | card | other | unclassified
    amount INTEGER NOT NULL,
    currency TEXT NOT NULL,
    business_date TEXT NOT NULL,
    synced_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_ref_loc_date ON refunds(location_id, business_date);

CREATE TABLE IF NOT EXISTS live_links (            -- private links Excel refreshes from
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash TEXT UNIQUE NOT NULL,             -- only a fingerprint of the link is kept, never the link itself
    name TEXT NOT NULL,
    config TEXT NOT NULL,                        -- JSON: shops, period, range, refunds
    created_at TEXT NOT NULL,
    last_used_at TEXT);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger TEXT, started_at TEXT, finished_at TEXT, status TEXT, message TEXT);

CREATE TABLE IF NOT EXISTS users (                 -- people who sign up with email + password
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT UNIQUE NOT NULL COLLATE NOCASE,
    password_hash TEXT NOT NULL,                 -- scrypt hash; the password itself is never stored
    verified_at TEXT,                            -- NULL until the email link is clicked
    session_version INTEGER NOT NULL DEFAULT 1,  -- bumped on password change: logs out other devices
    created_at TEXT NOT NULL,
    last_login_at TEXT);

CREATE TABLE IF NOT EXISTS user_settings (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    key TEXT NOT NULL, value TEXT NOT NULL,
    PRIMARY KEY (user_id, key));

CREATE TABLE IF NOT EXISTS email_tokens (          -- email confirmation and password-reset links
    token_hash TEXT PRIMARY KEY,                 -- only a fingerprint of the link is kept
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    purpose TEXT NOT NULL,                       -- verify | reset
    expires_at TEXT NOT NULL,
    used_at TEXT);

CREATE TABLE IF NOT EXISTS sessions (              -- one row per logged-in browser; deleting it logs that browser out
    id_hash TEXT PRIMARY KEY,                    -- SHA-256 of the random session id in the cookie
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    ip TEXT, user_agent TEXT);

CREATE TABLE IF NOT EXISTS auth_limits (          -- wrong passwords / codes and emails sent, kept across restarts
    key TEXT PRIMARY KEY, count INTEGER NOT NULL, first_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS member_shops (          -- which shops a team member may see
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    shop_id INTEGER NOT NULL,
    PRIMARY KEY (user_id, shop_id));

CREATE TABLE IF NOT EXISTS audit_log (             -- who did what; never passwords, tokens or amounts
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    workspace_id INTEGER,                        -- whose data it concerns (the owner's user id)
    user_id INTEGER, email TEXT,
    event TEXT NOT NULL, detail TEXT, ip TEXT);
CREATE INDEX IF NOT EXISTS ix_audit_ws ON audit_log(workspace_id, id);

CREATE TABLE IF NOT EXISTS onedrive (              -- one OneDrive connection per user
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    ms_name TEXT,                                -- Microsoft account shown to the user (email/name)
    access_token_enc TEXT,
    refresh_token_enc TEXT,
    token_expires_at TEXT,
    connected_at TEXT NOT NULL,
    last_upload_at TEXT,
    last_attempt_at TEXT,
    last_error TEXT,
    last_hashes TEXT NOT NULL DEFAULT '{}',      -- file name -> fingerprint of what was last uploaded
    folder_url TEXT);
"""

DEFAULT_SETTINGS = {
    "sync_time": "06:00",              # default collection time
    "schedule": '{"0":"06:00","1":"06:00","2":"06:00","3":"06:00","4":"06:00","5":"06:00","6":"06:00"}',  # Mon=0 .. Sun=6, "" = no collection that day
    "card_other_names": "",            # "Other" payment names that are card money, e.g. "Visa, Mastercard"
    "cash_other_names": "",
    "sync_timezone": "Asia/Dubai",     # time zone of the sync time above
    "default_closing_time": "00:00",   # business-day cut-off (local shop time)
    "resync_days": "3",                # each sync re-checks this many recent days
    "default_backfill_days": "90",
    "fx_method": "none",               # none | fixed
    "fx_base": "",
    "fx_rates": "{}",
    "last_scheduled_run": "",
    "one_timezone_for_all": "1",       # 1 = every shop's business day uses the time zone above (UAE)
    "live_sync_enabled": "1",          # 1 = check Square for new sales every minute
}

# What a brand-new user starts with (UAE-friendly; every value can be changed in Settings).
NEW_USER_SETTINGS = {
    "schedule": json.dumps({str(d): "23:59" for d in range(7)}),
    "sync_time": "23:59",
    "card_other_names": "Visa, Mastercard, Card, Credit Card, Debit Card, Record Card Payment",
    "sync_timezone": "Asia/Dubai",
    "one_timezone_for_all": "1",
}

# Settings that belong to the whole website, not to one user.
SYSTEM_KEYS = {"test_shops_hidden", "owner_claimed", "housekeeping_date"}

# ---- whose data is this? -------------------------------------------------------------
# Every web request and every background job runs "as" one user. Queries that read shops,
# sales, links or settings only see that user's rows. None = the system itself (background
# jobs that loop over everyone); 0 = nobody (a visitor who is not logged in).
_user = contextvars.ContextVar("user_id", default=None)


def current_user():
    return _user.get()


def set_user(uid):
    return _user.set(uid)


def reset_user(token):
    _user.reset(token)


@contextmanager
def as_user(uid):
    tok = _user.set(uid)
    try:
        yield
    finally:
        _user.reset(tok)


_shops = contextvars.ContextVar("allowed_shops", default=None)   # None = all of the owner's shops


def allowed_shops():
    return _shops.get()


def set_allowed_shops(ids):
    return _shops.set(None if ids is None else frozenset(ids))


def reset_allowed_shops(tok):
    _shops.reset(tok)


def shop_sql(col="s.id"):
    """Extra filter for a team member: only the shops the owner gave them."""
    ids = _shops.get()
    if ids is None:
        return "", []
    if not ids:
        return " AND 0", []
    return f" AND {col} IN ({','.join('?' * len(ids))})", sorted(ids)


def owner_sql(col="a.user_id"):
    """(' AND <col>=?', [uid]) when running as a user, else ('', []) for the system."""
    uid = _user.get()
    if uid is None:
        return "", []
    return f" AND {col}=?", [uid]


def my_account(account_id):
    w, a = owner_sql("user_id")
    return conn().execute(f"SELECT * FROM accounts WHERE id=?{w}", [account_id] + a).fetchone()


def my_shop(shop_id):
    w, a = owner_sql()
    w2, a2 = shop_sql()
    return conn().execute(f"SELECT s.*, a.user_id AS user_id FROM shops s JOIN accounts a ON a.id=s.account_id "
                          f"WHERE s.id=?{w}{w2}", [shop_id] + a + a2).fetchone()


SHOP_ORDER = "s.sort_order, a.display_name, s.display_name"   # one shop order everywhere (owner can change it)


def shop_order_key(s):
    """Sort key matching SHOP_ORDER, for rows that carry sort_order, account_name and display_name."""
    return (s["sort_order"] or 0, s["account_name"] or "", s["display_name"] or "")


def my_shops(extra="", args=()):
    w, a = owner_sql()
    w2, a2 = shop_sql()
    return conn().execute(f"SELECT s.*, a.display_name AS account_name, a.user_id AS user_id FROM shops s "
                          f"JOIN accounts a ON a.id=s.account_id WHERE 1=1{w}{w2} {extra} "
                          f"ORDER BY {SHOP_ORDER}", a + a2 + list(args)).fetchall()


def my_accounts(extra="", args=()):
    w, a = owner_sql("user_id")
    w2, a2 = shop_sql("id")
    if w2:                                       # a team member: only accounts that hold one of their shops
        w2 = f" AND id IN (SELECT account_id FROM shops s WHERE 1=1{shop_sql()[0]})"
    return conn().execute(f"SELECT * FROM accounts WHERE 1=1{w}{w2} {extra}", a + a2 + list(args)).fetchall()


def now_utc():
    return datetime.now(timezone.utc).replace(microsecond=0)


def now_iso():
    return now_utc().isoformat().replace("+00:00", "Z")


def conn():
    c = getattr(_local, "conn", None)
    if c is None:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(config.DB_PATH, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA foreign_keys=ON")
        _local.conn = c
    return c


MIGRATIONS = [
    "ALTER TABLE payments ADD COLUMN ext_type TEXT",
    "ALTER TABLE payments ADD COLUMN ext_source TEXT",
    "ALTER TABLE accounts ADD COLUMN sync_enabled INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE shops ADD COLUMN tz_override TEXT",
    "ALTER TABLE shops ADD COLUMN tz_used TEXT",
    "ALTER TABLE shops ADD COLUMN in_reports INTEGER NOT NULL DEFAULT 1",   # 0 = hidden from reports/Excel by default
    "ALTER TABLE accounts ADD COLUMN user_id INTEGER REFERENCES users(id)",
    "ALTER TABLE live_links ADD COLUMN user_id INTEGER REFERENCES users(id)",
    "ALTER TABLE sync_runs ADD COLUMN user_id INTEGER",
    "ALTER TABLE oauth_states ADD COLUMN user_id INTEGER",
    "ALTER TABLE oauth_states ADD COLUMN kind TEXT NOT NULL DEFAULT 'square'",
    "CREATE INDEX IF NOT EXISTS ix_acc_user ON accounts(user_id)",
    "ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'owner'",     # owner | member
    "ALTER TABLE users ADD COLUMN workspace_id INTEGER",                   # members: the owner they work for
    "ALTER TABLE users ADD COLUMN mfa_secret_enc TEXT",                    # 2-step verification (encrypted)
    "ALTER TABLE users ADD COLUMN mfa_enabled_at TEXT",
    "ALTER TABLE users ADD COLUMN mfa_recovery TEXT",                      # JSON list of hashed one-time codes
    "ALTER TABLE users ADD COLUMN mfa_last_step INTEGER",                  # stops a code being used twice
    "ALTER TABLE shops ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0",  # owner's chosen shop order (0 = not set)
    "ALTER TABLE email_tokens ADD COLUMN new_email TEXT",                   # email-change links: the address to switch to
    "ALTER TABLE email_tokens ADD COLUMN keep_session TEXT",                # set = log out other devices on confirm (keeps this one)
    # expense management (app/expenses.py); sales access stays exactly as before for everyone
    "ALTER TABLE users ADD COLUMN expense_role TEXT",                      # NULL | manager | accountant | staff
    "ALTER TABLE users ADD COLUMN sales_access INTEGER NOT NULL DEFAULT 1",  # 0 = expense-only login
    "ALTER TABLE users ADD COLUMN payroll_access INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE users ADD COLUMN partner_access INTEGER NOT NULL DEFAULT 0",
]

TEST_SHOP_NAMES = ("test",)           # test shops kept out of reports unless you switch them back on


def init():
    c = conn()
    c.executescript(SCHEMA)
    for m in MIGRATIONS:          # upgrades an older database in place; harmless if already done
        try:
            c.execute(m)
        except sqlite3.OperationalError:
            pass
    for k, v in DEFAULT_SETTINGS.items():
        c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
    if get_setting("test_shops_hidden") != "1":      # one time only, so you can switch it back on later
        marks = ",".join("?" * len(TEST_SHOP_NAMES))
        c.execute(f"UPDATE shops SET in_reports=0 WHERE lower(trim(display_name)) IN ({marks}) "
                  f"OR lower(trim(square_name)) IN ({marks}) OR account_id IN "
                  f"(SELECT id FROM accounts WHERE lower(trim(business_name)) IN ({marks}))", TEST_SHOP_NAMES * 3)
        set_setting("test_shops_hidden", "1")
    from . import expenses                       # its own tables; never touches sales tables
    expenses.init_schema(c)


def get_setting(key):
    uid = _user.get()
    if uid is not None and key not in SYSTEM_KEYS:
        row = conn().execute("SELECT value FROM user_settings WHERE user_id=? AND key=?", (uid, key)).fetchone()
        return row["value"] if row else DEFAULT_SETTINGS.get(key)
    row = conn().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else DEFAULT_SETTINGS.get(key)


def set_setting(key, value):
    uid = _user.get()
    if uid is not None and key not in SYSTEM_KEYS:
        if uid <= 0:
            raise PermissionError("not logged in")
        conn().execute("INSERT INTO user_settings(user_id, key, value) VALUES (?,?,?) "
                       "ON CONFLICT(user_id, key) DO UPDATE SET value=excluded.value", (uid, key, str(value)))
        return
    conn().execute("INSERT INTO settings(key, value) VALUES (?, ?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def all_settings():
    uid = _user.get()
    if uid is not None:
        out = dict(DEFAULT_SETTINGS)
        out.update({r["key"]: r["value"] for r in conn().execute(
            "SELECT key, value FROM user_settings WHERE user_id=?", (uid,))})
        return out
    return {r["key"]: r["value"] for r in conn().execute("SELECT key, value FROM settings")}


def user_ids_with_accounts():
    return [r[0] for r in conn().execute(
        "SELECT DISTINCT user_id FROM accounts WHERE user_id IS NOT NULL ORDER BY user_id")]


def fx_rates():
    try:
        return json.loads(get_setting("fx_rates") or "{}")
    except ValueError:
        return {}
