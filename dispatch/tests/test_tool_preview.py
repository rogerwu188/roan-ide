"""Synthetic provider events only. No commands in these fixtures are executed."""
import json
import time

import pytest

from adapters.evidence import public_event
from adapters.gemini import GeminiAdapter
from common.tool_preview import command, fits, without_previews
from worker import event_buffer, task_append


@pytest.mark.parametrize("name", ["API_KEY", "myToken", "APP_SECRET_TEXT", "DbPassword", "PASSWD",
                                   "OAUTH_ID", "auth_cookie", "CookieJar", "CREDENTIALS", "A_CREDENTIAL_FILE"])
@pytest.mark.parametrize("value", ["fakePart", "'fakePart more'", '"fakePart ; more"'])
def test_environment(name, value):
    text = command(f"env {name}={value} git status")
    assert "fakePart" not in text and "more" not in text
    assert text.startswith("env")


@pytest.mark.parametrize("sensitive", [
    "sk-fakePart", "ghp_fakePart", "github_pat_fakePart", "ark_a_fakePart", "AKIAfakePart",
    "Bearer fakePart", "BEARER fakePart", "access_token:fakePart", "api-key=fakePart",
    "--token fakePart", "--access-token=fakePart", "--password 'fakePart more'", '-p "fakePart more"',
    "-pfakePart", "-p=fakePart", "-u name:fakePart", "--api-key=fakePart", "--auth 'fakePart more'",
    '-H "Authorization: Basic fakePart more"', "-H 'Authorization: Bearer fakePart'",
    "--header 'Proxy-Authorization: fakePart'", '--header="X-API-Key: fakePart"', "-HAuthorization:fakePart",
    "-H 'Cookie: a=fakePart; b=more'", "--cookie 'foo=fakePart; b=more'", "-b 'a=fakePart; b=more'",
    'Cookie: test=fakePart; b=more', '--cookie=fakePart', 'cookie="fakePart more"',
    "https://fakePart:more@example.invalid/x", "ssh://fakePart@example.invalid/a",
    "postgresql://demo:fakePart@db.invalid:1234/db", "https://example.invalid/?token=fakePart&more=4",
    "https://example.invalid/?q=fakePart#more", "http://localhost:8888/api?fakePart=v&n=more",
    "fakePart@example.invalid", '"fakePart+demo@a.example.org"', "mailto:fakePart@corp.invalid",
    "-----BEGIN PRIVATE KEY-----fakePart", "-----BEGIN OPENSSH PRIVATE KEY-----fakePart",
    "-----BEGIN RSA PRIVATE KEY-----fakePart", "-----BEGIN CERTIFICATE-----fakePart",
    'FOO_AUTH="fakePart more"foo', "TOKEN='fakePart more", r"TOKEN=fakePart\ more",
])
def test_redaction(sensitive):
    text = command("curl " + sensitive)
    assert text.startswith("curl") and "fakePart" not in text and "more" not in text


@pytest.mark.parametrize("plain", [
    "git status -sb", "python -m pytest -q tests/test_worker_oldest_python.py", "ls -al ./src",
    "DEBUG=1 make", "env PATH=/usr/bin git log", "TERM=plain LANG=C ls",
    "build --path src", "build --output file", "build --port 1234", "git branch -a",
    'curl -H "Accept: text/plain"', "curl -H 'X-Test: demo'", "curl --header 'Content-Type: text/plain'",
    "curl https://example.org/api", "curl http://localhost:3128/v1", "git clone ssh://git.example.org/src",
    "rg BEGIN src", "rg 'PUBLIC API' docs", "git log --oneline",
    "rg @decorator", "npm view @org/package", "git show HEAD~1",
    "cat environment.txt", "cat file.p80", "cat .environment", "cat tokens.py", "cat credentialsHelper",
    "git diff < inputs", "git status && git diff", "find . -name file.txt",
    "git show 0123456789abcdef", "echo " + "x"*40, "echo abcdef0123456789ABCDEFGHIJ12345",
])
def test_safe_commands_survive(plain):
    assert command(plain) == plain


@pytest.mark.parametrize("opaque", [
    "0123456789abcdef0123456789abcdef", "Xy37I0Lqe118JLyfWAmnk4tpKc5vjo8x",
    "0Ej/5fbNQ+cxyZqzivnCaRyTLP89LL+9", "abcDEF!99ij#klMN+qr34ST*vwxyz678",
])
def test_opaque(opaque):
    assert len(opaque) >= 32 and opaque not in command("show " + opaque)


@pytest.mark.parametrize("name", [".env", ".env.local", "folder/.token", "credentials.json",
                                  ".aws/credentials", ".ssh/id_rsa", "k.p12", "sign.P8", "demo.pem"])
@pytest.mark.parametrize("template", ["cat {}", "tee -a {}", "echo fakePart > {}"])
def test_credential_files(name, template):
    assert command(template.format(name)) == template.split()[0] + " 凭据文件"


@pytest.mark.parametrize("script,program", [
    ("cat <<EOF", "cat"), ("bash <<-'END'\necho fakePart\nEND", "bash"), ("python3 <<EOF\npass", "python3"),
    ("/bin/sh -c 'first\nsecond'", "sh"), ("git status\rmore", "git"), ("ls x\u2028other", "ls"),
    (["/bin/zsh", "-lc", "git status\necho fakePart"], "zsh"), ("bash $(echo fakePart)", "bash"),
])
def test_only_program(script, program):
    assert command(script) == program


def codex(line, **fields):
    return dict(type="item.started", item=dict(type="command_execution", id="c1", status="in_progress",
                command=line, **fields))


def claude(name, **args):
    return dict(type="assistant", message=dict(content=[
        dict(type="tool_use", name=name, id="t1", input=args)]))


def block(name, **args):
    return public_event(claude(name, **args), root="/Users/demo/work/repo")["message"]["content"][0]


@pytest.mark.parametrize("name", ["Read", "Edit", "Write"])
def test_path_only(name):
    for path in ("lib/a.py", "repo/lib/a.py", "/Users/demo/work/repo/lib/a.py"):
        assert block(name, file_path=path, content="fakePart", old_string="fakePart", new_string="fakePart") == dict(
            type="tool_use", name=name, path="lib/a.py", id="t1")
    for bad in ("../private", "/Users/demo/work/repo2/x", "~/private", "lib/../../x", "/etc/passwd"):
        assert "path" not in block(name, file_path=bad)
    assert block(name, file_path="repo/.env.local")["path"] == "凭据文件"
    assert len(block(name, file_path="repo/" + "a"*200)["path"]) == 80


@pytest.mark.parametrize("name", ["Grep", "Glob"])
def test_only_search_term(name):
    assert block(name, pattern="src/**/*.py", path="/Users/demo/work", extra="fakePart") == dict(
        type="tool_use", name=name, id="t1", pattern="src/**/*.py")
    for word in ("--token fakePart", "a=fakePart@example.org", "https://example.org?q=fakePart"):
        assert "fakePart" not in str(block(name, pattern=word))
    assert block(name, pattern="测"*100)["pattern"] == "测"*80


def test_claude_tool_pairs_and_no_raw_arguments_or_results():
    assert block("Bash", command="git status", description="fakePart") == dict(
        type="tool_use", name="Bash", id="t1", command="git status")
    assert block("Other", command="fakePart", file_path="foo") == dict(type="tool_use", name="Other", id="t1")
    for kind in ("tool_use", "server_tool_use"):
        raw = claude("Bash", command="curl -p fakePart", description="fakePart")
        raw["message"]["content"][0]["type"] = kind
        assert "fakePart" not in str(public_event(raw))
    result = dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="t1",
                  content="fakePart", is_error=True)]), toolUseResult=dict(stderr="fakePart"))
    assert public_event(result) == dict(type="user", message=dict(content=[
        dict(type="tool_result", tool_use_id="t1", is_error=True)]))


def test_codex_and_legacy():
    raw = codex("git diff", aggregated_output="fakePart", stderr="fakePart", input="fakePart")
    assert public_event(raw)["item"] == dict(type="command_execution", command="git diff", id="c1", status="in_progress")
    raw.update(type="item.completed")
    raw["item"].update(status="completed", exit_code=0)
    assert public_event(raw)["item"] == dict(type="command_execution", command="git diff", id="c1",
                                             status="completed", exit_code=0)
    for typ in ("exec_command_begin", "exec_command_end"):
        p = public_event(dict(msg=dict(type=typ, call_id="c1", command=["git", "log"], stdout="fakePart")))
        assert p == dict(msg=dict(type=typ, call_id="c1", command="git log"))
    assert "fakePart" not in str(public_event(dict(msg=dict(type="exec_command_output_delta", delta="fakePart"))))
    for typ in ("mcp_tool_call", "dynamic_tool_call", "file_change"):
        raw = dict(type="item.completed", item=dict(type=typ, arguments="fakePart", result="fakePart",
                   changes=[dict(path="x", diff="fakePart")]))
        assert "fakePart" not in str(public_event(raw))


def test_gemini_preview_before_queue():
    a = GeminiAdapter(None)
    a.session_id = "conversation-demo"
    a._prompt_delivered = a._prompt_written = True
    for state in ("ACTIVE", "DONE"):
        info = dict(parameters=dict(CommandLine="curl --token fakePart", extra="fakePart"), output="fakePart")
        a.on_json(dict(event="step_update", conversation_id=a.session_id, step_update=dict(
            step_type="tool", state=state, step_index=0, tool_name="run_command", tool_info=info)))
    assert [e["command"] for e in a._pending] == ["curl [credential]"]*2
    assert [e["step_index"] for e in a._pending] == [0, 0]
    assert "fakePart" not in str(a._pending) + str(a.evidence.report())


@pytest.mark.parametrize("line", ["git " + "a"*300, "rg " + "测"*300, "git " + '"'*300, "git " + "🌿"*200])
def test_wire_budget_and_redact_before_cut(line):
    def size(value):
        return len(json.dumps(value, ensure_ascii=False).encode())
    many = [dict(type="tool_use", id=f"unit_{i}", name="Bash", input={"command": line}) for i in range(20)]
    for raw in (codex(line), claude("Bash", command=line), dict(type="assistant", message=dict(content=many))):
        safe = public_event(raw)
        assert size(safe) - size(without_previews(safe)) <= 300
    assert len(command(line)) <= 200
    assert "fakePart" not in command("git " + "a"*180 + " --token fakePart" + "x"*100)
    assert len(command("git " + "a"*300)) == 200


def test_large_commands_are_bounded():
    assert fits("测"*1365) and not fits("测"*1366)
    assert fits(["x", "y"*4094]) and not fits(["x", "y"*4095])
    huge = "x"*4_000_000
    before = time.monotonic()
    for _ in range(100):
        for line in (huge, ["git", huge], ["/bin/sh", "-lc", huge]):
            assert len(command(line)) < 10
    assert time.monotonic() - before < 0.5
    assert command("git " + huge) == "git"


def test_buffer_and_retry_contain_only_safe_fields():
    events = event_buffer.Events()
    for p in (codex("curl --token fakePart"), claude("Bash", command="curl -p fakePart"),
              codex("git status nativeSession")):
        events.append(dict(kind="stdout", payload=public_event(p, private={"nativeSession"})))
    first = events.take()
    events.put_back(first)
    assert events.take() == first
    assert "fakePart" not in str(first) and "nativeSession" not in str(first)


@pytest.mark.parametrize("name,raw", [
    ("codex", codex("curl --token fakePart")),
    ("claude_code", claude("Bash", command="curl --token fakePart")),
    ("gemini", dict(type="gemini.step", step_type="tool", step_index=0, state="ACTIVE", tool_name="run_command",
                    tool_info=dict(parameters={"CommandLine": "curl --token fakePart"}))),
])
def test_append_and_local_privacy(name, raw):
    tag = dict(append=3, append_id="example")
    def send(local):
        event = task_append.output(name, raw, 3, tag, local=local)
        assert "fakePart" not in str(event)
        return task_append.public_output(event, tag)
    assert "curl" in str(send(False)) and "curl" not in str(send(True))
