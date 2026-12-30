# an earlier change 疑似卡住检测（仅告警）

运行中的任务若疑似卡住，按固定规则标记并通知派单人。**只告警**：不停单、不改派、不暂停/结束进程、不触发超时；运行时长和无进展阈值仅在详情和已有提醒中提示，不参与卡住判定。

## 规则（写死在 `server/stall_watch.py`）

- 成果时间 = max(本轮实际开始, 最近新提交, 最近真实交付文件)
  - 实际开始：本次租约 worker 的 `started` 事件（服务端收到时间），没有则用 leased_at
  - 新提交：`tasks.last_commit_at`（按租约清零）；worker 在执行器启动前记下初始 HEAD
  - 交付文件：`tasks.last_artifact_at`，或 worker 报告 outputs/ 出现新产物（见下）
  - 心跳、续租、普通输出**不**更新成果时间
- 静默 = 现在 − 成果时间 **严格大于** 1800 秒
- 疑似卡住 = 状态 running 且静默，且满足之一：
  | 代码 | 条件 |
  |---|---|
  | `proc_stopped` | 执行器主进程状态 `T`，连续 ≥2 次采样（采样间隔 30 秒） |
  | `self_query` | 30 分钟内对本单的真实查询 ≥5 次 |
  | `not_your_task` | 30 分钟内任务接口调用被答 403 NOT_YOUR_TASK ≥3 次 |
  | `repeat_commands` | 同一组 1–8 条命令首尾相接重复 ≥5 轮（如 A B C 重复 5 轮）；等待类命令不计 |
- 缺证据不报：没有本轮 worker 的有效信号（旧版 worker、信号超过 300 秒未更新）就不判定，展示为「无证据，不判定」，不显示正常。

## 证据（只认本轮执行端的结构化证据，只上报计数/布尔）

`worker/stall_signals.py`：
- 主进程状态：Linux 读 `/proc/<pid>/stat`，macOS 用 `ps -o stat=`；只读，不发信号。
- 工具调用与结果按调用 id 配对（Claude stream-json tool_use/tool_result；Codex item.completed；旧 Codex begin/end 用 call_id），同一 id 只计一次：
  - 查询本单：任务工具 `…get_task_status/…get_task_result` 的 `task_id` 参数恰为本单；或解析后的命令 `ar.py get|result|events|wait <本单>`、`curl/wget` GET `/v1/tasks/<本单>[/result|/events]`。grep/echo/日志里出现单号不算。
  - 403：只有任务接口调用（任务工具、ar.py、curl/wget /v1/…）的结果里出现服务端错误结构（`[HTTP ]403 {…'error_code': 'NOT_YOUR_TASK'…}` 或 JSON 体 error_code=NOT_YOUR_TASK）才算。grep 输出、测试输出、文档或示例里的同名文字不算。
  - 重复命令：命令只在内存里存短哈希，检查序列末尾的循环组；sleep / watch / `ar.py wait` / `gh run watch` 视为轮询，不进序列；窗口 30 分钟、最多 512 条。
- outputs/ 新产物：普通、非空、非隐藏、非临时文件，内容摘要在本轮从未出现过。删除、touch、改名、软链（outputs 根目录或条目）都不算；保持大小和 mtime 的改写靠 ctime + 摘要识别。按元数据变化才计算摘要，每次扫描最多 2000 项、读 64 MiB；>16 MiB 的文件只取首尾各 1 MiB + 大小。
- outputs/ 和 HEAD 的基准在执行器启动前取好。
- 上报 `stall_signals` 事件，仅当租约带 `stall_watch: 1`（新服务端）才发；只有整数和布尔，没有命令、哈希、路径、输出。

服务端（`_post_events`）：
- 在任何通用处理之前把 `stall_signals` 从批次里摘出，只交给 stall_watch：不写事件表，不进 token/额度/执行模型、进度、续租、running 状态、输出尾部。
- 只接受带本轮证明（attempt + leased_at，与任务一致）、租约未过期的报告；字段必须全部在白名单内且类型正确，否则整条丢弃。
- 请求不计为执行端证据：派单人/管理员轮询、同机其他会话的请求，都无法核实来源，一律不计。

## 轮次

按租约（attempt + leased_at）分轮：重试是新一轮，从零开始；旧轮次迟到的报告被拒。展示 `round`、`retry`、`heartbeat_at`（只展示，`heartbeat_counts: false`）。

## 展示

- `get_task_status` / `GET /v1/tasks/{id}` 的 `stall` 字段：`suspected`、`state`（no_evidence / none / suspected / cleared / ended）、`reasons`、`reason_text`、`since`、`cleared_at`、`cleared_by`（commit / file / evidence_gone / finished）、`notified_at`、`quiet_s`、`achievement_at`、`achievement_from`、`counts`、`evidence`（worker / none）、`round`、`retry`、`warn_only`、`rule`。
- `GET /v1/tasks` 每行 `stall_suspected`、`stall_reasons`（最近一次巡检结果）。
- 后台页和工作台：状态「执行中 · 疑似卡住」（警示色）；工作台运行中卡片显示「疑似卡住：原因」；详情「卡住检测」一栏（无证据时显示「无证据，不判定」）。

## 巡检与通知

- `reap_stalls` 每 5 秒：只按索引取 running 的 run 任务（必要字段）和 stall_watch 中 state='suspected'（有索引）的行；只有状态变化时才开事务并读整行。
- 首次判定：给该单自己的派单人（提交该单的密钥/成员）写 `stall_suspected` 回执（`list_events` 可取），有 notify 会话再投信箱单；每次疑似只发一次，不发给别的派单人。
- 有新提交/新产物：发一次 `stall_cleared`。只是迹象消失：页面显示已解除，不另发；同一成果基准下再次疑似不重复通知。
- 任务结束、重新排队或换了新租约：标记 ended，不另发。
