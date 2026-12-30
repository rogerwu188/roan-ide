"""AR-3C-MCPHOST: /mcp accepts the configured public Host (behind the tunnel); DNS-rebinding protection
stays on for every other Host; the API key is still required.

In-process (FastAPI TestClient, throwaway DB, AGENT_RUNTIME_PUBLIC_HOST set to a test name)."""
import pytest
from fastapi.testclient import TestClient

from server import mcp_app
from test_case_48_project_display_name import ADMIN, runtime  # noqa: F401

PUBLIC = "agents.example-public.test"
KEY = ADMIN["Authorization"].removeprefix("Bearer ")
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "3c-test", "version": "0"}}}


def test_transport_settings():
    s = mcp_app.transport_security("")
    assert s.enable_dns_rebinding_protection and s.allowed_hosts == mcp_app.LOCAL_HOSTS
    s = mcp_app.transport_security(PUBLIC)
    assert s.enable_dns_rebinding_protection and PUBLIC in s.allowed_hosts
    assert f"https://{PUBLIC}" in s.allowed_origins


@pytest.fixture
def post(runtime, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", PUBLIC)
    s, _ = runtime
    # The app builds its own /mcp once per process, maybe before this test: build one that reads the setting above.
    from contextlib import asynccontextmanager
    from fastapi import FastAPI
    from starlette.routing import Route
    server, endpoint = mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint)])) as c:
        def send(host, key=KEY, origin=None):
            h = {"Host": host, "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
            if key:
                h["Authorization"] = "Bearer " + key
            if origin:
                h["Origin"] = origin
            return c.post("/mcp", json=INIT, headers=h)
        yield send


def test_public_and_local_host_are_served(post):
    r = post(PUBLIC)
    assert r.status_code == 200 and r.json()["result"]["serverInfo"]["name"] == "agent-runtime", r.text
    assert post(PUBLIC, origin=f"https://{PUBLIC}").status_code == 200
    assert post("127.0.0.1:8787").status_code == 200


def test_other_host_and_origin_are_refused(post):
    for other in ("evil.example.com", "agents.example-public.test.evil.com", "testserver"):
        assert post(other).status_code == 421, other
    assert post(PUBLIC, origin="https://evil.example.com").status_code == 403


def test_key_is_still_required(post):
    for host in (PUBLIC, "evil.example.com"):
        assert post(host, key=None).status_code == 401, host
        assert post(host, key="wrong").status_code == 401, host
