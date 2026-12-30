"""a task may name the model it runs on (submit_task model / reasoning_effort).

- model given, adapter not: the adapter follows from the model's prefix (claude- / gpt- / gemini-);
  a model whose adapter cannot be told, or one that contradicts an explicit adapter, is refused (no task).
- a model or effort the administrator has not ticked (model_policy) is refused: MODEL_NOT_ALLOWED, no task. It is
  never replaced by another one.
- continue_from without a model keeps the one its parent was given by name, as long as it is still ticked; otherwise
  the default applies.
- the model is stored on the task (task_model / task_effort), goes to the executor with the lease
  (requested_model / requested_effort) and is passed to the CLI there; the task-level value wins over the
  machine's default. Only workers that report FEATURE take such a task (an older worker would ignore it and
  silently run its default model).
- a task that names nothing is leased with the site's default model and effort for its executor, never a machine's
  own. Where the default was just refused by a machine's account, the backup is sent instead (if there is one).
- every lease carries the task's own range (model_policy), stored on the task as model_scope.
- GET/PUT /v1/settings/models is the older, list-only view of the same record.
"""
import json
import re
from typing import Optional

from fastapi import HTTPException

from server import model_policy
from server.dispatch_policy import DESIGN_EFFORT
from server.run_models import MODEL_RE

FEATURE = "task_model_v1"
CLAUDE_DEFAULT_KEY = "claude_default_model"
CLAUDE_COOLDOWN_SECONDS = 30 * 60
REFUSAL_REASONS = {"access": "账号无权使用该模型", "cli": "命令行不支持该模型或参数",
                   "unavailable": "模型不存在或账号不支持"}
ADAPTERS = ("claude_code", "codex", "gemini")
PREFIX = (("claude-", "claude_code"), ("gpt-", "codex"), ("gemini-", "gemini"))
EFFORT_RE = re.compile(r"[a-z][a-z0-9_-]{0,15}")
EFFORT_ADAPTERS = {"codex"}   # only Codex takes a reasoning effort on its command line
NO_EXECUTOR = "暂无支持 {model} 的可用 {label} 执行器"
UNAVAILABLE = "MODEL_UNAVAILABLE"
LABELS = {"claude_code": "Claude Code", "codex": "Codex", "gemini": "Gemini"}
ACCOUNT_LABELS = {"subscription": "订阅", "relay": "中转", "api": "官方 API"}
RULE = ("用户指定了模型就用 model 参数带上；没指定不要自己选，系统会用管理员设的默认型号。"   # i18n-skip
        "只能用管理员开放的型号，点名没开放的会被拒绝（MODEL_NOT_ALLOWED），不会换成别的。")
POLICY = "model_policy"


def init(db) -> None:
    db.run("""CREATE TABLE IF NOT EXISTS claude_model_cooldown(
              host TEXT, model TEXT, reason TEXT, until TEXT, PRIMARY KEY(host,model))""")
    db.conn.executescript(model_policy.SCHEMA)


def group(s, adapter) -> Optional[dict]:
    kind = model_policy.KIND_OF.get(adapter)      # an executor type without models of its own has no group
    return model_policy.group(s, kind) if kind else None


def default_model(s, adapter) -> Optional[str]:
    return (group(s, adapter) or {}).get("default")


def claude_default(s) -> Optional[str]:
    return default_model(s, "claude_code")


def settings(s) -> dict:
    """The older settings page: the ticked models without the CLI's background model, which has a row of its own."""
    codex = group(s, "codex")
    listed = {a: [m for m in names if m != model_policy.SMALL] for a, names in catalog(s).items()}
    return {**listed, CLAUDE_DEFAULT_KEY: claude_default(s), "codex_default_model": codex["default"],
            "codex_default_effort": codex["default_effort"]}


def infer_adapter(model: str) -> Optional[str]:
    low = model.lower()
    return next((a for p, a in PREFIX if low.startswith(p)), None)


def _bad(code: str, msg: str, **extra):
    raise HTTPException(400, {"error_code": code, "error_msg": msg, **extra})


def catalog(s) -> dict:
    """{adapter: [model, ...]}: what the administrator ticked."""
    return {a: list((group(s, a) or {}).get("models") or []) for a in ADAPTERS}


def _validate_model(m, adapter):
    if not MODEL_RE.fullmatch(m):
        _bad("BAD_MODEL", f"模型名称无效：{m[:80]}")
    if infer_adapter(m) != adapter:
        _bad("MODEL_ADAPTER_CONFLICT", f"{m} 不属于 {LABELS[adapter]}")


def save_catalog(s, data: dict, actor=None) -> dict:
    """The older page edits lists and the Claude default only. A default stays ticked, and a list that leaves out the
    background model leaves its row alone."""
    with s.db.conn.transaction():
        for a in ADAPTERS:
            chosen = (data.get(CLAUDE_DEFAULT_KEY) or "").strip() if a == "claude_code" and CLAUDE_DEFAULT_KEY in data else None
            if chosen is not None:
                _validate_model(chosen, a)
            if a not in data and chosen is None:
                continue
            g = group(s, a) or {"models": [], "default": None, "backup": None}
            models = [m for m in (str(x).strip() for x in data[a] or []) if m] if a in data else list(g["models"])
            for m in models:
                _validate_model(m, a)
            if a in data and model_policy.SMALL in g["models"]:
                models.append(model_policy.SMALL)
            default = chosen or g["default"] or next(iter(models), None)
            names = {model_policy.canonical(m) for m in (*models, default) if m}
            model_policy.change(s, actor, model_policy.KIND_OF[a], default=default, named=models,
                                backup=g["backup"] if g["backup"] in names else None)
        return settings(s)


def choices_text(s) -> str:
    cat = catalog(s)
    return "；".join(f"{LABELS[a]}: {', '.join(cat[a])}" for a in ADAPTERS if cat[a]) or "（清单为空）"


def prepare(s, body):
    """Validate model / reasoning_effort and set adapter from the model. Idempotent; no model: body unchanged."""
    model = (body.model or "").strip() or None
    effort = (body.reasoning_effort or "").strip().lower() or None
    if model is None and effort is None:
        return body
    if (body.kind or "run") != "run":
        _bad("BAD_MODEL", "model 和 reasoning_effort 仅用于执行任务（kind=run）。")
    if effort is not None and not EFFORT_RE.fullmatch(effort):
        _bad("BAD_REASONING_EFFORT", "reasoning_effort 无效，请使用 low、medium、high、xhigh 或 ultra。")
    update = {"model": model, "reasoning_effort": effort}
    if model is not None:
        if not MODEL_RE.fullmatch(model):
            _bad("BAD_MODEL", "模型名称无效。", models=catalog(s))
        derived = infer_adapter(model)
        if derived is None:
            _bad("MODEL_ADAPTER_UNKNOWN",
                 f"无法根据模型名 {model} 确定执行器类型。"
                 f"可用模型：{choices_text(s)}", models=catalog(s))
        if body.adapter and body.adapter != derived:
            _bad("MODEL_ADAPTER_CONFLICT", f"模型 {model} 属于 {derived}，与指定执行器 {body.adapter} 冲突。",
                 models=catalog(s))
        update["adapter"] = derived
        check_named(s, derived, model)
    if effort is not None and update.get("adapter", body.adapter) in (None, "codex"):
        check_effort(s, effort)
    return body.model_copy(update=update)


def check_named(s, adapter, model) -> None:
    g = group(s, adapter)
    if not g or not model_policy.permits_exactly(g, model):
        model_policy.refuse(model_policy.refusal(g, model_policy.KIND_OF[adapter], model), g)


def check_effort(s, effort) -> None:
    g = group(s, "codex")
    if effort not in g["allowed_efforts"]:
        model_policy.refuse(model_policy.effort_refusal(g, effort), g)


def for_task(s, body, parent: Optional[dict], adapter: Optional[str], submitter=None) -> dict:
    """The model columns of a new run task. A continuation with no model keeps the one its parent was given by name."""
    model, effort, by = body.model, body.reasoning_effort, submitter
    if model is None and effort is None and parent and parent.get("task_model"):
        kept = infer_adapter(parent["task_model"])
        if adapter in (None, kept) and model_policy.permits_exactly(group(s, kept), parent["task_model"]):
            model, effort = parent["task_model"], parent.get("task_effort")
            by = parent.get("model_named_by") or parent.get("submitter")
            if kept == "codex" and effort and effort not in group(s, "codex")["allowed_efforts"]:
                effort = None   # no longer open: the default effort
    if model is None and effort is not None and adapter not in EFFORT_ADAPTERS:
        _bad("BAD_REASONING_EFFORT", "仅指定 reasoning_effort 时，请同时指定 adapter=codex 或 Codex 模型。")
    if model is None and adapter in ADAPTERS and not runnable(s, {}, adapter):
        g = group(s, adapter)
        model_policy.refuse(model_policy.refusal(g, model_policy.KIND_OF[adapter]), g)
    return {"task_model": model, "task_effort": effort, "model_source": "named" if model else "default",
            "model_named_by": by if model or effort else None}


def runnable(s, t: dict, adapter: str) -> bool:
    """Whether this executor type has a model for the task: its own, or the group's default. A Gemini group this
    site has never had a model for has nothing to choose from: the machine's own setting applies there."""
    if t.get("task_model"):
        return True
    g = s.source_policy.state().models(adapter)
    return bool(g["default"]) if g else True


def withdrawn(s, t: dict) -> Optional[str]:
    """A queued task whose named model or effort was closed after it was submitted. It is not given another one."""
    model, effort = t.get("task_model"), t.get("task_effort")
    if model:
        adapter = infer_adapter(model)
        if not model_policy.permits_exactly(g := group(s, adapter), model):
            return model_policy.refusal(g, model_policy.KIND_OF[adapter], model)
    if effort and t.get("adapter") in EFFORT_ADAPTERS and effort not in (g := group(s, "codex"))["allowed_efforts"]:
        return model_policy.effort_refusal(g, effort)
    return None


def notes(s, t: dict) -> dict:
    """Notes for a submission answer (never an error)."""
    out = {}
    if t.get("task_effort") and t.get("adapter") not in EFFORT_ADAPTERS:
        out["reasoning_effort_note"] = "reasoning_effort 仅适用于 Codex，当前任务已忽略该参数。"
    return out


def _cooling(s, host, model) -> bool:
    return bool(s.source_policy.fact(
        s.db, "model_cooldown", (host, model), lambda: {(r["host"], r["model"]): True for r in s.db.all(
            "SELECT host,model FROM claude_model_cooldown WHERE until>?", s.now())},
        lambda: s.db.one("SELECT 1 FROM claude_model_cooldown WHERE host=? AND model=? AND until>?", host, model, s.now())))


def lease_fields(s, t: dict, w: dict, native=None, platform=None) -> dict:
    """Called inside the lease transaction, after the scheduler has chosen the adapter and session. platform: an API
    channel answers, so what this machine's own account refused does not matter."""
    out, adapter = {}, t["adapter"]
    g = s.source_policy.state().models(adapter)
    if t.get("task_effort") and adapter in EFFORT_ADAPTERS:
        out["requested_effort"] = t["task_effort"]
    if t.get("task_model"):
        out["requested_model"] = t["task_model"]
    if g is None:
        return out
    default = label = None
    needs = {"claude_code": FEATURE, "gemini": model_policy.FEATURE}.get(adapter)
    if not t.get("task_model") and (needs is None or s.has_feature(w, needs)):
        # An older Claude worker would fail on a refused default, an older Gemini one refuses any model but the one in
        # its own settings. Every Codex worker reads the lease's choice.
        default = g["default"]
        if adapter == "claude_code" and g["backup"] and not platform and _cooling(s, w["host"], default):
            label = s.machine_label(w["id"])
        out.update(requested_model=g["backup"] if label else default, requested_model_is_default=True)
    if adapter in EFFORT_ADAPTERS:
        effort = g["default_effort"]
        if t.get("task_type") == "design" and not t.get("task_model") and DESIGN_EFFORT in g["allowed_efforts"]:
            effort = DESIGN_EFFORT   # 出图类: what the submitter left open
        out.setdefault("requested_effort", effort)
    allowed = model_policy.scope(g, t.get("task_model"))
    out[POLICY] = {"allowed_models": allowed, "default_model": g["default"], "backup_model": g["backup"]}
    if adapter == "claude_code":
        out[POLICY]["small_model"] = model_policy.SMALL if model_policy.SMALL in allowed else None
        s.db.run("""UPDATE tasks SET claude_default_model=?, claude_fallback_label=?,
                    model_scope=?, model_violation=NULL WHERE id=?""", default, label, json.dumps(allowed), t["id"])
    else:
        s.db.run("UPDATE tasks SET model_scope=?, model_violation=NULL WHERE id=?", json.dumps(allowed), t["id"])
    if adapter in EFFORT_ADAPTERS:
        out[POLICY]["allowed_efforts"] = g["allowed_efforts"]
    return out


def note_refusal(s, t, reason):
    """Keep a host-wide cooldown. Repeated reports and skipped launches never extend it."""
    if (t.get("task_model") or not t.get("claude_default_model") or t.get("claude_fallback_label")
            or t["adapter"] != "claude_code" or reason not in REFUSAL_REASONS):
        return
    if (group(s, "claude_code") or {}).get("backup"):   # the only thing it may be retried with
        s.db.run("UPDATE tasks SET claude_fallback_label=? WHERE id=?", s.machine_label(t["worker_id"]), t["id"])
    s.db.run("DELETE FROM claude_model_cooldown WHERE until<=?", s.now())
    s.db.run("INSERT OR REPLACE INTO claude_model_cooldown(host,model,reason,until) VALUES(?,?,?,?)",
             t["worker_host"], t["claude_default_model"], reason, s.now(CLAUDE_COOLDOWN_SECONDS))


def annotate_workers(s, workers):
    failures = {r["host"]: REFUSAL_REASONS[r["reason"]] for r in s.db.all(
        "SELECT host,reason FROM claude_model_cooldown WHERE model=? AND until>?", claude_default(s), s.now())}
    for w in workers:
        if "claude_code" not in s.adapters_of(w):
            continue
        if not s.has_feature(w, FEATURE):
            w["claude_default_warning"] = "执行器版本过旧，未使用统一默认设置"
        elif w["host"] in failures:
            w["claude_default_warning"] = "Claude 默认模型不可用：" + failures[w["host"]]


def annotate_card(t):
    """Overlay lease intent on the card only. The launch and actual-model evidence stay intact."""
    model_policy.annotate(t)
    default = t.pop("claude_default_model", None)
    label = t.pop("claude_fallback_label", None)
    if t.get("status") == "queued":
        default = None
    model = t.get("task_model") or default
    card = (t.get("exec_model") or {}).get("card")
    if model and card:
        if label and card.get("requested_model") == default:
            # The only report so far is the rejected launch's init, not the local retry.
            card["actual_model"], card["text"]["actual_model"] = None, "未上报"
        card["requested_model"] = model
        card.setdefault("text", {})["requested_model"] = model + ("（默认）" if default else "")
        if t.get("task_effort") and t.get("adapter") in EFFORT_ADAPTERS:
            card["requested_effort"] = card["text"]["requested_effort"] = t["task_effort"]
        actual = card.get("actual_model")
        if actual and actual != model:
            card["model_mismatch"] = True
        if default:
            card["requested_model_is_default"] = True
            if label:
                card["fallback_note"] = f"默认模型 {model} 在 {label} 不可用，已改用备用模型 {actual or '（未上报）'}"


def worker_ok(s, t: dict, w: dict) -> bool:
    """A task with its own model goes only to a worker that passes it on (FEATURE)."""
    return not (t.get("task_model") or t.get("task_effort")) or s.has_feature(w, FEATURE)


def queue_text(t: dict) -> Optional[str]:
    model = t.get("task_model")
    if not model:
        return None
    adapter = t.get("adapter") or infer_adapter(model)
    return NO_EXECUTOR.format(label=LABELS.get(adapter, adapter), model=model)


def list_models(s) -> dict:
    """Per adapter: the models that may be used, the default, and whether an online, usable executor of that type
    could run a task with a model now (online, not revoked, not in maintenance, reports FEATURE, account not blocked)."""
    cat = catalog(s)
    seen = {a: model_policy.observed(s, a) for a in ADAPTERS}
    ready = {a: 0 for a in ADAPTERS}
    for w in s.online_executors():
        if w.get("status") == "offline" or w.get("maintenance_at") or not s.has_feature(w, FEATURE):
            continue
        for a in s.adapters_of(w):
            if a not in ready:
                continue
            if a == "gemini":
                ok = True
            else:
                row = s.db.one("SELECT * FROM adapter_usage WHERE host=? AND adapter=?", w["host"], a)
                ok = not (row and s.usage_view(row).get("blocked")) or bool(s.gateway_choice({}, w, a))
            ready[a] += 1 if ok else 0
    adapters = []
    for a in ADAPTERS:
        g = group(s, a) or {}
        adapters.append({"adapter": a, "label": LABELS[a], "models": cat[a],
                         "default_model": g.get("default"), "default_effort": g.get("default_effort"),
                         "allowed_efforts": g.get("allowed_efforts") or [],
                         "machine_defaults": seen.get(a, []), "supports_reasoning_effort": a in EFFORT_ADAPTERS,
                         "available": ready[a] > 0, "available_executors": ready[a]})
    return {"adapters": adapters, "note": RULE}


def unavailable_message(s, t: dict, worker_id: Optional[str], detail: Optional[str]) -> str:
    """大白话: which model, which machine, which account type."""
    w = s.accounting_host(worker_id) if worker_id else None
    account = None
    if w and t.get("adapter") and t["adapter"] != "gemini":
        row = s.db.one("SELECT * FROM adapter_usage WHERE host=? AND adapter=?", w["host"], t["adapter"])
        account = s.usage_view(row).get("account_type") if row else None
    kind = ACCOUNT_LABELS.get(account, "账号类型未知") if t.get("adapter") != "gemini" else "订阅"
    if s.model_gateway.selected(t):
        kind = ACCOUNT_LABELS["relay"]
    label = s.machine_label(worker_id) if worker_id else "执行机"
    text = (f"模型 {t.get('task_model') or t.get('claude_default_model') or '（未指定）'} 在 {label} 的 {LABELS.get(t.get('adapter'), t.get('adapter'))}"
            f"（{kind}账号）上不可用，请检查模型名称和账号权限。"
            + ("未改用默认模型。" if t.get("task_model") else "暂无可用的备用模型。"))
    if detail:
        text += " 执行器返回：" + str(detail)[:300]
    return text
