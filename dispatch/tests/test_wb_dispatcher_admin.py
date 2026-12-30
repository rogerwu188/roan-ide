"""an earlier change follow-up: the admin 成员与接入 page shows the same real-identity dispatcher display as the
workbench (real owner email or 项目共享 + custom 派单人 name + tool), independent dispatchers are not merged by
email (personal key per project, agent key, ROAN IDE keys), reset keeps the name, and adding / connecting a key
cannot collide with another dispatcher's name (both directions, concurrent). Isolated temp SQLite with synthetic
accounts; every other host is aborted in the browser tests. Nothing real is read or sent."""
from concurrent.futures import ThreadPoolExecutor
import re

import pytest
from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import ADMIN, create, login, runtime  # noqa: F401

LOCAL = {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream"}
WB = "/v1/me/workbench"
NAME_URL = "/v1/me/dispatchers/{}/name"


def member(s, c, email, role="owner", projects=("default",)):
    r = c.post("/v1/members", headers=ADMIN, json=dict(email=email, role=role, invite=False, projects=list(projects)))
    assert r.status_code == 201, r.text
    tok = email.split("@")[0]
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(tok), s.project(), email, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=" + tok, "X-AR-Session": "1"}


def issue_owned(c, web, email, name, client="program", project="default", app=None):
    body = dict(name=name, client=client, project=project, owner_email=email)
    if app:
        body["app"] = app
    r = c.post("/v1/clients", headers=web, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def connect_owned(c, web, owner, name, client_type, project="default"):
    r = c.post("/v1/connect", headers=web | LOCAL, json=dict(
        name=name, owner_email=owner, project=project, client_type=client_type))
    assert r.status_code == 201, r.text
    claimed = c.post("/v1/connect/claim", headers=LOCAL, json={"code": r.json()["code"]})
    assert claimed.status_code == 200, claimed.text
    return claimed.json()["client_id"], {"Authorization": "Bearer " + claimed.json()["key"]}


def rename(c, web, cid, name):
    return c.put(NAME_URL.format(cid), headers=web, json={"name": name})


def rows(bench):
    return {c["id"]: c for c in bench["clients"]}


def err(r):
    return r.status_code, (r.json().get("error_code") if r.status_code >= 400 else None)


def route(c, headers):
    from urllib.parse import urlsplit

    def respond(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "testserver":
            return route.abort()
        extra = {}
        if req.headers.get("x-ar-session"):
            extra["X-AR-Session"] = req.headers["x-ar-session"]
        response = c.request(req.method, url.path + "?" + url.query, content=req.post_data_buffer,
                             headers={**headers, **extra, "Content-Type": "application/json"})
        route.fulfill(status=response.status_code, body=response.content,
                      content_type=response.headers.get("content-type", "text/plain"))
    return respond


# ---- 1. /v1/clients and the reusable by-identity lookup

def test_v1_clients_carries_real_identity_display_and_reusable_lookup(runtime):
    s, c = runtime
    alice = member(s, c, "alice@example.org")
    create(c, "studio")
    assert c.patch("/v1/members/alice@example.org", headers=ADMIN, json={"projects": ["default", "studio"]}).is_success

    a = issue_owned(c, alice, "alice@example.org", "甲")
    assert a["name"] == "甲" and a["id"].startswith("ck_")
    assert a["owner_email"] == "alice@example.org" and a["shared"] is False
    assert a["dispatcher_kind"] == "submitter" and a["dispatcher_name"] == "甲"
    assert a["dispatcher_custom"] is False and a["dispatcher_tool"] == "程序 REST"
    # naming changes only the display fields; id and the original key name stay
    assert rename(c, alice, a["id"], "前台").status_code == 200
    listed = {k["id"]: k for k in c.get("/v1/clients", headers=ADMIN).json()["clients"]}
    row = listed[a["id"]]
    assert (row["id"], row["name"], row["dispatcher_name"], row["dispatcher_custom"]) == (a["id"], "甲", "前台", True)
    assert row["owner_email"] == "alice@example.org" and row["shared"] is False and row["dispatcher_tool"] == "程序 REST"
    # a fresh id using the released name gets its own display
    b, b_auth = connect_owned(c, alice, "alice@example.org", "甲", "codex")
    assert c.get("/v1/me", headers=b_auth).is_success
    listed = {k["id"]: k for k in c.get("/v1/clients", headers=ADMIN).json()["clients"]}
    assert listed[b]["name"] == "甲" and listed[b]["dispatcher_name"] == "甲" and not listed[b]["dispatcher_custom"]
    assert listed[b]["dispatcher_tool"] == "Codex 桌面"
    # ownerless key: 项目共享 marked, no personal dispatcher, its own set name
    shared = c.post("/v1/clients", headers=ADMIN, json=dict(name="共享机器人", client="program", project="default")).json()
    listed = {k["id"]: k for k in c.get("/v1/clients", headers=ADMIN).json()["clients"]}
    sr = listed[shared["id"]]
    assert sr["owner_email"] is None and sr["shared"] is True and sr["dispatcher_kind"] is None
    assert sr["dispatcher_name"] == "共享机器人" and sr["dispatcher_custom"] is False
    # old rows written before dispatcher names: no crash, fallback to their own name, never an id
    s.db.run("""INSERT INTO client_keys(id,name,kind,client,app,key_hash,created_at,client_type,project,owner_email)
                VALUES('ck_old1','旧程序','submitter','program',NULL,?,'2026-01-01T00:00:00Z',NULL,'default','alice@example.org')""",
             s.token_hash("k-old1"))
    listed = {k["id"]: k for k in c.get("/v1/clients", headers=ADMIN).json()["clients"]}
    assert listed["ck_old1"]["dispatcher_name"] == "旧程序" and listed["ck_old1"]["dispatcher_custom"] is False
    assert "ck_old1" not in str(listed["ck_old1"]["dispatcher_name"])
    # scoped views: a project manager sees only their own projects' keys, with the same display fields
    # one lead per project (alice already leads studio), so the manager gets a project of their own
    create(c, "studio2")
    mgr = member(s, c, "mgr@example.org", role="owner", projects=("studio2",))
    mk = issue_owned(c, mgr, "mgr@example.org", "项目机", project="studio2")
    seen = {k["id"]: k for k in c.get("/v1/clients", headers=mgr).json()["clients"]}
    assert mk["id"] in seen and a["id"] not in seen and shared["id"] not in seen
    assert (seen[mk["id"]]["owner_email"], seen[mk["id"]]["dispatcher_name"], seen[mk["id"]]["dispatcher_tool"]) == \
        ("mgr@example.org", "项目机", "程序 REST")
    # a plain member has no access to the list at all (unchanged)
    plain = member(s, c, "bob@example.org", role="member", projects=("default",))
    assert c.get("/v1/clients", headers=plain).status_code == 403
    # reusable lookup by real identity, for authorization lists
    info = s.dispatcher_display_for(a["id"])
    assert info["owner_email"] == "alice@example.org" and info["dispatcher_name"] == "前台"
    assert info["shared"] is False and info["dispatcher_tool"] == "程序 REST"
    assert s.dispatcher_display_for(shared["id"])["shared"] is True
    assert s.dispatcher_display_for("ck_missing") is None


# ---- 2. independent dispatchers, multi-tool sharing, reset keeps the name

def test_independent_dispatchers_keep_names_across_reset(runtime):
    s, c = runtime
    alice = member(s, c, "alice@example.org")
    create(c, "lab")
    assert c.patch("/v1/members/alice@example.org", headers=ADMIN, json={"projects": ["default", "lab"]}).is_success
    # personal key in default; its name is kept when the key is reset in the same project
    r = c.post("/v1/me/key", headers=alice, json={"project": "default"})
    assert r.status_code == 201, r.text
    old_id = s.db.one("SELECT id FROM client_keys WHERE client_type='personal' AND project='default' AND revoked_at IS NULL")["id"]
    assert rename(c, alice, old_id, "小丽的电脑").status_code == 200
    r2 = c.post("/v1/me/key", headers=alice, json={"project": "default", "reset": True})
    assert r2.status_code == 201, r2.text
    new_id = s.db.one("SELECT id FROM client_keys WHERE client_type='personal' AND project='default' AND revoked_at IS NULL")["id"]
    assert new_id != old_id
    for ua in ("Claude Code/1.0", "Codex CLI/1.0"):
        assert c.get("/v1/me", headers={"Authorization": "Bearer " + r2.json()["key"], "User-Agent": ua}).is_success
    personal = [x for x in c.get(WB, headers=alice).json()["clients"] if x.get("personal")]
    assert {x["id"] for x in personal} == {new_id}
    assert all(x["dispatcher_name"] == "小丽的电脑" and x["dispatcher_custom"] for x in personal)
    # a personal key in another project is an independent dispatcher (same email does not merge them)
    r3 = c.post("/v1/me/key", headers=alice, json={"project": "lab"})
    assert r3.status_code == 201, r3.text
    lab_id = s.db.one("SELECT id FROM client_keys WHERE client_type='personal' AND project='lab' AND revoked_at IS NULL")["id"]
    assert c.get("/v1/me", headers={"Authorization": "Bearer " + r3.json()["key"], "User-Agent": "Codex CLI/1.0"}).is_success
    by_id = rows(c.get(WB, headers=alice).json())
    assert by_id[lab_id]["dispatcher_name"] == "alice" and by_id[lab_id]["dispatcher_custom"] is False
    assert by_id[new_id]["dispatcher_name"] == "小丽的电脑"
    assert err(rename(c, alice, lab_id, "小丽的电脑")) == (409, "DISPATCHER_NAME_TAKEN")
    assert rename(c, alice, lab_id, "实验室电脑").status_code == 200
    assert rows(c.get(WB, headers=alice).json())[new_id]["dispatcher_name"] == "小丽的电脑"
    # the main agent key is its own dispatcher; reset keeps its name; tools using it share it
    r = c.post("/v1/me/agent-key", headers=alice, json={})
    assert r.status_code == 201, r.text
    agent_id = s.db.one("SELECT id FROM client_keys WHERE client_type='agent' AND revoked_at IS NULL AND client_label IS NULL AND owner_email='alice@example.org'")["id"]
    for ua in ("Claude Code/1.0", "Codex CLI/1.0"):
        assert c.get("/v1/me", headers={"Authorization": "Bearer " + r.json()["key"], "User-Agent": ua}).is_success
    agent_rows = [x for x in c.get(WB, headers=alice).json()["clients"] if x["id"] == agent_id]
    assert len(agent_rows) == 2 and all(x["dispatcher_kind"] == "agent" for x in agent_rows)
    assert all(x["dispatcher_name"] == "alice" for x in agent_rows)
    assert rename(c, alice, agent_id, "主控代理").status_code == 200
    assert err(rename(c, alice, agent_id, "小丽的电脑")) == (409, "DISPATCHER_NAME_TAKEN")
    r = c.post("/v1/me/agent-key", headers=alice, json={"reset": True})
    assert r.status_code == 201, r.text
    agent2 = s.db.one("SELECT id FROM client_keys WHERE client_type='agent' AND revoked_at IS NULL AND client_label IS NULL AND owner_email='alice@example.org'")["id"]
    assert agent2 != agent_id
    assert c.get("/v1/me", headers={"Authorization": "Bearer " + r.json()["key"], "User-Agent": "Claude Code/1.0"}).is_success
    by_id = rows(c.get(WB, headers=alice).json())
    assert by_id[agent2]["dispatcher_name"] == "主控代理" and by_id[agent2]["dispatcher_custom"]
    assert by_id[new_id]["dispatcher_name"] == "小丽的电脑"   # personal default untouched
    # ROAN IDE labelled agent keys are independent dispatchers too (separately revocable keys)
    k1, key1 = s.issue_client_key("alice", "submitter", "desktop", "ROAN IDE", "alice@example.org", "agent", None,
                                  owner_email="alice@example.org", client_label="ROAN IDE · 2026-01-01 10:00")
    k2, key2 = s.issue_client_key("alice", "submitter", "desktop", "ROAN IDE", "alice@example.org", "agent", None,
                                  owner_email="alice@example.org", client_label="ROAN IDE · 2026-01-01 10:01")
    for key in (key1, key2):
        assert c.get("/v1/me", headers={"Authorization": "Bearer " + key, "User-Agent": "ROAN IDE/1.0"}).is_success
    by_id = rows(c.get(WB, headers=alice).json())
    assert by_id[k1["id"]]["dispatcher_kind"] == by_id[k2["id"]]["dispatcher_kind"] == "agent"
    second = by_id[k2["id"]]["dispatcher_name"]
    assert by_id[k1["id"]]["dispatcher_name"] != second
    assert rename(c, alice, k1["id"], "IDE 一").status_code == 200
    by_id = rows(c.get(WB, headers=alice).json())
    assert by_id[k1["id"]]["dispatcher_name"] == "IDE 一" and by_id[k2["id"]]["dispatcher_name"] == second
    assert err(rename(c, alice, k2["id"], "IDE 一")) == (409, "DISPATCHER_NAME_TAKEN")
    assert rename(c, alice, k2["id"], "IDE 二").status_code == 200


# ---- 3. adding / connecting vs renaming: both directions, normalization, concurrency

def test_new_key_and_connect_refuse_another_dispatchers_name(runtime):
    s, c = runtime
    alice = member(s, c, "alice@example.org")
    a = issue_owned(c, alice, "alice@example.org", "甲")
    assert rename(c, alice, a["id"], "前台").status_code == 200
    before = s.db.one("SELECT COUNT(*) n FROM client_keys")["n"]
    # /v1/clients: a different identity defaulting to 前台 is refused with a clear message; nothing is written
    r = c.post("/v1/clients", headers=alice, json=dict(name="前台", client="program", project="default", owner_email="alice@example.org"))
    assert err(r) == (409, "DISPATCHER_NAME_TAKEN") and re.search(r"[一-鿿]", r.json()["error_msg"])
    assert s.db.one("SELECT COUNT(*) n FROM client_keys")["n"] == before
    # /v1/connect: the same, before any command is made
    codes = s.db.one("SELECT COUNT(*) n FROM connect_codes")["n"]
    r = c.post("/v1/connect", headers=alice | LOCAL, json=dict(name="前台", owner_email="alice@example.org", project="default", client_type="codex"))
    assert err(r) == (409, "DISPATCHER_NAME_TAKEN") and re.search(r"[一-鿿]", r.json()["error_msg"])
    assert s.db.one("SELECT COUNT(*) n FROM connect_codes")["n"] == codes
    # normalization: width / case / spaces
    assert rename(c, alice, a["id"], "Ada").status_code == 200
    for variant in ("ada", " ADA ", "ＡＤＡ"):
        r = c.post("/v1/clients", headers=alice, json=dict(name=variant, client="program", project="default", owner_email="alice@example.org"))
        assert err(r) == (409, "DISPATCHER_NAME_TAKEN"), variant
        r = c.post("/v1/connect", headers=alice | LOCAL, json=dict(name=variant, owner_email="alice@example.org", project="default", client_type="codex"))
        assert err(r) == (409, "DISPATCHER_NAME_TAKEN"), variant
    # the original name is free, but never transfers a custom name
    r = c.post("/v1/clients", headers=alice, json=dict(name="甲", client="program", project="default", owner_email="alice@example.org"))
    assert r.status_code == 201, r.text
    assert r.json()["dispatcher_name"] == "甲" and not r.json()["dispatcher_custom"]
    cc = c.post("/v1/connect", headers=alice | LOCAL, json=dict(name="甲", owner_email="alice@example.org", project="default", client_type="codex"))
    assert err(cc) == (409, "DISPATCHER_NAME_TAKEN")
    # reverse: a live key's default name cannot be taken by renaming another dispatcher
    b = issue_owned(c, alice, "alice@example.org", "后台")
    assert rename(c, alice, a["id"], "后台").status_code == 409
    # a connect command made before the name was taken is refused at claim and stays unused
    cc = c.post("/v1/connect", headers=alice | LOCAL, json=dict(name="新工具", owner_email="alice@example.org", project="default", client_type="cursor"))
    assert cc.status_code == 201, cc.text
    assert rename(c, alice, a["id"], "新工具").status_code == 200
    got = c.post("/v1/connect/claim", headers=LOCAL, json={"code": cc.json()["code"]})
    assert err(got) == (409, "DISPATCHER_NAME_TAKEN")
    assert s.db.one("SELECT used_at,client_id FROM connect_codes WHERE id=?", cc.json()["id"]) == {"used_at": None, "client_id": None}
    assert not s.db.one("SELECT 1 FROM client_keys WHERE name='新工具'")
    # renaming back frees the name, and the same command still works
    assert rename(c, alice, a["id"], "前台").status_code == 200
    got = c.post("/v1/connect/claim", headers=LOCAL, json={"code": cc.json()["code"]})
    assert got.status_code == 200, got.text


def test_create_connect_and_rename_agree_under_concurrency(runtime):
    s, c = runtime
    alice = member(s, c, "alice@example.org")
    for i in range(6):
        target = f"争用{i}"
        a = issue_owned(c, alice, "alice@example.org", f"甲{i}")
        rename(c, alice, a["id"], "占位")
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_rename = pool.submit(rename, c, alice, a["id"], target)
            f_create = pool.submit(c.post, "/v1/clients", headers=alice, json=dict(
                name=target, client="program", project="default", owner_email="alice@example.org"))
            r_rename, r_create = f_rename.result(), f_create.result()
        codes = sorted([r_rename.status_code, r_create.status_code])
        assert codes in ([200, 409], [201, 409])
        loser = r_create if r_create.status_code == 409 else r_rename
        assert loser.json()["error_code"] == "DISPATCHER_NAME_TAKEN"
        # exactly one dispatcher shows the name: the renamed one, or the newly created key
        custom = s.db.one("SELECT 1 FROM dispatcher_names WHERE owner_email='alice@example.org' AND display_key=?", target)
        new_key = s.db.one("SELECT 1 FROM client_keys WHERE owner_email='alice@example.org' AND name=? AND revoked_at IS NULL", target)
        assert bool(custom) != bool(new_key), (i, custom, new_key)
        # undo the rename if it won, so the next round starts clean
        if r_rename.status_code == 200:
            assert rename(c, alice, a["id"], f"甲{i}").status_code == 200
    # connect command creation vs renaming, too
    for i in range(4):
        target = f"接入争用{i}"
        a = issue_owned(c, alice, "alice@example.org", f"乙{i}")
        rename(c, alice, a["id"], "占位")
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_rename = pool.submit(rename, c, alice, a["id"], target)
            f_connect = pool.submit(c.post, "/v1/connect", headers=alice | LOCAL, json=dict(
                name=target, owner_email="alice@example.org", project="default", client_type="codex"))
            r_rename, r_connect = f_rename.result(), f_connect.result()
        # An unclaimed code has no client identity yet. Recheck the display at claim.
        assert r_rename.status_code == 200
        if r_connect.status_code == 201:
            r_connect = c.post("/v1/connect/claim", headers=LOCAL, json={"code": r_connect.json()["code"]})
        assert err(r_connect) == (409, "DISPATCHER_NAME_TAKEN")
        assert rename(c, alice, a["id"], f"乙{i}").status_code == 200


# ---- 4. normal personal access is never blocked by dispatcher names

def test_personal_access_is_never_blocked_by_a_dispatcher_name(runtime):
    s, c = runtime
    alice = member(s, c, "alice@example.org")
    r = c.post("/v1/me/key", headers=alice, json={"project": "default"})
    assert r.status_code == 201, r.text
    # another dispatcher of the same email cannot take the personal key's default name
    a = issue_owned(c, alice, "alice@example.org", "甲")
    assert err(rename(c, alice, a["id"], "alice")) == (409, "DISPATCHER_NAME_TAKEN")
    # resetting the personal key, issuing the agent key and the IDE exchange all still work
    assert c.post("/v1/me/key", headers=alice, json={"project": "default", "reset": True}).status_code == 201
    assert c.post("/v1/me/agent-key", headers=alice, json={"reset": True}).status_code == 201
    r = c.post("/v1/connect/ide/authorize", headers=alice, json={"state": "s-Abc_123.xyz~", "redirect": "roan://auth"})
    assert r.status_code == 200, r.text
    ex = c.post("/v1/connect/ide/exchange", headers=LOCAL, json={"code": r.json()["code"]})
    assert ex.status_code == 200 and ex.json()["key"], ex.text


# ---- 5. the admin 成员与接入 page: list, select and bound roles all use the same display

def admin_page_data(s, c):
    alice = member(s, c, "alice@example.org")
    a, a_auth = connect_owned(c, alice, "alice@example.org", "内部名甲", "codex")
    b, b_auth = connect_owned(c, alice, "alice@example.org", "前台二", "claude_desktop")
    d, d_auth = connect_owned(c, alice, "alice@example.org", "后台", "cursor")
    for h in (a_auth, b_auth, d_auth):
        assert c.get("/v1/me", headers=h).is_success
    assert rename(c, alice, a, "前台").status_code == 200
    shared = c.post("/v1/clients", headers=ADMIN, json=dict(name="共享机器人", client="program", project="default")).json()
    assert c.get("/v1/me", headers={"Authorization": "Bearer " + shared["key"]}).is_success
    # an old row without a custom name: shown by its own name
    s.db.run("""INSERT INTO client_keys(id,name,kind,client,app,key_hash,created_at,client_type,project,owner_email,last_used_at)
                VALUES('ck_old1','旧设备','submitter','program',NULL,?,'2026-01-01T00:00:00Z',NULL,'default','alice@example.org',?)""",
             s.token_hash("k-old1"), s.now())
    return {"a": a, "b": b, "d": d, "shared": shared, "alice": alice}


@pytest.mark.parametrize("viewport", [{"width": 1280, "height": 800}, {"width": 390, "height": 844}], ids=["1280x800", "390x844"])
def test_members_page_shows_owner_dispatcher_and_tool(runtime, viewport):
    s, c = runtime
    data = admin_page_data(s, c)
    auth = login(s, c, "admin", [])
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            page = browser.new_page(viewport=viewport)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/*", route(c, auth))
            page.goto("http://testserver/admin#members")
            clist = page.locator("#cList")
            expect(clist).to_contain_text("前台", timeout=15000)
            # list: real email + custom 派单人 name + tool; the original key name is not what is shown
            expect(clist).to_contain_text("alice@example.org")
            expect(clist).to_contain_text("前台")
            expect(clist).to_contain_text("Codex 桌面")
            expect(clist).to_contain_text("Claude 桌面")
            assert "内部名甲" not in clist.inner_text()
            # old data: fallback to its own name; shared key clearly marked 项目共享, never an email
            expect(clist).to_contain_text("旧设备")
            shared_row = clist.locator(".mrow", has_text="共享机器人")
            expect(shared_row).to_contain_text("项目共享")
            assert "@" not in shared_row.inner_text()
            # select: the same display, with the id kept as the option value
            who = page.locator("#cConnected")
            who.locator(f"option[value='{data['a']}']").wait_for(state="attached")
            texts = who.locator("option").evaluate_all("os => os.map(o => [o.value, o.textContent])")
            by_value = dict(texts)
            assert by_value[data["a"]] == "alice@example.org · 前台 · Codex 桌面"
            assert by_value[data["b"]] == "alice@example.org · 前台二 · Claude 桌面"
            assert by_value[data["d"]] == "alice@example.org · 后台 · Cursor"
            assert by_value[data["shared"]["id"]] == f"项目共享 · {s.project_display('default')} · 共享机器人 · 程序 REST"
            # bound: assigning shows the same identity in the hint and the role options; bindings store the id
            role = page.locator("#cRole")
            page.select_option("#cProj", "default")
            role.select_option("副Coordinator")
            who.select_option(data["shared"]["id"])
            page.click("#cAssign")
            hint = page.locator("#cRoleHint")
            expect(hint).to_contain_text(f"提交人 2 已指定为 项目共享 · {s.project_display('default')} · 共享机器人 · 程序 REST")
            expect(role.locator("option")).to_have_text(["提交人 1：未指定", f"提交人 2：项目共享 · {s.project_display('default')} · 共享机器人 · 程序 REST"])
            role.select_option("Coordinator")
            who.select_option(data["a"])
            page.click("#cAssign")
            expect(hint).to_contain_text("提交人 1 已指定为 alice@example.org · 前台 · Codex 桌面")
            expect(role.locator("option")).to_have_text([
                "提交人 1：alice@example.org · 前台 · Codex 桌面", f"提交人 2：项目共享 · {s.project_display('default')} · 共享机器人 · 程序 REST"])
            bindings = {(r["project"], r["role"]): r["client_id"] for r in s.db.all("SELECT * FROM connector_roles")}
            assert bindings == {("default", "Coordinator"): data["a"], ("default", "副Coordinator"): data["shared"]["id"]}
            # id and the original name are unchanged; the key still routes as its own name
            listed = {k["id"]: k for k in c.get("/v1/clients", headers=auth).json()["clients"]}
            assert listed[data["a"]]["name"] == "内部名甲" and listed[data["a"]]["dispatcher_name"] == "前台"
            # readable: no sideways clipping / horizontal scroll
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert not errors, errors
        finally:
            browser.close()


def test_members_page_falls_back_when_server_has_no_dispatcher_fields(runtime):
    """Old server data (/v1/clients without dispatcher fields) still renders: own name + owner email, no crash."""
    s, c = runtime
    data = admin_page_data(s, c)
    auth = login(s, c, "admin", [])
    import json
    from urllib.parse import urlsplit

    def old_route(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "testserver":
            return route.abort()
        extra = {"X-AR-Session": req.headers["x-ar-session"]} if req.headers.get("x-ar-session") else {}
        response = c.request(req.method, url.path + "?" + url.query, content=req.post_data_buffer,
                             headers={**auth, **extra, "Content-Type": "application/json"})
        body = response.content
        if url.path == "/v1/clients" and response.status_code == 200:
            payload = response.json()
            for k in payload["clients"]:
                for field in ("shared", "dispatcher_kind", "dispatcher_name", "dispatcher_custom",
                              "dispatcher_default", "dispatcher_tool"):
                    k.pop(field, None)
            body = json.dumps(payload).encode()
        route.fulfill(status=response.status_code, body=body,
                      content_type=response.headers.get("content-type", "text/plain"))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/*", old_route)
            page.goto("http://testserver/admin#members")
            clist = page.locator("#cList")
            expect(clist).to_contain_text("内部名甲", timeout=15000)
            expect(clist).to_contain_text("alice@example.org")
            shared_row = clist.locator(".mrow", has_text="共享机器人")
            expect(shared_row).to_contain_text("项目共享")
            who = page.locator("#cConnected")
            who.locator(f"option[value='{data['a']}']").wait_for(state="attached")
            assert dict(who.locator("option").evaluate_all("os => os.map(o => [o.value, o.textContent])"))[data["a"]] == \
                "alice@example.org · 内部名甲 · Codex 桌面"
            assert not errors, errors
        finally:
            browser.close()


def test_identity_survives_move_and_reset_but_not_rejoining(runtime):
    s, c = runtime
    email = "alice@example.org"
    create(c, "lab")
    alice = member(s, c, email, projects=("default", "lab"))
    assert c.post("/v1/me/key", headers=alice, json={"project": "default"}).status_code == 201
    old = s.db.one("SELECT id FROM client_keys WHERE client_type='personal'")["id"]
    assert rename(c, alice, old, "制片").is_success
    path = f"/v1/dispatchers/{old}/projects"
    assert c.put(path, headers=ADMIN, json={"projects": ["lab"]}).is_success
    moved = c.put(f"/v1/client-keys/{old}/project", headers=ADMIN, json={"project": "lab"})
    assert moved.json()["dispatcher_name"] == "制片"
    assert c.post("/v1/me/profile", headers=alice, json={"name": "制片"}).is_success
    assert c.post("/v1/me/key", headers=alice, json={"project": "default"}).status_code == 201
    assert c.post("/v1/me/key", headers=alice, json={"project": "lab", "reset": True}).status_code == 201
    views = c.get("/v1/dispatchers", headers=ADMIN).json()["dispatchers"]
    by_project = {v["default_project"]: v for v in views}
    lab, other = by_project["lab"], by_project["default"]
    assert lab["id"] != old and lab["label"] == "制片" and lab["projects"] == ["lab"]
    assert other["label"] != "制片" and not other["configured"]
    assert err(rename(c, alice, other["id"], "制片")) == (409, "DISPATCHER_NAME_TAKEN")
    assert c.delete("/v1/members/" + email, headers=ADMIN).is_success
    alice = member(s, c, email)
    fresh = issue_owned(c, alice, email, "alice")
    assert not fresh["dispatcher_custom"] and s.dispatcher_limit(fresh["id"]) is None
    assert rename(c, alice, fresh["id"], "制片").is_success
    assert err(rename(c, alice, lab["id"], "另一个")) == (409, "DISPATCHER_INACTIVE")


def test_rest_duplicates_across_projects_are_serialized(runtime):
    s, c = runtime
    email = "alice@example.org"
    create(c, "lab")
    alice = member(s, c, email, projects=("default", "lab"))

    def issue(project):
        return c.post("/v1/clients", headers=alice, json=dict(
            name="编导", client="program", project=project, owner_email=email))

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(issue, ["default", "lab"]))
    assert sorted(r.status_code for r in responses) == [201, 409]
    a = next(r.json()["id"] for r in responses if r.status_code == 201)
    assert rename(c, alice, a, "后期").is_success
    b = issue("lab").json()["id"]
    assert a != b and err(rename(c, alice, b, "后期")) == (409, "DISPATCHER_NAME_TAKEN")
    scopes = {d["id"]: d for d in c.get("/v1/dispatchers", headers=ADMIN).json()["dispatchers"]}
    for kid, name in [(a, "后期"), (b, "编导")]:
        assert scopes[kid]["label"] == name and scopes[kid]["tool"] == "程序 REST"
        assert rows(c.get(WB, headers=alice).json())[kid]["dispatcher_tool"] == "程序 REST"


def test_unused_command_replacement_is_scoped_to_its_owner(runtime):
    s, c = runtime
    create(c, "bobs")   # one lead per project, so each owner connects in a project they lead
    for email, pname in (("alice@example.org", "default"), ("bob@example.org", "bobs")):
        web = member(s, c, email, projects=(pname,))
        body = dict(name="桌面", client_type="codex", project=pname, owner_email=email, instance="agents")
        for attempt in range(2):
            command = c.post("/v1/connect", headers=web | LOCAL, json=body)
            assert command.status_code == 201 and command.json()["superseded"] == attempt
            claim = c.post("/v1/connect/claim", headers=LOCAL, json={"code": command.json()["code"]})
            assert claim.status_code == 200
        assert c.get("/v1/me", headers={"Authorization": "Bearer " + claim.json()["key"]}).is_success
    assert len(s.dispatcher_rows()) == 2


def test_automatic_name_stays_stable_across_profile_change_and_reset(runtime):
    s, c = runtime
    email = "alice@example.org"
    alice = member(s, c, email)
    issue_owned(c, alice, email, "alice")
    for reset in (False, True):
        assert c.post("/v1/me/key", headers=alice, json={"project": "default", "reset": reset}).is_success
        personal = s.db.one("SELECT id,name FROM client_keys WHERE client_type='personal' AND revoked_at IS NULL")
        label = s.dispatcher_display_for(personal["id"])["dispatcher_name"]
        if not reset:
            assert label.startswith("alice · ")
            original = label
            assert c.post("/v1/me/profile", headers=alice, json={"name": "编辑"}).is_success
        else:
            assert label == original and personal["name"] == "编辑"
