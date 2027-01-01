"""Append cleanup operations independently of the latest machine summary."""
import json
import re
from collections import defaultdict

from common import cleanup_text, dedicated

UID = re.compile(r"[a-f0-9]{32}")
TASK = re.compile(r"(?:^|/)(t_[a-f0-9]{16})(?:-retry-[0-9]+)?(?:/|$)")
PRIVATE = re.compile(r"[\x00-\x1f\ud800-\udfff?#]|://|(?:^|/)[.][.]?(?:/|$)|"
                     r"(?:^|[/._-])(?:token|password|auth|api[_-]?key|id_rsa|id_ed25519|key|pem)(?:$|[/._-])"
                     r"|credential|secret|(?:^|/)\.(?:env(?:[./]|$)|ssh|aws|gnupg|kube|netrc)", re.I)
REASONS = dict(published="代码已上传，并已核对", verified="任务已结束，代码和成果已核对",
               retired="已确认可以清理的工作目录", pending="有内容尚未确认，已单独存放，等待重新上传或管理员确认",
               isolated="敏感文件已单独存放在本机", checkout="代码副本，已确认可以恢复",
               session_slimmed="对话使用的代码副本，已确认可以恢复", uploaded="成果已上传，并已确认收到",
               render="制作画面时生成的中间文件", temporary="过期的临时文件",
               rebuildable="可以重新生成的缓存，或已核对的残留目录", bytecode="程序运行时生成的缓存，可以重新生成",
               expired="已超过保留时间", input_cache="任务所需文件的缓存，可以重新下载",
               spare="过期的备用代码副本", not_reached="本轮还没有检查",
               cloud_full="磁盘已满", unverifiable="无法确认是否可以安全清理",
               waived="已确认不再保留本机副本", sweep="整轮清理")
WORDS = {v for k, v in vars(dedicated).items() if k.isupper() and isinstance(v, str)}


def checked(raw, labels):
    if not isinstance(raw, dict):
        raise ValueError()
    for key in ("id", "run"):
        if not isinstance(raw.get(key), str) or not UID.fullmatch(raw[key]):
            raise ValueError()
    if (raw.get("scope") not in ("quick", "full", "dedicated", "confirmed")
            or raw.get("action") not in ("started", "deleted", "partial", "failed", "kept", "finished", "interrupted")
            or not isinstance(raw.get("path"), str) or len(raw["path"]) > 4096
            or not isinstance(raw.get("reason"), str)):
        raise ValueError()
    for key in ("bytes", "freed_bytes", "at"):
        if key == "bytes" and raw.get(key) is None:
            continue
        if type(raw.get(key)) is not int or not 0 <= raw[key] < 2**63:
            raise ValueError()
    row = {key: raw.get(key) for key in ("id", "run", "scope", "at", "path", "action", "bytes", "freed_bytes")}
    if PRIVATE.search(row["path"]):
        row["path"] = "[已隐藏]"
    reason = raw["reason"]
    row["reason"] = REASONS.get(reason) or labels.get(reason) or (reason if reason in WORDS else "需要进一步确认")
    if reason == "directory_open" and cleanup_text.valid_program(raw.get("program")):
        row["reason"] = cleanup_text.open_by(raw["program"])
    row["locations"] = []
    if row["scope"] == "dedicated":
        receipt = raw.get("receipt")
        if isinstance(receipt, str) and UID.fullmatch(receipt):
            row["locations"].append("dedicated/receipts/" + receipt + ".age")
        branch = raw.get("branch")
        if isinstance(branch, str) and re.fullmatch(r"ar/dedicated-[0-9a-f]{32}-rescue", branch):
            row["locations"].append("refs/heads/" + branch)
    elif reason in ("verified", "retired", "pending", "isolated", "uploaded") and (match := TASK.search(row["path"])):
        row["task_id"] = match[1]
    return row


def receive(app, worker_id, batch):
    """Acknowledge only after commit. Never accept URLs, object keys or error messages from workers."""
    if not isinstance(batch, list) or not 1 <= len(batch) <= 128:
        return
    rows = [checked(raw, app.CLEANUP_KEPT_LABELS) for raw in batch]
    db = app.db
    host = app.require_worker(worker_id)["host"]
    tasks = {r["task_id"] for r in rows if "task_id" in r and r["action"] != "started"}
    locations = defaultdict(list)
    with db.conn.transaction():
        if tasks:
            marks = ",".join("?" for _ in tasks)
            for a in db.all(f"""SELECT a.task_id,a.id FROM attachments a JOIN tasks t ON t.id=a.task_id
                              WHERE t.worker_id=? AND a.role='output' AND a.status='ready'
                              AND a.task_id IN ({marks}) ORDER BY a.id""", worker_id, *tasks):
                locations[a["task_id"]].append(app.output_download_path(a["task_id"], a["id"]))
        for row in rows:
            if row.get("task_id") in locations:
                row["locations"] = locations[row["task_id"]]
            db.run("""INSERT INTO cleanup_history(host,worker,run,event,action,item) VALUES(?,?,?,?,?,?)
                    ON CONFLICT(host,worker,event) DO UPDATE SET action=excluded.action,item=excluded.item
                    WHERE cleanup_history.action='started' AND excluded.action!='started'
                    AND cleanup_history.run=excluded.run""",
                   host, worker_id, row["run"], row["id"], row["action"], json.dumps(row, ensure_ascii=False))
    return rows[-1]["id"]


def history(db, host, run, before, limit):
    sql, args = "SELECT seq,worker,item FROM cleanup_history WHERE host=?", [host]
    if run:
        sql += " AND run=?"
        args.append(run)
    if before is not None:
        sql += " AND seq<?"
        args.append(before)
    limit = min(200, max(1, limit))
    rows = db.all(sql + " ORDER BY seq DESC LIMIT ?", *args, limit + 1)
    return dict(items=[dict(json.loads(row["item"]), worker=row["worker"]) for row in rows[:limit]],
                next_before=rows[limit - 1]["seq"] if len(rows) > limit else None)
