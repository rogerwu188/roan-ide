"""an earlier change 资源等级 v5: which orders are heavy (deterministic rules, no model).

维护者 2026-12-19: an explicit resource_class wins; otherwise every order is light, and only an order whose body
(the caller's prompt, never the title) explicitly asks to DO one of five things is heavy:

  full_test   run the full / whole test suite        跑全量测试, 执行全部用例, 全量回归跑一遍, run the full test suite
  build       run a build                             执行构建, 完整构建, 构建安装包 / 镜像, npm run build, docker build
  box_package package a 盒子包                        打盒子包, 盒子包打包, 生成盒子包, build the box package
  video       generate a video                        生成 / 渲染 / 合成 / 剪辑 视频, 出片, 视频生成, render a video
  full_clone  clone a whole repository                完整克隆, 克隆整个仓库, git clone --mirror, --unshallow, full clone

Everything else is light, whatever words it uses: reading data back, review, status checks, explanations,
background, local unit tests, zipping files, screenshots, Playwright, releases ...

An action that matches does NOT count when, inside its clause:
1. it is negated before it (不 / 不要 / 禁止 / 别 / 勿 / 无需 / 没有 / 避免 / 跳过, don't / do not / no / never /
   without / avoid / skip ...; 不生成 / 不正式 are negations; not 不仅 / 不得不 / 不生效 / don't forget), or right after
   it (… 不需要, … not needed);
2. the part it sits in only explains, gives an example, or names what must keep working: it starts with
   解释 / 说明 / 介绍 / 如何 / 怎么 ..., explain / describe / how to ...; with 例如 / 比如 / 举例 / 譬如 / e.g. /
   for example / such as (also as a 「例如：」 lead-in); or with 保留 / 保持 / 兼容 / keep / preserve ... (unless
   重新 / 再次 / 执行 / 正式 stands right before the action);
2b. the part only reads, reviews or checks: it starts with 查询 / 查看 / 看一下 / 核对 / 确认 / 检查 / 复审 / 审阅 /
   回读 / 只读 / 排查 ..., check / verify / review / inspect / look at / read / query ... (unless an execution word
   or "and" / "then" stands right before the action: "read the docs and build the project"); or the action is
   only asked about: 是否 / 要不要 / 需不需要 / 能否 / whether ... before it;
3. it is past background: a past-time word right before it (上次 / 上一次 / 此前 / 先前 / 历次 / 曾经 / 当时 ...);
4. it is used as a noun or judged rather than asked for: followed by 的脚本 / 配置 / 结果 / 状态 / 失败 / 报错 /
   日志 / 页面 / 太慢 / 耗时 / 是否完成 / 方案 / 设计 / 计划 ..., "… page / button / script / config / results / status /
   failed / logs / plan / design / is finished";
5. it is inside quotation marks (「」『』“”"" ‘’): copy text, not an action.

Clauses are split at sentence punctuation, commas, colons and 但 / 但是 / 然后 / 并且 / 同时 / but / then / however /
instead; inside a clause the scope of rules 1-2 ends at 只 / 仅 / 并 / 再 / ...后 / only / just, so
「禁止发布，但要跑全量测试」, 「不改代码只跑全量测试」 and 「先查构建状态，再构建镜像」 are heavy. A comma clause that only continues a list
(或 / 及 / 以及 / 和 / 与 / or / nor) keeps the negation of the clause before it.

Every pattern is a fixed alternation with bounded repeats and look-arounds; the work is linear in the text length.
"""
import re
from functools import lru_cache
from typing import Optional

CATEGORIES = ("full_test", "build", "box_package", "video", "full_clone")

# intent words that, right before an object, make it an action (跑全量测试, 请完整构建, 需要完整克隆)
_DO_ZH = r"(?:重跑|再跑|跑|运行|执行|进行|完成|触发|启动|开始|发起|安排|重新|请|需要|要|必须|务必|做)"
_FILL_ZH = r"(?:[一遍下次个套份轮的\s]|一遍|一下|一次|一轮){0,4}"
_ACTIONS = {
    "full_test": [
        # a bare command: 「全量测试」 / 「全量测试项目」 / 「全量测试一下」 as the whole instruction of its part
        r"^\s*(?:请|麻烦|帮我|帮忙|需要|要)?\s*(?:全量测试|全量回归)\s*(?:一下|一遍|一次)?\s*"
        r"(?:(?:这个|整个|该|本|当前)?\s*(?:项目|工程|前端|后端|应用|仓库|代码库|客户端|服务端|app))?\s*$",
        _DO_ZH + _FILL_ZH + r"(?:全量|全部|完整|整套|所有|全库|全仓|全套|整个项目的?)的?\s*(?:测试套件|测试集|测试|单测|用例|回归|tests?)",
        r"(?:重跑|再跑|跑|运行|执行)" + _FILL_ZH + r"(?:全库|全量)(?=\s*(?:$|[，,。；;）)]|一遍|一下|一次|回归|测试|用例))",
        r"(?:全量|全部|完整|整套|全库|全套)\s*(?:测试|回归|用例)\s*(?:跑|运行|执行|过)\s*(?:一遍|一下|一次)?",
        r"\b(?:run|rerun|re-run|execute|kick\s+off|trigger)\s+(?:the\s+|a\s+)?(?:full|entire|whole|complete)\s+"
        r"(?:test\s+suite|tests?|suite|regression|test\s+run)\b",
        r"\brun\s+all\s+(?:the\s+|of\s+the\s+)?tests\b",
    ],
    "build": [
        # 构建 + an explicit project object: 构建项目 / 构建这个项目 / 构建前端 / 构建后端 (not 构建索引)
        r"(?:构建|编译)\s*(?:一下|一次|一遍)?\s*(?:这个|整个|该|本|当前)?\s*(?:项目|工程|前端|后端|应用|仓库|代码库|客户端|服务端|app)",
        _DO_ZH + _FILL_ZH + r"(?:完整|全量|整体|整包|生产|正式|发布版?|release|clean)?的?\s*(?:构建|编译)",
        r"(?:完整|全量|整包|生产|正式)(?:构建|编译)",
        r"(?:构建|编译)出?\s*(?:安装包|镜像|docker\s*镜像|整个项目|发布包|生产包|dmg|apk|ipa|exe|客户端)",
        r"\b(?:npm|pnpm|yarn)\s+(?:run\s+)?build\b|\bdocker\s+(?:compose\s+)?build\b|\bxcodebuild\b|\belectron-builder\b"
        r"|\b(?:cargo|go|vite|next|gradlew?|\./gradlew)\s+build\b|\bmvn\s+(?:clean\s+)?(?:package|install)\b"
        r"|\bmake\s+(?:build|all|release|dist)\b",
        r"\b(?:run|do|perform|trigger|kick\s+off|start)\s+(?:a\s+|the\s+)?(?:full\s+|clean\s+|production\s+|release\s+)?build\b",
        r"\b(?:re)?build\s+(?:the\s+|a\s+|this\s+|our\s+|whole\s+|entire\s+)*(?:docker\s+image|image|installer|apk|ipa|dmg"
        r"|release|production\s+bundle|binaries|binary|project|app|application|repo|repository|code\s*base|frontend"
        r"|backend|site|solution|workspace)\b",
    ],
    "box_package": [
        r"(?:重新打|重打|打包|打|生成|制作|构建|出|做)\s*(?:一个|一版|新的?)?\s*盒子包",
        r"盒子包\s*(?:打包|生成|制作|构建|重新打)",
        r"打包\s*盒子(?:固件|镜像)?",
        r"\b(?:build|package|create|make|generate)\s+(?:a\s+|the\s+|new\s+)*box\s+packages?\b",
        r"\bbox\s+package\s+(?:build|packaging)\b",
    ],
    "video": [
        r"(?:生成|渲染|合成|制作|剪辑|导出|产出|拍)\s*"
        r"(?:[0-9a-z\s]|一|个|段|条|部|支|几|新|的|高清|竖屏|横屏|宣传|产品|演示|介绍|教学|短|长|分钟|秒|完整|最终){0,8}"
        r"(?:视频|成片|短片|影片|动画片?|mp4)",
        r"(?:视频|成片)\s*(?:生成|渲染|合成|制作|剪辑|导出)",
        r"出片(?![段头尾])",
        r"\b(?:generate|render|produce|create|export|compose|edit)\s+(?:a\s+|an\s+|the\s+)?"
        r"(?:(?!(?:for|about|of|on|to|with)\b)[\w-]+\s+){0,3}?"
        r"(?:videos?|movies?|animations?|mp4s?)\b",
        r"\bvideo\s+(?:generation|rendering)\b",
    ],
    "full_clone": [
        r"(?:完整|全量|全部|整个|完全)地?\s*(?:克隆|clone)",
        r"(?:克隆|clone)\s*(?:完整|全部|整个|所有)的?\s*(?:仓库|代码库|历史|repo|分支)",
        r"(?:克隆|clone)\s*(?:全部)?历史",
        r"\bgit\s+clone\s+--mirror\b|--unshallow\b|\bfull\s+clone\b",
        r"\bclone\s+(?:the\s+)?(?:entire|full|whole|complete)\s+(?:repo|repository|history|monorepo)\b",
    ],
}
_ACTION_HINT_RE = re.compile(r"测试|回归|用例|构建|编译|盒子|视频|成片|短片|影片|动画|mp4|出片|克隆|clone|unshallow|build|test"
                             r"|suite|regression|box|video|movie|animation|mp4|mvn|make")
_ACTION_RE = re.compile("|".join(f"(?P<{cat}{i}>{p})" for cat, ps in _ACTIONS.items() for i, p in enumerate(ps)))

# --- quotations (rule 5): bounded, no nesting
_QUOTE_RE = re.compile(r"「[^」\n]{0,200}」|『[^』\n]{0,200}』|“[^”\n]{0,200}”|‘[^’\n]{0,200}’|\"[^\"\n]{0,200}\"")
_SPACES_RE = re.compile(r"[ \t　]{2,}")   # runs of spaces read as one (newlines still end sentences)
_ABBR_RE = re.compile(r"\be\.g\.|\bi\.e\.")     # keep "e.g." from ending a sentence

# --- sentences and clauses
_SENTENCE_RE = re.compile(r"[。！？!?；;\n]+|\.(?=\s|$)")
_CLAUSE_RE = re.compile(r"[，,：:]+|但是|(?<!不)但|然后|并且|而且|而是|同时|接着|随后|不过"
                        r"|\b(?:but|then|however|instead|afterwards|after that)\b")
_CONTINUE_RE = re.compile(r"\s*(?:或者|或|以及|及|和|与|\bor\b|\bnor\b|\band\s+no\b)")
# inside a clause: where a negation's or an explanation's scope stops
_SCOPE_RE = re.compile(r"只|仅|(?<![合])并(?![行列]|发(?![布版]))|(?<![不别勿要])再(?!次)|(?<!然)后(?![端台续面缀者果来])"
                       r"|改为|\b(?:only|just|and then|rather|also)\b")

# --- rule 1: negation
_NEG_RE = re.compile(
    r"(?<!不得)(?<!不能)不(?![仅只但光过断同错少久管论然足够行对好清了确一稳显太]|正(?!式)|生(?!成|产)|得不|能不)"
    r"|禁止|严禁|切勿|勿|无需|无须|没有|没(?!问题|关系)|避免|跳过|免去"
    r"|(?<![区分类级识特告个性差派辨鉴离送道])别(?![的人处])"
    r"|\b(?:no|not|never|without|avoid|avoiding|skip|skipping|nor|cannot|w/o)\b"
    r"|\b(?:don|doesn|didn|won|can|mustn|shouldn|isn|aren|wasn|needn)['’]?t\b"
    r"|\b(?:do|does|must|should|need|will|may)\s+not\b")
_NOT_NEG_RE = re.compile(r"(?:不要|不能|不可|不|别|勿)忘|\s*(?:only|just|forget|miss|hesitate)\b")
_NEG_AFTER_RE = re.compile(r"\s*(?:(?:is|are)\s+)?(?:not\s+(?:needed|required|necessary|wanted)|unnecessary"
                           r"|不需要|不用|不必|无需|免了)")

# --- rule 2: explanation, example, keep-working
_LEAD_ZH = r"\s*(?:(?:请|麻烦|帮我|帮忙|只需|仅需|只要|简要|简单|简短|先|书面|口头|需要|要|你|务必|必须|注意|仍然?|还要|也要|继续)\s*)*"
_LEAD_EN = r"\s*(?:(?:please|just|only|briefly|simply|also|must|still)\s+)*"
_EXPLAIN_RE = re.compile(
    _LEAD_ZH + r"(?:解释|说明|介绍|讲解|讲讲|讲一下|描述|阐述|解答|回答|答复|告诉|如何|怎么|怎样|为什么|是否)"
    r"|" + _LEAD_EN + r"(?:explain|describe|clarify|answer|tell me|document|summari[sz]e|outline"
    r"|how\s+(?:to|do|does|can|should|would)|why|what)\b")
_EXAMPLE_RE = re.compile(r"例如|比如|举例|举个例子|譬如|示例|\beg\b|\bfor\s+(?:example|instance)\b|\bsuch\s+as\b")
_EXAMPLE_ONLY_RE = re.compile(r"\s*(?:例如|比如|举例|举个例子|譬如|示例|\beg\b|for\s+(?:example|instance))\s*$")
_KEEP_RE = re.compile(
    _LEAD_ZH + r"(?:保留|保持|维持|沿用|兼容|不破坏|不影响|继续支持|照旧支持)"
    r"|" + _LEAD_EN + r"(?:keep|preserve|retain|maintain|stay\s+compatible|remain\s+compatible)\b")
# ... or only reads, reviews or checks: the part starts with 查询 / 查看 / 看一下 / 核对 / 确认 / 复审 / 审阅 /
# 回读 / 只读 ..., check / verify / review / inspect / look at / read / query ... (an execution word or "and" right
# before the action still makes it a request: 核对后重新构建 is split at 后 anyway, "read the docs and build it")
_CHECK_RE = re.compile(
    _LEAD_ZH + r"(?:查询|查一下|查下|查看|查|看看|看一下|看下|看|核对|核实|确认|检查|复审|复核|审查|审核|评审|审阅|阅读|读取"
    r"|回读|只读|读|了解|调研|研究|分析|排查|诊断|追踪|跟踪)"
    r"|" + _LEAD_EN + r"(?:check|verify|confirm|review|inspect|look\s+(?:at|into)|read|query|see\s+(?:if|whether)"
    r"|find\s+out|investigate|audit|analy[sz]e|monitor|track)\b")
_AND_RE = re.compile(r"\b(?:and|then)\s+$")
# ... or is asked about, not asked for: 是否 / 要不要 / 需不需要 / 能否 / whether ... before it
_ASK_RE = re.compile(r"是否|要不要|需不需要|用不用|能否|可否|有没有|\bwhether\b|\bif\s+(?:we|it|you|they)\s+(?:need|should|must)\b")
_EXEC_RE = re.compile(r"(?:重新|再次|执行|进行|立即|马上|直接|正式|开始)\s*$|\b(?:run|redo|re-run|rerun|perform|execute)\s+$")

# --- rule 3: past background
_PAST_RE = re.compile(r"(?:上次|上一次|上回|前次|前几次|此前|先前|早先|历次|曾经?|当时|那次|最近一次)[的那一次\s]{0,3}$")

# --- rule 4: a noun or a judgement, not a request
_NOUN_AFTER_RE = re.compile(
    # 「生成视频的产品介绍文案」 / 「构建项目的说明」: X的 + a text / settings noun, the thing asked for is that text
    r"\s*的[^，,。；;：:！？!?\n]{0,8}?(?:文案|脚本|文稿|稿子?|标题|描述|说明|简介|大纲|提示词|prompt|字幕|旁白|台词"
    r"|设置页?|页面|配置|文档|方案|计划|需求|清单|模板|规范|接口|按钮|入口|状态|进度|结果|日志)"
    r"|\s*的?\s*(?:脚本|配置|文档|代码|逻辑|流程|说明|页面|按钮|接口|模块|功能|文案|参数|设置|规则|日志|记录|结果|报告"
    r"|状态|进度|失败|报错|错误|问题|时间|速度|耗时|太慢|很慢|太久|太大|会|比较|过于|占用|成本|开销|入口|选项|任务单?"
    r"|是否|有没有|完成了?[吗没]|成功了?[吗没]|好了[吗没]|结束了?[吗没]|方案|设计|计划|思路|草案|评审|进展|情况)"
    r"|\s*(?:page|button|script|config|configuration|docs?|results?|report|status|progress|fail(?:s|ed|ure)?|errors?"
    r"|logs?|player|thumbnails?|component|settings?|options?|times?|is\s+(?:too\s+)?slow|takes?|plans?|designs?"
    r"|proposals?|drafts?|(?:is|has|was)\s+(?:finished|done|complete|completed|ready|running))\b")


def _strip(text: str) -> str:
    text = _SPACES_RE.sub(" ", text.lower())
    return _QUOTE_RE.sub(" ", _ABBR_RE.sub(lambda m: m.group(0).replace(".", "") + " ", text))


def _first_negation(text: str) -> int:
    """Where the first real negation in the text ends (-1: none)."""
    for m in _NEG_RE.finditer(text):
        if not _NOT_NEG_RE.match(text, m.start()) and not _NOT_NEG_RE.match(text, m.end()):
            return m.end()
    return -1


def _clauses(text: str):
    """Yield (clause, carried) for one text; carried: the clause inherits a negation (a list going on after a
    comma) or is the body of an example lead-in (「例如：…」)."""
    for sentence in _SENTENCE_RE.split(text):
        cuts = [(m.start(), m.end(), m.group(0)) for m in _CLAUSE_RE.finditer(sentence)]
        start, prev_neg, prev_example, punct = 0, False, False, False
        for pos, end, sep in cuts + [(len(sentence), len(sentence), "")]:
            clause = sentence[start:pos]
            carried = (punct and prev_neg and bool(_CONTINUE_RE.match(clause))) or prev_example
            yield clause, carried
            prev_neg = carried or _first_negation(clause) >= 0
            prev_example = bool(sep) and sep[0] in "：:" and bool(_EXAMPLE_ONLY_RE.match(clause))
            punct = bool(sep) and sep[0] in "，,：:"
            start = end


def _scan(text: str) -> list[tuple[str, bool]]:
    """(category, counts) for every action in the text; counts=False when one of rules 1-5 applies."""
    out = []
    for clause, carried in _clauses(_strip(text)):
        # cheap skip for clauses with none of the five actions' words (the bare 「全量测试」 command is anchored
        # to the start of a part, so the part split below must still run when the words are there)
        if not _ACTION_HINT_RE.search(clause):
            continue
        points = [0] + [m.end() for m in _SCOPE_RE.finditer(clause)] + [len(clause)]
        for i in range(len(points) - 1):
            seg = clause[points[i]:points[i + 1]]
            explain = bool(_EXPLAIN_RE.match(seg))
            keep = bool(_KEEP_RE.match(seg))
            check = bool(_CHECK_RE.match(seg))
            ask = _ASK_RE.search(seg)
            neg_end = _first_negation(seg)
            example = _EXAMPLE_RE.search(seg)
            for m in _ACTION_RE.finditer(seg):
                cat = m.lastgroup.rstrip("0123456789")
                before, after = seg[max(0, m.start() - 40):m.start()], seg[m.end():m.end() + 40]
                skip = ((carried and i == 0) or explain or (keep and not _EXEC_RE.search(before))
                        or (check and not _EXEC_RE.search(before) and not _AND_RE.search(before))
                        or bool(ask and ask.start() < m.start())
                        or 0 <= neg_end <= m.start() or bool(example and example.start() < m.start())
                        or bool(_NEG_AFTER_RE.match(after)) or bool(_PAST_RE.search(before))
                        or bool(_NOUN_AFTER_RE.match(after)))
                out.append((cat, not skip))
    return out


def heavy_terms(title: Optional[str], prompt: Optional[str]) -> list[str]:
    """The heavy categories the body actually asks for, in order (empty: light). The title is never read:
    a title alone cannot make an order heavy."""
    return list(_terms(prompt or ""))


@lru_cache(maxsize=512)
def _terms(prompt: str) -> tuple:
    return tuple(cat for cat, counts in _scan(prompt) if counts)


def is_heavy(title: Optional[str], prompt: Optional[str]) -> bool:
    return bool(heavy_terms(title, prompt))
