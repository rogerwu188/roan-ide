"""The cleanup in its own process (2026-12-24, 示例工位/示例工位: a sweep ran inside the worker, filled its cgroup with file cache
and starved the heartbeat).

- The worker starts one `python -m worker.cleaner` per round (nice 19, ionice idle, in the ar-cleaner cgroup with
  memory.high 512M). All scanning, checking, deleting, slimming and keeping runs there.
- The child has no credentials and never talks to the server: posts, rescue uploads and progress are JSON lines on
  stdin/stdout, forwarded by the parent (which only relays).
- Before any directory goes the child asks the parent, which holds the directory meanwhile (worker/cleaning); a new
  order that would use it waits or takes a new one. If the parent is gone or does not answer within 30 s the child
  stops at once and deletes nothing more.
- A child that crashes or makes no progress for 5 minutes is ended by the parent with one logged reason; the next
  round tries again and taking orders is unaffected.
"""
import asyncio
import json
import os
import re
import shutil
import sys
import threading
import time
from concurrent.futures import Future
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NO_PROGRESS_S = 300
ANSWER_S = 30
STOP_GRACE_S = 2.0

SECRET_ENV = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|CREDENTIAL|PRIVATE|AUTH", re.I)
KEEP_ENV = {"PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "TMP", "TEMP", "LANG", "TZ", "SSH_AUTH_SOCK",
            "SSL_CERT_FILE", "SSL_CERT_DIR", "GH_CONFIG_DIR", "PYTHONPATH", "NO_PROXY"}


class CleanerError(Exception):
    pass


# ------------------------------------------------------------------ parent side

def child_env() -> dict:
    """What the cleaner may see: no credential of the worker, no local env file (worker.main reads it at import)."""
    env = {}
    for key, value in os.environ.items():
        if key in KEEP_ENV or key.startswith(("GIT_", "LC_", "XDG_", "AGENT_RUNTIME_")):
            if SECRET_ENV.search(key) and key != "SSH_AUTH_SOCK":
                continue
            env[key] = value
    env["AGENT_RUNTIME_ENV_FILE"] = os.devnull
    env["PYTHONUNBUFFERED"] = "1"
    return env


def child_command() -> list:
    """nice 19 and ionice idle where this machine has them; taskpolicy -b on macOS."""
    py = [sys.executable, "-m", "worker.cleaner"]
    if sys.platform == "darwin":
        return (["taskpolicy", "-b"] if shutil.which("taskpolicy") else []) + py
    pre = []
    if shutil.which("nice"):
        pre += ["nice", "-n", "19"]
    if shutil.which("ionice"):
        pre += ["ionice", "-c", "3"]
    return pre + py


def _reply(msg_id, ok, result=None, error=None) -> dict:
    row = {"type": "reply", "id": msg_id, "ok": ok}
    if result is not None:
        row["result"] = result
    if error is not None:
        row["error"] = error
    return row


def _upgrade_waits(worker) -> bool:
    """An upgrade found this idle machine cleaning up (Worker.cleanup_hold) and can go on once the round is over."""
    from worker.main import Worker
    return (Worker.upgrade_pending(worker) and getattr(worker, "upgrade_cleanup_since", None) is not None
            and not (getattr(worker, "upgrade_sweep", False)            # the round makes room for the upgrade itself
                     or getattr(worker, "upgrade_blocked", None) or Worker.upgrade_refused(worker)))


def _snapshot(worker, tmp_busy, op="") -> dict:
    """An upgrade that waits makes the ordinary round a short one, as an order does: 示例工位 came to 0.5.77, which repaired
    it, 15 minutes late (12-25)."""
    from worker import main as wmain
    running = [tid for tid in (getattr(worker, "running", None) or {}) if wmain.task_preserve.live(worker, tid)]
    busy = sorted(getattr(worker, "busy_dirs", ()) or ())
    running.extend(name for name in busy if name not in running and wmain.task_preserve.reserved(worker, name))
    try:
        orders = bool(running or wmain.Worker.parallel_work(worker) or getattr(worker, "maintenance", False)
                      or op == "round" and _upgrade_waits(worker))
    except Exception:
        orders = bool(running)
    return {"type": "state", "orders_running": orders,
            "busy_dirs": busy,
            "running": running, "tmp_busy": tmp_busy,
            "cut": bool(getattr(worker, "cleanup_cut", False))}        # Worker.cut_cleanup


async def _run(worker, op: str, *, quick=False, for_upgrade=False, command=None) -> dict:
    from worker import main as wmain, attachments

    loop = asyncio.get_running_loop()
    upgrade_short = (await asyncio.to_thread(wmain.Worker.upgrade_disk_short, worker)
                     if getattr(worker, "upgrade_sweep", False) else None)
    proc = await asyncio.create_subprocess_exec(
        *child_command(), cwd=str(ROOT), env=child_env(),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    holds = worker.__dict__.setdefault("cleanup_holds", {})
    next_hold = [0]
    write_lock = asyncio.Lock()
    last_progress = [time.monotonic()]
    done = loop.create_future()
    post_tasks = set()
    stopped = [False]
    hung = [None]

    async def send(obj) -> None:
        if proc.returncode is not None:
            return
        data = (json.dumps(obj, ensure_ascii=False, default=str) + "\n").encode()
        try:
            async with write_lock:
                proc.stdin.write(data)
                await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, RuntimeError, OSError):
            pass

    def release_hold(token) -> None:
        row = holds.pop(token, None)
        if not row:
            return
        cleaning = getattr(worker, "cleaning", None)
        if isinstance(cleaning, dict) and cleaning.get(row["name"]) is row["event"]:
            cleaning.pop(row["name"], None)
        row["event"].set()

    def release_all() -> None:
        for token in list(holds):
            release_hold(token)

    def finish(result=None, error=None) -> None:
        if done.done():
            return
        if error is not None:
            done.set_exception(error)
        else:
            done.set_result(result)

    async def handle_post(msg) -> None:
        try:
            r = await worker.post(msg.get("path"), msg.get("json"), **(msg.get("kw") or {}))
            body = {"status_code": r.status_code}
            try:
                body["json"] = r.json()
            except Exception:
                body["json"] = None
                body["text"] = getattr(r, "text", "")
            await send(_reply(msg["id"], True, body))
        except Exception as e:
            await send(_reply(msg["id"], False, error={"type": type(e).__name__, "message": str(e)[:300]}))

    async def handle_put(msg) -> None:
        try:
            def read():
                with open(msg["path"], "rb") as f:
                    f.seek(int(msg["offset"]))
                    return f.read(int(msg["length"]))
            data = await asyncio.to_thread(read)
            etag = await asyncio.to_thread(attachments._put, msg["url"], data, msg.get("mime"))
            await send(_reply(msg["id"], True, {"etag": etag}))
        except Exception as e:
            await send(_reply(msg["id"], False, error={"type": type(e).__name__, "message": str(e)[:300]}))

    def handle_delete(msg) -> None:
        # Fast and synchronous: the parent reserves the directory before it answers.
        name, path = msg.get("name"), msg.get("path")
        try:
            target = Path(path)
            inside = (".." not in target.parts and target != worker.work_root
                      and target.is_relative_to(worker.work_root))
        except (TypeError, ValueError):
            inside = False
        if not inside:
            asyncio.ensure_future(send(_reply(msg["id"], True, {"allow": False, "reason": "protected"})))
            return
        for token, row in holds.items():
            if row["name"] == name:
                asyncio.ensure_future(send(_reply(msg["id"], True, {"allow": True, "hold": token})))
                return
        cleaning = worker.__dict__.setdefault("cleaning", {})
        preparing = getattr(worker, "_cloud_preparing", {})
        if (wmain.task_preserve.reserved(worker, name) or name in cleaning or name in preparing
                or any(name in names for names, _ in preparing.values())
                or any(name in names for names in getattr(worker, "_cloud_readers", {}).values())):
            asyncio.ensure_future(send(_reply(msg["id"], True, {"allow": False, "reason": "running"})))
            return
        next_hold[0] += 1
        token = next_hold[0]
        event = asyncio.Event()
        cleaning[name] = event
        holds[token] = {"name": name, "event": event}
        asyncio.ensure_future(send(_reply(msg["id"], True, {"allow": True, "hold": token})))

    async def read_stdout() -> None:
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            last_progress[0] = time.monotonic()
            try:
                msg = json.loads(line)
            except ValueError:
                wmain.log(f"cleaner: unexpected output: {line[:200]!r}")
                continue
            kind = msg.get("type")
            if kind == "log":
                wmain.log(msg.get("text") or "")
            elif kind == "post":
                task = asyncio.create_task(handle_post(msg))
                post_tasks.add(task)
                task.add_done_callback(post_tasks.discard)
            elif kind == "put":
                task = asyncio.create_task(handle_put(msg))
                post_tasks.add(task)
                task.add_done_callback(post_tasks.discard)
            elif kind == "delete_request":
                handle_delete(msg)
            elif kind == "delete_done":
                release_hold(msg.get("hold"))
            elif kind == "progress":
                pass
            elif kind == "done":
                finish(msg.get("result") or {})
            elif kind == "error":
                finish(error=CleanerError(f"{msg.get('error')}: {msg.get('message')}"))
            elif kind == "stopped":
                finish({"stopped": True})
        if not done.done():
            finish(error=CleanerError(f"exited without a result (code {proc.returncode})"))

    async def read_stderr() -> None:
        tail = []
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            tail.append(line.decode(errors="replace").rstrip())
            if len(tail) > 20:
                tail.pop(0)
        if tail and not done.done():
            wmain.log("cleaner: stderr: " + " | ".join(tail)[:400])

    async def push_state() -> None:
        last = None
        while True:
            # Read the scratch registry and project tree off-loop, then take fresh lease state.
            try:
                busy = await asyncio.to_thread(wmain.Worker.tmp_busy_paths, worker)
            except Exception:
                busy = []
            snap = _snapshot(worker, [str(p) for p in busy], op)
            key = json.dumps({k: snap[k] for k in ("orders_running", "busy_dirs", "running", "tmp_busy", "cut")},
                             sort_keys=True)
            if key != last:
                last = key
                await send(snap)
            await asyncio.sleep(0.5)

    async def watch() -> None:
        while not done.done():
            await asyncio.sleep(1.0)
            if time.monotonic() - last_progress[0] > NO_PROGRESS_S and not done.done():
                hung[0] = f"no progress for {NO_PROGRESS_S}s"
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                finish(error=CleanerError(hung[0]))
                return

    snapshot = _snapshot(worker, [], op)
    start = {
        "type": "start", "op": op, "work_root": str(worker.work_root), "home": str(Path.home()),
        "worker_id": getattr(worker, "worker_id", None),
        "url": getattr(worker, "url", ""),  # same private recovery namespace as in-process sweeps
        "code_sha": (getattr(worker, "code", None) or {}).get("sha"),
        "quick": bool(quick),
        "cleanup_running": getattr(worker, "cleanup_running", None),
        "previous_report": getattr(worker, "cleanup_report", None),
        "state_dir": str(getattr(worker, "state_dir", None) or worker.work_root / ".state"),
        "space_seen": getattr(worker, "space_report", None) or getattr(worker, "space_seen", None),
        "busy_dirs": snapshot["busy_dirs"],
        "orders_running": snapshot["orders_running"],
        "running": snapshot["running"],
        "upgrade_sweep": bool(getattr(worker, "upgrade_sweep", False)),
        "upgrade_short": upgrade_short,
        "guard_cleaning": bool(getattr(worker, "guard_cleaning", False)),
        "guard_machine": getattr(worker, "guard_machine", None),
        "host": getattr(worker, "host", None),
        "tasks_only": wmain.machine_type.tasks_only(worker),
        "review_paused": bool(getattr(worker, "review_paused", False)),
        "swept_deep": bool(getattr(worker, "swept_deep", False)),
        "command": command,
    }
    await send(start)
    tasks = [asyncio.create_task(read_stdout()), asyncio.create_task(read_stderr()),
             asyncio.create_task(push_state()), asyncio.create_task(watch())]
    try:
        return await done
    finally:
        stopped[0] = True
        try:
            await send({"type": "stop"})
        except Exception:
            pass
        for task in tasks[1:]:
            task.cancel()
        for task in list(post_tasks):
            task.cancel()
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), STOP_GRACE_S)
            except asyncio.TimeoutError:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), 1.0)
                except (ProcessLookupError, asyncio.TimeoutError):
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
        release_all()
        for task in tasks:
            if not task.done():
                task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        except Exception:
            pass


async def run_round(worker, *, quick=False, for_upgrade=False) -> dict:
    return await _run(worker, "round", quick=quick, for_upgrade=for_upgrade)


async def run_confirmed(worker, command) -> dict:
    return await _run(worker, "confirm", command=command)


# ------------------------------------------------------------------ child side

class _State:
    def __init__(self):
        self.lock = threading.Lock()
        self.stopped = False
        self.reason = ""
        self.pending = {}
        self.next_id = 0
        self.pace = None
        self.cut = False        # the round is to end at its next safe point, with its report
        self.orders_running = False
        self.busy_dirs = set()
        self.running = {}
        self.tmp_busy = []
        self.write_lock = threading.Lock()
        self.proto = None
        self.last_progress = 0.0
        self.last_where = ""

    def send(self, obj) -> None:
        data = (json.dumps(obj, ensure_ascii=False, default=str) + "\n").encode()
        try:
            with self.write_lock:
                fd = self.proto
                view = memoryview(data)
                while view:
                    n = os.write(fd, view)
                    view = view[n:]
        except (OSError, TypeError):
            self.stop("parent gone")

    def stop(self, reason: str) -> None:
        with self.lock:
            if self.stopped:
                return
            self.stopped = True
            self.reason = reason
            pending, self.pending = self.pending, {}
        from worker import pace
        pace.stop()
        if self.pace is not None:
            self.pace.stopped = True
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(pace.Stopped())
        timer = threading.Timer(STOP_GRACE_S, lambda: os._exit(2))
        timer.daemon = True
        timer.start()

    def request(self, msg: dict) -> Future:
        fut = Future()
        with self.lock:
            if self.stopped:
                raise _stopped()
            self.next_id += 1
            msg = {**msg, "id": self.next_id}
            self.pending[self.next_id] = fut
        self.send(msg)
        return fut

    def reply(self, msg: dict) -> None:
        with self.lock:
            fut = self.pending.pop(msg.get("id"), None)
        if fut is not None and not fut.done():
            fut.set_result(msg)


def _stopped():
    from worker import pace
    return pace.Stopped()


def _read_stdin(state: _State, stream) -> None:
    while True:
        line = stream.readline()
        if not line:
            state.stop("parent gone")
            return
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "reply":
            state.reply(msg)
        elif kind == "state":
            with state.lock:
                state.orders_running = bool(msg.get("orders_running"))
                state.busy_dirs.clear()
                state.busy_dirs.update(msg.get("busy_dirs") or ())
                state.running.clear()
                state.running.update(dict.fromkeys(msg.get("running") or (), None))
                state.tmp_busy = list(msg.get("tmp_busy") or ())
                state.cut = state.cut or bool(msg.get("cut"))
            if state.cut and state.pace is not None:
                state.pace.stopped = True
        elif kind == "stop":
            state.stop("asked to stop")


def _child_log(state: _State, text: str) -> None:
    state.send({"type": "log", "text": str(text)[:4000]})


def _progress(state: _State, pace) -> None:
    if state.pace is None:
        state.pace = pace
    if state.cut:
        pace.stopped = True
    now = time.monotonic()
    if now - state.last_progress >= 0.5 or pace.where != state.last_where:
        state.last_progress, state.last_where = now, pace.where
        state.send({"type": "progress", "where": pace.where, "seen": pace.seen})


def _delete_factory(state: _State, root):
    from worker.clean_policy import Keep, snapshot_keep, snapshot_pending
    from worker import clean_policy, pace
    local = threading.local()

    class _Deleting:
        def __init__(self, path: Path):
            self.path, self.token, self.sent = Path(path), None, False

        def __enter__(self):
            if state.stopped:
                raise pace.Stopped()
            active = getattr(local, "active", None)
            if active is None:
                local.active = active = []
            if active:            # already inside an approved directory removal (its children, its staging)
                active.append(None)
                return self
            if snapshot_pending(root, self.path):
                raise snapshot_keep(clean_policy.CURRENT.get(), self.path)
            fut = state.request({"type": "delete_request", "name": self.path.name, "path": str(self.path)})
            try:
                msg = fut.result(timeout=ANSWER_S)
            except Exception:
                state.stop("no answer from the parent")
                raise pace.Stopped() from None
            if not msg.get("ok"):
                state.stop("bad reply from the parent")
                raise pace.Stopped()
            result = msg.get("result") or {}
            if not result.get("allow"):
                raise Keep("running", f"{self.path.name}: in use by a running task")
            self.token, self.sent = result.get("hold"), True
            active.append(self.path)
            # An order can start and finish between the initial check and the
            # reservation. Recheck while the parent is holding this directory.
            if snapshot_pending(root, self.path):
                self.__exit__(None, None, None)
                raise snapshot_keep(clean_policy.CURRENT.get(), self.path)
            return self

        def __exit__(self, *exc):
            active = getattr(local, "active", None)
            if active:
                active.pop()
            if self.sent:
                state.send({"type": "delete_done", "hold": self.token})
            return False

    return _Deleting


def _child_host(state: _State, start: dict):
    from worker import main as wmain, pace, clean_policy

    w = object.__new__(wmain.Worker)
    w.work_root = Path(start["work_root"])
    w.busy_dirs = state.busy_dirs
    w.cleaning = {}
    w.running = state.running
    w.cleanup_policy = None
    w.cleanup_running = start.get("cleanup_running")
    w.cleanup_id = None
    w.cleanup_report = start.get("previous_report")
    w.state_dir = Path(start.get("state_dir") or w.work_root / ".state")
    w.space_seen = start.get("space_seen")
    w.cleanup_failed = False
    w.cleanup_partial = False
    w.cleanup_go_on = False
    w.cleanup_tight = False
    w.cleanup_ended_at = float("-inf")
    w.last_cleanup_at = float("-inf")
    w.last_quick_at = float("-inf")
    w.review_paused = bool(start.get("review_paused", False))
    w.swept_deep = bool(start.get("swept_deep", False))
    w.upgrade_sweep = bool(start.get("upgrade_sweep", False))
    if "_upgrade_short" in start:
        w._upgrade_short = start.get("upgrade_short")
    w.guard_active = False
    w.guard_cleaning = bool(start.get("guard_cleaning", False))
    w.guard_archived = set()
    w.guard_machine = start.get("guard_machine")
    w.host = start.get("host")
    w.tasks_only = start.get("tasks_only", False)
    w.worker_id = start.get("worker_id")
    w.url = start.get("url", "")
    w.code = {"sha": start["code_sha"]} if start.get("code_sha") else None
    w.stopping = False
    w.control = None
    w.http = None
    w.tracker = None
    w.tmp_busy_paths = lambda: [Path(p) for p in state.tmp_busy]
    w.orders_running = lambda: bool(state.orders_running)
    w.maintenance_busy = lambda: state.stopped or bool(state.orders_running)

    async def child_post(path, json=None, **kw):
        import httpx
        if state.stopped:
            raise pace.Stopped()
        fut = state.request({"type": "post", "path": path, "json": json, "kw": kw})
        try:
            msg = await asyncio.wrap_future(fut)
        except pace.Stopped:
            raise
        except Exception as e:
            raise httpx.HTTPError(f"parent post failed: {type(e).__name__}") from None
        if not msg.get("ok"):
            err = msg.get("error") or {}
            raise httpx.HTTPError(f"{err.get('type', 'error')}: {err.get('message', '')}")
        body = msg.get("result") or {}
        status = int(body.get("status_code", 500))
        request = httpx.Request("POST", "http://cleaner.invalid" + str(path))
        if body.get("json") is not None:
            return httpx.Response(status, json=body["json"], request=request)
        return httpx.Response(status, text=body.get("text") or "", request=request)

    def put_file(url, path, offset, length, mime):
        from worker import attachments
        if state.stopped:
            raise pace.Stopped()
        fut = state.request({"type": "put", "url": url, "path": path, "offset": int(offset),
                             "length": int(length), "mime": mime})
        try:
            msg = fut.result(timeout=600)
        except Exception:
            state.stop("no answer from the parent")
            raise pace.Stopped() from None
        if not msg.get("ok"):
            err = msg.get("error") or {}
            raise attachments.AttachmentError("OUTPUT_UPLOAD", f"{err.get('type', 'error')}", True)
        return (msg.get("result") or {}).get("etag", "")

    w.post = child_post
    w.put_file = put_file
    wmain.log = lambda text: _child_log(state, text)
    pace.PROGRESS = lambda p: _progress(state, p)
    pace.DELETE = _delete_factory(state, w.work_root)
    return w


def _result(w) -> dict:
    return {
        "report": w.cleanup_report,
        "cleanup_failed": bool(getattr(w, "cleanup_failed", False)),
        "cleanup_partial": bool(getattr(w, "cleanup_partial", False)),
        "cleanup_go_on": bool(getattr(w, "cleanup_go_on", False)),
        "cleanup_tight": bool(getattr(w, "cleanup_tight", False)),
        "review_paused": bool(getattr(w, "review_paused", False)),
        "swept_deep": bool(getattr(w, "swept_deep", False)),
    }


async def _child_main() -> int:
    proto = os.dup(1)
    os.dup2(2, 1)                 # stray prints go to stderr; stdout is the protocol
    sys.stdout = sys.stderr
    state = _State()
    state.proto = proto
    # A daemon blocked on sys.stdin.buffer can abort Python during shutdown
    # while it tries to lock stdin. Give the reader its own buffer, including
    # the initial line, so any read-ahead stays on the same stream.
    stream = os.fdopen(os.dup(sys.stdin.fileno()), "rb")
    first = stream.readline()
    if not first:
        return 2
    try:
        start = json.loads(first)
    except ValueError:
        return 2
    if start.get("type") != "start":
        return 2
    with state.lock:
        state.orders_running = bool(start.get("orders_running"))
        state.busy_dirs = set(start.get("busy_dirs") or ())
        state.running.update(dict.fromkeys(start.get("running") or (), None))
    threading.Thread(target=_read_stdin, args=(state, stream), daemon=True).start()

    from common import shield
    from worker import main as wmain, pace, deep_cleanup
    shield.cleaner_group()
    try:
        os.setpriority(os.PRIO_PROCESS, 0, 19)
    except (AttributeError, OSError):
        pass
    w = _child_host(state, start)
    try:
        if start.get("op") == "confirm":
            command = start.get("command") or {}
            report = getattr(w, "cleanup_report", None) or {}
            if not command.get("reviewed"):
                raise CleanerError("outside work root")
            from worker import cleanup_audit
            with cleanup_audit.sweep(w, "confirmed"):
                result = await pace.run(deep_cleanup.confirm_delete, report.get("deep"), command,
                                        Path(start["home"]), w.work_root, w.busy_paths)
            state.send({"type": "done", "result": {"confirmed": result}})
            return 0
        await w._cleanup_once(quick=bool(start.get("quick")))
        state.send({"type": "done", "result": _result(w)})
        return 0
    except pace.Stopped:
        state.send({"type": "stopped"})
        return 3
    except BaseException as e:
        state.send({"type": "error", "error": type(e).__name__, "message": str(e)[:300]})
        return 1


def main() -> int:
    try:
        return asyncio.run(_child_main())
    except BaseException as e:
        print(f"cleaner: {type(e).__name__}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    from worker import pace
    pace.one_cpu()
    code = main()
    sys.stderr.flush()
    os._exit(code)   # the thread that waits on stdin would make a normal exit of the interpreter abort (code -6)
