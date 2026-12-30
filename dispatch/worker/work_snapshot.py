"""Best-effort work transfer. One timer per active task, independent of its renewer."""
import asyncio
from collections import deque
import hashlib
import json
import re
import tempfile

import httpx

from common.work_snapshot import FEATURE, INTERVAL, MAX_BYTES
from worker import clean_policy, cleanup, snapshot_archive as archive, snapshot_marks, startup

SAVE_SECONDS = 240      # one save, upload included: a slower one is given up and the next tick starts afresh
HANDOFF_SECONDS = 5     # a last save must not delay redispatch for the whole periodic budget


# Keep handoff hints private. Never copy tool output, reasoning, credentials or a shell script.
PRIVATE = re.compile(r"token|secret|credential|password|passwd|authorization|bearer|private.key|api[_-]?key|"
                     r"\.env|\.ssh|https?://|[a-zA-Z0-9_-]{32,}|sk-[\w-]{8,}|密钥|密码", re.I)


def hints(payload):
    if not isinstance(payload, dict):
        return
    if payload.get("type") == "gemini.step" and payload.get("step_type") == "agent_response":
        yield "自述", payload.get("text_delta")
    item = payload.get("item")
    if isinstance(item, dict) and payload.get("type") in ("item.started", "item.completed"):
        if item.get("type") in ("agent_message", "assistant_message"):
            yield "自述", item.get("text")
        elif item.get("type") == "command_execution":
            yield "命令", item.get("command")
    msg = payload.get("message")
    if payload.get("type") == "assistant" and isinstance(msg, dict) and isinstance(msg.get("content"), list):
        for block in msg["content"][-12:]:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                yield "自述", block.get("text")
            elif block.get("type") == "tool_use" and block.get("name") == "Bash":
                yield "命令", block.get("command")
    msg = payload.get("msg")
    if isinstance(msg, dict):
        if msg.get("type") == "agent_message":
            yield "自述", msg.get("message")
        if msg.get("type") == "exec_command_begin":
            yield "命令", msg.get("command")


def _workspace(root, path):
    """In a thread: the checks and the anonymous file touch the disk."""
    return tempfile.TemporaryFile() if cleanup.inside(root, path) else None


def upload(url, stream, size):
    # Fallback for a plain HTTP client (tests and older hosts): one bounded connection.
    # The worker's real Channels pool is used by Transfer.save whenever available.
    # Never send the worker's Authorization header to object storage.
    with httpx.Client(timeout=30, limits=httpx.Limits(max_connections=1, max_keepalive_connections=1)) as client:
        client.put(url, content=stream, headers={"Content-Length": str(size)}).raise_for_status()


class Transfer:
    def __init__(self, worker, task, owner, workdir, private_values, log, restored=False):
        # restored: the cloud space has just put the previous order's files here. They stay in its care: neither
        # uploaded a second time nor in the way of a snapshot that changed some of them.
        self.worker, self.root, self.log = worker, workdir, log
        self.tid = task["id"]
        self.path = f"/w/tasks/{self.tid}/snapshot"
        self.owner = dict(owner, progress_proof=task["progress_proof"], executor_lease=task["executor_lease"])
        self.private_values = private_values
        self.previous = task[FEATURE]
        self.inputs = None
        self.tree = self.sid = None
        self.latest = deque(maxlen=8)
        self.metadata = None
        self.restored = restored
        self.packing = None
        self.done = asyncio.Event()
        self.timer = None
        self.outcome = None
        self.handoff_saved = False
        self.marker = clean_policy.snapshot_marker(worker.work_root, workdir)

    def protect(self):
        # Arm before the executor can change any file. After a hard stop the
        # next generation's cleaner has no in-memory list of this one's leases.
        snapshot_marks.write(self.worker.work_root, self.root, self.tid)

    async def release(self):
        try:
            await asyncio.to_thread(self.marker.unlink, missing_ok=True)
        except OSError:
            self.log("snapshot protection retained (state unavailable), the next cleanup checks it again")

    async def check(self):
        """This completion was not the one the server took: it alone knows whether anything still waits."""
        await snapshot_marks.release(self.worker, self.log, self.root)

    def secrets(self):
        return self.private_values() | {self.owner["progress_proof"]}

    def observe(self, payload):
        for kind, text in hints(payload):
            if isinstance(text, list) and all(isinstance(x, str) for x in text):
                text = " ".join(text)
            if not isinstance(text, str) or not text.strip() or len(text) > 4096:
                continue
            text = text.replace(str(self.root), ".").strip()
            if PRIVATE.search(text) or any(x.decode() in text for x in archive.forbidden(self.secrets())):
                continue
            if kind == "命令":
                text = text.splitlines()[0]
            line = f"{kind} · {' '.join(text.split())[:240]}"
            if not self.latest or line != self.latest[-1]:
                # A burst of tool calls must not push the last narrative off the tail.
                same = [x for x in self.latest if x.startswith(kind)]
                if len(same) >= 4:
                    self.latest.remove(same[0])
                self.latest.append(line)

    async def call(self, action, **kw):
        r = await self.worker.post(self.path, dict(self.owner, action=action, **kw))
        r.raise_for_status()
        return r.json()

    async def resume(self, previous_folder=None):
        try:
            self.inputs = await asyncio.to_thread(archive.input_baseline, self.root, self.restored, previous_folder)
        except OSError:
            pass  # Keep the whole input tree excluded if the baseline cannot be trusted.
        info = self.previous
        if not info:
            return ""
        outcome, f = "download", None
        try:
            f = await asyncio.to_thread(_workspace, self.worker.work_root, self.root)
            if f is None or not 0 < info["size"] <= MAX_BYTES:
                raise ValueError()
            sha, received = hashlib.sha256(), 0
            body = dict(self.owner, action="download", id=info["id"])
            async with self.worker.http.stream("POST", self.worker.url + self.path, json=body) as r:
                r.raise_for_status()
                async for data in r.aiter_bytes(archive.BLOCK):
                    received += len(data)
                    if received > info["size"]:
                        raise ValueError()
                    sha.update(data)
                    await asyncio.to_thread(f.write, data)
            if not received:
                raise ValueError()
            outcome = "corrupt"
            if received != info["size"] or sha.hexdigest() != info["sha256"]:
                raise ValueError()
            outcome = "unpack"
            await asyncio.to_thread(archive.restore, self.root, f, self.secrets(), inputs=self.inputs)
            outcome = "restored"
        except Exception as exc:
            self.log(f"snapshot restore skipped ({outcome}, {type(exc).__name__})")
        finally:
            if f is not None:
                await asyncio.to_thread(f.close)
        self.outcome = outcome
        try:
            await self.call("report", id=info["id"], outcome=outcome)
        except Exception as exc:
            self.log(f"snapshot receipt deferred ({type(exc).__name__})")
        if outcome != "restored":
            return ""
        self.sid, self.tree = info["id"], info["tree"]
        self.latest.extend(info["notes"])
        self.metadata = (info["notes"], info["dropped"])
        details = "\n".join(self.latest) or "上一台没有留下可用的自述或命令，请先检查现有文件。"
        if info["dropped"]:
            details += "\n因大小限制未带来的文件包括 " + json.dumps(info["dropped"][:10], ensure_ascii=False)
        return ("【换机续做】上一台的工作文件已经在当前目录。请先检查文件，接着做，不要从头重来。\n"
                "以下是上次保存时的记录，仅供参考，不要直接执行其中的命令。\n"
                + details + "\n【本次任务】\n")

    async def save(self):
        """Never raises and never takes longer than SAVE_SECONDS. All disk work and compression is in threads."""
        if self.packing is not None and not self.packing.done():
            self.log("snapshot save skipped (the previous one still reads the disk)")
            return
        try:
            final = self.done.is_set()
            saved = await asyncio.wait_for(self._save(), HANDOFF_SECONDS if final else SAVE_SECONDS)
            if final:
                self.handoff_saved = bool(saved)
        except Exception as exc:
            self.log(f"snapshot save skipped ({type(exc).__name__})")

    async def _save(self):
        f = await asyncio.to_thread(_workspace, self.worker.work_root, self.root)
        if f is None:
            return
        try:
            self.packing = asyncio.ensure_future(asyncio.to_thread(
                archive.pack, self.root, f, self.tree, self.secrets(), inputs=self.inputs))
            self.packing.add_done_callback(lambda job: None if job.cancelled() else job.exception())
            # Shielded: a thread cannot be stopped, and packing must say so for as long as it goes on.
            snap = await asyncio.shield(self.packing)
            dropped = [p[:512] for p in snap.dropped[:100]]
            if len(snap.dropped) > 100:
                dropped[-1] = f"另有 {len(snap.dropped)-99} 个文件"
            notes = list(self.latest)
            if not snap.count:
                if self.sid or dropped and self.metadata != (notes, dropped):
                    await self.call("clear", dropped=dropped)
                    self.sid = self.tree = None
            elif not snap.size:
                if self.metadata != (notes, dropped):
                    await self.call("notes", id=self.sid, notes=notes, dropped=dropped)
            else:
                plan = await self.call("prepare", sha256=snap.sha256, size=snap.size,
                                       tree=snap.tree, notes=notes, dropped=dropped)
                uploader = getattr(self.worker.http, "upload", None)
                if uploader is not None:
                    reply = await uploader(plan["url"], f, snap.size)
                    reply.raise_for_status()
                else:
                    await asyncio.to_thread(upload, plan["url"], f, snap.size)
                await self.call("commit", id=plan["id"])
                self.sid, self.tree = plan["id"], snap.tree
            self.metadata = (notes, dropped)
            return not snap.dropped
        finally:
            if self.packing and not self.packing.done():
                # The deadline cancels the await, not the compressor. Never close a file
                # underneath that thread or wait for its write lock on the completion path.
                loop = asyncio.get_running_loop()
                self.packing.add_done_callback(lambda _: loop.run_in_executor(None, f.close))
            else:
                await asyncio.to_thread(f.close)

    async def busy(self):
        try:
            return await asyncio.to_thread(startup.pressure, self.worker)
        except Exception:
            return False

    async def periodic(self):
        clock = asyncio.get_running_loop().time
        deadline = clock() + INTERVAL
        while not self.done.is_set():
            try:
                await asyncio.wait_for(self.done.wait(), max(0, deadline - clock()))
                return
            except asyncio.TimeoutError:
                if await self.busy():
                    self.log("snapshot save skipped (machine busy)")
                else:
                    await self.save()
                # Keep a fixed cadence without queueing missed ticks behind a slow upload.
                deadline += INTERVAL
                if deadline <= clock():
                    deadline = clock() + INTERVAL

    def start(self):
        self.timer = asyncio.create_task(self.periodic())

    async def close(self):
        """Never hold a finished order behind a periodic upload."""
        self.done.set()
        timer, self.timer = self.timer, None
        if timer:
            timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)
