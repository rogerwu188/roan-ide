"""Model-facing instructions shared by the public chat entry and its locked CLI."""

BASE_PROMPT = ("You answer chat requests as a plain text assistant. You have no tools: you cannot run commands, "
               "read or write files, or access the network. If asked to, say that you cannot. "
               "Reply in the language of the user's latest question, regardless of the language of these instructions.")

VERBOSITY = "low"


def split_messages(messages: list) -> tuple[str, str]:
    """(system prompt, stdin prompt). One user message goes in as it is; a longer conversation as a transcript."""
    system = "\n\n".join([BASE_PROMPT] + [m["content"] for m in messages if m["role"] == "system"])
    talk = [m for m in messages if m["role"] != "system"]
    if len(talk) == 1:
        return system, talk[0]["content"]
    names = {"user": "User", "assistant": "Assistant"}
    lines = [f"[{names[m['role']]}]\n{m['content']}" for m in talk]
    return system, ("Below is the conversation so far. Write the assistant's next reply only, without a label.\n\n"
                    + "\n\n".join(lines))
