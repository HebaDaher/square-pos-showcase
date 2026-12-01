"""Expense management phase 2: advances, reimbursements, month-end close and adjustments, partner
accounts, VAT, recurring expenses, duplicate detection, PDF export and sales vs expenses."""
import io
from datetime import date
from decimal import Decimal

import pytest

from app import auth, db, expenses as ex, finance, reports
from tests.conftest import connect, csrf
from tests.test_expenses import PDF, decide, form, group, last, member, on, post_expense  # noqa: F401 (fixtures)


def owner_u(G):
    return auth.get_user(G["ws"])


def post(client, path, **data):
    return client.post(path, data=dict(data, csrf=csrf(client)))


def total(G, *branches, dfrom="2026-11-01", dto="2026-11-30"):
    ids = [G["b"][x] for x in branches] or None
    return ex.report(owner_u(G), dfrom, dto, ids)["total"]


# ---- advances and reimbursements ----------------------------------------------------------------
def test_advance_is_not_an_expense_and_tracks_the_balance(group):
    G = group
    acc = member(G, "accountant@example.com", "accountant", "AB")
    mgr = member(G, "manager@example.com", "manager", "A")
    r = post(acc, "/expenses/advances", what="give", employee_name="Sami", branch_id=G["b"]["A"], amount="10000",
             given_date="2026-11-01", method="cash")
    assert r.status_code == 302
    adv = db.conn().execute("SELECT * FROM exp_advances WHERE workspace_id=?", (G["ws"],)).fetchone()
    assert adv["ref"].startswith("ADV-2026-") and total(G) == 0                       # giving money is not an expense
    for amt in ("5000", "2500"):
        post_expense(mgr, G, "A", amount=amt, funded_by="advance", advance_id=str(adv["id"]))
        decide(acc, last(G)["id"], "approve")
    post_expense(mgr, G, "A", amount="300", funded_by="advance", advance_id=str(adv["id"]))  # still waiting
    bal = finance.advance_balance(adv)
    assert (bal["given"], bal["spent"], bal["pending"], bal["balance"]) == (1000000, 750000, 30000, 250000)
    assert total(G) == 750000
    assert last(G)["employee_name"] == "Sami"
    # cash returned settles it; more than is left is refused
    assert b"Only" in acc.post("/expenses/advances", data={"csrf": csrf(acc), "what": "return", "advance_id": adv["id"],
                                                           "amount": "2600"}, follow_redirects=True).data
    post(acc, "/expenses/advances", what="return", advance_id=adv["id"], amount="2500", paid_date="2026-11-30")
    assert finance.advance_balance(adv)["balance"] == 0 and total(G) == 750000
    assert "Sami" in acc.get("/expenses/").get_data(as_text=True)          # pending 300 keeps it on the list
    # managers can't record or see advances
    assert mgr.get("/expenses/advances").status_code == 403
    assert post(mgr, "/expenses/advances", what="give", employee_name="x", branch_id=G["b"]["A"], amount="1",
                method="cash", given_date="2026-11-01").status_code == 403


def test_reimbursement_clears_what_is_owed_without_adding_to_expenses(group):
    G = group
    acc = member(G, "accountant@example.com", "accountant", "A")
    mgr = member(G, "manager@example.com", "manager", "A")
    post_expense(mgr, G, "A", amount="250", funded_by="personal", employee_name="Manager Mona")
    e = last(G)
    decide(acc, e["id"], "approve")
    e = last(G)
    assert finance.owed(e) == 25000 and total(G) == 25000
    assert [r["e"]["ref"] for r in finance.reimbursements_due(owner_u(G))] == [e["ref"]]
    assert post(mgr, f"/expenses/{e['id']}/reimburse", amount="250").status_code == 403     # can't pay themselves
    post(acc, f"/expenses/{e['id']}/reimburse", amount="100", paid_date="2026-11-20", method="bank")
    assert finance.owed(e) == 15000
    post(acc, f"/expenses/{e['id']}/reimburse", paid_date="2026-11-21", method="cash")          # the rest
    assert finance.owed(e) == 0 and total(G) == 25000 and finance.reimbursements_due(owner_u(G)) == []
    assert [h["action"] for h in ex.history(e["id"])][-2:] == ["reimbursement", "reimbursement"]
    assert "Paid back in full" in acc.get(f"/expenses/{e['id']}").get_data(as_text=True)


# ---- month-end close --------------------------------------------------------------------------
def test_closed_month_blocks_edits_and_adjustment_is_traced(group):
    G = group
    acc = member(G, "accountant@example.com", "accountant", "AB")
    mgr = member(G, "manager@example.com", "manager", "A")
    post_expense(mgr, G, "A", amount="1000")
    e = last(G)
    assert b"still has open expenses" in acc.post("/expenses/periods", data={"csrf": csrf(acc), "what": "close",
                                                                             "month": "2026-11"}, follow_redirects=True).data
    decide(acc, e["id"], "approve")
    post_expense(mgr, G, "A", amount="40", submit=False)
    post(mgr, f"/expenses/{last(G)['id']}/discard")
    post(acc, "/expenses/periods", what="close", month="2026-11", reason="Reconciled with bank")
    assert finance.is_closed(G["ws"], "2026-11")
    # routine entries for the closed month are refused
    r = post_expense(mgr, G, "A", amount="75")
    assert r.status_code == 400 and b"is closed" in r.data
    assert last(G)["amount_fils"] == 4000
    # only the owner authorises an adjustment or a reopening, always with a reason
    adj = dict(what="adjust", adj_date="2026-11-28", branch_id=G["b"]["A"], category_id=G["cats"]["Supplies"],
               direction="add", amount="75", expense_ref="", reason="Late invoice from ACE")
    assert post(acc, "/expenses/periods", **adj).status_code == 403
    assert post(acc, "/expenses/periods", what="reopen", month="2026-11", reason="x").status_code == 403
    before = total(G)
    post(G["owner"], "/expenses/periods", **dict(adj, reason=""))
    assert total(G) == before
    post(G["owner"], "/expenses/periods", **adj)
    post(G["owner"], "/expenses/periods", **dict(adj, direction="reduce", amount="10", expense_ref=e["ref"],
                                                   reason="Supplier credit note"))
    assert total(G) == before + 7500 - 1000
    assert total(G, "B") == 0
    j = finance.adjustments(G["ws"])
    assert [(x["amount_fils"], x["authorized_email"], x["reason"]) for x in j] == [
        (7500, "owner@example.com", "Late invoice from ACE"), (-1000, "owner@example.com", "Supplier credit note")]
    hist = ex.search_history(G["ws"], action="adjustment")
    assert len(hist) == 2 and {h["email"] for h in hist} == {"owner@example.com"}
    assert any(h["ref"] == e["ref"] for h in hist)                         # linked to the corrected expense
    # the report, Excel and PDF all show the adjusted total
    from openpyxl import load_workbook
    q = "from=2026-11-01&to=2026-11-30"
    wb = load_workbook(io.BytesIO(G["owner"].get(f"/expenses/reports.xlsx?{q}").data))
    assert round(wb["Summary"]["B3"].value * 100) == total(G)
    assert round(sum(r[8] for r in wb["Transactions"].iter_rows(min_row=2, values_only=True)) * 100) == total(G)
    assert ex.fmt(total(G)).encode() in G["owner"].get(f"/expenses/reports.pdf?{q}").data
    # reopening: reason needed; then a late invoice can be entered, and closing again lists what changed
    post(G["owner"], "/expenses/periods", what="reopen", month="2026-11", reason="")
    assert finance.is_closed(G["ws"], "2026-11")
    post(G["owner"], "/expenses/periods", what="reopen", month="2026-11", reason="Late rent invoice")
    assert not finance.is_closed(G["ws"], "2026-11")
    post_expense(mgr, G, "A", amount="300")
    late = last(G)
    decide(acc, late["id"], "approve")
    post(acc, "/expenses/periods", what="close", month="2026-11")
    import json
    closes = [r for r in finance.periods(G["ws"])[1] if r["action"] == "close"]
    assert json.loads(closes[0]["detail"])["affected_entries"] == [late["ref"]]
    log = [(r["action"], r["email"], r["reason"]) for r in reversed(finance.periods(G["ws"])[1])]
    assert log == [("close", "accountant@example.com", "Reconciled with bank"),
                   ("reopen", "owner@example.com", "Late rent invoice"), ("close", "accountant@example.com", "")]
    with pytest.raises(Exception):
        db.conn().execute("DELETE FROM exp_period_log")


# ---- partners -----------------------------------------------------------------------------------
def test_partner_balances_only_after_agreed_reconciliation(group):
    G = group
    o = G["owner"]
    cid = G["company"]
    post(o, "/expenses/partners", what="partner", company_id=cid, name="Partner One", share="50", manages="1")
    post(o, "/expenses/partners", what="partner", company_id=cid, name="Partner Two", share="50")
    assert b"more than 100%" in o.post("/expenses/partners", data={"csrf": csrf(o), "what": "partner", "company_id": cid,
                                                                   "name": "Three", "share": "10"}, follow_redirects=True).data
    p1, p2 = finance.partners(G["ws"], cid)
    post(o, "/expenses/partners", what="move", company_id=cid, partner_id=p1["id"], kind="withdrawal", amount="5000", move_date="2026-06-01")
    post(o, "/expenses/partners", what="move", company_id=cid, partner_id=p1["id"], kind="management_pay", amount="8000", move_date="2026-06-30")
    s = finance.partner_summary(owner_u(G), cid)
    assert s["reconciled"] is None and all(p["available"] is None for p in s["partners"])
    assert s["partners"][0]["withdrawals"] == 500000 and s["partners"][0]["management_pay"] == 800000
    assert "Awaiting reconciliation" in o.get("/expenses/partners").get_data(as_text=True)
    assert total(G, dfrom="2026-01-01", dto="2026-12-31") == 0             # withdrawals are not expenses
    # agreed figures need the confirmation tick
    rec = dict(what="reconcile", company_id=cid, as_of="2026-06-30", total_profit="100000", retained="20000",
               **{f"opening_{p1['id']}": "5000", f"opening_neg_{p1['id']}": "1", f"opening_{p2['id']}": "0"})
    post(o, "/expenses/partners", **rec)
    assert finance.partner_summary(owner_u(G), cid)["reconciled"] is None
    post(o, "/expenses/partners", **dict(rec, agreed="1"))
    post(o, "/expenses/partners", what="move", company_id=cid, partner_id=p2["id"], kind="withdrawal", amount="10000", move_date="2026-07-15")
    s = finance.partner_summary(owner_u(G), cid)
    assert s["distributable"] == 8000000
    one, two = s["partners"]
    assert one["share"] == two["share"] == 4000000
    assert one["available"] == -500000 + 4000000            # opening (owed 5,000 already withdrawn) + share
    assert two["available"] == 4000000 - 1000000            # share - withdrawal after the agreed date
    # restricted: an accountant or manager without partner access can't open it, even by link
    acc = member(G, "accountant@example.com", "accountant", "A")
    assert acc.get("/expenses/partners").status_code == 403
    assert post(acc, "/expenses/partners", what="move", company_id=cid, partner_id=p1["id"], amount="1", move_date="2026-07-01").status_code == 403
    db.conn().execute("UPDATE users SET partner_access=1 WHERE id=?", (acc.uid,))
    assert acc.get("/expenses/partners").status_code == 200
    assert post(acc, "/expenses/partners", **dict(rec, agreed="1")).status_code == 403
    assert len(db.conn().execute("SELECT * FROM exp_reconciliations WHERE workspace_id=?", (G["ws"],)).fetchall()) == 1  # owner only


# ---- VAT, duplicates, recurring ------------------------------------------------------------------
def test_vat_default_estimate_and_accountant_records_invoice_vat(group):
    G = group
    acc = member(G, "accountant@example.com", "accountant", "ABC")
    mgr = member(G, "manager@example.com", "manager", "A")
    # no VAT typed on a standard-rated purchase: estimated at the default 5%
    post_expense(G["owner"], G, "ABC", amount="105.00")
    e = last(G)
    assert (e["vat_fils"], e["vat_source"], e["vat_treatment"]) == (500, "estimated", "standard")
    # the accountant records the VAT actually on the invoice; the submitter can't
    assert post(G["owner"], f"/expenses/{e['id']}/vat", vat="4.76", vat_treatment="standard").status_code == 403
    post(acc, f"/expenses/{e['id']}/vat", vat="4.76", vat_treatment="standard")
    e = last(G)
    assert (e["vat_fils"], e["vat_source"]) == (476, "invoice")
    h = [x for x in ex.history(e["id"]) if x["action"] == "vat_recorded"][0]
    assert '"from_fils": 500' in h["detail"] and '"to_fils": 476' in h["detail"] and h["email"] == "accountant@example.com"
    decide(acc, e["id"], "approve")
    shares = ex.vat_shares([e["id"]])
    assert sorted(shares.values(), reverse=True) == [159, 159, 158] and sum(shares.values()) == 476
    rep = ex.report(owner_u(G), "2026-11-01", "2026-11-30")
    assert rep["vat"] == 476 and rep["vat_estimated"] == 0
    assert ex.report(owner_u(G), "2026-11-01", "2026-11-30", [G["b"]["C"]])["vat"] == 158
    # VAT typed by the submitter, zero-rated purchases, and a changed default rate
    post_expense(mgr, G, "A", amount="210", vat="10")
    assert (last(G)["vat_fils"], last(G)["vat_source"]) == (1000, "entered")
    post_expense(mgr, G, "A", amount="300", vat_treatment="zero")
    assert last(G)["vat_fils"] == 0
    r = post_expense(mgr, G, "A", amount="300", vat_treatment="exempt", vat="5")
    assert r.status_code == 400 and b"Only a standard-rated" in r.data
    assert post(mgr, "/expenses/setup", what="vat", rate="10").status_code == 403
    post(G["owner"], "/expenses/setup", what="vat", rate="10")
    assert ex.vat_rate_bp(G["ws"]) == 1000
    post_expense(mgr, G, "A", amount="110")
    assert last(G)["vat_fils"] == 1000
    r = post_expense(G["owner"], G, "A", amount="10", vat="10")
    assert r.status_code == 400 and b"VAT must be less" in r.data


def test_duplicates_are_caught_before_saving(group):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    post_expense(mgr, G, "A", amount="480", supplier="DEWA")
    first = last(G)
    r = post_expense(mgr, G, "A", amount="480", supplier=" dewa ", expense_date="2026-11-12")
    assert r.status_code == 400 and first["ref"].encode() in r.data and b"not a duplicate" in r.data
    assert last(G)["id"] == first["id"]
    post_expense(mgr, G, "A", amount="480", supplier="DEWA", expense_date="2026-11-12", confirm_not_duplicate="1")
    second = last(G)
    assert second["id"] != first["id"] and first["ref"] in second["duplicate_note"]
    assert "duplicate_confirmed" in [h["action"] for h in ex.history(second["id"])]
    # same receipt file, different supplier and amount: still flagged
    r = post_expense(mgr, G, "A", amount="12", supplier="Other", receipt=PDF, same_file="1")
    r2 = post_expense(mgr, G, "A", amount="13", supplier="Another", receipt=PDF, same_file="1")
    assert r.status_code == 302 and r2.status_code == 400 and b"already entered" in r2.data
    # far apart in time is not a duplicate (monthly bills)
    assert post_expense(mgr, G, "A", amount="480", supplier="DEWA", expense_date="2026-10-10").status_code == 302


def test_recurring_expenses_become_drafts_once(group):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    f = form(G, "A", amount="12000", receipt=None, supplier="Mall landlord", category="Rent")
    f.update(name="Rent branch A", frequency="monthly", expense_date="2026-08-31")
    f.pop("submit_token"); f.pop("action")
    assert post(mgr, "/expenses/recurring", **f).status_code == 302
    assert finance.run_recurring(G["ws"], today=date(2026, 10, 30)) == 2          # 31 Aug and 30 Sep
    assert finance.run_recurring(G["ws"], today=date(2026, 10, 30)) == 0
    assert finance.run_recurring(G["ws"], today=date(2026, 10, 31)) == 1          # back to the 31st
    rows = db.conn().execute("SELECT * FROM expenses WHERE workspace_id=? ORDER BY expense_date", (G["ws"],)).fetchall()
    assert [(r["expense_date"], r["status"], r["submitted_email"], r["amount_fils"]) for r in rows] == [
        ("2026-08-31", "draft", "manager@example.com", 1200000), ("2026-09-30", "draft", "manager@example.com", 1200000),
        ("2026-10-31", "draft", "manager@example.com", 1200000)]
    assert finance._next("2027-01-31", "monthly", 31) == "2027-02-28"
    assert finance._next("2027-02-28", "monthly", 31) == "2027-03-31"
    rid = finance.recurring(G["ws"])[0]["id"]
    post(mgr, "/expenses/recurring", what="stop", id=rid)
    assert finance.run_recurring(G["ws"], today=date(2026, 11, 28)) == 0
    # a payroll template can't be made by someone without payroll access
    f2 = dict(f, category_id=G["cats"]["Salaries and wages"], name="Salaries")
    assert post(mgr, "/expenses/recurring", **f2).status_code == 403


# ---- exports and the combined view -----------------------------------------------------------------
def test_pdf_export_matches_and_is_restricted(group):
    G = group
    acc = member(G, "accountant@example.com", "accountant", "AB")
    mgr = member(G, "manager@example.com", "manager", "A")
    post_expense(G["owner"], G, "AB", amount="9000")
    decide(acc, last(G)["id"], "approve")
    r = G["owner"].get(f"/expenses/reports.pdf?from=2026-11-01&to=2026-11-30&branch={G['b']['A']}")
    assert r.status_code == 200 and r.data.startswith(b"%PDF-1.4") and r.data.rstrip().endswith(b"%%EOF")
    assert b"4,500.00" in r.data and b"9,000.00" in r.data            # branch share and invoice total
    assert mgr.get("/expenses/reports.pdf").status_code == 403
    assert ex.search_history(G["ws"], action="exported")[0]["detail"].find('"pdf"') > 0


def test_sales_vs_expenses_uses_square_sales_and_approved_expenses(on):
    from tests.conftest import make_user
    owner, ouid = make_user("owner@example.com")
    connect(owner, "MLDUBAI004", backfill_days=30)
    ex.ensure_defaults(ouid)
    # the owner names the legal company, then chooses which Square shops belong to it
    cid = ex.add_company(ouid, "Example Trading LLC")
    shops = ex.square_shops_to_place(ouid)
    assert shops and not ex.branches(ouid)
    owner.post("/expenses/setup", data={"csrf": csrf(owner), "what": "import", "shop": [str(shops[0]["id"])]})
    assert not ex.branches(ouid)                                               # no company chosen: nothing made
    owner.post("/expenses/setup", data={"csrf": csrf(owner), "what": "import", "shop": [str(shops[0]["id"])],
                                        f"company_{shops[0]['id']}": str(cid)})
    br = ex.branches(ouid)
    assert [(b["name"], b["company_id"], b["shop_id"]) for b in br] == [(shops[0]["display_name"], cid, shops[0]["id"])]
    assert len(ex.square_shops_to_place(ouid)) == len(shops) - 1               # the others wait for the owner
    assert ex.import_shops(ouid, {shops[0]["id"]: cid}) == 0                    # nothing added twice
    G = {"owner": owner, "ws": ouid, "company": br[0]["company_id"], "b": {"A": br[0]["id"]},
         "cats": {c["name"]: c["id"] for c in ex.categories(ouid)}}
    acc = member(G, "accountant@example.com", "accountant", "A")
    today = date.today()
    post_expense(owner, G, "A", amount="123.45", expense_date=today.isoformat())
    decide(acc, last(G)["id"], "approve")
    dfrom, dto = today.replace(day=1).isoformat(), today.isoformat()
    ov = finance.sales_vs_expenses(auth.get_user(ouid), dfrom, dto)
    row = next(r for r in ov["rows"] if r["b"]["id"] == br[0]["id"])
    with db.as_user(ouid):
        want = sum(int(Decimal(r["net_cash_card"]) * 100) for r in reports.daily_rows(None, br[0]["shop_id"], dfrom, dto,
                                                                                         include_hidden=True))
    # the dashboard's net cash + card is still shown; total sales also count the other payment types
    d = row["detail"]
    assert d["net_cash_card"] == want
    assert row["sales"] == sum(d["net_" + k] for k in finance.COUNTED) >= want
    assert row["expenses"] == 12345 and row["result"] == row["sales"] - 12345
    page = owner.get(f"/expenses/overview?from={dfrom}&to={dto}").get_data(as_text=True)
    assert "not net profit" in page
    assert "Sales and expenses by branch" in page and f"Approved expenses: AED {ex.fmt(12345)}" in page  # the chart
    assert acc.get("/expenses/overview").status_code == 403
    # the sales dashboard itself still works for the owner
    assert owner.get("/").status_code == 200


def test_phase2_pages_open(group):
    G = group
    o = G["owner"]
    for path in ("/expenses/advances", "/expenses/periods", "/expenses/partners", "/expenses/recurring",
                 "/expenses/overview", "/expenses/reports.pdf", "/expenses/"):
        assert o.get(path).status_code == 200, path
