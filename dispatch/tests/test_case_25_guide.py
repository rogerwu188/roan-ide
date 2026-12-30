"""the admin page's guidance (start list, next steps in empty places, connect steps, term notes, confirmations).

Page only: no data interface and no rule changed, so this checks that the page carries each piece and that the
server's interfaces the start list reads are the existing ones. The click-through is done in a browser separately.
Run: python tests/test_case_25_guide.py
"""
import re
import sys
from pathlib import Path
from page_source import chinese


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from test_case_1_sessions import KEY, std_server  # noqa: E402, F401


def test_guide(std_server):
    html = chinese((ROOT / "server/static/admin.html").read_text())
    for needle, what in [
        ('id="guide"', "the start list's card"), ("剩余 ${left} 步", "its title"), ("box.hidden = off || ready", "hidden once complete"),
        ('const GUIDE_OFF = "ar_guide_off"', "put away: this browser only"),
        ('"/v1/tasks?limit=1&status=succeeded&project="', "completion from an existing interface"),
        ("function emptyNext", "empty places offer a next step"), ('id="sessNoneGo"', "no inbox sessions: a next step"),
        ("function connectSteps", "steps with the connect command"), ("⌘Q", "quit and reopen the client"),
        ("将覆盖同名配置", "connector name clash"), ("命令含密钥，仅显示一次，15 分钟内有效。", "the command carries a secret"),
        ("未接入", "a key not yet used"), ('id="cHelpBox"', "the steps again, without the key"),
        ("const TIPS = {", "term notes"), ('data-tip="project"', "?: project"), ('data-tip="psess"', "?: project session"),
        ('收件人通过桌面会话查收消息并回执。', "?: inbox recipient"), ('data-tip="client"', "?: client and its roles"),
        ('data-tip="dev"', "?: executor and device states"),
        ('n === "default" ? $t.text(defaultLabel) : n', "default shown as this site calls it (example-change)"),
        ('<meta name="ar-default-label" content="__DEFAULT_PROJECT_LABEL__">', "the site's label, filled in by the server"),
        ("吊销接入方 ", "confirm: revoke"), ("移除成员 ", "confirm: remove"), ('ask(`停用${staffKind(x)} ${staffLabel(x)}？`', "confirm: disable"), ("删除后密钥立即失效，历史记录和文件保留。", "confirm: archive"),
        ("function askRole", "confirm: role (example-change)"), ('class="need m"', "what needs an admin, said in place"),
        ("function paintFirstRun", "the owner's first screen"), ("function shareInvite", "words to send the invited colleague"),
    ]:
        assert needle in html, f"missing in the page: {what} ({needle})"
    guide = html[html.index("async function loadGuide"):html.index("async function archiveProject")]
    common, admin = guide.split('if (myRole === "admin") steps.unshift(')
    assert re.findall(r'\bt: "([^"]+)"', common) == ["固定会话（可选）", "首个任务", "任务进度"]
    assert 'b: "接入工具", go: () => showView("connect")' in common
    assert 't: "项目负责人"' in admin and 'm.role === "owner"' in common
    assert 'role === "admin" ? api("/v1/members")' in common
    assert '"/v1/tasks?limit=1&project="' in common
    assert 'startStep("#startProject"' in html and 'function renderStart(data)' in html
    invite = html[html.index('const first = m.role === "owner"'):html.index(': m.role === "admin" ?', html.index("function shareInvite"))]
    assert "接入工具" in invite and "在工具中提交任务" in invite
    assert not re.search("连接器|命令|终端|接入方|/v1/clients", guide + invite)
    print(f"page: every piece is there")
    # the page shows the words to send, never a key: nothing in shareInvite or showSteps reads one
    share = html[html.index("function shareInvite"):html.index('$("#mShareClose")')]
    steps = html[html.index("function showSteps"):html.index('$("#cHelpClose")')]
    assert not re.search(r"\.key\b|\.code\b|\.command\b", share + steps), "the invite words / the steps shown again read a key or a command"
    print("page: the invite words and the steps shown again use no key, code or command")
    # Revocation keeps its second click. Removing a terminal now uses a confirmation dialog.
    assert 'actionItem(w.id, "revoke", "吊销", "确认吊销")' in html
    assert 'ask(`移除 ${w.host}？`, "移除后凭据将被吊销，固定会话将无法使用此终端。", "移除", true)' in html
    assert "Coordinator" not in html, "the page names no deployment's own roles (standard interface)"
    style = html[html.index("#guide {"):html.index(".gstep button {") + 100]
    assert "—" not in guide and "box-shadow" not in style
    assert set(re.findall(r"font-size:\s*([^;]+);", style)) == {"var(--body)", "var(--caption)"}

    from fastapi.testclient import TestClient
    from server.app import app
    with TestClient(app, headers=KEY) as c:
        # what the start list reads, for a new project: no owner, no session, no finished order
        assert c.post("/v1/projects", json={"name": "redalert"}).status_code in (200, 201)
        assert c.get("/v1/tasks", params={"limit": 1, "project": "redalert"}).json()["tasks"] == []
        assert c.get("/v1/tasks", params={"limit": 1, "status": "succeeded", "project": "redalert"}).json()["tasks"] == []
        member = {"email": "owner@example.com", "invite": False, "role": "owner", "projects": ["redalert"]}
        assert c.post("/v1/members", json=member).status_code == 201
        assert any(m["role"] == "owner" and "redalert" in m["projects"] for m in c.get("/v1/members").json()["members"])
        assert c.get("/admin").status_code == 200
    print("example-change guide test: ok")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__]))
