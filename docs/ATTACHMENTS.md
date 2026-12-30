# 附件和输出

自建模式默认在调度中心的本地磁盘保存上传文件。确保运行用户可以写入数据库所在目录，并为文件留出空间。远程工位需要能访问配置的 HTTPS 域名。

使用兼容 S3 的对象存储时，在调度中心配置 `AGENT_RUNTIME_ATTACHMENT_STORE=s3`、`AGENT_RUNTIME_S3_ENDPOINT`、`AGENT_RUNTIME_S3_BUCKET`、`AGENT_RUNTIME_S3_REGION` 和 `AGENT_RUNTIME_S3_CREDS`。最后一项是凭据文件路径。只给服务用户读权限，不要把凭据提交到仓库。重启后试传小文件并下载核对。
