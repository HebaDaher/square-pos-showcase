"""Regression tests for the expense hardening work: branch and payroll privacy, the approval
workflow, action lists beyond 500 records, month-end control of every financial posting,
duplicate-proof settlements, partner accounting for 50/50 companies, the sales vs expenses
overview and its exports, recurring drafts from the scheduler, the activity history, and a
restore of an expense with its receipt versions."""
import io
import json
import sqlite3
import threading
from datetime import date, timedelta

import pytest
from openpyxl import load_workbook

from app import alerts, audit, auth, backup, config, db, expenses as ex, finance, mailer, receipts, reports, scheduler
from tests.conftest import connect, csrf, make_user
from tests.test_expenses import PDF, PDF2, decide, form, group, last, member, on, post_expense  # noqa: F401 (fixtures)

Q = "from=2026-11-01&to=2026-11-30"


def owner_u(G):
    return auth.get_user(G["ws"])


def post(client, path, **data):
    return client.post(path, data=dict(data, csrf=csrf(client)))


def set_branches(G, client, role, branches, payroll=False):
    """The owner changes a person's expense branches on the People page."""
    data = {"what": "access", "member_id": str(client.uid), "role": role, "branch": [str(G["b"][x]) for x in branches]}
    if payroll:
        data["payroll"] = "1"
    assert post(G["owner"], "/expenses/people", **data).status_code == 302


def correct(client, G, e, branches="A", **kw):
    data = form(G, branches, **kw)
    data.pop("submit_token")
    data["csrf"] = csrf(client)
    return client.post(f"/expenses/{e['id']}/edit", data=data, content_type="multipart/form-data")


# ---- 1. branch and payroll privacy ---------------------------------------------------------------
def test_shared_invoice_shows_each_manager_only_their_share(group):
    G = group
    mgr_a = member(G, "a@example.com", "manager", "A")
    mgr_b = member(G, "b@example.com", "manager", "B")
    acc = member(G, "accountant@example.com", "accountant", "AB")
    acc_a = member(G, "acc-a@example.com", "accountant", "A")
    post_expense(G["owner"], G, "AB", amount="1000", supplier="Shared Fitout LLC")
    e = last(G)
    assert e["reviewer_id"] == acc.uid                       # the only accountant holding both branches
    rid = ex.receipts_of(e["id"])[0]["id"]
    decide(acc, e["id"], "return", "Secret reviewer note about the B part")
    decide_url = f"/expenses/{e['id']}"
    for c, mine, other in ((mgr_a, "Branch A", "Branch B"), (mgr_b, "Branch B", "Branch A")):
        page = c.get(decide_url)
        assert page.status_code == 200
        html = page.get_data(as_text=True)
        assert "500.00" in html and "1,000.00" not in html            # only their share
        assert mine in html and f"{other}:" not in html               # the other branch's amount is not listed
        assert "Secret reviewer note" not in html                     # restricted history
        assert "invoice.pdf" not in html
        assert c.get(f"{decide_url}/receipt/{rid}").status_code == 403    # the receipt shows the whole invoice
        lst = c.get("/expenses/all").get_data(as_text=True)
        assert e["ref"] in lst and "500.00" in lst and "1,000.00" not in lst
        assert post(c, f"{decide_url}/comment", text="hello").status_code == 403
    # the owner and the assigned reviewer see and open everything
    for c in (G["owner"], acc):
        html = c.get(decide_url).get_data(as_text=True)
        assert "1,000.00" in html and "Secret reviewer note" in html
        assert c.get(f"{decide_url}/receipt/{rid}").status_code == 200
    # an accountant holding only A can't decide, open the receipt or see the invoice total in exports
    assert decide(acc_a, e["id"], "approve").status_code == 403
    assert acc_a.get(f"{decide_url}/receipt/{rid}").status_code == 403


def test_reports_and_exports_hide_other_branches_amounts(group):
    G = group
    acc = member(G, "accountant@example.com", "accountant", "AB")
    acc_a = member(G, "acc-a@example.com", "accountant", "A")
    post_expense(G["owner"], G, "AB", amount="1000")
    decide(acc, last(G)["id"], "approve")
    page = acc_a.get(f"/expenses/reports?{Q}").get_data(as_text=True)
    assert "500.00" in page and "1,000.00" not in page
    wb = load_workbook(io.BytesIO(acc_a.get(f"/expenses/reports.xlsx?{Q}").data))
    assert wb["Summary"]["B3"].value == 500
    tx = list(wb["Transactions"].iter_rows(min_row=2, values_only=True))
    assert [(r[3], r[7], r[8]) for r in tx] == [("Branch A", "shared: your branches only", 500)]
    pdf = acc_a.get(f"/expenses/reports.pdf?{Q}").data
    assert b"500.00" in pdf and b"1,000.00" not in pdf
    # the owner's export still has the invoice total and both shares
    wb = load_workbook(io.BytesIO(G["owner"].get(f"/expenses/reports.xlsx?{Q}").data))
    assert sorted((r[7], r[8]) for r in wb["Transactions"].iter_rows(min_row=2, values_only=True)) == [(1000, 500), (1000, 500)]


def test_current_permissions_apply_to_the_submitter(group):
    G = group
    mgr = member(G, "manager@example.com", "manager", "AB")
    acc = member(G, "accountant@example.com", "accountant", "AB")
    post_expense(mgr, G, "AB", amount="300")
    e = last(G)
    rid = ex.receipts_of(e["id"])[0]["id"]
    decide(acc, e["id"], "return", "Wrong supplier name")
    assert mgr.get(f"/expenses/{e['id']}/receipt/{rid}").status_code == 200
    set_branches(G, mgr, "manager", "A")                          # access reduced to A only
    assert "150.00" in mgr.get(f"/expenses/{e['id']}").get_data(as_text=True)
    assert mgr.get(f"/expenses/{e['id']}/receipt/{rid}").status_code == 403
    assert mgr.get(f"/expenses/{e['id']}/edit").status_code == 403
    assert correct(mgr, G, e, "A", change_note="Changed the supplier").status_code == 403
    set_branches(G, mgr, "manager", "C")                          # no branch of it any more
    assert mgr.get(f"/expenses/{e['id']}").status_code == 403
    assert e["ref"] not in mgr.get("/expenses/").get_data(as_text=True)
    assert G["owner"].get(f"/expenses/{e['id']}/receipt/{rid}").status_code == 200


def test_staff_lose_their_own_expense_when_access_is_removed(group):
    G = group
    staff = member(G, "staff@example.com", "staff", "A")
    post_expense(staff, G, "A")
    e = last(G)
    assert staff.get(f"/expenses/{e['id']}").status_code == 200
    set_branches(G, staff, "staff", "B")
    assert staff.get(f"/expenses/{e['id']}").status_code == 403


def test_payroll_category_stays_private_everywhere(group):
    G = group
    pay = member(G, "payroll@example.com", "accountant", "AB", payroll=True)
    acc = member(G, "accountant@example.com", "accountant", "AB")
    mgr_a = member(G, "a@example.com", "manager", "A")
    post_expense(G["owner"], G, "A", category="Salaries and wages", amount="7777", supplier="Staff salaries")
    e = last(G)
    rid = ex.receipts_of(e["id"])[0]["id"]
    decide(pay, e["id"], "approve")
    for c in (acc, mgr_a):
        assert c.get(f"/expenses/{e['id']}").status_code == 403
        assert c.get(f"/expenses/{e['id']}/receipt/{rid}").status_code == 403
        assert e["ref"] not in c.get("/expenses/all").get_data(as_text=True)
    assert b"7,777.00" not in acc.get(f"/expenses/reports.pdf?{Q}").data
    assert "7,777.00" not in acc.get(f"/expenses/reports?{Q}").get_data(as_text=True)
    # a payroll adjustment to a closed month stays hidden too; so does another branch's adjustment
    post(acc, "/expenses/periods", what="close", month="2026-11")
    for b, cat, amt in (("A", "Salaries and wages", "123.45"), ("B", "Supplies", "67.89"), ("A", "Supplies", "11.11")):
        post(G["owner"], "/expenses/periods", what="adjust", adj_date="2026-11-20", branch_id=G["b"][b],
             category_id=G["cats"][cat], direction="add", amount=amt, reason=f"Late {cat}")
    acc_a = member(G, "acc-a@example.com", "accountant", "A")
    html = acc_a.get("/expenses/periods").get_data(as_text=True)
    assert "11.11" in html and "123.45" not in html and "67.89" not in html
    wb = load_workbook(io.BytesIO(acc_a.get("/expenses/periods.xlsx").data))
    amounts = [r[6] for r in wb["Adjustments"].iter_rows(min_row=2, values_only=True)]
    assert amounts == [11.11]
    assert "123.45" in G["owner"].get("/expenses/periods").get_data(as_text=True)


def test_duplicate_warning_is_generic_outside_your_branches(group):
    G = group
    mgr_a = member(G, "a@example.com", "manager", "A")
    mgr_b = member(G, "b@example.com", "manager", "B")
    member(G, "accountant@example.com", "accountant", "AB")
    post_expense(mgr_b, G, "B", amount="300", supplier="Same Supplier", description="B-only secret description")
    eb = last(G)
    r = post_expense(mgr_a, G, "A", amount="300", supplier="Same Supplier")
    html = r.get_data(as_text=True)
    assert r.status_code == 400 and "already entered" in html            # still caught company-wide
    assert eb["ref"] not in html and "B-only" not in html                 # ... but nothing about B's record
    assert "record you don&#39;t have access to" in html or "record you don't have access to" in html
    assert last(G)["id"] == eb["id"]
    # the owner sees which record it is
    r = post_expense(G["owner"], G, "A", amount="300", supplier="Same Supplier")
    assert r.status_code == 400 and eb["ref"] in r.get_data(as_text=True)
    # confirming saves it, and the note stays for the reviewer
    post_expense(mgr_a, G, "A", amount="300", supplier="Same Supplier", confirm_not_duplicate="1")
    assert eb["ref"] in last(G)["duplicate_note"]


# ---- 2. approval workflow ---------------------------------------------------------------------------
def test_only_the_assigned_accountant_decides(group):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    acc1 = member(G, "acc1@example.com", "accountant", "A")
    acc2 = member(G, "acc2@example.com", "accountant", "A")
    post_expense(mgr, G, "A")
    e = last(G)
    assigned, other = (acc1, acc2) if e["reviewer_id"] == acc1.uid else (acc2, acc1)
    assert decide(other, e["id"], "approve").status_code == 403
    assert e["ref"] not in other.get("/expenses/").get_data(as_text=True).split("Waiting for your review")[1].split("</section>")[0]
    assert last(G)["status"] == "pending"
    # the owner may still decide on another person's submission (the documented exception route)
    decide(G["owner"], e["id"], "return", "Please attach the stamped copy")
    assert last(G)["status"] == "needs_correction"
    # the correction goes back to the same reviewer
    correct(mgr, G, e, receipt=PDF2, change_note="Stamped copy attached now", action="submit")
    assert last(G)["reviewer_id"] == assigned.uid and last(G)["status"] == "pending"
    decide(assigned, e["id"], "approve")
    assert last(G)["status"] == "approved"


def test_owner_never_approves_own_and_exceptions_go_to_the_owner(group):
    G = group
    acc = member(G, "accountant@example.com", "accountant", "AB")
    mgr = member(G, "manager@example.com", "manager", "A")
    post_expense(G["owner"], G, "A")
    e = last(G)
    assert decide(G["owner"], e["id"], "approve").status_code == 403 and last(G)["status"] == "pending"
    # a no-receipt exception is routed to the owner, the only person who may approve it
    post_expense(mgr, G, "A", receipt=None, no_receipt="1", exception_reason="Taxi, no receipt given")
    x = last(G)
    assert x["reviewer_id"] == G["ws"]
    assert x["ref"] in G["owner"].get("/expenses/").get_data(as_text=True)
    assert decide(acc, x["id"], "approve").status_code == 403
    decide(G["owner"], x["id"], "approve")
    assert last(G)["status"] == "approved"
    # the owner's own no-receipt expense would have nobody able to approve it: refused with a clear message
    r = post_expense(G["owner"], G, "A", receipt=None, no_receipt="1", exception_reason="Parking")
    assert r.status_code == 400 and b"Attach the receipt" in r.data


def test_correction_needs_a_real_note_and_keeps_everything(group):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    acc = member(G, "accountant@example.com", "accountant", "A")
    post_expense(mgr, G, "A", amount="250")
    e = last(G)
    decide(acc, e["id"], "return", "Amount does not match the invoice")
    for note in ("", "ok", "fixed", "....."):
        r = correct(mgr, G, e, amount="260", change_note=note, submit=False)
        assert r.status_code == 400 and b"Explain what you corrected" in r.data, note
    assert last(G)["amount_fils"] == 25000 and last(G)["status"] == "needs_correction"
    assert correct(mgr, G, e, amount="260", receipt=PDF2, change_note="Amount fixed to match the invoice",
                   action="submit").status_code == 302
    e2 = last(G)
    assert (e2["id"], e2["ref"], e2["status"], e2["amount_fils"]) == (e["id"], e["ref"], "pending", 26000)
    hist = ex.history(e["id"])
    ret = next(h for h in hist if h["action"] == "returned")
    cor = next(h for h in hist if h["action"] == "corrected")
    assert ret["reason"] == "Amount does not match the invoice" and ret["email"] == "accountant@example.com" and ret["at"]
    assert cor["reason"] == "Amount fixed to match the invoice" and cor["email"] == "manager@example.com" and cor["at"]
    changes = json.loads(cor["detail"])["changes"]
    assert changes["amount_fils"] == {"from": 25000, "to": 26000} and "receipt" in changes
    files = ex.receipts_of(e["id"])
    assert [f["version"] for f in files] == [1, 2]
    assert acc.get(f"/expenses/{e['id']}/receipt/{files[0]['id']}").data.startswith(PDF)       # prior receipt
    assert acc.get(f"/expenses/{e['id']}/receipt/{files[1]['id']}").data == PDF2               # corrected receipt
    page = acc.get(f"/expenses/{e['id']}").get_data(as_text=True)
    assert "Amount does not match the invoice" in page and "Amount fixed to match the invoice" in page


def test_corrections_are_checked_for_duplicates_but_not_against_themselves(group):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    acc = member(G, "accountant@example.com", "accountant", "A")
    post_expense(mgr, G, "A", amount="300", supplier="Ace Hardware")
    first = last(G)
    post_expense(mgr, G, "A", amount="120", supplier="Other Shop")
    e = last(G)
    decide(acc, e["id"], "return", "Check the supplier")
    # same values as before (only the description changes): no warning about itself
    assert correct(mgr, G, e, amount="120", supplier="Other Shop", description="Paint rollers", submit=False,
                   change_note="Better description of the purchase").status_code == 302
    # now it is changed to look exactly like the first expense: caught
    r = correct(mgr, G, e, amount="300", supplier="Ace Hardware", change_note="Supplier was Ace Hardware", submit=False)
    assert r.status_code == 400 and first["ref"].encode() in r.data
    assert last(G)["amount_fils"] == 12000
    # the same receipt file as the first expense is caught too
    same = ex.receipts_of(first["id"])[0]
    data_bytes = receipts.load(same["store_key"], same["sha256"], same["store_version"], same["store_name"])
    data = form(G, "A", amount="120", supplier="Other Shop", change_note="Attached the receipt", submit=False)
    data.pop("submit_token"); data["csrf"] = csrf(mgr)
    data["receipt"] = (io.BytesIO(data_bytes), "same.pdf")
    r = mgr.post(f"/expenses/{e['id']}/edit", data=data, content_type="multipart/form-data")
    assert r.status_code == 400 and first["ref"].encode() in r.data
    # confirmed: saved, with the note for the reviewer
    assert correct(mgr, G, e, amount="300", supplier="Ace Hardware", change_note="Supplier was Ace Hardware",
                   confirm_not_duplicate="1").status_code == 302
    assert first["ref"] in last(G)["duplicate_note"]
    assert "duplicate_confirmed" in [h["action"] for h in ex.history(e["id"])]


def _bulk(G, n, status="approved", branch="A", by=None, date_="2026-11-12"):
    """n synthetic expenses written straight to the database (fast), newest last."""
    c = db.conn()
    seq = (c.execute("SELECT MAX(seq) FROM expenses WHERE workspace_id=?", (G["ws"],)).fetchone()[0] or 0)
    now = db.now_iso()
    by = by or G["ws"]
    for i in range(n):
        seq += 1
        eid = c.execute("INSERT INTO expenses(workspace_id, ref, seq, status, expense_date, company_id, category_id, amount_fils, "
                        "currency, supplier, payment_method, submitted_by, submitted_email, submit_token, created_at, updated_at, "
                        "submitted_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (G["ws"], f"EXP-2026-{seq:05d}", seq, status, date_, G["company"], G["cats"]["Supplies"], 1000, "AED",
                         f"Bulk {seq}", "cash", by, "bulk@example.com", f"bulk-token-{seq:08d}", now, now, now)).lastrowid
        c.execute("INSERT INTO exp_allocations(expense_id, branch_id, position, amount_fils) VALUES (?,?,0,1000)",
                  (eid, G["b"][branch]))
    return eid


def test_action_lists_and_list_pages_beyond_500_records(group):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    acc = member(G, "accountant@example.com", "accountant", "A")
    member(G, "b@example.com", "manager", "B")
    post_expense(mgr, G, "A", amount="77.77", supplier="Old pending")
    old_pending = last(G)
    post_expense(mgr, G, "A", amount="66.66", supplier="Old returned")
    old_returned = last(G)
    decide(acc, old_returned["id"], "return", "Needs the stamp")
    db.conn().execute("UPDATE expenses SET submitted_at='2026-11-01T08:00:00Z' WHERE id=?", (old_pending["id"],))
    _bulk(G, 620, branch="A")                              # 620 newer approved records
    _bulk(G, 30, branch="B")
    lists = ex.action_lists(acc_u := auth.get_user(acc.uid), today=date(2026, 11, 20))
    assert [e["ref"] for e in lists["to_review"]] == [old_pending["ref"]]
    lists = ex.action_lists(auth.get_user(mgr.uid), today=date(2026, 11, 20))
    assert [e["ref"] for e in lists["returned"]] == [old_returned["ref"]]
    lists = ex.action_lists(owner_u(G), today=date(2026, 11, 20))
    assert old_pending["ref"] in [e["ref"] for e in lists["overdue"]]
    assert old_pending["ref"] in acc.get("/expenses/").get_data(as_text=True)
    assert old_returned["ref"] in mgr.get("/expenses/").get_data(as_text=True)
    # list page: filters apply before paging, every page reachable
    assert old_pending["ref"] in acc.get("/expenses/all?status=pending").get_data(as_text=True)
    assert ex.count_visible(acc_u) == 622
    last_page = acc.get("/expenses/all?page=7").get_data(as_text=True)
    assert old_pending["ref"] in last_page and "Page 7 of 7" in last_page
    assert ex.count_visible(auth.get_user(auth.user_by_email("b@example.com")["id"])) == 30


# ---- 3. month-end and settlements ------------------------------------------------------------------
def test_every_posting_respects_month_end_and_reopening_is_recorded(group):
    G = group
    acc = member(G, "accountant@example.com", "accountant", "AB")
    mgr = member(G, "manager@example.com", "manager", "A")
    post_expense(mgr, G, "A", amount="250", funded_by="personal", employee_name="Mona")
    decide(acc, last(G)["id"], "approve")
    e = last(G)
    finance.add_partner(owner_u(G), {"company_id": str(G["company"]), "name": "Partner One", "share": "50"})
    pid = finance.partners(G["ws"], G["company"])[0]["id"]
    post(acc, "/expenses/periods", what="close", month="2026-11", reason="Reconciled")
    assert finance.is_closed(G["ws"], "2026-11")
    # a backdated advance, a reimbursement and a partner withdrawal dated in the closed month are refused
    r = acc.post("/expenses/advances", data={"csrf": csrf(acc), "what": "give", "employee_name": "Sami",
                                              "branch_id": G["b"]["A"], "amount": "500", "given_date": "2026-11-15",
                                              "method": "cash"}, follow_redirects=True)
    assert b"2026-11 is closed" in r.data
    assert db.conn().execute("SELECT COUNT(*) FROM exp_advances WHERE workspace_id=?", (G["ws"],)).fetchone()[0] == 0
    post(acc, f"/expenses/{e['id']}/reimburse", amount="250", paid_date="2026-11-28", method="cash")
    assert finance.owed(last(G)) == 25000
    with pytest.raises(ex.ExpenseError, match="is closed"):
        finance.record_partner_move(owner_u(G), {"partner_id": str(pid), "amount": "100", "move_date": "2026-11-29"})
    with pytest.raises(ex.ExpenseError, match="is closed"):
        finance.give_advance(owner_u(G), {"employee_name": "Sami", "branch_id": str(G["b"]["A"]), "amount": "500",
                                          "given_date": "2026-11-15", "method": "cash"})
    # a payment dated in an open month is fine, even for an expense of the closed month
    post(acc, f"/expenses/{e['id']}/reimburse", amount="250", paid_date="2026-12-01", method="cash")
    assert finance.owed(last(G)) == 0
    # the properly authorised route: the owner reopens with a reason, the advance is recorded, the month closes again
    assert post(acc, "/expenses/periods", what="reopen", month="2026-11", reason="Late advance").status_code == 403
    post(G["owner"], "/expenses/periods", what="reopen", month="2026-11", reason="Advance given on 15 Nov was missed")
    aid = finance.give_advance(owner_u(G), {"employee_name": "Sami", "branch_id": str(G["b"]["A"]), "amount": "500",
                                            "given_date": "2026-11-15", "method": "cash"})
    ref = finance.get_advance(G["ws"], aid)["ref"]
    post(acc, "/expenses/periods", what="close", month="2026-11", reason="Closed again")
    log = finance.periods(G["ws"])[1]
    reopen = next(r for r in log if r["action"] == "reopen")
    assert (reopen["email"], reopen["reason"]) == ("owner@example.com", "Advance given on 15 Nov was missed") and reopen["at"]
    affected = json.loads(log[0]["detail"])["affected_entries"]
    assert any(ref in a and "advance given" in a for a in affected)
    assert ex.search_history(G["ws"], action="month_reopened")[0]["email"] == "owner@example.com"


def test_two_payments_for_the_last_250_cannot_both_succeed(group):
    G = group
    acc = member(G, "accountant@example.com", "accountant", "A")
    acc2 = member(G, "accountant2@example.com", "accountant", "A")
    mgr = member(G, "manager@example.com", "manager", "A")
    post_expense(mgr, G, "A", amount="250", funded_by="personal", employee_name="Mona")
    e = last(G)
    decide(acc if e["reviewer_id"] == acc.uid else acc2, e["id"], "approve")
    e = last(G)
    # 1) a double click / retry of the same form: recorded once
    token = ex.new_submit_token()
    for _ in range(3):
        post(acc, f"/expenses/{e['id']}/reimburse", amount="250", paid_date="2026-11-20", method="cash", settle_token=token)
    assert finance.owed(e) == 0 and len(finance.settlements_for_expense(e["id"])) == 1

    # 2) two different payments sent at the same moment (two people, two threads, two connections)
    post_expense(mgr, G, "A", amount="250", funded_by="personal", employee_name="Mona", supplier="Second purchase")
    e2 = last(G)
    decide(acc if e2["reviewer_id"] == acc.uid else acc2, e2["id"], "approve")
    payers = [auth.get_user(acc.uid), auth.get_user(acc2.uid)]
    start = threading.Barrier(2)
    results = []

    def pay(u):
        try:
            start.wait()
            finance.reimburse(u, e2["id"], {"amount": "250", "paid_date": "2026-11-21", "method": "bank"})
            results.append("paid")
        except ex.ExpenseError as err:
            results.append(str(err))
        finally:
            conn = getattr(db._local, "conn", None)
            if conn is not None:
                conn.close()
                db._local.conn = None
    threads = [threading.Thread(target=pay, args=(u,)) for u in payers]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count("paid") == 1, results
    paid = [s["amount_fils"] for s in finance.settlements_for_expense(e2["id"])]
    assert paid == [25000]                                  # never AED 500
    assert finance.owed(last(G)) == 0
    assert ex.report(owner_u(G), "2026-11-01", "2026-11-30")["total"] == 50000      # each expense still AED 250

    # 3) legitimate partial reimbursements still work
    post_expense(mgr, G, "A", amount="250", funded_by="personal", employee_name="Mona", supplier="Third purchase")
    e3 = last(G)
    decide(acc if e3["reviewer_id"] == acc.uid else acc2, e3["id"], "approve")
    post(acc, f"/expenses/{e3['id']}/reimburse", amount="100", paid_date="2026-11-22", settle_token=ex.new_submit_token())
    post(acc, f"/expenses/{e3['id']}/reimburse", amount="150", paid_date="2026-11-23", settle_token=ex.new_submit_token())
    assert [s["amount_fils"] for s in finance.settlements_for_expense(e3["id"])] == [10000, 15000]
    r = acc.post(f"/expenses/{e3['id']}/reimburse", data={"csrf": csrf(acc), "amount": "1"}, follow_redirects=True)
    assert b"Nothing is owed" in r.data and len(finance.settlements_for_expense(e3["id"])) == 2


def test_advance_cash_return_is_also_race_safe(group):
    G = group
    acc = member(G, "accountant@example.com", "accountant", "A")
    aid = finance.give_advance(auth.get_user(acc.uid), {"employee_name": "Sami", "branch_id": str(G["b"]["A"]),
                                                        "amount": "10000", "given_date": "2026-11-01", "method": "cash"})
    mgr = member(G, "manager@example.com", "manager", "A")
    adv = finance.get_advance(G["ws"], aid)
    for amt in ("5000", "2500"):
        post_expense(mgr, G, "A", amount=amt, funded_by="advance", advance_id=str(aid))
        decide(acc, last(G)["id"], "approve")
    assert finance.advance_balance(adv)["balance"] == 250000          # AED 10,000 - 7,500 = AED 2,500
    token = ex.new_submit_token()
    for _ in range(2):
        post(acc, "/expenses/advances", what="return", advance_id=aid, amount="2500", paid_date="2026-11-30",
             settle_token=token)
    assert finance.advance_balance(adv)["balance"] == 0 and len(finance.settlements_for_advance(aid)) == 1
    assert ex.report(owner_u(G), "2026-11-01", "2026-11-30")["total"] == 750000


# ---- 4. partner accounting ------------------------------------------------------------------------
def test_fils_exact_profit_allocation():
    assert finance.allocate_fils(10001, [(1, 5000), (2, 5000)]) == {1: 5001, 2: 5000}
    assert finance.allocate_fils(10001, [(7, 5000), (3, 5000)]) == {7: 5001, 3: 5000}      # first recorded wins a tie
    assert finance.allocate_fils(100, [(1, 3333), (2, 3333), (3, 3334)]) == {1: 33, 2: 33, 3: 34}
    assert finance.allocate_fils(1, [(1, 6000), (2, 4000)]) == {1: 1, 2: 0}
    for total in (0, 1, 9999, 10001, 123457):
        assert sum(finance.allocate_fils(total, [(1, 5000), (2, 5000)]).values()) == total


def test_joint_50_50_company_rules(group):
    G = group
    o = owner_u(G)
    cid = G["company"]
    post(G["owner"], "/expenses/partners", what="ownership", company_id=cid, joint="1")
    assert finance.company_row(G["ws"], cid)["ownership"] == finance.JOINT
    with pytest.raises(ex.ExpenseError, match="50/50"):
        finance.add_partner(o, {"company_id": str(cid), "name": "Big", "share": "60"})
    finance.add_partner(o, {"company_id": str(cid), "name": "Partner A", "share": "50"})
    # one partner is not enough to agree figures; the balance stays hidden
    r = post(G["owner"], "/expenses/partners", what="reconcile", company_id=cid, as_of="2026-11-30", total_profit="100.01",
             retained="0", agreed="1", **{f"opening_{finance.partners(G['ws'], cid)[0]['id']}": "0"})
    assert not db.conn().execute("SELECT 1 FROM exp_reconciliations WHERE workspace_id=?", (G["ws"],)).fetchone()
    finance.add_partner(o, {"company_id": str(cid), "name": "Partner B", "share": "50", "manages": "1"})
    with pytest.raises(ex.ExpenseError, match="50/50"):
        finance.add_partner(o, {"company_id": str(cid), "name": "Third", "share": "0"})
    ps = finance.partners(G["ws"], cid)
    summary = finance.partner_summary(o, cid)
    assert all(p["available"] is None for p in summary["partners"])          # nothing agreed yet
    with pytest.raises(ex.ExpenseError, match="total profit"):
        finance.reconcile(o, {"company_id": str(cid), "as_of": "2026-11-30", "agreed": "1",
                              **{f"opening_{p['id']}": "0" for p in ps}})
    finance.record_partner_move(o, {"partner_id": str(ps[0]["id"]), "amount": "10", "move_date": "2026-12-02"})
    finance.record_partner_move(o, {"partner_id": str(ps[1]["id"]), "amount": "3000", "move_date": "2026-12-02",
                                    "kind": "management_pay"})
    finance.reconcile(o, {"company_id": str(cid), "as_of": "2026-11-30", "total_profit": "100.01", "retained": "0",
                          "agreed": "1", **{f"opening_{p['id']}": "0" for p in ps}})
    s = finance.partner_summary(o, cid)
    shares = [p["share"] for p in s["partners"]]
    assert shares == [5001, 5000] and sum(shares) == 10001 and s["unallocated"] == 0
    # withdrawals reduce what is available; management pay is kept apart from profit
    assert [p["available"] for p in s["partners"]] == [5001 - 1000, 5000]
    assert [p["management_pay"] for p in s["partners"]] == [0, 300000]
    page = G["owner"].get(f"/expenses/partners?company={cid}").get_data(as_text=True)
    assert "Jointly owned 50/50" in page and "50.01" in page
    wb = load_workbook(io.BytesIO(G["owner"].get(f"/expenses/partners.xlsx?company={cid}").data))
    assert [r[4] for r in wb["Partners"].iter_rows(min_row=2, values_only=True)] == [50.01, 50.00]


def test_conflicting_history_is_flagged_not_rewritten(group):
    G = group
    o = owner_u(G)
    cid = G["company"]
    other = ex.add_company(G["ws"], "Solo Trading")
    for c, shares in ((cid, ("60", "40")), (other, ("70", "30"))):
        for n, sh in zip(("P1", "P2"), shares):
            finance.add_partner(o, {"company_id": str(c), "name": n, "share": sh})
        ps = finance.partners(G["ws"], c)
        finance.reconcile(o, {"company_id": str(c), "as_of": "2026-10-31", "total_profit": "1000", "retained": "0",
                              "agreed": "1", **{f"opening_{p['id']}": "0" for p in ps}})
    before = [tuple(r) for r in db.conn().execute("SELECT * FROM exp_partners WHERE workspace_id=? ORDER BY id", (G["ws"],))]
    recs = [tuple(r) for r in db.conn().execute("SELECT * FROM exp_reconciliations WHERE workspace_id=? ORDER BY id", (G["ws"],))]
    finance.set_joint_ownership(o, cid, True)              # this company is now declared 50/50
    s = finance.partner_summary(o, cid)
    assert s["review"] and "60%" in " ".join(s["review"])
    assert all(p["available"] is None for p in s["partners"])
    assert [p["share"] for p in s["partners"]] == [60000, 40000]         # the agreed figures, as agreed
    with pytest.raises(ex.ExpenseError, match="review"):
        finance.reconcile(o, {"company_id": str(cid), "as_of": "2026-11-30", "total_profit": "10", "agreed": "1",
                              **{f"opening_{p['id']}": "0" for p in finance.partners(G["ws"], cid)}})
    assert [tuple(r) for r in db.conn().execute("SELECT * FROM exp_partners WHERE workspace_id=? ORDER BY id", (G["ws"],))] == before
    assert [tuple(r) for r in db.conn().execute("SELECT * FROM exp_reconciliations WHERE workspace_id=? ORDER BY id", (G["ws"],))] == recs
    assert "Owner review needed" in G["owner"].get(f"/expenses/partners?company={cid}").get_data(as_text=True)
    # the other company keeps its own 70/30 arrangement
    s2 = finance.partner_summary(o, other)
    assert not s2["review"] and [p["available"] for p in s2["partners"]] == [70000, 30000]


def test_figures_agreed_before_this_change_are_not_recalculated(group):
    G = group
    o = owner_u(G)
    cid = G["company"]
    for n in ("A", "B"):
        finance.add_partner(o, {"company_id": str(cid), "name": n, "share": "50"})
    ps = finance.partners(G["ws"], cid)
    # an older reconciliation row, as stored before shares were kept (no "shares" column value)
    db.conn().execute("INSERT INTO exp_reconciliations(workspace_id, company_id, as_of, total_profit_fils, retained_fils, "
                      "openings, note, agreed_by, agreed_email, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (G["ws"], cid, "2026-10-31", 10001, 0, json.dumps({str(p["id"]): 0 for p in ps}), "", G["ws"],
                       "owner@example.com", db.now_iso()))
    s = finance.partner_summary(o, cid)
    assert [p["share"] for p in s["partners"]] == [5000, 5000] and s["unallocated"] == 1
    assert "not allocated to any partner" in G["owner"].get(f"/expenses/partners?company={cid}").get_data(as_text=True)


# ---- 5. sales vs expenses -----------------------------------------------------------------------------
def _sales_setup(on, days=(3,)):
    owner, ouid = make_user("owner@example.com")
    connect(owner, "MLDUBAI004", backfill_days=30)
    ex.ensure_defaults(ouid)
    cid = ex.add_company(ouid, "Example Trading LLC")
    shops = ex.square_shops_to_place(ouid)[:2]
    ex.import_shops(ouid, {s["id"]: cid for s in shops})
    br = {b["shop_id"]: b["id"] for b in ex.branches(ouid)}
    G = {"owner": owner, "ws": ouid, "company": cid, "b": {"A": br[shops[0]["id"]], "B": br[shops[1]["id"]]},
         "cats": {c["name"]: c["id"] for c in ex.categories(ouid)}}
    c = db.conn()
    locs = {}
    dates = [(date.today() - timedelta(days=n)).isoformat() for n in days]
    for key, s in zip("AB", shops):
        row = c.execute("SELECT * FROM shops WHERE id=?", (s["id"],)).fetchone()
        locs[key] = (row["location_id"], row["account_id"])
        for d in dates:                                  # the test's own sales only, on these days
            c.execute("DELETE FROM payments WHERE location_id=? AND business_date=?", (row["location_id"], d))
            c.execute("DELETE FROM refunds WHERE location_id=? AND business_date=?", (row["location_id"], d))
    n = [0]

    def pay(key, cat, amount, table="payments", day=dates[0], detail=None, source="X", ext_type=None, payment_id=None):
        """Writes one completed payment (or refund) exactly as the sync stores it. Returns its Square ID."""
        n[0] += 1
        loc, acc_id = locs[key]
        if table == "payments":
            pid = f"t-pay-{n[0]}"
            c.execute("INSERT INTO payments(payment_id, account_id, location_id, created_at, status, source_type, detail, ext_type, "
                      "category, amount, currency, business_date, synced_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (pid, acc_id, loc, day + "T10:00:00Z", "COMPLETED", source, detail, ext_type, cat, amount, "AED", day, day))
            return pid
        c.execute("INSERT INTO refunds(refund_id, account_id, location_id, payment_id, created_at, status, category, amount, "
                  "currency, business_date, synced_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (f"t-ref-{n[0]}", acc_id, loc, payment_id, day + "T12:00:00Z", "COMPLETED", cat, amount, "AED", day, day))
    return G, dates, pay


def test_sales_vs_expenses_overview_screen_and_exports_match(on):
    G, (day,), pay = _sales_setup(on)
    pay("A", "cash", 10000)
    card = pay("A", "card", 20000)
    wallet = pay("A", "other", 5000, source="WALLET", detail="Wallet")
    pay("A", "unclassified", 500, source=None, detail="No payment type reported")
    pay("A", "card", 3000, "refunds", payment_id=card)
    pay("A", "other", 1000, "refunds", payment_id=wallet)
    pay("B", "cash", 40000)
    acc = member(G, "accountant@example.com", "accountant", "AB")
    post_expense(G["owner"], G, "AB", amount="90", expense_date=day)          # shared 45 / 45
    decide(acc, last(G)["id"], "approve")
    post_expense(G["owner"], G, "A", amount="10", expense_date=day)
    decide(acc, last(G)["id"], "approve")
    o = owner_u(G)
    with db.as_user(G["ws"]):
        rows = reports.daily_rows(None, None, day, day, include_hidden=True)

    def dash(bkey):                                       # the sales dashboard's own net cash + card
        shop = next(b["shop_id"] for b in ex.branches(G["ws"]) if b["id"] == G["b"][bkey])
        return sum(int(r["net_cash_card"] * 100) for r in rows if r["shop_id"] == shop)
    ov = finance.sales_vs_expenses(o, day, day)
    by = {r["b"]["id"]: r for r in ov["rows"]}
    a, b = by[G["b"]["A"]], by[G["b"]["B"]]
    # A: cash 100 + card 200 + wallet 50 - card refund 30 - wallet refund 10 = 310; no-type 5 needs review
    assert (a["sales"], a["expenses"], a["result"]) == (31000, 5500, 25500)
    assert (b["sales"], b["expenses"], b["result"]) == (40000, 4500, 35500)
    assert (ov["sales"], ov["expenses"], ov["result"], ov["shared"]) == (71000, 10000, 61000, 9000)
    d = ov["sales_detail"]
    assert (d["net_cash"], d["net_card"], d["net_other_methods"], d["net_needs_review"]) == (50000, 17000, 4000, 500)
    assert d["net_cash_card"] == dash("A") + dash("B") == 67000          # the dashboard's figure is unchanged
    assert any("Needs review" in f for f in ov["flags"])
    only_a = finance.sales_vs_expenses(o, day, day, [G["b"]["A"]])
    assert (only_a["sales"], only_a["expenses"], only_a["result"], only_a["shared"]) == (31000, 5500, 25500, 4500)
    both = finance.sales_vs_expenses(o, day, day, [G["b"]["A"], G["b"]["B"]])
    assert (both["sales"], both["expenses"]) == (71000, 10000)
    assert finance.sales_vs_expenses(o, day, day, company_ids=[G["company"]])["result"] == 61000
    # the screen
    q = f"from={day}&to={day}&branch={G['b']['A']}"
    html = G["owner"].get(f"/expenses/overview?{q}").get_data(as_text=True)
    assert "Total sales (all payment types, after refunds)" in html
    assert "AED 310.00" in html and "AED 55.00" in html and "AED 255.00" in html and "not net profit" in html
    # Excel: the same figures
    wb = load_workbook(io.BytesIO(G["owner"].get(f"/expenses/overview.xlsx?{q}").data))
    summ = {r[0]: r[2] for r in wb["Summary"].iter_rows(min_row=2, values_only=True)}
    assert summ["Total sales, all payment types, after refunds (AED)"] == 310
    assert summ["Approved expenses (AED)"] == 55 and summ["Operating result = total sales - approved expenses (AED)"] == 255
    assert summ["Needs review, NOT included above (AED)"] == 5
    assert [(r[2], r[3], r[4]) for r in wb["By branch"].iter_rows(min_row=2, values_only=True)] == [(310, 55, 255)]
    # PDF: the same figures
    pdf = G["owner"].get(f"/expenses/overview.pdf?{q}").data
    assert pdf.startswith(b"%PDF-1.4") and b"310.00" in pdf and b"55.00" in pdf and b"255.00" in pdf and b"not net profit" in pdf
    # all branches in the files
    wb = load_workbook(io.BytesIO(G["owner"].get(f"/expenses/overview.xlsx?from={day}&to={day}").data))
    summ = {r[0]: r[2] for r in wb["Summary"].iter_rows(min_row=2, values_only=True)}
    assert (summ["Total sales, all payment types, after refunds (AED)"], summ["Approved expenses (AED)"]) == (710, 100)
    assert summ["Operating result = total sales - approved expenses (AED)"] == 610
    assert b"610.00" in G["owner"].get(f"/expenses/overview.pdf?from={day}&to={day}").data
    # owner only, and every export is recorded
    assert acc.get(f"/expenses/overview.xlsx?{q}").status_code == 403
    assert acc.get(f"/expenses/overview.pdf?{q}").status_code == 403
    assert len([h for h in ex.search_history(G["ws"], action="exported") if '"overview"' in h["detail"]]) == 4
    # the sales dashboard is unchanged and still opens
    assert G["owner"].get("/").status_code == 200


def test_gift_cards_count_when_spent_and_owner_classifications(on):
    G, (today_, tomorrow), pay = _sales_setup(on, days=(4, 3))
    o = owner_u(G)
    # day 1: a customer buys an AED 100 gift card with a card; day 2: spends AED 60 of it
    load = pay("A", "card", 10000, day=today_)
    spend = pay("A", "other", 6000, day=tomorrow, source="CARD", detail="Square gift card")
    # a bank transfer for a Example Co service counts; a transfer between our own accounts doesn't
    pay("A", "other", 20000, day=tomorrow, source="EXTERNAL", ext_type="BANK_TRANSFER", detail="Other payment: Bank transfer")
    own = pay("B", "other", 99900, day=tomorrow, source="EXTERNAL", ext_type="BANK_TRANSFER", detail="Other payment: Bank transfer")
    # until the owner says what it was, the load is an ordinary card payment
    assert finance.sales_vs_expenses(o, today_, today_)["sales"] == 10000
    r = post(G["owner"], "/expenses/sales/classify", payment_id=load, kind="gift_card_load", reason="Gift card GC-1001")
    assert r.status_code == 302
    post(G["owner"], "/expenses/sales/classify", payment_id=own, kind="internal_transfer", reason="Moved to savings")
    day1 = finance.sales_vs_expenses(o, today_, today_)
    day2 = finance.sales_vs_expenses(o, tomorrow, tomorrow)
    assert day1["sales"] == 0 and day1["sales_detail"]["net_gift_card_load"] == 10000      # AED 0 in sales today
    assert day2["sales_detail"]["net_gift_card"] == 6000                                    # AED 60 when spent
    assert day2["sales"] == 6000 + 20000 and day2["sales_detail"]["net_internal_transfer"] == 99900
    # a refund back to the gift card is deducted once, from the gift card sale
    pay("A", "other", 1000, "refunds", day=tomorrow, payment_id=spend)
    day2 = finance.sales_vs_expenses(o, tomorrow, tomorrow)
    assert day2["sales_detail"]["net_gift_card"] == 5000 and day2["sales"] == 25000
    # a refund of the gift card load itself changes nothing in sales
    pay("A", "card", 10000, "refunds", day=tomorrow, payment_id=load)
    assert finance.sales_vs_expenses(o, tomorrow, tomorrow)["sales"] == 25000
    # the owner can send something to Needs review: it is left out until classified
    post(G["owner"], "/expenses/sales/classify", payment_id=spend, kind="needs_review", reason="check this one")
    d2 = finance.sales_vs_expenses(o, tomorrow, tomorrow)
    assert d2["sales"] == 20000 and d2["sales_detail"]["net_needs_review"] == 5000
    page = G["owner"].get(f"/expenses/sales/classify?from={tomorrow}&to={tomorrow}&show=review").get_data(as_text=True)
    assert spend in page and own not in page
    post(G["owner"], "/expenses/sales/classify", payment_id=spend, kind="clear")
    assert finance.sales_vs_expenses(o, tomorrow, tomorrow)["sales"] == 25000
    # every classification is in the history, with who and why
    h = ex.search_history(G["ws"], action="sale_classified")
    assert len(h) == 4 and {x["email"] for x in h} == {"owner@example.com"} and any("GC-1001" in x["reason"] for x in h)
    # a reason is needed to leave a payment out; only the owner classifies
    r = G["owner"].post("/expenses/sales/classify", data={"csrf": csrf(G["owner"]), "payment_id": spend,
                                                          "kind": "internal_transfer"}, follow_redirects=True)
    assert b"Give a short reason" in r.data
    acc = member(G, "accountant@example.com", "accountant", "AB")
    assert acc.get("/expenses/sales/classify").status_code == 403
    assert post(acc, "/expenses/sales/classify", payment_id=spend, kind="internal_transfer", reason="x y z").status_code == 403
    # the sales dashboard's own figures don't change with classifications
    with db.as_user(G["ws"]):
        rows = reports.daily_rows(None, None, today_, today_, include_hidden=True)
    assert sum(int(r["card"] * 100) for r in rows) == 10000


# ---- 3b. manage partners ---------------------------------------------------------------------------
def test_manage_partners_rename_archive_delete_and_split(group):
    G = group
    o = owner_u(G)
    cid = G["company"]
    owner = G["owner"]
    for n, sh in (("Partner A", "40"), ("Partner B", "40"), ("Typo Entry", "20")):
        finance.add_partner(o, {"company_id": str(cid), "name": n, "share": sh})
    pa, pb, typo = finance.partners(G["ws"], cid)
    finance.record_partner_move(o, {"partner_id": str(pa["id"]), "amount": "100", "move_date": "2026-11-05"})
    finance.reconcile(o, {"company_id": str(cid), "as_of": "2026-10-31", "total_profit": "1000", "retained": "0", "agreed": "1",
                          **{f"opening_{p['id']}": "0" for p in (pa, pb, typo)}})
    agreed = [p["share"] for p in finance.partner_summary(o, cid)["partners"]]
    assert agreed == [40000, 40000, 20000]
    # the company is jointly owned 50/50: flagged, balances hidden
    finance.set_joint_ownership(o, cid, True)
    page = owner.get(f"/expenses/partners?company={cid}").get_data(as_text=True)
    assert "Owner review needed" in page and "Manage partners" in page
    # only the owner can open the screen
    acc = member(G, "accountant@example.com", "accountant", "A")
    assert acc.get(f"/expenses/partners/manage?company={cid}").status_code == 403
    # correct a name: records stay
    post(owner, "/expenses/partners/manage", what="rename", company_id=cid, partner_id=pa["id"], name="Partner A Renamed")
    assert finance.partners(G["ws"], cid)[0]["name"] == "Partner A Renamed"
    # a partner with agreed balances can't be deleted
    r = owner.post("/expenses/partners/manage", data={"csrf": csrf(owner), "what": "delete", "company_id": cid,
                                                      "partner_id": typo["id"], "reason": "mistake"}, follow_redirects=True)
    assert b"Archive the partner instead" in r.data and len(finance.partners(G["ws"], cid)) == 3
    # change the split: preview first, nothing saved
    form_ = {"what": "shares", "company_id": cid, f"share_{pa['id']}": "50", f"share_{pb['id']}": "50",
             f"archive_{typo['id']}": "1", "effective_date": "2026-11-01", "reason": "Typo entry was never a partner",
             "preview": "1"}
    html = post(owner, "/expenses/partners/manage", **form_).get_data(as_text=True)
    assert "Proposed split" in html and "Confirm and save" in html and "100.0%" in html
    assert [p["share_bp"] for p in finance.partners(G["ws"], cid)] == [4000, 4000, 2000]
    # a date on or before the agreed figures is refused (they stay as agreed)
    html = post(owner, "/expenses/partners/manage", **dict(form_, effective_date="2026-10-31")).get_data(as_text=True)
    assert "stay as agreed" in html and "Confirm and save" not in html
    # shares that don't make 50/50 are refused
    html = post(owner, "/expenses/partners/manage", **dict(form_, **{f"share_{pa['id']}": "60"})).get_data(as_text=True)
    assert "not 100%" in html and "Confirm and save" not in html
    # confirm
    form_.pop("preview")
    assert post(owner, "/expenses/partners/manage", **dict(form_, confirm="1")).status_code == 302
    ps = finance.partners(G["ws"], cid)
    assert [(p["share_bp"], bool(p["archived_at"])) for p in ps] == [(5000, False), (5000, False), (0, True)]
    s = finance.partner_summary(o, cid)
    assert not s["review"] and s["setup_changed"]                        # fixed, but awaiting new agreed figures
    assert all(p["available"] is None for p in s["partners"])
    assert [p["share"] for p in s["partners"]] == agreed                  # earlier agreed figures untouched
    assert "Awaiting reconciliation" in owner.get(f"/expenses/partners?company={cid}").get_data(as_text=True)
    assert len(finance.partner_usage(ps[0]) and db.conn().execute(
        "SELECT * FROM exp_partner_moves WHERE partner_id=?", (pa["id"],)).fetchall()) == 1     # withdrawal kept
    # the owner records the agreed figures for the corrected setup: balances come back
    finance.reconcile(o, {"company_id": str(cid), "as_of": "2026-11-30", "total_profit": "100.01", "retained": "0",
                          "agreed": "1", **{f"opening_{p['id']}": "0" for p in ps[:2]}})
    s = finance.partner_summary(o, cid)
    assert not s["setup_changed"] and [p["share"] for p in s["partners"][:2]] == [5001, 5000]
    assert s["partners"][2]["p"]["archived_at"] and s["partners"][2]["share"] == 0
    # an unused entry created by mistake can be deleted, with a reason
    finance.add_partner(o, {"company_id": str(cid), "name": "Oops", "share": "0"}) if False else None
    other = ex.add_company(G["ws"], "Other Co")
    finance.add_partner(o, {"company_id": str(other), "name": "Oops", "share": "10"})
    oops = finance.partners(G["ws"], other)[0]
    post(owner, "/expenses/partners/manage", what="delete", company_id=other, partner_id=oops["id"], reason="Created by mistake")
    assert finance.partners(G["ws"], other) == []
    # every change is logged and can't be edited
    kinds = [r["kind"] for r in finance.setup_log(G["ws"], cid)]
    assert {"renamed", "shares", "designation", "added"} <= set(kinds)
    with pytest.raises(sqlite3.DatabaseError):
        db.conn().execute("UPDATE exp_partner_setup_log SET reason='x'")
    assert ex.search_history(G["ws"], action="partner_shares_changed")


def test_legacy_agreed_figures_keep_the_old_split_after_a_change(group):
    G = group
    o = owner_u(G)
    cid = G["company"]
    for n, sh in (("A", "60"), ("B", "40")):
        finance.add_partner(o, {"company_id": str(cid), "name": n, "share": sh})
    ps = finance.partners(G["ws"], cid)
    db.conn().execute("INSERT INTO exp_reconciliations(workspace_id, company_id, as_of, total_profit_fils, retained_fils, "
                      "openings, note, agreed_by, agreed_email, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (G["ws"], cid, "2026-10-31", 100000, 0, json.dumps({str(p["id"]): 0 for p in ps}), "", G["ws"],
                       "owner@example.com", db.now_iso()))
    finance.ownership_change(o, cid, {f"share_{ps[0]['id']}": "50", f"share_{ps[1]['id']}": "50",
                                      "effective_date": "2026-11-01", "reason": "New agreement"}, confirm=True)
    s = finance.partner_summary(o, cid)
    assert [p["share"] for p in s["partners"]] == [60000, 40000]           # as agreed then, not recalculated


def test_other_statements_export_to_excel_and_pdf(group):
    G = group
    acc = member(G, "accountant@example.com", "accountant", "A")
    mgr = member(G, "manager@example.com", "manager", "A")
    finance.give_advance(auth.get_user(acc.uid), {"employee_name": "Sami", "branch_id": str(G["b"]["A"]), "amount": "1234.56",
                                                  "given_date": "2026-11-01", "method": "cash"})
    for path in ("/expenses/advances", "/expenses/periods"):
        x = acc.get(path + ".xlsx")
        assert x.status_code == 200 and load_workbook(io.BytesIO(x.data))
        p = acc.get(path + ".pdf")
        assert p.status_code == 200 and p.data.startswith(b"%PDF")
        assert mgr.get(path + ".xlsx").status_code == 403 and mgr.get(path + ".pdf").status_code == 403
    wb = load_workbook(io.BytesIO(acc.get("/expenses/advances.xlsx").data))
    assert [r[4] for r in wb["Advances"].iter_rows(min_row=2, values_only=True)] == [1234.56]
    assert b"1,234.56" in acc.get("/expenses/advances.pdf").data
    assert acc.get(f"/expenses/partners.xlsx?company={G['company']}").status_code == 403      # no partner access
    assert G["owner"].get(f"/expenses/partners.pdf?company={G['company']}").status_code == 200


# ---- 6. recurring expenses and the activity history -------------------------------------------------
def _recurring(G, client, first, **extra):
    data = {"what": "add", "name": "Rent Mall Kiosk", "frequency": "monthly", "expense_date": first,
            "company_id": str(G["company"]), "category_id": str(G["cats"]["Rent"]), "amount": "5000", "supplier": "Mall LLC",
            "payment_method": "bank", "funded_by": "company", "description": "Monthly rent", "branch": [str(G["b"]["A"])],
            "split_method": "equal"}
    data.update(extra)
    assert post(client, "/expenses/recurring", **data).status_code == 302
    return db.conn().execute("SELECT * FROM exp_recurring WHERE workspace_id=? ORDER BY id DESC LIMIT 1", (G["ws"],)).fetchone()


def test_scheduler_makes_recurring_drafts_once_without_page_visits(group, monkeypatch):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    _recurring(G, mgr, "2026-09-05")
    monkeypatch.setattr(ex, "business_today", lambda: date(2026, 11, 10))
    assert scheduler._recurring_expenses() == 3                        # Sep, Oct, Nov: nobody opened a page
    assert scheduler._recurring_expenses() == 0                        # a restart or the next tick: nothing new
    # two runs at the same moment (the scheduler and a page visit)
    db.conn().execute("UPDATE exp_recurring SET next_date='2026-11-05' WHERE workspace_id=?", (G["ws"],))      # as if the run was interrupted
    out = []
    go = threading.Barrier(2)

    def run():
        go.wait()
        out.append(finance.run_recurring(G["ws"], date(2026, 11, 10)))
        conn = getattr(db._local, "conn", None)
        if conn is not None:
            conn.close(); db._local.conn = None
    ts = [threading.Thread(target=run) for _ in range(2)]
    [t.start() for t in ts]; [t.join() for t in ts]
    drafts = db.conn().execute("SELECT expense_date FROM expenses WHERE recurring_id IS NOT NULL AND workspace_id=? "
                               "ORDER BY expense_date", (G["ws"],)).fetchall()
    assert [d[0] for d in drafts] == ["2026-09-05", "2026-10-05", "2026-11-05"] and sum(out) == 0
    # switched off: the scheduler does nothing
    monkeypatch.setattr(config, "EXPENSES_ENABLED", False)
    monkeypatch.setattr(ex, "business_today", lambda: date(2027, 1, 10))
    assert scheduler._recurring_expenses() == 0


def test_missed_recurring_occurrences_are_kept_for_follow_up(group, monkeypatch):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    acc = member(G, "accountant@example.com", "accountant", "A")
    post(acc, "/expenses/periods", what="close", month="2026-10")
    _recurring(G, mgr, "2026-11-05")
    db.conn().execute("UPDATE exp_recurring SET next_date='2026-10-05' WHERE workspace_id=?", (G["ws"],))      # due in the closed month
    monkeypatch.setattr(ex, "business_today", lambda: date(2026, 11, 10))
    assert scheduler._recurring_expenses() == 1                        # November made; October could not be
    issues = finance.recurring_issues(auth.get_user(mgr.uid))
    assert [(i["due_date"], "closed" in i["reason"]) for i in issues] == [("2026-10-05", True)]
    assert "could not be made" in mgr.get("/expenses/recurring").get_data(as_text=True).lower()
    assert "2026-10-05" in G["owner"].get("/expenses/").get_data(as_text=True)
    assert ex.search_history(G["ws"], action="recurring_not_created")
    # the owner reopens October; Retry makes the draft and closes the follow-up
    post(G["owner"], "/expenses/periods", what="reopen", month="2026-10", reason="Rent draft for October")
    post(mgr, "/expenses/recurring", what="retry", id=issues[0]["id"])
    assert not finance.recurring_issues(auth.get_user(mgr.uid))
    assert db.conn().execute("SELECT COUNT(*) FROM expenses WHERE recurring_id IS NOT NULL AND workspace_id=?", (G["ws"],)).fetchone()[0] == 2
    # a person who loses the branch: the next occurrence is recorded, not lost
    set_branches(G, mgr, "manager", "B")
    monkeypatch.setattr(ex, "business_today", lambda: date(2026, 12, 10))
    assert scheduler._recurring_expenses() == 0
    issues = finance.recurring_issues(owner_u(G))
    assert [(i["due_date"], "your own branches" in i["reason"]) for i in issues] == [("2026-12-05", True)]


def test_activity_history_search_and_paging_beyond_200(group):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    acc = member(G, "accountant@example.com", "accountant", "A")
    post_expense(mgr, G, "A", supplier="Oldest supplier")
    first = last(G)
    decide(acc, first["id"], "approve")
    for i in range(260):
        audit.record("test_event", f"routine entry {i}", workspace_id=G["ws"])
    o = G["owner"]
    page1 = o.get("/activity").get_data(as_text=True)
    assert "Page 1 of" in page1
    total = audit.count(G["ws"])
    assert total > 260
    last_page = (total + 99) // 100
    old = o.get(f"/activity?page={last_page}").get_data(as_text=True)
    assert first["ref"] in old                                         # the oldest entries are still reachable
    found = o.get(f"/activity?text={first['ref']}").get_data(as_text=True)
    assert "approved" in found and "submitted" in found and "accountant@example.com" in found
    assert "member invited" in o.get("/activity?text=invited").get_data(as_text=True)          # access changes
    exp = o.get("/activity?source=expenses").get_data(as_text=True)
    assert "routine entry" not in exp and "access changed" in exp
    # members can't open it; expense amounts are not shown in the activity log
    assert mgr.get("/activity").status_code == 403
    assert "250.00" not in found
    # the protected expense history is unchanged and still verifies
    assert ex.verify_history(G["ws"]) == (True, None)
    assert o.get("/expenses/history?page=1").status_code == 200


def test_owner_alerts_reach_a_test_mailbox(group):
    G = group
    mailer.OUTBOX.clear()
    alerts.reset()
    member(G, "acc@example.com", "accountant", "A")                       # new approval privilege
    mgr = member(G, "m@example.com", "manager", "A")
    set_branches(G, mgr, "manager", "A", payroll=True)                    # new payroll privilege
    for _ in range(alerts.DENIALS_LIMIT):
        mgr.get("/expenses/people")
    for hook in backup.failure_hooks:
        hook("Last backup FAILED: test")
    owner_mail = [s for to, s, t in mailer.OUTBOX if to == "owner@example.com" and s.startswith("[")]
    assert sum("New privileges" in s for s in owner_mail) >= 1
    assert any("Repeated access denials" in s for s in owner_mail)
    assert any("Backup failed" in s for s in owner_mail)
    assert any(r["event"] == "owner_alert" for r in audit.search(G["ws"], "owner_alert"))


# ---- 7. restore an expense with its receipt versions --------------------------------------------------
def test_restore_expense_with_receipt_versions_history_and_shares(group, tmp_path, monkeypatch):
    G = group
    mgr = member(G, "manager@example.com", "manager", "AB")
    acc = member(G, "accountant@example.com", "accountant", "AB")
    post_expense(mgr, G, "AB", amount="100.01")
    e = last(G)
    decide(acc, e["id"], "return", "Wrong invoice attached")
    correct(mgr, G, e, "AB", amount="100.01", receipt=PDF2, change_note="Attached the right invoice", action="submit")
    decide(acc, e["id"], "approve")
    total_before = ex.report(owner_u(G), "2026-11-01", "2026-11-30")["total"]
    snap = backup._snapshot()                              # the copy the encrypted backup uploads
    restored = tmp_path / "restored.db"
    restored.write_bytes(snap)
    # switch the whole website to the restored copy (isolated test storage)
    saved = getattr(db._local, "conn", None)
    db._local.conn = None
    monkeypatch.setattr(config, "DB_PATH", restored)
    try:
        db.init()
        r = ex.get(G["ws"], e["id"])
        assert (r["ref"], r["status"], r["amount_fils"]) == (e["ref"], "approved", 10001)
        assert [a["amount_fils"] for a in ex.allocations(e["id"])] == [5001, 5000]
        assert [h["action"] for h in ex.history(e["id"]) if h["action"] != "receipt_opened"] == [
            "created", "submitted", "returned", "corrected", "resubmitted", "approved"]
        files = ex.receipts_of(e["id"])
        assert [f["version"] for f in files] == [1, 2]
        # the reviewer opens both restored receipt versions through the website
        assert acc.get(f"/expenses/{e['id']}/receipt/{files[0]['id']}").data.startswith(PDF)
        assert acc.get(f"/expenses/{e['id']}/receipt/{files[1]['id']}").data == PDF2
        assert ex.report(owner_u(G), "2026-11-01", "2026-11-30")["total"] == total_before == 10001
        assert ex.verify_history(G["ws"]) == (True, None)
    finally:
        c = getattr(db._local, "conn", None)
        if c is not None:
            c.close()
        db._local.conn = saved


# ---- 8. upgrading a populated database ---------------------------------------------------------------
def test_upgrade_of_a_populated_expense_database_keeps_figures(group, tmp_path, monkeypatch):
    """A copy of a database from before this change (synthetic records, no new columns or tables)
    upgrades in place, twice, without changing any historical figure."""
    G = group
    acc = member(G, "accountant@example.com", "accountant", "AB")
    post_expense(G["owner"], G, "AB", amount="9000")
    decide(acc, last(G)["id"], "approve")
    for n in ("A", "B"):
        finance.add_partner(owner_u(G), {"company_id": str(G["company"]), "name": n, "share": "50"})
    old = tmp_path / "before.db"
    old.write_bytes(backup._snapshot())
    o = sqlite3.connect(old)
    # make it look exactly like the previous version: no new tables, no new columns
    o.executescript("DROP TABLE IF EXISTS exp_recurring_issues; DROP TABLE IF EXISTS exp_post_tokens;"
                    "ALTER TABLE exp_companies DROP COLUMN ownership;")
    o.execute("DROP TRIGGER exp_reconciliations_no_update")
    o.execute("ALTER TABLE exp_reconciliations DROP COLUMN shares")
    o.commit()
    totals_before = o.execute("SELECT SUM(a.amount_fils) FROM exp_allocations a JOIN expenses e ON e.id=a.expense_id WHERE e.workspace_id=?", (G["ws"],)).fetchone()[0]
    events_before = o.execute("SELECT COUNT(*), MAX(hash) FROM exp_events WHERE workspace_id=?", (G["ws"],)).fetchone()
    o.close()
    saved = getattr(db._local, "conn", None)
    db._local.conn = None
    monkeypatch.setattr(config, "DB_PATH", old)
    try:
        db.init()
        db.init()                                       # safe to run again
        c = db.conn()
        cols = {r[1] for r in c.execute("PRAGMA table_info(exp_companies)")}
        assert "ownership" in cols and "shares" in {r[1] for r in c.execute("PRAGMA table_info(exp_reconciliations)")}
        assert c.execute("SELECT SUM(a.amount_fils) FROM exp_allocations a JOIN expenses e ON e.id=a.expense_id WHERE e.workspace_id=?", (G["ws"],)).fetchone()[0] == totals_before == 900000
        assert tuple(c.execute("SELECT COUNT(*), MAX(hash) FROM exp_events WHERE workspace_id=?", (G["ws"],)).fetchone()) == tuple(events_before)
        assert ex.verify_history(G["ws"]) == (True, None)
        assert all(r["ownership"] == "" for r in c.execute("SELECT * FROM exp_companies WHERE workspace_id=?", (G["ws"],)))
        assert ex.report(owner_u(G), "2026-11-01", "2026-11-30")["total"] == 900000
    finally:
        c = getattr(db._local, "conn", None)
        if c is not None:
            c.close()
        db._local.conn = saved
