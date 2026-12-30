"""Resolve historical API labels in a single display snapshot. Never used for pricing or routing."""

DELETED = "deleted"


def deleted(key):
    return key == DELETED or key.startswith(DELETED + ":")


# One lease can switch providers. Match the platform of this particular part,
# without joining (and multiplying the charges by) all its requests.
GATEWAY_ID = """(SELECT r.channel FROM gateway_requests r
                 WHERE r.lease=g.lease AND r.platform=g.platform ORDER BY r.rowid LIMIT 1)"""


class Channels:
    def __init__(self, conn, *, finance=False):
        self.conn, self.finance = conn, finance
        self.live, self.created = set(), {}
        # Standalone/offline ledger readers can lack the channel registry.
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.gateway_id = GATEWAY_ID if "gateway_requests" in tables else "NULL"
        if "source_leases" in tables:
            # A failed/unpriced attempt may have a lease but no gateway receipt.
            self.gateway_id = f"""COALESCE({self.gateway_id}, (SELECT substr(source,4,instr(substr(source,4),':')-1)
                FROM source_leases WHERE lease=g.lease AND source LIKE 'ch:%'))"""
        self.route_key, self.routes = None, []
        self.has_requests = "openai_requests" in tables and "entry_access" in tables
        self.registry = "media_providers" in tables
        if self.registry:
            for cid, name, at in conn.execute("SELECT id,name,created_at FROM media_providers"):
                self.live.add(cid)
                self.created[name] = min(at, self.created.get(name, at))

    def removed(self, name):
        return DELETED + ":" + name if self.finance else DELETED

    def missing(self, cid, name, stamp):
        if not self.registry:
            return False
        if cid:
            return cid not in self.live
        # Older receipts have just a frozen label. A newly added channel
        # cannot own an earlier UTC day, even if it has the same name.
        return name not in self.created or self.created[name][:len(stamp)] > stamp

    def task(self, key, day, platform, cid):
        if platform:
            if self.missing(cid, platform, day):
                return self.removed(platform)
            return key
        # Terminal accounts are not provider records. TeamRelay in particular
        # has its own historical account code, also rendered as relay:TeamRelay.
        if key.startswith("relay:") and key != "relay:TeamRelay" and self.missing(None, key[6:], day):
            return self.removed(key[6:])
        return key

    def _routes(self, day, caller):
        # Daily answers are read in day/key order. Group the corresponding
        # access records once, without joining them to the ledger's amounts.
        if self.has_requests and self.route_key != (day, caller):
            self.routes = self.conn.execute("""SELECT r.platform,a.channel_id,
                    COALESCE(a.resolved_model,r.model),MIN(r.at),COUNT(*)
                FROM openai_requests r LEFT JOIN entry_access a ON a.request_id=r.id
                WHERE r.key_id=? AND r.at>=? AND r.at<? AND r.status=200
                GROUP BY 1,2,3""", (caller, day, day + "Z")).fetchall()
            self.route_key = (day, caller)
        return self.routes

    def answer(self, key, day, caller, model, requests):
        named = key.startswith("relay:")
        if not self.registry or (not named and key not in ("api", "bedrock")):
            return key
        name = key[6:] if named else None
        routes = [(label, cid, at, n) for label, cid, target, at, n in self._routes(day, caller)
                  if target in (None, model) and (not named or name == label)]
        if not named:
            # Official vendors share a generic daily bucket with terminal API
            # accounts. Attribute it only when the entire bucket is explained.
            if not routes or sum(r[3] for r in routes) != requests:
                return key
            if any(not label or not self.missing(cid, label, at) for label, cid, at, _ in routes):
                return key
            return self.removed("、".join(dict.fromkeys(r[0] for r in routes)))
        # A live ID survives a rename. For same-day name reuse, never attach
        # a daily bucket containing an old ID to its replacement or reprice it.
        if routes:
            return self.removed(name) if any(self.missing(cid, name, at) for _, cid, at, _ in routes) else key
        # The access log outlives the request log. Use its IDs only if this
        # single rollup accounts for every success for the key/model/day.
        if self.has_requests and (name not in self.created or self.created[name][:10] == day):
            retained = self.conn.execute("""SELECT channel_id,COUNT(*) FROM entry_access
                WHERE key_id=? AND at>=? AND at<? AND status=200 AND mode='model'
                AND COALESCE(resolved_model,model)=? GROUP BY channel_id""",
                (caller, day, day + "Z", model)).fetchall()
            if retained and sum(n for _, n in retained) == requests:
                return self.removed(name) if any(cid and cid not in self.live for cid, _ in retained) else key
        return self.task(key, day, None, None)
