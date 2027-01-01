"""A pool merge is a scoped worker operation. Agents never receive the push grant.

The main branch may move at any time. Before the executor starts and again before the push, the newest main becomes
the starting point: the checkout, the comparison with main and every check that follows use that commit. Nothing
is pushed that was not merged and tested on the main branch it lands on.
"""
import asyncio
import os
import re
import shutil
import subprocess
import time

from common import machine, main_check, merge_tests, merged
from worker import git_safe, merge_names, prep

START = "merge_start_v1"
FEATURE = "merge_rounds_v1"   # starts from the newest main by itself and says why a merge was refused (merge_cause)
MAX_REDO = 5        # main moved again before the push: merged and tested anew this often, then returned
WATCH_S = 3
LOOK_S = 60         # while tests run: is it in the target branch by now?


class LeaseLost(Exception):
    """The scheduler gave a slow preparation to another machine."""


async def confirm_start(post, tid, owner, lease):
    # A late or missing prep_timing packet must never let a second machine launch.
    response = await post(f"/w/tasks/{tid}/merge-grant", {**owner, "action": "start", "sha": "", "lease": lease})
    if response.status_code == 409:
        raise LeaseLost
    response.raise_for_status()
    if response.json() != {"ok": True, "lease": lease}:
        raise ValueError("Invalid merge launch grant")


class MainMoved(Exception):
    """The remote main is no longer the commit this round merged into."""


ALREADY = "这次改动已经在主分支里，没有再合并。"


class AlreadyIn(Exception):
    """Somebody merged the delivery by hand: nothing to merge, push or release. facts goes to the server."""

    def __init__(self, facts):
        super().__init__(facts["how"])
        self.facts = facts


def landed(mirror, main, now, source, content=True):
    """Whether `now`, the newest main, has the delivery. -> the facts for the server, or None"""
    def run(*args):
        rc, out = prep._git(list(args), cwd=mirror)
        return None if rc else out

    def blob(oid):
        p = subprocess.run(["git", "cat-file", "blob", oid], cwd=mirror, env=git_safe.environment(),
                           capture_output=True, timeout=60)
        return None if p.returncode else p.stdout

    found = run("cat-file", "-e", source + "^{commit}") is not None and merged.find(run, blob, source, now, content=content)
    if not found:
        return None
    at = main_check.committed_at(lambda _, *args: run(*args), mirror, found["commit"])
    return {**found, "main": main, "source": source, "merged_at": at}


def look(mirror, checkout, job):
    """Before anything is returned. A failure to look is no answer, the original reason then stands."""
    try:
        main = target(mirror, job)
        now = prep.fetch_ref(mirror, main, branch_only=True)
        if found := landed(mirror, main, now, job["commit_sha"], content=False):
            return found
        bring(mirror, checkout, main, now, job["branch"], job["commit_sha"])
        return landed(mirror, main, now, job["commit_sha"])
    except Exception:
        return None


class Lookout:
    """Looks at the target branch while a merge order works. Only the approved commit itself counts there: the same
    content under another commit is still merged. A failure to look is no answer, the order then goes on."""

    def __init__(self, mirror, main, base, sources):
        self.mirror, self.main, self.seen, self.sources = mirror, main, base, list(sources)
        self.found = {}         # source commit -> the facts for the server
        self.all_in = asyncio.Event()       # nothing is left to test: a running turn ends
        self.on, self.lock, self.at = True, asyncio.Lock(), time.monotonic() + LOOK_S

    def _read(self):
        now = prep.fetch_ref(self.mirror, self.main, branch_only=True)
        if now != self.seen:        # a branch that was rewritten may have lost what an earlier look found
            self.found = {x: facts for x in self.sources
                          if (facts := landed(self.mirror, self.main, now, x, content=False))}
            self.seen = now

    async def look(self):
        async with self.lock:
            if self.on:
                try:
                    await asyncio.to_thread(self._read)
                except Exception:
                    pass
                self.at = time.monotonic() + LOOK_S
            return dict(self.found) if self.on else {}

    async def watch(self):
        """Called every few seconds during a turn."""
        if self.on and not self.all_in.is_set() and time.monotonic() >= self.at:
            if len(await self.look()) == len(self.sources) and self.on:
                self.all_in.set()

    def stop(self):
        """Before the push: from here on the commits are in main because this order put them there."""
        self.on = False


def refused(reason, cause="other"):
    """cause: tests | conflict | busy | push | grant | commit | other, or None when only the executor's
    own words explain why it stopped."""
    error = prep.PrepError("MERGE_REJECTED", reason)
    error.cause = cause
    raise error


def target(mirror, job):
    branch = job.get("main")
    if not branch:
        rc, value = prep._git(["symbolic-ref", "--short", "HEAD"], cwd=mirror)
        if rc:
            refused("无法确认远端主分支")
        branch = value.strip()
    if (not prep.REF_RE.fullmatch(branch) or branch.startswith(("-", "refs/", "ar/"))
            or ".." in branch or branch == job["branch"]):
        refused("主分支无效或与交付分支相同")
    return branch


def prepare(mirror, checkout, job, base, ctx=None, branch=None, fresh=False):
    """Refresh the approved refs in the worker cache and start from the newest main. -> (main branch, its commit)

    The private checkout borrows the cache's objects, so everything the merge can read is fetched here: the executor
    has no credentials. fresh: nothing has run in the checkout yet."""
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./-]*", job["branch"]) or ".." in job["branch"]:
        refused("交付分支无效")
    main = target(mirror, job)
    now = prep.fetch_ref(mirror, main, ctx, branch_only=True)
    # First, without the branch: it is often deleted once it is merged.
    if found := landed(mirror, main, now, job["commit_sha"], content=False):
        raise AlreadyIn(found)
    source = prep.fetch_ref(mirror, job["branch"], ctx, branch_only=True)
    if source != job["commit_sha"]:
        refused("提交号不一致，请核对最新提交后重新请求", "commit")
    common = bring(mirror, checkout, main, now, job["branch"], source, ctx, have=base)
    if found := landed(mirror, main, now, source):
        raise AlreadyIn(found)
    # The single-order executor merges and tests in one turn. Preview its tree before that turn.
    # With conflicts or old Git, check the delivery now and the resolved tree again in verify().
    rc, preview = prep._git(["merge-tree", "--write-tree", now, source], cwd=checkout, ctx=ctx)
    if not rc and re.fullmatch("[0-9a-f]{40}", preview):
        check_names(checkout, now, preview)
    else:
        check_names(checkout, common, source)
    if now != base:
        restart(checkout, branch, now, ctx, fresh)
    return main, now


def check_names(checkout, base, tip):
    """Read regular Python blobs only, including renames, never files through a checkout symlink."""
    rc, raw = prep._git(["diff-tree", "-r", "--raw", "-z", "--no-renames", "--no-abbrev", base, tip,
                         "--", "*.py"], cwd=checkout)
    if rc:
        refused("无法核对合并改动")
    fields = raw.split("\0")
    errors = []
    for header, path in zip(fields[::2], fields[1::2]):
        _, mode, _, oid, _ = header.split()
        if not mode.startswith("100"):
            continue
        blob = subprocess.run(["git", "cat-file", "blob", oid], cwd=checkout, env=git_safe.environment(),
                              capture_output=True, timeout=60)
        if blob.returncode:
            refused("无法核对合并改动")
        errors.extend(f"{path}:{line}: {name}" for line, name in merge_names.undefined(blob.stdout, path))
    if errors:
        refused(merge_tests.undefined(", ".join(errors)), "tests")


def bring(mirror, checkout, main, base, branch, source, ctx=None, have=None):
    """Everything a merge of source and base reads, into the cache. have: a commit whose files are there already.
    -> their common ancestor"""
    # Complete mirrors already have the ancestry. For legacy shallow mirrors
    # deepen only the two approved remote heads, keeping blobs sparse.
    with prep._locked(mirror, ctx):
        for more in (0, 64, 256, 1024, 4096):
            if more:
                if not (mirror / "shallow").exists():
                    refused("无法确认共同起点")
                rc, _ = prep._git(["fetch", "--no-tags", "--no-recurse-submodules",
                                   "--filter=blob:none", f"--deepen={more}", "origin",
                                   "refs/heads/" + main, "refs/heads/" + branch],
                                  cwd=mirror, ctx=ctx, timeout=120)
                if rc:
                    refused("无法拉取合并历史")
            rc, found = prep._git(["merge-base", "--all", base, source], cwd=mirror)
            if not rc:
                break
        else:
            refused("无法确认共同起点")
        commons = found.split()
        shallow = checkout / ".git/shallow"
        if (mirror / "shallow").exists():
            shutil.copyfile(mirror / "shallow", shallow)
        else:
            shallow.unlink(missing_ok=True)
        for commit in {base, source, *commons} - {have}:
            prep._hydrate(mirror, "origin", mirror, commit, (), ctx)
        wanted = versions(mirror, base, source, commons, ctx)
        if wanted:
            prep._fetch_blobs(mirror, "origin", prep._missing_blobs(mirror, base, wanted, ctx), ctx)
    return commons[0]


_RAW = re.compile(r"(:+)([0-7 ]+) ([0-9a-f ]+) [A-Z0-9]+\t(.*)")


def versions(mirror, base, source, commons, ctx=None):
    """Every version since the common ancestor of the files either side changed, deletions included. Files under
    evidence/ are left out of checkouts: only the versions being merged are needed there, not the ones between."""
    root = commons[0]
    if len(commons) > 1:      # a criss-cross history: Git first merges the ancestors with each other
        rc, older = prep._git(["merge-base", "--octopus", *commons], cwd=mirror)
        root = root if rc else older.split()[0]
    listings = [(["diff-tree", "-r", "--raw", "--no-abbrev", "--no-renames", common, tip], True)
                for common in commons for tip in (base, source)]
    listings.append((["-c", "log.showRoot=false", "log", "-c", "--raw", "--no-abbrev", "--no-renames", "--format=",
                      base, source, "^" + root], False))
    wanted = {}
    for args, everything in listings:
        rc, out = prep._git(args, cwd=mirror, ctx=ctx)
        if rc:
            refused("无法读取两边改过的文件")
        for line in out.splitlines():
            if not (m := _RAW.fullmatch(line)) or not everything and re.search(r'(?:^|[/"])evidence/', m[4]):
                continue
            for mode, oid in zip(m[2].split(), m[3].split()):
                if mode not in ("000000", "160000") and oid.strip("0"):   # neither absent nor a submodule
                    wanted[oid] = oid
    return wanted


def restart(checkout, branch, base, ctx=None, fresh=False):
    """repo/ at the newest main again. Ignored files (an installed node_modules) stay for the next round."""
    old = checkout.parent / BASELINE
    if old.is_symlink() or old.is_file():
        old.unlink()
    elif old.exists():
        shutil.rmtree(old)
    prep._git(["worktree", "prune", "--expire", "now"], cwd=checkout)
    for args in (["checkout", "--force", "-B", branch, base], ["clean", "-ffdq"]):
        rc, _ = prep._git(args, cwd=checkout, ctx=ctx, fresh=fresh)
        if rc:
            refused("无法把工作副本换到最新主分支")
    if prep.head(checkout) != base:
        refused("无法把工作副本换到最新主分支")


def offer_main(mirror, checkout, fix, head, ctx=None):
    """An order that repairs a refused merge starts at its own delivery. Give it the newest main to merge in, under the
    name it has everywhere else. -> (name, commit)"""
    job = {"main": fix.get("main"), "branch": fix["branch"]}
    main = target(mirror, job)
    base = prep.fetch_ref(mirror, main, ctx, branch_only=True)
    bring(mirror, checkout, main, base, fix["branch"], head, ctx, have=head)
    if fix.get("commit_sha") and (found := landed(mirror, main, base, fix["commit_sha"])):
        raise AlreadyIn(found)
    if prep._git(["update-ref", "refs/remotes/origin/" + main, base], cwd=checkout)[0]:
        refused("无法记录最新主分支")
    return main, base


def main_note(latest):
    return f"\n最新主分支 {latest[0]} 已取到本地：refs/remotes/origin/{latest[0]}，提交 {latest[1]}。" if latest else ""


def conflicted(checkout):
    """A merge is open in the checkout and has unresolved files. Read while the executor works."""
    if not (checkout / ".git/MERGE_HEAD").is_file():
        return False
    rc, files = prep._git(["ls-files", "--unmerged"], cwd=checkout)
    return not rc and bool(files.strip())


def executor_env(scratch=None):
    """Git and package tools for the executor of a merge. No credential helper, key or prompt: only the worker pushes.
    No hooks: a repository's install script may set them up, and they would run on the merge commit. No lazy
    fetch: all objects are here, and a missing one is an error at once instead of a login."""
    settings = [("credential.helper", ""), ("core.hooksPath", os.devnull), ("credential.interactive", "false")]
    count = os.environ.get("GIT_CONFIG_COUNT", "0")      # after the machine's own (URL aliases, LFS)
    count = int(count) if count.isdecimal() else 0
    env = {"GIT_CONFIG_COUNT": str(count + len(settings)), "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true",
           "SSH_ASKPASS": "true", "GCM_INTERACTIVE": "never", "GIT_SSH_COMMAND": "false", "SSH_AUTH_SOCK": "",
           "GIT_NO_LAZY_FETCH": "1", "GIT_MERGE_AUTOEDIT": "no", "GIT_EDITOR": "true"}
    for i, (key, value) in enumerate(settings, count):
        env |= {f"GIT_CONFIG_KEY_{i}": key, f"GIT_CONFIG_VALUE_{i}": value}
    if scratch:
        env |= {"npm_config_cache": f"{scratch}/npm-cache", "PIP_CACHE_DIR": f"{scratch}/pip-cache"}
    return env


INSTALL_NOTE = (
    "\n\n[合并单的依赖] 上面「不要自己安装任何包」「不要联网」指系统、共用测试环境和 Git 对象。重新生成打包产物缺依赖时，"
    "可以按仓库的锁文件装到任务目录里：npm ci（装在仓库自己的 node_modules），或先 python -m venv ../build-env，"
    "再 ../build-env/bin/pip install -r <锁文件>。不改锁文件，不装到系统里。装不了时写明缺什么、报什么错。")


def again_note(turn, main, base, source, previous):
    return (f"\n\n[第 {turn} 次合并] 上一次合并已完成，但推送前主分支 {main} 又更新了，上一次的结果没有推送。"
            f"repo/ 已换到最新主分支 {base}，main-baseline 已删除。请在这个起点上重新执行 git merge --no-ff --no-edit {source}，"
            f"重跑相关测试和主分支对照。上一次的合并提交是 {previous}，其中的冲突解法可以用 git show 参考，"
            f"但不要直接沿用，也不要合并它。结尾格式不变，对照的主分支提交号是 {base}。")


BASELINE = "main-baseline"   # the rerun checkout beside repo/. adapters/evidence.py recognizes the same name
_NEW = re.compile(r"新增失败 (?!\d+ 条$|0$|无|没有)(\S.*)")
_TOTAL = re.compile(r"原有失败 (\d{1,4}) 条，新增失败 (\d{1,4}) 条")


def named(names, limit=600):
    text = ""
    for i, name in enumerate(names):
        if text and len(text) + len(name) > limit:
            return f"{text} 等 {len(names)} 条"
        text += ("、" if i else "") + name[:limit]
    return text


def new_failures(text):
    """The executor reports its own regressions one per line. Any such line stops the merge."""
    return list(dict.fromkeys(m[1].strip() for line in (text or "").splitlines()
                              if (m := _NEW.fullmatch(line.strip()))))


def conclusion(text, base):
    """The fixed closing block: the main commit, one line per existing failure, the totals, then MERGE_READY."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    total = _TOTAL.fullmatch(lines[-2]) if len(lines) >= 4 and lines[-1] == "MERGE_READY" else None
    if not total:
        refused("有测试没过，但缺少主分支对照结论或格式不对", "tests")
    if int(total[2]):
        refused(f"合并后新增失败 {total[2]} 条", "tests")
    count = int(total[1])
    rows = lines[-2 - count:-2] if count else []
    names = [row.removeprefix("原有失败 ").strip() for row in rows if row.startswith("原有失败 ")]
    if not count or len(names) != count or len(set(names)) != count or len(lines) < count + 3:
        refused("主分支对照结论的数量和测试名对不上", "tests")
    if lines[-3 - count] != "对照主分支 " + base:
        refused("主分支对照结论不是在本次合并的主分支上做的", "tests")
    return names


def tested(result, failures=None, base="", passing=0, cut=()):
    """Names of failures main already had ([]: everything passed). Anything unproven is refused.

    The closing block is only a claim. Every name must match the failures recorded from this run's
    own test output, and must also have been recorded failing on the main branch.
    passing: recorded runs in which tests passed. One failure on main already does not undo the passes beside it.
    cut: runs whose long report was cut off before the names. The block has to name as many failures in their files.
    """
    facts = result.get("test_evidence") or {}
    counts = [facts.get(k) for k in ("passed", "failed", "blocked")]
    if facts.get("version") != 1 or any(type(n) is not int or n < 0 for n in counts):
        refused(merge_tests.UNTESTED, "untested")
    if counts[2]:
        refused(merge_tests.BLOCKED, "blocked")
    if not counts[0]:
        if not passing:
            refused(*(("相关测试没有一条通过", "tests") if counts[1] or cut else (merge_tests.UNTESTED, "untested")))
        counts[0] = facts["passed"] = passing       # the server asks for it as well
    if not counts[1] and not cut:
        return []
    names = conclusion(result.get("final_text"), base)
    failures = failures or {}
    known = all(sum(1 for n in names if not r["targets"] or any(merge_tests.within(n, t) for t in r["targets"]))
                >= r["failed"] for r in cut)
    if failures.get("runs") != counts[1] or not failures.get("complete") or not known:
        refused("没过的测试没有完整记录，无法核对主分支对照结论", "tests")
    seen, main = set(failures["names"]), set(failures["main"])
    if missing := sorted(seen - set(names)):
        refused("主分支对照结论漏列了没过的测试：" + named(missing), "tests")
    if not cut and (extra := sorted(set(names) - seen - main)):
        refused("主分支对照结论里的测试没有失败记录：" + named(extra), "tests")
    if fresh := sorted(set(names) - main):
        refused("没有这些测试在主分支上也不过的记录，按新增失败处理：" + named(fresh), "tests")
    facts["failed"] = counts[1] + len(cut)
    return names


def errors(evidence):
    """What the failed tests of a single order said. Those that main has as well are not its fault."""
    if not evidence:
        return []
    main, found = set(evidence.failures()["main"]), evidence.details()
    return merge_tests.cleaned([{"test": n, **found[n], "os": found[n].get("os") or machine.os_id()}
                                for n in sorted(found) if n not in main])


def verify_baseline(workdir, base):
    """The reruns only count on an unmodified checkout of the very commit being merged into."""
    checkout = workdir / BASELINE
    if not (checkout / ".git").exists():
        refused("没有主分支对照目录，无法核对原有失败", "tests")
    rc, head = prep._git(["rev-parse", "HEAD"], cwd=checkout)
    changed, files = prep._git(["status", "--porcelain", "--untracked-files=no"], cwd=checkout)
    if rc or changed or head.strip() != base or files.strip():
        refused("主分支对照目录不是未改动的最新主分支", "tests")


def worded(checkout, job, base, sha):
    """The same tested files as one merge commit with the release note from the server. -> its commit id"""
    message = job.get("message")
    if not message or not sha or sha == base:
        return sha
    if type(message) is not str or len(message) > 8000 or "\0" in message:
        refused("发布说明无效")
    def run(*args):
        rc, out = prep._git(list(args), cwd=checkout)
        if rc:
            refused("无法写入发布说明")
        return out.strip()
    if run("status", "--porcelain", "--untracked-files=no"):
        refused("存在未解决的冲突或未提交的改动，请核对测试版本", "conflict")
    for parent in (base, job["commit_sha"]):     # the new commit names both itself: first make sure they were merged
        if prep._git(["merge-base", "--is-ancestor", parent, sha], cwd=checkout)[0]:
            refused("合并提交未包含主分支或指定源提交")
    new = run("-c", "user.name=agent-runtime", "-c", "user.email=agent-runtime@localhost", "commit-tree",
              sha + "^{tree}", "-p", base, "-p", job["commit_sha"], "-m", message)
    run("update-ref", "HEAD", new, sha)
    return new


def verify(mirror, checkout, job, base, main, sha):
    """The merge itself, then the remote once more. MainMoved: everything holds, but on an older main."""
    # Validate ancestry from a new bare repository. No agent hooks or replacement refs.
    if not sha or sha == base:
        refused("没有生成合并提交")
    rc, changes = prep._git(["status", "--porcelain", "--untracked-files=no"], cwd=checkout)
    if rc or changes.strip():
        refused("存在未解决的冲突或未提交的改动，请核对测试版本", "conflict")
    with prep.publication(checkout) as clean:
        for parent in (base, job["commit_sha"]):
            if prep._git(["merge-base", "--is-ancestor", parent, sha], cwd=clean)[0]:
                refused("合并提交未包含主分支或指定源提交")
    check_names(checkout, base, sha)
    locks_kept(checkout, base, job["commit_sha"], sha)
    if prep.fetch_ref(mirror, job["branch"], branch_only=True) != job["commit_sha"]:
        refused("源提交已变化，请核对最新提交后重新请求", "commit")
    if prep.fetch_ref(mirror, main, branch_only=True) != base:
        raise MainMoved


LOCKS = re.compile(r"(?:^|/)(?:package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml|yarn\.lock|poetry\.lock|"
                   r"uv\.lock|Pipfile\.lock|Cargo\.lock|go\.sum|composer\.lock|Gemfile\.lock)$")


def locks_kept(checkout, base, source, sha):
    """A build may install from the lock files, never rewrite them: one that differs from both sides needs both sides
    to have changed it."""
    def blob(commit, name):
        rc, out = prep._git(["rev-parse", "--verify", "--quiet", f"{commit}:{name}"], cwd=checkout)
        return None if rc else out
    rc, out = prep._git(["diff-tree", "-r", "-z", "--name-only", "--no-renames", base, sha], cwd=checkout)
    if rc:
        refused("无法核对合并改动")
    for name in filter(LOCKS.search, out.split("\0")):
        if blob(sha, name) != blob(source, name):
            rc, common = prep._git(["merge-base", base, source], cwd=checkout)
            if rc or blob(common.split()[0], name) in (blob(base, name), blob(source, name)):
                refused(f"合并改动了锁文件 {name}，它和两边的版本都不一样", "conflict")


def after_failed_push(mirror, main, base, sha):
    """The push was refused or its answer was lost: what the remote has now decides. True: it did arrive."""
    now = prep.fetch_ref(mirror, main, branch_only=True)
    if now == sha:
        return True
    if now != base:
        raise MainMoved
    refused("主分支推送失败，请核对分支和权限", "push")


def release_prompt(steps, sha):
    return (f"本项目主分支合并提交 {sha} 已推送。只执行以下项目负责人配置的发布步骤，"
            "使用托管 repo/，不要改代码、推送或操作其他项目。核对线上实际版本完整提交号。"
            f"只有线上版本完全匹配时才在最后单独一行写 VERIFIED {sha}。失败时说明原因，勿输出凭证。\n" + steps)


def verified(turn, sha):
    return bool(turn.get("ok") and (turn.get("final_text") or "").rstrip().split("\n")[-1] == "VERIFIED " + sha)
