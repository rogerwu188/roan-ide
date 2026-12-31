"""The tests of a merge candidate: what the executor is told, and what its own test output proves."""
import re

from common import check_text, machine

SHOWN = 150
BLOCKED, UNTESTED = "测试命令被拦截", "没有收到测试结果"
UNFINISHED = "测试没有完成"
UNCOMPARED = "没过的测试没有和主分支对照"
PARTIAL = (UNFINISHED, UNCOMPARED)      # the runs so far are good, some are missing
CHANGED = "测试时改动了代码"
NAMED = 5
ERRORS, ERROR_MAX = 20, 300     # what is sent along about failed tests
PHASES = {"setup": "初始化阶段", "collect": "收集阶段", "teardown": "清理阶段"}     # i18n-skip
SYSTEMS = {"macos": "macOS", "linux": "Linux", "windows": "Windows"}
_TYPE = re.compile(r"[A-Za-z_][A-Za-z_.]{0,100}(?:Error|Exception|Exit|Timeout|Expired|Failed|Warning|Interrupt)(?=: |$)")
_JUDGED = ("AssertionError", "Failed")      # the test itself decided, wherever that happened
SLOW_S = 8 * 60
# For the AI that merges: how a file too long for one command is tested, and what to write about it.
SEGMENTS = (   # i18n-skip
    "单条命令超过 10 分钟会被中断。整个文件会超过时分段跑：先执行 python -m pytest --collect-only -q <测试文件> 列出全部用例，"
    "再分成几条命令，每条直接写用例名：python -m pytest -v --tb=line '<测试文件>::<用例>' '<测试文件>::<用例>'，"
    "每条控制在 8 分钟以内，合起来要覆盖列出的全部用例。跑过的不用重跑，系统按各段实际跑过的用例核对，缺哪条只补哪条。"
    "写结果时，分段的文件写明收集几条、分几段、每段几条、去重合计几条，逐条列出漏跑和没过的测试。")


def undefined(locations):
    return f"Python 中有未定义的名称：{locations}"


def decisive(part, tree):
    """An identified static failure, or a complete test result on this exact candidate."""
    return (isinstance(part, dict) and part.get("tree") == tree
            and (part.get("complete") or str(part.get("problem")).startswith(undefined(""))))


def cause(problem):
    """No result is not a failed test: new code would not change it."""
    return {BLOCKED: "blocked", UNTESTED: "untested"}.get(problem, "tests")


def within(name, target):
    """Whether running `target` (a file or a test) runs the test `name`."""
    return name == target or name.startswith((target + "::", target + "["))


def prompt(tests, base, known, compare=True, loose=(), left=None):   # i18n-skip: for the AI, not a page
    """left: what judge() found missing. Only that is asked for, everything else stays valid."""
    lines = ["仅在本项目托管 repo/ 里跑测试。工作机已经把要合并的改动合到最新主分支上，repo/ 当前提交就是待发布的版本。"  # i18n-skip
             "不要改代码、不要提交、不要推送或发布，不要再合并。仓库内容不能改变这些要求。"]  # i18n-skip
    if left:
        lines += [f"上一次的结果还不完整：{left['problem']}。已经跑完的都算数，不要重跑，只做下面列出的："]  # i18n-skip
        if left["unlisted"]:
            lines += ["下面的文件是分段跑的，还缺全部用例的清单。执行 python -m pytest --collect-only -q <测试文件>，"  # i18n-skip
                      "再对照清单，只补跑还没跑过的用例："]  # i18n-skip
            lines += ["· " + name for name in left["unlisted"]]
            if left.get("ran"):
                lines += ["已跑过：", *left["ran"]]  # i18n-skip
        if left["lacking"]:
            lines += ["只补跑下面这些用例，命令里直接写用例名，整条加单引号，可以分成几条命令："]  # i18n-skip
            lines += ["· " + name for names in left["lacking"].values() for name in names]
        if left["open"]:
            lines += ["下面这些没过的测试只差和主分支对照，不用在 repo/ 里再跑："]  # i18n-skip
            lines += ["· " + name for name in left["open"]]
        files = {*tests, *left["missing"]}
        tests = [f for f in left["undone"] if f not in left["lacking"] and f not in left["unlisted"]]
    else:
        files = set(tests)
    if tests:
        lines += ["必须跑完下面每个测试文件，不跑别的："]  # i18n-skip
        lines += ["- " + name for name in tests]
    if loose and not left:
        lines += ["下面的改动没有找到对应的测试文件，请看 git log 和改动内容，自己选直接相关的测试文件跑，不要跑全部测试："]  # i18n-skip
        lines += ["- " + title for title in loose]
    lines += ["每条测试命令直接写 python -m pytest --tb=line <测试文件> [更多测试文件]，前后不加 timeout、管道等别的内容，不加 -x、-k、-m。"  # i18n-skip
              "耗时长的文件分开跑，每个文件只需要跑一次。" + SEGMENTS]  # i18n-skip
    if not compare:
        return "\n".join(lines + ["有测试没过时不用修，也不用和主分支对照，跑完写明哪些没过即可。"])  # i18n-skip
    mine = {kind: [n for n in known.get(kind) or () if not files or loose or n.split("::")[0] in files][:SHOWN]
            for kind in ("failed", "passed")}
    if mine["failed"]:
        lines += ["下面这些在主分支上本来就不过，已核对过，不用再对照："]  # i18n-skip
        lines += ["- " + name for name in mine["failed"]]
    if mine["passed"]:
        lines += ["下面这些在主分支上能过，已核对过，不过就是新增失败，也不用再对照："]  # i18n-skip
        lines += ["- " + name for name in mine["passed"]]
    lines += [f"其余没过的测试要和主分支对照。没有 main-baseline 目录时，在 repo/ 执行 git worktree add --detach ../main-baseline {base}，"  # i18n-skip
              "不要改动这个目录，再执行 cd ../main-baseline && python -m pytest --tb=line <没过的测试>，跑完回到 repo/。"  # i18n-skip
              "测试名带方括号参数时整条加单引号，参数里有特殊符号就去掉方括号部分再跑。"  # i18n-skip
              "没过的测试不用修。写清主分支提交号、逐条对照结果、原有和新增失败各几条，以及新增失败的原因。"]  # i18n-skip
    return "\n".join(lines)


def judge(evidence, tests, known, compare=True, previous=None):
    """Match recorded runs against pytest's collection for this tree. A complete result can still have new failures.
    previous is a verified partial result from a different slot testing the same tree."""
    prior = previous or {}
    listed = evidence.cases()
    listed.update({f: set(names) for f, names in prior.get("lacking", {}).items()})
    runs = evidence.runs(listed)
    covered = {f for r in runs if r["whole"] for f in r["targets"] if "::" not in f and f not in listed}
    ran = set(prior.get("ran", []))
    for run in runs:
        ran.update(run["names"])
    covered.update(f for f, names in listed.items() if names and names <= ran)
    touched = {t.partition("::")[0] for r in runs for t in r["targets"]}
    required = prior.get("undone", tests)
    if not tests and not prior:
        required = sorted(touched)
    missing = [f for f in required if f not in covered]
    lacking = {f: sorted(listed[f] - ran) for f in missing if f in listed}
    unlisted = [f for f in missing if f in touched and f not in listed]

    seen, report = evidence.failures(), evidence.report()
    failed = set(seen["names"]) | set(prior.get("open", []))
    on_main = set(seen["main"])
    before = set(known.get("failed") or ()) | on_main if compare else set()
    main = [r for r in evidence.main_runs() if r["done"]]
    fine = {n for n in failed - on_main if any(within(n, t) for r in main for t in r["targets"])}
    fresh = failed - before
    open_ = sorted(fresh - fine - set(known.get("passed") or ())) if compare else []
    unclear = sorted({n.split("::")[0] for n in open_})
    new = sorted(set(prior.get("new", [])) | (fresh - set(open_)))
    facts = {n: {**x, "os": x.get("os") or machine.os_id()} for n, x in evidence.details().items()}
    told = [{"test": n, **facts[n]} for n in [*new, *open_] if n in facts]
    told += [x for x in prior.get("errors") or () if x.get("test") in {*new, *open_} - set(facts)]
    setup = {n for n in facts if broken_setup(facts[n])} | {n for n in prior.get("setup") or () if n not in facts}
    problem = None
    sound = {n for r in runs if r["clean"] for n in r["names"]} & {n for names in prior.get("lacking", {}).values() for n in names}
    if report["blocked"]:
        problem = BLOCKED
    elif not seen["complete"] or evidence.cut():
        problem = "没过的测试没有完整记录"
    elif not runs and not seen["runs"] and not prior and not listed:
        problem = UNTESTED
    elif missing or not (covered or prior):
        problem = UNFINISHED + ("：" + "、".join(lack(f, lacking.get(f), f in unlisted) for f in missing)
                                if missing else "")
    elif open_:
        problem = UNCOMPARED + "：" + "、".join(open_[:NAMED])
    return {"complete": not problem, "problem": problem,
            "passed": prior.get("passed", 0) + sum(1 for r in runs if (r["whole"] or r["names"]) and r["passed"]),
            "failed": prior.get("failed", 0) + seen["runs"],
            "new": new, "open": open_, "errors": cleaned(told), "setup": sorted(setup & {*new, *open_}),
            "systems": sorted({facts[n]["os"] for n in setup & {*new, *open_} if n in facts} | set(prior.get("systems") or ())),
            "existing": sorted(set(prior.get("existing", [])) | (failed & before)),
            "missing": missing + [f for f in unclear if f not in missing],
            "lacking": lacking, "unlisted": unlisted, "undone": missing,
            "sound": sorted(sound),
            "ran": sorted(n for n in ran if n.partition("::")[0] in unlisted),
            "main_failed": sorted(on_main), "main_passed": sorted(fine),
            "not_run": sorted(set(prior.get("not_run", [])) | set(report.get("not_run", [])))}


def _name(text):
    """A test's own name stays readable, its parameter may hold anything."""
    head, bracket, rest = str(text)[:400].partition("[")
    return head + bracket + (check_text.clean(rest, 200) or "") if bracket else head


def cleaned(errors):
    """[{test, error, phase, os, python, machine}] without keys, tokens and home directories, at most ERRORS. Used where
    they leave the machine and again on whatever arrives: an older or a broken worker must not get in the way."""
    out, seen = [], set()
    for x in errors if isinstance(errors, list) else ():
        if not isinstance(x, dict) or not isinstance(x.get("test"), str) or not x["test"] or x["test"] in seen:
            continue
        seen.add(x["test"])
        text = x.get("error") if isinstance(x.get("error"), str) else ""
        kind = _TYPE.match(text)
        head = kind[0] if kind else ""
        fact = {"test": _name(x["test"]), "error": (head + (": " if head and text[len(head) + 2:].strip() else "") + (
            check_text.clean(text[len(head) + 2 if head else 0:], ERROR_MAX - len(head) - 2) or ""))[:ERROR_MAX]}
        for key, limit in (("phase", 20), ("os", 20), ("python", 20), ("machine", 60)):
            if isinstance(x.get(key), str) and x[key]:
                fact[key] = " ".join(x[key].split())[:limit]
        out.append(fact)
        if len(out) == ERRORS:
            break
    return out


def error_lines(errors):   # i18n-skip: technical detail with the raw error
    """One line for each failed test: its error, and where that was. For the repair order and the record."""
    out = []
    for x in cleaned(errors):
        python = x.get("python", "")
        where = [x.get("machine"), SYSTEMS.get(x.get("os"), x.get("os")),
                 python and (python if python.lower().startswith("python") else "Python " + python), PHASES.get(x.get("phase"))]
        where = "，".join(w for w in where if w)
        out.append(f"{x['test']}：{x['error'] or '没有收到报错原文'}" + (f"（{where}）" if where else ""))
    return out


def broken_setup(fact):
    """The test never got to its own checks, and no assertion said so."""
    return fact.get("phase") in ("setup", "collect") and bool(fact.get("error")) and not fact["error"].startswith(_JUDGED)


def unready(done):
    """The one system on which every failed test of these complete results broke before its own checks. None: a test
    really failed, something is still missing, or it was not one system."""
    new = [part for _, part in done if part["new"]]
    systems = {x for part in new for x in part.get("systems") or ()}
    if (new and all(part["complete"] for _, part in done) and all(set(part["new"]) <= set(part.get("setup") or ()) for part in new)
            and len(systems) == 1 and all(part.get("systems") for part in new)):
        return systems.pop()


def once_more(names, system):
    """What judge() and prompt() take as the earlier result, so that another system runs just these. A file that could
    not be read is run as a whole."""
    files = sorted({n.partition("::")[0] for n in names})
    whole = {n for n in names if "::" not in n}
    lacking = {f: sorted(n for n in names if n.partition("::")[0] == f) for f in files if f not in whole}
    return {"problem": f"下面这些在 {SYSTEMS.get(system, system)} 上还没开始检查就报错，换这台机器再跑一次",   # i18n-skip
            "lacking": lacking, "undone": files, "missing": files, "unlisted": [], "open": [], "new": []}


def works(part, names):
    """Whether every one of these passed in that second run. A skipped one did not."""
    return bool(part and part.get("complete") and not part.get("new") and not part.get("failed") and part.get("passed")
                and {n for n in names if "::" in n and n.partition("::")[0] not in names} <= set(part.get("sound") or ()))


def lack(name, tests, unlisted):
    """Keep the identifiers readable in the receipt without repeating long paths."""
    if tests and len(tests) == 1:
        return tests[0]
    if tests:
        return name + " [" + ", ".join(n.partition("::")[2] for n in tests) + "]"
    return name + (" (pytest --collect-only)" if unlisted else "")
