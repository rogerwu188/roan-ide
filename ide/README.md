# ROAN IDE

ROAN IDE 0.1.43 is based on [Orca 1.4.312](https://github.com/stablyai/orca) (MIT). Plugin compatibility uses the Orca version. Automatic updates use the ROAN IDE version.

ROAN IDE is the desktop client for ROAN OS, a private agent compute pool for businesses. Send tasks from your local repository to agents in the pool, then review progress, receipts and changes on your desktop.

## Download and install

[Download the latest ROAN IDE for Mac and Windows](https://agents.roan.life/v1/ide/downloads) · [First launch on Mac](https://ide.roan.life/#mac-install)

Choose the installer for your computer on the download page. The table lists the filenames for ROAN IDE 0.1.43.

| Computer | Installer |
| --- | --- |
| Mac with Apple silicon | `ROAN-IDE-0.1.43-mac-arm64.dmg` |
| Mac with an Intel processor | `ROAN-IDE-0.1.43-mac-x64.dmg` |
| Windows x64 | `ROAN-IDE-0.1.43-win-x64.exe` |



- **Mac** Open the DMG, drag ROAN IDE to Applications and open it there. If macOS asks whether to open an app downloaded from the internet, verify the source and select **Open**. If verification fails or macOS reports a damaged file, stop and download it again from the page above.
- **Windows** Run the EXE and choose an installation folder in the wizard. If Windows reports an unknown publisher, verify the download source first.

## Features

- **Sign in to ROAN OS** Find your site by email or enter its HTTPS address. Authorize in your browser and return to the app.
- **Live chat and sharing** Read replies as they arrive and share skills and files on the site you’re signed in to.
- **New task** Select **New task** or press `⌘N` (macOS) or `Ctrl+N` (Windows) to send the current repository (`owner/name`) and branch as `repo` and `base_ref`. If the project is unclear, the app asks you to choose one.
- **Tasks, progress and receipts** View the task list, progress and receipts for each task.
- **Review and comment** Run `git fetch` locally for the branch or commit in the receipt, review the diff and comment on individual lines. **Merge into current branch** runs a local `git merge` without pushing. Use **Continue task** (`continue_from`) to send your comments as a follow-up.
- **Compute pool** View the server’s read-only worker list.
- **Off by default** Local execution (under Advanced in Settings), telemetry, the plugin marketplace and automatic updates.

## Self-hosting

Source builds default to `http://127.0.0.1:8787` for local debugging. Enter your site’s HTTPS address or set `ROAN_SCHEDULER_URL`. If email lookup is unavailable, enter the address manually. When a web page opens the app, verify the site before authorizing.

Update checks are off by default. If you maintain your own installers, set `ROAN_UPDATE_FEED_URL` at build time and runtime to the HTTPS directory containing your update manifest, then enable automatic updates in Settings. Skill installation reads `ide/skills/` from the public repository’s `main` branch.

Feedback and sharing use the site you’re signed in to. Only open sharing links from that site.

## Connect to ROAN OS

1. Open ROAN IDE and go to **ROAN workbench** in **Settings**.
2. For the official download, verify the prefilled server address. For a self-hosted server, enter your own address. During development or testing, you can override it with `ROAN_SCHEDULER_URL`.
3. Authorize sign-in in your browser and follow the instructions to return to the app.
4. Personal keys stay in macOS Keychain or Windows Credential Manager, outside the project directory and logs.

## Build from source

Requires Node.js 24 and pnpm 12. The repository pins the pnpm version in `packageManager`. You can enable it with Corepack.

```sh
cd ide                         # Source is in the repository’s ide/ directory
pnpm install --frozen-lockfile
pnpm run build:roan:renderer   # Build workspace packages and bundle the Electron main and renderer processes
pnpm run dist:roan:mac         # macOS .dmg (arm64 / x64) in dist/
pnpm run dist:roan:win         # Windows NSIS .exe (x64), requires Windows or Wine
```

macOS and Windows are the primary build and packaging platforms. Linux supports development and debugging.

## Mobile compatibility

Lovecast LLC publishes [Orca](https://github.com/stablyai/orca) for iPhone and Android. Pairing with ROAN IDE has not been verified.

This repository excludes the mobile source, so the mobile check and build commands in `package.json` are unavailable. The commands above still work.

## License and attribution

- `ide/` is distributed under the [MIT License](./LICENSE).
- The upstream project is [Orca](https://github.com/stablyai/orca), v1.4.312, Copyright (c) 2026 Lovecast Inc., MIT License. See [UPSTREAM.md](./UPSTREAM.md) and [NOTICE](./NOTICE) for the source snapshot and changes.
- ROAN IDE modifications are also licensed under the MIT License. Copyright (c) 2026 3 Body Labs.

---

ROAN IDE 0.1.43 基于 Orca 1.4.312。插件兼容性按 Orca 版本判断，自动更新使用 ROAN IDE 版本。

ROAN IDE 是 ROAN OS · 企业私有 Agent 算力池的桌面客户端：在本地仓库里把任务派发给 ROAN OS，由算力池中的智能体执行，再在桌面端查看进度、回执与改动。

## 下载与安装

[下载最新版 ROAN IDE（Mac 和 Windows）](https://agents.roan.life/v1/ide/downloads) · [Mac 首次打开说明](https://ide.roan.life/#mac-install)

在下载页选择与你的电脑匹配的安装包。下表列出 ROAN IDE 0.1.43 的文件名。

| 电脑 | 安装包 |
| --- | --- |
| Mac（Apple 芯片） | `ROAN-IDE-0.1.43-mac-arm64.dmg` |
| Mac（Intel 芯片） | `ROAN-IDE-0.1.43-mac-x64.dmg` |
| Windows（x64） | `ROAN-IDE-0.1.43-win-x64.exe` |



- **Mac** 打开 DMG，把 ROAN IDE 拖进「应用程序」，再从那里打开。若系统询问是否打开从互联网下载的应用，确认来源后点「打开」。若系统无法验证或提示文件损坏，请停止安装，从上方下载页重新下载。
- **Windows** 运行 EXE，按安装向导选择安装位置。若系统提示发布者未知，请先核对下载来源。

## 功能

- **登录 ROAN OS**：输入邮箱查找站点，或直接填写站点的 HTTPS 地址。在浏览器中完成授权后回到客户端。
- **实时对话与分享**：查看实时回复，在当前登录的站点分享技能和文件。
- **新建任务派发**：点「新建任务」或按 `⌘N`（macOS）/ `Ctrl+N`（Windows），把当前仓库（`owner/name`）与当前分支作为 `repo` / `base_ref` 派给后台；项目不明确时会弹出项目选择。
- **任务列表、进度与回执**：查看任务列表、每个任务的运行进度和回执记录。
- **改动预览与评论**：按回执里的分支/提交在本地 `git fetch`，查看 diff 并逐行评论；「合并到当前分支」只做本地 `git merge`，不会自动 push；评论可以作为「接着改」（`continue_from`）继续派发。
- **算力池**：只读查看后台的 worker 列表。
- **默认关闭**：本机执行（设置里的「高级：本机执行」）、遥测、插件市场、自动更新默认关闭。

## 自建环境

源码版默认连接 `http://127.0.0.1:8787`，用于本地调试。自建站点请填写 HTTPS 地址，也可以用 `ROAN_SCHEDULER_URL` 指定后台。若邮箱查找不可用，请手动填写地址。网页唤起客户端后，请核对站点再授权。

默认不检查更新。自行维护安装包时，在打包和运行时设置 `ROAN_UPDATE_FEED_URL`，指向提供更新清单的 HTTPS 目录，再到设置里启用自动更新。安装技能会从公开仓库的 `main` 分支读取 `ide/skills/`。

反馈和分享使用当前登录的站点。请仅打开来自该站点的分享链接。

## 接入 ROAN OS

1. 打开 ROAN IDE，进入设置页的 ROAN 工作台。
2. 使用官方下载的客户端时，先确认预填的后台地址。使用自建的后台时，填你自己的地址（开发/测试时也可以用环境变量 `ROAN_SCHEDULER_URL` 覆盖）。
3. 在浏览器中完成登录授权，按网页提示返回客户端。
4. 个人密钥保存在系统钥匙串（macOS Keychain / Windows Credential Manager），不写入项目目录，也不进入日志。

## 从源码构建

需要 Node.js 24 和 pnpm 12（仓库通过 `packageManager` 固定了 pnpm 版本，可用 corepack 启用）。

```sh
cd ide                         # 源码在仓库的 ide/ 目录
pnpm install --frozen-lockfile
pnpm run build:roan:renderer   # 构建工作区包并打包 Electron 主进程 / 渲染进程
pnpm run dist:roan:mac         # macOS .dmg（arm64 / x64），输出在 dist/
pnpm run dist:roan:win         # Windows NSIS .exe（x64），需在 Windows 或 wine 环境执行
```

macOS 与 Windows 是主要的构建与打包平台；Linux 可用于开发和调试。

## 手机端兼容性

[Orca](https://github.com/stablyai/orca) 的 iPhone 和 Android 应用由 Lovecast LLC 发布，与 ROAN IDE 的配对兼容性尚未验证。

手机端源码不在本仓库里，`package.json` 中检查和构建手机端的命令用不了，不影响上面几条。

## 许可证与署名

- `ide/` 以 MIT License 发布，见 [LICENSE](./LICENSE)。
- 上游：Orca（<https://github.com/stablyai/orca>），v1.4.312，Copyright (c) 2026 Lovecast Inc.，MIT License；来源快照与改动说明见 [UPSTREAM.md](./UPSTREAM.md) 与 [NOTICE](./NOTICE)。
- ROAN IDE 修改部分：Copyright (c) 2026 3 Body Labs，同样以 MIT License 授权。

---

ROAN IDE 0.1.43 は Orca 1.4.312 をベースにしています。プラグインの互換性は Orca のバージョンで判断し、自動更新には ROAN IDE のバージョンを使います。

ROAN IDE 0.1.43은 Orca 1.4.312을 기반으로 합니다. 플러그인 호환성은 Orca 버전으로 확인하며 자동 업데이트는 ROAN IDE 버전을 사용합니다.

ROAN IDE 0.1.43 se basa en Orca 1.4.312. La compatibilidad de los complementos se comprueba con la versión de Orca. Las actualizaciones automáticas usan la versión de ROAN IDE.
