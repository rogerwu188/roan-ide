"""Durable submitter receipts. Call transition writers inside the task transaction."""
import json
import re
import uuid

from fastapi import HTTPException

from common import content_block, tool_preview
from common.executor_limits import PROVIDER_FAULTS
from server import site_reset
from server import continuation, fail_reasons, prep_disk

SCHEMA = """
CREATE TABLE IF NOT EXISTS receipts(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, ts TEXT NOT NULL,
 task_id TEXT NOT NULL, title TEXT NOT NULL, type TEXT NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS receipts_owner ON receipts(owner,seq);
CREATE INDEX IF NOT EXISTS receipts_task ON receipts(task_id,type,seq);
CREATE TABLE IF NOT EXISTS receipt_facts(seq INTEGER PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS receipt_acks(owner TEXT PRIMARY KEY, seq INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS receipt_reads(task_id TEXT PRIMARY KEY, seq INTEGER NOT NULL, by TEXT NOT NULL, at TEXT NOT NULL);
"""


def owner_of(t):
    if t.get("client_key_id"):
        return "key:" + t["client_key_id"]
    return "name:" + (t.get("submitter") or "")


def reader(db, user, client_id=None):
    if client_id:
        if user["role"] != "admin":
            raise HTTPException(403, {"error_code": "ADMIN_ONLY"})
        if db.one("SELECT 1 FROM receipts WHERE owner=? LIMIT 1", "key:" + client_id) or db.one(
                "SELECT 1 FROM client_keys WHERE id=?", client_id):
            return "key:" + client_id
        return "name:" + client_id
    if user.get("client_id"):
        return "key:" + user["client_id"]
    return "name:" + user["name"]


# Late facts (retry destination or the worker's actual mode) never rewrite published rows.
SELECT = "SELECT r.*, f.payload facts FROM receipts r LEFT JOIN receipt_facts f USING(seq)"


def unpack(row):
    header = {k: row[k] for k in ("seq", "ts", "task_id", "title", "type")}
    return header | json.loads(row["payload"]) | json.loads(row.get("facts") or "{}")


def history(db, tid):
    return [unpack(r) for r in db.all(SELECT + " WHERE task_id=? ORDER BY seq", tid)]


def supplement(db, tid, kind, **facts):
    db.run("""INSERT OR IGNORE INTO receipt_facts(seq,payload)
              SELECT seq,? FROM receipts WHERE task_id=? AND type=? ORDER BY seq DESC LIMIT 1""",
           json.dumps(facts, ensure_ascii=False), tid, kind)


def snapshot_note(db, tid, note):
    # The run mode may already have supplemented this started receipt.
    db.run("""INSERT INTO receipt_facts(seq,payload)
              SELECT seq,json_object('snapshot_note',?) FROM receipts
              WHERE task_id=? AND type='started' ORDER BY seq DESC LIMIT 1
              ON CONFLICT(seq) DO UPDATE SET payload=json_patch(receipt_facts.payload,excluded.payload)""",
           note, tid)


def cursor(value):
    if not re.fullmatch(r"[0-9]{1,19}", str(value)) or int(value) >= 2**63:
        raise HTTPException(400, {"error_code": "BAD_CURSOR"})
    return int(value)


def page(db, owner, since=None, limit=200, ack=None, *, scope=None):
    with db.conn.transaction():
        # A task may neither read nor acknowledge rows outside its project or member instance.
        cursor_owner = "dispatch:" + scope["dispatch_parent"] if scope else owner
        clause, params = site_reset.receipts(db)
        if scope:
            clause += """ AND task_id IN (SELECT id FROM tasks WHERE coalesce(project,'default')=?
                          AND submitter_email=? AND submitter_member_id=(SELECT submitter_member_id
                          FROM tasks WHERE id=?))"""
            params = (*params, scope["project"], scope["email"], scope["dispatch_parent"])
        if ack is not None:
            seq = cursor(ack)
            row = db.one("SELECT owner FROM receipts WHERE seq=?" + (clause if scope else ""),
                         seq, *(params if scope else ()))
            if scope and seq and not row:
                raise HTTPException(400, {"error_code": "BAD_CURSOR"})
            # A number without a row was a waiting receipt that is gone by now (prune).
            if seq and (row["owner"] != owner if row else seq > (db.one("SELECT max(seq) n FROM receipts")["n"] or 0)):
                raise HTTPException(400, {"error_code": "BAD_CURSOR"})
            db.run("""INSERT INTO receipt_acks VALUES(?,?) ON CONFLICT(owner)
                      DO UPDATE SET seq=max(seq,excluded.seq)""", cursor_owner, seq)
        last = (db.one("SELECT seq FROM receipt_acks WHERE owner=?", cursor_owner) or {"seq": 0})["seq"]
        start = last if since in (None, "") else cursor(since)
        rows = db.all(SELECT + " WHERE owner=? AND seq>?" + clause + " ORDER BY seq LIMIT ?",
                      owner, start, *params, max(1, min(limit, 1000)))
        count = db.one("SELECT count(*) n FROM receipts WHERE owner=? AND seq>?" + clause, owner, last, *params)["n"]
        return {"events": [unpack(r) for r in rows], "next": str(rows[-1]["seq"] if rows else start),
                "unacked": count, "acked": str(last)}


def prune(db, before, rows=500):
    """Old waiting receipts, a few at a time: rows are in the order of time. The others (accepted, started, retry,
    finished) stay. Returns whether it has come up to `before`."""
    start = getattr(db, "receipts_pruned", 0)
    part = db.one("""SELECT max(seq) seq FROM (SELECT seq, ts FROM receipts WHERE seq>? ORDER BY seq LIMIT ?) WHERE ts<?""",
                  start, rows, before)["seq"]
    if part:
        if db.one("SELECT 1 FROM receipts WHERE seq>? AND seq<=? AND type='waiting' LIMIT 1", start, part):
            db.run("DELETE FROM receipts WHERE seq>? AND seq<=? AND type='waiting'", start, part)
        db.receipts_pruned = part
    elif not getattr(db, "receipts_index_gone", False):
        if db.one("SELECT 1 FROM sqlite_master WHERE type='index' AND name='receipts_recent'"):
            db.run("DROP INDEX IF EXISTS receipts_recent")
        db.receipts_index_gone = True
    return not part


# One failed order's reason is unread until its sender's key acknowledged past it (receipt_acks, the cursor above)
# or that single order was opened / handled on the page (receipt_reads). Neither writes the other.
UNREAD_SQL = """EXISTS(SELECT 1 FROM receipts r LEFT JOIN receipt_acks a ON a.owner=r.owner
  LEFT JOIN receipt_reads d ON d.task_id=r.task_id
  WHERE tasks.status='failed' AND r.task_id=tasks.id AND r.type='finished'
  AND r.seq>max(coalesce(a.seq,0),coalesce(d.seq,0)))"""


def unread(db, tid) -> bool:
    return bool(db.one(f"SELECT {UNREAD_SQL} n FROM tasks WHERE id=?", tid)["n"])


def mark_read(db, tid, by, ts):
    db.run("""INSERT INTO receipt_reads(task_id,seq,by,at)
              SELECT task_id,max(seq),?,? FROM receipts WHERE task_id=? AND type='finished' GROUP BY task_id
              ON CONFLICT(task_id) DO UPDATE SET seq=excluded.seq, by=excluded.by, at=excluded.at
              WHERE excluded.seq>receipt_reads.seq""", by, ts, tid)


def ahead(db, t):
    return db.one("""SELECT count(*) n FROM tasks WHERE status='queued' AND kind=?
                     AND (kind='run' OR target=?) AND (priority,created_at,rowid) <
                     (SELECT priority,created_at,rowid FROM tasks WHERE id=?)""",
                  t["kind"], t.get("target"), t["id"])["n"]


def expectation(db, t):
    target = t.get("target") if t.get("kind") == "inbox" else t.get("pin_worker")
    data = {"queue_position": ahead(db, t) + 1, "expect": target or "任意可用机器"}
    if t.get("resource_class"):
        data.update(resource_class=t["resource_class"], resource_class_from=t.get("resource_class_from"))
    return data


def tail(db, task_id, result):
    lines = []
    for row in db.all("""SELECT payload FROM events WHERE task_id=? AND append_seq IS NULL
                         AND kind IN ('stdout','stderr','log','output')
                         ORDER BY id DESC LIMIT 50""", task_id):
        try:
            value = json.loads(row["payload"])
        except (ValueError, TypeError):
            value = row["payload"] or ""
        if isinstance(value, dict):
            public = tool_preview.without_previews(value)
            value = value.get("text", row["payload"] if public is value else json.dumps(public, ensure_ascii=False))
        lines = (str(value).splitlines() or [""]) + lines
        if len(lines) >= 50:
            break
    if not lines:
        output = result.get("final_text") or result.get("output") or ""
        lines = [str(v) for v in output] if isinstance(output, list) else str(output).splitlines()
    return lines[-50:]


def insert(db, owner, ts, tid, title, kind, data):
    return db.run("""INSERT INTO receipts(owner,ts,task_id,title,type,payload) VALUES(?,?,?,?,?,?)""",
                  owner, ts, tid, title, kind, json.dumps(data, ensure_ascii=False)).lastrowid


def write(db, t, ts, kind, data):
    project = t["project"] or "default"
    data = {"project": project, "display_name": db.project_display(project), **data}
    if t.get("dispatch_parent"):
        data["dispatch_parent"] = t["dispatch_parent"]
    if t.get("continued_from"):
        data["continued_from"] = t["continued_from"]
    if t.get("project_from"):  # how the project was determined
        data["project_from"] = t["project_from"]
    seq = insert(db, owner_of(t), ts, t["id"], t["title"] or "", kind, data)
    if not t.get("notify") or kind not in ("retry", "finished", "stall_suspected", "stall_cleared", "merge_returned",
                                        "merge_resumed", "merge_handoff", "start_mismatch",
                                        "pin_released", "pin_taken"):
        return
    event = unpack(db.one("SELECT * FROM receipts WHERE seq=?", seq))
    label = {"failed": "失败", "cancelled": "已取消", "succeeded": "已完成", "retry": "重试",
             "stall_suspected": "疑似停滞", "stall_cleared": "已恢复运行",
             "merge_returned": "负责人已退回", "merge_resumed": "修复已提交，正在重新合并",
             "merge_handoff": "已转负责人处理", "start_mismatch": "起点未包含父任务提交",
             "pin_released": "已解除机器限制", "pin_taken": "已切换机器"}[data.get("status", kind)]
    title = f"回执：{data['display_name'] or project} · {event['title']} {label} {data.get('error_code') or data.get('reason') or ''}".rstrip()
    system_ticket(db, ts, t["project"], t["notify"], title, json.dumps(event, ensure_ascii=False, indent=2),
                  "receipts", receipt_seq=seq)


def system_ticket(db, ts, project, target, title, prompt, sender, **facts):
    """An ordinary inbox row, without treating server-generated text as a user's submission."""
    ticket = "t_" + uuid.uuid4().hex[:16]
    db.ensure_inbox(project or "default", target)
    db.run("""INSERT INTO tasks(id,title,prompt,priority,status,attempt,max_attempts,created_by,created_at,
              adapter_auto,kind,target,source,submitter,client,project)
              VALUES(?,?,?,5,'queued',0,1,?,?,0,'inbox',?,'api',?,'program',?)""",
           ticket, title, prompt, sender, ts, target, sender, project)
    db.event(ticket, "queued", {"kind": "inbox", "target": target, **facts})
    accepted(db, ticket, ts)
    return ticket


def accepted(db, tid, ts, **facts):
    t = db.one("SELECT * FROM tasks WHERE id=?", tid)
    write(db, t, ts, "accepted", expectation(db, t) | facts)


def policy_result(t):
    data = {}
    if t.get("policy_version") is not None:
        data["policy_version"] = t["policy_version"]
    if t.get("policy_selected"):
        data["policy_selected"] = json.loads(t["policy_selected"])
    attempts = json.loads(t.get("policy_attempts") or "[]")
    if attempts:
        reason = attempts[0].get("reason")
        data["first_choice_unavailable"] = bool(reason)
        if reason:
            data["first_choice_reason"] = reason
    return data


def sandbox_denial(db, t, result, output):
    code = t.get("error_code") or ""
    if code.startswith(("REPO_", "PUSH_", "DELIVERY_PUSH", "MODEL_")):
        return False
    detail = " ".join([code, t.get("error_msg") or "", str(result.get("final_text") or ""), *output])
    if not result.get("denied") and not re.search(
            r"permission[ _-]?denied|operation not permitted|EACCES|EPERM|sandbox[ _-]?(?:denied|blocked)|"
            r"read-only file system|权限不足|没有权限|无权访问|沙箱.{0,8}(?:阻止|拒绝|限制)", detail, re.I):
        return False
    # Use this lease's actual mode or its started receipt. The project may have changed meanwhile.
    if t.get("run_mode"):
        return t["run_mode"] == "sandbox"
    started = db.one("""SELECT json_extract(payload,'$.run_mode') mode FROM receipts
                        WHERE task_id=? AND type='started' ORDER BY seq DESC LIMIT 1""", t["id"])
    return bool(started and started["mode"] == "sandbox")


def finished(db, tid, ts, by=None, delivery=None):
    t = db.one("SELECT * FROM tasks WHERE id=?", tid)
    data = {"status": t["status"]} | policy_result(t)
    result = continuation.result(t)
    if not t["repo"] and t.get("stops"):
        stops = json.loads(t["stops"])
        if stops and stops[-1].get("resume_note"):
            data["snapshot_note"] = stops[-1]["resume_note"]
    data.update({k: result[k] for k in ("outputs_incomplete", "outputs_note", "outputs_delivery") if result.get(k)})
    if delivery:
        data["delivery"] = delivery
    if t["status"] == "failed":
        output = tail(db, tid, result)
        # A machine may require its own sandbox, or an admin may already have granted access.
        # Only suggest an application if the project still has full access disabled.
        if (sandbox_denial(db, t, result, output) and not fail_reasons.has_sandbox_hint(t["error_msg"])
                and db.one("SELECT 1 FROM projects WHERE name=? AND trusted=0", t["project"] or "default")):
            t["error_msg"] = ((t["error_msg"] or "") + " " + fail_reasons.SANDBOX_HINT).strip()
            db.run("UPDATE tasks SET error_msg=? WHERE id=?", t["error_msg"], tid)
        data.update(error_code=t["error_code"] or "FAILED", error_msg=t["error_msg"] or "", last_output=output)
        if failure := fail_reasons.view(t):
            data["failure"] = failure
        if t["error_code"] == "NO_PROGRESS":
            data.update(stop_facts(t))
        push = result.get("push")
        if not isinstance(push, dict) or not push.get("pushed"):
            # A worker can lose its lease after publishing but before /complete.
            row = db.one("""SELECT payload FROM events WHERE task_id=? AND kind='push'
                            AND json_valid(payload) AND json_extract(payload,'$.pushed')=1
                            ORDER BY id DESC LIMIT 1""", tid)
            push = json.loads(row["payload"]) if row else None
        if isinstance(push, dict) and push.get("pushed"):
            data.update(branch=push.get("branch"), commit_sha=push.get("commit_sha"))
    elif t["status"] == "cancelled":
        data.update(cancelled_by=by, stage=t["stage"], last_output_at=t["last_output_at"])
    backup, push = result.get("push_backup"), result.get("push")
    if isinstance(backup, dict) and isinstance(push, dict) and push.get("pushed") is False:
        aid = backup.get("id")
        if push.get("error") == "PUSH_CREDENTIAL" or backup.get("status") == "blocked":
            data["push_backup"] = {"status": "blocked", "text": "提交含疑似凭证文件，未推送或上传"}
        elif push.get("error"):
            # Only claim a recovery file after this attempt's upload actually completed.
            file = isinstance(aid, str) and db.one("""SELECT name,sha256,size FROM attachments WHERE id=? AND task_id=?
                AND role='output' AND status='ready' AND created_by=? AND created_at>=?
                AND (name LIKE '%.bundle' OR name LIKE '%.patch')""",
                aid, tid, t["worker_id"], t["leased_at"])
            if file:
                saved = {k: backup[k] for k in ("commits", "left_out") if type(backup.get(k)) is int and backup[k] > 0}
                text = f"{saved['commits']} 个提交" if "commits" in saved else "提交"
                text = f"推送失败，{text}已保存为输出文件「{file['name']}」，可直接下载"
                if file["sha256"]:
                    text += f"（sha256 {file['sha256']}）"
                if "left_out" in saved:
                    text += f"；另有 {saved['left_out']} 个提交缺失或不完整，详见文件末尾清单"
                data["push_backup"] = {"status": "uploaded", "id": aid, "name": file["name"], "sha256": file["sha256"],
                                       "size": file["size"], **saved, "text": text}
            else:
                data["push_backup"] = {"status": "failed", "text": "推送和备份上传均失败，代码保留在原终端"}
        if "push_backup" in data and data.get("error_code") == "DELIVERY_PUSH_FAILED":
            data["error_msg"] += "。" + data["push_backup"]["text"]
    write(db, t, ts, "finished", data)


def stop_facts(t, *, retrying=False) -> dict:
    """a NO_PROGRESS stop says what was running last and how long the attempt had waited."""
    try:
        stops = json.loads(t.get("stops") or "[]")
    except ValueError:
        return {}
    last = stops[-1] if isinstance(stops, list) and stops and isinstance(stops[-1], dict) else {}
    facts = {}
    if last.get("reason") == "NO_PROGRESS":
        facts.update({k: last[k] for k in ("last_process", "idle_timeout_s") if last.get(k) is not None})
    if retrying and isinstance(stops, list):
        cp = continuation.checkpoint(stops)
        if cp and not cp["published"]:
            facts.update(to_worker=cp["worker_id"], message=continuation.REASONS["checkpoint"])
    return facts


def retry(db, tid, ts, reason, worker):
    t = db.one("SELECT * FROM tasks WHERE id=?", tid)
    facts = stop_facts(t, retrying=True)
    write(db, t, ts, "retry", {"attempt": t["attempt"], "reason": reason, "from_worker": worker,
                                "to_worker": t["pin_worker"] or "待分配"} | facts)


def started(db, t, ts, label, mode):
    # The scheduler only knows the destination once the next worker claims the task.
    facts = {}
    stops = json.loads(t.get("stops") or "[]")
    policy = policy_result(t)
    channel = "API" if (policy.get("policy_selected") or {}).get("account_type") == "relay" else "订阅"
    last = stops[-1] if stops else {}
    if last.get("reason") == prep_disk.CODE:
        facts = dict(message=prep_disk.moved(last["worker_label"], label, t["worker_id"]))
    elif last.get("reason") == "QUOTA":
        name = "Claude" if t["adapter"] == "claude_code" else "Codex"
        channel_label = channel
        message = last["detail"].removesuffix("，等待改派") + f"，已改用 {name}（{channel_label}）"
        facts = dict(to_adapter=t["adapter"], message=message)
    elif last.get("reason") == "CHANNEL_BUDGET":
        facts = dict(to_adapter=t["adapter"], message=last["detail"].split("，")[0] + "，已切换至" + channel + "继续")
    elif last.get("reason") == "PROVIDER":
        same = (last["worker_id"], last["adapter"]) == (t["worker_id"], t["adapter"])
        action = "已在原通道重试" if same else "已切换至" + channel
        facts = dict(to_adapter=t["adapter"], message=PROVIDER_FAULTS[last["provider_fault"]] + "，" + action)
    elif last.get("reason") == content_block.CODE:
        block = last.get("content_blocked") if isinstance(last.get("content_blocked"), dict) else {}
        name = block.get("name") or content_block.service(last.get("adapter"))[1]
        to_name = content_block.service(t["adapter"])[1]
        message = f"{name} 已拦截请求，已改用 {to_name}"
        facts = dict(to_adapter=t["adapter"], message=message,
                     message_en=f"{name} blocked this request; switched to {to_name}")
    supplement(db, t["id"], "retry", to_worker=t["worker_id"], **facts)
    write(db, t, ts, "started", {"worker_id": t["worker_id"], "worker_label": label or t["worker_id"],
                                  "adapter": t["adapter"],
                                  "started_at": t["leased_at"] or t["started_at"], "run_mode": mode} | policy | facts)
