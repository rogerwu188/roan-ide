"""出图类: the automatic classification, as one table. No server, no network."""
import pytest

from server import dispatch_policy as policy

SITE = "你作为30年senior ux designer ，你帮我update一下这个画面"   # sample_task, as ROAN IDE sent it
LONG = "这个页面整体再高级一点。" + "背景说明" * 60

# (prompt, picture attached, expected)
CASES = [
    # the order this type was made for, with and without its picture
    (SITE, True, "design"), (SITE, False, "design"),
    # asks for a picture in so many words
    ("出图：夏季促销主题", False, "design"),
    ("帮我生图，一只戴帽子的猫", False, "design"),
    ("画一张公司年会的背景", False, "design"),
    ("给登录页做一张设计图", False, "design"),
    ("出一版首页的效果图", False, "design"),
    ("做一张双十二海报", False, "design"),
    ("做一张新品发布会海报，红色", False, "design"),
    ("给咖啡店设计一个 logo", False, "design"),
    ("设计一套天气图标", False, "design"),
    ("给这篇文章配图", False, "design"),
    ("帮我改图，把背景换成白色", True, "design"),
    ("P 图：把路人去掉", True, "design"),
    ("做个 mockup 看看", False, "design"),
    ("生成 3 张产品图", False, "design"),
    ("这张图更新一下", True, "design"),
    ("优化这个界面", True, "design"),
    ("美化一下截图", True, "design"),
    ("重新设计这个画面，简洁一点", True, "design"),
    ("redesign this screen", True, "design"),
    ("Update this mockup with a dark theme", True, "design"),
    ("please make me a poster for the summer sale", False, "design"),
    ("Draw an app icon", False, "design"),
    ("generate an image of a mountain lake", False, "design"),
    ("只出一张改版图，不要改代码，不跑测试", True, "design"),
    # a picture attached, short, about the picture
    ("这个页面整体再高级一点，换个配色", True, "design"),
    ("make the layout more modern, change the colors", True, "design"),
    # ... the same words without a picture, or in a long order: as before
    ("这个页面整体再高级一点，换个配色", False, "coding"),
    (LONG + "换个配色", True, "coding"),
    # code work, whatever it says about pictures
    ("按这张图改代码", True, "coding"),
    ("把这个界面改一下，改页面文件 index.html", True, "coding"),
    ("更新这个画面，改完提交到分支", True, "coding"),
    ("这个界面的接口改一下", True, "coding"),
    ("截图里的 bug 改一下", True, "coding"),
    ("优化这个界面并跑测试", True, "coding"),
    ("更新这个界面然后上线", True, "coding"),
    ("用 css 美化这个界面", True, "coding"),
    ("Update this screen in React", True, "coding"),
    ("图标不显示，改一下", True, "coding"),
    ("开发一个海报生成器", False, "coding"),
    ("做一个图标选择器", False, "coding"),
    ("把按钮文字改成「出图」", False, "coding"),
    ("出图功能太慢，优化一下", False, "coding"),
    ("修复登录接口的合并冲突", False, "coding"),
    ("不要出图，给出修改方案", False, "coding"),
    # reading a picture is not making one
    ("分析这张图，给出修改意见", True, "other"),
    ("翻译截图里的文字", True, "other"),
    ("hello", True, "coding"),
    # not coding, as before
    ("巡检", False, "other"), ("发布 1.2", False, "coding"), ("出片：封面用这个", False, "other"),
    ("备料完成后跑测试", False, "other"),
]


@pytest.mark.parametrize("prompt,image,expected", CASES)
def test_table(prompt, image, expected):
    assert policy.infer_task_type(None, prompt, image=image) == expected
    assert policy.infer_task_type(prompt[:60], prompt, image=image) == expected   # a title taken from the prompt


@pytest.mark.parametrize("prompt", [p for p, _, kind in CASES if kind == "design"])
def test_a_repo_or_push_from_the_caller_stays_coding(prompt):
    assert policy.infer_task_type(None, prompt, repo="acme/app", image=True) == "coding"
    assert policy.infer_task_type(None, prompt, push=True, image=True) == "coding"


def test_the_picture_is_only_looked_up_when_it_decides():
    def never():
        raise AssertionError("looked up")
    assert policy.infer_task_type(None, SITE, image=never) == "design"
    assert policy.infer_task_type(None, "修复 bug", image=never) == "coding"
    assert policy.infer_task_type(None, "hello", image=never) == "coding"
