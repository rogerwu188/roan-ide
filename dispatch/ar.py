#!/usr/bin/env python3
# Copyright (c) 2026 3 Body Labs. PolyForm Noncommercial 1.0.0: https://polyformproject.org/licenses/noncommercial/1.0.0
"""Agent Runtime entry point.

  ar.py init-env                 create/complete ~/.config/agent-runtime/env (secrets never printed)
  ar.py server | worker          run a component (systemd units call these)
  ar.py worker-check | deregister   installer helpers (use the worker env file)
  ar.py submit PROMPT [--key K] [--title T] [--session S] [--adapter claude_code|codex]   (no --adapter = any)
  ar.py message ID PROMPT [--key K]   next step in the same session
  ar.py get ID | result ID | events ID [--after N] | wait ID [--timeout S] | cancel ID | workers
  ar.py redirect ID --to SESSION | --run [--adapter A]    a ticket nobody received: elsewhere, or a run task
  ar.py submit PROMPT --kind inbox --target NAME   a ticket for session NAME (no worker takes it)
  ar.py inbox NAME               NAME's open tickets (queued = not received, running = received), full text
  ar.py ack ID                   mark a ticket received (queued -> running; again = no change)
  ar.py done ID RECEIPT          finish a ticket (-> succeeded), RECEIPT stored as its result ('-' = stdin)
  ar.py media models | image PROMPT [...] | video PROMPT [...]   生图/生视频: the scheduler calls the third-party
                                 API itself (no worker, no slot; the API key never leaves the server)
The client commands (submit ... workers) need only the standard library: the system python3 runs them.
Credentials come from the environment or the env files and are never printed.
"""
import argparse
import json
import os
import secrets
import sys
import time
from pathlib import Path
from urllib.parse import quote


def look_back():
    """An upgrade in place that has not reached the server yet: the kept copy of the previous version counts this
    start, and is put back if there were too many (worker/trial.py). Nothing of the new version is needed for it."""
    import subprocess
    base = Path(__file__).resolve().parent
    if not (base / ".ar-runtimes/trial.json").exists():
        return
    kept = base / ".ar-runtimes/previous"
    judge = kept if (kept / "worker/trial.py").exists() else base
    ask = "import sys; sys.path.insert(0, sys.argv[1]); from worker import trial; sys.exit(75 * trial.started(sys.argv[2]))"
    if subprocess.run([sys.executable, "-I", "-c", ask, str(judge), str(base)]).returncode == 75:
        os.execv(sys.executable, [sys.executable, *sys.argv])


if __name__ == "__main__" and sys.argv[1:2] == ["worker"] and "_AR_CONTROL_FD" not in os.environ:
    look_back()

from common import config
from common.version import USER_AGENT


def init_env() -> None:
    path = config.ENV_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    current = config.parse_env_file(path)
    wanted = {
        "AGENT_RUNTIME_API_KEY": lambda: secrets.token_urlsafe(32),
        "AGENT_RUNTIME_WORKER_TOKEN": lambda: secrets.token_urlsafe(32),
        "AGENT_RUNTIME_MAX_CONCURRENCY": lambda: "1",
        "AGENT_RUNTIME_WORKER_PATH": lambda: os.environ.get("PATH", ""),
    }
    added = [k for k in wanted if k not in current]
    with open(path, "a") as f:
        os.chmod(path, 0o600)
        for k in added:
            f.write(f"{k}={wanted[k]()}\n")
    print(f"{path}: added {added or 'nothing'} (values not shown)")


def worker_call(path: str) -> None:
    """Installer helpers: check URL + worker token by registering, or deregister this instance."""
    import socket

    import httpx
    from common import machine
    zh = (os.getenv("LC_ALL") or os.getenv("LC_MESSAGES") or os.getenv("LANG", "")).startswith("zh")
    config.load_env()
    url = config.get("AGENT_RUNTIME_SERVER_URL").rstrip("/")
    name, host = config.get("AGENT_RUNTIME_WORKER_NAME"), machine.worker_host(socket.gethostname())
    headers = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_WORKER_TOKEN"), "User-Agent": USER_AGENT}
    if path == "/w/deregister":
        body = {"worker_id": f"{host}:{name}"}
    else:  # same registration the worker itself sends, so a running instance is not disturbed
        if config.get("AGENT_RUNTIME_WORKER_PATH"):
            os.environ["PATH"] = config.get("AGENT_RUNTIME_WORKER_PATH")
        from adapters import available
        adapters = available([x.strip() for x in config.get("AGENT_RUNTIME_ADAPTERS").split(",")])
        if adapters:
            print(("可用工具：" if zh else "Tools found on PATH: ") + ", ".join(adapters))
        elif machine.is_cloud_host(host):
            print("找不到可用工具。使用个人订阅或本站 API 都需要安装 Claude Code 或 Codex。" if zh
                  else "No tools found on PATH. Install Claude Code or Codex to use a subscription or the site API.")
        else:
            print("找不到可用工具。请安装 Claude Code 或 Codex。" if zh
                  else "No tools found on PATH. Install Claude Code or Codex.")
        body = {"name": name, "host": host, "adapters": adapters,
                "max_concurrency": config.worker_concurrency(), "slot_cap": None,
                "slot_cap_hint": config.worker_slot_cap(),
                "version": "install-check"}
        if sys.platform.startswith("linux"):
            # This may be the host's first registration, before its service starts.
            body["machine"] = machine.read_identity() | machine.read_memory()
    try:
        r = httpx.post(url + path, json=body, headers=headers, timeout=15)
    except httpx.HTTPError as e:
        reason = type(e).__name__
        sys.exit(f"{path}：无法连接 {url}（{reason}）。" if zh else f"{path}: cannot reach {url} ({reason}).")
    if r.status_code == 401:
        sys.exit(f"{path}：{url} 拒绝了工位令牌（401）。" if zh else f"{path}: worker token rejected by {url} (401).")
    if path == "/w/deregister" and r.status_code == 404:
        print(f"工位 {host}:{name} 未登记。" if zh else f"Worker {host}:{name} was not registered.")
        return
    # Server responses can include localized labels and machine names. Keep them out of installer logs.
    if r.status_code >= 400:
        sys.exit(f"{path}：请求失败（HTTP {r.status_code}）。" if zh else f"{path}: HTTP {r.status_code}")
    try:
        r.json()
    except ValueError:
        sys.exit(f"{path}：站点响应无效。" if zh else f"{path}: Invalid site response.")
    print(f"{path}：成功。" if zh else f"{path}: ok")


CLIENT_ENV = Path(os.environ.get("AGENT_RUNTIME_CLIENT_ENV", Path.home() / ".config/agent-runtime/client.env"))


VIA_WORKER_TOKEN = False   # set by client(): this run is using the machine's worker token


class Reply:
    """What the commands below read from an answer (the same names httpx uses)."""
    def __init__(self, status: int, body: bytes, headers=None):
        self.status_code, self.content, self.headers = status, body, headers or {}

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.content)


def http(method: str, url: str, headers: dict, data=None, timeout: float = 30, stream: bool = False):
    """One request with the standard library only (the client commands run under the system python3,
    no httpx needed). An HTTP error status is an answer, not an exception. stream=True: the open response."""
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        return Reply(e.code, e.read(), dict(e.headers))
    if stream:
        return r
    with r:
        return Reply(r.status, r.read(), dict(r.headers))


class Http:
    """The scheduler as ar.py's client commands use it: get / post / put on a path, JSON in and out. A
    credential always goes to the address it came with (see client())."""
    def __init__(self, base_url: str, token: str, fallback=None):
        self.base_url = base_url.rstrip("/")
        self.headers = {"Authorization": "Bearer " + token, "User-Agent": USER_AGENT}
        self.fallback = fallback    # (base_url, token) of this machine's worker credentials, or None

    def request(self, method: str, path: str, json=None, params=None, timeout: float = 30, stream: bool = False):
        import urllib.parse
        global VIA_WORKER_TOKEN
        data, headers = None, dict(self.headers)
        if json is not None:
            data, headers["Content-Type"] = globals()["json"].dumps(json).encode(), "application/json"
        q = "?" + urllib.parse.urlencode(params) if params else ""
        try:
            response = http(method, self.base_url + path + q, headers, data, timeout, stream)
            if getattr(response, "status_code", None) == 409:
                from common.reconnect import reconnect
                dest = reconnect(self.base_url, response, CLIENT_ENV)
                if dest:
                    self.base_url = dest
                    return http(method, dest + path + q, headers, data, timeout, stream)
            return response
        except OSError as e:   # URLError, refused, timeout, DNS
            if self.fallback:
                # the key in this machine's env file is for a server that is not there (the machine used to be
                # the server): its own worker credentials and their server instead, from now on
                old, (self.base_url, token) = self.base_url, self.fallback
                self.base_url, self.fallback = self.base_url.rstrip("/"), None
                self.headers["Authorization"] = "Bearer " + token
                VIA_WORKER_TOKEN = True
                print(f"ar.py: {old} does not answer; using this machine's worker credentials for {self.base_url}",
                      file=sys.stderr)
                return self.request(method, path, json=json, params=params, timeout=timeout, stream=stream)
            if stream:
                raise
            sys.exit(f"cannot reach {self.base_url}: {getattr(e, 'reason', e)}")

    def get(self, path: str, **kw):
        return self.request("GET", path, **kw)

    def post(self, path: str, **kw):
        return self.request("POST", path, **kw)

    def put(self, path: str, **kw):
        return self.request("PUT", path, **kw)

    def delete(self, path: str, **kw):
        return self.request("DELETE", path, **kw)


def worker_pair():
    """(server URL, worker token) of this machine's worker, read from one file so that they belong together:
    the worker's env file. A per-worker token (wkt_...) is preferred over the old shared one."""
    files = [config.ENV_FILE] + sorted(config.ENV_FILE.parent.glob("worker*.env"))
    found = []
    for f in files:
        env = config.parse_env_file(f)
        tok = env.get("AGENT_RUNTIME_WORKER_TOKEN")
        if tok:
            found.append((env.get("AGENT_RUNTIME_SERVER_URL") or config.DEFAULTS["AGENT_RUNTIME_SERVER_URL"], tok))
    found.sort(key=lambda p: not p[1].startswith("wkt_"))
    return found[0] if found else None


def client() -> Http:
    """Which credential, and the address that belongs to it (never one source's credential on another's
    address). In order:
      1. this caller's own key: AGENT_RUNTIME_CLIENT_KEY from the process environment, else from client.env
         (what install/connect.sh writes, with its server next to it);
      2. the admin key: AGENT_RUNTIME_API_KEY from the process environment, else from the server's env file
         with that file's address;
      3. for both, AGENT_RUNTIME_SERVER_URL in the process environment names the server (as before);
      4. none of them: this machine's worker token with the address next to it in the worker's env file
         (enough for a session's inbox / ack / done / tickets to other sessions).
    A worker token given in the process environment goes with the environment's address."""
    global VIA_WORKER_TOKEN
    VIA_WORKER_TOKEN = False
    penv = {k: os.environ.get(k) or "" for k in ("AGENT_RUNTIME_CLIENT_KEY", "AGENT_RUNTIME_API_KEY",
                                                 "AGENT_RUNTIME_SERVER_URL", "AGENT_RUNTIME_WORKER_TOKEN")}
    blank = {k for k in ("AGENT_RUNTIME_CLIENT_KEY", "AGENT_RUNTIME_API_KEY") if os.environ.get(k) == ""}  # set to "": do not use
    cenv, fenv = config.parse_env_file(CLIENT_ENV), config.parse_env_file(config.ENV_FILE)
    default = config.DEFAULTS["AGENT_RUNTIME_SERVER_URL"]
    files_url = cenv.get("AGENT_RUNTIME_SERVER_URL") or fenv.get("AGENT_RUNTIME_SERVER_URL") or default
    wp = worker_pair()
    config.load_env()
    if penv["AGENT_RUNTIME_CLIENT_KEY"]:
        return Http(penv["AGENT_RUNTIME_SERVER_URL"] or files_url, penv["AGENT_RUNTIME_CLIENT_KEY"])
    if cenv.get("AGENT_RUNTIME_CLIENT_KEY") and "AGENT_RUNTIME_CLIENT_KEY" not in blank:
        return Http(penv["AGENT_RUNTIME_SERVER_URL"] or cenv.get("AGENT_RUNTIME_SERVER_URL") or files_url,
                    cenv["AGENT_RUNTIME_CLIENT_KEY"])
    if penv["AGENT_RUNTIME_API_KEY"]:
        return Http(penv["AGENT_RUNTIME_SERVER_URL"] or files_url, penv["AGENT_RUNTIME_API_KEY"])
    if fenv.get("AGENT_RUNTIME_API_KEY") and "AGENT_RUNTIME_API_KEY" not in blank:
        url = penv["AGENT_RUNTIME_SERVER_URL"] or fenv.get("AGENT_RUNTIME_SERVER_URL") or default
        return Http(url, fenv["AGENT_RUNTIME_API_KEY"], fallback=wp if wp and wp[1].startswith("wkt_") else None)
    VIA_WORKER_TOKEN = True
    if penv["AGENT_RUNTIME_WORKER_TOKEN"] and not (wp and wp[1] == penv["AGENT_RUNTIME_WORKER_TOKEN"]):
        return Http(penv["AGENT_RUNTIME_SERVER_URL"] or default, penv["AGENT_RUNTIME_WORKER_TOKEN"])
    if not wp:
        sys.exit("no credential: set AGENT_RUNTIME_CLIENT_KEY (or run the connect command from /admin), or use a "
                 "machine that has a worker installed")
    return Http(*wp)


def put_bytes(url: str, data: bytes, headers=None) -> Reply:
    """Upload straight to storage (a presigned URL; no credential of ours goes with it)."""
    try:
        return http("PUT", url, dict(headers or {}), data, timeout=600)
    except OSError as e:
        sys.exit(f"upload failed: {getattr(e, 'reason', e)}")


def upload_file(c, path: str, draft_id) -> dict:
    """register the file, PUT it straight to storage (in parts above 32 MB), complete.
    Only short-lived presigned URLs are used; no storage credential is needed here."""
    import hashlib
    import mimetypes
    p = Path(path).expanduser()
    if not p.is_file():
        raise SystemExit(f"no such file: {path}")
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    body = {"name": p.name, "size": p.stat().st_size, "sha256": h.hexdigest(), "mime": mime}
    if draft_id:
        body["draft_id"] = draft_id
    for _ in range(3):      # again from the first byte when the server changed its storage meanwhile
        a, r = send_file(c, p, body)
        if r.status_code != 409 or r.json().get("error_code") != "UPLOAD_RESTART":
            break
        c.delete(f"/v1/attachments/{a['id']}")
        body["draft_id"] = a["task_id"]
    if r.status_code != 200:
        fail(r)
    print(f"  {p.name}: uploaded ({body['size']} bytes)", file=sys.stderr)
    return a


def send_file(c, p: Path, body: dict) -> tuple:
    """One try: the registered attachment and the answer that ended it."""
    r = c.post("/v1/attachments", json=body)
    if r.status_code != 201:
        fail(r)
    a = r.json()
    up, parts = a["upload"], None
    with p.open("rb") as f:
        if up.get("multipart"):
            parts = []
            for n in range(1, up["parts"] + 1):
                r = c.post(f"/v1/attachments/{a['id']}/parts", json={"numbers": [n]})
                if r.status_code != 200:
                    return a, r
                url = r.json()["urls"][str(n)]
                pr = put_bytes(url, f.read(up["part_size"]))
                if pr.status_code != 200:
                    raise SystemExit(f"{p.name}: part {n} upload failed ({pr.status_code})")
                parts.append({"n": n, "etag": {k.lower(): v for k, v in pr.headers.items()}.get("etag", "")})
                print(f"  {p.name}: part {n}/{up['parts']}", file=sys.stderr)
        else:
            pr = put_bytes(up["url"], f.read(), up.get("headers"))
            if pr.status_code != 200:
                raise SystemExit(f"{p.name}: upload failed ({pr.status_code})")
    return a, c.post(f"/v1/attachments/{a['id']}/complete", json={"parts": parts})


def show(r) -> None:
    print(r.status_code, json.dumps(r.json(), ensure_ascii=False, indent=2))


def fail(r) -> None:
    """Print the server's error (no secrets in it) and exit 1."""
    try:
        detail = r.json()
    except ValueError:
        detail = r.text[:300]
    sys.exit(f"HTTP {r.status_code} {json.dumps(detail, ensure_ascii=False)}")


def cmd_media(c, a) -> None:
    """same server routes as the connector's list_media_models / generate_image / generate_video."""
    if a.media_cmd == "models":
        r = c.get("/v1/media/models")
        return show(r) if r.status_code == 200 else fail(r)
    images, draft = [], None
    for ref in a.image:
        if Path(ref).expanduser().is_file():    # a local file: uploaded first, then passed by its id
            up = upload_file(c, ref, draft)
            draft = up["task_id"]
            images.append(up["id"])
        else:
            images.append(ref)
    body = {"prompt": a.prompt, "model": a.model, "images": images or None, "aspect_ratio": a.aspect_ratio,
            "resolution": a.resolution, "project": a.project, "title": a.title, "source": "cli",
            "client_app": os.environ.get("AGENT_RUNTIME_CLIENT_APP") or None}
    if a.media_cmd == "video":
        body.update(duration=a.duration, generate_audio=None if a.audio is None else a.audio == "on")
    r = c.post(f"/v1/media/{a.media_cmd}", json={k: v for k, v in body.items() if v is not None})
    if r.status_code not in (200, 201):
        fail(r)
    show(r)


def cmd_events(c, tid: str, after: int, quiet: bool = False) -> int:
    from http.client import HTTPException
    n, delay = 0, 0.25
    while True:
        try:
            # The server pings every 15s. A quiet EOF or a partial frame is
            # resumable. Only the explicit end event closes the subscription.
            r = c.request("GET", f"/v1/tasks/{tid}/events", params={"after": after}, timeout=45, stream=True)
            if isinstance(r, Reply):
                if r.status_code not in (502, 503, 504):
                    fail(r)
            else:
                with r:
                    ev = {}
                    for raw in r:
                        line = raw.decode("utf-8", "replace").rstrip("\r\n")
                        if line.startswith(":"):
                            continue
                        if line:
                            k, _, v = line.partition(":")
                            ev[k] = v.lstrip()
                            continue
                        if ev.get("event") == "end":
                            return n
                        if ev.get("id", "").isdigit() and int(ev["id"]) > after:
                            after = int(ev["id"])
                            n += 1
                            delay = 0.25
                            if not quiet:
                                print(f"[{after}] {ev.get('event')}: {ev.get('data', '')[:300]}")
                        ev = {}
        except (OSError, HTTPException):
            pass
        time.sleep(delay)
        delay = min(delay * 2, 3)


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-env")
    sub.add_parser("server")
    sub.add_parser("worker")
    sub.add_parser("workers")
    sub.add_parser("projects", help="the projects this key can see")
    sub.add_parser("project-sessions", help="project sessions (of one project, or all this key can see)"
                   ).add_argument("project", nargs="?")
    sub.add_parser("worker-check")
    sub.add_parser("deregister")
    s = sub.add_parser("submit")
    s.add_argument("prompt")
    s.add_argument("--key")
    s.add_argument("--title")
    s.add_argument("--session")
    s.add_argument("--project", help="the project the task belongs to (a key issued for a project: always that one)")
    s.add_argument("--project-session", dest="project_session", metavar="NAME",
                   help="continue this project session (its name, or <project>/<name>): its machine, its conversation")
    s.add_argument("--adapter", help="claude_code or codex; omit to follow the dispatch policy")
    s.add_argument("--file", action="append", default=[], metavar="PATH",
                   help="attach a file (repeat for more); uploaded straight to storage before submitting")
    s.add_argument("--repo", help="the task's code: owner/name or a clone URL; the worker checks it out to repo/")
    s.add_argument("--base-ref", dest="base_ref", help="branch, tag or commit to start from (default: default branch)")
    s.add_argument("--task-type", choices=["coding", "other", "design"], help="design: a picture (no repo); omit for server classification")
    s.add_argument("--prompt-prefix", dest="prompt_prefix", metavar="RULE",
                   help="a task rule name of the project (name or name@version); its text goes before the prompt")
    s.add_argument("--prefer", choices=["subscription", "claude_code", "codex"],
                   help="soft preference within the dispatch policy. Omit to use the site's order and queue rules")
    s.add_argument("--pin-worker", dest="pin_worker", metavar="WORKER",
                   help="run it on this machine only (needs files/screen/software there): a worker id, or the "
                        "machine's number (示例工位, '示例工位机 W2'); prefer a machine with --prefer-worker instead")
    s.add_argument("--prefer-worker", dest="prefer_worker", metavar="WORKER",
                   help="prefer this machine first; if it does not take the order within 3 seconds, any eligible machine may")
    s.add_argument("--pin-strict", dest="pin_strict", choices=["true", "false"],
                   help="with --pin-worker: true always waits for that machine; false allows the same-OS auto release")
    s.add_argument("--timeout-s", type=int, metavar="S",
                   help="run task: warn only after S seconds (default 0, disabled)")
    s.add_argument("--idle-timeout-s", type=int, metavar="S",
                   help="run task: warn only after S seconds without progress (default 0, disabled)")
    s.add_argument("--push", nargs="?", const="true", metavar="BRANCH",
                   help="push the task's commits when it is done: to BRANCH, or to its own branch ar/<id>")
    s.add_argument("--kind", choices=["run", "inbox"], help="run (default) or inbox (a ticket for --target)")
    s.add_argument("--target", help="session name for an inbox ticket, e.g. C21")
    s.add_argument("--as", dest="submitter",
                   help="who sends it, shown in /admin (default: $AGENT_RUNTIME_SUBMITTER, else user@host)")
    s.add_argument("--client", choices=["desktop", "cli", "program"],
                   help="下单端: what you run in (default: $AGENT_RUNTIME_CLIENT, else cli); e.g. desktop when "
                        "a Claude / Codex desktop session runs ar.py")
    s.add_argument("--app", dest="client_app",
                   help="client name shown in brackets, e.g. 'Claude 桌面' (default: $AGENT_RUNTIME_CLIENT_APP)")
    sub.add_parser("inbox").add_argument("name")
    sub.add_parser("drain", help="cutover: on = hand out no new tasks (orders still queue), off, status"
                   ).add_argument("state", choices=["on", "off", "status"])
    mt = sub.add_parser("maintenance", help="停机维护 of one worker (admin): on = it takes no new order and hands back "
                        "what still runs after the drain time; off; status. A new version never does this")
    mt.add_argument("worker_id")
    mt.add_argument("state", choices=["on", "off", "status"])
    sub.add_parser("ack").add_argument("id")
    d = sub.add_parser("done")
    d.add_argument("id")
    d.add_argument("receipt", help="receipt text; '-' reads it from stdin")
    m = sub.add_parser("message")
    m.add_argument("id")
    m.add_argument("prompt")
    m.add_argument("--key")
    rd = sub.add_parser("redirect", help="a ticket nobody received yet: to another session, or made a run task")
    rd.add_argument("id")
    rd.add_argument("--to", metavar="SESSION", help="send it to this session instead")
    rd.add_argument("--run", action="store_true", help="make it a run task (a worker runs it)")
    rd.add_argument("--adapter")
    for name in ("get", "result", "cancel"):
        sub.add_parser(name).add_argument("id")
    e = sub.add_parser("events")
    e.add_argument("id")
    e.add_argument("--after", type=int, default=0)
    w = sub.add_parser("wait")
    w.add_argument("id")
    w.add_argument("--timeout", type=int, default=600)
    md = sub.add_parser("media", help="生图/生视频：调度中心直接调已接入的第三方 API（不派给执行机，密钥不下发）")
    msub = md.add_subparsers(dest="media_cmd", required=True)
    msub.add_parser("models", help="当前能用的生图、生视频模型和默认模型")
    for name in ("image", "video"):
        mp = msub.add_parser(name)
        mp.add_argument("prompt")
        mp.add_argument("--model")
        mp.add_argument("--image", action="append", default=[],
                        help="参考图：公网 http(s) 地址、已上传附件 id（a_...）或本机文件；可写多次")
        mp.add_argument("--aspect-ratio")
        mp.add_argument("--resolution")
        mp.add_argument("--project")
        mp.add_argument("--title")
        if name == "video":
            mp.add_argument("--duration", type=int)
            mp.add_argument("--audio", choices=["on", "off"], help="generate_audio")
    a = p.parse_args()

    if a.cmd == "init-env":
        return init_env()
    if a.cmd == "server":
        from server.app import main as m
        return m()
    if a.cmd == "worker":
        if "_AR_CONTROL_FD" in os.environ:
            from worker.main import main as m
        else:
            from worker.supervisor import main as m
        return m()
    if a.cmd == "worker-check":
        return worker_call("/w/register")
    if a.cmd == "deregister":
        return worker_call("/w/deregister")

    c = client()
    if c.fallback:   # settle which server this is before anything depends on it (who a ticket is sent as)
        c.get("/healthz", timeout=5)
        # Keep one identity for the entire command, including every part of a draft.
        c.fallback = None
    if a.cmd == "submit":
        import getpass
        import socket
        who = a.submitter or os.environ.get("AGENT_RUNTIME_SUBMITTER") or \
            (None if VIA_WORKER_TOKEN else   # worker token: the server names it (会话名@机器, or the worker's label)
             f"{getpass.getuser()}@{socket.gethostname().split('.')[0]}")
        body = {"prompt": a.prompt, "title": a.title, "idempotency_key": a.key, "session_key": a.session,
                "adapter": a.adapter, "created_by": "cli", "kind": a.kind, "target": a.target,
                "source": "cli", "submitter": who, "repo": a.repo, "base_ref": a.base_ref,
                "push": (True if a.push == "true" else a.push) if a.push else None,
                "timeout_s": a.timeout_s, "idle_timeout_s": a.idle_timeout_s, "pin_worker": a.pin_worker,
                "prefer_worker": a.prefer_worker,
                "pin_strict": None if a.pin_strict is None else a.pin_strict == "true",
                "prefer": a.prefer, "task_type": a.task_type, "project": a.project, "session": a.project_session,
                "prompt_prefix": a.prompt_prefix,
                "client": a.client or os.environ.get("AGENT_RUNTIME_CLIENT") or None,
                "client_app": a.client_app or os.environ.get("AGENT_RUNTIME_CLIENT_APP") or None}
        draft, ids = None, []
        for path in a.file:
            up = upload_file(c, path, draft)
            draft = up["task_id"]
            ids.append(up["id"])
        if ids:
            body["attachments"] = ids
        show(c.post("/v1/tasks", json={k: v for k, v in body.items() if v is not None}))
    elif a.cmd == "drain":
        r = c.get("/v1/drain") if a.state == "status" else c.put("/v1/drain", json={"on": a.state == "on"})
        if r.status_code != 200:
            fail(r)
        d = r.json()
        print(f"drain {'on since ' + d['since'] if d['drain'] else 'off'}; running {d['active']}, queued {d['queued']}"
              + ("; drained: safe to stop the server" if d["drained"] else ""))
    elif a.cmd == "maintenance":
        path = f"/v1/workers/{quote(a.worker_id, safe='')}/maintenance"
        r = c.get(path) if a.state == "status" else c.put(path, json={"on": a.state == "on"})
        if r.status_code != 200:
            fail(r)
        d = r.json()
        print(f"{d['worker_id']}: 停机维护 {'on since ' + d['since'] if d['maintenance'] else 'off'}; running {d['running']}")
    elif a.cmd == "inbox":
        r = c.get(f"/v1/inbox/{a.name}")
        if r.status_code != 200:
            fail(r)
        data = r.json()
        if not data["tasks"]:
            print(f"无新任务 {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}")
            return
        print(f"{a.name}: {len(data['tasks'])} 张未完成")
        for t in data["tasks"]:
            print(f"\n=== {t['id']}  {t['status']}  {t['created_at']}  {t.get('created_by') or ''}".rstrip())
            print(t["prompt"])
    elif a.cmd == "ack":
        r = c.post(f"/v1/tasks/{a.id}/ack")
        if r.status_code != 200:
            fail(r)
        t = r.json()
        print(f"{t['id']} {t['status']}" + ("" if t["changed"] else " (already received, unchanged)"))
    elif a.cmd == "done":
        receipt = sys.stdin.read() if a.receipt == "-" else a.receipt
        r = c.post(f"/v1/tasks/{a.id}/done", json={"receipt": receipt})
        if r.status_code != 200:
            fail(r)
        t = r.json()
        print(f"{t['id']} {t['status']}" + ("" if t["changed"] else " (already done with this receipt, unchanged)"))
    elif a.cmd == "message":
        body = {"prompt": a.prompt, "idempotency_key": a.key}
        show(c.post(f"/v1/tasks/{a.id}/messages", json={k: v for k, v in body.items() if v is not None}))
    elif a.cmd == "get":
        show(c.get(f"/v1/tasks/{a.id}"))
    elif a.cmd == "result":
        show(c.get(f"/v1/tasks/{a.id}/result"))
    elif a.cmd == "cancel":
        show(c.post(f"/v1/tasks/{a.id}/cancel"))
    elif a.cmd == "redirect":
        show(c.post(f"/v1/tasks/{a.id}/redirect", json={"target": a.to, "to_run": a.run, "adapter": a.adapter}))
    elif a.cmd == "workers":
        if VIA_WORKER_TOKEN or c.headers["Authorization"].startswith("Bearer wkt_"):
            r = c.get("/v1/me")
            if r.status_code != 200:
                fail(r)
            me = r.json()
            own = {"id": me["worker_id"], "host": me["host"], "label": me["name"]}
            print(200, json.dumps({"workers": [own]}, ensure_ascii=False, indent=2))
        else:
            show(c.get("/v1/workers"))
    elif a.cmd == "media":
        cmd_media(c, a)
    elif a.cmd == "projects":
        show(c.get("/v1/projects"))
    elif a.cmd == "project-sessions":
        show(c.get(f"/v1/projects/{a.project}/sessions" if a.project else "/v1/project-sessions"))
    elif a.cmd == "events":
        print(f"events: {cmd_events(c, a.id, a.after)}")
    elif a.cmd == "wait":
        last, t0 = None, time.time()
        while time.time() - t0 < a.timeout:
            t = c.get(f"/v1/tasks/{a.id}").json()
            state = (t["status"], t["worker_id"], t["attempt"])
            if state != last:
                print(f"{time.strftime('%H:%M:%S')} status={t['status']} worker={t['worker_id']} "
                      f"attempt={t['attempt']}", flush=True)
                last = state
            if t["status"] in ("succeeded", "failed", "cancelled"):
                break
            time.sleep(2)
        else:
            sys.exit("timeout")


if __name__ == "__main__":
    main()
