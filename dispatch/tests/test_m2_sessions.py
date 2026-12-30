"""M2 acceptance: two-step session tasks resume context, and native session ids never leak.

Live test against the running local server + worker:
  .venv/bin/python tests/test_m2_sessions.py [claude_code] [codex]
Under pytest only test_scrub_* run. test_session_* are skipped: they send real prompts to real agents, and pytest
runs isolated from the machine's settings (tests/conftest.py), so it has neither the server's key nor a login.
"""
import json
import os
import random
import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from adapters.base import scrub  # noqa: E402
from common import config  # noqa: E402

live = pytest.mark.skip(reason="needs the running server and worker and logged-in Claude Code / Codex; "
                               "run python tests/test_m2_sessions.py on such a machine")


# ------------------------------------------------------------------ offline

def test_scrub_removes_ids_everywhere():
    sid = "0f6c1d2e-aaaa-bbbb-cccc-1234567890ab"
    value = [{"kind": "stdout", "payload": {"text": f"resumed {sid}", "nested": [sid, {"x": sid}]}}]
    out = scrub(value, {sid})
    assert sid not in json.dumps(out)
    assert out[0]["payload"]["nested"][1]["x"] == "[session]"


def test_scrub_noop_without_ids():
    v = {"a": 1}
    assert scrub(v, set()) is v


# ------------------------------------------------------------------ live

def client():
    import httpx
    return httpx.Client(base_url=config.get("AGENT_RUNTIME_SERVER_URL"), timeout=30,
                        headers={"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")})


def random_word() -> str:
    syl = ["ka", "lo", "mi", "ren", "tu", "va", "zor", "pel", "qui", "nax", "dro", "fen"]
    return "".join(random.choice(syl) for _ in range(4))


def wait(c, tid: str, timeout: int = 600) -> dict:
    t0 = time.time()
    while time.time() - t0 < timeout:
        t = c.get(f"/v1/tasks/{tid}").json()
        if t["status"] in ("succeeded", "failed", "cancelled"):
            return t
        time.sleep(2)
    raise AssertionError(f"{tid} did not finish in {timeout}s")


def sse_text(c, tid: str) -> str:
    chunks = []
    with c.stream("GET", f"/v1/tasks/{tid}/events", timeout=None) as r:
        for line in r.iter_lines():
            chunks.append(line)
            if line.startswith("event: end"):
                break
    return "\n".join(chunks)


def native_ids(session_key: str) -> list[str]:
    conn = sqlite3.connect(config.get("AGENT_RUNTIME_DB"))
    rows = conn.execute("SELECT native_session_id FROM sessions WHERE session_key=?", (session_key,)).fetchall()
    return [r[0] for r in rows if r[0]]


def run_session(adapter: str) -> dict:
    c = client()
    word = random_word()
    skey = f"m2-{adapter}-{int(time.time())}-{random.randint(1000, 9999)}"
    exposed = []  # every response body a caller can see

    r1 = c.post("/v1/tasks", json={
        "prompt": f"请记住这个词：{word}。现在只回答「记住了」，不要创建或修改任何文件。",
        "title": f"m2 {adapter} step1", "adapter": adapter, "session_key": skey,
        "idempotency_key": skey + "-1", "created_by": "m2-test"})
    assert r1.status_code == 201, r1.text
    exposed.append(r1.text)
    t1 = wait(c, r1.json()["id"])
    assert t1["status"] == "succeeded", t1

    r2 = c.post(f"/v1/tasks/{t1['id']}/messages", json={
        "prompt": "我刚才让你记住的那个词是什么？只回答这个词本身。", "idempotency_key": skey + "-2"})
    assert r2.status_code == 201, r2.text
    exposed.append(r2.text)
    t2 = wait(c, r2.json()["id"])
    assert t2["status"] == "succeeded", t2
    assert t2["session_key"] == skey and t2["adapter"] == adapter
    assert t2["worker_id"] == t1["worker_id"], "session must stay on the same worker"

    answer = (t2["result"] or {}).get("final_text") or ""
    assert word in answer, f"step 2 answered {answer!r}, expected {word!r}"

    ids = native_ids(skey)
    assert ids, "server should have stored a native session id"
    for tid in (t1["id"], t2["id"]):
        exposed.append(c.get(f"/v1/tasks/{tid}").text)
        exposed.append(c.get(f"/v1/tasks/{tid}/result").text)
        exposed.append(sse_text(c, tid))
    exposed.append(c.get("/v1/workers").text)
    blob = "\n".join(exposed)
    for i in ids:
        assert i not in blob, "native session id leaked through the caller API / events"

    started = [l for l in sse_text(c, t2["id"]).splitlines() if '"resumed": true' in l]
    assert started, "step 2 should have been started with a resumed session"
    return {"adapter": adapter, "word": word, "answer": answer.strip(), "step1": t1["id"], "step2": t2["id"],
            "worker": t2["worker_id"], "native_ids_checked": len(ids)}


@live
def test_session_claude_code():
    print(json.dumps(run_session("claude_code"), ensure_ascii=False))


@live
def test_session_codex():
    print(json.dumps(run_session("codex"), ensure_ascii=False))


if __name__ == "__main__":
    config.load_env()
    test_scrub_removes_ids_everywhere()
    test_scrub_noop_without_ids()
    print("offline scrub tests: ok", flush=True)
    for name in sys.argv[1:] or ["claude_code", "codex"]:
        print(json.dumps(run_session(name), ensure_ascii=False), flush=True)
