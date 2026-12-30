"""the worker installs what its self-check found missing, in the background, by itself.

The self-check (worker/selfcheck.py, on start and every AGENT_RUNTIME_SELFCHECK_HOURS = 6 h) only *looks*; this
module then installs each missing item that is on the whitelist below, one background task per item, while the
worker keeps taking every other kind of task. When an install ends, the item's new result goes into the capability
report and the next heartbeat (15 s) carries it: the server then hands this machine the tasks that need it.

What may be installed is fixed here and in worker/runtime.py (pinned versions, official URLs, published sha256):
    python     uv (pinned release) installs a managed CPython 3.12 into <tools>/python
    engine     the repository's engine environment: one shared venv per repository (<tools>/envs/<repo>)
    tesseract  macOS: brew install tesseract tesseract-lang; Linux: apt-get with password-less sudo;
               otherwise conda-forge tesseract (micromamba) + tessdata_fast eng/chi_sim into <tools>/tesseract
    blender    the official portable Blender 3.6.23 (Linux tar.xz, macOS dmg -> Blender.app) into <tools>/blender
    age        the official age release binary into <tools>/bin
    isolation  Linux with password-less sudo: apt-get install bubblewrap socat, and only where they could then start
               (worker/isolation.py); otherwise the page gives the command. No security setting is ever changed.
Nothing a task, a repository or the server says can add to it or change a version.

Never installed: a login (Claude / Codex: "needs_login", a person does it once over RustDesk), repository access
(the deploy key flow of an earlier change), a missing mirror (the prewarm brings it).

Each item's state, sent with the report under items.<item>.install:
    {"state": "installing" | "installed" | "failed" | "needs_login", "started_at", "finished_at", "attempts",
     "code", "detail", "next_at", "auto"}
A failure is retried after BACKOFF (10 min, 30 min, 2 h, 6 h); after MAX_AUTO attempts it waits for 「重试安装」 on
/admin (or new worker code). TOOLS_DIR_UNAVAILABLE (the work root's disk is not mounted) is not counted: it is
looked at again every 10 minutes until the disk is back.

MAX_AUTO = common.autofix.MAX_ATTEMPTS (3; AGENT_RUNTIME_AUTOFIX_MAX). A new try is never the same
install unchanged: before it, the repair common/autofix.FIXES registers for the last failure's code runs
(worker/runtime.REPAIRS via the `repair` callback) and the state says what it did ("fix"). After MAX_AUTO failures
the item says so ("needs_manual": the page shows the code's manual steps) and nothing is tried again until
「重新检查」 / 「重试安装」 (attempts back to 0). Each state also carries "max", "reason" (the code being repaired)
and, when the failure names them, "path" and "tools" (for the steps); a not counted wait carries "waiting".
"""
import asyncio
import json
import os
import time
from pathlib import Path
from typing import Awaitable, Callable, Optional

from common import autofix, machine
from common.executors import AGY_INSTALL, AGY_LOGIN

AUTO = ("python", "engine", "tesseract", "blender", "age", "whisper_model", "isolation")      # the whitelist, in install order
LOGIN = {"claude_code": ("Claude", "claude"), "codex": ("Codex", "codex login")}
SKIP = {"MIRROR_MISSING"}                       # nothing to install: the prewarm fetches the mirror
NO_AUTO = {"RUNTIME_UNSUPPORTED_PLATFORM", "BLENDER_RENDER_FAILED", "ENGINE_PREFLIGHT_FAILED"} | {
    c for c in autofix.FIXES if not autofix.auto_fix(c)}                                       # retry won't help
NOT_COUNTED = {"TOOLS_DIR_UNAVAILABLE"} | {c for c in autofix.FIXES if autofix.not_counted(c)}
BACKOFF = (600, 1800, 7200, 21600)
MAX_AUTO = autofix.MAX_ATTEMPTS
KEEP = ("path", "tools", "volume", "image", "why")      # what a failed result names that the steps need


def limit(code: Optional[str]) -> int:
    """How many tries a code gets: MAX_AUTO, or fewer where the table says more cannot help (a changed upstream
    file: one fresh download, then a person / a new worker version)."""
    return max(1, min(MAX_AUTO, autofix.entry(code).get("max_tries") or MAX_AUTO))


def volume_back(st: dict) -> bool:
    """the volume a TOOLS_DIR_UNAVAILABLE waited for is mounted now (no click needed to go on)."""
    from worker import runtime
    p = st.get("path")
    if not p:
        return False
    mp = runtime.volume_of(p)
    return runtime._mounted(mp) if mp is not None else Path(p).is_dir()
STATES = ("installing", "installed", "failed", "needs_login")


def login_hint(item: str) -> str:
    name, cmd = LOGIN[item]
    if machine.is_wsl():
        return f"需登录：{name}（在「模型接入」复制登录命令，到 Windows 的 PowerShell 中运行）"
    return f"需登录：{name}（用 RustDesk 进入终端执行 {cmd}）"


class Provisioner:
    def __init__(self, state_dir: Optional[Path], install: Callable[[str], Awaitable[Optional[dict]]],
                 on_result: Callable[[str, Optional[dict]], None], code: Optional[str] = None,
                 enabled: bool = True, clock: Callable[[], float] = time.time,
                 log: Callable[[str], None] = lambda _: None,
                 repair: Optional[Callable[[str, str, dict], Awaitable[Optional[dict]]]] = None):
        self.path = Path(state_dir) / "provision.json" if state_dir else None
        self.install, self.on_result, self.clock, self.log = install, on_result, clock, log
        self.repair = repair        # (item, code, last state) -> {"action", "done"} | raises
        self.enabled = enabled
        self.tasks: dict[str, asyncio.Task] = {}
        self.items: dict[str, dict] = {}
        saved = self._load()
        for item, st in (saved.get("items") or {}).items():
            if item in AUTO and isinstance(st, dict) and st.get("state") in STATES:
                if st["state"] == "installing":    # the worker stopped during the install: it may run again now
                    st = st | {"state": "failed", "code": "INSTALL_INTERRUPTED", "next_at": 0}
                if code and saved.get("code") != code and st["state"] == "failed":
                    st = st | {"attempts": 0, "next_at": 0, "auto": True}   # new code may install it now
                self.items[item] = st
        self.code = code

    # ------------------------------------------------------------ state file
    def _load(self) -> dict:
        try:
            d = json.loads(self.path.read_text()) if self.path else {}
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self) -> None:
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"code": self.code, "items": self.items}))
            os.replace(tmp, self.path)
        except OSError as e:
            self.log(f"provision state not saved: {type(e).__name__}")

    # ------------------------------------------------------------ what to show
    def annotate(self, items: dict) -> dict:
        """The capability items with each one's install state (a copy; the items themselves stay as they are)."""
        out = {}
        for name, r in (items or {}).items():
            if not isinstance(r, dict):
                out[name] = r
                continue
            if name == "gemini" and r.get("code") in ("EXECUTOR_MISSING", "LOGIN_MISSING"):
                r = r | {"install": {"state": "needs_login", "auto": False,
                                     "hint": (f"本人在终端安装官方 agy ≥1.5.22：{AGY_INSTALL} ，再执行 {AGY_LOGIN}"
                                              if r["code"] == "EXECUTOR_MISSING" else f"本人在终端执行 {AGY_LOGIN}")}}
            elif name in LOGIN and r.get("code") == "LOGIN_MISSING":
                r = r | {"install": {"state": "needs_login", "hint": login_hint(name)}}
            elif name in self.items:
                r = r | {"install": dict(self.items[name])}
            out[name] = r
        return out

    # ------------------------------------------------------------ what to start
    def plan(self, items: dict) -> list[str]:
        """The whitelisted items to install now, in install order."""
        now = self.clock()
        start = []
        for item in AUTO:
            r = (items or {}).get(item)
            st = self.items.get(item)
            if not isinstance(r, dict) or item in self.tasks:
                continue
            if r.get("ok"):
                if st and st.get("state") != "installed":
                    self.items[item] = st | {"state": "installed", "code": None, "detail": None,
                                             "finished_at": st.get("finished_at") or now}
                continue
            code = r.get("code")
            if code in SKIP or not self.enabled:
                continue
            if item == "whisper_model":
                from worker import runtime
                if not runtime.fetch_models_on():      # AGENT_RUNTIME_FETCH_MODELS=0: reported, not fetched
                    continue
            manual = bool(st and st.get("manual"))
            if st and st.get("state") == "failed" and st.get("code") in NOT_COUNTED and volume_back(st):
                # the disk is back (mounted by hand or by anything else): go on at once, counts from 0
                st = self.items[item] = st | {"auto": True, "next_at": 0, "fix_tries": 0, "needs_manual": False}
            if item == "engine" and code == "PYTHON_MISSING" and "python" not in start and "python" not in self.tasks:
                continue        # waits for Python; shown on the Python line
            if not manual:
                if code in NO_AUTO:
                    if not st or st.get("code") != code:
                        self.items[item] = {"state": "failed", "code": code, "detail": r.get("detail"),
                                            "attempts": (st or {}).get("attempts", 0), "auto": False,
                                            "finished_at": now, "max": MAX_AUTO, "needs_manual": True,
                                            **{k: r[k] for k in KEEP if r.get(k)}}
                    continue
                if st and st.get("state") == "failed":
                    if not st.get("auto", True) or st.get("attempts", 0) >= MAX_AUTO or now < (st.get("next_at") or 0):
                        continue
            start.append(item)
        return start

    def kick(self, items: dict) -> list[str]:
        """Start the planned installs (call from the event loop). -> the items started."""
        started = self.plan(items)
        loop = asyncio.get_running_loop()
        for item in started:    # 安装中 from now on (the report sent before the task first runs says so too)
            prev = self.items.get(item) or {}
            attempts = int(prev.get("attempts") or 0) + 1
            # what this try repairs first: the last failure's code, else what the check found
            reason = prev.get("code") if prev.get("state") == "failed" else None
            if not reason and attempts > 1:
                reason = prev.get("reason")
            if not reason:
                reason = ((items or {}).get(item) or {}).get("code")
            self.items[item] = {"state": "installing", "started_at": self.clock(), "attempts": attempts, "auto": True,
                                "max": MAX_AUTO, "reason": reason, "fix_tries": int(prev.get("fix_tries") or 0),
                                **{k: prev[k] for k in KEEP if prev.get(k)}}
            self.tasks[item] = loop.create_task(self._run(item))
        if started:
            self.save()
        return started

    def retry(self, item: str) -> bool:
        """「重试安装」 from /admin: the next kick tries it again, whatever its attempts and backoff."""
        if item not in AUTO or item in self.tasks:
            return False
        st = self.items.get(item) or {}
        self.items[item] = st | {"manual": True, "attempts": 0, "next_at": 0, "auto": True, "needs_manual": False,
                                 "fix_tries": 0}
        self.save()
        return True

    def busy(self) -> bool:
        return any(not t.done() for t in self.tasks.values())

    # ------------------------------------------------------------ one install
    async def _repair(self, item: str) -> tuple[Optional[str], Optional[dict]]:
        """before a try, the repair registered for the code it follows. -> (what was done, a failure
        result when the repair itself failed: it then counts as this try)."""
        st = self.items[item]
        code = st.get("reason")
        action = autofix.entry(code).get("repair")
        if not (code and action and self.repair is not None):
            return None, None
        desc = autofix.entry(code).get("auto") or action
        try:
            got = await self.repair(item, code, dict(st)) or {}
        except asyncio.CancelledError:
            raise
        except Exception as e:
            fail_code = getattr(e, "code", None) or "AUTOFIX_FAILED"
            detail = f"自动修复（{desc}）失败：{e}"[:240]
            self.log(f"provision {item}: repair {action} for {code} failed: {type(e).__name__}")
            if fail_code in NOT_COUNTED:
                detail = str(e)[:240]          # the cause itself (e.g. "sampleproject not mounted"), as the check says it
            return desc, {"ok": False, "code": fail_code, "detail": detail,
                          **({"path": e.path} if getattr(e, "path", None) else {}),
                          **(getattr(e, "extra", None) or {})}
        self.log(f"provision {item}: repair {action} for {code}: {len(got.get('done') or [])} change(s)")
        return desc, None

    async def _run(self, item: str) -> None:
        attempts = self.items[item]["attempts"]
        self.log(f"provision {item}: installing (attempt {attempts}/{MAX_AUTO})")
        try:
            if item == "engine" and "python" in self.tasks and self.tasks["python"] is not asyncio.current_task():
                try:
                    await asyncio.shield(self.tasks["python"])
                except Exception:
                    pass
            fix, failed = await self._repair(item)
            if fix:
                self.items[item]["fix"] = fix
            if failed is not None:
                result = failed
            else:
                try:
                    result = await self.install(item)
                except asyncio.CancelledError:
                    raise
                except Exception as e:      # a bug in an installer is a failure like any other, never a crash
                    result = {"ok": False, "code": "RUNTIME_ERROR", "detail": type(e).__name__}
            now = self.clock()
            if result is not None and not result.get("ok") and result.get("code") in SKIP:
                # what could be installed is (the merge puts any installable gap first); only a
                # repository still waiting for its mirror fails. Not a failed install, no retry: once that mirror is
                # fetched, the check says what it needs and plan() starts this item again.
                self.items[item] = {"state": "installed", "started_at": self.items[item]["started_at"],
                                    "finished_at": now, "attempts": attempts, "code": None, "auto": True}
                self.log(f"provision {item}: installed where a mirror is ready; waiting for the others")
            elif result is None or result.get("ok"):
                self.items[item] = {"state": "installed", "started_at": self.items[item]["started_at"],
                                    "finished_at": now, "attempts": attempts, "code": None, "auto": True}
                self.log(f"provision {item}: installed")
            else:
                code = result.get("code") or "UNKNOWN"
                prev = self.items[item]
                fix_tries = int(prev.get("fix_tries") or 0)
                if code in NOT_COUNTED:
                    # not a failed program (attempts unchanged), but its own repair (attach the disk
                    # image) is tried at most limit() times; then 需要手动处理 until the volume shows up
                    attempts -= 1
                    wait = BACKOFF[0]
                    if prev.get("fix") and prev.get("reason") in NOT_COUNTED:
                        fix_tries += 1
                    auto = not result.get("manual_now") and fix_tries < limit(code)
                else:
                    wait = BACKOFF[min(attempts - 1, len(BACKOFF) - 1)]
                    auto = code not in NO_AUTO and attempts < limit(code)
                self.items[item] = {"state": "failed", "started_at": prev["started_at"],
                                    "finished_at": now, "attempts": attempts, "code": code,
                                    "detail": str(result.get("detail") or "")[:240], "auto": auto,
                                    "next_at": now + wait if auto else None, "max": MAX_AUTO,
                                    "reason": prev.get("reason"), "needs_manual": not auto,
                                    **({"fix": prev["fix"]} if prev.get("fix") else {}),
                                    **({"fix_tries": fix_tries, "fix_max": limit(code)} if code in NOT_COUNTED else {}),
                                    **{k: result[k] for k in KEEP if result.get(k)}}
                self.log(f"provision {item}: failed {code} ({attempts}/{MAX_AUTO})"
                         + (f", again in {wait // 60} min after its repair" if auto else
                            ", needs a person: manual steps on /admin, then 重新检查"))
            try:
                self.on_result(item, result)
            except Exception as e:
                self.log(f"provision {item}: result not recorded ({type(e).__name__})")
        finally:
            self.tasks.pop(item, None)
            self.save()
