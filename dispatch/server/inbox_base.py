"""A coding order never starts on a project's inbox branch.

An inbox branch (projects.inbox_branches) holds tickets and notes, not the program. A client that sends the branch
its local folder happens to be on (ROAN IDE up to 0.1.21) would get a checkout without code. create_task calls
switch() for every entrance: the order gets the project's default_base_ref instead, and tasks.base_replaced keeps
what was sent. Inbox tickets, orders that are not coding and orders about the inbox files stay where they are.

A continuation starts from the nearest code delivery up its chain (start_point.nearest). What an earlier turn
pushed on top of an inbox branch counts only when it changed code. A patch file or a note there does not."""
import re

from server import base_refs, code_delivery, continuation, dispatch_tools

# Files an order leaves behind when it had no program to change.
PAPER = re.compile(r"\.(?:patch|diff|md|txt)$|(?:^|/)(?:deliverables|outputs)/", re.I)
_EDIT = r"(?:修改|更新|编辑|改动|改一下|写入|写到|写进|提交到|推送到|整理|\bedit|\bupdate|\bcommit to|\bpush to|\bwrite to)"
_NOT = re.compile(r"(?:不要|不能|不得|不再|无需|禁止|别|勿|不|\bnot|\bnever|n't)\s*(?:再|直接|to\s)?\s*$", re.I)


def plain(ref):
    return (ref or "").strip().removeprefix("refs/heads/")


def branches(s, project):
    p = s.db.one("SELECT name, inbox_branches FROM projects WHERE name=?", project)
    return dispatch_tools.branches(p) if p else []


def replacement(s, project, repo):
    """The project's own default base for its own repositories; None when there is none to switch to."""
    base = s.project_baseline({"project": project, "repo": repo})
    return base if base and plain(base) not in branches(s, project) else None


def about_inbox(text, names):
    """Does the order say to change the inbox files themselves?"""
    target = "|".join([r"(?:收件箱|信箱)(?:分支|文件)", *(r"(?<![\w/-])" + re.escape(n) + r"(?![\w/-])" for n in names)])
    for m in re.finditer(_EDIT + r"[^。；;！？\n]{0,30}?(?:" + target + ")", text or "", re.I):
        if not _NOT.search(text[max(0, m.start() - 12):m.start()]):
            return True
    return False


def declared(s, t):
    """The branch an order's line was started on: a commit number inherited from its parent is looked through."""
    for p in (t, *continuation._chain(s, t)):
        ref = plain(p.get("base_ref"))
        if not code_delivery.fixed_base(ref) or p.get("base_ref_from") == "explicit":
            return ref
    return ""


def kept(s, t, names):
    """An earlier turn that was left on the inbox branch on purpose."""
    return t.get("push") in names or about_inbox(f"{t.get('title') or ''}\n{t.get('prompt') or ''}", names)


def switch(s, body, parent, explicit):
    """create_task's step, before any commit number is resolved -> (body, the base that was replaced or None)."""
    project = body.project or s.DEFAULT_PROJECT
    if (body.kind or "run") != "run" or not body.repo or body.local_snapshot:
        return body, None
    names = branches(s, project)
    sent = plain(body.base_ref)
    if not names or not sent:
        return body, None
    if sent not in names:
        same = parent and not explicit and (parent.get("repo") or "") == body.repo and body.base_ref == parent["base_ref"]
        if not same or not code_delivery.fixed_base(sent) or declared(s, parent) not in names:
            return body, None
    base = replacement(s, project, body.repo)
    if (not base or s.order_type(body, body.repo, body.push, parent) != "coding"
            or kept(s, {"title": body.title, "prompt": body.prompt, "push": body.push}, names)
            or parent and declared(s, parent) in names and kept(s, parent, names)):
        return body, None
    # A named session keeps its directory: once it has a checkout, another base would not change it.
    if body.session and s.db.one("SELECT 1 FROM tasks WHERE project=? AND psession=? AND repo=? LIMIT 1",
                                 project, body.session, body.repo):
        return body, None
    return body.model_copy(update={"base_ref": base, "base_ref_from": "project_default"}), sent


_paper: dict = {}   # (repo, base, head) -> bool. Commits never change, only a certain answer is kept.


def _only_paper(s, t, base, head):
    key = (s.normalize_repo(t["repo"]), base, head)
    if key not in _paper:
        for mirror in base_refs.mirrors(s, t["repo"]):
            names = base_refs._git(mirror, "diff-tree", "-r", "-z", "--no-renames", "--name-only", base, head)
            if names is not None:
                if len(_paper) > 1000:
                    _paper.clear()
                _paper[key] = all(PAPER.search(n) for n in names.split("\0") if n)
                break
    return _paper.get(key)


def has_code(s, t, head):
    """Is this delivery a start for the next turn? Only one made on an inbox branch is ever questioned.
    Unknown counts as no: the next turn is told the commit and nothing is lost."""
    names = branches(s, s.task_project(t))
    if declared(s, t) not in names or any(kept(s, p, names) for p in (t, *continuation._chain(s, t))):
        return True
    r = continuation.result(t)
    if isinstance(r.get("paper_only"), bool) and r.get("commit_sha") == head:
        return not r["paper_only"]
    base = r.get("base_commit")
    return code_delivery.fixed_base(base) and _only_paper(s, t, base.lower(), head.lower()) is False


def note(t):
    """In the task detail. A continuation that starts from a real delivery says that instead."""
    if t.get("base_replaced") and not t.get("start_commit"):
        return f"已改用 {t['base_ref']}（{t['base_replaced']} 是收件箱分支）"


def brief(s, t):   # i18n-skip: for the executor, not a page
    """At lease: where this turn starts, and the earlier turn's commit it does not contain."""
    if not t.get("continued_from") or not t.get("base_replaced") or t.get("start_commit"):
        return ""
    text = f"【代码起点】本轮代码来自 {t['base_ref']}。{t['base_replaced']} 是收件箱分支，不含程序代码，请勿切换过去。"
    for p in continuation._chain(s, t):
        ref = s.start_point.delivered(s, p)
        if ref:
            text += (f"前序任务 {p['id']} 的提交 {ref['commit_sha']}（分支 {ref['branch']}）不在当前代码中，"
                     "需要其中的内容时请用 git fetch 读取，并把改动直接做到当前代码里。")
            break
    return text + "\n\n"
