"""No real credentials, external accounts, desktop sessions or system modifications."""
import asyncio
import hashlib
import json
import subprocess
from types import SimpleNamespace

import pytest

from worker import cloud_desktop as client, desktop_install as setup, desktop_login as login


def test_login_launchers(tmp_path, monkeypatch):
    files = {}
    monkeypatch.setattr(setup, "BASE", tmp_path)
    monkeypatch.setattr(setup, "write", lambda path, text, mode=0o644: files.update({str(path): (text, mode)}))
    monkeypatch.setattr(setup, "user_file", lambda path, text, mode="644", **kw: files.update({path: (text, int(mode, 8))}))
    for lang in ("zh", "ja", "ko", "en", "es"):
        setup.shortcuts(lang)
        session, mode = files[setup.SESSION]
        assert mode == 0o755
        subprocess.run(["sh", "-n"], input=session.encode(), check=True)
        assert "metadata::xfce-exe-checksum" in session and "roan-*" not in session
        assert "/desktop-icons/icon-size" in session and "-s 48" in session
        assert "/Net/IconThemeName" in session and "Yaru" in session
        assert lang in login.MESSAGES
        for name in login.COMMANDS:
            icon, mode = files["Desktop/roan-" + name + ".desktop"]
            assert mode == 0o755 and hashlib.sha256(icon.encode()).hexdigest() in session
            assert "Name=" + setup.TITLES[lang].format(name) in icon and "Name[" not in icon
            image = "terminal-app" if name == "GPT" else "passwords-app"
            assert f"Icon=/usr/share/icons/Yaru/48x48/apps/{image}.png" in icon
            assert name + " " + lang in files["/usr/local/bin/roan-login-" + name.lower()][0]
        assert "TZ=" not in session and "LANG=" not in session


def test_refresh_on_installed_heartbeat(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "BASE", tmp_path)
    monkeypatch.setattr(client.sys, "platform", "linux")
    cmd = dict(attempt="a"*32, generation="b"*32, server="", key="", stored=True, reset=False, language="ko")
    (tmp_path / "progress").write_text(json.dumps(dict(step="installed", attempt="manual")))
    worker = SimpleNamespace(host="cloud-" + "c"*32, worker_id="example", url="https://local.invalid")
    calls = []

    def run(*args, data=None):
        if "--sync" in args:
            return json.dumps(dict(id="123456789", state="ready", refresh=json.loads(data)["language"])).encode()
        calls.append(args)
        raise subprocess.CalledProcessError(1, "systemd-run")

    monkeypatch.setattr(client, "run", run)
    for _ in range(2):
        asyncio.run(client.update(worker, cmd))
        assert worker.desktop_progress["state"] == "ready" and worker.desktop_progress["id"] == "123456789"
    assert len(calls) == 1 and "--no-block" in calls[0]
    assert calls[0][-3:] == ("--refresh", "--language", "ko")
    worker.desktop_retry = ("ko", 0)
    asyncio.run(client.update(worker, cmd))
    assert len(calls) == 2
    asyncio.run(client.update(worker, dict(cmd, language="es", attempt="f"*32)))
    assert calls[-1][-1] == "es"


def test_refresh_is_separate_and_repeatable(tmp_path, monkeypatch):
    monkeypatch.setattr(setup, "BASE", tmp_path)
    (tmp_path / "progress").write_text('{"step":"installed"}')
    operations = []
    monkeypatch.setattr(setup, "as_user", lambda *args, **kw: operations.append(args))
    monkeypatch.setattr(setup, "shortcuts", lambda lang: operations.append((lang,)))
    monkeypatch.setattr(setup.subprocess, "run", lambda args, **kw: SimpleNamespace(stdout="installed")
                        if args[0] == "dpkg-query" else pytest.fail(args[0]))
    for key in ("owner", "credential"):
        (tmp_path / key).write_text("unchanged")
    assert setup.needs_refresh("zh")
    (tmp_path / "shortcuts").write_bytes(b"\xff")
    assert setup.needs_refresh("zh")
    for _ in range(2):
        setup.refresh("zh")
        assert not setup.needs_refresh("zh") and setup.needs_refresh("es")
        assert all((tmp_path / key).read_text() == "unchanged" for key in ("owner", "credential"))
    assert operations == [("zh",), (setup.SESSION,)] * 2


def test_only_official_urls():
    for host in login.HOSTS:
        address = "https://" + host + "/oauth/authorize?client_id=demo&state="
        assert login.authorization("Link: \033[36m" + address + "\r\nabc%20def\033[0m\n") == address + "abc%20def"
    for link in ("https://claude.ai.invalid/oauth/x", "http://claude.ai/oauth", "https://bad@claude.ai/oauth",
                 "https://evil.invalid/?https://claude.ai/oauth", "https://claude.ai/a", "https://claude.ai/oauth\\bad"):
        assert not login.authorization(link)


@pytest.mark.parametrize("name", ["Claude", "GPT"])
@pytest.mark.parametrize("status", [0, 1])
def test_sign_in(tmp_path, monkeypatch, capfd, name, status):
    tool = tmp_path / login.COMMANDS[name][0]
    tool.write_text("""#!/bin/sh
test "$*" = "%s" || exit 2
printf 'https://claude.ai/oauth/authorize?state=\033[0m\nexample\n'
echo 'fixture only'
sleep .55
exit %d
""" % (" ".join(login.COMMANDS[name][1:]), status))
    tool.chmod(0o755)
    opened = []
    monkeypatch.setenv("PATH", str(tmp_path) + ":/usr/bin")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(login, "windows", lambda: [])
    monkeypatch.setattr(login, "browser", lambda url, marker: opened.append(url) or True)
    assert login.login(name, "zh") == status
    assert opened == [login.DEVICE if name == "GPT" else "https://claude.ai/oauth/authorize?state=example"]
    terminal, errors = capfd.readouterr()
    assert "fixture only" in terminal and ("重试" if status else "登录成功，可以关闭这个窗口") in terminal
    assert not errors and list(tmp_path.iterdir()) == [tool]


def test_browser_hook_and_printed_url_open_only_one_window(tmp_path, monkeypatch):
    launches = []
    monkeypatch.setattr(login, "windows", lambda: [])
    monkeypatch.setattr(login, "position_browser", lambda existing: None)
    monkeypatch.setattr(login.subprocess, "Popen", lambda args, **kw: launches.append((args, kw)))
    marker = tmp_path / "opened"
    assert not login.browser("https://example.invalid/oauth/authorize", marker)
    url = "https://claude.ai/oauth/authorize?state=demo-only"
    assert login.browser(url, marker) and login.browser(url, marker)
    assert len(launches) == 1 and not list(marker.iterdir())
    args, opts = launches[0]
    assert args[0] == "/usr/bin/google-chrome-stable" and args[-1] == url
    assert "--incognito" in args and "--new-window" in args
    assert opts["stdout"] == opts["stderr"] == subprocess.DEVNULL
