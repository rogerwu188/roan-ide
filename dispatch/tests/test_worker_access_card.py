"""The station-token controls and their three admin endpoints."""

from test_cont_quota_acceptance import rt  # noqa: F401
from test_merge_queue import person

API = "/v1/settings/worker-access"


def test_worker_access_requires_site_admin(rt):
    s, c, program = rt
    admin, admin_client = person(c, s, "admin-card@example.invalid", "admin")
    member, member_client = person(c, s, "member-card@example.invalid")
    current = c.get(API, headers=admin).json()["mode"]
    other = "enforce" if current == "audit" else "audit"
    for user in (member, member_client, program, admin_client):
        assert c.get(API, headers=user).status_code == 403
        assert c.get(API + "/log", headers=user).status_code == 403
        assert c.put(API, headers=user, json={"mode": other}).status_code == 403
    assert c.get(API, headers=admin).json()["mode"] == current
    assert c.get(API + "/log", headers=admin).status_code == 200
    assert c.put(API, headers=admin, json={"mode": other}).json()["mode"] == other
