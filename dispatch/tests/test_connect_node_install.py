"""connect.sh: private Node.js install, same-site key update, closing summary.

Offline: the "official" dist (index.json, SHASUMS256.txt, tarball) is a local
fixture served over file:// through ROAN_NODE_DIST_URL. Keys are placeholders.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "server/static/connect.sh"
ORIGIN = "https://synthetic.invalid"
OTHER = "https://elsewhere.invalid"
KEY = "ark_c_" + "placeholder_" * 3
OLD = "ark_c_" + "oldplaceholder_" * 2
VER = "v26.99.0"
STD = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
VERIFY = "接好后新开一个对话，直接说要做的事。还没有项目时，说『用算力池新建一个项目，名称是……』。"
INSTALLING = "正在安装 Node.js（约 30–50 MB，只需一次）…"
OS = {"Linux": "linux", "Darwin": "darwin"}.get(platform.system())
ARCH = {"x86_64": "x64", "amd64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(platform.machine().lower())
pytestmark = pytest.mark.skipif(not (OS and ARCH and shutil.which("curl") and shutil.which("tar")),
                                reason="needs linux/macOS with curl and tar")
FAKE_NODE = '#!/bin/sh\nif [ "$1" = --version ]; then echo %s; exit 0; fi\nexit 1\n'


def make_dist(root: Path, corrupt=False) -> Path:
    dist = root / "dist"
    folder = dist / VER
    folder.mkdir(parents=True)
    name = f"node-{VER}-{OS}-{ARCH}"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for member, body in (("bin/node", FAKE_NODE % VER), ("bin/npx", "#!/bin/sh\nexit 0\n")):
            data = body.encode()
            info = tarfile.TarInfo(f"{name}/{member}")
            info.size, info.mode = len(data), 0o755
            tar.addfile(info, io.BytesIO(data))
    blob = buf.getvalue()
    (folder / f"{name}.tar.gz").write_bytes(blob)
    digest = hashlib.sha256(blob + (b"x" if corrupt else b"")).hexdigest()
    (folder / "SHASUMS256.txt").write_text(f"{'0' * 64}  node-{VER}-other.tar.gz\n{digest}  {name}.tar.gz\n")
    key = f"osx-{ARCH}-tar" if OS == "darwin" else f"{OS}-{ARCH}"
    (dist / "index.json").write_text(
        "[\n"
        + json.dumps({"version": "v99.0.0", "files": [key], "lts": False}, separators=(",", ":")) + ",\n"
        + json.dumps({"version": VER, "files": [key, "src"], "lts": "Fixture"}, separators=(",", ":")) + ",\n"
        + json.dumps({"version": "v24.0.0", "files": [key], "lts": "Older"}, separators=(",", ":")) + "\n]\n")
    return dist


@pytest.fixture
def box(tmp_path):
    tmp_path = tmp_path.resolve()
    home, work, tools = tmp_path / "home", tmp_path / "work", tmp_path / "bin"
    for folder in (home, work, tools):
        folder.mkdir()
    (tools / "python3").symlink_to(sys.executable)
    for name in ("mkdir", "dirname", "chmod", "mv", "grep", "cat", "curl", "tar", "gzip", "mktemp", "rm", "ln",
                 "df", "uname", "sed", "tr", "head", "date", "cp", "sha256sum", "shasum"):
        if shutil.which(name):
            (tools / name).symlink_to(shutil.which(name))
    source = SCRIPT.read_text().replace("__AR_SERVER_URL__", ORIGIN)
    rendered = tmp_path / "connect.sh"
    rendered.write_text(source.replace('Path("/Applications")', 'home.parent / "Applications"')
                        .replace("platform = sys.platform", "platform = 'linux'"))
    dist = make_dist(tmp_path)
    env = dict(HOME=str(home), PATH=str(tools), ROAN_KEY=KEY, TMPDIR=str(tmp_path),
               ROAN_NODE_DIST_URL=dist.as_uri())
    desktop = home / ".config/Claude/claude_desktop_config.json"
    desktop.parent.mkdir(parents=True)
    (home / ".codex").mkdir()

    def run(*args, status=0):
        p = subprocess.run(["/bin/bash", "-s", "--", *args], cwd=work, env=env, input=rendered.read_text(),
                           capture_output=True, text=True, timeout=120)
        # progress goes to stderr before anything on stdout; the summary ends stdout
        out = p.stderr + p.stdout
        assert KEY not in out and OLD not in out, out
        assert p.returncode == status, out
        return out

    return dict(home=home, tools=tools, env=env, run=run, desktop=desktop, dist=dist, tmp=tmp_path,
                codex=home / ".codex/config.toml")


def tail(out):
    """The closing block: [summary lines..., (N line), "", verify]."""
    lines = out.rstrip("\n").split("\n")
    assert lines[-1] == VERIFY and lines[-2] == ""
    start = max(i for i in range(len(lines) - 2) if lines[i] == "")
    return lines[start + 1:-2]


def snapshot(root):
    return {p: (p.lstat().st_ino, p.read_bytes() if p.is_file() and not p.is_symlink() else os.readlink(p)
                if p.is_symlink() else None) for p in root.rglob("*")}


def test_no_node_installs_then_reuses(box):
    home, run = box["home"], box["run"]
    out = run("--clients", "claude_desktop,codex", "--instance", "roan-agent")
    assert INSTALLING in out
    root = home / ".roan/node"
    assert os.readlink(root / "current") == VER
    assert (root / "current/bin/npx").exists() and not list(root.glob(".download-*"))
    for d in (home / ".roan", root, root / VER, root / VER / "bin"):
        assert d.stat().st_mode & 0o022 == 0
    entry = json.loads(box["desktop"].read_text())["mcpServers"]["roan-agent"]
    npx_dir = f"{home}/.roan/node/current/bin"
    assert entry["command"] == npx_dir + "/npx"
    assert entry["env"] == {"AUTH_HEADER": "Bearer " + KEY, "PATH": npx_dir + ":" + STD}
    assert entry["args"][:3] == ["-y", "mcp-remote", ORIGIN + "/mcp"]
    assert tail(out) == ["Claude 桌面：已接好（已为你装好 Node.js）。请完全退出后重新打开，再新开一个对话",
                         "Codex：已接好。请重新打开 Codex"]
    # The second run: the dist is gone, nothing is downloaded and no file changes.
    shutil.rmtree(box["dist"])
    before = snapshot(home)
    out = run("--clients", "claude_desktop,codex", "--instance", "roan-agent")
    assert INSTALLING not in out and "无需更改" in out
    assert snapshot(home) == before
    assert tail(out) == ["Claude 桌面：已接好。请完全退出后重新打开，再新开一个对话", "Codex：已接好。请重新打开 Codex"]


def test_old_node_on_path_triggers_install(box):
    for name, body in (("node", FAKE_NODE % "v16.20.0"), ("npx", "#!/bin/sh\nexit 0\n")):
        (box["tools"] / name).write_text(body)
        (box["tools"] / name).chmod(0o755)
    out = box["run"]("--clients=claude_desktop")
    assert INSTALLING in out
    entry = json.loads(box["desktop"].read_text())["mcpServers"]["roan"]
    assert entry["command"] == f"{box['home']}/.roan/node/current/bin/npx"


def test_checksum_mismatch_installs_nothing(box):
    shutil.rmtree(box["dist"])
    make_dist(box["tmp"], corrupt=True)
    out = box["run"]("--clients", "claude_desktop,codex", "--instance", "roan-agent", status=2)
    assert "校验不符" in out
    root = box["home"] / ".roan/node"
    assert not list(root.iterdir())
    assert not box["desktop"].exists() and box["codex"].exists()
    summary = tail(out)
    assert summary[0].startswith("Claude 桌面：没有接上——Node.js 没装上：下载的 Node.js 校验不符")
    assert summary[1:] == ["Codex：已接好。请重新打开 Codex", "有 1 项没有接上，见上"]


def test_unreachable_dist_reports_network(box):
    box["env"]["ROAN_NODE_DIST_URL"] = (box["tmp"] / "missing").as_uri()
    out = box["run"]("--clients=claude_desktop", status=1)
    assert "网络不通" in out and not (box["home"] / ".roan/node/current").exists()
    assert tail(out)[-1] == "有 1 项没有接上，见上"


def test_usable_node_is_used_not_installed(box):
    for name, body in (("node", FAKE_NODE % "v20.11.1"), ("npx", "#!/bin/sh\nexit 0\n")):
        (box["tools"] / name).write_text(body)
        (box["tools"] / name).chmod(0o755)
    box["env"]["ROAN_NODE_DIST_URL"] = (box["tmp"] / "missing").as_uri()
    out = box["run"]("--clients=claude_desktop")
    assert INSTALLING not in out and not (box["home"] / ".roan").exists()
    entry = json.loads(box["desktop"].read_text())["mcpServers"]["roan"]
    assert entry["command"] == f"{box['tools']}/npx"
    assert entry["env"]["PATH"] == f"{box['tools']}:{STD}"
    assert tail(out) == ["Claude 桌面：已接好。请完全退出后重新打开，再新开一个对话"]


def old_desktop_entry(url, key):
    return {"command": "npx", "args": ["-y", "mcp-remote", url + "/mcp", "--header", "Authorization:${AUTH_HEADER}"],
            "env": {"AUTH_HEADER": "Bearer " + key}}


def write_fixtures(box, url):
    entry = json.dumps(old_desktop_entry(url, OLD), indent=2).replace("\n", "\n    ")
    head = '{\n  "globalShortcut": "Ctrl+Space",\n  "mcpServers": {\n    "other": {"command": "keep", "n": 1.50},\n    "roan-agent": '
    foot = '\n  },\n  "trailing": [1, 2,   3]\n}\n'
    box["desktop"].write_text(head + entry + foot)
    t_head = '# mine\n[mcp_servers.other]\ncommand = "mine"  # inline\n\n'
    t_block = f'[mcp_servers.roan-agent]\nurl = "{url}/mcp"\nhttp_headers = {{ "Authorization" = "Bearer {OLD}" }}\n'
    t_foot = '\n[profiles.x]\nmodel = "m"\n'
    box["codex"].write_text(t_head + t_block + t_foot)
    return head, foot, t_head, t_foot


def test_same_site_new_key_updates_in_place(box):
    head, foot, t_head, t_foot = write_fixtures(box, ORIGIN)
    out = box["run"]("--clients", "claude_desktop,codex", "--instance", "roan-agent")
    text = box["desktop"].read_text()
    assert text.startswith(head) and text.endswith(foot)
    entry = json.loads(text)["mcpServers"]["roan-agent"]
    assert entry["env"]["AUTH_HEADER"] == "Bearer " + KEY and entry["command"].endswith("/.roan/node/current/bin/npx")
    toml = box["codex"].read_text()
    assert toml.startswith(t_head) and toml.endswith(t_foot) and OLD not in toml and KEY in toml
    assert "失败" not in out and "同名配置不同" not in out
    assert tail(out) == ["Claude 桌面：已更新为新密钥（已为你装好 Node.js）。请完全退出后重新打开，再新开一个对话",
                         "Codex：已更新为新密钥。请重新打开 Codex"]
    before = snapshot(box["home"])
    assert "无需更改" in box["run"]("--clients", "claude_desktop,codex", "--instance", "roan-agent")
    assert snapshot(box["home"]) == before


def test_other_site_is_a_conflict_and_untouched(box):
    write_fixtures(box, OTHER)
    desktop, codex = box["desktop"].read_bytes(), box["codex"].read_bytes()
    out = box["run"]("--clients", "claude_desktop,codex", "--instance", "roan-agent", status=1)
    assert box["desktop"].read_bytes() == desktop and box["codex"].read_bytes() == codex
    assert not list(box["desktop"].parent.glob("*.bak-*"))
    summary = tail(out)
    assert summary == [
        f"Claude 桌面：没有接上——Claude 桌面 里已有一个同名但指向别处的配置（roan-agent），没有改动它。"
        f"要用新的，先在 {box['desktop']} 里删掉这一段再跑一遍。",
        f"Codex：没有接上——Codex 里已有一个同名但指向别处的配置（roan-agent），没有改动它。"
        f"要用新的，先在 {box['codex']} 里删掉这一段再跑一遍。",
        "有 2 项没有接上，见上"]


def test_handwritten_same_name_is_a_conflict(box):
    box["desktop"].write_text(json.dumps({"mcpServers": {"roan": {"command": "my-own", "args": []}}}))
    original = box["desktop"].read_bytes()
    out = box["run"]("--clients=claude_desktop", status=1)
    assert box["desktop"].read_bytes() == original and "指向别处" in out


@pytest.mark.skipif(not os.access("/usr/lib/chatgpt/resources/node", os.X_OK) and not shutil.which("node"),
                    reason="needs a real node to run the single-client JSON writer")
def test_single_client_installs_and_writes_absolute_npx(box):
    # The fixture "node" only answers --version; let it run real JavaScript for the writer.
    real = next(p for p in ("/usr/lib/chatgpt/resources/node", shutil.which("node")) if p and os.access(p, os.X_OK))
    shutil.rmtree(box["dist"])
    dist = make_dist(box["tmp"])
    name = f"node-{VER}-{OS}-{ARCH}"
    folder = dist / VER
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        body = (FAKE_NODE % VER).replace("exit 1\n", f'exec "{real}" "$@"\n').encode()
        for member, data in (("bin/node", body), ("bin/npx", b"#!/bin/sh\nexit 0\n")):
            info = tarfile.TarInfo(f"{name}/{member}")
            info.size, info.mode = len(data), 0o755
            tar.addfile(info, io.BytesIO(data))
    (folder / f"{name}.tar.gz").write_bytes(buf.getvalue())
    (folder / "SHASUMS256.txt").write_text(f"{hashlib.sha256(buf.getvalue()).hexdigest()}  {name}.tar.gz\n")
    out = box["run"]("--client", "claude_desktop", "--instance", "roan-agent")
    assert INSTALLING in out
    entry = json.loads(box["desktop"].read_text())["mcpServers"]["roan-agent"]
    bindir = f"{box['home']}/.roan/node/current/bin"
    assert entry["command"] == bindir + "/npx" and entry["env"]["PATH"] == bindir + ":" + STD
    assert tail(out) == ["Claude 桌面：已接好（已为你装好 Node.js）。请完全退出后重新打开，再新开一个对话"]
