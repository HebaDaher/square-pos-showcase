"""Expense management: companies, branches, roles, expense records, the review workflow,
branch allocations and approved totals.

Rules that are enforced here (on the server, whatever the screens show):
- Money is whole fils (1 AED = 100 fils). Branch shares always add up to the invoice total.
- An expense is entered once. Its branch shares are the only thing reports add up, so a shared
  invoice is counted once group-wide and each branch sees only its own share.
- Draft -> Pending review -> Approved | Rejected | Needs correction; a corrected expense goes
  back to Pending review under the same reference.
- Nobody reviews their own expense. Returning or rejecting needs a reason.
- Approved expenses, receipts and the history can't be changed or deleted: database triggers
  refuse it, and every history entry is chained to the one before it by a SHA-256 fingerprint.
- People only see expenses for the branches the owner gave them; payroll categories only
  with payroll access; Expense Staff only see what they submitted themselves."""
import hashlib
import json
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from . import config, db

ROLES = {"manager": "Branch Manager", "accountant": "Accountant", "staff": "Expense Staff"}
ROLE_NAMES = dict(ROLES, owner="Owner")
# Plain words shown on the Team page, in the invitation email and on the person's Expenses page.
ROLE_HELP = {
    "": "Can't open Expenses. Use this for someone who only needs to see sales.",
    "manager": "Enters expenses and uploads receipts for their branches, and sees every expense for those "
               "branches. Can't approve anything.",
    "accountant": "Reviews expenses for their branches: approves them, rejects them, or sends them back with a "
                  "reason. Records the VAT and sees reports, advances and month-end. Never approves their own "
                  "expense.",
    "staff": "Enters expenses and uploads receipts for their branches, and sees only the expenses they entered "
             "themselves. Can't approve anything.",
}
EXTRA_HELP = {
    "payroll": "Can see and enter salary and wage expenses (payroll categories). Without it these stay hidden, "
               "even on their branches.",
    "partner": "Can see the Partner accounts page: each partner's withdrawals, profit shares and balances. "
               "Only you can change partner figures.",
}
STATUSES = {"draft": "Draft", "pending": "Pending review", "approved": "Approved", "rejected": "Rejected",
            "needs_correction": "Needs correction", "discarded": "Discarded"}
PAYMENT_METHODS = {"cash": "Cash", "card": "Card", "bank": "Bank transfer", "cheque": "Cheque", "other": "Other"}
FUNDED_BY = {"company": "Company funds", "advance": "Employee advance", "personal": "Personal funds (to reimburse)"}
SPLITS = {"equal": "Equal shares", "percent": "Custom percentages", "fixed": "Fixed amounts"}
# Assumption until the owner confirms the list; every name can be changed in Expense setup.
DEFAULT_CATEGORIES = [("Rent", 0), ("Salaries and wages", 1), ("Utilities", 0), ("Supplies", 0),
                      ("Maintenance and repairs", 0), ("Marketing", 0), ("Transport and fuel", 0),
                      ("Government fees and licences", 0), ("Bank charges", 0), ("Other", 0)]
OVERDUE_DAYS = 3
EDITABLE = ("draft", "needs_correction")
FIELDS = ("expense_date", "company_id", "category_id", "amount_fils", "vat_fils", "supplier", "payment_method",
          "funded_by", "employee_name", "description", "notes", "exception_reason", "split_method", "advance_id",
          "vat_treatment", "vat_source")

SCHEMA = """
CREATE TABLE IF NOT EXISTS exp_companies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    account_id INTEGER,                          -- the Square account it was created from, if any
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS exp_branches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    company_id INTEGER NOT NULL REFERENCES exp_companies(id),
    name TEXT NOT NULL,
    shop_id INTEGER,                             -- the Square shop it matches, if any (for sales vs expenses)
    sort_order INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS exp_categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    restricted INTEGER NOT NULL DEFAULT 0,       -- 1 = payroll: only people with payroll access
    active INTEGER NOT NULL DEFAULT 1);

CREATE TABLE IF NOT EXISTS exp_access (            -- which branches a person may enter / review expenses for
    user_id INTEGER NOT NULL,
    branch_id INTEGER NOT NULL,
    PRIMARY KEY (user_id, branch_id));

CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    ref TEXT NOT NULL,
    seq INTEGER NOT NULL,
    status TEXT NOT NULL,
    expense_date TEXT NOT NULL,
    company_id INTEGER NOT NULL,
    category_id INTEGER NOT NULL,
    amount_fils INTEGER NOT NULL,                -- invoice total including VAT
    vat_fils INTEGER NOT NULL DEFAULT 0,
    currency TEXT NOT NULL,
    supplier TEXT NOT NULL DEFAULT '',
    payment_method TEXT NOT NULL,
    funded_by TEXT NOT NULL DEFAULT 'company',
    employee_name TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    exception_reason TEXT NOT NULL DEFAULT '',   -- set = no receipt; only the owner may approve
    split_method TEXT NOT NULL DEFAULT 'equal',
    submitted_by INTEGER NOT NULL,
    submitted_email TEXT NOT NULL,
    reviewer_id INTEGER,
    submit_token TEXT NOT NULL,                  -- one per form: sending it twice can't make two expenses
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    submitted_at TEXT,
    decided_at TEXT,
    decided_by INTEGER,
    UNIQUE (workspace_id, ref),
    UNIQUE (workspace_id, submit_token));
CREATE INDEX IF NOT EXISTS ix_exp_ws_status ON expenses(workspace_id, status);
CREATE INDEX IF NOT EXISTS ix_exp_ws_date ON expenses(workspace_id, expense_date);

CREATE TABLE IF NOT EXISTS exp_allocations (       -- each branch's share of one expense, in fils
    expense_id INTEGER NOT NULL REFERENCES expenses(id),
    branch_id INTEGER NOT NULL,
    position INTEGER NOT NULL,                   -- stable branch order the split was made in
    share_bp INTEGER,                            -- percentage in hundredths of a percent (percent splits)
    amount_fils INTEGER NOT NULL,
    PRIMARY KEY (expense_id, branch_id));

CREATE TABLE IF NOT EXISTS exp_receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    expense_id INTEGER NOT NULL REFERENCES expenses(id),
    version INTEGER NOT NULL,                    -- the expense version it was uploaded with
    filename TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    store_key TEXT NOT NULL,
    uploaded_by INTEGER NOT NULL,
    uploaded_email TEXT NOT NULL,
    uploaded_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS exp_events (            -- the expense history: append only, chained
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    expense_id INTEGER,
    ref TEXT,
    at TEXT NOT NULL,
    user_id INTEGER,
    email TEXT,
    role TEXT,
    action TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT 'ok',
    reason TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '{}',
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_expev_ws ON exp_events(workspace_id, id);
CREATE INDEX IF NOT EXISTS ix_expev_exp ON exp_events(expense_id, id);

CREATE TRIGGER IF NOT EXISTS exp_events_no_update BEFORE UPDATE ON exp_events
BEGIN SELECT RAISE(ABORT, 'expense history cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS exp_events_no_delete BEFORE DELETE ON exp_events
BEGIN SELECT RAISE(ABORT, 'expense history cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS exp_receipts_no_update BEFORE UPDATE ON exp_receipts
BEGIN SELECT RAISE(ABORT, 'receipts cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS exp_receipts_no_delete BEFORE DELETE ON exp_receipts
BEGIN SELECT RAISE(ABORT, 'receipts cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS expenses_no_delete BEFORE DELETE ON expenses
BEGIN SELECT RAISE(ABORT, 'expenses cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS expenses_final BEFORE UPDATE ON expenses
WHEN OLD.status IN ('approved', 'rejected', 'discarded')
BEGIN SELECT RAISE(ABORT, 'a decided expense cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS exp_alloc_final_upd BEFORE UPDATE ON exp_allocations
WHEN (SELECT status FROM expenses WHERE id=OLD.expense_id) IN ('approved', 'rejected', 'discarded')
BEGIN SELECT RAISE(ABORT, 'a decided expense cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS exp_alloc_final_del BEFORE DELETE ON exp_allocations
WHEN (SELECT status FROM expenses WHERE id=OLD.expense_id) IN ('approved', 'rejected', 'discarded')
BEGIN SELECT RAISE(ABORT, 'a decided expense cannot be changed'); END;
"""


class ExpenseError(Exception):
    pass


class Denied(ExpenseError):
    """The person may not do this (logged as an access denial)."""


class PossibleDuplicate(ExpenseError):
    """Looks like an expense that already exists; the person must confirm before saving.
    Duplicates are searched across the whole company, but the message itself names no record:
    the page lists only the matches this person may open (see duplicate_view)."""
    def __init__(self, matches):
        self.matches = matches
        super().__init__("This looks like an expense that was already entered. Check it, then tick "
                         "“This is not a duplicate” to save.")


def duplicate_view(u, matches):
    """(matches this person may fully open, how many others exist that they may not see).
    For the others only a generic warning is shown: no reference, supplier, date or amount."""
    mine = [m for m in matches if can_view_full(u, m)]
    return mine, len(matches) - len(mine)


def init_schema(c):
    from . import finance
    c.executescript(SCHEMA)
    finance.init_schema(c)


@contextmanager
def tx():
    """One all-or-nothing write (the connection is otherwise in autocommit mode)."""
    c = db.conn()
    if c.in_transaction:
        yield c
        return
    c.execute("BEGIN IMMEDIATE")
    try:
        yield c
    except BaseException:
        c.execute("ROLLBACK")
        raise
    c.execute("COMMIT")


def business_today():
    """Today in the business time zone (UAE by default), not the server's."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo(db.get_setting("sync_timezone") or "Asia/Dubai")).date()


# ---- money -------------------------------------------------------------------------------
def parse_fils(text, allow_zero=False):
    s = str(text or "").replace(",", "").replace("AED", "").strip()
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise ExpenseError("Enter the amount as a number, for example 250 or 1,250.50.")
    if not d.is_finite() or d.as_tuple().exponent < -2:
        raise ExpenseError("Amounts can have at most 2 decimals (fils).")
    fils = int(d * 100)
    if fils < 0 or (fils == 0 and not allow_zero):
        raise ExpenseError("The amount must be more than zero.")
    if fils > 10 ** 12:
        raise ExpenseError("That amount is too large.")
    return fils


def fmt(fils, cur=None):
    sign = "-" if fils < 0 else ""
    fils = abs(int(fils))
    s = f"{sign}{fils // 100:,}.{fils % 100:02d}"
    return f"{cur} {s}" if cur else s


def parse_percent_bp(text):
    """'33.33' -> 3333 (hundredths of a percent)."""
    s = str(text or "").replace("%", "").strip()
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise ExpenseError("Enter each percentage as a number, for example 50 or 33.33.")
    if not d.is_finite() or d.as_tuple().exponent < -2 or d < 0:
        raise ExpenseError("Percentages can have at most 2 decimals.")
    return int(d * 100)


def split(total, branch_ids, method="equal", values=None):
    """Branch shares in fils, in the given (stable) branch order: [(branch_id, fils, bp)].

    equal:   total // n each; the leftover fils go one at a time to the first branches.
    percent: values = {branch: basis points}, must add up to 100.00%; each share is rounded
             down to the fils and the leftover fils go one at a time in branch order.
    fixed:   values = {branch: fils}, must add up exactly to the total."""
    ids = list(dict.fromkeys(branch_ids))
    if not ids:
        raise ExpenseError("Choose at least one branch.")
    values = values or {}
    if len(ids) == 1:
        return [(ids[0], total, 10000 if method == "percent" else None)]
    if method == "equal":
        base, rest = divmod(total, len(ids))
        return [(b, base + (1 if i < rest else 0), None) for i, b in enumerate(ids)]
    if method == "percent":
        bps = [int(values.get(b, 0)) for b in ids]
        if sum(bps) != 10000:
            raise ExpenseError(f"The percentages add up to {Decimal(sum(bps)) / 100}%, not 100%.")
        shares = [total * bp // 10000 for bp in bps]
        rest = total - sum(shares)
        for i in range(rest):
            shares[i % len(ids)] += 1
        return [(b, s, bp) for b, s, bp in zip(ids, shares, bps)]
    if method == "fixed":
        shares = [int(values.get(b, 0)) for b in ids]
        if sum(shares) != total:
            raise ExpenseError(f"The branch amounts add up to {fmt(sum(shares))}, not the invoice total "
                               f"{fmt(total)}.")
        if any(s <= 0 for s in shares):
            raise ExpenseError("Each branch amount must be more than zero.")
        return [(b, s, None) for b, s in zip(ids, shares)]
    raise ExpenseError("Choose how to split the expense.")


# ---- who is this person? ----------------------------------------------------------------
def ws_of(u):
    return u["workspace_id"] if u["role"] == "member" else u["id"]


def role_of(u):
    if not u:
        return None
    if u["role"] != "member":
        return "owner"
    return u["expense_role"] if u["expense_role"] in ROLES else None


def has_expense_access(u):
    return role_of(u) is not None


def can_payroll(u):
    return role_of(u) == "owner" or bool(u["payroll_access"])


def can_partner(u):
    return role_of(u) == "owner" or bool(u["partner_access"])


def can_review_any(u):
    return role_of(u) in ("owner", "accountant")


def can_see_reports(u):
    return role_of(u) in ("owner", "accountant")


def branches(ws, active_only=True):
    q = ("SELECT b.*, c.name AS company_name FROM exp_branches b JOIN exp_companies c ON c.id=b.company_id "
         "WHERE b.workspace_id=?")
    if active_only:
        q += " AND b.active=1"
    return db.conn().execute(q + " ORDER BY c.name, b.sort_order, b.name, b.id", (ws,)).fetchall()


def companies(ws, active_only=True):
    q = "SELECT * FROM exp_companies WHERE workspace_id=?" + (" AND active=1" if active_only else "")
    return db.conn().execute(q + " ORDER BY name, id", (ws,)).fetchall()


def categories(ws, u=None, active_only=True):
    q = "SELECT * FROM exp_categories WHERE workspace_id=?" + (" AND active=1" if active_only else "")
    rows = db.conn().execute(q + " ORDER BY name", (ws,)).fetchall()
    if u is not None and not can_payroll(u):
        rows = [r for r in rows if not r["restricted"]]
    return rows


def branch_order(ws):
    """Stable branch order used for every split and listing: {branch_id: position}."""
    return {b["id"]: i for i, b in enumerate(branches(ws, active_only=False))}


def my_branch_ids(u):
    """Branches this person may enter (and, for accountants, review) expenses for."""
    ws = ws_of(u)
    if role_of(u) == "owner":
        return {b["id"] for b in branches(ws)}
    if not role_of(u):
        return set()
    return {r[0] for r in db.conn().execute(
        "SELECT a.branch_id FROM exp_access a JOIN exp_branches b ON b.id=a.branch_id "
        "WHERE a.user_id=? AND b.workspace_id=? AND b.active=1", (u["id"], ws))}


def ensure_defaults(ws):
    c = db.conn()
    if not c.execute("SELECT 1 FROM exp_categories WHERE workspace_id=?", (ws,)).fetchone():
        c.executemany("INSERT INTO exp_categories(workspace_id, name, restricted) VALUES (?,?,?)",
                      [(ws, n, r) for n, r in DEFAULT_CATEGORIES])


def square_shops_to_place(ws):
    """Square shops that are not a branch yet, each with a suggested branch name. A Square
    account does not prove which legal company a shop belongs to, so the owner chooses the
    company for each one (import_shops) before anything is created."""
    with db.as_user(ws):
        shops = db.my_shops()
    taken = {r[0] for r in db.conn().execute("SELECT shop_id FROM exp_branches WHERE workspace_id=? AND shop_id IS NOT NULL", (ws,))}
    return [s for s in shops if s["id"] not in taken]


def import_shops(ws, mapping):
    """mapping: {shop_id: company_id} confirmed by the owner. Only those shops become branches.
    Returns how many branches were made."""
    with db.as_user(ws):
        shops = {s["id"]: s for s in db.my_shops()}
    comps = {c["id"] for c in companies(ws)}
    c = db.conn()
    made = 0
    with tx():
        for sid, cid in mapping.items():
            s = shops.get(int(sid))
            if not s:
                raise Denied("That shop isn't yours.")
            if int(cid) not in comps:
                raise ExpenseError("Choose a company for each shop you tick.")
            if c.execute("SELECT 1 FROM exp_branches WHERE workspace_id=? AND shop_id=?", (ws, s["id"])).fetchone():
                continue
            c.execute("INSERT INTO exp_branches(workspace_id, company_id, name, shop_id, sort_order, created_at) "
                      "VALUES (?,?,?,?,?,?)", (ws, int(cid), s["display_name"] or s["square_name"] or "Branch",
                                                s["id"], s["sort_order"] or 0, db.now_iso()))
            made += 1
    return made


def vat_rate_bp(ws):
    """The workspace's default VAT rate for standard-rated purchases (owner can change it)."""
    with db.as_user(ws):
        v = db.get_setting("expense_vat_rate_bp")
    return int(v) if v and str(v).isdigit() else config.VAT_RATE_BP


def set_vat_rate(u, text):
    if role_of(u) != "owner":
        raise Denied("Only the owner can change the VAT rate.")
    bp = parse_percent_bp(text)
    if bp > 5000:
        raise ExpenseError("That VAT rate looks wrong.")
    ws = ws_of(u)
    old = vat_rate_bp(ws)
    with db.as_user(ws):
        db.set_setting("expense_vat_rate_bp", str(bp))
    with tx():
        event(ws, u, "vat_rate_changed", detail={"from_bp": old, "to_bp": bp})


def vat_from_total(total, bp):
    """VAT inside a VAT-inclusive total, to the nearest fils."""
    return (total * bp + (10000 + bp) // 2) // (10000 + bp)


VAT_TREATMENTS = {"standard": "Standard rated", "zero": "Zero rated", "exempt": "Exempt", "none": "No VAT / not registered"}


def add_company(ws, name):
    name = (name or "").strip()[:120]
    if not name:
        raise ExpenseError("Enter the company name.")
    return db.conn().execute("INSERT INTO exp_companies(workspace_id, name, created_at) VALUES (?,?,?)",
                             (ws, name, db.now_iso())).lastrowid


def add_branch(ws, company_id, name):
    name = (name or "").strip()[:120]
    if not name:
        raise ExpenseError("Enter the branch name.")
    if not db.conn().execute("SELECT 1 FROM exp_companies WHERE id=? AND workspace_id=?", (company_id, ws)).fetchone():
        raise ExpenseError("Choose the company this branch belongs to.")
    return db.conn().execute("INSERT INTO exp_branches(workspace_id, company_id, name, created_at) VALUES (?,?,?,?)",
                             (ws, company_id, name, db.now_iso())).lastrowid


def add_category(ws, name, restricted=False):
    name = (name or "").strip()[:80]
    if not name:
        raise ExpenseError("Enter the category name.")
    return db.conn().execute("INSERT INTO exp_categories(workspace_id, name, restricted) VALUES (?,?,?)",
                             (ws, name, 1 if restricted else 0)).lastrowid


def set_access(owner, member_id, role, branch_ids, sales_access=True, payroll=False, partner=False):
    """The owner sets a team member's expense role and branches. Returns a list of the
    privileges that were newly given (for the owner alert)."""
    from . import auth
    ws = owner["id"]
    m = auth.get_member(ws, member_id)
    if not m:
        raise ExpenseError("Person not found.")
    role = role if role in ROLES else None
    valid = {b["id"] for b in branches(ws)}
    ids = sorted({int(x) for x in branch_ids if str(x).isdigit() and int(x) in valid})
    if role and not ids:
        raise ExpenseError("Choose at least one branch for this person's expenses.")
    if not sales_access and not role:
        raise ExpenseError("Give this person sales access, an expense role, or remove them.")
    gained = []
    if role == "accountant" and m["expense_role"] != "accountant":
        gained.append("Accountant (approves expenses)")
    if payroll and not m["payroll_access"]:
        gained.append("payroll access")
    if partner and not m["partner_access"]:
        gained.append("partner accounts access")
    c = db.conn()
    with tx():
        c.execute("UPDATE users SET expense_role=?, sales_access=?, payroll_access=?, partner_access=? WHERE id=?",
                  (role, 1 if sales_access else 0, 1 if payroll else 0, 1 if partner else 0, member_id))
        c.execute("DELETE FROM exp_access WHERE user_id=?", (member_id,))
        if role:
            c.executemany("INSERT INTO exp_access(user_id, branch_id) VALUES (?,?)", [(member_id, i) for i in ids])
        event(ws, owner, "access_changed", detail={"person": m["email"], "role": role, "branches": ids,
                                                     "sales": bool(sales_access), "payroll": bool(payroll),
                                                     "partner": bool(partner)})
    return gained


def _and_join(names):
    names = list(names)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1] if names else ""


def describe_access(m):
    """Plain words for a team member's expense access, e.g. "Accountant for Branch A and Branch B"
    (plus payroll / partner access when given). "No expense access" when they have none."""
    role = m["expense_role"] if m["expense_role"] in ROLES else None
    if not role:
        return "No expense access"
    ws = m["workspace_id"]
    ids = my_branch_ids(m)
    names = [b["name"] for b in branches(ws) if b["id"] in ids]
    text = f"{ROLES[role]} for {_and_join(names)}" if names else f"{ROLES[role]} (no branches)"
    extra = [t for t, on in (("payroll", m["payroll_access"]), ("partner accounts", m["partner_access"])) if on]
    return text + (f", with {_and_join(extra)} access" if extra else "")


def role_note(role):
    """One or two sentences for the invitation email: what this person will be able to do."""
    return f"Your expense role: {ROLES[role]}. {ROLE_HELP[role]}" if role in ROLES else ""


def check_access_choice(ws, role, branch_ids):
    """The same checks set_access makes, run before an invitation email is sent."""
    if role in ROLES:
        valid = {b["id"] for b in branches(ws)}
        if not {int(x) for x in branch_ids if str(x).isdigit() and int(x) in valid}:
            raise ExpenseError("Choose at least one expense branch for this person.")


def movable_to(owner, member_id):
    """Pending expenses waiting with the owner that this accountant may review: every branch on
    the expense is one of theirs, payroll categories only with payroll access, never their own
    submission, never a no-receipt exception (only the owner may approve those)."""
    from . import auth
    ws = owner["id"]
    m = auth.get_member(ws, member_id)
    if not m or m["expense_role"] != "accountant" or not m["verified_at"]:
        return []
    mine = my_branch_ids(m)
    restricted = {c["id"] for c in categories(ws, active_only=False) if c["restricted"]}
    rows = db.conn().execute(
        "SELECT * FROM expenses WHERE workspace_id=? AND status='pending' AND (reviewer_id=? OR reviewer_id IS NULL) "
        "AND submitted_by!=? AND exception_reason='' ORDER BY id", (ws, ws, member_id)).fetchall()
    out = []
    for e in rows:
        if e["category_id"] in restricted and not m["payroll_access"]:
            continue
        b = {a["branch_id"] for a in allocations(e["id"])}
        if b and b <= mine:
            out.append(e)
    return out


def move_pending_to(owner, member_id):
    """Moves every eligible pending expense from the owner to this accountant, recording each move
    in the expense history. Checked again inside the transaction. Returns how many moved."""
    from . import auth
    ws = owner["id"]
    c = db.conn()
    with tx():
        m = auth.get_member(ws, member_id)
        if not m or m["expense_role"] != "accountant":
            raise ExpenseError("This person is not an accountant.")
        if not m["verified_at"]:
            raise ExpenseError("They haven't accepted their invitation yet. Try again once they have.")
        moved = 0
        for e in movable_to(owner, member_id):
            n = c.execute("UPDATE expenses SET reviewer_id=?, updated_at=? WHERE id=? AND status='pending' "
                          "AND (reviewer_id=? OR reviewer_id IS NULL)",
                          (member_id, db.now_iso(), e["id"], ws)).rowcount
            if n:
                moved += 1
                event(ws, owner, "reassigned", get(ws, e["id"]),
                      detail={"from_id": e["reviewer_id"], "to_id": member_id, "to": m["email"]})
    return moved


def remove_person(member_id):
    db.conn().execute("DELETE FROM exp_access WHERE user_id=?", (member_id,))


# ---- the protected history --------------------------------------------------------------
def _hash(prev, row):
    body = json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256((prev + "|" + body).encode()).hexdigest()


def _event_fields(r):
    return {k: r[k] for k in ("workspace_id", "expense_id", "ref", "at", "user_id", "email", "role", "action",
                              "outcome", "reason", "detail")}


def event(ws, u, action, expense=None, reason="", detail=None, outcome="ok"):
    """Adds one entry to the expense history (inside the caller's transaction if there is one)."""
    from . import security
    c = db.conn()
    prev = c.execute("SELECT hash FROM exp_events WHERE workspace_id=? ORDER BY id DESC LIMIT 1", (ws,)).fetchone()
    prev = prev["hash"] if prev else "0" * 64
    row = {"workspace_id": ws, "expense_id": expense["id"] if expense else None,
           "ref": expense["ref"] if expense else None, "at": db.now_iso(),
           "user_id": u["id"] if u else None, "email": u["email"] if u else None,
           "role": role_of(u) if u else "system", "action": action, "outcome": outcome,
           "reason": security.redact(str(reason or ""))[:1000],
           "detail": json.dumps(detail or {}, sort_keys=True, default=str)[:4000]}
    h = _hash(prev, row)
    c.execute("INSERT INTO exp_events(workspace_id, expense_id, ref, at, user_id, email, role, action, outcome, "
              "reason, detail, prev_hash, hash) VALUES (:workspace_id,:expense_id,:ref,:at,:user_id,:email,:role,"
              ":action,:outcome,:reason,:detail,:prev,:hash)", dict(row, prev=prev, hash=h))
    return h


def verify_history(ws):
    """(True, None) when every history entry is unchanged and none is missing, else (False, entry id)."""
    prev = "0" * 64
    for r in db.conn().execute("SELECT * FROM exp_events WHERE workspace_id=? ORDER BY id", (ws,)):
        if r["prev_hash"] != prev or _hash(prev, _event_fields(r)) != r["hash"]:
            return False, r["id"]
        prev = r["hash"]
    return True, None


def history(expense_id):
    return db.conn().execute("SELECT * FROM exp_events WHERE expense_id=? ORDER BY id", (expense_id,)).fetchall()


def _history_where(ws, text="", action=""):
    q, a = "workspace_id=?", [ws]
    if action:
        q += " AND action=?"; a.append(action)
    if text:
        like = f"%{text.strip()}%"
        q += " AND (ref LIKE ? OR email LIKE ? OR reason LIKE ? OR detail LIKE ? OR action LIKE ?)"
        a += [like] * 5
    return q, a


def search_history(ws, text="", action="", limit=300, offset=0):
    q, a = _history_where(ws, text, action)
    return db.conn().execute(f"SELECT * FROM exp_events WHERE {q} ORDER BY id DESC LIMIT ? OFFSET ?",
                             a + [int(limit), int(offset)]).fetchall()


def count_history(ws, text="", action=""):
    q, a = _history_where(ws, text, action)
    return db.conn().execute(f"SELECT COUNT(*) FROM exp_events WHERE {q}", a).fetchone()[0]


def history_actions(ws):
    return [r[0] for r in db.conn().execute("SELECT DISTINCT action FROM exp_events WHERE workspace_id=? ORDER BY action", (ws,))]


# ---- expenses: reading ------------------------------------------------------------------
def get(ws, expense_id):
    return db.conn().execute("SELECT * FROM expenses WHERE id=? AND workspace_id=?", (expense_id, ws)).fetchone()


def allocations(expense_id):
    return db.conn().execute(
        "SELECT a.*, b.name AS branch_name, b.company_id, c.name AS company_name FROM exp_allocations a "
        "JOIN exp_branches b ON b.id=a.branch_id JOIN exp_companies c ON c.id=b.company_id "
        "WHERE a.expense_id=? ORDER BY a.position", (expense_id,)).fetchall()


def receipts_of(expense_id):
    return db.conn().execute("SELECT * FROM exp_receipts WHERE expense_id=? ORDER BY id", (expense_id,)).fetchall()


def _category(ws, cid):
    return db.conn().execute("SELECT * FROM exp_categories WHERE id=? AND workspace_id=?", (cid, ws)).fetchone()


def access_level(u, e):
    """How much of one expense this person may see, using their access *today* (even for an
    expense they submitted themselves before their branches were reduced):
      None      - nothing (wrong workspace, no role, payroll category without payroll access,
                  none of its branches, or Expense Staff looking at someone else's expense);
      "partial" - a shared invoice where they hold only some of the branches: only those
                  branches' shares, no receipt (it shows the whole invoice), no other
                  branches' amounts and no detailed history;
      "full"    - the whole record: the owner, or someone who holds every branch on it
                  (this is how the assigned reviewer verifies the invoice)."""
    if not e or e["workspace_id"] != ws_of(u):
        return None
    r = role_of(u)
    if not r:
        return None
    cat = _category(e["workspace_id"], e["category_id"])
    if cat and cat["restricted"] and not can_payroll(u):
        return None
    if r == "owner":
        return "full"
    if r == "staff" and e["submitted_by"] != u["id"]:
        return None
    theirs = {a["branch_id"] for a in allocations(e["id"])}
    mine = my_branch_ids(u)
    if not theirs & mine:
        return None
    return "full" if theirs <= mine else "partial"


def can_view(u, e):
    return access_level(u, e) is not None


def can_view_full(u, e):
    return access_level(u, e) == "full"


def visible_shares(u, e):
    """The branch shares this person may see (all of them with full access)."""
    al = allocations(e["id"])
    if access_level(u, e) == "full":
        return al
    mine = my_branch_ids(u)
    return [a for a in al if a["branch_id"] in mine]


def shown(u, e, level=None):
    """A copy of the expense for lists and pages: shown_fils is the invoice total with full
    access, otherwise only the sum of this person's branch shares."""
    level = level or access_level(u, e)
    d = dict(e)
    d["access"] = level
    d["partial"] = level == "partial"
    d["shown_fils"] = e["amount_fils"] if level == "full" else sum(a["amount_fils"] for a in visible_shares(u, e))
    return d


def review_problem(u, e):
    """Why this person can't decide on this expense (None = they can).

    - Nobody decides on an expense they submitted, the owner included.
    - An accountant decides only on expenses assigned to them, and only while they still hold
      every branch on it (and payroll access for a payroll category).
    - The owner may decide on any other person's expense (the documented exception route,
      e.g. no-receipt expenses, or when the assigned reviewer is unavailable)."""
    r = role_of(u)
    if e["status"] != "pending":
        return "Only an expense that is pending review can be decided."
    if e["submitted_by"] == u["id"]:
        return "You can't review an expense you submitted. Another reviewer must decide on it."
    if r not in ("owner", "accountant"):
        return "Only an accountant or the owner can review expenses."
    cat = _category(e["workspace_id"], e["category_id"])
    if cat and cat["restricted"] and not can_payroll(u):
        return "This expense is in a payroll category."
    if r == "accountant":
        mine = my_branch_ids(u)
        if not all(a["branch_id"] in mine for a in allocations(e["id"])):
            return "This expense includes a branch you don't review."
        if e["reviewer_id"] != u["id"]:
            return "This expense is assigned to another reviewer."
    return None


def _visible_sql(u, alias="e"):
    """SQL conditions for every expense this person may see at least partly. It is the same
    rule as access_level, applied in the database, so filters and paging never lose records."""
    ws = ws_of(u)
    r = role_of(u)
    q, a = [f"{alias}.workspace_id=?", f"{alias}.status!='discarded'"], [ws]
    if not r:
        return " AND ".join(q + ["0"]), a
    if not can_payroll(u):
        q.append(f"{alias}.category_id NOT IN (SELECT id FROM exp_categories WHERE workspace_id=? AND restricted=1)")
        a.append(ws)
    if r != "owner":
        mine = sorted(my_branch_ids(u))
        if not mine:
            q.append("0")
        else:
            q.append(f"{alias}.id IN (SELECT expense_id FROM exp_allocations WHERE branch_id IN ({','.join('?' * len(mine))}))")
            a += mine
        if r == "staff":
            q.append(f"{alias}.submitted_by=?"); a.append(u["id"])
    return " AND ".join(q), a


def visible_query(u, status=None, branch_id=None, mine_only=False, statuses=None, submitted_before=None,
                  reviewer_id=None):
    w, a = _visible_sql(u)
    if status:
        w += " AND e.status=?"; a.append(status)
    if statuses:
        w += f" AND e.status IN ({','.join('?' * len(statuses))})"; a += list(statuses)
    if mine_only:
        w += " AND e.submitted_by=?"; a.append(u["id"])
    if branch_id:
        w += " AND e.id IN (SELECT expense_id FROM exp_allocations WHERE branch_id=?)"; a.append(int(branch_id))
    if submitted_before:
        w += " AND substr(COALESCE(e.submitted_at, e.created_at),1,10)<=?"; a.append(submitted_before)
    if reviewer_id is not None:
        w += " AND (e.reviewer_id=? OR e.reviewer_id IS NULL)"; a.append(reviewer_id)
    return w, a


def count_visible(u, **kw):
    w, a = visible_query(u, **kw)
    return db.conn().execute(f"SELECT COUNT(*) FROM expenses e WHERE {w}", a).fetchone()[0]


def visible(u, status=None, branch_id=None, mine_only=False, limit=500, offset=0, **kw):
    """Expenses this person may see, newest first, each as shown(): permissions and filters are
    applied before paging. limit=None returns them all."""
    w, a = visible_query(u, status=status, branch_id=branch_id, mine_only=mine_only, **kw)
    q = f"SELECT e.* FROM expenses e WHERE {w} ORDER BY e.id DESC"
    if limit is not None:
        q += " LIMIT ? OFFSET ?"; a = a + [int(limit), int(offset)]
    out = []
    for e in db.conn().execute(q, a).fetchall():
        level = access_level(u, e)
        if level:                                    # always true: the SQL is the same rule
            out.append(shown(u, e, level))
    return out


def action_lists(u, today=None):
    """What needs this person's attention. Never cut off: every open item is listed however
    many records the workspace has."""
    today = today or business_today()
    r = role_of(u)
    out = {"returned": [], "to_review": [], "overdue": [], "drafts": []}
    out["returned"] = visible(u, status="needs_correction", mine_only=True, limit=None)
    out["drafts"] = visible(u, status="draft", mine_only=True, limit=None)
    if r in ("owner", "accountant"):
        pend = visible(u, status="pending", limit=None, reviewer_id=None if r == "owner" else u["id"])
        out["to_review"] = [e for e in pend if review_problem(u, e) is None]
    if r == "owner":
        cutoff = (today - timedelta(days=OVERDUE_DAYS)).isoformat()
        out["overdue"] = visible(u, statuses=("pending", "needs_correction"), submitted_before=cutoff, limit=None)
    return out


# ---- expenses: writing ------------------------------------------------------------------
def new_submit_token():
    return secrets.token_urlsafe(18)


def _clean(form, u, ws):
    """Checks a submitted form. Returns (fields, allocation list)."""
    def txt(k, n=500):
        return str(form.get(k) or "").strip()[:n]
    out = {}
    try:
        d = date.fromisoformat(txt("expense_date", 10))
    except ValueError:
        raise ExpenseError("Choose the expense date.")
    if d > business_today() + timedelta(days=1):
        raise ExpenseError("The expense date can't be in the future.")
    out["expense_date"] = d.isoformat()
    from . import finance
    finance.check_open(ws, out["expense_date"])
    comp = txt("company_id", 12)
    if not comp.isdigit() or not db.conn().execute("SELECT 1 FROM exp_companies WHERE id=? AND workspace_id=? AND active=1",
                                                   (int(comp), ws)).fetchone():
        raise ExpenseError("Choose the company.")
    out["company_id"] = int(comp)
    cat = txt("category_id", 12)
    row = _category(ws, int(cat)) if cat.isdigit() else None
    if not row or not row["active"]:
        raise ExpenseError("Choose the expense category.")
    if row["restricted"] and not can_payroll(u):
        raise Denied("You don't have access to payroll categories.")
    out["category_id"] = row["id"]
    out["amount_fils"] = parse_fils(form.get("amount"))
    treat = txt("vat_treatment", 10) or "standard"
    if treat not in VAT_TREATMENTS:
        raise ExpenseError("Choose the VAT treatment.")
    out["vat_treatment"] = treat
    vat_text = txt("vat", 20)
    if treat != "standard":
        out["vat_fils"], out["vat_source"] = 0, "entered"
        if vat_text and parse_fils(vat_text, allow_zero=True):
            raise ExpenseError("Only a standard-rated purchase has VAT.")
    elif vat_text and not form.get("vat_auto"):
        out["vat_fils"], out["vat_source"] = parse_fils(vat_text, allow_zero=True), "entered"
    else:                                    # not typed: estimated at the default rate until the accountant checks the invoice
        out["vat_fils"], out["vat_source"] = vat_from_total(out["amount_fils"], vat_rate_bp(ws)), "estimated"
    if out["vat_fils"] >= out["amount_fils"]:
        raise ExpenseError("VAT must be less than the total amount.")
    out["supplier"] = txt("supplier", 200)
    if not out["supplier"]:
        raise ExpenseError("Enter the supplier or beneficiary.")
    pm = txt("payment_method", 20)
    if pm not in PAYMENT_METHODS:
        raise ExpenseError("Choose the payment method.")
    out["payment_method"] = pm
    fb = txt("funded_by", 20) or "company"
    if fb not in FUNDED_BY:
        raise ExpenseError("Choose who paid for it.")
    out["funded_by"] = fb
    out["employee_name"] = txt("employee_name", 120)
    out["advance_id"] = None
    if fb == "advance":
        adv = txt("advance_id", 12)
        a = finance.get_advance(ws, int(adv)) if adv.isdigit() else None
        if not a:
            raise ExpenseError("Choose the advance this was paid from.")
        if a["branch_id"] not in my_branch_ids(u) and role_of(u) != "owner":
            raise Denied("That advance belongs to a branch you don't have.")
        out["advance_id"] = a["id"]
        out["employee_name"] = out["employee_name"] or a["employee_name"]
    if fb in ("advance", "personal") and not out["employee_name"]:
        raise ExpenseError("Enter the employee who paid (for an advance or a reimbursement).")
    out["description"] = txt("description", 1000)
    if not out["description"]:
        raise ExpenseError("Describe what was bought.")
    out["notes"] = txt("notes", 2000)
    out["exception_reason"] = txt("exception_reason", 1000) if form.get("no_receipt") else ""
    if form.get("no_receipt") and not out["exception_reason"]:
        raise ExpenseError("Explain why there is no receipt.")
    # branches and how the expense is shared
    allowed = my_branch_ids(u)
    order = branch_order(ws)
    chosen = sorted({int(x) for x in form.getlist("branch") if str(x).isdigit()}, key=lambda b: order.get(b, 1 << 30))
    if not chosen:
        raise ExpenseError("Choose the branch (or branches) this expense is for.")
    if any(b not in allowed for b in chosen):
        raise Denied("You can only enter expenses for your own branches.")
    method = txt("split_method", 10) or "equal"
    if method not in SPLITS:
        raise ExpenseError("Choose how to split the expense.")
    values = {}
    if len(chosen) > 1 and method == "percent":
        values = {b: parse_percent_bp(form.get(f"share_{b}")) for b in chosen}
    elif len(chosen) > 1 and method == "fixed":
        values = {b: parse_fils(form.get(f"share_{b}")) for b in chosen}
    out["split_method"] = method if len(chosen) > 1 else "equal"
    return out, split(out["amount_fils"], chosen, out["split_method"], values)


def _write_allocations(c, expense_id, alloc):
    c.execute("DELETE FROM exp_allocations WHERE expense_id=?", (expense_id,))
    c.executemany("INSERT INTO exp_allocations(expense_id, branch_id, position, share_bp, amount_fils) VALUES (?,?,?,?,?)",
                  [(expense_id, b, i, bp, amt) for i, (b, amt, bp) in enumerate(alloc)])


def _add_receipt(c, ws, u, e_id, version, upload):
    """upload: (filename, bytes) or None."""
    from . import receipts
    if not upload or not upload[1]:
        return None
    info = receipts.save(upload[1], ws)
    name = "".join(ch for ch in (upload[0] or "receipt") if ch.isalnum() or ch in "._- ")[:100] or "receipt"
    return c.execute("INSERT INTO exp_receipts(workspace_id, expense_id, version, filename, mime, size, sha256, "
                     "store_key, store_name, store_version, uploaded_by, uploaded_email, uploaded_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (ws, e_id, version, name, info["mime"], info["size"], info["sha256"], info["key"], info["store"],
                      info["version"], u["id"], u["email"], db.now_iso())).lastrowid


def create(u, form, upload=None, submit=False):
    """Saves a new expense (as a draft, or straight to review). Sending the same form twice
    (same submit_token) returns the first expense instead of making a second one.
    Returns (expense row, created: bool)."""
    from . import receipts
    ws = ws_of(u)
    if role_of(u) not in ("owner", "manager", "accountant", "staff"):
        raise Denied("You don't have access to expenses.")
    token = str(form.get("submit_token") or "")[:64]
    if len(token) < 16:
        raise ExpenseError("The form expired. Reload the page and try again.")
    c = db.conn()
    old = c.execute("SELECT * FROM expenses WHERE workspace_id=? AND submit_token=?", (ws, token)).fetchone()
    if old:
        return old, False
    fields, alloc = _clean(form, u, ws)
    if upload and upload[1]:
        receipts.check(upload[1])
    from . import finance
    dups = finance.possible_duplicates(ws, fields, receipt_sha=receipts.fingerprint(upload[1]) if upload and upload[1] else None)
    dup_note = ""
    if dups:
        if not form.get("confirm_not_duplicate"):
            raise PossibleDuplicate(dups)
        dup_note = "Possible duplicate of " + ", ".join(d["ref"] for d in dups) + " (the person who entered it confirmed it is not)"
    now = db.now_iso()
    try:
        with tx():
            old = c.execute("SELECT * FROM expenses WHERE workspace_id=? AND submit_token=?", (ws, token)).fetchone()
            if old:
                return old, False
            seq = (c.execute("SELECT MAX(seq) FROM expenses WHERE workspace_id=?", (ws,)).fetchone()[0] or 0) + 1
            ref = f"EXP-{fields['expense_date'][:4]}-{seq:05d}"
            eid = c.execute(
                f"INSERT INTO expenses(workspace_id, ref, seq, status, currency, submitted_by, submitted_email, "
                f"submit_token, created_at, updated_at, {', '.join(FIELDS)}) VALUES (?,?,?,?,?,?,?,?,?,?,"
                f"{','.join('?' * len(FIELDS))})",
                [ws, ref, seq, "draft", config.EXPENSE_CURRENCY, u["id"], u["email"], token, now, now]
                + [fields[k] for k in FIELDS]).lastrowid
            _write_allocations(c, eid, alloc)
            rid = _add_receipt(c, ws, u, eid, 1, upload)
            if dup_note:
                c.execute("UPDATE expenses SET duplicate_note=? WHERE id=?", (dup_note, eid))
            e = get(ws, eid)
            event(ws, u, "created", e, detail=_snapshot(e, alloc, rid))
            if dup_note:
                event(ws, u, "duplicate_confirmed", e, reason=dup_note)
            if submit:
                e = _submit(c, ws, u, e)
    except sqlite3.IntegrityError:            # the same form sent twice at the same moment
        old = c.execute("SELECT * FROM expenses WHERE workspace_id=? AND submit_token=?", (ws, token)).fetchone()
        if old:
            return old, False
        raise
    return e, True


def _snapshot(e, alloc=None, receipt_id=None):
    d = {k: e[k] for k in FIELDS}
    if alloc is not None:
        d["branches"] = [{"branch_id": b, "fils": amt, "bp": bp} for b, amt, bp in alloc]
    if receipt_id:
        d["receipt_id"] = receipt_id
    return d


def update(u, expense_id, form, upload=None):
    """The submitter corrects a draft or a returned expense. Every changed field is kept in the history."""
    from . import finance, receipts
    ws = ws_of(u)
    c = db.conn()
    note = str(form.get("change_note") or "").strip()[:500]
    e = get(ws, expense_id)
    if not e or not can_view_full(u, e):
        raise Denied("Expense not found.")
    if e["submitted_by"] != u["id"]:
        raise Denied("Only the person who entered this expense can change it.")
    if e["status"] not in EDITABLE:
        raise ExpenseError("This expense can't be changed now.")
    if e["status"] == "needs_correction" and not meaningful_note(note):
        raise ExpenseError("Explain what you corrected (at least a few words), so the reviewer can check it.")
    fields, alloc = _clean(form, u, ws)
    if upload and upload[1]:
        receipts.check(upload[1])
    sha = receipts.fingerprint(upload[1]) if upload and upload[1] else None
    dup_note = ""
    key_changed = sha or any(str(fields[k]) != str(e[k]) for k in ("amount_fils", "supplier", "expense_date"))
    if key_changed:                          # check again, leaving this expense itself out
        dups = finance.possible_duplicates(ws, fields, exclude_id=e["id"], receipt_sha=sha)
        if dups:
            if not form.get("confirm_not_duplicate"):
                raise PossibleDuplicate(dups)
            dup_note = ("Possible duplicate of " + ", ".join(d["ref"] for d in dups)
                        + " (the person who corrected it confirmed it is not)")
    with tx():
        e = get(ws, expense_id)
        if not e or e["status"] not in EDITABLE or e["submitted_by"] != u["id"]:
            raise ExpenseError("This expense can't be changed now.")
        before = _snapshot(e, [(a["branch_id"], a["amount_fils"], a["share_bp"]) for a in allocations(e["id"])])
        version = e["version"] + 1
        c.execute(f"UPDATE expenses SET {', '.join(k + '=?' for k in FIELDS)}, version=?, updated_at=? WHERE id=?",
                  [fields[k] for k in FIELDS] + [version, db.now_iso(), e["id"]])
        _write_allocations(c, e["id"], alloc)
        rid = _add_receipt(c, ws, u, e["id"], version, upload)
        e = get(ws, e["id"])
        after = _snapshot(e, alloc)
        changes = {k: {"from": before[k], "to": after[k]} for k in after if before.get(k) != after[k]}
        if rid:
            changes["receipt"] = {"to": rid}
        event(ws, u, "corrected" if before and e["status"] == "needs_correction" else "edited", e,
              reason=note, detail={"version": version, "changes": changes})
        if dup_note:
            c.execute("UPDATE expenses SET duplicate_note=? WHERE id=?", (dup_note, e["id"]))
            event(ws, u, "duplicate_confirmed", e, reason=dup_note)
            e = get(ws, e["id"])
    return e


def meaningful_note(text):
    """A correction note must say something: at least 8 characters including 3 letters, and
    not a placeholder such as 'ok', 'done', 'fixed' or 'corrected'."""
    t = " ".join(str(text or "").split()).lower()
    if len(t) < 8 or sum(ch.isalpha() for ch in t) < 3:
        return False
    return t.strip(" .!") not in {"ok ok ok", "done done", "corrected", "fixed it", "see above", "as requested",
                                  "changed it", "updated it", "correction"}


def _pick_reviewer(ws, e, submitter):
    """Who decides on the expense:
    - an expense with no receipt (a documented exception) goes to the owner, the only person
      who may approve it; if the owner entered it themselves nobody else can approve it, so
      it can't be sent without a receipt;
    - otherwise the accountant who reviewed it before (a corrected expense goes back to the
      same person) if they still cover it, else the accountant covering every branch with the
      fewest pending reviews; otherwise the owner (unless the owner submitted it)."""
    from . import auth
    if e["exception_reason"]:
        if submitter["id"] == ws:
            raise ExpenseError("Only the owner can approve an expense without a receipt, and nobody approves "
                               "their own expense. Attach the receipt to send it.")
        return ws
    branch_ids = {a["branch_id"] for a in allocations(e["id"])}
    cat = _category(ws, e["category_id"])
    best = None
    for m in auth.members_of(ws):
        if m["id"] == submitter["id"] or m["expense_role"] != "accountant" or not m["verified_at"]:
            continue
        if cat and cat["restricted"] and not m["payroll_access"]:
            continue
        if not branch_ids <= my_branch_ids(m):
            continue
        if m["id"] == e["reviewer_id"]:
            return m["id"]
        load = db.conn().execute("SELECT COUNT(*) FROM expenses WHERE reviewer_id=? AND status='pending'",
                                 (m["id"],)).fetchone()[0]
        if best is None or load < best[0]:
            best = (load, m["id"])
    if best:
        return best[1]
    if submitter["id"] != ws:
        return ws
    raise ExpenseError("There is no other reviewer for this expense. Ask the owner to give an accountant "
                       "access to its branches.")


def _submit(c, ws, u, e):
    from . import finance
    finance.check_open(ws, e["expense_date"])
    if e["status"] not in EDITABLE:
        raise ExpenseError("This expense was already submitted.")
    if not receipts_of(e["id"]) and not e["exception_reason"]:
        raise ExpenseError("Attach the invoice or receipt, or tick “No receipt” and explain why.")
    reviewer = _pick_reviewer(ws, e, u)
    resub = e["status"] == "needs_correction"
    c.execute("UPDATE expenses SET status='pending', reviewer_id=?, submitted_at=?, updated_at=? WHERE id=?",
              (reviewer, db.now_iso(), db.now_iso(), e["id"]))
    e = get(ws, e["id"])
    event(ws, u, "resubmitted" if resub else "submitted", e, detail={"version": e["version"], "reviewer_id": reviewer})
    return e


def submit(u, expense_id):
    ws = ws_of(u)
    c = db.conn()
    with tx():
        e = get(ws, expense_id)
        if not e or not can_view_full(u, e):
            raise Denied("Expense not found.")
        if e["submitted_by"] != u["id"]:
            raise Denied("Only the person who entered this expense can submit it.")
        if e["status"] == "pending":
            return e                                 # pressing Submit twice changes nothing
        return _submit(c, ws, u, e)


def discard(u, expense_id):
    ws = ws_of(u)
    c = db.conn()
    with tx():
        e = get(ws, expense_id)
        if not e or e["submitted_by"] != u["id"] or not can_view(u, e):
            raise Denied("Expense not found.")
        if e["status"] != "draft":
            raise ExpenseError("Only a draft can be discarded.")
        c.execute("UPDATE expenses SET status='discarded', updated_at=? WHERE id=?", (db.now_iso(), e["id"]))
        event(ws, u, "discarded", e)


def decide(u, expense_id, decision, reason=""):
    """approve | reject | return. Reject and return need a reason."""
    ws = ws_of(u)
    reason = (reason or "").strip()
    new = {"approve": "approved", "reject": "rejected", "return": "needs_correction"}.get(decision)
    if not new:
        raise ExpenseError("Unknown decision.")
    c = db.conn()
    with tx():
        e = get(ws, expense_id)
        if not e or not can_view_full(u, e):
            raise Denied("Expense not found.")
        if e["status"] == new and e["decided_by"] == u["id"]:
            return e                                 # the same button pressed twice
        problem = review_problem(u, e)
        if problem:
            raise Denied(problem) if e["status"] == "pending" else ExpenseError(problem)
        from . import finance
        finance.check_open(ws, e["expense_date"])
        if decision in ("reject", "return") and len(reason) < 3:
            raise ExpenseError("Give a reason, so the person knows what to do.")
        if decision == "approve" and e["exception_reason"] and role_of(u) != "owner":
            raise Denied("This expense has no receipt (a documented exception): only the owner can approve it.")
        c.execute("UPDATE expenses SET status=?, decided_at=?, decided_by=?, updated_at=? WHERE id=?",
                  (new, db.now_iso(), u["id"], db.now_iso(), e["id"]))
        e2 = get(ws, e["id"])
        event(ws, u, {"approve": "approved", "reject": "rejected", "return": "returned"}[decision], e2, reason=reason,
              detail={"version": e["version"], "amount_fils": e["amount_fils"],
                      "exception": bool(e["exception_reason"])})
    return e2


def record_vat(u, expense_id, vat_text, treatment="standard"):
    """The reviewer records the VAT actually shown on the invoice (before deciding)."""
    ws = ws_of(u)
    if treatment not in VAT_TREATMENTS:
        raise ExpenseError("Choose the VAT treatment.")
    with tx() as c:
        e = get(ws, expense_id)
        if not e or not can_view_full(u, e):
            raise Denied("Expense not found.")
        problem = review_problem(u, e)
        if problem:
            raise Denied(problem)
        from . import finance
        finance.check_open(ws, e["expense_date"])
        vat = parse_fils(vat_text or "0", allow_zero=True) if treatment == "standard" else 0
        if vat >= e["amount_fils"]:
            raise ExpenseError("VAT must be less than the total amount.")
        c.execute("UPDATE expenses SET vat_fils=?, vat_treatment=?, vat_source='invoice', updated_at=? WHERE id=?",
                  (vat, treatment, db.now_iso(), e["id"]))
        event(ws, u, "vat_recorded", e, detail={"from_fils": e["vat_fils"], "to_fils": vat, "from_source": e["vat_source"],
                                                 "treatment": treatment})
    return get(ws, expense_id)


def comment(u, expense_id, text):
    ws = ws_of(u)
    e = get(ws, expense_id)
    if not e or not can_view_full(u, e):
        raise Denied("Only people who can see the whole expense can comment on it.")
    text = (text or "").strip()
    if not text:
        raise ExpenseError("Write a comment first.")
    with tx():
        event(ws, u, "comment", e, reason=text)


def receipt_row(u, expense_id, receipt_id):
    """The receipt row, only if this person may see the WHOLE expense (role, every branch on it,
    payroll). The original receipt shows the entire invoice, so someone who holds only some of
    the branches of a shared invoice can't open it."""
    ws = ws_of(u)
    e = get(ws, expense_id)
    if not e or not can_view_full(u, e):
        raise Denied("Receipt not found.")
    r = db.conn().execute("SELECT * FROM exp_receipts WHERE id=? AND expense_id=? AND workspace_id=?",
                          (receipt_id, e["id"], ws)).fetchone()
    if not r:
        raise Denied("Receipt not found.")
    return e, r


def receipt_for(u, expense_id, receipt_id):
    """(receipt row, bytes) if this person may open it (files kept by the website itself)."""
    from . import receipts
    e, r = receipt_row(u, expense_id, receipt_id)
    data = receipts.load(r["store_key"], r["sha256"], r["store_version"], r["store_name"])
    if data is None:
        raise ExpenseError("The receipt file is missing or was changed after upload.")
    return r, data


# ---- approved totals --------------------------------------------------------------------
def period_key(d, group):
    d = date.fromisoformat(d) if isinstance(d, str) else d
    if group == "day":
        return d.isoformat()
    if group == "week":
        return (d - timedelta(days=d.weekday())).isoformat()
    if group == "month":
        return d.strftime("%Y-%m")
    if group == "year":
        return str(d.year)
    return "all"


def previous_range(dfrom, dto):
    """The period just before, of the same length. Whole calendar months compare with the same
    number of whole months before them (November with all of October, a year with the year before)."""
    a, b = date.fromisoformat(dfrom), date.fromisoformat(dto)
    if a.day == 1 and (b + timedelta(days=1)).day == 1:
        months = (b.year - a.year) * 12 + b.month - a.month + 1
        m = a.year * 12 + a.month - 1 - months
        start = date(m // 12, m % 12 + 1, 1)
        return start.isoformat(), (a - timedelta(days=1)).isoformat()
    n = (b - a).days + 1
    return (a - timedelta(days=n)).isoformat(), (a - timedelta(days=1)).isoformat()


def report_scope(u, branch_ids=None, company_ids=None):
    """The branches a report may include: those asked for, within what this person may see."""
    ws = ws_of(u)
    allowed = {b["id"]: b for b in branches(ws, active_only=False)}
    if role_of(u) != "owner":
        mine = my_branch_ids(u)
        allowed = {k: v for k, v in allowed.items() if k in mine}
    ids = set(allowed)
    if branch_ids:
        ids &= {int(x) for x in branch_ids if str(x).isdigit()}
    if company_ids:
        cids = {int(x) for x in company_ids if str(x).isdigit()}
        ids = {i for i in ids if allowed[i]["company_id"] in cids}
    return ids


def _approved_rows(u, ids, dfrom, dto):
    ws = ws_of(u)
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    rows = db.conn().execute(
        f"SELECT e.id, e.ref, e.expense_date, e.supplier, e.description, e.amount_fils AS invoice_fils, e.vat_fils, e.vat_source, "
        f"e.funded_by, e.submitted_email, e.currency, a.amount_fils, a.branch_id, b.name AS branch_name, "
        f"b.company_id, c.name AS company_name, k.name AS category, k.restricted, a.position "
        f"FROM exp_allocations a JOIN expenses e ON e.id=a.expense_id JOIN exp_branches b ON b.id=a.branch_id "
        f"JOIN exp_companies c ON c.id=b.company_id JOIN exp_categories k ON k.id=e.category_id "
        f"WHERE e.workspace_id=? AND e.status='approved' AND e.expense_date BETWEEN ? AND ? "
        f"AND a.branch_id IN ({marks}) ORDER BY e.expense_date, e.id, a.position",
        [ws, dfrom, dto] + sorted(ids)).fetchall()
    if not can_payroll(u):
        rows = [r for r in rows if not r["restricted"]]
    if role_of(u) != "owner":                 # someone holding only some branches of a shared invoice
        mine = my_branch_ids(u)               # sees their shares, never the whole invoice total
        partial = {r["id"] for r in rows if not {a["branch_id"] for a in allocations(r["id"])} <= mine}
        if partial:
            rows = [dict(r, invoice_fils=None, vat_fils=None) if r["id"] in partial else r for r in rows]
    return rows


def report(u, dfrom, dto, branch_ids=None, company_ids=None, group="month"):
    """Approved expense totals. Every figure is a sum of branch shares, so a shared invoice
    counts once for the whole group and only each selected branch's share otherwise."""
    if not can_see_reports(u):
        raise Denied("Only the owner and accountants can see expense reports.")
    from . import finance
    ws = ws_of(u)
    ids = report_scope(u, branch_ids, company_ids)
    rows = _approved_rows(u, ids, dfrom, dto)
    pfrom, pto = previous_range(dfrom, dto)
    prev_rows = _approved_rows(u, ids, pfrom, pto)
    adj = [j for j in finance.adjustments(ws, dfrom, dto, ids) if can_payroll(u) or not j["restricted"]]
    prev_adj = [j for j in finance.adjustments(ws, pfrom, pto, ids) if can_payroll(u) or not j["restricted"]]
    vat = vat_shares([r["id"] for r in rows])

    def tally(key):
        out = {}
        for r in rows:
            k = key(r)
            out[k] = out.get(k, 0) + r["amount_fils"]
        for j in adj:                        # owner-authorised adjustments to closed months
            k = key({**dict(j), "expense_date": j["adj_date"]})
            out[k] = out.get(k, 0) + j["amount_fils"]
        return out
    total = sum(r["amount_fils"] for r in rows) + sum(j["amount_fils"] for j in adj)
    prev = sum(r["amount_fils"] for r in prev_rows) + sum(j["amount_fils"] for j in prev_adj)
    return {
        "from": dfrom, "to": dto, "group": group, "branch_ids": sorted(ids),
        "total": total, "previous": prev, "previous_from": pfrom, "previous_to": pto,
        "count": len({r["id"] for r in rows}),
        "by_branch": tally(lambda r: (r["company_name"], r["branch_name"])),
        "by_company": tally(lambda r: r["company_name"]),
        "by_category": tally(lambda r: r["category"]),
        "by_period": dict(sorted(tally(lambda r: period_key(r["expense_date"], group)).items())),
        "rows": rows, "currency": config.EXPENSE_CURRENCY,
        "adjustments": adj, "adjustment_total": sum(j["amount_fils"] for j in adj),
        "vat": sum(vat.get((r["id"], r["branch_id"]), 0) for r in rows), "vat_by_row": vat,
        "vat_estimated": sum(vat.get((r["id"], r["branch_id"]), 0) for r in rows if r["vat_source"] == "estimated"),
    }


def vat_shares(expense_ids):
    """Each branch's part of an invoice's VAT, split like the amount (whole fils, stable order),
    so the VAT of a shared invoice also adds up exactly: {(expense_id, branch_id): fils}."""
    out = {}
    for eid in set(expense_ids):
        e = db.conn().execute("SELECT amount_fils, vat_fils FROM expenses WHERE id=?", (eid,)).fetchone()
        al = allocations(eid)
        if not e or not e["vat_fils"] or not al:
            continue
        shares = [e["vat_fils"] * a["amount_fils"] // e["amount_fils"] for a in al]
        for i in range(e["vat_fils"] - sum(shares)):
            shares[i % len(al)] += 1
        for a, v in zip(al, shares):
            out[(eid, a["branch_id"])] = v
    return out
