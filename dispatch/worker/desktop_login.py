"""Local XFCE sign-in helper. Only the terminal and the browser receive CLI output."""
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit

COMMANDS = {"Claude": ["claude", "auth", "login"], "GPT": ["codex", "login", "--device-auth"]}
INSTALL = {"Claude": "https://claude.ai/install.sh", "GPT": "https://chatgpt.com/codex/install.sh"}
DEVICE = "https://auth.openai.com/codex/device"
HOSTS = {"claude.ai", "console.anthropic.com", "platform.claude.com"}
MESSAGES = {
    "zh": ("正在准备登录 {name}…", "请在右侧的 Chrome 中完成登录。", "登录成功，可以关闭这个窗口",
           "登录未完成。请检查网络，关闭此窗口，再双击「登录 {name}」重试。",
           "浏览器未能打开，请在 Chrome 中打开终端给出的网址。"),
    "en": ("Preparing to sign in to {name}…", "Finish signing in using Chrome on the right.",
           "Signed in successfully. You can close this window.",
           "Sign-in failed. Check your connection, close this window and double-click “Log in to {name}” to retry.",
           "Could not open Chrome. Open the link shown in the terminal in Chrome."),
    "ja": ("{name} へのログインを準備しています…", "右側の Chrome でログインを完了してください。",
           "ログインしました。このウィンドウを閉じてください。",
           "ログインできませんでした。接続を確認し、この画面を閉じて「{name} にログイン」をダブルクリックしてください。",
           "Chrome を開けませんでした。端末に表示されたリンクを Chrome で開いてください。"),
    "ko": ("{name} 로그인 준비 중…", "오른쪽 Chrome에서 로그인을 완료하세요.", "로그인했습니다. 이 창을 닫아도 됩니다.",
           "로그인에 실패했습니다. 연결을 확인하고 창을 닫은 후 ‘{name} 로그인’을 두 번 클릭하여 다시 시도하세요.",
           "Chrome을 열 수 없습니다. 터미널의 링크를 Chrome에서 여세요."),
    "es": ("Preparando el inicio de sesión en {name}…", "Completa el inicio de sesión en Chrome a la derecha.",
           "Has iniciado sesión. Ya puedes cerrar esta ventana.",
           "No se pudo iniciar sesión. Revisa la conexión, cierra esta ventana y haz doble clic en «Iniciar sesión en {name}» para reintentar.",
           "No se pudo abrir Chrome. Abre en Chrome el enlace de la terminal."),
}
QUIET = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def official(url):
    if not url.startswith("https://") or re.search(r"[\s\\\x00-\x1f\x7f]", url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.netloc in HOSTS and bool(re.match(r"^/(?:oauth|authorize|login|auth)(?:/|$)", parsed.path))


def authorization(text):
    # Some CLI versions color the link, or wrap a query across terminal lines.
    lines = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text).splitlines()
    for i, line in enumerate(lines):
        for match in re.finditer(r"""(?:^|[\s(<])(https://[^\s<>"']+)""", line):
            url = match[1]
            for next_line in lines[i+1:]:
                more = next_line.strip()
                if not (more and re.fullmatch(r"[A-Za-z0-9._~%&=+?/#:-]+", more)
                        and not more.startswith("http") and (len(line) >= 70 or more[0] in "?&%" or url[-1] in "?&=")):
                    break
                url += more
                line = next_line
            if official(url):
                return url


def windows():
    data = subprocess.check_output(["wmctrl", "-lpx"], stderr=subprocess.DEVNULL, timeout=3)
    return [row.split(maxsplit=4)[:4] for row in data.decode(errors="replace").splitlines() if len(row.split()) >= 4]


def place(wid, geometry):
    for change in (["-b", "remove,maximized_vert,maximized_horz"], ["-e", "0," + geometry]):
        subprocess.run(["wmctrl", "-ir", wid, *change], **QUIET, timeout=3)


def position_browser(existing):
    # A running Chrome often ignores command line geometry. Leave its other windows alone.
    try:
        for _ in range(60):
            for wid, _, _, kind in windows():
                if wid not in existing and "google-chrome" in kind.lower():
                    time.sleep(.2)
                    place(wid, "738,56,836,754")
                    return
            time.sleep(.15)
    except (OSError, subprocess.SubprocessError):
        pass


def browser(url, marker):
    if url != DEVICE and not official(url):
        return False
    # The CLI's browser hook and the printed-link fallback can race.
    try:
        marker.mkdir(mode=0o700)
    except FileExistsError:
        return True
    try:
        existing = {w[0] for w in windows()}
    except (OSError, subprocess.SubprocessError):
        existing = set()
    try:
        subprocess.Popen(["/usr/bin/google-chrome-stable", "--no-first-run", "--no-default-browser-check",
                          "--disable-logging", "--incognito", "--new-window", "--window-position=738,56",
                          "--window-size=836,754", url], stdin=subprocess.DEVNULL, **QUIET, start_new_session=True)
    except OSError:
        marker.rmdir()
        return False
    # The separate browser hook can finish before Chrome maps its window.
    threading.Thread(target=position_browser, args=(existing,), daemon=False).start()
    return True


def claude(command, marker, warning):
    # Prefer the unwrapped URL passed to the browser hook. Also handle CLI versions
    # which only print a link. Do not persist the URL, the code or a transcript.
    hook = Path(__file__).with_name("xdg-open")
    env = dict(os.environ, PATH=str(hook.parent) + ":" + os.environ["PATH"],
               BROWSER=str(hook), ROAN_LOGIN_MARKER=str(marker))
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env) as proc:
        pending = b""
        while True:
            if pending and not marker.exists() and not select.select([proc.stdout], [], [], .35)[0]:
                url = authorization(pending.decode(errors="replace"))
                if url and not browser(url, marker):
                    print(warning, flush=True)
                pending = b""
            chunk = os.read(proc.stdout.fileno(), 4096)
            if not chunk:
                break
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
            if not marker.exists():
                pending = (pending + chunk)[-16384:]
        return proc.wait()


def login(name, lang):
    start, guide, success, failure, warning = MESSAGES.get(lang, MESSAGES["en"])
    command = COMMANDS[name]
    print(start.format(name=name), flush=True)
    try:
        for wid, _, pid, _ in windows():
            if pid == str(os.getppid()):
                place(wid, "22,56,688,754")
                break
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        if not shutil.which(command[0]):
            script = subprocess.check_output(["curl", "--proto", "=https", "--retry", "2", "--max-time", "90",
                                              "-fsSL", INSTALL[name]], stderr=subprocess.DEVNULL, timeout=300)
            subprocess.run(["bash", "-s"], input=script, check=True, timeout=300, **QUIET)
        print(guide, flush=True)
        with tempfile.TemporaryDirectory(dir=os.environ.get("XDG_RUNTIME_DIR")) as tmp:
            marker = Path(tmp) / "opened"
            if name == "GPT":
                if not browser(DEVICE, marker):
                    print(warning, flush=True)
                result = subprocess.call(command)
            else:
                result = claude(command, marker, warning)
    except (OSError, subprocess.SubprocessError, KeyboardInterrupt):
        result = 1
    print("\n" + (failure.format(name=name) if result else success), flush=True)
    return result


if __name__ == "__main__":
    if sys.argv[1] == "--open":
        sys.exit(0 if browser(sys.argv[2], Path(os.environ["ROAN_LOGIN_MARKER"])) else 1)
    sys.exit(login(*sys.argv[1:]))
