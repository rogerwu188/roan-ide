"""Which source runs an order: the one place that decides it.

A source is one real thing that can do the work: Claude, GPT or Gemini subscriptions, the API a terminal has set up by
itself, or one channel of 模型接入 for one ability. A worker's lease, a continuation that changes source, the direct
answer API, media orders and the 试算 preview all rank and filter sources here, so they cannot disagree.

A policy saved before this existed has no plan. Its rows are read as a plan "in order", where 中转 stands for the
terminal's own API first and then the channels in 模型接入 order, which is what the scheduler did before.
"""
from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from functools import lru_cache

from common import command_tools, machine
from server import account_checks, channel_budget, console_batch, mirror_models, preflight

TEXT = ("coding", "other")
MERGE_WORK = ("merge", "merge_test", "merge_check")
MEDIA = ("image", "video")
KINDS = (*TEXT, *MEDIA)
API = "api"            # 对外 API: the answers of openai_entry. Never the type of a task. Without a plan of its own it is "other"
TEXT_PLANS = (*TEXT, API)
MODES = ("order", "idle")
PICKS = ("default", "quota", "rotate", "reset")
ADAPTERS = ("claude_code", "codex")
ABILITY = {"claude_code": "claude", "codex": "gpt"}
BY_ABILITY = {v: k for k, v in ABILITY.items()}
DIRECT = ABILITY | {"gemini": "gemini"}   # direct answers only (model_gateway.DIRECT). No order runs on a Gemini channel
STATIC = {"sub:claude_code": ("Claude 订阅账号", "Claude subscriptions"),
          "sub:codex": ("GPT 订阅账号", "GPT subscriptions"),
          "sub:gemini": ("Gemini 订阅账号", "Gemini subscriptions"),
          "local:claude_code": ("终端自带的 API · Claude", "API set up on terminals · Claude"),
          "local:codex": ("终端自带的 API · GPT", "API set up on terminals · GPT")}
ABILITY_NAMES = {"claude": ("Claude", "Claude"), "gpt": ("GPT", "GPT"), "image": ("图像", "Images"), "video": ("视频", "Video")}
KIND_NAMES = {"coding": "编程任务", "other": "非编程任务", "image": "图像任务", "video": "视频任务", API: "对外 API"}
PAID = ("api", "relay")
UNLIMITED_MEDIA = 50   # what 谁空给谁 compares a media channel without a limit against
HOLD = "等待订阅账号"   # when_full "wait": this API source has had its share for now
SEAT = "订阅工位已满，等待空位"   # the same in an order plan: a subscription has quota left, only no free place
PLAN_OPTIONS = {"basis": "count", "when_full": "api"}   # the choices a plan has besides its sources, and their defaults
SPEED_KEEP = 0.8       # weight of the past in a source's pick-up time

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_shares(
 version INTEGER, scope TEXT, kind TEXT, source TEXT, credit REAL NOT NULL, n INTEGER NOT NULL,
 PRIMARY KEY(version,scope,kind,source));
CREATE TABLE IF NOT EXISTS source_leases(
 id INTEGER PRIMARY KEY, lease INTEGER, task_id TEXT, day TEXT, version INTEGER, scope TEXT, kind TEXT, source TEXT, usd REAL);
CREATE UNIQUE INDEX IF NOT EXISTS source_leases_lease ON source_leases(lease);
CREATE INDEX IF NOT EXISTS source_leases_plan ON source_leases(version,scope,kind,source);
CREATE INDEX IF NOT EXISTS source_leases_task ON source_leases(task_id);
CREATE INDEX IF NOT EXISTS source_leases_month ON source_leases(day,kind);
CREATE TABLE IF NOT EXISTS source_speed(source TEXT PRIMARY KEY, wait_s REAL NOT NULL);
CREATE TABLE IF NOT EXISTS source_turns(host TEXT, adapter TEXT, at TEXT, PRIMARY KEY(host,adapter));
"""


@lru_cache(maxsize=128)
def _snapshot(raw):
    # Only the submitted JSON is immutable. Reconcile against live channels on every pass.
    return json.loads(raw)


def _s():
    from server import app
    return app


# ---- ids and names

def channel_source(channel, ability):
    return f"ch:{channel['id']}:{ability}"


def split(source):
    """(type, adapter, channel id, ability). Channel ids never contain a colon's right-hand ability by accident:
    the ability is the last part."""
    kind, _, rest = source.partition(":")
    if kind == "ch":
        cid, _, ability = rest.rpartition(":")
        return kind, BY_ABILITY.get(ability), cid, ability
    return kind, rest, None, None


def policy_kind(task):
    if task.get("internal_job") in MERGE_WORK:
        return "other"
    return task.get("policy_kind") or task.get("task_type")


def is_api(source):
    return not source.startswith("sub:")


def name_of(source, channel=None):
    if source in STATIC:
        return STATIC[source][0]
    kind, adapter, _, ability = split(source)
    if kind != "ch":
        return adapter      # an executor this table does not know still gets its orders
    return f"{channel['name'] if channel else '已移除的通道'} · {ABILITY_NAMES.get(ability, (str(ability).capitalize(),))[0]}"


# ---- plans

@dataclass
class Plan:
    mode: str
    sources: list            # [(id, enabled, reserved)]
    key: tuple = (0, "global", "coding")
    min_pct: float = 0
    pick: str = "default"
    prefer: str | None = None
    explicit: bool = True
    basis: str = "count"
    when_full: str = "api"    # subscriptions full: an "api" fills in, or orders "wait" for them
    seat_first: bool = False  # order only: "wait", and every subscription comes before every API
    overflow: bool = False
    ranks: dict = field(default_factory=dict)   # legacy only: source or (adapter, "relay") -> rank
    # Include disabled and zero-share rows, even if their channel has since disappeared.
    # Absence from the ranking alone does not tell us if a rule covers this executor.
    covered: frozenset = frozenset()
    member_id: str | None = None
    subs_first: bool = False   # explicit order, including plans allowing overflow on busy executor slots

    def guard_heavy(self, task):
        return self.subs_first and task.get("resource_class") == "heavy"


def subscriptions_first(paid):
    """paid: is it an API, for each enabled source in order. Are all subscriptions used up before any API?"""
    return len(set(paid)) == 2 and paid == sorted(paid)


def blank(source, enabled=True):
    return {"id": source, "enabled": enabled}


def items_to_sources(items, channels):
    """A legacy row as real sources. `channels(ability)` lists the enabled channels in 模型接入 order."""
    out = []
    for i in items:
        a = i["adapter"]
        if i["account_type"] == "subscription":
            out.append(blank("sub:" + a, i["enabled"]))
        else:
            out.append(blank("local:" + a, i["enabled"]))
            out += [blank(channel_source(ch, ABILITY[a]), i["enabled"] and not mirror_models.managed_id(ch["id"])) for ch in channels(ABILITY[a])]
    return out


def sources_to_items(sources):
    """The legacy row a plan stands for, still written so that older readers keep working."""
    seen = {}
    for x in sources:
        kind, adapter, _, _ = split(x["id"])
        if adapter:
            pair = (adapter, "subscription" if kind == "sub" else "relay")
            seen[pair] = seen.get(pair, False) or bool(x["enabled"])
    for a in ADAPTERS:
        for account in ("subscription", "relay"):
            seen.setdefault((a, account), False)
    return [dict(adapter=a, account_type=c, enabled=on) for (a, c), on in seen.items()]


def reconcile(sources, kind, channels):
    """Follow 模型接入: a removed or disabled channel leaves, a new one goes last among its own kind. It is enabled
    when that kind of API is, and has no share until someone gives it one."""
    out, live = [], {}
    abilities = ("claude", "gpt") if kind in TEXT_PLANS else (kind,)
    for ability in abilities:
        for ch in channels(ability):
            live[channel_source(ch, ability)] = ability
    known = set()
    for x in sources:
        if x["id"].startswith("ch:") and x["id"] not in live:
            continue
        out.append(dict(x))
        known.add(x["id"])
    for source, ability in live.items():
        if source in known:
            continue
        same = [i for i, x in enumerate(out) if is_api(x["id"]) and ability in (
            split(x["id"])[3], ABILITY.get(split(x["id"])[1]))]
        enabled = any(out[i]["enabled"] for i in same) if same else kind in MEDIA
        out.insert(same[-1] + 1 if same else len(out), blank(source, enabled and not mirror_models.managed_source(source)))
    return out


def frozen(plan, *, version, scope, kind, prefer=None, personal=False):
    """What an order keeps of an explicit plan. Limits and channel health are always read live."""
    sources = [dict(x) for x in plan["sources"]]
    if personal and not any(x["id"] == "sub:gemini" for x in sources):
        index = next((i for i, x in enumerate(sources) if is_api(x["id"])), len(sources))
        sources.insert(index, blank("sub:gemini"))
    return json.dumps(dict(version=version, scope=scope, kind=kind, mode=plan["mode"], sources=sources,
                           min_pct=plan.get("min_quota_pct", 0), pick=plan.get("account_pick", "default"),
                           prefer=prefer) | {k: plan[k] for k, usual in PLAN_OPTIONS.items() if plan.get(k, usual) != usual},
                      ensure_ascii=False)


# ---- one consistent look at the pool

_STATE = console_batch.sources


@contextmanager
def scope(fresh=False):
    """Share facts within one pass. A fresh pass also hides the outer listing from direct table reads."""
    active = _STATE.get()
    if active is not None and not fresh:
        yield active
        return
    with console_batch.use(None) if fresh else nullcontext():
        st = _listing() or State()
        token = _STATE.set(st)
        try:
            yield st
        finally:
            _STATE.reset(token)


def _listing():
    """One console listing (console_batch) has one state, also across the scopes opened within it."""
    if batch := console_batch.current():
        return batch.get("sources", lambda: State(listing=batch))


def state():
    return _STATE.get() or _listing() or State()


def comparing(db):
    """The state of a lease pass that compares this machine with other waiting ones, else None. Only such a pass
    reads whole tables at once and remembers identical reads; a transaction always reads for itself."""
    st = _STATE.get()
    return st if st is not None and st.compare and st.db is db and not db.conn.in_transaction else None


def changed(db):
    """A write: whatever this pass remembered may be out of date."""
    st = _STATE.get()
    if st is not None and st.compare and st.db is db:
        st.memo.clear()
        st.facts.clear()
        st.admission.clear()
        st.adapters.clear()


def fact(db, name, key, every, one, *, empty=None):
    """One machine's fact. `every` reads it for all of them as {key: value}; used while comparing machines
    and by a console listing (console_batch)."""
    st = comparing(db)
    if st is None:
        batch = console_batch.current()
        if batch is not None and batch.db is db:
            return batch.get(("fact", name), every).get(key, empty)
        # With a single poller, reuse only this host's row instead of reading the fleet.
        active = _STATE.get()
        if active is not None and active.db is db and not db.conn.in_transaction:
            return active.s.poll_read(name, key, one)
        return one()
    if name not in st.facts:
        st.facts[name] = every()
    return st.facts[name].get(key, empty)


_HEADS: dict = {}   # snapshots never change once written


def settings(db):
    """(version, limits, api_extra_slots) of the newest policy."""
    head = db.one("SELECT MAX(version) v FROM dispatch_policies")["v"]
    key = (getattr(db, "path", None), id(db), head)
    found = _HEADS.get(key)
    if found is None:
        data = json.loads(db.one("SELECT snapshot FROM dispatch_policies WHERE version=?", head)["snapshot"])
        if len(_HEADS) > 64:
            _HEADS.clear()
        found = _HEADS[key] = (head, data.get("limits") or {}, int(data.get("api_extra_slots") or 0))
    return found  # another thread may have cleared _HEADS


def saved_first(db, version, scope_name, kind):
    """Did the site's older rows of that version put all subscriptions first? An order's own copy may only do so because
    of what its sender preferred, and a preference never waits."""
    key = (getattr(db, "path", None), id(db), version, scope_name, kind)
    if key not in _HEADS:
        row = db.one("SELECT snapshot FROM dispatch_policies WHERE version=?", version)
        data = json.loads(row["snapshot"]) if row else {}
        rows = (data.get("projects") or {}).get(scope_name) if scope_name != "global" else data.get("global")
        found = subscriptions_first([i["account_type"] != "subscription" for i in ((rows or {}).get(kind) or {}).get("items") or ()
                                     if i["enabled"]])
        if len(_HEADS) > 64:
            _HEADS.clear()
        _HEADS[key] = found
        return found
    return _HEADS.get(key, False)


class State:
    """Facts read once, lazily."""

    def __init__(self, limits=None, extra=None, listing=None):
        self.s = _s()
        self.db = self.s.db
        self.mirror = mirror_models.is_mirror(self.db)
        self.exclusive = self.mirror and self.s.own_dispatch.active(self.db)
        self._limits, self._extra = limits, extra
        self._usage, self._routes, self._plans, self._ranks = {}, {}, {}, {}
        self._running = self._hosts = self._fleet = self._speed = None
        self._all = self._caps = None
        self.compare, self.facts, self.memo = False, {}, {}
        self.projection, self.admission, self.adapters = None, {}, {}
        self._models = {}
        self.channel_rows = None
        self.full_adapters = {}
        self.offers = {}
        self._subscriptions, self.seats = None, {}
        self.sizes = {}   # source -> capacity. Only weighs one source against another; what is full is asked anew.
        self.shares = {}
        self.windows = {}
        self.costs = {}
        self.next_reset = None
        self.picks = None  # only during a lease pass, never shared with the recheck
        self.listing = listing   # the console_batch.Batch it belongs to: its rows, and each choice made once
        self.listed: dict = {}

    def wake_at(self, stamp):
        """Remember the earliest reset seen during admission. A parked poll needs no further queries."""
        if stamp and (self.next_reset is None or stamp < self.next_reset):
            self.next_reset = stamp

    def _settings(self):
        _, limits, extra = settings(self.db)
        if self._limits is None:
            self._limits = limits
        if self._extra is None:
            self._extra = extra

    @property
    def limits(self):
        if self._limits is None:
            self._settings()
        return self._limits

    @property
    def extra(self):
        if self._extra is None:
            self._settings()
        return self._extra

    def models(self, adapter):
        """The model policy of this executor's group: {models, default, backup}, or None."""
        if adapter not in self._models:
            self._models[adapter] = self.s.task_models.group(self.s, adapter)
        return self._models[adapter]

    # -- accounts

    def usage(self, host, adapter):
        return self.accounts(host).get(adapter) or {}

    def accounts(self, host):
        """{executor: usage_view} of one machine. The second machine asked about means a comparison: then read all at once."""
        if host not in self._usage:
            if self._all is None and (self._usage or self.compare or self.listing):
                self.load_usage()
            rows = (self._all.get(host, ()) if self._all is not None else
                    self.db.all("SELECT * FROM adapter_usage WHERE host=?", host))
            self._usage[host] = {}
            for row in rows:
                usage = self.s.row_usage(row) if self.listing else self.s.usage_view(row)
                self._usage[host][row["adapter"]] = usage
                if usage["reset"] and not usage["reset_passed"]:
                    self.wake_at(usage["reset"])
        return self._usage[host]

    def load_usage(self):
        if self._all is None and self.listing:
            self._all = self.listing.index("adapter_usage")
        if self._all is None:
            self._all = {}
            for r in self.db.all("SELECT * FROM adapter_usage"):
                self._all.setdefault(r["host"], []).append(r)

    # -- running orders

    def _count(self):
        if self._running is not None:
            return
        self._running, self._hosts = {}, {}
        for r in self.db.all("""SELECT source_id, adapter, worker_host, policy_selected, COUNT(*) n FROM tasks INDEXED BY active_worker_tasks
                                WHERE kind='run' AND status IN ('leased','running') GROUP BY 1,2,3,4"""):
            self.add(r["source_id"] or self._older(r), r["worker_host"], r["adapter"], r["n"])
        for r in self.db.all("""SELECT provider_id, media_type, COUNT(*) n FROM media_jobs
                                WHERE phase!='done' AND source_held IS NOT 0 GROUP BY 1,2"""):
            self.add(f"ch:{r['provider_id']}:{r['media_type']}", None, None, r["n"])
        for source, n in self.s.openai_entry.direct_running().items():
            self.add(source, None, None, n)

    def _older(self, r):
        """An order leased before sources were recorded."""
        pair = json.loads(r["policy_selected"] or "{}")
        a = r["adapter"] or "claude_code"
        if pair.get("platform") and a in ABILITY:
            for ch in self.s.model_gateway.registry.channels(ABILITY[a]):
                if ch["name"] == pair["platform"]:
                    return channel_source(ch, ABILITY[a])
        return ("local:" if pair.get("account_type") == "relay" else "sub:") + a

    def add(self, source, host, adapter, n=1):
        self._running[source] = self._running.get(source, 0) + n
        if host and adapter:
            use = self._hosts.setdefault(host, {}).setdefault(adapter, [0, 0])
            use[is_api(source)] += n

    def running(self, source):
        self._count()
        return self._running.get(source, 0)

    def channel_running(self):
        """{channel id: how many orders run on it now}, whatever they make."""
        self._count()
        out = {}
        for source, n in self._running.items():
            cid = split(source)[2]
            if cid:
                out[cid] = out.get(cid, 0) + n
        return out

    def limit(self, source):
        if source in self.limits or not source.startswith("ch:") or mirror_models.managed_source(source):
            return self.limits.get(source)
        return self.limits.get("ch:*:" + split(source)[3])

    def capped(self, source, own=None):
        """Why this source takes no more right now, or None. `own`: the source the asking order already holds."""
        if mirror_models.managed_source(source):
            cache = mirror_models.current(self.db)
            cid = split(source)[2]
            limit = cache and cache.channels.get(cid, {}).get("max_concurrent")
            if limit and source != own:
                self._count()
                if sum(n for x, n in self._running.items() if split(x)[2] == cid) >= limit:
                    return f"已达并发上限（{limit} 个任务）"
        limit = self.limit(source)
        if limit is not None and source != own and self.running(source) >= limit:
            return f"已达并发上限（{limit} 个任务）"

    # -- channels

    def routes(self, adapter):
        """[(channel, why it cannot be used now)] in 模型接入 order."""
        if adapter not in self._routes:
            self._routes[adapter] = [] if adapter not in DIRECT else [
                (ch, reason or self.capped(channel_source(ch, DIRECT[adapter])))
                for ch, reason in self.s.model_gateway.routes(self.s, adapter, wake_at=self.wake_at)]
        return self._routes[adapter]

    def channels(self, ability):
        a = BY_ABILITY.get(ability)
        return [ch for ch, _ in self.routes(a)] if a else self.s.model_channels.channels(ability)

    # -- slots on one machine

    def slots(self, w, adapter):
        """(room for a subscription, room for an API order) of this executor on this machine."""
        s = self.s
        if adapter not in ABILITY or not s.has_feature(w, "slots"):
            return True, True
        self._count()
        return self.room(w["host"], self.caps(w["host"]), adapter)

    def caps(self, host):
        """Executor -> slots on this machine, as app.host_slots; every machine's in one read."""
        if self._caps is None:
            self._caps = {}
            for r in self.db.all("SELECT host,adapter,slots FROM machine_slots"):
                self._caps.setdefault(r["host"], {})[r["adapter"]] = r["slots"]
        s, own = self.s, self._caps.get(host, {})
        return {a: own.get(a, s.DEFAULT_SLOTS.get(a, s.slotmod.SLOTS_DEFAULT)) for a in ADAPTERS}

    def room(self, host, cap, adapter):
        """API orders fill the extra slots first, Claude's before GPT's. What does not fit there takes one of the
        executor's own slots, as every API order does when there are no extra ones."""
        use = (self._hosts or {}).get(host, {})
        left, over = self.extra, {}
        for a in ADAPTERS:
            api = use.get(a, (0, 0))[1]
            over[a] = max(0, api - left)
            left = max(0, left - api)
        own = use.get(adapter, (0, 0))[0] + over[adapter] < cap[adapter]
        return own, cap[adapter] > 0 and (own or left > 0)

    # -- the whole pool, for 谁空给谁, the settings page and the preview

    def fleet(self):
        """[{host, workers, slots, local: {adapter: source}, gateway}] of the machines that take shared orders."""
        if self._fleet is None:
            s, hosts = self.s, {}
            self.load_usage()
            states = {r["host"]: r["state"] for r in self.db.all(
                "SELECT host,state FROM pool_audit WHERE id IN (SELECT MAX(id) FROM pool_audit GROUP BY host)")}
            paused = {r["host"] for r in self.db.all("SELECT host FROM machine_leases WHERE paused_at IS NOT NULL")}
            for w in self.db.all("SELECT * FROM workers WHERE status!='offline' ORDER BY id"):
                host = w["host"]
                if (w.get("maintenance_at") or host in paused or states.get(host, "public") != "public"
                        or not s.worker_online(w)):
                    continue
                h = hosts.setdefault(host, dict(host=host, workers=[], slots={}, local={}, gateway=set()))
                h["workers"].append(w)
                for a in s.adapters_of(w):
                    if a not in ABILITY:
                        continue
                    u = self.usage(host, a)
                    if u.get("health") == "missing":
                        continue
                    h["slots"][a] = self.caps(host)[a]
                    if local_allowed(s, w, a, u):
                        h["local"][a] = ("local:" if u.get("account_type") in PAID else "sub:") + a
                    if s.has_feature(w, s.model_gateway.FEATURE) and u.get("health") != s.startup.FAULT:
                        h["gateway"].add(a)
            self._fleet = list(hosts.values())
        return self._fleet

    def shared_gemini(self):
        if "shared_gemini" not in self.memo:
            workers = [w for h in self.fleet() for w in h["workers"] if "gemini" in self.s.adapters_of(w)]
            self.memo["shared_gemini"] = self.s.gemini_capacity(workers, shared=True)
        return self.memo["shared_gemini"]

    def capacity(self, source):
        """How many orders this source can run at once: its own limit, or the slots that can use it."""
        if source not in self.sizes:
            self.sizes[source] = self._capacity(source)
        return self.sizes[source]

    def _capacity(self, source):
        kind, adapter, _, ability = split(source)
        limit = self.limit(source)
        if ability in MEDIA:
            return limit if limit is not None else UNLIMITED_MEDIA
        total = 0
        if adapter == "gemini":
            slots = self.shared_gemini()
            total = sum(slots[w["id"]] for h in self.fleet() for w in h["workers"]
                        if w["id"] in slots and self.s.gemini_ready(w))
        for h in self.fleet():
            if kind == "ch":
                total += h["slots"][adapter] + self.extra if adapter in h["gateway"] else 0
            elif h["local"].get(adapter) == source and not self.usage(h["host"], adapter).get("blocked"):
                total += h["slots"][adapter] + (self.extra if kind == "local" else 0)
        return total if limit is None else min(limit, total) if total else limit

    def speed(self, source):
        if self._speed is None:
            self._speed = {r["source"]: r["wait_s"] for r in self.db.all("SELECT * FROM source_speed")}
        return self._speed.get(source, 0)

    # -- plan and ranking

    def plan(self, task, adapter=None):
        member = None
        if self.exclusive:
            member = (task["_own_member"] if "_own_member" in task
                      else self.s.own_dispatch.member(self.db, task))
        return self._personal(self._frozen_plan(task), member)

    def _personal(self, plan, member):
        if not member or not plan.explicit:
            return plan
        key = ("member", id(plan), member)
        if key not in self._plans:
            version, scope, kind = plan.key
            self._plans[key] = replace(plan, key=(version, f"member:{member}:{scope}", kind), member_id=member)
        return self._plans[key]

    def _frozen_plan(self, task):
        raw = task.get("policy_plan")
        key = raw or ("items", task.get("policy_items"))
        if key not in self._plans:
            self._plans[key] = self._read(_snapshot(raw)) if raw else self._legacy(task.get("policy_items"))
        return self._plans[key]

    def _read(self, d, rows=None):
        if rows is None:
            rows = reconcile(d["sources"], d["kind"], self.channels)
        more = {k: d.get(k) or usual for k, usual in PLAN_OPTIONS.items()}
        first = d["mode"] == "order" and subscriptions_first(
            [is_api(x["id"]) for x in rows if x["enabled"]])
        return Plan(d["mode"], [(x["id"], bool(x["enabled"]), 0) for x in rows],
                    (d["version"], d["scope"], d["kind"]), d.get("min_pct") or 0, d.get("pick") or "default",
                    d.get("prefer"), subs_first=first, seat_first=first and more["when_full"] == "wait",
                    covered=frozenset(split(x["id"])[1] for x in d["sources"]), **more)

    # -- an order plan that uses no API while a subscription has quota left

    def subscriptions(self):
        """Online subscriptions with quota. A gap between lease polls does not exhaust an account."""
        if self._subscriptions is None:
            s, self._subscriptions = self.s, []
            self.load_usage()
            # Pool access (including an authorized private pin) is checked per order.
            for w in s.online_executors():
                if w.get("maintenance_at") or s.worker_budget(w).paused:
                    continue
                for a in s.adapters_of(w):
                    if a == "gemini":
                        if s.worker_slots(w)[a] and s.gemini_ready(w):
                            self._subscriptions.append((w, a))
                        continue
                    if a not in ADAPTERS or (s.has_feature(w, "slots") and not self.caps(w["host"])[a]):
                        continue
                    usage = self.usage(w["host"], a)
                    if local_allowed(s, w, a, usage) and usage.get("account_type") not in PAID and not usage.get("blocked"):
                        self._subscriptions.append((w, a))
        return self._subscriptions

    def awaits(self, task, plan, *, cloud=False):
        """Must this order wait for a place at a subscription, rather than use an API now?"""
        guard = plan.guard_heavy(task)
        if (not (plan.seat_first or guard or cloud) or task.get("_place") or not task.get("created_at")
                or task.get("task_type") not in TEXT):
            return False
        # Even with overflow enabled, a cloud poll must not beat a subscription between two polls.
        wait = plan.seat_first and (plan.explicit or saved_first(
            self.db, task.get("policy_version"), task.get("policy_scope") or "global", task["task_type"]))
        if not wait and not cloud and not guard:
            return False
        key = (id(task), wait, guard)
        found = self.seats.get(key)
        if not found or found[0] is not task:   # the task is kept beside the answer: its id cannot be used again
            found = self.seats[key] = task, self.s.has_subscription_for(task, available_only=not wait, guard_heavy=guard)
        return found[1]

    def _legacy(self, raw):
        items = json.loads(raw) if isinstance(raw, str) and raw else raw or []
        ranks = {(i["adapter"], i["account_type"]): n for n, i in enumerate(items) if i["enabled"]}
        first = subscriptions_first([kind != "subscription" for _, kind in ranks])
        return Plan("order", items, explicit=False, ranks=ranks, when_full="wait" if first else "api", seat_first=first,
                    covered=frozenset(i["adapter"] for i in items))

    def share(self, plan):
        if plan.key not in self.shares:
            self.shares[plan.key] = {r["source"]: [r["credit"], r["n"]] for r in self.db.all(
                "SELECT source,credit,n FROM source_shares WHERE version=? AND scope=? AND kind=?", *plan.key)}
        return self.shares[plan.key]

    def spent(self, plan):
        """source -> [dollars its orders cost so far, their number]. One still running counts at the average."""
        if plan.key not in self.costs:
            self.costs[plan.key] = (_answers(self.share(plan), self.db, plan.key[0], "usd") if plan.key[2] == API else
                                    _spent(self.db, "l.version=? AND l.scope=? AND l.kind=?", plan.key))
        return self.costs[plan.key]

    def held_back(self, plan, source):
        return False

    def ranking(self, plan):
        """source -> place, the best first. A source that is off, or has no share, is not in it."""
        key = id(plan)
        if key not in self._ranks:
            rows = []
            subs_first = plan.mode == "order" and subscriptions_first([is_api(x) for x, on, _ in plan.sources if on])
            for n, (source, enabled, _) in enumerate(plan.sources):
                if not enabled:
                    continue
                _, adapter, _, _ = split(source)
                # A preference must not turn a mirror's weighted rotation into a fixed first choice.
                first = (0 if plan.prefer is None else
                         is_api(source) if plan.prefer == "subscription" else
                         (is_api(source), adapter != plan.prefer) if subs_first else adapter != plan.prefer)
                if plan.mode == "idle":
                    cap = self.capacity(source)
                    order = (self.running(source) / cap if cap else 9, self.speed(source), n)
                else:
                    order = (n,)
                rows.append((first, order, source))
            self._ranks[key] = {source: n for n, (_, _, source) in enumerate(sorted(rows))}
        return self._ranks[key]

    def rank(self, plan, source):
        if plan.explicit:
            return self.ranking(plan).get(source)
        if mirror_models.managed_source(source):
            return None
        kind, adapter, _, _ = split(source)
        return plan.ranks.get((adapter, "subscription" if kind == "sub" else "relay"))

    def place(self, plan, source):
        """Only a class addressed by the frozen policy can be explicitly disabled."""
        adapter = split(source)[1]
        return self.rank(plan, source)

    def changed(self):
        self._ranks.clear()
        self._routes.clear()
        self._subscriptions, self.seats = None, {}


# ---- choosing

@dataclass(frozen=True)
class Pick:
    source: str
    name: str
    rank: int | None
    channel: dict | None = None
    why_not: str | None = None   # set: this is where the order belongs, but it cannot start there now
    spare: bool = False          # it cannot provide the default model here, only the site's backup
    kept: str | None = None      # its account's reserve is reached: only an order bound to it may still use it

    @property
    def ok(self):
        return self.why_not is None


SPARE = 1000   # added to a place that only offers the backup model: behind every source that has the default


def wanted_models(st, task, adapter):
    """[the model this order runs on, the backup]. A named model has no backup. []: any model will do."""
    name = task.get("task_model")
    if name:
        return [name]
    g = st.models(adapter)
    return list(dict.fromkeys(m for m in (g["default"], g["backup"]) if m)) if g and g["default"] else []


def tier(st, task, adapter, ch=None, host=None):
    """What a source can provide of an order's model: 0 the model itself, 1 only the backup, None neither.
    The model policy has already said which names may be used at all; this only asks who has them."""
    names = wanted_models(st, task, adapter)
    if not names:
        return 0
    if ch:
        coding = task.get("task_type") == "coding"
        return next((n for n, name in enumerate(names) if st.s.model_gateway.offers(ch, name, coding)), None)
    if len(names) > 1 and adapter == "claude_code" and host and st.s.task_models._cooling(st.s, host, names[0]):
        return 1   # this machine's account just refused the default
    return 0


def missing(st, task, adapter):
    return "不支持模型 " + "、".join(wanted_models(st, task, adapter))


def no_source(names):
    return "暂无可用来源支持 " + "、".join(dict.fromkeys(n for n in names if n))


def _spent(db, where, args):
    """{source: [dollars, orders]}: API orders from their requests, subscription orders from the usage ledger at
    official rates (what the same work would have cost). One without a cost yet counts at its source's average."""
    last = "(SELECT MAX(id) FROM source_leases z WHERE z.task_id=l.task_id AND substr(z.source,1,4)='sub:')"
    paid = f"""CASE WHEN substr(l.source,1,4)!='sub:' THEN l.usd WHEN l.id={last} THEN
               (SELECT SUM(CAST(COALESCE(u.amount,u.estimated_amount) AS REAL)) FROM usage_usd u
                WHERE u.task_id=l.task_id AND NOT EXISTS (SELECT 1 FROM gateway_parts g WHERE g.task_id=u.task_id AND g.part=u.part))
               ELSE 0 END"""
    out, open_ = {}, {}
    for r in db.all(f"""SELECT source, COUNT(*) n, COUNT(usd) known, SUM(usd) usd FROM
                        (SELECT l.source, {paid} usd FROM source_leases l WHERE {where}) GROUP BY source""", *args):
        out[r["source"]], open_[r["source"]] = [r["usd"] or 0, r["known"]], r["n"] - r["known"]
    return _averaged(out, open_)


def _averaged(out, open_):
    known = sum(n for _, n in out.values())
    mean = sum(usd for usd, _ in out.values()) / known if known else 0
    for source, row in out.items():
        each = row[0] / row[1] if row[1] and row[0] else mean or 1
        out[source] = [row[0] + each * open_[source], row[1] + open_[source]]
    return out


# An answer of 对外 API is no order and has no lease. Its numbers are kept as sums in source_shares: how many a source
# took, and what those with a known cost came to. By month (version 0), and by policy version for a plan by usage.

def _bump(db, version, scope_name, source, usd, n=1):
    db.run("""INSERT INTO source_shares VALUES(?,?,?,?,?,?) ON CONFLICT(version,scope,kind,source)
              DO UPDATE SET credit=credit+excluded.credit, n=n+excluded.n""", version, scope_name, API, source, usd, n)


def count_answer(db, source, month):
    _bump(db, 0, "month:" + month, source, 0)


def cost_answer(db, source, month, usd, version=None, *, n=1):
    """`version`: of the plan it was given out under, when 对外 API has its own."""
    _bump(db, 0, "month-usd:" + month, source, usd, n)
    if version is not None:
        _bump(db, version, "usd", source, usd, n)


def charge_invocation(db, chosen, source, month, usd, version, *, first):
    """One known-cost answer on the original turn. Each channel owns only its own charges."""
    if first and source != chosen:
        cost_answer(db, chosen, month, 0, version)
    cost_answer(db, source, month, usd, version, n=int(first and source == chosen))


def _answers(given, db, version, scope_name):
    """As _spent. `given`: {source: (_, answers)}."""
    known = {r["source"]: [r["credit"], r["n"]] for r in db.all(
        "SELECT source,credit,n FROM source_shares WHERE version=? AND scope=? AND kind=?", version, scope_name, API)}
    out = {x: known.get(x, [0, 0]) for x, (_, n) in given.items() if n}
    return _averaged(out, {x: max(0, given[x][1] - out[x][1]) for x in out})


def _each(rows, source):
    """What one more order of this source is expected to cost. Nothing known anywhere: all the same."""
    usd, n = rows.get(source, (0, 0))
    if n and usd:
        return usd / n
    count = sum(x[1] for x in rows.values())
    return sum(x[0] for x in rows.values()) / count if count and any(x[0] for x in rows.values()) else 1


def waits(st, source, why):
    """Full for the moment, and a place will come free: not a reason to use another model."""
    return why in (channel_budget.TIGHT, HOLD, SEAT) or why == "工位已满" or why == st.capped(source) and st.limits.get(source) != 0


def low(plan, usage):
    pct = usage.get("pct")
    return bool(plan.explicit and plan.min_pct and not usage.get("reset_passed")
                and pct is not None and pct < plan.min_pct)


def awaiting(task, st=None):
    """Does an eligible subscription take precedence over paid offers for this order?"""
    st = st or state()
    return st.awaits(task, st.plan(task))


def local_allowed(s, w, adapter, usage):
    return (not machine.is_cloud_host(w.get("host"))
            or s.account_checks.cloud_login(s, w, adapter, usage))


def options(st, task, w, adapter, *, slots=True, reserve=True):
    """[(Pick, hard)] for one executor of one worker. Hard: nothing may start there. A quota kept in reserve is
    not hard: an order bound to this machine still uses the account when no API can take over."""
    s, plan = st.s, st.plan(task, adapter)
    if task.get("quota_own_only") and not s.member_terminals.subscription(s, w, adapter):
        return []
    u = s.gemini_usage(w) if adapter == "gemini" else st.usage(w["host"], adapter) if w.get("host") else {}
    host = w.get("host") if adapter != "gemini" else None
    gateway_only = not local_allowed(s, w, adapter, u)
    local = ("local:" if host and s.paid_account(host, adapter) else "sub:") + adapter
    excluded = preflight.exclusions(task, w.get("host"))
    own, api = st.slots(w, adapter) if slots and st.extra else (True, True)
    room = api if is_api(local) else own
    why = "额度已用完" if host and adapter in s.blocked_adapters(host) else st.capped(local) or (None if room else "工位已满")
    no_subscription = "_own_host" in task and host and (gateway_only or is_api(local) or not s.own_dispatch.logged(u))
    if no_subscription:
        why = why or s.own_dispatch.text("own_login")
    if local in excluded:
        why = command_tools.MESSAGE
    if task.get("subscription_only") and is_api(local):
        why = "仅使用订阅账号"
    if not why and slots and is_api(local) and st.awaits(task, plan):
        why = SEAT
    keep = f"剩余额度低于 {plan.min_pct:g}%" if reserve and not why and not is_api(local) and low(plan, u) else None
    out = [] if gateway_only else [(Pick(local, name_of(local), st.rank(plan, local), None, why or keep,
                 tier(st, task, adapter, None, host) == 1), bool(why))]
    if task.get("subscription_only"):
        return out
    # Exclusive terminals require explicit overflow permission to work without a usable subscription.
    if no_subscription:
        if not plan.overflow:
            return out
        # Overflow is for a terminal with no usable subscription. A preferred
        # but signed-out executor must not hide a signed-in sibling on this host.
        if not task.get("adapter") and not task.get("task_model"):
            other = {a for a in ADAPTERS if a != adapter and local_allowed(s, w, a, st.usage(host, a))
                     and s.own_dispatch.logged(st.usage(host, a))
                     and st.rank(plan, "sub:" + a) is not None and not st.capped("sub:" + a)}
            if other and any(x["host"] == host and not x.get("maintenance_at")
                             and other.intersection(s.order_adapters(task, x)) for x in s.online_executors()):
                return out
    if (adapter in ABILITY and w.get("_gateway_poll", True) and s.has_feature(w, s.model_gateway.FEATURE)
            and adapter in s.adapters_of(w) and u.get("health") not in ("missing", s.startup.FAULT)):
        for ch, reason in st.routes(adapter):
            source = channel_source(ch, ABILITY[adapter])
            if source in excluded or (gateway_only and plan.sources and st.rank(plan, source) is None):
                continue
            has = tier(st, task, adapter, ch)
            reason = ((missing(st, task, adapter) if has is None else None) or reason or (None if api else "工位已满")
                      or (HOLD if st.held_back(plan, source) else SEAT if slots and st.awaits(task, plan, cloud=gateway_only) else None))
            out.append((Pick(source, name_of(source, ch), st.rank(plan, source), ch, reason, has == 1), bool(reason)))
    return out


def _switched_off(st, plan, source, adapter):
    """Does the policy itself say no to this source: turned off, or with no share? A turn that is another's now, and a
    channel the policy has no line for, are not that."""
    if not plan.explicit:
        return not mirror_models.managed_source(source) and st.rank(plan, source) is None
    if any(x == source and (not on or plan.mode == "ratio" and weight <= 0) for x, on, weight in plan.sources):
        return True
    return bool(plan.turn) and adapter in plan.covered and "class:" + adapter not in st.ranking(plan.turn)


def has_channel(st, orders, adapter):
    """Does this site have an API channel for this executor? For display only: unlike choose(), the answer does not
    change with whose turn it is, free seats, cooldowns or the work of other terminals."""
    ability, gateway = ABILITY.get(adapter), st.s.model_gateway
    group = st.models(adapter) or {}
    names = {m for m in (group.get("default"), group.get("backup"), *(group.get("models") or ())) if m}
    for ch in gateway.enabled(st.s, adapter) if ability else ():
        source = channel_source(ch, ability)
        if st.limit(source) == 0:
            continue
        for task in orders:
            coding = task["task_type"] == "coding"
            if ((not names or any(gateway.offers(ch, name, coding) for name in names))
                    and not _switched_off(st, st.plan(task, adapter), source, adapter)):
                return True
    return False


def _options_key(task, w, adapter, plan):
    # The same plan can be shared by a fresh order and one returning from a
    # failed launch. Never share the latter's exclusions with other orders.
    return (w["id"], adapter, id(plan), bool(task.get("subscription_only")),
            bool(task.get("quota_own_only")), task.get("task_model"), w.get("_gateway_poll", True),
            account_checks.cloud_poll(w), "_own_host" in task,
            task.get("adapter") if "_own_host" in task else None, preflight.exclusions(task, w.get("host")))


def choose(task, w, adapter, *, slots=True, reserve=True, st=None):
    """The source worker w would run this order on with this executor. The first of equal places wins: the
    terminal's own API before the channels, and those in 模型接入 order."""
    st = st or state()
    plan = st.plan(task, adapter)
    picks = st.listed if st.listing else st.picks
    if picks is None:
        return _choose(st, plan, task, w, adapter, slots, reserve)
    # Eligibility, account ranking, trace and grant all ask for the same source.
    # The per-order subscription check can only change a pick that can offer an API.
    gateway_only = machine.is_cloud_host(w.get("host")) and not local_allowed(
        st.s, w, adapter, st.usage(w["host"], adapter))
    paid = slots and (plan.seat_first or plan.guard_heavy(task) or gateway_only) and (
        st.s.paid_account(w.get("host"), adapter)
        or (w.get("_gateway_poll", True) and st.s.has_feature(w, st.s.model_gateway.FEATURE) and bool(st.routes(adapter))))
    key = (*_options_key(task, w, adapter, plan), slots, reserve, paid and st.awaits(task, plan, cloud=gateway_only))
    if key not in picks:
        picks[key] = _choose(st, plan, task, w, adapter, slots, reserve)
    return picks[key]


def _choose(st, plan, task, w, adapter, slots, reserve):
    found = options(st, task, w, adapter, slots=slots, reserve=reserve)
    if not found:
        return Pick("sub:" + adapter, name_of("sub:" + adapter), None, why_not="请在云主机登录对应的订阅账号或启用本站 API 渠道。")
    free = [p for p, _ in found if p.ok]
    if not plan.explicit and not plan.sources:
        free = [p for p in free if not mirror_models.managed_source(p.source)]
        return min(free, key=lambda p: p.spare) if free else found[0][0]   # no policy on this order: its own account, else any channel
    places = {p.source: st.place(plan, p.source) for p, _ in found}
    ranked = [p for p in free if places[p.source] is not None]
    if ranked:
        best = min(ranked, key=lambda p: (p.spare, places[p.source]))
        if best.spare:
            for p, _ in found:
                if places[p.source] is not None and not p.spare and not p.ok and waits(st, p.source, p.why_not):
                    return p   # a source that has the default is only full: wait for it
        return best
    if kept := next((p for p, _ in found if p.why_not in (HOLD, SEAT)), None):
        return kept
    local, hard = found[0]
    # Pins and sessions bypass ordinary rank comparison. Enforce a mirror's exclusions
    # only within the executors the snapshot actually describes.
    if st.mirror and adapter in plan.covered and local.rank is None:
        return Pick(local.source, local.name, None, why_not=BY_PLATFORM)
    if local.why_not and not hard:   # only its reserve is reached: not for new orders, but a bound one may stay
        return Pick(local.source, local.name, None, kept=local.why_not)
    return local


def feasible(task, w, adapter, source, st=None):
    """Is this very source still open for the order? Asked under the write lock."""
    st = st or state()
    return any(p.source == source and p.ok and p.rank is not None for p, _ in options(st, task, w, adapter))


def explicit(task):
    return bool(task.get("policy_plan"))


def account_key(task, w, pick, st=None):
    """Within one subscription, balance heavy work before the account tie-breaker."""
    st = st or state()
    plan = st.plan(task)
    if not pick or not pick.source.startswith("sub:"):
        return None
    key = (_account(st, plan.pick, w["host"], split(pick.source)[1])
           if plan.explicit and plan.pick != "default" else None)
    if task.get("resource_class") == "heavy" and st.s.host_spread.enabled():
        return st.s.host_heavy_running(w["host"]), key
    return key


def _account(st, how, host, adapter):
    u = st.usage(host, adapter)
    if how == "quota":
        return -(u["pct"] if u.get("pct") is not None else 0)
    if how == "reset":
        return u.get("reset") or "9"
    row = fact(st.db, "turns", (host, adapter),
               lambda: {(r["host"], r["adapter"]): r for r in st.db.all("SELECT host,adapter,at FROM source_turns")},
               lambda: st.db.one("SELECT at FROM source_turns WHERE host=? AND adapter=?", host, adapter))
    return row["at"] if row else ""


def ahead(task, selected=None):
    """The explicit plan's sources that come before the selected one, for the order's 尝试顺序."""
    st = state()
    plan, out = st.plan(task), []
    if selected and plan.mode != "order":
        return out   # shared out on purpose: nothing was tried and refused first
    live = {channel_source(ch, ABILITY[a]): (ch, why) for a in ADAPTERS for ch, why in st.routes(a)}
    for source in sorted(st.ranking(plan), key=st.ranking(plan).get):
        kind, a, _, _ = split(source)
        ch, why = live.get(source, (None, st.capped(source)))
        item = dict(adapter=a, account_type="subscription" if kind == "sub" else "relay")
        if ch:
            item["platform"] = ch["name"]
        if selected and all(selected.get(k) == item.get(k) for k in ("adapter", "account_type", "platform")):
            break
        out.append(dict(item, reason=why))
    return out


# ---- recording what was chosen

BY_PLATFORM = "由平台统一调度"      # a mirror never says how much goes where: that is settled with the main site


def reason_of(task, pick, st, skipped=(), bound=None):
    if mirror_models.document(st.db):
        return BY_PLATFORM
    if bound:
        return bound
    plan = st.plan(task, split(pick.source)[1])
    if pick.rank is None and st.place(plan, pick.source) is None:
        return "按执行器的账号执行"
    if plan.explicit and plan.mode == "idle":
        cap = st.capacity(pick.source)
        return f"自动均衡：已用 {st.running(pick.source)} / {cap}，负载最低"
    text = f"按顺序分配：第 {pick.rank + 1} 位"
    return text + ("，已跳过" + "、".join(f"{n}（{why}）" for n, why in skipped) if skipped else "，有空位")


def skipped(task, w, pick, st):
    """[(name, reason)] of the sources ahead of the chosen one."""
    plan = st.plan(task)
    if pick.rank is None or (plan.explicit and plan.mode != "order"):
        return []
    why = {}
    for a in ABILITY:
        if a in st.s.adapters_of(w):
            for p, _ in options(st, task, w, a):
                if p.rank is not None and p.rank < pick.rank:
                    label = p.why_not or "当时无空闲工位"
                    if p.source.startswith("sub:") and label == st.s.HEALTH["quota"]:
                        label = st.s.quota_label(st.usage(w["host"], a))
                    why[p.source] = (p.name, label)
    if not plan.explicit:
        return list(why.values())
    names = {channel_source(ch, ab): name_of(channel_source(ch, ab), ch) for ab in BY_ABILITY for ch in st.channels(ab)}
    out = []
    for source, place in sorted(st.ranking(plan).items(), key=lambda x: x[1]):
        if place < pick.rank:
            out.append(why.get(source) or (names.get(source) or name_of(source), st.capped(source) or "当时无空闲工位"))
    return out


def claim(st, task, w, pick, offered=(), at=None):
    s, db = st.s, st.db
    at = at or s.now()
    adapter = split(pick.source)[1]
    plan = st.plan(task, adapter)
    note_lease(st, plan, task, pick.source, at)
    if w and pick.source.startswith("sub:"):
        db.run("INSERT OR REPLACE INTO source_turns VALUES(?,?,?)", w["host"], split(pick.source)[1], at)
    waited = s.task_times.seconds(task.get("queued_at") or task.get("created_at"), at)
    if waited is not None and waited >= 0:
        db.run("""INSERT INTO source_speed VALUES(?,?) ON CONFLICT(source) DO UPDATE SET
                  wait_s=wait_s*? + excluded.wait_s*?""", pick.source, waited, SPEED_KEEP, 1 - SPEED_KEEP)


def note_lease(st, plan, task, source, at):
    """One order on one source. Its cost is added when it is known; the lease is filled in by the lease itself."""
    kind = plan.key[2] if plan.explicit else policy_kind(task)
    kind = {"design": "image"}.get(kind, kind)
    if kind in KINDS:
        st.db.run("INSERT INTO source_leases(task_id,day,version,scope,kind,source) VALUES(?,?,?,?,?,?)", task["id"], at[:10],
                  *(plan.key[:2] if plan.explicit else (0, "global")), kind, source)


def bind_lease(db, tid, lease):
    db.run("""UPDATE source_leases SET lease=? WHERE id=(SELECT MAX(id) FROM source_leases WHERE task_id=?) AND lease IS NULL""",
           lease, tid)


def gateway_snapshot(st, plan):
    return json.dumps({"gateway_sources": sorted(st.ranking(plan), key=st.ranking(plan).get)})


def next_channel(grant, tried, has=None):
    """The channel for this request of a running lease or of a direct answer. An explicit plan stays on the
    channel it was given while that works; an older one follows 模型接入 order on every request, as before.
    `has(channel)`: whether it can provide the model of this request."""
    st = State()   # after a network round trip nothing read earlier counts
    adapter = grant["adapter"]
    own = grant.get("source_id")
    frozen = _snapshot(grant["policy_plan"]).get("gateway_sources") if grant.get("policy_plan") else None
    plan = st.plan(grant) if frozen is None else Plan("order", [(x, True, 0) for x in frozen])
    explicit = plan.explicit and adapter in ABILITY   # the policy has no row for a Gemini channel: 模型接入 order
    restricted = explicit
    if st.mirror and adapter in ABILITY:
        restricted = (frozen is not None or bool(mirror_models.document(st.db))
                      or adapter in plan.covered)
    ready = []
    for n, (ch, why) in enumerate(st.routes(adapter)):
        source = channel_source(ch, DIRECT[adapter])
        if ch["id"] in tried or (why and not (source == own and why in (st.capped(source), channel_budget.TIGHT))):
            continue
        if has and not has(ch):
            continue
        rank = st.rank(plan, source)
        if mirror_models.managed_source(source) and rank is None and source != own:
            continue
        if restricted and rank is None and source != own:
            continue
        ready.append(((source != own, rank or 0, n) if explicit else (n,), ch, source))
    if not ready:
        return None
    return min(ready, key=lambda x: x[0])[1:]


def move(grant, ch, source):
    """Occupy the channel before the request leaves. False: another order took its last place meanwhile."""
    if source == grant.get("source_id"):
        return True
    s = _s()
    if "lease" not in grant:
        grant["source_id"] = source
        if grant.get("on_source"):
            grant["on_source"](source)
            s.db.lease_wakeup.notify()  # direct_running no longer holds the old channel
        return True
    with s.db.conn.transaction():
        if State().capped(source):
            return False
        before = grant.get("source_name")
        moved = s.db.run("""UPDATE tasks SET source_id=?, source_name=?, source_why=? WHERE id=? AND leased_at=?""",
                         source, name_of(source, ch), f"{before or '原来源'}不可用，已自动切换至此来源",
                         grant["task_id"], grant["leased_at"])
        if moved.rowcount:
            s.db.conn.after_commit(s.db.lease_wakeup.notify)
    grant["source_id"], grant["source_name"] = source, name_of(source, ch)
    return True


def direct(task, adapter=None, st=None, every=False):
    """[(rank, executor, channel, source, why not)] for an answer without a terminal, the best first. `every`: also
    the channels that cannot provide the model."""
    st = st or state()
    plan, out = st.plan(task), []
    for a in ADAPTERS:
        if adapter in (None, a):
            for n, (ch, why) in enumerate(st.routes(a)):
                source = channel_source(ch, ABILITY[a])
                has = 0 if every else tier(st, task, a, ch)
                if has is not None and (rank := st.rank(plan, source)) is not None:
                    out.append((rank + SPARE * has, n, a, ch, source, why))
    if any(x[0] < SPARE and x[5] and waits(st, x[4], x[5]) for x in out) and not any(x[0] < SPARE and not x[5] for x in out):
        out = [x for x in out if x[0] < SPARE]   # one that has the default is only full: wait for it
    return [(rank, a, ch, source, why) for rank, _, a, ch, source, why in sorted(out, key=lambda x: x[:2])]


# ---- images and videos

def media_plan(policy, kind, st):
    raw = (policy.get("plans") or {}).get(kind)
    if not raw:
        return None
    scope_name = policy["project"] if kind in policy.get("plan_overrides", ()) else "global"
    key = ("media", policy["version"], scope_name, kind)
    if key not in st._plans:   # kept alive with the state: rankings are looked up by the plan itself
        st._plans[key] = _media_plan(raw, policy["version"], scope_name, kind, st)
    return st._plans[key]


def _media_plan(raw, version, scope_name, kind, st):
    return st._read(dict(raw, version=version, scope=scope_name, kind=kind,
                         min_pct=raw.get("min_quota_pct", 0), pick="default"))


def codex_open(st):
    """Can a GPT subscription start an image now?"""
    if st.capped("sub:codex"):
        return False
    st._count()
    return any(h["local"].get("codex") == "sub:codex" and not st.usage(h["host"], "codex").get("blocked")
               and st.room(h["host"], {"claude_code": 0, "codex": 0} | h["slots"], "codex")[0] for h in st.fleet())


def media_order(policy, kind, rows, st=None):
    """(rows in the order to try, codex): `codex` says whether the GPT subscription is "first", a "backup", or
    "off". Full channels are left at the end, marked, so that an order can wait for one of them."""
    st = st or state()
    plan = media_plan(policy, kind, st)
    ids = {f"ch:{r['id']}:{kind}": r for r in rows}
    codex = "first" if kind == "image" and policy["image_priority"] == "codex" else "backup"
    if not plan:
        order = list(ids)
    else:
        ranking = st.ranking(plan)
        order = [x for x in sorted(ranking, key=ranking.get)]
        codex = "off" if "sub:codex" not in ranking else "backup"
        for source in order:
            if source == "sub:codex":
                codex = "first" if codex_open(st) else "backup"
                break
            if source in ids and not st.capped(source):
                break
        order = [x for x in order if x in ids]
    full = [x for x in order if st.capped(x)]
    return [dict(ids[x], source_full=x in full) for x in [x for x in order if x not in full] + full], codex


def media_claim(policy, kind, tid, provider, st=None, serving=None):
    """In the transaction that stores the job. Returns whether it holds one of the channel's places already.
    `serving`: the channels that can provide this job's model; the others earn no share from it."""
    st = st or State()
    source = f"ch:{provider['id']}:{kind}"
    plan = media_plan(policy, kind, st)
    held = not st.capped(source)
    if mirror_models.document(st.db):
        allowed = sorted(st.ranking(plan), key=st.ranking(plan).get)
        if source not in allowed:
            raise ValueError("Unscheduled media channel")
        st.db.run("UPDATE tasks SET policy_plan=? WHERE id=?", json.dumps({"media_sources": allowed}), tid)
    rank = (st.ranking(plan).get(source, 0) if plan else
            next((n for n, ch in enumerate(st.channels(kind)) if ch["id"] == provider["id"]), 0))
    why = reason_of({}, Pick(source, "", rank), _Fixed(st, plan or Plan("order", [], explicit=False)))
    note_lease(st, plan or Plan("order", [], explicit=False), dict(id=tid, task_type=kind), source, st.s.now())
    st.db.run("UPDATE tasks SET source_id=?, source_name=?, source_why=? WHERE id=?",
              source, name_of(source, provider), why if held else why + "，等待空闲", tid)
    return held


class _Fixed:
    """A State whose plan is already known."""
    def __init__(self, st, plan):
        self.st, self._plan = st, plan

    def plan(self, _, adapter=None):
        return self._plan

    def __getattr__(self, name):
        return getattr(self.st, name)


def media_enter(provider_id, kind, tid):
    """A waiting media job asks for a place. Counted and taken in one transaction."""
    s = _s()
    with s.db.conn.transaction():
        if State().capped(f"ch:{provider_id}:{kind}"):
            return False
        s.db.run("UPDATE media_jobs SET source_held=1 WHERE task_id=?", tid)
    return True


# ---- 试算

BLOCKS = {"share": "比例", "seat": "订阅工位", "total": "通道总额度", "slots": "终端工位", "limit": "来源上限", "quota": "额度", "daily": "每日上限", "fault": "来源暂时不可用",
          "model": "不支持所需模型", "none": "暂无已启用的来源"}


def simulate(task, n, st, workers):
    """Hand out n orders at once in memory. Ranks, limits, slots, shares and account choice are the very functions a
    lease uses; nothing is written. 对外 API: a channel answers by itself and needs no terminal."""
    answers = {}   # source -> it only offers the backup model
    if task.get("lane") == API:
        answers = {x[3]: x[0] >= SPARE for x in direct(task, st=st) if not x[4]}
        workers = [(dict(w, _gateway_poll=False), room) for w, room in workers]
    s, plan = st.s, st.plan(task)
    st._count()
    st.load_usage()
    got, hosts = {}, {}
    gemini = st.shared_gemini() if task.get("lane") != API else {}
    running = s.gemini_running() if gemini else {}
    for w, room in workers:
        host = w["host"]
        h = hosts.setdefault(host, dict(w=w, room=0, cap={a: 0 for a in ADAPTERS} | {
            a: c for a, c in s.host_slots(host, list(ABILITY)).items() if a in s.adapters_of(w)}, may={}, spare=set()))
        h["room"] += room
        adapters = list(ABILITY)
        if w["id"] in gemini and s.gemini_ready(w):
            adapters.append("gemini")
            free = gemini[w["id"]] - running[w["id"]]
            h["gemini"] = h.get("gemini", 0) + min(room, free)
        for a in adapters:
            if a in s.adapters_of(w):
                for p, hard in options(st, task, w, a, slots=False):
                    if p.rank is not None and (p.ok or p.why_not == HOLD or (p.why_not or "").startswith(("同时 ", "已达并发上限（"))):   # i18n-skip
                        h["may"][p.source] = a
                        if p.spare:
                            h["spare"].add(p.source)
    turns = {(r["host"], r["adapter"]): r["at"] for r in st.db.all("SELECT * FROM source_turns")}
    clock = 0
    # A subscription has quota left: what finds no place there waits, and no API is used (State.awaits).
    seat_first = plan.seat_first and any(not is_api(x) for h in hosts.values() for x in h["may"])

    def seats(source):
        if source in answers:
            return [None]
        a = split(source)[1]
        api = is_api(source)
        return [h for h in hosts.values() if h["room"] > 0 and source in h["may"]
                and (h["gemini"] > 0 if a == "gemini" else st.room(h["w"]["host"], h["cap"], a)[api])]

    def account(h, source):
        a, host = split(source)[1], h["w"]["host"]
        load = sum(sum(x) for x in st._hosts.get(host, {}).values())
        if is_api(source) or plan.pick == "default":
            return ("", load, host)
        if plan.pick == "rotate":
            return (str(turns.get((host, a), "")), load, host)
        return (_account(st, plan.pick, host, a), load, host)

    left = n
    while left:
        ranking = st.ranking(plan) if plan.explicit else None
        if ranking is None:
            order = sorted({x for h in hosts.values() for x in h["may"]} | answers.keys(),
                           key=lambda x: (st.rank(plan, x), is_api(x) and not x.startswith("local:"), _place(st, x)))
        else:
            order = sorted(ranking, key=ranking.get)
        places = {}
        only_backup = {x for h in hosts.values() for x in h["spare"]} - {
            x for h in hosts.values() for x in h["may"] if x not in h["spare"]} | {x for x, spare in answers.items() if spare}
        first = [x for x in order if x not in only_backup]
        for group in (first, [x for x in order if x in only_backup]):
            for source in group:
                if (not st.capped(source) and not st.held_back(plan, source) and not (seat_first and is_api(source))
                        and (free := seats(source))):
                    places[source] = free
                    break
            if places or any(st.limits.get(x) != 0 and (x in answers or any(x in h["may"] for h in hosts.values())) for x in first):
                break   # the backup model is for when no source has the default, not for when they are full
        if not places:
            break
        now = list(places)
        if not now:
            break
        source = now[0]
        if source in answers:
            st.add(source, None, None)
        else:
            h = min(places[source], key=lambda x: account(x, source))
            a, host = split(source)[1], h["w"]["host"]
            h["room"] -= 1
            if a == "gemini":
                h["gemini"] -= 1
            st.add(source, host, a)
            clock += 1
            turns[(host, a)] = f"~{clock:06d}"
        st._ranks.clear()
        got[source] = got.get(source, 0) + 1
        left -= 1
    return got, left, _blocked(st, plan, task, workers, seat_first) if left else []


def _place(st, source):
    kind, a, cid, _ = split(source)
    return next((n for n, (ch, _) in enumerate(st.routes(a)) if ch["id"] == cid), -1) if kind == "ch" else -1


def wanted(st, plan):
    if plan.explicit:
        return sorted(st.ranking(plan), key=st.ranking(plan).get)
    return [x["id"] for x in items_to_sources(plan.sources, st.channels) if x["enabled"]]


def _blocked(st, plan, task, workers, seat_first=False):
    """[(source, block)] for every enabled source, and what to change first comes first."""
    out = []
    st._routes.clear()
    for source in wanted(st, plan):
        kind, a, cid, _ = split(source)
        if a == "gemini" and (task.get("lane") == API or not st.shared_gemini()):
            continue
        if st.capped(source):
            out.append((source, "limit"))
        elif st.held_back(plan, source):
            out.append((source, "share"))
        elif a == "gemini":
            mine = [w for w, _ in workers if w["id"] in st.shared_gemini()]
            ready = any(st.s.gemini_ready(w) and not low(plan, st.s.gemini_usage(w)) for w in mine)
            out.append((source, "quota" if mine and not ready else "slots"))
        elif seat_first and is_api(source):
            out.append((source, "seat"))
        elif kind == "ch":
            why = next((why for ch, why in st.routes(a) if ch["id"] == cid), None)
            ch = next((ch for ch, _ in st.routes(a) if ch["id"] == cid), None)
            out.append((source, "daily" if why == st.s.model_gateway.LIMIT else "total" if why in (
                        channel_budget.SPENT, channel_budget.EXPIRED, channel_budget.TIGHT) else "fault" if why else
                        "model" if ch and tier(st, task, a, ch) is None else "slots"))
        else:
            mine = [w for w, _ in workers if a in st.s.adapters_of(w) and
                    local_allowed(st.s, w, a, st.usage(w["host"], a)) and
                    (("local:" if st.usage(w["host"], a).get("account_type") in PAID else "sub:") + a) == source]
            if mine:
                spent = [w for w in mine if st.usage(w["host"], a).get("blocked") or (
                    kind == "sub" and low(plan, st.usage(w["host"], a)))]
                out.append((source, "quota" if len(spent) == len(mine) else "slots"))
    return out


def simulate_media(policy, kind, n, st):
    plan = media_plan(policy, kind, st)
    totals = st.s.model_channels.spend(st.s.now()[:10])
    reasons = {}
    for row in st.channels(kind):
        if st.s.model_channels.reached(row, totals):
            reasons[f"ch:{row['id']}:{kind}"] = "daily"
    if not plan:
        order = [blank(channel_source(ch, kind)) for ch in st.channels(kind)]
        if kind == "image":
            order.insert(0 if policy["image_priority"] == "codex" else len(order), blank("sub:codex"))
        plan = Plan("order", [(x["id"], True, 0) for x in order])
    st._count()
    got, left = {}, n
    while left:
        ranking = st.ranking(plan)
        free = [x for x in sorted(ranking, key=ranking.get) if x not in reasons and not st.capped(x)
                and (x != "sub:codex" or codex_open(st))]
        if not free:
            break
        source = free[0]
        host = None
        if source == "sub:codex":
            host = next(h["host"] for h in st.fleet() if h["local"].get("codex") == "sub:codex"
                        and not st.usage(h["host"], "codex").get("blocked")
                        and st.room(h["host"], {"claude_code": 0, "codex": 0} | h["slots"], "codex")[0])
        st.add(source, host, "codex" if host else None)
        st._ranks.clear()
        got[source] = got.get(source, 0) + 1
        left -= 1
    blocks = [(x, reasons.get(x) or ("limit" if st.capped(x) else "slots")) for x in st.ranking(plan)] if left else []
    return got, left, blocks
