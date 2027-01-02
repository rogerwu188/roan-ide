"""第三方 API (image / video generation run by the scheduler itself, never by a worker).

An administrator adds one or more third-party API entries (name, base URL, key) in 接入模型订阅号. Image and video
requests (generate_image / generate_video, MCP and HTTP alike, and `ar.py media ...`) become ordinary tasks of
kind='media': they appear in the task list, the stream, get_task_status / get_task_result and the receipts,
with their project and submitter, but no worker ever leases them (every worker SQL path is kind='run') and they
take no slot. The server creates the upstream task, polls it every POLL_S seconds, downloads the results at once
(their links expire) and stores them as the task's own output files through the normal attachment storage.

Secrets: the key is write-only. It is stored encrypted with server/key_vault.py (AES-256-GCM, per-site material
file 0600 under a 0700 directory beside the database, AAD bound to this site and the provider row), never
returned by any route, never logged, never put in a task, prompt, event or receipt, and never sent to a worker.
Every upstream reason that reaches a task, an event or a response is scrubbed (key, bearer tokens, e-mail
addresses, long opaque strings) and shortened.

Protocols (an adapter layer keyed by `protocol`):
  async_task     POST /v1/router/task/create {model, task, input[, mode]} -> task_id;
                 GET /v1/router/tasks/{task_id} -> status 0 queued, 1 processing, 2 succeeded, 3 failed,
                 4 cancelled; images in results[].urls or result.data[].b64_json, videos in
                 result.content.video_url (TeamRelay, docs.relay.example.com/zh-CN/docs/media).
  openai_images  POST /v1/images/generations (OpenAI compatible, synchronous) as a fallback for other vendors;
                 images only.
  bedrock        Nova Canvas text-to-image via the Bedrock Runtime InvokeModel API.
Test connection (GET /v1/models, free) detects which one a base URL speaks; undecided means async_task.

Restart safety: the task id, the upstream task id and the phase are in media_jobs; on start the loop simply
continues with every media task that is still running.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import mimetypes
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from common import content_block
from server import attach, channel_budget, console_batch, key_vault, model_policy, project_repositories, routing, task_times
from server import member_quota, settlement_admission

SCHEMA = """
CREATE TABLE IF NOT EXISTS media_providers(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, base_url TEXT NOT NULL, protocol TEXT NOT NULL DEFAULT 'async_task',
  position INT NOT NULL DEFAULT 0, key_alg TEXT NULL, key_nonce BLOB NULL, key_ct BLOB NULL, key_set_at TEXT NULL,
  models TEXT NULL, models_at TEXT NULL, default_image TEXT NULL, default_video TEXT NULL,
  created_by TEXT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS media_jobs(
  task_id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, provider_name TEXT NOT NULL, protocol TEXT NOT NULL,
  media_type TEXT NOT NULL, model TEXT NOT NULL, upstream_task TEXT NULL, request TEXT NOT NULL,
  upstream_task_id TEXT NULL, upstream_status INT NULL, phase TEXT NOT NULL, create_deadline TEXT NOT NULL,
  next_at TEXT NOT NULL, tries INT NOT NULL DEFAULT 0, result_raw TEXT NULL, count INT NULL, seconds REAL NULL,
  billing TEXT NULL, reason TEXT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS media_jobs_due ON media_jobs(phase, next_at);
CREATE INDEX IF NOT EXISTS media_jobs_health ON media_jobs(provider_id,media_type,phase,updated_at);
"""

KIND = "media"
TYPE_LABEL = "媒体生成"
PROTOCOLS = {"async_task": "异步任务（/v1/router/task）", "openai_images": "OpenAI 兼容同步图像生成（/v1/images/generations）"}
MEDIA_RULE = "直接用 submit_task 一句话派单，自动分流生图、生视频、编程和其他任务。"   # i18n-skip: MCP tool instructions
NOT_CONFIGURED = "尚未接入第三方 API，请联系管理员添加。"
NO_MODEL = "已接入的第三方 API 不支持该类模型。"
NO_AUDIO = "已接入的第三方 API 不支持语音模型。"
FORMAT_UNSUPPORTED = "暂不支持该模型的返回格式。"
VAULT_OWNER = "media-provider"

# Timing (module level so tests can shrink them)
POLL_S = 4.0                 # upstream asks for one query every 3-5 s
CREATE_RETRY_S = 300         # creating the upstream task: retry connection failures for at most 5 minutes
CREATE_GAP_S = 10.0          # between two create attempts
FETCH_TRIES = 5              # downloading / storing a finished result
FETCH_GAP_S = 15.0
POLL_FAIL_LIMIT = 20         # consecutive 401/403/404 answers while polling end the task
TICK_S = 1.0
HTTP_TIMEOUT = 30.0
SYNC_TIMEOUT = 600.0         # openai_images is synchronous: the call itself takes the generation time
DOWNLOAD_TIMEOUT = 600.0
TRUST_ENV = True             # outgoing proxy settings from the environment (tests turn it off)
VIEW_TTL = 3600              # a reference image given as an attachment id: link lifetime handed to upstream

TYPES = ("image", "video", "audio")
TYPE_NAMES = {"image": "图像", "video": "视频", "audio": "语音"}
AUDIO_HINTS = ("tts", "speech", "whisper", "audio", "voice", "asr", "transcri", "suno", "music")
VIDEO_HINTS = ("video", "seedance", "kling", "veo", "sora", "hailuo", "minimax-h", "vidu", "runway", "pika",
               "luma", "t2v", "i2v", "wan2", "wanx", "grok-imagine-video", "pixverse", "jimeng-video")
IMAGE_HINTS = ("image", "img", "banana", "dall-e", "dalle", "flux", "imagen", "seedream", "midjourney", "mj-",
               "stable-diffusion", "sdxl", "recraft", "ideogram", "kolors", "jimeng", "t2i")
BILLING_KEYS = ("cost_usd", "amount_usd", "currency", "cost", "usage", "credits", "credit", "charge", "charged_micro", "billing", "price", "fee", "points",
                "quota", "consumed")
STATUS_WORDS = {"queued": 0, "pending": 0, "waiting": 0, "submitted": 0, "processing": 1, "running": 1,
                "in_progress": 1, "generating": 1, "succeeded": 2, "success": 2, "completed": 2, "done": 2,
                "failed": 3, "failure": 3, "error": 3, "cancelled": 4, "canceled": 4}
UPSTREAM_STATUS = {0: "排队中", 1: "运行中", 2: "已完成", 3: "失败", 4: "已取消"}
VIDEO_EXT = (".mp4", ".mov", ".webm", ".m4v", ".mkv")
SKIP_URL_KEYS = ("callback", "webhook", "cover", "thumb", "poster", "last_frame", "first_frame", "preview")

_S = None   # the server.app module, set by install()


def utc(seconds: float = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def err(status: int, code: str, msg: str) -> HTTPException:
    return HTTPException(status, {"error_code": code, "error_msg": msg})


# ---- scrubbing: nothing secret leaves through a reason

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_BEARER = re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+")
_KEYISH = re.compile(r"\b(sk|ak|pk|hk|key|tok)[-_][A-Za-z0-9_-]{6,}")
_NAMED = re.compile(r"(?i)(api[_-]?key|x-api-key|authorization|token|secret|password)(\"?\s*[:=]\s*\"?)[^\s\",}]+")
_LONG = re.compile(r"[A-Za-z0-9+/_=-]{40,}")


def scrub(text: Any, *secrets: Optional[str], limit: int = 300) -> str:
    s = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False) if text is not None else ""
    for k in secrets:
        if k and len(k) >= 4:
            s = s.replace(k, "***")
    s = _BEARER.sub("Bearer ***", s)
    s = _NAMED.sub(r"\1\2***", s)
    s = _KEYISH.sub(r"\1-***", s)
    s = _EMAIL.sub("***@***", s)
    s = _LONG.sub("***", s)
    s = re.sub(r"[\x00-\x08\x0b-\x1f]", " ", s).strip()
    return s[:limit] + ("…" if len(s) > limit else "")


def upstream_reason(r: Optional[httpx.Response], secret: Optional[str]) -> str:
    """A short, scrubbed reason from an upstream answer."""
    if r is None:
        return ""
    try:
        d = r.json()
    except ValueError:
        return scrub(r.text[:400], secret)
    return scrub(reason_of(d) or "", secret)


def reason_of(d: Any) -> str:
    if not isinstance(d, dict):
        return str(d)[:300] if d else ""
    for src in (d, d.get("data") if isinstance(d.get("data"), dict) else {}):
        e = src.get("error")
        if isinstance(e, dict):
            msg = e.get("message") or e.get("msg") or e.get("code")
            if msg:
                return str(msg)
        elif isinstance(e, str) and e:
            return e
        for k in ("fail_reason", "error_message", "message", "msg", "detail", "reason"):
            v = src.get(k)
            if isinstance(v, str) and v and v.lower() not in ("success", "ok", "task created"):
                return v
    return ""


# ---- models: which ids make images, videos or speech

def classify(item: Any) -> str:
    mid = (item.get("id") if isinstance(item, dict) else item) or ""
    if isinstance(item, dict):
        for k in ("type", "model_type", "category", "modality", "task_type", "output_modalities", "kind"):
            v = item.get(k)
            text = " ".join(map(str, v)) if isinstance(v, list) else str(v or "")
            text = text.lower()
            for t, words in (("video", ("video",)), ("image", ("image", "img")), ("audio", ("audio", "speech", "tts"))):
                if any(w in text for w in words):
                    return t
    low = str(mid).lower()
    if any(h in low for h in AUDIO_HINTS):
        return "audio"
    if any(h in low for h in VIDEO_HINTS):
        return "video"
    if any(h in low for h in IMAGE_HINTS):
        return "image"
    return "other"


def sort_models(data: Any, key: str = "") -> dict:
    items = data.get("data") if isinstance(data, dict) else data
    if not isinstance(items, list):
        items = []
    out = {"image": [], "video": [], "audio": [], "other": 0}
    for it in items:
        mid = it.get("id") if isinstance(it, dict) else it
        if not isinstance(mid, str) or not mid.strip() or len(mid) > 200 or (key and key in mid):
            continue
        kind = classify(it)
        if kind == "other":
            out["other"] += 1
        elif mid not in out[kind]:
            out[kind].append(mid)
    return out


# ---- base URL and HTTP

LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")   # plain http is allowed only here (tests, local fakes)
URL_HINT = "例如 relay.example.com 或 https://relay.example.com"


def _bad_url(msg: str) -> HTTPException:
    return err(400, "MEDIA_BAD_URL", f"{msg.rstrip('。')}（{URL_HINT}）。")


def parse_base(url: str) -> tuple[str, str]:
    """Lenient address -> (base, origin), both canonical: lower-case scheme://host[:port][/path], no trailing
    slash, no "/v1" (cut at the first /v1 segment), no doubled slashes, no query/fragment.
    "relay.example.com", "https://relay.example.com/", "https://relay.example.com/v1" -> base "https://relay.example.com";
    "https://relay.example.com/admin" -> base "https://relay.example.com/admin", origin "https://relay.example.com"."""
    raw = (url or "").strip()
    if not raw:
        raise _bad_url("请填写 API 地址")
    if any(ch.isspace() for ch in raw):
        raise _bad_url("API 地址不能包含空格。")
    if "://" not in raw:
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:(?!\d)", raw):   # "ftp:x", "mailto:x"; "host:8443" is fine
            raise _bad_url("API 地址仅支持 HTTPS。")
        raw = "https://" + raw.lstrip("/")
    try:
        p = urlsplit(raw)
        port = p.port
    except ValueError:
        raise _bad_url("API 地址无效") from None
    scheme, host = p.scheme.lower(), (p.hostname or "").lower()
    if p.username or p.password or "@" in p.netloc:
        raise _bad_url("API 地址不能包含账号或密码，请在密钥栏填写密钥。")
    if not host or ("." not in host and host not in LOCAL_HOSTS):
        raise _bad_url("API 地址缺少有效域名。")
    if scheme == "http" and host not in LOCAL_HOSTS:
        raise _bad_url("请填写以 https:// 开头的地址或域名。")
    if scheme not in ("https", "http"):
        raise _bad_url("API 地址仅支持 HTTPS。")
    netloc = (f"[{host}]" if ":" in host else host) + (
        f":{port}" if port is not None and not (scheme == "https" and port == 443) else "")
    segs = [x for x in p.path.split("/") if x]
    low = [x.lower() for x in segs]
    if "v1" in low:
        segs = segs[:low.index("v1")]
    origin = f"{scheme}://{netloc}"
    return origin + ("/" + "/".join(segs) if segs else ""), origin


def norm_base(url: str) -> str:
    return parse_base(url)[0]


def reject_embedded_key(key: str, *fields: str) -> None:
    if key and len(key) >= 4 and any(key in text for text in fields):
        raise err(400, "CHANNEL_SECRET_FIELD", "请只在密钥栏填写密钥")


def validate_target(base: str) -> None:
    """Reject local literals, alternate IP spellings, and hostnames resolving to private addresses."""
    host = urlsplit(base).hostname
    if not TRUST_ENV and host in LOCAL_HOSTS:  # the local fake upstream in isolated media tests
        return
    try:
        project_repositories.check_host(host, resolve=True)
    except HTTPException:
        raise _bad_url("请使用可解析的公网地址") from None


def require_same_origin(stored: str, target: str) -> None:
    if parse_base(stored)[1] != parse_base(target)[1]:
        raise err(400, "CHANNEL_KEY_REQUIRED", "更换站点请重新填写密钥")


def address(base: str) -> str:
    """What the admin page shows: "relay.example.com" for https, the full URL for local http."""
    return base[len("https://"):] if base.startswith("https://") else base


def api_url(base: str, path: str) -> str:
    """base (canonical, without /v1) + "/v1/" + path -- never "/v1/v1", never "//"."""
    return base.rstrip("/") + "/v1/" + "/".join(x for x in path.split("/") if x)


def client(timeout: float = HTTP_TIMEOUT) -> httpx.Client:
    return httpx.Client(timeout=timeout, follow_redirects=False, trust_env=TRUST_ENV,
                        headers={"User-Agent": "roan-agent-runtime-media/1"})


def auth_headers(key: str) -> dict:
    return {"Authorization": "Bearer " + key, "Accept": "application/json"}


def test_connection(base_url: str, key: str) -> dict:
    """GET /v1/models (free) and a free protocol probe. Never a billed request.
    An address pasted with a page path (".../admin", ".../console") is tried as given first; when that fails the
    bare domain is tried once, and a success there carries base_url=<domain> and a "note" for the page."""
    base, origin = parse_base(base_url)
    if not key:
        raise err(400, "MEDIA_KEY_REQUIRED", "请填写密钥")
    reject_embedded_key(key, base)
    validate_target(base)
    first = _probe(base, key)
    if first["ok"] or origin == base:
        return first
    second = _probe(origin, key)
    if second["ok"]:
        second["note"] = f"已改用 {address(origin)} 作为接口地址"
        return second
    first["error"] = (first.get("error") or "未连通") + f"，备用地址 {address(origin)} 连接失败"
    return first


def _probe(base: str, key: str) -> dict:
    out = {"ok": False, "base_url": base}
    try:
        with client() as c:
            r = c.get(api_url(base, "models"), headers=auth_headers(key))
            out["status"] = r.status_code
            if r.status_code != 200:
                out["error"] = (f"HTTP {r.status_code}" + (f"：{why}" if (why := upstream_reason(r, key)) else ""))
                return out
            try:
                models = sort_models(r.json(), key)
            except ValueError:
                out["error"] = "模型列表不是有效的 JSON。"
                return out
            out["protocol"] = detect_protocol(c, base, key)
    except httpx.HTTPError as e:
        out["error"] = "连接失败：" + scrub(type(e).__name__ + (f" {e}" if str(e) else ""), key, limit=160)
        return out
    out.update(ok=True, models=models, counts={k: (len(v) if isinstance(v, list) else v) for k, v in models.items()},
               protocol_label=PROTOCOLS[out["protocol"]])
    return out


def detect_protocol(c: httpx.Client, base: str, key: str) -> str:
    """async_task when the router endpoints answer as an API; openai_images when the router path is plainly
    missing (404/405 that is not a JSON API answer); otherwise (undecided) async_task."""
    try:
        r = c.get(api_url(base, "models/availability"), headers=auth_headers(key))
        if r.status_code == 200:
            return "async_task"
        r = c.get(api_url(base, "router/tasks/ar-probe-0"), headers=auth_headers(key))
    except httpx.HTTPError:
        return "async_task"
    if r.status_code in (404, 405):
        try:
            body = r.json()
        except ValueError:
            return "openai_images"
        text = json.dumps(body).lower()
        if "task" not in text:
            return "openai_images"
    return "async_task"


# ---- secrets

def _site() -> str:
    return "media-api:" + _S.project()


def seal(row_id: str, key: str) -> tuple[bytes, bytes]:
    had = bool(_S.db.one("SELECT 1 FROM media_providers WHERE key_ct IS NOT NULL AND id!=? LIMIT 1", row_id))
    try:
        return key_vault.encrypt(_S.agent_key_db_path(), _site(), VAULT_OWNER, row_id, key, create=not had)
    except key_vault.KeyVaultUnavailable:
        raise err(503, "MEDIA_KEY_STORE", "密钥存储不可用，保存失败。请联系运维。") from None


def unseal(row: dict) -> str:
    if not row.get("key_ct"):
        raise err(409, "MEDIA_KEY_MISSING", "接入未配置密钥，请联系管理员填写。")
    try:
        return key_vault.decrypt(_S.agent_key_db_path(), _site(), VAULT_OWNER, row["id"], row["key_alg"],
                                 row["key_nonce"], row["key_ct"])
    except key_vault.KeyVaultUnavailable:
        raise err(503, "MEDIA_KEY_STORE", "密钥存储不可用，读取失败。请联系管理员重新填写。") from None


# ---- providers (admin)

def provider_view(r: dict) -> dict:
    models = json.loads(r["models"]) if r.get("models") else None
    return {"id": r["id"], "name": r["name"], "base_url": r["base_url"], "address": address(r["base_url"]),
            "protocol": r["protocol"],
            "protocol_label": PROTOCOLS.get(r["protocol"], r["protocol"]), "position": r["position"],
            "key_set": bool(r.get("key_ct")), "key_set_at": r.get("key_set_at"),
            "models": models, "models_at": r.get("models_at"),
            "counts": {k: (len(v) if isinstance(v, list) else v) for k, v in (models or {}).items()} or None,
            "default_image": r.get("default_image"), "default_video": r.get("default_video"),
            "effective_image": effective_default(r, "image"), "effective_video": effective_default(r, "video"),
            "updated_at": r["updated_at"]}


@console_batch.once
def providers() -> list[dict]:
    return _S.db.all("SELECT * FROM media_providers ORDER BY position, created_at")


def effective_default(r: dict, kind: str) -> Optional[str]:
    models = (json.loads(r["models"]) if r.get("models") else {}).get(kind) or []
    chosen = r.get("default_" + kind)
    return chosen if chosen in models else (models[0] if models else None)


class ProviderIn(BaseModel):
    name: Optional[str] = Field(None, max_length=60)
    base_url: Optional[str] = Field(None, max_length=300)
    api_key: Optional[str] = Field(None, max_length=1000)
    default_image: Optional[str] = Field(None, max_length=200)
    default_video: Optional[str] = Field(None, max_length=200)
    position: Optional[int] = None
    protocol: Optional[str] = None


class TestIn(BaseModel):
    base_url: Optional[str] = Field(None, max_length=300)
    api_key: Optional[str] = Field(None, max_length=1000)
    provider_id: Optional[str] = None


def _clean_name(name: Optional[str]) -> str:
    n = re.sub(r"[\x00-\x1f<>]", "", (name or "").strip())[:60]
    if not n:
        raise err(400, "MEDIA_NAME_REQUIRED", "请填写名称")
    return n


def _check_key(key: str) -> str:
    key = (key or "").strip()
    if not key or not key.isascii() or not key.isprintable() or any(ch.isspace() for ch in key):
        raise err(400, "MEDIA_KEY_REQUIRED", "请填写密钥（不含空格）")
    return key


def _refresh_models(row_id: str, base: str, key: str, protocol: Optional[str], stamp: str) -> Optional[dict]:
    """Fetch the model list after a save (free). Failure keeps the previous list. `base` is the address as typed:
    when only its bare domain answers, the domain is what gets stored."""
    try:
        res = test_connection(base, key)
    except HTTPException:
        return None
    if res.get("ok"):
        _S.db.run("""UPDATE media_providers SET base_url=?, models=?, models_at=?, protocol=COALESCE(?, protocol)
                     WHERE id=? AND updated_at=?""", res["base_url"], json.dumps(res["models"], ensure_ascii=False), utc(),
                  protocol or res["protocol"], row_id, stamp)
    return res


def op_create_provider(body: ProviderIn, user: dict) -> dict:
    name, base, key = _clean_name(body.name), norm_base(body.base_url or ""), _check_key(body.api_key or "")
    reject_embedded_key(key, base, name, body.default_image or "", body.default_video or "")
    validate_target(base)
    pid = "mp_" + uuid.uuid4().hex[:12]
    nonce, ct = seal(pid, key)
    ts = utc()
    pos = _S.db.one("SELECT COALESCE(MAX(position), -1) + 1 n FROM media_providers")["n"]
    protocol = body.protocol if body.protocol in PROTOCOLS else "async_task"
    _S.db.run("""INSERT INTO media_providers(id, name, base_url, protocol, position, key_alg, key_nonce, key_ct,
                 key_set_at, created_by, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
              pid, name, base, protocol, pos, key_vault.ALG, nonce, ct, ts, user.get("name"), ts, ts)
    res = _refresh_models(pid, body.base_url or "", key, body.protocol if body.protocol in PROTOCOLS else None, ts)
    _apply_defaults(pid, body)
    return provider_view(_S.db.one("SELECT * FROM media_providers WHERE id=?", pid)) | (
        {"test": test_view(res)} if res else {})


def _apply_defaults(pid: str, body: ProviderIn) -> None:
    for kind in ("image", "video"):
        v = getattr(body, "default_" + kind)
        if v is not None:
            _S.db.run(f"UPDATE media_providers SET default_{kind}=? WHERE id=?", v.strip() or None, pid)


def op_update_provider(pid: str, body: ProviderIn, user: dict) -> dict:
    row = _S.db.one("SELECT * FROM media_providers WHERE id=?", pid)
    if not row:
        raise err(404, "NOT_FOUND", "接入不存在。")
    _S.model_channels.managed(row)
    ts = utc()
    if row["vendor"] != "relay":
        raise err(400, "CHANNEL_VENDOR", "请在「模型接入」中管理该通道。")
    base = norm_base(body.base_url) if body.base_url is not None else row["base_url"]
    key = _check_key(body.api_key) if (body.api_key or "").strip() else None
    name = _clean_name(body.name) if body.name is not None else row["name"]
    if body.protocol is not None and body.protocol not in PROTOCOLS:
        raise err(400, "MEDIA_BAD_PROTOCOL", "protocol: " + " | ".join(PROTOCOLS))
    if not key:
        require_same_origin(row["base_url"], base)
    reject_embedded_key(key, base, name, body.default_image or "", body.default_video or "")
    if body.base_url is not None:
        validate_target(base)
    # Never expose an old key at a new address, even between statements or on a failed write.
    with _S.db.conn.transaction():
        if not _S.db.run("""UPDATE media_providers SET name=?,base_url=?,protocol=?,updated_at=?
                            WHERE id=? AND updated_at=?""", name, base, body.protocol or row["protocol"],
                         ts, pid, row["updated_at"]).rowcount:
            raise err(409, "CHANNEL_CONFLICT", "通道已变更，请刷新后重试")
        if key:
            nonce, ct = seal(pid, key)
            _S.db.run("UPDATE media_providers SET key_alg=?, key_nonce=?, key_ct=?, key_set_at=? WHERE id=?",
                      key_vault.ALG, nonce, ct, ts, pid)
        if body.position is not None:
            _reorder(pid, body.position)
        _apply_defaults(pid, body)
    res = None
    if key or base != row["base_url"]:
        res = _refresh_models(pid, base, key or unseal(row), body.protocol, ts)
    return provider_view(_S.db.one("SELECT * FROM media_providers WHERE id=?", pid)) | (
        {"test": test_view(res)} if res else {})


def _reorder(pid: str, position: int) -> None:
    ids = [r["id"] for r in providers() if r["id"] != pid]
    ids.insert(max(0, min(position, len(ids))), pid)
    for i, x in enumerate(ids):
        _S.db.run("UPDATE media_providers SET position=? WHERE id=?", i, x)


def op_delete_provider(pid: str) -> dict:
    _S.model_channels.managed(_S.db.one("SELECT managed_by FROM media_providers WHERE id=?", pid))
    with _S.db.conn.transaction():
        if not _S.db.run("DELETE FROM media_providers WHERE id=?", pid).rowcount:
            raise err(404, "NOT_FOUND", "接入不存在。")
    _reorder("", 10 ** 6)  # compact positions (the empty id is appended at the end and matches no row)
    return {"ok": True, "deleted": pid}


def test_view(res: Optional[dict]) -> Optional[dict]:
    if res is None:
        return None
    out = {k: res[k] for k in ("ok", "base_url", "note", "status", "error", "protocol", "protocol_label", "counts")
           if k in res}
    if res.get("base_url"):
        out["address"] = address(res["base_url"])
    if res.get("ok"):
        out["image_models"], out["video_models"] = res["models"]["image"], res["models"]["video"]
        out["audio_models"] = res["models"]["audio"]
    return out


def op_test(body: TestIn) -> dict:
    row = _S.db.one("SELECT * FROM media_providers WHERE id=?", body.provider_id) if body.provider_id else None
    if body.provider_id and not row:
        raise err(404, "NOT_FOUND", "接入不存在。")
    _S.model_channels.managed(row)
    base = body.base_url or (row or {}).get("base_url") or ""
    if row and row["vendor"] != "relay":
        raise err(400, "CHANNEL_VENDOR", "请在「模型接入」中测试该通道。")
    if row and not (body.api_key or "").strip():
        require_same_origin(row["base_url"], base)
    key = (body.api_key or "").strip() or (unseal(row) if row else "")
    res = test_connection(base, _check_key(key))
    if row and not body.api_key and res.get("ok") and res["base_url"] == row["base_url"]:
        _S.db.run("UPDATE media_providers SET models=?, models_at=?, protocol=? WHERE id=? AND updated_at=?",
                  json.dumps(res["models"], ensure_ascii=False), utc(), res["protocol"], row["id"], row["updated_at"])
    return test_view(res)


# ---- what callers may use

def _ids(row: dict, kind: str) -> list:
    """What this channel answers to for one kind: its models and the names mapped to them."""
    if kind != "image" and row["protocol"] != "async_task":
        return []
    return (json.loads(row["models"]) if row.get("models") else {}).get(kind) or []


def _real(row: dict, kind: str, name: str) -> str:
    return row["media_config"][kind]["model_map"].get(name, name)


def _open(row: dict, kind: str, name: str, names) -> bool:
    """judged by the model that would really run, after this channel's own mapping."""
    return name in _ids(row, kind) and _real(row, kind, name) in names


def _unnamed(row: dict, kind: str, g: dict) -> Optional[str]:
    """The model of a request that names none on this channel: the site's default, else the backup, else none."""
    return next((m for m in (g["default"], g["backup"])
                 if m and _open(row, kind, m, (g["default"], g["backup"]))), None) if g["default"] else None


def _policy(kind: str) -> dict:
    return model_policy.group(_S, kind) or {"models": [], "default": None, "backup": None, "unset": True}


def _closed(g: dict) -> bool:
    return not g["models"] and not g.get("unset")   # unset: no channel ever had such a model


def catalog() -> dict:
    rows = _S.model_channels.media_rows()
    out = {"configured": bool(rows), "image": [], "video": [], "audio": [], "providers": []}
    groups = {kind: _policy(kind) for kind in ("image", "video")}
    for r in rows:
        models = json.loads(r["models"]) if r.get("models") else {}
        chosen = {kind: _unnamed(r, kind, groups[kind]) for kind in groups}
        out["providers"].append({"name": r["name"], "protocol": r["protocol"],
                                 "default_image": chosen["image"], "default_video": chosen["video"]})
        for kind, g in groups.items():
            out[kind] += [{"model": m, "provider": r["name"], "default": m == g["default"]}
                          for m in _ids(r, kind) if _open(r, kind, m, g["models"])]
        if r["protocol"] != "openai_images":
            out["audio"] += [{"model": m, "provider": r["name"]} for m in models.get("audio") or []]
    for kind, g in groups.items():
        out["default_" + kind] = next((p["default_" + kind] for p in out["providers"] if p["default_" + kind]), None)
        if _closed(g):
            out.setdefault("closed", []).append(model_policy.refusal(g, kind))
    if not rows:
        out["message"] = NOT_CONFIGURED
    elif not out["audio"]:
        out["audio_message"] = NO_AUDIO
    return out


def op_models(user: Optional[dict] = None) -> dict:
    c = catalog()
    return {"configured": c["configured"], "image_models": c["image"], "video_models": c["video"],
            "default_image": c["default_image"], "default_video": c["default_video"],
            "providers": [p["name"] for p in c["providers"]],
            **({"message": c["message"]} if "message" in c else {}),
            **({"closed": c["closed"]} if "closed" in c else {}),
            "audio": c.get("audio_message") or "暂不支持语音生成。",
            "note": "这里只列管理员开放的型号；没点名用默认（default 为 true 的），点名没开放的会被拒绝，不会换成别的。生图、生视频由后台直接调第三方 API，不占执行机；密钥只在服务端。"}   # i18n-skip


def _selected(row: dict, kind: str, requested: str) -> tuple[dict, str]:
    actual = row["media_config"][kind]["model_map"].get(requested, requested)
    if kind == "image" and actual in json.loads(row["models"]).get("sync_images", []):
        row = row | {"protocol": "openai_images"}
    return row, actual


def in_order(kind, rows, policy=None):
    """The media channels as 派单策略 ranks them for this project; full ones last, off ones left out."""
    return _S.source_policy.media_order(policy or _S.dispatch.for_order(_S.db), kind, rows)


def offering(rows, kind, g, named=None):
    """[(model, the channels that can provide it)]: the model named, else the site's default and then its backup.
    A channel that has neither is passed over; it is never asked for another model."""
    if named:
        return [(named, [r for r in rows if _open(r, kind, named, g["models"])])]
    wanted = dict.fromkeys(m for m in (g["default"], g["backup"]) if m) if g["default"] else ()
    return [(m, [r for r in rows if _open(r, kind, m, (g["default"], g["backup"]))]) for m in wanted]


def _media_candidates(kind, rows, policy):
    ordered, _ = in_order(kind, rows, policy)
    # A named model may exist only on a channel excluded from this project's plan.
    return ordered if ordered or _S.mirror_models.is_mirror(_S.db) else rows


def pick(kind: str, model: Optional[str], policy=None) -> tuple[dict, str]:
    g = _policy(kind)
    if _closed(g):
        model_policy.refuse(model_policy.refusal(g, kind), g)
    rows = _S.model_channels.media_rows()
    if not rows:
        raise err(409, "MEDIA_NOT_CONFIGURED", NOT_CONFIGURED)
    usable = [r for r in rows if kind == "image" or r["protocol"] == "async_task"]

    if model:
        model = model.strip()
        rows_with = offering(usable, kind, g, model)[0][1]
        for r in _media_candidates(kind, rows_with, policy):
            return _selected(r, kind, model)
        other = [k for r in rows for k in TYPES
                 if k != kind and model in ((json.loads(r["models"]) if r.get("models") else {}).get(k) or [])]
        if other:
            raise err(400, "MEDIA_MODEL_KIND", f"模型 {model} 属于{TYPE_NAMES[other[0]]}模型，不支持生成{TYPE_NAMES[kind]}。")
        if g["models"] and model not in g["models"]:
            model_policy.refuse(model_policy.refusal(g, kind, model), g)
        avail = list(dict.fromkeys(m for r in usable for m in _ids(r, kind) if _open(r, kind, m, g["models"])))
        if not avail:
            raise err(404, "MEDIA_NO_MODEL", NO_MODEL)
        raise err(400, "MEDIA_MODEL_UNKNOWN", f"第三方 API 不支持模型 {model}。可用模型：" + "、".join(avail[:20]))
    if g["models"] and not g["default"]:
        model_policy.refuse(model_policy.refusal(g, kind), g)
    for m, rows_with in offering(usable, kind, g):
        for r in _media_candidates(kind, rows_with, policy):
            return _selected(r, kind, m)
    raise err(404, "MEDIA_NO_MODEL", NO_MODEL if not g["default"] or not usable else
              _S.source_policy.no_source([g["default"], g["backup"]]))


class ImageIn(BaseModel):
    prompt: str = Field(..., max_length=20000)
    model: Optional[str] = Field(None, max_length=200)
    images: Optional[list[str]] = Field(None, max_length=attach.MAX_IMAGES)
    aspect_ratio: Optional[str] = Field(None, max_length=20)
    resolution: Optional[str] = Field(None, max_length=20)
    project: Optional[str] = Field(None, max_length=100)
    title: Optional[str] = Field(None, max_length=200)
    submitter: Optional[str] = Field(None, max_length=40)
    client_app: Optional[str] = Field(None, max_length=40)
    source: Optional[str] = None


class VideoIn(ImageIn):
    duration: Optional[int] = Field(None, ge=1, le=120)
    generate_audio: Optional[bool] = None


class SpeechIn(BaseModel):
    text: Optional[str] = None
    model: Optional[str] = None


def op_speech(user: Optional[dict] = None) -> dict:
    if getattr(_S.db, "quota_enabled", False):
        with _S.db.conn.transaction():
            _S.require_settlement_balance(_S.db)
            _S.member_quota.require(_S.db, _S.member_instance(_S.pool_actor(user)), tokens=False)
    if not _S.model_channels.media_rows():
        raise err(409, "MEDIA_NOT_CONFIGURED", NOT_CONFIGURED)
    if not catalog()["audio"]:
        raise err(404, "MEDIA_NO_AUDIO", NO_AUDIO)
    raise err(501, "MEDIA_AUDIO_UNSUPPORTED", "暂不支持语音生成。")


def _ref_images(images: Optional[list[str]], user: Optional[dict]) -> list[dict]:
    """Each reference: a public http(s) address, or an uploaded attachment id (the caller must be able to see it)."""
    refs = []
    for raw in images or []:
        v = (raw or "").strip()
        if re.fullmatch(r"a_[0-9a-f]{16}", v):
            a = _S.db.one("SELECT * FROM attachments WHERE id=? AND role!='ide'", v)
            if not a or a["status"] != "ready" or (a["expires_at"] or "") <= _S.now():
                raise err(400, "MEDIA_BAD_IMAGE", f"附件 {v} 不存在、未上传完成或已过期")
            if _S.db.one("SELECT 1 FROM task_append_files WHERE draft_id=?", a["task_id"]):
                raise err(403, "PRIVATE_ATTACHMENT", "追加附件仅用于原追加")
            if _S.task_deletion.deleted(_S.db, a["task_id"]):
                _S.task_deletion.gone()
            if _S.db.one("SELECT 1 FROM tasks WHERE id=?", a["task_id"]):
                _S.get_task(a["task_id"])   # another project's file does not exist for this caller
            elif _S.protected_input(a["created_by"]) and a["created_by"] != _S.input_owner(user):
                raise err(403, "PRIVATE_ATTACHMENT", f"仅可使用本人上传的附件，附件 {v} 不符合要求。")
            refs.append({"attachment": v})
        elif re.fullmatch(r"https?://\S{4,2000}", v):
            p = urlsplit(v)
            if not p.hostname or p.username or p.password:
                raise err(400, "MEDIA_BAD_IMAGE", "参考图地址无效，地址不能包含账号。")
            refs.append({"url": v})
        else:
            raise err(400, "MEDIA_BAD_IMAGE", "请提供参考图的公网 HTTP(S) 地址或附件 ID（以 a_ 开头）。")
    return refs


def install_kind_guard(db):
    """Upgrade the immutability trigger atomically. Inbox tickets never change kind."""
    with db.conn.transaction():
        old = db.one("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='tasks_kind_fixed'")
        if old and "route_fallback" in old["sql"]:
            return
        db.run("DROP TRIGGER IF EXISTS tasks_kind_fixed")
        db.run("""CREATE TRIGGER tasks_kind_fixed BEFORE UPDATE OF kind ON tasks
            WHEN NEW.kind IS NOT OLD.kind AND NOT (
                OLD.kind='media' AND NEW.kind='run' AND OLD.task_type IS 'design'
                AND OLD.route_fallback IS 'codex' AND NEW.status='queued' AND OLD.status='running'
                AND NEW.worker_id IS NULL AND NEW.id=OLD.id AND NEW.repo IS NULL AND NEW.push IS NULL
                AND EXISTS (SELECT 1 FROM media_jobs WHERE task_id=OLD.id AND media_type='image'
                            AND phase='done' AND reason IS NOT NULL))
            BEGIN SELECT RAISE(ABORT, 'TASK_KIND_FIXED'); END""")


# Orders from the shared task entry. Explicit /media methods retain their
# model validation and original retry contract.
VIDEO_ACCEPT_S = 4.0
FAILURE_WINDOW_S = 60
WAIT_PLACE_S = 2.0   # how often a job that waits for a full channel asks again


def options(text: str, kind: str) -> dict:
    """Keep the original prompt, and expose explicit sizes to protocol adapters."""
    out = {}
    if size := re.search(r"(?<!\d)(\d{3,5})\s*[xX×*]\s*(\d{3,5})(?!\d)", text):
        w, h = map(int, size.groups())
        if w and h:
            out["resolution"] = f"{w}x{h}"
            d = math.gcd(w, h)
            out["aspect_ratio"] = f"{w // d}:{h // d}"
    elif res := re.search(r"(?<!\d)([1248]\s*k|(?:360|480|720|1080|1440|2160)\s*p)(?![a-z0-9])", text, re.I):
        out["resolution"] = res[1].replace(" ", "").lower().replace("k", "K")
    if ratio := re.search(r"(?<![\d:])(\d{1,2})\s*[:：/]\s*(\d{1,2})(?![:\d])", text):
        if int(ratio[1]) and int(ratio[2]):
            out["aspect_ratio"] = f"{ratio[1]}:{ratio[2]}"
    elif "aspect_ratio" not in out:
        for pattern, value in [(r"竖屏|竖版|\bvertical\b", "9:16"), (r"横屏|横版|\blandscape mode\b", "16:9"),
                               (r"正方形|方图|\bsquare\b", "1:1")]:
            if re.search(pattern, text, re.I):
                out["aspect_ratio"] = value
                break
    if kind == "video" and (duration := re.search(r"(?<![\d.])(\d{1,3})\s*[- ]?\s*(?:秒|s(?:ec(?:ond)?s?)?\b)", text, re.I)):
        if 1 <= int(duration[1]) <= 120:
            out["duration"] = int(duration[1])
    return out


def _unhealthy(pid, kind):
    # Short circuit a pair of consecutive failures, independently per modality.
    recent = _S.db.all("""SELECT reason FROM media_jobs WHERE provider_id=? AND media_type=?
                          AND phase='done' AND updated_at>=? AND reason IS NOT '任务已结束（取消）'
                          ORDER BY updated_at DESC, rowid DESC LIMIT 2""", pid, kind, utc(-FAILURE_WINDOW_S))
    return len(recent) == 2 and all(row["reason"] for row in recent)


def plan(route, prompt, title, attachment_ids, staged=(), policy=None):
    """Use only the caller's selected inputs. No signed URL or upstream call inside admission."""
    kind = route.media_type
    files = []
    if attachment_ids:
        files = _S.db.all("""SELECT a.id,a.name,a.mime FROM json_each(?) i
                             JOIN attachments a ON a.id=i.value ORDER BY i.key""", json.dumps(attachment_ids))
    # Output references have been validated and copied, but refs.bind inserts
    # their rows only after this task exists.
    files.extend(staged)
    refs = [{"attachment": a["id"]} for a in files if _S.is_picture(a)]
    if len(refs) != len(attachment_ids) + len(staged):
        raise err(409, "MEDIA_INPUT_UNSUPPORTED", "媒体通道只支持图片附件")
    g = _policy(kind)
    if g["models"] and not g["default"] or _closed(g):
        model_policy.refuse(model_policy.refusal(g, kind), g)
    reasons = []
    channels = _S.model_channels.media_rows(reasons, kind)
    for name, having in offering(channels, kind, g):
        rows, codex = in_order(kind, having, policy)
        for row in rows:
            if row["source_full"] and route.fallback == "codex" and codex != "off":
                reasons.append(("MEDIA_SOURCE_FULL", f"{row['name']} 已达并发上限"))
                continue   # the GPT subscription is the next source; with none, wait for this channel below
            provider, model = _selected(row, kind, name)
            if not provider["key_ct"]:
                reasons.append(("MEDIA_NOT_CONFIGURED", "通道未配置密钥"))
            elif kind == "video" and provider["protocol"] != "async_task":
                reasons.append(("MEDIA_PROTOCOL_UNSUPPORTED", "通道不支持视频生成"))
            elif refs and provider["protocol"] != "async_task":
                reasons.append(("MEDIA_PROTOCOL_UNSUPPORTED", "通道不支持参考图"))
            elif _unhealthy(provider["id"], kind):
                reasons.append(("MEDIA_UNHEALTHY", "通道连续失败，已暂时停用"))
            else:
                req = {"prompt": prompt, "images": refs, **options(prompt + "\n" + (title or ""), kind)}
                return provider, model, req
        if any(row["source_full"] for row in rows):
            break   # a place in a channel that has the default comes free: the backup is for when none can provide it
    if channels and not reasons and g["default"]:
        reasons.append(("MEDIA_NO_MODEL", _S.source_policy.no_source([g["default"], g["backup"]])))
    code, msg = reasons[0] if reasons else ("MEDIA_NOT_CONFIGURED", "暂无已启用的" + TYPE_NAMES[kind] + "通道")
    raise err(409, code, msg)


@dataclass(frozen=True)
class Admission:
    kind: str
    status: str
    execution: str
    reason: str
    fallback: Optional[str] = None
    plan: Optional[tuple] = None
    error: Optional[dict] = None


def admit(route, choice, reason, adapter, prompt, title, ids, staged=(), policy=None):
    """Decide the durable state before either a new order or a ticket conversion is inserted."""
    if route.engine != "media":
        execution = adapter + " 工位" if choice and adapter else routing.ENGINES[route.engine]
        return Admission("run", "queued", execution, choice or reason)
    try:
        selected = plan(route, prompt, title, ids, staged, policy)
    except HTTPException as exc:
        error = exc.detail
        if route.fallback != "none" and not (route.media_type == "image" and in_order("image", [], policy)[1] == "off"):
            execution = routing.FALLBACKS[route.fallback]
            return Admission("run", "queued", execution, error["error_msg"] + "，转 " + execution)
        return Admission(KIND, "running", "媒体通道不可用", error["error_msg"], route.fallback, error=error)
    execution = machine_label(selected[0]["name"]) + "（按量计费）"
    return Admission(KIND, "running", execution, reason, route.fallback, plan=selected)


def start_order(tid, route, admission, source, project):
    """In the same transaction as the original task, with all ownership checks complete."""
    s, ts = _S, _S.now()
    s.db.run("UPDATE tasks SET started_at=? WHERE id=?", ts, tid)
    task = s.db.one("SELECT * FROM tasks WHERE id=?", tid)
    event = dict(source=source, project=project, kind=KIND, media_type=route.media_type)
    if error := admission.error:
        s.receipts.write(s.db, task, ts, "accepted", {"queue_position": 0, "expect": "暂无可用通道"})
        s.db.event(tid, "queued", event)
        finish(tid, False, error["error_code"], error["error_msg"])
        return
    _enqueue(task, event, *admission.plan, ts)


def _enqueue(task, event, provider, model, req, ts, named=None):
    """Persist both explicit and auto-routed jobs with the same receipts. named: the model the caller asked for."""
    s, tid, kind = _S, task["id"], event["media_type"]
    g = _policy(kind)
    s.db.run("UPDATE tasks SET model_source=?, model_named_by=?, model_scope=? WHERE id=?",
             "named" if named else "default", task["submitter"] if named else None,
             json.dumps([model] if named else [m for m in (g["default"], g["backup"]) if m], ensure_ascii=False), tid)
    name = provider["name"]
    machine = machine_label(name)
    deadline = VIDEO_ACCEPT_S if task["route_fallback"] == "none" else CREATE_RETRY_S
    s.db.run("""INSERT INTO media_jobs(task_id,provider_id,provider_name,protocol,media_type,model,
                request,phase,create_deadline,next_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'create',?,?,?,?)""",
             tid, provider["id"], name, provider["protocol"], kind, model,
             json.dumps(req, ensure_ascii=False), utc(deadline), utc(), ts, ts)
    # Counted in this transaction, before this job itself is: two orders cannot take a channel's last place.
    s.db.run("UPDATE media_jobs SET source_held=0 WHERE task_id=?", tid)
    held = s.source_policy.media_claim(s.dispatch.for_order(s.db, s.task_project(task)), kind, tid, provider,
                                       serving=next((having for _, having in offering(s.model_channels.media_rows(), kind, g, named)
                                                     if any(r["id"] == provider["id"] for r in having)), None))
    s.db.run("UPDATE media_jobs SET source_held=? WHERE task_id=?", int(held), tid)
    s.db.event(tid, "queued", event | dict(provider=name, model=model))
    s.receipts.write(s.db, task, ts, "accepted", {"queue_position": 0, "expect": machine})
    s.receipts.write(s.db, task, ts, "started", dict(worker_id=None, worker_label=machine,
                                                     adapter=None, started_at=ts, run_mode=TYPE_LABEL))
    s.db.conn.after_commit(wake)


def _next_provider(job, task, allowed, code):
    """No second paid submission on an ambiguous timeout, a blocked prompt or an accepted job.
    Advance once through the allowlist captured at admission, under the same write lock as finish().
    """
    if job["phase"] != "create" or code not in {
            "MEDIA_CREATE_FAILED", "MEDIA_DISABLED", "MEDIA_DAILY_LIMIT", "MEDIA_TOTAL_LIMIT",
            "MEDIA_PROVIDER_REMOVED", "MEDIA_PROTOCOL_UNSUPPORTED", "MEDIA_CONNECT_FAILED"}:
        return False
    s, tid, kind = _S, job["task_id"], job["media_type"]
    st = s.source_policy.State()
    remaining = [x for x in allowed if x != f"ch:{job['provider_id']}:{kind}"]
    candidates = {s.source_policy.channel_source(r, kind): r for r in s.model_channels.media_rows()}
    refs = json.loads(job["request"]).get("images")
    scope = json.loads(task["model_scope"] or "[]")
    for source in remaining:
        if source == "sub:codex" and job["route_fallback"] == "codex":
            return False
        row = candidates.get(source)
        if not row or st.capped(source) or not row["key_ct"] or _unhealthy(row["id"], kind):
            continue
        for name in scope:
            if not _open(row, kind, name, scope):
                continue
            provider, model = _selected(row, kind, name)
            if (refs or kind == "video") and provider["protocol"] != "async_task":
                continue
            s.model_channels.mark(job["provider_id"], kind, False, code)
            _set(tid, provider_id=row["id"], provider_name=row["name"], protocol=provider["protocol"],
                 model=model, budget_usd=None, source_held=1, tries=0, next_at=utc(), reason=None)
            s.db.run("""UPDATE tasks SET policy_plan=?,source_id=?,source_name=?,source_why=?,execution_route=?
                        WHERE id=?""", json.dumps(dict(media_sources=remaining)), source,
                     s.source_policy.name_of(source, row), s.source_policy.BY_PLATFORM, machine_label(row["name"]), tid)
            s.db.run("UPDATE source_leases SET source=? WHERE task_id=? AND lease IS NULL", source, tid)
            return True
    return False


def _fallback(tid, code, msg, ts):
    """A single guarded transition. Cancellation, a previous handoff or success always wins."""
    s = _S
    job = _job(tid)
    if not job or job["phase"] not in ("create", "poll") or not _task_running(tid):
        return False
    if job["route_fallback"] != "codex":
        return False
    if not s.mirror_models.document(s.db) and s.mirror_models.is_mirror(s.db):
        policy = s.dispatch.for_order(s.db, s.task_project(s.get_task(tid)))
        if in_order("image", [], policy)[1] == "off":
            return False
    reason = f"{job['provider_name']} · {msg[:180]}，转 Codex 工位"
    _set(tid, phase="done", reason=msg[:300])
    s.db.run("""UPDATE tasks SET kind='run',status='queued',started_at=NULL,queued_at=?,execution_route=?,route_reason=?,
                source_id=NULL,source_name=NULL,source_why=NULL
                WHERE id=? AND kind='media' AND status='running'""", ts, routing.FALLBACKS["codex"], reason, tid)
    s.db.event(tid, "queued", dict(via="media", reason=code, message=reason))
    task = s.db.one("SELECT * FROM tasks WHERE id=?", tid)
    s.receipts.write(s.db, task, ts, "retry", dict(reason=code, attempt=0, message=reason,
                                                   from_worker=job["provider_name"], to_worker="Codex 工位"))
    s.model_channels.mark(job["provider_id"], job["media_type"], False, msg)
    return True


def op_generate(kind: str, body: ImageIn, user: Optional[dict]) -> dict:
    """Create a media task (kind='media', running at once) and its job. Returns immediately."""
    s = _S
    s.entry_access.task_request(body.model)
    if kind not in ("image", "video"):
        raise err(400, "MEDIA_BAD_KIND", "image | video")
    if not (body.prompt or "").strip():
        raise HTTPException(400, {"error_code": "EMPTY_PROMPT"})
    user = user or {}
    source = body.source if body.source in s.SOURCES and body.source != "admin" else "api"
    tin = s.TaskIn(prompt=body.prompt, title=body.title, project=body.project, source=source,
                   submitter=body.submitter, client_app=body.client_app, created_by=source)
    if user.get("via") == "worker":
        # a task running on an enrolled machine (ar.py media ...): sent as the worker, like its tickets
        tin = tin.model_copy(update={"submitter": user["name"], "source": "cli", "client": "cli", "client_app": None,
                                     "created_by": s.worker_owner(user)})
    else:
        tin = s.as_client(user, tin)
    prepared = s.with_project(user, tin)
    project = prepared.project or s.DEFAULT_PROJECT
    if prepared.project:
        s.project_open(prepared.project)
    category, _ = s.dispatch.classify(task_type=routing.media_category(kind))
    req = {"prompt": body.prompt}
    for k in ("aspect_ratio", "resolution", "duration", "generate_audio"):
        v = getattr(body, k, None)
        if v is not None:
            req[k] = v.strip() if isinstance(v, str) else v
    src = prepared.source if prepared.source in s.SOURCES else "api"
    submitter = (prepared.web_user or s.ADMIN_SUBMITTER) if src == "admin" else \
        ((prepared.submitter or "").strip()[:40] or (prepared.created_by or "").strip()[:40] or src)
    client_kind, client_app = s.client_of(src, prepared.client, prepared.client_app)
    if user.get("via") == "session":
        client_app = "后台网页"
    actor = s.pool_actor(user)
    member_id = s.member_instance(actor) if actor and actor != s.ADMIN_KEY_ID else None
    tid = "t_" + uuid.uuid4().hex[:16]
    head = re.sub(r"\s+", " ", body.prompt).strip()
    kind_text = TYPE_NAMES[kind]
    title = (body.title or "").strip()[:200] or f"媒体生成 · {kind_text}：{head[:60]}"
    ts = s.now()
    with s.db.conn.transaction():
        provider, model = pick(kind, body.model, s.dispatch.for_order(s.db, project))
        req["images"] = _ref_images(body.images, user)
        s.require_settlement_balance(s.db)
        s.member_quota.require(s.db, member_id, tokens=False)
        s.db.run("""INSERT INTO tasks(id, title, prompt, priority, status, attempt, max_attempts, created_by, created_at,
                    started_at, adapter_auto, kind, source, submitter, client, client_app, submitter_email,
                    submitter_member_id, client_key_id, project, project_from)
                    VALUES(?,?,?,5,'running',0,1,?,?,?,0,?,?,?,?,?,?,?,?,?,?)""",
                 tid, title, body.prompt, prepared.created_by or src, ts, ts, KIND, src, submitter, client_kind,
                 client_app, actor if actor != s.ADMIN_KEY_ID else None, member_id,
                 user["client_id"] if user.get("via") == "client" else None, prepared.project, prepared.project_from)
        s.safety_policy.bind(s.db, user, tid)
        machine = machine_label(provider["name"])
        s.db.run("""UPDATE tasks SET task_type=?,task_type_from='given',execution_route=?,route_reason=?
                    WHERE id=?""", category, machine + "（按量计费）", "提交人指定媒体接口", tid)
        task = s.db.one("SELECT * FROM tasks WHERE id=?", tid)
        _enqueue(task, dict(source=src, kind=KIND, project=project, media_type=kind), provider, model, req, ts, body.model)
    s.entry_access.submitted(task, body.model or model)
    return {"id": tid, "task_id": tid, "status": "running", "kind": KIND, "type_label": TYPE_LABEL,
            "project": project, "display_name": s.project_display(project), "submitter": submitter,
            "provider": provider["name"], "machine": machine, "worker_label": machine, "model": model,
            "media_type": kind, "created": True, "task_type": category, "task_type_from": "given",
            "execution_route": task["execution_route"], "route_reason": task["route_reason"],
            "next": "可用 get_task_status、get_task_result 或 list_events 查询结果。输出文件位于 outputs。"}


def machine_label(name: str) -> str:
    return f"第三方 API · {name}"


# ---- views on tasks (list, detail, usage)

def decorate(rows: list[dict]) -> None:
    ids = [r["id"] for r in rows if r.get("kind") == KIND]
    if not ids:
        return
    jobs = {j["task_id"]: j for j in _S.db.all(
        f"SELECT * FROM media_jobs WHERE task_id IN ({','.join('?' * len(ids))})", *ids)}
    for r in rows:
        j = jobs.get(r["id"])
        if r.get("kind") != KIND or not j:
            continue
        r["worker_label"] = machine_label(j["provider_name"])
        r["type_label"] = TYPE_LABEL
        r["media"] = job_view(j)
        if j["phase"] == "create" and r["status"] == "running" and j["reason"] in settlement_admission.WAIT_TEXT:
            r.update(wait_reason=j["reason"], wait_reason_text=settlement_admission.WAIT_TEXT[j["reason"]])
        elif j["phase"] == "create" and r["status"] == "running" and j["reason"] == member_quota.WAIT:
            r.update(waiting_reason=member_quota.WAIT, wait_reason=member_quota.WAIT,
                     wait_reason_text=member_quota.word("wait"))


def job_view(j: dict) -> dict:
    return {"provider": j["provider_name"], "model": j["model"], "media_type": j["media_type"],
            "media_type_label": TYPE_NAMES.get(j["media_type"], j["media_type"]),
            "protocol": j["protocol"], "upstream_task_id": j["upstream_task_id"],
            "upstream_status": j["upstream_status"],
            "upstream_status_text": UPSTREAM_STATUS.get(j["upstream_status"]) if j["upstream_status"] is not None else None,
            "phase": j["phase"], "count": j["count"], "seconds": j["seconds"],
            "billing": json.loads(j["billing"]) if j["billing"] else None,
            "reason": j["reason"]}


def usage(only: Optional[list[str]], days: int) -> dict:
    where, args = ["t.kind='media'"], []
    if only is not None:
        where.append(_S.p_sql(only).replace("COALESCE(project", "COALESCE(t.project"))
        args += only
    if days:
        start = (datetime.now(timezone.utc) - timedelta(days=days - 1)).strftime("%Y-%m-%d")
        where.append("t.created_at>=?")
        args.append(start)
    w = " AND ".join(where)
    q = (f"SELECT {{col}} k, SUM(t.status='succeeded') n, COUNT(*) total FROM tasks t WHERE {w} "
         "GROUP BY 1 ORDER BY n DESC, k")
    projects = _S.db.all(q.format(col="COALESCE(t.project,'default')"), *args)
    people = _S.db.all(q.format(col="COALESCE(t.submitter,'')"), *args)
    return {"label": "媒体生成",
            "projects": [{"project": r["k"], "n": r["n"] or 0, "total": r["total"]} for r in projects],
            "submitters": [{"submitter": r["k"], "n": r["n"] or 0, "total": r["total"]} for r in people]}


# ---- the runner

_inflight: set[str] = set()
_wake: Optional[asyncio.Event] = None
_loop: Optional[asyncio.AbstractEventLoop] = None
INTERNAL_LIMIT = 20          # unexpected errors in a row before a job is given up


def wake() -> None:
    """A new job: run it now instead of at the next tick (thread-safe; requests run in worker threads)."""
    if _wake is not None and _loop is not None:
        try:
            _loop.call_soon_threadsafe(_wake.set)
        except RuntimeError:
            pass


def _job(tid: str) -> Optional[dict]:
    return _S.db.one("""SELECT j.*,t.route_fallback FROM media_jobs j JOIN tasks t ON j.task_id=t.id
                        WHERE j.task_id=?""", tid)


def _set(tid: str, **kw) -> None:
    kw["updated_at"] = utc()
    cols = ", ".join(f"{k}=?" for k in kw)
    # A timed out thread must never reopen a terminal job.
    with _S.db.conn.transaction():
        _S.db.run(f"UPDATE media_jobs SET {cols} WHERE task_id=? AND phase!='done'", *kw.values(), tid)
        if kw.get("phase") == "done":
            channel_budget.media_done(_S.db, tid)


def _task_running(tid: str) -> bool:
    return bool(_S.db.one("SELECT 1 FROM tasks WHERE id=? AND kind='media' AND status='running'", tid))


def _log(tid: str, text: str) -> None:
    _S.db.event(tid, "log", {"text": text})


def finish(tid: str, ok: bool, code: Optional[str] = None, msg: str = "", result: Optional[dict] = None) -> None:
    s = _S
    ts = s.now()
    with s.db.conn.transaction():
        if not ok and code not in ("MEDIA_INPUT_UNAVAILABLE", content_block.CODE) and _fallback(tid, code, msg, ts):
            return
        if ok:
            changed = s.db.run("""UPDATE tasks SET status='succeeded', result=?, finished_at=?
                                  WHERE id=? AND kind='media' AND status='running'""",
                               json.dumps(result or {}, ensure_ascii=False), ts, tid).rowcount
        else:
            changed = s.db.run("""UPDATE tasks SET status='failed', error_code=?, error_msg=?, result=?, finished_at=?
                                  WHERE id=? AND kind='media' AND status='running'""",
                               code, msg[:1000], json.dumps(result or {}, ensure_ascii=False), ts, tid).rowcount
        _set(tid, phase="done", reason=None if ok else msg[:1000])
        if changed:
            if not ok:
                s.db.run("UPDATE tasks SET route_reason=? WHERE id=? AND route_fallback IS NOT NULL", msg[:180], tid)
            s.db.event(tid, "succeeded" if ok else "failed",
                       {"via": "media"} | ({} if ok else {"error_code": code, "error_msg": msg[:300]}))
            s.receipts.finished(s.db, tid, ts)
            job = _job(tid)
            if job:
                s.model_channels.mark(job["provider_id"], job["media_type"], ok, msg)


def _provider_key(j: dict) -> tuple[dict, str]:
    row = _S.db.one("SELECT * FROM media_providers WHERE id=?", j["provider_id"])
    if not row:
        raise _Fail("MEDIA_PROVIDER_REMOVED", "第三方 API 接入已删除，任务无法继续。")
    try:
        validate_target(row["base_url"])
        return row, unseal(row)
    except HTTPException as e:
        raise _Fail(e.detail["error_code"], e.detail["error_msg"]) from None


class _Fail(Exception):
    def __init__(self, code: str, msg: str):
        super().__init__(code)
        self.code, self.msg = code, msg


def _resolve_images(req: dict) -> list[str]:
    urls = []
    for ref in req.get("images") or []:
        if ref.get("url"):
            urls.append(ref["url"])
            continue
        a = _S.db.one("SELECT * FROM attachments WHERE id=?", ref.get("attachment"))
        if (not a or a["status"] != "ready"
                or _S.db.one("SELECT 1 FROM task_append_files WHERE draft_id=?", a["task_id"])):
            raise _Fail("MEDIA_BAD_IMAGE", f"参考图附件 {ref.get('attachment')} 已不可用")
        try:
            v = _S.attach_view(a, VIEW_TTL)
        except HTTPException as e:
            raise _Fail("MEDIA_BAD_IMAGE", "参考图下载地址获取失败：" + str(e.detail.get("error_code"))) from None
        if not v.get("url"):
            raise _Fail("MEDIA_BAD_IMAGE", f"参考图附件 {ref.get('attachment')} 已过期")
        urls.append(v["url"])
    return urls


def upstream_body(j: dict, req: dict, images: list[str]) -> dict:
    """async_task create body. Parameter names per docs.relay.example.com/zh-CN/docs/media (2026-12)."""
    kind, model = j["media_type"], j["model"]
    inp: dict[str, Any] = {"prompt": req["prompt"]}
    if images:
        inp["images"] = images
    for k in ("aspect_ratio", "resolution", "duration", "generate_audio"):
        if req.get(k) is not None:
            inp[k] = req[k]
    low = model.lower()
    if kind == "image":
        task = "Img2Img" if images else "Txt2Img"
        if low.startswith("nano-banana"):
            # nano-banana-pro documents aspect_ratio and resolution as required (1K/2K/4K, no 'auto')
            inp.setdefault("aspect_ratio", "1:1")
            inp.setdefault("resolution", "2K")
    else:
        task = "Img2Video" if images else "Txt2Video"
    return {"model": model, "task": task, "input": inp}


def _billing(*docs: Any) -> Optional[dict]:
    found = {}
    for d in docs:
        if not isinstance(d, dict):
            continue
        for src in (d, d.get("data") if isinstance(d.get("data"), dict) else None,
                    d.get("result") if isinstance(d.get("result"), dict) else None):
            if not isinstance(src, dict):
                continue
            for k in BILLING_KEYS:
                if k in src and src[k] is not None and k not in found:
                    found[k] = src[k]
    if not found:
        return None
    text = json.dumps(found, ensure_ascii=False)
    return found if len(text) <= 4000 else {"raw": text[:4000]}


def _payload(d: Any) -> dict:
    if isinstance(d, dict) and isinstance(d.get("data"), dict) and ("status" in d["data"] or "task_id" in d["data"]):
        return d["data"]
    return d if isinstance(d, dict) else {}


def _status(p: dict) -> Optional[int]:
    v = p.get("status")
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        if v.strip().isdigit():
            return int(v.strip())
        return STATUS_WORDS.get(v.strip().lower())
    return None


def extract(p: dict, kind: str) -> list[dict]:
    """[{url} | {b64, mime}] from a finished upstream task: documented shapes first, then any address field."""
    out: list[dict] = []
    for r in p.get("results") or []:
        if isinstance(r, dict):
            for u in r.get("urls") or ([r["url"]] if isinstance(r.get("url"), str) else []):
                if isinstance(u, str):
                    out.append({"url": u})
            if isinstance(r.get("b64_json"), str):
                out.append({"b64": r["b64_json"]})
        elif isinstance(r, str):
            out.append({"url": r})
    res = p.get("result")
    if isinstance(res, dict):
        for it in res.get("data") or []:
            if isinstance(it, dict):
                if isinstance(it.get("b64_json"), str):
                    out.append({"b64": it["b64_json"], "mime": it.get("mime_type")})
                elif isinstance(it.get("url"), str):
                    out.append({"url": it["url"]})
        content = res.get("content")
        if isinstance(content, dict):
            for k in ("video_url", "image_url", "url"):
                if isinstance(content.get(k), str):
                    out.append({"url": content[k]})
                    break
    if isinstance(p.get("data"), list):   # OpenAI images: data[].url | data[].b64_json
        for it in p["data"]:
            if isinstance(it, dict):
                if isinstance(it.get("b64_json"), str):
                    out.append({"b64": it["b64_json"]})
                elif isinstance(it.get("url"), str):
                    out.append({"url": it["url"]})
    if not out:
        out = [{"url": u} for u in _find_urls({k: v for k, v in p.items() if k not in ("input", "request", "params")}, kind)]
    seen, uniq = set(), []
    for o in out:
        key = o.get("url") or o.get("b64", "")[:64]
        if o.get("url") and not re.match(r"https?://", o["url"]):
            continue
        if key not in seen:
            seen.add(key)
            uniq.append(o)
    return uniq


def _find_urls(node: Any, kind: str, key: str = "", depth: int = 0) -> list[str]:
    if depth > 8:
        return []
    found = []
    if isinstance(node, dict):
        for k, v in node.items():
            found += _find_urls(v, kind, str(k).lower(), depth + 1)
    elif isinstance(node, list):
        for v in node[:50]:
            found += _find_urls(v, kind, key, depth + 1)
    elif isinstance(node, str) and re.match(r"https?://\S+$", node) and "url" in key and \
            not any(x in key for x in SKIP_URL_KEYS):
        found.append(node)
    if kind == "video" and depth == 0 and found:
        vids = [u for u in found if urlsplit(u).path.lower().endswith(VIDEO_EXT)]
        return vids or found
    return found


EXT_BY_MIME = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif",
               "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm"}


def _sniff(data: bytes) -> Optional[str]:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] == b"ftyp":
        return "video/mp4"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "video/webm"
    return None


def download(item: dict, limit: int) -> tuple[bytes, str]:
    if "b64" in item:
        raw = item["b64"]
        if raw.startswith("data:"):
            raw = raw.split(",", 1)[-1]
        try:
            data = base64.b64decode(raw, validate=False)
        except (ValueError, TypeError):
            raise _Fail("MEDIA_FORMAT_UNSUPPORTED", FORMAT_UNSUPPORTED + "（b64 无法解码）") from None
        if len(data) > limit:
            raise _Fail("MEDIA_TOO_LARGE", "结果文件超过附件大小上限")
        return data, item.get("mime") or _sniff(data) or "application/octet-stream"
    chunks, total = [], 0
    with httpx.Client(timeout=DOWNLOAD_TIMEOUT, follow_redirects=True, trust_env=TRUST_ENV,
                      max_redirects=5) as c, c.stream("GET", item["url"]) as r:
        if r.status_code != 200:
            raise _Retry(f"结果下载失败（HTTP {r.status_code}）")
        for chunk in r.iter_bytes():
            total += len(chunk)
            if total > limit:
                raise _Fail("MEDIA_TOO_LARGE", "结果文件超过附件大小上限")
            chunks.append(chunk)
        ctype = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
    data = b"".join(chunks)
    if not data:
        raise _Retry("结果文件为空")
    if not ctype.startswith(("image/", "video/")):
        ctype = _sniff(data) or mimetypes.guess_type(urlsplit(item["url"]).path)[0] or "application/octet-stream"
    return data, ctype


class _Retry(Exception):
    pass


class _Unavailable(_Retry):
    """The provider refused the submission, or no connection was established."""


def _connection_failure(tid, exc, key):
    message = "第三方 API 连接失败：" + scrub(type(exc).__name__, key)
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        raise _Unavailable(message) from None
    channel_budget.media_unknown(_S, tid)
    raise _Retry(message) from None


def store(tid: str, name: str, data: bytes, mime: str) -> dict:
    """Blocking: save bytes as one of this task's output files through the normal attachment storage."""
    s = _S
    body = s.AttachIn(name=name, size=len(data), sha256=hashlib.sha256(data).hexdigest(), mime=mime)
    a = s.new_attachment(tid, "output", body, "media")
    up = a["upload"]
    parts = None
    with httpx.Client(timeout=DOWNLOAD_TIMEOUT, trust_env=False) as c:
        if up.get("multipart"):
            parts = []
            for n in range(1, up["parts"] + 1):
                u = s.part_urls(s.uploading(a["id"], tid), [n])["urls"][str(n)]
                chunk = data[(n - 1) * up["part_size"]: n * up["part_size"]]
                r = c.put(u, content=chunk)
                if r.status_code != 200:
                    raise _Retry(f"存储写入失败（HTTP {r.status_code}）")
                parts.append({"n": n, "etag": r.headers.get("etag", "")})
        else:
            r = c.put(up["url"], content=data, headers=up.get("headers") or {"Content-Type": mime})
            if r.status_code != 200:
                raise _Retry(f"存储写入失败（HTTP {r.status_code}）")
    return s.finish_upload(s.uploading(a["id"], tid), parts)


def _provider_payload(j, response):
    """Catch policy errors before a retry, a format error or a Codex fallback."""
    try:
        data = response.json()
    except ValueError:
        data = None
    details = _payload(data)
    failed = response.status_code >= 400 or _status(details) == 3 or bool(details.get("error"))
    category = content_block.provider_category(data, error=failed)
    if failed and not category:
        reason = reason_of(data) if data is not None else response.text[:1000]
        category = content_block.provider_category(reason, error=True)
    if category:
        rid = _S.safety_tasks.refused(_S, j["task_id"], category, model=j["model"],
                                       channel={"id": j["provider_id"], "name": j["provider_name"]})
        raise _Fail(content_block.CODE, f"服务商已拦截请求，请修改内容后重试。编号：{rid}")
    return data


def _defer_create(tid: str) -> bool:
    """Check again after input preparation. A cancelled or timed-out create must stay closed."""
    if getattr(_S.db, "settlement_admission", None) is None and not _S.db.quota_enabled:
        return False
    with _S.db.conn.transaction():
        if not (order := _S.db.one("""SELECT t.submitter_member_id FROM media_jobs j JOIN tasks t ON t.id=j.task_id
                            WHERE j.task_id=? AND j.phase='create' AND t.kind='media' AND t.status='running'""", tid)):
            return True
        reason = settlement_admission.balance_reason(_S.db)
        if not reason and member_quota.blocked(_S.db, order["submitter_member_id"], tokens=False):
            reason = member_quota.WAIT
        if not reason:
            return False
        # Return only the pre-submit reservations. Re-entering the channel resets the acceptance deadline.
        _set(tid, reason=reason, next_at=utc(WAIT_PLACE_S), source_held=0, budget_usd=None)
        return True


def _do_create(j: dict) -> None:
    if j.get("route_fallback"):
        # A job may be resumed after restart or a channel edit. Never send a
        # second request after the channel has been disabled or capped.
        if (carried := _S.carried_inputs(j["task_id"])) and not _S.conversion_link(j["task_id"], carried):
            finish(j["task_id"], False, "MEDIA_INPUT_UNAVAILABLE", "来源任务或权限已失效。")
            return
        if saved := _S.refs.manifest(_S, j["task_id"]):
            try:
                _S.refs.check_inputs(_S, _S.get_task(j["task_id"]), saved)
            except HTTPException:
                finish(j["task_id"], False, "MEDIA_INPUT_UNAVAILABLE", "引用的输出文件不可用或无权访问。")
                return
        reasons = []
        rows = _S.model_channels.media_rows(reasons, j["media_type"], paid=True)
        if not any(r["id"] == j["provider_id"] and r["media_config"][j["media_type"]]["enabled"] for r in rows):
            raise _Fail(*(reasons or [("MEDIA_DISABLED", "通道已停用或移除")])[0])
    provider, key = _provider_key(j)
    req = json.loads(j["request"])
    images = _resolve_images(req)
    base = provider["base_url"]
    tid = j["task_id"]
    if j["protocol"] in ("openai_images", "bedrock"):
        if j["media_type"] != "image":
            raise _Fail("MEDIA_PROTOCOL_UNSUPPORTED", "该协议仅支持图像生成。")
        if images:
            raise _Fail("MEDIA_PROTOCOL_UNSUPPORTED", "该同步图像生成协议不支持参考图。")
        if j["protocol"] == "bedrock":
            # https://docs.aws.amazon.com/nova/latest/userguide/code-examples-image.html
            if j["model"] != _S.model_channels.CANVAS:
                raise _Fail("MEDIA_PROTOCOL_UNSUPPORTED", "仅支持用 Nova Canvas 根据文本生成图像。")
            url = base + "/model/amazon.nova-canvas-v1%3A0/invoke"
            body = {"taskType": "TEXT_IMAGE", "textToImageParams": {"text": req["prompt"]},
                    "imageGenerationConfig": {"numberOfImages": 1}}
            if req.get("resolution") and re.fullmatch(r"\d{2,5}x\d{2,5}", req["resolution"]):
                width, height = map(int, req["resolution"].split("x"))
                body["imageGenerationConfig"].update(width=width, height=height)
        else:
            url = api_url(base, "images/generations")
            body = {"model": j["model"], "prompt": req["prompt"], "n": 1}
            if req.get("resolution") and re.fullmatch(r"\d{2,5}x\d{2,5}", req["resolution"]):
                body["size"] = req["resolution"]
        try:
            with client(SYNC_TIMEOUT) as c:
                if _defer_create(tid):
                    return
                r = c.post(url, headers=auth_headers(key), json=body)
        except httpx.HTTPError as e:
            _connection_failure(tid, e, key)
        d = _provider_payload(j, r)
        if r.status_code >= 500 or r.status_code == 429:
            raise _Unavailable(f"第三方 API 暂不可用（HTTP {r.status_code}）：{upstream_reason(r, key)}")
        if r.status_code != 200:
            raise _Fail("MEDIA_CREATE_FAILED", f"第三方 API 拒绝请求（HTTP {r.status_code}）：{upstream_reason(r, key)}")
        if not isinstance(d, dict):
            raise _Fail("MEDIA_FORMAT_UNSUPPORTED", FORMAT_UNSUPPORTED)
        if j["protocol"] == "bedrock":
            if not isinstance(d.get("images"), list):
                raise _Fail("MEDIA_FORMAT_UNSUPPORTED", FORMAT_UNSUPPORTED)
            d = {"data": [{"b64_json": value} for value in d["images"] if isinstance(value, str)]}
        raw = json.dumps(d, ensure_ascii=False)
        _set(tid, phase="fetch", upstream_status=2, result_raw=raw if j["protocol"] == "bedrock" else raw[:2_000_000],
             billing=json.dumps(b, ensure_ascii=False) if (b := _billing(d)) else None, next_at=utc(), tries=0)
        _log(tid, f"第三方 API 已返回结果（{provider['name']} · {j['model']}）")
        return
    body = upstream_body(j, req, images)
    try:
        fast_video = j.get("route_fallback") == "none"
        if fast_video and (utc() >= j["create_deadline"] or not _task_running(tid)):
            raise _Fail("MEDIA_UNREACHABLE", "视频通道创建任务超时")
        with client(2.5 if fast_video else HTTP_TIMEOUT) as c:
            if _defer_create(tid):
                return
            r = c.post(api_url(base, "router/task/create"), headers=auth_headers(key), json=body)
    except httpx.HTTPError as e:
        _connection_failure(tid, e, key)
    d = _provider_payload(j, r)
    if r.status_code >= 500 or r.status_code == 429:
        raise _Unavailable(f"第三方 API 暂不可用（HTTP {r.status_code}）：{upstream_reason(r, key)}")
    upstream_id = None
    if isinstance(d, dict):
        p = _payload(d)
        upstream_id = p.get("task_id") or d.get("task_id") or p.get("taskId") or p.get("id")
    if r.status_code != 200 or not isinstance(upstream_id, str) or not upstream_id:
        why = upstream_reason(r, key)
        uncertain = r.status_code == 200 and _S.mirror_models.document(_S.db)
        code = "MEDIA_SUBMISSION_UNKNOWN" if uncertain else "MEDIA_CREATE_FAILED"
        raise _Fail(code, f"第三方 API 创建任务失败（HTTP {r.status_code}）" + (f"：{why}" if why else ""))
    _set(tid, phase="poll", upstream_task_id=upstream_id[:200], upstream_task=body["task"], upstream_status=0,
         next_at=utc(min(1, POLL_S) if fast_video else POLL_S), tries=0, billing=json.dumps(b, ensure_ascii=False) if (b := _billing(d)) else None)
    _log(tid, f"第三方 API 已创建任务 {upstream_id[:80]}（{provider['name']} · {j['model']} · {body['task']}）")


def _do_poll(j: dict) -> None:
    provider, key = _provider_key(j)
    tid = j["task_id"]
    try:
        with client() as c:
            r = c.get(api_url(provider["base_url"], "router/tasks/" + j["upstream_task_id"]), headers=auth_headers(key))
    except httpx.HTTPError:
        r = None
    d = _provider_payload(j, r) if r is not None else None
    if r is not None and r.status_code != 200:
        d = None
    if d is None or (j["route_fallback"] and _status(_payload(d)) is None):
        tries = j["tries"] + 1 if j["route_fallback"] or (r is not None and r.status_code in (401, 403, 404)) else 0
        if tries >= (2 if j["route_fallback"] else POLL_FAIL_LIMIT):
            why = f"HTTP {r.status_code}" if r is not None else "无法连接"
            raise _Fail("MEDIA_POLL_FAILED", f"查询第三方任务连续失败：{why}")
        _set(tid, next_at=utc(POLL_S), tries=tries)
        return
    p = _payload(d)
    st = _status(p)
    bill = _billing(d) or (json.loads(j["billing"]) if j["billing"] else None)
    if st != j["upstream_status"] and st is not None:
        _log(tid, f"第三方任务状态：{UPSTREAM_STATUS.get(st, st)}")
    if st in (0, 1) or st is None:
        _set(tid, upstream_status=st, next_at=utc(POLL_S), tries=0)
        return
    _set(tid, upstream_status=st, billing=json.dumps(bill, ensure_ascii=False) if bill else None)
    if st == 2:
        _set(tid, phase="fetch", result_raw=json.dumps(p, ensure_ascii=False)[:2_000_000], next_at=utc(), tries=0)
        return
    why = scrub(reason_of(p), key)
    if st == 4:
        raise _Fail("MEDIA_UPSTREAM_CANCELLED", "第三方任务已取消（上游状态 4）" + (f"：{why}" if why else ""))
    raise _Fail("MEDIA_UPSTREAM_FAILED", f"第三方任务失败（上游状态 {st}）" + (f"：{why}" if why else ""))


def _do_fetch(j: dict) -> None:
    tid = j["task_id"]
    p = json.loads(j["result_raw"] or "{}")
    items = extract(p, j["media_type"])
    if not items:
        raise _Fail("MEDIA_FORMAT_UNSUPPORTED", FORMAT_UNSUPPORTED + f"（模型 {j['model']}）")
    limit = _S.attach_settings()["max_bytes"]
    have = {a["name"] for a in _S.db.all("SELECT name FROM attachments WHERE task_id=? AND role='output' AND status='ready'", tid)}
    files = []
    for i, item in enumerate(items):
        data, mime = download(item, limit)
        ext = EXT_BY_MIME.get(mime) or mimetypes.guess_extension(mime) or ".bin"
        name = f"{j['media_type']}-{i + 1}{ext}"
        if name not in have:
            try:
                store(tid, name, data, mime)
            except HTTPException as e:
                raise _Retry("输出文件保存失败：" + str((e.detail or {}).get("error_code") if isinstance(e.detail, dict) else e.detail)) from None
        files.append({"name": name, "size": len(data), "mime": mime})
    req = json.loads(j["request"])
    seconds = None
    if j["media_type"] == "video":
        res = p.get("result") if isinstance(p.get("result"), dict) else {}
        dur = res.get("duration") or p.get("duration") or req.get("duration")
        seconds = float(dur) if isinstance(dur, (int, float)) or (isinstance(dur, str) and re.fullmatch(r"\d+(\.\d+)?", dur)) else None
    count = len(files)
    _set(tid, count=count, seconds=seconds)
    by = f"{j['provider_name']} · {j['model']}"
    what = f"已生成 {count} 张图片：{by}" if j["media_type"] == "image" else \
        f"已生成 {count} 段视频（{seconds:g} 秒）：{by}" if seconds else f"已生成 {count} 段视频：{by}"
    job = _job(tid)
    finish(tid, True, result={"final_text": what,
                              "media": job_view(job), "files": files})


async def run_job(tid: str) -> None:
    """One step of one job (create attempt, one poll, or the fetch)."""
    try:
        await _run_step(tid)
    finally:
        j = _S.db.one("SELECT provider_id,phase FROM media_jobs WHERE task_id=?", tid)
        if j and j["phase"] == "done":
            channel_budget.notify_quietly(_S, j["provider_id"])


async def _run_step(tid: str) -> None:
    j = _job(tid)
    if not j or j["phase"] == "done":
        return
    if not _task_running(tid):
        await asyncio.to_thread(_cancel_upstream, j)
        _set(tid, phase="done", reason="任务已取消")
        return
    if j["phase"] == "create" and _S.safety_tasks.repeated(_S, _S.get_task(tid)):
        finish(tid, False, content_block.CODE, _S.safety_tasks.BLOCKED)
        return
    # Check before reserving capacity, then immediately before POST after potentially slow input signing.
    if j["phase"] == "create" and _defer_create(tid):
        return
    if j["phase"] == "create" and j["source_held"] == 0:
        # 同时最多 is reached on its channel. It has not been sent, so waiting costs neither money nor its deadline.
        if not _S.source_policy.media_enter(j["provider_id"], j["media_type"], tid):
            _set(tid, next_at=utc(WAIT_PLACE_S), reason="通道已达并发上限，等待空闲")
            return
        _set(tid, reason=None, create_deadline=utc(VIDEO_ACCEPT_S if j["route_fallback"] == "none" else CREATE_RETRY_S))
        j = _job(tid)
    try:
        if j["phase"] == "create":
            if why := channel_budget.media_enter(_S, tid):
                if why == channel_budget.BUSY:   # what is left may be needed by the jobs already running
                    _set(tid, next_at=utc(WAIT_PLACE_S), reason="剩余额度已预留，等待运行中的任务结算",
                         create_deadline=utc(VIDEO_ACCEPT_S if j["route_fallback"] == "none" else CREATE_RETRY_S))
                    return
                raise _Fail(*(("MEDIA_DAILY_LIMIT", "通道已达到当天用量上限") if why == channel_budget.DAILY else
                              ("MEDIA_TOTAL_LIMIT", f"{j['provider_name']} {why}")))
            if j["route_fallback"] == "none":
                # Bound DNS, reference signing and connection time together. The
                # five-second deadline is for acceptance, never for rendering.
                deadline = task_times.timestamp(j["create_deadline"])
                left = (deadline - datetime.now(timezone.utc)).total_seconds()
                try:
                    await asyncio.wait_for(asyncio.to_thread(_do_create, j), max(0, left))
                except asyncio.TimeoutError:
                    current = _job(tid)
                    if (current and current["phase"] == "create" and current["reason"] != member_quota.WAIT
                            and current["reason"] not in settlement_admission.WAIT_TEXT):
                        finish(tid, False, "MEDIA_UNREACHABLE", "视频通道接收任务超时，请检查模型接入。")
            else:
                await asyncio.to_thread(_do_create, j)
        elif j["phase"] == "poll":
            await asyncio.to_thread(_do_poll, j)
        elif j["phase"] == "fetch":
            await asyncio.to_thread(_do_fetch, j)
    except _Retry as e:
        j = _job(tid) or j
        if j["phase"] == "create":
            if _S.mirror_models.document(_S.db) and isinstance(e, _Unavailable):
                with _S.db.conn.transaction():
                    if _fallback(tid, "MEDIA_CONNECT_FAILED", str(e), _S.now()):
                        return
            if j["route_fallback"] == "none":
                finish(tid, False, "MEDIA_UNREACHABLE", f"视频通道接收任务失败：{e}")
            elif j["route_fallback"] and j["tries"] >= 1:
                finish(tid, False, "MEDIA_UNREACHABLE", f"图像通道连续失败：{e}")
            elif utc() >= j["create_deadline"]:
                finish(tid, False, "MEDIA_UNREACHABLE", f"创建任务时无法连接第三方 API，重试超时：{e}")
            else:
                gap = min(CREATE_GAP_S, 0.5) if j["route_fallback"] else CREATE_GAP_S
                _set(tid, next_at=utc(gap), tries=j["tries"] + 1, reason=str(e)[:300])
        elif j["tries"] + 1 >= FETCH_TRIES:
            finish(tid, False, "MEDIA_FETCH_FAILED", f"第三方生成成功，结果下载或保存失败：{e}")
        else:
            _set(tid, next_at=utc(FETCH_GAP_S), tries=j["tries"] + 1, reason=str(e)[:300])
    except _Fail as e:
        finish(tid, False, e.code, e.msg)
    except Exception as e:  # never let one job stop the loop; never print a value that could hold a secret
        print(f"media job {tid} error: {type(e).__name__}", flush=True)
        j = _job(tid) or j
        if j["route_fallback"] and j["phase"] == "create":
            finish(tid, False, "MEDIA_INTERNAL", "媒体通道创建任务失败，请检查模型接入。")
        elif j["tries"] + 1 >= INTERNAL_LIMIT:
            finish(tid, False, "MEDIA_INTERNAL", f"后台多次处理媒体任务失败（{type(e).__name__}）")
        else:
            _set(tid, next_at=utc(max(POLL_S, CREATE_GAP_S, 1.0)), tries=j["tries"] + 1)


def _cancel_upstream(j: dict) -> None:
    """The task was cancelled here: ask upstream to stop too (free; best effort)."""
    if j["protocol"] != "async_task" or not j["upstream_task_id"]:
        return
    try:
        provider, key = _provider_key(j)
        with client() as c:
            c.post(api_url(provider["base_url"], "router/task/stop"), headers=auth_headers(key),
                   json={"task_id": j["upstream_task_id"]})
    except Exception:
        pass


async def run_due(*, background=False) -> int:
    """Every job that is due, concurrently; returns how many ran. Tests call this directly."""
    due = [r["task_id"] for r in _S.db.all(
        """SELECT task_id FROM media_jobs WHERE phase!='done' AND next_at<=?
           ORDER BY (media_type='video' AND phase='create') DESC,next_at LIMIT ?""", utc(), 50 + len(_inflight))]
    due = [t for t in due if t not in _inflight][:50]
    for t in due:
        _inflight.add(t)

    async def one(t):
        try:
            await run_job(t)
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            print(f"media step error: {type(exc).__name__}", flush=True)
        finally:
            _inflight.discard(t)

    if background:
        for t in due:
            step = asyncio.create_task(one(t))
            _steps.add(step)
            step.add_done_callback(_steps.discard)
    elif due:
        await asyncio.gather(*(one(t) for t in due))
    return len(due)


_steps: set[asyncio.Task] = set()


async def loop() -> None:
    global _wake, _loop
    _wake, _loop = asyncio.Event(), asyncio.get_running_loop()
    while True:
        delay = TICK_S
        try:
            # Two index ranges skip the history of completed jobs. Keep the
            # original tick while a job is active, including future retries.
            if _S.db.one("SELECT 1 FROM media_jobs WHERE phase<'done' OR phase>'done' LIMIT 1"):
                await run_due(background=True)
            else:
                delay = 30
        except (sqlite3.Error, OSError, RuntimeError) as e:
            print(f"media loop error: {type(e).__name__}", flush=True)
        try:
            await asyncio.wait_for(_wake.wait(), delay)
        except asyncio.TimeoutError:
            pass
        _wake.clear()


def start() -> asyncio.Task:
    return asyncio.create_task(loop())


# ---- wiring

def install(s) -> APIRouter:
    """s: the server.app module. Routes for /admin (admin only) and for callers (api_auth)."""
    global _S
    _S = s
    r = APIRouter()

    @r.get("/v1/media/providers", dependencies=[Depends(s.admin_auth)])
    def media_providers():
        if False:
            return {"providers": [], "protocols": PROTOCOLS}
        return {"providers": [provider_view(p) for p in providers()
                              if p["vendor"] == "relay" and not p.get("managed_by") and not p["id"].startswith("sm_")],
                "protocols": PROTOCOLS}

    @r.post("/v1/media/providers", status_code=201)
    async def media_provider_create(body: ProviderIn, user: dict = Depends(s.admin_auth)):
        return await asyncio.to_thread(op_create_provider, body, user)

    @r.put("/v1/media/providers/{pid}")
    async def media_provider_update(pid: str, body: ProviderIn, user: dict = Depends(s.admin_auth)):
        return await asyncio.to_thread(op_update_provider, pid, body, user)

    @r.delete("/v1/media/providers/{pid}", dependencies=[Depends(s.admin_auth)])
    def media_provider_delete(pid: str):
        return op_delete_provider(pid)

    @r.post("/v1/media/providers/test", dependencies=[Depends(s.admin_auth)])
    async def media_provider_test(body: TestIn):
        return await asyncio.to_thread(op_test, body)

    @r.get("/v1/media/models")
    def media_models(user: dict = Depends(s.api_auth)):
        return op_models(user)

    @r.post("/v1/media/image", status_code=201)
    async def media_image(body: ImageIn, user: dict = Depends(s.api_auth)):
        if denied := await s.safety_policy.task(s, user, body.prompt, body.model):
            return denied
        return await asyncio.to_thread(op_generate, "image", body, user)

    @r.post("/v1/media/video", status_code=201)
    async def media_video(body: VideoIn, user: dict = Depends(s.api_auth)):
        if denied := await s.safety_policy.task(s, user, body.prompt, body.model):
            return denied
        return await asyncio.to_thread(op_generate, "video", body, user)

    @r.post("/v1/media/speech")
    def media_speech(body: SpeechIn, user: dict = Depends(s.api_auth)):
        return op_speech(user)

    return r


def register_mcp(mcp, current_user, call, annotations) -> None:
    """generate_image / generate_video / list_media_models on the connector (same logic as the HTTP routes)."""

    def list_media_models() -> dict:
        return call(op_models, current_user.get())

    list_media_models.__doc__ = "管理员开放的生图、生视频模型，default=true 的是没点名时用的默认型号（由后台直接调已接入的第三方 API）。" + MEDIA_RULE   # i18n-skip
    mcp.tool(annotations=annotations(read_only_hint=True))(list_media_models)

    async def generate_image(prompt: str, model: Optional[str] = None, images: Optional[list[str]] = None,
                       aspect_ratio: Optional[str] = None, resolution: Optional[str] = None,
                       project: Optional[str] = None) -> dict:
        """指定第三方生图参数时使用（按量计费）。model 不填用默认，点名没开放的会被拒绝。images 可传参考图网址或附件 ID。"""
        user = dict(current_user.get() or {})
        await _S.safety_policy.mcp(_S, user, prompt, model)
        return call(op_generate, "image", ImageIn(prompt=prompt, model=model, images=images,
                                                  aspect_ratio=aspect_ratio, resolution=resolution,
                                                  project=project, source="mcp"), user)

    async def generate_video(prompt: str, model: Optional[str] = None, images: Optional[list[str]] = None,
                       duration: Optional[int] = None, resolution: Optional[str] = None,
                       aspect_ratio: Optional[str] = None, generate_audio: Optional[bool] = None,
                       project: Optional[str] = None) -> dict:
        """指定第三方视频参数时使用（按量计费）。model 不填用默认，点名没开放的会被拒绝。images 可传参考图，duration 单位为秒。"""
        user = dict(current_user.get() or {})
        await _S.safety_policy.mcp(_S, user, prompt, model)
        return call(op_generate, "video", VideoIn(prompt=prompt, model=model, images=images, duration=duration,
                                                  resolution=resolution, aspect_ratio=aspect_ratio,
                                                  generate_audio=generate_audio, project=project, source="mcp"),
                    user)

    for fn in (generate_image, generate_video):
        fn.__doc__ = fn.__doc__.rstrip() + "\n        " + MEDIA_RULE
        mcp.tool()(fn)
