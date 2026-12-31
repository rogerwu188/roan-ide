"""ROAN IDE local projects (docs/ide-workspace.md): the project comes in as a git bundle and its changes go back as one.

tasks.workspace_spec    {"attachment_id","head","branch","repo"}, or {"from": <earlier turn>, "branch","repo"} for a
                        turn that goes on from an earlier one. A lease adds what it was given: "base" and "files".
tasks.workspace_result  what the worker of one lease reported. It counts once the task has ended (outcome).
"""
import json
from typing import Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field

from common import workspace as spec_mod
from server import project_repositories

FEATURE = spec_mod.FEATURE
SETTLE_S = 900      # a cancelled turn may still send its changes for this long
LOST = "工位没有传回改动，可能已断电或失联。"
EXPIRED_TEXT = "本地项目文件已过保留期并被删除，请带上新的 workspace 重新提交。"
UNSUPPORTED_TEXT = "目前没有支持 ROAN IDE 本地项目的在线工位。任务可以提交，会等到有工位支持后开始。"
ROUTES_ERROR = {"error_code": "NOT_YOUR_TASK"}
CONFLICTS = ("repo", "base_ref", "push", "workdir", "checkout_paths", "checkout_only", "session", "create_session",
             "session_key", "local_snapshot", "output_refs")


def bad(message, code="BAD_WORKSPACE", status=400):
    return HTTPException(status, {"error_code": code, "error_msg": message})


def _json(raw) -> dict:
    try:
        value = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def spec(t) -> dict:
    return _json((t or {}).get("workspace_spec"))


# ---- submission

def check(body) -> None:
    """The order as the caller sent it. Later steps fill in a session, a push or a repository of their own."""
    parsed = _parse(body.workspace)
    if (body.kind or "run") != "run":
        raise bad("workspace 只能用于执行任务")
    for field in CONFLICTS:
        if getattr(body, field) not in (None, False, "", []):
            raise bad(f"workspace 不能和 {field} 同时使用")
    if body.task_type not in (None, "coding"):
        raise bad("workspace 任务按编程类处理，不能指定其他 task_type")
    if parsed["repo"]:
        project_repositories.identity(parsed["repo"], resolve=True)


def _parse(value) -> dict:
    try:
        return spec_mod.parse(value)
    except ValueError as exc:
        raise bad(str(exc)) from None


def prepare(s, body, *, internal=False):
    """-> (the order as an ordinary coding order, its workspace or None), before anything else reads its files."""
    if body.workspace is None:
        if body.local_snapshot or (body.kind or "run") != "run":
            return body, None
        source = _earlier(s, body)
        if not source:
            return body, None
        if (body.repo or "").strip():
            raise bad("这个对话使用本地项目，不能再指定 repo")
        inherited = spec(source)
        return (body if body.task_type else body.model_copy(update={"task_type": "coding"}),
                {"from": source["id"], "branch": inherited["branch"], "repo": inherited.get("repo")})
    parsed = _parse(body.workspace)
    if internal or body.local_snapshot or (body.kind or "run") != "run":
        raise bad("这个入口不支持 workspace")
    source = s.db.one("SELECT * FROM tasks WHERE id=?", body.continue_from) if body.continue_from else None
    if (body.repo or "").strip() or (source and (source["repo"] or source["psession"])):
        raise bad("这个对话绑定了远端仓库或项目会话，不能带 workspace，请新建对话")
    if parsed["repo"]:
        project_repositories.identity(parsed["repo"])
    ordinary = [a for a in dict.fromkeys(body.attachments) if a != parsed["attachment_id"]]
    return body.model_copy(update={"workspace": parsed, "attachments": ordinary, "task_type": "coding"}), parsed


def _earlier(s, body) -> Optional[dict]:
    """The turn whose project this one goes on with."""
    if body.continue_from:
        t = s.db.one("SELECT * FROM tasks WHERE id=?", body.continue_from)
    elif body.session_key:
        t = s.db.one("""SELECT * FROM tasks WHERE session_key=? AND workspace_spec IS NOT NULL
                        ORDER BY rowid DESC LIMIT 1""", body.session_key)
    else:
        return None
    return t if t and spec(t) else None


def same_request(existing, body) -> bool:
    """An idempotency key names one project state, or none."""
    old = spec(existing)
    if body.workspace is None:
        return not old.get("attachment_id")
    return all(old.get(k) == body.workspace.get(k) for k in spec_mod.FIELDS)


def bind(s, tid: str, wanted: dict, ordinary, owner: str) -> None:
    """In the submitting transaction, once the task row is in. The bundle stops being one of the ordinary files."""
    if aid := wanted.get("attachment_id"):
        if s.db.run("""UPDATE attachments SET role=? WHERE id=? AND task_id=? AND role='input' AND status='ready'""",
                    spec_mod.IN_ROLE, aid, tid).rowcount != 1:
            raise bad("本地项目文件尚未上传完成", "ATTACHMENT_NOT_READY")
        s.freeze_selection(tid, set(ordinary), owner)
    s.db.run("UPDATE tasks SET workspace_spec=? WHERE id=?", json.dumps(wanted, ensure_ascii=False), tid)


# ---- which commit a turn starts from

def outcome(s, t) -> tuple[bool, dict]:
    """-> (definite, result). Before that a cancelled turn's worker may still be packing."""
    if t["status"] not in s.TERMINAL:
        return False, {}
    r = _json(t.get("workspace_result"))
    if r.get("state") and (not t["leased_at"] or r.get("leased_at") == t["leased_at"]):
        return True, r
    if not t["leased_at"] or not t["worker_id"]:
        if (t.get("error_code") or "").startswith("WORKSPACE_"):
            return True, {"state": "failed", "error": t.get("error_msg")}
        return True, {"state": "failed", "error": LOST} if t["started_at"] else {"state": "unchanged"}
    if (t["finished_at"] or "") > s.now(-SETTLE_S):
        return False, {}
    return True, r if r.get("state") == "delivered" else {"state": "failed", "error": LOST}


def lineage(s, t) -> Optional[dict]:
    """{"base", "files": [[attachment, commit], ...]} oldest first. None while an earlier turn may still report;
    {"lost": True} when an earlier turn was deleted."""
    later, seen, at = [], set(), t
    while True:
        own = spec(at)
        if not own or at["id"] in seen:
            return {"lost": True}
        seen.add(at["id"])
        if own.get("base") and own.get("files"):
            base, files = own["base"], list(own["files"])
            break
        if own.get("attachment_id"):
            base, files = own["head"], [[own["attachment_id"], own["head"]]]
            break
        parent = s.db.one("SELECT * FROM tasks WHERE id=?", own.get("from"))
        if not parent:
            return {"lost": True}
        settled, result = outcome(s, parent)
        if not settled:
            return None
        later.append(result)
        at = parent
    for result in reversed(later):
        if result.get("state") == "delivered":
            base = result["head"]
            files.append([result["attachment_id"], base])
    return {"base": base, "files": files}


def waits(s, t) -> bool:
    """The turn before has ended, but whether it changed the project is not known yet."""
    own = spec(t)
    return bool(own.get("from") and not own.get("base") and lineage(s, t) is None)


# ---- lease

class Expired(Exception):
    pass


def _signed(s, aid, sha):
    a = s.db.one("SELECT * FROM attachments WHERE id=? AND status='ready' AND expires_at>? AND role IN (?,?)",
                 aid, s.now(), spec_mod.IN_ROLE, spec_mod.OUT_ROLE)
    if not a:
        raise Expired
    url = s.attach_view(a, s.LEASE_URL_TTL).get("url")
    if not url:
        raise HTTPException(503, "lease input unavailable")
    return {"id": aid, "size": a["size"], "sha256": a["sha256"], "url": url, "commit": sha,
            "ref": spec_mod.IN_REF if a["role"] == spec_mod.IN_ROLE else spec_mod.OUT_REF}


def lease(s, t) -> Optional[dict]:
    """What the worker needs, links included. Outside the lease transaction: signing may ask the storage.
    None: not now. Expired: never again."""
    chain = lineage(s, t)
    if chain is None:
        return None
    if chain.get("lost"):
        raise Expired
    own = spec(t)
    try:
        files = [_signed(s, aid, sha) for aid, sha in chain["files"]]
        repo, access = own.get("repo"), None
        if repo:
            known = project_repositories.identity(repo) in project_repositories.confirmed(s.db, s.task_project(t))
            access = "project" if known else "public"
    except HTTPException:
        return None
    out = {"version": spec_mod.VERSION, "base": chain["base"], "branch": own["branch"], "repo": repo,
           "repo_access": access, "files": files}
    earlier = _json(t.get("workspace_result"))
    if earlier.get("state") == "delivered":     # an earlier attempt of this same turn brought these back
        try:
            out["partial"] = _signed(s, earlier["attachment_id"], earlier["head"])
        except Expired:
            pass
        except HTTPException:
            return None
    return out


def leased(s, t, out: dict) -> None:
    """In the lease transaction: what this turn starts from stays known when the earlier turns are deleted."""
    kept = spec(t) | {"base": out["base"], "files": [[f["id"], f["commit"]] for f in out["files"]]}
    s.db.run("UPDATE tasks SET workspace_spec=? WHERE id=?", json.dumps(kept, ensure_ascii=False), t["id"])


def renewed(s, t, ids) -> dict:
    """{id: link}: a slow large bundle outlives the link the lease came with."""
    earlier = _json(t.get("workspace_result"))
    chain = [*(spec(t).get("files") or []), *([[earlier["attachment_id"], earlier["head"]]] if earlier.get("state") == "delivered" else [])]
    out = {}
    for aid, sha in chain:
        if aid in ids:
            try:
                out[aid] = _signed(s, aid, sha)["url"]
            except (Expired, HTTPException):
                pass
    return out


def files_of(lease_field: dict) -> list:
    return [*lease_field["files"], *([lease_field["partial"]] if lease_field.get("partial") else [])]


def unsigned(lease_field: dict) -> dict:
    """The copy kept for a replayed answer. Links are signed again (server/lease_replay.py)."""
    plain = json.loads(json.dumps(lease_field))
    for item in files_of(plain):
        item.pop("url", None)
    return plain


def serves(w, s) -> bool:
    return s.has_feature(w, FEATURE) and s.has_feature(w, "attachments")


# ---- the worker's result

class ReportIn(BaseModel):
    worker_id: str
    attempt: int
    leased_at: str
    state: str = Field(pattern="^(delivered|unchanged|failed)$")
    attachment_id: Optional[str] = None
    head: Optional[str] = None
    files: int = Field(0, ge=0, le=10 ** 9)
    insertions: int = Field(0, ge=0, le=10 ** 12)
    deletions: int = Field(0, ge=0, le=10 ** 12)
    error: Optional[str] = Field(None, max_length=2000)


def held(s, tid: str, body) -> dict:
    """The task, for the very lease it was given out on: while it runs and shortly after it was ended."""
    s.require_worker(body.worker_id)
    t = s.db.one("SELECT * FROM tasks WHERE id=?", tid)
    if (not t or t["kind"] != "run" or not spec(t) or t["worker_id"] != body.worker_id
            or body.attempt is None or not body.leased_at
            or t["attempt"] != body.attempt or t["leased_at"] != body.leased_at
            or not (t["status"] in s.ACTIVE
                    or t["status"] in s.TERMINAL and (t["finished_at"] or "") > s.now(-SETTLE_S))):
        raise HTTPException(409, ROUTES_ERROR)
    return t


def begin(s, tid: str, body) -> dict:
    held(s, tid, body)
    if body.name != spec_mod.RESULT_NAME:
        raise HTTPException(400, {"error_code": "BAD_NAME"})
    same = s.db.one("""SELECT * FROM attachments WHERE task_id=? AND role=? AND status='ready' AND created_by=?
                       AND size=? AND sha256=? AND created_at>=? ORDER BY ready_at DESC LIMIT 1""", tid,
                    spec_mod.OUT_ROLE, body.worker_id, body.size, (body.sha256 or "").lower(), body.leased_at)
    return s.attach_view(same) if same else s.new_attachment(tid, spec_mod.UPLOAD_ROLE, body, body.worker_id)


def upload(s, tid: str, aid: str, body) -> dict:
    t = held(s, tid, body)
    a = s.db.one("""SELECT * FROM attachments WHERE id=? AND task_id=? AND created_by=? AND created_at>=?
                    AND role IN (?,?)""", aid, tid, body.worker_id, t["leased_at"], spec_mod.UPLOAD_ROLE, spec_mod.OUT_ROLE)
    if not a:
        raise HTTPException(404, {"error_code": "NOT_FOUND"})
    return a


def parts(s, tid: str, aid: str, body) -> dict:
    return s.part_urls(s.uploading(upload(s, tid, aid, body)["id"]), body.numbers)


def complete(s, tid: str, aid: str, body) -> dict:
    if upload(s, tid, aid, body)["status"] != "ready":
        s.finish_upload(s.uploading(aid, tid), body.parts)
    s.db.run("UPDATE attachments SET role=? WHERE id=? AND role=? AND status='ready'",
             spec_mod.OUT_ROLE, aid, spec_mod.UPLOAD_ROLE)
    return s.attach_view(s.db.one("SELECT * FROM attachments WHERE id=?", aid))


def _store(s, t, result: dict) -> None:
    earlier = _json(t.get("workspace_result"))
    if result["state"] == "failed" and earlier.get("state") == "delivered":
        result = earlier    # what an earlier attempt of this turn brought back still stands
    result = result | {"attempt": t["attempt"], "leased_at": t["leased_at"], "at": s.now()}
    s.db.run("UPDATE tasks SET workspace_result=? WHERE id=?", json.dumps(result, ensure_ascii=False), t["id"])


def report(s, tid: str, body: ReportIn) -> dict:
    with s.db.conn.transaction():
        t = held(s, tid, body)
        base = spec(t).get("base")
        new = {"state": body.state, "head": base, "attachment_id": None, "files": 0, "insertions": 0, "deletions": 0,
               "error": None}
        if body.state == "delivered":
            if not spec_mod.is_sha(body.head) or body.head == base:
                raise HTTPException(400, {"error_code": "BAD_WORKSPACE"})
            a = s.db.one("""SELECT 1 FROM attachments WHERE id=? AND task_id=? AND role=? AND status='ready'
                            AND created_by=? AND created_at>=?""", body.attachment_id, tid, spec_mod.OUT_ROLE,
                         body.worker_id, t["leased_at"])
            if not a:
                raise HTTPException(409, {"error_code": "ATTACHMENT_NOT_READY"})
            new.update(head=body.head, attachment_id=body.attachment_id, files=body.files,
                       insertions=body.insertions, deletions=body.deletions)
        elif body.state == "failed":
            new.update(head=None, error=s.redact(body.error or LOST, [])[:500])
        settled, old = outcome(s, t)
        if settled:     # IDE clients and the next turn already rely on it
            if any(old.get(k) != new[k] for k in ("state", "head", "attachment_id")):
                raise HTTPException(409, {"error_code": "ALREADY_REPORTED"})
            return {"ok": True, "state": old["state"]}
        _store(s, t, new)
        s.db.conn.after_commit(s.db.lease_wakeup.notify)
    return {"ok": True, "state": new["state"]}


def ended(s, tid: str, leased_at: Optional[str]) -> None:
    """After the worker's completion: it reports first, so a turn without a report has nothing to come."""
    t = s.db.one("SELECT * FROM tasks WHERE id=?", tid)
    if (not t or not spec(t) or t["status"] not in s.TERMINAL or not t["leased_at"]
            or leased_at and leased_at != t["leased_at"] or outcome(s, t)[0]):
        return
    _store(s, t, {"state": "failed", "head": None, "attachment_id": None, "files": 0, "insertions": 0, "deletions": 0,
                  "error": (t.get("error_msg") or LOST)[:500]})


# ---- what the submitter sees

def mine(s, t, user) -> bool:
    try:
        s.check_turn_owner(t, user)
    except HTTPException:
        return False
    return True


def view(s, t, user) -> Optional[dict]:
    own = spec(t)
    if not own:
        return None
    settled, r = outcome(s, t)
    state = r.get("state") if settled else None
    base = own.get("base") or (lineage(s, t) or {}).get("base")
    delivered = state == "delivered"
    out = {"state": state, "attachment_id": None, "base": base,
           "head": r.get("head") if delivered else base if state == "unchanged" else None, "branch": own["branch"],
           **{k: r.get(k) or 0 for k in ("files", "insertions", "deletions")},
           "size": None, "sha256": None, "download_path": None, "error": r.get("error") if state == "failed" else None}
    if delivered and mine(s, t, user):
        a = s.db.one("SELECT size,sha256 FROM attachments WHERE id=?", r["attachment_id"]) or {}
        out.update(attachment_id=r["attachment_id"], size=a.get("size"), sha256=a.get("sha256"),
                   download_path=f"/v1/tasks/{t['id']}/outputs/{r['attachment_id']}/download")
    return out


def result_file(s, tid: str, aid: str, t, user) -> Optional[dict]:
    a = s.db.one("SELECT * FROM attachments WHERE id=? AND task_id=? AND role=?", aid, tid, spec_mod.OUT_ROLE)
    return a if a and mine(s, t, user) else None


def support(s, available: bool) -> dict:
    limits = s.attach_settings()
    return {"version": spec_mod.VERSION, "available": available, "max_mb": limits["max_mb"],
            "max_bytes": limits["max_bytes"], "reason": None if available else "WORKSPACE_UNSUPPORTED",
            "reason_text": None if available else UNSUPPORTED_TEXT}
