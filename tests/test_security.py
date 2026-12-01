"""Login hardening, team members with per-shop access, security headers, formula injection,
audit log and the move to the website's own address."""
import io
import os
import re
import time
from datetime import timedelta

import pytest
from openpyxl import load_workbook

from app import audit, auth, config, db, mailer, mfa, passwords
from app.web import app as flask_app
from tests.conftest import PASSWORD, connect, csrf, make_user


def login(c, email, pw=PASSWORD, **kw):
    c.get("/login")
    return c.post("/login", data={"csrf": csrf(c), "email": email, "password": pw}, **kw)


# ---- passwords -----------------------------------------------------------------------------
def test_passwords_are_argon2id_and_old_hashes_are_upgraded(fresh):
    c, uid = make_user("a@example.com")
    h = auth.get_user(uid)["password_hash"]
    assert h.startswith("$argon2id$v=19$m=19456,t=2,p=1$") and PASSWORD not in h
    assert passwords.verify_password(h, PASSWORD) and not passwords.verify_password(h, "wrong-pass")
    from werkzeug.security import generate_password_hash
    db.conn().execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(PASSWORD), uid))
    assert login(flask_app.test_client(), "a@example.com").status_code == 302          # old scrypt hash still works ...
    assert auth.get_user(uid)["password_hash"].startswith("$argon2id$")               # ... and is replaced


def test_passwords_never_logged(fresh, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    make_user("a@example.com")
    login(flask_app.test_client(), "a@example.com", "Wrong-Secret-Pass-77")
    assert PASSWORD not in caplog.text and "Wrong-Secret-Pass-77" not in caplog.text
    assert "Wrong-Secret-Pass-77" not in str([dict(r) for r in db.conn().execute("SELECT * FROM audit_log")])


# ---- sessions --------------------------------------------------------------------------------
def test_logout_ends_the_session_on_the_server(fresh):
    c, uid = make_user("a@example.com")
    with c.session_transaction() as s:
        stolen = dict(s)                                   # someone copied the cookie
    c.post("/logout", data={"csrf": csrf(c)})
    thief = flask_app.test_client()
    with thief.session_transaction() as s:
        s.update(stolen)
    assert thief.get("/settings").status_code == 302       # the copied cookie no longer works


def test_session_cookie_is_new_after_login_and_flags_are_set(fresh):
    c, uid = make_user("a@example.com")
    with c.session_transaction() as s:
        before = s["sid"]
    login(c, "a@example.com")
    with c.session_transaction() as s:
        assert s["sid"] != before                         # new session id on every login
    assert flask_app.config["SESSION_COOKIE_HTTPONLY"] and flask_app.config["SESSION_COOKIE_SAMESITE"] == "Lax"
    assert not db.conn().execute("SELECT 1 FROM sessions WHERE id_hash=?", (before,)).fetchone()   # only hashes stored


def test_idle_and_maximum_session_age(fresh):
    c, uid = make_user("a@example.com")
    old = (db.now_utc() - timedelta(minutes=config.SESSION_IDLE_MINUTES + 1)).isoformat()
    db.conn().execute("UPDATE sessions SET last_seen_at=?", (old,))
    assert c.get("/settings").status_code == 302
    login(c, "a@example.com")
    db.conn().execute("UPDATE sessions SET created_at=?", ((db.now_utc() - timedelta(hours=config.SESSION_MAX_HOURS + 1)).isoformat(),))
    assert c.get("/settings").status_code == 302


# ---- 2-step verification -----------------------------------------------------------------------
def turn_on_2step(c, uid):
    r = c.post("/account/2step/start", data={"csrf": csrf(c), "password": PASSWORD})
    assert r.status_code == 200
    secret = auth.mfa_pending_secret(uid)
    page = r.get_data(as_text=True)
    assert mfa.pretty(secret) in page
    r = c.post("/account/2step/confirm", data={"csrf": csrf(c), "code": "000000"})
    assert r.status_code == 400 and not auth.mfa_enabled(auth.get_user(uid))
    r = c.post("/account/2step/confirm", data={"csrf": csrf(c), "code": mfa.current_code(secret)})
    codes = re.findall(r"[0-9a-f]{6}-[0-9a-f]{6}", r.get_data(as_text=True))
    assert len(codes) == 10 and auth.mfa_enabled(auth.get_user(uid))
    return secret, codes


def test_two_step_login_with_code_and_recovery_code(fresh):
    c, uid = make_user("a@example.com")
    secret, codes = turn_on_2step(c, uid)
    u = auth.get_user(uid)
    assert secret not in (u["mfa_secret_enc"] or "") and codes[0] not in (u["mfa_recovery"] or "")   # stored protected
    x = flask_app.test_client()
    r = login(x, "a@example.com")
    assert r.headers["Location"].endswith("/login/code")
    assert x.get("/settings").status_code == 302                       # password alone is not enough
    assert x.post("/login/code", data={"csrf": csrf(x), "code": "123456"}).status_code == 401
    # same code can't be used twice (it was used while switching on)
    assert x.post("/login/code", data={"csrf": csrf(x), "code": mfa.current_code(secret)}).status_code == 401
    nxt = mfa.current_code(secret, time.time() + 30)
    assert x.post("/login/code", data={"csrf": csrf(x), "code": nxt}).status_code == 302
    assert x.get("/settings").status_code == 200
    # recovery code works once
    y = flask_app.test_client(); login(y, "a@example.com")
    assert y.post("/login/code", data={"csrf": csrf(y), "code": codes[0].upper()}).status_code == 302
    z = flask_app.test_client(); login(z, "a@example.com")
    assert z.post("/login/code", data={"csrf": csrf(z), "code": codes[0]}).status_code == 401
    # wrong codes are limited
    w = flask_app.test_client(); login(w, "a@example.com")
    for _ in range(auth.MAX_FAILS):
        w.post("/login/code", data={"csrf": csrf(w), "code": "111111"})
    r = w.post("/login/code", data={"csrf": csrf(w), "code": codes[1]})
    assert r.status_code == 401 and b"15 minutes" in r.data


def test_switching_off_two_step_needs_password_and_code(fresh):
    c, uid = make_user("a@example.com")
    secret, codes = turn_on_2step(c, uid)
    c.post("/account/2step/disable", data={"csrf": csrf(c), "password": PASSWORD, "code": "000000"})
    assert auth.mfa_enabled(auth.get_user(uid))
    c.post("/account/2step/disable", data={"csrf": csrf(c), "password": PASSWORD, "code": codes[2]})
    assert not auth.mfa_enabled(auth.get_user(uid))


# ---- team members --------------------------------------------------------------------------------
def invite(owner_client, email, shop_ids):
    r = owner_client.post("/team/invite", data={"csrf": csrf(owner_client), "email": email, "shop": [str(i) for i in shop_ids]})
    assert r.status_code == 302
    token = re.search(r"/verify/([A-Za-z0-9_-]+)", [t for to, s, t in mailer.OUTBOX if to == email][-1]).group(1)
    m = flask_app.test_client(); m.get(f"/verify/{token}")
    m.post(f"/verify/{token}", data={"csrf": csrf(m), "password": "member-pass-1", "password2": "member-pass-1"})
    assert login(m, email, "member-pass-1").status_code == 302
    return m


def test_member_sees_only_given_shops_and_cannot_change_anything(fresh):
    owner, ouid = make_user("owner@example.com")
    connect(owner, "MLDUBAI004", backfill_days=30)
    with db.as_user(ouid):
        shops = {s["square_name"]: s["id"] for s in db.my_shops()}
    marina, kiosk = shops["Al Noor - Dubai Marina"], shops["Al Noor - Mall Kiosk"]
    m = invite(owner, "manager@example.com", [marina])
    page = m.get("/?from=2000-01-01&to=2100-01-01").get_data(as_text=True)
    assert "Dubai Marina" in page and "Mall Kiosk" not in page
    # Excel: the full workbook and the custom export only contain the given shop
    wb = load_workbook(io.BytesIO(m.get("/download").data))
    text = " ".join(str(c.value) for ws in wb for row in ws.iter_rows() for c in row if c.value is not None)
    assert "Dubai Marina" in text and "Mall Kiosk" not in text
    r = m.get(f"/export?download=1&shop={kiosk}&period=day")
    assert r.status_code == 302                                     # not their shop -> nothing exported
    r = m.get(f"/export?download=1&shop={marina}&shop={kiosk}&period=month")
    ws = load_workbook(io.BytesIO(r.data)).active
    assert [ws.cell(row=4, column=c).value for c in range(2, ws.max_column + 1, 3)] == ["Al Noor - Dubai Marina", "Total"]
    # owner-only pages and actions are refused by the server (not just hidden)
    acc = db.conn().execute("SELECT id FROM accounts").fetchone()[0]
    for path in ("/accounts", "/settings", "/team", "/activity", "/status"):
        assert m.get(path).status_code == 403, path
    for path, data in (("/sync-now", {}), (f"/shops/{marina}", {"display_name": "x"}), (f"/accounts/{acc}/disconnect", {}),
                       (f"/accounts/{acc}/delete", {"confirm": "DELETE"}), ("/onedrive/connect", {}),
                       ("/live/new", {"shop": str(marina)}), ("/team/invite", {"email": "x@example.com", "shop": str(marina)}),
                       ("/connect", {"backfill_days": "0"})):
        assert m.post(path, data=dict(data, csrf=csrf(m))).status_code == 403, path
    assert db.conn().execute("SELECT status FROM accounts").fetchone()[0] != "disconnected"
    # owner widens access, then removes the person: they are logged out at once
    owner.post(f"/team/{auth.user_by_email('manager@example.com')['id']}/shops",
               data={"csrf": csrf(owner), "shop": [str(marina), str(kiosk)]})
    assert "Mall Kiosk" in m.get("/?from=2000-01-01&to=2100-01-01").get_data(as_text=True)
    owner.post(f"/team/{auth.user_by_email('manager@example.com')['id']}/remove", data={"csrf": csrf(owner)})
    assert m.get("/").status_code == 200 and b"Create a free account" in m.get("/").data
    assert not auth.user_by_email("manager@example.com")
    assert owner.get("/settings").status_code == 200                 # the owner is unaffected


def test_owner_cannot_manage_someone_elses_team(fresh):
    a, ua = make_user("a@example.com")
    b, ub = make_user("b@example.com")
    connect(a, "MLHARBOR01", backfill_days=7)
    with db.as_user(ua):
        sid = db.my_shops()[0]["id"]
    invite(a, "m@example.com", [sid])
    mid = auth.user_by_email("m@example.com")["id"]
    b.post(f"/team/{mid}/remove", data={"csrf": csrf(b)})
    b.post(f"/team/{mid}/shops", data={"csrf": csrf(b), "shop": "1"})
    assert auth.user_by_email("m@example.com") and auth.member_shop_ids(mid) == [sid]
    # b can't invite with a's shop
    b.post("/team/invite", data={"csrf": csrf(b), "email": "n@example.com", "shop": str(sid)})
    assert not auth.user_by_email("n@example.com")


# ---- headers, injection, audit, domain ------------------------------------------------------------
def test_security_headers_and_no_inline_scripts(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=7)
    for path in ("/", "/accounts", "/settings", "/export", "/account", "/team", "/status", "/activity"):
        r = client.get(path)
        csp = r.headers["Content-Security-Policy"]
        assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-inline" not in csp.split("style-src")[0]
        assert r.headers["X-Frame-Options"] == "DENY" and r.headers["X-Content-Type-Options"] == "nosniff"
        html = r.get_data(as_text=True)
        assert not re.search(r"<script>(?!</script>)|\son(click|submit|change|load)=", html), path


def test_excel_formula_injection_is_neutralised(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=7)
    sid = db.my_shops()[0]["id"]
    evil = '=HYPERLINK("http://evil.example","Click")'
    client.post(f"/shops/{sid}", data={"csrf": csrf(client), "display_name": evil, "closing_time": "", "tz_override": ""})
    assert db.my_shop(sid)["display_name"] == evil
    for data in (client.get("/download").data, client.get(f"/export?download=1&shop={sid}&period=day").data):
        wb = load_workbook(io.BytesIO(data))
        cells = [c for ws in wb for row in ws.iter_rows() for c in row if isinstance(c.value, str) and "HYPERLINK" in c.value]
        assert cells and all(c.data_type == "s" and not c.value.startswith("=") for c in cells)
        assert any(c.value.startswith("'=HYPERLINK") for c in cells)
        # the app's own totals formulas still work
        assert any(isinstance(c.value, str) and c.value.startswith("=SUMIFS(") for ws in wb for row in ws.iter_rows() for c in row) \
            or len(wb.worksheets) == 1
    r = client.post("/live/new", data={"csrf": csrf(client), "shop": str(sid), "period": "day", "range": "this_month"})
    token = re.search(r"/l/([A-Za-z0-9_-]+)\.html", r.data.decode()).group(1)
    html = flask_app.test_client().get(f"/l/{token}.html").get_data(as_text=True)
    assert "&#x27;=HYPERLINK" in html and ">=HYPERLINK" not in html


def test_audit_log_records_actions_without_secrets(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=7)
    sid = db.my_shops()[0]["id"]
    client.get(f"/export?download=1&shop={sid}&period=day")
    login(flask_app.test_client(), "owner@example.com", "not-my-password")
    events = [r["event"] for r in audit.recent(client.uid)]
    for e in ("signed_up", "email_confirmed_password_set", "login", "square_connected", "excel_export", "login_failed"):
        assert e in events, e
    page = client.get("/activity").get_data(as_text=True)
    assert "excel export" in page and "square connected" in page
    dump = str([dict(r) for r in db.conn().execute("SELECT * FROM audit_log")])
    assert PASSWORD not in dump and "not-my-password" not in dump and "EAAA" not in dump
    # another user's log is not visible
    other, ouid = make_user("other@example.com")
    assert "square connected" not in other.get("/activity").get_data(as_text=True)


def test_old_onrender_address_redirects_to_own_domain(fresh, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "https://pos.example.com")
    c = flask_app.test_client()
    r = c.get("/login?next=/settings", base_url="https://square-pos-sales.onrender.com")
    assert r.status_code == 301 and r.headers["Location"] == "https://pos.example.com/login?next=/settings"
    assert c.get("/healthz", base_url="https://square-pos-sales.onrender.com").status_code == 200    # uptime checks keep working
    assert c.get("/login", base_url="https://pos.example.com").status_code == 200
    r = c.get("/login", base_url="https://pos.example.com")
    assert "max-age=31536000" in r.headers["Strict-Transport-Security"]


def test_dashboard_shows_each_shop_with_next_step(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=7)
    sid = db.my_shops()[0]["id"]
    db.conn().execute("UPDATE shops SET last_error=? WHERE id=?",
                      ("Square no longer accepts this connection (access was revoked or expired). Reconnect the account.", sid))
    page = client.get("/").get_data(as_text=True)
    assert "Today so far" in page and "Last successful sync" in page
    assert "Connect a Square account and sign in to this account again" in page


# ---- fixes from the OWASP ASVS review ------------------------------------------------------------
def test_two_step_cannot_be_switched_off_by_starting_setup_again(fresh):
    c, uid = make_user("a@example.com")
    turn_on_2step(c, uid)
    r = c.post("/account/2step/start", data={"csrf": csrf(c), "password": PASSWORD})
    assert r.status_code == 302 and auth.mfa_enabled(auth.get_user(uid))
    x = flask_app.test_client()
    assert login(x, "a@example.com").headers["Location"].endswith("/login/code")


def test_same_code_accepted_only_once_even_at_the_same_moment(fresh):
    import threading
    c, uid = make_user("a@example.com")
    secret, codes = turn_on_2step(c, uid)
    results = []
    barrier = threading.Barrier(4)
    def go():
        barrier.wait()
        try:
            results.append(auth.mfa_check_login(uid, codes[5]))
        except auth.AuthError:
            results.append("refused")
    ts = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert results.count("recovery") == 1


def test_member_status_and_live_links_hide_owner_details(fresh):
    owner, ouid = make_user("owner@example.com")
    connect(owner, "MLDUBAI004", backfill_days=7)
    with db.as_user(ouid):
        shops = {s["square_name"]: s["id"] for s in db.my_shops()}
    owner.post("/live/new", data={"csrf": csrf(owner), "shop": str(shops["Al Noor - Mall Kiosk"]), "period": "day",
                                  "range": "this_month", "name": "Kiosk secret link"})
    db.conn().execute("UPDATE sync_runs SET status='error', message='Al Noor - Mall Kiosk: failed'")
    m = invite(owner, "manager@example.com", [shops["Al Noor - Dubai Marina"]])
    j = m.get("/status.json").get_json()
    assert "message" not in (j["last"] or {}) and "Kiosk" not in str(j)
    assert "Kiosk secret link" not in m.get("/export").get_data(as_text=True)
    assert "Kiosk secret link" in owner.get("/export").get_data(as_text=True)


def test_unaccepted_invitation_does_not_capture_own_signup(fresh):
    owner, ouid = make_user("owner@example.com")
    connect(owner, "MLDUBAI004", backfill_days=7)
    with db.as_user(ouid):
        sid = db.my_shops()[0]["id"]
    owner.post("/team/invite", data={"csrf": csrf(owner), "email": "victim@example.com", "shop": str(sid)})
    assert auth.user_by_email("victim@example.com")["role"] == "member"
    # a stranger signing up with that email changes nothing; the inbox owner gets both choices
    x = flask_app.test_client(); x.get("/signup")
    x.post("/signup", data={"csrf": csrf(x), "email": "victim@example.com", "agree": "1"})
    assert auth.user_by_email("victim@example.com")["role"] == "member"
    mail = [t for to, s, t in mailer.OUTBOX if to == "victim@example.com"][-1]
    assert "owner@example.com" in mail and "/verify/" in mail and "/decline/" in mail
    decline = re.search(r"/decline/([A-Za-z0-9_-]+)", mail).group(1)
    v = flask_app.test_client()
    r = v.get(f"/decline/{decline}")
    assert r.status_code == 302 and "/verify/" in r.headers["Location"]
    v.get(r.headers["Location"])
    v.post(r.headers["Location"], data={"csrf": csrf(v), "password": "violet-harbour-77", "password2": "violet-harbour-77"})
    assert login(v, "victim@example.com", "violet-harbour-77").status_code == 302
    u = auth.user_by_email("victim@example.com")
    assert u["role"] == "owner" and u["workspace_id"] is None and v.get("/accounts").status_code == 200
    assert flask_app.test_client().get(f"/decline/{decline}").status_code == 302          # link works once


def test_common_and_email_based_passwords_refused(fresh):
    for bad in ("password123", "12345678", "qwertyuiop", "aaaaaaaa", "zoe-the-best1"):
        with pytest.raises(auth.AuthError):
            auth.check_password_rules(bad, "zoe-the-best@example.com" if bad.startswith("zoe") else "x@example.com")
    auth.check_password_rules("purple-camel-river", "x@example.com")


def test_signups_limited_per_network_and_limits_survive_restart(fresh):
    x = flask_app.test_client(); x.get("/signup")
    codes = [x.post("/signup", data={"csrf": csrf(x), "email": f"s{i}@example.com", "agree": "1"},
                    headers={"CF-Connecting-IP": "5.5.5.5"}).status_code for i in range(auth.MAX_SIGNUPS_PER_IP + 2)]
    assert codes[:auth.MAX_SIGNUPS_PER_IP] == [200] * auth.MAX_SIGNUPS_PER_IP and codes[-1] == 400
    assert auth.get_user(auth.user_by_email("s1@example.com")["id"])["password_hash"].startswith(auth.UNUSABLE)
    # wrong-password counters are kept in the database, not in memory
    make_user("a@example.com")
    y = flask_app.test_client()
    for _ in range(auth.MAX_FAILS):
        login(y, "a@example.com", "nope-nope-nope", headers={"CF-Connecting-IP": "6.6.6.6"})
    assert db.conn().execute("SELECT COUNT(*) FROM auth_limits WHERE key LIKE 'e:a@example.com|%'").fetchone()[0] == 1
    assert auth._locked("e:a@example.com|6.6.6.6")


def test_connect_hands_off_with_a_page_not_a_form_redirect(client, fresh):
    """Square forwards from connect.squareup.com to its own login pages. If /connect answered the form with a
    redirect, the browser would apply form-action to that whole chain and silently stop ("Working…" forever)."""
    from tests.conftest import leave_url
    r = client.post("/connect", data={"csrf": csrf(client), "backfill_days": "0"})
    assert r.status_code == 200 and "Location" not in r.headers
    assert leave_url(r).startswith(os.environ["SQUARE_BASE_URL"] + "/oauth2/authorize?")
    assert "form-action 'self'" in r.headers["Content-Security-Policy"]       # the protection itself is kept
    assert r.headers["Cache-Control"] == "no-store"


def test_home_screen_icon_and_manifest_are_public(client):
    """'Add to Home Screen' fetches these without being logged in."""
    for path in ("/apple-touch-icon.png", "/favicon.ico", "/static/icons/icon-192.png",
                 "/static/icons/maskable-512.png", "/static/manifest.webmanifest"):
        r = client.get(path)
        assert r.status_code == 200, path
    page = client.get("/login", follow_redirects=True).get_data(as_text=True)
    assert 'rel="apple-touch-icon"' in page and 'rel="manifest"' in page
