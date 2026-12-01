"""Every-minute live check, UAE time, 23:59 final collection, and hiding the test shop."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import requests

from app import db, live, live_sync, reports, scheduler, sync
from app.web import app as flask_app
from tests.conftest import MOCK_PORT, connect, csrf

MOCK = f"http://127.0.0.1:{MOCK_PORT}"
ts = lambda d: d.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _reset_live():
    live_sync._since.clear()
    live_sync.state.update(backoff=0, backoff_until=None, last_safety=None, last_ok=None, workbook_dirty=False)


def _pay(pid, when, amount, kind="CASH", loc="LDXB0005"):
    p = {"id": pid, "created_at": ts(when), "updated_at": ts(when), "status": "COMPLETED", "location_id": loc,
         "source_type": kind, "amount_money": {"amount": amount, "currency": "AED"},
         "total_money": {"amount": amount, "currency": "AED"}}
    if kind == "CARD":
        p["card_details"] = {"card": {"card_brand": "VISA"}}
    requests.post(f"{MOCK}/__test/add_payment", json=p)


def _today_uae():
    return datetime.now(timezone.utc).astimezone(live_sync._tz()).date().isoformat()


def _shop_today(loc="LDXB0005"):
    sid = db.conn().execute("SELECT id FROM shops WHERE location_id=?", (loc,)).fetchone()["id"]
    rows = [r for r in reports.daily_rows(shop_id=sid, date_from=_today_uae(), date_to=_today_uae())]
    return (rows[0]["cash"], rows[0]["card"], rows[0]["cash_card"]) if rows else (Decimal(0),) * 3


def test_new_sales_appear_within_one_check_without_duplicates(client, fresh):
    db.set_setting("one_timezone_for_all", "1")
    connect(client, "MLDUBAI004", backfill_days=7)
    _reset_live()
    assert live_sync.check_once().startswith("checked 2 ok, 0 failed")      # first check after start = full re-check
    cash0, card0, tot0 = _shop_today()
    now = datetime.now(timezone.utc)
    _pay("LIVE-CASH-1", now - timedelta(seconds=20), 12500)
    _pay("LIVE-CARD-1", now - timedelta(seconds=10), 30000, "CARD")
    r = live_sync.check_once()
    assert "2 ok, 0 failed" in r
    cash1, card1, tot1 = _shop_today()
    assert cash1 - cash0 == Decimal("125.00") and card1 - card0 == Decimal("300.00") and tot1 - tot0 == Decimal("425.00")
    # The same sales seen again (overlap window, full sync, safety re-check) never double count.
    live_sync.check_once(safety=True)
    assert sync.sync_all("t")[0]
    live_sync.check_once()
    assert _shop_today() == (cash1, card1, tot1)
    n = db.conn().execute("SELECT COUNT(*) FROM payments WHERE payment_id LIKE 'LIVE-%'").fetchone()[0]
    assert n == 2


def test_payment_listed_late_by_square_is_still_caught(client, fresh):
    """Square can list a payment a little after it was taken: the 5-minute overlap catches it."""
    db.set_setting("one_timezone_for_all", "1")
    connect(client, "MLDUBAI004", backfill_days=7)
    _reset_live()
    live_sync.check_once()
    before = _shop_today()[2]
    # appears in Square's list only now, but its timestamps are 3 minutes old
    _pay("LIVE-LATE-1", datetime.now(timezone.utc) - timedelta(minutes=3), 5000)
    live_sync.check_once()
    assert _shop_today()[2] - before == Decimal("50.00")


def test_unchanged_day_writes_nothing(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=7)
    _reset_live()
    live_sync.check_once()
    c = db.conn()
    before = c.total_changes
    assert "0 changed" in live_sync.check_once()
    assert c.total_changes == before


def test_rate_limit_backs_off_and_recovers(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=7)
    _reset_live()
    live_sync.check_once()
    requests.post(f"{MOCK}/__test/fail", json={"path": "/v2/payments", "status": 429, "count": 50, "retry_after": 1})
    r = live_sync.check_once()
    assert "failed" in r and live_sync.state["backoff_until"] is not None
    assert live_sync.check_once().startswith("waiting")                  # does not hammer Square
    fresh.STATE["fail"].clear()
    later = live_sync.state["backoff_until"] + timedelta(seconds=1)
    assert "0 failed" in live_sync.check_once(now=later)
    assert live_sync.state["backoff_until"] is None


def test_does_not_run_while_daily_collection_runs(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=7)
    sync._lock.acquire()
    try:
        assert live_sync.check_once().startswith("busy")
    finally:
        sync._lock.release()


def test_uae_midnight_starts_a_new_day_and_keeps_history(client, fresh):
    db.set_setting("one_timezone_for_all", "1")
    connect(client, "MLHARBOR01", backfill_days=7)        # Square says New York — we still use UAE days
    tz = live_sync._tz()
    today_mid = datetime.now(timezone.utc).astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    _pay("UAE-2358", today_mid - timedelta(minutes=1, seconds=30), 1000, loc="LNYC0001")   # 23:58:30 yesterday
    _pay("UAE-0001", today_mid + timedelta(minutes=1), 2000, loc="LNYC0001")               # 00:01 today
    assert sync.sync_all("t")[0]
    d = {r["payment_id"]: r["business_date"] for r in db.conn().execute(
        "SELECT payment_id, business_date FROM payments WHERE payment_id LIKE 'UAE-%'")}
    assert d["UAE-2358"] == (today_mid - timedelta(days=1)).date().isoformat()
    assert d["UAE-0001"] == today_mid.date().isoformat()
    assert {s["tz_used"] for s in db.conn().execute("SELECT tz_used FROM shops")} == {"Asia/Dubai"}


def test_final_collection_at_2359_uae(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=7)
    db.set_setting("schedule", '{"0":"23:59","1":"23:59","2":"23:59","3":"23:59","4":"23:59","5":"23:59","6":"23:59"}')
    tz = live_sync._tz()
    day = datetime(2026, 11, 4, 23, 58, tzinfo=tz)
    db.set_setting("last_scheduled_run", "")
    assert scheduler.tick(day) == "idle"
    assert scheduler.tick(day.replace(minute=59)) == "ran"
    assert scheduler.tick(day.replace(minute=59, second=40)) == "idle"       # only once per day
    assert scheduler.tick(day + timedelta(days=1, minutes=1)) == "ran"


def test_test_shop_hidden_by_default_but_kept(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=7)
    c = db.conn()
    c.execute("UPDATE shops SET display_name='test', in_reports=1 WHERE location_id='LDXB0006'")
    db.set_setting("test_shops_hidden", "")
    db.init()                                                   # the one-time upgrade step
    hid = c.execute("SELECT id, in_reports FROM shops WHERE location_id='LDXB0006'").fetchone()
    assert hid["in_reports"] == 0
    assert all(r["shop"] != "test" for r in reports.daily_rows())
    assert reports.daily_rows(shop_id=hid["id"])                 # history still there
    assert c.execute("SELECT COUNT(*) FROM payments WHERE location_id='LDXB0006'").fetchone()[0] > 0
    # A live Excel link that still lists the test shop leaves it out
    all_ids = [r["id"] for r in c.execute("SELECT id FROM shops")]
    token = live.create("t", all_ids, "day", "today", False)
    html = flask_app.test_client().get(f"/l/{token}.html").get_data(as_text=True)
    assert "test" not in html and "Al Noor - Dubai Marina" in html
    # You can switch it back on, and the choice survives restarts
    c.execute("UPDATE shops SET in_reports=1 WHERE id=?", (hid["id"],))
    db.init()
    assert c.execute("SELECT in_reports FROM shops WHERE id=?", (hid["id"],)).fetchone()[0] == 1


def test_healthz_reports_live_status_without_secrets(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=7)
    _reset_live()
    live_sync.check_once()
    j = flask_app.test_client().get("/healthz").get_json()
    assert j["ok"] and j["live_sales_check"]["last_ok_uae"] and "shops_ok" not in j["live_sales_check"]
    from app import live_sync as _ls
    assert _ls.status()["message"] == "2 shop(s) up to date"          # the logged-in user's own shops
    assert "token" not in str(j).lower()


def test_new_database_defaults_to_uae_time_and_minute_check():
    assert db.DEFAULT_SETTINGS["one_timezone_for_all"] == "1"
    assert db.DEFAULT_SETTINGS["sync_timezone"] == "Asia/Dubai"
    assert db.DEFAULT_SETTINGS["live_sync_enabled"] == "1"


def test_hidden_shop_is_left_out_of_normal_pages_but_can_be_chosen_and_restored(client, fresh):
    """Hiding a shop keeps its data; pages leave it out by default but still let you pick or restore it."""
    import re
    connect(client, "MLDUBAI004", backfill_days=7)
    c = db.conn()
    hid = c.execute("SELECT * FROM shops WHERE location_id='LDXB0006'").fetchone()
    before = c.execute("SELECT COUNT(*) FROM payments WHERE location_id='LDXB0006'").fetchone()[0]
    r = client.post(f"/shops/{hid['id']}", data={"csrf": csrf(client), "display_name": hid["display_name"],
                                                 "closing_time": "", "tz_override": "", "in_reports_sent": "1"})
    assert r.status_code == 302 and c.execute("SELECT in_reports FROM shops WHERE id=?", (hid["id"],)).fetchone()[0] == 0
    name = hid["display_name"]
    # Dashboard: no card for it, but it can still be chosen from the "Hidden shops" group
    dash = client.get("/").get_data(as_text=True)
    assert f'id="shop{hid["id"]}"' not in dash
    assert '<optgroup label="Hidden shops">' in dash and f"{name} (hidden)" in dash
    chosen = client.get(f"/?shop={hid['id']}").get_data(as_text=True)
    assert f'id="shop{hid["id"]}"' in chosen                       # deliberately chosen -> shown
    # Excel: one-time download lists it unticked; live link can't use it
    ex = client.get("/export").get_data(as_text=True)
    box = re.findall(rf'<input type="checkbox" name="shop" value="{hid["id"]}"[^>]*>', ex)
    assert len(box) == 2 and "checked" not in box[0] and "disabled" in box[1]
    # Team: offered, marked hidden, not ticked
    team = client.get("/team").get_data(as_text=True)
    assert re.search(rf'value="{hid["id"]}" > {re.escape(name)} <span class="tag">Hidden</span>', team)
    # Status marks it hidden; Square accounts page shows it unticked with a "Hidden" tag so it can be shown again
    assert '<span class="tag">Hidden</span>' in client.get("/status").get_data(as_text=True)
    acc = client.get("/accounts").get_data(as_text=True)
    box = re.search(rf'<input form="shop{hid["id"]}" type="checkbox" name="in_reports"[^>]*>', acc).group(0)
    assert "checked" not in box and '<span class="tag">Hidden</span>' in acc
    # Nothing was deleted, and restoring works
    assert c.execute("SELECT COUNT(*) FROM payments WHERE location_id='LDXB0006'").fetchone()[0] == before
    client.post(f"/shops/{hid['id']}", data={"csrf": csrf(client), "display_name": name, "closing_time": "",
                                             "tz_override": "", "in_reports_sent": "1", "in_reports": "1"})
    assert c.execute("SELECT in_reports FROM shops WHERE id=?", (hid["id"],)).fetchone()[0] == 1
    assert f'id="shop{hid["id"]}"' in client.get("/").get_data(as_text=True)


def test_all_shops_link_picks_up_shops_connected_later(client, fresh):
    """A live link made with every shop ticked also shows shops connected afterwards; a hand-picked one doesn't."""
    from datetime import date as _date
    connect(client, "MLDUBAI004", backfill_days=7)
    c = db.conn()
    shown = [r["id"] for r in db.my_shops("AND s.in_reports=1")]
    all_token = live.create("all", shown, "day", "this_month", False)
    some_token = live.create("one", shown[:1], "day", "this_month", False)
    connect(client, "MLHARBOR01", backfill_days=7)                  # a new Square account with new shops
    get = lambda t: flask_app.test_client().get(f"/l/{t}.html").get_data(as_text=True)
    assert "Harbor Coffee" in get(all_token)
    assert "Harbor Coffee" not in get(some_token)
    assert "All shops (new ones added automatically)" in client.get("/export").get_data(as_text=True)


def test_links_made_before_the_option_are_upgraded_once(client, fresh):
    import json
    connect(client, "MLDUBAI004", backfill_days=7)
    c = db.conn()
    shown = [r["id"] for r in db.my_shops("AND s.in_reports=1")]
    token = live.create("old", shown, "day", "this_month", False)
    old = json.loads(c.execute("SELECT config FROM live_links").fetchone()[0]); old.pop("all")
    c.execute("UPDATE live_links SET config=?", (json.dumps(old),))          # as stored before this change
    connect(client, "MLHARBOR01", backfill_days=7)
    c.execute("UPDATE accounts SET created_at='2999-01-01T00:00:00Z' WHERE merchant_id='MLHARBOR01'")  # connected later
    html = flask_app.test_client().get(f"/l/{token}.html").get_data(as_text=True)
    assert "Harbor Coffee" in html                                           # held every shop then -> all shops
    assert json.loads(c.execute("SELECT config FROM live_links").fetchone()[0])["all"] is True


def test_shop_order_is_used_by_dashboard_excel_and_live_sheet(client, fresh):
    """Moving a shop changes the column order everywhere; nothing else changes."""
    import io, re
    from openpyxl import load_workbook
    from tests.conftest import csrf
    connect(client, "MLDUBAI004", backfill_days=7)
    connect(client, "MLHARBOR01", backfill_days=7)
    shown = [r for r in db.my_shops("AND s.in_reports=1")]
    names = [s["display_name"] for s in shown]
    last = shown[-1]
    # move the last shown shop to the top, one step at a time
    for _ in range(len(db.my_shops())):
        client.post(f"/shops/{last['id']}/move", data={"csrf": csrf(client), "direction": "up"})
    order = [s["display_name"] for s in db.my_shops("AND s.in_reports=1")]
    assert order[0] == last["display_name"] and sorted(order) == sorted(names)
    # the Shop order list on the accounts page
    acc = client.get("/accounts").get_data(as_text=True)
    assert acc.index(last["display_name"]) < acc.index(names[0])
    # one-time Excel download: shop groups in the new order, whatever order the boxes were ticked in
    ids = [str(s["id"]) for s in shown]
    r = client.get("/export", query_string=[("download", "1"), ("period", "day"), ("from", "2000-01-01"),
                                            ("to", "2100-01-01")] + [("shop", i) for i in ids])
    ws = load_workbook(io.BytesIO(r.data)).active
    heads = [re.sub(r" \([A-Z]{3}\)$", "", ws.cell(row=4, column=c).value) for c in range(2, ws.max_column + 1, 3)]
    assert heads[:len(order)] == order and heads[-1] == "Total"
    # live sheet ("all shops") and the dashboard table
    token = live.create("t", ids, "day", "this_month", False)
    html = flask_app.test_client().get(f"/l/{token}.html").get_data(as_text=True)
    assert [html.index(n) for n in order] == sorted(html.index(n) for n in order)
    dash = client.get("/").get_data(as_text=True)
    pos = [dash.index(f'id="shop{s["id"]}"') for s in db.my_shops("AND s.in_reports=1")]
    assert pos == sorted(pos)
    # moving past the ends does nothing
    first = db.my_shops()[0]
    client.post(f"/shops/{first['id']}/move", data={"csrf": csrf(client), "direction": "up"})
    assert db.my_shops()[0]["id"] == first["id"]
