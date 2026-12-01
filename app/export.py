"""Custom Excel export laid out like the owner's sheet:

    |  Shop A               |  Shop B               | ... |  Total                |
    | Cash | Card | Total   | Cash | Card | Total   |     | Cash | Card | Total   |
    | one row per day / week / month / year ...                                   |
    | Total row                                                                   |

Choices: which shops, grouping (day/week/month/year), a date range and/or specific
months, and whether refunds are subtracted. "Total Payment" = Cash + Card.
Different currencies are never added together: with mixed currencies there is one
Total group per currency."""
import io
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from . import config, db, reports, safecells

PERIODS = {"day": "Daily", "week": "Weekly", "month": "Monthly", "year": "Yearly"}
PALETTE = ["DCE9F7", "E2F0D9", "E6DDF2", "FCE4D6", "DDEBF7", "E2EFDA", "F8E1EC", "E7E6E6", "D9F2F0", "FBE5C8"]
TOTAL_FILL = "FFF2CC"
FONT = "Arial"
THIN = Side(style="thin", color="7F7F7F")
THICK = Side(style="medium", color="000000")


def _today():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo(db.get_setting("sync_timezone") or "Asia/Dubai")).date()


def period_start(d, period):
    if period == "week":
        return d - timedelta(days=d.weekday())                 # weeks run Monday-Sunday
    if period == "month":
        return d.replace(day=1)
    if period == "year":
        return d.replace(month=1, day=1)
    return d


def next_period(d, period):
    if period == "day":
        return d + timedelta(days=1)
    if period == "week":
        return d + timedelta(days=7)
    if period == "month":
        return d.replace(year=d.year + 1, month=1) if d.month == 12 else d.replace(month=d.month + 1)
    return d.replace(year=d.year + 1)


def period_label(d, period):
    if period == "day":
        return d.strftime("%a %d %b %Y")
    if period == "week":
        end = d + timedelta(days=6)
        return f"{d.strftime('%d %b')} – {end.strftime('%d %b %Y')}"
    if period == "month":
        return d.strftime("%B %Y")
    return str(d.year)


def month_key(d):
    return f"{d.year:04d}-{d.month:02d}"


def available_months():
    locs = [s["location_id"] for s in db.my_shops()]
    if not locs:
        return []
    rows = db.conn().execute("SELECT DISTINCT substr(business_date,1,7) m FROM payments WHERE status='COMPLETED' "
                             f"AND location_id IN ({','.join('?' * len(locs))}) ORDER BY m DESC", locs).fetchall()
    return [r["m"] for r in rows]


def compute(shop_ids, period="day", date_from=None, date_to=None, months=None, after_refunds=False):
    """All numbers for the sheet, independent of the output format (Excel file or live web table)."""
    period = period if period in PERIODS else "day"
    months = sorted(set(months or []))
    c = db.conn()
    shops = []
    w, wa = db.owner_sql()                         # a user can only export their own shops
    w2, wa2 = db.shop_sql()                        # a team member only the shops they were given
    w = w + w2
    for sid in shop_ids:
        try:
            sid = int(sid)
        except (TypeError, ValueError):
            continue
        s = c.execute("SELECT s.*, a.display_name AS account_name FROM shops s JOIN accounts a ON a.id=s.account_id "
                      f"WHERE s.id=?{w}", [sid] + wa + wa2).fetchone()
        if s:
            shops.append(s)
    if not shops:
        raise ValueError("Choose at least one shop.")
    shops.sort(key=db.shop_order_key)              # the owner's shop order, whatever order they were ticked in

    # date bounds: specific months win; otherwise the range; otherwise all data
    if months:
        first = date.fromisoformat(months[0] + "-01")
        last = next_period(date.fromisoformat(months[-1] + "-01"), "month") - timedelta(days=1)
    else:
        first = date.fromisoformat(date_from) if date_from else None
        last = date.fromisoformat(date_to) if date_to else None
    rows = reports.daily_rows(date_from=first.isoformat() if first else None, date_to=last.isoformat() if last else None,
                              include_hidden=True)      # the shops were chosen explicitly
    wanted = {s["id"] for s in shops}
    rows = [r for r in rows if r["shop_id"] in wanted and (not months or r["date"][:7] in months)]
    if first is None or last is None:
        ds = [date.fromisoformat(r["date"]) for r in rows] or [_today()]
        first = first or min(ds)
        last = last or max(ds)

    agg = defaultdict(lambda: {"cash": Decimal(0), "card": Decimal(0)})
    for r in rows:
        k = (period_start(date.fromisoformat(r["date"]), period), r["shop_id"])
        cash, card = r["cash"], r["card"]
        if after_refunds:
            cash -= r["ref_cash"]; card -= r["ref_card"]
        agg[k]["cash"] += cash
        agg[k]["card"] += card

    periods = []
    p = period_start(first, period)
    while p <= last:
        if not months or any(month_key(d) in months for d in _days_of(p, period, first, last)):
            periods.append(p)
        p = next_period(p, period)

    currency_of = {s["id"]: (s["currency"] or "") for s in shops}
    currencies = sorted(set(currency_of.values()))
    mixed = len(currencies) > 1
    groups = [{"name": s["display_name"] + (f" ({currency_of[s['id']]})" if mixed else ""),
               "fill": PALETTE[i % len(PALETTE)], "ids": [s["id"]], "currency": currency_of[s["id"]]}
              for i, s in enumerate(shops)]
    for cur in currencies:
        groups.append({"name": "Total" + (f" ({cur})" if mixed else ""), "fill": TOTAL_FILL,
                       "ids": [s["id"] for s in shops if currency_of[s["id"]] == cur], "currency": cur})

    table, totals = [], [Decimal(0)] * (3 * len(groups))
    for p in periods:
        vals = []
        for g in groups:
            cash = sum((agg[(p, i)]["cash"] for i in g["ids"]), Decimal(0))
            card = sum((agg[(p, i)]["card"] for i in g["ids"]), Decimal(0))
            vals += [cash, card, cash + card]
        totals = [a + b for a, b in zip(totals, vals)]
        table.append((period_label(p, period), vals))

    when = (", ".join(date.fromisoformat(m + "-01").strftime("%B %Y") for m in months) if months
            else f"{first.strftime('%d %b %Y')} – {last.strftime('%d %b %Y')}")
    note = (f"Period: {when}   ·   Shops: {', '.join(s['display_name'] for s in shops)}   ·   "
            f"Amounts {'after' if after_refunds else 'before'} refunds   ·   "
            + (f"All amounts in {currencies[0]}" if not mixed else "Mixed currencies: totals are shown per currency"))
    stamp = (months[0] if len(months) == 1 else f"{first.isoformat()} to {last.isoformat()}")
    return {"period": period, "groups": groups, "table": table, "totals": totals, "note": note,
            "title": f"{config.WORKBOOK_NAME} — {PERIODS[period]} cash & card payments",
            "label_head": {"day": "Date", "week": "Week (Mon–Sun)", "month": "Month", "year": "Year"}[period],
            "filename": f"{config.WORKBOOK_NAME} - {PERIODS[period]} {stamp}.xlsx"}


def _fmt(cur):
    return "#,##0" if reports.decimals(cur) == 0 else "#,##0.00"


def build(shop_ids, period="day", date_from=None, date_to=None, months=None, after_refunds=False):
    """Returns (bytes, filename)."""
    d = compute(shop_ids, period, date_from, date_to, months, after_refunds)
    groups = d["groups"]
    wb = Workbook()
    ws = wb.active
    ws.title = config.WORKBOOK_NAME[:31]
    ncols = 1 + 3 * len(groups)
    ws.cell(row=1, column=1, value=d["title"]).font = Font(name=FONT, bold=True, size=14)
    ws.cell(row=2, column=1, value=d["note"]).font = Font(name=FONT, italic=True, color="555555")

    H1, H2 = 4, 5
    ws.merge_cells(start_row=H1, start_column=1, end_row=H2, end_column=1)
    lab = ws.cell(row=H1, column=1, value=d["label_head"])
    lab.font = Font(name=FONT, bold=True, size=12)
    lab.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    col = 2
    for g in groups:
        ws.merge_cells(start_row=H1, start_column=col, end_row=H1, end_column=col + 2)
        h = ws.cell(row=H1, column=col, value=g["name"])
        h.font = Font(name=FONT, bold=True, size=13)
        h.alignment = Alignment(horizontal="center", vertical="center")
        for j, sub in enumerate(["Cash Payment", "Card Payment", "Total Payment"]):
            for rr in (H1, H2):
                ws.cell(row=rr, column=col + j).fill = PatternFill("solid", fgColor=g["fill"])
            sc = ws.cell(row=H2, column=col + j, value=sub)
            sc.font = Font(name=FONT, bold=True)
            sc.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        col += 3
    ws.row_dimensions[H1].height = 26
    ws.row_dimensions[H2].height = 34

    r = H2 + 1
    for label, vals in d["table"]:
        ws.cell(row=r, column=1, value=label).font = Font(name=FONT)
        for k, v in enumerate(vals):
            cc = ws.cell(row=r, column=2 + k, value=float(v))
            cc.number_format = _fmt(groups[k // 3]["currency"])
            cc.font = Font(name=FONT, bold=(k % 3 == 2))
        r += 1
    tc = ws.cell(row=r, column=1, value="Total")
    tc.font = Font(name=FONT, bold=True, size=13)
    tc.fill = PatternFill("solid", fgColor=TOTAL_FILL)
    for k, v in enumerate(d["totals"]):
        cc = ws.cell(row=r, column=2 + k, value=float(v))
        cc.number_format = _fmt(groups[k // 3]["currency"])
        cc.font = Font(name=FONT, bold=True)
        cc.fill = PatternFill("solid", fgColor=TOTAL_FILL)
    last_row = r

    for row in range(H1, last_row + 1):
        for cidx in range(1, ncols + 1):
            left = THICK if cidx == 1 or (cidx - 2) % 3 == 0 else THIN
            right = THICK if cidx == ncols else THIN
            top = THICK if row in (H1, last_row) else THIN
            bottom = THICK if row in (H2, last_row) else THIN
            ws.cell(row=row, column=cidx).border = Border(left=left, right=right, top=top, bottom=bottom)

    ws.column_dimensions["A"].width = 24 if d["period"] == "week" else 18
    for cidx in range(2, ncols + 1):
        ws.column_dimensions[get_column_letter(cidx)].width = 13
    ws.freeze_panes = ws.cell(row=H2 + 1, column=2)
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    safecells.start()
    safecells.clean_workbook(wb)                 # names starting with = + - @ can't become formulas
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), d["filename"]


def to_html(shop_ids, period="day", date_from=None, date_to=None, months=None, after_refunds=False, updated=""):
    """The same sheet as a plain HTML table. Excel's Web Query (Mac and Windows) imports it,
    keeping the colours, and refreshes it from the live link."""
    from html import escape
    d = compute(shop_ids, period, date_from, date_to, months, after_refunds)
    g = d["groups"]
    td = 'style="border:1px solid #7f7f7f;padding:2px 6px;font-family:Arial;font-size:11pt'
    out = ['<html><head><meta charset="utf-8"><title>' + escape(safecells.text(d["title"])) + '</title></head><body>',
           '<table border="1" cellspacing="0" style="border-collapse:collapse">',
           f'<tr><td colspan="{1 + 3 * len(g)}" {td};font-weight:bold;font-size:14pt;border:none">{escape(safecells.text(d["title"]))}</td></tr>',
           f'<tr><td colspan="{1 + 3 * len(g)}" {td};font-style:italic;color:#555555;border:none">{escape(safecells.text(d["note"]))}'
           + (f'   ·   Updated {escape(updated)}' if updated else '') + '</td></tr>',
           f'<tr><td rowspan="2" align="center" {td};font-weight:bold">{escape(d["label_head"])}</td>'
           + "".join(f'<td colspan="3" align="center" bgcolor="#{x["fill"]}" {td};font-weight:bold;font-size:13pt;background:#{x["fill"]}">{escape(safecells.text(x["name"]))}</td>' for x in g)
           + '</tr>',
           '<tr>' + "".join(f'<td align="center" bgcolor="#{x["fill"]}" {td};font-weight:bold;background:#{x["fill"]}">{h}</td>'
                            for x in g for h in ("Cash Payment", "Card Payment", "Total Payment")) + '</tr>']

    def num(v, cur, bold=False, fill=None):
        dec = reports.decimals(cur)
        bg = f' bgcolor="#{fill}"' if fill else ""
        style = f'{td};mso-number-format:\'{"#,##0" if dec == 0 else "#,##0.00"}\'' + (";font-weight:bold" if bold else "") + (f";background:#{fill}" if fill else "") + '"'
        return f'<td align="right"{bg} {style}>{float(v):.{dec}f}</td>'

    for label, vals in d["table"]:
        out.append(f'<tr><td {td}">{escape(safecells.text(label))}</td>' + "".join(
            num(v, g[k // 3]["currency"], bold=(k % 3 == 2)) for k, v in enumerate(vals)) + '</tr>')
    out.append(f'<tr><td bgcolor="#{TOTAL_FILL}" {td};font-weight:bold;font-size:13pt;background:#{TOTAL_FILL}">Total</td>' + "".join(
        num(v, g[k // 3]["currency"], bold=True, fill=TOTAL_FILL) for k, v in enumerate(d["totals"])) + '</tr>')
    out.append('</table></body></html>')
    return "\n".join(out)


def _days_of(p, period, first, last):
    """Days inside period p that also fall inside [first, last]."""
    end = next_period(p, period) - timedelta(days=1)
    d = max(p, first)
    out = []
    while d <= min(end, last):
        out.append(d)
        d += timedelta(days=1)
    return out
