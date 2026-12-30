# 运行中进度备注

支持此功能的 POSIX worker 注册 `progress_notes`，只对新领取且服务端支持的任务开放。执行器或任务已获准运行的脚本可在当前进程环境中显式写一行，不需要网络访问权。不要打印环境变量、把值拼进命令行或将其传给其他任务。旧环境跳过即可。

```sh
if [ -n "${AR_PROGRESS_TAG:-}" ] && [ -p "${AR_PROGRESS_PIPE:-}" ]; then
    printf '%s %s\n' "$AR_PROGRESS_TAG" '已完成编译，正在测试 50%' > "$AR_PROGRESS_PIPE"
fi
```

建议用 shell 内建 printf。Python 脚本可用非阻塞写入，失败时继续原任务。

```python
import os

if os.getenv("AR_PROGRESS_PIPE") and os.getenv("AR_PROGRESS_TAG"):
    try:
        fd = os.open(os.environ["AR_PROGRESS_PIPE"], os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            os.write(fd, (os.environ["AR_PROGRESS_TAG"] + " 正在渲染 30%\n").encode())
        finally:
            os.close(fd)
    except OSError:
        pass
```

只报公开里程碑。每条最多 48 字符，可用中文逗号连接两个短语，末尾可加空格和 0% 至 100%。例如「开始数据处理」「单元测试通过」「正在整理产物」。短语由「开始、正在、已完成、完成、准备、继续」加阶段，或阶段加「中、进行中、完成、已完成、通过、待复核」组成。完整阶段表见 `common/progress_notes.py`。两端均拒绝词表外文字，禁止发送凭据、路径、链接、命令、日志和推理。

worker 只读取本轮创建的管道，校验本地标记，约每半秒取一批中最后一条有效备注。上报使用独立的 `POST /w/tasks/{task_id}/progress`，由 worker 携带鉴权、领取者、attempt、leased_at 和本次领取专用的 progress_proof。执行器无需接触服务端校验值。普通事件、心跳和 stdout 不产生备注。备注尽力送达，每轮至少间隔 10 秒，最近窗口内同轮重复项丢弃，失败不重放。管道和本地标记沿用现有任务隔离边界，不适用于彼此可读取进程环境的恶意同权限进程。

原有权限下，REST `GET /v1/tasks/{task_id}` 和 MCP `get_task_status(task_id)` 可见 `progress_notes`，无记录时省略。按接收时间由旧到新保留最近 5 条，每条含 text、服务端 UTC 时间 at、attempt 和 leased_at。两项轮次信息合看可区分同 attempt 重领。结束后可查，随任务删除。

仓库根目录运行 `python -m pytest -q tests/test_progress_notes.py`。其中 test_running_cli 用模拟 CLI 子进程、实际 Worker.run_task、隔离数据库和进程内 HTTP 接口，验证运行期间写入、REST 读取及 MCP 查询，无需外部服务。
