# 接入电脑

[English](worker-onboarding.en.md) · [返回首页](../README.zh.md)

需要 Python 3.10 以上版本，以及 Claude Code 或 Codex。

## Mac

1. 在站点后台打开「终端池」，选择「添加终端」和「生成安装命令」，复制命令。
2. 在 Mac 上打开「终端」应用，用普通用户运行复制的命令，不加 `sudo`，格式如下。

   ```sh
   curl -fsSL 'https://你的站点/install/worker.sh' | bash -s -- --enroll '登记码'
   ```

3. 用同一用户登录，第一条登录 Claude，第二条登录 GPT。

   ```sh
   claude auth login
   codex login --device-auth
   ```

4. 回到「终端池」，确认电脑显示在线。

## Linux

1. 在站点后台打开「终端池」，选择「添加终端」和「生成安装命令」，复制命令。
2. 在 Linux 电脑上用普通用户运行复制的命令，不加 `sudo`，格式如下。

   ```sh
   curl -fsSL 'https://你的站点/install/worker.sh' | bash -s -- --enroll '登记码'
   ```

3. 用同一用户登录，第一条登录 Claude，第二条登录 GPT。

   ```sh
   claude auth login
   codex login --device-auth
   ```

4. 回到「终端池」，确认电脑显示在线。

## 更多设置

以上是工位一键登记，日常执行任务不需要 sudo。工位会在自己的工作目录里整理缓存。

首次运行可保留 `AGENT_RUNTIME_REPOS=`，以后再配置需要预热的仓库，例如 `example/project`。管理员如需为仓库登记部署密钥，可在后台单独配置 `AGENT_RUNTIME_GITHUB_ADMIN_TOKEN` 和允许的仓库。不要在工位保存管理员令牌。
