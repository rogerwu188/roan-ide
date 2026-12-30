"""Local, ordered bilingual task classification. No I/O or model calls.

The tables below are compiled once. Ambiguous or very long requests cannot open
a paid route. Explicit type, repository and push are checked by dispatch_policy.
"""
import re
from typing import Callable, Optional, Union

SHORT_CHARS = 200
MAX_AUTO_CHARS = 1024
MAX_MEDIA_CHARS = 512


def _en(words: str) -> str:
    return r"(?<![a-z0-9_])(?=[a-z])(?:" + words + r")(?![a-z0-9_])"


_GAP = r"[^，。；！？,;!?\n]"
# a word after a picture noun that makes it a feature or a program rather than a picture
_NOT_PICTURE = (r"(?!\s*(?:的)?\s*(?:生成器|选择器|编辑器|查看器|组件|控件|功能|页面?(?!面)|列表|管理|系统|模块|工具|网站|小程序|插件|脚本|程序"
                r"|服务|按钮|字段|类型|任务|单子?(?!张)|上传|下载|预览|库|编辑|generator|picker|component|page|editor|upload|tool|feature|load|size|cache|button|api|plugin|style|caption))")
_NOUN = (r"(?:效果图|设计图|设计稿|改版图|视觉稿|界面图|示意图|线框图|原型图|宣传图|产品图|主视觉|海报|封面图?|插画|插图|配图|头图|头像|壁纸"
         r"|渲染图|宣传画|商品图|海报图|背景图|贴纸|表情包|横幅|展板|图标|图片|照片|logo|icon|banner|poster|mockup)")
_NOUN_EN = (r"(?:posters?|video covers?|mock-?ups?|logos?|icons?|banners?|images?|pictures?|illustrations?|wireframes?|thumbnails?"
            r"|photos?|portraits?|artwork|wallpapers?|visuals?|covers?\s+(?:image|art)|renderings?|stickers?)")
_DRAW = r"(?<![计规策动漫油刻])画(?![面质布像册廊框])"
_OUT = r"(?<![退输导支突推给提指])出(?![现错口来入])"
_COME = r"(?<![原后出过起本进下上])来(?![自源])"
_MAKE = r"(?:制作|生成|设计|绘制|生(?=一?张)|" + _DRAW + r"|(?<![当叫看])做|" + _OUT + "|" + _COME + r"|搞|弄|(?<![调完])整(?![个体理])|想要|我要|需要|要一?[张个幅版款套]|给我|帮我p|(?<![a-z])p(?![a-z]))"
_MAKE_EN = r"(?:make|create|design|draw|generate|produce|paint|sketch|render|redesign|edit|retouch|update|improve|give\s+me|need|want)"
_CHANGE = (r"(?:编辑|修一?下|修改|改版|改成|改一|改下|改改|改得|改进|改|更新|优化|美化|重新设计|重设计|重做|重画|润色|调整|升级|换|p一下|p掉|修图|精修|去掉|抠)")
_CHANGE_EN = _en(r"update|redesign|improve|polish|beautify|optimi[sz]e|refresh|revamp|restyle|retouch|refine|edit|modify|change|enhance"
                 r"|modernize|modernise|clean\s+up")
_THIS = (r"(?<![按照据考对着])(?:(?:这|该|此|附件里?的?|上面|下面|图中)(?:一)?(?:张|个|幅|份|版|套)?(?:的)?(?:图片|图(?![书表谱层标])|画面|界面|截图|设计稿|设计图|海报|照片)"
         r"|截图" + _NOT_PICTURE + r")")
_THIS_EN = _en(r"(?:(?:this|attached)\s+(?:screen|ui|design|visual|layout|interface)"
               r"|(?:this|attached|the|that)\s+(?:screen\s?shot|image|picture|mock-?up|photo))")

CODE = (
    ("media_software", r"禁用|新增|修复播放|选项|开关|接到|支持|(?:加上?|添加|增加)(?:一个|个)?(?:生图|出图|图生视频|文生视频|生成图片|生成视频)"
                       r"|(?:生图|出图|视频|图片).{0,8}(?:能力|网站|网页|业务|页面|应用|调用|服务端|表单|配置|app\b)|轮播|上传器|下载器|播放器|入口|菜单|图像识别|图片识别"
                       r"|(?:生图|出图|视频|海报|图标|图片)(?:生成)?的?(?:网页|网站|平台|管理|系统|页面|软件|应用|模块|服务端|代码|算法|模型|控件)"
                       r"|(?:做|搭建|写).{0,16}(?:网页|软件|工具)(?!的?(?:效果图|设计图|主视觉))"),
    ("media_software_en", _en(r"navbar|toolbar|menu|route|service|platform|plugin|extension|library|tool|framework|generation (?:screen|page|tab|job|app|system|form|flow|setting|option|request|logic|toggle|dialog|service)|classification"
                              r"|classifier|recognition|detection|picker|uploader|handler|viewer|functionality|capability|automation|integration"
                              r"|(?:image|video|logo) (?:website|webpage|interface|settings|app|processing)|package|configuration|embed|iterator|codec|speed up"
                              r"|enable|disable|optimi[sz]e performance|add support|add an? .{0,18} option")),
    ("feature", r"功能|播放器|生成器|选择器|按钮|图床|插件|前端|加个?支持|构建|修补|修理|修正|优化性能|改网页"
                r"|渲染器|预览器|视频播放|生图页面|小程序|代码审查|写.{0,10}(?:应用|程序|网页|工具|网站)|(?:做|搭建|开发).{0,10}(?:网站|应用|工具|系统)"),
    ("feature_en", _en(r"fix|debug|patch|build|support|integrate|integration|feature|button|player|playback|plugin|generator|editor|carousel|dashboard|logo upload|stylesheet|css|regex|package|extension|embed|pagination|gallery"
                       r"|add (?:a )?(?:new )?feature|workflow|pipeline|script|upload|downloader|cli|sdk|library|unit tests?|lint|ci|push|ship|migration|module|widget")),

    ("code", r"代码|源码|程序(?!员)|脚本|函数|变量|编程|编码|重构|代码库"),
    ("page_file", r"页面文件|网页文件|模板文件|组件|前端工程|样式表|真实页面"),
    ("repo", r"仓库|分支|提交|合并|主干|推送|拉取请求"),
    ("interface", r"接口|数据库|后端|服务端|服务器|联调"),
    ("test", r"测试|单测|用例|跑通|回归"),
    ("ship", r"(?:发布|上线)(?!会|日|\s*(?:用)?的?\s*(?:宣传|海报|主视觉|封面|配图|banner))|部署|发版|灰度|回滚"),
    ("fault", r"修复(?!老照片)|修一?下(?!这?张?(?:照片|图片?))|修好|报错|错误|异常|崩溃|闪退|失败|故障|没反应|无反应|不显示|显示不|不出来|打不开|点不|不能点|不生效|失效|卡死|加载"
              r"|卡顿"),
    ("build_it", r"实现|开发|接入|对接|落地成|写成"),
    ("code_en", _en(r"code|coding|codebase|repo|repository|branch|commit|commits|merge|pull\s+request|pr|api|apis|endpoint|bug|bugs|test"
                    r"|tests|testing|deploy|deployment|release|publish|implement|refactor|function|component|components|backend|frontend"
                    r"|database|error|crash|broken|html|css|scss|less|js|jsx|ts|tsx|javascript|typescript|react|vue|svelte|tailwind"
                    r"|python|git|github|std-\d+")),
    ("file", r"(?<=[\w-])\.(?:html?|s?css|jsx?|tsx?|vue|py|go|java|swift|kt|php|rb|json|ya?ml|sh|sql|md)(?![a-z0-9])"),
)
READING = (
    # exact figures and labels: drawn by code at a station, not painted by a picture model
    ("diagram_zh", r"流程图|架构图|思维导图|脑图|曲线图|折线图|柱状图|饼图|统计图|甘特图|时序图|拓扑图|(?:视频|短片|图片|海报|出图|生图)的?流程"
                   r"|(?<![a-z])(?:ppt|excel|word)(?![a-z])|幻灯片|演示文稿"),
    ("discussion", r"讨论|能.{0,8}(?:生图|出图|生成视频)吗|看看这张|有没有|是否|能不能用|帮我看看|看一?下.{0,10}(?:图|海报|视频)|给.{0,6}提建议|咨询|推荐|想法|请问"
                   r"|(?:图片|视频|生图|短片|海报|图标)(?:生成)?(?:记录|服务|渠道|通道|成本|价格|工具|原理|方法|政策|格式|时长|含义|用途|清单|列表|路径)"
                   r"|" + _en(r"when|where|who|should|could i|can i|do you|do we|does|did|was asked|said|mentioned|teach|discuss"
                              r"|estimate|estimating|conclusion|diagram|chart|graph|flowchart|table|data|meaning|suggest|strategy|plan|quote|instructions|about|budget|pricing|model|examples?|alternatives|existing|metadata|conclusions?|comparison|distinction|draw a line between|draw attention|overview|pros and cons")),
    ("office_zh", r"查找|查资料|搜集|收集|查一?下|资料|搜索|研究|调研|检索|文档|文案|报告|写作|总结|归纳|整理|分析|比较|对比"
                  r"|翻译|命名|搬运|分类|归档|转存|压缩|解压|批量|文件|下载|裁剪视频|转码|剪辑|备料|蒸馏|巡检|清盘|清理|验收|教我|如果|有没有|单价|价格"
                  r"|注意事项|链接|为什么|为啥|怎么|如何|教程|步骤|思路|建议|方案|报价|多少钱|文生图模型|提示词|脚本大纲|标题|逐字稿|分镜|脚本创意|台词|字幕|策划|需求"),
    ("office_en", _en(r"research|look up|find|search|collect|gather|compare|list|organize|organise|sort|archive|rename|copy|compress"
                      r"|files?|report|notes|draft|article|copywriting|tutorial|ideas?|tips|advice|instructions|guide|how|which|costs?|prices?"
                      r"|prompts?|captions?|storyboards?|subtitles?|transcript|summaries|documents?|recommend|download|resize")),
    ("read_zh", r"(?:^|[，。；！？,;!?\n]|请|帮我|帮忙|先|并|再|然后|你)\s*(?:分析|总结|翻译|整理|识别|提取|解释|说明|描述|介绍|核对|检查|评价|点评|评审"
                r"|调研|统计|读一?下|写)"),
    ("what", r"什么意思|怎么[改做画办]|是什么|是谁|有哪些|有几|多少|写(?:一)?(?:篇|份|段|个)|文案"),
    ("read_en", _en(r"explain|summari[sz]e|translate|describe|analy[sz]e|review|transcribe|extract|write|what|why|how\s+many|ocr")),
)
VIDEO = (
    ("animate", r"(?:图片?|照片|静帧)转(?:为|换成|成)?视频|图生视频|文生视频|生(?:个|一段|一条|成)?视频(?!封面|海报|配图|截图|缩略图|任务|图标|预览)|(?:把|将|让).{0,18}(?:图片?|照片|画面).{0,8}(?:动起来|做成视频|变成视频)"
                r"|(?:生成|做|制作|拍|出|渲染|合成|想要|我要|需要|给我|来|要一段|剪一条).{0,18}?(?:短视频|视频|短片|口播片|宣传片|广告片|动画片|成片|微电影)"
                r"(?!封面|海报|配图|截图|缩略图|素材|链接|单|任务|图标|预览)|^\s*(?:生视频|口播片|短片|一段视频)(?:[，。:：\s]|$)"),
    ("motion_en", _en(r"make (?:this|the|my|these) (?:photo|picture|image)s? move|(?:turn|convert|transform) .{1,50} into (?:[\w-]+ ){0,4}(?:videos?|clips?|animations?)")),
    ("video_en", _en(r"animate (?:this|the|my|these|a|an) (?:image|photo|picture|poster|illustration|portrait|logo)s?|(?:image|text)[- ]to[- ]video|(?:turn|convert|transform|bring) .{1,50}?(?:into (?:a )?(?:short )?(?:video|clip|animation)|to life)"
                     r"|(?:make|create|generate|render|produce|film|need|want|give me|shoot) (?:[\w-]+ ){0,6}(?:videos?|short films?|clips?|reels?|animations?|commercials?|trailers?|talking heads?)")
                 + r"(?!\s*(?:poster|thumbnail|cover|still|icon|link|preview|frame|image|description|job|task|conferenc|call|chat|app|platform|tool|site|website|database))"),
)
PICTURE = (
    ("draw_zh", r"生个图|画个(?:猫|狗|人物|机器人|头像|人像|小人)|修一张图|画图(?!表|形|纸|软件|工具)|(?:帮我|请|给我)?(?:生成|生|画|出)一张.{1,24}(?:猫|狗|柴犬|头像|人物|人像|风景|肖像|静物|插画|花朵|雪景|夜景)"),
    ("specific", r"(?:生成|画|绘制|做|来|出)一张(?!表|单|票|清单|卡片|发票|报表|纸).{1,32}(?:的|风格)(?:图|照片|画)|(?:画|绘制)一(?:只|个|座|朵|条|棵|匹|头|辆|片|幅|对|位)|(?:换掉?|去掉|去除|抠掉).{0,6}(?:照片|图片|图中).{0,6}(?:背景|水印)"
                 r"|(?:修改|重画|精修|重做|美化|调整|改一下|改下|修一下|修复老).{0,8}" + _NOUN + _NOT_PICTURE),
    ("request", r"^\s*(?:一张图|一张照片|配图|图标|插画|头像|壁纸|设计稿|封面图|改图|生图|出图|海报|logo|poster|icon)\s*(?:[，。:：,]|$)"),
    ("illustrate", _en(r"illustrate|draw|paint|sketch") + r"\s+(?:me\s+)?(?:an?|the|my)\s+[a-z]"),

    ("do_picture", r"(?:" + _OUT + r"|(?<![产发])生|改|(?<![a-z])p|修)\s*图" + _NOT_PICTURE + r"(?!标|书|表|谱|层|像|片)"),
    ("draw", _DRAW + r"\s*(?:[一两二三四五六几\d]+\s*)?(?:张|幅)(?!表|统计|饼图|曲线|数据|流程图)"),
    ("draw_noun", _DRAW + r"\s*(?:一?个|一?套|一?版|些)?" + _GAP + r"{0,16}" + _NOUN + _NOT_PICTURE),
    ("make_noun", _MAKE + _GAP + r"{0,20}?" + _NOUN + _NOT_PICTURE),
    ("make_sheet", r"(?:" + _MAKE + r"|(?<!需)要)\s*(?:[一两二三四五六几\d]+\s*)?(?:张|幅)" + _GAP + r"{0,14}图(?![书表谱层标])"
     + _NOT_PICTURE),
    ("noun_order", r"^\s*(?:一[张个幅套版])?(?:效果图|设计图|改版图|海报|logo|mockup)\s*(?:[，。：:,\n]|$)"),
    ("add_picture", r"(?:给|为)" + _GAP + r"{1,20}配(?:一|几|\d+)?张?图"),
    ("this_change", _THIS + _GAP + r"{0,24}?(?:" + _CHANGE + "|" + _CHANGE_EN + ")"),
    ("change_this", r"(?:" + _CHANGE + "|" + _CHANGE_EN + ")" + _GAP + r"{0,12}?" + _THIS),
    ("this_change_en", _THIS_EN + _GAP + r"{0,40}?(?:" + _CHANGE_EN + "|" + _CHANGE + ")"),
    ("change_this_en", r"(?:" + _CHANGE_EN + "|" + _CHANGE + ")" + _GAP + r"{0,24}?" + _THIS_EN),
    ("make_noun_en", _en(_MAKE_EN) + r"\s+(?:me\s+|us\s+)?(?:[\w-]+\s+){0,4}?" + _en(_NOUN_EN)
     + _NOT_PICTURE),
)
# With a picture attached and a short order: the picture's subject, and a wish to change how it looks
ATTACHED = (
    ("subject_change", r"\A(?=[\s\S]*(?:画面|界面|截图|图里|图上|图片|这页|(?:这|该|此|当前|整)个?(?:页面?|网页|首页|屏)|排版|配色|布局|视觉|风格|设计感"
                       r"|" + _en(r"ui|ux|screen(?:shot)?|image|picture|layout|page|looks?") + r"))"
                       r"(?=[\s\S]*(?:" + _CHANGE + "|" + _CHANGE_EN + r"|好看|高级|漂亮|简洁|清爽|现代|大气))"),
)
_COMPILED = {name: tuple((n, re.compile(p)) for n, p in table) for name, table in
             (("code", CODE), ("reading", READING), ("video", VIDEO), ("picture", PICTURE), ("attached", ATTACHED))}

_QUOTED = re.compile(r"「[^」\n]{0,60}」|『[^』\n]{0,60}』|“[^”\n]{0,60}”|\"[^\"\n]{0,60}\"")
_NO_ZH = r"(?:不要|不用|不需要|不必|无需|无须|不得|不许|禁止|别|勿|不)"
_OBJ = r"(?:真实|任何|网页|页面|前端|项目|线上)*的?\s*(?:代码|仓库|测试|页面文件|文件|分支|脚本|接口|程序|git)"
# "不要改代码、不跑测试": no code is wanted, so those words say nothing about code work
_NO_CODE = re.compile(
    _NO_ZH + r"\s*(?:去|再|来)?\s*(?:写|改动?|动|修改|碰|跑|做|用|涉及|管|提交|检出|拉)?\s*" + _OBJ
    + r"(?:\s*[、和或及/与]\s*" + _OBJ + r")*|" + _NO_ZH + r"\s*(?:提交|推送|发布|上线|部署|合并)"
    r"|" + _en(r"(?:no|without|don'?t|do\s+not|never)\s+(?:(?:write|change|touch|edit|modify|run|writing|changing|touching|any|the)\s+)*"
               r"(?:code|coding|repo|tests?|commit|deploy)"))
_NO_PICTURE = re.compile(_NO_ZH + r"\s*(?:去|再|来)?\s*(?:给我|帮我)?\s*(?:出|生|画|做|生成|制作|需要|改|p)?\s*(?:一?张)?" + _GAP
                         + r"{0,4}?(?:图片?(?!标)|效果图|设计图|海报|截图|画面|界面)"
                         r"|" + _en(r"(?:no|without|don'?t\s+(?:make|draw|generate|create))\s+(?:any\s+|an?\s+)?(?:images?|pictures?|mock-?ups?)"))


# Avoid scanning bounded gaps from every verb if the required noun is absent.
_REQUIRES = dict.fromkeys(("make_noun", "draw_noun"), re.compile(_NOUN))
_REQUIRES.update(dict.fromkeys(("change_this", "this_change"), re.compile(_THIS)))
_REQUIRES.update(dict.fromkeys(("change_this_en", "this_change_en"), re.compile(_THIS_EN)))


def _first(table: str, text: str) -> Optional[str]:
    for name, rx in _COMPILED[table]:
        if name in _REQUIRES and not _REQUIRES[name].search(text):
            continue
        if rx.search(text):
            return name
    return None


# Rules are evaluated in order. Never look up attachments unless the short edit
# rule matches. Keep negative/quoted examples and instructions about media off
# the paid paths, including mixed prose pasted from previous turns.
_NO_MEDIA = re.compile(
    _NO_ZH + r".{0,14}(?:图|海报|视频|短片|生成|画|付费|收费|计费|调用)|仅文字|只要文字|免费|假如|假设|举例|禁用|禁止|不允许|无法|没法|并非|不是|无需付费"
    r"|" + _en(r"no|not|never|without|don['’]t|avoid|instead of|example|free|whether|if|hypothetical|text only"))
_TEXT_SCRIPT = re.compile(r"(?:写|拟|给我|整理|起草|生成|制作|做).{0,12}(?:视频|短片|口播|广告|拍摄|剧情|分镜).{0,5}脚本"
                          r"|" + _en(r"(?:write|draft) .{0,30}(?:video|film|commercial) script|write (?:a )?script for .{0,24}(?:video|film|commercial)"))
_EDIT = re.compile(r"抠图|换背景|背景换|换成白底|去水印|调亮|换个配色|(?:这张图|照片|图片)修一?下|附件.{0,16}(?:改成|换成)|"
                   + _en(r"remove (?:the )?background|replace (?:the )?background|make it brighter"))
# Legacy production/maintenance orders, often with incidental code terms.
_ACTION = re.compile(r"修复(?!老照片)|改代码|跑单测|跑测试|部署")
_OPERATIONS = re.compile(r"备料|清理|清盘|巡检|蒸馏|验收|出片[：:]|发布.{0,24}(?:成功|完成)")
_EN_CONVERT = re.compile(_en(r"convert|move"))
_COVER = re.compile(r"视频(?:封面|配图|海报|缩略图|图标)|(?:video|movie) (?:thumbnail|cover|poster|icon)"
                    r"|(?:thumbnail|cover|poster|icon|image|illustration) for (?:[a-z]+ ){0,3}(?:video|movie)"
                    r"|(?:海报|封面|配图|缩略图|图片).{0,8}用[于作]?.{0,6}视频")


_MIXED = re.compile(r"(?:海报|图片?|视频|短片)(?:和|或|以及|还是|与)(?:一.{0,4})?(?:海报|图片?|视频|短片)|"
                    r"\b(?:image|poster|video|clip|picture|logo)\b.{0,24}\b(?:and|or) (?:an? )?(?:image|poster|video|clip|picture|logo)\b")
_VIDEO_WORD = re.compile(r"视频|短片|口播片|\b(?:video|clip|movie)s?\b")
_REPEAT = re.compile(r"([^\W\d_]{1,4})\1{7}")
# First match wins. Explicit type and repository/push precede this text table.
# Named subrules preserve the precise rule ID for matched() callers.
# category   rule ID          predicate on (clean request, unquoted text, media allowed)
RULES = (
    ("other",  "script_text",    lambda c, t, ok: _TEXT_SCRIPT.search(c)),
    ("coding", "operations_code", lambda c, t, ok: _ACTION.search(c) and "备料" not in c),
    ("other",  "operations",     lambda c, t, ok: _OPERATIONS.search(c) or ("出片" in c and not _VIDEO_WORD.search(c))),
    ("coding", "code",           lambda c, t, ok: _first("code", c)),
    ("coding", "no_media",       lambda c, t, ok: _NO_PICTURE.search(t)),
    ("other",  "reading",        lambda c, t, ok: _first("reading", t)),
    ("coding", "no_media",       lambda c, t, ok: not ok or _NO_MEDIA.search(t) or _MIXED.search(t)),
    ("design", "cover",          lambda c, t, ok: _COVER.search(t) and _first("picture", t)),
    ("other",  "video_mention",  lambda c, t, ok: _COVER.search(t)),
    ("video",  "video",          lambda c, t, ok: _first("video", t)),
    ("other",  "video_mention",  lambda c, t, ok: _VIDEO_WORD.search(t)),
    ("other",  "conversion",     lambda c, t, ok: _EN_CONVERT.search(t)),
    ("design", "picture",        lambda c, t, ok: _first("picture", t)),
)


# 2026-12-24, first real order after the release: "画一张产品海报插图……没有文字" went to a worker, and half of a list of
# everyday requests did: "不要文字", "no watermark", "标题写…" or a long description of the picture read as something else.
# A request that opens with the order itself ("画一张……海报", "Generate a poster …", "一张……的插画：") is that order. What
# follows describes the picture; only words that are never about a picture take it back.
OPENING_CHARS = 4000
_POLITE = re.compile(r"^(?:\s|请|麻烦|劳驾|帮我|帮忙|帮|给我|你好|您好|你|现在|再|先|需要|我想要?|我要|[，,。:：]|please|kindly|hi|hello|hey"
                     r"|(?:can|could|would) you|i (?:want|need|would like)(?: you to)?|help me|(?:go ahead and))+", re.I)
_FOR = r"(?:(?:给|为|替)[^，。；！？,;!?\n]{1,16}?)?"
_COUNT = r"(?:[一两二三四五六七八九十几\d]+\s*)?(?:张|幅|个|套|组|款|版|段|条|支|只|份)?"
_PIC = (r"(?:" + _NOUN[3:-1] + r"|定妆照|写真|证件照|场景图|人物图|主图|详情图|长图|竖图|横图|写实图|剪影|水彩画?|油画|素描|漫画|立绘|手绘图?|封面"
        r"|(?<![地导流架程构状统计表曲线图饼柱脑视截意序])图(?![书表谱层标像]))")
_CLIP = r"(?:短视频|视频|短片|口播片|宣传片|广告片|动画片?|微电影|小片)"
_DIAGRAM = (r"流程图|架构图|思维导图|脑图|曲线图?|柱状图|饼图|折线图|统计图|图表|表格|甘特图|时序图|拓扑图|关系图|地图|er图|示意代码"
            r"|(?:flow|bar|line|pie|gantt)\s*chart|charts?|graphs?|diagrams?|tables?|maps?")
_SOFTWARE = (r"生成器|选择器|编辑器|查看器|组件|控件|功能|页面(?!图)|网页|网站|小程序|系统|模块|工具|插件|脚本|程序|按钮|字段|接口|服务|模型|列表|管理|任务"
             r"|提示词|文案|标题党|大纲|清单|报告|方案|教程|步骤|价格|多少|怎么|如何|吗|能不能|是否|代码|模板|素材库|图库|文件夹|目录|名字|命名|项目(?!海报)|流程|平台|业务|能力|应用|(?<![a-z])app|权限|任务|单子|订单|渠道|通道|入口|菜单|设置|选项|记录"
             r"|能.{0,6}(?:生图|出图|画图)")
_SOFTWARE_EN = (r"generators?|pickers?|components?|pages?|editors?|uploads?|uploaders?|tools?|features?|apps?|buttons?|apis?|plugins?|websites?|galler(?:y|ies)"
                r"|carousels?|scripts?|functions?|services?|systems?|prompts?|captions?|lists?|reports?|folders?|files?|class(?:es)?|modules?|widgets?|players?"
                r"|docker|container|disk|iso|backup|vm|boot|base")
_OPEN_PICTURE = re.compile(r"^" + _FOR + r"(?:画|绘制|生成|设计|制作|创作|做|出|来|生|渲染)\s*" + _COUNT + r"[^，。；！？,;!?\n]{0,40}?" + _PIC
                           + r"|^(?:画|绘制)\s*" + r"[一两二三四五六七八九十几\d]+\s*(?:张|幅|只|个|座|朵|条|棵|匹|头|辆|片|位|群)")
_OPEN_VIDEO = re.compile(r"^" + _FOR + r"(?:(?:把|将|让|用)[^，。；！？,;!?\n]{1,24}?)?(?:生成|制作|拍摄?|做成?|出|来|渲染|剪|合成|变成|转成)\s*" + _COUNT
                         + r"[^，。；！？,;!?\n]{0,40}?" + _CLIP + r"(?!封面|海报|配图|截图|缩略图|图标|预览|脚本|大纲|文案|标题|字幕|教程|链接|素材)"
                         )
_LINK = r"(?:of|for|showing|with|without|about|that|which|in|on|at|featuring|depicting|to|using|from|as|where|and|by|inspired|based|suitable)"
_WORDS = r"(?:(?!" + _LINK + r"\s)[\w'’&/%.-]+\s+)"
_AFTER = r"(?=\s*(?:$|[:(\-–—]|" + _LINK + r"(?![\w-])))"
_MAKE_OPEN = r"(?:generate|create|make|draw|design|render|produce|paint|illustrate|sketch)\s+(?:me\s+|us\s+)?"
_ART = r"(?:an?\s+|the\s+|one\s+|some\s+|\d+\s+|two\s+|three\s+|four\s+)?"
_CLIP_EN = r"(?:videos?|short\s+films?|clips?|animations?|reels?|commercials?|trailers?)"
_OPEN_PICTURE_EN = re.compile(r"^" + _MAKE_OPEN + _ART + _WORDS + r"{0,10}?" + _NOUN_EN + _AFTER
                              + r"|^(?:draw|paint|sketch|illustrate)\s+(?:me\s+)?(?:an?|two|three)\s+(?!(?:[\w-]+\s+)?(?:conclusions?|lines?|distinctions?"
                              r"|comparisons?|parallels?|inferences?|lessons?|boundar(?:y|ies)|picture of (?:how|what|why)|blank|box|border|grid|rect\w*)\b)[a-z][\w-]+")
# "一张浅色背景的产品海报，……" / "A hero image for our website: …": a description on its own, and no complaint in it
_NOUN_FIRST = re.compile(r"^一\s*(?:张|幅|组|套|款|版)[^，。；！？,;!?\n]{0,40}?" + _PIC + r"$")
_CLIP_FIRST = re.compile(r"^一\s*(?:段|条|支)[^，。；！？,;!?\n]{0,40}?" + _CLIP + r"$")
_NOUN_FIRST_EN = re.compile(r"^an?\s+" + _WORDS + r"{0,8}?" + _NOUN_EN + r"\s*(?:of|for|showing|with|featuring|depicting|:)")
_CLIP_FIRST_EN = re.compile(r"^an?\s+" + _WORDS + r"{0,8}?" + _CLIP_EN + r"\s*(?:of|showing|featuring|depicting|:)")
_COMPLAINT = re.compile(r"打开|点开|打不|点击|显示|加载|上传|下载|看不|不对|有问题|问题是|为什么|怎么|怎样|吗|没有了|不见|丢失|错了|失败|需要改|分析|说明|解释|什么"
                        r"|" + _en(r"is|are|was|were|isn['’]t|doesn['’]t|does|not|broken|missing|error|why|how|what|should|shows|loads|loading|fix|bug|slow"))
_OPEN_VIDEO_EN = re.compile(r"^(?:" + _MAKE_OPEN + r"|film\s+|shoot\s+)" + _ART + _WORDS + r"{0,10}?" + _CLIP_EN + _AFTER)
_TAKE_BACK = re.compile(
    r"代码|源码|仓库|分支|拉取请求|提交到|推送到|合并到|部署|回归|单测|跑测试|写测试|前端|后端|服务端|数据库|报错|修复(?!老照片)|改好后|上线到|发布到(?:线上|生产)"
    r"|(?:先|暂时)?(?:不要|不用|别|先别|不需要|无需|禁止|不许)\s*(?:再|去|真的?|直接)?\s*(?:画|出图|生图|生成(?!文字|字|水印|logo|人物|人脸|字幕|背景|边框|多余)|做图|调用|付费|收费|计费)"
    r"|(?:只|仅)(?:要|给|写|需要?)\s*(?:文字|描述|文案|思路|提示词|方案)|只是(?:举例|例子|问)|假设|假如|举个?例|比如说"
    r"|" + _en(r"repo|repository|branch|commit|pull\s+request|git|github|codebase|source\s+code|html|css|javascript|typescript|react|python|svg\s+code"
               r"|unit\s+tests?|deploy|backend|frontend|endpoint|text\s+only|only\s+(?:text|words|describe)|for\s+example|hypothetical(?:ly)?"
               r"|(?:don['’]?t|do\s+not|never)\s+(?:actually\s+)?(?:generate|draw|create|make|render|call|charge)\s*(?:any\s+|an?\s+|the\s+|it\b)?(?:images?|pictures?|videos?|it|anything)?(?=\s*(?:$|[,.;!]|yet|now))"))


_OFF = re.compile(_DIAGRAM + "|" + _SOFTWARE)
_MODIFIER = re.compile(r"\s*的\s*(?!" + _PIC + "|" + _CLIP + r")[^\s的]")   # 带封面图的 PPT: the picture is not the order
_OFF_EN = re.compile(_en(_SOFTWARE_EN + "|" + _DIAGRAM))


def _opening(text):
    """("design" | "video", rule) when the text opens with an order for a picture or a video, else None."""
    if len(text) > OPENING_CHARS:
        return None
    text = _POLITE.sub("", re.sub(r"[^\S\n]+", " ", text.strip().lower()))
    text = _QUOTED.sub(" ", text)
    head = re.split(r"[，。；！？,;!?\n]", text, maxsplit=1)[0][:160]
    zh = re.split(r"：|:(?!\d)", head, maxsplit=1)[0].strip()
    if _TAKE_BACK.search(text) or _MIXED.search(head) or _TEXT_SCRIPT.search(head):
        return None
    for kind, chinese, english in (("video", _OPEN_VIDEO, _OPEN_VIDEO_EN), ("design", _OPEN_PICTURE, _OPEN_PICTURE_EN)):
        if (hit := chinese.search(zh)) and not _OFF.search(zh) and not _MODIFIER.match(zh, hit.end()):
            return kind, "opening"
        if (hit := english.search(head)) and not _OFF_EN.search(hit.group(0)):
            return kind, "opening"
    if len(text) >= 24 and not _COMPLAINT.search(text):
        for kind, chinese, english in (("video", _CLIP_FIRST, _CLIP_FIRST_EN), ("design", _NOUN_FIRST, _NOUN_FIRST_EN)):
            if (chinese.search(zh) and not _OFF.search(zh)
                    or (hit := english.search(head)) and not _OFF_EN.search(hit.group(0))):
                return kind, "opening"
    return None


def classify(title, prompt, image=False, allow_media=True):
    """Return (task type, matched rule), in descending precedence."""
    title, prompt = title or "", prompt or ""
    if allow_media and not _REPEAT.search((title + "\n" + prompt).lower()):
        if hit := _opening(prompt if prompt.strip() else title):
            return hit
    if len(title) + len(prompt) > MAX_AUTO_CHARS:
        return "coding", "long_request"
    title, prompt = title.strip(), prompt.strip()
    full = (prompt if prompt.startswith(title) else title + "\n" + prompt).lower()
    full = re.sub(r"[^\S\n]+", " ", full)
    clean = _NO_CODE.sub(" ", full)
    text = _QUOTED.sub(" ", clean)
    allowed = allow_media and len(full) <= MAX_MEDIA_CHARS and not _REPEAT.search(full)
    for kind, name, match in RULES:
        if hit := match(clean, text, allowed):
            return kind, hit if isinstance(hit, str) else name
    if len(prompt) <= SHORT_CHARS and (_EDIT.search(text) or _first("attached", text)):
        attached = image() if callable(image) else image
        if attached:
            return "design", "subject_change"
    return "coding", "default"


def matched(title: Optional[str], prompt: Optional[str], image: Union[bool, Callable[[], bool]] = False) -> Optional[str]:
    kind, rule = classify(title, prompt, image)
    return rule if kind == "design" else None


def asks_about_last_turn(prompt: str) -> bool:
    """A direct status question in the same conversation needs the previous working tree."""
    return bool(re.fullmatch(
        r"(?:what (?:did you (?:just )?(?:do|change|fix)|have you (?:done|changed|fixed))"
        r"|(?:你)?(?:刚才|刚刚|上一步|上次)(?:做|改|修复)了(?:什么|哪些内容|哪些地方))[?？。.!！]*",
        " ".join(prompt.lower().split()),
    ))


def follows(title: Optional[str], prompt: Optional[str]) -> bool:
    """An unambiguous visual follow-up may inherit the original worker session."""
    kind, rule = classify(title, prompt, True)
    return kind == "design" or rule == "default"
