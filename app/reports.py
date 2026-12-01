"""Turns stored payments/refunds into one row per shop per business date.

Definitions used everywhere (dashboard and Excel):
  Cash / Card              completed payments, by Square's payment type, incl. tips
  Cash + Card (before refunds) = Cash + Card
  Other / Unclassified     wallets, gift cards, bank transfers, other external types,
                           and anything Square did not report a type for
  Refunds (cash/card/other) completed refunds, dated by the day the refund was made
  Net Cash + Card (after refunds) = Cash + Card - cash refunds - card refunds
Different currencies are never added together."""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from . import db

ZERO_DECIMAL = {"JPY", "KRW", "VND", "CLP", "ISK", "UGX", "XAF", "XOF", "PYG", "RWF", "KMF", "GNF", "DJF", "BIF", "VUV", "XPF"}
MONEY_FIELDS = ["cash", "card", "cash_card", "other", "ref_cash", "ref_card", "ref_other", "ref_total", "net_cash_card"]


def decimals(currency):
    return 0 if (currency or "").upper() in ZERO_DECIMAL else 2


def to_major(minor, currency):
    return Decimal(int(minor)) / (Decimal(10) ** decimals(currency))


def shops_index():
    w, args = db.owner_sql()                       # only the logged-in user's shops
    w2, args2 = db.shop_sql()                      # ... and for a team member, only the shops they were given
    rows = db.conn().execute(
        "SELECT s.*, a.display_name AS account_name, a.id AS acc_id, a.status AS account_status, "
        "a.history_start AS history_start "
        f"FROM shops s JOIN accounts a ON a.id = s.account_id WHERE 1=1{w}{w2}", args + args2).fetchall()
    return {r["location_id"]: r for r in rows}


def daily_rows(account_id=None, shop_id=None, date_from=None, date_to=None, include_hidden=False):
    """Shops switched off in reports (e.g. a shop named "test") are left out unless you ask
    for that shop by name or include_hidden=True. Their data is never deleted."""
    shops = shops_index()
    where, args = ["status='COMPLETED'"], []
    if date_from:
        where.append("business_date>=?"); args.append(date_from)
    if date_to:
        where.append("business_date<=?"); args.append(date_to)
    if db.current_user() is not None:              # read only this user's shops' rows
        locs = list(shops)
        if not locs:
            return []
        where.append(f"location_id IN ({','.join('?' * len(locs))})"); args.extend(locs)
    w = " AND ".join(where)
    c = db.conn()
    agg = defaultdict(lambda: defaultdict(int))
    for r in c.execute(f"SELECT location_id, business_date, currency, category, SUM(amount) s, COUNT(*) n "
                       f"FROM payments WHERE {w} GROUP BY 1,2,3,4", args):
        a = agg[(r["location_id"], r["business_date"], r["currency"])]
        key = r["category"] if r["category"] in ("cash", "card") else "other"
        a[key] += r["s"]
        if r["category"] == "unclassified":
            a["review"] += r["n"]
    for r in c.execute(f"SELECT location_id, business_date, currency, category, SUM(amount) s, COUNT(*) n "
                       f"FROM refunds WHERE {w} GROUP BY 1,2,3,4", args):
        a = agg[(r["location_id"], r["business_date"], r["currency"])]
        key = "ref_" + (r["category"] if r["category"] in ("cash", "card") else "other")
        a[key] += r["s"]
        if r["category"] == "unclassified":
            a["review"] += r["n"]

    out = []
    for (loc, d, cur), a in agg.items():
        shop = shops.get(loc)
        if not shop or d < (shop["history_start"] or ""):
            continue                       # never show a partial day before the import start
        if account_id and shop["acc_id"] != int(account_id):
            continue
        if shop_id and shop["id"] != int(shop_id):
            continue
        if not shop_id and not include_hidden and not shop["in_reports"]:
            continue
        row = {
            "date": d, "shop_id": shop["id"], "shop": shop["display_name"], "account_id": shop["acc_id"],
            "account": shop["account_name"], "currency": cur, "review": a["review"],
            "last_sync": shop["last_success_at"] or "", "shop_status": shop["status"],
        }
        for k in ("cash", "card", "other", "ref_cash", "ref_card", "ref_other"):
            row[k] = to_major(a[k], cur)
        row["cash_card"] = row["cash"] + row["card"]
        row["ref_total"] = row["ref_cash"] + row["ref_card"] + row["ref_other"]
        row["net_cash_card"] = row["cash_card"] - row["ref_cash"] - row["ref_card"]
        out.append(row)
    out.sort(key=lambda r: (r["date"], r["account"], r["shop"], r["currency"]))
    return out


def totals_by_currency(rows):
    tot = defaultdict(lambda: defaultdict(Decimal))
    for r in rows:
        for k in MONEY_FIELDS:
            tot[r["currency"]][k] += r[k]
        tot[r["currency"]]["review"] += r["review"]
    return {cur: dict(v) for cur, v in sorted(tot.items())}


def week_start(d):
    d = date.fromisoformat(d) if isinstance(d, str) else d
    return d - timedelta(days=d.weekday())        # weeks run Monday-Sunday


def summarize(rows, period):
    """period: 'week' | 'month' | 'year'. Groups by account, shop, currency and period."""
    groups = defaultdict(lambda: defaultdict(Decimal))
    meta = {}
    for r in rows:
        d = date.fromisoformat(r["date"])
        if period == "week":
            start = week_start(d); end = start + timedelta(days=6)
        elif period == "month":
            start = d.replace(day=1)
            end = (start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)) - timedelta(days=1)
        else:
            start = d.replace(month=1, day=1); end = d.replace(month=12, day=31)
        key = (start, r["account"], r["shop"], r["currency"])
        meta[key] = end
        for k in MONEY_FIELDS:
            groups[key][k] += r[k]
        groups[key]["review"] += r["review"]
        groups[key]["days"] += 1
    out = []
    for key in sorted(groups):
        start, acc, shop, cur = key
        row = {"start": start, "end": meta[key], "account": acc, "shop": shop, "currency": cur}
        row.update(groups[key])
        out.append(row)
    return out


def review_items():
    c = db.conn()
    shops = shops_index()
    items = []
    for r in c.execute("SELECT * FROM payments WHERE status='COMPLETED' AND category='unclassified' ORDER BY created_at"):
        items.append(("Payment", r["payment_id"], r))
    for r in c.execute("SELECT * FROM refunds WHERE status='COMPLETED' AND category='unclassified' ORDER BY created_at"):
        items.append(("Refund", r["refund_id"], r))
    out = []
    for kind, sid, r in items:
        shop = shops.get(r["location_id"])
        if not shop and db.current_user() is not None:
            continue                               # another user's shop
        if shop and r["business_date"] < (shop["history_start"] or ""):
            continue
        out.append({"kind": kind, "id": sid, "date": r["business_date"], "created_at": r["created_at"],
                    "shop": shop["display_name"] if shop else r["location_id"],
                    "account": shop["account_name"] if shop else "",
                    "currency": r["currency"], "amount": to_major(r["amount"], r["currency"]),
                    "reason": (r["source_type"] if kind == "Payment" else r["destination_type"]) or "No type reported by Square"})
    return out


def fmt_money(v, currency):
    return f"{v:,.{decimals(currency)}f} {currency}"
