"""Comparing two periods on the Dashboard, and importing older sales from Square."""
from datetime import timedelta

from app import db, reports
from app.web import compare_range, today_local
from tests.conftest import connect, csrf, wait_idle
from datetime import date as _date
_nice = lambda d: _date.fromisoformat(d).strftime("%a %d %b %Y")


def test_compare_periods():
    # a whole month -> the whole previous month (any length)
    assert compare_range("prev", "2026-03-01", "2026-03-31") == ("2026-02-01", "2026-02-28")
    assert compare_range("prev", "2026-11-01", "2026-11-30") == ("2026-10-01", "2026-10-31")
    # any other span -> the same number of days just before
    assert compare_range("prev", "2026-11-10", "2026-11-16") == ("2026-11-03", "2026-11-09")
    # same dates last year, leap years handled
    assert compare_range("year", "2026-11-01", "2026-11-30") == ("2025-11-01", "2025-11-30")
    assert compare_range("year", "2025-02-01", "2025-02-28") == ("2024-02-01", "2024-02-29")
    assert compare_range("year", "2024-02-29", "2024-02-29") == ("2023-02-28", "2023-02-28")
    # custom, in either order; bad input -> no comparison
    assert compare_range("custom", "2026-11-01", "2026-11-30", "2026-06-30", "2026-06-01") == ("2026-06-01", "2026-06-30")
    assert compare_range("custom", "2026-11-01", "2026-11-30", "x", "") is None
    assert compare_range("", "2026-11-01", "2026-11-30") is None
    # a period still running is compared up to the same day
    from datetime import date
    assert compare_range("prev", "2026-11-01", "2026-11-30", today=date(2026, 11, 8)) == ("2026-10-01", "2026-10-08")
    assert compare_range("year", "2026-11-01", "2026-11-30", today=date(2026, 11, 8)) == ("2025-11-01", "2025-11-08")
    assert compare_range("prev", "2026-03-01", "2026-03-31", today=date(2026, 3, 30)) == ("2026-02-01", "2026-02-28")
    assert compare_range("prev", "2026-11-01", "2026-11-30", today=date(2026, 12, 5)) == ("2026-10-01", "2026-10-31")


def test_dashboard_shows_the_change_against_the_compared_period(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=90)
    t = today_local()
    a, b = (t - timedelta(days=13)).isoformat(), t.isoformat()
    page = client.get(f"/?from={a}&to={b}&compare=prev").get_data(as_text=True)
    ca, cb = compare_range("prev", a, b)
    now = reports.totals_by_currency(reports.daily_rows(date_from=a, date_to=b))["AED"]["cash_card"]
    was = reports.totals_by_currency(reports.daily_rows(date_from=ca, date_to=cb))["AED"]["cash_card"]
    pct = (float(now) - float(was)) / float(was) * 100
    assert f"This period vs <strong>{_nice(ca)} – {_nice(cb)}</strong>" in page and f"{pct:+.1f}%" in page
    assert ("▲" if now > was else "▼") in page
    assert "Compared period" in page and "Change" in page                 # per-shop columns
    plain = client.get(f"/?from={a}&to={b}").get_data(as_text=True)
    assert "This period vs" not in plain and "Compared period" not in plain
    assert 'class="cmpline"' in page and 'class="cmpline"' not in plain              # chart line only when comparing


def test_import_older_sales_fills_the_gap_and_says_so_until_then(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=7)
    acc = db.conn().execute("SELECT * FROM accounts").fetchone()
    t = today_local()
    old_a, old_b = (t - timedelta(days=40)).isoformat(), (t - timedelta(days=20)).isoformat()
    page = client.get(f"/?from={old_a}&to={old_b}").get_data(as_text=True)
    assert "Sales are only stored from these dates" in page and "Import older sales" in page
    assert not reports.daily_rows(date_from=old_a, date_to=old_b)
    recent = sorted((r["date"], r["shop_id"], r["cash_card"]) for r in reports.daily_rows(date_from=(t - timedelta(days=5)).isoformat()))
    r = client.post(f"/accounts/{acc['id']}/import-older", data={"csrf": csrf(client), "days": "90"})
    assert r.status_code == 302
    wait_idle()
    assert reports.daily_rows(date_from=old_a, date_to=old_b)                           # older days now there
    again = sorted((r["date"], r["shop_id"], r["cash_card"]) for r in reports.daily_rows(date_from=(t - timedelta(days=5)).isoformat()))
    assert again == recent                                                               # recent days not doubled
    page = client.get(f"/?from={old_a}&to={old_b}").get_data(as_text=True)
    assert "Sales are only stored from these dates" not in page
    # asking for a shorter period than already stored changes nothing
    before = db.conn().execute("SELECT history_start FROM accounts").fetchone()[0]
    client.post(f"/accounts/{acc['id']}/import-older", data={"csrf": csrf(client), "days": "180"})
    wait_idle()
    client.post(f"/accounts/{acc['id']}/import-older", data={"csrf": csrf(client), "days": "180"})
    assert db.conn().execute("SELECT history_start FROM accounts").fetchone()[0] <= before
    # owners only
    assert client.post(f"/accounts/{acc['id']}/import-older", data={"days": "365"}).status_code == 400   # no CSRF


def test_period_buttons_and_compare_buttons_keep_the_other_choices(client, fresh):
    connect(client, "MLDUBAI004", backfill_days=30)
    shop = db.my_shops()[0]["id"]
    page = client.get(f"/?shop={shop}&compare=year").get_data(as_text=True)
    import re, html
    links = {html.unescape(m.group(2)): html.unescape(m.group(1))
             for m in re.finditer(r'<a class="chip" href="([^"]+)"[^>]*>([^<]+)</a>', page)}
    assert f"shop={shop}" in links["Last month"] and "compare=year" in links["Last month"]   # period keeps shop + compare
    assert "compare=" not in links["Off"] and f"shop={shop}" in links["Off"]                # compare off keeps shop
    assert '<a class="chip" href="' in page and 'aria-current="true">This month<' in page    # default period marked
    assert 'aria-current="true">Same period last year<' in page
    custom = client.get("/?p=custom&from=2026-01-01&to=2026-01-31&compare=custom").get_data(as_text=True)
    assert 'name="cfrom"' in custom and 'name="from" value="2026-01-01"' in custom          # two separate, labelled forms
    assert custom.count("<form class=\"fcustom\"") == 2


def test_import_all_accounts_with_progress_from_waiting_to_completed(client, fresh):
    from app import sync
    connect(client, "MLDUBAI004", backfill_days=7)
    connect(client, "MLHARBOR01", backfill_days=7)
    accs = [dict(r) for r in db.conn().execute("SELECT id, history_start FROM accounts")]
    seen = {"importing": set(), "pieces": 0}
    real = sync._sync_shop
    def watch(account, shop, token, windows=None, light=False, on_window=None):
        def hook(n):
            seen["pieces"] += n
            seen["importing"].add(sync.progress_of(account["id"])["state"])
            # older days must not show while the import is still running
            assert db.conn().execute("SELECT history_start FROM accounts WHERE id=?", (account["id"],)).fetchone()[0] \
                == [a for a in accs if a["id"] == account["id"]][0]["history_start"]
            if on_window:
                on_window(n)
        return real(account, shop, token, windows, light, hook if on_window else None)
    sync._sync_shop = watch
    try:
        r = client.post("/accounts/import-older-all", data={"csrf": csrf(client), "days": "90"})
        assert r.status_code == 302 and r.headers["Location"].endswith("#imports")
        wait_idle()
    finally:
        sync._sync_shop = real
    assert seen["importing"] == {"importing"} and seen["pieces"] > 6           # downloaded and saved piece by piece
    j = client.get("/accounts/import-progress.json").get_json()
    assert j["running"] is False
    assert {v["state"] for v in j["accounts"].values()} == {"done"} and all(v["pct"] == 100 for v in j["accounts"].values())
    t = today_local()
    for a in accs:                                                            # stored-from moved back only now
        new = db.conn().execute("SELECT history_start FROM accounts WHERE id=?", (a["id"],)).fetchone()[0]
        assert new < a["history_start"] and new <= (t - timedelta(days=89)).isoformat()
    page = client.get("/accounts").get_data(as_text=True)
    assert page.count('<span class="st ok">Completed</span>') == 2 and "data-import-poll" not in page
    # nothing left to do: a friendly message, no job
    r = client.post("/accounts/import-older-all", data={"csrf": csrf(client), "days": "90"}, follow_redirects=True)
    assert "already have sales stored" in r.get_data(as_text=True)


def test_import_page_polls_while_waiting(client, fresh):
    from app import sync
    connect(client, "MLDUBAI004", backfill_days=7)
    acc = db.conn().execute("SELECT id FROM accounts").fetchone()[0]
    sync.set_progress(acc, state="queued", done=0, total=0, since="2024-11-08")
    page = client.get("/accounts").get_data(as_text=True)
    assert "data-import-poll" in page and "Waiting to start" in page
    sync.set_progress(acc, state="importing", done=5, total=20)
    j = client.get("/accounts/import-progress.json").get_json()["accounts"][str(acc)]
    assert j["state"] == "importing" and j["pct"] == 25
    assert flask_app_get("/accounts/import-progress.json") in (302, 401, 403)   # owners only


def flask_app_get(path):
    from app.web import app
    return app.test_client().get(path).status_code


def test_restart_during_an_import_keeps_the_dashboard_honest_and_it_can_be_restarted(client, fresh):
    from app import sync
    connect(client, "MLDUBAI004", backfill_days=30)
    c = db.conn()
    acc = c.execute("SELECT * FROM accounts").fetchone()
    stored = c.execute("SELECT MIN(business_date) FROM payments WHERE status='COMPLETED'").fetchone()[0]
    # what the previous version left behind: date moved back, import unfinished, run "running"
    c.execute("UPDATE accounts SET history_start='2024-11-08', backfill_days=730, backfill_done=0")
    c.execute("INSERT INTO sync_runs(trigger, started_at, status, user_id) VALUES ('import', '2026-11-08T18:04:10Z', 'running', ?)",
              (acc["user_id"],))
    sync.repair_after_restart()
    assert c.execute("SELECT history_start FROM accounts").fetchone()[0] == stored
    run = c.execute("SELECT status, finished_at, message FROM sync_runs ORDER BY id DESC").fetchone()
    assert run["status"] == "error" and run["finished_at"] and "restarted" in run["message"]
    page = client.get("/?p=custom&from=2024-12-01&to=2024-12-31").get_data(as_text=True)
    assert "Sales are only stored from these dates" in page                   # says so, instead of a silent 0
    # pressing the button again picks the unfinished import up
    r = client.post("/accounts/import-older-all", data={"csrf": csrf(client), "days": "730"}, follow_redirects=True)
    assert "Importing sales from" in r.get_data(as_text=True) and "already have" not in r.get_data(as_text=True)
    wait_idle()
    a = c.execute("SELECT history_start, backfill_done FROM accounts").fetchone()
    assert a["backfill_done"] == 1 and a["history_start"] < stored
