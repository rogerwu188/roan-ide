"""Tools on the public model entry: three caller formats -> one internal form -> what each source reads, and back.

The caller's software runs its own tools. This module only translates declarations, calls and results. It keeps nothing,
logs nothing and knows no database or network (docs/openai-entry.md, 工具调用).

Internal messages: {"role": "system" | "user" | "assistant" | "tool", "content": str, "images"?: [...],
  "tool_calls"?: [{"id", "name", "arguments"}]  (a custom tool's free text is in "arguments", with "custom": True),
  "call_id"?: str, "is_error"?: bool}            (role tool)
Names inside are wire names every source accepts; Tools.names leads back to what the caller wrote."""
import hashlib
import json
import re
import secrets
import time

from server import attach, entry_images

CHAT, MESSAGES, RESPONSES = "chat", "messages", "responses"
ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
MAX_TOOLS = 1024
BILLING = "x-anthropic-billing-header:"     # Claude Code's own version line: no instruction, and it changes with every release
PLACEHOLDER = "DeferredToolPlaceholder"     # Claude Code declares it only to keep a beta switched on
MORE = "(conversation continues)"


class Bad(ValueError):
    def __init__(self, message, code="invalid_request_error"):
        super().__init__(message)
        self.code = code


def _short(value):
    return str(value)[:60]


def _digest(text):
    return hashlib.sha256(text.encode(errors="replace")).hexdigest()


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


# ------------------------------------------------------------------ declarations

class Tools:
    """What the caller declared. `items` in order, by wire name."""

    def __init__(self):
        self.items = {}         # wire name -> {name, description, parameters, custom, format, strict}
        self.names = {}         # wire name -> (the caller's name, its namespace or None)
        self.wire = {}          # (namespace, caller's name) -> wire name
        self.ignored = []       # hosted tools the caller asked for and does not get
        self.choice = None      # {"type": "auto" | "none" | "required" | "tool", "name"?}
        self.parallel = None
        self.cache = False      # the caller marks what is worth caching
        self.inline = 0         # size of the images inside the request
        self.legacy = False     # functions / function_call instead of tools

    def name(self, name, space=None):
        """The wire name. History can name a tool that is no longer declared: the same rule, so both sides agree."""
        key = (space or None, name)
        if key not in self.wire:
            plain = name if space in (None, "", "functions") else f"{space}__{name}"
            wire = plain
            if not ID.fullmatch(wire) or wire in self.names:
                wire = re.sub(r"[^A-Za-z0-9_-]", "_", plain)[:55] + "_" + _digest(f"{space}\0{name}")[:8]
            self.wire[key] = wire
            self.names[wire] = (name, space or None)
        return self.wire[key]

    def add(self, name, description, parameters, *, space=None, custom=False, form=None, strict=None):
        if not isinstance(name, str) or not name:
            raise Bad("tools: every tool needs a name.")
        if parameters is not None and not isinstance(parameters, dict):
            raise Bad(f"tools: the parameters of {_short(name)} must be a JSON schema object.")
        schema = {k: v for k, v in (parameters or {}).items() if k != "$schema"}
        if schema.get("type") != "object":
            schema = {**schema, "type": "object"}
        if not isinstance(schema.get("properties"), dict):
            schema["properties"] = {}
        wire = self.name(name, space)
        self.items[wire] = dict(name=wire, description=description if isinstance(description, str) else "",
                                parameters=schema, custom=custom, format=form, strict=strict is True)
        if len(self.items) > MAX_TOOLS:
            raise Bad(f"tools: at most {MAX_TOOLS} tools per request.")

    def skip(self, kind):
        self.ignored.append("tools." + _short(kind))

    def declare(self, raw, shape, space=None):
        if raw is None:
            return
        if not isinstance(raw, list):
            raise Bad("tools must be a list.")
        for t in raw:
            if not isinstance(t, dict):
                raise Bad("tools: every tool must be an object.")
            kind = t.get("type")
            if shape == MESSAGES:
                if kind not in (None, "custom"):
                    self.skip(t.get("name") or kind)
                elif t.get("name") != PLACEHOLDER:
                    self.cache |= bool(t.get("cache_control"))
                    self.add(t.get("name"), t.get("description"), t.get("input_schema"), strict=t.get("strict"))
                continue
            if kind == "namespace" and shape == RESPONSES and not space:
                self.declare(t.get("tools") or [], shape, t.get("name"))
                continue
            if kind not in ("function", "custom"):
                self.skip(kind)
                continue
            d = t[kind] if shape == CHAT and isinstance(t.get(kind), dict) else t
            if kind == "function":
                self.add(d.get("name"), d.get("description"), d.get("parameters"), space=space, strict=d.get("strict"))
            else:
                form = d.get("format")
                if isinstance(form, dict) and isinstance(form.get("grammar"), dict):      # Chat nests what Responses does not
                    form = {"type": "grammar", **form["grammar"]}
                self.add(d.get("name"), d.get("description"), None, space=space, custom=True,
                         form=form if isinstance(form, dict) else None)

    def choose(self, raw, shape):
        """tool_choice in any of the three formats. Only what cannot be done is an error."""
        if raw is None:
            return
        kind = raw if isinstance(raw, str) else raw.get("type") if isinstance(raw, dict) else None
        if shape == MESSAGES:
            if isinstance(raw, dict) and raw.get("disable_parallel_tool_use") is True:
                self.parallel = False
            kind = {"any": "required"}.get(kind, kind)
        if kind in ("auto", "none"):
            self.choice = {"type": kind}
        elif kind == "required":
            if not self.items:
                raise Bad("tool_choice requires a tool call, but no usable tool is declared"
                          + (f" (ignored: {', '.join(self.ignored)})." if self.ignored else "."), "unsupported_parameter")
            self.choice = {"type": kind}
        elif kind == "allowed_tools" and isinstance(raw, dict):
            d = raw.get("allowed_tools") if isinstance(raw.get("allowed_tools"), dict) else raw
            wanted = {self._named(t) for t in d.get("tools") or [] if isinstance(t, dict)}
            self.items = {k: v for k, v in self.items.items() if k in wanted}
            self.choose("required" if d.get("mode") == "required" else "auto", shape)
        elif isinstance(raw, dict):
            wire = self._named(raw)
            if wire not in self.items:
                raise Bad(f"tool_choice: {_short(self._label(raw))} is not available on this endpoint or not declared in tools.",
                          "unsupported_parameter")
            self.choice = {"type": "tool", "name": wire}
        else:
            raise Bad("tool_choice is not valid.")

    def _label(self, raw):
        inner = raw.get(raw.get("type")) if isinstance(raw.get("type"), str) else None
        return (inner.get("name") if isinstance(inner, dict) else None) or raw.get("name") or raw.get("type")

    def _named(self, raw):
        return self.wire.get((raw.get("namespace") or None, self._label(raw)))

    def text(self):
        return "".join(t["name"] + t["description"] + dumps(t["parameters"]) + (dumps(t["format"]) if t["format"] else "")
                       for t in self.items.values())


def custom_parameters(t):
    """A free-text tool for a source that only knows JSON arguments."""
    form = t["format"] or {}
    about = "The complete input of the tool, as plain text."
    if form.get("definition"):
        about += f" It must match this {form.get('syntax') or 'lark'} grammar:\n{form['definition']}"
    return {"type": "object", "properties": {"input": {"type": "string", "description": about}}, "required": ["input"],
            "additionalProperties": False}


def function_arguments(call):
    return dumps({"input": call["arguments"]}) if call.get("custom") else call["arguments"] or "{}"


def as_object(text):
    try:
        value = json.loads(text or "{}")
    except (ValueError, RecursionError):
        return {"raw_arguments": text}
    return value if isinstance(value, dict) else {"value": value}


def as_text(text):
    """A custom tool's input out of the JSON arguments it was asked for in."""
    value = as_object(text)
    return value["input"] if isinstance(value.get("input"), str) else text


# ------------------------------------------------------------------ what the caller sends

TEXT = ("text", "input_text", "output_text")


class Reader:
    """Messages in order, every result right behind the message that asked for it."""

    def __init__(self, shape, tools):
        self.shape, self.tools = shape, tools
        self.out, self.images = [], 0
        self.open = {}         # the caller's call id -> (its message, our id)
        self.used = set()
        self.later = {}        # id(message) -> results already behind it

    def say(self, role, text, images=(), *, join=False):
        last = self.out[-1] if self.out else None
        if join and last and last["role"] == role == "assistant":
            last["content"] = "\n".join(x for x in (last["content"], text) if x)
            return last
        m = {"role": role, "content": text}
        if images:
            m["images"] = list(images)
        self.out.append(m)
        return m

    def parts(self, content, where, *, images=True, lenient=False):
        """(text, images). Lenient: an assistant's own or a tool's blocks, where an unknown one is no reason to refuse."""
        if content is None and lenient:
            return "", []
        if isinstance(content, str):
            return content, []
        if not isinstance(content, list):
            raise Bad(f"{where}.content must be text.")
        text, found = [], []
        for part in content:
            kind = part.get("type") if isinstance(part, dict) else None
            if kind in TEXT and isinstance(part.get("text"), str):
                self.tools.cache |= bool(part.get("cache_control"))
                text.append(part["text"])
            elif kind in ("image", "image_url", "input_image") and images:
                if kind == "input_image":
                    part = {"type": "image_url", "image_url": {"url": part.get("image_url")}}
                try:
                    found.append(entry_images.source(part, self.shape == MESSAGES))
                except entry_images.InvalidImage:
                    raise Bad(f"{where}.content: invalid {kind}. Use base64 or a public HTTPS URL.",
                              "unsupported_parameter") from None
                self.tools.inline += len(found[-1].get("data", ""))
                self.images += 1
                text.append(f"[Image {self.images}]")
            elif kind == "document" and isinstance(part.get("source"), dict) and part["source"].get("type") == "text":
                text.append(str(part["source"].get("data") or ""))
            elif kind == "refusal" and isinstance(part.get("refusal"), str):
                text.append(part["refusal"])
            elif kind == "tool_reference":
                text.append(f"Tool {_short(part.get('tool_name'))} is now available.")
            elif lenient:
                if kind in ("document", "input_file"):
                    text.append("[A file was attached here. This endpoint passes on text and images only.]")
            else:
                raise Bad(f"{where}.content: only text and images are supported (got {_short(kind)}).", "unsupported_parameter")
        return "\n".join(text), found

    def call(self, cid, name, arguments, *, space=None, custom=False, where):
        if not isinstance(name, str) or not name:
            raise Bad(f"{where}: a tool call needs a name.")
        if not isinstance(arguments, str):
            arguments = dumps(arguments if arguments is not None else {})
        cid = cid if isinstance(cid, str) and cid else "call_" + secrets.token_hex(12)
        mine = cid if ID.fullmatch(cid) else "call_" + _digest(cid)[:24]
        while mine in self.used:       # an id used twice in one conversation: the later result belongs to the later call
            mine = "call_" + _digest(mine)[:24]
        self.used.add(mine)
        last = self.out[-1] if self.out else None
        if not last or last["role"] != "assistant":
            last = self.say("assistant", "")
        last.setdefault("tool_calls", []).append(
            dict(id=mine, name=self.tools.name(name, space), arguments=arguments, **({"custom": True} if custom else {})))
        self.open[cid] = last, mine

    def result(self, cid, content, *, error=False, where):
        if not isinstance(cid, str) or cid not in self.open:
            raise Bad(f"{where}: no tool call with the id {_short(cid)} comes before this result.")
        asked, mine = self.open.pop(cid)
        text, images = self.parts(content, where, lenient=True)
        m = {"role": "tool", "content": text, "call_id": mine}
        if images:
            m["images"] = images
        if error:
            m["is_error"] = True
        # Something the caller slipped in between call and result goes behind the result: every source insists on it.
        at = next(i for i, x in enumerate(self.out) if x is asked) + 1
        while at < len(self.out) and self.out[at]["role"] == "tool":
            at += 1
        self.out.insert(at, m)

    def close(self):
        if self.open:
            raise Bad(f"The tool call {_short(next(iter(self.open)))} has no result. Send one result for every call.")
        # A long coding session keeps every screenshot. The newest ones count.
        left = attach.MAX_IMAGES
        for m in reversed(self.out):
            if found := m.get("images"):
                if m["role"] == "user" and self.out[-1] is m and len(found) > left:
                    raise Bad(f"At most {attach.MAX_IMAGES} images per request.")
                keep = found[max(0, len(found) - left):] if left else []
                if len(keep) < len(found):
                    m["content"] += f"\n[{len(found) - len(keep)} older image(s) left out]"
                left -= len(keep)
                if keep:
                    m["images"] = keep
                else:
                    del m["images"]
        return self.out


def read_chat(body, tools):
    r = Reader(CHAT, tools)
    legacy = 0
    waiting = {}        # legacy functions carry no ids: the name of the last call
    for i, m in enumerate(body["messages"]):
        where = f"messages[{i}]"
        role = m.get("role") if isinstance(m, dict) else None
        if role in ("system", "developer"):
            r.say("system", r.parts(m.get("content"), where, images=False)[0])
        elif role == "user":
            r.say("user", *r.parts(m.get("content"), where))
        elif role == "assistant":
            r.say("assistant", r.parts(m.get("content"), where, images=False, lenient=True)[0])
            for c in m.get("tool_calls") or []:
                if not isinstance(c, dict):
                    raise Bad(f"{where}.tool_calls must be a list of objects.")
                kind = "custom" if c.get("type") == "custom" else "function"
                f = c.get(kind) if isinstance(c.get(kind), dict) else {}
                r.call(c.get("id"), f.get("name"), f.get("input" if kind == "custom" else "arguments"),
                       custom=kind == "custom", where=where)
            if isinstance(f := m.get("function_call"), dict):
                legacy += 1
                waiting[f.get("name")] = f"fn_{legacy}"
                r.call(f"fn_{legacy}", f.get("name"), f.get("arguments"), where=where)
        elif role == "tool":
            r.result(m.get("tool_call_id"), m.get("content"), where=where)
        elif role == "function":
            r.result(waiting.pop(m.get("name"), m.get("name")), m.get("content"), where=where)
        else:
            raise Bad(f"{where}.role must be system, developer, user, assistant or tool.")
    return r.close()


def read_messages(body, tools):
    r = Reader(MESSAGES, tools)
    system = body.get("system")
    if system is not None:
        if isinstance(system, list):
            system = [b for b in system if not (isinstance(b, dict) and str(b.get("text")).startswith(BILLING))]
        text = r.parts(system, "system", images=False)[0]
        if text or not isinstance(system, list):
            r.say("system", text)
    for i, m in enumerate(body["messages"]):
        where = f"messages[{i}]"
        role = m.get("role") if isinstance(m, dict) else None
        content = m.get("content") if isinstance(m, dict) else None
        if role == "system":
            r.say("system", r.parts(content, where, images=False)[0])
        elif role == "assistant":
            blocks = content if isinstance(content, list) else []
            r.say("assistant", r.parts(content, where, images=False, lenient=True)[0])
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    r.call(b.get("id"), b.get("name"), b.get("input"), where=where)
        elif role == "user":
            results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"] if isinstance(content, list) else []
            for b in results:
                tools.cache |= bool(b.get("cache_control"))
                r.result(b.get("tool_use_id"), b.get("content"), error=b.get("is_error") is True, where=where)
            rest = [b for b in content if b not in results] if results else content
            if rest or not results:
                r.say("user", *r.parts(rest, where))
        else:
            raise Bad(f"{where}.role must be system, user or assistant.")
    return r.close()


def read_responses(body, tools):
    r = Reader(RESPONSES, tools)
    if body.get("instructions") is not None:
        r.say("system", r.parts(body["instructions"], "instructions", images=False)[0])
    items = body["input"]
    if isinstance(items, str):
        items = [{"role": "user", "content": items}]
    for i, m in enumerate(items):
        where = f"input[{i}]"
        if not isinstance(m, dict):
            raise Bad(f"{where} must be an object.")
        kind = m.get("type", "message")
        if kind == "message":
            role = m.get("role")
            if role in ("system", "developer"):
                r.say("system", r.parts(m.get("content"), where, images=False)[0])
            elif role == "user":
                r.say("user", *r.parts(m.get("content"), where))
            elif role == "assistant":
                r.say("assistant", r.parts(m.get("content"), where, images=False, lenient=True)[0], join=True)
            else:
                raise Bad(f"{where}.role must be system, developer, user or assistant.")
        elif kind in ("function_call", "custom_tool_call"):
            custom = kind == "custom_tool_call"
            r.call(m.get("call_id"), m.get("name"), m.get("input" if custom else "arguments"), space=m.get("namespace"),
                   custom=custom, where=where)
        elif kind in ("function_call_output", "custom_tool_call_output"):
            r.result(m.get("call_id"), m.get("output"), where=where)
        elif kind == "item_reference":
            raise Bad(f"{where}: item_reference is not supported, nothing is stored here. Send the items themselves.",
                      "unsupported_parameter")
        # reasoning, hosted tools' own items and kinds this version does not know carry nothing a model here could use
    return r.close()


def parse(body, shape):
    """(messages, Tools) of a validated JSON object. Tools.items can be empty."""
    tools = Tools()
    raw = body.get("input" if shape == RESPONSES else "messages")
    if shape == RESPONSES:
        for name in ("previous_response_id", "conversation"):
            if body.get(name):
                raise Bad(f"{name} is not supported, nothing is stored here. Send the whole conversation as input.",
                          "unsupported_parameter")
        if body.get("background"):
            raise Bad("background is not supported by this endpoint.", "unsupported_parameter")
        if not (isinstance(raw, str) and raw or isinstance(raw, list) and raw):
            raise Bad("input must be text or a non-empty list.")
        for item in raw if isinstance(raw, list) else ():      # Codex sends its tools in front of the conversation
            if isinstance(item, dict) and item.get("type") == "additional_tools":
                tools.declare(item.get("tools"), shape)
    elif not isinstance(raw, list) or not raw:
        raise Bad("messages must be a non-empty list.")
    tools.declare(body.get("tools"), shape)
    choice = body.get("tool_choice")
    if shape == CHAT and body.get("functions") is not None and not tools.items:
        if not isinstance(body["functions"], list):
            raise Bad("functions must be a list.")
        tools.legacy = True
        tools.declare([{"type": "function", "function": f} for f in body["functions"]], shape)
        tools.parallel = False
    if shape == CHAT and choice is None and (old := body.get("function_call")) is not None:
        choice = {"type": "function", "function": old} if isinstance(old, dict) else old
    tools.choose(choice, shape)
    if shape != MESSAGES and isinstance(body.get("parallel_tool_calls"), bool) and not tools.legacy:
        tools.parallel = body["parallel_tool_calls"]
    if shape != MESSAGES:
        tools.cache = True      # no way to say so in these formats
    read = {CHAT: read_chat, MESSAGES: read_messages, RESPONSES: read_responses}[shape]
    return read(body, tools), tools


def active(messages, tools):
    """Does this request need a source that can relay tools?"""
    return bool(tools.items) or any(m["role"] == "tool" or m.get("tool_calls") for m in messages)


def message_text(m):
    return m["content"] + "".join(c["name"] + c["arguments"] for c in m.get("tool_calls", ()))


# ------------------------------------------------------------------ what each source reads

def _data_url(im):
    return f"data:{im['media_type']};base64,{im['data']}"


def _system(messages):
    """(the instructions in front, the rest)."""
    n = next((i for i, m in enumerate(messages) if m["role"] != "system"), len(messages))
    return "\n\n".join(m["content"] for m in messages[:n] if m["content"]), messages[n:]


def reminder(text):
    """A system message in the middle stays where it is: moving it to the front would change the whole cached beginning."""
    return f"<system-reminder>\n{text}\n</system-reminder>"


def history_tools(messages, tools):
    """A conversation that used tools and now declares none: some sources refuse the calls without a declaration."""
    if tools.items:
        return list(tools.items.values())
    names = dict.fromkeys(c["name"] for m in messages for c in m.get("tool_calls", ()))
    return [dict(name=n, description="No longer available.", parameters={"type": "object", "properties": {}},
                 custom=False, format=None, strict=False) for n in names]


def claude_body(messages, tools):
    system, talk = _system(messages)
    out = []

    def put(role, blocks):
        if not blocks:
            return
        if out and out[-1]["role"] == role:
            out[-1]["content"] += blocks
        else:
            out.append({"role": role, "content": blocks})

    def words(m):
        blocks = [{"type": "text", "text": m["content"]}] if m["content"].strip() else []
        return blocks + [{"type": "image", "source": im} for im in m.get("images", ())]

    for m in talk:
        if m["role"] == "system":
            put("user", [{"type": "text", "text": reminder(m["content"])}] if m["content"].strip() else [])
        elif m["role"] == "user":
            put("user", words(m))
        elif m["role"] == "tool":
            block = {"type": "tool_result", "tool_use_id": m["call_id"], "content": words(m)}
            if m.get("is_error"):
                block["is_error"] = True
            put("user", [block])
        else:
            put("assistant", words(m) + [
                {"type": "tool_use", "id": c["id"], "name": c["name"], "input": as_object(function_arguments(c))}
                for c in m.get("tool_calls", ())])
    if not out or out[0]["role"] != "user":
        out.insert(0, {"role": "user", "content": [{"type": "text", "text": MORE}]})
    declared = [{"name": t["name"], "description": t["description"],
                 "input_schema": custom_parameters(t) if t["custom"] else t["parameters"]}
                for t in history_tools(messages, tools)]
    body = {"messages": out, "tools": declared}
    if system:
        body["system"] = [{"type": "text", "text": system}]
    choice = tools.choice or {"type": "auto"}
    if not tools.items:
        choice = {"type": "none"}
    sent = {"type": {"required": "any"}.get(choice["type"], choice["type"])}
    if choice["type"] == "tool":
        sent["name"] = choice["name"]
    if tools.parallel is False and sent["type"] != "none":
        sent["disable_parallel_tool_use"] = True
    if sent != {"type": "auto"}:
        body["tool_choice"] = sent
    if tools.cache:
        # Four marks at most. The last two user turns: this request reads what the one before it wrote.
        mark = {"type": "ephemeral"}
        turns = [m["content"][-1] for m in out if m["role"] == "user"][-2:]
        for block in [declared[-1:], body.get("system", [])[-1:], turns[:1], turns[1:]]:
            if block:
                block[0]["cache_control"] = mark
    return body


def responses_body(messages, tools):
    system, talk = _system(messages)
    items = [{"type": "message", "role": "developer", "content": [{"type": "input_text", "text": system or "Use the tools when they help."}]}]
    custom = set()

    def words(m):
        parts = [{"type": "input_text", "text": m["content"]}] if m["content"] or not m.get("images") else []
        return parts + [{"type": "input_image", "image_url": _data_url(im)} for im in m.get("images", ())]

    for m in talk:
        if m["role"] in ("system", "user"):
            items.append({"type": "message", "role": "developer" if m["role"] == "system" else "user", "content": words(m)})
        elif m["role"] == "tool":
            kind = "custom_tool_call_output" if m["call_id"] in custom else "function_call_output"
            items.append({"type": kind, "call_id": m["call_id"], "output": words(m) if m.get("images") else m["content"]})
        else:
            if m["content"]:
                items.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": m["content"]}]})
            for c in m.get("tool_calls", ()):
                if c.get("custom"):
                    custom.add(c["id"])
                    items.append({"type": "custom_tool_call", "call_id": c["id"], "name": c["name"], "input": c["arguments"]})
                else:
                    items.append({"type": "function_call", "call_id": c["id"], "name": c["name"], "arguments": c["arguments"] or "{}"})
    body = {"input": items, "store": False}
    if tools.items:
        body["tools"] = [
            {"type": "custom", "name": t["name"], "description": t["description"], **({"format": t["format"]} if t["format"] else {})}
            if t["custom"] else
            {"type": "function", "name": t["name"], "description": t["description"], "parameters": t["parameters"], "strict": t["strict"]}
            for t in tools.items.values()]
        if tools.choice:
            c = tools.choice
            body["tool_choice"] = c["type"] if c["type"] != "tool" else {
                "type": "custom" if tools.items[c["name"]]["custom"] else "function", "name": c["name"]}
        if tools.parallel is not None:
            body["parallel_tool_calls"] = tools.parallel
    return body


# Gemini wants back the signature of its own thinking with the first call of a turn. None of the three caller formats
# has a place for it. This value is the documented way to say that there is none.
UNSIGNED = {"google": {"thought_signature": "skip_thought_signature_validator"}}


def gemini_body(messages, tools):
    out, pending = [], []

    def flush():
        if pending:
            out.append({"role": "user", "content": [{"type": "text", "text": "Images returned by the tools above:"}] + [
                {"type": "image_url", "image_url": {"url": _data_url(im)}} for im in pending]})
            pending.clear()

    for m in messages:
        if m["role"] == "tool":
            out.append({"role": "tool", "tool_call_id": m["call_id"], "content": m["content"]})
            pending += m.get("images", ())
            continue
        flush()
        if m["role"] == "assistant" and m.get("tool_calls"):
            calls = [{"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": function_arguments(c)}}
                     for c in m["tool_calls"]]
            calls[0]["extra_content"] = UNSIGNED
            out.append({"role": "assistant", "content": m["content"] or None, "tool_calls": calls})
        elif m.get("images"):
            out.append({"role": m["role"], "content": [{"type": "text", "text": m["content"]}] + [
                {"type": "image_url", "image_url": {"url": _data_url(im)}} for im in m["images"]]})
        else:
            out.append({"role": m["role"], "content": m["content"]})
    flush()
    body = {"messages": out, "stream_options": {"include_usage": True}}
    if tools.items:
        body["tools"] = [{"type": "function", "function": {
            "name": t["name"], "description": t["description"],
            "parameters": custom_parameters(t) if t["custom"] else t["parameters"]}} for t in tools.items.values()]
        if c := tools.choice:
            body["tool_choice"] = c["type"] if c["type"] != "tool" else {"type": "function", "function": {"name": c["name"]}}
    return body


def worker_request(messages, tools):
    """What a station gets: names and JSON arguments only, no trace of the caller's format."""
    talk = [dict(m, tool_calls=[dict(id=c["id"], name=c["name"], arguments=function_arguments(c)) for c in m["tool_calls"]])
            if m.get("tool_calls") else m for m in messages]
    chosen = tools.choice or {"type": "auto"}
    declared = [] if chosen["type"] == "none" else [
        dict(name=t["name"], description=t["description"], parameters=custom_parameters(t) if t["custom"] else t["parameters"])
        for t in tools.items.values() if chosen["type"] != "tool" or t["name"] == chosen["name"]]
    return talk, dict(tools=declared, choice=chosen["type"], parallel=tools.parallel is not False)


# ------------------------------------------------------------------ what a source answers

class ResponseCalls:
    """Tool calls in a Responses stream or object -> the queue's events. Snapshots only add what the deltas left out."""
    KINDS = {"function_call": "arguments", "custom_tool_call": "input"}

    def __init__(self):
        self.seen = {}      # item id or output index -> [kind, length already passed on]
        self.any = False

    def _find(self, event, item):
        for key in (item.get("id") or event.get("item_id"), event.get("output_index"), item.get("call_id")):
            if key is not None and key in self.seen:
                return self.seen[key]

    def _item(self, event, item, index=None):
        kind = item.get("type")
        if kind not in self.KINDS:
            return
        known = self._find(event, item) or self.seen.get(index)
        if not known:
            known = [kind, 0]
            yield {"call": {"id": item.get("call_id") or item.get("id"), "name": item.get("name") or "",
                            "raw": kind == "custom_tool_call"}}
            self.any = True
        for key in (item.get("id"), event.get("output_index", index), item.get("call_id")):
            if key is not None:
                self.seen[key] = known
        text = item.get(self.KINDS[kind])
        if isinstance(text, str) and len(text) > known[1]:
            text, known[1] = text[known[1]:], len(text)
            yield {"args": text}

    def feed(self, event, record, final):
        kind = event.get("type")
        if final:
            output = record.get("output")
            for i, item in enumerate(output if isinstance(output, list) else ()):
                if isinstance(item, dict):
                    yield from self._item({}, item, i)
        elif kind in ("response.output_item.added", "response.output_item.done"):
            yield from self._item(event, event["item"])
        elif kind in ("response.function_call_arguments.delta", "response.custom_tool_call_input.delta"):
            known = self._find(event, {})
            if known and isinstance(event.get("delta"), str) and event["delta"]:
                known[1] += len(event["delta"])
                yield {"args": event["delta"]}


class ClaudeCalls:
    def __init__(self):
        self.any = self.inside = False

    def feed(self, event):
        kind = event.get("type")
        block = event.get("content_block")
        if kind == "content_block_start" and isinstance(block, dict):
            self.inside = block.get("type") == "tool_use"
            if self.inside:
                yield from self.block(block)
        elif kind == "content_block_delta" and self.inside and isinstance(d := event.get("delta"), dict):
            if d.get("type") == "input_json_delta" and d.get("partial_json"):
                yield {"args": d["partial_json"]}

    def block(self, block):
        self.any = True
        yield {"call": {"id": block.get("id"), "name": block.get("name") or ""}}
        if block.get("input"):
            yield {"args": dumps(block["input"])}


class ChatCalls:
    def __init__(self):
        self.any, self.index, self.last = False, None, None

    def feed(self, part):
        for n, c in enumerate(part.get("tool_calls") or ()):
            if not isinstance(c, dict):
                continue
            f = c.get("function") if isinstance(c.get("function"), dict) else {}
            index = c.get("index", n)
            # Google numbers every parallel call 0: a new id or a new name is a new call
            if f.get("name") and (index != self.index or c.get("id") != self.last):
                self.any, self.index, self.last = True, index, c.get("id")
                yield {"call": {"id": c.get("id"), "name": f["name"]}}
            if f.get("arguments"):
                yield {"args": f["arguments"]}


class Output:
    """The answer so far, in the caller's names. `add` returns the pieces a formatter can send on at once."""

    def __init__(self, tools):
        self.tools = tools
        self.items = []         # {"type": "text", "text": [..]} | {"type": "call", id, name, space, custom, "args": [..]}
        self.held = None        # a custom tool's JSON arguments until they are complete
        self.ids = set()
        self.renamed = False    # a call has another id here than at its source

    @property
    def calls(self):
        return [i for i in self.items if i["type"] == "call"]

    def text(self, text):
        if not self.items or self.items[-1]["type"] != "text":
            self.items.append({"type": "text", "text": []})
        self.items[-1]["text"].append(text)
        return [("text", text)]

    def _release(self):
        item, self.held = self.held, None
        if not item:
            return []
        text = as_text("".join(item["args"]))
        item["args"] = [text]
        return [("args", text)] if text else []

    def add(self, got):
        out = []
        if got.get("text"):
            out += self._release() + self.text(got["text"])
        if c := got.get("call"):
            out += self._release()
            name, space = self.tools.names.get(c["name"], (c["name"], None))
            declared = self.tools.items.get(c["name"], {})
            cid = c.get("id") or ""
            if not ID.fullmatch(cid) or cid in self.ids:
                cid, self.renamed = "call_" + secrets.token_hex(12), True
            self.ids.add(cid)
            item = dict(type="call", id=cid, name=name, space=space, custom=bool(declared.get("custom")), args=[])
            self.items.append(item)
            out.append(("call", item))
            if item["custom"] and not c.get("raw"):
                self.held = item
        if got.get("args") and self.calls:
            self.calls[-1]["args"].append(got["args"])
            if not self.held:
                out.append(("args", got["args"]))
        if got.get("done"):
            out += self._release()
        return out

    def size(self):
        return "".join("".join(i.get("text") or i.get("args") or ()) + i.get("name", "") for i in self.items)


# ------------------------------------------------------------------ what the caller reads

def frame(data, event=None):
    return (f"event: {event}\n" if event else "") + "data: " + json.dumps(data, ensure_ascii=False) + "\n\n"


def item_args(item):
    return "".join(item["args"]) or ("" if item["custom"] else "{}")


def chat_call(item, index=None):
    text = item_args(item)
    body = {"type": "custom", "custom": {"name": item["name"], "input": text}} if item["custom"] else {
        "type": "function", "function": {"name": item["name"], "arguments": text}}
    return ({} if index is None else {"index": index}) | {"id": item["id"], **body}


def chat_message(out):
    text = "".join("".join(i["text"]) for i in out.items if i["type"] == "text")
    m = {"role": "assistant", "content": text if text or not out.calls else None}
    if out.calls and out.tools.legacy:
        m["function_call"] = {"name": out.calls[0]["name"], "arguments": item_args(out.calls[0])}
    elif out.calls:
        m["tool_calls"] = [chat_call(i, None) for i in out.calls]
    return m


class ChatStream:
    def __init__(self, out):
        self.out, self.started, self.index, self.empty = out, False, -1, False

    def deltas(self, pieces):
        for kind, value in pieces:
            first = {} if self.started else {"role": "assistant"}
            self.started = True
            legacy = self.out.tools.legacy
            if kind == "text":
                yield first | {"content": value}
                continue
            if kind == "call":
                yield from self.close()
                self.index += 1
                self.empty = True
                self.item = value
                if legacy and self.index:
                    continue        # the old format has room for one call
                call = {"index": self.index, "id": value["id"]} | (
                    {"type": "custom", "custom": {"name": value["name"], "input": ""}} if value["custom"] else
                    {"type": "function", "function": {"name": value["name"], "arguments": ""}})
                yield first | {"content": None} | ({"function_call": call["function"]} if legacy else {"tool_calls": [call]})
            elif value:
                self.empty = False
                yield from self.args(value)

    def args(self, value):
        if self.out.tools.legacy:
            if not self.index:
                yield {"function_call": {"arguments": value}}
        else:
            part = {"custom": {"input": value}} if self.item["custom"] else {"function": {"arguments": value}}
            yield {"tool_calls": [{"index": self.index, **part}]}

    def close(self):
        """A call without parameters: the arguments are an empty object, not an empty text."""
        if self.index >= 0 and self.empty and not self.item["custom"]:
            yield from self.args("{}")
        self.empty = False


def claude_content(out):
    content = [{"type": "text", "text": "".join(i["text"])} if i["type"] == "text" else
               {"type": "tool_use", "id": i["id"], "name": i["name"], "input": as_object(item_args(i))} for i in out.items]
    return content or [{"type": "text", "text": ""}]


class MessagesStream:
    """Anthropic's events, one content block at a time."""

    def __init__(self):
        self.index, self.kind = -1, None

    def start(self, message):
        yield frame({"type": "message_start", "message": message | {"content": [], "stop_reason": None}}, "message_start")

    def _open(self, kind, block):
        yield from self.stop()
        self.index, self.kind = self.index + 1, kind
        yield frame({"type": "content_block_start", "index": self.index, "content_block": block}, "content_block_start")

    def stop(self):
        if self.kind:
            self.kind = None
            yield frame({"type": "content_block_stop", "index": self.index}, "content_block_stop")

    def _delta(self, delta):
        return frame({"type": "content_block_delta", "index": self.index, "delta": delta}, "content_block_delta")

    def pieces(self, pieces):
        for kind, value in pieces:
            if kind == "text":
                if self.kind != "text":
                    yield from self._open("text", {"type": "text", "text": ""})
                yield self._delta({"type": "text_delta", "text": value})
            elif kind == "call":
                yield from self._open("call", {"type": "tool_use", "id": value["id"], "name": value["name"], "input": {}})
            elif value:
                yield self._delta({"type": "input_json_delta", "partial_json": value})

    def finish(self, message):
        if self.index < 0:
            yield from self._open("text", {"type": "text", "text": ""})
        yield from self.stop()
        yield frame({"type": "message_delta", "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
                     "usage": message["usage"]}, "message_delta")
        yield frame({"type": "message_stop"}, "message_stop")


def response_item(item, rid, index, done=True):
    status = "completed" if done else "in_progress"
    if item["type"] == "text":
        return {"id": f"msg_{rid}_{index}", "type": "message", "role": "assistant", "status": status,
                "content": [{"type": "output_text", "text": "".join(item["text"]), "annotations": [], "logprobs": []}] if done else []}
    space = {"namespace": item["space"]} if item["space"] else {}
    if item["custom"]:
        return {"id": f"ctc_{rid}_{index}", "type": "custom_tool_call", "status": status, "call_id": item["id"],
                "name": item["name"], **space, "input": item_args(item) if done else ""}
    return {"id": f"fc_{rid}_{index}", "type": "function_call", "status": status, "call_id": item["id"],
            "name": item["name"], **space, "arguments": item_args(item) if done else ""}


def response(rid, created, model, tools, *, status="in_progress", out=None, usage=None, error=None, incomplete=None):
    items = out.items if out else []
    return {"id": "resp_" + rid, "object": "response", "created_at": created, "status": status, "background": False,
            "error": error, "incomplete_details": incomplete, "instructions": None, "max_output_tokens": None, "model": model,
            "output": [response_item(i, rid, n) for n, i in enumerate(items)],
            "parallel_tool_calls": tools.parallel is not False, "previous_response_id": None, "reasoning": None, "store": False,
            "temperature": None, "text": {"format": {"type": "text"}},
            "tool_choice": tools.choice["type"] if tools.choice and tools.choice["type"] != "tool" else "auto",
            "tools": [], "top_p": None, "truncation": "disabled", "usage": usage, "metadata": {},
            **({"completed_at": int(time.time())} if status == "completed" else {})}


class ResponsesStream:
    def __init__(self, rid, create):
        self.rid, self.create = rid, create      # create(**fields) -> the response object
        self.seq, self.index, self.item = 0, -1, None

    def emit(self, kind, **data):
        data = {"type": kind, "sequence_number": self.seq, **data}
        self.seq += 1
        return frame(data, kind)

    def start(self):
        for kind in ("response.created", "response.in_progress"):
            yield self.emit(kind, response=self.create())

    def _ref(self):
        return {"item_id": response_item(self.item, self.rid, self.index)["id"], "output_index": self.index}

    def close(self):
        if not self.item:
            return
        done, ref = response_item(self.item, self.rid, self.index), self._ref()
        if self.item["type"] == "text":
            part = done["content"][0]
            yield self.emit("response.output_text.done", **ref, content_index=0, text=part["text"], logprobs=[])
            yield self.emit("response.content_part.done", **ref, content_index=0, part=part)
        elif self.item["custom"]:
            yield self.emit("response.custom_tool_call_input.done", **ref, input=done["input"])
        else:
            yield self.emit("response.function_call_arguments.done", **ref, name=done["name"], arguments=done["arguments"])
        yield self.emit("response.output_item.done", output_index=self.index, item=done)
        self.item = None

    def _open(self, item):
        yield from self.close()
        self.index, self.item = self.index + 1, item
        yield self.emit("response.output_item.added", output_index=self.index, item=response_item(item, self.rid, self.index, False))

    def pieces(self, pieces, out):
        for kind, value in pieces:
            if kind == "text":
                if not self.item or self.item["type"] != "text":
                    yield from self._open(next(i for i in reversed(out.items) if i["type"] == "text"))
                    yield self.emit("response.content_part.added", **self._ref(), content_index=0,
                                    part={"type": "output_text", "text": "", "annotations": [], "logprobs": []})
                yield self.emit("response.output_text.delta", **self._ref(), content_index=0, delta=value, logprobs=[])
            elif kind == "call":
                yield from self._open(value)
            elif value:
                yield self.emit("response.custom_tool_call_input.delta" if self.item["custom"] else
                                "response.function_call_arguments.delta", **self._ref(), delta=value)

    def finish(self, record):
        yield from self.close()
        yield self.emit("response." + record["status"], response=record)
