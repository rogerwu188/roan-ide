"""Literal orders, paired with regression cases that must never incur a media charge."""
import pytest

from server import dispatch_policy as policy

ZH = {
    "design": [
        "给我生个图", "帮我画个猫", "编辑这张图", "帮我画图", "生一张猫咪图片", "修一下这张图", "生成一张夕阳下的柴犬",
        "给我一张图，画面是雨夜的上海", "做张端午节海报", "给文章配张图", "画一只橘猫",
        "做个咖啡店 logo", "画一套图标", "帮我出一张产品效果图", "请给首页做一版设计稿",
        "改图，把底色换成白色", "帮我生图，夕阳和海", "画一幅雪景", "做一个视频封面",
        "设计一张活动邀请海报", "画一个小机器人", "生成公众号头图", "请用 Codex 出图",
        "给新品发布会做主视觉", "重画这个 logo", "给我一张壁纸", "帮我精修这张照片",
    ],
    "video": [
        "把图片转成视频", "图转视频", "生成一段海边的短视频", "把这张图做成视频", "做条 15 秒口播片", "我要一段视频",
        "拍个短片，主题是秋天", "做一段开业宣传片", "帮我图生视频，镜头往前推", "让这张照片动起来",
        "文生视频，海浪打上沙滩", "出一条竖屏广告片", "给我一段猫跑步的视频", "生成 10 秒成片",
    ],
    "coding": [
        "帮我加上生图的能力", "加个生图的开关", "做一个能生图的 app", "把生图接到网站", "增加一个生图选项",
        "支持图生视频", "添加图生视频", "验收完跑测试", "清理仓库跑测试",
        "加一个生成视频的入口", "做一个生成海报的网页", "禁用生图", "写一个生图功能", "修视频播放 bug", "给生图接口加缓存", "写个生成海报的脚本",
        "封面图不显示，修复一下", "开发一个短片生成器", "做个 logo 编辑器", "写个用来生成视频的小程序",
        "实现图生视频按钮", "跑一下单测", "改代码然后上线", "部署到生产环境", "发布新版客户端",
        "帮我给播放器加功能", "重构出图页面", "修复生成视频失败", "制作一个能生成配图的网站",
        "合并分支", "改完提交", "请把图标选择器换成弹窗",
    ],
    "other": [
        "查资料，国内做视频的有哪些平台", "为海报写一段文案", "分析这张照片", "翻译截图里的文字",
        "整理一下下载文件夹", "总结这段视频", "写一个口播视频脚本", "对比几家生图服务",
        "写一篇如何制作海报的教程", "列出图标设计建议", "只要生成视频的提示词", "研究海报配色",
        "统计产品图的数量", "帮我找找做短片的资料", "帮我写一份周报", "给短视频拟标题",
    ],
}

EN = {
    "design": [
        "Please draw a fox", "Make me a launch poster", "Design a logo for my deli",
        "Create a small app icon", "Generate an image of the sea", "Please edit this photo",
        "Retouch the attached picture", "Render a kitchen mockup", "I need a hero image",
        "Paint a mountain lake", "Redesign this screen", "Create a video thumbnail",
        "I need a movie poster", "Make a thumbnail for my video", "Create a logo for a website",
        "Draw an illustration for the book", "Make a sunset wallpaper", "Design a banner for our event",
        "Give me a neon sticker", "Generate a portrait of my dog", "Sketch a city skyline",
    ],
    "video": [
        "Make this picture move", "Turn these photos into a 5-second video", "Convert this photo into a video",
        "Create a short video", "Turn this image into a video", "Animate this photo",
        "Generate a ten-second clip", "Render a short film", "Produce a talking head video",
        "Make me a trailer", "I need a vertical reel", "Generate a 5s video of an otter",
        "Create a travel commercial", "Make a product animation", "Turn the poster into a short clip",
    ],
    "coding": [
        "Create an image generation flow", "Create a video generation form",
        "Design an image generation service", "Create a new image route", "Design an image classification model",
        "Make the logo bigger in the navbar", "Build an image generator", "Fix the video playback bug", "Add a generate image button",
        "Implement a feature to generate a poster", "Refactor the clip editor", "Run tests",
        "Run the CI pipeline", "Deploy the app", "Push the branch", "Ship a new release",
        "Debug the video upload", "Patch the API to render a clip", "Add support for image generation",
        "Write a Python script to generate a poster", "Fix our logo in index.html", "Test the video endpoint",
        "Create an image picker component", "Integrate an image generator", "Make a video player",
        "Add an icon to the React component",
    ],
    "other": [
        "Research the best image models", "Summarize this video", "Write copy for a poster",
        "Translate the text on this picture", "Analyze the attached image", "Explain how to create a video",
        "Write a script for a video commercial", "Give me prompts to generate an image", "Organize my files",
        "Review the logo", "Describe this illustration", "Compare video providers", "Find a video on recycling",
        "Draft a newsletter", "Write a report on image generation", "Extract subtitles from a clip",
        "How can I make a logo?", "List ways to make a short film",
    ],
}

CASES = [(lang, text, expected) for lang, table in (("zh", ZH), ("en", EN))
         for expected, examples in table.items() for text in examples]


@pytest.mark.parametrize("lang,text,expected", CASES)
def test_classification(lang, text, expected):
    for title in (None, text[:60]):
        assert policy.infer_task_type(title, text) == expected
    for key, value in [("push", True), ("repo", "org/demo")]:
        assert policy.infer_task_type(None, text, **{key: value}) == "coding"


@pytest.mark.parametrize("text", [
    "你能出图吗", "Make an image or a video", "Draw a chart", "Estimate the time to make a video",
    "我想做一张海报和一段视频", "讨论一下怎么生成视频", "给我一个短片脚本", "帮我看看一张海报",
    "别生成图片，只讨论", "不要生成视频", "别画图", "一段视频的价格", "有没有生成海报的工具？",
    "把「生成一段视频」放到菜单里", "教我做一张图", "「做一张海报」", "如果我说做一张海报呢",
    "Do we have a tool to make videos?", "I want a video of a cat and an image of a dog",
    "When can you make me a poster?", "I was asked to draw a picture", "Create a thumbnail generation screen",
    "Please don't generate an image", "Do not make a poster", "No video please",
    'They said "create a video"', "What would it cost to generate an image?", "The new logo",
    "Create a video tutorial on backups", "An example: make a logo", "Create a video player for Android",
    "Draw a conclusion from the data", "Draw a line between the two proposals", "Create an image carousel", "Write a prompt: draw a bird", "做一张海报" + "海" * 5000 + "改代码",
])
def test_no_accidental_spend(text):
    assert policy.infer_task_type(None, text, image=True) in {"coding", "other"}


# 2026-12-24: the first real picture order after the release went to a worker ("……没有文字"). People say what they do
# not want in the picture, name its headline, or describe it at length: the order is how the request opens.
OPENING = [('design', '帮忙画一张猫咪在窗台晒太阳的插画，不要文字'),
 ('design', '请生成一张 1:1 的产品主图，纯白背景，不要阴影'),
 ('design', '麻烦设计一个 logo，名字叫 ROAN，简洁，黑白'),
 ('design', '出一张直播间背景图，夜景，霓虹，别太花'),
 ('design', '给 Annie 主播生成一张定妆照，保持原脸，白色西装'),
 ('design', '生成四张不同角度的商品图，白底'),
 ('design', '画两只小狗在草地上奔跑，水彩风'),
 ('design', '绘制一幅山水画，横版'),
 ('design', '做个头像，卡通风，蓝色头发，无背景文字'),
 ('design', '一张未来城市的插画，紫色天空，飞行汽车，电影质感，超广角，没有人物'),
 ('design', 'Please create a logo for a coffee brand, minimal, no gradients'),
 ('design', 'Draw a cat sitting on a red chair, watercolor'),
 ('design', "Design a banner for our Christmas sale with 50% off text, don't use red"),
 ('design', 'Generate 4 product photos of a white mug on marble, no hands'),
 ('design', 'Make an album cover image with a moon, never use text'),
 ('design', 'create a photo of an old man reading a newspaper, without color'),
 ('design', 'A cinematic poster of a lone astronaut on a red desert, no text, high contrast, 4k'),
 ('video', '帮我做一个 8 秒的产品视频，小主机旋转展示，不要文字'),
 ('video', '生成一条竖屏短视频，雨夜街头，慢镜头，无字幕'),
 ('video', '用这张照片生成一段视频，人物微笑眨眼'),
 ('video', 'Create a 10 second clip of a dog running on the beach, no music'),
 ('video', 'Make a short video about our mini PC, no voiceover'),
 ('video', '一段 5 秒的短视频，海浪拍打礁石，日落，航拍视角，没有人物和文字'),
 ('design', '画一张产品海报插图：一张干净的浅色办公桌，桌上放着一台小主机，旁边一杯咖啡，早晨的自然光，画面留白多，没有文字，横版 16:9。'),
 ('design', '帮我做一张圣诞节促销海报，红绿配色，标题写「全场五折」，不要水印')]
LOOKALIKE = ['做一个海报生成器',
 '做一个图片上传组件',
 '设计一个图片管理系统',
 '生成一张用户增长的折线图',
 '画一张系统架构图',
 '生成一张订单表',
 '做一张报价单',
 '设计一个视频网站',
 '制作视频播放页面',
 '给视频加一个封面选择功能',
 '生成一个 Docker image',
 'Create a docker image for the backend service',
 'Build an image picker',
 'Create images table in the database',
 'Create an image upload endpoint',
 'Draw a flowchart of the login process',
 'Make a chart of monthly sales',
 'Generate a report with images of the results',
 '一张图片加载不出来，帮我看看',
 '一个视频打不开，客户在催',
 'An image for our website is broken, please fix',
 'A video of the bug is attached, it shows the crash',
 '做一张海报要多少钱',
 '生成一张图片怎么收费',
 '画一张图的提示词怎么写',
 '设计一张海报的方案，先不要出图',
 '做一张海报，先别画，先给我文案',
 '生成图片的接口报错了',
 '生成视频的任务一直失败',
 '做海报的页面改一下颜色',
 'Create a poster page component in React',
 'Make a logo upload button',
 'Create an icon library package',
 'Generate thumbnails for all videos in the repo and commit',
 '做一套图标，放到前端代码里，提交到仓库',
 '把首页的图片换成 webp 并压缩',
 '给商品图加懒加载',
 '出图任务排队太久，查一下',
 '生成一段代码，把图片转成视频',
 '设计一个生成短视频的流程',
 '拍摄清单整理一下',
 '做一段视频脚本',
 '制作一个视频教程大纲',
 '来一段视频文案',
 '生成一份带封面图的 PPT',
 '做一个封面图模板系统',
 '出一张对账单',
 '来一张清单',
 '设计一份问卷',
 '生成一个二维码',
 '画重点：下周上线',
 '设计一个数据库表',
 '制作一个安装包',
 'Create a video conferencing app',
 'Make a short film database',
 'Design a poster approval workflow',
 'Create an animation library in CSS',
 'Generate an image classification dataset',
 'Render a list of images on the page',
 'Draw attention to the pricing image']


@pytest.mark.parametrize("kind,text", OPENING)
def test_an_order_that_opens_with_the_picture_is_that_order(kind, text):
    assert policy.infer_task_type(None, text) == kind
    assert policy.infer_task_type("验收：看自动分流和速度", text) == kind     # a title about something else changes nothing


@pytest.mark.parametrize("text", LOOKALIKE)
def test_lookalikes_never_open_a_paid_route(text):
    assert policy.infer_task_type(None, text) in {"coding", "other"}


def test_a_long_description_is_still_a_picture_until_code_comes_up():
    order = "生成一张产品宣传海报。" + "主体是一台银灰色的小主机，放在浅色木桌上，背景是柔和的晨光。" * 40
    assert policy.infer_task_type(None, order) == "design"
    assert policy.infer_task_type(None, order + "做好以后提交到仓库。") == "coding"
