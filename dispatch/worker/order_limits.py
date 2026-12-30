"""One order runs at most two test processes at a time (2026-12-24, 示例工位: a few orders, each with several test batches in
parallel, took the whole disk and memory). Said in the prompt; the environment only holds defaults, so a value in the
machine's own environment, in the order's command or in the repository's configuration wins."""
import os

NOTE = ("\n同一时间最多跑 2 个测试进程，不要把测试丢到后台同时跑几批。"
        "\n已提交的内容不要 amend、rebase 或 reset，只往后加提交。"
        "\n单条命令不要超过 10 分钟，长测试分段跑，这样中途能收到派单人的追加消息。")
DEFAULTS = {
    "PYTEST_XDIST_AUTO_NUM_WORKERS": "2",   # what `pytest -n auto` starts
    "npm_config_jobs": "2",                 # parallel native builds of npm install / rebuild
    # Jest itself reads no variable; for scripts that pass --maxWorkers=$JEST_MAX_WORKERS. Vitest's variables would
    # override the repository's own configuration, so they are not set.
    "JEST_MAX_WORKERS": "2",
}


def env() -> dict:
    present = {k.lower() for k in os.environ}   # npm reads its settings in any case
    return {k: v for k, v in DEFAULTS.items() if k.lower() not in present}
