"""What a locked CLI is told for a chat request with tools: the caller's conversation, tool calls and results included.

The tools belong to the caller. Their software runs them on their own computer; here they are only names and schemas."""
import re

PROMPT = (
    "You are the model behind an API. The caller's software runs the tools listed for you, on the caller's own computer, "
    "and sends you the results. Call a tool whenever it helps; its result arrives in the next message. "
    "You have no other tools and no access to the computer this session runs on. If a working directory, platform, git "
    "state or other environment is described outside the caller's own messages, it belongs to that computer, not to the "
    "caller: ignore it and never mention it. The caller's paths and instructions are in the caller's messages.")
PREFIXED = ('A tool the caller names X is listed for you as {prefix}X. They are the same tool: call it by the listed '
            'name, and use the caller\'s name X in text.')
MUST = "You must call {what} before you answer in text."
ONE = "Call at most one tool at a time."
# Codes that a second session on the same machine would only repeat.
REFUSED_EARLY = ("quota", "auth", "unsafe", "safety_provider")
# Claude Code puts a line of its own accounting before the system prompt, different in every request.
BILLING = re.compile(r"\Ax-anthropic-billing-header:[^\n]*\n*")
REMINDER = re.compile(r"\s*<system-reminder>.*</system-reminder>\s*", re.S)


def system_prompt(messages, tools, prefix=""):
    parts = [PROMPT]
    if tools["tools"]:
        if prefix:
            parts.append(PREFIXED.format(prefix=prefix))
        if tools["choice"] in ("required", "tool"):
            one = tools["tools"][0]["name"] if tools["choice"] == "tool" else None
            parts.append(MUST.format(what=f"the tool {prefix}{one}" if one else "at least one tool"))
        if not tools["parallel"]:
            parts.append(ONE)
    return "\n\n".join(parts + [x for m in messages[:front(messages)] if (x := BILLING.sub("", m["content"]))])


def front(messages):
    """How many system messages stand before the conversation."""
    return next((i for i, m in enumerate(messages) if m["role"] != "system"), len(messages))


def transcript(messages):
    """The conversation as blocks, one or more for each message: ("text", str) | ("image", source). A longer history
    repeats the blocks of a shorter one, which is what a provider's prompt cache looks for."""
    out = [("text", "Below is the conversation so far. Continue it: write the assistant's next reply, without a label, "
                    "or call a tool. Do not repeat tool calls that already have a result.")]
    names = {}
    for m in messages[front(messages):]:
        role = m["role"]
        if role == "assistant":
            if m["content"] or not m.get("tool_calls"):
                out.append(("text", "[Assistant]\n" + m["content"]))
            for c in m.get("tool_calls", ()):
                names[c["id"]] = c["name"]
                out.append(("text", f"[Assistant called the tool {c['name']}, call {c['id']}]\n{c['arguments']}"))
        elif role == "tool":
            failed = ", failed" if m.get("is_error") else ""
            out.append(("text", f"[Result of {names.get(m['call_id'], 'the tool')}, call {m['call_id']}{failed}]\n{m['content']}"))
        else:
            out.append(("text", ("[System]\n" if role == "system" else "[User]\n") + m["content"]))
        out += [("image", image) for image in m.get("images", ())]
    return out


def results(messages):
    """What a waiting session needs from the messages after its calls: {call id: {text, images, error}}. None where
    somebody said something new: that is a turn of its own, and the conversation starts over from its history."""
    out, last = {}, None
    for m in messages:
        if m["role"] == "tool":
            last = out[m["call_id"]] = dict(text=m["content"], images=list(m.get("images", ())), error=bool(m.get("is_error")))
        elif last and not m.get("images") and (m["role"] == "system" or m["role"] == "user" and REMINDER.fullmatch(m["content"])):
            last["text"] += "\n\n" + m["content"]     # a note the caller's software added beside the results
        else:
            return None
    return out or None
