#!/usr/bin/python3 -I
"""Standalone Ubuntu 24.04 desktop installer. deploy/install-cloud-desktop.py runs it from a source checkout."""
import argparse
import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BASE = Path("/var/lib/roan-desktop")
USER = "ubuntu"
VERSION = "1.5.5"
SHA = "351ad84e10042e061170287ef5332c9fd8d2c8a41596441ea1fefbc452f4f26f"
DEB = f"https://github.com/rustdesk/rustdesk/releases/download/{VERSION}/rustdesk-{VERSION}-x86_64.deb"
CHROME = "https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb"
UI_PACKAGES = ["yaru-theme-icon", "librsvg2-common", "wmctrl", "gvfs", "dbus-user-session"]
PACKAGES = """xserver-xorg-core xserver-xorg-video-dummy xserver-xorg-input-libinput x11-xserver-utils
xauth x11-utils dbus-x11 lightdm lightdm-gtk-greeter xfce4-session xfce4-settings xfce4-panel
xfdesktop4 xfwm4 thunar xfce4-terminal adwaita-icon-theme fonts-noto-cjk xdg-utils xdg-user-dirs
libegl1 libgles2 libgl1-mesa-dri libayatana-appindicator3-1""".split() + UI_PACKAGES
XORG = """Section "Device"
 Identifier "Cloud"
 Driver "dummy"
 VideoRam 65536
EndSection
Section "Monitor"
 Identifier "Virtual"
 HorizSync 28-85
 VertRefresh 48-76
 Modeline "1600x900" 118.25 1600 1696 1856 2112 900 903 908 934 -HSync +VSync
 Option "PreferredMode" "1600x900"
EndSection
Section "Screen"
 Identifier "Desktop"
 Device "Cloud"
 Monitor "Virtual"
 DefaultDepth 24
 SubSection "Display"
  Depth 24
  Modes "1600x900"
  Virtual 1600 900
 EndSubSection
EndSection
"""
LIGHTDM = """[Seat:*]
xserver-command=/usr/lib/xorg/Xorg -nolisten tcp
autologin-user=ubuntu
autologin-user-timeout=0
autologin-session=xfce
user-session=xfce
greeter-session=lightdm-gtk-greeter
"""
# The package normally starts a privileged service for switching login sessions.
# Here there is exactly one unprivileged X11 session. Scope shutdown to this unit.
UNIT = """[Unit]
After=lightdm.service
Wants=lightdm.service
[Service]
User=ubuntu
Environment=HOME=/home/ubuntu DISPLAY=:0 XAUTHORITY=/home/ubuntu/.Xauthority
Environment=XDG_RUNTIME_DIR=/run/user/{uid} DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus
ExecStart=
ExecStartPre=/usr/bin/timeout 90 /bin/sh -c 'until xdpyinfo >/dev/null 2>&1; do sleep 1; done'
# In 1.5.5 the installed-mode LAN listener binds UDP 21119 even with discovery off.
# Use the same verified files read-only in portable mode for the fixed user session.
BindReadOnlyPaths=/usr/share/rustdesk:/opt/roan-rustdesk
ExecStart=/opt/roan-rustdesk/rustdesk --server
ExecStop=
PIDFile=
KillMode=control-group
Restart=always
RestartSec=5
LimitCORE=0
SocketBindDeny=any
InaccessiblePaths=-/usr/bin/pkill -/usr/bin/killall
"""
LANG = os.getenv("LC_ALL") or os.getenv("LC_MESSAGES") or os.getenv("LANG", "")
ZH = LANG.lower().startswith("zh")
STEPS = {
    "check": ("Checking Ubuntu and the desktop user", "检查系统和桌面用户"),
    "index": ("Refreshing package lists", "更新软件列表"),
    "desktop": ("Installing XFCE, virtual display and fonts", "安装轻量桌面、虚拟显示和字体"),
    "browser": ("Installing Google Chrome", "安装谷歌浏览器"),
    "icons": ("Setting up login shortcuts", "设置登录图标"),
    "download": ("Downloading RustDesk", "下载 RustDesk"),
    "checksum": ("Verifying RustDesk SHA-256", "核对 RustDesk 安装包"),
    "rustdesk": ("Installing RustDesk", "安装 RustDesk"),
    "session": ("Starting the desktop and RustDesk", "启动桌面和 RustDesk"),
    "installed": ("Desktop installed. The connected worker handles password setup.", "桌面已安装，接入的工位将设置密码。"),
}
OPTIONS = {"allow-hide-cm": "Y", "approve-mode": "password", "verification-method": "use-permanent-password",
           "direct-server": "N", "enable-lan-discovery": "N", "enable-ipv6": "N",
           "allow-remote-config-modification": "N", "allow-auto-update": "N", "enable-trusted-devices": "N"}


def write(path, data, mode=0o644):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(data.encode())
        os.fchmod(out.fileno(), mode)
    os.replace(out.name, path)


def run(*cmd, timeout=60, **kwargs):
    subprocess.run(cmd, check=True, timeout=timeout, **kwargs)


def as_user(*cmd, **kwargs):
    runtime = f"/run/user/{pwd.getpwnam(USER).pw_uid}"
    run("runuser", "-u", USER, "--", "env", "HOME=/home/ubuntu", "DISPLAY=:0",
        "XAUTHORITY=/home/ubuntu/.Xauthority", f"XDG_RUNTIME_DIR={runtime}",
        f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime}/bus", *cmd, **kwargs)


def user_file(name, data, mode="644", replace=True):
    # Keep file operations under the desktop uid, including in a preexisting, user-owned home.
    as_user("sh", "-ec", 'cd "$HOME"; umask 077; mkdir -p "$(dirname "$1")"; '
            'if [ "$3" = yes ] || [ ! -e "$1" ]; then '
            'tmp=$(mktemp "$1.XXXXXX"); cat > "$tmp"; chmod "$2" "$tmp"; mv -fT "$tmp" "$1"; fi',
            "write", name, mode, "yes" if replace else "no", input=data.encode())


TITLES = {"zh": "登录 {}", "en": "Log in to {}", "ja": "{} にログイン", "ko": "{} 로그인",
          "es": "Iniciar sesión en {}"}
UI_REVISION = "2"
SESSION = "/usr/local/bin/roan-desktop-session"
LOGIN = Path("/usr/local/lib/roan-login")


def shortcuts(language="en"):
    # The worker package includes the sibling helper. Install a stable copy independent of later worker upgrades.
    write(LOGIN / "login.py", Path(__file__).with_name("desktop_login.py").read_text())
    write(LOGIN / "xdg-open", f'#!/bin/sh\nexec /usr/bin/python3 -I {LOGIN}/login.py --open "$1"\n', 0o755)
    user_file(".config/user-dirs.dirs", 'XDG_DESKTOP_DIR="$HOME/Desktop"\n', replace=False)
    session = """#!/bin/sh
set -eu
xset s off
xset -dpms 2>/dev/null || :
xfconf-query -c xfwm4 -p /general/use_compositing -t bool --create -s false
xfconf-query -c xsettings -p /Net/IconThemeName -t string --create -s Yaru
xfconf-query -c xfce4-desktop -p /desktop-icons/icon-size -t uint --create -s 48
trust() {
    file="$HOME/Desktop/$1"
    [ -f "$file" ] && [ ! -L "$file" ] || return 1
    # Never approve other launchers or a modified command on a later login.
    [ "$(sha256sum < "$file" | cut -d' ' -f1)" = "$2" ] || return 1
    chmod 755 "$file"
    gio set "$file" metadata::xfce-exe-checksum "$2"
    gio set "$file" metadata::trusted true
}
"""
    for name in ("Claude", "GPT"):
        wrapper = f"/usr/local/bin/roan-login-{name.lower()}"
        write(wrapper, f"""#!/bin/bash -l
export PATH="$HOME/.local/bin:$HOME/.npm-global/bin:$HOME/.cargo/bin:$PATH"
exec /usr/bin/python3 -I {LOGIN}/login.py {name} {language}
""", 0o755)
        # An already running xfdesktop may not have an SVG loader. Use Yaru's native 48 px icons.
        image = "terminal-app" if name == "GPT" else "passwords-app"
        filename = f"roan-{name}.desktop"
        launcher = f"""[Desktop Entry]
Type=Application
Name={TITLES[language].format(name)}
Icon=/usr/share/icons/Yaru/48x48/apps/{image}.png
Exec=xfce4-terminal --disable-server --hide-menubar --geometry=66x38+22+56 --title="{TITLES[language].format(name)}" --hold --execute {wrapper}
Terminal=false
StartupNotify=false
"""
        user_file("Desktop/" + filename, launcher, "755")
        session += f"trust {filename} {hashlib.sha256(launcher.encode()).hexdigest()}\n"
    write(SESSION, session, 0o755)
    user_file(".config/autostart/roan.desktop", f"""[Desktop Entry]
Type=Application
Name=Desktop
Exec={SESSION}
""")
    panel = Path("/etc/xdg/xfce4/panel/default.xml")
    if panel.exists():
        user_file(".config/xfce4/xfconf/xfce-perchannel-xml/xfce4-panel.xml", panel.read_text(), replace=False)


def activate(language):
    as_user(SESSION, timeout=25)
    write(BASE / "shortcuts", UI_REVISION + ":" + language)


def refresh(language):
    # Independent of credential synchronization. Never stop a display, worker or RustDesk service here.
    with (BASE / "shortcuts.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if json.loads((BASE / "progress").read_text())["step"] != "installed":
            raise ValueError()
        os.environ.update(DEBIAN_FRONTEND="noninteractive", NEEDRESTART_MODE="l")
        missing = [package for package in UI_PACKAGES if subprocess.run(
            ["dpkg-query", "-W", "-f=${db:Status-Status}", package], capture_output=True,
            text=True, timeout=10).stdout != "installed"]
        if missing:
            try:
                apt("install", "--no-upgrade", *missing)
            except subprocess.CalledProcessError:
                apt("update")
                apt("install", "--no-upgrade", *missing)
        shortcuts(language)
        activate(language)


def needs_refresh(language):
    marker = BASE / "shortcuts"
    try:
        return marker.read_text() != UI_REVISION + ":" + language
    except (OSError, UnicodeError):
        # Bad UI metadata must not block the one-time password response.
        return True


def apt(*args):
    run("apt-get", "-o", "DPkg::Lock::Timeout=120", "-o", "Acquire::Retries=3",
        "-y", "--no-install-recommends", *args, timeout=570)


def download(url, path):
    run("curl", "-fsSL", "--proto", "=https", "--retry", "3", "--connect-timeout", "15",
        "--max-time", "240", "-o", str(path), url, timeout=540)


def options(server, key):
    if server or key:
        if not re.fullmatch(r"[a-zA-Z0-9._-]+(:[0-9]{1,5})?", server) or not re.fullmatch(r"[A-Za-z0-9+/]{43}=", key):
            raise ValueError()
    # Use the same host, with RustDesk's relay port (not an optional ID port).
    # OSS ID servers require outbound UDP for registration.
    return OPTIONS | {"custom-rendezvous-server": server, "key": key,
                      "relay-server": server.partition(":")[0], "api-server": "",
                      "disable-udp": "N" if server else "Y"}


def install(args):
    def progress(name, error=""):
        nonlocal step
        step = name
        write(BASE / "progress", json.dumps(dict(step=step, error=error, attempt=args.attempt)))
        print(STEPS[name][ZH], ("失败" if ZH else "failed") + f" ({error})" if error else "", flush=True)

    step = "check"
    try:
        progress(step)
        import platform
        info = platform.freedesktop_os_release()
        if (info["ID"], info["VERSION_ID"], platform.machine()) != ("ubuntu", "24.04", "x86_64"):
            raise ValueError()
        opts = options(args.server, args.key)
        try:
            user = pwd.getpwnam(USER)
        except KeyError:
            run("useradd", "-m", "-s", "/bin/bash", USER)
            user = pwd.getpwnam(USER)
        if user.pw_uid == 0 or user.pw_dir != "/home/ubuntu":
            raise ValueError()
        os.environ.update(DEBIAN_FRONTEND="noninteractive", NEEDRESTART_MODE="l", DPKG_DEB_THREADS_MAX="1")
        write("/etc/X11/xorg.conf.d/20-roan-dummy.conf", XORG)
        write("/etc/lightdm/lightdm.conf.d/90-roan.conf", LIGHTDM)
        Path("/opt/roan-rustdesk").mkdir(exist_ok=True)
        unit = Path("/etc/systemd/system/rustdesk.service.d/90-roan.conf")
        changed = not unit.exists() or unit.read_text() != UNIT.format(uid=user.pw_uid)
        running = changed and subprocess.run(["systemctl", "is-active", "--quiet", "rustdesk"],
                                             timeout=10).returncode == 0
        write(unit, UNIT.format(uid=user.pw_uid))
        user_file(".config/rustdesk/RustDesk2.toml", "[options]\n" + "".join(
            f"{k} = {json.dumps(v)}\n" for k, v in opts.items() if v), "600", replace=False)
        if not (BASE / "packages").exists():
            progress("index")
            apt("update")
            progress("desktop")
            apt("install", *PACKAGES)
            write(BASE / "packages", VERSION)
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o755)
            if not Path("/usr/bin/google-chrome-stable").exists():
                progress("browser")
                chrome = Path(tmp) / "chrome.deb"
                download(CHROME, chrome)
                apt("install", str(chrome))
            progress("icons")
            shortcuts(args.language)
            installed = subprocess.run(["dpkg-query", "-W", "-f=${Status} ${Version}", "rustdesk"],
                                       capture_output=True, text=True, timeout=10)
            if installed.stdout != f"install ok installed {VERSION}":
                progress("download")
                deb = Path(tmp) / "rustdesk.deb"
                download(DEB, deb)
                progress("checksum")
                if hashlib.sha256(deb.read_bytes()).hexdigest() != SHA:
                    raise ValueError()
                progress("rustdesk")
                apt("install", "--allow-downgrades", str(deb))
        progress("session")
        run("systemctl", "daemon-reload")
        run("systemctl", "set-default", "graphical.target")
        run("systemctl", "enable", "--now", "lightdm", "rustdesk", timeout=120)
        if running:
            run("systemctl", "restart", "rustdesk", timeout=120)
        for _ in range(60):
            try:
                as_user("xdpyinfo", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                with RustDesk() as rd:
                    rd.configure(opts)
                break
            except (OSError, subprocess.CalledProcessError):
                time.sleep(1)
        else:
            raise TimeoutError()
        try:
            activate(args.language)
        except (OSError, subprocess.SubprocessError):
            # XFCE may still be starting. The next heartbeat schedules an in-session refresh.
            pass
        progress("installed")
    except Exception as exc:
        code = ("TIMEOUT" if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) else
                "INVALID" if isinstance(exc, ValueError) else "COMMAND")
        if isinstance(exc, subprocess.CalledProcessError):
            code = {"apt-get": "APT", "curl": "DOWNLOAD", "systemctl": "SYSTEMD"}.get(exc.cmd[0], code)
        if step == "checksum":
            code = "CHECKSUM"
        if isinstance(exc, OSError) and exc.errno == 28:
            code = "DISK_FULL"
        progress(step, code)
        return 1
    return 0


class RustDesk:
    """1.5.5 src/ipc.rs Data::Config and Data::Options, framed by hbb_common BytesCodec."""
    def __enter__(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.sock.settimeout(4)
            uid = pwd.getpwnam(USER).pw_uid
            self.sock.connect(f"/tmp/RustDesk-{uid}/ipc")
            pid, peer, _ = struct.unpack("3i", self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if peer != uid or not os.path.samefile(f"/proc/{pid}/exe", "/usr/bin/rustdesk"):
                raise PermissionError()
            self.stream = self.sock.makefile("rb")
            return self
        except Exception:
            self.sock.close()
            raise

    def __exit__(self, *args):
        self.stream.close()
        self.sock.close()

    def call(self, kind, value=None):
        data = json.dumps({"t": kind, "c": value}).encode()
        self.sock.sendall((len(data) * 4 + 3).to_bytes(4, "little") + data)
        first = self.stream.read(1)
        if not first:
            raise ConnectionError()
        size = int.from_bytes(first + self.stream.read(first[0] & 3), "little") >> 2
        if not 0 < size <= 65536:
            raise ConnectionError()
        response = json.loads(self.stream.read(size))
        if response.get("t") != kind:
            raise ConnectionError()
        return response.get("c")

    def config(self, name, value=None):
        received, result = self.call("Config", [name, value])
        if received != name or not isinstance(result, str):
            raise ConnectionError()
        return result

    def configure(self, required):
        actual = self.call("Options")
        if any(actual.get(k, "") != v for k, v in required.items()):
            self.call("Options", {k: v for k, v in (actual | required).items() if v})
            actual = self.call("Options")
            if any(actual.get(k, "") != v for k, v in required.items()):
                raise ConnectionError()

    def online(self):
        latency, confirmed = self.call("OnlineStatus")
        return latency > 0 and confirmed is True

    def fingerprint(self):
        return hashlib.sha256(self.config("permanent-password-storage-and-salt").encode()).hexdigest()


def password():
    groups = ("ABCDEFGHJKMNPQRSTUVWXYZ", "abcdefghijkmnpqrstuvwxyz", "23456789")
    while True:
        value = "".join(secrets.choice("".join(groups)) for _ in range(16))
        if all(any(c in group for c in value) for group in groups):
            return value


def sync(rd, command):
    # Don't let an additional installation attached to another site take over this desktop.
    owner = command["owner"]
    if not re.fullmatch("[0-9a-f]{64}", owner):
        raise ValueError()
    binding = BASE / "owner"
    if binding.exists() and binding.read_text() != owner:
        return {"state": "failed", "error": "OWNER"}
    if not binding.exists():
        write(binding, owner, 0o600)
    rd.configure(options(command["server"], command["key"]))
    generation = command["generation"]
    if not re.fullmatch("[0-9a-f]{32}", generation):
        raise ValueError()
    rid = rd.config("id")
    if not re.fullmatch("[0-9]{6,16}", rid):
        raise ConnectionError()
    path = BASE / "credential"
    saved = json.loads(path.read_text()) if path.exists() else {}
    fingerprint = rd.fingerprint()
    result = {"id": rid, "generation": generation, "state": "ready"}
    if command.get("changed"):
        result["state"] = "changed"
    elif saved.get("generation") == generation:
        if fingerprint != saved["fingerprint"]:
            result["state"] = "changed"
        elif not command["stored"]:
            result.update(state="failed", error="DELIVERY")
    elif command["stored"] or (not command["reset"] and (saved or rd.config("permanent-password-set") == "Y")):
        # An existing customer password is never overwritten by a reinstall or a new site.
        result["state"] = "changed"
    else:
        value = password()
        if rd.config("permanent-password", value) != "Y":
            raise ConnectionError()
        current = rd.fingerprint()
        if current == fingerprint or rd.config("permanent-password-set") != "Y":
            raise ConnectionError()
        write(path, json.dumps(dict(generation=generation, fingerprint=current)), 0o600)
        result["password"] = value
    if result["state"] == "ready" and not rd.online():
        result.update(state="failed", error="RENDEZVOUS")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enable", action="store_true", help="Request setup on the next worker heartbeat")
    parser.add_argument("--server", default="")
    parser.add_argument("--key", default="")
    parser.add_argument("--attempt", default="manual")
    parser.add_argument("--language", choices=TITLES, default="en")
    parser.add_argument("--refresh", action="store_true", help="Update login shortcuts in a running desktop")
    parser.add_argument("--sync", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if os.geteuid() != 0:
        print("请用 sudo 运行" if ZH else "Run with sudo", file=sys.stderr)
        return 1
    BASE.mkdir(exist_ok=True)
    BASE.chmod(0o755)
    if args.refresh:
        refresh(args.language)
        return 0
    if args.enable:
        write(BASE / "manual", "1")
        print("已请求安装，请查看下一次工位心跳" if ZH else "Desktop requested for the next worker heartbeat")
        return 0
    with (BASE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.sync:
            if not all(stat.S_ISFIFO(os.fstat(fd).st_mode) for fd in (0, 1)):
                return 1
            with RustDesk() as rd:
                command = json.load(sys.stdin)
                result = sync(rd, command)
            language = command.get("language", "en")
            if result.get("id") and language in TITLES and needs_refresh(language):
                result["refresh"] = language
            print(json.dumps(result))
            return 0
        return install(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        print("桌面操作失败" if ZH else "Desktop operation failed", file=sys.stderr)
        sys.exit(1)
