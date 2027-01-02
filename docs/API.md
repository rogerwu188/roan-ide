# 对外 API · 派任务（Public API）

外部系统用标准 OpenAI 或 Anthropic 格式调用算力池。管理台「对外 API」（`/admin#apientry`）有两种用法。

| 用法 | 适用场景 | OpenAI | Anthropic | 密钥 |
|---|---|---|---|---|
| [当模型用](openai-entry.md) | Codex、Claude Code 等客户端，以及聊天、客服、中转站。发文字、图片或工具，直接返回文字或工具调用，不建任务。工具由调用方自己执行 | `/openai/v1/chat/completions`、`/openai/v1/responses` | `/anthropic/v1/messages` | 「当模型用」的模型密钥 |
| 派任务 | 程序或自动化流程。建任务、修改代码、交付结果和文件，可返回分支 | `/v1/openai/chat/completions`、`/v1/openai/responses` | `/v1/anthropic/messages` | 程序 REST 接入方密钥 |

## 获取任务密钥

管理员在「对外 API → 派任务」选择归属项目并新建密钥，也可以在「成员与接入 → 添加接入方」选择「程序 REST」。两处管理的是同一条接入方记录，停用会立即吊销这把任务密钥，不能恢复。明文只显示一次，请安全保存到环境变量 `AR_KEY`。项目权限和原有成员连接器、旧接入方下单密钥继续生效。不要使用管理员、执行器或收件会话凭据。

「试一下」选择一把有效密钥，输入一句话并发送，**会创建真实任务**。试用按所选接入方的项目权限执行，管理页只发送密钥编号。今日请求数按 UTC 统计通过鉴权的标准接口及 `/v1/tasks` 请求，包括查询和试用。今日 token 与美元按任务结算日汇总，报价不完整时美元显示「—」。

两类密钥不能互换。旧别名 `POST /anthropic/v1/messages` 按密钥类型分流，任务密钥沿用原有行为。新客户端请用下表的正式基址。需要直接提交或跟踪原生任务时，可用 `POST /v1/tasks`、`GET /v1/tasks/{id}`，用同一把程序 REST 密钥作为 Bearer。任务记录的来源为 API，下单端为「程序」。

| 协议 | base_url | 鉴权 |
| --- | --- | --- |
| OpenAI | `https://agents.roan.example.com/v1/openai` | `Authorization: Bearer <Key>` |
| Anthropic | `https://agents.roan.example.com/v1/anthropic` | `x-api-key: <Key>`，也接受 Bearer。忽略 `anthropic-version` |

以下路径相对各自 base_url。请求用 JSON，文件用 multipart，流式返回 SSE。Anthropic 客户端若自动再加一层 `/v1` 也可使用。下单可发 `Idempotency-Key`，普通订单直接复用任务幂等键。同一订单重试用同一个键，新订单请用新键。批次按接入方和该键定位整个批次，每项再按 custom_id 区分。

## 新建项目的执行权限

网页、IDE 和个人接入密钥使用 `POST /v1/projects {"name":"demo"}`。手机密钥也可用 `POST /v1/mobile/projects`。MCP 调用 `create_project(name="demo")`。新项目默认完全访问，无需审批。仓库关联、对外 API 的执行限制、安全策略和终端沙箱设置继续生效。

只有本站管理员能在创建时传 `access_mode="sandbox"`，也可以稍后调用 `PUT /v1/projects/{name}/trusted {"trusted":false}`。镜像站由该站管理员管理。创建时忽略旧布尔字段 `trusted`，包括旧客户端固定发送的 `false`。已有项目保留原设置。关闭完全访问后，创建者和项目负责人可在项目页申请重新开启。

| Language | `POST /v1/projects` · `create_project` |
| --- | --- |
| English | New projects have full access without approval. Only a site admin can set `access_mode="sandbox"` or disable full access later. The legacy `trusted` field is ignored on creation. |
| 한국어 | 새 프로젝트는 승인 없이 전체 접근이 기본으로 허용됩니다. 해당 사이트 관리자만 `access_mode="sandbox"`를 선택하거나 나중에 전체 접근을 끌 수 있습니다. 생성 시 기존 `trusted` 필드는 무시됩니다. |
| Español | Los proyectos nuevos tienen acceso total sin aprobación previa. Solo los administradores del sitio pueden elegir `access_mode="sandbox"` o desactivar el acceso total después. Al crear el proyecto se ignora el campo antiguo `trusted`. |

## 允许使用调度工具

`POST /v1/tasks` 和 MCP `submit_task` 使用同一个可选布尔字段 `allow_dispatch_tools`，默认 `false`。以下请求体适用于成员登录会话或 ROAN IDE 的个人 Agent 授权。

```json
{"project":"example-team","prompt":"查看本项目待办，按要求安排任务并汇总结果。","allow_dispatch_tools":true}
```

只有管理员和当前项目负责人可启用。对外 API 密钥、共享连接器、工位凭据和前台助手均无此权限。服务端按当前成员、项目和授权范围校验，拒绝时返回 `403 DISPATCH_FORBIDDEN`。后续任务沿用会话设置，每次提交、追加及开始执行时均需通过权限检查。要变更开关，请新建会话。

- 仅支持 Codex 和 Claude Code。注册及领取时均须声明 `dispatch_tools_v1`。执行器通过环境变量获得仅限当前项目、当前执行租约的 MCP 凭据，无法用它访问 REST。执行结束、取消、换机、租约过期或工位失联后失效。
- 仅开放 `list_workers`、`list_tasks`、`get_task_status`、`get_task_result`、`list_events`、`list_project_sessions`、`list_merge_requests`、`check_inbox`、`ack_ticket`、`done_ticket`、`submit_task`、`append_task`、`update_inbox_branch`。回执确认游标独立。不能创建员工、指定推送分支、发起发布或授予子任务调度权限。
- 子任务保留原提交人和计费归属，正常计入额度。任务详情的 `dispatch_parent` 为发起任务的编号。每个任务累计最多提交 20 个子任务，同时最多 10 个未完成，超过限制分别返回 `429 DISPATCH_TOTAL_LIMIT` 和 `429 DISPATCH_ACTIVE_LIMIT`。同一幂等键重试不重复计数。
- 管理员或项目负责人可在任务详情查看操作记录，或请求 `GET /v1/tasks/{id}/dispatch-calls?limit=100&before=序号`。按序号倒序返回 `calls`，字段为 `seq`、`ts`、`task_id`、`tool`、`result`（`ok`、`denied`、`error`），不记录调用参数或返回内容。第一页省略 `before`。

### 信箱分支

在项目设置中维护允许直接更新的分支，或向 `PATCH /v1/projects/{name}/prefs` 提交 `{"inbox_branches":["inbox"]}`。仅 `example-team`、`sampleproject` 预置 `inbox`，空数组禁用。使用项目已确认的默认仓库，需预先建立目标分支，并为后台的 Git 运行账号配置该仓库的读写权限。系统不向执行器下发仓库凭据。

MCP `update_inbox_branch` 接受 `branch`、`message`、`files` 和可选的 `base_commit`。文件名为仓库相对路径，值为完整 UTF-8 文本或表示删除的 `null`，每次最多 64 个文件、共 1 MiB。修改已有文件时请提供编辑时的 40 位提交号，省略时以调用时的远端分支为基准。

```json
{"branch":"inbox","message":"记录验收结果","files":{"reports/acceptance.md":"测试通过。\n"}}
```

系统只做快进推送。远端同时更新时，系统将本次改动变基到最新提交，最多重试 3 次。冲突返回 `INBOX_CONFLICT`，请基于最新内容处理冲突后重新提交。成功返回 `branch`、`commit_sha`、`changed`，发生推送时还返回 `retries`。

### 自动处理来信

在项目设置中打开「自动处理来信」，或向 `PATCH /v1/projects/{name}/prefs` 提交 `{"auto_letters":true}`。仅 `example-team` 默认打开，其他项目默认关闭。

- **收信**：发给该项目的收件单（`kind=inbox`）自动进入处理。配置了 `inbox` 信箱分支的项目，每分钟另读取一次 `LETTERS.md` 和 `REQUESTS.md`，每封新信建一张收件单。同一编号的内容有改动时追加到原单，原文删除不影响已收的单。系统通知不进入处理。
- **处理**：每封信派一张处理单。询问类直接答复，故障类修复后按项目的合并发布规则处理。涉及花钱、停机器、删数据、密钥和对客户承诺的事项不执行，列出选项后转项目负责人决定。处理失败时换一台机器重试一次，仍失败则转项目负责人并写明原因。
- **答复**：写入收件单。Git 来信同时写回 `REPLIES.md` 或 `REQUESTS.md`。
- **提醒**：收到 10 分钟仍未开始处理，或 60 分钟仍无答复，提醒项目负责人。

`GET /v1/me/inbox` 的 `letters` 返回本人发出和所负责项目收到的来信，`state` 为 `received`、`working`、`answered` 或 `lead`（等负责人决定），`overdue` 表示超时未答复，`letters_overdue` 为所负责项目的超时数量。

## 安全策略与管理接口

管理员在「安全与访问 › 安全策略」（`/admin#security/policy`）查看两项独立设置。

- **任务的安全检查**（`task_level`）。主站默认仅记录（`observe`），允许提交。镜像站默认标准（`standard`），拦截并记录违规任务。也可关闭（`off`）。成员通过桌面端、IDE、MCP 连接器、网页或移动端提交任务时，按本站任务级别检查。成员使用前台助手、生成图片或视频、运行自动化任务时也适用。成员违规不会暂停密钥。
- **对外 API 的安全检查**（`level`）。默认标准（`standard`），也可选严格（`strict`）或关闭（`off`，本站规则仅记录）。镜像站跟随主站。对程序 REST 密钥直接提交的任务（含 OpenAI 和 Anthropic 兼容接口），标准和严格级别拦截攻击行为和违法内容，模型蒸馏仅记录。对外模型 API 还检查模型蒸馏，范围为系统消息（仅复判）和最近 6 条用户消息。

派任务、续单或追加时只检查本轮新增的用户文字，不检查历史对话和系统消息。收件单（`inbox`）在转为执行任务时才检查。服务商已拦截的相同内容在本站 1 小时内不能重复提交，关闭检查后仍生效。

本站拦截对外 API 请求时，在创建任务或开始流式输出前返回 HTTP 400 `safety_policy`。同一密钥 1 小时内被本站拦截满 5 次且占比达到 10%（派任务按任务数计算），或被服务商拦截 2 次，密钥暂停 1 小时（HTTP 429 `safety_paused`）。模型调用还可能返回 HTTP 429 `safety_limited`。收到 429 后按 `Retry-After` 的秒数等待。错误体和计数规则见[模型调用](openai-entry.md)的[安全策略](openai-entry.md#安全策略)。

以下路径相对于站点根地址，使用已有的站点鉴权。管理台会话写入需要 `X-AR-Session: 1`。

| 接口 | 权限与返回值 |
|---|---|
| `GET /v1/settings/safety` | 已通过站点鉴权的用户。返回本站生效的 `task_level`、`level` 和当前用户能否修改的 `editable` |
| `PUT /v1/settings/safety` | 仅主站管理员。提交主站的 `task_level`、对外 API 的 `level` 或两者，未提交的字段保持不变。仍可只传 `{"level":"standard"}`。返回更新后的设置。镜像站只读，写入返回 403「由平台统一设置」 |

| `GET /v1/admin/safety/summary` | 本站管理员。返回 `task_level`、`level`、`editable`、近 7 天拦截总数 `blocked` 和分类拦截次数 `counts`（`attack`、`distill`、`illegal`） |
| `GET /v1/admin/safety/events?page=1&limit=20` | 本站管理员。按时间倒序返回近 30 天的 `events`、`page`、`limit` 和 `has_more`。页码从 1 开始，每页默认 20 条，最多 100 条 |

汇总和记录均可用 `access_method` 按接入方式筛选，取值同「访问来源」，兼容 `ide`（`roan_ide`）。每条记录含 `id`、`at`（UTC）、`access_method`、`key_id`、`key_name`、`mode`（`model` 或 `task`）、`category`、`rule_id`、`action`（`block`、`provider`、`limit`、`pause` 或 `observe`）、`request_id`、`model` 和 `until_at`（限流或暂停截止时间），不保存提问原文。

## model 与 metadata

两边的 `GET /models` 返回 `data` 列表，每项带 `online_executors`（在线执行器数，包含忙碌的执行器）。默认 `auto`，由后台选执行器。指定 `claude-code` 或 `claude-*` 使用 Claude Code，指定 `codex`、`codex-*`、`gpt-*` 使用 Codex。别名只选择执行器。使用 SDK 时仍需填写 SDK 要求的 model、max_tokens 等参数。



下单参数放在请求的 `metadata`，批次放在每项 `params.metadata`。全部可选。

| 字段 | 用法 |
| --- | --- |
| project | 项目名。可用项目只有一个时自动选择，多个时 400 列出可选项目。 |
| session | 项目会话名，也可写 `项目/会话`。会话固定机器和执行器。 |
| create_session | 布尔值。为 true 且指定会话不存在时创建，已关闭的会话不能重开。 |
| machine | 钉机，如 `示例工位`、`示例工位 W2` 或 worker ID。与命名会话互斥。 |
| prefer | 可选的软偏好，取值为 `subscription`、`claude_code` 或 `codex`。省略时按站点规则自动选择。 |
| priority | 整数，越小越先派，默认 5。 |
| title | 任务标题，省略时根据提示词生成。 |
| repo / base_ref | 仓库（如 owner/name）及起始引用（分支、标签或提交）。 |
| push | 需要 repo。true 推送任务分支，字符串指定目标分支，默认不推。启用后，执行器因额度、模型限额或服务方故障停止时，也会把半成品检查点推到同一分支供续做。 |
| timeout_s | 运行提醒阈值，单位秒，默认 0 关闭。只在任务详情和停滞提醒中提示，不停单、不重跑。HTTP 等待时间独立。 |
| idle_timeout_s | 无进展提醒阈值，单位秒，默认 0 关闭。也只提示，不停单、不重跑。 |
| previous_message_id | Anthropic 的上一条 `msg_…`。续聊时只发新增内容。 |

未指定会话时沿用项目现有会话分配规则。没有开放项目会话时，Responses 和 Messages 自动生成会话键。自动分配项目会话的任务在领取前可能还没有会话，此时续聊返回 409。命名会话可跨协议使用。同步请求最长等待 600 秒，建议客户端超时设为 660 秒以上。长任务优先异步提交。

## OpenAI

- `POST /responses` 接收 `input` 字符串或消息数组，`instructions` 放在提示词开头。消息可含文本、`input_text`、`output_text` 和 `input_file`。传 `previous_response_id` 或 `conversation`（上一条响应的 conversation.id、resp_ ID 或含 id 的对象）续聊。
- `background:true` 立即返回 queued。默认同步，等待超时返回 in_progress。用 `GET /responses/{id}` 查进度，`POST /responses/{id}/cancel` 按原权限取消，`GET /responses/{id}/input_items` 取输入列表。任务 queued、leased/running、succeeded、failed、cancelled 分别映射为 queued、in_progress、completed、failed、cancelled。
- 响应 ID 为 `resp_<任务id>`，文本在 `output[0].content[0].text`。usage 包含 input_tokens、output_tokens、total_tokens。metadata 带 task_id、project、session、machine（实际执行机器）、executor、branch、commit_sha，尚未确定的字段可为空。
- `stream:true` 优先于 background。SSE 从 response.created、response.in_progress 开始，输出项和内容块之间发 response.output_text.delta，最后 response.completed、response.failed 或 response.cancelled。流异常发 error。增量粒度由执行器事件决定，缺少中间事件时返回最终文本。
- `POST /chat/completions` 接收 messages，同步返回 chat.completion，流式返回 chat.completion.chunk 和 [DONE]。
- `POST /files` 上传 file，purpose 原样接收。用 `GET /files/{id}` 查文件信息。把返回的 id 用在 `{"role":"user","content":[{"type":"input_file","file_id":"a_…"},{"type":"input_text","text":"概括附件"}]}`。沿用附件大小、过期和单次草稿限制。多文件时第二个起在表单加 `draft_id=<第一份文件的 id>`，同一草稿一次提交。

## Anthropic

- `POST /messages` 接收 system 和 messages（字符串或 text 内容块），max_tokens 不限制执行。返回 `msg_<任务id>`、assistant 的 content 文本块和 input_tokens、output_tokens。成功 stop_reason 为 end_turn，等待超时为 null，可用 metadata.task_id 或消息 ID 通过扩展 `GET /messages/{id}` 查询（也接受原始任务 ID）。metadata.status 表示任务状态。
- `stream:true` 依次发 message_start、content_block_start、content_block_delta（text_delta）、content_block_stop、message_delta、message_stop。
- `POST /messages/batches` 传 requests，每项含唯一 custom_id 和 params。每项一张单。用 `GET /messages/batches/{id}` 查 processing_status 和 request_counts，ended 后 `GET /messages/batches/{id}/results` 逐行读 JSONL，custom_id 对应原请求，result.type 为 succeeded、errored 或 canceled。`POST /messages/batches/{id}/cancel` 取消未结束项。

错误按协议包装，OpenAI 读取 error.message、type、code、param，Anthropic 顶层 type 为 error，读取 error.type 和 error.message。401 authentication_error，403 permission_error（OpenAI code 为 PROJECT_FORBIDDEN），404 not_found_error，400 参数错误或 409 会话冲突为 invalid_request_error。无可用执行器时 503，OpenAI 为 server_error，Anthropic 为 overloaded_error。内部错误 500 api_error。

## 可运行示例

预先设置环境变量 AR_KEY 和 AR_PROJECT。Python 示例分别使用 openai 和 anthropic 包，curl 示例需要 jq。示例会实际下单。

### Python · OpenAI

```python
import os, time
from openai import OpenAI

c = OpenAI(base_url="https://agents.roan.example.com/v1/openai", api_key=os.environ["AR_KEY"], timeout=660)
args = dict(model="auto", metadata={"project": os.environ["AR_PROJECT"]})
r = c.responses.create(input="给出两个测试用例", **args)  # 同步
print(r.output_text)
if r.status == "completed":
    print(c.responses.create(input="细化第一个", previous_response_id=r.id, **args).output_text)
job = c.responses.create(input="列出验收步骤", background=True, **args)  # 异步
while job.status in ("queued", "in_progress"):
    time.sleep(3)
    job = c.responses.retrieve(job.id)
print(job.status, job.output_text)
for e in c.responses.create(input="总结风险", stream=True, **args):
    if e.type == "response.output_text.delta":
        print(e.delta, end="", flush=True)
```

### Python · Anthropic

```python
import os, time
from anthropic import Anthropic

c = Anthropic(base_url="https://agents.roan.example.com/v1/anthropic", api_key=os.environ["AR_KEY"], timeout=660)
def params(text, **meta):
    return dict(model="auto", max_tokens=1024, messages=[{"role":"user", "content":text}],
                metadata={"project":os.environ["AR_PROJECT"], **meta})

r = c.messages.create(**params("列出测试重点"))  # 同步
print(r.content[0].text)
if r.stop_reason == "end_turn":
    print(c.messages.create(**params("展开第一项", previous_message_id=r.id)).content[0].text)
b = c.messages.batches.create(requests=[
    {"custom_id":"a", "params":params("列出验收步骤")},
    {"custom_id":"b", "params":params("列出回归风险")}])
while b.processing_status != "ended":
    time.sleep(3)
    b = c.messages.batches.retrieve(b.id)
for line in c.messages.batches.results(b.id):
    print(line.custom_id, line.result)
with c.messages.stream(**params("写一份测试摘要")) as stream:
    for text in stream.text_stream:
        print(text, end="", flush=True)
```

### curl · Bash

```bash
set -eu
o=https://agents.roan.example.com/v1/openai
a=https://agents.roan.example.com/v1/anthropic
auth=(-H "Authorization: Bearer $AR_KEY" -H 'Content-Type: application/json')
body=$(jq -nc --arg p "$AR_PROJECT" '{model:"auto",input:"列两条建议",metadata:{project:$p}}')
# 同步和续聊
r=$(curl -fsS "${auth[@]}" -d "$body" "$o/responses")
echo "$r" | jq .output
next=$(jq -nc --arg id "$(echo "$r" | jq -r .id)" '{input:"细化第一条",previous_response_id:$id}')
curl -fsS "${auth[@]}" -d "$next" "$o/responses" | jq .output
# 异步和查询
id=$(curl -fsS "${auth[@]}" -d "$(echo "$body" | jq '.background=true')" "$o/responses" | jq -r .id)
curl -fsS "${auth[@]}" "$o/responses/$id" | jq .
# 流式
msg=$(jq -nc --arg p "$AR_PROJECT" '{model:"auto",max_tokens:256,stream:true,metadata:{project:$p},messages:[{role:"user",content:"总结风险"}]}')
curl -fsSN -H "x-api-key: $AR_KEY" -H 'Content-Type: application/json' -d "$msg" "$a/messages"
```

## ROAN IDE 网页授权

1. IDE 打开 `GET /connect/ide?state=<8-256 位 [A-Za-z0-9._~-]>&redirect=<回跳>`。`redirect` 只接受 `roan://auth`
   和 `http://127.0.0.1:<port>/<path>`（无 user、无 fragment），其他一律 400。未登录先去 `/admin?next=…` 登录再回来。
2. 成员点「授权」：`POST /v1/connect/ide/authorize {state, redirect}`（网页会话 + `X-AR-Session: 1`）→
   `{code, redirect_url, expires_in: 300, state}`，浏览器跳到 `redirect?code=eci_…&state=<原样>`；
   点「取消」跳到 `redirect?error=access_denied&state=…`。
3. IDE 换密钥：`POST /v1/connect/ide/exchange {code}`（无需登录，授权码即凭据）→ `{key, email, base_url}`。
   授权码 5 分钟内有效、只能用一次、库里只存 sha256（`connect_codes` 表，client_type=`roan_ide`，
   与 connect.sh 的接入码互不通用）。错误：401 `IDE_CODE_INVALID` / `IDE_CODE_USED` / `IDE_CODE_EXPIRED`。
4. 密钥：成员还没有个人接入密钥 → 新建它；已有 → 不动旧的，另签一把 `client_type=agent`、
   `client_label=「ROAN IDE · <UTC 时间>」` 的密钥，权限与个人接入密钥相同。完整密钥只在这次返回。
   `GET /v1/me/agent-key` 的 `labelled` 列出这些密钥；`DELETE /v1/me/agent-keys/{id}` 单独撤销；
   重置个人接入密钥（`POST /v1/me/agent-key {reset:true}`）不影响它们。
5. 授权、换取、拒绝（已用/过期）、撤销都写 `ide_auth_audit`（邮箱、时间、动作、IP、User-Agent、行 id），
   日志里没有授权码和密钥明文。

## 派单指定模型

- `submit_task` / `POST /v1/tasks` 新增可选 `model`（字符串）与 `reasoning_effort`（只对 Codex 生效）。不带时用管理员设的默认型号和默认强度，不看机器自己的配置。只能用管理员开放的型号，见模型策略。
  用户指定了模型就用 model 参数带上；没指定不要自己选。
- 只给 `model`：按前缀推出执行器（`claude-` → claude_code，`gpt-` → codex，`gemini-` → gemini）。
  错误（都不建单，400）：`MODEL_ADAPTER_UNKNOWN`（推不出，`error_msg` 列出可选模型，`models` 为清单）、
  `MODEL_ADAPTER_CONFLICT`（与显式 `adapter` 或续单会话的执行器矛盾；续单会话冲突沿用 `ADAPTER_CONFLICT`）、
  `BAD_MODEL`（不符合模型名规则，或用于 inbox 单）、`BAD_REASONING_EFFORT`。
- 点名没开放的型号或强度：400 `MODEL_NOT_ALLOWED`，不建单，不替换；`error_msg` 列出可用型号。给了非 Codex 的强度返回 `reasoning_effort_note`。
- `continue_from` 不带 `model` 时沿用原单点名的型号（执行器不变且仍开放时），否则用默认；带了就用新的。
- 任务详情新增 `model_choice`（`source` 默认 / 点名、`named_by`、`allowed_models`）；实际用了范围外的型号时有 `model_violation`。
- 任务行 / 详情新增 `task_model`、`task_effort`；租约下发 `requested_model`、`requested_effort`。只有上报 `task_model_v1`
  的 worker 会领带模型的单；没有可领的机器时排队原因为「没有可用的 <类型> 执行器来跑 <模型>」。
- CLI 明确拒绝模型（不存在、无权限、账号不支持）：任务失败 `MODEL_UNAVAILABLE`，`error_msg` 写明模型、机器、执行器和账号类型
  （订阅 / 中转 / 官方 API），从不换成默认模型；第一次会避开这台机器改派一次同类型执行器。
- `list_models()` / `GET /v1/models`：每类执行器的 `models`（开放的型号）、`default_model` / `default_effort`、`allowed_efforts`、
  `machine_defaults`（执行器上报的当前默认）、`available`（有无在线且可用、支持该能力的执行器）。
- `POST /v1/workers/{worker_id}/gemini`：机器归属人在网页开启或关闭 Gemini，见 Gemini 订阅账号。
- `GET /v1/settings/model-policy` 返回各类模型的默认、可选、备用和推理强度设置。管理员响应中的 `groups[].models[]` 保留 `sources`，新增 `channel_ids: string[]`（提供该模型的通道 ID）和 `subscription: boolean`（订阅账号是否提供该模型）。成员响应不含来源信息。
- `GET /v1/model-channels` 的 `channels[].provider` 为供应商显示名。自建通道的管理员可在本站看到中转站域名。






## 算力池概要 · GET /v1/pool/summary

登录会话或密钥均可读取。原有的终端计数字段不变，另有两个列表：`api_channels` 是本站的 API 通道，`terminals` 是各终端使用各类模型的方式。数据来自已有的检查结果，不会为此接口另外检查通道或终端。

```json
{
  "api_channels": [{
    "id": "ch-demo-1", "name": "示例通道", "kind": "openai", "kind_label": "OpenAI", "kind_label_en": "OpenAI",
    "status": "ok", "status_label": "可用", "status_label_en": "Available",
    "serves": ["gpt"], "models": [{"id": "gpt-5.4-mini", "name": "GPT 5.4 Mini"}]
  }],
  "terminals": [{
    "host": "cloud-00000000000000000000000000000001", "name": "示例云主机", "number": 2, "type": "cloud",
    "access": {
      "claude": {"state": "signed_out", "label": "未登录", "label_en": "Signed out"},
      "gpt": {"state": "api", "label": "使用本站 API", "label_en": "Using site API"},
      "gemini": {"state": "off", "label": "未接入", "label_en": "Not connected"}
    }
  }]
}
```

`api_channels[]`：

| 字段 | 说明 |
| --- | --- |
| `kind` | `bedrock`、`azure`、`anthropic`、`openai`、`teamrelay`、`image`、`video` 或 `other`。`vertex` 为预留值，目前不会返回。中转站、Gemini API 和平台提供的通道为 `other` |
| `status` | `ok` 可用；`off` 已停用、已暂停、未接入或已到期；`quota` 额度已用完或已达今日上限；`error` 不可用、认证失败或状态未知；`waiting` 连接中。具体原因见 `status_label` |
| `serves` | 可提供的模型类别：`claude`、`gpt`、`gemini`、`image`、`video` |

`terminals[].host` 与 `GET /v1/workers` 的 `host` 相同，已撤销或已移除的终端不返回。没有编号时 `number` 为 `null`。`access` 的 `state`：

| 取值 | 说明 |
| --- | --- |
| `subscription` | 使用终端上登录的订阅账号 |
| `api` | 使用本站 API，或使用终端自带的 API |
| `signed_out` | `未登录` 表示从未登录且本站没有可用通道；`登录失效` 表示曾经登录、现在需要重新登录 |
| `quota` | 额度已用完 |
| `off` | 未安装或未接入 |
| `offline` | 终端离线 |
| `unknown` | 状态未知，或 `label` 所写的其他异常 |

权限：

- 管理员查看全部。管理员通过网页授权登录 ROAN IDE 后，IDE 的密钥读取此接口时也按管理员返回；该密钥被限制了可用项目时除外。此规则只适用于本接口，不增加密钥的其他权限。
- 其他成员和密钥的 `api_channels[]` 只有 `name`（固定为「API 通道」）、`kind`（固定为 `null`）、`status`、`status_label`、`status_label_en` 和 `serves`。`terminals` 只包含本来可以看到的终端，名称不使用管理员备注。
- 任何角色的这两个列表都不含比例、单价、金额、地址、密钥和平台来源。

## 镜像站成员额度

默认关闭。金额使用美元（官方计价），以两位小数字符串传递。主站的额度接口返回 404。详见成员额度规则和完整示例。

| 接口 | 权限和用途 |
| --- | --- |
| `GET /v1/me/quota?days=7` | 登录成员或本人密钥查看额度、已用、剩余、厂商汇总、近 7 或 30 天明细及等待任务数。关闭时返回 `{"enabled":false}` |
| `GET /v1/member-quotas` | 本站管理员查看默认设置和全部成员额度 |
| `PUT /v1/member-quotas/default` | 本站管理员设置 `enabled`、`default_usd`、`apply_to_existing`，批量设置仅影响普通成员和项目负责人 |
| `PATCH /v1/member-quotas/{member_id}` | 本站管理员增加额度、设置总额或改为不限。传入 `action`、`expected_limit_usd`、所需金额 `amount_usd` 和可选备注 `note`。原总额不一致返回 409 |
| `GET /v1/member-quotas/{member_id}/log` | 本站管理员查看按时间倒序排列的发放和调整记录 |

`POST /v1/invitations` 和 `POST /v1/members` 可带 `quota_usd`，值为金额字符串或 `"unlimited"`。省略时使用默认额度。用完后新请求返回 HTTP 402 和 `MEMBER_QUOTA_EXHAUSTED`。任务列表和详情在等待额度时返回 `waiting_reason: "member_quota"`。

## 用量对账

后台的 `GET /v1/stats/usage` 按项目权限和 UTC 完成日统计。金额均为官方文本 API 报价折算的美元，不代表实际扣款。沿用 `days=1|7|30|0`（默认 7，0 表示全部）和可选 `project`。传 `by=member` 仍按原权限附加成员统计。

工作台可在 `by=member` 时传 `display_for` 指定当前成员邮箱，管理员可指定正在查看的成员。响应增加 `token_display`，按项目权限显示含运行中任务的用量。任务详情及结果中，`token_usage.display` 给出该任务的同口径明细，旧字段保留原含义。管理员概览的 `overview=true` 响应中，`token_display.today` 已包含当日运行中的用量，`token_display.running` 为图表和排行提供运行中的增量。原报表字段仍只统计正式记录。

管理员查看全部项目且所选日期有普通对外 API 用量时，响应还包含两个字段。

- `api_daily` 按 UTC 日期给出普通密钥的 Token 数，日期范围与 `daily` 一致，空日为 0。
- `api_keys` 按密钥名汇总今日用量，例如 `[{"name":"客服系统","tokens":3500}]`。同名密钥合并，已停用的密钥保留历史用量。找不到密钥名时 `name` 为 null。

原有 `daily` 仍只含任务和前台助手。概览按天加上 `api_daily`，缺省按 0 计算。指定项目、项目受限或非管理员请求均省略这两个字段。

概览使用 `GET /v1/stats/usage?days=7&overview=true`，可带 `project`。这个精简响应保留上述日序列和密钥用量，并提供 `assist_today`（今日前台助手 Token）、`today_projects`（项目、显示名和 Token）、`today_members`（成员 ID、姓名和 Token，仅管理员可查看其他成员）。项目和成员统计只含任务与前台助手。精简响应默认不含金额。管理员界面通过请求头 `X-AR-Usage-Detail: official` 获取今日 Token 按公开单价折算的美元明细。镜像站管理员仍可收到模型权限提醒。

响应顶层及每个 `projects[]` 新增 `reconciliation`，分别汇总全部可见项目和单个项目。

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `accurate_usd` | number 或 null | 已核实用量按官方价计算的金额，包含部分计价单中已核实的部分。 |
| `estimated_usd` | number 或 null | 按同系列型号、标准上下文档或未拆分 Token 估算的部分。与准确金额互斥。 |
| `total_usd` | number 或 null | 准确金额与估算金额之和。任一项有金额即返回合计，均无金额时为 null。 |
| `estimated_count` | integer | 含估算部分的不同任务数。 |
| `unpriced_count` | integer | 仍有无法计价部分的不同任务数。已全部估算或已全部准确计价的单不计入。 |
| `unpriced_reasons` | object | 原因代码到不同任务数的映射，省略为零的项。 |

每种金额没有可计入的记录时为 `null`，已确认用量为零时准确金额为 0。重试换机按各次执行分别计费，同一任务在一个原因下只计一次。有多个原因时各原因的数量之和可能超过 `unpriced_count`。含估算的任务也可能有其他未计价部分。未执行的单排除在外。新统计保留历史缺用量和缺模型的单。旧字段 `usd`、`budget_usd`、`budget` 和 `missing` 维持原口径，按执行段统计缺口，未把估算并入已核实金额。对账页面展示合计时使用 `reconciliation.total_usd`，并单列估算金额。

### 报价和估算

优先使用用量当天的官方快照。历史缺价可采用同型号最近的官方报价。缺少当天快照时触发对应厂商的后台补抓，同一来源合并请求并限频，失败后退避。补抓期间先返回可用的估算。服务启动时分批回算历史缺口，以后每次更新报价后自动重算。已冻结的准确金额保留。

- 同型号无可用价时，按数字版本号先选同系列低于它的最高版本，其次选同系列高于它的最低版本。例如 `gpt-6.3-astra` 可沿用 `gpt-6.2-astra` 的价格和档位，不跨到 `sol`。
- 每个请求按含缓存的输入量选档，上限包含等于上限的请求。整轮用量不能证明长档。分不清档位时立即按标准档估算，收到可核实的请求明细后重新选档。
- 单一型号的可核实总量中，无法拆分类别或缺专用写入费率的 Token 暂按普通输入价估算。已知输出和缓存读取按相应费率计算。原始用量不变。无法核实的型号、缺失或相互矛盾的用量仍按原因列出。

`price_info.as_of` 和 `price_info.sources` 沿用准确金额的报价日期和来源，`price_info.catalog` 表示抓取状态。使用同系列报价估算时，`price_info.estimated` 为 true，`price_info.priced_as` 为借用的型号（多个型号时为数组），`price_info.reason` 为 `missing_official_price`。`price_info.estimates[]` 按报价依据去重。每项包含原型号 `model`、借用型号 `priced_as`、原因 `reason="missing_official_price"`、实际报价日期 `as_of`、官方链接 `source` 和是否因上下文不明选标准档的 `standard_tier`。新报价只消除对应的型号估算，仍缺请求明细的部分继续按标准档估算。

全系列无可用价时，管理员响应增加 `price_alerts[]`，每项包含 `model`、`reason="no_series_price"` 和当前项目、时间范围内的去重单数 `count`。无告警时省略。可用 `unpriced_reason=no_rate` 查看缺报价单号。

### 概览「需要处理」的计价提醒

管理员请求 `GET /v1/stats/usage?days=1` 时，顶层 `price_warnings[]` 提供下列提醒。无提醒或非管理员时省略。订单统计和在用型号按项目权限及 `project` 参数筛选。官方页面的抓取状态由全站共享。

| `reason` | 触发条件与字段 |
| --- | --- |
| `fallback_over_24h` | 实际有用量的 `model` 按同系列 `priced_as` 估算已超过 24 小时。按型号合并，从首次记录借用报价时起算，跨 UTC 日、重启和补抓保留起点。正式报价替换估算后清除。仅因缺少请求明细而使用本型号标准档的单不触发。 |
| `consecutive_price_failures` | 同一官方页面连续至少两次更新失败。`provider` 为厂商，`models` 为涉及的型号，`failures` 为连续次数，`failure` 为最近一次失败原因，`fetch` 表示抓取失败，`parse` 表示价格表无法解析。仅实际尝试计数，成功后清零。 |
| `missing_amount_over_5pct` | UTC 当天成功完成的执行单中，有正数 Token 但整单没有正数准确或估算金额的比例严格超过 5%。`missing` 为此类单数，`completed` 为当天成功完成单数。各次尝试合并到同一单，恰好 5% 不触发。 |

### 按原因分页取单号

请求示例为 `GET /v1/stats/usage?days=7&project=demo&unpriced_reason=no_usage&unpriced_limit=100`。传入 `unpriced_reason` 时才额外返回顶层对象 `unpriced`。其中 `reason` 为筛选原因，`task_ids` 为按单号升序的去重数组，`next_after` 为下一页游标。将非空游标原样传给 `unpriced_after`，保持项目、日期范围和原因不变。游标为 `null` 表示已到末页。`unpriced_limit` 默认 100，范围 1 至 500。未知原因、越界页长或未指定原因却传游标返回 400。筛选单号不会改变汇总金额和数量。

| 原因代码 | 含义 |
| --- | --- |
| `no_usage` | 缺用量明细，例如缺缓存写入时长 |
| `no_model` | 缺少可核实的模型或模型冲突 |
| `no_rate` | 缺少适用的官方报价 |
| `no_context` | 尚缺适用的请求档位证据 |
| `usage_mismatch` | 请求、整轮或历史台账的计数不一致 |
| `pending` | 等待报价或计价 |
| `bad_time` | 用量日期无法核实 |
| `evidence_conflict` | 计价依据与已存记录冲突 |
| `unknown_adapter` | 未识别的执行器 |
| `other` | 其他异常，例如金额格式损坏 |

## 算力池自动化 · /v1/automations

由本站后台按 **UTC** 时间创建普通任务，IDE 离线不影响执行。主站和镜像站分别保存计划、设置和运行记录。任务走现有提交、调度、额度、权限和计费流程，任务详情及列表中 `source="scheduled"`、`source_label="定时"`，提交人是创建者。IDE 通过 `Authorization: Bearer <个人密钥或 IDE 授权密钥>` 访问。管理台会话写入带 `X-AR-Session: 1`。

- 成员可查看和管理自己的计划。项目负责人可查看所负责项目的计划，管理员可查看全部。修改、暂停、恢复、立即执行和删除都只允许创建者操作。个人密钥仍受自身项目授权限制，收件会话、执行器和无个人归属的共享密钥不可使用。站点管理密钥创建任务沿用站点原有开关。
- 计划绑定本站成员实例，删除后用同一邮箱重新加入不会继承旧计划。使用密钥创建时绑定原密钥，网页会话创建的计划无需保持登录。执行时复核成员、密钥、项目权限和归档状态。失效时不创建任务，计划自动暂停。恢复时绑定创建者本次的有效凭据，从下一个未来时刻继续，暂停期间不补执行。
- 每个计划的同一个定时时刻只处理一次。服务恢复时只处理最近一个错过的时刻，超过 24 小时记为跳过。上个任务仍在排队或执行时，本次记为跳过。一次性计划处理后停用，再次启用前须设置未来时间。立即执行可用于已暂停的计划，沿用同一套权限和重叠检查，不消耗下一次定时机会。
- 运行记录按实际触发时间保留 90 天，按运行当时的项目授权展示。删除计划保留任务及有效期内的运行记录。镜像站「清零」只改变历史记录的展示起点，计划、上限和上次任务的重叠检查均保留。

### 操作与 MCP 工具

路径相对站点根地址。MCP 使用同名请求字段，路径参数 `{id}` 对应工具参数 `automation_id`。除新建返回 201 外，成功均为 200。时间字段使用 UTC，时间戳以 `Z` 结尾。

| HTTP 接口 | MCP 工具 | 请求与返回 |
|---|---|---|
| `GET /v1/automations` | `list_automations` | 可选查询参数 `project`。返回 `automations` 数组和 `max_enabled_per_user` |
| `POST /v1/automations` | `create_automation` | 提交计划字段，返回计划对象 |
| `GET /v1/automations/{id}` | `get_automation` | 返回计划对象 |
| `PATCH /v1/automations/{id}` | `update_automation` | 只提交有变化的字段。MCP 放在 `changes` 对象内。时间规则整体替换。返回计划对象 |
| `POST /v1/automations/{id}/pause` | `pause_automation` | 无请求体。暂停后返回计划对象，已提交的任务继续执行 |
| `POST /v1/automations/{id}/resume` | `resume_automation` | 无请求体。检查权限和上限，返回计划对象 |
| `POST /v1/automations/{id}/run` | `run_automation` | 无请求体。每次调用是一次独立请求，返回一条运行记录，检查 `status` 判断是否已提交 |
| `DELETE /v1/automations/{id}` | `delete_automation` | 返回 `{"deleted":"a_…"}` |
| `GET /v1/automations/{id}/runs` | `list_automation_runs` | 可选 `limit`（1–200，默认 50）、`offset`（从 0 开始）。返回 `runs` 数组，按触发时间倒序，`has_more` 为布尔值 |
| `GET /v1/settings/automations`、`PUT /v1/settings/automations` | — | 仅站点管理员。读取或提交并返回 `{"max_enabled_per_user":20}`。整数 0–10000，默认 20。按成员跨项目和密钥合计，调低不强制停用已有计划 |

### 新建示例与计划字段

```http
POST /v1/automations
Content-Type: application/json
Authorization: Bearer <个人密钥>

{
  "name": "工作日检查构建",
  "project": "studio",
  "prompt": "检查构建日志，列出失败项和复现步骤。",
  "task_type": "coding",
  "repo": null,
  "base_ref": null,
  "schedule": {"type": "weekdays", "time": "09:30"},
  "enabled": true
}
```

| 字段 | 类型 | 写入与返回含义 |
|---|---|---|
| `name` | string | 必填，1–120 字符，同时作为任务标题 |
| `project` | string | 必填，项目标识或可唯一解析的显示名，返回稳定项目标识 |
| `prompt` | string | 必填，非空任务内容 |
| `task_type` | string 或 null | `coding`、`other`、`design`、`video`。缺省或 null 由普通任务入口分类 |
| `repo`、`base_ref` | string 或 null | 仓库、基准分支。空字符串或 null 清除指定值。执行时按普通任务规则应用项目当时的默认值，例如编程任务可补默认仓库 |
| `schedule` | object | 必填，下表六种规则之一 |
| `enabled` | boolean | 缺省为 true。PATCH 可设为 false 暂停或 true 恢复 |
| `id` | string | 只读，计划编号 |
| `owner_id`、`owner_name` | string | 只读，本站创建者实例标识和创建时名称 |
| `can_edit` | boolean | 只读，是否为创建者。执行和启用仍需具备当前权限 |
| `next_run_at` | string 或 null | 只读，下一个定时时刻。暂停或一次性计划已处理时为空 |
| `pause_reason`、`pause_reason_text` | string 或 null | 只读，自动暂停原因代码和提示。手动暂停或正常结束时为空 |
| `created_at`、`updated_at` | string | 只读，创建和最近更新时间，包含运行导致的状态更新 |

### UTC 时间规则

| 类型 | schedule 示例 | 含义 |
|---|---|---|
| 一次 | `{"type":"once","at":"2030-02-28T12:30:00Z"}` | 未来 UTC 时刻，必须带 Z，可省略秒，秒后可带 1–6 位小数 |
| 每小时 | `{"type":"hourly","minute":15}` | 每小时第 15 分钟，minute 为 0–59 的整数，默认 0 |
| 每天 | `{"type":"daily","time":"09:30"}` | 24 小时制 HH:MM |
| 工作日 | `{"type":"weekdays","time":"09:30"}` | 周一至周五，不按地区节假日调整 |
| 每周 | `{"type":"weekly","weekday":7,"time":"09:30"}` | weekday 为 1–7，周一为 1，周日为 7 |
| 五段 cron | `{"type":"cron","expr":"0 9 * * MON-FRI"}` | 分、时、日、月、星期。周日为 0 或 7 |

不接收时区字段或偏移量。cron 支持 `*`、列表、范围和步长，月与星期可用英文三字母缩写。日和星期都受限时任一命中即可，任一以 `*` 开头时需同时匹配。无有效日期或会在一小时内触发多次的表达式被拒绝，例如 `0 9 31 2 *` 和 `*/30 * * * *`。

### 运行记录和工作台提示

| 字段 | 类型 | 含义 |
|---|---|---|
| `automation_id`、`project` | string | 计划编号、执行时项目 |
| `trigger` | string | `scheduled` 定时或补执行，`manual` 立即执行 |
| `scheduled_at`、`triggered_at` | string | 计划时刻、服务器实际处理时刻。立即执行时两者相同 |
| `task_id` | string 或 null | 普通任务单号。未提交时为空 |
| `status` | string | `submitted` 已提交，`skipped` 已跳过，`failed` 提交失败 |
| `reason`、`reason_text` | string 或 null | 跳过或失败原因代码和提示。跳过为 `PREVIOUS_ACTIVE`、`TOO_OLD`，失败为暂停原因或原提交入口错误代码 |
| `task_status`、`task_error_code` | string 或 null | 普通任务的当前状态及其错误代码。任务已提交后的执行结果以这两个字段为准 |

`GET /v1/me/workbench` 增加 `automation_alerts` 数组。每条含 `id`、`name`、`project`、`owner_id`、`owner_name`、`pause_reason`、`pause_reason_text`、`updated_at`。自动暂停原因包括 `MEMBER_REMOVED`（成员被移除）、`PROJECT_FORBIDDEN`（失去项目权限）、`PROJECT_ARCHIVED`（项目归档）、`KEY_INVALID`（密钥无效）。已移除成员及站点密钥的提示由管理员查看。非中文请求可按现有 `X-AR-Lang` 机制读取提示对应的 `*_i18n`。

常见错误包括 403 `AUTOMATION_IDENTITY_REQUIRED`（需要个人身份）、404 `AUTOMATION_NOT_FOUND`（不存在或当前操作无权访问）、409 `AUTOMATION_LIMIT`（同时返回上限）、409 `AUTOMATION_CHANGED`（安全检查期间计划有变更，重新读取）、422 `BAD_AUTOMATION` 或 `BAD_AUTOMATION_SCHEDULE`（字段或时间无效）。项目和仓库校验沿用普通任务的错误代码。
