"""AR-DB-LOCK: the server's one sqlite connection is used from FastAPI's thread pool. Before the lock, parallel
reads right after an /admin login returned rows with expires_at=None ("登录已过期") or "API misuse" errors.

  .venv/bin/python tests/test_db_threads.py
"""
import os
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["AGENT_RUNTIME_DB"] = str(Path(tempfile.mkdtemp(prefix="ar-dblock-")) / "t.db")

from server import app as appmod  # noqa: E402

ADMIN = "first@example.org"
with patch.dict(os.environ, AGENT_RUNTIME_INITIAL_ADMINS=f"{ADMIN},second@example.org"):
    appmod.init_db()

db = appmod.db
for i in range(40):
    db.run("INSERT INTO sessions_web(token_hash, project, email, created_at, expires_at, last_seen_at) VALUES(?,?,?,?,?,?)",
           f"h{i}", appmod.project(), ADMIN, appmod.now(), appmod.now(86400), appmod.now())
errors = []


def reader(n: int) -> None:
    try:
        for i in range(1500):
            s = db.one("""SELECT s.*, m.role, m.name FROM sessions_web s JOIN members m ON m.project=s.project
                          AND m.email=s.email WHERE s.token_hash=? AND s.project=?""", f"h{(i + n) % 40}", appmod.project())
            if not s or s["expires_at"] is None or s["role"] != "admin":
                errors.append(f"bad row {s}")
            if i % 7 == 0:
                db.run("UPDATE sessions_web SET last_seen_at=? WHERE token_hash=?", appmod.now(), s["token_hash"])
            if i % 11 == 0 and len(db.all("SELECT email FROM members")) != 2:
                errors.append("members count")
    except Exception as e:  # noqa: BLE001
        errors.append(repr(e))


ts = [threading.Thread(target=reader, args=(n,)) for n in range(8)]
[t.start() for t in ts]
[t.join() for t in ts]
assert not errors, errors[:3]
r = db.run("UPDATE sessions_web SET last_seen_at=? WHERE token_hash LIKE 'h%'", appmod.now())
assert r.rowcount == 40 and db.run("INSERT INTO login_codes(email, created_at, expires_at) VALUES('a','b','c')").lastrowid
print("8 threads x 1500 session lookups + updates: 0 bad rows, 0 sqlite errors; rowcount/lastrowid still work")
print("AR-DB-LOCK test: ok")
