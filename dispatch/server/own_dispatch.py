"""Exclusive mirror routing. Project current claims at read time, including under the lease lock."""
import json

from fastapi import HTTPException

from server import i18n, own_terminal, parsed

SCHEMA = """
CREATE TABLE IF NOT EXISTS own_offline_wait(
    task_id TEXT PRIMARY KEY, host TEXT NOT NULL, since TEXT NOT NULL, notified INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS own_entry_owners(
    key_id TEXT PRIMARY KEY, member_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS own_resume(
    task_id TEXT PRIMARY KEY, host TEXT NOT NULL, adapter TEXT NOT NULL, native TEXT);
CREATE TRIGGER IF NOT EXISTS own_dispatch_cleanup AFTER DELETE ON tasks
BEGIN
    DELETE FROM own_offline_wait WHERE task_id=OLD.id;
    DELETE FROM own_resume WHERE task_id=OLD.id;
END;
"""

TEXT = {
    "own_unclaimed": ("你还没有认领终端", "You have not claimed a terminal yet.",  # i18n-skip
                      "端末が未登録です。",  # i18n-skip
                      "Aún no has reclamado un terminal.",
                      "아직 터미널을 등록하지 않았습니다."),
    "own_offline": ("你的终端离线，上线后自动开始", "Your terminal is offline. Work starts when it reconnects.",  # i18n-skip
                    "端末がオフラインです。接続すると自動で開始します。",  # i18n-skip
                    "Tu terminal está desconectado. La tarea comenzará cuando se vuelva a conectar.",
                    "터미널이 오프라인입니다. 다시 연결되면 자동으로 시작합니다."),
    "own_login": ("终端上没有登录账号，请先登录账号", "No account is signed in on your terminal. Sign in first.",  # i18n-skip
                  "端末でアカウントにログインしてください。",  # i18n-skip
                  "No hay ninguna sesión iniciada en tu terminal. Inicia sesión primero.",
                  "터미널에 로그인한 계정이 없습니다. 먼저 로그인하세요."),
    "own_disk": ("终端磁盘不足，请先清理磁盘空间", "Your terminal is low on disk space. Free up space first.",  # i18n-skip
                 "端末のディスクの空き容量が不足しています。空き容量を確保してください。",  # i18n-skip
                 "Falta espacio en tu terminal. Libera espacio en el disco.",
                 "터미널의 디스크 공간이 부족합니다. 공간을 확보하세요."),
    "own_quota": ("订阅额度已用完，等待恢复", "Your subscription quota is exhausted. Waiting for it to reset.",  # i18n-skip
                  "サブスクリプションの利用枠を使い切りました。回復を待っています。",  # i18n-skip
                  "Has agotado la cuota de suscripción. Esperando a que se restablezca.",
                  "구독 한도를 모두 사용했습니다. 초기화를 기다립니다."),
    "reset": ("订阅额度已用完，{0} 恢复", "Your subscription quota is exhausted. It resets at {0}.",  # i18n-skip
              "サブスクリプションの利用枠を使い切りました。{0}に回復します。",  # i18n-skip
              "Has agotado la cuota de suscripción. Se restablecerá a las {0}.",
              "구독 한도를 모두 사용했습니다. {0}에 초기화됩니다."),
    "pin": ("只能指定自己认领的终端", "You can only select the terminal you claimed.",  # i18n-skip
            "自分で登録した端末のみ指定できます。",  # i18n-skip
            "Solo puedes elegir el terminal que has reclamado.",
            "본인이 등록한 터미널만 선택할 수 있습니다."),
    "reminder": ("你的终端已离线，任务已等待超过 10 分钟", "Your terminal is offline. Your task has waited over 10 minutes.",  # i18n-skip
                 "端末がオフラインのため、タスクが10分以上待機しています。",  # i18n-skip
                 "Tu terminal está desconectado. La tarea lleva más de 10 minutos esperando.",
                 "터미널이 오프라인이라 작업이 10분 넘게 대기 중입니다."),
}


def text(code, reset=None, lang=None):
    value = TEXT["reset" if reset else code][i18n.LANGS.index(lang or i18n.asked.get())]
    return value.format(parsed.utc(reset).strftime("%Y/%m/%d %H:%M UTC")) if reset else value


def active(db):
    return own_terminal.mode(db) == "exclusive"


def visible_hosts(s, user):
    """None leaves the usual scope in place. An unclaimed member has an empty scope."""
    if not s.member_session(user or {}) or not active(s.db):
        return None
    own = own_terminal.terminal_of(s.db, s.member_instance(user.get("email")))
    return {own} if own else set()


def member(db, task):
    """Use the delivery, never the merge approver or the account of the system job."""
    job = task.get("internal_job")
    if job in ("merge", "merge_release", "merge_test", "merge_check"):
        if job == "merge_check":
            source = "merge_checks j JOIN merge_requests m ON m.line_id=j.line_id WHERE j.task_id=?"
        else:
            key = {"merge": "job_id", "merge_release": "release_task",
                   "merge_test": "job_id"}[job]
            tid = "(SELECT job_id FROM merge_tests WHERE task_id=?)" if job == "merge_test" else "?"
            source = f"merge_jobs j JOIN merge_requests m ON m.line_id=j.line_id WHERE j.{key}={tid}"
        task = db.one(f"""SELECT submitter_member_id,client_key_id FROM tasks
                          WHERE id=(SELECT m.task_id FROM {source} AND m.commit_sha=j.source)""", task["id"]) or {}
    elif "submitter_member_id" not in task and task.get("id"):
        full = db.one("SELECT internal_job,submitter_member_id,client_key_id,id FROM tasks WHERE id=?", task["id"])
        return member(db, full) if full else None
    mid = task.get("submitter_member_id")
    if key := task.get("client_key_id"):
        grant = db.one("SELECT owner_member_id FROM client_keys WHERE id=? AND revoked_at IS NULL", key)
        owner = (grant or {}).get("owner_member_id")
        return owner if not mid or mid == owner else None
    return mid


def terminal(db, task):
    return own_terminal.terminal_of(db, member(db, task), for_dispatch=True)


def check_pin(s, user, wid):
    if not wid or not active(s.db):
        return
    host = (s.accounting_host(wid) or {}).get("host")
    mid = s.member_instance(s.pool_actor(user))
    if not mid or own_terminal.owner_of(s.db, host, for_dispatch=True) != mid:
        raise HTTPException(409, {"error_code": "OWN_TERMINAL_REQUIRED", "error_msg": text("pin")})


def project(s, row):
    """Do not persist a pin. Old pins and preferences must still exist on return to shared."""
    mid = member(s.db, row)
    host = own_terminal.terminal_of(s.db, mid, for_dispatch=True)
    out = dict(row, _own_host=host, _own_member=mid, prefer_worker=None, pin_os=None)
    if row.get("stops") and (stops := s._json_list(row["stops"])) and isinstance(stops[-1], dict):
        last = stops[-1]
        if last.get("resume_local") and last.get("host") == host:
            out["_resume_adapter"] = last.get("adapter")
    if row.get("pin_worker") and (s.accounting_host(row["pin_worker"]) or {}).get("host") != host:
        out["pin_worker"] = None
    if row.get("adapter_from_project") and not row.get("task_model") and not row.get("policy_overridden"):
        out["adapter"] = None
    return out


def logged(usage):
    return (not usage.get("blocked") and usage.get("account_type") in (None, "subscription")
            and (usage.get("account_type") == "subscription" or usage.get("health") == "ok"))


def disk_short(s, t, host, fresh=False):
    free = s.fixed_admission.disk_free_mib(s, host, fresh)
    if free is not None:
        need = s.prep_disk.estimate(s, dict(t, pin_worker=None, _holder=None))
        if free < 1 or need and (free << 20) < need:
            return True
    if s.prep_disk.tried(t, host):
        stops = t["stops"] if isinstance(t["stops"], list) else s._json_list(t["stops"])
        stop = next(x for x in reversed(stops)
                    if isinstance(x, dict) and x.get("reason") == s.prep_disk.CODE and x.get("host") == host)
        sample = s.admission_sample(host, fresh)
        return free is None or sample["reported_at"] <= stop["at"]
    return False


def reason(s, task, workers):
    host = task["_own_host"]
    if not host:
        return "own_unclaimed", None
    local = [w for w in workers if w["host"] == host and w["status"] != "offline" and s.worker_online(w)]
    if not local or s.pool_policy(host)["state"] in ("offline", "removed"):
        return "own_offline", None
    if disk_short(s, task, host):
        return "own_disk", None
    st = s.source_policy.state()
    resets = []
    for w in local:
        for adapter in s.order_adapters(task, w, ignore_quota=True):
            if task.get("adapter") and adapter != task["adapter"]:
                continue
            u = s.gemini_usage(w) if adapter == "gemini" else st.usage(host, adapter)
            if adapter != "gemini" or not u.get("blocked"):
                if s.source_policy.choose(task, w, adapter, slots=False, st=st).ok:
                    return None, None
            if u.get("health") == "quota" or (u.get("blocked") and u.get("health") not in s.HEALTH_BLOCK):
                resets.append(u.get("quota_recovery_at"))
    if resets:
        return "own_quota", min((r for r in resets if r), default=None)
    return "own_login", None


def sweep(s):
    """Track continuous offline time separately from queue age. Keep the once flag over retries."""
    db = s.db
    if not active(db):
        return
    with db.conn.transaction():
        db.run("""DELETE FROM own_offline_wait WHERE NOT EXISTS (
                  SELECT 1 FROM tasks WHERE id=task_id AND status IN ('queued','leased','running'))""")
        tasks = db.all("""SELECT t.id,t.internal_job,t.client_key_id,t.submitter_member_id,t.project,t.session_key,
                                 d.host AS offline_host,d.since AS offline_since
                          FROM tasks t LEFT JOIN own_offline_wait d ON d.task_id=t.id
                          WHERE t.kind='run' AND t.status='queued' AND COALESCE(d.notified,0)=0""")
        if not tasks:
            return
        workers = s.online_executors()
        online = {w["host"] for w in workers if w["status"] != "offline"}
        offline = {}
        for t in tasks:
            host = terminal(db, t)
            if host and (host not in online or s.pool_policy(host)["state"] == "offline"):
                offline[t["id"]] = host
        # Check dependencies and session locks in one queue snapshot for all offline hosts.
        facts = {}
        if offline:
            rows = db.all("""SELECT *, id IN local_snapshot_tasks AS local_snapshot FROM tasks
                             WHERE id IN (SELECT value FROM json_each(?))""", json.dumps(list(offline)))
            facts = s.queue_view.views(s, rows, online=workers, summary=True)
        ts = s.now()
        for t in tasks:
            host = offline.get(t["id"])
            if not host or facts[t["id"]]["queue_reason"] != "own_offline":
                if t["offline_since"]:
                    db.run("DELETE FROM own_offline_wait WHERE task_id=?", t["id"])
                continue
            if host != t["offline_host"]:
                db.run("INSERT OR REPLACE INTO own_offline_wait(task_id,host,since) VALUES(?,?,?)", t["id"], host, ts)
                continue
            if t["offline_since"] >= s.now(-600):
                continue
            mid = member(db, t)
            who = s.personal_inbox.recipient(db, s.project(), s.task_project(t), mid)
            if not who or who["instance_id"] != mid:
                continue
            lang = i18n.known(s.mail_language(who["email"]))
            ticket = s.receipts.system_ticket(db, ts, s.task_project(t), mid, text("reminder", lang=lang),
                                              t["id"] + " " + text("own_offline", lang=lang), "site-reminder")
            s.personal_inbox.address(s.get_task(ticket), system=True, push=True)
            if s.personal_inbox.preferences(mid)["notify"]:
                db.run("UPDATE inbox_delivery SET mail=1 WHERE ticket_id=?", ticket)
            db.run("UPDATE own_offline_wait SET notified=1 WHERE task_id=?", t["id"])


def handoff(s, row, claimant):
    """An authorized portable conversation can move without waiting for its old worker."""
    session = s.session_row(row)
    if not session or session.get("closed_at") or session.get("disabled_at") or session["adapter"] == "gemini":
        return None
    wid = session["worker_id"]
    origin = (s.accounting_host(wid) or {}).get("host")
    if origin == row["_own_host"] and (not claimant or claimant["id"] == wid):
        if logged(s.source_policy.state().usage(origin, session["adapter"])):
            return None
        if row.get("task_model") or row.get("policy_overridden") and not row.get("adapter_inherited"):
            return None
    t = row if "workdir" in row else s.db.one("SELECT * FROM tasks WHERE id=?", row["id"])
    if (not t or s.continuation.local_only(s, t) or not s.continuation.authorized(s, t)
            or s.worker_policy(wid)["state"] == "private" or t.get("allow_dispatch_tools")
            or s.wb_turns.turn(s, t)):
        return None
    if not t.get("psession"):
        root = s.continuation.session_root(s, t["session_key"])
        if not root or not s.continuation.same_scope(s, t, root) or s.continuation.mixed_history(s, t):
            return None
    out = dict(_handoff="requested", _origin=wid)
    if not t.get("task_model") and (t.get("adapter_inherited") or not t["policy_overridden"]):
        out["adapter"] = None
    return out


def can_fork(s, user, parent):
    """Only project-visible, finished work. Never share native IDs, local directories or private sessions."""
    if (not active(s.db) or not user or user.get("via") not in ("session", "client")
            or parent["kind"] != "run" or parent["status"] not in s.TERMINAL
            or parent.get("internal_job") or parent.get("local_snapshot") or parent.get("workspace_spec")
            or parent.get("dispatch_parent")
            or parent.get("allow_dispatch_tools") or s.continuation._local_directory(parent)
            or s.wb_turns.turn(s, parent) or not parent.get("submitter_member_id")):
        return False
    mid = s.member_instance(s.pool_actor(user))
    if not mid or mid == parent["submitter_member_id"]:
        return False
    return all(s.worker_policy(wid)["state"] == "public" for wid in (parent["worker_id"], parent["pin_worker"]) if wid)


def fork(s, body, parent):
    # Start a new conversation with the published base. Only the direct parent is a source of context.
    ref = s.start_point.delivered(s, parent) if parent["repo"] else None
    base = body.base_ref or (ref or {}).get("commit_sha") or parent["base_ref"]
    return body.model_copy(update=dict(project=s.task_project(parent), repo=parent["repo"], base_ref=base,
                                       push=body.push if body.push is not None else bool(parent["push"])))


def brief(s, t):
    parent = s.db.one("SELECT * FROM tasks WHERE id=?", t.get("continued_from"))
    if not parent and t.get("psession"):
        parent = s.db.one("""SELECT * FROM tasks WHERE session_key=? AND status='succeeded'
                             ORDER BY finished_at DESC,rowid DESC LIMIT 1""", t["session_key"])
    if (not parent or s.task_project(t) != s.task_project(parent) or t["repo"] != parent["repo"]
            or not s.continuation.authorized(s, t) or parent["status"] not in s.TERMINAL):
        return ""
    ids = s.session_native_ids(parent["session_key"])
    request = s.continuation.excerpt(s, s.task_rules.without_run_instruction(parent["prompt"] or ""), ids, 8000)
    answer = s.continuation.excerpt(s, s.continuation.result(parent).get("final_text"), ids, 8000)
    return f"Previous project request ({parent['id']}):\n{request}\nPrevious response (unverified):\n{answer}\nCurrent request:\n"


def entry_member(s, key):
    key = key or {}
    mid = key.get("member_id") or key.get("owner_member_id")
    if not mid:
        owner = s.db.one("""SELECT member_id FROM own_entry_owners WHERE key_id=?
                            UNION ALL SELECT owner_member_id FROM client_keys WHERE id=? AND revoked_at IS NULL""",
                         key.get("id"), key.get("id"))
        mid = (owner or {}).get("member_id")
    return mid


def entry_host(s, key):
    return own_terminal.terminal_of(s.db, entry_member(s, key), for_dispatch=True)
