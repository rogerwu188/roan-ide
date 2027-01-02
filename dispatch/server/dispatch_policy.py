"""an earlier change. Immutable full snapshots, with whole-row project overrides."""
import json
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

from server import mirror_models, receipts, routing, source_policy

TaskType = Literal["coding", "other", "design", "video"]
WorkerType = Literal["coding", "other", "design"]
TYPES = ("coding", "other", "design")  # only types with a worker policy
PAIRS = [(a, account) for account in ("subscription", "relay") for a in ("claude_code", "codex")]
PREVIOUS_ORDER = {
    "coding": [("claude_code", "subscription"), ("claude_code", "relay"),
               ("codex", "subscription"), ("codex", "relay")],
    "other": [("codex", "subscription"), ("codex", "relay"),
              ("claude_code", "subscription"), ("claude_code", "relay")],
    "design": [("codex", "subscription"), ("codex", "relay"),
               ("claude_code", "subscription"), ("claude_code", "relay")],
}
DEFAULT_ORDER = {
    "coding": [("claude_code", "subscription"), ("codex", "subscription"),
               ("codex", "relay"), ("claude_code", "relay")],
    "other": [("codex", "subscription"), ("claude_code", "subscription"),
              ("codex", "relay"), ("claude_code", "relay")],
    "design": PREVIOUS_ORDER["design"],
}
# Rows not listed here start with every pair enabled. Claude Code cannot draw.
DEFAULT_ENABLED = {"design": ("codex",)}
# What a design order runs with when its submitter named neither a model nor an effort (task_models.lease_fields).
DESIGN_EFFORT = "medium"
OLDER_DESCRIPTIONS = {   # i18n-skip: match saved policy descriptions
    "coding": "编程类单：优先 Claude，优先订阅号；Claude 订阅没空位再落 Claude 中转；再落 Codex 订阅；最后 Codex 中转。",
    "other": "非编程类单：优先 Codex，优先订阅号；Codex 订阅没空位再落 Codex 中转；再落 Claude 订阅；最后 Claude 中转。",
    "design": "出图工位（仅指定或转线时）：优先 Codex 订阅；没空位再落 Codex 中转。Claude Code 不能生图，默认停用。默认型号按管理员设置，推理强度 medium（开放时）。",
}
PREVIOUS_DESCRIPTIONS = {   # i18n-skip: match saved policy descriptions
    "coding": "编程任务依次使用 Claude 订阅、Claude 中转、Codex 订阅、Codex 中转。",
    "other": "非编程任务依次使用 Codex 订阅、Codex 中转、Claude 订阅、Claude 中转。",
    "design": "图像工位仅在指定或切换时使用，优先使用 Codex 订阅，其次使用 Codex 中转。默认模型由管理员设置，推理强度优先使用 medium。",
}
DESCRIPTIONS = {
    "coding": "编程任务先用 Claude 订阅，再用 Codex 订阅。订阅工位已满时排队。订阅额度全部用完或没有可用的订阅账号时，先用 Codex 中转，再用 Claude 中转。",
    "other": "非编程任务先用 Codex 订阅，再用 Claude 订阅。订阅工位已满时排队。订阅额度全部用完或没有可用的订阅账号时，先用 Codex 中转，再用 Claude 中转。",
    "design": "图像工位仅在指定或切换时使用，优先使用 Codex 订阅，其次使用 Codex 中转。默认模型由管理员设置，推理强度优先使用 medium。",
}
LEGACY_DESCRIPTION = "编程类单：优先 Claude，优先订阅号；Claude 订阅没空位再落 Codex 订阅；最后才是中转。"   # i18n-skip: exact legacy migration snapshot
LEGACY_ORDER = [("claude_code", "subscription"), ("codex", "subscription"),
                ("claude_code", "relay"), ("codex", "relay")]
MIGRATION_KEY = "dispatch_policy:defaults_v2"
SUBSCRIPTIONS_FIRST_KEY = "dispatch_policy:defaults_v3"


def classify(title=None, prompt="", repo=None, push=None, image=False, design=True, *, task_type=None):
    """The single precedence order for all entry points. The reason never includes user input."""
    if task_type:
        return task_type, "提交人指定类别"
    if repo or push not in (None, False, "", "false", "0"):
        return "coding", "任务带有仓库或推送要求"
    from server import design_rules
    kind, rule = design_rules.classify(title, prompt, image, design)
    if rule in ("default", "long_request", "no_media"):
        return kind, "未指定媒体生成，按普通工位任务处理"
    return kind, {"coding": "要求开发、修复、测试或发布", "other": "要求资料、文字、分析或整理工作",
                  "design": "要求生成或修改图片", "video": "要求生成视频"}[kind]


def infer_task_type(title=None, prompt="", repo=None, push=None, image=False, design=True, *, task_type=None) -> TaskType:
    return classify(title, prompt, repo, push, image, design, task_type=task_type)[0]


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid")
    adapter: Literal["claude_code", "codex", "gemini"]
    account_type: Literal["subscription", "relay"]
    enabled: StrictBool


class Row(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: str
    items: list[Item]

    @model_validator(mode="after")
    def complete(self):
        pairs = sorted((i.adapter, i.account_type) for i in self.items)
        if pairs not in (sorted(PAIRS), sorted(PAIRS + [("gemini", "subscription")])):
            raise ValueError("每种执行器和账号组合必须各出现一次")
        return self


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^(sub:(claude_code|codex|gemini)|local:(claude_code|codex)|ch:[^\s]{1,80}:(claude|gpt|image|video))$")
    enabled: StrictBool


class Plan(BaseModel):
    """How one kind of order is shared out among its sources (source_policy.py)."""
    model_config = ConfigDict(extra="forbid")
    mode: Literal["order", "idle"] = "order"
    sources: list[Source] = Field(max_length=400)
    min_quota_pct: float = Field(0, ge=0, le=100, allow_inf_nan=False)
    account_pick: Literal["default", "quota", "rotate", "reset"] = "default"
    basis: Literal["count", "usage"] = "count"
    when_full: Literal["api", "wait"] = "api"         # subscriptions full: an API fills in, or orders wait for a place
    description: str | None = Field(None, max_length=4000)   # None: written from the order of the sources

    @model_validator(mode="after")
    def coherent(self):
        ids = [x.id for x in self.sources]
        if len(ids) != len(set(ids)):
            raise ValueError("来源不能重复。")
        return self


PlanKind = Literal["coding", "other", "image", "video", "api"]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limits: dict[str, StrictInt | None] | None = None   # 同时最多几单, by source, for the whole site
    api_extra_slots: StrictInt | None = Field(None, ge=0, le=100)

    @model_validator(mode="after")
    def sane(self):
        for source, n in (self.limits or {}).items():
            Source(id=source, enabled=True)
            if n is not None and not 0 <= n <= 100000:
                raise ValueError("并发上限须为 0 至 100000，留空表示不限。")
        return self


class Change(Settings):
    project: str | None = None
    version: int | None = None
    rows: dict[WorkerType, Row | None] = {}
    image_priority: routing.ImagePriority | None = None
    plans: dict[PlanKind, Plan | None] = {}

    @model_validator(mode="after")
    def fitting(self):
        for kind, plan in self.plans.items():
            allowed = (("claude", "gpt") if kind in source_policy.TEXT_PLANS else (kind,))
            for x in plan.sources if plan else ():
                ability = source_policy.split(x.id)[3]
                if not (ability in allowed if ability else kind in source_policy.TEXT_PLANS or
                        kind == "image" and x.id == "sub:codex"):
                    raise ValueError(f"{x.id} 不能用于这类任务")
        return self


class Preview(Settings):
    kind: PlanKind
    n: StrictInt = Field(ge=1, le=2000)
    project: str | None = None
    plan: Plan | None = None   # not saved yet


def _row(order, description, enabled=None):
    return dict(description=description, items=[
        dict(adapter=a, account_type=c, enabled=enabled is None or a in enabled) for a, c in order])


def default_row(kind):
    return _row(DEFAULT_ORDER[kind], DESCRIPTIONS[kind], DEFAULT_ENABLED.get(kind))


def default_snapshot():
    return {"global": {kind: default_row(kind) for kind in TYPES}, "projects": {}}


def legacy_snapshot():
    return {"global": {kind: _row(LEGACY_ORDER, LEGACY_DESCRIPTION) for kind in ("coding", "other")}, "projects": {}}


def previous_snapshot(descriptions=PREVIOUS_DESCRIPTIONS):
    return {"global": {kind: _row(PREVIOUS_ORDER[kind], descriptions[kind], DEFAULT_ENABLED.get(kind))
                       for kind in TYPES}, "projects": {}}


def load(snapshot: str) -> dict:
    """A stored snapshot with every row. One saved before a row existed (or rolled back to) gets that row's default;
    the rows it has, their order and the project overrides are as saved. The next save stores the full set."""
    data = json.loads(snapshot)
    plans = data.get("plans") or {}
    for group in [plans.get("global") or {}, *(plans.get("projects") or {}).values()]:
        for plan in group.values():
            if plan.get("mode") not in ("idle", "order"):
                plan.update(mode="order")
                plan.pop("description", None)
            for row in plan["sources"]:
                row.pop("weight", None)
    for kind in TYPES:
        data["global"].setdefault(kind, default_row(kind))
    return data


def migrate_legacy_default(db, at):
    """One-time upgrade of an untouched legacy default (both rows Claude-first) to the per-kind defaults.
    A DB whose policy was edited, or already migrated once (even if rolled back afterwards), is left alone."""
    db.run("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    if db.one("SELECT 1 FROM meta WHERE key=?", MIGRATION_KEY):
        return
    head = db.one("SELECT version, snapshot FROM dispatch_policies ORDER BY version DESC LIMIT 1")
    data = json.loads(head["snapshot"])
    if set(data) - {"global", "projects"} or data.get("global") != legacy_snapshot()["global"]:
        db.run("INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)", MIGRATION_KEY, at)
        return
    fresh = default_snapshot()
    snapshot = json.dumps({"global": fresh["global"], "projects": data.get("projects", {})}, ensure_ascii=False)
    with db.conn.transaction():
        db.run("INSERT INTO dispatch_policies VALUES(?,?,?,?)", head["version"] + 1, "系统", at, snapshot)
        policy_changed(db, head["version"] + 1)
        db.run("INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)", MIGRATION_KEY, at)


def migrate_subscription_default(db, at):
    """Match the entire saved snapshot. Never reapply after an edit or rollback."""
    with db.conn.transaction():
        if not db.run("INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)", SUBSCRIPTIONS_FIRST_KEY, at).rowcount:
            return
        head = db.one("SELECT version,snapshot FROM dispatch_policies ORDER BY version DESC LIMIT 1")
        if json.loads(head["snapshot"]) not in (previous_snapshot(), previous_snapshot(OLDER_DESCRIPTIONS)):
            return
        version = head["version"] + 1
        db.run("INSERT INTO dispatch_policies VALUES(?,?,?,?)", version, "系统", at,
               json.dumps(default_snapshot(), ensure_ascii=False))
        policy_changed(db, version)


def init(db, at):
    db.run("""CREATE TABLE IF NOT EXISTS dispatch_policies(
              version INTEGER PRIMARY KEY, modified_by TEXT NOT NULL,
              modified_at TEXT NOT NULL, snapshot TEXT NOT NULL)""")
    db.run("INSERT OR IGNORE INTO dispatch_policies VALUES(1,?,?,?)", "系统", at,
           json.dumps(default_snapshot(), ensure_ascii=False))
    migrate_legacy_default(db, at)
    migrate_subscription_default(db, at)


def overridden(db):
    """(version, the projects with a policy of their own) of the policy in force: one read for a whole list."""
    data = db.one("SELECT version, snapshot FROM dispatch_policies ORDER BY version DESC LIMIT 1")
    return data["version"], {name for name, own in load(data["snapshot"])["projects"].items() if own}


def for_order(db, project=None):
    """Private scheduling view. Keep the mirror's settings routes separate from execution."""
    return current(db, project)


def metadata(db, project=None):
    """Public policy information on mirrors. Never include the snapshot or generated descriptions."""
    return dict(db.one("SELECT version,modified_at FROM dispatch_policies ORDER BY version DESC LIMIT 1"),
                project=project)


def current(db, project=None):
    data = db.one("SELECT * FROM dispatch_policies ORDER BY version DESC LIMIT 1")
    snapshot = load(data.pop("snapshot"))
    overrides = snapshot["projects"].get(project, {})
    plans, own = effective_plans(snapshot, project)
    priority = image_priority(plans.get("image"), snapshot.get("image_priority", routing.DEFAULT_PRIORITY))
    extra = {"plans": plans, "plan_overrides": own} if plans or own else {}
    extra |= {k: snapshot[k] for k in ("limits", "api_extra_slots") if snapshot.get(k)}
    return {**data, "image_priority": priority, "routes": routing.table(priority),
            "project": project, "global": snapshot["global"], "overrides": overrides,
            "effective": snapshot["global"] | overrides, **extra}


def effective_plans(snapshot, project):
    """({kind: plan} in force for this project, the kinds it sets for itself). A project row written through the
    older fields has no plan and still replaces the site's."""
    stored = snapshot.get("plans") or {}
    mine = (stored.get("projects") or {}).get(project) or {}
    rows = snapshot["projects"].get(project) or {}
    plans = {k: p for k, p in (stored.get("global") or {}).items() if k not in rows} | mine
    return plans, sorted(set(mine) | (set(rows) & set(source_policy.TEXT)))


def image_priority(plan, stored):
    """The older switch 「生图执行线路」: the GPT subscription first, or the channels first."""
    if not plan:
        return stored
    first = next((x["id"] for x in plan["sources"] if x["enabled"]), None)
    return "codex" if first == "sub:codex" else "teamrelay"


def image_engine(policy, kind):
    """The switch as it applies to one new order: with a plan, whether the subscription's turn has come."""
    if kind != "design" or "image" not in policy.get("plans", {}):
        return policy["image_priority"]
    st = source_policy.state()
    media = st.s.media
    # offering needs the models and per-provider mapping used by media admission.
    channels = st.s.model_channels.media_rows() if mirror_models.document(st.db) else st.channels("image")
    rows = next((having for _, having in media.offering(channels, "image", media._policy("image")) if having), [])
    return "codex" if source_policy.media_order(policy, "image", rows)[1] == "first" else "teamrelay"


def choose_route(db, policy, kind, **requested):
    # Resolve the route before draft ownership checks. A prompt cannot override the platform's turn.
    if kind == "design" and mirror_models.document(db):
        requested = {}
    elif kind == "design" and "image" in policy.get("plans", {}) and mirror_models.is_mirror(db):
        # A pin cannot enable an excluded image subscription on a legacy peer.
        if source_policy.media_order(policy, "image", [])[1] == "off":
            return routing.ROUTES[kind], ""
    return routing.choose(kind, image_engine(policy, kind), **requested)


def freeze_plan(policy, kind, prefer=None, *, personal=False):
    """The explicit plan as the order keeps it, or None: the rows frozen beside it say everything."""
    plan = policy.get("plans", {}).get(kind) if kind in source_policy.TEXT_PLANS else None
    if plan:
        scope = policy["project"] if kind in policy["plan_overrides"] else "global"
        return source_policy.frozen(plan, version=policy["version"], scope=scope, kind=kind, prefer=prefer,
                                    personal=personal)


def api_kind(db, policy):
    """对外 API: "api" when it was given a policy of its own, here or by the platform, else "other", whose policy, shares
    and platform rule it then has in common with 其他任务."""
    return source_policy.API if source_policy.API in policy.get("plans", {}) else "other"


def api_order(db, policy):
    """What an answer of 对外 API carries in place of an order's frozen policy. Under a platform rule of its own the
    site's policy still says Claude or GPT: its own one, else that of 其他任务."""
    plan = policy.get("plans", {}).get(source_policy.API)
    kind = api_kind(db, policy)
    if kind == "other" or not plan:
        return dict(policy_kind=kind, policy_plan=freeze_plan(policy, "other"),
                    policy_items=json.dumps(policy["effective"]["other"]["items"]))
    return dict(policy_kind=kind, policy_plan=freeze_plan(policy, kind),
                policy_items=json.dumps(source_policy.sources_to_items(plan["sources"])))


def describe(kind, plan, names):
    """给 AI 工具看的说明, written from the plan."""
    on = [x for x in plan["sources"] if x["enabled"]]
    label = source_policy.KIND_NAMES[kind]
    if not on:
        return f"{label}：暂无已启用的来源。"
    if plan["mode"] == "idle":
        body = "优先使用负载最低的来源：" + "、".join(names(x["id"]) for x in on)
    else:
        body = "按顺序使用：" + " → ".join(names(x["id"]) for x in on)
    if plan["mode"] == "order" and plan.get("when_full") == "wait" and source_policy.subscriptions_first(
            [source_policy.is_api(x["id"]) for x in on]):
        return f"{label}：{body}。订阅工位已满时任务排队，各订阅账号额度用完后使用 API。"
    return f"{label}：{body}。工位已满、额度已用完、连接失败或达到上限时自动切换。"


def namer():
    st = source_policy.state()
    names = {source_policy.channel_source(ch, a): source_policy.name_of(source_policy.channel_source(ch, a), ch)
             for a in source_policy.ABILITY_NAMES for ch in st.channels(a)}
    return lambda source: names.get(source) or source_policy.name_of(source)


def expanded(policy, kind, st):
    """The plan in force with today's channels; one that was never set is read from the older fields."""
    plan = policy.get("plans", {}).get(kind)
    if plan:
        return dict(plan, sources=source_policy.reconcile(plan["sources"], kind, st.channels), explicit=True)
    if kind in source_policy.TEXT:
        sources = source_policy.items_to_sources(policy["effective"][kind]["items"], st.channels)
    else:
        sources = [source_policy.blank(source_policy.channel_source(ch, kind)) for ch in st.channels(kind)]
        if kind == "image":
            codex = any(i["enabled"] for i in policy["effective"]["design"]["items"]
                        if (i["adapter"], i["account_type"]) == ("codex", "subscription"))
            sources.insert(0 if policy["image_priority"] == "codex" else len(sources),
                           source_policy.blank("sub:codex", codex))
    # The older rows say no more than an order: where it puts all subscriptions first, they are used up first.
    first = kind in source_policy.TEXT and source_policy.subscriptions_first([source_policy.is_api(x["id"]) for x in sources if x["enabled"]])
    return dict(mode="order", sources=sources, min_quota_pct=0, account_pick="default", explicit=False,
                when_full="wait" if first else "api")


def sources_view(policy, admin):
    """Everything 派单策略 and 使用顺序 show, as it is right now."""
    with source_policy.scope(fresh=True) as st:
        s = st.s
        totals = s.model_channels.spend(s.now()[:10])
        rows = {r["id"]: r for r in s.media.providers()}
        numbers = {h["host"]: s.machine_row(h["host"])["num"] for h in st.fleet()}
        facts, mine = {}, s.model_policy.signed_in(s)
        local_logins = st.db.terminals.local_logins if s.config.standalone() else {}

        def row_of(cid, adapter):
            return next((ch for ch, _ in st.routes(adapter) if ch["id"] == cid), None)

        def fact(source):
            if source in facts:
                return facts[source]
            kind, adapter, cid, ability = source_policy.split(source)
            row = rows.get(cid)
            name = source_policy.name_of(source, row)
            english = source_policy.STATIC[source][1] if source in source_policy.STATIC else (
                f"{row['name']} · {source_policy.ABILITY_NAMES[ability][1]}")
            out = dict(id=source, name=name, name_en=english, billing="sub" if kind == "sub" else "api",
                       running=st.running(source), limit=st.limits.get(source))
            if kind == "ch":
                why = (next((why for ch, why in st.routes(adapter) if ch["id"] == cid), None) if adapter
                       else "今日已到上限" if s.model_channels.reached(row, totals) else st.capped(source))
                if adapter and not why:
                    has, wanted = source_policy.tier(st, {}, adapter, row_of(cid, adapter)), source_policy.wanted_models(st, {}, adapter)
                    why = f"默认模型 {wanted[0]} 不可用，将跳过此来源" if has is None else f"默认模型不可用，仅支持备用模型 {wanted[1]}" if has else None
                out.update(channel_id=cid, vendor=s.model_channels.sold_as(row), region=row["region"], status=why,
                           capacity=out["limit"])
                if admin:
                    out.update(today_usd=totals.get(cid, 0), daily_limit_usd=row["daily_limit_usd"])
                    out["today_usd"] = None if out["today_usd"] is None else float(out["today_usd"])
            elif adapter != "gemini":
                hosts = [h for h in st.fleet() if h["local"].get(adapter) == source]
                local_ready = set()
                if kind == "sub":  # Display only. An installed CLI is still eligible for the existing routing rules.
                    # The embedded launcher checks sign-in directly and does not run account probes.
                    if local_logins:
                        local_ready = {h["host"] for h in hosts if any(
                            local_logins.get(w["id"], {}).get(adapter) == "ready" for w in h["workers"])}
                    hosts = [h for h in hosts if h["host"] in local_ready
                             or s.account_checks.has_login(st.usage(h["host"], adapter))]
                ready = [h for h in hosts if not st.usage(h["host"], adapter).get("blocked")]
                out.update(terminals=len(hosts), ready=len(ready), capacity=st.capacity(source),
                           status=st.capped(source) or ("额度已用完或暂停接收任务" if hosts and not ready else None))
                if adapter not in mine and not local_ready:  # nobody connected one: no fault, and nothing to use
                    out.update(connected=False, terminals=0, ready=0, capacity=0, status=None)
                if admin and kind == "local":
                    out["machines"] = [f"{numbers[h['host']]}#机" if numbers[h["host"]] is not None else h["host"] for h in hosts]
            else:
                ready = {w["host"] for w in gemini_workers if s.gemini_ready(w)}
                out.update(terminals=len({w["host"] for w in gemini_workers}), ready=len(ready),
                           capacity=st.capacity(source), connected=bool(gemini_workers),
                           status=st.capped(source), personal=True)
            facts[source] = out
            return out

        gemini_workers = [w for h in st.fleet() for w in h["workers"] if w["id"] in st.shared_gemini()]
        names = namer()
        kinds = {}
        # 对外 API belongs to the whole site: no project has one of its own.
        for kind in (*source_policy.KINDS, *(() if policy["project"] else (source_policy.API,))):
            api = kind == source_policy.API
            shown = api_kind(st.db, policy) if api else kind
            plan = expanded(policy, shown, st)
            if gemini_workers and kind in source_policy.TEXT and not plan["explicit"]:
                items = subscription_items(policy["effective"][kind]["items"], kind)
                plan["sources"] = source_policy.items_to_sources(items, st.channels)
            view = {k: plan[k] for k in ("mode", "min_quota_pct", "account_pick", "explicit")}
            view |= {k: plan.get(k) or usual for k, usual in source_policy.PLAN_OPTIONS.items()}
            view["overridden"] = kind in policy.get("plan_overrides", ()) or kind in policy["overrides"]
            view["sources"] = [dict(fact(x["id"]), enabled=bool(x["enabled"]))
                               for x in plan["sources"]]
            if kind in source_policy.TEXT:
                row = policy["effective"][kind]
                view["description_auto"] = plan["auto"] if "auto" in plan else any(
                    row["description"] == saved[kind] for saved in (DESCRIPTIONS, PREVIOUS_DESCRIPTIONS, OLDER_DESCRIPTIONS))
                view["description"] = row["description"]
                view["generated"] = describe(kind, plan, names)
            elif api:
                view["inherited"] = shown != kind
                view["generated"] = describe(kind, plan, names)
            kinds[kind] = view
        return dict(version=policy["version"], modified_by=policy["modified_by"], modified_at=policy["modified_at"],
                    project=policy["project"], limits=st.limits, api_extra_slots=st.extra,
                    terminals=len(st.fleet()), kinds=kinds)


def preview(db, body):
    """试算 with the saved policy, or with the one on screen."""
    pass
    policy = current(db, body.project)
    head = source_policy.settings(db)
    limits = dict(head[1])
    for source, n in (body.limits or {}).items():
        limits[source] = n
    st = source_policy.State({k: v for k, v in limits.items() if v is not None},
                             head[2] if body.api_extra_slots is None else body.api_extra_slots)
    token = source_policy._STATE.set(st)
    try:
        s = st.s
        if body.plan:
            Change(plans={body.kind: body.plan})
            scope = body.project if body.project else "global"
            plan = body.plan.model_dump()
            stored = policy.get("plans", {}).get(body.kind)
            # Shares already given out count only for the plan they were given under.
            same = stored and all((stored.get(k) or source_policy.PLAN_OPTIONS.get(k)) == plan[k] for k in ("mode", "sources", *source_policy.PLAN_OPTIONS))
            policy = dict(policy, plans=policy.get("plans", {}) | {body.kind: plan},
                          version=policy["version"] if same else -1,
                          plan_overrides=[body.kind] if scope != "global" else [])
            if body.kind == "image":
                policy["image_priority"] = image_priority(plan, policy["image_priority"])
        if body.kind in source_policy.MEDIA:
            got, left, blocks = source_policy.simulate_media(policy, body.kind, body.n, st)
        else:
            task = s.openai_entry.probe_task(None, policy=policy, kind=body.kind)
            task["project"] = body.project
            if body.kind in source_policy.TEXT and st.shared_gemini():
                task["policy_items"] = freeze(db, body.project, body.kind, policy=policy, personal=True)[2]
                task["policy_plan"] = freeze_plan(policy, body.kind, personal=True)
            got, left, blocks = source_policy.simulate(task, body.n, st, free_workers(s, task, st))
        names = namer()
        order = [x["id"] for x in expanded(policy, task["policy_kind"] if body.kind == source_policy.API else body.kind, st)["sources"]]
        if body.kind in source_policy.TEXT and st.shared_gemini():
            order = source_policy.wanted(st, st.plan(task))
        # A source without the model is passed over whatever its state: only the others can be freed up.
        blocks = [x for x in blocks if x[1] != "model"] or blocks
        main = next((b for b in ("share", "seat", "limit", "total", "daily", "quota", "fault", "slots", "model") if blocks and
                     all(x[1] == b for x in blocks)), None)
        if blocks and not main:
            # A source that still has places but no terminal is what one more terminal, or one more extra slot, opens.
            kinds = [x[1] for x in blocks]
            main = next(b for b in ("share", "seat", "slots", "limit", "total", "daily", "quota", "fault") if b in kinds)
        return dict(n=body.n, queued=left, started=body.n - left,
                    sources=[dict(id=x, name=names(x), n=got.get(x, 0)) for x in order if got.get(x)],
                    blocked=(main or "none") if left else None,
                    blocked_text=source_policy.BLOCKS[main or "none"] if left else None,
                    blocks=[dict(id=x, name=names(x), reason=b, text=source_policy.BLOCKS[b]) for x, b in blocks])
    finally:
        source_policy._STATE.reset(token)


def free_workers(s, task, st):
    """[(worker, orders it could start now)], by the lease's own admission checks."""
    out, seen = [], {}
    for h in st.fleet():
        for w in h["workers"]:
            if not s.worker_usable(w["id"]) or not s.pool_candidate(task, w) or s.worker_token_kind(w["id"]) == "revoked":
                continue
            room = s.worker_budget(w).room
            if memory := s.host_mem_room(w["host"]):
                left = seen.setdefault(w["host"], s.memory_capacity(memory, 10 ** 6))
                room = min(room, left)
                seen[w["host"]] = left - room
            if room > 0:
                out.append((w, room))
    return out


def subscriptions_first(policy, kind):
    """Does the site's saved order use up every subscription before any paid API? Then that decides (2026-12-25, 维护者:
    平台策略说了算): naming Claude or GPT with an order only says which account of the same kind comes first."""
    if kind not in source_policy.TEXT:
        return False
    if plan := policy.get("plans", {}).get(kind):
        if plan["mode"] != "order":
            return False
        paid = [source_policy.is_api(x["id"]) for x in plan["sources"] if x["enabled"]]
    else:
        paid = [i["account_type"] != "subscription" for i in policy["effective"][kind]["items"] if i["enabled"]]
    return source_policy.subscriptions_first(paid)


def first_api(policy, kind):
    """The executor whose paid API the site's order uses first, or None."""
    if kind not in source_policy.TEXT:
        return None
    if plan := policy.get("plans", {}).get(kind):
        paid = [source_policy.split(x["id"])[1] for x in plan["sources"] if x["enabled"] and source_policy.is_api(x["id"])]
        return paid[0] if paid and plan["mode"] == "order" else None
    return next((i["adapter"] for i in policy["effective"][kind]["items"] if i["enabled"] and i["account_type"] != "subscription"), None)


def subscription_items(items, kind):
    """Fill the missing subscription in older rows without editing stored policy history."""
    items = list(items)
    if kind not in source_policy.TEXT or any(i["adapter"] == "gemini" for i in items):
        return items
    if [(i["adapter"], i["account_type"]) for i in items] == DEFAULT_ORDER[kind]:
        items.sort(key=lambda i: DEFAULT_ORDER["coding"].index((i["adapter"], i["account_type"])))
    index = next((n for n, item in enumerate(items) if item["account_type"] != "subscription"), len(items))
    items.insert(index, dict(adapter="gemini", account_type="subscription", enabled=True))
    return items


def freeze(db, project, kind, prefer=None, *, personal=False, policy=None):
    """Capture the submitting project's row. an earlier change reorders pairs without enabling disabled ones."""
    policy = policy or current(db, project)
    if kind not in TYPES:
        return policy["version"], "global", "[]"
    items = list(policy["effective"][kind]["items"])
    if kind == "design" and "image" in policy.get("plans", {}) and mirror_models.is_mirror(db):
        # The only worker source in an image plan is sub:codex. A relay on the same machine is distinct.
        items = [dict(i, enabled=i["enabled"] and i["adapter"] == "codex" and i["account_type"] == "subscription")
                 for i in items]
    if personal:
        items = subscription_items(items, kind)
    if prefer == "gemini":
        items.sort(key=lambda i: i["adapter"] != "gemini")
    elif prefer in (*source_policy.ADAPTERS, "subscription") and subscriptions_first(policy, kind):
        # A subscription preference already matches the policy. Keep both groups in their saved order.
        items.sort(key=lambda i: (i["account_type"] != "subscription", i["adapter"] != prefer))
    elif prefer:
        items.sort(key=lambda i: (prefer != "subscription" and i["adapter"] != prefer,
                                  i["account_type"] != "subscription", i["adapter"] != "claude_code"))
    if kind == "design" and policy["image_priority"] == "codex":
        # Respect disabled accounts, including those in project overrides.
        items.sort(key=lambda i: (i["adapter"] != "codex", i["account_type"] != "subscription"))
    scope = project if kind in policy["overrides"] else "global"
    return policy["version"], scope, json.dumps(items)


def policy_changed(db, version):
    """Publish each connector's effective descriptions in the policy save transaction."""
    policy = db.one("SELECT * FROM dispatch_policies WHERE version=?", version)
    snapshot = load(policy.pop("snapshot"))
    for client in db.all("SELECT id, project FROM client_keys WHERE revoked_at IS NULL"):
        rows = snapshot["global"] | snapshot["projects"].get(client["project"], {})
        descriptions = {kind: row["description"] for kind, row in rows.items()}
        receipts.insert(db, "key:" + client["id"], policy["modified_at"], "", "调度策略已更新",
                        "policy_changed", policy | {"descriptions": descriptions,
                         "image_priority": snapshot.get("image_priority", routing.DEFAULT_PRIORITY)})


def _move_codex(data, priority):
    """The older image switch, written while an image plan exists: the subscription goes to the front or the end."""
    plan = ((data.get("plans") or {}).get("global") or {}).get("image")
    if plan and image_priority(plan, None) != priority:
        rest = [x for x in plan["sources"] if x["id"] != "sub:codex"]
        codex = [dict(next((x for x in plan["sources"] if x["id"] == "sub:codex"), source_policy.blank("sub:codex")), enabled=True)]
        plan["sources"] = codex + rest if priority == "codex" else rest + codex


def _tidy(data):
    """No empty containers: a policy that uses none of the newer fields is stored exactly as before."""
    plans = data.get("plans") or {}
    plans["projects"] = {k: v for k, v in (plans.get("projects") or {}).items() if v}
    data["plans"] = {k: v for k, v in plans.items() if v}
    for key in ("plans", "limits", "api_extra_slots"):
        if not data.get(key):
            data.pop(key, None)


def save(db, actor, clock, change=None, version=None):
    pass
    with db.conn.transaction():
        latest = db.all("SELECT * FROM dispatch_policies ORDER BY version DESC LIMIT 2")
        head = latest[0]["version"]
        expected = change.version if change else version
        if expected is not None and expected != head:
            raise HTTPException(409, {"error_code": "STALE_POLICY", "error_msg": "策略已更新，请刷新后再试"})
        if change is None:
            if len(latest) < 2:
                raise HTTPException(409, {"error_code": "NO_PREVIOUS_POLICY"})
            snapshot = latest[1]["snapshot"]
        else:
            data = load(latest[0]["snapshot"])
            if change.image_priority is not None:
                if change.project is not None:
                    raise HTTPException(422, {"error_code": "GLOBAL_IMAGE_PRIORITY_ONLY"})
                data["image_priority"] = change.image_priority
                _move_codex(data, change.image_priority)
            shared = change.limits is not None or change.api_extra_slots is not None
            if (not change.rows and not change.plans and not shared and change.image_priority is None) or change.project == "":
                raise HTTPException(422, {"error_code": "EMPTY_CHANGE"})
            if change.project and source_policy.API in change.plans:
                raise HTTPException(422, {"error_code": "GLOBAL_API_ONLY", "error_msg": "「对外 API」使用全局策略，请在全局中修改。"})
            if shared:
                if change.project is not None:
                    raise HTTPException(422, {"error_code": "GLOBAL_LIMITS_ONLY", "error_msg": "并发上限和额外工位全站共用，请在全局设置中修改。"})
                if change.limits is not None:
                    limits = (data.get("limits") or {}) | change.limits
                    data["limits"] = {k: v for k, v in limits.items() if v is not None}
                if change.api_extra_slots is not None:
                    data["api_extra_slots"] = change.api_extra_slots
            rows = data["projects"].setdefault(change.project, {}) if change.project else data["global"]
            stored = data.setdefault("plans", {})
            plans = (stored.setdefault("projects", {}).setdefault(change.project, {}) if change.project
                     else stored.setdefault("global", {}))
            for key, row in change.rows.items():
                if row is not None:
                    old = rows.get(key) or data["global"][key]
                    rows[key] = row.model_dump()
                    if [dict(i) for i in old["items"]] != rows[key]["items"]:
                        plans.pop(key, None)   # an order set through the older fields replaces the plan
                    elif key in plans and old["description"] != row.description:
                        plans[key]["auto"] = False
                elif change.project:
                    rows.pop(key, None)
                    plans.pop(key, None)
                else:
                    raise HTTPException(422, {"error_code": "GLOBAL_ROW_REQUIRED"})
            for kind, plan in change.plans.items():
                if plan is None and kind == source_policy.API:
                    plans.pop(kind, None)      # the same as 其他任务 again
                    continue
                if plan is None:
                    if not change.project:
                        raise HTTPException(422, {"error_code": "GLOBAL_ROW_REQUIRED"})
                    plans.pop(kind, None)
                    rows.pop(kind, None)
                    continue
                plan = plan.model_dump()
                text = plan.pop("description")
                plan = {k: v for k, v in plan.items() if source_policy.PLAN_OPTIONS.get(k) != v}   # stored as before unless chosen
                plans[kind] = plan
                if kind in TYPES:
                    plan["auto"] = not text
                    rows[kind] = dict(description=text or describe(kind, plan, namer()),
                                      items=source_policy.sources_to_items(plan["sources"]))
                elif kind == "image" and not change.project:
                    data["image_priority"] = image_priority(plan, None)
            if not rows and change.project:
                del data["projects"][change.project]
            _tidy(data)
            snapshot = json.dumps(data, ensure_ascii=False)
        db.run("INSERT INTO dispatch_policies VALUES(?,?,?,?)", head + 1, actor, clock(), snapshot)
        policy_changed(db, head + 1)
        return head + 1
