"""Answer a fixed one-word challenge on the registered machine. Never accept user text or a project."""
import asyncio
import re
import time

from adapters.gemini import GeminiAdapter, task_settings
from common import config, machine
from worker import gemini, openai_entry as entry, probe

FEATURE = "account_test_v1"
MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}")
PROMPT = "Reply with the single word OK."


class CheckGemini(GeminiAdapter):
    def settings(self, workdir):
        settings = task_settings(workdir)
        settings["permissions"] = {"allow": [], "deny": [
            "command(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)",
            "unsandboxed(*)", "mcp(*)"]}
        return settings

    def _on_init(self, init):
        if isinstance(init, dict) and (init.get("tools") or init.get("mcp_servers")):
            self.permission_error = "tools"
        super()._on_init(init)

    def _on_step(self, step):
        if isinstance(step, dict) and (step.get("step_type") == "tool" or step.get("tool_info")):
            self.permission_error = "tools"
        super()._on_step(step)


async def check_gemini(activity, result):
    report = await asyncio.to_thread(gemini.check)
    result["probe"] = report
    activity.model = report.get("active_model")
    health = report["health"]
    if health != "ok":
        if setup := report.get("setup_code"):
            return {"usage_failed": "network", "usage_format": "old"}.get(setup, "disabled")
        return {"auth": "auth", "quota": "quota", "missing": "old", "model": "model",
                "timeout": "network"}.get(health, "failed")

    async def receive_event(kind, event):
        if event.get("type") == "turn.completed":
            u = event["usage"]
            activity.usage = {k: u[v] for k, v in (("input", "input_tokens"), ("output", "output_tokens"),
                                                   ("cache_read", "cached_input_tokens")) if v in u}

    cli = CheckGemini(receive_event)
    cli.requested_model = activity.model
    with entry.scratch() as root:
        await cli.submit(PROMPT, str(root / "run"))
        answer = await cli.result()
    activity.model = answer.get("model") or activity.model
    if answer["ok"]:
        return "ok" if valid_reply(answer.get("final_text")) else "failed"
    return {"service_disabled": "disabled", "missing": "old", "permission_settings": "old",
            "auth": "auth", "quota": "quota", "model": "model"}.get(answer["subtype"], "network")


def valid_reply(text):
    return isinstance(text, str) and text.strip().rstrip(".!。").lower() == "ok"


async def check_chat(adapter, model, activity):
    info = await asyncio.to_thread(probe.account_info, adapter)
    if info.get("base_host") or info.get("account_type") not in (None, "subscription"):
        return "disabled"  # never follow a changed local configuration to a relay or API
    binary = config.get(entry.ADAPTERS[adapter])
    messages = [dict(role="user", content=PROMPT)]
    reply = []

    async def emit(text):
        reply.append(text)

    if adapter == "codex":
        if not model:
            return "model"
        # Inspect this model's request on loopback before allowing one authenticated turn.
        try:
            locked = await entry.probe_codex(binary, only=model)
        except (ValueError, KeyError):
            return "old"  # unsupported or absent model catalog
        usage = await entry.run_codex(binary, model, messages, emit, locked["catalog"], "low", activity=activity)
    else:
        await entry.probe_claude(binary)
        usage = await entry.run_claude(binary, model, messages, emit, activity=activity)
    activity.usage = usage or activity.usage
    return "ok" if valid_reply("".join(reply)) else "failed"


def failure(exc):
    if exc.code in ("auth", "quota", "model"):
        return exc.code
    if exc.code == "silent":
        return "timeout"
    if exc.code == "unsafe" or re.search(r"unknown (option|argument|flag)|unexpected argument", str(exc), re.I):
        return "old"
    if probe.AUTH_RE.search(str(exc)):
        return "auth"
    if probe.MODEL_RE.search(str(exc)):
        return "model"
    if probe.QUOTA_RE.search(str(exc)):
        return "quota"
    if re.search(r"network|connect|timed? ?out|dns|unreachable|fetch failed|socket|ECONN", str(exc), re.I):
        return "network"
    return "failed"


async def run(worker, job):
    started = time.monotonic()
    adapter, model = job["adapter"], job.get("model")
    activity = entry.Activity()
    result = dict(worker_id=worker.worker_id, id=job["id"])
    try:
        if adapter not in worker.adapters or model and not MODEL.fullmatch(model):
            code = "disabled"
        elif machine.is_cloud_host(getattr(worker, "host", None)) and (
                adapter not in machine.CLOUD_ADAPTERS or not await asyncio.to_thread(probe.cloud_login, adapter)):
            code = "disabled"
        else:
            work = (check_gemini(activity, result) if adapter == "gemini"
                    else check_chat(adapter, model, activity))
            code = await asyncio.wait_for(work, min(59, job["seconds"]))
    except asyncio.TimeoutError:
        code = "timeout"
    except entry.EntryError as exc:
        code = failure(exc)
    except FileNotFoundError:
        code = "old"
    except OSError:
        code = "network"
    except Exception:
        code = "failed"
    model = activity.model or model
    if isinstance(model, str) and MODEL.fullmatch(model):
        result["model"] = model
    result.update(code=code, usage=activity.usage, elapsed_ms=int((time.monotonic() - started) * 1000))
    # Retry only the receipt. The generation itself is never retried.
    for delay in (0, 1, 3):
        await asyncio.sleep(delay)
        try:
            response = await worker.post("/w/account-test-result", json=result, timeout=8)
            if response.status_code < 500:
                return
        except Exception:
            pass


def receive(worker, jobs):
    control = getattr(worker, "control", None)
    if worker.stopping or (control and not control.active):
        return
    pending = worker.__dict__.setdefault("account_tests", {})

    def finished(key):
        pending.pop(key, None)
        if control:
            control.update()
        if wake := getattr(worker, "wake_if_idle", None):
            wake()

    for job in jobs:
        if job["id"] in pending or job["adapter"] not in (*entry.ADAPTERS, "gemini"):
            continue
        task = pending[job["id"]] = asyncio.create_task(run(worker, job))
        task.add_done_callback(lambda _, key=job["id"]: finished(key))
