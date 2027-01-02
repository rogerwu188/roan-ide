"""AR-INSTALL-NOGIT: the worker install package, served by the scheduler itself so a new machine needs no
git and no GitHub credentials (a GitHub credential that can read this repo can read all of it).

  GET /install/worker.sh      public bootstrap script (server URL + package sha256 filled in)
  GET /install/worker.ps1     public Windows script: sets up WSL Ubuntu and runs worker.sh in it
  GET /install/terminal-setup.exe         the same for a double click: a small program that runs worker.ps1
  GET /install/terminal-setup.exe.sha256  its checksum
  GET /install/worker.tar.gz  the package; Authorization: Bearer <valid enrollment code | worker token>

The package holds only what a worker runs: ar.py, worker/, adapters/, common/, deploy/install-worker.sh,
deploy/requirements-worker.txt. Never server code, tests or anything else. It is built once per release
(or on demand) from the server's own checkout (same release), byte-for-byte reproducible: sorted entries, mtime 0,
owner 0, gzip without a timestamp, so its sha256 only changes when the code does.
"""
import gzip
import hashlib
import io
import json
import re
import tarfile
from functools import lru_cache
from pathlib import Path
from typing import Optional

from common import config
from common.version import VERSION

CURL_RETRY = "--retry 5 --retry-delay 3 --retry-all-errors --connect-timeout 10"
INSTALL_CURL = f"curl -fsSL {CURL_RETRY}"

PACKAGE_DIRS = ("worker", "adapters", "common")
PACKAGE_FILES = ("worker/LICENSE", "ar.py", "deploy/install-worker.sh", "deploy/requirements-worker.txt")
EXECUTABLE = {"deploy/install-worker.sh", "ar.py"}
SAFE_URL = re.compile(r"^https?://[A-Za-z0-9.-]+(:\d{1,5})?$")


def package_files(root: Path) -> list[str]:
    files = [f for f in PACKAGE_FILES if (root / f).is_file()]
    for d in PACKAGE_DIRS:
        files += [str(p.relative_to(root)) for p in sorted((root / d).rglob("*.py")) if "__pycache__" not in p.parts]
    return sorted(files)


def build(root: Path) -> dict:
    """{'data': bytes, 'sha256': hex, 'build': '0.4.0+<sha12>', 'files': [...], 'unpacked_size': bytes}"""
    files = package_files(root)
    raw, unpacked = io.BytesIO(), 0
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for f in files:
            body = (root / f).read_bytes()
            unpacked += len(body)
            info = tarfile.TarInfo(f)
            info.size, info.mtime, info.uid, info.gid = len(body), 0, 0, 0
            info.uname = info.gname = ""
            info.mode = 0o755 if f in EXECUTABLE else 0o644
            tar.addfile(info, io.BytesIO(body))
    gz = io.BytesIO()
    with gzip.GzipFile(fileobj=gz, mode="wb", mtime=0, filename="") as g:
        g.write(raw.getvalue())
    return describe(gz.getvalue(), files, unpacked)


def describe(data, files, unpacked_size):
    sha = hashlib.sha256(data).hexdigest()
    return {"data": data, "sha256": sha, "build": f"{VERSION}+{sha[:12]}", "files": files,
            "unpacked_size": unpacked_size}


def site_url(host: str, public_hosts: str, tls: bool) -> str:
    host = host.strip().lower()
    if not re.fullmatch(r"[a-z0-9.-]+(:\d{1,5})?", host):
        raise ValueError("BAD_HOST")
    publics = [h.strip().lower() for h in public_hosts.split(",") if h.strip()]
    if publics:
        # A proxy's internal Host must never end up in a team's enrollment command.
        return "https://" + (host if host in publics else publics[0])
    if not tls and host.split(":")[0] not in ("127.0.0.1", "localhost"):
        raise ValueError("HTTPS_ONLY")
    return ("https://" if tls else "http://") + host


CONNECT_SCRIPT = Path(__file__).resolve().parent / "static/connect.sh"


@lru_cache(maxsize=5)
def connect_instructions(lang: str) -> tuple[str, str]:
    """Use the standalone installer's exact rule and /roan text in the console and local launcher."""
    column = ("zh", "en", "ja", "ko", "es").index(lang) + 1
    catalog = CONNECT_SCRIPT.read_text(encoding="utf-8").split("<<'CONNECT_MESSAGES'\n", 1)[1]
    lines = catalog.split("\nCONNECT_MESSAGES", 1)[0].splitlines()
    words = {row[0]: row[column] for row in (line.split("\t") for line in lines)}
    rules = "\n".join(words[key] for key in ("rule_default", "rule_local", "rule_policy", "rule_follow"))
    command = "\n".join(words[key] for key in ("title", "command", "task", "report"))
    return rules, command


def connect_rules(lang: str) -> str:
    return connect_instructions(lang)[0]


def connect_script(server_url: str) -> str:
    if not SAFE_URL.fullmatch(server_url):
        raise ValueError("BAD_HOST")
    return (CONNECT_SCRIPT.read_text(encoding="utf-8").replace("__AR_SERVER_URL__", server_url)
            .replace("__INSTALL_CURL__", INSTALL_CURL))


def cloud_setup_script(server_url: str, code: Optional[str] = None, *, ticket: Optional[str] = None,
                       worker_name: str = "worker") -> str:
    """Render one installer. Managed instances redeem a sealed ticket on their own site."""
    if not SAFE_URL.fullmatch(server_url):
        raise ValueError("Invalid cloud setup URL")
    if code is not None and ticket is None and worker_name == "worker" and re.fullmatch(r"enr_[A-Za-z0-9_-]+", code):
        source = f"printf '%s\\n' '{code}'"
    elif (code is None and ticket and re.fullmatch(r"[A-Za-z0-9_-]{100}={0,2}", ticket)
          and re.fullmatch(r"roan-[a-f0-9]{32}", worker_name)):
        source = f"printf '%s' '{ticket}' | curl -fsS --data-binary @- {server_url}/install/cloud-ticket"
    else:
        raise ValueError("Invalid cloud setup parameters")
    template = Path(__file__).resolve().parent / "static/cloud-setup.sh"
    return (template.read_text(encoding="utf-8").replace("@SERVER@", server_url)
            .replace("@ENROLL_SOURCE@", source).replace("@WORKER_NAME@", worker_name))


def bootstrap_script(server_url: str, pkg: dict, version: Optional[str] = None) -> str:
    """Render the worker bootstrap script served at /install/worker.sh."""
    if not SAFE_URL.match(server_url):
        raise ValueError(f"unexpected server URL {server_url!r}")
    script = WORKER_SH
    if config.self_managed():
        script = script.replace("version ${VERSION:-pending}", "version $VERSION" if version else "unknown version")
        script = script.replace("版本 ${VERSION:-待分配}", "版本 $VERSION" if version else "未知版本")
    return (script.replace("@SERVER@", server_url).replace("@SHA256@", pkg["sha256"])
            .replace("@BUILD@", pkg["build"]).replace("@VERSION@", version or "").replace("@INSTALL_CURL@", INSTALL_CURL)
            .replace("@CURL_RETRY@", CURL_RETRY))



def windows_script(server_url: str, pkg: dict, version: Optional[str] = None) -> str:
    """Render the Windows bootstrap script served at /install/worker.ps1: static/worker.ps1 with its Linux side and
    its texts filled in. Plain ASCII, so no code page of Windows PowerShell can break it."""
    worker_sh = bootstrap_script(server_url, pkg, version)   # refuses an unexpected address
    static = Path(__file__).resolve().parent / "static"
    texts = json.dumps(json.loads((static / "worker-ps1.json").read_text(encoding="utf-8")), separators=(",", ":"))
    return ((static / "worker.ps1").read_text(encoding="ascii").replace("@TEXTS@", texts)
            .replace("@WSL_SH@", (static / "worker-wsl.sh").read_text(encoding="ascii").rstrip("\n"))
            .replace("@WORKER_SHA@", hashlib.sha256(worker_sh.encode()).hexdigest()).replace("@SERVER@", server_url))


SETUP_TAIL = 1024   # bytes; setup.nsi reads them from its own end


def windows_setup(server_url: str, brand: str = "") -> bytes:
    """The Windows program served at /install/terminal-setup.exe: windows/setup-base.exe (built from setup.nsi by
    windows/build.sh) with this site's address and name at its end. No secret in it; the same site gives the same bytes."""
    if not SAFE_URL.fullmatch(server_url):
        raise ValueError("BAD_HOST")
    brand = " ".join(brand.split()) or "ROAN OS"
    in_files = re.sub(r'[ \\/:*?"<>|]+', " ", brand).strip(" .") or "ROAN OS"
    tail = "".join(f"{line}\n" for line in ("ROANSETUP1", server_url, brand, in_files)).encode("utf-16-le")
    base = (Path(__file__).resolve().parent / "windows/setup-base.exe").read_bytes()
    base += b"\0" * (-len(base) % 8)   # a code signature starts at a multiple of 8
    if len(tail) > SETUP_TAIL:
        raise ValueError("BAD_BRAND")
    return base + tail.ljust(SETUP_TAIL, b"\0")


WORKER_SH = r"""#!/usr/bin/env bash
# Copyright (c) 2026 3 Body Labs. AGPL-3.0-only. https://www.gnu.org/licenses/agpl-3.0.txt
# ROAN OS · 企业私有 Agent 算力池 - worker install, straight from the scheduler (no git, no repository access needed).
#   @INSTALL_CURL@ @SERVER@/install/worker.sh | bash -s -- --enroll <code from /admin 添加设备>
# Options: --name NAME (default: short host name)  --dir DIR (default ~/agent-runtime-worker)
#          --download-only (fetch + verify + unpack, do not install); anything else goes to install-worker.sh
#          --with-rustdesk (Linux: also install RustDesk for remote access; optional, a failure never stops the install)
# The enrollment code is used twice: to download the package (it stays valid) and then, by
# install-worker.sh, traded once for this machine's worker token (after that it is spent).
set -euo pipefail
SERVER='@SERVER@'
SHA256='@SHA256@'
BUILD='@BUILD@'
VERSION='@VERSION@'
DIR="$HOME/agent-runtime-worker" NAME="" CODE="${AGENT_RUNTIME_ENROLL_CODE:-}" ONLY=0
unset AGENT_RUNTIME_ENROLL_CODE
case "${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}" in
  zh*) msg() { printf '%s\n' "$2"; } ;;
  *) export LC_ALL=C; msg() { printf '%s\n' "$1"; } ;;
esac
say() { msg "[worker.sh] $1" "[worker.sh] $2"; }
die() { msg "[worker.sh] ERROR: $1" "[worker.sh] 错误：$2" >&2; exit 1; }

EXTRA=()
while [ $# -gt 0 ]; do
  case "$1" in
    --enroll) [ $# -gt 1 ] || die "Missing enrollment code" "请填写登记码。"; CODE="$2"; shift 2 ;;
    --name) [ $# -gt 1 ] || die "Missing name" "请填写终端名。"; NAME="$2"; shift 2 ;;
    --dir) [ $# -gt 1 ] || die "Missing directory" "请填写安装目录。"; DIR="$2"; shift 2 ;;
    --download-only) ONLY=1; shift ;;
    *) EXTRA+=("$1"); shift ;;
  esac
done
[ -n "$CODE" ] || die "--enroll CODE is required. Get a code in Terminals > Add terminal." "请用 --enroll 指定登记码。请到「终端池」的「添加终端」获取。"
NAME="${NAME:-$(hostname -s 2>/dev/null || hostname)}"
command -v curl >/dev/null 2>&1 || die "curl not found" "找不到 curl。"
command -v tar >/dev/null 2>&1 || die "tar not found" "找不到 tar。"
[ ! -e "$DIR/.git" ] || die "$DIR is a git checkout; pass --dir for a separate install directory" "$DIR 是 Git 工作目录。请用 --dir 指定其他安装目录。"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
umask 077
# Read the header once from a pipe, also on retries. No credential file, argv or redirects.
code="$(printf 'Authorization: Bearer %s\n' "$CODE" |
  curl -fsS @CURL_RETRY@ -o "$tmp/worker.tar.gz" -w '%{http_code}' -H @- "$SERVER/install/worker.tar.gz" || true)"
case "$code" in
  200) ;;
  401) die "enrollment code refused (expired or already used); get a new one in /admin" "登记码已过期或已使用。请到终端池重新获取。" ;;
  *) die "download failed (HTTP ${code:-none}) from $SERVER" "从 $SERVER 下载安装包失败（HTTP ${code:-无响应}）。" ;;
esac
if command -v sha256sum >/dev/null 2>&1; then got="$(sha256sum "$tmp/worker.tar.gz" | cut -d' ' -f1)"
else got="$(shasum -a 256 "$tmp/worker.tar.gz" | cut -d' ' -f1)"; fi
[ "$got" = "$SHA256" ] || die "package sha256 mismatch (got $got, want $SHA256); nothing installed" "安装包校验失败。实际值为 $got，预期值为 $SHA256。未进行安装。"
say "Package downloaded and verified (version ${VERSION:-pending})." "安装包已下载（版本 ${VERSION:-待分配}），校验通过"

mkdir -p "$tmp/pkg"
tar -xzf "$tmp/worker.tar.gz" -C "$tmp/pkg"
mkdir -p "$DIR" "$DIR/deploy"
for part in ar.py worker adapters common deploy/install-worker.sh deploy/requirements-worker.txt; do
  [ -e "$tmp/pkg/$part" ] || die "package is missing $part" "安装包缺少 $part。"
  rm -rf "${DIR:?}/$part"
  mv "$tmp/pkg/$part" "$DIR/$part"
done
printf '%s %s\n' "$BUILD" "$SHA256" > "$DIR/.package"
if [ -n "$VERSION" ]; then printf '%s %s\n' "$SHA256" "$VERSION" > "$DIR/.release-version"; fi
say "unpacked into $DIR" "已解压到 $DIR。"
[ "$ONLY" = 1 ] && { say "download only: not installing" "仅下载，不安装。"; exit 0; }
umask 022
AGENT_RUNTIME_ENROLL_CODE="$CODE" bash "$DIR/deploy/install-worker.sh" --server "$SERVER" --name "$NAME" \
  --auto-upgrade "${EXTRA[@]+"${EXTRA[@]}"}"
"""
