import json
import logging
import os
import subprocess
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
import requests
from openpyxl import load_workbook

from app import config, db, excel, reports, scheduler, security, sync
from app import square_client as sq
from tests.conftest import SLEEPS, connect, csrf, wait_idle

MOCK = os.environ["SQUARE_BASE_URL"]
RECALC = "/mnt/skills/public/xlsx/scripts/recalc.py"


def settings_form(client, **over):
    data = {"csrf": csrf(client), "sync_timezone": "Asia/Dubai", "default_closing_time": "00:00", "resync_days": "3",
            "default_backfill_days": "90", "fx_method": "none", "fx_base": "", "fx_rates": "",
            "card_other_names": "", "cash_other_names": ""}
    for d in range(7):
        data[f"day{d}_on"] = "1"; data[f"day{d}_time"] = "06:00"
    data.update(over)
    return {k: v for k, v in data.items() if v is not None}
needs_recalc = pytest.mark.skipif(not os.path.exists(RECALC), reason="LibreOffice recalc helper not available")


# ---------- independent "expected" calculation straight from the raw sample data ----------
def expected(mock, locations, days_back=None, closing="00:00", card_names=(), cash_names=()):
    """Re-computes totals from the simulated Square data with separate, simple code."""
    from mock_square.server import loc_info
    h, m = map(int, closing.split(":"))
    now = datetime.now(timezone.utc)
    out = defaultdict(lambda: defaultdict(int))

    def bdate(created, tzname):
        local = datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(ZoneInfo(tzname))
        shifted = local - timedelta(hours=h, minutes=m)
        return shifted.date().isoformat()

    def cat(p):
        st = p.get("source_type")
        if st == "CASH":
            return "cash"
        if st == "CARD":
            return "other" if p["card_details"]["card"]["card_brand"] == "SQUARE_GIFT_CARD" else "card"
        if st == "EXTERNAL":
            src = (p["external_details"].get("source") or "").lower()
            if src in [n.lower() for n in card_names]:
                return "card"
            if src in [n.lower() for n in cash_names]:
                return "cash"
            if p["external_details"]["type"] == "CARD":
                return "card"
        return "other"

    first_day = (now.date() - timedelta(days=days_back)).isoformat() if days_back is not None else ""
    for p in mock.STATE["payments"].values():
        if p["location_id"] not in locations or p["status"] != "COMPLETED":
            continue
        _, loc = loc_info(p["location_id"])
        key = (p["location_id"], bdate(p["created_at"], loc["timezone"]), p["total_money"]["currency"])
        if key[1] < first_day:
            continue
        out[key][cat(p)] += p["total_money"]["amount"]
    for r in mock.STATE["refunds"].values():
        if r["location_id"] not in locations or r["status"] != "COMPLETED":
            continue
        _, loc = loc_info(r["location_id"])
        if bdate(r["created_at"], loc["timezone"]) < first_day:
            continue
        orig = mock.STATE["payments"].get(r.get("payment_id"))
        c = cat(orig) if orig else {"CASH": "cash", "CARD": "card"}.get(r.get("destination_type"), "other")
        key = (r["location_id"], bdate(r["created_at"], loc["timezone"]), r["amount_money"]["currency"])
        out[key]["ref_" + c] += r["amount_money"]["amount"]
    return out


def actual():
    shops = {s["id"]: s["location_id"] for s in db.conn().execute("SELECT id, location_id FROM shops")}
    out = defaultdict(lambda: defaultdict(int))
    for r in reports.daily_rows():
        key = (shops[r["shop_id"]], r["date"], r["currency"])
        mul = Decimal(10) ** reports.decimals(r["currency"])
        for k in ("cash", "card", "other", "ref_cash", "ref_card", "ref_other"):
            if r[k]:
                out[key][k] = int(r[k] * mul)
    return out


def assert_matches(mock, locations, days_back=None, closing="00:00", card_names=(), cash_names=()):
    exp, act = expected(mock, locations, days_back, closing, card_names, cash_names), actual()
    exp = {k: {kk: vv for kk, vv in v.items() if vv} for k, v in exp.items()}
    act = {k: dict(v) for k, v in act.items() if k[0] in locations}
    exp = {k: v for k, v in exp.items() if v}
    assert set(exp) == set(act), f"days differ: {sorted(set(exp) ^ set(act))[:5]}"
    for k in exp:
        assert exp[k] == act[k], f"{k}: expected {exp[k]} got {act[k]}"


# ---------------------------------------------------------------------------------------------
def test_login_required_and_csrf(fresh):
    from app.web import app
    from tests.conftest import make_user, PASSWORD
    c = app.test_client()
    assert c.get("/").status_code == 200 and b"Create a free account" in c.get("/").data   # public welcome page
    r = c.get("/settings")
    assert r.status_code == 302 and "/login" in r.headers["Location"]
    c2, uid = make_user("someone@example.com")
    assert c.post("/login", data={"csrf": csrf(c), "email": "someone@example.com", "password": "wrong"}).status_code == 401
    assert c.post("/login", data={"email": "someone@example.com", "password": PASSWORD}).status_code == 400   # no CSRF
    r = c.post("/login", data={"csrf": csrf(c), "email": "Someone@Example.com ", "password": PASSWORD})
    assert r.status_code == 302
    assert c.get("/").status_code == 200 and b"Get started" in c.get("/").data
    assert c.post("/sync-now", data={}).status_code == 400          # no CSRF token -> rejected


def test_connect_flow_imports_history_and_encrypts_tokens(client, fresh):
    connect(client, "MLHARBOR01", backfill_days=90)
    c = db.conn()
    acc = c.execute("SELECT * FROM accounts").fetchone()
    assert acc["business_name"] == "Harbor Coffee Co" and acc["status"] == "active" and acc["backfill_done"] == 1
    shops = c.execute("SELECT * FROM shops ORDER BY location_id").fetchall()
    assert [s["square_name"] for s in shops] == ["Harbor Coffee - Downtown NYC", "Harbor Coffee - Santa Monica"]
    assert {s["timezone"] for s in shops} == {"America/New_York", "America/Los_Angeles"}
    # tokens are stored encrypted, never in plain text
    plain_tokens = list(fresh.STATE["tokens"]) + list(fresh.STATE["refresh"])
    assert acc["access_token_enc"] not in plain_tokens and "EAAA" not in acc["access_token_enc"]
    assert security.decrypt(acc["access_token_enc"]) in plain_tokens
    # history imported correctly (90 days)
    assert_matches(fresh, {"LNYC0001", "LSMO0002"}, days_back=90)
    days = {r["date"] for r in reports.daily_rows()}
    assert len(days) >= 85


def test_multiple_accounts_currencies_never_mixed(client, fresh):
    for mid in ("MLHARBOR01", "MLTHAMES02", "MLSAKURA03"):
        connect(client, mid, backfill_days=30)
    assert db.conn().execute("SELECT COUNT(*) n FROM shops").fetchone()["n"] == 4
    assert_matches(fresh, {"LNYC0001", "LSMO0002", "LCAM0003", "LTKY0004"}, days_back=30)
    totals = reports.totals_by_currency(reports.daily_rows())
    assert set(totals) == {"USD", "GBP", "JPY"}
    jpy = [r for r in reports.daily_rows() if r["currency"] == "JPY"]
    assert all(r["cash"] == r["cash"].to_integral_value() for r in jpy)      # yen has no decimals
    page = client.get("/").get_data(as_text=True)
    assert "JPY" in page and "GBP" in page and "USD" in page


def test_sync_is_idempotent(client, fresh):
    connect(client, "MLHARBOR01", backfill_days=30)
    c = db.conn()
    n1 = (c.execute("SELECT COUNT(*) n FROM payments").fetchone()["n"], c.execute("SELECT COUNT(*) n FROM refunds").fetchone()["n"])
    before = reports.totals_by_currency(reports.daily_rows())
    for _ in range(3):
        ok, msg = sync.sync_all("test")
        assert ok, msg
    n2 = (c.execute("SELECT COUNT(*) n FROM payments").fetchone()["n"], c.execute("SELECT COUNT(*) n FROM refunds").fetchone()["n"])
    assert n1 == n2
    assert reports.totals_by_currency(reports.daily_rows()) == before


def test_business_day_cutoff_and_timezones(client, fresh):
    connect(client, "MLTHAMES02", backfill_days=30)
    r = client.post("/settings", data=settings_form(client, default_closing_time="03:00"))
    assert r.status_code == 302
    assert db.get_setting("default_closing_time") == "03:00"
    assert_matches(fresh, {"LCAM0003"}, days_back=30, closing="03:00")
    # unit checks: London (BST/GMT), New York across the 1 Nov 2026 DST change, Tokyo
    assert sync.business_date("2026-10-31T00:30:00Z", "Europe/London", "03:00") == "2026-10-30"   # 00:30 GMT
    assert sync.business_date("2026-10-31T03:30:00Z", "Europe/London", "03:00") == "2026-10-31"
    assert sync.business_date("2026-11-01T05:30:00Z", "America/New_York", "00:00") == "2026-11-01"  # 01:30 EDT
    assert sync.business_date("2026-11-01T06:30:00Z", "America/New_York", "03:00") == "2026-10-31"  # 01:30 EST
    assert sync.business_date("2026-10-30T16:00:00Z", "Asia/Tokyo", "00:00") == "2026-10-31"        # 01:00 JST


def test_per_shop_cutoff_override(client, fresh):
    connect(client, "MLHARBOR01", backfill_days=30)
    shop = db.conn().execute("SELECT * FROM shops WHERE location_id='LNYC0001'").fetchone()
    client.post(f"/shops/{shop['id']}", data={"csrf": csrf(client), "display_name": "NYC Downtown", "closing_time": "02:00"})
    assert_matches(fresh, {"LNYC0001"}, days_back=30, closing="02:00")
    assert_matches(fresh, {"LSMO0002"}, days_back=30, closing="00:00")
    assert any(r["shop"] == "NYC Downtown" for r in reports.daily_rows())


def test_classification_uses_only_square_data():
    c = sync.classify_payment
    assert c({"source_type": "CASH"})[0] == "cash"
    assert c({"source_type": "CARD", "card_details": {"card": {"card_brand": "VISA"}}})[0] == "card"
    assert c({"source_type": "CARD", "card_details": {"card": {"card_brand": "SQUARE_GIFT_CARD"}}})[0] == "other"
    assert c({"source_type": "EXTERNAL", "external_details": {"type": "CARD"}})[0] == "card"
    assert c({"source_type": "EXTERNAL", "external_details": {"type": "CHECK"}})[0] == "other"
    assert c({"source_type": "WALLET"})[0] == "other"
    assert c({})[0] == "unclassified"
    assert c({"source_type": "SOMETHING_NEW"})[0] == "unclassified"


def test_unclassified_flagged_for_review(client, fresh):
    connect(client, "MLHARBOR01", backfill_days=90)
    items = reports.review_items()
    assert items, "sample data contains payments with no / unknown type"
    assert any(i["id"] == "REFMYSTERY01" for i in items)              # refund with nothing identifiable
    assert all(i["reason"] for i in items)
    assert sum(r["review"] for r in reports.daily_rows()) == len(items)
    assert "REFMYSTERY01" in client.get("/review").get_data(as_text=True)


def test_refunds_separate_and_dated_on_refund_day(client, fresh):
    connect(client, "MLTHAMES02", backfill_days=30)
    row = db.conn().execute("SELECT * FROM refunds WHERE refund_id='REFUNLINKED1'").fetchone()
    assert row["category"] == "cash"                                     # unlinked -> destination CASH
    pend = [r for r in fresh.STATE["refunds"].values() if r["status"] == "PENDING" and r["location_id"] == "LCAM0003"]
    rows = reports.daily_rows()
    for r in rows:
        assert r["net_cash_card"] == r["cash"] + r["card"] - r["ref_cash"] - r["ref_card"]
        assert r["ref_total"] == r["ref_cash"] + r["ref_card"] + r["ref_other"]
    assert_matches(fresh, {"LCAM0003"}, days_back=30)                    # pending/failed refunds excluded


def test_refund_of_payment_older_than_import_window(client, fresh):
    # A refund made today for a payment from 60 days ago, with only 7 days imported
    old = next(p for p in fresh.STATE["payments"].values()
               if p["location_id"] == "LCAM0003" and p["status"] == "COMPLETED" and p.get("source_type") == "CASH"
               and p["created_at"] < (datetime.now(timezone.utc) - timedelta(days=60)).isoformat())
    now = datetime.now(timezone.utc) - timedelta(minutes=10)
    fresh.STATE["refunds"]["REFOLD1"] = {"id": "REFOLD1", "status": "COMPLETED", "location_id": "LCAM0003",
                                         "payment_id": old["id"], "destination_type": "CASH",
                                         "amount_money": {"amount": 100, "currency": "GBP"},
                                         "created_at": now.isoformat().replace("+00:00", "Z"),
                                         "updated_at": now.isoformat().replace("+00:00", "Z")}
    connect(client, "MLTHAMES02", backfill_days=7)
    assert db.conn().execute("SELECT category FROM refunds WHERE refund_id='REFOLD1'").fetchone()["category"] == "cash"
    assert ("GET", f"/v2/payments/{old['id']}") in fresh.STATE["calls"]
    assert not db.conn().execute("SELECT 1 FROM payments WHERE payment_id=?", (old["id"],)).fetchone()


def test_late_completion_and_old_payment_updates_are_picked_up(client, fresh):
    connect(client, "MLHARBOR01", backfill_days=30)
    ts = lambda d: d.isoformat().replace("+00:00", "Z")
    y = datetime.now(timezone.utc) - timedelta(hours=20)
    p = {"id": "PAYLATE1", "created_at": ts(y), "updated_at": ts(y), "status": "APPROVED", "location_id": "LNYC0001",
         "source_type": "CARD", "card_details": {"card": {"card_brand": "VISA"}},
         "amount_money": {"amount": 5000, "currency": "USD"}, "total_money": {"amount": 5000, "currency": "USD"}}
    requests.post(f"{MOCK}/__test/add_payment", json=p)
    assert sync.sync_all("t")[0]
    assert reports.totals_by_currency(reports.daily_rows())  # sanity
    before = reports.totals_by_currency(reports.daily_rows())["USD"]["card"]
    requests.post(f"{MOCK}/__test/update_payment", json={"id": "PAYLATE1", "status": "COMPLETED"})
    assert sync.sync_all("t")[0]
    after = reports.totals_by_currency(reports.daily_rows())["USD"]["card"]
    assert after - before == Decimal("50.00")
    # A payment created 20 days ago (outside the 3-day re-check) that Square changes today
    old = next(x for x in fresh.STATE["payments"].values() if x["location_id"] == "LNYC0001" and x["status"] == "COMPLETED"
               and x.get("source_type") == "CASH" and ts(datetime.now(timezone.utc) - timedelta(days=28)) < x["created_at"] < ts(datetime.now(timezone.utc) - timedelta(days=20)))
    requests.post(f"{MOCK}/__test/update_payment", json={"id": old["id"], "status": "CANCELED"})
    assert sync.sync_all("t")[0]
    assert db.conn().execute("SELECT status FROM payments WHERE payment_id=?", (old["id"],)).fetchone()["status"] == "CANCELED"
    assert_matches(fresh, {"LNYC0001", "LSMO0002"}, days_back=30)


def test_temporary_errors_are_retried(client, fresh):
    connect(client, "MLHARBOR01", backfill_days=7)
    SLEEPS.clear()
    requests.post(f"{MOCK}/__test/fail", json={"path": "/v2/payments", "status": 503, "count": 2})
    requests.post(f"{MOCK}/__test/fail", json={"path": "/v2/refunds", "status": 429, "count": 1, "retry_after": 7})
    ok, msg = sync.sync_all("t")
    assert ok, msg
    assert SLEEPS[:2] == [1.0, 2.0] and 7.0 in SLEEPS
    assert_matches(fresh, {"LNYC0001", "LSMO0002"}, days_back=7)


def test_persistent_failure_shows_clear_error_and_keeps_data(client, fresh):
    connect(client, "MLHARBOR01", backfill_days=7)
    connect(client, "MLTHAMES02", backfill_days=7)
    before = reports.totals_by_currency(reports.daily_rows())
    harbor_ok = db.conn().execute("SELECT last_success_at FROM shops WHERE location_id='LNYC0001'").fetchone()[0]
    requests.post(f"{MOCK}/__test/fail", json={"path": "/v2/payments", "status": 500, "count": 5})  # first shop fails
    ok, msg = sync.sync_all("t")
    assert not ok and "temporar" in msg
    shops = {s["location_id"]: s for s in db.conn().execute("SELECT * FROM shops")}
    assert shops["LNYC0001"]["status"] == "error" and "HTTP 500" in shops["LNYC0001"]["last_error"]
    assert shops["LNYC0001"]["last_success_at"] == harbor_ok
    assert shops["LCAM0003"]["status"] == "active" and not shops["LCAM0003"]["last_error"]
    assert reports.totals_by_currency(reports.daily_rows()) == before            # nothing lost
    page = client.get("/").get_data(as_text=True)
    assert "Failed" in page and "HTTP 500" in page
    assert sync.sync_all("t")[0]                                                  # recovers next time
    assert db.conn().execute("SELECT status FROM shops WHERE location_id='LNYC0001'").fetchone()[0] == "active"


def test_expired_token_is_refreshed_automatically(client, fresh):
    connect(client, "MLHARBOR01", backfill_days=7)
    old_enc = db.conn().execute("SELECT access_token_enc FROM accounts").fetchone()[0]
    requests.post(f"{MOCK}/__test/expire_tokens", json={"merchant_id": "MLHARBOR01"})
    ok, msg = sync.sync_all("t")
    assert ok, msg
    assert db.conn().execute("SELECT access_token_enc FROM accounts").fetchone()[0] != old_enc
    # proactive refresh a week before Square's 30-day expiry
    db.conn().execute("UPDATE accounts SET token_expires_at=?", ((datetime.now(timezone.utc) + timedelta(days=3)).isoformat(),))
    n_before = sum(1 for m, p in fresh.STATE["calls"] if p == "/oauth2/token")
    assert sync.sync_all("t")[0]
    assert sum(1 for m, p in fresh.STATE["calls"] if p == "/oauth2/token") == n_before + 1


def test_access_revoked_in_square_asks_to_reconnect(client, fresh):
    connect(client, "MLHARBOR01", backfill_days=7)
    fresh.STATE["revoked"].add("MLHARBOR01")                     # seller removed the app in Square
    ok, msg = sync.sync_all("t")
    assert not ok and "Reconnect" in msg
    acc = db.conn().execute("SELECT * FROM accounts").fetchone()
    assert acc["status"] == "error" and "Reconnect" in acc["last_error"]
    connect(client, "MLHARBOR01", backfill_days=7)               # reconnecting fixes it
    assert db.conn().execute("SELECT status FROM accounts").fetchone()[0] == "active"
    assert db.conn().execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 1


def test_disconnect_revokes_and_keeps_history(client, fresh):
    connect(client, "MLHARBOR01", backfill_days=7)
    rows_before = len(reports.daily_rows())
    acc = db.conn().execute("SELECT * FROM accounts").fetchone()
    r = client.post(f"/accounts/{acc['id']}/disconnect", data={"csrf": csrf(client)})
    assert r.status_code == 302
    assert "MLHARBOR01" in fresh.STATE["revoked"]
    acc = db.conn().execute("SELECT * FROM accounts").fetchone()
    assert acc["status"] == "disconnected" and acc["access_token_enc"] is None and acc["refresh_token_enc"] is None
    assert len(reports.daily_rows()) == rows_before
    calls = len(fresh.STATE["calls"])
    assert sync.sync_all("t")[0]
    assert not [c for c in fresh.STATE["calls"][calls:] if c[1].startswith("/v2")]


def test_oauth_state_checked_and_denial_handled(client, fresh):
    r = client.get("/oauth/callback?code=abc&state=forged")
    assert r.status_code == 302
    assert db.conn().execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
    from urllib.parse import urlparse, parse_qs
    r = client.post("/connect", data={"csrf": csrf(client), "backfill_days": "0"})
    from tests.conftest import leave_url
    state = parse_qs(urlparse(leave_url(r)).query)["state"][0]
    r = client.get(f"/oauth/callback?error=access_denied&error_description=user_denied&state={state}", follow_redirects=True)
    assert "did not grant access" in r.get_data(as_text=True)
    assert db.conn().execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0


def test_scheduler_runs_once_per_day_and_retries(client, fresh):
    connect(client, "MLHARBOR01", backfill_days=7)
    db.set_setting("sync_timezone", "Asia/Dubai")
    db.set_setting("schedule", json.dumps({str(d): "06:00" for d in range(7)}))
    tz = ZoneInfo("Asia/Dubai")
    day = datetime.now(tz).date() + timedelta(days=1)
    at = lambda hh, mm: datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
    assert scheduler.tick(at(5, 59)) == "idle"
    assert scheduler.tick(at(6, 0)) == "ran"
    assert scheduler.tick(at(6, 1)) == "idle"                       # never twice a day
    assert scheduler.tick(at(23, 0)) == "idle"
    # failure -> automatic retry 30 minutes later
    day = day + timedelta(days=1)
    requests.post(f"{MOCK}/__test/fail", json={"path": "/v2/locations", "status": 503, "count": 5})
    assert scheduler.tick(at(6, 5)) == "ran"
    assert db.get_setting("retry_at")
    assert scheduler.tick(at(6, 20)) == "idle"
    assert scheduler.tick(at(6, 36)) == "retried"
    assert db.get_setting("retry_at") == ""                          # succeeded


def test_sync_now_button(client, fresh):
    connect(client, "MLHARBOR01", backfill_days=7)
    r = client.post("/sync-now", data={"csrf": csrf(client)})
    assert r.status_code == 302
    wait_idle()
    runs = db.conn().execute("SELECT * FROM sync_runs ORDER BY id DESC").fetchall()
    assert runs[0]["trigger"].startswith("manual") and runs[0]["status"] == "ok"
    assert client.get("/status.json").get_json()["running"] is False


def test_no_tokens_or_secrets_anywhere_visible(client, fresh, caplog):
    caplog.set_level(logging.DEBUG)
    for mid in ("MLHARBOR01", "MLTHAMES02"):
        connect(client, mid, backfill_days=7)
    requests.post(f"{MOCK}/__test/expire_tokens", json={"merchant_id": "MLHARBOR01"})
    requests.post(f"{MOCK}/__test/fail", json={"path": "/v2/payments", "status": 500, "count": 6})
    sync.sync_all("t")
    secrets_ = list(fresh.STATE["tokens"]) + list(fresh.STATE["refresh"]) + [os.environ["SQUARE_APPLICATION_SECRET"],
                                                                              os.environ["TOKEN_ENCRYPTION_KEY"]]
    pages = "".join(client.get(p).get_data(as_text=True) for p in ("/", "/accounts", "/settings", "/review", "/status.json"))
    logs = caplog.text + "".join(str(r.getMessage()) for r in caplog.records)
    stored = json.dumps([dict(r) for r in db.conn().execute("SELECT last_error FROM accounts UNION ALL SELECT last_error FROM shops UNION ALL SELECT message FROM sync_runs")])
    import io as _io
    wb = load_workbook(_io.BytesIO(client.get("/download").data))
    cells = " ".join(str(c.value) for ws in wb for row in ws.iter_rows() for c in row if c.value is not None)
    for s in secrets_:
        for name, text in (("page", pages), ("log", logs), ("db error text", stored), ("workbook", cells)):
            assert s not in text, f"secret leaked into {name}"
    assert security.redact("Authorization: Bearer EAAAabcdefghijklmnop") == "Authorization: Bearer [REDACTED]"


@needs_recalc
def test_workbook_structure_and_formulas(client, fresh, tmp_path):
    for mid in ("MLHARBOR01", "MLTHAMES02", "MLSAKURA03"):
        connect(client, mid, backfill_days=90)
    db.set_setting("fx_method", "fixed"); db.set_setting("fx_base", "AED")
    db.set_setting("fx_rates", json.dumps({"USD": 3.6725, "GBP": 4.9}))   # JPY intentionally missing
    path = excel.build_workbook(tmp_path / "wb.xlsx")
    res = json.loads(subprocess.run(["python3", RECALC, str(path), "90"], capture_output=True, text=True).stdout)
    assert res["status"] == "success", res
    wb = load_workbook(path, data_only=True)
    assert wb.sheetnames[:5] == ["Daily Sales", "Weekly Summary", "Monthly Summary", "Yearly Summary", "All Shops Summary"]
    rows = reports.daily_rows()
    ds = wb["Daily Sales"]
    assert ds.max_row - 1 == len(rows)
    assert ds["G1"].value.startswith("Total Cash + Card Collected (Before Refunds)")
    assert ds["M1"].value == "Net Cash + Card (After Refunds)"
    assert ds.auto_filter.ref and ds.freeze_panes == "A2"
    totals = reports.totals_by_currency(rows)
    s = wb["All Shops Summary"]
    found = {}
    for r in range(11, 20):
        cur = s.cell(row=r, column=1).value
        if cur in totals and cur not in found:
            found[cur] = [s.cell(row=r, column=c).value for c in range(2, 11)]
    assert set(found) == set(totals)
    for cur, vals in found.items():
        for v, k in zip(vals, reports.MONEY_FIELDS):
            assert abs(Decimal(str(v)) - totals[cur][k]) < Decimal("0.01"), (cur, k)
    # weekly / monthly / yearly sheets add up to the same totals as daily
    for name, col0 in (("Weekly Summary", 6), ("Monthly Summary", 5), ("Yearly Summary", 5)):
        sh = wb[name]
        agg = defaultdict(Decimal)
        for r in range(2, sh.max_row + 1):
            agg[sh.cell(row=r, column=col0 - 1).value] += Decimal(str(sh.cell(row=r, column=col0 + 2).value))
        for cur in totals:
            assert abs(agg[cur] - totals[cur]["cash_card"]) < Decimal("0.01"), (name, cur)
    # FX section: JPY flagged as missing, others converted
    text = " ".join(str(c.value) for row in s.iter_rows() for c in row if c.value is not None)
    assert "Converted to AED" in text and "No rate set" in text


@needs_recalc
def test_workbook_filters_work(client, fresh, tmp_path):
    for mid in ("MLHARBOR01", "MLTHAMES02"):
        connect(client, mid, backfill_days=30)
    path = excel.build_workbook(tmp_path / "f.xlsx")
    from openpyxl import load_workbook as lw
    wb = lw(path)
    s = wb["All Shops Summary"]
    acc = db.conn().execute("SELECT display_name FROM accounts WHERE merchant_id='MLHARBOR01'").fetchone()[0]
    dates = sorted({r["date"] for r in reports.daily_rows()})
    d_from, d_to = dates[5], dates[15]
    s["B4"].value = date.fromisoformat(d_from); s["B5"].value = date.fromisoformat(d_to)
    s["B6"].value = acc
    wb.save(path)
    res = json.loads(subprocess.run(["python3", RECALC, str(path), "90"], capture_output=True, text=True).stdout)
    assert res["status"] == "success", res
    wb = lw(path, data_only=True)
    s = wb["All Shops Summary"]
    accid = db.conn().execute("SELECT id FROM accounts WHERE merchant_id='MLHARBOR01'").fetchone()[0]
    exp = reports.totals_by_currency(reports.daily_rows(account_id=accid, date_from=d_from, date_to=d_to))
    vals = {s.cell(row=r, column=1).value: s.cell(row=r, column=4).value for r in range(11, 13)}
    assert abs(Decimal(str(vals["USD"])) - exp["USD"]["cash_card"]) < Decimal("0.01")
    assert vals["GBP"] == 0                                         # other account filtered out


def test_dashboard_filters_and_download(client, fresh):
    for mid in ("MLHARBOR01", "MLTHAMES02"):
        connect(client, mid, backfill_days=30)
    shop = db.conn().execute("SELECT * FROM shops WHERE location_id='LCAM0003'").fetchone()
    page = client.get(f"/?shop={shop['id']}&from=2000-01-01&to=2100-01-01").get_data(as_text=True)
    others = [r["id"] for r in db.conn().execute("SELECT id FROM shops WHERE id != ?", (shop["id"],))]
    assert f'id="shop{shop["id"]}"' in page                                     # the chosen shop is shown
    assert others and not any(f'id="shop{i}"' in page for i in others)          # other shops are not
    r = client.get("/download")
    assert r.status_code == 200 and r.data[:2] == b"PK"
    assert "attachment" in r.headers["Content-Disposition"]
    assert "Square Point of Sale (POS)" in r.headers["Content-Disposition"]


def test_settings_validation(client, fresh):
    before = db.get_setting("schedule")
    r = client.post("/settings", data=settings_form(client, day0_time="25:99", sync_timezone="Mars/Base",
                                                    default_closing_time="14:00", fx_method="fixed", fx_rates="USD=abc",
                                                    card_other_names="Visa", cash_other_names="visa"), follow_redirects=True)
    t = r.get_data(as_text=True)
    assert "Monday: the collection time" in t and "time zone" in t and "cut-off" in t and "USD=abc" in t
    assert "both the card and the cash list" in t
    assert db.get_setting("schedule") == before                      # nothing saved


# ---------------- UAE: Visa taken on a bank terminal, recorded in Square as "Other" ----------------
def test_uae_visa_recorded_as_other_counts_as_card_once_named(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=30)
    locs = {"LDXB0005", "LDXB0006"}
    # Before you name them: Visa/Mastercard sit in Other (never guessed as card)
    assert_matches(fresh, locs, days_back=30)
    t = reports.totals_by_currency(reports.daily_rows())["AED"]
    assert t["card"] == 0 and t["other"] > 0
    page = client.get("/settings").get_data(as_text=True)
    assert "Visa" in page and "Mastercard" in page and "Talabat" in page          # names found in your data
    # You list them as card money in Settings -> history is re-counted immediately
    r = client.post("/settings", data=settings_form(client, card_other_names="Visa, mastercard"))
    assert r.status_code == 302
    assert_matches(fresh, locs, days_back=30, card_names=("Visa", "Mastercard"))
    t = reports.totals_by_currency(reports.daily_rows())["AED"]
    assert t["card"] > 0 and t["cash"] > 0
    talabat = db.conn().execute("SELECT DISTINCT category FROM payments WHERE ext_source='Talabat'").fetchall()
    assert [r[0] for r in talabat] == ["other"]                                     # not on the list -> stays Other
    # refunds of Visa payments become card refunds
    visa_ref = db.conn().execute("SELECT r.category FROM refunds r JOIN payments p ON p.payment_id=r.payment_id "
                                 "WHERE p.ext_source='Visa'").fetchall()
    assert visa_ref and all(x[0] == "card" for x in visa_ref)
    # new collections use the list too
    assert sync.sync_all("t")[0]
    assert_matches(fresh, locs, days_back=30, card_names=("Visa", "Mastercard"))
    # AED shown with 2 decimals, Dubai time zone
    assert {s["timezone"] for s in db.conn().execute("SELECT timezone FROM shops")} == {"Asia/Dubai"}
    assert "AED" in client.get("/").get_data(as_text=True)


def test_collection_time_per_day(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=7)
    # Mon-Thu 06:00, Friday OFF, Saturday 23:00, Sunday 07:30
    form = settings_form(client, day4_on=None, day5_time="23:00", day6_time="07:30")
    assert client.post("/settings", data=form).status_code == 302
    sched = scheduler.schedule()
    assert sched[4] == "" and sched[5] == "23:00" and sched[6] == "07:30" and sched[0] == "06:00"
    tz = ZoneInfo("Asia/Dubai")
    base = datetime.now(tz).date() + timedelta(days=7)
    fri = base + timedelta(days=(4 - base.weekday()) % 7)
    sat, sun = fri + timedelta(days=1), fri + timedelta(days=2)
    at = lambda d, hh, mm: datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz)
    assert scheduler.tick(at(fri, 6, 1)) == "idle"
    assert scheduler.tick(at(fri, 23, 59)) == "idle"                 # no collection on Friday
    assert scheduler.tick(at(sat, 6, 1)) == "idle"
    assert scheduler.tick(at(sat, 23, 0)) == "ran"
    assert scheduler.tick(at(sat, 23, 30)) == "idle"
    assert scheduler.tick(at(sun, 7, 29)) == "idle"
    assert scheduler.tick(at(sun, 7, 30)) == "ran"
    runs = [r["trigger"] for r in db.conn().execute("SELECT trigger FROM sync_runs WHERE trigger LIKE 'scheduled%'")]
    assert runs == ["scheduled (Saturday 23:00)", "scheduled (Sunday 07:30)"]
    page = client.get("/settings").get_data(as_text=True)
    assert 'name="day4_on"' in page and "Friday" in page


def test_choose_which_accounts_are_collected(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=7)
    connect(client, "MLTHAMES02", backfill_days=7)
    thames = db.conn().execute("SELECT id FROM accounts WHERE merchant_id='MLTHAMES02'").fetchone()[0]
    rows_before = len(reports.daily_rows())
    r = client.post(f"/accounts/{thames}/collect", data={"csrf": csrf(client), "on": "0"}, follow_redirects=True)
    assert "paused from" in r.get_data(as_text=True) and "Include again" in r.get_data(as_text=True)
    q = lambda loc: db.conn().execute("SELECT last_sync_at FROM shops WHERE location_id=?", (loc,)).fetchone()[0]
    thames_before, dubai_before = q("LCAM0003"), q("LDXB0005")
    import time as _t; _t.sleep(1.1)                                  # timestamps have 1-second resolution
    assert sync.sync_all("t")[0]
    assert q("LCAM0003") == thames_before                             # paused account not contacted
    assert q("LDXB0005") > dubai_before                               # included account collected
    assert len(reports.daily_rows()) == rows_before                   # paused account's history kept
    client.post(f"/accounts/{thames}/collect", data={"csrf": csrf(client), "on": "1"})
    assert db.conn().execute("SELECT sync_enabled FROM accounts WHERE id=?", (thames,)).fetchone()[0] == 1
