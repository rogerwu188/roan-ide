#!/usr/bin/env python3
"""Privileged lifecycle command. Web requests can only trigger an independently verified upgrade."""
import argparse
import fcntl
import json
import os
import pwd
import runpy
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bootstrap
from support import (BACKUPS, BASE, CLI, CURRENT, ETC, LANGS, OPT, ROOT, SITE, UNITS, USER,
                     Problem, installation, read, tr, version, write)
import archives
import units
from common import deployment

SETTINGS = ETC / "settings.json"
STATUS = BASE / "status.json"
REQUEST = BASE / "requests/upgrade"
BOOT = ("roan-site", "roan-https", "roan-setup", "roan-upgrade.path",
        "roan-backup.timer", "roan-renew.timer", "roan-check.timer")


def systemctl(*args):
    subprocess.run(["systemctl", *args], check=True, timeout=120)


def prepare_host():
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
    subprocess.run(["apt-get", "-o", "APT::Update::Error-Mode=any", "update"], check=True, env=env)
    subprocess.run(["apt-get", "install", "-y", "--no-install-recommends", "python3-venv",
                    "ca-certificates", "openssl", "sqlite3", "haproxy", "certbot"], check=True, env=env)
    try:
        account = pwd.getpwnam(USER)
        if account.pw_uid == 0 or account.pw_shell != "/usr/sbin/nologin" or account.pw_dir != str(SITE):
            raise Problem("failed")
    except KeyError:
        subprocess.run(["useradd", "--system", "--user-group", "--home-dir", SITE,
                        "--shell", "/usr/sbin/nologin", USER], check=True)


@contextmanager
def account():
    """Never traverse mutable state or open a database with administrator privileges."""
    user = pwd.getpwnam(USER)
    groups = os.getgroups()
    gid = os.getegid()
    try:
        os.setgroups([])
        os.setegid(user.pw_gid)
        os.seteuid(user.pw_uid)
        yield
    finally:
        os.seteuid(0)
        os.setegid(gid)
        os.setgroups(groups)


def private(path, data):
    write(path, data)
    shutil.chown(path, USER, USER)


def dependencies(path):
    py = path / ".venv/bin/python"
    subprocess.run(["/usr/bin/python3", "-m", "venv", path / ".venv"], check=True)
    subprocess.run([py, "-I", "-m", "pip", "--isolated", "install", "--disable-pip-version-check",
                    "--no-cache-dir", "-q", "-r", path / "requirements.txt"], check=True)


def prepare(source):
    # A venv contains absolute paths. Build it at its final location, never under current.
    dest = OPT / ("release-" + version(source) + "-" + secrets.token_hex(4))
    old = os.umask(0o022)
    try:
        shutil.copytree(source, dest, ignore=shutil.ignore_patterns("__pycache__", ".venv"))
        dest.chmod(0o755)
        for directory, _, files in os.walk(dest):
            Path(directory).chmod(0o755)
            for name in files:
                path = Path(directory) / name
                path.chmod(0o755 if path.stat().st_mode & 0o111 else 0o644)
        dependencies(dest)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    finally:
        os.umask(old)
    return dest


def select(path, lang):
    # Install the signed release's own templates, including when switching back.
    templates = runpy.run_path(str(path / "deploy/selfhost/units.py"))["render"](lang)
    link = OPT / ".next"
    link.unlink(missing_ok=True)
    link.symlink_to(path)
    os.replace(link, CURRENT)
    for name, content in templates.items():
        write(UNITS / name, content)
        (UNITS / name).chmod(0o644)
    write(CLI, f'#!/bin/sh\nexec {CURRENT}/.venv/bin/python -I {CURRENT}/deploy/selfhost/ctl.py "$@"\n')
    CLI.chmod(0o755)
    systemctl("daemon-reload")


def healthy(*, candidate=False):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), bootstrap.NoRedirect())
    for _ in range(45):
        try:
            with opener.open("http://127.0.0.1:8790/healthz", timeout=2) as response:
                if json.loads(response.read(4096)).get("ok") is True:
                    systemctl("is-active", "--quiet", "roan-site")
                    return
        except (ValueError, OSError, subprocess.CalledProcessError):
            pass
        if candidate:
            # An exited migration must not run repeatedly while we wait for HTTP.
            state = subprocess.check_output(["systemctl", "show", "--property=SubState", "--value", "roan-site"],
                                            timeout=5, text=True).strip()
            if state in ("auto-restart", "failed", "dead"):
                raise Problem("failed")
        time.sleep(1)
    raise Problem("failed")


def status(state, latest=""):
    write(STATUS, dict(current=version(), latest=latest, state=state))
    STATUS.chmod(0o644)


def values(args):
    fields = {k: getattr(args, k) for k in ("domain", "admin", "mail_from", "code", "smtp_host",
                                          "smtp_port", "smtp_user", "smtp_password")}
    if args.code_file:
        fields["code"] = args.code_file.read_text().strip()
    if args.smtp_password_file:
        fields["smtp_password"] = args.smtp_password_file.read_text().rstrip("\n")
    if any(fields.values()):
        from onboarding import validate
        validate(fields)
        return fields


def show_site(domain, lang):
    with account():
        if (SITE / "move.json").exists():
            from common.move_text import words
            print(words(lang, "pending"))
    print("https://" + domain + "/admin")


def setup(args, cfg):
    lang = cfg["lang"]
    with account():
        installed = (SITE / "server.env").exists()
        if installed:
            domain = installation(SITE)["hostname"]
    if installed:
        systemctl("start", "roan-site", "roan-https")
        healthy()
        show_site(domain, lang)
        return
    body = values(args)
    token = secrets.token_urlsafe(32)
    systemctl("stop", "roan-setup")
    with account():
        (SITE / "setup-result").unlink(missing_ok=True)
    private(ETC / "setup.json", dict(main=cfg["main"], token=token, values=body))
    try:
        systemctl("start", "roan-setup")
        if not body:
            print(tr(lang, "tunnel"))
            print("ssh -N -L 8791:127.0.0.1:8791 USER@SERVER")
            print(f"http://127.0.0.1:8791/{lang}#{token}")
            return
        for _ in range(300):
            with account():
                if (SITE / "setup-result").exists():
                    raise Problem(*read(SITE / "setup-result"))
                if (SITE / "server.env").exists():
                    break
            time.sleep(1)
        else:
            raise Problem("failed")
        healthy()
        show_site(body["domain"], lang)
    finally:
        if body:
            (ETC / "setup.json").unlink(missing_ok=True)


def install(args):
    if CURRENT.is_symlink():
        cfg = read(SETTINGS)
        if args.key != cfg["key"]:
            raise Problem("verify")
        select(CURRENT.resolve(strict=True), cfg["lang"])
        systemctl("enable", *BOOT)
        systemctl("start", *BOOT[3:])
        setup(args, cfg)
        return
    cfg = dict(lang=args.lang or "zh", days=args.days or 14, key=args.key,
               source=bootstrap.origin(args.source), main=bootstrap.origin(args.main) if args.main else "")
    if SETTINGS.exists():
        cfg = read(SETTINGS)
        if cfg["key"] != args.key:
            raise Problem("verify")
    bootstrap.check_ports((80, 443, 8790, 8791))
    if not SETTINGS.exists() and (any(p.exists() for p in (BASE, BACKUPS, ETC, CLI, OPT))
                                  or any((UNITS / name).exists() for name in units.render(cfg["lang"]))):
        raise Problem("existing")
    old_mask = os.umask(0o022)
    try:
        prepare_host()
    finally:
        os.umask(old_mask)
    for path in (OPT, BASE, ETC):
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o755 if path != ETC else 0o711)
    for path in (SITE, BACKUPS, REQUEST.parent):
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o700)
        shutil.chown(path, USER, USER)
    write(SETTINGS, cfg)
    select(prepare(ROOT), cfg["lang"])
    systemctl("enable", *BOOT)
    systemctl("start", *BOOT[3:])
    status("current")
    setup(args, cfg)


def upgrade(cfg, check=False, requested=False):
    # A timer can fire even before setup is complete. Only a registered site
    # may contact the package server automatically.
    with account():
        registered = (SITE / "activation.json").is_file()
    if not registered:
        if check or requested:
            return
        host = urlsplit(cfg["source"]).hostname
        domain = deployment.SITE_DOMAIN
        if (host in (deployment.PRIMARY_HOST, urlsplit(deployment.S3_ENDPOINT).hostname)
                or domain and (host == domain or host.endswith("." + domain))):
            raise Problem("local_source")
    approved = read(STATUS).get("latest") if requested else ""
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        meta = bootstrap.manifest(cfg["source"], cfg["key"], tmp)
        latest = meta["version"]
        if bootstrap.number(latest) <= bootstrap.number(version()):
            status("current")
            return
        if check or requested and latest != approved:
            status("available", latest)
            print(latest)
            return
        status("upgrading", latest)
        bootstrap.unpack(cfg["source"], meta, tmp, tmp / "new")
        candidate = prepare(tmp / "new")
    old = CURRENT.resolve(strict=True)
    try:
        systemctl("stop", "roan-site")
        try:
            with account():
                previous = archives.backup("upgrade")
        except BaseException:
            systemctl("start", "roan-site")
            raise
        try:
            select(candidate, cfg["lang"])
            systemctl("start", "roan-site")
            healthy(candidate=True)
        except BaseException:
            systemctl("stop", "roan-site")
            select(old, cfg["lang"])
            with account(), previous.open("rb") as stream:
                archives.restore(stream, False, cfg["main"])
            systemctl("start", "roan-site")
            healthy()
            status("rollback", latest)
            raise Problem("rollback") from None
    except BaseException:
        if CURRENT.resolve() != candidate:
            shutil.rmtree(candidate, ignore_errors=True)
        raise
    status("updated")
    for path in OPT.glob("release-*"):
        if path not in (candidate, old) and path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)


def configure(args, cfg):
    if args.days:
        cfg["days"] = args.days
    if args.source:
        cfg["source"] = bootstrap.origin(args.source)
    if args.main:
        address = bootstrap.origin(args.main)
        with account():
            local = SITE / "local.json"
            if not local.is_file() or (SITE / "activation.json").exists():
                raise Problem("invalid")
            info = read(local)
            if info["hostname"] == urlsplit(address).hostname:
                raise Problem("invalid")
            write(local, dict(info, main=address))
        cfg["main"] = address
    if args.s3:
        s3 = read(args.s3)
        if set(s3) != {"endpoint", "bucket", "region", "access", "secret"} or not all(s3.values()):
            raise Problem("invalid")
        bootstrap.origin(s3["endpoint"])
        private(ETC / "s3.json", s3)
    if args.no_s3:
        (ETC / "s3.json").unlink(missing_ok=True)
    write(SETTINGS, cfg)


def uninstall(purge, lang):
    systemctl("disable", "--now", *BOOT)
    systemctl("stop", "roan-upgrade", "roan-check", "roan-backup", "roan-renew")
    REQUEST.unlink(missing_ok=True)
    for name in units.render(lang):
        (UNITS / name).unlink(missing_ok=True)
    systemctl("daemon-reload")
    CLI.unlink()
    shutil.rmtree(OPT)
    (ETC / "setup.json").unlink(missing_ok=True)
    if purge:
        for name in BOOT:
            if name.endswith(".timer"):
                (Path("/var/lib/systemd/timers") / ("stamp-" + name)).unlink(missing_ok=True)
        for path in (BASE, BACKUPS, ETC):
            shutil.rmtree(path)
    else:
        print(tr(lang, "kept"))


def command(args, cfg):
    cmd = args.cmd
    if cmd not in ("install", "move", "uninstall", "configure", "check"):
        with account():
            if (SITE / "move.json").exists():
                raise Problem("busy")
    if cmd == "move":
        from move import migrate
        migrate(sys.modules[__name__], args, args.lang or cfg["lang"], cfg["main"])
    elif cmd == "install":
        install(args)
    elif cmd == "configure":
        configure(args, cfg)
    elif cmd in ("upgrade", "check"):
        try:
            upgrade(cfg, cmd == "check", args.requested)
        except Exception as exc:
            if not isinstance(exc, Problem) or exc.args[0] != "rollback":
                status("failed")
            raise
    elif cmd == "backup":
        with account():
            print(archives.daily(cfg["days"]))
    elif cmd == "export":
        systemctl("stop", "roan-site")
        try:
            with account():
                print(archives.backup("export"))
        finally:
            systemctl("start", "roan-site")
    elif cmd in ("restore", "import"):
        with args.file.open("rb") as stream:
            systemctl("stop", "roan-site")
            try:
                with account():
                    archives.restore(stream, cmd == "import", cfg["main"], getattr(args, "from_domain", None))
            finally:
                systemctl("start", "roan-site")
        healthy()
    elif cmd == "uninstall":
        uninstall(args.purge, cfg["lang"])


def parse(argv):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    sub = parser.add_subparsers(dest="cmd", required=True)
    initial = sub.add_parser("install", allow_abbrev=False)
    initial.add_argument("--key", required=True)
    primary = deployment.PRIMARY_HOST
    initial.add_argument("--main", default="https://" + primary if primary else "")
    for name in ("domain", "admin", "mail-from", "code", "smtp-host", "smtp-port", "smtp-user", "smtp-password"):
        initial.add_argument("--" + name, default="")
    initial.add_argument("--code-file", type=Path)
    initial.add_argument("--smtp-password-file", type=Path)
    change = sub.add_parser("configure")
    change.add_argument("--main")
    group = change.add_mutually_exclusive_group()
    group.add_argument("--s3", type=Path)
    group.add_argument("--no-s3", action="store_true")
    for p in (initial, change):
        p.add_argument("--source", required=p is initial)
        p.add_argument("--days", type=int)
    sub.add_parser("restore").add_argument("file", type=Path)
    migrate = sub.add_parser("import")
    migrate.add_argument("file", type=Path)
    migrate.add_argument("--from-domain", help="expected original domain for a same-site move to a new domain")
    for name in ("backup", "export", "check", "upgrade"):
        sub.add_parser(name).add_argument("--requested", action="store_true", help=argparse.SUPPRESS)
    move = sub.add_parser("move").add_mutually_exclusive_group()
    move.add_argument("--confirm", action="store_true")
    move.add_argument("--cancel", action="store_true")
    move.add_argument("--code-file", type=Path)
    sub.add_parser("uninstall").add_argument("--purge", action="store_true")
    for p in sub.choices.values():
        p.add_argument("--lang", choices=LANGS)
    args = parser.parse_args(argv)
    if getattr(args, "from_domain", None) is not None:
        from common.site_spec import DOMAIN
        args.from_domain = args.from_domain.strip().lower()
        if len(args.from_domain) > 253 or not DOMAIN.fullmatch(args.from_domain):
            raise Problem("invalid")
    if getattr(args, "days", None) is not None and not 1 <= args.days <= 3650:
        raise Problem("invalid")
    return args


def main(argv):
    os.umask(0o077)
    lang = "zh"
    try:
        args = parse(argv)
        lang = args.lang or lang
        if not bootstrap.supported():
            raise Problem("platform")
        cfg = read(SETTINGS) if SETTINGS.exists() else {}
        lang = args.lang or cfg.get("lang", lang)
        with Path("/run/roan-self.lock").open("a") as lock:
            queued = args.cmd == "upgrade" and args.requested
            try:
                fcntl.flock(lock, fcntl.LOCK_EX if queued else fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Problem("busy") from None
            if queued:
                with account():
                    # The only value from the web process is a proposed version.
                    try:
                        fd = os.open(REQUEST, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                        with os.fdopen(fd, "rb") as f:
                            proposed = f.read(64).decode("ascii")
                    finally:
                        REQUEST.unlink(missing_ok=True)
                if proposed != read(STATUS)["latest"]:
                    raise Problem("invalid")
            command(args, cfg)
            print(tr(lang, "done"))
    except Problem as exc:
        sys.exit(tr(lang, *exc.args))
    except Exception:
        sys.exit(tr(lang, "failed"))


if __name__ == "__main__":
    main(sys.argv[1:])
