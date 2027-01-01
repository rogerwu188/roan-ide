"""Answers kept in memory (server/db_facts.py, worker_poll.py, route_index.py) are those the database would give now."""
import random
import re
import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from server import app as s
from server import db_facts, route_index, worker_poll
from test_task_append import (ADMIN, WORKER, append, claim, new_key, open_channel, rt, submit, wact)  # noqa: F401


@pytest.fixture
def db(tmp_path):
    base = s.DB(str(tmp_path / "db"))
    base.conn.executescript("""CREATE TABLE x_a(id INTEGER PRIMARY KEY, n INTEGER);
        CREATE TABLE x_b(id INTEGER PRIMARY KEY, n INTEGER); CREATE TABLE x_c(id INTEGER PRIMARY KEY, n INTEGER);
        CREATE VIEW x_view AS SELECT n FROM x_c;
        CREATE TRIGGER x_t AFTER UPDATE ON x_a BEGIN UPDATE x_b SET n=NEW.n WHERE id=NEW.id; END;
        INSERT INTO x_a VALUES(1,1); INSERT INTO x_b VALUES(1,1); INSERT INTO x_c VALUES(1,1)""")
    base.asked = []
    yield base
    base.conn.close()


def ask(db, table):
    def find():
        db.asked.append(table)
        return db.one(f"SELECT n FROM {table}")["n"]
    return db.fact(("n", table), find)


def test_only_a_write_to_its_tables_drops_an_answer(db):
    assert [ask(db, t) for t in ("x_b", "x_c", "x_view")] * 2 == [1] * 6 and len(db.asked) == 3
    db.run("UPDATE x_b SET n=2")
    assert [ask(db, t) for t in ("x_b", "x_c", "x_view")] == [2, 1, 1] and db.asked[3:] == ["x_b"]
    db.run("UPDATE x_a SET n=3")            # by its trigger
    assert ask(db, "x_b") == 3
    db.run("UPDATE x_c SET n=4")            # under the view
    assert ask(db, "x_view") == 4 and ask(db, "x_c") == 4
    db.run("WITH w AS (SELECT 5 v) UPDATE x_c SET n=(SELECT v FROM w)")
    assert ask(db, "x_c") == 5
    db.conn.executescript("UPDATE x_c SET n=6; UPDATE x_b SET n=6")
    assert ask(db, "x_c") == ask(db, "x_b") == 6
    db.run("ALTER TABLE x_c RENAME TO x_d")
    db.run("CREATE TABLE x_c(n INTEGER)")
    db.run("INSERT INTO x_c VALUES(7)")
    assert ask(db, "x_c") == 7


def test_nothing_of_a_transaction_is_kept_before_its_commit(db):
    assert ask(db, "x_c") == ask(db, "x_b") == 1
    seen = []
    with pytest.raises(KeyError):
        with db.conn.transaction():
            db.run("UPDATE x_c SET n=9")
            assert ask(db, "x_c") == 9 and ask(db, "x_b") == 1
            t = threading.Thread(target=lambda: seen.append(ask(db, "x_c")))
            t.start(), t.join()
            raise KeyError
    assert seen == [1] and ask(db, "x_c") == 1
    with db.conn.transaction():
        db.run("UPDATE x_c SET n=8")
    assert ask(db, "x_c") == 8
    db.conn.execute("SAVEPOINT x")
    db.run("UPDATE x_c SET n=10")
    assert ask(db, "x_c") == 10
    db.conn.execute("ROLLBACK TO x")
    db.conn.execute("RELEASE x")
    assert ask(db, "x_c") == 8


def test_a_commit_during_the_read_makes_the_answer_old(db):
    def slow():
        n = db.one("SELECT n FROM x_c")["n"]
        db.run("UPDATE x_c SET n=n+1")      # as another thread would, between the read and the keeping
        return n
    assert db.fact(("n", "x_c"), slow) == 1
    assert ask(db, "x_c") == 2


def test_an_older_state_is_neither_used_nor_kept(db):
    with db.conn.reading():
        assert ask(db, "x_c") == 1
        t = threading.Thread(target=lambda: db.run("UPDATE x_c SET n=2"))
        t.start(), t.join()
        assert ask(db, "x_c") == 1
    assert ask(db, "x_c") == 2


def test_another_process_is_noticed(db, monkeypatch):
    assert ask(db, "x_c") == 1
    other = sqlite3.connect(db.path)
    with other:
        other.execute("UPDATE x_c SET n=2")
    other.close()
    monkeypatch.setattr(db_facts, "LOOK_S", -1)
    assert ask(db, "x_c") == 2


def test_first_request_after_health_needs_no_build(monkeypatch):
    index = s.app.router.middleware_stack
    monkeypatch.setattr(index, "snapshot", None)
    monkeypatch.setattr(index, "build", lambda: pytest.fail("cold route index"))
    client = TestClient(s.app)
    assert client.get("/healthz").status_code == 200
    assert client.get("/w/none/such").status_code == 404


def test_the_index_leaves_every_route_that_matches():
    index, rng = route_index.RouteIndex(s.app.router), random.Random(1)
    index.build()
    snapshot = index.snapshot
    paths = {"/", "//", "/nothing", "/healthz/", "/v1//tasks"}
    for route in snapshot.routes:
        for c in (route.effective_route_contexts() if hasattr(route, "effective_route_contexts") else [route]):
            path = re.sub(r"\{[^}]*\}", rng.choice(("abc", "tasks", "a/b")), (getattr(c, "starlette_route", None) or c).path)
            paths |= {path, path + "/", path + "/x", path.rsplit("/", 1)[0] or "/"}

    def found(routes, scope):
        out = []
        for r in routes:
            match, _ = r.matches(dict(scope))
            if match.value:
                # Cold and indexed includes have private locks but retain
                # the same inclusion context and matching order.
                out.append((id(getattr(r, "include_context", r)), match))
        return out
    sizes = []
    for path in paths:
        for method in ("GET", "POST"):
            scope = dict(type="http", method=method, path=path, headers=[], query_string=b"", root_path="")
            few = snapshot.view(index.router, path).routes
            sizes.append(len(few))
            expected = found(snapshot.routes, scope)
            assert found(few, scope) == expected, (method, path)
            cold = route_index._scan(index.router, scope)
            assert found(cold.routes, scope) == expected, (method, path)
    scope = dict(type="http", method="GET", path="/healthz", headers=[], query_string=b"", root_path="")
    assert found(snapshot.view(index.router, "/healthz").routes, scope) == found(snapshot.routes, scope) != []
    assert sum(sizes) / len(sizes) < len(snapshot.routes) / 4
    c = TestClient(s.app)
    assert c.get("/healthz").status_code == 200 and c.put("/healthz").status_code == 405
    assert c.get("/w/none/such").status_code == 404


@pytest.fixture
def order(rt, monkeypatch):  # noqa: F811
    """A running order with its channel open -> (poll, how many polls the short way answered)."""
    s, c, now = rt
    _, h = new_key(c)
    tid = submit(c, h)["id"]
    task = claim(c, tid)
    open_channel(c, tid, task)
    short, real = [], worker_poll.nothing_new
    monkeypatch.setattr(worker_poll, "nothing_new", lambda *a: short.append(real(*a)) or short[-1])
    return s, c, h, tid, task, short


def test_a_quiet_poll_is_answered_as_the_endpoint_does(order, monkeypatch):
    s, c, h, tid, task, short = order
    a = wact(c, tid, task, action="poll")
    monkeypatch.setattr(worker_poll, "nothing_new", lambda *a: False)
    b = wact(c, tid, task, action="poll")
    assert short == [True] and (a.status_code, a.json()) == (b.status_code, b.json())
    assert a.headers["content-type"] == b.headers["content-type"]


def test_a_message_goes_the_ordinary_way(order):
    s, c, h, tid, task, short = order
    assert wact(c, tid, task, action="poll").json()["items"] == []
    assert append(c, h, tid, "more").is_success
    assert len(wact(c, tid, task, action="poll").json()["items"]) == 1 and short == [True, False]


@pytest.mark.parametrize("change", ["wrong token", "other worker", "other attempt", "cancelled", "expired", "removed",
                                    "own token", "key gone", "sealed", "not json", "no action"])
def test_what_the_short_way_must_refuse(order, change):
    """Each of these is asked right after a poll that was answered the short way, so with everything kept."""
    s, c, h, tid, task, short = order
    path, headers = f"/w/tasks/{tid}/append", dict(WORKER)
    body = dict(worker_id="one:w", attempt=task["attempt"], leased_at=task["leased_at"], action="poll")
    assert c.post(path, headers=headers, json=body).json() == {"open": True, "items": []} and short == [True]
    if change == "wrong token":
        headers["Authorization"] = "Bearer nothing"
    elif change == "other worker":
        body["worker_id"] = "two:w"
    elif change == "other attempt":
        body["attempt"] += 1
    elif change == "cancelled":
        s.db.run("UPDATE tasks SET status='cancelled' WHERE id=?", tid)
    elif change == "expired":
        s.db.run("UPDATE tasks SET lease_expires_at='2000-01-01T00:00:00.000000Z' WHERE id=?", tid)
    elif change == "removed":
        s.db.run("INSERT INTO removed_workers(worker_id,at) VALUES('one:w',?)", s.now())
    elif change == "own token":     # from now on the shared token is not this worker's any more
        s.db.run("INSERT INTO worker_tokens(token_hash,worker_id,created_at) VALUES('x','one:w',?)", s.now())
    elif change == "key gone":
        s.db.run("UPDATE client_keys SET revoked_at=?", s.now())
    elif change == "sealed":
        assert wact(c, tid, task, action="seal").is_success
    elif change == "no action":
        del body["action"]
    if change == "not json":
        r = c.post(path, headers={**headers, "Content-Type": "application/json"}, content=b"{")
    else:
        r = c.post(path, headers=headers, json=body)
    assert True not in short[1:]
    if change in ("wrong token", "own token"):
        assert r.status_code == 401
    elif change in ("removed", "sealed", "key gone"):
        assert r.json() != {"open": True, "items": []} or change == "removed"
    else:
        assert r.status_code >= 400


def test_the_sessions_of_many_orders_as_one_by_one(rt):  # noqa: F811
    s, c, now = rt
    rng, times = random.Random(3), [now(-86400 * d) for d in (0, 1, 6, 8, 30)]
    with s.db.conn.transaction():
        for i in range(12):
            s.db.run("INSERT INTO project_sessions(project,name,worker_id,adapter,created_at,last_task_at,closed_at) VALUES('p',?,'one:w','codex',?,?,?)",
                     f"t_{i:016x}" if i % 2 else f"s{i}", rng.choice(times), rng.choice(times), rng.choice([None, None, times[0]]))
        for i in range(200):
            key = rng.choice([None, "k1", "k2", s.ps_key("p", "s0"), s.ps_key("p", "s2"), f"solo{i}"])
            s.db.run("""INSERT INTO tasks(id,kind,adapter,prompt,status,project,psession,session_key,worker_id,created_at,started_at,finished_at)
                        VALUES(?,'run','codex','x',?,?,?,?,?,?,?,?)""", f"t_{i:016x}",
                     rng.choice(["succeeded", "failed", "queued"]) if key != "k2" else "succeeded", rng.choice(["p", "q", None]),
                     rng.choice([None, "s4", "s6"]), key, rng.choice(["one:w", None]), rng.choice(times), rng.choice(times),
                     rng.choice(times))
    rows = s.db.all("SELECT * FROM tasks WHERE status!='queued'")
    together = s.sessions_keep(rows)
    answers = [s.session_keeps(t) for t in rows]
    assert [together(t) for t in rows] == answers and {True, False} == set(answers)


def test_nested_routes_remain_live_until_atomic_switch(monkeypatch):
    from fastapi import APIRouter, Depends, FastAPI, Header, WebSocket
    from server import background

    def mark(x_mark: str = Header()):
        return x_mark

    app = FastAPI()
    parent, child = APIRouter(), APIRouter()

    @child.get("/item/{n}")
    def item(n: int, m=Depends(mark)):
        return [n, m]

    @child.websocket("/ws")
    async def events(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("ok")
        await websocket.close()

    @child.get("/unrelated")
    def other():
        return "other"

    parent.include_router(child, prefix="/v1")
    app.include_router(parent, prefix="/tenant/{tenant}", dependencies=[Depends(mark)])

    @app.post("/tenant/{tenant}/v1/item/{n}")
    def later():
        return "post"

    def observe():
        with TestClient(app, follow_redirects=False) as client:
            answers = []
            for method, path, headers in (
                ("GET", "item/2", {}), ("GET", "item/2", {"x-mark": "m"}),
                ("GET", "item/2/", {}), ("GET", "item/abc", {}),
                ("GET", "bad", {}), ("PUT", "item/2", {}), ("POST", "item/2", {})
            ):
                r = client.request(method, "/tenant/t/v1/" + path, headers=headers)
                answers.append((r.status_code, r.content, r.headers.get("allow"), r.headers.get("location")))
            with client.websocket_connect("/tenant/t/v1/ws", headers={"x-mark": "m"}) as ws:
                answers.append(ws.receive_text())
            return answers

    expected = observe()
    route_index.install(app)
    index = app.router.middleware_stack
    assert index.snapshot is None and observe() == expected
    entered, release, stop = threading.Event(), threading.Event(), threading.Event()
    original = route_index._resolve

    def pause(branch, checkpoint):
        if branch.original_router is child:
            entered.set()
            assert release.wait(15)
        original(branch, checkpoint)

    monkeypatch.setattr(route_index, "_resolve", pause)
    job = background._pool.submit(index.build, stop)
    try:
        assert entered.wait(10)
        assert observe() == expected and index.snapshot is None
    finally:
        release.set()
        job.result(15)
    assert index.snapshot is not None and observe() == expected

    @child.get("/more")
    def added():
        return True

    assert TestClient(app).get("/tenant/t/v1/more", headers={"x-mark": "m"}).json() is True
