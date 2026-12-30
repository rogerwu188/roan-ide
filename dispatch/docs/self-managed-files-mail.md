# 自管站的文件和发信配置

在调度服务的环境文件中设置以下选项，重启调度服务后生效。已有托管站保持默认的 `hosted` 模式，沿用各自的存储和发信配置。

```ini
AGENT_RUNTIME_SITE_MODE=self
AGENT_RUNTIME_PUBLIC_HOST=tasks.example.org
AGENT_RUNTIME_ATTACHMENT_STORE=local
AGENT_RUNTIME_LOCAL_DIR=/var/lib/agent-runtime/local-files
AGENT_RUNTIME_LOCAL_RESERVE_MB=2048
AGENT_RUNTIME_MAIL_BACKEND=smtp
AGENT_RUNTIME_SMTP_FILE=/var/lib/agent-runtime/smtp.json
```

把域名改成客户自己的 HTTPS 站点域名。域名只填主机名，多个域名时使用第一个。反向代理需允许本站 `/v1/local-files/` 下的 GET 和 PUT，保留查询串和 Range 头，禁用请求体落盘缓冲、响应压缩和缓存。请求体上限至少要能接收 200 MiB 的工作归档。访问日志请省略查询串，其中有短期有效的签名。不要把文件目录或邮件配置目录作为静态目录开放。

## 本机硬盘

自管模式默认把文件保存在数据库旁的 `local-files` 目录。可用 `AGENT_RUNTIME_LOCAL_DIR` 指向另一块盘上的绝对路径。上级目录要允许服务账号写入，文件目录由程序创建，已有目录须归服务账号所有且权限为 0700。备份时保留整个目录（含隐藏文件）、数据库和相同的站点配置。

`AGENT_RUNTIME_LOCAL_RESERVE_MB` 是留给数据库和其他服务的空间，单位 MiB，默认 2048，取正整数。当可供上传的空间少于单个文件上限时，控制台会提早提示。超过可用空间的文件会在上传前被拒绝，上传中每次写入也会检查余量。文件与数据库在不同盘时，数据库盘低于保留值也会阻止写入。已有文件仍可读取和删除。

大文件上传中断时，在原页面点「继续上传」。已收到的分片在重启服务后仍可用。程序接入可用原附件编号重新申请分片链接，响应的 `received` 按分片编号给出已收到的 ETag，提交完成时仍带齐所有分片。工作归档只允许持有有效任务租约的终端取回。

## 切换到自己的 S3

设置 `AGENT_RUNTIME_ATTACHMENT_STORE=s3`（也接受 `origin`），并沿用原来的配置。

| 环境变量 | 用途 |
| --- | --- |
| AGENT_RUNTIME_S3_ENDPOINT | 客户的 S3 服务 HTTPS 地址 |
| AGENT_RUNTIME_S3_BUCKET | 存储桶名 |
| AGENT_RUNTIME_S3_REGION | 区域 |
| AGENT_RUNTIME_S3_CREDS | 本机凭据文件路径，文件中分别填写 AWS_ACCESS_KEY_ID 和 AWS_SECRET_ACCESS_KEY |
| AGENT_RUNTIME_S3_PREFIX | 文件前缀，默认 orchestrator-files |
| AGENT_RUNTIME_PROJECT | 部署标识，沿用建站时的值 |

为存储桶放行本站的跨域 PUT 和 GET，并允许浏览器读取 ETag。切回硬盘时把存储选项改为 `local`。切换只影响新文件，已完成的文件沿用原位置。保留原目录、桶和凭据，保持部署标识和前缀一致。切换前先完成正在上传的文件，跨存储切换后未完成的文件需要重新上传。

## 首次配置 SMTP

自管模式默认启用 SMTP。首次登录需要收验证码，安装时由服务账号在服务器本机创建配置文件。默认位置为数据库旁的 `smtp.json`，也可通过 `AGENT_RUNTIME_SMTP_FILE` 指定。先设权限 0600，再用本机编辑器填写，不要把密码写到启动命令、环境变量或仓库中。

```json
{
  "host": "smtp.example.org",
  "port": 587,
  "encryption": "STARTTLS",
  "username": "notify@example.org",
  "password": "在本机填写邮箱密码或授权码",
  "sender": "notify@example.org"
}
```

按照邮箱服务商提供的设置选择 STARTTLS（常用 587）或 SSL（常用 465）。服务器会验证邮件服务商的证书。配置文件应放在仅服务账号和管理员可写的位置，备份时对其单独保密。

管理员登录后，打开「成员与接入」中的「发信邮箱（SMTP）」，输入测试收件人，点「发一封测试邮件」。测试使用当前填写的内容，确认收信后点「保存」。保存后立即对验证码、邀请和提醒生效。密码不会回显。仅更换发件人时可留空保留原密码，修改服务器、端口、加密方式或账号时需要重填密码。

管理员也可以用 `GET /v1/settings/smtp` 查看非密码字段，用 `PUT /v1/settings/smtp` 保存上述 JSON。向 `POST /v1/settings/smtp/test` 提交含 `to` 的 JSON 可测试已保存的配置，同时提供上述字段可测试待保存的配置。已有亚马逊邮件配置的自管站可将 `AGENT_RUNTIME_MAIL_BACKEND` 设为 `ses` 使用原有发信方式。
