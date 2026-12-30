# 返修单引用复审产物

MCP `submit_task` 和 REST `POST /v1/tasks` 的普通执行单接受相同的可选字段。用 `get_task_result` 的 `outputs[].id` 或任务详情中 `role=output` 的附件编号填写 `attachment_id`。只传编号，不传下载链接。

```json
{
  "prompt": "按附件中的复审意见修订",
  "project": "studio",
  "continue_from": "sample_task",
  "output_refs": [
    {"task_id": "sample_task", "attachment_id": "a_2222222222222222"},
    {"task_id": "sample_task", "attachment_id": "a_4444444444444444"}
  ],
  "idempotency_key": "revision-7"
}
```

- 独立返修可省略 `continue_from`。续单也要逐项指定，省略或空数组不会自动附带历史产物。工作台专用提交模式和 inbox 不支持这个字段。
- 最多 20 项，重复的编号对只取一次。可与同一草稿的 `attachments` 混用。worker 在 `attachments/` 中为同名文件加数字后缀。每个文件受本站附件大小和分片上限约束。
- 仅限本站同项目、同派单身份。沿用续单身份校验、当前成员和密钥授权、产物所属执行轮次和安全文件名检查。主站和镜像各走自己的受控 S3 通道。无可用通道时拒绝提交。
- 服务端流式核对大小和 SHA-256，为新单建立独立输入副本。事务内复核来源和权限，连同任务、附件和回执一起提交。副本不延长源文件有效期。每次领取前重新核对授权、源记录和输入副本内容。worker 只收到新输入的临时地址，仍按原附件协议下载校验。
- 同一服务实例内，同一任务同一轮排队的相同输入只由一个领取请求做存储预检。其他请求跳过它，继续查找可领取的任务。预检期间不占工位。请求取消后，已开始的读取结束即释放占用。退回租约、重排或输入变化后必须重新校验，旧结果不能用于新一轮领取或写入失败回执。
- 同一幂等键重放相同选择会返回原任务。改变引用或草稿选择需要新键。并发未胜出的请求和失败请求会尝试撤销自己创建的对象。进程异常退出或存储持续拒绝删除时可能留下未绑定对象，需由存储侧生命周期策略兜底。

输入合计 64 MB 起时（只含图片的单除外）先建单、后复制：权限、大小上限和名称仍在提交时检查，复制和内容校验在后台进行，完成前任务不可领取（`attachments_preparing`）。完成后领取前只核对授权、记录和文件是否存在，不再重读全文。复制失败的任务可用 `POST /v1/tasks/{id}/retry-attachments` 重试，不需要换幂等键。见 PROTOCOL.md 3.6。

提交前失败不会创建任务。排队后检查失败的任务以失败回执结束，不分配工位。检查 `error_code` 和 `error_msg` 后修正原因。已失败的任务需换新幂等键重新提交。

| 错误码 | 处理方法 |
| --- | --- |
| BAD_OUTPUT_REFS / OUTPUT_REF_RUN_ONLY | 检查编号格式、数量和提交模式 |
| OUTPUT_REF_UNAVAILABLE | 检查项目、派单身份、有效授权和产物所属执行轮次 |
| OUTPUT_REF_MISSING / OUTPUT_REF_EXPIRED | 确认上传已完成，缺失或过期时重新生成 |
| OUTPUT_REF_CHECKSUM / OUTPUT_REF_CHANGED | 核实来源和草稿，重新生成损坏文件 |
| OUTPUT_REF_NAME | 按 `error_msg` 给出的原因（太长，或命中哪一类规则）改名后重新生成。规则类别见 `server/workbench.py` 的 `NAME_RULES`；由单词、平台、版本号、日期和一个提交短号组成的文件名可以引用 |
| OUTPUT_REF_LIMIT | 缩小文件后重新提交 |
| OUTPUT_REF_STORAGE | 检查本站存储或镜像中转可用性后重试 |
