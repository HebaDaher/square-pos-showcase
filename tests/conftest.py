"""Test setup: starts the simulated Square server and points the app at it."""
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


MOCK_PORT = _free_port()
TMP = tempfile.mkdtemp(prefix="sqsync-test-")
os.environ.update({
    "SQUARE_BASE_URL": f"http://127.0.0.1:{MOCK_PORT}",
    "SQUARE_ENVIRONMENT": "sandbox",
    "SQUARE_APPLICATION_ID": "sandbox-sq0idb-TESTAPP",
    "SQUARE_APPLICATION_SECRET": "sandbox-sq0csb-TESTSECRET-abcdefghijkl",
    "MOCK_APP_ID": "sandbox-sq0idb-TESTAPP",
    "MOCK_APP_SECRET": "sandbox-sq0csb-TESTSECRET-abcdefghijkl",
    "MOCK_REDIRECT_URL": "http://localhost/oauth/callback",
    "TOKEN_ENCRYPTION_KEY": Fernet.generate_key().decode(),
    "MAIL_DEV": "1",
    "MS_CLIENT_ID": "test-ms-client",
    "MS_CLIENT_SECRET": "test-ms-secret-value-123",
    "MS_AUTH_BASE": f"http://127.0.0.1:{MOCK_PORT}/__ms",
    "MS_GRAPH_BASE": f"http://127.0.0.1:{MOCK_PORT}/__graph",
    "OWNER_EMAIL": "owner@example.com",
    "PUBLIC_BASE_URL": "http://localhost",
    "SESSION_SECRET": "test-session-secret-xyz",
    "DATA_DIR": TMP,
    "ENABLE_SCHEDULER": "0",
})

from mock_square import server as mock  # noqa: E402
from app import auth, db, mailer, square_client, sync  # noqa: E402
from app.web import app as flask_app  # noqa: E402

_srv = make_server("127.0.0.1", MOCK_PORT, mock.app, threaded=True)
threading.Thread(target=_srv.serve_forever, daemon=True).start()

SLEEPS = []
square_client.sleep = lambda s: SLEEPS.append(s)


@pytest.fixture
def fresh():
    """Empty database + fresh sample data before each test."""
    c = db.conn()
    tok = db.set_user(None)
    for t in ("payments", "refunds", "shops", "accounts", "oauth_states", "sync_runs", "settings", "live_links",
              "onedrive", "email_tokens", "user_settings", "users"):
        c.execute(f"DELETE FROM {t}")
    db.init()
    db.set_setting("one_timezone_for_all", "0")
    mock.reset()
    mock.ms_reset()
    mailer.OUTBOX.clear()
    auth.reset_limits()
    SLEEPS.clear()
    yield mock
    db.reset_user(tok)


PASSWORD = "test-password-123"


def make_user(email="owner@example.com", password=PASSWORD):
    """Signs up through the website, clicks the emailed link, returns (logged-in client, user id)."""
    import re
    c = flask_app.test_client()
    c.get("/signup")
    r = c.post("/signup", data={"csrf": csrf(c), "email": email, "agree": "1"})
    assert r.status_code == 200, r.data[:300]
    link = [t for to, sub, t in mailer.OUTBOX if to == email][-1]
    token = re.search(r"/verify/([A-Za-z0-9_-]+)", link).group(1)
    assert c.get(f"/verify/{token}").status_code == 200                      # "choose your password" page
    r = c.post(f"/verify/{token}", data={"csrf": csrf(c), "password": password, "password2": password})
    assert r.status_code == 302 and "/login" in r.headers["Location"]       # confirmed, but not logged in by the link
    r = c.post("/login", data={"csrf": csrf(c), "email": email, "password": password})
    assert r.status_code == 302, r.data[:300]
    uid = auth.user_by_email(email)["id"]
    # The older tests check each shop's own Square time zone; the live tests switch the
    # default "one UAE time zone for all shops" back on themselves.
    with db.as_user(uid):
        db.set_setting("one_timezone_for_all", "0")
        db.set_setting("card_other_names", "")
    return c, uid


@pytest.fixture
def client(fresh):
    c, uid = make_user()
    c.uid = uid
    tok = db.set_user(uid)            # direct calls in the test run as this user too
    yield c
    db.reset_user(tok)


def csrf(client):
    with client.session_transaction() as s:
        if "csrf" not in s:
            s["csrf"] = "tok-" + str(time.time())
        return s["csrf"]


def wait_idle(timeout=60):
    t0 = time.time()
    time.sleep(0.05)
    while sync.is_running():
        if time.time() - t0 > timeout:
            raise TimeoutError("sync did not finish")
        time.sleep(0.05)


def leave_url(r):
    """The 'Opening Square/Microsoft…' page: returns the address it moves on to (and checks it does so by itself)."""
    import html, re
    assert r.status_code == 200, r.status_code
    page = r.get_data(as_text=True)
    meta = re.search(r'<meta http-equiv="refresh" content="0;url=([^"]+)">', page)
    link = re.search(r'id="leave" href="([^"]+)"', page)
    assert meta and link and html.unescape(meta.group(1)) == html.unescape(link.group(1))
    return html.unescape(link.group(1))


def connect(client, merchant_id, backfill_days=90):
    """Runs the full OAuth flow the way a browser would."""
    import requests
    from urllib.parse import urlparse, parse_qs
    r = client.post("/connect", data={"csrf": csrf(client), "backfill_days": str(backfill_days)})
    auth_url = leave_url(r)
    q = parse_qs(urlparse(auth_url).query)
    assert q["scope"] == ["MERCHANT_PROFILE_READ PAYMENTS_READ"]
    assert q["session"] == ["false"]
    # Square's page: the user signs in and clicks Allow -> Square redirects back with a code.
    page = requests.get(auth_url)
    assert page.status_code == 200
    approve = requests.get(f"{os.environ['SQUARE_BASE_URL']}/__mock/approve",
                           params={"merchant_id": merchant_id, "state": q["state"][0], "scope": q["scope"][0]},
                           allow_redirects=False)
    cb = urlparse(approve.headers["Location"])
    r = client.get(cb.path + "?" + cb.query)
    assert r.status_code == 302
    wait_idle()
    return r
