"""make a throwaway scheduler look like the main site before the upgrade: a database with data in it that
this version has not opened yet. Then run the real migration on it."""


def upgrade_existing(s, db=None):
    db = db or s.db
    db.run("DELETE FROM meta WHERE key=?", s.SITE_ORIGIN_KEY)
    if not db.one("SELECT 1 FROM tasks"):
        db.run("INSERT INTO tasks(id,status,created_at,prompt,adapter) VALUES('t_old','cancelled',?,'old','codex')", s.now(-86400))
    db.settle_origin()
    assert s.SITE_EXISTING
