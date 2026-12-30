import asyncio
from pathlib import Path

from test_lease_reconnect import runtime  # noqa: F401
from page_source import chinese


def test_heartbeat_rebuild_count_on_worker_card(runtime):
    s, clock = runtime
    for count in (2, -1, True, "3", None):
        asyncio.run(s.heartbeat(s.HeartbeatIn(worker_id="a", network_rebuilds=count)))
        assert s.worker_view(s.require_worker("a"))["network_rebuilds"] == 2
    html = chinese((Path(s.__file__).parent / "static/admin.html").read_text())
    assert '`网络连接已自动重建 ${w.network_rebuilds} 次`' in html
