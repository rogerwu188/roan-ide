"""which models this site may use. One record, five groups (claude, gpt, gemini, image, video).

A model is the group's default (at most one), usable by name only (ticked), or not usable at all (not ticked).
A group may name a backup, used only when the default cannot be. gpt also has allowed efforts and a default one.

- Submission (task_models.prepare): naming an unticked model or effort is refused, no order is made. Never replaced.
- Lease (task_models.lease_fields): the order's own range = default + the one it named + backup + the CLI's own small
  background model. It goes out with the lease and is stored on the order (tasks.model_scope).
- Gateway (model_gateway.route): a request outside the order's range is not forwarded.
- Afterwards (audit): an executor that reports a model outside the range is noted on the order (tasks.model_violation).

Stored in meta (META_KEY); every change is written to model_policy_log. claude and gpt are seeded at the first read
after the upgrade, gemini / image / video once this site has any model of that kind (seed_group). From then on only an
administrator changes the record: a model that turns up later is listed, not ticked.
"""
import json
import re
from collections import Counter
from typing import Optional

from fastapi import HTTPException

from common import machine
from server import site_reset
from server import console_batch
from server.run_models import MODEL_RE

META_KEY = "model_policy"
LEGACY_CATALOG = "model_catalog"      # the 可选模型 list before this record (read once, by the seed)
NOT_ALLOWED = "MODEL_NOT_ALLOWED"
FEATURE = "model_policy_v1"           # the worker keeps its CLI inside the range a lease carries
KINDS = ("claude", "gpt", "gemini", "image", "video")
TEXT = ("claude", "gpt", "gemini")
MEDIA = ("image", "video")
LABELS = {"claude": "Claude", "gpt": "GPT", "gemini": "Gemini", "image": "图像", "video": "视频"}
KIND_OF = {"claude_code": "claude", "codex": "gpt", "gemini": "gemini"}
ADAPTER_OF = {v: k for k, v in KIND_OF.items()}
UNITS = {"image": "usd_per_image", "video": "usd_per_second"}
SMALL = "claude-haiku-5-5"            # Claude Code's own background model: a row of its own (system)
EFFORTS = ("low", "medium", "high", "xhigh", "ultra")
SEED_DEFAULT = {"claude": "claude-opus-5-6", "gpt": "gpt-6.3-astra", "video": "MiniMax-H3"}
SEED_EFFORT = "ultra"
SEED_MODELS = {"claude": ["claude-fable-5-2", "claude-opus-5-6", "claude-opus-5-5", "claude-sonnet-5-6"],
               "gpt": ["gpt-6.3-astra", "gpt-6.2-astra"], "gemini": []}
RECENT_S = 30 * 86400
VIOLATION = "实际使用了未启用的模型"
SCHEMA = """
CREATE TABLE IF NOT EXISTS model_policy_log(
 id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, actor TEXT, kind TEXT NOT NULL, version INTEGER NOT NULL,
 before TEXT, after TEXT NOT NULL);
"""
_NAME = re.compile(r"(?:^|[^a-z0-9])((?:claude|gpt|gemini)-[a-z0-9][a-z0-9._-]*)")
_SUFFIX = re.compile(r"(?:-v\d+|-latest|-20\d{6}|-20\d\d-\d\d-\d\d)$")


# ---- names

def canonical(name) -> str:
    """The public name behind a provider's spelling: us.anthropic.claude-opus-5-6-v1:0, claude-opus-5-6[1m],
    anthropic/claude-opus-5.6 and claude-opus-5-6-20261101 are all claude-opus-5-6. Any other name: itself."""
    low = str(name or "").strip().lower()
    m = _NAME.search(low)
    if not m:
        return low
    out = m[1].rstrip("._-")
    while (cut := _SUFFIX.sub("", out)) != out:
        out = cut
    return re.sub(r"(?<=\d)\.(?=\d)", "-", out) if out.startswith("claude-") else out


def kind_of_name(name) -> Optional[str]:
    c = canonical(name)
    return next((k for k in TEXT if c.startswith(k + "-")), None)


def permits(scope, name) -> bool:
    """scope: public names. Any Haiku version stands for the CLI's background model: which one an executor asks for
    depends on its own version."""
    c = canonical(name)
    return any(c == canonical(m) for m in scope) or (c.startswith("claude-haiku-") and SMALL in scope)


def permits_exactly(g, name) -> bool:
    """Naming a model at submission: ticked, no family rule."""
    c = canonical(name)
    return any(c == canonical(m) for m in (g or {}).get("models") or [])


def target_permitted(scope, name, target) -> bool:
    """A channel's own id for a model (its map, its default). An id that names a public model is judged as that
    model; a private alias stands for the name it is mapped from."""
    return permits(scope, target if kind_of_name(target) else name)


def mapped_permitted(s, scope, name, target) -> bool:
    """What the admin typed for a model in a channel's name table. A name of the provider's own (gpt-6.3-astra-azure)
    is that model, however it is spelled. Another real model still has to be ticked: the table is no way around it."""
    if target_permitted(scope, name, target) or canonical(target) == canonical(name):
        return permits(scope, name)
    from server import usage_costs
    kind = kind_of_name(target)
    real = {canonical(m) for m in [*((load(s)["groups"].get(kind) or {}).get("models") or []), *SEED_MODELS.get(kind, ()), SMALL]}
    return (canonical(target) not in real and permits(scope, name)
            and not usage_costs.official_rate(s.db.conn, s.now()[:10], ADAPTER_OF[kind], target))


# ---- the record

def _load(s) -> Optional[dict]:
    row = s.db.one("SELECT value FROM meta WHERE key=?", META_KEY)
    return json.loads(row["value"]) if row else None


def _store(s, data) -> None:
    s.db.run("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", META_KEY, json.dumps(data, ensure_ascii=False))


def _log(s, actor, kind, version, before, after) -> None:
    s.db.run("INSERT INTO model_policy_log(at,actor,kind,version,before,after) VALUES(?,?,?,?,?,?)", s.now(), actor, kind,
             version, json.dumps(before, ensure_ascii=False) if before else None, json.dumps(after, ensure_ascii=False))


def load(s) -> dict:
    data = _load(s)
    if data:
        return data
    with s.db.conn.transaction():
        if not (data := _load(s)):
            data = {"version": 1, "updated_at": s.now(), "updated_by": None, "groups": {}}
            for kind in ("claude", "gpt"):
                data["groups"][kind] = _seed_text(s, kind)
                _log(s, "升级", kind, 1, None, data["groups"][kind])
            _store(s, data)
    return data


# For reading only: a console listing asks for every machine and order. Writers load() inside their transaction.
_read = console_batch.once(load)


def group(s, kind: str) -> Optional[dict]:
    """{"models": [ticked], "default", "backup", ["allowed_efforts", "default_effort"]}. None: a gemini / image / video
    group this site has never had a model for."""
    found = _read(s)["groups"].get(kind)
    if found or kind not in KINDS or not (_seed_media(s, kind) if kind in MEDIA else _seed_text(s, kind)):
        return found
    with s.db.conn.transaction():
        data = load(s)
        if kind not in data["groups"]:
            seeded = _seed_media(s, kind) if kind in MEDIA else _seed_text(s, kind)
            if not seeded:
                return None
            data["groups"][kind] = seeded
            data["version"] += 1
            _store(s, data)
            _log(s, "升级", kind, data["version"], None, seeded)
        return data["groups"][kind]


def seed_all(s) -> None:
    for kind in KINDS:
        group(s, kind)


# ---- the first record: what the site could use the day before

def _legacy(s) -> Optional[dict]:
    row = s.db.one("SELECT value FROM meta WHERE key=?", LEGACY_CATALOG)
    try:
        data = json.loads(row["value"]) if row else None
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _gemini_probes(s) -> list:
    """Personal Gemini reports per machine, not per host. Only model names leave here, never whose they are."""
    out = []
    for r in s.db.all("SELECT gemini_probe FROM workers WHERE gemini_probe IS NOT NULL"):
        try:
            found = json.loads(r["gemini_probe"])
        except (TypeError, ValueError):
            continue
        if isinstance(found, dict):
            out.append(found)
    return out


def _gemini_accounts(s) -> list:
    """The gemini-* names the owners' own accounts have (`agy models`): listed on the page, never ticked by this."""
    names = (m for p in _gemini_probes(s) for m in [*(p.get("models") or []), p.get("active_model")])
    return list(dict.fromkeys(canonical(m) for m in names if isinstance(m, str) and MODEL_RE.fullmatch(m)
                              and kind_of_name(m) == "gemini"))


def observed(s, adapter) -> list:
    """Models the executors last reported running by default, the most common first."""
    rows = s.db.all("SELECT active_model FROM adapter_usage WHERE adapter=? AND active_model IS NOT NULL", adapter)
    if adapter == "gemini":
        rows += [{"active_model": p.get("active_model")} for p in _gemini_probes(s)]
    names = Counter(r["active_model"] for r in rows if isinstance(r["active_model"], str)
                    and MODEL_RE.fullmatch(r["active_model"]) and kind_of_name(r["active_model"]) == KIND_OF[adapter])
    return [m for m, _ in sorted(names.items(), key=lambda x: (-x[1], x[0]))]


def _public_api(s, since) -> dict:
    """{public name: last use} of models that answered the public API, its own model names resolved."""
    out = {}
    for r in s.db.all("""SELECT model, MAX(day) at FROM openai_usage_daily WHERE day>=? GROUP BY model""", since[:10]):
        if kind_of_name(r["model"]):   # what `auto` really ran on
            out[canonical(r["model"])] = r["at"]
    for r in s.db.all("""SELECT COALESCE(m.target,r.model) model, MAX(r.at) at FROM openai_requests r
                         LEFT JOIN openai_entry_models m ON m.name=r.model
                         WHERE r.at>=? AND r.status=200 AND r.model IS NOT NULL GROUP BY 1""", since):
        prefix, _, name = r["model"].partition("/")
        if prefix in ("claude", "codex", "gemini") and MODEL_RE.fullmatch(name) and kind_of_name(name):
            out[canonical(name)] = max(r["at"], out.get(canonical(name), ""))
    return out


def _media_used(s, kind) -> dict:
    from server import media
    return {r["model"]: r["at"] for r in s.db.all(
        """SELECT model, MAX(updated_at) at FROM media_jobs WHERE media_type=? AND phase='done' AND reason IS NULL
           AND updated_at>=? GROUP BY model ORDER BY COUNT(*) DESC, model""", kind, media.utc(-RECENT_S))}


def _channels(s, kind) -> list:
    """Enabled channels serving this kind, also one that is over today's limit: {id, name, ids, default, model_map}."""
    from server import media, model_channels
    out = []
    for row in media.providers():
        item = model_channels.settings(row).get(kind)
        if not item or not row["enabled"] or not item["enabled"]:
            continue
        ids = model_channels.listed(row, kind)
        out.append({"id": row["id"], "name": row["name"], "ids": ids, "default": item["default_model"], "model_map": item["model_map"]})
    return out


def signed_in(s) -> set:
    """Executors this site has an account for: signed in on one of its terminals at some time. A machine that sleeps, a
    lost login or a spent quota keeps it; an account nobody ever connected is not one of this site's."""
    found = set()
    for r in s.db.all("""SELECT u.*, w.features, w.adapters FROM adapter_usage u
                         JOIN workers w ON w.host=u.host AND w.status!='revoked'"""):
        usage = s.usage_view(r)
        if machine.is_cloud_host(r["host"]) and not (
                r["adapter"] in s.adapters_of(r) and s.account_checks.cloud_capable(s, r)
                and (r["signed_in_at"] or s.account_checks.cloud_login(s, r, r["adapter"], usage))):
            continue
        if not usage["unused"]:
            found.add(r["adapter"])
    return found


def connected(s) -> set:
    """Kinds of model this site can run at all, by an account of a terminal or by a channel."""
    cache = getattr(s.db, "mirror_models", None)
    return {KIND_OF[a] for a in signed_in(s) if a in KIND_OF} | {
        k for k in KINDS if _channels(s, k) or cache and k in ("claude", "gpt") and any(cache.routes(k))}


def _unique(names, kind=None) -> list:
    """Text models by their public name. An image / video id is what its channel calls it (also gpt-image-…)."""
    out = {}
    for name in names:
        if name:
            out.setdefault(name if kind in MEDIA or kind_of_name(name) is None else canonical(name), None)
    return list(out)


def _seed_text(s, kind) -> Optional[dict]:
    adapter = ADAPTER_OF[kind]
    legacy = _legacy(s)
    listed = [m for m in (legacy or {}).get(adapter) or [] if isinstance(m, str) and MODEL_RE.fullmatch(m)]
    if legacy is None:
        listed = SEED_MODELS[kind] + observed(s, adapter)
    if kind == "gemini":
        listed = listed or observed(s, adapter)   # nothing was ever listed: what its machines are set up to run
        if not listed:
            return None
        default = next((m for m in observed(s, adapter) if m in listed), listed[0])
    else:
        default = SEED_DEFAULT[kind]
    backup = None
    if kind == "claude":   # a relay that was set to answer with another model keeps doing so, as the backup
        backup = next((canonical(c["default"]) for c in _channels(s, kind) if c["default"]
                       and kind_of_name(c["default"]) == kind and canonical(c["default"]) != default), None)
    used = [m for m in _public_api(s, s.now(-RECENT_S)) if kind_of_name(m) == kind]
    out = {"models": _unique([*listed, default, backup, *used, SMALL if kind == "claude" else None]),
           "default": canonical(default), "backup": backup}
    if kind == "gpt":
        out.update(allowed_efforts=list(EFFORTS), default_effort=SEED_EFFORT)
    return out


def _seed_media(s, kind) -> Optional[dict]:
    """The channel's own default (else SEED_DEFAULT, else its first model), plus those that worked in the last 30 days."""
    offers = [c for c in _channels(s, kind) if c["ids"]]
    if not offers:
        return None
    first = offers[0]
    default = first["model_map"].get(first["default"], first["default"])
    if default not in first["ids"]:      # nobody chose one on the channel
        wanted = SEED_DEFAULT.get(kind)
        default = wanted if any(wanted in c["ids"] for c in offers) else first["ids"][0]
    return {"models": list(dict.fromkeys([default, *_media_used(s, kind)])), "default": default, "backup": None}


# ---- what an order may use

def names_text(g: Optional[dict]) -> str:
    models = (g or {}).get("models") or []
    default = (g or {}).get("default")
    ordered = ([default] if default in models else []) + [m for m in models if m != default]
    return "、".join(m + ("（默认）" if m == default else "") for m in ordered)


def refusal(g: Optional[dict], kind: str, name: Optional[str] = None) -> str:
    """name None: the group is closed, or has no default for an order that names nothing."""
    names = names_text(g)
    if not names:
        if name and kind in TEXT:
            return f"模型 {name} 未启用。"
        return f"{LABELS[kind]}模型未启用。" if kind in MEDIA else f"{LABELS[kind]} 模型未启用。"
    if name is None:
        return f"未设置 {LABELS[kind]} 默认模型，请指定模型。可用模型：{names}"
    return f"模型 {name} 未启用。可用模型：{names}"


def order_refusal(g: Optional[dict], allowed: list, name: str) -> str:
    """At the gateway: what this one order may use. A ticked model it did not name is open to others only."""
    names = names_text({"models": allowed, "default": (g or {}).get("default")})
    only_named = "（需在提交时指定）" if permits_exactly(g, name) else ""
    return f"当前任务无法使用模型 {name}{only_named}。可用模型：{names}"


def effort_refusal(g: dict, effort: str) -> str:
    default = g["default_effort"]
    names = [default, *(e for e in g["allowed_efforts"] if e != default)]
    return f"推理强度 {effort} 未启用。可用强度：" + "、".join(e + ("（默认）" if e == default else "") for e in names)


def refuse(message: str, g: Optional[dict] = None):
    raise HTTPException(400, {"error_code": NOT_ALLOWED, "error_msg": message, "models": (g or {}).get("models") or []})


def scope(g: dict, named: Optional[str] = None) -> list:
    """默认 + 点名的 + 备用 + 命令行自己的后台小模型."""
    small = SMALL if SMALL in g["models"] else None
    return _unique([g["default"], named, g["backup"], small])


def grant_scope(raw) -> Optional[list]:
    """tasks.model_scope -> names. None: leased before this rule existed (it finishes under the old one)."""
    try:
        value = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, list) else None


# ---- what it really used

def audit(s, task_id: str, t: Optional[dict] = None) -> None:
    """Compare what the current lease's executor reported with the order's range. It only writes a note.
    t: the full row, read in this transaction and kept up to date by run_models."""
    from server import run_models
    t = t or s.db.one("""SELECT id,adapter,leased_at,worker_id,model_scope,model_violation,run_models
                         FROM tasks WHERE id=?""", task_id)
    allowed = grant_scope(t and t["model_scope"])
    if not allowed or not t["leased_at"]:
        return
    entry = next((e for e in run_models.load(t) or [] if e.get("lease") == t["leased_at"]
                  and e.get("worker_id") == t["worker_id"]), None)
    if not entry:
        return
    report = (entry.get("exec_report") or {}).get("reported") or {}
    names = [*(entry.get("models") or []), *(entry.get("usage") or []), *((entry.get("rollout") or {}).get("models") or []),
             *(f.get("model") for f in entry.get("reported") or [] if isinstance(f, dict)), report.get("model")]
    outside = [m for m in dict.fromkeys(names) if isinstance(m, str) and not permits(allowed, m)]
    if not outside:
        return
    kind = KIND_OF.get(t["adapter"])
    # A relay answers with its own private id for a model this order may use: that is not another model.
    aliases = {v for c in _channels(s, kind) for k, v in c["model_map"].items()
               if permits(allowed, k) and mapped_permitted(s, allowed, k, v)} if kind in ("claude", "gpt") else set()
    outside = [m for m in outside if m not in aliases]
    known = grant_scope(t["model_violation"]) or []
    if merged := [*known, *(m for m in outside if m not in known)]:
        if merged != known:
            s.db.run("UPDATE tasks SET model_violation=? WHERE id=?", json.dumps(merged[:10]), task_id)
            s.db.event(task_id, "model_violation", {"models": merged[:10], "message": VIOLATION})


def annotate(t: dict) -> None:
    """The order's view: where its model came from, its range, and a model it should not have used."""
    allowed, outside = grant_scope(t.pop("model_scope", None)), grant_scope(t.pop("model_violation", None))
    source, by = t.pop("model_source", None), t.pop("model_named_by", None)
    if source or allowed:
        source = source or "default"
        t["model_choice"] = {"source": source, "source_text": "指定" if source == "named" else "默认",
                             "named_by": by, "allowed_models": allowed or []}
    if outside:
        t["model_violation"] = {"models": outside, "text": VIOLATION + "：" + "、".join(outside)}


def warnings(conn, where, args, today) -> list:
    """For the administrator's reminders, on the read-only usage snapshot: orders of the last 7 days."""
    rows = conn.execute(f"""SELECT id,model_violation FROM (SELECT *, date(COALESCE(finished_at,leased_at)) AS day FROM tasks
        WHERE model_violation IS NOT NULL) WHERE {where} AND day>=date(?,'-6 days') ORDER BY day DESC, id""",
                        (*args, today)).fetchall()
    if not rows:
        return []
    models = dict.fromkeys(m for _, raw in rows for m in grant_scope(raw) or [])
    return [dict(reason="model_not_allowed", message=VIOLATION, tasks=[r[0] for r in rows[:20]], count=len(rows),
                 models=list(models))]


# ---- GET / PUT /v1/settings/model-policy

def _last_used(s) -> dict:
    """{kind: {name: time}} over the last 30 days, successful or not for text orders."""
    out = {k: {} for k in KINDS}

    def put(kind, name, at):
        if kind and at and at > out[kind].get(name, ""):
            out[kind][name] = at

    for r in s.db.all("""SELECT m.value model, MAX(t.leased_at) at FROM tasks t,
                         json_each(CASE WHEN json_valid(t.run_models) THEN t.run_models ELSE '[]' END) e,
                         json_each(json_array(json_extract(e.value,'$.models'), json_extract(e.value,'$.usage'))) g,
                         json_each(CASE WHEN g.type='array' THEN g.value ELSE '[]' END) m
                         WHERE t.leased_at>=? AND m.type='text' GROUP BY 1""", s.now(-RECENT_S)):
        put(kind_of_name(r["model"]), canonical(r["model"]), r["at"])
    for name, at in _public_api(s, s.now(-RECENT_S)).items():
        put(kind_of_name(name), name, at)
    for kind in MEDIA:
        for name, at in _media_used(s, kind).items():
            put(kind, name, site_reset.visible_time(s.db, at))
    return out


def _prices(s) -> dict:
    from server import price_catalog_view
    found = price_catalog_view.read(s.db, s.now()[:10]) or {}
    out = {}
    for kind in TEXT:
        for item in found.get(kind) or []:
            rates = item.get("short") or {}
            if rates.get("input") and rates.get("output"):
                out[item["model"]] = {"input": rates["input"], "output": rates["output"], "unit": "usd_per_mtok"}
    return out


def _known(s, kind, g, used) -> dict:
    """Public model name → {channel id: display name}. None marks a Gemini subscription probe."""
    out = {m: {} for m in _unique([*(g or {}).get("models", []), *SEED_MODELS.get(kind, ()),
                                   SMALL if kind == "claude" else None, *used], kind)}
    for name in _gemini_accounts(s) if kind == "gemini" else ():
        out.setdefault(name, {})[None] = "订阅"
    for ch in _channels(s, kind):
        for name in _unique([*ch["ids"], *ch["model_map"]] if kind in TEXT else ch["ids"], kind):
            out.setdefault(name, {})[ch["id"]] = ch["name"]
    if (cache := getattr(s.db, "mirror_models", None)) and kind in ("claude", "gpt"):
        for ch in cache.routes(kind):
            for name in _unique(ch["ids"], kind):
                out.setdefault(name, {})[ch["id"]] = ch["name"]
    return out


def view(s, admin: bool) -> dict:
    groups = {k: group(s, k) for k in KINDS}
    data = load(s)
    with site_reset.display(s.db):
        used = _last_used(s) if admin else {k: {} for k in KINDS}
    prices = _prices(s)
    mine, has = signed_in(s) if admin else set(), connected(s)
    subscribed = {KIND_OF.get(r["adapter"]) for r in s.db.all("SELECT DISTINCT host,adapter FROM adapter_usage")
                  if r["adapter"] in mine and not s.paid_account(r["host"], r["adapter"])}
    out = []
    for kind in KINDS:
        g = groups[kind] or {"models": [], "default": None, "backup": None}
        rows = []
        for name, via in _known(s, kind, g, used[kind]).items():
            state = "default" if name == g["default"] else "named" if name in g["models"] else "off"
            if not admin and state == "off":
                continue
            row = {"id": name, "state": state, "system": name == SMALL, "price": prices.get(name)}
            if admin:
                account = kind != "gemini" and kind in subscribed and kind_of_name(name) == kind
                row.update(sources=(["订阅"] if account else []) + list(dict.fromkeys(via.values())),
                           channel_ids=[cid for cid in via if cid is not None], subscription=account or None in via,
                           last_used_at=used[kind].get(name))
            rows.append(row)
        rows.sort(key=lambda r: (r["system"], ("default", "named", "off").index(r["state"])))
        out.append({"kind": kind, "label": LABELS[kind], "connected": kind in has, "models": rows, "backup": g["backup"],
                    "efforts": list(EFFORTS) if kind == "gpt" else [], "allowed_efforts": g.get("allowed_efforts") or [],
                    "default_effort": g.get("default_effort")})
    return {"version": data["version"], **({"updated_at": data["updated_at"], "updated_by": data["updated_by"]}
                                           if admin else {}), "groups": out}


def _bad(message):
    raise HTTPException(400, {"error_code": "BAD_MODEL_POLICY", "error_msg": message})


def _checked(s, kind, names, g) -> list:
    known = None
    out = []
    for raw in names:
        name = str(raw or "").strip()
        if not name:
            continue
        if not MODEL_RE.fullmatch(name) and kind in TEXT:
            _bad(f"模型名称无效：{name[:80]}")
        if kind_of_name(name) == kind:
            name = canonical(name)
        else:
            if known is None:
                known = _known(s, kind, g, _media_used(s, kind) if kind in MEDIA else {})
            if name not in known:
                _bad(f"{name[:80]} 不属于{LABELS[kind]}")
        if name not in out:
            out.append(name)
    return out


def change_effort(s, actor, version, effort):
    """The mirror's single GPT selector cannot replace a model group or edit its named efforts."""
    with s.db.conn.transaction():
        data = load(s)
        old = data["groups"]["gpt"]
        if effort not in EFFORTS:
            _bad("请从 " + " / ".join(EFFORTS) + " 中选择至少一种推理强度。")
        # Same behavior as the settings selector: keep a single fixed effort fixed.
        allowed = old["allowed_efforts"]
        choices = [effort] if len(allowed) == 1 else [e for e in EFFORTS if e in allowed or e == effort]
        _check_version(data, version)
        _save_group(s, data, actor, "gpt", old, dict(old, allowed_efforts=choices, default_effort=effort))


def change(s, actor, kind, *, version=None, default=None, named=(), backup=None, allowed_efforts=None,
           default_effort=None) -> None:
    """Replace one group. version None: the older settings page, which has no version to compare."""
    if kind not in KINDS:
        _bad("kind 只能是 " + " / ".join(KINDS))
    with s.db.conn.transaction():
        old = group(s, kind)
        data = load(s)
        _check_version(data, version)
        first = _checked(s, kind, [default], old)
        others = _checked(s, kind, named, old)
        models = others if first and first[0] in others else [*first, *others]
        spare = next(iter(_checked(s, kind, [backup], old)), None)
        if spare and spare not in models:
            _bad("请从已启用的模型中选择备用模型。")
        new = {"models": models, "default": first[0] if first else None,
               "backup": spare if not first or spare != first[0] else None}
        if kind == "gpt":
            efforts = old["allowed_efforts"] if allowed_efforts is None else [e for e in EFFORTS if e in allowed_efforts]
            effort = default_effort or old["default_effort"]
            if set(allowed_efforts or ()) - set(EFFORTS) or not efforts:
                _bad("请从 " + " / ".join(EFFORTS) + " 中选择至少一种推理强度。")
            if effort not in efforts:
                _bad("默认推理强度须在可用推理强度内")
            new.update(allowed_efforts=efforts, default_effort=effort)
        _save_group(s, data, actor, kind, old, new)


def _check_version(data, version):
    if version is not None and version != data["version"]:
        raise HTTPException(409, {"error_code": "MODEL_POLICY_CONFLICT", "error_msg": "设置已变更，请刷新后重试。",
                                  "version": data["version"]})


def _save_group(s, data, actor, kind, old, new):
    if new == old:
        return
    data["groups"][kind] = new
    data.update(version=data["version"] + 1, updated_at=s.now(), updated_by=actor)
    _store(s, data)
    _log(s, actor, kind, data["version"], old, new)
