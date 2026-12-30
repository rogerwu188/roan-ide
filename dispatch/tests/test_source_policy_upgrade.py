"""派单策略 after the upgrade, with no setting touched: every choice is the one the scheduler made before.

`Before` is a copy of the selection code of d85b9c10d3 (gateway_choice, policy_rank, pick_adapter), run against the
same database as the new one."""
import json
import random
import time

import pytest

from sources_util import FEATURES, pool  # noqa: F401

ADAPTERS = ("claude_code", "codex")


class Before:
    def __init__(self, s):
        self.s = s

    def available(self, adapter):
        s, gw = self.s, self.s.model_gateway
        kind = gw.KINDS.get(adapter)
        now = s.now()
        for ch in gw.registry.channels(kind) if kind else ():
            if ch["vendor"] not in gw.VENDORS[kind]:
                continue
            if ch.get("daily_limit_usd") is not None and gw.registry.reached(ch, gw.registry.spend(now[:10], ch["id"])):
                continue
            if s.db.one("SELECT 1 FROM gateway_cooldown WHERE channel=? AND kind=? AND until>?", ch["id"], kind, now):
                continue
            yield ch

    def gateway_choice(self, task, w, adapter):
        s, gw = self.s, self.s.model_gateway
        channel = (next(self.available(adapter), None) if adapter in gw.KINDS and w.get("_gateway_poll", True)
                   and s.has_feature(w, gw.FEATURE) and adapter in s.adapters_of(w) else None)
        if not channel:
            return
        row = s.db.one("SELECT * FROM adapter_usage WHERE host=? AND adapter=?", w["host"], adapter)
        usage = s.usage_view(row) if row else {}
        if usage.get("health") in ("missing", s.startup.FAULT):
            return
        blocked = usage.get("blocked")
        if not blocked and usage.get("account_type") in s.PAID_ACCOUNTS:
            return
        items = s._json_list(task.get("policy_items"))
        for item in items:
            if item["adapter"] == adapter and item["enabled"]:
                if item["account_type"] == "relay":
                    return channel
                if not blocked:
                    return
        if not items and blocked:
            return channel

    def pair(self, task, w, adapter):
        if ch := self.gateway_choice(task, w, adapter):
            return dict(adapter=adapter, account_type="relay", platform=ch["name"])
        return self.s.policy_pair(w["host"], adapter)

    def policy_rank(self, task, w, adapter):
        pair = self.pair(task, w, adapter)
        pair.pop("platform", None)
        for index, item in enumerate(self.s._json_list(task["policy_items"])):
            if item["enabled"] and all(item[k] == v for k, v in pair.items()):
                return index

    def pick_adapter(self, task, w, session=None, ignore_quota=False, ignore_slots=False):
        s = self.s
        adapters = s.order_adapters(task, w, ignore_quota)
        if not ignore_quota:
            blocked = s.blocked_adapters(w.get("host"))
            adapters = [a for a in adapters if a not in blocked or self.gateway_choice(task, w, a)]
        if not ignore_slots:
            full = s.full_adapters(w)
            adapters = [a for a in adapters if a not in full]
        if session and session.get("adapter") and task["adapter"] and task["adapter"] != session["adapter"]:
            return None
        wanted = task["adapter"] or (session or {}).get("adapter")
        if task.get("policy_items") and not task.get("policy_overridden") and not session and not task.get("psession"):
            ranked = [(rank, a) for a in adapters if (not wanted or a == wanted)
                      and (rank := self.policy_rank(task, w, a)) is not None]
            return min(ranked)[1] if ranked else None
        if wanted:
            if wanted in s.model_gateway.KINDS and task.get("policy_items"):
                enabled = {i["account_type"] for i in s._json_list(task["policy_items"]) if i["enabled"] and i["adapter"] == wanted}
                if enabled == {"relay"} and not s.paid_account(w.get("host"), wanted) and not self.gateway_choice(task, w, wanted):
                    return None
            return wanted if wanted in adapters else None
        if not adapters:
            return None
        first = task.get("prefer") if task.get("prefer") in s.EXECUTOR_NAMES else None
        return min(adapters, key=lambda a: (a != first if first else False, s.paid_account(w.get("host"), a),
                                            a != s.PREFERRED_ADAPTER, adapters.index(a)))

    def choose(self, task, w, adapter, *, slots=True, reserve=True, st=None):
        """The same answers in the shape the lease path asks for them today."""
        sp = self.s.source_policy
        ch = self.gateway_choice(task, w, adapter)
        blocked = adapter in self.s.blocked_adapters(w["host"])
        source = sp.channel_source(ch, sp.ABILITY[adapter]) if ch else (
            "local:" if self.s.paid_account(w["host"], adapter) else "sub:") + adapter
        return sp.Pick(source, sp.name_of(source, ch), self.policy_rank(task, w, adapter) if task.get("policy_items") else None,
                       ch, "额度用尽" if blocked and not ch else None)


def furnish(pool, rnd):
    s = pool.s
    for n in range(rnd.randint(2, 5)):
        accounts = [rnd.choice(["subscription", "subscription", "relay", "api", ""]) for _ in ADAPTERS]
        if not any(accounts):
            accounts[0] = "subscription"
        pool.machine(f"m{n}", *accounts, slots=rnd.randint(1, 3), features=FEATURES if rnd.random() < .8 else ["slots", "prep"])
        for a, account in zip(ADAPTERS, accounts):
            if account:
                pool.usage(f"m{n}", a, account, pct=rnd.choice([None, 1.0, 8.0, 60.0]),
                           health=rnd.choice(["ok", "ok", "ok", "quota", "auth", "missing", None]))
    for n in range(rnd.randint(0, 4)):
        pool.channel(f"c{n}", kinds=rnd.choice([("claude",), ("gpt",), ("claude", "gpt")]), enabled=rnd.random() < .85,
                     vendor=rnd.choice(["relay", "relay", "bedrock"]), limit=rnd.choice([None, 3]), position=rnd.randint(0, 3))
        if rnd.random() < .25:
            pool.spend(f"c{n}", 4)
        if rnd.random() < .25:
            pool.cool(f"c{n}", rnd.choice(["claude", "gpt"]))
    # Compare the old chooser on its own rows. The new defaults wait for busy subscriptions.
    rows = s.dispatch.previous_snapshot()["global"]
    for kind in ("coding", "other"):
        items = [dict(adapter=a, account_type=t, enabled=rnd.random() < .75) for a in ADAPTERS for t in ("subscription", "relay")]
        rnd.shuffle(items)
        # Since 0.5.90 such an order waits for a subscription that has quota left (test_policy_decides.py).
        while s.source_policy.subscriptions_first([i["account_type"] != "subscription" for i in items if i["enabled"]]):
            rnd.shuffle(items)
        if rnd.random() < .7:
            rows[kind] = dict(description="x", items=items)
    pool.put(rows=rows)
    return [r["id"] for r in s.db.all("SELECT id FROM workers ORDER BY id")]


def orders(pool, rnd, n):
    for _ in range(n):
        kw = dict(task_type=rnd.choice(["coding", "other"]))
        if rnd.random() < .25:
            kw["adapter"] = rnd.choice(ADAPTERS)
        elif rnd.random() < .25:
            kw["prefer"] = rnd.choice(["subscription", *ADAPTERS])
        pool.submit(**kw)


@pytest.mark.parametrize("seed", range(40))
def test_every_choice_is_unchanged(pool, seed):
    s, rnd = pool.s, random.Random(seed)
    furnish(pool, rnd)
    orders(pool, rnd, 6)
    before = Before(s)
    tasks = s.db.all("SELECT * FROM tasks") + [{"adapter": None}]
    sessions = [None, {"adapter": "claude_code"}, {"adapter": "codex"}]
    checked = 0
    for w in s.db.all("SELECT * FROM workers"):
        for extra in ({}, {"_gateway_poll": False}):
            for t in tasks:
                for a in s.adapters_of(w):
                    x = w | extra
                    assert s.gateway_choice(t, x, a) == before.gateway_choice(t, x, a)
                    assert s.route_pair(t, x, a) == before.pair(t, x, a)
                    if t.get("policy_items"):
                        assert s.policy_rank(t, x, a) == before.policy_rank(t, x, a)
                for session in sessions if t.get("id") else ():
                    for flags in ({}, {"ignore_quota": True}, {"ignore_slots": True}, {"ignore_quota": True, "ignore_slots": True}):
                        assert s.pick_adapter(t, w | extra, session, **flags) == before.pick_adapter(t, w | extra, session, **flags)
                        checked += 1
    assert checked


@pytest.mark.parametrize("seed", range(12))
def test_whole_runs_are_unchanged(pool, seed, monkeypatch, tmp_path):
    """The same burst handed out twice through the real lease path, once with the old choices."""
    s = pool.s

    def run():
        # Each run starts from its own copy: history of an earlier run must not steer the next one.
        path = str(tmp_path / f"copy{len(copies)}")
        original.run("VACUUM INTO ?", path)
        copies.append(s.DB(path))
        monkeypatch.setattr(s, "db", copies[-1])
        rnd = random.Random(seed)
        for w in wids:
            s.polling[w] = 1
        out = []
        try:
            for _ in range(60):
                w = rnd.choice(wids)
                t = pool.lease(w)
                row = pool.task(t["id"]) if t else {}
                out.append((w, row.get("id"), row.get("adapter"), row.get("policy_selected"), row.get("policy_attempts")))
                if row and rnd.random() < .3:
                    pool.finish(row["id"])
        finally:
            s.polling.clear()
        return out

    rnd = random.Random(1000 + seed)
    wids = furnish(pool, rnd)
    orders(pool, rnd, 25)
    time.sleep(.2)   # past the first moments of an order, in which the clock takes part in the choice
    original, copies = s.db, []
    after = run()
    before = Before(s)
    monkeypatch.setattr(s, "gateway_choice", before.gateway_choice)
    monkeypatch.setattr(s, "policy_rank", lambda t, w, a, reserve=True: before.policy_rank(t, w, a))
    monkeypatch.setattr(s, "pick_adapter", before.pick_adapter)
    monkeypatch.setattr(s.source_policy, "choose", before.choose)
    replay = run()
    [copy.conn.close() for copy in copies]
    monkeypatch.setattr(s, "db", original)
    assert replay == after
    assert any(x[1] for x in after) or seed not in (0, 1, 2)


def test_snapshot_without_new_fields_stays_as_it_was(pool):
    raw = pool.s.db.one("SELECT snapshot FROM dispatch_policies ORDER BY version DESC LIMIT 1")["snapshot"]
    row = json.loads(raw)["global"]["coding"]
    pool.put(rows={"coding": row})
    assert pool.s.db.one("SELECT snapshot FROM dispatch_policies ORDER BY version DESC LIMIT 1")["snapshot"] == raw
    got = pool.c.get("/v1/dispatch-policy").json()
    assert not {"plans", "limits", "api_extra_slots"} & got.keys()
    pool.submit()
    assert pool.s.db.one("SELECT policy_plan FROM tasks")["policy_plan"] is None
