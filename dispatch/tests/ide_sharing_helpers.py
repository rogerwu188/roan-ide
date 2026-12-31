from types import SimpleNamespace

import pytest

from test_case_48_project_display_name import login, runtime  # noqa: F401
from test_case_85_ide_auth import authorize, exchange


@pytest.fixture
def site(runtime, monkeypatch):
    s, c = runtime
    monkeypatch.setenv("AGENT_RUNTIME_SITE_MODE", "self")
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "example.org")
    web = login(s, c, "member", ["default"])
    admin = login(s, c, "admin", ["default"])

    def credential(session):
        key = exchange(c, authorize(c, session)["code"]).json()["key"]
        return {"Authorization": "Bearer " + key}
    return SimpleNamespace(s=s, c=c, owner=credential(web), other=credential(admin), web=web,
                           admin=admin, again=lambda: credential(web))
