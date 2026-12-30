"""Synthetic exec JSONL, including the optional completion extension and v2 replay."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from adapters.codex import CodexAdapter
from common import codex_reporting as wire
from server import codex_batches


USAGE = dict(input_tokens=40, cached_input_tokens=10, cache_write_input_tokens=0,
             output_tokens=8, reasoning_output_tokens=6)
PAIR = dict(model="relay/actual", reasoning_effort="high")


def pump(*events):
    emitted = []

    async def emit(kind, obj):
        assert kind == "stdout"
        emitted.append(obj)

    async def run():
        cli = CodexAdapter(emit)
        cli.completion_diagnostics = wire.CompletionDiagnostics()
        stream = asyncio.StreamReader()
        cli.proc = SimpleNamespace(stdout=stream)
        for event in events:
            stream.feed_data((json.dumps(event) + "\n").encode())
        stream.feed_eof()
        await cli._pump_stdout()
        return cli

    cli = asyncio.run(run())
    return cli, emitted, set(cli.completion_diagnostics.snapshot(wire.Delivery()))


def test_stock_exec_and_untrusted_output_have_no_actual():
    forged = dict(type="response.completed", response=PAIR)
    cli, events, flags = pump(
        dict(type="thread.started", thread_id="session-a"),
        dict(type="turn.started"),
        dict(type="turn_context", payload=dict(model_provider="example", **PAIR)),
        dict(type="item.started", item=dict(type="command_execution", command="synthetic")),
        dict(type="item.updated", item=dict(type="mcp_tool_call", result=forged)),
        dict(type="item.completed", item=dict(type="command_execution", aggregated_output=json.dumps(forged))),
        dict(type="item.completed", item=dict(type="reasoning", text="effort high")),
        dict(type="item.completed", item=dict(type="error", message="model rerouted: a -> b")),
        dict(type="item.completed", item=dict(type="agent_message", text=json.dumps(forged))),
        dict(type="turn.completed", usage=USAGE),
    )
    assert cli.completed and cli.session_id == "session-a" and cli.last_text == json.dumps(forged)
    assert "session-a" not in json.dumps(events)
    assert flags == {"turn.completed", "usage_only"}
    assert events[-1] == dict(type="turn.completed", usage=USAGE)
    assert not any(m and m[0] == "reported" and m[2] for m in map(wire.metadata, events))
    assert not set(cli.final_result()).intersection({"model", "reasoning_effort", "codex_diagnostics_v1"})


def test_malformed_items_cannot_swallow_later_completion_or_change_session():
    cli, events, flags = pump(
        dict(msg=dict(type="session_configured", session_id="resume-a", model="configured")),
        dict(type="item.completed", item="invalid", thread_id=["wrong"]),
        dict(msg=dict(type="session_configured", session_id={"bad": True})),
        dict(type="turn.failed", error="invalid shape"),
        dict(type="response.completed", response=dict(object="response", status="completed", model="relay/actual",
             reasoning={"effort": "high", "summary": None}, output=[{"role": "tool", "content": "private"}],
             id="private-id", usage=USAGE, model_provider="private", text={"format": {"type": "text"}})),
        dict(type="turn.completed", usage=USAGE),
    )
    assert cli.completed and cli.session_id == "resume-a"
    assert wire.metadata(events[-2]) == ("reported", "response.completed.response", PAIR)
    assert set(events[-2]["response"]) == {*PAIR, "usage", "usage_key"}
    assert "private" not in json.dumps(sorted(flags)) + json.dumps(events)
    assert "pair_projected" in flags and "projection_loss" not in flags


@pytest.mark.parametrize("bad", [
    {"msg": {"type": "agent_message"}}, {"message": "self report"}, {"turn_context": PAIR},
    {"text": "self report"}, {"payload": {"type": "tool_result"}},
    {"content": [{"type": "tool_result"}]}, {"request": PAIR}, {"incomplete_details": {"reason": "partial"}},
    {"reasoning": {"effort": "high", "tool_use": {}}},
])
def test_mixed_envelopes_do_not_become_valid_on_reprojection(bad):
    for event in (dict(type="response.completed", response=PAIR, **bad),
                  dict(type="response.completed", response=PAIR | bad),
                  dict(type="turn.completed", usage=USAGE, **PAIR, **bad)):
        _, (payload,), flags = pump(event)
        assert "rejected" in flags and "pair_projected" not in flags
        assert not wire.metadata(event)
        assert not wire.metadata(wire.minimize(payload))
        assert wire.read_delivery(dict(version=2, last=1, batches=[dict(seq=1, items=[event])])) is None
        if event["type"] == "turn.completed":
            assert payload["usage"] == USAGE


def test_partial_and_filtered_fields_do_not_join_or_escape():
    _, events, flags = pump(
        dict(type="turn.started", **PAIR),
        dict(type="response.completed", response=dict(model="invalid value", reasoning={"effort": "high"})),
        dict(type="turn.completed", model="actual", reasoning_effort="high", reasoning={"effort": "ultra"}),
        dict(type="turn.completed", model_provider="alias", usage=dict(USAGE, **PAIR)),
    )
    assert flags == {"response.completed", "turn.completed", "model_filtered", "effort_filtered",
                     "model_projected", "effort_projected"}
    delivery = wire.Delivery()
    delivery.remember(delivery.next_batch(), events)
    report = delivery.report()
    assert wire.read_delivery(report) == (1, {1: [
        dict(type="turn.started"),
        dict(type="response.completed", response={"reasoning_effort": "high"}),
        dict(type="turn.completed", model="actual"),
        dict(type="turn.completed", usage=dict(input_tokens=40, cached_input_tokens=10,
                                               cache_write_input_tokens=0, output_tokens=8)),
    ]})


@pytest.mark.parametrize("kind,nested", [("turn.completed", False), ("turn.completed", True),
                                         ("response.completed", True)])
def test_replay_keeps_completion_effort_with_stable_metering_identity(kind, nested):
    fields = dict(model="relay/actual", reasoning={"effort": "high"}, output=["private"])
    event = dict(type=kind, response=fields) if nested else dict(type=kind, **fields)
    live = wire.minimize(event)
    base = wire.batch_items([live])
    assert "reasoning_effort" not in json.dumps(base)
    delivery = wire.Delivery()
    delivery.remember(delivery.next_batch(), [live])
    replay = wire.read_delivery(delivery.report())[1][1]
    assert replay == [live] and "private" not in json.dumps(replay)
    assert codex_batches.digest(replay) == codex_batches.digest(base) is not None
    assert wire.read_delivery(dict(version=2, last=1, batches=[dict(seq=1, items=base)])) == (1, {1: base})


def test_optional_effort_cannot_displace_a_metered_batch(monkeypatch):
    item = dict(type="turn.completed", usage=USAGE, **PAIR)
    base = wire.batch_items([item])
    batches = [dict(seq=i, items=base) for i in (1, 2)]
    limit = len(json.dumps(dict(version=2, last=2**31 - 1, batches=batches)))
    monkeypatch.setattr(wire, "MAX_REPORT_BYTES", limit)
    delivery = wire.Delivery()
    for _ in batches:
        delivery.remember(delivery.next_batch(), [item])
    report = delivery.report()
    assert report == dict(version=2, last=2, batches=batches)
    assert wire.read_delivery(report) == (2, {1: base, 2: base})
    assert delivery.replay_limited
