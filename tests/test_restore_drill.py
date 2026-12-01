"""Restore drill against a real S3-protocol test server (moto_server), with the real boto3 library:
enter -> return -> resubmit -> approve with a receipt; back up (encrypted); wipe the database;
restore it; the receipt opens through its signed link unchanged, totals match, restore check OK.
Skipped unless MOTO_URL is set, so the normal suite never needs the network."""
import os, sys, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import boto3, pytest
from app import backup, config, db, receipts, restore_check
from app import expenses as ex
from tests.conftest import csrf
from tests.test_expenses import PDF, decide, group, last, member, on, post_expense, form  # noqa

EP = os.environ.get("MOTO_URL")
pytestmark = pytest.mark.skipif(not EP, reason="needs an S3-protocol test server: MOTO_URL=http://127.0.0.1:5055 (moto_server)")

def client():
    return boto3.client("s3", region_name="us-east-1", endpoint_url=EP,
                        aws_access_key_id="testing", aws_secret_access_key="testing")

@pytest.fixture(params=["aws", "b2"])
def bucket(request, group, monkeypatch):
    c = client(); name = f"drill-{request.param}-{os.getpid()}"
    c.create_bucket(Bucket=name)
    c.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
    c.put_bucket_encryption(Bucket=name, ServerSideEncryptionConfiguration={"Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]})
    c.put_public_access_block(Bucket=name, PublicAccessBlockConfiguration={k: True for k in ("BlockPublicAcls","IgnorePublicAcls","BlockPublicPolicy","RestrictPublicBuckets")})
    monkeypatch.setattr(config, "RECEIPT_STORE", "s3")
    receipts.S3Store._checked.clear()
    receipts.use_store(receipts.S3Store(name, client=c, provider=request.param))
    yield c, name, request.param
    receipts.use_store(None)

def test_drill(group, bucket, monkeypatch):
    c, name, provider = bucket
    G = group
    mgr = member(G, "m@example.com", "manager", "AB")
    acc = member(G, "acc@example.com", "accountant", "ABC")
    photo = PDF + b" drill receipt " + provider.encode()
    assert post_expense(mgr, G, "AB", amount="315.50", receipt=photo).status_code in (302, 303)
    e = last(G)
    assert decide(acc, e["id"], "return", "Please add the invoice number").status_code in (302, 303)
    d = form(G, "AB", amount="315.50", receipt=None); d["csrf"] = csrf(mgr); d["invoice_no"] = "INV-77"
    mgr.post(f"/expenses/{e['id']}/edit", data=d, content_type="multipart/form-data")
    mgr.post(f"/expenses/{e['id']}/submit", data={"csrf": csrf(mgr)})
    assert decide(acc, e["id"], "approve").status_code in (302, 303)
    e = last(G); assert e["status"] == "approved", e["status"]
    owner_u = db.conn().execute("SELECT * FROM users WHERE id=?", (G["ws"],)).fetchone()
    before = ex.report(owner_u, "2026-01-01", "2026-12-31")
    # the bucket really keeps the object with a version id
    r = ex.receipts_of(e["id"])[0]
    assert r["store_version"] and c.head_object(Bucket=name, Key=r["store_key"])["VersionId"] == r["store_version"]
    # back up (encrypted, as the live backup does), then wipe the database
    sealed = backup.seal(__import__("gzip").compress(backup._snapshot()))
    db.conn().close(); db._local.conn = None
    for suffix in ("", "-wal", "-shm"):
        p = str(config.DB_PATH) + suffix
        if os.path.exists(p): os.remove(p)
    assert not config.DB_PATH.exists()
    monkeypatch.setattr(backup, "_repo_reachable", lambda: None)
    monkeypatch.setattr(backup, "_download", lambda n: sealed if n == backup.FILE else None)
    print(backup.restore())
    db.init()
    e2 = last(G)
    assert e2["ref"] == e["ref"] and e2["status"] == "approved"
    after = ex.report(owner_u, "2026-01-01", "2026-12-31")
    assert after["total"] == before["total"], (before["total"], after["total"])
    # open the receipt after restore: permission check -> signed link -> exact bytes from the bucket
    resp = mgr.get(f"/expenses/{e['id']}/receipt/{r['id']}")
    assert resp.status_code == 303
    body = urllib.request.urlopen(resp.headers["Location"]).read()
    assert body.startswith(photo) and receipts.fingerprint(body) == r["sha256"]
    res = restore_check.check(config.DB_PATH, G["ws"])
    assert res["ok"] and res["receipts"] >= 1, res
    print(provider, "drill OK:", e["ref"], "total", after["total"], "receipts", res["receipts"])


@pytest.mark.parametrize("provider", ["aws", "b2"])
def test_launch_selftest_against_a_real_s3_server(fresh, provider, monkeypatch):
    """python -m app.receipt_selftest, the check to run against the real test bucket before launch."""
    from app import receipt_selftest
    c = client(); name = f"selftest-{provider}-{os.getpid()}"
    c.create_bucket(Bucket=name)
    c.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
    c.put_bucket_encryption(Bucket=name, ServerSideEncryptionConfiguration={"Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]})
    c.put_public_access_block(Bucket=name, PublicAccessBlockConfiguration={k: True for k in ("BlockPublicAcls","IgnorePublicAcls","BlockPublicPolicy","RestrictPublicBuckets")})
    monkeypatch.setattr(config, "RECEIPT_STORE", "s3")
    monkeypatch.setattr(config, "EXPENSES_ENABLED", True)
    receipts.S3Store._checked.clear()
    lines = []
    try:
        assert receipt_selftest.run(receipts.S3Store(name, client=c, provider=provider), out=lines.append), "\n".join(lines)
    finally:
        receipts.use_store(None)
    assert lines[-1] == "ALL PASSED" and not any(l.startswith("FAIL") for l in lines)
