"""SITE-BRAND: the name, the logo and the sign-in page a mirror shows instead of ours.

The primary owns all three. A mirror's own admins change the name and the logo, the primary's admins also the sign-in page; a
mirror sends its change through the local socket (site_relay), which also proves whose it is. It fetches its brand every
minute, keeps it in its own database and goes on with the last one while the primary is away. Each item is set and restored
on its own. A change names what its author saw (mark), and is refused when somebody else has changed that item since.
Only product copy is branded. Supplier names, project rules, credentials and protocol identifiers are not copy.
The same channel carries the primary's API menu switch. It is independent of brand edits and resets."""
import base64
import binascii
from dataclasses import dataclass, replace
from html import escape
import hashlib
import json
import re
import threading
from typing import Literal, Optional
import unicodedata

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr, model_validator

from common import config
from server import i18n, logo_image
from server.cloud_space import CloudError
from server.site_identity import Site

# login is the sign-in page the primary chose: 'simple', 'full', or '' for the rule. instance is the site a row belongs to: a
# name can be opened again after its site was deleted. NULL: written before this version.
# subtitle is read-only legacy copy. Keep its original value on disk and on the existing channel.
# vendor_name, vendor_url, login_simple and show_ide are no longer settings.
SCHEMA = """
CREATE TABLE IF NOT EXISTS site_brands(
 site TEXT PRIMARY KEY, name TEXT NOT NULL, subtitle TEXT NOT NULL DEFAULT '', vendor_name TEXT NOT NULL DEFAULT '',
 vendor_url TEXT NOT NULL DEFAULT '', logo TEXT NOT NULL DEFAULT '', login_simple INTEGER NOT NULL DEFAULT 0,
 show_ide INTEGER NOT NULL DEFAULT 0, updated_at TEXT, updated_by TEXT, login TEXT NOT NULL DEFAULT '', instance TEXT,
 api_entry INTEGER NOT NULL DEFAULT 1, device_sales TEXT NOT NULL DEFAULT 'all',
 mirror_sales TEXT NOT NULL DEFAULT 'all', local_sales TEXT NOT NULL DEFAULT 'off');
CREATE TABLE IF NOT EXISTS site_brand_audit(
 id INTEGER PRIMARY KEY, site TEXT NOT NULL, actor TEXT, at TEXT NOT NULL, fields TEXT NOT NULL, place TEXT, instance TEXT);
"""
SYNC_SECONDS = 40  # Allow time for a visible browser to check once more within a minute.
ADDED = (("site_brands", "login", "TEXT NOT NULL DEFAULT ''"), ("site_brands", "instance", "TEXT"),
         ("site_brands", "api_entry", "INTEGER NOT NULL DEFAULT 1"),
         ("site_brands", "device_sales", "TEXT NOT NULL DEFAULT 'all'"),
         ("site_brands", "mirror_sales", "TEXT NOT NULL DEFAULT 'all'"),
         ("site_brands", "local_sales", "TEXT NOT NULL DEFAULT 'off'"),
         ("site_brand_audit", "place", "TEXT"), ("site_brand_audit", "instance", "TEXT"))
ITEMS = ("name", "logo", "login")
OWN_ITEMS = ("name", "logo")   # what a mirror's own admins may change
PENDING = "site_brand_pending"   # persisted until the first successful answer, even across restarts
LOGO_BYTES = 200 * 1024
REPLY_BYTES = 400_000   # one brand with the largest logo, as base64
REQUEST = {"op": "site_brand"}
SAVE = "site_brand_save"
HISTORY = 10
LOGO_PATH = "/admin/img/brand-logo"
# Keep in sync with static/i18n/runtime.js. Allow adjacent CJK, never part of an identifier or a URL.
_PRODUCT = re.compile(r"(?<![\w./@-])(?:ROAN(?: (?:IDE|OS))?|Roan(?= 多智能体| Multi-Agent))(?![\w/-])", re.ASCII)
SUBTITLE = "企业私有 Agent 算力池"
TAGLINE = ("企业私有 ", "Agent 算力池")  # i18n-skip: the two text nodes in admin.html
_OLD_SUBTITLES = {  # i18n-skip: exact historical defaults, never translate customer copy
    "分布式智能体算力池任务调度中心", "企业专属 Agent 算力池调度中心", "多智能体任务调度中心",
    "Task dispatch for a distributed agent compute pool", "Distributed agents, one compute pool",
    "Your company’s own agent compute pool", "Multi-agent task dispatch", "Roan Multi-Agent Orchestrator",
    "Roan 多智能体任务调度中心",
    "分散型エージェントプールのタスク管理", "企業専用エージェントプール管理センター",
    "企業専用の Agent エージェントプール管理センター", "ROAN マルチエージェントのタスク管理",
    "분산 에이전트 컴퓨팅 풀 작업 스케줄러", "기업 전용 에이전트 컴퓨팅 풀 스케줄링 센터",
    "Roan 멀티 에이전트 작업 스케줄러",
    "Coordinación de tareas del grupo de cómputo de agentes distribuidos", "Coordinación de tareas para agentes distribuidos",
    "Coordinación de tareas para agentes de la empresa", "Centro de coordinación de tareas multiagente de Roan",
}


SALES = ("all", "admin", "off")


def effective_sales(main, mirror):
    return max(main, mirror, key=SALES.index)


@dataclass(frozen=True)
class Brand:
    name: str = ""
    logo: str = ""          # data:image/png;base64,… or data:image/webp;base64,…
    login: str = ""         # the primary's choice: "simple" or "full"
    api_entry: bool = True  # menu only, deliberately outside ITEMS and OWN_ITEMS
    subtitle: str = ""     # original value, including any old default
    device_sales: str = "all"
    mirror_sales: str = "all"
    local_sales: str = "off"  # Self deployments own this separately, including after migration.

    @property
    def sales(self) -> str:
        return self.local_sales if config.self_managed() else effective_sales(self.device_sales, self.mirror_sales)

    @property
    def custom_subtitle(self) -> str:
        value = self.subtitle.strip()
        if not value or value == SUBTITLE or value in _OLD_SUBTITLES:
            return ""
        return self.subtitle

    @property
    def custom(self) -> bool:
        return bool(self.name)

    @property
    def simple(self) -> bool:
        """The sign-in page: as chosen, or by the rule."""
        return self.login == "simple" or not self.login and self.custom

    def text(self, copy: str) -> str:
        """Only apply to our own wording. Substitution is single-pass, even for names containing ROAN."""
        if not self.custom:
            return copy
        return _PRODUCT.sub(lambda m: "IDE" if m[0] == "ROAN IDE" else self.name, copy)

    def legacy(self) -> dict:
        return dict(name=self.name, subtitle=self.subtitle, vendor_name="", vendor_url="", logo=self.logo,
                    login_simple=self.simple, show_ide=True)

    def logo_file(self) -> tuple[bytes, str]:
        head, data = self.logo.split(",", 1)
        return base64.b64decode(data), head[5:-7]


DEFAULT = Brand()
_current = DEFAULT


def current() -> Brand:
    """What this process shows. Kept in memory: pages, mails and the MCP connector read it all the time."""
    return _current


def menu(user: dict) -> dict:
    """Return non-default controls for the current session and the projects poll."""
    brand = current()
    result = {"api_entry": False} if user.get("role") == "admin" and not brand.api_entry else {}
    return result


# ---- validation (at the mirror before sending, at the primary when saving, and again on what the primary answers)
def refuse(msg: str, code: str):
    raise CloudError(code, msg, 400)


def _name(value: str) -> str:
    value = value.strip()
    if not value:
        return ""   # ours
    if len(value) > 24:
        refuse("名称不能超过 24 个字。", "BRAND_LENGTH")
    if re.search("[<>&\"']", value) or any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in value):
        refuse("名称不能包含 < > & \" ' 或控制字符", "BRAND_CHARACTERS")
    return value


def _logo(value: str) -> str:
    if not value:
        return ""
    match = re.fullmatch(r"data:image/(?:png|webp);base64,([A-Za-z0-9+/=]+)", value[:LOGO_BYTES * 4 // 3 + 100])
    try:
        raw = base64.b64decode(match[1], validate=True) if match else b""
    except binascii.Error:
        raw = b""
    if len(value) > LOGO_BYTES * 4 // 3 + 64 or len(raw) > LOGO_BYTES:
        refuse("Logo 不能超过 200 KB", "BRAND_LOGO_SIZE")
    try:
        mime = logo_image.check(raw)
    except logo_image.BadImage:
        refuse("请使用最长边不超过 1024 像素的 PNG 或 WebP 图片。", "BRAND_LOGO")
    return f"data:{mime};base64," + base64.b64encode(raw).decode()


def _login(value: str) -> str:
    if value not in ("", "simple", "full"):
        refuse("请选择完整或简洁登录页。", "BRAND_LOGIN")
    return value


CHECKS = dict(name=_name, logo=_logo, login=_login)


def checked(items: dict) -> dict:
    """Checked items. Raises CloudError, or TypeError / AttributeError for a malformed reply."""
    return {k: CHECKS[k](v) for k, v in items.items()}


def mark(value: str) -> str:
    """Stands for one stored value, so that a page can say what it showed without sending a logo back."""
    return hashlib.sha256(value.encode()).hexdigest()[:16]


class Changed(CloudError):
    """Somebody else changed an item its author had seen differently. Nothing was saved."""

    def __init__(self, items: dict, latest: Brand):
        super().__init__("BRAND_CHANGED", "品牌已变更，请确认后保存。", 409)
        self.latest = latest   # read in the same transaction as the authors
        self.items = items   # item -> {"by": …, "place": "main" | "mirror"}


# ---- storage, the same at the primary (every mirror) and at a mirror (its own)
def stored(db, site: str, instance: Optional[str] = None) -> Optional[Brand]:
    row = db.one("SELECT name,logo,login,api_entry,subtitle,device_sales,mirror_sales,local_sales FROM site_brands WHERE site=? AND (instance IS NULL OR instance=COALESCE(?,instance))",
                 site, instance)
    if row:
        return Brand(row["name"], row["logo"], row["login"], site in ("main", "samplesite") or bool(row["api_entry"]),
                     subtitle=row["subtitle"], device_sales=row["device_sales"],
                     mirror_sales=row["mirror_sales"], local_sales=row["local_sales"])
    return None




def store(db, identity, brand: Brand, actor: str, place: str, at: str, reset: bool = False):
    """One change with its audit line: who, and whether at the "main" site or at the "mirror". Nothing when nothing changed."""
    old = stored(db, identity.name, identity.instance) or DEFAULT
    # A sync may supply a subtitle for display, but must never migrate a local row or create an audit entry for it.
    brand = replace(brand, subtitle=old.subtitle)
    if brand == old:
        return
    with db.conn.transaction():
        changed = ["reset"] if reset else [k if getattr(brand, k) else k + ":reset" for k in ITEMS if getattr(brand, k) != getattr(old, k)]
        if brand.api_entry != old.api_entry:
            changed.append("api_entry:on" if brand.api_entry else "api_entry:off")
        # Record each preference even when the other level already enforces it.
        for field in ("device_sales", "mirror_sales", "local_sales"):
            if getattr(brand, field) != getattr(old, field):
                changed.append("device_sales:" + getattr(brand, field))
        if brand == DEFAULT:
            db.run("DELETE FROM site_brands WHERE site=?", identity.name)
        else:
            row = brand.legacy() | dict(login=brand.login, api_entry=brand.api_entry, site=identity.name,
                                        device_sales=brand.device_sales, mirror_sales=brand.mirror_sales,
                                        local_sales=brand.local_sales,
                                        instance=identity.instance, updated_at=at, updated_by=actor)
            db.run(f"INSERT OR REPLACE INTO site_brands({','.join(row)}) VALUES({','.join('?' * len(row))})", *row.values())
        db.run("INSERT INTO site_brand_audit(site,instance,actor,at,fields,place) VALUES(?,?,?,?,?,?)",
               identity.name, identity.instance, actor, at, ",".join(changed), place)


def forget(db, site: str):
    """The site is gone: whoever opens the name again starts without its brand and its history. The audit lines stay."""
    db.run("DELETE FROM site_brands WHERE site=?", site)
    db.run("UPDATE site_brand_audit SET instance='' WHERE site=? AND instance IS NULL", site)




# ---- settings, and how a mirror gets and changes them
class Control:
    def __init__(self, app):
        self.app, self.db, self.cloud = app, app.db, app.db.cloud
        self.lock = threading.Lock()
        self.pending = False
        for table, column, kind in ADDED:   # a database of an earlier version
            if not any(c["name"] == column for c in self.db.all(f"PRAGMA table_info({table})")):
                self.db.run(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        self.load()

    def load(self, fallback_subtitle=""):
        """The primary always shows our own name. Everyone else shows what was stored last."""
        global _current
        brand = DEFAULT if self.cloud.primary or not self.cloud.local else self.read(self.cloud.scope, self.cloud.local.instance) or DEFAULT
        if fallback_subtitle and not brand.custom_subtitle:
            brand = replace(brand, subtitle=fallback_subtitle)
        _current = brand

    def start(self):
        """Before the first page: a mirror asks the primary, so a new site never shows our name first."""
        if config.standalone() or self.cloud.primary or not self.cloud.local:
            return
        if not self.db.one("SELECT 1 FROM meta WHERE key=?", self.app.SHARED_GRACE_KEY) and not self.db.one("SELECT 1 FROM members LIMIT 1"):
            self.db.run("INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)", PENDING, self.cloud.local.instance)
        self.pending = bool(self.db.one("SELECT 1 FROM meta WHERE key=?", PENDING))
        # Existing sites loaded their last confirmed settings in __init__.
        # The periodic job refreshes immediately after bind. Only a new
        # site must wait for its first answer before showing the page.
        if self.pending:
            self.sync()

    def read(self, site: str, instance: Optional[str] = None) -> Optional[Brand]:
        return stored(self.db, site, instance)

    def write(self, identity, brand: Optional[Brand], actor: str, place: str, reset: bool = False):
        store(self.db, identity, brand or DEFAULT, actor, place, self.app.now(), reset)

    def view(self, identity, items=OWN_ITEMS, brand=None) -> dict:
        """brand is None without a name and a logo. seen goes back with a change."""
        brand = brand or self.read(identity.name, identity.instance) or DEFAULT
        result = dict(site=identity.name, hostname=identity.hostname, seen={k: mark(getattr(brand, k)) for k in items},
                      brand=dict(name=brand.name, logo=brand.logo) if brand.name or brand.logo else None)
        if "login" in items:
            result.update(login=brand.login, instance=identity.instance)
        return result

    def who(self, identity, item: str) -> dict:
        """Find the last change of this item, including legacy whole-brand resets."""
        row = self.db.one("""SELECT actor,COALESCE(place,'main') AS place FROM site_brand_audit
                             WHERE site=? AND (instance IS NULL OR instance=?)
                               AND (instr(','||fields||',', ?) OR instr(','||fields||',', ?)
                                    OR (fields='reset' AND (? OR COALESCE(place,'main')='main')))
                             ORDER BY id DESC LIMIT 1""",
                          identity.name, identity.instance, f",{item},", f",{item}:reset,", item in OWN_ITEMS)
        return dict(by=row["actor"] or "", place=row["place"]) if row else dict(by="", place="main")

    def clashes(self, identity, old: Brand, new: Brand, seen: dict) -> dict:
        """The items somebody else has changed since. Wanting what is there already is no clash."""
        return {k: self.who(identity, k) for k in seen
                if getattr(new, k) != getattr(old, k) and mark(getattr(old, k)) != seen[k]}

    # ---- at the primary







    # ---- at a mirror
    def own(self):
        if self.cloud.primary or not self.cloud.local:
            raise CloudError("NO_SITE_BRAND", "本站不支持品牌设置。", 404)
        return self.cloud.local

    def answer(self, reply) -> Brand:
        """The brand in a reply. The version before sends no "more", and seven legacy settings."""
        if (reply["site"], reply["instance"]) != (self.cloud.scope, self.cloud.local.instance):
            raise ValueError("wrong deployment")
        brand, more = reply["brand"], reply.get("more", {})
        name, logo = (brand["name"], brand["logo"]) if brand is not None else ("", more.get("logo", ""))
        subtitle = (brand or {}).get("subtitle", "")
        if not isinstance(subtitle, str):
            subtitle = ""
        sales, local_sales = more.get("device_sales", "all"), "off"
        mirror_sales = more.get("mirror_sales", "all")
        if sales not in SALES or mirror_sales not in SALES:
            raise ValueError("invalid device_sales")
        if config.self_managed():
            local = self.read(self.cloud.scope, self.cloud.local.instance) or DEFAULT
            logo, local_sales, sales, mirror_sales = local.logo, local.local_sales, "all", "all"
        login = _login(more.get("login", ""))
        entry = more.get("api_entry", True)
        if not isinstance(entry, bool):
            raise ValueError("invalid api_entry")
        entry = self.cloud.scope == "samplesite" or entry
        settings = dict(login=login, api_entry=entry, subtitle=subtitle, device_sales=sales,
                        mirror_sales=mirror_sales, local_sales=local_sales)
        if (name, logo) == (_current.name, _current.logo):
            return replace(_current, **settings)
        return Brand(**settings, **checked(dict(name=name, logo=logo)))

    def take(self, brand: Brand, actor: str, place: str, reset: bool = False):
        self.write(self.cloud.local, brand, actor, place, reset or (brand == DEFAULT and _current.sales == brand.sales))
        self.load(brand.custom_subtitle)
        if self.pending:
            self.db.run("DELETE FROM meta WHERE key=?", PENDING)
            self.pending = False

    def save_own(self, actor: str, items: Optional[dict], seen: Optional[dict] = None) -> dict:
        """Local installations save here. Connected sites apply the confirmed brand."""
        identity = self.own()
        items = items if items is None else checked(items)   # no need to ask about these
        seen = {k: v for k, v in (seen or {}).items() if k in (items or {})}
        from server import site_relay
        with self.lock:   # a minute job's older answer must not come after this one
            if config.standalone():
                old = self.read(identity.name, identity.instance) or DEFAULT
                new = replace(old, **(items if items is not None else dict(name="", logo="")))
                if clash := self.clashes(identity, old, new, seen):
                    exc = Changed(clash, old)
                    exc.now = self.view(identity)
                    raise exc
                self.take(new, actor, "mirror", reset=items is None)
                return self.view(identity)
            local_logo = None
            if config.self_managed():
                if items is None:
                    local_logo = ""
                elif "logo" in items:
                    local_logo = items.pop("logo")
                    old = self.read(identity.name, identity.instance) or DEFAULT
                    new = replace(old, logo=local_logo)
                    if "logo" in seen and (clash := self.clashes(identity, old, new, {"logo": seen.pop("logo")})):
                        exc = Changed(clash, old)
                        exc.now = self.view(identity)
                        raise exc
                    if not items:
                        self.take(new, actor, "mirror")
                        return self.view(identity)
            away = CloudError("PRIMARY_UNREACHABLE", "无法连接主站，请稍后重试。", 503)
            try:
                now = site_relay.site_brand()   # says within a second when nobody is there
                message = dict(op=SAVE, by=actor, items=items, seen=seen)
                if items is None:
                    message = dict(op=SAVE, by=actor, brand=None)
                elif "more" not in now:
                    message = dict(op=SAVE, by=actor, brand=self.whole(identity, self.answer(now), items, seen))
                reply = site_relay.site_brand_save(message)
                refused, changed = reply.get("refused"), reply.get("changed")
                brand = None if refused else self.answer(reply)
            except CloudError as exc:
                if exc.code in ("BRAND_CHANGED", "PRIMARY_OLDER"):
                    raise
                raise away from None
            except Exception:
                raise away from None
            if refused:
                refuse(str(refused[1]), str(refused[0]))
            if changed:
                self.take(brand, "primary", "main")
                exc = Changed(changed, brand)
                exc.now = self.view(identity)
                raise exc
            if local_logo is not None:
                brand = replace(brand, logo=local_logo)
            self.take(brand, actor, "mirror", items is None)
        return self.view(identity)

    def whole(self, identity, old: Brand, items: dict, seen: dict) -> Optional[dict]:
        """The same change for a primary one version behind, which takes only a whole brand and compares nothing."""
        new = replace(old, **items)
        self.take(old, "primary", "main")
        clash = self.clashes(identity, old, new, seen)
        if clash:
            exc = Changed({k: v if v["place"] == "mirror" else dict(v, by="") for k, v in clash.items()}, old)
            exc.now = self.view(identity)
            raise exc
        if new.logo and not new.name:
            raise CloudError("PRIMARY_OLDER", "主站升级中，请填写名称或稍后重试。", 409)
        # The old primary requires the name but will preserve an omitted logo.
        if not new.name:
            return None
        return dict(name=new.name) | (dict(logo=new.logo) if "logo" in items else {})

    def sync(self) -> bool:
        """A mirror's minute job. Any failure keeps the brand it has: a missing name must never be an outage."""
        if config.standalone() or self.cloud.primary or not self.cloud.local:
            return False
        from server import site_relay   # it needs the channels' modules, and those need this one for their wording
        try:
            with self.lock:
                self.take(self.answer(site_relay.site_brand()), "primary", "main")
        except Exception as exc:
            return False
        return True



class BrandInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Optional[StrictStr] = None
    logo: Optional[StrictStr] = None
    seen: Optional[dict[str, StrictStr]] = None

    @model_validator(mode="after")
    def something(self):
        if not self.data():
            raise ValueError("nothing to change")
        return self

    def data(self) -> dict:
        """The items that were sent. An empty one restores the default."""
        return {k: getattr(self, k) or "" for k in ITEMS if k in self.model_fields_set}










def changed(exc: Changed) -> JSONResponse:
    """What is stored now, and who changed it, for the page to show."""
    return JSONResponse(exc.now | dict(error_code=exc.code, error_msg=exc.msg, changed=exc.items), status_code=exc.status,
                        headers={"Cache-Control": "private, no-store"})


INPUT_PATHS = ("/v1/settings/site-brand",)


def picture(brand: Brand, cache: str) -> Response:
    if not brand.logo:
        raise HTTPException(404)
    body, mime = brand.logo_file()
    return Response(body, media_type=mime, headers={"Cache-Control": cache, "X-Content-Type-Options": "nosniff"})


def router(app) -> APIRouter:
    r = APIRouter()
    own, = INPUT_PATHS

    def admin(user=Depends(app.admin_auth)):
        return app.pool_actor(user) or "admin"


    # a mirror's admins, for the site they are on: no request names one
    @r.get(own, dependencies=[Depends(admin)])
    def own_brand():
        if not getattr(app.db, "brands", None):   # as admin_page: a database opened without init_db
            raise CloudError("NO_SITE_BRAND", "本站不支持品牌设置。", 404)
        identity = app.db.brands.own()
        app.db.brands.sync()   # start from what the primary has now
        return app.db.brands.view(identity)

    @r.put(own)
    def save_own(body: BrandInput, actor=Depends(admin)):
        try:
            return app.db.brands.save_own(actor, body.data(), body.seen)
        except Changed as exc:
            return changed(exc)

    @r.delete(own)
    def reset_own(actor=Depends(admin)):
        return app.db.brands.save_own(actor, None)

    @r.get(LOGO_PATH, include_in_schema=False)
    def logo():
        """Shown before sign-in, like the product shot. The page asks for it with the time of the last change."""
        return picture(current(), "public, max-age=3600")

    return r


# ---- pages
OURS = "ROAN OS"
_WORDMARK = '<b class="wordmark">ROAN OS</b>'


def runtime_page(html: str, brand: Optional[Brand] = None) -> str:
    """Pages translated in the browser need their original Chinese keys for every language switch."""
    brand = brand or current()
    if brand.custom_subtitle and "<title>授权 ROAN IDE" in html:  # i18n-skip
        # A customer's words must not become translation keys. Keep the authorization action translatable.
        label = f"{escape(brand.name or OURS)} · {escape(brand.custom_subtitle)}"
        html = html.replace(f'<div class="brand">{OURS} · {SUBTITLE}</div>', f'<div class="brand" data-i18n-skip>{label}</div>', 1)
        html = html.replace(f" · {OURS} · {SUBTITLE}</title>", "</title>", 1)
        html = html.replace(f" · {SUBTITLE}</title>", "</title>", 1)
    if not brand.custom:
        return html
    return html.replace("<head>", f'<head><meta name="ar-brand" content="{escape(brand.name)}">', 1)


def localized_page(html: str) -> str:
    """After i18n.page: only text and accessibility labels, never scripts, addresses or file names."""
    brand = current()
    if not brand.custom:
        return html
    html = html.replace("ROAN <span>IDE</span>", "<span>IDE</span>")

    def one(m):
        if m[3] is not None:
            return brand.text(m[3])
        return m[1] if m[2] else i18n._ATTR.sub(lambda a: a[1] + brand.text(a[2]) + a[3], m[1])
    return i18n._TEXT.sub(one, html)


def logo_url(brand: Brand) -> str:
    return f"{LOGO_PATH}?v={mark(brand.logo)}" if brand.logo else ""


def page(html: str, brand: Optional[Brand] = None) -> str:
    """Set title and wordmarks before first paint. $t handles all other translated text."""
    brand = brand or current()
    if brand == DEFAULT:
        return html
    html = runtime_page(html, brand)
    name = escape(brand.name or OURS)
    image = f'<img class="brandLogo" src="{logo_url(brand)}" alt="">' if brand.logo else ""
    classes = " ".join(k for k, on in (("branded", brand.custom), ("loginSimple", brand.simple)) if on)
    if classes:
        html = html.replace('<html lang="zh-CN">', f'<html lang="zh-CN" class="{classes}">', 1)
        html = re.sub(r'<figure class="lgShot">.*?</figure>', "", html, flags=re.S)
    if brand.custom:
        html = re.sub(r"<title>.*?</title>", lambda _: f"<title>{name}</title>", html, count=1)
    elif brand.custom_subtitle:
        html = html.replace(f"<title>{OURS} · {SUBTITLE}</title>",
                            f"<title data-i18n-skip>{OURS} · {escape(brand.custom_subtitle)}</title>", 1)
    wordmark = f'<b class="wordmark" data-i18n-skip title="{name}">{name}</b>' if brand.custom else _WORDMARK
    html = html.replace(_WORDMARK, image + wordmark)
    subtitle = f"<span>{SUBTITLE}</span>"
    if brand.custom_subtitle:
        subtitle = f"<span data-i18n-skip>{escape(brand.custom_subtitle)}</span>"
        html = html.replace(f"<span>{SUBTITLE}</span>", subtitle, 1)
        headline = " ".join(f"<span>{part.strip()}</span>" for part in TAGLINE)
        html = html.replace(headline, subtitle, 1)
    if brand.custom or brand.custom_subtitle:
        html = html.replace(f'<span>{"<wbr>".join(TAGLINE)}</span>', subtitle, 1)
    if brand.simple:
        block = f'<div class="lgBrand">{image}<b data-i18n-skip>{name}</b>{subtitle}</div>'
        html = html.replace('<div class="lgMain">', '<div class="lgMain">' + block, 1)
    return html


WAIT_PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="3"><title>站点准备中</title></head>
<body style="margin:0;min-height:100vh;display:grid;place-items:center;font:16px/1.6 system-ui,sans-serif;color:#6b7280">
<p>站点准备中</p></body></html>"""


# ---- 文档中心
_NAME_IMAGES = {"c0_three", "ide_dl", "i1_login", "i4_done", "i5_auth",   # pictures that show our name in the text, or our address
                "c2_add2", "e1_done", "e1_top", "e4_code", "e6_task", "f2_connect", "n_std", "x_batch", "x_cursor",
                "i2_home"}   # the other supplier screenshots keep their names
# pictures with our name in the top bar only: <name>_plain.webp is without it (docs/manual/build.py TOPBAR)
_PLAIN_IMAGES = ("c2_add0", "h2_pool", "n_nav")


def _figures(html: str, names: set) -> str:
    for name in names:
        # the caption stays: it often holds the steps
        html = re.sub(rf'<figure[^>]*><img src="img/{name}\.webp"[^>]*>(?:<figcaption>(.*?)</figcaption>)?</figure>',
                      lambda m: f"<p>{m[1]}</p>" if m[1] else "", html)
    # what stood beside a removed picture takes the whole line
    return re.sub(r'<div class="row" style="[^"]*">(?=<div class="side">)', '<div class="row">', html)




def documents(body: bytes, *, manual: bool = True) -> bytes:
    """An index of 文档中心 (the manual, or the API guides) in this site's words."""
    brand = current()
    if not brand.custom:
        return body
    book = json.loads(body)

    def words(value, key=""):
        if isinstance(value, list):
            return [words(v, key) for v in value]
        if isinstance(value, dict):
            return {k: words(v, k) for k, v in value.items()}
        if not isinstance(value, str) or key not in {"html", "title", "english", "lead", "note", "toc", "links"}:
            return value
        if key == "links" and value.startswith(("http", "#", "/")):
            return value
        if key == "html":
            value = re.sub(r'src="img/(' + "|".join(_PLAIN_IMAGES) + r')\.webp"', r'src="img/\1_plain.webp"', value)
            value = _figures(value, _NAME_IMAGES)
        return localized_page(value)

    return json.dumps(words(book), ensure_ascii=False).encode()


def shell_script(script: str) -> str:
    """connect.sh prints and writes the name inside quotes: leave out what a shell or YAML would act on."""
    brand = current()
    safe = re.sub(r"[`$\\!#:%]", "", brand.name).strip()
    return replace(brand, name=safe or "团队").text(script) if brand.custom else script
