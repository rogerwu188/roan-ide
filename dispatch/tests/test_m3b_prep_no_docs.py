"""M3B-PREP: before exposure, no auto-generated API docs; the API still requires its key.

Runs in-process (FastAPI TestClient, throwaway DB). With AR_LIVE_URL=<address> it also reads the same paths of that
running server.
"""
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from test_case_48_project_display_name import ADMIN, runtime  # noqa: F401

HIDDEN = ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect")


def check(get, label: str) -> None:
    for path in HIDDEN:
        code = get(path).status_code
        assert code == 404, f"{label} {path}: {code}"
    code = get("/v1/workers").status_code
    assert code == 401, f"{label} /v1/workers without key: {code}"
    print(f"{label}: {', '.join(HIDDEN)} -> 404; /v1/workers without key -> 401")


def test_in_process(runtime):  # noqa: F811
    s, _ = runtime
    with TestClient(s.app) as c:
        check(c.get, "in-process")
        assert c.get("/v1/workers", headers=ADMIN).status_code == 200
        assert c.get("/healthz").status_code == 200


@pytest.mark.skipif(not os.getenv("AR_LIVE_URL"), reason="reads a running server only when AR_LIVE_URL names one")
def test_live_server():
    url = os.environ["AR_LIVE_URL"].rstrip("/")
    assert httpx.get(url + "/healthz", timeout=10).status_code == 200
    check(lambda p: httpx.get(url + p, timeout=10), f"live {url}")
