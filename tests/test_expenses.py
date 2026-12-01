"""Expense management: roles and branch access, the review workflow, shared expenses,
protected history, receipts, reports/Excel, alerts, the off switch, and database upgrade/restore."""
import io
import re
import sqlite3

import pytest
from openpyxl import load_workbook

from app import alerts, auth, backup, config, db, expenses as ex, mailer, receipts
from app.web import app as flask_app
from tests.conftest import csrf, make_user

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
PDF2 = b"%PDF-1.4\n% corrected invoice\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@pytest.fixture
def on(fresh, monkeypatch):
    monkeypatch.setattr(config, "EXPENSES_ENABLED", True)
    alerts.reset()
    yield fresh


@pytest.fixture
def group(on):
    """An owner with one company and three branches (A, B, C)."""
    owner, ouid = make_user("owner@example.com")
    ex.ensure_defaults(ouid)
    cid = ex.add_company(ouid, "Example Trading")
    b = {n: ex.add_branch(ouid, cid, f"Branch {n}") for n in "ABC"}
    cats = {c["name"]: c["id"] for c in ex.categories(ouid)}
    return {"owner": owner, "ws": ouid, "company": cid, "b": b, "cats": cats}


def member(G, email, role, branches, payroll=False):
    """Invites someone for expenses only (through the People page) and logs them in."""
    o = G["owner"]
    data = {"csrf": csrf(o), "what": "invite", "email": email, "role": role, "branch": [str(G["b"][x]) for x in branches]}
    if payroll:
        data["payroll"] = "1"
    r = o.post("/expenses/people", data=data)
    assert r.status_code == 302
    token = re.search(r"/verify/([A-Za-z0-9_-]+)", [t for to, s, t in mailer.OUTBOX if to == email][-1]).group(1)
    m = flask_app.test_client()
    m.get(f"/verify/{token}")
    m.post(f"/verify/{token}", data={"csrf": csrf(m), "password": "member-pass-1", "password2": "member-pass-1"})
    assert m.post("/login", data={"csrf": csrf(m), "email": email, "password": "member-pass-1"}).status_code == 302
    m.uid = auth.user_by_email(email)["id"]
    return m


_n = [0]


def form(G, branches, amount="250.00", submit=True, receipt=PDF, token=None, category="Supplies", supplier=None, **extra):
    _n[0] += 1
    d = {"submit_token": token or ex.new_submit_token(), "expense_date": "2026-11-10", "company_id": str(G["company"]),
         "category_id": str(G["cats"][category]), "amount": amount, "supplier": supplier or f"Supplier {_n[0]}",
         "payment_method": "cash", "funded_by": "company", "description": "Shelf brackets",
         "branch": [str(G["b"][x]) for x in branches], "action": "submit" if submit else "draft"}
    d.update(extra)
    if receipt is not None:          # each upload is a different file unless the test says otherwise
        d["receipt"] = (io.BytesIO(receipt if receipt in (PDF2, PNG) or extra.get("same_file") else receipt + f"%{_n[0]}".encode()),
                        "invoice.pdf")
    return d


def post_expense(client, G, branches, **kw):
    data = form(G, branches, **kw)
    data["csrf"] = csrf(client)
    return client.post("/expenses/new", data=data, content_type="multipart/form-data")


def last(G):
    return db.conn().execute("SELECT * FROM expenses WHERE workspace_id=? ORDER BY id DESC LIMIT 1", (G["ws"],)).fetchone()


def decide(client, eid, decision, reason=""):
    return client.post(f"/expenses/{eid}/decide", data={"csrf": csrf(client), "decision": decision, "reason": reason})


# ---- the first complete workflow ---------------------------------------------------------------
def test_submit_return_resubmit_same_reference_then_approve(group):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    acc = member(G, "accountant@example.com", "accountant", "AB")
    assert post_expense(mgr, G, "A").status_code == 302
    e = last(G)
    assert e["status"] == "pending" and re.fullmatch(r"EXP-2026-\d{5}", e["ref"])
    assert e["reviewer_id"] == acc.uid                       # an accountant, not the submitter
    assert e["ref"] in acc.get("/expenses/").get_data(as_text=True)      # in the accountant's review list
    # returning needs a reason
    decide(acc, e["id"], "return", "")
    assert last(G)["status"] == "pending"
    decide(acc, e["id"], "return", "The invoice is for a different branch")
    assert last(G)["status"] == "needs_correction"
    assert e["ref"] in mgr.get("/expenses/").get_data(as_text=True)      # in the manager's returned list
    # the manager corrects the amount and the receipt and sends it again
    data = form(G, "A", amount="275.50", receipt=PDF2, change_note="Right invoice attached")
    data.pop("submit_token"); data["csrf"] = csrf(mgr)
    assert mgr.post(f"/expenses/{e['id']}/edit", data=data, content_type="multipart/form-data").status_code == 302
    e2 = last(G)
    assert e2["id"] == e["id"] and e2["ref"] == e["ref"] and e2["status"] == "pending" and e2["amount_fils"] == 27550
    # the reviewer sees the original comment, the change and both receipts (the corrected one last)
    page = acc.get(f"/expenses/{e['id']}").get_data(as_text=True)
    assert "The invoice is for a different branch" in page and "Right invoice attached" in page
    files = ex.receipts_of(e["id"])
    assert [f["version"] for f in files] == [1, 2]
    assert acc.get(f"/expenses/{e['id']}/receipt/{files[0]['id']}").data.startswith(PDF)
    assert acc.get(f"/expenses/{e['id']}/receipt/{files[1]['id']}").data == PDF2
    decide(acc, e["id"], "approve")
    assert last(G)["status"] == "approved"
    actions = [h["action"] for h in ex.history(e["id"])]
    assert actions == ["created", "submitted", "returned", "corrected", "resubmitted", "receipt_opened", "receipt_opened",
                       "approved"]                     # opening a receipt is recorded too
    who = {h["action"]: h["email"] for h in ex.history(e["id"])}
    assert who["approved"] == "accountant@example.com" and who["created"] == "manager@example.com"
    # the owner sees it in the approved totals
    rep = G["owner"].get("/expenses/reports?from=2026-11-01&to=2026-11-30").get_data(as_text=True)
    assert "AED 275.50" in rep
    assert ex.verify_history(G["ws"]) == (True, None)


def test_reject_needs_reason_and_is_final(group):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    acc = member(G, "accountant@example.com", "accountant", "A")
    post_expense(mgr, G, "A")
    e = last(G)
    decide(acc, e["id"], "reject", "")
    assert last(G)["status"] == "pending"
    decide(acc, e["id"], "reject", "Personal purchase")
    assert last(G)["status"] == "rejected"
    data = form(G, "A"); data.pop("submit_token"); data["csrf"] = csrf(mgr)
    mgr.post(f"/expenses/{e['id']}/edit", data=data, content_type="multipart/form-data")
    assert last(G)["amount_fils"] == 25000 and last(G)["status"] == "rejected"


def test_nobody_approves_their_own_expense(group):
    G = group
    acc = member(G, "accountant@example.com", "accountant", "AB")
    acc2 = member(G, "accountant2@example.com", "accountant", "A")
    # an accountant's own expense goes to another reviewer, and they can't approve it themselves
    post_expense(acc, G, "A")
    e = last(G)
    assert e["reviewer_id"] == acc2.uid
    assert decide(acc, e["id"], "approve").status_code == 403
    assert last(G)["status"] == "pending"
    decide(acc2, e["id"], "approve")
    assert last(G)["status"] == "approved"
    # the owner's own expense goes to an accountant; the owner can't approve it
    post_expense(G["owner"], G, "B")
    e = last(G)
    assert e["reviewer_id"] == acc.uid
    assert decide(G["owner"], e["id"], "approve").status_code == 403
    assert last(G)["status"] == "pending"


def test_no_receipt_exception_only_owner_approves(group):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    acc = member(G, "accountant@example.com", "accountant", "A")
    r = post_expense(mgr, G, "A", receipt=None)
    assert r.status_code == 400 and b"Attach the invoice" in r.data and last(G) is None   # can't submit without a receipt
    post_expense(mgr, G, "A", receipt=None, no_receipt="1", exception_reason="Taxi, no receipt given")
    e = last(G)
    assert e["status"] == "pending"
    assert decide(acc, e["id"], "approve").status_code == 403
    decide(G["owner"], e["id"], "approve")
    assert last(G)["status"] == "approved"
    assert ex.history(e["id"])[-1]["detail"].find('"exception": true') >= 0


def test_sending_the_same_form_twice_makes_one_expense(group):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    acc = member(G, "accountant@example.com", "accountant", "A")      # the assigned reviewer decides
    token = ex.new_submit_token()
    for _ in range(3):
        post_expense(mgr, G, "A", token=token)
    assert db.conn().execute("SELECT COUNT(*) FROM expenses WHERE workspace_id=?", (G["ws"],)).fetchone()[0] == 1
    e = last(G)
    assert len(ex.receipts_of(e["id"])) == 1
    decide(acc, e["id"], "approve"); decide(acc, e["id"], "approve")         # double click
    assert [h["action"] for h in ex.history(e["id"])].count("approved") == 1


# ---- access: branches, direct links, receipts, exports, sales, payroll ----------------------
def test_branch_manager_only_reaches_their_branch(group):
    G = group
    mgr_a = member(G, "a@example.com", "manager", "A")
    mgr_b = member(G, "b@example.com", "manager", "B")
    post_expense(mgr_b, G, "B")
    eb = last(G)
    rid = ex.receipts_of(eb["id"])[0]["id"]
    assert mgr_a.get(f"/expenses/{eb['id']}").status_code == 403                    # direct link
    assert mgr_a.get(f"/expenses/{eb['id']}/receipt/{rid}").status_code == 403      # receipt
    assert eb["ref"] not in mgr_a.get("/expenses/all").get_data(as_text=True)
    assert post_expense(mgr_a, G, "B").status_code == 403                           # entering for B
    assert post_expense(mgr_a, G, "AB").status_code == 403
    assert last(G)["id"] == eb["id"]
    assert mgr_a.get("/expenses/reports").status_code == 403                        # reports and exports
    assert mgr_a.get("/expenses/reports.xlsx").status_code == 403
    for path in ("/expenses/setup", "/expenses/people", "/expenses/history"):
        assert mgr_a.get(path).status_code == 403, path
    assert decide(mgr_a, eb["id"], "approve").status_code == 403
    assert mgr_b.get(f"/expenses/{eb['id']}").status_code == 200
    # refusals are recorded in the protected history
    denied = ex.search_history(G["ws"], action="access_denied")
    assert denied and all(d["email"] == "a@example.com" and d["outcome"] == "denied" for d in denied)


def test_staff_see_only_their_own_submissions(group):
    G = group
    staff = member(G, "staff@example.com", "staff", "A")
    mgr = member(G, "manager@example.com", "manager", "A")
    post_expense(mgr, G, "A")
    em = last(G)
    post_expense(staff, G, "A")
    es = last(G)
    assert staff.get(f"/expenses/{em['id']}").status_code == 403
    assert staff.get(f"/expenses/{es['id']}").status_code == 200
    assert mgr.get(f"/expenses/{es['id']}").status_code == 200        # the branch manager sees the branch


def test_expense_only_users_cannot_open_sales_or_payroll(group):
    G = group
    acc = member(G, "accountant@example.com", "accountant", "AB")
    mgr = member(G, "manager@example.com", "manager", "A")
    assert acc.get("/").status_code == 302 and "/expenses" in acc.get("/").headers["Location"]
    for path in ("/download", "/export", "/export?download=1&period=day", "/review", "/status.json"):
        assert acc.get(path).status_code == 403, path
    assert "Dashboard" not in acc.get("/expenses/").get_data(as_text=True).split("<main")[0]
    # a payroll expense entered by the owner (with a payroll reviewer) is hidden from others
    pay = member(G, "payroll@example.com", "accountant", "AB", payroll=True)
    post_expense(G["owner"], G, "A", category="Salaries and wages", amount="9000")
    e = last(G)
    assert e["reviewer_id"] == pay.uid
    rid = ex.receipts_of(e["id"])[0]["id"]
    for c in (acc, mgr):
        assert c.get(f"/expenses/{e['id']}").status_code == 403
        assert c.get(f"/expenses/{e['id']}/receipt/{rid}").status_code == 403
    decide(pay, e["id"], "approve")
    q = "from=2026-11-01&to=2026-11-30"
    assert "9,000.00" not in acc.get(f"/expenses/reports?{q}").get_data(as_text=True)
    wb = load_workbook(io.BytesIO(acc.get(f"/expenses/reports.xlsx?{q}").data))
    assert wb["Summary"]["B3"].value == 0
    assert "9,000.00" in G["owner"].get(f"/expenses/reports?{q}").get_data(as_text=True)
    # a manager can't even choose the payroll category
    assert post_expense(mgr, G, "A", category="Salaries and wages").status_code == 403


# ---- shared expenses ---------------------------------------------------------------------------
def test_split_rules_in_fils():
    assert ex.split(900000, [1, 2, 3]) == [(1, 300000, None), (2, 300000, None), (3, 300000, None)]
    assert [s for _, s, _ in ex.split(10000, [1, 2, 3])] == [3334, 3333, 3333]          # 100.00 / 3
    assert [s for _, s, _ in ex.split(2, [1, 2, 3])] == [1, 1, 0]
    assert [s for _, s, _ in ex.split(1001, [5, 6])] == [501, 500]                    # one fils left over
    assert [s for _, s, _ in ex.split(10000, [1, 2, 3], "percent", {1: 3333, 2: 3333, 3: 3334})] == [3333, 3333, 3334]
    # 999.99 at 50/25/25 -> 49999 / 24999 / 24999 rounded down; the 2 fils left go one each to the first branches
    assert [s for _, s, _ in ex.split(99999, [1, 2, 3], "percent", {1: 5000, 2: 2500, 3: 2500})] == [50000, 25000, 24999]
    with pytest.raises(ex.ExpenseError, match="100%"):
        ex.split(10000, [1, 2], "percent", {1: 5000, 2: 4999})
    with pytest.raises(ex.ExpenseError, match="not the invoice total"):
        ex.split(10000, [1, 2], "fixed", {1: 5000, 2: 4999})
    assert ex.parse_fils("1,250.50") == 125050
    with pytest.raises(ex.ExpenseError):
        ex.parse_fils("10.005")


def test_shared_expense_counts_once_and_subsets_show_their_share(group):
    G = group
    acc = member(G, "accountant@example.com", "accountant", "ABC")
    post_expense(G["owner"], G, "ABC", amount="9000")
    e = last(G)
    decide(acc, e["id"], "approve")
    assert [a["amount_fils"] for a in ex.allocations(e["id"])] == [300000] * 3
    owner = auth.get_user(G["ws"])
    b = G["b"]
    assert ex.report(owner, "2026-11-01", "2026-11-30")["total"] == 900000                       # all: once
    assert ex.report(owner, "2026-11-01", "2026-11-30", [b["A"], b["B"]])["total"] == 600000     # two branches
    assert ex.report(owner, "2026-11-01", "2026-11-30", [b["C"]])["total"] == 300000
    assert ex.report(owner, "2026-11-01", "2026-11-30", company_ids=[G["company"]])["total"] == 900000
    # a remainder of one fils: 100.01 split equally between two branches
    post_expense(G["owner"], G, "AB", amount="100.01")
    e2 = last(G)
    decide(acc, e2["id"], "approve")
    assert [a["amount_fils"] for a in ex.allocations(e2["id"])] == [5001, 5000]
    assert ex.report(owner, "2026-11-01", "2026-11-30", [b["A"]])["total"] == 300000 + 5001
    # custom percentages that don't add up are refused
    r = post_expense(G["owner"], G, "AB", amount="100", split_method="percent",
                     **{f"share_{b['A']}": "60", f"share_{b['B']}": "30"})
    assert r.status_code == 400 and b"not 100%" in r.data
    # the Excel file matches the screen
    q = f"from=2026-11-01&to=2026-11-30&branch={b['A']}&branch={b['B']}"
    page = G["owner"].get(f"/expenses/reports?{q}").get_data(as_text=True)
    total = ex.report(owner, "2026-11-01", "2026-11-30", [b["A"], b["B"]])["total"]
    assert f"AED {ex.fmt(total)}" in page
    wb = load_workbook(io.BytesIO(G["owner"].get(f"/expenses/reports.xlsx?{q}").data))
    assert round(wb["Summary"]["B3"].value * 100) == total
    assert round(sum(r[2] for r in wb["By branch"].iter_rows(min_row=2, values_only=True)) * 100) == total
    assert round(sum(r[8] for r in wb["Transactions"].iter_rows(min_row=2, values_only=True)) * 100) == total
    assert ex.search_history(G["ws"], action="exported")


def test_report_periods_and_previous_period(group):
    G = group
    acc = member(G, "accountant@example.com", "accountant", "A")
    for d, amt in (("2026-10-15", "100"), ("2026-11-02", "50"), ("2026-11-03", "25")):
        post_expense(G["owner"], G, "A", amount=amt, expense_date=d)
        decide(acc, last(G)["id"], "approve")
    owner = auth.get_user(G["ws"])
    rep = ex.report(owner, "2026-11-01", "2026-11-30", group="day")
    assert rep["total"] == 7500 and rep["previous"] == 10000 and rep["by_period"] == {"2026-11-02": 5000, "2026-11-03": 2500}
    assert ex.report(owner, "2026-01-01", "2026-12-31", group="month")["by_period"] == {"2026-10": 10000, "2026-11": 7500}
    assert ex.report(owner, "2026-11-01", "2026-11-30", group="week")["by_period"] == {"2026-11-02": 7500}
    # the report page draws the columns chart (one column per period) and the period comparison
    page = G["owner"].get("/expenses/reports?from=2026-11-01&to=2026-11-30&group=day").get_data(as_text=True)
    assert page.count('class="viz-mark"') == 2 and "2026-11-02: AED 50.00" in page
    assert "This period vs previous period" in page and "AED 100.00" in page
    assert "<svg" not in G["owner"].get("/expenses/reports?from=2020-01-01&to=2020-01-31").get_data(as_text=True)
    # pending and rejected expenses are never in the totals
    post_expense(G["owner"], G, "A", amount="999")
    assert ex.report(owner, "2026-11-01", "2026-11-30")["total"] == 7500


# ---- protected records ----------------------------------------------------------------------------
def test_history_receipts_and_approved_expenses_cannot_be_changed(group):
    G = group
    acc = member(G, "accountant@example.com", "accountant", "A")
    post_expense(G["owner"], G, "A")
    e = last(G)
    decide(acc, e["id"], "approve")
    c = db.conn()
    for sql in ("UPDATE exp_events SET reason='x'", "DELETE FROM exp_events",
                "UPDATE exp_receipts SET filename='x'", "DELETE FROM exp_receipts",
                f"UPDATE expenses SET amount_fils=1 WHERE id={e['id']}", f"DELETE FROM expenses WHERE id={e['id']}",
                f"DELETE FROM exp_allocations WHERE expense_id={e['id']}"):
        with pytest.raises(sqlite3.DatabaseError):
            c.execute(sql)
    assert last(G)["amount_fils"] == 25000
    # if someone bypassed the database guard, the fingerprint chain shows it
    assert ex.verify_history(G["ws"]) == (True, None)
    c.execute("DROP TRIGGER exp_events_no_update")
    try:
        first = ex.history(e["id"])[0]["id"]
        c.execute("UPDATE exp_events SET reason='changed' WHERE id=?", (first,))
        assert ex.verify_history(G["ws"]) == (False, first)
    finally:
        ex.init_schema(c)                  # puts the guard back
    # an owner with expense records can't erase them by deleting their login
    o = G["owner"]
    r = o.post("/account/delete", data={"csrf": csrf(o), "confirm": "DELETE", "password": "test-password-123"})
    assert r.status_code == 302 and auth.get_user(G["ws"])


def test_receipt_files_are_checked(group):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    r = post_expense(mgr, G, "A", receipt=b"MZ\x90\x00 not really a pdf")
    assert r.status_code == 400 and b"PDF or a photo" in r.data
    assert post_expense(mgr, G, "A", receipt=PNG).status_code == 302
    f = ex.receipts_of(last(G)["id"])[0]
    assert f["mime"] == "image/png"
    resp = mgr.get(f"/expenses/{last(G)['id']}/receipt/{f['id']}")
    assert resp.status_code == 200 and "sandbox" in resp.headers["Content-Security-Policy"]
    # a file changed on disk after upload is not served
    p = receipts.store()._path(f["store_key"])
    p.write_bytes(PNG + b"tampered")
    assert mgr.get(f"/expenses/{last(G)['id']}/receipt/{f['id']}").status_code == 404
    p.write_bytes(PNG)


# ---- alerts ---------------------------------------------------------------------------------------
def test_owner_alerts(group):
    G = group
    mailer.OUTBOX.clear()
    member(G, "accountant@example.com", "accountant", "A")
    assert any(to == "owner@example.com" and "New privileges" in s for to, s, t in mailer.OUTBOX)
    mgr = member(G, "manager@example.com", "manager", "A")
    for _ in range(alerts.DENIALS_LIMIT):
        mgr.get("/expenses/setup")
    assert any(to == "owner@example.com" and "Repeated access denials" in s for to, s, t in mailer.OUTBOX)
    alerts.backup_failed("Last backup FAILED: HTTP 401")
    assert any(to == "owner@example.com" and "Backup failed" in s for to, s, t in mailer.OUTBOX)
    assert all("PDF" not in t and "250" not in t for to, s, t in mailer.OUTBOX if "[" in s)


# ---- the live site is unchanged until switched on ------------------------------------------------
def test_switched_off_by_default(fresh):
    owner, _ = make_user("owner@example.com")
    import app.config as cfg
    old = cfg.EXPENSES_ENABLED
    cfg.EXPENSES_ENABLED = False
    try:
        assert owner.get("/expenses/").status_code == 404
        assert ">Expenses<" not in owner.get("/").get_data(as_text=True)
    finally:
        cfg.EXPENSES_ENABLED = old


# ---- database upgrade and restore ---------------------------------------------------------------
def test_upgrade_of_an_older_database_copy_keeps_sales(tmp_path, monkeypatch):
    """A disposable copy of a database made before expenses existed (older users table, sales rows)."""
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(db.SCHEMA)          # tables exactly as they were before (no expense columns)
    old.execute("INSERT INTO users(email, password_hash, verified_at, created_at) VALUES ('o@example.com','x','2026-01-01','2026-01-01')")
    old.execute("INSERT INTO accounts(merchant_id, display_name, created_at) VALUES ('M1','Old Co','2025-01-01')")
    old.execute("INSERT INTO payments(payment_id, account_id, location_id, created_at, category, amount, currency, "
                "business_date, synced_at) VALUES ('p1',1,'L1','2025-03-01','cash',12345,'AED','2025-03-01','2025-03-01')")
    old.commit(); old.close()
    monkeypatch.setattr(config, "DB_PATH", path)
    saved = getattr(db._local, "conn", None)
    db._local.conn = None
    tok = db.set_user(None)
    try:
        db.init()
        db.init()                          # running the upgrade twice is harmless
        c = db.conn()
        assert c.execute("SELECT amount FROM payments WHERE payment_id='p1'").fetchone()[0] == 12345
        u = c.execute("SELECT * FROM users").fetchone()
        assert u["role"] == "owner" and u["sales_access"] == 1 and u["expense_role"] is None
        assert c.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 0
        c.close()
    finally:
        db.reset_user(tok)
        db._local.conn = saved


def test_restore_brings_back_expense_receipt_history_and_shares_together(group, tmp_path):
    """The database backup copy holds the expense, its approval history and branch shares; the
    receipt opens again from the receipt store and the restored total matches.
    (Local receipt store only: the live receipt store is still to be chosen and verified.)"""
    G = group
    acc = member(G, "accountant@example.com", "accountant", "AB")
    post_expense(G["owner"], G, "AB", amount="100.01")
    e = last(G)
    decide(acc, e["id"], "approve")
    snap = backup._snapshot()              # the same consistent copy the encrypted GitHub backup uploads
    restored = tmp_path / "restored.db"
    restored.write_bytes(snap)
    r = sqlite3.connect(restored); r.row_factory = sqlite3.Row
    re_e = r.execute("SELECT * FROM expenses WHERE id=?", (e["id"],)).fetchone()
    assert re_e["status"] == "approved" and re_e["ref"] == e["ref"]
    shares = [x["amount_fils"] for x in r.execute("SELECT * FROM exp_allocations WHERE expense_id=? ORDER BY position", (e["id"],))]
    assert shares == [5001, 5000] and sum(shares) == re_e["amount_fils"] == 10001
    acts = [x["action"] for x in r.execute("SELECT action FROM exp_events WHERE expense_id=? ORDER BY id", (e["id"],))]
    assert acts == ["created", "submitted", "approved"]
    rec = r.execute("SELECT * FROM exp_receipts WHERE expense_id=?", (e["id"],)).fetchone()
    assert receipts.load(rec["store_key"], rec["sha256"]).startswith(PDF)
    # the restored copy still refuses changes to the history
    with pytest.raises(sqlite3.DatabaseError):
        r.execute("DELETE FROM exp_events")
    r.close()


def test_every_expense_page_opens(group):
    G = group
    o = G["owner"]
    member(G, "accountant@example.com", "accountant", "AB")
    post_expense(o, G, "AB", submit=False)
    e = last(G)
    for path in ("/expenses/", "/expenses/all", "/expenses/all?status=draft", "/expenses/new", f"/expenses/{e['id']}",
                 f"/expenses/{e['id']}/edit", "/expenses/reports", "/expenses/reports?q=week&group=day",
                 "/expenses/setup", "/expenses/people", "/expenses/history", "/expenses/history?text=EXP"):
        r = o.get(path)
        assert r.status_code == 200, path
    assert ">Expenses<" in o.get("/expenses/").get_data(as_text=True)
    # owner setup actions
    for data in ({"what": "company", "name": "Second Co"}, {"what": "category", "name": "Cleaning"},
                 {"what": "import"}):
        assert o.post("/expenses/setup", data=dict(data, csrf=csrf(o))).status_code == 302
    assert any(c["name"] == "Second Co" for c in ex.companies(G["ws"]))
    # submitting the draft from its page, then discard is refused (no longer a draft)
    o.post(f"/expenses/{e['id']}/submit", data={"csrf": csrf(o)})
    assert last(G)["status"] == "pending"
    o.post(f"/expenses/{e['id']}/discard", data={"csrf": csrf(o)})
    assert last(G)["status"] == "pending"


def test_previous_period_for_whole_months_and_other_ranges():
    assert ex.previous_range("2026-11-01", "2026-11-30") == ("2026-10-01", "2026-10-31")
    assert ex.previous_range("2026-03-01", "2026-03-31") == ("2026-02-01", "2026-02-28")
    assert ex.previous_range("2026-01-01", "2026-12-31") == ("2025-01-01", "2025-12-31")
    assert ex.previous_range("2026-01-01", "2026-03-31") == ("2025-10-01", "2025-12-31")
    assert ex.previous_range("2026-11-23", "2026-11-29") == ("2026-11-16", "2026-11-22")      # a week
