"""an earlier change. A manifest becomes a usable attachment only after server-side validation."""
import httpx
from fastapi import HTTPException

from common import local_snapshot as spec
from server import attach, attachment_store, local_snapshot_settings, output_refs


def invalid(role):
    return HTTPException(400, {"error_code": "BAD_LOCAL_SNAPSHOT" if role == "input" else "LOCAL_CHANGES_INVALID",
                               "error_msg": "请检查本地项目文件包的版本、格式、文件名和大小"})


def check_size(size):
    if not 0 < size <= spec.MAX_BYTES:
        raise HTTPException(413, {"error_code": "TOO_LARGE", "error_msg": "本地项目文件包不能为空或超过 12 MiB"})


def local_task(s, tid):
    return s.db.one("SELECT * FROM tasks WHERE id=? AND id IN local_snapshot_tasks", tid)


def register(s, tid, role, name, body, owner):
    if role == "output":
        task = local_task(s, tid)
        if not task:
            return
        if body.name != spec.OUTPUT:
            raise invalid(role)
        check_size(body.size)
        require_current(s, task, owner, s.now())
    elif name == spec.INPUT:
        if body.name != name:
            raise invalid(role)
        check_size(body.size)
        # Older IDEs have no preview metadata. The same actual bytes are checked for every client.
        count, largest = body.snapshot_file_count, body.snapshot_max_file_bytes
        if owner.startswith("web:") or count is not None or largest is not None:
            if count is None or largest is None:
                raise invalid(role)
            if not 1 <= count <= spec.MAX_FILES or not 0 <= largest <= spec.MAX_FILE:
                raise HTTPException(413, {"error_code": "TOO_LARGE",
                                          "error_msg": "本地项目最多 2000 个文件，单个文件不超过 1 MiB"})


# Late supplements can be written after a replacement lease's start time. Only the
# adopted result or the current lease may supply the browser's next folder state.
CURRENT_OUTPUT = """NOT EXISTS (SELECT 1 FROM completion_outputs o JOIN completion_leases l USING(lease)
                                WHERE o.aid=a.id AND l.result IS NOT NULL AND l.adopted=0)"""


def require_current(s, task, worker, created, aid=None):
    # Recheck after the unlocked storage read, inside the ready transaction.
    if (not task or task["status"] not in s.ACTIVE or task["worker_id"] != worker
            or not task["leased_at"] or task["leased_at"] > created or (task["lease_expires_at"] or "") <= s.now()):
        raise HTTPException(409, {"error_code": "STALE_LEASE"})
    if s.db.one(f"""SELECT 1 FROM attachments a WHERE task_id=? AND role='output' AND status='ready'
                    AND created_at>=? AND id!=? AND {CURRENT_OUTPUT}""", task["id"], task["leased_at"], aid or ""):
        raise HTTPException(409, {"error_code": "UPLOAD_CONFLICT"})


def input_id(s, aid):
    row = s.db.one("SELECT value FROM meta WHERE key=?", "snapshot-id:" + aid)
    return row and row["value"]


def parse(s, tid, role, name, data):
    try:
        if role == "input" and name == spec.INPUT:
            return spec.parse_snapshot(data)
        if role == "output" and name == spec.OUTPUT:
            key, files = spec.parse_changes(data)
            chosen = s.chosen_inputs(tid)
            if chosen and len(chosen) == 1 and input_id(s, next(iter(chosen))) == key:
                return key, files
    except ValueError:
        pass
    raise invalid(role)


def read(s, row):
    """Caller checks the task/draft owner. Recheck object scope, expiry, exact size and SHA on every read."""
    if not s.remaining_ttl(row, 60):
        raise HTTPException(410, {"error_code": "ATTACHMENT_EXPIRED"})
    check_size(row["size"])
    s.check_object(row)
    try:
        # Same bounded, non-redirecting transfer as output references, including mirror storage.
        return b"".join(output_refs.chunks(output_refs.source(s, row), row))
    except (httpx.HTTPError, OSError, attach.StorageError) as exc:
        raise attachment_store.said(exc) or HTTPException(503, {"error_code": "STORAGE_NOT_READY"}) from None


def manifests(s, row):
    if not row or row["status"] != "ready":
        raise HTTPException(409, {"error_code": "ATTACHMENT_NOT_READY"})
    return parse(s, row["task_id"], row["role"], row["name"], read(s, row))


def verify_upload(s, row):
    if ((row["role"] == "input" and row["name"] == spec.INPUT
         and s.db.one("SELECT 1 FROM meta WHERE key=?", local_snapshot_settings.DRAFT + row["id"]))
            or (row["role"] == "output" and local_task(s, row["task_id"]))):
        return parse(s, row["task_id"], row["role"], row["name"], read(s, row))[0]
