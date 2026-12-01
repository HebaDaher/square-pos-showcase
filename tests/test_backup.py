"""Backup to a private GitHub repo (for free hosts that wipe the disk on restart)."""
import base64
import gzip
import hashlib
import logging
import sqlite3
import threading

import pytest
from flask import Flask, jsonify, request
from werkzeug.serving import make_server

from app import backup, config
from tests.conftest import _free_port

# ---------------- simulated GitHub REST API (only what the backup uses) ----------------
gh = Flask("mock_github")
G = {"files": {}, "commits": 0, "blobs": {}, "trees": {}, "fail": {}, "calls": [], "token": "github_pat_TESTTOKEN_1234567890"}


@gh.before_request
def _auth():
    G["calls"].append((request.method, request.path))
    if request.headers.get("Authorization") != f"Bearer {G['token']}":
        return jsonify(message="Bad credentials"), 401
    for prefix, (status, n) in list(G["fail"].items()):
        if request.path.startswith(prefix) and n > 0:
            G["fail"][prefix] = (status, n - 1)
            return jsonify(message="Service unavailable"), status


@gh.get("/repos/o/data/")
@gh.get("/repos/o/data")
def repo():
    return jsonify(full_name="o/data", private=True)


@gh.get("/repos/o/data/contents/<name>")
def get_file(name):
    if name not in G["files"]:
        return jsonify(message="Not Found"), 404
    return G["files"][name]


@gh.put("/repos/o/data/contents/<name>")
def put_file(name):
    if G["files"]:
        return jsonify(message="sha wasn't supplied"), 422
    G["files"][name] = base64.b64decode(request.json["content"])
    G["commits"] += 1
    return jsonify(content={"sha": "x"}), 201


@gh.get("/repos/o/data/git/ref/heads/main")
def get_ref():
    if not G["files"]:
        return jsonify(message="Git Repository is empty."), 409
    return jsonify(object={"sha": f"c{G['commits']}"})


@gh.post("/repos/o/data/git/blobs")
def blob():
    data = base64.b64decode(request.json["content"])
    sha = hashlib.sha1(data).hexdigest()
    G["blobs"][sha] = data
    return jsonify(sha=sha), 201


@gh.post("/repos/o/data/git/trees")
def tree():
    sha = "t" + str(len(G["trees"]))
    G["trees"][sha] = {e["path"]: G["blobs"][e["sha"]] for e in request.json["tree"]}
    return jsonify(sha=sha), 201


@gh.post("/repos/o/data/git/commits")
def commit():
    assert request.json["parents"] == []                       # history is not kept -> repo stays small
    G["pending_tree"] = request.json["tree"]
    return jsonify(sha="newcommit"), 201


@gh.patch("/repos/o/data/git/refs/heads/main")
def update_ref():
    assert request.json["force"] is True
    G["files"] = dict(G["trees"][G["pending_tree"]])
    G["commits"] += 1
    return jsonify(object={"sha": "newcommit"})


PORT = _free_port()
_srv = make_server("127.0.0.1", PORT, gh, threaded=True)
threading.Thread(target=_srv.serve_forever, daemon=True).start()


@pytest.fixture
def env(tmp_path, monkeypatch):
    G.update(files={}, commits=0, blobs={}, trees={}, fail={}, calls=[])
    monkeypatch.setattr(backup, "REPO", "o/data")
    monkeypatch.setattr(backup, "TOKEN", G["token"])
    monkeypatch.setattr(backup, "API", f"http://127.0.0.1:{PORT}")
    monkeypatch.setattr(backup, "sleep", lambda s: None)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "sales.db")
    backup.state.update(status="starting", message="", last_backup=None, last_hash=None)
    backup.security.register_secret(G["token"])
    yield tmp_path
    backup.state.update(status="disabled", message="", last_backup=None, last_hash=None)


def write_rows(n):
    c = sqlite3.connect(config.DB_PATH)
    c.execute("CREATE TABLE IF NOT EXISTS payments (id TEXT PRIMARY KEY, amount INT)")
    c.executemany("INSERT OR REPLACE INTO payments VALUES (?, ?)", [(f"P{i}", i) for i in range(n)])
    c.commit(); c.close()


def rows():
    c = sqlite3.connect(config.DB_PATH)
    n = c.execute("SELECT COUNT(*), SUM(amount) FROM payments").fetchone()
    c.close()
    return n


def test_first_start_backup_and_restore_on_fresh_machine(env):
    backup.startup()
    assert backup.ready() and "no backup yet" in backup.state["message"]
    write_rows(500)
    assert backup.backup_now("test")
    assert list(G["files"]) == ["sales.db.gz"]                 # first backup into the empty repo
    write_rows(800)
    assert backup.backup_now("test")
    assert set(G["files"]) == {"sales.db.gz", "sales.prev.db.gz"}  # latest + previous only
    n = G["commits"]
    assert backup.backup_now("no change")
    assert G["commits"] == n                                   # unchanged data -> nothing uploaded
    # Render restarts on a new machine: the disk is empty
    config.DB_PATH.unlink()
    backup.state.update(status="starting", last_hash=None)
    backup.startup()
    assert backup.ready() and "restored" in backup.state["message"]
    assert rows() == (800, sum(range(800)))


def test_github_down_at_start_never_overwrites_saved_data(env):
    backup.startup(); write_rows(300); assert backup.backup_now()
    saved = dict(G["files"])
    config.DB_PATH.unlink()
    backup.state.update(status="starting", last_hash=None)
    G["fail"] = {"/repos/o/data": (503, 100)}
    backup.startup(attempts=3)
    assert backup.state["status"] == "restore_failed" and not backup.ready()
    write_rows(1)                                              # even if something wrote locally…
    assert backup.backup_now() is False                        # …an upload is refused
    assert G["files"] == saved
    G["fail"] = {}
    assert "restored" in backup.restore()


def test_damaged_latest_copy_falls_back_to_previous(env):
    backup.startup(); write_rows(100); backup.backup_now(); write_rows(200); backup.backup_now()
    G["files"]["sales.db.gz"] = gzip.compress(b"not a database at all" * 50)
    config.DB_PATH.unlink()
    backup.state.update(status="starting", last_hash=None)
    backup.startup()
    assert backup.ready() and "sales.prev.db.gz" in backup.state["message"]
    assert rows()[0] == 100


def test_wrong_token_gives_clear_message_and_token_never_logged(env, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    backup.startup(); write_rows(10)
    monkeypatch.setattr(backup, "TOKEN", "github_pat_WRONG_TOKEN_abcdefghijkl")
    backup.security.register_secret("github_pat_WRONG_TOKEN_abcdefghijkl")
    assert backup.backup_now() is False
    assert "token is wrong or expired" in backup.state["message"]
    assert "github_pat_" not in caplog.text and "github_pat_" not in backup.state["message"]


def test_temporary_error_during_backup_is_retried(env):
    backup.startup(); write_rows(50); assert backup.backup_now()
    write_rows(60)
    G["fail"] = {"/repos/o/data/git/blobs": (502, 2)}
    assert backup.backup_now() is True
    assert "sales.prev.db.gz" in G["files"]


def test_collection_run_saves_backup_end_to_end(client, fresh, monkeypatch):
    from app import sync, reports, db
    from tests.conftest import connect
    G.update(files={}, commits=0, blobs={}, trees={}, fail={}, calls=[])
    monkeypatch.setattr(backup, "REPO", "o/data")
    monkeypatch.setattr(backup, "TOKEN", G["token"])
    monkeypatch.setattr(backup, "API", f"http://127.0.0.1:{PORT}")
    monkeypatch.setattr(backup, "sleep", lambda s: None)
    backup.state.update(status="ok", message="", last_hash=None)
    connect(client, "MLDUBAI004", backfill_days=7)          # first collection -> backup
    assert "sales.db.gz" in G["files"]
    assert backup.is_sealed(G["files"]["sales.db.gz"])
    saved = backup.unseal(G["files"]["sales.db.gz"])
    tmp = config.DATA_DIR / "check.db"
    tmp.write_bytes(saved)
    c = sqlite3.connect(tmp)
    n = c.execute("SELECT COUNT(*) FROM payments").fetchone()[0]
    c.close(); tmp.unlink()
    assert n == db.conn().execute("SELECT COUNT(*) FROM payments").fetchone()[0] > 0
    page = client.get("/settings").get_data(as_text=True)
    assert "o/data" in page and "backed up" in page
    # daily restore test: downloads the backup and opens it, without touching live data
    assert backup.verify_restore() is True
    assert "payments" in backup.state["restore_check_detail"]
    status = client.get("/status").get_data(as_text=True)
    assert "Restore check" in status and "OK" in status
    # a damaged backup is reported
    G["files"]["sales.db.gz"] = gzip.compress(b"not a database")
    assert backup.verify_restore() is False and "damaged" in backup.state["restore_check_detail"]
    backup.state.update(status="disabled", message="", last_hash=None, restore_check_ok=None, restore_check_at=None)


def test_backup_files_on_github_are_encrypted(env):
    """Someone who reads the GitHub repo (without the website's secret key) sees no sales."""
    backup.startup()
    write_rows(300)
    assert backup.backup_now("test")
    write_rows(400)
    assert backup.backup_now("test")
    for name, blob in G["files"].items():
        assert backup.is_sealed(blob), name
        assert b"SQLite format" not in blob and b"payments" not in blob
        with pytest.raises(OSError):
            gzip.decompress(blob)                         # not even a readable compressed file
    assert "encrypted" in backup.state["message"]


def test_old_unencrypted_backup_still_restores_then_gets_encrypted(env):
    write_rows(250)
    old = gzip.compress(config.DB_PATH.read_bytes())
    config.DB_PATH.unlink()
    G["files"] = {"sales.db.gz": old, "sales.prev.db.gz": old}
    G["commits"] = 1
    backup.startup()
    assert backup.ready() and rows()[0] == 250
    assert backup.backup_now("no new sales")                       # nothing changed, but the plain copy is replaced
    assert all(backup.is_sealed(b) for b in G["files"].values())
    write_rows(260)
    assert backup.backup_now("after upgrade")
    assert all(backup.is_sealed(b) for b in G["files"].values())   # the plain copy is not kept as 'previous'
    config.DB_PATH.unlink()
    backup.state.update(status="starting", last_hash=None)
    backup.startup()
    assert backup.ready() and rows()[0] == 260


def test_wrong_key_never_overwrites_the_backup(env, monkeypatch):
    backup.startup()
    write_rows(100)
    assert backup.backup_now("test")
    saved = dict(G["files"])
    config.DB_PATH.unlink()
    monkeypatch.setattr(config, "TOKEN_ENCRYPTION_KEY", "a-different-secret-key-xxxxxxxxxxxxxxxx")
    backup.state.update(status="starting", last_hash=None)
    backup.startup(attempts=1)
    assert not backup.ready() and "TOKEN_ENCRYPTION_KEY" in backup.state["message"]
    assert backup.backup_now("must not run") is False
    assert G["files"] == saved                            # the saved history is untouched


def test_redaction_covers_github_tokens():
    assert "abc123" not in backup.security.redact("token github_pat_11ABCDEFG_abc123xyz7890 failed")
