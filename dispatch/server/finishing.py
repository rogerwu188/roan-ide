"""An order whose executor has ended while its worker still pushes the code or uploads the files.

The worker's `finishing` reports (worker/finishing.py) arrive on the events route and leave the batch before anything
else looks at it: never stored as events, no progress, tokens or renewal. One row per order holds the last one, for
that round only (attempt + leased_at). Without a report (an older worker) both fields are null.

Shown the same in the task list, the detail and the event stream:
  finishing      null, or {stage, file, n, of, done, size, pct, since, at}; only while the order is running
                 done / size: bytes over all files; at: when a number last changed
  agent_done_at  when the executor of this round ended; stays once the order is finished
The detail also gives result.final_text as soon as the executor has ended. The copy kept for that is dropped when the
order ends or goes to another round."""
import json

EVENT = "finishing"
STAGES = ("push", "upload")
MAX_TEXT = 1 << 20
MAX_AGO_S = 7 * 86400
FACTS = ("stage", "file", "n", "total", "done", "size")
FIELDS = "task_id, attempt, leased_at, agent_done_at, stage, file, n, total, done, size, since, at"

SCHEMA = """
CREATE TABLE IF NOT EXISTS task_finishing(
 task_id TEXT PRIMARY KEY, attempt INT, leased_at TEXT, agent_done_at TEXT NOT NULL,
 stage TEXT, file TEXT, n INT, total INT, done INT, size INT, since TEXT, at TEXT, final_text TEXT);
CREATE INDEX IF NOT EXISTS task_finishing_text ON task_finishing(task_id) WHERE final_text IS NOT NULL;
"""


def _count(value, top=1 << 53):
    return value if type(value) is int and 0 <= value <= top else None


def clean(payload):
    """The report's known fields, else None: a report with anything wrong in it is dropped whole."""
    if not isinstance(payload, dict):
        return None
    ago = _count(payload.get("done_ago_s"))
    stage = payload.get("stage")
    if ago is None or stage not in (None, *STAGES):
        return None
    out = dict.fromkeys(FACTS)
    out.update(stage=stage, done_ago=min(ago, MAX_AGO_S),
               stage_ago=min(_count(payload.get("stage_ago_s")) or 0, ago, MAX_AGO_S), final_text=None)
    if stage == "upload":
        name, n, of, done, size = (payload.get(k) for k in ("file", "n", "of", "done", "size"))
        if (not isinstance(name, str) or None in (_count(n), _count(of), _count(done), _count(size))
                or not 1 <= n <= of):
            return None
        out.update(file=name[:200], n=n, total=of, done=min(done, size), size=size)
    text = payload.get("final_text")
    if text is not None:
        if not isinstance(text, str):
            return None
        out["final_text"] = text[:MAX_TEXT]
    return out


def split(events: list) -> tuple:
    """(everything else, the finishing reports)"""
    rest, reports = [], []
    for e in events:
        (reports if isinstance(e, dict) and e.get("kind") == EVENT else rest).append(e)
    return rest, reports


def _same_round(row, t) -> bool:
    return bool(row) and row["attempt"] == int(t.get("attempt") or 0) and \
        (row["leased_at"] or "") == (t.get("leased_at") or "")


def take(db, t: dict, owner, reports: list, now, redact) -> None:
    """Keep the last valid report. Needs this round's proof, like the stall signals."""
    if owner.attempt is None or owner.leased_at is None or owner.attempt != t["attempt"] or owner.leased_at != t["leased_at"]:
        return
    good = [r for r in (clean(e.get("payload")) for e in reports) if r]
    if not good:
        return
    new = good[-1]
    text = next((r["final_text"] for r in reversed(good) if r["final_text"] is not None), None)
    if text is not None:
        text = redact(text)
    if new["file"]:
        new["file"] = redact(new["file"])
    row = db.one(f"SELECT {FIELDS} FROM task_finishing WHERE task_id=?", t["id"])
    if not _same_round(row, t):
        row = None
    ended = row["agent_done_at"] if row else now(-new["done_ago"])
    since = row["since"] if row and row["stage"] == new["stage"] else max(ended, now(-new["stage_ago"]))
    ts = now()
    # A repeated request is no progress. Do not copy the answer into every update.
    if row:
        if any(row[k] != new[k] for k in FACTS):
            db.run("""UPDATE task_finishing SET stage=?, file=?, n=?, total=?, done=?, size=?, since=?, at=?
                      WHERE task_id=?""", *(new[k] for k in FACTS), since, ts, t["id"])
        if text is not None:
            db.run("UPDATE task_finishing SET final_text=? WHERE task_id=? AND final_text IS NULL", text, t["id"])
        return
    db.run("""INSERT OR REPLACE INTO task_finishing(task_id, attempt, leased_at, agent_done_at, stage, file, n, total,
              done, size, since, at, final_text) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
           t["id"], t["attempt"], t["leased_at"], ended,
           *(new[k] for k in FACTS), since, ts, text)


def complete(db, t, owner, now):
    """A very short push or an empty outputs/ can finish before its first report reaches the server."""
    ended = of(db, t)["agent_done_at"]
    ago = _count(getattr(owner, "agent_done_ago_s", None))
    if not ended and ago is not None and owner.attempt == t["attempt"] and owner.leased_at == t["leased_at"]:
        ended = now(-min(MAX_AGO_S, ago))
    if ended:
        # Keep only the timestamp. The terminal result owns the text from here on.
        db.run("INSERT OR REPLACE INTO task_finishing(task_id,attempt,leased_at,agent_done_at) VALUES(?,?,?,?)",
               t["id"], t["attempt"], t["leased_at"], ended)


def _view(row):
    if not row["stage"]:
        return None
    done, size = row["done"], row["size"]
    return {"stage": row["stage"], "file": row["file"], "n": row["n"], "of": row["total"], "done": done, "size": size,
            "pct": None if done is None else done * 100 // size if size else 0, "since": row["since"], "at": row["at"]}


def fields(row, t: dict) -> dict:
    mine = _same_round(row, t)
    return {"finishing": _view(row) if mine and t.get("status") == "running" else None,
            "agent_done_at": row["agent_done_at"] if mine else None}


def of(db, t: dict) -> dict:
    return fields(db.one(f"SELECT {FIELDS} FROM task_finishing WHERE task_id=?", t["id"]), t)


def annotate(db, tasks: list) -> None:
    """Both fields for a list of orders (each with id, status, attempt, leased_at)."""
    ids = [t["id"] for t in tasks if t.get("leased_at")]
    rows = {}
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        # never the text: it can be large
        for r in db.all(f"""SELECT {FIELDS}
                            FROM task_finishing WHERE task_id IN ({','.join('?' * len(part))})""", *part):
            rows[r["task_id"]] = r
    for t in tasks:
        t.update(fields(rows.get(t["id"]), t))


def detail(db, t: dict, out: dict) -> None:
    row = db.one("SELECT * FROM task_finishing WHERE task_id=?", t["id"])
    out.update(fields(row, t))
    if t["status"] == "running" and not out.get("result") and _same_round(row, t) and row["final_text"] is not None:
        out["result"] = {"final_text": row["final_text"]}


def sweep(db) -> None:
    """Drop the texts nobody is shown any more: the order's own result has them, or the round is over."""
    for r in db.all("""SELECT f.task_id FROM task_finishing f LEFT JOIN tasks t ON t.id=f.task_id
                       WHERE f.final_text IS NOT NULL AND (t.id IS NULL OR t.status NOT IN ('leased','running')
                       OR t.attempt IS NOT f.attempt OR t.leased_at IS NOT f.leased_at)"""):
        db.run("UPDATE task_finishing SET final_text=NULL WHERE task_id=?", r["task_id"])


def stream(state: dict) -> dict:
    """No id: a client resumes by the ids of stored events."""
    data = json.dumps({"ts": (state["finishing"] or {}).get("at") or state["agent_done_at"], **state}, ensure_ascii=False)
    return {"event": EVENT, "data": data}
