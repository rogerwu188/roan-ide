"""Wire representations for an earlier change. No scheduler or HTTP dependencies."""
import json
from datetime import datetime

MODELS = {"auto": None, "claude-code": "claude_code", "codex": "codex"}
STATUS = {"queued": "queued", "leased": "in_progress", "running": "in_progress",
          "succeeded": "completed", "failed": "failed", "cancelled": "cancelled"}


def adapter(name):
    if isinstance(name, str):
        if name in MODELS:
            return MODELS[name]
        if name.startswith("claude-"):
            return "claude_code"
        if name.startswith(("codex-", "gpt-")):
            return "codex"
    raise ValueError("model: auto, claude-code or codex")


def error(anthropic, status, message, code=None):
    kind = {401: "authentication_error", 403: "permission_error", 404: "not_found_error",
            503: "overloaded_error" if anthropic else "server_error"}.get(
                status, "api_error" if status >= 500 else "invalid_request_error")
    info = dict(type=kind, message=message)
    if anthropic:
        return dict(type="error", error=info)
    return dict(error=dict(info, code="PROJECT_FORBIDDEN" if status == 403 else code, param=None))


def blocks(content, files=None):
    if isinstance(content, str):
        content = [dict(type="text", text=content)]
    if not isinstance(content, list):
        raise ValueError("Expected text or content blocks")
    out = []
    for b in content:
        if not isinstance(b, dict):
            raise ValueError("Invalid content block")
        if b.get("type") in ("text", "input_text", "output_text") and isinstance(b.get("text"), str):
            out.append(dict(type="input_text", text=b["text"]))
        elif files is not None and b.get("type") in ("input_file", "input_image") and isinstance(b.get("file_id"), str):
            files.append(b["file_id"])
            out.append(dict(type=b["type"], file_id=b["file_id"]))
        else:
            raise ValueError("Unsupported content block")
    return out


def prompt(body, responses=False):
    messages = body.get("input" if responses else "messages")
    if responses and isinstance(messages, str):
        messages = [dict(role="user", content=messages)]
    if not isinstance(messages, list) or not messages:
        raise ValueError("Expected non-empty input or messages")
    header = body.get("instructions" if responses else "system") or ""
    lines = [b["text"] for b in blocks(header) if b["text"]]
    files, items = [], []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") not in ("system", "developer", "user", "assistant"):
            raise ValueError("Invalid message role")
        content = blocks(msg.get("content"), files if msg["role"] == "user" or responses else None)
        items.append(dict(type="message", role=msg["role"], content=content))
        text = "\n".join(b["text"] for b in content if "text" in b)
        if text.strip():
            lines.append(text if len(messages) == 1 and msg["role"] == "user" else msg["role"] + ": " + text)
    return "\n\n".join(lines), files, items


def event_text(p):
    if not isinstance(p, dict):
        return ""
    if p.get("type") == "stream_event" and isinstance(p.get("event"), dict):
        p = p["event"]
    if p.get("type") == "item.completed":
        item = p.get("item") or {}
        if item.get("type") in ("assistant_message", "agent_message"):
            return item.get("text") or ""
    if p.get("type") == "assistant":
        return "".join(x.get("text", "") for x in p["message"]["content"] if x.get("type") == "text")
    if p.get("type") == "content_block_delta":
        return p["delta"].get("text", "")
    if isinstance(p.get("msg"), dict) and p["msg"].get("type") == "agent_message":
        return p["msg"].get("message", "")
    return ""


def epoch(ts):
    return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp())


def render(t, kind, usage, timed_out=False):
    tid, result = t["id"], t.get("result") or {}
    text = result.get("final_text") or ""
    model = (t.get("adapter") or "auto").replace("_", "-")
    status = "in_progress" if timed_out else STATUS[t["status"]]
    done = status == "completed"
    meta = dict(task_id=tid, task_type=t.get("task_type"), task_type_from=t.get("task_type_from"),
                project=t["project"], display_name=t.get("display_name"),
                session=t.get("psession") or t.get("session_key"),
                machine=t.get("worker_label") or t.get("worker_id"), executor=model,
                branch=result.get("branch"), commit_sha=result.get("commit_sha"))
    if t.get("execution_route"):
        meta.update(execution_route=t["execution_route"], route_reason=t["route_reason"])
    failure = None
    if status in ("failed", "cancelled"):
        failure = dict(code=t.get("error_code") or status, message=t.get("error_msg") or status)
    if kind == "messages":
        return dict(id="msg_" + tid, type="message", role="assistant", model=model, usage=usage,
                    content=[dict(type="text", text=text)], stop_reason="end_turn" if done else None,
                    stop_sequence=None, metadata=dict(meta, status=status), **({"error": failure} if failure else {}))
    created = epoch(t["created_at"])
    total = sum(usage.values())
    if kind == "chat":
        choice = dict(index=0, message=dict(role="assistant", content=text), finish_reason="stop" if done else None)
        return dict(id="chatcmpl-" + tid, object="chat.completion", created=created, model=model,
                    choices=[choice], metadata=meta, usage=dict(prompt_tokens=usage["input_tokens"],
                    completion_tokens=usage["output_tokens"], total_tokens=total))
    part = dict(type="output_text", text=text, annotations=[], logprobs=[])
    item = dict(id="msg_" + tid, type="message", role="assistant", content=[part],
                status="completed" if done else "incomplete" if failure else "in_progress")
    return dict(id="resp_" + tid, object="response", created_at=created, status=status, model=model,
                output=[item], usage=dict(usage, total_tokens=total), metadata=meta, error=failure,
                conversation={"id": "conv_" + tid},
                parallel_tool_calls=False, tool_choice="auto", tools=[], instructions=None, temperature=None,
                top_p=None, incomplete_details=None)


def frame(event, data):
    prefix = "event: " + event + "\n" if event else ""
    return prefix + "data: " + json.dumps(data, ensure_ascii=False) + "\n\n"


class Stream:
    def __init__(self, kind, initial):
        self.kind, self.initial, self.seq = kind, initial, 0

    def emit(self, event, **data):
        if self.kind == "responses":
            data["sequence_number"] = self.seq
            self.seq += 1
        return frame(event, dict(type=event, **data))

    def chunk(self, finish=None, **delta):
        r = self.initial
        return frame(None, dict(id=r["id"], object="chat.completion.chunk", model=r["model"],
                                created=r["created"], metadata=r["metadata"],
                                choices=[dict(index=0, delta=delta, finish_reason=finish)]))

    def start(self):
        r = self.initial
        if self.kind == "chat":
            yield self.chunk(role="assistant")
        elif self.kind == "messages":
            yield self.emit("message_start", message=dict(r, content=[], stop_reason=None))
            yield self.emit("content_block_start", index=0, content_block=dict(type="text", text=""))
        else:
            empty = dict(r, output=[], status="in_progress")
            yield self.emit("response.created", response=empty)
            yield self.emit("response.in_progress", response=empty)
            item = r["output"][0]
            yield self.emit("response.output_item.added", output_index=0, item=dict(item, content=[], status="in_progress"))
            yield self.emit("response.content_part.added", output_index=0, item_id=item["id"], content_index=0,
                            part=dict(item["content"][0], text=""))

    def delta(self, text):
        if self.kind == "chat":
            return self.chunk(content=text)
        if self.kind == "messages":
            return self.emit("content_block_delta", index=0, delta=dict(type="text_delta", text=text))
        return self.emit("response.output_text.delta", output_index=0, content_index=0, logprobs=[],
                         item_id=self.initial["output"][0]["id"], delta=text)

    def finish(self, r):
        if self.kind == "chat":
            yield self.chunk("stop")
            yield "data: [DONE]\n\n"
        elif self.kind == "messages":
            yield self.emit("content_block_stop", index=0)
            yield self.emit("message_delta", delta=dict(stop_reason=r["stop_reason"], stop_sequence=None),
                            usage=r["usage"])
            yield self.emit("message_stop")
        else:
            item = r["output"][0]
            pos = dict(item_id=item["id"], output_index=0, content_index=0)
            part = item["content"][0]
            yield self.emit("response.output_text.done", **pos, text=part["text"], logprobs=[])
            yield self.emit("response.content_part.done", **pos, part=part)
            yield self.emit("response.output_item.done", output_index=0, item=item)
            yield self.emit("response." + r["status"], response=r)
