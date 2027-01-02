"""self-service connect. /admin makes a one-time code (ecc_..., sha256 only, 15 minutes); on the target
machine `curl <instance>/install/connect.sh | bash -s -- --code ecc_...` trades it for that caller's client key
and writes the client's configuration (Claude desktop, Codex, Claude Code, ar.py).

  .venv/bin/python tests/test_case_5_connect.py

Part A in-process (FastAPI TestClient). Part B starts this server on a free local port (throwaway DB) and runs
the real connect.sh with a temporary HOME; no real client configuration on this machine is touched.
"""
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
try:
    import tomllib
except ImportError:  # Python 3.10, pytest dependency
    import tomli as tomllib
from pathlib import Path
from page_source import chinese
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from common import config  # noqa: E402
from server import app as appmod  # noqa: E402

from page_source import chinese  # noqa: E402
from test_case_1_sessions import KEY as ADMIN, std_server  # noqa: E402, F401
LOCAL = {"Host": "127.0.0.1:8787"}   # public_base: plain http is only for local addresses


VERIFY = "接好后新开一个对话，直接说要做的事。还没有项目时，说『用算力池新建一个项目，名称是……』。"   # connect.sh's closing line


def bearer(t: str) -> dict:
    return {"Authorization": "Bearer " + t}


def test_connect_api(std_server):
    with TestClient(appmod.app) as c:
        def code_of(r):
            return r.status_code, r.json().get("error_code") if r.status_code >= 400 else None

        def make(**body):
            r = c.post("/v1/connect", headers=ADMIN | LOCAL, json=body)
            assert r.status_code == 201, r.text
            return r.json()

        claim = lambda code, **params: c.post("/v1/connect/claim", headers=LOCAL, json={"code": code}, params=params)  # noqa: E731

        # ---- options and the code
        o = c.get("/v1/connect/options", headers=ADMIN | {"Host": "agents.example-public.test"}).json()
        assert o["instance"] == "agents" and o["ttl_seconds"] == 900
        assert [x["id"] for x in o["client_types"]] == ["claude_desktop", "codex", "claude_code", "orca", "gemini", "cursor", "ar", "rest"]
        assert [x["id"] for x in o["client_types"] if not x["command"]] == ["rest"]
        assert c.get("/v1/connect/options", headers=ADMIN | LOCAL).json()["instance"] == "scheduler"   # an IP: no label
        a = make(name="甲", kind="submitter", client_type="claude_desktop", instance="agents")
        code = a["code"]
        assert code.startswith("ecc_") and len(code) > 40 and a["id"].startswith("cc_") and a["ttl_seconds"] == 900
        curl = "curl -fsSL --retry 5 --retry-delay 3 --retry-all-errors --connect-timeout 10"
        assert a["command"] == f"{curl} 'http://127.0.0.1:8787/install/connect.sh' | bash -s -- --code '{code}'"
        row = appmod.db.one("SELECT * FROM connect_codes WHERE id=?", a["id"])
        assert row["code_hash"] == hashlib.sha256(code.encode()).hexdigest() and code not in json.dumps(row)
        assert make(name="乙", client_type="ar")["instance"] == "scheduler"                 # default instance name
        for body, err in (({"name": "x", "client_type": "rest"}, "BAD_CLIENT_TYPE"),
                          ({"name": "x", "client_type": "telnet"}, "BAD_CLIENT_TYPE"),
                          ({"name": "x", "client_type": "ar", "instance": "a b"}, "BAD_INSTANCE"),
                          ({"name": "有 空格", "kind": "session", "client_type": "ar"}, "BAD_NAME"),
                          ({"name": "x", "kind": "boss", "client_type": "ar"}, "BAD_KIND")):
            assert code_of(c.post("/v1/connect", headers=ADMIN | LOCAL, json=body)) == (400, err), body
        r = c.post("/v1/connect", headers=ADMIN | {"Host": "elsewhere.example.test"}, json={"name": "x", "client_type": "ar"})
        assert code_of(r) == (400, "HTTPS_ONLY")     # the command carries the code: never over plain http
        print("connect code: ecc_ code + one command; sha256 only in the DB; instance name defaults to the host's "
              "first label; bad client type / instance / name 400; plain http refused")

        # ---- only an admin makes codes; the claim needs nothing but the code
        k = c.post("/v1/clients", headers=ADMIN, json={"name": "普通", "kind": "submitter"}).json()["key"]
        assert code_of(c.post("/v1/connect", headers=bearer(k) | LOCAL, json={"name": "x", "client_type": "ar"})) == (403, "ADMIN_ONLY")
        assert code_of(c.get("/v1/connect/options", headers=bearer(k))) == (403, "ADMIN_ONLY")
        assert code_of(c.get(f"/v1/connect/{a['id']}", headers=bearer(k))) == (403, "ADMIN_ONLY")
        assert code_of(c.post("/v1/connect", headers=LOCAL, json={"name": "x", "client_type": "ar"})) == (401, "UNAUTHORIZED")

        # ---- check=1 looks without spending; the claim spends
        state = lambda cid: c.get(f"/v1/connect/{cid}", headers=ADMIN).json()  # noqa: E731
        assert state(a["id"])["state"] == "waiting" and state(a["id"])["client"] is None
        chk = claim(code, check=1)
        assert chk.status_code == 200 and "key" not in chk.json() and chk.json()["client_type"] == "claude_desktop"
        text = claim(code, check=1, format="sh").text
        assert "AR_KEY=\n" in text and "AR_CLIENT_TYPE=claude_desktop\n" in text and "AR_INSTANCE=agents\n" in text
        assert state(a["id"])["state"] == "waiting" and appmod.db.one("SELECT COUNT(*) n FROM client_keys WHERE connect_id=?", a["id"])["n"] == 0
        with patch.object(appmod, "issue_client_key", side_effect=appmod.HTTPException(503)):
            assert claim(code).status_code == 503
        assert state(a["id"])["state"] == "waiting"
        r = claim(code)
        out = r.json()
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        key = out["key"]
        assert key.startswith("ark_c_") and (out["client_type"], out["instance"], out["kind"], out["server_url"]) == \
            ("claude_desktop", "agents", "submitter", "http://127.0.0.1:8787")
        krow = appmod.db.one("SELECT * FROM client_keys WHERE id=?", out["client_id"])
        assert krow["key_hash"] == hashlib.sha256(key.encode()).hexdigest() and key not in json.dumps(krow)
        assert (krow["name"], krow["kind"], krow["client"], krow["app"], krow["client_type"], krow["connect_id"]) == \
            ("甲", "submitter", "desktop", "Claude 桌面", "claude_desktop", a["id"])
        # until that key has made a call, the same code may be traded again: the same client row gets a
        # new key and the earlier one stops working
        assert claim(code, check=1).status_code == 200
        r2 = claim(code)
        assert r2.status_code == 200 and r2.json()["client_id"] == out["client_id"] and r2.json()["key"] != key
        assert c.get("/v1/me", headers=bearer(key)).status_code == 401          # the earlier key is dead
        assert appmod.db.one("SELECT COUNT(*) n FROM client_keys WHERE connect_id=?", a["id"])["n"] == 1
        assert appmod.db.one("SELECT last_used_at FROM client_keys WHERE id=?", out["client_id"])["last_used_at"] is None
        key = r2.json()["key"]
        text = claim(code, format="sh").text                                    # and again, as the script asks
        assert "AR_NAME=甲\n" in text and "AR_CLIENT_LABEL=Claude 桌面\n" in text
        key = next(ln.split("=", 1)[1] for ln in text.splitlines() if ln.startswith("AR_KEY="))
        krow = appmod.db.one("SELECT * FROM client_keys WHERE id=?", out["client_id"])
        assert krow["key_hash"] == hashlib.sha256(key.encode()).hexdigest()
        assert code_of(claim("ecc_" + "x" * 43)) == (401, "CONNECT_CODE_INVALID")
        assert code_of(claim("")) == (401, "CONNECT_CODE_INVALID")
        # expired
        e = make(name="迟到", client_type="codex")
        appmod.db.run("UPDATE connect_codes SET expires_at=? WHERE id=?", appmod.now(-1), e["id"])
        assert code_of(claim(e["code"])) == (401, "CONNECT_CODE_EXPIRED")
        assert code_of(claim(e["code"], check=1)) == (401, "CONNECT_CODE_EXPIRED")
        assert state(e["id"])["state"] == "expired"
        assert appmod.db.one("SELECT COUNT(*) n FROM client_keys WHERE connect_id=?", e["id"])["n"] == 0
        print("claim: check=1 does not spend the code and gives no key; the claim issues a client key (sha256 stored, "
              "client / app from the client type); used 401, unknown 401, expired 401")

        # ---- 未连通 -> 已连通 on the key's first call
        s = state(a["id"])
        assert s["state"] == "claimed" and s["client"]["state"] == "waiting" and s["client"]["state_label"] == "未连通"
        listed = {x["id"]: x for x in c.get("/v1/clients", headers=ADMIN).json()["clients"]}
        assert listed[out["client_id"]]["client_type_label"] == "Claude 桌面" and listed[out["client_id"]]["state"] == "waiting"
        me = c.get("/v1/me", headers=bearer(key)).json()
        assert (me["name"], me["via"], me["client"], me["app"]) == ("甲", "client", "desktop", "Claude 桌面")
        s = state(a["id"])
        assert s["state"] == "connected" and s["client"]["state_label"] == "已连通" and s["client"]["last_used_at"]
        t = c.post("/v1/tasks", headers=bearer(key), json={"prompt": "hello"}).json()
        assert (t["submitter"], t["client"], t["client_app"]) == ("甲", "desktop", "Claude 桌面")
        c.post(f"/v1/clients/{out['client_id']}/revoke", headers=ADMIN)
        assert state(a["id"])["state"] == "revoked" and c.get("/v1/me", headers=bearer(key)).status_code == 401
        assert code_of(c.get("/v1/connect/cc_nope", headers=ADMIN)) == (404, "NOT_FOUND")
        # once the key has connected (here: also revoked later) the code is spent for good
        assert code_of(claim(code)) == (401, "CONNECT_CODE_USED") and code_of(claim(code, check=1)) == (401, "CONNECT_CODE_USED")
        u = make(name="用过", client_type="ar")
        ku = claim(u["code"]).json()
        assert c.get("/v1/me", headers=bearer(ku["key"])).status_code == 200          # connected
        assert code_of(claim(u["code"])) == (401, "CONNECT_CODE_USED")
        assert code_of(claim(u["code"], check=1)) == (401, "CONNECT_CODE_USED")
        assert c.get("/v1/me", headers=bearer(ku["key"])).status_code == 200          # and its key is untouched
        r = make(name="吊销过", client_type="ar")
        kr = claim(r["code"]).json()
        c.post(f"/v1/clients/{kr['client_id']}/revoke", headers=ADMIN)
        assert code_of(claim(r["code"])) == (401, "CONNECT_CODE_USED")                # a revoked key is not brought back
        x = make(name="过期重跑", client_type="ar")
        claim(x["code"])
        appmod.db.run("UPDATE connect_codes SET expires_at=? WHERE id=?", appmod.now(-1), x["id"])
        assert code_of(claim(x["code"])) == (401, "CONNECT_CODE_USED")                # only within the 15 minutes
        print("state: waiting -> claimed (未连通) -> connected (已连通) on the key's first call -> revoked; "
              "a traded code works again until its key has connected (same row, new key), then 401 CONNECT_CODE_USED")

        # ---- adding the same caller again voids what was made before and never connected
        o1 = make(name="重来", kind="submitter", client_type="ar")                  # never run
        o2 = make(name="重来", kind="submitter", client_type="codex")               # run, key never used
        assert o2["superseded"] == 1 and state(o1["id"])["state"] == "void"
        k2 = claim(o2["code"]).json()
        other = make(name="别人", client_type="ar")
        o3 = make(name="重来", kind="submitter", client_type="ar")
        assert o3["superseded"] == 1 and other["superseded"] == 0 and make(name="新人", client_type="ar")["superseded"] == 0
        for old in (o1, o2):
            assert code_of(claim(old["code"])) == (401, "CONNECT_CODE_VOID") and code_of(claim(old["code"], check=1)) == (401, "CONNECT_CODE_VOID")
        assert state(o2["id"])["state"] == "void" and c.get("/v1/me", headers=bearer(k2["key"])).status_code == 401
        assert state(other["id"])["state"] == "waiting" and state(o3["id"])["state"] == "waiting"
        k3 = claim(o3["code"]).json()
        assert c.get("/v1/me", headers=bearer(k3["key"])).json()["name"] == "重来"   # connected
        o4 = make(name="重来", kind="submitter", client_type="ar")                  # a connected key is left alone
        assert o4["superseded"] == 0 and c.get("/v1/me", headers=bearer(k3["key"])).status_code == 200
        rows = [x for x in c.get("/v1/clients", headers=ADMIN).json()["clients"] if x["name"] == "重来"]
        assert sorted(x["state"] for x in rows) == ["connected", "revoked"]
        print("same caller added again: earlier commands that never connected are void (401 CONNECT_CODE_VOID), a key "
              "they left unused is revoked; a connected key and other callers are untouched")

        # ---- the script is public, carries this instance's address and no secret
        r = c.get("/install/connect.sh", headers=LOCAL)
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/x-shellscript")
        examples = [line for line in r.text.splitlines() if "<instance>/install/connect.sh" in line]
        assert len(examples) == 3 and all(curl + " " in line for line in examples)
        assert [line.split("bash -s -- ")[1].split()[0] for line in examples] == ["--code", "--client", "--clients"]
        # Usage is assembled from the selected language at runtime.
        for args, prefix, host in (([], "用法：", "实例"), (["--lang", "en"], "Usage: ", "server")):
            usage = subprocess.run(["bash", "-s", "--", *args, "--unknown"], input=r.text,
                                   text=True, capture_output=True, timeout=30)
            assert usage.returncode == 1
            assert f"{prefix}{curl} '<{host}>/install/connect.sh' | bash -s -- --code 'ecc_...'" in usage.stderr
        assert 'SERVER="http://127.0.0.1:8787"' in r.text and "__AR_SERVER_URL__" not in r.text
        # The installer includes a key format validator, but never embeds a usable key.
        assert not re.search(r"ark_c_[A-Za-z0-9_-]{20,}", r.text)
        assert all(secret not in r.text for secret in (config.get("AGENT_RUNTIME_API_KEY"), k3["key"], o4["code"]))
        assert "set -x" not in r.text
        r = c.get("/install/connect.sh", headers={"Host": "agents.example-public.test", "X-Forwarded-Proto": "https"})
        assert 'SERVER="https://agents.example-public.test"' in r.text

        # ---- /admin
        html = chinese(c.get("/admin").text)
        for needle in ('id="cAdd"', 'id="cType"', 'id="cInst"', 'readPage("/v1/connect/options")', 'api("/v1/connect"',
                       'id="cCmdBox"', 'id="cCmd"', 'id="cCmdCopy"', '"等待连接"', '`${c.name} 已连通`', "k.state_label",
                       '>成员与接入</span></button>', 'id="navMembers" type="button" data-v="members"',   # UI-MENU: an item of the left menu '<button id="addClient" type="button">添加接入方</button>',
                       'body.member #addClient', '$("#cName").focus()', "原接入命令已失效", "!c.superseded",
                       "仅在目标电脑上运行命令，避免接入码被误用。",
                       "k.client_type_label", 'api("/v1/connect/" + encodeURIComponent('):
            assert needle in html, needle
        print("/install/connect.sh public with the instance address, no secret; /admin 添加接入方 elements present")


# ---------------------------------------------------------------- part B: the real script, temporary HOME

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_connect_script(tmp_path):
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    key = "std5-admin-key-for-this-test-only"
    env = os.environ | {"AGENT_RUNTIME_DB": str(tmp_path / "live.db"), "AGENT_RUNTIME_API_KEY": key,
                        "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.app:app", "--host", "127.0.0.1", "--port", str(port),
                            "--log-level", "warning"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        api = httpx.Client(base_url=base, headers={"Authorization": "Bearer " + key}, timeout=10, trust_env=False)
        for _ in range(100):
            try:
                if api.get("/healthz").status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        else:
            raise AssertionError("server did not start")
        script = tmp_path / "connect.sh"
        script.write_text(httpx.get(base + "/install/connect.sh", trust_env=False).text)

        # tools the script may use, and nothing else: no node, no npx, no claude, no codex unless added below
        bare = tmp_path / "bin-bare"
        bare.mkdir()
        for tool in ("bash", "curl", "sed", "head", "awk", "date", "cp", "chmod", "mkdir", "mv", "dirname", "uname",
                     "grep", "cat", "rm", "env"):
            (bare / tool).symlink_to(shutil.which(tool))
        node = shutil.which("node") or next((p for p in ("/usr/lib/chatgpt/resources/node", "/usr/local/bin/node")
                                             if Path(p).exists()), None)
        withnode = tmp_path / "bin-node"
        if node:
            shutil.copytree(bare, withnode, symlinks=True)
            # a supported version (>= 18) for the probe, so connect.sh uses it and installs nothing
            (withnode / "node").write_text(f'#!/bin/sh\nif [ "$1" = --version ]; then echo v20.11.1; exit 0; fi\nexec "{node}" "$@"\n')
            (withnode / "node").chmod(0o755)
            (withnode / "npx").write_text("#!/bin/sh\nexit 0\n")   # only its presence is checked
            (withnode / "npx").chmod(0o755)
        withclaude = tmp_path / "bin-claude"
        shutil.copytree(bare, withclaude, symlinks=True)
        (withclaude / "claude").write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/claude-calls.txt"\necho "added with header $*"\n')
        (withclaude / "claude").chmod(0o755)

        def new_code(**body) -> dict:
            r = api.post("/v1/connect", json=body)
            assert r.status_code == 201, r.text
            return r.json()

        def run(home: Path, bindir: Path, code: str) -> subprocess.CompletedProcess:
            e = {"HOME": str(home), "PATH": str(bindir), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
                 "ROAN_TTY": str(tmp_path / "no-tty"), "ROAN_NODE_DIST_URL": (tmp_path / "no-download").as_uri()}   # never fetch a real Node.js here
            return subprocess.run([str(bindir / "bash"), str(script), "--code", code], env=e, capture_output=True,
                                  text=True, timeout=60)

        def quiet(p: subprocess.CompletedProcess) -> str:
            out = p.stdout + p.stderr
            assert "ark_c_" not in out and "Bearer" not in out, out      # the key is never printed
            return out

        def who(k: str) -> dict:
            return httpx.get(base + "/v1/me", headers={"Authorization": "Bearer " + k}, trust_env=False).json()

        def keys_of(connect_id: str) -> int:
            return sum(1 for x in api.get("/v1/clients").json()["clients"] if x["connect_id"] == connect_id)

        # ---- ar.py: client.env (600), backup, replaced not appended, used code changes nothing
        home = tmp_path / "home-ar"
        f = home / ".config/agent-runtime/client.env"
        f.parent.mkdir(parents=True)
        f.write_text("AGENT_RUNTIME_SERVER_URL=http://old.invalid\nAGENT_RUNTIME_CLIENT_KEY=old-key\n")
        c1 = new_code(name="脚本甲", kind="submitter", client_type="ar")
        p = run(home, bare, c1["code"])
        out = quiet(p)
        assert p.returncode == 0, out
        vals = config.parse_env_file(f)
        assert set(vals) == {"AGENT_RUNTIME_SERVER_URL", "AGENT_RUNTIME_CLIENT_KEY"} and vals["AGENT_RUNTIME_SERVER_URL"] == base
        assert (f.stat().st_mode & 0o777) == 0o600 and len(f.read_text().splitlines()) == 2
        baks = sorted(f.parent.glob("client.env.bak-*"))
        assert len(baks) == 1 and "old-key" in baks[0].read_text() and str(baks[0]) in out
        assert who(vals["AGENT_RUNTIME_CLIENT_KEY"])["name"] == "脚本甲"
        assert "已接入：脚本甲（命令行 ar.py）。现在就可以用，例如：ar.py workers" in out.splitlines() and out.strip().splitlines()[-1] == VERIFY
        before = sha(f)                                       # (that `who` was the key's first call: it has connected)
        p = run(home, bare, c1["code"])                       # the same command again: the code is spent
        out = quiet(p)
        assert p.returncode == 1 and "已经用过" in out and "配置没写完" not in out and sha(f) == before
        assert len(list(f.parent.glob("client.env.bak-*"))) == 1 and keys_of(c1["id"]) == 1

        # ---- the configuration could not be written after the code was traded -> the same command again works
        home = tmp_path / "home-retry"
        (home / ".config").mkdir(parents=True)
        (home / ".config/agent-runtime").write_text("in the way")     # mkdir -p of the config directory fails
        cr = new_code(name="重跑甲", kind="submitter", client_type="ar")
        p = run(home, bare, cr["code"])
        out = quiet(p)
        assert p.returncode != 0 and out.strip().splitlines()[-1] == "配置没写完，把同一条命令再跑一遍即可（15 分钟内）。", out
        assert api.get(f"/v1/connect/{cr['id']}").json()["state"] == "claimed" and keys_of(cr["id"]) == 1
        first_hash = [x for x in api.get("/v1/clients").json()["clients"] if x["connect_id"] == cr["id"]][0]["id"]
        (home / ".config/agent-runtime").unlink()
        p = run(home, bare, cr["code"])                       # the very same command
        out = quiet(p)
        assert p.returncode == 0 and any(l.startswith("已接入：重跑甲（命令行 ar.py）。") for l in out.splitlines()), out
        rows = [x for x in api.get("/v1/clients").json()["clients"] if x["name"] == "重跑甲"]
        assert len(rows) == 1 and rows[0]["id"] == first_hash and rows[0]["state"] == "waiting"      # one row, not two
        kk = config.parse_env_file(home / ".config/agent-runtime/client.env")["AGENT_RUNTIME_CLIENT_KEY"]
        p = run(home, bare, cr["code"])                       # and a third time, still before any call: fine too
        assert p.returncode == 0
        k_new = config.parse_env_file(home / ".config/agent-runtime/client.env")["AGENT_RUNTIME_CLIENT_KEY"]
        assert k_new != kk and httpx.get(base + "/v1/me", headers={"Authorization": "Bearer " + kk}, trust_env=False).status_code == 401
        assert who(k_new)["name"] == "重跑甲"                  # the key that is on the machine works; now it has connected
        assert api.get(f"/v1/connect/{cr['id']}").json()["state"] == "connected"
        before = sha(home / ".config/agent-runtime/client.env")
        p = run(home, bare, cr["code"])
        assert p.returncode == 1 and "已经用过" in quiet(p) and sha(home / ".config/agent-runtime/client.env") == before
        assert who(k_new)["name"] == "重跑甲" and len([x for x in api.get("/v1/clients").json()["clients"] if x["name"] == "重跑甲"]) == 1
        # a command made void by a newer one says so
        v1 = new_code(name="作废甲", client_type="ar")
        new_code(name="作废甲", client_type="ar")
        p = run(tmp_path / "home-retry", bare, v1["code"])
        assert p.returncode == 1 and "已作废" in quiet(p)
        print("connect.sh retry: write fails after the code was traded -> 「配置没写完，把同一条命令再跑一遍即可」; the same "
              "command then succeeds (one client row, the earlier key dead); after the key has connected -> 已经用过; "
              "a superseded command -> 已作废")
        home = tmp_path / "home-ar"
        # ar.py itself reads client.env (the process environment still wins)
        probe = "import sys; sys.path.insert(0, sys.argv[1]); import ar; c = ar.client(); print(c.base_url, c.headers['Authorization'])"
        penv = {"HOME": str(home), "PATH": os.environ["PATH"], "AGENT_RUNTIME_ENV_FILE": str(tmp_path / "none.env"),
                "AGENT_RUNTIME_API_KEY": "admin-key"}
        got = subprocess.run([sys.executable, "-c", probe, str(ROOT)], env=penv, capture_output=True, text=True, check=True).stdout.split()
        assert got == [base, "Bearer", vals["AGENT_RUNTIME_CLIENT_KEY"]], got[:1]
        got = subprocess.run([sys.executable, "-c", probe, str(ROOT)], env=penv | {"AGENT_RUNTIME_CLIENT_KEY": "ark_c_env"},
                             capture_output=True, text=True, check=True).stdout.split()
        assert got[-1] == "ark_c_env"
        print("connect.sh ar: client.env (600) with URL + key, old file backed up, a spent code changes nothing, "
              "key not printed; ar.py reads client.env")

        # ---- a session: the start prompt with its name (ar wording for ar, MCP wording otherwise)
        home = tmp_path / "home-session"
        home.mkdir()
        cs = new_code(name="planner", kind="session", client_type="ar")
        out = quiet(run(home, bare, cs["code"]))
        assert "你是会话「planner」" in out and "ar.py inbox planner" in out and "每 3 分钟" in out
        assert not list((home / ".config/agent-runtime").glob("*.bak-*"))          # nothing existed: nothing to back up
        k = config.parse_env_file(home / ".config/agent-runtime/client.env")["AGENT_RUNTIME_CLIENT_KEY"]
        assert (who(k)["kind"], who(k)["name"]) == ("session", "planner")

        # ---- Codex: [mcp_servers.<instance>] with http_headers; the rest of config.toml untouched
        home = tmp_path / "home-codex"
        f = home / ".codex/config.toml"
        f.parent.mkdir(parents=True)
        original = ('model = "gpt-x"\n\n[mcp_servers.other]\ncommand = "other-server"\nargs = ["--flag"]\n\n'
                    '[mcp_servers.agents]\nurl = "https://old.invalid/mcp"\n\n[mcp_servers.agents.http_headers]\n'
                    'Authorization = "Bearer old-key"\n\n[profiles.fast]\nmodel = "gpt-y"\n')
        f.write_text(original)
        c2 = new_code(name="planner2", kind="session", client_type="codex", instance="agents")
        p = run(home, bare, c2["code"])
        out = quiet(p)
        assert p.returncode == 0, out
        t = tomllib.loads(f.read_text())
        assert t["model"] == "gpt-x" and t["profiles"]["fast"]["model"] == "gpt-y"
        assert t["mcp_servers"]["other"] == {"command": "other-server", "args": ["--flag"]}
        srv_cfg = t["mcp_servers"]["agents"]
        assert set(srv_cfg) == {"url", "http_headers"} and srv_cfg["url"] == base + "/mcp"
        k1 = srv_cfg["http_headers"]["Authorization"].removeprefix("Bearer ")
        assert who(k1)["name"] == "planner2" and "old-key" not in f.read_text() and (f.stat().st_mode & 0o777) == 0o600
        baks = sorted(f.parent.glob("config.toml.bak-*"))
        assert len(baks) == 1 and baks[0].read_text() == original
        assert 'check_inbox(target="planner2")' in out and "已接入：planner2（Codex 桌面）。重启 Codex 后生效。" in out.splitlines() and out.strip().splitlines()[-1] == VERIFY
        # again with a new code: still one table for this instance, the others as they were
        c3 = new_code(name="planner2", kind="session", client_type="codex", instance="agents")
        assert run(home, bare, c3["code"]).returncode == 0
        text = f.read_text()
        t = tomllib.loads(text)
        assert text.count("[mcp_servers.agents]") == 1 and text.count("[mcp_servers.other]") == 1
        k2 = t["mcp_servers"]["agents"]["http_headers"]["Authorization"].removeprefix("Bearer ")
        assert k2 != k1 and who(k2)["name"] == "planner2" and t["mcp_servers"]["other"]["command"] == "other-server"
        assert len(list(f.parent.glob("config.toml.bak-*"))) == 2
        # no ~/.codex at all: created
        home2 = tmp_path / "home-codex-new"
        home2.mkdir()
        c4 = new_code(name="丙", client_type="codex")
        assert run(home2, bare, c4["code"]).returncode == 0
        t = tomllib.loads((home2 / ".codex/config.toml").read_text())
        assert list(t["mcp_servers"]) == ["scheduler"] and not list((home2 / ".codex").glob("*.bak-*"))
        codex = shutil.which("codex")
        if codex:   # this machine's codex reads what was written
            got = subprocess.run([codex, "mcp", "get", "agents"], env={"HOME": str(home), "PATH": os.environ["PATH"]},
                                 capture_output=True, text=True, timeout=60).stdout
            assert "streamable_http" in got and "http_headers: Authorization" in got and base + "/mcp" in got, got
        print("connect.sh codex: one [mcp_servers.<instance>] table with url + http_headers, other tables kept, "
              "backup = the original, a second run replaces (no duplicate)"
              + ("; `codex mcp get` reads it" if codex else "; (no codex here: not read back with the CLI)"))

        # ---- Claude desktop: no node / npx -> stop, nothing written, the code is still good
        home = tmp_path / "home-claude"
        claude_config = Path("Library/Application Support" if sys.platform == "darwin" else ".config") / "Claude/claude_desktop_config.json"
        f = home / claude_config
        f.parent.mkdir(parents=True)
        original = json.dumps({"mcpServers": {"other": {"command": "other-server"}}, "globalShortcut": "Ctrl+Space"}, indent=2)
        f.write_text(original)
        c5 = new_code(name="设计甲", client_type="claude_desktop", instance="agents")
        p = run(home, bare, c5["code"])
        out = quiet(p)
        assert p.returncode == 1 and "Node.js 没装上" in out and "nodejs.org" in out and "接入码还没用掉" in out
        assert "Claude 桌面：没有接上——" in out and out.strip().splitlines()[-1] == VERIFY
        assert f.read_text() == original and not list(f.parent.glob("*.bak-*")) and keys_of(c5["id"]) == 0
        assert api.get(f"/v1/connect/{c5['id']}").json()["state"] == "waiting"
        home_empty = tmp_path / "home-claude-none"
        home_empty.mkdir()
        c6 = new_code(name="设计乙", client_type="claude_desktop")
        assert run(home_empty, bare, c6["code"]).returncode == 1 and not (home_empty / claude_config.parent).exists()
        if node:
            cursor = home / ".cursor/mcp.json"
            cursor.parent.mkdir()
            cc = new_code(name="编辑器", client_type="cursor", instance="roan")
            p = run(home, withnode, cc["code"])
            out = quiet(p)
            assert p.returncode == 0, out
            entry = json.loads(cursor.read_text())["mcpServers"]["roan"]
            assert entry["url"] == base + "/mcp"
            assert who(entry["headers"]["Authorization"].removeprefix("Bearer "))["name"] == "编辑器"
            # the same code now works: merged into the existing file
            p = run(home, withnode, c5["code"])
            out = quiet(p)
            assert p.returncode == 0, out
            cfg = json.loads(f.read_text())
            assert cfg["globalShortcut"] == "Ctrl+Space" and cfg["mcpServers"]["other"] == {"command": "other-server"}
            e = cfg["mcpServers"]["agents"]
            assert e["command"] == str(withnode / "npx") and e["env"]["PATH"].startswith(str(withnode) + ":") and e["args"] == ["-y", "mcp-remote", base + "/mcp", "--header",
                                                           "Authorization:${AUTH_HEADER}", "--allow-http"]
            k1 = e["env"]["AUTH_HEADER"].removeprefix("Bearer ")
            assert who(k1)["name"] == "设计甲" and (f.stat().st_mode & 0o777) == 0o600
            baks = sorted(f.parent.glob("claude_desktop_config.json.bak-*"))
            assert len(baks) == 1 and baks[0].read_text() == original
            if sys.platform == "darwin":
                assert "已接入：设计甲（Claude 桌面）。" in out.splitlines()
                assert "Claude 桌面：已接好。现在打开 Claude，新开一个对话" in out.splitlines()
            else:
                assert "已接入：设计甲（Claude 桌面）。重启 Claude 后生效。" in out.splitlines()
            assert out.strip().splitlines()[-1] == VERIFY
            c7 = new_code(name="设计甲", client_type="claude_desktop", instance="agents")
            assert run(home, withnode, c7["code"]).returncode == 0
            cfg = json.loads(f.read_text())
            assert sorted(cfg["mcpServers"]) == ["agents", "other"] and cfg["mcpServers"]["agents"]["env"]["AUTH_HEADER"] != "Bearer " + k1
            # no file yet: created; a broken file: left alone and the code is not spent
            c8 = new_code(name="设计乙", client_type="claude_desktop")
            assert run(home_empty, withnode, c8["code"]).returncode == 0
            assert list(json.loads((home_empty / claude_config).read_text())["mcpServers"]) == ["scheduler"]
            home_bad = tmp_path / "home-claude-bad"
            fb = home_bad / claude_config
            fb.parent.mkdir(parents=True)
            fb.write_text('{"mcpServers": {')
            c9 = new_code(name="设计丙", client_type="claude_desktop")
            p = run(home_bad, withnode, c9["code"])
            assert p.returncode == 1 and "不是合法的 JSON" in quiet(p) and fb.read_text() == '{"mcpServers": {'
            assert keys_of(c9["id"]) == 0 and not list(fb.parent.glob("*.bak-*"))
            print("connect.sh claude_desktop: without node / npx nothing is written and the code is kept; with them "
                  "mcpServers.<instance> is merged (npx mcp-remote + header from env), other entries kept, backup = "
                  "the original, a second run replaces; a broken JSON file is left alone")
        else:
            print("connect.sh claude_desktop: without node / npx nothing is written and the code is kept; "
                  "NOT RUN: the merge itself (no node on this machine)")

        # ---- Claude Code: `claude mcp add --scope user --transport http`, its output is not shown
        home = tmp_path / "home-cc"
        home.mkdir()
        c10 = new_code(name="终端甲", client_type="claude_code", instance="agents")
        p = run(home, bare, c10["code"])
        assert p.returncode == 1 and "没有 claude 命令" in quiet(p) and keys_of(c10["id"]) == 0
        p = run(home, withclaude, c10["code"])
        out = quiet(p)
        assert p.returncode == 0, out
        calls = (home / "claude-calls.txt").read_text().splitlines()
        assert calls[0] == "mcp remove --scope user agents"
        assert calls[1].startswith(f"mcp add --scope user --transport http agents {base}/mcp --header Authorization: Bearer ark_c_")
        assert who(calls[1].rsplit(" ", 1)[1])["name"] == "终端甲" and "已接入：终端甲（Claude Code）。重启 Claude Code 后生效。" in out.splitlines() and out.strip().splitlines()[-1] == VERIFY
        print("connect.sh claude_code: needs the claude command (else the code is kept); mcp remove + mcp add --scope user "
              "--transport http with the header; claude's own output is not shown")

        # ---- bad input: no code, a wrong code, an expired one
        home = tmp_path / "home-bad"
        home.mkdir()
        p = subprocess.run([str(bare / "bash"), str(script)], env={"HOME": str(home), "PATH": str(bare)}, capture_output=True, text=True)
        assert p.returncode == 1 and "缺少接入码" in p.stderr
        p = run(home, bare, "ecc_" + "z" * 43)
        assert p.returncode == 1 and "接入码不对" in p.stderr
        assert not any(home.iterdir())
        print("connect.sh: no code / a wrong code -> explains and exits 1, nothing written")
    finally:
        srv.terminate()
        srv.wait(timeout=10)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
