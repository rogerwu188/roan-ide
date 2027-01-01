"""an earlier change, server side: what a worker says about its SSH key and its capabilities, which tasks that keeps off a
machine, the one step a person has to take for each missing capability, and the GitHub deploy key registration.

Loose coupling (the rule of the whole protocol):
- a worker that sends no capability report (older code) is never held back by this module;
- an item the report does not have, or has for other repositories only, blocks nothing;
- the worker's version is never compared: only the error codes in its report count.

Settings (server env; values are never logged or returned, only these names appear anywhere):
  AGENT_RUNTIME_GITHUB_ADMIN_TOKEN   a GitHub token that may add deploy keys (repo admin). Unset: no automatic
                                     registration; /admin shows the key and the person adds it.
  AGENT_RUNTIME_DEPLOY_KEY_REPOS     owner/name list the server may add a machine's key to (comma separated). Only
                                     these: a worker never chooses the repository its key gets written into.
                                     Unset: common.deployment.LEGACY_REPOS on the primary site only,
                                     none on a team/mirror site. Workers that set no AGENT_RUNTIME_REPOS of their own
                                     work on this list (`work_repos` in the register/heartbeat reply).
  AGENT_RUNTIME_DEPLOY_KEY_WRITE     "1" (default): with write access (workers push ar/<task> branches); "0" read-only.
"""
import json
import re
import time
from typing import Any, Callable, Optional

from common import autofix, config, deployment, machine
from server import console_batch, isolation

TOKEN_VAR = "AGENT_RUNTIME_GITHUB_ADMIN_TOKEN"
REPOS_VAR = "AGENT_RUNTIME_DEPLOY_KEY_REPOS"
WRITE_VAR = "AGENT_RUNTIME_DEPLOY_KEY_WRITE"
GITHUB_API = "https://api.github.com"
PUBLIC_KEY = re.compile(r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp256) ([A-Za-z0-9+/=]{40,800})(?: ([^\n\r]{0,200}))?$")
FINGERPRINT = re.compile(r"^SHA256:[A-Za-z0-9+/=]{20,80}$")
SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ITEMS = ("repo_access", "python", "engine", "blender", "age", "tesseract", "whisper_model", "claude_code", "codex",
         isolation.ITEM)     # 命令隔离: checked separately for protected jobs
NEEDABLE = {"python", "engine", "blender", "age", "tesseract", "whisper_model"}   # what a task may name in `needs`
CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,47}$")
# what the worker installs by itself (worker/provision.py), and the install states it reports
INSTALLABLE = ("python", "engine", "tesseract", "blender", "age", "whisper_model", isolation.ITEM)   # + whisper_model
INSTALL_STATES = ("installing", "installed", "failed", "needs_login")
LOGIN_HINT = {"claude_code": "请通过 RustDesk 在终端执行 claude 并登录。",
              "codex": "请通过 RustDesk 在终端执行 codex login。"}
CLOUD_LOGIN_HINT = {"claude_code": "用安装终端的用户连接云主机，运行 claude 登录自己的 Claude 账号。",
                    "codex": "用安装终端的用户连接云主机，运行 codex login --device-auth 登录自己的 ChatGPT 账号。"}
# Windows (WSL): the tools are inside its Linux, so the bare command fails in PowerShell. The page has the whole one.
WSL_LOGIN_HINT = {"claude_code": "请在「模型接入」点击「接入订阅账号」，选择这台终端和 Claude，复制登录命令到 Windows 的 PowerShell 中运行。",
                  "codex": "请在「模型接入」点击「接入订阅账号」，选择这台终端和 Codex，复制登录命令到 Windows 的 PowerShell 中运行。"}

# The one thing a person does for each error code (shown in red on /admin). {host} and {repo} are filled in.
HUMAN_STEP = {
    "DEPLOY_KEY_NOT_REGISTERED": "请在「新机」中选择「一键登记」。若未配置 GitHub 管理凭据，请在 {repo} 的 Deploy keys 添加公钥，勾选 Allow write access 后选择「已手工添加」。",
    "REPO_ACCESS_DENIED": "在「新机」中选择「一键登记」，将本机公钥登记为 {repo} 的 Deploy key。",
    "DEPLOY_KEY_OTHER_REPO": "公钥已关联其他仓库。请删除该仓库的 Deploy key 后重新登记。",
    "REPO_UNREACHABLE": "请检查 {host} 的网络、代理和防火墙，确保可连接 github.com:22。",
    "SSH_KEYGEN_MISSING": "在 {host} 安装 OpenSSH 客户端（ssh-keygen）",
    "SSH_KEYGEN_FAILED": "在 {host} 上检查 ~/.config/agent-runtime/ssh 是否可写，然后重启 worker",
    "SSH_MISSING": "在 {host} 安装 OpenSSH 客户端（ssh）",
    # not a missing Python: the repository's mirror is not on the machine yet (wait, below, says why)
    "MIRROR_MISSING": "{host} 暂无 {repo} 镜像。授权后将自动拉取并重新检查环境。",
    "UV_MISSING": "请确保 {host} 可从 github.com 下载 uv，或以 worker 用户安装 uv 后重启 worker。",
    "PYTHON_MISSING": "请确保 {host} 可从 github.com 下载 Python（uv python install），然后重启 worker。",
    "ENV_BUILD_FAILED": "请确保 {host} 可访问 pypi.org 和 files.pythonhosted.org，然后重启 worker。",
    "ENGINE_PREFLIGHT_FAILED": "请在 {host} 安装环境检查中缺少的组件，如 ffmpeg（sudo apt-get install -y ffmpeg）。",
    "BLENDER_MISSING": "请确保 {host} 可访问 download.blender.org，然后重启 worker。",
    "BLENDER_TOO_OLD": "请在 {host} 移除旧版 Blender 或 sampleproject_BLENDER 设置，重启 worker 以安装便携版 3.6。",
    "BLENDER_RENDER_FAILED": "在 {host} 安装 Blender 运行库：sudo apt-get install -y libxi6 libxxf86vm1 libxfixes3 libxrender1 libgl1 libxkbcommon0 libsm6",
    "AGE_MISSING": "请确保 {host} 可从 github.com 下载 age，然后重启 worker。",
    "TESSERACT_MISSING": "worker 自动安装失败时，请在 {host} 执行 sudo apt-get install -y tesseract-ocr tesseract-ocr-eng tesseract-ocr-chi-sim。",
    "TESSERACT_INSTALL_FAILED": "请确保 {host} 可访问 github.com 和 conda.anaconda.org，或配置 Homebrew 或免密 sudo 后重试安装。",
    "TOOLS_DIR_UNAVAILABLE": "{host} 的工具盘未挂载。系统将尝试自动挂载同名磁盘映像，最多 3 次，成功后继续安装。",
    # not the same cause as a disk that is not there
    "TOOLS_DIR_NO_PERMISSION": "{host} 工具目录不可写，系统将切换至用户目录。若仍失败，请按手动步骤恢复目录权限。",
    "TOOLS_DISK_FULL": "{host} 工作盘空间不足，请释放至少 2 GB 后重新检查。",
    "INSTALL_INTERRUPTED": "worker 重启导致安装中断，将自动重试。",
    "WHISPER_MODEL_MISSING": "worker 将自动下载 Whisper 模型（AGENT_RUNTIME_FETCH_MODELS=0 时关闭）。若失败，请按手动步骤处理。",
    "RUNTIME_UNSUPPORTED_PLATFORM": "{host} 无可用便携包，请手动安装后重启 worker。",
    "RUNTIME_DOWNLOAD_FAILED": "请确保 {host} 可访问下载源（github.com 或 download.blender.org），然后重启 worker。",
    "RUNTIME_CHECKSUM_MISMATCH": "{host} 安装包校验失败，将自动重新下载。若仍失败，请检查代理设置。",
    "LOGIN_MISSING": "请通过 RustDesk 连接 {host}，以 worker 用户执行 claude 或 codex login。",
    "EXECUTOR_MISSING": "在 {host} 安装该执行器（claude / codex）",
}
# why a MIRROR_MISSING line waits (field `wait` of a blocked line; the code stays MIRROR_MISSING)
MIRROR_WAIT_STEP = {
    "repo_access": "请按「仓库权限」步骤为 {repo} 授权，系统将自动拉取镜像并重新检查环境。",
    "mirror": "{host} 正在重试拉取 {repo} 镜像，完成后自动检查环境。",
    "unchecked": "{host} 将在下次环境检查时核对 {repo} 的访问权限。",
}
DEFAULT_STEP = "请在 {host} 查看 worker 日志中的 self-check 记录，按错误码处理后重启 worker。"


def _s(v: Any, n: int = 120) -> Optional[str]:
    return str(v)[:n] if isinstance(v, (str, int, float)) and not isinstance(v, bool) else None


def clean_key(d: Any) -> Optional[dict]:
    """The public key and fingerprint a worker reports (anything else is dropped)."""
    if not isinstance(d, dict):
        return None
    pub, fp = d.get("public_key"), d.get("fingerprint")
    if isinstance(pub, str) and PUBLIC_KEY.match(pub.strip()) and isinstance(fp, str) and FINGERPRINT.match(fp):
        return {"public_key": pub.strip(), "fingerprint": fp}
    code = d.get("error_code")
    if isinstance(code, str) and CODE_RE.match(code):
        return {"error_code": code}
    return None


def _clean_install(d: Any) -> Optional[dict]:
    """items.<item>.install as the worker reports it, reduced to known keys."""
    if not isinstance(d, dict) or d.get("state") not in INSTALL_STATES:
        return None
    out: dict = {"state": d["state"]}
    for k in ("started_at", "finished_at", "next_at"):
        v = d.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = float(v)
    if isinstance(d.get("attempts"), int) and not isinstance(d.get("attempts"), bool):
        out["attempts"] = max(0, min(d["attempts"], 99))
    if isinstance(d.get("code"), str) and CODE_RE.match(d["code"]):
        out["code"] = d["code"]
    for k in ("detail", "hint", "fix", "path", "tools", "waiting", "volume", "image", "why"):
        if _s(d.get(k), 240):
            out[k] = _s(d[k], 240)
    for k in ("fix_tries", "fix_max"):
        if isinstance(d.get(k), int) and not isinstance(d.get(k), bool):
            out[k] = max(0, min(d[k], 20))
    for k in ("auto", "needs_manual"):
        if isinstance(d.get(k), bool):
            out[k] = d[k]
    if isinstance(d.get("max"), int) and not isinstance(d.get("max"), bool):
        out["max"] = max(1, min(d["max"], 20))     # a worker that sends it repairs before each try
    if isinstance(d.get("reason"), str) and CODE_RE.match(d["reason"]):
        out["reason"] = d["reason"]
    return out


def _clean_result(r: Any) -> Optional[dict]:
    if not isinstance(r, dict):
        return None
    out: dict = {"ok": r.get("ok") is True}
    code = r.get("code")
    out["code"] = code if isinstance(code, str) and CODE_RE.match(code) else (None if out["ok"] else "UNKNOWN")
    for k in ("version", "via", "detail", "health", "opens", "deploy_key", "path", "tools", "volume", "image", "why", "effect"):
        if _s(r.get(k), 240) is not None:
            out[k] = _s(r[k], 240)
    for k in ("render_s", "preflight_s", "check_s"):
        if isinstance(r.get(k), (int, float)) and not isinstance(r.get(k), bool):
            out[k] = round(float(r[k]), 2)
    return out


def clean_capabilities(d: Any) -> Optional[dict]:
    """A worker's capability report, reduced to known items and bounded sizes."""
    if not isinstance(d, dict) or not isinstance(d.get("items"), dict):
        return None
    items = {}
    for name in ITEMS:
        r = _clean_result(d["items"].get(name))
        if r is None:
            continue
        repos = d["items"][name].get("repos")
        if isinstance(repos, dict):
            r["repos"] = {k[:100]: v for k, v in ((str(k), _clean_result(v)) for k, v in list(repos.items())[:20])
                          if v is not None}
        inst = _clean_install(d["items"][name].get("install"))
        if inst and (name in INSTALLABLE or (name in LOGIN_HINT and inst["state"] == "needs_login")):
            r["install"] = inst
        items[name] = r
    at = d.get("at")
    return {"items": items, "at": float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else None,
            "trigger": _s(d.get("trigger"), 20), "code": _s(d.get("code"), 64), "running": d.get("running") is True}


def repo_slug(repo: Optional[str]) -> Optional[str]:
    """owner/name of a task's repo (owner/name, git@github.com:owner/name.git, https://github.com/owner/name)."""
    r = (repo or "").strip()
    m = re.match(r"^(?:git@github\.com:|ssh://git@github\.com/|https://github\.com/)?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)"
                 r"(?:\.git)?/?$", r)
    return m.group(1) if m else None


def needs(task: dict) -> list[tuple[str, Optional[str]]]:
    """What a task needs from a machine: (item, repository or None)."""
    repo = repo_slug(task.get("repo"))
    out: list[tuple[str, Optional[str]]] = []
    if repo:
        out += [("repo_access", repo), ("python", repo)]
    named = task.get("needs")
    if isinstance(named, str):
        try:
            named = json.loads(named)
        except ValueError:
            named = []
    for n in named if isinstance(named, list) else []:
        if n in NEEDABLE and (n, repo) not in out:
            out.append((n, repo))
    text = f"{task.get('title') or ''}\n{task.get('prompt') or ''}"
    if re.search(r"(?i)\bblender\b", text) and ("blender", repo) not in out:
        out.append(("blender", repo))
    return out


def result_for(caps: Optional[dict], item: str, repo: Optional[str]) -> Optional[dict]:
    """The machine's result for one need, or None when its report does not say (then nothing is blocked)."""
    r = ((caps or {}).get("items") or {}).get(item)
    if not isinstance(r, dict):
        return None
    repos = r.get("repos")
    if repo and isinstance(repos, dict) and repos:
        return repos.get(repo)       # reported for other repositories only: unknown here
    return r


def missing(task: dict, caps: Optional[dict], wanted: Optional[list] = None) -> list[dict]:
    """The needs of `task` this machine reported as failing: [{item, repo, code}]. Empty = may take it."""
    out = []
    for item, repo in needs(task) if wanted is None else wanted:
        r = result_for(caps, item, repo)
        if r is not None and r.get("ok") is False:
            out.append({"item": item, "repo": repo, "code": r.get("code") or "UNKNOWN"})
    return out


def human_step(code: Optional[str], host: str, repo: Optional[str] = None) -> str:
    return (HUMAN_STEP.get(code or "") or DEFAULT_STEP).format(host=host, repo=repo or "仓库")


def install_status(item: str, r: dict) -> str:
    """what /admin shows for a failing item: installing | failed | needs_login | missing (the worker
    does not install it, or an older worker that does not say)."""
    inst = r.get("install") or {}
    if item in LOGIN_HINT and (inst.get("state") == "needs_login" or r.get("code") == "LOGIN_MISSING"):
        return "needs_login"
    if inst.get("state") in ("installing", "failed"):
        return inst["state"]
    return "missing"


def mirror_wait(caps: Optional[dict], repo: Optional[str]) -> str:
    """what a MIRROR_MISSING for `repo` waits for: repo_access (the machine may not read the
    repository), mirror (it may: the fetch is pending or is being retried) or unchecked (access not checked yet)."""
    access = ((caps or {}).get("items") or {}).get("repo_access")
    r = (access.get("repos") or {}).get(repo) if isinstance(access, dict) and repo else None
    if not isinstance(r, dict):
        return "unchecked"
    return "mirror" if r.get("ok") else "repo_access"


def fix_state(status: str, inst: dict) -> Optional[str]:
    """installing (a first install) | fixing (repaired and tried again, at most `max` times) |
    waiting (an outside condition, not counted) | manual (the worker stopped: a person follows the steps) |
    None (an older worker that does not repair: shown as before)."""
    if "max" not in inst:
        return None
    if status == "installing":
        return "fixing" if (inst.get("attempts") or 0) > 1 else "installing"
    if status != "failed":
        return None
    if inst.get("waiting") or autofix.waits(inst.get("code")):
        return "waiting"
    return "fixing" if inst.get("auto") else "manual"


VOLUME_WHY = {"image_not_found": "未找到磁盘映像", "encrypted": "磁盘映像需要密码", "no_auto": "当前机器不支持自动挂载"}


def volume_name(inst: dict, path: Optional[str]) -> Optional[str]:
    if inst.get("volume"):
        return inst["volume"]
    p = (path or "").rstrip("/")
    return p.rsplit("/", 1)[-1] if p.startswith(("/Volumes/", "/media/", "/run/media/", "/mnt/")) else None


def fix_view(item: str, code: Optional[str], status: str, inst: dict, host: str, os_name: Optional[str],
             repo: Optional[str], path: Optional[str], tools: Optional[str]) -> dict:
    """an earlier change fields of one line: fix_state, fix {n, max, reason, action, next_at, done, wait} and the line's own
    numbered manual steps (manual: {steps, generic}); recheck = 「重新检查」 applies."""
    state = fix_state(status, inst)
    mx = inst.get("max") or autofix.MAX_ATTEMPTS
    attempts = inst.get("attempts") or 0
    cause = inst.get("reason") if state in ("fixing", "installing") and status == "installing" else code
    vol = volume_name(inst, path)
    ctx = {"volume": vol, "path": path, "tools": tools}
    out = {"fix_state": state, "recheck": item in INSTALLABLE,
           "manual": autofix.manual_steps(code, host, os_name, repo=repo, path=path, tools=tools, item=item,
                                          volume=vol, image=inst.get("image"), why=inst.get("why"),
                                          detail=inst.get("detail"))}
    if state:
        e = autofix.entry(code)
        mx = min(mx, autofix.entry(cause).get("max_tries") or e.get("max_tries") or mx)
        n, tried = min(attempts if status == "installing" else attempts + 1, mx), attempts
        if autofix.not_counted(code) and "fix_tries" in inst:      # its own repair is what is counted
            mx = inst.get("fix_max") or mx
            tried = inst["fix_tries"]
            n = min(tried + 1, mx)
        why = reason_ = autofix.reason(cause, **ctx)
        text = None
        if state == "fixing":
            text = f"自动修复中（第 {n}/{mx} 次，原因：{reason_}）"
        elif state == "manual":
            reason_c = autofix.reason(code, **ctx)
            if autofix.not_counted(code):
                why = VOLUME_WHY.get(inst.get("why") or "") or f"自动挂载 {tried} 次后仍失败"
                text = f"{reason_c}，{why}，请手动处理"
            elif e.get("manual_text"):
                text = e["manual_text"].format(reason=reason_c)
            elif not autofix.auto_fix(code) or tried < mx:
                text = f"无法自动修复，请手动处理（原因：{reason_c}）"
            else:
                text = f"自动修复 {tried} 次后仍失败，请手动处理"
        out["fix"] = {"n": n, "max": mx, "text": text,
                      "tried": tried, "reason": reason_, "code": cause,
                      "action": re.sub(
                          r"\{(\w+)\}", lambda m: str(ctx.get(m.group(1)) or "工作盘"), autofix.entry(cause).get("auto") or "重新安装"),
                      "next_at": inst.get("next_at"), "done": inst.get("fix"),
                      "wait": (autofix.entry(code).get("wait") or "等待外部条件就绪").format(
                          path=path or tools or "工作盘", host=host) if state == "waiting" else None,
                      "no_retry": not autofix.auto_fix(code)}
    return out


def blocked_view(caps: Optional[dict], host: str, os_name: Optional[str] = None) -> list[dict]:
    """What /admin shows in red: each failing item, its code, and the one step a person takes; with an earlier change
    its install state (status, install) and whether 「重试安装」 applies (retry). A MIRROR_MISSING line also says
    what it waits for (wait: repo_access | mirror | unchecked): it is not a missing Python.
    and where its automatic repair stands (fix_state, fix) and its own numbered steps (manual)."""
    out = []
    for item, r in ((caps or {}).get("items") or {}).items():
        if not isinstance(r, dict) or r.get("ok") is not False or item == isolation.ITEM:   # its own line, no fault
            continue
        status = install_status(item, r)
        inst = r.get("install") or {}
        bad = [(repo, rr) for repo, rr in (r.get("repos") or {}).items() if isinstance(rr, dict) and not rr.get("ok")]
        for repo, rr in bad or [(None, r)]:
            code = (inst.get("code") if status == "failed" else None) or rr.get("code") or r.get("code")
            hints = CLOUD_LOGIN_HINT if machine.is_cloud_host(host) else WSL_LOGIN_HINT if os_name == "wsl" else LOGIN_HINT
            step = hints[item] if status == "needs_login" else human_step(code, host, repo)
            line = {"item": item, "repo": repo, "code": code,
                    "detail": (inst.get("detail") if status == "failed" else None) or rr.get("detail"),
                    "step": step, "status": status, "install": inst or None,
                    "retry": item in INSTALLABLE and status == "failed"}
            if code == "MIRROR_MISSING":
                line["wait"] = mirror_wait(caps, repo)
                line["step"] = MIRROR_WAIT_STEP[line["wait"]].format(host=host, repo=repo or "仓库")
                line["retry"] = False
            elif status != "needs_login":
                path = inst.get("path") or rr.get("path") or r.get("path")
                tools = inst.get("tools") or rr.get("tools") or r.get("tools")
                line.update(fix_view(item, code, status, inst, host, os_name, repo, path, tools))
                if code == "TOOLS_DIR_UNAVAILABLE":    # the cause, not the internal exception (PermissionError)
                    line["detail"] = autofix.reason(code, volume=volume_name(inst, path))
            out.append(line)
    return out


# ---------------------------------------------------------------- GitHub deploy keys

def token() -> str:
    return (config.get(TOKEN_VAR) or "").strip()


PRIMARY_HOST = deployment.PRIMARY_HOST     # the same as server/app.PRIMARY_HOST


def primary_site() -> bool:
    """As server/app.primary_site: from this deployment's own setting; an empty primary disables legacy defaults."""
    hosts = {h.strip().lower() for h in (config.get("AGENT_RUNTIME_PUBLIC_HOST") or "").split(",") if h.strip()}
    return bool(PRIMARY_HOST) and not config.self_managed() and (not hosts or PRIMARY_HOST in hosts)


@console_batch.once
def allowed_repos() -> list[str]:
    """AGENT_RUNTIME_DEPLOY_KEY_REPOS as written (empty = none); unset: the legacy repository on
    the primary site only, none on a team/mirror site (it never selected one)."""
    value = config.get(REPOS_VAR) if config.explicit(REPOS_VAR) else (deployment.LEGACY_REPOS if primary_site() else "")
    return [r.strip() for r in (value or "").split(",") if SLUG.match(r.strip())]


def work_repos() -> list[str]:
    """What the server tells a worker that set no AGENT_RUNTIME_REPOS of its own to work on (`work_repos`)."""
    return allowed_repos()[:20]


def key_body(pub: str) -> str:
    parts = (pub or "").split()
    return " ".join(parts[:2])


def register(repo: str, public_key: str, title: str, client: Any, tok: Optional[str] = None) -> dict:
    """Add `public_key` to `repo` as a deploy key (already there: fine). client: an httpx.Client (sync).
    -> {ok, code, id, existing}. The token travels in the Authorization header only, never in a result."""
    tok = tok if tok is not None else token()
    if not tok:
        return {"ok": False, "code": "GITHUB_ADMIN_TOKEN_MISSING"}
    if not SLUG.match(repo or "") or not PUBLIC_KEY.match(public_key or ""):
        return {"ok": False, "code": "BAD_DEPLOY_KEY_REQUEST"}
    headers = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "agent-runtime-server"}
    want = key_body(public_key)
    try:
        for page in range(1, 6):
            r = client.get(f"{GITHUB_API}/repos/{repo}/keys", headers=headers, params={"per_page": 100, "page": page})
            if r.status_code != 200:
                return {"ok": False, "code": _gh_code(r.status_code, "")}
            keys = r.json() if isinstance(r.json(), list) else []
            hit = next((k for k in keys if key_body(str(k.get("key") or "")) == want), None)
            if hit:
                return {"ok": True, "code": None, "id": hit.get("id"), "existing": True,
                        "read_only": hit.get("read_only")}
            if len(keys) < 100:
                break
        r = client.post(f"{GITHUB_API}/repos/{repo}/keys", headers=headers,
                        json={"title": title[:100], "key": want,
                              "read_only": (config.get(WRITE_VAR) or "1") == "0"})
        if r.status_code == 201:
            return {"ok": True, "code": None, "id": r.json().get("id"), "existing": False}
        text = ""
        try:
            text = json.dumps(r.json())
        except Exception:
            pass
        return {"ok": False, "code": _gh_code(r.status_code, text)}
    except Exception as e:   # network, TLS, bad JSON: never the token, never the exception text
        return {"ok": False, "code": "GITHUB_UNREACHABLE", "detail": type(e).__name__}


def _gh_code(status: int, text: str) -> str:
    if status == 422 and "already in use" in text:
        return "DEPLOY_KEY_IN_USE"
    return {401: "GITHUB_TOKEN_REJECTED", 403: "GITHUB_TOKEN_REJECTED", 404: "GITHUB_REPO_NOT_FOUND"}.get(
        status, f"GITHUB_HTTP_{status}")


def register_all(repos: list[str], public_key: str, title: str, client: Any, tok: Optional[str] = None,
                 clock: Callable[[], float] = time.time) -> dict:
    """{repo: {ok, code, id, at}} for every repository in `repos` (the allowed ones the worker works on)."""
    return {repo: register(repo, public_key, title, client, tok) | {"at": clock()} for repo in repos}


def wanted_repos(caps: Optional[dict], allowed: Optional[tuple] = None) -> list[str]:
    """The repositories this machine's key should open: the ones its report names, limited to the allowed list.
    Nothing reported: every allowed repository (a new machine before its first check)."""
    allowed = allowed_repos() if allowed is None else list(allowed)
    reported = list((((caps or {}).get("items") or {}).get("repo_access") or {}).get("repos") or {})
    if not reported:
        return allowed[:1]           # a GitHub deploy key opens exactly one repository
    return [r for r in reported if r in allowed][:1]
