"""Excel file of an expense report. It is built from the same report the page shows
(expenses.report), so the file's totals always match the screen."""
import io

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from . import safecells

HEAD_FILL = PatternFill("solid", fgColor="1F3A5F")
HEAD_FONT = Font(name="Arial", bold=True, color="FFFFFF")
MONEY = "#,##0.00"


def _sheet(wb, title, headers, rows, money_cols=()):
    ws = wb.create_sheet(title)
    ws.append(headers)
    for c in ws[1]:
        c.fill, c.font = HEAD_FILL, HEAD_FONT
    for r in rows:
        ws.append([safecells.text(v) for v in r])
    for col in money_cols:
        for row in ws.iter_rows(min_row=2, min_col=col, max_col=col):
            for c in row:
                c.number_format = MONEY
    for i, h in enumerate(headers, 1):
        ws.column_dimensions[ws.cell(1, i).column_letter].width = max(12, min(40, len(h) + 4))
    ws.freeze_panes = "A2"
    return ws


def build(rep):
    safecells.start()
    wb = Workbook()
    wb.remove(wb.active)
    cur = rep["currency"]
    a = lambda f: f / 100
    _sheet(wb, "Summary", ["Item", "Value"], [
        ["Period", f"{rep['from']} to {rep['to']}"],
        [f"Approved expenses ({cur})", a(rep["total"])],
        [f"Previous period {rep['previous_from']} to {rep['previous_to']} ({cur})", a(rep["previous"])],
        ["Number of expenses", rep["count"]],
        [f"VAT included ({cur})", a(rep["vat"])],
        [f"Adjustments to closed months, included above ({cur})", a(rep["adjustment_total"])],
    ])
    wb["Summary"].column_dimensions["A"].width = 55
    for r in (3, 4, 6, 7):
        wb["Summary"].cell(r, 2).number_format = MONEY
    _sheet(wb, "By branch", ["Company", "Branch", f"Approved ({cur})"],
           [[k[0], k[1], a(v)] for k, v in sorted(rep["by_branch"].items())], (3,))
    _sheet(wb, "By company", ["Company", f"Approved ({cur})"],
           [[k, a(v)] for k, v in sorted(rep["by_company"].items())], (2,))
    _sheet(wb, "By period", ["Period", f"Approved ({cur})"], [[k, a(v)] for k, v in rep["by_period"].items()], (2,))
    _sheet(wb, "By category", ["Category", f"Approved ({cur})"],
           [[k, a(v)] for k, v in sorted(rep["by_category"].items())], (2,))
    _sheet(wb, "Transactions", ["Reference", "Date", "Company", "Branch", "Category", "Supplier", "Description",
                                f"Invoice total ({cur})", f"Branch share ({cur})", "Submitted by"],
           [[r["ref"], r["expense_date"], r["company_name"], r["branch_name"], r["category"], r["supplier"],
             r["description"], a(r["invoice_fils"]) if r["invoice_fils"] is not None else "shared: your branches only", a(r["amount_fils"]), r["submitted_email"]] for r in rep["rows"]]
           + [[j["ref"], j["adj_date"], j["company_name"], j["branch_name"], j["category"], "Adjustment", j["reason"], None,
               a(j["amount_fils"]), j["authorized_email"]] for j in rep["adjustments"]],
           (8, 9))
    safecells.clean_workbook(wb)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
