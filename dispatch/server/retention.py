"""Scheduled cleanup. Avoid taking the SQLite writer when nothing is due."""


def prune(db, table, condition, *args, limit=None):
    # Table and condition are SQL constants from the reapers, never request
    # data. Repeat the predicate on DELETE in case a concurrent renewal won.
    if not db.one(f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1", *args):
        return
    if limit:
        condition = f"rowid IN (SELECT rowid FROM {table} WHERE {condition} LIMIT {int(limit)})"
    db.run(f"DELETE FROM {table} WHERE {condition}", *args)
