"""an earlier change (2026-12-19): the worker's side of 疑似卡住 - counts only, for the server's fixed rule (server/stall_watch.py).

Evidence is what this worker sees of this one task, in this round, from structured data only:
- the executor's main process (the agent the worker started, not its children): its state letter; `T` counts.
  Linux reads /proc/<pid>/stat, macOS / elsewhere `ps -o stat= -p <pid>`. Read only: nothing is signalled.
- the agent's own tool calls, paired with their results by call id (Claude stream-json tool_use / tool_result,
  Codex item.completed, older Codex *_begin / *_end):
  - self query: a task tool (…get_task_status / …get_task_result) whose `task_id` argument IS this task, or a parsed
    shell command `ar.py get|result|events|wait <this task>` / curl|wget of /v1/tasks/<this task>[/result|/events].
    Naming the id in a grep, an echo or a log line is not a query.
  - 403 NOT_YOUR_TASK: only the result of a task-API call (a task tool, ar.py, curl/wget of /v1/...) whose text has
    the server's error structure: `[HTTP ]403 {...'error_code': 'NOT_YOUR_TASK'...}` (ar.py, MCP tool errors) or a
    JSON body whose error_code is NOT_YOUR_TASK (curl). The word in grep output, a log or a quoted example never
    counts. Each call counts once.
  - repeated commands: the shell commands as short hashes in memory; the tail of that sequence is checked for one
    group of 1..MAX_CYCLE commands repeating (A, A, A… or A B C, A B C…). Waiting commands (sleep, watch,
    `ar.py wait`, `gh run watch`) are polling and are left out. Bounded window and length.
- outputs/: a new artifact = a regular, non-empty, non-hidden, non-temporary file whose content digest was never seen
  in this round. Deleting a file, touching it, renaming it or a symlinked outputs/ (or entry) is not new; a rewrite
  that keeps size and mtime is seen (ctime changes, the digest differs). Bounded: entries per scan, bytes hashed.
- HEAD and outputs/ are read once before the executor starts (prime), so the first change already counts.

What leaves the machine is a `stall_signals` event of integers and booleans (report()); never a command, hash,
path or output text. Times are this machine's monotonic clock; the server stamps arrivals with its own.
"""
import hashlib
import os
import re
import shlex
import stat
import subprocess
import time
from collections import deque
from pathlib import Path
from typing import Callable, Optional

from common.tool_preview import fits

WINDOW_S = 1800          # same window as the server's rule
SAMPLE_S = 30            # process state / outputs look
RESEND_S = 120           # a non-zero report is repeated this often (the server drops reports older than 300 s)
VERSION = 2
EVENT = "stall_signals"  # the server's stall_watch.EVENT

MAX_CYCLE = 8            # a repeated group has at most this many commands
SEQ_MAX = 512            # commands kept (and the window bounds them in time too)
PENDING_MAX = 256        # tool calls waiting for their result
OUT_SCAN_MAX = 2000      # outputs/ entries looked at per scan
FULL_HASH_MAX = 16 << 20         # files up to this size are hashed whole
EDGE = 1 << 20                   # larger ones: first and last MiB + size
HASH_BUDGET = 64 << 20           # bytes read per scan at most; the rest waits for the next scan
SEEN_MAX = 20000

QUERY_TOOLS = ("get_task_status", "get_task_result")
AR_QUERY = ("get", "result", "events", "wait")
_TASK_TOOL = re.compile(r"(?:^|__|\.)[a-z_]*(?:task|ticket|event)[a-z_]*$")
_TMP_NAME = re.compile(r"(?:^\.|~$|\.(?:tmp|part|partial|swp|lock|crdownload)$)", re.I)
_SEP = {";", "&&", "||", "|", "&", "\n", "(", ")"}
_WAIT = {"sleep", "watch", "wait"}
_NYT = re.compile(r"""["']error_code["']\s*:\s*["']NOT_YOUR_TASK["']""")
_403 = re.compile(r"(?:^|:\s)(?:HTTP\s+)?403\s+(\{.*\})\s*$")


# ---------------------------------------------------------------- process state

def parse_proc_stat(text: str) -> Optional[str]:
    """Linux /proc/<pid>/stat: `pid (comm) S ...`; comm may hold spaces and parentheses."""
    i = text.rfind(")")
    rest = text[i + 1:].split() if i >= 0 else []
    return rest[0] if rest else None


def parse_ps_stat(text: str) -> Optional[str]:
    """`ps -o stat=` (Linux and macOS): `T`, `Ts`, `S+`... -> the first letter."""
    s = text.strip()
    return s[0] if s else None


def proc_state(pid: Optional[int], proc_root: Path = Path("/proc"), run=subprocess.run) -> Optional[str]:
    if not pid:
        return None
    try:
        return parse_proc_stat((proc_root / str(int(pid)) / "stat").read_text())
    except (OSError, ValueError):
        pass
    try:
        out = run(["ps", "-o", "stat=", "-p", str(int(pid))], capture_output=True, text=True, timeout=5)
    except Exception:
        return None
    return parse_ps_stat(out.stdout) if out.returncode == 0 else None


# ---------------------------------------------------------------- shell commands

# shlex copies the word it is reading for every character: a file written with one long quoted command took it
# six minutes (2026-12-25, 示例工位), and the whole worker stood still meanwhile.
def simple_commands(cmd) -> list:
    """A shell command line -> its simple commands as argv lists (one level of `bash -lc '...'` unwrapped).
    Unparseable text, or text longer than 4 KiB -> []."""
    if not fits(cmd):
        return []
    if isinstance(cmd, list):
        argv = cmd
        if len(argv) >= 3 and os.path.basename(argv[0]) in ("bash", "sh", "zsh") and argv[1] in ("-c", "-lc"):
            return simple_commands(argv[2])
        return [argv] if argv else []
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return []
    out, cur = [], []
    for tok in tokens + [";"]:
        if tok in _SEP or set(tok) <= set(";&|()"):
            while cur and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", cur[0]):   # VAR=x cmd
                cur.pop(0)
            if cur:
                if os.path.basename(cur[0]) in ("bash", "sh", "zsh") and len(cur) >= 3 and cur[1] in ("-c", "-lc"):
                    out.extend(simple_commands(cur[2]))
                else:
                    out.append(cur)
            cur = []
        else:
            cur.append(tok)
    return out


def _ar_args(argv: list) -> Optional[list]:
    """The arguments after ar.py (`ar.py x`, `python3 ar.py x`, `./ar.py x`), else None."""
    for i, a in enumerate(argv[:3]):
        if os.path.basename(a) in ("ar.py", "ar") and (i == 0 or os.path.basename(argv[0]).startswith("python")):
            return argv[i + 1:]
    return None


def classify_argv(argv: list, tid: str) -> tuple:
    """-> (is_query_of_this_task, is_task_api_call, is_wait)"""
    if not argv:
        return False, False, False
    prog = os.path.basename(argv[0])
    if prog in _WAIT:
        return False, False, True
    if prog == "gh" and "watch" in argv[1:4]:
        return False, False, True
    ar = _ar_args(argv)
    if ar is not None:
        pos = [a for a in ar if not a.startswith("-")]
        query = len(pos) >= 2 and pos[0] in AR_QUERY and pos[1] == tid
        return query, True, bool(pos) and pos[0] == "wait"
    if prog in ("curl", "wget", "http", "xh"):
        urls = [a for a in argv[1:] if "/v1/" in a]
        write = any(a in ("-X", "--request", "-d", "--data", "--data-raw", "--json", "--post-data") or
                    a.startswith(("-XPOST", "--data=", "-d")) for a in argv[1:])
        query = not write and any(re.search(rf"/v1/tasks/{re.escape(tid)}(?:/result|/events[^/]*)?(?:[?#].*)?$", u)
                                  for u in urls)
        return query, bool(urls), False
    return False, False, False


def denied_text(text: str) -> bool:
    """The server's 403 NOT_YOUR_TASK structure in a task-API call's result (not just the word)."""
    for line in str(text or "").splitlines()[:200]:
        s = line.strip()
        m = _403.search(s)
        if m and _NYT.search(m.group(1)):
            return True
        if s.startswith("{") and s.endswith("}") and len(s) < 4096:
            import json
            try:
                d = json.loads(s)
            except ValueError:
                continue
            if isinstance(d, dict) and (d.get("error_code") == "NOT_YOUR_TASK" or
                                        (isinstance(d.get("detail"), dict) and d["detail"].get("error_code") == "NOT_YOUR_TASK")):
                return True
    return False


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(_text_of(c) for c in content)
    if isinstance(content, dict):
        return _text_of(content.get("text") if "text" in content else content.get("content"))
    return ""


def tail_cycle(seq: list) -> tuple:
    """(rounds, length): how many times the last group of 1..MAX_CYCLE items repeats back to back at the end."""
    best = (0, 0)
    for n in range(1, min(MAX_CYCLE, len(seq)) + 1):
        unit = seq[-n:]
        if n > 1 and any(n % d == 0 and unit == unit[:d] * (n // d) for d in range(1, n)):
            continue   # itself a repetition of a shorter group: counted there
        k = 1
        while len(seq) >= (k + 1) * n and seq[-(k + 1) * n:len(seq) - k * n] == unit:
            k += 1
        if k > best[0]:
            best = (k, n)
    return best


# ---------------------------------------------------------------- outputs/

def _digest(path: str, size: int, budget: list) -> Optional[str]:
    want = size if size <= FULL_HASH_MAX else 2 * EDGE
    if want > budget[0]:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    h = hashlib.sha256(str(size).encode())
    try:
        with os.fdopen(fd, "rb") as f:
            if size <= FULL_HASH_MAX:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            else:
                h.update(f.read(EDGE))
                f.seek(-EDGE, os.SEEK_END)
                h.update(f.read(EDGE))
    except OSError:
        return None
    budget[0] -= want
    return h.hexdigest()


class Outputs:
    """New / substantially rewritten real files under outputs/ (see the module text)."""

    def __init__(self, root: Optional[Path]):
        self.root = Path(root) if root else None
        self.state: dict = {}      # rel path -> (size, mtime_ns, ctime_ns, ino, digest)
        self.seen: set = set()

    def _entries(self) -> list:
        if self.root is None:
            return []
        try:
            if stat.S_ISLNK(os.lstat(self.root).st_mode) or not os.path.isdir(self.root):
                return []   # a symlinked outputs/ is not followed
        except OSError:
            return []
        out, stack, n = [], [""], 0
        while stack and n < OUT_SCAN_MAX:
            rel = stack.pop()
            try:
                it = list(os.scandir(os.path.join(self.root, rel)))
            except OSError:
                continue
            for e in it:
                n += 1
                if n > OUT_SCAN_MAX:
                    break
                if e.name.startswith(".") or e.is_symlink():
                    continue
                r = os.path.join(rel, e.name)
                try:
                    if e.is_dir(follow_symlinks=False):
                        stack.append(r)
                    elif e.is_file(follow_symlinks=False) and not _TMP_NAME.search(e.name):
                        out.append((r, e.path, e.stat(follow_symlinks=False)))
                except OSError:
                    continue
        return out

    def _look(self, count: bool) -> bool:
        new, cur, budget = False, {}, [HASH_BUDGET]
        for rel, path, st in self._entries():
            key = (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
            old = self.state.get(rel)
            if old and old[:4] == key:
                cur[rel] = old
                continue
            if st.st_size <= 0:
                continue
            d = _digest(path, st.st_size, budget)
            if d is None:          # over this scan's budget, or gone: looked at again next time
                if old:
                    cur[rel] = old
                continue
            cur[rel] = key + (d,)
            if d not in self.seen:
                if count:
                    new = True
                if len(self.seen) < SEEN_MAX:
                    self.seen.add(d)
        self.state = cur
        return new

    def prime(self) -> None:
        self._look(False)

    def check(self) -> bool:
        return self._look(True)


# ---------------------------------------------------------------- the signals of one task, one round

class Signals:
    def __init__(self, tid: str, out_dir: Optional[Path] = None, clock: Callable[[], float] = time.monotonic,
                 state_of: Callable[[Optional[int]], Optional[str]] = proc_state):
        self.tid, self.clock, self.state_of = tid, clock, state_of
        self.outputs = Outputs(out_dir)
        self.queries: deque = deque()
        self.denied: deque = deque()
        self.cmds: deque = deque(maxlen=SEQ_MAX)   # (t, short hash), waits left out
        self.pending: dict = {}                    # call id -> is a task-API call
        self.counted: set = set()                  # call ids already counted (query / denied)
        self.stopped_run = 0
        self.proc_seen = False
        self.out_changed = False
        self.head: Optional[str] = None
        self.ready = False
        self.last_sent: Optional[dict] = None
        self.sent_at = -1e18

    def prime(self, head: Optional[str] = None) -> None:
        """Before the executor starts: outputs/ as it is now and the HEAD it starts from."""
        self.outputs.prime()
        self.head = head
        self.ready = True

    # -- agent output
    def _call(self, cid, query: bool, api: bool) -> None:
        t = self.clock()
        if query and (cid is None or ("q", cid) not in self.counted):
            self.queries.append(t)
            if cid is not None:
                self.counted.add(("q", cid))
        if api and cid is not None:
            if len(self.pending) >= PENDING_MAX:
                self.pending.pop(next(iter(self.pending)))
            self.pending[cid] = True

    def _result(self, cid, text: str) -> None:
        if cid is None or not self.pending.pop(cid, False) or ("d", cid) in self.counted:
            return
        if denied_text(text):
            self.denied.append(self.clock())
            self.counted.add(("d", cid))

    def _tool(self, cid, name, args) -> None:
        last = re.split(r"__|\.", str(name or ""))[-1]
        if isinstance(args, dict) and isinstance(args.get("command"), (str, list)) and \
                last.lower() in ("bash", "shell", "exec_command", "local_shell"):
            self._command(cid, args["command"])
            return
        query = last in QUERY_TOOLS and isinstance(args, dict) and args.get("task_id") == self.tid
        self._call(cid, query, bool(_TASK_TOOL.search(last)))

    def _command(self, cid, cmd) -> None:
        query = api = False
        argvs = simple_commands(cmd)
        waits = False
        for argv in argvs:
            q, a, w = classify_argv(argv, self.tid)
            query, api, waits = query or q, api or a, waits or w
        self._call(cid, query, api)
        if argvs and not waits:
            text = " ".join(" ".join(a) for a in argvs)
            self.cmds.append((self.clock(), hashlib.sha256(text.encode()).hexdigest()[:16]))

    def observe(self, kind: str, payload) -> None:
        if kind != "stdout" or not isinstance(payload, dict):
            return
        typ = payload.get("type")
        if typ in ("assistant", "user"):
            msg = payload.get("message")
            for b in msg.get("content") if isinstance(msg, dict) and isinstance(msg.get("content"), list) else []:
                if not isinstance(b, dict):
                    continue
                if typ == "assistant" and b.get("type") == "tool_use":
                    self._tool(b.get("id"), b.get("name"), b.get("input"))
                elif typ == "user" and b.get("type") == "tool_result":
                    self._result(b.get("tool_use_id"), _text_of(b.get("content")))
            return
        if typ == "item.completed" and isinstance(payload.get("item"), dict):   # codex exec --json
            item = payload["item"]
            cid = item.get("id")
            if cid is not None and ("i", cid) in self.counted:
                return
            if cid is not None:
                self.counted.add(("i", cid))
            if item.get("type") == "command_execution":
                self._command(cid, item.get("command"))
                self._result(cid, str(item.get("aggregated_output") or ""))
            elif item.get("type") == "mcp_tool_call":
                self._tool(cid, item.get("tool"), item.get("arguments"))
                self._result(cid, _text_of(item.get("result")) + "\n" + _text_of(item.get("error")))
            return
        msg = payload.get("msg")   # older codex protocol: begin / end paired by call_id
        if isinstance(msg, dict):
            mt, cid = msg.get("type"), msg.get("call_id")
            if mt == "exec_command_begin":
                self._command(cid, msg.get("command"))
            elif mt == "exec_command_end":
                self._result(cid, str(msg.get("aggregated_output") or msg.get("stdout") or "") + "\n" +
                             str(msg.get("stderr") or ""))
            elif mt == "mcp_tool_call_begin":
                inv = msg.get("invocation") if isinstance(msg.get("invocation"), dict) else {}
                self._tool(cid, inv.get("tool"), inv.get("arguments"))
            elif mt == "mcp_tool_call_end":
                self._result(cid, _text_of(msg.get("result")))

    # -- samples
    def sample(self, pid: Optional[int]) -> None:
        state = self.state_of(pid) if pid else None
        self.proc_seen = state is not None
        self.stopped_run = self.stopped_run + 1 if state == "T" else 0
        if self.ready and self.outputs.check():
            self.out_changed = True

    def _trim(self, t: float) -> None:
        for q in (self.queries, self.denied):
            while q and t - q[0] > WINDOW_S:
                q.popleft()
        while self.cmds and t - self.cmds[0][0] > WINDOW_S:
            self.cmds.popleft()

    def counts(self) -> dict:
        t = self.clock()
        self._trim(t)
        rounds, length = tail_cycle([h for _, h in self.cmds])
        return {"v": VERSION, "proc_seen": self.proc_seen, "proc_stopped": self.stopped_run > 0,
                "proc_stopped_samples": self.stopped_run, "self_queries": len(self.queries),
                "not_your_task": len(self.denied), "repeat_rounds": rounds if rounds > 1 else 0,
                "repeat_cycle": length if rounds > 1 else 0, "commands": len(self.cmds), "window_s": WINDOW_S}

    def report(self) -> Optional[dict]:
        """The payload to send now, or None: on any change, a new artifact, and every RESEND_S while non-zero."""
        c = self.counts()
        t = self.clock()
        busy = any(c[k] for k in ("proc_stopped_samples", "self_queries", "not_your_task", "repeat_rounds"))
        if not (self.out_changed or c != self.last_sent or (busy and t - self.sent_at >= RESEND_S)):
            return None
        out = dict(c, outputs_changed=self.out_changed)
        self.out_changed = False
        self.last_sent, self.sent_at = c, t
        return out
