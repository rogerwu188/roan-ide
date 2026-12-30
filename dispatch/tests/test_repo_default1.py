"""a new machine on a site that selected no repository is not sent to check, prewarm or ask access
for the internal repository; MIRROR_MISSING is a wait for a mirror, not a missing Python; the worker checks again by
itself (with a backoff) once the mirror can be fetched.

  python -m pytest tests/test_repo_default1.py

Synthetic only: temporary directories under the isolated HOME of tests/conftest.py, local git repositories, fake
installers. No network, no real key, no GitHub call, no download, nothing of a live worker or server.
"""
import asyncio
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from common import config, deployment  # noqa: E402
from server import onboard  # noqa: E402
from worker import provision, runtime, selfcheck  # noqa: E402

LEGACY = "example/roan"
OTHER = "acme/tools"


@pytest.fixture(autouse=True)
def fresh_site(monkeypatch):
    """Every test starts like a machine whose env file names no repository, before hearing from its server."""
    monkeypatch.delenv("AGENT_RUNTIME_REPOS", raising=False)
    monkeypatch.delenv(onboard.REPOS_VAR, raising=False)
    monkeypatch.delenv(onboard.TOKEN_VAR, raising=False)
    config.set_site_repos(None)
    yield
    config.set_site_repos(None)


def worker_standin(caps=None):
    os.environ.setdefault("AGENT_RUNTIME_WORKER_TOKEN", "dummy")
    from worker import main
    w = main.Worker.__new__(main.Worker)
    w.capabilities = caps
    w.selfcheck_wake = asyncio.Event()
    w.selfcheck_only = None
    w.selfcheck_reason = None
    w.onboarding_busy = False
    w.stopping = False
    w.mirror_tries, w.mirror_retry_at = 0, None
    w.deploy_key_seen = None
    w.provisioner = None
    return main, w


# ---------------------------------------------------------------- which repositories

def test_defaults_no_longer_carry_a_repository():
    assert "AGENT_RUNTIME_REPOS" not in config.DEFAULTS and onboard.REPOS_VAR not in config.DEFAULTS
    assert deployment.LEGACY_REPOS == LEGACY


def test_worker_repositories_explicit_then_server_then_legacy(monkeypatch):
    assert config.work_repos() == [LEGACY]                  # an older server that never says: as before
    config.set_site_repos([])
    assert config.work_repos() == []                        # a site that selected none
    config.set_site_repos([OTHER])
    assert config.work_repos() == [OTHER]
    monkeypatch.setenv("AGENT_RUNTIME_REPOS", f"{LEGACY}, {OTHER}")   # explicit multi-repo: exactly that
    assert config.work_repos() == [LEGACY, OTHER]
    monkeypatch.setenv("AGENT_RUNTIME_REPOS", "")           # explicit none
    assert config.work_repos() == []


def test_env_file_value_counts_as_explicit(tmp_path, monkeypatch):
    env = tmp_path / "env"
    env.write_text(f"AGENT_RUNTIME_REPOS={LEGACY}\n")
    monkeypatch.setattr(config, "ENV_FILE", env)
    config.load_env()
    try:
        config.set_site_repos([])
        assert config.work_repos() == [LEGACY]
    finally:
        os.environ.pop("AGENT_RUNTIME_REPOS", None)
    env.write_text("AGENT_RUNTIME_WORKER_NAME=worker\n")
    config.load_env()                                       # no file entry: load_env adds no default
    assert "AGENT_RUNTIME_REPOS" not in os.environ


@pytest.mark.parametrize("host,want", [(None, [LEGACY]), ("agents.roan.example.com", [LEGACY]),
                                       ("samplesite.roan.example.com", []), ("blue.roan.example.com,blue.example", [])])
def test_server_site_default(monkeypatch, host, want):
    if host:
        monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", host)
    assert onboard.allowed_repos() == want and onboard.work_repos() == want
    # a new machine before its first check: only the site's own list, never the internal repository on a mirror
    assert onboard.wanted_repos(None) == want[:1]


def test_server_explicit_setting_kept(monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "samplesite.roan.example.com")
    monkeypatch.setenv(onboard.REPOS_VAR, f"{OTHER},{LEGACY}")
    assert onboard.allowed_repos() == [OTHER, LEGACY]
    monkeypatch.delenv("AGENT_RUNTIME_PUBLIC_HOST")
    monkeypatch.setenv(onboard.REPOS_VAR, "")               # the primary site may also turn it off
    assert onboard.allowed_repos() == [] and onboard.wanted_repos(None) == []


def test_worker_takes_the_server_list(monkeypatch):
    main, w = worker_standin()
    w.note_onboard({})                                      # older server: nothing said, legacy stays
    assert w.repos() == [LEGACY]
    w.note_onboard({"work_repos": []})                      # mirror site, before the first check: no recheck needed
    assert w.repos() == [] and not w.selfcheck_wake.is_set()
    w.capabilities = {"items": {}}
    w.note_onboard({"work_repos": [OTHER, "bad name", 5, "../x", "o/..", ".o/x", OTHER]})
    assert w.repos() == [OTHER] and w.selfcheck_wake.is_set() and w.selfcheck_reason == "repos"
    w.selfcheck_wake.clear()
    w.note_onboard({"work_repos": [OTHER]})                 # the same list: nothing
    assert not w.selfcheck_wake.is_set()
    monkeypatch.setenv("AGENT_RUNTIME_REPOS", LEGACY)        # explicit setting wins, no recheck from the server
    w.note_onboard({"work_repos": []})
    assert w.repos() == [LEGACY] and not w.selfcheck_wake.is_set()


def test_deploy_key_fallback_follows_the_worker_list(tmp_path, monkeypatch):
    from worker import prep, sshkey
    monkeypatch.setenv("AGENT_RUNTIME_SSH_DIR", str(tmp_path))
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    (tmp_path / sshkey.KEY_NAME).touch()
    used = []

    def run(args, cwd, timeout, ctx, stage, env):
        used.append(" -i " in env["GIT_SSH_COMMAND"])
        return (128, "git@github.com: Permission denied (publickey).")
    monkeypatch.setattr(prep, "_git_once", run)
    url = f"git@github.com:{LEGACY}.git"
    config.set_site_repos([])                               # mirror site: the machine key is never tried
    prep._git(["ls-remote", url])
    config.set_site_repos(None)                             # older server: legacy default, as before
    prep._git(["ls-remote", url])
    assert used == [False, False, True]


# ---------------------------------------------------------------- no repository: nothing to check, nothing blocked

def test_no_repository_check_is_clean(tmp_path):
    def never(*a, **k):
        raise AssertionError("no repository: nothing to check")
    items = selfcheck.run([], lambda r: None, probe={"codex": {"health": "ok"}}, check_repo=never, repo_access=never)
    assert items["repo_access"] == {"ok": True, "code": None, "repos": {}}
    assert "python" not in items and items["codex"]["ok"]
    caps = onboard.clean_capabilities(selfcheck.report(items, "onboard", "c", repos=[]))
    assert onboard.blocked_view(caps, "new-box") == []
    assert onboard.missing({"prompt": "写一段文案"}, caps) == []
    # a repository task on such a machine is not blocked by a report about no repository (as before for unknown)
    assert onboard.missing({"prompt": "x", "repo": OTHER}, caps) == []


def test_full_check_drops_items_of_repositories_no_longer_worked_on():
    stale = {"items": {"repo_access": {"ok": False, "code": "REPO_ACCESS_DENIED",
                                       "repos": {LEGACY: {"ok": False, "code": "REPO_ACCESS_DENIED"}}},
                       "python": {"ok": False, "code": "MIRROR_MISSING", "repos": {LEGACY: {"ok": False,
                                                                                            "code": "MIRROR_MISSING"}}},
                       "codex": {"ok": True, "code": None}}}
    assert selfcheck.repos_of(stale) == [LEGACY]           # an older report: from repo_access
    fresh = selfcheck.report({"repo_access": {"ok": True, "code": None, "repos": {}}}, "repos", "c", previous=stale,
                             full=True, repos=[])
    assert set(fresh["items"]) == {"repo_access", "codex"} and selfcheck.repos_of(fresh) == []
    partial = selfcheck.report({"repo_access": {"ok": True, "repos": {}}}, "key", "c", previous=stale)
    assert "python" in partial["items"]                     # a repo_access-only check keeps the rest, as before


def test_startup_reuses_a_saved_report_only_for_the_same_repositories(tmp_path, monkeypatch):
    main, w = worker_standin()
    w.state_dir = tmp_path
    w.check_code = "c1"
    saved = selfcheck.report({"repo_access": {"ok": False, "repos": {LEGACY: {"ok": False}}}}, "onboard", "c1")
    saved["full_at"] = time.time()
    selfcheck.save(tmp_path, saved)
    w.guard_held = lambda: False
    w.applying_upgrade = w.upgraded = False
    w.git_check = None
    w.wake_if_idle = lambda: None
    seen = []

    async def prewarm():
        seen.append("prewarm")

    async def once(why, only=None):
        seen.append(why)
        w.capabilities = {"items": {}, "at": time.time()}
        return w.capabilities
    w.prewarm, w.selfcheck_once, w.provision_kick = prewarm, once, lambda: seen.append("kick")

    async def go(repos):
        config.set_site_repos(repos)
        seen.clear()
        t = asyncio.create_task(main.Worker.selfcheck_loop(w))
        await asyncio.sleep(0.05)
        t.cancel()
        return list(seen)
    assert asyncio.run(go([LEGACY])) == ["prewarm", "kick"]   # same repositories: the saved report stands
    assert asyncio.run(go([])) == ["repos", "kick"]           # mirror site: checked again now, nothing prewarmed


# ---------------------------------------------------------------- MIRROR_MISSING is a wait, with its reason

def caps_with(access_ok, mirror_code="MIRROR_MISSING", repo=LEGACY):
    items = {"python": {"ok": mirror_code is None, "code": mirror_code,
                        "repos": {repo: {"ok": mirror_code is None, "code": mirror_code}}}}
    if access_ok is not None:
        items["repo_access"] = {"ok": access_ok, "code": None if access_ok else "DEPLOY_KEY_NOT_REGISTERED",
                                "repos": {repo: {"ok": access_ok,
                                                 "code": None if access_ok else "DEPLOY_KEY_NOT_REGISTERED"}}}
    return {"items": items}


@pytest.mark.parametrize("access,wait", [(False, "repo_access"), (True, "mirror"), (None, "unchecked")])
def test_mirror_missing_line_says_why(access, wait):
    lines = [b for b in onboard.blocked_view(onboard.clean_capabilities(caps_with(access)), "new-box")
             if b["code"] == "MIRROR_MISSING"]
    assert len(lines) == 1 and lines[0]["wait"] == wait and lines[0]["retry"] is False
    assert lines[0]["status"] == "missing" and lines[0]["item"] == "python"      # same fields as before
    assert "环境文件" not in lines[0]["step"] or "无需" in lines[0]["step"]
    assert "AGENT_RUNTIME_REPOS" not in lines[0]["step"] and "重启" not in lines[0]["step"].replace("无需改环境文件或重启", "")
    assert "MIRROR_MISSING" not in onboard.HUMAN_STEP["PYTHON_MISSING"]


def test_scheduling_still_blocks_the_repository_until_its_mirror_is_checked():
    caps = onboard.clean_capabilities(caps_with(True))
    assert onboard.missing({"prompt": "x", "repo": LEGACY}, caps) == [
        {"item": "python", "repo": LEGACY, "code": "MIRROR_MISSING"}]
    assert onboard.missing({"prompt": "x", "repo": OTHER}, caps) == []          # other repositories: unaffected
    assert onboard.missing({"prompt": "x"}, caps) == []                          # no repository: unaffected


def git(*args, cwd=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"})


def test_empty_mirror_is_not_judged(tmp_path):
    """prep.ensure_mirror publishes the mirror before its first fetch: a check then must not call it fine."""
    mirror = tmp_path / "m.git"
    git("init", "--quiet", "--bare", str(mirror))
    assert not runtime.mirror_ready(mirror)
    assert runtime.check_repo(LEGACY, mirror, tmp_path / "tools", install=False)["python"]["code"] == "MIRROR_MISSING"
    src = tmp_path / "src"
    git("init", "--quiet", "-b", "main", str(src))
    (src / "README.md").write_text("synthetic\n")
    git("add", ".", cwd=src)
    git("commit", "--quiet", "-m", "one", cwd=src)
    git("--git-dir", str(mirror), "fetch", "--quiet", str(src), "+refs/heads/main:refs/heads/main")
    assert runtime.mirror_ready(mirror)
    out = runtime.check_repo(LEGACY, mirror, tmp_path / "tools", install=False)
    assert out["python"]["code"] != "MIRROR_MISSING" and "engine" not in out


# ---------------------------------------------------------------- recheck after access, with a backoff

def test_mirror_watch_waits_for_access_and_backs_off():
    main, w = worker_standin(caps_with(False))
    for t in (0, 60, 10_000, 1e6):                          # no access: never fetched, never installed for
        assert not w.mirror_watch(t)
    w.capabilities = caps_with(True)                       # access arrived (or was ok): the fetch is due
    assert not w.mirror_watch(1000)                         # first sight: waits MIRROR_RETRY_S[0]
    assert not w.mirror_watch(1059)
    assert w.mirror_watch(1060) and w.selfcheck_reason == "mirror" and w.selfcheck_only is None
    assert w.selfcheck_wake.is_set()
    assert not w.mirror_watch(10_000)                       # a check already asked for: not asked twice
    w.selfcheck_wake.clear()
    w.onboarding_busy = True
    assert not w.mirror_watch(10_000)                       # a check running: never beside it
    w.onboarding_busy = False
    times = []
    t = 1060
    while len(times) < 5:
        t += 10
        if w.mirror_watch(t):
            times.append(t)
            w.selfcheck_wake.clear()
    gaps = [b - a for a, b in zip([1060] + times, times)]
    assert gaps == [300, 900, 1800, 3600, 3600]            # 5, 15, 30 min, then hourly: never a busy loop
    w.capabilities = caps_with(True, mirror_code=None)     # mirror there, Python ok: the wait ends
    assert not w.mirror_watch(t + 10_000) and w.mirror_tries == 0 and w.mirror_retry_at is None


def test_access_after_denial_runs_the_whole_check(monkeypatch):
    """Registering the key (the existing an earlier change path) turns a repo_access-only wake into a whole check, which
    prewarms the mirror before it looks: the first look is never earlier than the fetch."""
    main, w = worker_standin(caps_with(False))
    w.note_onboard({"deploy_key_registered_at": "2026-12-19T00:00:00Z", "work_repos": [LEGACY]})
    assert w.selfcheck_wake.is_set() and w.selfcheck_only == {"repo_access"}
    src = Path(main.__file__).read_text()
    assert 'if why == "key" and Worker.waits_for_mirror(self.capabilities):' in src     # any repository waiting
    assert main.Worker.waits_for_mirror(w.capabilities)
    assert src.index("await (self.prewarm(why)") < src.index("report = await self.selfcheck_once(why, only)")


# ---------------------------------------------------------------- installs: what is really missing, once, retried

def run_installs(steps, items_seq, retry_after=None):
    """Drive a Provisioner over successive check results with a fake installer. -> (calls, states)."""
    calls, states = [], []
    clock = [1000.0]

    async def go():
        results = iter(steps)

        async def install(item):
            calls.append(item)
            await asyncio.sleep(0)
            return next(results)
        p = provision.Provisioner(None, install, lambda i, r: None, clock=lambda: clock[0])
        for items in items_seq:
            started = p.kick(items)
            again = p.kick(items)                            # a second kick while it runs: no second install
            assert not again
            for t in list(p.tasks.values()):
                await t
            states.append((started, dict(p.items.get("python") or {})))
            if retry_after:
                clock[0] += retry_after
    asyncio.run(go())
    return calls, states


def test_no_access_never_installs():
    calls, _ = run_installs([], [caps_with(False)["items"]] * 5)
    assert calls == []


def test_missing_python_installed_once_and_retried_after_failure():
    need = {"python": {"ok": False, "code": "PYTHON_MISSING", "repos": {LEGACY: {"ok": False,
                                                                                 "code": "PYTHON_MISSING"}}}}
    fail = {"ok": False, "code": "RUNTIME_DOWNLOAD_FAILED", "detail": "synthetic"}
    ok = {"ok": True, "code": None}
    calls, states = run_installs([fail, ok], [need, need, need], retry_after=0)
    assert calls == ["python"]                              # failed: waits its backoff (10 min), no busy retry
    assert states[0][1]["state"] == "failed" and states[0][1]["next_at"] == 1000 + provision.BACKOFF[0]
    calls, states = run_installs([fail, ok], [need, need], retry_after=provision.BACKOFF[0])
    assert calls == ["python", "python"] and states[-1][1]["state"] == "installed"


def test_mirror_missing_is_not_an_install():
    assert "MIRROR_MISSING" in provision.SKIP
    calls, _ = run_installs([], [caps_with(True)["items"]])
    assert calls == []


# ---------------------------------------------------------------- the server end to end (needs fastapi)

def test_server_reply_and_dispatch(monkeypatch):
    try:
        from fastapi.testclient import TestClient  # noqa: F401
    except ImportError:
        pytest.skip("fastapi not installed")
    # its own process: the server app (and its MCP lifespan) is made once per process with its settings
    env = {k: v for k, v in os.environ.items() if k not in ("AGENT_RUNTIME_PUBLIC_HOST", onboard.REPOS_VAR)}
    for host in ("", "samplesite.roan.example.com"):
        tmp = Path(tempfile.mkdtemp(prefix="ar-repo-default1-"))
        r = subprocess.run([sys.executable, "-c", SERVER_SCRIPT], cwd=ROOT, capture_output=True, text=True,
                           env=env | {"RD1_DB": str(tmp / "t.db"), "RD1_HOST": host}, timeout=300)
        assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-4000:]
        assert "SERVER-OK" in r.stdout


SERVER_SCRIPT = r'''
import os, sys, time
sys.path.insert(0, os.getcwd()); sys.path.insert(0, os.path.join(os.getcwd(), "tests"))
import conftest  # the same isolation as the test run
host = os.environ.pop("RD1_HOST")
os.environ.update(AGENT_RUNTIME_DB=os.environ.pop("RD1_DB"), AGENT_RUNTIME_API_KEY="admin-key-for-repo-default1",
                  AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS="1")
if host:
    os.environ["AGENT_RUNTIME_PUBLIC_HOST"] = host
from fastapi.testclient import TestClient
from server import app as appmod
# This short-lived process exercises registration and dispatch only. Avoid exiting
# while the unrelated background price updater is still writing the test database.
from threading import Event
appmod.price_refresh.start = lambda path: Event()
KEY = {"Authorization": "Bearer admin-key-for-repo-default1"}
LEGACY = "example/roan"
with TestClient(appmod.app) as c:
    def add(name, h, caps):
        code = c.post("/v1/enroll", headers=KEY, json={}).json()["code"]
        tok = c.post("/w/enroll", json={"code": code, "name": name, "host": h}).json()["worker_token"]
        hd = {"Authorization": "Bearer " + tok}
        r = c.post("/w/register", headers=hd, json={"name": name, "host": h, "adapters": ["codex"],
                   "features": ["attachments", "prep", "subdir", "slots", "capabilities"], "capabilities": caps})
        assert r.status_code == 200, r.text
        return r.json()["worker_id"], hd, r.json()
    want = [] if host else [LEGACY]
    none = {"at": time.time(), "items": {"repo_access": {"ok": True, "code": None, "repos": {}}}}
    w = add("w1", "new-box", none)
    assert w[2]["work_repos"] == want, w[2]
    hb = c.post("/w/heartbeat", headers=w[1], json={"worker_id": w[0]}).json()
    assert hb["work_repos"] == want
    view = next(x for x in c.get("/v1/workers", headers=KEY).json()["workers"] if x["id"] == w[0])
    assert view["onboard"]["blocked"] == [] and view["onboard"]["deploy_repos"] == want[:1]
    t = c.post("/v1/tasks", headers=KEY, json={"prompt": "无仓库任务"}).json()
    got = c.post("/w/lease?wait=0", headers=w[1], json={"worker_id": w[0]}).json()["task"]
    assert got and got["id"] == t["id"], got
    c.post(f"/v1/tasks/{t['id']}/cancel", headers=KEY)
    # a machine whose readable repository has no mirror yet: that repository's task waits, the line says why
    caps = {"at": time.time(), "items": {
        "repo_access": {"ok": True, "repos": {LEGACY: {"ok": True, "via": "deploy_key"}}},
        "python": {"ok": False, "code": "MIRROR_MISSING", "repos": {LEGACY: {"ok": False, "code": "MIRROR_MISSING"}}}}}
    m = add("w1", "mirror-box", caps)
    view = next(x for x in c.get("/v1/workers", headers=KEY).json()["workers"] if x["id"] == m[0])
    line = [b for b in view["onboard"]["blocked"] if b["code"] == "MIRROR_MISSING"]
    assert line and line[0]["wait"] == "mirror", view["onboard"]["blocked"]
    appmod.project_repositories.add(appmod, appmod.DEFAULT_PROJECT, LEGACY)
    t2 = c.post("/v1/tasks", headers=KEY, json={"prompt": "x", "repo": LEGACY}).json()
    assert "id" in t2, t2.get("error_code")
    assert c.post("/w/lease?wait=0", headers=m[1], json={"worker_id": m[0]}).json()["task"] is None
    caps["items"]["python"] = {"ok": True, "repos": {LEGACY: {"ok": True}}}
    c.post("/w/heartbeat", headers=m[1], json={"worker_id": m[0], "capabilities": caps})
    got = c.post("/w/lease?wait=0", headers=m[1], json={"worker_id": m[0]}).json()["task"]
    assert got and got["id"] == t2["id"]
print("SERVER-OK")
'''
