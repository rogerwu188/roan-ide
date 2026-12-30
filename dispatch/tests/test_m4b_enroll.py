"""M4B: one-time enrollment codes (in-process, throwaway DB).

  .venv/bin/python tests/test_m4b_enroll.py
Codes and tokens are compared, never printed.
"""
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ["AGENT_RUNTIME_DB"] = str(Path(tempfile.mkdtemp(prefix="ar-m4b-")) / "test.db")
os.environ["AGENT_RUNTIME_ENROLL_MAX_TTL_S"] = ""  # empty = default cap 900, whatever the local env file says
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from common import config  # noqa: E402
from server import app as appmod  # noqa: E402

KEY = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}
TOKEN = config.get("AGENT_RUNTIME_WORKER_TOKEN")


def mint(c, **body) -> dict:
    r = c.post("/v1/enroll", headers=KEY, json=body or None)
    assert r.status_code == 201, r.status_code
    return r.json()


def redeem(c, code: str):
    return c.post("/w/enroll", json={"code": code, "name": "t", "host": "h"})


def main() -> None:
    with TestClient(appmod.app) as c:
        assert c.post("/v1/enroll").status_code == 401
        assert c.post("/v1/enroll", headers={"Authorization": "Bearer wrong"}).status_code == 401
        print("POST /v1/enroll: no key 401, wrong key 401")

        m = mint(c)
        assert m["ttl_seconds"] == 900 and m["code"].startswith("enr_") and len(m["code"]) >= 40
        r = redeem(c, m["code"])
        assert r.status_code == 200 and r.json()["worker_id"] == "h:t"
        assert r.json()["worker_token"].startswith("wkt_") and r.json()["worker_token"] != TOKEN
        print("fresh code (ttl 900s): redeemed once -> this machine's own worker token (not shown)")

        r = redeem(c, m["code"])
        assert r.status_code == 403 and r.json() == {"error_code": "ENROLL_CODE_USED"}, r.json()
        print("same code again -> 403 ENROLL_CODE_USED")

        e = mint(c, ttl_seconds=1)
        time.sleep(2.2)
        r = redeem(c, e["code"])
        assert r.status_code == 403 and r.json() == {"error_code": "ENROLL_CODE_EXPIRED"}, r.json()
        print("ttl 1s, redeemed after 2s -> 403 ENROLL_CODE_EXPIRED")

        r = redeem(c, "enr_" + "x" * 43)
        assert r.status_code == 403 and r.json() == {"error_code": "ENROLL_CODE_INVALID"}
        assert mint(c, ttl_seconds=99999)["ttl_seconds"] == 900
        print("unknown code -> 403 ENROLL_CODE_INVALID; ttl cannot exceed the 900s default cap")

        race = mint(c)
        results = []
        threads = [threading.Thread(target=lambda: results.append(redeem(c, race["code"]).status_code))
                   for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(results) == [200] + [403] * 7, results
        print("8 concurrent redeems of one code -> exactly one 200")

        rows = appmod.db.all("SELECT * FROM enroll_codes")
        dump = repr(rows)
        for code in (m["code"], e["code"], race["code"]):
            assert code not in dump
        assert TOKEN not in dump
        print(f"enroll_codes table: {len(rows)} rows, only sha256 hashes stored")

        html = c.get("/admin").text
        assert 'id="addDevice"' in html and "enr_" not in html
        print("/admin has the 添加设备 button and no code in the page itself")
    print("M4B enroll test: ok")


if __name__ == "__main__":
    main()
