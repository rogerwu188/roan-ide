"""Admin-managed model sources. The registry and the media engine share media_providers and its vault."""
from __future__ import annotations

import json
import re
import uuid
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from common import config, deployment
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, SecretStr, StrictBool, StringConstraints

from server import azure_channel, channel_budget, key_vault, media, source_policy

KINDS = ("claude", "gpt", "gemini", "image", "video")
TEXT = ("claude", "gpt", "gemini")
CANVAS = "amazon.nova-canvas-v1:0"
LEGACY = '{"image":{"enabled":true},"video":{"enabled":true}}'


def init(db):
    """ADD COLUMN defaults cover existing installations and future legacy media API inserts alike."""
    with db.conn.transaction():
        columns = {r[1] for r in db.conn.execute("PRAGMA table_info(media_providers)")}
        for name, spec in (
            ("vendor", "TEXT NOT NULL DEFAULT 'relay'"),
            ("region", "TEXT NOT NULL DEFAULT ''"),
            ("enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("daily_limit_usd", "REAL"),
            ("serves", f"TEXT NOT NULL DEFAULT '{LEGACY}'"),
            ("last_status", "TEXT"),
            ("total_limit_usd", "REAL"),      # channel_budget: all it may ever spend, since total_from (UTC day)
            ("total_from", "TEXT"),
            ("expires_on", "TEXT"),           # the last day it may be used
            ("price_tier", "TEXT"),           # Azure: global | datazone, what the form showed
            ("price_rate", "REAL"),           # what is charged = the official price times this
            ("deployments", "TEXT"),          # GPT interface: {our model: its name there (Azure: the deployment)}
            ("checks", "TEXT"),               # GPT interface: what the last test said of each of them
            ("wire", "TEXT"),                 # GPT interface: the format the test found (azure_channel.wire)
            ("notes", "TEXT"),                # what it was seen to do: {no_usage, no_search, answered: {want, got}}
            ("dropped", "TEXT"),              # optional fields it refused, never sent again
            ("stopped", "TEXT"),              # {reason, at}: out of use until a test passes
            ("managed_by", "TEXT"),           # the main site that sent this row: only looked at here, never changed
            ("managed_id", "TEXT"),
            ("tested", "TEXT"),               # channel_test: the latest test from the list, as the page shows it
        ):
            if name not in columns:
                db.run(f"ALTER TABLE media_providers ADD COLUMN {name} {spec}")
        if "source_held" not in {r[1] for r in db.conn.execute("PRAGMA table_info(media_jobs)")}:
            db.run("ALTER TABLE media_jobs ADD COLUMN source_held INTEGER")   # 0: waits for a place on its channel
        if "budget_usd" not in {r[1] for r in db.conn.execute("PRAGMA table_info(media_jobs)")}:
            db.run("ALTER TABLE media_jobs ADD COLUMN budget_usd TEXT")   # set aside until its real cost is known
        db.run("UPDATE media_providers SET price_rate=1.1 WHERE price_rate IS NULL AND price_tier='datazone'")
        channel_budget.recover(db)


def gateway_available() -> bool:
    from server import model_gateway
    return bool(model_gateway.FEATURE)


def _row(channel_id: str) -> dict:
    row = media._S.db.one("SELECT * FROM media_providers WHERE id=?", channel_id)
    if row is None:
        raise media.err(404, "CHANNEL_NOT_FOUND", "通道不存在。")
    return row


def settings(row: dict) -> dict:
    # Keep the original default columns authoritative for edits through either API.
    data = json.loads(row.get("serves") or LEGACY)
    out = {}
    for kind in KINDS:
        item = data.get(kind, {})
        out[kind] = {"enabled": bool(item.get("enabled")),
                     "default_model": row.get("default_" + kind, item.get("default_model")),
                     "model_map": item.get("model_map") or {}}
        if row.get("vendor") == "azure":   # GPT only; a row sent by a main site need not say so
            out[kind]["enabled"] = kind == "gpt" and bool(item.get("enabled", True))
    return out


def listed(row, kind) -> list:
    """Every model this channel names for one kind, also one that cannot be used right now."""
    if row["vendor"] == "azure":
        return list(json.loads(row.get("deployments") or "{}")) if kind == "gpt" else []
    return _supported(row["vendor"], row["protocol"], json.loads(row["models"] or "{}"))[kind]


EXECUTORS = {"claude": "claude_code", "gpt": "codex", "gemini": "gemini"}
NO_RATE = "暂无官方单价"
_RATED: set = set()


def rated(row, kind, name) -> bool:
    """Can this model's cost be told? Text: the official price list. Pictures and videos: what the channel charged."""
    db = media._S.db
    if kind not in TEXT:
        return channel_budget.media_known(db, row["id"], name) is not None
    from server import usage_costs
    mark = (id(db), getattr(db, "path", None), kind, name)
    if mark not in _RATED and usage_costs.official_rate(db.conn, media._S.now()[:10], EXECUTORS[kind], name):
        _RATED.add(mark)
    return mark in _RATED


def unrated(row, kind, names) -> list:
    """With a total limit, a model whose cost cannot be told may not use the channel."""
    return [] if row.get("total_limit_usd") is None else [n for n in names if not rated(row, kind, n)]


def deployments(row) -> dict:
    """{our model: deployment} of the lines whose last test passed."""
    failed = {c["model"] for c in json.loads(row.get("checks") or "[]") if not c["ok"]}
    return {k: v for k, v in json.loads(row.get("deployments") or "{}").items() if k not in failed}


def _reach(row, kind, item):
    """(ids, name table, why nothing is left) of one enabled kind."""
    ids, mapping = listed(row, kind), item["model_map"]
    if row["vendor"] == "azure":
        mapping = deployments(row) if kind == "gpt" else {}
        ids = list(mapping)
        if kind == "gpt" and not ids:
            return [], {}, "暂无通过测试的部署名"
    if bad := set(unrated(row, kind, [*ids, *mapping])):
        ids, mapping = [i for i in ids if i not in bad], {k: v for k, v in mapping.items() if k not in bad}
        if not ids and not mapping:
            return [], {}, NO_RATE
    return ids, mapping, None


BUDGET = ("total_limit_usd", "total_from", "expires_on")


def rate(row) -> float:
    """What this channel charges, as a multiple of the official price."""
    return row.get("price_rate") or (1.1 if row.get("price_tier") == "datazone" else 1.0)


def sold_as(row) -> str:
    """The vendor for reports: a reseller of Azure is a relay, whatever its format."""
    return "relay" if row["vendor"] == "azure" and azure_channel.wire(row)["shape"] != "azure" else row["vendor"]


def talk_only(row) -> list:
    """Our models that answered in the test but did not run the command."""
    return [c["model"] for c in json.loads(row.get("checks") or "[]") if c["ok"] and c.get("commands") is False]


def _seen(row) -> dict:
    """The channel's notes, as extra keys."""
    return {k: v for k, v in json.loads(row.get("notes") or "{}").items() if v}


def note(channel_id: str, **found) -> None:
    """Remember what the channel was just seen to do. None takes a note back."""
    db = media._S.db
    with db.conn.transaction():
        row = db.one("SELECT notes FROM media_providers WHERE id=?", channel_id)
        if row:
            old = json.loads(row["notes"] or "{}")
            new = {k: v for k, v in {**old, **found}.items() if v}
            if new != old:
                db.run("UPDATE media_providers SET notes=? WHERE id=?", json.dumps(new, ensure_ascii=False), channel_id)


def channel(row, item, kind):
    """One service of a local channel as the gateway uses it, or None without any model."""
    ids, mapping, blocked = _reach(row, kind, item)
    chosen = item["default_model"]
    if chosen not in ids and chosen not in mapping:
        chosen = ids[0] if ids else next(iter(mapping), None)
    if not chosen and not blocked:
        return None
    stopped = json.loads(row.get("stopped") or "null")
    extra = {key: row.get(key) for key in BUDGET} | {
        "blocked": f"已停用：{stopped['reason']}" if stopped else blocked, "dropped": json.loads(row.get("dropped") or "[]"),
        "price_rate": rate(row) if rate(row) != 1 else None, "wire": json.loads(row.get("wire") or "null"),
        "talk_only": talk_only(row), "managed_by": bool(row["managed_by"]) or None, **_seen(row)}
    return ({key: row[key] for key in ("id", "name", "vendor", "base_url", "region", "daily_limit_usd")}
            | {"default_model": chosen, "model_map": mapping, "ids": ids}
            | {k: v for k, v in extra.items() if v not in (None, [])})


def channels(kind: str) -> list[dict]:
    if kind not in KINDS:
        return []
    # Claude and GPT see the same list within one admission pass. Fetch only the columns
    # that decide the route, excluding the vault.
    st = source_policy.state()
    if st.channel_rows is None:
        st.channel_rows = [(row, settings(row)) for row in media._S.db.all(
            """SELECT id,name,vendor,base_url,region,daily_limit_usd,serves,protocol,models,default_image,default_video,
                      total_limit_usd,total_from,expires_on,price_tier,price_rate,deployments,checks,wire,notes,
                      stopped,dropped,managed_by
               FROM media_providers WHERE enabled=1 ORDER BY position,created_at""")]
    result = [ch for row, config in st.channel_rows if config[kind]["enabled"] and (ch := channel(row, config[kind], kind))]
    cache = getattr(media._S.db, "mirror_models", None)
    if cache:   # the channels the main site provides
        result.extend(cache.routes(kind))
    return result


def stop(channel_id: str, reason: str) -> None:
    """Azure refused the key or the deployment: no more orders until a test passes."""
    media._S.db.run("UPDATE media_providers SET stopped=?, last_status=? WHERE id=?",
                    json.dumps({"reason": reason, "at": media.utc()}, ensure_ascii=False),
                    json.dumps(_status("gpt", False, reason)), channel_id)


def drop(channel_id: str, field: str) -> None:
    """Remember an optional field this channel does not take."""
    db = media._S.db
    with db.conn.transaction():
        row = db.one("SELECT dropped FROM media_providers WHERE id=?", channel_id)
        if row and field not in (known := json.loads(row["dropped"] or "[]")):
            db.run("UPDATE media_providers SET dropped=? WHERE id=?", json.dumps([*known, field]), channel_id)


def secret(channel_id: str) -> str:
    """For server-side calls only. Never part of a channel view."""
    return media.unseal(_row(channel_id))


def _status(kind, ok, reason=""):
    return {"kind": kind, "ok": bool(ok), "reason": reason, "at": media.utc()}


rests: dict = {}   # (channel, kind) -> how often in a row it had no money or refused its key (model_gateway._rest)


def rested(channel_id: str) -> None:
    """Somebody changed or tested it: the next order may ask it at once."""
    media._S.db.run("DELETE FROM gateway_cooldown WHERE channel=?", channel_id)
    for key in tuple(rests):
        if key[0] == channel_id:
            rests.pop(key, None)


def mark(channel_id: str, kind: str, ok: bool, reason: str) -> None:
    if kind not in KINDS:
        return
    safe = ""
    if reason:
        try:
            key = secret(channel_id)
        except HTTPException:
            # A removed/unreadable channel must not expose a raw upstream error.
            return
        safe = media.scrub(str(reason).replace(key, "***"), key, limit=180)
    media._S.db.run("UPDATE media_providers SET last_status=? WHERE id=?",
                    json.dumps(_status(kind, ok, safe)), channel_id)


def media_rows(reasons=None, requested=None, *, paid=False) -> list[dict]:
    """Project enabled media kinds into the existing catalog without modifying the saved discovery list.
    paid: for a job whose money is already set aside."""
    rows = []
    for row in media.providers():
        config = settings(row)
        if not row["enabled"] or not (config["image"]["enabled"] or config["video"]["enabled"]):
            continue
        if not paid and (why := channel_budget.closed(media._S.db, row, media._S.now()[:10])):
            if reasons is not None and config[requested]["enabled"]:
                reasons.append(("MEDIA_DAILY_LIMIT", "通道已达到当天用量上限") if why == channel_budget.DAILY else
                               ("MEDIA_TOTAL_LIMIT", f"{row['name']} {why}"))
            continue
        models = json.loads(row["models"] or "{}")
        supported = _supported(row["vendor"], row["protocol"], models)
        for kind in ("image", "video"):
            if not config[kind]["enabled"]:
                models[kind] = []
                continue
            bad = set() if paid else set(unrated(row, kind, supported[kind]))
            if bad and len(bad) == len(supported[kind]) and reasons is not None and kind == requested:
                reasons.append(("MEDIA_NO_RATE", f"{row['name']} 已设置总额度，但{NO_RATE}，通道不可用"))
            ids = [i for i in supported[kind] if i not in bad]
            aliases = config[kind]["model_map"]
            config[kind]["model_map"] = {k: v for k, v in aliases.items() if v in ids}
            models[kind] = ids + [k for k in config[kind]["model_map"] if k not in ids]
        rows.append(row | {"models": json.dumps(models), "media_config": config})
    return rows


# Catalog discovery is read-only. GPT channel tests use the metered Responses checks in azure_channel.
Vendor = Literal["relay", "bedrock", "anthropic", "openai", "google", "azure"]
Kind = Literal["claude", "gpt", "gemini", "image", "video"]
GOOGLE = "https://generativelanguage.googleapis.com/v1beta/openai"   # ai.google.dev/gemini-api/docs/openai
_NOT_CHAT = re.compile(r"image|tts|audio|live|embedding|robotics|computer-use|omni", re.I)
ModelId = azure_channel.ModelId


DeploymentName = Annotated[str, StringConstraints(strip_whitespace=True, pattern=azure_channel.DEPLOYMENT)]


class Connection(BaseModel):
    vendor: Vendor | None = None
    base_url: str | None = Field(None, max_length=300)
    region: str | None = Field(None, max_length=40)
    api_key: SecretStr | None = Field(None, max_length=4096)
    # Empty sides request discovery. Only complete pairs are stored.
    deployments: dict[ModelId | Literal[""], DeploymentName | Literal[""]] | None = Field(None, max_length=50)


class Probe(Connection):
    channel_id: str | None = None
    gpt: ModelId | None = None         # the model picked for GPT in the form: its tool call is tried too


class Service(BaseModel):
    enabled: StrictBool | None = None
    default_model: ModelId | None = None
    model_map: dict[ModelId, ModelId] | None = Field(None, max_length=250)


class Change(Connection):
    name: str | None = Field(None, max_length=60)
    enabled: StrictBool | None = None
    position: int | None = Field(None, ge=0)
    daily_limit_usd: float | None = Field(None, ge=0, allow_inf_nan=False)
    total_limit_usd: float | None = Field(None, ge=0, le=1e9, allow_inf_nan=False)
    total_from: date | None = None
    expires_on: date | None = None
    price_tier: Literal["global", "datazone"] | None = None
    price_rate: float | None = Field(None, ge=0.1, le=5, allow_inf_nan=False)
    serves: dict[Kind, Service] = Field(default_factory=dict)


def bedrock_url(region: str, *, runtime: bool) -> str:
    service = "bedrock-runtime" if runtime else "bedrock"
    suffix = "amazonaws.com.cn" if region.startswith("cn-") else "amazonaws.com"
    return f"https://{service}.{region}.{suffix}"


def google_url(base: str, path: str) -> str:
    """Google's OpenAI-compatible address has its version in front (/v1beta/openai), so no /v1 is added."""
    return base.rstrip("/") + "/" + path


def _connection(body, row):
    vendor = body.vendor or row.get("vendor", "relay")
    if not row and vendor in ("relay", "openai") and body.deployments:
        vendor = "azure"   # names typed by hand: the format is found out, not read from a model list
    if row and vendor != row["vendor"]:
        raise media.err(400, "CHANNEL_VENDOR", "请另建不同类型的通道")
    region = ""
    if vendor == "bedrock":
        region = (body.region if body.region is not None else row.get("region", "")).strip()
        if not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-\d+", region):
            raise media.err(400, "CHANNEL_REGION", "请填写 AWS 区域")
    default = {"anthropic": "https://api.anthropic.com", "openai": "https://api.openai.com", "google": GOOGLE,
               "bedrock": bedrock_url(region, runtime=True)}.get(vendor, "")
    raw = body.base_url if body.base_url is not None else row.get("base_url", "")
    if vendor == "azure":
        base = azure_channel.address(raw)
        key = body.api_key.get_secret_value().strip() if body.api_key else ""
        if row and not key:
            media.require_same_origin(row["base_url"], base)
        return vendor, base, "", key
    if vendor == "bedrock" and body.base_url is None and row and raw == bedrock_url(row["region"], runtime=True):
        raw = ""
    base = media.norm_base(raw.strip() or default)
    key = body.api_key.get_secret_value().strip() if body.api_key else ""
    if row and not key:
        media.require_same_origin(row["base_url"], base)
    return vendor, base, region, key


def _text_kind(mid: str):
    # Match only returned family IDs (including namespaced IDs), never invent models for a vendor.
    if re.search(r"(?:^|[./:])claude(?:[-.\d]|$)", mid, re.I):
        return "claude"
    if re.search(r"(?:^|[./:])(?:gpt|chatgpt|codex|o[134])(?:[-.\d]|$)", mid, re.I):
        return "gpt"
    if re.search(r"(?:^|[./:])gemini[-.\d]", mid, re.I) and not _NOT_CHAT.search(mid):
        return "gemini"
    return None


def _classify(vendor, item, mid):
    if vendor == "bedrock":
        outputs = item.get("outputModalities") or []
        if not isinstance(outputs, list):
            return None
        if "IMAGE" in outputs:
            return "image"
        if "VIDEO" in outputs:
            return "video"
        return _text_kind(mid) if "TEXT" in outputs else None
    if vendor in ("anthropic", "google"):
        only = "claude" if vendor == "anthropic" else "gemini"
        return only if _text_kind(mid) == only else None
    # Prefer declared output and protocol metadata over ID hints on compatible relays.
    declared = item.get("supported_protocols")
    protocols = declared if isinstance(declared, list) else []
    if item.get("format") == "openai-images" or "openai-images" in protocols:
        return "image"
    if item.get("type") != "llm":
        category = media.classify(item)
        if category != "other":
            return category
    if item.get("type") == "media":
        return None
    kind = _text_kind(mid)
    if vendor == "openai":
        return kind if kind == "gpt" else None
    if isinstance(declared, list):
        if kind == "claude" and "anthropic-messages" not in protocols:
            return None
        # Codex speaks Responses. A Chat Completions-only catalog item is not usable.
        if kind == "gpt" and "openai-responses" not in protocols and not item.get("responses_endpoint"):
            return None
        # Gemini is asked in the Chat Completions format, on Google's own address too.
        if kind == "gemini" and "openai-completions" not in protocols:
            return None
    return kind


def _models(items, vendor, key):
    grouped = {k: [] for k in (*KINDS, "audio")}
    seen = set()
    for item in items:
        if isinstance(item, str) and vendor == "relay":
            item = {"id": item}
        if not isinstance(item, dict):
            continue
        mid = item.get("modelId" if vendor == "bedrock" else "id")
        if vendor == "google" and isinstance(mid, str):
            mid = mid.removeprefix("models/")
        if not isinstance(mid, str) or not re.fullmatch(r"[^\s<>?#]{1,200}", mid) or mid in seen or key in mid:
            continue
        if item.get("status") in ("retired", "disabled") or item.get("available") is False:
            continue
        seen.add(mid)
        kind = _classify(vendor, item, mid)
        if kind in ("image", "video") and vendor == "relay":
            # https://docs.relay.example.com/zh-CN/docs/models – a key can expose different media protocols per ID.
            protocols = item.get("supported_protocols")
            if isinstance(protocols, list):
                if deployment.TASK_PROTOCOL in protocols:
                    grouped.setdefault("async_models", []).append(mid)
                elif kind == "image" and "openai-images" in protocols:
                    grouped.setdefault("sync_images", []).append(mid)
                else:
                    continue
            elif item.get("format") == "openai-images":
                grouped.setdefault("sync_images", []).append(mid)
            elif item.get("format") == "task":
                grouped.setdefault("async_models", []).append(mid)
        if kind in grouped:
            grouped[kind].append(mid)
    return grouped


def _supported(vendor, protocol, models):
    out = {k: list(models.get(k) or []) for k in KINDS}
    if vendor == "bedrock":
        # Nova Reel requires async invocation + a customer S3 destination. We have neither here.
        out["image"] = [m for m in out["image"] if m == CANVAS]
    if protocol != "async_task":
        out["video"] = []
    return out


def _probe(base, vendor, region, key):
    out = {"ok": False, "base_url": base}
    headers = media.auth_headers(key)
    url = media.api_url(base, "models")
    if vendor == "bedrock":
        # ListFoundationModels is a control-plane operation. Store the runtime endpoint for inference.
        control = bedrock_url(region, runtime=False) if base == bedrock_url(region, runtime=True) else base
        url = control + "/foundation-models"
    elif vendor == "google":
        url = google_url(base, "models")
    elif vendor == "anthropic":
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01", "Accept": "application/json"}
    items, params, cursors = [], {}, set()
    try:
        with media.client() as client:
            while True:
                r = client.get(url, headers=headers, params=params)
                out["status"] = r.status_code
                if r.status_code != 200:
                    return out | {"error": f"HTTP {r.status_code}"}
                body = r.json()
                name = "modelSummaries" if vendor == "bedrock" else "data"
                values = body.get(name) if isinstance(body, dict) else body if vendor == "relay" else None
                if not isinstance(values, list):
                    raise ValueError()
                items.extend(values)
                if not isinstance(body, dict) or not body.get("has_more") or vendor == "bedrock":
                    break
                cursor = body.get("last_id")
                if (not isinstance(cursor, str) or not cursor or len(cursor) > 200 or cursor in cursors
                        or key in cursor or len(cursors) >= 50):
                    raise ValueError()
                cursors.add(cursor)
                params = {"after_id" if vendor == "anthropic" else "after": cursor}
            models = _models(items, vendor, key)
            protocol = {"openai": "openai_images", "anthropic": "anthropic", "bedrock": "bedrock", "google": "google"}.get(vendor)
            if vendor == "relay":
                if models["gpt"] and _chat_only(client, base, key):
                    models["chat_gpt"], models["gpt"] = models["gpt"], []
                    out["note"] = azure_channel.CHAT_ONLY
                if models.get("async_models"):
                    protocol = "async_task"
                elif models.get("sync_images") and not models["video"]:
                    protocol = "openai_images"
                else:
                    protocol = media.detect_protocol(client, base, key)
    except ValueError:
        return out | {"error": "INVALID_MODEL_LIST"}
    except httpx.HTTPError:
        return out | {"error": "CONNECTION_FAILED"}
    return out | {"ok": True, "models": models, "protocol": protocol,
                  "counts": {k: len(models[k]) for k in KINDS}, "supported": _supported(vendor, protocol, models)}


def _chat_only(client, base, key):
    """Codex needs the Responses interface. An empty request is refused for free where it exists."""
    def there(path):
        try:
            return client.post(media.api_url(base, path), headers=media.auth_headers(key), json={}).status_code not in (404, 405)
        except httpx.HTTPError:
            return None   # says nothing either way
    return there("responses") is False and there("chat/completions") is True


def discover(vendor, base, region, key):
    key = media._check_key(key)
    media.reject_embedded_key(key, base)
    media.validate_target(base)
    result = _probe(base, vendor, region, key)
    origin = media.parse_base(base)[1]
    if vendor == "relay" and not result["ok"] and base != origin:
        fallback = _probe(origin, vendor, region, key)
        if fallback["ok"]:
            return fallback | {"corrected": True}
    if vendor == "relay" and result.get("status") in (401, 403, 404, 405):
        result["need_models"] = True   # no model list, or another key header: the GPT interface asks for the names
    return result


def _today(day=None, cid=None, *, include_partial=False):
    """The rest of server usage accounting uses UTC. Don't mistake credits or tokens for dollars."""
    totals = {}
    sql = """SELECT provider_id,billing FROM media_jobs
             WHERE updated_at>=? AND phase='done' AND upstream_status=2"""
    args = [day or media.utc()[:10]]
    if cid is not None:
        sql += " AND provider_id=?"
        args.append(cid)
    for job in media._S.db.all(sql, *args):
        cid = job["provider_id"]
        usd = channel_budget.reported(job["billing"])
        usd = float(usd) if usd is not None and not include_partial else usd
        if include_partial:
            # A job reporting only credits cannot cancel other jobs' known USD charges.
            if usd is None:
                totals.setdefault(cid, None)
            else:
                totals[cid] = (totals.get(cid) or 0) + Decimal(str(usd))
        else:
            prev = totals.get(cid, 0)
            totals[cid] = None if usd is None or prev is None else prev + usd
    return totals


def spend(day, cid=None):
    """Known media charges and metered text requests share one channel budget (UTC)."""
    totals = _today(day, cid, include_partial=True)
    sql = "SELECT channel,usd,unknown FROM gateway_days WHERE day=?"
    rows = media._S.db.all(sql + " AND channel=?", day, cid) if cid else media._S.db.all(sql, day)
    for row in rows:
        cid = row["channel"]
        known = Decimal(row["usd"]) + Decimal(str(totals.get(cid) or 0))
        totals[cid] = known if known or not row["unknown"] else None
    # A request that ended without a usage report counts towards a limit at what was set aside for it.
    unseen = channel_budget.extras(media._S.db, day)
    if unseen:
        for row in media.providers():
            if row["id"] in unseen and channel_budget.limited(row):
                totals[row["id"]] = Decimal(str(totals.get(row["id"]) or 0)) + unseen[row["id"]]
    return totals


def reached(row, totals):
    limit = row.get("daily_limit_usd")
    return limit is not None and Decimal(str(totals.get(row["id"]) or 0)) >= Decimal(str(limit))


def _confirmed(day):
    totals = _today(day, include_partial=True)
    for row in media._S.db.all("""SELECT d.channel,c.usd FROM gateway_days d LEFT JOIN gateway_confirmed c
                                  USING(channel,day) WHERE d.day=?""", day):
        key = row["channel"]
        if row["usd"] is None:
            totals.setdefault(key, None)
        else:
            totals[key] = Decimal(str(totals.get(key) or 0)) + Decimal(row["usd"])
    return totals


def state(row, day):
    """(can it be used now, the words for it)."""
    if not row["enabled"]:
        return False, "已停用"
    if row.get("stopped"):
        return False, "已停用：" + json.loads(row["stopped"])["reason"]
    if why := channel_budget.closed(media._S.db, row, day):
        return False, why
    kinds = [(k, item) for k, item in settings(row).items() if item["enabled"]]
    reach = [_reach(row, k, item)[2] for k, item in kinds]
    if reach and all(reach):
        return False, reach[0]
    # One snapshot across the database read: a gateway response may change rests meanwhile.
    kinds_at_rest = {kind for cid, kind in tuple(rests) if cid == row["id"]}
    if kinds_at_rest:   # no money, or its key is refused
        resting = {r["kind"] for r in media._S.db.all(
            "SELECT kind FROM gateway_cooldown WHERE channel=? AND until>?", row["id"], media._S.now())}
        if resting & kinds_at_rest:
            return False, (json.loads(row["last_status"] or "null") or {}).get("reason", "接口故障") + "，已暂停调度"
    if any(k == "gpt" for k, _ in kinds) and (words := _commands(row)):
        return True, words if len(kinds) == 1 else "GPT " + words
    return True, "可用"


UNTRIED = "已连接，尚未测试命令执行"


def _commands(row):
    """Why a GPT channel may not be called 可用: no model of it is known to run a command. None: one does."""
    checks = json.loads(row.get("checks") or "[]")
    if any(c["ok"] and c.get("commands") for c in checks):
        return None
    if row.get("managed_by") or row["vendor"] == "azure" and not checks:
        return None   # the main site has tested it
    if row["vendor"] not in ("azure", "relay", "openai"):
        return None
    return UNTRIED if not checks else azure_channel.NO_COMMANDS if checks[0]["ok"] else checks[0]["reason"]


VENDORS = {"azure": "Azure", "bedrock": "AWS Bedrock", "anthropic": "Anthropic", "openai": "OpenAI", "google": "Google"}


def provider(row) -> str:
    """Who stands behind a channel, as people call it: TeamRelay, Azure, … "" for a relay nobody named: a mirror is shown
    this, and the address of the main site's relay is not the mirror's business."""
    host = (urlsplit(row.get("base_url") or "").hostname or "").lower()
    return "TeamRelay" if host == "relay.example.com" or host.endswith(".relay.example.com") else VENDORS.get(row.get("vendor"), "")


def managed(row):
    if row and row.get("managed_by"):
        raise media.err(403, "CHANNEL_MANAGED", "该通道由平台管理，仅可查看。")


def _view(row, totals, confirmed):
    from server import channel_test
    day = media._S.now()[:10]
    ok, text = state(row, day)
    budget = channel_budget.view(media._S.db, row, day)
    if row.get("managed_by"):   # its address and key belong to the main site
        return {"id": row["id"], "name": row["name"], "provider": provider(row),
                "managed": True, "status": text, "usable": ok} | budget
    models = json.loads(row.get("models") or "{}")
    # Only the administrator of this channel already has its address.
    label = provider(row) or urlsplit(row["base_url"]).hostname or ""
    extra = budget | {"provider": label, "status": text, "usable": ok, "managed": False, "total_from": row.get("total_from"),
                      "expires_on": row.get("expires_on")}
    if row["vendor"] == "azure":
        checks = {c["model"]: c for c in json.loads(row.get("checks") or "[]")}
        shape = azure_channel.wire(row)["shape"]
        extra |= {"price_tier": row.get("price_tier") or "global", "dropped": json.loads(row.get("dropped") or "[]"),
                  "shape": shape, "shape_text": azure_channel.SHAPES[shape],
                  "deployments": [{**checks.get(k, {}), **dict(model=k, deployment=v, ok=checks.get(k, {}).get("ok"),
                                                               reason=checks.get(k, {}).get("reason", ""))}
                                  for k, v in json.loads(row.get("deployments") or "{}").items()]}
    elif row.get("checks"):
        extra["gpt_checks"] = json.loads(row["checks"])
    if row.get("total_limit_usd") is not None:
        extra["unrated"] = {k: bad for k, item in settings(row).items() if item["enabled"] and (
            bad := unrated(row, k, listed(row, k)))}
    extra |= {"price_rate": rate(row), "check": channel_test.view(row, media._S.now())} | {k: v for k, v in _seen(row).items()}
    return {k: row[k] for k in ("id", "name", "vendor", "base_url", "region", "position", "daily_limit_usd",
                                "models_at", "protocol")} | {
        "enabled": bool(row["enabled"]), "key_set": bool(row["key_ct"]), "serves": settings(row),
        "latest": json.loads(row["last_status"] or "null"), "today_usd": totals.get(row["id"], 0),
        "today_confirmed_usd": confirmed.get(row["id"], 0),
        "limit_reached": reached(row, totals), **extra,
        "models": {k: models.get(k, []) for k in KINDS},
        "supported": _supported(row["vendor"], row["protocol"], models)}


def _discovery_fields(result):
    # Keep the complete catalog for the test result. Only return supported IDs to media_rows().
    return {"models": json.dumps(result["models"]), "models_at": media.utc(), "protocol": result["protocol"],
            "base_url": result["base_url"]}


def _update(cid, values, previous):
    # Column names are exclusively server-defined. A slow probe must not overwrite another edit.
    assignments = ", ".join(f"{k}=?" for k in values)
    if not media._S.db.run(f"UPDATE media_providers SET {assignments} WHERE id=? AND updated_at=?",
                           *values.values(), cid, previous["updated_at"]).rowcount:
        raise media.err(409, "CHANNEL_CONFLICT", "通道已变更，请刷新后重试")


def _deployments(body, row):
    """The admin's lines, or the saved ones. Our model on the left, so only GPT names can stand there."""
    from server import model_policy
    lines = body.deployments if body.deployments is not None else json.loads(row.get("deployments") or "{}")
    if other := next((m for m in lines if m and model_policy.kind_of_name(m) != "gpt"), None):
        raise media.err(400, "AZURE_MODEL", f"{other} 不是有效的 GPT 模型，请检查模型映射。")
    return lines


def _automatic(lines):
    return not lines or "" in lines or "" in lines.values()


def _book_tests(cid, w, key, lines, factor):
    """The short test answers are paid for too."""
    from server import usage_costs
    db, day = media._S.db, media._S.now()[:10]
    for model, usage in azure_channel.unbooked(w, key, lines):
        _, entry, amount = usage_costs.gateway_charge(db.conn, day, "codex", model, usage, factor)
        with db.conn.transaction():
            channel_budget.book(db, cid, day, amount, None if not entry or entry.get("price_estimated") else amount)


def _azure_fields(checks, w):
    """A passed address and key put a stopped channel back to work; a line that failed stays out by itself."""
    good, used = any(c["ok"] and c["commands"] for c in checks), [c for c in checks if c["ok"]]
    return {"wire": json.dumps(w), "base_url": azure_channel.shown(w), **_check_fields(checks), "models": json.dumps({"gpt": [c["model"] for c in checks]}),
            "models_at": media.utc(), "protocol": "azure", "stopped": None,
            "last_status": json.dumps(_status("test", good, "" if good else (used or checks)[0]["reason"]), ensure_ascii=False)}


def _check_fields(checks):
    used = [c for c in checks if c["ok"]]
    odd = next((c for c in used if c["other"]), None)
    notes = dict(no_usage=any(not c["usage"] for c in used), no_search=any(c["web_search"] is False for c in used),
                 answered=odd and dict(want=odd["model"], got=odd["answered"]))
    return {"notes": json.dumps({k: v for k, v in notes.items() if v}, ensure_ascii=False),
            "checks": json.dumps(checks, ensure_ascii=False)}


def _gpt_lines(vendor, row, models, name=None):
    """{our model: its name there} of the one model whose tool call is tried on a channel with a model list. name: the
    one picked in the form."""
    item, ids = settings(row or {"serves": "{}"})["gpt"], models.get("gpt") or []
    if vendor not in ("relay", "openai") or not (name or row and item["enabled"]):
        return {}
    mapping = item["model_map"]
    chosen = name or item["default_model"]
    if chosen not in mapping and chosen not in ids:
        chosen = next(iter(mapping), None) or (ids[0] if ids else None)
    return {chosen: mapping.get(chosen, chosen)} if chosen else {}


def _same(row, base):
    """The address typed is the one already in use, in whichever way it was written."""
    return bool(row) and azure_channel.address(row["base_url"]) == base


def _reach_out(row, base, key, lines, raw, *, reuse=False):
    """(what the address said, the format, what each model did)."""
    saved = azure_channel.wire(row) if _same(row, base) else None
    if _automatic(lines):
        from server import model_policy
        group = model_policy.group(media._S, "gpt") or {}
        link, checks = azure_channel.discover(base, raw or base, key, lines, group.get("models", []), saved)
    else:
        media.validate_target(base)
        link = azure_channel.detect(base, key, next(iter(lines.values())), saved, reuse=reuse)
        if link["ok"]:
            checks = azure_channel.check(link["wire"], key, lines, reuse=reuse, first=link["first"])
    if not link["ok"]:
        return {"ok": False, "reason": link["reason"]}, None, []
    w = link["wire"]
    return {"ok": True, "reason": "", "shape": w["shape"], "text": azure_channel.SHAPES[w["shape"]]}, w, checks


def _test_azure(body, row, base, key):
    saved = _same(row, base) and not key
    key = media._check_key(key or (media.unseal(row) if row else ""))
    media.reject_embedded_key(key, base, body.model_dump_json(exclude={"api_key"}))
    lines = _deployments(body, row)
    link, w, checks = _reach_out(row, base, key, lines, body.base_url)
    if saved and not _automatic(lines) and lines == json.loads(row["deployments"] or "{}"):
        if link["ok"]:
            fields = _azure_fields(checks, w)
        else:
            fields = {"last_status": json.dumps(_status("test", False, link["reason"]), ensure_ascii=False)}
        _update(row["id"], fields, row)
    if link["ok"] and _same(row, base):
        for check in checks:
            if model := check["model"] or check["answered"]:
                _book_tests(row["id"], w, key, {model: check["deployment"]}, rate(row))
        if saved:
            _tell_model(row["id"])
        channel_budget.notify_quietly(media._S, row["id"])
    return {"ok": link["ok"], "base_url": azure_channel.shown(w) if w else base, "connection": link, "deployments": checks} | (
        {} if link["ok"] else {"error": link["reason"]})


def _tell_model(cid):
    row = _row(cid)
    if odd := _seen(row).get("answered"):
        channel_budget.tell_model(media._S, cid, odd["want"], odd["got"])


def _test(body: Probe):
    row = _row(body.channel_id) if body.channel_id else {}
    managed(row)
    vendor, base, region, key = _connection(body, row)
    if vendor == "azure":
        return _test_azure(body, row, base, key)
    saved = row and not key and base == row["base_url"] and region == row["region"]
    key = key or (media.unseal(row) if row else "")
    result = discover(vendor, base, region, key)
    lines = _gpt_lines(vendor, row, result["models"], body.gpt) if result["ok"] else {}
    if lines:   # the list says what is there, only a tool call says that an order can work
        w = azure_channel.relay_wire(result["base_url"] or "https://api.openai.com")
        result["gpt_checks"] = azure_channel.check(w, media._check_key(key), lines)
    if saved:
        checks = result.get("gpt_checks")
        good = result["ok"] and (not checks or checks[0]["ok"] and checks[0]["commands"])
        why = result.get("error", "") or ("" if good else checks[0]["reason"])
        fields = {"last_status": json.dumps(_status("test", good, why), ensure_ascii=False)}
        if result["ok"]:
            fields.update(_discovery_fields(result), **(_check_fields(checks) if checks else {}))
        _update(row["id"], fields, row)
        if good:
            rested(row["id"])
        if checks:
            _book_tests(row["id"], w, key, lines, rate(row))
            _tell_model(row["id"])
            channel_budget.notify_quietly(media._S, row["id"])
    return result


def _services(body, row, vendor, protocol, models, changed_source):
    config = settings(row) if row else settings({"serves": "{}"})
    available = _supported(vendor, protocol, models)
    for kind, item in config.items():
        change = body.serves.get(kind)
        was_enabled = item["enabled"]
        if change:
            for k, v in change.model_dump(exclude_unset=True).items():
                if v is not None or k == "default_model":
                    item[k] = v
        if kind in TEXT and item["enabled"] and not was_enabled and not gateway_available():
            raise media.err(409, "CHANNEL_COMING_SOON", "请升级服务端以启用转发")
        ids = available[kind]
        free = kind in TEXT and vendor == "relay"      # a relay's own names: what the admin types counts
        if kind == "gpt" and item["enabled"] and not ids and models.get("chat_gpt"):
            raise media.err(400, "CHANNEL_CHAT_ONLY", azure_channel.CHAT_ONLY)
        if item["enabled"] and not ids and not (free and item["model_map"]) and (not was_enabled or changed_source):
            raise media.err(400, "CHANNEL_UNAVAILABLE", "连接测试未返回可用模型。")
        if not change and not changed_source:
            continue
        allowed = set(ids)
        mapping = item["model_map"]
        if not free and (changed_source or change.model_map is not None) and set(mapping.values()) - allowed:
            raise media.err(400, "CHANNEL_MODEL", "请选择测试返回的通道模型")
        if item["default_model"] and item["default_model"] not in allowed | mapping.keys() and (
                changed_source or "default_model" in change.model_fields_set):
            raise media.err(400, "CHANNEL_MODEL", "默认模型不在列表中")
    return {"serves": json.dumps(config), "default_image": config["image"]["default_model"],
            "default_video": config["video"]["default_model"]}


def _budget_fields(body, row):
    """Days are UTC like the ledgers. A start in the future would leave out what is spent until then."""
    out, today = {}, media._S.now()[:10]
    if "total_limit_usd" in body.model_fields_set:
        out["total_limit_usd"] = body.total_limit_usd
    if body.total_from:
        out["total_from"] = min(body.total_from.isoformat(), today)
    elif out.get("total_limit_usd") is not None and not row.get("total_from"):
        out["total_from"] = today
    if "expires_on" in body.model_fields_set:
        out["expires_on"] = body.expires_on.isoformat() if body.expires_on else None
    return out


def _save(body: Change, user, cid=None):
    row = _row(cid) if cid else {}
    managed(row)
    vendor, base, region, key = _connection(body, row)
    name = media._clean_name(body.name if body.name is not None else row.get("name"))
    if key or row and vendor == "azure":
        media.reject_embedded_key(key or media.unseal(row), name, body.model_dump_json(exclude={"api_key"}))
    values = dict(vendor=vendor, base_url=base, region=region, name=name)
    if body.enabled is not None:
        values["enabled"] = int(body.enabled)
    if "daily_limit_usd" in body.model_fields_set:
        values["daily_limit_usd"] = body.daily_limit_usd
    values.update(_budget_fields(body, row))
    if body.price_tier:
        values.update(price_tier=body.price_tier, price_rate=1.1 if body.price_tier == "datazone" else 1.0)
    if body.price_rate is not None:
        values["price_rate"] = body.price_rate
    lines, w, opened = {}, None, None
    if vendor == "azure":
        lines = _deployments(body, row)
        values["base_url"] = row["base_url"] if row else base
        if not row or key or not _same(row, base) or lines != json.loads(row["deployments"] or "{}"):
            opened = media._check_key(key or (media.unseal(row) if row else ""))
            media.reject_embedded_key(opened, base, json.dumps(lines))
            link, w, checks = _reach_out(row, base, opened, lines, body.base_url, reuse=True)
            if not link["ok"]:
                if link["reason"] == azure_channel.NOT_FOUND:
                    raise media.err(400, "AZURE_DEPLOYMENTS", link["reason"])
                raise media.err(400, "CHANNEL_TEST", "测试连接失败 · " + link["reason"])
            if _automatic(lines):
                if not checks or any(not c["model"] for c in checks):
                    raise media.err(400, "AZURE_MODEL", "请选择本站模型。")
                lines = {c["model"]: c["deployment"] for c in checks}
            values.update(_azure_fields(checks, w),
                          deployments=json.dumps(lines, ensure_ascii=False), dropped=None)
        if not row:
            body.serves.setdefault("gpt", Service(enabled=True))
        elif settings(row)["gpt"]["default_model"] not in lines and "gpt" not in body.serves:
            body.serves["gpt"] = Service(default_model=None)
        body.serves = {k: Service(**(v.model_dump(exclude_unset=True, exclude={"model_map"}))) for k, v in body.serves.items() if k == "gpt"}
    elif not row or key or base != row["base_url"] or region != row["region"]:
        result = discover(vendor, base, region, key or (media.unseal(row) if row else ""))
        if not result["ok"]:
            raise media.err(400, "CHANNEL_TEST", "测试连接失败 · " + result["error"])
        values.update(_discovery_fields(result))
        values["last_status"] = json.dumps(_status("test", True))
    models = json.loads(values.get("models", row.get("models")) or "{}")
    protocol = values.get("protocol", row.get("protocol"))
    values.update(_services(body, row, vendor, protocol, models, changed_source="models" in values))
    if vendor in ("relay", "openai") and ("models" in values or "gpt" in body.serves):
        now = {**row, **values}
        picked = _gpt_lines(vendor, now, models)
        old = {c["model"]: c["deployment"] for c in json.loads(row.get("checks") or "[]")}
        if "models" in values or picked and old != picked:   # what was found out was about something else
            values.update(checks=None, notes=None)
            opened = media._check_key(key or media.unseal(row)) if picked else None
            w = azure_channel.relay_wire(now["base_url"]) if picked else None
            if found := picked and azure_channel.tested(w, opened, picked):   # just tried in the form
                values.update(_check_fields(found))
                if not found[0]["commands"]:
                    values["last_status"] = json.dumps(_status("test", False, found[0]["reason"]), ensure_ascii=False)
                lines = picked
            else:
                w = None
    db = media._S.db
    ts = values["updated_at"] = media.utc()
    with db.conn.transaction():
        if not row:
            cid = "mp_" + uuid.uuid4().hex[:12]
        if key:
            nonce, ct = media.seal(cid, key)
            values.update(key_alg=key_vault.ALG, key_nonce=nonce, key_ct=ct, key_set_at=ts)
        if row:
            new = {**row, **values}
            if key or settings(new) != settings(row) or any(new[k] != row[k] for k in ("vendor", "base_url", "region", "deployments")):
                values["tested"] = None   # the latest test was about the settings before
            _update(cid, values, row)
            if "models" in values or "serves" in body.model_fields_set:
                rested(cid)
        else:
            position = db.one("SELECT COALESCE(MAX(position), -1) + 1 n FROM media_providers")["n"]
            values.update(id=cid, created_at=ts, created_by=user.get("name"), position=position)
            db.run(f"INSERT INTO media_providers({','.join(values)}) VALUES({','.join('?' for _ in values)})",
                   *values.values())
        if body.position is not None:
            media._reorder(cid, body.position)
        saved = _row(cid)
    if w:
        _book_tests(cid, w, opened, lines, rate(saved))
        _tell_model(cid)
    channel_budget.notify_quietly(media._S, cid)
    day = media._S.now()[:10]
    return _view(saved, spend(day), _confirmed(day))


def _pool_channel(row, day):
    """The terminal pool only needs model names and a public status, even for a locally added channel."""
    from server import mirror_models
    ok, why = state(row, day)
    status = "active" if ok else "paused" if not row["enabled"] else mirror_models.STATUS.get(why, "unavailable")
    serves = {}
    for kind, item in settings(row).items():
        if item["enabled"]:
            ids, mapping, _ = _reach(row, kind, item)
            serves[kind] = list(dict.fromkeys([*ids, *mapping]))
    return dict(id=row["id"], name=row["name"], provider=provider(row), status=status, usable=ok, serves=serves,
                managed=bool(row.get("managed_by")))


def install(s):
    from server import channel_test
    router = APIRouter(prefix="/v1/model-channels", dependencies=[Depends(s.admin_auth)])

    @router.get("")
    def list_channels(pool: bool = False):
        day = s.now()[:10]
        from server import mirror_models
        cache = mirror_models.current(s.db)
        providers = media.providers()
        local = [r for r in providers if not mirror_models.managed_id(r["id"])]
        history = {}
        if pool:
            # A mirror's own channels can be tested there. The pool and the platform's rows stay as they are.
            rows = [_pool_channel(r, day) | ({} if pool or r.get("managed_by") else {"check": channel_test.view(r, s.now())})
                    for r in local]
        else:
            totals, confirmed = spend(day), _confirmed(day)
            rows = [_view(r, totals, confirmed) for r in local]
            # A historical balance is never a provider/configuration option.
            # Managed budgets stay private, even after removal.
            known = {r["id"] for r in providers}
            spent = {cid: confirmed.get(cid) or total for cid, total in totals.items()
                     if cid not in known and (confirmed.get(cid) or total)}
            if spent:
                history["deleted_today"] = {} if any(map(mirror_models.managed_id, spent)) else {
                    "usd": float(sum(spent.values()))}
        if cache:
            rows.extend(cache.public())
        if pool and rows:
            busy = source_policy.state().channel_running()
            rows = [r | {"running": busy.get(r["id"], 0)} for r in rows]
        return {"gateway_available": gateway_available(), "today": day, "channels": rows, **history,
                **({"platform_waiting": not cache.available()} if cache else {})}

    @router.post("/test")
    def test_channel(body: Probe):
        return _test(body)

    @router.post("/{cid}/check")
    async def check_channel(cid: str):
        return await channel_test.start(s, cid)

    @router.post("", status_code=201)
    def add_channel(body: Change, user=Depends(s.admin_auth)):
        return _save(body, user)

    @router.put("/{cid}")
    def change_channel(cid: str, body: Change, user=Depends(s.admin_auth)):
        return _save(body, user, cid)

    @router.delete("/{cid}")
    def delete_channel(cid: str):
        with s.db.conn.transaction():
            managed(_row(cid))
            return media.op_delete_provider(cid)

    return router
