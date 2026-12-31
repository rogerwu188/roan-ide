"""One signed inbound URL per automation. Delivery is durable until the receiving IDE acknowledges it."""
import asyncio
import json
import time

from fastapi import APIRouter, Depends, Request, Response

from server import ide_cloud as api, ide_hook_signatures as signatures, key_vault

ROOT = "/v1/connector"
HOOKS = ROOT + "/webhooks"
WINDOW = 60
RATE = 60
LIMIT = 256 * 1024
PENDING = 256
TTL = 7 * 86400
SUPPORTED = json.dumps(signatures.ADAPTERS)
SCHEMA = """
CREATE TABLE IF NOT EXISTS ide_hooks(
 id TEXT PRIMARY KEY, owner TEXT, project TEXT, bot TEXT, automation TEXT, adapter TEXT, site TEXT,
 nonce BLOB, cipher BLOB, address TEXT UNIQUE, expires TEXT, state TEXT, epoch INTEGER, minute INTEGER,
 requests INTEGER, operation TEXT, UNIQUE(owner,operation));
CREATE TABLE IF NOT EXISTS ide_hook_operations(
 owner TEXT, operation TEXT, hook TEXT, epoch INTEGER, PRIMARY KEY(owner,operation));
CREATE TABLE IF NOT EXISTS ide_deliveries(
 id TEXT PRIMARY KEY, hook TEXT, delivery TEXT, digest TEXT, event TEXT, payload TEXT, arrived TEXT, expires TEXT,
 acked TEXT, UNIQUE(hook,delivery), UNIQUE(hook,digest));
CREATE INDEX IF NOT EXISTS ide_delivery_retention ON ide_deliveries(expires);
CREATE INDEX IF NOT EXISTS ide_delivery_queue ON ide_deliveries(hook,acked,arrived);
"""


def seal(s, uid, hook, value):
    site = s.agent_key_site()
    exists = s.db.one("SELECT 1 FROM ide_hooks WHERE site=? UNION ALL SELECT 1 FROM agent_key_secrets WHERE site=? LIMIT 1",
                      site, site)
    try:
        return key_vault.encrypt(s.agent_key_db_path(), site, uid, "hook:" + hook, value, create=not exists)
    except key_vault.KeyVaultUnavailable:
        api.check(False, 503, "vault_unavailable")


def secret(s, row):
    try:
        return key_vault.decrypt(s.agent_key_db_path(), row["site"], row["owner"], "hook:" + row["id"],
                                 key_vault.ALG, row["nonce"], row["cipher"])
    except key_vault.KeyVaultUnavailable:
        api.check(False, 503, "vault_unavailable")


def credential(adapter, data):
    if adapter == "linear" or "secret" in data:
        value = api.field(data, "secret", 1024)
        api.check(len(value) >= 16)
        return value
    return api.token()


def cleanup(s):
    s.db.run("""DELETE FROM ide_hook_operations WHERE hook IN
                (SELECT id FROM ide_hooks WHERE expires<=? LIMIT 100)""", s.now())
    s.db.run("DELETE FROM ide_hooks WHERE id IN (SELECT id FROM ide_hooks WHERE expires<=? LIMIT 100)", s.now())
    s.db.run("DELETE FROM ide_deliveries WHERE rowid IN (SELECT rowid FROM ide_deliveries WHERE expires<=? LIMIT 512)",
             s.now())


def router(s):
    r = APIRouter(route_class=api.PrivateRoute)
    auth = Depends(api.member(s))

    def get(who, hook):
        row = s.db.one("SELECT * FROM ide_hooks WHERE owner=? AND id=? AND expires>?", who["uid"], hook, s.now())
        api.check(row and row["adapter"] in signatures.ADAPTERS and api.access(s, who, row["project"]),
                  404, "hook_not_found")
        return row

    def url(request, row):
        return api.origin(s, request) + "/v1/hooks/" + row["address"]

    def view(request, row, reveal=False):
        pending = s.db.one("SELECT count(*) n FROM ide_deliveries WHERE hook=? AND acked IS NULL AND expires>?",
                           row["id"], s.now())["n"]
        item = dict(hookId=row["id"], botId=row["bot"], automationId=row["automation"], project=row["project"],
                    url=url(request, row), state=row["state"], adapter=row["adapter"], epoch=row["epoch"],
                    expiresAt=row["expires"], pendingCalls=pending, keyGeneration=row["epoch"], hostGen=1,
                    previousKeyExpiresAt=None, lastCall=None)
        if reveal and row["adapter"] in ("github", "generic"):
            item["secret"] = secret(s, row)
        return item

    @r.get(ROOT)
    def capabilities(who=auth):
        return dict(version=1, adapters=signatures.ADAPTERS, maxBytes=LIMIT, retentionSeconds=TTL)

    @r.post(HOOKS)
    def create(request: Request, who=auth, data=Depends(api.body)):
        uid, project, bot = who["uid"], api.field(data, "project"), api.field(data, "botId")
        automation = api.field(data, "automationId") if data.get("automationId") is not None else None
        op = api.field(data, "operationId")
        adapter = data.get("adapter", "generic")
        api.check(adapter in signatures.ADAPTERS)
        with s.db.conn.transaction():
            api.check(api.access(s, who, project), 403, "forbidden")
            old = s.db.one("SELECT * FROM ide_hooks WHERE owner=? AND operation=?", uid, op)
            if old:
                api.check((old["project"], old["bot"], old["automation"], old["adapter"]) ==
                          (project, bot, automation, adapter) and old["epoch"] == 1, 409, "operation_conflict")
                return view(request, get(who, old["id"]), True)
            api.check(s.db.one("""SELECT count(*) n FROM ide_hooks WHERE owner=? AND expires>?
                      AND adapter IN (SELECT value FROM json_each(?))""", uid, s.now(), SUPPORTED)["n"] < 100,
                      429, "hook_limit")
            hook = api.token()
            nonce, cipher = seal(s, uid, hook, credential(adapter, data))
            s.db.run("INSERT INTO ide_hooks VALUES(?,?,?,?,?,?,?,?,?,?,?,'live',1,0,0,?)",
                     hook, uid, project, bot, automation, adapter, s.agent_key_site(), nonce, cipher,
                     api.token(), api.deadline(s, data), op)
            return view(request, get(who, hook), True)

    @r.get(HOOKS)
    def listing(request: Request, botId: str = None, who=auth):
        rows = s.db.all("""SELECT * FROM ide_hooks WHERE owner=? AND expires>? AND (? IS NULL OR bot=?)
                         AND adapter IN (SELECT value FROM json_each(?))""",
                        who["uid"], s.now(), botId, botId, SUPPORTED)
        return {"hooks": [view(request, x) for x in rows if api.access(s, who, x["project"])]}

    @r.get(HOOKS + "/{hook}")
    def info(request: Request, hook: str, who=auth):
        return view(request, get(who, hook))

    @r.put(HOOKS + "/{hook}/state")
    def state(request: Request, hook: str, who=auth, data=Depends(api.body)):
        api.check(data.get("state") in ("paused", "live"))
        with s.db.conn.transaction():
            get(who, hook)
            s.db.run("UPDATE ide_hooks SET state=? WHERE id=?", data["state"], hook)
            return view(request, get(who, hook))

    @r.post(HOOKS + "/{hook}/rotate")
    def rotate(request: Request, hook: str, who=auth, data=Depends(api.body)):
        op = api.field(data, "operationId")
        with s.db.conn.transaction():
            row = get(who, hook)
            prior = s.db.one("SELECT * FROM ide_hook_operations WHERE owner=? AND operation=?", who["uid"], op)
            if prior:
                api.check(prior["hook"] == hook and prior["epoch"] == row["epoch"], 409, "operation_conflict")
                return view(request, row, True)
            adapter = row["adapter"]
            value = secret(s, row) if adapter == "linear" and "secret" not in data else credential(adapter, data)
            nonce, cipher = seal(s, who["uid"], hook, value)
            s.db.run("UPDATE ide_hooks SET address=?,nonce=?,cipher=?,epoch=epoch+1 WHERE id=?",
                     api.token(), nonce, cipher, hook)
            s.db.run("INSERT INTO ide_hook_operations VALUES(?,?,?,?)", who["uid"], op, hook, row["epoch"] + 1)
            if data.get("stopNow") is True:
                s.db.run("DELETE FROM ide_deliveries WHERE hook=? AND acked IS NULL", hook)
            return view(request, get(who, hook), True)

    @r.delete(HOOKS + "/{hook}")
    def delete(hook: str, who=auth):
        with s.db.conn.transaction():
            get(who, hook)
            s.db.run("DELETE FROM ide_deliveries WHERE hook=?", hook)
            s.db.run("DELETE FROM ide_hook_operations WHERE hook=?", hook)
            s.db.run("DELETE FROM ide_hooks WHERE id=?", hook)
        return Response(status_code=204)

    @r.get(HOOKS + "/{hook}/calls")
    def history(hook: str, who=auth):
        get(who, hook)
        return {"calls": s.db.all("""SELECT id callId,arrived receivedAt,event,
                  CASE WHEN acked IS NULL THEN 'pending' ELSE 'received' END state FROM ide_deliveries
                  WHERE hook=? AND expires>? ORDER BY rowid DESC LIMIT 100""", hook, s.now())}

    def current(address):
        row = s.db.one("SELECT * FROM ide_hooks WHERE address=? AND expires>? AND state='live'", address, s.now())
        api.check(row and row["adapter"] in signatures.ADAPTERS and api.participant(s, row["owner"], row["project"]),
                  404, "hook_not_found")
        return row

    @r.post("/hooks/{address}")
    @r.post("/v1/hooks/{address}")
    async def receive(request: Request, address: str):
        with s.db.conn.transaction():
            row = current(address)
            minute = int(time.time()) // WINDOW
            api.check(row["minute"] != minute or row["requests"] < RATE, 429, "rate_limit")
            s.db.run("UPDATE ide_hooks SET requests=CASE WHEN minute=? THEN requests+1 ELSE 1 END,minute=? WHERE id=?",
                     minute, minute, row["id"])
        raw = await api.bounded(request, LIMIT)
        adapter = row["adapter"]
        event = await asyncio.to_thread(signatures.verify, adapter, secret(s, row), request.headers, raw)
        if isinstance(event, dict):
            return event
        kind, delivery, payload = event
        with s.db.conn.transaction():
            current(address)  # Rotation, a pause or removal while verifying must win.
            s.db.run("DELETE FROM ide_deliveries WHERE hook=? AND expires<=?", row["id"], s.now())
            hook = row["id"]
            # Provider delivery headers may not be covered by the MAC.
            digest = api.sha(raw)
            previous = s.db.one("SELECT id FROM ide_deliveries WHERE hook=? AND (delivery=? OR digest=?)",
                                hook, delivery, digest)
            if not previous:
                n = s.db.one("""SELECT count(*) n FROM ide_deliveries d JOIN ide_hooks h ON h.id=d.hook
                         WHERE h.owner=? AND d.acked IS NULL AND d.expires>?
                         AND h.adapter IN (SELECT value FROM json_each(?))""", row["owner"], s.now(), SUPPORTED)
                api.check(n["n"] < PENDING, 429, "queue_full")
                s.db.run("INSERT INTO ide_deliveries VALUES(?,?,?,?,?,?,?,?,NULL)", api.token(), hook, delivery, digest,
                         kind, json.dumps(payload, ensure_ascii=False), s.now(), min(s.now(TTL), row["expires"]))
        return {"ok": True, "duplicate": bool(previous)}

    @r.post(ROOT + "/poll")
    def poll(who=auth):
        projects = s.allowed_projects(who)
        if projects == []:
            return {"deliveries": []}
        allowed = "" if projects is None else " AND h.project IN (" + ",".join("?" for _ in projects) + ")"
        rows = s.db.all("""SELECT d.id callId,h.id hookId,h.bot botId,h.automation automationId,h.adapter,h.project,
                 d.event,d.payload,d.arrived receivedAt FROM ide_deliveries d JOIN ide_hooks h ON d.hook=h.id
                 WHERE h.owner=? AND h.state='live' AND d.expires>? AND d.acked IS NULL
                 AND h.adapter IN (SELECT value FROM json_each(?))""" + allowed +
                        " ORDER BY d.rowid LIMIT 16", who["uid"], s.now(), SUPPORTED, *(projects or ()))
        for row in rows:
            row["payload"] = json.loads(row["payload"])
        return {"deliveries": [row for row in rows if api.access(s, who, row["project"])]}

    @r.post(ROOT + "/acks")
    def ack(who=auth, data=Depends(api.body)):
        ids = data.get("callIds")
        api.check(isinstance(ids, list) and 1 <= len(ids) <= 64 and
                  all(isinstance(x, str) and api.ID.fullmatch(x) for x in ids))
        with s.db.conn.transaction():
            for call in ids:
                row = s.db.one("SELECT hook FROM ide_deliveries WHERE id=? AND expires>?", call, s.now())
                api.check(row, 404, "call_not_found")
                get(who, row["hook"])
                s.db.run("UPDATE ide_deliveries SET acked=?,payload=NULL WHERE id=? AND acked IS NULL", s.now(), call)
        return Response(status_code=204)

    return r
