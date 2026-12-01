"""Receipt and invoice files.

Files are kept behind a small interface (put / get / exists) so the place they live can be
chosen later without touching the expense code. Each file is stored under the SHA-256 of
its content, and that fingerprint is also saved with the expense, so a file that was changed
or damaged is noticed when it is opened.

Stores:
- "local": a folder next to the database. For development and tests only (Render's own disk
  is wiped on restart).
- "s3": a private bucket reached through the S3 API: Backblaze B2 (the live choice, set
  RECEIPT_S3_ENDPOINT to its address) or Amazon S3. The bucket must be private and encrypted
  and keep old versions (B2 always does; on AWS public access must be blocked and versioning on); the website checks this and refuses to store receipts
  in a bucket that isn't set up that way. Each file's object key and version id are saved with
  the expense. Opening a receipt checks the person's role and branches first (app/expenses.py),
  then sends them to a link that works for RECEIPT_LINK_SECONDS (60 by default) and only for
  that exact version of the file."""
import base64
import hashlib
import logging
import os
import tempfile
import threading
import time
from pathlib import Path

from . import config

# What may be uploaded: (mime type, extension, how the file starts)
KINDS = [
    ("application/pdf", "pdf", lambda b: b.startswith(b"%PDF-")),
    ("image/jpeg", "jpg", lambda b: b[:3] == b"\xff\xd8\xff"),
    ("image/png", "png", lambda b: b.startswith(b"\x89PNG\r\n\x1a\n")),
    ("image/webp", "webp", lambda b: b[:4] == b"RIFF" and b[8:12] == b"WEBP"),
    ("image/heic", "heic", lambda b: b[4:8] == b"ftyp" and b[8:12] in (b"heic", b"heix", b"mif1", b"msf1", b"hevc")),
]


class ReceiptError(Exception):
    pass


def sniff(data):
    """(mime, extension) from the file's first bytes; the browser's claim is not trusted."""
    for mime, ext, test in KINDS:
        if test(data[:16]):
            return mime, ext
    return None


def check(data):
    if not data:
        raise ReceiptError("The receipt file is empty.")
    if len(data) > config.RECEIPT_MAX_BYTES:
        raise ReceiptError(f"The receipt is too large (the limit is {config.RECEIPT_MAX_BYTES // (1024 * 1024)} MB).")
    kind = sniff(data)
    if not kind:
        raise ReceiptError("Upload a PDF or a photo (JPG, PNG, WEBP or HEIC).")
    return kind


def fingerprint(data):
    return hashlib.sha256(data).hexdigest()


log = logging.getLogger("receipts")


class LocalStore:
    name = "local"
    links = False                            # files are sent by the website itself

    def __init__(self, root):
        self.root = Path(root)

    def _path(self, key):
        if len(key) != 64 or any(ch not in "0123456789abcdef" for ch in key):
            raise ReceiptError("Bad receipt key.")
        return self.root / key[:2] / key

    def put(self, data, ws=None):
        key = fingerprint(data)
        p = self._path(key)
        if p.exists():
            return key, None
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        return key, None

    def get(self, key, version=None):
        p = self._path(key)
        return p.read_bytes() if p.exists() else None

    def verify(self, key, version, sha256):
        data = self.get(key)
        return data is not None and fingerprint(data) == sha256


class S3Store:
    """A private, encrypted, versioned S3 bucket. `client` is a boto3 S3 client (tests pass a fake)."""
    name = "s3"
    links = True
    _checked = {}                            # bucket -> (time, problems): the setup is re-checked every 10 minutes
    _lock = threading.Lock()

    def __init__(self, bucket, client=None, region=None, endpoint=None, provider=None):
        if not bucket:
            raise ReceiptError("RECEIPT_S3_BUCKET is not set.")
        self.bucket = bucket
        endpoint = (endpoint or "").rstrip("/")
        if endpoint and not endpoint.startswith("https://"):
            raise ReceiptError("RECEIPT_S3_ENDPOINT must start with https://")
        # "b2" = Backblaze B2 (always keeps old versions; privacy shown by the bucket ACL), "aws" = Amazon S3
        self.provider = provider or ("b2" if "backblazeb2.com" in endpoint else "aws")
        if client is None:
            import boto3
            from botocore.config import Config
            opts = dict(signature_version="s3v4", s3={"addressing_style": "virtual"},
                        retries={"max_attempts": 4, "mode": "standard"})
            if self.provider != "aws":
                # only send the checksums a request needs (other S3-compatible services may refuse extras)
                opts.update(request_checksum_calculation="when_required", response_checksum_validation="when_required")
            # AWS: the regional address, because the UAE region (me-central-1) is an opt-in region that
            # the global s3.amazonaws.com address does not serve
            url = endpoint or (f"https://s3.{region}.amazonaws.com" if region else None)
            client = boto3.client("s3", region_name=region or None, endpoint_url=url, config=Config(**opts))
        self.s3 = client

    @staticmethod
    def key_for(ws, sha):
        return f"receipts/{int(ws or 0)}/{sha[:2]}/{sha}"

    def problems(self):
        """What is wrong with the bucket's protection (empty list = private, default encryption
        on, old versions kept)."""
        if self.provider == "b2":
            return self._b2_problems()
        out = []
        try:
            pab = self.s3.get_public_access_block(Bucket=self.bucket)["PublicAccessBlockConfiguration"]
            if not all(pab.get(k) for k in ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")):
                out.append("public access is not fully blocked")
        except Exception as e:
            out.append(f"public access block could not be read ({type(e).__name__})")
        try:
            rules = self.s3.get_bucket_encryption(Bucket=self.bucket)["ServerSideEncryptionConfiguration"]["Rules"]
            if not rules:
                out.append("default encryption is off")
        except Exception as e:
            out.append(f"default encryption could not be read ({type(e).__name__})")
        try:
            if self.s3.get_bucket_versioning(Bucket=self.bucket).get("Status") != "Enabled":
                out.append("versioning is not enabled")
        except Exception as e:
            out.append(f"versioning could not be read ({type(e).__name__})")
        return out

    def _b2_problems(self):
        out = []
        try:
            acl = self.s3.get_bucket_acl(Bucket=self.bucket)
            public = any("AllUsers" in (gr.get("Grantee", {}).get("URI") or "") for gr in acl.get("Grants", []))
            if public:
                out.append("the bucket is public (it must be private)")
        except Exception as e:
            out.append(f"bucket privacy could not be read ({type(e).__name__})")
        try:
            rules = self.s3.get_bucket_encryption(Bucket=self.bucket)["ServerSideEncryptionConfiguration"]["Rules"]
            if not rules:
                out.append("default encryption is off")
        except Exception as e:
            out.append(f"default encryption is off or could not be read ({type(e).__name__})")
        # B2 buckets always keep older versions of a file ("always versioned by default"); a status
        # other than Enabled would mean that changed, so it is checked when B2 reports one.
        try:
            st = self.s3.get_bucket_versioning(Bucket=self.bucket).get("Status")
            if st and st != "Enabled":
                out.append("versioning is not enabled")
        except Exception:
            pass
        return out

    def _ready(self):
        with self._lock:
            t, probs = self._checked.get(self.bucket, (0, None))
            if probs is None or time.time() - t > 600 or probs:
                probs = self.problems()
                self._checked[self.bucket] = (time.time(), probs)
        if probs:
            log.error("Receipt bucket is not safe to use: %s", "; ".join(probs))
            from . import alerts
            alerts.notify_owner(None, "receipt-store", "Receipt storage is not safe",
                                "Receipts were refused because the S3 bucket is not set up safely: " + "; ".join(probs) + ".")
            raise ReceiptError("Receipts can't be stored right now (the storage is not set up safely). "
                               "The owner has been told.")

    def put(self, data, ws=None):
        self._ready()
        sha = fingerprint(data)
        key = self.key_for(ws, sha)
        if self.provider == "b2":
            # encrypted by the bucket's default encryption (checked above); B2 checks uploads with SHA-1
            extra = {"Metadata": {"sha256": sha}}
        elif config.RECEIPT_S3_KMS_KEY:
            extra = {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": config.RECEIPT_S3_KMS_KEY,
                     "ChecksumSHA256": base64.b64encode(bytes.fromhex(sha)).decode()}
        else:
            extra = {"ServerSideEncryption": "AES256", "ChecksumSHA256": base64.b64encode(bytes.fromhex(sha)).decode()}
        try:
            r = self.s3.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=sniff(data)[0], **extra)
        except Exception as e:
            log.error("Receipt upload failed: %s", type(e).__name__)
            raise ReceiptError("The receipt could not be uploaded. Please try again.") from e
        return key, r.get("VersionId")

    def get(self, key, version=None):
        try:
            args = {"Bucket": self.bucket, "Key": key, **({"VersionId": version} if version else {})}
            return self.s3.get_object(**args)["Body"].read()
        except Exception:
            return None

    def link(self, key, version, filename, mime, seconds=None):
        params = {"Bucket": self.bucket, "Key": key}
        if self.provider == "aws":           # B2 serves the type saved at upload
            params.update(ResponseContentType=mime, ResponseContentDisposition=f'inline; filename="{filename}"',
                          ResponseCacheControl="no-store")
        if version:
            params["VersionId"] = version
        return self.s3.generate_presigned_url("get_object", Params=params,
                                              ExpiresIn=int(seconds or config.RECEIPT_LINK_SECONDS))

    def verify(self, key, version, sha256):
        """The stored object exists (that exact version) and its SHA-256 matches what was saved."""
        if self.provider == "b2":            # download it and compare the fingerprint
            data = self.get(key, version)
            return data is not None and fingerprint(data) == sha256
        try:
            args = {"Bucket": self.bucket, "Key": key, "ChecksumMode": "ENABLED", **({"VersionId": version} if version else {})}
            h = self.s3.head_object(**args)
        except Exception:
            return False
        if h.get("ChecksumSHA256"):
            return h["ChecksumSHA256"] == base64.b64encode(bytes.fromhex(sha256)).decode()
        # no stored checksum reported (older object, or a service that doesn't keep one): compare the file
        data = self.get(key, version)
        return data is not None and fingerprint(data) == sha256


_s3 = {}


def store(name=None):
    name = name or config.RECEIPT_STORE
    if name == "local":
        return LocalStore(config.RECEIPT_DIR)
    if name == "s3":
        if "store" not in _s3:
            _s3["store"] = S3Store(config.RECEIPT_S3_BUCKET, region=config.RECEIPT_S3_REGION,
                                   endpoint=config.RECEIPT_S3_ENDPOINT)
        return _s3["store"]
    raise ReceiptError(f"Receipt store '{name}' is not set up.")


def use_store(s):
    """Tests: replace the S3 store (e.g. with a fake client). None = back to normal."""
    if s is None:
        _s3.pop("store", None)
    else:
        _s3["store"] = s


def save(data, ws=None):
    """Checks and stores a file. Returns dict(key, version, store, sha256, mime, ext, size)."""
    mime, ext = check(data)
    st = store()
    if st.name == "local" and config.PUBLIC_BASE_URL.startswith("https://") and not config.RECEIPT_ALLOW_LOCAL:
        # the live site's own disk is wiped on restart: never keep real receipts there
        raise ReceiptError("Receipt storage is not set up for the live site yet.")
    key, version = st.put(data, ws)
    return {"key": key, "version": version, "store": st.name, "sha256": fingerprint(data), "mime": mime, "ext": ext,
            "size": len(data)}


def load(key, sha256, version=None, store_name=None):
    """The file's bytes, or None if missing or changed since upload."""
    data = store(store_name).get(key, version)
    if data is None or fingerprint(data) != sha256:
        return None
    return data


def verify_all(rows):
    """Restore check: [(receipt row, ok)] for every receipt row given."""
    return [(r, store(r["store_name"] or "local").verify(r["store_key"], r["store_version"], r["sha256"])) for r in rows]
