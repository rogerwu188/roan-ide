"""Public progress vocabulary. Never try to extract a note from arbitrary logs."""
import re

INTERVAL = 10
LIMIT = 5
# Only short, composable public milestones. A denylist cannot recognize arbitrary
# opaque credentials, commands or private reasoning in free-form text.
_STAGE = (r"需求分析|环境检查|准备工作|数据准备|数据清洗|数据处理|数据分析|"
          r"代码检查|代码修改|功能开发|实现|修复|编译|构建|检查|验证|测试|"
          r"单元测试|集成测试|回归测试|回归|渲染|导出|校验|打包|整理产物|上传产物")
_STEP = rf"(?:(?:开始|正在|已完成|完成|准备|继续)(?:{_STAGE})|(?:{_STAGE})(?:中|进行中|完成|已完成|通过|待复核))"
_NOTE = re.compile(rf"{_STEP}(?:，{_STEP})?(?: (?:100|[1-9]?[0-9])%)?")


def valid(text):
    return isinstance(text, str) and len(text) <= 48 and _NOTE.fullmatch(text) is not None
