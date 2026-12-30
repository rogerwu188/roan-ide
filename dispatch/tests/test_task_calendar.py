"""Calendar totals, scope and cursors use the same visible tasks as the feed."""
import pytest

from test_case_48_project_display_name import ADMIN, create, login, runtime  # noqa: F401


@pytest.fixture
def calendar(runtime):
    s, c = runtime
    create(c, "private")
    member = login(s, c, "member", ["default"])
    for tid, title, actor, project, status, at in (
            ("ticket-1", "校验%_!", "周清", "default", "succeeded", "15:59:59.999999"),
            ("ticket-2", "校验记录", "周清", "default", "failed", "16:00:00.000000"),
            ("ticket-3", "记录", "Zoe", "default", "succeeded", "16:30:00.000000"),
            ("ticket-4", "校验隐私", "Kim", "private", "succeeded", "16:31:00.000000")):
        s.db.run("""INSERT INTO tasks(id,title,submitter,project,kind,status,adapter,client,created_at,submitter_member_id)
                    VALUES(?,?,?,?,'run',?,'codex','ide',?,(SELECT instance_id FROM members WHERE email=?))""",
                 tid, title, actor, project, status, "2026-12-25T" + at + "Z",
                 "member@example.org" if tid != "ticket-3" else None)
    return c, member


def test_list_contract_search_scope_and_totals(calendar):
    c, member = calendar

    def read(auth=ADMIN, **params):
        answer = c.get("/v1/tasks", headers=auth, params=params)
        assert answer.is_success, answer.text
        return answer.json()

    plain = read()
    assert set(plain) == {"tasks"}
    assert read(q=" ") == plain
    assert read(counts="day")["tasks"] == plain["tasks"]
    assert read(member, q="校验", counts="day", tz_offset=480)["counts"] == {"2026-12-25": 1, "2026-12-26": 1}
    assert read(member, q="隐私", counts="day") == {"tasks": [], "counts": {}}
    assert read(member, q="TICKET-3")["tasks"][0]["submitter"] == "Zoe"
    assert read(q="zoE")["tasks"][0]["id"] == "ticket-3"
    assert [t["id"] for t in read(q="%_!")["tasks"]] == ["ticket-1"]
    assert read(q="周清", counts="day")["counts"] == {"2026-12-25": 2}
    assert read(member="member@example.org", project="default", status="failed", client="ide",
                q="校验", counts="day")["counts"] == {"2026-12-25": 1}
    assert c.get("/v1/tasks?member=admin@example.org&counts=day&q=校验", headers=member).status_code == 403


def test_calendar_midnight_and_pagination(calendar):
    c, _ = calendar
    params = dict(q="ticket", since="2026-12-26T00:00:00+08:00", counts="day", tz_offset=480, limit=1)
    first = c.get("/v1/tasks", params=params, headers=ADMIN).json()
    assert first["counts"] == {"2026-12-26": 3}
    assert [t["id"] for t in first["tasks"]] == ["ticket-4"]
    second = c.get("/v1/tasks", params=dict(params, before=first["tasks"][0]["created_at"]), headers=ADMIN).json()
    assert second["counts"] == first["counts"]
    assert [t["id"] for t in second["tasks"]] == ["ticket-3"]
    for invalid in (dict(since="bad"), dict(tz_offset=-999, counts="day"), dict(counts="week")):
        assert c.get("/v1/tasks", params=invalid, headers=ADMIN).status_code in (400, 422)
