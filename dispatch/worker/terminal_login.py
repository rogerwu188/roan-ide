"""Sign in within a dedicated PTY. A late code can never become a shell command."""
import contextlib
import os
import shutil
import subprocess
import sys

LOGIN = {"claude_code": ("claude", "auth", "login"), "codex": ("codex", "login", "--device-auth")}
STATUS = {"claude_code": ("claude", "auth", "status"), "codex": ("codex", "login", "status")}
INSTALL = {"claude_code": "curl -fsSL https://claude.ai/install.sh | bash",
           "codex": "curl -fsSL https://chatgpt.com/codex/install.sh | sh"}


def search(env):
    return env["HOME"] + "/.local/bin:" + env.get("PATH", os.defpath)


def signed_in(name, env):
    """Only an exit status crosses the boundary. Never inspect a CLI's account files."""
    env = dict(env, PATH=search(env))
    try:
        result = subprocess.run(STATUS[name], env=env, cwd=env["HOME"], timeout=5,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return result.returncode == 0
    except FileNotFoundError:
        return False
    except (OSError, subprocess.SubprocessError):
        return None


def notice(state):
    # Private xterm OSC, inside the encrypted PTY output. Only fixed state names.
    print(f"\033]7110;{state}\007", end="", flush=True)


def run(name):
    import termios
    flags = termios.tcgetattr(0)
    flags[3] &= ~termios.ECHO
    termios.tcsetattr(0, termios.TCSANOW, flags)
    os.environ["PATH"] = search(os.environ)
    if not shutil.which(LOGIN[name][0]):
        notice("missing")
        if sys.stdin.readline().strip() != "install":
            return
        notice("installing")
        print("$ " + INSTALL[name], flush=True)
        if subprocess.call(["/bin/bash", "-o", "pipefail", "-c", INSTALL[name]],
                           stdin=subprocess.DEVNULL) or not shutil.which(LOGIN[name][0]):
            notice("install_failed")
            return
    notice("login")
    print("$ " + " ".join(LOGIN[name]), flush=True)
    notice("failed" if subprocess.call(LOGIN[name]) else "success")


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        try:
            run(sys.argv[1])
        except (OSError, subprocess.SubprocessError):
            notice("failed")
