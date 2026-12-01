"""Owner's Team page: Add accountant, Edit role and branches for people already on the team,
moving pending expenses to a new accountant, and owner-only checks."""
import re

from app import auth, db, expenses as ex, mailer
from app.web import app as flask_app
from tests.conftest import connect, csrf, make_user
from tests.test_expenses import group, member, on, post_expense  # noqa: F401  (fixtures)


def accept(email):
    token = re.search(r"/verify/([A-Za-z0-9_-]+)", [t for to, s, t in mailer.OUTBOX if to == email][-1]).group(1)
    m = flask_app.test_client()
    m.get(f"/verify/{token}")
    m.post(f"/verify/{token}", data={"csrf": csrf(m), "password": "member-pass-1", "password2": "member-pass-1"})
    assert m.post("/login", data={"csrf": csrf(m), "email": email, "password": "member-pass-1"}).status_code == 302
    m.uid = auth.user_by_email(email)["id"]
    return m


def shops_of(G):
    with db.as_user(G["ws"]):
        return {s["square_name"]: s["id"] for s in db.my_shops()}


def flashes(client):
    return client.get("/team").get_data(as_text=True)


def test_add_accountant_button_opens_invite_with_accountant_chosen(group):
    G = group
    connect(G["owner"], "MLDUBAI004", backfill_days=7)
    page = G["owner"].get("/team").get_data(as_text=True)
    assert "Add accountant" in page and "Sales shops" in page and "Expense branches" in page
    page = G["owner"].get("/team?add=accountant").get_data(as_text=True)
    assert re.search(r'<input type="radio" name="role" value="accountant" checked', page)
    assert "Invite an accountant" in page


def test_owner_invites_a_new_accountant_for_chosen_branches(group):
    G = group
    o = G["owner"]
    connect(o, "MLDUBAI004", backfill_days=7)
    r = o.post("/team/invite", data={"csrf": csrf(o), "email": "acc@example.com", "role": "accountant",
                                     "branch": [str(G["b"]["A"]), str(G["b"]["B"])]})
    assert r.status_code == 302
    assert "Accountant for Branch A and Branch B" in flashes(o)
    u = auth.user_by_email("acc@example.com")
    assert u["expense_role"] == "accountant" and not u["sales_access"] and not u["payroll_access"]
    assert ex.my_branch_ids(u) == {G["b"]["A"], G["b"]["B"]} and auth.member_shop_ids(u["id"]) == []
    acc = accept("acc@example.com")
    assert acc.get("/expenses/").status_code == 200
    assert acc.get("/team").status_code == 403
    # an expense role with no branches is refused before any email is sent
    n = len(mailer.OUTBOX)
    o.post("/team/invite", data={"csrf": csrf(o), "email": "x@example.com", "role": "accountant"})
    assert not auth.user_by_email("x@example.com") and len(mailer.OUTBOX) == n
    # an accountant with sales shops too: both saved
    marina = shops_of(G)["Al Noor - Dubai Marina"]
    o.post("/team/invite", data={"csrf": csrf(o), "email": "acc2@example.com", "role": "accountant",
                                 "shop": str(marina), "branch": str(G["b"]["C"]), "payroll": "1"})
    u2 = auth.user_by_email("acc2@example.com")
    assert u2["sales_access"] and auth.member_shop_ids(u2["id"]) == [marina] and u2["payroll_access"]
    assert not u2["partner_access"] and ex.my_branch_ids(u2) == {G["b"]["C"]}
    # the plain sales invitation still works exactly as before
    o.post("/team/invite", data={"csrf": csrf(o), "email": "sales@example.com", "shop": str(marina)})
    u3 = auth.user_by_email("sales@example.com")
    assert u3["sales_access"] and u3["expense_role"] is None and auth.member_shop_ids(u3["id"]) == [marina]


def test_existing_member_becomes_accountant_and_keeps_sales_shops(group):
    G = group
    o = G["owner"]
    connect(o, "MLDUBAI004", backfill_days=30)
    marina = shops_of(G)["Al Noor - Dubai Marina"]
    o.post("/team/invite", data={"csrf": csrf(o), "email": "staff@example.com", "shop": str(marina)})
    m = accept("staff@example.com")
    before = m.get("/?from=2000-01-01&to=2100-01-01").get_data(as_text=True)
    assert "Dubai Marina" in before and "Mall Kiosk" not in before
    assert "No expense access" in o.get("/team").get_data(as_text=True)
    page = o.get(f"/team/{m.uid}/access").get_data(as_text=True)
    assert "Sales shops" in page and "Al Noor - Dubai Marina" in page and "Expense branches" in page
    r = o.post(f"/team/{m.uid}/access", data={"csrf": csrf(o), "role": "accountant",
                                              "branch": [str(G["b"]["A"]), str(G["b"]["B"])], "partner": "1"})
    assert r.status_code == 302
    team = o.get("/team").get_data(as_text=True)
    assert "Accountant for Branch A and Branch B, with partner accounts access" in team
    assert "Their sales shops did not change" in team
    u = auth.user_by_email("staff@example.com")
    assert u["expense_role"] == "accountant" and u["sales_access"] and u["partner_access"] and not u["payroll_access"]
    assert auth.member_shop_ids(u["id"]) == [marina]
    assert ex.my_branch_ids(u) == {G["b"]["A"], G["b"]["B"]}
    assert m.get("/?from=2000-01-01&to=2100-01-01").get_data(as_text=True).count("Dubai Marina") >= 1
    assert m.get("/expenses/").status_code == 200
    # change role again: sales still untouched; removing the expense role keeps sales only
    o.post(f"/team/{m.uid}/access", data={"csrf": csrf(o), "role": "manager", "branch": str(G["b"]["C"])})
    u = auth.user_by_email("staff@example.com")
    assert u["expense_role"] == "manager" and ex.my_branch_ids(u) == {G["b"]["C"]} and not u["partner_access"]
    o.post(f"/team/{m.uid}/access", data={"csrf": csrf(o), "role": ""})
    u = auth.user_by_email("staff@example.com")
    assert u["expense_role"] is None and u["sales_access"] and auth.member_shop_ids(u["id"]) == [marina]
    assert "Dubai Marina" in m.get("/?from=2000-01-01&to=2100-01-01").get_data(as_text=True)
    # the history records who changed it
    acts = [r["detail"] for r in db.conn().execute(
        "SELECT detail FROM exp_events WHERE workspace_id=? AND action='access_changed'", (G["ws"],))]
    assert len(acts) == 3
    # the old Expenses -> People path still works
    o.post("/expenses/people", data={"csrf": csrf(o), "member_id": str(m.uid), "role": "accountant",
                                     "branch": str(G["b"]["A"]), "sales": "1"})
    u = auth.user_by_email("staff@example.com")
    assert u["expense_role"] == "accountant" and u["sales_access"] and auth.member_shop_ids(u["id"]) == [marina]


def test_only_the_owner_can_change_roles(group):
    G = group
    o = G["owner"]
    acc = member(G, "acc@example.com", "accountant", "A")
    mgr = member(G, "mgr@example.com", "manager", "B")
    for client in (acc, mgr):
        assert client.get("/team").status_code == 403
        assert client.get(f"/team/{mgr.uid}/access").status_code == 403
        assert client.post(f"/team/{mgr.uid}/access", data={"csrf": csrf(client), "role": "accountant",
                                                            "branch": str(G["b"]["B"])}).status_code == 403
        assert client.post(f"/team/{acc.uid}/move-pending", data={"csrf": csrf(client)}).status_code == 403
        assert client.post("/team/invite", data={"csrf": csrf(client), "email": "z@example.com", "role": "accountant",
                                                 "branch": str(G["b"]["A"])}).status_code == 403
    assert auth.user_by_email("mgr@example.com")["expense_role"] == "manager"
    assert not auth.user_by_email("z@example.com")
    # another owner can't touch this owner's people
    other, _ = make_user("other@example.com")
    assert other.get(f"/team/{mgr.uid}/access").status_code == 404
    other.post(f"/team/{mgr.uid}/access", data={"csrf": csrf(other), "role": "accountant", "branch": str(G["b"]["B"])})
    assert other.post(f"/team/{acc.uid}/move-pending", data={"csrf": csrf(other)}).status_code == 404
    assert auth.user_by_email("mgr@example.com")["expense_role"] == "manager"
    # a missing csrf token is refused
    assert o.post(f"/team/{mgr.uid}/access", data={"role": "accountant", "branch": str(G["b"]["B"])}).status_code in (400, 403)
    assert auth.user_by_email("mgr@example.com")["expense_role"] == "manager"


def pending_reviewers(G):
    return {r["id"]: r["reviewer_id"] for r in db.conn().execute(
        "SELECT id, reviewer_id FROM expenses WHERE workspace_id=? AND status='pending'", (G["ws"],))}


def test_move_pending_expenses_to_new_accountant(group):
    G = group
    o = G["owner"]
    mgr = member(G, "mgr@example.com", "manager", "ABC")
    future = member(G, "future@example.com", "manager", "A")     # will become the accountant
    ids = {}
    for key, kw in (("A", dict(branches="A")), ("AB", dict(branches="AB")), ("AC", dict(branches="AC")),
                    ("payroll", dict(branches="A", category="Salaries and wages")),
                    ("noreceipt", dict(branches="A", receipt=None, no_receipt="1", exception_reason="Taxi, no receipt"))):
        branches = kw.pop("branches")
        if key == "payroll":       # only someone with payroll access may enter a payroll expense
            o.post("/expenses/people", data={"csrf": csrf(o), "member_id": str(mgr.uid), "role": "manager",
                                             "branch": [str(G["b"][x]) for x in "ABC"], "payroll": "1"})
        post_expense(mgr, G, branches, **kw)
        ids[key] = db.conn().execute("SELECT MAX(id) FROM expenses").fetchone()[0]
    post_expense(future, G, "A")
    ids["own"] = db.conn().execute("SELECT MAX(id) FROM expenses").fetchone()[0]
    assert set(pending_reviewers(G).values()) == {G["ws"]}            # all waiting with the owner
    # make the existing member an accountant for A and B (no payroll)
    r = o.post(f"/team/{future.uid}/access", data={"csrf": csrf(o), "role": "accountant",
                                                   "branch": [str(G["b"]["A"]), str(G["b"]["B"])]})
    assert r.headers["Location"].endswith(f"/team/{future.uid}/access#move")
    page = o.get(f"/team/{future.uid}/access").get_data(as_text=True)
    assert "Assign 2 eligible pending expenses to this accountant" in page
    assert "2 pending expenses waiting with you could go to them" in o.get("/team").get_data(as_text=True)
    assert pending_reviewers(G)[ids["A"]] == G["ws"]                   # nothing moves until confirmed
    o.post(f"/team/{future.uid}/move-pending", data={"csrf": csrf(o)})
    assert "Assigned 2 pending expenses to future@example.com" in o.get("/team").get_data(as_text=True)
    rv = pending_reviewers(G)
    assert rv[ids["A"]] == rv[ids["AB"]] == future.uid
    for key in ("AC", "payroll", "noreceipt", "own"):                  # not all theirs / payroll / exception / own
        assert rv[ids[key]] == G["ws"], key
    moved = db.conn().execute("SELECT expense_id, user_id, detail FROM exp_events WHERE action='reassigned' "
                              "AND workspace_id=? ORDER BY expense_id", (G["ws"],)).fetchall()
    assert [m["expense_id"] for m in moved] == sorted([ids["A"], ids["AB"]]) and all(m["user_id"] == G["ws"] for m in moved)
    assert ex.verify_history(G["ws"])[0]
    # pressing it again moves nothing more
    o.post(f"/team/{future.uid}/move-pending", data={"csrf": csrf(o)})
    assert db.conn().execute("SELECT COUNT(*) FROM exp_events WHERE action='reassigned'").fetchone()[0] == 2
    # the accountant can now decide on a moved one; new eligible submissions go to them directly
    r = future.post(f"/expenses/{ids['A']}/decide", data={"csrf": csrf(future), "decision": "approve"})
    assert r.status_code == 302
    assert db.conn().execute("SELECT status FROM expenses WHERE id=?", (ids["A"],)).fetchone()[0] == "approved"
    post_expense(mgr, G, "B")
    new_id = db.conn().execute("SELECT MAX(id) FROM expenses").fetchone()[0]
    assert pending_reviewers(G)[new_id] == future.uid


def test_move_waits_until_the_accountant_accepts(group):
    G = group
    o = G["owner"]
    mgr = member(G, "mgr@example.com", "manager", "A")
    post_expense(mgr, G, "A")
    o.post("/team/invite", data={"csrf": csrf(o), "email": "acc@example.com", "role": "accountant",
                                 "branch": str(G["b"]["A"])})
    uid = auth.user_by_email("acc@example.com")["id"]
    assert "once they accept" in o.get(f"/team/{uid}/access").get_data(as_text=True).lower()
    o.post(f"/team/{uid}/move-pending", data={"csrf": csrf(o)})
    assert set(pending_reviewers(G).values()) == {G["ws"]}
    accept("acc@example.com")
    o.post(f"/team/{uid}/move-pending", data={"csrf": csrf(o)})
    assert set(pending_reviewers(G).values()) == {uid}


def test_every_role_and_access_choice_is_explained(group):
    G = group
    o = G["owner"]
    connect(o, "MLDUBAI004", backfill_days=7)
    page = o.get("/team?add=accountant").get_data(as_text=True)
    for text in list(ex.ROLE_HELP.values()) + list(ex.EXTRA_HELP.values()):
        assert text.replace("'", "&#39;") in page, text
    assert re.search(r'<input type="radio" name="role" value="accountant" checked', page)
    o.post("/team/invite", data={"csrf": csrf(o), "email": "acc@example.com", "role": "accountant",
                                 "branch": str(G["b"]["A"])})
    mail = [t for to, s, t in mailer.OUTBOX if to == "acc@example.com"][-1]
    assert "Your expense role: Accountant." in mail and ex.ROLE_HELP["accountant"] in mail
    acc = accept("acc@example.com")
    home = acc.get("/expenses/").get_data(as_text=True)
    assert ex.ROLE_HELP["accountant"].replace("'", "&#39;") in home
    page = o.get(f"/team/{acc.uid}/access").get_data(as_text=True)
    assert re.search(r'<input type="radio" name="role" value="accountant" checked', page)
    assert ex.EXTRA_HELP["partner"].replace("'", "&#39;") in page
    assert "What each role and access means" in o.get("/expenses/people").get_data(as_text=True)


def test_no_branches_yet_says_what_to_do(on):
    o, _ = make_user("owner@example.com")
    connect(o, "MLDUBAI004", backfill_days=7)
    page = o.get("/team").get_data(as_text=True)
    assert "No expense branches yet." in page and "add a company and at least one branch" in page
