# Gemini CLI 接入

在装有 `gemini` 和 Node.js 的电脑上，打开管理后台「成员与接入 → 接入方 → 添加这台电脑」，选择「Gemini CLI」，复制生成的一键接入命令到终端运行。缺少 `gemini` 时脚本会在兑换接入码前退出。

已有个人接入密钥时，也可把下面的 `<实例地址>` 换成调度中心地址，运行后按提示粘贴密钥（输入隐藏）。

```sh
curl -fsSL --retry 5 --retry-delay 3 --retry-all-errors --connect-timeout 10 '<实例地址>/install/connect.sh' | bash -s -- --client gemini --instance roan-agent
```

脚本在 `${GEMINI_CLI_HOME:-$HOME/.gemini}/settings.json` 的 `mcpServers` 中写入实例配置。同名条目会被替换，其他设置保留。原文件先备份为 `settings.json.bak-<时间>`。配置和备份可能含有密钥，权限均为 `600`，请勿分享。

运行完后新开 `gemini` 会话，即可使用 `submit_task` 等派单工具。使用 `--auto` 时，脚本也会一并配置检测到的 Gemini CLI。

Gemini CLI 不支持按工作目录绑定项目（`connect.sh --project` 不适用于它）。多项目时请在派单时显式传 `project`，或在任务里带上 `repo`（项目设置了关联仓库时可自动确定项目）。
