"""Two-pass customer pull. The original scheduler is the only cutover authority."""
import base64
import contextlib
import json
import secrets
import shlex
import shutil
import time

import httpx
from cryptography.hazmat.primitives import serialization

from common.move_text import words
from server import migration_data as data
from server.site_migration import PATH, envelope
from support import ROOT, SITE, read, write


class Remote:
    def __init__(self, origin, key):
        self.origin, self.key = origin, key
        self.client = httpx.Client(follow_redirects=False, trust_env=False, timeout=45)

    def close(self):
        self.client.close()

    def proof(self):
        host = self.origin["hostname"]
        nonce = secrets.token_hex(16)
        r = self.client.get(f"https://{host}{PATH}/proof/{nonce}")
        r.raise_for_status()
        self.key.public_key().verify(base64.b64decode(r.json()["proof"], validate=True),
                                     f"roan-move:{host}:{nonce}".encode())

    def call(self, op, **fields):
        body = envelope(self.key, self.origin["key_id"], dict(fields, op=op))
        r = self.client.post(f"https://{self.origin['source']}{PATH}/transfer", json=body)
        r.raise_for_status()
        return r.content if op == "chunk" else r.json()


def command(name, origin):
    # For older agents with only Python installed. Accept a custom environment
    # path, never replace another worker's URL or echo an existing credential.
    code = (
        'import os,pathlib,re,sys,tempfile; '
        'p=pathlib.Path(os.getenv("AGENT_RUNTIME_ENV_FILE","~/.config/agent-runtime/env")).expanduser(); '
        's=p.read_text(); v=dict(x.split("=",1) for x in s.splitlines() if "=" in x); '
        'k="AGENT_RUNTIME_SERVER_URL"; '
        '(v.get("AGENT_RUNTIME_WORKER_NAME")==sys.argv[1] and v.get(k,"").rstrip("/")==sys.argv[2]) or sys.exit(1); '
        'f=tempfile.NamedTemporaryFile(mode="w",dir=p.parent,delete=False); '
        'f.write(re.sub("(?m)^"+k+"=.*$",k+"="+sys.argv[3],s)); f.close(); os.replace(f.name,p)'
    )
    return shlex.join(["python3", "-c", code, name, "https://" + origin["source"], "https://" + origin["hostname"]])


class Move:
    def __init__(self, ctl, lang, site, origin, remote):
        self.ctl, self.lang, self.origin, self.remote = ctl, lang, origin, remote
        self.pending = site / "move.json"
        self.before = site / ".before-move"
        self.stage = site / ".move-data"
        self.cache = site / ".move-cache"
        self.live = site / "data"
        self.env = site / "server.env"
        self.owner = "|".join(origin[k] for k in ("site", "source", "instance"))

    def say(self, key, *values):
        print(words(self.lang, key, *values), flush=True)

    def pull(self, final):
        m = self.remote.call("final" if final else "preview")
        if final and m.get("waiting"):
            self.say("waiting")
            while m.get("waiting"):
                time.sleep(3)
                m = self.remote.call("final")
        data.check(m["final"] is final and m["project"] == "pool-" + self.origin["site"])

        def fetch(kind, n, pos):
            return self.remote.call("chunk", generation=m["generation"], kind=kind, index=n, offset=pos)

        last = time.monotonic()

        def keep_alive():
            nonlocal last
            if time.monotonic() - last > 20:
                self.remote.call("hold", generation=m["generation"])
                last = time.monotonic()

        totals = data.receive(m, self.stage, self.cache, fetch, self.owner, self.origin["revision"],
                              keep_alive if final else None)
        self.say("summary", *(totals[k] for k in ("tasks", "members", "files", "tokens", "vouchers", "ledger")))
        return m

    def arm(self, m):
        self.ctl.systemctl("stop", "roan-site")
        with self.ctl.account():
            data.check(not self.before.exists() and not (self.live / "runtime.db").exists())
            values = data.settings(m["settings"].get)
            data.check(values == m["settings"])
            self.live.rename(self.before)
            if values:
                original = self.env.read_text()
                write(self.before / ".original-env", original)
                lines = [line for line in original.splitlines() if line.partition("=")[0] not in values]
                write(self.env, "".join(line + "\n" for line in lines + [f"{k}={v}" for k, v in values.items()]))
            self.stage.rename(self.live)
            data.write(self.pending, dict(stage="armed", workers=m["workers"]))
        self.ctl.systemctl("start", "roan-site")
        self.ctl.healthy()
        with self.ctl.account():
            self.remote.proof()
            self.remote.call("hold", generation=m["generation"])
            # Startup must not have changed accounting, created new members or lost files.
            actual = data.index(self.live / "runtime.db", m["at"], self.owner)
            data.check(all(m[k] == actual[k] for k in actual))

    def restore(self):
        with self.ctl.account():
            saved = self.before.exists()
        if saved:
            self.ctl.systemctl("stop", "roan-site")
            with self.ctl.account():
                data.write(self.pending, dict(stage="ready"))
                if self.live.exists():
                    # Discard the initialized DB (possibly including WAL), keep verified file parts.
                    self.live.rename(self.stage)
                saved_env = self.before / ".original-env"
                if saved_env.exists():
                    saved_env.replace(self.env)
                self.before.rename(self.live)
                for suffix in ("", "-shm", "-wal", "-journal"):
                    (self.stage / ("runtime.db" + suffix)).unlink(missing_ok=True)
        self.ctl.systemctl("start", "roan-site")

    def clean(self):
        for folder in (self.before, self.stage, self.cache):
            shutil.rmtree(folder, ignore_errors=True)

    def finish(self):
        self.ctl.systemctl("start", "roan-site")
        self.ctl.healthy()
        with self.ctl.account():
            from server.site_migration import activate_local
            state = activate_local(self.pending)
            self.clean()
            self.instructions(state)

    def instructions(self, state):
        self.say("done", self.origin["hostname"])
        for _, name, host in state["workers"]:
            if name and name.isprintable():
                print(json.dumps([host, name], ensure_ascii=True))
                print(command(name, self.origin))

    def run(self, confirm, cancel):
        with self.ctl.account():
            if not self.pending.exists():
                self.clean()
                return self.instructions(read(self.pending.parent / "move-complete.json"))
            state = read(self.pending)
            if self.remote.call("status")["switched"]:
                switched = True
            else:
                switched = False
                # Resolve a lost acknowledgement before touching either directory.
                self.remote.call("release")
        if switched:
            return self.finish()
        self.restore()
        if cancel:
            with self.ctl.account():
                self.remote.call("cancel")
                self.clean()
                data.write(self.pending, dict(stage="cancelled"))
                self.say("cancel")
            return
        try:
            with self.ctl.account():
                self.remote.proof()
                if not confirm:
                    self.pull(False)
                    data.write(self.pending, dict(stage="ready"))
                    self.say("confirm", self.origin["source"], self.origin["hostname"])
                    return
                data.check(state["stage"] in ("ready", "armed"))
                manifest = self.pull(True)
            self.arm(manifest)
            with self.ctl.account():
                result = self.remote.call("switch", verified=data.digest(data.encode(manifest)),
                                          confirm=self.origin["hostname"])
                data.check(result["switched"])
        except BaseException:
            # If the commit may have succeeded, never guess. Keep the verified
            # target fenced and let the next invocation ask for authoritative status.
            with self.ctl.account():
                committed = False
                try:
                    self.remote.call("release")
                except Exception:
                    committed = self.remote.call("status")["switched"]
            if not committed:
                self.restore()
                raise
        self.finish()


def migrate(ctl, args, lang, main):
    try:
        code = args.code_file.read_text().strip() if args.code_file else None
        with ctl.account():
            origin = read(SITE / "move-origin.json")
            if code:
                from onboarding import activate
                data.check(code.startswith("move_") and read(SITE / "move.json")["stage"] in
                           ("cancelled", "waiting", "ready") and not (SITE / ".before-move").exists())
                activate(main, origin["hostname"], code, replace=origin)
                origin = read(SITE / "move-origin.json")
            data.check(args.cancel or origin["revision"] == (ROOT / ".release").read_text().strip() or
                       not (SITE / "move.json").exists())
            key = serialization.load_pem_private_key((SITE / "site.key").read_bytes(), password=None)
            remote = Remote(origin, key)
        with contextlib.closing(remote):
            Move(ctl, lang, SITE, origin, remote).run(args.confirm, args.cancel)
    except Exception:
        raise SystemExit(words(lang, "retry")) from None
