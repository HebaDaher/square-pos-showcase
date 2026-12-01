"""OneDrive: a monthly Excel file in the user's OneDrive that updates by itself."""
import io
import os
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import requests
from openpyxl import load_workbook

from app import db, export, onedrive
from tests.conftest import connect, csrf, leave_url, make_user

MOCK = os.environ["SQUARE_BASE_URL"]


def connect_onedrive(client, ms_user="owner@outlook.com"):
    r = client.post("/onedrive/connect", data={"csrf": csrf(client)})
    q = parse_qs(urlparse(leave_url(r)).query)
    assert q["scope"] == ["offline_access User.Read Files.ReadWrite.AppFolder"]      # only its own folder
    assert q["redirect_uri"] == ["http://localhost/onedrive/callback"]
    code = requests.get(f"{MOCK}/__ms/approve", params={"user": ms_user}).json()["code"]
    return client.get(f"/onedrive/callback?code={code}&state={q['state'][0]}")


def sheet_totals(data):
    ws = load_workbook(io.BytesIO(data)).active
    for r in range(1, ws.max_row + 1):
        if ws.cell(row=r, column=1).value == "Total":
            return [ws.cell(row=r, column=c).value for c in range(2, ws.max_column + 1)], ws
    raise AssertionError("no Total row")


def today_uae():
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Asia/Dubai")).date()


def test_connect_uploads_this_months_file_with_correct_numbers(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=60)
    r = connect_onedrive(client)
    assert r.status_code == 302
    page = client.get("/account").get_data(as_text=True)
    assert "Connected" in page and "owner@outlook.com" in page
    name = onedrive.file_name(today_uae().replace(day=1))
    assert name.startswith("Square POS - ") and name.endswith(f"{today_uae().year}.xlsx")
    data = fresh.MS["files"][("owner@outlook.com", name)]
    totals, ws = sheet_totals(data)
    shops = [s["id"] for s in db.my_shops("AND s.in_reports=1")]
    d = export.compute(shops, "day", today_uae().replace(day=1).isoformat(), today_uae().isoformat())
    assert totals == [round(float(v), 2) for v in d["totals"]]
    assert [ws.cell(row=5, column=c).value for c in range(2, 5)] == ["Cash Payment", "Card Payment", "Total Payment"]
    # tokens stored encrypted only
    row = db.conn().execute("SELECT * FROM onedrive").fetchone()
    assert "MSAT-" not in (row["access_token_enc"] or "") and "MSRT-" not in (row["refresh_token_enc"] or "")
    assert "MSAT-" not in page and "MSRT-" not in page


def test_only_uploads_when_numbers_change_and_not_more_than_every_5_minutes(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=10)
    connect_onedrive(client)
    uid = client.uid
    puts = fresh.MS["puts"]
    now = db.now_utc() + timedelta(minutes=10)
    assert onedrive.upload_for_user(uid, now=now) == "unchanged"
    assert fresh.MS["puts"] == puts
    # a new sale arrives today
    shop = db.my_shops()[0]
    db.conn().execute("INSERT INTO payments(payment_id, account_id, location_id, created_at, status, source_type, category,"
                      " amount, currency, business_date, synced_at) VALUES ('NEWPAY1',?,?,?,?,?,?,?,?,?,?)",
                      (shop["account_id"], shop["location_id"], db.now_iso(), "COMPLETED", "CASH", "cash", 50000,
                       shop["currency"], today_uae().isoformat(), db.now_iso()))
    r = onedrive.upload_for_user(uid, now=now)
    assert r.startswith("uploaded") and fresh.MS["puts"] == puts + 1
    # another sale one minute later: waits for the 5-minute gap ...
    db.conn().execute("UPDATE payments SET amount=amount+100 WHERE payment_id='NEWPAY1'")
    assert onedrive.upload_for_user(uid, now=now + timedelta(minutes=1)) == "waiting"
    # ... then uploads
    assert onedrive.upload_for_user(uid, now=now + timedelta(minutes=6)).startswith("uploaded")
    name = onedrive.file_name(today_uae().replace(day=1))
    totals, _ = sheet_totals(fresh.MS["files"][("owner@outlook.com", name)])
    shops = [s["id"] for s in db.my_shops("AND s.in_reports=1")]
    d = export.compute(shops, "day", today_uae().replace(day=1).isoformat(), today_uae().isoformat())
    assert totals == [round(float(v), 2) for v in d["totals"]]


def test_expired_microsoft_login_is_refreshed_and_locked_file_retried(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=10)
    connect_onedrive(client)
    uid = client.uid
    requests.post(f"{MOCK}/__ms/expire")                       # access token no longer valid -> 401 -> refresh
    db.conn().execute("UPDATE onedrive SET last_hashes='{}'")
    assert onedrive.upload_for_user(uid, force=True).startswith("uploaded")
    # file open & locked -> clear message, retried next minute
    fresh.MS["fail"].append(423)
    db.conn().execute("UPDATE onedrive SET last_hashes='{}'")
    r = onedrive.upload_for_user(uid, force=True)
    assert r.startswith("error") and "locked" in r
    assert "locked" in client.get("/account").get_data(as_text=True)
    later = db.now_utc() + timedelta(minutes=2)
    assert onedrive.upload_for_user(uid, now=later).startswith("uploaded")
    assert db.conn().execute("SELECT last_error FROM onedrive").fetchone()[0] is None


def test_first_days_of_month_also_update_last_month(fresh):
    assert onedrive.months_to_write(date(2026, 12, 2)) == [date(2026, 11, 1), date(2026, 12, 1)]
    assert onedrive.months_to_write(date(2026, 12, 4)) == [date(2026, 12, 1)]
    assert onedrive.months_to_write(date(2027, 1, 1)) == [date(2026, 12, 1), date(2027, 1, 1)]
    assert onedrive.file_name(date(2026, 11, 1)) == "Square POS - November 2026.xlsx"


def test_each_user_writes_only_to_their_own_onedrive(fresh):
    ca, ua = make_user("a@example.com")
    cb, ub = make_user("b@example.com")
    connect(ca, "MLHARBOR01", backfill_days=10)
    connect(cb, "MLDUBAI004", backfill_days=10)
    connect_onedrive(ca, "a@outlook.com")
    connect_onedrive(cb, "b@outlook.com")
    files = fresh.MS["files"]
    a_file = [v for (u, n), v in files.items() if u == "a@outlook.com"][0]
    b_file = [v for (u, n), v in files.items() if u == "b@outlook.com"][0]
    a_text = " ".join(str(c.value) for row in load_workbook(io.BytesIO(a_file)).active.iter_rows() for c in row if c.value)
    b_text = " ".join(str(c.value) for row in load_workbook(io.BytesIO(b_file)).active.iter_rows() for c in row if c.value)
    assert "Harbor" in a_text and "Al Noor" not in a_text
    assert "Al Noor" in b_text and "Harbor" not in b_text


def test_disconnect_and_state_check(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=5)
    r = client.get("/onedrive/callback?code=x&state=forged")
    assert r.status_code == 302 and not db.conn().execute("SELECT 1 FROM onedrive").fetchone()
    connect_onedrive(client)
    assert db.conn().execute("SELECT 1 FROM onedrive").fetchone()
    client.post("/onedrive/disconnect", data={"csrf": csrf(client)})
    assert not db.conn().execute("SELECT 1 FROM onedrive").fetchone()
    assert onedrive.upload_for_user(client.uid) == "not connected"


def test_full_collection_pushes_to_onedrive_at_once(client, fresh):
    from app import sync
    connect(client, "MLDUBAI004", backfill_days=5)
    connect_onedrive(client)
    puts = fresh.MS["puts"]
    shop = db.my_shops()[0]
    db.conn().execute("INSERT INTO payments(payment_id, account_id, location_id, created_at, status, source_type, category,"
                      " amount, currency, business_date, synced_at) VALUES ('NEWPAY2',?,?,?,?,?,?,?,?,?,?)",
                      (shop["account_id"], shop["location_id"], db.now_iso(), "COMPLETED", "CASH", "cash", 700,
                       shop["currency"], today_uae().isoformat(), db.now_iso()))
    ok, msg = sync.sync_all("scheduled (test)", user_id=client.uid)
    assert fresh.MS["puts"] == puts + 1                           # no 5-minute wait after the 23:59 collection
