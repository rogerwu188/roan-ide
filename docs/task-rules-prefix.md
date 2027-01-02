# an earlier change · submit_task 项目规则前缀（prompt_prefix）

每次发放 run 租约时，服务端统一在执行器提示开头加入一次固定原文，工作台、MCP、REST、CLI、重试和续接都适用，项目禁用规则也生效。收件单不加。

> 你是本单唯一执行者；不要派单、不要查询或等待本单；不许暂停、终止任何执行器进程；遇到障碍就回报并结束。
> 这台机器上同时有别的任务在跑：要结束进程时，只结束你自己启动的，并且按进程号（或你自己启动的进程组）结束；不要用 pkill、killall、`kill $(pgrep …)` 这类按名字或命令行匹配的方式，也不要结束不是你启动的 pytest、python、node、chrome 等进程；给长时间命令设超时请用 timeout 包住这条命令本身。

其后依次是可选项目规则、必要的转交上下文、本单正文和 worker 追加的附件、路径等说明。
若项目规则、正文或转交中的历史要求开头已手写相同原文，组装时合并重复开头，保留正文里的引用。原始请求、展示与幂等判断不变。

## 调用方

| 入口 | 写法 |
|---|---|
| MCP | `submit_task(prompt=..., prompt_prefix="task-rules")`，固定某一版本用 `"task-rules@3"` |
| REST | `POST /v1/tasks`，请求体加 `"prompt_prefix": "task-rules"` |
| CLI | `ar.py submit "..." --prompt-prefix task-rules` |

- 不传或传空时跳过项目规则。
- 只接受规则名 `[a-z0-9][a-z0-9_-]{0,47}`，可选 `@N` / `@vN`（大小写不敏感）。
  正文、路径、URL、`项目/名字` 之类、命令一律返回 `400 BAD_PROMPT_PREFIX`，不会创建任务。
- 只在任务**自己所属的项目**里查找。可能的错误（都不会创建任务，也不会悄悄跳过）：
  - `TASK_RULES_DISABLED`：该项目还没开启。
  - `TASK_RULES_NOT_FOUND`：该项目没有这个名字或版本。即使别的项目有同名规则，也绝不借用。
  - `BAD_INBOX_TASK`：工单（kind=inbox）不是执行器提示，不能带前缀。
- 只能用于 run 任务。`continue_from` 续接时，需要规则就在续接单上再传一次（不传则这一步跳过项目规则）；
  会话、机器、推送分支沿用原单，不受影响。
- 幂等：同一个 `idempotency_key` 带相同的请求（同名，或同名同版本）会返回原单，以及原单当时定下的版本；
  如果换了前缀或去掉前缀，返回 `409 IDEMPOTENCY_KEY_TAKEN`。
- 任务视图里会显示 `prompt_prefix`（`name@version`）和 `prompt_prefix_sha`。

## 项目方（负责人 / 管理员）

| 操作 | 接口 | 权限 |
|---|---|---|
| 开启或关闭（可信配置） | `PUT /v1/projects/{p}/task-rules-enabled` `{"enabled": true}` | 仅管理员 |
| 保存新版本 | `POST /v1/projects/{p}/task-rules/{name}` `{"text": "...", "activate": true}` | 本项目负责人或管理员 |
| 指定选用版本 | `PUT /v1/projects/{p}/task-rules/{name}/active` `{"version": 2}` | 本项目负责人或管理员 |
| 查看列表 | `GET /v1/projects/{p}/task-rules`（MCP：`get_task_rules`） | 能使用本项目的人 |
| 读取原文 | `GET /v1/projects/{p}/task-rules/{name}?version=N` | 能使用本项目的人 |

- 每次保存都会生成一个新版本，版本号递增，内容不可修改、不可删除，所以 `name@N` 永远有效。
  如果内容与最新版本相同，就沿用该版本号，不新建版本。
- 默认 `activate=true`：保存后立即选用。`activate=false` 时只是存一个草稿版本，不带版本号的名字仍指向原来选用的版本。
- 规则原文只能通过 API 提交，最多 20000 字。后台不读取文件路径或 URL，不访问任何仓库，也不执行任何内容。
  项目方如果在自己的仓库里维护 TASK-RULES，需要更新时自己把文本提交上来。
- 业务方 inbox 里的 TASK-RULES 不适用于 ROAN OS 本身，不要提交到其他项目。

## 行为保证

- 提交时就把选用的版本快照（`name@version`、sha256 和原文）记到任务上，
  之后项目方更新版本，或者 worker 重试、改派，都不影响这张单。
- `tasks.prompt` 只保存调用方自己的正文。每次 lease 从快照和正文重新组装，重试不会累加前缀。
- 分类（task_type、heavy/light）只看调用方正文，规则里的背景说明和禁令（如“禁止出片”）不会把任务算成重任务。
- 规则只是放在提示前面的文字。trusted、沙箱、pin_worker、push、adapter、超时、项目这些设置都与没有前缀的任务一致，
  规则里写什么都不会提升权限。
- 兼容旧 worker：lease 返回的 `prompt` 就是拼好后的全文，旧 worker 原样交给执行器即可。
  `prompt_prefix.chars` 是本单正文前的总字符数，供稀疏备料跳过全部前缀。仅选用项目规则时附带快照的 `ref` 和 `sha256`。
