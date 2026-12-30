"""Read-only data used on the terminal pool, independent of the channel editor."""
from sources_util import pool  # noqa: F401
from test_case_48_project_display_name import login, runtime  # noqa: F401


def test_pool_channel_summary(pool, monkeypatch):
    pool.channel("studio:one", kinds=("gpt", "claude", "image"), limit=100)
    pool.channel("spare", enabled=0)
    pool.s.db.run("UPDATE media_providers SET base_url=? WHERE id=?", "https://api.relay.example.com", "studio:one")
    monkeypatch.setattr(pool.s.openai_entry, "direct_running", lambda: {
        "ch:studio:one:gpt": 2, "ch:studio:one:claude": 1, "sub:codex": 4})
    path = "/v1/model-channels"
    active, disabled = pool.c.get(path, params={"pool": 1}).json()["channels"]
    assert active.keys() == {"id", "name", "provider", "managed", "status", "usable", "serves", "running"}
    assert active["provider"] == "TeamRelay" and disabled["provider"] == ""
    assert active["usable"] and active["status"] == "active" and active["running"] == 3
    assert "gpt-6.3-astra" in active["serves"]["gpt"] and active["serves"]["image"] == ["gpt-image-2"]
    assert not disabled["usable"] and disabled["running"] == 0 and disabled["status"] == "paused"
    editor = pool.c.get(path).json()["channels"][0]
    assert "daily_limit_usd" in editor and "running" not in editor

    pool.spend("studio:one", 125)
    exhausted = pool.c.get(path, params={"pool": 1}).json()["channels"][0]
    assert not exhausted["usable"] and exhausted["status"] == "daily"
    assert exhausted.keys() == active.keys()


def test_pool_channels_require_admin(runtime):
    s, client = runtime
    member = login(s, client, "member", ["default"])
    response = client.get("/v1/model-channels", params={"pool": 1}, headers=member)
    assert response.status_code == 403
    assert "channels" not in response.json()
