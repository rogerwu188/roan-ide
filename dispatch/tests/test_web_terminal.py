"""Real local HTTP, WebSockets, worker and PTYs. Only synthetic CLI data."""
import asyncio
import base64
import json
import os
import secrets
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from playwright.sync_api import expect, sync_playwright
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from browser_env import needs_chrome
from common import web_terminal as wire
from server import web_terminal as relay
from test_openai_entry import ADMIN, WORKER, empty_db, live  # noqa: F401
from worker import web_terminal as wt

WID = "demo-cloud:w"
TICKET = "/v1/terminal/ticket"


def eventually(condition, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return
        time.sleep(.05)
    assert condition()


def account(s, role):
    token = secrets.token_urlsafe(24)
    email = role + "@example.org"
    s.db.run("INSERT INTO members(project,email,name,role,instance_id,created_at) VALUES(?,?,?,?,?,?)",
             s.project(), email, "Demo", role, secrets.token_hex(12), s.now())
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(token), s.project(), email, s.now(3600))
    return token


@pytest.fixture
def site(live, tmp_path, monkeypatch):
    s, _, c, _ = live
    monkeypatch.setattr(s, "package_info", lambda: {})
    monkeypatch.setenv("SHELL", "/bin/bash")
    # A private login profile gives the screenshot a fictional prompt and CLI path.
    home = tmp_path / "user"
    home.mkdir()
    (home / ".bash_profile").write_text("export PS1='demo@cloud:~$ ' PATH=\"$HOME/bin:$PATH\" HISTFILE=/dev/null\n")
    (home / ".hushlogin").touch()
    (home / "bin").mkdir()
    monkeypatch.setattr(wt, "shell_env", lambda: {
        "HOME": str(home), "PATH": str(home / "bin") + ":/usr/bin:/bin", "SHELL":"/bin/bash",
        "HISTFILE":"/dev/null", "LANG":"C.UTF-8", "TERM":"xterm-256color"})
    base = str(c.base_url).rstrip("/")
    def register(wid, features):
        host, name = wid.split(":")
        r = c.post("/w/register", headers=WORKER, json=dict(host=host, name=name, features=features,
                   adapters=["claude_code", "codex"], machine={"os":"Linux", "name":"demo-cloud"}))
        assert r.status_code == 200, r.text
    register(WID, [wire.FEATURE])
    admin = account(s, "admin")
    member = account(s, "member")
    def headers(token=admin):
        return {"X-AR-Session":"1", "Origin":base, "Cookie":f"{s.SESSION_COOKIE}={token}"}
    def ticket(wid=WID, **kw):
        return c.post(TICKET, headers=headers() | kw, json={"worker_id":wid})
    def websocket(token=admin, origin=base):
        return connect("ws"+base[4:]+"/v1/terminal/channel", origin=origin, open_timeout=4, close_timeout=1,
                       additional_headers={"Cookie":headers(token)["Cookie"]})
    return SimpleNamespace(**locals())


@pytest.fixture
def station(site, monkeypatch):
    # Use the actual worker registration and terminal loop. Skip unrelated
    # scheduling, provisioning and cleanup loops on the shared test host.
    from worker import main
    monkeypatch.setenv("AGENT_RUNTIME_SERVER_URL", site.base)
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_NAME", "w")
    monkeypatch.setenv("AGENT_RUNTIME_AUTO_UPGRADE", "0")
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(site.home / "work"))
    monkeypatch.setenv("AGENT_RUNTIME_ADAPTERS", "claude_code,codex")
    monkeypatch.setattr(main, "available", lambda names: list(names))
    monkeypatch.setattr(main, "resolve_programs", lambda force=False: {})
    worker = main.Worker()
    site.worker = worker
    worker.host = WID.split(":")[0]
    worker.work_root_warning = None  # the demo uses the temporary directory as its work disk
    async def machine():
        return {"machine":{"os":"Linux", "name":"demo-cloud"}}
    worker.machine_report = machine
    loop = asyncio.new_event_loop()
    daemon = wt.Station()
    async def run():
        try:
            await asyncio.wait_for(worker.register(), 10)
            await daemon.run(worker)
        finally:
            await worker.http.aclose()
    task = loop.create_task(run())
    thread = threading.Thread(target=loop.run_until_complete, args=(asyncio.gather(task, return_exceptions=True),))
    thread.start()
    try:
        eventually(lambda: WID in site.s.db.terminals.workers, seconds=12)
        yield daemon
    finally:
        loop.call_soon_threadsafe(task.cancel)
        thread.join(10)
        assert not thread.is_alive()
        loop.close()


def hello(ws, ticket):
    public = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        Encoding.X962, PublicFormat.UncompressedPoint)
    ws.send(json.dumps({"ticket":ticket, "key":base64.b64encode(public).decode()}))
    return json.loads(ws.recv(timeout=3))


def test_guards(site, monkeypatch):
    h = site.headers()
    c = site.c
    assert site.ticket().status_code == 200
    assert site.ticket(Origin="https://foreign.example.org").status_code == 403
    assert site.ticket(Origin="null").status_code == 403
    for bad in (ADMIN, site.headers(site.member), {"Origin":site.base}, h | {"X-AR-Session":""}):
        assert c.post(TICKET, headers=bad, json={"worker_id":WID}).status_code in (401,403)
    for opts in ({"token":site.member}, {"origin":"https://foreign.example.org"}, {"token":"unknown"}):
        with pytest.raises(InvalidStatus):
            site.websocket(**opts)
    site.register("legacy:w", [])
    assert site.ticket("legacy:w").status_code == 404
    assert site.ticket("other-site:w").status_code == 404
    rows = c.get("/v1/workers", headers=h).json()["workers"]
    assert [w["id"] for w in rows if w.get("web_terminal")] == [WID]
    assert "web_terminal" not in [k for row in c.get("/v1/workers", headers=site.headers(site.member)).json()["workers"] for k in row]
    from worker import main
    monkeypatch.setenv("AGENT_RUNTIME_CLOUD_ID", "a" * 32)
    assert wire.FEATURE in main.worker_features()
    monkeypatch.setenv("AGENT_RUNTIME_WEB_TERMINAL", "0")
    assert wire.FEATURE not in main.worker_features()
    assert not wt.enabled()
    monkeypatch.delenv("AGENT_RUNTIME_WEB_TERMINAL")
    monkeypatch.setattr(wt.sys, "platform", "darwin")
    assert wt.enabled()
    monkeypatch.setattr(wt.sys, "platform", "win32")
    assert not wt.enabled()


def test_site_binding_and_ticket(site, monkeypatch):
    # A different admin session, even for the same member, cannot use the grant.
    other = secrets.token_urlsafe(24)
    site.s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
                  site.s.token_hash(other), site.s.project(), "admin@example.org", site.s.now(3600))
    with site.websocket(token=other) as ws, pytest.raises(ConnectionClosed):
        hello(ws, site.ticket().json()["ticket"])
    token = site.ticket().json()["ticket"]
    with site.websocket() as ws:
        assert hello(ws, token)["op"] == "session"
        ws.send('{"op":"close"}')
    with site.websocket() as ws, pytest.raises(ConnectionClosed):
        hello(ws, token)
    monkeypatch.setattr(relay, "TICKET_SECONDS", 0)
    with site.websocket() as ws, pytest.raises(ConnectionClosed):
        hello(ws, site.ticket().json()["ticket"])
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "mirror.example.org")
    assert site.ticket().status_code == 403
    assert site.ticket(Host="mirror.example.org", Origin="https://mirror.example.org").status_code == 404
    # A mirror must bind its own terminal, even for a database copied from another site.
    site.s.machine_types.initialize(site.s.db)
    mirror = "cloud-" + "d" * 32 + ":m"
    site.register(mirror, [wire.FEATURE])
    monkeypatch.setattr(relay, "TICKET_SECONDS", 15)
    headers = {"Host":"mirror.example.org", "Origin":"https://mirror.example.org"}
    assert site.ticket(mirror, **headers).status_code == 200
    assert site.ticket(WID, **headers).status_code == 404
    assert site.ticket(mirror, Host="mirror.example.org", Origin="https://main.example.org").status_code == 403
    assert "wtOpen" in site.c.get("/admin", headers=headers).text


def test_limit_and_logout(site, station):
    site.register("demo-cloud:w2", [wire.FEATURE])
    sockets = []
    try:
        for _ in range(3):
            ws = site.websocket()
            sockets.append(ws)
            assert hello(ws, site.ticket().json()["ticket"])["op"] == "session"
            assert json.loads(ws.recv(timeout=3))["op"] == "ready"
        assert site.ticket().status_code == site.ticket("demo-cloud:w2").status_code == 409
        assert site.s.db.one("SELECT COUNT(*) n FROM tasks")["n"] == 0
        assert site.s.worker_load(WID) == 0
        site.s.db.run("DELETE FROM sessions_web")
        eventually(lambda: not station.windows)
    finally:
        for ws in sockets:
            ws.close()


@pytest.mark.parametrize("timer", ["GRACE", "IDLE"])
def test_timeout(site, station, timer, monkeypatch):
    assert (wire.GRACE, wire.IDLE) == (60, 1800)
    monkeypatch.setattr(wire, timer, .75)
    with site.websocket() as ws:
        sid = hello(ws, site.ticket().json()["ticket"])["id"]
        assert json.loads(ws.recv(timeout=3))["op"] == "ready"
        child = station.windows[sid].child
        if timer == "GRACE":
            ws.close()
        eventually(lambda: not station.windows)
        assert child.poll() is not None
        eventually(lambda: not site.s.db.terminals.windows)


def test_unresponsive_station(site, monkeypatch):
    monkeypatch.setattr(wire, "GRACE", .75)
    with connect("ws"+site.base[4:]+wire.WORKER, additional_headers=WORKER) as silent:
        silent.send(json.dumps({"worker_id":WID}))
        assert json.loads(silent.recv(timeout=3))["op"] == "sync"
        with site.websocket() as ws:
            hello(ws, site.ticket().json()["ticket"])
            assert json.loads(silent.recv(timeout=3))["op"] == "open"
            assert json.loads(silent.recv(timeout=3))["op"] == "close"
            eventually(lambda: not site.s.db.terminals.windows)


@pytest.fixture
def page(site, station):
    errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        context = browser.new_context(locale="zh-CN", viewport={"width":1360,"height":900},
                                      permissions=["clipboard-read", "clipboard-write"])
        context.add_cookies([dict(name=site.s.SESSION_COOKIE, value=site.admin, url=site.base, httpOnly=True)])
        tab = context.new_page()
        tab.add_init_script("""localStorage.ar_lang='zh';
            const Original = WebSocket;
            window.WebSocket = class extends Original {
              constructor(url, ...opts) {
                super(url, ...opts);
                if (url.includes('/terminal/')) window.latest = this;
              }
            }""")
        tab.on("pageerror", lambda err: errors.append(str(err)))
        tab.goto(site.base + "/admin#devices")
        expect(tab.locator(".wtOpen")).to_be_visible(timeout=15000)
        yield tab
        browser.close()
    assert not errors


def shot(page, name):
    if folder := os.environ.get("TERMINAL_SHOTS"):
        target = Path(folder) / f"{name}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(target))


@needs_chrome
def test_delayed_window(site, station, page, monkeypatch):
    opening, resume = threading.Event(), threading.Event()
    handle = station.handle
    async def delay(socket, frame):
        if frame["op"] == "open":
            opening.set()
            await asyncio.to_thread(resume.wait, 12)
        await handle(socket, frame)
    monkeypatch.setattr(station, "handle", delay)
    page.get_by_role("button", name="打开终端", exact=True).click()
    try:
        assert opening.wait(5)
        expect(page.locator(".wtStatus")).to_have_text("正在连接")
    finally:
        resume.set()
    expect(page.locator(".wtScreen")).to_contain_text("demo@cloud")
    page.locator(".wtClose").click()
    eventually(lambda: not station.windows)


@needs_chrome
def test_first_connection_retries_until_one_deadline(page, station):
    # Fail only the terminal handshake. No ready frame, even after several tickets.
    page.evaluate("""() => {
        window.realSocket = WebSocket;
        window.attempts = 0;
        window.WebSocket = class extends realSocket {
          constructor(url, ...args) {
            if (!url.endsWith("/v1/terminal/channel")) return new realSocket(url, ...args);
            window.attempts++;
            const ws = {close() {}};
            queueMicrotask(() => ws.onclose({code:1006}));
            return ws;
          }
        };
    }""")
    page.clock.install()
    page.locator(".wtOpen").click()
    eventually(lambda: page.evaluate("window.attempts") >= 2)
    status = page.locator(".wtStatus")
    retry = page.get_by_role("button", name="重试", exact=True)
    expect(status).to_have_text("正在连接")
    page.clock.fast_forward(9000)
    expect(status).to_have_text("正在连接")
    expect(retry).to_have_count(0)
    page.clock.fast_forward(6000)
    expect(status).to_have_text("暂时连不上这台终端，请稍后再试")
    expect(retry).to_be_visible()
    attempts = page.evaluate("window.attempts")
    page.clock.fast_forward(2000)
    assert page.evaluate("window.attempts") == attempts
    page.evaluate("() => { window.WebSocket = window.realSocket; }")
    retry.click()
    expect(status).to_have_text("已连接")
    expect(retry).to_have_count(0)
    page.locator(".wtClose").click()
    eventually(lambda: not station.windows)


@needs_chrome
def test_shell(site, station, page, caplog, capfd):
    start = time.monotonic()
    page.locator(".wtOpen").click()
    expect(page.locator(".wtStatus")).to_have_text("已连接", timeout=3000)
    screen = page.locator(".wtScreen")
    expect(screen).to_contain_text("demo@cloud", timeout=3000)
    elapsed = time.monotonic() - start
    assert elapsed < 3
    def enter(command):
        page.keyboard.insert_text(command)
        page.keyboard.press("Enter")
    enter("echo 你好，欢迎使用终端")
    expect(screen).to_contain_text("你好，欢迎使用终端")
    shot(page, "terminal-desktop")
    enter("stty size > dimensions; echo $$ > shellpid")
    home = site.home
    eventually(lambda: (home / "shellpid").exists())
    before = (home / "dimensions").read_text()
    page.set_viewport_size({"width":390,"height":844})
    page.wait_for_timeout(350)
    enter("clear")
    enter("echo 你好，欢迎使用终端")
    expect(screen).to_contain_text("你好，欢迎使用终端")
    page.wait_for_timeout(150)
    shot(page, "terminal-mobile")
    enter("stty size > updated")
    eventually(lambda: (home / "updated").exists() and (home / "updated").stat().st_size)
    assert int(before.split()[1]) > int((home / "updated").read_text().split()[1])
    first = next(iter(station.windows.values()))
    page.evaluate("window.latest.close(4001)")
    expect(page.locator(".wtStatus")).to_contain_text("断开")
    expect(page.locator(".wtStatus")).to_have_text("已连接", timeout=6000)
    assert next(iter(station.windows.values())) is first
    original = station.socket
    asyncio.run_coroutine_threadsafe(original.close(), first.task.get_loop()).result(5)
    eventually(lambda: station.socket and station.socket is not original)
    expect(page.locator(".wtStatus")).to_have_text("已连接", timeout=6000)
    assert next(iter(station.windows.values())) is first
    page.evaluate("navigator.clipboard.writeText('printf terminalPrivate123 | rev')")
    page.locator(".wtBar").get_by_text("粘贴").click()
    expect(screen).to_contain_text("terminalPrivate123")
    page.keyboard.press("Enter")
    expect(screen).to_contain_text("321etavirPlanimret")
    enter("sleep 90 & echo $! > childpid; sleep 90")
    eventually(lambda: (home / "childpid").exists())
    page.locator(".wtClose").click()
    eventually(lambda: not station.windows)
    for name in ("shellpid", "childpid"):
        with pytest.raises(ProcessLookupError):
            os.kill(int((home / name).read_text()), 0)
    audit = site.s.db.all("SELECT * FROM audit_log WHERE action IN ('terminal.open','terminal.close') ORDER BY id")
    assert [(a["action"],a["actor"],a["object"]) for a in audit] == [
        ("terminal."+a,"admin@example.org",WID) for a in ["open","close"]]
    logs = caplog.text + str(capfd.readouterr()) + repr(audit)
    assert "terminalPrivate123" not in logs and "321etavirPlanimret" not in logs
    print("Open to prompt (s)", round(elapsed, 3))
