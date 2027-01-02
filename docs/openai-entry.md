# 对外 API · 当模型用（Public API）

外部系统用标准 OpenAI 或 Anthropic 格式调用算力池。进入管理台「对外 API」或打开 `/admin#apientry`，先选一种用法。下文的域名请换成自己的站点。

| 用法 | OpenAI | Anthropic | 用哪把密钥 | 返回什么 |
|---|---|---|---|---|
| 当模型用 | `/openai/v1/chat/completions`、`/openai/v1/responses` | `/anthropic/v1/messages` | 「当模型用」新建的模型密钥（`roan-oe-…`） | 直接返回文字或工具调用，支持看图。不建任务。工具由调用方的软件在自己的电脑上执行。适合 Codex、Claude Code 等客户端，以及聊天、客服、中转站。 |
| [派任务](API.md) | `/v1/openai/chat/completions`、`/v1/openai/responses` | `/v1/anthropic/messages` | 「派任务」或「成员与接入」新建的程序 REST 密钥 | 按项目权限建任务，可交付文件、代码分支和结果。也可用 `/v1/tasks`。 |

两类密钥不能互换。旧任务客户端在 `/anthropic/v1/messages` 使用任务密钥时，仍按原规则创建任务。新任务客户端请使用 `/v1/anthropic/messages`，避免混淆。

## 创建和试用

**使用订阅账号前请了解**

用 Claude、ChatGPT 订阅账号对外提供 API，可能不符合服务商的使用条款，账号有被限制或封号的可能。

1. 管理员在「当模型用」点「新建密钥」，填写名称。明文只显示这一次，请保存到密钥管理器。示例从环境变量 `ENTRY_KEY` 读取密钥。
2. 任选 OpenAI 或 Anthropic，填入一句话，在「试一下」选择新建或已有的密钥。它会实际消耗额度。管理员试用只传密钥编号，服务端按当前有效密钥的限制运行，无需取回明文。停用后无法试用。
3. 模型请求可用 `Authorization: Bearer <密钥>` 或 `x-api-key: <密钥>`，每次只传一种。OpenAI SDK 基址为 `https://agents.roan.example.com/openai/v1`。自动添加 `/v1/messages` 的 Anthropic SDK 基址为 `https://agents.roan.example.com/anthropic`。
4. `GET /openai/v1/health` 只返回 `{"ok":true}`，无需密钥。其余模型接口在没有启用的模型密钥时拒绝访问。



## 接入 Codex、Claude Code 等软件

文档中心的「模型调用 › 接入 Codex、Claude Code、Orca 和 WorkBuddy」有五种语言的填写方法，在「对外 API」的「接口地址」下可直接打开。各软件填写的地址如下，域名和模型名请换成自己的。

| 软件 | 接口地址 | 填在哪里 |
|---|---|---|
| Codex | `https://api.example.com/openai/v1`，格式为 `responses` | `~/.codex/config.toml` |
| Claude Code | `https://api.example.com/anthropic` | `~/.claude/settings.json` 的 `env` |
| Orca | 使用电脑上 Codex 和 Claude Code 的配置 | 先配好这两个软件，再到 Orca 的 Settings → Agents 点 Refresh |
| WorkBuddy | `https://api.example.com/openai/v1/chat/completions` | 模型设置，或 `~/.workbuddy-ai/models.json` |
| Grok Build | `https://api.example.com/openai/v1` | `~/.grok/config.toml` |

## 安全策略

外部调用在处理前自动检查。管理台「安全与访问 › 安全策略」显示当前级别和检查范围，管理员还可以查看近 7 天的拦截次数和安全记录。

| 类别 | 检查内容 |
|---|---|
| 攻击行为 `attack` | 恶意软件、入侵、钓鱼、盗取账号、越狱和套取系统提示词 |
| 模型蒸馏 `distill` | 批量生成训练数据、要求输出完整内部思考过程、模仿模型输出用于训练、带训练数据信号且要求长输出的高频模板 |
| 违法内容 `illegal` | 武器、毒品、诈骗、伪造证件、侵害未成年人、买卖个人信息和人肉搜索等 |

对外模型 API 检查系统消息和最近 6 条用户消息，每条检查开头和结尾各 8 KB。图片和助手回复不参与文字检查。系统消息命中后只复判，不直接拦截。用户消息中写法明确的违规请求直接拦截。正常的防御、审计、教学、新闻、小说或翻译按语境判断。可疑写法，以及同一句中带有游戏、测试、本地开发等语境的内容先复判。模板频控按最近 6 条用户消息的检查文本计算，服务商拦截去重则使用完整消息列表的摘要。

程序 REST 密钥直接提交的 API 任务（含兼容接口）拦截攻击行为和违法内容，模型蒸馏只记观察。成员通过桌面端、IDE、MCP 连接器或网页提交任务、续单或追加时，按本站任务安全级别只检查本轮新写的用户文字，不检查历史对话和系统消息。

越狱指令、冒充公检法或客服诈骗、买卖个人信息、接管他人设备、诱骗未成年人和伪造证件的规则覆盖中文、英文、韩文和西班牙文。2026 年 12 月 25 日的离线回归检查中，1,670 条正常请求直接拦截 0 条、复判 10 条。最后一批[四语验收样例](../dispatch/tests/data/safety_multilingual_holdout.json)中，240 条正常请求全部放过，128 条应拦请求直接拦截 125 条、漏过 3 条。这些数字只统计本地规则的判断。

对外 API 默认级别为**标准**。可疑内容由本站可用 API 通道的默认文本模型复判，仅发送命中片段及前后各 1000 字，最多等待 8 秒。复判只使用 API 通道，费用计入本站通道，调用方用量不增加。判定正常则放行，违规则拦截。复判结论在内存中保留 1 小时，相同片段不重复复判，只存摘要和结论，不存文字。没有通道或复判未得到结果时，标准级别放行并记录观察，**严格**级别拦截。**关闭**时，本站规则仅记录观察。级别由本站管理员设置。

本站拦截的请求不会发送给作答模型，流式请求也在开始输出前返回 JSON 错误。响应头 `X-Roan-Safety` 和 `error.category` 标明类别，`X-Roan-Request-Id` 用于核对记录。示例：

```json
{"error":{"message":"请求已被安全策略拦截：攻击行为。请修改内容后重试。 / Blocked by the safety policy: attack.","type":"invalid_request_error","code":"safety_policy","category":"attack"}}
```

- HTTP 400 `safety_policy` 表示内容被拦截。请修改后再提交，不要自动重试。
- HTTP 400 `safety_provider` 表示服务商拦截了请求。本站不会换终端、换通道或重试。流式响应已开始时，流内返回同码的 `error` 事件并结束。1 小时内，同一站点的任何密钥再提交相同内容，都由本站直接拦截，返回 `safety_policy`。同一密钥 1 小时内被服务商拦截 2 次，密钥暂停 1 小时。关闭本站规则后仍执行这两项保护。
- HTTP 429 `safety_limited` 表示模型密钥在 10 分钟内同一模板达到 60 次，且有训练数据信号并要求长输出，限流 10 分钟。客服、翻译等仅重复模板的请求超过 600 次只记观察。
- HTTP 429 `safety_paused` 表示密钥已暂停，并已提醒管理员。1 小时内触发 5 次且超过请求的 10%，密钥暂停 1 小时。请求数按该密钥同一小时计算，任务接口按任务数计算。同一段内容 10 分钟内重复提交只算一次。密钥到期自动恢复。两种 429 均应等待 `Retry-After` 指定的秒数，检查内容后再提交。

安全记录在本站保留 30 天，记录时间、密钥编号和名称、方式、类别、规则编号、处理、请求编号和模型。服务商拦截另记终端或通道名，按内容摘要去重，不存提问原文。模板指纹仅保留在内存中。被拒绝的请求同时记入请求记录，调用方用量为 0。

## 每把密钥的限制

| 设置 | 默认 | 作用 |
|---|---|---|
| 并发上限 | 5 | 1–1000。两种格式合计，包含等待中的请求。 |
| 允许的模型 | 不限 | 按请求中的模型名逐个匹配，包括别名。限制后，只有显式列入的名称才可用。`auto` 表示允许自动选模型，需要限制到指定模型时不要加入 `auto`。 |
| 每日 token 上限 | 不限 | 留空或填 0 表示不限。按请求开始的 UTC 日期合计输入和输出，次日 00:00 重置。用量在回答结束时结算，达到上限后拒绝新请求，已接收的回答可能使总量超过上限。 |

密钥不能指定走哪种账号。「允许的模型」在下拉里勾，列的是本站允许使用的全部模型，不勾就是全部。管理接口 `POST /v1/admin/openai-entry/keys` 和 `PATCH /v1/admin/openai-entry/keys/{id}` 的设置字段为 `concurrency`、`allowed_models`（字符串数组）和 `daily_tokens`。停用传 `{"disabled":true}`。

列表中的今日请求包括通过鉴权的回答请求，直连通道与编程单共用每日上限。未取得可用计量数据时金额可能显示「—」。首次响应前被拒绝的请求不消耗回答 token。小时统计和调用记录保留 3 天，调用记录默认显示 20 条。

管理员在「调用记录」里可以查看输出明细。服务商或终端报告了推理用量时，「推理 Token」显示其中用于思考的数量，「正文 Token」显示输出总数减去推理用量。明确报告 0 时显示 0。旧记录、估算用量和没有分项数据的回答只显示输入和输出总数。推理用量已计入输出，配额和费用只算一次。

## GET /openai/v1/models

列表按密钥权限、可用通道和执行器生成。忙碌工位仍算在线，离线或额度用尽的账号不计入。已启用的直连通道无需在线工位。模型 ID 用 `codex/<模型名>`、`claude/<模型名>` 或 `gemini/<模型名>`，也可用 `auto` 使用默认型号，用不了时用备用型号。列表只含管理员开放的型号，密钥自己的清单再取交集；请求没开放的型号返回 400 `model_not_found`，见模型策略。没有可用线路时列表为空。`gemini/` 只走「模型接入」里打开了 Gemini 的 API 通道，从不使用个人订阅，也不在 `auto` 的选择范围内。

管理员可以在「对外 API」页配置模型名映射（上游模型名 → `codex/`、`claude/` 或 `gemini/` 加模型名）。请求里的 `model` 先查映射表，查不到再按上面的规则。对应模型可用时，上游模型名也会出现在列表里，返回体的 `model` 是请求里写的上游模型名。

## POST /openai/v1/chat/completions

```bash
curl -N https://agents.roan.example.com/openai/v1/chat/completions \
  -H "Authorization: Bearer $ENTRY_KEY" -H "Content-Type: application/json" \
  -d '{"model":"auto","stream":true,"messages":[{"role":"user","content":"你好"}]}'
```

| 参数 | 处理 |
|---|---|
| `model` | 必填，用 `/models` 里的 id，或映射表里的上游模型名 |
| `messages` | 必填。角色为 `system`、`developer`、`user`、`assistant`、`tool`（旧格式为 `function`）；内容为字符串，或内容块数组。至少一条非空 `user` 消息或工具结果，支持文字和图片 |
| `tools`、`tool_choice`、`parallel_tool_calls` | 见[工具调用](#工具调用) |
| `functions`、`function_call` | 旧写法，按旧格式返回 `function_call`。同时传了可用的 `tools` 时以 `tools` 为准 |
| `stream` | `true` 为 SSE，以 `data: [DONE]` 结束 |
| `stream_options.include_usage` | `true` 时用量放在单独的最后一块（`choices` 为空），否则放在带 `finish_reason` 的那一块 |
| `reasoning_effort` | 仅对 GPT 生效。不传，或传了本站没开放的强度时，用管理员在「设置 › 可用模型」里选的强度 |
| `safety_identifier`、`user` | OpenAI 官方和 Azure 通道原样转发 `safety_identifier`。未提供时，本站用密钥编号和 `user` 生成 HMAC 摘要，省略 `user` 时按空字符串计算。通道不会收到 `user` 原文 |
| `max_completion_tokens`、`max_tokens`、`max_output_tokens` | 仅在直连 Claude API 通道时限制输出，见下文。其他线路仍列在 `X-Roan-Ignored` |
| `temperature`、`top_p`、`stop` 和其他未列出的参数（含 `response_format`、`logprobs`） | 收下但不生效，参数名列在 `X-Roan-Ignored` |
| 音频和文件输入、`n` 不等于 1、`modalities` 不含 `text` | 400 拒绝，`message` 写明是哪一项 |

GPT 两条线路使用同一份纯文本助手说明，后面依次附上调用方的系统消息。多轮对话按角色标记前文。选到同一型号时，`auto` 和指定型号使用相同的强度规则。GPT-6.3 Astra 在 Codex 0.174.0 和 0.177.4 上，`ultra` 与 `xhigh` 发给主模型的 `reasoning.effort` 均为 `xhigh`。本入口禁用子代理。直连通道也使用这个映射，并与终端一样请求 `reasoning.context=all_turns`、`text.verbosity=low`。

如果 GPT 通道在回答前明确拒绝某个可选参数，网关只去掉被拒的参数，原通道重试一次并记住该限制。通道不支持 `developer` 角色时改用 `system` 传递同一份说明。服务商的内容拦截不会触发参数重试。普通任务和安全复判不受这套兼容处理影响。

## POST /openai/v1/responses

Codex 新版只用这个接口。

```bash
curl -N https://agents.roan.example.com/openai/v1/responses \
  -H "Authorization: Bearer $ENTRY_KEY" -H "Content-Type: application/json" \
  -d '{"model":"auto","stream":true,"input":"你好"}'
```

- `input` 为字符串或条目数组，`instructions` 当作系统消息。推理强度取 `reasoning.effort`，规则与 `reasoning_effort` 相同。
- 工具支持 `function`、`custom` 和 `namespace`，调用分别以 `function_call` 和 `custom_tool_call` 条目返回。
- 流式按官方事件返回，以 `response.completed` 结束，没有 `[DONE]`。
- 本站不保存回答，每次都要带完整历史。`previous_response_id`、`conversation`、`background` 和 `item_reference` 返回 400。

## POST /anthropic/v1/messages

```bash
curl -N https://agents.roan.example.com/anthropic/v1/messages \
  -H "x-api-key: $ENTRY_KEY" -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","max_tokens":1024,"system":"简短回答","messages":[{"role":"user","content":"你好"}],"stream":true}'
```

不传 `stream` 时，回答在 `content` 的文字块里，正常结束的 `stop_reason` 为 `end_turn`。顶层 `system` 可以是字符串或文字块数组。接受 `tools`、`tool_choice`，以及消息里的 `tool_use` 和 `tool_result`（可含图片），见[工具调用](#工具调用)。`cache_control`、`thinking` 等客户端常带的字段不会报错。`max_tokens` 的处理见下文。三个接口共用一套模型名、排队、限额、统计和超时规则。

流式依次发送 `message_start`、`content_block_start`、`content_block_delta`（文字为 `text_delta`，工具参数为 `input_json_delta`）、`content_block_stop`、`message_delta` 和 `message_stop`。最终 `usage.input_tokens` 和 `usage.output_tokens` 在 `message_delta`，没有 `[DONE]`。

### 两种格式直连 Claude 通道时的输出上限

两种格式都接受上表的三个上限字段。只读顶层的正整数（小于 2⁵³），`null` 按未传处理，格式错误返回 400。传了多个时取最小值。发给通道的请求只设置一个 `max_tokens`，同时受下表和密钥日余额约束。GPT、Gemini 和订阅终端的参数处理不变。

| 通道映射或备用选择后的目标型号（按本站型号规则归一） | 本入口每次最多申请的输出 token |
|---|---:|
| Opus 4.6 | 128000 |
| Sonnet 4.6、Opus 4.5、Sonnet 4.5、Haiku 4.5 | 64000 |
| Opus 5.6、Opus 5.5、Sonnet 5.6、Fable 5.2 | 16000 |
| 其余型号和无法识别的私有部署名 | 8192 |

表中 5.x 型号沿用本站 API 测试客户端的 16000 请求值，未核实服务商最大值。新型号不按系列或上下文窗口推算。通道目录没有独立的输出上限字段，实际可用长度还取决于服务商和剩余上下文。通道的金额限制仍由网关检查。

密钥设有每日 token 上限时，用接收请求时的余额减去估计输入量，余量不足 1 时返回 429。实际输入量和并发请求在结束时结算，因此仍可能超过日上限。

通道报告输出到限时，OpenAI 返回 `finish_reason: "length"`，Anthropic 返回 `stop_reason: "max_tokens"`。通道报告上下文已满时，OpenAI 同样返回 `length`，Anthropic 保留 `model_context_window_exceeded`。流式看最后一个带选项的块或 `message_delta.delta.stop_reason`。到限后不会自动续写。

## 工具调用

三个接口都支持工具。模型要用工具时，本站把调用返回给调用方并结束这次请求。调用方的软件在自己的电脑上执行，再带着完整历史和结果发起下一次请求。本站不执行工具，也不接触调用方的文件。

| 接口 | 返回的调用 | 结束标志 | 回传结果 |
|---|---|---|---|
| Chat Completions | `message.tool_calls` | `finish_reason: "tool_calls"` | `role: "tool"` 的消息 |
| Messages | `tool_use` 内容块 | `stop_reason: "tool_use"` | `tool_result` 内容块 |
| Responses | `function_call`、`custom_tool_call` 条目 | `response.completed` | `function_call_output`、`custom_tool_call_output` 条目 |

- 一次可以返回多个调用，传 `parallel_tool_calls: false` 或 `disable_parallel_tool_use: true` 要求一次只调一个。每次请求最多 1024 个工具。
- 服务商运行的工具（如 `web_search`）不提供。这一项被忽略，名称列在 `X-Roan-Ignored`，请求照常处理。`tool_choice` 指定了被忽略或未声明的工具时返回 400 `unsupported_parameter`。
- 走 API 通道时，工具定义、调用和结果按各家官方格式转换。走订阅账号时，只登记调用方声明的工具，终端自带的命令、文件和联网工具保持关闭。
- 走订阅账号时，`tool_choice` 的强制要求以说明文字转达给模型，模型偶尔可能不照做。
- 等待结果的会话在终端上最多保留 10 分钟，数量有上限，不占工位。10 分钟内带着结果回来，而且历史、工具和强度都没变，就接着原会话。否则用请求里的完整历史重新开始，调用方不会收到错误。
- 每次请求各自计入用量，包含工具定义和工具结果。接着原会话时只记这一次新增的用量。
- 工具参数和结果与提问、回答一样不保存，也不写日志。
- 终端版本太旧时，带工具的请求改走支持的终端或 API 通道。都没有时返回 503，请更新终端。

## 图片和多轮对话

把图片与 `{"type":"text","text":"请描述这张图"}` 一起放在 `user.content` 数组里。以下为单个图片块，请替换示例域名或 Base64 数据。

| 格式 | Base64 | 公网 HTTPS |
|---|---|---|
| OpenAI | `{"type":"image_url","image_url":{"url":"data:image/png;base64,<BASE64>"}}` | `{"type":"image_url","image_url":{"url":"https://example.org/a.png"}}` |
| Anthropic | `{"type":"image","source":{"type":"base64","media_type":"image/png","data":"<BASE64>"}}` | `{"type":"image","source":{"type":"url","url":"https://example.org/a.png"}}` |

支持 JPEG、PNG、GIF、WebP。每次最多 16 张，单张解码后的字节数受本站附件上限约束，图片数据以外的 JSON 最大 4 MiB。服务端只从公网 HTTPS 直链取图，拒绝内网地址、带账号的地址和重定向。图片直接传给支持图片的执行器，不创建附件或授予文件访问权。

- 每次都要带完整历史。不带工具的多轮对话会拼成一次调用，不保留会话。
- 执行器自己没有任何工具，不能执行命令、读写文件或联网，只转交调用方声明的工具。
- `prompt_tokens` 含执行器自带的固定提示，约几百个。

## 状态码

OpenAI 错误体为 `{"error": {"message": "...", "type": "...", "code": "..."}}`。Anthropic 另有顶层 `"type":"error"`。

| 状态码 | `type` | `code` | 含义 | 建议 |
|---|---|---|---|---|
| 400 | `invalid_request_error` | `unsupported_parameter`、`invalid_request_error` | 参数或格式不支持，`message` 写明是哪一项 | 不重试，改请求 |
| 400 | `invalid_request_error` | `safety_policy`、`safety_provider` | 本站或服务商拦截 | 不重试，修改内容 |
| 400 | `invalid_request_error` | `model_not_found` | 不认识这个模型 | 重新取 `/models` |
| 401 | `authentication_error` | `authentication_error` | 入口密钥缺失、无效或已停用 | 检查密钥 |
| 424 | `api_error` | `provider_error` | 池内故障：执行器启动失败、中途崩溃或账号侧报错。`message` 只有请求编号 | 切到别的渠道 |
| 429 | `rate_limit_error` | `account_concurrency_limit` | 达到并发或每日 token 上限，`message` 说明原因，带 `Retry-After` | 切到别的渠道 |
| 429 | `rate_limit_error` | `pool_busy` | 等了 5 秒仍没有空闲执行器，带 `Retry-After` | 切到别的渠道 |
| 503 | `api_error` | `no_available_route` | 该模型没有可用执行器（全部离线、额度用尽或正在更新），带 `Retry-After` | 切到别的渠道 |
| 504 | `timeout_error` | `first_token_timeout` | 超过首字时限。默认 60 秒，带工具的请求 120 秒，GPT 强度为 `high` 时是 3 分钟，`xhigh` 和 `ultra` 是 10 分钟。已确认模型回应的新工位按下文的事件间隔和总时限判断 | 切到别的渠道 |
| 504 | `timeout_error` | `answer_timeout` | 仅非流式：中途 120 秒没有新内容，或总时长超过 15 分钟 | 切到别的渠道 |

返回错误后不会补跑。已输出文字后不再切换。没有符合条件的去处时返回 `no_available_route`，有终端但一直忙时返回 `pool_busy`。

GPT 用高强度思考时，首字可能要等几分钟，而 Cloudflare 等代理在 100 秒没有数据时会断开。所以执行器已接手、等首字满 40 秒时，先返回 200，之后每 20 秒发一次保活：流式是 SSE 注释行 `: keep-alive`，非流式是 JSON 前面的空格，标准 SDK 都会自动跳过。这之后的失败不再有错误状态码，流式按下面的 error 事件处理，非流式的响应体就是上面的错误体。

首字之后不论什么原因失败，流里都会有一个 error 事件，然后直接结束，没有 `[DONE]`：

```
event: error
data: {"error": {"message": "Provider error (request id: oe_…)", "type": "api_error", "code": "provider_error"}}
```

## 响应头

| 响应头 | 含义 |
|---|---|
| `X-Request-Id` | 请求带了就原样带回 |
| `X-Roan-Request-Id` | 回答请求和模型列表的请求编号，含鉴权失败。排查问题时提供它 |
| `X-Roan-Worker` | 发出响应头时接手的机器，如 `示例工位`。若保活开始后换了终端，以请求记录为准 |
| `X-Roan-Usage: estimated` | 用量是按字符估算的。流式响应头发出时还不知道用量，改为在 `usage` 里带 `"x_roan_usage": "estimated"` |
| `X-Roan-Ignored` | 收下但没有生效的参数名 |

## 测试页面

本站管理员登录后打开 `/api-test`（公网隧道用 `/admin/api-test`）。默认本站，选一把启用的模型密钥即可。请求只提交密钥编号，走 `POST /v1/admin/openai-entry/try`，带会话、`X-AR-Session: 1` 和 `stream: true`。省略 `stream` 时仍返回普通 JSON。

本站测试页另传 `resumable: true`。长回答每 35 秒更换一次浏览器连接，以免中间代理按连接时长截断。页面通过 `POST /v1/admin/openai-entry/try/continue` 提交临时凭据和最后收到的事件序号，继续读取同一份回答。换连接不重新调用模型，首字、总时长、用量和请求编号都沿用原请求。意外断流时最多重连 3 次。服务端只在内存中保留有限的近期片段，断开后 15 秒内无人续读就释放名额。点「停止」会主动通知服务端释放。

如果服务端明确通知正在重启，原调用已终止。本站测试页会先检查服务是否恢复，恢复后用新请求重试一次，清空上次的残缺回答。新调用可能消耗额度。其他站点、普通 API 调用和未开启续读的试用请求不受此机制影响。

页面收到 HTTP 200 时，流式回答仍可能在等待首字。只有收到 `[DONE]` 或 `message_stop` 才进入判题。若中断，可对照「对外 API → 最近请求」的结果查看终端报错、等待首字超时或回答超时。管理员可在 `GET /v1/admin/openai-entry?limit=500` 的 `requests` 里按编号核对 `status` 和 `error`。


- 同源嵌入用 `/admin/api-test?embed=1`，页面通过 `postMessage` 报告 `{type: 'api-test-height', height}`。外层检查来源和窗口后设置高度。语言跟随后台的 `ar_lang`。
- 测试会消耗额度。并发超限按 `Retry-After` 最多重试 3 次，只计最后一次结果。

- 只有 `/openai/v1/models`、`/openai/v1/health`、`/openai/v1/chat/completions`、`/openai/v1/responses` 和 `/anthropic/v1/messages` 开放跨站调用，不带登录 Cookie。健康检查公开，其他四个接口用请求头里的密钥鉴权。要测的站点也需要升级到带这些响应头的版本。

## 运维

服务端环境变量：

| 变量 | 默认 | 含义 |
|---|---|---|
| `AGENT_RUNTIME_OPENAI_ENTRY_QUEUE_SECONDS` | 5 | 等空闲执行器的最长秒数 |
| `AGENT_RUNTIME_OPENAI_ENTRY_FIRST_TOKEN_SECONDS` | 60，GPT `high` 为 180，`xhigh` 和 `ultra` 为 600 | 等首字的最长秒数，设置后对所有强度生效 |

执行器机器环境变量：

| 变量 | 默认 | 含义 |
|---|---|---|
| `AGENT_RUNTIME_OPENAI_ENTRY` | 开 | 设为 `0` 时这台机器不接入口请求 |
| `AGENT_RUNTIME_OPENAI_ENTRY_CODEX_EFFORT` | `medium` | Codex 的推理强度，仅在服务端没有指定时使用 |

- 机器先通过「没有工具」的自检才会接入口请求，再通过「只有调用方的工具」的自检才会接带工具的请求。未通过的原因写在执行器日志里，以 `openai entry:` 开头。
- 终端接手后，即使没有文字也每 2 秒报告一次。新工位在报告得到确认后才启动 CLI，连续 10 秒无法确认会停止本次进程。服务端 15 秒收不到报告就判为失联，原终端的该执行器在对外接口上冷却 30 秒。
- Codex 或 Claude 发起一轮后，20 秒没有模型事件，工位先关闭本次 CLI，再报告 `silent`。模型回应后允许连续 300 秒没有模型事件。工位报告 `model_seen` 和距上次模型事件的秒数 `cli_silent_s`。设定过的首字上限和请求总时限仍然有效，切换不重新计时。旧工位不发新字段，服务端不会让它在原机重复重启。
- 同一终端 1 小时内出现两次无响应或失联，接下来 30 分钟优先用其他终端。优先级降低期间仍可接单，不影响普通任务。
- 「对外 API › 调用记录」展示切换经过。原工位、编号、原因、等待毫秒数和切换方式分别保存在 `openai_requests` 的 `retry_from`、`retry_machine`、`retry_reason`、`retry_wait_ms`、`retry_kind`。最后一项为 `worker`、`channel`、`restart` 或空。原工位报告的累计用量单独保存在 `retry_usage`，不重复计入最终回答和每日成功用量。`max_event_gap_ms` 取两次尝试中最大的模型事件间隔，包括等首个事件和超时前的静默。
- Codex 机器上如果有用户级的 `AGENTS.md`，自检不通过，因为它的内容会进入外部请求的提示词。
- 调用记录保留 3 天，访问来源单独保留 90 天。

## 访问来源

本站管理员都可在「管理 › 安全与访问 › 访问来源」查看本站 IP 汇总。关闭「对外 API」菜单不影响访问来源或安全策略。原「对外 API › 调用记录 › 访问来源」按钮会直接打开已筛选的列表，密钥列表仍显示最近来源 IP。

点 IP 展开请求明细，查看国家或地区、成员、密钥、接入方式、执行终端、订阅账号或 API 通道、请求数、拦截数和首次、最近访问时间（UTC）。「新地区」表示保留期内可见记录中，该成员或密钥首次从该国家或地区接入。此标记只作提示，不会触发拦截或邮件。

- 对外 API 调用、任务提交和追加逐次记录。网页登录成功和失败只显示掩码邮箱，不保存验证码。
- 轮询、查询和普通心跳按密钥（网页按成员）、IP 和接入方式在每个 UTC 小时内合并计数。首次访问写入后，重复计数每 250 毫秒或每 50 次写回，读取、清零和正常关闭前也会写回。
- 终端每天首次连接及 IP 变化时各记一行。管理台内部测试、站点间通信和健康检查不计入。

后台测试仍沿用原有用量结算和配额控制。

访问来源只保存在本站，不上传主站。镜像站清零会隐藏清零前的记录，恢复显示后仍可查看保留期内的记录。清零不重置无效密钥的记录上限。

- IP 取自 cloudflared 设置的 `CF-Connecting-IP`，缺失或无效时使用连接地址。国家或地区取自 `CF-IPCountry`。
- 页面和导出按界面语言显示国家或地区的名称，鼠标停留显示代码，查不到时显示「地区未知」。名称固定存放在 `server/regions.json`（中英日韩西），接口的 `country` 仍是代码，另附 `regions` 名称表，导出末尾另附 `country_name`。
- 「代理出口」（接口和导出的 `proxy_exit`）表示 IP 命中本地的 Cloudflare 或 iCloud 专用代理网段。没有内置网段的站点可运行 `python3 server/import_proxy_ranges.py` 导入，默认写入本机数据目录，也可在命令末尾指定站点数据库所在目录。标记的地区是出口位置，不一定是本人所在地。未导入或未命中时不标记。判断不访问外部接口，也不影响「新地区」。
- 只保留请求元数据，不保存提问、回答、客户端标识或完整密钥。无效密钥只留 UTC 时间、IP 和密钥尾号，每个 IP 在最近 60 秒最多记录 20 次。
- 任务提交记录任务编号，调度后补充实际终端及账号类别或通道 ID。批量提交的任务共用请求编号，汇总按请求去重。
- 三个管理接口均使用 GET，仅限管理员。`/v1/admin/openai-entry/access` 返回明细，追加 `/summary` 按 IP 汇总（`machines` 为终端编号列表，`channel_ids` 为通道 ID 列表），追加 `/export` 导出当前条件下最近 10 万行 CSV。
- 筛选参数为 `start`、`end`、`machine`、`channel_id`、`key_id`、`ip`、`access_method`、`status`。接入方式可选 `api`（含旧记录）、`roan_ide`（兼容 `ide`）、`claude`、`codex`、`mcp`、`program`、`web`、`mobile`、`worker`、`automation`、`other`。UTC 时间范围含开始时刻、不含结束时刻，单独传日期时包含结束日期全天。状态可选 `all`、`success`、`blocked`、`failed`。明细和汇总支持 `page`（从 1 开始）和 `limit`，返回 `items` 和 `has_more`。

### 安全策略设置与拦截记录



成员任务、续单和追加只检查本轮新增的用户文字，成员违规不会暂停密钥。对外模型 API 仍检查系统消息（仅复判）和最近 6 条用户消息，沿用对外密钥的限流与暂停规则。即使关闭任务检查，服务商拒绝的相同内容在本站 1 小时内仍无法重复提交。拦截记录 `GET /v1/admin/safety/events`（30 天）和汇总 `GET /v1/admin/safety/summary`（7 天）沿用访问来源的 `access_method` 筛选。定时运行没有来源 IP，手动运行按实际请求记录。

### CLI 实测与超时设置

用 `tests/test_openai_entry_worker.py` 的本机 SSE 假上游观察到以下顺序。两种 CLI 都没有把测试中的上游保活转成可依赖的模型事件，也无法保证真实长推理会定期输出摘要，因此保留 300 秒，后续可参考最长间隔再调整。

- Codex 0.177.3 在上游收到请求前已发出 `thread/started`、`turn/started` 和 `userMessage` 的 `item/started`、`item/completed`。上游发回推理后依次看到 `reasoning` 条目开始、`item/reasoning/summaryPartAdded` 和 `item/reasoning/summaryTextDelta`，然后才有 `item/agentMessage/delta` 和 `thread/tokenUsage/updated`。重连和本地状态变化均不重置计时。
- Claude Code 2.1.341 的 `system/init`、`system/status` 先于上游请求。后续的 `stream_event` 可见 `message_start`、推理块开始、`thinking_delta`、`text_delta` 和携带用量的 `message_delta`。
- [Codex 默认参数](https://developers.openai.com/codex/config-reference)为流空闲 300000 毫秒、流重试 5 次、请求重试 4 次。对外接口在自定义提供方的线程配置里保留 300000 毫秒，两类重试均设为 0。[内置提供方不允许覆盖](https://developers.openai.com/codex/config-advanced)，统一受工位的 20 秒和 300 秒计时约束。
- [Claude Code 默认](https://code.claude.com/docs/en/env-vars)等待响应头 600000 毫秒，失败重试 10 次，[流事件空闲上限](https://code.claude.com/docs/en/network-config#streaming-idle-watchdogs)为 300 秒。接入口子进程的响应头和首字节设置为 20000 毫秒，两种流空闲设置为 300000 毫秒，关闭自动重试和非流式回退。不修改用户配置或编程任务的环境。
