"""Shared by the 派单策略 tests: an isolated scheduler, synthetic machines and channels. No network, no accounts."""
import json
from contextlib import contextmanager, nullcontext

import pytest
from fastapi.testclient import TestClient

HEAD = {"Authorization": "Bearer sources-admin"}
FEATURES = ["slots", "prep", "model_gateway_v1", "task_model_v1", "codex_defaults_v1"]
PATH = "/v1/dispatch-policy"


@contextmanager
def previous_order(s):
    """Install the pre-0.5.155 order in a synthetic site's database for this scenario."""
    change = s.dispatch.Change(rows=s.dispatch.previous_snapshot()["global"])
    s.dispatch.save(s.db, "admin", s.now, change)
    try:
        yield
    finally:
        s.dispatch.save(s.db, "admin", s.now)


@pytest.fixture(params=[False, True], ids=["previous-order", "subscriptions-first"])
def subscriptions_first(rt, request):
    """Run identical worker protocols against a saved previous order and an untouched new site."""
    s = rt[0]
    with nullcontext() if request.param else previous_order(s):
        policy = s.dispatch.current(s.db)
        for kind in ("coding", "other"):
            assert s.dispatch.subscriptions_first(policy, kind) is request.param
        yield request.param


def demo_source(id_, name, billing="api", **facts):
    """One source as GET /v1/dispatch-policy/sources describes it."""
    return dict(id=id_, name=name, name_en=name, billing=billing, enabled=True, running=0, capacity=None, limit=None,
                terminals=2, ready=2, status=None) | facts


def demo_sources(project=None):
    """The answer of GET /v1/dispatch-policy/sources for a page test without a server."""
    subs = demo_source("sub:claude_code", "Claude 订阅号", "sub", capacity=10), demo_source("sub:codex", "GPT 订阅号", "sub", capacity=10)
    def ch(i, name, kind, vendor):
        ability = dict(claude="Claude", gpt="GPT", image="生图", video="生视频")[kind]
        return demo_source(f"ch:{i}:{kind}", f"{name} · {ability}", channel_id=str(i), vendor=vendor, today_usd=6.24, daily_limit_usd=50)
    text = [*subs, ch(0, "TeamRelay", "claude", "relay"), ch(1, "AWS Studio", "claude", "bedrock"), ch(0, "TeamRelay", "gpt", "relay")]
    rows = dict(coding=text, other=text, image=[ch(0, "TeamRelay", "image", "relay"), subs[1]], video=[ch(0, "TeamRelay", "video", "relay")])
    return dict(version=7, project=project, limits={}, api_extra_slots=0, kinds={k: dict(
        mode="order", sources=v, min_quota_pct=0, account_pick="default", explicit=False, overridden=False,
        **(dict(description="优先 Claude，再落 Codex。", description_auto=False, generated="按顺序。") if k in ("coding", "other") else {}))
        for k, v in rows.items()})


@pytest.fixture
def pool(tmp_path, monkeypatch, request):
    for key, value in {"AGENT_RUNTIME_API_KEY": "sources-admin", "AGENT_RUNTIME_WORKER_TOKEN": "sources-worker",
                       "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1", "AGENT_RUNTIME_ENV_FILE": str(tmp_path / "none")}.items():
        monkeypatch.setenv(key, value)
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(getattr(request, "param", str(tmp_path / "db"))), raising=False)
    c = TestClient(s.app, headers=HEAD)
    p = Pool(s, c)
    s.openai_entry.jobs.clear()
    yield p
    c.close()
    s.db.conn.close()


class Pool:
    def __init__(self, s, c):
        self.s, self.c = s, c

    def machine(self, host, claude="subscription", codex="subscription", slots=None, features=FEATURES, **usage):
        s = self.s
        adapters = [a for a, v in (("claude_code", claude), ("codex", codex)) if v]
        s.db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at,features)
                    VALUES(?,?,?,?,20,'online',?,?)""", host + ":w", "w", host, json.dumps(adapters), s.now(), json.dumps(features))
        for a, account in (("claude_code", claude), ("codex", codex)):
            if account:
                self.usage(host, a, account, **usage)
            if slots is not None:
                s.db.run("INSERT OR REPLACE INTO machine_slots(host,adapter,slots) VALUES(?,?,?)", host, a, slots)
        return host + ":w"

    def usage(self, host, adapter, account="subscription", pct=None, health="ok", reset=None):
        s = self.s
        s.db.run("""INSERT OR REPLACE INTO adapter_usage(host,adapter,account_auto,health,health_at,auto_pct,auto_at,auto_reset)
                    VALUES(?,?,?,?,?,?,?,?)""", host, adapter, account, health, s.now(), pct, s.now() if pct is not None else None, reset)

    def channel(self, cid, name=None, kinds=("claude",), vendor="relay", position=None, limit=None, enabled=1, protocol="async_task"):
        s = self.s
        n = s.db.one("SELECT COUNT(*) n FROM media_providers")["n"]
        models = {"claude": ["claude-opus-5-6", "claude-opus-5-5"], "gpt": ["gpt-6.3-astra", "gpt-5.4-mini"], "image": ["gpt-image-2"], "video": ["seedance-2.0"]}
        s.db.run("""INSERT INTO media_providers(id,name,base_url,key_ct,models,models_at,protocol,position,created_at,updated_at,vendor,
                    region,enabled,daily_limit_usd,serves) VALUES(?,?,'http://127.0.0.1:9','x',?,?,?,?,?,?,?,'us-east-1',?,?,?)""",
                 cid, name or cid, json.dumps({k: models[k] for k in kinds}), s.now(), protocol, n if position is None else position,
                 s.now(), s.now(), vendor, enabled, limit, json.dumps({k: {"enabled": True} for k in kinds}))

    def spend(self, cid, usd):
        self.s.db.run("INSERT OR REPLACE INTO gateway_days VALUES(?,?,?,0)", cid, self.s.now()[:10], str(usd))

    def cool(self, cid, kind="claude", seconds=60):
        self.s.db.run("INSERT OR REPLACE INTO gateway_cooldown VALUES(?,?,?)", cid, kind, self.s.now(seconds))

    def put(self, status=200, **body):
        r = self.c.put(PATH, json=body)
        assert r.status_code == status, r.text
        return r.json()

    def plan(self, *sources, kind="coding", mode="order", project=None, off=(), pick="default", low=0, **body):
        """Sources in dispatch order."""
        rows = [dict(id=x if isinstance(x, str) else x[0], enabled=True) for x in sources]
        rows += [dict(id=x, enabled=False) for x in off]
        return self.put(plans={kind: dict(mode=mode, sources=rows, account_pick=pick, min_quota_pct=low)},
                        **({"project": project} if project else {}), **body)

    def submit(self, n=1, **kw):
        out = []
        for _ in range(n):
            r = self.c.post("/v1/tasks", json=dict({"prompt": "job", "task_type": "coding"}, **kw))
            assert r.status_code == 201, r.text
            out.append(r.json()["id"])
        return out[0] if n == 1 else out

    def lease(self, wid):
        s = self.s
        return s.try_lease(s.db.one("SELECT * FROM workers WHERE id=?", wid))

    def drain(self, *wids):
        """Every machine asks in turn until none gets anything."""
        got, more = [], True
        while more:
            more = False
            for wid in wids:
                if t := self.lease(wid):
                    got.append(t)
                    more = True
        return got

    def task(self, tid):
        return self.s.db.one("SELECT * FROM tasks WHERE id=?", tid)

    def finish(self, tid):
        self.s.db.run("UPDATE tasks SET status='succeeded', finished_at=? WHERE id=?", self.s.now(), tid)

    def used(self):
        return {r["source_id"]: r["n"] for r in self.s.db.all(
            "SELECT source_id, COUNT(*) n FROM tasks WHERE status IN ('leased','running') GROUP BY 1")}

    def preview(self, n, kind="coding", **body):
        r = self.c.post(PATH + "/preview", json=dict(kind=kind, n=n, **body))
        assert r.status_code == 200, r.text
        return r.json()

    def sources(self, kind="coding", project=None):
        r = self.c.get(PATH + "/sources", params={"project": project} if project else {})
        assert r.status_code == 200, r.text
        return r.json()["kinds"][kind]
