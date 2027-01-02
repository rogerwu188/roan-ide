"""Site-wide R2 grants. The primary owns policy. A mirror caches only public metadata."""
import asyncio
from datetime import date
from decimal import Decimal, InvalidOperation
import json
import re
import threading
import time
from typing import Literal
import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictFloat, StrictInt, StrictStr

from common import config
from common.object_store import StorageError
from server import attachment_store, cloud_space as cs, cloud_r2 as r2, mirror_storage as ms, site_relay, storage_health, site_identity as sites

TB = 10**12
MAX_TB = (2**63 - 1) // TB
SCHEMA = """
CREATE TABLE IF NOT EXISTS cloud_cache(
 site TEXT, instance TEXT, synced_at TEXT, until_day TEXT, request TEXT,
 declined TEXT, PRIMARY KEY(site,instance));
CREATE TABLE IF NOT EXISTS cloud_audit(
 id INTEGER PRIMARY KEY, site TEXT, action TEXT, actor TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS cloud_notice_reads(
 id TEXT, member_id TEXT, seen TEXT, PRIMARY KEY(id,member_id));
"""


def amount(value, minimum=0):
    if type(value) is not int or not minimum <= value <= MAX_TB:
        raise cs.CloudError("BAD_CAPACITY", "容量须为整数，单位为 TB。", 400)
    return value




def _json(value):
    return json.dumps(value, ensure_ascii=False) if value is not None else None


def _load(value):
    return json.loads(value) if value else None


def local_identity(app):
    # A managed deployment must prove its registration. Never interpret an invalid
    # mirror mount as main, even if the HTTP Host header says otherwise.
    # local_site checks the original identity before looking for a new installation's credentials.
    if config.standalone():
        from server import site_link_client
        return site_link_client.local_identity()
    if config.self_managed() or config.ENV_FILE.parent.parent == ms.ROOT:
        return sites.local_site(app.PRIMARY_HOST)
    if app.primary_site() and not config.get("AGENT_RUNTIME_PROJECT").startswith("pool-"):
        return sites.Site("main", app.PRIMARY_HOST, "main")
    return None


class Control:
    def __init__(self, app):
        self.app, self.db = app, app.db
        self.local = local_identity(app)
        self.scope = self.local.name if self.local else "unassigned"
        self.primary = bool(self.local and self.local.name == "main")
        self.lock = threading.RLock()
        self.store_lock = threading.Lock()
        self.last_attempt = float("-inf")
        self.client = self.store = None
        self.store_error = None
        self.r2_pending = self.primary and r2.pending(self.db).exists()
        if self.r2_pending:
            self.store_error = attachment_store.PENDING_TEXT
            self.refresh_r2()
        elif self.primary or config.self_managed():
            try:
                self.bind(r2.read(self.db))
            except cs.CloudError as exc:
                self.store_error = exc.msg

    def bind(self, store):
        if self.r2_pending:
            if not store or not store.tested_at or store.error:
                return
            try:
                r2.pending(self.db).unlink(missing_ok=True)
            except OSError:
                raise cs.CloudError("STORE_UNREACHABLE", attachment_store.PENDING_TEXT, 503) from None
        self.client = store.client() if store else None
        self.store = store
        self.store_error = None
        self.r2_pending = False

    def refresh_r2(self):
        """Only degraded takeovers watch for a replacement. Never wait on a running admin probe."""
        if self.r2_pending and self.store_lock.acquire(blocking=False):
            try:
                if self.r2_pending and (store := r2.replacement(self.db)):
                    self.bind(store)
            except cs.CloudError:
                pass
            finally:
                self.store_lock.release()
        return self.r2_pending

    def require_primary(self):
        if not self.primary or local_identity(self.app) != self.local:
            raise cs.CloudError("PRIMARY_ADMIN_ONLY", "仅主站管理员可操作", 403)

    def require_storage_owner(self):
        # A customer may administer their own object store, never platform grants.
        if not (config.self_managed() and self.local and self.local == local_identity(self.app)):
            self.require_primary()




    def audit(self, actor, action, site="main"):
        self.db.run("INSERT INTO cloud_audit(site,action,actor,at) VALUES(?,?,?,?)",
                    site, action, actor, self.app.now())


    def store_view(self):
        result = r2.public(self.store)
        if self.store_error:
            result["error"] = self.store_error
        return result

    def change_store(self, actor, action, candidate=None):
        self.require_storage_owner()
        # Network probes do not hold SQLite's lock, nor block the relay/heartbeat.
        with self.store_lock:
            if self.r2_pending and action != "save":
                raise cs.CloudError("STORE_UNREACHABLE", attachment_store.PENDING_TEXT, 503)
            current = self.store
            if action == "test" and not current:
                raise cs.CloudError("STORE_UNREACHABLE", "尚未配置 R2", 409)
            replacing = current and candidate and (
                candidate.origin != current.origin or candidate.bucket != current.bucket)
            if action == "delete" or replacing:
                if (self.db.one("SELECT 1 FROM cloud_objects LIMIT 1")
                        or (current and r2.occupied(current))):
                    raise cs.CloudError("STORE_IN_USE", "仍有站点存有文件或上传中的分段", 409)
                files = self.app.storage_conf()["prefix"] + "/"
                if current and (attachment_store.used(self.db, attachment_store.CLOUD) or r2.occupied(current, files)):
                    raise cs.CloudError("STORE_IN_USE", "仍有附件或成果存放在此存储", 409)
            if action != "delete":
                store = candidate or current
                try:
                    r2.probe(store, self.scope)
                except cs.CloudError as exc:
                    if action == "test":
                        failed = current.tested(self.app.now(), exc.msg)
                        r2.write(self.db, failed)
                        self.bind(failed)
                    raise
                candidate = store.tested(self.app.now())
            with self.lock:
                r2.write(self.db, candidate)
                self.bind(candidate)
                self.audit(actor, "store_" + action)
                return {"store": self.store_view()}

    def place_attachments(self, actor, where):
        """Where new attachments and outputs of every site go. Tested first; nothing changes when the test fails."""
        # A self-managed site's local/S3 choice comes from its server configuration.
        self.require_primary()
        with self.store_lock:
            if attachment_store.forced():
                raise cs.CloudError("ATTACHMENTS_FORCED", "服务器环境变量已固定使用原存储，请先移除该设置", 409)
            if where == attachment_store.CLOUD:
                if not self.store:
                    raise cs.CloudError("STORE_UNREACHABLE", "尚未配置 R2", 409)
                r2.probe(self.store, self.scope)
            else:
                problem = attachment_store.probe_origin(self.app)
                if problem:
                    raise cs.CloudError("ORIGIN_TEST_FAILED", problem, 502)
            with self.lock, self.db.conn.transaction():
                attachment_store.choose(self.db, where)
                self.audit(actor, "attachments_" + where)
        storage_health.changed(self.app)
        return {"attachments": attachment_store.choice(self.db)}




    def settings(self):
        if config.self_managed():
            self.require_storage_owner()
            return {"store": self.store_view(), "attachments": attachment_store.choice(self.db), "sites": []}
        raise PermissionError

    def cache(self):
        if not self.local:
            return {}
        return self.db.one("SELECT * FROM cloud_cache WHERE site=? AND instance=?",
                           self.scope, self.local.instance) or {}


    def sync(self):
        # Quotas arrive with the verified plan. Storage settings are local.
        return False

    def request(self, actor, tb, note):
        raise cs.CloudError("STORAGE_LOCAL", "请联系管理员", 403)

    def events(self):
        """Generate notices only for the current site. Never create public project inbox tickets."""
        events = []
        cache = self.cache()
        declined = _load(cache.get("declined"))
        if declined:
            events.append(("declined", self.scope, declined["at"], "云空间申请未通过", declined["note"]))
        return [dict(id=cs.NOTICE_PREFIX + uuid.uuid5(uuid.NAMESPACE_URL, repr((kind, site, at))).hex,
                     type=kind, site=site, at=at, title=title, message=msg)
                for kind, site, at, title, msg in events]

    def notices(self, member):
        result = []
        for event in self.events():
            row = self.db.one("SELECT seen FROM cloud_notice_reads WHERE id=? AND member_id=?",
                              event["id"], member)
            result.append(dict(id=event["id"], kind="inbox", system=True, arrived=event["at"],
                               seen=row["seen"] if row else None, submitter="云空间", display_name=event["site"],
                               title=event["title"], prompt=event["message"], links=[], can_close=False))
        return result

    def view(self, admin):
        if admin:
            self.sync()
        with self.lock:
            space = cs.space_view(self.db, admin=True, now_fn=self.app.now) if admin else cs.get_space(self.db)
            cache = self.cache()
            view = dict(quota_bytes=space["quota_bytes"], used_bytes=space["used_bytes"],
                        state=space["state"], until=cache.get("until_day"))
            if admin:
                view.update(projects=[dict(project=r["project"], used_bytes=r["bytes"], files=r["files"])
                                      for r in space["by_project"]], reserved_bytes=space["reserved_bytes"],
                            alerts=space["alerts"] + self.events(), request=_load(cache.get("request")),
                            synced_at=cache.get("synced_at"))      # its price: the main site's business
            return view

    def reap(self):
        if self.client:
            cs.reap_stale(self.db, self.scope, self.app.now)


async def periodic(operation, seconds):
    """Keep slow R2 deletes independent of grant refreshes and lease maintenance."""
    while True:
        try:
            await asyncio.to_thread(operation)
        except Exception as exc:
            print(f"cloud {operation.__name__} failed: {type(exc).__name__}", flush=True)
        await asyncio.sleep(seconds)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")






class Note(Input):
    note: StrictStr = Field(default="", max_length=1000)


class Application(Note):
    tb: StrictInt


class Place(Input):
    store: Literal["cloud", "origin"]


class Storage(Input):
    endpoint: StrictStr | None = None
    account_id: StrictStr | None = None
    bucket: StrictStr
    access_key_id: SecretStr
    secret_access_key: SecretStr


def router(app):
    r = APIRouter(prefix="/v1/settings/cloud-storage")

    def admin(user=Depends(app.admin_auth)):
        cs.control(app.db).require_storage_owner()
        return app.pool_actor(user)

    @r.get("")
    def settings(actor=Depends(admin)):
        return app.db.cloud.settings()

    @r.put("/store")
    def configure(body: Storage, actor=Depends(admin)):
        store = r2.Store.parse(dict(endpoint=body.endpoint, account_id=body.account_id, bucket=body.bucket,
                                    access_key_id=body.access_key_id.get_secret_value(),
                                    secret_access_key=body.secret_access_key.get_secret_value()))
        return app.db.cloud.change_store(actor, "save", store)

    @r.post("/test")
    def test(actor=Depends(admin)):
        return app.db.cloud.change_store(actor, "test")

    @r.delete("/store")
    def remove(actor=Depends(admin)):
        return app.db.cloud.change_store(actor, "delete")

    @r.put("/attachments")
    def attachments(body: Place, actor=Depends(admin)):
        return app.db.cloud.place_attachments(actor, body.store)




    return r
