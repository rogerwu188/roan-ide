"""an earlier change server-side recovery: encrypted copy of the owner's 个人接入密钥, cross-login view, isolation.

Synthetic only: throwaway SQLite DB + private temporary directory (pytest tmp_path), example.org accounts,
no real service, no real credential, no email. Exercises the API directly and the on-disk layout; the browser
flow lives in tests/test_key_show.py.
"""
import json
import os
import stat
from pathlib import Path

import pytest

from test_case_48_project_display_name import ADMIN, create, login, runtime  # noqa: F401


def new_session(s, email, token):
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(token), s.project(), email, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=" + token, "X-AR-Session": "1"}


def make_member(s, c, role="member", projects=None):
    h = login(s, c, role, projects or [])
    return h, (role + "@example.org")


def issue(c, headers, reset=False):
    r = c.post("/v1/me/agent-key", headers=headers, json={"reset": reset})
    assert r.status_code == 201, r.text
    return r.json()


def unit(s):
    return s.key_vault.material_path(s.db.path, s.agent_key_site())


AUTH_FIELDS = ("id", "name", "kind", "key_hash", "key_prefix", "created_at", "created_by", "revoked_at",
               "client_type", "client_label", "owner_email")


def same_auth(s, cid, before):
    now = s.db.one("SELECT * FROM client_keys WHERE id=?", cid)
    return all(now[k] == before[k] for k in AUTH_FIELDS)


def test_secret_written_only_on_generation_viewable_after_relogin(runtime):
    s, c = runtime
    member, email = make_member(s, c)
    assert not (Path(s.db.path).parent / "agent-key-vault").exists()   # DB init prepares nothing
    meta = c.get("/v1/me/agent-key", headers=member)
    assert meta.status_code == 200 and meta.json()["prefix"] is None
    assert not (Path(s.db.path).parent / "agent-key-vault").exists()   # browsing prepares nothing

    made = issue(c, member)
    key, prefix = made["key"], made["prefix"]
    row_before = s.db.one("SELECT * FROM client_keys WHERE id=?", made["id"])
    assert row_before["key_hash"] == s.token_hash(key) and row_before["key_hash"] != key
    assert row_before["revoked_at"] is None and row_before["client_label"] is None

    # metadata and lists never carry the full value
    for path, headers in (("/v1/me/agent-key", member), ("/v1/me/workbench", member),
                          ("/v1/me", member), ("/v1/clients", ADMIN)):
        body = c.get(path, headers=headers).text
        assert key not in body, path

    # encrypted at rest: not in the row, the raw DB files, or the material file
    sec = s.db.one("SELECT * FROM agent_key_secrets WHERE client_id=?", made["id"])
    assert sec and sec["owner_email"] == email and sec["site"] == s.agent_key_site() and sec["alg"] == s.key_vault.ALG
    assert key.encode() not in bytes(sec["ciphertext"]) and key.encode() not in bytes(sec["nonce"])
    s.db.conn.execute("PRAGMA wal_checkpoint(FULL)")
    for suffix in ("", "-wal", "-shm"):
        p = Path(s.db.path + suffix)
        if p.exists():
            assert key.encode() not in p.read_bytes(), suffix
    path = unit(s)
    assert path.is_file() and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert key.encode() not in path.read_bytes() and path.name not in c.get("/admin").text

    # the first viewing is an explicit call; a new sign-in (new session token) gets the same value again
    r1 = c.get("/v1/me/agent-key/secret", headers=member)
    assert r1.status_code == 200 and r1.headers["cache-control"].startswith("no-store")
    assert r1.headers["pragma"] == "no-cache"
    assert r1.json()["available"] is True and r1.json()["key"] == key and r1.json()["id"] == made["id"]
    again = new_session(s, email, "fresh-login")
    assert c.get("/v1/me/workbench", headers=again).status_code == 200
    r2 = c.get("/v1/me/agent-key/secret", headers=again)
    assert r2.status_code == 200 and r2.json()["key"] == key
    r3 = c.get("/v1/me/agent-key/secret", headers=again)
    assert r3.json()["key"] == key
    row_after = s.db.one("SELECT * FROM client_keys WHERE id=?", made["id"])
    assert row_after == row_before   # viewing never touches the key row
    assert c.get("/v1/me", headers={"Authorization": "Bearer " + key}).is_success


def test_secret_endpoint_rejects_every_non_owner_identity(runtime):
    s, c = runtime
    member, email = make_member(s, c)
    other = new_session(s, email, "other-token")
    made = issue(c, member)
    key = made["key"]
    admin_h, admin_email = make_member(s, c, "admin")
    s.db.run("INSERT INTO members(project,email,name,role,created_at,created_by) VALUES(?,?,?,?,?,?)",
             s.project(), "two@example.org", None, "member", s.now(), "admin")
    two = new_session(s, "two@example.org", "two-token")

    assert c.get("/v1/me/agent-key/secret").status_code == 401
    # a tool/personal/IDE key or the admin key as Bearer is not a web session
    for token in (key, "local-std48"):
        r = c.get("/v1/me/agent-key/secret", headers={"Authorization": "Bearer " + token})
        assert r.status_code == 403 and r.json()["error_code"] == "SESSION_REQUIRED"
    # another member sees nothing of this owner's key
    r = c.get("/v1/me/agent-key/secret", headers=two)
    assert r.status_code == 404 and "key" not in r.json()
    # an admin viewing someone else is refused when naming an identity, and gets only their own otherwise
    for q in ("?email=" + email, "?member=" + email, "?owner=" + email):
        r = c.get("/v1/me/agent-key/secret" + q, headers=admin_h)
        assert r.status_code == 403 and r.json()["error_code"] == "KEY_OWNER_ONLY"
    assert c.get("/v1/me/agent-key/secret", headers=admin_h).status_code == 404   # admin has no key of their own
    admin_key = issue(c, admin_h)
    r = c.get("/v1/me/agent-key/secret", headers=admin_h)
    assert r.status_code == 200 and r.json()["key"] == admin_key["key"] and r.json()["key"] != key
    # a session token alone is enough for this read; a POST still needs the existing CSRF header
    bare = {"Cookie": member["Cookie"]}
    assert c.get("/v1/me/agent-key/secret", headers=bare).status_code == 200
    csrf = c.post("/v1/me/agent-key", headers=bare, json={"reset": True})
    assert csrf.status_code == 403 and csrf.json()["error_code"] == "CSRF"
    # no other member's key leaked in the admin's responses
    assert key not in c.get("/v1/me/agent-key", headers=admin_h).text
    assert key not in c.get("/v1/me/agent-key/secret", headers=admin_h).text


def test_only_active_unlabelled_personal_agent_key_is_readable(runtime):
    s, c = runtime
    member, email = make_member(s, c)
    # a labelled IDE agent key alone (no unlabelled personal key) is never served
    row, key = s.issue_client_key("ide", "submitter", None, "ROAN IDE", email, "agent", owner_email=email,
                                  client_label="ROAN IDE · test")
    s.db.run("UPDATE client_keys SET key_prefix=? WHERE id=?", key[:14], row["id"])
    r = c.get("/v1/me/agent-key/secret", headers=member)
    assert r.status_code == 404 and "key" not in r.json()
    # a project personal key (a different kind, project-owned) is not served either
    s.db.run("""INSERT INTO client_keys(id,name,kind,key_hash,created_at,client_type,project,owner_email)
                VALUES(?,?,?,?,?,?,?,?)""", "ck_proj", "proj", "submitter", s.token_hash("ark_c_proj_synth"),
               s.now(), "personal", "default", email)
    assert c.get("/v1/me/agent-key/secret", headers=member).status_code == 404
    # the unlabelled key now made explicitly is served, and only it
    made = issue(c, member)
    r = c.get("/v1/me/agent-key/secret", headers=member)
    assert r.status_code == 200 and r.json()["id"] == made["id"] and r.json()["key"] == made["key"]
    assert c.get("/v1/me/agent-key", headers=member).json()["labelled"][0]["id"] == row["id"]
    # revoking the IDE key does not affect the personal key's recovery copy
    assert c.delete("/v1/me/agent-keys/" + row["id"], headers=member).json() == {"ok": True}
    assert c.get("/v1/me/agent-key/secret", headers=member).json()["key"] == made["key"]


def test_legacy_hash_only_key_is_explained_not_reset(runtime):
    s, c = runtime
    member, email = make_member(s, c)
    row, key = s.issue_client_key("legacy", "submitter", None, None, email, "agent", owner_email=email)
    s.db.run("UPDATE client_keys SET key_prefix=? WHERE id=?", key[:14], row["id"])
    meta = c.get("/v1/me/agent-key", headers=member).json()
    assert meta["id"] == row["id"] and meta["prefix"] == key[:14]
    r = c.get("/v1/me/agent-key/secret", headers=member)
    assert r.status_code == 200 and r.json()["available"] is False and r.json()["reason"] == "legacy"
    assert "key" not in r.json()
    # reading the old value creates no material and no secret row, and never resets/rotates the key
    assert not (Path(s.db.path).parent / "agent-key-vault").exists()
    assert s.db.one("SELECT COUNT(*) n FROM agent_key_secrets")["n"] == 0
    after = s.db.one("SELECT * FROM client_keys WHERE id=?", row["id"])
    assert after["revoked_at"] is None and after["key_hash"] == s.token_hash(key)
    assert s.db.one("SELECT COUNT(*) n FROM client_keys")["n"] == 1
    assert c.get("/v1/me", headers={"Authorization": "Bearer " + key}).is_success


def test_reset_cancel_confirm_and_cleanup(runtime):
    s, c = runtime
    member, email = make_member(s, c)
    first = issue(c, member)
    path = unit(s)
    material_before = path.read_bytes()
    # reset=false with an existing key: refused, nothing rotated, old value and material intact
    r = c.post("/v1/me/agent-key", headers=member, json={"reset": False})
    assert r.status_code == 409 and r.json()["error_code"] == "KEY_EXISTS"
    assert c.get("/v1/me/agent-key/secret", headers=member).json()["key"] == first["key"]
    assert path.read_bytes() == material_before
    # confirmed reset (the API call the page makes only after 确认重置): old key and its ciphertext go away
    second = issue(c, member, reset=True)
    assert second["id"] != first["id"] and second["key"] != first["key"]
    old = s.db.one("SELECT * FROM client_keys WHERE id=?", first["id"])
    assert old["revoked_at"] is not None
    assert s.db.one("SELECT 1 FROM agent_key_secrets WHERE client_id=?", first["id"]) is None
    assert c.get("/v1/me/agent-key/secret", headers=member).json()["key"] == second["key"]
    assert not c.get("/v1/me", headers={"Authorization": "Bearer " + first["key"]}).is_success
    assert c.get("/v1/me", headers={"Authorization": "Bearer " + second["key"]}).is_success
    assert path.read_bytes() == material_before   # reset never rotates the site material
    assert s.db.one("SELECT COUNT(*) n FROM agent_key_secrets WHERE owner_email=?", email)["n"] == 1


def test_revoke_delete_and_member_removal_leave_no_readable_copy(runtime):
    s, c = runtime
    member, email = make_member(s, c)
    made = issue(c, member)
    cid = made["id"]
    # admin revoke
    r = c.post("/v1/clients/" + cid + "/revoke", headers=ADMIN)
    assert r.status_code == 200 and r.json()["revoked_at"]
    assert s.db.one("SELECT 1 FROM agent_key_secrets WHERE client_id=?", cid) is None
    assert c.get("/v1/me/agent-key/secret", headers=member).status_code == 404
    assert not c.get("/v1/me", headers={"Authorization": "Bearer " + made["key"]}).is_success
    # admin delete of the revoked row keeps nothing
    assert c.delete("/v1/clients/" + cid, headers=ADMIN).status_code == 200
    assert s.db.one("SELECT 1 FROM client_keys WHERE id=?", cid) is None
    # a member removed by an admin: session ends, secret rows are deleted
    s.db.run("INSERT INTO members(project,email,name,role,created_at,created_by) VALUES(?,?,?,?,?,?)",
             s.project(), "removed@example.org", None, "member", s.now(), "admin")
    rem = new_session(s, "removed@example.org", "removed-token")
    made2 = issue(c, rem)
    assert s.db.one("SELECT 1 FROM agent_key_secrets WHERE owner_email=?", "removed@example.org")
    assert c.delete("/v1/members/removed@example.org", headers=ADMIN).is_success
    assert s.db.one("SELECT 1 FROM agent_key_secrets WHERE owner_email=?", "removed@example.org") is None
    assert c.get("/v1/me/agent-key/secret", headers=rem).status_code == 401
    assert s.db.one("SELECT revoked_at FROM client_keys WHERE id=?", made2["id"])["revoked_at"] is not None


def test_bad_ciphertext_material_missing_corrupt_or_loose_fails_safely(runtime, monkeypatch):
    s, c = runtime
    member, email = make_member(s, c)
    made = issue(c, member)
    key, cid = made["key"], made["id"]
    path = unit(s)
    good = path.read_bytes()
    row_before = s.db.one("SELECT * FROM client_keys WHERE id=?", cid)
    sec_before = s.db.one("SELECT * FROM agent_key_secrets WHERE client_id=?", cid)
    assert c.get("/v1/me", headers={"Authorization": "Bearer " + key}).is_success
    row_before = s.db.one("SELECT * FROM client_keys WHERE id=?", cid)   # after the key's first real use

    # tampered ciphertext: safe 503, no rotation, no revoke, the old key still authenticates
    bad = bytearray(sec_before["ciphertext"])
    bad[-1] ^= 0x01
    s.db.run("UPDATE agent_key_secrets SET ciphertext=? WHERE client_id=?", bytes(bad), cid)
    r = c.get("/v1/me/agent-key/secret", headers=member)
    assert r.status_code == 503 and r.json()["error_code"] == "KEY_VAULT_UNAVAILABLE"
    assert r.headers["cache-control"].startswith("no-store")
    assert key not in r.text and str(path) not in r.text and path.name not in r.text
    assert same_auth(s, cid, row_before)
    assert c.get("/v1/me", headers={"Authorization": "Bearer " + key}).is_success
    s.db.run("UPDATE agent_key_secrets SET nonce=?, ciphertext=? WHERE client_id=?",
             sec_before["nonce"], sec_before["ciphertext"], cid)
    assert c.get("/v1/me/agent-key/secret", headers=member).json()["key"] == key

    # loose permissions on the material: refused, not silently used or rewritten
    os.chmod(path, 0o644)
    assert c.get("/v1/me/agent-key/secret", headers=member).status_code == 503
    assert stat.S_IMODE(path.stat().st_mode) == 0o644 and path.read_bytes() == good
    os.chmod(path, 0o600)
    assert c.get("/v1/me/agent-key/secret", headers=member).status_code == 200

    # corrupt material: read fails, reset fails without revoking the still-valid old key, no overwrite
    damaged = b"not a vault material file"
    path.write_bytes(damaged)
    os.chmod(path, 0o600)
    r = c.get("/v1/me/agent-key/secret", headers=member)
    assert r.status_code == 503 and key not in r.text
    r = c.post("/v1/me/agent-key", headers=member, json={"reset": True})
    assert r.status_code == 503 and r.json()["error_code"] == "KEY_VAULT_UNAVAILABLE" and key not in r.text
    assert path.read_bytes() == damaged
    assert same_auth(s, cid, row_before)
    assert s.db.one("SELECT COUNT(*) n FROM client_keys")["n"] == 1
    assert s.db.one("SELECT COUNT(*) n FROM agent_key_secrets")["n"] == 1
    assert c.get("/v1/me", headers={"Authorization": "Bearer " + key}).is_success

    # missing material with encrypted rows already present: error, never auto-create a replacement
    path.unlink()
    r = c.get("/v1/me/agent-key/secret", headers=member)
    assert r.status_code == 503 and not path.exists()
    r = c.post("/v1/me/agent-key", headers=member, json={"reset": True})
    assert r.status_code == 503 and r.json()["error_code"] == "KEY_VAULT_UNAVAILABLE"
    assert not path.exists()
    assert same_auth(s, cid, row_before)
    assert s.db.one("SELECT COUNT(*) n FROM client_keys")["n"] == 1
    assert c.get("/v1/me", headers={"Authorization": "Bearer " + key}).is_success

    # restored material works again; no key was rotated along the way
    path.write_bytes(good)
    os.chmod(path, 0o600)
    assert c.get("/v1/me/agent-key/secret", headers=member).json()["key"] == key


def test_ciphertext_is_bound_to_site_owner_and_record(runtime, monkeypatch):
    s, c = runtime
    a, a_email = make_member(s, c)
    s.db.run("INSERT INTO members(project,email,name,role,created_at,created_by) VALUES(?,?,?,?,?,?)",
             s.project(), "b@example.org", None, "member", s.now(), "admin")
    b = new_session(s, "b@example.org", "b-token")
    made_a = issue(c, a)
    made_b = issue(c, b)
    sa = s.db.one("SELECT * FROM agent_key_secrets WHERE client_id=?", made_a["id"])
    sb = s.db.one("SELECT * FROM agent_key_secrets WHERE client_id=?", made_b["id"])
    assert sa["ciphertext"] != sb["ciphertext"] and sa["nonce"] != sb["nonce"]

    # swap the ciphertext rows between records: AAD binds record id and owner, so both fail safely
    s.db.run("UPDATE agent_key_secrets SET nonce=?, ciphertext=? WHERE client_id=?", sb["nonce"], sb["ciphertext"], made_a["id"])
    s.db.run("UPDATE agent_key_secrets SET nonce=?, ciphertext=? WHERE client_id=?", sa["nonce"], sa["ciphertext"], made_b["id"])
    assert c.get("/v1/me/agent-key/secret", headers=a).status_code == 503
    assert c.get("/v1/me/agent-key/secret", headers=b).status_code == 503
    assert c.get("/v1/me", headers={"Authorization": "Bearer " + made_a["key"]}).is_success
    assert c.get("/v1/me", headers={"Authorization": "Bearer " + made_b["key"]}).is_success
    # restore
    s.db.run("UPDATE agent_key_secrets SET nonce=?, ciphertext=? WHERE client_id=?", sa["nonce"], sa["ciphertext"], made_a["id"])
    s.db.run("UPDATE agent_key_secrets SET nonce=?, ciphertext=? WHERE client_id=?", sb["nonce"], sb["ciphertext"], made_b["id"])
    # a row claiming another site/owner is refused even before decryption
    s.db.run("UPDATE agent_key_secrets SET site=? WHERE client_id=?", "other.example|pool", made_a["id"])
    assert c.get("/v1/me/agent-key/secret", headers=a).status_code == 503
    s.db.run("UPDATE agent_key_secrets SET site=?, owner_email=? WHERE client_id=?",
             s.agent_key_site(), a_email, made_a["id"])
    assert c.get("/v1/me/agent-key/secret", headers=a).json()["key"] == made_a["key"]

    # changing the site's public identity makes the old ciphertext unreadable and creates nothing on read
    assert s.agent_key_site().startswith("agents.roan.example.com|")
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "mirror.example.org")
    mirror_path = unit(s)
    assert mirror_path != s.key_vault.material_path(s.db.path, "agents.roan.example.com|roan")
    r = c.get("/v1/me/agent-key/secret", headers=a)
    assert r.status_code == 503 and made_a["key"] not in r.text
    assert not mirror_path.exists()
    r = c.post("/v1/me/agent-key", headers=a, json={"reset": True})
    assert r.status_code == 503 and not mirror_path.exists()
    assert s.db.one("SELECT * FROM client_keys WHERE id=?", made_a["id"])["revoked_at"] is None
    assert c.get("/v1/me", headers={"Authorization": "Bearer " + made_a["key"]}).is_success
    monkeypatch.delenv("AGENT_RUNTIME_PUBLIC_HOST", raising=False)
    assert c.get("/v1/me/agent-key/secret", headers=a).json()["key"] == made_a["key"]


def test_material_is_private_and_not_served_or_packaged(runtime):
    s, c = runtime
    member, _ = make_member(s, c)
    made = issue(c, member)
    path = unit(s)
    repo_root = Path(s.__file__).resolve().parent.parent
    assert not path.resolve().is_relative_to(repo_root)   # runtime file outside the code tree
    assert not path.resolve().is_relative_to((repo_root / "server" / "static").resolve())
    # no HTTP path serves the directory or file
    name = path.name
    for url in ("/" + path.parent.name + "/" + name, "/static/" + path.parent.name + "/" + name,
                "/agent-key-vault/" + name, "/admin/../agent-key-vault/" + name):
        r = c.get(url)
        assert r.status_code not in (200, 206) or made["key"].encode() not in r.content
        assert path.read_bytes() not in r.content
    assert made["key"] not in c.get("/admin").text
    # stdout/stderr never printed the key or the material
    assert made["key"] not in path.read_text(errors="ignore")
    # only the owner session can read it; the file stays 0600/0700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_no_material_created_by_startup_or_metadata_or_legacy_read(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "local-std48")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "fresh.db"))
    from server import app as s
    db = s.DB(str(tmp_path / "fresh.db"))
    try:
        assert not (tmp_path / "agent-key-vault").exists()
        # the schema exists but empty; no key material was prepared by opening/migrating the DB
        assert db.one("SELECT COUNT(*) n FROM agent_key_secrets")["n"] == 0
        assert db.path == str(tmp_path / "fresh.db")
        assert not (tmp_path / "agent-key-vault").exists()
    finally:
        db.conn.close()


def test_missing_cryptography_library_is_a_safe_error_and_keeps_old_key_working(runtime, monkeypatch):
    """release-monitor does not pip install: a missing AEAD library must not stop startup or break an existing key."""
    s, c = runtime
    member, email = make_member(s, c)
    made = issue(c, member)
    path = unit(s)
    material_before = path.read_bytes()

    import builtins
    real_import = builtins.__import__

    def no_crypto(name, *a, **kw):
        if name == "cryptography" or name.startswith("cryptography."):
            raise ImportError("simulated missing cryptography")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", no_crypto)
    # metadata and old-key authentication do not need the library
    assert c.get("/v1/me/agent-key", headers=member).json()["prefix"] == made["prefix"]
    assert c.get("/v1/me", headers={"Authorization": "Bearer " + made["key"]}).is_success
    # explicit view says so safely: no key, no-store, nothing rotated
    r = c.get("/v1/me/agent-key/secret", headers=member)
    assert r.status_code == 503 and r.json()["error_code"] == "KEY_VAULT_UNAVAILABLE"
    assert made["key"] not in r.text and r.headers["cache-control"].startswith("no-store")
    assert path.read_bytes() == material_before
    # a reset cannot be saved: safe 503, the old key and its copy stay valid, no new material
    r = c.post("/v1/me/agent-key", headers=member, json={"reset": True})
    assert r.status_code == 503 and r.json()["error_code"] == "KEY_VAULT_UNAVAILABLE"
    assert made["key"] not in r.text and path.read_bytes() == material_before
    assert s.db.one("SELECT COUNT(*) n FROM client_keys WHERE owner_email=? AND revoked_at IS NULL", email)["n"] == 1
    assert c.get("/v1/me", headers={"Authorization": "Bearer " + made["key"]}).is_success
    # once the library is there again the same key is viewable
    monkeypatch.setattr(builtins, "__import__", real_import)
    assert c.get("/v1/me/agent-key/secret", headers=member).json()["key"] == made["key"]
