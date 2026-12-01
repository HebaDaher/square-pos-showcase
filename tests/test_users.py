"""Many users on one website: sign-up, log-in, password reset, each user sees only their own
data, deleting a Square account or a whole user, and the first owner's data being claimed."""
import io
import re

import pytest
import requests
from openpyxl import load_workbook

from app import auth, db, live, mailer, reports, scheduler, sync
from app.web import app as flask_app
from tests.conftest import PASSWORD, connect, csrf, make_user, wait_idle


def last_mail(to):
    return [t for addr, s, t in mailer.OUTBOX if addr == to][-1]


def link(text, kind):
    return re.search(rf"/{kind}/([A-Za-z0-9_-]+)", text).group(1)


# ---- sign up / log in --------------------------------------------------------------------
def test_signup_needs_email_confirmation_and_hashes_password(fresh):
    c = flask_app.test_client()
    c.get("/signup")
    r = c.post("/signup", data={"csrf": csrf(c), "email": "not-an-email", "agree": "1"})
    assert r.status_code == 400
    r = c.post("/signup", data={"csrf": csrf(c), "email": "New@Example.com", "agree": "1"})
    assert r.status_code == 200 and b"Check your email" in r.data
    u = auth.user_by_email("new@example.com")
    assert u["email"] == "new@example.com" and u["verified_at"] is None
    assert c.get("/settings").status_code == 302
    token = link(last_mail("new@example.com"), "verify")
    assert not db.conn().execute("SELECT 1 FROM email_tokens WHERE token_hash=?", (token,)).fetchone()
    page = c.get(f"/verify/{token}")
    assert page.status_code == 200 and b"Choose your password" in page.data
    r = c.post(f"/verify/{token}", data={"csrf": csrf(c), "password": "short", "password2": "short"})
    assert r.status_code == 400 and b"at least 8" in r.data
    r = c.post(f"/verify/{token}", data={"csrf": csrf(c), "password": PASSWORD, "password2": "different-1"})
    assert r.status_code == 400 and b"not the same" in r.data
    r = c.post(f"/verify/{token}", data={"csrf": csrf(c), "password": PASSWORD, "password2": PASSWORD})
    assert r.status_code == 302 and "/login" in r.headers["Location"]
    u = auth.user_by_email("new@example.com")
    assert u["verified_at"] and PASSWORD not in u["password_hash"] and u["password_hash"].startswith("$argon2id$")
    assert c.get("/settings").status_code == 302                # the link confirms but never logs anyone in
    assert c.post("/login", data={"csrf": csrf(c), "email": "new@example.com", "password": PASSWORD}).status_code == 302
    assert c.get("/settings").status_code == 200
    c2 = flask_app.test_client()
    assert c2.get(f"/verify/{token}").headers["Location"].endswith("/login")          # used already


def test_signing_up_twice_does_not_reveal_or_overwrite(fresh):
    c, uid = make_user("a@example.com")
    before = auth.get_user(uid)["password_hash"]
    x = flask_app.test_client(); x.get("/signup")
    r = x.post("/signup", data={"csrf": csrf(x), "email": "a@example.com", "agree": "1"})
    assert r.status_code == 200 and b"Check your email" in r.data          # same answer as a new email
    assert auth.get_user(uid)["password_hash"] == before
    assert db.conn().execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1


def test_wrong_passwords_lock_for_15_minutes(fresh):
    make_user("a@example.com")
    c = flask_app.test_client(); c.get("/login")
    for _ in range(auth.MAX_FAILS):
        assert c.post("/login", data={"csrf": csrf(c), "email": "a@example.com", "password": "nope-nope"}).status_code == 401
    r = c.post("/login", data={"csrf": csrf(c), "email": "a@example.com", "password": PASSWORD})
    assert r.status_code == 401 and b"wait 15 minutes" in r.data


def test_forgot_password_flow_and_old_sessions_logged_out(fresh):
    c1, uid = make_user("a@example.com")
    assert c1.get("/settings").status_code == 200
    x = flask_app.test_client(); x.get("/forgot")
    r = x.post("/forgot", data={"csrf": csrf(x), "email": "nobody@example.com"})
    assert r.status_code == 200 and not [m for m in mailer.OUTBOX if m[0] == "nobody@example.com"]
    x.post("/forgot", data={"csrf": csrf(x), "email": "A@example.com"})
    token = link(last_mail("a@example.com"), "reset")
    r = x.post(f"/reset/{token}", data={"csrf": csrf(x), "password": "brand-new-pass", "password2": "brand-new-pass"})
    assert r.status_code == 302 and x.get("/settings").status_code == 302      # not logged in by the link
    assert c1.get("/settings").status_code == 302                 # the other device was logged out
    assert x.get(f"/reset/{token}").status_code == 302             # link works only once
    y = flask_app.test_client(); y.get("/login")
    assert y.post("/login", data={"csrf": csrf(y), "email": "a@example.com", "password": PASSWORD}).status_code == 401
    assert y.post("/login", data={"csrf": csrf(y), "email": "a@example.com", "password": "brand-new-pass"}).status_code == 302


def test_change_password(fresh):
    c, uid = make_user("a@example.com")
    r = c.post("/account/password", data={"csrf": csrf(c), "current_password": "wrong-one!", "new_password": "next-pass-123",
                                          "new_password2": "next-pass-123"})
    assert auth.check_password(uid, PASSWORD)
    c.post("/account/password", data={"csrf": csrf(c), "current_password": PASSWORD, "new_password": "next-pass-123",
                                      "new_password2": "next-pass-123"})
    assert auth.check_password(uid, "next-pass-123")
    assert c.get("/settings").status_code == 200                   # this device stays logged in


# ---- each user only sees their own data ---------------------------------------------------
def test_users_never_see_each_others_data(fresh):
    ca, ua = make_user("a@example.com")
    cb, ub = make_user("b@example.com")
    connect(ca, "MLHARBOR01", backfill_days=30)
    connect(cb, "MLDUBAI004", backfill_days=30)
    a_shops = {r["id"] for r in db.conn().execute("SELECT s.id FROM shops s JOIN accounts a ON a.id=s.account_id WHERE a.user_id=?", (ua,))}
    b_shops = {r["id"] for r in db.conn().execute("SELECT s.id FROM shops s JOIN accounts a ON a.id=s.account_id WHERE a.user_id=?", (ub,))}
    assert a_shops and b_shops and not a_shops & b_shops
    with db.as_user(ua):
        assert {r["shop_id"] for r in reports.daily_rows()} <= a_shops
        assert {r["currency"] for r in reports.daily_rows()} == {"USD"}
    with db.as_user(ub):
        assert {r["currency"] for r in reports.daily_rows()} == {"AED"}
    # pages
    pa = ca.get("/?from=2000-01-01&to=2100-01-01").get_data(as_text=True) + ca.get("/accounts").get_data(as_text=True) \
        + ca.get("/export").get_data(as_text=True) + ca.get("/settings").get_data(as_text=True)
    assert "Harbor" in pa and "Al Noor" not in pa and "Dubai Marina" not in pa and "MLDUBAI004" not in pa
    pb = cb.get("/?from=2000-01-01&to=2100-01-01").get_data(as_text=True) + cb.get("/accounts").get_data(as_text=True)
    assert "Al Noor" in pb and "Harbor" not in pb
    # full workbook download
    wb = load_workbook(io.BytesIO(ca.get("/download").data))
    text = " ".join(str(c.value) for ws in wb for row in ws.iter_rows() for c in row if c.value is not None)
    assert "Harbor" in text and "Al Noor" not in text
    # B cannot change, export or link A's shops / accounts by guessing ids
    a_shop = min(a_shops)
    a_acc = db.conn().execute("SELECT id FROM accounts WHERE user_id=?", (ua,)).fetchone()[0]
    assert cb.post(f"/shops/{a_shop}", data={"csrf": csrf(cb), "display_name": "hacked"}).status_code == 404
    assert cb.post(f"/accounts/{a_acc}/rename", data={"csrf": csrf(cb), "display_name": "hacked"}).status_code == 302
    assert cb.post(f"/accounts/{a_acc}/collect", data={"csrf": csrf(cb), "on": "0"}).status_code == 404
    assert cb.post(f"/accounts/{a_acc}/disconnect", data={"csrf": csrf(cb)}).status_code == 404
    assert cb.post(f"/accounts/{a_acc}/delete", data={"csrf": csrf(cb), "confirm": "DELETE"}).status_code == 404
    acc = db.conn().execute("SELECT * FROM accounts WHERE id=?", (a_acc,)).fetchone()
    assert acc["display_name"] != "hacked" and acc["sync_enabled"] == 1 and acc["status"] != "disconnected"
    assert db.conn().execute("SELECT display_name FROM shops WHERE id=?", (a_shop,)).fetchone()[0] != "hacked"
    r = cb.get(f"/export?download=1&shop={a_shop}&period=day")
    assert r.status_code == 302                                    # "choose at least one shop"
    r = cb.post("/live/new", data={"csrf": csrf(cb), "shop": str(a_shop), "period": "day", "range": "this_month"})
    assert r.status_code == 302 and not db.conn().execute("SELECT 1 FROM live_links").fetchone()
    # settings are per user
    with db.as_user(ua):
        db.set_setting("card_other_names", "Visa")
    with db.as_user(ub):
        assert db.get_setting("card_other_names") != "Visa"


def test_live_link_shows_only_owner_shops_with_owner_settings(fresh):
    ca, ua = make_user("a@example.com")
    cb, ub = make_user("b@example.com")
    connect(ca, "MLHARBOR01", backfill_days=30)
    connect(cb, "MLDUBAI004", backfill_days=30)
    with db.as_user(ub):
        b_ids = [r["id"] for r in db.my_shops()]
    r = cb.post("/live/new", data={"csrf": csrf(cb), "shop": [str(i) for i in b_ids], "period": "day", "range": "this_month"})
    token = re.search(r"/l/([A-Za-z0-9_-]+)\.html", r.data.decode()).group(1)
    html = flask_app.test_client().get(f"/l/{token}.html").get_data(as_text=True)
    assert "Al Noor" in html and "Harbor" not in html
    # A's link list doesn't show B's link and A can't switch it off
    link_id = db.conn().execute("SELECT id FROM live_links").fetchone()[0]
    assert "Al Noor" not in ca.get("/export").get_data(as_text=True)
    ca.post(f"/live/{link_id}/stop", data={"csrf": csrf(ca)})
    assert flask_app.test_client().get(f"/l/{token}.html").status_code == 200


def test_same_square_account_cannot_be_taken_by_another_user(fresh):
    ca, ua = make_user("a@example.com")
    cb, ub = make_user("b@example.com")
    connect(ca, "MLHARBOR01", backfill_days=7)
    before = db.conn().execute("SELECT access_token_enc, user_id FROM accounts").fetchone()
    r = connect(cb, "MLHARBOR01", backfill_days=7)
    page = cb.get("/accounts").get_data(as_text=True)
    assert "already connected by another user" in page
    after = db.conn().execute("SELECT access_token_enc, user_id FROM accounts").fetchone()
    assert after["user_id"] == ua and after["access_token_enc"] == before["access_token_enc"]
    assert db.conn().execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 1


def test_sync_now_and_schedule_are_per_user(fresh):
    ca, ua = make_user("a@example.com")
    cb, ub = make_user("b@example.com")
    connect(ca, "MLHARBOR01", backfill_days=7)
    connect(cb, "MLTHAMES02", backfill_days=7)
    db.conn().execute("DELETE FROM sync_runs")
    ca.post("/sync-now", data={"csrf": csrf(ca)})
    wait_idle()
    runs = db.conn().execute("SELECT user_id FROM sync_runs").fetchall()
    assert [r[0] for r in runs] == [ua]
    # B's status shows nothing from A's run
    assert cb.get("/status.json").get_json()["last"] is None or cb.get("/status.json").get_json()["last"]["id"] not in [r[0] for r in runs]
    # schedules: A at 10:00, B off today -> only A's accounts are collected
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import json
    now = datetime.now(ZoneInfo("Asia/Dubai")).replace(hour=11, minute=0)
    with db.as_user(ua):
        db.set_setting("schedule", json.dumps({str(d): "10:00" for d in range(7)}))
        db.set_setting("sync_timezone", "Asia/Dubai")
    with db.as_user(ub):
        db.set_setting("schedule", json.dumps({str(d): "" for d in range(7)}))
    db.conn().execute("DELETE FROM sync_runs")
    with db.as_user(None):
        assert scheduler.tick(now) in ("ran", "idle")
    assert [r[0] for r in db.conn().execute("SELECT user_id FROM sync_runs")] == [ua]


# ---- deleting -------------------------------------------------------------------------------
def test_delete_square_account_removes_everything_and_revokes(client, fresh):
    connect(client, "MLHARBOR01", backfill_days=30)
    connect(client, "MLTHAMES02", backfill_days=30)
    c = db.conn()
    acc = c.execute("SELECT * FROM accounts WHERE merchant_id='MLHARBOR01'").fetchone()
    locs = [r[0] for r in c.execute("SELECT location_id FROM shops WHERE account_id=?", (acc["id"],))]
    assert c.execute("SELECT COUNT(*) FROM payments WHERE account_id=?", (acc["id"],)).fetchone()[0] > 0
    r = client.post(f"/accounts/{acc['id']}/delete", data={"csrf": csrf(client), "confirm": "nope"})
    assert c.execute("SELECT 1 FROM accounts WHERE id=?", (acc["id"],)).fetchone()          # not confirmed
    r = client.post(f"/accounts/{acc['id']}/delete", data={"csrf": csrf(client), "confirm": "delete"})
    assert r.status_code == 302
    assert not c.execute("SELECT 1 FROM accounts WHERE id=?", (acc["id"],)).fetchone()
    for t in ("payments", "refunds"):
        assert c.execute(f"SELECT COUNT(*) FROM {t} WHERE account_id=?", (acc["id"],)).fetchone()[0] == 0
        assert c.execute(f"SELECT COUNT(*) FROM {t} WHERE location_id IN ({','.join('?'*len(locs))})", locs).fetchone()[0] == 0
    assert not c.execute("SELECT 1 FROM shops WHERE account_id=?", (acc["id"],)).fetchone()
    assert "MLHARBOR01" in fresh.STATE["revoked"]
    assert c.execute("SELECT COUNT(*) FROM payments").fetchone()[0] > 0                      # the other account is untouched
    # can be connected again later
    connect(client, "MLHARBOR01", backfill_days=7)
    assert c.execute("SELECT COUNT(*) FROM accounts WHERE merchant_id='MLHARBOR01'").fetchone()[0] == 1


def test_delete_refused_when_square_unreachable(client, fresh):
    connect(client, "MLHARBOR01", backfill_days=7)
    acc = db.conn().execute("SELECT id FROM accounts").fetchone()[0]
    requests.post(f"{fresh_url()}/__test/fail", json={"path": "/oauth2/revoke", "status": 503, "count": 10})
    client.post(f"/accounts/{acc}/delete", data={"csrf": csrf(client), "confirm": "DELETE"})
    assert db.conn().execute("SELECT 1 FROM accounts WHERE id=?", (acc,)).fetchone()
    assert "Nothing was deleted" in client.get("/accounts").get_data(as_text=True)


def fresh_url():
    import os
    return os.environ["SQUARE_BASE_URL"]


def test_delete_my_account_erases_all_my_data_only(fresh):
    ca, ua = make_user("a@example.com")
    cb, ub = make_user("b@example.com")
    connect(ca, "MLHARBOR01", backfill_days=7)
    connect(cb, "MLTHAMES02", backfill_days=7)
    c = db.conn()
    b_pay = c.execute("SELECT COUNT(*) FROM payments p JOIN accounts a ON a.id=p.account_id WHERE a.user_id=?", (ub,)).fetchone()[0]
    r = ca.post("/account/delete", data={"csrf": csrf(ca), "confirm": "DELETE", "password": "wrong-pass-1"})
    assert auth.get_user(ua)
    r = ca.post("/account/delete", data={"csrf": csrf(ca), "confirm": "DELETE", "password": PASSWORD})
    assert r.status_code == 302 and not auth.get_user(ua)
    assert "MLHARBOR01" in fresh.STATE["revoked"]
    assert not c.execute("SELECT 1 FROM accounts WHERE user_id=?", (ua,)).fetchone()
    assert not c.execute("SELECT 1 FROM accounts WHERE merchant_id='MLHARBOR01'").fetchone()
    assert not c.execute("SELECT 1 FROM user_settings WHERE user_id=?", (ua,)).fetchone()
    assert c.execute("SELECT COUNT(*) FROM payments p JOIN accounts a ON a.id=p.account_id WHERE a.user_id=?", (ub,)).fetchone()[0] == b_pay
    assert ca.get("/settings").status_code == 302                       # logged out
    y = flask_app.test_client(); y.get("/login")
    assert y.post("/login", data={"csrf": csrf(y), "email": "a@example.com", "password": PASSWORD}).status_code == 401


# ---- the website's existing data goes to the owner ----------------------------------------
def test_existing_data_is_claimed_by_owner_email_only(fresh):
    import json
    c = db.conn()
    # data from before sign-up existed: account without an owner + global settings
    with db.as_user(None):
        c.execute("INSERT INTO accounts(merchant_id, business_name, display_name, created_at, history_start, backfill_done) "
                  "VALUES ('MLOLD', 'Old Biz', 'Old Biz', '2026-01-01', '2026-01-01', 1)")
        db.set_setting("card_other_names", "Record Card Payment")
        db.set_setting("schedule", json.dumps({str(d): "23:59" for d in range(7)}))
    cb, ub = make_user("someone-else@example.com")
    assert c.execute("SELECT user_id FROM accounts WHERE merchant_id='MLOLD'").fetchone()[0] is None
    assert "Old Biz" not in cb.get("/accounts").get_data(as_text=True)
    ca, ua = make_user("owner@example.com")
    assert c.execute("SELECT user_id FROM accounts WHERE merchant_id='MLOLD'").fetchone()[0] == ua
    assert "Old Biz" in ca.get("/accounts").get_data(as_text=True)
    with db.as_user(ua):
        assert db.get_setting("schedule") == json.dumps({str(d): "23:59" for d in range(7)})
    # never claimed twice
    c.execute("INSERT INTO accounts(merchant_id, business_name, display_name, created_at) VALUES ('MLNEW2', 'X', 'X', '2026-01-01')")
    auth.claim_existing_data(ua)
    assert c.execute("SELECT user_id FROM accounts WHERE merchant_id='MLNEW2'").fetchone()[0] is None


def test_new_users_get_uae_friendly_defaults(fresh):
    x = flask_app.test_client(); x.get("/signup")
    x.post("/signup", data={"csrf": csrf(x), "email": "c@example.com", "agree": "1"})
    uid = auth.user_by_email("c@example.com")["id"]
    with db.as_user(uid):
        assert db.get_setting("sync_timezone") == "Asia/Dubai"
        assert scheduler.schedule()[0] == "23:59"
        assert "Visa" in db.get_setting("card_other_names")


def test_pages_do_not_crash(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=7)
    for p in ("/", "/accounts", "/settings", "/export", "/review", "/account", "/privacy"):
        assert client.get(p).status_code == 200, p
    anon = flask_app.test_client()
    for p in ("/", "/login", "/signup", "/forgot", "/privacy"):
        assert anon.get(p).status_code == 200, p


# ---- fixes from the security review --------------------------------------------------------
def test_nobody_but_the_email_owner_can_choose_the_password(fresh):
    # an attacker signs up with the victim's email (before or after the victim) - only the person who
    # can open the victim's inbox ever gets to choose a password
    for order in ("attacker-first", "victim-first"):
        mailer.OUTBOX.clear(); auth.reset_limits()
        email = f"victim-{order}@example.com"
        for who in (("att", "vic") if order == "attacker-first" else ("vic", "att")):
            x = flask_app.test_client(); x.get("/signup")
            assert x.post("/signup", data={"csrf": csrf(x), "email": email, "agree": "1"}).status_code == 200
        # nobody can log in yet (no password has been chosen)
        y = flask_app.test_client(); y.get("/login")
        assert y.post("/login", data={"csrf": csrf(y), "email": email, "password": "anything-123"}).status_code == 401
        token = link(last_mail(email), "verify")          # only in the victim's inbox
        vic = flask_app.test_client(); vic.get(f"/verify/{token}")
        vic.post(f"/verify/{token}", data={"csrf": csrf(vic), "password": "victim-pass-12", "password2": "victim-pass-12"})
        assert vic.post("/login", data={"csrf": csrf(vic), "email": email, "password": "victim-pass-12"}).status_code == 302
        # a later sign-up attempt changes nothing
        x = flask_app.test_client(); x.get("/signup")
        x.post("/signup", data={"csrf": csrf(x), "email": email, "agree": "1"})
        z = flask_app.test_client(); z.get("/login")
        assert z.post("/login", data={"csrf": csrf(z), "email": email, "password": "victim-pass-12"}).status_code == 302


@pytest.mark.parametrize("nxt", ["/%09/evil.com", "//evil.com", "/\\evil.com", "https://evil.com", "/ /evil.com",
                                 "javascript:alert(1)", "/%0d/evil.com"])
def test_login_never_redirects_to_another_site(fresh, nxt):
    make_user("a@example.com")
    c = flask_app.test_client(); c.get("/login")
    r = c.post(f"/login?next={nxt}", data={"csrf": csrf(c), "email": "a@example.com", "password": PASSWORD})
    loc = r.headers["Location"]
    assert loc in ("/", "http://localhost/"), loc


def test_login_keeps_safe_next_page(fresh):
    make_user("a@example.com")
    c = flask_app.test_client(); c.get("/login")
    r = c.post("/login?next=/settings", data={"csrf": csrf(c), "email": "a@example.com", "password": PASSWORD})
    assert r.headers["Location"].endswith("/settings")


def test_stranger_cannot_lock_you_out_from_another_network(fresh):
    make_user("a@example.com")
    bad = flask_app.test_client(); bad.get("/login")
    for _ in range(auth.MAX_FAILS + 2):
        bad.post("/login", data={"csrf": csrf(bad), "email": "a@example.com", "password": "nope-nope"},
                 headers={"CF-Connecting-IP": "1.1.1.1"})
    me = flask_app.test_client(); me.get("/login")
    r = me.post("/login", data={"csrf": csrf(me), "email": "a@example.com", "password": PASSWORD},
                headers={"CF-Connecting-IP": "2.2.2.2"})
    assert r.status_code == 302
    # the attacker can't dodge the network limit with a made-up X-Forwarded-For
    r = bad.post("/login", data={"csrf": csrf(bad), "email": "a@example.com", "password": PASSWORD},
                 headers={"CF-Connecting-IP": "1.1.1.1", "X-Forwarded-For": "9.9.9.9", "True-Client-IP": "8.8.8.8"})
    assert r.status_code == 401 and b"wait 15 minutes" in r.data


def test_emails_are_limited_per_address(fresh):
    make_user("a@example.com")
    mailer.OUTBOX.clear()
    c = flask_app.test_client(); c.get("/forgot")
    for _ in range(6):
        c.post("/forgot", data={"csrf": csrf(c), "email": "a@example.com"})
    assert len([m for m in mailer.OUTBOX if m[0] == "a@example.com"]) == auth.MAX_MAILS_PER_EMAIL
    assert "store_location_abc" in __import__("app.security", fromlist=["x"]).redact("Shop store_location_abc failed")


def test_legacy_account_cannot_be_taken_by_non_owner_and_is_still_collected(fresh):
    c = db.conn()
    with db.as_user(None):
        c.execute("INSERT INTO accounts(merchant_id, business_name, display_name, created_at, history_start, backfill_done) "
                  "VALUES ('MLHARBOR01', 'Harbor Coffee Co', 'Harbor', '2026-01-01', '2026-01-01', 1)")
    cb, ub = make_user("stranger@example.com")
    connect(cb, "MLHARBOR01", backfill_days=7)
    assert c.execute("SELECT user_id FROM accounts WHERE merchant_id='MLHARBOR01'").fetchone()[0] is None
    assert "already connected by another user" in cb.get("/accounts").get_data(as_text=True)
    # the scheduler still collects it (as the website itself) until the owner signs up
    import json
    from datetime import datetime
    from zoneinfo import ZoneInfo
    with db.as_user(None):
        db.set_setting("schedule", json.dumps({str(d): "00:01" for d in range(7)}))
        db.set_setting("last_scheduled_run", "")
        assert scheduler.tick(datetime.now(ZoneInfo("Asia/Dubai")).replace(hour=12)) == "ran"
    assert c.execute("SELECT user_id, trigger FROM sync_runs ORDER BY id DESC").fetchone()[0] is None


def test_delete_waits_for_running_sync(client, fresh):
    import threading, time
    connect(client, "MLHARBOR01", backfill_days=7)
    acc = db.conn().execute("SELECT id FROM accounts").fetchone()[0]
    sync._lock.acquire()
    done = {}
    def run():
        with db.as_user(client.uid):
            done["r"] = sync.delete_account(acc)
    t = threading.Thread(target=run); t.start()
    time.sleep(0.3)
    assert t.is_alive() and db.conn().execute("SELECT 1 FROM accounts WHERE id=?", (acc,)).fetchone()
    sync._lock.release()
    t.join(10)
    assert done["r"] == [] and not db.conn().execute("SELECT 1 FROM accounts WHERE id=?", (acc,)).fetchone()


def test_second_account_import_is_queued_not_lost(client, fresh):
    import threading
    sync._lock.acquire()                     # pretend a long import is running
    try:
        assert sync.sync_in_background("first", [101], user_id=client.uid)
        assert sync.sync_in_background("second", [102], user_id=client.uid)        # different account: queued
        assert not sync.sync_in_background("second", [102], user_id=client.uid)    # same job: not twice
    finally:
        sync._lock.release()
    wait_idle()


def test_secrets_redacted_from_logs():
    from app import security
    t = security.redact("GET /verify/AbCdEfGhIjKlMnOpQrStUvWx123 and /l/AbCdEfGhIjKlMnOpQrStUvWx123.html /reset/AbCdEfGhIjKlMnOpQrSt")
    assert "AbCdEfGhIjKlMnOp" not in t


def test_unconfirmed_signups_removed_after_a_week(fresh):
    x = flask_app.test_client(); x.get("/signup")
    x.post("/signup", data={"csrf": csrf(x), "email": "ghost@example.com", "agree": "1"})
    make_user("real@example.com")
    db.conn().execute("UPDATE users SET created_at='2020-01-01T00:00:00+00:00'")
    auth.prune_unconfirmed()
    assert not auth.user_by_email("ghost@example.com") and auth.user_by_email("real@example.com")


def test_change_email_only_after_the_new_address_confirms(fresh):
    import re
    from app import mailer
    from tests.conftest import PASSWORD
    c, uid = make_user("owner@example.com")
    # wrong password, invalid address, an address someone else uses: refused
    make_user("taken@example.com")
    for data in ({"new_email": "new@example.com", "password": "wrong"},
                 {"new_email": "not-an-email", "password": PASSWORD},
                 {"new_email": "taken@example.com", "password": PASSWORD}):
        c.post("/account/email", data=dict(data, csrf=csrf(c)))
        assert auth.get_user(uid)["email"] == "owner@example.com"
    mailer.OUTBOX.clear()
    c.post("/account/email", data={"csrf": csrf(c), "new_email": " New@Example.com ", "password": PASSWORD})
    assert auth.get_user(uid)["email"] == "owner@example.com"                      # not yet
    to_new = [m for m in mailer.OUTBOX if m[0] == "new@example.com"]
    assert to_new and any(m[0] == "owner@example.com" for m in mailer.OUTBOX)       # old address is told too
    link = re.search(r"https?://\S+/email/confirm/\S+", to_new[0][2]).group(0)
    path = "/" + link.split("/", 3)[3]
    fresh_browser = flask_app.test_client()                                       # works without being logged in
    r = fresh_browser.get(path)
    assert r.status_code == 302 and "/login" in r.headers["Location"]
    assert auth.get_user(uid)["email"] == "new@example.com"
    assert fresh_browser.get(path, follow_redirects=True).status_code == 200      # second use: refused, no change
    assert auth.get_user(uid)["email"] == "new@example.com"
    # log in with the new address; the old one no longer works
    assert flask_app.test_client().post("/login", data={"email": "owner@example.com", "password": PASSWORD,
                                                         "csrf": "x"}).status_code in (400, 401)
    c2 = flask_app.test_client(); c2.get("/login")
    r = c2.post("/login", data={"csrf": csrf(c2), "email": "new@example.com", "password": PASSWORD})
    assert r.status_code == 302


def test_dashboard_defaults_to_the_current_month(client, fresh):
    from datetime import timedelta
    from app.web import today_local
    t = today_local()
    page = client.get("/").get_data(as_text=True)
    first = t.replace(day=1)
    last = (t.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    assert f'name="from" value="{first.isoformat()}"' in page and f'name="to" value="{last.isoformat()}"' in page
    page = client.get("/?from=2026-01-05&to=2026-01-09").get_data(as_text=True)   # the user can still choose
    assert 'name="from" value="2026-01-05"' in page and 'name="to" value="2026-01-09"' in page


def _second_device(email, password):
    d = flask_app.test_client(); d.get("/login")
    assert d.post("/login", data={"csrf": csrf(d), "email": email, "password": password}).status_code == 302
    assert d.get("/account").status_code == 200
    return d


def test_password_change_lets_you_choose_to_log_out_other_devices(fresh):
    from tests.conftest import PASSWORD
    c, uid = make_user("owner@example.com")
    other = _second_device("owner@example.com", PASSWORD)
    assert "1</strong> other device" in c.get("/account").get_data(as_text=True)
    # keep other devices
    c.post("/account/password", data={"csrf": csrf(c), "current_password": PASSWORD,
                                      "new_password": "second-password-456", "new_password2": "second-password-456"})
    assert other.get("/account").status_code == 200 and c.get("/account").status_code == 200
    # log them out
    c.post("/account/password", data={"csrf": csrf(c), "current_password": "second-password-456", "logout_others": "1",
                                      "new_password": "third-password-789", "new_password2": "third-password-789"})
    assert other.get("/account").status_code == 302                      # sent to the login page
    assert c.get("/account").status_code == 200                          # this device stays logged in


def test_logout_other_devices_button(fresh):
    from tests.conftest import PASSWORD
    c, uid = make_user("owner@example.com")
    a, b = _second_device("owner@example.com", PASSWORD), _second_device("owner@example.com", PASSWORD)
    r = c.post("/account/logout-others", data={"csrf": csrf(c)}, follow_redirects=True)
    assert "Logged out of 2 other device(s)" in r.get_data(as_text=True)
    assert a.get("/account").status_code == 302 and b.get("/account").status_code == 302
    assert c.get("/account").status_code == 200
    assert c.post("/account/logout-others", data={}).status_code == 400  # needs the CSRF token


def test_email_change_can_log_out_other_devices_when_confirmed(fresh):
    import re
    from app import mailer
    from tests.conftest import PASSWORD
    c, uid = make_user("owner@example.com")
    other = _second_device("owner@example.com", PASSWORD)
    mailer.OUTBOX.clear()
    c.post("/account/email", data={"csrf": csrf(c), "new_email": "new@example.com", "password": PASSWORD,
                                   "logout_others": "1"})
    assert other.get("/account").status_code == 200                      # nothing happens before confirming
    link = re.search(r"https?://\S+/email/confirm/\S+", [m for m in mailer.OUTBOX if m[0] == "new@example.com"][0][2]).group(0)
    flask_app.test_client().get("/" + link.split("/", 3)[3])            # opened in a phone's mail app, say
    assert auth.get_user(uid)["email"] == "new@example.com"
    assert other.get("/account").status_code == 302                      # other device logged out
    assert c.get("/account").status_code == 200                          # the device that asked stays in
