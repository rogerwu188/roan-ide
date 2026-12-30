"""M4C: per-worker tokens from enrollment, revocable one machine at a time (in-process, throwaway DB).
Tokens are compared, never printed.
"""
from fastapi.testclient import TestClient

from test_case_48_project_display_name import ADMIN as KEY, runtime  # noqa: F401

SHARED = "shared-worker-token-for-m4c"


def bearer(t: str) -> dict:
    return {"Authorization": "Bearer " + t}


def enroll(c, host: str, name: str) -> tuple[str, str]:
    code = c.post("/v1/enroll", headers=KEY).json()["code"]
    r = c.post("/w/enroll", json={"code": code, "name": name, "host": host})
    assert r.status_code == 200, r.text
    return r.json()["worker_id"], r.json()["worker_token"]


def register(c, tok: str, host: str, name: str):
    return c.post("/w/register", headers=bearer(tok),
                  json={"name": name, "host": host, "adapters": ["claude_code"], "max_concurrency": 1})


def hb(c, tok: str, wid: str) -> int:
    return c.post("/w/heartbeat", headers=bearer(tok), json={"worker_id": wid}).status_code


def lease(c, tok: str, wid: str) -> int:
    return c.post("/w/lease?wait=0", headers=bearer(tok), json={"worker_id": wid}).status_code


def test_own_tokens(runtime, monkeypatch):  # noqa: F811
    appmod, _ = runtime
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", SHARED)
    with TestClient(appmod.app) as c:
        a, ta = enroll(c, "hostA", "a")
        b, tb = enroll(c, "hostB", "b")
        assert ta != tb and SHARED not in (ta, tb) and len(ta) >= 43 and len(tb) >= 43
        print(f"two machines enrolled: {a}, {b}; tokens differ, neither is the shared token")
        assert register(c, ta, "hostA", "a").status_code == 200
        assert register(c, tb, "hostB", "b").status_code == 200
        assert hb(c, ta, a) == 200 and hb(c, tb, b) == 200 and lease(c, ta, a) == 200
        print("each registers / heartbeats / leases with its own token: 200")

        # impersonation: a token only acts for its own worker_id
        assert register(c, ta, "hostB", "b").status_code == 401
        assert register(c, ta, "hostA", "other").status_code == 401
        assert hb(c, ta, b) == 401 and lease(c, ta, b) == 401
        assert c.post("/w/deregister", headers=bearer(ta), json={"worker_id": b}).status_code == 401
        assert c.post("/w/register", headers=bearer(ta), json={"id": b, "name": "a", "host": "hostA"}).status_code == 401
        assert hb(c, "wkt_" + "x" * 43, a) == 401 and hb(c, "", a) == 401
        print("A's token acting as B (register/heartbeat/lease/deregister/id override): 401; unknown token: 401")

        # shared legacy token: still fine for legacy workers, refused for ids that have their own token
        assert register(c, SHARED, "legacyhost", "worker").status_code == 200
        assert hb(c, SHARED, "legacyhost:worker") == 200
        assert hb(c, SHARED, a) == 401 and register(c, SHARED, "hostA", "a").status_code == 401
        kinds = {w["id"]: w["token"] for w in c.get("/v1/workers", headers=KEY).json()["workers"]}
        assert kinds == {a: "own", b: "own", "legacyhost:worker": "shared"}, kinds
        print(f"shared token: legacy worker 200; cannot act for {a} (401); /v1/workers token: {kinds}")

        # revoke A: A is out at once, B unaffected
        assert c.post(f"/v1/workers/{a}/revoke").status_code == 401
        r = c.post(f"/v1/workers/{a}/revoke", headers=KEY)
        assert r.status_code == 200 and r.json()["tokens_revoked"] == 1, r.text
        assert hb(c, ta, a) == 401 and lease(c, ta, a) == 401 and register(c, ta, "hostA", "a").status_code == 401
        assert register(c, SHARED, "hostA", "a").status_code == 401
        assert hb(c, tb, b) == 200 and lease(c, tb, b) == 200
        ws = {w["id"]: w for w in c.get("/v1/workers", headers=KEY).json()["workers"]}
        assert ws[a]["status"] == "revoked" and ws[a]["token"] == "revoked" and ws[b]["status"] == "online"
        print(f"revoke {a}: its /w/* 401 (token and shared token), listed as revoked; {b} still 200")
        r = c.post("/v1/workers/legacyhost:worker/revoke", headers=KEY)
        assert r.status_code == 409 and r.json()["error_code"] == "SHARED_TOKEN"
        assert c.post("/v1/workers/nope:nope/revoke", headers=KEY).status_code == 404
        r = c.post(f"/v1/workers/{a}/revoke", headers=KEY)
        assert r.status_code == 409 and r.json()["error_code"] == "ALREADY_REVOKED"
        print("revoke a shared-token worker -> 409 SHARED_TOKEN; unknown -> 404; twice -> 409 ALREADY_REVOKED")

        # re-enrolling the same machine gives a new token and kills the old one
        a2, ta2 = enroll(c, "hostA", "a")
        assert a2 == a and ta2 != ta
        assert register(c, ta2, "hostA", "a").status_code == 200 and hb(c, ta, a) == 401
        b2, tb2 = enroll(c, "hostB", "b")
        assert hb(c, tb, b) == 401 and hb(c, tb2, b) == 200
        print("re-enroll: new token works, the previous one is 401")

        # deregister (uninstall) removes the worker and its token rows
        assert c.post("/w/deregister", headers=bearer(tb2), json={"worker_id": b}).status_code == 200
        assert not appmod.db.one("SELECT 1 FROM worker_tokens WHERE worker_id=?", b)
        assert hb(c, tb2, b) == 401
        print("deregister with own token: worker and its token rows removed")

        dump = repr(appmod.db.all("SELECT * FROM worker_tokens")) + repr(appmod.db.all("SELECT * FROM workers"))
        for t in (ta, tb, ta2, tb2):
            assert t not in dump
        rows = appmod.db.all("SELECT token_hash FROM worker_tokens")
        assert all(len(r["token_hash"]) == 64 for r in rows)
        print(f"DB: {len(rows)} token rows, sha256 only; no plaintext token anywhere")

        html = c.get("/admin").text
        assert "共用 token" in html and "确认吊销" in html and "wkt_" not in html
        print("/admin: 共用 token label + 吊销/确认吊销 in the page, no token inside")
