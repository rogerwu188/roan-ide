"""an earlier change (备料卡住不报错): putting a task's code in place never hangs silently.

  .venv/bin/python tests/test_case_16_prep.py

(A) worker/prep.py: git can never wait for a person; no credential -> REPO_AUTH at once; a slow download reports
    its progress; past the limit -> PREP_TIMEOUT with where it stopped, and git is gone; a first download brings
    complete baseline history (commits and pushes still work), a mirror with full history stays full.
(B) the server: `prep` events keep the task leased with the latest line in `stage`; the agent's first event
    makes it running.
(C) for real: a server process and worker processes with a slow `git`: 备料中 with progress while it downloads,
    then the task runs; with a short limit it fails as PREP_TIMEOUT within seconds.
Dummy credentials only. Tokens never printed.
"""
import json
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from page_source import chinese

import pytest

ROOT = Path(__file__).resolve().parent.parent
REAL_GIT = subprocess.run(["which", "git"], capture_output=True, text=True).stdout.strip()
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from server import app as appmod  # noqa: E402
from worker import prep  # noqa: E402

from test_case_1_sessions import KEY, std_server  # noqa: E402, F401

# a `git` that downloads slowly: before a fetch it prints git's own progress lines, one a second
SLOW_GIT = f'''#!/bin/sh
case " $* " in *" fetch "*)
  if [ -n "$SLOW_GIT" ]; then
    echo $$ >> "$SLOW_PIDS"
    i=0
    while [ $i -lt "$SLOW_GIT" ]; do
      i=$((i+1)); pct=$((i*100/SLOW_GIT))
      printf 'Receiving objects:  %d%% (%d/100), %d.00 MiB | 1.00 MiB/s\\r' $pct $pct $i >&2
      sleep 1
    done
  fi ;;
esac
exec {REAL_GIT} "$@"
'''


def slow_git(bindir, seconds, pids):
    # Git now receives only a worker-controlled allowlist. Put test parameters in
    # the disposable executable itself so no test-only variables need to pass it.
    bindir.mkdir(exist_ok=True)
    setup = f"SLOW_GIT={seconds}\nSLOW_PIDS={shlex.quote(str(pids))}\n"
    (bindir / "git").write_text(SLOW_GIT.replace("#!/bin/sh\n", "#!/bin/sh\n" + setup))
    (bindir / "git").chmod(0o755)


def sh(*args, cwd=None) -> str:
    p = subprocess.run(list(args), cwd=cwd, capture_output=True, text=True)
    assert p.returncode == 0, (args, p.stdout, p.stderr)
    return p.stdout.strip()


def make_origin(git_home, name: str, commits: int = 3) -> Path:
    src, origin = git_home / (name + "-src"), git_home / "remote" / (name + ".git")
    src.mkdir(parents=True)
    sh("git", "init", "-q", "-b", "main", str(src))
    for i in range(commits):
        (src / "README.md").write_text(f"# demo\nversion {i}\n")
        sh("git", "add", "-A", cwd=src)
        sh("git", "commit", "-q", "-m", f"c{i}", cwd=src)
    origin.parent.mkdir(parents=True, exist_ok=True)
    sh("git", "clone", "-q", "--bare", str(src), str(origin))
    return origin


def alive(pid: int) -> bool:
    # ps works on macOS too, where absence of /proc says nothing about the child.
    state = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True)
    assert state.returncode in (0, 1) and not state.stderr, state.stderr
    return bool(state.stdout.strip()) and not state.stdout.strip().startswith("Z")


class NeedsLogin(BaseHTTPRequestHandler):
    """A git server that wants a password, like a private repository."""
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="private"')
        self.send_header("Content-Length", "0")
        self.end_headers()


@pytest.fixture
def git_home(tmp_path, monkeypatch):
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[user]\n\tname = t\n\temail = t@example.invalid\n[protocol \"file\"]\n\tallow = always\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k in ("AGENT_RUNTIME_PREP_TIMEOUT_S", "AGENT_RUNTIME_GIT_DEPTH", "AGENT_RUNTIME_PREP_BEAT_S", "SLOW_GIT"):
        monkeypatch.delenv(k, raising=False)
    return tmp_path


def test_git_authentication(git_home):
    env = prep.git_env()
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_ASKPASS"] == "true" and env["SSH_ASKPASS"] == "true"
    assert env["GCM_INTERACTIVE"] == "never" and "BatchMode=yes" in env["GIT_SSH_COMMAND"]
    print("git never waits for a person: no terminal prompt, no askpass, no credential-manager dialog, ssh batch mode")

    # ---- no credential: fails at once, and says so
    srv = ThreadingHTTPServer(("127.0.0.1", 0), NeedsLogin)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    real_re = prep.URL_RE
    prep.URL_RE = __import__("re").compile(r"^(https?://|file://)[^\s]+$")   # the test's server speaks plain http
    work = git_home / "work-a"
    t0 = time.time()
    try:
        prep.ensure_mirror(work, f"http://127.0.0.1:{srv.server_port}/acme/private.git", ctx=prep.Ctx(60))
        raise AssertionError("must fail")
    except prep.PrepError as e:
        took = time.time() - t0
        assert e.code == "REPO_AUTH" and "没有访问该仓库的 git 凭证" in str(e), (e.code, str(e))
        assert not list((work / ".mirrors").glob("*.git")), "no mirror on failed authentication"
    finally:
        prep.URL_RE = real_re
        srv.shutdown()
        srv.server_close()
    print(f"a repository that wants a password and no credential on the machine: REPO_AUTH after {took:.1f}s, "
          "with the reason")



def test_git_progress_and_timeout(git_home, monkeypatch):
    work = git_home / "work-a"
    # ---- a slow download says how far it is
    origin = make_origin(git_home, "slow")
    url = "file://" + str(origin)
    bindir = git_home / "bin"
    pids = git_home / "slow.pids"
    pids.write_text("")
    old_path = os.environ["PATH"]
    slow_git(bindir, 4, pids)
    os.environ["PATH"] = f"{bindir}:{old_path}"
    try:
        said: list[tuple[str, str]] = []
        ctx = prep.Ctx(60, report=lambda stage, detail: said.append((stage, detail)))
        mirror, got_url = prep.ensure_mirror(work, url, ctx=ctx)
        info = prep.checkout(mirror, got_url, work / "t1" / "repo", "main", "ar/t1", ctx)
        stages = [s for s, _ in said]
        assert stages.index("连接仓库") < stages.index("拉取代码") < stages.index("检出代码"), stages
        pct = [d for s, d in said if s == "拉取代码" and d.startswith("下载 ")]
        assert len(pct) >= 3 and pct[0].startswith("下载 25%") and pct[-1].startswith("下载 100%"), pct
        assert "MiB" in pct[1] and "MiB/s" in pct[1], pct
        assert (work / "t1" / "repo" / "README.md").read_text().endswith("version 2\n") and len(info["commit"]) == 40
        print(f"a slow download: 连接仓库 -> 拉取代码 ({', '.join(p.split('（')[0] for p in pct)}) -> 检出代码; "
              "then the working copy is there")

        # ---- past the limit: PREP_TIMEOUT, with where it stopped; git and its helpers are gone
        origin2 = make_origin(git_home, "stuck")
        slow_git(bindir, 60, pids)
        pids.write_text("")
        ctx = prep.Ctx(3)
        t0 = time.time()
        try:
            m2, u2 = prep.ensure_mirror(work, "file://" + str(origin2), ctx=ctx)
            prep.checkout(m2, u2, work / "t2" / "repo", "main", "ar/t2", ctx)
            raise AssertionError("must time out")
        except prep.PrepError as e:
            took = time.time() - t0
            assert e.code == "PREP_TIMEOUT" and "备料超过 3 秒上限" in str(e) and "停在：拉取代码 下载" in str(e), str(e)
            assert took >= 2.5, took
        time.sleep(0.3)
        stuck = [int(x) for x in pids.read_text().split()]
        assert stuck and not any(alive(p) for p in stuck), "the stuck git must be gone"
        # the next task for the same repository is not blocked by the one that timed out
        slow_git(bindir, "", pids)
        info = prep.checkout(m2, u2, work / "t3" / "repo", "main", "ar/t3", prep.Ctx(30))
        assert len(info["commit"]) == 40
        print(f"limit 3s, a download that would take a minute: PREP_TIMEOUT after {took:.1f}s (停在：拉取代码 下载 n%), "
              "git gone; the next task for that repository goes through")
    finally:
        os.environ["PATH"] = old_path

    # ---- a first download brings the full commit graph; the copy still commits and pushes; a full mirror stays full
    assert prep.GIT_DEPTH == 0
    dest = work / "t1" / "repo"
    assert sh("git", "rev-list", "--count", "HEAD", cwd=dest) == "3"
    assert not (mirror / "shallow").exists() and not (dest / ".git" / "shallow").exists()
    (dest / "NEW.md").write_text("made by the task\n")
    sh("git", "add", "-A", cwd=dest)
    sh("git", "commit", "-q", "-m", "task work", cwd=dest)
    res = prep.push(dest, got_url, "ar/t1", info_commit := sh("git", "rev-parse", "HEAD~1", cwd=dest))
    assert res.get("pushed") is True, res
    assert sh("git", "rev-list", "--count", "ar/t1", cwd=origin) == "4", "the remote has the whole line: 3 + the task's"
    assert info_commit == sh("git", "rev-parse", "main", cwd=origin)
    # the remote moves on: the next task gets the new tip, with its ancestors
    src = git_home / "slow-src"
    (src / "README.md").write_text("# demo\nversion 3\n")
    sh("git", "commit", "-qam", "c3", cwd=src)
    sh("git", "push", "-q", str(origin), "main", cwd=src)
    info = prep.checkout(mirror, got_url, work / "t4" / "repo", "main", "ar/t4", prep.Ctx(30))
    assert info["commit"] == sh("git", "rev-parse", "main", cwd=origin)
    assert sh("git", "rev-list", "--count", "HEAD", cwd=work / "t4" / "repo") == "4"
    # a mirror made with full history is not cut short by a later download
    monkeypatch.setattr(prep, "GIT_DEPTH", 0)
    full = make_origin(git_home, "full")
    mf, uf = prep.ensure_mirror(work, "file://" + str(full))
    prep.checkout(mf, uf, work / "t5" / "repo", "main", "ar/t5")
    monkeypatch.setattr(prep, "GIT_DEPTH", 1)
    assert sh("git", "rev-list", "--count", "HEAD", cwd=work / "t5" / "repo") == "3" and not (mf / "shallow").exists()
    fsrc = git_home / "full-src"
    (fsrc / "README.md").write_text("# demo\nversion 9\n")
    sh("git", "commit", "-qam", "c9", cwd=fsrc)
    sh("git", "push", "-q", str(full), "main", cwd=fsrc)
    prep.checkout(mf, uf, work / "t6" / "repo", "main", "ar/t6")
    assert sh("git", "rev-list", "--count", "HEAD", cwd=work / "t6" / "repo") == "4" and not (mf / "shallow").exists()
    print("first download: complete baseline history; the task's commit is pushed and the "
          "remote has the whole line; a mirror that already has full history keeps it")


def test_prep_events(std_server):
    def bearer(t):
        return {"Authorization": "Bearer " + t}

    with TestClient(appmod.app) as c:
        code = c.post("/v1/enroll", headers=KEY, json={"num": 1}).json()["code"]
        tok = c.post("/w/enroll", json={"code": code, "name": "w", "host": "h"}).json()["worker_token"]
        wid = c.post("/w/register", headers=bearer(tok), json={"name": "w", "host": "h", "adapters": ["claude_code"],
                                                                "features": ["attachments", "prep"]}).json()["worker_id"]
        appmod.project_repositories.grant(appmod.db, appmod.DEFAULT_PROJECT, "acme/demo", "acme/demo")
        t = c.post("/v1/tasks", headers=KEY, json={"prompt": "p", "repo": "acme/demo"}).json()
        assert c.post("/w/lease?wait=0", headers=bearer(tok), json={"worker_id": wid}).json()["task"]["id"] == t["id"]

        def send(kind, payload):
            r = c.post(f"/w/tasks/{t['id']}/events", headers=bearer(tok),
                       json={"worker_id": wid, "events": [{"kind": kind, "payload": payload}]})
            assert r.status_code == 200, r.text
            return c.get(f"/v1/tasks/{t['id']}", headers=KEY).json()

        v = send("prep", {"text": "备料中：拉取代码 下载 42%（12.30 MiB，1.20 MiB/s）", "stage": "拉取代码"})
        assert (v["status"], v["stage"]) == ("leased", "备料中：拉取代码 下载 42%（12.30 MiB，1.20 MiB/s）"), v
        assert v["last_output_at"], "a prep line counts as a sign of life"
        row = next(x for x in c.get("/v1/tasks", headers=KEY).json()["tasks"] if x["id"] == t["id"])
        assert (row["status"], row["stage"]) == ("leased", v["stage"])
        v = send("prep", {"text": "备料中：检出代码", "stage": "检出代码"})
        assert (v["status"], v["stage"]) == ("leased", "备料中：检出代码")
        v = send("started", {"worker_id": wid})
        assert (v["status"], v["stage"]) == ("running", None), v
        html = chinese((ROOT / "server/static/admin.html").read_text())
        assert 't.status === "leased") return [`准备中' in html and 'prep: "准备中"' in html
        print("server: prep events keep the task leased, the latest line is its stage (task and list rows); the "
              "agent's first event -> running; /admin shows leased as 准备中")


FAKE_CLAUDE = '''#!/bin/sh
cat > /dev/null
echo '{"type":"result","subtype":"success","is_error":false,"result":"read it"}'
'''


def test_worker_preparation(git_home):
    import httpx
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    base, key = f"http://127.0.0.1:{port}", "admin-key-for-std16-prep-test"
    clean = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_RUNTIME_")} | {"NO_PROXY": "127.0.0.1,localhost"}
    srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.app:app", "--host", "127.0.0.1", "--port", str(port),
                            "--timeout-graceful-shutdown", "2"],
                           cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env=clean | {"AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1", "AGENT_RUNTIME_DB": str(git_home / "c.db"), "AGENT_RUNTIME_API_KEY": key,
                                        "AGENT_RUNTIME_ENV_FILE": str(git_home / "none.env")})
    fake = git_home / "fake-claude"
    fake.write_text(FAKE_CLAUDE)
    fake.chmod(0o755)
    pids = git_home / "c.pids"
    pids.write_text("")
    workers: list[subprocess.Popen] = []
    host = os.uname().nodename
    admin = httpx.Client(base_url=base, headers={"Authorization": "Bearer " + key}, trust_env=False, timeout=10)

    def start(name: str, num: int, **extra) -> str:
        code = admin.post("/v1/enroll", json={"num": num}).json()["code"]
        tok = httpx.post(base + "/w/enroll", json={"code": code, "name": name, "host": host},
                         trust_env=False).json()["worker_token"]
        d = git_home / name
        (d / "work").mkdir(parents=True)
        slow_git(d / "bin", extra.pop("SLOW_GIT"), pids)
        env = clean | {"AGENT_RUNTIME_ENV_FILE": str(d / "missing.env"), "AGENT_RUNTIME_SERVER_URL": base,
                       "AGENT_RUNTIME_WORKER_TOKEN": tok, "AGENT_RUNTIME_WORKER_NAME": name,
                       "AGENT_RUNTIME_CLEAN_TMP_ROOT": str(d), "AGENT_RUNTIME_HOME_CACHE_CLEAN": "0",
                       "AGENT_RUNTIME_FETCH_MODELS": "0", "AGENT_RUNTIME_REPOS": "",
                       "AGENT_RUNTIME_ADAPTERS": "claude_code", "AGENT_RUNTIME_CLAUDE_BIN": str(fake),
                       "AGENT_RUNTIME_GIT_BASE": (git_home / "remote").as_uri() + "/",
                       "AGENT_RUNTIME_SELFCHECK": "0",
                       "AGENT_RUNTIME_WORK_ROOT": str(d / "work"), "HOME": str(d),
                       "PATH": f"{d / 'bin'}:{clean['PATH']}", "AGENT_RUNTIME_PREP_BEAT_S": "1"} | extra
        workers.append(subprocess.Popen([sys.executable, str(ROOT / "ar.py"), "worker"], env=env, cwd=d,
                                        stdout=open(d / "log.txt", "w"), stderr=subprocess.STDOUT))
        wid = f"{host}:{name}"
        for _ in range(240):
            ws = {w["id"]: w for w in admin.get("/v1/workers").json()["workers"]}
            if ws.get(wid, {}).get("status") == "online":
                return wid
            time.sleep(0.25)
        raise AssertionError(f"worker {name} not online: {(d / 'log.txt').read_text()[-1500:]}")

    try:
        make_origin(git_home, "acme/real")
        for _ in range(80):
            try:
                admin.get("/healthz", timeout=1)
                break
            except Exception:
                time.sleep(0.25)
        # 1. a download that takes 6 seconds: 备料中 with progress all the way, then the task runs
        admin.put("/v1/projects/default/repos", json={"repos": ["acme/real", "acme/real2"]}).raise_for_status()
        w1 = start("w1", 1, SLOW_GIT="6")
        t = admin.post("/v1/tasks", json={"prompt": "read the README", "repo": "acme/real",
                                          "base_ref": "main", "worker_id": w1}).json()
        t0 = time.time()
        while time.time() - t0 < 60:
            v = admin.get(f"/v1/tasks/{t['id']}").json()
            if v["status"] in ("succeeded", "failed"):
                break
            time.sleep(0.2)
        assert v["status"] == "succeeded", (v["status"], v["error_code"], v["error_msg"], (git_home / "w1" / "log.txt").read_text()[-800:])
        ev = admin.get(f"/v1/tasks/{t['id']}/events/recent?limit=100").json()["events"]
        kinds = [e["kind"] for e in ev]
        preps = [e["payload"] for e in ev if e["kind"] == "prep" and "checkout" not in e["payload"]]   # which way it was made
        assert len([p for p in preps if p["text"].startswith("备料中：拉取代码 下载 ")]) >= 3, preps
        assert len(preps) >= 4 and kinds.index("prep") < kinds.index("started"), kinds
        assert all(p["text"].startswith("备料中：") and p["limit_s"] == 600 for p in preps), preps
        assert preps[-1]["elapsed_s"] >= 4
        assert v["prep_timing"]["launched"] and v["prep_timing"]["steps_ms"]["拉取基线"] >= 5500
        print(f"real worker, a 6-second download: {len(preps)} 备料中 events before the agent started "
              f"(e.g. {preps[1]['text']}), then succeeded")

        # 2. a limit of 3 seconds and a download that would take a minute
        w2 = start("w2", 2, SLOW_GIT="60", AGENT_RUNTIME_PREP_TIMEOUT_S="3")
        pids.write_text("")
        make_origin(git_home, "acme/real2")
        t = admin.post("/v1/tasks", json={"prompt": "x", "repo": "acme/real2", "worker_id": w2,
                                          "max_attempts": 1}).json()
        t0 = time.time()
        while time.time() - t0 < 40:
            v = admin.get(f"/v1/tasks/{t['id']}").json()
            if v["status"] in ("succeeded", "failed"):
                break
            time.sleep(0.2)
        took = time.time() - t0
        assert (v["status"], v["error_code"]) == ("failed", "PREP_TIMEOUT"), v
        assert "备料超过 3 秒上限" in v["error_msg"] and "停在：拉取代码" in v["error_msg"], (v["error_msg"], took)
        ev = admin.get(f"/v1/tasks/{t['id']}/events/recent?limit=50").json()["events"]
        last_prep = [e["payload"] for e in ev if e["kind"] == "prep"][-1]
        assert v["prep_timing"]["launched"] is False
        assert last_prep.get("error") == "PREP_TIMEOUT" and last_prep["text"].startswith("备料失败："), last_prep
        time.sleep(0.5)
        assert pids.read_text().split() and not any(alive(int(x)) for x in pids.read_text().split()), "the stuck git must be gone"
        assert not (git_home / "w2" / "work" / t["id"]).exists(), "nothing of the task is left behind"
        print(f"real worker, limit 3s: failed as PREP_TIMEOUT after {took:.1f}s with where it stopped; git gone, "
              "task directory removed")
    finally:
        for p in workers:
            p.terminate()
        for p in workers:
            try:
                p.wait(20)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=10)
        admin.close()
        srv.terminate()
        srv.wait(60)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
