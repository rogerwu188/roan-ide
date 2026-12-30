"""Loopback release fixture. Real gateway and entry handlers, synthetic grants and a silent upstream."""
import asyncio
import json
from functools import partial
from types import SimpleNamespace

import httpx

MODEL = "claude-opus-5-5"
PATH = "/w/model/default/local/42/claude/v1/messages"


class Endless(httpx.AsyncByteStream):
    async def __aiter__(self):
        for event in [
            dict(type="message_start", message=dict(model=MODEL, usage=dict(input_tokens=31, output_tokens=1))),
            dict(type="message_delta", usage=dict(output_tokens=8)),
            dict(type="content_block_delta", delta=dict(type="text_delta", text="started")),
        ]:
            yield ("data: " + json.dumps(event) + "\n\n").encode()
        await asyncio.Event().wait()  # no more frames, no EOF, no timer


def install():
    from server import model_gateway as gateway, openai_entry as entry

    def provider(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Endless())

    channel = dict(id="local", name="local", vendor="relay", default_model=MODEL,
                   kind="claude", model_map={}, base_url="http://127.0.0.1", ids=[MODEL, "claude-opus-5-6"])
    # Exercise the live source policy. Both direct and leased requests select through the registry.
    gateway.registry = SimpleNamespace(sold_as=gateway.registry.sold_as,
                                       channels=lambda kind: [channel] if kind == "claude" else [],
                                       secret=lambda _: "local-only", mark=lambda *_: None)
    gateway.httpx = SimpleNamespace(AsyncClient=partial(httpx.AsyncClient, transport=httpx.MockTransport(provider)),
                                    HTTPError=httpx.HTTPError, Timeout=httpx.Timeout)
    gateway.active = lambda *_: dict(lease=42, project="default", worker_host="local", adapter="claude_code",
                                     task_id="local", leased_at="now")
    entry.entry_key = lambda *_: dict(id="local", name="local", concurrency=2, allowed_models="[]", daily_tokens=None, account="api")
