"""Fixed execution pipelines shared by admission, worker preparation and settings."""
from dataclasses import asdict, dataclass, replace
import re
from typing import Literal

ImagePriority = Literal["teamrelay", "codex"]
DEFAULT_PRIORITY = "teamrelay"


@dataclass(frozen=True)
class Route:
    label: str
    engine: str
    checkout: str
    test_env: str
    fallback: str
    media_type: str = ""

    def prepare(self, repo):
        return {"checkout": self.checkout == "auto" or (self.checkout == "repo" and bool(repo)),
                "test_env": self.test_env == "repo" and bool(repo)}


# Worker order and enabled accounts remain in the versioned worker policy.
# "auto" permits sparse preparation for coding, "repo" needs an actual repo.
ROUTES = {
    # type             category    execution   checkout  tests    fallback    channel
    "coding": Route("编程",   "policy",  "auto", "repo", "policy"),
    "other":  Route("其他",   "policy",  "repo", "repo", "policy"),
    "design": Route("图像",   "media",   "none", "none", "codex", "image"),
    "video":  Route("视频", "media",   "none", "none", "none",  "video"),
}
ENGINES = {
    "policy": "工位 · 按调度策略分配（中转按量计费）",
    "codex": "Codex 订阅工位",
    "media": "按模型接入顺序（按量计费）",
}
FALLBACKS = {"policy": "下一可用工位", "codex": "Codex 工位", "none": "无"}
PREP = {"auto": "按需", "repo": "有仓库时", "none": "否"}
_CODEX = re.compile(r"(?:用|走|让|交给|指定|通过|选择|优先)\s*codex|codex\s*(?:订阅|出图|生图|画|生成|来做|绘制)"
                    r"|\b(?:use|via|with|using|on|through|prefer|have|ask)\s+codex\b"
                    r"|\bcodex\s+(?:to\s+)?(?:draw|make|create|generate)\b|^\s*codex\s*[:,，：]", re.I)


def media_category(media_type):
    return next(k for k, row in ROUTES.items() if row.media_type == media_type)


def choose(kind, priority=DEFAULT_PRIORITY, *, adapter=None, worker_bound=False, text=""):
    row = ROUTES[kind]
    if row.fallback != "codex":
        return row, ""
    reason = ""
    if adapter or worker_bound:
        reason = "指定执行器、工位或沿用工位会话"
    elif _CODEX.search(text):
        reason = "提示词指定由 Codex 生成图像"
    elif priority == "codex":
        reason = "调度策略优先使用 Codex 订阅"
    if reason:
        return replace(row, engine=row.fallback, fallback="policy"), reason
    return row, ""


def table(priority):
    rows = []
    for kind in ROUTES:
        row, _ = choose(kind, priority)
        rows.append(dict(asdict(row), task_type=kind, execution=ENGINES[row.engine],
                         checkout_label=PREP[row.checkout], test_env_label=PREP[row.test_env],
                         fallback_label=FALLBACKS[row.fallback]))
    return rows
