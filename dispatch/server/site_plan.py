"""Read-only mirror plan. A disconnect keeps the last verified plan for this installation."""
import asyncio
import json
import time
from datetime import datetime, timezone

from fastapi import Depends, HTTPException

from common import audit_log
from server import login_links, mirror_storage, site_relay, site_identity as sites, upgrade_alert
from server.ha_gate import uptime

REASONS = {
    "site_offline": ("与主站失去连接，已暂停接收新任务，请检查连接和激活状态。",
                     "New tasks paused. Check the primary connection and activation."),
    "site_paused": ("已暂停接收任务", "New tasks paused"),
    "site_limit": ("已达 {0} 台终端上限，该机器暂停接收任务。请联系平台增加台数。",
                   "Machine limit reached ({0}). Contact support to increase capacity."),
}
LABELS = {"site_offline": REASONS["site_offline"][0], "site_paused": REASONS["site_paused"][0],
          "site_limit": "已达终端数量上限"}


def words(code, db):
    return tuple(s.format(db.plan.limit) for s in REASONS[code])


def admission(db):
    plan = getattr(db, "plan", None)
    if getattr(plan, "moved", False):
        if not plan.cached or uptime() >= plan.moved_deadline:
            return "site_offline"
        if plan.paused:
            return "site_paused"
    elif getattr(plan, "remote", False):
        # Hosted plans pause dispatch (block), not submission to the queue.
        # Only the prepaid balance observer owns their outage deadline.
        if mirror_storage.remote_hosted():
            return "site_offline" if not plan.link or plan.link.retired or not plan.cached else None
        if not plan.link or plan.link.offline() or not plan.cached:
            return "site_offline"
        if plan.paused:
            return "site_paused"


def block(db, host):
    if reason := admission(db):
        return reason
    if db.plan.paused:
        return "site_paused"
    if db.plan.hosts is not None and host not in db.plan.hosts:
        return "site_limit"


def terminals(db):
    # workers.created_at survives reconnects. No heartbeat filter or editable machine number.
    return [row["host"] for row in db.all("""
        WITH revoked AS (SELECT worker_id FROM worker_tokens GROUP BY worker_id
                         HAVING SUM(revoked_at IS NULL)=0)
        SELECT w.host FROM workers w LEFT JOIN revoked r ON r.worker_id=w.id
        WHERE r.worker_id IS NULL AND COALESCE((SELECT state FROM pool_audit p
          WHERE p.host=w.host ORDER BY id DESC LIMIT 1),'public')!='removed'
        GROUP BY w.host ORDER BY MIN(w.created_at), MIN(w.rowid)""")]


def reallocate(db):
    if db.plan.site:
        db.conn.after_commit(lambda: db.plan.allocate(db))


def heartbeat(app, link):
    """Public aggregate only. Never forward HA text, local paths or machine identifiers."""
    from server import releases, storage_health
    ha = app.ha_status()
    warnings = []
    if ha and (ha["standby"] != "standby" or ha.get("warning")):
        warnings.append("standby")
    if storage_health.down(app):
        warnings.append("storage")
    if link.clock_error:
        warnings.append("clock")
    version = releases.clean(app.current_version()["version"])
    commit = app.current_release_info()["short"]
    return dict(online=sum(h["online"] for h in app.slot_hosts().values()), healthy=not app.shutting_down(),
                alerts=warnings, commit=commit, **({"version": version} if version else {}))


class Plan:
    def __init__(self):
        self.site = self.limit = self.hosts = self.loop = self.wake = None
        self.remote = self.moved = False
        self.moved_last = self.moved_deadline = 0
        self.link = None
        self.paused = False
        self.connected = 0
        self.next_reconciliation = 0.0
        self.cached = None

    def allocate(self, db):
        machines = terminals(db)
        hosts = None if self.limit is None else frozenset(machines[:self.limit])
        if self.hosts != hosts:
            self.hosts = hosts
            db.lease_wakeup.notify()
        if self.connected != len(machines):
            self.connected = len(machines)
            if self.loop and not self.loop.is_closed():
                self.loop.call_soon_threadsafe(self.wake.set)

    @property
    def last_seen(self):
        if self.moved_last:
            return datetime.fromtimestamp(self.moved_last, timezone.utc).isoformat()
        if self.link and self.link.last:
            return datetime.fromtimestamp(self.link.last, timezone.utc).isoformat()
        return None

    def connection(self, db, online):
        if getattr(self, "_online", None) == online:
            return
        with db.conn.transaction():
            previous = db.one("SELECT platform FROM audit_state")["platform"]
            if previous != online:
                db.run("UPDATE audit_state SET platform=?", int(online))
                audit_log.append(db.conn, "platform.connect" if online else "platform.disconnect",
                                 "platform", previous, int(online), who=audit_log.SYSTEM)
        self._online = online

    def moved_connection(self, db, cached):
        # An imported hosted plan alone is not a new 24-hour lease. Only a
        # verified answer from the original book can start or renew the grace.
        from server.site_link_client import DAY
        self.moved = True
        key = "moved_last:" + self.site.instance
        now = time.time()
        if cached:
            row = db.one("SELECT value FROM meta WHERE key=?", key)
            self.moved_last = float(row["value"]) if row else 0
        else:
            self.moved_last = now
            db.run("INSERT OR REPLACE INTO meta VALUES(?,?)", key, str(now))
        elapsed = now - self.moved_last
        self.moved_deadline = uptime() + DAY - elapsed if self.moved_last and 0 <= elapsed < DAY else 0

    def apply(self, db, reply, *, cached=False):
        fields = {"site", "hostname", "instance", "quantity", "paused", "until", "revision", "cloud_tb"}
        moved = mirror_storage.moved_site()
        if moved:
            reply = {k: v for k, v in reply.items() if k in fields}
        if set(reply) != fields:
            raise ValueError("incomplete plan")
        if sites.Site(reply["site"], reply["hostname"], reply["instance"]) != self.site:
            raise ValueError("wrong installation")
        limit, paused = reply["quantity"], reply["paused"]
        if (limit is not None and (type(limit) is not int or limit < 1)) or type(paused) is not bool:
            raise ValueError("invalid plan")
        if self.site.name == "samplesite":
            limit, paused = None, False
        with db.conn.transaction():
            if moved:
                self.moved_connection(db, cached)
            if self.remote and not mirror_storage.remote_hosted() and self.cached != reply:
                from server import cloud_space, cloud_control
                quota = reply["cloud_tb"] * cloud_control.TB
                if quota or (self.cached and self.cached["cloud_tb"]):
                    cloud_space.set_space(db, quota, "active" if quota else "readonly", site=self.site.name)
            if not cached:
                self.connection(db, True)
                if self.cached != reply:
                    audit_log.append(db.conn, "settings.plan", "site", after="modified", who=audit_log.SYSTEM)
                if self.paused != paused:
                    audit_log.append(db.conn, "platform.pause" if paused else "platform.resume",
                                     "platform", int(self.paused), int(paused), who=audit_log.SYSTEM)
            if self.cached != reply and not cached:
                db.run("INSERT OR REPLACE INTO meta VALUES(?,?)", "site_plan:" + self.site.instance, json.dumps(reply))
            changed = self.paused != paused
            self.cached, self.limit, self.paused = reply, limit, paused
            self.allocate(db)
            if changed:
                db.lease_wakeup.notify()

    async def start(self, app):
        site = sites.local_site(app.PRIMARY_HOST)
        if not site or site.name == "main":
            return
        self.site = site
        self.loop, self.wake = asyncio.get_running_loop(), asyncio.Event()
        row = app.db.one("SELECT value FROM meta WHERE key=?", "site_plan:" + site.instance)
        if row:
            self.apply(app.db, json.loads(row["value"]), cached=True)
        else:
            self.allocate(app.db)
        if mirror_storage.moved_site():
            self.moved = True
            return asyncio.create_task(self.refresh_moved(app))
        ready = asyncio.Event()
        task = asyncio.create_task(self.run(app, ready))
        await ready.wait()
        return task

    async def refresh_moved(self, app):
        from server import site_migration
        while site_migration.TARGET_PENDING:
            await asyncio.sleep(1)
        while True:
            try:
                reply = await asyncio.to_thread(site_relay._exchange, dict(op="site_plan"), 4096, 5)
                self.apply(app.db, reply)
                await asyncio.to_thread(upgrade_alert.report, app)
            except (OSError, ValueError, TypeError, KeyError):
                self.connection(app.db, False)  # retain the last verified plan for up to a day
            await asyncio.sleep(60)

    async def run(self, app, ready):
        while True:
            writer = None
            try:
                self.wake.clear()
                if sites.local_site(app.PRIMARY_HOST) != self.site:
                    raise ValueError("registration changed")
                connected = self.connected
                if self.remote and not mirror_storage.remote_hosted():
                    # License allocation includes enrolled machines. Only live hosts count as online.
                    connected = app.db.one("SELECT COUNT(DISTINCT host) AS n FROM workers WHERE last_heartbeat_at>=?",
                                           app.now(-app.WORKER_ONLINE_SECONDS))["n"]
                message = dict(op="site_plan", connected=connected)
                if mirror_storage.remote_hosted():
                    message["health"] = await asyncio.to_thread(heartbeat, app, self.link)
                reply, reader, writer = await asyncio.wait_for(site_relay.fetch_models(message), 3)
                self.apply(app.db, reply)
                ready.set()
                await asyncio.to_thread(upgrade_alert.report, app)
                # Main closes this watch after a change. Inventory edits also trigger a fresh exchange.
                tasks = [asyncio.create_task(reader.read(1)), asyncio.create_task(self.wake.wait())]
                try:
                    await asyncio.wait(tasks, timeout=60, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
            except Exception:
                self.connection(app.db, False)
                ready.set()
                await asyncio.sleep(3)
            finally:
                if writer:
                    writer.close()


def mount(app):
    @app.app.get("/v1/plan", dependencies=[Depends(app.admin_auth)])
    def get():
        plan = app.db.plan
        if not plan.site:
            raise HTTPException(404)
        if not plan.cached:
            raise HTTPException(503)
        # What the plan holds. Prices and terms are in the contract and on the main site, not here (2026-12-25).
        extra = {}
        if (plan.remote and not mirror_storage.remote_hosted()) or plan.moved:
            extra.update(offline=bool(admission(app.db) == "site_offline"),
                         clock_warning=bool(plan.link and plan.link.clock_error))
        return {k: plan.cached[k] for k in ("site", "quantity", "paused", "cloud_tb")} | dict(
            connected=plan.connected, **extra, contact=login_links.link("ROAN_SIGNUP_URL"))
