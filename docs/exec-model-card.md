# 任务卡片：请求模型 / 请求推理强度 / 实际模型 / 实际推理强度（exec_model_v1）

## 来源

| 执行器 | 请求模型、请求推理强度 | 实际模型 | 实际推理强度 |
| --- | --- | --- | --- |
| Claude Code | 启动时传入的 `--model`；没传记为「默认(config)」。worker 不传推理强度，始终为「默认(config)」 | `claude -p --output-format stream-json` 的 `{"type":"system","subtype":"init","model":…}` | init 不含此项，显示「CLI 不提供」 |
| Codex | 启动时传入的 `--model`、`-c model_reasoning_effort=…`；没传记为「默认(config)」 | 本次会话 rollout 文件 `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*-<thread id>.jsonl` 中最后一条 `turn_context.payload.model` | 同一条 `turn_context.payload.effort` |

worker 在 `thread.started`、`turn.started`、`turn.completed` 及进程退出后重读 rollout（在事件循环外读取，单文件最多读末尾 64 MiB），只解析 `turn_context` 记录，不读取对话内容。会话 ID、路径不出机器。

## 上报与存储

- worker 注册和领单时声明能力 `exec_model_v1`。服务端领单时把它写入 `tasks.exec_model_v1`（1/0；本次升级前领出的单为 NULL，按旧版处理）。
- worker 在 `/w/tasks/{id}/events` 和 `/complete` 顶层附带 `exec_model_report`（形状见 `common/exec_model_report.py`），内容变化后才重发。服务端按 `exec_model_report.read` 重新校验，按当前租约（有 `executor_lease` 时须为当前代）存入 `run_models` 该租约条目的 `exec_report`。
- `exec_report` 与计费用的 `reported` 事实分开存放：`usage_costs` 只读存储条目，rollout 的 `turn_context` 不会成为计费确认。

## API（只补字段）

`exec_model` 原有字段不变，新增：

- `card`：`reporter`（reported | waiting | legacy | pending），`requested_model`、`requested_effort`、`actual_model`、`actual_effort` 原值，以及 `text` 中四项展示文字。
- Codex：rollout 事实以 `source: "rollout.turn_context"` 并入展示用的 `reported`，`confirmation`、`reasoning_effort`、`effort_state` 随之更新；`models`/`state` 也会显示该模型。
- Claude Code（有上报时）：补齐 `confirmation`、`reasoning_effort`、`effort_state`、`reported`（`source: "system.init"`）、`configured`、`requested`（`source: "worker.launch"`）。

## 展示规则

- 已上报：显示上报值；请求项为空即「默认(config)」。
- 新版执行器尚未上报（刚启动）：「未上报」。
- 旧版执行器（领单时没有 `exec_model_v1`）：「执行器版本过旧，升级后上报」。旧 Codex worker 已上报的启动参数、旧 Claude 流中 init 的模型等真实记录仍照常显示。
- 排队中：「待分配」。

admin 页面任务详情和任务动态抽屉在「执行模型」旁显示这四项；ROAN IDE 用的 `/v1/tasks/{id}`、`/v1/tasks/{id}/result` 及 MCP `get_task_status`/`get_task_result` 带同一个 `exec_model.card`。

测试：`tests/test_exec_model_card.py`，以及 `tests/test_exec_model.py::test_page_shows_exec_model` 中的页面断言。
