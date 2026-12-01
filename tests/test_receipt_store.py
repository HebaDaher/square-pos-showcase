"""Receipts in a private bucket through the S3 API: Backblaze B2 (the live choice) and Amazon S3,
with fakes so tests never touch the internet; the bucket safety
check, short-lived links only after the permission check, and a restore check that a database
copy and the receipt files belong together."""
import base64
import hashlib
from urllib.parse import parse_qs, urlparse

import pytest

from app import backup, config, receipts, restore_check
from app import expenses as ex
from tests.conftest import csrf
from tests.test_expenses import PDF, decide, group, last, member, on, post_expense  # noqa: F401 (fixtures)


class FakeS3:
    """Only what the receipt store uses; keeps every version, like a versioned bucket."""
    def __init__(self, blocked=True, encrypted=True, versioning="Enabled"):
        self.objects = {}            # key -> [(version, body, meta)]
        self.blocked, self.encrypted, self.versioning = blocked, encrypted, versioning
        self.puts = []

    def get_public_access_block(self, Bucket):
        return {"PublicAccessBlockConfiguration": {k: self.blocked for k in (
            "BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")}}

    def get_bucket_encryption(self, Bucket):
        if not self.encrypted:
            raise RuntimeError("ServerSideEncryptionConfigurationNotFoundError")
        return {"ServerSideEncryptionConfiguration": {"Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}}

    def get_bucket_versioning(self, Bucket):
        return {"Status": self.versioning} if self.versioning else {}

    def put_object(self, Bucket, Key, Body, ContentType, ChecksumSHA256=None, **kw):
        if ChecksumSHA256:
            assert base64.b64encode(hashlib.sha256(Body).digest()).decode() == ChecksumSHA256
        ChecksumSHA256 = ChecksumSHA256 or base64.b64encode(hashlib.sha256(Body).digest()).decode()
        self.puts.append(dict(kw, Key=Key, ContentType=ContentType))
        vs = self.objects.setdefault(Key, [])
        v = f"v{len(vs) + 1}"
        vs.append((v, Body, ChecksumSHA256))
        return {"VersionId": v}

    def _find(self, Key, VersionId=None):
        for v, body, chk in reversed(self.objects.get(Key, [])):
            if VersionId in (None, v):
                return body, chk
        raise KeyError(Key)

    def get_object(self, Bucket, Key, VersionId=None):
        import io
        return {"Body": io.BytesIO(self._find(Key, VersionId)[0])}

    def head_object(self, Bucket, Key, VersionId=None, ChecksumMode=None):
        return {"ChecksumSHA256": self._find(Key, VersionId)[1]}

    def generate_presigned_url(self, op, Params, ExpiresIn):
        q = "&".join(f"{k}={v}" for k, v in Params.items() if k not in ("Bucket", "Key"))
        return f"https://{Params['Bucket']}.s3.example/{Params['Key']}?{q}&X-Amz-Expires={ExpiresIn}"


@pytest.fixture
def s3(group, monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(config, "RECEIPT_STORE", "s3")
    receipts.S3Store._checked.clear()
    receipts.use_store(receipts.S3Store("example-receipts", client=fake))
    yield fake
    receipts.use_store(None)
    receipts.S3Store._checked.clear()


def test_receipts_go_to_the_private_bucket_and_open_by_short_link(group, s3):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    other = member(G, "b@example.com", "manager", "B")
    post_expense(mgr, G, "A")
    e = last(G)
    r = ex.receipts_of(e["id"])[0]
    assert r["store_name"] == "s3" and r["store_version"] == "v1"
    assert r["store_key"] == f"receipts/{G['ws']}/{r['sha256'][:2]}/{r['sha256']}"       # object key kept with the expense
    assert s3.puts[0]["ServerSideEncryption"] == "AES256" and s3.puts[0]["ContentType"] == "application/pdf"
    # someone without the branch gets no link at all
    resp = other.get(f"/expenses/{e['id']}/receipt/{r['id']}")
    assert resp.status_code == 403 and "Location" not in resp.headers
    # the submitter gets a one-minute link to that exact version
    resp = mgr.get(f"/expenses/{e['id']}/receipt/{r['id']}")
    assert resp.status_code == 303 and resp.headers["Cache-Control"] == "no-store"
    q = parse_qs(urlparse(resp.headers["Location"]).query)
    assert q["X-Amz-Expires"] == ["60"] and q["VersionId"] == ["v1"] and q["ResponseContentType"] == ["application/pdf"]
    assert "receipt_opened" in [h["action"] for h in ex.history(e["id"])]
    assert receipts.load(r["store_key"], r["sha256"], r["store_version"], "s3").startswith(PDF)


def test_unsafe_bucket_is_refused(group, s3):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    from app import mailer
    for setting in ({"blocked": False}, {"encrypted": False}, {"versioning": "Suspended"}):
        receipts.S3Store._checked.clear()
        receipts.use_store(receipts.S3Store("example-receipts", client=FakeS3(**setting)))
        r = post_expense(mgr, G, "A")
        assert r.status_code == 400 and b"not set up safely" in r.data, setting
    assert last(G) is None
    assert any("Receipt storage is not safe" in s for to, s, t in mailer.OUTBOX)


def test_real_aws_library_makes_a_short_signed_link_without_network(monkeypatch):
    """The real boto3 signer (no request is sent): the link expires after 60 s and names the version."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLEEXAMPLE00")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "example-secret-not-real-0000000000000000")
    st = receipts.S3Store("example-receipts", region="me-central-1")
    url = st.link("receipts/1/ab/abc", "3HL4kqtJlcpXroDTDmJ", "EXP-2026-00001-v1-invoice.pdf", "application/pdf")
    u = urlparse(url)
    q = parse_qs(u.query)
    assert u.scheme == "https" and u.netloc == "example-receipts.s3.me-central-1.amazonaws.com"
    assert q["X-Amz-Expires"] == ["60"] and q["versionId"] == ["3HL4kqtJlcpXroDTDmJ"]
    assert q["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"] and "X-Amz-Signature" in q


def test_live_site_never_keeps_receipts_on_its_own_disk(group, monkeypatch):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "https://pos.example.com")
    with pytest.raises(receipts.ReceiptError, match="not set up for the live site"):
        receipts.save(PDF)
    monkeypatch.setattr(config, "RECEIPT_ALLOW_LOCAL", True)
    assert receipts.save(PDF)["store"] == "local"


def test_restore_check_matches_database_copy_and_bucket(group, s3, tmp_path):
    """Restore: the backed-up database copy and the bucket together give back the expense, its
    approval history, its branch shares and a receipt that opens unchanged."""
    G = group
    acc = member(G, "accountant@example.com", "accountant", "AB")
    post_expense(G["owner"], G, "AB", amount="100.01")
    e = last(G)
    decide(acc, e["id"], "approve")
    copy = tmp_path / "restored.db"
    copy.write_bytes(backup._snapshot())
    res = restore_check.check(copy, G['ws'])
    assert res["ok"] and res["receipts"] >= 1 and res["history_ok"] and not res["shares_bad"]
    assert res["approved_total_fils"] >= 10001
    # a receipt missing from the bucket (e.g. a wrong bucket after restore) is reported
    key = ex.receipts_of(e["id"])[0]["store_key"]
    saved = s3.objects.pop(key)
    res = restore_check.check(copy, G['ws'])
    assert not res["ok"] and any(e["ref"] in x for x in res["receipts_bad"])
    s3.objects[key] = saved


def test_launch_checklist_on_setup_page(group, s3):
    page = group["owner"].get("/expenses/setup").get_data(as_text=True)
    assert "Before going live" in page and "persistent disk" in page and "private bucket" in page


class FakeB2(FakeS3):
    """Backblaze B2's S3 API: privacy shown by the bucket ACL, no public-access-block call."""
    def __init__(self, public=False, **kw):
        super().__init__(**kw)
        self.public = public

    def get_public_access_block(self, Bucket):
        raise NotImplementedError("not supported by B2")

    def get_bucket_acl(self, Bucket):
        grants = [{"Grantee": {"Type": "CanonicalUser", "ID": "owner"}, "Permission": "FULL_CONTROL"}]
        if self.public:
            grants.append({"Grantee": {"Type": "Group", "URI": "http://acs.amazonaws.com/groups/global/AllUsers"},
                           "Permission": "READ"})
        return {"Grants": grants}


@pytest.fixture
def b2(group, monkeypatch):
    fake = FakeB2()
    monkeypatch.setattr(config, "RECEIPT_STORE", "s3")
    receipts.S3Store._checked.clear()
    receipts.use_store(receipts.S3Store("example-receipts", client=fake, provider="b2"))
    yield fake
    receipts.use_store(None)
    receipts.S3Store._checked.clear()


def test_backblaze_b2_store(group, b2, tmp_path):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    other = member(G, "b@example.com", "manager", "B")
    post_expense(mgr, G, "A")
    e = last(G)
    r = ex.receipts_of(e["id"])[0]
    assert r["store_name"] == "s3" and r["store_version"] == "v1" and r["store_key"].endswith(r["sha256"])
    put = b2.puts[0]
    assert "ServerSideEncryption" not in put and put["Metadata"] == {"sha256": r["sha256"]}   # bucket default encryption
    assert other.get(f"/expenses/{e['id']}/receipt/{r['id']}").status_code == 403
    resp = mgr.get(f"/expenses/{e['id']}/receipt/{r['id']}")
    q = parse_qs(urlparse(resp.headers["Location"]).query)
    assert resp.status_code == 303 and q["X-Amz-Expires"] == ["60"] and q["VersionId"] == ["v1"]
    assert "ResponseContentType" not in q
    copy = tmp_path / "restored.db"
    copy.write_bytes(backup._snapshot())
    assert restore_check.check(copy, G["ws"])["ok"]                        # verified by downloading the file


@pytest.mark.parametrize("setting", [{"public": True}, {"encrypted": False}, {"versioning": "Suspended"}])
def test_unsafe_b2_bucket_is_refused(group, b2, setting):
    G = group
    mgr = member(G, "manager@example.com", "manager", "A")
    receipts.use_store(receipts.S3Store("example-receipts", client=FakeB2(**setting), provider="b2"))
    r = post_expense(mgr, G, "A")
    assert r.status_code == 400 and b"not set up safely" in r.data


def test_real_library_signs_a_backblaze_link_without_network(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "003example0000000000000001")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "K003exampleexampleexampleexample00")
    st = receipts.S3Store("example-receipts", region="eu-central-003", endpoint="https://s3.eu-central-003.backblazeb2.com")
    assert st.provider == "b2"
    u = urlparse(st.link("receipts/1/ab/abc", "4_z27c88f1d182b150646ff0b16_f1004ba650fe24e6b_d20221118_m210554_c004",
                         "x.pdf", "application/pdf"))
    q = parse_qs(u.query)
    assert u.netloc == "example-receipts.s3.eu-central-003.backblazeb2.com"
    assert q["X-Amz-Expires"] == ["60"] and q["versionId"][0].startswith("4_z27c") and "X-Amz-Signature" in q
    with pytest.raises(receipts.ReceiptError):
        receipts.S3Store("b", endpoint="http://s3.eu-central-003.backblazeb2.com")       # https only


def test_verify_falls_back_to_the_file_when_no_checksum_is_reported(s3):
    """A bucket that doesn't report the stored checksum is still checked, by comparing the file itself."""
    st = receipts.store("s3")
    key, version = st.put(PDF, 1)
    sha = receipts.fingerprint(PDF)
    s3.head_object = lambda **kw: {}
    assert st.verify(key, version, sha)
    assert not st.verify(key, version, receipts.fingerprint(b"something else"))
