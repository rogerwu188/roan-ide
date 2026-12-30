"""Test helper (not collected by pytest): the rows the scheduler leaves when it hands an order to a worker.

A worker may ask about, or clean, only a directory of an order it was really leased (server/task_status.py
leased_tasks): tasks.worker_id alone is not enough. Tests that insert finished tasks themselves record the lease too."""
import json


def leased(db, task_id, worker_id="w", host="local"):
    db.run("INSERT INTO events(task_id,kind,payload) VALUES(?,'leased',?)", task_id, json.dumps({"worker_id": worker_id}))
    db.run("INSERT INTO token_leases(event_id,host,account) SELECT MAX(id),?,'subscription' FROM events", host)
