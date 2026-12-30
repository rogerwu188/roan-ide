f"""2026-12-22 inventory of five machines ({4:d}#: 102 GiB of task directories, almost all finished and clean, 38 GiB
free). Rule 7 (the 24-hour strip) is superseded by example-change (test_ret1_retention.py): within the retention period a
checkout goes only when the disk is short, as before. Rule 8: the receipt says why the kept ones still take space;
rule 4 fix: unused caches after 3 days, half-built .git.tmp after an hour. Temporary directories, synthetic
repositories and a local file:// remote only."""
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone

import pytest

from test_strip1_checkout import GB, LOW, entry, git, lab  # noqa: F401
from worker import cleanup, storage
from worker.clean_policy import Policy
from lease_rows import leased
from page_source import chinese

PLENTY = (38 * GB, 100 * GB)      # 示例工位: far above the cleanup target


@pytest.mark.parametrize("code,age_h,room,due", [
    ("session_latest", 30, PLENTY, False),       # within the retention period only under pressure, as before
    ("outputs_not_uploaded", 30, LOW, False),
    ("session_latest", 10, LOW, True),
    ("continuable", 10, LOW, True),
    ("retention", 1, LOW, False),                # under 2 hours: only below the 2 GB alert line
    ("retention", 1, (1 * GB, 100 * GB), True),
    ("not_finished", 30, LOW, False),
    ("unknown", 30, PLENTY, False),
])
def test_strip_due(code, age_h, room, due):
    facts = {"status": "succeeded", "finished_age_s": int(age_h * 3600)}
    assert cleanup.strip_due(code, facts, *room) is due


def test_plenty_of_disk_keeps_checkouts_within_the_period(lab):
    aged, aged_facts = lab["task"](1, age_h=30)
    cleanup.strip_kept(lab["policy"], [entry(aged, aged_facts)], lambda: PLENTY)
    assert (aged / "repo").is_dir()


def test_busy_directory_untouched(lab):
    path, facts = lab["task"](5, age_h=30)
    (path / "attachments").mkdir()
    (path / "attachments/in.csv").write_text("a,b\n")
    lab["policy"].busy.add(path.name)
    cleanup.strip_kept(lab["policy"], [entry(path, facts)], lambda: LOW)
    assert (path / "repo").is_dir() and (path / "attachments/in.csv").exists()


@pytest.mark.parametrize("how", ["flag", "pattern"])
def test_protected_directory_keeps_everything(lab, how):
    path, facts = lab["task"](10 + len(how), age_h=30)
    (path / "attachments").mkdir()
    (path / "attachments/in.csv").write_text("a,b\n")
    if how == "flag":
        (path / ".keep").touch()
    else:
        lab["policy"].patterns.append(str(path / "repo/work.txt"))
    cleanup.strip_kept(lab["policy"], [entry(path, facts)], lambda: LOW)
    assert (path / "repo/work.txt").exists() and (path / "attachments/in.csv").exists()
    assert lab["policy"].finished["checkout_kept_reasons"] == {"protected": 1}


def test_receipt_says_why_kept_directories_take_space(lab):
    policy = lab["policy"]
    dirty, dirty_facts = lab["task"](6, age_h=30)
    (dirty / "repo/new.txt").write_text("uncommitted" * 10000)
    unpushed, unpushed_facts = lab["task"](7, push=False, age_h=30)
    stripped, stripped_facts = lab["task"](8, age_h=30)
    young, _ = lab["task"](9, age_h=1)
    for path, code in ((dirty, "session_latest"), (unpushed, "session_latest"), (stripped, "session_latest"),
                       (young, "retention")):
        cleanup.finished_keep(policy, code, count=False, path=path)
    cleanup.strip_kept(policy, [entry(dirty, dirty_facts), entry(unpushed, unpushed_facts),
                                entry(stripped, stripped_facts)], lambda: LOW)
    storage.scan(policy.work, [], state_path=policy.work / ".state/storage.json")
    policy.sizes = type(policy.sizes)(policy.work)
    cleanup.kept_breakdown(policy)
    s = policy.finished
    assert "_kept" not in s
    by = s["kept_by_reason"]
    assert {k: v["n"] for k, v in by.items()} == {"dirty": 1, "unpushed_kept": 1, "checkout_stripped": 1,
                                                  "retention": 1}
    assert by["dirty"]["bytes"] > by["checkout_stripped"]["bytes"]
    assert s["kept_top"][0] == {"task": dirty.name, "bytes": by["dirty"]["bytes"], "reason": "dirty"}
    assert len(s["kept_top"]) == 4
    text = cleanup.finished_text(s)
    assert "保留占用：有未提交改动 1 个共 " in text and "未推送 1 个共 " in text and f"最大：{dirty.name}（" in text


# ------------------------------------------------------------------ rule 4 fix: caches

def bare(path, origin="git@github.com:org/repo.git"):
    subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", origin], check=True)
    return path


def age(path, days):
    when = time.time() - days * 86400
    for p in [path, *path.rglob("*")]:
        os.utime(p, (when, when), follow_symlinks=False)


def test_unused_cache_goes_after_three_days(tmp_path):
    root = tmp_path / "work"
    (root / ".mirrors").mkdir(parents=True)
    old, recent, borrowed = (bare(root / f".mirrors/{n}-0123abcd.git") for n in ("old", "recent", "borrowed"))
    age(old, 4)
    age(recent, 2)
    age(borrowed, 10)
    dot = root / f"projects/p/t_{1:016x}/repo/.git"
    (dot / "objects/info").mkdir(parents=True)
    (dot / "objects/info/alternates").write_text(str(borrowed / "objects") + "\n")
    policy = Policy(root, set())
    assert cleanup.mirrors(root, policy) == 1 and not old.exists() and recent.exists() and borrowed.exists()
    assert (borrowed / cleanup.MIRROR_BORROWED).exists()               # stamped: days count from the last borrower
    subprocess.run(["rm", "-rf", str(root / "projects")], check=True)
    assert cleanup.mirrors(root, policy) == 0 and borrowed.exists()    # borrowed until just now
    when = time.time() - 4 * 86400
    os.utime(borrowed / cleanup.MIRROR_BORROWED, (when, when))
    assert cleanup.mirrors(root, policy) == 1 and not borrowed.exists()


def test_half_built_cache_goes_after_an_hour(tmp_path):
    root = tmp_path / "work"
    (root / ".mirrors").mkdir(parents=True)
    stale = bare(root / ".mirrors/x-0123abcd.git.tmp")
    fresh = bare(root / ".mirrors/y-0123abcd.git.tmp")
    held = bare(root / ".mirrors/z-0123abcd.git.tmp")
    age(stale, 1 / 12)                                                   # two hours
    age(held, 1 / 12)
    proc = subprocess.Popen(["sleep", "30"], cwd=held)                  # a process working in it
    try:
        time.sleep(0.2)
        cleanup.mirrors(root, Policy(root, set()))
        assert not stale.exists() and fresh.exists() and held.exists()
    finally:
        proc.kill()
        proc.wait()


# ------------------------------------------------------------------ server

def test_server_facts_and_receipt(tmp_path, monkeypatch):
    from server import app as server, task_status
    db = server.DB(str(tmp_path / "s.db"))
    monkeypatch.setattr(server, "db", db)
    now = datetime.now(timezone.utc)
    stamp = (now - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
              VALUES('w','w','pc','[]','[]','online',1,?)""", server.now())
    tid = f"t_{2:016x}"
    db.run("INSERT INTO tasks(id,kind,status,worker_id,project,finished_at,prompt) VALUES(?,?,?,?,?,?,?)",
           tid, "run", "succeeded", "w", "default", stamp, "x")
    leased(db, tid, "w", "pc")
    facts = task_status.lookup(db, "w", [tid], now=now)["tasks"][tid]
    assert facts["status"] == "succeeded" and "output_sha256" not in facts   # no per-file rules any more
    raw = {"retention_days": 3.0, "expired": 2, "unsalvaged": [f"t_{3:016x}", "../x"], "removed": 1, "freed_bytes": 2 * 2**30, "kept": 2, "kept_reasons": {"session_latest": 2},
           "checkout_removed": 3, "checkout_freed_bytes": 5 * 2**30, "files_removed": 4, "files_freed_bytes": 2**20,
           "kept_by_reason": {"dirty": {"n": 1, "bytes": 8 * 2**30}, "unverifiable": {"n": 1, "bytes": 2**30}},
           "kept_top": [{"task": f"t_{4:016x}", "bytes": 8 * 2**30, "reason": "dirty"},
                        {"task": "../../etc", "bytes": 1, "reason": "dirty"}]}
    kept = server.cleanup_finished(raw)
    assert kept["kept_top"] == [raw["kept_top"][0]] and kept["checkout_removed"] == 3
    text = server.cleanup_finished_text(kept)
    assert kept["unsalvaged"] == [f"t_{3:016x}"] and "files_removed" not in kept
    assert text.startswith(f"保留期 3 天：到期删除 2 个，其中 1 个未保全（t_{3:016x}）。已结束任务目录")
    assert "回收代码副本 3 份 5.00 GB" in text
    assert f"保留占用：有未提交改动 1 个共 8.00 GB、无法核对 1 个共 1.00 GB；最大：t_{4:016x}（8.00 GB，有未提交改动）" in text
    html = chinese(open(server.__file__.replace("app.py", "static/admin.html"), encoding="utf-8").read())
    assert '"保留的任务文件"' in html and "kept_by_reason" in html and "kept_top" in html
    assert 'careRow("保留期", `${f.retention_days} 天`)' in html
