# 第三方 API：生图、生视频

生图、生视频这类不是 Claude / GPT 编程的需求，由调度中心服务端直接调已接入的第三方 API：不经过任何执行机，不占终端池工位，派单人不选机器、不知道密钥。

## 管理员：接入

管理台 → 模型接入 → 订阅号 →「接入模型订阅号」→「第三方 API · 生图、生视频 · 仅管理员」（只有管理员看得到）。

- 填名称、API 地址、密钥，先「测试连接」（`GET /v1/models`，不计费），再「保存」。可以配多条，按顺序优先（「上移」调整）。
- API 地址写法宽容：只填域名（`relay.example.com`）自动补 `https://`；结尾斜杠、`/v1` 有没有都行，内部统一成 `https://relay.example.com` 再拼 `/v1/…`。贴的是后台页面网址（`https://relay.example.com/admin`、`/console`、`/docs/…`）时，测试连接先按原样试，不通再只用域名试一次，通了就保存域名并提示「已改用 relay.example.com 作为接口地址」。只接受 https（`localhost`、`127.0.0.1` 的 http 仅供测试），别的写法报 `MEDIA_BAD_URL` 并说明原因。列表里显示规范化后的域名。
- 密钥只写不读：保存后只显示「已设置」。重新填写即覆盖，留空不改；「删除这条接入」删除整条。
- 每条可选「生图默认」「生视频默认」模型（来自测试连接拿到的清单）；不选时用清单里该类的第一个。
- 密钥用 `server/key_vault.py` 加密保存（AES-256-GCM，站点自己的密钥材料文件 0600、目录 0700，放在数据库旁边），不进日志、不进任何接口返回、不进任务指令、不下发给执行机。

## 派单人：怎么用

连接器（MCP）工具，HTTP 路由是同一段逻辑：

| MCP 工具 | HTTP | 参数 |
|---|---|---|
| `list_media_models()` | `GET /v1/media/models` | — |
| `generate_image(prompt, model?, images?, aspect_ratio?, resolution?, project?)` | `POST /v1/media/image` | 同名 JSON 字段 |
| `generate_video(prompt, model?, images?, duration?, resolution?, aspect_ratio?, generate_audio?, project?)` | `POST /v1/media/video` | 同名 JSON 字段 |
| （不提供语音工具） | `POST /v1/media/speech` | 总是返回明确错误 |

- `images`：参考图，公网 http(s) 地址，或已上传附件的 id（`a_…`，服务端换成 1 小时有效的下载地址再交给上游）。
- 调用后立刻返回任务号。这张单和普通任务同一套：任务列表、指令流、`get_task_status` / `get_task_result` / `list_events` 都能看到，带项目和派单人；类型「媒体生成」，机器一栏是「第三方 API · <名称>」。项目按 `submit_task` 的规则确定。
- 成品是这张单的产物（`outputs`，下载方式同普通任务）。
- 执行机上的任务：`ar.py media models`、`ar.py media image "提示词" [--model M] [--image 地址|附件id|本机文件] [--aspect-ratio 1:1] [--resolution 2K] [--project P]`、`ar.py media video "提示词" [--duration 5] [--resolution 480p] [--audio on|off] ...`，走同一组路由和执行机现有的鉴权，密钥不下发。

## 服务端怎么执行

建上游任务 → 每 `POLL_S`（4 秒）查询一次 → 成功后立刻下载结果并存成这张单的产物 → 任务成功。

- 上游状态 3（失败）、4（已取消）：任务失败，带上游状态和去掉敏感信息的原因（`MEDIA_UPSTREAM_FAILED` / `MEDIA_UPSTREAM_CANCELLED`）。
- 建单阶段连不上（网络错误、HTTP 5xx / 429）：每 10 秒重试，最多 5 分钟，仍不行 `MEDIA_UNREACHABLE`。上游明确拒绝（其他 4xx）：`MEDIA_CREATE_FAILED`。
- 生成阶段不设我们自己的超时，以上游状态为准。
- 服务重启后接着轮询：任务号、上游 task_id、阶段都在 `media_jobs` 表里。
- 在这里取消任务时，顺带请上游停止（`POST /v1/router/task/stop`，尽力而为）。
- 返回格式：先按文档结构读（`results[].urls`、`result.data[].b64_json`、`result.content.video_url`、OpenAI 的 `data[]`），读不到再在上游结果里找地址字段（跳过封面、回调等），仍找不到报 `MEDIA_FORMAT_UNSUPPORTED`「这个模型的返回格式暂不支持」。

## 协议（适配层）

- `async_task`：`POST /v1/router/task/create`（`model`、`task`、`input`），`GET /v1/router/tasks/{task_id}`；状态 0 排队、1 处理中、2 成功、3 失败、4 已取消（TeamRelay，docs.relay.example.com/zh-CN/docs/media）。
- `openai_images`：`POST /v1/images/generations`（同步，只生图），别家 API 的兜底。
- 测试连接时自动判断：`/v1/models/availability` 可用或 `/v1/router/...` 像 API 一样应答 → `async_task`；`/v1/router/...` 明显不存在 → `openai_images`；判断不了默认 `async_task`。

## 用量

每张媒体单记录：接入名称、模型、类型、数量（张）或成片秒数、上游返回的计费字段（如 `cost`、`usage`，原样记录，没有就不记）。任务详情里显示；用量统计（`GET /v1/stats/usage` 的 `media`）按项目和派单人各多一行「媒体生成：N 次」（N = 成功的次数）。不按单价估算金额，这一版不做用量上限。

## 错误码

| 场景 | HTTP | error_code | error_msg |
|---|---|---|---|
| 没有任何接入 | 409 | `MEDIA_NOT_CONFIGURED` | 还没有接入第三方 API，请管理员在接入模型订阅号里添加 |
| 请求的这一类没有模型 | 404 | `MEDIA_NO_MODEL` | 已接入的第三方 API 里没有这类模型 |
| 点名的模型不在清单里 | 400 | `MEDIA_MODEL_UNKNOWN` | 列出可用模型 |
| 点名的模型属于另一类 | 400 | `MEDIA_MODEL_KIND` | |
| 语音 | 404 | `MEDIA_NO_AUDIO` | 已接入的第三方 API 里没有语音模型 |
| 参考图无效 | 400 / 403 | `MEDIA_BAD_IMAGE` / `PRIVATE_ATTACHMENT` | |
| 配置接口非管理员 | 403 | `ADMIN_ONLY` | |
| 地址、名称、密钥不合格 | 400 | `MEDIA_BAD_URL` / `MEDIA_NAME_REQUIRED` / `MEDIA_KEY_REQUIRED` | |
| 服务端密钥存储不可用 | 503 | `MEDIA_KEY_STORE` | |

任务失败时的 `error_code`：`MEDIA_UPSTREAM_FAILED`、`MEDIA_UPSTREAM_CANCELLED`、`MEDIA_UNREACHABLE`、`MEDIA_CREATE_FAILED`、`MEDIA_POLL_FAILED`、`MEDIA_FORMAT_UNSUPPORTED`、`MEDIA_FETCH_FAILED`、`MEDIA_TOO_LARGE`、`MEDIA_PROVIDER_REMOVED`、`MEDIA_KEY_MISSING`、`MEDIA_PROTOCOL_UNSUPPORTED`、`MEDIA_INTERNAL`。
