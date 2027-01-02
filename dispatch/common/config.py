"""Shared config: everything comes from env vars, optionally loaded from
~/.config/agent-runtime/env (KEY=VALUE lines). Secrets never get logged."""
import os
from pathlib import Path

HOME = Path.home()
ENV_FILE = Path(os.environ.get("AGENT_RUNTIME_ENV_FILE", HOME / ".config/agent-runtime/env"))

# Shared by disk-monitor, device warnings and the worker guard, including unnumbered machines.
DISK_DEFAULT_GIB = 2

# an earlier change (2026-12-19): the repositories a machine works on and the server may add a deploy key to are no
# longer a fixed default for every site. AGENT_RUNTIME_REPOS (worker) and AGENT_RUNTIME_DEPLOY_KEY_REPOS (server)
# stay exactly as written whenever they are set (an empty value = none). Unset:
# - the server uses common.deployment.LEGACY_REPOS only on the primary site (server/onboard.primary_site; no AGENT_RUNTIME_PUBLIC_HOST, as
#   before), none on a team/mirror site, and tells its workers that list (`work_repos` in the register/heartbeat
#   reply; server/onboard.py);
# - the worker uses what its server says, and LEGACY_REPOS only when the server says nothing (older server code).
_site_repos: "list[str] | None" = None   # the worker's server's `work_repos` (None: not heard)

DEFAULTS = {
    "AGENT_RUNTIME_FETCH_MODELS": "1",
    "AGENT_RUNTIME_SITE_MODE": "self",
    "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "0",
    "AGENT_RUNTIME_HOST": "127.0.0.1",
    "AGENT_RUNTIME_PORT": "8787",
    "AGENT_RUNTIME_DB": str(HOME / ".config/agent-runtime/runtime.db"),
    "AGENT_RUNTIME_SERVER_URL": "http://127.0.0.1:8787",
    "AGENT_RUNTIME_LEASE_SECONDS": "300",
    "AGENT_RUNTIME_SESSION_TTL_DAYS": "7",
    "AGENT_RUNTIME_WORK_ROOT": str(HOME / "agent-runtime-work"),
    "AGENT_RUNTIME_CLEAN_ROOTS": "",
    "AGENT_RUNTIME_CLEAN_PROTECT": "",
    "AGENT_RUNTIME_CLEAN_KEEP_BACKUPS": "2",
    "AGENT_RUNTIME_MAX_CONCURRENCY": "2",
    "AGENT_RUNTIME_WORKER_NAME": "worker",
    "AGENT_RUNTIME_ADAPTERS": "claude_code,codex",
    "AGENT_RUNTIME_CLAUDE_BIN": "claude",
    "AGENT_RUNTIME_CLAUDE_FALLBACK_MODELS": "opus,sonnet",
    "AGENT_RUNTIME_CODEX_BIN": "codex",
    "AGENT_RUNTIME_GEMINI_BIN": "agy",
    "AGENT_RUNTIME_GEMINI_MODEL": "",
    "AGENT_RUNTIME_GEMINI_PERSONAL": "",
    "AGENT_RUNTIME_CLAUDE_ALLOWED_TOOLS": "Read,Write,Edit,Glob,Grep",
    # 2026-12-14 (Maintainer): tasks that work on a repository (开发/测试单) run in a wider sandbox: they may listen
    # on this machine's own ports and reach only these hosts. "0" turns it off. Credentials stay hidden.
    "AGENT_RUNTIME_DEV_SANDBOX": "1",
    # an earlier change 机器级放权开关：internal = 这台机器可以不设沙箱跑单（还要单子所在项目被管理员标为可放权）；
    # sandbox = 一律在沙箱里，与放权功能上线前完全一致。任一台机器可在自己的 worker.env 里写 sandbox 改回去。
    "AGENT_RUNTIME_TRUST_MODE": "internal",
    # an earlier change 分批生效（服务端读）：放权已开到哪些机器，逗号分隔的主机名；"*" = 全部。
    "AGENT_RUNTIME_TRUST_HOSTS": "*",
    "AGENT_RUNTIME_CODEX_DENY_SECRETS": "1",   # 支持权限配置的 Codex 沙箱单默认禁止读取凭据（"0" 关）
    "AGENT_RUNTIME_DEV_DOMAINS": "github.com,*.github.com,*.githubusercontent.com,pypi.org,*.pypi.org,"
                                 "files.pythonhosted.org,registry.npmjs.org,*.npmjs.org",
}


def parse_env_file(path: Path) -> dict:
    out = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def load_env() -> None:
    for k, v in parse_env_file(ENV_FILE).items():
        os.environ.setdefault(k, v)
    for k, v in DEFAULTS.items():
        os.environ.setdefault(k, v)


def get(name: str) -> str:
    return os.environ.get(name, DEFAULTS.get(name, ""))


def worker_concurrency(slots=None) -> int:
    """How many orders at once. The slots an administrator sets in 终端池 are the only limit; before the server has
    answered, the startup count. AGENT_RUNTIME_SLOT_CAP (a cap written on the machine itself) no longer limits it."""
    return max(1, int(get("AGENT_RUNTIME_MAX_CONCURRENCY")) if slots is None else slots)


def worker_slot_cap():
    """Legacy setting for the admin notice only. Never transmit arbitrary env text."""
    cap = get("AGENT_RUNTIME_SLOT_CAP")
    if not cap:
        return None
    try:
        value = int(cap)
        return value if 1 <= value <= 2**31 - 1 else "invalid"
    except ValueError:
        return "invalid"


def explicit(name: str) -> bool:
    """The setting was written (env file or process environment), even as an empty value."""
    return name in os.environ


def split_repos(value: str) -> list:
    return [r.strip() for r in (value or "").split(",") if r.strip()]


def set_site_repos(repos) -> None:
    global _site_repos
    _site_repos = None if repos is None else list(repos)


def work_repos() -> list:
    """The repositories this worker works on (mirror prewarm, self-check, deploy-key retry in prep): an explicit
    AGENT_RUNTIME_REPOS, else its server's list, else LEGACY_REPOS (a server too old to say)."""
    if explicit("AGENT_RUNTIME_REPOS"):
        return split_repos(os.environ["AGENT_RUNTIME_REPOS"])
    if _site_repos is not None:
        return list(_site_repos)
    from common.deployment import LEGACY_REPOS   # deployment reads this module's env file
    return split_repos(LEGACY_REPOS)


def self_managed() -> bool:
    """Only a locally configured customer deployment may select local files and SMTP."""
    return get("AGENT_RUNTIME_SITE_MODE").strip().lower() == "self"


def standalone() -> bool:
    """Only the installer opts in. Missing credentials never unlock a registered site."""
    return (self_managed() and get("AGENT_RUNTIME_STANDALONE") == "1"
            and not get("AGENT_RUNTIME_SITE_LINK_FILE") and not get("AGENT_RUNTIME_SITE_LINK_KEY")
            and not get("AGENT_RUNTIME_PROJECT").startswith("pool-"))
