"""The server cannot reach the mailbox branch itself: read it, or put an answer there, with this terminal's own login.

The work is the server's own (common/mailbox.py), in a disposable bare repository beside the orders. Only that one
branch and its few files, whatever the server asks for, and an ordinary push."""
import tempfile
from pathlib import Path

from common import mailbox
from worker import prep
from worker.main_look import git

FEATURE = "mail_look_v1"
BRANCH = "project-inbox"


def run(item, base=""):
    """{"status": "ok" | "error", and for a read "tip", "letters", "answers"}"""
    if item.get("branch") != BRANCH or item.get("kind") not in ("read", "write"):
        return {"status": "error"}
    try:
        urls = prep.clone_urls(item["repo"], base)
    except prep.PrepError:
        return {"status": "error"}
    for url in urls:
        with tempfile.TemporaryDirectory(prefix="mail-") as tmp:
            if item["kind"] == "write":
                if mailbox.write(git, Path(tmp), url, BRANCH, item["file"], item["head"], item["body"], item["message"]):
                    return {"status": "ok"}
            elif (found := mailbox.read(git, Path(tmp), url, BRANCH, item.get("cursor"), item["since"],
                                        item.get("window"))) is not None:
                return {"status": "ok", **found}
    return {"status": "error"}
