"""One local SQLite commit revokes access. Only durable, scoped cleanup follows it."""
import hashlib
import json
import secrets

from fastapi import HTTPException

from common import config
from common.sessions import session_dir_name
from server import attachment_store, cloud_space, parsed, rescue_area

SCHEMA = """
CREATE TABLE IF NOT EXISTS task_deletions(
 task_id TEXT PRIMARY KEY, actor TEXT NOT NULL, deleted_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS deletion_time ON task_deletions(deleted_at,task_id);
CREATE TABLE IF NOT EXISTS closed_task_sessions(digest TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS deleted_submission_keys(digest TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS detached_transcripts(task_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS deleted_usage(
 id TEXT PRIMARY KEY, kind TEXT, project TEXT, client_key_id TEXT, submitter_member_id TEXT,
 submitter_email TEXT, adapter TEXT, finished_at TEXT, status TEXT, unassigned INTEGER, worker_id TEXT);
CREATE INDEX IF NOT EXISTS deleted_usage_client ON deleted_usage(client_key_id);
CREATE TABLE IF NOT EXISTS deleted_empty_parts(
 task_id TEXT, part INTEGER, free INTEGER NOT NULL, PRIMARY KEY(task_id,part)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS task_file_cleanup(
 id TEXT PRIMARY KEY, task_id TEXT, name TEXT, key TEXT, upload_id TEXT, due TEXT);
CREATE INDEX IF NOT EXISTS cleanup_due ON task_file_cleanup(due);
CREATE TABLE IF NOT EXISTS task_worker_cleanup(
 ticket TEXT PRIMARY KEY, worker_id TEXT, task_id TEXT, manifest TEXT, offered TEXT);
CREATE INDEX IF NOT EXISTS cleanup_worker ON task_worker_cleanup(worker_id,offered);
CREATE TABLE IF NOT EXISTS retained_inputs(
 owner TEXT, source TEXT, aid TEXT, copy_id TEXT, PRIMARY KEY(owner,aid));
CREATE INDEX IF NOT EXISTS retained_file ON retained_inputs(aid);
CREATE INDEX IF NOT EXISTS attachment_source_key ON attachments(key);
CREATE INDEX IF NOT EXISTS attachment_source_hash ON attachments(sha256);
CREATE TRIGGER IF NOT EXISTS deleted_task_no_reuse BEFORE INSERT ON tasks
 WHEN EXISTS(SELECT 1 FROM task_deletions WHERE task_id=NEW.id)
 BEGIN SELECT RAISE(ABORT,'TASK_DELETED'); END;
CREATE TRIGGER IF NOT EXISTS deleted_task_no_upload BEFORE INSERT ON attachments
 WHEN EXISTS(SELECT 1 FROM task_deletions WHERE task_id=NEW.task_id)
 BEGIN SELECT RAISE(ABORT,'TASK_DELETED'); END;
CREATE TRIGGER IF NOT EXISTS deleted_task_no_events BEFORE INSERT ON events
 WHEN EXISTS(SELECT 1 FROM task_deletions WHERE task_id=NEW.task_id)
 BEGIN SELECT RAISE(IGNORE); END;
"""


def deleted(db, tid):
    return db.one("SELECT 1 FROM task_deletions WHERE task_id=?", tid)


def gone():
    raise HTTPException(410, {"error_code": "TASK_DELETED", "error_msg": "任务已删除"})


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def check_session(db, key):
    if key and db.one("SELECT 1 FROM closed_task_sessions WHERE digest=?", digest(key)):
        gone()


def check_submission(db, key):
    if key and db.one("SELECT 1 FROM deleted_submission_keys WHERE digest=?", digest(key)):
        gone()


def _selection(s, tid):
    db = s.db
    task = db.one("SELECT * FROM tasks WHERE id=?", tid)
    if not task:
        if deleted(db, tid):
            return None, []
        raise HTTPException(404, {"error_code": "NOT_FOUND"})
    # A site runs its own scheduler/database. Never accept a site, session or list of ids from the caller.
    key = task["session_key"]
    rows = [task]
    if key:
        rows = db.all("""SELECT * FROM tasks WHERE session_key=? AND COALESCE(project,'default')=?
                         ORDER BY rowid""", key, s.task_project(task))
    elif local := db.one("SELECT * FROM local_project_turns WHERE tid=?", tid):
        rows = db.all("""SELECT t.* FROM local_project_turns l JOIN tasks t ON t.id=l.tid
                         WHERE l.scope=? AND l.binding=? AND t.project IS ? ORDER BY l.seq""",
                      local["scope"], local["binding"], task["project"])
    since = db.conn.display_since
    if since and any((r["finished_at"] or "~") < since or
                     (r["kind"] == "inbox" and (r["created_at"] or "") < since) for r in rows):
        raise HTTPException(403, {"error_code": "SITE_SCOPE"})
    return task, rows


def unmerged(s, t):
    request = s.db.one("""SELECT state FROM merge_requests WHERE task_id=? OR line_id=(
        SELECT line_id FROM merge_request_tasks WHERE task_id=?)""", t["id"], t["id"])
    if request:
        return request["state"] not in ("merged", "void")
    result = s._json_obj(t["result"]) or {}
    return bool((result.get("commit_sha") and result["commit_sha"] != result.get("base_commit"))
                or (isinstance(result.get("push"), dict) and result["push"].get("pushed"))
                or any(item.get("commit_sha") for item in s._json_list(t["stops"]) if isinstance(item, dict)))


def _revision(rows):
    return digest(json.dumps([(r["id"], r["status"], r["finished_at"]) for r in rows]))


def _busy(s, targets):
    if any(t["status"] not in s.TERMINAL for t in targets):
        return True
    # Never orphan another queued or running ticket, repair or merge job.
    return bool(s.db.one("""SELECT 1 FROM merge_requests m
        WHERE m.task_id IN (SELECT value FROM json_each(?)) AND EXISTS (
            SELECT 1 FROM tasks i WHERE i.status IN ('queued','leased','running') AND i.id IN (
                SELECT m.notice_id UNION ALL SELECT m.fix_task
                UNION ALL SELECT job_id FROM merge_jobs WHERE line_id=m.line_id AND source=m.commit_sha
                UNION ALL SELECT release_task FROM merge_jobs WHERE line_id=m.line_id AND source=m.commit_sha
                UNION ALL SELECT release_ticket FROM merge_jobs WHERE line_id=m.line_id AND source=m.commit_sha
                UNION ALL SELECT ticket_id FROM merge_inbox_links WHERE line_id=m.line_id AND outcome IS NULL
            )) LIMIT 1""", json.dumps([t["id"] for t in targets])))


def _turn_busy(s, task, rows):
    # An in-flight sibling can still finish with the cumulative native transcript.
    return _busy(s, [task]) or bool(task["session_key"] and any(
        row["status"] in s.ACTIVE for row in rows))


def preview(s, tid, user):
    with s.db.conn.transaction():
        task, rows = _selection(s, tid)
        if not task:
            gone()
        # Keep the existing owner-only projection for private project snapshots.
        visible = s.get_task(tid, user, admin_snapshot_status=True)
        return dict(title=visible.get("title") or tid, submitter=visible.get("submitter") or
                    visible.get("created_by") or "—", count=len(rows), revision=_revision(rows),
                    busy=_turn_busy(s, task, rows), unmerged=unmerged(s, task),
                    conversation_busy=_busy(s, rows),
                    conversation_unmerged=any(unmerged(s, t) for t in rows))


def _accounting(db, t):
    from server import usage_history, usage_lines, usage_rebuild
    # Preserve the derived lease facts, never the prompts, raw event stream or result.
    # A deferred history pass may not have reached this order yet.
    history = None
    for row in db.all("""SELECT k.*,u.evidence,h.phase FROM task_tokens k
                         LEFT JOIN usage_usd u USING(task_id,part)
                         LEFT JOIN usage_history h USING(task_id,part) WHERE k.task_id=?""", t["id"]):
        if not row["phase"]:
            history = history or usage_history.History(db.conn)
            facts = usage_rebuild._facts(history, row)
            db.run("""INSERT INTO usage_history(task_id,part,phase,host,day,executed,reported,account)
                      VALUES(?,?,1,?,?,?,?,?) ON CONFLICT(task_id,part) DO UPDATE SET
                      phase=1,host=excluded.host,day=excluded.day,executed=excluded.executed,
                      reported=excluded.reported,account=excluded.account""", t["id"], row["part"], *facts)
        if not row["tokens"]:
            source = usage_lines.read(db.conn, t["id"], row["part"])
            if source:
                db.run("INSERT INTO deleted_empty_parts VALUES(?,?,?)",
                       t["id"], row["part"], source["pricing"] == "free")
    # Capture the historical zero-use classification before removing the event evidence.
    db.run("""INSERT INTO deleted_usage SELECT id,kind,project,client_key_id,submitter_member_id,
        submitter_email,adapter,finished_at,status,
        attempt=0 AND NULLIF(worker_id,'') IS NULL AND NULLIF(leased_at,'') IS NULL
        AND NULLIF(started_at,'') IS NULL AND NOT EXISTS(SELECT 1 FROM events WHERE task_id=tasks.id
        AND kind IN ('leased','started','stdout','stderr','lease_returned','requeued')),worker_id
        FROM tasks WHERE id=?""", t["id"])
    db.run("""UPDATE media_jobs SET request='{}',upstream_task=NULL,upstream_task_id=NULL,
              result_raw=NULL,reason=NULL,phase='done' WHERE task_id=?""", t["id"])


def _file(s, a, stamp):
    db = s.db
    if db.one("""SELECT 1 FROM retained_inputs r LEFT JOIN attachments a ON a.id=r.copy_id
                 WHERE r.aid=? AND (r.copy_id IS NULL OR a.status='uploading')""", a["id"]):
        return False
    for prefix in (s.LEFT_OUT, "snapshot-id:", s.local_snapshot_settings.DRAFT, "std36:purpose:"):
        db.run("DELETE FROM meta WHERE key=?", prefix + a["id"])
    db.run("DELETE FROM attachments WHERE id=?", a["id"])
    if a["status"] != "deleted":
        db.run("""INSERT OR IGNORE INTO task_file_cleanup(id,task_id,name,key,upload_id,due,store)
                  VALUES(?,?,?,?,?,?,?)""",
               a["id"], a["task_id"], a["name"], a["key"], a["upload_id"], stamp, attachment_store.home(a))
    return True


def _retain(s, t):
    """Keep the ticket's frozen conversion and already-authorized copies usable by their own orders."""
    db, tid = s.db, t["id"]
    # Direct media orders store the original attachment id rather than copying the image.
    db.run("""INSERT OR IGNORE INTO retained_inputs
              SELECT j.task_id, a.task_id, a.id, NULL FROM media_jobs j
              JOIN json_each(CASE WHEN json_valid(j.request) THEN j.request END,'$.images') i
              JOIN attachments a ON a.id=CASE WHEN i.type='object' THEN json_extract(i.value,'$.attachment') END
              WHERE j.task_id<>? AND j.phase!='done' AND a.task_id=? AND a.status='ready'""", tid, tid)
    if t["error_code"] == "CONVERTED":
        owner = (t["error_msg"] or "").removeprefix("made a run task: ")
        carried = s.carried_inputs(owner)
        if carried and carried["from"] == tid and s.conversion_link(owner, carried):
            for aid in carried["ids"]:
                db.run("INSERT OR IGNORE INTO retained_inputs VALUES(?,?,?,NULL)", owner, tid, aid)
    # Copying large files can continue after submission. Pin just those objects until ready.
    for ref in db.all("""SELECT substr(key,13) owner,value FROM meta WHERE key GLOB 'output-refs:*'
                         AND instr(value,?)>0""", tid):
        saved = s._json_obj(ref["value"]) or {}
        for src, copy in zip(saved.get("request", {}).get("refs", []), saved.get("copies", [])):
            if src["task_id"] != tid:
                continue
            row = db.one("""SELECT a.id FROM attachments a JOIN attachments b
                ON b.name=a.name AND b.sha256=a.sha256 AND b.size=a.size
                WHERE a.id=? AND a.task_id=? AND a.role='output' AND b.id=? AND b.task_id=? AND b.role='input'""",
                         src["attachment_id"], tid, copy, ref["owner"])
            if row:
                db.run("INSERT OR IGNORE INTO retained_inputs VALUES(?,?,?,?)", ref["owner"], tid, row["id"], copy)


def _files(s, t, stamp):
    db, tid = s.db, t["id"]
    _retain(s, t)
    held = db.all("""SELECT a.* FROM attachments a JOIN retained_inputs r ON a.id=r.aid
                     WHERE r.owner=? AND a.task_id IN (SELECT task_id FROM task_deletions)""", tid)
    db.run("DELETE FROM retained_inputs WHERE owner=?", tid)
    drafts = db.all("""SELECT draft_id FROM task_append_files WHERE addition_id IN
                       (SELECT id FROM task_additions WHERE task_id=?)""", tid)
    db.run("DELETE FROM task_append_files WHERE addition_id IN (SELECT id FROM task_additions WHERE task_id=?)", tid)
    for owner in [tid] + [r["draft_id"] for r in drafts]:
        if owner != tid and db.one("SELECT 1 FROM tasks WHERE id=?", owner):
            continue
        held.extend(db.all("SELECT * FROM attachments WHERE task_id=?", owner))
    removed = [a for a in held if _file(s, a, stamp)]
    rescue_area.forget(db, tid, stamp)
    db.run("UPDATE work_snapshots SET state='retired',notes='[]',dropped='[]' WHERE tid=?", tid)
    site = cloud_space.site_id()
    db.run("DELETE FROM cloud_snapshots WHERE site=? AND task=?", site, tid)
    if db.run("""UPDATE cloud_objects SET status='deleting',deleted_at=?,members=NULL,path=id
               WHERE site=? AND task=?""", stamp, site, tid).rowcount:
        cloud_space.recalc(db, site)
    return removed


def _detach_transcript(s, task, rows, stamp):
    """A native session is one cumulative transcript. Keep other turns' results and checkouts."""
    db, key = s.db, task["session_key"]
    ids = json.dumps([r["id"] for r in rows])
    fingerprints = {digest(r["native"]) for r in db.all("""
        SELECT native_session_id native FROM sessions WHERE session_key=?
        UNION SELECT native_session_id FROM task_resume WHERE task_id IN (SELECT value FROM json_each(?))
        UNION SELECT native FROM gateway_resume WHERE task_id IN (SELECT value FROM json_each(?))""",
        key, ids, ids) if r["native"]}
    fingerprints.update(r["fingerprint"] for r in db.all(
        """SELECT fingerprint FROM usage_codex_threads WHERE task_id=?""", task["id"]))
    db.run("UPDATE sessions SET native_session_id=NULL WHERE session_key=?", key)
    for table in ("task_resume", "gateway_resume"):
        db.run(f"DELETE FROM {table} WHERE task_id IN (SELECT value FROM json_each(?))", ids)
    # Later snapshots may include the same transcript. Remove only the session members,
    # keeping their independent code, attachments and outputs restorable.
    site = cloud_space.site_id()
    chain = [r["id"] for r in rows]
    later = [r["id"] for r in rows[chain.index(task["id"])+1:] if r["status"] in s.TERMINAL]
    # An offline worker may still have a complete old transcript waiting to be uploaded.
    db.run("INSERT OR IGNORE INTO detached_transcripts SELECT value FROM json_each(?)", json.dumps(later))
    changed = db.run("""UPDATE cloud_objects SET status='deleting',deleted_at=?,members=NULL,path=id
        WHERE site=? AND task IN (SELECT value FROM json_each(?)) AND category='session'""",
                     stamp, site, json.dumps(later))
    if changed.rowcount:
        for tid in later:
            db.run("""UPDATE cloud_snapshots SET objects=(SELECT json_group_array(value)
                      FROM json_each(objects) WHERE value NOT IN
                      (SELECT id FROM cloud_objects WHERE site=? AND task=? AND category='session'))
                      WHERE site=? AND task=? AND objects IS NOT NULL""", site, tid, site, tid)
            db.run("DELETE FROM cloud_snapshots WHERE site=? AND task=? AND objects='[]'", site, tid)
        cloud_space.recalc(db, site)
    return dict(native=sorted(fingerprints), chain=chain + [session_dir_name(key)],
                workers=[r["worker_id"] for r in rows if r["worker_id"]])


def _workers(s, t, files, last, transcript):
    db, tid = s.db, t["id"]
    workers = {t["worker_id"]}
    workers.update(r["worker"] for r in db.all("""SELECT worker FROM completion_leases WHERE tid=?
        UNION SELECT worker FROM delivery_runs WHERE tid=?
        UNION SELECT source_machine FROM cloud_objects WHERE site=? AND task=?
        UNION SELECT CASE WHEN json_valid(payload) THEN json_extract(payload,'$.worker_id') END
        FROM events WHERE task_id=? AND kind='leased'""", tid, tid, cloud_space.site_id(), tid, tid))
    workers.update(r.get("worker_id") for r in s._json_list(t["stops"]) if isinstance(r, dict))
    key = t["session_key"]
    shared = db.one("SELECT * FROM wb_turns WHERE tid=?", tid)
    scope = s.wb_turns.history_scope(t, shared) if shared else None
    history = db.all("""SELECT DISTINCT t.worker_id FROM wb_history h JOIN tasks t ON t.id=h.tid
                   WHERE h.aid IN (SELECT value FROM json_each(?))""", json.dumps([a["id"] for a in files]))
    db.run("DELETE FROM wb_history WHERE aid IN (SELECT value FROM json_each(?))",
           json.dumps([a["id"] for a in files]))
    leases = [r["id"] for r in db.all("SELECT id FROM events WHERE task_id=? AND kind='leased'", tid)]
    keep = db.one("""SELECT 1 FROM wb_turns w JOIN tasks t ON t.id=w.tid WHERE w.shared_directory=?
                     AND w.tid<>? AND (?=0 OR t.session_key IS NOT ?)""", tid, tid, last, key)
    named = db.one("""SELECT 1 FROM project_sessions WHERE project=?
                      AND (name=? COLLATE NOCASE OR lower(name) GLOB ?)""",
                   s.task_project(t), tid, tid + "-retry-[0-9]*")
    names = [] if named or keep else [tid]
    session = None
    if last and key:
        names.append(session_dir_name(key))
        if (t["psession"] and key == s.ps_key(s.task_project(t), t["psession"])
                and not t["psession"].lower().startswith(("t_", "s_"))
                and db.one("SELECT 1 FROM project_sessions WHERE project=? AND name=? AND worker_id=?",
                           s.task_project(t), t["psession"], t["worker_id"])
                and not db.one("""SELECT 1 FROM project_sessions WHERE project=? AND name=? COLLATE NOCASE
                                   AND name<>?""", s.task_project(t), t["psession"], t["psession"])):
            session = t["psession"]
    hashes = sorted({a["sha256"] for a in files if not db.one(
        "SELECT 1 FROM attachments WHERE sha256=? AND status!='deleted' LIMIT 1", a["sha256"])})
    for worker in workers | {r["worker_id"] for r in history} | set(transcript.get("workers", ())):
        if not worker:
            continue
        items = [r["item"] for r in db.all("""SELECT item FROM delivery_files JOIN delivery_runs USING(run)
                                              WHERE tid=? AND worker=?""", tid, worker)]
        manifest = dict(project=s.task_project(t), directories=names if worker in workers else [],
                        named=session if worker == t["worker_id"] else None, scope=scope, leases=leases, hashes=hashes,
                        items=items, session_digest=digest(key) if key else None)
        if transcript:
            manifest.update(native=transcript["native"], chain=transcript["chain"])
        if keep and worker in workers and shared and not named:
            manifest.update(shared=tid, owner=s.wb_turns.fingerprint(
                shared["scope"], key, t["repo"], worker, t["adapter"]))
        db.run("INSERT INTO task_worker_cleanup VALUES(?,?,?,?,NULL)",
               secrets.token_hex(16), worker, tid, json.dumps(manifest))


def _related(db, tid):
    db.run("DELETE FROM detached_transcripts WHERE task_id=?", tid)
    db.run("DELETE FROM delivery_files WHERE run IN (SELECT run FROM delivery_runs WHERE tid=?)", tid)
    db.run("DELETE FROM completion_outputs WHERE lease IN (SELECT lease FROM completion_leases WHERE tid=?)", tid)
    db.run("DELETE FROM task_append_forward WHERE source_id=? OR task_id=?", tid, tid)
    db.run("DELETE FROM mobile_outbox WHERE task_id=?", "inbox:" + tid)
    db.run("UPDATE automations SET last_task_id=NULL WHERE last_task_id=?", tid)
    db.run("UPDATE automation_runs SET task_id=NULL,reason=NULL WHERE task_id=?", tid)
    db.run("DELETE FROM merge_jobs WHERE job_id=?", tid)
    db.run("DELETE FROM merge_notices WHERE ticket_id=?", tid)
    db.run("DELETE FROM merge_inbox_links WHERE ticket_id=?", tid)
    # A merge line also holds other tasks' delivery history and separate inbox receipts.
    db.run("DELETE FROM merge_requests WHERE task_id=?", tid)
    db.run("DELETE FROM assist_watch WHERE tid=?", tid)
    # Assistant events are grouped by turn, including its question and streaming fragments.
    for r in db.all("""SELECT DISTINCT cid,turn FROM assist_events WHERE kind IN ('task','delta')
                       AND CASE WHEN json_valid(data) THEN json_extract(data,'$.task_id') END=?""", tid):
        db.run("DELETE FROM assist_events WHERE cid=? AND turn=?", r["cid"], r["turn"])
        db.run("UPDATE assist_conversations SET title='' WHERE id=?", r["cid"])
        db.run("DELETE FROM assist_conversations WHERE id=? AND NOT EXISTS(SELECT 1 FROM assist_events WHERE cid=?)",
               r["cid"], r["cid"])
    db.run("UPDATE assist_conversations SET last_task=NULL WHERE last_task=?", tid)
    for table in ("events", "receipts", "receipt_reads", "lease_replies", "task_resume", "gateway_resume",
                  "task_finishing", "stall_watch", "lease_watch", "dispatch_spread", "task_append_routes",
                  "dispatch_grants", "dispatch_calls", "input_prep", "uplink_seen", "merge_request_tasks",
                  "merge_fixes", "merge_checks", "host_preparation"):
        db.run(f"DELETE FROM {table} WHERE task_id=?", tid)
    for table in ("completion_leases", "delivery_runs", "folder_backfills", "kept_transfers", "kept_origins", "wb_history", "wb_turns",
                  "local_project_turns"):
        db.run(f"DELETE FROM {table} WHERE tid=?", tid)
    for prefix in ("wb-sel:", "output-refs:", "conv-in:", "wb-history-lease:", "std36:input:", "std36:first:",
                   "admin-run:", "append-choice:", "failed-bound:", "bridge:", "continued-root:"):
        db.run("DELETE FROM meta WHERE key=?", prefix + tid)


def remove(s, tid, user, scope="conversation", revision=None):
    s.admin_auth(user)
    db = s.db
    with db.conn.transaction():
        task, rows = _selection(s, tid)
        if not task:
            return {"deleted": [tid]}
        s.get_task(tid, user, admin_snapshot_status=True)
        if revision and revision != _revision(rows):
            raise HTTPException(409, {"error_code": "CONVERSATION_CHANGED", "error_msg": "对话已更新，请重新确认"})
        targets = rows if scope == "conversation" else [task]
        busy = _busy(s, targets) if scope == "conversation" else _turn_busy(s, task, rows)
        if busy:
            raise HTTPException(409, {"error_code": "TASK_ACTIVE", "error_msg": "请先取消任务，待取消完成后再删除"})
        stamp = s.now()
        actor = user.get("email") or s.ADMIN_KEY_ID
        key = task["session_key"]
        transcript = {}
        last = len(targets) == len(rows)
        if key and db.one("SELECT 1 FROM tasks WHERE session_key=? AND COALESCE(project,'default')<>?",
                          key, s.task_project(task)):
            raise HTTPException(403, {"error_code": "SESSION_SCOPE"})
        if key:
            if last:
                db.run("DELETE FROM sessions WHERE session_key=?", key)
                db.run("INSERT OR IGNORE INTO closed_task_sessions VALUES(?)", digest(key))
                if task["psession"]:
                    db.run("UPDATE project_sessions SET closed_at=? WHERE project=? AND name=?",
                           stamp, s.task_project(task), task["psession"])
            else:
                transcript = _detach_transcript(s, task, rows, stamp)
                if rows[0]["id"] == tid and s.continuation.automatic_session(s, key, task):
                    prefix, value = ("continued-root:", key) if key.startswith("continue:") else ("std36:first:", "true")
                    db.run("INSERT OR REPLACE INTO meta VALUES(?,?)", prefix + rows[1]["id"], value)
        for t in targets:
            current = t["id"]
            db.run("INSERT INTO task_deletions VALUES(?,?,?)", current, actor, stamp)
            for entry in db.all("""SELECT idempotency_key FROM tasks WHERE id=?
                                   UNION SELECT idempotency_key FROM task_append_routes WHERE task_id=?""",
                                current, current):
                if entry["idempotency_key"]:
                    db.run("INSERT OR IGNORE INTO deleted_submission_keys VALUES(?)", digest(entry["idempotency_key"]))
            _accounting(db, t)
            files = _files(s, t, stamp)
            _workers(s, t, files, last, transcript)
            parent = t["continued_from"] if not last and any(
                r["id"] == t["continued_from"] for r in rows) else None
            db.run("""UPDATE tasks SET continued_from=CASE WHEN session_key IS ? THEN ? END,
                      require_parent_delivery=0 WHERE continued_from=?""", key, parent, current)
            db.run("UPDATE tasks SET parallel_with=NULL WHERE parallel_with=?", current)
            db.run("UPDATE tasks SET dispatch_parent=NULL WHERE dispatch_parent=?", current)
            _related(db, current)
            db.run("DELETE FROM tasks WHERE id=?", current)
            # usage_runs_remove is an existing trigger; restore just its projection for lifetime counts.
            if t["kind"] == "run":
                db.run("INSERT INTO usage_runs VALUES(?,?,?,?,?,?)", current, t["project"],
                       t["submitter_member_id"] or "", t["adapter"], t["finished_at"], t["client_key_id"])
            db.conn.after_commit(lambda task_id=current: db.live.commit(task_id))
        db.conn.after_commit(parsed._loads.cache_clear)
        db.conn.after_commit(db.clear_console)
        return {"deleted": [t["id"] for t in targets]}


def cleanup_files(s):
    """No network I/O under the writer. Lost acknowledgements are safe to retry."""
    db = s.db
    ready = """SELECT a.* FROM retained_inputs r JOIN attachments a ON r.aid=a.id
               JOIN attachments b ON b.id=r.copy_id WHERE b.status!='uploading' LIMIT 50"""
    for a in db.all(ready):
        with db.conn.transaction():
            if db.one("SELECT 1 FROM attachments WHERE id=?", a["id"]):
                _file(s, a, s.now())
    for a in db.all("SELECT * FROM task_file_cleanup WHERE due<=? ORDER BY due LIMIT 50", s.now()):
        try:
            if db.one("SELECT 1 FROM attachments WHERE key=? AND store=? AND status!='deleted'",
                      a["key"], a["store"]):
                # Keep the original signing coordinates until the last other reference is gone.
                db.run("UPDATE task_file_cleanup SET due=? WHERE id=?", s.now(300), a["id"])
                continue
            s.check_object(a)
            store = attachment_store.of(s, a) if config.self_managed() else s.storage()
            if isinstance(store, s.attachment_relay.Client):
                s.relay_call(store, "drop", a)
            elif attachment_store.home(a) != attachment_store.place(store):
                attachment_store.leave(s, a["store"], a["key"], a["upload_id"])
            else:
                if a["upload_id"]:
                    store.abort_multipart(a["key"], a["upload_id"])
                store.delete(a["key"])
            db.run("DELETE FROM task_file_cleanup WHERE key=? AND store=?", a["key"], a["store"])
        except Exception:
            db.run("UPDATE task_file_cleanup SET due=? WHERE id=?", s.now(60), a["id"])


def offer(db, worker, stamp):
    rows = db.all("""SELECT * FROM task_worker_cleanup WHERE worker_id=? ORDER BY offered LIMIT 8""", worker)
    if not rows:
        return {}
    for row in rows:
        db.run("UPDATE task_worker_cleanup SET offered=? WHERE ticket=?", stamp, row["ticket"])
    return {"task_cleanup": [dict(json.loads(r["manifest"]), task_id=r["task_id"], ticket=r["ticket"])
                             for r in rows]}
