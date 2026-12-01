"""Live Excel: a private link that Excel (Web Query, Mac and Windows) refreshes from.
Every time Excel refreshes, it gets the newest numbers in the same layout as the Excel download.
Only a SHA-256 fingerprint of each link is stored, so the database (and its backup) can't reveal it."""
import hashlib
import json
import secrets
from datetime import date, timedelta

from . import db, export

RANGES = {
    "today": "Today only (sales so far today)",
    "this_month": "This month (day 1 until today)",
    "last_2_months": "Last month + this month",
    "this_year": "This year (1 Jan until today)",
    "last_30": "Last 30 days",
    "last_90": "Last 90 days",
    "all": "All collected history",
}


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def resolve_range(rng, today):
    """(date_from, date_to) as ISO strings for a rolling range; moves forward by itself every day."""
    if rng == "today":
        start = today
    elif rng == "this_month":
        start = today.replace(day=1)
    elif rng == "last_2_months":
        start = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    elif rng == "this_year":
        start = today.replace(month=1, day=1)
    elif rng == "last_30":
        start = today - timedelta(days=29)
    elif rng == "last_90":
        start = today - timedelta(days=89)
    else:
        return None, today.isoformat()
    return start.isoformat(), today.isoformat()


def create(name, shop_ids, period, rng, after_refunds):
    if not shop_ids:
        raise ValueError("Choose at least one shop.")
    if period not in export.PERIODS:
        period = "day"
    if rng not in RANGES:
        rng = "this_month"
    mine = {r["id"] for r in db.my_shops()}
    ids = []
    for x in shop_ids:
        try:
            if int(x) in mine:
                ids.append(int(x))
        except (TypeError, ValueError):
            pass
    if not ids:
        raise ValueError("Choose at least one shop.")
    token = secrets.token_urlsafe(24)
    visible = {r["id"] for r in db.my_shops("AND s.in_reports=1")}
    # Every shown shop ticked = "all my shops": shops connected later are added to the sheet by themselves
    all_shops = bool(visible) and visible <= set(ids)
    cfg = {"shops": ids, "all": all_shops, "period": period, "range": rng, "after_refunds": bool(after_refunds)}
    db.conn().execute("INSERT INTO live_links(token_hash, name, config, created_at, user_id) VALUES (?,?,?,?,?)",
                      (_hash(token), name.strip()[:80] or "Live sheet", json.dumps(cfg), db.now_iso(),
                       db.current_user()))
    return token


def find(token):
    if not token or len(token) > 100:
        return None
    row = db.conn().execute("SELECT * FROM live_links WHERE token_hash=?", (_hash(token),)).fetchone()
    return row


def _owner_visible_shops(user_id, before=None):
    """The link owner's shown shops (hidden ones left out), optionally only accounts connected before a time."""
    q = ("SELECT s.id FROM shops s JOIN accounts a ON a.id=s.account_id WHERE a.user_id IS ? AND s.in_reports=1"
         + (" AND a.created_at <= ?" if before else "") + f" ORDER BY {db.SHOP_ORDER}")
    return [r["id"] for r in db.conn().execute(q, (user_id, before) if before else (user_id,))]


def config_of(row):
    """A link's settings. Links made before the "all shops" option existed are upgraded once: if they held every
    shop that was connected when they were made, they become "all shops" so later shops are included too."""
    cfg = json.loads(row["config"])
    if "all" not in cfg:
        then = set(_owner_visible_shops(row["user_id"], before=row["created_at"]))
        cfg["all"] = bool(then) and then <= set(cfg["shops"])
        db.conn().execute("UPDATE live_links SET config=? WHERE id=?", (json.dumps(cfg), row["id"]))
    return cfg


def table_html(row, today, updated=""):
    cfg = config_of(row)
    c = db.conn()
    visible = _owner_visible_shops(row["user_id"])                   # shown shops only; hidden ones left out
    if cfg.get("all"):
        shops = visible
    else:
        existing = set(visible)
        shops = [s for s in cfg["shops"] if s in existing]
    d_from, d_to = resolve_range(cfg["range"], today)
    c.execute("UPDATE live_links SET last_used_at=? WHERE id=?", (db.now_iso(), row["id"]))
    return export.to_html(shops, cfg["period"], d_from, d_to, None, cfg["after_refunds"], updated=updated)


def iqy(url):
    """Excel Web Query file. Opening it in Excel creates a sheet linked to the URL."""
    return ("WEB\r\n1\r\n" + url + "\r\n\r\n"
            "Selection=AllTables\r\nFormatting=All\r\nPreFormattedTextToColumns=True\r\n"
            "ConsecutiveDelimitersAsOne=True\r\nSingleBlockTextImport=False\r\n"
            "DisableDateRecognition=True\r\nDisableRedirections=False\r\n")


def describe(row):
    cfg = config_of(row)
    names = {r["id"]: r["display_name"] for r in db.my_shops()}
    return {"id": row["id"], "name": row["name"], "created_at": row["created_at"], "last_used_at": row["last_used_at"],
            "shops": "All shops (new ones added automatically)" if cfg.get("all")
                     else ", ".join(names.get(s, "(removed shop)") for s in cfg["shops"]),
            "period": export.PERIODS.get(cfg["period"], "Daily"), "range": RANGES.get(cfg["range"], ""),
            "refunds": "after refunds" if cfg["after_refunds"] else "before refunds"}


def all_links():
    w, a = db.owner_sql("user_id")
    return [describe(r) for r in db.conn().execute(f"SELECT * FROM live_links WHERE 1=1{w} ORDER BY id DESC", a)]


def delete(link_id):
    w, a = db.owner_sql("user_id")
    db.conn().execute(f"DELETE FROM live_links WHERE id=?{w}", [int(link_id)] + a)
