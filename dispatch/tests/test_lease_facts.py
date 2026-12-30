"""A comparison pass pays a bounded number of SQL statements, including busy hosts."""
import pytest

from sources_util import pool  # noqa: F401


@pytest.mark.parametrize("pool", [":memory:"], indirect=True)
def test_machine_reads_do_not_grow_per_candidate(pool):
    s = pool.s
    wids = []
    for n in range(20):
        host = f"box{n}"
        wid = pool.machine(host, slots=5, pct=70)
        wids.append(wid)
        s.note_machine(host, dict(mem_total_mb=16000, mem_avail_mb=12000, disk_free_mb=5000, cpu_busy_pct=10))
        s.db.run("""INSERT INTO tasks(id,created_at,status,kind,title,prompt,worker_id,worker_host,
                    resource_class,adapter,leased_at) VALUES(?,?,'running','run','job','job',?,?,'heavy','codex',?)""",
                 f"job{n}", s.now(), wid, host, s.now(-100))
    s.db.run("INSERT INTO repo_denials VALUES(?,?,?)", wids[-1], s.normalize_repo("a/b"), s.now(100))

    def count(size):
        calls = []
        s.db.conn._c.set_trace_callback(calls.append)
        try:
            with s.heavy_poll_scope(fresh=True):
                st = s.source_policy.state()
                st.compare = True
                st.picks = {}
                workers = {w["id"]: w for w in s.lease_inventory()}
                for wid in wids[:size]:
                    w = workers[wid]
                    host = w["host"]
                    assert s.worker_room(w) == 9
                    assert s.host_heavy_running(host) == 1
                    assert s.host_heavy_limit(host) >= 0
                    assert s.host_slot_total(host) == 10
                    assert s.host_mem_room(host)["mem_running"] == 1
                    assert s.repo_denied({"repo": "a/b"}, w) == (wid == wids[-1])
                    assert s.spread_host(host, {})["running"] == 1
                    assert s.worker_token_kind(wid) == "shared"
                    assert s.source_policy._account(st, "rotate", host, "codex") == ""
                    assert s.pool_policy(host)["state"] == "public"
        finally:
            s.db.conn._c.set_trace_callback(None)
        return len(calls)

    s.source_policy.settings(s.db)  # Warm the immutable version snapshot equally for both passes.
    assert count(2) == count(20)
