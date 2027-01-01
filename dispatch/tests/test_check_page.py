"""What the terminal page says about a missing login, a sandbox that cannot start and the memory protection.
Synthetic terminals only. CHECK_SHOTS=<dir> also writes the page as an image."""
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from test_admin_members_browser import browser  # noqa: F401
from test_terminal_pool import english_pool, pool  # noqa: F401

WHY = "bwrap: Can't create file at ~/.config/agent-runtime/env: Read-only file system (code -32603)"
SANDBOX = "Codex 无法启动沙箱，与账号无关，不用重新登录。"
FIX = "sudo systemctl set-property user.slice MemoryMin=1024M"


def show(page, tab, usage=None, **worker):
    """Terminal 1 with these check results, opened at one tab."""
    page.evaluate("""([usage, worker]) => {
      seedPool(3);
      const w = data.workers.workers[0];
      Object.assign(w, worker);
      for (const u of usage) Object.assign(w.usage.find(x => x.adapter === u.adapter), {usable: false, windows: [], pct: null}, u);
      poolTest.redraw();
    }""", [usage or [], worker])
    card = page.locator("#workers .dev").first
    if "open" not in card.get_attribute("class").split():
        card.locator(".r").click()
    card.locator(f'[data-tab="{tab}"]').click()
    return card


def signed_out(adapter, **more):
    return dict(adapter=adapter, health="auth", health_label="未接入", unused=True, **more)


def test_a_terminal_without_a_login_says_how_to_sign_in(pool):  # noqa: F811
    card = show(pool, "quota", [signed_out("claude_code"),
                                dict(adapter="codex", health="auth", health_label="登录失效", health_reason="未登录")])
    boxes = card.locator(".poolLogin")
    expect(boxes).to_have_count(2)
    for box, tool in ((boxes.nth(0), "Claude Code"), (boxes.nth(1), "Codex")):
        expect(box).to_contain_text(f"这台终端还没有登录 {tool}。桌面软件的登录不算，请在这台终端运行下面的命令登录。")
    # The commands are those of the 接入 window, one copy button each.
    known = pool.evaluate("poolTest.logins()")
    assert [boxes.nth(i).locator("pre").all_inner_texts() for i in (0, 1)] == known
    pool.evaluate("window.copied=[]; Object.defineProperty(navigator,'clipboard',{configurable:true,"
                  "value:{writeText:async t=>{copied.push(t)}}})")
    boxes.nth(1).locator("button").click()
    expect(boxes.nth(1).locator("button")).to_have_text("已复制")
    assert pool.evaluate("copied") == known[1]


def test_wsl_uses_the_windows_command(pool):  # noqa: F811
    card = show(pool, "quota", [signed_out("claude_code")], machine=dict(os="wsl", wsl_distro="Ubuntu"))
    box = card.locator(".poolLogin")
    expect(box).to_contain_text("PowerShell")
    expect(box.locator("pre")).to_contain_text("wsl")


@pytest.mark.parametrize("usage", [
    dict(adapter="claude_code", health="ok", usable=True),
    dict(adapter="claude_code", health="error", health_reason="退出码 3"),
    signed_out("claude_code", account_type="relay", base_host="relay.example.com"),
])
def test_no_login_box_where_a_login_is_not_the_answer(pool, usage):  # noqa: F811
    expect(show(pool, "quota", [usage]).locator(".poolLogin")).to_have_count(0)


def test_sandbox_failure_is_not_an_account_problem(pool, english_pool):  # noqa: F811
    broken = dict(adapter="codex", health="error", health_label="异常", health_kind="sandbox",
                  health_reason=WHY[:80], health_detail=WHY)
    card = show(pool, "quota", [broken], worker_version_label="1.2.3")
    box = card.locator(".poolSandbox")
    for text in (SANDBOX, "只影响沙箱模式的项目。", "原因：" + WHY, "终端程序版本：1.2.3"):
        expect(box).to_contain_text(text)
    for mode, text in (("internal", "只影响沙箱模式的项目。"),
                       ("sandbox", "只影响沙箱模式的项目。这台终端设为沙箱模式，在这里运行的项目都受影响。")):
        expect(show(pool, "quota", [broken], trust_mode=mode).locator(".sandboxOnly")).to_have_text(text)
    expect(card.locator(".poolLogin")).to_have_count(0)
    assert pool.evaluate("u => poolTest.fault(u)", broken) == dict(label="无法启动沙箱", hint="与账号无关，不用重新登录。")
    expect(show(english_pool, "quota", [broken]).locator(".poolSandbox")).to_contain_text("No need to sign in again")


def test_other_errors_keep_the_useful_line(pool):  # noqa: F811
    long = "startup check: " + "a plain word " * 18
    card = show(pool, "quota", [dict(adapter="codex", health="error", health_label="异常",
                                     health_reason=long[:80], health_detail=long.strip())])
    expect(card.locator(".poolAccounts")).to_contain_text(long.strip())
    label = pool.evaluate("u => poolTest.fault(u).label", dict(adapter="codex", health="error", health_detail=long))
    assert len(label) == 80 and label.endswith("…")
    # A terminal with an older program sends the short line only.
    old = dict(adapter="codex", health="error", health_label="异常", health_reason="failed to load")
    expect(show(pool, "quota", [old]).locator(".poolAccounts")).to_contain_text("failed to load")
    assert pool.evaluate("u => poolTest.fault(u).label", old) == "failed to load"


def test_memory_note_is_optional_and_neutral(pool):  # noqa: F811
    for state in ("min", "basic", "split", "high", "unavailable", "ok"):
        command = FIX if state not in ("ok", "unavailable") else ""
        card = show(pool, "run", memory_protection=dict(state=state, command=command))
        line = card.locator(".memoryGuard")
        expect(line).to_contain_text("工位内存保护已生效" if state == "ok" else "工位使用基础内存保护")
        assert not line.evaluate("e => e.matches('.bad,.warn') || e.querySelector('.bad,.warn')")
        expect(card.locator(".poolHint")).to_have_count(0)
        expect(pool.locator("#mnDevBad")).to_have_text("")
        if command:
            expect(line.locator("code")).to_be_hidden()
            line.locator("summary").click()
            expect(line.locator("code")).to_have_text(FIX)
            expect(line.locator("button")).to_have_text("复制命令")
            line.locator("summary").click()
        else:
            expect(line.locator("summary")).to_have_count(0)


def test_a_full_access_terminal_shows_no_sandbox_problem(pool):  # noqa: F811
    """What the server sends for it when the components are missing (tests/test_isolation.py)."""
    card = show(pool, "quota", [dict(adapter="codex", health="ok", health_label="可用", usable=True)],
                trust_mode="internal", onboard=dict(blocked=[], isolation=None))
    expect(card.locator(".poolAccounts")).to_contain_text("可用")
    expect(card.locator(".poolSandbox, .isoRow, .sandboxOnly")).to_have_count(0)
    expect(card).not_to_contain_text("沙箱模式")
    expect(card).not_to_contain_text("环境检查异常")
    assert pool.evaluate("u => poolTest.fault(u)", dict(adapter="codex", health="ok", usable=True)) is None


def test_image(pool):  # noqa: F811
    folder = os.environ.get("CHECK_SHOTS")
    card = show(pool, "quota", [signed_out("claude_code"), dict(
        adapter="codex", health="error", health_label="异常", health_kind="sandbox", health_reason=WHY[:80], health_detail=WHY)],
        worker_version_label="1.2.3", trust_mode="sandbox")
    for width in (1440, 390):
        pool.set_viewport_size(dict(width=width, height=1050))
        assert card.locator(".poolAccounts").evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        if folder:
            pool.locator("#devCard").screenshot(path=str(Path(folder, f"terminal-{width}.png")))
    pool.set_viewport_size(dict(width=1440, height=1050))
    if folder:
        show(pool, "run", memory_protection=dict(state="basic", missing=[dict(unit="user.slice", mb=0, need=1024)], command=FIX))
        pool.locator("#devCard").screenshot(path=str(Path(folder, "terminal-memory.png")))
