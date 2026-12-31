"""One read per small table for a console listing, instead of one per machine, worker or project.

Inside scope() the per-item helpers of server.app (worker_load, machine_row, pool_policy, host_running ...) take their
rows from here; outside it they run their own SQL as before. Only the listings behind the console's GETs open a scope:
the lease path never does, so its checks always read the database, inside their own transaction.

Pages may reuse a batch for the same caller during a single refresh."""
import contextvars
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps

_ACTIVE = contextvars.ContextVar("ar_console_batch", default=None)
# Switch all three together at the listing boundary. A lease can then look up
# its policy and admission facts directly, without checking the listing per fact.
sources = contextvars.ContextVar("agent_runtime_sources", default=None)
heavy_poll = contextvars.ContextVar("agent_runtime_heavy_poll", default=None)

# name -> (the key its rows are looked up by, the read). {now}: the time the scope read the table.
TABLES = {
    "workers": ("host", "SELECT * FROM workers ORDER BY id"),
    "worker_self": ("worker_id", "SELECT * FROM worker_self"),
    "worker_order": ("id", "SELECT id FROM workers ORDER BY rowid"),    # the order they were registered in
    "machines": ("host", "SELECT host, num, note, updated_at FROM machines"),
    "machine_info": ("host", "SELECT * FROM machine_info"),
    "machine_space": ("host", "SELECT host, report, reported_at FROM machine_space"),
    "machine_cleanup": ("host", "SELECT host, report FROM machine_cleanup"),
    "deep_delete": ("host", "SELECT * FROM deep_delete"),
    "cleanup_asked": ("host", """SELECT m.host, m.requested_at FROM machine_cleanup_manual m
                                 JOIN disk_cleanup_requests r ON r.id=m.request_id"""),
    "machine_leases": ("host", "SELECT * FROM machine_leases"),
    "disk_policy": ("host", "SELECT host, gib, low FROM disk_policy"),
    "adapter_usage": ("host", "SELECT * FROM adapter_usage"),
    "worker_mem": ("host", "SELECT worker_id, host, report, reported_at FROM worker_mem"),
    "heavy_limit": ("host", "SELECT host, heavy_limit, mode FROM machine_heavy_limit"),
    "heavy_rules": ("host", """SELECT host, rules FROM machine_heavy_rules_log
                               WHERE seq IN (SELECT MAX(seq) FROM machine_heavy_rules_log GROUP BY host)"""),
    "codex_confirmed": ("key", "SELECT key, value FROM meta WHERE key>='codex:confirmed:' AND key<'codex:confirmed;'"),
    "worker_meta": ("worker_id", "SELECT worker_id, wnum FROM worker_meta"),
    "worker_tokens": ("worker_id", """SELECT rowid, worker_id, created_at, revoked_at, owner_email, owner_member_id, bound_host,
                                      pending_host FROM worker_tokens ORDER BY rowid"""),
    "account_checks": ("worker_id", "SELECT * FROM account_checks WHERE current=1"),
    "gemini_site": ("worker_id", "SELECT * FROM gemini_site"),
    "worker_restarts": ("worker_id", "SELECT * FROM worker_restarts"),
    "worker_sessions": ("worker_id", """SELECT project, name, adapter, worker_id, gemini_binding FROM project_sessions
                                        WHERE closed_at IS NULL ORDER BY project, name"""),
    "repo_denials": ("worker_id", "SELECT worker_id, repo, expires_at FROM repo_denials ORDER BY repo"),
    "removed_workers": ("worker_id", "SELECT worker_id FROM removed_workers"),
    "members": ("email", "SELECT project, email, instance_id, name FROM members"),
    "staff_numbers": ("project", "SELECT no, kind, project, code FROM staff_numbers"),
    "projects": ("name", "SELECT name, display_name FROM projects"),
    "project_repos": ("project", "SELECT project, repo FROM project_repos ORDER BY rowid"),
    "project_repo_keys": ("project", "SELECT project, repo FROM project_repos ORDER BY project, repo_key"),
    "project_repo_grants": ("project", "SELECT project, repo FROM project_repo_grants ORDER BY project, repo_key"),
    "project_leads": ("project", "SELECT project, email FROM project_leads"),
    "project_sessions": ("project", """SELECT project, COUNT(*) n FROM project_sessions WHERE closed_at IS NULL
                                       GROUP BY project"""),
    "project_trust": ("project", """SELECT * FROM project_requests WHERE id IN
                                    (SELECT MAX(id) FROM project_requests WHERE kind='trust' GROUP BY project)"""),
    "project_repo_requests": ("project", """SELECT r.*,d.repo,d.set_default FROM project_requests r
                                            JOIN repo_request_details d ON r.id=d.request_id
                                            WHERE r.kind='repo' AND r.id IN (SELECT MAX(id) FROM project_requests
                                              WHERE kind='repo' GROUP BY project, subject) ORDER BY r.id DESC"""),
    "project_tasks": ("p", "SELECT COALESCE(project,'default') p, COUNT(*) n FROM tasks GROUP BY 1"),
    "project_open_tasks": ("p", """SELECT COALESCE(project,'default') p, kind, status, COUNT(*) n, MIN(created_at) oldest
                                   FROM tasks WHERE status IN ('queued','leased','running') GROUP BY 1, 2, 3"""),
    # Every order a machine holds now. The prompt only where the stored class is missing (resource_class_of).
    "active": ("worker_id", """SELECT t.id, t.title, t.kind, t.status, t.adapter, t.project, t.worker_id, w.host,
                               t.created_at, t.leased_at, t.last_output_at, t.last_lease_renew_at, t.task_type, t.repo,
                               t.push, t.id IN local_snapshot_tasks AS local_snapshot, t.workspace_spec, t.submitter_email, t.client_key_id,
                               t.checkout_paths, t.checkout_only, t.resource_class, t.submitter_member_id,
                               CASE WHEN t.resource_class IN ('light','heavy') THEN NULL ELSE t.prompt END prompt
                               FROM tasks t LEFT JOIN workers w ON w.id=t.worker_id
                               WHERE t.status IN ('leased','running')
                               ORDER BY t.created_at, t.rowid"""),
}


class Batch:
    def __init__(self, db):
        self.db, self.memo, self.at = db, {}, datetime.now(timezone.utc)

    def get(self, key, load):
        """load() once per scope (its result is shared: never change it)."""
        if key not in self.memo:
            self.memo[key] = load()
        return self.memo[key]

    def table(self, name):
        return self.get(name, lambda: self.db.all(TABLES[name][1]))

    def index(self, name, by=None):
        def build():
            out, key = {}, by or TABLES[name][0]
            for row in self.table(name):
                out.setdefault(row[key], []).append(row)
            return out
        return self.get((name, by), build)

    def rows(self, name, key, by=None):
        """Shared rows: a caller that changes one takes a copy."""
        found = self.memo.get((name, by))
        return (self.index(name, by) if found is None else found).get(key, ())

    def row(self, name, key):
        """Like DB.one: a row of the caller's own, or None."""
        found = self.rows(name, key)
        return dict(found[0]) if found else None


current = _ACTIVE.get   # the scope this call runs in, or None


def once(fn):
    """Read once per scope and set of arguments. For reads of settings whose results nobody changes."""
    @wraps(fn)
    def read(*args):
        batch = _ACTIVE.get()
        if batch is None:
            return fn(*args)
        key = (fn, *args)
        if key not in batch.memo:
            batch.memo[key] = fn(*args)
        return batch.memo[key]
    return read


@contextmanager
def scope(db):
    active = _ACTIVE.get()
    if active is not None and active.db is db:
        yield active
        return
    with use(Batch(db)) as batch:
        yield batch


@contextmanager
def use(batch):
    """Enter a listing, or suspend all three caches for a fresh lease check (None)."""
    if batch is not None and batch is current():
        yield batch
        return
    token = _ACTIVE.set(batch)
    previous_sources = sources.set(None)
    previous_poll = heavy_poll.set(None)
    try:
        yield batch
    finally:
        heavy_poll.reset(previous_poll)
        sources.reset(previous_sources)
        _ACTIVE.reset(token)
