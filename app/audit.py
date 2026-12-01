"""Audit log: sign-ins, account and team changes, Square/OneDrive connections, exports and
sync failures. Never stores passwords, tokens, link secrets or sales amounts; free text is
passed through the same redaction as the server logs. Kept for 365 days."""
import logging

from . import db, security

log = logging.getLogger("audit")
KEEP_DAYS = 365


def record(event, detail="", user=None, workspace_id=None, ip=None, email=None):
    """user: the users row doing it (or None for the website itself)."""
    try:
        uid = user["id"] if user else None
        ws = workspace_id if workspace_id is not None else (
            (user["workspace_id"] or user["id"]) if user else db.current_user())
        detail = security.redact(str(detail or ""))[:500]
        db.conn().execute("INSERT INTO audit_log(at, workspace_id, user_id, email, event, detail, ip) VALUES (?,?,?,?,?,?,?)",
                          (db.now_iso(), ws, uid, (email or (user["email"] if user else None)), event, detail, (ip or "")[:64]))
        log.info("audit %s user=%s ws=%s %s", event, uid, ws, detail)
    except Exception:                      # auditing must never break the action itself
        log.exception("Could not write audit entry")


def recent(workspace_id, limit=200):
    return db.conn().execute("SELECT * FROM audit_log WHERE workspace_id=? ORDER BY id DESC LIMIT ?",
                             (workspace_id, limit)).fetchall()


def _activity_sql(workspace_id, text="", source=""):
    """Site activity (audit_log) and the protected expense history (exp_events) as one list.
    Expense entries show who, when, what, the record and the outcome; their amounts and other
    details stay on the owner's expense history page."""
    parts, args = [], []
    like = f"%{text.strip()}%" if text and text.strip() else None
    if source in ("", "site"):
        q = ("SELECT 'site' AS source, id, at, email, event, detail, ip, '' AS ref, NULL AS expense_id, 'ok' AS outcome "
             "FROM audit_log WHERE workspace_id=?")
        a = [workspace_id]
        if like:
            q += " AND (email LIKE ? OR event LIKE ? OR detail LIKE ?)"; a += [like] * 3
        parts.append(q); args += a
    if source in ("", "expenses"):
        q = ("SELECT 'expenses' AS source, id, at, email, action AS event, reason AS detail, '' AS ip, COALESCE(ref, '') AS ref, "
             "expense_id, outcome FROM exp_events WHERE workspace_id=?")
        a = [workspace_id]
        if like:
            q += " AND (email LIKE ? OR action LIKE ? OR reason LIKE ? OR ref LIKE ?)"; a += [like] * 4
        parts.append(q); args += a
    return " UNION ALL ".join(parts), args


def search(workspace_id, text="", source="", limit=100, offset=0):
    q, a = _activity_sql(workspace_id, text, source)
    return db.conn().execute(f"SELECT * FROM ({q}) ORDER BY at DESC, id DESC LIMIT ? OFFSET ?",
                             a + [int(limit), int(offset)]).fetchall()


def count(workspace_id, text="", source=""):
    q, a = _activity_sql(workspace_id, text, source)
    return db.conn().execute(f"SELECT COUNT(*) FROM ({q})", a).fetchone()[0]


def prune():
    from datetime import timedelta
    cutoff = (db.now_utc() - timedelta(days=KEEP_DAYS)).isoformat()
    db.conn().execute("DELETE FROM audit_log WHERE at < ?", (cutoff,))
