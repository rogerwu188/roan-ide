# Orca 接入

Orca（orca.dev）里并行运行的 Claude Code / Codex 会话，通过本平台的 MCP 派单进算力池。

## 接入命令

在运行 Orca 的这台电脑上，打开终端运行（`<实例>` 与 `<接入码>` 在管理后台「成员与接入 → 接入方 → 添加这台电脑」选择「Orca」后生成）：

```sh
curl -fsSL --retry 5 --retry-delay 3 --retry-all-errors --connect-timeout 10 '<实例>/install/connect.sh' | bash -s -- --code '<接入码>'
```

也可以直接用个人接入密钥接入（不经过接入码）：

```sh
ROAN_KEY='ark_c_...' curl -fsSL --retry 5 --retry-delay 3 --retry-all-errors --connect-timeout 10 '<实例>/install/connect.sh' | bash -s -- --client orca --instance <实例名>
```

脚本检测本机：有 `claude` 就写入 Claude Code 的 MCP 配置，有 `codex` 就写入 Codex 的 MCP 配置（两者都有就都写）；都没有会报错退出。服务器条目名沿用实例名。

## 生效方式

配置写完后，在 Orca 里**新开** Claude Code / Codex 会话即可使用该实例的派单工具（`submit_task` 等）。已经开着的会话读不到新配置，需要重开。后台的接入方列表里，这些 Key 的下单端显示为「Orca」。

Orca 没有目录级 MCP 配置，不支持 `connect.sh --project`。多项目时请显式传 `project`，或在任务里带上 `repo` 让它按项目的关联仓库自动确定项目；工作目录里的项目绑定对 Orca 会话不生效。

## 远程 SSH 目标

Orca 的 SSH 主机模式暂不开放：我们不提供 SSH 账号。若在 Orca 里通过远程 SSH 目标运行 agent，那台远程机器上的 Claude Code / Codex 需要在那台机器上另行接入（运行同样的接入命令，可用同一个接入码或在那台机器上单独添加接入方）。
