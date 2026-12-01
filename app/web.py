"""Web dashboard (Flask). Run with:  gunicorn -w 1 --threads 8 -b 0.0.0.0:$PORT app.web:app
Use exactly ONE worker so only one copy of the daily scheduler runs."""
import hmac
import time
import json
import logging
import secrets
from datetime import date, datetime, timedelta
from functools import wraps
from zoneinfo import ZoneInfo, available_timezones

from flask import Flask, abort, flash, g, redirect, render_template, request, send_file, session, url_for, jsonify

import io
from . import audit, auth, backup, config, db, export, live, live_sync, mailer, mfa, onedrive, reports, scheduler, security, sync
from . import square_client as sq
from .excel import build_workbook

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
security.install_log_redaction()
for _secret in (config.SQUARE_APPLICATION_SECRET, config.MS_CLIENT_SECRET, config.RESEND_API_KEY,
                config.TOKEN_ENCRYPTION_KEY, config.SESSION_SECRET):
    security.register_secret(_secret)
log = logging.getLogger("web")

app = Flask(__name__)
app.secret_key = config.SESSION_SECRET or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=config.PUBLIC_BASE_URL.startswith("https://"),
    PERMANENT_SESSION_LIFETIME=timedelta(hours=config.SESSION_MAX_HOURS),
    # "__Host-" name: browsers only accept it over HTTPS, for this exact host, path / (ASVS 3.3)
    SESSION_COOKIE_NAME="__Host-session" if config.PUBLIC_BASE_URL.startswith("https://") else "session",
)

backup.startup()              # loads saved data from the private GitHub backup on a fresh machine
if backup.ready():
    db.init()
    sync.repair_after_restart()
    sync.ensure_business_dates()
    if config.ENABLE_SCHEDULER and not config.missing_settings():
        scheduler.start()
        live_sync.start()
        onedrive.start()
else:                         # GitHub unreachable at start-up: keep trying; never start empty
    import threading as _t
    _t.Thread(target=backup.retry_restore_loop, daemon=True).start()

TIMEZONES = sorted(available_timezones())
CLOSING_CHOICES = [f"{h:02d}:{m:02d}" for h in range(0, 12) for m in (0, 30)]
BACKFILL_CHOICES = [0, 7, 30, 90, 180, 365, 730]


# ---- helpers ------------------------------------------------------------------
@app.before_request
def load_user():
    """Every request runs as the logged-in person's workspace (0 = nobody), so it only ever
    sees that data. A team member works in their owner's workspace, limited to their shops.
    The login itself is a server-side session row: logging out or removing a person ends it."""
    g.user = None
    g.ws = 0
    g.member = False
    canonical = _canonical_redirect()
    if canonical:
        return canonical
    sid = session.get("sid")
    if sid and backup.ready():
        u = auth.session_user(sid)
        if u:
            g.user = u
            g.member = u["role"] == "member"
            g.ws = u["workspace_id"] if g.member else u["id"]
        else:
            session.pop("sid", None)
    g.user_token = db.set_user(g.ws)
    g.shops_token = db.set_allowed_shops(auth.member_shop_ids(g.user["id"]) if g.member else None)


# Pages that show sales. A person the owner gave expenses only (sales_access = 0) can't open
# them, even with a direct link; the expense pages check their own permissions.
SALES_ENDPOINTS = {"dashboard", "sync_now", "status_json", "download", "export_page", "live_new", "live_stop", "review"}


def sales_allowed():
    return not (g.get("user") and g.get("member") and not g.user["sales_access"])


app.jinja_env.globals["sales_allowed"] = sales_allowed


@app.before_request
def expense_only_users():
    if g.get("user") and not sales_allowed() and request.endpoint in SALES_ENDPOINTS:
        if request.endpoint == "dashboard" and config.EXPENSES_ENABLED:
            return redirect(url_for("expenses.home"))
        from . import alerts
        alerts.access_denied(g.user, f"sales page {request.path}")
        return render_template("message.html", title="Not available for your login",
                               text="Your login is for expenses only. Ask the owner if you need to see sales."), 403


def _canonical_redirect():
    """Visitors to the old *.onrender.com address are sent to the website's own address (PUBLIC_BASE_URL)."""
    from urllib.parse import urlsplit
    want = urlsplit(config.PUBLIC_BASE_URL).netloc.lower()
    host = (request.host or "").lower()
    if (want and host != want and host.endswith(".onrender.com") and not want.endswith(".onrender.com")
            and request.path != "/healthz"):
        q = ("?" + request.query_string.decode("latin-1")) if request.query_string else ""
        return redirect(config.PUBLIC_BASE_URL + request.path + q, code=301 if request.method in ("GET", "HEAD") else 308)
    return None


@app.teardown_request
def unload_user(exc=None):
    tok = getattr(g, "user_token", None)
    if tok is not None:
        db.reset_user(tok)
    tok = getattr(g, "shops_token", None)
    if tok is not None:
        db.reset_allowed_shops(tok)


def is_owner():
    """The website owner (OWNER_EMAIL): sees backup and setup information."""
    return bool(g.get("user") and not g.get("member") and config.OWNER_EMAIL
                and g.user["email"].lower() == config.OWNER_EMAIL)


def is_member():
    return bool(g.get("member"))


app.jinja_env.globals["is_member"] = is_member


def audit_event(event, detail="", user=None, workspace_id=None, email=None):
    audit.record(event, detail, user=user if user is not None else g.get("user"),
                 workspace_id=workspace_id, ip=client_ip(), email=email)


app.jinja_env.globals["is_owner"] = is_owner
app.jinja_env.globals["onedrive_available"] = config.onedrive_configured


def check_csrf():
    sent = request.form.get("csrf", "")
    if not sent or not hmac.compare_digest(sent, session.get("csrf", "")):
        abort(400, "Form expired — reload the page and try again.")


def client_ip():
    # Render runs every service behind Cloudflare, which always overwrites CF-Connecting-IP with the
    # real visitor address. X-Forwarded-For and True-Client-IP are NOT used: visitors can fake them.
    v = request.headers.get("CF-Connecting-IP", "").strip()
    return v[:64] if v else (request.remote_addr or "")


def _origin(url):
    from urllib.parse import urlsplit
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}" if p.scheme and p.netloc else ""


# Forms may only go to this website, Square's sign-in page and Microsoft's sign-in page
# (the Connect buttons post here, then redirect there).
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
       "form-action 'self' " + " ".join(sorted({_origin(config.SQUARE_BASE_URL), _origin(config.MS_AUTH_BASE),
                                              "https://login.live.com"} - {""})))


@app.after_request
def headers(resp):
    if request.method == "POST" and resp.status_code < 400 and request.endpoint not in ("login", "logout", "sync_now", "connect"):
        backup.request_backup(request.endpoint)
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers.setdefault("Content-Security-Policy", CSP)     # receipts set a stricter one
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
    resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    if config.PUBLIC_BASE_URL.startswith("https://"):
        resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if resp.mimetype in ("text/html", "application/json") or request.endpoint in ("download", "export_page", "live_new"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.errorhandler(403)
def forbidden(e):
    return render_template("message.html", title="Not available for your login",
                           text="This page is only for the shop owner. Ask them if you need it."), 403


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


def login_required(view):
    @wraps(view)
    def wrapped(*a, **kw):
        missing = config.missing_settings()
        if missing:
            return render_template("setup.html", missing=missing), 503
        if not backup.ready():
            return render_template("setup.html", missing=[], backup_problem=backup.state["message"]), 503
        if not g.user:
            return redirect(url_for("login", next=request.path))
        if request.method == "POST":
            check_csrf()
        return view(*a, **kw)
    return wrapped


def owner_required(view):
    """Pages that change things (Square accounts, settings, team, OneDrive, live links):
    the owner only. Checked here on the server, not just by hiding buttons."""
    @wraps(view)
    def wrapped(*a, **kw):
        if g.get("user") and g.get("member"):
            abort(403)
        return view(*a, **kw)
    return login_required(wrapped)


def local_time(ts):
    if not ts:
        return "never"
    tz = ZoneInfo(db.get_setting("sync_timezone") or "UTC")
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(tz).strftime("%d %b %Y %H:%M")


app.jinja_env.filters["local"] = local_time
app.jinja_env.filters["money"] = lambda v, cur: reports.fmt_money(v, cur)
app.jinja_env.filters["nice_date"] = lambda d: date.fromisoformat(d).strftime("%a %d %b %Y") if d else ""


def today_local():
    return datetime.now(ZoneInfo(db.get_setting("sync_timezone") or "UTC")).date()


# ---- sign up / log in ---------------------------------------------------------------
def _setup_page():
    missing = config.missing_settings()
    if missing:
        return render_template("setup.html", missing=missing), 503
    if not backup.ready():
        return render_template("setup.html", missing=[], backup_problem=backup.state["message"]), 503
    return None


def _safe_next(nxt):
    """Only a path on this website (no other host, no tricks with tabs/backslashes)."""
    from urllib.parse import urlsplit
    if not nxt or any(ord(ch) < 33 or ch == chr(92) for ch in nxt):
        return "/"
    parts = urlsplit(nxt)
    if parts.scheme or parts.netloc or not nxt.startswith("/") or nxt.startswith("//"):
        return "/"
    return nxt


def _start_session(u):
    """New random session id after every login (no session fixation)."""
    old = session.get("sid")
    if old:
        auth.end_session(old)
    session.clear()
    session.permanent = True
    session["sid"] = auth.create_session(u["id"], client_ip(), request.headers.get("User-Agent", ""))


@app.route("/signup", methods=["GET", "POST"])
def signup():
    blocked = _setup_page()
    if blocked:
        return blocked
    if g.user:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        check_csrf()
        email = request.form.get("email", "")
        if not request.form.get("agree"):
            flash("Please tick the box to accept the privacy notice.", "error")
        else:
            try:
                new_uid = auth.sign_up(email, config.PUBLIC_BASE_URL, ip=client_ip())
                if new_uid:
                    audit.record("signed_up", "", user=auth.get_user(new_uid), ip=client_ip())
                return render_template("check_email.html", email=auth.normalize_email(email))
            except auth.AuthError as e:
                flash(str(e), "error")
            except mailer.MailError as e:
                flash(str(e), "error")
        return render_template("signup.html", email=email), 400
    return render_template("signup.html", email="")


@app.route("/verify/<token>", methods=["GET", "POST"])
def verify_email(token):
    """The emailed link: confirms the email and lets the person choose their password."""
    blocked = _setup_page()
    if blocked:
        return blocked
    uid = auth.peek_token(token, "verify")
    if not uid:
        flash("This confirmation link has expired or was already used. Sign up again with the same email "
              "to get a new link, or log in if you already chose a password.", "error")
        return redirect(url_for("login"))
    if request.method == "POST":
        check_csrf()
        pw, pw2 = request.form.get("password", ""), request.form.get("password2", "")
        if pw != pw2:
            flash("The two passwords are not the same.", "error")
            return render_template("reset.html", verify=True, email=auth.get_user(uid)["email"]), 400
        try:
            uid = auth.verify(token, pw)
        except auth.AuthError as e:
            flash(str(e), "error")
            return render_template("reset.html", verify=True, email=auth.get_user(uid)["email"]), 400
        if not uid:
            flash("This confirmation link has expired or was already used.", "error")
            return redirect(url_for("login"))
        backup.request_backup("email confirmed")
        audit.record("email_confirmed_password_set", "", user=auth.get_user(uid), ip=client_ip())
        # Not logged in automatically: a link someone else sent you could otherwise log you into THEIR account.
        session.clear()
        flash("Your account is ready. Log in with your email and the password you just chose.", "success")
        return redirect(url_for("login", email=auth.get_user(uid)["email"]))
    return render_template("reset.html", verify=True, email=auth.get_user(uid)["email"])


@app.route("/decline/<token>")
def decline_invite(token):
    """'No thanks' to a team invitation: the person gets their own account instead."""
    blocked = _setup_page()
    if blocked:
        return blocked
    new_token = auth.decline_invitation(token, config.PUBLIC_BASE_URL)
    if not new_token:
        flash("This link has expired or was already used.", "error")
        return redirect(url_for("login"))
    audit.record("invitation_declined", "", user=None, ip=client_ip())
    flash("The invitation was declined. Choose a password for your own account.", "success")
    return redirect(url_for("verify_email", token=new_token))


@app.route("/resend", methods=["POST"])
def resend_verification():
    check_csrf()
    u = auth.user_by_email(request.form.get("email", ""))
    try:
        if u and not u["verified_at"] and auth.email_allowed(u["email"], client_ip(), "verify"):
            auth.send_verification(u["id"], config.PUBLIC_BASE_URL)
    except mailer.MailError as e:
        flash(str(e), "error")
    return render_template("check_email.html", email=auth.normalize_email(request.form.get("email", "")))


@app.route("/login", methods=["GET", "POST"])
def login():
    blocked = _setup_page()
    if blocked:
        return blocked
    if g.user and request.method == "GET":
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        check_csrf()
        email = request.form.get("email", "")
        try:
            u, verified = auth.log_in(email, request.form.get("password", ""), client_ip())
        except auth.AuthError as e:
            known = auth.user_by_email(email)
            audit.record("login_failed", str(e), user=known, ip=client_ip(), email=auth.normalize_email(email)[:200])
            return render_template("login.html", error=str(e), email=email), 401
        if not verified:
            return render_template("login.html", email=email, unverified=True,
                                   error="Please confirm your email first — we sent you a link when you signed up."), 403
        nxt = _safe_next(request.args.get("next"))
        if auth.mfa_enabled(u):                      # second step: code from the authenticator app
            session.clear()
            session["mfa_uid"] = u["id"]
            session["mfa_since"] = int(time.time())
            session["mfa_next"] = nxt
            return redirect(url_for("login_code"))
        _start_session(u)
        audit_event("login", "", user=u)
        return redirect(nxt)
    return render_template("login.html", email=(request.args.get("email") or "")[:200])


@app.route("/login/code", methods=["GET", "POST"])
def login_code():
    uid = session.get("mfa_uid")
    if not uid or time.time() - session.get("mfa_since", 0) > 300:
        session.pop("mfa_uid", None)
        flash("Please log in again.", "error")
        return redirect(url_for("login"))
    if request.method == "POST":
        check_csrf()
        u = auth.get_user(uid)
        try:
            how = auth.mfa_check_login(uid, request.form.get("code", ""), client_ip())
        except auth.AuthError as e:
            audit.record("login_code_failed", "", user=u, ip=client_ip())
            return render_template("login_code.html", error=str(e)), 401
        nxt = session.get("mfa_next") or "/"
        _start_session(u)
        audit_event("login", "with recovery code" if how == "recovery" else "with authenticator code", user=u)
        if how == "recovery":
            flash(f"You used a recovery code. {auth.recovery_left(auth.get_user(uid))} left — "
                  "make new ones in My account if you're running low.", "info")
        return redirect(_safe_next(nxt))
    return render_template("login_code.html")


@app.route("/logout", methods=["POST"])
def logout():
    check_csrf()
    if g.user:
        audit_event("logout")
    auth.end_session(session.get("sid"))             # the session is deleted on the server, not just forgotten
    session.clear()
    flash("You're logged out.", "success")
    return redirect(url_for("login"))


@app.route("/forgot", methods=["GET", "POST"])
def forgot():
    blocked = _setup_page()
    if blocked:
        return blocked
    if request.method == "POST":
        check_csrf()
        try:
            if auth.email_allowed(request.form.get("email", ""), client_ip(), "reset"):
                auth.request_reset(request.form.get("email", ""), config.PUBLIC_BASE_URL)
                known = auth.user_by_email(request.form.get("email", ""))
                if known:
                    audit.record("password_reset_requested", "", user=known, ip=client_ip())
        except mailer.MailError as e:
            flash(str(e), "error")
            return render_template("forgot.html"), 503
        return render_template("check_email.html", email=auth.normalize_email(request.form.get("email", "")), reset=True)
    return render_template("forgot.html")


@app.route("/reset/<token>", methods=["GET", "POST"])
def reset(token):
    blocked = _setup_page()
    if blocked:
        return blocked
    if not auth.peek_token(token, "reset"):
        flash("This reset link has expired or was already used. Please ask for a new one.", "error")
        return redirect(url_for("forgot"))
    if request.method == "POST":
        check_csrf()
        pw, pw2 = request.form.get("password", ""), request.form.get("password2", "")
        if pw != pw2:
            flash("The two passwords are not the same.", "error")
            return render_template("reset.html"), 400
        try:
            uid = auth.reset_password(token, pw)
        except auth.AuthError as e:
            flash(str(e), "error")
            return render_template("reset.html"), 400
        backup.request_backup("password reset")
        audit.record("password_reset_done", "", user=auth.get_user(uid), ip=client_ip())
        session.clear()
        flash("New password saved. Log in with your email and the new password.", "success")
        return redirect(url_for("login", email=auth.get_user(uid)["email"]))
    return render_template("reset.html")


@app.route("/privacy")
def privacy():
    return render_template("privacy.html")


@app.route("/healthz")
def healthz():
    """Public, contains no secrets or amounts: used to check the app is awake and collecting."""
    st = live_sync.status()
    return {"ok": True, "live_sales_check": {k: st[k] for k in ("enabled", "running", "last_check_uae", "last_ok_uae")}}


@app.route("/favicon.ico")
@app.route("/apple-touch-icon.png")
@app.route("/apple-touch-icon-precomposed.png")
def root_icon():
    """Phones and browsers ask for these fixed addresses before reading the page."""
    name = "favicon-32.png" if request.path == "/favicon.ico" else "apple-touch-icon.png"
    resp = app.send_static_file("icons/" + name)
    resp.cache_control.max_age = 86400
    return resp


# ---- dashboard -------------------------------------------------------------------
@app.route("/")
def dashboard():
    if not g.user:
        blocked = _setup_page()
        if blocked:
            return blocked
        return render_template("landing.html")
    return _dashboard()


@login_required
def _dashboard():
    today = today_local()
    f = {
        "account": request.args.get("account", ""),
        "shop": request.args.get("shop", ""),
        "from": request.args.get("from") or today.replace(day=1).isoformat(),        # this month by default
        "to": request.args.get("to") or _month_end(today).isoformat(),
        "p": request.args.get("p", ""),
    }
    rows = reports.daily_rows(f["account"] or None, f["shop"] or None, f["from"], f["to"])
    rows.sort(key=lambda r: (r["date"], r["account"], r["shop"]), reverse=True)
    totals = reports.totals_by_currency(rows)
    # comparison with another period (off by default)
    f["compare"] = request.args.get("compare", "")
    f["cfrom"], f["cto"] = request.args.get("cfrom", ""), request.args.get("cto", "")
    cmp = None
    crows = []
    cr = compare_range(f["compare"], f["from"], f["to"], f["cfrom"], f["cto"], today=today)
    if cr:
        crows = reports.daily_rows(f["account"] or None, f["shop"] or None, cr[0], cr[1])
        by_shop = {}
        for r in crows:
            by_shop[r["shop_id"]] = by_shop.get(r["shop_id"], 0) + r["cash_card"]
        cmp = {"from": cr[0], "to": cr[1], "totals": reports.totals_by_currency(crows), "by_shop": by_shop,
               "to_today": f["compare"] in ("prev", "year") and f["from"] <= today.isoformat() < f["to"]}
        f["cfrom"], f["cto"] = cr
        from decimal import Decimal as _D
        for one, other in ((totals, cmp["totals"]), (cmp["totals"], totals)):   # same currencies on both sides
            for cur, t in list(other.items()):
                one.setdefault(cur, {k: _D(0) for k in t})
    fx = None
    if db.get_setting("fx_method") == "fixed" and db.get_setting("fx_base"):
        base, rates = db.get_setting("fx_base"), db.fx_rates()
        conv = {"cash_card": 0, "ref_total": 0, "net_cash_card": 0}
        missing = []
        for cur, t in totals.items():
            rate = 1 if cur == base else rates.get(cur)
            if rate is None:
                missing.append(cur); continue
            for k in conv:
                conv[k] += float(t[k]) * float(rate)
        fx = {"base": base, "values": conv, "missing": missing}
    c = db.conn()
    accounts = db.my_accounts("ORDER BY display_name")
    shops = db.my_shops()
    last_run = c.execute("SELECT * FROM sync_runs WHERE user_id=? ORDER BY id DESC LIMIT 1", (g.ws,)).fetchone()
    review_count = len(reports.review_items())
    od = onedrive.status(g.ws)
    steps = {"square": bool(accounts), "names": bool(accounts) and any(s["display_name"] != s["square_name"] for s in shops),
             "onedrive": bool(od), "onedrive_possible": config.onedrive_configured()}
    # one card per shop: this period's and today's money, status and what to do next
    from decimal import Decimal
    cards = []
    for s in shops:
        if not s["in_reports"] and not f["shop"]:
            continue
        mine = [r for r in rows if r["shop_id"] == s["id"]]
        cur = (mine[0]["currency"] if mine else s["currency"]) or ""
        tot = lambda k, rs: sum((r[k] for r in rs), Decimal(0))
        todays = [r for r in mine if r["date"] == today.isoformat()]
        cards.append({"shop": s, "currency": cur, "cash": tot("cash", mine), "card": tot("card", mine),
                      "total": tot("cash_card", mine), "today": tot("cash_card", todays),
                      "next": next_step(s)})
    # shops whose stored history starts after the chosen (or compared) period begins -> their 0 means "not imported"
    earliest = min(f["from"], cmp["from"]) if cmp else f["from"]
    acc_start = {a["id"]: a["history_start"] for a in accounts}
    missing = [{"shop": s["display_name"], "since": acc_start.get(s["account_id"])} for s in shops
               if s["in_reports"] and acc_start.get(s["account_id"]) and acc_start[s["account_id"]] > earliest
               and (not f["shop"] or str(s["id"]) == f["shop"]) and (not f["account"] or str(s["account_id"]) == f["account"])]
    main_cur = max(totals, key=lambda k: totals[k]["cash_card"]) if totals else None
    chart = build_chart(rows, crows, f["from"], f["to"], cmp, main_cur, today) if main_cur else None
    return render_template("dashboard.html", rows=rows, totals=totals, fx=fx, f=f, accounts=accounts,
                           cmp=cmp, missing=missing, chart=chart, periods=period_choices(f, today),
                           compares=compare_choices(f),
                           shops=shops, last_run=last_run, running=sync.is_running(g.ws),
                           next_run=scheduler.next_run_text(), today=today.isoformat(),
                           review_count=review_count, steps=steps, od=od, cards=cards,
                           backup_state=backup.state, live=live_sync.status())


def _dash_url(f, **changes):
    """Dashboard address with the current filters plus some changes (empty values are left out)."""
    keys = ("from", "to", "shop", "account", "compare", "cfrom", "cto", "p")
    args = {k: f.get(k, "") for k in keys}
    args.update(changes)
    if args.get("compare") != "custom":
        args["cfrom"] = args["cto"] = ""
    return url_for("dashboard", **{k: v for k, v in args.items() if v})


def period_choices(f, today):
    """Quick period buttons. The one matching the chosen dates is marked; anything else is 'Custom'."""
    first = today.replace(day=1)
    last_month_end = first - timedelta(days=1)
    opts = [("this_month", "This month", first, _month_end(today)),
            ("last_month", "Last month", last_month_end.replace(day=1), last_month_end),
            ("last_7", "Last 7 days", today - timedelta(days=6), today),
            ("last_30", "Last 30 days", today - timedelta(days=29), today),
            ("this_year", "This year", today.replace(month=1, day=1), today)]
    out, matched = [], False
    for key, label, a, b in opts:
        on = f.get("p") != "custom" and f["from"] == a.isoformat() and f["to"] == b.isoformat() and not matched
        matched = matched or on
        out.append({"key": key, "label": label, "on": on, "url": _dash_url(f, **{"from": a.isoformat(), "to": b.isoformat(), "p": ""})})
    out.append({"key": "custom", "label": "Custom", "on": not matched, "url": _dash_url(f, p="custom")})
    return out


def compare_choices(f):
    opts = [("", "Off"), ("prev", "Previous period"), ("year", "Same period last year"), ("custom", "Custom")]
    return [{"key": k, "label": label, "on": f.get("compare", "") == k,
             "url": _dash_url(f, compare=k)} for k, label in opts]


def build_chart(rows, crows, d_from, d_to, cmp, cur, today):
    """Bars for cash + card per day (or week / month for long periods) and, when comparing, a line for the
    compared period lined up by position (day 1 with day 1). One currency: the one with the most sales."""
    from datetime import date as _date
    from decimal import Decimal
    a, b = _date.fromisoformat(d_from), _date.fromisoformat(d_to)
    span = (b - a).days + 1
    unit = "day" if span <= 62 else ("week" if span <= 190 else "month")

    def buckets(start, end):
        out, d = [], start
        while d <= end:
            if unit == "day":
                nxt = d + timedelta(days=1)
            elif unit == "week":
                nxt = d + timedelta(days=7)
            else:
                nxt = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
            out.append((d, min(nxt - timedelta(days=1), end)))
            d = nxt
        return out

    def sums(rs, bks):
        vals = [[Decimal(0), Decimal(0)] for _ in bks]
        for r in rs:
            if r["currency"] != cur:
                continue
            d = _date.fromisoformat(r["date"])
            for i, (s0, s1) in enumerate(bks):
                if s0 <= d <= s1:
                    vals[i][0] += r["cash"]; vals[i][1] += r["card"]
                    break
        return vals

    bks = buckets(a, b)
    vals = sums(rows, bks)
    cvals = None
    if cmp:
        cb = buckets(_date.fromisoformat(cmp["from"]), _date.fromisoformat(cmp["to"]))
        cvals = [x[0] + x[1] for x in sums(crows, cb)]
    fmt = (lambda d: d.strftime("%d %b")) if unit != "month" else (lambda d: d.strftime("%b %Y"))
    points = []
    for i, (s0, s1) in enumerate(bks):
        cash, card = vals[i]
        p = {"label": fmt(s0) if unit != "week" else f"{fmt(s0)}–{fmt(s1)}", "short": s0.strftime("%d") if unit == "day" else fmt(s0),
             "cash": float(cash), "card": float(card), "total": float(cash + card), "future": s0 > today,
             "cmp": float(cvals[i]) if cvals is not None and i < len(cvals) else None}
        points.append(p)
    top = max([p["total"] for p in points] + [p["cmp"] or 0 for p in points] + [1])
    # a "nice" axis maximum
    import math
    mag = 10 ** int(math.floor(math.log10(top)))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if top / (m * mag) <= 4)
    return {"cur": cur, "unit": unit, "points": points, "max": step * math.ceil(top / step), "step": step,
            "compare": cvals is not None}


def _shift_year(d, years):
    try:
        return d.replace(year=d.year + years)
    except ValueError:                          # 29 Feb -> 28 Feb
        return d.replace(year=d.year + years, day=28)


def compare_range(kind, d_from, d_to, c_from="", c_to="", today=None):
    """The period to compare with: 'prev' (the period just before, a whole month if a whole month is chosen),
    'year' (same dates a year earlier) or 'custom'. None = no comparison or bad dates.
    If the chosen period runs past today (e.g. this month), 'prev' and 'year' stop at the same day,
    so 1-8 Nov is compared with 1-8 Oct, not with the whole of October."""
    from datetime import date as _date
    try:
        a, b = _date.fromisoformat(d_from), _date.fromisoformat(d_to)
    except (TypeError, ValueError):
        return None
    if a > b:
        a, b = b, a
    if today and a <= today < b and kind in ("prev", "year"):
        full = compare_range(kind, a.isoformat(), b.isoformat())
        ca = _date.fromisoformat(full[0])
        cut = ca + timedelta(days=(today - a).days)
        return ca.isoformat(), min(cut, _date.fromisoformat(full[1])).isoformat()
    if kind == "prev":
        if a.day == 1 and b == _month_end(b) and a.replace(day=1) == b.replace(day=1):   # one whole month
            pe = a - timedelta(days=1)
            return pe.replace(day=1).isoformat(), pe.isoformat()
        span = (b - a).days + 1
        pe = a - timedelta(days=1)
        return (pe - timedelta(days=span - 1)).isoformat(), pe.isoformat()
    if kind == "year":
        ca, cb = _shift_year(a, -1), _shift_year(b, -1)
        if b == _month_end(b):
            cb = _month_end(cb)                 # Feb 28 -> Feb 29 in a leap year
        return ca.isoformat(), cb.isoformat()
    if kind == "custom":
        try:
            ca, cb = _date.fromisoformat(c_from), _date.fromisoformat(c_to)
        except (TypeError, ValueError):
            return None
        return (min(ca, cb).isoformat(), max(ca, cb).isoformat())
    return None


def _month_end(d):
    """Last day of d's month."""
    first_next = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return first_next - timedelta(days=1)


def next_step(shop):
    """Plain-language next step for a shop that has a problem (None = nothing to do)."""
    err = (shop["last_error"] or "").lower()
    if shop["status"] == "disconnected":
        return ("This Square account was disconnected. Its past sales are kept." if g.get("member") else
                "Disconnected. To collect again: Square accounts → Connect a Square account, and sign in to it.")
    if not err:
        return None
    if g.get("member"):
        return "Collection has a problem. Please tell the shop owner."
    if "reconnect" in err or "revoked" in err or "no longer accepts" in err or "unauthorized" in err:
        return "Square stopped accepting this connection. Go to Square accounts → Connect a Square account and sign in to this account again."
    if "temporary" in err or "retried" in err or "retrying" in err:
        return "A temporary problem at Square. Nothing to do — it tries again by itself every minute."
    return "Press Sync now. If it fails again, go to Square accounts and reconnect this account."


app.jinja_env.globals["next_step"] = next_step


@app.route("/sync-now", methods=["POST"])
@owner_required
def sync_now():
    if sync.is_running(g.user["id"]):
        flash("A sync is already running — this page refreshes when it finishes.", "info")
    else:
        sync.sync_in_background("manual (Sync now)", user_id=g.user["id"])
        flash("Sync started. This page refreshes automatically when it finishes.", "info")
    return redirect(url_for("dashboard", **request.args))


@app.route("/status.json")
@login_required
def status_json():
    run = db.conn().execute("SELECT id, status, message, finished_at FROM sync_runs WHERE user_id=? ORDER BY id DESC LIMIT 1",
                            (g.ws,)).fetchone()
    last = dict(run) if run else None
    if last and g.member:
        last.pop("message", None)              # may name shops this person was not given
    return jsonify(running=sync.is_running(g.ws), last=last)


@app.route("/download")
@login_required
def download():
    name = f"{config.WORKBOOK_NAME} {today_local().isoformat()}.xlsx"
    audit_event("excel_full_download", f"{len(db.my_shops())} shop(s)")
    return send_file(io.BytesIO(build_workbook()), as_attachment=True, download_name=name,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/export")
@login_required
def export_page():
    shops = db.my_shops()
    today = today_local()
    a = request.args
    if a.get("download"):
        chosen = a.getlist("shop")
        months = [m for m in a.getlist("month") if len(m) == 7]
        try:
            data, filename = export.build(chosen, a.get("period", "day"), a.get("from") or None, a.get("to") or None,
                                          months, after_refunds=a.get("refunds") == "after")
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("export_page"))
        audit_event("excel_export", f"{a.get('period', 'day')}, {len(chosen)} shop(s), "
                                    f"{','.join(months) if months else (a.get('from') or '') + '..' + (a.get('to') or '')}")
        return send_file(io.BytesIO(data), as_attachment=True, download_name=filename,
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    from datetime import date as _d
    month_list = [(m, _d.fromisoformat(m + "-01").strftime("%B %Y")) for m in export.available_months()]
    return render_template("export.html", shops=shops, months=month_list, periods=export.PERIODS,
                           default_from=today.replace(day=1).isoformat(), default_to=today.isoformat(),
                           ranges=live.RANGES, links=[] if g.member else live.all_links())


# ---- live Excel (refreshes from a private link) ------------------------------------
LIVE_FILENAME = f"{config.WORKBOOK_NAME} - Live.iqy"


@app.route("/live/new", methods=["POST"])
@owner_required
def live_new():
    f = request.form
    try:
        token = live.create(f.get("name", ""), f.getlist("shop"), f.get("period", "day"), f.get("range", "this_month"),
                            f.get("refunds") == "after")
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("export_page") + "#live")
    url = (config.PUBLIC_BASE_URL.rstrip("/") or request.host_url.rstrip("/")) + url_for("live_table", token=token)
    audit_event("live_link_created", f.get("name", "")[:80])
    resp = send_file(io.BytesIO(live.iqy(url).encode()), as_attachment=True, download_name=LIVE_FILENAME,
                     mimetype="text/x-ms-iqy")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/live/<int:link_id>/stop", methods=["POST"])
@owner_required
def live_stop(link_id):
    live.delete(link_id)
    audit_event("live_link_switched_off", str(link_id))
    flash("That live link is switched off. Excel files using it will no longer refresh.", "info")
    return redirect(url_for("export_page") + "#live")


@app.route("/l/<token>.html")
def live_table(token):
    """Public on purpose (Excel can't log in) but unguessable: 32-character random secret, only its fingerprint is stored."""
    if config.missing_settings() or not backup.ready():
        abort(503)
    row = live.find(token)
    if not row:
        abort(404)
    with db.as_user(row["user_id"]):                   # the link owner's shops, settings and time zone
        return _live_table(row)


def _live_table(row):
    updated = datetime.now(ZoneInfo(db.get_setting("sync_timezone") or "UTC")).strftime("%d %b %Y %H:%M:%S")
    ls = live_sync.status()
    if ls["last_ok_uae"]:
        square = f"sales checked with Square at {ls['last_ok_uae'][11:19]} UAE time"
    else:
        last = db.conn().execute("SELECT finished_at FROM sync_runs WHERE status IN ('ok','error') AND finished_at IS NOT NULL "
                                 "AND user_id IS ? ORDER BY id DESC LIMIT 1", (row["user_id"],)).fetchone()
        square = f"last collection from Square: {local_time(last['finished_at']) if last else 'never'}"
    info = f"{updated} UAE time ({square})"
    try:
        html = live.table_html(row, today_local(), updated=info)
    except ValueError:                                 # every shop on this link was removed
        abort(404)
    resp = app.response_class(html, mimetype="text/html")
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Cache-Control"] = "no-store"          # Excel must always get the newest numbers
    return resp


@app.route("/review")
@login_required
def review():
    return render_template("review.html", items=reports.review_items())


# ---- accounts & OAuth ------------------------------------------------------------
@app.route("/accounts")
@owner_required
def accounts():
    accs = db.my_accounts("ORDER BY created_at")
    shops = {}
    for s in db.my_shops():
        shops.setdefault(s["account_id"], []).append(s)
    progress = {a["id"]: sync.progress_of(a["id"]) for a in accs}
    return render_template("accounts.html", accounts=accs, shops=shops, ordered=db.my_shops(), backfill_choices=BACKFILL_CHOICES,
                           progress=progress,
                           shop_tz=sync.shop_tz, utc_names=sync.UTC_NAMES, timezones=TIMEZONES,
                           default_backfill=int(db.get_setting("default_backfill_days") or 90),
                           closing_choices=CLOSING_CHOICES, default_closing=db.get_setting("default_closing_time"),
                           redirect_url=config.PUBLIC_BASE_URL + url_for("oauth_callback"),
                           environment=config.SQUARE_ENVIRONMENT, running=sync.is_running(g.user["id"]))


def _leave_for(url, where):
    """Sends the browser to another site's sign-in page after a form.

    A plain redirect would keep the navigation inside the form submission, and the Content-Security-Policy
    form-action rule would then block the other site's own sign-in redirects (e.g. Square forwards from
    connect.squareup.com to its login pages). A tiny page that moves on by itself is an ordinary page change."""
    resp = app.make_response(render_template("leaving.html", url=url, where=where))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/connect", methods=["POST"])
@owner_required
def connect():
    try:
        days = int(request.form.get("backfill_days", "0"))
    except ValueError:
        days = 0
    days = days if days in BACKFILL_CHOICES else 0
    state = sq.new_state()
    c = db.conn()
    c.execute("DELETE FROM oauth_states WHERE created_at < ?",
              ((db.now_utc() - timedelta(minutes=15)).isoformat(),))
    c.execute("INSERT INTO oauth_states(state, created_at, backfill_days, user_id, kind) VALUES (?,?,?,?, 'square')",
              (state, db.now_utc().isoformat(), days, g.user["id"]))
    session["oauth_state"] = state
    return _leave_for(sq.authorize_url(state), "Square")


@app.route("/oauth/callback")
@owner_required
def oauth_callback():
    state = request.args.get("state", "")
    c = db.conn()
    row = c.execute("SELECT * FROM oauth_states WHERE state=? AND kind='square'", (state,)).fetchone()
    c.execute("DELETE FROM oauth_states WHERE state=?", (state,))
    valid = (row and row["user_id"] == g.user["id"] and hmac.compare_digest(state, session.pop("oauth_state", "") or "")
             and datetime.fromisoformat(row["created_at"]) > db.now_utc() - timedelta(minutes=15))
    if not valid:
        flash("The connection request expired or did not come from this app. Please click Connect again.", "error")
        return redirect(url_for("accounts"))
    if request.args.get("error"):
        flash("Square did not grant access (" + (request.args.get("error_description") or request.args.get("error")) +
              "). Nothing was connected.", "error")
        return redirect(url_for("accounts"))
    code = request.args.get("code")
    if not code:
        flash("Square did not return an authorization code. Please try again.", "error")
        return redirect(url_for("accounts"))
    try:
        account_id = sync.connect_account(code, row["backfill_days"], g.user["id"])
    except sync.AlreadyConnected as e:
        audit_event("square_connect_refused", "already connected by another user")
        flash(str(e), "error")
        return redirect(url_for("accounts"))
    except sq.SquareError as e:
        flash(f"Could not finish connecting: {e}", "error")
        return redirect(url_for("accounts"))
    acc = c.execute("SELECT display_name FROM accounts WHERE id=?", (account_id,)).fetchone()
    audit_event("square_connected", acc["display_name"])
    n = c.execute("SELECT COUNT(*) n FROM shops WHERE account_id=?", (account_id,)).fetchone()["n"]
    backup.request_backup("new account")
    busy = sync.is_running(g.user["id"])
    sync.sync_in_background("first sync after connecting", [account_id], user_id=g.user["id"])
    when = "right after the import that is already running" if busy else "now (this can take a minute or two)"
    flash(f"Connected “{acc['display_name']}” with {n} shop(s). Importing sales {when}"
          + (f" (past {row['backfill_days']} days)" if row["backfill_days"] else "") + ". Give each shop a clear name below.", "success")
    return redirect(url_for("accounts"))


@app.route("/accounts/<int:account_id>/rename", methods=["POST"])
@owner_required
def rename_account(account_id):
    name = request.form.get("display_name", "").strip()[:80]
    if name and db.my_account(account_id):
        db.conn().execute("UPDATE accounts SET display_name=? WHERE id=? AND user_id=?", (name, account_id, g.user["id"]))
        audit_event("square_account_renamed", name)
        flash("Account name saved.", "success")
    return redirect(url_for("accounts"))


@app.route("/shops/<int:shop_id>", methods=["POST"])
@owner_required
def update_shop(shop_id):
    c = db.conn()
    shop = db.my_shop(shop_id)
    if not shop:
        abort(404)
    name = request.form.get("display_name", "").strip()[:80] or shop["square_name"]
    closing = request.form.get("closing_time", "")
    closing = closing if closing in CLOSING_CHOICES else None
    tz_choice = request.form.get("tz_override", "").strip()
    if tz_choice and tz_choice not in TIMEZONES:
        flash(f"“{tz_choice}” is not a time zone. Choose one from the list, e.g. Asia/Dubai.", "error")
        return redirect(url_for("accounts"))
    dup = any(s["display_name"] == name and s["id"] != shop_id for s in db.my_shops())
    if dup:
        flash(f"Another shop is already called “{name}”. Please use a unique name so reports stay clear.", "error")
        return redirect(url_for("accounts"))
    in_reports = (1 if request.form.get("in_reports") == "1" else 0) if request.form.get("in_reports_sent") else shop["in_reports"]
    c.execute("UPDATE shops SET display_name=?, closing_time=?, tz_override=?, in_reports=? WHERE id=?",
              (name, closing, tz_choice or None, in_reports, shop_id))
    if closing != shop["closing_time"] or (tz_choice or None) != shop["tz_override"]:
        sync.recompute_business_dates(shop_id)
    audit_event("shop_updated", name)
    flash(f"Saved “{name}”.", "success")
    return redirect(url_for("accounts"))


@app.route("/shops/<int:shop_id>/move", methods=["POST"])
@owner_required
def move_shop(shop_id):
    """Moves a shop one place up or down in the order used by the dashboard and every Excel sheet."""
    order = [s["id"] for s in db.my_shops()]
    if shop_id not in order:
        abort(404)
    i = order.index(shop_id)
    j = i - 1 if request.form.get("direction") == "up" else i + 1
    if 0 <= j < len(order):
        order[i], order[j] = order[j], order[i]
        c = db.conn()
        for pos, sid in enumerate(order, start=1):        # write the whole order so it's never ambiguous
            c.execute("UPDATE shops SET sort_order=? WHERE id=?", (pos, sid))
        audit_event("shop_order_changed", db.my_shop(shop_id)["display_name"])
    return redirect(url_for("accounts") + "#order")


@app.route("/accounts/<int:account_id>/import-older", methods=["POST"])
@owner_required
def import_older(account_id):
    """Fetches sales further back from Square for one account (once). Sales are saved by their Square ID,
    so the recent days that are fetched again are not doubled."""
    acc = db.my_account(account_id)
    if not acc:
        abort(404)
    try:
        days = int(request.form.get("days", "0"))
    except ValueError:
        days = 0
    if days not in BACKFILL_CHOICES or days <= 0:
        flash("Choose how far back to import.", "error")
        return redirect(url_for("accounts") + f"#acc{account_id}")
    start = (db.now_utc().date() - timedelta(days=days)).isoformat()
    if acc["history_start"] and start >= acc["history_start"] and acc["backfill_done"]:
        flash(f"Sales for “{acc['display_name']}” are already stored from {app.jinja_env.filters['nice_date'](acc['history_start'])}. "
              "Choose a longer period to go further back.", "info")
        return redirect(url_for("accounts") + f"#acc{account_id}")
    _start_import(acc, days)
    sync.sync_in_background(f"import older sales ({days} days)", [account_id], user_id=g.user["id"])
    flash(f"Importing sales for “{acc['display_name']}” from {app.jinja_env.filters['nice_date'](start)}. "
          "You can follow it below; you can also leave this page.", "info")
    return redirect(url_for("accounts") + "#imports")


def _start_import(acc, days):
    """Marks an account to fetch older sales on its next sync. Its stored-from date only moves once done."""
    start = (db.now_utc().date() - timedelta(days=days)).isoformat()
    db.conn().execute("UPDATE accounts SET backfill_days=?, backfill_done=0 WHERE id=? AND user_id=?",
                      (days, acc["id"], g.user["id"]))
    sync.set_progress(acc["id"], state="queued", done=0, total=0, since=start, message="")
    audit_event("import_older_sales", f"{acc['display_name']}: from {start}")


@app.route("/accounts/import-older-all", methods=["POST"])
@owner_required
def import_older_all():
    try:
        days = int(request.form.get("days", "0"))
    except ValueError:
        days = 0
    if days not in BACKFILL_CHOICES or days <= 0:
        flash("Choose how far back to import.", "error")
        return redirect(url_for("accounts"))
    start = (db.now_utc().date() - timedelta(days=days)).isoformat()
    todo = [a for a in db.my_accounts("AND status!='disconnected' ORDER BY display_name")
            if not a["history_start"] or start < a["history_start"] or not a["backfill_done"]]
    if not todo:
        flash(f"All your accounts already have sales stored from {app.jinja_env.filters['nice_date'](start)} or earlier.", "info")
        return redirect(url_for("accounts"))
    for acc in todo:
        _start_import(acc, days)
    sync.sync_in_background(f"import older sales, all accounts ({days} days)", [a["id"] for a in todo], user_id=g.user["id"])
    flash(f"Importing sales from {app.jinja_env.filters['nice_date'](start)} for {len(todo)} account(s). "
          "Follow the progress below; you can also leave this page.", "info")
    return redirect(url_for("accounts") + "#imports")


@app.route("/accounts/import-progress.json")
@owner_required
def import_progress():
    out = {}
    for a in db.my_accounts():
        p = sync.progress_of(a["id"])
        if not p:
            continue
        total = p.get("total") or 0
        pct = 100 if p["state"] == "done" else (int(p.get("done", 0) * 100 / total) if total else 0)
        out[str(a["id"])] = {"state": p["state"], "pct": min(pct, 99) if p["state"] == "importing" else pct,
                             "since": app.jinja_env.filters["nice_date"](p.get("since")) if p.get("since") else "",
                             "stored_from": app.jinja_env.filters["nice_date"](a["history_start"]) if a["history_start"] else "",
                             "message": p.get("message", "") if p["state"] == "error" else ""}
    resp = jsonify(accounts=out, running=sync.is_running(g.user["id"]))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/accounts/<int:account_id>/collect", methods=["POST"])
@owner_required
def toggle_collect(account_id):
    on = 1 if request.form.get("on") == "1" else 0
    if not db.my_account(account_id):
        abort(404)
    db.conn().execute("UPDATE accounts SET sync_enabled=? WHERE id=? AND user_id=?", (on, account_id, g.user["id"]))
    name = db.my_account(account_id)
    if name:
        flash(f"“{name[0]}” is {'included in' if on else 'paused from'} the daily collection. "
              + ("" if on else "Its past sales stay in your reports."), "success")
    return redirect(url_for("accounts"))


@app.route("/accounts/<int:account_id>/disconnect", methods=["POST"])
@owner_required
def disconnect(account_id):
    if not db.my_account(account_id):
        abort(404)
    msg = sync.disconnect_account(account_id)
    audit_event("square_disconnected", db.my_account(account_id)["display_name"])
    flash(msg + " Its past sales stay in your reports.", "success" if "revoked" in msg.lower() or "deleted" in msg.lower() else "error")
    return redirect(url_for("accounts"))


@app.route("/accounts/<int:account_id>/delete", methods=["POST"])
@owner_required
def delete_account(account_id):
    acc = db.my_account(account_id)
    if not acc:
        abort(404)
    if request.form.get("confirm", "").strip().upper() != "DELETE":
        flash("To delete, type DELETE in the box (this can't be undone).", "error")
        return redirect(url_for("accounts"))
    problems = sync.delete_account(account_id)
    if problems and (problems[0].startswith("Could not reach Square") or problems[0].startswith("A sync is running")):
        flash(problems[0], "error")
    else:
        for p in problems:
            flash(p, "error")
        audit_event("square_account_deleted", acc["display_name"])
        flash(f"“{acc['display_name']}” and all its shops and sales were deleted from this website.", "success")
    return redirect(url_for("accounts"))


# ---- settings --------------------------------------------------------------------
@app.route("/settings", methods=["GET", "POST"])
@owner_required
def settings():
    if request.method == "POST":
        errors = []
        sched = {}
        for d in range(7):
            on = request.form.get(f"day{d}_on") == "1"
            t = request.form.get(f"day{d}_time", "").strip()
            if not on:
                sched[str(d)] = ""
                continue
            try:
                h, m = sync.parse_hhmm(t)
                assert 0 <= h < 24 and 0 <= m < 60
                sched[str(d)] = f"{h:02d}:{m:02d}"
            except Exception:
                errors.append(f"{scheduler.DAYS[d]}: the collection time must look like 06:00.")
        card_names = ", ".join(n.strip() for n in request.form.get("card_other_names", "").replace("\n", ",").split(",") if n.strip())
        cash_names = ", ".join(n.strip() for n in request.form.get("cash_other_names", "").replace("\n", ",").split(",") if n.strip())
        both = {n.lower() for n in card_names.split(", ") if n} & {n.lower() for n in cash_names.split(", ") if n}
        if both:
            errors.append("These names are in both the card and the cash list: " + ", ".join(sorted(both)))
        tz = request.form.get("sync_timezone", "")
        if tz not in TIMEZONES:
            errors.append("Choose a time zone from the list (for example Asia/Dubai).")
        closing = request.form.get("default_closing_time", "")
        if closing not in CLOSING_CHOICES:
            errors.append("Business-day cut-off must be between 00:00 and 11:30.")
        try:
            resync = int(request.form.get("resync_days", "3"))
            assert 1 <= resync <= 30
        except Exception:
            errors.append("Days to re-check must be between 1 and 30.")
        try:
            backfill = int(request.form.get("default_backfill_days", "90"))
            assert backfill in BACKFILL_CHOICES
        except Exception:
            errors.append("Choose a default import period from the list.")
        fx_method = request.form.get("fx_method", "none")
        fx_base = request.form.get("fx_base", "").strip().upper()
        rates = {}
        for line in request.form.get("fx_rates", "").replace(",", "\n").splitlines():
            if not line.strip():
                continue
            try:
                k, v = line.split("=")
                rates[k.strip().upper()] = float(v)
                assert len(k.strip()) == 3 and float(v) > 0
            except Exception:
                errors.append(f"Could not read exchange rate line “{line.strip()}”. Use the format USD=3.6725")
        if fx_method == "fixed" and len(fx_base) != 3:
            errors.append("Enter a 3-letter reporting currency (for example AED) to use fixed exchange rates.")
        if errors:
            for e in errors:
                flash(e, "error")
            return redirect(url_for("settings"))
        old_closing = db.get_setting("default_closing_time")
        old_tz = db.get_setting("sync_timezone")
        old_names = (db.get_setting("card_other_names"), db.get_setting("cash_other_names"))
        for k, v in (("schedule", json.dumps(sched)), ("card_other_names", card_names), ("cash_other_names", cash_names),
                     ("sync_timezone", tz), ("default_closing_time", closing),
                     ("resync_days", resync), ("default_backfill_days", backfill),
                     ("fx_method", "fixed" if fx_method == "fixed" else "none"), ("fx_base", fx_base),
                     ("fx_rates", json.dumps(rates))):
            db.set_setting(k, v)
        if old_closing != closing or old_tz != tz:
            sync.recompute_business_dates()
        if old_names != (card_names, cash_names):
            sync.reclassify_other_payments()
        audit_event("settings_saved")
        flash("Settings saved. Next automatic collection: " + scheduler.next_run_text(), "success")
        return redirect(url_for("settings"))
    s = db.all_settings()
    rates_text = "\n".join(f"{k}={v}" for k, v in db.fx_rates().items())
    return render_template("settings.html", s=s, timezones=TIMEZONES, closing_choices=CLOSING_CHOICES,
                           schedule=scheduler.schedule(), days=scheduler.DAYS,
                           other_names=sync.other_payment_names(),
                           backfill_choices=BACKFILL_CHOICES, rates_text=rates_text,
                           next_run=scheduler.next_run_text(),
                           backup_state=backup.state, backup_repo=backup.REPO)


# ---- my account (email, password, OneDrive, delete) ---------------------------------------
@app.route("/account")
@login_required
def account():
    u = auth.get_user(g.user["id"])
    owner_email = auth.get_user(g.ws)["email"] if g.member else None
    return render_template("account.html", od=None if g.member else onedrive.status(g.user["id"]),
                           other_devices=auth.other_session_count(g.user["id"], session.get("sid")),
                           od_ready=config.onedrive_configured() and not g.member,
                           mfa_on=auth.mfa_enabled(u), recovery_left=auth.recovery_left(u), owner_email=owner_email,
                           od_redirect=onedrive.redirect_uri(),
                           od_example=onedrive.file_name(today_local().replace(day=1)))


@app.route("/account/password", methods=["POST"])
@login_required
def change_password():
    pw, pw2 = request.form.get("new_password", ""), request.form.get("new_password2", "")
    if pw != pw2:
        flash("The two new passwords are not the same.", "error")
        return redirect(url_for("account"))
    others = request.form.get("logout_others") == "1"
    try:
        auth.change_password(g.user["id"], request.form.get("current_password", ""), pw, sign_out_others=others)
    except auth.AuthError as e:
        flash(str(e), "error")
        return redirect(url_for("account") + "#password")
    if others:
        _start_session(auth.get_user(g.user["id"]))     # this device stays logged in; every other one is logged out
    audit_event("password_changed", "other devices logged out" if others else "other devices kept")
    flash("Password changed." + (" Other devices were logged out." if others else " Other devices stay logged in."),
          "success")
    return redirect(url_for("account") + "#password")


@app.route("/account/email", methods=["POST"])
@login_required
def change_email():
    new = request.form.get("new_email", "")
    try:
        if not auth.email_allowed(new, client_ip(), "email_change"):
            raise auth.AuthError("Too many emails were sent. Please try again in an hour.")
        keep = session.get("sid") if request.form.get("logout_others") == "1" else None
        new = auth.request_email_change(g.user["id"], request.form.get("password", ""), new, config.PUBLIC_BASE_URL,
                                        sign_out_others_keep=keep)
    except auth.AuthError as e:
        flash(str(e), "error")
        return redirect(url_for("account") + "#email")
    except mailer.MailError as e:
        flash(str(e), "error")
        return redirect(url_for("account") + "#email")
    audit_event("email_change_requested", new)
    flash(f"We sent a link to {new}. Open it to finish — your email stays {g.user['email']} until then.", "success")
    return redirect(url_for("account") + "#email")


@app.route("/email/confirm/<token>")
def confirm_email(token):
    """Works from any browser (the link itself proves the new address); it never logs anyone in."""
    try:
        uid, old, new, ended = auth.confirm_email_change(token, current_sid=session.get("sid"))
    except auth.AuthError as e:
        flash(str(e), "error")
        return redirect(url_for("account") if g.user else url_for("login"))
    backup.request_backup("email changed")
    audit.record("email_changed", f"{old} → {new}" + (f"; {ended} other device(s) logged out" if ended else ""),
                 user=auth.get_user(uid), ip=client_ip())
    flash(f"Your login email is now {new}. Use it next time you log in."
          + (f" {ended} other device(s) were logged out." if ended else ""), "success")
    return redirect(url_for("account") if g.user else url_for("login", email=new))


@app.route("/account/logout-others", methods=["POST"])
@login_required
def logout_others():
    n = auth.other_session_count(g.user["id"], session.get("sid"))
    auth.end_other_sessions(g.user["id"], session.get("sid"))
    audit_event("logged_out_other_devices", f"{n} device(s)")
    flash(f"Logged out of {n} other device(s). This one stays logged in." if n else "No other devices were logged in.",
          "success")
    return redirect(url_for("account") + "#devices")


@app.route("/account/delete", methods=["POST"])
@login_required
def delete_me():
    if request.form.get("confirm", "").strip().upper() != "DELETE" or not auth.check_password(
            g.user["id"], request.form.get("password", "")):
        flash("To delete your account, type DELETE and enter your password.", "error")
        return redirect(url_for("account"))
    if sync.is_running(g.user["id"]):
        flash("A sync is running for your account — wait a minute and try again.", "error")
        return redirect(url_for("account"))
    try:
        problems = auth.delete_user(g.user["id"])
    except auth.AuthError as e:
        flash(str(e), "error")
        return redirect(url_for("account"))
    audit_event("user_deleted")
    session.clear()
    for p in problems:
        flash(p, "error")
    flash("Your account and all your data were deleted. Thank you for using the website.", "success")
    return redirect(url_for("login"))


@app.route("/onedrive/connect", methods=["POST"])
@owner_required
def onedrive_connect():
    if not config.onedrive_configured():
        abort(404)
    state = onedrive.new_state()
    c = db.conn()
    c.execute("DELETE FROM oauth_states WHERE created_at < ?", ((db.now_utc() - timedelta(minutes=15)).isoformat(),))
    c.execute("INSERT INTO oauth_states(state, created_at, backfill_days, user_id, kind) VALUES (?,?,0,?, 'onedrive')",
              (state, db.now_utc().isoformat(), g.user["id"]))
    session["od_state"] = state
    return _leave_for(onedrive.authorize_url(state), "Microsoft")


@app.route("/onedrive/callback")
@owner_required
def onedrive_callback():
    state = request.args.get("state", "")
    c = db.conn()
    row = c.execute("SELECT * FROM oauth_states WHERE state=? AND kind='onedrive'", (state,)).fetchone()
    c.execute("DELETE FROM oauth_states WHERE state=?", (state,))
    valid = (row and row["user_id"] == g.user["id"] and hmac.compare_digest(state, session.pop("od_state", "") or "")
             and datetime.fromisoformat(row["created_at"]) > db.now_utc() - timedelta(minutes=15))
    if not valid:
        flash("The OneDrive connection request expired. Please click Connect OneDrive again.", "error")
        return redirect(url_for("account"))
    if request.args.get("error") or not request.args.get("code"):
        flash("Microsoft did not give access, so OneDrive was not connected.", "error")
        return redirect(url_for("account"))
    try:
        onedrive.connect(g.user["id"], request.args["code"])
    except onedrive.OneDriveError as e:
        flash(str(e), "error")
        return redirect(url_for("account"))
    audit_event("onedrive_connected")
    result = onedrive.upload_for_user(g.user["id"], force=True)
    if result.startswith("error"):
        flash("OneDrive is connected, but the first upload failed: " + result[7:] + " It retries every minute.", "error")
    else:
        flash("OneDrive is connected. Your monthly Excel file is in OneDrive → Apps, and it updates by itself.", "success")
    return redirect(url_for("account"))


@app.route("/onedrive/update", methods=["POST"])
@owner_required
def onedrive_update():
    result = onedrive.upload_for_user(g.user["id"], force=True)
    if result.startswith("error"):
        flash(result[7:], "error")
    elif result == "unchanged":
        flash("Your OneDrive Excel file already has the newest numbers.", "success")
    else:
        flash("Your OneDrive Excel file was updated.", "success")
    return redirect(url_for("account"))


@app.route("/onedrive/disconnect", methods=["POST"])
@owner_required
def onedrive_disconnect():
    onedrive.disconnect(g.user["id"])
    audit_event("onedrive_disconnected")
    flash("OneDrive disconnected. The files already in your OneDrive stay there but no longer update. "
          "To remove this website's access completely, also go to account.live.com/consent/Manage.", "success")
    return redirect(url_for("account"))


# ---- 2-step verification (authenticator app) ----------------------------------------------
@app.route("/account/2step/start", methods=["POST"])
@login_required
def mfa_start():
    if not auth.check_password(g.user["id"], request.form.get("password", "")):
        flash("Your password is not correct.", "error")
        return redirect(url_for("account") + "#twostep")
    try:
        secret = auth.mfa_start(g.user["id"])
    except auth.AuthError as e:
        flash(str(e), "error")
        return redirect(url_for("account") + "#twostep")
    return render_template("mfa_setup.html", secret=mfa.pretty(secret),
                           uri=mfa.setup_uri(secret, g.user["email"]))


@app.route("/account/2step/confirm", methods=["POST"])
@login_required
def mfa_confirm():
    secret = auth.mfa_pending_secret(g.user["id"])
    if not secret:
        return redirect(url_for("account") + "#twostep")
    try:
        codes = auth.mfa_confirm(g.user["id"], request.form.get("code", ""))
    except auth.AuthError as e:
        flash(str(e), "error")
        return render_template("mfa_setup.html", secret=mfa.pretty(secret), uri=mfa.setup_uri(secret, g.user["email"])), 400
    auth.end_other_sessions(g.user["id"], session.get("sid"))
    audit_event("2step_on")
    return render_template("mfa_codes.html", codes=codes)


@app.route("/account/2step/disable", methods=["POST"])
@login_required
def mfa_disable():
    u = auth.get_user(g.user["id"])
    ok_pw = auth.check_password(u["id"], request.form.get("password", ""))
    try:
        ok_code = ok_pw and bool(auth.mfa_check_login(u["id"], request.form.get("code", "")))
    except auth.AuthError:
        ok_code = False
    if not (ok_pw and ok_code):
        flash("To switch off 2-step verification, enter your password and a current code (or a recovery code).", "error")
        return redirect(url_for("account") + "#twostep")
    auth.mfa_disable(u["id"])
    audit_event("2step_off")
    flash("2-step verification is off.", "success")
    return redirect(url_for("account") + "#twostep")


@app.route("/account/2step/new-codes", methods=["POST"])
@login_required
def mfa_new_codes():
    u = auth.get_user(g.user["id"])
    if not auth.mfa_enabled(u) or not auth.check_password(u["id"], request.form.get("password", "")):
        flash("Enter your password to make new recovery codes.", "error")
        return redirect(url_for("account") + "#twostep")
    codes, stored = mfa.new_recovery_codes()
    db.conn().execute("UPDATE users SET mfa_recovery=? WHERE id=?", (stored, u["id"]))
    audit_event("2step_new_recovery_codes")
    return render_template("mfa_codes.html", codes=codes)


# ---- team: people who may see some of your shops ------------------------------------------
def _expense_team():
    """Expense module pieces for the Team page, or None while expenses are switched off."""
    if not config.EXPENSES_ENABLED:
        return None
    from . import expenses as ex
    ex.ensure_defaults(g.user["id"])
    return ex


@app.route("/team")
@owner_required
def team():
    ex = _expense_team()
    people = [{"u": m, "shops": set(auth.member_shop_ids(m["id"])),
               "expense": ex.describe_access(m) if ex else "",
               "movable": len(ex.movable_to(g.user, m["id"])) if ex and m["expense_role"] == "accountant" else 0}
              for m in auth.members_of(g.user["id"])]
    invite_role = request.args.get("add", "")
    return render_template("team.html", people=people, shops=db.my_shops(), ex_on=bool(ex),
                           branches=ex.branches(g.user["id"]) if ex else [],
                           roles=ex.ROLES if ex else {}, role_help=ex.ROLE_HELP if ex else {},
                           extra_help=ex.EXTRA_HELP if ex else {}, invite_role=invite_role if ex and invite_role in ex.ROLES else "")


@app.route("/team/invite", methods=["POST"])
@owner_required
def team_invite():
    email = request.form.get("email", "")
    f = request.form
    ex = _expense_team()
    role = f.get("role", "") if ex and f.get("role", "") in ex.ROLES else ""
    shops = f.getlist("shop")
    summary = ""
    try:
        if not role:
            auth.invite_member(g.user, email, shops, config.PUBLIC_BASE_URL, ip=client_ip())
        else:
            # Same invitation as always, plus an expense role. Shops are optional for an expense role.
            ex.check_access_choice(g.user["id"], role, f.getlist("branch"))
            with ex.tx():
                uid = auth.invite_member(g.user, email, shops, config.PUBLIC_BASE_URL, ip=client_ip(),
                                         sales_access=bool(auth.valid_shop_ids(g.user, shops)),
                                         role_note=ex.role_note(role))
                m = auth.get_member(g.user["id"], uid)
                gained = ex.set_access(g.user, uid, role, f.getlist("branch"), sales_access=bool(m["sales_access"]),
                                       payroll=bool(f.get("payroll")), partner=bool(f.get("partner")))
                summary = ex.describe_access(auth.get_member(g.user["id"], uid))
            if gained:
                _alerts.notify_owner(g.user["id"], "privilege", "New privileges given",
                                     f"{auth.normalize_email(email)} was given: {', '.join(gained)}.")
    except auth.AuthError as e:
        flash(str(e), "error")
        return redirect(url_for("team", add=role) if role else url_for("team"))
    except mailer.MailError as e:
        if role:          # the invitation and the expense role are saved together, so nothing was kept
            flash(str(e) + " Nobody was added; please try again.", "error")
            return redirect(url_for("team", add=role))
        flash(str(e) + " The person was added; use “Send the invitation again”.", "error")
        return redirect(url_for("team"))
    except Exception as e:
        if ex and isinstance(e, ex.ExpenseError):
            flash(str(e), "error")
            return redirect(url_for("team", add=role))
        raise
    audit_event("member_invited", auth.normalize_email(email) + (f" ({summary})" if summary else ""))
    flash(f"Invitation sent to {auth.normalize_email(email)}. They choose their own password from the email."
          + (f" Once they accept: {summary}." if summary else ""), "success")
    return redirect(url_for("team"))


@app.route("/team/<int:member_id>/shops", methods=["POST"])
@owner_required
def team_shops(member_id):
    try:
        auth.set_member_shops(g.user["id"], member_id, request.form.getlist("shop"))
    except auth.AuthError as e:
        flash(str(e), "error")
        return redirect(url_for("team"))
    m = auth.get_member(g.user["id"], member_id)
    audit_event("member_shops_changed", m["email"])
    flash(f"Saved which shops {m['email']} can see.", "success")
    return redirect(url_for("team"))


@app.route("/team/<int:member_id>/access", methods=["GET", "POST"])
@owner_required
def team_access(member_id):
    """Edit one person's expense role and expense branches. Their sales shops are left exactly as they are."""
    ex = _expense_team()
    if not ex:
        abort(404)
    m = auth.get_member(g.user["id"], member_id)
    if not m:
        abort(404)
    if request.method == "POST":
        f = request.form
        try:
            gained = ex.set_access(g.user, member_id, f.get("role"), f.getlist("branch"),
                                   sales_access=bool(m["sales_access"]),       # sales permissions unchanged
                                   payroll=bool(f.get("payroll")), partner=bool(f.get("partner")))
        except ex.ExpenseError as e:
            flash(str(e), "error")
            return redirect(url_for("team_access", member_id=member_id))
        m = auth.get_member(g.user["id"], member_id)
        summary = ex.describe_access(m)
        audit_event("member_expense_access_changed", f"{m['email']} ({summary})")
        if gained:
            _alerts.notify_owner(g.user["id"], "privilege", "New privileges given",
                                 f"{m['email']} was given: {', '.join(gained)}.")
        flash(f"Saved. {m['email']}: {summary}. Their sales shops did not change.", "success")
        if ex.movable_to(g.user, member_id):
            return redirect(url_for("team_access", member_id=member_id) + "#move")
        return redirect(url_for("team"))
    with db.as_user(g.user["id"]):
        shop_names = {s["id"]: s["display_name"] for s in db.my_shops()}
    return render_template("team_access.html", m=m, roles=ex.ROLES, role_help=ex.ROLE_HELP, extra_help=ex.EXTRA_HELP,
                           branches=ex.branches(g.user["id"]),
                           chosen=ex.my_branch_ids(m) if m["expense_role"] else set(),
                           summary=ex.describe_access(m),
                           sales_shops=[shop_names[i] for i in auth.member_shop_ids(m["id"]) if i in shop_names],
                           movable=len(ex.movable_to(g.user, member_id)))


@app.route("/team/<int:member_id>/move-pending", methods=["POST"])
@owner_required
def team_move_pending(member_id):
    ex = _expense_team()
    if not ex:
        abort(404)
    m = auth.get_member(g.user["id"], member_id)
    if not m:
        abort(404)
    try:
        n = ex.move_pending_to(g.user, member_id)
    except ex.ExpenseError as e:
        flash(str(e), "error")
        return redirect(url_for("team_access", member_id=member_id))
    audit_event("expenses_reassigned", f"{n} pending to {m['email']}")
    flash(f"Assigned {n} pending expense{'s' if n != 1 else ''} to {m['email']}. New submissions they can review "
          "go to them automatically." if n else "There were no eligible pending expenses to move.", "success")
    return redirect(url_for("team"))


@app.route("/team/<int:member_id>/resend", methods=["POST"])
@owner_required
def team_resend(member_id):
    m = auth.get_member(g.user["id"], member_id)
    if not m:
        abort(404)
    if m["verified_at"]:
        flash(f"{m['email']} has already accepted.", "info")
    elif auth.email_allowed(m["email"], client_ip(), "verify"):
        try:
            auth.send_verification(m["id"], config.PUBLIC_BASE_URL)
            flash(f"Invitation sent again to {m['email']}.", "success")
        except mailer.MailError as e:
            flash(str(e), "error")
    else:
        flash("Too many emails were sent to that address in the last hour. Try again later.", "error")
    return redirect(url_for("team"))


@app.route("/team/<int:member_id>/remove", methods=["POST"])
@owner_required
def team_remove(member_id):
    try:
        m = auth.remove_member(g.user["id"], member_id)
    except auth.AuthError as e:
        flash(str(e), "error")
        return redirect(url_for("team"))
    audit_event("member_removed", m["email"])
    flash(f"{m['email']} can no longer log in or see your shops. Nobody else was affected.", "success")
    return redirect(url_for("team"))


# ---- activity log & website status ------------------------------------------------------------
@app.route("/activity")
@owner_required
def activity():
    """Searchable, paged: every entry stays reachable, not only the latest 200."""
    text = (request.args.get("text") or "")[:200]
    source = request.args.get("source", "")
    source = source if source in ("site", "expenses") else ""
    p = request.args.get("page", "1")
    page = max(1, int(p)) if p.isdigit() else 1
    size = 100
    n = audit.count(g.user["id"], text, source)
    return render_template("activity.html", items=audit.search(g.user["id"], text, source, size, (page - 1) * size),
                           text=text, source=source, page=page, pages=max(1, -(-n // size)), total=n)


@app.route("/status")
@owner_required
def site_status():
    """Backups and collection health. Backup details only for the website owner."""
    runs = db.conn().execute("SELECT * FROM sync_runs WHERE user_id=? ORDER BY id DESC LIMIT 10", (g.ws,)).fetchall()
    return render_template("status.html", runs=runs, shops=db.my_shops(), backup_state=backup.state,
                           show_backup=is_owner(), live=live_sync.status(), backup_repo=backup.REPO)


# ---- expense management (app/expense_web.py) --------------------------------------------------
from . import alerts as _alerts, expense_web  # noqa: E402

backup.failure_hooks.append(_alerts.backup_failed)
app.register_blueprint(expense_web.bp)
app.config["MAX_CONTENT_LENGTH"] = config.RECEIPT_MAX_BYTES + 512 * 1024     # receipt uploads; nothing else uploads files
app.jinja_env.globals["expenses_enabled"] = lambda: config.EXPENSES_ENABLED
