"""the machine's own SSH key, runtime provisioning, capability self-check, dispatch by capability.

  python -m pytest tests/test_onboard1.py

Everything here runs in temporary directories under the isolated HOME of tests/conftest.py: no download, no
network, nothing of the live worker (its work root, its env file, its key, its runtime directory) is touched.
Fake uv / Blender / ssh programs are small shell scripts written into tmp_path.
The server part needs fastapi (skipped where requirements.txt is not installed).
"""
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

import pytest
from page_source import chinese

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")

from conftest import ISOLATED_HOME  # noqa: E402
from server import onboard  # noqa: E402
from worker import runtime, selfcheck, sshkey  # noqa: E402

PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq3m8c0rWf6dQyYc1g3vVxkQqk8u3v2iQm1n6c9y2Zp agent-runtime h:w"
FP = "SHA256:abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"
REPO = "example/roan"


def script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


# ---------------------------------------------------------------- 7. never the production directories

def test_runtime_and_key_dirs_are_isolated():
    """Never the worker user's real directories (another test may point HOME at its own temp dir: also fine)."""
    import pwd
    real = Path(pwd.getpwuid(os.getuid()).pw_dir)
    for d in (runtime.root(), sshkey.key_dir(), selfcheck.state_path(Path.home() / "x")):
        assert not d.is_relative_to(real) and d.is_relative_to(tempfile.gettempdir()), d
    assert ISOLATED_HOME.is_relative_to(tempfile.gettempdir())


# ---------------------------------------------------------------- 1. the key

def test_key_made_once_private_stays(tmp_path):
    d = tmp_path / "ssh"
    k = sshkey.ensure_key(d, "agent-runtime test")
    assert k["created"] and k["public_key"].startswith("ssh-ed25519 ") and k["fingerprint"].startswith("SHA256:")
    assert stat.S_IMODE((d / "id_ed25519").stat().st_mode) == 0o600
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    private = (d / "id_ed25519").read_text()
    assert "PRIVATE KEY" in private and private not in json.dumps(k) and "PRIVATE" not in json.dumps(k)
    again = sshkey.ensure_key(d)
    assert not again["created"] and again["fingerprint"] == k["fingerprint"]
    (d / "id_ed25519.pub").unlink()     # the public half is derived again from the private key
    assert sshkey.ensure_key(d)["public_key"].split()[:2] == k["public_key"].split()[:2]


def test_key_errors_are_codes(tmp_path, monkeypatch):
    monkeypatch.setattr(sshkey.shutil, "which", lambda _: None)
    assert sshkey.ensure_key(tmp_path / "k") == {"error_code": "SSH_KEYGEN_MISSING"}


def test_ssh_t_greetings():
    hi = "Hi example/roan! You've successfully authenticated, but GitHub does not provide shell access."
    assert sshkey.parse_ssh_t(1, hi, REPO) == {"ok": True, "code": None, "opens": REPO}
    assert sshkey.parse_ssh_t(1, hi.replace("sampleproject", "other"), REPO)["code"] == "DEPLOY_KEY_OTHER_REPO"
    assert sshkey.parse_ssh_t(255, "git@github.com: Permission denied (publickey).", REPO)["code"] == \
        "DEPLOY_KEY_NOT_REGISTERED"
    assert sshkey.parse_ssh_t(255, "ssh: connect to host github.com port 22: Connection timed out", REPO)["code"] \
        == "REPO_UNREACHABLE"


def test_check_ssh_uses_only_this_key(tmp_path, monkeypatch):
    d = tmp_path / "ssh"
    sshkey.ensure_key(d)
    log = tmp_path / "args"
    fake = script(tmp_path / "bin/ssh", f'echo "$@" > {log}\necho "Hi {REPO}! You\'ve successfully authenticated, '
                                        f'but GitHub does not provide shell access." >&2\nexit 1\n')
    monkeypatch.setattr(sshkey.shutil, "which", lambda n: str(fake) if n == "ssh" else None)
    assert sshkey.check_ssh(REPO, d)["ok"]
    args = log.read_text()
    assert "IdentitiesOnly=yes" in args and str(d / "id_ed25519") in args and "BatchMode=yes" in args
    assert "IdentityAgent=none" in args and "git@github.com" in args


def test_repo_names_match_the_server():
    for r in (REPO, f"git@github.com:{REPO}.git", f"https://github.com/{REPO}", f"https://github.com/{REPO}.git/"):
        assert sshkey.slug(r) == REPO == onboard.repo_slug(r)


def test_repo_access_falls_back_to_machine_git():
    denied = lambda repo, d=None: {"ok": False, "code": "DEPLOY_KEY_NOT_REGISTERED", "opens": None}  # noqa: E731
    opens = lambda repo, d=None: {"ok": True, "code": None, "opens": REPO}  # noqa: E731
    r = sshkey.repo_access([REPO], None, ssh=opens, git=lambda *a: False)
    assert r["ok"] and r["repos"][REPO]["via"] == "deploy_key"
    r = sshkey.repo_access([REPO], None, ssh=denied, git=lambda *a: True)
    assert r["ok"] and r["repos"][REPO] == {"ok": True, "via": "machine_git", "code": None,
                                            "deploy_key": "DEPLOY_KEY_NOT_REGISTERED"}
    r = sshkey.repo_access([REPO], None, ssh=denied, git=lambda *a: False)
    assert not r["ok"] and r["code"] == "REPO_ACCESS_DENIED"
    r = sshkey.repo_access([REPO, "o/second"], None, ssh=opens, git=lambda *a: False)
    assert r["repos"]["o/second"]["code"] == "REPO_ACCESS_DENIED" and r["repos"][REPO]["ok"]


# ---------------------------------------------------------------- 2. runtime: what a repository needs

sampleproject = {
    "pyproject.toml": None,
    "engine/pyproject.toml": b'[project]\nname = "sampleproject-engine"\nrequires-python = ">=3.11"\n',
    "engine/install.sh": b"#!/usr/bin/env bash\n",
    "engine/requirements.txt": b"jsonschema==4.26.0\n",
    "requirements-dev.txt": b"pytest==8.3.4\n",
    "tools/dev_env.py": b"",
    "engine/sampleproject_engine/blender_shots/__init__.py": b"",
    "engine/sampleproject_engine/box.py": b"tesseract --version",
    "engine/sampleproject_engine/qa/speech_lang.py": b"",
}


def reader(files):
    return lambda p: files.get(p)


def test_profile_of_the_engine_repository():
    p = runtime.profile(reader(sampleproject))
    assert p["python"] == 11 and p["engine"] and p["dev_env"]
    assert p["env_files"] == ["engine/requirements.txt", "requirements-dev.txt"]
    assert p["tools"] == {"blender": "3.6", "tesseract": "", "whisper_model": "", "age": ""}
    plain = runtime.profile(reader({"pyproject.toml": b'[project]\nrequires-python = ">=3.9"\n'}))
    assert plain == {"python": 9, "engine": False, "dev_env": False, "env_files": [], "tools": {}}
    own = runtime.profile(reader({".agent-runtime/runtime.json": b'{"python": "3.12", "tools": {"blender": "4.2",'
                                                                b' "rm -rf": "x"}}'}))
    assert own["python"] == 12 and own["tools"] == {"blender": "4.2"}


def test_checksum_listing_and_download(tmp_path):
    good = "a" * 64
    assert runtime.sha_from_listing(f"{good}  blender-3.6.23-linux-x64.tar.xz\n{'b' * 64}  other.zip",
                                    "blender-3.6.23-linux-x64.tar.xz") == good
    assert runtime.sha_from_listing(good + "\n", "uv.tar.gz") == good
    src = tmp_path / "src.bin"
    src.write_bytes(b"payload")
    import hashlib
    ok = hashlib.sha256(b"payload").hexdigest()
    got = runtime.download(src.as_uri(), tmp_path / "dl/a.bin", ok)
    assert got.read_bytes() == b"payload"
    with pytest.raises(runtime.RuntimeFail) as e:
        runtime.download(src.as_uri(), tmp_path / "dl/b.bin", "0" * 64)
    assert e.value.code == "RUNTIME_CHECKSUM_MISMATCH" and not list((tmp_path / "dl").glob("b.bin*"))
    with pytest.raises(runtime.RuntimeFail) as e:
        runtime.download((tmp_path / "nope").as_uri(), tmp_path / "dl/c.bin", None)
    assert e.value.code == "RUNTIME_DOWNLOAD_FAILED"


def test_python_installed_with_uv_into_the_runtime_dir(tmp_path, monkeypatch):
    """Python 3.10 machine, repository wants >= 3.11: uv installs 3.12 under <root>/python; no sudo, and uv
    sees none of the worker's settings or credentials."""
    base = tmp_path / "rt"
    envlog = tmp_path / "uv-env"
    uv = script(base / "bin/uv", f'''env > {envlog}
[ "$1 $2" = "python install" ] || exit 3
d="$UV_PYTHON_INSTALL_DIR/cpython-$3.0-linux-x86_64-gnu/bin"; mkdir -p "$d"
printf '#!/bin/sh\\necho {"$3"}.0\\n' > "$d/python$3"; chmod +x "$d/python$3"
''')
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "wkt_secret_value")
    monkeypatch.setattr(runtime.shutil, "which", lambda n: None)          # no python3.11+ on this machine
    monkeypatch.setattr(runtime, "own_python", lambda need: None)
    monkeypatch.setattr(runtime, "python_version", lambda exe: (3, 12, 0))
    with pytest.raises(runtime.RuntimeFail) as e:
        runtime.ensure_python(11, base, install=False)
    assert e.value.code == "PYTHON_MISSING"
    py = runtime.ensure_python(11, base)
    assert py == str(base / "python/cpython-3.12.0-linux-x86_64-gnu/bin/python3.12") and os.access(py, os.X_OK)
    seen = envlog.read_text()
    assert "wkt_secret_value" not in seen and "AGENT_RUNTIME_" not in seen and "sudo" not in uv.read_text()
    assert runtime.find_python(11, base) == py      # found again without uv
    assert runtime.task_env(base)["sampleproject_DEV_PYTHON"] == py


def test_a_python_nothing_can_be_built_on_is_passed_over(tmp_path, monkeypatch):
    f"""{1:d}# on 12-25: Homebrew's python3.12 could not load its XML module, "platform.mac_ver() returned an empty value"
    said uv, and the engine's environment failed every time. The worker's own Python makes one."""
    bad = script(tmp_path / "bin/python3.12", 'case "$2" in *mac_ver*) exit 1;; esac\necho 3.12.16\n')
    good = script(tmp_path / "bin/python3.13", "exit 0\n")
    there = {"python3.12": str(bad)}
    monkeypatch.setattr(runtime.shutil, "which", there.get)
    assert runtime.python_version(str(bad)) == (3, 12, 16) and not runtime.usable(str(bad))
    assert runtime.find_python(11, tmp_path / "rt") == sys.executable
    assert runtime.find_python(99, tmp_path / "rt") is None
    there["python3.13"] = str(good)
    assert runtime.find_python(11, tmp_path / "rt") == str(good)


def test_shared_env_one_per_repository(tmp_path, monkeypatch):
    base = tmp_path / "rt"
    calls = tmp_path / "calls"
    script(base / "bin/uv", f'''echo "$@" >> {calls}
if [ "$1" = venv ]; then mkdir -p "$4/bin"; touch "$4/bin/python"; fi
exit 0
''')
    tree = tmp_path / "tree"
    for f, b in (("engine/requirements.txt", b"jsonschema==4.26.0\n"), ("requirements-dev.txt", b"pytest==8.3.4\n")):
        (tree / f).parent.mkdir(parents=True, exist_ok=True)
        (tree / f).write_bytes(b)
    monkeypatch.setattr(runtime, "python_version", lambda exe: (3, 12, 0))
    files = ["engine/requirements.txt", "requirements-dev.txt"]
    first = runtime.ensure_env(REPO, tree, files, "/py", base)
    assert first["built"] and Path(first["dir"]).is_symlink() and first["dir"].endswith("envs/example-sampleproject")
    assert "--only-binary :all:" in calls.read_text()
    again = runtime.ensure_env(REPO, tree, files, "/py", base)
    assert not again["built"] and again["key"] == first["key"]
    (tree / "requirements-dev.txt").write_text("pytest==8.3.5\n")
    third = runtime.ensure_env(REPO, tree, files, "/py", base)
    assert third["built"] and third["key"] != first["key"]
    assert os.readlink(base / "envs/example-sampleproject") == f"example-sampleproject-{third['key']}"
    (tree / "requirements-dev.txt").write_text("-e git+https://x/y\n")     # never handed to the installer
    with pytest.raises(runtime.RuntimeFail) as e:
        runtime.ensure_env(REPO, tree, files, "/py", base)
    assert e.value.code == "ENV_BUILD_FAILED"


def test_blender_version_and_minimal_render(tmp_path, monkeypatch):
    base = tmp_path / "rt"
    exe = script(base / "blender/blender-3.6.23-linux-x64/blender", '''
if [ "$1" = --version ]; then echo "Blender 3.6.23"; exit 0; fi
for a; do last="$a"; done
echo png > "$last"; echo AR_RENDER_OK
''')
    monkeypatch.delenv("sampleproject_BLENDER", raising=False)
    monkeypatch.setattr(runtime.shutil, "which", lambda n: None)
    b = runtime.ensure_blender((3, 6), base, install=False)
    assert b == {"path": str(exe), "version": "3.6.23"}
    r = runtime.blender_render(b["path"])
    assert r["ok"] and r["code"] is None and r["seconds"] >= 0
    with pytest.raises(runtime.RuntimeFail) as e:
        runtime.ensure_blender((4, 2), base, install=False)
    assert e.value.code == "BLENDER_TOO_OLD"
    bad = script(tmp_path / "bad/blender", 'echo "Blender 3.6.0"; exit 0\n')
    assert runtime.blender_render(str(bad))["code"] == "BLENDER_RENDER_FAILED"
    assert runtime.task_env(base)["sampleproject_BLENDER"] == str(exe)


def test_check_repo_reports_codes_without_installing(tmp_path, monkeypatch):
    base = tmp_path / "rt"
    monkeypatch.setattr(runtime.shutil, "which", lambda n: None)
    monkeypatch.setattr(runtime, "own_python", lambda need: None)
    monkeypatch.setattr(runtime, "tesseract_candidates", lambda base=None: [])
    monkeypatch.delenv("sampleproject_BLENDER", raising=False)
    monkeypatch.delenv("VOICEOVER_WHISPER_MODEL", raising=False)
    out = runtime.check_repo(REPO, tmp_path / "mirror", base, install=False, read=reader(sampleproject))
    assert out["python"]["code"] == "PYTHON_MISSING"
    assert out["engine"]["code"] == "PYTHON_MISSING"
    assert out["blender"]["code"] == "BLENDER_MISSING"
    assert out["age"]["code"] == "AGE_MISSING"
    assert out["tesseract"]["code"] == "TESSERACT_MISSING"
    assert out["whisper_model"]["code"] == "WHISPER_MODEL_MISSING"
    assert not list(base.glob("**/*"))      # nothing installed with provisioning off
    assert runtime.check_repo(REPO, None, base, install=False)["python"]["code"] == "MIRROR_MISSING"


def test_whisper_model_magic(tmp_path, monkeypatch):
    monkeypatch.delenv("VOICEOVER_WHISPER_MODEL", raising=False)
    m = tmp_path / "models/ggml-base.bin"
    m.parent.mkdir(parents=True)
    m.write_bytes(b"lmgg" + b"\0" * 2_000_000)
    assert runtime.ensure_whisper_model(tmp_path)["path"] == str(m)
    m.write_bytes(b"<html>" + b"\0" * 2_000_000)
    with pytest.raises(runtime.RuntimeFail):
        runtime.ensure_whisper_model(tmp_path)


# ---------------------------------------------------------------- 3. the self-check

def test_selfcheck_triggers():
    assert selfcheck.trigger({}, "abc") == "onboard"
    assert selfcheck.trigger({"code": "abc"}, "def") == "upgrade"
    assert selfcheck.trigger({"code": "abc"}, "abc") == "startup"
    assert selfcheck.due({}, time.time(), 12)
    assert not selfcheck.due({"at": time.time()}, time.time(), 12)
    assert selfcheck.due({"at": time.time() - 13 * 3600}, time.time(), 12)


def test_selfcheck_run_merges_repositories_and_logins(tmp_path):
    def check_repo(repo, mirror, say):
        return {"profile": {}, "python": {"ok": True, "code": None, "version": "3.12.8"},
                "blender": {"ok": repo == REPO, "code": None if repo == REPO else "BLENDER_MISSING", "render_s": 2.5}}
    access = lambda repos, d, base: {"ok": True, "code": None, "repos": {r: {"ok": True} for r in repos}}  # noqa
    items = selfcheck.run([REPO, "o/two"], lambda r: tmp_path, probe={"claude_code": {"health": "ok"},
                                                                     "codex": {"health": "auth"}},
                          check_repo=check_repo, repo_access=access)
    assert items["python"]["ok"] and items["python"]["version"] == "3.12.8"
    assert not items["blender"]["ok"] and items["blender"]["code"] == "BLENDER_MISSING"
    assert items["blender"]["repos"][REPO]["ok"] and not items["blender"]["repos"]["o/two"]["ok"]
    assert items["claude_code"]["ok"] and items["codex"] == {"ok": False, "code": "LOGIN_MISSING", "health": "auth"}
    rep = selfcheck.report(items, "onboard", "sha1")
    only = selfcheck.run([REPO], lambda r: tmp_path, only={"repo_access"}, repo_access=access)
    assert set(only) == {"repo_access"}
    merged = selfcheck.report(only, "key", "sha1", previous=rep)
    assert "blender" in merged["items"] and merged["trigger"] == "key"
    selfcheck.save(tmp_path, merged)
    assert selfcheck.load(tmp_path)["items"]["python"]["ok"]


def test_selfcheck_failure_is_a_code(tmp_path):
    def boom(*a, **k):
        raise ValueError("x")
    items = selfcheck.run([REPO], lambda r: None, check_repo=boom, repo_access=boom)
    assert items["repo_access"]["code"] == "SELFCHECK_ERROR" and items["python"]["code"] == "SELFCHECK_ERROR"


def test_worker_reports_public_key_only_and_rechecks_on_registration(monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "dummy")
    from worker import main
    w = main.Worker.__new__(main.Worker)
    w.ssh_key = {"public_key": PUB, "fingerprint": FP, "created": True}
    w.capabilities = {"items": {"repo_access": {"ok": True, "repos": {REPO: {"ok": True, "via": "machine_git"}}}}}
    import asyncio
    w.selfcheck_wake = asyncio.Event()
    w.selfcheck_only = None
    rep = w.onboard_report()
    assert rep["ssh_key"] == {"public_key": PUB, "fingerprint": FP} and rep["capabilities"] is w.capabilities
    w.note_onboard({"deploy_key_registered_at": "2026-12-17T10:00:00Z"})   # access only via the machine's git
    assert w.selfcheck_wake.is_set() and w.selfcheck_only == {"repo_access"}
    w.selfcheck_wake.clear()
    w.note_onboard({"deploy_key_registered_at": "2026-12-17T10:00:00Z"})   # the same registration: nothing
    assert not w.selfcheck_wake.is_set()
    w.note_onboard({})
    assert not w.selfcheck_wake.is_set()


# ---------------------------------------------------------------- 4/5. server rules (pure)

CAPS_BAD = {"items": {"repo_access": {"ok": False, "code": "REPO_ACCESS_DENIED",
                                      "repos": {REPO: {"ok": False, "code": "REPO_ACCESS_DENIED"}}},
                      "python": {"ok": True, "repos": {REPO: {"ok": True}}},
                      "blender": {"ok": False, "code": "BLENDER_RENDER_FAILED"},
                      "tesseract": {"ok": False, "code": "TESSERACT_MISSING"}}}


def test_key_report_never_takes_a_private_key():
    assert onboard.clean_key({"public_key": PUB, "fingerprint": FP}) == {"public_key": PUB, "fingerprint": FP}
    assert onboard.clean_key({"public_key": "-----BEGIN OPENSSH PRIVATE KEY-----\nb3Blbn", "fingerprint": FP}) is None
    assert onboard.clean_key({"error_code": "SSH_KEYGEN_FAILED"}) == {"error_code": "SSH_KEYGEN_FAILED"}
    assert onboard.clean_key("x") is None


def test_dispatch_by_capability():
    caps = onboard.clean_capabilities(CAPS_BAD)
    repo_task = {"repo": "git@github.com:example/roan.git", "title": "fix", "prompt": "x"}
    assert onboard.missing(repo_task, caps) == [{"item": "repo_access", "repo": REPO, "code": "REPO_ACCESS_DENIED"}]
    assert onboard.missing({"repo": "other/repo", "prompt": "x"}, caps) == []      # reported for sampleproject only
    assert onboard.missing({"prompt": "plain question"}, caps) == []
    assert onboard.missing({"prompt": "render it in Blender"}, caps)[0]["code"] == "BLENDER_RENDER_FAILED"
    assert onboard.missing({"prompt": "x", "needs": json.dumps(["tesseract"])}, caps)[0]["item"] == "tesseract"
    # 5. loose coupling: no report (older worker) or no such item -> never held back; no version compared
    assert onboard.missing(repo_task, None) == [] and onboard.missing({"prompt": "blender"}, {"items": {}}) == []
    assert onboard.missing(repo_task | {"needs": ["engine"]}, caps | {"code": "some-other-version"}) == \
        onboard.missing(repo_task, caps)


def test_red_lines_name_the_one_step():
    rows = onboard.blocked_view(onboard.clean_capabilities(CAPS_BAD), "box-7")
    by = {r["item"]: r for r in rows}
    assert set(by) == {"repo_access", "blender", "tesseract"}
    assert "一键登记" in by["repo_access"]["step"] and by["repo_access"]["repo"] == REPO
    assert "sudo apt-get install -y tesseract-ocr" in by["tesseract"]["step"] and "box-7" in by["tesseract"]["step"]
    assert all(r["step"] for r in rows)
    assert onboard.human_step("SOMETHING_NEW", "h") == onboard.DEFAULT_STEP.format(host="h")


def test_capability_report_is_bounded():
    big = {"items": {"python": {"ok": True, "detail": "x" * 5000, "repos": {f"o/r{i}": {"ok": True} for i in range(50)}},
                     "whatever": {"ok": False}}, "at": 1.0}
    c = onboard.clean_capabilities(big)
    assert set(c["items"]) == {"python"} and len(c["items"]["python"]["detail"]) == 240
    assert len(c["items"]["python"]["repos"]) == 20
    assert onboard.clean_capabilities({"items": {"python": {"ok": "yes", "code": "rm -rf /"}}})["items"]["python"] \
        == {"ok": False, "code": "UNKNOWN"}


class FakeGitHub:
    def __init__(self, keys=(), post_status=201, get_status=200, post_body=None):
        self.keys, self.post_status, self.get_status, self.post_body = list(keys), post_status, get_status, post_body
        self.posted = []
        self.headers = []

    def get(self, url, headers=None, params=None):
        self.headers.append(headers)
        return R(self.get_status, self.keys)

    def post(self, url, headers=None, json=None):
        self.headers.append(headers)
        self.posted.append((url, json))
        return R(self.post_status, self.post_body or {"id": 77})


class R:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def test_deploy_key_registration(monkeypatch):
    monkeypatch.delenv(onboard.TOKEN_VAR, raising=False)
    assert onboard.register(REPO, PUB, "t", FakeGitHub())["code"] == "GITHUB_ADMIN_TOKEN_MISSING"
    gh = FakeGitHub()
    r = onboard.register(REPO, PUB, "agent-runtime h", gh, tok="ghp_secret_token_value")
    assert r == {"ok": True, "code": None, "id": 77, "existing": False}
    url, body = gh.posted[0]
    assert url.endswith(f"/repos/{REPO}/keys") and body["read_only"] is False and body["key"] == " ".join(PUB.split()[:2])
    assert "ghp_secret_token_value" not in json.dumps(r)
    gh = FakeGitHub(keys=[{"id": 5, "key": " ".join(PUB.split()[:2]), "read_only": False}])
    assert onboard.register(REPO, PUB, "t", gh, tok="x") == {"ok": True, "code": None, "id": 5, "existing": True,
                                                              "read_only": False}
    assert not gh.posted
    assert onboard.register(REPO, PUB, "t", FakeGitHub(post_status=422, post_body={
        "errors": [{"message": "key is already in use"}]}), tok="x")["code"] == "DEPLOY_KEY_IN_USE"
    assert onboard.register(REPO, PUB, "t", FakeGitHub(get_status=401), tok="x")["code"] == "GITHUB_TOKEN_REJECTED"
    assert onboard.register("not a repo", PUB, "t", FakeGitHub(), tok="x")["code"] == "BAD_DEPLOY_KEY_REQUEST"
    monkeypatch.setenv(onboard.WRITE_VAR, "0")
    gh = FakeGitHub()
    onboard.register(REPO, PUB, "t", gh, tok="x")
    assert gh.posted[0][1]["read_only"] is True


def test_deploy_key_only_on_allowed_repositories(monkeypatch):
    monkeypatch.setenv(onboard.REPOS_VAR, f"{REPO}, bad repo ,o/second")
    assert onboard.allowed_repos() == [REPO, "o/second"]
    assert onboard.wanted_repos(None) == [REPO]
    caps = {"items": {"repo_access": {"repos": {"evil/repo": {}, "o/second": {}}}}}
    assert onboard.wanted_repos(caps) == ["o/second"]
    monkeypatch.setenv(onboard.REPOS_VAR, "")
    assert onboard.wanted_repos(None) == []


def test_admin_page_has_the_new_machine_card():
    page = chinese((ROOT / "server/static/admin.html").read_text())
    assert "终端 SSH 密钥" in page and '"登记公钥"' in page and "/deploy-key" in page
    assert "缺少依赖：${capName(b)}" in page and "capSort(w).manual.filter" in page


def test_onboarding_doc():
    doc = (ROOT.parent / "docs/worker-onboarding.md").read_text()
    for word in ("一键登记", "AGENT_RUNTIME_REPOS", "AGENT_RUNTIME_GITHUB_ADMIN_TOKEN", "sudo"):
        assert word in doc


# ---------------------------------------------------------------- the server (needs fastapi)

def test_server_flow(monkeypatch):
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed: the server part runs where requirements.txt is installed")
    # The MCP session manager can only enter its lifespan once. Give this integration
    # test its own app, DB and event loop when running alongside other server tests.
    if "server.app" in sys.modules:
        import subprocess
        subprocess.run([sys.executable, "-m", "pytest", "-q", __file__ + "::test_server_flow"],
                       cwd=ROOT, check=True)
        return
    tmp = Path(tempfile.mkdtemp(prefix="ar-onboard1-"))
    os.environ["AGENT_RUNTIME_DB"] = str(tmp / "t.db")
    os.environ.setdefault("AGENT_RUNTIME_API_KEY", "admin-key-for-onboard1")
    monkeypatch.setenv(onboard.REPOS_VAR, REPO)
    monkeypatch.delenv(onboard.TOKEN_VAR, raising=False)
    from common import config
    from server import app as appmod
    KEY = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}
    FEATS = ["attachments", "prep", "subdir", "slots", "capabilities"]
    with TestClient(appmod.app) as c:
        def add(name, host, caps=None):
            code = c.post("/v1/enroll", headers=KEY, json={}).json()["code"]
            tok = c.post("/w/enroll", json={"code": code, "name": name, "host": host}).json()["worker_token"]
            h = {"Authorization": "Bearer " + tok}
            body = {"name": name, "host": host, "adapters": ["codex"], "features": FEATS}
            if caps is not None:
                body |= {"ssh_key": {"public_key": PUB, "fingerprint": FP}, "capabilities": caps}
            r = c.post("/w/register", headers=h, json=body)
            assert r.status_code == 200, r.text
            return r.json()["worker_id"], h, r.json()

        def lease(w):
            return c.post("/w/lease?wait=0", headers=w[1], json={"worker_id": w[0]}).json()["task"]

        bad = add("w1", "new-box", {"at": time.time(), "items": CAPS_BAD["items"]})
        assert "deploy_key_registered_at" not in bad[2]
        old = add("w1", "old-box")                       # older worker: no report at all
        appmod.project_repositories.add(appmod, appmod.DEFAULT_PROJECT, REPO)
        t = c.post("/v1/tasks", headers=KEY, json={"prompt": "x", "repo": REPO}).json()
        assert "id" in t, t.get("error_code")
        assert lease(bad) is None                        # lacks repo_access: does not take the repo task
        got = lease(old)
        assert got and got["id"] == t["id"]
        r = c.post("/v1/tasks", headers=KEY, json={"prompt": "x", "needs": ["nonsense"]})
        assert r.status_code == 400 and r.json()["error_code"] == "BAD_NEEDS"
        # admin sees the red line and the 新机 card; 一键登记 without a GitHub credential: 409 with the key
        view = next(w for w in c.get("/v1/workers", headers=KEY).json()["workers"] if w["id"] == bad[0])
        assert view["onboard"]["is_new"] and view["onboard"]["public_key"] == PUB and "ssh_key" not in view
        assert {b["item"] for b in view["onboard"]["blocked"]} >= {"repo_access", "blender"}
        ok = add("w1", "ok-box", {"at": time.time(), "items": {"repo_access": {"ok": True}}})
        okv = next(w for w in c.get("/v1/workers", headers=KEY).json()["workers"] if w["id"] == ok[0])
        assert not okv["onboard"]["is_new"]             # reaches its repos already: no 钥匙待登记 badge
        r = c.post(f"/v1/workers/{bad[0]}/deploy-key", headers=KEY, json={})
        assert r.status_code == 409 and r.json()["error_code"] == "GITHUB_ADMIN_TOKEN_MISSING"
        r = c.post(f"/v1/workers/{bad[0]}/deploy-key", headers=KEY, json={"manual": True})
        assert r.status_code == 200, r.text
        hb = c.post("/w/heartbeat", headers=bad[1], json={"worker_id": bad[0]}).json()
        assert hb["deploy_key_registered_at"]          # the worker runs ssh -T again on hearing this
        ok_caps = {"at": time.time(), "items": {"repo_access": {"ok": True, "repos": {REPO: {"ok": True,
                                                                                            "via": "deploy_key"}}}}}
        c.post("/w/heartbeat", headers=bad[1], json={"worker_id": bad[0], "capabilities": ok_caps})
        t2 = c.post("/v1/tasks", headers=KEY, json={"prompt": "y", "repo": REPO}).json()
        assert lease(bad)["id"] == t2["id"]


def test_whisper_published_digest_and_engine_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_MODEL_DIR", str(tmp_path / "engine-cache"))
    monkeypatch.setenv("AGENT_RUNTIME_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.delenv("VOICEOVER_WHISPER_MODEL", raising=False)
    def download(url, dest, sha):
        assert sha == "60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe"
        dest.write_bytes(b"lggm" + b"0" * 1_000_000)
    monkeypatch.setattr(runtime, "download", download)
    monkeypatch.setattr(runtime, "WHISPER_SIZE", 1_000_004)     # the size is checked too
    model = runtime.ensure_whisper_model(install=True)
    assert model["path"] == str(tmp_path / "engine-cache/ggml-base.bin")
    assert runtime.task_env()["VOICEOVER_WHISPER_MODEL"] == model["path"]


def test_git_keeps_existing_identity_and_limits_fallback_to_allowed_repo(tmp_path, monkeypatch):
    from worker import prep
    monkeypatch.setenv("AGENT_RUNTIME_SSH_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_RUNTIME_REPOS", REPO)
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    (tmp_path / sshkey.KEY_NAME).touch()
    attempts = []
    def run(args, cwd, timeout, ctx, stage, env):
        attempts.append(" -i " in env["GIT_SSH_COMMAND"])
        return (0, "") if attempts[-1] else (128, "git@github.com: Permission denied (publickey).")
    monkeypatch.setattr(prep, "_git_once", run)
    assert prep._git(["ls-remote", "git@github.com:" + REPO + ".git"])[0] == 0
    assert prep._git(["ls-remote", "git@github.com:other/repo.git"])[0] == 128
    assert prep._git(["ls-remote", "git@other.example:" + REPO])[0] == 128
    assert attempts == [False, True, False, False]
