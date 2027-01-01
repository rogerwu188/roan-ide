"""AR-INSTALL-NOGIT: worker install without git / GitHub.

  .venv/bin/python tests/test_install_nogit.py

- the package: only ar.py, worker/, adapters/, common/, install-worker.sh, requirements-worker.txt;
  byte-for-byte the same on every build; no server code, no tests
- GET /install/worker.tar.gz: valid enrollment code (not spent by downloading) or worker token -> 200
  with sha256 header; none / unknown / used / expired code, revoked token -> 401
- GET /install/worker.sh: no github.com; server URL + sha256 filled in; https behind the tunnel;
  plain http only for loopback
- worker.sh end to end (a real server on a free port, --download-only): downloads with the code in a
  header, checks the sha256, unpacks; a wrong sha256 installs nothing; a spent code gets a clear error
- worker/upgrade.py: swaps the code in and records .package; refuses a wrong sha256, odd tar entries
  and git checkouts; only upgrades when enabled and the server's package differs
- /admin: the install command is curl .../install/worker.sh | bash, no github.com, 用过即失效
Enrollment codes and tokens are never printed (shown as enr_…last4).
In-process + one throwaway server on a temp DB: never talks to 8787 or any real worker.
"""
import hashlib
import io
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ar-nogit-"))
os.environ["AGENT_RUNTIME_DB"] = str(TMP / "test.db")
os.environ.setdefault("AGENT_RUNTIME_API_KEY", "test-admin-for-install-nogit")
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from common import config  # noqa: E402
from server import app as appmod  # noqa: E402
from server import install_pkg  # noqa: E402
from worker import upgrade  # noqa: E402

KEY = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}
RETRY = "--retry 5 --retry-delay 3 --retry-all-errors --connect-timeout 10"
ALLOWED_TOP = ("ar.py", "worker/", "adapters/", "common/", "deploy/install-worker.sh", "deploy/requirements-worker.txt")


def mask(code: str) -> str:
    return "enr_…" + code[-4:]


def bearer(t: str) -> dict:
    return {"Authorization": "Bearer " + t}


def test_package() -> None:
    a, b = install_pkg.build(ROOT), install_pkg.build(ROOT)
    assert a["data"] == b["data"] and a["sha256"] == hashlib.sha256(a["data"]).hexdigest()
    names = tarfile.open(fileobj=io.BytesIO(a["data"]), mode="r:gz").getnames()
    assert names == a["files"] and all(n == t or n.startswith(t) for n in names for t in [next(
        (x for x in ALLOWED_TOP if n == x or n.startswith(x)), "")]), names
    assert not [n for n in names if n.startswith(("server", "tests")) or "__pycache__" in n], names
    for must in ("ar.py", "worker/main.py", "worker/upgrade.py", "adapters/claude_code.py", "common/config.py",
                 "deploy/install-worker.sh", "deploy/requirements-worker.txt"):
        assert must in names, must
    m = {i.name: i for i in tarfile.open(fileobj=io.BytesIO(a["data"]), mode="r:gz").getmembers()}
    assert m["deploy/install-worker.sh"].mode == 0o755 and m["worker/main.py"].mode == 0o644
    assert all(i.mtime == 0 and i.uid == 0 for i in m.values())
    print(f"package: {len(names)} files, only ar.py / worker / adapters / common / install-worker.sh / "
          f"requirements-worker.txt (no server, no tests), {len(a['data'])} bytes, same bytes every build, "
          f"build {a['build']}")


def test_endpoints() -> None:
    with TestClient(appmod.app) as c:
        pkg = appmod.worker_package()

        def code(ttl=300):
            return c.post("/v1/enroll", headers=KEY, json={"ttl_seconds": ttl}).json()["code"]

        def get(tok=None):
            return c.get("/install/worker.tar.gz", headers=bearer(tok) if tok else {})

        assert get().status_code == 401 and get("enr_nope").status_code == 401 and get("wkt_nope").status_code == 401
        k = code()
        r = get(k)
        assert r.status_code == 200 and r.content == pkg["data"], r.status_code
        assert r.headers["x-package-sha256"] == hashlib.sha256(r.content).hexdigest() == pkg["sha256"]
        assert get(k).status_code == 200  # downloading does not spend the code
        body = {"code": k, "name": "w1", "host": "h1"}
        with patch.object(appmod, "assign_wnum", side_effect=appmod.HTTPException(503)):
            assert c.post("/w/enroll", json=body).status_code == 503
        assert get(k).status_code == 200  # token issuance rolled back, including code consumption
        tok = c.post("/w/enroll", json=body).json()["worker_token"]
        assert c.post("/w/enroll", json=body).json()["error_code"] == "ENROLL_CODE_USED"
        assert get(k).status_code == 401, "a spent code must not download"
        assert get(tok).status_code == 200
        reg = c.post("/w/register", headers=bearer(tok), json={"name": "w1", "host": "h1", "adapters": []}).json()
        assert reg["package"] == {"build": pkg["build"], "sha256": pkg["sha256"], "size": len(pkg["data"]),
                                  "unpacked_size": pkg["unpacked_size"]}
        hb = c.post("/w/heartbeat", headers=bearer(tok), json={"worker_id": "h1:w1"}).json()
        assert hb["package"]["sha256"] == pkg["sha256"]
        c.post("/v1/workers/h1:w1/revoke", headers=KEY)
        assert get(tok).status_code == 401, "a revoked token must not download"
        old = code(1)
        time.sleep(1.2)
        assert get(old).status_code == 401, "an expired code must not download"
        assert c.get("/install/other").status_code == 404 and c.get("/install/").status_code == 404
        print(f"tarball: no auth / unknown code / unknown token -> 401; code {mask(k)} -> 200 twice (not spent), "
              "sha256 header = body; after enrolling: code -> 401, worker token -> 200; revoked token -> 401; "
              "expired code -> 401; register + heartbeat replies carry {build, sha256}; only two paths under /install/")

        s = c.get("/install/worker.sh", headers={"host": "agents.roan.example.com", "x-forwarded-proto": "https"})
        assert f"curl -fsSL {RETRY} " in s.text
        assert f"curl -fsS {RETRY} -o" in s.text
        assert s.status_code == 200 and "github" not in s.text.lower()
        assert "SERVER='https://agents.roan.example.com'" in s.text and f"SHA256='{pkg['sha256']}'" in s.text
        assert c.get("/install/worker.sh", headers={"host": "evil.example"}).status_code == 400  # no https, not local
        assert c.get("/install/worker.sh", headers={"host": "bad host;rm"}).status_code == 400
        local = c.get("/install/worker.sh", headers={"host": "127.0.0.1:8799"}).text
        assert "SERVER='http://127.0.0.1:8799'" in local
        p = subprocess.run(["bash", "-n"], input=s.text, text=True, capture_output=True)
        assert p.returncode == 0, p.stderr
        print("worker.sh: no github; https://<host> behind the tunnel (X-Forwarded-Proto), plain http only for "
              "loopback, other hosts / odd Host header -> 400; bash -n ok")


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_worker_sh_end_to_end() -> None:
    port = free_port()
    env_file = TMP / "server.env"
    env_file.write_text(f"AGENT_RUNTIME_API_KEY=throwaway-nogit-key\nAGENT_RUNTIME_WORKER_TOKEN=throwaway-nogit-wt\n"
                        f"AGENT_RUNTIME_PORT={port}\nAGENT_RUNTIME_DB={TMP / 'e2e.db'}\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_RUNTIME_")}
    env["AGENT_RUNTIME_ENV_FILE"] = str(env_file)
    srv = subprocess.Popen([sys.executable, str(ROOT / "ar.py"), "server"], env=env, cwd=TMP,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        import httpx
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                if httpx.get(base + "/healthz", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        api = httpx.Client(base_url=base, headers={"Authorization": "Bearer throwaway-nogit-key"})
        script = httpx.get(base + "/install/worker.sh").text
        k = api.post("/v1/enroll", json={}).json()["code"]
        home = TMP / "home"
        home.mkdir()

        def run(text, *args):
            return subprocess.run(["bash", "-s", "--", *args], input=text, text=True, capture_output=True,
                                  env={"HOME": str(home), "PATH": os.environ["PATH"]}, timeout=60)
        d = home / "agent-runtime-worker"
        p = run(script, "--enroll", k, "--download-only")
        assert p.returncode == 0, p.stderr
        assert k not in p.stdout + p.stderr
        pkg = appmod.install_pkg.build(ROOT)
        assert (d / ".package").read_text().split() == [pkg["build"], pkg["sha256"]]
        for part in ("ar.py", "worker/main.py", "adapters/codex.py", "common/version.py", "deploy/install-worker.sh"):
            assert (d / part).is_file(), part
        assert not (d / "server").exists() and not (d / "tests").exists()
        assert os.access(d / "deploy/install-worker.sh", os.X_OK)
        bad = script.replace(pkg["sha256"], "0" * 64)
        d2 = home / "second"
        p = run(bad, "--enroll", k, "--download-only", "--dir", str(d2))
        assert p.returncode != 0 and "sha256 mismatch" in p.stderr and not (d2 / "ar.py").exists(), p.stderr
        # Simulate a failed dependency download without installing anything or starting a service.
        fake = d / ".venv/bin/python"
        fake.parent.mkdir(parents=True)
        fake.write_text("#!/bin/sh\nexit 42\n")
        fake.chmod(0o755)
        p = run(script, "--enroll", k, "--name", "retry", "--python", sys.executable)
        assert p.returncode == 42, p.stderr
        body = {"code": k, "name": "retry", "host": "test"}
        assert api.post("/w/enroll", json=body).status_code == 200
        assert api.post("/w/enroll", json=body).status_code == 403
        p = run(script, "--enroll", "enr_" + "x" * 40, "--download-only", "--dir", str(home / "third"))
        assert p.returncode != 0 and "expired or already used" in p.stderr, p.stderr
        (home / "gitdir" / ".git").mkdir(parents=True)
        p = run(script, "--enroll", k, "--download-only", "--dir", str(home / "gitdir"))
        assert p.returncode != 0 and "git checkout" in p.stderr
        p = run(script, "--download-only")
        assert p.returncode != 0 and "--enroll CODE is required" in p.stderr
        print(f"worker.sh end to end (server on :{port}): code {mask(k)} via stdin, sha256 ok, unpacked "
              "ar.py/worker/adapters/common/deploy + .package, no server/tests, code not in the output; a wrong "
              "sha256 installs nothing; unknown code -> 'expired or already used'; a git checkout dir is refused; "
              "no --enroll -> usage error")
    finally:
        srv.terminate()
        srv.wait(10)


def test_tunnel_retry() -> None:
    pkg = install_pkg.build(ROOT)
    attempts = []

    class Tunnel(BaseHTTPRequestHandler):
        def do_GET(self):
            attempts.append(self.path)
            if self.path == "/install/worker.tar.gz":
                assert self.headers.get("Authorization") == "Bearer enr_test"
            if attempts.count(self.path) == 1:
                self.send_error(530)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(script if self.path == "/install/worker.sh" else pkg["data"])

    with HTTPServer(("127.0.0.1", 0), Tunnel) as server, tempfile.TemporaryDirectory() as home:
        base = f"http://127.0.0.1:{server.server_port}"
        script = install_pkg.bootstrap_script(base, pkg).encode()
        command = (f"{install_pkg.INSTALL_CURL} '{base}/install/worker.sh' | "
                   "bash -s -- --enroll 'enr_test' --download-only")
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            p = subprocess.run(["bash", "-o", "pipefail", "-c", command],
                               text=True, capture_output=True, timeout=30,
                               env={"HOME": home, "PATH": os.environ["PATH"]})
            assert p.returncode == 0, p.stderr
            assert attempts == ["/install/worker.sh"] * 2 + ["/install/worker.tar.gz"] * 2
        finally:
            server.shutdown()
            thread.join()


def test_upgrade() -> None:
    pkg = install_pkg.build(ROOT)
    meta = {"build": pkg["build"], "sha256": pkg["sha256"]}
    d = TMP / "inst"
    (d / "worker").mkdir(parents=True)
    (d / "worker" / "main.py").write_text("old")
    (d / "worker" / "stale.py").write_text("gone after upgrade")
    (d / "deploy").mkdir()
    (d / "deploy/requirements-worker.txt").write_bytes((ROOT / "deploy/requirements-worker.txt").read_bytes())
    (d / ".venv").mkdir()
    (d / ".venv" / "keep").write_text("venv untouched")
    assert upgrade.wanted(meta, enabled=False, install_dir=d) is None
    assert upgrade.wanted(meta, enabled=True, install_dir=d) == meta  # no .package yet
    try:
        upgrade.apply(pkg["data"], {**meta, "sha256": "0" * 64}, install_dir=d, pip=False)
        raise AssertionError("wrong sha256 accepted")
    except ValueError:
        pass
    assert (d / "worker" / "main.py").read_text() == "old"
    upgrade.apply(pkg["data"], meta, install_dir=d, pip=False)
    assert (d / "worker" / "main.py").read_bytes() == (ROOT / "worker" / "main.py").read_bytes()
    assert not (d / "worker" / "stale.py").exists() and (d / ".venv" / "keep").exists()
    assert upgrade.installed(d) == meta and upgrade.wanted(meta, enabled=True, install_dir=d) is None
    assert not list(d.glob(".upgrade-*")) and not list(d.glob(".old-*"))
    # odd entries
    for name in ("../evil.py", "/abs.py", "server/app.py"):
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w:gz") as t:
            info = tarfile.TarInfo(name)
            info.size = 1
            t.addfile(info, io.BytesIO(b"x"))
        data = raw.getvalue()
        try:
            upgrade.apply(data, {"build": "x", "sha256": hashlib.sha256(data).hexdigest()}, install_dir=d, pip=False)
            raise AssertionError(f"accepted {name}")
        except ValueError:
            pass
    assert upgrade.installed(d) == meta
    g = TMP / "gitco"
    (g / ".git").mkdir(parents=True)
    assert upgrade.wanted(meta, enabled=True, install_dir=g) is None
    try:
        upgrade.apply(pkg["data"], meta, install_dir=g, pip=False)
        raise AssertionError("git checkout upgraded")
    except ValueError:
        pass
    print("upgrade: off unless AGENT_RUNTIME_AUTO_UPGRADE=1; same sha256 -> nothing; wrong sha256 changes "
          "nothing; code swapped in (old files gone, .venv kept), .package recorded, no staging left; "
          "../, absolute and non-worker entries refused; git checkouts never upgraded")


def test_admin_command() -> None:
    html = TestClient(appmod.app).get("/admin").text
    assert "__INSTALL_CURL__" not in html
    docs = [ROOT.parent / "docs/INSTALL.md", *(ROOT.parent / "docs").rglob("*.md")]
    for source in [html, *(p.read_text() for p in docs)]:
        for line in source.splitlines():
            if "/install/" in line and "curl " in line:
                assert f"curl -fsSL {RETRY} " in line, line
    # The executor help links to GitHub. The enrollment command must still use this server only.
    enroll = html[html.index('$("#enrollInfo").addEventListener("submit"'):html.index("async function copyText(")]
    assert "github.com" not in enroll and "git clone" not in enroll
    assert f'curl -fsSL {RETRY} " + sh(location.origin + "/install/worker.sh") + " | bash -s -- --enroll " + sh(r.code)' in enroll
    # INSTALL-OK: 「有效至 HH:MM」; the page shows the whole command (code unmasked) and 复制 copies all of it
    assert '仅限一次 · 有效至 ${fmtShort(' in enroll and '" 前"' not in enroll
    assert f'$("#enrollCmd").textContent =\n        "curl -fsSL {RETRY} "' in html and "sh(r.code)" in html
    assert 'copyText($("#enrollCmd"), $("#enrollCopy"))' in html  # one copy routine, also for client keys
    assert "return copyValue(box.textContent, box, btn, live)" in html and "writeText(text)" in html
    # executor block: title = name only; 使用方式 leads the line under it
    assert 'el("div", { class: "top" }, el("b", {}, adapterName(u.adapter))),' in html
    assert 'const bits = [el("span", { class: "exm" }, u.exec_label || "CLI")];' in html
    print(f"/admin: 生成安装命令 = curl -fsSL {RETRY} '<this server>/install/worker.sh' | bash -s -- --enroll '<code>'; "
          "no github.com / git clone; 一次有效，用过即失效")


if __name__ == "__main__":
    test_package()
    test_endpoints()
    test_worker_sh_end_to_end()
    test_tunnel_retry()
    test_upgrade()
    test_admin_command()
    print("AR-INSTALL-NOGIT test: ok")
