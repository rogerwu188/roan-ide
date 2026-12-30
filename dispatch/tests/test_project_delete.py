"""Use an earlier change's throwaway database and test credentials."""

import pytest

from test_case_48_project_display_name import ADMIN, LABEL, create, login, rename, runtime  # noqa: F401


def test_archive_restore(runtime):
    s, c = runtime
    key = create(c, LABEL)["name"]
    path = "/v1/projects/" + key
    owner = login(s, c, "owner", [key])
    client = c.post("/v1/clients", headers=ADMIN, json=dict(name="测试", project=key)).json()
    auth = {"Authorization": "Bearer " + client["key"]}
    s.db.run("INSERT INTO project_sessions(project,name,worker_id,adapter) VALUES(?,?,?,?)", key, "dev", "w", "codex")
    task = c.post("/v1/tasks", headers=auth, json={"prompt": "hello"}).json()
    s.op_cancel(task["id"])
    receipts = s.db.all("SELECT * FROM receipts WHERE task_id=? ORDER BY rowid", task["id"])
    assert receipts
    for headers in (owner, auth):
        assert c.delete(path, headers=headers).status_code == 403
        assert c.get(path + "/deletion-info", headers=headers).status_code == 403
        assert c.get("/v1/projects/archived", headers=headers).status_code == 403
        assert c.post(path + "/restore", headers=headers).status_code == 403
    info = c.get(path + "/deletion-info", headers=ADMIN).json()
    assert info["display_name"] == LABEL
    assert [info[k] for k in ("tasks", "clients", "sessions")] == [1, 1, 1]
    assert c.delete(path, headers=ADMIN, params={"display_name": key}).status_code == 409
    assert c.delete(path, headers=ADMIN, params={"display_name": LABEL}).json()["archived"]
    assert [p["name"] for p in c.get("/v1/projects", headers=ADMIN).json()["projects"]] == ["default"]
    assert c.get("/v1/projects", headers=owner).json()["projects"] == []
    assert c.get("/v1/projects/archived", headers=ADMIN).json()["projects"][0]["name"] == key
    assert c.get("/v1/tasks/" + task["id"], headers=ADMIN).json()["status"] == "cancelled"
    assert s.db.all("SELECT * FROM receipts WHERE task_id=? ORDER BY rowid", task["id"]) == receipts
    assert c.get("/v1/me", headers=auth).json()["error_code"] == "PROJECT_DELETED"
    assert c.post("/v1/tasks", headers=auth, json={"prompt": "hi"}).json()["error_code"] == "PROJECT_DELETED"
    other = create(c, LABEL)["name"]
    assert c.post(path + "/restore", headers=ADMIN).json()["error_code"] == "PROJECT_EXISTS"
    assert rename(c, other, "其他项目").is_success
    assert not c.post(path + "/restore", headers=ADMIN).json()["archived"]
    assert c.get("/v1/projects", headers=owner).json()["projects"][0]["sessions"] == 1
    assert c.post("/v1/tasks", headers=auth, json={"prompt": "hi"}).json()["project"] == key


@pytest.mark.parametrize("status", ["queued", "leased", "running"])
def test_busy_and_default(runtime, status):
    s, c = runtime
    for name in ("default", "Example Project"):
        assert c.delete("/v1/projects/" + name, headers=ADMIN).status_code == 400
    create(c, "studio")
    task = c.post("/v1/tasks", headers=ADMIN, json=dict(project="studio", prompt="hi")).json()
    s.db.run("UPDATE tasks SET status=? WHERE id=?", status, task["id"])
    for r in (c.delete("/v1/projects/studio", headers=ADMIN),
              c.post("/v1/projects/studio/archive", headers=ADMIN)):
        assert r.status_code == 409 and r.json()["error_code"] == "PROJECT_BUSY"
    assert not s.project_get("studio")["archived_at"]
