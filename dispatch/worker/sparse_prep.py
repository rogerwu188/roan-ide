"""an earlier change. The default project's explicit sampleproject preparation line, outside managed repo/."""
import re
import tempfile
from pathlib import Path

from common.deployment import STATION_REPO
from worker import cleanup, git_safe, prep, sshkey

SLUG = STATION_REPO   # "" = the line is never recognised
URL = f"https://github.com/{SLUG}.git"
PATTERNS = ("/*", "!/evidence/", "!/output*/", "!*.mp4", "!*.mov", "!*.webm")
LINE = re.compile(
    r"^git clone --filter=blob:none --no-checkout "
    r"(?P<url>https://github\.com/(?ai:" + (re.escape(SLUG) if SLUG else r"(?!)") + r"(?:\.git)?))"
    + re.escape(" sampleproject && cd sampleproject && git sparse-checkout set --no-cone "
                + " ".join(f"'{p}'" for p in PATTERNS) + " && git checkout main")
    + r"(?=\r?$)", re.M)
# Reject instructions about the command. A review can also describe a read-only disk,
# references between clips, or questions unrelated to preparation.
DISCUSSION = re.compile(
    r"```|~~~|<<|\\\r?\n|示例|举例|仅供|讨论|解释|分析一下|只看|只需回答|"
    r"(?:^|\W|请|仅|限|全程|保持|严格|只做|只需|(?:本次|本单|任务|要求)[是为]?)只读|"
    r"只读(?:模式|任务|操作|审查|复审|评审|审阅|检查|核查|核对|分析|访问)|"
    r"(?:仅|只|以下|下面|原文)引用|引用[ \t]*(?:$|[:：]|如下|以下|原文|的?(?:命令|备料))|"
    r"(?:命令|备料|克隆|执行|检出|拉取|修复并提交|\b(?:command|clone|run|execute)\b)[^。！!，,；;？?\n]{0,80}[？?]|"
    r"(?:不要|禁止|严禁|不得|不许|无需|勿|不|别)\s*(?:(?:实际|真的)\s*)?(?:执行|克隆|拉取|运行|联网|备料|clone)|"
    r"\b(?:read[ -]?only|example|explain|discuss|do not|don't|dry[ -]?run)\b", re.I | re.M)
ACTION = re.compile(r"备料|执行|克隆|检出|实现|修改|修复|提交|推送|\b(?:run|execute|prepare|commit|push)\b", re.I)


def split_prefix(task: dict) -> tuple[str, str]:
    """(run instruction, optional project rules and handoff context, the caller's own text). Only the latter is the order."""
    prompt = task["prompt"]
    n = (task.get("prompt_prefix") or {}).get("chars") if isinstance(task.get("prompt_prefix"), dict) else None
    if isinstance(n, int) and not isinstance(n, bool) and 0 < n <= len(prompt):
        return prompt[:n], prompt[n:]
    return "", prompt


def match(task: dict, subdir: str, repos: list[str], capabilities=None) -> re.Match | None:
    """Use the server's project key or its validated directory on older leases."""
    scoped = subdir.startswith("projects/default/")
    if (not (task.get("preparation") or {}).get("checkout", task.get("task_type") not in ("other", "design"))
            or task.get("repo") or task.get("base_ref") or task.get("push") or task.get("resume_commit")
            or task.get("trusted") is not True or (task.get("work_subdir") and not scoped)
            or task.get("project", "default" if scoped else None) != "default"):
        return None
    prompt = split_prefix(task)[1]
    line = LINE.search(prompt)
    if not line or prompt.count("git clone") != 1:
        return None
    context = prompt[:line.start()] + prompt[line.end():]
    if (DISCUSSION.search((task.get("title") or "") + "\n" + context)
            or (context.strip() and not ACTION.search(context))
            or not any(sshkey.slug(repo.lower()) == SLUG for repo in repos)):
        return None
    # Respect a negative worker self-check. A missing or stale success never replaces ls-remote.
    access = ((capabilities or {}).get("items") or {}).get("repo_access") or {}
    checks = [v for name, v in (access.get("repos") or {}).items() if name.lower() == SLUG]
    if any(result.get("ok") is False for result in checks or [access]):
        return None
    return line


def mirror_dir(root):
    # Managed mirrors can contain other projects' refs and unpublished retry checkpoints.
    return prep.mirror_dir(root, "default:sparse:" + URL)


def _git(cwd, ctx, *args, objects=None):
    # Only worker-built argv, no shell, deploy-key fallback, hook, or git diagnostic in the prompt/log.
    env = git_safe.environment(network=args[0] in ("ls-remote", "fetch", "checkout"), fresh=args[0] == "checkout")
    caps = None
    if args[0] == "ls-remote":
        env["GIT_TRACE_PACKET"] = "1"
        caps = set()
    if objects:
        env["GIT_OBJECT_DIRECTORY"] = str(objects)
    rc, out = prep._git_once(list(args), cwd, prep.GIT_TIMEOUT, ctx, "", env, capabilities=caps)
    if rc:
        raise prep.PrepError("SPARSE_PREP", "git preparation failed")
    if caps is not None and "filter" not in caps:
        raise prep.PrepError("SPARSE_PREP", "object filtering unavailable")
    return out


def _checkout(mirror, stage, url, ctx):
    ctx.say("连接仓库")
    _git(stage, ctx, "init", "-q", "--template=", "-b", "main")
    # Always check current read access, including on a warm cache. Never try another transport.
    tip = _git(None, ctx, "ls-remote", "--exit-code", "--refs", URL, "refs/heads/main")
    if not re.fullmatch(r"[0-9a-f]{40}\trefs/heads/main", tip):
        raise prep.PrepError("SPARSE_PREP", "main unavailable")
    sha = tip[:40]
    if not mirror.exists():
        _git(stage, ctx, "init", "-q", "--template=", "--bare", "-b", "main", str(mirror))
    if not (mirror / "HEAD").is_file() or not (mirror / "objects").is_dir():
        raise prep.PrepError("SPARSE_PREP", "invalid mirror")
    from worker import mirror_history
    mirror_history.schedule(mirror, URL)
    prep.mark_used(mirror)
    # Keep old shallow tips reachable after main moves, including across a force update or GC.
    pin = "refs/runtime/sparse/" + sha
    if _git(mirror, ctx, "for-each-ref", "--format=%(objectname)", pin) != sha:
        ctx.say("拉取代码")
        _git(mirror, ctx, "fetch", "--no-tags", "--no-recurse-submodules", *prep._depth(mirror),
             "--filter=blob:none", URL, "+refs/heads/main:refs/heads/main")
        if _git(mirror, ctx, "rev-parse", "refs/heads/main") != sha:
            raise prep.PrepError("SPARSE_PREP", "main moved during fetch")
        _git(mirror, ctx, "update-ref", pin, sha)

    ctx.say("检出代码")
    _git(stage, ctx, "remote", "add", "origin", URL)
    _git(stage, ctx, "config", "remote.origin.promisor", "true")
    _git(stage, ctx, "config", "remote.origin.partialclonefilter", "blob:none")
    _git(stage, ctx, "sparse-checkout", "set", "--no-cone", *PATTERNS)
    objects = (mirror / "objects").resolve()
    # Only the worker's initial checkout writes the requested blobs to the mirror. The agent
    # inherits neither this environment nor a linked worktree. Later fetches and commits are local.
    if (mirror / "shallow").exists():
        (stage / ".git/shallow").write_bytes((mirror / "shallow").read_bytes())
    try:
        _git(stage, ctx, "update-ref", "refs/remotes/origin/main", sha, objects=objects)
    except prep.PrepError as exc:
        # A surviving pin is not sufficient when its pack has disappeared.
        # Probe only after a failure so warm hits need no additional command.
        if exc.code != "SPARSE_PREP" or not prep._git(["cat-file", "-e", sha + "^{commit}"], cwd=mirror, ctx=ctx)[0]:
            raise
        mirror_history.repair(mirror, URL, sha, ctx)
        _git(stage, ctx, "update-ref", "refs/remotes/origin/main", sha, objects=objects)
    _git(stage, ctx, "checkout", "-q", "-B", "main", "--track", "origin/main", objects=objects)
    prep.borrow_objects(mirror, stage)
    if url != URL:
        _git(stage, ctx, "remote", "set-url", "origin", url)
    (stage / ".git/ar-sparse-base").write_text(sha + "\n")
    return sha


def prepare(root: Path, workdir: Path, line: re.Match, ctx: prep.Ctx) -> str:
    """Publish only a complete checkout. Never run Git in or remove a pre-existing sampleproject directory."""
    prompt = line.string
    dest, mirror = workdir / "sampleproject", mirror_dir(root)
    if not cleanup.inside(root, workdir) or not cleanup.inside(root, mirror / "objects"):
        return prompt
    if dest.exists() or dest.is_symlink():
        # A continuing session can be on its own branch with uncommitted work. Only acknowledge
        # a checkout made by this rule. Do not run even a status command in a previous task's repo.
        marker = dest / ".git/ar-sparse-base"
        alt = dest / ".git/objects/info/alternates"
        if (cleanup.inside(root, marker) and marker.is_file() and cleanup.inside(root, alt)
                and alt.is_file() and (mirror / "objects").is_dir()
                and alt.read_text().strip() == str((mirror / "objects").resolve())):
            prep.mark_used(mirror)
            note = "已有上次备料的 sampleproject/。请 cd sampleproject 检查当前分支和本地改动，保留已有工作，无需重新克隆。"
            return prompt[:line.start()] + note + prompt[line.end():]
        return prompt
    mirror.parent.mkdir(exist_ok=True)
    with prep._held(mirror, ctx), prep.mirror_file_lock(mirror, ctx):
        if dest.exists() or dest.is_symlink():
            return prompt
        with tempfile.TemporaryDirectory(dir=workdir, prefix=".ar-sparse-") as tmp:
            stage = Path(tmp) / "sampleproject"
            stage.mkdir()
            sha = _checkout(mirror, stage, line["url"], ctx)
            if dest.exists() or dest.is_symlink():
                return prompt
            stage.rename(dest)
            prep.mark_used(mirror)
    note = f"备料已完成。请 cd sampleproject 继续，已按原规则稀疏检出 main（{sha[:12]}），无需再次克隆。"
    return prompt[:line.start()] + note + prompt[line.end():]
