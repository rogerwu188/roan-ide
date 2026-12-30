"""2026-12-25: which accounts to connect is the owner's choice. One that never worked on a terminal is shown as 未接入, grey, and
counts as nothing to repair. One that worked and lost its login still asks for a person."""
import json

import pytest

from test_slot_quota_label import add_worker, beat
from test_case_48_project_display_name import ADMIN, runtime  # noqa: F401


def seen(c, host):
    w, = [w for w in c.get("/v1/workers", headers=ADMIN).json()["workers"] if w["host"] == host]
    m, = [m for m in c.get("/v1/slots", headers=ADMIN).json()["machines"] if m["host"] == host]
    return {u["adapter"]: u for u in w["usage"]}, {g["adapter"]: g for g in m["groups"]}, w


LOGIN = {"items": {"claude_code": {"ok": False, "code": "LOGIN_MISSING", "install": {"state": "needs_login"}}}}


@pytest.mark.parametrize("health", ["auth", "missing"])
def test_never_connected_is_no_fault(runtime, health):  # noqa: F811
    s, c = runtime
    wid, token = add_worker(c, "gpt-only")
    s.db.run("UPDATE workers SET capabilities=? WHERE id=?", json.dumps(LOGIN), wid)
    beat(c, wid, token, {"claude_code": {"health": health, "health_reason": "未登录或登录已失效"}, "codex": {"health": "ok"}})
    usage, groups, w = seen(c, "gpt-only")
    claude = usage["claude_code"]
    assert claude["unused"] and claude["blocked"] and claude["health_label"] == "未接入" and claude["health_reason"] is None
    assert not groups["claude_code"]["installed"] and groups["claude_code"]["status_label"] == "未接入"
    assert "Claude" not in w["capacity_summary"] and not w["onboard"]["blocked"]
    slots = c.get("/v1/slots", headers=ADMIN).json()
    assert slots["by_adapter"]["claude_code"] == 0 and slots["by_adapter"]["codex"] == slots["total"] > 0
    assert s.host_slot_total("gpt-only", True) == slots["total"] * (2 if health == "auth" else 1)    # its limits do not move


def test_a_lost_login_still_counts(runtime):  # noqa: F811
    s, c = runtime
    wid, token = add_worker(c, "both")
    s.db.run("UPDATE workers SET capabilities=? WHERE id=?", json.dumps(LOGIN), wid)
    beat(c, wid, token, {"claude_code": {"health": "ok"}, "codex": {"health": "ok"}})
    beat(c, wid, token, {"claude_code": {"health": "auth", "health_reason": "未登录或登录已失效"}, "codex": {"health": "ok"}})
    usage, groups, w = seen(c, "both")
    assert not usage["claude_code"]["unused"] and usage["claude_code"]["health_label"] == "登录失效"
    assert groups["claude_code"]["installed"] and groups["claude_code"]["stop_label"] == "登录失效"
    assert [b["item"] for b in w["onboard"]["blocked"]] == ["claude_code"]


def test_an_api_address_that_was_typed_in_and_refused_is_a_fault(runtime):  # noqa: F811
    s, c = runtime
    wid, token = add_worker(c, "relay")
    beat(c, wid, token, {"claude_code": {"health": "auth", "account_type": "relay", "base_host": "relay.example.com"},
                         "codex": {"health": "ok"}})
    usage, groups, _ = seen(c, "relay")
    assert not usage["claude_code"]["unused"] and groups["claude_code"]["installed"]


def test_what_older_records_show_as_used(runtime):  # noqa: F811
    s, c = runtime
    wid, token = add_worker(c, "older")
    beat(c, wid, token, {"claude_code": {"health": "auth"}, "codex": {"health": "ok"}})
    assert seen(c, "older")[0]["claude_code"]["unused"]
    for column, value in (("auto_at", s.now()), ("task_ok_at", s.now()), ("used_tokens", 5), ("signed_in_at", s.now())):
        s.db.run(f"UPDATE adapter_usage SET {column}=? WHERE host='older' AND adapter='claude_code'", value)
        assert not seen(c, "older")[0]["claude_code"]["unused"], column
        s.db.run(f"UPDATE adapter_usage SET {column}=? WHERE host='older' AND adapter='claude_code'",
                 0 if column == "used_tokens" else None)


def test_a_member_sees_it_as_the_administrator_does(runtime):  # noqa: F811
    s, c = runtime
    wid, token = add_worker(c, "gpt-only")
    beat(c, wid, token, {"claude_code": {"health": "auth"}, "codex": {"health": "ok"}})
    email = "member@example.org"
    assert c.post("/v1/members", headers=ADMIN, json=dict(email=email, role="member", invite=False, projects=["default"])).is_success
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(email), s.project(), email, s.now(3600))
    row, = c.get("/v1/workers", headers={"Cookie": s.SESSION_COOKIE + "=" + email, "X-AR-Session": "1"}).json()["workers"]
    claude, = [u for u in row["usage"] if u["adapter"] == "claude_code"]
    assert claude["unused"] and claude["health_label"] == "未接入"


def test_a_kind_nobody_connected_is_not_offered(runtime):  # noqa: F811
    """2026-12-25: a site with GPT accounts only listed five Claude models as usable, from a "subscription"."""
    s, c = runtime
    wid, token = add_worker(c, "one")
    beat(c, wid, token, {"codex": {"health": "ok", "account_type": "subscription"},
                         "claude_code": {"health": "auth", "account_type": "subscription", "health_reason": "未登录"}})

    def look():
        groups = {g["kind"]: g for g in c.get("/v1/settings/model-policy", headers=ADMIN).json()["groups"]}
        kinds = c.get("/v1/dispatch-policy/sources", headers=ADMIN).json()["kinds"]
        return groups, {x["id"]: x for x in kinds["coding"]["sources"]}, c.get("/v1/admin/openai-entry", headers=ADMIN).json()["permitted_models"]

    groups, sources, names = look()
    assert {k: g["connected"] for k, g in groups.items()} == {"claude": False, "gpt": True, "gemini": False, "image": False, "video": False}
    assert not [m for m in groups["claude"]["models"] if "订阅" in m["sources"]]
    assert [m for m in groups["gpt"]["models"] if "订阅" in m["sources"]]
    assert all(not m["subscription"] and m["channel_ids"] == [] for m in groups["claude"]["models"])
    assert all(m["subscription"] and m["channel_ids"] == [] for m in groups["gpt"]["models"])
    claude, gpt = sources["sub:claude_code"], sources["sub:codex"]
    assert (claude["connected"], claude["terminals"], claude["status"]) == (False, 0, None)      # no 额度已用完或暂停接收任务
    assert "connected" not in gpt and gpt["terminals"] == 1
    assert not [m for m in names if m.startswith("claude/")] and [m for m in names if m.startswith("codex/")]
    # signed in once: from now on Claude is one of this site's, also while its login is lost
    for health in ("ok", "auth"):
        s.apply_usage_report("one", {"claude_code": {"health": health, "account_type": "subscription"}})
        groups, sources, names = look()
        assert groups["claude"]["connected"] and "connected" not in sources["sub:claude_code"]
        assert [m for m in names if m.startswith("claude/")]
