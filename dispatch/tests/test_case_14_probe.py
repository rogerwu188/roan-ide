"""the executor probe must not take a working machine out.

Real `probe.probe()` runs against stand-in `claude` / `codex` programs that print what the real ones print:
- the probe is the real task's command (built by the adapter: same flags, same sandbox, no model of its
  own) with the task's environment (API key, gateway address);
- a gateway's 400, an unknown model, codex `turn.failed ... status 400`: health=error (never auth / quota);
- really not logged in / invalid api key / 401: auth; really out of quota: quota;
- loose words (oauth, authenticate, quota, exceeded, rate limit, 4012) decide nothing.
Server:
- only quota / auth / missing stop tasks from being sent; error / timeout are shown and block nothing;
- a real task that succeeded after the probe ran outranks the probe; a later probe counts again;
- an API account: subscription quota lines are neither stored nor used to block.

  .venv/bin/python tests/test_case_14_probe.py
"""
import asyncio
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

os.environ["AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS"] = "1"
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp(prefix="ar-std14-"))
BIN = TMP / "bin"
BIN.mkdir()
SEEN = TMP / "seen.json"

FAKE = fr'''#!/usr/bin/env python3
import json, os, sys
sys.stdin.read()
name = os.path.basename(sys.argv[0])
mode = os.environ.get("FAKE_MODE", "ok")
json.dump({{"name": name, "argv": sys.argv[1:], "cwd": os.getcwd(),
           "env": {{k: os.environ.get(k) for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "OPENAI_BASE_URL", "FAKE_MODE")}}}},
          open(os.environ["FAKE_SEEN"], "w"))
J = lambda o: print(json.dumps(o), flush=True)
def claude_err(text, code=1):
    J({{"type": "system", "subtype": "init", "session_id": "s1"}})
    J({{"type": "result", "subtype": "success", "is_error": True, "result": text, "session_id": "s1"}})
    sys.exit(code)
def codex_fail(text, code=1):
    J({{"type": "thread.started", "thread_id": "th1"}})
    J({{"type": "turn.started"}})
    J({{"type": "error", "message": text}})
    J({{"type": "turn.failed", "error": {{"message": text}}}})
    sys.exit(code)
if name == "claude":
    if "--model" in sys.argv:      # this account has no such model (what the old probe ran into)
        claude_err('API Error: 400 {{"error":{{"message":"model not available on this gateway","type":"invalid_request_error"}}}}')
    if mode == "ok":
        J({{"type": "system", "subtype": "init", "session_id": "s1"}})
        J({{"type": "result", "subtype": "success", "is_error": False, "result": "ok", "session_id": "s1"}})
    elif mode == "gateway400":
        claude_err('API Error: 400 {{"type":"error","error":{{"type":"invalid_request_error","message":"upstream gateway rejected the request (request id 4012); oauth authentication header ignored; rate limit policy v2; quota group default"}}}}')
    elif mode == "nomodel":
        claude_err('API Error: 404 {{"type":"error","error":{{"type":"not_found_error","message":"model: claude-x-9 does not exist or exceeded what this token may authenticate for"}}}}')
    elif mode == "notloggedin":
        claude_err("Not logged in · Please run /login")
    elif mode == "badkey":
        claude_err("Invalid API key · Fix external API key")
    elif mode == "quota":
        J({{"type": "rate_limit_event", "rate_limit_info": {{"status": "rejected", "resetsAt": 1797116400}}}})
        claude_err("You've hit your limit · resets 11pm")
    elif mode == "sample":      # {1:d}# as found (I1 MAC1-EXEC-DIAG 20:57Z), the lines that matter, verbatim
        J({{"type": "system", "subtype": "init", "cwd": "/Users/x/agent-runtime", "session_id": "020b6032-88ad-4829-aa67-2056ef586016",
           "model": "claude-haiku-5-5", "permissionMode": "default", "apiKeySource": "none"}})
        J({{"type": "assistant", "message": {{"model": "<synthetic>", "role": "assistant", "content": [
            {{"type": "text", "text": "Failed to authenticate. API Error: 403 This API key has no access to model claude-haiku-5-5"}}]}}}})
        J({{"type": "result", "subtype": "success", "is_error": True, "duration_api_ms": 0, "terminal_reason": "api_error",
           "result": "Failed to authenticate. API Error: 403 This API key has no access to model claude-haiku-5-5",
           "session_id": "020b6032-88ad-4829-aa67-2056ef586016", "total_cost_usd": 0}})
        sys.exit(1)
    elif mode == "crash":
        sys.stderr.write("Segmentation fault\n"); sys.exit(139)
else:
    if "read-only" in sys.argv:    # a flag real tasks never use
        codex_fail("unexpected status 400 Bad Request: sandbox mode not allowed for this account")
    if mode == "ok":
        J({{"type": "thread.started", "thread_id": "th1"}})
        J({{"type": "item.completed", "item": {{"type": "agent_message", "text": "ok"}}}})
        J({{"type": "turn.completed", "usage": {{"input_tokens": 5, "output_tokens": 1}}}})
    elif mode == "gateway400":
        codex_fail('unexpected status 400 Bad Request: {{"detail":"Unsupported parameter: reasoning.summary"}}')
    elif mode == "sample":         # {1:d}# as found (I1 MAC1-EXEC-DIAG 20:57Z), verbatim: a subscription account with quota left
        msg = "{{\"type\":\"error\",\"status\":400,\"error\":{{\"type\":\"invalid_request_error\",\"message\":\"The 'gpt-6.2-sol' model is not supported when using Codex with a ChatGPT account.\",\"code\":\"model_not_found\",\"subreason\":\"model_not_in_accessible_catalog\"}}}}"
        J({{"type": "thread.started", "thread_id": "01a26c0b-10bc-7091-a4e1-498aa9ffe96f"}})
        J({{"type": "item.completed", "item": {{"id": "item_0", "type": "error", "message": "Model metadata for `gpt-6.2-sol` not found. Defaulting to fallback metadata; this can degrade performance and cause issues."}}}})
        J({{"type": "turn.started"}})
        J({{"type": "error", "message": msg}})
        J({{"type": "turn.failed", "error": {{"message": msg}}}})
        sys.stderr.write("Reading additional input from stdin...\n2026-12-12T20:56:33.746325Z ERROR codex_models_manager::cache: failed to load models cache: missing field `base_instructions` at line 145 column 5\n")
        sys.exit(1)
    elif mode == "nonode":         # the script's interpreter is not on PATH
        sys.stderr.write("env: node: No such file or directory\n"); sys.exit(127)
    elif mode == "nomodel":
        codex_fail('unexpected status 404 Not Found: {{"error":{{"message":"The model `gpt-x` does not exist or you do not have access to it.","code":"model_not_found"}}}}')
    elif mode == "notloggedin":
        codex_fail("unexpected status 401 Unauthorized: Missing bearer or basic authentication in header")
    elif mode == "quota":
        codex_fail("You've hit your usage limit. Upgrade to Pro or try again in 3 days 4 hours.")
    elif mode == "crash":
        sys.stderr.write("thread 'main' panicked\n"); sys.exit(101)
'''
for n in ("claude", "codex"):
    f = BIN / n
    f.write_text(FAKE)
    f.chmod(f.stat().st_mode | stat.S_IXUSR)

os.environ.update({"AGENT_RUNTIME_DB": str(TMP / "t.db"), "AGENT_RUNTIME_WORK_ROOT": str(TMP / "work"),
                   "AGENT_RUNTIME_CLAUDE_BIN": str(BIN / "claude"), "AGENT_RUNTIME_CODEX_BIN": str(BIN / "codex"),
                   "AGENT_RUNTIME_PROBE_SECONDS": "0", "FAKE_SEEN": str(SEEN),
                   "ANTHROPIC_BASE_URL": "https://gateway.example.invalid", "ANTHROPIC_API_KEY": "test-key-not-real"})
os.environ.setdefault("AGENT_RUNTIME_API_KEY", "admin-key-for-std14")
os.environ.setdefault("AGENT_RUNTIME_WORKER_TOKEN", "shared-worker-token-for-std14")
(TMP / "work").mkdir()

from fastapi.testclient import TestClient  # noqa: E402

from adapters import ADAPTERS  # noqa: E402
from common import config  # noqa: E402
from server import app as appmod  # noqa: E402
from sources_util import previous_order  # noqa: E402
from worker import probe  # noqa: E402

KEY = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}
J = json.dumps


def run(adapter: str, mode: str) -> dict:
    os.environ["FAKE_MODE"] = mode
    SEEN.unlink(missing_ok=True)
    return asyncio.run(probe.probe(adapter))


def test_same_command() -> None:
    before = os.environ.get("AGENT_RUNTIME_TRUST_MODE")
    try:
        for mode in ("internal", "sandbox"):
            os.environ["AGENT_RUNTIME_TRUST_MODE"] = mode
            same_command(mode == "internal")
    finally:
        os.environ.pop("AGENT_RUNTIME_TRUST_MODE")
        if before is not None:
            os.environ["AGENT_RUNTIME_TRUST_MODE"] = before
    assert probe.command("no_such_adapter") is None


def same_command(full: bool) -> None:
    for name in ("claude_code", "codex"):
        r = run(name, "ok")
        assert r["health"] == "ok", r
        seen = json.loads(SEEN.read_text())
        # the probe left nothing behind (checked before this test builds a task command of its own to compare)
        assert not list((TMP / "work" / ".ar-meta").glob("ar-probe-*")) and not list((TMP / "work").glob("ar-probe-*"))
        task = ADAPTERS[name](None)
        task.trusted = full         # what worker/main.py gives an order of a project with the default setting
        task_cmd = task.command(seen["cwd"], None)[1:]
        for f in (TMP / "work" / ".ar-meta").glob("ar-probe-*"):   # what that call wrote (the task's settings file)
            f.unlink()
        extra = ["--max-turns", "1"] if name == "claude_code" else []
        assert seen["argv"] == task_cmd + extra, (seen["argv"], task_cmd)
        # full access: nothing of a sandbox is asked for. A machine set to the sandbox is checked in it, as before
        assert (("--dangerously-skip-permissions" if name == "claude_code" else "danger-full-access") in seen["argv"]) is full
        assert not full or not {"--settings", "acceptEdits", "workspace-write"} & set(seen["argv"])
        assert not full or not any("sandbox_workspace_write" in a or "permissions." in a for a in seen["argv"])
        assert "--model" not in seen["argv"] and "haiku" not in seen["argv"] and "read-only" not in seen["argv"]
        # the task's environment: the gateway and the key the worker runs with
        assert seen["env"]["ANTHROPIC_BASE_URL"] == "https://gateway.example.invalid" and seen["env"]["ANTHROPIC_API_KEY"]
        assert Path(seen["cwd"]).parent == TMP / "work" and not Path(seen["cwd"]).exists()
    print("probe = the real task's command from the adapter itself (+ --max-turns 1 for claude), no model of its own, "
          f"{'full access' if full else 'sandbox'}; same environment (gateway, key); nothing left behind")


def test_verdicts() -> None:
    want = {("claude_code", "gateway400"): "error", ("claude_code", "nomodel"): "model", ("claude_code", "crash"): "error",
            ("claude_code", "sample"): "model", ("codex", "sample"): "model", ("codex", "nonode"): "missing",
            ("claude_code", "notloggedin"): "auth", ("claude_code", "badkey"): "auth", ("claude_code", "quota"): "quota",
            ("codex", "gateway400"): "error", ("codex", "nomodel"): "model", ("codex", "crash"): "error",
            ("codex", "notloggedin"): "auth", ("codex", "quota"): "quota"}
    got = {}
    for (name, mode), health in want.items():
        r = run(name, mode)
        assert r["health"] == health, (name, mode, r)
        if health == "error":
            assert r["health_reason"], r
        got[(name, mode)] = r
    # the two outputs found on 示例工位: the model, by name; not a login problem, not a broken machine
    assert got[("claude_code", "sample")]["health_reason"] == "模型不可用：claude-haiku-5-5（检查该执行器的模型配置）", got[("claude_code", "sample")]
    assert got[("codex", "sample")]["health_reason"] == "模型不可用：gpt-6.2-sol（检查该执行器的模型配置）", got[("codex", "sample")]
    assert got[("codex", "nomodel")]["health_reason"].startswith("模型不可用：gpt-x"), got[("codex", "nomodel")]
    assert got[("codex", "nonode")]["health_reason"] == "找不到命令 node"
    # how the executor is signed in travels with the result (a gateway is set in this test's environment)
    a = got[("claude_code", "sample")]
    assert a["base_host"] == "https://gateway.example.invalid" and a["account_raw"] == "API（apiKeySource: none）" and a["exec_mode"] == "cli", a
    assert "test-key-not-real" not in json.dumps(list(got.values()), ensure_ascii=False)
    # words alone decide nothing
    c = probe.classify
    for text in ("OAuth token refresh skipped", "failed to authenticate proxy tunnel", "authentication_error placeholder",
                 "quota group default", "context length exceeded", "rate limit policy v2: too many requests, retry",
                 "request id 4012 failed", "took 0.401s", "upgrade to the latest version", "sign in page not rendered",
                 "unexpected status 400 Bad Request", "token has expired? no: clock skew"):
        assert c("codex", [], text, 1)["health"] == "error", text
        assert c("claude_code", [J({"type": "result", "is_error": True, "result": text})], "", 1)["health"] == "error", text
    for text, health in (("Not logged in · Please run /login", "auth"), ("Please log in again", "auth"),
                         ("Invalid API key", "auth"), ("unexpected status 401 Unauthorized", "auth"),
                         ("HTTP 401", "auth"), ("Claude AI usage limit reached|1797116400", "quota"),
                         ("You've hit your limit", "quota"), ("You are out of credits", "quota"),
                         ("insufficient_quota", "quota"), ("You exceeded your current quota", "quota"),
                         ("Credit balance is too low", "quota")):
        assert c("codex", [], text, 1)["health"] == health, text
    print(f"{1:d}# samples verbatim: claude 403 'no access to model claude-haiku-5-5' and codex 400 model_not_found 'gpt-6.2-sol' "
          "-> model（模型不可用：<名>）; env: node: No such file -> missing")
    print("verdicts: gateway 400 / crash -> error; not logged in, invalid api key, "
          "401 -> auth; limit reached, out of credits -> quota; oauth, authenticate, quota, exceeded, rate limit, 4012 "
          "alone -> error")


def check_codex_account(home: Path, a) -> None:
    """Codex through a relay, with an official API key, with a ChatGPT login: from its own files."""
    from server import app as appmod
    conf, auth = home / ".codex" / "config.toml", home / ".codex" / "auth.json"
    chatgpt = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "tokens": {"id_token": "x.y.z", "access_token": "tok-not-real-abcdefghijklmnop"}}
    apikey = {"auth_mode": "apikey", "OPENAI_API_KEY": "sk-not-real-abcdefghijklmnopqrstuvwxyz", "tokens": None}
    hops = '''model = "gpt-6.2-sol"
model_provider = "hops"

[model_providers.hops]
name = "TeamRelay"
base_url = "https://user:pw-not-real@api.relay.example.com/v1?k=not-real"   # everything but the host stays here
env_key = "HOPS_API_KEY"
wire_api = "responses"

[tui]
screen_reader_detection_done = true
'''
    def server_view(r: dict) -> dict:   # what /admin shows for it
        row = {"account_type": None, "account_auto": r.get("account_type"), "base_host": appmod.clean_host(r.get("base_host")),
               "account_raw": r.get("account_raw")}
        return {"account": appmod.account_of(row)[0], "platform": appmod.platform_name(row["base_host"])}

    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "HOPS_API_KEY")}
    try:
        # 1. config.toml points at a relay (示例工位 as found): relay, named by its host; a ChatGPT login left in
        #    auth.json does not change that, since the task's requests go to the provider
        conf.write_text(hops)
        auth.write_text(json.dumps(chatgpt))
        os.environ["HOPS_API_KEY"] = "hk-not-real-abcdefghijklmnopqrstuvwxyz"
        r = a("codex")
        assert r == {"base_host": "https://api.relay.example.com", "account_raw": "API（provider: TeamRelay；Key 已配置）", "exec_mode": "cli"}, r
        assert server_view(r) == {"account": "relay", "platform": "TeamRelay"}, server_view(r)
        os.environ.pop("HOPS_API_KEY")
        assert a("codex")["account_raw"] == "API（provider: TeamRelay；Key 未见）"
        for parse in ("tomllib", "lines"):   # a Python without tomllib reads the same thing line by line
            if parse == "lines":
                import builtins
                real = builtins.__import__
                builtins.__import__ = lambda n, *x, **k: (_ for _ in ()).throw(ImportError(n)) if n == "tomllib" else real(n, *x, **k)
            try:
                c = probe.codex_config(hops)
            finally:
                if parse == "lines":
                    builtins.__import__ = real
            assert c["model_provider"] == "hops" and c["providers"]["hops"]["name"] == "TeamRelay" and \
                c["providers"]["hops"]["base_url"].startswith("https://user:pw-not-real@api.relay.example.com") and \
                c["providers"]["hops"]["env_key"] == "HOPS_API_KEY", (parse, c)
        # the built-in provider sent elsewhere by OPENAI_BASE_URL: also a relay; to the official address: API
        conf.write_text('model = "gpt-6.2-sol"\n')
        os.environ["OPENAI_BASE_URL"] = "https://relay.example.invalid/v1"
        r = a("codex")
        assert r["base_host"] == "https://relay.example.invalid" and server_view(r)["account"] == "relay", r
        os.environ["OPENAI_BASE_URL"] = "https://api.openai.com/v1"
        assert server_view(a("codex"))["account"] == "api"
        os.environ.pop("OPENAI_BASE_URL")
        # 2. an official API key: in auth.json, or only in the environment
        auth.write_text(json.dumps(apikey))
        r = a("codex")
        assert r == {"account_type": "api", "account_raw": "API Key（auth.json）", "exec_mode": "cli"}, r
        assert server_view(r)["account"] == "api"
        auth.unlink()
        assert a("codex") == {}
        os.environ["OPENAI_API_KEY"] = "sk-not-real-abcdefghijklmnopqrstuvwxyz"
        r = a("codex")
        assert r == {"account_type": "api", "account_raw": "API Key（环境变量 OPENAI_API_KEY）", "exec_mode": "cli"}, r
        os.environ.pop("OPENAI_API_KEY")
        # 3. a ChatGPT login
        auth.write_text(json.dumps(chatgpt))
        r = a("codex")
        assert r == {"account_type": "subscription", "account_raw": "ChatGPT 账号登录", "exec_mode": "cli"}, r
        assert server_view(r)["account"] == "subscription"
        # nothing secret in anything reported, whatever the files held
        conf.write_text(hops)
        os.environ.update({"HOPS_API_KEY": "hk-not-real-abcdefghijklmnopqrstuvwxyz", "OPENAI_API_KEY": "sk-not-real-abcdefghijklmnopqrstuvwxyz"})
        auth.write_text(json.dumps(apikey))
        blob = json.dumps(a("codex"), ensure_ascii=False)
        for secret in ("not-real", "pw-", "sk-", "hk-", "x.y.z", "?k=", "/v1"):
            assert secret not in blob, (secret, blob)
        conf.unlink()
        auth.unlink()
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
    print("codex account (example-change): config.toml provider -> relay named by its host (TeamRelay), OPENAI_BASE_URL too; "
          "official API key (auth.json or environment); ChatGPT login; only kinds, the provider's name and the host")


def test_account() -> None:
    home = TMP / "home-acct"
    (home / ".claude").mkdir(parents=True)
    (home / ".codex").mkdir()
    old = {k: os.environ.get(k) for k in ("HOME", "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "CODEX_HOME")}
    os.environ["HOME"] = str(home)
    os.environ.pop("CODEX_HOME", None)
    try:
        for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY"):
            os.environ.pop(k, None)
        a = probe.account_info
        with_home = lambda: __import__("unittest.mock", fromlist=["patch"]).patch.object(Path, "home", lambda: home)
        with with_home():
            assert a("claude_code", "none") == {"account_type": "subscription", "account_raw": "订阅登录（apiKeySource: none）", "exec_mode": "cli"}
            assert a("claude_code", None) == {}                       # the CLI said nothing: nothing is claimed
            assert a("claude_code", "ANTHROPIC_API_KEY")["account_type"] == "api"
            # the gateway is in claude's own settings (what 示例工位 looks like): API, with the gateway's address
            (home / ".claude" / "settings.json").write_text(json.dumps(
                {"env": {"ANTHROPIC_BASE_URL": "https://gw.example.invalid/v1", "ANTHROPIC_AUTH_TOKEN": "tok-not-real-123"}}))
            r = a("claude_code", "none")
            assert r == {"base_host": "https://gw.example.invalid/v1", "account_raw": "API（apiKeySource: none）", "exec_mode": "cli"}, r
            assert a("codex") == {}
            (home / ".codex" / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": None, "tokens": {"id_token": "x.y.z"}}))
            assert a("codex") == {"account_type": "subscription", "account_raw": "ChatGPT 账号登录", "exec_mode": "cli"}
            (home / ".codex" / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": "key-not-real", "tokens": None}))
            assert a("codex")["account_type"] == "api" and "key-not-real" not in json.dumps(a("codex"))
            check_codex_account(home, a)
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("account: claude subscription login / API key / gateway from the environment or claude's own settings; "
          "codex ChatGPT login / API key; kinds and host only, never a key")


def test_paths() -> None:
    """A service manager's bare PATH: the programs are still found, with the node a script needs."""
    import subprocess
    import adapters
    home = TMP / "home-paths"
    local, nvm_old, nvm_new = home / ".local" / "bin", home / ".nvm/versions/node/v9.11.2/bin", home / ".nvm/versions/node/v22.22.0/bin"
    for d in (local, nvm_old, nvm_new):
        d.mkdir(parents=True)

    def exe(path, text):
        path.write_text(text)
        path.chmod(0o755)
    exe(local / "claude", "#!/bin/sh\necho claude-ran\n")
    exe(nvm_new / "codex", "#!/usr/bin/env node\nconsole.log('codex')\n")
    exe(nvm_new / "node", "#!/bin/sh\necho node-ran-new \"$1\"\n")
    exe(nvm_old / "node", "#!/bin/sh\necho node-ran-old\n")
    keep = {k: os.environ.get(k) for k in ("HOME", "PATH", "SHELL", "AGENT_RUNTIME_CLAUDE_BIN", "AGENT_RUNTIME_CODEX_BIN")}
    all_dirs = adapters.SEARCH_DIRS
    assert "/opt/homebrew/bin" in all_dirs and "/usr/local/bin" in all_dirs and "~/.local/bin" in all_dirs
    adapters.SEARCH_DIRS = tuple(d for d in all_dirs if d.startswith("~"))   # this machine's own /usr/local/bin is not the test's
    try:
        os.environ.update({"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "SHELL": "/nonexistent-shell",
                           "AGENT_RUNTIME_CLAUDE_BIN": "claude", "AGENT_RUNTIME_CODEX_BIN": "codex"})
        import shutil as sh_
        assert not sh_.which("claude") and not sh_.which("codex") and not sh_.which("node")     # launchd's view
        found = adapters.resolve_programs(force=True)
        assert found == {"claude_code": str(local / "claude"), "codex": str(nvm_new / "codex")}, found
        assert config.get("AGENT_RUNTIME_CLAUDE_BIN") == str(local / "claude") and config.get("AGENT_RUNTIME_CODEX_BIN") == str(nvm_new / "codex")
        assert adapters.available(["claude_code", "codex"]) == ["claude_code", "codex"]
        # tasks and probes start the same absolute program, and the script finds its node (the one beside it)
        assert ADAPTERS["codex"](None).command(str(TMP), None)[0] == probe.command("codex", str(TMP))[0] == str(nvm_new / "codex")
        out = subprocess.run([config.get("AGENT_RUNTIME_CODEX_BIN")], capture_output=True, text=True)
        assert out.returncode == 0 and out.stdout.startswith("node-ran-new"), (out.stdout, out.stderr)
        assert subprocess.run([config.get("AGENT_RUNTIME_CLAUDE_BIN")], capture_output=True, text=True).stdout == "claude-ran\n"
        # node nowhere: codex is reported as not usable on this machine (missing), claude is unaffected
        (nvm_new / "node").unlink()
        (nvm_old / "node").unlink()
        os.environ.update({"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "AGENT_RUNTIME_CLAUDE_BIN": "claude", "AGENT_RUNTIME_CODEX_BIN": "codex"})
        found = adapters.resolve_programs(force=True)
        assert found["codex:needs"] == "node" and adapters.available(["claude_code", "codex"]) == ["claude_code"], found
        # nothing installed
        (local / "claude").unlink()
        os.environ.update({"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "AGENT_RUNTIME_CLAUDE_BIN": "claude", "AGENT_RUNTIME_CODEX_BIN": "codex"})
        assert adapters.resolve_programs(force=True)["claude_code"] is None
        # an absolute path in the settings is used as it is
        os.environ["AGENT_RUNTIME_CLAUDE_BIN"] = str(BIN / "claude")
        assert adapters.resolve_programs(force=True)["claude_code"] == str(BIN / "claude")
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        adapters.SEARCH_DIRS = all_dirs
        adapters.resolve_programs(force=True)
    print("paths: with PATH=/usr/bin:/bin:/usr/sbin:/sbin claude (~/.local/bin) and codex (nvm, a node script) are "
          "found, their absolute paths used by tasks and probes alike, node taken from beside codex; no node -> "
          "codex not offered; nothing installed -> not found")


def test_server() -> None:
    with TestClient(appmod.app) as c:
        def bearer(t):
            return {"Authorization": "Bearer " + t}

        def add(name, host):
            code = c.post("/v1/enroll", headers=KEY, json={}).json()["code"]
            tok = c.post("/w/enroll", json={"code": code, "name": name, "host": host}).json()["worker_token"]
            r = c.post("/w/register", headers=bearer(tok), json={"name": name, "host": host,
                                                                 "adapters": ["claude_code", "codex"], "max_concurrency": 5})
            return r.json()["worker_id"], tok

        def beat(w, usage):
            assert c.post("/w/heartbeat", headers=bearer(w[1]), json={"worker_id": w[0], "usage": usage}).status_code == 200

        def card(w):
            return next(x for x in c.get("/v1/workers", headers=KEY).json()["workers"] if x["id"] == w[0])

        def usage(w):
            return {x["adapter"]: x for x in card(w)["usage"]}

        def lease(w):
            return c.post("/w/lease?wait=0", headers=bearer(w[1]), json={"worker_id": w[0]}).json()["task"]

        def task(adapter, **kw):
            return c.post("/v1/tasks", headers=KEY, json={"prompt": "x", "adapter": adapter, **kw}).json()["id"]

        def done(w, tid, status="succeeded"):
            r = c.post(f"/w/tasks/{tid}/complete", headers=bearer(w[1]),
                       json={"worker_id": w[0], "status": status, "result": {"ok": status == "succeeded"}})
            assert r.status_code == 200, r.text

        # ---- 示例工位 as found: both probes failed for reasons that are not login or quota -> nothing is blocked
        w = add("one", "m1")
        beat(w, {"claude_code": run("claude_code", "gateway400"), "codex": run("codex", "gateway400")})
        u = usage(w)
        for name in ("claude_code", "codex"):
            assert u[name]["health"] == "error" and u[name]["health_label"] == "异常" and u[name]["health_reason"], u[name]
            assert u[name]["usable"] and not u[name]["blocked"], u[name]
        assert not card(w)["no_usable_executor"]
        for name in ("claude_code", "codex"):
            # Both executors must actually run even when the probe found a relay on one of them.
            tid = task(name, source="admin")
            got = lease(w)
            assert got and got["id"] == tid and got["adapter"] == name, got
            done(w, tid)
        beat(w, {"codex": {"health": "timeout", "health_reason": "120 秒无响应"}})
        assert usage(w)["codex"]["usable"] and not usage(w)["codex"]["blocked"]
        # ---- quota / auth / missing do block
        for health in ("auth", "quota", "missing"):
            beat(w, {"codex": {"health": health}})
            # (the tasks above finished before this probe, so the probe stands)
            appmod.db.run("UPDATE adapter_usage SET task_ok_at=? WHERE host='m1'", appmod.now(-60))
            beat(w, {"codex": {"health": health}})
            uc = usage(w)["codex"]
            assert uc["health"] == health and uc["blocked"] and not uc["usable"] and uc["health_from"] == "probe", uc
        with previous_order(appmod):
            previous = task("codex")
            assert lease(w) is None
            assert c.post(f"/v1/tasks/{previous}/cancel", headers=KEY).is_success
        tid = task("codex", source="admin")
        assert lease(w) is None                      # not handed out while codex says it is not installed
        named = task("codex")
        got = lease(w)
        assert (got["id"], got["adapter"]) == (named, "claude_code")
        done(w, named)
        # ---- 示例工位 as found: model unavailable on both -> named, each executor held on its own, account shown
        w1 = add("mac1", "m1b")
        beat(w1, {"codex": run("codex", "sample")})
        u = usage(w1)
        assert u["codex"]["health"] == "model" and u["codex"]["health_label"] == "模型不可用" and u["codex"]["blocked"], u["codex"]
        assert "gpt-6.2-sol" in u["codex"]["health_reason"], u["codex"]
        assert u["claude_code"]["usable"] and not u["claude_code"]["blocked"] and not card(w1)["no_usable_executor"]
        t_any = c.post("/v1/tasks", headers=KEY, json={"prompt": "any", "worker_id": w1[0]}).json()["id"]
        got = lease(w1)
        assert got and got["id"] == t_any and got["adapter"] == "claude_code", got      # the other executor works on
        done(w1, t_any)
        beat(w1, {"claude_code": run("claude_code", "ok")})
        uc = usage(w1)["claude_code"]
        assert uc["health"] == "ok" and uc["account_type"] == "relay" and uc["base_host"] == "gateway.example.invalid", uc
        assert uc["account_label"] == "第三方中转"
        print("server: error / timeout are shown (异常 + reason) and block nothing, tasks are leased; quota / auth / "
              "missing block")
        # ---- a real task that succeeds after the probe outranks it
        beat(w, {"codex": {"health": "error", "health_reason": "unexpected status 400"}})
        got = lease(w)
        assert got and got["id"] == tid
        beat(w, {"codex": {"health": "auth"}})       # a wrong verdict arrives while the task runs
        done(w, tid)                                 # ... and the task succeeds after it
        uc = usage(w)["codex"]
        assert uc["health"] == "ok" and uc["health_from"] == "task" and uc["usable"] and not uc["blocked"], uc
        assert uc["health_reason"] is None and uc["task_ok_at"]
        tid = task("codex")
        got = lease(w)
        assert got and got["id"] == tid              # leased again
        done(w, tid, "failed")                       # a failed task proves nothing
        before = usage(w)["codex"]["task_ok_at"]
        appmod.db.run("UPDATE adapter_usage SET task_ok_at=? WHERE host='m1' AND adapter='codex'", appmod.now(-30))
        beat(w, {"codex": {"health": "auth"}})       # a probe after the last success counts again
        uc = usage(w)["codex"]
        assert uc["health"] == "auth" and uc["blocked"] and uc["health_from"] == "probe" and before, uc
        # an old success says nothing by itself
        appmod.db.run("UPDATE adapter_usage SET task_ok_at=?, health_at=? WHERE host='m1' AND adapter='codex'",
                      appmod.now(-5000), appmod.now(-6000))
        uc = usage(w)["codex"]
        assert uc["health"] is None and uc["usable"], uc
        print("real task first: a success after the probe -> ok (from task), leased again; a failed task changes nothing; "
              "a later probe counts again; stale after an hour")
        # ---- API / relay accounts: no subscription quota
        w2 = add("two", "m2")
        red = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "utilization": 0.99,
                                                               "resetsAt": 1900000000, "rateLimitType": "seven_day"}}
        q = appmod.quota_from_event(red)
        assert q and q["pct"] < appmod.QUOTA_RED, q
        beat(w2, {"claude_code": {"exec_mode": "cli", "account_type": "api", "health": "ok", "quota": red},
                  "codex": {"exec_mode": "cli", "account_type": "subscription", "health": "ok", "quota": red}})
        u = usage(w2)
        assert u["claude_code"]["account_type"] == "api" and u["claude_code"]["pct"] is None and not u["claude_code"]["blocked"], u["claude_code"]
        assert u["codex"]["pct"] is not None and u["codex"]["blocked"], u["codex"]          # a subscription: as before
        assert appmod.db.one("SELECT auto_pct FROM adapter_usage WHERE host='m2' AND adapter='claude_code'")["auto_pct"] is None
        # a number read before the account was marked API in /admin is not used either
        appmod.db.run("UPDATE adapter_usage SET mode='api' WHERE host='m2' AND adapter='codex'")
        uc = usage(w2)["codex"]
        assert uc["pct"] is None and not uc["blocked"] and uc["level"] == "none", uc
        # a relay may pass on real subscription windows: read as before
        appmod.db.run("UPDATE adapter_usage SET mode='relay' WHERE host='m2' AND adapter='codex'")
        assert usage(w2)["codex"]["pct"] is not None
        tid = task("claude_code", pin_worker=w2[0])
        got = lease(w2)
        assert got and got["id"] == tid
        c.post(f"/w/tasks/{tid}/events", headers=bearer(w2[1]), json={"worker_id": w2[0], "events": [{"kind": "agent", "payload": red}]})
        done(w2, tid)
        assert appmod.db.one("SELECT auto_pct FROM adapter_usage WHERE host='m2' AND adapter='claude_code'")["auto_pct"] is None
        # a quota typed by hand still shows for an API account
        appmod.db.run("UPDATE adapter_usage SET manual_pct=50, manual_at=? WHERE host='m2' AND adapter='claude_code'", appmod.now())
        assert usage(w2)["claude_code"]["pct"] == 50
        print("API account: subscription quota lines are not stored and never block; hand-typed numbers still show; a relay's are read as before")
        html = c.get("/admin").text
        # Other panels (e.g. unit prices) use an em dash for missing data.
        usage_panel = html.split("function usageBlock(u)", 1)[1].split("const usageOf", 1)[0]
        assert "可继续调度" in usage_panel and "—" not in usage_panel
        assert '"startup_timeout"' in html.split("const isSick =", 1)[1].split(";", 1)[0]
    print("example-change probe test: ok")


if __name__ == "__main__":
    test_same_command()
    test_verdicts()
    test_account()
    test_paths()
    test_server()
