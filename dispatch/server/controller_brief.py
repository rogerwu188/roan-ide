"""The durable project brief. Never persist task state or accept it back from a reader."""
import json
import re
from datetime import datetime

from fastapi import HTTPException

from common import deployment, tool_preview
from server import merge_queue, project_board

SCHEMA = """
CREATE TABLE IF NOT EXISTS project_briefs(
 project TEXT PRIMARY KEY, version INTEGER NOT NULL, content TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS project_decisions(
 project TEXT NOT NULL, id INTEGER NOT NULL, entry TEXT NOT NULL, supersedes INTEGER,
 PRIMARY KEY(project,id), UNIQUE(project,supersedes));
"""

MESSAGES = {
    "CONTROLLER_FORBIDDEN": (
        "仅管理员或项目负责人本人的客户端可操作。", "Use the administrator's or project lead's own client.",
        "관리자 또는 프로젝트 책임자 본인의 클라이언트만 사용할 수 있습니다.",
        "Usa el cliente personal del administrador o responsable del proyecto.",
        "管理者またはプロジェクト責任者本人のクライアントから操作してください。"),  # i18n-skip
    "CONTROLLER_DISABLED": (
        "此项目未开启主控换班。", "Controller handover is disabled for this project.",
        "이 프로젝트의 담당 AI 인계가 꺼져 있습니다.", "El relevo de IA está desactivado en este proyecto.",
        "このプロジェクトでは管理 AI の引き継ぎが無効です。"),  # i18n-skip
    "CONTROLLER_BUSY": (
        "已有主控，请等交班或报到期限届满。", "A controller is active. Wait for handover or expiry.",
        "담당 AI가 있습니다. 인계 또는 만료를 기다리세요.", "Hay una IA activa. Espera el relevo o el vencimiento.",
        "管理 AI が稼働中です。引き継ぎまたは応答期限までお待ちください。"),  # i18n-skip
    "CONTROLLER_STALE": (
        "主控已更换或席位已过期。请停止操作，查看最新交接记录。",
        "The AI in charge has changed or the seat has expired. Stop and check the latest handover.",
        "담당 AI가 바뀌었거나 권한이 만료되었습니다. 작업을 멈추고 최신 인계 기록을 확인하세요.",
        "La IA responsable ha cambiado o el turno ha caducado. Detente y consulta el último relevo.",
        "管理 AI が交代したか、担当期限が切れました。操作を中止し、最新の引き継ぎ記録を確認してください。"),  # i18n-skip
    "CONTROLLER_SCOPE": (
        "主控不能执行此操作。请记入等负责人处理。", "The AI cannot do this. Leave it for the project lead.",
        "담당 AI가 할 수 없는 작업입니다. 책임자 처리 대기 목록에 적으세요.",
        "La IA no puede hacerlo. Anótalo para el responsable del proyecto.",
        "管理 AI はこの操作を実行できません。責任者の対応待ちとして記録してください。"),  # i18n-skip
    "CONTROLLER_INVALID": (
        "请检查请求字段和格式。", "Check the request fields and format.",
        "요청 필드와 형식을 확인하세요.", "Revisa los campos y el formato de la solicitud.",
        "リクエストの項目と形式を確認してください。"),  # i18n-skip
    "CONTROLLER_TASK": (
        "此任务不可用。", "This task is unavailable.", "이 작업을 사용할 수 없습니다.", "Esta tarea no está disponible.",
        "このタスクは利用できません。"),  # i18n-skip
    "CONTROLLER_AUTO_REQUIRED": (
        "项目须先开启自动合并发布。", "Enable automatic merge and release for this project first.",
        "먼저 프로젝트 자동 병합 및 배포를 켜세요.", "Activa primero la integración y publicación automáticas.",
        "先にこのプロジェクトの自動マージとリリースを有効にしてください。"),  # i18n-skip
    "CONTROLLER_ACTION_FAILED": (
        "操作未完成，请检查权限和任务状态。", "Action failed. Check permissions and task state.",
        "작업에 실패했습니다. 권한과 작업 상태를 확인하세요.", "La operación falló. Revisa los permisos y el estado de la tarea.",
        "操作が完了しませんでした。権限とタスクの状態を確認してください。"),  # i18n-skip
    "BRIEF_CONFLICT": (
        "档案已更新，请核对当前内容后重试。", "The brief changed. Review the current version before retrying.",
        "기록이 변경되었습니다. 최신 내용을 확인하고 다시 시도하세요.",
        "La ficha cambió. Revisa la versión actual antes de volver a intentarlo.",
        "記録が更新されました。最新の内容を確認してから再試行してください。"),  # i18n-skip
    "BRIEF_SECRET": (
        "该栏疑似含有密钥、令牌或密码，请移除。", "Remove the possible key, token or password from this field.",
        "이 필드에서 키, 토큰 또는 비밀번호로 보이는 내용을 제거하세요.",
        "Retira de este campo la posible clave, token o contraseña.",
        "この欄にキー、Token、パスワードが含まれている可能性があります。削除してください。"),  # i18n-skip
    "BRIEF_TOO_LARGE": (
        "该栏或整份档案超出大小限制。", "Field or brief size limit exceeded.",
        "필드 또는 전체 기록의 크기 제한을 초과했습니다.", "El campo o la ficha supera el tamaño máximo.",
        "入力欄または記録全体のサイズが上限を超えています。"),  # i18n-skip
}


def error(status, code, **extra):
    zh, en, ko, es, ja = MESSAGES[code]
    return HTTPException(status, dict(error_code=code, error_msg=zh, error_msg_en=en,
                                      error_msg_ko=ko, error_msg_es=es, error_msg_ja=ja, **extra))


def require(condition, field=None):
    if not condition:
        raise error(400, "CONTROLLER_INVALID", **({"field": field} if field else {}))


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


# Use the board's credential and URL rules, the tool preview's provider rules and
# the scheduler's opaque token rule. Also cover quoted JSON, PEM and short passwords.
ASSIGNMENT = re.compile(
    r"""(?i)(?:token|passwd|password|secret|api[ _-]?key|authorization|密钥|令牌|密码|비밀번호|contraseña)"""
    r"""["']?\s*(?:[:=：]|是|为)\s*["']?[^\s"']|-----BEGIN [A-Z ]*PRIVATE KEY-----""")
MIRROR_PRIVATE = re.compile(
    rf"(?i){re.escape(deployment.SITE_DOMAIN) or '(?!)'}|"
    r"[%％$¥₩€]|(?:价格|比例|单价|费率|定价|가격|비율|precio|proporción)"
    r"|\b(?:price|pricing|ratio|rate|usd|cny|krw|eur)\b|(?<![\dT:])\d{1,3}\s*[:：/]\s*\d{1,3}(?![\d:Z])|\d\s*元")


def mirror_view(value):
    """Also protect a mirror restored from a database that used to be the primary."""
    if isinstance(value, list):
        return [mirror_view(v) for v in value]
    if isinstance(value, dict):
        return {key: mirror_view(v) for key, v in value.items()}
    return "" if isinstance(value, str) and MIRROR_PRIVATE.search(value) else value


def secret(s, value, *, opaque=True):
    return (project_board._SECRET.search(value) or tool_preview.redact_text(value) != value
            or ASSIGNMENT.search(value) or (opaque and s.SECRETISH.search(value)))


def clean(s, text, limit=500):
    """An excerpt of externally supplied text. Withhold the entire field on a match."""
    text = text or ""
    if secret(s, text, opaque=False):
        return ""
    return project_board.scrub(text)[:limit]


def check_text(s, field, value, *, required=False, opaque=True):
    require(isinstance(value, str) and (not required or value.strip()), field)
    if secret(s, value, opaque=opaque):
        raise error(400, "BRIEF_SECRET", field=field)
    if s.mirror_models.is_mirror(s.db) and MIRROR_PRIVATE.search(value):
        raise error(403, "CONTROLLER_SCOPE", field=field)


def visible(s, user, member):
    local, args = s.ide_remote.list_filter(s, user)
    return (f"""({local}) AND created_at>=? AND NOT EXISTS (
        SELECT 1 FROM inbox_delivery d WHERE d.ticket_id=tasks.id AND d.system=0 AND d.member_id IS NOT ?)""",
            [*args, s.db.conn.display_since or "", member])


def tasks(s, user, project, member, where, args, limit=100, columns=""):
    clause, bindings = visible(s, user, member)
    return s.db.all(f"""SELECT id,kind,title,status,created_at,finished_at {columns} FROM tasks
                      WHERE COALESCE(project,'default')=? AND {where} AND {clause}
                      ORDER BY created_at DESC, rowid DESC LIMIT ?""", project, *args, *bindings, limit)


def progress(s, user, project, member, items):
    ids = [item["task_id"] for item in items if item.get("task_id")]
    if not ids:
        return items
    rows = tasks(s, user, project, member, "id IN (SELECT value FROM json_each(?))", [encode(ids)])
    statuses = {r["id"]: r["status"] for r in rows}
    merges = merge_queue.merge_for(list(statuses))
    result = []
    for item in items:
        tid = item.get("task_id")
        if not tid:
            result.append(item)
            continue
        merge = merges.get(tid, {})
        release = merge.get("release_state")
        if not release:
            release = "published" if merge.get("published") else "awaiting_release" if merge.get("awaiting_release") else None
        result.append(dict(item, status=statuses.get(tid, "unavailable"), merge_state=merge.get("state"),
                           release_state=release, published=bool(merge.get("published") or release == "published"),
                           latest_task_id=merge.get("latest_task_id")))
    return result


def pending(s, user, project, member):
    rows = tasks(s, user, project, member, "kind='inbox' AND status IN ('queued','running')", [], 20,
                 ",target,substr(prompt,1,2000) prompt")
    for row in rows:
        for key in ("target", "title", "prompt"):
            row[key] = clean(s, row[key], 2000)
    return rows


def merges(s, project):
    rows = s.db.all("""SELECT m.task_id,m.title,m.state,m.commit_sha,m.merged_commit,m.awaiting_release,
                     m.updated_at,EXISTS(SELECT 1 FROM merge_inbox_links l WHERE l.line_id=m.line_id
                     AND l.outcome IS NULL AND l.release_requested=1) release_requested
                     FROM merge_requests m JOIN tasks t ON t.id=m.task_id
                     WHERE m.project=? AND COALESCE(t.project,'default')=m.project AND t.created_at>=?
                     AND (m.state='pending' OR m.awaiting_release=1)
                     ORDER BY m.updated_at DESC,m.line_id LIMIT 20""", project, s.db.conn.display_since or "")
    for row in rows:
        row.update(title=clean(s, row["title"]), awaiting_release=bool(row["awaiting_release"]),
                   release_requested=bool(row["release_requested"]))
    return rows


def load(s, project):
    row = s.db.one("SELECT * FROM project_briefs WHERE project=?", project)
    fields = json.loads(row["content"]) if row else dict(goal="", in_progress=[], awaiting_user="",
                                                       next_check="", last_handover=None)
    fields["decisions"] = [json.loads(r["entry"]) for r in s.db.all(
        "SELECT entry FROM project_decisions WHERE project=? ORDER BY id", project)]
    return dict(project=project, version=row["version"] if row else 0, **fields)


def read(s, user, project, member):
    brief = load(s, project)
    brief["in_progress"] = progress(s, user, project, member, brief["in_progress"])
    return brief


def append_decisions(s, project, history, entries, author, now):
    require(isinstance(entries, list) and entries, "decisions")
    active = {e["id"] for e in history} - {e.get("supersedes") for e in history}
    for item in entries:
        require(isinstance(item, dict) and item.get("source") in ("user", "controller"), "decisions")
        key = "quote" if item["source"] == "user" else "text"
        require(item.keys() <= {"source", key, "supersedes"}, "decisions")
        check_text(s, "decisions", item.get(key), required=True)
        if "supersedes" in item:
            old = item["supersedes"]
            require(type(old) is int and old in active, "decisions")
            active.remove(old)
        entry = dict(item, id=len(history) + 1, at=now, author=author)
        history.append(entry)
        s.db.run("INSERT INTO project_decisions(project,id,entry,supersedes) VALUES(?,?,?,?)",
                 project, entry["id"], encode(entry), item.get("supersedes"))


def size(field, value):
    n = len(encode(value).encode("utf-8"))
    if n > (65536 if field == "decisions" else 16384):
        raise error(413, "BRIEF_TOO_LARGE", field=field)
    return n


def update(s, user, project, author, now, version, changes, *, handover=None):
    require(type(version) is int and version >= 0, "version")
    member = author["member_id"]
    brief = load(s, project)
    if brief["version"] != version:
        raise error(409, "BRIEF_CONFLICT", current=read(s, user, project, member))
    if handover is not None:
        size("last_handover", handover)
        check_text(s, "last_handover", handover.get("note"), required=True)
        brief["last_handover"] = dict(handover, author=author, at=now)
    else:
        require(isinstance(changes, dict) and changes and
                changes.keys() <= {"goal", "decisions", "in_progress", "awaiting_user", "next_check"})
        for field, value in changes.items():
            size(field, value)
            if field == "decisions":
                append_decisions(s, project, brief[field], value, author, now)
                continue
            if field == "in_progress":
                require(isinstance(value, list) and len(value) <= 100, field)
                for item in value:
                    require(isinstance(item, dict) and item.keys() <= {"task_id", "note"}, field)
                    check_text(s, field, item.get("note", ""), required="task_id" not in item)
                    if "task_id" in item:
                        check_text(s, field, item["task_id"], required=True)
                        require(re.fullmatch(r"t_[0-9a-f]{16}", item["task_id"]), field)
                if any(i.get("status") == "unavailable" for i in progress(s, user, project, member, value)):
                    raise error(404, "CONTROLLER_TASK", field=field)
            elif field == "next_check":
                check_text(s, field, value)
                if value:
                    require(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", value), field)
                    datetime.fromisoformat(value[:-1])
            else:
                check_text(s, field, value)
            brief[field] = value
    content = {k: v for k, v in brief.items() if k not in ("project", "version")}
    if sum(size(k, v) for k, v in content.items()) > 98304:
        raise error(413, "BRIEF_TOO_LARGE", field="brief")
    del content["decisions"]
    # Version check, append-only inserts, brief write and audit share BEGIN IMMEDIATE.
    s.db.run("""INSERT INTO project_briefs(project,version,content) VALUES(?,?,?)
              ON CONFLICT(project) DO UPDATE SET version=excluded.version,content=excluded.content""",
             project, version + 1, encode(content))
    return read(s, user, project, member)
