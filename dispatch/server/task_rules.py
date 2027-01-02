"""a project's own task rules, placed after the mandatory run instruction.

A caller passes only a short identifier (submit_task prompt_prefix="task-rules", or "task-rules@3" for a fixed
version). The server looks it up in the task's own project, and only when an admin switched the feature on for
that project (projects.task_rules_enabled; off by default, no project rules). The project's 负责人 (or an
admin) keeps the rule text here: every save is a new, never-changing version; one version per name is the
selected one (the one a bare name means).

The source is always text stored in this table. An identifier is a name, never a path, URL, repository or
command; nothing is fetched or run. No fallback: an unknown name, a missing version, a project without the
switch, or a name that exists only in another project is an error, never silently skipped or borrowed.

At submission the chosen version is copied onto the task (tasks.prompt_prefix = "name@version",
prompt_prefix_sha, prompt_prefix_text). tasks.prompt stays the caller's own text: classification (task_type,
heavy/light) only ever reads that, and each lease builds prefix + body afresh, so a retry or a later edit to the
rules never adds a second copy or changes a queued task.
"""
import hashlib
import re
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS task_rules(
  project TEXT NOT NULL, name TEXT NOT NULL, version INT NOT NULL, text TEXT NOT NULL, sha256 TEXT NOT NULL,
  created_at TEXT, created_by TEXT NULL, PRIMARY KEY(project, name, version));
CREATE TABLE IF NOT EXISTS task_rules_active(
  project TEXT NOT NULL, name TEXT NOT NULL, version INT NOT NULL, updated_at TEXT, updated_by TEXT NULL,
  PRIMARY KEY(project, name));
"""

# A name: letters, digits, - and _ (no / \ . : or spaces, so never a path or URL); optional @<version>.
NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
REF_RE = re.compile(r"(?P<name>[a-z0-9][a-z0-9_-]{0,47})(?:@v?(?P<version>[1-9][0-9]{0,5}))?")
MAX_CHARS = 20000
SEPARATOR = "\n\n"
_SOLO = "你是本单唯一执行者；不要派单、不要查询或等待本单；不许暂停、终止任何执行器进程"
_LEGACY_RUN_INSTRUCTION = _SOLO + "；遇到障碍就回报并结束。"
_PROCESS_RULES = (
    "\n这台机器上同时有别的任务在跑：要结束进程时，只结束你自己启动的，并且按进程号（或你自己启动的进程组）结束；"
    "不要用 pkill、killall、kill $(pgrep …) 这类按名字或命令行匹配的方式，也不要结束不是你启动的 pytest、python、node、chrome 等进程；"
    "给长时间命令设超时请用 timeout 包住这条命令本身。")
_TASK_GUIDANCE = (
    "\n创建、测试和清理临时文件分开执行。清理时用单独的命令，直接写出本次创建的临时文件路径，不用变量或通配符。"
    "如果非必需的命令被拒绝，跳过该命令，继续完成其余工作，最后简短说明哪条命令未执行。"
    "若整串命令被拒，单独执行其中允许的必要步骤。不得绕过拒绝。必要步骤确实无法完成时，说明阻碍并停止。"
    "涉及付款、发布或删除用户数据时，仍须按原要求停止并确认。"
    "\n最终回复使用用户最新提问正文的语言，忽略运行要求、项目规则和工具输出所用的语言。")
RUN_INSTRUCTION = _SOLO + "。" + _PROCESS_RULES + _TASK_GUIDANCE
DISPATCH_INSTRUCTION = (
    "已允许使用本项目的 ROAN 调度工具。仅按用户要求提交任务，不要查询或等待本任务，"
    "不得向下转授调度权限，不许暂停、终止任何执行器进程。" + _PROCESS_RULES + _TASK_GUIDANCE)
# Every 出图类 order (tasks.task_type=design), after the run instruction. Fixed text: the page and the docs quote it.
DESIGN_INSTRUCTION = (
    "这是一张出图单：直接用你的生图能力出图，不写代码，不跑测试，不找仓库，不搭网页再截图。附件里的图是参考图，先看图再出。"
    "默认只出一张，指令里另说了数量就按指令。成品图放到工作目录的 outputs/ 下（生图工具把图存在别处时，复制过来），出完就结束，"
    "回复里用一两句话说明改了什么。生图能力不可用就直接说明原因并结束，不要用代码画图代替。")
_MANUAL_HEADERS = re.compile(r"^(?:\s*(?:" + re.escape(RUN_INSTRUCTION) + "|" + re.escape(_LEGACY_RUN_INSTRUCTION)
                             + "(?:" + re.escape(_PROCESS_RULES) + r")?))+(?:[ \t]*\r?\n)*")


class RuleError(Exception):
    def __init__(self, status: int, code: str, msg: str):
        super().__init__(msg)
        self.status, self.code, self.msg = status, code, msg


def parse_ref(value: Optional[str]) -> Optional[tuple[str, Optional[int]]]:
    """None for no prefix; (name, version or None) for a valid identifier; RuleError otherwise."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise RuleError(400, "BAD_PROMPT_PREFIX", "prompt_prefix: a rule name such as task-rules or task-rules@3")
    raw = value.strip().lower()
    if not raw:
        return None
    m = REF_RE.fullmatch(raw)
    if not m:
        raise RuleError(400, "BAD_PROMPT_PREFIX",
                        "prompt_prefix 只接受本项目规则标识（如 task-rules 或 task-rules@3），不接受正文、路径、URL 或命令")
    return m["name"], int(m["version"]) if m["version"] else None


def check_name(name: str) -> str:
    n = (name or "").strip().lower()
    if not NAME_RE.fullmatch(n):
        raise RuleError(400, "BAD_RULE_NAME", "rule name: a-z 0-9 - _ (max 48), no path or URL")
    return n


def clean_text(text: str) -> str:
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n").rstrip()
    if not t.strip():
        raise RuleError(400, "EMPTY_RULES", "rule text is empty")
    if len(t) > MAX_CHARS:
        raise RuleError(400, "RULES_TOO_LONG", f"rule text: at most {MAX_CHARS} characters")
    if "\x00" in t:
        raise RuleError(400, "BAD_RULES", "rule text: no NUL characters")
    return t


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def enabled(db, project: str) -> bool:
    row = db.one("SELECT task_rules_enabled FROM projects WHERE name=?", project)
    return bool(row and row["task_rules_enabled"])


def resolve(db, project: str, ref: tuple[str, Optional[int]]) -> dict:
    """The version a task in this project takes: {"ref": "name@v", "sha256", "text"}. Only this project's rows."""
    name, version = ref
    if not enabled(db, project):
        raise RuleError(400, "TASK_RULES_DISABLED",
                        f"项目 {project} 未启用任务规则前缀（需管理员开启）；prompt_prefix 未生效，任务未创建")
    if version is None:
        active = db.one("SELECT version FROM task_rules_active WHERE project=? AND name=?", project, name)
        if not active:
            raise RuleError(400, "TASK_RULES_NOT_FOUND", f"项目 {project} 没有规则 {name}（或尚未选用版本）")
        version = active["version"]
    row = db.one("SELECT version, text, sha256 FROM task_rules WHERE project=? AND name=? AND version=?",
                 project, name, version)
    if not row:
        raise RuleError(400, "TASK_RULES_NOT_FOUND", f"项目 {project} 没有规则 {name}@{version}")
    if sha(row["text"]) != row["sha256"]:
        raise RuleError(409, "TASK_RULES_CORRUPT", f"规则 {name}@{version} 校验不一致，任务未创建")
    return {"ref": f"{name}@{row['version']}", "sha256": row["sha256"], "text": row["text"]}


def same_request(ref: Optional[tuple[str, Optional[int]]], stored: Optional[str]) -> bool:
    """Idempotent replay: does the stored "name@v" (or None) answer this request?"""
    if ref is None or stored is None:
        return ref is None and stored is None
    name, _, ver = stored.partition("@")
    return ref[0] == name and (ref[1] is None or str(ref[1]) == ver)


def compose(text: str, body: str) -> str:
    return text + SEPARATOR + body


def without_run_instruction(text: str) -> str:
    """Collapse legacy manual headers only. Keep literal quotations inside the order."""
    return _MANUAL_HEADERS.sub("", text, count=1)


def lease_prompt(task: dict, brief: str) -> dict:
    """Run leases only. Old workers consume prompt directly, sparse prep slices at chars."""
    prefix = DISPATCH_INSTRUCTION if task.get("allow_dispatch_tools") else RUN_INSTRUCTION
    if task.get("task_type") == "design":
        prefix = compose(prefix, DESIGN_INSTRUCTION)
    meta = {}
    if task.get("prompt_prefix_text"):
        rules = without_run_instruction(task["prompt_prefix_text"])
        if rules:
            prefix = compose(prefix, rules)
        meta.update(ref=task["prompt_prefix"], sha256=task["prompt_prefix_sha"])
    prefix = compose(prefix, brief)
    return {"prompt": prefix + without_run_instruction(task["prompt"]),
            "prompt_prefix": {**meta, "chars": len(prefix)}}


def publish(db, project: str, name: str, text: str, by: Optional[str], at: str, activate: bool = True) -> dict:
    """Save a new version (or reuse the newest one when the text is the same) and, by default, select it."""
    name, text = check_name(name), clean_text(text)
    digest = sha(text)
    last = db.one("SELECT version, sha256 FROM task_rules WHERE project=? AND name=? ORDER BY version DESC LIMIT 1",
                  project, name)
    if last and last["sha256"] == digest:
        version, created = last["version"], False
    else:
        version, created = (last["version"] + 1 if last else 1), True
        db.run("""INSERT INTO task_rules(project, name, version, text, sha256, created_at, created_by)
                  VALUES(?,?,?,?,?,?,?)""", project, name, version, text, digest, at, by)
    if activate:
        select(db, project, name, version, by, at)
    return {"name": name, "version": version, "sha256": digest, "created": created, "activated": activate}


def select(db, project: str, name: str, version: int, by: Optional[str], at: str) -> None:
    name = check_name(name)
    if not db.one("SELECT 1 FROM task_rules WHERE project=? AND name=? AND version=?", project, name, version):
        raise RuleError(404, "TASK_RULES_NOT_FOUND", f"项目 {project} 没有规则 {name}@{version}")
    db.run("""INSERT INTO task_rules_active(project, name, version, updated_at, updated_by) VALUES(?,?,?,?,?)
              ON CONFLICT(project, name) DO UPDATE SET version=excluded.version, updated_at=excluded.updated_at,
              updated_by=excluded.updated_by""", project, name, version, at, by)


def listing(db, project: str) -> dict:
    active = {r["name"]: r["version"] for r in
              db.all("SELECT name, version FROM task_rules_active WHERE project=?", project)}
    rules: dict[str, dict] = {}
    for r in db.all("""SELECT name, version, sha256, length(text) chars, created_at, created_by FROM task_rules
                       WHERE project=? ORDER BY name, version""", project):
        item = rules.setdefault(r["name"], {"name": r["name"], "active_version": active.get(r["name"]), "versions": []})
        item["versions"].append({k: r[k] for k in ("version", "sha256", "chars", "created_at", "created_by")})
    return {"project": project, "enabled": enabled(db, project), "rules": list(rules.values())}


def text_of(db, project: str, name: str, version: Optional[int]) -> dict:
    name = check_name(name)
    if version is None:
        active = db.one("SELECT version FROM task_rules_active WHERE project=? AND name=?", project, name)
        version = active and active["version"]
    row = version and db.one("SELECT name, version, text, sha256, created_at, created_by FROM task_rules "
                             "WHERE project=? AND name=? AND version=?", project, name, version)
    if not row:
        raise RuleError(404, "TASK_RULES_NOT_FOUND", f"项目 {project} 没有规则 {name}")
    return dict(row)
