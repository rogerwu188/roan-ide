"""A laptop's hostname follows its network: the same worker (same per-worker token, same name) registering
from a new hostname keeps its worker id and machine. Local database only, fake tokens."""
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "local.db"))
    from server import app as s
    db = s.DB(str(tmp_path / "local.db"))
    monkeypatch.setattr(s, "db", db, raising=False)
    monkeypatch.setattr(s, "package_info", lambda: {})
    try:
        yield s, TestClient(s.app)
    finally:
        db.conn.close()


def reg(c, token, host, name="mba"):
    return c.post("/w/register", headers={"Authorization": "Bearer " + token},
                  json={"name": name, "host": host, "adapters": ["codex"], "max_concurrency": 1, "version": "t"})


def test_new_hostname_keeps_the_worker(runtime):
    s, c = runtime
    s.db.run("INSERT INTO worker_tokens(token_hash,worker_id,created_at) VALUES(?,?,?)",
             s.token_hash("tok-a"), "Office-Air.local:mba", s.now())
    assert reg(c, "tok-a", "Office-Air.local").json()["worker_id"] == "Office-Air.local:mba"
    r = reg(c, "tok-a", "MacBookAir.localdomain")
    assert r.status_code == 200, r.text
    assert r.json()["worker_id"] == "Office-Air.local:mba"
    assert s.db.one("SELECT host FROM workers WHERE id='Office-Air.local:mba'")["host"] == "Office-Air.local"
    assert not s.db.one("SELECT 1 FROM workers WHERE host='MacBookAir.localdomain'")


def test_other_name_or_token_still_refused(runtime):
    s, c = runtime
    s.db.run("INSERT INTO worker_tokens(token_hash,worker_id,created_at) VALUES(?,?,?)",
             s.token_hash("tok-a"), "Office-Air.local:mba", s.now())
    reg(c, "tok-a", "Office-Air.local")
    assert reg(c, "tok-a", "Elsewhere.local", name="other").status_code == 401
    assert reg(c, "tok-b", "MacBookAir.localdomain").status_code == 401
    s.db.run("UPDATE worker_tokens SET revoked_at=? WHERE worker_id='Office-Air.local:mba'", s.now())
    assert reg(c, "tok-a", "MacBookAir.localdomain").status_code == 401
