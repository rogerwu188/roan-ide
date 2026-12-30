"""出图类 orders end to end: REST submission as ROAN IDE does it (no task_type, one screenshot), lease, result, switch.
Isolated SQLite, loopback fake S3, synthetic workers."""
import hashlib
import json
import struct
import zlib

import httpx
import pytest

from server import dispatch_policy as policy, task_rules
from test_output_refs import site  # noqa: F401

SITE = "你作为30年senior ux designer ，你帮我update一下这个画面"
REPO = "acme/app"
WID = "draw:w"
BOTH = pytest.mark.parametrize("site", ["main", "mirror"], indirect=True)


def png(w=8, h=6, rgb=(90, 110, 240)):
    """A real little picture, so a browser can draw it."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = (b"\0" + bytes(rgb) * w) * h
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def put(post, path, name, data, mime, **fields):
    r = post(path, name=name, size=len(data), sha256=hashlib.sha256(data).hexdigest(), mime=mime, **fields)
    assert r.status_code == 201, r.text
    a = r.json()
    assert httpx.put(a["upload"]["url"], content=data, headers=a["upload"].get("headers")).is_success
    assert post(f"{path}/{a['id']}/complete", **({"worker_id": fields["worker_id"]} if "worker_id" in fields else {})).is_success
    return a


def shot(post, name="screen.png", mime="image/png"):
    return put(post, "/v1/attachments", name, png(), mime)


def setup(s, post, monkeypatch, adapters=("claude_code", "codex")):
    s.db.run("UPDATE workers SET status='offline'")
    r = post("/w/register", name="w", host="draw", adapters=list(adapters), features=["attachments", "task_model_v1", "prep", "slots"])
    assert r.is_success, r.text
    s.db.run("UPDATE projects SET default_repo=1, default_repo_name=?, default_base_ref='main', default_push=1 WHERE name='default'", REPO)
    monkeypatch.setattr(s.project_repositories, "require", lambda *a, **k: None)


def submit(post, **body):
    r = post("/v1/tasks", **body)
    assert r.status_code == 201, r.text
    return r.json()


def lease(post):
    return post("/w/lease?wait=0", worker_id=WID).json().get("task")


@BOTH
def test_the_ide_order_is_drawn_by_codex(site, monkeypatch):
    s, fake, post, *_ = site
    setup(s, post, monkeypatch)
    t = submit(post, prompt=SITE, attachments=[shot(post)["id"]])
    assert (t["task_type"], t["task_type_from"]) == ("design", "inferred")
    assert not any(t.get(k) for k in ("repo", "base_ref", "push", "require_changes", "task_model")) and "repo_hint" not in t
    assert (t["resource_class"], t["adapter"]) == ("light", None)
    got = lease(post)
    assert got["id"] == t["id"] and got["adapter"] == "codex" and got["task_type"] == "design"
    assert (got["requested_model"], got["requested_effort"]) == ("gpt-6.3-astra", "medium")
    assert not any(got.get(k) for k in ("repo", "base_ref", "push", "session_restore"))
    assert [a["name"] for a in got["attachments"]] == ["screen.png"]
    assert got["prompt"] == "\n\n".join([task_rules.RUN_INSTRUCTION, task_rules.DESIGN_INSTRUCTION, SITE])
    assert s.mem_estimate(s.get_task(t["id"]), "light", 900, 300) == 300
    # the picture it made is in the detail with an address the page can show at once
    out = put(post, f"/w/tasks/{t['id']}/attachments", "after.png", png(), "image/png", worker_id=WID)
    assert post(f"/w/tasks/{t['id']}/complete", worker_id=WID, status="succeeded",
                result={"final_text": "done", "outputs": ["after.png"]}).is_success
    detail = s.op_status(t["id"])
    shown = next(a for a in detail["attachments"] if a["role"] == "output")
    assert shown["id"] == out["id"] and shown["mime"] == "image/png" and httpx.get(shown["url"]).content == png()
    assert [o["id"] for o in detail["outputs"]] == [out["id"]] and not detail.get("merge")


def test_explicit_choices_stay(site, monkeypatch):
    s, fake, post, *_ = site
    setup(s, post, monkeypatch)
    # the caller's repo, push, type, model and executor all win
    assert submit(post, prompt=SITE, repo=REPO)["task_type"] == "coding"
    assert submit(post, prompt=SITE, repo=REPO, push=True)["push"] == "1"
    coding = submit(post, prompt=SITE, task_type="coding")
    assert (coding["repo"], coding["base_ref"], coding["push"]) == (REPO, "main", "1")
    for t in (post("/v1/tasks", prompt="x", task_type="design", repo=REPO), post("/v1/tasks", prompt="x", task_type="design", push=True),
              post("/v1/tasks", prompt="x", task_type="design", continue_from=coding["id"])):
        assert t.status_code == 400 and t.json()["error_code"] == "DESIGN_NO_REPO"
        assert "continue_from 仅可接续图像任务" in t.json()["error_msg"]
    s.db.run("DELETE FROM tasks")
    submit(post, prompt="画一只猫", task_type="design", adapter="claude_code")
    assert lease(post)["adapter"] == "claude_code"
    submit(post, prompt="画一只猫", task_type="design", model="gpt-6.2-astra", reasoning_effort="high")
    got = lease(post)
    assert (got["adapter"], got["requested_model"], got["requested_effort"]) == ("codex", "gpt-6.2-astra", "high")
    submit(post, prompt="画一只猫", task_type="design", model="gpt-6.2-astra")
    got = lease(post)
    assert (got["requested_model"], got["requested_effort"]) == ("gpt-6.2-astra", "ultra")      # the site's default effort


def test_a_claude_only_project_still_draws_with_codex(site, monkeypatch):
    s, fake, post, *_ = site
    setup(s, post, monkeypatch)
    s.db.run("UPDATE projects SET default_adapter='claude_code' WHERE name='default'")
    submit(post, prompt=SITE)
    assert lease(post)["adapter"] == "codex"
    row = s.op_dispatch_policy({"via": "key", "role": "admin"}, "default")["effective"]["design"]
    assert [i["adapter"] for i in row["items"] if i["enabled"]] == ["codex", "codex"]


def test_no_codex_means_waiting_never_claude(site, monkeypatch):
    s, fake, post, *_ = site
    setup(s, post, monkeypatch, adapters=("claude_code",))
    submit(post, prompt=SITE)
    assert lease(post) is None


def test_follow_ups(site, monkeypatch):
    s, fake, post, *_ = site
    setup(s, post, monkeypatch)
    first = submit(post, prompt=SITE)
    assert lease(post)["id"] == first["id"]
    assert post(f"/w/tasks/{first['id']}/complete", worker_id=WID, status="succeeded", result={}).is_success
    assert submit(post, prompt="再亮一点", continue_from=first["id"])["task_type"] == "design"
    assert submit(post, prompt="修复登录 bug", continue_from=first["id"])["task_type"] == "coding"
    code = submit(post, prompt="修复登录 bug", repo=REPO)
    assert submit(post, prompt=SITE, continue_from=code["id"])["task_type"] == "coding"


@BOTH
def test_switch_both_ways(site, monkeypatch):
    s, fake, post, *_ = site
    setup(s, post, monkeypatch)
    code = submit(post, prompt=SITE, title="改版", task_type="coding", attachments=[shot(post)["id"]])
    r = post(f"/v1/tasks/{code['id']}/switch-type", task_type="design")
    assert r.status_code == 201, r.text
    made = r.json()
    assert made["switched_from"] == code["id"] and made["task_type"] == "design" and not made.get("repo")
    assert (made["prompt"], made["title"]) == (SITE, "改版")
    assert s.get_task(code["id"])["status"] == "queued"                       # the original is left alone
    old, new = (s.task_attachments(t["id"], 60, "input") for t in (code, made))
    assert [a["name"] for a in new] == ["screen.png"] and new[0]["id"] != old[0]["id"]
    assert httpx.get(new[0]["url"]).content == png()
    # asked again: the same order while it is open, another one once it ended
    again = post(f"/v1/tasks/{code['id']}/switch-type", task_type="design")
    assert again.status_code == 200 and again.json()["id"] == made["id"]
    s.db.run("UPDATE tasks SET status='failed' WHERE id=?", made["id"])
    assert post(f"/v1/tasks/{code['id']}/switch-type", task_type="design").json()["id"] != made["id"]
    back = post(f"/v1/tasks/{made['id']}/switch-type", task_type="coding")
    assert back.status_code == 201 and (back.json()["task_type"], back.json()["repo"]) == ("coding", REPO)
    assert post(f"/v1/tasks/{made['id']}/switch-type", task_type="design").json()["error_code"] == "SAME_TYPE"


def test_switch_with_a_lost_file_makes_nothing(site, monkeypatch):
    s, fake, post, *_ = site
    setup(s, post, monkeypatch)
    code = submit(post, prompt=SITE, task_type="coding", attachments=[shot(post)["id"], ])
    before = s.db.one("SELECT (SELECT count(*) FROM tasks) t, (SELECT count(*) FROM attachments) a")
    fake.fail_next = 1
    r = post(f"/v1/tasks/{code['id']}/switch-type", task_type="design")
    assert r.status_code == 503, r.text
    s.db.run("UPDATE attachments SET expires_at=? WHERE task_id=?", s.now(-1), code["id"])
    assert post(f"/v1/tasks/{code['id']}/switch-type", task_type="design").json()["error_code"] == "ATTACHMENT_EXPIRED"
    assert s.db.one("SELECT (SELECT count(*) FROM tasks) t, (SELECT count(*) FROM attachments) a") == before


def test_mcp_accepts_design(site, monkeypatch):
    import asyncio
    s, fake, post, *_ = site
    setup(s, post, monkeypatch)
    token = s.mcp_app.CURRENT_USER.set(s.bearer_user("testkey"))
    try:
        res = asyncio.run(s.mcp_server.call_tool("submit_task", dict(prompt="猫", task_type="design")))
        assert not res.is_error, res
    finally:
        s.mcp_app.CURRENT_USER.reset(token)
    t = s.db.one("SELECT * FROM tasks WHERE prompt='猫'")
    assert (t["task_type"], t["task_type_from"], t["repo"]) == ("design", "given", None)


# ---- the policy row

def stored(s, snapshot):
    s.db.run("UPDATE dispatch_policies SET snapshot=? WHERE version=1", json.dumps(snapshot))


def test_a_policy_saved_before_the_row_existed(site):
    s, *_ = site
    old = policy.default_snapshot()
    del old["global"]["design"]
    old["global"]["coding"]["items"].reverse()
    old["global"]["other"]["description"] = "本站自己的说明"
    old["projects"]["studio"] = {"coding": policy.default_row("other")}
    stored(s, old)
    policy.migrate_legacy_default(s.db, s.now())
    now = policy.current(s.db, "studio")
    assert now["version"] == 1 and now["global"]["design"] == policy.default_row("design")
    assert {k: now["global"][k] for k in ("coding", "other")} == old["global"] and now["overrides"] == old["projects"]["studio"]
    assert [(i["adapter"], i["account_type"]) for i in now["effective"]["design"]["items"] if i["enabled"]] == [
        ("codex", "subscription"), ("codex", "relay")]
    # the first save stores the row, everything else as it was; rolling back reads fine again
    change = policy.Change(rows={"design": policy.Row(**policy.default_row("design") | {"description": "改过"})})
    policy.save(s.db, "admin", s.now, change)
    saved = json.loads(s.db.one("SELECT snapshot FROM dispatch_policies WHERE version=2")["snapshot"])
    assert saved["global"]["design"]["description"] == "改过" and saved["projects"] == old["projects"]
    assert {k: saved["global"][k] for k in ("coding", "other")} == old["global"]
    policy.save(s.db, "admin", s.now)
    assert policy.current(s.db)["global"]["design"] == policy.default_row("design")


def test_the_untouched_legacy_default_still_upgrades(site):
    s, *_ = site
    stored(s, policy.legacy_snapshot())
    s.db.run("DELETE FROM meta WHERE key=?", policy.MIGRATION_KEY)
    policy.migrate_legacy_default(s.db, s.now())
    assert policy.current(s.db)["version"] == 2 and policy.current(s.db)["global"] == policy.default_snapshot()["global"]
