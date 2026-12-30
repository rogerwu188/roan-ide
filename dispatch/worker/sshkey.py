"""this machine's own SSH key, and whether it (or the machine's existing git credentials) reach the
repositories the machine works on.

- The key is made once, on the first start of the worker, with ssh-keygen (ed25519, no passphrase) in
  <key dir>/id_ed25519 (default ~/.config/agent-runtime/ssh, AGENT_RUNTIME_SSH_DIR). The directory is 0700 and the
  private key 0600. The private key is never read by this code: only ssh-keygen and ssh open it. Nothing here logs
  or returns anything but the public key and its fingerprint.
- The public key and its SHA256 fingerprint go to the server with register / heartbeat. The server (or a person on
  /admin) adds it to GitHub as a deploy key of the repository.
- check_ssh(): `ssh -T git@github.com` with only this key. GitHub answers a deploy key with "Hi owner/name! You've
  successfully authenticated ..." (and exit 1, it has no shell): that names the repository the key opens.
- check_git(): `git ls-remote` with the machine's existing credentials (whatever the worker already uses to clone).
  repo_access is ok when either opens the repository: a machine that works today keeps working before its deploy
  key is registered.
Every failure is an error code (see CODES), never an exception out of this module.
"""
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional

KEY_NAME = "id_ed25519"
GREETING = re.compile(r"Hi ([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)! You've successfully authenticated")
FINGERPRINT = re.compile(r"\b(SHA256:[A-Za-z0-9+/=]{20,})")
PUBLIC = re.compile(r"^ssh-ed25519 [A-Za-z0-9+/=]{40,}(?: [^\n]{0,200})?$")
CODES = {
    "SSH_KEYGEN_MISSING": "ssh-keygen not found",
    "SSH_KEYGEN_FAILED": "ssh-keygen failed",
    "SSH_MISSING": "ssh not found",
    "DEPLOY_KEY_NOT_REGISTERED": "GitHub does not know this key yet",
    "DEPLOY_KEY_OTHER_REPO": "this key opens another repository",
    "REPO_UNREACHABLE": "github.com not reachable",
    "REPO_ACCESS_DENIED": "neither this key nor the machine's git credentials open the repository",
}


def slug(repo: str) -> str:
    """owner/name for a GitHub repository however it is written (owner/name, git@github.com:..., https://...);
    anything else as it is. The server keys capabilities the same way (server/onboard.repo_slug)."""
    m = re.match(r"^(?:git@github\.com:|ssh://git@github\.com/|https://github\.com/)?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)"
                 r"(?:\.git)?/?$", (repo or "").strip())
    return m.group(1) if m else (repo or "").strip()


def key_dir() -> Path:
    return Path(os.environ.get("AGENT_RUNTIME_SSH_DIR") or Path.home() / ".config/agent-runtime/ssh").expanduser()


def _keygen(*args: str, timeout: float = 30) -> subprocess.CompletedProcess:
    exe = shutil.which("ssh-keygen")
    if not exe:
        raise FileNotFoundError("ssh-keygen")
    return subprocess.run([exe, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)


def ensure_key(directory: Optional[Path] = None, comment: Optional[str] = None) -> dict:
    """The machine's key, made if missing. -> {public_key, fingerprint, created} or {error_code}."""
    d = Path(directory) if directory else key_dir()
    private, public = d / KEY_NAME, d / (KEY_NAME + ".pub")
    created = False
    try:
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(d, 0o700)
        if not private.exists():
            # ssh-keygen writes the private key itself (0600); a half-written pair from a crash is replaced
            public.unlink(missing_ok=True)
            r = _keygen("-q", "-t", "ed25519", "-N", "", "-C", comment or "agent-runtime-worker", "-f", str(private))
            if r.returncode != 0 or not private.exists():
                return {"error_code": "SSH_KEYGEN_FAILED"}
            created = True
        os.chmod(private, 0o600)
        if not public.exists():   # derived again from the private key (ssh-keygen reads it, this code does not)
            r = _keygen("-y", "-f", str(private))
            if r.returncode != 0:
                return {"error_code": "SSH_KEYGEN_FAILED"}
            public.write_text(r.stdout.strip() + "\n")
        pub = public.read_text().strip()
        if not PUBLIC.match(pub):
            return {"error_code": "SSH_KEYGEN_FAILED"}
        r = _keygen("-l", "-E", "sha256", "-f", str(public))
        m = FINGERPRINT.search(r.stdout or "")
        if r.returncode != 0 or not m:
            return {"error_code": "SSH_KEYGEN_FAILED"}
        return {"public_key": pub, "fingerprint": m.group(1), "created": created}
    except FileNotFoundError:
        return {"error_code": "SSH_KEYGEN_MISSING"}
    except (OSError, subprocess.SubprocessError):
        return {"error_code": "SSH_KEYGEN_FAILED"}


def parse_ssh_t(code: Optional[int], text: str, repo: Optional[str]) -> dict:
    """What `ssh -T git@github.com` said. -> {ok, code, opens}."""
    m = GREETING.search(text or "")
    if m:
        opens = m.group(1)
        if repo and "/" in opens and opens.lower() != repo.lower():
            return {"ok": False, "code": "DEPLOY_KEY_OTHER_REPO", "opens": opens}
        return {"ok": True, "code": None, "opens": opens}
    low = (text or "").lower()
    if "permission denied" in low:
        return {"ok": False, "code": "DEPLOY_KEY_NOT_REGISTERED", "opens": None}
    return {"ok": False, "code": "REPO_UNREACHABLE", "opens": None}


def check_ssh(repo: Optional[str], directory: Optional[Path] = None, host: str = "github.com",
              timeout: float = 30) -> dict:
    d = Path(directory) if directory else key_dir()
    ssh = shutil.which("ssh")
    if not ssh:
        return {"ok": False, "code": "SSH_MISSING", "opens": None}
    if not (d / KEY_NAME).exists():
        return {"ok": False, "code": "SSH_KEYGEN_FAILED", "opens": None}
    cmd = [ssh, "-T", "-i", str(d / KEY_NAME), "-F", "/dev/null", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
           "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "StrictHostKeyChecking=accept-new",
           "-o", f"UserKnownHostsFile={d / 'known_hosts'}", f"git@{host}"]
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return {"ok": False, "code": "REPO_UNREACHABLE", "opens": None}
    return parse_ssh_t(r.returncode, (r.stderr or "") + (r.stdout or ""), repo)


def check_git(repo: str, base: str = "", timeout: float = 60) -> bool:
    """The machine's existing git credentials (the ones prep clones with) open `repo`."""
    from worker import git_safe, prep
    try:
        urls = prep.clone_urls(repo, base)
    except Exception:
        return False
    for url in urls:
        try:
            with git_safe.command(None, ["ls-remote", "--heads", url, "HEAD"], network=True) as (cmd, env):
                r = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                   timeout=timeout)
            if r.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            continue
    return False


def repo_access(repos: list[str], directory: Optional[Path] = None, base: str = "", ssh=check_ssh,
                git=check_git) -> dict:
    """an earlier change capability repo_access: per repository {ok, via, code}; ok overall when every one is reachable.
    via = deploy_key (this machine's key) or machine_git (credentials the machine already had)."""
    out = {}
    key = ssh(None, directory)   # one ssh -T says which repository the key opens (a deploy key opens one)
    for repo in repos:
        k = parse_key_for(key, repo)
        if k["ok"]:
            out[repo] = {"ok": True, "via": "deploy_key", "code": None}
        elif git(repo, base):
            out[repo] = {"ok": True, "via": "machine_git", "code": None, "deploy_key": k["code"]}
        else:
            out[repo] = {"ok": False, "via": None, "code": k["code"] if k["code"] in (
                "REPO_UNREACHABLE", "SSH_MISSING", "SSH_KEYGEN_FAILED") else "REPO_ACCESS_DENIED",
                "deploy_key": k["code"]}
    bad = [r for r in out.values() if not r["ok"]]
    return {"ok": not bad, "code": bad[0]["code"] if bad else None, "repos": out,
            "key_opens": key.get("opens")}


def parse_key_for(key: dict, repo: str) -> dict:
    """The one ssh -T result, judged for one repository."""
    if not key.get("ok"):
        return key
    opens = key.get("opens") or ""
    if "/" in opens and opens.lower() != repo.lower():
        return {"ok": False, "code": "DEPLOY_KEY_OTHER_REPO", "opens": opens}
    if "/" not in opens:   # a user's key (Hi name!): it opens what that account may open; git decides
        return {"ok": False, "code": "DEPLOY_KEY_NOT_REGISTERED", "opens": opens}
    return key
