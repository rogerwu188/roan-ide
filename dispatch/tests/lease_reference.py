"""0.5.62 bbd67f980b _try_lease through candidate selection, for differential tests only.

Module globals are qualified with s. Stop before BEGIN IMMEDIATE and return
the task, worker, executor and source instead of granting the lease.
"""


def first(s, w):
    poll = w  # Keep request identity when a candidate refreshes the worker row.
    # Version never matters here (2026-12-17 Maintainer: in the pool = takes orders). Only an explicit 停机维护 does.
    if w.get("maintenance_at") or w.get("status") == "offline" or not s.worker_online(w):
        return None
    # One indexed read before calculating capacity. An inherited pin may be ready to release.
    adapters = [a for a in s.adapters_of(w) if a not in w.get("_exclude_adapters", ())]
    if not s.lease_pins.has_candidate(s, w["id"], adapters):
        return None
    # A paused machine (repeated lease expiry) takes no pool work, but work pinned to it still
    # runs there: nobody else can do it, and waiting forever helps no one.
    paused = s.lease_paused(w["host"])
    if not s.worker_room(w) or not s.mem_ok(w):
        return None
    poll["_waiting"] = True
    # kind='run' in the SQL itself (inbox tickets are for sessions, never for a worker); the UPDATE
    # below repeats it, so a row cannot slip through between the SELECT and the claim
    # a project still under its reserve (保底) first, then as before (priority, queue order). Pinned and
    # session tasks keep their machine (eligible); a running order is never stopped for anyone.
    policy = s.pool_policy(w["host"])
    if policy["state"] in ("offline", "removed"):
        return None
    public = policy["state"] == "public"
    # Work-conserving priorities. Keep borrowers in this scan even if every task
    # ahead is blocked by a different executor, binding or missing input.
    queued = s.db.all("""WITH full AS (
                       SELECT p.name FROM projects p JOIN tasks r INDEXED BY active_worker_tasks
                       ON COALESCE(r.project,'default')=p.name WHERE p.concurrency_limit IS NOT NULL AND r.kind='run' AND r.status IN ('leased','running')
                       GROUP BY p.name HAVING count(*)>=p.concurrency_limit)
                       SELECT id,project,priority,created_at,pin_worker,
                              COALESCE(project,'default') IN (SELECT name FROM full) AS borrowing
                       FROM tasks INDEXED BY queued_runs WHERE status='queued' AND kind='run'
                       AND (pin_worker IS NULL OR pin_worker=?)
                       AND (prefer_worker IS NULL OR prefer_worker=?
                            OR COALESCE(queued_at,created_at)<=?)
                       AND (pin_os IS NULL OR pin_os=?)
                       AND (?='public' OR pool_actor IS NOT NULL)
                       ORDER BY priority, created_at, rowid""",
                       w["id"], w["id"], s.now(-s.PREFER_WINDOW_SECONDS), s.os_family(w.get("machine_os")),
                       policy["state"])
    if not queued:
        return None
    # SQL already orders by priority and FIFO. Floor and cap comparisons
    # only distinguish between projects. Keep single-project bursts cheap.
    competing = len({r["project"] or s.DEFAULT_PROJECT for r in queued}) > 1
    if public and competing:
        running_by, reserved = s.project_slot_use()
        queued = s.slotmod.order_candidates(queued, running_by, reserved, s.DEFAULT_PROJECT)
        # Preserve FIFO among projects below their floor until the remaining
        # shared capacity actually falls within the default project's reserve.
        if (s.slotmod.under_reserve(s.DEFAULT_PROJECT, running_by, reserved)
                and any(s.task_project(r) != s.DEFAULT_PROJECT for r in queued)
                and any(s.task_project(r) == s.DEFAULT_PROJECT for r in queued)):
            total = sum(s.pool_total().values())
            floor = reserved.get(s.DEFAULT_PROJECT, 0)
            protected = (floor if floor <= total else max(0, total-1)) - running_by.get(s.DEFAULT_PROJECT, 0)
            if total - sum(running_by.values()) <= protected:
                queued.sort(key=lambda r: s.task_project(r) != s.DEFAULT_PROJECT)
    if competing:
        queued.sort(key=lambda r: r["borrowing"])
    if paused:
        queued = [t for t in queued if t["pin_worker"] == w["id"]]
    # Only read worker inventories when another request is actually present.
    pollers = []
    if any(wid != w["id"] and n for wid, n in s.polling.copy().items()):
        s.source_policy.state().compare = True
        pollers = [o for o in s.db.all("""SELECT o.*, (SELECT os FROM machine_info WHERE host=o.host) AS machine_os
                                        FROM workers o WHERE o.id!=?""", w["id"])
                  if not o.get("maintenance_at") and s.idle_polls(o["id"])
                  and s.worker_online(o) and o["status"] != "offline"
                  and s.worker_token_kind(o["id"]) != "revoked" and s.mem_ok(o)]
    s.source_policy.state().compare = bool(pollers)
    # An outstanding long poll can accept only one order. Do not leave an entire
    # batch to that one preferred poller while other eligible slots sit idle.
    offers = {o["id"]: min(s.idle_polls(o["id"]), s.worker_room(o)) for o in pollers}
    # on, loads compare whole machines (then the worker's own); off, the worker's own load as before
    spread_on, spread_cache = s.host_spread.enabled(), {}

    def load_of(x):
        n = s.worker_load(x["id"])
        return (s.spread_host(x["host"], spread_cache)["score"], n) if spread_on else n

    mine = load_of(w) if pollers else None

    def yield_once(options, better):
        for other in options:
            wid = other["id"]
            if offers[wid] > 0 and better(other):
                offers[wid] -= 1
                if spread_on:
                    s.host_spread.offered(s.db, t["id"], w["id"])
                poll["_yielded"] = True
                return True
        return False

    for t in s.queued_batches(queued):
        saved = s.refs.manifest(s, t["id"])
        if saved and not s.refs.authorized(s, t):
            failure = s.refs.unavailable().detail
            s.fail_queued(t, failure["error_code"], failure["error_msg"])
            continue
        if saved and s.input_prep.holding(s, t["id"]):
            continue  # 附件准备中: its large files are still being copied
        if not s.checkout_features(t).issubset(poll.get("_checkout_poll", ())):
            continue
        if t.get("branch_repair") and not poll.get("_repair_poll"):
            continue
        if t.get("psession") and (s.session_row(t) or {}).get("closed_at"):   # closed while this step waited
            s.fail_queued(t, "SESSION_CLOSED", f"session {s.project_label(s.task_project(t))}/{t['psession']} was closed")
            continue
        t = s.continuation.project(s, t, w)
        if not s.mem_ok(w, t):
            continue  # keep looking for an order that fits, regardless of queue position
        if s.repo_denied(t, w):
            if not t.get("_holder") and not t.get("_handoff") and not t.get("continued_from"):
                s.auth_exhausted(t)
            continue
        # Prefer any eligible spare capacity off the last stopped host, even over
        # policy/load preferences. Never yield back to that host from another poller.
        stops = s._json_list(t.get("stops"))
        last = stops[-1] if stops else {}
        avoid_host = last.get("host") if last.get("reason") in s.AVOID_HOST else None
        # A queued order may only now have eligible pollers. Offer it once
        # even after the initial broadcast, but never keep yielding to a stale poll.
        initial = (t.get("queued_at") or t["created_at"]) > s.now(-0.15)
        compare = initial or (spread_on and pollers and not s.host_spread.was_offered(s.db, t["id"], w["id"]))
        others = [choice for o in pollers if compare and offers[o["id"]] and s.mem_ok(o, t)
                  and (choice := s.available_poller(o, t))]
        if t.get("branch_repair") or s.checkout_features(t):
            others = [o for o in others if s.continuation.origin_polling(s, t, o["id"])]
        avoid = s._json_list(t.get("avoid_workers"))
        # Only the worker holding an unpublished checkpoint can resume it.
        if t.get("_holder"):
            if t["_holder"] != w["id"]:
                continue
            avoid_host, avoid, others = None, [], []
        elif t.get("_handoff") and t.get("_origin"):
            # The turn was already released from its session worker: other stations must not keep
            # yielding to that worker's poll flag (which may be a stuck poll). The origin's own
            # active lease can still take it back with its native session.
            others = [o for o in others if o["id"] != t["_origin"]]
        if avoid_host:
            if avoid_host == w["host"] and yield_once(
                    others, lambda o: o["host"] != avoid_host and s.eligible(t, o)):
                continue
            others = [o for o in others if o["host"] != avoid_host]
        ranked = t.get("policy_items") and not t["policy_overridden"] and not s.session_row(t)
        if not s.eligible(t, w):
            if ranked and s.pool_access(t, w) and not any(
                    s.worker_room(o) and s.eligible(t, o) for o in others):
                attempts = s.policy_trace(t, [w, *pollers])
                if attempts != t.get("policy_attempts"):
                    s.db.run("UPDATE tasks SET policy_attempts=?, policy_selected=NULL WHERE id=? AND status='queued'",
                           attempts, t["id"])
            continue
        # a project's task without a session takes an idle session of that project on this worker
        bind = (s.project_candidates(t, w) or [None])[0] if s.project_auto(t) else None
        # Only to a machine that could take it right now (eligible: heavy limit, capabilities, repo/pool access,
        # quota, idle session); a disk warning never moves it (2026-12-17 Maintainer: warnings only warn). A machine short
        # of memory for one more order (MEM-ROOM, 维护者 2026-12-22) is not among `others`, so it is not waited for.
        if not ranked and bind:
            # No session was named. Only compare idle sessions of this project.
            def session_preferred(o):
                sessions = s.project_candidates(t, o) if s.eligible(t, o) else None
                if not sessions:
                    return False
                paid = s.paid_account(w["host"], bind["adapter"])
                other_paid = s.paid_account(o["host"], sessions[0]["adapter"])
                return (paid and not other_paid) or (paid == other_paid and spread_on and load_of(o) < mine)

            if yield_once(others, session_preferred):
                continue
        # stopped here before (timeout / no progress / lease lost): left to another machine when one
        # that is online could run it; with nobody else, it may run here again rather than wait for ever
        # an earlier change reserves a conversation key before dispatch. Only that new first turn
        # still has free worker choice. Follow-ups retain normal session affinity.
        # CONT-PARALLEL: a released continuation opens a new session, so its worker choice is free as well.
        free_choice = not bind and (not t["session_key"] or s.wb_first(t) or bool(t.get("_parallel")) or (
            t["session_key"].startswith("std36-") and
            s.db.one("SELECT 1 FROM meta WHERE key=?", "std36:first:" + t["id"]) and not s.session_row(t)))
        # soft machine preference for independent new orders (never a hard binding or a wait).
        # Only machines ranked ahead of this one count, so the best warm machine never yields to the next one.
        preferred_hosts = []
        if others and free_choice and s.independent_new_task(t) and not t.get("pin_worker"):
            ranking = s.affinity_hosts(t)
            preferred_hosts = ranking[:ranking.index(w["host"])] if w["host"] in ranking else ranking
        if not avoid_host and w["id"] in avoid and free_choice and not t.get("pin_worker") and yield_once(
                others, lambda o: o["id"] not in avoid and s.eligible(t, o)):
            continue
        adapter = bind["adapter"] if bind else s.pick_adapter(t, w, s.session_row(t))
        if (not ranked and t.get("policy_overridden") and t.get("policy_items") and not s.session_row(t)
                and any(s.model_gateway.first(s, x, adapter) for x in [w, *others])):
            # A fixed executor still has an account preference. Keep the existing
            # override for installations without a gateway.
            ranked = s.policy_rank(t, w, adapter) is not None
        if ranked and others:
            # Compare available pollers by policy before load. Never wait for an idle heartbeat alone.
            rank = s.policy_rank(t, w, adapter)
            mine_key = s.source_policy.account_key(t, w, s.source_policy.choose(t, w, adapter))

            def better(o):
                if not avoid_host and free_choice and o["id"] in avoid and w["id"] not in avoid:
                    return False
                if not s.worker_room(o) or not s.eligible(t, o):
                    return False
                sessions = s.project_candidates(t, o) if s.project_auto(t) else None
                other = sessions[0]["adapter"] if sessions else s.pick_adapter(t, o)
                other_rank = s.policy_rank(t, o, other)
                if other_rank is None or rank is None:
                    return False
                # at the same policy rank, an equally loaded machine with a warm cache wins the tie
                warm = o["host"] in preferred_hosts and load_of(o) <= mine
                can_choose = free_choice or (bind and sessions and spread_on)
                if other_rank == rank and can_choose and mine_key is not None:
                    # 多个订阅号之间: the plan says which account of the same subscription goes first
                    key = s.source_policy.account_key(t, o, s.source_policy.choose(t, o, other))
                    if key is not None and key != mine_key:
                        return key < mine_key
                return other_rank < rank or (other_rank == rank and can_choose and (load_of(o) < mine or warm))

            if yield_once(others, better):
                continue
        # subscription first (2026-12-12): a paid executor leaves a free-choice task to an idle-polling
        # worker that would run it on a subscription account; when none is idle, the paid one takes it
        # an earlier change, prefer = claude_code / codex: a worker that cannot offer that executor leaves the task to an
        # idle-polling one that can; with none idle it takes it itself (a preference, never a wait). The
        # subscription rule then only yields to a worker that is as good on the preferred executor.
        want = t.get("prefer") if t.get("prefer") in s.EXECUTOR_NAMES else None
        if not ranked and free_choice and not t.get("pin_worker"):
            # A lighter paid poller would immediately yield back to the busier
            # subscription poller. Compare load only within the same preference
            # tier, as for ranked orders. Never yield back to a retry we avoided.
            def preference(x, a):
                return (bool(want and a != want), s.paid_account(x["host"], a))

            my_tier = preference(w, adapter)

            def preferred_executor(o):
                if not avoid_host and o["id"] in avoid and w["id"] not in avoid:
                    return False
                if not s.eligible(t, o):
                    return False
                tier = preference(o, s.pick_adapter(t, o))
                return tier < my_tier or (tier == my_tier and load_of(o) < mine)

            if yield_once(others, preferred_executor):
                continue
        # leave an independent new order to an idle-polling machine that recently succeeded on
        # this project / kind of order, only when it is at least as good on load, subscription and prefer.
        # If no preferred machine is idle-polling right now, take it here at once (never wait for one).
        if not ranked and free_choice and preferred_hosts:
            preferred = set(preferred_hosts)

            def warm_takes(o):
                if not avoid_host and o["id"] in avoid and w["id"] not in avoid:
                    return False
                if o["host"] not in preferred or not s.eligible(t, o):
                    return False
                if not s.worker_room(o) or load_of(o) > mine:
                    return False
                other = s.pick_adapter(t, o, None)
                if not other or (want and adapter == want and other != want):
                    return False
                return not (not s.paid_account(w.get("host"), adapter) and s.paid_account(o.get("host"), other))

            if yield_once(others, warm_takes):
                continue
        spread_note = None
        if (spread_on and free_choice and s.independent_new_task(t) and not t.get("pin_worker")
                and not t.get("_holder") and not t.get("_handoff")
                and not (t.get("branch_repair") or s.checkout_features(t))):
            # The preference has already been offered to live polls. Heartbeat-only
            # rivals can explain the choice but cannot reserve an order.
            if others or len(queued) == 1:
                verdict, note = s.host_spread.decide(s.spread_host(w["host"], spread_cache),
                                                   s.spread_rivals(t, w, adapter, avoid_host, avoid, spread_cache),
                                                   None, 0)
                if verdict == "take":
                    spread_note = note
        if saved:
            checked = poll.get("_verified_inputs")
            inputs = s.refs.lease_inputs(s, t, saved, checked)
            if not inputs:
                continue
        else:
            # API-SEL / WB-ATTACH: exactly the chosen files (frozen list, or an older submission's own rule): an
            # unchosen row, ready or still uploading, is neither delivered nor waited for. Every chosen file must
            # be here, ready and downloadable: one deleted, expired, broken or unsigned holds the order back.
            expected = s.lease_inputs_selected(t["id"])
            if expected is None:
                continue   # an older order whose files cannot be proven: held, never leased short or extra
            inputs = s.task_attachments(t["id"], s.LEASE_URL_TTL, "input") if expected else []
            if {a["id"] for a in inputs} != expected or any(a.get("status") != "ready" for a in inputs):
                continue
        if any(not a.get("url") for a in inputs):
            continue  # Never start an agent with a silently incomplete input set.
        if s.model_gateway.home_first(s, t, w):
            continue   # its conversation is on the machine it just ran on: that one gets a moment to take it back
        # the adapter actually used is written back (tasks.adapter); the worker gets it in the lease
        return t["id"], w["id"], adapter, s.source_policy.choose(t, w, adapter).source
    return None
