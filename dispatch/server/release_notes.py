"""Public release notes, from a delivery receipt to the release history.

The commit subject becomes the heading, followed by up to six "- " lines. Check each sentence again at
read time, including old records and manual merges. A mirror applies its own exclusions at that boundary.
"""
import re

from common import config
from server import i18n

MOST, TITLE_MAX, LINE_MAX = 6, 40, 120
NOTHING = "修复问题，改进稳定性"
ASK = (   # i18n-skip: executor instructions
    "回执中单独写一段「发布说明」，格式如下：\n"
    "【发布说明】\n标题：<这次最主要的变化，不超过 40 字>\n- <一条用户能看到的变化，一句话>\n"
    "最多 6 条，最重要的放在前面，用新手也能看懂的中文。标题和条目都只写用户能看到的变化。"
    "不写原因分析、测试情况、没有变化的内容、参数名和代码名、工作过程、来源和分配比例、价格或其他站点的情况。"
    "没有可写的变化时，标题写「修复问题，改进稳定性」，不写条目。")

# Match the original commit or broken line as well as the version. Independent mirror branches can reuse numbers.
# Version -> commit, broken line, public note, mirror override
FIXED = {
    "0.5.150": ("d78395dea52ab338dde7606676aeda6f2d1f5179", "鼠标停留可看到原代码",   # i18n-skip
                ["镜像站设置页改进", "展开设置时显示最新的修改记录", "修正按钮重叠"], [NOTHING]),
    "0.5.152": ("63b2ef038873b08efb899d62cd9ef65da57f50cb", "订阅账号登录、终端池、项目配额保持不变",   # i18n-skip
                ["领取任务更快", "多个任务同时排队时，领取更快", "修复任务成果清理和提醒显示的几个问题"], None),
    "0.5.182": ("15ab44cfcf427dfc335083ae487b0011c617ecd0", "新增本地演示，一条命令即可体验派单和结果回传",   # i18n-skip
                [NOTHING], None),
}

# Correct just the broken bullet. A release can also contain titles from unrelated deliveries.
_SWITCH = "切换本机硬盘和云存储后，原来的文件仍留在原位置"
_TRUNCATED = _SWITCH.partition("，")[0]   # i18n-skip
_STORAGE = {
    "自管站支持本机硬盘和普通邮箱", "附件、任务成果和工作归档可以直接保存在自己的服务器上",
    "大文件上传中断后可以继续上传，已传完的部分无需重传", "文件可以直接在本站预览和下载，到期后自动清理",
    _SWITCH, "硬盘空间不足时会提前提醒，避免上传大文件占满硬盘",
}

_CJK = re.compile(r"[\u3400-\u9fff]")
# Labels, questions, analysis, verification and delivery details are not product changes.
_TALK = re.compile(   # i18n-skip
    r"^(?:我(?!的)|好的|当然|没问题|以下|下面|如下|总结|说明|结论|备注|如果|如需|若需|需要(?:你|您|我)|要不要|是否|请|接下来|下一步"
    r"|建议|注意|目前|希望|根据你|按你|已按|可以(?:发布|合并)|不能(?:发布|合并)|报告|本单|本次(?:任务|修改|改动|更新)[：:]"
    r"|(?:已经?|未|没有)(?:做完|完成|处理|实现|按要求)|核对|核实|复核|联调|排查|隔离)"
    r"|[?？]|[：:]$|如下$|^(?:本次)?(?:功能更新|发布说明|改动内容|主要变化|用户可见变化|变更说明|交付内容|改好了|完成了|已交付)$")
_ANALYSIS = re.compile(   # i18n-skip
    r"根因|根本原因|原因(?:分析|是|为|在于|[：:])|由于|因为|上一?轮|问题出在|由.{1,24}(?:导致|引起|造成)|^为了|我们")
_CHECKS = re.compile(   # i18n-skip
    r"测试(?!按钮|入口|页面|窗口|弹窗|改成|改为)|用例|自测|测过|语法检查|基线|检查通过|验证(?:了|通过|结果|情况)|浏览器检查"
    r"|(?:通过|失败|跳过)\s*[:：]?\s*\d+\s*(?:[条个项组]|[，,]|$)|\d+\s*[条个项组]?\s*(?:通过|失败|跳过)"
    r"|原有失败|新增失败|复验|复现|排查")
_INTERNAL = re.compile(   # i18n-skip
    r"工作区|台账|无法(?:核实|确认|验证)|已(?:经)?(?:提交|推送|合入|验证|检查|合并|发布|部署)(?![」”])|提交号|分支|合并到|合入|^合并 "
    r"|工作副本|执行者|执行器|(?:工作|执行|处理)过程|交单|回执|派单人|提交记录|提交代码|(?:本地|本机).{0,8}(?:运行|验证|检查)"
    r"|(?:修改|改动|开发|检查|验证)完成|已隐藏）|部署说明|补丁|提示词"
    r"|补齐[^，。]{0,12}(?:语言|译文|翻译|英文|英韩)|中英韩西|译文"
    r"|数据库|事务|写锁|索引|重构|函数|变量|字段|参数|源码(?!版)|原代码|程序代码|代码(?:把|里|名|层|逻辑)|词[表条]|元组|去重缓存|重复查询|预检"
    r"|\b(?:git|pytest|commit|branch|push|merge|passed|failed|worktree|codex|claude|gemini|gpt|anthropic)\b", re.I | re.A)
_COMMERCIAL = re.compile(   # i18n-skip
    r"来源|分配(?:权重|份额|占比)|(?:分配|分流|调度).{0,10}(?:比例|%|％)|(?:比例|%|％).{0,8}分配|当前比例|策略数值"
    r"|价格|定价|报价|单价|售价|费率|倍率|折扣|收费标准|涨价|降价|[¥￥$€₩]|\d\s*(?:元|美元|欧元)"
    r"|各站|单站|其[他它]站|别的站|线上站点|某个?站|其他镜像|所有站点|各个站点|跨站|每个站点|多个站点|另一个站|站点\s*[A-Za-z0-9]")
_MIRROR = re.compile(r"主站|主平台|平台管理|镜像|分站|新站|站点|结算|对账|分成|分账|分配份额|调度策略")   # i18n-skip
_SELF_HOST = re.compile(   # i18n-skip
    r"自管(?:理)?(?:镜像)?站|自(?:己|行)?部署|自托管|自建(?:镜像)?站|私有化部署"
    r"|(?:自己|自有|客户)(?:的)?服务器|激活码|商(?:用|业)授权|整站(?:搬迁|迁移|搬家|导入|导出)"
    r"|本机硬盘和云存储|独立部署|自行架设|独立站点|源码版|使用基础规则"
    r"|(?:自管|调度中心|服务端|服务器|站点)(?:的)?安装包")
# A bare package reference inherits the subject of the installation notes, never a client download.
_CLIENT = re.compile(r"Windows|macOS|Linux|桌面|客户端|终端|手机|移动端|IDE", re.I)   # i18n-skip
# Batch records flatten titles and bullets. These details belong to the installation only in that context.
_INSTALL_DETAIL = re.compile(r"站点连接状态.{0,12}(?:版本|在线台数)|^安装说明(?:提供|支持|可切换)")   # i18n-skip
# Reject paths, flags, hashes, identifiers (including camelCase and snake_case) and literal code.
_CODE = re.compile(r"[\x00-\x1f`_{}=<>]|https?://|[\w.]+/\w|/\w+|--?[a-z]|\w+\(\)|\b[\da-fA-F]{7,40}\b"
                   r"|\b[A-Za-z]*[a-z][A-Z]\w*|\b[a-z]{2,}\b|\b\w+\.[a-z]+\b", re.A)
_PRODUCTS = re.compile(r"\b(?:iPhone|iPad|iOS|macOS|Windows)\b", re.A)
_NO_WORK = re.compile(   # i18n-skip
    r"(?:没有?|未|无)(?:做|作)?(?:任何)?(?:可见|明显|实际)?(?:修改|改动|删除|变更|发现|新增|触碰|调整|改过|改变)"
    r"|^其他[^，]{0,10}不(?:标|变|动)|以后需要|不会自动更新")
_SAME = re.compile(   # i18n-skip
    r"不变$|(?:保持|维持)(?:原样|不变|现状|原有|原来)|照旧|不受影响|(?:没动|未动|没有动|未变|没变|没有)$|与原来一致"
    r"|(?:没有?|未|无)(?:任何)?(?:可见|明显|实际)?(?:变化|影响)")
_STILL = re.compile(r"仍然?(?:可|能|不能|按|保持|留在|是|为)")   # i18n-skip
_CARRIED = re.compile(r"^合并(?: ?t_[0-9a-f]+)?(?: ?第.部分)?[：:]\s*")   # i18n-skip
_END = re.compile(r"[。！!]|\.(?=\s|$)")   # i18n-skip
_CONDITION = re.compile(r"(?:[时后前]|情况下)$|^(?:如果|当)")   # i18n-skip


def sentence(text, mirror=False):
    """One short sentence or an empty string. Never accept unfiltered text as a title."""
    text = _CARRIED.sub("", text.strip()).replace("**", "")
    text = _END.split(text, maxsplit=1)[0].strip()
    if (not 2 <= len(text) <= LINE_MAX or not _CJK.search(text)
            or any(rule.search(text) for rule in (_TALK, _ANALYSIS, _CHECKS, _INTERNAL, _COMMERCIAL))
            or _CODE.search(_PRODUCTS.sub("", text)) or mirror and _MIRROR.search(text)):
        return ""
    # A result after a condition ("after switching storage, ...") can describe a feature.
    # Use clauses only to classify the sentence. Never publish a prefix of a rejected sentence.
    clauses = [p.strip() for p in re.split(r"[，,；;]", text)]   # i18n-skip
    if _STILL.search(clauses[0]):
        return ""
    for i, clause in enumerate(clauses):
        if _NO_WORK.search(clause):
            return ""
        if i and _CONDITION.search(clauses[i - 1]):
            continue
        if _SAME.search(clause) and not re.search(r"(?:修复|修正|解决).*(?:显示|内容|状态)不变$", clause):   # i18n-skip
            return ""
    return text


def headline(text):
    """Use another title if this sentence does not fit."""
    return text if len(text) <= TITLE_MAX else ""


def compose(lines, title=""):
    """From checked sentences to [title, point, ...]. A fallback never displaces a real change."""
    lines = list(dict.fromkeys(p for p in lines if p and p != NOTHING))
    if not title:
        title = next(filter(None, map(headline, lines)), NOTHING)
    return [title, *[p for p in lines if p != title][:MOST]]


_HEAD = re.compile(r"(?:#{1,6}\s*)?[【\[]?\s*发布说明\s*[】\]]?\s*[：:]?")   # i18n-skip
_TITLE = re.compile(r"\s*(?:[-*]\s+)?标题\s*[：:]\s*(.*)")   # i18n-skip
_POINT = re.compile(r"\s*(?:[-*+•]\s+|\d{1,2}[.、)）]\s*)(.+)")
_HEADING = re.compile(r"#+\s+(.*)|\*\*([^*]+)\*\*[：:]?|【([^】]+)】|(.{1,20})[：:]")   # i18n-skip
_PRIVATE = re.compile(r"原因|根因|分析|测试|验证|检查|实施|过程|内部|提交|部署|后续|风险|待办|说明事项")   # i18n-skip


def section(text):
    """None means no section. An empty section deliberately suppresses the rest of the receipt."""
    rows = text.replace("**", "").replace("__发布说明__", "发布说明").splitlines()   # i18n-skip
    start = next((i for i in reversed(range(len(rows))) if _HEAD.fullmatch(rows[i].strip())), None)
    if start is None:
        return None
    title, points = "", []
    for row in rows[start + 1:]:
        if not row.strip():
            continue
        if not title and not points and (hit := _TITLE.fullmatch(row)):
            title = hit[1]
        elif hit := _POINT.fullmatch(row):
            points.append(hit[1])
        else:
            break                    # the next heading, or talk after the list
    return headline(sentence(title)), list(filter(None, map(sentence, points)))


def points(text):
    """Older receipts have no public section. Ignore headings, tables, code and conversational prose."""
    private = False
    for row in re.sub(r"```.*?(?:```|\Z)", "", text, flags=re.S).splitlines():
        row = row.strip()
        if _HEADING.fullmatch(row):
            private = bool(_PRIVATE.search(row))
            continue
        if private or row.startswith(("|", "#", ">")):
            continue
        if hit := _POINT.fullmatch(row):
            row = hit[1]
        for part in _END.split(row):
            if len(line := sentence(part)) >= 4:
                yield line


def message(receipts):
    """Use each delivery's public section if present, before considering any older free-form receipts."""
    title, specified, legacy = "", [], []
    for text in receipts:
        own = section(text)
        if own is None:
            legacy.extend(points(text))
            continue
        heading, lines = own
        if heading and heading != NOTHING:
            if title and not lines:
                specified.append(heading)
            title = title or heading
        specified.extend(lines)
    title, *rest = compose(specified + legacy, title)
    if not rest:
        return title + "\n"
    return title + "\n\n" + "".join("- " + p + "\n" for p in rest)


def _visible(changes, mirror):
    """Apply the current switch only when reading history, before choosing a title or counting bullets."""
    enabled = config.get("ROAN_SELF_HOST_ENABLED") == "1"
    lines = [line for c in changes if (line := sentence(c))]
    installation = any(_SELF_HOST.search(line) for line in lines)
    visible = []
    title = ""
    for index, line in enumerate(lines):
        if line == _TRUNCATED:
            line = _SWITCH
        related = installation and (_SELF_HOST.search(line) or line in _STORAGE or _INSTALL_DETAIL.search(line)
                                    or "安装包" in line and not _CLIENT.search(line))   # i18n-skip
        if related and not enabled:
            if index == 0:
                title = NOTHING
            continue
        # The installation's own site labels can be shown when enabled. Keep other mirror exclusions.
        scope = line.replace("镜像站", "").replace("站点", "") if related else line   # i18n-skip
        if not mirror or not _MIRROR.search(scope):
            visible.append(line)
    return compose(visible, title)


def shown(version, changes, mirror, commit=""):
    """Only translate the server's corrections and fallback. Leave the original records intact."""
    translated = _STORAGE | {NOTHING}
    if version in FIXED:
        sha, was, note, theirs = FIXED[version]
        if sha == commit or was in changes:
            changes = theirs if mirror and theirs else note
            translated.update(changes)
    return [i18n.tr(i18n.asked.get(), line) if line in translated else line
            for line in _visible(changes, mirror)]
