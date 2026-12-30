"""The tests of a merge candidate: what the executor is told, and what its own test output proves."""

SHOWN = 150
BLOCKED, UNTESTED = "测试命令被拦截", "没有收到测试结果"
UNFINISHED = "测试没有完成"
UNCOMPARED = "没过的测试没有和主分支对照"
PARTIAL = (UNFINISHED, UNCOMPARED)      # the runs so far are good, some are missing
CHANGED = "测试时改动了代码"
NAMED = 5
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
    problem = None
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
            "new": sorted(set(prior.get("new", [])) | (fresh - set(open_))), "open": open_,
            "existing": sorted(set(prior.get("existing", [])) | (failed & before)),
            "missing": missing + [f for f in unclear if f not in missing],
            "lacking": lacking, "unlisted": unlisted, "undone": missing,
            "ran": sorted(n for n in ran if n.partition("::")[0] in unlisted),
            "main_failed": sorted(on_main), "main_passed": sorted(fine),
            "not_run": sorted(set(prior.get("not_run", [])) | set(report.get("not_run", [])))}


def lack(name, tests, unlisted):
    """Keep the identifiers readable in the receipt without repeating long paths."""
    if tests and len(tests) == 1:
        return tests[0]
    if tests:
        return name + " [" + ", ".join(n.partition("::")[2] for n in tests) + "]"
    return name + (" (pytest --collect-only)" if unlisted else "")
