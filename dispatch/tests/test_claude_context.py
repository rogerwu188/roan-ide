"""A long order sums its conversation up at 200k tokens: each call reads all of it again. A stand-in CLI, no network."""
import asyncio
import json

import pytest

from adapters.claude_code import ClaudeCodeAdapter
from adapters.codex import CodexAdapter

NAME = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"


@pytest.fixture
def cli(tmp_path, monkeypatch):
    program = tmp_path / "claude"
    program.write_text(f"""#!/bin/sh
cat >/dev/null
printf '{{"type":"result","subtype":"success","is_error":false,"result":"%s","session_id":"s1"}}\\n' "${{{NAME}:-none}}"
""")
    program.chmod(0o755)
    monkeypatch.setenv("AGENT_RUNTIME_CLAUDE_BIN", str(program))
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    monkeypatch.delenv(NAME, raising=False)

    def run(**fields):
        async def nothing(*_):
            pass

        async def go():
            adapter = ClaudeCodeAdapter(nothing)
            adapter.trusted = True
            for key, value in fields.items():
                setattr(adapter, key, value)
            await adapter.submit("hello", str(tmp_path))
            return await adapter.result()
        return asyncio.run(go())["final_text"]
    return run


def test_both_the_own_account_and_a_channel(cli):
    assert cli() == "200000"
    assert cli(gateway_url="http://127.0.0.1:9", extra_env={"ANTHROPIC_AUTH_TOKEN": "x"}) == "200000"


def test_the_machines_own_choice_stays(cli, monkeypatch):
    monkeypatch.setenv(NAME, "400000")
    assert cli() == "400000"


def test_only_claude():
    assert not CodexAdapter.env_defaults and json.dumps(ClaudeCodeAdapter.env_defaults) == json.dumps({NAME: "200000"})
