"""Server database startup and upgrade with isolated, synthetic members."""
import pytest

ENV = "AGENT_RUNTIME_INITIAL_ADMINS"


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "site.db"))
    monkeypatch.delenv(ENV, raising=False)
    from server import app as s
    monkeypatch.setattr(s, "db", None, raising=False)
    try:
        yield s
    finally:
        if s.db:
            s.db.conn.close()


@pytest.mark.parametrize("host", ["", "primary", "mirror.example.org"])
def test_empty_database_needs_explicit_admin(site, monkeypatch, capsys, host):
    if host:
        monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", site.PRIMARY_HOST if host == "primary" else host)
        monkeypatch.setenv(ENV, "  ")
    site.init_db()
    assert site.db.all("SELECT email FROM members") == []
    assert capsys.readouterr().out.count(ENV) == 1


def test_configured_admins_only_once(site, monkeypatch, capsys):
    monkeypatch.setenv(ENV, " First@example.org, second@example.org, invalid, first@example.org ")
    monkeypatch.setenv("AGENT_RUNTIME_INITIAL_ADMIN_NAME", "站点管理员")
    site.init_db()
    site.seed_members()
    assert site.db.all("SELECT email, role, name FROM members ORDER BY email") == [
        {"email": email, "role": "admin", "name": "站点管理员"}
        for email in ("first@example.org", "second@example.org")]
    assert ENV not in capsys.readouterr().out


def test_upgrade_preserves_existing_admins(site, monkeypatch, capsys):
    # Build an already populated database independently of startup seeding.
    db = site.DB(site.config.get("AGENT_RUNTIME_DB"))
    db.run("INSERT INTO members(project,email,name,role,created_by) VALUES(?,?,?,'admin','setup')",
           site.project(), "existing@example.org", "现有管理员")
    before = db.all("SELECT * FROM members")
    db.conn.close()
    site.init_db()
    assert site.db.all("SELECT * FROM members") == before
    monkeypatch.setenv(ENV, "replacement@example.org")
    site.db.conn.close()
    site.init_db()
    assert site.db.all("SELECT * FROM members") == before
    assert ENV not in capsys.readouterr().out
