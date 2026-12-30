"""an earlier change. Synthetic principals, real REST queue, capacity and lease handlers."""
import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

A, B = "alpha:w", "beta:w"
CODE, ALT = "codex", "claude_code"
PROJECT, OTHER = "studio", "lab"
REPO = dict(repo="synthetic/widget", base_ref="release-test", push=True)
OLD = "synthetic-native-alpha"
ALICE, BOB = "alice@example.test", "bob@example.test"


@pytest.fixture
def pool(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "absent"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "isolated.db"))
    monkeypatch.delenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", raising=False)
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "synthetic-admin")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "synthetic-worker")
    from server import app as server

    class Clock(datetime):
        instant = datetime.now(timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)

    monkeypatch.setattr(server, "datetime", Clock)
    monkeypatch.setattr(server, "db", server.DB(":memory:"), raising=False)
    client = TestClient(server.app)
    try:
        p = Pool(client, Clock)
        for project in (PROJECT, OTHER):
            p.request("/v1/projects", name=project)
        for email in (ALICE, BOB):
            p.request("/v1/members", email=email, role="owner", invite=False, projects=[PROJECT, OTHER])
            # an earlier change synthetic web login only. No task, session affinity or queue rows are seeded.
            server.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
                          server.token_hash(email), server.project(), email, server.now(7200))
            web = {"Cookie": server.SESSION_COOKIE + "=" + email, "X-AR-Session": "1"}
            # Client issuance now requires the project lead. Keep that role local to setup.
            server.project_roles.set_lead(server.db, PROJECT, email, None, server.now())
            issued = p.request("/v1/clients", headers=web, name=email.split("@")[0], client="program",
                               project=PROJECT, owner_email=email)
            server.db.run("DELETE FROM project_leads WHERE project=? AND email=?", PROJECT, email)
            p.identities[email] = issued["id"], {"Authorization": "Bearer " + issued["key"]}
        assert p.identities[ALICE][0] != p.identities[BOB][0]
        yield p
    finally:
        client.close()
        server.db.conn.close()


@pytest.fixture(autouse=True)
def associated_repositories(pool):
    """Only the synthetic projects and repositories this acceptance suite exercises."""
    from server import app as s
    for project, repo in ((PROJECT, REPO["repo"]), (PROJECT, "synthetic/elsewhere"), (OTHER, REPO["repo"])):
        s.project_repositories.grant(s.db, project, repo, repo)


class Pool:
    def __init__(self, client, clock):
        self.client = client
        self.clock = clock
        self.online = set()
        self.active = {}
        self.identities = {}

    def request(self, path, method="POST", headers=None, **body):
        token = "synthetic-worker" if path.startswith("/w/") else "synthetic-admin"
        r = self.client.request(method, path, headers=headers or {"Authorization": "Bearer " + token},
                                json=body or None)
        assert r.is_success, (path, r.text)
        return r.json()

    def register(self, wid, *adapters):
        host, name = wid.split(":")
        adapters = adapters or (CODE,)
        data = self.request("/w/register", host=host, name=name, adapters=adapters,
                            features=["slots", "prep"], max_concurrency=1)
        assert data["worker_id"] == wid
        if wid == A and not self.online:
            # Keep both test slots usable by the temporary project.
            for project in ("default", OTHER):
                self.request(f"/v1/projects/{project}/reserved", "PUT", reserved_slots=0)
        self.online.add(wid)
        for adapter in adapters:
            self.request(f"/v1/slots/{host}/{adapter}", "PUT", slots=1)
            self.capacity(wid, adapter, 0, 1)

    def capacity(self, wid, adapter, running, available):
        workers = self.request("/v1/workers", "GET")["workers"]
        worker = next(w for w in workers if w["id"] == wid)
        assert worker["slot_aware"]
        cap = next(e for e in worker["executor_capacity"] if e["adapter"] == adapter)
        assert (cap["total"], cap["running"], cap["available"]) == (1, running, available)

    def advance(self, seconds):
        while seconds:
            step = min(seconds, 60)
            self.clock.instant += timedelta(seconds=step)
            seconds -= step
            for wid in sorted(self.online):
                self.request("/w/heartbeat", worker_id=wid)
            for tid, wid in self.active.items():
                assert self.request(f"/w/tasks/{tid}/renew", worker_id=wid)["ok"]

    def block(self, reason):
        if reason == "offline":
            stopped = self.request("/w/offline", worker_id=A)["tasks_requeued"]
            self.online.remove(A)
            for tid in stopped:
                assert self.active.pop(tid) == A
        else:
            self.request("/w/heartbeat", worker_id=A, usage={CODE: {"health": reason}})

    def submit(self, actor=ALICE, project=PROJECT, prompt="synthetic job", **kw):
        key_id, headers = self.identities[actor]
        task = self.request("/v1/tasks", headers=headers, prompt=prompt, project=project,
                            resource_class="light", **kw)
        assert key_id and (task["client_key_id"], task["project"]) == (key_id, project)
        return task["id"]

    def queue_view(self, tid):
        detail = self.request("/v1/tasks/" + tid, "GET")
        rows = self.request("/v1/tasks", "GET")["tasks"]
        row, = [t for t in rows if t["id"] == tid]
        for key in ("status", "queue_reason", "queue_reason_text", "expected_worker_id"):
            assert row[key] == detail[key]
        assert row["status"] == "queued" and row["queue_reason_text"]
        return row

    def queued(self, tid, reason=None):
        row = self.queue_view(tid)
        if reason:
            assert row["queue_reason"] == reason
        else:
            assert row["queue_reason"] and row["queue_reason"] != "awaiting_lease"
        return row

    def poll(self, wid):
        return self.request("/w/lease?wait=0", worker_id=wid)["task"]

    def take(self, wid, tid, adapter=CODE):
        task = self.poll(wid)
        assert task and (task["id"], task["adapter"]) == (tid, adapter), task
        assert tid not in self.active
        self.active[tid] = wid
        return task

    def transfer(self, wid, tid, adapter=CODE):
        view = self.queue_view(tid)
        task = self.poll(wid)
        assert (view["queue_reason"], task and task["id"]) == ("awaiting_lease", tid)
        assert view["expected_worker_id"] in (None, wid)
        assert task["adapter"] == adapter
        migrated(task)
        assert tid not in self.active
        self.active[tid] = wid
        return task

    def finish(self, tid, native=None, push=None):
        self.request(f"/w/tasks/{tid}/complete", worker_id=self.active.pop(tid),
                     status="succeeded", native_session_id=native, result={"push": push} if push else {})
        self.advance(1)

    def parent(self, **kw):
        tid = self.submit(**REPO, **kw)
        task = self.take(A, tid)
        if "session" not in kw:
            branch(task)
        self.finish(tid, OLD)
        return tid

    def fill(self, wid=A):
        tid = self.submit(pin_worker=wid, adapter=CODE, priority=1)
        self.take(wid, tid)
        self.capacity(wid, CODE, 1, 0)
        return tid


def branch(task, project=PROJECT, repo=REPO["repo"]):
    # Worker protocol: push=true selects ar/<project>-<task> from work_subdir.
    # A continuation starts from its parent's delivery, everything else from the declared base.
    start = task.get("start_from", {}).get("commit", REPO["base_ref"])
    assert (task["repo"], task["base_ref"]) == (repo, start)
    assert task["work_subdir"] == f"projects/{project}/" + task["id"]
    assert task["push"] is True
    return "ar/" + "-".join(task["work_subdir"].split("/")[1:])


def migrated(task):
    assert not task.get("native_session_id") and OLD not in json.dumps(task)
    branch(task)


@pytest.mark.parametrize("same_host,retry", [(False, False), (True, False), (False, True)],
                         ids=["cross-host", "same-host-switch", "requeued"])
def test_busy_origin_releases_immediately(pool, same_host, retry):
    p = pool
    dest, adapter = (A, ALT) if same_host else (B, CODE)
    p.register(A)
    parent = p.parent()
    if same_host:
        p.register(A, CODE, ALT)
    else:
        p.register(B)
    if retry:
        child = p.submit(continue_from=parent)
        assert p.take(A, child)["native_session_id"] == OLD
        p.advance(1000)
        p.block("offline")
        p.register(A)
        busy = p.fill()
    else:
        busy = p.fill()
        child = p.submit(continue_from=parent)
    # A portable continuation can use a free subscription immediately, even on another adapter.
    p.capacity(A, CODE, 1, 0)
    p.capacity(dest, adapter, 0, 1)
    assert p.queued(child, "awaiting_lease")["handoff_reason"] == "busy"
    p.transfer(dest, child, adapter)
    p.finish(busy)
    p.advance(900)
    p.capacity(A, CODE, 0, 1)
    assert p.poll(A) is None
    p.register("gamma:w")
    assert p.poll("gamma:w") is None


def test_original_recovers_first(pool):
    p = pool
    p.register(A)
    parent = p.parent()
    p.register(B)
    busy = p.fill()
    child = p.submit(continue_from=parent)
    p.advance(899)
    p.capacity(A, CODE, 1, 0)
    p.capacity(B, CODE, 0, 1)
    # There is an offer, but no claim. The original worker may still take it with its own session.
    assert p.queued(child, "awaiting_lease")["expected_worker_id"] == B
    p.finish(busy)
    p.capacity(A, CODE, 0, 1)
    p.queued(child, "awaiting_lease")
    task = p.take(A, child)
    assert task["native_session_id"] == OLD
    branch(task)
    assert p.poll(B) is None


@pytest.mark.parametrize("reason", ["quota", "auth", "missing", "offline"])
def test_immediate_transfer(pool, reason):
    p = pool
    p.register(A)
    parent = p.parent()
    p.register(B)
    p.block(reason)
    worker = next(w for w in p.request("/v1/workers", "GET")["workers"] if w["id"] == A)
    assert worker["slot_available"] == 0
    child = p.submit(continue_from=parent)
    p.capacity(B, CODE, 0, 1)
    p.transfer(B, child)
    p.register("gamma:w")
    assert p.poll("gamma:w") is None


def test_quota_switch_on_same_host(pool):
    p = pool
    p.register(A)
    parent = p.parent()
    p.register(A, CODE, ALT)
    p.block("quota")
    p.capacity(A, CODE, 0, 0)
    p.capacity(A, ALT, 0, 1)
    p.transfer(A, p.submit(continue_from=parent), ALT)


def test_independent_soft_preference(pool):
    p = pool
    p.register(A)
    p.parent()
    p.register(B)
    p.fill()
    tid = p.submit(**REPO)
    p.queued(tid, "awaiting_lease")
    migrated(p.take(B, tid))


def test_running_predecessor(pool):
    p = pool
    p.register(A)
    parent = p.parent()
    first = p.submit(continue_from=parent)
    p.take(A, first)
    p.request(f"/w/tasks/{first}/events", worker_id=A, events=[dict(kind="started", payload={})])
    p.advance(1)
    p.register(B)
    child = p.submit(continue_from=first, when_busy="wait")
    p.advance(901)
    assert p.request("/v1/tasks/" + first, "GET")["status"] == "running"
    p.queued(child, "session_busy")
    assert p.poll(B) is None


@pytest.mark.parametrize("binding", ["pin", "private", "named"])
def test_hard_binding(pool, binding):
    p = pool
    p.register(A)
    if binding == "private":
        p.request("/v1/machines/alpha/pool", "PUT", state="private", members=[ALICE])
        parent = p.parent(pin_worker=A)
    elif binding == "named":
        p.request(f"/v1/projects/{PROJECT}/sessions", name="desk", display_name="Synthetic Desk",
                  worker_id=A, adapter=CODE, role="review")
        parent = p.parent(session="desk")
    p.register(B)
    busy = p.fill()
    tid = p.submit(pin_worker=A) if binding == "pin" else p.submit(continue_from=parent)
    p.advance(901)
    assert p.queued(tid)["expected_worker_id"] == (None if binding == "private" else A)
    assert p.poll(B) is None
    p.finish(busy)
    p.take(A, tid)


@pytest.mark.parametrize("limit", ["project", "slot", "quota"])
def test_transfer_respects_limits(pool, limit):
    p = pool
    p.register(A)
    parent = p.parent()
    p.register(B)
    p.fill()
    if limit == "project":
        p.request(f"/v1/projects/{PROJECT}/concurrency", "PUT", concurrency_limit=1)
    elif limit == "slot":
        p.fill(B)
    else:
        p.request("/w/heartbeat", worker_id=B, usage={CODE: {"health": "quota"}})
    child = p.submit(continue_from=parent)
    p.advance(901)
    p.capacity(B, CODE, int(limit == "slot"), int(limit == "project"))
    if limit == "project":
        # The concurrency limit gives another project first choice, then lets this one borrow an idle slot.
        from server import app as s
        other = p.request("/v1/tasks", headers={"Cookie": s.SESSION_COOKIE + "=" + ALICE, "X-AR-Session": "1"},
                          project=OTHER, prompt="competing project", resource_class="light", priority=9)["id"]
        p.queued(child, "awaiting_lease")
        p.take(B, other)
        assert p.poll(B) is None
        p.finish(other)
        p.transfer(B, child)
        return
    p.queued(child, "slots_full")
    assert p.poll(B) is None


def published_step(p, sha, *, pushed=True, native=OLD, **order):
    fields = {} if "continue_from" in order else REPO
    tid = p.submit(**(fields | order))
    task = p.take(A, tid)
    ref = branch(task, order.get("project", PROJECT), order.get("repo", REPO["repo"]))
    p.finish(tid, native, dict(pushed=pushed, branch=ref, commit_sha=sha))
    return tid, ref


def handoff(p, parent, reason):
    p.register(B)
    p.block(reason)
    p.capacity(A, CODE, 0, 0)
    child = p.submit(continue_from=parent)
    p.capacity(B, CODE, 0, 1)
    task = p.transfer(B, child)
    p.register("gamma:w")
    assert p.poll("gamma:w") is None
    return task


def labelled_refs(value, label=""):
    """Accept prose or structured references. Keep labels local to each record or line."""
    if isinstance(value, dict):
        words = " ".join(v for v in value.values() if isinstance(v, str) and len(v) < 80
                         and not re.search(r"ar/|[0-9a-f]{40}|\n", v))
        for key, item in value.items():
            yield from labelled_refs(item, f"{label} {words} {key}")
    elif isinstance(value, list):
        for item in value:
            yield from labelled_refs(item, label)
    elif isinstance(value, str):
        heading = ""
        for line in value.splitlines():
            if re.search(r"ar/|[0-9a-f]{40}", line):
                yield f"{label} {heading} {line}".lower(), line
            elif line.strip():
                heading = line


@pytest.mark.parametrize("gap,reason", [(False, "quota"), (True, "offline")],
                         ids=["direct", "nearest-pushed"])
def test_fork_references(pool, gap, reason):
    p = pool
    p.register(A)
    root, _ = published_step(p, "a" * 40)
    target, ref = published_step(p, "b" * 40, continue_from=root)
    if gap:
        target, unpublished = published_step(p, "c" * 40, continue_from=target, pushed=False)
    # More recent success in the same session, but on a different path.
    sibling, other_ref = published_step(p, "d" * 40, continue_from=root)
    task = handoff(p, target, reason)
    assert branch(task) not in (ref, other_ref)
    payload = json.dumps(task)
    assert "c" * 40 not in payload
    if gap:
        assert unpublished not in payload
    records = list(labelled_refs(task))
    baseline = [label for label, line in records if "b" * 40 in line or ref in line]
    progress = [label for label, line in records if "d" * 40 in line or other_ref in line]
    assert baseline and progress, (target, sibling, records)
    primary = r"父单|父任务|祖先|上游|基线|起点|parent|ancestor|baseline|base.ref|starting.point"
    recent = r"兄弟|其他步骤|其它步骤|其他任务|最近|最新|旁支|sibling|other|recent|latest"
    assert any(re.search(primary, label) for label in baseline), baseline
    for label in progress:
        # "Other step (not the parent)" is an explicit distinction too.
        role = re.sub(r"(?:非|不是|并非|not (?:the )?)(?:直接|direct )?(?:" + primary + ")", "", label)
        assert re.search(recent, label) and not re.search(primary, role), label


# Vary exactly one dimension while reusing the same conversation. The personal
# key is entitled to both projects, so a project mismatch cannot hide behind ACLs.
SCOPES = [pytest.param({"actor": BOB}, id="identity"),
          pytest.param({"project": OTHER}, id="project"),
          pytest.param({"repo": "synthetic/elsewhere"}, id="repo")]
FOREIGN = "foreign-only-context"
THREAD = "shared-synthetic-thread"


def assert_isolated(task, foreign_ref):
    payload = json.dumps(task)
    assert not task.get("native_session_id")
    for marker in (OLD, FOREIGN, foreign_ref, "e" * 12):
        assert marker not in payload, marker


@pytest.mark.parametrize("scope", SCOPES)
def test_no_foreign_native_on_original_worker(pool, scope):
    p = pool
    p.register(A)
    parent, ref = published_step(p, "e" * 40, session_key=THREAD, prompt=FOREIGN)
    # continue_from cannot explicitly change project. Exercise that boundary
    # through a valid independent order with the identical session key.
    link = {"session_key": THREAD} if "project" in scope else {"continue_from": parent}
    from server import app as s
    actor = scope.get("actor", ALICE)
    body = dict(REPO, project=PROJECT, prompt="attempt", resource_class="light") | scope | link
    body.pop("actor", None)
    r = p.client.post("/v1/tasks", headers=p.identities[actor][1], json=body)
    expected = ((404, "NOT_FOUND") if "actor" in scope else
                (400, "PROJECT_MISMATCH") if "project" in scope else (400, "CONTINUATION_REPO_MISMATCH"))
    assert (r.status_code, r.json()["error_code"]) == expected
    assert_isolated(r.json(), ref)
    assert s.db.all("SELECT id FROM tasks") == [{"id": parent}]
    assert p.poll(A) is None


@pytest.mark.parametrize("scope", SCOPES)
def test_handoff_excludes_foreign_history(pool, scope):
    p = pool
    p.register(A)
    # The most recent success on this key is out of scope. Its native and
    # history must not displace the explicitly selected, in-scope parent.
    from server import app as s
    root, _ = published_step(p, "a" * 40, native=None)
    parent, ref = published_step(p, "b" * 40, continue_from=root, native=None)
    foreign, foreign_ref = published_step(p, "e" * 40, prompt=FOREIGN, **scope)
    # Simulate pre-upgrade mixed rows and a native mapping from the wrong turn.
    key = s.get_task(parent)["session_key"]
    s.db.run("UPDATE tasks SET session_key=? WHERE id=?", key, foreign)
    s.db.run("UPDATE sessions SET native_session_id=? WHERE session_key=?", OLD, key)
    task = handoff(p, parent, "quota")
    assert_isolated(task, foreign_ref)
    payload = json.dumps(task)
    assert foreign not in payload
    assert "b" * 40 in payload or ref in payload
