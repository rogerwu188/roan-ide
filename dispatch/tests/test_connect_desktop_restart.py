"""connect.sh: restart Claude desktop on macOS after its configuration changed; bash 3.2-safe "$var" + CJK.

macOS is simulated with fake uname / pgrep / osascript / open on a private PATH. The answer to the
restart question comes from ROAN_TTY (a test-only stand-in for /dev/tty). Keys are placeholders.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "server/static/connect.sh"
ORIGIN = "https://synthetic.invalid"
KEY = "ark_c_" + "placeholder_" * 3
OTHER_KEY = "ark_c_" + "otherplaceholder_" * 2
VERIFY = "接好后新开一个对话，直接说要做的事。还没有项目时，说『用算力池新建一个项目，名称是……』。"
QUESTION = "现在帮你重启 Claude 桌面让它生效吗？正在进行的对话会中断。回车＝重启，输入 n＝稍后自己重启："
RESTARTED = "Claude 桌面：已接好，已帮你重启。新开一个对话即可"
NOT_RUNNING = "Claude 桌面：已接好。现在打开 Claude，新开一个对话"
QUIT_YOURSELF = "Claude 桌面：配置已写好，但要完全退出 Claude（按 ⌘Q，不是关窗口）再打开才生效"
REAL_NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not REAL_NODE, reason="needs node to run connect.sh's JSON writer")

FAKE_PGREP = """#!/bin/sh
echo "pgrep $*" >> "$FAKE_LOG"
[ "$1" = -x ] && [ "$2" = Claude ] && [ -f "$FAKE_STATE/running" ]
"""
FAKE_OSASCRIPT = """#!/bin/sh
echo "osascript $*" >> "$FAKE_LOG"
[ -f "$FAKE_STATE/quit_fails" ] && exit 1
case "$*" in *'tell application "Claude" to quit'*) rm -f "$FAKE_STATE/running" ;; esac
exit 0
"""
FAKE_OPEN = """#!/bin/sh
echo "open $*" >> "$FAKE_LOG"
[ -f "$FAKE_STATE/open_fails" ] && exit 1
touch "$FAKE_STATE/running"
"""


@pytest.fixture
def mac(tmp_path):
    tmp_path = tmp_path.resolve()
    home, work, tools, state = (tmp_path / n for n in ("home", "work", "bin", "state"))
    for folder in (home, work, tools, state):
        folder.mkdir()
    (tools / "python3").symlink_to(sys.executable)
    for name in ("mkdir", "dirname", "chmod", "mv", "grep", "cat", "rm", "ln", "sed", "tr", "head", "date",
                 "cp", "touch", "sleep", "curl", "tar", "gzip", "mktemp", "df", "sha256sum", "shasum"):
        if shutil.which(name):
            (tools / name).symlink_to(shutil.which(name))
    scripts = {
        "uname": '#!/bin/sh\ncase "$1" in -m) echo arm64 ;; *) echo Darwin ;; esac\n',
        # any node >= 18 on PATH is used as is (the real one only runs the JSON writer)
        "node": f'#!/bin/sh\nif [ "$1" = --version ]; then echo v22.0.0; exit 0; fi\nexec "{REAL_NODE}" "$@"\n',
        "npx": "#!/bin/sh\nexit 0\n",
        "pgrep": FAKE_PGREP, "osascript": FAKE_OSASCRIPT, "open": FAKE_OPEN,
    }
    for name, body in scripts.items():
        (tools / name).write_text(body)
        (tools / name).chmod(0o755)
    rendered = tmp_path / "connect.sh"
    # batch mode's Python helper takes the platform from sys.platform: make it macOS too
    rendered.write_text(SCRIPT.read_text().replace("__AR_SERVER_URL__", ORIGIN)
                        .replace('Path("/Applications")', 'home.parent / "Applications"')
                        .replace("platform = sys.platform", "platform = 'darwin'"))
    log = tmp_path / "calls.log"
    desktop = home / "Library/Application Support/Claude/claude_desktop_config.json"

    def run(*args, answer=None, key=KEY, running=True, batch=False, extra_env=None):
        (state / "running").unlink(missing_ok=True)
        if running:
            (state / "running").touch()
        log.write_text("")
        env = dict(HOME=str(home), PATH=str(tools), ROAN_KEY=key, TMPDIR=str(tmp_path),
                   FAKE_LOG=str(log), FAKE_STATE=str(state))
        if answer is not None:
            tty = tmp_path / "tty"
            tty.write_text(answer)
            env["ROAN_TTY"] = str(tty)
        else:
            # no terminal at all: point the stand-in at something that cannot be opened
            env["ROAN_TTY"] = str(tmp_path / "no-such-tty")
        env.update(extra_env or {})
        head = (["--clients", "claude_desktop,codex"] if batch else ["--client", "claude_desktop"])
        p = subprocess.run(["/bin/bash", "-s", "--", *head, "--instance", "roan-agent", *args],
                           cwd=work, env=env, input=rendered.read_text(), capture_output=True, text=True,
                           timeout=120)
        out = p.stderr + p.stdout
        assert KEY not in out and OTHER_KEY not in out, out
        assert p.returncode == 0, out
        return p, log.read_text().splitlines()

    desktop.parent.mkdir(parents=True)
    (home / ".codex").mkdir()
    return dict(run=run, desktop=desktop, state=state, home=home, tools=tools, tmp=tmp_path)


def summary(p):
    """stdout ends with: "", <client line>, "", verify."""
    lines = p.stdout.rstrip("\n").split("\n")
    assert lines[-1] == VERIFY and lines[-2] == "" and lines[-4] == "", p.stdout
    return lines[-3]


def quits(calls):
    return [c for c in calls if c.startswith("osascript") and "quit" in c]


def opens(calls):
    return [c for c in calls if c.startswith("open")]


def test_running_and_agreed_restarts(mac):
    p, calls = mac["run"](answer="\n")
    assert QUESTION in p.stderr
    assert quits(calls) == ['osascript -e tell application "Claude" to quit']
    assert opens(calls) == ["open -a Claude"]
    assert calls.index(quits(calls)[0]) < calls.index(opens(calls)[0])
    assert summary(p) == RESTARTED
    assert "roan-agent" in json.loads(mac["desktop"].read_text())["mcpServers"]


def test_answer_n_does_not_restart(mac):
    p, calls = mac["run"](answer="n\n")
    assert QUESTION in p.stderr
    assert not quits(calls) and not opens(calls)
    assert summary(p) == QUIT_YOURSELF


def test_not_running_does_not_quit(mac):
    p, calls = mac["run"](answer="\n", running=False)
    assert QUESTION not in p.stderr
    assert not quits(calls) and not opens(calls)
    assert summary(p) == NOT_RUNNING


def test_unchanged_config_neither_asks_nor_restarts(mac):
    mac["run"](answer="\n")
    p, calls = mac["run"](answer="\n")
    assert QUESTION not in p.stderr
    assert not quits(calls) and not opens(calls)
    assert summary(p).startswith("Claude 桌面：已接好（配置没有变化）")
    # a new key is a change again
    p, calls = mac["run"](answer="\n", key=OTHER_KEY)
    assert QUESTION in p.stderr and quits(calls) and summary(p) == RESTARTED


def test_no_restart_flag(mac):
    p, calls = mac["run"]("--no-restart", answer="\n")
    assert QUESTION not in p.stderr
    assert not quits(calls) and not opens(calls)
    assert summary(p) == QUIT_YOURSELF


def test_no_terminal_does_not_restart(mac):
    p, calls = mac["run"]()
    assert QUESTION not in p.stderr
    assert not quits(calls) and not opens(calls)
    assert summary(p) == QUIT_YOURSELF


def test_quit_failure_falls_back_to_hint(mac):
    (mac["state"] / "quit_fails").touch()
    p, calls = mac["run"](answer="\n")
    assert quits(calls) and not opens(calls)
    assert summary(p) == QUIT_YOURSELF


def test_open_failure_falls_back_to_hint(mac):
    (mac["state"] / "open_fails").touch()
    p, calls = mac["run"](answer="\n")
    assert quits(calls) and opens(calls)
    assert summary(p) == QUIT_YOURSELF


def test_no_restart_is_accepted_by_batch_mode():
    out = subprocess.run(["/bin/bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert re.search(r"--no-restart\)", SCRIPT.read_text().split("batch_config() {", 1)[1])


def test_no_bare_variable_followed_by_non_ascii():
    # bash 3.2 (macOS) reads the bytes of a following multibyte character as part of the variable name
    bad = [f"{n}: {line.decode()}" for n, line in enumerate(SCRIPT.read_bytes().split(b"\n"), 1)
           if re.search(rb"\$[A-Za-z_][A-Za-z0-9_]*[\x80-\xff]", line)]
    assert not bad, "\n".join(bad)


# ---- batch mode (--clients), the command the admin page's 批量接入 gives ----

CODEX_LINE = "Codex：已接好。请重新打开 Codex"


def batch_summary(p):
    """The closing block of batch mode: {label: line} for the summary lines, plus the set-apart last line."""
    lines = p.stdout.rstrip("\n").split("\n")
    assert lines[-1] == VERIFY and lines[-2] == "", p.stdout
    start = max(i for i in range(len(lines) - 2) if lines[i] == "" and i < len(lines) - 2)
    block = lines[start + 1:-2]
    if len(block) == 1 and block[0].startswith("Claude 桌面：配置已写好"):
        # set apart: the regular summary sits before it, after one more blank line
        prev = max(i for i in range(start) if lines[i] == "")
        block = lines[prev + 1:start] + block
    return {line.split("：", 1)[0]: line for line in block}


def batch(mac, *args, **kw):
    p, calls = mac["run"](*args, batch=True, **kw)
    assert "codex" not in " ".join(calls)
    assert json.loads(mac["desktop"].read_text())["mcpServers"]["roan-agent"]["command"].endswith("npx")
    return p, calls, batch_summary(p)


def test_batch_running_and_agreed_restarts(mac):
    p, calls, lines = batch(mac, answer="\n")
    assert p.stderr.count(QUESTION) == 1
    assert quits(calls) == ['osascript -e tell application "Claude" to quit'] and opens(calls) == ["open -a Claude"]
    assert lines == {"Claude 桌面": RESTARTED, "Codex": CODEX_LINE}
    assert "仅完成用户级配置，尚未验证连接。Claude 桌面怎么生效见结尾；" in p.stdout
    assert "请完全退出后重新打开" not in p.stdout
    # asked after everything was configured: the question comes after the per-client result lines
    assert "Codex：已配置" in p.stdout and (mac["home"] / ".codex/config.toml").read_text().count("roan-agent") == 1


def test_batch_answer_n(mac):
    p, calls, lines = batch(mac, answer="n\n")
    assert QUESTION in p.stderr and not quits(calls) and not opens(calls)
    assert lines == {"Claude 桌面": QUIT_YOURSELF, "Codex": CODEX_LINE}
    tail = p.stdout.rstrip("\n").split("\n")
    assert tail[-5:] == [CODEX_LINE, "", QUIT_YOURSELF, "", VERIFY]


def test_batch_not_running(mac):
    p, calls, lines = batch(mac, answer="\n", running=False)
    assert QUESTION not in p.stderr and not quits(calls) and not opens(calls)
    assert lines == {"Claude 桌面": NOT_RUNNING, "Codex": CODEX_LINE}


def test_batch_unchanged_config(mac):
    batch(mac, answer="\n")
    p, calls, lines = batch(mac, answer="\n")
    assert "Claude 桌面：已配置（无需更改）" in p.stdout
    assert QUESTION not in p.stderr and not quits(calls) and not opens(calls)
    assert lines["Claude 桌面"].startswith("Claude 桌面：已接好（配置没有变化）")
    assert lines["Codex"] == CODEX_LINE
    # a new key for the same site is an update: asked again
    p, calls, lines = batch(mac, answer="\n", key=OTHER_KEY)
    assert QUESTION in p.stderr and quits(calls) and opens(calls)
    assert lines["Claude 桌面"] == "Claude 桌面：已更新为新密钥，已帮你重启。新开一个对话即可"


def test_batch_no_restart_flag(mac):
    p, calls, lines = batch(mac, "--no-restart", answer="\n")
    assert QUESTION not in p.stderr and not quits(calls) and not opens(calls)
    assert lines == {"Claude 桌面": QUIT_YOURSELF, "Codex": CODEX_LINE}


def test_batch_no_terminal(mac):
    p, calls, lines = batch(mac)
    assert QUESTION not in p.stderr and not quits(calls) and not opens(calls)
    assert lines == {"Claude 桌面": QUIT_YOURSELF, "Codex": CODEX_LINE}


def test_batch_node_installed_then_asked(mac):
    ver, name = "v26.99.0", "node-v26.99.0-darwin-arm64"
    dist = mac["tmp"] / "dist"
    (dist / ver).mkdir(parents=True)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        node = f'#!/bin/sh\nif [ "$1" = --version ]; then echo {ver}; exit 0; fi\nexit 1\n'
        for member, body in (("bin/node", node), ("bin/npx", "#!/bin/sh\nexit 0\n")):
            info = tarfile.TarInfo(f"{name}/{member}")
            info.size, info.mode = len(body.encode()), 0o755
            tar.addfile(info, io.BytesIO(body.encode()))
    (dist / ver / f"{name}.tar.gz").write_bytes(buf.getvalue())
    (dist / ver / "SHASUMS256.txt").write_text(f"{hashlib.sha256(buf.getvalue()).hexdigest()}  {name}.tar.gz\n")
    (dist / "index.json").write_text(json.dumps([{"version": ver, "files": ["osx-arm64-tar"], "lts": "Fixture"}]))
    for tool in ("node", "npx"):
        (mac["tools"] / tool).unlink()
    p, calls, lines = batch(mac, answer="\n", extra_env={"ROAN_NODE_DIST_URL": dist.as_uri()})
    entry = json.loads(mac["desktop"].read_text())["mcpServers"]["roan-agent"]
    assert entry["command"] == f"{mac['home']}/.roan/node/current/bin/npx"
    assert QUESTION in p.stderr and quits(calls) and opens(calls)
    assert lines == {"Claude 桌面": "Claude 桌面：已接好（已为你装好 Node.js），已帮你重启。新开一个对话即可",
                     "Codex": CODEX_LINE}
