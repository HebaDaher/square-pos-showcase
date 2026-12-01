"""Checks that a database copy (for example one restored from backup) and the receipt store
belong together: every receipt the copy refers to opens and is unchanged, every approved
expense's branch shares add up to its amount, and the expense history is unbroken.

Run against a restored copy:   python -m app.restore_check /path/to/restored.db
It only reads; it never changes the database or the files."""
import sqlite3
import sys

from . import receipts


def check(db_path, ws=None):
    """ws: check one owner's records only (None = everyone's)."""
    c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    out = {"receipts": 0, "receipts_bad": [], "expenses": 0, "shares_bad": [], "approved_total_fils": 0,
           "history_ok": True}
    try:
        w, a = (" WHERE e.workspace_id=?", [ws]) if ws else ("", [])
        rows = c.execute(f"SELECT r.*, e.ref FROM exp_receipts r JOIN expenses e ON e.id=r.expense_id{w} ORDER BY r.id", a).fetchall()
        for r, ok in receipts.verify_all(rows):
            out["receipts"] += 1
            if not ok:
                out["receipts_bad"].append(f"{r['ref']} receipt {r['id']} (version {r['version']})")
        for e in c.execute("SELECT * FROM expenses WHERE status='approved'" + (" AND workspace_id=?" if ws else ""), a):
            out["expenses"] += 1
            out["approved_total_fils"] += e["amount_fils"]
            s = c.execute("SELECT COALESCE(SUM(amount_fils),0) FROM exp_allocations WHERE expense_id=?", (e["id"],)).fetchone()[0]
            if s != e["amount_fils"]:
                out["shares_bad"].append(e["ref"])
        from .expenses import _event_fields, _hash
        for (one,) in c.execute("SELECT DISTINCT workspace_id FROM exp_events" + (" WHERE workspace_id=?" if ws else ""), a):
            prev = "0" * 64
            for r in c.execute("SELECT * FROM exp_events WHERE workspace_id=? ORDER BY id", (one,)):
                if r["prev_hash"] != prev or _hash(prev, _event_fields(r)) != r["hash"]:
                    out["history_ok"] = False
                    break
                prev = r["hash"]
    finally:
        c.close()
    out["ok"] = not out["receipts_bad"] and not out["shares_bad"] and out["history_ok"]
    return out


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python -m app.restore_check /path/to/restored.db")
    res = check(sys.argv[1])
    print(f"Receipts checked: {res['receipts']}, problems: {len(res['receipts_bad'])}")
    for x in res["receipts_bad"]:
        print("  missing or changed:", x)
    print(f"Approved expenses: {res['expenses']}, total {res['approved_total_fils'] / 100:,.2f}")
    print("Branch shares:", "OK" if not res["shares_bad"] else "WRONG for " + ", ".join(res["shares_bad"]))
    print("History chain:", "OK" if res["history_ok"] else "BROKEN")
    sys.exit(0 if res["ok"] else 1)
