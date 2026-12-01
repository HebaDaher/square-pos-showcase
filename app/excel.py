"""Builds the Excel workbook from the full stored history after every sync.

Because it is rebuilt from the database (which never deletes sales), every past date
is always included; older copies are also archived in the workbooks folder."""
import io
import os
import shutil
import tempfile
from datetime import date, datetime
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from . import config, db, reports, safecells

FONT = "Arial"
HEAD_FILL = PatternFill("solid", fgColor="1F3A5F")
HEAD_FONT = Font(name=FONT, bold=True, color="FFFFFF")
INPUT_FILL = PatternFill("solid", fgColor="FFF4CC")
TOTAL_FILL = PatternFill("solid", fgColor="E8EEF5")
THIN = Side(style="thin", color="C9D3DF")
BORDER = Border(bottom=THIN)
DATE_FMT = "dd mmm yyyy"

MONEY_HEADERS = [
    ("cash", "Cash Sales"),
    ("card", "Card Sales (Visa, Mastercard…)"),
    ("cash_card", "Total Cash + Card Collected (Before Refunds)"),
    ("other", "Other / Unclassified Sales"),
    ("ref_cash", "Cash Refunds"),
    ("ref_card", "Card Refunds"),
    ("ref_other", "Other / Unclassified Refunds"),
    ("ref_total", "Total Refunds"),
    ("net_cash_card", "Net Cash + Card (After Refunds)"),
]


def money_fmt(cur):
    dec = reports.decimals(cur)
    return ('#,##0' + ('.' + '0' * dec if dec else '') + f' "{cur}"').replace('""', '')


def _local(ts):
    if not ts:
        return ""
    tz = ZoneInfo(db.get_setting("sync_timezone") or "UTC")
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(tz).strftime("%Y-%m-%d %H:%M")


def _header(ws, row, headers, widths=None):
    for i, h in enumerate(headers, 1):
        c = ws.cell(row=row, column=i, value=h)
        c.font, c.fill = HEAD_FONT, HEAD_FILL
        c.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
    ws.row_dimensions[row].height = 45
    for i, w in enumerate(widths or [], 1):
        ws.column_dimensions[get_column_letter(i)].width = w


def _finish(ws, header_row, last_col, last_row):
    ws.freeze_panes = ws.cell(row=header_row + 1, column=1)
    if last_row > header_row:
        ws.auto_filter.ref = f"A{header_row}:{get_column_letter(last_col)}{last_row}"
    for row in ws.iter_rows(min_row=header_row + 1, max_row=last_row):
        for c in row:
            if c.font.name != FONT:
                c.font = Font(name=FONT, bold=c.font.bold)
            c.border = BORDER


def _write_money(ws, r, col, value, cur):
    c = ws.cell(row=r, column=col, value=float(value))
    c.number_format = money_fmt(cur)


def build_workbook(path=None):
    safecells.start()
    rows = reports.daily_rows()
    tzname = db.get_setting("sync_timezone") or "UTC"
    wb = Workbook()

    # 1) Daily Sales -----------------------------------------------------------
    ws = wb.active
    ws.title = "Daily Sales"
    heads = ["Business Date", "Shop", "Square Account", "Currency"] + [h for _, h in MONEY_HEADERS] + \
            ["Needs Review (items)", f"Last Sync ({tzname})"]
    _header(ws, 1, heads, [14, 24, 24, 10] + [15] * len(MONEY_HEADERS) + [12, 18])
    for i, r in enumerate(rows, 2):
        ws.cell(row=i, column=1, value=date.fromisoformat(r["date"])).number_format = DATE_FMT
        ws.cell(row=i, column=2, value=r["shop"])
        ws.cell(row=i, column=3, value=r["account"])
        ws.cell(row=i, column=4, value=r["currency"])
        for j, (k, _) in enumerate(MONEY_HEADERS, 5):
            _write_money(ws, i, j, r[k], r["currency"])
        rv = ws.cell(row=i, column=5 + len(MONEY_HEADERS), value=r["review"])
        if r["review"]:
            rv.fill = PatternFill("solid", fgColor="FDE2E1")
        ws.cell(row=i, column=6 + len(MONEY_HEADERS), value=_local(r["last_sync"]))
    daily_last = max(len(rows) + 1, 2)
    _finish(ws, 1, len(heads), len(rows) + 1)

    # 2-4) Weekly / Monthly / Yearly -----------------------------------------------
    for title, period in (("Weekly Summary", "week"), ("Monthly Summary", "month"), ("Yearly Summary", "year")):
        s = wb.create_sheet(title)
        data = reports.summarize(rows, period)
        if period == "week":
            lead = ["Week Start (Mon)", "Week End (Sun)"]
        elif period == "month":
            lead = ["Month"]
        else:
            lead = ["Year"]
        heads = lead + ["Shop", "Square Account", "Currency"] + [h for _, h in MONEY_HEADERS] + ["Days With Sales", "Needs Review (items)"]
        _header(s, 1, heads, [14] * len(lead) + [24, 24, 10] + [15] * len(MONEY_HEADERS) + [10, 12])
        for i, r in enumerate(data, 2):
            col = 1
            if period == "week":
                s.cell(row=i, column=1, value=r["start"]).number_format = DATE_FMT
                s.cell(row=i, column=2, value=r["end"]).number_format = DATE_FMT
                col = 3
            elif period == "month":
                s.cell(row=i, column=1, value=r["start"]).number_format = "mmm yyyy"
                col = 2
            else:
                s.cell(row=i, column=1, value=r["start"].year)
                col = 2
            s.cell(row=i, column=col, value=r["shop"])
            s.cell(row=i, column=col + 1, value=r["account"])
            s.cell(row=i, column=col + 2, value=r["currency"])
            for j, (k, _) in enumerate(MONEY_HEADERS, col + 3):
                _write_money(s, i, j, r[k], r["currency"])
            s.cell(row=i, column=col + 3 + len(MONEY_HEADERS), value=int(r["days"]))
            s.cell(row=i, column=col + 4 + len(MONEY_HEADERS), value=int(r["review"]))
        _finish(s, 1, len(heads), len(data) + 1)

    # 5) All Shops Summary (interactive filters, live formulas) --------------------
    _all_shops_sheet(wb, rows, daily_last)

    # 6) Needs Review --------------------------------------------------------------
    s = wb.create_sheet("Needs Review")
    items = reports.review_items()
    heads = ["Business Date", "Shop", "Square Account", "Type", "Square ID", "Amount", "Currency", "Why flagged"]
    _header(s, 1, heads, [14, 24, 24, 10, 34, 14, 10, 40])
    if not items:
        s.cell(row=2, column=1, value="Nothing to review — every payment and refund has a known type.")
    for i, it in enumerate(items, 2):
        s.cell(row=i, column=1, value=date.fromisoformat(it["date"])).number_format = DATE_FMT
        for j, k in enumerate(["shop", "account", "kind", "id"], 2):
            s.cell(row=i, column=j, value=it[k])
        _write_money(s, i, 6, it["amount"], it["currency"])
        s.cell(row=i, column=7, value=it["currency"])
        s.cell(row=i, column=8, value=f"Payment type not identified by Square ({it['reason']}). Check it in the Square Dashboard.")
    _finish(s, 1, len(heads), max(len(items) + 1, 2))

    wb.calculation.fullCalcOnLoad = True
    for sheet in wb.worksheets:
        sheet.sheet_view.zoomScale = 100

    safecells.clean_workbook(wb)                 # names starting with = + - @ can't become formulas
    if path is None:                             # the logged-in user's workbook, made fresh for each download
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()
    target = os.fspath(path)
    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(suffix=".xlsx", dir=os.path.dirname(target) or ".")
    os.close(fd)
    wb.save(tmp)
    os.replace(tmp, target)                      # atomic: a download never gets a half-written file
    return target


def _all_shops_sheet(wb, rows, daily_last):
    s = wb.create_sheet("All Shops Summary")
    lists = wb.create_sheet("Lists")
    lists.sheet_state = "hidden"
    accounts = sorted({r["account"] for r in rows}) or ["(none yet)"]
    rank = {name: i for i, name in enumerate(x["display_name"] for x in db.my_shops())}   # owner's shop order
    by_order = lambda name: (rank.get(name, len(rank)), name)
    shops = sorted({r["shop"] for r in rows}, key=by_order) or ["(none yet)"]
    lists["A1"], lists["B1"] = "Accounts", "Shops"
    for i, v in enumerate(["All"] + accounts, 2):
        lists.cell(row=i, column=1, value=v)
    for i, v in enumerate(["All"] + shops, 2):
        lists.cell(row=i, column=2, value=v)

    s["A1"] = f"{config.WORKBOOK_NAME} — All Shops Summary"
    s["A1"].font = Font(name=FONT, bold=True, size=14)
    s["A2"] = ("Change the yellow cells to filter. Totals are grouped by currency and are never added across "
               "currencies. Recalculates automatically in Excel, Google Sheets and Numbers.")
    s["A2"].font = Font(name=FONT, italic=True, color="555555")
    dates = [date.fromisoformat(r["date"]) for r in rows] or [date.today()]
    labels = [("From date", min(dates)), ("To date", max(dates)), ("Account", "All"), ("Shop", "All")]
    for i, (label, val) in enumerate(labels, 4):
        s.cell(row=i, column=1, value=label).font = Font(name=FONT, bold=True)
        c = s.cell(row=i, column=2, value=val)
        c.fill, c.font = INPUT_FILL, Font(name=FONT, color="0000FF")
        if isinstance(val, date):
            c.number_format = DATE_FMT
    dv_acc = DataValidation(type="list", formula1=f"=Lists!$A$2:$A${len(accounts) + 2}", allow_blank=False)
    dv_shop = DataValidation(type="list", formula1=f"=Lists!$B$2:$B${len(shops) + 2}", allow_blank=False)
    dv_date = DataValidation(type="date", operator="greaterThan", formula1="1")
    for dv in (dv_acc, dv_shop, dv_date):
        s.add_data_validation(dv)
    dv_date.add("B4"); dv_date.add("B5"); dv_acc.add("B6"); dv_shop.add("B7")

    n = daily_last
    D = lambda col: f"'Daily Sales'!${col}$2:${col}${n}"
    crit = (f'{D("A")},">="&$B$4,{D("A")},"<="&$B$5,'
            f'{D("C")},IF($B$6="All","*",$B$6),{D("B")},IF($B$7="All","*",$B$7)')
    money_cols = "EFGHIJKLM"                    # Daily Sales money columns, in MONEY_HEADERS order

    # Totals by currency
    s.cell(row=9, column=1, value="Totals by currency (for the filters above)").font = Font(name=FONT, bold=True, size=12)
    heads = ["Currency"] + [h for _, h in MONEY_HEADERS] + ["Needs Review (items)"]
    _header(s, 10, heads, [24, 16] + [16] * (len(heads) - 2))
    currencies = sorted({r["currency"] for r in rows}) or []
    r0 = 11
    for i, cur in enumerate(currencies):
        r = r0 + i
        s.cell(row=r, column=1, value=cur).font = Font(name=FONT, bold=True)
        for j, mc in enumerate(money_cols, 2):
            c = s.cell(row=r, column=j, value=safecells.formula(f"=SUMIFS({D(mc)},{crit},{D('D')},$A{r})"))
            c.number_format = money_fmt(cur)
            c.fill = TOTAL_FILL
        s.cell(row=r, column=len(heads), value=safecells.formula(f"=SUMIFS({D('N')},{crit},{D('D')},$A{r})"))
    if not currencies:
        s.cell(row=r0, column=1, value="No sales synced yet.")
    end_cur = r0 + max(len(currencies), 1)

    # Optional currency conversion (only when you chose fixed rates in Settings)
    row = end_cur + 1
    if db.get_setting("fx_method") == "fixed" and db.get_setting("fx_base") and currencies:
        base = db.get_setting("fx_base").upper()
        rates = db.fx_rates()
        s.cell(row=row, column=1, value=f"Converted to {base} using the fixed exchange rates you entered in Settings").font = Font(name=FONT, bold=True, size=12)
        _header(s, row + 1, ["Currency", f"Rate (1 unit = ? {base})", f"Cash + Card Before Refunds ({base})",
                              f"Total Refunds ({base})", f"Net Cash + Card After Refunds ({base})"])
        first = row + 2
        for i, cur in enumerate(currencies):
            rr = first + i
            src = r0 + i
            s.cell(row=rr, column=1, value=cur)
            rate = 1.0 if cur == base else rates.get(cur)
            if rate is None:
                s.cell(row=rr, column=2, value="No rate set — not included")
                for col in (3, 4, 5):
                    s.cell(row=rr, column=col, value=0).number_format = money_fmt(base)
                continue
            rc = s.cell(row=rr, column=2, value=float(rate))
            rc.fill, rc.font = INPUT_FILL, Font(name=FONT, color="0000FF")
            for col, srccol in ((3, "D"), (4, "I"), (5, "J")):
                s.cell(row=rr, column=col, value=safecells.formula(f"=IF(ISNUMBER($B{rr}),{srccol}{src}*$B{rr},0)")).number_format = money_fmt(base)
        last = first + len(currencies) - 1
        tr = last + 1
        s.cell(row=tr, column=1, value=f"Total ({base})").font = Font(name=FONT, bold=True)
        for col in (3, 4, 5):
            L = get_column_letter(col)
            c = s.cell(row=tr, column=col, value=safecells.formula(f"=SUM({L}{first}:{L}{last})"))
            c.number_format, c.fill, c.font = money_fmt(base), TOTAL_FILL, Font(name=FONT, bold=True)
        row = tr + 2

    # Breakdown by shop
    s.cell(row=row, column=1, value="By shop (same filters)").font = Font(name=FONT, bold=True, size=12)
    heads = ["Shop", "Square Account", "Currency"] + [h for _, h in MONEY_HEADERS]
    _header(s, row + 1, heads)
    combos = sorted({(r["shop"], r["account"], r["currency"]) for r in rows}, key=lambda t: (by_order(t[0]), t[1], t[2]))
    for i, (shop, acc, cur) in enumerate(combos):
        rr = row + 2 + i
        s.cell(row=rr, column=1, value=shop)
        s.cell(row=rr, column=2, value=acc)
        s.cell(row=rr, column=3, value=cur)
        show = f'AND(OR($B$6="All",$B$6=$B{rr}),OR($B$7="All",$B$7=$A{rr}))'
        for j, mc in enumerate(money_cols, 4):
            f = (f'=IF({show},SUMIFS({D(mc)},{D("A")},">="&$B$4,{D("A")},"<="&$B$5,'
                 f'{D("B")},$A{rr},{D("C")},$B{rr},{D("D")},$C{rr}),0)')
            s.cell(row=rr, column=j, value=f).number_format = money_fmt(cur)
    s.freeze_panes = "A11"
    s.column_dimensions["A"].width = 26
    s.column_dimensions["B"].width = 24
    for row_cells in s.iter_rows():
        for c in row_cells:
            if c.value is not None and c.font.name != FONT:
                c.font = Font(name=FONT, bold=c.font.bold, color=c.font.color, size=c.font.size, italic=c.font.italic)


def _archive(latest):
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    archive_dir = config.WORKBOOK_DIR / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(latest, archive_dir / f"{config.WORKBOOK_NAME} {stamp}.xlsx")
    files = sorted(archive_dir.glob(f"{config.WORKBOOK_NAME} *.xlsx"))
    for old in files[:-config.WORKBOOK_ARCHIVE_KEEP]:
        old.unlink()
