# 同一对话的消息追加

同一件事的后续消息用 `POST /v1/tasks` 或 MCP `submit_task`，带上 `continue_from` 和 `append_if_active=true`。客户端无需先查状态。每条消息使用独立的 `idempotency_key`，超时重发沿用原键。

## 提交示例

假设首单是 `sample_task`，第二条消息附一张上传完成的截图。

```http
POST /v1/tasks
Content-Type: application/json

{
  "continue_from": "sample_task",
  "append_if_active": true,
  "prompt": "请结合截图检查登录按钮。",
  "attachments": ["a_2222222222222222"],
  "idempotency_key": "chat-17-message-2"
}
```

下列响应只列出关键字段。追加成功返回原任务对象，HTTP 200。`created` 指是否创建任务，`addition.attachments` 是本条消息选择的附件 ID 列表，纯文字为 `[]`。

```json
{
  "id": "sample_task",
  "status": "leased",
  "created": false,
  "appended": true,
  "addition": {
    "id": "ap_3333333333333333",
    "prompt": "请结合截图检查登录按钮。",
    "state": "pending",
    "attachments": ["a_2222222222222222"]
  }
}
```

如果租约工位只支持文字追加，服务端按普通续单接收这次请求，HTTP 201。附件由续单的普通输入流程下发。

```json
{
  "id": "sample_task",
  "continued_from": "sample_task",
  "status": "queued",
  "created": true,
  "appended": false,
  "append_reason": "当前工位不支持带附件的追加"
}
```

第三条消息可以继续引用首单，也可以引用刚收到的任务 ID。MCP 调用示例使用 Python 记法。

```python
submit_task(prompt="也检查窄屏布局。", continue_from="sample_task",
            append_if_active=True, idempotency_key="chat-17-message-3")
```

## 如何选择任务

- `append_if_active` 默认 `false`。只有它和 `continue_from` 同时给出时才启用选择。单传 `continue_from` 和原有 `POST /v1/tasks/{id}/messages` 仍按各自的续单规则执行，响应不增加 `appended`。
- 服务端在同一写事务内校验父单和项目，重放已有决定，按会话提交顺序找第一张 `queued`、`leased` 或 `running` 的执行单。尚无会话键的独立任务只检查自身。不会跳过已封口的首单去追加到排在后面的单。
- 仅同项目、同派单主体可追加。普通续单原有的授权、项目、仓库、私有会话和机器限制仍生效。无权续单会返回原有错误，例如 404 `NOT_FOUND` 或 400 `PROJECT_MISMATCH`。
- 都已结束或首单已封口时建续单，返回 `appended=false`。内容过长、条数已满、工位能力不足、租约过期、明确指定不同的模型、推理强度、执行器或机器时也建续单，并返回 `append_reason`。需要重新备料的检出范围、产物引用、任务规则等也走续单。切换机器或执行器仍受项目会话及私有机器限制，不能把原生会话 ID 交给另一台机器或另一种执行器。
- 本接口在上述事务内保存幂等决定。即使通道已经封口、任务已结束或草稿已使用，重试也返回同一任务 ID 和原决定。追加时沿用原追加 ID，状态随处理进度更新。重放返回 HTTP 200、`created=false`。同键更换正文、父单、附件等请求内容返回 409 `IDEMPOTENCY_KEY_TAKEN`。

## 只追加到指定任务

`POST /v1/tasks/{task_id}/append` 与 MCP `append_task(task_id, prompt, idempotency_key?, attachments?)` 接受排队、领取、备料和运行中的执行单。该接口不会自动选择其他任务。新条目返回 201，重放返回 200，响应为 `{task_id, addition, created}`，这里的 `created` 指是否新建追加。原接口按任务校验幂等键，同键异文或更换附件返回 409。

| 条件 | 直接追加错误码 |
| --- | --- |
| 非执行单、已结束 | `APPEND_RUN_ONLY`、`APPEND_FINISHED` |
| 非原派单主体、原授权失效 | `APPEND_FORBIDDEN`、`APPEND_REVOKED` 或原有项目、凭据错误 |
| 租约过期、能力不足、封口 | `APPEND_LEASE_EXPIRED`、`APPEND_UNSUPPORTED`、`APPEND_SEALED` |
| 已达每单 32 条、正文超过 8000 字符 | `APPEND_LIMIT`、`APPEND_TOO_LONG` |
| 空正文、包含 NUL、幂等键超过 200 字符或含控制字符 | `EMPTY_PROMPT`、`BAD_APPEND`、`BAD_IDEMPOTENCY_KEY` |

## 附件与权限

先调用 `create_upload`，按上传计划传文件，再调用 `complete_upload`。同一条追加有多个文件时，后续上传的 `draft_id` 填第一次返回的 `task_id`。提交时 `attachments` 填各文件的 `id`。REST 使用[协议 3.6 节](PROTOCOL.md#36-附件)的相同步骤。

一次提交只选同一草稿内已就绪、未过期的输入附件。文件大小、分片和保留期遵循站点派单附件设置。草稿一经使用便冻结，不能重复派单、再加文件或撤掉已选附件。每条追加使用自己的草稿。

`GET /v1/tasks/{id}` 和 `GET /v1/tasks/{id}/result`（MCP `get_task_status`、`get_task_result`）返回 `can_append`。原派单主体授权仍有效时，另有 `append_reason` 和按序排列的 `additions`。每条含 `id, prompt, state, reply, reason`，有文件时含 `attachments` 元数据及短期 `download_url`，转交后含 `forwarded_to`。可通过 `GET /v1/tasks/{task_id}/append/{addition_id}` 单查一条。

- 原主体按接入密钥 ID 和签发人、网页成员实例或原管理员密钥识别。同名、同邮箱的另一把密钥、同项目其他人和代管管理员都不能读取追加。对这些查看者只提供 `can_append=false`，单条回执查询为 404。
- 追加附件独立于任务顶层附件。详情链接最长 10 分钟，工位链接最长 30 分钟，均受对象实际到期时间限制。只向授权读者和本次有效租约签发。URL 不写进提示词、任务事件、公开回执或状态广播。
- 授权撤销、成员实例变化或项目归档后停止下发。工位再次开启、轮询或封口时未答条目标记为 `failed`，并注明撤权原因。

## 工位协议和执行时机

工位注册能力 `task_append_v1` 支持文字，`task_append_v2` 还支持附件。新工位同时上报二者。能力按租约固定，v2 租约返回两个布尔标记。排队期间尚未确定工位时先存 `pending`，领取和重试都检查工位能力。已知绑定工位或匹配的已登记工位均不支持时，自动模式直接走续单。

工位在执行器启动后调用 `POST /w/tasks/{task_id}/append`。所有动作都要带 `worker_id, attempt, leased_at`，过期或代次不匹配返回 409 `STALE_LEASE`。

| action | 行为 |
| --- | --- |
| `open` | 打开本代通道，成功返回 `{"open":true}`。已封口不能重开。 |
| `poll` | 开启后立即领取，此后收到 `append-watch` 提示时再取，另每 60 秒兜底一次；提示不可用时约每 2 秒轮询。没有待取内容时服务端只读查询后直接返回，不进写事务。每批最多 8 条，原子标为 `received`。未回复前重复领取返回相同 ID。 |
| `reply` | 提交 `id, state, reply?, reason?`，状态为 `done` 或 `failed`。回复最多 16000 字符，原因最多 500 字符。重复同一回复成功，改写已答内容返回 409。 |
| `seal` | 有未答条目时返回 `{open:true,items:[...]}` 并保持可追加。全部已答时原子封口，返回 `{open:false,items:[]}`。 |

工位进程为全部运行中的任务共用一个长连接 `POST /w/append-watch`，请求为 `{worker_id, wait, tasks:[{id,attempt,leased_at}]}`，最多 256 条、最长等 25 秒，回复 `{"tasks":[有新内容的任务编号]}`。它只提示编号，不领取、不授权，内容仍由 `poll` 和 `seal` 取。

- 服务端等待时不占线程、事务和数据库连接。追加提交后由进程内存通知唤醒，打开时和此后每 12 秒再只读查库一次，所以服务重启、主备切换或通知丢失都不会漏掉追加。
- 工位先发一次 `wait=0` 确认服务端支持，再开始长等。旧服务端返回 404，或连接出错时，各任务立即退回每 2 秒轮询，分别在 60 秒和 5 秒后重试。旧工位不调用此接口，照旧轮询。

条目含 `id, prompt`。有附件时，`attachments` 另带文件名、字节数、SHA-256 和临时 GET 地址。工位取最新一批，下载到工作目录下独立的 `attachments/append-…/` 子目录，校验大小和 SHA-256，再核对租约和授权。给执行器的 JSON 只含指令、编号和本地附件信息，其中 `attachments[].path` 相对于工作目录。同名文件不会覆盖原单或其他条目的文件。

Codex 当前用 `codex exec --json`，Claude Code 用 `claude -p --output-format stream-json`。两个适配器都在写完一次提示后关闭 stdin。工位能在命令执行期间领取消息，`received` 只表示已领取。实际执行要等当前整条 CLI 命令成功退出并确认原生会话 ID，随后在同一工作区分别用 `resume` 或 `--resume` 串行处理。每条完成后立即再检查，不额外等待一次轮询。实际等待包括剩余排队和备料时间、当前命令及更早追加的剩余执行时间、文件下载和会话恢复时间，没有固定两秒的响应保证。

## 中断与转交

- 重排、改派、租约过期或撤回领取时，未回复的 `received` 退回 `pending`，原 ID、顺序和附件不变。新代工位开启后再领。已有明确回复的条目不重发。工位崩溃前已执行却未回报的外部副作用无法保证只发生一次。
- 首单最终未启动、失败或结束时仍有未答消息，系统将这些消息合并到一张 `continued_from` 指向原单的续单。公开标题和正文只用于准备会话，消息继续走私有追加通道。原单和续单都可按原 ID 查最终回复，`forwarded_to` 给出新单号。
- 同一条消息至多自动转交一次，避免永久故障无限建单。转交后仍彻底失败、用户取消、关闭项目会话或撤权时，保留失败回执及原因。

## 验证

```sh
python -m pytest -q tests/test_append_watch.py tests/test_task_append.py tests/test_task_append_v2.py tests/test_task_append_worker.py tests/test_task_append_outputs_integration.py tests/test_queue_view.py tests/test_std77_continue.py tests/test_continuation_dispatch.py tests/test_continuation_review.py tests/test_continuation_poll_grace.py tests/test_cont_quota_acceptance.py
```
