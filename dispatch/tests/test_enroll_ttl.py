"""AR-M4-ENROLL-TTL: the enrollment code lifetime cap comes from AGENT_RUNTIME_ENROLL_MAX_TTL_S.

  .venv/bin/python tests/test_enroll_ttl.py
Each case runs the server app in a fresh process (the cap is read at start), on a throwaway DB.
Codes are never printed.
"""
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CHILD = r"""
import json, sys
from fastapi.testclient import TestClient
from common import config
from server import app as appmod
key = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}
out = {"cap": appmod.ENROLL_TTL_SECONDS, "mint": {}}
with TestClient(appmod.app) as c:
    for ask in json.loads(sys.argv[1]):
        body = None if ask is None else {"ttl_seconds": ask}
        r = c.post("/v1/enroll", headers=key, json=body)
        assert r.status_code == 201, r.status_code
        m = r.json()
        out["mint"][str(ask)] = {"ttl": m["ttl_seconds"], "expires_at": m["expires_at"], "code_ok": m["code"].startswith("enr_")}
print(json.dumps(out))
"""


def run(value, asks):
    env = dict(os.environ)
    env["AGENT_RUNTIME_DB"] = str(Path(tempfile.mkdtemp(prefix="ar-ttl-")) / "test.db")
    env["AGENT_RUNTIME_ENROLL_MAX_TTL_S"] = value  # "" = unset (the local env file cannot fill it in)
    return subprocess.run([sys.executable, "-c", CHILD, json.dumps(asks)], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=60)


def parse(ts: str) -> float:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ").timestamp()


def main() -> None:
    p = run("", [None, 99999, 60])
    assert p.returncode == 0, p.stderr[-2000:]
    d = json.loads(p.stdout.strip().splitlines()[-1])
    assert d["cap"] == 900
    assert d["mint"]["None"]["ttl"] == 900 and d["mint"]["99999"]["ttl"] == 900 and d["mint"]["60"]["ttl"] == 60
    print("unset: cap 900; omitted -> 900, 99999 -> 900, 60 -> 60")

    t0 = datetime.utcnow().timestamp()
    p = run("7200", [None, 7200, 9000, 60, 0, -5])
    t1 = datetime.utcnow().timestamp()
    assert p.returncode == 0, p.stderr[-2000:]
    d = json.loads(p.stdout.strip().splitlines()[-1])
    got = {k: v["ttl"] for k, v in d["mint"].items()}
    assert d["cap"] == 7200
    assert got == {"None": 7200, "7200": 7200, "9000": 7200, "60": 60, "0": 1, "-5": 1}, got
    assert all(v["code_ok"] for v in d["mint"].values())
    for k, v in d["mint"].items():  # expires_at = mint time + ttl
        e = parse(v["expires_at"])
        assert t0 + v["ttl"] - 1 <= e <= t1 + v["ttl"] + 1, (k, v["expires_at"])
    print(f"7200: {got} (expires_at = now + ttl)")

    for bad in ("0", "-1", "abc", "7200.5", "1e3", "15m", " "):
        p = run(bad, [])
        if bad.strip() == "":
            assert p.returncode == 0, p.stderr[-2000:]  # blank = unset = 900
            continue
        assert p.returncode != 0, bad
        assert "AGENT_RUNTIME_ENROLL_MAX_TTL_S must be a positive integer" in p.stderr, p.stderr[-2000:]
    print("0, -1, abc, 7200.5, 1e3, 15m: server fails to start with a clear error (blank = default)")
    print("ok")


if __name__ == "__main__":
    main()
