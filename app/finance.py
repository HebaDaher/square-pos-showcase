"""Phase 2 of expense management: advances (petty cash), employee reimbursements, month-end
close and adjustments, partner accounts, recurring expenses and duplicate detection.

Money rules that keep totals honest:
- Giving an employee an advance is NOT an expense. Only approved expenses are expenses.
  Advance balance = amount given - approved expenses paid from it - cash returned.
- An approved expense paid with personal funds is counted once as an expense and creates an
  amount owed to the employee. Paying them back reduces what is owed and never adds to totals.
- A partner withdrawal is a withdrawal against profit, never an operating expense.
- A closed month can't be changed by routine edits. Late invoices or corrections need the owner:
  reopen the month or record an adjustment, always with a reason; both stay in the history.
Every record here is append-only (database triggers), like the expense history."""
import json
from datetime import date, timedelta

from . import config, db
from . import expenses as ex

SCHEMA = """
CREATE TABLE IF NOT EXISTS exp_advances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    ref TEXT NOT NULL,
    employee_name TEXT NOT NULL,
    branch_id INTEGER NOT NULL,
    amount_fils INTEGER NOT NULL,
    given_date TEXT NOT NULL,
    method TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_by INTEGER NOT NULL,
    created_email TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (workspace_id, ref));

CREATE TABLE IF NOT EXISTS exp_settlements (       -- cash returned from an advance, or a reimbursement paid
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                          -- advance_return | reimbursement
    advance_id INTEGER,
    expense_id INTEGER,
    amount_fils INTEGER NOT NULL,
    paid_date TEXT NOT NULL,
    method TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_by INTEGER NOT NULL,
    created_email TEXT NOT NULL,
    created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS exp_period_log (        -- month close / reopen, newest row = current state
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    month TEXT NOT NULL,                         -- YYYY-MM
    action TEXT NOT NULL,                        -- close | reopen
    reason TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '{}',
    user_id INTEGER NOT NULL,
    email TEXT NOT NULL,
    at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS exp_adjustments (       -- owner-authorised change to a closed month's figures
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    ref TEXT NOT NULL,
    month TEXT NOT NULL,
    adj_date TEXT NOT NULL,
    branch_id INTEGER NOT NULL,
    category_id INTEGER NOT NULL,
    expense_id INTEGER,                          -- the expense it corrects, if any
    amount_fils INTEGER NOT NULL,                -- + adds to expenses, - reduces them
    reason TEXT NOT NULL,
    authorized_by INTEGER NOT NULL,
    authorized_email TEXT NOT NULL,
    created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS exp_partners (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    company_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    share_bp INTEGER NOT NULL DEFAULT 5000,      -- 50.00%
    manages INTEGER NOT NULL DEFAULT 0,          -- the partner who runs the business (management pay)
    created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS exp_partner_moves (     -- withdrawals and management compensation
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    company_id INTEGER NOT NULL,
    partner_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                          -- withdrawal | management_pay
    move_date TEXT NOT NULL,
    amount_fils INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_by INTEGER NOT NULL,
    created_email TEXT NOT NULL,
    created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS exp_reconciliations (   -- agreed figures; the newest one for a company is used
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    company_id INTEGER NOT NULL,
    as_of TEXT NOT NULL,                         -- figures agreed up to this date
    total_profit_fils INTEGER NOT NULL,
    retained_fils INTEGER NOT NULL,              -- kept in the business for expansion
    openings TEXT NOT NULL,                      -- JSON {partner_id: opening balance fils}
    note TEXT NOT NULL DEFAULT '',
    agreed_by INTEGER NOT NULL,
    agreed_email TEXT NOT NULL,
    created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS exp_recurring (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    template TEXT NOT NULL,                      -- JSON: the expense form fields
    frequency TEXT NOT NULL,                     -- weekly | monthly | yearly
    next_date TEXT NOT NULL,
    owner_user_id INTEGER NOT NULL,              -- whose drafts they become
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS exp_recurring_issues (  -- an occurrence that could not become a draft: kept for follow-up
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    recurring_id INTEGER NOT NULL,
    due_date TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',         -- open | resolved
    attempts INTEGER NOT NULL DEFAULT 1,
    first_at TEXT NOT NULL,
    last_at TEXT NOT NULL,
    expense_id INTEGER,                          -- the draft made when it was resolved
    UNIQUE (recurring_id, due_date));

CREATE TABLE IF NOT EXISTS exp_partner_setup_log ( -- every change to a company's partners (append only)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    company_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                          -- added | renamed | shares | deleted | designation
    effective_date TEXT,
    reason TEXT NOT NULL DEFAULT '',
    before TEXT NOT NULL DEFAULT '{}',           -- JSON
    after TEXT NOT NULL DEFAULT '{}',            -- JSON
    last_reconciliation_id INTEGER,              -- the newest agreed figures when the change was made
    user_id INTEGER NOT NULL,
    email TEXT NOT NULL,
    at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS exp_sale_classes (     -- the owner's classification of a Square payment (sales tables untouched)
    payment_id TEXT PRIMARY KEY,
    workspace_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                          -- sale | gift_card_load | internal_transfer | needs_review
    reason TEXT NOT NULL DEFAULT '',
    user_id INTEGER NOT NULL,
    email TEXT NOT NULL,
    at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS exp_post_tokens (       -- one per payment form: a double click or retry posts once
    workspace_id INTEGER NOT NULL,
    token TEXT NOT NULL,
    kind TEXT NOT NULL,
    record_id INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (workspace_id, token));
"""
_PROTECT = ("exp_advances", "exp_settlements", "exp_period_log", "exp_adjustments", "exp_partner_moves",
            "exp_reconciliations", "exp_partner_setup_log")
TRIGGERS = "".join(
    f"CREATE TRIGGER IF NOT EXISTS {t}_no_update BEFORE UPDATE ON {t} BEGIN SELECT RAISE(ABORT, 'financial records cannot be changed'); END;\n"
    f"CREATE TRIGGER IF NOT EXISTS {t}_no_delete BEFORE DELETE ON {t} BEGIN SELECT RAISE(ABORT, 'financial records cannot be deleted'); END;\n"
    for t in _PROTECT)
EXPENSE_COLUMNS = ["ALTER TABLE expenses ADD COLUMN advance_id INTEGER",
                   "ALTER TABLE expenses ADD COLUMN recurring_id INTEGER",
                   "ALTER TABLE expenses ADD COLUMN duplicate_note TEXT NOT NULL DEFAULT ''",
                   "ALTER TABLE exp_receipts ADD COLUMN store_name TEXT NOT NULL DEFAULT 'local'",   # local | s3
                   "ALTER TABLE exp_receipts ADD COLUMN store_version TEXT",                      # S3 version id
                   "ALTER TABLE expenses ADD COLUMN vat_treatment TEXT NOT NULL DEFAULT 'standard'",
                   "ALTER TABLE expenses ADD COLUMN vat_source TEXT NOT NULL DEFAULT 'entered'",
                   # partner accounts: '' = as set up by the owner | joint_50_50 = two partners, 50% each
                   "ALTER TABLE exp_companies ADD COLUMN ownership TEXT NOT NULL DEFAULT ''",
                   # each partner's share of distributable profit in whole fils, fixed when the figures are agreed
                   "ALTER TABLE exp_reconciliations ADD COLUMN shares TEXT",
                   # archived partners keep all their records but take no part in new figures
                   "ALTER TABLE exp_partners ADD COLUMN archived_at TEXT"]
JOINT = "joint_50_50"
POSTING_ACTIONS = {"advance_given": "advance given", "advance_return": "cash returned from advance",
                   "reimbursement": "reimbursement", "partner_withdrawal": "partner withdrawal",
                   "partner_management_pay": "management compensation"}
DUP_DAYS = 3
FREQ = {"weekly": "Every week", "monthly": "Every month", "yearly": "Every year"}


def init_schema(c):
    import sqlite3
    c.executescript(SCHEMA + TRIGGERS)
    for m in EXPENSE_COLUMNS:
        try:
            c.execute(m)
        except sqlite3.OperationalError:
            pass


def _txt(v, n=500):
    return str(v or "").strip()[:n]


def _date(v, what="date"):
    try:
        return date.fromisoformat(_txt(v, 10)).isoformat()
    except ValueError:
        raise ex.ExpenseError(f"Choose the {what}.")


def _need(u, roles, msg):
    if ex.role_of(u) not in roles:
        raise ex.Denied(msg)


# ---- month-end close --------------------------------------------------------------------
def month_of(d):
    return str(d)[:7]


def is_closed(ws, month):
    r = db.conn().execute("SELECT action FROM exp_period_log WHERE workspace_id=? AND month=? ORDER BY id DESC LIMIT 1",
                          (ws, month)).fetchone()
    return bool(r and r["action"] == "close")


def check_open(ws, d):
    """Every financial posting (expenses, advances, cash returned, reimbursements, partner
    withdrawals and management pay) is checked against the month of its own effective date."""
    if is_closed(ws, month_of(d)):
        raise ex.ExpenseError(f"{month_of(d)} is closed. Ask the owner to reopen it (with a reason) on the Month-end "
                              f"page, or to record an adjustment.")


def periods(ws):
    rows = db.conn().execute("SELECT * FROM exp_period_log WHERE workspace_id=? ORDER BY id DESC", (ws,)).fetchall()
    state = {}
    for r in rows:
        state.setdefault(r["month"], r)
    return state, rows


def close_month(u, month, reason=""):
    """Accountant or owner, after reconciliation. Refused while the month has open items."""
    _need(u, ("owner", "accountant"), "Only an accountant or the owner can close a month.")
    ws = ex.ws_of(u)
    try:
        date.fromisoformat(month + "-01")
    except ValueError:
        raise ex.ExpenseError("Choose the month to close.")
    if is_closed(ws, month):
        return
    open_items = db.conn().execute(
        "SELECT ref FROM expenses WHERE workspace_id=? AND substr(expense_date,1,7)=? AND status IN ('pending','needs_correction','draft')",
        (ws, month)).fetchall()
    if open_items:
        raise ex.ExpenseError(f"{month} still has open expenses: {', '.join(r['ref'] for r in open_items[:10])}. "
                              "Decide or discard them first.")
    last_reopen = db.conn().execute("SELECT detail FROM exp_period_log WHERE workspace_id=? AND month=? AND action='reopen' "
                                    "ORDER BY id DESC LIMIT 1", (ws, month)).fetchone()
    affected = []
    if last_reopen:                            # what changed while it was open again
        since = json.loads(last_reopen["detail"]).get("history_id", 0)
        affected = [r["ref"] for r in db.conn().execute(
            "SELECT ref FROM exp_events WHERE workspace_id=? AND id>? AND expense_id IN "
            "(SELECT id FROM expenses WHERE workspace_id=? AND substr(expense_date,1,7)=?) GROUP BY ref ORDER BY MIN(id)",
            (ws, since, ws, month))]
        marks = ",".join("?" * len(POSTING_ACTIONS))
        for r in db.conn().execute(f"SELECT action, detail FROM exp_events WHERE workspace_id=? AND id>? AND action IN ({marks}) "
                                   "ORDER BY id", [ws, since] + list(POSTING_ACTIONS)):
            det = json.loads(r["detail"] or "{}")       # advances, cash returns, reimbursements, partner movements
            when = det.get("date") or det.get("paid_date") or ""
            if month_of(when) == month:
                label = f"{det.get('advance') or det.get('for') or det.get('partner') or ''} ({POSTING_ACTIONS[r['action']]} {when})".strip()
                if label not in affected:
                    affected.append(label)
    approved = db.conn().execute("SELECT COALESCE(SUM(amount_fils),0) FROM expenses WHERE workspace_id=? AND "
                                 "status='approved' AND substr(expense_date,1,7)=?", (ws, month)).fetchone()[0]
    detail = {"approved_total_fils": approved, "affected_entries": affected}
    with ex.tx() as c:
        c.execute("INSERT INTO exp_period_log(workspace_id, month, action, reason, detail, user_id, email, at) "
                  "VALUES (?,?,?,?,?,?,?,?)", (ws, month, "close", _txt(reason), json.dumps(detail), u["id"], u["email"], db.now_iso()))
        ex.event(ws, u, "month_closed", reason=reason, detail=dict(detail, month=month))


def reopen_month(u, month, reason):
    _need(u, ("owner",), "Only the owner can reopen a closed month.")
    ws = ex.ws_of(u)
    reason = _txt(reason, 1000)
    if len(reason) < 3:
        raise ex.ExpenseError("Give the reason for reopening the month.")
    if not is_closed(ws, month):
        raise ex.ExpenseError(f"{month} is not closed.")
    with ex.tx() as c:
        last = c.execute("SELECT COALESCE(MAX(id),0) FROM exp_events WHERE workspace_id=?", (ws,)).fetchone()[0]
        c.execute("INSERT INTO exp_period_log(workspace_id, month, action, reason, detail, user_id, email, at) "
                  "VALUES (?,?,?,?,?,?,?,?)", (ws, month, "reopen", reason, json.dumps({"history_id": last}), u["id"],
                                               u["email"], db.now_iso()))
        ex.event(ws, u, "month_reopened", reason=reason, detail={"month": month})


def add_adjustment(u, form):
    """An owner-authorised correction to a closed month (late invoice, wrong amount...)."""
    _need(u, ("owner",), "Only the owner can authorise an adjustment to a closed month.")
    ws = ex.ws_of(u)
    d = _date(form.get("adj_date"), "date the adjustment belongs to")
    if not is_closed(ws, month_of(d)):
        raise ex.ExpenseError("Adjustments are for closed months. For an open month, enter or correct the expense itself.")
    reason = _txt(form.get("reason"), 1000)
    if len(reason) < 3:
        raise ex.ExpenseError("Give the reason for the adjustment.")
    b = _txt(form.get("branch_id"), 12)
    if not b.isdigit() or int(b) not in {x["id"] for x in ex.branches(ws)}:
        raise ex.ExpenseError("Choose the branch.")
    cat = _txt(form.get("category_id"), 12)
    if not cat.isdigit() or not ex._category(ws, int(cat)):
        raise ex.ExpenseError("Choose the category.")
    sign = -1 if form.get("direction") == "reduce" else 1
    amount = sign * ex.parse_fils(form.get("amount"))
    eid = None
    ref_e = _txt(form.get("expense_ref"), 30)
    if ref_e:
        row = db.conn().execute("SELECT id FROM expenses WHERE workspace_id=? AND ref=?", (ws, ref_e)).fetchone()
        if not row:
            raise ex.ExpenseError(f"No expense with reference {ref_e}.")
        eid = row["id"]
    with ex.tx() as c:
        n = c.execute("SELECT COUNT(*) FROM exp_adjustments WHERE workspace_id=?", (ws,)).fetchone()[0] + 1
        ref = f"ADJ-{d[:4]}-{n:04d}"
        aid = c.execute("INSERT INTO exp_adjustments(workspace_id, ref, month, adj_date, branch_id, category_id, expense_id, "
                        "amount_fils, reason, authorized_by, authorized_email, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (ws, ref, month_of(d), d, int(b), int(cat), eid, amount, reason, u["id"], u["email"],
                         db.now_iso())).lastrowid
        ex.event(ws, u, "adjustment", ex.get(ws, eid) if eid else None, reason=reason,
                 detail={"adjustment": ref, "month": month_of(d), "branch_id": int(b), "amount_fils": amount})
    return aid


def visible_adjustments(u, dfrom=None, dto=None):
    """Adjustments this person may see: their branches only, payroll categories only with payroll access."""
    rows = adjustments(ex.ws_of(u), dfrom, dto, None if ex.role_of(u) == "owner" else ex.my_branch_ids(u))
    return [j for j in rows if ex.can_payroll(u) or not j["restricted"]]


def adjustments(ws, dfrom=None, dto=None, branch_ids=None):
    q, a = ("SELECT j.*, b.name AS branch_name, b.company_id, c.name AS company_name, k.name AS category, k.restricted "
            "FROM exp_adjustments j JOIN exp_branches b ON b.id=j.branch_id JOIN exp_companies c ON c.id=b.company_id "
            "JOIN exp_categories k ON k.id=j.category_id WHERE j.workspace_id=?"), [ws]
    if dfrom:
        q += " AND j.adj_date BETWEEN ? AND ?"; a += [dfrom, dto]
    rows = db.conn().execute(q + " ORDER BY j.adj_date, j.id", a).fetchall()
    if branch_ids is not None:
        rows = [r for r in rows if r["branch_id"] in branch_ids]
    return rows


# ---- advances and reimbursements ------------------------------------------------------------
def give_advance(u, form):
    _need(u, ("owner", "accountant"), "Only an accountant or the owner can record an advance.")
    ws = ex.ws_of(u)
    name = _txt(form.get("employee_name"), 120)
    if not name:
        raise ex.ExpenseError("Enter the employee's name.")
    b = _txt(form.get("branch_id"), 12)
    if not b.isdigit() or int(b) not in ex.my_branch_ids(u):
        raise ex.Denied("Choose one of your branches.")
    amount = ex.parse_fils(form.get("amount"))
    d = _date(form.get("given_date"), "date the money was given")
    method = _txt(form.get("method"), 20)
    if method not in ex.PAYMENT_METHODS:
        raise ex.ExpenseError("Choose how the money was given.")
    check_open(ws, d)
    with ex.tx() as c:
        done = _token_used(c, ws, form)
        if done:
            return done
        n = c.execute("SELECT COUNT(*) FROM exp_advances WHERE workspace_id=?", (ws,)).fetchone()[0] + 1
        ref = f"ADV-{d[:4]}-{n:04d}"
        aid = c.execute("INSERT INTO exp_advances(workspace_id, ref, employee_name, branch_id, amount_fils, given_date, method, "
                        "note, created_by, created_email, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (ws, ref, name, int(b), amount, d, method, _txt(form.get("note")), u["id"], u["email"],
                         db.now_iso())).lastrowid
        _token_save(c, ws, form, "advance", aid)
        ex.event(ws, u, "advance_given", detail={"advance": ref, "employee": name, "amount_fils": amount, "branch_id": int(b),
                                                 "date": d})
    return aid


def advance_balance(a):
    """given, spent (approved expenses), pending (not yet decided), returned, balance."""
    c = db.conn()
    spent = c.execute("SELECT COALESCE(SUM(amount_fils),0) FROM expenses WHERE advance_id=? AND status='approved'",
                      (a["id"],)).fetchone()[0]
    pending = c.execute("SELECT COALESCE(SUM(amount_fils),0) FROM expenses WHERE advance_id=? AND status IN "
                        "('pending','needs_correction','draft')", (a["id"],)).fetchone()[0]
    returned = c.execute("SELECT COALESCE(SUM(amount_fils),0) FROM exp_settlements WHERE advance_id=? AND kind='advance_return'",
                         (a["id"],)).fetchone()[0]
    return {"given": a["amount_fils"], "spent": spent, "pending": pending, "returned": returned,
            "balance": a["amount_fils"] - spent - returned}


def advances(u, open_only=False):
    ws = ex.ws_of(u)
    mine = ex.my_branch_ids(u)
    rows = db.conn().execute("SELECT a.*, b.name AS branch_name FROM exp_advances a JOIN exp_branches b ON b.id=a.branch_id "
                             "WHERE a.workspace_id=? ORDER BY a.id DESC", (ws,)).fetchall()
    out = []
    for a in rows:
        if a["branch_id"] not in mine:
            continue
        bal = advance_balance(a)
        if open_only and bal["balance"] == 0 and not bal["pending"]:
            continue
        out.append({"a": a, **bal})
    return out


def get_advance(ws, aid):
    return db.conn().execute("SELECT * FROM exp_advances WHERE id=? AND workspace_id=?", (aid, ws)).fetchone()


def return_advance(u, advance_id, form):
    """Cash handed back from an advance (settles what is left)."""
    _need(u, ("owner", "accountant"), "Only an accountant or the owner can settle an advance.")
    ws = ex.ws_of(u)
    a = get_advance(ws, advance_id)
    if not a or a["branch_id"] not in ex.my_branch_ids(u):
        raise ex.Denied("Advance not found.")
    amount = ex.parse_fils(form.get("amount"))

    def left():
        return advance_balance(a)["balance"]
    return _settle(u, ws, "advance_return", amount, form, left, advance_id=a["id"], ref=a["ref"])


def owed(e):
    """What is still owed to the employee for an approved expense paid with personal funds."""
    if e["funded_by"] != "personal" or e["status"] != "approved":
        return 0
    paid = db.conn().execute("SELECT COALESCE(SUM(amount_fils),0) FROM exp_settlements WHERE expense_id=? AND "
                             "kind='reimbursement'", (e["id"],)).fetchone()[0]
    return e["amount_fils"] - paid


def reimbursements_due(u):
    rows = db.conn().execute("SELECT * FROM expenses WHERE workspace_id=? AND status='approved' AND funded_by='personal' "
                             "ORDER BY expense_date", (ex.ws_of(u),)).fetchall()
    return [{"e": e, "owed": owed(e)} for e in rows if ex.can_view_full(u, e) and owed(e) > 0]


def reimburse(u, expense_id, form):
    _need(u, ("owner", "accountant"), "Only an accountant or the owner can record a reimbursement.")
    ws = ex.ws_of(u)
    e = ex.get(ws, expense_id)
    if not e or not ex.can_view_full(u, e):
        raise ex.Denied("Expense not found.")
    if e["submitted_by"] == u["id"]:
        raise ex.Denied("You can't pay back your own expense. Another reviewer must record it.")
    amount = ex.parse_fils(form.get("amount")) if _txt(form.get("amount")) else None     # blank = all that is owed

    def left():
        return owed(ex.get(ws, e["id"]))
    return _settle(u, ws, "reimbursement", amount, form, left, expense_id=e["id"], ref=e["ref"], expense=e)


def _token_used(c, ws, form):
    """The record already made from this same form (double click, retry, back button), or None."""
    token = _txt(form.get("settle_token"), 64)
    if len(token) < 16:
        return None
    r = c.execute("SELECT record_id FROM exp_post_tokens WHERE workspace_id=? AND token=?", (ws, token)).fetchone()
    return r["record_id"] if r else None


def _token_save(c, ws, form, kind, record_id):
    token = _txt(form.get("settle_token"), 64)
    if len(token) >= 16:
        c.execute("INSERT INTO exp_post_tokens(workspace_id, token, kind, record_id, created_at) VALUES (?,?,?,?,?)",
                  (ws, token, kind, record_id, db.now_iso()))


def _settle(u, ws, kind, amount, form, left, advance_id=None, expense_id=None, ref="", expense=None):
    """Records cash returned or a reimbursement. What is still due is read and the payment is
    written in ONE database transaction (BEGIN IMMEDIATE: only one writer at a time), so two
    payments sent together can never pay more than is due. The same form sent twice (double
    click or retry) is recorded once. Partial payments are fine. Returns the settlement id."""
    d = _date(form.get("paid_date") or ex.business_today().isoformat(), "payment date")
    method = _txt(form.get("method"), 20) or "cash"
    if method not in ex.PAYMENT_METHODS:
        raise ex.ExpenseError("Choose the payment method.")
    check_open(ws, d)
    with ex.tx() as c:
        done = _token_used(c, ws, form)
        if done:
            return done
        due = left()
        if due <= 0:
            raise ex.ExpenseError(f"Nothing is owed for {ref} any more." if kind == "reimbursement" else f"Nothing is left on {ref}.")
        amount = due if amount is None else amount
        if amount > due:
            raise ex.ExpenseError(f"Only {ex.fmt(due)} is owed for {ref}." if kind == "reimbursement"
                                  else f"Only {ex.fmt(due)} is left on {ref}.")
        sid = c.execute("INSERT INTO exp_settlements(workspace_id, kind, advance_id, expense_id, amount_fils, paid_date, method, "
                        "note, created_by, created_email, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (ws, kind, advance_id, expense_id, amount, d, method, _txt(form.get("note")), u["id"], u["email"],
                         db.now_iso())).lastrowid
        _token_save(c, ws, form, kind, sid)
        ex.event(ws, u, kind, expense, detail={"for": ref, "amount_fils": amount, "paid_date": d, "method": method})
    return sid


def settlements_for_expense(expense_id):
    return db.conn().execute("SELECT * FROM exp_settlements WHERE expense_id=? ORDER BY id", (expense_id,)).fetchall()


def settlements_for_advance(advance_id):
    return db.conn().execute("SELECT * FROM exp_settlements WHERE advance_id=? ORDER BY id", (advance_id,)).fetchall()


# ---- duplicates -----------------------------------------------------------------------------
def possible_duplicates(ws, fields, exclude_id=None, receipt_sha=None):
    """Other expenses with the same supplier and amount within 3 days, or the same receipt file."""
    d = date.fromisoformat(fields["expense_date"])
    c = db.conn()
    rows = c.execute("SELECT * FROM expenses WHERE workspace_id=? AND status NOT IN ('discarded','rejected') AND "
                     "amount_fils=? AND lower(trim(supplier))=lower(trim(?)) AND expense_date BETWEEN ? AND ?",
                     (ws, fields["amount_fils"], fields["supplier"], (d - timedelta(days=DUP_DAYS)).isoformat(),
                      (d + timedelta(days=DUP_DAYS)).isoformat())).fetchall()
    out = {r["id"]: r for r in rows if r["id"] != exclude_id}
    if receipt_sha:
        for r in c.execute("SELECT e.* FROM exp_receipts x JOIN expenses e ON e.id=x.expense_id WHERE x.workspace_id=? "
                           "AND x.sha256=? AND e.status NOT IN ('discarded','rejected')", (ws, receipt_sha)):
            if r["id"] != exclude_id:
                out[r["id"]] = r
    return list(out.values())


# ---- recurring expenses ------------------------------------------------------------------------
def _next(d, freq, anchor=None):
    """The next due date. Monthly keeps the first date's day (31st -> 28/29/30 in short months, then back)."""
    d = date.fromisoformat(d)
    if freq == "weekly":
        return (d + timedelta(days=7)).isoformat()
    if freq == "yearly":
        try:
            return d.replace(year=d.year + 1).isoformat()
        except ValueError:
            return d.replace(year=d.year + 1, day=28).isoformat()
    y, m = (d.year + (d.month // 12), d.month % 12 + 1)
    for day in (anchor or d.day, 31, 30, 29, 28):
        if day > (anchor or d.day):
            continue
        try:
            return date(y, m, day).isoformat()
        except ValueError:
            continue


def add_recurring(u, form):
    """Rent, salaries...: becomes a draft for this person on each due date (receipt still needed)."""
    ws = ex.ws_of(u)
    name = _txt(form.get("name"), 120)
    if not name:
        raise ex.ExpenseError("Give the recurring expense a name, for example “Rent Mall Kiosk”.")
    freq = _txt(form.get("frequency"), 10)
    if freq not in FREQ:
        raise ex.ExpenseError("Choose how often it repeats.")
    fields, alloc = ex._clean(form, u, ws)          # checks branches, category (payroll) and amounts now
    template = {k: form.get(k) for k in ("company_id", "category_id", "amount", "vat", "supplier", "payment_method",
                                         "funded_by", "employee_name", "description", "notes", "split_method")}
    template["branch"] = form.getlist("branch")
    template["anchor_day"] = int(fields["expense_date"][8:10])
    for b in template["branch"]:
        template[f"share_{b}"] = form.get(f"share_{b}")
    with ex.tx() as c:
        rid = c.execute("INSERT INTO exp_recurring(workspace_id, name, template, frequency, next_date, owner_user_id, created_at) "
                        "VALUES (?,?,?,?,?,?,?)", (ws, name, json.dumps(template), freq, fields["expense_date"], u["id"],
                                                   db.now_iso())).lastrowid
        ex.event(ws, u, "recurring_added", detail={"name": name, "frequency": freq, "first": fields["expense_date"]})
    return rid


def recurring(ws):
    return db.conn().execute("SELECT * FROM exp_recurring WHERE workspace_id=? ORDER BY active DESC, name", (ws,)).fetchall()


def stop_recurring(u, rid):
    ws = ex.ws_of(u)
    r = db.conn().execute("SELECT * FROM exp_recurring WHERE id=? AND workspace_id=?", (rid, ws)).fetchone()
    if not r or (r["owner_user_id"] != u["id"] and ex.role_of(u) != "owner"):
        raise ex.Denied("Recurring expense not found.")
    with ex.tx() as c:
        c.execute("UPDATE exp_recurring SET active=0 WHERE id=?", (rid,))
        ex.event(ws, u, "recurring_stopped", detail={"name": r["name"]})


class _Form(dict):
    def getlist(self, k):
        v = self.get(k)
        return v if isinstance(v, list) else ([] if v is None else [v])


def _occurrence(ws, r, due):
    """Tries to make the draft for one due date. Returns (expense or None, created, reason)."""
    from . import auth
    u = auth.get_user(r["owner_user_id"])
    if not u or ex.ws_of(u) != ws:
        return None, False, "The person this recurring expense belongs to no longer has a login."
    if not ex.has_expense_access(u):
        return None, False, f"{u['email']} no longer has access to expenses."
    if is_closed(ws, month_of(due)):
        return None, False, (f"{month_of(due)} is closed. The owner can reopen it (or record an adjustment), "
                             "then press Retry.")
    f = _Form(json.loads(r["template"]))
    f["expense_date"] = due
    f["submit_token"] = f"recurring-{r['id']}-{due}"
    try:
        e, created = ex.create(u, f, None, submit=False)
    except ex.PossibleDuplicate as err:
        return None, False, ("Looks like an expense already entered: " + ", ".join(m["ref"] for m in err.matches)
                             + ". Check it; press Retry only if this one is different.")
    except ex.ExpenseError as err:                  # lost a branch, payroll access, validation...
        return None, False, str(err)
    if created:
        db.conn().execute("UPDATE expenses SET recurring_id=? WHERE id=?", (r["id"], e["id"]))
    return e, created, None


def _note_issue(c, ws, r, due, reason):
    now = db.now_iso()
    c.execute("INSERT INTO exp_recurring_issues(workspace_id, recurring_id, due_date, reason, first_at, last_at) "
              "VALUES (?,?,?,?,?,?) ON CONFLICT(recurring_id, due_date) DO UPDATE SET reason=excluded.reason, "
              "last_at=excluded.last_at, attempts=attempts+1, status='open'", (ws, r["id"], due, reason[:500], now, now))
    ex.event(ws, None, "recurring_not_created", reason=reason, outcome="needs_follow_up",
             detail={"recurring": r["name"], "due": due})


def run_recurring(ws, today=None):
    """Makes the drafts that are due. Called by the scheduler every few minutes (so nobody has to
    open the expense page) and when the page is opened. Each occurrence is handled in its own
    database transaction that first re-reads the due date, so a restart, a retry or two runs at
    the same moment can't make a second draft (the draft's form token is also unique). An
    occurrence that can't be made is kept with its reason for follow-up, never dropped.
    Returns how many drafts were made."""
    today = (today or ex.business_today()).isoformat()
    made = 0
    ids = [r["id"] for r in db.conn().execute("SELECT id FROM exp_recurring WHERE workspace_id=? AND active=1 AND next_date<=?",
                                              (ws, today))]
    for rid in ids:
        for _ in range(400):                          # safety limit: about 8 years of weekly occurrences
            with ex.tx() as c:
                r = c.execute("SELECT * FROM exp_recurring WHERE id=?", (rid,)).fetchone()
                if not r or not r["active"] or r["next_date"] > today:
                    break
                due = r["next_date"]
                e, created, why = _occurrence(ws, r, due)
                if e:
                    made += 1 if created else 0
                else:
                    _note_issue(c, ws, r, due, why)
                c.execute("UPDATE exp_recurring SET next_date=? WHERE id=?",
                          (_next(due, r["frequency"], json.loads(r["template"]).get("anchor_day")), rid))
    return made


def run_all_recurring():
    """Scheduler entry point: every workspace with recurring expenses due (business time zone)."""
    made = 0
    for (ws,) in db.conn().execute("SELECT DISTINCT workspace_id FROM exp_recurring WHERE active=1").fetchall():
        with db.as_user(ws):
            today = ex.business_today()
        made += run_recurring(ws, today)
    return made


def recurring_issues(u, open_only=True):
    ws = ex.ws_of(u)
    q = ("SELECT i.*, r.name, r.owner_user_id FROM exp_recurring_issues i JOIN exp_recurring r ON r.id=i.recurring_id "
         "WHERE i.workspace_id=?" + (" AND i.status='open'" if open_only else "") + " ORDER BY i.due_date, i.id")
    rows = db.conn().execute(q, (ws,)).fetchall()
    return [i for i in rows if ex.role_of(u) == "owner" or i["owner_user_id"] == u["id"]]


def retry_recurring_issue(u, issue_id):
    """Tries a missed occurrence again (after the month was reopened, access fixed...)."""
    ws = ex.ws_of(u)
    with ex.tx() as c:
        i = c.execute("SELECT i.*, r.owner_user_id FROM exp_recurring_issues i JOIN exp_recurring r ON r.id=i.recurring_id "
                      "WHERE i.id=? AND i.workspace_id=?", (issue_id, ws)).fetchone()
        if not i or (ex.role_of(u) != "owner" and i["owner_user_id"] != u["id"]):
            raise ex.Denied("Not found.")
        if i["status"] != "open":
            return None
        r = c.execute("SELECT * FROM exp_recurring WHERE id=?", (i["recurring_id"],)).fetchone()
        e, created, why = _occurrence(ws, r, i["due_date"])
        if not e:
            _note_issue(c, ws, r, i["due_date"], why)
            raise ex.ExpenseError(why)
        c.execute("UPDATE exp_recurring_issues SET status='resolved', expense_id=?, last_at=? WHERE id=?",
                  (e["id"], db.now_iso(), i["id"]))
        ex.event(ws, u, "recurring_retried", e, detail={"recurring": r["name"], "due": i["due_date"]})
    return e


# ---- partner accounts -------------------------------------------------------------------------
def add_partner(u, form):
    _need(u, ("owner",), "Only the owner can add partners.")
    ws = ex.ws_of(u)
    cid = _txt(form.get("company_id"), 12)
    if not cid.isdigit() or int(cid) not in {c["id"] for c in ex.companies(ws)}:
        raise ex.ExpenseError("Choose the company.")
    name = _txt(form.get("name"), 120)
    if not name:
        raise ex.ExpenseError("Enter the partner's name.")
    bp = ex.parse_percent_bp(form.get("share") or "50")
    current = partners(ws, int(cid), active_only=True)
    if company_row(ws, int(cid))["ownership"] == JOINT and (bp != 5000 or len(current) >= 2):
        raise ex.ExpenseError("This company is jointly owned 50/50: it has exactly two partners with 50% each.")
    existing = sum(p["share_bp"] for p in current)
    if existing + bp > 10000:
        raise ex.ExpenseError("The partners' shares would add up to more than 100%.")
    with ex.tx() as c:
        pid = c.execute("INSERT INTO exp_partners(workspace_id, company_id, name, share_bp, manages, created_at) VALUES (?,?,?,?,?,?)",
                        (ws, int(cid), name, bp, 1 if form.get("manages") else 0, db.now_iso())).lastrowid
        _setup_log(c, u, ws, int(cid), "added", after={"partner_id": pid, "name": name, "share_bp": bp})
        ex.event(ws, u, "partner_added", detail={"company_id": int(cid), "name": name, "share_bp": bp})


def company_row(ws, company_id):
    return db.conn().execute("SELECT * FROM exp_companies WHERE id=? AND workspace_id=?", (company_id, ws)).fetchone()


def set_joint_ownership(u, company_id, joint):
    """The owner marks a company as jointly owned 50/50 (or back to its own arrangement).
    Existing partners and agreed figures are never rewritten: a setup that doesn't fit is
    flagged for the owner's review instead."""
    _need(u, ("owner",), "Only the owner can set how a company is owned.")
    ws = ex.ws_of(u)
    comp = company_row(ws, company_id)
    if not comp:
        raise ex.ExpenseError("Choose the company.")
    new = JOINT if joint else ""
    if comp["ownership"] == new:
        return
    with ex.tx() as c:
        c.execute("UPDATE exp_companies SET ownership=? WHERE id=?", (new, comp["id"]))
        _setup_log(c, u, ws, comp["id"], "designation", before={"ownership": comp["ownership"]}, after={"ownership": new})
        ex.event(ws, u, "company_ownership_set", detail={"company_id": comp["id"], "company": comp["name"],
                                                         "from": comp["ownership"] or "as set up", "to": new or "as set up"})


def ownership_problems(ws, company_id):
    """What must be fixed before a jointly owned 50/50 company's partner figures can be agreed."""
    comp = company_row(ws, company_id)
    if not comp or comp["ownership"] != JOINT:
        return []
    ps = partners(ws, company_id, active_only=True)
    out = []
    if len(ps) != 2:
        out.append(f"{len(ps)} partner(s) are recorded. A jointly owned 50/50 company needs exactly two.")
    odd = [f"{p['name']} {p['share_bp'] / 100:g}%" for p in ps if p["share_bp"] != 5000]
    if odd:
        out.append("Recorded shares that are not 50%: " + ", ".join(odd) + ".")
    return out


def allocate_fils(total, parts):
    """Splits total fils between partners by their shares (basis points adding up to 100%), in
    whole fils, always adding up exactly to the total. Rule (largest remainder): each partner
    first gets their share rounded down; each fils left over then goes to the partner with the
    largest fraction cut off; on a tie, to the partner recorded first. AED 100.01 at 50/50 =
    50.01 + 50.00. parts: [(partner_id, bp)] in partner order. Returns {partner_id: fils}."""
    raw = [(pid, total * bp) for pid, bp in parts]
    out = {pid: v // 10000 for pid, v in raw}
    rest = total - sum(out.values())
    order = sorted(range(len(raw)), key=lambda i: (-(raw[i][1] % 10000), i))
    for i in order[:max(0, rest)]:
        out[raw[i][0]] += 1
    return out


def partners(ws, company_id, active_only=False):
    q = "SELECT * FROM exp_partners WHERE workspace_id=? AND company_id=?" + (" AND archived_at IS NULL" if active_only else "")
    return db.conn().execute(q + " ORDER BY id", (ws, company_id)).fetchall()


def _latest_rec(ws, company_id):
    return db.conn().execute("SELECT * FROM exp_reconciliations WHERE workspace_id=? AND company_id=? ORDER BY id DESC LIMIT 1",
                             (ws, company_id)).fetchone()


def _setup_log(c, u, ws, company_id, kind, before=None, after=None, reason="", effective=None):
    rec = _latest_rec(ws, company_id)
    c.execute("INSERT INTO exp_partner_setup_log(workspace_id, company_id, kind, effective_date, reason, before, after, "
              "last_reconciliation_id, user_id, email, at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
              (ws, company_id, kind, effective, reason, json.dumps(before or {}), json.dumps(after or {}),
               rec["id"] if rec else None, u["id"], u["email"], db.now_iso()))


def setup_log(ws, company_id):
    return db.conn().execute("SELECT * FROM exp_partner_setup_log WHERE workspace_id=? AND company_id=? ORDER BY id DESC",
                             (ws, company_id)).fetchall()


def setup_changed_since_agreed(ws, company_id):
    """The newest change to the partner setup made after the newest agreed figures (or None).
    Until the owner records agreed figures again, balances show "Awaiting reconciliation"."""
    rec = _latest_rec(ws, company_id)
    if not rec:
        return None
    return db.conn().execute(
        "SELECT * FROM exp_partner_setup_log WHERE workspace_id=? AND company_id=? AND kind IN ('added','shares','deleted',"
        "'designation') AND last_reconciliation_id=? ORDER BY id DESC LIMIT 1", (ws, company_id, rec["id"])).fetchone()


def _bp_when_agreed(ws, rec, p):
    """A partner's share as it was when figures were agreed (for figures stored before shares were kept)."""
    for r in db.conn().execute("SELECT * FROM exp_partner_setup_log WHERE workspace_id=? AND company_id=? AND kind='shares' "
                               "AND last_reconciliation_id>=? ORDER BY id",
                               (ws, rec["company_id"], rec["id"])):
        before = json.loads(r["before"]).get("shares", {})
        if str(p["id"]) in before:
            return before[str(p["id"])]
    return p["share_bp"]


def partner_usage(p):
    """What refers to this partner: money movements and agreed figures."""
    c = db.conn()
    moves = c.execute("SELECT COUNT(*) FROM exp_partner_moves WHERE partner_id=?", (p["id"],)).fetchone()[0]
    recs = sum(1 for r in c.execute("SELECT openings, shares FROM exp_reconciliations WHERE company_id=?", (p["company_id"],))
               if str(p["id"]) in json.loads(r["openings"] or "{}") or str(p["id"]) in json.loads(r["shares"] or "{}"))
    return {"moves": moves, "reconciliations": recs, "unused": moves == 0 and recs == 0}


def _owner_partner(u, partner_id):
    _need(u, ("owner",), "Only the owner can manage partners.")
    ws = ex.ws_of(u)
    p = db.conn().execute("SELECT * FROM exp_partners WHERE id=? AND workspace_id=?", (partner_id, ws)).fetchone()
    if not p:
        raise ex.ExpenseError("Partner not found.")
    return ws, p


def rename_partner(u, partner_id, name, reason=""):
    """Corrects a partner's name. Their records and balances stay exactly as they are."""
    ws, p = _owner_partner(u, partner_id)
    name = _txt(name, 120)
    if not name:
        raise ex.ExpenseError("Enter the partner's name.")
    if name == p["name"]:
        return
    with ex.tx() as c:
        c.execute("UPDATE exp_partners SET name=? WHERE id=?", (name, p["id"]))
        _setup_log(c, u, ws, p["company_id"], "renamed", {"partner_id": p["id"], "name": p["name"]},
                   {"partner_id": p["id"], "name": name}, _txt(reason, 500))
        ex.event(ws, u, "partner_renamed", reason=reason, detail={"partner_id": p["id"], "from": p["name"], "to": name})


def delete_partner(u, partner_id, reason):
    """Only for an entry created by mistake: refused once it has any withdrawal, management pay
    or agreed balance. Such a partner is archived instead."""
    ws, p = _owner_partner(u, partner_id)
    use = partner_usage(p)
    if not use["unused"]:
        raise ex.ExpenseError(f"{p['name']} already has withdrawals, payments or agreed balances, so the entry can't be "
                              "deleted. Archive the partner instead; every record is kept.")
    reason = _txt(reason, 500)
    if len(reason) < 3:
        raise ex.ExpenseError("Give the reason for deleting this entry.")
    with ex.tx() as c:
        c.execute("DELETE FROM exp_partners WHERE id=?", (p["id"],))
        _setup_log(c, u, ws, p["company_id"], "deleted", {"partner_id": p["id"], "name": p["name"], "share_bp": p["share_bp"]},
                   {}, reason)
        ex.event(ws, u, "partner_deleted", reason=reason, detail={"partner_id": p["id"], "name": p["name"]})


def ownership_change(u, company_id, form, confirm=False):
    """Proposes (and with confirm=True saves) a new split for the company's partners: each active
    partner's share (form share_<id>, in %) and who is archived (archive_<id>), with an effective
    date and a reason. Agreed figures already recorded are never changed: they keep the shares
    stored with them, and balances show "Awaiting reconciliation" until new figures are agreed.
    Returns the proposal: {"rows", "total_bp", "problems", "effective", "reason", "saved"}."""
    _need(u, ("owner",), "Only the owner can change who owns a company.")
    ws = ex.ws_of(u)
    comp = company_row(ws, company_id)
    if not comp:
        raise ex.ExpenseError("Choose the company.")
    ps = partners(ws, company_id, active_only=True)
    rows, problems = [], []
    for p in ps:
        archive = bool(form.get(f"archive_{p['id']}"))
        try:
            bp = 0 if archive else ex.parse_percent_bp(form.get(f"share_{p['id']}") or "0")
        except ex.ExpenseError as err:
            problems.append(f"{p['name']}: {err}")
            bp = p["share_bp"]
        rows.append({"p": p, "old_bp": p["share_bp"], "new_bp": bp, "archive": archive})
    active = [r for r in rows if not r["archive"]]
    total = sum(r["new_bp"] for r in active)
    if total != 10000:
        problems.append(f"The shares add up to {total / 100:g}%, not 100%.")
    if comp["ownership"] == JOINT and (len(active) != 2 or any(r["new_bp"] != 5000 for r in active)):
        problems.append("This company is jointly owned 50/50: keep exactly two partners with 50% each "
                        "(archive the others).")
    effective = _txt(form.get("effective_date"), 10)
    try:
        effective = date.fromisoformat(effective).isoformat()
    except ValueError:
        problems.append("Choose the date the new split takes effect.")
        effective = ""
    rec = _latest_rec(ws, company_id)
    if effective and rec and effective <= rec["as_of"]:
        problems.append(f"Figures are already agreed up to {rec['as_of']} and stay as agreed. The new split must take "
                        "effect after that date.")
    reason = _txt(form.get("reason"), 1000)
    if len(reason) < 5:
        problems.append("Give the reason for the change.")
    if not any(r["new_bp"] != r["old_bp"] or r["archive"] for r in rows):
        problems.append("Nothing would change.")
    out = {"rows": rows, "total_bp": total, "problems": problems, "effective": effective, "reason": reason,
           "saved": False, "agreed_as_of": rec["as_of"] if rec else None}
    if not confirm or problems:
        return out
    before = {"shares": {str(r["p"]["id"]): r["old_bp"] for r in rows}}
    after = {"shares": {str(r["p"]["id"]): r["new_bp"] for r in rows},
             "archived": [r["p"]["id"] for r in rows if r["archive"]]}
    with ex.tx() as c:
        for r in rows:
            c.execute("UPDATE exp_partners SET share_bp=?, archived_at=? WHERE id=?",
                      (r["new_bp"], db.now_iso() if r["archive"] else None, r["p"]["id"]))
        _setup_log(c, u, ws, company_id, "shares", before, after, reason, effective)
        ex.event(ws, u, "partner_shares_changed", reason=reason,
                 detail={"company_id": company_id, "effective": effective, "from": before["shares"], "to": after["shares"],
                         "archived": after["archived"]})
    out["saved"] = True
    return out


def _check_partner_access(u):
    if not ex.can_partner(u):
        raise ex.Denied("Partner accounts are only for people the owner has given access.")


def record_partner_move(u, form):
    """A withdrawal against profit (only amount, date, company, partner) or management pay."""
    _check_partner_access(u)
    _need(u, ("owner", "accountant"), "Only an accountant or the owner can record withdrawals.")
    ws = ex.ws_of(u)
    pid = _txt(form.get("partner_id"), 12)
    p = db.conn().execute("SELECT * FROM exp_partners WHERE id=? AND workspace_id=?", (int(pid) if pid.isdigit() else 0, ws)).fetchone()
    if not p:
        raise ex.ExpenseError("Choose the partner.")
    kind = "management_pay" if form.get("kind") == "management_pay" else "withdrawal"
    amount = ex.parse_fils(form.get("amount"))
    d = _date(form.get("move_date"))
    check_open(ws, d)
    with ex.tx() as c:
        if _token_used(c, ws, form):
            return
        mid = c.execute("INSERT INTO exp_partner_moves(workspace_id, company_id, partner_id, kind, move_date, amount_fils, note, "
                        "created_by, created_email, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (ws, p["company_id"], p["id"], kind, d, amount, _txt(form.get("note")), u["id"], u["email"],
                         db.now_iso())).lastrowid
        _token_save(c, ws, form, "partner_move", mid)
        ex.event(ws, u, f"partner_{kind}", detail={"partner": p["name"], "company_id": p["company_id"], "amount_fils": amount,
                                                   "date": d})


def reconcile(u, form):
    """The owner records the figures both partners verified and agreed. Until this exists for a
    company, no available-to-withdraw balance is shown."""
    _check_partner_access(u)
    _need(u, ("owner",), "Only the owner can record the partners' agreed figures.")
    ws = ex.ws_of(u)
    if not form.get("agreed"):
        raise ex.ExpenseError("Tick the box to confirm both partners verified and agreed these figures.")
    cid = _txt(form.get("company_id"), 12)
    if not cid.isdigit():
        raise ex.ExpenseError("Choose the company.")
    ps = partners(ws, int(cid), active_only=True)
    if not ps:
        raise ex.ExpenseError("Add the partners first.")
    probs = ownership_problems(ws, int(cid))
    if probs:
        raise ex.ExpenseError("This company is set as jointly owned 50/50, but the partner setup needs your review "
                              "first: " + " ".join(probs))
    if sum(p["share_bp"] for p in ps) != 10000:
        raise ex.ExpenseError("The partners' shares must add up to 100% before balances can be agreed.")
    as_of = _date(form.get("as_of"), "date the figures are agreed up to")
    if not _txt(form.get("total_profit")):
        raise ex.ExpenseError("Enter the agreed total profit (0 if there was none).")
    if any(f"opening_{p['id']}" not in form for p in ps):
        raise ex.ExpenseError("Enter each partner's agreed opening balance (0 if none).")
    profit = ex.parse_fils(form.get("total_profit") or "0", allow_zero=True)
    retained = ex.parse_fils(form.get("retained") or "0", allow_zero=True)
    if retained > profit:
        raise ex.ExpenseError("The amount kept in the business can't be more than the profit.")
    openings = {str(p["id"]): (-1 if form.get(f"opening_neg_{p['id']}") else 1) *
                ex.parse_fils(form.get(f"opening_{p['id']}") or "0", allow_zero=True) for p in ps}
    shares = {str(k): v for k, v in allocate_fils(profit - retained, [(p["id"], p["share_bp"]) for p in ps]).items()}
    with ex.tx() as c:
        c.execute("INSERT INTO exp_reconciliations(workspace_id, company_id, as_of, total_profit_fils, retained_fils, openings, note, "
                  "agreed_by, agreed_email, created_at, shares) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (ws, int(cid), as_of, profit, retained, json.dumps(openings), _txt(form.get("note"), 1000), u["id"],
                   u["email"], db.now_iso(), json.dumps(shares)))
        ex.event(ws, u, "partners_reconciled", detail={"company_id": int(cid), "as_of": as_of, "profit_fils": profit,
                                                       "retained_fils": retained, "openings": openings, "shares": shares})


def partner_summary(u, company_id):
    _check_partner_access(u)
    ws = ex.ws_of(u)
    c = db.conn()
    rec = _latest_rec(ws, company_id)
    comp = company_row(ws, company_id)
    out = {"reconciled": rec, "partners": [], "joint": bool(comp and comp["ownership"] == JOINT),
           "review": ownership_problems(ws, company_id), "unallocated": 0,
           "setup_changed": setup_changed_since_agreed(ws, company_id)}
    distributable = (rec["total_profit_fils"] - rec["retained_fils"]) if rec else None
    openings = json.loads(rec["openings"]) if rec else {}
    stored = json.loads(rec["shares"]) if rec and rec["shares"] else None
    for p in partners(ws, company_id):
        moves = c.execute("SELECT * FROM exp_partner_moves WHERE partner_id=? ORDER BY move_date, id", (p["id"],)).fetchall()
        wd = sum(m["amount_fils"] for m in moves if m["kind"] == "withdrawal")
        mp = sum(m["amount_fils"] for m in moves if m["kind"] == "management_pay")
        row = {"p": p, "withdrawals": wd, "management_pay": mp, "moves": moves, "share": None, "available": None}
        if rec:
            # the shares fixed when the figures were agreed; figures agreed before shares were
            # stored are shown exactly as they were worked out then (never silently recalculated)
            share = (stored.get(str(p["id"]), 0) if stored is not None
                     else distributable * _bp_when_agreed(ws, rec, p) // 10000)
            wd_after = sum(m["amount_fils"] for m in moves if m["kind"] == "withdrawal" and m["move_date"] > rec["as_of"])
            row["share"] = share
            row["opening"] = openings.get(str(p["id"]), 0)
            # opening balance at the agreed date + share of distributable profit - withdrawals made after it
            row["available"] = row["opening"] + share - wd_after
        out["partners"].append(row)
    if rec:
        out["distributable"] = distributable
        out["unallocated"] = distributable - sum(r["share"] or 0 for r in out["partners"])
    if out["review"] or out["setup_changed"]:     # a setup that doesn't fit, or changed since the figures were agreed:
        for r in out["partners"]:                 # "Awaiting reconciliation" until new figures are agreed
            r["available"] = None
    return out


# ---- sales vs expenses ------------------------------------------------------------------------
# How a completed Square payment counts in the combined overview (the sales dashboard itself is
# unchanged and keeps its cash + card figures):
#   cash, card       counted as sales
#   gift_card        a Square (or other) gift card spent on a product or service: counted as a sale
#                    on the day it is spent
#   other_methods    wallets, bank transfers and other payment types: counted as sales
#   needs_review     Square gave no payment type, or the owner marked it: NOT counted until classified
#   gift_card_load   the owner marked it as buying or reloading a gift card: never counted (the sale
#                    is counted when the card is spent)
#   internal_transfer the owner marked it as money moved between our own accounts: never counted
# Refunds are deducted once, from the same group as the payment they refund. Square payouts are
# not payments, so they never appear in the sales data.
SALE_BUCKETS = ("cash", "card", "gift_card", "other_methods", "needs_review", "gift_card_load", "internal_transfer")
COUNTED = ("cash", "card", "gift_card", "other_methods")
SALE_CLASSES = {"sale": "A sale (count it)", "gift_card_load": "Gift card bought or reloaded (don't count)",
                "internal_transfer": "Transfer between our own accounts (don't count)", "needs_review": "Needs review"}
BUCKET_NAMES = {"cash": "Cash", "card": "Card", "gift_card": "Gift cards spent", "other_methods": "Wallets, transfers, other",
                "needs_review": "Needs review", "gift_card_load": "Gift card loads (not sales)",
                "internal_transfer": "Own transfers (not sales)"}


def sale_bucket(category, detail, ext_type, cls):
    if cls in ("gift_card_load", "internal_transfer", "needs_review"):
        return cls
    if category in ("cash", "card"):
        return category
    if detail == "Square gift card" or ext_type == "OTHER_GIFT_CARD":
        return "gift_card"
    if category == "other" or cls == "sale":
        return "other_methods"
    return "needs_review"                       # Square gave no payment type


def _empty_sales():
    d = {k: 0 for k in SALE_BUCKETS}
    d.update({"ref_" + k: 0 for k in SALE_BUCKETS})
    d.update({"raw_cash_card": 0, "total": 0, "net_cash_card": 0})
    for k in SALE_BUCKETS:
        d["net_" + k] = 0
    return d


def _finish(t):
    for k in SALE_BUCKETS:
        t["net_" + k] = t[k] - t["ref_" + k]
    t["total"] = sum(t["net_" + k] for k in COUNTED)
    return t


def sales_breakdown(ws, dfrom, dto):
    """{(shop_id, currency): totals in minor units} from the stored Square payments and refunds of
    the owner's shops, from each shop's history start. net_cash_card is the sales dashboard's
    own figure (by Square's payment type, before any owner classification)."""
    from . import reports
    with db.as_user(ws):
        shops = reports.shops_index()
    if not shops:
        return {}
    locs = list(shops)
    marks = ",".join("?" * len(locs))
    c = db.conn()
    out = {}

    def add(loc, d, cur, key, amount, raw_key=None):
        shop = shops.get(loc)
        if not shop or d < (shop["history_start"] or ""):
            return
        t = out.setdefault((shop["id"], cur), _empty_sales())
        t[key] += amount
        if raw_key:
            t["raw_cash_card"] += amount if raw_key == "+" else -amount
    for r in c.execute(f"SELECT p.location_id, p.business_date, p.currency, p.category, p.detail, p.ext_type, p.amount, "
                       f"k.kind FROM payments p LEFT JOIN exp_sale_classes k ON k.payment_id=p.payment_id "
                       f"WHERE p.status='COMPLETED' AND p.business_date BETWEEN ? AND ? AND p.location_id IN ({marks})",
                       [dfrom, dto] + locs):
        add(r["location_id"], r["business_date"], r["currency"], sale_bucket(r["category"], r["detail"], r["ext_type"], r["kind"]),
            r["amount"], "+" if r["category"] in ("cash", "card") else None)
    for r in c.execute(f"SELECT f.location_id, f.business_date, f.currency, f.category, f.amount, p.category AS pcat, "
                       f"p.detail, p.ext_type, k.kind FROM refunds f LEFT JOIN payments p ON p.payment_id=f.payment_id "
                       f"LEFT JOIN exp_sale_classes k ON k.payment_id=f.payment_id "
                       f"WHERE f.status='COMPLETED' AND f.business_date BETWEEN ? AND ? AND f.location_id IN ({marks})",
                       [dfrom, dto] + locs):
        b = sale_bucket(r["pcat"] or r["category"], r["detail"], r["ext_type"], r["kind"])
        add(r["location_id"], r["business_date"], r["currency"], "ref_" + b, r["amount"],
            "-" if r["category"] in ("cash", "card") else None)
    for t in out.values():
        t["net_cash_card"] = t["raw_cash_card"]
        _finish(t)
    return out


def sales_vs_expenses(u, dfrom, dto, branch_ids=None, company_ids=None):
    """One calculation for the overview page and its Excel and PDF files.

    Total sales = every completed sale counted once whatever the payment type (cash, card, gift
    card spent, wallet, bank transfer...), minus the refunds linked to them. Gift card loads and
    transfers between our own accounts are left out; payments that can't be told apart yet are
    shown as Needs review and left out until the owner classifies them. Expenses are approved
    branch shares (a shared invoice counts once). Operating result = total sales - approved
    expenses; it is not net profit. Only AED is added up; other currencies are listed apart."""
    ws = ex.ws_of(u)
    rep = ex.report(u, dfrom, dto, branch_ids, company_ids)
    cur = config.EXPENSE_CURRENCY
    by_branch = {}
    for r in rep["rows"]:
        by_branch[r["branch_id"]] = by_branch.get(r["branch_id"], 0) + r["amount_fils"]
    for j in rep.get("adjustments", []):
        by_branch[j["branch_id"]] = by_branch.get(j["branch_id"], 0) + j["amount_fils"]
    shop_sales = {}
    for (shop, c), t in sales_breakdown(ws, dfrom, dto).items():
        shop_sales.setdefault(shop, {})[c] = t
    ids = sorted({r["id"] for r in rep["rows"]})
    multi = set()
    if ids:
        multi = {e for e, n in db.conn().execute(
            f"SELECT expense_id, COUNT(*) FROM exp_allocations WHERE expense_id IN ({','.join('?' * len(ids))}) "
            "GROUP BY expense_id HAVING COUNT(*)>1", ids)}
    shared_total = sum(r["amount_fils"] for r in rep["rows"] if r["id"] in multi)
    out, used_shops = [], set()
    total = _empty_sales()
    foreign = {}
    for b in ex.branches(ws, active_only=False):
        if b["id"] not in rep["branch_ids"]:
            continue
        linked = bool(b["shop_id"]) and b["shop_id"] not in used_shops     # a shop's sales are counted once
        if linked:
            used_shops.add(b["shop_id"])
        per = shop_sales.get(b["shop_id"], {}) if linked else {}
        s = per.get(cur, _empty_sales()) if linked else None
        e = by_branch.get(b["id"], 0)
        other_cur = {c: v for c, v in per.items() if c != cur}
        for c, v in other_cur.items():
            f = foreign.setdefault(c, _empty_sales())
            for k in f:
                f[k] += v[k]
        if s:
            for k in total:
                total[k] += s[k]
        out.append({"b": b, "sales": s["total"] if s else None, "detail": s, "expenses": e,
                    "result": (s["total"] - e) if s else None, "other_currencies": other_cur})
    expenses_total = sum(r["expenses"] for r in out)
    flags = []
    if total["needs_review"] or total["ref_needs_review"]:
        flags.append(f"Needs review: {cur} {ex.fmt(total['net_needs_review'])} of payments can't be told apart yet (for "
                     "example a gift card load or a sale). Not counted until you classify them.")
    if total["gift_card_load"] or total["internal_transfer"]:
        flags.append(f"Left out as not sales: gift card loads {cur} {ex.fmt(total['net_gift_card_load'])}, transfers between "
                     f"your own accounts {cur} {ex.fmt(total['net_internal_transfer'])}.")
    flags.append("A gift card bought or reloaded with cash or card looks like any other cash or card sale in the "
                 "payment data Square gives this website. Mark it under “Classify payments” so it is not counted twice.")
    if foreign:
        flags.append("Sales in other currencies are listed apart and never added to AED: " + ", ".join(sorted(foreign)) + ".")
    return {"rows": out, "sales": total["total"], "sales_detail": total, "expenses": expenses_total,
            "result": total["total"] - expenses_total, "shared": shared_total, "from": dfrom, "to": dto,
            "currency": cur, "flags": flags, "foreign": foreign, "branch_ids": rep["branch_ids"]}


def overview_sections(ov):
    """The overview as titled tables, for its Excel and PDF files (built from the same figures)."""
    cur = ov["currency"]
    d = ov["sales_detail"]
    summary = [["Period", f"{ov['from']} to {ov['to']}", None],
               [f"Total sales, all payment types, after refunds ({cur})", None, d["total"]],
               [f"Approved expenses ({cur})", None, ov["expenses"]],
               [f"  of which shared invoices, selected branches' shares ({cur})", None, ov["shared"]],
               [f"Operating result = total sales - approved expenses ({cur})", None, ov["result"]],
               ["This is not net profit. Final net profit is shown only when all accounting information is verified.", None, None],
               [f"Needs review, NOT included above ({cur})", None, d["net_needs_review"]],
               [f"Gift card loads, not sales ({cur})", None, d["net_gift_card_load"]],
               [f"Transfers between own accounts, not sales ({cur})", None, d["net_internal_transfer"]],
               [f"For reference: net cash + card as on the sales dashboard ({cur})", None, d["net_cash_card"]]]
    pay = [[BUCKET_NAMES[k], d[k], -d["ref_" + k], d["net_" + k], "Yes" if k in COUNTED else "No"] for k in SALE_BUCKETS]
    branches = [[r["b"]["company_name"], r["b"]["name"], r["sales"], r["expenses"], r["result"],
                 r["detail"]["net_needs_review"] if r["detail"] else None] for r in ov["rows"]]
    secs = [("Summary", ["Item", "Value", f"Amount ({cur})"], summary, (2,)),
            ("Sales by payment type", ["Payment type", f"Payments ({cur})", f"Refunds ({cur})", f"Net ({cur})",
                                       "Counted as sales"], pay, (1, 2, 3)),
            ("By branch", ["Company", "Branch", f"Total sales ({cur})", f"Approved expenses ({cur})",
                           f"Operating result ({cur})", f"Needs review ({cur})"], branches, (2, 3, 4, 5))]
    if ov["foreign"]:
        secs.append(("Other currencies (not added)", ["Currency", "Total sales", "Needs review"],
                     [[c, v["total"], v["net_needs_review"]] for c, v in sorted(ov["foreign"].items())], (1, 2)))
    if ov["flags"]:
        secs.append(("Notes", ["Note"], [[f] for f in ov["flags"]], ()))
    return secs


# ---- classifying payments (owner) --------------------------------------------------------------
def classify_list(u, dfrom, dto, show="review", shop_ids=None, limit=100, offset=0):
    """Completed payments of the owner's shops for the owner to classify. show: review (needs
    review), other (gift cards, wallets, transfers...), cashcard, marked (owner-classified), all."""
    from . import reports
    ws = ex.ws_of(u)
    with db.as_user(ws):
        shops = reports.shops_index()
    locs = [l for l, s in shops.items() if not shop_ids or s["id"] in shop_ids]
    if not locs:
        return [], 0
    where = {"review": "((p.category='unclassified' AND (k.kind IS NULL OR k.kind='needs_review')) OR k.kind='needs_review')",
             "other": "p.category='other'", "cashcard": "p.category IN ('cash','card')", "marked": "k.kind IS NOT NULL",
             "all": "1"}.get(show, "1")
    q = (f"FROM payments p LEFT JOIN exp_sale_classes k ON k.payment_id=p.payment_id WHERE p.status='COMPLETED' "
         f"AND p.business_date BETWEEN ? AND ? AND p.location_id IN ({','.join('?' * len(locs))}) AND {where}")
    a = [dfrom, dto] + locs
    n = db.conn().execute("SELECT COUNT(*) " + q, a).fetchone()[0]
    rows = db.conn().execute(f"SELECT p.*, k.kind, k.reason AS class_reason, k.email AS class_email, k.at AS class_at {q} "
                             "ORDER BY p.business_date DESC, p.created_at DESC LIMIT ? OFFSET ?", a + [limit, offset]).fetchall()
    out = []
    for r in rows:
        shop = shops.get(r["location_id"])
        out.append({"p": r, "shop": shop["display_name"] if shop else r["location_id"],
                    "bucket": sale_bucket(r["category"], r["detail"], r["ext_type"], r["kind"])})
    return out, n


def classify_payment(u, payment_id, kind, reason=""):
    """The owner says what a payment was. Kept with who and when; every change is in the history."""
    _need(u, ("owner",), "Only the owner can classify payments.")
    from . import reports
    ws = ex.ws_of(u)
    if kind not in SALE_CLASSES and kind != "clear":
        raise ex.ExpenseError("Choose what this payment was.")
    with db.as_user(ws):
        shops = reports.shops_index()
    p = db.conn().execute("SELECT * FROM payments WHERE payment_id=?", (payment_id,)).fetchone()
    if not p or p["location_id"] not in shops:
        raise ex.Denied("Payment not found.")
    reason = _txt(reason, 500)
    if kind in ("gift_card_load", "internal_transfer") and len(reason) < 3:
        raise ex.ExpenseError("Give a short reason, for example the gift card number or the bank reference.")
    old = db.conn().execute("SELECT kind FROM exp_sale_classes WHERE payment_id=?", (payment_id,)).fetchone()
    with ex.tx() as c:
        if kind == "clear":
            c.execute("DELETE FROM exp_sale_classes WHERE payment_id=?", (payment_id,))
        else:
            c.execute("INSERT INTO exp_sale_classes(payment_id, workspace_id, kind, reason, user_id, email, at) "
                      "VALUES (?,?,?,?,?,?,?) ON CONFLICT(payment_id) DO UPDATE SET kind=excluded.kind, reason=excluded.reason, "
                      "user_id=excluded.user_id, email=excluded.email, at=excluded.at",
                      (payment_id, ws, kind, reason, u["id"], u["email"], db.now_iso()))
        ex.event(ws, u, "sale_classified", reason=reason,
                 detail={"payment_id": payment_id, "business_date": p["business_date"], "from": old["kind"] if old else None,
                         "to": None if kind == "clear" else kind})


# ---- other financial statements (each exportable to Excel and PDF) ----------------------------
def advances_sections(u):
    cur = config.EXPENSE_CURRENCY
    items = advances(u)
    adv = [[a["a"]["ref"], a["a"]["given_date"], a["a"]["branch_name"], a["a"]["employee_name"], a["given"], a["spent"],
            a["pending"], a["returned"], a["balance"]] for a in items]
    paid = []
    for a in items:
        for st in settlements_for_advance(a["a"]["id"]):
            paid.append([a["a"]["ref"], "Cash returned", st["paid_date"], st["amount_fils"], st["created_email"]])
    due = [[r["e"]["ref"], r["e"]["expense_date"], r["e"]["employee_name"], r["e"]["amount_fils"], r["owed"]]
           for r in reimbursements_due(u)]
    return [("Advances", ["Advance", "Given", "Branch", "Employee", f"Given ({cur})", f"Spent, approved ({cur})",
                          f"Waiting for approval ({cur})", f"Returned ({cur})", f"Left ({cur})"], adv, (4, 5, 6, 7, 8)),
            ("Cash returned", ["Advance", "Type", "Date", f"Amount ({cur})", "Recorded by"], paid, (3,)),
            ("Owed to employees", ["Expense", "Date", "Employee", f"Expense ({cur})", f"Still owed ({cur})"], due, (3, 4))]


def periods_sections(u):
    cur = config.EXPENSE_CURRENCY
    state, log = periods(ex.ws_of(u))
    rows = [[r["month"], r["action"], r["email"], r["at"], r["reason"],
             ", ".join(json.loads(r["detail"] or "{}").get("affected_entries", []))] for r in log]
    adj = [[j["ref"], j["month"], j["adj_date"], j["company_name"], j["branch_name"], j["category"], j["amount_fils"],
            j["authorized_email"], j["created_at"], j["reason"]] for j in visible_adjustments(u)]
    return [("Month-end log", ["Month", "Action", "By", "When (UTC)", "Reason", "Affected entries"], rows, ()),
            ("Adjustments", ["Reference", "Month", "Date", "Company", "Branch", "Category", f"Amount ({cur})",
                             "Authorised by", "When (UTC)", "Reason"], adj, (6,))]


def partners_sections(u, company_id):
    cur = config.EXPENSE_CURRENCY
    sm = partner_summary(u, company_id)
    rec = sm["reconciled"]
    head = [["Agreed figures up to", rec["as_of"] if rec else "Awaiting reconciliation", None]]
    if rec:
        head += [[f"Total profit ({cur})", None, rec["total_profit_fils"]], [f"Kept in the business ({cur})", None, rec["retained_fils"]],
                 [f"Distributable ({cur})", None, sm["distributable"]]]
    for p in sm["review"]:
        head.append(["Owner review needed", p, None])
    rows = [[p["p"]["name"], f"{p['p']['share_bp'] / 100:g}%", p["withdrawals"], p["management_pay"], p["share"],
             p["available"] if p["available"] is not None else "Awaiting reconciliation"] for p in sm["partners"]]
    moves = [[p["p"]["name"], m["kind"].replace("_", " "), m["move_date"], m["amount_fils"], m["created_email"]]
             for p in sm["partners"] for m in p["moves"]]
    return [("Summary", ["Item", "Value", f"Amount ({cur})"], head, (2,)),
            ("Partners", ["Partner", "Share", f"Withdrawals ({cur})", f"Management pay ({cur})",
                          f"Share of distributable profit ({cur})", f"Available to withdraw ({cur})"], rows, (2, 3, 4, 5)),
            ("Withdrawals and management pay", ["Partner", "Type", "Date", f"Amount ({cur})", "Recorded by"], moves, (3,))]
