"""App configuration. Every secret comes from environment variables, which your
hosting platform fills from its secrets manager. Nothing secret is hard-coded."""
import os
from pathlib import Path

SQUARE_ENVIRONMENT = os.environ.get("SQUARE_ENVIRONMENT", "sandbox").strip().lower()

_BASES = {
    "production": "https://connect.squareup.com",
    "sandbox": "https://connect.squareupsandbox.com",
}
# SQUARE_BASE_URL is only for automated tests against the simulated Square server.
SQUARE_BASE_URL = os.environ.get("SQUARE_BASE_URL") or _BASES.get(SQUARE_ENVIRONMENT, _BASES["sandbox"])

# Latest Square API version at build time (Oct 2026). Pinning it keeps responses stable.
SQUARE_API_VERSION = os.environ.get("SQUARE_API_VERSION", "2026-09-16")

SQUARE_APPLICATION_ID = os.environ.get("SQUARE_APPLICATION_ID", "")
SQUARE_APPLICATION_SECRET = os.environ.get("SQUARE_APPLICATION_SECRET", "")

# Read-only permissions: business name + locations, and payments + refunds.
SQUARE_SCOPES = ["MERCHANT_PROFILE_READ", "PAYMENTS_READ"]

TOKEN_ENCRYPTION_KEY = os.environ.get("TOKEN_ENCRYPTION_KEY", "")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")      # no longer used: everyone signs in with email + password
SESSION_SECRET = os.environ.get("SESSION_SECRET", "")
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://localhost:8080").rstrip("/")

DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parent.parent / "data"))
DB_PATH = DATA_DIR / "sales.db"
WORKBOOK_DIR = DATA_DIR / "workbooks"
WORKBOOK_NAME = "Square Point of Sale (POS)"
WORKBOOK_LATEST = WORKBOOK_DIR / f"{WORKBOOK_NAME}.xlsx"
WORKBOOK_ARCHIVE_KEEP = int(os.environ.get("WORKBOOK_ARCHIVE_KEEP", "30"))

# The website owner's email. When this person signs up, the Square accounts and settings
# that existed before sign-up was added become theirs.
OWNER_EMAIL = os.environ.get("OWNER_EMAIL", "").strip().lower()

# Email (confirm email, reset password) through Resend.
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
RESEND_API_URL = os.environ.get("RESEND_API_URL", "https://api.resend.com/emails")
MAIL_FROM = os.environ.get("MAIL_FROM", "")             # e.g. "Square POS <no-reply@pos.example.com>"
MAIL_DEV = os.environ.get("MAIL_DEV", "0") == "1"      # tests / local: keep emails instead of sending

# OneDrive (Microsoft). Optional: without these, the OneDrive option is hidden.
MS_CLIENT_ID = os.environ.get("MS_CLIENT_ID", "")
MS_CLIENT_SECRET = os.environ.get("MS_CLIENT_SECRET", "")
MS_AUTH_BASE = os.environ.get("MS_AUTH_BASE", "https://login.microsoftonline.com/common/oauth2/v2.0").rstrip("/")
MS_GRAPH_BASE = os.environ.get("MS_GRAPH_BASE", "https://graph.microsoft.com/v1.0").rstrip("/")
ONEDRIVE_MIN_GAP_MINUTES = int(os.environ.get("ONEDRIVE_MIN_GAP_MINUTES", "5"))


def onedrive_configured():
    return bool(MS_CLIENT_ID and MS_CLIENT_SECRET)


# How long a login lasts: ends after this many minutes without using the website, and in any
# case after this many hours (then log in again).
SESSION_IDLE_MINUTES = int(os.environ.get("SESSION_IDLE_MINUTES", "120"))
SESSION_MAX_HOURS = int(os.environ.get("SESSION_MAX_HOURS", "12"))

# Expense management. Off until storage, backup and restore of receipts are verified on the
# live host, so merging this code changes nothing for current users until it is switched on.
EXPENSES_ENABLED = os.environ.get("EXPENSES_ENABLED", "0") == "1"
# Where receipt files are kept. "local" = a folder next to the database (development and tests).
# Render's disk is wiped on restart, so production needs a persistent store before going live.
RECEIPT_STORE = os.environ.get("RECEIPT_STORE", "local").strip().lower()
RECEIPT_DIR = Path(os.environ.get("RECEIPT_DIR", DATA_DIR / "receipts"))
RECEIPT_S3_BUCKET = os.environ.get("RECEIPT_S3_BUCKET", "")          # private bucket (RECEIPT_STORE=s3)
RECEIPT_S3_REGION = os.environ.get("RECEIPT_S3_REGION", "")          # B2: e.g. eu-central-003 · AWS: e.g. me-central-1
RECEIPT_S3_ENDPOINT = os.environ.get("RECEIPT_S3_ENDPOINT", "")      # B2: https://s3.<region>.backblazeb2.com (empty = AWS)
RECEIPT_S3_KMS_KEY = os.environ.get("RECEIPT_S3_KMS_KEY", "")        # optional: own KMS key instead of S3-managed keys
RECEIPT_LINK_SECONDS = int(os.environ.get("RECEIPT_LINK_SECONDS", "60"))   # how long a receipt link works
# AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY are read by the S3 library itself (Render secrets).
# For Backblaze B2 they are the application key's keyID and applicationKey.
# Set to 1 on the live host only once DATA_DIR is on a persistent disk (Render disk mounted there).
DATA_DIR_PERSISTENT = os.environ.get("DATA_DIR_PERSISTENT", "0") == "1"
RECEIPT_ALLOW_LOCAL = os.environ.get("RECEIPT_ALLOW_LOCAL", "0") == "1"   # only with a persistent disk
RECEIPT_MAX_BYTES = int(os.environ.get("RECEIPT_MAX_BYTES", str(10 * 1024 * 1024)))
EXPENSE_CURRENCY = os.environ.get("EXPENSE_CURRENCY", "AED")
VAT_RATE_BP = int(os.environ.get("VAT_RATE_BP", "500"))          # 5.00% UAE standard rate (assumption, changeable)

# Set to "0" in tests so the background scheduler thread does not start.
ENABLE_SCHEDULER = os.environ.get("ENABLE_SCHEDULER", "1") == "1"


def missing_settings():
    """Names of required secrets that are not set — shown on the setup screen."""
    required = {
        "SQUARE_APPLICATION_ID": SQUARE_APPLICATION_ID,
        "SQUARE_APPLICATION_SECRET": SQUARE_APPLICATION_SECRET,
        "TOKEN_ENCRYPTION_KEY": TOKEN_ENCRYPTION_KEY,
        "SESSION_SECRET": SESSION_SECRET,
    }
    if not MAIL_DEV:
        required["RESEND_API_KEY"] = RESEND_API_KEY
        required["MAIL_FROM"] = MAIL_FROM
    return [k for k, v in required.items() if not v]
