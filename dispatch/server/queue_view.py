"""Read-only queued-run projection. Never call try_lease or persist a prediction."""
import json
from collections import Counter, defaultdict

from common.executor_limits import PROVIDER_FAULTS
from server import continuation, fixed_admission, site_plan, source_policy, startup, task_models, worker_admission
from server import i18n, member_quota, isolation, lease_evidence, own_dispatch, settlement_admission

PARENT_STATUS = {**continuation.STATUS_ZH, "leased": "准备中", "running": "运行中", "failed": "失败"}

FAULTS = {"adapter_startup_timeout": "执行器" + startup.STARTUP_LABEL,
          "adapter_low": "执行器额度偏低", "adapter_probe": "执行器探测未通过",
          "adapter_auth": "登录失效，重新登录后自动继续", "adapter_missing": "执行器未安装", "adapter_model": "执行器模型不可用"}

FAULTS.update({"adapter_" + key: PROVIDER_FAULTS[key] + "，" + what for key, what in {
    "api_balance": "充值后自动继续", "api_auth": "更新密钥后自动继续", "api_temporary": "恢复后自动继续"}.items()})

TEXT = {
    **{k: v[0] for k, v in own_dispatch.TEXT.items() if k.startswith("own_")},
    **FAULTS,
    **settlement_admission.WAIT_TEXT,
    member_quota.WAIT: member_quota.word("wait", "zh"),
    **site_plan.LABELS,
    **fixed_admission.TEXT,
    "adapter_conflict": "执行器与首个任务或会话限制冲突",
    "workbench_local": "本地进展无法安全接续，请确认原工位、基线及推送分支",
    "workbench_upgrade": "工位程序版本过旧，无法保留本地进度。升级后将自动继续。",
    "workbench_stranded": continuation.STRANDED,
    "local_snapshot_unsupported": "等待支持本地项目快照的工位",
    "workspace_unsupported": "等待支持 ROAN IDE 本地项目的工位",
    "checkout_unsupported": "等待支持指定检出范围的工位",
    "branch_repair_unsupported": "等待支持独立分支补救验证的合规工位（branch_repair）",
    "parent_not_delivered": "前序任务缺少已推送的代码提交，无法继续",
    "session_scope": "会话身份、项目授权或仓库不匹配，等待恢复",
    "dispatcher_scope": "提交人暂无项目权限，授权后继续",
    "dispatcher_gone": "提交人接入已失效，任务无法继续。请使用有效接入重新提交。",
    "session_busy": "等待同会话前序任务完成",
    "project_concurrency": "项目并发已满",
    "worker_offline": "目标机器离线",
    "heavy_cap_full": "高负载任务名额已满",
    "adapter_quota_exhausted": "匹配的执行器额度已用完",
    "pinned_worker_busy": "指定机器工位已满",
    "memory_short": "机器内存不足，等待释放",   # MEM-ROOM (维护者 2026-12-22): 内存不够时先不接新单
    "memory_pressure": "内存压力高，暂停接收任务",
    "slots_full": "可用工位已满",
    "reserved_slots": "仅剩预留工位",
    "project_session_unavailable": "等待可用的项目会话",
    "no_matching_executor": "暂无匹配的可用执行器",
    "local_login": "登录 GPT 或 Claude 后，排队的任务会自动开始。",
    "awaiting_lease": "等待可用工位接收任务",
    "attachments_preparing": "附件准备中",
    "merge_wait": "等前面的任务合并完",
    "multiple_blockers": "暂无可接收任务的机器",
    "slots_paused": "已暂停接收任务",
    "local_limit": "本机并发已满",
    "local_memory": "本机已启用内存保护，暂停接收任务",
    "local_slow": worker_admission.SLOW_REASON,
    "append_unsupported": "等待支持当前追加内容的工位",
    "draining": "暂停接收任务",
    None: "排队原因暂不可用",
}


DISPATCHER_BLOCKS = ("dispatcher_scope", "dispatcher_gone")

# Optional four-way explanation when no station can take the turn now. Existing queue_reason codes
# stay unchanged so older clients keep working; clients that know this field can tell apart an
# origin that is not actually polling for leases, exhausted capacity, missing capability and a
# hard binding that must not be transferred.
ORIGIN_NOT_CLAIMING = "origin_not_claiming"
CAPACITY_EXHAUSTED = "capacity_exhausted"
CAPABILITY_MISSING = "capability_missing"
NOT_TRANSFERABLE = "not_transferable"
SUBSCRIPTION_FULL = "subscription_full"
CAPABILITY_BLOCKS = {"workbench_upgrade", "branch_repair_unsupported", "checkout_unsupported", "append_unsupported",
                     "local_snapshot_unsupported", "workspace_unsupported"}
CAPABILITY_CODES = CAPABILITY_BLOCKS | {
    "no_matching_executor", *FAULTS, *fixed_admission.TEXT}
CAPACITY_CODES = {"pinned_worker_busy", "memory_short", "memory_pressure", "slots_full", "heavy_cap_full", "project_concurrency",
                  "reserved_slots", "adapter_quota_exhausted", "slots_paused", "multiple_blockers",
                  "local_limit", "local_memory", "local_slow"}
# An inherited pin waits for its machine: these say that machine cannot take the order yet.
PIN_WAIT_CODES = CAPACITY_CODES - {"project_concurrency"} | {"worker_offline"}
BINDING_CODES = {"session_scope", "adapter_conflict", "parent_not_delivered", "session_busy",
                 "worker_offline", "project_session_unavailable", "workbench_stranded",
                 "workbench_local", "dispatcher_scope", "dispatcher_gone", "draining"}


def polling_worker(s, t, wid):
    """That worker has a lease poll open that could actually take this turn."""
    return continuation.origin_polling(s, t, wid)


def claiming_worker(s, t, wid, origin_session):
    """A polling worker that can be expected to claim now. The projection already decided whether
    the origin keeps the turn: `_handoff == "unpolled"` means its poll was stuck past the grace,
    so an open flag on that worker is not claiming. No second eligibility or history lookup."""
    if not polling_worker(s, t, wid):
        return False
    if origin_session and wid == origin_session.get("worker_id"):
        return t.get("_handoff") != "unpolled"
    return True


def queue_detail(s, t, code, meta, session):
    blocked = t.get("_blocked")
    if blocked:
        return CAPABILITY_MISSING if blocked in CAPABILITY_BLOCKS else NOT_TRANSFERABLE
    if t.get("_holder"):
        return NOT_TRANSFERABLE
    portable = bool(t.get("_handoff") or t.get("_affinity"))
    bound = bool(t.get("pin_worker") or t.get("_only") or t.get("psession") or t.get("_isolated") or t.get("workdir")
                 or (t.get("session_key") and session) or getattr(s, "prefer_active", lambda _: None)(t))
    origin = None
    if portable:
        origin = t.get("_origin") or (meta or {}).get("target")
        if origin and not session:
            session = s.db.one("SELECT worker_id, adapter FROM sessions WHERE session_key=?",
                               t.get("session_key"))
    awaiting = (meta or {}).get("awaiting") or []
    if code == "awaiting_lease":
        if any(claiming_worker(s, t, wid, session if wid == origin else None) for wid in awaiting):
            return None          # a qualified station is polling and will take it
        if portable:
            if origin in awaiting:
                return ORIGIN_NOT_CLAIMING
            return CAPACITY_EXHAUSTED if t.get("_handoff") == "busy" else None
        return NOT_TRANSFERABLE if bound else None
    if code in CAPACITY_CODES:
        return CAPACITY_EXHAUSTED
    if code in CAPABILITY_CODES:
        return CAPABILITY_MISSING if portable or not bound else NOT_TRANSFERABLE
    if code in BINDING_CODES:
        return NOT_TRANSFERABLE
    return None


def pin_wait(s, wid):
    return f"等待原任务指定的 {s.machine_label(wid)} 空闲"


def session_wait(s, t, why):
    """Why this order still waits for the one before it: (zh, en), or None for a plain session."""
    if why == "delivery":
        parent = s.db.one("""SELECT id,status FROM tasks WHERE id=(SELECT continued_from FROM tasks WHERE id=?)
                             AND status IN ('failed','cancelled')""", t["id"])
        if parent:
            return (f"前序任务 {parent['id']} {PARENT_STATUS[parent['status']]}，需等待其交付代码",
                    f"Predecessor {parent['id']} {parent['status']} without delivering code. This order requires delivery.")
    text = continuation.WAITS.get(why)
    head = text and continuation.blocking_turn(s, t)
    return tuple(line.format(id=head) for line in text) if head else None


def restricted(s, user):
    return bool(user.get("client_id") or s.restricted_machine_view(user) or s.allowed_projects(user) is not None)


def positions(s, user, limited):
    # receipts.ahead order, not a forecast of lease order. Bound the response
    # work even when the queue is large. Never derive a local rank by subtraction.
    where, args = "", ()
    if limited:
        if not user.get("client_id"):
            return {}
        where, args = " AND client_key_id=?", (user["client_id"],)
    rows = s.db.all("""SELECT id, project FROM tasks WHERE status='queued' AND kind='run'"""
                    + where + " ORDER BY priority,created_at,rowid LIMIT 4096", *args)
    counts, result = Counter(), {}
    for row in rows:
        key = s.task_project(row) if limited else None
        counts[key] += 1
        result[row["id"]] = counts[key]
    return result


def session_state(s, runs):
    auto = defaultdict(lambda: defaultdict(list))
    projects = {t["project"] for t in runs if s.project_auto(t)}
    keys = {t["session_key"] for t in runs if t["session_key"]}
    if projects:
        for r in s.db.all(f"""SELECT * FROM project_sessions
                WHERE closed_at IS NULL AND disabled_at IS NULL AND project IN ({','.join('?' * len(projects))})""",
                          *projects):
            if r["adapter"] == "gemini" and not s.gemini_psession_ok(r):
                continue          # re-enrolled / unbound: never an active named session any more
            key = s.ps_key(r["project"], r["name"])
            keys.add(key)
            auto[r["project"]][r["worker_id"]].append((key, r))
    # Same FIFO as session_busy, even for two submissions at the same instant.
    busy = {}
    if keys:
        busy = {r["session_key"]: r for r in s.db.all("""
            SELECT session_key, id, active FROM (
                SELECT session_key, id, status!='queued' active,
                       row_number() OVER (PARTITION BY session_key ORDER BY status='queued',created_at,rowid) n
                FROM tasks WHERE status IN ('queued','running','leased')
                AND session_key IN (SELECT value FROM json_each(?))
            ) WHERE n=1""", json.dumps(list(keys)))}

    return auto, busy


def redact_history(events):
    """Only redact response copies. Historical waiting receipts can carry global facts."""
    for event in events:
        if "queue_position" in event:
            event["queue_position"] = None
        if event.get("type") == "waiting":
            for field in ("worker_id", "running_task_id", "ahead", "reserved_for", "wait_reason_text"):
                if field == "wait_reason_text" and ((event.get("reason") or "").startswith("own_")
                                                    or event.get(field) == TEXT["sandbox_unavailable"]):
                    continue
                if field in event:
                    event[field] = None


def heavy_full(s, host, counts):
    if host not in counts:
        counts[host] = {"full": s.host_heavy_full(host)}
    return counts[host]["full"]


@source_policy.scope()
def views(s, tasks, user=None, online=None, heavy_counts=None, *, summary=False,
          projected=None, preprojected=False, awaiting=None, check_settlement=True, for_receipt=False):
    """`projected`: optional dict filled with each run's projected row so a caller that also needs
    the route (list) does not project the same row twice. `preprojected`: rows are already the
    result of continuation.project (detail/waiting views) and must not be projected again."""
    runs = [t for t in tasks if t["kind"] == "run" and t["status"] == "queued"]
    if not runs:
        return {}
    user = user or s.CUR_USER.get() or s.mcp_app.CURRENT_USER.get() or {}
    limited = restricted(s, user)
    # Scheduled waiting receipts have no request user. Only include the reset
    # for this order's eligible routes, without exposing the machine inventory.
    show_reset = not limited or for_receipt
    ranks = {} if summary else positions(s, user, limited)
    workers = s.online_executors() if online is None else online
    online_by_id = {w["id"]: w for w in workers if w["status"] != "offline"}
    local = (s.db.terminals.local_logins.get(next(iter(online_by_id)))
             if len(online_by_id) == 1 and s.config.standalone() else None)
    auto, busy = session_state(s, runs)
    # Most orders have no additions. Avoid a compatibility query per worker per
    # order on list/overview requests, including when the original worker is old.
    appended = {r["task_id"] for r in s.db.all("""SELECT DISTINCT task_id FROM task_additions
        WHERE task_id IN (SELECT value FROM json_each(?)) AND state IN ('pending','received')""",
        json.dumps([t["id"] for t in runs]))}
    preparing_inputs = s.input_prep.texts(s, [t["id"] for t in runs])
    drain = s.draining()
    caps = {r["name"]: r["concurrency_limit"] for r in s.db.all("SELECT name, concurrency_limit FROM projects")}
    # Request-local only. Re-read worker state, quota and bindings on every call.
    policies, paused, quota, invalid = {}, {}, {}, {}
    full, limits, running, budgets, rooms, memory_labels = {}, {}, {}, {}, {}, {}
    labels = {} if summary or limited else {
        row["id"]: (f'{row["num"]}#机' if row["num"] is not None else row["host"])
        for row in s.db.all("SELECT w.id,w.host,m.num FROM workers w LEFT JOIN machines m ON m.host=w.host")}
    if heavy_counts is None:
        heavy_counts = {}
    for wid, w in online_by_id.items():
        host = w["host"]
        if host not in policies:
            rooms[host] = s.host_mem_room(host)
            policies[host] = s.pool_policy(host)
            paused[host] = s.lease_paused(host)
            quota[host], invalid[host] = set(), {}
            for adapter, usage in source_policy.state().accounts(host).items():
                if adapter == "gemini" or not usage["blocked"]:
                    continue
                if usage["health"] in s.HEALTH_BLOCK - {"quota"}:
                    invalid[host][adapter] = usage["health"]
                else:
                    quota[host].add(adapter)
        limits[wid], running[wid], full[wid] = s.slot_facts(w)
        budgets[wid] = s.worker_budget(w)

    # Count preparation as a subset of occupied slots, never a second reservation.
    preparing = Counter()
    if not summary and not limited:
        for row in s.db.all("""SELECT w.host,t.adapter,count(*) n FROM tasks t JOIN workers w ON w.id=t.worker_id
                               WHERE t.kind='run' AND t.status='leased' GROUP BY w.host,t.adapter"""):
            preparing[row["host"], row["adapter"]] = row["n"]

    def machine(wid):
        if wid not in labels:
            return ""
        policy = policies[online_by_id[wid]["host"]] if wid in online_by_id else s.worker_policy(wid)
        return labels[wid] if policy["state"] == "public" else ""

    def slot_text(wid, host, adapter):
        limit = limits[wid][adapter]
        if not limit:
            return TEXT["slots_paused"]
        used = running[wid].get(adapter, 0)
        if adapter == "gemini" and used < limit:
            return "订阅账号并发已满"
        if limited or adapter == "gemini":
            return "工位已满"
        prep = preparing[host, adapter]
        return f"工位已满（{used}/{limit}" + (f"，含准备中的任务 {prep} 个" if prep else "") + "）"

    def explain(code, meta, *, english=False):
        text = meta.get("text", TEXT[code])
        if code == "awaiting_lease":
            names = dict.fromkeys(name for wid in meta["awaiting"] if (name := machine(wid)))
            routes = dict.fromkeys(meta.get("gateways", {}).values())
            return ("、".join(names) + " " if names else "") + text + ("，" + "、".join(routes) if routes else "")
        if notes := meta.get("notes"):
            # Restricted callers get the reason, never a host name, number or load.
            def line(wid, note):
                name = machine(wid)
                if wid in meta["short_number"] and name.endswith("#机"):
                    name = name[:-1]
                if english and wid in meta["memory"]:
                    note = meta["memory"][wid]["mem_status_label_en"]
                    if name.endswith("#机"):
                        name = "#" + name[:-2]
                return f"{name} {note}".strip()
            lines = dict.fromkeys(line(wid, note) for wid, note in notes.items())
            return (" · " if english else "；").join(lines)
        name = machine(meta.get("target"))
        return f"{name} {text}" if name else text

    matched, picks = {}, {}

    def reason(t, session, target, pass_blocked):
        meta = {"target": target, "awaiting": [], "notes": {}, "short_number": set()}
        if stopped := site_plan.admission(s.db):
            return stopped, None, {"awaiting": []}
        if s.db.plan.paused:
            return "site_paused", None, {"awaiting": []}
        if s.auto_open.trial_task(s, t) and all(s.auto_open.blocked(s, t, w) for w in online_by_id.values()):
            return "trial_unavailable", None, {"awaiting": []}
        if target and s.db.plan.hosts is not None:
            owner = online_by_id.get(target) or s.accounting_host(target)
            if owner and owner["host"] not in s.db.plan.hosts:
                return "site_limit", None, {"awaiting": []}
        if t["id"] in preparing_inputs:
            meta["text"] = preparing_inputs[t["id"]]
            return "attachments_preparing", None, meta
        if target:
            owner = online_by_id.get(target) or s.accounting_host(target)
            if owner and (block := s.placement_block(t, owner)):
                return block, None, meta
        key = s.task_project(t)
        if t.get("_blocked"):
            return t["_blocked"], None, meta
        prev = busy.get(t["session_key"])
        if prev and not pass_blocked and (prev["active"] or prev["id"] != t["id"]):
            return "session_busy", target, meta
        if key not in caps:
            return None, target, meta
        if drain:
            return "draining", target, meta
        if session and (session.get("closed_at") or session.get("disabled_at")):
            return "project_session_unavailable", None, meta
        if session and t["session_key"] and session["worker_id"] != target:
            return None, None, meta
        if target and target not in online_by_id:
            return "worker_offline", target, meta
        if target and policies[online_by_id[target]["host"]]["state"] == "offline":
            return "worker_offline", target, meta
        attach = bool(t["n_attach"]) if "n_attach" in t else s.needs_attachments(t)
        sessions = auto.get(key) if s.project_auto(t) else None
        if sessions:
            # same rule as the lease: a named Gemini session is a candidate only while its binding and this
            # task's own Gemini grant still cover it (unified in app.gemini_session_visible); other executors'
            # named sessions are kept unchanged. No valid session leaves the task to ordinary executors.
            sessions = {wid: [(k, r) for k, r in entries if s.gemini_session_visible(t, wid, r)]
                        for wid, entries in sessions.items()}
            sessions = {wid: pairs for wid, pairs in sessions.items() if pairs} or None
        outcomes = defaultdict(list)
        waiting_for_subscription = set()
        excluded = set()
        faults = set()
        pin = t.get("pin_worker")
        needs_prep = s.needs_prep(t)
        protocol_available = False
        # Rows with the same frozen policy and adapter constraints share their matches.
        same = matched.setdefault((t["adapter"], bool(session), (session or {}).get("adapter"), bool(t.get("psession")),
                                   t.get("policy_items"), t.get("policy_plan"), t.get("task_model"), t.get("policy_overridden")), {})
        for wid, w in online_by_id.items():
            host = w["host"]
            if "_own_host" in t and host != t["_own_host"]:
                continue
            if target and wid != target:
                continue
            if t.get("pin_os") and s.worker_os(w) != s.os_family(t["pin_os"]):
                continue  # a released pin stays on the same OS family
            if "_own_host" in t or host in s.member_terminals.hosts(s) or s.member_terminals.only(s, t):
                if not s.pool_access(t, w):
                    continue
            elif not s.pool_allowed(policies[host], t.get("pool_actor"), bool(pin or t.get("psession"))):
                continue
            if w.get("maintenance_at") or ("_own_host" not in t and not pin and paused[host]):
                meta["notes"][wid] = "维护中" if w.get("maintenance_at") else "租约多次过期，已暂停接收任务"
                continue
            if not pin and s.capability_missing(t, w):
                meta["notes"][wid] = "所需能力未通过环境检查"
                continue
            if s.repo_denied(t, w) or (attach and not s.has_feature(w, "attachments")):
                continue
            if needs_prep and not s.has_feature(w, "prep"):
                continue
            if t.get("internal_job") == "answer" and not s.has_feature(w, s.merge_execution.FEATURE):
                continue
            if not s.repair_supported(t, w):
                continue
            if not task_models.worker_ok(s, t, w):   # same rule as the lease
                continue
            protocol_available = True
            if t["id"] in appended and not s.task_append.compatible(s, t["id"], w):
                excluded.add("append_unsupported")
                meta["notes"][wid] = TEXT["append_unsupported"]
                continue
            if block := s.wb_admission(t, w):   # same rule as the lease: reported when no station qualifies
                excluded.add(block)
                meta["notes"][wid] = TEXT[block]
                continue
            adapters = set(s.adapters_of(w))
            if sessions:
                adapters &= {r["adapter"] for k, r in sessions.get(wid, ()) if k not in busy}

            def matches(options):
                # Choice itself is irrelevant. Cache the existence of a match.
                key = (wid, t["id"] if "gemini" in options or t.get("_provider_wait") else None, frozenset(options))
                if key not in same:
                    same[key] = bool(s.pick_adapter(t, w | {"adapters": list(options)}, session,
                                                    ignore_quota=True, ignore_slots=True))
                return same[key]

            if not matches(adapters):
                wanted = t.get("adapter") or (session or {}).get("adapter")
                wait = [why for a in sorted(adapters) if (not wanted or a == wanted)
                        and (why := s.gateway_wait_reason(t, w, a))]
                if wait:
                    meta["notes"][wid] = "，".join(wait)
                continue
            if site_plan.block(s.db, host):
                outcomes["site_limit"].append(wid)
                continue
            if block := s.placement_block(t, w):
                excluded.add(block)
                if block != "sandbox_unavailable":
                    meta["notes"][wid] = TEXT[block]
                continue
            offers = {a: source_policy.choose(t, w, a) for a in adapters}
            via = {a: p.channel for a, p in offers.items() if p.ok and p.channel}
            valid = adapters - (invalid[host].keys() - via.keys())
            exhausted = quota[host] - via.keys()
            # 派单策略: a source at its own limit is like a full slot, an account kept in reserve like a spent one
            held = {}
            for a in adapters - via.keys() - quota[host] - invalid[host].keys():
                key = (wid, a, t.get("policy_items"), t.get("policy_plan"), t.get("task_model"))
                if key not in picks:
                    picks[key] = source_policy.choose(t, w, a, slots=False)
                pick = picks[key]
                # A busy subscription can rule out a paid offer, never a free subscription.
                # Whether this task can wait there also depends on its pin and session.
                if pick.ok and offers[a].why_not in (source_policy.HOLD, source_policy.SEAT):
                    pick = offers[a]
                if pick.why_not or pick.kept and not session:
                    held[a] = pick.why_not or pick.kept
                    if pick.kept:
                        exhausted = exhausted | {a}
            taken = full[wid] | {a for a in held if a not in exhausted}
            if "gemini" in valid:
                usage = s.gemini_usage(w)
                label = s.stop_label(usage)
                if label == s.HEALTH["quota"]:
                    exhausted = exhausted | {"gemini"}
                elif label:
                    valid.remove("gemini")
                    if matches({"gemini"}):
                        fault = usage["health"]
                        faults.add("low" if label == "额度偏低" else fault if fault in s.HEALTH_BLOCK else "probe")
            usable = valid - exhausted
            if held and matches(usable) and not matches({a for a in usable if held.get(a) != source_policy.SEAT}):
                waiting_for_subscription.add(wid)
            if not matches(usable) or not matches(usable - taken):
                # Include only executors reachable via this order's frozen policy,
                # session and adapter constraints. A disabled sibling is irrelevant.
                notes = []
                for a in sorted(adapters):
                    if not matches({a}):
                        continue
                    if limits[wid].get(a) == 0:
                        label = TEXT["slots_paused"]
                    elif invalid[host].get(a) == startup.FAULT:
                        # Format each blocked route here so mixed reasons and
                        # continuation prefixes survive the final projection.
                        notes.append(FAULTS["adapter_startup_timeout"] if limited else startup.label(None, a))
                        meta["short_number"].add(wid)
                        continue
                    elif a in invalid[host] and a not in via:
                        label = FAULTS["adapter_" + invalid[host][a]]
                    elif a not in valid:
                        label = s.stop_label(usage)
                    elif a in held:
                        label = held[a]
                    elif a in exhausted:
                        account = usage if a == "gemini" else source_policy.state().usage(host, a)
                        label = s.quota_label(account)
                        # These routes already passed the task's binding, policy and slot checks.
                        # A different machine's earlier reset cannot release this task.
                        if show_reset:
                            at = account.get("quota_recovery_at")
                            if at:
                                meta["quota_recovery_at"] = min(at, meta.get("quota_recovery_at", at))
                    elif a in full[wid]:
                        label = slot_text(wid, host, a)
                    else:
                        continue
                    if (a in invalid[host] or a in exhausted) and (why := s.gateway_wait_reason(t, w, a)):
                        label += "，" + why
                    notes.append(f"{s.ADAPTER_NAMES.get(a, a)} {label}")
                if notes:
                    meta["notes"][wid] = "，".join(notes)
            if not matches({a for a in adapters if limits[wid].get(a) != 0}):
                outcomes["slots_paused"].append(wid)
                continue
            if not matches(valid):
                faults.update(fault for a, fault in invalid[host].items() if a in adapters and matches({a}))
                continue
            if not matches(usable):
                outcomes["adapter_quota_exhausted"].append(wid)
                continue
            budget = budgets[wid]
            if budget.reason:
                outcomes[budget.reason].append(wid)
                meta["short_number"].add(wid)
                meta["notes"][wid] = TEXT[budget.reason] if limited else budget.label
                continue
            resource_class = s.candidate_class(t, host)[0]
            if resource_class == "heavy" and heavy_full(s, host, heavy_counts):
                outcomes["heavy_cap_full"].append(wid)
                if not limited and not summary and "text" not in heavy_counts[host]:
                    heavy_counts[host]["text"] = s.heavy_wait_text(host)
                meta["notes"][wid] = (TEXT["heavy_cap_full"] if limited or summary
                                      else heavy_counts[host]["text"])
                continue
            load, limit = budget.load, budget.limit
            if not matches(usable - taken):
                if not matches({a for a in usable if limits[wid].get(a) != 0}):
                    outcomes["slots_paused"].append(wid)
                else:
                    outcomes["pinned_worker_busy" if target else "slots_full"].append(wid)
            elif load >= limit:
                outcomes["pinned_worker_busy" if target else "slots_full"].append(wid)
                meta["notes"][wid] = "工位总并发已满" + ("" if limited else f"（{load}/{limit}）")
            elif not s.mem_fits(rooms[host], t, resource_class):
                code = "memory_pressure" if rooms[host]["mem_pressure_high"] else "memory_short"
                outcomes[code].append(wid)
                if host not in memory_labels:
                    memory_labels[host] = s.mem_capacity_status(rooms[host], not limited and policies[host]["state"] == "public")
                meta.setdefault("memory", {})[wid] = memory_labels[host]
                meta["notes"][wid] = memory_labels[host]["mem_status_label"]
            else:
                outcomes["awaiting_lease"].append(wid)
                if via:
                    choice = s.pick_adapter(t, w | {"adapters": list(usable - taken)}, session)
                    if choice in via:
                        meta.setdefault("gateways", {})[wid] = s.gateway_label(via[choice])
        if outcomes.keys() == {"site_limit"}:
            return "site_limit", None, {"awaiting": []}
        outcomes.pop("site_limit", None)
        if not outcomes and "trial_unavailable" in excluded:
            return "trial_unavailable", None, {"awaiting": []}
        if not outcomes and ("sandbox_unavailable" in excluded or (
                isolation.protected_job(t) and all(s.sandbox_failed(w) for w in online_by_id.values()))):
            # One actionable message, without repeating it for every excluded worker.
            return "sandbox_unavailable", None, {"awaiting": []}
        if not outcomes and excluded:
            if "append_unsupported" in excluded:
                return "append_unsupported", None, meta
            fixed = excluded - {"workbench_upgrade"}
            if not fixed:
                return "workbench_upgrade", None, meta
            if len(fixed) > 1:
                fixed.discard("prep_disk_full")
            if len(fixed) == 1:
                return next(iter(fixed)), None, meta
            if "merge_disk_low" in fixed:
                return "merge_disk_low", None, meta
            # Low disk and a missing heartbeat are both build restrictions.
            return ("both_excluded" if "failover_excluded" in fixed else "build_disk_pending"), None, meta
        if not outcomes and len(faults) == 1:
            return "adapter_" + next(iter(faults)), target, meta
        if startup.FAULT in faults and "awaiting_lease" not in outcomes:
            return "multiple_blockers", target, meta
        if not outcomes and not protocol_available and s.checkout_features(t):
            return ("local_snapshot_unsupported" if t.get("local_snapshot") else
                    "workspace_unsupported" if t.get("workspace_spec") else "checkout_unsupported"), None, meta
        if not outcomes and t.get("branch_repair") and not protocol_available:
            return "branch_repair_unsupported", None, meta
        if not outcomes:
            return ("project_session_unavailable" if sessions else "no_matching_executor"), target, meta
        # Keep the release's aggregate memory code and each machine's own explanation.
        if outcomes.keys() == {"memory_short", "memory_pressure"}:
            outcomes["memory_short"] += outcomes.pop("memory_pressure")
        if "awaiting_lease" in outcomes:
            code = "awaiting_lease"
        elif (len(outcomes) > 1 and "heavy_cap_full" in outcomes
              and outcomes.keys() <= {"heavy_cap_full", "slots_full", "adapter_quota_exhausted"}
              and waiting_for_subscription.issuperset(outcomes.get("slots_full", ())) and source_policy.awaiting(t)):
            # Paid machines waiting for a subscription are not a second capacity problem.
            code = "heavy_cap_full"
            meta["notes"] = {wid: meta["notes"][wid] for wid in outcomes[code]}
        elif outcomes.keys() == {"slots_full", "adapter_quota_exhausted"} and source_policy.awaiting(t):
            # Only the subscriptions with remaining quota can release this wait.
            code = "slots_full"
        elif len(outcomes) > 1:
            return "multiple_blockers", target, meta
        else:
            code = next(iter(outcomes))
        ids = outcomes[code]
        meta["awaiting"] = list(outcomes.get("awaiting_lease") or [])
        return code, target or (ids[0] if len(ids) == 1 else None), meta

    result, bindings = {}, {}
    executed = lease_evidence.started_ids(s.db, runs) if check_settlement else set()
    balance = None
    held = member_quota.waiting_ids(s.db, runs)
    merging = s.merge_auto.waits([t["id"] for t in runs])
    exclusive = own_dispatch.active(s.db)
    for t in runs:
        if exclusive and "_own_host" not in t:
            t = continuation.project(s, t)
        head = busy.get(t["session_key"])
        pass_blocked = (head and not head["active"] and head["id"] != t["id"]
                        and s.code_delivery.can_pass_blocked(s, t))
        released, why = (None, None) if "_parallel" in t else continuation.parallel(s, t)
        if released and not preprojected and not s.dispatcher_task_block(t):
            t = t | released
        elif not preprojected and (why == "delivery" or not head or pass_blocked
                                   or (head["id"] == t["id"] and not head["active"])):
            t = continuation.project(s, t)
        binding = (s.task_project(t), t.get("psession"), t["session_key"])
        if binding not in bindings and not t.get("_handoff"):
            bindings[binding] = s.session_row(t)
        session = None if t.get("_handoff") else bindings[binding]
        target = (t.get("_holder") or t.get("_only") or (t.get("_provider_wait") or {}).get("worker_id")
                  or t.get("pin_worker") or getattr(s, "prefer_active", lambda _: None)(t)
                  or (session or {}).get("worker_id"))
        if t.get("_blocked") not in DISPATCHER_BLOCKS and (block := s.dispatcher_task_block(t)):
            t = t | {"_blocked": block}   # also behind a busy session head
        if projected is not None:
            projected[t["id"]] = t
        if t["id"] in held:
            if check_settlement:
                balance = settlement_admission.balance_reason(s.db)
                check_settlement = False
            code = balance or member_quota.WAIT
            message = TEXT[code] if balance else member_quota.word("wait")
            if awaiting is not None:
                awaiting[t["id"]] = ()
            fact = dict(queue_reason=code, bound=bool(session), handoff=None) if summary else dict(
                queue_reason=code, queue_reason_text=message, wait_reason=code, wait_reason_text=message,
                expected_worker_id=None, queue_position=ranks.get(t["id"]), queue_note=message)
            if not balance:
                fact["waiting_reason"] = member_quota.WAIT
            result[t["id"]] = fact
            continue
        if (exclusive and not t.get("_blocked") and t["id"] not in merging and not s.db.plan.paused
                and t["id"] not in preparing_inputs and not s.session_busy(t)):
            code, reset = own_dispatch.reason(s, t, workers)
            if code:
                tid = t["id"]
                if awaiting is not None:
                    awaiting[tid] = ()
                if summary:
                    result[tid] = dict(queue_reason=code, bound=True, handoff=None)
                else:
                    message = own_dispatch.text(code, reset)
                    result[tid] = dict(queue_reason=code, queue_reason_text=message, wait_reason=code,
                                       wait_reason_text=message,
                                       expected_worker_id=None, queue_position=ranks.get(tid), queue_note=message)
                    if i18n.asked.get() not in ("ja", "ko", "es"):   # the page prefers _en to a text already in its language
                        result[tid]["queue_reason_text_en"] = own_dispatch.text(code, reset, "en")
                    if reset:
                        result[tid]["resets_at"] = reset
                continue
        if t.get("_blocked") in DISPATCHER_BLOCKS:
            code, worker, meta = t["_blocked"], None, {"target": None, "awaiting": []}
        else:
            code, worker, meta = reason(t, session, target, pass_blocked)
        if t.get("_handoff") and not code:
            code = "no_matching_executor"
        seat = code == "slots_full" and source_policy.awaiting(t)
        if seat:   # a subscription has quota left: free places at a paid account are not for this order
            code, worker, meta = "slots_full", None, dict(meta, awaiting=[], notes={}, text=source_policy.SEAT)
        if code == "awaiting_lease" and t["id"] not in executed:
            # One read per projection. Only the claim transaction can authorize a new lease.
            if check_settlement:
                balance = settlement_admission.balance_reason(s.db)
                check_settlement = False
            if balance:
                code, worker, meta = balance, None, {"awaiting": [], "notes": {}}
        wait = merging.get(t["id"]) if code not in DISPATCHER_BLOCKS and code not in site_plan.REASONS else None
        if wait:    # a free slot would not start it: another merge of the repository goes first
            code, worker, meta, seat = "merge_wait", None, {"awaiting": [], "notes": {}, "text": wait["text"]}, False
        # Keep the existing queue code. Add the specific fault only when all matching routes agree.
        fault = code if code in FAULTS else None
        if fault:
            code = "no_matching_executor"
        if (code == "no_matching_executor" and local and "ready" not in local.values()
                and not meta.get("notes") and t.get("adapter") != "gemini"):
            code = "local_login"
        if awaiting is not None:
            awaiting[t["id"]] = tuple(meta.get("awaiting", ()))
        detail = SUBSCRIPTION_FULL if seat else queue_detail(s, t, code, meta, session)
        if summary:
            # Internal facts only. The slots endpoint publishes aggregate counts.
            result[t["id"]] = {"queue_reason": code, "bound": bool(session),
                               "handoff": "checkpoint" if t.get("_holder") else t.get("_handoff")}
            if fault:
                result[t["id"]]["executor_fault"] = fault
            if code == "adapter_quota_exhausted" and "quota_recovery_at" in meta:
                result[t["id"]]["quota_recovery_at"] = meta["quota_recovery_at"]
            if detail:
                result[t["id"]]["queue_detail"] = detail
            if wait:
                result[t["id"]]["merge_wait"] = wait
            if code == "session_busy" and why:
                result[t["id"]]["session_wait"] = why
            if (code == "memory_short" and not limited and worker in meta.get("memory", {})
                    and policies[online_by_id[worker]["host"]]["state"] == "public"):
                result[t["id"]]["memory"] = meta["memory"][worker]
            if code == "session_busy" and session and target in online_by_id and not limited:
                host = online_by_id[target]["host"]
                if (policies[host]["state"] == "public" and s.candidate_class(t, host)[0] == "heavy"
                        and heavy_full(s, host, heavy_counts)):
                    result[t["id"]]["heavy_full"] = True
            continue
        if t.get("_handoff") and code != "awaiting_lease":
            worker = None
        if limited or worker not in online_by_id or budgets[worker].slow:
            worker = None
        elif policies[online_by_id[worker]["host"]]["state"] != "public":
            worker = None
        rank = ranks.get(t["id"])
        note = "当前密钥在本项目的排队位置" if limited else "按优先级和提交顺序排队"
        note = note + "，实际接收顺序可能不同" if rank else "位次暂不可用"
        if not worker:
            note += "，预计机器暂不可用"
        message = explain(fault or code, meta)
        if code in site_plan.REASONS:
            message, english = site_plan.words(code, s.db)
        result[t["id"]] = dict(queue_reason=code, queue_reason_text=message, expected_worker_id=worker,
                               queue_position=rank, queue_note=note)
        if wait:
            result[t["id"]].update(queue_reason_text_en=wait["text_en"], queue_note="按合并顺序排队",
                                   merge_wait={k: wait[k] for k in ("ahead", "current_task_id")})
            continue
        if code == "adapter_quota_exhausted" and show_reset:
            result[t["id"]]["resets_at"] = meta.get("quota_recovery_at")
        if code in settlement_admission.WAIT_TEXT:
            result[t["id"]].update(wait_reason=code, wait_reason_text=message)
            continue
        if code in site_plan.REASONS:
            result[t["id"]]["queue_reason_text_en"] = english
            continue
        if detail:
            result[t["id"]]["queue_detail"] = detail
        if fault:
            result[t["id"]].update(executor_fault=fault)
        if beside := t.get("_parallel"):
            result[t["id"]].update(parallel_with=beside["with"])
        elif (code == "session_busy" or code == "parent_not_delivered" and why == "delivery") and (text := session_wait(s, t, why)):
            result[t["id"]].update(session_wait=why, queue_reason_text=text[0], queue_reason_text_en=text[1])
        if t.get("_affinity") and code in ("pinned_worker_busy", "heavy_cap_full", "slots_paused",
                                           "local_limit", "local_memory", "local_slow"):
            result[t["id"]]["queue_reason_text"] = "原会话" + message + "，可转交"
        elif t.get("_affinity") and code in ("worker_offline", "adapter_quota_exhausted", "no_matching_executor"):
            result[t["id"]]["queue_reason_text"] += "，可转交给合格空闲工位"
        if detail == ORIGIN_NOT_CLAIMING and code == "awaiting_lease" and t.get("_affinity"):
            result[t["id"]]["queue_reason_text"] = (
                message + "。原会话工位尚未发起轮询，宽限期后可由其他可用工位接收。")
        if code == "no_matching_executor" and not meta.get("notes") and (text := task_models.queue_text(t)):
            result[t["id"]]["queue_reason_text"] = text   # 没有可用的 <类型> 执行器来跑 <模型>
        if t.get("_holder") and not t.get("_blocked"):
            result[t["id"]].update(handoff_reason="checkpoint",
                                   queue_reason_text=t.get("_holder_reason", continuation.REASONS["checkpoint"]) + "，" + message)
        elif reason_code := t.get("_handoff"):
            reason_label = s.handoff_label(t)
            wait_text = message
            transition = "，" + wait_text if reason_code == "unclaimed" else f"，已放宽会话工位限制，{wait_text}"
            result[t["id"]].update(handoff_reason=reason_code, queue_reason_text=reason_label + transition)
        if code != "awaiting_lease" and (memory := meta.get("memory")):
            row = result[t["id"]]
            row["queue_reason_text_en"] = row["queue_reason_text"].replace(message, explain(code, meta, english=True))
            # A mixed queue explanation can have a separate recovery time for each machine.
            times = [m["mem_resume_at"] for m in memory.values() if "mem_resume_at" in m]
            if times:
                row["queue_mem_resume_at"] = times
        pin = t.get("pin_worker")
        if pin and not t.get("_holder") and (code in PIN_WAIT_CODES or code == "no_matching_executor" and pin in meta["notes"]):
            origin = t if "pin_source" in t else s.db.one("SELECT pin_source FROM tasks WHERE id=?", t["id"])
            if origin and origin["pin_source"] == "inherited":
                label = s.machine_label(pin)
                result[t["id"]].update(
                    queue_reason_text=f"{pin_wait(s, pin)}（{message}）",
                    queue_reason_text_en=f"Stays on {label}, the machine named for the original order, until it is available")
    return result
