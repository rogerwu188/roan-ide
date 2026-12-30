# 批量配置派单客户端

在本站接入抽屉勾选客户端，复制安装命令，在自己的交互终端运行。下面是渲染前的模板。单选继续使用原来的 `--client`。

```sh
__INSTALL_CURL__ '<本站origin>/install/connect.sh' | bash -s -- --clients claude_desktop,claude_code,codex,cursor,gemini,orca --instance roan-agent
```

只保留勾选项，用英文逗号分隔。脚本按上面的顺序去重。批量模式只接受可选的 `--instance`、`--server`，不能混用单选、自动检测全部、项目绑定、接入码或卸载。目录项目仍用原入口。远端站点必须使用 HTTPS。只有本机测试地址 localhost 和 127.0.0.1 可用 HTTP，可指定端口。

## 本机要求

批量模式用 Bash 3.2 兼容语法和 Python 3.8 以上版本。合并非空 Codex 配置需要 Python 3.11 的标准库或隔离模式下可导入的 tomli。无法安全解析时保留原文件，继续处理其他目标。脚本不会安装依赖。若缺少 Python，请从 [Python 官网](https://www.python.org/downloads/) 安装 Python 3.11 或更新版本，重开终端，执行 `python3 --version` 确认版本后重试。

| 客户端 | 检测及写入位置 |
| --- | --- |
| Claude 桌面 | 需要桌面应用或配置目录、Node.js 和 npx。macOS 在 `~/Library/Application Support/Claude/`、Linux 在 `~/.config/Claude/` 下写入 claude_desktop_config.json，沿用 mcp-remote 环境变量引用 |
| Claude Code | 需要 claude 命令。直接合并用户级 .claude.json 的 HTTP MCP 条目，避免在命令行传入授权头 |
| Codex | 需要 codex 命令、应用或配置目录。向用户 config.toml 追加 MCP 表 |
| Cursor | 检测 `~/.cursor`。macOS 也识别 `/Applications/Cursor.app` 和 `~/Applications/Cursor.app`。首次启动前即可创建 `~/.cursor/mcp.json`，使用原生 HTTP，无需 Node.js 或 npx |
| Gemini CLI | 检查 PATH 中可执行的 `gemini` 和 `node`，无需 npx。写入用户 settings.json，不启动 CLI |
| Orca | 复用本机可执行的 claude、codex，和直接勾选的目标合并处理。没有独立配置 |

沿用 CLAUDE_CONFIG_DIR、CODEX_HOME 和 GEMINI_CLI_HOME。请将它们指向个人配置目录。批量模式只写用户级文件。配置、规则、命令和备份均避开 Git 项目，包括含 `.git` 文件的工作树。遇到符号链接、非普通文件或硬链接也会跳过该目标。

## 授权与重跑

检测到可配置目标后，按隐藏提示粘贴一次个人接入密钥。已有 ROAN_KEY 时沿用该值。不要把密钥写入命令或聊天。批量脚本使用内置派单规则，不额外请求网络，不更改服务端授权。“已配置”仅表示本机配置就绪。重启客户端或重开会话后，仍需等待客户端与站点握手。

即使在仓库中运行，批量模式也不会向当前项目写入 Cursor 规则或命令。请把终端显示的规则粘贴到 Cursor 的「设置 → Rules → User Rules」或 Claude 桌面的「设置 → 个人偏好」。单选和显式项目操作沿用原流程。

相同站点、账户和配置可重复运行。脚本保留单选安装留下的完整规则块及手写内容。已有同名手写命令、规则标记残缺或重复、同名配置不一致时会停止写入该目标。请核对原配置和账户，必要时另选实例名。不要分享用户配置或同目录的 .bak- 备份，两者可能包含授权信息。

退出码 0 表示全部已配置，2 表示部分成功，1 表示无成功目标或参数、输入不合法。修复提示的问题后可原样重跑。
