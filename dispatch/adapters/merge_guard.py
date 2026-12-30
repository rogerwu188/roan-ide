"""Claude Code PreToolUse hook of a merge order that runs under per-task rules (a machine or project without 放权).

Claude Code asks before any `cd <dir> && git ...`, whatever the allow rules say: the target directory might carry
someone else's hooks or configuration. In a merge order both directories are the worker's own checkouts, with hooks
switched off in the environment (worker/merge_job.py), so this hook answers that question once for those two
directories and nothing else. A command it does not recognise gets no answer: the task's ordinary rules decide.

    python -I merge_guard.py <task directory> [test command ...]      the tool call as JSON on stdin
"""
import json
import os
import re
import shlex
import sys

CHECKOUTS = ("repo", "main-baseline")
GIT = {"add", "blame", "branch", "cat-file", "checkout", "commit", "diff", "diff-tree", "grep", "log", "ls-files",
       "ls-tree", "merge", "merge-base", "mv", "restore", "rev-list", "rev-parse", "rm", "show", "status", "worktree"}
# Options (Git accepts them shortened) which run a program, read outside the checkout or write to a named file.
REFUSED = ("--exec", "--ext", "--textc", "--no-in", "--op", "--out", "--rec", "--up")
READERS = {"cat", "echo", "grep", "head", "ls", "pwd", "tail", "true", "wc"}
INSTALLS = (["npm", "ci"], ["pnpm", "install", "--frozen-lockfile"], ["yarn", "install", "--frozen-lockfile"])
BUILDS = (["npm", "run"], ["pnpm", "run"], ["yarn", "run"], ["make"])
QUIET = re.compile(r"\s+(?:2>&1|2>\s*/dev/null)(?=\s|$)")


def inside(path, cwd, roots):
    full = os.path.realpath(os.path.join(cwd, path))
    return full if any(full == r or full.startswith(r + os.sep) for r in roots) else None


def paths_ok(args, cwd, root):
    """Every argument that can name a file elsewhere stays in the task directory. a..b is a range, not a path."""
    for arg in args:
        value = arg.split("=", 1)[1] if arg.startswith("-") and "=" in arg else arg
        value = re.sub(r"^-[a-zA-Z](?=[/~.])", "", value)
        if value.startswith("~") or "{" in value and "," in value or not inside(value, cwd, [root]):
            return False
    return True


def simple(args, cwd, root, tests):
    """One command without shell syntax -> the directory the next one runs in, or None: not ours to answer."""
    checkouts = [os.path.join(root, name) for name in CHECKOUTS]
    if args[0] == "cd":
        return inside(args[1], cwd, [root]) if len(args) == 2 and not args[1].startswith(("-", "~")) else None
    if args[0] == "git":
        rest, where = args[1:], cwd
        if rest[:1] == ["-C"] and len(rest) > 1:
            where, rest = os.path.join(cwd, rest[1]), rest[2:]
        if not rest or rest[0] not in GIT or not inside(where, cwd, checkouts):
            return None
        if any(a.startswith(REFUSED) for a in rest) or rest[0] == "grep" and any(a.startswith("-O") for a in rest):
            return None
        if rest[0] == "checkout" and "--" not in rest:   # single files, never another commit or branch
            return None
        return cwd if paths_ok(rest[1:], where, root) else None
    if not inside(cwd, cwd, [root]) or not paths_ok(args[1:], cwd, root):
        return None
    if args[0] in READERS or any(args[:len(t)] == t for t in (*tests, *INSTALLS, *BUILDS)):
        return cwd
    program = os.path.basename(args[0])
    if "/" in args[0] and not inside(args[0], cwd, [root]):
        return None
    own = "/" in args[0]                         # an environment made inside the task directory
    if args[1:3] == ["-m", "venv"] and re.fullmatch(r"python[\d.]*", program):
        return cwd
    pip = args[1:] if re.fullmatch(r"pip[\d.]*", program) else args[3:] if args[1:3] == ["-m", "pip"] else []
    if pip[:1] == ["install"]:                   # never into the shared test environment
        return cwd if own or any(a.startswith(("--target", "-t")) for a in pip) else None
    if program in ("node", "bash", "sh") or re.fullmatch(r"python[\d.]*", program):
        return cwd if len(args) > 1 and not args[1].startswith("-") else None   # a script of the repository
    return None


def allowed(command, cwd, root, tests=()):
    root = os.path.realpath(root)
    if not isinstance(command, str) or len(command) > 8192 or re.search(r"[\r\n$`]", command):
        return False
    lexer = shlex.shlex(QUIET.sub("", command), posix=True, punctuation_chars=True)
    lexer.whitespace_split, lexer.commenters = True, ""
    try:
        words = list(lexer)
    except ValueError:
        return False
    part = []
    for word in [*words, "&&"]:
        if word in ("&&", ";", "|"):
            if not part:
                return False
            cwd, part = simple(part, cwd, root, tests), []
            if cwd is None:
                return False
        elif re.fullmatch(r"[();<>|&]+", word):
            return False
        else:
            part.append(word)
    return True


def main():
    call = json.load(sys.stdin)
    tests = [t.split() for t in sys.argv[2:] if t.strip()]
    if call.get("tool_name") == "Bash" and allowed((call.get("tool_input") or {}).get("command"),
                                                   call.get("cwd") or sys.argv[1], sys.argv[1], tests):
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "allow",
            "permissionDecisionReason": "merge order: the worker's own checkouts"}}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass    # no answer: the ordinary rules decide
