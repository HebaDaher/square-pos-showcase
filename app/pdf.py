"""A very small PDF writer for plain report tables: A4 pages, the built-in Helvetica font,
no images. It avoids adding a new library to the website. Text outside Latin-1 is shown
as '?' (Helvetica can't draw it)."""

W, H = 595, 842                      # A4 in points
MARGIN = 40
LINE = 14


def _esc(s):
    s = str(s).encode("latin-1", "replace").decode("latin-1")
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _width(text, size):
    return len(str(text)) * size * 0.5          # rough Helvetica average, good enough for right-aligning numbers


class Doc:
    def __init__(self, title):
        self.title = title
        self.pages = []
        self._new_page()

    def _new_page(self):
        self.ops = []
        self.pages.append(self.ops)
        self.y = H - MARGIN

    def _need(self, lines=1):
        if self.y - lines * LINE < MARGIN:
            self._new_page()

    def text(self, x, s, size=10, bold=False):
        font = "F2" if bold else "F1"
        self.ops.append(f"BT /{font} {size} Tf {x:.1f} {self.y:.1f} Td ({_esc(s)}) Tj ET")

    def heading(self, s, size=14):
        self._need(2)
        self.y -= 6
        self.text(MARGIN, s, size, bold=True)
        self.y -= LINE + 4

    def line(self, s, size=10):
        self._need()
        self.text(MARGIN, s, size)
        self.y -= LINE

    def table(self, headers, rows, widths, right=()):
        """widths: column widths in points; right: indexes of right-aligned (money) columns."""
        def row(vals, bold=False):
            self._need()
            x = MARGIN
            for i, (v, w) in enumerate(zip(vals, widths)):
                v = str(v if v is not None else "")
                max_chars = max(3, int(w / 4.6))
                if len(v) > max_chars:
                    v = v[:max_chars - 2] + ".."
                xx = x + w - _width(v, 9) - 4 if i in right else x
                self.text(xx, v, 9, bold)
                x += w
            self.y -= LINE
        row(headers, bold=True)
        for r in rows:
            row(r)
        self.y -= 6

    def build(self):
        objs = []
        def add(body):
            objs.append(body)
            return len(objs)
        f1 = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        f2 = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
        pages_id = add(None)
        kids = []
        for n, ops in enumerate(self.pages, 1):
            foot = f"BT /F1 8 Tf {MARGIN} 20 Td ({_esc(self.title)} - page {n} of {len(self.pages)}) Tj ET"
            stream = "\n".join(ops + [foot]).encode("latin-1", "replace")
            c = add(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
            kids.append(add(f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {W} {H}] "
                            f"/Resources << /Font << /F1 {f1} 0 R /F2 {f2} 0 R >> >> /Contents {c} 0 R >>"))
        objs[pages_id - 1] = f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>"
        info = add(f"<< /Title ({_esc(self.title)}) /Producer (pos.example.com) >>")
        cat = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>")
        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = []
        for i, body in enumerate(objs, 1):
            offsets.append(len(out))
            body = body if isinstance(body, bytes) else body.encode("latin-1", "replace")
            out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
        xref = len(out)
        out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
        out += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
        out += f"trailer\n<< /Size {len(objs) + 1} /Root {cat} 0 R /Info {info} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
        return bytes(out)


def expense_report(rep, fmt):
    cur = rep["currency"]
    d = Doc(f"Expenses {rep['from']} to {rep['to']}")
    d.heading(f"Approved expenses {rep['from']} to {rep['to']}")
    d.line(f"Total: {cur} {fmt(rep['total'])}   ({rep['count']} expenses, VAT {cur} {fmt(rep['vat'])})")
    d.line(f"Previous period {rep['previous_from']} to {rep['previous_to']}: {cur} {fmt(rep['previous'])}")
    if rep["adjustments"]:
        d.line(f"Includes adjustments to closed months: {cur} {fmt(rep['adjustment_total'])}")
    d.heading("By branch", 12)
    d.table(["Company", "Branch", f"Approved ({cur})"], [[k[0], k[1], fmt(v)] for k, v in sorted(rep["by_branch"].items())],
            [200, 200, 115], right=(2,))
    d.heading("By company", 12)
    d.table(["Company", f"Approved ({cur})"], [[k, fmt(v)] for k, v in sorted(rep["by_company"].items())], [400, 115], right=(1,))
    d.heading(f"By {rep['group']}", 12)
    d.table(["Period", f"Approved ({cur})"], [[k, fmt(v)] for k, v in rep["by_period"].items()], [400, 115], right=(1,))
    d.heading("By category", 12)
    d.table(["Category", f"Approved ({cur})"], [[k, fmt(v)] for k, v in sorted(rep["by_category"].items())], [400, 115], right=(1,))
    d.heading("Transactions", 12)
    d.table(["Reference", "Date", "Branch", "Supplier", "Invoice", "Share"],
            [[r["ref"], r["expense_date"], r["branch_name"], r["supplier"], fmt(r["invoice_fils"]) if r["invoice_fils"] is not None else "shared", fmt(r["amount_fils"])]
             for r in rep["rows"]]
            + [[j["ref"], j["adj_date"], j["branch_name"], "Adjustment: " + j["reason"], "", fmt(j["amount_fils"])]
               for j in rep["adjustments"]],
            [80, 65, 100, 140, 65, 65], right=(4, 5))
    return d.build()
