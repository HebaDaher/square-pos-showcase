"""Excel and PDF files for the financial statements that are not the main expense report
(sales vs expenses, advances and reimbursements, month-end, partner accounts).

Each statement is built once as a list of titled tables, (title, headers, rows, money columns),
by the same function the screen uses, so the file always matches the page. Money is kept in
whole fils until the very end: Excel gets numbers in AED (fils / 100), the PDF gets the same
figures formatted as text."""
import io

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from . import safecells
from .pdf import Doc

HEAD_FILL = PatternFill("solid", fgColor="1F3A5F")
HEAD_FONT = Font(name="Arial", bold=True, color="FFFFFF")
MONEY = "#,##0.00"


def _is_money(v):
    return isinstance(v, int) and not isinstance(v, bool)


def xlsx(title, sections):
    safecells.start()
    wb = Workbook()
    wb.remove(wb.active)
    used = set()
    for name, headers, rows, money in sections:
        sheet = name[:31]
        while sheet in used:
            sheet = sheet[:29] + str(len(used))
        used.add(sheet)
        ws = wb.create_sheet(sheet)
        ws.append([safecells.text(h) for h in headers])
        for c in ws[1]:
            c.fill, c.font = HEAD_FILL, HEAD_FONT
        for r in rows:
            ws.append([v / 100 if i in money and _is_money(v) else safecells.text(v) if isinstance(v, str) else v
                       for i, v in enumerate(r)])
        for i in money:
            for row in ws.iter_rows(min_row=2, min_col=i + 1, max_col=i + 1):
                for c in row:
                    c.number_format = MONEY
        for i, h in enumerate(headers, 1):
            ws.column_dimensions[ws.cell(1, i).column_letter].width = max(12, min(60, len(str(h)) + 4))
        ws.freeze_panes = "A2"
    if not wb.sheetnames:
        wb.create_sheet("Empty")
    wb.properties.title = title[:200]
    safecells.clean_workbook(wb)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def pdf(title, sections, fmt):
    d = Doc(title)
    d.heading(title)
    for name, headers, rows, money in sections:
        d.heading(name, 12)
        if not rows:
            d.line("None.")
            continue
        n = len(headers)
        width = 515
        widths = [width / n] * n
        if n == 1:
            for r in rows:                     # notes: wrap long text over several lines
                text = str(r[0])
                while text:
                    d.line(text[:105], 9)
                    text = text[105:]
            continue
        d.table(headers, [[fmt(v) if i in money and _is_money(v) else ("" if v is None else v) for i, v in enumerate(r)]
                          for r in rows], widths, right=tuple(money))
    return d.build()
