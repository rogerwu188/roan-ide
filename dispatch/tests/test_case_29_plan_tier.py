"""every subscription account shows its plan tier, and Codex its own quota windows.

  .venv/bin/python tests/test_case_29_plan_tier.py

The worker learns the tier beside the usage probe it already runs:
  - codex: the plan type declared by this machine's login (~/.codex/auth.json: a plain plan_type / plan
    field, or the chatgpt_plan_type claim of the id_token, decoded in memory), and the rate_limits of the
    newest token_count event in ~/.codex/sessions (both windows, so 5h and 7d can be told apart);
  - claude_code: the plan its own config (~/.claude.json) declares, read next to the 5h/7d windows the probe
    already parses.
The token is used only inside the worker process: not in the heartbeat, not in the database, not on the
page, not in this test's output.

The server only gains fields: plan_tier / plan_label / plan_from, every window with its own remaining % and
reset time, and which window is the one blocking (several windows: named). /admin's machine card shows
「执行器 · 档位 · 各窗口剩余% · 重置时间」.

Everything here is fake data in a throwaway HOME and DB: no real account, login file or session is read.
"""
import base64
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ar-std29-"))
HOME = TMP / "home"
(HOME / ".codex").mkdir(parents=True)
# Pytest imports this module during collection. Keep the fake plan files local
# to these tests so later tests and their subprocesses inherit conftest's HOME.
if __name__ == "__main__":
    os.environ["HOME"] = str(HOME)
else:
    import pytest

    @pytest.fixture(autouse=True)
    def plan_home(monkeypatch):
        monkeypatch.setenv("HOME", str(HOME))


os.environ.update({"AGENT_RUNTIME_DB": str(TMP / "t.db"), "AGENT_RUNTIME_WORK_ROOT": str(TMP / "work")})
os.environ.pop("CODEX_HOME", None)
for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_BASE_URL", "OPENAI_API_KEY"):
    os.environ.pop(k, None)
os.environ.setdefault("AGENT_RUNTIME_API_KEY", "admin-key-for-std29")
os.environ.setdefault("AGENT_RUNTIME_WORKER_TOKEN", "shared-worker-token-for-std29")
(TMP / "work").mkdir()
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from common import config  # noqa: E402
from server import app as appmod  # noqa: E402
from worker import probe  # noqa: E402
from page_source import chinese  # noqa: E402

KEY = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}
SECRETS = ("tok-not-real-std29", "sk-not-real-std29", "refresh-not-real-std29", "prompt text never reported")
PAGE: dict = {}   # the /admin page fetched once, in the server test


def bearer(t: str) -> dict:
    return {"Authorization": "Bearer " + t}


def jwt(claims: dict, secret: str = "") -> str:
    """A JWT-shaped string whose payload carries the claims (the part codex reads, in memory only)."""
    def enc(o) -> str:
        return base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()
    return enc({"alg": "none"}) + "." + enc(claims) + "." + ("sig-" + secret if secret else "sig")


def write_auth(**kw) -> Path:
    f = HOME / ".codex" / "auth.json"
    f.write_text(json.dumps(kw))
    return f


def rollout(*events: dict) -> str:
    return "\n".join(json.dumps(e) for e in events) + "\n"


def token_count(primary: float, secondary: float, minutes=(300, 10080), nested: bool = True) -> dict:
    rl = {"primary": {"used_percent": primary, "window_minutes": minutes[0], "resets_in_seconds": 1800},
          "secondary": {"used_percent": secondary, "window_minutes": minutes[1], "resets_at": int(time.time()) + 5 * 86400}}
    payload = {"type": "token_count", "info": {"rate_limits": rl}} if nested else {"type": "token_count", "rate_limits": rl}
    return {"timestamp": "2026-12-13T20:00:00.000Z", "type": "event_msg", "payload": payload}


def session_file(day: str, name: str, text: str, mtime: float) -> Path:
    d = HOME / ".codex" / "sessions" / "2026" / "12" / day
    d.mkdir(parents=True, exist_ok=True)
    f = d / name
    f.write_text(text)
    os.utime(f, (mtime, mtime))
    return f


def test_plan_tier() -> None:
    """A plan declaration is read as a short id: 'ChatGPT_Pro', 'plus', 'max'..."""
    assert probe.plan_tier("ChatGPT_Pro") == "pro"
    assert probe.plan_tier("plus") == "plus"
    assert probe.plan_tier("MAX") == "max"
    assert probe.plan_tier("chatgpt_team_plan") == "team"
    assert probe.plan_tier("business") == "business"
    for bad in (None, "", "pro plan!", "<script>", 5, {"plan": "pro"}):
        assert probe.plan_tier(bad) is None, bad
    print("plan_tier: chatgpt_pro / plus / max / team_plan -> pro / plus / max / team; junk -> none")


def test_codex_plan() -> None:
    """Codex's own login states the tier: plainly, or in the id_token's chatgpt_plan_type claim."""
    token = jwt({"https://api.openai.com/auth": {"chatgpt_plan_type": "pro", "chatgpt_user_id": "u"}},
                secret="tok-not-real-std29")
    write_auth(auth_mode="chatgpt", tokens={"id_token": token, "access_token": "sk-not-real-std29",
                                            "refresh_token": "refresh-not-real-std29"})
    r = probe.codex_account()
    assert r["account_type"] == "subscription" and r["plan_tier"] == "pro" and r["plan_from"] == "login", r
    assert "tok-not-real-std29" not in json.dumps(r) and "sk-not-real-std29" not in json.dumps(r)
    # a plain declaration next to the login (no JWT needed)
    write_auth(auth_mode="chatgpt", plan_type="chatgpt_plus", tokens={"id_token": jwt({})})
    r = probe.codex_account()
    assert r["plan_tier"] == "plus" and r["plan_from"] == "login", r
    # no plan declared: nothing is claimed
    write_auth(auth_mode="chatgpt", tokens={"id_token": jwt({"https://api.openai.com/auth": {"chatgpt_user_id": "u"}})})
    r = probe.codex_account()
    assert r["account_type"] == "subscription" and "plan_tier" not in r, r
    # an API key has no subscription tier
    write_auth(auth_mode="apikey", OPENAI_API_KEY="sk-not-real-std29")
    r = probe.codex_account()
    assert r["account_type"] == "api" and "plan_tier" not in r, r
    print("codex plan: id_token chatgpt_plan_type=pro -> pro (login), plain plan_type=chatgpt_plus -> plus, "
          "nothing declared -> nothing claimed, API key -> none; the token never leaves the process")


def test_codex_rate_limits() -> None:
    """The newest session record's token_count carries both windows; the newest file wins."""
    older = session_file("12", "rollout-old.jsonl", rollout(token_count(10, 10)), time.time() - 7200)
    newer = session_file("13", "rollout-new.jsonl", rollout(
        {"timestamp": "2026-12-13T20:00:00.000Z", "type": "response_item",
         "payload": {"type": "message", "content": "prompt text never reported"}},
        token_count(97, 40)), time.time() - 60)
    q = probe.codex_rate_limits(HOME / ".codex")
    assert isinstance(q, dict) and "rate_limits" in q, q
    blob = json.dumps(q)
    assert "prompt text never reported" not in blob and "tok-not-real" not in blob, blob
    srv = appmod.quota_from_event(q)
    assert srv["pct"] == 3.0 and set(srv["windows"]) == {"300m", "10080m"}, srv
    assert srv["windows"]["10080m"]["remaining"] == 60.0, srv
    # the flat shape some codex versions write
    newer.write_text(rollout(token_count(50, 20, nested=False)))
    q2 = probe.codex_rate_limits(HOME / ".codex")
    assert appmod.quota_from_event(q2)["pct"] == 50.0, q2
    # nothing there -> nothing (never a made-up number)
    older.unlink()
    newer.unlink()
    assert probe.codex_rate_limits(HOME / ".codex") is None
    print("codex sessions: newest token_count -> both windows (97% used -> 3% left on 5h, 60% left on 7d); "
          "newest file wins; the session's text never leaves; none -> none")


def test_claude_plan() -> None:
    """Claude Code's own config may declare the plan; the account report carries it."""
    (HOME / ".claude.json").unlink(missing_ok=True)
    assert probe.claude_plan(Path.home()) == (None, None)
    (HOME / ".claude.json").write_text(json.dumps({"subscriptionType": "max", "numStartups": 3}))
    assert probe.claude_plan(Path.home()) == ("max", "login")
    r = probe.account_info("claude_code", "none")
    assert r["account_type"] == "subscription" and r["plan_tier"] == "max" and r["plan_from"] == "login", r
    (HOME / ".claude.json").write_text(json.dumps({"plan": "Pro"}))
    assert probe.account_info("claude_code", "none")["plan_tier"] == "pro"
    (HOME / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "x@example.invalid"}}))
    assert "plan_tier" not in probe.account_info("claude_code", "none")
    print("claude plan: ~/.claude.json subscriptionType=max -> max, plan=Pro -> pro, nothing -> nothing")


def test_server() -> None:
    """/v1/workers carries the tier and every window; the blocking one is named; nothing secret anywhere."""
    with TestClient(appmod.app) as c:
        def add(name: str, host: str) -> tuple:
            code = c.post("/v1/enroll", headers=KEY, json={}).json()["code"]
            tok = c.post("/w/enroll", json={"code": code, "name": name, "host": host}).json()["worker_token"]
            r = c.post("/w/register", headers=bearer(tok), json={"name": name, "host": host,
                                                                 "adapters": ["claude_code", "codex"], "max_concurrency": 5})
            return r.json()["worker_id"], tok

        def beat(w, usage) -> None:
            r = c.post("/w/heartbeat", headers=bearer(w[1]), json={"worker_id": w[0], "usage": usage})
            assert r.status_code == 200, r.text

        def usage(w) -> dict:
            card = next(x for x in c.get("/v1/workers", headers=KEY).json()["workers"] if x["id"] == w[0])
            return {x["adapter"]: x for x in card["usage"]}

        w = add("mac1", "m1")
        windows = {"rate_limits": {
            "primary": {"used_percent": 97.0, "window_minutes": 300, "resets_in_seconds": 1800},
            "secondary": {"used_percent": 40.0, "window_minutes": 10080, "resets_at": int(time.time()) + 5 * 86400}}}
        beat(w, {"codex": {"exec_mode": "cli", "account_type": "subscription", "health": "ok",
                           "plan_tier": "pro", "plan_from": "login", "quota": windows},
                 "claude_code": {"exec_mode": "cli", "account_type": "subscription", "health": "ok",
                                 "plan_tier": "max", "plan_from": "login"}})
        u = usage(w)
        cx = u["codex"]
        assert cx["plan_tier"] == "pro" and cx["plan_label"] == "Pro" and cx["plan_from"] == "login", cx
        assert cx["plan_from_label"] == "登录信息", cx
        assert cx["blocked"] and cx["pct"] == 3.0 and cx["window"] == "300m" and cx["window_label"] == "5h", cx
        assert [x["label"] for x in cx["windows"]] == ["5h", "7d"], cx["windows"]
        assert cx["windows"][0]["pct"] == 3.0 and cx["windows"][0]["reset"] and cx["windows"][1]["pct"] == 60.0, cx["windows"]
        assert cx["blocked_by"] == "5h", cx          # several windows: the one that stops tasks is named
        cl = u["claude_code"]
        assert cl["plan_label"] == "Max" and cl["windows"] is None and cl["blocked_by"] is None, cl
        # a plan id that is not a plain word, or a source nobody knows, is dropped
        beat(w, {"codex": {"plan_tier": "Pro<script>", "plan_from": "login"}})
        assert usage(w)["codex"]["plan_tier"] == "pro", usage(w)["codex"]     # kept from the good report
        beat(w, {"codex": {"plan_tier": "team", "plan_from": "made-up"}})
        assert usage(w)["codex"]["plan_tier"] == "pro", usage(w)["codex"]
        # windows are also readable when the tier is unknown; labels map the raw names
        assert appmod.window_label("five_hour") == "5h" and appmod.window_label("seven_day") == "7d"
        assert appmod.window_label("seven_day_opus") == "7d Opus" and appmod.window_label("10080m") == "7d"
        assert appmod.window_label("300m") == "5h", appmod.window_label("300m")
        # nothing secret: not in the API, not in the database, not on the page
        auth = write_auth(auth_mode="chatgpt", tokens={
            "id_token": jwt({"https://api.openai.com/auth": {"chatgpt_plan_type": "pro"}}, secret="tok-not-real-std29"),
            "access_token": "sk-not-real-std29", "refresh_token": "refresh-not-real-std29"})
        report = probe.codex_account()
        beats = usage(w)
        beat(w, {"codex": {"exec_mode": "cli", "account_type": "subscription", "health": "ok",
                           "plan_tier": report["plan_tier"], "plan_from": report["plan_from"], "quota": windows}})
        blob = c.get("/v1/workers", headers=KEY).text + c.get("/admin").text
        PAGE["html"] = chinese(c.get("/admin").text)
        rows = json.dumps(appmod.db.all("SELECT * FROM adapter_usage"), default=str)
        for secret in SECRETS:
            assert secret not in blob and secret not in rows, secret
        assert "plan_tier" in blob and "blocked_by" in blob
        cols = {r["name"] for r in appmod.db.all("PRAGMA table_info(adapter_usage)")}
        assert {"plan_tier", "plan_from", "plan_at"} <= cols, cols
        # no place to keep a credential: the token counter is a number of tokens used, not a token
        assert not {c_ for c_ in cols if "key" in c_ or "secret" in c_ or "auth" in c_
                    or ("token" in c_ and c_ != "used_tokens")}, cols
        assert beats["codex"]["plan_tier"] == "pro"
        print("server: plan_tier/plan_label/plan_from; every window with its % and reset; blocked_by names the "
              "5h window between two; junk ids and unknown sources dropped; no token in API, DB or /admin")


def test_admin_card() -> None:
    """The machine card renders 执行器 · 档位 · 各窗口剩余% · 重置时间 and names the blocking window."""
    html = PAGE["html"]
    for needle in ("档位", "u.plan_label", "u.windows", "blocked_by", "暂停派新任务", "额度不足"):
        assert needle in html, needle
    assert "${w.label} 剩 $" in html, "each window's own remaining %"
    print("admin: the card shows the tier, each window's remaining % with its reset, and which window blocks")


def test_migration() -> None:
    """An older database gains the three columns; opening it again is a no-op."""
    path = TMP / "old29.db"
    old = sqlite3.connect(path)
    old.executescript(appmod.SCHEMA)
    old.executescript(appmod.UI2_SCHEMA)
    old.commit()
    old.close()
    d = appmod.DB(str(path))
    cols = {r["name"] for r in d.all("PRAGMA table_info(adapter_usage)")}
    assert {"plan_tier", "plan_from", "plan_at"} <= cols, cols
    appmod.DB(str(path))
    print("migration: adapter_usage gains plan_tier / plan_from / plan_at; second open no-op")


if __name__ == "__main__":
    test_plan_tier()
    test_codex_plan()
    test_codex_rate_limits()
    test_claude_plan()
    test_server()
    test_admin_card()
    test_migration()
    print("example-change plan tier test: ok")


def test_overage_window_does_not_decide():
    import importlib, sys
    from server import app as A
    ev = {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
        "five_hour": {"utilization": 0.18, "resetsAt": 1797240000},
        "seven_day": {"utilization": 0.51, "resetsAt": 1797500000},
        "seven_day_overage_included": {"utilization": 1.0, "resetsAt": 1797500000}}}}
    q = A.quota_from_event(ev)
    assert q["window"] == "seven_day" and q["pct"] == 49.0, q
    assert "seven_day_overage_included" in q["windows"]
