"""ROAN IDE: GET /v1/me with a key issued to a person (个人接入密钥, IDE 授权密钥) shows that person's email,
称呼 and current role; the key's rights stay what they were (display only)."""
from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401
from test_case_85_ide_auth import authorize, exchange

LOCAL = {"Host": "127.0.0.1:8787"}


def bearer(key):
    return {"Authorization": "Bearer " + key}


def test_admin_personal_key_shows_admin(runtime):
    s, c = runtime
    web = login(s, c, "admin", [])
    s.db.run("UPDATE members SET name='老王' WHERE email='admin@example.org'")
    key = c.post("/v1/me/agent-key", headers=web, json={}).json()["key"]
    me = c.get("/v1/me", headers=bearer(key)).json()
    assert (me["email"], me["name"], me["role"], me["role_label"], me["via"]) == (
        "admin@example.org", "老王", "admin", "管理员", "client")
    # rights unchanged: still not an admin over the key (admin-only endpoint refused)
    assert c.get("/v1/members", headers=bearer(key)).status_code == 403
    assert s.bearer_user(key)["role"] == "member" and s.bearer_user(key)["email"] is None


def test_member_ide_key_and_exchange(runtime):
    s, c = runtime
    web = login(s, c, "member", ["default"])
    out = exchange(c, authorize(c, web)["code"]).json()
    assert {k: out[k] for k in ("email", "name", "role", "role_label")} == {
        "email": "member@example.org", "name": "member", "role": "member", "role_label": "成员"}
    me = c.get("/v1/me", headers=bearer(out["key"])).json()
    assert (me["email"], me["role"], me["role_label"]) == ("member@example.org", "member", "成员")
    # role follows the members table now: promoted to 项目负责人 shows on the next call
    s.db.run("UPDATE members SET role='owner' WHERE email='member@example.org'")
    assert c.get("/v1/me", headers=bearer(out["key"])).json()["role_label"] == "项目负责人"


def test_admin_exchange_identity(runtime):
    s, c = runtime
    web = login(s, c, "admin", [])
    out = exchange(c, authorize(c, web)["code"]).json()
    assert (out["email"], out["role"], out["role_label"]) == ("admin@example.org", "admin", "管理员")


def test_removed_member_key_refused(runtime):
    s, c = runtime
    web = login(s, c, "member", ["default"])
    key = c.post("/v1/me/agent-key", headers=web, json={}).json()["key"]
    assert c.get("/v1/me", headers=bearer(key)).status_code == 200
    s.db.run("DELETE FROM members WHERE email='member@example.org'")
    r = c.get("/v1/me", headers=bearer(key))
    assert r.status_code == 403 and (r.json().get("error_code") or r.json().get("detail", {}).get("error_code")) == "CONNECTOR_OWNER_REQUIRED"


def test_program_key_unchanged(runtime):
    s, c = runtime
    r = c.post("/v1/clients", headers=ADMIN | LOCAL, json={"name": "ci-bot", "kind": "submitter", "project": "default"})
    assert r.status_code in (200, 201), r.text
    me = c.get("/v1/me", headers=bearer(r.json()["key"])).json()
    assert (me["email"], me["name"], me["role"], me["role_label"], me["via"]) == (
        None, "ci-bot", "member", "成员", "client")
