"""Measure the finished layout, including responses triggered by a click, without sleeping for every state."""
import os
import time
from functools import lru_cache

import pytest
from anyio.from_thread import start_blocking_portal

from test_case_48_project_display_name import runtime  # noqa: F401


@pytest.fixture
def sample_site(runtime, monkeypatch):  # noqa: F811
    """Use one event loop for the test client, without starting scheduler background services."""
    _, client = runtime
    with start_blocking_portal() as portal:
        monkeypatch.setattr(client, "portal", portal)
        yield runtime


def track(page):
    """Only the document being measured. The API demo intentionally holds requests open in its iframe."""
    if hasattr(page, "ui_pending"):
        return
    pending = page.ui_pending = set()

    def started(request):
        if request.resource_type in ("fetch", "xhr") and request.frame == page.main_frame:
            pending.add(request)

    page.on("request", started)
    page.on("requestfinished", pending.discard)
    page.on("requestfailed", pending.discard)


def ready(page):
    deadline = time.monotonic() + 15
    while True:
        # Let promise callbacks start dependent reads, and give Chrome a paint after the last response.
        page.evaluate("""async () => {
            await document.fonts.ready;
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        }""")
        pending = getattr(page, "ui_pending", None)
        if not pending:
            return
        if time.monotonic() > deadline:
            raise AssertionError("Unfinished UI requests: " + ", ".join(r.url for r in pending))


class SampleReads:
    """Reuse the read-only fixture between viewports. The scene can still customize each response separately."""
    def __init__(self, client):
        self.client = client
        self.sample = None
        self.read = lru_cache(maxsize=128)(self._read)

    def _read(self, sample, host, url, headers):
        return self.client.get(url, headers=dict(headers))

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def request(self, method, url, **kwargs):
        if method != "GET":
            self.read.cache_clear()
        elif not any(v is not None for k, v in kwargs.items() if k != "headers"):
            return self.read(self.sample, os.getenv("AGENT_RUNTIME_PUBLIC_HOST"), url, tuple((kwargs.get("headers") or {}).items()))
        return self.client.request(method, url, **kwargs)
