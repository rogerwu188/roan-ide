"""Authenticated workbench submission and file history. Routing lives in continuation."""
import hashlib
import json
import re

from fastapi import HTTPException

from server import continuation

SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_turns(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, tid TEXT UNIQUE NOT NULL,
 scope TEXT NOT NULL, top INTEGER NOT NULL, digest TEXT NOT NULL, shared_directory TEXT, warning TEXT);
CREATE INDEX IF NOT EXISTS wb_shared ON wb_turns(shared_directory) WHERE shared_directory IS NOT NULL;
CREATE INDEX IF NOT EXISTS wb_top ON wb_turns(scope,top,seq);
CREATE TABLE IF NOT EXISTS wb_history(tid TEXT NOT NULL, aid TEXT NOT NULL, PRIMARY KEY(tid, aid));
"""
# Optional history per turn: at most this many files, and this much to download on a cache miss.
HISTORY_FILES, HISTORY_BYTES, HISTORY_SECONDS = 20, 256 << 20, 120
MISSING = "部分历史附件或输出文件不可用。请查看原任务并按需重新上传。"


def fingerprint(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def scope_for(s, email, project):
    site = s.project()
    member = s.db.one("SELECT created_at FROM members WHERE project=? AND email=?", site, email)
    if member:
        return fingerprint(site, email, member["created_at"], project)


def input_owner(s, email):
    # Project is chosen at submit time. Drafts belong to a membership on this site.
    identity = scope_for(s, email, None)
    if not identity:
        raise HTTPException(403, {"error_code": "SESSION_REQUIRED"})
    return "web:" + identity


UNAVAILABLE = "上一轮会话已结束，无法确认进度或继续执行。请在已接入的工具中重新提交。"


def stranded(s, key):
    """A chain whose next turn could never be leased: every turn has ended and no session was ever bound.
    -> None (continue normally), "fresh" (no turn ever reached a worker or left anything behind), "unsafe"."""
    if s.db.one("SELECT 1 FROM sessions WHERE session_key=?", key):
        return None
    rows = s.db.all("SELECT * FROM tasks WHERE session_key=?", key)
    if not rows or any(r["status"] not in s.TERMINAL for r in rows):
        return None   # an earlier turn is still queued or running: the new one waits behind it
    for r in rows:
        if (r["status"] not in ("failed", "cancelled") or r["worker_id"] or r["pin_worker"] or r["psession"]
                or not r["adapter_auto"] or r["policy_overridden"] or r["handoff_reason"]
                or s._json_list(r["stops"]) or continuation.local_only(s, r)
                or s.db.one("""SELECT 1 FROM events WHERE task_id=? AND kind IN ('leased','started','prep',
                               'attachment','commit') LIMIT 1""", r["id"])
                or s.db.one("SELECT 1 FROM meta WHERE key=?", "failed-bound:" + r["id"])
                or s.db.one("SELECT 1 FROM task_resume WHERE task_id=?", r["id"])
                or s.db.one("SELECT 1 FROM attachments WHERE task_id=? AND role='output' LIMIT 1", r["id"])):
            return "unsafe"
    return "fresh"


def turn(s, t):
    if (t.get("session_key") or "").startswith("continue:"):
        return s.db.one("SELECT * FROM wb_turns WHERE tid=?", t["id"])


def submit(s, body, user, mode, detail=None):
    if user.get("via") != "session" or not user.get("email"):
        raise HTTPException(403, {"error_code": "SESSION_REQUIRED"})
    if body.output_refs:
        raise HTTPException(400, {"error_code": "OUTPUT_REF_RUN_ONLY"})
    if (body.local_snapshot or mode not in ("next", "new") or not body.project or (body.kind or "run") != "run"
            or body.session or body.create_session or body.session_key or body.continue_from
            or body.target or body.workdir):
        raise HTTPException(400, {"error_code": "BAD_WORKBENCH_TASK"})
    db = s.db
    with db.conn.transaction():
        # The workbench selects its own parent and always submits an independent turn.
        body = body.model_copy(update={"append_if_active": False})
        body = s.with_project(user, s.task_models.prepare(s, s.as_client(user, body)))   # an earlier change
        scope = scope_for(s, user["email"], body.project)
        if not scope:
            raise HTTPException(403, {"error_code": "SESSION_REQUIRED"})
        if body.repo and re.search(r"://(?!git@)[^/]*@|[?#]", body.repo):
            raise HTTPException(400, {"error_code": "BAD_REPO", "error_msg": "请使用不含凭据的仓库地址"})
        # Keep pre-snapshot idempotency keys valid across upgrades.
        excluded = {"web_user", "output_refs", "append_if_active", "local_snapshot"}
        if not body.allow_dispatch_tools:
            excluded.add("allow_dispatch_tools")
        if body.workspace is None:
            excluded.add("workspace")
        digest = fingerprint(mode, detail, body.model_dump(mode="json", exclude=excluded))
        if body.idempotency_key:
            key = "wb-turn:" + fingerprint(scope, body.idempotency_key)
            old = db.one("""SELECT w.* FROM tasks t LEFT JOIN wb_turns w ON w.tid=t.id
                            WHERE t.idempotency_key=?""", key)
            if old:
                if old["scope"] != scope or old["digest"] != digest:
                    raise HTTPException(409, {"error_code": "IDEMPOTENCY_KEY_TAKEN"})
                return s.get_task(old["tid"]), False
            body = body.model_copy(update={"idempotency_key": key})
        head = None
        if detail:
            head = db.one("SELECT tid FROM wb_turns WHERE tid=? AND scope=?", detail, scope)
            if not head:
                raise HTTPException(403, {"error_code": "PRIVATE_SESSION"})
        elif mode == "next":
            head = db.one("SELECT tid FROM wb_turns WHERE scope=? AND top=1 ORDER BY seq DESC LIMIT 1", scope)
        # Set here, never taken from the request: it decides whether the turn starts from its parent's delivery.
        body = body.model_copy(update={"base_ref_from": "explicit" if body.base_ref else None})
        if head and s.get_task(head["tid"])["kind"] == "media":
            # Media has no worker conversation to resume or strand.
            head = None
        if head and not detail and not body.repo:
            # A picture order and any other work never share a chain: another executor, and no checkout.
            last = s.get_task(head["tid"])
            drawn = last["task_type"] == "design"
            incoming = s.order_type(body, None, body.push, last if drawn else None)
            if incoming == "video" or (incoming == "design") != drawn:
                head = None
            elif last["repo"] and incoming == "other":
                from server import design_rules
                # General writing tasks start clean. A direct question about this turn may need
                # unpublished local work, so preserve the session and its existing ownership checks.
                if (body.task_type or body.attachments or (body.title and body.title != body.prompt)
                        or not design_rules.asks_about_last_turn(body.prompt)):
                    head = None
        inherited_pin = not (body.pin_worker or body.worker_id)
        explicit = bool(body.adapter)
        if head and (not body.repo or body.repo == s.get_task(head["tid"])["repo"]):
            prior = s.get_task(head["tid"])
            state = (stranded(s, prior["session_key"]) if body.require_parent_delivery
                     or continuation._local_directory(prior) else None)
            if state == "fresh" and not detail:
                head = None   # nothing ever started there: the top box opens a new chain
            elif state:
                raise HTTPException(409, {"error_code": "WORKBENCH_CHAIN_UNAVAILABLE", "error_msg": UNAVAILABLE})
        if head:
            key = s.get_task(head["tid"])["session_key"]
            last = db.one("""SELECT t.* FROM wb_turns w JOIN tasks t ON t.id=w.tid
                             WHERE w.scope=? AND t.session_key=? ORDER BY w.seq DESC LIMIT 1""", scope, key)
            if not last or last["submitter_email"] != user["email"] or s.task_project(last) != body.project:
                raise HTTPException(403, {"error_code": "PRIVATE_SESSION"})
            # An explicit change of repository starts a separate chain, with no inherited checkout or history.
            if not body.repo or body.repo == last["repo"]:
                pin = s.resolve_pin(body.pin_worker or body.worker_id)
                step = body.model_copy(update={"continue_from": last["id"], "pin_worker": None, "worker_id": None})
                body = s.continue_task(step, user)
                root = continuation.session_root(s, key)
                hard = root["pin_worker"] or body.pin_worker
                # Without a repository a machine named now replaces a public one named before.
                fixed = hard if last["repo"] or (hard and s.worker_policy(hard)["state"] != "public") else body.pin_worker
                if pin and fixed and pin != fixed:
                    raise HTTPException(409, {"error_code": "SESSION_PINNED"})
                # A public destination chosen for an earlier turn is not a pin
                # on this one. The session still protects unpublished local work.
                # create_task keeps the machine of a chain without a repository.
                inherited = hard or last["pin_worker"]
                if inherited and s.worker_policy(inherited)["state"] == "public":
                    inherited = None
                body = body.model_copy(update={"pin_worker": pin or inherited})
        task, created = s.create_task(body, user, explicit_adapter=explicit, inherited_pin=inherited_pin, wb=(scope, int(not detail), digest))
        if not created:
            raise HTTPException(409, {"error_code": "IDEMPOTENCY_KEY_TAKEN"})
        return task, True


def checkout_plan(s, t, wb, session, stop):
    """Resolve the actual checkout, separately from the scheduler's choice of station."""
    rows = s.db.all("""SELECT t.id,t.client_key_id,t.submitter_email,t.submitter_member_id,t.project,t.repo,
        t.session_key, t.status,t.worker_id,t.adapter,t.base_ref,t.push,t.leased_at,t.finished_at,t.stops,
        t.result, w.shared_directory FROM wb_turns w JOIN tasks t ON t.id=w.tid
        WHERE w.scope=? AND t.session_key=? AND w.seq<? AND t.worker_id IS NOT NULL
        ORDER BY w.seq""", wb["scope"], t["session_key"], wb["seq"])
    directories = {}
    pending = None
    previous = None
    blocked = {"_blocked": "workbench_local"}
    for r in rows:
        if r["status"] not in s.TERMINAL:
            return {"_blocked": "session_busy"}
        if not continuation.same_scope(s, t, r):
            return {"_blocked": "session_scope"}
        directory = r["shared_directory"] or r["id"]
        station = (r["worker_id"], r["adapter"], r["base_ref"])
        if not r["shared_directory"] or (directory not in directories and s.db.one(
                "SELECT 1 FROM task_deletions WHERE task_id=?", directory)):
            # A surviving turn now owns the shared checkout of its deleted predecessor.
            directories[directory] = station
        if directories.get(directory) != station:
            return blocked
        previous = r
        if not t["repo"]:
            continue
        data = continuation.result(r)
        sha = data.get("commit_sha")
        checkpoint = continuation.checkpoint(s._json_list(r["stops"]))
        if pending and directory != pending[0]:
            return blocked
        if checkpoint and not checkpoint["published"]:
            if checkpoint["worker_id"] != r["worker_id"]:
                return blocked
            pending = (directory, checkpoint["commit_sha"])
        # A later read-only turn reports its own HEAD as base. That is not a push.
        if pending and data.get("base_commit") not in (None, pending[1]):
            return blocked
        pushed = continuation.published(s, r)
        if pushed and not (isinstance(data.get("push"), dict) and data["push"].get("skipped")):
            if pending and pushed["commit_sha"] != pending[1] and data.get("base_commit") != pending[1]:
                return blocked
            pending = None
        elif (sha and sha != data.get("base_commit")) or (not pending and continuation.local_only(s, r)):
            if not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{40}", sha):
                return blocked
            pending = (directory, sha)
    if stop:
        if stop["published"]:
            return blocked if pending else {}
        directory = wb["shared_directory"] or t["id"]
        if wb["shared_directory"]:
            origin = directories.get(directory)
            if not origin or origin[0] != stop["worker_id"] or origin[2] != t["base_ref"]:
                return blocked
        if pending and pending[0] != directory:
            return blocked
        return {"_wb_directory": directory, "_wb_head": stop["commit_sha"]}
    if not previous:
        return {}
    if (not session or station != (session["worker_id"], session["adapter"], t["base_ref"])
            or t["push"] == "1" or previous["push"] == "1"
            or t["push"] != previous["push"]):
        return blocked if pending else {}
    plan = {"_wb_directory": directory, "_wb_previous": previous["id"]}
    if pending:
        if ((t["pin_worker"] and t["pin_worker"] != session["worker_id"])
                or (not t["adapter_inherited"] and t["adapter"] and t["adapter"] != session["adapter"])):
            return blocked
        plan["_wb_head"] = pending[1]
    return plan


def history(s, t):
    """Web turns or the direct ancestry of an authorized API conversation."""
    if not turn(s, t):
        rows = []
        if continuation.optional_restore(s, t):
            for p in continuation._chain(s, t):
                if (p["status"] not in s.TERMINAL or p["session_key"] != t["session_key"]
                        or not continuation._same_submitter(s, t, p)):
                    break
                rows.append(p)
        return rows
    rows = s.db.all("""SELECT t.* FROM tasks t JOIN wb_turns w ON t.id=w.tid
                       WHERE t.session_key=? AND w.seq<(SELECT seq FROM wb_turns WHERE tid=?)
                       ORDER BY w.seq DESC LIMIT 9""", t["session_key"], t["id"])
    if len(rows) == 9:
        rows[-1] = continuation.session_root(s, t["session_key"])
    return [r for r in rows if r["status"] in s.TERMINAL and continuation.same_scope(s, t, r)]


def candidates(s, tid):
    # Inputs only from the member's frozen choice (WB-ATTACH): a file left out of that turn never comes back here.
    return s.db.all(f"""SELECT * FROM attachments WHERE task_id=? AND {s.CHOSEN_SQL}
                       ORDER BY role DESC,created_at,id LIMIT 21""", tid)


def recorded(s, row, a):
    """The database half of `usable`: owner, state, expiry, digest and a safe name. No storage call."""
    expected = row["worker_id"]
    if a["role"] == "input":
        if row.get("client_key_id"):
            expected = "client:" + row["client_key_id"]
        elif row.get("submitter_email"):
            expected = input_owner(s, row["submitter_email"])
        else:
            expected = "api" if continuation.admin_run(s, row) else None
    elif not turn(s, row) and (not row.get("leased_at") or a["created_at"] < row["leased_at"]):
        return False
    if not expected or a["created_by"] != expected:
        return False
    return ready_file(s, a) and safe_name(s, a["name"])


def ready_file(s, a):
    """Check file state and digest. The caller verifies ownership and the file name."""
    return not (a["role"] not in ("input", "output") or a["status"] != "ready" or not a["ready_at"]
                or a["expires_at"] <= s.now() or a["size"] < 0
                or not re.fullmatch("[a-fA-F0-9]{64}", a["sha256"] or ""))


# File names only; text keeps continuation.excerpt as it is. The excerpt redaction hides every run of 24+ letters,
# digits, "-" and "_", which also covers names like tool-linux-x86_64-65c1550dffed. Such a run is accepted here only
# when each of its parts is recognisably a word, a version, a date, a platform or (once) a short commit.
NAME_MAX = 200
NAME_RULES = (
    ("连接地址", re.compile(r"(?i)://|www\.|git@")),
    ("路径符号", re.compile(r"[/\\?\r\n]")),
    ("凭证文件类型", re.compile(r"(?i)^\.?env\b|\.(pem|key|p12)$|^id_rsa")),
    ("凭据相关词语", re.compile(r"(?i)token|secret|credential|password|密钥|密码")),
    ("授权头或接口密钥字样", re.compile(r"(?i)authorization|bearer|api[_ -]?key")),
    ("会话编号", re.compile(r"(?i)原生会话|native[_ -]?(?:session[_ -]?)?id|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")),
    ("邮箱", re.compile(r"[A-Za-z0-9._%+-]@[A-Za-z0-9.-]")),
)
KEY_PREFIX = re.compile(r"(?i:(?<![a-z0-9])sk-|gh[pousr]_|github_pat_|ark_[cd]_|AKIA)|eyJ")
KEY_LIKE = re.compile(r"(?i:sk-|native[-_:]|gh[pousr]_|github_pat_|ark_[cd]_|AKIA)[A-Za-z0-9._-]|eyJ[A-Za-z0-9_.-]{10}")
NAME_RUN = re.compile(r"[A-Za-z0-9_-]+")
NAME_KNOWN = re.compile(
    r"(?i)x86|x64|x32|i[3-6]86|amd64|arm64|armv\d[a-z]{0,2}|aarch64|riscv64|s390x|ppc64(?:le)?|win(?:32|64)|linux(?:32|64)?"
    r"|darwin|(?:manylinux|musllinux|macosx?|ubuntu|debian|node|glibc|cp|py|python|el|v|r|rc|alpha|beta|build)\d{1,4}")
NAME_WORD = re.compile(r"[A-Z]?[a-z]{1,15}|[A-Z]{1,12}|(?:[A-Z][a-z]{2,11}){2,3}")
NAME_NUMBER = re.compile(r"\d{1,8}|\d{10}|\d{12}|\d{14}|\d{8}[Tt]\d{4}(?:\d\d)?[Zz]?")
NAME_COMMIT = re.compile(r"g?[0-9a-f]{7,12}")


def ordinary(run):
    """A run of [A-Za-z0-9_-] made only of words, versions, dates, platforms and at most one short commit."""
    if KEY_PREFIX.search(run):
        return False
    commits = same = size = 0
    for part in filter(None, re.split("[-_]", run)):
        if NAME_KNOWN.fullmatch(part):
            same = 0
            continue
        # four neighbours of one length (ABCD-EFGH-IJKL-MNOP) are a grouped code, not words
        same, size = (same + 1 if len(part) == size else 1), len(part)
        if same > 3 and size > 3:
            return False
        if NAME_NUMBER.fullmatch(part):
            continue
        if NAME_WORD.fullmatch(part) and (len(part) < 5 or re.search("(?i)[aeiouy]", part)):
            continue
        commits += 1
        if commits > 1 or not NAME_COMMIT.fullmatch(part):
            return False
    return True


def name_problem(s, name):
    """Why a file is not carried over, as a message that never repeats the name; None when the name is fine."""
    if len(name) > NAME_MAX:
        return f"长度超过 {NAME_MAX} 个字符"
    rule = next((label for label, pattern in NAME_RULES if pattern.search(name)), None)
    if not rule:
        rest = NAME_RUN.sub(lambda m: "x" if (len(m[0]) > 23 or KEY_LIKE.search(m[0])) and ordinary(m[0]) else m[0], name)
        if KEY_LIKE.search(rest):
            rule = "密钥或令牌前缀"
        elif s.SECRETISH.search(rest):
            rule = "疑似密钥的连续字符"
        elif " ".join(rest.split()) != rest:
            rule = "多余空白"
        elif continuation.excerpt(s, rest, [], NAME_MAX) != rest:
            rule = "正文脱敏规则"
    return rule and f"命中「{rule}」规则"


def safe_name(s, name):
    return not name_problem(s, name)


def usable(s, row, a):
    if not recorded(s, row, a):
        return False
    try:
        s.check_object(a)
    except HTTPException:
        return False
    return True


def history_scope(t, wb):
    """Local cache namespace: site, member, project (all in wb scope) and this session."""
    return fingerprint(wb["scope"], t["session_key"])


def history_files(s, t, worker):
    """Optional history manifest. Reads the database only: no signing, no storage call."""
    entries, names, missing = [], [], False
    for row in history(s, t):
        data = continuation.result(row)
        if row["error_code"] == "OUTPUT_UPLOAD" or s.db.one("""SELECT 1 FROM events WHERE task_id=?
                AND kind='attachment' AND json_valid(payload) AND (json_extract(payload,'$.error') IS NOT NULL
                OR json_extract(payload,'$.skipped')) LIMIT 1""", row["id"]):
            missing = True
        ready = set()
        for a in candidates(s, row["id"]):
            if len(entries) >= HISTORY_FILES:
                missing = True
                break
            if not usable(s, row, a):
                missing = True
                continue
            entries.append({k: a[k] for k in ("id", "task_id", "role", "name", "size", "sha256")})
            names.append([row["id"], a["role"], a["name"]])
            if a["role"] == "output":
                ready.add(a["name"])
        expected = data.get("outputs")
        paths = re.findall(r"outputs/([\w.-]+)", str(data.get("final_text") or ""))
        if isinstance(expected, list):
            paths.extend(n for n in expected if isinstance(n, str))
        if any(name.rstrip(".") not in ready and name.rstrip(".") + ".zip" not in ready for name in paths):
            missing = True
    capable = s.has_feature(worker, "wb_history")
    s.db.run("DELETE FROM wb_history WHERE tid=?", t["id"])
    # The manifest belongs to this lease only: a retry (same machine or another), a takeover or a rebuild gets
    # its own, and signing refuses a manifest written for any other lease.
    s.db.run("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", HISTORY_LEASE + t["id"], lease_of(t, worker["id"]))
    if capable:
        for e in entries:
            s.db.run("INSERT OR IGNORE INTO wb_history(tid,aid) VALUES(?,?)", t["id"], e["id"])
    s.db.run("UPDATE wb_turns SET warning=? WHERE tid=?", MISSING if missing else None, t["id"])
    if capable:
        note = ("历史文件为可选资料，worker 会先用本机同会话已校验副本，其余按额度下载，压缩包不自动解包；"   # i18n-skip
                "实际可用以本轮历史清单为准，历史路径不代表文件可取回或网页已发布。")
    else:
        note = "本工位版本不带入历史文件，以下仅为原单记录，请查看原单或按需重新上传；历史路径不代表文件可取回或网页已发布。"   # i18n-skip
    note += json.dumps(names, ensure_ascii=False)
    if missing:
        note += "上传失败或未核验的文件可能仅在本机留存，不能假定本轮可用。" + MISSING  # i18n-skip: executor only
    if not capable:
        return None, note
    return history_spec(t, history_binding(s, t), entries), note


def history_binding(s, t):
    wb = turn(s, t)
    if wb:
        return wb
    # A separate namespace per principal, member incarnation, site, project and repository.
    scope = fingerprint("api", s.project(), s.task_project(t), t["repo"], continuation.identity(t),
                        t["submitter_member_id"])
    return {"scope": scope, "digest": scope, "seq": None}


HISTORY_LEASE = "wb-history-lease:"


def lease_of(t, worker_id):
    return fingerprint(worker_id, t.get("attempt"), t.get("leased_at"))


def lease_ok(s, t, owner):
    """The caller proves this exact lease (worker, attempt, leased_at), which has not expired, the manifest was
    written for it, and the member, project, grants and original scope of the turn still hold now."""
    wb = turn(s, t)
    if (owner.attempt is None or owner.leased_at is None or owner.attempt != t["attempt"]
            or owner.leased_at != t["leased_at"] or owner.worker_id != t["worker_id"]
            or not t.get("lease_expires_at") or t["lease_expires_at"] <= s.now()):
        return False
    mark = s.db.one("SELECT value FROM meta WHERE key=?", HISTORY_LEASE + t["id"])
    if not mark or mark["value"] != lease_of(t, owner.worker_id):
        return False
    if not wb:
        return continuation.optional_restore(s, t)
    email = t.get("submitter_email")
    return bool(email and scope_for(s, email, s.task_project(t)) == wb["scope"] and continuation.authorized(s, t))


def history_spec(t, wb, entries):
    # Sent to a capable worker on every workbench turn, so even the first turn's verified files
    # can be kept locally for the session's later turns.
    return {"scope": history_scope(t, wb), "files": entries, "bytes": HISTORY_BYTES, "seconds": HISTORY_SECONDS}


# WB-HIST-RACE: what a history signature depends on. Lease renewals (lease_expires_at) and leased->running are
# not changes of the lease; expiry and the active status are checked on every read instead.
LEASE_FIELDS = ("id", "kind", "worker_id", "attempt", "leased_at", "project", "submitter_email", "client_key_id",
                "repo", "session_key")
SOURCE_FIELDS = ("id", "status", "worker_id", "submitter_email", "client_key_id", "project", "repo", "session_key")


def lease_state(s, tid, owner, ids):
    """Read now from the database (never from the request's snapshot, no storage call): the caller's task when it
    still holds this exact, unexpired lease with the original member, project, grants and scope, the files of the
    requested ids still in its manifest, still in their turn's frozen choice and still usable, and a proof
    fingerprint of all of it. None when the lease no longer holds (cancelled, retried, taken over, expired...)."""
    try:
        t = s.owned_task(tid, owner)
    except HTTPException:
        return None
    if not t or not lease_ok(s, t, owner):
        return None
    wb = history_binding(s, t)
    mark = s.db.one("SELECT value FROM meta WHERE key=?", HISTORY_LEASE + tid)
    allowed = sorted(r["aid"] for r in s.db.all("SELECT aid FROM wb_history WHERE tid=?", tid))
    rows = {r["id"]: r for r in history(s, t)} if allowed else {}
    pairs = {}
    for aid in ids:
        if aid not in allowed:
            continue
        a = s.db.one(f"SELECT * FROM attachments WHERE id=? AND {s.CHOSEN_SQL}", aid)
        row = rows.get(a["task_id"]) if a else None
        if row and recorded(s, row, a):
            pairs[aid] = (row, a)
    proof = fingerprint({k: t.get(k) for k in LEASE_FIELDS}, [wb["seq"], wb["scope"], wb["digest"]],
                        mark and mark["value"], allowed,
                        [[aid, {k: row.get(k) for k in SOURCE_FIELDS}, a] for aid, (row, a) in pairs.items()])
    return {"task": t, "pairs": pairs, "proof": proof}


def warn_missing(s, t):
    """Mark this turn's history incomplete only while the same lease still holds, in one statement: a slow
    request of an older attempt never writes its warning onto a retry, a takeover or a rebuilt turn."""
    s.db.run(f"""UPDATE wb_turns SET warning=? WHERE tid=?
                 AND EXISTS (SELECT 1 FROM tasks WHERE id=? AND worker_id=? AND attempt=? AND leased_at=?
                             AND status IN ({",".join("?" * len(s.ACTIVE))}))
                 AND EXISTS (SELECT 1 FROM meta WHERE key=? AND value=?)""",
             MISSING, t["id"], t["id"], t["worker_id"], t["attempt"], t["leased_at"], *s.ACTIVE,
             HISTORY_LEASE + t["id"], lease_of(t, t["worker_id"]))


def sign_history(s, t, ids, owner):
    """URLs for files of this lease's manifest only. The task, lease, manifest and attachments are read from the
    database before signing and again before the response leaves; signing (storage I/O) holds no lock. If anything
    changed meanwhile (cancel, retry on the same machine, takeover, expiry, revoked member or project, rebuilt
    membership, manifest or attachment no longer the same), nothing is handed out. Failures are reported, never
    raised."""
    ids = list(dict.fromkeys(ids))
    gone = {"files": [], "missing": ids}
    before = lease_state(s, t["id"], owner, ids)
    if not before:
        return gone
    files, missing = [], []
    for aid in ids:
        pair = before["pairs"].get(aid)
        view = {}
        if pair:
            try:
                view = s.attach_view(pair[1], s.LEASE_URL_TTL)   # checks the object key, then signs
            except (HTTPException, s.attach.StorageError, ValueError, OSError):
                view = {}
        if not view.get("url"):
            missing.append(aid)
            continue
        files.append({k: view[k] for k in ("id", "name", "size", "sha256", "url")})
    after = lease_state(s, t["id"], owner, ids)
    if not after:
        return gone             # no longer this lease: no URL, and no warning onto whoever holds the turn now
    if after["proof"] != before["proof"]:
        files, missing = [], ids
    if missing:
        warn_missing(s, after["task"])
    return {"files": files, "missing": missing}
