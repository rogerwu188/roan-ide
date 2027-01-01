"""One short, metered request through a local API channel, started by an administrator. The result stays on its row."""
import asyncio
import json
import secrets
import time

import httpx
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

from server import azure_channel, channel_budget, entry_usage, media
from server import model_channels as registry
from server.account_checks import CALLER

LIMIT_S = 55        # the answer itself
WAIT_S = 60         # after that the page says that nothing came back
Operations = {"claude": "messages", "gpt": "responses", "gemini": "chat/completions"}
TRIED = ("key", "quota", "address", "model")     # failures that say something about the channel, not about this moment
running: set = set()


def view(row, now):
    """The latest test of a channel, as the page needs it."""
    test = json.loads(row.get("tested") or "null")
    if test and test["code"] == "pending" and test["deadline"] <= now:
        test = {**test, "code": "timeout", "at": test["deadline"]}
    return test


def body(kind, model, short=True):
    text = "Reply with OK."
    if kind == "claude":
        return dict(model=model, stream=True, max_tokens=16, messages=[dict(role="user", content=text)])
    if kind == "gemini":
        return dict(model=model, stream=True, max_tokens=64, stream_options=dict(include_usage=True),
                    messages=[dict(role="user", content=text)])
    return dict(model=model, stream=True, store=False, **(dict(max_output_tokens=64) if short else {}),
                input=[dict(type="message", role="user", content=[dict(type="input_text", text=text)])])


def pick(row):
    """(kind, channel, model) of the first text service, or None. Its price must be known: no answer without a bill."""
    for kind, item in registry.settings(row).items():
        if kind in registry.TEXT and item["enabled"] and (ch := registry.channel(row, item, kind)) and ch["default_model"]:
            return kind, ch, ch["default_model"]


def classify(result, probe):
    """A closed reason for the page. Never an upstream's own words."""
    from server import model_gateway as gateway
    status, error = probe.get("status"), probe.get("error")
    if isinstance(result, gateway.Full):
        return "expired" if result.why == channel_budget.EXPIRED else "busy" if result.why == channel_budget.BUSY else "quota"
    if isinstance(result, gateway.Stopped):
        return {azure_channel.BAD_KEY: "key", azure_channel.FORBIDDEN: "key",
                azure_channel.NO_MONEY: "quota"}.get(result.why, "model")
    if isinstance(result, gateway.Later) or status == 429:
        return "quota" if result == "api_balance" else "busy"
    if result == "api_balance":
        return "quota"
    if result == "api_auth":
        return "key"
    if result in ("model", "model_access", gateway.NO_UPSTREAM):
        return "model"
    if isinstance(error, (TimeoutError, httpx.ReadTimeout)):
        return "timeout"
    if isinstance(error, httpx.HTTPError) and status is None or status in (404, 405) or probe.get("html"):
        return "address"
    return "failed"


async def ask(s, rid, kind, ch, model):
    """(reason or "ok", grant). The gateway reserves, sends and books it like any other direct answer."""
    from server import model_gateway as gateway
    adapter = registry.EXECUTORS[kind]
    grant = dict(adapter=adapter, request_id=rid, task_type="other", probe={})
    azure = ch["vendor"] == "azure"
    target = ch["model_map"].get(model) if azure else gateway._mapped(ch, model) or gateway._spelled(ch, model)
    for short in (True, False):
        data = gateway._public(ch, kind, body(kind, model, short))
        grant["probe"] = probe = {}
        result = await gateway._attempt(s, None, grant, lambda: True, ch, Operations[kind], model, target,
                                        gateway._body(ch, data, target), data)
        # Some relays know no output limit. Nothing was answered or charged yet.
        if kind != "gpt" or probe.get("status") not in (400, 422) or result in ("model", "api_balance", "api_auth"):
            break
    if isinstance(result, StreamingResponse):
        done = False
        try:
            async for frame in result.body_iterator:
                event = gateway.frame_data(frame)
                done = done or event.get("type") in ("message_stop", "response.completed", "response.incomplete", gateway.DONE)
        finally:
            await result.aclose()
        return "ok" if done else "failed", grant
    ok = getattr(result, "status_code", None) == 200 and probe.get("status") == 200
    return "ok" if ok else classify(result, probe), grant


def book(s, rid, adapter, model, grant, code, ms):
    """The access record and the daily counters, as for an account test."""
    receipt = grant.get("receipt")
    tokens = ((receipt and receipt[2]) or {}).get("tokens")
    inp, out = (tokens[0] + sum(tokens[2:]), tokens[1]) if tokens else (None, None)
    with s.db.conn.transaction():
        s.db.run("""UPDATE openai_requests SET model=?,adapter=?,stream=0,total_ms=?,status=?,error=?,
                    input_tokens=COALESCE(input_tokens,?),output_tokens=COALESCE(output_tokens,?) WHERE id=?""",
                 model, adapter, ms, 200 if code == "ok" else 502, None if code == "ok" else "channel", inp, out, rid)
        day = s.db.one("SELECT at FROM openai_requests WHERE id=?", rid)["at"][:10]
        if code == "ok" and receipt:
            entry_usage.record(s.db, rid, day, CALLER, adapter, model, "api", inp or 0, out or 0, False, receipt=receipt)
        elif adapter == "codex":
            entry_usage.record_interrupted(s.db, rid)


async def free(row):
    """Address and key only: for picture and video channels, and a model whose price is not known."""
    if row["vendor"] == "azure":
        return "unpriced"
    try:
        found = await run_in_threadpool(registry.discover, row["vendor"], row["base_url"], row["region"], media.unseal(row))
    except HTTPException:
        return "address"
    if found["ok"]:
        return "ok"
    status = found.get("status")
    return "key" if status in (401, 403) else "quota" if status == 402 else "busy" if status == 429 else \
        "failed" if (status or 0) >= 500 else "address"


async def run(s, row, started):
    clock, rid = time.monotonic(), None
    found, grant = pick(row), {}
    kind, ch, model = found or (None, None, None)
    paid = bool(found) and registry.rated(row, kind, model)
    code = "failed"
    try:
        async with asyncio.timeout(LIMIT_S):
            if paid:
                rid = "check_" + secrets.token_hex(16)
                s.db.run("INSERT INTO openai_requests(id,at,key_id,estimated) VALUES(?,?,?,0)", rid, s.now(), CALLER)
                code, grant = await ask(s, rid, kind, ch, model)
            else:
                code = await free(row)
    except TimeoutError:
        code = "timeout"
    except Exception as exc:
        print(f"channel test: {type(exc).__name__}", flush=True)
    ms = int((time.monotonic() - clock) * 1000)
    if rid:
        book(s, rid, registry.EXECUTORS[kind], model, grant, code, ms)
    test = dict(code=code, started=started, at=s.now(), elapsed_ms=ms, **(dict(model=model) if paid else dict(free=True)))
    with s.db.conn.transaction():
        # Another address or key was saved meanwhile: this result is about something else.
        if not s.db.run("UPDATE media_providers SET tested=? WHERE id=? AND base_url=? AND key_ct=?",
                        json.dumps(test), row["id"], row["base_url"], row["key_ct"]).rowcount:
            return
        if code == "ok" and paid:
            s.db.run("UPDATE media_providers SET stopped=NULL WHERE id=?", row["id"])
            registry.rested(row["id"])
        elif code in TRIED:
            registry.mark(row["id"], kind or "image", False, WORDS[code])
    if paid:
        channel_budget.notify_quietly(s, row["id"])


WORDS = {"key": "密钥无效", "quota": "额度已用完", "address": "无法连接该地址", "model": "模型不可用"}


async def start(s, cid):
    now = s.now()
    with s.db.conn.transaction():
        row = registry._row(cid)
        registry.managed(row)
        if (view(row, now) or {}).get("code") != "pending":
            s.db.run("UPDATE media_providers SET tested=? WHERE id=?",
                     json.dumps(dict(code="pending", started=now, deadline=s.now(WAIT_S))), cid)
            mine = True
        else:
            mine = False
    if mine:
        # Reloading the page ends this request, never the test.
        task = asyncio.create_task(run(s, row, now))
        running.add(task)
        task.add_done_callback(running.discard)
        await asyncio.shield(task)
    return {"check": view(registry._row(cid), s.now())}
