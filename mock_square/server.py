"""Simulated Square API for automated testing (NOT used in production).

Implements the same endpoints/fields the app uses, with realistic sample data for
3 merchants / 4 locations / 3 currencies, plus switches to inject failures:
  POST /__test/fail          {"path": "/v2/payments", "status": 503, "count": 2, "retry_after": 1}
  POST /__test/expire_tokens {"merchant_id": "..."}   -> access tokens stop working (401)
  POST /__test/add_payment   {...payment fields...}
  POST /__test/update_payment {"id": "...", "status": "COMPLETED"}
Run:  MOCK_REDIRECT_URL=http://localhost:8080/oauth/callback python -m mock_square.server
"""
import os
import random
import secrets
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import Flask, jsonify, redirect, request

APP_ID = os.environ.get("MOCK_APP_ID", "sandbox-sq0idb-TESTAPP")
APP_SECRET = os.environ.get("MOCK_APP_SECRET", "sandbox-sq0csb-TESTSECRET-abcdefghijkl")
REDIRECT_URL = os.environ.get("MOCK_REDIRECT_URL", "http://localhost:8080/oauth/callback")

app = Flask(__name__)
LOCK = threading.Lock()


def ts(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


MERCHANTS = {
    "MLHARBOR01": {"business_name": "Harbor Coffee Co", "country": "US", "currency": "USD", "locations": [
        {"id": "LNYC0001", "name": "Harbor Coffee - Downtown NYC", "timezone": "America/New_York", "currency": "USD", "status": "ACTIVE"},
        {"id": "LSMO0002", "name": "Harbor Coffee - Santa Monica", "timezone": "America/Los_Angeles", "currency": "USD", "status": "ACTIVE"}]},
    "MLTHAMES02": {"business_name": "Thames Bakery Ltd", "country": "GB", "currency": "GBP", "locations": [
        {"id": "LCAM0003", "name": "Thames Bakery - Camden", "timezone": "Europe/London", "currency": "GBP", "status": "ACTIVE"}]},
    "MLSAKURA03": {"business_name": "Sakura Tea House", "country": "JP", "currency": "JPY", "locations": [
        {"id": "LTKY0004", "name": "Sakura Tea - Shibuya", "timezone": "Asia/Tokyo", "currency": "JPY", "status": "ACTIVE"}]},
    # UAE: Square POS only records sales; Visa is taken on a bank terminal and recorded as "Other".
    "MLDUBAI004": {"business_name": "Al Noor Cafe", "country": "AE", "currency": "AED", "uae": True, "locations": [
        {"id": "LDXB0005", "name": "Al Noor - Dubai Marina", "timezone": "Asia/Dubai", "currency": "AED", "status": "ACTIVE"},
        {"id": "LDXB0006", "name": "Al Noor - Mall Kiosk", "timezone": "Asia/Dubai", "currency": "AED", "status": "ACTIVE"}]},
}
UAE_POOL = ["CASH"] * 45 + ["EXT:Visa"] * 38 + ["EXT:Mastercard"] * 10 + ["EXT:Talabat"] * 5 + ["NONE"] * 2

STATE = {"payments": {}, "refunds": {}, "codes": {}, "tokens": {}, "refresh": {}, "fail": [], "revoked": set(),
         "calls": []}


def loc_info(loc_id):
    for mid, m in MERCHANTS.items():
        for l in m["locations"]:
            if l["id"] == loc_id:
                return mid, l
    raise KeyError(loc_id)


def generate(days=120, seed=7, now=None):
    rnd = random.Random(seed)
    now = now or datetime.now(timezone.utc)
    pays, refs = {}, {}
    n = 0
    kinds = [("CARD", 52), ("CASH", 30), ("WALLET", 4), ("GIFT", 3), ("EXT_CARD", 3), ("EXT_OTHER", 3), ("NONE", 1),
             ("BANK", 1), ("BNPL", 1), ("SQACCT", 1), ("UNKNOWN_NEW", 1)]
    pool = [k for k, w in kinds for _ in range(w)]
    for mid, m in MERCHANTS.items():
        for loc in m["locations"]:
            tz = ZoneInfo(loc["timezone"])
            cur = loc["currency"]
            mult = 1                                  # USD/GBP: cents (3-60); JPY: whole yen (300-6000)
            start_local = (now - timedelta(days=days)).astimezone(tz).date()
            d = start_local
            while d <= now.astimezone(tz).date():
                for _ in range(rnd.randint(6, 14)):
                    late = rnd.random() < 0.12
                    hour = rnd.randint(0, 2) if late else rnd.randint(7, 22)
                    local = datetime(d.year, d.month, d.day, hour, rnd.randint(0, 59), rnd.randint(0, 59), tzinfo=tz)
                    created = local.astimezone(timezone.utc)
                    if created > now - timedelta(minutes=5):
                        continue
                    n += 1
                    pid = f"PAY{n:06d}{loc['id'][-2:]}"
                    amount = rnd.randint(300, 6000) * mult
                    kind = rnd.choice(UAE_POOL if m.get("uae") else pool)
                    p = {"id": pid, "created_at": ts(created), "updated_at": ts(created + timedelta(seconds=3)),
                         "amount_money": {"amount": amount, "currency": cur}, "location_id": loc["id"],
                         "status": rnd.choices(["COMPLETED", "FAILED", "CANCELED"], [95, 3, 2])[0]}
                    tip = 0
                    if kind == "CARD":
                        p["source_type"] = "CARD"
                        p["card_details"] = {"status": "CAPTURED", "card": {"card_brand": rnd.choice(["VISA", "MASTERCARD", "AMERICAN_EXPRESS"])}}
                        tip = rnd.choice([0, 0, 100, 200]) * mult
                    elif kind == "GIFT":
                        p["source_type"] = "CARD"
                        p["card_details"] = {"status": "CAPTURED", "card": {"card_brand": "SQUARE_GIFT_CARD"}}
                    elif kind == "CASH":
                        p["source_type"] = "CASH"
                        p["cash_details"] = {"buyer_supplied_money": {"amount": amount, "currency": cur}}
                    elif kind == "WALLET":
                        p["source_type"] = "WALLET"
                    elif kind == "EXT_CARD":
                        p["source_type"] = "EXTERNAL"; p["external_details"] = {"type": "CARD", "source": "Other terminal"}
                    elif kind == "EXT_OTHER":
                        p["source_type"] = "EXTERNAL"; p["external_details"] = {"type": rnd.choice(["CHECK", "BANK_TRANSFER", "OTHER"]), "source": "Manual"}
                    elif kind.startswith("EXT:"):
                        p["source_type"] = "EXTERNAL"; p["external_details"] = {"type": "OTHER", "source": kind[4:]}
                    elif kind == "BANK":
                        p["source_type"] = "BANK_ACCOUNT"
                    elif kind == "BNPL":
                        p["source_type"] = "BUY_NOW_PAY_LATER"
                    elif kind == "SQACCT":
                        p["source_type"] = "SQUARE_ACCOUNT"
                    elif kind == "UNKNOWN_NEW":
                        p["source_type"] = "SOMETHING_NEW"          # a type the app has never seen
                    # NONE: no source_type at all
                    if tip:
                        p["tip_money"] = {"amount": tip, "currency": cur}
                    p["total_money"] = {"amount": amount + tip, "currency": cur}
                    pays[pid] = p
                    # refunds for ~4% of completed payments
                    if p["status"] == "COMPLETED" and rnd.random() < 0.04:
                        rc = created + timedelta(days=rnd.randint(0, 5), hours=rnd.randint(0, 10))
                        if rc < now - timedelta(minutes=5):
                            rid = f"REF{n:06d}"
                            ramt = (amount + tip) if rnd.random() < 0.5 else (amount + tip) // 2
                            dest = {"CARD": "CARD", "CASH": "CASH", "WALLET": "WALLET"}.get(p.get("source_type"), "EXTERNAL")
                            refs[rid] = {"id": rid, "status": rnd.choices(["COMPLETED", "PENDING", "FAILED"], [90, 6, 4])[0],
                                         "location_id": loc["id"], "payment_id": pid, "destination_type": dest,
                                         "amount_money": {"amount": ramt, "currency": cur},
                                         "created_at": ts(rc), "updated_at": ts(rc + timedelta(seconds=5)), "unlinked": False}
                d += timedelta(days=1)
    # an unlinked cash refund (no original payment) and one with nothing identifiable
    y = now - timedelta(days=2)
    refs["REFUNLINKED1"] = {"id": "REFUNLINKED1", "status": "COMPLETED", "location_id": "LCAM0003", "unlinked": True,
                            "destination_type": "CASH", "amount_money": {"amount": 450, "currency": "GBP"},
                            "created_at": ts(y), "updated_at": ts(y)}
    refs["REFMYSTERY01"] = {"id": "REFMYSTERY01", "status": "COMPLETED", "location_id": "LNYC0001", "unlinked": True,
                            "amount_money": {"amount": 799, "currency": "USD"}, "created_at": ts(y), "updated_at": ts(y)}
    return pays, refs


def reset(days=120, seed=7, now=None):
    with LOCK:
        p, r = generate(days, seed, now)
        STATE.update(payments=p, refunds=r, codes={}, tokens={}, refresh={}, fail=[], revoked=set(), calls=[])


# ---- helpers ----------------------------------------------------------------------
def err(status, code, detail, category="AUTHENTICATION_ERROR"):
    return jsonify(errors=[{"category": category, "code": code, "detail": detail}]), status


@app.before_request
def inject_failures():
    STATE["calls"].append((request.method, request.path))
    if request.path.startswith("/__test") or request.path == "/oauth2/authorize":
        return None
    if request.path.startswith("/v2") and not request.headers.get("Square-Version"):
        return err(400, "BAD_REQUEST", "Square-Version header missing", "INVALID_REQUEST_ERROR")
    for f in STATE["fail"]:
        if request.path.startswith(f["path"]) and f["count"] > 0:
            f["count"] -= 1
            resp = jsonify(errors=[{"category": "API_ERROR", "code": "SERVICE_UNAVAILABLE", "detail": "Injected failure"}])
            resp.status_code = f["status"]
            if f.get("retry_after"):
                resp.headers["Retry-After"] = str(f["retry_after"])
            return resp
    return None


def merchant_for_token():
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    tok = STATE["tokens"].get(auth[7:])
    if not tok or tok["merchant_id"] in STATE["revoked"] or tok.get("expired") or parse(tok["expires_at"]) < datetime.now(timezone.utc):
        return None
    return tok["merchant_id"]


def issue(merchant_id):
    access = "EAAAmock" + secrets.token_urlsafe(40)
    expires = datetime.now(timezone.utc) + timedelta(days=30)
    STATE["tokens"][access] = {"merchant_id": merchant_id, "expires_at": ts(expires)}
    return access, ts(expires)


# ---- OAuth -------------------------------------------------------------------------
@app.get("/oauth2/authorize")
def authorize():
    q = request.args
    if q.get("client_id") != APP_ID:
        return "Unknown client_id", 400
    scopes = q.get("scope", "")
    buttons = "".join(
        f'<p><a href="/__mock/approve?merchant_id={mid}&state={q.get("state", "")}&scope={scopes}">'
        f'Sign in as <b>{m["business_name"]}</b> and Allow</a></p>' for mid, m in MERCHANTS.items())
    return (f"<h1>Simulated Square sign-in</h1><p>Requested permissions: {scopes}</p>{buttons}"
            f'<p><a href="{REDIRECT_URL}?error=access_denied&error_description=user_denied&state={q.get("state", "")}">Deny</a></p>')


@app.get("/__mock/approve")
def approve():
    code = "sq0cgp-" + secrets.token_urlsafe(20)
    STATE["codes"][code] = {"merchant_id": request.args["merchant_id"], "scope": request.args.get("scope", ""),
                            "at": datetime.now(timezone.utc)}
    return redirect(f"{REDIRECT_URL}?code={code}&state={request.args.get('state', '')}&response_type=code")


@app.post("/oauth2/token")
def token():
    b = request.get_json(force=True)
    if b.get("client_id") != APP_ID or b.get("client_secret") != APP_SECRET:
        return err(401, "UNAUTHORIZED", "Invalid client credentials")
    if b.get("grant_type") == "authorization_code":
        c = STATE["codes"].pop(b.get("code"), None)
        if not c or datetime.now(timezone.utc) - c["at"] > timedelta(minutes=5):
            return err(400, "INVALID_GRANT", "Authorization code is invalid or expired", "INVALID_REQUEST_ERROR")
        mid = c["merchant_id"]
        STATE["revoked"].discard(mid)
        refresh = "EQAAmock" + secrets.token_urlsafe(40)
        STATE["refresh"][refresh] = mid
    elif b.get("grant_type") == "refresh_token":
        mid = STATE["refresh"].get(b.get("refresh_token"))
        if not mid or mid in STATE["revoked"]:
            return err(401, "UNAUTHORIZED", "Refresh token revoked or invalid")
        refresh = b.get("refresh_token")
    else:
        return err(400, "BAD_REQUEST", "unsupported grant_type", "INVALID_REQUEST_ERROR")
    access, expires = issue(mid)
    return jsonify(access_token=access, token_type="bearer", expires_at=expires, merchant_id=mid,
                   refresh_token=refresh, short_lived=False)


@app.post("/oauth2/revoke")
def revoke():
    if request.headers.get("Authorization") != f"Client {APP_SECRET}":
        return err(401, "UNAUTHORIZED", "Invalid application secret")
    b = request.get_json(force=True)
    mid = b.get("merchant_id") or (STATE["tokens"].get(b.get("access_token")) or {}).get("merchant_id")
    if not mid:
        return err(404, "NOT_FOUND", "Merchant not found", "INVALID_REQUEST_ERROR")
    STATE["revoked"].add(mid)
    return jsonify(success=True)


# ---- data ----------------------------------------------------------------------------
def require_merchant():
    mid = merchant_for_token()
    if not mid:
        return None, err(401, "UNAUTHORIZED", "The access token is invalid, expired or revoked.")
    return mid, None


@app.get("/v2/merchants/me")
def merchant_me():
    mid, e = require_merchant()
    if e:
        return e
    m = MERCHANTS[mid]
    return jsonify(merchant={"id": mid, "business_name": m["business_name"], "country": m["country"], "currency": m["currency"]})


@app.get("/v2/locations")
def locations():
    mid, e = require_merchant()
    if e:
        return e
    return jsonify(locations=[dict(l, merchant_id=mid) for l in MERCHANTS[mid]["locations"]])


def _list(items, mid, key):
    a = request.args
    loc = a.get("location_id") or MERCHANTS[mid]["locations"][0]["id"]
    if loc not in [l["id"] for l in MERCHANTS[mid]["locations"]]:
        return err(403, "FORBIDDEN", "Location does not belong to this merchant", "AUTHENTICATION_ERROR")
    rows = [x for x in items.values() if x["location_id"] == loc]
    if a.get("begin_time"):
        rows = [x for x in rows if parse(x["created_at"]) >= parse(a["begin_time"])]
    if a.get("end_time"):
        rows = [x for x in rows if parse(x["created_at"]) < parse(a["end_time"])]
    if a.get("updated_at_begin_time"):
        rows = [x for x in rows if parse(x["updated_at"]) >= parse(a["updated_at_begin_time"])]
    if a.get("updated_at_end_time"):
        rows = [x for x in rows if parse(x["updated_at"]) < parse(a["updated_at_end_time"])]
    sk = "updated_at" if a.get("sort_field") == "UPDATED_AT" else "created_at"
    rows.sort(key=lambda x: (x[sk], x["id"]), reverse=a.get("sort_order", "DESC") == "DESC")
    limit = min(int(a.get("limit", 100)), 100)
    start = int(a.get("cursor") or 0)
    page = rows[start:start + limit]
    out = {key: page}
    if start + limit < len(rows):
        out["cursor"] = str(start + limit)
    return jsonify(out)


@app.get("/v2/payments")
def list_payments():
    mid, e = require_merchant()
    return e or _list(STATE["payments"], mid, "payments")


@app.get("/v2/payments/<pid>")
def get_payment(pid):
    mid, e = require_merchant()
    if e:
        return e
    p = STATE["payments"].get(pid)
    if not p or loc_info(p["location_id"])[0] != mid:
        return err(404, "NOT_FOUND", "Payment not found", "INVALID_REQUEST_ERROR")
    return jsonify(payment=p)


@app.get("/v2/refunds")
def list_refunds():
    mid, e = require_merchant()
    return e or _list(STATE["refunds"], mid, "refunds")


# ---- test controls ---------------------------------------------------------------------
@app.post("/__test/fail")
def t_fail():
    STATE["fail"].append(request.get_json(force=True))
    return jsonify(ok=True)


@app.post("/__test/expire_tokens")
def t_expire():
    mid = request.get_json(force=True)["merchant_id"]
    for t in STATE["tokens"].values():
        if t["merchant_id"] == mid:
            t["expired"] = True
    return jsonify(ok=True)


@app.post("/__test/add_payment")
def t_add():
    p = request.get_json(force=True)
    STATE["payments"][p["id"]] = p
    return jsonify(ok=True)


@app.post("/__test/update_payment")
def t_update():
    b = request.get_json(force=True)
    p = STATE["payments"][b["id"]]
    p.update({k: v for k, v in b.items() if k != "id"})
    p["updated_at"] = ts(datetime.now(timezone.utc))
    return jsonify(ok=True)


reset()

if __name__ == "__main__":
    app.run(port=int(os.environ.get("MOCK_PORT", "8081")), threaded=True)


# ---- simulated Microsoft sign-in + OneDrive (tests only) --------------------------------
MS = {"codes": {}, "access": {}, "refresh": {}, "files": {}, "fail": [], "puts": 0}


def ms_reset():
    for k in ("codes", "access", "refresh", "files"):
        MS[k].clear()
    MS["fail"].clear()
    MS["puts"] = 0


@app.get("/__ms/approve")
def ms_approve():
    code = "MSCODE-" + secrets.token_hex(6)
    MS["codes"][code] = request.args.get("user", "owner@outlook.com")
    return jsonify(code=code)


@app.post("/__ms/token")
def ms_token():
    f = request.form
    if f.get("client_id") != os.environ.get("MS_CLIENT_ID") or f.get("client_secret") != os.environ.get("MS_CLIENT_SECRET"):
        return jsonify(error="invalid_client"), 401
    if f.get("grant_type") == "authorization_code":
        user = MS["codes"].pop(f.get("code"), None)
    else:
        user = MS["refresh"].pop(f.get("refresh_token"), None)        # rotating refresh tokens
    if not user:
        return jsonify(error="invalid_grant"), 400
    at, rt = "MSAT-" + secrets.token_hex(10), "MSRT-" + secrets.token_hex(10)
    MS["access"][at] = user
    MS["refresh"][rt] = user
    return jsonify(access_token=at, refresh_token=rt, expires_in=3600, token_type="Bearer")


def _ms_user():
    tok = (request.headers.get("Authorization") or "").replace("Bearer ", "")
    return MS["access"].get(tok)


@app.get("/__graph/me")
def ms_me():
    u = _ms_user()
    return (jsonify(userPrincipalName=u), 200) if u else (jsonify(error="unauthorized"), 401)


@app.put("/__graph/me/drive/special/approot:/<path:name>:/content")
def ms_put(name):
    if MS["fail"]:
        return jsonify(error="fail"), MS["fail"].pop(0)
    u = _ms_user()
    if not u:
        return jsonify(error="unauthorized"), 401
    MS["puts"] += 1
    MS["files"][(u, name)] = request.get_data()
    return jsonify(id="F" + secrets.token_hex(4), name=name, webUrl=f"https://onedrive.live.com/Apps/Square%20POS%20Sales/{name}",
                   parentReference={"id": "APPROOT"}), 201


@app.post("/__ms/expire")
def ms_expire():
    MS["access"].clear()
    return jsonify(ok=True)
