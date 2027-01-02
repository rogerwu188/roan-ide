# ROAN OS · 企业私有 Agent 算力池 · 统一接口

任何项目照这份文档就能接入，不需要改后台的代码。字段名、状态名、错误码都是原样（英文），说明用中文。

- 基址：下文用 `https://<你的实例>` 表示一个实例的地址（本机默认 `http://127.0.0.1:8787`）。
- 三个入口，同一套操作、同一套数据：REST（`/v1/...`）、MCP（`/mcp`）、命令行（`ar.py`）。
- 时间一律 UTC，格式 `2026-01-02T03:04:05.678901Z`。
- 探活：`GET /healthz`（不需要凭证）。

---

## 1. 角色

| 角色 | 做什么 | 用哪些接口 |
|---|---|---|
| 下单方（submitter） | 提交任务、看进度、读结果、取消 | `POST /v1/tasks`、`GET /v1/tasks...`，MCP `submit_task` 等 |
| worker | 一台机器上的常驻进程，领执行单、调用本机的执行器（`claude_code` / `codex`）、回传事件和结果 | `/w/...`（随 worker 程序自带，接入方不用自己实现） |
| 会话（session） | 一个有名字的、长期在线的对话（人或 agent）。定期查收发给自己的会话单，做完写回执 | `GET /v1/inbox/{会话名}`、`ack`、`done`，MCP `check_inbox` 等 |

一个接入方可以同时是下单方和会话（例如一个会话把单子转给另一个会话）。

同一实例可容纳多个项目，共享算力池，按成员权限隔离任务。参见[新用户接入流程](ONBOARDING.md)。
需要独立进程、数据库和成员名单时，可另行部署独立实例。

---

## 2. 鉴权

所有 `/v1` 和 `/mcp` 请求带 `Authorization: Bearer <凭证>`（/admin 网页用登录 cookie）。四种凭证：

| 凭证 | 给谁 | 身份 | 怎么来 |
|---|---|---|---|
| 总 Key | 管理员、运维脚本 | `role: admin`，`via: key` | 建实例时生成，只在服务器的密钥文件里 |
| 接入方 Key `ark_c_...` | 每个下单方、每个会话各一把 | `role: member`，`via: client`，名字 = 签发时填的名字 | 管理员在 /admin「添加接入方」生成一条命令，在目标机器上跑一遍（5.0 节）；程序用 `POST /v1/clients` 直接签发，**只显示一次**。服务器只存 sha256 |
| worker token | 每台 worker 一把 | `/w/...`；在 `/v1`、`/mcp` 上是 `role: member`，`via: worker`，名字 = worker 的标签（如 `示例工位机 W1`），供这台机器上的会话收发会话单（见 2.4） | 管理员生成一次性入网码，worker 安装时用入网码换（见 2.3） |
| /admin 登录 | 人 | 成员名单里的 `admin`、`member` 或 `owner`（项目负责人，见 2.2.1） | 白名单邮箱 + 6 位验证码（10 分钟有效、单次使用），登录后是 HttpOnly cookie |

`GET /v1/me` 返回当前凭证是谁：`{name, role, via, role_label}`；接入方 Key 另有 `kind`、`client`、`app`；worker token 另有 `worker_id`、`host`、`bound_host`、`machine`。

**我的工作台**

- `GET /v1/me/workbench` 汇总登录成员的网页单和名下连接器 Key 派的单。返回 `email`、`stats`（在跑、排队、今日完成）、`tasks`（最近 20 张）和 `machines`（名下终端和各执行器的占用）。页面用 `since` 传本地零点对应的 UTC 时间，省略时从 UTC 零点计。历史单只回填能唯一匹配的归属。
- 管理员可传 `email` 查看指定成员的工作台，总 Key 必须指定成员。按被查看成员的项目权限展示，权限外的工位只显示「其他项目占用」。连接器 Key 和 worker token 无权读取工作台。
- 首次接入时，机器归生成入网码的登录成员，同一主机后续添加的 worker 沿用已有归属。管理员可在终端池用 `PUT /v1/machines/{host}/owner` 给整台机器指定归属，传 `{"owner_email":"stone@example.org"}`，传 `{"owner_email":null}` 解除。归属不改变池状态和私用权限。

权限：

| 操作 | 总 Key / 管理员登录（`admin`） | 成员登录（`member`） | 接入方 Key（下单方） | 接入方 Key（会话） | worker token |
|---|---|---|---|---|---|
| 看指令流、任务、设备、会话汇总、drain 状态 | 可以 | 可以 | 可以 | 可以 | 拦截模式下仅本机身份和第 2.4 节列出的单 |
| 下执行单 | 网页可以，总 Key 默认禁止 | 可以 | 可以（下单人 = Key 名） | 不可以（403 `SESSION_KEY_NO_RUN`） | 不可以（403 `WORKER_TOKEN_NO_RUN`） |
| 下会话单 | 网页可以，总 Key 默认禁止 | 可以 | 可以 | 可以（下单人 = 自己） | 可以（下单人 = 会话名@机器） |
| 查收 / `ack` / `done` | 任何会话的 | 任何会话的 | 任何会话的 | 只有自己名下的（403 `NOT_YOUR_INBOX`） | 拦截模式下限本机信箱，发布成功通知例外见 2.4 |
| 取消任务 | 任何任务 | 任何任务（团队内可互相取消） | 只有自己下的（`submitter` = Key 名） | 只有发给自己收件箱的会话单 | 只有用这把 token 下的会话单 |
| 开关 drain（`PUT /v1/drain`） | 可以 | 不可以 | 不可以 | 不可以 | 不可以 |
| 建项目 | 可以 | 可以 | 仅个人接入密钥可以 | 不可以 | 不可以 |
| 管理项目偏好、员工和接入方 | 可以 | 仅自己负责的项目 | 不可以改偏好或签发 Key | 不可以 | 不可以 |
| 管理成员、设备、附件设置 | 可以 | 不可以 | 不可以 | 不可以 | 不可以 |

不可以的管理操作一律 403 `ADMIN_ONLY`；接入方 Key、worker token 取消不属于自己的任务 403 `NOT_YOUR_TASK`。

### 2.1 接入方 Key

**邀请成员和接入主控 agent**

1. 管理员用 `POST /v1/invitations`，请求体如 `{"email":"user@example.org","invite":true,"projects":[]}`。仅创建成员邀请，返回 `invite_url`、`expires_at` 和是否安排邮件发送的 `invited`。链接有效期 72 小时，重复邀请使旧链接失效。未配置邮件服务时可私下分享链接。持有者可直接登录受邀账号，请勿公开。
2. 网页从链接片段读取令牌，通过 `POST /v1/auth/accept-invite {"token":"…"}` 一次性兑换。此时才创建成员、写入可选的项目授权并设置登录 cookie。过期或重复使用返回 400 `INVALID_INVITE`。旧接口 `POST /v1/members` 仍直接添加成员。
3. 网页登录后用 `POST /v1/me/agent-key {}` 生成个人接入密钥，写操作须带 `X-AR-Session: 1`。完整密钥只在 201 响应里出现一次，服务端仅保存哈希和前缀。已有密钥返回 409 `KEY_EXISTS`，用 `{"reset":true}` 重置并立即吊销旧密钥。`GET /v1/me/agent-key` 只返回前缀、时间和最近的 `client_app` 等元数据。
4. 工作台为 Claude 桌面、Claude Code、Codex、Cursor 和 Gemini CLI 提供 `connect.sh --client <client> --instance roan-agent` 命令。脚本从隐藏输入或 `ROAN_KEY` 读取密钥，仅更新所选客户端。首次鉴权后工作台显示连接状态，MCP 优先按初始化信息识别应用。Claude Code / Cursor 还支持 `--project <项目名>` 把当前目录绑定到一个项目（见下文「多项目与项目确定顺序」）。

**项目与派单范围**

- 个人接入密钥（`client_type=agent`）不绑定项目，每次请求按所有者创建和获授权的未归档项目鉴权。管理员网页登录能查看全部项目。项目绑定密钥继续执行 an earlier change，不可创建项目或切换范围。
- 网页成员或个人接入密钥可调用 `POST /v1/projects {"name":"我的项目"}`。MCP 工具 `create_project(name)` 使用相同的校验与配额，返回项目详情。两种入口均将项目归给创建者。成员只看到自己创建或被加入的项目，加入其他人的项目不占创建名额。
- 所有新项目默认完全访问，无需审批。只有本站管理员可在创建时明确选择 `access_mode="sandbox"`。镜像站由镜像站管理员管理。项目执行权限和仓库关联分别处理，详见 3.5.1。
- MCP `list_my_projects()` 返回可用的 `projects` 数组。个人密钥只有一个可用项目时自动选择，有多个时 `submit_task` 和 REST 下单须传 `project`，可用项目键或唯一显示名。缺少项目时返回 400 `CLIENT_PROJECT_UNSET` 和可选项目列表，零项目时先创建。指定权限外项目返回 400 `PROJECT_MISMATCH`。请按项目获取 `get_dispatch_rules(project)`。
- 管理员用 `GET/PUT /v1/settings/projects` 查看或修改默认设置，初值为 `{"project_limit":10,"concurrency_limit":5}`，均为 1 到 999 的整数。创建或恢复会突破创建者未归档项目上限时返回 409 `PROJECT_LIMIT`。已有项目保留原并发设置，`null` 表示未单独限流。管理员可用 `PUT /v1/projects/{name}/concurrency {"concurrency_limit":8}` 单独调整。
- 新项目自动使用全局派单策略。项目详情含 `policy_scope`、`policy_version` 和 `concurrency_limit`。执行单的 `leased` 和 `running` 合计达到上限后，新单排队，降低上限不打断运行中的任务。公共池为 Example Project 保留其未用的保底工位；在线总工位低于初始保底时留一个共享工位，保底内的 Example Project 排队单优先。附件沿用全局大小和保留期设置。

**多项目与项目确定顺序**

一个人可以同时在多个项目里干活：每人一把个人接入密钥，每个工作目录只装一个连接器。每个入口（MCP `submit_task`、REST `/v1/tasks`、`/v1/openai`、`/v1/anthropic`、网页派单框）都按同一顺序确定任务的项目：

1. 显式 `project`（或带 `<project>/<name>` 的 `session` / `session_key`）。
2. 否则任务带 `repo`：按项目的「关联仓库」匹配。仓库按 `owner/name` 或 clone URL 归一化后比较，忽略大小写和 `.git` 后缀。只匹配到一个项目且下单人有该项目权限时使用它；匹配到多个项目时不算线索，直接跳到第 4 步（目录头也不再生效）；匹配到但没有权限时同样不算。
3. 否则看请求头 `X-Roan-Project`（MCP 和 REST 都认，由工作目录里的连接器配置带上）。下单人有权限且项目未归档才生效，否则忽略。
4. 都没有时：密钥只能访问一个项目就自动用它；能访问多个项目就不建单，返回 400 `CLIENT_PROJECT_UNSET`（`projects` 里列出可用项目，`error_msg` 用中文列出项目名并提示「请说明派到哪个项目」）。绝不默认派到某个项目。零项目时提示先用 `create_project` 建项目。

任务记录和回执里写 `project_from`：`explicit`（显式指定）、`repo`（按仓库）、`workspace`（按 `X-Roan-Project`）、`single`（只有一个可用项目）。项目绑定型旧密钥行为不变：始终进自己的项目，显式指定别的项目仍报 400 `PROJECT_MISMATCH`；repo 和目录头对它们不生效。

**关联仓库**

项目详情含 `repos` 数组。项目所有者（含管理员）可增删：`PUT /v1/projects/{name}/repos {"repos":["owner/name", "https://github.com/owner/name.git"]}` 整体替换（按归一化去重），`POST /v1/projects/{name}/repos {"repo":"..."}` 追加一条（201），`DELETE /v1/projects/{name}/repos?repo=...` 删除一条；格式不对返回 400 `BAD_REPO`。`POST /v1/projects` 和 MCP `create_project(name, repos=[...])` 创建时可直接带上。同一仓库可以关联多个项目，这时按第 2 步不会自动匹配；管理后台项目设置里也可以编辑。

**按工作目录绑定项目（`connect.sh --project`）**

`connect.sh --client claude_code --project <项目名>` 在当前目录写 `./.mcp.json`；`--client cursor --project <项目名>` 写 `./.cursor/mcp.json`。文件里只有 MCP 地址、`X-Roan-Project` 头和指向环境变量 `ROAN_KEY` 的占位符，**不写入密钥**。若当前目录在 git 仓库内，脚本自动把该文件的相对路径追加到 `.git/info/exclude`（不改 `.gitignore`）；不在仓库里则提示自行加入 `.gitignore`。不带 `--project` 时行为不变。工作台「接入与机器」的复制命令处有可选的「绑定到当前目录的项目」，选中后命令末尾自动加 `--project`。

Codex、Gemini CLI、Claude 桌面和 Orca 没有目录级 MCP 配置，不支持 `--project`；用这些客户端时请依赖第 1、2 步：派单时显式传 `project`，或带上 `repo` 让它自动匹配关联仓库。

**兼容接口：按项目签发的个人 Key**

每位登录成员在自己负责的每个项目中有一把有效个人 Key。管理员可为自己在任一未归档项目生成。下列接口需要网页登录态，写操作沿用 `X-AR-Session: 1`。

| 操作 | 返回 |
|---|---|
| `GET /v1/me/key?project=lab` | 只返回 `prefix`、`created_at`、`last_used_at`。尚未生成时三个字段都为 null。 |
| `POST /v1/me/key`，请求体 `{"project":"lab","reset":false}` | 首次生成，已有 Key 时返回 409。响应只在本次包含完整 `key`，请保存为环境变量 `ROAN_KEY`。 |
| `POST /v1/me/key`，请求体 `{"project":"lab","reset":true}` | 生成新 Key，旧个人 Key 立即失效。省略 `reset` 也会执行此操作。其他项目、其他成员和旧接入命令签发的 Key 均不受影响。 |

同一把个人 Key 可访问 `/mcp`、`/v1`、`/v1/openai`、`/v1/anthropic`。工作台的 `clients` 按客户端显示最近使用时间。MCP 读取初始化的 `clientInfo.name`，后续请求传回 `Mcp-Session-Id` 可区分并发客户端。未传回时按同一 Key 和 User-Agent 最近一次初始化识别。HTTP 使用 User-Agent。识别失败显示「程序」，不影响下单权限。

原有 `--code` 用法和按类型签发的接入方继续有效。

```
POST /v1/clients                      （admin）
{"name": "名字", "kind": "submitter" | "session", "client": "desktop" | "cli" | "program", "app": "应用名"}
→ 201 {"id": "ck_...", "name", "kind", "client", "app", "created_at", "status": "active", "key": "ark_c_..."}

GET  /v1/clients                      （admin）列表，不含 key；有 client_type、last_used_at、revoked_at、status、
                                      state: waiting（未连通：签发后还没调用过）| connected（已连通）| revoked
POST /v1/clients/{id}/revoke          （admin）吊销，立刻生效（那把 Key 之后一律 401）；再吊销一次无变化
DELETE /v1/clients/{id}               （admin）把已吊销的接入方从列表里删掉（连同为它生成的接入码）；没吊销的不能删（409 CLIENT_ACTIVE）。
                                      它下过的任务照旧保留下单人名字
```

- `client`、`app` 可不填。填了，这把 Key 下的单子的下单端、应用名就固定用它们。
- `kind: "session"` 时 `name` 就是会话名（字母、数字、`.` `_` `-`，最长 40）。
- 用接入方 Key 下单：`submitter` **一律取 Key 的名字**，请求里另写的名字不生效（防冒名）。
- 会话 Key 的限制：只能查收、`ack`、`done`、取消**自己名下**的会话单（别人的 403 `NOT_YOUR_INBOX`，取消是 403 `NOT_YOUR_TASK`）；
  不能下执行单（403 `SESSION_KEY_NO_RUN`）；可以下会话单给别的会话（下单人记为它自己）。
- 下单方 Key 只能取消自己下的单（别人的 403 `NOT_YOUR_TASK`）。
- 同一个名字可以签多把 Key（一人多端），各自单独吊销。

### 2.2 /admin 登录

`POST /v1/auth/code {"email"}` → 发验证码（未配置邮件服务 503 `MAIL_NOT_CONFIGURED`；同一邮箱一分钟一次 429 `TOO_SOON`、
一小时五次 429 `TOO_MANY`；不是本站成员的邮箱立即返回 403 `EMAIL_NOT_AUTHORIZED`，不发邮件，不计入前两项，同一来源 10 分钟超过 30 次返回 429 `TOO_MANY_EMAILS`；
发送失败 503 `MAIL_SEND_FAILED`）。邮件服务 2.5 秒内没有结果时，回复带 `mail_ref`，用 `GET /v1/auth/code/{mail_ref}` 查询一次，
返回 `state`：`sent`、`failed` 或 `pending`；`POST /v1/auth/verify {"email", "code"}` → 设置 cookie（错码 400 `BAD_CODE`）；
`POST /v1/auth/logout`。用 cookie 的写请求必须带请求头 `X-AR-Session: 1`（否则 403 `CSRF`）。
成员管理：`GET/POST /v1/members`、`PATCH/DELETE /v1/members/{email}`（admin；最后一位管理员不能降级或移除：409 `LAST_ADMIN`；登录的成员不能改自己的角色、不能移除自己：409 `SELF_ROLE_CHANGE`，要另一位管理员来做，改自己的称呼不受限）。

### 2.2.1 项目负责人（`owner`）

只管自己被授权的 project 的后台成员。管理员邀请时写 `role: "owner"` 和 `projects: ["redalert", ...]`（至少一个、都要存在，
否则 400 `PROJECT_REQUIRED` / 404 `UNKNOWN_PROJECT`）；`PATCH /v1/members/{email}` 可以只改 `projects`，改成 `owner` 时必须同时给
`projects`，改成别的角色时授权一并去掉。授权存在 `member_projects` 表里，改动对已登录的会话立刻生效。

项目负责人登录后（同样是邮箱验证码），服务端对每个请求按他的 project 过滤和校验：

- `GET /v1/me` 多两项：`projects`（他的 project）和 `attach_limits`（上传上限；他读不了设置）。
- 任务、指令流、筛选项、统计、会话单、项目会话、`GET /v1/projects`：只有他的 project 的；`?project=` 指向别的 → 403
  `PROJECT_FORBIDDEN`；别的 project 的任务对他是 404（查看、事件、取消、追加都一样）。一个 project 都没有时什么都看不到。
- 下单：`project` 不写时，只有一个 project 就算它的，有多个就必须写（403）；写别的 project、别的 project 的会话 → 403。
- 项目会话：可以在自己的 project 里建、关；别的 project → 403。
- 接入方：`POST /v1/clients`、`POST /v1/connect` 可以用，`project` 不写时填成他唯一的 project；写别的 project、写空（想要不限
  project 的 Key）、或有多个 project 却不写 → 403 `PROJECT_FORBIDDEN`。`GET /v1/clients` 只列他的 project 的接入方；吊销、删除、
  查接入码状态碰到别的 project 的或不限 project 的 → 403。类型只有下单方和会话两种。
- 设备：`GET /v1/workers` 是只读的精简列表（编号、在线、执行器是否可用、在跑的本项目任务、本项目的会话），没有 token 状态、
  账号探测原文、中转地址、额度、机器备注、代码版本，也不含已吊销的机器。
- 一律 403 `ADMIN_ONLY`：成员接口、设置（`GET/PUT /v1/settings/attachments`）、归档 project、入网码、改机器和 worker、
  手填额度、吊销或移除 worker、`GET /v1/machines`、`GET/PUT /v1/drain`。

管理员、成员（`member`，照旧能看全部 project）和各种 Key 的行为不变。

### 2.3 worker 入网

1. 管理员：`POST /v1/enroll {"num": 机器编号, "note": 备注}`（都可不填）→ `{"code": "enr_...", "expires_at"}`，一次性、有时限。
2. 在 /admin 打开「终端池」→「添加终端」→「生成安装命令」，在新机器上运行。安装脚本用入网码调 `POST /w/enroll {"code", "name", "host"}`
   换到自己的 `worker_token`，之后所有 `/w/...` 请求用它。
3. 吊销：`POST /v1/workers/{worker_id}/revoke`；吊销后可 `POST /v1/workers/{worker_id}/remove`。

入网码无效 / 用过 / 过期：403 `ENROLL_CODE_INVALID` / `ENROLL_CODE_USED` / `ENROLL_CODE_EXPIRED`。

工位凭据绑定工位编号和登记主机名。原机器正常重启、升级可直接重注册。已被其他机器使用的名字不能申请。
新名字由管理员在设备卡片点「确认主机名变更」，核对工位和新旧主机名后确认。接口为
`POST /v1/machines/{host}/confirm-host`，提交 `worker_id` 和卡片的 `pending_host`。
确认更新 `bound_host`，用作机器标识的 `host` 保持不变，原有配额、设置和会话继续使用。
拦截模式下显式带编号申请改名，确认前返回 403。只记录时原来允许的申请可继续按原机器登记，并留下待确认的新名字。
换网导致主机名临时变化、没有显式传编号的旧客户端，
仅在新名字未占用、工位名称不变且已注册过时，仍按原机器工作，确认前不会采用新名字。

### 2.4 已入网的机器上的会话：直接用本机的 worker token

**上线观察和切换**　管理员在「设置 → 工位令牌权限」切换，服务端保存后立即生效。
空数据库首次建站默认使用 `enforce`（拦截）。已有站点升级时保留原设置，早期未保存过此设置的站点默认使用 `audit`（只记录）。
仅在没有保存值时才读取 `AGENT_RUNTIME_WORKER_ACCESS_MODE`，可显式指定 `audit` 或 `enforce`。
两种模式都拒绝冒用已有机器名，原有管理员权限、执行单提交限制和受保护分支规则始终有效。

只记录时仍按旧权限收发，工位仍可能查看其他项目、代其他机器回执。符合下文首次查收条件的机器会成为候选绑定，
其他机器查收同一信箱仍可得到内容。切换到拦截后沿用该绑定。请先核对高频收件名、跨机回执和低频发布流程。

| 管理员接口 | 用途 |
|---|---|
| `GET /v1/settings/worker-access` | 返回 `mode` 和 `summary`，按机器与规则列出过去 24 小时和 7 天次数。原本就不允许的工位执行单提交尝试单列在 `already_denied`。 |
| `GET /v1/settings/worker-access/log` | 默认近 168 小时。可选 `host`、`rule`（M3、M4、M8）、`hours`（1 到 336）、`limit`（1 到 200）。分页用返回的 `next_before` 作为下次请求的 `before`。仅显式指定 `rule=RUN` 才返回原有执行单拒绝记录。 |
| `PUT /v1/settings/worker-access` | 提交 `{"mode":"audit"}` 或 `{"mode":"enforce"}`，需管理员权限。 |

只记录模式按机器、规则、方法、接口模板、MCP 工具名、对象和预期响应合并首次调用后一小时内的次数，保留 14 天。
明细含首末时间、工位编号、机器、项目、收件名、信箱绑定机器、任务或相关对象编号和预期响应。
`200 FILTERED` 表示同名信箱只返回本机绑定的项目，`200 PROJECTS_FILTERED` 和 `200 MACHINE_FILTERED` 表示项目或机器信息会减少。
`200 RULES_FILTERED` 和 `200 TOOLS_FILTERED` 分别对应 MCP 初始化说明和工具列表的变化。
`200 unknown` 和 `200 unverified` 表示收尾接口不再提供相应任务的详情或清理授权。以上请求仍可成功，应与拒绝请求分开评估。
不保存请求正文、凭据、原始 URL 或回执内容。

**拦截模式的权限**　机器入网一次，上面的会话就能收发会话单，不用再为每个会话签接入方 Key。`/v1` 和 `/mcp` 接受没被吊销的
worker token（入网时换到的那一把；旧的共享 token 不算，401）：

- 可通过 `/v1/me` 查看本工位身份。用工位凭据运行 `ar.py workers` 时只列出当前工位。
  可查收本机会话的收件箱（查收即心跳），签收、完成和发送会话单，取消本工位发送的会话单。
  工位没有项目读取权限。任务详情、结果、事件和产物下载限于本工位发出的会话单、本机信箱收到的会话单、本工位正在执行或结束后 10 分钟内的执行单。
  工位只能给自己的输入草稿添加、分片上传、完成或删除附件。换机续做时，新工位须在当前租约下重新登记未上传完的成果。
  清理旧目录和抢救文件仍走专用的 `/w` 接口。
- 工位收件按项目、收件名和登记机器判断。同机多个工位可共用信箱。管理员可在创建信箱员工时指定
  `bound_worker_id`，也可用 `PATCH /v1/projects/{project}/staff/inbox/{target}` 设置或变更该字段。
  未指定时优先使用同项目同名的未关闭项目会话。没有绑定、没有专用会话 Key、名字唯一的旧信箱，
  首次用工位凭据查收时固定机器。旧版已按名字合并查收且尚未绑定机器的信箱，保留上次查收时已存在的同名组，
  新增的同名信箱需单独绑定。上线前宜为重要信箱预绑定，以防机器抢先登记。签收、完成、发信和署名均不会登记机器。
- 不可以：下执行单（403 `WORKER_TOKEN_NO_RUN`）、任何管理接口和开关 drain（403 `ADMIN_ONLY`）、
  取消或追加别人下的单（403 `NOT_YOUR_TASK`）。
- 下单人：请求里带 `"as": "<会话名>"`（或 `submitter`，只能是字母、数字、`.`、`_`、`-`，最多 40 个，否则 400 `BAD_NAME`），
  记为「会话名@机器」，例如 `C21@示例工位机`（机器没编号时用主机名）；不带则记为 worker 的标签（`示例工位机 W1`）。下单端固定为命令行。
- 吊销设备（`POST /v1/workers/{worker_id}/revoke`）后，这把 token 在 `/v1`、`/mcp`、`/w` 上立刻全部 401，
  这台机器上的会话随之失效。服务器只存 token 的 sha256。

---

### 2.5 执行单的备料（代码和附件）

AI 会话是无人值守的，没有人替它点「允许」。所以取代码、下附件、解压都由 worker 在启动 AI 之前做完，AI 只在任务目录里干活：

```
<工作根>/<任务 id>/
    attachments/         附件（逐个校验 sha256）；压缩包（.tgz .tar.gz .tar .tar.bz2 .tar.xz .zip）另外解开到
    attachments/<名>/    同名目录，原包保留
    repo/                带 repo 的单：仓库在 base_ref 的检出，分支 ar/<任务 id>
    outputs/             AI 要交回的文件
```

- 每台机器对每个仓库留一份常驻镜像（`<工作根>/.mirrors/`），每单开始前只取这一单要用的那个引用；任务的 `repo/` 借用镜像里的对象，不重复下载。任务结束后任务目录（检出和解包）删除，镜像保留。在 worker 的环境文件里写 `AGENT_RUNTIME_REPOS=owner/a,owner/b`，worker 启动时就先把这些仓库的默认分支取好。不写时用服务端在注册 / 心跳回复里给的 `work_repos`（站点的仓库清单：主站默认 `example/roan`，镜像站默认无；旧服务端不给时仍按 `example/roan`）。
- 机器上的 git 要能读这个仓库（凭证助手或 ssh key，由机器的主人配好）。`owner/name` 先试 `https://github.com/`，再试 `git@github.com:`；换别的托管就设 `AGENT_RUNTIME_GIT_BASE`，或在 `repo` 里直接写克隆地址。
- AI 的权限只在任务目录内：读写目录里的文件；在 `repo/` 里 `git status / diff / add / commit / log / show`；跑仓库自带的测试命令（pytest、unittest、npm test、make test、go test、cargo test；可用 `AGENT_RUNTIME_TEST_COMMANDS` 换）。联网、推送、读凭证文件、写目录外都不行。Claude Code 用 worker 为这一单生成的 settings（allow 规则写死任务目录，shell 命令在沙箱里跑）；Codex 用 workspace-write 沙箱，工作目录就是任务目录。
- 结果里多出：`branch`、`commit_sha`（结束时 `repo/` 的 HEAD）、`base_commit`（开始时的提交）；带 `push` 时还有 `push`：`{"pushed": true, "branch", "commit_sha"}`，或 `{"pushed": false, "reason"/"error"}`。执行中 worker 约每 5 分钟把已提交的代码推到本单的 ar/ 分支，推不上时写一条 `push_note` 事件（`text` 是一句话原因，同一原因不重复写，下一轮再试），任务详情的 `push_note` 给出最近一条；它不算执行器的进展，也不是交付凭据。Claude Code 的结果里 `denied` 列出被权限规则拒掉的工具名。
- 各站点在可接单的轮询之间比较剩余空间。工作盘心跳在 180 秒内且余量小于预计检出大小的机器排在最后。没有更合适的轮询时仍可接单，不暂停机器或中断运行中的任务。估算采用近 7 天上报的同项目、同仓库、同检出范围的成功任务目录大小，取最小值以减少构建产物的影响。没有样本时，指定范围、默认稀疏检出、扩展检出分别按 64、256、512 MiB 估算。
- 执行器启动前遇到 `PREP_DISK_FULL`、`ENOSPC` 或磁盘配额不足时，服务端将可迁移任务重新入队，保留 `attempt`，只写重排记录。该任务的 `stops` 按主机记录已尝试的机器，同机其他工位也不再领取这张单。新工位接单后，详情的 `machine_change_note` 显示换机原因及去向。没有可用的其他机器时，最终失败消息列出已尝试的机器。严格指定、本地工作副本和未推送检查点仍受原限制。已启动执行器的任务沿用原处理。旧工位无需新增上报字段。
- 下列备料错误发生时，AI 不会启动：`BAD_REPO`、`REPO_AUTH`（这台机器没有访问该仓库的 git 凭证，或凭证无权限）、`REPO_CLONE_FAILED`、`REPO_FETCH_FAILED`、`BASE_REF_NOT_FOUND`、`PARENT_COMMIT_UNAVAILABLE`（续单取不到父单交付的提交）、`START_MISMATCH`（检出的代码不含父单交付的提交）、`BAD_BASE_REF`、`REPO_CHECKOUT_FAILED`、`ATTACHMENT_UNPACK`（压缩包坏了，或里面的路径想跑到目录外）、`PREP_TIMEOUT`（备料超过上限，`error_msg` 写明停在哪一步）。
- `base_ref` 可以填 7–39 位短提交号：后台服务器有这个仓库的缓存（`AGENT_RUNTIME_GIT_MIRRORS`，不设则为工作目录下的 `.mirrors`）或待合并记录里有这个提交时，派单当场换成 40 位；确定不存在或有歧义时返回 400 `BASE_REF_NOT_FOUND`，不建单；判断不了就原样保留，由工位解析。
- 备料不会无声地挂着：
  - git 一律不等人：不出终端提示、不弹密码窗口、ssh 用批处理模式。机器上存好的凭证照常使用；没有凭证就立刻失败（`REPO_AUTH`），不会等输入。连接中途断流 60 秒即放弃。
  - 新镜像默认取本单基线的完整祖先和目录树（`blob:none`），文件内容按检出范围补齐。任务可直接看历史，按需抓取其他分支并合并。旧浅镜像在空闲时补全，失败时仍按旧边界备料。已有副本保持原状。`AGENT_RUNTIME_GIT_DEPTH` 默认 0，显式设为正数可让新镜像使用指定深度并停用后台补全，完整镜像不会截短。详见[镜像历史与回收](managed-sparse.md#镜像历史与回收)。
  - 备料期间任务状态是 `leased`（/admin 显示「备料中」），worker 每进入一步、且至少每 30 秒上报一条 `prep` 事件：`{"text": "备料中：拉取代码 下载 42%（12.30 MiB，1.20 MiB/s）", "stage", "detail", "elapsed_s", "limit_s"}`；最新一条的 `text` 在任务记录和列表行的 `stage` 里。AI 开始后状态变 `running`，`stage` 清空。
  - 工位收到租约后用单调时钟计时。首次执行器提交启动成功或启动前失败时上报一次 `prep_timing`，任务详情保留本轮的 `launched`、`total_ms`、`steps_ms`。各段互不重复，包含等镜像锁、远端查询、拉取基线、筛选和核对文件、补齐对象、检出、附件、探测、测试环境检查和执行器启动。`started` 仍在工作目录就绪时发送，早于附件处理。
  - 每单仍核对远端访问权、分支和标签。已缓存的基线与所选对象无需再下载。工位只查选中文件的对象号，批量补齐缺失对象，释放镜像锁后在独立目录并行检出文件。各单只读借用镜像对象，索引、分支和新提交留在各自的 `repo/.git`。
  - 整个备料（取代码 + 下附件 + 解包）上限 10 分钟（worker 环境变量 `AGENT_RUNTIME_PREP_TIMEOUT_S`）。到点结束 git，任务以 `PREP_TIMEOUT` 失败，不重排。同一仓库同时只有一单在下载，排在后面的单会显示「等待同一仓库的另一次拉取」，等待也计入上限。等附件下载的时间不计入：只要数据还在到达就不会判失败，也照常续租约。
  - 大附件（一单合计 64 MB 起）下载期间每 10 秒上报进度，`stage` 为「备料中：附件 320 / 1123 MB」，事件另带 `inputs: {done_bytes, total_bytes}`。此时任务可能已是 `running`（`started` 早于附件），`stage` 保留到文件到齐。连接中断后用 Range 从断点续传，连续 6 次没有新数据才以 `ATTACHMENT_DOWNLOAD` 失败，间隔从 1 秒递增到 30 秒。签名链接过期时工位用 `POST /w/tasks/{id}/input-urls {"ids": [...]}`（须是当前租约）换新链接。
  - 下载前先核对磁盘，放不下时立即以 `ATTACHMENT_DISK_FULL` 失败并写明所需和可用空间。
  - 64 MB 起的附件按 sha256 存一份在 `<工作根>/.input-cache/`，同机后续任务直接使用。每个任务得到的是独立副本，改动不影响缓存。缓存由常规清扫回收。
- 只有带 `prep` 能力的 worker（本版起）才会领到 `repo` 写成 `owner/name` 或地址的单、或带 `push` 的单；旧版 worker 领不到，单子等着。`repo` 写成 worker 本机上的目录（以 `/` 或 `~` 开头）仍是原来的做法。

**测试依赖。** 工位在启动前读取仓库的依赖文件。同一指纹已有完整环境时直接复用。否则，在本单的临时目录里为 `python`、`python3`、`pytest` 生成入口，首次调用时才由工位按启动前的清单建环境，或等同机其他任务建好。只提问、未调用这些命令的任务不会安装依赖。

- 读哪些文件：仓库根目录和下一层目录里的 `requirements*.txt` 与 `pyproject.toml`（隐藏目录、`node_modules` 等不读）。`pyproject.toml` 取 `dependencies` 和 test / dev 的 optional-dependencies、dependency-groups，项目本身不安装。`pytest` 一定会有。
- 放在哪：`<工作目录>/.envs/<仓库>-<依赖文件内容的哈希>/`。同一台机器上这个仓库的每一单（用同一个工作目录的每个 worker）共用它，依赖文件不变就不重装；变了才建新的，默认每个仓库只留最新的 2 个（`AGENT_RUNTIME_ENVS_KEEP`）。
- 工位按仓库的 `.python-version` 和 `requires-python` 中的较高要求选择 Python，优先用本机的解释器。uv 可以按版本获取解释器。创建环境和安装依赖前，工位先试写 uv 缓存，原路径断链、磁盘未挂载或不可写时改用 `<工作目录>/.cache/uv`，不改动原链接。找不到 uv 或 uv 失败时，工位用本机符合仓库要求的 Python 3.11 或更高版本重新创建 venv，再用 pip 安装启动前读取的同一份依赖。`AGENT_RUNTIME_PIP_ARGS` 可以加安装参数（如镜像源）。
- 首次调用时按 `AGENT_RUNTIME_PREP_TIMEOUT_S` 重新计时，等待和安装耗时单列在 `test_env.seconds`。是否复用、首次使用和准备结果通过 `prep` 事件上报。未触发时结果中 `test_env.pending` 为真。
- 两种方法都未能提供测试环境时，`test_env.detail` 和首次调用的命令输出会说明各自的原因。普通编程单会提示执行器用带版本号的 Python 在任务目录建独立环境并继续工作。部分依赖缺失但已有 pytest 时仍可测试，未装成的文件名写进事件和结果的 `test_env`（`ok, built, files, failed, detail, python`）。
- 备料不执行任务带来的代码（an earlier change-BOUNDARY）。worker 不在沙箱里，仓库点名的包不是它该信任的代码，所以：
  - worker 从不启动这个环境的解释器：安装时不启动（安装器跑在机器自己的 Python 或 uv 下，用 `--target` 把包放进环境的 site-packages），核对时不启动（装了什么、有没有 pytest，读 `*.dist-info/METADATA`），沿用旧环境时也不启动。第一个启动它的是任务沙箱里的执行器。
  - 所有安装都只装 wheel：不从源码构建，包的 setup 脚本和构建后端不在这里运行。没有 wheel 的包记为没装成。
  - `requirements*.txt` 由 worker 自己读，交给安装器的是 worker 重写的文件，里面只有「名字 [extras] [版本条件] [; 环境标记] [--hash=sha256:…]」。`-r` / `-c` 只跟到检出目录内的普通文件；PyPI 的 `--index-url` 行忽略。出现路径、URL、`-e`、其他选项（索引、find-links、no-binary 等）：这个文件不装并写进 `failed`（`REQ_BAD_LINE`、`REQ_OUTSIDE_REPO`、`REQ_NOT_A_FILE`、`REQ_UNKNOWN_PATH`、`REQ_TOO_BIG`）。`pyproject.toml` 里按路径或 URL 写的依赖同样不交给安装器。
  - 安装器不读项目自己的 pip / uv 配置、不在检出目录里运行、拿不到 worker 的任何 `AGENT_RUNTIME_*` 变量。
  - 环境 `bin` 里的 `pytest` 是 worker 写的两行脚本（`python -m pytest`）；包自带的其他命令行脚本不在 PATH 上。
- `AGENT_RUNTIME_TASK_DEPS=0` 关掉。只管 Python；其他语言的依赖不装。


### 2.6 仓库权限检查

每台终端用自己登录的 GitHub 账号拉代码和推送。关联仓库、保存默认仓库、管理员同意关联申请后，服务端立即让在线终端各做一次只读检查（`git ls-remote`，不克隆），结果写在仓库旁边。检查不影响关联、派单和领单。

- `GET /v1/repo-access?repo=&project=`：看结果。`state`：`checking`、`ok`、`partial`、`denied`、`error`（连不上）、`unchecked`、`offline`；`accounts` 按 GitHub 用户名合并，写明各是几号机。不带 `project` 限管理员。
- `POST /v1/repo-access/recheck {repo, project}`：「重新检查」，管理员或该项目负责人。清掉这个仓库在各终端上的失败记录并马上重查。
- 成功的结果一直保留；没有权限或连不上时每 5 分钟自动再查，查通后马上恢复派单。
- 能接这张单的在线终端都没有权限时，派单直接返回 `status=failed`、`error_code=REPO_AUTH`，`error_msg` 和 `repo_access` 写明三步开通方法，不排队。只有部分终端没有权限时，只派给其他终端。
- worker：`POST /w/repo-checks {worker_id, wait}` 长轮询领取检查（`checks: [{ticket, repo}]`），`POST /w/repo-checks/answer {worker_id, ticket, status, step?, login?}` 回结果。`status`：`ok`、`denied`、`error`；`step` 是没做的一步：`login`、`invite`、`accept`。只上报 GitHub 用户名，不上报 token、邮箱、密钥和 git 输出。能力名 `repo_check`；没有这项能力的旧 worker 照常接单。

## 3. 任务

一张单子就是一条 task。两种：

- **执行单** `kind: "run"`（默认）：由某台 worker 领走，用执行器跑完，结果自动回传。
- **会话单** `kind: "inbox"`：发给一个有名字的会话；worker 永远不会领，由那个会话自己查收、做完、写回执。

### 3.1 提交

```
POST /v1/tasks
→ 201 新建任务，200 追加到已有任务或重放相同幂等键。响应包含任务记录及 created（是否建单）。
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `prompt` | 是 | 指令正文。空白 → 400 `EMPTY_PROMPT` |
| `title` | | 标题；不填取 `prompt` 第一行（前 60 字） |
| `kind` | | `run`（默认）或 `inbox` |
| `target` | 会话单必填 | 会话名：字母、数字、`.` `_` `-`，最长 40 |
| `idempotency_key` | | 幂等键，见 3.4 |
| `continue_from` | | 前序执行单 ID。默认创建同会话续单，沿用原项目、仓库和会话约束。没有仓库的单由派单人用 `pin_worker` 指定过机器时，续单默认只在链上最近一次指定的机器上跑，离线或满位也等它（`pin_source: inherited`，等待原因「沿用原单指定的 X#，等它空出来」）；续单自己写了 `pin_worker` 则以新写的为准。有仓库的单和系统选的机器不沿用 |
| `append_if_active` | | 布尔值，默认 `false`。配合 `continue_from` 使用，自动选择原单追加或新建续单，见 3.4.1 |
| `adapter` | | 执行器：`claude_code` 或 `codex`；不填按派单策略自动选，已绑定的会话继续使用原执行器 |
| `task_type` | | `coding`、`other` 或 `design`（出图，见 3.4.2）。省略时由服务端按仓库、推送参数、标题、正文和有没有图片附件判断，无法判断时取 `coding`。兼容入口也接受 `metadata.task_type`，CLI 用 `--task-type` |
| `session_key` | | 续聊键，见 3.5 |
| `repo`、`base_ref`、`workdir` | | 在哪个仓库 / 基于哪个引用 / 哪个目录下执行。`repo` 写 `owner/name`（GitHub）或克隆地址：worker 在启动 AI 之前把它检出到任务目录的 `repo/`，`base_ref` 是分支、标签或完整提交号，不写就是默认分支（见 2.5） |
| `push` | | 只对带 `repo` 的执行单：`true` = 任务结束后由 worker 把 AI 的提交推到它自己的分支 `ar/<任务 id>`；写分支名 = 推到那个分支。不强推；没有新提交就不推。AI 自己不能推。`true` 时若远端分支因本地历史被改写（amend / rebase / reset）推不上，改推到 `ar/<任务 id>-2`、`-3`…，`result.branch`、`result.push` 和合并记录写实际推上去的分支和提交；写分支名的不换分支 |
| `notify` | | 可选会话名。重试和结束时向该收件箱各投一张回执工单，通过 `check_inbox` 查收。等待回执只进事件表。 |
| `pin_worker` | | 钉机：**只用于必须在那台机器上做的事（读它的文件、看它的屏幕、只有它装了的软件）；只是想优先某台，用 `prefer_worker`。** 写 worker id（`list_workers` 里的 `id`），或机器编号：`示例工位`、`示例工位机`、`3`；一台机器有多个 worker 时默认取第一个，`示例工位机 W2` 指定第二个。不写 = 哪台空闲哪台跑。认不出 → 400 `UNKNOWN_WORKER`（错误信息里列出现有机器）。MCP `submit_task(pin_worker=...)`、`ar.py submit --pin-worker` 同此 |
| `pin_strict` | | 可选布尔值，配合 `pin_worker`。不传时按类型：编程单（`task_type=coding` 且有 `repo`）缺省不严格——指定机器掉线超过 2 分钟，或工位已满且等了超过 2 分钟，同时有同操作系统、能力检查（needs、仓库权限、引擎环境等现有领单条件）全部通过且有空位的机器时，自动放开为任意机器（只在同操作系统内，例如 macOS 只放开给 macOS）；已经在指定机器上跑过的单，有已推送的保存点（`stops` 里 `published=true` 的 `commit_sha` 或已有的交付分支）2 分钟后放开并从最近保存点续做，没有保存点 10 分钟后才放开。其他单（只读检查、导出本机文件等）缺省严格，只在那台做。显式 `true` / `false` 以显式为准。放开时写任务时间线并用回执通知派单人，原指定机器号保留在 `pin_original` / `pin_original_label` |
| `prefer_worker` | | 可选，写法与 `pin_worker` 相同（worker id 或机器编号）。优先这台机器；它有空就给它，3 秒内没接走就给任何能做的机器。不能与 `pin_worker`（或 `worker_id`）同时传 → 400 `PIN_PREFER_CONFLICT` |
| `prefer` | | 省略时按任务类别的调度策略执行。可传 `subscription`（订阅优先）、`claude_code` 或 `codex`。默认策略下，执行器偏好仅调整订阅内部和中转内部的顺序，不会跳过其他可用的订阅账号。排队规则由策略决定。其他值返回 400 `BAD_PREFER`。MCP `submit_task(prefer=...)` 和 `ar.py submit --prefer` 同此。任务记录中的 `adapter` 是最终使用的执行器。 |
| `worker_id` | | 同 `pin_worker`（旧名，/admin 的「发给谁」用它）；两个都给时以 `pin_worker` 为准 |
| `priority` | | 数字越小越先，默认 5 |
| `max_attempts` | | worker 失联等中断后最多重排到第几次，默认 2（见 3.3.1） |
| `timeout_s` | | 只对执行单：运行提醒阈值，单位秒，默认 `0` 关闭。只提示，不停单、不重跑。超出范围 → 400 `BAD_TIMEOUT` |
| `idle_timeout_s` | | 只对执行单：无进展提醒阈值，单位秒，默认 `0` 关闭。只提示，不停单、不重跑 |
| `submitter` | | 下单人名字。用接入方 Key 时以 Key 的名字为准 |
| `client` | | 下单端：`desktop` / `cli` / `program`。不填按入口推断（MCP → desktop，`ar.py` → cli，其余 → program） |
| `client_app` | | 应用名（最长 40），显示在下单人后面的括号里 |
| `attachments` | | 已上传文件的 id 列表（同一个 `draft_id`），见 3.6 |
| `project` | | 个人密钥可用项目多于一个时必填。签发给本人的密钥默认使用默认项目（绑定项目），可点名本人有权限的其他项目，无权项目返回 403 `PROJECT_FORBIDDEN` 并列出可用项目；项目共享连接器密钥只能进所属项目，指定其他项目返回 400 `PROJECT_MISMATCH`。网页登录成员只能选择有权限的项目。 |
| `session` | | 只对执行单：project 里的一个项目会话（名字，或 `<project>/<名字>`），在它的机器和执行器上续聊。不能同时带 `session_key`、`pin_worker`、`worker_id` |

会话单不能带 `adapter`、`repo`、`base_ref`、`workdir`、`session_key`、`worker_id`、`pin_worker`、`prefer_worker`、`pin_strict`、`prefer`（400 `BAD_INBOX_TASK`）。
请求里不认识的字段会被忽略。

#### 派单回执

派单后用 `list_events` 取回执，不必逐张 `get_task_result`。每次会话开始和每次巡检调一次。
下单返回的 `queue_position` 从 1 开始，按优先级和提交顺序计算。实际领取还受工位、保底和会话限制。
`expect` 为钉住的 worker id 或「任意可用机器」。

- `GET /v1/events?since=0&limit=200` 按 `seq` 升序返回 `events`、下一页游标 `next`、已确认位置 `acked` 和未确认总数 `unacked`。只返回大于游标的记录。每页最多 1000 条。管理员可加 `client_id` 指定接入方。
- 省略 `since` 从当前 Key 的上次确认位置开始。读完并处理后再 `POST /v1/events/ack`，请求体如 `{"seq":123}`。同一把 Key 共用确认位置，只会前进。只读会话应自行保存 `next` 并在下次作为 `since` 传入。
- 任务列表和详情里，失败的单带 `failure`（`code`、中文原因 `text`、下一步 `next`、`neutral`）和 `failure_unread`。对照表只有一张：`server/fail_reasons.py`，查不到的码 `text` 就是原码。`neutral=true` 表示执行器正常结束但没有代码改动，页面显示「未交付改动」，`status` 仍是 `failed`。
- `POST /v1/tasks/{id}/failure-read` 只标记这一张失败单已看：派单人打开详情时由网页调用；管理员点「已处理」时带 `{"handled":true}`。它不移动按 Key 的确认位置；二者任一满足，`failure_unread` 就是 false。`receipt_unacked` 仍只看按 Key 的确认位置。
- 每条含 `seq`、`ts`、`task_id`、`title`、`type`。任务回执有 `accepted`、`waiting`（每 5 分钟）、`started`、`retry`、`finished`。重试入队时尚未确定的 `to_worker` 显示「待分配」，再次领取时由 `started.worker_id` 告知，重读重试记录也能看到实际机器。收件箱保存投递时的内容。失败的 `last_output` 最多 50 行。
- `started` 和 `finished` 按任务记录返回 `policy_version`、`policy_selected`（执行器和账号类型）、`first_choice_unavailable`（首选是否不可用）及首选不可用时的 `first_choice_reason`。缺少记录的字段省略。
- 保存或回滚派单策略时，每个未吊销的接入方收到一条 `policy_changed`，其 `task_id` 为空字符串。回执含 `version`、`modified_by`、`modified_at` 和 `descriptions`，后者按 `coding`、`other` 列出接入方所属项目生效的说明。

### 3.2 任务记录

`GET /v1/tasks/{id}` 返回完整记录（含 `prompt`、`result`、`attachments`）；`GET /v1/tasks` 返回轻量行（不含 `prompt` / `result`）。

主要字段：`id`（`t_` + 16 位十六进制）、`title`、`prompt`、`kind`、`target`、`status`、`adapter`、`session_key`、
`priority`、`attempt`、`max_attempts`、`worker_id`、`worker_label`、`pin_worker`、`pin_label`、`pin_strict`、`pin_original`、`pin_original_label`、`pin_os`、`prefer_worker`、`prefer_worker_label`、`pin_source`（仅详情和派单返回：`user` 派单人指定 / `inherited` 沿用原单指定 / `system` 系统选择）、`source`（入口：`admin` / `cli` / `mcp` / `api`）、
`submitter`、`client`、`client_app`、`client_label`、`created_at`、`started_at`、`finished_at`、`result`、`error_code`、`error_msg`。

`result`：执行单是 `{final_text, branch, commit_sha, exit_code, ...}`；会话单是 `{"receipt": "回执全文"}`。

`exec_model`（可选字段，详情 `GET /v1/tasks/{id}` 与结果 `GET /v1/tasks/{id}/result` 相同；收件单为 null）：
任务实际运行模型的受限投影，只来自执行器自己的结构化事件，不含原始事件、响应正文、命令、凭据或原生会话 ID。
`state`：`pending`（尚未领取）| `reported` | `unreported`（未上报，不用请求或配置补齐）；`models`：当前这次领取已确认的模型名
（`state=unreported` 时为空）；`adapter`；`current`：当前/结束那次领取在 `attempts` 里的下标（没有记录时为 null）；
`attempts[]`：按领取顺序的 `{adapter, models}`。Codex 另有 `confirmation`（`reported` | `unreported`）、`reasoning_effort`、
`effort_state`（`reported` | `unreported`）、`configured`、`requested`、`reported`。
核验以 `reported` 里同一条记录的 `model`、`reasoning_effort`、`source`、`at`、`executor_lease` 为准（`confirmation=reported`
表示最近一次 reported 观测带模型）。`requested` 里的 `worker.launch` 仅记录工位启动 CLI 时传入的选项；`configured`（启动/初始化
事件里的名称）与 `requested` 都不作确认或计费依据；`models`/`state` 为兼容旧版保留。缺字段即未上报。旧版 worker 不发送
`executor_lease`，其 Codex 完成事件不会成为 `reported` 确认，只有旧版启动事件名进入 `models`（不含推理强度）。
Codex 的 `reported` 按编号批次（`usage_batch` 序号）顺序排列：迟到的较小编号批次插在对应位置，不会成为最后一项或改变
`models`/`reasoning_effort`/机器 latest；恢复报文与重复报文不重复计数。

### 3.3 状态机

执行单：

```
queued ──领单──▶ leased ──开始执行──▶ running ──▶ succeeded
   ▲                │                    │   └──▶ failed
   └── 租约过期（attempt+1，未到 max_attempts）──┘
任何未结束状态 ──取消──▶ cancelled
```

- `leased` / `running` 期间 worker 要按时续租；没续上，任务回到 `queued` 且 `attempt+1`；
  到了 `max_attempts` 就 `failed`，`error_code: LEASE_EXPIRED`。
- 终态：`succeeded`、`failed`、`cancelled`。取消后 `error_code: CANCELLED`；对已结束的任务再取消无变化。

#### 升级与停机维护

版本落后不影响派单。调度服务通过注册和心跳回复提供 `code`、`package` 和 `release_version`。工位有待升级目标时上报 `upgrade_pending`。升级不交还、迁移或重试任务，也不设置排空期限。

**安装与接管**

- Git 工位跟随 `code`。只改服务端时，`git_in_place` 在忙时也能记下新提交。运行时比对范围为 `ar.py`、`worker/`、`adapters/`、`common/` 和 `deploy/requirements-worker.txt`。有未暂存的本地改动时仍报 `upgrade_blocked`。设置 `AGENT_RUNTIME_AUTO_UPGRADE=0` 可关闭自动升级。
- 包安装开启 `AGENT_RUNTIME_AUTO_UPGRADE=1` 后跟随 `package.sha256`。使用工位令牌下载 `/install/worker.tar.gz`，核对摘要、文件类型和路径白名单。Git 检出不使用包更新。
- 完全空闲时直接更新安装根目录，工位退出后入口进程用 `os.execv` 接着跑新代码，进程号不变（没有这个能力的旧入口随工位退出，由服务管理器重启），入口因此一起换新。运行目录是 `.ar-runtimes/r-…` 时同样更新安装根目录，并把选择改回它；安装根目录有本机改动而运行目录干净时，改走并行交接。
- 空闲升级先试启动，再切换。新版在旁边单独备好（依赖不同时装进独立虚拟环境），用本机解释器载入 `ar.py`、`worker.main`、`worker.supervisor`、`worker.handover` 和 `adapters` 全部模块，期间照常接单。不通过就不切换，报 `upgrade_error.code=UPGRADE_START_FAILED`，10 分钟后重试。切换前把旧版代码留在 `.ar-runtimes/previous/`（Git 工位另有 `refs/ar-runtime/previous`），直到新版第一次心跳成功。新版连续启动 3 次都没有心跳，或起来后 180 秒没有心跳而主站 `/healthz` 是通的，自动退回旧版。启动次数由 `ar.py` 在载入新版其他代码之前，用留着的旧版 `worker/trial.py` 来数，因此入口程序本身坏了也能退回。退回后同一目标不再尝试，报 `upgrade_wait=rolled_back`、`upgrade_error={code: UPGRADE_ROLLED_BACK, version}`，有更新的目标才再升级。记录在 `.ar-runtimes/trial.json`、`refused.json`。从没有此功能的旧版升上来的那一次不受保护。
- 仅手动启动且没有进程管理器时，没有这个能力的旧入口在空闲升级退出后需再次运行。
- 忙时原 worker 继续领单并在安装根目录的 `.ar-runtimes/r-<随机编号>/` 准备候选版本。Git 使用独立的 detached worktree，与原仓库共享对象，独立 HEAD、索引和运行文件。包使用独立解包目录。依赖与入口版本不同时创建独立虚拟环境。导入检查通过后，候选进程按相同主机名、工位名及令牌注册，核对原 `worker_id` 并取得成功心跳。
- 原进程收完在途领单响应后交出领单权。新进程接收旧单占位和目录清单后开始领单。旧进程保留原执行器、工作区及 `worker_id/attempt/leased_at`，直到备料、续租、追加、推送、上传、回执及收尾均结束。新进程接单后第一次心跳成功，交接即告结束：旧进程转入收尾，只保留续租、上报、追加和本单进程的看护，停掉探测、清理、用量回填等后台循环，做完手上的单自行退出，跳过 `/w/offline`。该接口会退回同一工位的全部任务。
- `ar.py worker` 的入口进程只负责监督：一个领单的 worker，加上收尾中的旧代。收尾多久都不挡下一次升级。总代数上限为 `AGENT_RUNTIME_UPGRADE_GENERATIONS`（默认 4，最小 2），到上限时不再启动候选，上报 `upgrade_wait=generations_full`，任何一代退出后立即继续；连续满 30 分钟仍无一代退出时，为新版本多放行一代（最多上限加 1），在跑的任务照常跑完。此时领单进程若意外退出，入口会复用腾出的位置，保留所有收尾中的进程。Linux systemd 的 `KillMode=mixed` 和 macOS launchd 的 `KeepAlive` 都继续跟踪原入口 PID，无须切换 unit、卸载 LaunchAgent 或重启机器。交接时原子替换 `.ar-runtimes/current`。服务重启、开机自启和手动再次调用原入口时均读取该记录。手动启动本身不配置开机自启。
- 自定义启动脚本若直接调用 `Worker.run()`，会绕过 supervisor。没有交接通道且仍有任务时，工位上报 `upgrade_wait=no_control`，继续接单并等自然空闲后更新运行时。排查时应核对服务管理器实际执行的入口和进程父子关系。服务端仍识别旧工位的 `busy`。
- 有本机限制的工位同样使用 `ar.py worker`。同时能接几张只看后台「终端池」里设的工位数（`slot_total`），交接和收尾期间各代合计占用。本机的 `AGENT_RUNTIME_SLOT_CAP` 已停用，只在后台提示：新版注册和心跳明确传 `slot_cap=null`，另用 `slot_cap_hint` 告诉管理员本机设置已忽略。旧版仍按上报的有效上限计。Linux 工位还可用 `AGENT_RUNTIME_CGROUP_PAUSE_MB` 和 `AGENT_RUNTIME_CGROUP_RESUME_MB` 控制新领单。领单权转移时一并传递暂停状态。详见本机限制与 示例工位 切换步骤。
- 镜像预热、自检和能力安装不占任务名额。有交接通道时，工位可在这些操作进行期间启动候选版本并交出领单权。旧进程仍在写能力状态时，新进程先接单，等旧进程完成写入或退出后再自检。需要原地升级时，同一升级目标为后台操作最多等 60 秒，期间上报 `upgrade_wait=onboarding`。重试不延长等待，到期仍会核对在跑的任务、清理和磁盘余量。
- 各代共用一个工位编号。单一领单进程按各代合计的 `running` 检查 `slot_total` 并上报 `lease_state`。服务端沿用同一工位及主机的租约账本，统一计算各执行器工位、实测余量及新单的内存预留、重任务名额。交接期间仅更新待升级目标，交接结束后立即处理最新目标，不等旧代退出。

**目录与故障处理**

- 入口独占同名工位的进程状态锁，所有子进程继承同一个已锁描述符。每代占一个 slot，取最小空闲号，各写各的进程与 guard 记录：slot 0 是状态目录，slot 1 是 `.handover/`，slot n 是 `.handover-n/`。冷启动清理所有 slot 的遗留记录。领单方意外退出而旧代还在收尾时不走冷启动，入口用同一版本再起一个领单方，由它先收拾死掉那一代的 slot。待升级目标只差清理时，不再开始新的清理，正在跑的自动清理在下一个安全点（两个目录之间，不打断删除）停下，剩下的在交接后接着做；人工要求的清理先等满 `AGENT_RUNTIME_UPGRADE_CLEANUP_WAIT_SECONDS` 再停，预览和人工确认的删除不打断。清理最多让一个等待限时，之后轮到清理，如此交替；升级退避、代数已满或升级缺空间时清理照常。申请候选进程前先确认没有清理在跑，此后到交接结束不启动新的清理，期间的清理请求由交接后的领单方立即补做。只有领单方执行后续磁盘清理和 guard 扫描，保护各代的任务、会话、恢复来源和临时目录。镜像写入跨进程互斥，临时目录登记表也使用文件锁。
- 入口与 worker 之间的消息只加不改。`boot` 带 `generations` 表示入口能容纳多代，worker 据此始终上报快照；入口把其余各代合并成一份快照转发，`held` 是真正占着的目录（较新一代仅在等待的目录不算）。旧入口配新 worker、新入口配旧 worker 都按原来「两代」的方式工作。
- 并行交接不更换入口程序。交接后工位从 `.ar-runtimes/r-…` 运行时，由领单的工位进程负责补上：没有在跑的单、也没有别的代时，先用安装根目录的解释器装好依赖并试载入，再把安装根目录换成当前版本、选回它，然后走「升级后重启」的退出路径。新入口用 `os.execv` 接着跑新代码（进程号不变），旧入口随工位一起退出，由 systemd 的 `Restart=always` 或 launchd 的 `KeepAlive` 用新的 `ar.py` 拉起。同样受「第一次心跳前保留上一版」保护，没换成的一小时后再试；安装根目录有本机改动时不动。一直等不到空闲、落后超过 24 小时，上报 `supervisor_version` 和 `supervisor_pending=true`，终端池写「外层程序 0.5.x，等空闲时自动换新」；不为此停单或减工位。
- 在原机恢复会话时沿用原工作根和原生会话 ID。与上一轮共用目录的任务先等原进程收尾。工作台仍核对 `.wb-owners`、`wb_output_isolation` 与 `wb_previous`，匹配后才允许引用上轮归档，旧文件不会自动算作本轮成果。
- 待启动时上报 `upgrade_wait=handover_pending`，第一次尝试上报 `handover_first`，重试中的交接上报 `handover`。下载或预检失败报 `upgrade_wait=fetch_failed` 和 `UPGRADE_PREFLIGHT_FAILED`，同样计数和退避。启动或校验失败（启动限时 90 秒）报 `upgrade_error.code=UPGRADE_START_FAILED`。新进程已就绪、旧进程未在限时内交出领单权报 `UPGRADE_SWITCH_TIMEOUT`，限时 90 秒，旧进程持续报告正在清理时可延长，总计不超过 `AGENT_RUNTIME_UPGRADE_CLEANUP_WAIT_SECONDS`（默认 900 秒）。交接观察期心跳异常或超过 90 秒没有成功心跳报 `UPGRADE_HEARTBEAT_FAILED`。等待限时用完后再过 90 秒清理仍未停下，报 `UPGRADE_CLEANUP_TIMEOUT`，不启动候选。四者均报 `upgrade_wait=handover_failed`，原版本恢复领单，已被新进程领到的任务仍由新进程处理完。错误只传固定码。同一目标从 10 分钟开始退避，最长 1 小时，每次失败都写一行日志（第几次、原因、多久后重试）。`upgrade_error` 另带 `attempt`（失败的是第几次尝试）和 `trying`（下一次是否已在进行）。失败的候选仍在退出时不算重试。过期目标的失败不影响新目标。次数存 `.ar-runtimes/attempts.json`，同版本换进程后接着数，换目标后重新数。新目标单独处理。交接保护覆盖正常进程和可响应交接指令的心跳失败，整机断电、执行器崩溃等仍按原有租约规则处理。

**工位程序失联时自己恢复**

- 领单方每次心跳成功向入口发 `beat`，另外每 15 秒发一次 `alive`，证明事件循环还在转。超过 180 秒没有成功心跳时，入口用自己的短连接（不带令牌，5 秒超时）访问主站 `/healthz`。不通说明是网络或主站的问题，只继续等；主站恢复后先给原进程 60 秒自己恢复心跳。
- 主站是通的，就用同一版本再起一代，走正常交接接手，旧代继续做手上的单。旧代 60 秒内不让出（通常是事件循环卡死）时，接单权仍交给新代，旧代转入收尾。入口不会结束它；它醒来后先向入口核对控制消息，再决定能否领单，因此不会再领单。旧代正在清理并持续上报时，等待可延长，上限与升级交接相同。
- 同一台一小时最多自恢复 3 次，相邻两次至少间隔 5、10、20 分钟。已到代数上限时不恢复，等任一代退出。每次写一行 `handover:` 日志。恢复失败不记为升级失败。
- 恢复后新代立即重新注册，带 `self_recovered: {count, last_at, code}`，`code` 只有 `heartbeat_silent`、`loop_stuck`。次数记在状态目录的 `recovered-<工位名>.json`，服务重启后继续累计。服务端存入 `workers.admission`，`GET /v1/workers` 返回 `self_recovered`。
- `GET /v1/workers` 的每个工位另有 `request_age_s`（距最近一次已认证 `/w/*` 请求的秒数，含续约、上报等；没有或已主动下线为 `null`）和 `contact_state`：`online`；`lost` 为心跳已断但 600 秒内还有其他已认证请求，页面写「工位程序失联，机器可能还开着」；`offline` 为连续 600 秒没有任何请求、已主动下线或已吊销。`GET /v1/slots` 的每台机器也有 `contact_state`。`status`、`online`、`heartbeat_age_s` 含义不变。请求时间记在服务端内存里，重启后从下一次请求重新计。
- 静默从进程启动那一刻起算，刚注册就卡死也会被接手。还没注册就卡死的进程手上没有单、也没有身份可交接，入口结束它并由服务管理器重新拉起；只是注册不上（事件循环还在转）时继续等。
- 每次心跳带 `self: {rss_mb, fds, sockets, close_wait, tasks, threads, age_s}`，是领单进程自己的占用：内存 MB、句柄、套接字、CLOSE-WAIT 连接、asyncio 任务、线程、已运行秒数。Linux 每 15 秒读一次 `/proc/self`，macOS 每 60 秒用 `/dev/fd`、`ps`、`lsof`；读不到的项为 `null`，不影响心跳。服务端存最近一次和 24 小时内每小时的最大值（表 `worker_self`），变化超过 10%（并达到几个单位）、换了进程或满 10 分钟才写库。`GET /v1/workers` 返回 `self`，另带 `at` 和 `hours`；旧版工位为 `null`。
- 领单方满足下面任一条件，就用同一版本换一个新进程：再起一代，走正常交接，旧代做完手上的单再退出，不计入升级或自恢复。环境变量填 0 关闭该项。

  | 原因码（写日志） | 条件 | 环境变量 |
  |---|---|---|
  | `recycle_sockets` | CLOSE-WAIT 超过 20 且持续 2 分钟 | `AGENT_RUNTIME_RECYCLE_CLOSE_WAIT` |
  | `recycle_fds` | 句柄超过 600 | `AGENT_RUNTIME_RECYCLE_FDS` |
  | `recycle_rss` | 内存超过 500 MB | `AGENT_RUNTIME_RECYCLE_RSS_MB` |
  | `recycle_tasks` | asyncio 任务超过 3000 | `AGENT_RUNTIME_RECYCLE_TASKS` |
  | `recycle_age` | 运行满 12 小时 | `AGENT_RUNTIME_RECYCLE_HOURS` |

  同一原因一小时内只换一次。已到代数上限时不换，只写一行日志，数字照常上报。停机维护时不换。各种原因都给新版本留一个代数名额，有待升级目标时最多先让 2 小时。`recycle_age` 不急：正在清理或自检时也最多再等 2 小时。入口进程本身不换。
- 收尾中的旧代也发 `alive`。30 分钟没有任何上报、手上又没有单的旧代，由入口结束，名额让出。手上有单时，领单方先带着每张单的 `attempt`、`leased_at` 问 `POST /w/tasks/held`（只读，返回 `{held: [id]}`）；服务端仍算它的，绝不结束；全部已结束或改派才结束。问不到、旧版服务端或不会这样上报的旧版进程，一律不动。结束后领单方先清掉它留下的执行器，这个位置才再用。
- Linux 和 macOS 走同一套代码。不发 `alive` 的旧版工位（没有 `worker/generations.py`）不参与判断。

**首次过渡**

0.5.9、0.5.12 和 0.5.15 等旧进程仍需要一次空闲。旧版 `git_in_place` 遇到运行时变化只做预检，忙时禁止覆盖文件。已加载的 Python 代码也没有交接通道。强开同名进程会撞状态锁，另起工位编号会破坏会话和容量约束。

1. 先确认目标已发布、其他机器有余量、本机升级空间足够且没有本地改动。逐台操作，从 `GET /v1/workers` 确认该机工位的 `slot_aware=true`，从 `GET /v1/slots` 记下目标主机每种执行器的原配置。忽略服务端工位数的旧进程只能另等自然空闲。
2. 管理员对该主机的每种执行器调用 `PUT /v1/slots/{host}/{adapter}`，请求体为 `{"slots":0}`。仅暂停该机新分配。在跑的单照常续租到完成，没有维护超时。钉机和绑定会话的新单在队列等待，其他工位继续服务。
3. 等最后一单回执后旧进程自行空闲升级。手动启动的工位等旧进程自行退出后再运行原入口。确认原工位号以目标版本重新注册、心跳正常，再逐项恢复原工位数，核对领单后再处理下一台。若升级卡住，先恢复配置、核对磁盘和 `upgrade_error`。不要使用有超时交还的停机维护来制造空闲，也不要杀进程或删除状态文件。

**空间与维护**

- 升级所需空间：注册和心跳回复的 `package` 可选带 `size`、`unpacked_size`（字节），工位按「下载包 + 解包后」「下载包的 3 倍」「200 MiB」三者取大。拿不到包大小（git 检出的工位、旧服务端）时用 1 GiB。`AGENT_RUNTIME_UPGRADE_MIN_FREE_MB`（MiB）设了就以它为准。
- 空间不够时工位立即跑一次本机清理（含深度清理各级，删除规则不变），清完重新判断；每个目标版本一次，若那次是在有单时跑的，空闲后再跑一次。
- 仍不够时，注册和心跳可选带 `upgrade_error: {code: "UPGRADE_DISK_SHORT", need_mb, free_mb}`（不带路径）。`GET /v1/workers` 和 `list_workers` 新增 `upgrade_error`（多一个 `label`；旧工位只报 `low_disk` 时数字为 null）、`version_behind`、`behind_since`、`behind_hint`。`behind_hint` 在落后超过 2 小时且在线空闲时给出，只提示，不影响派单。
- 旧 worker（注册时不带 `idle_upgrade` 特性，即 0.4.0 和此前的 0.4.1）一看到新版本就会自己停止领单，所以它有任务时调度服务在注册/心跳回复里不给新版本（`package`/`code` 为 null），空闲时才给，它随即升级。
- 只有管理员显式下达「停机维护」才排空：`ar.py maintenance <worker_id> on|off|status`（`PUT /v1/workers/{id}/maintenance`，记在库里，服务端重启不丢）。维护中该 worker 不领新单，等现有任务完成，上限 `AGENT_RUNTIME_UPGRADE_DRAIN_SECONDS`（默认 1800 秒）。默认不触发。
- 维护到期后按 `WORKER_UPGRADE` 交还任务（只在显式停机维护时出现）。正常停机交还记录为 `WORKER_STOPPING`，执行器被外部终止（退出码 -15、143、-9 或 137）记为 `AGENT_SIGTERM`。同一任务按原因分别计数，`AGENT_SIGTERM` 前 2 次、`WORKER_UPGRADE` 和 `WORKER_STOPPING` 各前 5 次不增加 `attempt`。超出对应上限后，每次增加 1，达到 `max_attempts` 时任务失败。重排沿用租约过期的主机避让逻辑，不累计机器掉线次数。仍遵守钉机、会话绑定和 `no_auto_retry` 人工确认限制。有未推送的 Git 检查点时优先由原 worker 续做。
- 测试使用独立的工作目录和状态目录，避免把在跑的生产进程当作上次遗留进程。

#### 3.3.1 执行提醒与中断

`timeout_s` 从本轮领取开始计时，`idle_timeout_s` 从本轮领取或最近进展事件中较晚的时间开始计时。
两项都以秒为单位，接受 0 到 604800，默认 0 关闭。派单值保存在任务记录里。每次领单下发的两项都为 0，旧工位也适用。

超过阈值后，任务详情的 `stall.limit_warning` 会显示“已运行超过设定的 60 分钟”等提示。
如果同时满足疑似卡住的判定条件，已有的停滞提醒也会带上提示。超过阈值本身不触发停单、改派或重试，不影响外部 HTTP 请求超时、租约到期、设备离线和取消。

- 遇到额度用尽、模型限额或服务方故障，受管仓库按本单的推送授权和交付分支保全进度。工位先检查凭证、大小及排除项，把未提交的改动做成半成品提交，再连同本地提交一起推送。检查点的 `push` 事件带 `checkpoint=true`，不算交付，不进入待合并。
  服务端核对本次租约的推送事件和停止回执，在 `stops` 记录 `published`、`commit_sha` 和已核实的分支。新工位按原派单策略领取，用该提交作为 `base_ref` 并开启新会话。服务方故障每单最多改派 3 次。
  未能发布或核验的改动仍由原机恢复，排队原因列出失败类别。旧工位只报本地进度时沿用原规则。任务结束后，旧工位按本机的检查点回执核对清理资格。
- 无仓库的执行任务在工位领单时声明 `work_snapshot_v1`。执行器运行期间，每 300 秒在后台检查一次工作文件。工位遇到额度用尽、模型限额或服务方故障时，在停止回执前再检查一次。失联时使用最近一次上传成功的版本，首次检查前失联可能没有可接手的文件。执行器启动前，工位在 `.state/snapshot-pending/` 写下保护标记，记录任务号和相对目录，完成回执确认后删除。工位被终止、回执稍后补交、回执未被采纳或任务在别处结束时，标记会留下。补交成功后、回执未被采纳时和每轮清理开始时，工位都会重新核对标记。
  - 进度包包含工作文件和 `outputs/` 里的半成品。未改动的输入附件和解压原件、历史材料、渲染临时目录、依赖、虚拟环境、缓存、日志、链接和凭据文件均排除。在附件目录原地修改或新增的文件随包带走。按路径、可执行标记和 SHA-256 判断变化，未变更时不打包或上传文件。自述和命令摘要可以单独更新。ZIP 压缩级别为 1，压缩前和压缩后均不超过 200 MiB。超限先按大小舍弃构建目录等可再生成的文件，再从大到小舍弃其余文件。最多保留 5 万个文件，舍弃记录最多 100 项，超过时末项是余数。
  - `POST /w/tasks/{id}/snapshot` 使用工位认证和本次领单的 `worker_id`、`attempt`、`leased_at`、`executor_lease` 与 `progress_proof`。上传使用 `prepare` 签发的短期 PUT 地址。服务端在 `commit` 校验存储大小并重新核对租约后替换旧包。删除所有工作文件时用 `clear` 清除旧包。各站使用自己的对象存储范围，路径为 `work-snapshots/{task_id}/{随机号}.zip`，不进入附件、产物和下载列表。
  - 只有本单后续的有效租约才能请求 `download`。服务端转发文件流，工位核验字节数、SHA-256、包内路径和文件类型，在临时目录解压成功后放入工作目录，再在提示词前追加续做说明。只允许替换本轮刚备好的输入副本，不会覆盖其他同名文件。下载、校验或还原失败时按原流程启动，`report` 回报结果，启动和结束回执的 `snapshot_note` 写明原因。
  - 任务详情的 `machine_change_note` 按主机变化列出换机次数和原因。无仓库单每条 `stops` 中的 `snapshot_at` 表示当时可用包的保存时间（无包为 null），`resumed` 仅在下一次领取已确认还原后为 true。超限舍弃的文件记在 `snapshot_dropped`。任务成功立即删除包，取消或失败的保留 3 天，到期由清理循环删除。存储暂时不可用时下次重试。
- 一般停止之后：`attempt+1`，任务回到 `queued`，**优先换一台机器**：只要有别的在线 worker 能接，就不再派给刚停过它的那台；
  没有别的机器能接时，原机器可以再跑一次。本单明确指定机器、绑定命名会话或依赖未发布本地改动时仍保留绑定。到了 `max_attempts` 就 `failed`，
  `error_code` 是最后一次的原因。
- 内存告急时，worker 可通过 `/w/tasks/{id}/complete` 上报 `failed`、`MEM_PRESSURE`（见 4.2）。同一单前两次内存停单不增加
  `attempt`，第三次起正常计数。重排优先避开刚停单的主机，仍遵守钉机和会话绑定。内存停单不计入租约过期次数。
  标有 `no_auto_retry` 的单即使第一次内存停单也直接 `failed`，错误码为 `NEEDS_CONFIRM`，由人确认后再决定是否重跑。
- 租约过期（`LEASE_EXPIRED`）时，`stops` 另记当时的 `host`。重排时优先换主机，同一主机的其他 worker 也要避让。
  只有其他主机都没有可接该单的空闲工位，原主机才可接回。钉机、会话绑定和暂停接单的限制仍生效。
- worker 日志记录每次续约的时间、任务、结果和耗时。失败时记录 HTTP 状态或异常类型、可用内存、工作盘余量和 agent 是否还在。
  终端池按主机显示最近一次成功续约时间。有在跑的任务时，从最早一张在跑任务的领取时间和最近续约时间中取较晚值，超过半个租期标黄。
- 同一主机 30 分钟内第二次租约过期时暂停接新单，向默认项目 Operations 收件箱发一条告警（Operations 已停用时转管理员）。
  暂停期间在跑任务照常续约。无在跑任务时，worker 收到心跳回复中的 `lease_probe` 后向 `POST /w/renew-probe`
  发送 `worker_id`。空闲探测只计入恢复时间，不更新任务续约时间。普通心跳不计入恢复时间。
  持续成功 30 分钟自动恢复，间隔超过半个租期或再次过期则重新计时。管理员可在终端池展开机器点击“恢复接单”
  （`POST /v1/machines/{host}/resume-leases`）。恢复后重新累计过期次数，不改变终端池权限或凭据。
- 任务记录里的 `stops` 是每次停止的记录：`attempt`、`worker_id`、`worker_label`、`reason`（`RUN_TIMEOUT` / `NO_PROGRESS` /
  `LEASE_EXPIRED` / `MEM_PRESSURE`）、`detail`、`by`（`worker` 或 `server`）、`at`、`last_output_at`。后来成功了，之前的记录也还在。
  `NO_PROGRESS` 的记录另有 `idle_timeout_s`（这次用的时限）和 worker 上报的 `last_process`（`name`、`cmdline`、`pid`、`cpu_s`），
  重试回执（`retry`）和最终失败回执里也带这两项。
- `last_output_at`：这张单的 worker 最后一次上报进展事件的时间（不含 `mem`，每次领单清空）。在任务记录、`GET /v1/tasks` 的每一行和
  `GET /v1/tasks/{id}/events/recent` 的返回里都有，巡检可以直接用它判断一张 `running` 的单子多久没动静。

会话单：

```
queued（未收） ──ack──▶ running（在办） ──done + 回执──▶ succeeded（已完成）
queued ──done + 回执──▶ succeeded          （收到和做完一步到位）
queued / running ──取消──▶ cancelled
```

- `ack` 对已是 `running` 的单子无变化（`changed: false`）；`done` 用同一份回执重复提交无变化。
- 对已完成的单子换一份回执 `done`：409 `ALREADY_DONE`；其余不允许的转换：409 `INVALID_TRANSITION`。

#### 3.3.2 没人收的会话单

会话单发出 20 分钟（`AGENT_RUNTIME_TICKET_OVERDUE_S`）还没有被 `ack`，就标记为超时未收：任务记录里 `overdue: true`、
`overdue_at` 有时间，事件流里有一条 `overdue`。状态仍是 `queued`，会话之后照常可以收；收了就不再算超时。

- 筛出来：`GET /v1/tasks?overdue=true`；`GET /v1/inbox` 里每个会话有 `overdue`（几张超时未收）。
- 下单人（或管理员）可以把一张还没被收的会话单改投：

```
POST /v1/tasks/{id}/redirect   {"target": "<另一个会话名>"}        改投给另一个会话
POST /v1/tasks/{id}/redirect   {"to_run": true, "adapter": "…"}   转成执行单（adapter 可不填）
```

- 改投给另一个会话：单子 id 不变，`target` 换成新的，20 分钟重新算，事件 `redirected`。
- 转成执行单：任务的 `kind` 不可更改，所以原会话单被关闭（`cancelled`，`error_code: CONVERTED`），同时生成一张正文、
  下单人、附件都相同的执行单；返回的是新执行单，`converted_from` 是原单 id。
- 只有 `queued` 的会话单能改投，已收的 → 409 `INVALID_TRANSITION`；两个参数必须且只能给一个 → 400 `BAD_REDIRECT`；
  不是自己发的 → 403 `NOT_YOUR_TASK`。

### 3.4 幂等键

普通提交带 `idempotency_key` 时首次新建（201），同键重放返回原任务（200，`created: false`）。重试、断线重发都用同一个键。不带键时每次独立处理。自动追加另校验消息内容。

#### 3.4.1 自动追加与直接追加

`POST /v1/tasks` 和 MCP `submit_task` 接受相同的参数。以下示例省略了返回任务的其他字段。

```json
{"prompt":"按截图调整按钮","continue_from":"sample_task","append_if_active":true,"attachments":["a_2222222222222222"],"idempotency_key":"chat17-msg2"}
```

```json
{"id":"sample_task","created":false,"appended":true,"addition":{"id":"ap_3333333333333333","prompt":"按截图调整按钮","state":"pending","attachments":["a_2222222222222222"]}}
```

- 服务端在同一写事务里检查幂等记录、选取会话内最早未结束的执行单、校验原派单主体和项目、追加或创建续单。排队、领取、备料和运行中均可接收。返回 `appended=true` 时 `id` 是实际接收的任务，`addition.id` 是本条回执编号。
- 都已结束或原单已封口时返回新续单及 `appended=false`。超出 32 条或每条 8000 字符、工位不支持、明确指定不同模型、执行器或机器等情况也走续单，附 `append_reason`。沿用原有续单权限和项目会话约束。
- 同键重试保留第一次选择的任务和追加 ID，响应状态反映当前进度，改用其他内容会返回 409 `IDEMPOTENCY_KEY_TAKEN`。省略新参数或只传其中一个参数时保持原提交语义。
- 仅允许追加到原单时用 `POST /v1/tasks/{id}/append`，请求含 `prompt`、可选的 `idempotency_key` 和 `attachments`。新追加返回 201，重放返回 200，不可追加时返回错误。
- 任务详情和结果含 `can_append`。只有当前仍获授权的原派单主体可见 `append_reason`、`additions`、逐条回复和附件下载地址，可用 `GET /v1/tasks/{id}/append/{addition_id}` 单查。
- 工位通过 `POST /w/tasks/{id}/append` 在有效租约内调用 `open`、`poll`、`reply` 和 `seal`，并用 `POST /w/append-watch` 长等「哪些任务有新追加」的提示。文字需要 `task_append_v1`，附件需要 `task_append_v2`。接收后为 `pending`，工位领取后为 `received`，回复为 `done` 或 `failed`。封口与追加互斥，未答条目阻止封口。Codex 与 Claude Code 在当前 CLI 命令结束后按序恢复会话处理。
- 工位中断时未答条目随原单重排。最终未能处理时合并转交一次，`forwarded_to` 标明续单 ID。取消、撤权等例外和完整工位协议见[同一对话的消息追加](task-append.md)。

#### 3.4.2 出图单（`task_type=design`）

- 什么时候用：要的是一张图（改版图、设计图、海报、logo、图标、配图、改图，或发来截图说「更新这个画面」）。要改真实网页或代码用 `coding`。
- 没给 `task_type`、`repo`、`push` 时自动识别，规则表在 `server/design_rules.py`。提到代码、仓库、接口、测试、发布等的不改判。
- 按「出图类」策略派给 Codex，没指定模型时用 `gpt-6.3-astra`、推理强度 `medium`。不补仓库、分支和推送，不检出，不准备测试环境，按轻任务算内存。
- 显式 `design` 带 `repo` / `push`，或接在非出图单后面续单 → 400 `DESIGN_NO_REPO`。接着出图单续的单，没提别的工作时仍是出图。
- `POST /v1/tasks/{id}/switch-type`，请求体 `{"task_type":"design"}` 或 `{"task_type":"coding"}`：用同一条指令和附件另派一张，原单不取消。上次另派的单还没结束时返回那一张（200）。

### 3.5 会话续聊（`session_key`）

`session_key` 相同的执行单接着同一个执行器会话往下说：

- 同一时间只跑一步，按提交顺序；上一步没结束，下一步不会被领走。
- 会话固定在第一次跑它的那台 worker 和那个执行器上（会话亲和）。
- `POST /v1/tasks/{id}/messages {"prompt", "idempotency_key", "title"}` = 给这条任务所在的会话追加一步
  （新任务，沿用原任务的 `session_key`、执行器、仓库等）。原任务没有 `session_key` → 400 `NO_SESSION`。
- 会话闲置超过保留期（默认 7 天）会被 worker 清理，之后同一个键从新会话开始。

### 3.5.1 Project 与项目会话

任务、会话、目录和接入方归属都使用固定的项目键 `name`。机器由各项目共享。未标注项目的历史记录归入 `default`。

- **创建项目**。管理员、登录成员和个人接入密钥用 `POST /v1/projects {name, note}` 创建项目。输入去掉首尾空白后须有 1 到 32 个字符，支持中文，不能包含换行、空字符、`/` 或 `\`。符合 `^[a-z0-9][a-z0-9_-]{0,31}$` 的输入直接作为键，`display_name` 为 `null`。其他输入保留为显示名，键由 `p-` 和 8 位小写十六进制数组成。
- **创建时的执行权限**。网页、IDE、手机端和 MCP `create_project` 默认返回 `trusted=true`、`access_mode="full"`、`trust_pending=false`。创建请求的旧布尔字段 `trusted` 仅供兼容，省略或传任一布尔值均不影响权限。只有本站管理员登录会话或管理密钥传 `{"name":"demo","access_mode":"sandbox"}` 才会创建沙箱项目。成员、负责人和个人密钥指定沙箱也按完全访问创建。
- **创建后调整**。只有本站管理员可调用 `PUT /v1/projects/{name}/trusted {"trusted":false}` 关闭完全访问，传 `true` 重新开启。关闭后，创建者或负责人可提交 `POST /v1/projects/{name}/trust-requests {"reason":"需要访问测试设备"}` 或调用 `request_project_trust`，由管理员审批。已经开启时不生成申请。升级和恢复归档项目保留原值。执行时仍检查主机许可和终端模式，权限变更不影响已领取的任务。
- **显示和改名**。创建回包、`GET /v1/projects` 和 MCP 的 `list_my_projects` 返回 `name` 和 `display_name`。界面优先显示 `display_name`，为空时显示键。`default` 未改名时返回的显示名为 Example Project。员工对象已有同名字段，项目显示名另存于回包的 `project_display_name`。管理员和该项目的管理者可用 `PUT /v1/projects/{name}/display-name {"display_name":"项目管理"}` 改名。与其他项目的键或未归档项目的显示名重复时返回 409 `PROJECT_EXISTS`。
- **按名称访问**。REST、MCP 和兼容入口的 `project` 参数可传键或唯一精确匹配的未归档项目显示名。服务端先解析为键，再检查成员范围和接入方归属。持久化配置、URL、会话键和目录建议始终用键。
- **删除预览**。创建者和管理员可在网页登录后预览并删除项目。查看已删除项目和恢复仅管理员可用。`GET /v1/projects/{name}/deletion-info` 返回项目详情，其中 `tasks` 为全部任务数，`clients` 为绑定且未吊销的客户端密钥数，`sessions` 为未关闭的会话数。
- **删除（归档）**。`DELETE /v1/projects/{name}` 和兼容接口 `POST /v1/projects/{name}/archive` 返回归档后的项目详情。管理页要求完整输入显示名（为空时使用键），通过可选查询参数 `display_name` 传入，名称不一致返回 409 `PROJECT_NAME_CHANGED`。默认项目 `default`（Example Project）不能删除，返回 400 `BAD_PROJECT`。存在 `queued`、`leased` 或 `running` 任务时返回 409 `PROJECT_BUSY`，请等待完成或先取消。
- 删除后管理员切回默认项目，成员切回可用项目或建项目入口，常规项目列表和 MCP 列表隐藏该项目。绑定密钥立即停止鉴权，下单等请求返回 409 `PROJECT_DELETED`。直接向归档项目下单或新建会话仍返回 409 `PROJECT_ARCHIVED`。任务历史、回执、会话和存储数据保留，项目键保留，显示名可复用。
- **恢复**。`GET /v1/projects/archived` 返回 `projects` 数组，包含 `name`、`display_name` 和 `archived_at`。用项目键调用 `POST /v1/projects/{name}/restore`，返回恢复后的项目详情，仍绑定且未吊销的密钥重新可用。若显示名已被占用，返回 409 `PROJECT_EXISTS`，请先给占用该名称的项目改名。
- **项目偏好和工作台**。非管理员建项目时，同一事务写入 `member_projects`，保底为 0，可以借用公共池。成员角色保持不变，在自己负责的项目里可以管理偏好、员工和接入方。管理员创建项目的保底仍为 1，保底数由管理员修改。工作台返回 `projects`（可管理的未归档项目，含偏好和本人是否派过单）和 `clients`（本人名下的接入状态）。如需签发绑定单项目的密钥，在 `POST /v1/connect` 或 `POST /v1/clients` 同时传项目名 `project` 和本人邮箱 `owner_email`，签发的下单方 Key 只属于这个项目。
- 创建项目时可以一并设置偏好。管理员或该项目负责人可用 `PATCH /v1/projects/{name}/prefs` 修改指定字段。执行器 `default_adapter` 取 `null`（不限）、`claude_code` 或 `codex`。未指定执行器的新执行单按项目默认排队，详情的 `adapter_from_project` 为真。不跨执行器回退，已绑定的员工仍使用自己的执行器。
- `dispatch_mode` 取 `pool`（默认）、`local` 或 `custom`。自定义开关 `dispatch_custom` 中的 `local_resources`、`discussion`、`explicit_local` 分别对应本机资源、任务尚未明确、用户明确要求本地做，默认全开。修改偏好只影响之后的派单。
- **补充规则**。管理员可在创建项目或修改项目偏好时写入 `dispatch_extra`。接入方凭本身的 Key 或归属成员的登录会话调用 `PUT /v1/projects/{name}/clients/{client_id}/dispatch-extra {"dispatch_extra":"视频剪辑类留本机"}`。未绑定成员的 Key 可由管理员设置。每份最多 1000 字，传空串清除，返回 `dispatch_extra_at` 保存时间。工作台的 `dispatch_clients` 按密钥和项目列出规则。绑定项目的密钥只可设置归属项目的规则。个人密钥在归属成员可用的每个项目下分别保存，调用 `get_dispatch_rules(project)` 时只读取当前密钥在该项目的规则。同一密钥接入的多个应用在同一项目共用一份。
- **项目会话**：一个 project 在一台机器、一个执行器上的长期会话，全名 `<project>/<名字>`，名字在 project 内唯一。`POST /v1/projects/{p}/sessions {name, worker, adapter, note}`（`worker` 写 worker id 或机器编号如 `示例工位`；机器只有一个执行器时 `adapter` 可不写），`GET /v1/projects/{p}/sessions`，`GET /v1/project-sessions`（能看到的全部），`POST /v1/projects/{p}/sessions/{name}/close`。管理员，或绑定了该 project 的下单方 Key 可以建和关。
  每个会话返回：`worker_id` / `worker_label`、`adapter`、`turns`（轮数）、`queued`、`running`、`last_task`、`state`（`idle` 空闲 / `busy` 在办 / `offline` 机器离线 / `closed` 已关闭）。
- **续聊和目录**：会话的每一单用同一个 `session_key`（`ps:<project>/<名字>`），所以沿用 3.5 的续聊：同一台机器、同一个原生会话、一次一单按下单顺序。worker 把它放在自己工作目录下的 `projects/<project>/<名字>/`；不同会话不共用目录，也不共用原生会话。项目会话不受 7 天会话清理影响，关闭才结束。
- **绑定 project 的 Key**：签发接入方时带 `project`（`POST /v1/clients`、`POST /v1/connect` 都可以）。这把 Key 下的单只进它的 project；列表、任务详情、事件、取消、会话单、项目会话都只看得到本 project 的，别的 project 的任务对它是 404；机器列表看得到全部机器和负载，看不到别的 project 在跑什么。总 Key 和管理员看全部，网页登录的成员按授权范围查看，列表接口可加 `?project=` 只看一个。
- **派单**：
  - 写了 `session`：只在那个会话的机器和执行器上跑。会话已关闭 → 409 `SESSION_CLOSED`；机器不在线 → 409 `SESSION_OFFLINE`；都不会改派到别处。下单后会话被关闭，还在排队的那几单以 `SESSION_CLOSED` 失败，正在跑的那一单跑完。
  - 只写 `project`（或 Key 绑了 project）：在本 project 没关闭的会话里挑一个空闲的（执行器可用；订阅号的先于付费的；再按最久没接单的），这一单从此属于那个会话。全忙就排队等本 project 的会话，不借用别的 project 的会话，也不改成普通单。
  - 本 project 一个没关闭的会话都没有：按第 4 节的规则当普通执行单自动分配，目录在 `projects/<project>/<任务 id>/`。
- **worker 协议只加了一个可选字段**：领单结果里的 `work_subdir`（`projects/<project>/<名字或任务 id>`）。认识它的 worker（`features` 里有 `subdir`）把任务放在工作目录下的这个子目录；只接受这种形状，别的值忽略。不认识它的旧 worker 仍用自己的目录（会话是 `s_<session_key 的哈希>`，同样不和别的会话共用）。没有 project 的任务不带这个字段。

### 3.5.2 共享连接器和 MCP 项目会话

管理员在「成员与接入」选择所属成员，按电脑名和应用生成一次性命令。每台电脑的每个应用只安装一次，共享连接器的实例名固定为 `agents`。已安装的接入方无需重装。成员可在「我的工作台」建项目、接入或跳过、下单和看结果。

- 管理员调用 `POST /v1/connect` 时传入 `name`（电脑名）、`client_type` 和 `owner_email`，可通过 `project` 指定归属项目。程序接入可在 `POST /v1/clients` 传入 `owner_email`。两者都用 `submitter`。所属成员须有目标项目权限。接入方 Key 只绑定一个项目，不继承后台管理权。移除成员会吊销其共享 Key。
- 管理员从 `GET /v1/clients` 的 `clients`、`roles`、`assignments` 选择已连通的下单方。用 `PUT /v1/projects/{name}/connector-role` 提交 `role` 和 `client_id`，后者为 `null` 时解除角色。若所属负责人尚未获该项目授权，默认返回 403。管理员确认后可同时传 `grant_owner: true`，把该项目加入成员负责范围。撤销成员权限会同时清除对应的共享角色，单独解除角色不改变成员权限。

#### 单项目接入方归属项目

- 已有项目保持不变。未绑定成员或属于管理员的旧 Key 缺省归入 `default`，未改名时显示为 Example Project。指定Coordinator或副Coordinator角色不改变归属项目。
- 迁移旧 Key 时，非管理员成员仅有一个项目就归入该项目。没有项目或有多个项目时，接入方列表显示「未指定项目」（`project: null`，`project_unset: true`）。使用该 Key 返回 400 `CLIENT_PROJECT_UNSET`，需由管理员指定项目。重启不会重新推断。
- 新签发的成员 Key 可省略唯一项目。没有唯一项目时需明确选择有权限的项目，否则返回 400 `PROJECT_REQUIRED`。服务器每次认证都校验非管理员成员的当前权限，失去项目权限后使用该 Key 返回 403。
- 管理员可在「成员与接入」修改归属项目，或调用 `PUT /v1/client-keys/{id}/project`，请求体形如 `{"project":"default"}`。目标项目必须存在且未归档。有所属成员时先确保他有目标项目权限。修改不更换 Key，历史单保留原项目。
- MCP 的 `list_my_projects()` 返回归属项目。下单、发信箱单和建员工时可以省略可选的 `project`。指定其他项目会收到 400 `PROJECT_MISMATCH`。OpenAI 和 Anthropic 兼容入口的 `metadata.project` 遵循同一规则。
- 上述「只进归属项目」适用于项目共享连接器密钥（为项目签发、无归属成员）。签发给某个人的密钥见 an earlier change。

#### 签发给个人的项目绑定密钥

- 区分两类项目绑定密钥：签发给某个人的密钥（`owner_email` 能对应到成员或管理员）绑定项目是「默认项目」；项目共享连接器密钥（无 `owner_email`，如共享连接器、项目会话/外部 agent 用）行为不变，只能进所属项目。
- 签发给本人的密钥下单项目顺序与 an earlier change 一致：显式 `project` → 任务 `repo` 关联的唯一项目 → `X-Roan-Project` 头 → 都没有时用默认项目（绑定项目，`project_from: "default"`）。显式或匹配到的其他项目必须是本人有权限的项目（管理员 = 全部；成员 = 所属/拥有的项目），否则返回 403 `PROJECT_FORBIDDEN`，`error_msg` 列出可用项目。
- `list_my_projects` / `list_projects` 对这类密钥返回本人可用的全部项目，`own` 仍为默认项目；`get_dispatch_rules(project=…)` 可读取本人有权限的任意项目（省略时用默认项目）。
- 用这类密钥 `create_project` 允许，本人成为项目所有者，与个人接入密钥一致。后台接入方列表的绑定项目文案显示「默认项目」。
- 新单在详情和指令流中通过 `client_key_id` 和 `submitter` 标识接入方。网页登录成员使用本人身份，下单端为「后台网页」。服务端磁盘告警仍可直接生成信箱单。
- 部署管理密钥默认不能下单。服务端设置 `AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS=1` 可以临时允许管理密钥下单，默认值为 `0`。此项不授权 worker token。

- `create_project_session(project, name, machine?, adapter?, note?)` 从在线且执行器可用的机器中，优先选订阅账号，再选本项目未关闭会话较少的机器。结果含 `worker_id`、`worker_label`、`adapter` 和创建方标识 `creator_client`。用 `submit_task(project, session, prompt, create_session=true)` 在会话不存在时创建并下单。省略该选项时仍报 `UNKNOWN_SESSION`。用 `close_project_session(project, name)` 关闭会话，关闭后名字不可复用。
- `GET /v1/stats` 新增 `project_usage`，按项目、主机和执行器返回累计执行单数 `tasks` 和 `tokens`，支持 `?project=`。未分配的任务也计入单数。升级前的历史 token 按任务最后记录的机器和执行器归集。升级后按每次上报时的实际机器和执行器归集。原有的 `since` 只影响完成数。

### 3.6 附件

先上传、再提交（文件直接传到对象存储，不经过后台）：

1. `POST /v1/attachments {"name", "size", "sha256", "mime", "draft_id"}` → `{id, task_id, upload, ...}`。
   `upload` 是 `{method: "PUT", url, headers}`（15 分钟内把字节 PUT 上去），大文件是
   `{multipart: true, part_size, parts}`，各分片地址用 `POST /v1/attachments/{id}/parts` 取。
   可选 `part_size`（整数字节，8388608 到 33554432）：文件大于它就按它分片，否则单次 PUT。不传时 32 MiB 以内单次 PUT，以上每片 32 MiB。超出范围返回 400 `BAD_PART_SIZE`。分片大小和片数始终以返回的 `upload` 为准，主站尚未升级时可能仍是 32 MiB。
   首个文件省略 `draft_id`。同一次提交的后续文件把第一次返回的 `task_id` 作为 `draft_id` 传入。
2. `POST /v1/attachments/{id}/complete`（分片上传时带 `{"parts": [{"n", "etag"}]}`）→ 服务器确认文件已在存储里。
3. `POST /v1/tasks {..., "attachments": [id, ...]}`。
4. 撤掉一个还没提交的文件：`DELETE /v1/attachments/{id}`。

第 1、2 步的后续请求返回 409 `UPLOAD_RESTART` 时，站点已更换附件存储：从第 1 步重新申请，并从头上传整个文件，已传的分片不再有效。

引用产物且输入合计 64 MB 起的单：先返回单号，服务端随后在后台复制和校验。期间任务为 `queued`，`queue_reason=attachments_preparing`，任务详情的 `input_prep` 给出 `state`、`done_bytes`、`total_bytes`，完成后立即可领。存储暂时不可用时自动重试 5 次。仍失败则任务以具体原因失败，可用 `POST /v1/tasks/{id}/retry-attachments` 重试，单号不变。同一 `idempotency_key` 始终返回同一张单。

追加也使用上述同一草稿的已完成输入 ID。草稿在提交事务内冻结，追加附件不进入任务顶层列表。只有原派单主体在授权有效时可通过 `additions[].attachments` 取得短期下载地址。工位按当前租约取签名链接，校验大小及 SHA-256 后把 `attachments/append-…/` 下的相对路径写进对应追加。

执行单的输出文件由 worker 上传。`GET /v1/tasks/{id}` 的 `attachments` 里每个文件带一个 10 分钟有效的下载地址（每次读取都是新的）。
保留天数和单文件上限：`GET /v1/settings/attachments`（admin 可 `PUT` 改，默认 14 天、2048 MB）。存储配置见 `deploy/ATTACHMENTS.md`。

### 3.6.1 网页本地项目（an earlier change-WEB 一期）

普通成员在网页工作台的「新建项目」或「项目设置」里选择本地文件夹，核对纳入、过滤的文件和大小。确认派单前，浏览器只在本机处理文件。网页不持有目录写权限，下载变更包后应先备份，再按相对路径手动应用。共享项目不会共享本人目录绑定。绑定和快照版本都是服务端生成的 32 位小写十六进制标识，与工位会话键无关。

管理员通过 `GET /v1/settings/local-snapshot` 查看站点配置，用 `PUT` 提交完整的 `{"enabled":false,"projects":[]}`。新站和升级后的站点默认关闭。开启后，`projects` 为空表示全站开放，非空时只开放列出的项目键，仍须具备项目权限。关闭时可以保留原项目列表。网页隐藏未开放的入口，服务端拒绝相应快照登记及派单（403 `LOCAL_SNAPSHOT_DISABLED`），包括使用已有草稿派单。本人在项目权限内仍可查看历史记录、下载已完成的变更包。已有任务可继续执行或由管理员取消。

共享工位、格子、项目看板及 MCP 列表对其他成员只保留必要的占用信息，隐藏本地任务号、标题和内容。管理员用 `GET /v1/admin/local-snapshot/active` 查看排队及运行中的本地任务，按任务号调用 `POST /v1/tasks/{task_id}/cancel` 取消。对其他成员的本地任务，管理视图只返回任务号、状态、项目、工位、时间及脱敏标记。管理员身份不授予读取对话、快照或变更包的权限。

1. 用网页登录态请求 `GET /v1/me/local-snapshot?project=项目键`。未指定项目时仅查询新建入口是否全站开放。`enabled` 表示开放范围，`available` 还要求存在支持快照的在线工位。仅当版本为 1 且 `available=true` 时上传。按 §3.6 登记 `roan-local-v1.json`，网页还需传 `snapshot_project`（项目键）、`snapshot_file_count` 和 `snapshot_max_file_bytes`。已绑定项目的草稿不得跨项目使用。上传完成时服务端读取实际内容，核对大小、SHA-256、格式和路径。工位再次独立校验。
2. 首轮用 `POST /v1/me/local-snapshot/turns` 发 `{project, prompt, attachment_id, idempotency_key, name}`，其中 `name` 只传文件夹显示名。使用站点会话及 `X-AR-Session: 1`。返回 `{id, project, binding, version, name, status}`。同一成员在同项目用同一幂等键重试相同请求，返回原单，内容不同时返回 409。接口拒绝自填会话键、仓库、本机路径等额外字段。
3. `GET /v1/me/local-snapshot/turns/{binding}?project=项目键` 返回当前版本、交付状态和按时间正序排列的 `history`。每轮含任务号、版本、要求、回复、状态、错误信息和过滤项 `local_snapshot_skipped`。若 `outputs_delivery=pending`，等待原单补传。原任务详情的 `local_binding` 可重新打开本人对话。浏览器仅记录最近的绑定标识。
4. 成功后请求 `GET /v1/me/local-snapshot/turns/{binding}/files?project=项目键&version=版本号`，返回对应轮次的 `input` 和 `output`。下载本轮包时按轮次依次应用。首次应用多轮结果可选累计包，它以首轮快照为基准，不能在本轮包上重复叠加。
5. 续做时把上一轮输入和变更合成下一轮完整快照，使用新文件包 ID 重新上传。提交格式同首轮，去掉 `name`，传上次响应的 `binding`、`version` 和新的幂等键。服务端按站点、成员实例、项目和绑定核对版本链、实际文件内容和当前权限。写入事务中再次确认最新版本，陈旧或不匹配返回 409 `LOCAL_SNAPSHOT_STALE`，应刷新或重新选择上传。未完成返回 `LOCAL_SNAPSHOT_NOT_READY`。过期附件需要重新上传。
6. 最近一轮失败或被取消时，历史响应的 `version` 仍指向该轮，`resume_version` 指向同一绑定最近的成功轮次。用该成功轮次的文件合成快照，并将 `resume_version` 作为下一次提交的 `version`。失败或取消的轮次留在历史中，不会成为工位的文件或对话上下文。没有成功轮次时需重新选择文件夹，正在执行时不得跳过该轮续做。

文件包均为 UTF-8 JSON。快照 `{"version":1,"id":"<32位小写十六进制>","files":[{"path":"src/a.txt","text":"原文"}]}`。变更包只接收 `roan-changes-v1.json`，沿用本轮输入 ID，以 `changes` 代替 `files`，新增和修改传全文，删除传 `null`。单文件最多 1 MiB，单包最多 12 MiB、2000 项，遵守站点更低的限制。现有小文件补传仍受 512 KiB 限制。只接受普通文本文件，按相对路径传输，拒绝链接、路径越界和重名。网页会过滤隐藏文件、依赖、构建产物及疑似敏感项，并保守处理部分 `.gitignore` 规则。请在上传前人工核对清单。

每轮派发 `local_snapshot=true` 独立任务，工位注册和领单均须声明 `local_snapshot_v1` 及附件能力。工位在新的 `project/` 目录还原快照，使用沙箱，沿用原有磁盘淘汰机制。服务端附上最近最多 8 轮简要对话，不复用旧工位目录、不使用默认 Git 仓库或项目命名会话。原有单轮客户端仍可用 `POST /v1/tasks` 提交快照，不支持直接用 `continue_from` 接续。输入错误可返回 `BAD_LOCAL_SNAPSHOT` 或 `LOCAL_SNAPSHOT_INVALID`。未声明能力的旧领单请求仍可领取兼容任务。

工位比较变更时直接跳过 `node_modules/`、`vendor/`、`__pycache__/` 等依赖和缓存目录。`.git/` 只列目录，其他排除目录内的链接不会被跟随，大目录只作目录级提示。过滤项在事件和结果中列出。遇到无效输出、需交付的文件为链接，或删除原文件同时存在过滤项（例如移到 `build/old`），停止交付并返回 `LOCAL_CHANGES_INVALID`。

### 3.7 查询、事件、取消

```
GET  /v1/tasks?status=&to=&submitter=&client=&kind=&target=&worker_id=&before=&limit=
     最新在前。status 逗号分隔；to = inbox:<会话名> 或 worker:<worker_id>（格式不对 400 BAD_TO）；
     before = 只要 created_at 早于它的（翻更早的页）；limit 默认 50
GET  /v1/tasks/{id}               完整记录
GET  /v1/tasks/{id}/result        {id, status, result, error_code, error_msg, finished_at, worker_id, worker_label,
                                   token_usage, outputs, delivery, outputs_delivery, outputs_note, verification, can_append, append_reason, additions,
                                   exec_model}（保留原字段和可见范围；MCP get_task_result 同）
     exec_model：与详情 GET /v1/tasks/{id} 的 exec_model 完全相同的可选字段（收件单为 null），字段契约见 3.2。
     token_usage（详情 GET /v1/tasks/{id} 也有；收件单为 null）：本单执行器上报的结构化用量，任务结束时按每次领取
       各记一次，重试只加自己那次，不重复计：{state: reported|partial|unreported|pending, input_tokens,
       output_tokens, cache_read_tokens, cache_write_tokens, cache_hit_rate, total_tokens, note, attempts[]}。
       input_tokens 为总输入：Claude = input + 缓存读取 + 缓存写入；Codex 的 input 已含缓存，不再相加。
       cache_hit_rate = cache_read_tokens / input_tokens（0–1）；分母为 0 或未上报时为 null（页面显示「未上报」）。
       partial = 有的执行未上报或只有总量，note 说明。
     outputs（仅运行单）：本单产出文件 [{id, name, size, mime, sha256, status, status_text, expires_at, recovered,
       download_url?, url_expires_at?, error_code?}]。status: ready（附短期下载链接，≤10 分钟且不超过文件保存期，
       过期再调一次取新的）| uploading | failed | expired | recovery_pending（待补传）| missing（未上传）|
       unavailable（存储暂不可用）。不含输入文件、存储键、原始事件和文件内容。
     delivery：代码是否交付，只看推送结果和提交：delivered | missing（应交未交）| null（不要求交代码或未结束）。
     outputs_delivery：文件补传状态 pending | recovered | missing | expired | null（原先放在 delivery 里的四个值）。
     outputs_note：{packed 打包了几件, archive 压缩包名, archive_uploaded, not_uploaded 没传上几件, text}，没有可说的为 null；
       result.outputs_note 相同，finished 回执也带。产物没传上去不改变 status。result.outputs_incomplete 只在超出
       件数上限的文件没传上去时出现，含义不变。每单逐个上传前 20 件，其余打成「其余产物-N件.zip」最后上传。
     outputs 与 verification 在 GET /v1/tasks/{id}（运行单）、GET /v1/tasks/{id}/result 和 /v1/events（及 MCP
       list_events）里 type=finished 的回执顶层给出（MCP get_task_status / get_task_result 同）。收件单没有 outputs，
       只有 verification。就绪文件（status=ready）带 download_path（需登录/鉴权的相对下载路径）。失去项目权限、
       跨项目或归属不符的回执不返回 outputs 与 verification。通知信箱的完成回执只在服务端可核对的实际回执
       关联（该通知单的 queued 事件带 receipt_seq、属于服务端生成的 receipts 通知单、回执为 finished 且归属
       一致、同项目）时才按同样规则装饰；用户自填的 JSON 文本不会被当作真实回执。
       finished 回执的输出由本次运行结果 result.test_evidence 规范化：
       {version: 1, passed: 实际通过的测试调用数, failed: 实际失败调用数, blocked: 被阻止的测试调用数}（非负整数）。
     verification={state: passed|failed|not_tested|unknown, reason: denied|no_evidence|reported,
       passed: 非负整数, failed: 非负整数}。规则：failed>0 → failed/reported；否则 blocked>0 → not_tested/reported
       （保守视为未测试/不完整）；否则 passed>0 → passed/reported；否则 → not_tested/reported。没有合法
       test_evidence 时：旧 result.denied 含 Bash → not_tested/denied（存在命令被拒，无通过证据）；否则
       unknown/no_evidence（没有测试记录）。类型不对（布尔、负数、非整数、版本不符等）一律不采信。
       /v1/events（list_events）里所有有权的 finished 回执顶层都带完整 outputs 清单与 verification（批量查询，
       无 N+1）；签名短链按页限量：最新 20 条 finished 回执内至多 60 个就绪文件带短期 download_url，超出预算
       的就绪文件仍列出且带 links_deferred=true 与 download_path（事件顶层带 links_deferred、links_hint），
       可用 download_path 鉴权下载或重新调用 get_task_result / list_events 取新链，绝不以空数组冒充未取、异常
       或已有产物。链接在读取时按调用方当前权限、同项目、同任务、归属过滤后现签，不写入回执、日志或快照；
       分页与签名在事件循环外执行，不因签名存储而阻塞心跳；存储失败只让对应输出标 unavailable/error_code，
       不会让 list_events 失败。派单客户端应把 ready 的 download_url 作为可点击文件随完成回执交给用户；
       不要自动下载或执行文件。
GET  /v1/tasks/{id}/rescue-files
GET  /v1/tasks/{id}/rescue-files/{file_id}/download
GET  /v1/rescue-files
      救援区：正式补传拒收、由机器另存的文件，与 outputs 分开。前两个限管理员和项目负责人，第三个限管理员，
      列出任务已删除的救援文件。任务详情对同样的人另带 rescue_files。工位经 POST /w/tasks/{id}/rescue-area 存入，
      读回核对 SHA-256 后才算保存。规则见 output-recovery.md「救援区」。
GET  /v1/tasks/{id}/outputs/{attachment_id}/download
      网页下载本任务自己的产出文件（仅 role=output，不含输入文件）。使用现有网页认证（登录 cookie 或
      Bearer），并按任务的项目权限校验。成功：200 文件流（分块转发，不读入内存），
      Content-Disposition: attachment，X-Content-Type-Options: nosniff，CSP default-src 'none'; sandbox
      （HTML/SVG 等按 application/octet-stream 下发，禁止在站内运行），Cache-Control: private, no-store。
      失败：HTTP 非 2xx JSON，error_code/error_msg 同时在顶层和 detail 下（detail.error_code）；
      401 UNAUTHORIZED、403 PROJECT_FORBIDDEN/STORAGE_SCOPE、404 NOT_FOUND/OUTPUT_OBJECT_MISSING、
      409 OUTPUT_UPLOADING/OUTPUT_RECOVERY_PENDING（带 retry_after_s，稍后重试）、
      410 OUTPUT_EXPIRED/OUTPUT_MISSING（重新运行任务）、409 OUTPUT_UPLOAD_FAILED、
      502 STORAGE_REJECTED/STORAGE_REDIRECT/STORAGE_UNREACHABLE/STORAGE_LOGIN_PAGE/STORAGE_INVALID_RESPONSE、
      503 STORAGE_*（稍后重试）、504 STORAGE_TIMEOUT（稍后重试）。只向配置的存储源站取文件，不跟随重定向，
      不使用代理环境变量；存储返回登录网页不会被当作文件成功下发。过期/权限/补传/存储/对象不存在/超时各有
      明确错误码与重试建议。不把签名短链写入日志、快照或持久化回执。
GET  /v1/tasks/{id}/events        事件流（SSE），?after=<事件 id> 或 Last-Event-ID 续读；任务结束后发 event: end
GET  /v1/tasks/{id}/events/recent 最近的事件（JSON）
POST /v1/tasks/{id}/cancel        取消（接入方 Key 只能取消自己的，见 2 节权限表）
GET  /v1/workers                  worker 列表：执行器、在线、负载、各执行器自检和额度
GET  /v1/inbox                    各会话汇总（见第 5.4 节）
GET  /v1/facets                   指令流的筛选项：下单人、下单端、会话名
GET  /v1/stats?since=             计数
```

#### 任务正文预览

`GET /v1/tasks/{id}/events` 沿用原有鉴权。打开任务时订阅，离开时关闭。支持预览的工位在写正文时可产生以下 SSE 帧。

```text
event: live
data: {"message_id":"382.1","text":"正在检查第二个文件","at":"2026-12-24T10:11:12.123456Z"}

```

- 按任务和 `message_id` 定位，用 `text` 整段覆盖预览，按纯文本展示。每单至多每 400 毫秒一帧，超过 8,000 字时只带末尾。
- 对应的正式 `stdout` 消息在 `data.payload.message_id` 带上同一个标识。用正式消息原位替换预览，忽略该标识之后的预览。换租约或任务结束时清除未完成预览。标识按不透明字符串处理。
- `live` 无 SSE `id`，不推进游标，不落库，不出现在 `/events/recent` 的事件数组中。断线后用最后一条正式事件的编号续读。`/events/recent` 返回的 `cursor` 也可作为首次订阅的 `after`。
- 预览随时可能缺失。旧工位和不带 `message_id` 的正式消息沿用原有显示方式，旧客户端可忽略 `live`。

工位注册能力 `live_v1` 后，注册和常规心跳回复中的 `live_tasks` 按单号给出临时订阅凭据。`POST /w/live` 是仅使用内存的补充心跳，无人观看时等待通知，有人观看时可随请求提交预览。观看状态超过 5 秒未确认就停止发送。该通道不续租、不计费用，失败不重放。主站重启后由常规心跳和新的 SSE 订阅恢复。

### 3.8 错误

错误响应是一层 JSON：`{"error_code": "...", "error_msg": "..."}`（`error_msg` 不一定有），按 `error_code` 判断，不要解析 `error_msg`。
MCP 工具出错时返回 `isError: true`，文本里是 `<HTTP 状态码> {error_code, error_msg}`。

通用：

| HTTP | error_code | 含义 |
|---|---|---|
| 401 | `UNAUTHORIZED` | 没带凭证、凭证不对或已吊销 |
| 403 | `ADMIN_ONLY` | 需要管理员 |
| 403 | `CSRF` | 用登录 cookie 的写请求没带 `X-AR-Session: 1` |
| 404 | `NOT_FOUND` | 没有这条任务 / 附件 / 接入方 / 成员 |
| 403 | `STORAGE_SCOPE` | 存储地址/对象不在本任务范围内（下载路由） |
| 404 | `OUTPUT_OBJECT_MISSING` | 存储里找不到这个产出文件（可能已清理） |
| 409 | `OUTPUT_UPLOADING` / `OUTPUT_RECOVERY_PENDING` | 文件仍在上传 / 正在补传；稍后重试（带 `retry_after_s`） |
| 409 | `OUTPUT_UPLOAD_FAILED` | 文件上传失败或未完成；重新运行任务 |
| 410 | `OUTPUT_EXPIRED` / `OUTPUT_MISSING` | 文件已过保留期 / 未能上传；重新运行任务或联系管理员 |
| 502 | `STORAGE_REJECTED` / `STORAGE_REDIRECT` / `STORAGE_UNREACHABLE` / `STORAGE_LOGIN_PAGE` / `STORAGE_INVALID_RESPONSE` | 存储读取失败、重定向、不可达、返回登录网页或内容不符；稍后重试 |
| 503 | `ORIGIN_UNREACHABLE` | 文件在切换前的原存储，原存储暂时连不上；新文件不受影响 |
| 503 | `STORAGE_NOT_READY` / `STORAGE_CONFIG` / `STORAGE_IDENTITY` 等 | 存储暂不可用或未配置；稍后重试 |
| 504 | `STORAGE_TIMEOUT` | 读取存储超时；稍后重试 |
| 任意 | `ERROR` | 没有专门错误码的其它错误，看 `error_msg` |

任务与会话单：

| HTTP | error_code | 含义 |
|---|---|---|
| 400 | `EMPTY_PROMPT` | `prompt` 是空的 |
| 400 | `BAD_KIND` | `kind` 不是 `run` / `inbox`（签发 Key 时：不是 `submitter` / `session`） |
| 400 | `BAD_TARGET` | 会话名不合规则 |
| 400 | `TARGET_REQUIRED` | 会话单没写 `target` |
| 400 | `BAD_INBOX_TASK` | 会话单带了只有执行单才有的字段 |
| 400 | `UNKNOWN_WORKER` | 钉机的 `worker_id` 不存在 |
| 400 | `BAD_TO` | `to` 不是 `inbox:<名>` / `worker:<id>` |
| 400 | `NO_SESSION` | 追加一步，但原任务没有 `session_key` |
| 400 | `EMPTY_RECEIPT` | 回执是空的 |
| 400 | `RECEIPT_TOO_LONG` | 回执超过 100000 字 |
| 409 | `NOT_INBOX` | 对执行单做 `ack` / `done` |
| 409 | `ALREADY_DONE` | 已完成的会话单又交了一份不同的回执 |
| 409 | `INVALID_TRANSITION` | 当前状态不允许这个操作（响应里有 `status`） |
| 403 | `NOT_YOUR_INBOX` | 会话 Key 碰了别人的收件箱 |
| 403 | `SESSION_KEY_NO_RUN` | 会话 Key 下执行单 |
| 403 | `PROJECT_FORBIDDEN` | 接入方读取其他项目，或网页登录成员访问权限外的项目 |
| 404 | `UNKNOWN_PROJECT` / `UNKNOWN_SESSION` | 没有这个 project / 这个 project 里没有这个会话 |
| 409 | `PROJECT_EXISTS` / `SESSION_EXISTS` | 名字已被用（关闭的会话仍占着名字） |
| 409 | `PROJECT_ARCHIVED` | project 已归档：不收新单、不建会话 |
| 409 | `SESSION_CLOSED` | 会话已关闭（下单时）；也作为排队中被关闭的那几单的 `error_code` |
| 409 | `SESSION_OFFLINE` | 指定会话所在的机器不在线；任务没有入队，也没有改派 |
| 400 | `BAD_PROJECT` / `BAD_SESSION` / `WORKER_REQUIRED` | project 名不合规；`session` 和 `project`、`adapter`、`session_key`、钉机冲突；建会话没写机器 |
| 409 | `IDEMPOTENCY_KEY_TAKEN` | 绑定了 project 的 Key 用了别的 project 已占用的幂等键 |
| 403 | `UNREGISTERED_CLIENT` | 管理密钥未启用下单开关 |
| 403 | `WORKER_TOKEN_NO_RUN` | 用机器令牌下执行单 |
| 400 | `CLIENT_PROJECT_UNSET` | 单项目接入方未指定归属，或个人密钥无法唯一确定项目 |
| 400 | `PROJECT_MISMATCH` | 接入方指定了其他项目 |
| 403 | `NOT_YOUR_TASK` | 接入方 Key 取消不是自己下的单；会话 Key 取消不在自己收件箱里的单；worker token 取消其他来源的单 |

接入方、成员、登录：

| HTTP | error_code | 含义 |
|---|---|---|
| 400 | `BAD_NAME` | 接入方名字不合规则 |
| 409 | `CLIENT_ACTIVE` | 删除一个还没吊销的接入方（先吊销） |
| 400 | `BAD_CLIENT` | `client` 不是 `desktop` / `cli` / `program` |
| 400 | `BAD_CLIENT_TYPE` | 接入码的 `client_type` 不是 `claude_desktop` / `codex` / `claude_code` / `ar` |
| 400 | `BAD_INSTANCE` | 实例名不合规则（字母、数字、`_` `-`，最长 32） |
| 401 | `CONNECT_CODE_INVALID`、`CONNECT_CODE_USED`、`CONNECT_CODE_EXPIRED`、`CONNECT_CODE_VOID` | 接入码无效 / 已用完（它的 Key 已连通或已吊销）/ 过期 / 被同一接入方更新的命令取代 |
| 400 | `BAD_EMAIL`、`BAD_ROLE` | 邮箱格式 / 角色不对 |
| 409 | `ALREADY_MEMBER` | 已经是成员 |
| 409 | `LAST_ADMIN` | 至少要留一位管理员 |
| 409 | `SELF_ROLE_CHANGE` | 登录的成员改自己的角色或移除自己 |
| 400 | `PROJECT_REQUIRED` | 角色是项目负责人却没有给 `projects` |
| 400 | `BAD_CODE` | 验证码不对、过期或试错太多 |
| 429 | `TOO_SOON`、`TOO_MANY` | 验证码请求太频繁 |
| 503 | `MAIL_NOT_CONFIGURED` | 实例没配邮件服务 |

附件：

| HTTP | error_code | 含义 |
|---|---|---|
| 400 | `BAD_SHA256` | `sha256` 不是 64 位十六进制 |
| 413 | `TOO_LARGE` | 超过单文件上限 |
| 400 | `BAD_DRAFT` | `draft_id` 不是之前上传返回的，或已经提交过 |
| 400 | `UNKNOWN_ATTACHMENT`、`ATTACHMENT_NOT_READY` | 提交时引用了不存在 / 还没传完的文件 |
| 409 | `ALREADY_SUBMITTED` | 文件所属的任务已经提交，不能再撤 |
| 409 | `NOT_UPLOADING`、`NOT_MULTIPART` | 上传状态不对 / 不是分片上传 |
| 409 | `NOT_UPLOADED`、`SIZE_MISMATCH` | `complete` 时存储里还没有这个文件 / 实际大小和登记的不一致 |
| 400 | `BAD_PARTS` | 分片列表不对 |
| 400 | `BAD_SETTING` | 附件设置的数值不在范围内 |
| 409 | `UPLOAD_RESTART` | 附件存储已切换，重新申请并从头上传 |
| 409 | `UPLOAD_CORS` | 仅网页上传：存储尚未允许本站网页直传，由管理员设置跨域规则 |
| 409 / 503 | `ORIGIN_UNREACHABLE` | 文件在切换前的原存储，原存储暂时连不上：提交时 409（移除后重新上传），读取时 503；新文件不受影响 |
| 503 | `STORAGE_CONFIG` | 实例没配对象存储，或附件存储配置不可用 |
| 409 | `NOT_YOUR_TASK` | worker 给不在自己手上的任务传输出文件（`/w/...`；取消时的 403 见上表） |

设备管理（admin）：

| HTTP | error_code | 含义 |
|---|---|---|
| 400 | `BAD_NUM`、`BAD_WNUM`、`BAD_HOST`、`BAD_WORKER_NAME` | 编号 / 主机名 / worker 名不合规则 |
| 409 | `NUM_TAKEN`、`WNUM_TAKEN` | 编号已被占用 |
| 404 | `UNKNOWN_WORKER` | 没有这台 worker |
| 409 | `ALREADY_REVOKED`、`NOT_REVOKED`、`SHARED_TOKEN` | 已吊销 / 还没吊销不能移除 / 这台用的是共享 token，不能单独吊销 |
| 400 | `BAD_MODE`、`BAD_EXEC_MODE`、`BAD_PCT`、`NO_SECRETS` | 手填额度信息的取值不对；备注里不能放密钥 |
| 403 | `ENROLL_CODE_INVALID`、`ENROLL_CODE_USED`、`ENROLL_CODE_EXPIRED` | 入网码无效 / 用过 / 过期 |
| 400 | `HTTPS_ONLY` | 安装命令、接入命令只能从 HTTPS 地址生成 |

写在任务记录里的 `error_code`（不是 HTTP 错误）：`CANCELLED`（被取消）、`LEASE_EXPIRED`（worker 失联且重试用尽）、
`MEM_PRESSURE`（内存停单且重试用尽）、`NEEDS_CONFIRM`（需人工确认）、
`RUN_TIMEOUT` 和 `NO_PROGRESS`（旧工位的历史停止记录）、`CONVERTED`（会话单被转成了执行单）、
以及 worker 执行失败时上报的原因。

排队中的执行单如果眼下没有任何在线 worker 能接，`GET /v1/tasks` 的行里会有 `no_executor: true` 和
`no_executor_reason`：`QUOTA`（有这个执行器，但额度用尽或自检不通过）或 `NO_ADAPTER`（没有在线 worker 有这个执行器）。
这是提示，不是终态：条件恢复后照常派出。

---

## 4. 派单规则（执行单）

worker 长轮询领单。一张 `queued` 的执行单按 `priority`（小的先）、再按 `created_at` 排队，交给**符合条件**的 worker：

1. **钉机**：写了 `worker_id` 的单子只给那台 worker。
2. **执行器可用才派**：每个执行器定期自检（能否启动、是否登录、额度是否用尽）。自检不通过的、额度见底的执行器不接新单；
   一台机器上没有可用执行器时显示「在线 · 无可用执行器」，什么都不领。指定了 `adapter` 的单子只给有这个可用执行器的 worker。
3. **会话亲和**。命名会话、项目会话、私有工位和未推送的本地改动保留原绑定。续单本次明确指定的机器不变。
   - 前一张已结束且交付可转移时，只给有合规领单请求的原机短暂优先。原机内存压力高、内存不足、满位、离线、额度耗尽或暂停时立即允许其他合规工位领取。上一张指定过公共机器不会给本次续单增加 10 秒等待。多个工位同时竞争时，租约事务保证只有一个工位能领取。
   - 换机前复核项目、成员身份、仓库和执行器要求。新工位使用独立目录和新会话。交接资料包含脱敏后的直接父单要求和回执摘要（各最多 8000 字符）、已验证的推送分支和提交。默认从最近已交付的祖先提交检出，保留本单明确指定的基线。
4. **附件**：带附件的单子只给支持附件的 worker。
5. **负载**。新版工位遵守后台工位数和内存保护（见 4.2）。同档位可接同一张单的轮询中，优先选较闲的整机。新建会话或自动匹配本项目空闲会话时也使用这个顺序，指定机器和已绑定的会话保持原样。
   - 工位心跳的 `machine.cpu_busy_pct` 用相邻两次整机计数差算出忙碌百分比，首个样本和间隔超过一分钟的样本留空。服务端每秒最多保留一个心跳样本，计算最近 60 秒 CPU 和内存占用率的均值，内存占用按总量减可用量计算。重启后随心跳重新采样。
   - 近 24 小时最后五次成功启动的 `prep_timing` 按租约去重，取扣除启动执行器后的平均秒数。机器视图的 `recent_load` 提供 `cpu_pct`、`memory_pct` 和 `prepare_s`，缺测为 null。
   - 分值越小越优先。整机每张准备中或运行中的单计 10 分，CPU 每个百分点计 1 分，内存每个百分点计 0.5 分，平均准备每秒计 1 分，准备最多计 60 分。缺内存按 50% 估算，缺准备按 5 秒估算，缺 CPU 按 50% 加在跑单数除以核数的百分比估算，最高 100%，未知核数只用 50%。估算仅用于排序。分值相同先看在跑数，有测量数据时再优先选最久未领单的机器。
   - 只向有资格的活跃领单请求让单。提交后 150 毫秒内优先匹配，已排队的单首次遇到多个合规工位时每个请求方最多让一次。只有一台能接时直接领取。
6. **派单策略**：按下单时的顺序，在可接单的轮询 worker 中选第一项有空位的组合。钉机只看指定机器。
   编程任务的默认顺序为 Claude 订阅 → Codex 订阅 → Codex 中转 → Claude 中转。非编程任务为 Codex 订阅 → Claude 订阅 → Codex 中转 → Claude 中转。订阅工位已满且有可用额度时排队（`when_full=wait`）。订阅额度全部用完、登录失效或未安装时使用按量计费的 API。图像工位和媒体通道沿用各自的规则。
   没有设置过来源计划时，官方 API 归入中转。设置过计划时按计划选择来源。项目默认执行器、指定模型和绑定会话等限制仍然生效。默认策略下，程序提交的普通任务中单独指定 `adapter=claude_code` 或 `adapter=codex` 视为同类账号内的偏好。
7. **drain（切换维护）**：`PUT /v1/drain {"on": true}`（仅 admin）后不再派新单；下单照常受理、排队等待，正在跑的照常跑完。
   `GET /v1/drain` → `{drain, since, active, queued, drained}`；`{"on": false}` 恢复派单。

会话单不参与以上任何一条：它只等目标会话来查收。

worker 90 秒没有心跳算离线；它手上的单子在租约过期后按 3.3 重排或失败。

### 派单策略接口

- `GET /v1/dispatch-policy?project=studio` 返回 `global`、该项目的 `overrides`、过滤后的 `effective`、`version`、`modified_by`、`modified_at`。省略项目时，绑定项目的接入方读取其项目，管理员读取全局。
- 管理员 `PUT /v1/dispatch-policy`，请求体含 `rows`、可选 `project` 和可选当前 `version`（过期返回 409）。`rows` 只写要替换的 `coding`、`other` 或 `design` 整行。没有 `design` 行的旧快照读取时自动补默认行（Codex 订阅、Codex 中转，其他停用），已保存的行不变。每行包含字符串 `description` 和有序数组 `items`。数组的每项含 `adapter`、`account_type`（`subscription` 或 `relay`）和布尔 `enabled`，四种组合各一次。示例 `{"project":"studio","rows":{"other":null}}` 让非编程类恢复继承全局。
- `GET /v1/dispatch-policy/history` 返回最近 20 版的 `versions`。管理员 `POST /v1/dispatch-policy/rollback` 将上一版全局和全部项目快照保存为新版本，可用查询参数 `version` 检查当前版本。
- **来源与分法**。`GET /v1/dispatch-policy/sources?project=studio` 列出四类任务（`coding`、`other`、`image`、`video`）和对外 API（`api`，只在全局）现在的分法和每条来源：`id`、名称、`billing`（`sub` 包月，`api` 按量）、正在用的单数 `running`、可用位数 `capacity`、上限 `limit`、不能用的原因 `status`。今日花费、每日上限和机器名只给管理员。
  来源 `id` 有三种：`sub:claude_code`、`sub:codex` 是订阅号，`local:claude_code`、`local:codex` 是终端自带的 API，`ch:<通道 id>:claude|gpt|image|video` 是模型接入里的一条通道的一种能力。
- `PUT /v1/dispatch-policy` 另收三个字段，可以和 `rows` 一起或单独提交。
  - `plans`：`{"coding": {"mode": "order", "sources": [{"id": "sub:claude_code", "enabled": true, "weight": 0}], "min_quota_pct": 0, "account_pick": "default"}}`。`mode` 为 `order`（按顺序）、`ratio`（按 `weight` 的比例）或 `idle`（占用最低的先用）。`min_quota_pct` 是订阅号剩余额度低于百分之几就换，0 不启用。`account_pick` 为 `default`、`quota`、`rotate` 或 `reset`。项目写 `null` 恢复继承全局。可带 `description`，不带则自动生成。
  - `plans.api`：对外 API（`/openai/v1`、`/anthropic/v1` 的模型调用）自己的计划，写法和 `other` 相同。没有或写 `null` 时与 `other` 相同，`sources` 里 `kinds.api.inherited` 为 `true`。全站共用，带 `project` 返回 422 `GLOBAL_API_ONLY`。任务的 `task_type` 没有 `api`，`rows` 和 `effective` 里也没有。
  - `limits`：`{"ch:<通道 id>:claude": 20}`，来源同时最多几单，`null` 取消。全站共用，只能在全局改。在领单事务里计数，多个工位同时领取也不会超出。
  - `api_extra_slots`：API 任务每台终端另加几个工位，默认 0，仍受内存准入和重任务限制。
  - 没有计划的类别按 `rows` 和 `image_priority` 执行，结果和以前一样。用旧字段改了某一类的顺序，会取代这一类的计划。计划保存时会同步写回旧字段，旧接入方照常读取。
- 管理员 `POST /v1/dispatch-policy/preview` 试算 `{"kind": "coding", "n": 100}`，可带未保存的 `plan`、`limits`、`api_extra_slots`。不建单、不占位。返回每个来源分到几个 `sources`、排队几个 `queued`、卡在哪里 `blocked`（`limit`、`slots`、`quota`、`daily`、`fault`、`none`）。
- 任务详情的 `source_id`、`source_name`、`source_why` 是实际用的来源和选它的原因。途中换来源时随之更新。
- 任务详情的 `task_type_from` 为 `given` 或 `inferred`。查看 `policy_version`、`policy_scope`（`global` 或项目名）、`policy_attempts`（含跳过原因）、`policy_selected` 可追溯本次选择。`policy_overridden` 表示显式指定执行器，`prefer_explicit` 表示显式指定偏好。

### 4.1 工位与项目保底

- **工位**按「机器 × 执行器」计：每台机器上每个已装的执行器默认 5 个（Claude Code、Codex 分开计、分开占；一单占它所用执行器的一个）。
  管理员可按机器、按执行器改：`PUT /v1/slots/{host}/{adapter} {"slots": 0..50}`（仅 admin）。改小不打断在跑的单，降到新数以下前不再接新单；
  0 = 这台机器的这个执行器不接单。额度用尽的执行器工位照算但不接单。
- **公共池** = 所有在线机器上已装执行器的工位之和。
- **项目保底**：`projects.reserved_slots`（默认 1；首次升级时 roan 18、redalert 10、default 7）。
  `PUT /v1/projects/{name}/reserved {"reserved_slots": n}`（仅 admin）；所有未归档项目保底之和超过在线总工位 → `409 RESERVED_OVER_TOTAL`，
  带 `available`（这个项目最多可设多少）、`total`、`reserved_others`。机器离线导致总工位变小不报错，`GET /v1/slots` 的 `reserved_over` 为 true。
- **派单顺序**：在第 4 节之上加一层——候选单先按「所属项目在跑数 < 保底」，再按原来的 `priority`、`created_at`。钉机、会话亲和的单仍只去自己的机器；
  在跑的单从不打断。
- **worker 取用工位**（只加字段）：`/w/register` 的 `features` 带 `"slots"` 的 worker，并发按服务器给的工位；`/w/register` 和 `/w/heartbeat`
  的回复多了 `slots`（`{adapter: n}`）和 `slot_total`。不认识这两个字段的旧 worker 照旧按本机 `AGENT_RUNTIME_MAX_CONCURRENCY`，服务器对它也按它注册的
  `max_concurrency` 派单。
- **机器自报**（可选字段）：`/w/register`、`/w/heartbeat` 可带 `machine: {os, name, model, mem_avail_mb, mem_total_mb, disk_free_mb, disk_total_mb}`。
  macOS 读 `scutil --get ComputerName` 和 `sysctl hw.model`，Linux 读主机名和 `/sys/devices/virtual/dmi/id/product_name`，读不到留空；不报的旧 worker
  用 host 命名。
- **工位图**：`GET /v1/slots`（汇总读，不存新数据）→ `{total, by_adapter, running, queued, longest_wait_s, long_wait, reserved_sum, reserved_over,
  waiting_previous, waiting_previous_tasks, blocked_previous, blocked_previous_tasks,
  machines: [{host, num, online, machine, groups: [{adapter, slots, installed, usable, running, cells}]}], projects: [{name, reserved_slots, running,
  queued, longest_wait_s, waiting_previous, blocked_previous, queue_reasons, color}]}`。只能看部分项目的调用方（项目负责人、项目 Key）看到的别的项目的格子只有 `{"other": true}`，没有单名，
  也看不到备注、内存和磁盘。排队超过 30 分钟时 `long_wait` 为 true，后台提醒管理员加工位或加机器。
- **排队口径（QUEUE-SPLIT）**：`queued`、`longest_wait_s`、`long_wait`、`queue_reasons` 以及各项目的同名字段只算真正等工位（或指定机器不可用）的单。
  续单在等自己的上一张单（同会话前序仍在 `queued`/`leased`/`running`，`require_parent_delivery`）时不计入 `queued`，单独放在
  `waiting_previous` / `waiting_previous_tasks`（每项含 `predecessor_id`、`predecessor_status`、`predecessor_worker_label`、`predecessor_elapsed_s`、
  `message`、`message_en`），不触发 `long_wait`。上一张单已结束（失败、取消、推送失败等）但没有交付代码时，放在 `blocked_previous` /
  `blocked_previous_tasks`，`message` 为「上一张单 t_xxx 没有交付代码，这张单接不下去」。后台据此显示灰色等待行和两个处理动作：
  `POST /v1/tasks/{id}/rerun-previous`（按上一张单的内容新建一张单重跑）和 `POST /v1/tasks/{id}/start-from-latest`
  （解除续接依赖，改为从项目默认基线的最新代码开始）。概览页的「排队」数字与 `queued` 同口径。
- `GET /v1/projects` 的每个项目多了 `reserved_slots`、`slot_running`、`slot_queued`、`longest_wait_s`、`color`；`GET /v1/workers` 的每台多了
  `machine`、`slots`、`slot_total`、`slot_running`、`slot_aware`。

### 4.2 新单内存门槛（MEM-ROOM）

服务端按主机汇总所有执行器上处于 `leased` 或 `running` 的执行单。可用内存来自最近 120 秒的心跳。缺少可用内存或报告已过期时，沿用原工位规则。

| 任务条件 | 默认估算 | 服务端环境变量 |
|---|---:|---|
| 编码、带仓库检出、重单或分类未知 | 1536 MiB；总内存 8 GiB 及以下的机器 768 MiB | `AGENT_RUNTIME_MEM_PER_ORDER_MB` |
| 非编码、无代码检出且为轻单 | 512 MiB | `AGENT_RUNTIME_MEM_PER_LIGHT_ORDER_MB` |

将 `AGENT_RUNTIME_MEM_PER_ORDER_MB` 显式设为 0 可关闭整条规则。轻单配置需为正整数，非法值回落到 512，最终取值不超过常规单估算。排队时按候选机器的轻重规则判断，领取后沿用该单已记录的分类。

- 各代共用一份任务组预算。工位后台读取旧代任务记录，校验进程归属后汇总进程树 RSS。Linux 同时上报任务组实占 `orders_used_mb`（扣除可回收的非活动文件页）和软限速线 `orders_high_mb`。旧任务即使已运行数小时，仍计入整组实占。不能测量时保留未知状态。
- 主机实测可用量已扣除实际占用。任务可用量 `mem_available_mb` 取主机可用量与任务组软限速线剩余量中的较小值。工位领单时补报即时读数，收紧两次心跳之间的预算。服务端在分配事务内重算共享余量 `mem_room_mb = max(0, mem_available_mb - mem_margin_mb - mem_young_mb)`。
- `mem_young_mb` 只预留近期任务尚未用到的部分。常规任务在领取后 10 分钟内按估算减去已用量，最低为 0。轻任务和未测到占用的任务使用 90 秒窗口。完全没有逐单采样的旧版工位默认沿用实测门槛。
- 默认常规任务的门槛是扣除近期预留后至少 1 GiB。8 GiB 及以下机器的安全余量 256 MiB 已包含在内。任务可用量低于 1 GiB 时保留原有暂停规则。显式配置的任务估算仍按配置判断。
- 持续内存压力会暂缓新任务。Linux 在可用量低于 1 GiB 且 PSI 偏高时计入，macOS 只计系统的 critical 级别。连续 3 次偏高后暂停，连续 2 次正常后恢复。单独使用交换空间不触发暂停。
- 管理员在终端详情查看工位保护自检。心跳中断超过 90 秒后恢复时，服务端保留最近 8 段有内存证据的记录。概览「待处理」和终端详情显示近 24 小时的 UTC 时段。同组内存耗尽计数增加时显示内存用尽，只有低内存读数或压力信号时标为疑似。主动离线不记录。
- 余量足以容纳候选单才允许领取。若只能容纳轻单，继续检查队列中符合条件的单。钉机单等原机器，不打断、切换或改派运行中的任务。
- `GET /v1/workers` 和 MCP `list_workers` 的 `mem_room_mb` 是共享余量。`mem_room_orders` 和 `mem_room_light_orders` 分别按常规和轻单折算，不可相加。`mem_light_only` 说明仅能接上述轻单，`mem_short` 说明两类都接不了。任务排队原因 `memory_short` 按该单实际类型判断。
- 工位已满的执行器显示「已满」。有可用工位才显示内存限制。保留安全余量后，如果仅因近期预留而连轻单也接不了，`mem_young` 为仍有预留的单数，`mem_resume_at` 为按当前心跳读数、预留依次到期后首次能接一张轻单的 UTC 时间。无法估算时为 `null`，提示「几分钟内恢复接单」。若预留全部释放后仍接不了一张轻单，「内存不足」显示实测可用值。有机器详情权限时可悬停查看实测可用内存、安全余量、近期预留和剩余可接单内存。
- `mem_status_label`、`capacity_summary` 和 `queue_reason_text` 的内存提示按 UTC 给出时刻，英文版字段以 `_en` 结尾。后台原样显示，不换算成浏览器本地时间。`mem_resume_at` 和 `queue_mem_resume_at` 照旧返回。原因码不变。
- Linux 读取 `MemAvailable`。macOS 将 `vm_stat` 的 free、inactive、speculative、purgeable 页数相加，按实际页大小换算。该数值是估算值，不能直接代表内核的内存压力等级。

### 4.3 资源守护：残留清理与红线（worker 侧，`worker/resguard.py`）

全部在 worker 上完成，不依赖服务端版本；服务端只会多收到几个心跳字段，不认识就忽略。

- **每单结束**。CLI 单独建立进程组，每次领取生成独立的 `AR_WORKER_SCOPE` 标记。成功、失败、取消都会收尾。主进程退出后先清理进程组及仍带标记的子进程，再等输出管道关闭。Linux 同时校验进程启动时间及 systemd 单元，macOS 复核标记并排除另由 launchd 管理的服务。任务标识 `AR_WORKER_TASK` 继续用于活动监测。
- **共享内存**。跟踪器仍按创建时间、进程引用及归属清理本单产生的共享内存文件。目录统一交给常规清理的第一阶段，即使磁盘已达标也检查。
- **临时目录**。仅检查本用户的 `/tmp/tmp.*` 代码副本和 `/dev/shm` 残留目录。整树至少 6 小时未修改、无进程占用、无在跑任务认领才可删除。占用或仓库状态无法确认时保留。只在本地核对 Git 状态和远端跟踪引用，保留未提交或未推送的工作。清理详情的 `cache_steps` 列出保留路径、字节数和原因。执行器的私有 `/tmp` 隔离会单独提示。
- **周期清扫**（`AGENT_RUNTIME_GUARD_SWEEP_SECONDS`，默认 600 秒）：对已结束（包括上一次运行留下）的单再收一遍残留进程和 `/dev/shm`；把不在用的任务目录里的渲染中间帧目录删掉。
- **渲染中间帧**：统一放在 `<任务目录>/.ar-render/`，路径通过环境变量 `AR_RENDER_DIR` 和提示词里的一句话告诉 agent。目录在任务目录里，沙箱里的 agent 也能写。每单结束都会删除（会话目录跨步保留，`.ar-render` 照样删）。worktree 单会把它写进 `info/exclude`，避免被 `git add -A` 带进提交。
- **红线**（每 `AGENT_RUNTIME_GUARD_SECONDS`，默认 30 秒读一次）。缺省或非法的值回落到默认值，并在日志里写一行 `guard:` 警告。

  | 配置 | 默认 | 超线错误码 |
  |---|---|---|
  | `AGENT_RUNTIME_GUARD_DISK_FREE_GB`（工作盘剩余，GiB，0 = 关） | 所有机器均为 2 | `LOW_DISK` |
  | `AGENT_RUNTIME_GUARD_MEM_AVAIL_MB`（可用内存，MB；0 = 关） | 512 | `LOW_MEM` |
  | `AGENT_RUNTIME_GUARD_SWAP_PCT`（swap 已用 %；只在 swap 大小固定的 Linux 上看；100 = 关） | 90 | `SWAP_FULL` |
  | `AGENT_RUNTIME_GUARD_SHM_PCT`（/dev/shm 已用 %；100 = 关） | 85 | `SHM_FULL` |

  注册和心跳回复中的 `machine_num` 对应后台机器编号，0 也是有效编号。显式配置优先。`AGENT_RUNTIME_GUARD_DISK_FREE_GB_BY_MACHINE` 按编号、worker 名或主机名匹配，优先于 `AGENT_RUNTIME_GUARD_DISK_FREE_GB`。未编号机器也默认使用 2 GiB。`AGENT_RUNTIME_GUARD=0` 关闭红线（每单结束的清理照常做）。
- **超线处理**：先跑标准清理，包括已结束单的残留进程和 `/dev/shm`、不在用的任务目录里的渲染帧、超过 2 小时的本用户 tmp 包（仅 `LOW_DISK`），然后跑常规清扫（服务端确认可删的已结束任务工作区、半截下载、缓存、环境）。这一步删掉的目录里，证据类文件（默认 `*evidence*,*.log,receipt*`，可用 `AGENT_RUNTIME_GUARD_EVIDENCE` 改）先打包到 `<工作根>/.evidence-archive/`；单个文件上限 16 MB，单个归档上限 64 MB，归档总量上限 512 MB，超出时删最旧的。首次采样完成前、清理和复测期间、超线停领期间均不领新单，也不视为空闲，不执行升级。恢复后按实际在跑任务数决定是否升级。清理后仍超线就停止领新单（服务端拿到单前无法区分轻重，所以整体停领），心跳继续，续租不受影响。标准清理每 `AGENT_RUNTIME_GUARD_CLEAN_GAP_SECONDS`（默认 600 秒）最多跑一次。
- **恢复**：工作盘默认在低于 2048 MiB 时告警，读数达到 2048 MiB 即恢复。读取失败不能解除已有低盘状态。显式设置的其他正数磁盘红线保留 max(1 GiB, 10%) 的恢复余量。内存恢复余量为 max(256 MB, 20%)，百分比低 5 个点。
- **心跳字段**（只加字段）：`error_code`（第一个生效的码，没有时为 `null`）、`error_codes`（全部生效的码）、`guard: {enabled, codes, since, readings, limits, last_cleanup}`。

---

## 5. 三种接入

### 5.0 一键接入（推荐）

接入是后台里的标准流程，不用手改配置：

1. 管理员在 /admin 点「添加接入方」（主页面设备卡标题行，或右上角「成员与接入」里的接入方卡）填：名字、类型（下单方 / 会话）、客户端、实例名。
2. 后台给出一条命令（内含一次性接入码 `ecc_...`：15 分钟有效、只能用一次、服务器只存 sha256）：

   ```bash
   curl -fsSL --retry 5 --retry-delay 3 --retry-all-errors --connect-timeout 10 'https://<你的实例>/install/connect.sh' | bash -s -- --code 'ecc_...'
   ```

3. 在**要接入的那台机器**的终端里跑这条命令（不要交给 AI 助手代跑：它跑在自己的环境里，会用掉接入码却配不到这台机器）。脚本用接入码换到这个接入方自己的 Key，直接写进对应客户端的配置：

   | 客户端 | 写到哪里 | 需要 |
   |---|---|---|
   | Claude 桌面 | macOS `~/Library/Application Support/Claude/claude_desktop_config.json`，Linux `~/.config/Claude/claude_desktop_config.json`：合并 `mcpServers.<实例名>`（`npx mcp-remote`） | node / npx |
   | Codex 桌面 / CLI | `~/.codex/config.toml`：`[mcp_servers.<实例名>]`，`url` + `http_headers` | |
   | Claude Code | `claude mcp add --scope user --transport http <实例名> ...` | `claude` 命令 |
   | 命令行 ar.py | `~/.config/agent-runtime/client.env`（600）：`AGENT_RUNTIME_SERVER_URL`、`AGENT_RUNTIME_CLIENT_KEY` | |

   - Key 不经过浏览器，脚本也不打印它；写入的配置文件权限是 600。
   - 已有的配置文件先备份成 `<文件>.bak-<时间>`，其它内容原样保留；同一个实例名再接一次是替换，不会写出两份。
   - 机器上缺东西（如没有 node / npx）时，脚本在动任何文件之前停下并说明怎么装；这时接入码还没用掉，装好后同一条命令再跑一遍即可。
   - **同一条命令可以重跑**：配置没写成（或跑错了机器）时，15 分钟内把同一条命令再跑一遍即可——同一个接入方换一把新 Key，
     前一把立刻失效，后台不会多出一行。这把 Key 一旦连通过（有过一次调用），这条命令才算用完（401 `CONNECT_CODE_USED`）。
   - 给同一个名字重新「添加接入方」时，之前生成的、还没连通的命令全部作废（401 `CONNECT_CODE_VOID`），它们留下的没用过的 Key 一并吊销；
     已经连通的 Key 不受影响。以最新那条命令为准。
   - 类型是会话时，脚本最后打印这个会话的标准启动提示词（5.4 节，会话名已填好）。
4. 重启客户端。它第一次调用 ROAN OS 时，后台这一行从「未连通」自动变成「已连通」。

**实例名**是写进客户端配置的名字（`mcpServers` 的键），默认取实例域名的第一段（`agents.example.org` → `agents`），可在表单里改。

**程序（REST）**没有要配置的机器：选「程序 REST」，后台直接显示一次 Key（同 2.1），放进程序自己的密钥配置里。

接口（脚本和后台用的就是这些）：

```
GET  /v1/connect/options              （admin）默认实例名、可选的客户端类型
POST /v1/connect                      （admin）{"name", "kind", "client_type": "claude_desktop"|"codex"|"claude_code"|"ar", "instance"}
                                      → 201 {"id": "cc_...", "code": "ecc_...", "command", "expires_at", ...}
GET  /v1/connect/{id}                 （admin）state: waiting | expired | claimed（命令跑过，Key 还没调用过）| connected | void（被更新的命令取代）| revoked
POST /v1/connect/claim  {"code"}      只认接入码，不需要别的凭证；Key 连通之前可重复调用（每次换一把新 Key）。→ {"key", "client_type", "server_url", "instance", "kind", "name"}
                                      ?check=1 只查这个码是给什么客户端的，不消耗、不返回 key；?format=sh 返回 name=value 文本
GET  /install/connect.sh              公开；脚本本身不含任何密钥
```

接入码无效 / 已用完（Key 已连通或已吊销）/ 过期 / 被更新的命令取代：401 `CONNECT_CODE_INVALID` / `CONNECT_CODE_USED` / `CONNECT_CODE_EXPIRED` / `CONNECT_CODE_VOID`。

下面 5.1–5.3 是手工配置的写法，作为备选。

### 5.1 MCP

派单划分规则随 MCP 服务端说明和 `submit_task` 工具说明下发，已接入的连接器无需重装。每次会话开始时调用一次 `get_dispatch_rules`。签发给本人的密钥默认获取默认项目（绑定项目）的规则，可传 `project` 获取本人有权限的其他项目规则；项目共享连接器密钥获取所属项目的规则。个人密钥有多个项目时请先调用 `list_my_projects()`，再传 `project` 获取该项目规则。`local` 模式下，除非用户明确说「派出去」，都在本机做。`custom` 模式仅勾选的情形留本机，其余派给算力池。先列出勾选的留本机情形，再依次下发项目和当前密钥的补充规则原文。服务端不解析自然语言，系统硬性规则始终优先。切换到其他模式只暂停下发，保留已保存的内容。下表为 `pool` 模式。

| 规则 | 说明 |
|---|---|
| 默认 | 任务都派给算力池。 |
| 只有这三种留在本地 | 必须用本机文件、屏幕或本机登录状态的；用户正在和你来回讨论、还没形成明确任务的；用户明确说「本地做」的。 |

派出去之前用一句话告诉用户「这件我派给算力池」，派完给出单号；不需要先征求同意。用户说「本地做」时以用户为准。

地址 `https://<你的实例>/mcp`，Streamable HTTP，无状态，请求头 `Authorization: Bearer <接入方 Key>`。

工具：

| 工具 | 用途 |
|---|---|
| `create_project(name, repos?, confirm_similar?, trusted?, access_mode="full")` | 创建项目，默认完全访问。仅本站管理员可选 `sandbox`。忽略旧参数 `trusted`。仓库关联仍单独审批 |
| `request_project_trust(project, reason?)` | 不传理由时查询执行权限和最近审批结果。完全访问关闭时，创建者或负责人可传理由申请开启 |
| `list_my_projects()` | 列出可用的未归档项目，绑定密钥只返回绑定项目。没有项目时另返回 `next`，按密钥权限说明如何新建，语言跟随密钥所属成员的页面语言，默认中文 |
| `get_dispatch_policy(project?)` | 只读，返回全局策略、项目覆盖、生效策略、版本与修改信息 |
| `get_dispatch_rules(project?)` | 只读，返回项目当前的派单方式、偏好和规则文字（自定义时含项目和当前接入方的补充规则） |
| `submit_task(prompt, title, kind, target, adapter, idempotency_key, session_key, repo, base_ref, push, timeout_s, idle_timeout_s, priority, submitter, client, client_app, attachments, project, task_type, notify, continue_from?, append_if_active=false)` | 下单或按 3.4.1 自动追加。自动模式用 `appended` 判断实际结果 |
| `append_task(task_id, prompt, idempotency_key?, attachments?)` | 只追加到指定执行单，失败不建续单。通过 `get_task_status` 或 `get_task_result` 的 `additions` 查回复 |
| `list_events(since?, limit=200, ack?)` | 拉取派单回执。传入字符串 `ack` 先确认至该 seq 再读取，省略则只读。所有有权的 `finished` 回执顶层带完整 `outputs` 与 `verification`；每页最新 20 条 finished 回执内至多 60 个就绪文件带短期 `download_url`，其余带 `download_path` 与 `links_deferred`（重新调用 `get_task_result` / `list_events` 取新链）。把可点击文件链接随完成回执交给用户，不自动下载或执行文件。 |
| `get_task_status(task_id)` / `get_task_result(task_id)` | 看状态 / 读结果（运行单顶层带 `outputs` 与 `verification`；`outputs` 的短期链接过期后重新调用取新链，不自动下载或执行文件） |
| `list_tasks(status, to, submitter, limit, overdue)` | 下单方看自己发出去的单子进度；`overdue=true` 只看超时未收的会话单 |
| `redirect_ticket(task_id, target, to_run, adapter)` | 把还没被收的会话单改投给另一个会话，或转成执行单 |
| `cancel_task(task_id)` | 取消（接入方 Key 只能取消自己的） |
| `list_workers()` | 设备和执行器状态 |
| `cleanup_machine(host)` | 仅管理员 Key：让这台机器下次心跳时立即清理一次，返回 `request_id`（见文末「立即清理」） |
| `check_inbox(target, status)` | 会话查收（同时算一次心跳） |
| `ack_ticket(task_id)` / `done_ticket(task_id, receipt)` | 会话收单 / 交回执 |
| `list_sessions()` | 各会话的未收、在办数和在线状态 |
| `create_upload(...)` / `complete_upload(...)` | 传附件 |

连接器配置模板（各客户端的配置写法以其当前文档为准，要点只有两个：地址和 Bearer 请求头）：

```bash
# Claude Code
claude mcp add --transport http scheduler https://<你的实例>/mcp \
  --header "Authorization: Bearer ark_c_..."
```

```jsonc
// Claude 桌面版：claude_desktop_config.json（经 mcp-remote 转接）
{ "mcpServers": { "scheduler": {
    "command": "npx",
    "args": ["-y", "mcp-remote", "https://<你的实例>/mcp", "--header", "Authorization: Bearer ${SCHEDULER_KEY}"],
    "env": { "SCHEDULER_KEY": "ark_c_..." } } } }
```

```toml
# Codex：~/.codex/config.toml（Key 放在环境变量 SCHEDULER_KEY 里）
[mcp_servers.scheduler]
url = "https://<你的实例>/mcp"
bearer_token_env_var = "SCHEDULER_KEY"
```

`/mcp` 只接受来自实例自己域名和本机的请求（Host / Origin 校验）；经别的域名转发会被拒绝（421 / 403）。

### 5.2 REST

```bash
BASE=https://<你的实例>; KEY=ark_c_...

# 下一张执行单（带幂等键）
curl -sS -X POST $BASE/v1/tasks -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"prompt": "把 README 里的安装步骤核对一遍", "idempotency_key": "readme-check-001"}'

# 看状态、读结果、取消
curl -sS $BASE/v1/tasks/sample_task          -H "Authorization: Bearer $KEY"
curl -sS $BASE/v1/tasks/sample_task/result   -H "Authorization: Bearer $KEY"
curl -sS -X POST $BASE/v1/tasks/sample_task/cancel -H "Authorization: Bearer $KEY"

# 下一张会话单
curl -sS -X POST $BASE/v1/tasks -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"kind": "inbox", "target": "planner", "title": "排下周计划", "prompt": "……"}'

# 会话：查收 → 收单 → 交回执（用这个会话自己的 Key）
curl -sS $BASE/v1/inbox/planner -H "Authorization: Bearer $KEY"
curl -sS -X POST $BASE/v1/tasks/sample_task/ack  -H "Authorization: Bearer $KEY"
curl -sS -X POST $BASE/v1/tasks/sample_task/done -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" -d '{"receipt": "已排好，见共享文档第 3 节"}'

# 一张运行超过 2 小时或 5 分钟无进展就显示提醒的执行单
curl -sS -X POST $BASE/v1/tasks -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"prompt": "……", "timeout_s": 7200, "idle_timeout_s": 300}'

# 超时未收的会话单；把其中一张改投给另一个会话
curl -sS "$BASE/v1/tasks?overdue=true" -H "Authorization: Bearer $KEY"
curl -sS -X POST $BASE/v1/tasks/sample_task/redirect -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" -d '{"target": "reviewer"}'

# 我发出去的单子
curl -sS "$BASE/v1/tasks?submitter=<我的名字>&status=queued,running" -H "Authorization: Bearer $KEY"
```

### 5.3 ar.py

`ar.py` 读 `~/.config/agent-runtime/client.env`（一键接入写的就是它）：`AGENT_RUNTIME_SERVER_URL` = 基址，
`AGENT_RUNTIME_CLIENT_KEY` = 自己的接入方 Key。同名环境变量优先于这个文件；两处都没有 Key 时才用 `AGENT_RUNTIME_API_KEY`。
已入网的机器上两种 Key 都没有时，`ar.py` 自动用本机 worker 的配置文件（`~/.config/agent-runtime/worker.env` 或 `env`，
即装 worker 时写的那个）里的 `AGENT_RUNTIME_WORKER_TOKEN`，并且只打**同一个文件里**的服务器地址：凭证和地址成对，
不会拿 worker 凭证去打别处的地址。`inbox`、`ack`、`done`、`submit --kind inbox`、`get`、`wait` 都能用（权限见 2.4），不需要另外配置。
机器上若留着一把旧的总 Key、而它的服务器已经不在（连不上），`ar.py` 会改用本机的 worker 凭证并在标准错误里说明。

这些客户端命令只用 Python 标准库，系统自带的 `python3` 就能跑（不需要 httpx，也不需要虚拟环境）；
`ar.py server`、`ar.py worker`、`worker-check` 仍需要各自的依赖。

```bash
ar.py submit "指令正文" [--title T] [--key 幂等键] [--session 续聊键] [--adapter claude_code|codex] [--file 路径 ...]
ar.py submit "指令正文" --kind inbox --target <会话名> [--as <自己的会话名>]
ar.py get|result|cancel <id>         ar.py wait <id> [--timeout 秒]      ar.py events <id> [--after N]
ar.py submit "指令正文" --timeout-s 7200 --idle-timeout-s 300    # 这张单的提醒阈值，见 3.3.1（0 = 关闭）
ar.py redirect <id> --to <会话名>     ar.py redirect <id> --run [--adapter A]    # 没人收的会话单：改投 / 转执行单
ar.py message <id> "下一步" [--key 幂等键]
ar.py inbox <会话名>                  # 没有新单时输出「无新任务 <UTC>」，退出码 0
ar.py ack <id>                        ar.py done <id> "回执"   （回执写 - 则从标准输入读）
ar.py workers                         ar.py drain on|off|status    # on / off 需要总 Key
```

### 收件单与合并请求

编程单成功推送改动后，后台按续单链维护一条待合并记录。原有的 `merge_pending` 回执写给项目负责人名下未吊销的接入密钥，AI 会话需要主动读 `list_events`、`list_merge_requests` 或 `get_project_board` 才能发现它。发给个人的普通收件单只有指定收件箱会收到，机器不会领取。

负责人会话用 `check_inbox` 查收系统提醒。管理员在「成员与接入 → 接入方」为项目选择派单人 1，收件地址为该接入方的名称。没有绑定时，只采用该项目明确属于负责人的唯一有效会话密钥。没有可用地址时，管理员的「需要处理」提供设置入口。绑定会话仅凭当前有效的接入身份领取系统提醒、查询并回填转交给它的请求。名称、正文自称的身份或确认声明都不能授权。

有派单权限的成员新建收件单时，在标题或正文写入同项目、本人有权查看完整内容的待合并单编号或完整 `ar/` 分支名，即将请求交给负责人会话执行。原收件人和正文保留，原单带 `merge_linked=true`，不计入待确认，不用点「收到」。未关联的普通消息仍需收件人确认。REST 和 MCP 可用 `release_requested` 明确是否请求发布，省略时只识别明确的发布请求用语。

负责人会话按以下流程处理。

1. 只对带服务端字段 `merge_instruction` 的提醒执行合并，用 `ack_ticket` 领取该系统提醒。对照 `list_merge_requests` 返回的 `notice_id`、当前任务编号、分支、完整提交号和 `inbox_requests` 中的留言及发布标记。10 分钟未领取时，系统更新同一提醒并追加一次定向 `merge_pending` 回执。管理员会看到「负责人会话未响应」，领取后提示消失。
2. 在项目原有环境审核改动，合入最新主分支，跑相关测试。合并前再次核实远端源提交号。没过的测试在最新主分支上单独跑同一条：主分支也不过的算原有失败，不挡合并，回填时在 `note` 写「主分支原有失败 N 条，未新增」；只有主分支能过、合并后不过的才算新增失败。冲突无法解决、有新增失败或提交号不符时停止，用 `resolve_merge_request` 回填 `state="returned"`，在 `note` 写明退回原因，新增失败逐条写测试名。无需管理员确认。后台不推主分支，不执行发布。
3. 合并成功回填 `state="merged"`、核实的完整源提交号 `expected_commit` 和合并后的完整提交号 `merged_commit`。只在明确请求发布且实际发布成功时加 `published=true`，也可在合并后用同一对提交号补报。服务端校验已记录的交付与会话报告，远端操作结果由负责人会话核实。
4. 同一次交付的留言更新原提醒。新提交复用提醒编号，还没处理完的旧请求因提交号变化退回，发布授权不延续。已因测试或冲突退回的请求按下面的「退回后自动续上」处理。升级不会补发历史提醒。多单关联时，所有结果齐备后原消息才结束，作废不算处理结果。派单人可用 `get_task_result` 或 `list_events` 读取回执。

**算力池的测试核对。** 有失败时，执行方的最终回复必须以下面几行结尾，测试名照抄测试输出：

```
对照主分支 <合并前主分支的完整提交号>
原有失败 <测试名>
原有失败 <条数> 条，新增失败 0 条
MERGE_READY
```

工作机不只看这段文字。它核对条数和测试名，要求每一条既在合并后的测试输出里有失败记录，也在 `main-baseline/`（未改动的同一主分支提交）里有失败记录。缺少结论、格式不对、数量或名称对不上、有新增失败，都会拒绝。没有失败时不需要这段结论。核对结果写入 `result.merge_baseline`，合并记录和回执写明「主分支原有失败 N 条，未新增」。

环境里缺工具而没能运行的检查不算失败，也不算原有失败。仓库的测试把它们标为跳过，并在 pytest 结尾单独输出一行 `没有运行：<检查名> <条数> 条 · <原因>`（本仓库见 `tests/node_tool.py`）。工作机把检查名写入 `result.test_evidence.not_run`，合并记录和回执写明「<检查名>没有运行」，例如「翻译和文案检查没有运行」。跳过的条数与这一行对不上时，这次测试不算通过记录。

**退回后自动续上。** 请求因测试或冲突被退回后，同一成员在同一任务线上交付新提交，系统按原请求（合并，或合并并发布）用新提交号重新请求一次，并照项目的处理方式继续。负责人和派单人各收到一条消息（回执类型 `merge_pending` 带 `resumed=true`，以及 `merge_resumed`）。换了派单人、原请求已撤回、请求人权限已变、项目不再允许成员请求发布时不续。已退回的请求不想再自动续，负责人可用 `resolve_merge_request(state="void")` 撤回。「要我确认」仍需重新确认。连续退回 3 次后不再自动续，改为通知负责人（`merge_handoff`），合并成功后重新计数。

**已退回的记录。** 「已退回」单独列出，不计入「待合并」。之后有两种更正方式，都只改登记，不会再次合并或发布：

- 系统定期按提交关系核对。交付的提交已经在目标分支上时，无论原来是待合并、已退回还是执行失败，都改为「已合并」，并写明由哪个提交合入。标题和时间不作依据。
- 项目负责人、管理员和绑定的负责人会话可以补填，网页用「已合并」「不再需要」，MCP 用 `resolve_merge_request(state="merged" 或 "void")`。会话补填「已合并」须同时提供 `expected_commit` 和 `merged_commit` 两个完整提交号。同一任务线上已有更新的交付时返回 409 `SUPERSEDED`，提交号不符时返回 409 `STALE_MERGE`。每次补填在任务事件里记一条 `merge_backfilled`，包含操作人、时间、前后状态、提交号、说明和原退回原因。

**网页审批。** 本站管理员和项目负责人可在工作台「待处理」、任务行和详情审批同一交付，非管理员不能自审。仅接受网页登录会话。审批与负责人会话领取互斥，按任务编号和完整提交号确认，记录审批人、动作及 UTC 时间。仅合并或同意并发布都会创建合并任务。退回须写原因。执行失败可重试同一提交，新交付需重新确认。

**发布。** 只在明确请求且同意发布时执行项目配置的发布步骤。未配置时，合并后由负责人会话领取带 `release_instruction` 的系统消息。先用 `list_merge_requests(project, state="merged")` 核对任务、源提交、合并提交和 `awaiting_release`，只发布，不再合并。确认线上版本后通过 `resolve_merge_request` 回填两个提交号及 `published=true`。未核实时保持等待发布。

**超时提醒。** 明确请求合并且等待超过 30 分钟时，系统向有审批权限的成员各提醒一次。`list_merge_requests` 的对应记录带 `overdue=true`。没有人请求过的待合并记录不提醒。

指令流、工作台和详情共用 `status_text` 和 `status_text_en`，原始 `status` 不变。转交后显示「已转负责人执行」，领取后显示「负责人处理中」。根据真实回填显示「已合并」「已发布」或「已退回：原因」。

### 5.4 会话的标准启动提示词

**已入网的机器**（装过 worker 的机器）上的会话：不需要 Key，也不用在后台添加接入方，直接用 `ar.py`（它用本机的
worker token，见 2.4）。把下面这段原样交给会话（替换尖括号里的内容）：

```
你是会话「<会话名>」。每 3 分钟做一轮：
1. 查收：ar.py inbox <会话名>
2. 没有单子（输出「无新任务」）：这一轮什么都不做。
3. 有单子：从最早的一张开始，一次一张：
   a. ar.py ack <id>                           —— 先收单，再动手
   b. 按单子的 prompt 把事情做完
   c. ar.py done <id> "做了什么、结果在哪、没做成的部分和原因"
4. 做不了的单子也要 done，回执里写明原因，不要放着不管。
5. 每轮都要查收一次，哪怕手上有事：查收本身就是你的在线心跳。
6. 要给别的会话派单：ar.py submit "正文" --kind inbox --target <对方会话名> --as <会话名>
```

**未入网的机器**上的会话才用接入方 Key：管理员在 /admin「添加接入方」选「会话」，在那台机器上跑一遍生成的命令（5.0 节），
然后用同一段提示词，把三条命令换成 MCP 工具 `check_inbox(target="<会话名>")` / `ack_ticket(task_id)` /
`done_ticket(task_id, receipt="...")`，或 REST `GET <基址>/v1/inbox/<会话名>`、`POST /v1/tasks/{id}/ack`、`POST /v1/tasks/{id}/done`；
`ar.py` 接入的写法不变。

会话状态（`GET /v1/inbox`、MCP `list_sessions`、/admin「会话」卡）：

| `state` | 含义 |
|---|---|
| `online` | 10 分钟内查收过 |
| `backlog` | 有未收的单子，且超过 10 分钟没查收（积压） |
| `idle` | 10 分钟到 1 小时没查收，没有未收的单子 |
| `offline` | 超过 1 小时没查收（或从未查收），没有未收的单子 |

每个会话一行：`target`、`queued`（未收）、`running`（在办）、`succeeded`、`cancelled`、`failed`、`last_poll_at`、`last_client`、`oldest_queued_at`、`state`。

---

## 6. 版本约定

- **只加不改**：已有的路径、字段、状态名、错误码的含义不变；新能力通过新增路径、新增字段、新增错误码提供。
- **新字段都是可选的**：不传 = 旧行为。
- **客户端忽略不认识的字段**：响应里随时可能多出字段；不要对响应做全等比较，按需取字段。
  服务器同样忽略请求里不认识的字段。
- **不认识的 `error_code`** 按它的 HTTP 状态码处理（4xx = 请求有问题，不要原样重试；5xx = 稍后重试）。
- **不认识的 `status` / `state` 取值**：当作「未结束」，继续轮询，不要当成失败。
- 重试提交一律带 `idempotency_key`。

### 变更记录

- 2026-12-17 执行器失败 + 退出码 143/-15/137/-9 改为有限次免费重排。上报 `failed`、`AGENT_FAILED` 且 `result.exit_code` 为 143、-15、137 或 -9 时，统一记为 `AGENT_SIGTERM`。同一任务四种退出码合计前 2 次免费，第 3 次起消耗重试次数。标有 `no_auto_retry` 的任务仍需人工确认（见 3.3）。

## an earlier change 自动清理与磁盘告警

worker 的定时清理和本机低空间清理由独立策略控制。`homecache.low_disk` 按剩余空间和比例判断，两次低空间清理之间至少间隔 30 分钟。空间按 1024³ 字节计 GiB。

- 普通任务结束时仍按原流程回收。对工作根目录或 `projects/<project>/` 的遗留任务目录，worker 向 `POST /w/tasks/cleanup` 发 `{worker_id, ids}`（每批最多 250 个），仅清理返回的 `eligible` 相对路径中本机发现的目录。服务端核对归属、非会话、成功/失败/取消且结束超过 12 小时。旧服务端无法确认时保留。可选的 confirmed 将相对路径映射到 worker 已确认的起始或推送提交号。独立任务仓库必须干净、HEAD 与回执一致且没有其他未合入的本地引用。关联工作树只用 git worktree remove，失败保留。
- 会话沿用原 TTL（默认 7 天，项目会话沿用关闭规则）。清理工作根目录顶层超过 1 小时的 .pull-* 和 *.tmp 临时文件、.state 中同样过期的进程状态临时文件，按 deps.prune 保留每个仓库最新的依赖环境。工作盘可用空间低于 20 GiB 时，常规清理会检查 `<工作目录>/.cache/uv`，只清理空闲的工位缓存，跳过软链接。用户目录下可重建的 ~/.cache/pip、~/.cache/uv、~/.npm/_cacache 沿用各自的清理范围和空间限制。
- 跳过 busy_dirs、locked worktree、指向外部的链接。不全盘扫描家目录。项目清理范围和备份策略见下方 an earlier change。
- 管理员可在工位工作根目录的 `cleanup-keep.txt` 中点名保留任务。用 UTF-8 每行写一个完整单号（如 `sample_task`），空行忽略。主目录和各次重试目录都受保护，删除前重新读取。清单不存在时只沿用原有保护和部署指定的单号。清单无法读取、是符号链接或单号格式有误时，保留所有任务目录，修正后下轮再检查。
- Mac 工位按进程核对打开任务目录及其子项的程序。仅有已识别的虚拟机共享程序时，须由后台确认任务已结束超过 24 小时，且目录内所有文件在最近 24 小时均无写入，才按原流程核实续单、保存文件并清理。清理前再核对进程和写入时间，无法确认时保留。已结束任务仍被程序打开时，清理明细用 `directory_open` 和程序名说明原因。
- `POST /w/heartbeat` 可选 `cleanup` 包含 `at`（Unix 秒）、`removed`（项数）、`freed_bytes`（工作盘可用空间净增，最小为 0）、`free_bytes`（清理后剩余）。旧端可忽略或省略。设备页从 `GET /v1/workers` 的 `workers[].machine.cleanup` 取上次结果，从 `server.disk_free_mb` 取云服务器数据库所在盘余量，沿用设备资源访问范围。`/healthz` 不变。
- 清理步骤抛异常时，`cleanup.notes` 最前面带固定码 `CLEANUP_FAILED`，`detail` 为「清理失败：<步骤名>（<异常类型>）」，`OSError` 另带 errno 名、中文含义和路径（家目录写成 `~`），其他异常不含原文。整轮清理中断时也上报一份最小回执。`list_workers` 的 `machine.cleanup.notes`、机器卡片和关联工单沿用同一内容。出现该码后，下一轮清理在 10 分钟后重试（`AGENT_RUNTIME_CLEANUP_RETRY_SECONDS`，单位秒，最小 60），正常完成仍为 6 小时。
- an earlier change（2026-12-23）按空间目标淘汰：常规清理后工作盘余量仍低于目标时，已结束任务目录按结束时间从旧到新继续删（不受 3 天保留期限制），再删无检出借用的代码镜像和可重新克隆的其他代码库，达标即停。在跑的、有未结束续单的（`/w/tasks/status` 新增布尔字段 `session_busy`）、产物未上传的、工作没能保全的不删。被淘汰的任务目录只留 `.ar-resume.json`，会话记录不在任务目录内，不受影响。单轮上限 `AGENT_RUNTIME_CLEAN_ROUND_SECONDS`（秒，默认 900），到时下轮继续。余量低于目标时，任务结束后和领新单前也会触发，不影响领单。
- 先保全再删（2026-12-23）。常规清理、到期清理、无主目录、孤儿 retry 目录和低磁盘淘汰都先核对本地工作。确认没有未提交改动且提交都已推送的目录可直接删除。有本地工作的，先推任务分支或 `ar/<任务>-rescue`，也可按规则打包并确认服务端已接收。保全失败记为 `salvage_failed`，磁盘写不下记为 `salvage_deferred`，列入 `cleanup.eviction.kept`。目录和改动保留到保全成功，超过 7 天也不强删。旧版工位上报的 `finished_dirs.unsalvaged` 仍可展示。
- 抢救的上限与顺序（2026-12-23）。抢救不拉取远端全部分支，只按 `ls-remote` 的分支提交号判断；仍不能确认时最多取本任务分支、抢救分支和基线分支（`--filter=blob:none --depth=50`，15 秒），取不到就直接推抢救分支。每个目录的抢救最多 60 秒（`AGENT_RUNTIME_CLEAN_SALVAGE_SECONDS`），临时目录最多 200 MiB（`AGENT_RUNTIME_CLEAN_SALVAGE_MAX_MB`）且不超过当时余量的 1/10，超过即中止并记 `salvage_deferred`，保留目录下轮再试。余量低于目标时，一轮先删完所有不用抢救的（任务目录、依赖和构建产物、镜像），再抢救，未提交内容少的在前，上轮延后的在最后。
- 清得动、看得见（2026-12-23）：稀疏检出的 `.git` 里，Git 自己留下的已知结构（`fsmonitor--daemon/`、其套接字和空 cookie、`sharedindex.*`、commit-graph、`FETCH_HEAD`、`packed-refs`、空的 `worktrees/`、超过 12 小时的 `gc.pid` / `objects/maintenance.lock`、指向已推送提交的 `ORIG_HEAD`）核对类型后放行，其余仍拒绝，并在日志写出路径和规则。低于目标时，会话最新和 24 小时内可续接的目录也淘汰，排在其他已结束目录之后，删除前先写好 `.ar-resume.json`；有续单排队或在跑的、结束不足 2 小时的不动。代码副本核对每轮每个仓库只列一次远端，每个目录限 30 秒（`AGENT_RUNTIME_CLEAN_STRIP_SECONDS`，超时记 `strip_deferred`）。指针指向的仓库整个不存在的 worktree 按普通文件处理。`finished_dirs` 可另带 `kept_bytes`、`checkout_checked`、`checkout_ms`，`kept_by_reason` 的键可为 `salvage_failed:<原因>`；`eviction` 可另带 `second_pass{due, removed, kept, not_reached}`。升级重启前先送出最后一份清理报告，最多等 10 秒。
- **没有远端也删得动（2026-12-23）**：
  - `POST /w/tasks/{id}/rescue`（`worker_id, name, size, sha256, mime`；201）、`…/rescue/{aid}/parts`、`…/rescue/{aid}/complete`：执行器把一张**已结束**任务里没有可推远端的未推送改动（未推送提交＋未提交改动的快照）作为 git bundle 交上来。只认任务执行所在机器上的执行器，文件名固定为 `未推送改动-<任务目录名>[-N].bundle`，上限 200 MiB；读回大小一致后才成为该任务的一件产物，任务的状态、结果和回执不变。取用：在有基线提交的仓库里 `git fetch <文件> 'refs/heads/*:refs/remotes/bundle/*'`。旧服务端没有这个接口（404），目录照旧留下。
  - `/w/tasks/cleanup` 与 `/w/tasks/status` 可选字段 `managed_checkout_missing`：稀疏检出没有核对凭据（`managed_checkout_v1`）的原因，只写进执行器日志。没有凭据时，余量低于目标的机器照普通目录先抢救再删。
  - `cleanup.accounting` 可选字段 `held_tasks`、`held_bytes`、`held_reasons`（按规则留下的任务目录和主要原因；达到 100 MiB 时卡片不写「已清到底」）、`oversize`（改动超过 200 MiB 而留下的目录）；`finished_dirs.resume_records`：只剩 `.ar-resume.json` 的目录数，不计入保留。
  - 锁只认 Git 元数据里的（`.git` 下的 `*.lock`、`gc.pid`、`MERGE_HEAD` 等和 `.git/worktrees/<名>/locked`）；被 Git 忽略的文件不算改动；指向目录外的符号链接和 worktree 只删任务目录内的部分。
  - 附属工作树的原仓库在工位目录以外时（任务目录、`repo/` 或更深处的 `.git` 文件指向别处的 `.git/worktrees/<名>`，且对方登记互相对应），原仓库只读：不在其中运行 Git 命令，不写入、不加锁、不清理工作树登记。到期（或空间不足且已不能续接）时，当前提交、该工作树 reflog 与 `ORIG_HEAD` 里远端没有的提交，以及与提交不同的暂存版本，存为 `.bundle`；改动和未跟踪的文件存为 `.tar`，其中 `.git/ar-worktree.json` 记录 `head`、`index`（暂存版本的提交，无则为 null）、`branch`、`deleted`。服务端读回核对后只删任务目录里的文件。原仓库里登记被锁定、有操作进行中、索引有冲突、对象不全或登记对不上时，记 `unsafe_repo` 并写明原因，目录保留。核对后到删除前，对方的 HEAD、索引或登记有变化时记 `dirty`，下轮重来。旧的清理路径遇到任务目录一律保留；非任务目录只在管理员把原仓库列入 `AGENT_RUNTIME_CLEAN_ROOTS` 时，才按附属工作树的一般规则移除。
- 心跳 `cleanup` 与 `machine.cleanup` 新增可选字段：`failures`（最多 50 条 `{step, path, errno, code, reason, where?}`，`where` 是步骤抛异常时的代码位置）和 `failures_total`；`accounting: {total_bytes, free_bytes, target_bytes, reclaimable_bytes, own_bytes?, other_bytes?, inbox_bytes?, exhausted, timed_out}`，其中 `reclaimable_bytes` 含在 `own_bytes` 内，`other_bytes` = 整盘 − 余量 − `own_bytes`；`eviction: {tasks, task_bytes, mirrors, mirror_bytes, repos, repo_bytes, reclaimable_bytes, reclaimable_repo_bytes, kept_total, kept: [{task, bytes, reason, detail}]}`。`inbox_bytes`（信箱检出，含在 `other_bytes` 内）和 `space.inbox`（含在 `space.repos` 内）单独标出，清理不删它们。`exhausted: true` 表示全清完也达不到目标，需要人处理，不带 `CLEANUP_FAILED`。
- 深度清理（L3）删除工作根目录内已结束任务目录下的 `__pycache__`：只删内容全部是 `.pyc`、旁边有对应 `.py` 的目录。Git 已跟踪的、`outputs/`、`.ar-*` 目录、带保留标记或被进程占用的任务目录不动。结果记在 `cleanup.deep.auto_freed`。
- 各站点的 disk-monitor 和设备页默认在可用空间低于 2 GiB（2048 MiB）时告警。新鲜心跳达到 2048 MiB 即恢复。按 host 在 30 分钟内对低盘告警去重，同一收件人的未处理告警会在恢复时关闭。告警本身不改变工位或切单。
- 每个站点首次升级时，将已保存的 5、8、10、20 GiB 红线一次性改为 2 GiB，其他自定义值保留。管理员仍可通过 `PUT /v1/settings/disk/{host}` 逐机修改，设备页使用 `machine.disk_limit_gib`，不会在重启时覆盖人工设置。
- `list_workers` 的 `checkout_disk.warning_2gib` 仅表示物理剩余空间低于 2 GiB，读数未知时为 `null`。旧字段 `warning_10gib` 同步返回相同值。检出空间估算独立计算。

## an earlier change 项目自动清理

在各机 worker 环境中配置，沿用 an earlier change 的定时和低空间触发。下表仅为示例，路径按实际检出位置替换。两个列表均用逗号分隔，默认空。只登记可信的项目目录，支持 `~/`，不接受家目录本身、文件系统根、相对路径和符号链接根。无效根会记录告警。

例如，可设置 `AGENT_RUNTIME_CLEAN_ROOTS=~/example`，并用 `AGENT_RUNTIME_CLEAN_PROTECT` 指定要保留的目录。

保护项支持路径和通配符，命中子项也阻止整目录删除。

- 递归处理一天未写入的临时目录及缓存。名称含 backup 的目录按直接子项修改时间降序保留前 `AGENT_RUNTIME_CLEAN_KEEP_BACKUPS` 份，默认 2。保护项和无法判定的项会额外保留。
- 清除超过一天且未打开的 Git 临时包。每个仓库 24 小时内最多启动一次低优先级 GC，超时 5 分钟。关联工作树和 Git 管理目录都须在授权范围内。干净且空闲的工作树在合入 origin 默认分支后可立即移除，其他分支须三天无写入且已推送。可确定目标的未推送分支会先尝试同名非强制推送，失败保留。
- 心跳 `cleanup.reasons` 和设备页按原因汇总保留次数。码值为 `running`（在跑）、`push_failed`（有未推送提交且推送失败）、`dirty`（有未提交改动）、`locked`（被锁）、`protected`（在保护名单）、`unknown`（无法判定）。不上传本地路径或 Git 输出。
- STD-57b 删前核对：周期清理（`/w/tasks/cleanup` 放行的目录）里，任务目录的 `repo/` 不等于回执、或目录里有 agent 自己 clone 的仓库（含 `repo/` 里嵌套的）时，不再一律保留。worker 在一个临时裸仓库里（借用该仓库的对象，不执行任务仓库自己的 config/hooks，也不改动任务仓库）`ls-remote`/`fetch`（带超时）远端，检查 HEAD、所有引用和 reflog 里的提交是否都已在远端某分支/标签里；工作区（含 assume-unchanged/skip-worktree 隐藏的改动和未跟踪文件，不含 .gitignore 忽略的文件）有改动时先做成一个快照提交。有远端没有的内容就推到 `ar/<task id>-rescue`（不强推；该分支已分叉则推 `ar/<task id>-rescue-<sha 前 10 位>`），推完用 `ls-remote` 核对远端 SHA 一致才删。`repo/` 推往服务端记录的任务仓库（服务端回复里新增的 `repos`，经本机镜像的地址），嵌套仓库推往它自己的 origin（只接受 https/ssh）。任务刚结束时的即时清理不做网络核对，规则不变。
- 新码值：删除的 `already_pushed`（都已在远端）、`unpushed_rescued`（推 rescue 后删）、`dirty_rescued`（未提交改动推 rescue 后删）；保留的 `push_failed`、`dirty`（未提交文件过大推不了）、`no_remote`（没有可信远端，如旧服务端或本地路径 origin）、`unsafe_repo`（仓库有 filter/include 配置）、`git_error`；服务端回复的 `held`（任务 id → 码）里未放行的 `not_finished`、`retention`、`session`、`unknown_task` 也计入。心跳另带 `cleanup.notes`（最多 20 条 `{code, detail}`），detail 只有相对工作根的目录名和固定的错误类别（如 remote unreachable、rejected by the remote），设备页「上次清理」悬停可见。
- an earlier change#（2026-12-17）：`/w/tasks/cleanup` 的 `ids` 可含 `t_<id>-retry-N`（按原任务判定）。任务已终态且结束超过保留期（低盘/立即清理时缩短为低盘保留小时数）即可删，不再看是否推送；会话关联只保留**仍开着且 7 天内有活动**的会话里最新一张跑过的单（码 `session_latest`），同会话更早的单可删。回复另带 `keep_s`（本次保留秒数）和 `tight`；`unknown_task`（服务端没有该任务）由 worker 在目录超过 `keep_s` 后自行删除（码 `unknown_aged`）。worker 另按代码规则删除：`.git` 指向已不存在仓库的 retry 目录（`orphan_retry`）、14 天无任务使用且无检出借用的 `.mirrors/*.git`（`mirror`）、`~/.codex/sessions` 下 14 天（低盘 7 天）未写的 `*.jsonl`（`codex_session`）。零字节普通文件 `.git` 不算仓库（uv 缓存）。立即清理回执附「删除含：…。保留 N 个：会话最新 a、运行中 b。」

### 会话检出瘦身与普通稀疏检出回收

任务状态、清理凭据和抢救包上传均按领单事件记录的工位编号核对，同机其他工位不共享权限。
重派后原工位仍可收尾。没有可验证领单记录时，状态接口返回 `unknown`，已有任务的清理接口保留目录，抢救包上传被拒绝。

手动和自动清理共用同一流程。新版 worker 请求 `/w/tasks/status` 时可选传入 `session_slim_v1=true`。只读预览不申请瘦身授权。服务端只为成功结束超过 2 小时、仍在 7 天会话窗口内的独立 `projects/<project>/<任务号>` 提供候选证据。会话、原生上下文、附件、输出和其他同级内容保留。仅有 `session_latest` 不足以授权。

`snapshot_state_v1=true` 时，每个任务另返回 `snapshot_waiting`，表示工作快照是否仍可能交给下一台工位。只有任务已是终态且 `snapshot_waiting=false`，工位才删除快照保护标记，再按正常规则清理。任务仍在运行、等待续做、查不到、查询失败、旧服务端没有返回该字段，或标记无法读取时，标记和目录都保留。标记的时间不作为依据。核对期间重新写入的标记不删除，预览只读。

- `started.isolation` 记录这一单的命令有没有隔离：`{state, code?, why?}`，`state` 为 `on`、`off`、`refused`、`trusted`（放权）、`own`（Codex 自带）、`unverified` 或 `unknown`。来自开始时的能力自检（`capabilities.items.isolation`）。任务详情的 `isolation` 另带 `text`、`text_en`，旧工位不报时没有这个字段。只供查看，不影响派单。
- 创建副本时，worker 在 `started.repo.checkout` 中记录原始路径列表、范围类型、运行模式、信任状态、来源和固定 Git 元数据的摘要。服务端存储在原有启动事件里。清理时从这份记录计算合法的稀疏规则和索引范围。未记录范围的历史副本只能按旧版全量检出验证。
- 会话候选须有自动会话来源、同一归属、唯一租约和启动记录、工位与目录匹配的推送事件及回执。首次 `attempt=0` 有效。共享、命名、自定义、跨项目、重派无法归属、有续单引用、上传不完整或缺证据的目录不瘦身。
- worker 核对受管镜像、远端分支精确提交、已选对象、本机对象、索引和检出字节。在项目目录锁内请求 `POST /w/tasks/{task_id}/session-slim`。服务端在同一写事务中复查并持久化恢复点，包含 SHA、租约代次、归属摘要和原范围。worker 在 15 秒内再查远端、权限域、镜像对象、进程占用和文件身份，原子交换 `repo/` 与占位文件。交换后再检查，逐文件释放跟踪内容，保留 `.ar-session-slim/.git`。中断残留不会自动转入整目录删除。
- 未指定新基线的直接续单在自己的目录通过 `base_ref` 取回原 SHA。新 worker 在取包前和启动前分别向 `POST /w/tasks/{task_id}/session-restore` 提交 `phase=prepare` 和 `phase=start`，核对本次工位、尝试号、租约时间、代次、父单、仓库、项目和原范围。两次都需收到匹配的授权。原稀疏范围并入续单明确指定的路径。旧全量副本按全量恢复。缺路径、越界、授权不符或最终检查失败时不启动执行器。旧 worker 仍能收到精确基线。
- 普通独立任务可在 `complete`、`/w/tasks/cleanup` 和 `/w/tasks/status` 选择传入 `managed_checkout_v1=true`。服务端仅按已有终态或到期判断附上本工位的检出证据。worker 对照本地检出和产物逐项复核。缺回执、旧重试、审批范围不明、未知文件、未上传或内容不符均保留，不向救援分支提交稀疏缺项。
- an earlier change 要求保留 `outputs/` 原件。任务结束、定时和立即清理只把核验过的 `repo/` 移入同级私有目录 `.ar-finished-*/repo`。再次核对两边的文件和进程占用后，按清单释放检出。若中断，未释放的检出保留在隔离目录，后续扫描不自动处理。已上传文件始终留在原路径，任务目录计入保留数。只有确认无产物时才尝试移除空目录。后续扫描即使收不到检出证明，普通清理也会保留有产物的目录。
- `cleanup.reasons` 中 `session_slimmed` 表示已释放检出，`session_slim_kept` 表示保留，`session_slim_partial` 表示交换后检查或释放中断，现场保留。任务目录仍计入保留数，净释放量沿用整轮磁盘实测值。详见 [托管检出与回收](managed-sparse.md)。
- `snapshot_pending` 表示任务的中途进度尚未核对，与 `running` 分开计数。`cleanup.finished.kept_details` 写明具体原因和下一步。

## 立即清理（管理员手动触发）

除了低于磁盘红线时服务端自动下发，管理员可以随时让一台机器清理一次。清理规则与 an earlier change 完全相同：未推送的提交先尝试推送，推不了的保留。

- `POST /v1/machines/{host}/cleanup`，仅管理员（管理员 Key 或管理员登录），其他身份返回 403 `ADMIN_ONLY`。`host` 取 `GET /v1/workers` 的 `workers[].host`。未知机器返回 404 `UNKNOWN_MACHINE`；离线机器（没有在线的未吊销 worker）返回 409 `MACHINE_OFFLINE`，不排队。
- 成功时返回 `{host, request_id, status:"pending", already_pending, requested_at}`。服务端新建一条 `disk_cleanup_requests` 记录（`tickets` 为空）并写入该机器的 `disk_policy.pending`。机器下一次 `POST /w/heartbeat` 的返回带 `cleanup_now: true, cleanup_id: <request_id>`，只下发一次。若已有尚未下发的清理（自动或手动），直接返回那一条，`already_pending: true`，不会重复下发。
- worker 清理完后在心跳 `cleanup` 里带回 `request_id`，服务端删除该请求，并照常记录上次清理结果。
- 已排队的手动清理不会被低盘告警替换或被磁盘恢复取消：此时跌破红线的告警工单挂在这条请求上，清理结果照常追加到告警工单。
- 设备视图 `machine` 多一个可选字段 `cleanup_request: {requested_at}`：已请求、结果还没回来时出现；结果回来后消失，`machine.cleanup`（`at`、`freed_bytes`、`free_bytes`）是本次结果。
- 管理页终端池每台机器一行有「立即清理」按钮：点后按钮置灰并显示「清理中」，不能重复点；结果回来后自动恢复，并显示"上次清理 时间 · 释放 X GB · 剩余 Y GB"。离线机器按钮置灰。
- MCP：`cleanup_machine(host)`，仅管理员 Key，返回同上。
