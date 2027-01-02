"""User-level connectors for start.py's private loopback listener only."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import threading

from fastapi import Depends, FastAPI, HTTPException, Request, Response

from common import config
from server.i18n import known as known_language
from server.install_pkg import connect_instructions
from server.mcp_app import POOL_RULE_TEXT

TOOLS = {"codex": "Codex", "claude_code": "Claude Code"}
INSTANCE = "roan-agent"
BEGIN, END = "<!-- ROAN-POOL:BEGIN -->", "<!-- ROAN-POOL:END -->"


def files(tool):
    home = Path.home()
    if tool == "codex":
        base = Path(os.getenv("CODEX_HOME") or home / ".codex")
        return base / "AGENTS.md", base / "prompts/roan.md", base / "config.toml"
    custom = os.getenv("CLAUDE_CONFIG_DIR")
    base = Path(custom or home / ".claude")
    return base / "CLAUDE.md", base / "commands/roan.md", Path(custom or home) / ".claude.json"


def check(ok):
    if not ok:
        raise ValueError("Configuration conflict")


def read(path):
    # Never put an access key (or its backup) in a checkout or a linked file.
    check(path.is_absolute() and ".." not in path.parts)
    home = Path.home()
    for parent in path.parents:
        check(not parent.is_symlink() and not os.path.lexists(parent / ".git"))
        if parent == home:
            break
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None, None
    check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid())
    return path.read_bytes(), info.st_mode & 0o777


def stage(path, data, prefix, mode=0o600):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=prefix, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    return temp


def replace(path, content, mode):
    if content is None:
        path.unlink()
        return
    temp = stage(path, content, ".roan-", mode)
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def unique(pairs):
    obj = dict(pairs)
    check(len(obj) == len(pairs))
    return obj


def parse(tool, data):
    if tool == "codex":
        try:
            import tomllib
        except ImportError:  # Python 3.10 in the launcher's venv
            try:
                import tomli as tomllib
            except ImportError:
                from pip._vendor import tomli as tomllib
        doc = tomllib.loads(data.decode())
        field = "mcp_servers"
    else:
        doc = json.loads(data, object_pairs_hook=unique)
        field = "mcpServers"
    check(isinstance(doc, dict) and isinstance(doc.get(field, {}), dict))
    return doc, field


def add_config(tool, data, url, key):
    data = data if data is not None else (b"" if tool == "codex" else b"{}")
    doc, field = parse(tool, data)
    servers = doc.setdefault(field, {})
    check(INSTANCE not in servers)
    headers = {"Authorization": "Bearer " + key}
    if tool == "codex":
        servers[INSTANCE] = dict(url=url, http_headers=headers)
        block = (f'\n\n[mcp_servers.{INSTANCE}]\nurl = "{url}"\n'
                 f'http_headers = {{ "Authorization" = "Bearer {key}" }}\n')
        merged = data + block.encode()
        check(parse(tool, merged)[0] == doc)
        return merged
    servers[INSTANCE] = dict(type="http", url=url, headers=headers)
    return json.dumps(doc, indent=2, ensure_ascii=False, allow_nan=False).encode() + b"\n"


def add_rule(data, text, *, command, localize):
    old = (data or b"").decode()
    if BEGIN in old or END in old:
        lines = old.splitlines()
        check(old.count(BEGIN) == old.count(END) == 1 and BEGIN in lines and END in lines
              and old.index(BEGIN) < old.index(END))
        if not localize:
            return data
        return (old[:old.index(BEGIN)] + f"{BEGIN}\n{text}\n" + old[old.index(END):]).encode()
    check(not old or not command)  # never overwrite a hand-written /roan
    return ((old + "\n\n" if old else "") + f"{BEGIN}\n{text}\n{END}\n").encode()


def install(tool, url, key, lang):
    rules, command, target = files(tool)
    rule_text, command_text = connect_instructions(lang or "zh")
    if not lang:
        rule_text = POOL_RULE_TEXT  # Older consoles did not send a language.
    changes = {}
    for path, text in ((rules, rule_text), (command, command_text)):
        before = read(path)
        new = add_rule(before[0], text, command=path == command, localize=bool(lang))
        if new != before[0]:
            changes[path] = before, (new, 0o600)
    if key is not None:
        before = read(target)
        changes[target] = before, (add_config(tool, before[0], url, key), 0o600)
    return changes


def appended_notes(record, data):
    # Records from the original launcher always ended with the closing marker and a newline.
    check(data is not None)
    end = record.get("size") or data.index(END.encode()) + len(END) + 1
    check(digest(data[:end]) == record["installed"])
    return data[end:]


def backup(changes, rollback, records):
    # Finish all private backups before the first replacement. Only hashes and
    # backup names go into SQLite, never the generated key or file contents.
    for path, ((data, mode), (new, _)) in changes.items():
        record = records.get(str(path))
        if record is None:
            record = {"mode": mode}
            if data is not None:
                saved = stage(path, data, path.name + ".bak-")
                rollback.callback(saved.unlink, missing_ok=True)
                record.update(backup=saved.name, original=digest(data))
            records[str(path)] = record
        else:
            # A language change must keep the first backup and respect edits made since installation.
            notes = appended_notes(record, data)
            check(new.endswith(notes))
            new = new.removesuffix(notes)
        record.update(installed=digest(new), size=len(new))


def codex_settings(doc):
    # The interactive CLI rewrites these first-run hints on launch. They are
    # not user edits. Compare everything else before restoring the exact bytes.
    doc = doc.copy()
    if isinstance(doc.get("tui"), dict):
        tui = doc["tui"] = doc["tui"].copy()
        tui.pop("screen_reader_detection_done", None)
        tui.pop("model_availability_nux", None)
        if not tui:
            del doc["tui"]
    return doc


def remove_entry(tool, data, original, key_hash):
    # Claude Code updates counters in .claude.json, and Codex can append
    # trusted folders. Preserve subsequent edits outside our own entry.
    doc, field = parse(tool, data)
    entry = doc.get(field, {}).pop(INSTANCE, None)
    check(isinstance(entry, dict))
    headers = entry.get("http_headers" if tool == "codex" else "headers")
    check(isinstance(headers, dict))
    value = headers.get("Authorization")
    check(isinstance(value, str) and value.startswith("Bearer ") and digest(value[7:].encode()) == key_hash)
    prior = parse(tool, original)[0] if original is not None else {}
    if not doc[field] and field not in prior:
        del doc[field]
    if tool == "claude_code":
        if doc == prior:
            return original
        return json.dumps(doc, indent=2, ensure_ascii=False, allow_nan=False).encode() + b"\n"
    if codex_settings(doc) == codex_settings(prior):
        return original
    block = add_config(tool, b"", entry["url"], value[7:])
    check(data.count(block) == 1)
    merged = data.replace(block, b"", 1)
    check(parse(tool, merged)[0] == doc)
    return merged


def restore(tool, records, key_hash):
    changes = {}
    paths = files(tool)
    check(set(records) <= {str(path) for path in paths} and str(paths[-1]) in records)
    for path in paths:
        record = records.get(str(path))
        if not record:
            continue
        before = read(path)
        data, mode = before
        original = None
        if record["mode"] is not None:
            original, _ = read(path.with_name(record["backup"]))
            check(original is not None and digest(original) == record["original"])
        if data == original:
            continue
        check(data is not None)
        if digest(data) == record["installed"]:
            after = original, record["mode"]
        elif path == paths[-1]:
            restored = remove_entry(tool, data, original, key_hash)
            after = restored, record["mode"] if restored == original else mode
        else:
            # Only strip a marked block when it still matches our installation.
            after = (original or b"") + appended_notes(record, data), mode
        changes[path] = before, after
    return changes


def state(site, tool):
    row = site.db.one("SELECT value FROM meta WHERE key=?", "local_tool." + tool)
    return json.loads(row["value"]) if row else None


def logins(site):
    # This map is populated only by the embedded worker, never from a request.
    return next(iter(site.db.terminals.local_logins.values()), {})


def update(site, url, tool, email, connect, lang=None):
    check(tool in TOOLS)
    with ExitStack() as rollback:
        with site.db.conn.transaction():
            saved = state(site, tool)
            if saved:
                check(saved["owner"] == email)
            if connect:
                check(logins(site).get(tool, "missing") != "missing")
                if saved:
                    check(saved["url"] == url)
                    if not lang or saved.get("lang") == lang:
                        return
                    key = None  # Only the two instruction files need to change.
                else:
                    label = TOOLS[tool]
                    row, key = site.issue_client_key(label, "submitter", "cli", label, email, tool, owner_email=email)
                    saved = dict(owner=email, id=row["id"], url=url, files={})
                changes = install(tool, url + "/mcp", key, lang)
                backup(changes, rollback, saved["files"])
                saved["lang"] = lang
                site.db.run("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            "local_tool." + tool, json.dumps(saved))
            else:
                if not saved:
                    return
                row = site.db.one("SELECT key_hash FROM client_keys WHERE id=? AND owner_email=? AND client_type=?",
                                  saved["id"], email, tool)
                check(row)
                changes = restore(tool, saved["files"], row["key_hash"])
                site.db.run("UPDATE client_keys SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                            site.now(), saved["id"])
                site.db.run("DELETE FROM meta WHERE key=?", "local_tool." + tool)
            for path, (before, after) in changes.items():
                check(read(path) == before)
                replace(path, *after)
                rollback.callback(replace, path, *before)
        rollback.pop_all()


def routes(site, url):
    app = FastAPI(openapi_url=None)
    lock = threading.Lock()

    def admin(response: Response, user=Depends(site.admin_auth)):
        if not config.standalone() or config.get("AGENT_RUNTIME_PUBLIC_HOST") or user["via"] != "session":
            raise HTTPException(403)
        response.headers["Cache-Control"] = "no-store"
        return user["email"]

    @app.get("/_local/tools")
    def status(email=Depends(admin)):
        result = {}
        with lock:
            report = logins(site)
            for name in TOOLS:
                saved = state(site, name)
                if saved and saved["owner"] != email:
                    continue
                if saved or report.get(name, "missing") != "missing":
                    result[name] = dict(ready=report.get(name) == "ready", connected=bool(saved))
        return result

    @app.api_route("/_local/tools/{tool}", methods=["POST", "DELETE"])
    def change(tool: str, request: Request, email=Depends(admin)):
        if tool not in TOOLS:
            raise HTTPException(404)
        connect = request.method == "POST"
        try:
            with lock:
                update(site, url, tool, email, connect, known_language(request.headers.get("X-AR-Lang")))
        except (OSError, ImportError, ValueError, TypeError, KeyError, RecursionError):
            # Parser errors can quote a line containing a credential.
            raise HTTPException(409) from None
        return {"connected": connect}

    return app
