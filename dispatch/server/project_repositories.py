"""Repository admission. Historical grants never participate in repository-based routing."""
import ipaddress
import re
import socket
from urllib.parse import urlsplit

from fastapi import HTTPException

from server import console_batch

MIGRATED = "project_repo_grants:60d:v1"
SCHEMA = """
CREATE TABLE IF NOT EXISTS project_repo_grants(
  project TEXT NOT NULL, repo_key TEXT NOT NULL, repo TEXT NOT NULL,
  PRIMARY KEY(project,repo_key));
CREATE TABLE IF NOT EXISTS repo_request_details(
  request_id INTEGER PRIMARY KEY, repo TEXT NOT NULL, route INTEGER NOT NULL,
  set_default INTEGER NOT NULL, defaults TEXT NOT NULL);
"""
SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9._-]{1,100}")
SCP = re.compile(r"([A-Za-z0-9_][A-Za-z0-9._-]*)@([A-Za-z0-9.-]+):(.+)")
LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def invalid():
    return HTTPException(400, {
        "error_code": "BAD_REPO",
        "error_msg": "请填写 owner/name 或公网 HTTPS、SSH 仓库地址。禁止本机路径、file、git 协议和内网地址。",
    })


def public_ip(value):
    ip = ipaddress.ip_address(value)
    if isinstance(ip, ipaddress.IPv6Address):
        ip = ip.ipv4_mapped or ip
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def check_host(host, resolve):
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # inet_aton accepts abbreviated, decimal, octal and hexadecimal IPv4 notation.
        try:
            socket.inet_aton(host)
        except OSError:
            pass
        else:
            raise invalid()
        if (len(host) > 253 or "." not in host or host.endswith((".localhost", ".local", ".internal", ".localdomain", ".lan"))
                or not all(LABEL.fullmatch(part) for part in host.split("."))):
            raise invalid()
        if resolve:
            try:
                addresses = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            except (OSError, UnicodeError):
                raise invalid() from None
            if not addresses or any(not public_ip(a[4][0]) for a in addresses):
                raise invalid()
    else:
        if not public_ip(ip):
            raise invalid()


def identity(value, *, resolve=False):
    """Only the standard GitHub clone spellings equal a slug. Other hosts retain the entire path and origin."""
    raw = (value or "").strip()
    if not raw or len(raw) > 2048 or re.search(r"[\s\x00-\x1f\x7f\\%?#<>]", raw):
        raise invalid()
    if SLUG.fullmatch(raw) and ".." not in raw:
        path, github = raw, True
    else:
        scp = SCP.fullmatch(raw)
        if scp:
            username, host, path = scp.groups()
            host, scheme, port = host.lower(), "scp", None
        else:
            try:
                url = urlsplit(raw)
                scheme, host, port, username = url.scheme, url.hostname, url.port, url.username
            except ValueError:
                raise invalid() from None
            if (not raw.startswith(("https://", "ssh://")) or not host or url.password is not None
                    or username is not None and (scheme != "ssh" or not re.fullmatch(r"[\w][\w.-]*", username))
                    or url.netloc.endswith(":") or port == 0):
                raise invalid()
            path = url.path[1:]
        github = host == "github.com" and (
            (scheme == "https" and port in (None, 443)) or (username == "git" and port in (None, 22)))
        check_host(host, resolve)
    path = path.removesuffix("/")
    if not path or any(part in ("", ".", "..") for part in path.split("/")):
        raise invalid()
    if github:
        if not SLUG.fullmatch(path) or ".." in path:
            raise invalid()
        key = path.lower().removesuffix(".git")
        if key.endswith(("/", "/.")):
            raise invalid()
        return key
    # Do not strip suffixes, case, account, port or a group prefix on other Git servers.
    return f"{scheme}://{username or ''}@{host}:{port or ''}/{path}"


def valid_entries(raws):
    result = {}
    for raw in raws:
        try:
            result.setdefault(identity(raw), raw)
        except HTTPException:
            # Legacy unsafe addresses cannot grant access or appear in a refusal.
            continue
    return result


def migrate(db, now):
    with db.conn.transaction():
        if not db.run("INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)", MIGRATED, now()).rowcount:
            return
        # project_repos already represents approved routing associations. The extra rows must not
        # change an old project's inferred default, push setting, base branch, or any other project's route.
        rows = db.all("""SELECT name project,default_repo_name repo FROM projects WHERE default_repo_name!=''
                         UNION SELECT COALESCE(NULLIF(project,''),'default'),repo FROM tasks
                         WHERE repo IS NOT NULL AND repo!='' AND created_at>=?""", now(-60 * 86400))
        for row in rows:
            for key, repo in valid_entries([row["repo"]]).items():
                grant(db, row["project"], key, repo)


def grant(db, project, key, raw):
    db.run("INSERT OR IGNORE INTO project_repo_grants(project,repo_key,repo) VALUES(?,?,?)", project, key, raw)


def confirmed(db, name):
    if batch := console_batch.current():
        return valid_entries(r["repo"] for table in ("project_repo_keys", "project_repo_grants") for r in batch.rows(table, name))
    rows = db.all("""SELECT repo FROM project_repos WHERE project=?
                     UNION ALL SELECT repo FROM project_repo_grants WHERE project=?""", name, name)
    return valid_entries(r["repo"] for r in rows)


def pending(db, name, key):
    return db.one("""SELECT * FROM project_requests WHERE project=? AND kind='repo'
                     AND subject=? AND status='pending'""", name, key)


def require(db, name, repo):
    if not repo:
        return
    key = identity(repo)
    allowed = confirmed(db, name)
    if key not in allowed:
        waiting = pending(db, name, key)
        message = "仓库关联待管理员确认" if waiting else "该仓库未关联当前项目"
        raise HTTPException(403, {"error_code": "REPO_NOT_ASSOCIATED", "pending": bool(waiting),
            "error_msg": message + "。本项目已关联的仓库：" + ("、".join(allowed.values()) or "无"),
            "repos": list(allowed.values())})
    identity(repo, resolve=True)


def check_pending_route(s, user, repo, bound):
    """No route was found. Explain a unique visible pending request without routing on it."""
    key = identity(repo)
    allow = s.allowed_projects(user)
    rows = s.db.all("""SELECT r.project FROM project_requests r JOIN projects p ON p.name=r.project
                       WHERE p.archived_at IS NULL AND r.status='pending' AND r.kind='repo' AND r.subject=?""", key)
    visible = [r["project"] for r in rows if allow is None or r["project"] in allow]
    if len(visible) != 1:
        return
    # A previously usable implicit destination (including historical grants) still takes precedence.
    fallback = bound or (allow[0] if allow and len(allow) == 1 else s.DEFAULT_PROJECT)
    if (allow is None or fallback in allow) and key in confirmed(s.db, fallback):
        return
    require(s.db, visible[0], repo)


def view(s, name, user):
    batch = console_batch.current()
    rows = batch.rows("project_repo_requests", name) if batch else s.db.all(
                    """SELECT r.*,d.repo,d.set_default FROM project_requests r
                       JOIN repo_request_details d ON r.id=d.request_id
                       WHERE r.project=? AND r.kind='repo' AND r.id IN
                         (SELECT MAX(id) FROM project_requests WHERE project=? AND kind='repo' GROUP BY subject)
                       ORDER BY r.id DESC""", name, name)
    member = s.project_approvals.applicant(user) if rows else None
    return {"confirmed_repos": list(confirmed(s.db, name).values()),
            "repo_requests": [s.project_approvals.summary(r, user) | {"repo": r["repo"], "set_default": bool(r["set_default"])}
                              for r in rows if r["status"] == "pending" or s._admin_role(user)
                              or member == r["applicant"]]}


def request(s, name, raw, user, *, route, set_default=False, defaults="keep"):
    key = identity(raw, resolve=True)
    row = pending(s.db, name, key)
    if row:
        if row["applicant"] == s.project_approvals.applicant(user):
            s.db.run("""UPDATE repo_request_details SET route=MAX(route,?), set_default=MAX(set_default,?),
                        defaults=CASE WHEN route=0 THEN ? ELSE defaults END WHERE request_id=?""",
                     int(route), int(set_default), defaults, row["id"])
        return
    rid = s.project_approvals.submit(name, user, "申请在当前项目中使用该仓库提交任务。", "repo", key)
    s.db.run("""INSERT INTO repo_request_details(request_id,repo,route,set_default,defaults)
                VALUES(?,?,?,?,?)""", rid, raw, int(route), int(set_default), defaults)


def add(s, name, raw):
    key = identity(raw, resolve=True)
    # Legacy non-GitHub URLs could share a slug index with a new GitHub association.
    old = s.db.one("SELECT repo FROM project_repos WHERE project=? AND repo_key=?", name, key)
    if old and key not in valid_entries([old["repo"]]):
        s.db.run("UPDATE project_repos SET repo_key=? WHERE project=? AND repo_key=?",
                 identity(old["repo"]), name, key)
    s.db.run("INSERT OR IGNORE INTO project_repos(project,repo,repo_key,created_at) VALUES(?,?,?,?)",
             name, raw, key, s.now())
    s.db.run("DELETE FROM project_repo_grants WHERE project=? AND repo_key=?", name, key)
    s.repo_access.ask(s, raw)   # the online terminals look now; the answer never holds up the linking


def set_default(s, name, raw, user, admin):
    if raw:
        key = identity(raw)
        authorized = key in confirmed(s.db, name)
        if not authorized and not admin:
            request(s, name, raw, user, route=False, set_default=True)
            return
        identity(raw, resolve=True)
        if not authorized:
            grant(s.db, name, key, raw)
            row = pending(s.db, name, key)
            if row and s.db.one("SELECT 1 FROM repo_request_details WHERE request_id=? AND route=0", row["id"]):
                s.project_approvals.resolve(row, True)
        s.repo_access.ask(s, raw)
    s.db.run("UPDATE projects SET default_repo_name=?,default_repo=0 WHERE name=?", raw, name)


def approve(s, row, details):
    name, raw = row["project"], details["repo"]
    if details["route"]:
        before = s.repos_count(name)
        add(s, name, raw)
        if not before and details["defaults"] == "first":
            s.first_repo_defaults(name, before)
        elif not before and details["defaults"] == "push":
            s.db.run("UPDATE projects SET default_push=1 WHERE name=?", name)
    if details["set_default"]:
        set_default(s, name, raw, None, True)


def remove(s, name, key):
    for row in s.db.all("SELECT repo,repo_key FROM project_repos WHERE project=?", name):
        if key in valid_entries([row["repo"]]):
            s.db.run("DELETE FROM project_repos WHERE project=? AND repo_key=?", name, row["repo_key"])
    s.db.run("DELETE FROM project_repo_grants WHERE project=? AND repo_key=?", name, key)
    if key in valid_entries([s.project_get(name)["default_repo_name"]]):
        s.db.run("UPDATE projects SET default_repo_name='' WHERE name=?", name)
    for row in s.db.all("SELECT DISTINCT repo FROM repo_checks WHERE repo_key=?", key):
        s.repo_access.forget(s, row["repo"])


def associate(s, name, repos, user, admin, *, replace=False, auto_defaults=True):
    cleaned = {}
    for value in repos:
        raw, key = s.clean_repo(value)
        cleaned.setdefault(key, raw)
    with s.db.conn.transaction():
        s.project_open(name)
        before = s.repos_count(name)
        existing = valid_entries(s.project_repos(name))
        if replace:
            for key in existing.keys() - cleaned.keys():
                remove(s, name, key)
        defaults = ("first" if len(cleaned) == 1 else "push") if auto_defaults and not before else "keep"
        for key, raw in cleaned.items():
            if key in existing:
                continue
            if not admin:
                request(s, name, raw, user, route=True, defaults=defaults)
                continue
            row = pending(s.db, name, key)
            if row:
                s.project_approvals.resolve(row, True)
            add(s, name, raw)
        if admin and auto_defaults:
            s.first_repo_defaults(name, before)
    return list(cleaned.values())
