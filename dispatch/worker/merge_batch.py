"""Several approved deliveries on one candidate, see server/merge_batch.py.

The worker makes the merges itself: one merge commit for each order, on the newest main. The executor only runs tests,
part of them in test orders on other slots. What cannot be merged or fails is taken out and returned on its own, the
rest is merged and tested anew. The tree that is pushed is always the tree that was tested, on the main it lands on.

Before and after each share, and every minute in between, it looks whether a delivery came into main by another way.
That one is closed as merged and leaves the batch, the others go on from the new main.
"""
import asyncio
import re
import time

from common import machine, merge_tests
from worker import merge_job, prep

FEATURE = "merge_batch_v1"
ELSEWHERE = "merge_elsewhere_v1"     # runs single cases again that broke on another system
CLAIM_S = 60          # so long an idle machine of the other system has to begin
POLL_S = 3
WAIT_S = 20 * 60      # a test order that takes longer: its files are run here
TEST = re.compile(r"(?:.*/)?(?:test_[^/]+|[^/]+_test)\.py")
PLAIN = re.compile(r"[a-zA-Z0-9_./-]+")      # what a recorded test command can name, see adapters/evidence.py
NAME = ("-c", "user.name=agent-runtime", "-c", "user.email=agent-runtime@localhost")


class Interrupted(Exception):
    """The executor stopped or the order was cancelled. The usual end of an order reports it."""


class Landed(Exception):
    """Deliveries of this batch are in main by another way: the candidate has to be made anew without them."""


def run(checkout, *args):
    rc, out = prep._git(list(args), cwd=checkout)
    if rc:
        merge_job.refused("无法生成合并候选")
    return out.strip()


def commit(checkout, tree, parents, message):
    return run(checkout, *NAME, "commit-tree", tree, *(a for p in parents for a in ("-p", p)), "-m", message)


def fetch(mirror, checkout, member, main, base, ctx=None, have=None, content=True):
    """Everything the merge of this delivery reads. AlreadyIn or a refusal when there is nothing to merge."""
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./-]*", member["branch"]) or ".." in member["branch"]:
        merge_job.refused("交付分支无效")
    if content and (found := merge_job.landed(mirror, main, base, member["commit_sha"], content=False)):
        raise merge_job.AlreadyIn(found)
    source = prep.fetch_ref(mirror, member["branch"], ctx, branch_only=True)
    if source != member["commit_sha"]:
        merge_job.refused("提交号不一致，请核对最新提交后重新请求", "commit")
    merge_job.bring(mirror, checkout, main, base, member["branch"], source, ctx, have=have)
    if content and (found := merge_job.landed(mirror, main, base, source)):
        raise merge_job.AlreadyIn(found)


def join(checkout, member):
    """One merge commit on top of HEAD. -> it, or None: conflicts, and HEAD is as before"""
    before, source = run(checkout, "rev-parse", "HEAD"), member["commit_sha"]
    rc, _ = prep._git([*NAME, "merge", "--no-ff", "--no-edit", "-m", "merge", source], cwd=checkout)
    if rc:
        files = run(checkout, "ls-files", "--unmerged")
        run(checkout, "reset", "--hard", before)
        if not files:
            merge_job.refused("无法合并")
        return None
    message = member.get("message") or member.get("title") or "Merge " + member["branch"]
    new = commit(checkout, "HEAD^{tree}", (before, source), message)
    run(checkout, "update-ref", "HEAD", new)
    return new


def note(members):
    """The tip of a batch. Its merge commits carry the note of each order, this one lists them all. A marker in one
    order's note never speaks for the others."""
    parts = []
    for m in members:
        title, _, rest = (m.get("message") or m.get("title") or m["branch"]).partition("\n")
        parts.append(title.strip() + "\n" + rest.strip())
    text = f"合并 {len(members)} 项改动\n\n" + "\n\n".join(p.strip() for p in parts) + "\n"
    return text.replace("[skip rehearsal]", "")


def tree(checkout, commit="HEAD"):
    return run(checkout, "rev-parse", commit + "^{tree}")


def rebuild(mirror, checkout, spec, have, branch, ctx=None):
    """A test order: the leader's candidate once more, and really the same files."""
    main = merge_job.target(mirror, {"main": spec["main"], "branch": spec["members"][0]["branch"]})
    prep.fetch_ref(mirror, main, ctx, branch_only=True)
    for m in spec["members"]:
        fetch(mirror, checkout, m, main, spec["base"], ctx, have=have, content=False)
    merge_job.restart(checkout, branch, spec["base"], ctx, have == spec["base"])
    if not all(join(checkout, m) for m in spec["members"]) or tree(checkout) != spec["tree"]:
        merge_job.refused("合并候选和主单不一致")
    merge_job.check_names(checkout, spec["base"], "HEAD")
    return main, spec["base"]


def share(workdir, checkout, spec, evidence):
    """What a test order reports to the server."""
    return {**judged(workdir, checkout, evidence, spec["tests"], spec["known"], spec["base"], prep.head(checkout),
                     spec["compare"], spec.get("previous")), "tree": tree(checkout)}


def related(checkout, base, chain):
    """The test files next to these changes. -> {file: number of tests}, [orders without any]"""
    tip = chain[-1][1]
    listed = [n for n in run(checkout, "ls-tree", "-r", "-z", "--name-only", tip).split("\0")
              if TEST.fullmatch(n) and PLAIN.fullmatch(n) and (checkout / n).is_file()]
    known, tests, loose, before = set(listed), {}, [], base
    for member, sha in chain:
        changed = run(checkout, "diff-tree", "-r", "-z", "--name-only", "--no-renames", before, sha).split("\0")
        before = sha
        mine = {n for n in changed if n in known}
        stems = {re.sub(r"\.[^/]*$", "", n.rsplit("/", 1)[-1]) for n in changed if n and n not in known} - {"", "__init__"}
        for name in listed:
            if name.rsplit("/", 1)[-1][:-3] in {"test_" + s for s in stems} | {s + "_test" for s in stems}:
                mine.add(name)
        if not mine:
            near = tuple("test_" + s + "_" for s in stems)
            mine = set([n for n in listed if near and n.rsplit("/", 1)[-1].startswith(near)][:5])
        if not mine:
            loose.append(str(member.get("title") or member["branch"])[:200])
        for name in mine:
            text = (checkout / name).read_text(errors="replace")
            tests[name] = max(1, len(re.findall(r"^\s*(?:async )?def test", text, re.M)))
    return dict(sorted(tests.items())[:400]), loose


def judged(workdir, checkout, evidence, tests, known, base, sha, compare=True, previous=None):
    """merge_tests.judge(), and the files the tests ran on are still the candidate's."""
    part = merge_tests.judge(evidence, tests, known, compare, previous)
    try:
        if part["main_failed"] or part["main_passed"]:
            merge_job.verify_baseline(workdir, base)
    except prep.PrepError as exc:
        part.update(complete=False, problem=str(exc), main_failed=[], main_passed=[])
    if prep.head(checkout) != sha or run(checkout, "status", "--porcelain", "--untracked-files=no"):
        part.update(complete=False, problem=merge_tests.CHANGED)
    return part


def clean(tests, part):
    """The files of this share that ran completely and passed. Nothing else is worth keeping."""
    if not part.get("complete") and not str(part.get("problem")).startswith(merge_tests.PARTIAL):
        return []
    bad = {n.split("::")[0] for kind in ("new", "open", "existing") for n in part.get(kind) or ()}
    return [f for f in tests if f not in bad and f not in (part.get("missing") or ())]


class Batch:
    """The leader's side. post(body) asks the server about the test orders."""

    def __init__(self, job, mirror, checkout, branch, post):
        self.job, self.mirror, self.checkout, self.branch, self.post = job, mirror, checkout, branch, post
        self.members, self.results = list(job["batch"]), []
        self.chain, self.parts, self.known = [], [], {"failed": [], "passed": []}
        self.main = self.base = self.tip = self.granted = None
        self.loose, self.rounds, self.facts = [], 1, None
        self.env = None         # tests that could not start on one system and passed on another, see elsewhere()
        self.watch, self.peek_at = [], None
        self.lookout, self.moved = None, 0      # moved: how often main went on just before the push
        self.told = set()       # closed as merged on the server already
        self.done, self.kept = [], None         # finished shares of this candidate, and what still counts of the last one

    # -- the candidate

    @property
    def commits(self):
        return {m["job"]: sha for m, sha in self.chain}

    def drop(self, member, state, **facts):
        self.members = [m for m in self.members if m["job"] != member["job"]]
        self.chain = [(m, sha) for m, sha in self.chain if m["job"] != member["job"]]
        if state:
            self.results.append({"job": member["job"], "state": state, **facts})

    def build(self, have=None, ctx=None, fresh=False):
        """All members on the newest main."""
        self.main = merge_job.target(self.mirror, self.job)
        base = prep.fetch_ref(self.mirror, self.main, ctx, branch_only=True)
        if base != self.base:
            self.base, self.known = base, {"failed": [], "passed": []}
        self.chain, self.tip = [], None
        self.recall()
        for m in list(self.members):
            try:
                fetch(self.mirror, self.checkout, m, self.main, self.base, ctx, have=have)
            except merge_job.AlreadyIn as exc:
                self.drop(m, "found", found=exc.facts)
            except prep.PrepError as exc:
                # A refusal is about this delivery. Trouble reading it: it waits, and leads its own batch later.
                if m["job"] == self.job["leader"] and not hasattr(exc, "cause"):
                    raise
                self.drop(m, "returned" if hasattr(exc, "cause") else None, cause=getattr(exc, "cause", None),
                          reason=str(exc)[:600])
        merge_job.restart(self.checkout, self.branch, self.base, ctx, fresh and have == self.base)
        for m in list(self.members):
            if sha := join(self.checkout, m):
                before = self.chain[-1][1] if self.chain else self.base
                try:
                    merge_job.check_names(self.checkout, before, sha)
                except prep.PrepError as exc:
                    if getattr(exc, "cause", None) != "tests":
                        raise
                    self.drop(m, "returned", cause="tests", reason=str(exc)[:600], text=str(exc)[:3000])
                    merge_job.restart(self.checkout, self.branch, before)
                    continue
                self.chain.append((m, sha))
            else:
                self.drop(m, "returned", cause="conflict", reason="和最新主分支或同批先合入的改动有冲突")
        if self.chain:
            self.tip = self.chain[-1][1]
            if len(self.chain) > 1:
                self.tip = commit(self.checkout, self.tip + "^{tree}", (self.base, self.tip), note([m for m, _ in self.chain]))
                run(self.checkout, "update-ref", "HEAD", self.tip)

    def recall(self):
        """Main was rewritten and has lost a delivery that nobody has closed yet: it is merged like the others."""
        for r in [r for r in self.results if r["state"] == "found" and r["job"] not in self.told]:
            m = next(m for m in self.job["batch"] if m["job"] == r["job"])
            if not merge_job.landed(self.mirror, self.main, self.base, m["commit_sha"], r["found"]["how"] != "ancestor"):
                self.results.remove(r)
                self.members = [x for x in self.job["batch"] if x is m or x in self.members]

    async def look(self):
        """Raises Landed when a delivery of this candidate is in main by another way."""
        if self.lookout and await self.lookout.look():
            raise Landed

    async def leave(self):
        """What is in main is closed as merged now, and its tests end. The leader's own order goes on for the others."""
        found = {m["job"]: self.lookout.found[m["commit_sha"]] for m, _ in self.chain
                 if m["commit_sha"] in self.lookout.found}
        tested, files = await asyncio.to_thread(tree, self.checkout, self.tip), {}
        for tests, part in self.done:
            files |= dict.fromkeys(clean(tests, part))
        whole = bool(self.done) and self.done[0][1]["complete"] and not self.done[0][1]["failed"]
        self.kept = dict(tree=tested, files=files, loose=self.loose if whole else [],
                         not_run=sorted({n for _, p in self.done for n in p.get("not_run") or ()}))
        self.lookout.stop()
        for m, _ in list(self.chain):
            if m["job"] in found:
                self.drop(m, "found", found=found[m["job"]])
        try:
            self.told |= set((await self.ask(action="landed", landed=found))["closed"])
        except prep.PrepError:
            raise
        except Exception:
            pass        # an older server, or it restarts: the result of this order says the same

    async def prepare(self, have, ctx):
        """False: nothing can be merged by machine. The leader then goes the way of a single order: its executor
        resolves the conflict, or the reason it cannot be merged is found once more and reported."""
        await asyncio.to_thread(self.build, have, ctx, True)
        if not self.chain:
            leader = self.job["leader"]
            if (failed := self.result(leader)) and failed.get("cause") == "tests":
                merge_job.refused(failed["reason"], "tests")
            self.results = [r for r in self.results if r["job"] != leader]
            return False
        await self.start()
        return True

    # -- the tests

    async def ask(self, **body):
        r = await self.post({"base": self.base, "main": self.main, **body})
        if r.status_code == 409:
            merge_job.refused("合并授权已失效", "grant")
        r.raise_for_status()
        return r.json()

    async def order(self, parts, split):
        """parts[0] is run here. Without an answer from the server everything is."""
        self.watch, self.peek_at = [], None
        alone = [{**p, "id": None, "tests": sorted(p["tests"])} for p in parts]
        if not any(p["tests"] for p in parts):
            try:
                self.known = await self.ask(action="known")
            except prep.PrepError:
                raise
            except Exception:
                pass
            return alone
        try:
            got = await self.ask(action="start", parts=parts, split=split)
        except prep.PrepError:
            raise
        except Exception:
            return alone
        if "parts" not in got:      # a member may not be merged any more: the push finds out and leaves it out
            return alone
        self.known = got["known"]
        self.watch = [p["id"] for p in got["parts"] if p["id"]]
        self.peek_at = time.monotonic() + merge_tests.SLOW_S if len(self.watch) > 1 else None
        return got["parts"]

    async def monitor(self):
        """Let an idle machine take a slow share even while the leader is still running its own tests."""
        if self.lookout:
            await self.lookout.watch()
        if self.peek_at and time.monotonic() >= self.peek_at:
            try:
                await self.ask(action="status", watch=self.watch)
            except Exception:
                pass  # others() still checks the lease and all results

    async def start(self):
        """Test this candidate. What passed on exactly the same files before stays valid."""
        tests, self.loose = await asyncio.to_thread(related, self.checkout, self.base, self.chain)
        self.lookout = merge_job.Lookout(self.mirror, self.main, self.base, [m["commit_sha"] for m, _ in self.chain])
        self.done, kept, self.kept = [], self.kept, None
        if kept and kept["tree"] == await asyncio.to_thread(tree, self.checkout):
            files = [f for f in tests if f in kept["files"]]
            tests = {f: n for f, n in tests.items() if f not in kept["files"]}
            loose = [x for x in self.loose if x not in kept["loose"]]
            passed = len(files) + len(self.loose) - len(loose)
            self.loose = loose
            if passed:
                self.done = [(files, dict(complete=True, problem=None, passed=passed, failed=0, new=[], open=[],
                                          existing=[], missing=[], not_run=kept["not_run"]))]
            if passed and not tests and not loose:      # nothing is left to run
                self.parts = []
                return
        self.parts = await self.order([dict(jobs=list(self.commits), tree=await asyncio.to_thread(tree, self.checkout),
                                            tests=tests, compare=True)], True)

    @property
    def text(self):
        return merge_tests.prompt(self.parts[0]["tests"], self.base, self.known, True, self.loose)

    async def here(self, io, tests, sha, compare, evidence=None, loose=(), previous=None, until=None):
        """Run these files in this checkout. What the first turn leaves open is asked for once more, and only that.
        previous: the partial result of this share from another slot."""
        def judge(facts):
            return judged(self.checkout.parent, self.checkout, facts, tests, self.known, self.base, sha, compare, previous)

        why, left, before, part = "", previous, None, None
        # A receipt without a collection can need one turn to list cases before we can name the gaps.
        for attempt in range(3):
            if evidence is None:
                if (await asyncio.to_thread(prep.head, self.checkout) != sha or await asyncio.to_thread(
                        run, self.checkout, "status", "--porcelain", "--untracked-files=no")):
                    await asyncio.to_thread(merge_job.restart, self.checkout, self.branch, sha)
                if until and until.done():
                    return until.result()
                if part and sha == self.tip:
                    self.done.append((tests, part))
                await self.look()
                if part and sha == self.tip:
                    self.done.pop()
                text = merge_tests.prompt(tests, self.base, self.known, compare, loose, left) + why
                evidence = await io.turn(text, until=until) if until else await io.turn(text)
                if until and until.done():
                    return until.result()
                if evidence is None:
                    if self.lookout and self.lookout.all_in.is_set() and not io.interrupted():
                        raise Landed
                    raise Interrupted
                if before:
                    evidence.join(before)
            part = await asyncio.to_thread(judge, evidence)
            if part["main_failed"] or part["main_passed"]:
                for kind in ("failed", "passed"):
                    self.known[kind] = sorted({*self.known[kind], *part["main_" + kind]})
                try:
                    await self.ask(action="known", failed=part["main_failed"][:500], passed=part["main_passed"][:500])
                except Exception:
                    pass    # only saves the next one a rerun
            # Files that cannot be read end a run before the others in it had their turn: go on with those.
            early = compare and part["undone"] and set(part["new"]) <= set(part["setup"])
            if part["complete"] or part["new"] and not early:
                break
            if attempt and not (left and set(left["unlisted"]).intersection(part["lacking"])):
                break
            before, left = None, previous
            if part["problem"].startswith(merge_tests.PARTIAL):
                before, left, why = evidence, part, ""
            else:
                why = f"\n上一次的结果不能用：{part['problem']}。请按要求重新跑一遍。"   # i18n-skip
            evidence = None
        return part

    async def original(self, p, wait=True):
        """Watch the original while the leader runs a second copy. A partial result cannot win."""
        while True:
            try:
                rows = (await self.ask(action="status", watch=[p["id"]]))["parts"]
                for r in rows:
                    part = r.get("part")
                    if r["id"] == p["id"] and merge_tests.decisive(part, p["tree"]):
                        return part
            except prep.PrepError:
                raise
            except Exception:
                pass
            if not wait:
                return None
            await asyncio.sleep(POLL_S)

    async def local(self, io, p, sha):
        until = asyncio.create_task(self.original(p)) if p.get("race") else None
        try:
            result = await self.here(io, p["tests"], sha, p["compare"], previous=p.get("previous"), until=until)
            if until:
                # Include a result received by the server between the last poll and our own completion.
                if until.done():
                    return until.result()
                return await self.original(p, wait=False) or result
            return result
        finally:
            if until:
                until.cancel()  # only the status poll

    async def others(self, parts, io, claim=0):
        """The shares on other slots. -> [(share, result or None: to be run here)]. Nobody waits for a free slot: what
        has not begun is taken back, after `claim` seconds."""
        self.peek_at = None
        open_, out, begun = {p["id"]: p for p in parts if p["id"]}, [(p, None) for p in parts if not p["id"]], False
        claim += time.monotonic()
        until = time.monotonic() + WAIT_S
        while open_:
            if io.interrupted():
                raise Interrupted
            try:
                back = not begun and time.monotonic() >= claim
                states = {r["id"]: r for r in (await self.ask(action="withdraw" if back else "status", watch=self.watch))["parts"]}
                begun = begun or back
                for tid, p in list(open_.items()):
                    r = states.get(tid) or {"status": "cancelled"}
                    if r["status"] == "local" or r.get("race"):
                        open_[tid] = p = dict(p, race=True)
                    if r["status"] not in ("queued", "leased", "running"):
                        part = r.get("part")
                        good = merge_tests.decisive(part, p["tree"])
                        if (not good and isinstance(part, dict) and part.get("tree") == p["tree"]
                                and "undone" in part and str(part.get("problem")).startswith(merge_tests.PARTIAL)):
                            p = dict(p, previous=part)
                        open_.pop(tid)
                        out.append((p, part if good else None))
            except prep.PrepError:
                raise
            except Exception:
                pass        # the server restarts: ask again
            if time.monotonic() > until:
                out += [(p, None) for p in open_.values()]
                open_.clear()
                break
            if open_:
                io.tick()
                if self.lookout and (self.lookout.found or time.monotonic() >= self.lookout.at
                                     and await self.lookout.look()):
                    break       # the caller looks as well and stops there, with what is done so far
                if any(part is None for _, part in out):
                    break       # work to do meanwhile
                await asyncio.sleep(POLL_S)
        return out, list(open_.values())

    async def check(self, evidence, io):
        """All shares together. -> the parts, each with its files"""
        if self.parts:
            first = self.parts[0]["tests"]
            self.done.append((first, await self.here(io, first, self.tip, True, evidence, self.loose)))
        await self.look()
        rest = self.parts[1:]
        while rest:
            got, rest = await self.others(rest, io)
            self.done += [(p["tests"], part) for p, part in got if part]
            await self.look()
            for p, part in got:
                if not part:
                    self.done.append((p["tests"], await self.local(io, p, self.tip)))
                    await self.look()
        return self.done

    async def blame(self, bad, names, unclear, io):
        """Which order breaks these files? Each one alone on main, at the same time. -> {job: reason}, and in
        self.why the errors behind it"""
        guilty, parts, sole, self.why = {}, [], {}, {}
        for m, _ in reversed(self.chain):      # the first one last: its files stay in the checkout for the run here
            await asyncio.to_thread(merge_job.restart, self.checkout, self.branch, self.base)
            sha = await asyncio.to_thread(join, self.checkout, m)
            files = {f: n for f, n in bad.items() if sha and (self.checkout / f).is_file()}
            if not sha:
                guilty[m["job"]] = "单独合到最新主分支时有冲突"
            elif files:
                try:
                    await asyncio.to_thread(merge_job.check_names, self.checkout, self.base, sha)
                except prep.PrepError as exc:
                    if getattr(exc, "cause", None) != "tests":
                        raise
                    guilty[m["job"]] = str(exc)
                    continue
                sole[m["job"]] = sha
                parts.insert(0, dict(jobs=[m["job"]], tree=await asyncio.to_thread(tree, self.checkout), tests=files,
                                     compare=False))
        rest = await self.order(parts, False) if parts else []
        seen = {}

        def look(p, part):
            seen[p["jobs"][0]] = set(part["new"])
            self.why[p["jobs"][0]] = part.get("errors") or []
            if not part["complete"]:
                guilty[p["jobs"][0]] = part["problem"]

        mine, rest = rest[:1], rest[1:]
        while mine or rest:
            for p in mine:
                look(p, await self.local(io, p, sole[p["jobs"][0]]))
            await self.look()
            got, rest = await self.others(rest, io) if rest else ([], [])
            await self.look()
            for p, part in got:
                if part:
                    look(p, part)
            mine = [p for p, part in got if not part]
        # Nobody compared these with main. What fails with every order alone is not the work of one of them.
        everywhere = unclear & set.intersection(*seen.values()) if len(seen) > 1 else set()
        for job, failed in seen.items():
            if fresh := sorted(failed & (names | unclear) - everywhere):
                guilty[job] = f"合并后新增失败 {len(fresh)} 条：{merge_job.named(fresh)}"
                self.why[job] = [x for x in self.why[job] if x.get("test") in fresh]
        return guilty

    async def elsewhere(self, names, system, done, io):
        """These could not even start on this system. Run just them once on another one, on the same files.
        -> the result when all passed there, else None"""
        if len(names) > 200 or not all("::" in n or TEST.fullmatch(n) for n in names):
            return None
        files, part, previous = sorted({n.partition("::")[0] for n in names}), None, merge_tests.once_more(names, system)
        if machine.os_id() != system:       # it was another slot that failed
            part, where = await self.here(io, files, self.tip, False, previous=previous), machine.os_id()
        else:
            try:
                got = await self.ask(action="elsewhere", system=system, cases=sorted(names), parts=[dict(
                    jobs=list(self.commits), tree=await asyncio.to_thread(tree, self.checkout),
                    tests=dict.fromkeys(files, 1), compare=False)])
            except prep.PrepError:
                raise
            except Exception:
                return None     # an older server
            rest, where = got.get("parts") or [], got.get("system")
            self.watch, claim = [p["id"] for p in rest], CLAIM_S
            while rest:
                out, rest = await self.others(rest, io, claim)
                part, claim = next((x for _, x in out), None), 0
                await self.look()
        if not merge_tests.works(part, names):
            return None
        self.env = dict(system=system, passed_on=where, tests=sorted(names), job=self.owner(files), errors=merge_tests.cleaned(
            [x for _, p in done for x in p.get("errors") or () if x.get("test") in names]))
        return part

    def owner(self, files):
        """The first order of this candidate that touched one of these files."""
        before = self.base
        for m, sha in self.chain:
            if set(files) & set(run(self.checkout, "diff-tree", "-r", "-z", "--name-only", "--no-renames", before, sha).split("\0")):
                return m["job"]
            before = sha
        return self.chain[0][0]["job"]

    async def sort_out(self, done, io):
        """True: every test passed or failed on main already. Otherwise whoever broke it is out."""
        self.env, names = None, {n for _, part in done for n in part["new"]}
        if (system := merge_tests.unready(done)) and (again := await self.elsewhere(names, system, done, io)):
            old = any(part["existing"] for _, part in done)
            # The runs with these cases count as failed only if something else in them failed, on main as well.
            done = [(tests, {**part, "new": [], "failed": part["failed"] if old else 0}) for tests, part in [*done, ([], again)]]
            names = set()
        broken = [(tests, part) for tests, part in done if not part["complete"]]
        passed = sum(part["passed"] for _, part in done)
        if not names and not broken and passed:
            self.facts = dict(existing=sorted({n for _, part in done for n in part["existing"]}), evidence=dict(
                version=1, passed=passed, failed=sum(part["failed"] for _, part in done), blocked=0,
                **({"not_run": missing[:10]} if (missing := sorted({n for _, p in done for n in p["not_run"]})) else {})))
            return True
        why = (f"合并后新增失败 {len(names)} 条：{merge_job.named(sorted(names))}" if names
               else broken[0][1]["problem"] if broken else "没有通过的测试")
        errors = merge_tests.cleaned([x for _, part in done for x in part.get("errors") or ()])
        if len(self.chain) == 1:
            detail = why if why.startswith(merge_tests.undefined("")) else io.said()
            self.drop(self.chain[0][0], "returned", cause=merge_tests.cause(why), reason=why[:600], text=detail, errors=errors)
            return False
        bad = {n.split("::")[0] for n in names} | {f for tests, part in broken for f in part["missing"] or tests}
        unclear = {n for _, part in done for n in part["open"]}
        guilty = await self.blame(dict.fromkeys(sorted(bad), 1), names, unclear, io)
        if not guilty:
            self.why = {self.chain[-1][0]["job"]: errors}
            guilty = {self.chain[-1][0]["job"]: why if why.startswith(merge_tests.UNFINISHED) else
                      "和同批的其他改动合在一起后测试不过。" + why}
        for m, _ in list(self.chain):
            if reason := guilty.get(m["job"]):
                self.drop(m, "returned", cause=merge_tests.cause(reason), reason=reason[:600], text=reason[:3000],
                          errors=merge_tests.cleaned(self.why.get(m["job"])))
        return False

    # -- the push

    def verify(self):
        """Nothing but the tested candidate goes out, with every delivery as approved, on the main it was tested on."""
        if prep.head(self.checkout) != self.tip or run(self.checkout, "status", "--porcelain", "--untracked-files=no"):
            merge_job.refused("合并候选在测试后被改动")
        with prep.publication(self.checkout) as clean:
            for parent in (self.base, *(m["commit_sha"] for m, _ in self.chain), *self.commits.values()):
                if prep._git(["merge-base", "--is-ancestor", parent, self.tip], cwd=clean)[0]:
                    merge_job.refused("合并提交未包含主分支或指定源提交")
        for m, _ in list(self.chain):
            if prep.fetch_ref(self.mirror, m["branch"], branch_only=True) != m["commit_sha"]:
                self.drop(m, "returned", cause="commit", reason="源提交已变化，请核对最新提交后重新请求")
                return False
        if prep.fetch_ref(self.mirror, self.main, branch_only=True) != self.base:
            raise merge_job.MainMoved
        return True

    async def push(self, io):
        """-> the proof, or None: a member may not be merged any more"""
        if not await asyncio.to_thread(self.verify):
            return None
        answer = await io.grant("push", self.tip, jobs=self.commits, **({"replaces": self.granted} if self.granted else {}))
        if gone := answer.get("drop"):
            for m, _ in list(self.chain):
                if m["job"] in gone:
                    self.drop(m, None)
            return None
        if not answer.get("ok") or io.interrupted():
            merge_job.refused("合并授权已失效", "grant")
        self.granted = self.tip
        self.lookout.stop()
        proof = await io.push(self.main, self.base, self.tip)
        if not proof.get("pushed") and await asyncio.to_thread(
                merge_job.after_failed_push, self.mirror, self.main, self.base, self.tip):
            proof = {"pushed": True, "branch": self.main, "commit_sha": self.tip}
        return proof

    async def land(self, evidence, io):
        """Test, take out what fails, push. -> the proof, or None: no order is left"""
        while True:
            try:
                if await self.sort_out(await self.check(evidence, io), io):
                    try:
                        if proof := await self.push(io):
                            self.results += [{"job": m["job"], "state": "merged"} for m, _ in self.chain]
                            return proof
                    except merge_job.MainMoved:
                        self.lookout.on = True
                        await self.look()
                        self.moved += 1
                        if self.moved > merge_job.MAX_REDO:
                            merge_job.refused(f"主分支更新太频繁，连续 {self.moved} 次都在推送前又变了", "busy")
                        self.rounds += 1
            except Landed:
                await self.leave()
                self.rounds += bool(self.members)
            if not self.members:
                return None
            await io.stage("merging", self.rounds)
            await asyncio.to_thread(self.build, self.base)
            if not self.chain:
                return None
            await self.start()
            evidence = None

    def result(self, job):
        return next((r for r in self.results if r["job"] == job), None)
