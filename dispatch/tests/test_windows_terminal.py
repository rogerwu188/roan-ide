"""Add terminal on Windows: /install/worker.ps1 (rendered, parsed and run in pwsh with a fake wsl), its Linux side,
the ROAN_WINDOWS_TERMINAL switch, and how a WSL machine is named and measured. No Windows is involved."""
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import threading
import zlib
from collections import namedtuple
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from common import autofix, machine
from server import install_pkg
from test_case_48_project_display_name import runtime  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "server/static"
WINDOWS = ROOT / "server/windows"
SITE = "https://terminal.example.test"
PKG = {"sha256": "a" * 64, "build": "b1"}
LOCAL = {"host": "127.0.0.1:8799"}
CODE = "enr_" + "x" * 8
PWSH = os.environ.get("PWSH") or shutil.which("pwsh")
Usage = namedtuple("Usage", "total used free")
needs_pwsh = pytest.mark.skipif(not PWSH, reason="no pwsh here")


def script():
    return install_pkg.windows_script(SITE, PKG, "1.2.3")


# ---- rendering

def test_rendered_script():
    text = script()
    assert text.isascii() and not re.search(r"@[A-Z_]{4,}@", text)
    worker = install_pkg.bootstrap_script(SITE, PKG, "1.2.3")
    assert hashlib.sha256(worker.encode()).hexdigest() in text and SITE in text
    assert "enr_" not in text and "TOKEN" not in text
    for bad in ("https://a.test'; calc", "https://a.test/x", "file:///x"):
        with pytest.raises(ValueError):
            install_pkg.windows_script(bad, PKG)
    # nothing closes a here-string early
    assert not [n for n in ("worker-wsl.sh", "worker-ps1.json") if re.search(r"^'@", (STATIC / n).read_text("utf-8"), re.M)]


def words_of(lang):
    return json.loads((STATIC / "worker-ps1.json").read_text("utf-8"))[lang]


def test_texts():
    words = json.loads((STATIC / "worker-ps1.json").read_text("utf-8"))
    used = set(re.findall(r"\(?T '(\w+)'", (STATIC / "worker.ps1").read_text())) | {f"linux_{n}" for n in range(10, 15)}
    used |= {"login_codex", "login_claude"}
    used |= {k for k in words_of("zh") if k.endswith("_app") and k[:-4] in used}   # said by the Windows program instead
    assert set(words) == {"zh", "en", "ja", "es", "ko"}
    for lang, texts in words.items():
        assert set(texts) == used, lang
        for key, value in texts.items():
            assert not re.search("[\u2013\u2014]", value), (lang, key)
            assert value.count("{0}") == words["zh"][key].count("{0}"), (lang, key)
            assert lang in ("zh", "ja") or not re.search("[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]", value), (lang, key)
    assert "请重启电脑，再到页面重新生成命令运行一次" in words["zh"]["restart"]


def test_route_ignores_the_switch(runtime, monkeypatch):
    _, c = runtime
    for value in ("", "1"):
        monkeypatch.setenv("ROAN_WINDOWS_TERMINAL", value)
        r = c.get("/install/worker.ps1", headers=LOCAL)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert r.headers["content-type"].startswith("text/plain")
        sh = c.get("/install/worker.sh", headers=LOCAL)
        assert hashlib.sha256(sh.content).hexdigest() in r.text
        assert r.headers["x-package-sha256"] == sh.headers["x-package-sha256"]
    assert c.get("/install/worker.ps1", headers={"host": "a'b"}).status_code == 400


# ---- the Windows program

def tail_of(data):
    assert len(data) % 8 == 0
    return data[-install_pkg.SETUP_TAIL:].decode("utf-16-le").rstrip("\0").split("\n")[:-1]


def test_program_carries_the_site_and_nothing_secret():
    base = (WINDOWS / "setup-base.exe").read_bytes()
    data = install_pkg.windows_setup(SITE)
    assert data.startswith(base) and tail_of(data) == ["ROANSETUP1", SITE, "ROAN OS", "ROAN OS"]
    assert data == install_pkg.windows_setup(SITE)       # one site, one checksum
    assert tail_of(install_pkg.windows_setup(SITE, " 甲/乙:\n终端. "))[2:] == ["甲/乙: 终端.", "甲 乙 终端"]
    with pytest.raises(ValueError):
        install_pkg.windows_setup("https://a.test'; calc")
    with pytest.raises(ValueError):
        install_pkg.windows_setup(SITE, "x" * 600)
    sources = b"".join((WINDOWS / n).read_bytes() for n in ("setup.nsi", "run.ps1", "setup.ico"))
    assert b"enr_" not in sources and b"http" not in sources
    # committed without a new build? run server/windows/build.sh
    assert hashlib.sha256(sources).hexdigest().encode("utf-16-le") in base


def test_program_can_be_loaded_at_any_address():
    data = (WINDOWS / "setup-base.exe").read_bytes()
    assert data[-4:] == struct.pack("<I", zlib.crc32(data[512:-4]))
    pe, = struct.unpack_from("<I", data, 60)
    count, = struct.unpack_from("<H", data, pe + 6)
    last = pe + 24 + struct.unpack_from("<H", data, pe + 20)[0] + 40 * (count - 1)
    name, _, at, _, raw = struct.unpack_from("<8sIIII", data, last)
    assert name.rstrip(b"\0") == b".reloc" and struct.unpack_from("<I", data, pe + 24 + 96 + 40)[0] == at
    page, size = struct.unpack_from("<II", data, raw)
    assert page == 0x1000 and 8 < size < 0x1000


def test_program_texts():
    text = (WINDOWS / "setup.nsi").read_text("utf-8")
    lines = re.findall(r'^!insertmacro T (\w+) (.*)$', text, re.M)
    assert len(lines) > 35
    for key, rest in lines:
        said = re.findall(r'"([^"]*)"', rest)
        assert len(said) == 4, key
        assert not re.search("[\u2013\u2014]", rest), key
        assert not re.search("[\u4e00-\u9fff]", said[0] + said[2] + said[3]), key
        assert len({t.count("$") for t in said}) == 1, key
    assert set(re.findall(r"\$\((\w+)\)", text)) == {k for k, _ in lines}


def test_program_build_is_reproducible(tmp_path):
    if not (os.environ.get("MAKENSIS") or shutil.which("makensis")):
        pytest.skip("no makensis here")
    out = tmp_path / "x.exe"
    subprocess.run(["bash", str(WINDOWS / "build.sh"), str(out)], check=True, capture_output=True, timeout=120)
    assert out.read_bytes() == (WINDOWS / "setup-base.exe").read_bytes()


def test_program_routes(runtime, monkeypatch):
    _, c = runtime
    from server import site_brand
    for value in ("", "1"):
        monkeypatch.setenv("ROAN_WINDOWS_TERMINAL", value)
        r = c.get("/install/terminal-setup.exe", headers=LOCAL)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert r.headers["content-disposition"] == 'attachment; filename="terminal-setup.exe"'
        assert tail_of(r.content)[1:3] == ["http://" + LOCAL["host"], site_brand.current().name or "ROAN OS"]
        sha = hashlib.sha256(r.content).hexdigest()
        assert r.headers["x-content-sha256"] == sha
        assert c.get("/install/terminal-setup.exe.sha256", headers=LOCAL).text == f"{sha}  terminal-setup.exe\n"
    assert c.get("/install/terminal-setup.exe", headers={"host": "a'b"}).status_code == 400


# ---- the page

def test_switch(runtime, monkeypatch):
    _, c = runtime
    meta = '<meta name="ar-windows-terminal" content="%s">'
    tip = "在 Mac 或 Linux 终端运行安装命令。Windows 请按下面的「Windows 接入步骤」操作。"
    monkeypatch.delenv("ROAN_WINDOWS_TERMINAL", raising=False)
    off = c.get("/admin").text
    assert meta % "0" in off and tip in off and "__WINDOWS_TERMINAL__" not in off
    monkeypatch.setenv("ROAN_WINDOWS_TERMINAL", "1")   # the cached page must notice
    assert meta % "1" in c.get("/admin").text
    monkeypatch.setenv("ROAN_WINDOWS_TERMINAL", "0")
    assert c.get("/admin").text == off


def page_command(lang="zh", call=f"windowsInstall({json.dumps(CODE)})"):
    node = shutil.which("node")
    if not node:
        pytest.skip("no node here")
    source = re.search(r"const windowsRun = .*?const windowsInstall = .*?;\n", (STATIC / "admin.html").read_text("utf-8"), re.S)[0]
    out = subprocess.run([node, "-e", f"const location={{origin:{json.dumps(SITE)}}}, $t={{lang:{json.dumps(lang)}}};{source}"
                          f"process.stdout.write({call})"],
                         capture_output=True, text=True, timeout=30, check=True)
    return out.stdout


def test_command_quoting():
    line = page_command()
    head = 'powershell -NoProfile -ExecutionPolicy Bypass -Command "'
    assert line.startswith(head) and line.endswith('"')
    inner = line[len(head):-1]
    # one double-quoted argument that Command Prompt and PowerShell both leave as it is
    assert not set(inner) & set('"$%`^!\n')
    assert inner == f"& ([scriptblock]::Create((irm '{SITE}/install/worker.ps1'))) -Enroll '{CODE}' -Lang zh"


@pytest.mark.parametrize("what", ["-Prepare", "-Browser", "-KeepOnline"])
def test_commands_of_the_steps(what):
    line = page_command("es", f"windowsRun({json.dumps(what)})")
    assert line == ('powershell -NoProfile -ExecutionPolicy Bypass -Command "& ([scriptblock]::Create((irm '
                    f"'{SITE}/install/worker.ps1'))) {what} -Lang es\"")
    page = (STATIC / "admin.html").read_text("utf-8")
    assert f'windowsRun("{what}")' in page and "wsl --install -d Ubuntu --no-launch" in page
    assert f"[switch]${what[1:]}" in (STATIC / "worker.ps1").read_text()


def test_own_terminal_offers_it_only_when_on():
    js = (STATIC / "own-terminal.js").read_text("utf-8")
    assert "windowsTerminal && installPick(code, code.textContent, command.code," in js


# ---- the Linux side

def linux(action, tmp_path, **env):
    text = (STATIC / "worker-wsl.sh").read_text() + "\n" + action + "\n"
    return subprocess.run(["bash", "-s"], input=text, capture_output=True, text=True, timeout=30, cwd=tmp_path,
                          env=dict(os.environ, **env))


@pytest.mark.parametrize("before, after", [
    ("", "[boot]\nsystemd=true\n"),
    ("[network]\nhostname=pc\n", "[network]\nhostname=pc\n\n[boot]\nsystemd=true\n"),
    ("# mine\n[boot]\ncommand=service docker start\n\n[user]\ndefault=me\n",
     "# mine\n[boot]\nsystemd=true\ncommand=service docker start\n\n[user]\ndefault=me\n"),
    ("[boot]\nsystemd = false\n#systemd=false\n[user]\ndefault=me", "[boot]\nsystemd=true\n#systemd=false\n[user]\ndefault=me\n"),
    ("[ Boot ]\r\nSystemd=true\r\n", "[ Boot ]\r\nsystemd=true\n"),
    ("[other]\nsystemd=false\n", "[other]\nsystemd=false\n\n[boot]\nsystemd=true\n"),
])
def test_wsl_conf_merge(tmp_path, before, after):
    conf = tmp_path / "wsl.conf"
    conf.write_bytes(before.encode())
    r = linux("systemd_on() { false; }; do_systemd; do_systemd", tmp_path, WSL_CONF=str(conf))
    assert r.returncode == 0 and r.stdout == "restart\nrestart\n", r.stderr
    assert conf.read_bytes().decode() == after   # and a second run changes nothing
    assert os.listdir(tmp_path) == ["wsl.conf"]


def test_wsl_conf_left_alone_when_systemd_runs(tmp_path):
    r = linux("systemd_on() { true; }; do_systemd", tmp_path, WSL_CONF=str(tmp_path / "none"))
    assert r.stdout == "ready\n" and not os.listdir(tmp_path)


@pytest.mark.parametrize("before, after", [
    ("[boot]\nsystemd=true\n", "[boot]\nsystemd=true\n\n[user]\ndefault=roan\n"),    # what Ubuntu 26.04 comes with
    ("[user]\ndefault = me\n[boot]\nsystemd=true\n", "[user]\ndefault = me\n[boot]\nsystemd=true\n"),
    ("[user]\n#default=x\n", "[user]\ndefault=roan\n#default=x\n")])
def test_default_account(tmp_path, before, after):
    conf = tmp_path / "wsl.conf"
    conf.write_text(before)
    r = linux("set_wsl_conf user default roan keep && set_wsl_conf user default roan keep", tmp_path, WSL_CONF=str(conf))
    assert r.returncode == 0 and conf.read_text() == after, r.stderr


def test_progress_of_a_download(tmp_path):
    slow = "H=$PWD; get() { mkdir -p .npm; sleep 1.2; head -c 5000000 /dev/urandom > .npm/x; sleep 2; return $1; }; "
    r = linux(slow + "with_progress get 0; echo $?; with_progress get 7; echo $?", tmp_path, PROGRESS_EVERY="1")
    lines = r.stdout.splitlines()
    assert [x for x in lines if re.fullmatch(r"\d", x)] == ["0", "7"], r.stderr
    assert re.search(r"^    [45] MB  0:0\d$", r.stdout, re.M) and re.fullmatch(r"    [01] MB  0:01", lines[0])


def test_claude_falls_back_to_npm(tmp_path):
    (tmp_path / "bin").mkdir()
    curl = tmp_path / "bin/curl"
    curl.write_text('#!/bin/bash\nwhile [ "$1" != -o ]; do shift; done; printf "$PAGE" > "$2"\n')
    curl.chmod(0o755)
    run = "H=$PWD; as_user() { \"$@\"; }; npm() { echo \"npm $*\"; }; install_claude"
    path = f"{tmp_path / 'bin'}:/usr/bin:/bin"
    assert "npm install -g" in linux(run, tmp_path, PATH=path, PAGE="<html>not here</html>").stdout
    official = linux(run, tmp_path, PATH=path, PAGE="#!/bin/bash\necho official; printf '#!/bin/sh' > %s; chmod +x %s\n" % ((tmp_path / "bin/claude",) * 2))
    assert official.stdout == "official\n", official.stderr


def test_browser_opener(tmp_path):
    r = linux("wslpath() { echo /mnt/c/Windows; }; write_opener", tmp_path, OPENER=str(tmp_path / "open"))
    said = (tmp_path / "open").read_text()
    assert r.returncode == 0 and '"/mnt/c/Windows/System32/rundll32.exe" url.dll,FileProtocolHandler "$1"' in said
    assert "edge" not in said.lower() and os.access(tmp_path / "open", os.X_OK)


def test_worker_prepares_browser_only_for_wsl(tmp_path, monkeypatch):
    from worker import wsl
    monkeypatch.setenv("HOME", str(tmp_path))
    system = tmp_path / "system" / "winopen"
    monkeypatch.setattr(wsl, "SYSTEM_OPENER", str(system))
    local = tmp_path / ".local/bin/winopen"
    monkeypatch.setattr(machine, "read_identity", lambda: {"os": "linux"})
    assert wsl.startup_identity() == {"os": "linux"} and not local.exists()
    monkeypatch.setattr(machine, "read_identity", lambda: {"os": "wsl"})
    assert wsl.startup_identity()["wsl_opener"] == "~/.local/bin/winopen"
    assert os.access(local, os.X_OK) and "FileProtocolHandler" in local.read_text() and "edge" not in local.read_text().lower()
    local.write_text("# existing")
    assert wsl.ensure_opener() == "~/.local/bin/winopen" and local.read_text() == "# existing"
    system.parent.mkdir()
    system.touch(mode=0o755)
    assert wsl.ensure_opener() == str(system)


def test_worker_account(tmp_path):
    base = ("getent() { if [ $# = 2 ]; then getent passwd | grep \"^$2:\"; else printf '%s\\n' root:x:0:0::/root:/bin/bash "
            "off:x:1000:1000::/h/off:/usr/sbin/nologin a:x:1001:1001::T/a:/bin/bash b:x:1002:1002::T/b:/bin/bash "
            "nobody:x:65534:65534::/:/bin/sh; fi | sed \"s#T/#$PWD/#\"; }; pick_user; echo \"$U|$H\"; clean_path")
    assert linux(base, tmp_path, DEFAULT_UID="0").stdout.startswith(f"a|{tmp_path}/a\n")     # never root
    assert linux(base, tmp_path, DEFAULT_UID="1002").stdout.startswith("b|")
    (tmp_path / "a/.config/agent-runtime").mkdir(parents=True)
    (tmp_path / "a/.config/agent-runtime/env").touch()
    r = linux(base, tmp_path, DEFAULT_UID="1002", PATH=os.environ["PATH"] + ":/mnt/c/Windows")
    assert r.stdout.startswith("a|") and "/mnt/" not in r.stdout.splitlines()[1]    # where it already is


@pytest.mark.parametrize("kernel, dropped", [("6.6.87.2-microsoft-standard-WSL2", True), ("6.8.0-40-generic", False)])
def test_installer_path(tmp_path, kernel, dropped):
    text = (ROOT / "deploy/install-worker.sh").read_text()
    block = re.search(r"^IS_WSL=0\nif grep -qi microsoft .*?^fi\n", text, re.S | re.M)[0]
    assert text.index(block) < text.index('command -v "$cli"') and text.index(block) < text.index("ARI_PATH=")
    (tmp_path / "osrelease").write_text(kernel)
    hint = text[text.index('if [ "$IS_WSL"'):]
    result = subprocess.run(["bash", "-eu"], input=block + "rustdesk_present() { return 1; }\nsay() { echo \"$*\"; }\n" + hint,
                            capture_output=True, text=True, check=True,
                            env=dict(os.environ, AGENT_RUNTIME_OSRELEASE=str(tmp_path / "osrelease"), RUSTDESK_DOWNLOAD="example"))
    assert ("RustDesk" in result.stdout) == (not dropped)
    path = "/home/a b/bin:/usr/bin:/mnt/c/Program Files/nodejs:/bin:/mnt/d/Git/cmd"
    r = subprocess.run(["bash", "-euo", "pipefail", "-c", 'PATH="$1:$PATH"\n' + block + 'printf %s "$PATH"', "_", path],
                       capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", "AGENT_RUNTIME_OSRELEASE": str(tmp_path / "osrelease")})
    assert r.stdout == ("/home/a b/bin:/usr/bin:/bin" if dropped else path) + ":/usr/bin:/bin", r.stderr


FAKE_CURL = """#!/usr/bin/env bash
echo "$*" >> args
for a in "$@"; do case "$a" in @*) cat "${a#@}" > header ;; esac; done
printf %s "$HTTP"
"""


@pytest.mark.parametrize("http, refused", [("401", 0), ("200", 1), ("000", 1)])
def test_code_is_checked_before_it_is_used(tmp_path, http, refused):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/curl").write_text(FAKE_CURL)
    (tmp_path / "bin/curl").chmod(0o755)
    r = linux("code_refused; echo $?", tmp_path, HTTP=http, CODE=CODE, SERVER=SITE, PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    assert r.stdout == f"{refused}\n", r.stderr
    assert (tmp_path / "header").read_text() == f"Authorization: Bearer {CODE}\n"
    assert CODE not in (tmp_path / "args").read_text()


def test_restart_needs_a_terminal(tmp_path):
    have = "pick_user() { U=me; H=$PWD; }; as_user() { echo \"$*\"; }; do_restart; echo $?"
    assert linux(have, tmp_path).stdout == "14\n"
    (tmp_path / ".config/agent-runtime").mkdir(parents=True)
    (tmp_path / ".config/agent-runtime/env").write_text("AGENT_RUNTIME_WORKER_NAME=pc\n")
    assert linux(have, tmp_path).stdout == "systemctl --user restart agent-runtime-worker-pc.service\n0\n"


# ---- the machine

def wsl_read(path):
    return {"/proc/sys/kernel/osrelease": "5.15.1-microsoft-standard-WSL2"}.get(path, "/mnt/d" if path.endswith("windows-disk") else "")


def test_wsl_login_report(runtime, monkeypatch):
    server, _ = runtime
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    def run(command):
        return {("wslpath", "-w", "/"): r"\\wsl.localhost\Ubuntu-24.04", ("id", "-un"): "team_1"}[tuple(command)]

    report = machine.read_identity("Linux", run=run, read=wsl_read, hostname=lambda: "pc")
    server.note_machine("pc", dict(report, wsl_opener="~/.local/bin/winopen"))
    info = server.machine_view("pc")
    assert (info["wsl_distro"], info["wsl_user"], info["wsl_opener"]) == ("Ubuntu-24.04", "team_1", "~/.local/bin/winopen")
    assert "wsl_user" not in server.owner_machine(info)
    monkeypatch.setenv("WSL_DISTRO_NAME", "My Ubuntu")
    assert machine.wsl_distro(run) == "My Ubuntu"
    server.note_machine("pc", dict(report, wsl_user="a;echo", wsl_distro="Ubuntu$test", wsl_opener="/other"))
    assert not any(key.startswith("wsl_") for key in server.machine_view("pc"))
    server.note_machine("pc", dict(report, os="linux"))
    assert not any(key.startswith("wsl_") for key in server.machine_view("pc"))


def test_machine_label():
    from server.app import os_family
    said = machine.read_identity("Linux", read=wsl_read, hostname=lambda: "pc")
    assert said["os"] == "wsl" and machine.clean_report(said)["os"] == "wsl"
    shown = machine.describe(said, "pc", 1)
    assert shown["os_label"] == "Windows（WSL）" and shown["kind_label"] == "主机" and "Windows（WSL）" in shown["sub"]
    assert machine.read_identity("Linux", read=lambda p: "", hostname=lambda: "pc")["os"] == "linux"
    assert os_family("wsl") == "linux"
    assert "Ubuntu" in str(autofix.manual_steps("x", "pc", "wsl"))


@pytest.mark.parametrize("linux_free, windows_free, want", [(900, 40, 40), (30, 40, 30), (900, None, 900)])
def test_disk_is_the_smaller(monkeypatch, linux_free, windows_free, want):
    mb = 1 << 20

    def usage(path):
        if str(path) == "/mnt/d":
            if windows_free is None:
                raise OSError("not mounted")
            return Usage(500 * mb, 0, windows_free * mb)
        return Usage(1000 * mb, 0, linux_free * mb)
    monkeypatch.setattr(shutil, "disk_usage", usage)
    out = machine.read_resources("/", system="Linux", read=wsl_read)
    assert out["disk_free_mb"] == want and out["disk_total_mb"] == (500 if want == 40 else 1000)
    assert machine.disk_usage("/", read=lambda p: "").free == linux_free * mb   # not WSL: the plain reading


# ---- worker.ps1 in pwsh, with Windows and wsl replaced

FAKES = r"""
$F = $env:FAKE | ConvertFrom-Json
function Note([string]$Line) { Add-Content -Path $env:FAKE_LOG -Value $Line }
function Get-MySid { 'S-1-5-21-1-2-3-1001' }
function Test-Admin { [bool]$F.admin }
function Get-DesktopSid { [string]$F.desktop }
function Get-Machine { @{ Build = $F.build; Virtual = $F.virtual } }
function Start-Elevated([string]$Line) { Note "elevate $Line"; if ($F.refuse) { throw 'cancelled' } }
function Get-Distros { Get-Content (Join-Path $env:FAKE_DIR 'distros') -ErrorAction SilentlyContinue | ForEach-Object {
  $n, $v = $_ -split ' '; [pscustomobject]@{ Name = $n; Version = [int]$v; Path = '\\?\D:\wsl\x'; Uid = 1000 } } }
function Get-Saved { Get-Content (Join-Path $env:FAKE_DIR 'saved') -ErrorAction SilentlyContinue }
function Set-Saved([string]$Name) { Set-Content (Join-Path $env:FAKE_DIR 'saved') $Name }
function Remove-Saved { Note 'forget'; Remove-Item (Join-Path $env:FAKE_DIR 'saved') -ErrorAction SilentlyContinue }
function Get-WindowsOptionalFeature([switch]$Online, $FeatureName) { @{ State = [string]$F.features } }
function Enable-WindowsOptionalFeature([switch]$Online, $FeatureName, [switch]$All, [switch]$NoRestart) { Note "feature $FeatureName"; @{ RestartNeeded = $true } }
function Register-ScheduledTask($TaskName, $Xml, [switch]$Force) { if ($F.taken) { throw 'Access is denied.' }; Note "task $TaskName"; Set-Content (Join-Path $env:FAKE_DIR 'task.xml') $Xml }
function Start-ScheduledTask($TaskName) { Note 'task start' }
function Get-ScheduledTask($TaskName) { @{ Name = $TaskName } }
function Stop-ScheduledTask($TaskName) { Note 'task stop' }
function Unregister-ScheduledTask($TaskName, $Confirm) { Note "task delete $TaskName" }
function Read-Host { }
function Invoke-WebRequest($Uri, $Headers, [switch]$UseBasicParsing, $TimeoutSec) {
  Note "check $Uri"
  if ($F.http) { throw [Microsoft.PowerShell.Commands.HttpResponseException]::new('no', [Net.Http.HttpResponseMessage]::new([int]$F.http)) }
}
function Start-Process($FilePath, $ArgumentList, [switch]$NoNewWindow, [switch]$Wait, [switch]$PassThru) {
  $code = [int]$F.login
  if ($FilePath -eq 'wsl.exe' -and -not $Wait) { $words = $ArgumentList -split ' '; $null | & wsl.exe @words | Out-Host; $code = $LASTEXITCODE } else { Note "start $FilePath $ArgumentList" }
  $p = [pscustomobject]@{ ExitCode = $code; Handle = 1; Polls = [int]$F.polls }
  $p | Add-Member ScriptMethod WaitForExit { param($Ms) $this.Polls--; $this.Polls -lt 0 }
  if ($PassThru) { $p }
}
function Get-Received { $S.Got += 40; $S.Got }
$Real = ${function:Report}
function Report([hashtable]$More) { & $Real $More; if ($F.polls -and $More.Text) { Note "Text=$($More.Text)" } }
"""

FAKE_WSL = r"""#!/usr/bin/env bash
D="$FAKE_DIR"
echo "wsl $*" >> "$FAKE_LOG"
case "$*" in
  --version) [ -f "$D/ready" ] && echo "WSL version: 2.4.13.0" || { echo "not installed"; exit 1; } ;;
  "--install --no-distribution") [ -f "$D/broken" ] || touch "$D/ready" ;;
  --update*) [ -f "$D/broken" ] && exit 1 || touch "$D/ready" ;;
  "--install -d "*) [ -f "$D/nodistro" ] || echo "$3 2" >> "$D/distros" ;;
  *"cat /etc/os-release") printf 'ID=ubuntu\nVERSION_ID="%s"\n' "$(cat "$D/release" 2>/dev/null || echo 24.04)" ;;
  *"-e bash -s")
    cat > "$D/stdin"
    act="$(sed -n 's/^main \([a-z]*\) .*/\1/p' "$D/stdin")"
    echo "linux $act" >> "$FAKE_LOG"
    cp "$D/stdin" "$D/stdin.$act"
    [ "$act" = systemd ] && cat "$D/systemd" 2>/dev/null
    [ "$act" = status ] && cat "$D/status"
    if [ -f "$D/say.$act" ]; then cat "$D/say.$act"; sleep 1; fi
    [ "$act" = login ] && echo user=roan
    exit "$(cat "$D/exit.$act" 2>/dev/null || echo 0)" ;;
esac
exit 0
"""


@pytest.fixture
def windows(tmp_path):
    if not PWSH:
        pytest.skip("no pwsh here")
    (tmp_path / "bin").mkdir()
    fake = tmp_path / "bin/wsl.exe"
    fake.write_text(FAKE_WSL)
    fake.chmod(0o755)
    (tmp_path / "status").write_text("user=roan\nworker=online\ncodex=yes\nclaude=no\n")
    body, end = script().rsplit("\nMain | Out-Null\n", 1)
    (tmp_path / "worker.ps1").write_text(body + FAKES + "\nMain | Out-Null\n" + end)

    def run(*args, app=None, **facts):   # app: as the Windows program runs it, with these settings
        log = tmp_path / "log"
        log.write_text("")
        facts = dict(dict(admin=True, desktop="", build=22631, virtual=True, features="Enabled", refuse=False), **facts)
        r = subprocess.run([PWSH, "-NoProfile", "-File", str(tmp_path / "worker.ps1"), "-Lang", "en", *args],
                           capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
                           env=dict(os.environ, PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}", FAKE=json.dumps(facts),
                                    FAKE_DIR=str(tmp_path), FAKE_LOG=str(log), HOME=str(tmp_path), NO_COLOR="1",
                                    LOCALAPPDATA=str(tmp_path), SystemRoot="C:\\Windows", DOTNET_GCHeapHardLimit="0x18000000",
                                    POWERSHELL_TELEMETRY_OPTOUT="1", POWERSHELL_UPDATECHECK="Off", **(app or {})))
        return r.returncode, r.stdout + r.stderr, log.read_text()
    run.dir = tmp_path
    return run


@needs_pwsh
def test_syntax(tmp_path):
    (tmp_path / "w.ps1").write_text(script())
    r = subprocess.run([PWSH, "-NoProfile", "-Command",
                        "$e=$null; [void][Management.Automation.Language.Parser]::ParseFile($args[0],[ref]$null,[ref]$e); $e | Out-String; exit $e.Count".replace("$args[0]", f"'{tmp_path}/w.ps1'")],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout


@needs_pwsh
def test_pasted_line_reaches_the_script():
    line = page_command("ko")
    inner = re.search(r'-Command "(.*)"$', line)[1]
    fake = "function fake($u) { 'param($Enroll,$Lang) \"' + $u + '|$Enroll|$Lang\"' }; Set-Alias irm fake -Force -Option AllScope; "
    r = subprocess.run([PWSH, "-NoProfile", "-Command", fake + inner], capture_output=True, text=True, timeout=120)
    assert r.stdout.strip() == f"{SITE}/install/worker.ps1|{CODE}|ko", r.stderr


def test_new_computer(windows):
    (windows.dir / "systemd").write_text("restart\n")
    code, out, log = windows("-Enroll", CODE)
    assert code == 0, out
    order = ["--install --no-distribution", "--install -d Ubuntu --no-launch", "linux systemd",
             "--terminate Ubuntu", "linux boot", "linux setup", "linux connect", "task Roan Terminal 1001", "task start", "linux status"]
    at = [log.index(x) for x in order]
    assert at == sorted(at) and CODE not in log       # the code is on no command line
    sent = (windows.dir / "stdin.connect").read_bytes()
    assert f"CODE='{CODE}'".encode() in sent and b"DRIVE='D'" in sent and f"SERVER='{SITE}'".encode() in sent
    assert "[OK] The terminal is online" in out and "[OK] Codex is signed in" in out
    assert 'wsl -d Ubuntu -u roan -- bash -lc "BROWSER=/usr/local/bin/winopen claude auth login"' in out and "half of" in out and "codex login" not in out
    assert "-Uninstall" in out and CODE not in out
    # what PowerShell sent is a script bash accepts, CR LF at its end included
    assert subprocess.run(["bash", "-n"], input=sent.rstrip(b"\n") + b"\r\n").returncode == 0
    assert sent.startswith(b"\nSERVER=")      # room for a byte order mark


def test_task_definition(windows):
    from xml.etree import ElementTree
    assert windows("-Enroll", CODE)[0] == 0
    ns = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    root = ElementTree.parse(windows.dir / "task.xml").getroot()
    want = {"ExecutionTimeLimit": "PT0S", "DisallowStartIfOnBatteries": "false", "StopIfGoingOnBatteries": "false",
            "MultipleInstancesPolicy": "IgnoreNew", "LogonType": "InteractiveToken", "RunLevel": "LeastPrivilege",
            "StopOnIdleEnd": "false", "Count": "999", "Command": r"%SystemRoot%\System32\conhost.exe"}
    assert {k: root.find(f".//{ns}{k}").text for k in want} == want
    assert root.find(f".//{ns}LogonTrigger") is not None and root.find(f".//{ns}Repetition/{ns}Interval").text == "PT5M"
    assert root.find(f".//{ns}Arguments").text.endswith("wsl.exe -d Ubuntu -u root --cd / -e sleep infinity")


def test_existing_distributions_are_kept(windows):
    (windows.dir / "ready").touch()
    (windows.dir / "distros").write_text("Debian 2\nUbuntu-20.04 1\nUbuntu 2\n")
    code, out, log = windows("-Enroll", CODE)
    assert code == 0, out
    assert "--install" not in log and "--set-version" not in log and "--terminate" not in log and "Debian" not in log
    assert (windows.dir / "saved").read_text().strip() == "Ubuntu"


def test_an_old_ubuntu_gets_a_new_one_next_to_it(windows):
    (windows.dir / "distros").write_text("Ubuntu 1\n")
    code, out, log = windows("-Enroll", CODE)
    assert code == 0, out
    assert "--install -d Ubuntu-24.04 --no-launch" in log and "--set-version" not in log
    assert (windows.dir / "saved").read_text().strip() == "Ubuntu-24.04"


# ---- the manual way

def test_prepare(windows):
    (windows.dir / "distros").write_text("Ubuntu 2\n")
    (windows.dir / "release").write_text("26.04")
    (windows.dir / "ready").touch()
    code, out, log = windows("-Prepare", admin=False)      # needs no administrator
    assert code == 0, out
    order = ["linux systemd", "linux boot", "linux setup", "linux login", "start wsl.exe -d Ubuntu -u root --cd / -e su - roan"]
    at = [log.index(x) for x in order]
    assert at == sorted(at) and "elevate" not in log and "task" not in log and "linux connect" not in log and "--install" not in log
    assert "This is now the Ubuntu window" in out and (windows.dir / "saved").read_text().strip() == "Ubuntu"
    assert b"CODE=''" in (windows.dir / "stdin.setup").read_bytes()
    code, out, log = windows("-Prepare", desktop="S-1-5-21-9")
    assert code == 1 and "different Windows account" in out and log == ""


@pytest.mark.parametrize("what", ["-Prepare", "-KeepOnline"])
def test_steps_without_ubuntu_point_to_step_1(windows, what):
    for ready in (False, True):
        if ready:
            (windows.dir / "ready").touch()
        code, out, log = windows(what)
        assert code == 1 and "Finish step 1 first" in out and "--install" not in log and "linux" not in log


def test_step_three_browser(windows):
    (windows.dir / "distros").write_text("Ubuntu-24.04 2\n")
    (windows.dir / "saved").write_text("Ubuntu-24.04\n")
    code, out, log = windows("-Browser", admin=False)
    assert code == 0 and "linux login" in log and "elevate" not in log
    for cmd in ("codex login", "claude auth login"):
        assert f'wsl -d Ubuntu-24.04 -u roan -- bash -lc "BROWSER=/usr/local/bin/winopen {cmd}"' in out


def test_keep_online(windows):
    (windows.dir / "distros").write_text("Ubuntu 2\n")
    (windows.dir / "ready").touch()
    code, out, log = windows("-KeepOnline")
    assert code == 0, out
    assert log.index("linux boot") < log.index("task Roan Terminal 1001") < log.index("task start") < log.index("linux status")
    assert "linux setup" not in log and "linux connect" not in log and "[OK] The terminal is online" in out
    code, out, log = windows("-KeepOnline", admin=False)                     # an ordinary PowerShell is enough
    assert code == 0 and "elevate" not in log and "task Roan Terminal 1001" in log and "[OK] The terminal is online" in out
    code, out, log = windows("-KeepOnline", admin=False, taken=True)         # an administrator made the task before
    assert code == 0 and "elevate" in log and " -KeepOnline" in log and "linux status" not in log and "new window" in out
    code, out, log = windows("-KeepOnline", admin=False, taken=True, refuse=True)
    assert code == 1 and "was not given" in out
    code, out, log = windows("-KeepOnline", taken=True)
    assert code == 1 and "could not be created: Access is denied." in out and "elevate" not in log
    code, out, log = windows("-KeepOnline", admin=False, desktop="S-1-5-21-9")
    assert code == 1 and "different Windows account" in out and log == ""


@pytest.mark.parametrize("facts, said", [
    (dict(build=18363), "too old"), (dict(virtual=False), "Virtualization is off"),
    (dict(desktop="S-1-5-21-9"), "different Windows account")])
def test_refused_before_any_change(windows, facts, said):
    code, out, log = windows("-Enroll", CODE, **facts)
    assert code == 1 and said in out and log == ""


def test_elevation(windows):
    code, out, log = windows("-Enroll", CODE, admin=False)
    assert code == 0 and "new window" in out
    assert log.count("\n") == 1 and "-Sid S-1-5-21-1-2-3-1001 -Elevated" in log and f"-Enroll '{CODE}'" in log
    code, out, _ = windows("-Enroll", CODE, admin=False, refuse=True)
    assert code == 1 and "was not given" in out
    code, out, log = windows("-Enroll", CODE, "-Elevated", "-Sid", "S-1-5-21-9")   # another account's password was typed
    assert code == 1 and "different Windows account" in out and log == ""


def test_restart_then_carry_on(windows):
    code, out, log = windows("-Enroll", CODE, features="Disabled")
    assert "Restart the computer, then generate a new command" in out and "linux" not in log and "--install" not in log
    assert "feature VirtualMachinePlatform" in log and "feature Microsoft-Windows-Subsystem-Linux" in log
    code, out, log = windows("-Enroll", CODE, features="EnablePending")
    assert "Restart the computer" in out and "feature" not in log
    code, out, log = windows("-Enroll", CODE)
    assert code == 0 and "linux connect" in log


@pytest.mark.parametrize("file, text, said", [
    ("broken", "", "WSL could not be installed"), ("nodistro", "", "Ubuntu could not be installed"),
    ("distros", "Ubuntu 1\nUbuntu-24.04 1\n", "wsl --set-version Ubuntu-24.04 2"),
    ("exit.setup", "10", "basic packages"), ("exit.setup", "12", "Codex or Claude Code could not"),
    ("exit.connect", "13", "not connected"), ("exit.connect", "15", "no valid connection code"),
    ("exit.boot", "14", "Background services")])
def test_failures_say_what_to_do(windows, file, text, said):
    (windows.dir / file).write_text(text)
    code, out, log = windows("-Enroll", CODE)
    assert code == 1 and said in out and "task" not in log
    assert "--set-version" not in log


def test_bad_code_is_refused(windows):
    code, out, log = windows("-Enroll", "x'; calc")
    assert code == 1 and "no valid connection code" in out and log == ""


def test_offline_is_said(windows):
    (windows.dir / "status").write_text("user=roan\nworker=offline\ncodex=no\nclaude=no\n")
    code, out, _ = windows("-Enroll", CODE)
    assert code == 1 and "not online yet" in out and "winopen codex login" in out


def test_uninstall(windows):
    (windows.dir / "distros").write_text("Ubuntu 2\n")
    (windows.dir / "saved").write_text("Ubuntu\n")
    (windows.dir / "exit.uninstall").write_text("16")
    code, out, log = windows("-Uninstall")
    assert code == 1 and "did not finish" in out and "task" not in log      # nothing half removed
    (windows.dir / "exit.uninstall").unlink()
    code, out, log = windows("-Uninstall")
    assert code == 0 and "linux uninstall" in log and "task delete Roan Terminal 1001" in log and "forget" in log
    assert "--unregister" not in log and "Ubuntu and its files are still there" in out


# ---- the same script, run by the Windows program

@pytest.fixture
def program(windows):
    (windows.dir / "distros").write_text("Ubuntu 2\n")
    (windows.dir / "ready").touch()
    report = windows.dir / "state.ini"

    def run(*args, code=CODE, **facts):
        report.unlink(missing_ok=True)
        app = {"ROAN_REPORT": str(report), "ROAN_APP": r"C:\Program Files\RoanTerminal\1001\terminal.exe", "ROAN_ENROLL_CODE": code}
        rc, out, log = windows(*args, app=app, **facts)
        raw = report.read_bytes()
        assert raw.startswith(b"\xff\xfe") and CODE not in out + log + raw.decode("utf-16")
        lines = raw.decode("utf-16").split("\r\n")
        assert lines[0] == "[state]"
        return rc, dict(x.split("=", 1) for x in lines[1:] if x), out, log
    run.dir = windows.dir
    return run


def test_program_installs(program):
    rc, state, out, log = program()
    assert rc == 0, out
    assert {k: state[k] for k in ("Result", "Online", "Codex", "Claude", "Connected", "Step", "Total")} == {
        "Result": "done", "Online": "online", "Codex": "yes", "Claude": "no", "Connected": "1", "Step": "8", "Total": "8"}
    assert log.index("check ") < log.index("linux connect") and f"CODE='{CODE}'".encode() in (program.dir / "stdin.connect").read_bytes()


def test_program_says_how_much_has_arrived(program):
    (program.dir / "distros").unlink()
    (program.dir / "say.setup").write_text("Codex\n    31 MB  0:10\n    64 MB  0:20\n")
    _, _, out, log = program(polls=2)
    ubuntu = words_of("en")["step_ubuntu"]
    assert [x for x in log.splitlines() if ubuntu in x] == [f"Text={ubuntu}", f"Text={ubuntu} (40 MB)", f"Text={ubuntu} (80 MB)"], log
    assert "    64 MB  0:20" in out and f"Text={words_of('en')['step_tools']} (64 MB)" in log


def test_program_restarts_and_goes_on(program):
    from xml.etree import ElementTree
    rc, state, out, log = program(features="Disabled")
    assert state["Result"] == "restart" and "task Roan Terminal Setup 1001" in log and "linux" not in log
    ns = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    root = ElementTree.parse(program.dir / "task.xml").getroot()
    want = {"Command": r'"C:\Program Files\RoanTerminal\1001\terminal.exe"', "Arguments": "/resume", "RunLevel": "HighestAvailable",
            "LogonType": "InteractiveToken", "DisallowStartIfOnBatteries": "false"}
    assert {k: root.find(f".//{ns}{k}").text for k in want} == want
    rc, state, out, log = program()
    assert rc == 0 and "task delete Roan Terminal Setup 1001" in log


def test_program_asks_for_a_new_code(program):
    rc, state, _, log = program(http=401)
    assert rc == 1 and state["Result"] == "code" and state["Text"] == words_of("en")["no_code_app"] and "linux" not in log
    assert program(http=503)[1]["Result"] == "done"     # not an answer about the code
    for exit_code in ("15", "17"):                       # it ran out during a long installation
        (program.dir / "exit.connect").write_text(exit_code)
        assert program()[1]["Result"] == "code"
    assert program(code="x'; calc")[1]["Result"] == "code"


def test_program_errors(program):
    (program.dir / "exit.setup").write_text("10")
    rc, state, _, _ = program()
    assert rc == 1 and state["Result"] == "error" and "basic packages" in state["Text"]
    assert program(admin=False)[1]["Result"] == "error"


def test_program_for_a_terminal_that_is_there(program):
    assert program("-Status", code="")[1]["Result"] == "none"
    (program.dir / "saved").write_text("Ubuntu\n")
    rc, state, _, log = program("-Status", code="", admin=False)
    assert rc == 0 and state["Result"] == "done" and state["Online"] == "online" and "linux connect" not in log
    rc, state, _, log = program("-Restart", code="", admin=False)
    assert rc == 0 and log.index("linux restart") < log.index("linux status")
    (program.dir / "exit.restart").write_text("14")
    assert program("-Restart", code="")[1]["Result"] == "error"
    rc, state, _, log = program("-Uninstall", code="")
    assert rc == 0 and state["Result"] == "uninstalled" and "--unregister" not in log


def test_sign_in(windows):
    (windows.dir / "distros").write_text("Ubuntu 2\n")
    (windows.dir / "saved").write_text("Ubuntu\n")
    rc, out, log = windows("-Login", "codex", admin=False)
    assert rc == 0 and "start https://auth.openai.com/codex/device" in log
    assert "start wsl.exe -d Ubuntu -u roan -e bash -c" in log and "codex login --device-auth" in log
    rc, out, log = windows("-Login", "claude")
    assert rc == 0 and "claude auth login" in log and "codex" not in log
    assert windows("-Login", "claude", login=1)[0] == 1


@needs_pwsh
def test_program_fetches_the_script(tmp_path):
    served = {"text": ""}

    class Site(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(served["text"].encode())

        def log_message(self, *args):
            pass
    site = HTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    cache = tmp_path / "worker.ps1"

    def run(action):
        return subprocess.run([PWSH, "-NoProfile", "-Command", "& ([scriptblock]::Create([IO.File]::ReadAllText($env:ROAN_RUN)))"],
                              capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL, env=dict(
                                  os.environ, ROAN_RUN=str(WINDOWS / "run.ps1"), ROAN_SERVER=f"http://127.0.0.1:{site.server_port}",
                                  ROAN_ACTION=action, ROAN_LANG="ko", ROAN_CACHE=str(cache)))
    try:
        served["text"] = "<html>sign in to this Wi-Fi</html>"
        assert run("status").returncode == 90 and not cache.exists()
        served["text"] = ("param($Lang, [switch]$Status, [switch]$Restart, [switch]$Uninstall, $Login)\n# Software\\RoanTerminal\n"
                          "\"$Lang|$Status|$Restart|$Uninstall|$Login\"; exit 7")
        r = run("codex")
        assert (r.returncode, r.stdout.strip()) == (7, "ko|False|False|False|codex"), r.stderr
        served["text"] = ""                    # the site is gone: the copy still uninstalls
        r = run("uninstall")
        assert r.returncode == 7 and "ko|False|False|True|" in r.stdout
    finally:
        site.shutdown()
        site.server_close()


@pytest.mark.parametrize("wsl", [False, True])
def test_space_is_measured(tmp_path, monkeypatch, wsl):
    """The disk figures of a machine come from here: a missing import once stopped them everywhere."""
    import asyncio
    from common import machine
    from worker import storage
    monkeypatch.setattr(machine, "is_wsl", lambda *a: wsl)
    report = asyncio.run(storage.measure_space(tmp_path, tmp_path, tmp_path, 60))
    assert report and report["disk_total"] > 0 and report["disk_free"] > 0


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
@pytest.mark.parametrize("system, installed, shown", [("wsl", False, False), ("wsl", True, True), ("linux", False, True), ("windows", False, True)])
def test_terminal_card_remote_line(system, installed, shown):
    page = (STATIC / "admin.html").read_text(encoding="utf-8")
    line = re.search(r"^  function remoteLine\(w\) \{\n.*?^  \}\n", page, re.S | re.M)[0]
    worker = {"machine": {"os": system}, "remote": {"rustdesk": {"installed": installed, "id": "1"}}}
    code = f"const $t = s => s[0], el = () => 1, myRole = 'admin';\n{line}\nconsole.log(remoteLine({json.dumps(worker)}) !== null)"
    r = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=60)
    assert r.stdout.strip() == str(shown).lower(), r.stderr
