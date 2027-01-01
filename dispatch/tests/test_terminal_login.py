"""Stub both official CLIs and installers. No contact with a real service."""

import pytest
from playwright.sync_api import expect

from browser_env import needs_chrome
from test_web_terminal import WID, empty_db, eventually, live, page, shot, site, station  # noqa: F401

pytestmark = needs_chrome
CLAUDE = """#!/bin/sh
if [ "$*" = "auth status" ]; then test -f "$HOME/claude-ok"; exit $?; fi
test "$*" = "auth login" || exit 1
printf '\\033[36mhttps://claude.ai/oauth/authorize?client_id=demo-client&redirect_uri=https%%3A%%2F%%2Fclaude.ai%%2Fcomplete&state='
sleep .08
printf '\\nexample-only-12345\\033[0m\\n'
echo 'Paste code here if prompted:'
read -r secret
test "$secret" = "demo-only-claude#fiction" || exit 1
touch "$HOME/claude-ok"
echo 'Login successful'
"""
GPT = """#!/bin/sh
if [ "$*" = "login status" ]; then test -f "$HOME/codex-ok"; exit $?; fi
test "$*" = "login --device-auth" || exit 1
echo '1. Open this link in your browser'
printf '   \\033[36mhttps://auth.openai.com/codex/device\\033[0m\\n'
echo '2. Enter this one-time code'
echo '   DEMO-12345'
while ! test -f "$HOME/confirm"; do sleep .1; done
touch "$HOME/codex-ok"
echo 'Successfully logged in'
"""


def install(home, name, contents):
    path = home / "bin" / name
    path.write_text(contents)
    path.chmod(0o700)


def check_clean(log, page):
    storage = page.evaluate("JSON.stringify([localStorage,sessionStorage])")
    for secret in ("demo-only-claude", "example-only-12345", "DEMO-12345", "auth.openai.com/codex/device"):
        assert secret not in log and secret not in storage


@pytest.mark.parametrize("mode", ["claude_code","codex"])
def test_account(site, page, mode, caplog, capfd):
    claude = mode == "claude_code"
    install(site.home, "claude" if claude else "codex", CLAUDE if claude else GPT)
    service = page.locator(f'.wtActions [data-service="{mode}"]')
    start = service.locator("button")
    expect(start).to_have_text("登录 Claude" if claude else "登录 GPT")
    start.click()
    expect(page.locator(".wtStatus")).to_have_text("已连接", timeout=10000)
    guide = page.locator(".wtGuide")
    launch = guide.locator(".wtLaunch")
    expect(launch).to_have_text("打开登录页")
    assert launch.get_attribute("rel") == "noopener noreferrer"
    assert launch.get_attribute("target") == "_blank"
    assert launch.get_attribute("href") == ("https://claude.ai/oauth/authorize?client_id=demo-client&redirect_uri="
          "https%3A%2F%2Fclaude.ai%2Fcomplete&state=example-only-12345" if claude else "https://auth.openai.com/codex/device")
    page.context.route("https://**", lambda r: r.fulfill(body="Demo confirmation"))
    with page.expect_popup() as opened:
        launch.click()
    opened.value.close()
    page.bring_to_front()
    if not claude:
        expect(guide.locator("code")).to_have_text("DEMO-12345")
    name = "claude" if claude else "gpt"
    shot(page, name+"-desktop")
    page.set_viewport_size({"width":390,"height":844})
    page.wait_for_timeout(250)
    shot(page, name+"-mobile")
    assert guide.evaluate("n => n.scrollWidth <= n.clientWidth")
    if claude:
        field = guide.locator("input")
        field.fill("demo-only-claude#fiction")
        guide.get_by_text("提交", exact=True).click()
    else:
        guide.get_by_text("复制", exact=True).click()
        assert page.evaluate("navigator.clipboard.readText()") == "DEMO-12345"
        (site.home / "confirm").touch()
    expect(guide.locator(".wtMessage")).to_have_text("已登录")
    expect(guide.locator(".wtLaunch")).to_have_count(0)
    expect(page.locator(".wtScreen")).not_to_contain_text("demo-only-claude")
    eventually(lambda: site.s.db.terminals.accounts.get(WID, {}).get(mode), seconds=8)
    workers = site.c.get("/v1/workers", headers=site.headers()).json()["workers"]
    assert workers[0]["terminal_accounts"][mode] is True
    page.locator(".wtClose").click()
    expect(service).to_contain_text("已登录")
    expect(start).to_have_text("重新登录")
    check_clean(caplog.text + str(capfd.readouterr()) + repr(site.s.db.all("SELECT * FROM audit_log")), page)


def test_device_disabled_and_untrusted_urls(page, site):
    install(site.home, "codex", """#!/bin/sh
echo 'https://auth.openai.com.invalid/codex/device'
echo 'https://auth.openai.com@evil.invalid/codex/device'
echo 'https://evil.invalid/?https://auth.openai.com/codex/device'
echo 'https://auth.openai.com:444/codex/device'
echo 'http://auth.openai.com/codex/device'
echo 'https://claude.ai/oauth/authorize'
echo 'device code login is disabled'
sleep 1
exit 1
""")
    page.locator('.wtActions [data-service="codex"] button').click()
    expect(page.locator(".wtScreen")).to_contain_text("disabled")
    page.wait_for_timeout(300)
    expect(page.locator(".wtLaunch")).to_have_count(0)
    expect(page.locator(".wtMessage")).to_contain_text("工作区权限")
    expect(page.locator(".wtGuide button")).to_have_text("重试")


@pytest.mark.parametrize("name,mode,url", [("codex","codex","https://chatgpt.com/codex/install.sh"),
                                           ("claude","claude_code","https://claude.ai/install.sh")])
def test_missing_install(page, site, name, mode, url):
    home = site.home
    site.worker.adapters.remove(mode)
    install(home, "curl", f"""#!/bin/sh
test "$*" = "-fsSL {url}" || exit 1
echo 'mv "$HOME/bin/pending" "$HOME/bin/{name}"'
""")
    if mode == "codex":
        # On narrow screens a complete device URL can fill the entire line.
        # The code on the next line must not get joined to it.
        page.set_viewport_size({"width":320,"height":700})
        install(home, "pending", GPT.replace("echo '2. Enter this one-time code'\n", ""))
    else:
        install(home, "pending", CLAUDE)
    page.locator(f'.wtActions [data-service="{mode}"] button').click()
    expect(page.locator(".wtMessage")).to_contain_text("还没有安装")
    assert not (home / "bin" / name).exists()
    page.locator(".wtGuide").get_by_text("安装", exact=True).click()
    expect(page.locator(".wtLaunch")).to_be_visible()
    assert (home / "bin" / name).exists()
    if mode == "codex":
        expect(page.locator(".wtLaunch")).to_have_attribute("href", "https://auth.openai.com/codex/device")
        (home / "confirm").touch()
    else:
        page.locator(".wtGuide input").fill("demo-only-claude#fiction")
        page.locator(".wtGuide").get_by_text("提交", exact=True).click()
    expect(page.locator(".wtMessage")).to_have_text("已登录")
    eventually(lambda: mode in site.worker.adapters and not site.worker.station_registering, seconds=8)
    page.locator(".wtClose").click()
