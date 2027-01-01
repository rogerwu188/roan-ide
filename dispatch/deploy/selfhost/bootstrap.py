#!/usr/bin/env python3
# Copyright (c) 2026 3 Body Labs. PolyForm Noncommercial 1.0.0: https://polyformproject.org/licenses/noncommercial/1.0.0
"""Standalone first stage. Pin this file's SHA-256 and the publisher's Ed25519 public key separately."""
import argparse
import errno
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

LANGS = ("zh", "en", "ko", "es", "ja")
MESSAGES = {
    "platform": ("请用 sudo 在 Ubuntu 22.04 或 24.04 上运行。", "Run with sudo on Ubuntu 22.04 or 24.04.",
                 "Ubuntu 22.04 또는 24.04에서 sudo로 실행하세요.", "Ejecute con sudo en Ubuntu 22.04 o 24.04.",
                 "Ubuntu 22.04 または 24.04 で sudo を使って実行してください。"),
    "source": ("请填写 HTTPS 地址和可信的签名公钥。", "Provide an HTTPS URL and a trusted signing key.",
               "HTTPS 주소와 신뢰할 수 있는 서명 공개 키를 입력하세요.", "Indique una URL HTTPS y una clave pública de confianza.",
               "HTTPS の URL と信頼できる署名用公開鍵を入力してください。"),
    "network": ("无法下载安装包，请检查网络、域名和下载地址。", "Download failed. Check the network, DNS and download URL.",
                "다운로드할 수 없습니다. 네트워크, DNS와 주소를 확인하세요.", "Error de descarga. Revise la red, el DNS y la URL.",
                "ダウンロードできません。ネットワーク、ドメイン、ダウンロード先を確認してください。"),
    "verify": ("签名或校验值不符，已拒绝安装。", "Signature or checksum mismatch. Package rejected.",
               "서명 또는 체크섬이 일치하지 않아 설치를 거부했습니다.", "Firma o suma de verificación incorrecta. Paquete rechazado.",
               "署名またはチェックサムが一致しないため、インストールを中止しました。"),
    "ports": ("端口 {0} 已占用。用 sudo ss -lntp 查找服务，将它移到其他端口后重试。",
              "Port {0} is busy. Run sudo ss -lntp, move the listener to another port and retry.",
              "{0} 포트가 사용 중입니다. sudo ss -lntp로 확인하고 포트를 변경한 후 다시 시도하세요.",
              "Puerto {0} ocupado. Use sudo ss -lntp, cambie el puerto del servicio y vuelva a intentarlo.",
              "ポート {0} は使用中です。sudo ss -lntp でサービスを確認し、別のポートに変更してから再試行してください。"),
    "failed": ("操作失败，请检查磁盘、网络和系统服务日志。", "Operation failed. Check disk, network and service logs.",
               "실패했습니다. 디스크, 네트워크 및 서비스 로그를 확인하세요.", "Revise el disco, la red y los registros del servicio.",
               "操作に失敗しました。ディスク、ネットワーク、サービスのログを確認してください。"),
    "existing": ("已安装。请用 sudo roan-self upgrade 升级。", "Already installed. Use sudo roan-self upgrade.",
                 "이미 설치되었습니다. sudo roan-self upgrade를 사용하세요.", "Ya instalado. Use sudo roan-self upgrade.",
                 "インストール済みです。sudo roan-self upgrade で更新してください。"),
}


class Problem(Exception):
    pass


def tr(lang, key, *args):
    return MESSAGES[key][LANGS.index(lang)].format(*args)


def supported():
    info = platform.freedesktop_os_release()
    return os.geteuid() == 0 and info["ID"] == "ubuntu" and info["VERSION_ID"] in ("22.04", "24.04")


def check_ports(ports=(80, 443)):
    for port in ports:
        addresses = ((socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::")) if port in (80, 443) else (
            (socket.AF_INET, "127.0.0.1"),)
        for family, address in addresses:
            try:
                with socket.socket(family) as sock:
                    if family == socket.AF_INET6:
                        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    sock.bind((address, port))
                    sock.listen()
            except OSError as exc:
                if family == socket.AF_INET6 and exc.errno in (errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL):
                    continue
                raise Problem("ports", port) from None


def origin(url):
    p = urlsplit(url)
    if (not p.hostname or p.username is not None or p.query or p.fragment or
            not (p.scheme == "https" or p.scheme == "http" and p.hostname == "127.0.0.1")):
        raise Problem("source")
    return url.rstrip("/")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(url, out, limit, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = Request(url, data, {"Content-Type": "application/json"} if data else {})
    # Never forward an activation code to a redirect target or an environment proxy.
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=30) as resp:
            if not 200 <= resp.status < 300:
                raise Problem("network")
            while block := resp.read(1024 * 1024):
                limit -= len(block)
                if limit < 0:
                    raise Problem("verify")
                out.write(block)
    except OSError:
        raise Problem("network") from None


def number(version):
    if not isinstance(version, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}", version):
        raise Problem("verify")
    return tuple(map(int, version.split(".")))


def manifest(source, key, tmp):
    source = origin(source)
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise Problem("source")
    for name in ("release.json", "release.sig"):
        with (tmp / name).open("wb") as f:
            fetch(source + "/" + name, f, 4096)
    # RFC 8410 Ed25519 SubjectPublicKeyInfo for the operator-pinned 32 bytes.
    (tmp / "key.der").write_bytes(bytes.fromhex("302a300506032b6570032100" + key))
    result = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", "key.der",
                             "-keyform", "DER", "-rawin", "-in", "release.json", "-sigfile", "release.sig"],
                            cwd=tmp, capture_output=True, timeout=10)
    if result.returncode:
        raise Problem("verify")
    meta = json.loads((tmp / "release.json").read_bytes())
    if set(meta) != {"version", "sha256"} or not re.fullmatch("[0-9a-f]{64}", meta["sha256"]):
        raise Problem("verify")
    number(meta["version"])
    return meta


def unpack(source, meta, tmp, dest):
    archive = tmp / "site.tar.gz"
    # A publisher may keep each release in its own directory. That copy never changes, so a release being
    # published right now cannot mix the old manifest with the new package. A flat source works too.
    for folder in (f"/{meta['version']}/", "/"):
        try:
            with archive.open("wb") as f:
                fetch(origin(source) + folder + archive.name, f, 512 << 20)
            break
        except Problem as exc:
            if folder == "/" or exc.args != ("network",):
                raise
    digest = hashlib.sha256()
    with archive.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    if digest.hexdigest() != meta["sha256"]:
        raise Problem("verify")
    dest.mkdir()
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            path = Path(member.name)
            if not member.isfile() or path.is_absolute() or ".." in path.parts:
                raise Problem("verify")
            target = dest / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(member) as src, target.open("xb") as out:
                shutil.copyfileobj(src, out)
            target.chmod(0o755 if member.mode & 0o111 else 0o644)
    if (dest / "VERSION").read_text().strip() != meta["version"]:
        raise Problem("verify")


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--source", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--lang", choices=LANGS, default="zh")
    args, _ = parser.parse_known_args()
    try:
        if not supported():
            raise Problem("platform")
        installed = Path("/opt/roan-self/current")
        if installed.is_symlink():
            os.execv("/usr/local/bin/roan-self", ["roan-self", "install", *sys.argv[1:]])
        check_ports()
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            meta = manifest(args.source, args.key, tmp)
            unpack(args.source, meta, tmp, tmp / "new")
            subprocess.run([sys.executable, "-I", str(tmp / "new/deploy/selfhost/ctl.py"),
                            "install", *sys.argv[1:]], check=True)
    except Problem as exc:
        sys.exit(tr(args.lang, *exc.args))
    except subprocess.CalledProcessError:
        sys.exit(1)
    except Exception:
        sys.exit(tr(args.lang, "failed"))


if __name__ == "__main__":
    main()
