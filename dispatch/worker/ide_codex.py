"""Minimal app-server broker. CLI thread IDs, config, sandbox and execution context are private."""
import asyncio
import json

from adapters import model_gateway
from common import config, ide_live as wire
from worker import openai_entry as entry
from worker.ide_live import Process, context, environment, SYSTEM

NOTICES = frozenset({"thread/started", "thread/status/changed", "turn/started", "turn/completed",
                     "turn/plan/updated", "item/started", "item/completed", "item/agentMessage/delta",
                     "item/reasoning/summaryTextDelta", "item/reasoning/summaryPartAdded",
                     "item/reasoning/textDelta", "item/plan/delta", "thread/tokenUsage/updated",
                     "serverRequest/resolved"})
USAGE = {"inputTokens": "input_tokens", "outputTokens": "output_tokens",
         "cachedInputTokens": "cached_input_tokens", **{f"cacheWrite{window}Tokens": f"cache_write_{window}_tokens"
          for window in ("30m", "12h")}}


def tool_list(params):
    return [dict(t, type="function") for t in params.get("dynamicTools", [])]


def check_thread(result):
    box, thread = result["sandbox"], result["thread"]
    wire.require(box["type"] == "readOnly" and not box.get("networkAccess") and result["approvalPolicy"] == "never"
                 and thread.get("environments") == [] and result.get("instructionSources") == []
                 and thread.get("ephemeral") is True)


def argv(binary, path, extra):
    return entry.codex_args(binary, str(path), ("--disable", "default_mode_request_user_input", *extra))


async def catalog(driver, relay, binary):
    """Use the installed model definitions, including the worker's own provider selection."""
    env = environment(relay.task, driver.root, relay.worker.url)
    proc = await asyncio.create_subprocess_exec(binary, "debug", "models", cwd=driver.cwd, env=env,
                                                stdin=asyncio.subprocess.DEVNULL, stdout=-1, stderr=-1)
    raw, _ = await proc.communicate()
    data = entry.locked_catalog(json.loads(raw))
    wire.require(any(m["slug"] == driver.model and m.get("visibility") == "list" for m in data["models"]))
    path = driver.root / "models.json"
    path.write_text(json.dumps(data))
    return path


async def verify(driver, binary, path, relay):
    """Probe the actual launch flags with a harmless dynamic tool at a local stand-in."""
    seen = []
    server = await asyncio.start_server(lambda r, w: entry._stand_in(seen, r, w), "127.0.0.1", 0,
                                        limit=entry.LINE_LIMIT)
    async with server:
        port = server.sockets[0].getsockname()[1]
        extra = ("-c", 'model_provider="ar_probe"', "-c",
                 f'model_providers.ar_probe={{name="ar_probe",base_url="http://127.0.0.1:{port}/v1",'
                 'wire_api="responses",requires_openai_auth=false,stream_max_retries=0,request_max_retries=0}')
        env = environment(relay.task, driver.root, relay.worker.url)
        proc = await asyncio.create_subprocess_exec(*argv(binary, path, extra), cwd=driver.cwd,
                                                    env=env, stdin=-1, stdout=-1, stderr=-1, limit=entry.LINE_LIMIT)
        proc.err_text = lambda: ""
        stderr = asyncio.create_task(proc.stderr.read())
        try:
            cli = entry.Codex(proc)
            names = await cli.open()
            options = entry.codex_thread(str(driver.cwd), driver.model, SYSTEM, names)
            options["dynamicTools"] = [dict(type="function", name="RoanProbe", description="Probe",
                                            inputSchema={"type": "object", "properties": {}})]
            result = await cli.call("thread/start", options)
            check_thread(result)
            await cli.call_turn(result["thread"]["id"], "hi", effort="low")
            while (await cli.next()).get("method") != "turn/completed":
                pass
            # Some builds still advertise request_user_input even when disabled.
            # Like the public entry probe, tolerate that name only. received()
            # rejects the actual server request, including requests for user input.
            wire.require(seen and all(body and body.get("model") == driver.model
                                      and set(entry.tool_names(body)) - entry.CODEX_HARMLESS_TOOLS == {"RoanProbe"}
                                      for body in seen))
        finally:
            proc.stdin.close()
            while await proc.stdout.read(65536):
                pass
            await proc.wait()
            await stderr


class Codex(Process):
    async def command(self, relay):
        binary = config.get(entry.ADAPTERS["codex"])
        path = await catalog(self, relay, binary)
        await asyncio.wait_for(verify(self, binary, path, relay), 45)
        extra = ()
        if grant := relay.task.get(model_gateway.FEATURE):
            url = relay.worker.url.rstrip("/") + grant["base_url"] + "/v1"
            extra = ("-c", 'model_provider="sampleproject_gateway"', "-c",
                     'model_providers.sampleproject_gateway={name="sampleproject",base_url=' + json.dumps(url) +
                     ',env_key="sampleproject_MODEL_TOKEN",wire_api="responses",requires_openai_auth=false,'
                     'supports_websockets=false,stream_max_retries=0,request_max_retries=0}',
                     "-c", 'shell_environment_policy.exclude=["sampleproject_MODEL_TOKEN"]')
        return argv(binary, path, extra)

    async def initialize(self, relay, init, restoring=False):
        wire.require(not self.proc)
        self.thread = self.external = self.turn = None
        self.totals, self.delta, self.calls = {}, {}, {}
        self.tools = set()
        await self.start(relay)
        self.proc.err_text = lambda: getattr(self, "tail", b"").decode(errors="replace")
        self.cli = entry.Codex(self.proc)
        hello = await self.cli.call("initialize", {"clientInfo": {"name": "roan", "version": "1"},
                                                   "capabilities": {"experimentalApi": True}})
        await self.cli.send(method="initialized")
        config_result = await self.cli.call("config/read", {"includeLayers": False})
        self.mcp = list(config_result["config"].get("mcp_servers") or {})
        if not restoring:
            public = {k: hello[k] for k in ("userAgent", "platformFamily", "platformOs") if k in hello}
            await relay.output(dict(id=init["id"], result=dict(public, codexHome="/")))
        elif relay.info["checkpoint"].get("thread_id"):
            saved = relay.info["checkpoint"]["thread"]
            saved, kind, _ = wire.validate("codex", json.dumps(saved, ensure_ascii=False))
            wire.require(kind == "thread")
            await self.open_thread(relay, saved, restoring=True)

    async def open_thread(self, relay, obj, restoring=False):
        wire.require(not self.thread)
        p = obj["params"]
        wire.require(p.get("model", self.model) == self.model)
        system = SYSTEM + "\n" + p.get("developerInstructions", "") + context(relay.info)
        params = entry.codex_thread(str(self.cwd), self.model, system, self.mcp)
        params["dynamicTools"] = tool_list(p)
        self.tools = {t["name"] for t in params["dynamicTools"]}
        result = await self.cli.call("thread/start", params)
        check_thread(result)
        wire.require(result["model"] == self.model)
        self.thread = result["thread"]["id"]
        self.external = relay.info["checkpoint"].get("thread_id") or self.thread
        if not restoring:
            result.update(cwd="/", runtimeWorkspaceRoots=[], modelProvider="roan")
            result["thread"].update(cwd="/", path=None, modelProvider="roan")
            await relay.output(dict(id=obj["id"], result=result))

    async def accept(self, relay, obj, kind):
        if kind == "initialize":
            return await self.initialize(relay, obj)
        wire.require(self.proc)
        if kind == "initialized":
            return
        if kind == "thread":
            return await self.open_thread(relay, obj)
        wire.require(self.thread)
        if kind == "reply":
            wire.require(obj["id"] in self.pending)
            del self.pending[obj["id"]]
            await self.write(dict(id=obj["id"], result=obj["result"]))
            return
        p = obj["params"]
        wire.require(p["threadId"] == self.external and obj["id"] not in self.calls)
        if kind == "turn":
            wire.require(not self.busy and p.get("model", self.model) == self.model
                         and p.get("effort", self.effort) == self.effort)
            self.busy = True
            self.turn, self.delta = None, {}
            self.before = self.totals
            params = dict(threadId=self.thread, input=p["input"], effort=self.effort)
        else:
            wire.require(kind == "interrupt" and self.busy and self.turn and p["turnId"] == self.turn)
            params = dict(threadId=self.thread, turnId=self.turn)
        self.calls[obj["id"]] = kind
        await self.write(dict(id=obj["id"], method=obj["method"], params=params))

    def usage(self, total):
        # app-server totals include all prior turns on this process.
        for key in ("inputTokens", "outputTokens"):
            wire.require(key in total)
        self.totals = {k: total[k] for k in USAGE if k in total}
        for k, n in self.totals.items():
            wire.require(type(n) is int and n >= self.before.get(k, 0))
        self.delta = {USAGE[k]: n - self.before.get(k, 0) for k, n in self.totals.items()}

    def meter(self):
        if getattr(self, "delta", None):
            return dict(type="turn.completed", usage=self.delta, model=self.model, reasoning_effort=self.effort)

    async def received(self, relay, obj):
        method, p = obj.get("method"), obj.get("params", {})
        if method == "error" or "error" in obj:
            raise entry.cli_error(p.get("error") or obj.get("error"))
        if not method:
            kind = self.calls.pop(obj["id"], None)
            wire.require(kind is not None)
            if kind == "turn":
                self.turn = obj["result"]["turn"]["id"]
        else:
            wire.require(not method.startswith("mcpServer/"))
            if "id" in obj:
                if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                              "item/permissions/requestApproval"):
                    # Only item/tool/call goes to the IDE. Reject native permissions immediately.
                    result = (dict(permissions={}, scope="turn") if method == "item/permissions/requestApproval"
                              else dict(decision="decline"))
                    await self.write(dict(id=obj["id"], result=result))
                    return
                wire.require(method == "item/tool/call" and self.busy and p.get("tool") in self.tools
                             and p["threadId"] == self.thread and not p.get("namespace"))
                self.pending[obj["id"]] = p["tool"]
            elif method not in NOTICES:
                return
            if "threadId" in p:
                wire.require(p["threadId"] == self.thread)
                p["threadId"] = self.external
            if method in ("item/started", "item/completed"):
                item = p["item"]
                wire.require(item["type"] in entry.CODEX_ITEMS or
                             (item["type"] == "dynamicToolCall" and item["tool"] in self.tools))
            if method == "thread/started":
                wire.require(p["thread"]["id"] == self.thread)
                p["thread"].update(id=self.external, cwd="/", path=None, modelProvider="roan")
            elif method == "turn/started":
                self.turn = p["turn"]["id"]
            elif method == "thread/tokenUsage/updated":
                self.usage(p["tokenUsage"]["total"])
            elif method == "turn/completed":
                turn = p["turn"]
                if turn.get("status") not in ("completed", "interrupted"):
                    raise entry.cli_error(turn.get("error"))
                self.busy = False
                self.pending.clear()
        await relay.output(obj)
        return method == "turn/completed"
