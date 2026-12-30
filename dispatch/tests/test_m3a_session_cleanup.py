"""M3A acceptance: session dir cleanup.

  .venv/bin/python tests/test_m3a_session_cleanup.py

Against the running local server, with a throwaway test worker and a throwaway work root
(~/agent-runtime-work/.m3a-test-<rand>): an 8-day-old s_ dir + sessions row must be removed by one
cleanup run; a fresh dir + row must stay. Also: an old orphan dir (no row) goes, a fresh orphan stays.
Everything the test creates is removed at the end.
"""
import asyncio
import os
import shutil
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from common import config  # noqa: E402
from common.sessions import session_dir_name  # noqa: E402
from worker.main import Worker  # noqa: E402  (loads env)
from tests.live_enroll import use_own_token  # noqa: E402


def iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def test_cleanup_removes_only_stale_sessions():
    tag = uuid.uuid4().hex[:8]
    root = Path(config.get("AGENT_RUNTIME_WORK_ROOT")) / f".m3a-test-{tag}"
    old_key, new_key = f"m3a-old-{tag}", f"m3a-new-{tag}"
    old_dir, new_dir = root / session_dir_name(old_key), root / session_dir_name(new_key)
    orphan_old, orphan_new = root / f"s_orphanold{tag}", root / f"s_orphannew{tag}"
    db = sqlite3.connect(config.get("AGENT_RUNTIME_DB"))

    async def run():
        w = Worker()
        use_own_token(w, f"m3a-test-{tag}")
        w.work_root = root
        await w.register()
        wid = w.worker_id
        try:
            for d in (old_dir, new_dir, orphan_old, orphan_new):
                d.mkdir(parents=True)
                (d / "note.txt").write_text("x")
            eight_days = time.time() - 8 * 86400
            for d in (old_dir, orphan_old):
                os.utime(d, (eight_days, eight_days))
            with db:
                db.execute("INSERT INTO sessions VALUES(?,?,?,?,?)", (old_key, wid, "claude_code", "native-old", iso(8)))
                db.execute("INSERT INTO sessions VALUES(?,?,?,?,?)", (new_key, wid, "claude_code", "native-new", iso(0)))

            removed = await w.cleanup_sessions()
            print(f"cleanup removed: {removed}")

            rows = {r[0] for r in db.execute("SELECT session_key FROM sessions WHERE worker_id=?", (wid,))}
            assert old_key not in rows, "8-day-old sessions row should be gone"
            assert not old_dir.exists(), "8-day-old session dir should be gone"
            assert not orphan_old.exists(), "8-day-old orphan dir should be gone"
            assert new_key in rows, "fresh sessions row must stay"
            assert new_dir.exists() and (new_dir / "note.txt").exists(), "fresh session dir must stay"
            assert orphan_new.exists(), "fresh orphan dir must stay"
            print(f"old row gone={old_key not in rows} old dir gone={not old_dir.exists()} | "
                  f"new row kept={new_key in rows} new dir kept={new_dir.exists()} | "
                  f"orphan old gone={not orphan_old.exists()} orphan new kept={orphan_new.exists()}")
        finally:
            await w.post("/w/deregister", {"worker_id": wid})  # also drops its token rows
            with db:
                db.execute("DELETE FROM sessions WHERE worker_id=?", (wid,))
                db.execute("DELETE FROM workers WHERE id=?", (wid,))
            shutil.rmtree(root, ignore_errors=True)
            await w.http.aclose()

    asyncio.run(run())


if __name__ == "__main__":
    test_cleanup_removes_only_stale_sessions()
    print("M3A cleanup test: ok")
