"""Protection against spreadsheet formula injection (OWASP "CSV/Formula Injection").

Shop names, account names and payment names come from users and from Square. If one starts
with = + - @ (or a tab / carriage return), Excel could treat it as a formula. Such text is
written with a leading apostrophe, so Excel shows it as plain text. Formulas this app writes
itself are registered as trusted and left alone."""
import threading

DANGEROUS = ("=", "+", "-", "@", "\t", "\r", "＝", "＋", "－", "＠")
_local = threading.local()


def text(v):
    """Safe version of one text value (also used for the HTML table Excel imports)."""
    if isinstance(v, str) and v.startswith(DANGEROUS):
        return "'" + v
    return v


def start():
    _local.trusted = set()


def formula(f):
    """Mark a formula this app wrote itself, so it is kept."""
    if not hasattr(_local, "trusted"):
        _local.trusted = set()
    _local.trusted.add(f)
    return f


def clean_workbook(wb):
    trusted = getattr(_local, "trusted", set())
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for c in row:
                v = c.value
                if isinstance(v, str) and v.startswith(DANGEROUS) and v not in trusted:
                    c.value = "'" + v
                    c.data_type = "s"
    _local.trusted = set()
