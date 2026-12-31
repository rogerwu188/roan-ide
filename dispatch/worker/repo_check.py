"""one read-only look at a repository for the server (git ls-remote, never a clone), with the credentials this
terminal clones with. When GitHub refuses, also which account a person has to invite.

What leaves this machine: ok | denied | error, the undone step, and a GitHub user name. Never git's or gh's own output,
a token, an e-mail address or a key."""
import asyncio
import json
import re
import shutil
import subprocess

from worker import git_safe, mail_look, main_look, prep, sshkey

FEATURE = "repo_check"
POLL_S = 25
OLD_SERVER_S = 600
BACKOFF_S = 30
GIT_TIMEOUT = 12     # per address: an answer is due within seconds
GH_TIMEOUT = 10
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
GH_LOGGED_OUT = re.compile(r"gh auth login|HTTP 401|Bad credentials", re.I)
SSH_URL = re.compile(r"^(?:ssh://|[^/@\s]+@[^/:\s]+:)")


def look(repo, base=""):
    """ok | denied | error, over the same addresses, in the same order, as a clone (worker/prep.py)."""
    first = None
    try:
        urls = prep.clone_urls(repo, base)
    except prep.PrepError:
        return "error"
    for url in urls:
        rc, out = prep._git(["ls-remote", url, "HEAD"], timeout=GIT_TIMEOUT)
        if rc == 0:
            return "ok"
        # The first address decides why: GitHub over https refusing is not undone by a blocked ssh port.
        first = first or ("denied" if prep.AUTH_RE.search(out or "") else "error")
    return first or "error"


def _gh(*args):
    exe = shutil.which("gh")
    if not exe:
        return None
    env = git_safe.environment(network="push")   # the machine's own login, wherever gh keeps it
    env["GH_PROMPT_DISABLED"] = "1"
    try:
        return subprocess.run([exe, *args], env=env, cwd="/", stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=GH_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return subprocess.CompletedProcess(args, 1, "", "")


def gh_login():
    """(user name | None, logged out?)"""
    r = _gh("api", "user", "--jq", ".login")
    if r is None:
        return None, True
    name = (r.stdout or "").strip()
    if r.returncode == 0 and LOGIN.fullmatch(name):
        return name, False
    return None, bool(GH_LOGGED_OUT.search((r.stderr or "") + (r.stdout or "")))


def ssh_login():
    """The account of the machine's own ssh key; None for no key or a deploy key (which is no account)."""
    ssh = shutil.which("ssh")
    if not ssh:
        return None
    try:
        r = subprocess.run([ssh, *git_safe.SSH.split()[1:], "-T", "git@github.com"], stdin=subprocess.DEVNULL,
                           env=git_safe.environment(network=True), capture_output=True, text=True, timeout=GH_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    m = sshkey.GREETING.search((r.stderr or "") + (r.stdout or ""))
    return m[1] if m and LOGIN.fullmatch(m[1]) else None


def invited(slug):
    """Whether an invitation to `slug` waits for this account to accept it. None: GitHub did not say."""
    r = _gh("api", "user/repository_invitations?per_page=100", "--jq", "[.[].repository.full_name]")
    try:
        names = json.loads(r.stdout) if r is not None and r.returncode == 0 else None
    except ValueError:
        names = None
    return None if not isinstance(names, list) else slug.lower() in {str(n).lower() for n in names}


def check(repo, base=""):
    status = look(repo, base)
    if status != "denied":
        return {"status": status}
    slug = prep._github(repo)
    if not slug:
        return {"status": status}   # another Git host: a GitHub name would only mislead
    if SSH_URL.match(repo):
        name, out = ssh_login(), False
    else:
        name, out = gh_login()
        if out and (name := ssh_login()):
            out = False
    if out:
        return {"status": status, "step": "login"}
    waiting = invited(slug) if name else None
    return {"status": status, "login": name,
            "step": None if waiting is None else "accept" if waiting else "invite"}


async def once(worker, base=""):
    """One poll and its checks. -> seconds to wait before the next."""
    r = await worker.post("/w/repo-checks", {"worker_id": worker.worker_id, "wait": POLL_S})
    if r.status_code in (404, 405):
        return OLD_SERVER_S
    if r.status_code != 200:
        return BACKOFF_S

    async def one(item):
        try:
            found = await asyncio.to_thread(check, item["repo"], base)
        except Exception:
            found = {"status": "error"}
        await worker.post("/w/repo-checks/answer",
                          {"worker_id": worker.worker_id, "ticket": item["ticket"], **found})

    async def compare(items):
        """One after the other, beside the quick checks: each reads the history of a repository."""
        for item in items:
            try:
                found = await asyncio.to_thread(main_look.look, item, base)
            except Exception:
                found = {"status": "error"}
            await worker.post("/w/merge-looks/answer",
                              {"worker_id": worker.worker_id, "ticket": item["ticket"], **found})

    async def ask():
        for i in range(0, len(checks), 4):
            await asyncio.gather(*(one(c) for c in checks[i:i + 4]))

    async def mail(items):
        for item in items:
            try:
                found = await asyncio.to_thread(mail_look.run, item, base)
            except Exception:
                found = {"status": "error"}
            await worker.post("/w/letters/answer", {"worker_id": worker.worker_id, "ticket": item["ticket"], **found})

    checks, looks = r.json().get("checks") or [], r.json().get("looks") or []
    await asyncio.gather(ask(), compare(looks), mail(r.json().get("letters") or []))
    return 0.5   # a server that is stopping answers at once


async def loop(worker, base=lambda: ""):
    while not getattr(worker, "stopping", False):
        control = getattr(worker, "control", None)
        if not getattr(worker, "worker_id", None) or (control and not control.active):
            await asyncio.sleep(1)   # a warm replacement does not answer for the worker still in charge
            continue
        try:
            wait = await once(worker, base())
        except asyncio.CancelledError:
            raise
        except Exception:
            wait = BACKOFF_S
        await asyncio.sleep(wait)
