"""Expense pages. Every page checks the person's role and branches on the server (app/expenses.py),
including direct links, receipt files and Excel exports. Switched off unless EXPENSES_ENABLED=1."""
import io
from datetime import date, timedelta
from functools import wraps

from flask import Blueprint, abort, flash, g, redirect, render_template, request, send_file, url_for

from . import alerts, auth, config, db, expenses as ex, finance, mailer, receipts
from .web import audit_event, client_ip, login_required, today_local

bp = Blueprint("expenses", __name__, url_prefix="/expenses")


def deny(message, what=None):
    """Refuses, keeps a record (history + activity log) and counts it for the owner alert."""
    u = g.user
    try:
        with ex.tx():
            ex.event(ex.ws_of(u), u, "access_denied", outcome="denied", reason=message,
                     detail={"path": request.path, "method": request.method})
    except Exception:
        pass
    alerts.access_denied(u, what or request.path)
    return render_template("message.html", title="Not available for your login", text=message), 403


def expense_access(view):
    @wraps(view)
    def wrapped(*a, **kw):
        if not config.EXPENSES_ENABLED:
            abort(404)
        if not ex.has_expense_access(g.user):
            return deny("You don't have access to expenses. Ask the owner if you need it.")
        try:
            return view(*a, **kw)
        except ex.Denied as e:
            return deny(str(e))
    return login_required(wrapped)


def owner_only(view):
    @wraps(view)
    def wrapped(*a, **kw):
        if ex.role_of(g.user) != "owner":
            return deny("Only the owner can open this page.")
        return view(*a, **kw)
    return expense_access(wrapped)


def ctx():
    u = g.user
    ws = ex.ws_of(u)
    ex.ensure_defaults(ws)
    allowed = ex.my_branch_ids(u)
    return {"u": u, "ws": ws, "role": ex.role_of(u), "ROLE_NAMES": ex.ROLE_NAMES, "ROLE_HELP": ex.ROLE_HELP, "EXTRA_HELP": ex.EXTRA_HELP, "STATUSES": ex.STATUSES,
            "PAYMENT_METHODS": ex.PAYMENT_METHODS, "FUNDED_BY": ex.FUNDED_BY, "SPLITS": ex.SPLITS,
            "fmt": ex.fmt, "cur": config.EXPENSE_CURRENCY,
            "branches": [b for b in ex.branches(ws) if b["id"] in allowed],
            "all_branches": {b["id"]: b for b in ex.branches(ws, active_only=False)},
            "companies": ex.companies(ws), "categories": ex.categories(ws, u),
            "all_categories": {c["id"]: c for c in ex.categories(ws, active_only=False)},
            "open_advances": finance.advances(u, open_only=True) if ex.role_of(u) else [],
            "FREQ": finance.FREQ, "vat_rate": ex.vat_rate_bp(ws) / 100, "VAT_TREATMENTS": ex.VAT_TREATMENTS,
            "today": today_local().isoformat()}


@bp.app_template_global()
def post_token():
    """One per payment form: sending the same form twice records the payment once."""
    return ex.new_submit_token()


@bp.app_template_global()
def expense_role():
    return ex.role_of(g.user) if g.get("user") and config.EXPENSES_ENABLED else None


# ---- home: what needs my attention --------------------------------------------------------
@bp.route("/")
@expense_access
def home():
    finance.run_recurring(ex.ws_of(g.user), today=today_local())        # rent, salaries... due today become drafts
    c = ctx()
    lists = ex.action_lists(g.user, today=today_local())
    lists["recurring_issues"] = finance.recurring_issues(g.user)
    if c["role"] in ("owner", "accountant"):
        lists["advances"] = c["open_advances"]
        lists["reimburse"] = finance.reimbursements_due(g.user)
    recent = ex.visible(g.user, mine_only=c["role"] in ("manager", "staff"), limit=30)
    return render_template("expenses/home.html", lists=lists, recent=recent, **c)


PAGE_SIZE = 100


def _page():
    p = request.args.get("page", "1")
    return max(1, int(p)) if p.isdigit() else 1


@bp.route("/all")
@expense_access
def all_expenses():
    """Every expense this person may see. Permission and status filters are applied in the
    database before paging, so an old pending or returned expense is never cut off."""
    c = ctx()
    status = request.args.get("status", "")
    branch = request.args.get("branch", "")
    kw = {"status": status if status in ex.STATUSES else None, "branch_id": int(branch) if branch.isdigit() else None}
    page = _page()
    n = ex.count_visible(g.user, **kw)
    rows = ex.visible(g.user, limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE, **kw)
    return render_template("expenses/list.html", rows=rows, status=status, branch=branch, page=page,
                           pages=max(1, -(-n // PAGE_SIZE)), total_rows=n, **c)


# ---- enter / correct an expense -----------------------------------------------------------
def _upload():
    f = request.files.get("receipt")
    if not f or not f.filename:
        return None
    return f.filename, f.read(config.RECEIPT_MAX_BYTES + 1)


def _form_values(e=None):
    if request.method == "POST":
        v = request.form.to_dict()
        v["branch"] = [int(x) for x in request.form.getlist("branch") if x.isdigit()]
        return v
    if e is None:
        return {"expense_date": today_local().isoformat(), "submit_token": ex.new_submit_token(),
                "payment_method": "cash", "funded_by": "company", "split_method": "equal", "branch": []}
    v = {k: e[k] for k in ex.FIELDS}
    v["amount"] = ex.fmt(e["amount_fils"]).replace(",", "")
    v["vat"] = ex.fmt(e["vat_fils"]).replace(",", "") if e["vat_fils"] and e["vat_source"] != "estimated" else ""
    v["vat_treatment"] = e["vat_treatment"]
    v["no_receipt"] = "1" if e["exception_reason"] else ""
    al = ex.allocations(e["id"])
    v["branch"] = [a["branch_id"] for a in al]
    for a in al:
        v[f"share_{a['branch_id']}"] = (f"{a['share_bp'] / 100:g}" if e["split_method"] == "percent" and a["share_bp"]
                                        else ex.fmt(a["amount_fils"]).replace(",", "") if e["split_method"] == "fixed" else "")
    return v


@bp.route("/new", methods=["GET", "POST"])
@expense_access
def new():
    c = ctx()
    if not c["branches"]:
        flash("No branches are set up for you yet. Ask the owner to give you a branch.", "error")
        return redirect(url_for("expenses.home"))
    if request.method == "POST":
        dups = None
        try:
            e, created = ex.create(g.user, request.form, _upload(), submit=request.form.get("action") == "submit")
        except ex.PossibleDuplicate as err:
            flash(str(err), "error")
            dups = ex.duplicate_view(g.user, err.matches)
        except receipts.ReceiptError as err:
            flash(str(err), "error")
        except ex.Denied:
            raise
        except ex.ExpenseError as err:
            flash(str(err), "error")
        else:
            if not created:
                flash(f"This expense was already saved as {e['ref']}. Nothing was added twice.", "info")
            elif e["status"] == "pending":
                flash(f"{e['ref']} was sent for review.", "success")
            else:
                flash(f"{e['ref']} was saved as a draft.", "success")
            return redirect(url_for("expenses.detail", expense_id=e["id"]))
        return render_template("expenses/form.html", v=_form_values(), e=None, dups=dups, **c), 400
    return render_template("expenses/form.html", v=_form_values(), e=None, dups=None, **c)


@bp.route("/<int:expense_id>/edit", methods=["GET", "POST"])
@expense_access
def edit(expense_id):
    c = ctx()
    e = ex.get(c["ws"], expense_id)
    if not e or not ex.can_view(g.user, e):
        raise ex.Denied("That expense isn't available for your login.")
    if not ex.can_view_full(g.user, e):
        raise ex.Denied("This expense includes a branch you no longer have, so you can't change it. Ask the owner.")
    if e["submitted_by"] != g.user["id"] or e["status"] not in ex.EDITABLE:
        flash("This expense can't be changed now.", "error")
        return redirect(url_for("expenses.detail", expense_id=e["id"]))
    dups = None
    if request.method == "POST":
        try:
            e = ex.update(g.user, e["id"], request.form, _upload())
            if request.form.get("action") == "submit":
                e = ex.submit(g.user, e["id"])
        except ex.PossibleDuplicate as err:
            flash(str(err), "error")
            dups = ex.duplicate_view(g.user, err.matches)
        except receipts.ReceiptError as err:
            flash(str(err), "error")
        except ex.Denied:
            raise
        except ex.ExpenseError as err:
            flash(str(err), "error")
        else:
            flash(f"{e['ref']} was sent for review again." if e["status"] == "pending" else f"{e['ref']} was saved.",
                  "success")
            return redirect(url_for("expenses.detail", expense_id=e["id"]))
        return render_template("expenses/form.html", v=_form_values(e), e=e, dups=dups, **c), 400
    return render_template("expenses/form.html", v=_form_values(e), e=e, dups=None, **c)


# ---- one expense ----------------------------------------------------------------------------
@bp.route("/<int:expense_id>")
@expense_access
def detail(expense_id):
    c = ctx()
    e = ex.get(c["ws"], expense_id)
    level = ex.access_level(g.user, e)
    if not level:
        raise ex.Denied("That expense isn't available for your login.")
    full = level == "full"
    reviewer = auth.get_user(e["reviewer_id"]) if e["reviewer_id"] else None
    alloc = ex.visible_shares(g.user, e)
    vat = ex.vat_shares([e["id"]])
    return render_template("expenses/detail.html", e=ex.shown(g.user, e, level), full=full, alloc=alloc,
                           vat_share=sum(vat.get((e["id"], a["branch_id"]), 0) for a in alloc),
                           files=ex.receipts_of(e["id"]) if full else [],
                           events=ex.history(e["id"]), review_problem=ex.review_problem(g.user, e),
                           reviewer=reviewer, category=c["all_categories"].get(e["category_id"]),
                           owed=finance.owed(e) if full else 0, paid=finance.settlements_for_expense(e["id"]) if full else [],
                           settle_token=ex.new_submit_token(),
                           advance=finance.get_advance(c["ws"], e["advance_id"]) if e["advance_id"] and full else None,
                           closed=finance.is_closed(c["ws"], finance.month_of(e["expense_date"])),
                           company=next((x for x in ex.companies(c["ws"], False) if x["id"] == e["company_id"]), None),
                           **c)


@bp.route("/<int:expense_id>/submit", methods=["POST"])
@expense_access
def submit(expense_id):
    try:
        e = ex.submit(g.user, expense_id)
        flash(f"{e['ref']} was sent for review.", "success")
    except ex.Denied:
        raise
    except ex.ExpenseError as err:
        flash(str(err), "error")
    return redirect(url_for("expenses.detail", expense_id=expense_id))


@bp.route("/<int:expense_id>/decide", methods=["POST"])
@expense_access
def decide(expense_id):
    decision = request.form.get("decision", "")
    try:
        e = ex.decide(g.user, expense_id, decision, request.form.get("reason", ""))
        flash({"approved": f"{e['ref']} was approved.", "rejected": f"{e['ref']} was rejected.",
               "needs_correction": f"{e['ref']} was returned for correction."}[e["status"]], "success")
    except ex.Denied:
        raise
    except ex.ExpenseError as err:
        flash(str(err), "error")
    return redirect(url_for("expenses.detail", expense_id=expense_id))


@bp.route("/<int:expense_id>/vat", methods=["POST"])
@expense_access
def record_vat(expense_id):
    try:
        ex.record_vat(g.user, expense_id, request.form.get("vat", ""), request.form.get("vat_treatment", "standard"))
        flash("VAT from the invoice recorded.", "success")
    except ex.Denied:
        raise
    except ex.ExpenseError as err:
        flash(str(err), "error")
    return redirect(url_for("expenses.detail", expense_id=expense_id))


@bp.route("/<int:expense_id>/discard", methods=["POST"])
@expense_access
def discard(expense_id):
    try:
        ex.discard(g.user, expense_id)
        flash("The draft was discarded. It stays in the history.", "success")
    except ex.Denied:
        raise
    except ex.ExpenseError as err:
        flash(str(err), "error")
        return redirect(url_for("expenses.detail", expense_id=expense_id))
    return redirect(url_for("expenses.home"))


@bp.route("/<int:expense_id>/comment", methods=["POST"])
@expense_access
def comment(expense_id):
    try:
        ex.comment(g.user, expense_id, request.form.get("text", ""))
    except ex.Denied:
        raise
    except ex.ExpenseError as err:
        flash(str(err), "error")
    return redirect(url_for("expenses.detail", expense_id=expense_id) + "#history")


@bp.route("/<int:expense_id>/receipt/<int:receipt_id>")
@expense_access
def receipt(expense_id, receipt_id):
    e, r = ex.receipt_row(g.user, expense_id, receipt_id)          # role, branch and payroll checks first
    st = receipts.store(r["store_name"])
    with ex.tx():
        ex.event(ex.ws_of(g.user), g.user, "receipt_opened", e, detail={"receipt_id": r["id"], "version": r["version"]})
    if st.links:                     # private bucket: a link that works for about a minute, for this file version only
        url = st.link(r["store_key"], r["store_version"], f"{e['ref']}-v{r['version']}-{r['filename']}", r["mime"])
        resp = redirect(url, code=303)
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp
    try:
        r, data = ex.receipt_for(g.user, expense_id, receipt_id)
    except ex.Denied:
        raise
    except ex.ExpenseError as err:
        return render_template("message.html", title="Receipt not available", text=str(err)), 404
    inline = r["mime"] in ("application/pdf", "image/jpeg", "image/png", "image/webp")
    resp = send_file(io.BytesIO(data), mimetype=r["mime"], as_attachment=not inline,
                     download_name=f"{ex.get(ex.ws_of(g.user), expense_id)['ref']}-v{r['version']}-{r['filename']}")
    resp.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; object-src 'self'; sandbox"
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---- approved totals -------------------------------------------------------------------------
def _range():
    today = today_local()
    quick = request.args.get("q", "")
    if quick == "today":
        return today.isoformat(), today.isoformat()
    if quick == "week":
        start = today - timedelta(days=today.weekday())
        return start.isoformat(), (start + timedelta(days=6)).isoformat()
    if quick == "year":
        return f"{today.year}-01-01", f"{today.year}-12-31"
    try:
        a = date.fromisoformat(request.args.get("from", "")).isoformat()
        b = date.fromisoformat(request.args.get("to", "")).isoformat()
        if a <= b:
            return a, b
    except ValueError:
        pass
    start = today.replace(day=1)
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return start.isoformat(), end.isoformat()


def _report():
    dfrom, dto = _range()
    group = request.args.get("group", "month")
    if group not in ("day", "week", "month", "year"):
        group = "month"
    return ex.report(g.user, dfrom, dto, request.args.getlist("branch"), request.args.getlist("company"), group)


@bp.route("/reports")
@expense_access
def reports():
    c = ctx()
    if not ex.can_see_reports(g.user):
        raise ex.Denied("Only the owner and accountants can see expense reports.")
    rep = _report()
    return render_template("expenses/reports.html", rep=rep, sel_branches=set(map(int, filter(str.isdigit, request.args.getlist("branch")))),
                           sel_companies=set(map(int, filter(str.isdigit, request.args.getlist("company")))),
                           report_branches=[b for b in ex.branches(c["ws"], False) if b["id"] in ex.report_scope(g.user)],
                           **c)


@bp.route("/reports.pdf")
@expense_access
def reports_pdf():
    from .pdf import expense_report
    if not ex.can_see_reports(g.user):
        raise ex.Denied("Only the owner and accountants can export expense reports.")
    rep = _report()
    with ex.tx():
        ex.event(ex.ws_of(g.user), g.user, "exported", detail={"format": "pdf", "from": rep["from"], "to": rep["to"],
                                                                "branches": rep["branch_ids"], "total_fils": rep["total"]})
    audit_event("expense_pdf_export", f"{rep['from']} to {rep['to']}, {len(rep['branch_ids'])} branch(es)")
    return send_file(io.BytesIO(expense_report(rep, ex.fmt)), as_attachment=True, mimetype="application/pdf",
                     download_name=f"Expenses {rep['from']} to {rep['to']}.pdf")


@bp.route("/reports.xlsx")
@expense_access
def reports_excel():
    from .expense_excel import build
    if not ex.can_see_reports(g.user):
        raise ex.Denied("Only the owner and accountants can export expense reports.")
    rep = _report()
    with ex.tx():
        ex.event(ex.ws_of(g.user), g.user, "exported", detail={"format": "xlsx", "from": rep["from"], "to": rep["to"],
                                                                "branches": rep["branch_ids"], "total_fils": rep["total"]})
    audit_event("expense_excel_export", f"{rep['from']} to {rep['to']}, {len(rep['branch_ids'])} branch(es)")
    return send_file(io.BytesIO(build(rep)), as_attachment=True, download_name=f"Expenses {rep['from']} to {rep['to']}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ---- owner: companies, branches, categories, people, history ----------------------------------
@bp.route("/setup", methods=["GET", "POST"])
@owner_only
def setup():
    ws = g.user["id"]
    if request.method == "POST":
        what = request.form.get("what")
        try:
            with ex.tx():
                if what == "import":
                    mapping = {sid: request.form.get(f"company_{sid}", "")
                               for sid in request.form.getlist("shop") if sid.isdigit()}
                    if any(not v.isdigit() for v in mapping.values()):
                        raise ex.ExpenseError("Choose the company for each shop you tick.")
                    n = ex.import_shops(ws, {int(k): int(v) for k, v in mapping.items()})
                    flash(f"Added {n} branch(es) from your Square shops." if n else "Tick at least one shop.", "success")
                elif what == "vat":
                    ex.set_vat_rate(g.user, request.form.get("rate"))
                    flash("Default VAT rate saved. It is used only when the VAT isn't typed in.", "success")
                elif what == "company":
                    ex.add_company(ws, request.form.get("name"))
                    flash("Company added.", "success")
                elif what == "branch":
                    cid = request.form.get("company_id", "")
                    ex.add_branch(ws, int(cid) if cid.isdigit() else 0, request.form.get("name"))
                    flash("Branch added.", "success")
                elif what == "category":
                    ex.add_category(ws, request.form.get("name"), bool(request.form.get("restricted")))
                    flash("Category added.", "success")
                ex.event(ws, g.user, "setup_changed", detail={"what": what, "name": request.form.get("name", "")})
        except ex.ExpenseError as err:
            flash(str(err), "error")
        return redirect(url_for("expenses.setup"))
    c = ctx()
    return render_template("expenses/setup.html", to_place=ex.square_shops_to_place(ws), vat_bp=ex.vat_rate_bp(ws),
                           checks=launch_checks(), **c)


def launch_checks():
    """What must be true before real expenses go live (shown to the owner)."""
    from . import backup
    out = []
    store_ok = config.RECEIPT_STORE == "s3"
    out.append(("Receipts are kept in the private bucket (Backblaze B2)", store_ok,
                "" if store_ok else "RECEIPT_STORE is not s3"))
    if store_ok:
        try:
            probs = receipts.store().problems()
        except Exception as e:
            probs = [str(e)]
        out.append(("The bucket is private, encrypted and keeps every version", not probs, "; ".join(probs)))
    persistent = config.DATA_DIR_PERSISTENT
    out.append(("The database is on a persistent disk", persistent, "" if persistent else "DATA_DIR_PERSISTENT is not set"))
    b_ok = backup.state.get("status") == "ok" and "FAILED" not in (backup.state.get("message") or "")
    out.append(("The encrypted GitHub backup is working", b_ok, backup.state.get("message") or backup.state.get("status", "")))
    return out


@bp.route("/people", methods=["GET", "POST"])
@owner_only
def people():
    c = ctx()
    if request.method == "POST":
        f = request.form
        try:
            if f.get("what") == "invite":
                email = auth.normalize_email(f.get("email", ""))
                with ex.tx():
                    uid = auth.invite_member(g.user, email, [], config.PUBLIC_BASE_URL, ip=client_ip(), sales_access=False,
                                           role_note=ex.role_note(f.get("role")))
                    gained = ex.set_access(g.user, uid, f.get("role"), f.getlist("branch"), sales_access=False,
                                           payroll=bool(f.get("payroll")), partner=bool(f.get("partner")))
                audit_event("member_invited", f"{email} (expenses only)")
                flash(f"Invitation sent to {email}.", "success")
            else:
                mid = int(f.get("member_id", "0") or 0)
                m = auth.get_member(g.user["id"], mid)
                gained = ex.set_access(g.user, mid, f.get("role"), f.getlist("branch"),
                                       sales_access=bool(f.get("sales")) and bool(auth.member_shop_ids(mid)),
                                       payroll=bool(f.get("payroll")), partner=bool(f.get("partner")))
                email = m["email"] if m else ""
                audit_event("member_expense_access_changed", email)
                flash(f"Saved. {email}: {ex.describe_access(auth.get_member(g.user['id'], mid))}.", "success")
                n = len(ex.movable_to(g.user, mid))
                if n:
                    flash(f"{n} pending expense(s) waiting with you could go to {email}: "
                          f"Team → Edit role and branches.", "info")
            if gained:
                alerts.notify_owner(g.user["id"], "privilege", "New privileges given",
                                    f"{email} was given: {', '.join(gained)}.")
        except (auth.AuthError, ex.ExpenseError) as err:
            flash(str(err), "error")
        except mailer.MailError as err:
            flash(str(err), "error")
        return redirect(url_for("expenses.people"))
    ppl = [{"u": m, "branches": ex.my_branch_ids(m) if m["expense_role"] else set(),
            "has_shops": bool(auth.member_shop_ids(m["id"]))} for m in auth.members_of(g.user["id"])]
    return render_template("expenses/people.html", people=ppl, **c)


@bp.route("/history")
@owner_only
def history_page():
    ws = g.user["id"]
    ok, bad = ex.verify_history(ws)
    text, action, page = request.args.get("text", "")[:200], request.args.get("action", "")[:60], _page()
    n = ex.count_history(ws, text, action)
    rows = ex.search_history(ws, text, action, limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE)
    return render_template("expenses/history.html", rows=rows, chain_ok=ok, chain_bad=bad, text=text, action=action,
                           actions=ex.history_actions(ws), page=page, pages=max(1, -(-n // PAGE_SIZE)), total_rows=n,
                           **ctx())


@bp.app_template_filter("exp_status")
def _status(s):
    return ex.STATUSES.get(s, s)


# ---- phase 2: advances, reimbursements, month-end, partners, recurring, sales vs expenses ------
def _post(action, ok, back):
    """Runs one form action: flashes the result and goes back to the page."""
    try:
        action()
        flash(ok, "success")
    except ex.Denied:
        raise
    except ex.ExpenseError as err:
        flash(str(err), "error")
    return redirect(back)


@bp.route("/advances", methods=["GET", "POST"])
@expense_access
def advances_page():
    if ex.role_of(g.user) not in ("owner", "accountant"):
        raise ex.Denied("Only an accountant or the owner can manage advances.")
    if request.method == "POST":
        f = request.form
        if f.get("what") == "return":
            aid = int(f.get("advance_id", "0") or 0)
            return _post(lambda: finance.return_advance(g.user, aid, f), "Returned cash recorded.", url_for("expenses.advances_page"))
        return _post(lambda: finance.give_advance(g.user, f), "Advance recorded. It is not an expense: expenses "
                     "are counted when their invoices are approved.", url_for("expenses.advances_page"))
    c = ctx()
    return render_template("expenses/advances.html", items=finance.advances(g.user), due=finance.reimbursements_due(g.user), **c)


@bp.route("/<int:expense_id>/reimburse", methods=["POST"])
@expense_access
def reimburse(expense_id):
    return _post(lambda: finance.reimburse(g.user, expense_id, request.form),
                 "Reimbursement recorded. The expense total is unchanged.", url_for("expenses.detail", expense_id=expense_id))


@bp.route("/periods", methods=["GET", "POST"])
@expense_access
def periods():
    if ex.role_of(g.user) not in ("owner", "accountant"):
        raise ex.Denied("Only an accountant or the owner can close months.")
    if request.method == "POST":
        f = request.form
        what = f.get("what")
        back = url_for("expenses.periods")
        if what == "close":
            return _post(lambda: finance.close_month(g.user, f.get("month", ""), f.get("reason", "")), f"{f.get('month')} closed.", back)
        if what == "reopen":
            return _post(lambda: finance.reopen_month(g.user, f.get("month", ""), f.get("reason", "")), f"{f.get('month')} reopened.", back)
        if what == "adjust":
            return _post(lambda: finance.add_adjustment(g.user, f), "Adjustment recorded.", back)
        abort(400)
    c = ctx()
    state, log = finance.periods(c["ws"])
    return render_template("expenses/periods.html", state=state, log=log, adjustments=finance.visible_adjustments(g.user),
                           this_month=today_local().strftime("%Y-%m"), **c)


@bp.route("/partners", methods=["GET", "POST"])
@expense_access
def partners():
    if not ex.can_partner(g.user):
        raise ex.Denied("Partner accounts are only for people the owner has given access.")
    if request.method == "POST":
        f = request.form
        what = f.get("what")
        back = url_for("expenses.partners", company=f.get("company_id", ""))
        if what == "partner":
            return _post(lambda: finance.add_partner(g.user, f), "Partner added.", back)
        if what == "move":
            return _post(lambda: finance.record_partner_move(g.user, f), "Recorded.", back)
        if what == "reconcile":
            return _post(lambda: finance.reconcile(g.user, f), "Agreed figures recorded.", back)
        if what == "ownership":
            cid = f.get("company_id", "")
            return _post(lambda: finance.set_joint_ownership(g.user, int(cid) if cid.isdigit() else 0, bool(f.get("joint"))),
                         "Ownership saved.", back)
        abort(400)
    c = ctx()
    comps = c["companies"]
    cid = request.args.get("company", "")
    company = next((x for x in comps if str(x["id"]) == cid), comps[0] if comps else None)
    summary = finance.partner_summary(g.user, company["id"]) if company else None
    return render_template("expenses/partners.html", company=company, summary=summary, **c)


@bp.route("/partners/manage", methods=["GET", "POST"])
@owner_only
def partners_manage():
    """Owner only: correct names, change the split (with preview), archive, delete a mistaken entry."""
    c = ctx()
    comps = c["companies"]
    cid = request.values.get("company", "") or request.form.get("company_id", "")
    company = next((x for x in comps if str(x["id"]) == cid), comps[0] if comps else None)
    if not company:
        return redirect(url_for("expenses.partners"))
    back = url_for("expenses.partners_manage", company=company["id"])
    proposal = None
    if request.method == "POST":
        f = request.form
        what = f.get("what")
        pid = int(f.get("partner_id", "0") or 0) if str(f.get("partner_id", "0")).isdigit() else 0
        if what == "rename":
            return _post(lambda: finance.rename_partner(g.user, pid, f.get("name"), f.get("reason", "")), "Name corrected.", back)
        if what == "delete":
            return _post(lambda: finance.delete_partner(g.user, pid, f.get("reason", "")), "Entry deleted.", back)
        if what == "shares":
            try:
                proposal = finance.ownership_change(g.user, company["id"], f, confirm=bool(f.get("confirm")))
            except ex.Denied:
                raise
            except ex.ExpenseError as err:
                flash(str(err), "error")
                return redirect(back)
            if proposal["saved"]:
                flash("New split saved. Balances show “Awaiting reconciliation” until you record the agreed figures.", "success")
                return redirect(back)
        else:
            abort(400)
    ws = c["ws"]
    rows = [{"p": p, "use": finance.partner_usage(p)} for p in finance.partners(ws, company["id"])]
    return render_template("expenses/partners_manage.html", company=company, rows=rows, proposal=proposal,
                           review=finance.ownership_problems(ws, company["id"]),
                           changed=finance.setup_changed_since_agreed(ws, company["id"]),
                           log=finance.setup_log(ws, company["id"]), **c)


@bp.route("/recurring", methods=["GET", "POST"])
@expense_access
def recurring_page():
    if request.method == "POST":
        f = request.form
        if f.get("what") == "stop":
            return _post(lambda: finance.stop_recurring(g.user, int(f.get("id", "0") or 0)), "Stopped.",
                         url_for("expenses.recurring_page"))
        if f.get("what") == "retry":
            return _post(lambda: finance.retry_recurring_issue(g.user, int(f.get("id", "0") or 0)),
                         "The draft was made.", url_for("expenses.recurring_page"))
        try:
            finance.add_recurring(g.user, f)
            flash("Saved. On each due date it becomes a draft for you to attach the invoice and submit.", "success")
            return redirect(url_for("expenses.recurring_page"))
        except ex.Denied:
            raise
        except ex.ExpenseError as err:
            flash(str(err), "error")
    c = ctx()
    items = [r for r in finance.recurring(c["ws"]) if r["owner_user_id"] == g.user["id"] or c["role"] == "owner"]
    v = request.form.to_dict() if request.method == "POST" else {"expense_date": c["today"], "payment_method": "bank",
                                                                  "funded_by": "company", "split_method": "equal"}
    v["branch"] = [int(x) for x in request.form.getlist("branch") if x.isdigit()]
    return render_template("expenses/recurring.html", items=items, v=v, issues=finance.recurring_issues(g.user), **c), \
        (400 if request.method == "POST" else 200)


def _ids(name):
    return [x for x in request.args.getlist(name) if x.isdigit()]


def _overview():
    if ex.role_of(g.user) != "owner":
        raise ex.Denied("Only the owner can see sales and expenses together.")
    dfrom, dto = _range()
    return finance.sales_vs_expenses(g.user, dfrom, dto, _ids("branch"), _ids("company"))


def _export(kind, title, sections, fmt_name, detail):
    """Sends a statement as Excel or PDF and records the export in the history and activity log."""
    from . import statements
    with ex.tx():
        ex.event(ex.ws_of(g.user), g.user, "exported", detail=dict(detail, format=fmt_name, report=kind))
    audit_event(f"expense_{kind}_{fmt_name}_export", title)
    if fmt_name == "pdf":
        return send_file(io.BytesIO(statements.pdf(title, sections, ex.fmt)), as_attachment=True, mimetype="application/pdf",
                         download_name=f"{title}.pdf")
    return send_file(io.BytesIO(statements.xlsx(title, sections)), as_attachment=True, download_name=f"{title}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@bp.route("/overview")
@expense_access
def overview():
    """Sales and approved expenses side by side (owner only: needs both)."""
    ov = _overview()
    c = ctx()
    return render_template("expenses/overview.html", ov=ov, sel_branches={int(x) for x in _ids("branch")},
                           sel_companies={int(x) for x in _ids("company")},
                           report_branches=[b for b in ex.branches(c["ws"], False) if b["id"] in ex.report_scope(g.user)],
                           qs=request.query_string.decode(), BUCKETS=finance.SALE_BUCKETS, COUNTED=finance.COUNTED,
                           BUCKET_NAMES=finance.BUCKET_NAMES, **c)


@bp.route("/overview.<any(xlsx, pdf):fmt_name>")
@expense_access
def overview_export(fmt_name):
    ov = _overview()
    return _export("overview", f"Sales vs expenses {ov['from']} to {ov['to']}", finance.overview_sections(ov), fmt_name,
                   {"from": ov["from"], "to": ov["to"], "branches": ov["branch_ids"], "sales_fils": ov["sales"],
                    "expenses_fils": ov["expenses"], "result_fils": ov["result"]})


@bp.route("/sales/classify", methods=["GET", "POST"])
@owner_only
def classify():
    """Owner: say what a payment was (a sale, a gift card load, a transfer between own accounts)."""
    if request.method == "POST":
        f = request.form
        return _post(lambda: finance.classify_payment(g.user, f.get("payment_id", ""), f.get("kind", ""), f.get("reason", "")),
                     "Saved. The overview and its files use it straight away.",
                     url_for("expenses.classify", **{k: v for k, v in request.args.items()}))
    c = ctx()
    dfrom, dto = _range()
    show = request.args.get("show", "review")
    page = _page()
    shop_ids = {b["shop_id"] for b in ex.branches(c["ws"], False) if str(b["id"]) in _ids("branch") and b["shop_id"]}
    rows, n = finance.classify_list(g.user, dfrom, dto, show, shop_ids or None, PAGE_SIZE, (page - 1) * PAGE_SIZE)
    return render_template("expenses/classify.html", rows=rows, show=show, dfrom=dfrom, dto=dto, page=page,
                           pages=max(1, -(-n // PAGE_SIZE)), total_rows=n, SALE_CLASSES=finance.SALE_CLASSES,
                           BUCKET_NAMES=finance.BUCKET_NAMES, **c)


@bp.route("/advances.<any(xlsx, pdf):fmt_name>")
@expense_access
def advances_export(fmt_name):
    if ex.role_of(g.user) not in ("owner", "accountant"):
        raise ex.Denied("Only an accountant or the owner can export advances.")
    return _export("advances", f"Advances and reimbursements {today_local().isoformat()}", finance.advances_sections(g.user),
                   fmt_name, {})


@bp.route("/periods.<any(xlsx, pdf):fmt_name>")
@expense_access
def periods_export(fmt_name):
    if ex.role_of(g.user) not in ("owner", "accountant"):
        raise ex.Denied("Only an accountant or the owner can export the month-end record.")
    return _export("periods", f"Month-end and adjustments {today_local().isoformat()}", finance.periods_sections(g.user),
                   fmt_name, {})


@bp.route("/partners.<any(xlsx, pdf):fmt_name>")
@expense_access
def partners_export(fmt_name):
    if not ex.can_partner(g.user):
        raise ex.Denied("Partner accounts are only for people the owner has given access.")
    cid = request.args.get("company", "")
    comp = next((x for x in ex.companies(ex.ws_of(g.user)) if str(x["id"]) == cid), None)
    if not comp:
        abort(404)
    return _export("partners", f"Partner accounts {comp['name']} {today_local().isoformat()}",
                   finance.partners_sections(g.user, comp["id"]), fmt_name, {"company_id": comp["id"]})
