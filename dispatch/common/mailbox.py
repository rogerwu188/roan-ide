"""Letters that colleagues leave as text in files of a mailbox branch, and the answers written back there.

Reads and writes of a repository run on the server with its own Git access (server/letters.py). Where it has none,
a terminal runs exactly the same with the login it clones with (worker/mail_look.py).
`git(root, *args, network=False, stdin=None)` returns the output or None. A write is one ordinary commit on top of
the newest one, never forced.
"""
import hashlib
import re
from datetime import datetime, timedelta

# file with letters to us -> (who writes there, file our answer goes to)
BOXES = {"LETTERS.md": ("Member", "REPLIES.md"), "REQUESTS.md": ("Coordinator", "REQUESTS.md")}   # i18n-skip
FILES = tuple(dict.fromkeys([*BOXES, *(b[1] for b in BOXES.values())]))
US = "调度中心"   # i18n-skip
OID = re.compile("[0-9a-f]{40}")
MAX_TEXT = 100_000
MAX_REVISIONS = 400
MAX_LETTERS = 200

_TIME = r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::\d{2})?\s*(?:Z|UTC)"
# # ▶▶ MEMBER｜调度中心｜an earlier change｜2026-12-30 10:48Z｜P1
_SHEET = re.compile(rf"#\s*▶▶\s*([^｜|]+)[｜|]([^｜|]+)[｜|]([^｜|]+)[｜|]\s*{_TIME}\s*(?:[｜|].*)?")
# [问题:Coordinator→调度中心] 2026-12-30T12:08Z｜title   [答复:调度中心 an earlier change] 2026-12-25T10:12Z｜...
_NOTE = re.compile(rf"\[([^\]:：\s]{{1,8}})(?:[:：]\s*([^\]]*))?\]\s*{_TIME}\s*[｜|]?\s*(.*)")
# ## 2026-12-31T06:38Z｜Coordinator → 调度中心｜title
_HEADING = re.compile(rf"#{{1,3}}\s*{_TIME}\s*[｜|]([^｜|]+)[｜|]\s*(\S.*)")
_ROUTE = re.compile(r"(.+?)\s*(?:→|->|—>)\s*(.+)")
_NOT_LETTERS = {"通知", "收到", "答复", "完成", "进度", "已答复", "已上线", "已完成", "回复", "撤回", "更新"}   # i18n-skip
_ANSWERS = {"答复", "完成", "已答复", "已完成", "已上线", "回复"}   # i18n-skip
_FENCE = re.compile(r"\s{0,3}(```+|~~~+)")
_PATH = re.compile(r"(?<![\w/.:@~-])((?:[\w.@+-]+/)+[\w.@+-]+\.[A-Za-z0-9]{1,8})(?![\w/])", re.A)
_SPACE = re.compile(r"\s+")


def digest(text):
    return hashlib.sha256(_SPACE.sub("", text).encode()).hexdigest()[:24]


def _kind(line):
    """What starts here: ("letter" | "answer" | "other", facts), or None inside a block."""
    stripped = line.strip()
    if hit := _SHEET.fullmatch(stripped):
        sender, to, number, day, clock = (x.strip() for x in hit.groups())
        facts = dict(sender=sender, number=number, at=f"{day}T{clock}:00Z", title="")
        return ("letter" if to == US else "answer" if sender == US else "other"), facts
    if hit := _HEADING.fullmatch(stripped):
        day, clock, about, title = hit.groups()
        if route := _ROUTE.fullmatch(about.strip()):
            sender, to = (x.strip() for x in route.groups())
            facts = dict(sender=sender, number="", about=to, at=f"{day}T{clock}:00Z", title=title)
            return ("letter" if to == US else "answer" if sender == US else "other"), facts
    if hit := _NOTE.fullmatch(stripped):
        word, about, day, clock, title = (x or "" for x in hit.groups())
        facts = dict(sender="", number="", about=about.strip(), at=f"{day}T{clock}:00Z", title=title.strip())
        if word in _ANSWERS:
            return "answer", facts
        route = _ROUTE.fullmatch(about.strip())
        if word not in _NOT_LETTERS and route and route[2].strip() == US:
            facts["sender"] = route[1].strip()
            return "letter", facts
        return "other", facts
    if re.match(r"##? \S", line):      # a heading of the file itself, or a request in the format used before
        return "other", {}
    return None


def blocks(text):
    """[(kind, facts, text)] in the order of the file. Headings inside a ``` part belong to the letter."""
    out, fence = [], ""
    for line in text.replace("\r\n", "\n").split("\n"):
        mark = _FENCE.match(line)
        if fence:
            if mark and line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
            # A letter that never closes its ``` part must not swallow the ones below it.
            start = _kind(line)
            if not start or start[0] == "other":
                if out:
                    out[-1][2].append(line)
                continue
            fence = ""
        elif mark:
            fence = mark[1]
            start = None
        else:
            start = _kind(line)
            if start and start[0] == "other" and not start[1] and line.startswith("## ") and out and out[-1][3]:
                start = None           # "## …" inside a sheet that has a heading of its own
        if start:
            out.append((*start, [line], bool(_SHEET.fullmatch(line.strip()))))
        elif out:
            out[-1][2].append(line)
    return [(kind, facts, re.sub(r"(?:\n\s*(?:-{3,})?\s*)+\Z", "", "\n".join(lines)).strip())
            for kind, facts, lines, _ in out]


def _title(text):
    for line in text.split("\n")[1:]:
        if line := re.sub(r"^[#>\-*\s]+|\*\*|`", "", line).strip():
            return re.split(r"(?<=[。！？])", line)[0][:120]
    return ""


def letters(file, text):
    out = []
    for kind, facts, body in blocks(text):
        if kind != "letter":
            continue
        number = re.sub(r"^催\s*", "", facts["number"])[:80]
        title = facts["title"] or _title(body) or number
        rest = facts["title"] + body.partition("\n")[2]      # sent once more with another time only: the same letter
        out.append(dict(file=file, number=number, sender=(facts["sender"] or BOXES[file][0])[:40], at=facts["at"],
                        title=title[:200], text=body[:MAX_TEXT], hash=digest(rest),
                        paths=list(dict.fromkeys(_PATH.findall(body)))[:50]))
    return out


def answers(file, text):
    return [dict(file=file, about=(facts.get("number") or "") + " " + (facts.get("about") or ""), at=facts["at"],
                 text=body[:MAX_TEXT], hash=digest(body))
            for kind, facts, body in blocks(text) if kind == "answer"]


def _later(at, days):
    return (datetime.strptime(at[:10], "%Y-%m-%d") + timedelta(days=days)).strftime("%Y-%m-%d")


def answered_by(letter, found):
    """Whether this answer is about this letter."""
    if BOXES[letter["file"]][1] != found["file"] or found["at"] < letter["at"]:
        return False
    head = found["about"] + " " + found["text"].split("\n")[0]
    if letter["number"]:
        return bool(re.search(rf"(?<![\w-]){re.escape(letter['number'])}(?![\w-])", found["about"]))
    if letter["at"][:16] in head or letter["at"][5:16] in head:
        return True
    # One answer to several letters names them by their times: 「**12-29 06:44Z、08:05Z …**」
    day, clock = letter["at"][5:10], letter["at"][11:16]
    if letter["sender"] in found["about"] and found["at"][:10] <= _later(letter["at"], 7):
        for part in [found["text"].split("\n")[0], *re.findall(r"\*\*(.+?)\*\*", found["text"])]:
            named = ""
            for date, time in re.findall(r"(\d{2}-\d{2})[T ]|(\d{2}:\d{2})(?=Z)", part):
                named = date or named
                if time == clock and named in ("", day):
                    return True
    clean = [_SPACE.sub("", re.sub(r"[*`]", "", x)) for x in (letter["title"], head)]
    return len(clean[0]) >= 8 and clean[0][:16] in clean[1]


# ---- the branch ------------------------------------------------------------------------------------------------

def tip_of(git, root, url, branch):
    """Its newest commit; "": there is no such branch; None: the repository cannot be read."""
    ref = "refs/heads/" + branch
    out = git(root, "ls-remote", url, ref, network=True)
    if out is None:
        return None
    return next((sha for sha, name in re.findall(r"^([0-9a-f]{40})\t(\S+)$", out, re.M) if name == ref), "")


def _show(git, root, commit, file):
    """None: could not be read exactly. "": there is no such file."""
    if not (listed := git(root, "ls-tree", commit, "--", file)):
        return listed
    text = git(root, "cat-file", "blob", oid := listed.split()[2], network=True)
    # Bytes that do not survive being read as text must not be written back changed.
    return text if text is not None and (git(root, "hash-object", "--stdin", stdin=text) or "").strip() == oid else None


def read(git, root, url, branch, cursor, since, window=None):
    """Everything new since commit `cursor` (none: since that time), from every revision, so that a letter that was
    taken out of the file again is here as well. root: an empty directory. window: how far back to fetch where the
    cursor is known. -> {"tip", "letters", "answers"}; tip "" where there is no such branch; None: cannot be read."""
    tip = tip_of(git, "/", url, branch)
    if tip is None:
        return None
    if tip == (cursor or ""):
        return {"tip": tip, "letters": [], "answers": []}
    ref = "refs/heads/box"
    fetch = ("fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--filter=blob:none")
    if git(root, "init", "--bare", "--quiet", "--template=") is None:
        return None
    where = (url, f"+refs/heads/{branch}:{ref}")
    if (git(root, *fetch, "--shallow-since=" + (cursor and window or since), *where, network=True) is None
            and git(root, *fetch, "--depth=1", *where, network=True) is None):       # nothing that new
        return None
    tip = (git(root, "rev-parse", ref) or "").strip()
    if not OID.fullmatch(tip):
        return None
    scope = tip
    if cursor and git(root, "merge-base", "--is-ancestor", cursor, tip) is not None:
        scope = cursor + ".." + tip
    listed = git(root, "log", "--topo-order", "--reverse", "--full-history", "--format=%H", scope, "--", *FILES)
    if listed is None:
        return None
    commits = listed.split()[-MAX_REVISIONS:]
    if tip not in commits:
        commits.append(tip)
    found, said, blobs = {}, {}, set()
    for commit in commits:
        entries = git(root, "ls-tree", commit, "--", *FILES)
        if entries is None:
            return None
        for entry in entries.splitlines():
            meta, _, file = entry.partition("\t")
            oid = meta.split()[2]
            if (file, oid) in blobs:
                continue
            text = git(root, "cat-file", "blob", oid, network=True)
            if text is None:
                return None
            blobs.add((file, oid))
            if file in BOXES:
                for x in reversed(letters(file, text)):      # newest on top: older ones first
                    if x["at"] >= since:
                        found.setdefault((file, x["number"] or x["at"], x["hash"]), x)
            for x in answers(file, text):
                if x["at"] >= since:
                    said[(file, x["hash"])] = x
    return {"tip": tip, "letters": list(found.values())[-MAX_LETTERS:], "answers": list(said.values())[-MAX_LETTERS:]}


def safe(text):
    """An answer must not read as a letter, or as a new block of the file."""
    out, fence = [], ""
    for line in text.replace("\r\n", "\n").strip().split("\n"):
        out.append("> " + line if _kind(line) or re.fullmatch(r"\s*-{3,}\s*", line) else line)
        mark = _FENCE.match(line)
        if mark:
            fence = "" if fence and line.strip().startswith(fence) else fence or mark[1]
    return "\n".join(out + ([fence] if fence else []))


def _place(old, block):
    """On top of the newest block, below an introduction of the file."""
    lines = old.split("\n")
    at = next((i for i, line in enumerate(lines) if (hit := _kind(line)) and hit[1]), 0)
    return "\n".join([*lines[:at], block, "", *lines[at:]])


def write(git, root, url, branch, file, head, body, message):
    """Put one block on top of the file. root: an empty directory. head: its first characters, unique, so that a push
    that got through unnoticed is not repeated. -> "ok" | "same" | None"""
    if file not in FILES or git(root, "init", "--bare", "--quiet", "--template=") is None:
        return None
    ref = "refs/heads/" + branch
    for _ in range(4):
        if git(root, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--filter=blob:none", "--depth=1",
               url, ref, network=True) is None:
            return None
        tip = (git(root, "rev-parse", "FETCH_HEAD^{commit}") or "").strip()
        old = _show(git, root, tip, file) if OID.fullmatch(tip) else None
        if old is None:
            return None
        if any(line.startswith(head) for line in old.split("\n")):
            return "same"
        oid = (git(root, "hash-object", "-w", "--stdin", stdin=_place(old, head + body.strip())) or "").strip()
        if (not OID.fullmatch(oid) or git(root, "read-tree", tip) is None
                or git(root, "update-index", "--add", "--cacheinfo", "100644," + oid + "," + file) is None):
            return None
        tree = (git(root, "write-tree", "--missing-ok") or "").strip()
        commit = (git(root, "-c", "user.name=ROAN", "-c", "user.email=inbox@localhost", "commit-tree", tree, "-p", tip,
                      stdin=message) or "").strip() if OID.fullmatch(tree) else ""
        if not OID.fullmatch(commit):
            return None
        if git(root, "push", "--quiet", url, commit + ":" + ref, network="push") is not None:
            return "ok"
    return None
