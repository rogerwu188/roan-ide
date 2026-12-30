"""Current pool models for the signed-in reader of the reconciliation price table."""
import json
import logging

from server import (channel_budget, console_batch, dispatch_policy, gemini_prices, mirror_models,
                    model_gateway, model_policy, page_cache, price_catalog_view, source_policy, usage_costs)


def _plans(s, user, st):
    """Use the caller's project grants, independently of the ledger period and filters.
    A source's place in a plan is enough. Do not ask whether it could start another task now.
    """
    allowed = s.allowed_projects(user)
    projects = s.active_projects() if allowed is None else allowed
    _, overrides = dispatch_policy.overridden(s.db)
    for project in {p if p in overrides else None for p in projects}:
        policy = dispatch_policy.current(s.db, project)
        for kind in source_policy.TEXT:
            _, _, items = dispatch_policy.freeze(s.db, project, kind, personal=True, policy=policy)
            plan = dispatch_policy.freeze_plan(policy, kind, personal=True)
            yield kind, st.plan(dict(task_type=kind, policy_items=items, policy_plan=plan))
    # A separate site-wide model-key lane is part of the administrator's report only.
    if s._admin_role(user) and allowed is None:
        policy = dispatch_policy.current(s.db, s.DEFAULT_PROJECT)
        yield source_policy.API, st.plan(dispatch_policy.api_order(s.db, policy))


def _lanes(st, plans, source):
    # A configured zero disables a source. Being at a positive limit is temporary.
    if st.limits.get(source) == 0:
        return set()
    return {lane for lane, plan in plans if st.rank(plan, source) is not None}


def _terminals(s, user, st, plans, allowed):
    actor = s.pool_actor(user)
    caller = s.gemini_caller(user) if allowed["gemini"] else None
    rule = None
    api_closed = False
    for w in s.db.all("""SELECT id,host,adapters,features,owner_email,owner_member_id,gemini_probe
                         FROM workers WHERE status!='revoked'"""):
        host = w["host"]
        pool = s.pool_policy(host)
        if (s.site_plan.block(s.db, host) or not s.pool_allowed(pool, actor, True)
                or s.worker_token_kind(w["id"]) == "revoked"):
            continue
        adapters = s.adapters_of(w)
        slots = s.host_slots(host, adapters)
        for adapter in adapters:
            kind = model_policy.KIND_OF.get(adapter)
            if not kind or not allowed[kind] or (s.has_feature(w, "slots") and not slots[adapter]):
                continue
            if kind == "gemini":
                if (not caller or not s.gemini_enabled(w)
                        or not _lanes(st, plans, "sub:gemini")):
                    continue
                probe = json.loads(w["gemini_probe"] or "{}")
                names = probe.get("models") or [probe.get("active_model")]
            else:
                account = st.usage(host, adapter)
                if not account or account["unused"]:
                    continue
                paid = account["account_type"] in s.PAID_ACCOUNTS
                source = ("local:" if paid else "sub:") + adapter
                lanes = _lanes(st, plans, source)
                if not lanes or (not paid and account["account_type"] != "subscription"):
                    continue
                # A private terminal can be named for a task, never for the site's API.
                api_only = lanes == {source_policy.API}
                if api_only and (api_closed or pool["state"] != "public"):
                    continue
                if not paid and not api_only:
                    # GPT/Claude task subscriptions share the site's ticked models (model_policy.view).
                    names = allowed[kind]
                else:
                    # Only the terminal knows which models its own API sells.
                    station = s.openai_entry.stations.get(w["id"])
                    if not station or station.host != host or adapter not in station.adapters:
                        continue
                    names = station.adapters[adapter]
                    if names is None:
                        names = () if paid else allowed[kind]
            for name in names:
                if name and (public := model_policy.canonical(name)) in allowed[kind]:
                    yield kind, public


def _offered(s, user, st):
    # The same stored allow-list as /v1/models. group() can seed a policy on first
    # use, which must never happen while reading prices.
    policy = model_policy._load(s)
    if policy is None:
        raise ValueError("Missing model policy")
    mirror = mirror_models.current(s.db)
    if mirror and not mirror.available():
        raise ValueError("Mirror model list unavailable")
    groups = policy["groups"]
    allowed = {k: {model_policy.canonical(m) for m in groups.get(k, {}).get("models", [])
                   if model_policy.kind_of_name(m) == k} for k in model_policy.TEXT}
    if not any(allowed.values()) or s.db.plan.paused:
        return set()
    plans = list(_plans(s, user, st))
    if not plans:
        return set()
    offered = set(_terminals(s, user, st, plans, allowed))
    for kind, names in allowed.items():
        if not names:
            continue
        for ch, reason in st.routes(model_policy.ADAPTER_OF[kind]):
            if ch.get("blocked") or ch.get("daily_limit_usd") == 0 or reason in channel_budget.OVER:
                continue
            if kind == "gemini":
                # Gemini channels only answer direct requests, never a personal CLI task.
                if mirror_models.rule(s.db, source_policy.API):
                    continue
                coding = False
            else:
                source = source_policy.channel_source(ch, kind)
                lanes = _lanes(st, plans, source)
                if not lanes:
                    continue
                coding = lanes == {"coding"}
            for name in names:
                if not model_gateway.offers(ch, name, coding):
                    continue
                target = model_gateway._mapped(ch, name)
                if (target and ch["vendor"] != "azure"
                        and not model_policy.mapped_permitted(s, names, name, target)):
                    continue
                offered.add((kind, name))
    return offered


def _price_id(name):
    name = model_policy.canonical(name)
    return gemini_prices.publication_model(name) or usage_costs._public_price_name(name)


def for_user(s, user, day, used):
    """Only public IDs and existing public price fields leave here. Historical names
    affect ordering after the intersection, never eligibility or today's rates.
    """
    offered, catalog = None, {}
    try:
        with s.db.conn.reading() as conn, console_batch.scope(s.db), source_policy.scope() as st:
            offered = _offered(s, user, st)
            if offered:
                catalog = price_catalog_view._catalog(conn, day) or {}
    except (Exception, page_cache.NeedsWriter) as exc:
        # No channel configuration or private upstream names in diagnostics.
        logging.getLogger(__name__).warning("Usage %s unavailable (%s)",
                                            "models" if offered is None else "quotes", type(exc).__name__)
        if offered is None:
            return None
        # A failed quote feed cannot invalidate an already verified model list.
    result = dict(day=day, scope="pool")
    recent = {model_policy.canonical(name) for name in used}
    for kind in model_policy.TEXT:
        quotes = {}
        for item in catalog.get(kind, ()):
            key = _price_id(item["model"])
            if key not in quotes or item["as_of"] > quotes[key]["as_of"]:
                quotes[key] = item
        rows = result[kind] = []
        for name in sorted(m for k, m in offered if k == kind):
            key = _price_id(name)
            rows.append(dict(quotes.get(key, {"status": "unavailable"}), model=name, used=name in recent))
    return result
