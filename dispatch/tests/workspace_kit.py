"""Shared pieces of the ROAN IDE local project tests (docs/ide-workspace.md)."""
import hashlib

import httpx

from test_task_result_usage import ADMIN, TWO, WORKER

FEATURES = ["attachments", "workspace_v1"]
HEAD, NEW = "1" * 40, "2" * 40


def key(s, name, project="demo"):
    token = s.issue_client_key(name, "submitter", "desktop", None, None, project=project)[1]
    return {"Authorization": "Bearer " + token}


def setup(s, c, *, capable=True, **project):
    r = c.post("/v1/projects", headers=ADMIN, json=dict(name="demo") | project)
    assert r.status_code == 201, r.text
    if capable:
        register(c)
    return key(s, "ide"), key(s, "peer")


def register(c, host="two", features=FEATURES):
    r = c.post("/w/register", headers=WORKER, json=dict(host=host, name="w", max_concurrency=2,
               adapters=["claude_code", "codex"], features=features))
    assert r.is_success, r.text


def upload(c, headers, data=b"bundle", name="workspace.bundle", **extra):
    r = c.post("/v1/attachments", headers=headers, json=dict(name=name, size=len(data), mime="application/x-git-bundle",
               sha256=hashlib.sha256(data).hexdigest()) | extra)
    assert r.status_code == 201, r.text
    a = r.json()
    assert httpx.put(a["upload"]["url"], content=data, headers=a["upload"]["headers"]).is_success
    r = c.post(f"/v1/attachments/{a['id']}/complete", headers=headers)
    assert r.is_success, r.text
    return a


def field(aid, head=HEAD, branch="main", repo=None):
    return dict(attachment_id=aid, head=head, branch=branch, repo=repo)


def submit(c, headers, workspace=None, expect=None, **extra):
    body = dict(prompt="做一个游戏", project="demo") | extra
    if workspace is not None:
        body["workspace"] = workspace
    r = c.post("/v1/tasks", headers=headers, json=body)
    assert (r.status_code == expect if expect else r.is_success), r.text
    return r.json()


def poll(c, wid=TWO, features=FEATURES, **extra):
    r = c.post("/w/lease?wait=0", headers=WORKER, json=dict(worker_id=wid, features=features) | extra)
    assert r.is_success, r.text
    return r.json()["task"]


def lease_of(task, wid=TWO):
    return dict(worker_id=wid, attempt=task["attempt"], leased_at=task["leased_at"])


def send(c, task, data=b"result", wid=TWO):
    """Upload a result bundle for this lease -> attachment id."""
    own = lease_of(task, wid)
    root = f"/w/tasks/{task['id']}/workspace"
    r = c.post(root, headers=WORKER, json=own | dict(name="result.bundle", size=len(data), mime="application/x-git-bundle",
               sha256=hashlib.sha256(data).hexdigest()))
    assert r.status_code in (200, 201), r.text
    a = r.json()
    if a.get("upload"):
        assert httpx.put(a["upload"]["url"], content=data, headers=a["upload"]["headers"]).is_success
        r = c.post(f"{root}/{a['id']}/complete", headers=WORKER, json=own)
        assert r.is_success, r.text
    return a["id"]


def report(c, task, state, wid=TWO, expect=200, **extra):
    r = c.post(f"/w/tasks/{task['id']}/workspace/report", headers=WORKER, json=lease_of(task, wid) | dict(state=state) | extra)
    assert r.status_code == expect, r.text
    return r.json()


def complete(c, task, status="succeeded", wid=TWO, **extra):
    r = c.post(f"/w/tasks/{task['id']}/complete", headers=WORKER, json=dict(worker_id=wid, status=status) | extra)
    assert r.is_success, r.text


def view(c, headers, tid):
    r = c.get(f"/v1/tasks/{tid}", headers=headers)
    assert r.is_success, r.text
    return r.json()
