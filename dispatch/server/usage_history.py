"""Historical machine defaults from lease snapshots and confirmed models only."""
from datetime import date

from common.executors import CLOUD_PLATFORMS
from server import official_prices, run_models, token_usage, usage_backfill, usage_costs, usage_estimates

# phase 0 = collect the original facts, 1 = price against the completed
# history, 2 = published. The inferred columns never participate in voting.
SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_history(
    task_id TEXT, part INTEGER, phase INTEGER DEFAULT 0, revision INTEGER DEFAULT 0,
    host TEXT, day TEXT, executed TEXT, reported TEXT, account TEXT,
    inferred TEXT, channel_account TEXT, supplement TEXT, basis TEXT,
    PRIMARY KEY(task_id,part)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS usage_history_work ON usage_history(phase,task_id,part) WHERE phase<2;
CREATE INDEX IF NOT EXISTS usage_history_machine ON usage_history(host,day,executed);
CREATE INDEX IF NOT EXISTS usage_history_model ON usage_history(host,executed,day) WHERE reported IS NOT NULL;
CREATE INDEX IF NOT EXISTS usage_history_account ON usage_history(host,executed,day) WHERE account IS NOT NULL;
"""


def known_account(value):
    if value in ("subscription", "api", "relay", "TeamRelay", *CLOUD_PLATFORMS.values()):
        return value
    if isinstance(value, str) and value.startswith("relay:"):
        return value


def _single(adapter, names):
    if len(names) == 1:
        model = next(iter(names))
        if adapter in usage_costs.BUCKETS and official_prices._source(adapter, model):
            return model


def _reported(evidence, adapter):
    if evidence.get("adapter") != adapter:
        return
    entries = evidence.get("entries")
    if not entries and isinstance(evidence.get("unsplit"), dict):
        entries = [evidence["unsplit"]]
    if isinstance(entries, list) and all(isinstance(e, dict) and isinstance(e.get("model"), str) for e in entries):
        return _single(adapter, {e["model"] for e in entries})


class History:
    def __init__(self, conn):
        self.conn = conn
        self.votes = {}  # scoped to one background batch
        self.tasks = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
        self.events = {r[1] for r in conn.execute("PRAGMA table_info(events)")}

    def observe(self, row):
        """Only the final part may inherit the task's final assignment."""
        tid, part = row["task_id"], row["part"]
        evidence = token_usage.parse(row["evidence"])
        adapter, host, account = row["adapter"], row["host"], known_account(row["account"])
        if adapter not in usage_costs.BUCKETS:
            adapter = evidence.get("adapter")
            if not isinstance(adapter, str) or adapter not in usage_costs.BUCKETS:
                adapter = None
        model = _reported(evidence, adapter)
        if not (account and adapter and model and host):
            lease = worker = None
            if {"id", "kind", "payload", "task_id"} <= self.events:
                leases = usage_backfill.leases(self.conn, {"id": tid})
                if type(part) is int and 0 <= part < len(leases):
                    lease, worker, executed = leases[part]
                    adapter = adapter or executed
                    snapshot = self.conn.execute("SELECT host,account FROM token_leases WHERE event_id=?",
                                                 (lease,)).fetchone()
                    if snapshot:
                        host = host or snapshot[0]
                        account = account or known_account(snapshot[1])
            if {"id", "adapter", "worker_id"} <= self.tasks:
                optional = ",".join(k if k in self.tasks else f"NULL AS {k}"
                                    for k in ("run_models", "leased_at", "finished_at"))
                task = self.conn.execute(f"SELECT adapter,worker_id,{optional} FROM tasks WHERE id=?", (tid,)).fetchone()
                if task:
                    if row["orders"]:
                        adapter = adapter or task["adapter"]
                        worker = worker or task["worker_id"]
                    host = host or worker
                    if not model and worker and task["run_models"]:
                        if adapter == "gemini":
                            names = usage_costs.gemini_history(task, worker, lease, last=bool(row["orders"]))
                        elif adapter == "claude_code":
                            names = usage_costs.claude_history(task, worker, lease, last=bool(row["orders"]))
                        elif adapter == "codex" and not lease:
                            record = usage_costs._final_report(task, dict(row, adapter=adapter)) if task["finished_at"] else None
                            names = set()
                            if record:
                                facts = record.get("reported")
                                if isinstance(facts, list):
                                    names.update(f["model"] for f in facts if isinstance(f, dict)
                                                 and isinstance(f.get("model"), str) and f.get("source") in
                                                 ("turn.completed", "turn.completed.response", "response.completed.response"))
                                if rollout := usage_costs._record_rollout(record):
                                    names.add(rollout)
                        else:
                            names = usage_backfill._lease_models(task, worker, lease, adapter)
                        model = _single(adapter, names)
        if adapter not in usage_costs.BUCKETS:
            adapter = None
        if not account:
            gateway = self.conn.execute("SELECT vendor FROM gateway_parts WHERE task_id=? AND part=?",
                                        (tid, part)).fetchone()
            if gateway:
                account = "api" if gateway[0] in ("anthropic", "openai", "azure") else "relay"
        return host, row["day"], adapter, model, account

    def nearest(self, row, adapter, field):
        """Two indexed seeks, with a preference for the past at equal distance.
        Count distinct *other* orders. Never treat another attempt as a vote."""
        if not row["machine"] or not adapter:
            return None, None
        # The common case has no competing observation on a sibling lease.
        # Share the result for this machine/day instead of recounting its whole
        # day's orders for every old settlement in the batch.
        sibling = self.conn.execute(f"""SELECT 1 FROM usage_history WHERE task_id=?
            AND host=? AND executed=? AND {field} IS NOT NULL LIMIT 1""",
            (row["task_id"], row["machine"], adapter)).fetchone()
        key = row["machine"], adapter, row["day"], field
        if sibling:
            return self._vote(*key, exclude=row["task_id"])
        if key not in self.votes:
            self.votes[key] = self._vote(*key)
        return self.votes[key]

    def _vote(self, machine, adapter, target, field, exclude=None):
        args = machine, adapter
        where = f"host=? AND executed=? AND {field} IS NOT NULL"
        if exclude is not None:
            where += " AND task_id!=?"
            args += (exclude,)
        days = []
        for op, order in (("<=", "DESC"), (">", "ASC")):
            hit = self.conn.execute(f"""SELECT day FROM usage_history WHERE {where} AND day{op}?
                ORDER BY day {order} LIMIT 1""", (*args, target)).fetchone()
            if hit:
                days.append(hit[0])
                if hit[0] == target:
                    break
        if not days:
            return None, None
        target = date.fromisoformat(target)
        day = min(days, key=lambda d: abs((date.fromisoformat(d) - target).days))
        votes = self.conn.execute(f"""SELECT {field},COUNT(DISTINCT task_id) n FROM usage_history
            WHERE {where} AND day=? GROUP BY 1 ORDER BY n DESC,1 LIMIT 2""", (*args, day)).fetchall()
        if not votes or (field == "account" and len(votes) == 2 and votes[0][1] == votes[1][1]):
            return None, None
        return votes[0][0], day

    def infer(self, row):
        basis = {}
        adapter = row["executed"]
        if not adapter:
            adapter = usage_estimates.structure(row)
            if adapter:
                basis["executor"] = "tokens"
            elif row["machine"]:
                choices = self.conn.execute("""SELECT DISTINCT executed FROM usage_history
                    WHERE host=? AND day=? AND executed IS NOT NULL AND task_id!=? LIMIT 2""",
                    (row["machine"], row["day"], row["task_id"])).fetchall()
                if len(choices) == 1:
                    adapter = choices[0][0]
                    basis["executor"] = "machine"
        elif adapter != row["adapter"]:
            basis["executor"] = "lease"
        account = row["recorded_account"]
        if not account:
            if adapter == "gemini":
                account = "subscription"
            else:
                account, day = self.nearest(row, adapter, "account")
                if day:
                    basis["account_day"] = day
                if account and account.startswith("relay:"):
                    account = "relay"   # never copy another project's custom label
        model = row["reported"]
        if not model and adapter and usage_estimates.outstanding(row):
            model, day = self.nearest(row, adapter, "reported")
            basis["model_day"] = day
            model = model or usage_estimates.default_model(adapter, row["day"])
        return adapter, account, model, basis
