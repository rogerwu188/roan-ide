"""Check product wording against docs/design/ui-copy.md."""

import pytest

from scripts import i18n_extract, ui_copy_check


@pytest.fixture(scope="module")
def violations():
    # --list shows only the first four locations. Include every occurrence so
    # a shared key also used on the admin page cannot hide a server violation.
    where = i18n_extract.collect()[1]
    return [(key, places) for key, places in where.items() if ui_copy_check.broken(key)]


@pytest.mark.page_words
def test_non_admin_copy(violations):
    assert not [(key, place) for key, places in violations for place in places
                if not place.startswith("admin.html:")]


@pytest.mark.page_words
def test_admin_copy(violations):
    assert not [(key, place) for key, places in violations for place in places
                if place.startswith("admin.html:")]


def test_saved_sandbox_and_estimate_messages():
    from server import fail_reasons, usage_report

    old_hint = ("这个项目在沙箱里运行，需要整机权限请申请。"
                "请在项目页点击「申请整机权限」，或使用 request_project_trust。")
    for hint in (old_hint, fail_reasons.SANDBOX_HINT):
        assert fail_reasons.has_sandbox_hint("权限不足。" + hint)
    assert not fail_reasons.has_sandbox_hint("权限不足。")

    for basis in ("未记录型号", "未记录模型"):
        reason, _ = usage_report._reason({"estimate_basis": basis})
        assert reason == "未记录模型，按历史或默认模型估算"
