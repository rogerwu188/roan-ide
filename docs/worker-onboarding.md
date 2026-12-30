# 工位一键登记

按[安装说明](INSTALL.md)从调度中心生成一次性命令。请在专用系统用户下运行，日常执行任务不需要 sudo。工位会在自己的工作目录里整理缓存。

首次运行可保留 `AGENT_RUNTIME_REPOS=`，以后再配置需要预热的仓库，例如 `example/project`。管理员如需为仓库登记部署密钥，可在调度中心单独配置 `AGENT_RUNTIME_GITHUB_ADMIN_TOKEN` 和允许的仓库。不要在工位保存管理员令牌。
