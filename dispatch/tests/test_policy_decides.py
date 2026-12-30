"""2026-12-25, 维护者: 平台策略说了算. The site's order is Claude subscription, GPT subscription, then the paid APIs. An order that
names Claude used to skip the GPT subscriptions and went to the paid API as soon as Claude's quota was used up."""
import json

import pytest

from sources_util import PATH, pool  # noqa: F401

CLAUDE, CODEX = "claude_code", "codex"
SUBS_FIRST = ("sub:claude_code", "sub:codex", "ch:hops:claude", "ch:hops:gpt")


def plan(pool, when_full):
    pool.put(plans={"coding": dict(mode="order", when_full=when_full, sources=[
        dict(id=x, enabled=True) for x in SUBS_FIRST])})


def rows(*pairs):
    return [dict(adapter=a, account_type=k, enabled=True) for a, k in pairs]


@pytest.fixture(params=["plan", "older rows"])
def site(pool, request):
    """A machine with both subscriptions, one whose Claude is a paid API of its own, and a channel for both."""
    pool.channel("hops", "TeamRelay", kinds=("claude", "gpt"))
    if request.param == "plan":
        plan(pool, "wait")
    else:
        row = pool.c.get(PATH).json()["global"]["coding"]
        pool.put(rows={"coding": row | {"items": rows(
            (CLAUDE, "subscription"), (CODEX, "subscription"), (CLAUDE, "relay"), (CODEX, "relay"))}})
    pool.machine("one", slots=2)
    return pool


def by_program(pool, **fields):
    """With a key of its own, as the AI tools submit: only then has a conversation an owner."""
    if not hasattr(pool, "key"):
        r = pool.c.post("/v1/clients", json={"name": "bot", "client": "program", "project": "default"})
        assert r.is_success, r.text
        pool.key = {"Authorization": "Bearer " + r.json()["key"]}
    r = pool.c.post("/v1/tasks", headers=pool.key, json={"prompt": "job", "task_type": "coding", **fields})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def source(pool, tid):
    t = pool.task(tid)
    return t["adapter"], json.loads(t["policy_selected"])["account_type"]


@pytest.mark.parametrize("kind", ["coding", "other"])
def test_default_waits_for_any_remaining_subscription_before_hops(pool, kind):
    s = pool.s
    pool.channel("hops", "TeamRelay", kinds=("claude", "gpt"))
    wid = pool.machine("one", slots=1)
    s.record_auto_quota("one", CLAUDE, dict(pct=0, reset=s.now(3600), window="five_hour", windows=[]))
    pool.usage("one", CODEX, pct=70)
    first, second = pool.submit(2, task_type=kind)
    assert pool.lease(wid)["id"] == first
    assert pool.task(first)["source_id"] == "sub:codex"
    # Claude's API could take the order here, but GPT still has quota.
    assert pool.lease(wid) is None
    assert waiting(pool, second)["queue_reason"] == "slots_full"
    pool.finish(first)
    assert pool.lease(wid)["id"] == second
    assert pool.task(second)["source_id"] == "sub:codex"
    pool.finish(second)
    pool.usage("one", CODEX, pct=0)
    for prefer in (None, "subscription"):
        third = pool.submit(task_type=kind, prefer=prefer)
        assert pool.lease(wid)["id"] == third
        assert pool.task(third)["source_id"] == "ch:hops:gpt"
        pool.finish(third)


@pytest.mark.parametrize("health", ["auth", "missing"])
def test_default_skips_unavailable_subscriptions(pool, health):
    pool.channel("hops", "TeamRelay", kinds=("claude", "gpt"))
    wid = pool.machine("one")
    pool.usage("one", CLAUDE, health=health)
    pool.usage("one", CODEX, health="auth")
    tid = pool.submit()
    assert pool.lease(wid)["id"] == tid and pool.task(tid)["source_id"] == "ch:hops:gpt"


def test_default_across_stations_between_polls(pool):
    pool.channel("hops", "TeamRelay", kinds=("claude", "gpt"))
    paid = pool.machine("paid", codex=None)
    pool.usage("paid", CLAUDE, pct=0)
    sub = pool.machine("sub", claude=None, slots=1)
    pool.put(api_extra_slots=1)
    first, second = pool.submit(2, adapter=CLAUDE)

    def check(code):
        detail = waiting(pool, second)
        row = next(t for t in pool.c.get("/v1/tasks").json()["tasks"] if t["id"] == second)
        groups = pool.c.get("/v1/slots").json()["queue_reasons"]
        assert detail["queue_reason"] == row["queue_reason"] == groups[0]["queue_reason"] == code
        assert detail["queue_reason_text"] == row["queue_reason_text"]
        reason = pool.s.waiting_reason(pool.task(second), pool.s.online_executors())
        assert reason["reason"] == code and "resets_at" not in reason

    assert pool.lease(paid) is None
    assert pool.lease(sub)["id"] == first and source(pool, first) == (CODEX, "subscription")
    assert pool.lease(paid) is None and pool.lease(sub) is None
    check("slots_full")
    pool.finish(first)
    check("awaiting_lease")
    assert pool.lease(paid) is None
    assert pool.lease(sub)["id"] == second and source(pool, second) == (CODEX, "subscription")
    pool.usage("sub", CODEX, pct=0)
    last = pool.submit(adapter=CLAUDE)
    assert pool.lease(paid)["id"] == last and pool.task(last)["source_id"] == "ch:hops:claude"


def test_a_subscription_must_be_able_to_run_the_order(pool):
    paid = pool.machine("paid", codex=None, claude="relay")
    legacy = pool.machine("old", claude=None, features=[])
    repo = "synthetic/example"
    pool.s.project_repositories.grant(pool.s.db, "default", repo, repo)
    checkout = pool.submit(repo=repo)
    assert pool.lease(legacy) is None  # no checkout support in the registration
    assert pool.lease(paid)["id"] == checkout and source(pool, checkout) == (CLAUDE, "relay")
    plain = pool.submit()
    assert pool.lease(paid) is None
    assert pool.lease(legacy)["id"] == plain and source(pool, plain) == (CODEX, "subscription")


def test_project_session_does_not_wait_for_an_unrelated_subscription(pool):
    s = pool.s
    wid = pool.machine("studio", claude="relay", codex="subscription")
    s.op_psession_create("default", s.PSessionIn(name="desk", worker_id=wid, adapter=CLAUDE, role="review"))
    tid = pool.submit(project="default")
    got = pool.lease(wid)
    assert (got["id"], got["adapter"], got["session_key"]) == (tid, CLAUDE, "ps:default/desk")
    assert source(pool, tid) == (CLAUDE, "relay")


def test_a_named_executor_never_skips_a_subscription(site):
    first = site.submit(adapter=CLAUDE)
    assert site.lease("one:w")["id"] == first and source(site, first) == (CLAUDE, "subscription")
    site.usage("one", CLAUDE, pct=0)                  # its quota is used up
    second = site.submit(adapter=CLAUDE)
    assert site.lease("one:w")["id"] == second and source(site, second) == (CODEX, "subscription")
    site.usage("one", CODEX, pct=0)                   # and GPT's as well: only now the paid API, Claude's first
    third = site.submit(adapter=CLAUDE)
    assert site.lease("one:w")["id"] == third and source(site, third) == (CLAUDE, "relay")


def test_the_named_one_goes_first_among_equals(site):
    tid = site.submit(adapter=CODEX)
    assert site.lease("one:w")["id"] == tid and source(site, tid) == (CODEX, "subscription")
    t = site.task(tid)
    assert t["prefer"] == CODEX and not t["policy_overridden"]
    other = site.submit()
    assert site.lease("one:w")["id"] == other and source(site, other) == (CLAUDE, "subscription")


def test_a_preference_reads_the_same(site):
    site.usage("one", CLAUDE, pct=0)
    tid = site.submit(prefer=CLAUDE)
    assert site.lease("one:w")["id"] == tid and source(site, tid) == (CODEX, "subscription")


def test_a_named_machine_keeps_the_order_too(site):
    site.usage("one", CLAUDE, pct=0)
    tid = site.submit(adapter=CLAUDE, pin_worker="one:w")
    assert site.lease("one:w")["id"] == tid and source(site, tid) == (CODEX, "subscription")


def test_a_named_model_and_a_person_still_decide(site):
    site.usage("one", CLAUDE, pct=0)
    by_model = site.submit(model="claude-opus-5-6")
    by_hand = site.submit(adapter=CLAUDE, source="admin")
    assert {t["id"] for t in site.drain("one:w")} == {by_model, by_hand}
    assert {source(site, t) for t in (by_model, by_hand)} == {(CLAUDE, "relay")}


def test_another_policy_is_left_alone(pool):
    pool.channel("hops", "TeamRelay", kinds=("claude", "gpt"))
    pool.plan("sub:claude_code", "ch:hops:claude", "sub:codex", "ch:hops:gpt")    # Claude first, paid or not
    pool.machine("one", slots=2)
    pool.usage("one", CLAUDE, pct=0)
    tid = pool.submit(adapter=CLAUDE)
    assert pool.task(tid)["adapter"] == CLAUDE and pool.task(tid)["policy_overridden"]
    assert pool.lease("one:w")["id"] == tid and source(pool, tid) == (CLAUDE, "relay")


@pytest.mark.parametrize("hard", [False, True])
def test_a_follow_up_leaves_a_used_up_account_for_a_subscription(site, hard):
    """The conversation on the first machine could go on through the paid API. A GPT subscription takes it instead, told
    what went before. hard: a first order from before this rule, stored with its executor fixed."""
    s = site.s
    first = by_program(site, adapter=CLAUDE)
    assert site.lease("one:w")["id"] == first
    if hard:
        s.db.run("UPDATE tasks SET adapter_auto=0, policy_overridden=1, prefer=NULL, source='mcp' WHERE id=?", first)
    r = site.c.post(f"/w/tasks/{first}/complete", headers={"Authorization": "Bearer sources-worker"}, json=dict(
        worker_id="one:w", status="succeeded", result={"final_text": "done"}, native_session_id="n1"))
    assert r.is_success, r.text
    site.usage("one", CLAUDE, pct=0)
    after = by_program(site, continue_from=first, **({"adapter": CLAUDE} if hard else {}))
    got = site.lease("one:w")
    assert got and got["id"] == after and source(site, after) == (CODEX, "subscription")
    assert not got["native_session_id"] and "n1" not in got["prompt"]
    assert "done" in got["prompt"] and got["prompt"].endswith("job")


def test_a_follow_up_goes_on_through_the_api_when_no_subscription_is_left(site):
    first = by_program(site, adapter=CLAUDE)
    assert site.lease("one:w")["id"] == first
    r = site.c.post(f"/w/tasks/{first}/complete", headers={"Authorization": "Bearer sources-worker"}, json=dict(
        worker_id="one:w", status="succeeded", result={"final_text": "done"}, native_session_id="n1"))
    assert r.is_success, r.text
    for a in (CLAUDE, CODEX):
        site.usage("one", a, pct=0)
    after = by_program(site, continue_from=first)
    assert site.lease("one:w")["id"] == after and source(site, after) == (CLAUDE, "relay")


def test_a_follow_up_takes_the_api_the_site_uses_first(pool):
    """2026-12-25, 维护者: 走 TeamRelay 时先用 GPT. A Claude conversation whose account is used up does not go on through the
    paid Claude: the next order starts on GPT, told what went before."""
    pool.channel("hops", "TeamRelay", kinds=("claude", "gpt"))
    pool.plan("sub:claude_code", "sub:codex", "ch:hops:gpt", "ch:hops:claude")
    pool.machine("one", slots=2)
    first = by_program(pool, adapter=CLAUDE)
    assert pool.lease("one:w")["id"] == first
    r = pool.c.post(f"/w/tasks/{first}/complete", headers={"Authorization": "Bearer sources-worker"}, json=dict(
        worker_id="one:w", status="succeeded", result={"final_text": "done"}, native_session_id="n1"))
    assert r.is_success, r.text
    for a in (CLAUDE, CODEX):
        pool.usage("one", a, pct=0)
    after = by_program(pool, continue_from=first)
    got = pool.lease("one:w")
    assert got["id"] == after and source(pool, after) == (CODEX, "relay") and got.get("native_session_id") != "n1"
    assert "done" in got["prompt"] and got["prompt"].endswith("job")
    new = by_program(pool)
    assert pool.lease("one:w")["id"] == new and source(pool, new) == (CODEX, "relay")


# -- all places at the subscriptions are taken, and they still have quota

@pytest.fixture
def full(site):
    """Both subscriptions of the first machine are busy. A second machine has nothing but paid accounts."""
    site.machine("paid", claude="relay", codex="relay", slots=5)
    for a in (CLAUDE, CODEX):
        site.s.db.run("UPDATE machine_slots SET slots=1 WHERE host='one' AND adapter=?", a)
    site.busy = site.submit(2)
    assert {t["id"] for t in site.drain("one:w")} == set(site.busy) and set(site.used()) == {"sub:claude_code", "sub:codex"}
    return site


def waiting(site, tid):
    r = site.c.get(f"/v1/tasks/{tid}")
    assert r.status_code == 200, r.text
    return r.json()


def test_an_order_waits_for_a_place_while_quota_is_left(full):
    tid = full.submit()
    assert full.lease("paid:w") is None and full.lease("one:w") is None

    def check_queue(reason):
        detail = waiting(full, tid)
        row, = full.c.get("/v1/tasks?status=queued").json()["tasks"]
        group, = full.c.get("/v1/slots").json()["queue_reasons"]
        assert row["id"] == tid and detail["queue_reason"] == row["queue_reason"] == group["queue_reason"] == reason
        assert row["queue_reason_text"] == detail["queue_reason_text"]
        return detail

    assert check_queue("slots_full")["queue_reason_text"] == "订阅工位已满，等待空位"
    full.finish(full.busy[0])
    # One subscription is still busy and the paid machine is still ineligible.
    assert check_queue("awaiting_lease")["expected_worker_id"] == "one:w"
    assert full.lease("paid:w") is None                    # the place at the subscription is free again: it is offered there
    assert full.lease("one:w")["id"] == tid and source(full, tid)[1] == "subscription"


def test_no_quota_left_means_no_waiting(full):
    tid = full.submit()
    assert full.lease("paid:w") is None
    for a in (CLAUDE, CODEX):
        full.usage("one", a, pct=0)
    assert full.lease("paid:w")["id"] == tid and source(full, tid) == (CLAUDE, "relay")


def test_only_a_machine_that_could_take_it_is_waited_for(full, monkeypatch):
    pinned = full.submit(pin_worker="paid:w")
    assert full.lease("paid:w")["id"] == pinned            # it may run nowhere else
    tid = full.submit()
    monkeypatch.setattr(full.s, "mem_ok", lambda w, task=None, **kw: w["host"] != "one")
    assert full.lease("paid:w")["id"] == tid


def test_a_named_model_waits_for_its_own_kind_only(full):
    full.usage("one", CLAUDE, pct=0)                       # Claude is used up, GPT only busy
    tid = full.submit(model="claude-opus-5-6")
    assert full.lease("paid:w")["id"] == tid and source(full, tid) == (CLAUDE, "relay")


def test_the_choice_is_the_sites(full):
    tid = full.submit()
    assert full.lease("paid:w") is None
    plan(full, "api")
    more = full.submit()                                    # an order keeps the policy it was given under
    assert full.lease("paid:w")["id"] == more and full.lease("paid:w") is None
    shown = full.sources()
    assert shown["when_full"] == "api" and "工位已满" in shown["generated"]
    plan(full, "wait")
    shown = full.sources()
    assert shown["when_full"] == "wait" and "订阅工位已满时任务排队" in shown["generated"]


def test_the_older_rows_show_what_they_do(pool):
    pool.channel("hops", "TeamRelay", kinds=("claude", "gpt"))
    assert pool.sources()["when_full"] == "wait"
    row = pool.c.get(PATH).json()["global"]["coding"]
    pool.put(rows={"coding": row | {"items": rows(
        (CLAUDE, "subscription"), (CLAUDE, "relay"), (CODEX, "subscription"), (CODEX, "relay"))}})
    assert pool.sources()["when_full"] == "api"


def test_the_preview_says_how_many_wait(full):
    for tid in full.busy:
        full.finish(tid)
    seen = full.preview(5)
    assert (seen["started"], seen["queued"], seen["blocked"]) == (2, 3, "seat")
    for a in (CLAUDE, CODEX):
        full.usage("one", a, pct=0)
    assert full.preview(5)["queued"] == 0


def test_a_preference_never_waits(pool):
    """The site's own order moves on to the paid Claude at once, and what a sender prefers does not change that."""
    pool.put(rows={"coding": pool.s.dispatch.previous_snapshot()["global"]["coding"]})
    pool.machine("one", slots=1)
    pool.machine("paid", claude="relay", codex="relay", slots=5)
    busy = pool.submit(2)
    assert {t["id"] for t in pool.drain("one:w")} == set(busy)
    tid = pool.submit(prefer="subscription")
    assert pool.lease("paid:w")["id"] == tid
