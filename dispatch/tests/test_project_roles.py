"""per-project roles. The creator leads a project at once; the lead manages only that project; the lead
or an admin hands the role on; the one-time migration; the stored global owner value stays readable.
Synthetic SQLite and sessions only."""
from test_case_48_project_display_name import ADMIN, create, runtime  # noqa: F401
from test_case_79_personal_key_projects import member


def err(r):
    body = r.json()
    return body.get("error_code") or (body.get("detail") or {}).get("error_code")


def ids(c, web, name):
    r = c.get(f"/v1/projects/{name}/members", headers=web)
    assert r.is_success, r.text
    return {m["name"]: m for m in r.json()["members"]}


def test_creator_leads_only_own_project(runtime):
    s, c = runtime
    create(c, "shared")
    create(c, "vault")
    alice = member(c, s, "alice@example.invalid", "member", ["shared"])
    bob = member(c, s, "bob@example.invalid", "member", ["shared"])
    s.db.run("UPDATE members SET name=? WHERE email=?", "阿丽", "alice@example.invalid")
    s.db.run("UPDATE members SET name=? WHERE email=?", "小博", "bob@example.invalid")

    r = c.post("/v1/projects", headers=alice, json={"name": "alpha"})
    assert r.status_code == 201, r.text
    lead = c.get("/v1/projects/alpha/lead", headers=alice).json()
    assert (lead["my_role"], lead["can_edit"], lead["can_resolve"], lead["lead"]["name"]) == ("owner", True, True, "阿丽")
    # settings, sharing and 待合并 in the project she leads
    assert c.put("/v1/projects/alpha/repos", headers=alice, json={"repos": ["synth/alpha"]}).is_success
    r = c.post("/v1/projects/alpha/members", headers=alice, json={"email": "bob@example.invalid"})
    assert r.is_success, r.text
    roles = {m["name"]: m["role"] for m in r.json()["members"]}
    assert roles == {"阿丽": "owner", "小博": "member"} and "@" not in r.text
    assert c.get("/v1/projects/alpha/merge-requests", headers=alice).status_code == 200
    # workbench and list_my_projects say so
    r = c.get("/v1/me/workbench", headers=alice)
    assert r.is_success, r.text
    wb = {p["name"]: p for p in r.json()["projects"]}
    assert wb["alpha"]["my_role"] == "owner" and wb["alpha"]["manage"] is True
    assert wb["shared"]["my_role"] == "member" and wb["shared"]["manage"] is False
    key = c.post("/v1/me/key", headers=alice, json={"project": "alpha"}).json()["key"]
    mine = {p["name"]: p["my_role"] for p in c.get("/v1/projects", headers={"Authorization": "Bearer " + key}).json()["projects"]}
    assert mine == {"alpha": "owner", "shared": "member"}

    # the same person is only a 成员 in a project someone else leads, and nothing in one not shared with her
    assert c.get("/v1/projects/shared/lead", headers=alice).json()["my_role"] == "member"
    assert c.put("/v1/projects/shared/repos", headers=alice, json={"repos": ["x/y"]}).status_code == 403
    r = c.post("/v1/projects/shared/members", headers=alice, json={"email": "bob@example.invalid"})
    assert r.status_code == 403 and err(r) == "PROJECT_LEAD_REQUIRED"
    assert err(c.get("/v1/projects/shared/merge-requests", headers=alice)) == "MERGE_LEAD_REQUIRED"
    assert c.get("/v1/projects/vault/lead", headers=alice).status_code == 403
    assert c.put("/v1/projects/vault/repos", headers=alice, json={"repos": ["x/y"]}).status_code == 403
    # no 终端池, no system roles
    assert c.put("/v1/slots/h1/claude_code", headers=alice, json={"slots": 1}).status_code == 403
    assert c.get("/v1/members", headers=alice).status_code == 403
    # bob, a 成员 of alpha, may not manage it
    assert c.put("/v1/projects/alpha/repos", headers=bob, json={"repos": ["x/y"]}).status_code == 403
    assert err(c.post("/v1/projects/alpha/members", headers=bob, json={"email": "alice@example.invalid"})) \
        == "PROJECT_LEAD_REQUIRED"

    # the lead hands the role to bob: rights move with it
    people = ids(c, alice, "alpha")
    r = c.put("/v1/projects/alpha/lead", headers=alice, json={"member_id": people["小博"]["member_id"]})
    assert r.is_success and r.json()["lead"]["name"] == "小博", r.text
    assert c.put("/v1/projects/alpha/repos", headers=alice, json={"repos": ["x/y"]}).status_code == 403
    assert c.put("/v1/projects/alpha/repos", headers=bob, json={"repos": ["synth/beta"]}).is_success
    assert c.get("/v1/projects/alpha/lead", headers=alice).json()["my_role"] == "member"
    # the lead cannot leave; others can be taken off
    r = c.delete(f"/v1/projects/alpha/members/{people['小博']['member_id']}", headers=bob)
    assert r.status_code == 409 and err(r) == "LEAD_CANNOT_LEAVE"
    r = c.delete(f"/v1/projects/alpha/members/{people['阿丽']['member_id']}", headers=bob)
    assert r.is_success and list(ids(c, bob, "alpha")) == ["小博"]
    # an admin reassigns any project; the new lead must be in it
    r = c.put("/v1/projects/alpha/lead", headers=ADMIN, json={"member_id": people["阿丽"]["member_id"]})
    assert r.status_code == 400 and err(r) == "LEAD_NOT_MEMBER"
    assert c.post("/v1/projects/alpha/members", headers=ADMIN, json={"member_id": people["阿丽"]["member_id"]}).is_success
    r = c.put("/v1/projects/alpha/lead", headers=ADMIN, json={"member_id": people["阿丽"]["member_id"]})
    assert r.is_success and r.json()["lead"]["name"] == "阿丽"
    # the members page lists the projects each person leads
    rows = {m["name"]: m for m in c.get("/v1/members", headers=ADMIN).json()["members"]}
    assert rows["阿丽"]["lead_projects"] == ["alpha"] and rows["小博"]["lead_projects"] == []


def test_migration_three_cases_and_legacy_owner(runtime):
    s, c = runtime
    for name in ("p1", "p2", "p3"):
        create(c, name)
    carol = member(c, s, "carol@example.invalid", "member", ["p1"])
    member(c, s, "owen@example.invalid", "owner", ["p2"])
    member(c, s, "olga@example.invalid", "owner", ["p2"])
    s.db.run("UPDATE members SET created_at='2026-01-01T00:00:00Z', name='欧文' WHERE email='owen@example.invalid'")
    s.db.run("UPDATE members SET created_at='2026-02-01T00:00:00Z', name='奥尔加' WHERE email='olga@example.invalid'")
    s.db.run("UPDATE members SET name='卡罗' WHERE email='carol@example.invalid'")
    # as before this release: creators recorded, no lead rows, migration not run
    s.db.run("UPDATE projects SET creator_email='carol@example.invalid' WHERE name='p1'")
    s.db.run("UPDATE projects SET creator_email='gone@example.invalid' WHERE name='p2'")
    s.db.run("UPDATE projects SET creator_email=NULL WHERE name='p3'")
    s.db.run("DELETE FROM project_leads")
    s.db.run("DELETE FROM meta WHERE key=?", s.project_roles.MIGRATED)

    report = s.project_roles.migrate(s.db, s.project())
    assert report["p1"] == {"lead": "carol@example.invalid", "from": "creator", "others": []}
    assert report["p2"] == {"lead": "owen@example.invalid", "from": "owner", "others": ["olga@example.invalid"]}
    assert report["p3"] == {"lead": None, "from": None, "others": []}
    assert s.project_roles.migrate(s.db, s.project()) is None          # once; running again changes nothing
    assert s.project_roles.lead_email(s.db, "p2") == "owen@example.invalid"
    named = c.get("/v1/role-migration", headers=ADMIN).json()["projects"]
    assert named["p2"] == {"lead": "欧文", "from": "owner", "others": ["奥尔加"]} and "@" not in str(named)
    lead = c.get("/v1/projects/p3/lead", headers=ADMIN).json()
    assert lead["lead"] is None and lead["lead_missing"] is True

    # the stored global owner value is still read by the old member list
    rows = {m["email"]: m for m in c.get("/v1/members", headers=ADMIN).json()["members"]}
    assert rows["olga@example.invalid"]["role"] == "owner" and rows["olga@example.invalid"]["role_label"] == "项目负责人"
    assert rows["olga@example.invalid"]["projects"] == ["p2"]
    # ... but rights come from project roles: olga (owner value, not the lead) may not change p2; carol may p1
    olga = {"Cookie": s.SESSION_COOKIE + "=olga@example.invalid", "X-AR-Session": "1"}
    owen = {"Cookie": s.SESSION_COOKIE + "=owen@example.invalid", "X-AR-Session": "1"}
    assert c.put("/v1/projects/p2/repos", headers=olga, json={"repos": ["x/y"]}).status_code == 403
    assert c.put("/v1/projects/p2/repos", headers=owen, json={"repos": ["x/y"]}).is_success
    assert c.put("/v1/projects/p1/repos", headers=carol, json={"repos": ["x/y"]}).is_success
    assert c.get("/v1/me", headers=olga).is_success


def test_candidates_with_the_same_name_carry_an_email_for_managers_only(runtime):
    s, c = runtime
    create(c, "shared")
    webs = {n: member(c, s, f"{n}@example.invalid", "member", ["shared"]) for n in ("maintainer1", "maintainer2", "alice")}
    s.db.run("UPDATE members SET name='Maintainer' WHERE email='maintainer1@example.invalid'")
    s.db.run("UPDATE members SET name='maintainer ' WHERE email='maintainer2@example.invalid'")
    s.db.run("UPDATE members SET name='Alice' WHERE email='alice@example.invalid'")
    s.db.run("DELETE FROM project_leads WHERE project='shared'")

    def emails(web):
        r = c.get("/v1/projects/shared/lead", headers=web)
        assert r.is_success, r.text
        return r.text, sorted((m["name"], m.get("email")) for m in r.json().get("candidates", []))
    named = [("Alice", None), ("Maintainer", "maintainer1@example.invalid"), ("maintainer", "maintainer2@example.invalid")]
    assert [x for x in emails(ADMIN)[1] if x in named] == named
    text, found = emails(webs["alice"])          # a plain member: no candidates, no email
    assert found == [] and "@" not in text
    s.project_roles.set_lead(s.db, "shared", "alice@example.invalid", "test", s.now())
    assert emails(webs["alice"])[1] == named     # the lead may hand the role on
    text, found = emails(webs["maintainer1"])
    assert found == [] and "@" not in text
    assert "@" not in c.get("/v1/projects/shared/members", headers=webs["alice"]).text
