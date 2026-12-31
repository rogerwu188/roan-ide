"""Per-launch test calls. Keep only entry-point classifications and outcomes."""
import posixpath
import re
import shlex

from common import tool_preview as preview

_DENIED = re.compile(r"permission[ _-]?(?:denied|refused)|not (?:allowed|permitted)|"
                     r"denied by|requires approval|request.+rejected|user.+declined", re.I)
_COUNT = r"[1-9][0-9]{0,8}"
_LABEL = r"(?:passed|failed|errors?|warnings?|skipped|deselected|xfailed|xpassed)"
# A run of a minute or more ends in "in 370.13s (0:06:10)", one of a day or more in "(1 day, 2:03:04)".
_SUMMARY = re.compile(rf"({_COUNT} {_LABEL}(?:, {_COUNT} {_LABEL})*)"
                      r" in [0-9]+(?:\.[0-9]+)?s(?: \((?:[0-9]+ days?, )?[0-9]+:[0-9]{2}:[0-9]{2}\))?")
# Options that only change how much is printed, and `timeout`, which hands on the exit code of what it runs.
_SHOWN = re.compile(r"--tb=(?:auto|long|short|line|native|no)|-r[fEsxXapPA]+|--no-header|--color=(?:yes|no|auto)|--durations=\d{1,4}")
_LIMIT = re.compile(r"\d{1,6}(?:\.\d{1,3})?[smh]?")


# A merge job reruns its failures on the untouched main branch, in this sibling checkout only.
BASELINE = "main-baseline"
_ON_BASELINE = re.compile(rf"cd (?:[a-zA-Z0-9_./-]*/)?{BASELINE}/? && ([^;&|<>`$\\\r\n]+)")
# FAILED path::test[param] - message. A parameter may contain spaces.
_FAILED_TEST = re.compile(r"(?:FAILED|ERROR) ([^\s\[]+(?:\[.*?\](?= - |$))?)(?: - .*)?")
# One test a line, then how many there are: pytest --collect-only -q. Never a test run.
_LISTING = re.compile(r" --(?:collect-only|co)(?=[ '\"]|$)")
_LISTED = re.compile(r"(\d+) tests? collected in [0-9.]+s(?: \([0-9:]+\))?")
_CASE = re.compile(r"[a-zA-Z0-9_./-]+\.py::\S.*")
_SHOWN_CASE = re.compile(r"([a-zA-Z0-9_./-]+\.py::\S.*?) (?:PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)(?: \(.*\))? +\[ *\d{1,3}%\]")
_NODE_ID = re.compile(r"([a-zA-Z0-9_./-]+::[a-zA-Z0-9_:]+)\[[^;&|<>`$\\\r\n]+\]")
MAX_NAMES = 500
_ABSENT = re.compile(r"^ERROR: (?:file or directory )?not found: ", re.M)
# A repository's own line for checks its environment could not run (this one: tests/node_tool.py). They are skipped, not
# failed; the merge receipt names them.
_NOT_RUN = re.compile(rf"没有运行：([^\s：·、]{{1,40}}) ({_COUNT}) 条(?: · .*)?")


def _dict(x):
    return x if isinstance(x, dict) else {}


def _list(x):
    return x if isinstance(x, list) else []


def _denial(error):
    if isinstance(error, dict):
        return any(_denial(error.get(k)) for k in ("code", "type", "message")
                   if isinstance(error.get(k), str))
    return isinstance(error, str) and bool(_DENIED.search(error[:2048]))


def _untimed(args):
    """The command behind a leading `timeout [-k N] N`."""
    if args[:1] == ["timeout"]:
        rest = args[3:] if args[1:2] == ["-k"] and _LIMIT.fullmatch(args[2] if len(args) > 2 else "") else args[1:]
        if rest and _LIMIT.fullmatch(rest[0]):
            return rest[1:]
    return args


def _runner(command, test_bin):
    # Single simple command only. Never expand shell syntax, aliases or arbitrary paths.
    try:
        if isinstance(command, str):
            if re.search(r"[\r\n]", command):
                return
            args = shlex.split(command)
        else:
            args = _list(command)
        if not args or not all(isinstance(a, str) for a in args):
            return
        if args[0] in ("bash", "sh", "zsh", "/bin/bash", "/bin/sh", "/bin/zsh", "/usr/bin/bash") and (
                len(args) == 3 and args[1] in ("-lc", "-c")):
            if isinstance(command, str) and re.search(r"[$`\\]", command):
                return
            if re.search(r"[\r\n]", args[2]):
                return
            args = shlex.split(args[2])
    except ValueError:
        return
    args = _untimed(args)
    # path::test[param]: only the parameter may hold other characters. So may the words after -k and -m
    args = [_NODE_ID.sub(r"\1", a) for a in args]
    args = ["words" if i > 1 and " " in a and args[i - 1] in ("-k", "-m") and re.fullmatch(r"[\w .:()\[\]-]+", a) else a
            for i, a in enumerate(args) if not _SHOWN.fullmatch(a)]
    if not args or any(not re.fullmatch(r"[a-zA-Z0-9_./:-]+", a) for a in args):
        return
    exe = args[0]
    if test_bin:
        exe = exe.removeprefix(str(test_bin).rstrip("/") + "/")
    if exe == "pytest":
        runner, rest = "pytest", args[1:]
    elif exe in ("python", "python3") and args[1:3] in (["-m", "pytest"], ["-m", "unittest"]):
        runner, rest = args[2], args[3:]
    else:
        return
    flags = ("-q", "--quiet", "-v", "-vv", "--verbose", "-x", "-s", "--disable-warnings",
             "--maxfail", "-k", "-m") if runner == "pytest" else ("-q", "-v", "-f", "-s", "-p", "-t")
    if all(not a.startswith("-") or a in flags for a in rest):
        return runner


def _baseline_runner(command, test_bin):
    """The same simple test command, run as cd <main-baseline> && <command>. Never counted as a test of the change."""
    if not isinstance(command, str):
        return
    if re.match(r"(?:/usr)?(?:/bin/)?(?:ba|z)?sh -l?c ", command):
        try:
            args = shlex.split(command)
        except ValueError:
            return
        command = args[2] if len(args) == 3 else ""
    match = _ON_BASELINE.fullmatch(command.strip())
    return _runner(match[1], test_bin) if match else None


def _listing(command, test_bin):
    """The test command without --collect-only. None: this one does not list tests."""
    if isinstance(command, list):
        command = shlex.join(command) if all(isinstance(a, str) for a in command) else ""
    if isinstance(command, str) and _LISTING.search(command):
        plain = _LISTING.sub("", command)
        targets, all_tests = _targets(plain)
        if (all_tests and targets and all("::" not in name for name in targets)
                and _runner(plain, test_bin) == "pytest"):
            return plain


def _listed(command, output, code):
    """{file: its tests}, only when the list is complete."""
    lines = output.strip().splitlines() if isinstance(output, str) and type(code) is int and code == 0 else ()
    m = _LISTED.fullmatch(lines[-1].strip("= ")) if lines else None
    names = {line.rstrip() for line in lines if _CASE.fullmatch(line)} if m else set()
    files = {}
    targets, _ = _targets(command)
    if m and len(names) == int(m[1]):
        for name in names:
            path, _, test = name.partition("::")
            path = posixpath.normpath(path)
            if path in targets:
                files.setdefault(path, set()).add(path + "::" + test)
    return files


def _words(command):
    try:
        args = shlex.split(command) if isinstance(command, str) else list(command)
        if len(args) == 3 and args[1] in ("-c", "-lc"):
            args = shlex.split(args[2])
    except ValueError:
        return []
    return args


def _choice(command):
    """An unfiltered run, or an OR of test names. More complex filters need pytest -v evidence."""
    args = _untimed(_words(command))
    if (any(a in ("-x", "--maxfail") for a in args) or args.count("-m") > (args[1:2] == ["-m"])
            or args.count("-k") > 1):
        return None
    if "-k" not in args:
        return ()
    if "-k" in args[:-1]:
        words = args[args.index("-k") + 1].split()
        if words and len(words) % 2 and all(w == "or" for w in words[1::2]) and all(
                re.fullmatch(r"[\w.:[\]-]+", w) for w in words[::2]):
            return tuple(w.lower() for w in words[::2])


def _matches(words, name):
    """Only positive substring matches are certain. Marks can add others, so check the count too."""
    path, _, test = name.partition("::")
    return any(word in part.lower() for part in (path.rsplit("/", 1)[-1], *test.split("::")) for word in words)


def _count(output):
    """How many tests a finished run says it ran."""
    line = output.strip().splitlines()[-1]
    return sum(int(n) for n in re.findall(r"(\d+) (?:passed|failed|errors?|skipped|xfailed|xpassed)\b", line))


def _targets(command):
    """The files and tests a recognized pytest command names, and whether it runs them to the end."""
    args = _words(command)
    if not args:
        return [], False
    if "&&" in args:
        args = args[args.index("&&") + 1:]
    args = _untimed(args)
    names = [posixpath.normpath(a.partition("::")[0]) + "".join(a.partition("::")[1:]) for i, a in enumerate(args)
             if i and args[i - 1] not in ("-k", "-m") and not a.startswith("-") and a.partition("::")[0].endswith(".py")]
    return names, not any(a in ("-x", "--maxfail", "-k") for a in args) and args.count("-m") <= (args[1:2] == ["-m"])


def _ended(output, code):
    """How many tests passed in a pytest run that came to its own end. None: it did not, or its end is not shown."""
    lines = output[-32768:].strip().splitlines() if isinstance(output, str) else ()
    m = _SUMMARY.fullmatch(lines[-1].strip("= ")) if lines else None
    if not m or type(code) is not int or code != bool(re.search(r"\d (?:failed|errors?)\b", m[1])):
        return None
    return sum(int(n) for n in re.findall(r"(\d+) passed", m[1]))


def _passing(output, code):
    """How many tests really passed, whatever else the run shows: failed, skipped or left out ones. _outcome() is about
    the run as a whole."""
    n = _ended(output, code)
    if not n or code:
        return n or 0
    lines = output[-32768:].strip().splitlines()
    skipped = sum(int(x) for x in re.findall(r"(\d+) skipped", lines[-1]))
    return n if _pytest_progress(lines[:-1], n, skipped) else 0


def _cut(output, code):
    """(passed, failed) of a failed run whose long report was cut off before the summary: read from the progress above
    it. None: the summary is there, or the progress does not show that every test ran."""
    if type(code) is not int or code != 1 or not isinstance(output, str) or _ended(output, code) is not None:
        return
    passed = failed = 0
    complete = False
    for line in output[:32768].splitlines():
        if re.fullmatch(r"=+ (?:FAILURES|ERRORS) =+", line):
            break
        if match := re.fullmatch(r"(?:\S+\.py +)?([.sxXFE]+) +\[ *(\d{1,3})%\]", line):
            passed += match[1].count(".")
            failed += match[1].count("F") + match[1].count("E")
        elif match := re.fullmatch(r"[^:]+::.+ (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)(?: \(.*\))? +\[ *(\d{1,3})%\]", line):
            passed += match[1] == "PASSED"
            failed += match[1] in ("FAILED", "ERROR")
        else:
            continue
        complete = match[2] == "100"
    if complete and failed:
        return passed, failed


def _failed_names(runner, output):
    """Every failed test in the runner's own summary. None when any name is missing (e.g. truncated output)."""
    lines = output[-32768:].strip().splitlines()
    if runner == "pytest":
        total = sum(int(n) for n in re.findall(r"(\d+) (?:failed|errors?)\b", lines[-1]))
        start = max((i for i, line in enumerate(lines) if line.strip("= ") == "short test summary info"), default=None)
        if start is None:
            return
        names = [m[1] for line in lines[start + 1:-1] if (m := _FAILED_TEST.fullmatch(line.rstrip()))]
    else:
        total = sum(int(n) for n in re.findall(r"(?:failures|errors)=(\d+)", lines[-1]))
        names = [m[1].strip() for line in lines if (m := re.fullmatch(r"(?:FAIL|ERROR): (.+)", line))]
    if len(names) == total <= MAX_NAMES:
        return names


_HEADING = re.compile(r"_{2,} (?:ERROR (?:at (setup|teardown) of|(collecting)) )?(\S.*?) _{2,}")
_MESSAGE = re.compile(r"(?:FAILED|ERROR) [^\s\[]+(?:\[.*?\](?= - |$))? - (.+)")
_STOPPED = re.compile(r"!+ Interrupted: \d+ errors? during collection !+")     # nothing else of that command ran
_ERROR_LINE = re.compile(r"E\s+(\S.*)")
_AT_LINE = re.compile(r"\S.*?:\d+: (\S.*)")         # --tb=line: /path/test_a.py:7: AssertionError: ...
_TYPED = re.compile(r"[A-Za-z_][\w.]*(?:: |$)")
_PLATFORM = re.compile(r"platform (\w+) -- Python ([\w.+]{1,20})(?:[ ,]|$)")
READ_ERRORS = 1024 * 1024


def _errors(output, names):
    """{failed test: what pytest printed about it}. error: the last exception on one line. phase: setup, collect,
    teardown or call, None when the output does not say. os and python: where it ran, from pytest's own header."""
    lines = output[-READ_ERRORS:].splitlines()
    start = max((i for i, line in enumerate(lines) if line.strip("= ") == "short test summary info"), default=None)
    if start is None:
        return {}
    header = next((m for line in lines[:start] if (m := _PLATFORM.match(line))), None)
    place = {"os": {"darwin": "macos", "win32": "windows"}.get(header[1], header[1]), "python": header[2]} if header else {}
    sections, top = [], start       # an ERROR heading, its test, and what follows it up to the next heading
    for i, line in enumerate(lines[:start]):
        if re.fullmatch(r"=+ FAILURES =+", line):
            top = i
        if re.fullmatch(r"=+ .+ =+", line) or _HEADING.fullmatch(line):
            if sections and sections[-1][3] is None:
                sections[-1][3] = i
            if (m := _HEADING.fullmatch(line)) and (m[1] or m[2]):
                sections.append([m[1] or "collect", m[3], i, None])
    out, at = {}, top
    for line in lines[start + 1:]:
        m = _FAILED_TEST.fullmatch(line.rstrip())
        if not m or m[1] not in names:
            continue
        name, message = m[1], _MESSAGE.fullmatch(line.rstrip())
        short = message[1] if message else ""
        begin = short[:-3] if short.endswith("...") else short
        phase = "collect" if "::" not in name else "call"
        if line.startswith("ERROR "):
            title = name.partition("::")[2].replace("::", ".") or name
            own = next((x for x in sections if x[1] == title), None)
            if own:
                sections.remove(own)
            phase = own[0] if own else "collect" if "::" not in name else None
            texts = [e[1] for x in lines[own[2]:own[3] or start] if (e := _ERROR_LINE.fullmatch(x))] if own else []
            full = ([x for x in texts if begin and x.startswith(begin)] or [x for x in texts if _TYPED.match(x)][-1:])
            error = full[-1] if full else short
        else:
            error = short
            for i in range(at, start) if begin else ():     # in the order of the summary, not every style has headings
                if (e := _ERROR_LINE.fullmatch(lines[i])) and e[1].startswith(begin):
                    error, at = e[1], i + 1
                    break
            else:
                error = next((e[1] for x in lines[top:start] if begin and (e := _AT_LINE.fullmatch(x))
                              and e[1].startswith(begin)), short)
        if error.startswith("assert "):
            error = "AssertionError: " + error
        if name not in out or phase == "call":      # it failed and its teardown did too: the failure itself counts
            out[name] = {"error": error, "phase": phase, **place}
    return out


def _not_run(output):
    """{name of the checks: how many} that this run says it could not run."""
    lines = output[-32768:].splitlines() if isinstance(output, str) else ()
    return {m[1]: int(m[2]) for line in lines if (m := _NOT_RUN.fullmatch(line.strip()))}


def _pytest_progress(lines, expected, skipped=0):
    """Corroborate the summary with normal, quiet or verbose pytest progress."""
    total = missed = 0
    complete = False
    for line in lines:
        match = re.fullmatch(r"(?:(?:\S+\.py) +)?([.sxX]+) +\[ *(\d{1,3})%\]", line)
        if match:
            total += match[1].count(".")
            missed += match[1].count("s")
            complete = match[2] == "100"
            continue
        match = re.fullmatch(r"[^:]+::.+ (PASSED|SKIPPED(?: \(.*\)?)?|XFAIL(?: \(.*\)?)?|XPASS(?: \(.*\)?)?) +\[ *(\d{1,3})%\]", line)
        if match:
            total += match[1] == "PASSED"
            missed += match[1].startswith("SKIPPED")
            complete = match[2] == "100"
    return complete and total == expected and missed == skipped


def _broken(output, code):
    """pytest ends with 2 when a file cannot even be read. That is a failure like any other, listed as an ERROR."""
    lines = output[-32768:].strip().splitlines() if isinstance(output, str) else ()
    m = _SUMMARY.fullmatch(lines[-1].strip("= ")) if lines else None
    return 1 if type(code) is int and code == 2 and m and re.search(r"\d errors?\b", m[1]) else code


def _exit(record, code):
    if any(record.get(k) for k in ("skipped", "cancelled", "interrupted", "timed_out", "dry_run",
                                   "backgroundTaskId", "error", "denied", "blocked")):
        return
    status = record.get("status")
    if status in (None, "completed") or (status == "failed" and type(code) is int and code in (1, 2)):
        return code


def _blocked(record):
    return (record.get("status") in ("denied", "blocked", "permission_denied")
            or record.get("denied") is True or record.get("blocked") is True
            or _denial(record.get("error")))


def _outcome(runner, output, code):
    if type(code) is not int or code not in (0, 1) or not isinstance(output, str):
        return
    lines = output[-32768:].strip().splitlines()
    if not lines:
        return
    if runner == "pytest":
        m = _SUMMARY.fullmatch(lines[-1].strip("= "))
        if not m:
            return
        labels = [part.split()[1] for part in m[1].split(", ")]
        if len(labels) != len(set(labels)):
            return
        if any(x in labels for x in ("failed", "error", "errors")):
            return "failed" if code == 1 else None
        counts = {part.split()[1]: int(part.split()[0]) for part in m[1].split(", ")}
        skipped = counts.get("skipped", 0)       # only those the run itself names as checks it could not run
        if (code == 0 and "passed" in labels and set(labels) <= {"passed", "skipped", "deselected", "warning", "warnings"}
                and skipped == sum(_not_run(output).values())):
            if _pytest_progress(lines[:-1], counts["passed"], skipped):
                return "passed"
    elif len(lines) >= 3 and not lines[-2] and re.fullmatch(
            rf"Ran {_COUNT} tests? in [0-9]+(?:\.[0-9]+)?s", lines[-3]):
        if lines[-1] == "OK" and code == 0:
            return "passed"
        if code == 1 and re.fullmatch(r"FAILED \((?:failures|errors)=[1-9]\d*(?:, .+)?\)", lines[-1]):
            return "failed"


class Evidence:
    def __init__(self, session=None):
        self.session = session
        self.turn = None
        self.calls = {}
        self.done = {}
        self.names = {}      # failed test names, for the worker's own merge check. Never part of report()
        self.not_run = {}    # names of checks a run could not run
        self.main_calls = {}
        self.main_failed = {}
        self.main_bad = set()    # reruns whose failures could not be read
        self.absent = set()
        self.targets = {}    # what a command names, see _targets()
        self.ended = {}      # tests passed in a run that came to its end, or None
        self.choice = {}     # how it picks among them, see _choice()
        self.size = {}       # how many tests a finished run ran
        self.shown = {}      # their names, where pytest -v printed them
        self.lists = {}      # commands that only list tests
        self.listed = {}     # {file: its tests} from each of them
        self.passes = {}     # tests that passed in a run, also in one with failures
        self.short = {}      # failures in a run whose report was cut off before their names
        self.errors = {}     # {failed test: its error, phase, system} of a run, see _errors(). Never part of report()
        self.stopped = {}    # files that could not be read in a run that ended there, before any test
        self.closed = False

    def report(self, valid=True):
        values = list(self.done.values()) if valid else []
        missing = sorted({n for names in self.not_run.values() for n in names}) if valid else []
        return dict(version=1, passed=values.count("passed"), failed=values.count("failed"),
                    blocked=values.count("blocked"), **({"not_run": missing[:10]} if missing else {}))

    def failures(self):
        """Names seen failing: in the change's own runs, and in reruns on the main branch."""
        failed = [k for k, outcome in self.done.items() if outcome == "failed"]
        return dict(runs=len(failed), complete=all(self.names.get(k) for k in failed),
                    names=sorted({n for k in failed for n in self.names.get(k) or ()}),
                    main=sorted({n for names in self.main_failed.values() for n in names or ()}))

    def details(self):
        """{failed test: its last error, phase and system}. Raw text: whoever sends it on has to clean it."""
        out = {}
        for found in self.errors.values():
            for name, facts in found.items():
                if name not in out or facts["phase"] not in ("setup", "collect"):     # a real failure outweighs a broken setup
                    out[name] = facts
        return out

    def passing(self):
        """The change's own runs in which tests passed."""
        return sum(1 for k, outcome in self.done.items() if outcome != "blocked" and self.passes.get(k))

    def cut(self):
        """The change's own runs that show how many tests failed, but not which."""
        return [dict(targets=self.targets[k][0], failed=n) for k, n in self.short.items() if not self.done.get(k)]

    def runs(self, cases=None):
        """The change's own pytest runs. whole: all tests of the files it names ran. names: which of `cases`
        ({file: its tests}) a run of a part of them covers. clean: every test in it passed, none was skipped."""
        return [dict(targets=[t for t in self.targets[k][0] if k not in self.stopped or t.partition("::")[0] in self.stopped[k]],
                     whole=self.targets[k][1] and self.ended.get(k) is not None,
                     passed=self.ended.get(k) or 0, names=self._ran(k, cases or {}),
                     clean=bool(self.ended.get(k)) and self.ended[k] == self.size.get(k))
                for k in self.done if self.calls.get(k) == "pytest" and k in self.targets]

    def cases(self):
        """{file: all its tests}, as listed by pytest itself."""
        out = {}
        for files in self.listed.values():
            for name, tests in files.items():
                out[name] = out.get(name, set()) | tests
        return out

    def _ran(self, key, cases):
        if self.ended.get(key) is None or self.done.get(key) == "blocked":
            return set()        # stopped half-way: nobody knows how far it came
        targets = self.targets[key][0]
        if self.shown.get(key):
            return {n for n in self.shown[key] if any(n == t or n.startswith((t + "::", t + "[")) for t in targets)}
        named = set()
        for target in targets:
            path = target.partition("::")[0]
            if path in cases:
                named.update(n for n in cases[path] if n == target or n.startswith((target + "::", target + "[")))
            elif "::" in target:
                named.add(target)     # a later turn may supply the collection
        choice = self.choice.get(key)
        if choice is None:
            return set()
        if choice:
            named = {n for n in named if _matches(choice, n)}
        # A shortened run, extra marks or a missing parameter must not certify the entire target.
        return named if len(named) == self.size.get(key) and set(self.names.get(key) or ()) <= named else set()

    def join(self, earlier):
        """Go on from an earlier turn on the same files. Call IDs are local to a turn."""
        for field in ("calls", "done", "names", "not_run", "main_calls", "main_failed", "targets", "ended", "choice",
                      "size", "shown", "lists", "listed", "passes", "short", "errors", "stopped"):
            getattr(self, field).update({("before", k): v for k, v in getattr(earlier, field).items()})
        for field in ("main_bad", "absent"):
            getattr(self, field).update(("before", k) for k in getattr(earlier, field))
        return self

    def main_runs(self):
        """Reruns on the main branch. done: every failure in it is known by name."""
        return [dict(targets=self.targets[k][0], done=k in self.absent or self.ended.get(k) is not None
                     and (self.main_failed[k] is not None or self.ended[k] > 0 and k not in self.main_bad))
                for k in self.main_failed if self.main_calls.get(k) == "pytest" and k in self.targets]

    def _own(self, obj):
        if self.closed or obj.get("isReplay") or obj.get("is_replay") or obj.get("parent_tool_use_id"):
            return False
        sid = obj.get("thread_id") or obj.get("session_id")
        if sid and not self.session:
            self.session = sid
        return not sid or sid == self.session

    def _start(self, key, cmd, test_bin):
        if isinstance(key, str) and key and len(key) <= 256:
            cmd = preview.evidence_command(cmd)
            runner = _runner(cmd, test_bin)
            if self.calls.setdefault(key, runner) != runner:
                self.calls[key] = None
                self.done.pop(key, None)
            rerun = None if runner else _baseline_runner(cmd, test_bin)
            if self.main_calls.setdefault(key, rerun) != rerun:
                self.main_calls[key] = None
                self.main_failed.pop(key, None)
            listing = None if runner or rerun else _listing(cmd, test_bin)
            if self.lists.setdefault(key, listing) != listing:
                self.lists[key] = None
                self.listed.pop(key, None)
            if runner or rerun:
                self.targets[key] = _targets(cmd)
                self.choice[key] = _choice(cmd)

    def _finish(self, key, output, code, denied=False):
        code = _broken(output, code)
        runner = self.calls.get(key) if isinstance(key, str) else None
        if not runner:
            rerun = self.main_calls.get(key) if isinstance(key, str) else None
            if isinstance(key, str) and self.lists.get(key) and not denied:
                self.listed[key] = _listed(self.lists[key], output, code)
            if rerun and not denied:
                self.main_failed[key] = (_failed_names(rerun, output)
                                         if _outcome(rerun, output, code) == "failed" else None)
                self.ended[key] = _ended(output, code)
                if (code != 0 and len(self.targets[key][0]) == 1 and isinstance(output, str)
                        and _ABSENT.search(output[-4096:])):
                    self.absent.add(key)        # main does not have this test, so it cannot fail there
                elif code != 0 and self.main_failed[key] is None:
                    self.main_bad.add(key)
            return
        if not denied and runner == "pytest" and (missing := _not_run(output)):
            self.not_run[key] = missing
        if denied or _denial(output):
            self.done[key] = "blocked"
        elif self.done.get(key) != "blocked":
            outcome = _outcome(runner, output, code)
            if key in self.done and self.done[key] != outcome:
                outcome = "failed" if "failed" in (outcome, self.done[key]) else None
            self.done[key] = outcome
            ended = _ended(output, code) if runner == "pytest" else None
            self.ended[key] = None if key in self.ended and self.ended[key] != ended else ended
            if self.ended[key] is not None:
                self.size[key] = _count(output)
                shown = {m[1] for line in output.splitlines() if (m := _SHOWN_CASE.fullmatch(line.rstrip()))}
                self.shown[key] = shown if len(shown) == self.size[key] else set()
            passes = _passing(output, code) if runner == "pytest" else int(outcome == "passed")
            if runner == "pytest" and (cut := _cut(output, code)):
                passes, self.short[key] = cut
            self.passes[key] = passes if self.passes.get(key, passes) == passes else 0
            if outcome == "failed":
                self.names[key] = _failed_names(runner, output) if _outcome(runner, output, code) == "failed" else None
                if runner == "pytest" and self.names[key]:
                    self.errors[key] = _errors(output, set(self.names[key]))
                    if any(_STOPPED.fullmatch(line.strip()) for line in output[-32768:].splitlines()):
                        self.stopped[key] = {posixpath.normpath(n.partition("::")[0]) for n in self.names[key]}

    def claude(self, obj, test_bin):
        if not self._own(obj):
            return
        typ = obj.get("type")
        if typ == "result":
            for d in _list(obj.get("permission_denials")):
                if _dict(d).get("tool_name") == "Bash":
                    self._finish(d.get("tool_use_id"), None, None, True)
            self.closed = True
        blocks = _list(_dict(obj.get("message")).get("content"))
        for block in blocks:
            b = _dict(block)
            if typ == "assistant" and b.get("type") == "tool_use" and b.get("name") == "Bash":
                self._start(b.get("id"), _dict(b.get("input")).get("command"), test_bin)
            if typ == "user" and b.get("type") == "tool_result":
                # Bash's explicit tool status is the exit signal on stream-json versions
                # without a numeric code. Never infer success from absent is_error.
                meta = _dict(obj.get("tool_use_result")) if len(blocks) == 1 else {}
                error = b.get("is_error")
                code = meta.get("exit_code", meta.get("exitCode", b.get("exit_code")))
                if ("exit_code" not in meta and "exitCode" not in meta and "exit_code" not in b
                        and type(error) is bool):
                    code = int(error)
                if error is not None and (type(error) is not bool or error != bool(code)):
                    code = None
                self._finish(b.get("tool_use_id"), b.get("content"), _exit(meta, _exit(b, code)),
                             _blocked(meta) or _blocked(b))

    def codex(self, obj, test_bin):
        if not self._own(obj):
            return
        typ, item = obj.get("type"), _dict(obj.get("item"))
        msg = _dict(obj.get("msg"))
        turn = obj.get("turn_id") or msg.get("turn_id") or item.get("turn_id")
        if turn and self.turn and turn != self.turn:
            return
        if turn:
            self.turn = turn
        if typ in ("turn.completed", "turn.failed") or msg.get("type") == "task_complete":
            self.closed = True
            return
        if typ in ("item.started", "item.completed") and item.get("type") == "command_execution":
            key = item.get("id")
            if "command" in item:
                self._start(key, item["command"], test_bin)
            if typ == "item.completed":
                self._finish(key, item.get("aggregated_output"), _exit(item, item.get("exit_code")),
                             _blocked(item))
        elif msg.get("type") == "exec_command_begin":
            self._start(msg.get("call_id"), msg.get("command"), test_bin)
        elif msg.get("type") == "exec_command_end":
            self._finish(msg.get("call_id"), msg.get("aggregated_output") or msg.get("stdout"),
                         _exit(msg, msg.get("exit_code")), _blocked(msg))

    def gemini(self, idx, state, name, info, denied, test_bin):
        if idx is None or name != "run_command" or state not in ("ACTIVE", "DONE"):
            return
        key = str(idx)
        params = _dict(info.get("parameters"))
        if "CommandLine" in params:
            self._start(key, params["CommandLine"], test_bin)
        if state == "DONE" or denied:
            raw = info.get("output")
            output = _dict(raw).get("stdout", raw)
            code = info.get("exit_code", _dict(raw).get("exit_code"))
            self._finish(key, output, _exit(info, _exit(_dict(raw), code)),
                         denied or _blocked(info) or _blocked(_dict(raw)))


def command_fields(item, *, private=(), scope=None, legacy=False):
    safe = {"type": item["type"]}
    budget = preview.Budget()
    field = "call_id" if legacy else "id"
    budget.add(safe, field, preview.identifier(item.get(field), scope, private))
    status = item.get("status")
    if status in ("in_progress", "running", "completed", "failed", "declined", "cancelled", "blocked", "denied",
                  "pending", "skipped", "timed_out", "interrupted", "permission_denied"):
        budget.add(safe, "status", status)
    if type(item.get("exit_code")) is int:
        if legacy:
            budget.add(safe, "exit_code", item["exit_code"])
        else:
            safe["exit_code"] = item["exit_code"]
    budget.add(safe, "command", preview.command(item.get("command"), private), clip=True)
    return safe


def tool_blocks(content, *, root=None, private=(), scope=None):
    """Give pairing priority when multiple calls share a Claude message."""
    blocks, hints = [], []
    budget = preview.Budget()
    for block in content:
        b = _dict(block)
        if b.get("type") in ("tool_use", "server_tool_use"):
            name = b.get("name")
            if not isinstance(name, str) or not re.fullmatch(r"[\w.:-]{1,128}", name):
                name = "tool"
            block = {"type": b["type"], "name": preview.redact_text(name)}
            budget.add(block, "id", preview.identifier(b.get("id"), scope, private))
            hints.append((block, _dict(b.get("input"))))
        elif b.get("type") == "tool_result":
            block = {"type": "tool_result", "is_error": b.get("is_error") is True}
            budget.add(block, "tool_use_id", preview.identifier(b.get("tool_use_id"), scope, private))
        blocks.append(block)
    for block, args in hints:
        if budget.left < 12:
            break
        if field := preview.hint(block["name"], args, root, private):
            budget.add(block, *field, clip=True)
    return blocks


def public_event(obj, *, root=None, private=()):
    """Project tool records after local stall detection, before buffering or retry."""
    if not isinstance(obj, dict):
        return obj
    item = _dict(obj.get("item"))
    if item.get("type") == "command_execution":
        return {"type": obj.get("type"), "item": command_fields(item, private=private)}
    if item.get("type") in ("mcp_tool_call", "dynamic_tool_call", "tool_call", "collab_tool_call", "file_change"):
        safe = {k: item[k] for k in ("type", "id", "status", "server", "tool", "name") if isinstance(item.get(k), str)}
        if item["type"] == "file_change":
            safe["changes"] = [{k: c[k] for k in ("path", "kind") if isinstance(c.get(k), str)}
                               for c in _list(item.get("changes")) if isinstance(c, dict)]
        return {"type": obj.get("type"), "item": safe}
    msg = _dict(obj.get("msg"))
    if msg.get("type") in ("exec_command_begin", "exec_command_end"):
        return {"msg": command_fields(msg, private=private, legacy=True)}
    if msg.get("type") in ("exec_command_output_delta", "mcp_tool_call_begin", "mcp_tool_call_end",
                           "patch_apply_begin", "patch_apply_end", "tool_call_begin", "tool_call_end"):
        return {"msg": {"type": msg["type"]}}
    if obj.get("type") == "gemini.step" and obj.get("step_type") == "tool":
        safe = {"type": "gemini.step", "step_type": "tool"}
        if isinstance(obj.get("tool_name"), str):
            safe["tool_name"] = obj["tool_name"]
        if type(obj.get("step_index")) is int:
            safe["step_index"] = obj["step_index"]
        if obj.get("state") in ("ACTIVE", "DONE"):
            safe["state"] = obj["state"]
        if obj.get("tool_error") is True:
            safe["tool_error"] = True
        if safe.get("tool_name") == "run_command":
            args = _dict(_dict(obj.get("tool_info")).get("parameters"))
            text = preview.command(obj.get("command", args.get("CommandLine")), private)
            preview.Budget().add(safe, "command", text, clip=True)
        return safe
    if obj.get("type") == "result" and "permission_denials" in obj:
        return {**obj, "permission_denials": [{"tool_name": d.get("tool_name")}
                for d in _list(obj["permission_denials"]) if isinstance(d, dict)]}
    if obj.get("type") in ("assistant", "user"):
        message = _dict(obj.get("message"))
        clean = {k: v for k, v in obj.items() if k not in ("tool_use_result", "toolUseResult")}
        if isinstance(message.get("content"), list):
            blocks = tool_blocks(message["content"], root=root, private=private)
            clean["message"] = {**message, "content": blocks}
        return clean
    return obj
