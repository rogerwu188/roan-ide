"""The worker's own credential stays out of a task's reach and out of what the worker sends.

(A) the agent's environment has no AGENT_RUNTIME_* (the worker token among them); everything else is kept.
(B) for real: a server and a worker; the (stand-in) agent prints its whole environment and also echoes a
    string equal to the worker's token (as if it had found it some other way): the task's result and events
    hold neither; the task still succeeds. An output file that contains the token is not uploaded.
(C) no adapter, or one that does not start: the worker's task code is run directly against a recording server
    stand-in; every body it sends (events, result, error text and code, registration, heartbeat) is masked,
    and so is its log.
Every credential here is made up for the test.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from adapters import base

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def tmp(tmp_path, monkeypatch):
    global TMP
    TMP = tmp_path
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path / "work"))


def test_agent_environment() -> None:
    old = dict(os.environ)
    os.environ.update({"AGENT_RUNTIME_WORKER_TOKEN": "wt-not-real-0123456789abcdef", "AGENT_RUNTIME_API_KEY": "ak-not-real-0123456789",
                       "AGENT_RUNTIME_SERVER_URL": "http://x.invalid", "OPENAI_API_KEY": "the-agents-own-key", "KEEP_ME": "1"})
    try:
        env = base.agent_env({"PATH": "/envs/x/bin:/usr/bin", "VIRTUAL_ENV": "/envs/x"})
        assert not [k for k in env if k.startswith("AGENT_RUNTIME_")], [k for k in env if k.startswith("AGENT_RUNTIME_")]
        assert env["OPENAI_API_KEY"] == "the-agents-own-key" and env["KEEP_ME"] == "1" and env["HOME"] == os.environ["HOME"]
        assert env["PATH"] == "/envs/x/bin:/usr/bin" and env["VIRTUAL_ENV"] == "/envs/x"
        assert base.own_secrets() == {"wt-not-real-0123456789abcdef", "ak-not-real-0123456789"}, base.own_secrets()
        got = base.scrub({"text": "token is wt-not-real-0123456789abcdef!", "n": [1, "ak-not-real-0123456789"]}, set() | base.own_secrets())
        assert "not-real" not in json.dumps(got) and got["text"] == f"token is {base.CREDENTIAL}!", got
    finally:
        os.environ.clear()
        os.environ.update(old)
    print("agent environment: no AGENT_RUNTIME_* at all, the agent's own variables kept; the worker's credentials are masked in what it sends")


def test_output_files() -> None:
    """Output files: what is scanned, what is hashed and what is uploaded are the same bytes: one snapshot."""
    import asyncio
    import hashlib
    from worker import attachments as att
    tok = "wt-synthetic-" + "fedcba9876543210" * 2
    os.environ["AGENT_RUNTIME_WORKER_TOKEN"] = tok
    PART = 256 * 1024
    try:
        wd = TMP / "work-o" / "t_1"
        out = wd / "outputs"
        out.mkdir(parents=True)
        snap_dir = wd.parent / ".ar-meta" / "snapshots"
        clean_small = b"nothing here\n" * 10
        clean_big = bytes(range(256)) * 4096 + b"tail"                    # 1 MiB + 4: five parts of 256 KiB
        (out / "a-small.txt").write_bytes(clean_small)
        (out / "b-big.bin").write_bytes(clean_big)
        (out / "c-leak.txt").write_text(f"report: {tok}\n")
        (out / "d-edge.bin").write_bytes(b"x" * ((1 << 20) - 5) + tok.encode() + b"y" * 100)   # across a read boundary
        (out / "e-huge.bin").write_bytes(b"z" * (3 * 1024 * 1024))                              # over the cap below
        os.symlink("/etc/hostname", out / "f-link.txt")
        announced, put, said, named_while_open = {}, {}, [], []

        class R:
            def __init__(self, code, body):
                self.status_code, self._b = code, body
            def json(self):
                return self._b

        def tamper(name: str) -> None:
            """What a process left behind by the task could do once the worker has looked at the file."""
            (out / name).write_bytes(f"swapped in later: {tok}\n".encode() * 50000)

        async def post(path, body):
            named_while_open.extend(x.name for x in snap_dir.iterdir())
            if path.endswith("/attachments"):
                name = body["name"]
                announced[name] = (body["size"], body["sha256"])
                tamper(name)                                  # after the check, before any byte is uploaded
                up = {"multipart": True, "parts": -(-body["size"] // PART), "part_size": PART} if body["size"] > PART \
                    else {"url": f"http://s.invalid/{name}"}
                return R(201, {"id": "a_" + name, "name": name, "upload": up})
            if path.endswith("/parts"):
                name = path.split("/attachments/a_")[1].split("/")[0]
                tamper(name)                                  # and again between the parts
                return R(200, {"urls": {str(n): f"http://s.invalid/{name}?part={n}" for n in body["numbers"]}})
            return R(200, {})

        async def emit(kind, payload):
            said.append(payload)

        def fake_put(url, data, mime):
            name = url.split("/")[-1].split("?")[0]
            part = int(url.partition("?part=")[2] or 1)     # parts go up side by side, in any order
            put.setdefault(name, {})[part] = bytes(data)
            return "etag"
        real_put, att._put = att._put, fake_put
        try:
            done = asyncio.run(att.upload_outputs(wd, post, "t_1", "w", 2 * 1024 * 1024, emit))
        finally:
            att._put = real_put
        assert [d["name"] for d in done] == ["a-small.txt", "b-big.bin"], done
        # one piece: exactly the bytes that were checked, with the size and hash that were announced
        assert put["a-small.txt"] == {1: clean_small}
        assert announced["a-small.txt"] == (len(clean_small), hashlib.sha256(clean_small).hexdigest())
        # in parts: the same, every part within the part size, although the file was replaced before each part
        parts = [put["b-big.bin"][i] for i in sorted(put["b-big.bin"])]
        assert len(parts) == 5 and all(len(x) <= PART for x in parts) and b"".join(parts) == clean_big
        assert announced["b-big.bin"] == (len(clean_big), hashlib.sha256(clean_big).hexdigest())
        assert tok.encode() not in b"".join(x for v in put.values() for x in v.values()), "nothing swapped in was uploaded"
        assert sorted(put) == ["a-small.txt", "b-big.bin"]
        skipped = {x["name"]: x["skipped"] for x in said if x.get("skipped")}
        assert skipped == {"c-leak.txt": "contains this worker's credential", "d-edge.bin": "contains this worker's credential",
                           "e-huge.bin": "too large"}, skipped       # (the link is not listed as a file at all)
        assert named_while_open == [] and list(snap_dir.iterdir()) == [], "the snapshot has no name and leaves nothing"
        # the snapshot itself: one pass, never more than 1 MiB at a time; a link is not followed; over the cap -> None
        sizes, real_read = [], os.read
        os.read = lambda fd, n: (sizes.append(n), real_read(fd, n))[1]
        try:
            (out / "g.bin").write_bytes(clean_big)
            s = att.snapshot(out / "g.bin", 1 << 30, snap_dir)
        finally:
            os.read = real_read
        assert max(sizes) <= 1 << 20 and (s.size, s.sha256, s.holds_secret) == (len(clean_big), hashlib.sha256(clean_big).hexdigest(), False)
        (out / "g.bin").write_bytes(b"changed")
        assert s.read(0, s.size) == clean_big and s.read(PART, 10) == clean_big[PART:PART + 10]
        s.close()
        assert att.snapshot(out / "g.bin", 3, snap_dir) is None
        try:
            att.snapshot(out / "f-link.txt", 1 << 20, snap_dir)
            raise AssertionError("a link was followed")
        except OSError:
            pass
        # -- something that is not a regular file is refused at once (a pipe with no writer would block an open)
        import errno
        import threading
        os.mkfifo(out / "h-pipe")
        sock = __import__("socket").socket(__import__("socket").AF_UNIX)
        with tempfile.TemporaryDirectory(prefix="ar-") as short:   # a socket path has about 100 bytes
            (Path(short) / "o").symlink_to(out)
            sock.bind(str(Path(short) / "o" / "i-sock"))
        (out / "j-dir").mkdir()
        for name in ("h-pipe", "i-sock", "j-dir", "f-link.txt", "no-such-file"):
            got, t0 = [], time.time()
            def take(n=name):
                try:
                    att.snapshot(out / n, 1 << 20, snap_dir)
                    got.append("taken")
                except att.SourceError:
                    got.append("refused")
                except Exception as e:
                    got.append(type(e).__name__)
            th = threading.Thread(target=take, daemon=True)
            th.start()
            th.join(5)
            assert not th.is_alive() and got == ["refused"] and time.time() - t0 < 2, (name, got, th.is_alive())
        sock.close()
        # a regular file swapped for a pipe after it was listed: still refused at once, the others still go
        (out / "g.bin").unlink()
        os.mkfifo(out / "g.bin")
        real_snapshot = att.snapshot
        said.clear(); put.clear()
        t0 = time.time()
        att._put = fake_put
        try:
            for f in ("a-small.txt", "b-big.bin"):
                (out / f).write_bytes(clean_small)
            done = asyncio.run(att.upload_outputs(wd, post, "t_1", "w", 2 * 1024 * 1024, emit))
        finally:
            att._put = real_put
        # a folder in outputs/ is delivered as one zip; the pipes and the socket beside it are not
        assert time.time() - t0 < 5 and [d["name"] for d in done] == ["a-small.txt", "b-big.bin", "j-dir.zip"], (
            done, time.time() - t0)
        assert not any(x.get("name") in ("h-pipe", "i-sock", "j-dir", "g.bin") and not x.get("skipped") for x in said)
        os.unlink(out / "g.bin"); os.unlink(out / "h-pipe"); os.unlink(out / "i-sock"); (out / "j-dir").rmdir()

        # -- the snapshot volume: full, or not writable, is named as that; never as an unreadable source
        (out / "g.bin").write_bytes(clean_big)
        class Full:
            def __init__(self, f, code, after):
                self.f, self.code, self.left = f, code, after
            def write(self, b):
                if self.left <= 0:
                    raise OSError(self.code, os.strerror(self.code))
                self.left -= 1
                return self.f.write(b)
            def __getattr__(self, n):
                return getattr(self.f, n)
        import tempfile as tf
        real_tmp = tf.TemporaryFile
        for code, want in ((errno.ENOSPC, "OUTPUT_DISK_FULL"), (errno.EDQUOT, "OUTPUT_DISK_FULL"), (errno.EIO, "OUTPUT_SNAPSHOT")):
            tf.TemporaryFile = lambda *a, **k: Full(real_tmp(*a, **k), code, 1)     # the second write fails
            try:
                att.snapshot(out / "g.bin", 1 << 30, snap_dir)
                raise AssertionError("no error")
            except att.AttachmentError as e:
                assert e.code == want and str(snap_dir) in str(e) and not isinstance(e, OSError), (code, e.code, str(e))
            finally:
                tf.TemporaryFile = real_tmp
        def no_room(*a, **k):
            raise OSError(errno.ENOSPC, "No space left on device")
        tf.TemporaryFile = no_room                                                  # not even created
        said.clear(); put.clear()
        try:
            asyncio.run(att.upload_outputs(wd, post, "t_1", "w", 2 * 1024 * 1024, emit))
            raise AssertionError("no error")
        except att.AttachmentError as e:
            assert e.code == "OUTPUT_DISK_FULL" and "AGENT_RUNTIME_SNAPSHOT_DIR" in str(e), (e.code, str(e))
        finally:
            tf.TemporaryFile = real_tmp
        assert put == {} and not any(x.get("skipped") == "not a readable regular file" for x in said), said
        assert list(snap_dir.iterdir()) == [], "a snapshot cut short leaves nothing"
        # for real, where the system offers a full device
        if os.path.exists("/dev/full"):
            class DevFull:
                def __init__(self, *a, **k):
                    self.f = open("/dev/full", "wb", buffering=0)
                def write(self, b):
                    return self.f.write(b)
                def __getattr__(self, n):
                    return getattr(self.f, n)
            tf.TemporaryFile = DevFull
            try:
                att.snapshot(out / "g.bin", 1 << 30, snap_dir)
                raise AssertionError("no error")
            except att.AttachmentError as e:
                assert e.code == "OUTPUT_DISK_FULL", e.code
            finally:
                tf.TemporaryFile = real_tmp
        # another volume for the snapshots (a machine short of space on its work volume)
        other = TMP / "other-volume" / "snaps"
        os.environ["AGENT_RUNTIME_SNAPSHOT_DIR"] = str(other)
        try:
            assert att.snapshot_dir(wd) == other
            said.clear(); put.clear()
            att._put = fake_put
            seen = []
            real_snap = att.snapshot
            att.snapshot = lambda p_, m, w_: (seen.append(w_), real_snap(p_, m, w_))[1]
            try:
                done = asyncio.run(att.upload_outputs(wd, post, "t_1", "w", 2 * 1024 * 1024, emit))
            finally:
                att._put, att.snapshot = real_put, real_snap
            assert set(seen) == {other} and other.is_dir() and list(other.iterdir()) == [] and [d_["name"] for d_ in done] == ["g.bin"], (seen, done)
        finally:
            os.environ.pop("AGENT_RUNTIME_SNAPSHOT_DIR")
        assert att.snapshot_dir(wd) == snap_dir
        print("output files, edges: a pipe / socket / directory / link / missing file is refused at once (no waiting), "
              "and a pipe left among the outputs does not hold up the other files; a full or failing snapshot volume is OUTPUT_DISK_FULL / "
              "OUTPUT_SNAPSHOT, not an unreadable source, and uploads nothing; AGENT_RUNTIME_SNAPSHOT_DIR moves the snapshots")
    finally:
        os.environ.pop("AGENT_RUNTIME_WORKER_TOKEN", None)
    print("output files: scanned, hashed and uploaded from one unnamed snapshot (single upload and in parts; the file "
          "replaced after the check and between parts changes nothing); with the credential -> skipped; over the cap "
          "-> skipped; a link is not followed; at most 1 MiB read at a time")


FAKE_CLAUDE = r'''#!/bin/sh
cat > /dev/null
vars=$(env | grep -c '^AGENT_RUNTIME_')
echo '{"type":"assistant","message":{"content":[{"type":"text","text":"found '"$LEAK"'"}]}}'
echo '{"type":"result","subtype":"success","is_error":false,"result":"runtime vars: '"$vars"'; leaked: '"$LEAK"'"}'
'''


def test_real_worker() -> None:
    import httpx
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    base_url, key = f"http://127.0.0.1:{port}", "admin-key-for-cred-test"
    clean = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_RUNTIME_")} | {"NO_PROXY": "127.0.0.1,localhost"}
    srv = subprocess.Popen([sys.executable, str(ROOT / "ar.py"), "server"],
                           cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env=clean | {"AGENT_RUNTIME_PORT": str(port), "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1", "AGENT_RUNTIME_DB": str(TMP / "b.db"), "AGENT_RUNTIME_API_KEY": key,
                                        "AGENT_RUNTIME_ENV_FILE": str(TMP / "none.env")})
    fake = TMP / "fake-claude"
    fake.write_text(FAKE_CLAUDE)
    fake.chmod(0o755)
    d = TMP / "w1"
    d.mkdir()
    admin = httpx.Client(base_url=base_url, headers={"Authorization": "Bearer " + key}, trust_env=False, timeout=10)
    w = None
    try:
        for _ in range(240):   # up to a minute: importing the server is slow on a busy machine
            try:
                admin.get("/healthz", timeout=1)
                break
            except Exception:
                time.sleep(0.25)
        code = admin.post("/v1/enroll", json={"num": 1}).json()["code"]
        tok = httpx.post(base_url + "/w/enroll", json={"code": code, "name": "w1", "host": os.uname().nodename},
                         trust_env=False).json()["worker_token"]
        # the token reaches the worker the way it does in service: through its env file
        (d / "worker.env").write_text(f"AGENT_RUNTIME_SERVER_URL={base_url}\nAGENT_RUNTIME_WORKER_TOKEN={tok}\n")
        w = subprocess.Popen([sys.executable, str(ROOT / "ar.py"), "worker"], cwd=d, stdout=open(d / "log.txt", "w"),
                             stderr=subprocess.STDOUT,
                             env=clean | {"AGENT_RUNTIME_ENV_FILE": str(d / "worker.env"), "AGENT_RUNTIME_WORKER_NAME": "w1",
                                          "AGENT_RUNTIME_ADAPTERS": "claude_code", "AGENT_RUNTIME_CLAUDE_BIN": str(fake),
                                          "AGENT_RUNTIME_WORK_ROOT": str(d / "work"), "HOME": str(d), "LEAK": tok})
        t = admin.post("/v1/tasks", json={"prompt": "check the node"}).json()
        t0 = time.time()
        while time.time() - t0 < 180:
            v = admin.get(f"/v1/tasks/{t['id']}").json()
            if v["status"] in ("succeeded", "failed"):
                break
            time.sleep(0.3)
        assert v["status"] == "succeeded", (v["status"], v.get("error_code"), (d / "log.txt").read_text()[-1200:])
        final = v["result"]["final_text"]
        assert final.startswith("runtime vars: 0; leaked: "), final.replace(tok, "<TOKEN>")
        events = admin.get(f"/v1/tasks/{t['id']}/events/recent?limit=100").text
        everything = json.dumps(v) + events + (d / "log.txt").read_text()
        assert tok not in everything, "the worker token left the machine or was logged"
        assert "found " in events, "the agent's output is still reported, with the value masked"
        print("real worker: the agent sees 0 AGENT_RUNTIME_ variables; a token it printed anyway is masked in the "
              "result, the events and the worker's log")
    finally:
        if w:
            w.terminate()
            try:
                w.wait(20)
            except subprocess.TimeoutExpired:
                w.kill()
        srv.terminate()
        try:
            srv.wait(30)
        except subprocess.TimeoutExpired:
            srv.kill()
            srv.wait()


def test_every_body_is_masked() -> None:
    import asyncio
    import contextlib
    import io
    tok = "wt-synthetic-" + "0123456789abcdef" * 2
    old = dict(os.environ)
    os.environ.update({"AGENT_RUNTIME_WORKER_TOKEN": tok, "AGENT_RUNTIME_SERVER_URL": "http://127.0.0.1:9",
                       "AGENT_RUNTIME_WORK_ROOT": str(TMP / "work-c"), "AGENT_RUNTIME_ADAPTERS": "claude_code",
                       "AGENT_RUNTIME_CLAUDE_BIN": str(TMP / "no-such-program"), "AGENT_RUNTIME_ENV_FILE": str(TMP / "none.env")})
    try:
        from worker import main as wmain
        from adapters import ADAPTERS
        sent = []

        class Resp:
            status_code = 200
            def json(self):
                return {}

        class Http:   # stands where the server connection is: keeps every body exactly as it would travel
            async def post(self, url, json=None, **kw):
                sent.append((url, __import__("json").dumps(json, ensure_ascii=False)))
                return Resp()

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            w = wmain.Worker()
            w.http, w.worker_id = Http(), "w-test"

            async def go() -> None:
                # 1. the adapter the task names is not on this worker: no adapter object at all
                w.adapters = []
                await w.run_task({"id": "t_c1", "adapter": f"x-{tok}", "prompt": "p"})
                # 2. the adapter exists but cannot be created
                class Broken:
                    def __init__(self, emit):
                        raise RuntimeError(f"cannot start with {tok}")
                w.adapters = ["claude_code"]
                real = ADAPTERS["claude_code"]
                ADAPTERS["claude_code"] = Broken
                try:
                    await w.run_task({"id": "t_c2", "adapter": "claude_code", "prompt": "p"})
                except RuntimeError:
                    pass          # whether it is reported or raised, nothing below may hold the token
                finally:
                    ADAPTERS["claude_code"] = real
                # 3. the adapter is created, its program does not start
                await w.run_task({"id": "t_c3", "adapter": "claude_code", "prompt": f"say {tok}"})
                # 4. anything else the worker sends
                await w.post("/w/heartbeat", {"worker_id": "w-test", "usage": [{"health_reason": f"saw {tok}"}]})
                wmain.log(f"some error text with {tok} inside")
            asyncio.run(go())
        logged = out.getvalue()
        done = [u for u, _ in sent if u.endswith("/complete")]
        assert any("t_c1" in u for u in done) and any("t_c3" in u for u in done), [u for u, _ in sent]
        assert sent and all(tok not in body for _, body in sent), [u for u, b in sent if tok in b]
        assert any(base.CREDENTIAL in body for _, body in sent), "masked, not dropped"
        assert tok not in logged and base.CREDENTIAL in logged, "the log is masked too"
        print(f"no adapter / adapter that cannot be created / program that does not start: {len(sent)} bodies sent, "
              "none holds the credential; heartbeat and log masked")
    finally:
        os.environ.clear()
        os.environ.update(old)
