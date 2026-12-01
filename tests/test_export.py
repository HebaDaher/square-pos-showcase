"""Custom Excel export (owner's layout): shops side by side, Cash / Card / Total, Total group and Total row."""
import io
from datetime import date, timedelta
from decimal import Decimal

import pytest
from openpyxl import load_workbook

from app import db, export, reports
from tests.conftest import connect, csrf

H2 = 5          # second header row; data starts on row 6


def setup_shops(client):
    connect(client, "MLDUBAI004", backfill_days=90)
    db.set_setting("card_other_names", "Visa, Mastercard")
    from app import sync
    sync.reclassify_other_payments()
    ids = [r["id"] for r in db.conn().execute("SELECT id FROM shops ORDER BY location_id")]
    return ids


def sheet(data):
    return load_workbook(io.BytesIO(data)).active


def table(ws):
    """{label: [values...]} plus header names."""
    groups = [ws.cell(row=4, column=c).value for c in range(2, ws.max_column + 1, 3)]
    rows = {}
    for r in range(H2 + 1, ws.max_row + 1):
        rows[ws.cell(row=r, column=1).value] = [ws.cell(row=r, column=c).value for c in range(2, ws.max_column + 1)]
    return groups, rows


def expected_daily(shop_id, d):
    rs = [r for r in reports.daily_rows(shop_id=shop_id, date_from=d, date_to=d)]
    cash = sum((r["cash"] for r in rs), Decimal(0)); card = sum((r["card"] for r in rs), Decimal(0))
    return float(cash), float(card)


def test_daily_two_shops_matches_layout_and_numbers(client, fresh):
    a, b = setup_shops(client)
    today = date.today()
    d_from, d_to = today - timedelta(days=12), today - timedelta(days=3)
    data, name = export.build([a, b], "day", d_from.isoformat(), d_to.isoformat())
    assert name.startswith("Square Point of Sale (POS) - Daily")
    ws = sheet(data)
    groups, rows = table(ws)
    shop_names = [db.conn().execute("SELECT display_name FROM shops WHERE id=?", (i,)).fetchone()[0] for i in (a, b)]
    assert groups == shop_names + ["Total"]
    assert [ws.cell(row=5, column=c).value for c in range(2, 5)] == ["Cash Payment", "Card Payment", "Total Payment"]
    assert len(rows) == 10 + 1                                     # every day listed + Total row
    tot = [0.0] * 9
    for i in range(10):
        d = d_from + timedelta(days=i)
        v = rows[d.strftime("%a %d %b %Y")]
        ca, cra = expected_daily(a, d.isoformat()); cb, crb = expected_daily(b, d.isoformat())
        assert v[0] == pytest.approx(ca) and v[1] == pytest.approx(cra) and v[2] == pytest.approx(ca + cra)
        assert v[3] == pytest.approx(cb) and v[4] == pytest.approx(crb)
        assert v[6] == pytest.approx(ca + cb) and v[7] == pytest.approx(cra + crb) and v[8] == pytest.approx(ca + cb + cra + crb)
        tot = [x + y for x, y in zip(tot, v)]
    assert rows["Total"] == pytest.approx(tot)
    assert rows["Total"][1] > 0                                   # Visa counted as card


@pytest.mark.parametrize("period", ["week", "month", "year"])
def test_grouped_periods_add_up_to_daily(client, fresh, period):
    a, b = setup_shops(client)
    today = date.today()
    f, t = (today - timedelta(days=60)).isoformat(), (today - timedelta(days=1)).isoformat()
    daily = table(sheet(export.build([a, b], "day", f, t)[0]))[1]["Total"]
    grouped = table(sheet(export.build([a, b], period, f, t)[0]))[1]["Total"]
    assert grouped == pytest.approx(daily)


def test_specific_months_only(client, fresh):
    a, b = setup_shops(client)
    months = sorted(export.available_months())
    pick = [months[0], months[2]]                                  # two non-adjacent months
    ws = sheet(export.build([a], "day", None, None, pick)[0])
    _, rows = table(ws)
    labels = [k for k in rows if k != "Total"]
    assert labels
    from datetime import datetime
    assert {datetime.strptime(k, "%a %d %b %Y").strftime("%Y-%m") for k in labels} == set(pick)
    exp = sum(float(r["cash"]) for r in reports.daily_rows(shop_id=a) if r["date"][:7] in pick)
    assert rows["Total"][0] == pytest.approx(exp)


def test_mixed_currencies_are_never_added(client, fresh):
    a, b = setup_shops(client)
    connect(client, "MLTHAMES02", backfill_days=30)
    gbp = db.conn().execute("SELECT id FROM shops WHERE location_id='LCAM0003'").fetchone()[0]
    groups, rows = table(sheet(export.build([a, gbp], "month")[0]))
    assert "Total (AED)" in groups and "Total (GBP)" in groups and "Total" not in groups


def test_after_refunds_option(client, fresh):
    a, b = setup_shops(client)
    before = table(sheet(export.build([a, b], "year")[0]))[1]["Total"]
    after = table(sheet(export.build([a, b], "year", after_refunds=True)[0]))[1]["Total"]
    refunds = sum(float(r["ref_cash"] + r["ref_card"]) for r in reports.daily_rows() if r["shop_id"] in (a, b))
    assert before[-1] - after[-1] == pytest.approx(refunds)


def test_export_page_and_download(client, fresh):
    a, b = setup_shops(client)
    page = client.get("/export").get_data(as_text=True)
    assert "Cash Payment" in page and 'name="month"' in page and 'name="shop"' in page
    r = client.get(f"/export?download=1&shop={a}&shop={b}&period=week&from=2026-10-01&to=2026-10-31&refunds=before")
    assert r.status_code == 200 and r.data[:2] == b"PK"
    assert "Weekly" in r.headers["Content-Disposition"]
    r = client.get("/export?download=1&period=day", follow_redirects=True)
    assert "at least one shop" in r.get_data(as_text=True)
