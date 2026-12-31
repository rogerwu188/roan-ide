"""Nobody can answer a question a task's command asks, so none may wait for an answer (2026-12-31, 示例工位).

/etc/profile.d of that machine has alias rm='rm -i'. Claude Code copies the login shell's aliases into every command
it runs, and unless the command is a simple one its standard input is a socket nobody writes to: `rm file` waited for
a "y" until the command's time limit. Nothing here changes the machine's own configuration: a directory of the task
holds what is put into the executor's environment.
  - bin/{rm,mv,cp,ln}, first on PATH: the system's own command without -i, for all executors;
  - shell-env, which Claude Code reads before every command (CLAUDE_ENV_FILE): drops those aliases, and the command's
    input is empty instead of silent. (Codex gives its commands an empty input itself.)
  - DEFAULTS: the same for git, ssh, apt, npm and pip."""
import os
import shlex
import shutil
import tempfile
from pathlib import Path
from typing import Optional

COMMANDS = ("rm", "mv", "cp", "ln")
ENV_FILE = "CLAUDE_ENV_FILE"
# A value in the machine's own environment wins. No GIT_SSH_COMMAND: it would override a repository's core.sshCommand,
# and without a terminal ssh refuses an unknown host by itself.
DEFAULTS = {
    "GIT_TERMINAL_PROMPT": "0",
    "GCM_INTERACTIVE": "never",
    "GIT_EDITOR": "true",
    "GIT_MERGE_AUTOEDIT": "no",
    "DEBIAN_FRONTEND": "noninteractive",
    "PIP_NO_INPUT": "1",
    "npm_config_yes": "true",            # npm init, npx
}
# A desktop's SSH_ASKPASS opens a window. Left alone where the machine says itself when to use it.
ASKPASS = {"SSH_ASKPASS": "true", "SSH_ASKPASS_REQUIRE": "never"}

SHIM = r"""#!/bin/sh
# Made by the worker for this task: @NAME@ never stops to ask, there is nobody to answer.
real=@REAL@
# Answers given on purpose (`echo n | rm -i x`) still count: a pipe or file that is not simply the calling shell's.
if { [ -p /dev/stdin ] || [ -f /dev/stdin ]; } && ! [ /proc/self/fd/0 -ef "/proc/$PPID/fd/0" ]; then
    exec "$real" "$@"
fi
while [ "$1" = -i ]; do shift; done
ask=
for a in "$@"; do
    case $a in --) break ;; --i*|-*[iI]*) ask=1; break ;; esac
done
if [ -n "$ask" ]; then
    n=$# end= value=
    while [ "$n" -gt 0 ]; do
        a=$1 n=$((n - 1))
        shift
        if [ -z "$end$value" ]; then
            case $a in
                --) end=1 ;;
                --i*=never) ;;
                --i*) continue ;;
                --suffix|--target-directory) value=1 ;;
                --*) ;;
                -?*)
                    rest=${a#-} a=-
                    while [ -n "$rest" ]; do
                        c=${rest%"${rest#?}"} rest=${rest#?}
                        case @NAME@$c in
                            *i|rmI) ;;
                            rm*) a=$a$c ;;
                            *[St]) a=$a$c$rest; [ -n "$rest" ] || value=1; rest= ;;
                            *) a=$a$c ;;
                        esac
                    done
                    [ "$a" != - ] || continue ;;
            esac
        else
            value=
        fi
        set -- "$@" "$a"
    done
fi
@EXEC@
"""


def _shim(name: str, real: str) -> str:
    # Without a terminal, rm and mv do not ask about write-protected files either. cp may be reading /dev/stdin.
    run = 'exec "$real" "$@"' + (" </dev/null" if name in ("rm", "mv") else "")
    return SHIM.replace("@NAME@", name).replace("@REAL@", shlex.quote(real)).replace("@EXEC@", run)


def defaults() -> dict:
    present = {k.lower() for k in os.environ}   # npm reads its settings in any case
    out = {k: v for k, v in DEFAULTS.items() if k.lower() not in present}
    return out if "SSH_ASKPASS_REQUIRE" in os.environ else out | ASKPASS


def env(base: Optional[str], path: Optional[str] = None) -> dict:
    """What the task's executor gets. base: a directory of the task, removed with it; path: the task's PATH so far."""
    out = defaults()
    path = path or os.environ.get("PATH") or os.defpath
    if not base:
        return out
    try:
        root = Path(tempfile.mkdtemp(prefix="unattended-", dir=base))
        (root / "bin").mkdir()
        for name in COMMANDS:
            if real := shutil.which(name, path=path):
                shim = root / "bin" / name
                shim.write_text(_shim(name, os.path.abspath(real)))
                shim.chmod(0o755)
        own = os.environ.get(ENV_FILE)
        lines = [f". {shlex.quote(own)}"] if own and os.path.isfile(own) else []
        lines += [f"unalias {name} 2>/dev/null || true" for name in COMMANDS] + ["exec </dev/null"]
        (root / "shell-env").write_text("\n".join(lines) + "\n")
    except OSError:       # a full disk: the task still runs, with the defaults
        return out
    return out | {"PATH": f"{root / 'bin'}{os.pathsep}{path}", ENV_FILE: str(root / "shell-env")}
