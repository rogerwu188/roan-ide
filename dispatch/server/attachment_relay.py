"""Local attachment protocol. Only main owns the storage client and the object ledger."""
import asyncio
import base64
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import select
import socket
import stat
import struct
import sys
import threading
import time
from urllib.parse import quote

from common import config, site_spec
from server import attach, attachment_store, mirror_storage as ms

SOCKET = "/run/agent-runtime-relay.sock"
PROC = Path("/proc")
MAX_FRAME = 2 << 20
SCHEMA = """
CREATE TABLE IF NOT EXISTS relay_checks(
 mirror TEXT PRIMARY KEY, started INTEGER NOT NULL, stage TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS relay_objects(
 mirror TEXT, aid TEXT, task TEXT, name TEXT, size INTEGER, sha TEXT, upload TEXT,
 expires INTEGER, state TEXT, PRIMARY KEY(mirror,aid));
"""
LOCKS = [threading.Lock() for _ in range(32)]
FIELDS = {"ide_begin": {"size", "sha", "mime"}, "begin": {"size", "sha", "mime"}, "parts": {"numbers"}, "finish": {"parts"},
          "view": set(), "drop": set(), "restore": {"sha", "data"}, "recover": {"sha", "size"}}
OPTIONAL = {"begin": {"part_size"}}     # a mirror may leave these out: older ones do not know them


def require(ok):
    if not ok:
        raise attach.StorageError("STORAGE_SCOPE")


def unit(text):
    match = re.fullmatch(r"0::/system[.]slice/(?:[^/\n]+[.]slice/)*agent-runtime-cloud@"
                         r"([a-z0-9][a-z0-9-]{0,30})[.]service", text.strip())
    require(match and match[1] != "main")
    return match[1]


def deployment(name, mounted):
    root = ms.ROOT
    folder = root / name
    marker, meta = folder / ".attachment-instance", folder / "project.json"
    require(ms.trusted(root, True) and ms.trusted(folder, True) and ms.trusted(meta)
            and ms.trusted(marker) and marker.samefile(mounted))
    record, current = json.loads(marker.read_text()), json.loads(meta.read_text())
    mid = record["mirror_id"]
    require(record.get("server_group", "g0") == "g0"
            and record["name"] == current["name"] == name and record["independent"] is False
            and current["mirror_id"] == mid and site_spec.ID.fullmatch(mid))
    for path in (folder / "s3.env", ms.MOUNTS / mid / "s3.env"):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise attach.StorageError("STORAGE_SCOPE")
    return name, mid


def legacy_proof(conn, who):
    # Pin first, then require fresh kernel credentials on a random echo.
    # A queued request, recycled PID or forwarded socket alone is insufficient.
    conn.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
    nonce = os.urandom(24).hex()
    frame = json.dumps({"echo": nonce}).encode() + b"\n"
    require(conn.send(frame) == len(frame))
    require(select.select([conn], [], [], 2)[0])
    data, ancillary, flags, _ = conn.recvmsg(50, socket.CMSG_SPACE(12), socket.MSG_CMSG_CLOEXEC)
    for level, kind, payload in ancillary:
        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
            for (passed,) in struct.iter_unpack("i", payload):
                os.close(passed)
    require(not flags & socket.MSG_CTRUNC and data == nonce.encode() + b"\n"
            and ancillary == [(socket.SOL_SOCKET, socket.SCM_CREDENTIALS, struct.pack("3i", *who))])


def peer_pidfd(conn):
    return conn.getsockopt(socket.SOL_SOCKET, getattr(socket, "SO_PEERPIDFD", 77))


def peer(conn):
    try:
        fd = peer_pidfd(conn)
    except OSError as exc:
        if exc.errno != errno.ENOPROTOOPT:
            raise
        who = credentials(conn)
        require(who[0] > 1 and who[1] == os.getuid())
        fd = os.pidfd_open(who[0])
        try:
            legacy_proof(conn, who)
        except BaseException:
            os.close(fd)
            raise
    try:
        pid, uid, _ = credentials(conn)
        require(pid > 1 and uid == os.getuid())
        proc = PROC / str(pid)
        try:
            name = unit((proc / "cgroup").read_text())
        except Exception:
            raise attach.StorageError("UNIT") from None
        try:
            result = deployment(name, proc / "root" / ms.ROOT.relative_to("/") / "instance.json")
        except Exception:
            raise attach.StorageError("MOUNT") from None
        poll = select.poll()
        poll.register(fd, select.POLLIN)
        require(not poll.poll(0))
        return result
    finally:
        os.close(fd)


def credentials(conn):
    if sys.platform == "darwin":
        # Darwin exposes PID and xucred separately on SOL_LOCAL. Keep the same
        # kernel identity contract on development hosts, with no user-space fallback.
        pid = conn.getsockopt(0, 2)  # LOCAL_PEERPID
        cred = conn.getsockopt(0, socket.LOCAL_PEERCRED, 128)
        version, uid, groups, gid = struct.unpack_from("=IIh2xI", cred)
        if version != 0 or groups < 1:
            raise OSError(errno.EINVAL, "invalid peer credentials")
        return pid, uid, gid
    if not hasattr(socket, "SO_PEERCRED"):
        # A platform without the Linux peer proof cannot be the systemd listener.
        raise attach.StorageError("LISTENER_MISMATCH")
    return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))


LISTENER_OWNER = 0
delay_check = asyncio.sleep
RECONNECT = 60
STAGES = {"FRAME", "PEER", "UNIT", "MOUNT", "CONFIG", "WRITE", "READ", "DELETE",
          "BUSY", "IDE_BEGIN", "BEGIN", "FINISH", "PARTS", "VIEW", "DROP", "RESTORE", "RECOVER", "CHECK",
          "ORIGIN", "RESTART"}      # the last two: the original storage is gone; send the file again
status = {"startup": "UNKNOWN", "operation": "UNKNOWN"}
CUT = {"SOCKET", "LISTENER", "TRANSPORT"}   # nobody answered: main restarts, or runs on the other server
cuts = 0        # how often that happened in this process. Unchanged across a step: the step's failure is a real answer


# Fixed, non-sensitive refinements of the LISTENER stage. The stage itself and
# its mapping (STORAGE_NOT_READY / 503, "unavailable") are unchanged.
LISTENER_DETAILS = {"LISTENER_MISMATCH": "MISMATCH", "LISTENER_UNREADABLE": "UNREADABLE"}


def check_listener(conn):
    try:
        who = credentials(conn)
    except (OSError, struct.error):
        raise attach.StorageError("LISTENER_UNREADABLE") from None
    if who[:2] != (1, 0):
        raise attach.StorageError("LISTENER_MISMATCH")


def listener_detail(exc):
    if isinstance(exc, attach.StorageError) and exc.code in LISTENER_DETAILS:
        return LISTENER_DETAILS[exc.code]
    return "UNREADABLE" if isinstance(exc, OSError) else "MISMATCH"


def away(app) -> bool:
    """A mirror that uses the main site's storage and cannot reach the main site right now. Its files are not gone."""
    try:
        if not isinstance(app.storage(), Client):
            return False
        exchange({"op": "health"})
    except attach.StorageError as exc:
        return getattr(exc, "stage", None) in CUT       # an older main refuses the question: it is there
    except app.HTTPException:
        pass
    return False


def waiting(done, total) -> str:
    """input_prep.py's text for an order whose files wait for that (here: the word list leaves that module out)."""
    return f"附件准备中 {done} / {total} MB（暂时连不上主站，恢复后自动继续）"


def exchange(message):
    require(not config.self_managed())
    global cuts
    # A new connection per operation also handles late main startup and restarts.
    stage = "SOCKET"
    try:
        if ms.remote_hosted():
            from server import site_link_client
            stage = "TRANSPORT"
            reply = site_link_client.client().exchange(dict(op="attachment", message=message), wait=35)
            if "error" in reply:
                stage = reply["error"] if reply["error"] in STAGES else "FRAME"
                raise attach.StorageError("STORAGE_NOT_READY")
            require(set(reply) == {"result"})
            if message["op"] not in ("ready", "check", "health"):
                status["operation"] = "OK"
            return reply["result"]
        entry = Path(SOCKET).lstat()
        require(stat.S_ISSOCK(entry.st_mode) and entry.st_uid == LISTENER_OWNER and not entry.st_mode & 7)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(35 if message["op"] in ("finish", "restore", "recover", "drop", "begin", "ide_begin", "check", "snapshot") else 2)
            conn.connect(SOCKET)
            stage = "LISTENER"
            check_listener(conn)
            status.pop("listener", None)
            stage = "TRANSPORT"
            data = json.dumps(message, ensure_ascii=False).encode() + b"\n"
            require(len(data) <= MAX_FRAME)
            conn.sendall(data)
            with conn.makefile("rb") as stream:
                reply = json.loads(stream.readline(MAX_FRAME))
                if isinstance(reply, dict) and "echo" in reply:
                    require(re.fullmatch("[0-9a-f]{48}", reply["echo"]))
                    conn.sendall(reply["echo"].encode() + b"\n")
                    reply = json.loads(stream.readline(MAX_FRAME))
            require(isinstance(reply, dict))
            if "result" in reply:
                if message["op"] not in ("ready", "check", "health"):
                    status["operation"] = "OK"
                return reply["result"]
            if reply.get("error") in STAGES:
                stage = reply["error"]
            raise attach.StorageError("STORAGE_NOT_READY")
    except (OSError, ValueError, TypeError, RecursionError, attach.StorageError) as exc:
        if stage == "LISTENER":
            status["listener"] = listener_detail(exc)
        if message["op"] not in ("check", "health"):
            status["operation"] = stage
        error = attach.StorageError("STORAGE_NOT_READY")
        error.stage = stage
        cuts += stage in CUT
        raise error from None


class Client:
    def call(self, op, row, **fields):
        message = dict(op=op, task=row["task_id"], aid=row["id"], name=row["name"], **fields)
        try:
            return exchange(message)
        except attach.StorageError as exc:
            # An older main refuses the unknown field before it does anything: ask again the way it knows.
            # A main that gave no answer is not asked twice.
            if "part_size" not in message or getattr(exc, "stage", None) != "BEGIN":
                raise
        del message["part_size"]
        return exchange(message)


def validate(msg):
    require(type(msg) is dict and type(msg.get("op")) is str and msg["op"] in FIELDS)
    require(set(msg) - OPTIONAL.get(msg["op"], set()) == {"op", "task", "aid", "name"} | FIELDS[msg["op"]])
    if "part_size" in msg:
        require(type(msg["part_size"]) is int and attach.MIN_PART_SIZE <= msg["part_size"] <= attach.PART_SIZE)
    require(all(isinstance(msg[k], str) for k in ("name", "task", "aid")))
    require(re.fullmatch("t_[0-9a-f]{16}", msg["task"]) and re.fullmatch("a_[0-9a-f]{16}", msg["aid"])
            and re.fullmatch(r"[\w. ()-]{1,120}", msg["name"]) and msg["name"] not in (".", ".."))


def snapshot_key(scope, task, sid):
    # A separate namespace. Never accept a path, bucket, scope, verb or TTL from the peer.
    require(isinstance(task, str) and re.fullmatch("t_[0-9a-f]{16}", task)
            and isinstance(sid, str) and re.fullmatch("[0-9a-f]{32}", sid))
    return f"{scope}/work-snapshots/{task}/{sid}.zip"


def snapshot_act(app, where, key, action):
    """One operation on a snapshot that is on the storage `where`."""
    if action == "delete" and where != attachment_store.place(app.storage()):
        attachment_store.leave(app, where, key)
        return {}
    if action != "delete" and attachment_store.unreachable(app, {"store": where}):
        raise attach.StorageError("ORIGIN")
    store = attachment_store.of(app, where)
    if action in ("get", "put"):
        return {"url": store.presign(action.upper(), key, 60)}
    if action == "size":
        return {"size": store.head_size(key)}
    require(action == "delete")
    store.delete(key)
    return {}


def snapshot(app, mid, scope, task, sid, action):
    key, db = snapshot_key(scope, task, sid), app.db
    require(action in ("get", "put", "size", "delete"))
    known = db.one("SELECT store FROM relay_snapshots WHERE mirror=? AND id=?", mid, sid)
    where = attachment_store.home(known or {})
    if action == "put":
        old, where = where, attachment_store.place(app.storage())
        if known or where != attachment_store.ORIGIN:       # no record means the original storage
            attachment_store.reuse(db, where, key)
            db.run("INSERT OR REPLACE INTO relay_snapshots VALUES(?,?,?)", mid, sid, where)
        if known and old != where:
            attachment_store.leave(app, old, key)
    result = snapshot_act(app, where, key, action)
    if action == "delete":
        db.run("DELETE FROM relay_snapshots WHERE mirror=? AND id=?", mid, sid)
    return result


def move(app, record, key, mime):
    """An upload that was not finished before the storage changed: a new one, on the storage in use now."""
    store, db = app.storage(), app.db
    fresh = attachment_store.begin_again(app, store, key, mime, bool(record["upload"]))
    with db.conn.transaction():
        db.run("UPDATE relay_objects SET store=?,upload=?,state='uploading' WHERE mirror=? AND aid=?",
               attachment_store.place(store), fresh, record["mirror"], record["aid"])
        attachment_store.leave(app, attachment_store.home(record), key, record["upload"])
    return record | {"store": attachment_store.place(store), "upload": fresh, "state": "uploading"}


def recover_single(store, key, size, sha, can_upload, ttl=900):
    """Only sign an absent single-part object. A lost PUT reply needs verification alone."""
    present = store.head_size(key)
    if present is None:
        require(can_upload)
        return {"upload_url": store.presign("PUT", key, min(ttl, 900))}
    require(present == size)
    response = store.request("GET", key, extra={"accept-encoding": "identity"})
    require(response.status_code == 200 and len(response.content) == size
            and hashlib.sha256(response.content).hexdigest() == sha)
    return {"ready": True}


def hosted(app, site, message):
    """Carry the same fixed operation stages, never exceptions or raw storage responses."""
    try:
        return {"result": dispatch(app, (site.name, site.instance), message)}
    except attach.StorageError as exc:
        stage = exc.code if exc.code in ("RESTART", "ORIGIN") else message["op"].upper()
        return {"error": stage if stage in STAGES else "CONFIG"}


def dispatch(app, identity, msg):
    from server import storage_health
    name, mid = identity
    require(name != "main" and re.fullmatch("[a-z0-9][a-z0-9-]{0,30}", name) and site_spec.ID.fullmatch(mid))
    if msg == {"op": "ready"}:
        app.storage()  # local configuration only, never a bucket probe
        return {}
    if msg == {"op": "health"}:
        return storage_health.answer(app)   # what the last look found, and which address links have
    # No component of the authority, bucket, directory or validity is supplied over IPC.
    prefix = app.storage_conf()["prefix"]
    require(all(re.fullmatch(r"[\w.-]+", part) and part not in (".", "..") for part in prefix.split("/")))
    if msg == {"op": "check"}:
        return probe(app, mid, f"{prefix}/pool-{name}/{mid}")
    if isinstance(msg, dict) and msg.get("op") == "snapshot":
        require(set(msg) == {"op", "action", "task", "id"})
        return snapshot(app, mid, f"{prefix}/pool-{name}/{mid}", msg["task"], msg["id"], msg["action"])
    validate(msg)
    op, aid, task, filename = (msg[k] for k in ("op", "aid", "task", "name"))
    key = f"{prefix}/pool-{name}/{mid}/{task}/{aid}-{filename}"
    with LOCKS[hash((mid, aid)) % len(LOCKS)]:
        db, moved = app.db, False
        record = db.one("SELECT * FROM relay_objects WHERE mirror=? AND aid=?", mid, aid)
        if not record and op == "drop" and filename in ("ide-artifact.bin", "ide-skill.bin"):
            # A mirror reserves capacity before begin. A rejected begin has no object to delete.
            return {}
        if record:
            require(record["task"] == task)
            if record["state"] == "deleted":
                require(op == "drop" and record["name"] in (None, filename))
                return {}
            require(record["name"] == filename)
        if op in ("begin", "ide_begin", "restore", "recover"):
            require(isinstance(msg["sha"], str) and re.fullmatch("[0-9a-f]{64}", msg["sha"]))
            if op == "restore":
                require(isinstance(msg["data"], str) and len(msg["data"]) <= 700000)
                raw = base64.b64decode(msg["data"], validate=True)
                size = len(raw)
                require(0 < size <= 512 * 1024 and hashlib.sha256(raw).hexdigest() == msg["sha"])
            elif op == "recover":
                size = msg["size"]
                require(type(size) is int and 512 * 1024 < size <= attach.PART_SIZE)
            else:
                size = msg["size"]
                if record:  # Re-sign a lost upload plan only for the original unfinished object.
                    require(record["state"] == "uploading" and record["size"] == size and record["sha"] == msg["sha"])
                require(type(size) is int and size >= 0 and isinstance(msg["mime"], str)
                        and len(msg["mime"]) <= 100 and re.fullmatch(r"[\w.+-]+/[\w.+-]+", msg["mime"]))
            limits = app.attach_settings()
            require(size <= limits["max_bytes"] and attach.parts_for(size, msg.get("part_size")) <= attach.MAX_PARTS)
            if op == "ide_begin":
                # Only the mirror ledger knows which IDE files are still shared. Its reaper sends drop.
                require(not record and filename in ("ide-artifact.bin", "ide-skill.bin")
                        and msg["mime"] == "application/octet-stream" and size <= 40 * 1024 * 1024)
            if not record:
                store = app.storage()
                upload = store.start_multipart(key, msg["mime"]) if op == "begin" and attach.parts_for(size, msg.get("part_size")) > 1 else None
                expires = 253402300799 if op == "ide_begin" else int(time.time()) + limits["ttl_days"] * 86400
                db.run("""INSERT INTO relay_objects(mirror,aid,task,name,size,sha,upload,expires,state,store,part_size)
                          VALUES(?,?,?,?,?,?,?,?,'uploading',?,?)""", mid, aid, task, filename, size, msg["sha"], upload,
                       expires, attachment_store.place(store), msg.get("part_size") if upload else None)
                record = db.one("SELECT * FROM relay_objects WHERE mirror=? AND aid=?", mid, aid)
        require(record)
        upload = record["upload"]
        left = record["expires"] - int(time.time())
        require(left > 0 or op == "drop")
        elsewhere = attachment_store.home(record) != attachment_store.place(app.storage())
        gone = elsewhere and attachment_store.unreachable(app, record)
        if elsewhere and op in ("begin", "restore", "recover") and (record["state"] == "uploading" or gone):
            require(record["sha"] == msg["sha"] and record["size"] == size)
            record = move(app, record, key, msg.get("mime", "application/octet-stream"))
            upload, moved = record["upload"], bool(record["upload"])
        elif op == "drop" and elsewhere:
            with db.conn.transaction():
                attachment_store.leave(app, attachment_store.home(record), key, upload)
                db.run("""UPDATE relay_objects SET state='deleted',upload=NULL,name=NULL,sha=NULL
                          WHERE mirror=? AND aid=?""", mid, aid)
            return {}
        elif elsewhere and op == "parts" or gone and op == "finish":
            raise attach.StorageError("RESTART")
        elif gone and op == "view":
            raise attach.StorageError("ORIGIN")
        store = attachment_store.of(app, record)
        step = attach.part_size(record)         # what this upload began with, whatever a repeated begin asks for
        count = attach.parts_for(record["size"], step)
        if op in ("begin", "ide_begin"):
            if upload:
                return ({"restarted": True} if moved else {}) | {"deadline": record["expires"], "multipart": True, "part_size": step, "parts": count,
                        "expires_in": min(left, 900)}
            return {"deadline": record["expires"], "method": "PUT", "url": store.presign("PUT", key, min(left, 900)),
                    "headers": {"Content-Type": msg["mime"]}, "expires_in": min(left, 900)}
        if op == "view":
            require(record["state"] == "ready")
            ttl = min(left, 600)
            return {"url": store.presign("GET", key, ttl), "expires_in": ttl,
                    "download_url": store.presign("GET", key, ttl, {
                        "response-content-disposition": "attachment; filename*=UTF-8''" + quote(filename, safe="")})}
        if op == "drop":
            if upload:
                store.abort_multipart(key, upload)
            store.delete(key)
            db.run("UPDATE relay_objects SET state='deleted',upload=NULL,name=NULL,sha=NULL WHERE mirror=? AND aid=?", mid, aid)
            return {}
        if op == "parts":
            nums = msg["numbers"]
            require(upload and record["state"] == "uploading" and type(nums) is list and 0 < len(nums) <= 100
                    and all(type(n) is int and 1 <= n <= count for n in nums))
            return {"urls": {str(n): store.presign("PUT", key, min(left, 900),
                             {"partNumber": n, "uploadId": upload}) for n in set(nums)}, "expires_in": min(left, 900)}
        if op == "recover":
            require(not upload and record["sha"] == msg["sha"] and record["size"] == size)
            plan = recover_single(store, key, size, msg["sha"], record["state"] == "uploading", left)
            if plan.get("ready"):
                db.run("UPDATE relay_objects SET state='ready' WHERE mirror=? AND aid=?", mid, aid)
            return plan
        if op == "restore":
            require(not upload and record["sha"] == msg["sha"] and record["size"] == size)
            present = store.head_size(key)
            if present is None:
                require(record["state"] == "uploading")
                store.request("PUT", key, body=raw, content_type="application/octet-stream")
            else:
                require(present == size)
            response = store.request("GET", key, extra={"accept-encoding": "identity"})
            require(response.status_code == 200 and response.content == raw)
        else:
            require(op == "finish")
            if upload:
                parts = msg["parts"]
                require(type(parts) is list and len(parts) == count)
                require(all(type(p) is list and len(p) == 2 and type(p[0]) is int and isinstance(p[1], str)
                            and re.fullmatch(r'["a-zA-Z0-9._+/=-]{1,256}', p[1]) for p in parts))
                require(sorted(n for n, _ in parts) == list(range(1, count + 1)))
                store.complete_multipart(key, upload, parts)
                db.run("UPDATE relay_objects SET upload=NULL WHERE mirror=? AND aid=?", mid, aid)
            require(store.head_size(key) == record["size"])
        db.run("UPDATE relay_objects SET state='ready' WHERE mirror=? AND aid=?", mid, aid)
        return {"size": record["size"]}


def probe(app, mid, scope):
    # Main owns both the clock and the durable rate limit, including after crashes.
    now = int(time.time())
    store = app.storage()
    claimed = app.db.run("""INSERT INTO relay_checks VALUES(?,?,'CHECK')
        ON CONFLICT(mirror) DO UPDATE SET started=excluded.started, stage='CHECK'
        WHERE relay_checks.started <= ?""", mid, now, now - 86400)
    if not claimed.rowcount:
        return app.db.one("SELECT stage FROM relay_checks WHERE mirror=?", mid)["stage"]
    key = scope + "/_relay_check/" + os.urandom(24).hex()
    body = b"AR1"
    stage = "WRITE"
    try:
        created = store.request("PUT", key, body=body, extra={"If-None-Match": "*"})
        require(created.status_code in (200, 201, 204))
        stage = "READ"
        try:
            read = store.request("GET", key, extra={"accept-encoding": "identity"})
            require(read.status_code == 200 and read.content == body)
            stage = "OK"
        finally:
            try:
                store.delete(key)
            except Exception:
                stage = "DELETE"
    except Exception:
        # Never retry a possibly committed PUT or delete after ambiguous creation.
        pass
    app.db.run("UPDATE relay_checks SET stage=? WHERE mirror=? AND started=?", stage, mid, now)
    return stage


async def startup_check(app):
    if config.self_managed() or config.ENV_FILE.parent.parent != ms.ROOT or config.ENV_FILE.parent.name == "main":
        return
    # A mirror may start before the primary's snapshot and restart. CHECK
    # may outlive a killed primary. Never release its durable reservation:
    # allow one final attempt after a full window, even for cached failures.
    cached_failure = unreachable = False
    waits = [2, 10, 40, 120, 300, 900, 3600, 86400]
    while waits:
        # A primary that is down or restarting comes back at any time: keep asking, a refused
        # connection uses up nothing. Only an answer moves on to the longer waits.
        delay = RECONNECT if unreachable and waits[0] > RECONNECT else waits.pop(0)
        if cached_failure and delay < 86400 and not unreachable:
            continue
        await delay_check(delay)
        try:
            if not ms.instance():
                status["startup"] = "REGISTRATION"
                return
            mid = await asyncio.to_thread(ms.identity)
            if not mid:
                status["startup"] = "UNMANAGED"
                return
            if ms.source(app.storage_conf()) is not None:
                status["startup"] = "INDEPENDENT"
                return
        except Exception:
            status["startup"] = "CONFIG"
            return
        try:
            result = await asyncio.to_thread(exchange, {"op": "check"})
            unreachable = False
            status["startup"] = result if result in ("OK", "READ", "WRITE", "DELETE", "CHECK") else "CHECK"
            if result == "OK":
                return
            cached_failure = result in ("WRITE", "READ", "DELETE")
        except attach.StorageError as exc:
            unreachable = True
            status["startup"] = getattr(exc, "stage", "TRANSPORT")


def activated_socket():
    return socket.socket(fileno=3)


# accept() failures that leave the listening socket usable: back off, keep serving.
ACCEPT_RETRY = {errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM, errno.ECONNABORTED,
                errno.EPROTO, errno.EINTR, errno.EAGAIN, errno.EPERM, errno.ETIMEDOUT}
ACCEPT_BACKOFF = (0.05, 1.0)


class AcceptServer:
    """Serve an inherited socket that is already listening.

    Never calls listen() again: re-listening makes the kernel record the
    caller instead of systemd (PID 1/UID 0) as the listener in SO_PEERCRED,
    which clients rightly reject. Mirrors the asyncio.Server surface used here.
    """

    def __init__(self, sock, handle, limit):
        self._sock, self._handle, self._limit = sock, handle, limit
        self._loop = asyncio.get_running_loop()
        self._clients = set()
        self._closing = False
        sock.setblocking(False)
        self._task = self._loop.create_task(self._serve())
        self._task.add_done_callback(self._stopped)

    @property
    def sockets(self):
        return () if self._closing else (self._sock,)

    def is_serving(self):
        return not self._closing and not self._task.done()

    def close(self):
        # Like asyncio.Server.close(): stop accepting, keep connections in flight.
        # The accept future's done callback unregisters the fd before the task
        # resumes, so the socket is closed only after the selector releases it.
        self._closing = True
        self._task.cancel()

    async def wait_closed(self):
        await asyncio.wait([self._task])
        # Only wait on unfinished handlers: a finished one stays in the set until its
        # done callback runs, and awaiting already-done work never yields to the loop.
        while pending := [task for task in self._clients if not task.done()]:
            await asyncio.wait(pending)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.close()
        await self.wait_closed()

    async def _serve(self):
        delay = 0
        while not self._closing:
            try:
                conn, _ = await self._loop.sock_accept(self._sock)
            except OSError as exc:
                if self._closing or self._sock.fileno() < 0:
                    return
                # Unknown errors are retried at the cap: an inherited listener has no
                # replacement here, so exiting would only turn a hiccup into an outage.
                low, high = ACCEPT_BACKOFF
                delay = min(high, max(low, delay * 2)) if exc.errno in ACCEPT_RETRY else high
                await asyncio.sleep(delay)
                continue
            delay = 0
            self._start(conn)

    def _stopped(self, task):
        self._closing = True
        self._sock.close()
        if not task.cancelled():
            task.exception()  # e.g. the socket was closed underneath; nothing to retry

    def _start(self, conn):
        task = self._loop.create_task(self._client(conn))
        self._clients.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task):
        self._clients.discard(task)
        if not task.cancelled():
            task.exception()  # handled in _client; never leave it unretrieved

    async def _client(self, conn):
        try:
            reader = asyncio.StreamReader(limit=self._limit, loop=self._loop)
            protocol = asyncio.StreamReaderProtocol(reader, loop=self._loop)
            transport, _ = await self._loop.connect_accepted_socket(lambda: protocol, conn)
        except BaseException:
            conn.close()
            raise
        writer = asyncio.StreamWriter(transport, protocol, reader, self._loop)
        try:
            await self._handle(reader, writer)
        except Exception:
            writer.close()


def serve_activated(sock, handle):
    return AcceptServer(sock, handle, MAX_FRAME)


async def listen(app):
    if (os.getenv("LISTEN_PID") != str(os.getpid()) or os.getenv("LISTEN_FDS") != "1"
            or config.ENV_FILE != ms.ROOT / "main/server.env"):
        if config.ENV_FILE == ms.ROOT / "main/server.env":
            status["startup"] = "ACTIVATION"
        return None
    limit = asyncio.Semaphore(12)

    async def handle(reader, writer):
        try:
            if limit.locked():
                writer.write(b'{"error":"BUSY"}\n')
                return
            async with limit:
                stage = "FRAME"
                try:
                    message = json.loads(await asyncio.wait_for(reader.readuntil(b"\n"), 5))
                    stage = "PEER"
                    writer.transport.pause_reading()
                    fd = writer.get_extra_info("socket").fileno()
                    with socket.fromfd(fd, socket.AF_UNIX, socket.SOCK_STREAM) as channel:
                        identity = await asyncio.to_thread(peer, channel)
                    stage = "CONFIG"
                    if isinstance(message, dict) and message.get("op") in FIELDS:
                        stage = message["op"].upper()
                    result = await asyncio.to_thread(dispatch, app, identity, message)
                    reply = json.dumps({"result": result}).encode()
                except Exception as exc:
                    if isinstance(exc, attach.StorageError) and exc.code in ("UNIT", "MOUNT", "ORIGIN", "RESTART"):
                        stage = exc.code
                    reply = json.dumps({"error": stage}).encode()
                writer.write(reply + b"\n")
                await asyncio.wait_for(writer.drain(), 5)
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()

    try:
        sock = activated_socket()
        require(sock.family == socket.AF_UNIX and sock.getsockname() == SOCKET
                and sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))
        if not ms.unit_matches("main"):
            status["startup"] = "UNIT"
            return None
        server = serve_activated(sock, handle)
        status["startup"] = "LISTENING"
        return server
    except (OSError, attach.StorageError):
        status["startup"] = "LISTENER"
        return None
