"""A merge tests the same candidate in several commands, sometimes on more than one slot."""
import asyncio
import shlex
from types import SimpleNamespace

import pytest

from adapters.evidence import Evidence
from common import merge_tests
from worker import merge_batch


FILE = "tests/test_ui_rules.py"
# Keep the names and grouping from before the page suite was split.
PAGES = "overview workbench connect feed devices storage sessions members model-access apientry security usage docs plan settings login"
OTHER = "usage_totals_catalog settings_site_identity storage_site_identity a_wrong_size_is_found overlap_at_scroll_boundary one_frame"
CASES = [f"{FILE}::test_page_keeps_the_rules[{v}]" for v in PAGES.split()] + [f"{FILE}::test_{v}" for v in OTHER.split()]
OLD = {CASES[i] for i in (8, 11, 14, 17, 21)}
MAIN = "cd ../main-baseline && "


def record(ev, cmd, output, code=0):
    ev.codex(dict(type="item.completed", item=dict(
        type="command_execution", id=str(len(ev.calls)), command=cmd, aggregated_output=output, exit_code=code)), "")


def collect(ev, names=CASES, count=None, option=""):
    record(ev, f"python -m pytest --collect-only -q {FILE} {option}",
           "\n".join(names) + f"\n\n{count or len(names)} tests collected in 0.16s")


def run(ev, names, failed=(), main=False, args=None):
    failures = [n for n in names if n in failed]
    passed = len(names) - len(failures)
    cmd = "python -m pytest --tb=line " + (args or shlex.join(names))
    output = ["".join("F" if n in failed else "." for n in names) + " [100%]"]
    if failures:
        output += ["=== short test summary info ===", *(f"FAILED {n} - AssertionError" for n in failures)]
    summary = ", ".join(x for x in (f"{len(failures)} failed" if failures else "", f"{passed} passed" if passed else "") if x)
    record(ev, (MAIN if main else "") + cmd, "\n".join(output + [summary + " in 170.23s (0:02:50)"]), int(bool(failures)))


def receipt():
    ev = Evidence()
    collect(ev)
    for group in (CASES[:5], CASES[5:12], CASES[12:]):
        run(ev, group, OLD)
    return ev


def batch():
    b = merge_batch.Batch({"batch": [{"job": "one"}]}, None, None, None, None)
    b.chain = [(b.members[0], "candidate")]
    return b


def test_receipt_with_existing_failures():
    ev = receipt()
    unverified = merge_tests.judge(ev, [FILE], {})
    assert not unverified["complete"] and set(unverified["open"]) == OLD and not unverified["existing"]
    for name in sorted(OLD):
        run(ev, [name], OLD, main=True)
    result = merge_tests.judge(ev, [FILE], {})
    assert result["complete"] and set(result["existing"]) == OLD and not result["new"]
    assert result["passed"] == 3 and result["failed"] == 2
    b = batch()
    assert asyncio.run(b.sort_out([([FILE], result)], None))
    assert b.facts["existing"] == sorted(OLD)


def test_fresh_failure_blocks_the_candidate():
    ev = receipt()
    fresh = CASES[8]
    run(ev, sorted(OLD), OLD - {fresh}, main=True)
    result = merge_tests.judge(ev, [FILE], {})
    assert result["new"] == [fresh]
    b = batch()
    assert not asyncio.run(b.sort_out([([FILE], result)], SimpleNamespace(said=lambda: "")))
    assert b.result("one")["state"] == "returned" and fresh in b.result("one")["reason"]


def test_only_a_broken_start_on_one_system_is_run_again():
    a, b = "tests/a.py::test_a", "tests/b.py"
    part = dict(complete=True, new=[a, b], setup=[a, b], systems=["macos"])
    fine = dict(complete=True, new=[], setup=[], systems=[])
    assert merge_tests.unready([([], part), ([], fine)]) == "macos"
    for change in (dict(setup=[a]), dict(systems=["linux", "macos"]), dict(complete=False), dict(systems=[])):
        assert not merge_tests.unready([([], {**part, **change}), ([], fine)]), change
    assert not merge_tests.unready([([], part), ([], {**fine, "complete": False})]) and not merge_tests.unready([([], fine)])
    left = merge_tests.once_more([a, b], "macos")
    assert left["lacking"] == {"tests/a.py": [a]} and left["undone"] == ["tests/a.py", b]
    ev = Evidence()
    run(ev, [a])
    assert not merge_tests.works(merge_tests.judge(ev, left["undone"], {}, False, left), [a, b])     # one is missing
    run(ev, [b])
    assert merge_tests.works(merge_tests.judge(ev, left["undone"], {}, False, left), [a, b])
    run(ev, [a], {a})
    assert not merge_tests.works(merge_tests.judge(ev, left["undone"], {}, False, left), [a, b])


@pytest.mark.parametrize("other_slot", [True, False])
def test_only_the_missing_case_and_comparison_are_requested(other_slot, tmp_path, monkeypatch):
    ev = Evidence()
    collect(ev)
    run(ev, CASES[:-1], OLD)
    run(ev, [CASES[0]])       # 22 results but only 21 distinct tests
    run(ev, [CASES[-1]], main=True)
    part = merge_tests.judge(ev, [FILE], {})
    assert not part["complete"] and part["lacking"] == {FILE: [CASES[-1]]}
    assert "test_one_frame" in part["problem"]
    calls = []

    async def turn(prompt):
        calls.append(prompt)
        assert CASES[-1] in prompt and CASES[0] not in prompt and CASES[8] in prompt
        assert "- " + FILE + "\n" not in prompt
        more = Evidence()
        run(more, [CASES[-1]], OLD)
        run(more, sorted(OLD), OLD, main=True)
        return more

    b = batch()
    b.checkout, b.base = tmp_path, "a" * 40
    monkeypatch.setattr(merge_batch.prep, "head", lambda _: "candidate")
    monkeypatch.setattr(merge_batch, "run", lambda *_: "")
    verified = []
    monkeypatch.setattr(merge_batch.merge_job, "verify_baseline", lambda _, base: verified.append(base))
    out = asyncio.run(b.here(SimpleNamespace(turn=turn), [FILE], "candidate", True,
                             evidence=None if other_slot else ev, previous=part if other_slot else None))
    assert len(calls) == 1 and verified == [b.base]
    assert out["complete"] and set(out["existing"]) == OLD and not out["new"]


def test_incomplete_collection_and_interrupted_runs_cannot_cover_a_file():
    ev = Evidence()
    collect(ev, CASES[:-1], count=22)
    collect(ev, CASES[:2], option="-k overview")
    assert not ev.cases() and not ev.report()["passed"]
    run(ev, CASES[:2])
    part = merge_tests.judge(ev, [FILE], {})
    assert part["unlisted"] == [FILE] and not part["complete"]
    collect(ev)
    record(ev, "pytest " + FILE, "................ [ 72%]", 124)
    run(ev, [CASES[2]], args=shlex.join(CASES[2:]))   # fewer results than requested
    assert merge_tests.judge(ev, [FILE], {})["lacking"] == {FILE: sorted(CASES[2:])}


def test_name_selection_parameter_groups_and_verbose_results():
    ev = Evidence()
    collect(ev)
    run(ev, CASES[:16], args=FILE + "::test_page_keeps_the_rules")
    run(ev, CASES[16:18], args=FILE + " -k 'usage_totals or settings_site_identity'")
    output = "".join(f"{n} PASSED [{i * 25:3}%]\n" for i, n in enumerate(CASES[18:], 1))
    record(ev, f"pytest -v {FILE} -m special", output + "4 passed, 18 deselected in 0.23s")
    assert merge_tests.judge(ev, [FILE], {})["complete"]


def test_separate_file_and_segment_must_both_finish():
    ev = Evidence()
    collect(ev)
    run(ev, CASES)
    other = "tests/test_other.py"
    result = merge_tests.judge(ev, [FILE, other], {})
    assert result["missing"] == [other]
    run(ev, [other + "::test_ok"], args=other)
    assert merge_tests.judge(ev, [FILE, other], {})["complete"]


def test_collect_only_after_the_runs_and_comparison_on_another_slot():
    ev = Evidence()
    run(ev, CASES, OLD)
    unlisted = merge_tests.judge(ev, [FILE], {})
    assert unlisted["unlisted"] == [FILE]
    next_turn = Evidence()
    collect(next_turn)
    run(next_turn, sorted(OLD), OLD, main=True)
    result = merge_tests.judge(next_turn, [FILE], {}, previous=unlisted)
    assert result["complete"] and result["existing"] == sorted(OLD)
    assert "10 分钟" in merge_tests.SEGMENTS and "--collect-only" in merge_tests.SEGMENTS


def test_a_changed_baseline_cannot_mark_old_failures(monkeypatch, tmp_path):
    ev = receipt()
    run(ev, sorted(OLD), OLD, main=True)
    monkeypatch.setattr(merge_batch.prep, "head", lambda _: "candidate")
    monkeypatch.setattr(merge_batch, "run", lambda *_: "")
    result = merge_batch.judged(tmp_path, tmp_path, ev, [FILE], {}, "a" * 40, "candidate")
    assert not result["complete"] and not result["main_failed"]
    assert "主分支对照" in result["problem"]


def test_errors_are_short_clean_and_say_where():
    found = [dict(test=f"tests/test_a.py::test_{i}", error="OSError: [Errno 49] Can't assign requested address",
                  phase="setup", os="macos", python="3.12.1", machine=f"{1:d}#") for i in range(30)]
    lines = merge_tests.error_lines(found)
    assert len(lines) == 20 and lines[0] == ("tests/test_a.py::test_0：OSError: [Errno 49] Can't assign requested address"
                                             f"（{1:d}#，macOS，Python 3.12.1，初始化阶段）")
    secret = "ghp_" + "a1B2" * 9
    one, = merge_tests.cleaned([dict(test="t.py::test_a", error=f"ValueError: token={secret} in /home/somebody/x " + "y" * 900)])
    assert one["error"].startswith("ValueError: ") and len(one["error"]) <= 300
    assert secret not in one["error"] and "somebody" not in one["error"]
    # an older or a broken worker sends anything
    for junk in (None, "x", 5, [None, 3, {}, {"test": 4}]):
        assert merge_tests.cleaned(junk) == [] and merge_tests.error_lines(junk) == []
    assert merge_tests.error_lines([{"test": "t.py::test_a", "error": None}]) == ["t.py::test_a：没有收到报错原文"]
