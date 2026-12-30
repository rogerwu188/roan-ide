"""指令流 (instruction stream), 下单端, filters, page rules.

  .venv/bin/python tests/test_feed1.py

- 下单端 (client): /admin -> 网页 always (cannot be changed); ar.py -> 命令行 unless it says desktop/program
  (+ an app name such as 'Claude 桌面'); MCP -> 桌面端 by default; plain HTTP -> 程序; 'web' cannot be claimed
  from outside /admin; an app name that looks like a key is dropped; the technical channel (source) stays
- old rows: client backfilled from source
- GET /v1/tasks filters: submitter, client, to=inbox:<name> | worker:<id> (worker that has it or it is pinned
  to), before; bad 'to' -> 400
- GET /v1/facets: me, submitters (with their clients), clients, inbox targets - all from the data
- /admin: two-column stream page; font sizes only 12/13/14/16/20; no box-shadow; no 会话信箱 block, no
  title field, no hard-coded Coordinator/副Coordinator buttons; filters 全部 / 我发的 / 下单人 / 下单端 / 发给谁; new-items pill
In-process on a temp DB: never talks to 8787 or any real worker.
"""
import os
import re
import sys
import tempfile
import secrets
from unittest.mock import patch
from pathlib import Path
from page_source import chinese

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from common import config  # noqa: E402
from server import app as appmod  # noqa: E402



def test_client_of() -> None:
    f = appmod.client_of
    assert f("admin", "desktop", "Claude 桌面") == ("web", None)
    assert f("cli", None, None) == ("cli", None)
    assert f("cli", "desktop", "Claude 桌面") == ("desktop", "Claude 桌面")
    assert f("cli", "web", None) == ("cli", None), "web cannot be claimed from outside /admin"
    assert f("mcp", None, "Codex 桌面") == ("desktop", "Codex 桌面")
    assert f("api", None, None) == ("program", None)
    assert f("api", "bogus", None) == ("program", None)
    assert f("cli", "desktop", "sk-abcdefghijklmnopqrstuvwxyz")[1] is None
    assert f("cli", "desktop", "A" * 30)[1] is None
    assert f("cli", "desktop", "<b>x</b>")[1] == "bx/b"
    print("client_of: admin -> 网页 (fixed); cli/mcp/api -> 命令行/桌面端/程序 unless the client says "
          "desktop/cli/program; web not claimable; key-like or odd app names dropped / cleaned")


def test_api() -> None:
    # The standalone test and pytest both start with a private database and fresh credentials.
    with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
            "AGENT_RUNTIME_DB": str(Path(folder) / "test.db"),
            "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1",
            "AGENT_RUNTIME_API_KEY": secrets.token_hex(),
            "AGENT_RUNTIME_WORKER_TOKEN": secrets.token_hex(),
    }), TestClient(appmod.app) as c:
        auth = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}

        def post(**body):
            r = c.post("/v1/tasks", headers=auth, json={"prompt": "do it\nmore"} | body)
            assert r.status_code == 201, r.text
            return r.json()
        a = post(source="admin", client="desktop", submitter="X")
        b = post(source="cli", created_by="cli", submitter="Coordinator", client="desktop", client_app="Claude 桌面")
        d = post(source="cli", created_by="cli", submitter="副Coordinator", client="desktop", client_app="Codex 桌面",
                 kind="inbox", target="ExampleDesk")
        e = post(submitter="script-7")
        f_ = post(source="cli", created_by="cli", submitter="ExampleDesk")
        assert (a["client"], a["client_app"], a["submitter"], a["source"]) == ("web", None, "管理员", "admin")
        assert a["client_label"] == "网页"
        assert (b["client"], b["client_label"], b["source"]) == ("desktop", "Claude 桌面", "cli")
        assert (e["client"], e["client_label"], e["source"]) == ("program", "程序", "api")
        assert (f_["client"], f_["client_label"]) == ("cli", "命令行")
        g = c.get("/v1/tasks/" + d["id"], headers=auth).json()
        assert g["client_label"] == "Codex 桌面" and g["source"] == "cli"
        print("POST /v1/tasks: 网页 (admin, submitter Maintainer), Coordinator（Claude 桌面）, 副Coordinator（Codex 桌面）→ AR1, "
              "script-7（程序）, AR1（命令行）; channel kept separately for the detail view")

        def ids(**q):
            r = c.get("/v1/tasks", headers=auth, params=q)
            assert r.status_code == 200, r.text
            return [t["id"] for t in r.json()["tasks"]]
        assert ids(submitter="Coordinator") == [b["id"]]
        assert set(ids(client="desktop")) == {b["id"], d["id"]}
        assert ids(client="web") == [a["id"]]
        assert ids(to="inbox:AR1") == [d["id"]]
        assert ids(submitter="管理员") == [a["id"]]
        row = c.get("/v1/tasks", headers=auth, params={"submitter": "Coordinator"}).json()["tasks"][0]
        assert row["client_label"] == "Claude 桌面" and "prompt" not in row
        assert c.get("/v1/tasks", headers=auth, params={"to": "nowhere"}).status_code == 400
        assert c.get("/v1/tasks", headers=auth, params={"to": "inbox:"}).status_code == 400
        # worker: the one it is pinned to (or that has it)
        c.post("/w/register", headers={"Authorization": "Bearer " + config.get("AGENT_RUNTIME_WORKER_TOKEN")},
               json={"name": "w", "host": "h", "adapters": ["codex"]})
        p = post(worker_id="h:w")
        assert ids(to="worker:h:w") == [p["id"]]
        newest = c.get("/v1/tasks", headers=auth, params={"limit": 2}).json()["tasks"]
        older = ids(before=newest[-1]["created_at"])
        assert newest[0]["id"] not in older and newest[1]["id"] not in older and len(older) == 4
        # a batch made in one go comes back newest first, also when two share a timestamp
        burst = [post(submitter="批量")["id"] for _ in range(6)]
        assert ids(submitter="批量") == burst[::-1]
        appmod.db.run("UPDATE tasks SET created_at=(SELECT created_at FROM tasks WHERE id=?) WHERE submitter='批量'", burst[0])
        assert ids(submitter="批量") == burst[::-1]
        print("GET /v1/tasks: submitter / client / to=inbox:<name> / to=worker:<id> / before filters; "
              "bad to -> 400; rows carry client_label, no prompt")

        fc = c.get("/v1/facets", headers=auth).json()
        assert fc["me"] == "管理员"
        names = {s["name"]: s for s in fc["submitters"]}
        assert set(names) >= {"管理员", "Coordinator", "副Coordinator", "script-7", "ExampleDesk"}
        assert names["Coordinator"]["clients"] == ["Claude 桌面"] and names["管理员"]["clients"] == ["网页"]
        assert [x["client"] for x in fc["clients"]] == ["desktop", "web", "cli", "program"]
        assert fc["targets"] == ["ExampleDesk"]
        assert c.get("/v1/facets").status_code == 401
        print("GET /v1/facets: me=Maintainer; submitters with their 下单端; clients in fixed order; inbox targets; "
              "needs the key")


def test_migration() -> None:
    with tempfile.TemporaryDirectory() as folder:
        check_migration(Path(folder) / "old.db")


def check_migration(path: Path) -> None:
    # a DB as the an earlier change server left it: tasks with source/submitter, no client columns yet
    db = appmod.DB(str(path))
    for src in ("admin", "cli", "mcp", "api"):
        db.run("""INSERT INTO tasks(id, title, prompt, status, attempt, max_attempts, created_at, priority,
                  kind, source, submitter) VALUES(?, 't', 'p', 'succeeded', 0, 1, '2026-01-01T00:00:00.000000Z',
                  5, 'run', ?, 'x')""", "t_" + src, src)
    db.run("DROP INDEX tasks_facets")
    db.run("ALTER TABLE tasks DROP COLUMN client_app")
    db.run("ALTER TABLE tasks DROP COLUMN client")
    db.conn.close()
    db = appmod.DB(str(path))  # the an earlier change server starts on it
    got = {r["id"]: r["client"] for r in db.all("SELECT id, client FROM tasks")}
    assert got == {"t_admin": "web", "t_cli": "cli", "t_mcp": "desktop", "t_api": "program"}, got
    print("migration: client/client_app added; old rows: admin -> 网页, cli -> 命令行, mcp -> 桌面端, api -> 程序")


def test_page() -> None:
    html = chinese((ROOT / "server" / "static" / "admin.html").read_text())
    for node in ("feedCard", "feed", "fSearch", "fSub", "fProject", "fDays", "fStatus", "fMore",
                 "fMine", "fTo", "fClient", "newPill", "menu", "devCard", "stats"):
        assert f'id="{node}"' in html, node
    for old in ("composer", "tbTo", "tbBody", "tbSend", "bPrompt", "bSend"):
        assert f'id="{old}"' not in html
    assert "function loadOlder()" in html and 'q.set("before"' in html
    assert 'q.set("counts","day")' in html and "tz_offset" not in html      # days are UTC days
    assert 'scroll.scrollTop += same.getBoundingClientRect().top - y' in html
    assert 'class:"feedDay tn"' in html
    assert 'data-v="feed"><span class="lbl">任务</span></button>' in html


if __name__ == "__main__":
    test_client_of()
    test_api()
    test_migration()
    test_page()
    print("example-change test: ok")
