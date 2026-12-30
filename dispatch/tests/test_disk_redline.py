"""Disk-monitor upgrades and heartbeat transitions on isolated, synthetic sites."""
import asyncio
import sqlite3
from contextlib import closing, contextmanager

import pytest

from server import app as server


@contextmanager
def site(path, monkeypatch):
    db = server.DB(str(path))
    with closing(db.conn), monkeypatch.context() as patch:
        patch.setattr(server, "db", db)
        patch.setattr(server, "package_info", lambda: {})
        patch.setattr(server, "offsite_backup_status", lambda: None)
        yield db


def set_limit(host, gib):
    return asyncio.run(server.set_disk_limit(host, server.DiskLimitIn(gib=gib)))


def beat(mb):
    machine = {} if mb is None else {"disk_free_mb": mb}
    return asyncio.run(server.heartbeat(server.HeartbeatIn(worker_id="w", machine=machine)))


def add_worker(db):
    db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
              VALUES('w','worker','demo','["codex"]','[]','online',1,?)""", server.now())


def test_empty_site_and_later_admin_settings(tmp_path, monkeypatch):
    path = tmp_path / "new.db"
    with site(path, monkeypatch):
        for num in range(5):
            server.set_machine(f"h{num}", {"num": num})
        assert [m["gib"] for m in asyncio.run(server.disk_settings())["machines"]] == [2] * 5
        assert server.disk_limit("unregistered") == 2
        for num, gib in enumerate((5, 8, 10, 20, 2.5)):
            set_limit(f"h{num}", gib)
    with site(path, monkeypatch):
        assert [m["gib"] for m in asyncio.run(server.disk_settings())["machines"]] == [5, 8, 10, 20, 2.5]


def test_legacy_limits_are_migrated_once_per_site(tmp_path, monkeypatch):
    for name, later_limit in (("first", 20), ("second", 8)):
        path = tmp_path / (name + ".db")
        with closing(sqlite3.connect(path)) as old, old:
            old.executescript(server.STD27_SCHEMA)
            old.executemany("INSERT INTO disk_policy(host,gib) VALUES(?,?)",
                            [(f"h{i}", v) for i, v in enumerate((5, 8, 20, 10, None, 2, 0, 3.5))])
        with site(path, monkeypatch) as db:
            assert [server.disk_limit(f"h{i}") for i in range(8)] == [2] * 6 + [0, 3.5]
            assert [r["gib"] for r in db.all("SELECT gib FROM disk_policy ORDER BY host")] == \
                [2, 2, 2, 2, None, 2, 0, 3.5]
            set_limit("h0", later_limit)
    for name, expected in (("first", 20), ("second", 8)):
        with site(tmp_path / (name + ".db"), monkeypatch):
            assert server.disk_limit("h0") == expected


def test_failed_upgrade_does_not_commit_the_marker(tmp_path, monkeypatch):
    path = tmp_path / "rollback.db"
    with closing(sqlite3.connect(path)) as old, old:
        old.executescript(server.STD27_SCHEMA)
        old.execute("INSERT INTO disk_policy(host,gib) VALUES('demo',20)")
        old.execute("""CREATE TRIGGER fail_write BEFORE UPDATE OF gib ON disk_policy
                       BEGIN SELECT RAISE(ABORT,'synthetic failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic failure"):
        server.DB(str(path))
    with closing(sqlite3.connect(path)) as old, old:
        assert old.execute("SELECT gib FROM disk_policy").fetchone() == (20,)
        old.execute("DROP TRIGGER fail_write")
    with site(path, monkeypatch):
        assert server.disk_limit("demo") == 2


@pytest.mark.parametrize("saved", [None, 20, 2])  # inherited, legacy override, already edited on the old server
def test_existing_alert_needs_a_fresh_reading(tmp_path, monkeypatch, saved):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as old, old:
        old.executescript(server.STD27_SCHEMA)
        old.execute("""INSERT INTO disk_policy(host,gib,low,recipients,pending)
                       VALUES('demo',?,1,'[["default","Operations"]]','manual')""", (saved,))
        old.execute("INSERT INTO machine_cleanup_manual(host,request_id) VALUES('demo','manual')")
        old.execute("INSERT INTO disk_cleanup_requests VALUES('manual','demo','[]')")
        old.execute("INSERT INTO machine_info(host,disk_free_mb,reported_at) VALUES('demo',4096,?)",
                    (server.now(-3600),))
    with site(path, monkeypatch) as db:
        add_worker(db)
        assert server.disk_limit("demo") == 2 and server.low_disk("demo")
        set_limit("demo", 2)
        assert server.low_disk("demo")
        assert not db.one("SELECT 1 FROM receipts")
        assert db.one("SELECT pending FROM disk_policy WHERE host='demo'")["pending"] == "manual"
        for value in (None, -1, "invalid"):
            server.note_cleanup("demo", None, {"disk_free_mb": value})
            assert server.low_disk("demo")
        assert beat(2048)["cleanup_id"] == "manual"
        assert not server.low_disk("demo")
        assert not beat(2049).get("cleanup_now")
        assert db.all("SELECT type FROM receipts") == [{"type": "machine_disk_ok"}]


def test_boundary_flapping_does_not_repeat_notices_or_receipts(tmp_path, monkeypatch):
    with site(tmp_path / "edge.db", monkeypatch) as db:
        add_worker(db)
        assert not beat(2048).get("cleanup_now")
        for i, mb in enumerate((2047, 2047, 2048, 2048, 2047, 2049, 2047, 2048)):
            cmd = beat(mb)
            if i == 0:
                assert not server.disk_tickets("demo")
                server.note_cleanup("demo", dict(at=1, request_id=cmd["cleanup_id"], removed=0, freed_bytes=0,
                                                 free_bytes=mb * 2**20), {"disk_free_mb": mb})
            view = server.machine_view("demo")
            assert view["low_disk"] is (mb < 2048)
            assert view["resource_warn"] == (["disk"] if mb < 2048 else [])
        ticket, = db.all("SELECT status,prompt FROM tasks WHERE created_by='disk-monitor'")
        assert ticket["status"] == "succeeded" and "2047 MiB" in ticket["prompt"]
        assert [r["type"] for r in db.all("SELECT type FROM receipts WHERE type LIKE 'machine_%' ORDER BY seq")] == \
            ["machine_low_disk", "machine_disk_ok"]


def test_manual_change_uses_recent_heartbeat_for_alert_and_display(tmp_path, monkeypatch):
    with site(tmp_path / "manual.db", monkeypatch) as db:
        add_worker(db)
        beat(2048)
        set_limit("demo", 8)
        view = server.machine_view("demo")
        assert view["disk_limit_gib"] == 8 and view["low_disk"] and view["resource_warn"] == ["disk"]
        set_limit("demo", 2)
        view = server.machine_view("demo")
        assert view["disk_limit_gib"] == 2 and not view["low_disk"] and not view["resource_warn"]
