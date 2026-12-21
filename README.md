# ROAN IDE

ROAN IDE is a fork of Orca (https://github.com/stablyai/orca), MIT License. 基于 Orca v1.4.312 修改。

ROAN IDE 是 ROAN 多智能体算力池（multi-agent compute pool）的桌面客户端：在本地仓库里把任务派发给 ROAN 调度中心，由算力池中的智能体执行，再在桌面端查看进度、回执与改动。

## 功能

- **登录调度中心**：使用 ROAN 调度中心签发的个人密钥登录（密钥保存在系统钥匙串），也可以在调度中心网页授权后回到客户端。
- **新建任务派发**：点「新建任务」或按 `⌘N`（macOS）/ `Ctrl+N`（Windows），把当前仓库（`owner/name`）与当前分支作为 `repo` / `base_ref` 派给调度中心；项目不明确时会弹出项目选择。
- **任务列表、进度与回执**：查看任务列表、每个任务的运行进度和回执记录。
- **改动预览与评论**：按回执里的分支/提交在本地 `git fetch`，查看 diff 并逐行评论；「合并到当前分支」只做本地 `git merge`，不会自动 push；评论可以作为「接着改」（`continue_from`）继续派发。
- **算力池**：只读查看调度中心的 worker 列表。
- **默认关闭**：本机执行（设置里的「高级：本机执行」）、遥测、插件市场、自动更新默认关闭。

## 下载与安装

- [下载最新版 ROAN IDE（Mac 和 Windows）](https://agents.roan.life/v1/ide/downloads)（浏览器打开为三种安装包选择页）
- Mac 首次打开请先看 [Mac 首次打开说明](https://ide.roan.life/#mac-install)。

安装包：

| 平台 | 文件 |
| --- | --- |
| macOS（Apple 芯片） | `ROAN-IDE-<版本>-mac-arm64.dmg` |
| macOS（Intel） | `ROAN-IDE-<版本>-mac-x64.dmg` |
| Windows（x64） | `ROAN-IDE-<版本>-win-x64.exe`（NSIS 安装程序） |

公开构建默认不带 Apple 开发者签名与公证；如果 macOS 提示无法验证开发者，请在「系统设置 → 隐私与安全性」里允许打开。

## 手机下载（Orca 原版）

手机端提供的是由 Lovecast LLC 发布的 Orca 第三方原版，ROAN IDE 与它的配对兼容性尚未验证。

- [iPhone App Store](https://apps.apple.com/app/orca-ide/id6766130217)
- [Android APK](https://orca.dev/download/android)
- [安装说明](https://orca.dev/docs/android-apk)

## 接入 ROAN 调度中心

1. 打开 ROAN IDE，进入设置页的 ROAN 工作台。
2. 调度中心地址默认是 `https://agents.roan.life`；使用自建或测试环境时可以在同一处修改（开发/测试时也可以用环境变量 `ROAN_SCHEDULER_URL` 覆盖）。
3. 在调度中心网页生成个人密钥并粘贴到客户端，或点击网页授权登录（授权完成后通过 `roan://auth` 回到客户端）。
4. 个人密钥保存在系统钥匙串（macOS Keychain / Windows Credential Manager），不写入项目目录，也不进入日志。

## 从源码构建

需要 Node.js 24 和 pnpm 12（仓库通过 `packageManager` 固定了 pnpm 版本，可用 corepack 启用）。

```sh
pnpm install --frozen-lockfile
pnpm run build:roan:renderer   # 构建工作区包并打包 Electron 主进程 / 渲染进程
pnpm run dist:roan:mac         # macOS .dmg（arm64 / x64），输出在 dist/
pnpm run dist:roan:win         # Windows NSIS .exe（x64），需在 Windows 或 wine 环境执行
```

macOS 与 Windows 是主要的构建与打包平台；Linux 可用于开发和调试。

## 许可证与署名

- 本项目以 MIT License 发布，见 [LICENSE](./LICENSE)。
- 上游：Orca（<https://github.com/stablyai/orca>），v1.4.312，Copyright (c) 2026 Lovecast Inc.，MIT License；来源快照与改动说明见 [UPSTREAM.md](./UPSTREAM.md) 与 [NOTICE](./NOTICE)。
- ROAN IDE 修改部分：Copyright (c) 2026 3 Body Labs，同样以 MIT License 授权。
