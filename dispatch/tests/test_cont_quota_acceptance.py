"""CONT-QUOTA acceptance (independent, offline).

A chain of continuations of an *automatically routed* order (policy picked subscription Claude, no machine /
executor named) must not wait for ever when the session's original Claude runs out of quota: another usable
executor (same machine, other executor; or another machine) takes the queued continuations one at a time,
keeping task ids, parent links, project, push and permissions, without the old native session id and
without losing the continuation's own request or the last pushed result. A historical machine
preference does not block another eligible station. Explicit executor constraints still apply.

Only public behaviour is used: the REST API (/v1/projects, /v1/clients, /v1/tasks), the worker protocol
(/w/register, /w/lease, /w/tasks/<id>/complete, /w/heartbeat) and an isolated temporary SQLite. The one
direct SQL write sets the stored policy_overridden flags to what databases written by earlier releases hold
(first order false, continuations true), so the scenario does not rely on how a newer release stores them.
All identities, repos, commits and native ids are synthetic. No network, no real machine.

Expected: FAIL on ar-release d6975bb (continuations stay bound to the out-of-quota executor),
PASS once CONT-QUOTA is implemented. The control test passes on both.
"""
import json

import pytest
from fastapi.testclient import TestClient

from sources_util import subscriptions_first  # noqa: F401

ADMIN = {"Authorization": "Bearer admin-cq-synthetic"}
WORKER = {"Authorization": "Bearer worker-cq-synthetic"}
PROJECT = "synth-cq"
REPO = "synth-org/cq-repo"
BASE = "synth/base-line"
CLAUDE_LIMIT = "You've hit your limit · resets 6:20am (America/Los_Angeles)"
ORIGIN = ("one", "claude_code")          # the executor whose quota runs out
CANDIDATES = ("one:w", "one:x", "two:w")  # original worker first: it must not take anything


@pytest.fixture
def rt(tmp_path, monkeypatch, small_sqlite):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "admin-cq-synthetic")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "worker-cq-synthetic")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "cq.db"))
    from server import app as s
    (tmp_path / "cq.db").write_bytes(small_sqlite)
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "cq.db")), raising=False)
    # Sites reuse worker IDs. A simulated open poll must not reserve a
    # continuation for the previous site's worker during the affinity grace.
    monkeypatch.setattr(s, "polling", {})
    c = TestClient(s.app)
    r = c.post("/v1/projects", headers=ADMIN, json={"name": PROJECT})
    assert r.is_success, r.text
    # Admit the synthetic repository without changing project defaults or routing.
    s.project_repositories.grant(s.db, PROJECT, REPO, REPO)
    r = c.post("/v1/clients", headers=ADMIN, json={"name": "synth-bot", "client": "program", "project": PROJECT})
    assert r.is_success, r.text
    key = {"Authorization": "Bearer " + r.json()["key"]}
    # original machine: Claude only (its Claude runs out); a second executor (Codex) on the same machine;
    # another machine with both. One slot each, so "busy" is real.
    register(c, "one", "w", ["claude_code"])
    register(c, "one", "x", ["codex"])
    register(c, "two", "w", ["claude_code", "codex"])
    try:
        yield s, c, key
    finally:
        c.close()
        s.db.conn.close()


def register(c, host, name, adapters):
    r = c.post("/w/register", headers=WORKER, json=dict(host=host, name=name, max_concurrency=1,
                                                         adapters=adapters, features=["slots", "prep"]))
    assert r.is_success, r.text


def lease(c, wid):
    r = c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": wid})
    assert r.is_success, r.text
    return r.json()["task"]


def submit(c, h, **kw):
    r = c.post("/v1/tasks", headers=h, json=kw)
    assert r.is_success, r.text
    return r.json()["id"]


def task(c, h, tid):
    r = c.get(f"/v1/tasks/{tid}", headers=h)
    assert r.is_success, r.text
    return r.json()


def sha_of(tag):
    return (tag.encode().hex() * 40)[:40]


def succeed(c, tid, wid, native, tag):
    """What a worker reports for a run that committed and pushed its branch ar/<id>."""
    sha = sha_of(tag)
    result = {"final_text": f"summary {tag}: done", "branch": f"ar/{tid}", "commit_sha": sha,
              "push": {"pushed": True, "branch": f"ar/{tid}", "commit_sha": sha}}
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id=wid, status="succeeded", result=result, native_session_id=native))
    assert r.is_success and r.json()["ok"], r.text
    return sha


def run_out_of_quota(c, wid="one:w"):
    """A real Claude order on the original worker ends with the CLI's limit message (explicitly pinned:
    it is itself bound and must stay)."""
    q = submit(c, ADMIN, prompt="synthetic pinned job", pin_worker=wid, adapter="claude_code",
               source="admin", priority=0)
    got = lease(c, wid)
    assert (got["id"], got["adapter"]) == (q, "claude_code")
    return q


def report_limit(c, q, wid="one:w"):
    r = c.post(f"/w/tasks/{q}/complete", headers=WORKER, json=dict(
        worker_id=wid, status="failed", error_code="AGENT_FAILED",
        result={"final_text": CLAUDE_LIMIT, "quota_limited": True}))
    assert r.is_success and r.json()["status"] == "queued", r.text


def legacy_flags(s, first, continuations):
    """Stored flags as earlier releases wrote them: first (policy) order false, every continuation true."""
    s.db.run("UPDATE tasks SET policy_overridden=0 WHERE id=?", first)
    for tid in continuations:
        s.db.run("UPDATE tasks SET policy_overridden=1 WHERE id=?", tid)


def test_queued_continuations_move_off_out_of_quota_claude(rt, subscriptions_first):
    s, c, key = rt
    limits = dict(push=True, timeout_s=0, idle_timeout_s=0)
    # 14 successful steps of one session: the first independent, each next one continue_from the previous
    chain, natives, shas, first_lease = [], [], {}, None
    for i in range(1, 15):
        req = f"REQ-{i:02d} change module {i}"
        if i == 1:
            tid = submit(c, key, prompt=req, repo=REPO, base_ref=BASE, **limits)
        else:
            tid = submit(c, key, prompt=req, continue_from=chain[-1], **limits)
        got = lease(c, "one:w")
        assert got and got["id"] == tid and got["adapter"] == "claude_code"
        if i == 1:
            first_lease = got
        else:
            assert got["native_session_id"] == natives[-1]
        natives.append(f"native-one-claude-{i:02d}")
        shas[tid] = succeed(c, tid, "one:w", natives[-1], f"t{i:02d}")
        chain.append(tid)
    root = task(c, key, chain[0])
    assert root["project"] == PROJECT and root["adapter"] == "claude_code" and not root["pin_worker"]

    # Server slots supersede the startup concurrency of a slot-aware worker.
    s.op_set_slots("one", "claude_code", 1)
    q = run_out_of_quota(c)
    # four queued continuations of the same session: 1 <- 14, 2 <- 1, 3 <- 2, 4 <- 13 (a side branch)
    conts, reqs, parents = [], {}, {}
    for n, parent in enumerate([chain[13], None, None, chain[12]], start=1):
        parent = parent or conts[-1]
        reqs_text = f"CONT-REQ-{n} follow-up number {n}"
        tid = submit(c, key, prompt=reqs_text, continue_from=parent, when_busy="wait", **limits)
        conts.append(tid)
        reqs[tid], parents[tid] = reqs_text, parent
    legacy_flags(s, chain[0], chain[1:] + conts)
    assert task(c, key, chain[0])["policy_overridden"] is False
    assert all(task(c, key, t)["policy_overridden"] is True for t in conts)
    before = {t: task(c, key, t) for t in conts}
    session = before[conts[0]]["session_key"]
    assert session and session.startswith("continue:")
    assert all(before[t]["session_key"] == session for t in conts)
    assert len({before[t]["client_key_id"] for t in conts} | {root["client_key_id"]}) == 1

    # The full origin has already released the first turn; later turns stay in order.
    assert before[conts[0]]["handoff_reason"] == "busy"
    assert all(before[tid]["queue_reason"] == "session_busy" for tid in conts[1:])

    # now the original Claude reports its limit (a valid reset in the future)
    report_limit(c, q)
    old_natives = set(natives)
    ran = {}   # (host, adapter) -> natives produced there in this test
    seen = set()
    for n, tid in enumerate(conts, start=1):
        got = [(wid, g) for wid in CANDIDATES if (g := lease(c, wid))]
        assert len(got) == 1, f"continuation {n}: expected exactly one lease, got {[(w, g['id']) for w, g in got]}"
        wid, g = got[0]
        host = wid.split(":")[0]
        assert g["id"] == tid, f"continuation {n} out of order"
        assert tid not in seen
        seen.add(tid)
        assert (host, g["adapter"]) != ORIGIN and wid != "one:w"
        # same order: project, push, limits, permissions and its own work directory
        assert g["project"] == PROJECT
        assert g["push"] is True
        assert (g["timeout_s"], g["idle_timeout_s"]) == (0, 0)
        assert g.get("trusted") == first_lease.get("trusted")
        assert g["repo"] == REPO
        assert tid in (g.get("work_subdir") or tid)
        # never the out-of-quota executor's native conversation
        native = g.get("native_session_id")
        assert native not in old_natives
        if native:
            assert native in ran.get((host, g["adapter"]), set())
        payload = json.dumps(g, ensure_ascii=False)
        # the continuation's own request goes with it
        assert reqs[tid] in g["prompt"]
        # without a resumable conversation, the last usable result / pushed commit of its parent goes with it
        if not native:
            assert shas[parents[tid]] in payload, f"continuation {n}: parent's pushed commit not handed over"
        new_native = f"native-{host}-{g['adapter']}-c{n}"
        ran.setdefault((host, g["adapter"]), set()).add(new_native)
        # No duplicate or skipped turn while this one is active. Its completion
        # immediately makes the next turn eligible, even on another station.
        for other in CANDIDATES:
            if other != wid:
                assert lease(c, other) is None, "a second lease in one round"
        shas[tid] = succeed(c, tid, wid, new_native, f"c{n}")

    # all four done, same ids, parents and project; nothing cancelled; the earlier chain untouched
    for tid in conts:
        t = task(c, key, tid)
        assert t["status"] == "succeeded"
        assert t["continued_from"] == parents[tid]
        assert t["project"] == PROJECT and t["client_key_id"] == root["client_key_id"]
    assert all(task(c, key, t)["status"] == "succeeded" for t in chain)
    # the pinned Claude order keeps its machine and executor and waits for the reset
    pinned = task(c, ADMIN, q)
    assert pinned["status"] == "queued" and pinned["pin_worker"] == "one:w" and pinned["adapter"] == "claude_code"
    for wid in CANDIDATES:
        assert lease(c, wid) is None


def test_prior_machine_pin_keeps_explicit_executor_on_another_host(rt, subscriptions_first):
    """The original machine pin is historical. Only the old order binds a program's executor choice."""
    s, c, key = rt
    root = submit(c, key, prompt="PIN-REQ root", repo=REPO, base_ref=BASE, push=True, timeout_s=0,
                  idle_timeout_s=0, pin_worker="one:w", adapter="claude_code")
    got = lease(c, "one:w")
    assert got["id"] == root and got["adapter"] == "claude_code"
    succeed(c, root, "one:w", "native-pinned-root", "pin-root")
    q = run_out_of_quota(c)
    cont = submit(c, key, prompt="PIN-REQ follow-up", continue_from=root)
    s.db.run("UPDATE tasks SET policy_overridden=1 WHERE id IN (?,?)", root, cont)   # as stored by earlier releases
    assert task(c, key, root)["policy_overridden"] is True
    report_limit(c, q)
    t = task(c, key, cont)
    assert t["status"] == "queued" and t["continued_from"] == root
    assert t["handoff_reason"] == "quota"
    if subscriptions_first:
        destination, adapter = "one:x", "codex"
    else:
        assert lease(c, "one:x") is None
        destination, adapter = "two:w", "claude_code"
    moved = lease(c, destination)
    assert (moved["id"], moved["adapter"]) == (cont, adapter)
    assert not moved["native_session_id"] and "native-pinned-root" not in str(moved)
    assert "PIN-REQ root" in moved["prompt"] and "PIN-REQ follow-up" in moved["prompt"]
    assert "summary pin-root" in moved["prompt"] and "ar/" + root in moved["prompt"]
    # the executor's own probe after the report says it works again: back on the original executor
    later = "2999-01-01T00:00:00+00:00"
    r = c.post("/w/heartbeat", headers=WORKER, json={"worker_id": "one:w", "usage": {
        "claude_code": {"health": "ok", "probed_at": later}}})
    assert r.is_success, r.text
    got = lease(c, "one:w")
    assert got["id"] == q   # the pinned order that waited goes first
    succeed(c, q, "one:w", None, "pin-q")
    assert lease(c, "one:w") is None
    assert s.get_task(cont)["worker_id"] == destination


def test_previous_outputs_on_plain_continuation(rt, monkeypatch):
    s, c, key = rt
    c.post("/w/register", headers=WORKER, json=dict(host="two", name="w", adapters=["claude_code"],
           features=["slots", "prep", "attachments", "previous_outputs"])).raise_for_status()
    root = submit(c, key, prompt="make website", repo=REPO, base_ref=BASE, push=True, adapter="claude_code")
    assert lease(c, "one:w")["id"] == root
    succeed(c, root, "one:w", "native", "root")
    monkeypatch.setattr(s, "check_object", lambda a: None)
    monkeypatch.setattr(s, "attach_view", lambda a, ttl=None: a | {"url": "https://storage.invalid/file"})
    s.db.run("""INSERT INTO attachments(id,task_id,role,name,size,sha256,key,status,created_by,created_at,
                ready_at,expires_at) VALUES('a_1',?,'output','skyreef.zip',10,?,'key','ready','one:w',?,?,?)""",
             root, "a"*64, s.now(), s.now(), s.now(3600))
    q = run_out_of_quota(c)
    cont = submit(c, key, prompt="continue", continue_from=root)
    report_limit(c, q)
    moved = lease(c, "two:w")
    assert moved["id"] == cont and moved["previous_outputs"] == ["a_1"]
    owner = dict(worker_id="two:w", leased_at=moved["leased_at"], attempt=moved["attempt"])
    url = f"/w/tasks/{cont}/previous-outputs"
    assert c.post(url, headers=WORKER, json=owner).json()["files"][0]["name"] == "skyreef.zip"
    assert c.post(url, headers=WORKER, json=owner | {"attempt": 99}).status_code == 409
    s.db.run("UPDATE tasks SET client_key_id='other' WHERE id=?", root)
    assert c.post(url, headers=WORKER, json=owner).json() == {"files": []}
