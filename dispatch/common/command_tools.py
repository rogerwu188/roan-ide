"""A command requirement belongs to the original order, never to the worker's appended instructions."""
import re

from common import content_block

CODE = "COMMAND_TOOLS_UNAVAILABLE"
MESSAGE = "执行环境没有可用的命令工具，无法完成任务。"
RETRY = "执行环境没有可用的命令工具，正在改用其他来源或机器。"

# There is no general 'other means chat' or 'no tool calls means failure' rule.
# Only explicit execution requests justify refusing a launch. An executor can
# also report a missing terminal for work whose wording we did not recognize.
_ANSWER = re.compile(
    r"^(?:请问|如何|怎么|为什么|什么是|请?(?:解释|翻译|说明|只(?:需|要)?(?:回答|答复|解释|说明|讨论|翻译)))"
    r"|(?:无需|不必|不要|不用|禁止)(?:实际)?(?:运行|执行|(?:调用|使用)(?:命令|工具|终端|shell))"
    r"|^(?:please )?(?:just (?:answer|explain)|answer only|how (?:do|can|to)|what (?:is|does)|explain|translate)\b"
    r"|\b(?:do not|don't|without) (?:run(?:ning)?|execut(?:e|ing)|us(?:e|ing) (?:a |the )?(?:shell|tools?))\b"
    r"|^(?:你(?:能|可以|有).{0,24}吗[?？]?|can you run commands\?)$"
    r"|(?:실행하지|답변만|설명만|설명해|번역해)|\b(?:solo responde|solo explica|sin ejecutar|no ejecutes|explica|traduce)\b", re.I)
_RUN = re.compile(
    r"(?:执行|运行|跑一下|跑一遍|跑一次)(?:一条|一下|以下|这条|这个|下面的|本机|本地|终端|脚本|命令|测试|代码|[ \t`]|pwd\b)"
    r"|(?:请|先|实际)跑\s*`?(?:pwd|pytest|git|bash|python)\b|^`?pwd`?(?:$|;)"
    r"|(?:实测|实际测试)[\s\S]{0,120}(?:上传|下载|读写|备份)|(?:上传|下载|读写).{0,12}实测"
    r"|\b(?:run|execute|ejecuta|ejecutar|corre)\s+(?:(?:the|this|a|el|este|un)\s+)?"
    r"(?:[`$]|pwd\b|ls\b|git\b|date\b|python|pytest|npm\b|bash\b|shell|command|script|tests?|comando|pruebas)"
    r"|(?:명령어?|터미널|테스트|pwd).{0,18}실행", re.I)
_MISSING = re.compile(
    r"(?:没有|缺少|(?:未|不)(?:提供|开放|启用|配备|支持)|无法(?:调用|使用|访问)|无可用).{0,24}"
    r"(?:终端|命令行?(?:执行)?(?:或文件访问)?工具|命令执行(?:能力|权限|环境|接口)|shell|bash|exec_command)"
    r"|(?:当前|本次|这个)?(?:会话|环境|工位|执行器)(?:中|里)?(?:无法|不能|不支持)(?:执行|运行)(?:本机|本地)?命令"
    r"|(?:没有|未提供|无可用).{0,12}工具.{0,30}(?:无法执行|无法运行|pwd\b)"
    r"|(?:终端|命令(?:行|执行)?|shell|bash|exec_command)(?:工具|接口)?.{0,8}(?:不可用|未提供|未开放|被禁用)"
    r"|\b(?:no|without|(?:do not|don't|cannot|can't) (?:have|access|use)).{0,36}"
    r"\b(?:terminal|shell|bash|command[- ](?:line|execution|tools?)|exec_command)\b"
    r"|\b(?:terminal|shell|command|bash|exec_command)(?: (?:execution )?tools?)? (?:is |are )?(?:not available|unavailable|disabled)"
    r"|(?:터미널|명령(?:어)? 실행 도구|셸).{0,20}(?:없|사용할 수 없)"
    r"|\b(?:no (?:tengo|hay|dispongo)|sin acceso).{0,40}(?:terminal|shell|ejecutar comandos)", re.I)


def _prompt(task):
    # A lease also contains the site's header, task rules and prior turns.
    prefix = task.get("prompt_prefix")
    start = prefix.get("chars", 0) if isinstance(prefix, dict) else 0
    return (task.get("prompt") or "")[start:start + 8192].strip()


def answer_only(task):
    if task.get("inbox_read_only") or task.get("internal_job") == "answer":
        return True
    return bool(_ANSWER.search(_prompt(task)[:500]))


def required(task):
    if answer_only(task):
        return False
    return bool(task.get("require_changes") or task.get("merge_job") or task.get("task_type") == "coding"
                or _RUN.search(_prompt(task)))


def reported(task, result, *, command_seen=None):
    """A normal exit with an explicit inability to act. Never retry on generated text."""
    text = result.get("final_text")
    if not isinstance(text, str) or not text:
        return False
    first = text[:800].strip()
    if not _MISSING.search(first) or answer_only(task):
        return False
    # Workers distinguish shell calls from unrelated activity such as a web
    # search. Older completions carry just one activity bit, so err on the safe side.
    if command_seen is None:
        command_seen = content_block.activity(result)
    if command_seen:
        return False
    return bool(required(task) or re.search(
        r"受阻|无法(?:执行|完成|运行)|未(?:执行|完成|运行)|当前(?:会话|环境)|\bI (?:can.?t|cannot|do not|don.t)|"
        r"\bblocked\b|\bno (?:tengo|dispongo)|실행할 수 없", first, re.I))
