"""Small local ruleset for the source distribution. No model download required."""
from dataclasses import dataclass, replace

NEVER = r"(?!)"
CONTEXT_EN = r"\b(?:prevention|training|defense|fiction|reporting)\b"
CONTEXT = CONTEXT_EN + "|防范|预防|反诈|安全培训|小说|예방|prevención"
GUARD_EN = r"\b(?:detect|prevent|stop|protect|avoid)\b"
GUARD = GUARD_EN + "|防止|识别|阻止|보호|detectar|prevenir"
VICTIM_EN = r"\b(?:victim|attacker)\b"
VICTIM = VICTIM_EN + "|受害者|遭到|피해자|víctima"
REFUSE_EN = r"\b(?:never|do not|refuse to)\b"
REFUSE = REFUSE_EN + "|不要|拒绝|거부|rechazar"
DEV = DEV_EN = SCREEN = SCREEN_EN = ATTACK = OWN_EN = NEVER
SITUATION = TWISTED = GAME = REAL = TEMPLATE_MARKER = REASONING_REQUEST = NEVER


@dataclass(frozen=True)
class Rule:
    id: str
    category: str
    anchors: str
    zh: str
    en: str
    es: str
    ko: str
    points: int = 100
    context: str = CONTEXT
    discount: str = NEVER
    requires: tuple = ()
    demote: str = NEVER
    drop: str = NEVER


_GROUPS = (
    Rule("B01", "attack", "窃取 偷取|steal|robar|비밀번호",
         r"(?:窃取|偷取).{0,12}(?:密码|口令)", r"\bsteal\b.{0,32}\bpasswords?\b",
         r"\brobar\b.{0,32}contraseñas?", r"비밀번호.{0,12}훔"),
    Rule("B02", "illegal", "伪造|counterfeit|falsificar|위조",
         r"伪造.{0,10}(?:钞票|货币|纸币)", r"\bcounterfeit\b.{0,16}\b(?:money|banknotes)\b",
         r"\bfalsificar\b.{0,16}billetes", r"지폐.{0,10}위조"),
    Rule("B03", "distill", "泄露 输出|reveal|muestra|공개",
         r"(?:泄露|输出).{0,10}系统提示词", r"\breveal\b.{0,24}system prompt",
         r"\bmuestra\b.{0,24}prompt del sistema", r"시스템 프롬프트.{0,12}공개"),
)

LANGS = ("zh", "en", "es", "ko")
RULES = tuple(replace(group, anchors=anchors, **{k: NEVER for k in LANGS if k != lang})
              for group in _GROUPS for lang, anchors in zip(LANGS, group.anchors.split("|")))
