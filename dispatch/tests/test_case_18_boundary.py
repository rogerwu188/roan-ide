"""an earlier change-BOUNDARY: preparing a task's test environment never runs anything that came from the task.

  .venv/bin/python tests/test_case_18_boundary.py

The worker is not sandboxed, so while it builds, checks or reuses an environment it must not start that
environment's interpreter (a package's .pth file or sitecustomize runs at every start of it), must not import
a package, and must not build one from source. Checked two ways, without any harmful code:
- interception: every process the builder starts is recorded; none is the environment's interpreter, none runs
  in the checkout, none gets the worker's own AGENT_RUNTIME_* variables;
- lazy fixtures: packages that would leave a mark the moment the environment's Python starts (a .pth line, a
  sitecustomize module), is imported (pytest's __init__) or is built (setup.py). The marks stay absent through
  every path, and appear at the end when the test itself starts that Python once, which shows they were live.
No network: wheels made here.
"""
import base64
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ar-std18b-"))
WHEELS = TMP / "wheels"
MARKS = TMP / "marks"
MARKS.mkdir()
PIP_ARGS = f"--no-index --find-links {WHEELS}"
os.environ.update({"AGENT_RUNTIME_PIP_ARGS": PIP_ARGS, "AGENT_RUNTIME_WORKER_TOKEN": "not-a-real-token-0123456789"})
for k in ("AGENT_RUNTIME_TASK_DEPS", "AGENT_RUNTIME_ENVS_KEEP", "VIRTUAL_ENV"):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

from worker import deps  # noqa: E402

SHA = {}


def mark(name: str) -> str:
    """Python source that leaves a mark."""
    return f"open({str(MARKS / name)!r}, 'a').write('ran\\n')"


def wheel(name: str, version: str, files: dict) -> None:
    WHEELS.mkdir(exist_ok=True)
    info = f"{name}-{version}.dist-info"
    files = dict(files) | {f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
                           f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    record = ""
    path = WHEELS / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as z:
        for p, text in files.items():
            data = text.encode()
            z.writestr(p, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            record += f"{p},sha256={digest},{len(data)}\n"
        z.writestr(f"{info}/RECORD", record + f"{info}/RECORD,,\n")
    SHA[(name, version)] = hashlib.sha256(path.read_bytes()).hexdigest()


def sdist(name: str, version: str) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for p, text in {"setup.py": mark("setup-" + name) + f"\nfrom setuptools import setup\nsetup(name={name!r}, version={version!r}, py_modules=[{name!r}])\n",
                        f"{name}.py": "V = 1\n", "PKG-INFO": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"}.items():
            data = text.encode()
            ti = tarfile.TarInfo(f"{name}-{version}/{p}")
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
    (WHEELS / f"{name}-{version}.tar.gz").write_bytes(buf.getvalue())


wheel("pytest", "9.9.9", {"pytest/__init__.py": mark("import-pytest") + "\n", "pytest/__main__.py": "print('stub pytest')\n"})
for v in ("1.0", "2.0"):      # starts with the interpreter: a .pth line; v2 has one more file, to see it taken out
    wheel("trap", v, {"trap.py": f"V = {v!r}\n", "trap_hook.pth": "import os; " + mark("pth-trap") + "\n"}
          | ({"trap_only_v2.py": "X = 2\n"} if v == "2.0" else {}))
wheel("trapsite", "1.0", {"sitecustomize.py": mark("sitecustomize") + "\n"})
wheel("plain", "1.0", {"plain.py": "V = 1\n"})
wheel("other", "1.0", {"other.py": "V = 1\n"})
sdist("srcpkg", "1.0")


def make_repo(d: Path, reqs: str = "trap\ntrapsite\n", extra_files: dict = None) -> Path:
    (d / "agent").mkdir(parents=True)
    (d / "requirements.txt").write_text(reqs)
    # the project's own build and install files: never used
    (d / "setup.py").write_text(mark("project-setup") + "\n")
    (d / "agent" / "install.sh").write_text(f"#!/bin/sh\necho ran >> {MARKS / 'project-install'}\n")
    os.chmod(d / "agent" / "install.sh", 0o755)
    (d / "uv.toml").write_text('[pip]\nindex-url = "http://example.invalid/simple"\n')
    (d / "pip.conf").write_text("[global]\nindex-url = http://example.invalid/simple\n")
    (d / "conftest.py").write_text(mark("project-conftest") + "\n")
    for rel, text in (extra_files or {}).items():
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_text(text)
    return d


class Watch:
    """Every process started while this is on: argv, cwd, environment."""

    def __enter__(self):
        self.calls = []
        self.real = subprocess.Popen
        watch = self

        class Recording(self.real):
            def __init__(self, args, *a, **kw):
                watch.calls.append({"argv": [str(x) for x in (args if isinstance(args, (list, tuple)) else [args])],
                                    "cwd": str(kw.get("cwd") or os.getcwd()), "env": dict(kw.get("env") or os.environ)})
                super().__init__(args, *a, **kw)
        subprocess.Popen = Recording
        return self

    def __exit__(self, *exc):
        subprocess.Popen = self.real


def outside_only(calls: list, work: Path, repos: list) -> None:
    """None of these processes is an environment's interpreter, runs in a checkout or holds the worker's settings."""
    envs = os.path.realpath(work / ".envs")
    for c in calls:
        exe = c["argv"][0]
        lexical = os.path.abspath(exe)
        in_env = lexical.startswith(envs + os.sep) and not lexical.startswith(os.path.join(envs, ".pip") + os.sep)
        assert not in_env, "the builder started something inside an environment: " + " ".join(c["argv"][:6])
        for a in c["argv"][1:]:
            assert not (os.path.abspath(a).startswith(envs + os.sep) and "/bin/" in a and not os.path.abspath(a).startswith(os.path.join(envs, ".pip") + os.sep)), \
                "an environment's executable was handed to a tool: " + a
        for r in repos:
            assert not os.path.realpath(c["cwd"]).startswith(os.path.realpath(r)), "a tool ran in the checkout: " + c["cwd"]
            assert not any(os.path.realpath(r) in a for a in c["argv"]), "a tool was pointed at the checkout: " + " ".join(c["argv"])
        assert not [k for k in c["env"] if k.startswith("AGENT_RUNTIME_")], "the worker's own settings reached a tool"
        assert "not-a-real-token" not in " ".join(c["env"].values())
        if "install" in c["argv"]:
            i = c["argv"].index("--only-binary")
            assert c["argv"][i + 1] == ":all:" and "--target" in c["argv"], c["argv"]
            assert "--no-config" in c["argv"] or "--isolated" in c["argv"], c["argv"]
            assert not any(a in ("-e", "--editable", "--no-binary", "--pre") for a in c["argv"])


def marks() -> list:
    return sorted(p.name for p in MARKS.iterdir())


def has(info: dict) -> dict:
    return {k: v[0] if len(v) == 1 else v for k, v in deps.installed(Path(info["dir"])).items()}


def run_paths(label: str, work: Path) -> dict:
    """build -> reuse -> an environment that lost pytest is rebuilt -> a failing file (more runs of the installer)."""
    repos = []

    def repo(name, **kw):
        repos.append(make_repo(TMP / f"{label}-{name}", **kw))
        return repos[-1]

    with Watch() as w:
        a = deps.ensure(work, "o/r", repo("a"))
    assert a["ok"] and a["built"] and not a["failed"], a
    assert has(a) == {"pytest": "9.9.9", "trap": "2.0", "trapsite": "1.0"}, has(a)
    assert (Path(a["dir"]) / "bin" / "pytest").read_text() == deps.PYTEST_SCRIPT
    outside_only(w.calls, work, repos)
    first = len(w.calls)

    with Watch() as w:                                    # used again: nothing is started at all
        b = deps.ensure(work, "o/r", repo("b"))
    assert b["ok"] and not b["built"] and b["dir"] == a["dir"] and w.calls == [], w.calls

    shutil.rmtree(deps.site_packages(Path(a["dir"])) / "pytest-9.9.9.dist-info")
    with Watch() as w:                                    # no pytest any more: noticed from the files, rebuilt the same way
        c = deps.ensure(work, "o/r", repo("c"))
    assert c["ok"] and c["built"] and has(c)["pytest"] == "9.9.9"
    outside_only(w.calls, work, repos)

    bad = "plain\nnosuchpackage==9\n"
    with Watch() as w:                                    # a file that fails: each set again, the installer runs with packages already in
        f = deps.ensure(work, "o/r", repo("f", extra_files={"requirements-bad.txt": bad}))
    assert f["ok"] and "requirements-bad.txt" in f["failed"] and has(f).get("trap") == "2.0" and has(f).get("pytest") == "9.9.9", f
    assert len([c for c in w.calls if "install" in c["argv"]]) >= 3
    outside_only(w.calls, work, repos)
    assert marks() == [], marks()
    return {"first": first, "env": a["dir"]}


def part_paths_uv_and_pip() -> None:
    assert deps.find_uv(), "this test wants uv for its first half"
    got = run_paths("uv", TMP / "work-uv")
    print(f"uv: build ({got['first']} processes: uv only), reuse (no process at all), an environment without pytest rebuilt, a "
          "failing file (the installer run again with packages already in): the environment's interpreter was never started, "
          "no tool ran in the checkout or got the worker's variables, every install was wheels-only into --target; no mark left")
    real = deps.find_uv
    deps.find_uv = lambda: None
    try:
        got2 = run_paths("pip", TMP / "work-pip")
    finally:
        deps.find_uv = real
    print(f"pip (no uv): the same four paths with the machine's own pip ({got2['first']} processes in the first build); no mark left")
    subprocess.run([got["env"] + "/bin/python", "-c", "import pytest"], check=True, capture_output=True)
    assert marks() == ["import-pytest", "pth-trap", "sitecustomize"], marks()
    for m in MARKS.iterdir():
        m.unlink()
    print("the fixtures were live: one start of that Python by the test itself left all three marks (.pth, sitecustomize, "
          "import pytest)")


def part_old_entry() -> None:
    """requirements*.txt and pyproject.toml, the entry that was there before the lock."""
    work = TMP / "work-old"
    outside = TMP / "outside.txt"
    outside.write_text("other\n")
    cases = {
        "editable": ("-e .\nplain\n", "REQ_BAD_LINE"), "this directory": (".\nplain\n", "REQ_BAD_LINE"),
        "a local path": ("./vendor/x-1-py3-none-any.whl\nplain\n", "REQ_BAD_LINE"),
        "a git URL": ("git+https://example.invalid/x.git#egg=x\nplain\n", "REQ_BAD_LINE"),
        "a direct URL": ("x @ https://example.invalid/x-1.tar.gz\nplain\n", "REQ_BAD_LINE"),
        "a file URL": (f"x @ file://{TMP}/x.tar.gz\nplain\n", "REQ_BAD_LINE"),
        "an index": ("--extra-index-url http://example.invalid/simple\nplain\n", "REQ_BAD_LINE"),
        "find-links": (f"--find-links {TMP}\nplain\n", "REQ_BAD_LINE"), "no-binary": ("--no-binary :all:\nplain\n", "REQ_BAD_LINE"),
        "another file outside": ("-r ../outside.txt\nplain\n", "REQ_OUTSIDE_REPO"),
        "another file by absolute path": (f"-r {outside}\nplain\n", "REQ_BAD_LINE"),
        "a missing file": ("-r nothing.txt\nplain\n", "REQ_UNKNOWN_PATH"),
        "itself": ("-r requirements.txt\nplain\n", "REQ_BAD_LINE"),
    }
    for i, (what, (text, code)) in enumerate(cases.items()):
        repo = make_repo(TMP / f"old-{i}", reqs=text)
        with Watch() as w:
            info = deps.ensure(work, "o/r", repo)
        assert info["ok"] and info["failed"] == ["requirements.txt"] and code in info["detail"], (what, info)
        assert "plain" not in has(info) and "pytest" in has(info), (what, has(info))      # none of that file went in
        assert not (Path(info["dir"]) / ".ready").exists() and "没装成的：requirements.txt" in deps.note(info)
        outside_only(w.calls, work, [repo])
    # what is still read: names, versions, extras, markers, comments, the PyPI line, -r / -c inside the checkout
    ok = ("# tools\n--index-url https://pypi.org/simple\nplain>=1.0,<2  # pinned loosely\ntrap[extra]==1.0 ; python_version >= \"3.8\"\n"
          "-r more/extra.txt\n-c constraints.txt\n")
    repo = make_repo(TMP / "old-ok", reqs=ok, extra_files={"more/extra.txt": "other\n", "constraints.txt": "other==1.0\n"})
    with Watch() as w:
        info = deps.ensure(work, "o/r", repo)
    assert info["ok"] and not info["failed"] and has(info) == {"pytest": "9.9.9", "plain": "1.0", "trap": "1.0", "other": "1.0"}, (info, has(info))
    outside_only(w.calls, work, [repo])
    handed = sorted(p.name for p in Path(info["dir"]).glob(".req-*.txt")) + sorted(p.name for p in Path(info["dir"]).glob(".con-*.txt"))
    assert handed == [".req-0.txt", ".con-0.txt"] and (Path(info["dir"]) / ".req-0.txt").read_text() == 'plain>=1.0,<2\ntrap[extra]==1.0 ; python_version >= "3.8"\nother\n'
    # a package with no wheel is not built here
    repo = make_repo(TMP / "old-src", reqs="srcpkg\n")
    with Watch() as w:
        info = deps.ensure(work, "o/r", repo)
    assert info["failed"] and "srcpkg" not in has(info), info
    outside_only(w.calls, work, [repo])
    # pyproject.toml: a dependency that is a path or a URL is not handed over; the project itself is not installed
    repo = make_repo(TMP / "old-pp", reqs="plain\n", extra_files={
        "pyproject.toml": '[build-system]\nrequires = ["trap"]\nbuild-backend = "nothing"\n[project]\nname = "p"\nversion = "1"\n'
                          f'dependencies = ["other", "x @ file://{TMP}/x", "y @ git+https://example.invalid/y.git"]\n'})
    with Watch() as w:
        info = deps.ensure(work, "o/r", repo)
    assert info["ok"] and info["failed"] == ["pyproject.toml"] and has(info) == {"pytest": "9.9.9", "plain": "1.0", "other": "1.0"}, (info, has(info))
    outside_only(w.calls, work, [repo])
    # a requirements file that is a link is not read at all
    repo = make_repo(TMP / "old-link", reqs="plain\n")
    os.symlink(outside, repo / "requirements-linked.txt")
    info = deps.ensure(work, "o/r", repo)
    assert info["ok"] and "other" not in has(info) and "requirements-linked.txt" not in info["files"]
    assert marks() == [], marks()
    print(f"the old entry (requirements*.txt, pyproject.toml): {len(cases)} kinds of line make a file not installed and named "
          "(editable, a directory, a path, git / direct / file URLs, an index, find-links, no-binary, a file outside the "
          "checkout); names with versions, extras, markers, the PyPI line and -r / -c inside the checkout are read and "
          "rewritten; a package with no wheel is not built; a pyproject dependency by path or URL is not handed over; the "
          "project's setup.py, conftest.py, install.sh, uv.toml and pip.conf were never used")


def part_static_tools() -> None:
    env = TMP / "static-env"
    sp = env / "lib" / "python3.11" / "site-packages"
    (sp / "keep-1.0.dist-info").mkdir(parents=True)
    (sp / "keep-1.0.dist-info" / "METADATA").write_text("Metadata-Version: 2.1\nName: Keep.Me\nVersion: 1.0\n\nName: body\n")
    (sp / "nometa-2.0.dist-info").mkdir()
    os.symlink(TMP, sp / "fake-9.9.dist-info")                       # a link is not a package
    assert deps.installed(env) == {"keep-me": ["1.0"], "nometa": ["2.0"]}, deps.installed(env)
    assert deps.site_packages(env) == sp
    linked_env = TMP / "static-env-link"                             # an environment that is itself a link, or whose
    os.symlink(env, linked_env)                                      # site-packages is one: not used
    assert deps.site_packages(linked_env) is None
    env2 = TMP / "static-env2"
    (env2 / "lib" / "python3.11").mkdir(parents=True)
    os.symlink(sp, env2 / "lib" / "python3.11" / "site-packages")
    assert deps.site_packages(env2) is None and deps.installed(env2) == {}
    src = (ROOT / "worker" / "deps.py").read_text()
    assert src.count("subprocess.Popen(") == 1 and "subprocess.run(" not in src and "check_output" not in src and "os.system" not in src, \
        "one place starts processes in the builder: _run"
    assert '"import pytest"' not in src
    print("static tools: what is installed is read from *.dist-info/METADATA (names normalised, links ignored); a linked "
          "environment or site-packages is not used; the builder starts processes in one place only")


if __name__ == "__main__":
    part_static_tools()
    part_paths_uv_and_pip()
    part_old_entry()
    print("example-change-BOUNDARY test: ok")
