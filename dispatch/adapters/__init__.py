import glob
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from adapters.claude_code import ClaudeCodeAdapter
from adapters.codex import CodexAdapter
from common import config

ADAPTERS = {"claude_code": ClaudeCodeAdapter, "codex": CodexAdapter}
GEMINI_MODEL = re.compile(r"gemini-[a-z0-9]+(?:[.-][a-z0-9]+)*")
# What the station last said about this machine's personal Gemini (register / heartbeat reply, worker/gemini.py
# apply_site). None: nothing, only this machine's own settings count. {"enabled": bool, "model": str or None}: the
# owner switched it on or off in the page, which wins over the machine's settings. Memory only: never written to disk.
gemini_site: Optional[dict] = None
gemini_listed: set = set()        # the gemini-* names the account's own `agy models` last showed


def gemini_program():
    if not gemini_enabled():
        return None
    path = find_program(config.get("AGENT_RUNTIME_GEMINI_BIN"), shell=False)
    if path and os.path.basename(path) == "agy" and os.path.basename(os.path.realpath(path)) != "gemini":
        return path
    return None


def subscription_command(argv):
    """Keep an earlier change's settings and disable credit overage on this invocation only."""
    args = list(argv)
    indices = [i for i, arg in enumerate(args) if arg == "--settings" or arg.startswith("--settings=")]
    if len(indices) > 1:
        raise ValueError("duplicate agy settings")
    settings = {}
    if indices:
        i = indices[0]
        flag = args.pop(i)
        raw = args.pop(i) if flag == "--settings" else flag.split("=", 1)[1]
        settings = json.loads(raw)
        if not isinstance(settings, dict):
            raise ValueError("expected inline agy settings")
    args[1:1] = ["--settings", json.dumps({**settings, "useG1Credits": False})]
    return args


try:
    from adapters.gemini import GeminiAdapter
except ImportError:  # optional during a rolling worker upgrade
    pass
else:
    class PersonalGeminiAdapter(GeminiAdapter):
        def command(self, *args, **kwargs):
            cmd = subscription_command(super().command(*args, **kwargs))
            binary = gemini_program()
            models = [cmd[i + 1] if arg == "--model" else arg.split("=", 1)[1]
                      for i, arg in enumerate(cmd) if arg == "--model" or arg.startswith("--model=")]
            # The one this machine is set to run, or another one this account has (the task's own, from its lease).
            if (not binary or cmd[0] not in ("agy", binary) or len(models) != 1 or not GEMINI_MODEL.fullmatch(models[0])
                    or models[0] not in {gemini_model(), *gemini_listed} or any(arg.startswith(("--api", "--remote", "--project")) for arg in cmd)):
                raise ValueError("expected local agy and the verified Gemini model")
            cmd[0] = binary
            return cmd

    ADAPTERS["gemini"] = PersonalGeminiAdapter


def gemini_requested() -> bool:
    if os.environ.get("AGENT_RUNTIME_CLOUD_ID"):
        return False
    if gemini_site is not None:
        return gemini_site["enabled"]
    return "gemini" in config.split_repos(config.get("AGENT_RUNTIME_ADAPTERS"))


def gemini_enabled() -> bool:
    """The owner's declaration: made in the page (sent by the station), or in this machine's own settings."""
    return gemini_requested() and (gemini_site is not None
                                   or config.get("AGENT_RUNTIME_GEMINI_PERSONAL") == "owner-only-v1")


def gemini_model() -> str:
    """Switched on in the page: the site's default Gemini model. Otherwise the machine's own setting."""
    if gemini_site is not None:
        return gemini_site.get("model") or ""
    return config.get("AGENT_RUNTIME_GEMINI_MODEL")


# a service manager starts the worker with a bare PATH (launchd: /usr/bin:/bin:/usr/sbin:/sbin), where
# neither the agent programs nor the `node` a script-installed one needs are found. Where they usually are:
SEARCH_DIRS = ("~/.local/bin", "~/.claude/local", "~/bin", "/opt/homebrew/bin", "/usr/local/bin",
               "~/.npm-global/bin", "~/.volta/bin", "~/.bun/bin", "~/.cargo/bin", "~/.asdf/shims")
SEARCH_GLOBS = ("~/.nvm/versions/node/*/bin", "~/.local/share/fnm/node-versions/*/installation/bin",
                "~/.fnm/node-versions/*/installation/bin", "/usr/local/n/versions/node/*/bin")
_resolved: Optional[dict] = None


def _version_key(path: str) -> list:
    return [int(n) for n in re.findall(r"\d+", path)]


def search_dirs() -> list:
    dirs = [os.path.expanduser(d) for d in SEARCH_DIRS]
    for g in SEARCH_GLOBS:   # several versions installed: the newest first
        dirs += sorted(glob.glob(os.path.expanduser(g)), key=_version_key, reverse=True)
    return [d for d in dirs if os.path.isdir(d)]


def _login_shell(name: str) -> Optional[str]:
    """Ask the user's own shell where the program is (what a terminal on this machine would run)."""
    shell = os.environ.get("SHELL") or "/bin/sh"
    if not re.fullmatch(r"[A-Za-z0-9._+-]+", name) or not os.path.exists(shell):
        return None
    for flags in ("-lc", "-ilc"):
        try:
            p = subprocess.run([shell, flags, f"command -v {name}"], capture_output=True, text=True, timeout=15,
                               stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            continue
        for line in reversed(p.stdout.splitlines()):
            line = line.strip()
            if line.startswith("/") and os.access(line, os.X_OK) and os.path.isfile(line):
                return line
    return None


def find_program(name: str, prefer: Optional[str] = None, shell: bool = True) -> Optional[str]:
    """The absolute path of a program: as given if it is a path, on PATH, in `prefer`, in the usual install
    directories, or where the user's login shell finds it. None: it is not on this machine."""
    if not name:
        return None
    if os.sep in name:
        p = os.path.expanduser(name)
        return os.path.abspath(p) if os.path.isfile(p) and os.access(p, os.X_OK) else None
    hit = shutil.which(name)
    if hit:
        return os.path.abspath(hit)
    for d in ([prefer] if prefer else []) + search_dirs():
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return _login_shell(name) if shell else None


def _interpreter(path: str) -> Optional[str]:
    """`node` for a script that starts with #!/usr/bin/env node; None for a binary or an absolute interpreter."""
    try:
        with open(path, "rb") as f:
            first = f.readline(200).decode("utf-8", "replace").strip()
    except OSError:
        return None
    m = re.match(r"#!\s*(?:/usr)?/bin/env\s+(?:-S\s+)?([A-Za-z0-9._+-]+)", first)
    return m.group(1) if m else None


def _add_path(directory: str) -> None:
    parts = os.environ.get("PATH", "").split(os.pathsep)
    if directory and directory not in parts:
        os.environ["PATH"] = os.pathsep.join([p for p in parts if p] + [directory])


def resolve_programs(force: bool = False) -> dict:
    """Find each adapter's program once and make tasks and probes use that same absolute path: the adapter's
    *_BIN setting becomes the absolute path, its directory (and the directory of the interpreter its script
    needs, e.g. node) joins PATH for every child process. -> {adapter: path or None, adapter + ':needs': name
    of an interpreter that was not found}."""
    global _resolved
    enabled = gemini_enabled()
    expected = set(ADAPTERS)
    if not enabled:
        expected.discard("gemini")
    if _resolved is not None and not force and {k for k in _resolved if ":" not in k} == expected:
        return _resolved
    out = {}
    for name, cls in ADAPTERS.items():
        if name == "gemini":
            if enabled:
                # Never run a login shell or change other executors' PATH for this optional CLI.
                path = gemini_program()
                out[name] = path
                if path:
                    os.environ["AGENT_RUNTIME_GEMINI_BIN"] = path
            continue
        if not getattr(cls, "bin_env", None):   # an adapter that starts no program of its own
            out[name] = name
            continue
        path = find_program(config.get(cls.bin_env))
        out[name] = path
        if not path:
            continue
        os.environ[cls.bin_env] = path
        _add_path(os.path.dirname(path))
        real = os.path.realpath(path)
        interp = _interpreter(real)
        if interp and not shutil.which(interp):
            found = find_program(interp, prefer=os.path.dirname(real)) or find_program(interp, prefer=os.path.dirname(path))
            if found:
                _add_path(os.path.dirname(found))
            else:
                out[name + ":needs"] = interp
    _resolved = out
    return out


def available(names: list[str]) -> list[str]:
    """Adapters that are both requested and whose CLI is on this machine (found, not merely on PATH)."""
    found = resolve_programs()
    return [n for n in names if n in ADAPTERS and found.get(n) and not found.get(n + ":needs")
            and (n != "gemini" or (gemini_enabled() and GEMINI_MODEL.fullmatch(gemini_model())))]
