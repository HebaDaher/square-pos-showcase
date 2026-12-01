"""Launch check for the receipt bucket, with fake data only.

    python -m app.receipt_selftest          (uses the RECEIPT_* settings; refuses a bucket
                                             whose name doesn't contain "test")
    python -m app.receipt_selftest --serve  (then keeps a tiny web page up with the result,
                                             for a throw-away test web service)

In a throw-away database of its own (never the real one), it:
1. checks the bucket is private, encrypted and keeps old versions;
2. enters a fake expense with a fake receipt, and has a second person approve it;
3. opens the receipt through its short-lived link and compares it byte for byte;
4. makes an encrypted backup copy, wipes the database, restores it, and checks that the
   expense, its receipt and the totals all come back (python -m app.restore_check logic).
It prints one line per step and exits 1 if anything failed. It never deletes anything."""
import os
from werkzeug.datastructures import MultiDict
import sys
import tempfile


def _prepare_env():
    tmp = tempfile.mkdtemp(prefix="receipt-selftest-")
    os.environ["DATA_DIR"] = tmp                       # a database of its own, never the real one
    for k in ("BACKUP_GITHUB_REPO", "BACKUP_GITHUB_TOKEN"):
        os.environ.pop(k, None)                        # never touches the real backup
    os.environ.setdefault("TOKEN_ENCRYPTION_KEY", "selftest-" + os.urandom(16).hex())
    os.environ["EXPENSES_ENABLED"] = "1"
    os.environ["MAIL_DEV"] = "1"                       # alerts stay in memory, nobody is emailed
    os.environ["RECEIPT_ALLOW_LOCAL"] = "0"


def run(store=None, out=print):
    """Returns True if every step passed. `store`: a receipts store to use (tests)."""
    import gzip
    from datetime import date

    import requests

    from . import backup, config, db, receipts, restore_check
    from . import expenses as ex

    ok = True

    def step(name, passed, detail=""):
        nonlocal ok
        ok = ok and bool(passed)
        out(f"{'PASS' if passed else 'FAIL'}  {name}{(': ' + detail) if detail else ''}")
        return passed

    if store is not None:
        receipts.use_store(store)
    st = receipts.store("s3")
    probs = st.problems()
    if not step("bucket is private, encrypted and keeps versions", not probs, "; ".join(probs)):
        return False

    db.init()
    c = db.conn()
    now = db.now_iso()
    stamp = os.urandom(4).hex()

    def user(email, role="owner", ws=None, exp_role=None):
        c.execute("INSERT INTO users(email, password_hash, verified_at, created_at, role, workspace_id, expense_role, "
                  "sales_access) VALUES (?,?,?,?,?,?,?,0)", (email, "!", now, now, role, ws, exp_role))
        return c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()

    owner = user(f"selftest-owner-{stamp}@example.invalid")
    ws = owner["id"]
    ex.ensure_defaults(ws)
    company = ex.add_company(ws, "Self-test Company")
    branch = ex.add_branch(ws, company, "Self-test Branch")
    acc = user(f"selftest-accountant-{stamp}@example.invalid", "member", ws)
    ex.set_access(owner, acc["id"], "accountant", [branch])
    acc = c.execute("SELECT * FROM users WHERE id=?", (acc["id"],)).fetchone()
    cat = next(x["id"] for x in ex.categories(ws) if not x["restricted"])
    data = b"%PDF-1.4\n% receipt self-test " + stamp.encode() + b"\n%%EOF\n"
    form = MultiDict({"submit_token": ex.new_submit_token(), "expense_date": ex.business_today().isoformat(),
            "company_id": str(company), "category_id": str(cat), "amount": "123.45",
            "supplier": f"Self-test supplier {stamp}", "payment_method": "cash", "funded_by": "company",
            "description": "Receipt storage self-test (fake data)"})
    form.setlist("branch", [str(branch)])
    e, _ = ex.create(owner, form, ("selftest.pdf", data), submit=True)
    ex.decide(acc, e["id"], "approve")
    e = ex.get(ws, e["id"])
    step("fake expense entered and approved by a second person", e["status"] == "approved", e["ref"])

    r = ex.receipts_of(e["id"])[0]
    step("receipt stored in the bucket with its version", r["store_name"] == "s3" and bool(r["store_version"]),
         f"{r['store_key']} version {r['store_version']}")
    link = st.link(r["store_key"], r["store_version"], "selftest.pdf", "application/pdf")
    got = requests.get(link, timeout=30)
    step("short-lived link opens the exact file", got.status_code == 200 and got.content == data,
         f"HTTP {got.status_code}, {len(got.content)} bytes")
    step("fingerprint check spots a changed file",
         st.verify(r["store_key"], r["store_version"], r["sha256"])
         and not st.verify(r["store_key"], r["store_version"], receipts.fingerprint(b"something else")))

    year = (str(date.today().year - 1) + "-01-01", str(date.today().year + 1) + "-12-31")
    before = ex.report(owner, *year)["total"]
    sealed = backup.seal(gzip.compress(backup._snapshot()))
    c.close()
    db._local.conn = None
    for suffix in ("", "-wal", "-shm"):
        p = str(config.DB_PATH) + suffix
        if os.path.exists(p):
            os.remove(p)
    step("database wiped", not config.DB_PATH.exists())
    config.DB_PATH.write_bytes(backup.unseal(sealed))
    db.init()
    c = db.conn()
    owner = c.execute("SELECT * FROM users WHERE id=?", (ws,)).fetchone()
    e2 = ex.get(ws, e["id"])
    after = ex.report(owner, *year)["total"]
    step("restored from the encrypted backup: same expense and totals",
         e2 is not None and e2["status"] == "approved" and after == before, f"{before / 100:,.2f} -> {after / 100:,.2f}")
    got = requests.get(st.link(r["store_key"], r["store_version"], "selftest.pdf", "application/pdf"), timeout=30)
    step("receipt opens again after the restore", got.status_code == 200 and got.content == data)
    res = restore_check.check(config.DB_PATH, ws)
    step("restore check (receipts, branch shares, history chain)", res["ok"],
         f"{res['receipts']} receipt(s), problems {len(res['receipts_bad'])}")
    out("ALL PASSED" if ok else "SOME STEPS FAILED")
    return ok


if __name__ == "__main__":
    _prepare_env()
    bucket = os.environ.get("RECEIPT_S3_BUCKET", "")
    if "test" not in bucket and "--live" not in sys.argv:
        sys.exit("Refusing: RECEIPT_S3_BUCKET doesn't look like a test bucket (add --live to override).")
    passed = run()
    if "--serve" in sys.argv:
        # for a test web service: keep running (and answering health checks) so the log stays readable
        import http.server
        port = int(os.environ.get("PORT", "8080"))
        msg = ("Receipt self-test: ALL PASSED" if passed else "Receipt self-test: SOME STEPS FAILED (see the log)").encode()

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(msg)

            def log_message(self, *a):
                pass

        http.server.ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()
    sys.exit(0 if passed else 1)
