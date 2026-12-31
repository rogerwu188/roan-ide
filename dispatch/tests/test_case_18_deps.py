"""a repository's test dependencies are installed by the worker, once, and shared.

  python -m pytest tests/test_case_18_deps.py

(A) worker/deps.py: which files are read; the environment is built from them (pytest always), named by their
    content, reused by the next task and by another checkout of the same files, rebuilt when a file changes;
    one bad file does not cost the others; two tasks at once build it once; old ones are pruned.
(B) the agents: the environment is first on the agent's PATH; Claude Code's rules allow its python / pytest.
(C) for real: a server process and a worker process; the (stand-in) agent runs `python -m pytest` in the
    checkout and it works; the second task reuses the environment.
No network: packages come from wheels made here (AGENT_RUNTIME_PIP_ARGS=--no-index --find-links ...).
"""
import base64
import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

if __name__ == "__main__":
    # Let pytest isolate HOME and the worker configuration before importing the worker.
    sys.path.insert(0, str(ROOT))
    raise SystemExit(pytest.main([__file__]))

from adapters import claude_code  # noqa: E402
from worker import deps, prep  # noqa: E402


def wheel(wheels: Path, name: str, version: str, files: dict, scripts: str = "") -> None:
    """A wheel by hand: a zip with the package and its dist-info."""
    info = f"{name}-{version}.dist-info"
    files = dict(files) | {f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
                           f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    if scripts:
        files[f"{info}/entry_points.txt"] = scripts
    record = ""
    with zipfile.ZipFile(wheels / f"{name}-{version}-py3-none-any.whl", "w") as z:
        for path, text in files.items():
            data = text.encode()
            z.writestr(path, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            record += f"{path},sha256={digest},{len(data)}\n"
        z.writestr(f"{info}/RECORD", record + f"{info}/RECORD,,\n")


@pytest.fixture
def offline(tmp_path, monkeypatch):
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    wheel(wheels, "pytest", "9.9.9", {"pytest/__init__.py": "", "pytest/__main__.py":
                                     "import demo_dep\ndef main():\n    print('stub pytest ran, demo_dep', demo_dep.V)\n"
                                     "if __name__ == '__main__':\n    main()\n"},
          "[console_scripts]\npytest = pytest.__main__:main\n")
    wheel(wheels, "demo_dep", "1.0", {"demo_dep.py": "V = '1.0'\n"})
    wheel(wheels, "demo_dep", "2.0", {"demo_dep.py": "V = '2.0'\n"})
    wheel(wheels, "other_dep", "3.1", {"other_dep.py": "V = '3.1'\n"})

    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[user]\n\tname = t\n\temail = t@example.invalid\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("AGENT_RUNTIME_PIP_ARGS", f"--no-index --find-links {wheels}")
    for k in ("AGENT_RUNTIME_TASK_DEPS", "AGENT_RUNTIME_ENVS_KEEP", "VIRTUAL_ENV"):
        monkeypatch.delenv(k, raising=False)
    return tmp_path


def sh(*args, cwd=None) -> str:
    p = subprocess.run(list(args), cwd=cwd, capture_output=True, text=True)
    assert p.returncode == 0, (args, p.stdout, p.stderr)
    return p.stdout.strip()


def make_repo(d: Path, demo: str = "1.0") -> Path:
    """Shaped like the repository the order names: a dev requirements file on top, an engine/ with its own."""
    (d / "engine" / "tests").mkdir(parents=True)
    (d / "requirements-dev.txt").write_text("pytest==9.9.9\n")
    (d / "engine" / "requirements.txt").write_text(f"# runtime\ndemo_dep=={demo}\n")
    (d / "engine" / "pyproject.toml").write_text(
        '[project]\nname = "engine"\nversion = "0"\ndependencies = ["demo_dep"]\n'
        '[project.optional-dependencies]\ntest = ["other_dep==3.1"]\ndocs = ["never-installed-xyz"]\n')
    (d / "engine" / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n")
    (d / "node_modules" / "junk").mkdir(parents=True)
    (d / "node_modules" / "requirements.txt").write_text("must-not-be-read\n")
    (d / ".hidden").mkdir()
    (d / ".hidden" / "requirements.txt").write_text("must-not-be-read\n")
    (d / "docs" / "deep").mkdir(parents=True)
    (d / "docs" / "deep" / "requirements.txt").write_text("too-deep-not-read\n")
    return d


def py(env: dict, code: str) -> str:
    return sh(env["bin"] + "/python", "-c", code)


def test_shared_environment(offline) -> None:
    work = offline / "work"
    work.mkdir(exist_ok=True)
    r1 = make_repo(offline / "co1")
    assert [str(f.relative_to(r1)) for f in deps.find_files(r1)] == \
        ["requirements-dev.txt", "engine/pyproject.toml", "engine/requirements.txt"]
    what = deps.plan(r1)
    assert what["extra"] == ["demo_dep", "other_dep==3.1"], what["extra"]
    print("files read: requirements*.txt and pyproject.toml on top and one level down (not hidden, node_modules, "
          "deeper); from pyproject: dependencies + the test / dev extras, not docs")

    for mode in ("uv", "pip"):
        if mode == "pip":
            real_find, deps.find_uv = deps.find_uv, lambda: None
        elif not deps.find_uv():
            continue
        try:
            name = f"acme/demo-{mode}"
            said = []
            ctx = prep.Ctx(300, report=lambda s, d: said.append(s))
            e1 = deps.ensure(work, name, r1, ctx)
            assert e1["ok"] and e1["built"] and e1["failed"] == [] and Path(e1["dir"], ".ready").exists(), e1
            assert Path(e1["dir"]).parent == work / ".envs" and "建测试环境" in said and "安装测试依赖" in said, said
            assert py(e1, "import pytest, demo_dep, other_dep; print(demo_dep.V, other_dep.V)") == "1.0 3.1"
            assert sh(e1["bin"] + "/python", "-m", "pytest", cwd=r1 / "engine") == "stub pytest ran, demo_dep 1.0"
            assert sh(e1["bin"] + "/pytest", cwd=r1 / "engine") == "stub pytest ran, demo_dep 1.0"
            # the next task, and another checkout with the same files: the same environment, nothing rebuilt
            t0 = time.time()
            e2 = deps.ensure(work, name, r1)
            r2 = make_repo(offline / f"co2-{mode}")
            e3 = deps.ensure(work, name, r2)
            assert (e2["dir"], e2["built"], e3["dir"], e3["built"]) == (e1["dir"], False, e1["dir"], False), (e2, e3)
            assert time.time() - t0 < 3
            # a dependency file changed: a new environment; the old one is still there for older checkouts
            (r2 / "engine" / "requirements.txt").write_text("demo_dep==2.0\n")
            e4 = deps.ensure(work, name, r2)
            assert e4["dir"] != e1["dir"] and e4["built"] and py(e4, "import demo_dep; print(demo_dep.V)") == "2.0"
            assert Path(e1["dir"]).exists()
            print(f"{mode}: built once ({e1['seconds']}s) with pytest and the repository's packages; reused by the "
                  "next task and by another checkout; a changed file -> a new environment")
        finally:
            if mode == "pip":
                deps.find_uv = real_find

    # one file names a package that does not exist: the rest still goes in, and the task is told
    r3 = make_repo(offline / "co3")
    (r3 / "requirements-extra.txt").write_text("no-such-package-xyz==1\n")
    e = deps.ensure(work, "acme/bad", r3)
    assert e["ok"] and e["failed"] == ["requirements-extra.txt"] and e["detail"], e
    assert py(e, "import pytest, demo_dep; print(demo_dep.V)") == "1.0"
    assert not Path(e["dir"], ".ready").exists(), "incomplete: tried again next time"
    n = deps.note(e)
    assert "没装成的：requirements-extra.txt" in n and "python -m pytest" in n
    assert deps.task_env(e)["PATH"].startswith(e["bin"] + os.pathsep)
    print("one bad file: the others and pytest are installed, the note names the file; not kept as ready")

    # a pyproject that asks for a newer Python than the worker's: one found on the machine, or the number for uv
    own = sys.version_info[1]
    (r3 / "engine" / "pyproject.toml").write_text(f'[project]\nname="e"\nversion="0"\nrequires-python = ">=3.{own + 1}"\n')
    assert deps.min_minor(deps.find_files(r3)) == own + 1 and deps.min_minor(deps.find_files(r1)) == 0
    real_which, real_uv = deps.shutil.which, deps.find_uv
    try:
        deps.shutil.which = lambda n, *a, **k: "/opt/py/bin/" + n if n == f"python3.{own + 2}" else None
        assert deps.pick_python(own + 1) == (f"/opt/py/bin/python3.{own + 2}", f"3.{own + 2}")
        deps.shutil.which = lambda n, *a, **k: None
        deps.find_uv = lambda: "/x/uv"
        assert deps.pick_python(own + 1) == (f"3.{own + 1}", f"3.{own + 1}")
        deps.find_uv = lambda: None
        assert deps.pick_python(own + 1) == (sys.executable, f"3.{own}") and deps.pick_python(own)[0] == sys.executable
    finally:
        deps.shutil.which, deps.find_uv = real_which, real_uv
    print("Python version: the worker's own unless a pyproject asks for a newer one (found on the machine, or fetched by uv)")

    # nothing to do
    plain = offline / "plain"
    (plain / "src").mkdir(parents=True)
    (plain / "package.json").write_text("{}")
    assert deps.ensure(work, "acme/plain", plain) is None and deps.note(None) == "" and deps.task_env(None) == {}
    os.environ["AGENT_RUNTIME_TASK_DEPS"] = "0"
    assert deps.ensure(work, "acme/off", r1) is None
    os.environ.pop("AGENT_RUNTIME_TASK_DEPS")

    # two tasks of one repository at the same moment: built once
    r5 = make_repo(offline / "co5", demo="2.0")
    (r5 / "requirements-dev.txt").write_text("pytest==9.9.9\nother_dep\n")
    got = []
    ts = [threading.Thread(target=lambda: got.append(deps.ensure(work, "acme/race", r5, prep.Ctx(300)))) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(got) == 2 and got[0]["dir"] == got[1]["dir"] and sorted(g["built"] for g in got) == [False, True], got
    print("two tasks at once: one builds, the other waits and uses it")

    # Only environments last used more than a day ago are eligible for pruning.
    old = time.time() - deps.IN_USE_S - 60
    built = []
    for i in range(deps.KEEP + 2):
        (r5 / "requirements-dev.txt").write_text(f"pytest==9.9.9\n# v{i}\n")
        built.append(Path(deps.ensure(work, "acme/prune", r5)["dir"]))
        os.utime(built[-1] / ".ready", (old + i, old + i))
    kept = [d for d in (work / ".envs").glob("acme-prune-*") if d.is_dir()]
    assert len(kept) == deps.KEEP, [d.name for d in kept]
    assert set(kept) == set(built[-deps.KEEP:])
    print(f"old environments: the newest {deps.KEEP} of a repository are kept")


def test_claude_test_commands() -> None:
    s = claude_code.task_settings("/w/t_1")
    assert not any("/bin/pytest" in a for a in s["permissions"]["allow"])
    s = claude_code.task_settings("/w/t_1", "/w/.envs/acme-x/bin")
    allow = s["permissions"]["allow"]
    for rule in ("Bash(/w/.envs/acme-x/bin/python -m pytest:*)", "Bash(/w/.envs/acme-x/bin/pytest:*)",
                 "Bash(python -m pytest:*)", "Bash(pytest:*)"):
        assert rule in allow, rule
    assert "Bash(pip:*)" not in allow and not any(a.startswith("Bash(pip") or "uv " in a for a in allow)
    print("Claude Code: python -m pytest / pytest allowed as before, and by the environment's full path; "
          "installing is not")


FAKE_CLAUDE = r'''#!/bin/sh
cat > "$FAKE_OUT/prompt.$$"
out=$(cd repo/engine && python -m pytest 2>&1 | tr -d '"' | head -1)
where=$(python -c 'import sys; print(sys.executable)')
echo '{"type":"result","subtype":"success","is_error":false,"result":"'"$out"' | '"$where"'"}'
'''


def test_worker_reuses_environment(offline, small_sqlite) -> None:
    import httpx
    src, origin = make_repo(offline / "real-src"), offline / "remote" / "acme" / "real.git"
    sh("git", "init", "-q", "-b", "main", str(src))
    (src / ".gitignore").write_text("node_modules/\n")
    sh("git", "add", "-A", cwd=src)
    sh("git", "commit", "-q", "-m", "c0", cwd=src)
    origin.parent.mkdir(parents=True)
    sh("git", "clone", "-q", "--bare", str(src), str(origin))
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    base, key = f"http://127.0.0.1:{port}", "admin-key-for-std18-test"
    clean = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_RUNTIME_")} | {"NO_PROXY": "127.0.0.1,localhost"}
    (offline / "c.db").write_bytes(small_sqlite)
    srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.app:app", "--host", "127.0.0.1", "--port", str(port),
                            "--timeout-graceful-shutdown", "2"],
                           cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env=clean | {"AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1", "AGENT_RUNTIME_DB": str(offline / "c.db"), "AGENT_RUNTIME_API_KEY": key,
                                        "AGENT_RUNTIME_ENV_FILE": str(offline / "none.env")})
    fake = offline / "fake-claude"
    fake.write_text(FAKE_CLAUDE)
    fake.chmod(0o755)
    outdir = offline / "fake-out"
    outdir.mkdir()
    d = offline / "w1"
    (d / "work").mkdir(parents=True)
    (d / "tmp").mkdir()
    (d / "shm").mkdir()
    admin = httpx.Client(base_url=base, headers={"Authorization": "Bearer " + key}, trust_env=False, timeout=10)
    w = None
    try:
        # A fresh database can take longer than 20 s to initialize on a busy machine.
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            if srv.poll() is not None:
                pytest.fail(f"test server exited during startup (code {srv.returncode})")
            try:
                admin.get("/healthz", timeout=1).raise_for_status()
                break
            except httpx.TransportError:
                time.sleep(0.25)
        else:
            pytest.fail("test server did not become ready within 120 s")
        admin.put("/v1/projects/default/repos", json={"repos": ["acme/real"]}).raise_for_status()
        host = os.uname().nodename
        code = admin.post("/v1/enroll", json={"num": 1}).json()["code"]
        tok = httpx.post(base + "/w/enroll", json={"code": code, "name": "w1", "host": host}, trust_env=False).json()["worker_token"]
        w = subprocess.Popen([sys.executable, str(ROOT / "ar.py"), "worker"], cwd=d, stdout=open(d / "log.txt", "w"),
                             stderr=subprocess.STDOUT,
                             env=clean | {"AGENT_RUNTIME_ENV_FILE": str(d / "missing.env"), "AGENT_RUNTIME_SERVER_URL": base,
                                          "AGENT_RUNTIME_WORKER_TOKEN": tok, "AGENT_RUNTIME_WORKER_NAME": "w1",
                                          "AGENT_RUNTIME_CLEAN_TMP_ROOT": str(d / "tmp"),
                                          "AGENT_RUNTIME_CLEAN_SHM_ROOT": str(d / "shm"), "AGENT_RUNTIME_HOME_CACHE_CLEAN": "0",
                                          "AGENT_RUNTIME_FETCH_MODELS": "0", "AGENT_RUNTIME_PROVISION": "0",
                                          "AGENT_RUNTIME_ADAPTERS": "claude_code", "AGENT_RUNTIME_CLAUDE_BIN": str(fake),
                                          "AGENT_RUNTIME_GIT_BASE": (offline / "remote").as_uri() + "/",
                                          "AGENT_RUNTIME_REPOS": "", "AGENT_RUNTIME_SELFCHECK": "0",
                                          "AGENT_RUNTIME_WORK_ROOT": str(d / "work"), "HOME": str(d), "FAKE_OUT": str(outdir),
                                          "AGENT_RUNTIME_PIP_ARGS": os.environ["AGENT_RUNTIME_PIP_ARGS"],
                                          "GIT_CONFIG_GLOBAL": str(offline / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"})

        def run(prompt: str) -> dict:
            t = admin.post("/v1/tasks", json={"prompt": prompt, "repo": "acme/real", "base_ref": "main"}).json()
            t0 = time.time()
            while time.time() - t0 < 120:
                v = admin.get(f"/v1/tasks/{t['id']}").json()
                if v["status"] in ("succeeded", "failed"):
                    return v
                time.sleep(0.3)
            raise AssertionError((v["status"], (d / "log.txt").read_text()[-1500:]))

        v = run("review and run the tests")
        assert v["status"] == "succeeded", (v["error_code"], v["error_msg"], (d / "log.txt").read_text()[-1500:])
        text, where = v["result"]["final_text"].split(" | ")
        env_bin = str(d / "work" / ".envs")
        assert text == "stub pytest ran, demo_dep 1.0", v["result"]["final_text"]     # not "No module named pytest"
        assert where.startswith(env_bin) and where.endswith("/bin/python"), where
        te = v["result"]["test_env"]
        assert te["ok"] and te["built"] and te["files"] == ["requirements-dev.txt", "engine/pyproject.toml", "engine/requirements.txt"], te
        # The adapter's health probe also writes a prompt file.
        def task_prompt(request):
            return next(p for p in map(Path.read_text, outdir.glob("prompt.*")) if request in p)

        prompt = task_prompt("review and run the tests")
        assert "首次运行" in prompt and "python -m pytest" in prompt and "不要自己安装" not in prompt, prompt[-700:]
        assert "shared test environment" in prompt and prompt.count("npm ci") == 1
        ev = [e for e in admin.get(f"/v1/tasks/{v['id']}/events/recent?limit=100").json()["events"] if e["kind"] == "prep"]
        assert any(e["payload"]["text"].startswith("测试环境已就绪（新建）") for e in ev), [e["payload"]["text"] for e in ev]
        settings = json.loads(next((d / "work" / ".ar-meta").glob("*.claude-settings.json")).read_text()) \
            if list((d / "work" / ".ar-meta").glob("*.claude-settings.json")) else None
        v2 = run("again")
        assert v2["status"] == "succeeded" and v2["result"]["test_env"]["built"] is False, v2["result"]
        assert v2["result"]["final_text"] == v["result"]["final_text"]
        ready = task_prompt("again")
        assert "测试依赖已装好" in ready and "不要自己安装" not in ready and ready.count("npm ci") == 1
        assert len([x for x in (d / "work" / ".envs").iterdir() if x.is_dir()]) == 1, "one environment for both tasks"
        launcher = Path(prompt.split("本单解释器入口是 ", 1)[1].split("。", 1)[0])
        # The server can report success just before the worker finishes task teardown.
        deadline = time.monotonic() + 20
        while launcher.parent.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not launcher.parent.exists(), "the temporary launcher is removed, the environment stays"
        assert Path(where).is_file()
        print("real worker: the agent's `python -m pytest` in the checkout runs with the environment's python "
              f"(built for the first task, reused by the second); settings file seen: {settings is not None}")
    finally:
        if w:
            w.terminate()
            try:
                w.wait(20)
            except subprocess.TimeoutExpired:
                w.kill()
                w.wait(timeout=10)
        admin.close()
        srv.terminate()
        srv.wait(timeout=60)
