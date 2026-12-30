"""The four fixed pipelines and the one versioned media preference."""
from server import routing
from test_case_46_dispatch_policy import PATH, lease, runtime, submit  # noqa: F401


def test_priority_and_prepare(runtime):
    s, c = runtime
    policy = c.get(PATH).json()
    assert policy["image_priority"] == "teamrelay"
    routes = {r["task_type"]: r for r in policy["routes"]}
    assert set(routes) == {"coding", "other", "design", "video"}
    assert routes["video"]["fallback"] == "none"
    for k in ("design", "video"):
        assert "按量计费" in routes[k]["execution"]
        assert routing.ROUTES[k].prepare(None) == {"checkout": False, "test_env": False}
    submit(c, prompt="整理文档")
    t = lease(s)
    assert t["task_type"] == "other"
    assert t["preparation"] == {"checkout": False, "test_env": False}
    assert routing.ROUTES["other"].prepare("org/demo") == {"checkout": True, "test_env": True}
    change = {"version": policy["version"], "image_priority": "codex"}
    new = c.put(PATH, json=change).json()
    assert new["image_priority"] == "codex" and policy["global"] == new["global"]
    assert next(r for r in new["routes"] if r["task_type"] == "design")["engine"] == "codex"
    assert c.put(PATH, json=change).status_code == 409
    assert c.post(PATH + "/rollback").json()["image_priority"] == "teamrelay"
    assert c.put(PATH, json={"image_priority": "bogus"}).status_code == 422
    key = s.issue_client_key("desk", "submitter", "program", None, None, project="studio")[1]
    assert c.put(PATH, headers={"Authorization": "Bearer " + key}, json=change).status_code == 403
