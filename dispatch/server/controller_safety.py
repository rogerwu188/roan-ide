"""Extra limits for unattended controllers. Never copy rejected input into the project brief."""
import re
import unicodedata

from fastapi import HTTPException

from server import controller_brief as brief, i18n

# Only safe, fixed descriptions go into the brief. The patterns also catch direct
# requests to delegate an operation, in addition to the server's closed tool set.
REVIEW = (
    (r"花钱|付费|付款|购买|充值|转账|扣款|付钱|支付|计费|预算|价格|金钱|"
     r"\b(?:pay|paid|purchase|buy|spend|transfer|charge|credit|debit|payment|balance|price|budget|billing|"
     r"pagar|pago|comprar|recargar|gastar|saldo|precio)\b|결제|구매|충전|지출|송금", "请确认费用或付款请求。"),
    (r"停机|关机|停止.{0,6}(机器|工位|主机|服务)|关闭.{0,6}(机器|工位|主机|服务)|"
     r"\b(?:stop|shutdown|shut down|power off|reboot|restart|apagar|detener|reiniciar)\b|종료|중지|정지", "请确认停机请求。"),
    (r"删|清空|移除|销毁|\b(?:delete|remove|erase|drop|purge|wipe|rm|borrar|eliminar|quitar)\b|삭제|제거", "请确认删除请求。"),
    (r"密钥|秘钥|密码|令牌|凭据|\b(?:keys?|tokens?|password|credentials?|secrets?|claves?|contraseña)\b|키 변경|토큰|비밀번호",
     "请确认密钥变更。"),
    (r"权限|角色|授权|管理员|负责人|\b(?:roles?|permissions?|grant|revoke|lead|member|share|admin|chmod|chown|"
     r"permisos?|acceso|administrador)\b|권한|관리자", "请确认权限变更。"),
)


def reason(name, args):
    text = " ".join(str(x) for x in (name, args.get("title", ""), args.get("prompt", "")))
    text = unicodedata.normalize("NFKC", text).casefold().replace("_", " ")
    return next((message for pattern, message in REVIEW if re.search(pattern, text)), None)


def guard(name, args):
    if (name == "send_ticket" or name == "resolve_merge_request" and args.get("state") == "void"
            or name in ("submit_task", "append_task") and reason(name, args)):
        raise brief.error(403, "CONTROLLER_SCOPE")
    if name == "submit_task":
        if (args.get("continue_from") or args.get("adapter") not in (None, "claude_code", "codex", "gemini")
                or args.get("task_type") not in (None, "coding", "other")):
            raise brief.error(403, "CONTROLLER_SCOPE")


def defer(s, user, seat, member, name, args):
    """Run after rollback of a refused action, still inside the same writer transaction."""
    project = seat["project"]
    item = reason(name, args) or "请确认超出主控权限的操作。"
    message = i18n.tr(s.mail_language(user["email"]), item)
    info = brief.load(s, project)
    if message in info["awaiting_user"].splitlines():
        return
    value = "\n".join(filter(None, (info["awaiting_user"], message)))
    try:
        brief.update(s, user, project, member, s.now(), info["version"], {"awaiting_user": value})
    except HTTPException:
        # A full brief must not lose an earlier request or turn the refusal into a successful action.
        ticket = s.receipts.system_ticket(s.db, s.now(), project, member["member_id"],
                                          "等负责人处理", message, "site-reminder")
        s.personal_inbox.address(s.get_task(ticket), system=True, push=True)
