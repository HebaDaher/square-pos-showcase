"""Sign-up, log-in, email confirmation, password reset and deleting a user account.

Passwords: stored only as an Argon2id hash (app/passwords.py). Email and reset links: random
32-character secrets; only their SHA-256 fingerprint is stored, they expire and work once.
Too many wrong passwords for one email or one network address -> 15 minutes' wait."""
import hashlib
import secrets
import threading
import time
from datetime import timedelta

from . import audit, config, db, mailer, mfa
from .passwords import hash_password as generate_password_hash, needs_rehash, verify_password

SESSION_IDLE_MINUTES = config.SESSION_IDLE_MINUTES
SESSION_MAX_HOURS = config.SESSION_MAX_HOURS

VERIFY_HOURS = 48
RESET_MINUTES = 60
MAX_FAILS = 5
LOCK_SECONDS = 15 * 60
MIN_PASSWORD = 8

_fails_lock = threading.Lock()
MAX_MAILS_PER_EMAIL = 3            # per hour
MAX_MAILS_PER_IP = 10              # per hour
MAX_TRACKED = 20000


class AuthError(Exception):
    pass


UNUSABLE = "!no-password-yet:"        # no password can ever match this (chosen later via the emailed link)

# Very common passwords people pick (ASVS 6.2.4). Not exhaustive: a short built-in list, since
# the website has no outside service to check against.
COMMON = set("""
password password1 password12 password123 password1234 passw0rd p@ssw0rd p@ssword 12345678 123456789 1234567890
12345678910 11111111 00000000 87654321 88888888 66666666 99999999 12341234 11223344 1q2w3e4r 1q2w3e4r5t
1qaz2wsx qwertyui qwerty123 qwerty12 qwertyuiop asdfghjk asdf1234 zxcvbnm1 iloveyou iloveyou1 sunshine princess
football baseball welcome1 welcome123 admin123 administrator letmein1 trustno1 superman batman123 starwars
dragon123 monkey123 abcd1234 abc12345 abcdefgh aa123456 a1234567 qazwsxedc 123qweasd 1234qwer qwer1234 q1w2e3r4
q1w2e3r4t5 zaq12wsx changeme secret123 computer internet whatever michael1 jennifer charlie1 freedom1 master123
shadow12 jordan23 liverpool chelsea1 arsenal1 manchester football1 samsung1 google123 facebook mustang1 pokemon1
dubai123 dubai2024 dubai2025 dubai2026 uae12345 emirates square123 squarepos
""".split())


def _h(token):
    return hashlib.sha256(token.encode()).hexdigest()


def normalize_email(email):
    return (email or "").strip().lower()


def valid_email(email):
    e = normalize_email(email)
    if len(e) > 200 or e.count("@") != 1:
        return False
    local, domain = e.split("@")
    return bool(local) and "." in domain and not domain.startswith(".") and not domain.endswith(".") and " " not in e


def check_password_rules(pw, email=None):
    if len(pw or "") < MIN_PASSWORD:
        raise AuthError(f"Use a password with at least {MIN_PASSWORD} characters.")
    if len(pw) > 200:
        raise AuthError("That password is too long.")
    low = pw.lower()
    local = normalize_email(email).split("@")[0] if email else ""
    if low in COMMON or len(set(pw)) < 3 or (local and len(local) >= 4 and local in low):
        raise AuthError("That password is too easy to guess. Choose something less common "
                        "(a few unrelated words together works well).")


def get_user(uid):
    return db.conn().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def user_by_email(email):
    return db.conn().execute("SELECT * FROM users WHERE email=?", (normalize_email(email),)).fetchone()


# ---- brute-force protection (stored in the database, so a restart doesn't reset it) ----------
def _row(key):
    return db.conn().execute("SELECT count, first_at FROM auth_limits WHERE key=?", (key,)).fetchone()


def _locked(key):
    v = _row(key)
    if not v:
        return False
    if time.time() - v["first_at"] > LOCK_SECONDS:
        db.conn().execute("DELETE FROM auth_limits WHERE key=?", (key,))
        return False
    return v["count"] >= MAX_FAILS


def _fail(key, start=1):
    with _fails_lock:
        v = _row(key)
        if not v or time.time() - v["first_at"] > LOCK_SECONDS:
            db.conn().execute("INSERT INTO auth_limits(key, count, first_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE "
                              "SET count=excluded.count, first_at=excluded.first_at", (key, start, time.time()))
        else:
            db.conn().execute("UPDATE auth_limits SET count=count+1 WHERE key=?", (key,))


def _clear(key):
    db.conn().execute("DELETE FROM auth_limits WHERE key=?", (key,))


def reset_limits():
    db.conn().execute("DELETE FROM auth_limits")


def prune_limits():
    db.conn().execute("DELETE FROM auth_limits WHERE first_at < ?", (time.time() - 2 * 3600,))


def _within(key, limit, window=3600):
    """Counts one event; False if `limit` events already happened in the window."""
    with _fails_lock:
        v = _row(key)
        now = time.time()
        if not v or now - v["first_at"] > window:
            db.conn().execute("INSERT INTO auth_limits(key, count, first_at) VALUES (?,1,?) ON CONFLICT(key) DO UPDATE "
                              "SET count=1, first_at=excluded.first_at", (key, now))
            return True
        if v["count"] >= limit:
            return False
        db.conn().execute("UPDATE auth_limits SET count=count+1 WHERE key=?", (key,))
        return True


def email_allowed(email, ip, purpose="reset"):
    """At most 3 emails per hour of each kind to one address and 10 per hour from one network
    address, so nobody can flood an inbox or use up the email quota."""
    if not _within("mip:" + (ip or ""), MAX_MAILS_PER_IP):
        return False
    return _within("m:" + purpose + ":" + normalize_email(email), MAX_MAILS_PER_EMAIL)


MAX_SIGNUPS_PER_IP = 10              # new accounts per hour from one network


# ---- tokens --------------------------------------------------------------------------
def _new_token(uid, purpose, lifetime):
    token = secrets.token_urlsafe(24)
    c = db.conn()
    c.execute("DELETE FROM email_tokens WHERE user_id=? AND purpose=? AND used_at IS NULL", (uid, purpose))
    c.execute("INSERT INTO email_tokens(token_hash, user_id, purpose, expires_at) VALUES (?,?,?,?)",
              (_h(token), uid, purpose, (db.now_utc() + lifetime).isoformat()))
    return token


def _use_token(token, purpose):
    """Returns the user id for a valid, unused, unexpired link (and marks it used)."""
    if not token or len(token) > 100:
        return None
    c = db.conn()
    row = c.execute("SELECT * FROM email_tokens WHERE token_hash=? AND purpose=?", (_h(token), purpose)).fetchone()
    if not row or row["used_at"]:
        return None
    from datetime import datetime
    if datetime.fromisoformat(row["expires_at"]) < db.now_utc():
        return None
    c.execute("UPDATE email_tokens SET used_at=? WHERE token_hash=?", (db.now_iso(), row["token_hash"]))
    return row["user_id"]


def peek_token(token, purpose):
    if not token or len(token) > 100:
        return None
    row = db.conn().execute("SELECT * FROM email_tokens WHERE token_hash=? AND purpose=? AND used_at IS NULL",
                            (_h(token), purpose)).fetchone()
    from datetime import datetime
    if not row or datetime.fromisoformat(row["expires_at"]) < db.now_utc():
        return None
    return row["user_id"]


# ---- sign up / confirm ---------------------------------------------------------------
def sign_up(email, base_url, ip=""):
    """Step 1: only the email. The password is chosen AFTER clicking the emailed link, so only
    the real owner of the email address can ever set it (nobody can pre-register your email)."""
    email = normalize_email(email)
    if not valid_email(email):
        raise AuthError("Please enter a valid email address.")
    existing = user_by_email(email)
    if existing and existing["role"] == "member" and not existing["verified_at"]:
        # Someone invited this email. Only the person who reads that inbox decides: the email
        # offers "accept the invitation" or "no thanks, give me my own account".
        if email_allowed(email, ip, "verify"):
            send_invitation_choice(existing["id"], base_url)
        return None
    if existing:
        if not existing["verified_at"] and email_allowed(email, ip, "verify"):
            send_verification(existing["id"], base_url)         # they lost the first email
        # Same answer either way, so nobody can find out which emails have an account.
        return None
    if not _within("signup:" + (ip or ""), MAX_SIGNUPS_PER_IP):
        raise AuthError("Too many new accounts from your network in the last hour. Please try again later.")
    c = db.conn()
    uid = c.execute("INSERT INTO users(email, password_hash, created_at) VALUES (?,?,?)",
                    (email, UNUSABLE + secrets.token_urlsafe(16), db.now_iso())).lastrowid
    for k, v in db.NEW_USER_SETTINGS.items():
        c.execute("INSERT OR IGNORE INTO user_settings(user_id, key, value) VALUES (?,?,?)", (uid, k, v))
    if email_allowed(email, ip, "verify"):
        send_verification(uid, base_url)
    return uid


def send_invitation_choice(uid, base_url):
    u = get_user(uid)
    owner = get_user(u["workspace_id"])
    accept = f"{base_url}/verify/{_new_token(uid, 'verify', timedelta(hours=VERIFY_HOURS))}"
    decline = f"{base_url}/decline/{_new_token(uid, 'decline', timedelta(hours=VERIFY_HOURS))}"
    mailer.send(u["email"], f"Your sign-up — {config.WORKBOOK_NAME}",
                f"You tried to create an account, but {owner['email']} has already invited this email to see their shops.\n\n"
                f"Accept their invitation (choose your password):\n{accept}\n\n"
                f"Or decline it and create your own account for your own shops:\n{decline}\n\n"
                f"Both links work for {VERIFY_HOURS} hours.")


def decline_invitation(token, base_url):
    """The invited person chose their own account instead. Only possible from their inbox."""
    uid = _use_token(token, "decline")
    u = get_user(uid) if uid else None
    if not u or u["role"] != "member" or u["verified_at"]:
        return None
    email = u["email"]
    remove_member(u["workspace_id"], uid)
    c = db.conn()
    new = c.execute("INSERT INTO users(email, password_hash, created_at) VALUES (?,?,?)",
                    (email, UNUSABLE + secrets.token_urlsafe(16), db.now_iso())).lastrowid
    for k, v in db.NEW_USER_SETTINGS.items():
        c.execute("INSERT OR IGNORE INTO user_settings(user_id, key, value) VALUES (?,?,?)", (new, k, v))
    token2 = _new_token(new, "verify", timedelta(hours=VERIFY_HOURS))
    return token2


def send_verification(uid, base_url):
    u = get_user(uid)
    token = _new_token(uid, "verify", timedelta(hours=VERIFY_HOURS))
    link = f"{base_url}/verify/{token}"
    mailer.send(u["email"], f"Confirm your email — {config.WORKBOOK_NAME}",
                f"Welcome! Open this link to confirm your email and choose your password:\n\n{link}\n\n"
                f"This link works for {VERIFY_HOURS} hours. If you did not sign up, ignore this email.",
                mailer.button_html("Welcome! Confirm your email and choose your password to start.", link,
                                   "Confirm and choose password",
                                   f"This link works for {VERIFY_HOURS} hours. If you did not sign up, ignore this email."))


def verify(token, password):
    """Step 2: the emailed link + the password the person chooses now."""
    pending = peek_token(token, "verify")
    check_password_rules(password, get_user(pending)["email"] if pending else None)
    uid = _use_token(token, "verify")
    if not uid:
        return None
    _set_password(uid, password)
    db.conn().execute("UPDATE users SET verified_at=COALESCE(verified_at, ?) WHERE id=?", (db.now_iso(), uid))
    claim_existing_data(uid)
    return uid


def claim_existing_data(uid):
    """The website's first owner (OWNER_EMAIL) takes over the Square accounts, links and
    settings that existed before sign-up was added. Runs once."""
    u = get_user(uid)
    if not config.OWNER_EMAIL or not u or normalize_email(u["email"]) != normalize_email(config.OWNER_EMAIL):
        return False
    if not u["verified_at"] or u["role"] != "owner" or db.get_setting("owner_claimed") == "1":
        return False
    c = db.conn()
    c.execute("UPDATE accounts SET user_id=? WHERE user_id IS NULL", (uid,))
    c.execute("UPDATE live_links SET user_id=? WHERE user_id IS NULL", (uid,))
    c.execute("UPDATE sync_runs SET user_id=? WHERE user_id IS NULL", (uid,))
    for r in c.execute("SELECT key, value FROM settings").fetchall():
        if r["key"] not in db.SYSTEM_KEYS and r["key"] in db.DEFAULT_SETTINGS:
            c.execute("INSERT INTO user_settings(user_id, key, value) VALUES (?,?,?) "
                      "ON CONFLICT(user_id, key) DO UPDATE SET value=excluded.value", (uid, r["key"], r["value"]))
    with db.as_user(None):
        db.set_setting("owner_claimed", "1")
    return True


def prune_unconfirmed(days=7):
    """Sign-ups whose email was never confirmed are removed after a week."""
    from datetime import timedelta as _td
    cutoff = (db.now_utc() - _td(days=days)).isoformat()
    c = db.conn()
    ids = [r[0] for r in c.execute("SELECT id FROM users WHERE verified_at IS NULL AND created_at < ?", (cutoff,))]
    for uid in ids:
        if not c.execute("SELECT 1 FROM accounts WHERE user_id=?", (uid,)).fetchone():
            c.execute("DELETE FROM email_tokens WHERE user_id=?", (uid,))
            c.execute("DELETE FROM user_settings WHERE user_id=?", (uid,))
            c.execute("DELETE FROM users WHERE id=?", (uid,))
    return len(ids)


# ---- log in ----------------------------------------------------------------------------
def log_in(email, password, ip):
    email = normalize_email(email)
    pair = "e:" + email + "|" + (ip or "")          # per email AND network: a stranger can't lock you out
    if _locked(pair) or _locked("ip:" + (ip or "")) or _locked("eall:" + email):
        raise AuthError("Too many wrong attempts. Please wait 15 minutes and try again, or reset your password.")
    u = user_by_email(email)
    if u and not (u["password_hash"] or "").startswith(UNUSABLE):
        ok = verify_password(u["password_hash"], password)
    else:                                                       # unknown / no password yet: same time taken
        verify_password(_DUMMY, password)
        ok = False
    if not u or not ok:
        _fail(pair); _fail("ip:" + (ip or "")); _fail("eall:" + email, start=-44)   # all networks: 50 tries
        raise AuthError("Wrong email or password.")
    _clear(pair)
    if not u["verified_at"]:
        return u, False                     # can't happen in practice: the password is chosen while confirming
    if needs_rehash(u["password_hash"]):               # older scrypt hash -> Argon2id
        db.conn().execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(password), u["id"]))
    db.conn().execute("UPDATE users SET last_login_at=? WHERE id=?", (db.now_iso(), u["id"]))
    claim_existing_data(u["id"])
    return get_user(u["id"]), True


_DUMMY = generate_password_hash("not-a-real-password-" + secrets.token_hex(8))


# ---- password reset / change ------------------------------------------------------------
def request_reset(email, base_url):
    u = user_by_email(email)
    if not u:
        return                       # same answer either way
    token = _new_token(u["id"], "reset", timedelta(minutes=RESET_MINUTES))
    link = f"{base_url}/reset/{token}"
    mailer.send(u["email"], f"Reset your password — {config.WORKBOOK_NAME}",
                f"Someone (hopefully you) asked to reset your password. Choose a new one here:\n\n{link}\n\n"
                f"This link works for {RESET_MINUTES} minutes, once. If it wasn't you, ignore this email.",
                mailer.button_html("Someone (hopefully you) asked to reset your password.", link, "Choose a new password",
                                   f"This link works for {RESET_MINUTES} minutes, once. If it wasn't you, ignore this email."))


def reset_password(token, new_password):
    pending = peek_token(token, "reset")
    check_password_rules(new_password, get_user(pending)["email"] if pending else None)
    uid = _use_token(token, "reset")
    if not uid:
        raise AuthError("This reset link has expired or was already used. Please ask for a new one.")
    _set_password(uid, new_password)
    # Clicking the emailed link also proves the email address.
    db.conn().execute("UPDATE users SET verified_at=COALESCE(verified_at, ?) WHERE id=?", (db.now_iso(), uid))
    claim_existing_data(uid)
    return uid


EMAIL_CHANGE_MINUTES = 60


def request_email_change(uid, current_password, new_email, base_url, sign_out_others_keep=None):
    """Sends a confirmation link to the NEW address; nothing changes until it is clicked."""
    u = get_user(uid)
    if not verify_password(u["password_hash"], current_password):
        raise AuthError("Your password is not correct.")
    new = normalize_email(new_email)
    if not valid_email(new):
        raise AuthError("Please enter a valid email address, for example name@example.com.")
    if new == normalize_email(u["email"]):
        raise AuthError("That is already your email address.")
    if user_by_email(new):
        raise AuthError("That email address is already used by another account on this website.")
    token = _new_token(uid, "email_change", timedelta(minutes=EMAIL_CHANGE_MINUTES))
    db.conn().execute("UPDATE email_tokens SET new_email=?, keep_session=? WHERE token_hash=?",
                      (new, _h(sign_out_others_keep) if sign_out_others_keep else None, _h(token)))
    link = f"{base_url}/email/confirm/{token}"
    mailer.send(new, f"Confirm your new email — {config.WORKBOOK_NAME}",
                f"Open this link to use this address for your {config.WORKBOOK_NAME} account:\n\n{link}\n\n"
                f"This link works for {EMAIL_CHANGE_MINUTES} minutes, once. If you didn't ask for this, ignore this email.",
                mailer.button_html("Confirm this address for your account.", link, "Confirm new email",
                                   f"This link works for {EMAIL_CHANGE_MINUTES} minutes, once. "
                                   "If you didn't ask for this, ignore this email."))
    mailer.send(u["email"], f"Email change requested — {config.WORKBOOK_NAME}",
                f"Someone (hopefully you) asked to change your login email to {new}. It only changes once the link "
                f"sent to that address is clicked. If this wasn't you, change your password now.")
    return new


def confirm_email_change(token, current_sid=None):
    """The link from the new address: switches the login email. Returns (user id, old email, new email, others ended).
    If the person asked for it, every other device is logged out (the device that asked, and the one
    opening the link if it's logged in to this account, stay logged in)."""
    pending = peek_token(token, "email_change")
    row = db.conn().execute("SELECT new_email, keep_session FROM email_tokens WHERE token_hash=?",
                            (_h(token or ""),)).fetchone()
    if not pending or not row or not row["new_email"]:
        raise AuthError("This link has expired or was already used. Please ask for a new one in My account.")
    new = row["new_email"]
    if user_by_email(new):
        raise AuthError("That email address is already used by another account on this website.")
    uid = _use_token(token, "email_change")
    if not uid:
        raise AuthError("This link has expired or was already used. Please ask for a new one in My account.")
    old = get_user(uid)["email"]
    db.conn().execute("UPDATE users SET email=?, verified_at=COALESCE(verified_at, ?) WHERE id=?", (new, db.now_iso(), uid))
    ended = 0
    if row["keep_session"]:
        keep = {row["keep_session"]} | ({_h(current_sid)} if current_sid else set())
        marks = ",".join("?" * len(keep))
        ended = db.conn().execute(f"DELETE FROM sessions WHERE user_id=? AND id_hash NOT IN ({marks})",
                                  [uid] + list(keep)).rowcount
    mailer.send(old, f"Your login email was changed — {config.WORKBOOK_NAME}",
                f"Your login email is now {new}. If you didn't do this, contact the website owner straight away.")
    return uid, old, new, ended


def other_session_count(uid, sid):
    return db.conn().execute("SELECT COUNT(*) FROM sessions WHERE user_id=? AND id_hash IS NOT ?",
                             (uid, _h(sid) if sid else None)).fetchone()[0]


def change_password(uid, current, new_password, sign_out_others=True):
    """With sign_out_others every browser is logged out (the caller logs this one back in);
    without it, other devices stay logged in."""
    u = get_user(uid)
    if not verify_password(u["password_hash"], current):
        raise AuthError("Your current password is not correct.")
    check_password_rules(new_password, u["email"])
    if sign_out_others:
        _set_password(uid, new_password)
    else:
        db.conn().execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new_password), uid))
        db.conn().execute("DELETE FROM email_tokens WHERE user_id=? AND purpose='reset'", (uid,))


def _set_password(uid, pw):
    db.conn().execute("UPDATE users SET password_hash=?, session_version=session_version+1 WHERE id=?",
                      (generate_password_hash(pw), uid))
    db.conn().execute("DELETE FROM email_tokens WHERE user_id=? AND purpose='reset'", (uid,))
    db.conn().execute("DELETE FROM sessions WHERE user_id=?", (uid,))     # every browser must log in again


def check_password(uid, pw):
    u = get_user(uid)
    return bool(u) and verify_password(u["password_hash"], pw)


# ---- sessions (stored on the server, so logging out really ends them) -----------------------
def create_session(uid, ip="", ua=""):
    sid = secrets.token_urlsafe(32)
    now = db.now_iso()
    c = db.conn()
    c.execute("INSERT INTO sessions(id_hash, user_id, created_at, last_seen_at, ip, user_agent) VALUES (?,?,?,?,?,?)",
              (_h(sid), uid, now, now, (ip or "")[:64], (ua or "")[:200]))
    return sid


def session_user(sid):
    """The user for a valid session id, else None. Ends sessions that were idle too long
    (SESSION_IDLE_MINUTES) or are older than SESSION_MAX_HOURS."""
    from datetime import datetime
    if not sid or len(sid) > 100:
        return None
    c = db.conn()
    row = c.execute("SELECT * FROM sessions WHERE id_hash=?", (_h(sid),)).fetchone()
    if not row:
        return None
    now = db.now_utc()
    if (now - datetime.fromisoformat(row["last_seen_at"].replace("Z", "+00:00")) > timedelta(minutes=SESSION_IDLE_MINUTES)
            or now - datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")) > timedelta(hours=SESSION_MAX_HOURS)):
        c.execute("DELETE FROM sessions WHERE id_hash=?", (row["id_hash"],))
        return None
    if now - datetime.fromisoformat(row["last_seen_at"].replace("Z", "+00:00")) > timedelta(seconds=60):
        c.execute("UPDATE sessions SET last_seen_at=? WHERE id_hash=?", (db.now_iso(), row["id_hash"]))
    u = get_user(row["user_id"])
    return u if u and u["verified_at"] else None


def end_session(sid):
    if sid:
        db.conn().execute("DELETE FROM sessions WHERE id_hash=?", (_h(sid),))


def end_other_sessions(uid, keep_sid=None):
    db.conn().execute("DELETE FROM sessions WHERE user_id=? AND id_hash IS NOT ?", (uid, _h(keep_sid) if keep_sid else None))


def prune_sessions():
    cutoff = (db.now_utc() - timedelta(hours=SESSION_MAX_HOURS)).isoformat()
    db.conn().execute("DELETE FROM sessions WHERE created_at < ?", (cutoff,))


# ---- 2-step verification -------------------------------------------------------------------
def mfa_enabled(u):
    return bool(u and u["mfa_enabled_at"] and u["mfa_secret_enc"])


def mfa_start(uid):
    """A new secret, not active until confirmed with a code from the app.
    Refused while 2-step is on: switching it off needs a code (see mfa_disable)."""
    if mfa_enabled(get_user(uid)):
        raise AuthError("2-step verification is already on.")
    secret = mfa.new_secret()
    db.conn().execute("UPDATE users SET mfa_secret_enc=?, mfa_enabled_at=NULL, mfa_recovery=NULL, mfa_last_step=NULL "
                      "WHERE id=? AND mfa_enabled_at IS NULL", (mfa.encrypt(secret), uid))
    return secret


def mfa_pending_secret(uid):
    u = get_user(uid)
    if not u or not u["mfa_secret_enc"] or u["mfa_enabled_at"]:
        return None
    return mfa.decrypt(u["mfa_secret_enc"])


def mfa_confirm(uid, code):
    secret = mfa_pending_secret(uid)
    step = mfa.check(secret, code) if secret else None
    if step is None:
        raise AuthError("That code is not right. Type the 6-digit code your authenticator app shows now.")
    codes, stored = mfa.new_recovery_codes()
    db.conn().execute("UPDATE users SET mfa_enabled_at=?, mfa_recovery=?, mfa_last_step=? WHERE id=?",
                      (db.now_iso(), stored, step, uid))
    return codes


def mfa_check_login(uid, code, ip=""):
    """Second step of logging in: a 6-digit code or a one-time recovery code."""
    key = f"mfa:{uid}"
    if _locked(key):
        raise AuthError("Too many wrong codes. Please wait 15 minutes and try again.")
    u = get_user(uid)
    secret = mfa.decrypt(u["mfa_secret_enc"]) if u else None
    step = mfa.check(secret, code, u["mfa_last_step"]) if secret else None
    c = db.conn()
    if step is not None:
        # only one request can move the step forward: a code can't be used twice, even at the same moment
        cur = c.execute("UPDATE users SET mfa_last_step=? WHERE id=? AND mfa_last_step IS ?", (step, uid, u["mfa_last_step"]))
        if cur.rowcount == 1:
            _clear(key)
            return "code"
    left = mfa.use_recovery_code(u["mfa_recovery"], code) if u else None
    if left is not None:
        cur = c.execute("UPDATE users SET mfa_recovery=? WHERE id=? AND mfa_recovery=?", (left, uid, u["mfa_recovery"]))
        if cur.rowcount == 1:
            _clear(key)
            return "recovery"
    _fail(key)
    raise AuthError("That code is not right. Try the newest code from your authenticator app, or a recovery code.")


def mfa_disable(uid):
    db.conn().execute("UPDATE users SET mfa_secret_enc=NULL, mfa_enabled_at=NULL, mfa_recovery=NULL, mfa_last_step=NULL "
                      "WHERE id=?", (uid,))


def recovery_left(u):
    import json
    try:
        return len(json.loads(u["mfa_recovery"] or "[]"))
    except ValueError:
        return 0


# ---- team members --------------------------------------------------------------------------
def valid_shop_ids(owner, shop_ids):
    """The chosen shop ids that really belong to this owner."""
    with db.as_user(owner["id"]):
        mine = {s["id"] for s in db.my_shops()}
    return sorted({int(x) for x in shop_ids if str(x).isdigit() and int(x) in mine})


def invite_member(owner, email, shop_ids, base_url, ip="", sales_access=True, role_note=""):
    """The owner adds a person who may see only the chosen shops. They get an email link to
    choose their own password. Removing them later never affects anyone else."""
    email = normalize_email(email)
    if not valid_email(email):
        raise AuthError("Please enter a valid email address.")
    if user_by_email(email):
        raise AuthError("That email already has an account on this website. Ask them to use a different email, "
                        "or to delete their account first.")
    ids = valid_shop_ids(owner, shop_ids)
    if not ids and sales_access:
        raise AuthError("Choose at least one shop this person may see.")
    c = db.conn()
    uid = c.execute("INSERT INTO users(email, password_hash, created_at, role, workspace_id, sales_access) "
                    "VALUES (?,?,?, 'member', ?, ?)",
                    (email, UNUSABLE + secrets.token_urlsafe(16), db.now_iso(), owner["id"],
                     1 if sales_access else 0)).lastrowid
    c.executemany("INSERT INTO member_shops(user_id, shop_id) VALUES (?,?)", [(uid, i) for i in ids])
    if not email_allowed(email, ip, "verify"):
        raise AuthError("Too many emails were sent to that address in the last hour. Try again later.")
    token = _new_token(uid, "verify", timedelta(hours=VERIFY_HOURS))
    link = f"{base_url}/verify/{token}"
    what = "see their shops' daily sales" if sales_access else "enter and track expenses"
    intro = f"{owner['email']} invited you to {what}." + (f" {role_note}" if role_note else "")
    mailer.send(email, f"You're invited to {config.WORKBOOK_NAME}",
                f"{intro}\n\nOpen this link to choose your "
                f"password:\n\n{link}\n\nThis link works for {VERIFY_HOURS} hours.",
                mailer.button_html(intro, link,
                                   "Accept and choose password", f"This link works for {VERIFY_HOURS} hours."))
    return uid


def members_of(owner_id):
    return db.conn().execute("SELECT * FROM users WHERE role='member' AND workspace_id=? ORDER BY email",
                             (owner_id,)).fetchall()


def member_shop_ids(uid):
    return [r[0] for r in db.conn().execute("SELECT shop_id FROM member_shops WHERE user_id=?", (uid,))]


def get_member(owner_id, member_id):
    return db.conn().execute("SELECT * FROM users WHERE id=? AND role='member' AND workspace_id=?",
                             (member_id, owner_id)).fetchone()


def set_member_shops(owner_id, member_id, shop_ids):
    if not get_member(owner_id, member_id):
        raise AuthError("Person not found.")
    with db.as_user(owner_id):
        mine = {s["id"] for s in db.my_shops()}
    ids = sorted({int(x) for x in shop_ids if str(x).isdigit() and int(x) in mine})
    if not ids:
        raise AuthError("Choose at least one shop — or remove the person instead.")
    c = db.conn()
    c.execute("DELETE FROM member_shops WHERE user_id=?", (member_id,))
    c.executemany("INSERT INTO member_shops(user_id, shop_id) VALUES (?,?)", [(member_id, i) for i in ids])
    return ids


def remove_member(owner_id, member_id):
    m = get_member(owner_id, member_id)
    if not m:
        raise AuthError("Person not found.")
    c = db.conn()
    for t in ("sessions", "member_shops", "email_tokens", "user_settings", "exp_access"):
        c.execute(f"DELETE FROM {t} WHERE user_id=?", (member_id,))
    c.execute("DELETE FROM users WHERE id=?", (member_id,))     # their expenses keep their email and history
    return m


# ---- delete everything -----------------------------------------------------------------
def delete_user(uid):
    """Revokes every Square connection and OneDrive, then erases the user and all their data.
    Returns a list of problems (empty = all good). Data is erased even if Square can't be reached;
    the stored Square logins are deleted either way, so nothing can be read with them again."""
    from . import onedrive, sync
    problems = []
    u = get_user(uid)
    c = db.conn()
    if u and u["role"] == "member":                 # a team member owns no data of their own
        for t in ("sessions", "member_shops", "email_tokens", "user_settings", "exp_access"):
            c.execute(f"DELETE FROM {t} WHERE user_id=?", (uid,))
        c.execute("DELETE FROM users WHERE id=?", (uid,))
        return problems
    if c.execute("SELECT 1 FROM expenses WHERE workspace_id=? LIMIT 1", (uid,)).fetchone():
        # financial records must be kept: an owner with expenses can't erase them by deleting the login
        raise AuthError("Your account has expense records, which must be kept for accounting, so it can't "
                        "be deleted here. Contact the website owner to close it.")
    for m in members_of(uid):                       # the owner's team loses access too
        remove_member(uid, m["id"])
    with db.as_user(uid):
        for acc in db.my_accounts():
            problems += sync.delete_account(acc["id"], revoke_required=False)
        onedrive.disconnect(uid)
    c = db.conn()
    c.execute("DELETE FROM live_links WHERE user_id=?", (uid,))
    c.execute("DELETE FROM sync_runs WHERE user_id=?", (uid,))
    c.execute("DELETE FROM oauth_states WHERE user_id=?", (uid,))
    c.execute("DELETE FROM user_settings WHERE user_id=?", (uid,))
    c.execute("DELETE FROM email_tokens WHERE user_id=?", (uid,))
    c.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    c.execute("DELETE FROM audit_log WHERE workspace_id=?", (uid,))      # their activity history goes too
    c.execute("DELETE FROM users WHERE id=?", (uid,))
    return problems
