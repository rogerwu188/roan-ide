"""Codex native stdio stream for workers with live output.

Stock exec --json drops text deltas. Use the same CLI's app-server, projecting
only this thread's notifications back onto the regular exec event path.
"""
import json
import re
import subprocess
from functools import lru_cache

from adapters.base import agent_env

WORKSPACE_PROFILE = 'permissions.ar_dev.extends=":workspace"'
OFFLINE_PROFILE = "permissions.ar_dev.network.enabled=false"
NEVER = 'approval_policy="never"'


@lru_cache(maxsize=16)
def supported(binary):
    try:
        version = subprocess.run([binary, "--version"], stdin=subprocess.DEVNULL, env=agent_env(),
                                 capture_output=True, text=True, timeout=10).stdout
        match = re.match(r"codex-cli (\d+)\.(\d+)", version)
        return bool(match and (int(match[1]), int(match[2])) >= (0, 174))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def command(args):
    # Keep every gateway, network, permission profile, model policy and effort -c override.
    result = [args[0], "app-server", "--stdio", "-c", NEVER]
    for i, arg in enumerate(args):
        if arg == "-c" and args[i + 1] != NEVER:
            result.extend(("-c", args[i + 1]))
        elif arg in ("--sandbox", "--model"):
            name = "sandbox_mode" if arg == "--sandbox" else "model"
            result.extend(("-c", name + "=" + json.dumps(args[i + 1])))
    return result


def project_item(item, done):
    kind = item.get("type")
    output = {"id": item.get("id")}
    if kind == "agentMessage" and done:
        return dict(output, type="agent_message", text=item.get("text", ""))
    if kind == "commandExecution":
        output.update(type="command_execution", command=item.get("command"),
                      aggregated_output=item.get("aggregatedOutput") or "", exit_code=item.get("exitCode"))
    elif kind == "fileChange":
        output.update(type="file_change", changes=[
            dict(path=c.get("path"), kind=(c.get("kind") or {}).get("type")) for c in item.get("changes", [])])
    elif kind == "mcpToolCall":
        output.update(type="mcp_tool_call", **{k: item.get(k) for k in ("server", "tool", "arguments", "result", "error")})
    elif kind == "webSearch":
        output.update(type="web_search", query=item.get("query", ""))
    elif kind == "collabAgentToolCall":
        output.update(type="collab_tool_call", tool=item.get("tool"))
    elif kind == "reasoning" and done and item.get("summary"):
        return dict(output, type="reasoning", text="\n".join(item["summary"]))
    else:
        return
    output["status"] = ("failed" if item.get("status") in ("failed", "declined") else "completed") if done else "in_progress"
    return output


def counters(total):
    # As in exec JSONL, the final cumulative receipt, never a sum of updates.
    return {re.sub(r"([A-Z])", r"_\1", k).lower(): v for k, v in total.items()
            if k.endswith("Tokens") and k != "totalTokens" and type(v) is int}


class Turn:
    def __init__(self, adapter, args, resume):
        self.adapter = adapter
        self.resume = resume
        self.thread = None
        self.usage = {}
        self.terminal = False
        self.options = {"cwd": adapter.workdir, "approvalPolicy": "never"}
        if "--sandbox" in args:
            self.options["sandbox"] = args[args.index("--sandbox") + 1]
        # The permission profile is forwarded via -c. A sandbox override would replace
        # its filesystem restrictions, but we must still check the returned sandbox.
        self.expected_sandbox = "workspace-write" if WORKSPACE_PROFILE in args else self.options.get("sandbox")
        self.offline_profile = OFFLINE_PROFILE in args
        if "--ephemeral" in args:
            self.options["ephemeral"] = True
        if adapter.requested_model:
            self.options["model"] = adapter.requested_model
        if resume:
            self.options["threadId"] = resume

    async def send(self, **obj):
        stdin = self.adapter.proc.stdin
        stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
        await stdin.drain()

    async def begin(self, prompt):
        self.prompt = prompt
        await self.send(id=1, method="initialize", params={
            "clientInfo": {"name": "agent-runtime", "version": "1"}, "capabilities": {"experimentalApi": True}})

    async def run(self):
        a = self.adapter
        try:
            async for raw in a._lines(a.proc.stdout):
                try:
                    obj = json.loads(raw)
                except (ValueError, RecursionError):
                    continue  # malformed RPC frames must never become ordinary stdout
                if isinstance(obj, dict) and await self.receive(obj):
                    self.terminal = True
                    break
            if not self.terminal:
                await a._event(dict(type="turn.failed", error={"message": "Codex stream closed before completion"}))
        except Exception as exc:
            await a._event({"type": "turn.failed", "error": {"message": "Codex RPC " + type(exc).__name__}})
        finally:
            a.proc.stdin.close()  # a stdio server exits on EOF, including after a rejected call

    async def receive(self, obj):
        a = self.adapter
        method, params = obj.get("method"), obj.get("params") or {}
        if "id" in obj:
            if method:
                # Never approve a request on behalf of the user.
                await self.send(id=obj["id"], error={"code": -32601, "message": "Non-interactive session"})
            elif "error" in obj:
                await a._event(dict(type="turn.failed", error=obj["error"]))
                return True
            elif obj["id"] == 1:
                await self.send(method="initialized")
                await self.send(id=2, method="thread/resume" if self.resume else "thread/start", params=self.options)
            elif obj["id"] == 2:
                result = obj["result"]
                self.thread = result["thread"]["id"]
                # No prompt until the CLI has confirmed the non-interactive sandbox.
                expected = {"workspace-write": "workspaceWrite", "read-only": "readOnly",
                            "danger-full-access": "dangerFullAccess"}.get(self.expected_sandbox)
                sandbox = result.get("sandbox") or {}
                if (not self.thread or self.resume and self.thread != self.resume
                        or result.get("approvalPolicy") != "never"
                        or expected and sandbox.get("type") != expected
                        or self.offline_profile and sandbox.get("networkAccess")):
                    raise ValueError("thread settings")
                await a._event(dict(type="thread.started", thread_id=self.thread))
                await self.send(id=3, method="turn/start", params={
                    "threadId": self.thread, "input": [{"type": "text", "text": self.prompt}]})
                self.prompt = None
            return
        if not self.thread or params.get("threadId") != self.thread:
            return
        if method == "turn/started":
            await a._event(dict(type="turn.started"))
        elif method == "item/agentMessage/delta":
            await a._event(obj)
        elif method in ("item/started", "item/completed"):
            if item := project_item(params["item"], method == "item/completed"):
                await a._event(dict(type=method.replace("/", "."), item=item))
        elif method == "thread/tokenUsage/updated":
            self.usage = counters(params["tokenUsage"]["total"])
        elif method == "error":
            await a._event(dict(type="error", message=(params.get("error") or {}).get("message")))
        elif method == "turn/completed":
            turn = params["turn"]
            if turn.get("status") == "completed":
                await a._event(dict(type="turn.completed", usage=self.usage))
            else:
                await a._event(dict(type="turn.failed", error=turn.get("error") or {"message": "Codex turn failed"}))
            return True
