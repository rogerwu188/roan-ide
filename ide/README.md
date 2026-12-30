# ROAN IDE

ROAN IDE 0.1.24 基于 Orca 1.4.312。插件兼容性按 Orca 版本判断，自动更新使用 ROAN IDE 版本。

ROAN IDE 0.1.24 is based on [Orca 1.4.312](https://github.com/stablyai/orca) (MIT). Plugin compatibility uses the Orca version. Automatic updates use the ROAN IDE version.

ROAN IDE 0.1.24은 Orca 1.4.312을 기반으로 합니다. 플러그인 호환성은 Orca 버전으로 확인하며 자동 업데이트는 ROAN IDE 버전을 사용합니다.

ROAN IDE 0.1.24 se basa en Orca 1.4.312. La compatibilidad de los complementos se comprueba con la versión de Orca. Las actualizaciones automáticas usan la versión de ROAN IDE.

ROAN IDE 是 ROAN 多智能体算力池（multi-agent compute pool）的桌面客户端：在本地仓库里把任务派发给 ROAN 调度中心，由算力池中的智能体执行，再在桌面端查看进度、回执与改动。

## 下载与安装

[下载最新版 ROAN IDE（Mac 和 Windows）](https://agents.roan.life/v1/ide/downloads) · [Mac 首次打开说明](https://ide.roan.life/#mac-install)

在下载页选择与你的电脑匹配的安装包。下表列出 ROAN IDE 0.1.24 的文件名。

| 电脑 | 安装包 |
| --- | --- |
| Mac（Apple 芯片） | `ROAN-IDE-0.1.24-mac-arm64.dmg` |
| Mac（Intel 芯片） | `ROAN-IDE-0.1.24-mac-x64.dmg` |
| Windows（x64） | `ROAN-IDE-0.1.24-win-x64.exe` |

**ROAN IDE 0.1.24** · 官方 Mac 安装包使用 Developer ID 签名，已通过 Apple 公证。Windows 安装包没有内嵌数字签名。

- **Mac** 打开 DMG，把 ROAN IDE 拖进「应用程序」，再从那里打开。若系统询问是否打开从互联网下载的应用，确认来源后点「打开」。若系统无法验证或提示文件损坏，请停止安装，从上方下载页重新下载。
- **Windows** 运行 EXE，按安装向导选择安装位置。若系统提示发布者未知，请先核对下载来源。

<details>
<summary>Download and install · 다운로드 및 설치 · Descarga e instalación</summary>

**English** · [Download ROAN IDE](https://agents.roan.life/v1/ide/downloads) · [First launch on Mac](https://ide.roan.life/#mac-install)

**ROAN IDE 0.1.24** · The official Mac installers are signed with Developer ID and notarized by Apple. The Windows installer has no embedded digital signature.

Use the arm64 DMG for Apple silicon or the x64 DMG for Intel. Drag ROAN IDE to Applications and open it there. If verification fails, stop and download it again. On Windows x64, check the source before running the EXE.

**한국어** · [ROAN IDE 다운로드](https://agents.roan.life/v1/ide/downloads) · [Mac에서 처음 열기](https://ide.roan.life/#mac-install)

**ROAN IDE 0.1.24** · 공식 Mac 설치 파일은 Developer ID로 서명되었으며 Apple 공증을 받았습니다. Windows 설치 파일에는 디지털 서명이 내장되어 있지 않습니다.

Apple 칩이 탑재된 Mac은 arm64 DMG를, Intel Mac은 x64 DMG를 선택하세요. ROAN IDE를 응용 프로그램 폴더로 드래그한 다음 그 폴더에서 여세요. 검증에 실패하면 설치를 중단하고 다시 다운로드하세요. Windows x64에서는 출처를 확인한 후 EXE 파일을 실행하세요.

**Español** · [Descargar ROAN IDE](https://agents.roan.life/v1/ide/downloads) · [Primera apertura en Mac](https://ide.roan.life/#mac-install)

**ROAN IDE 0.1.24** · Los instaladores oficiales para Mac están firmados con Developer ID y cuentan con la notarización de Apple. El instalador de Windows no incluye una firma digital.

Elige el DMG arm64 para un Mac con chip de Apple o el DMG x64 para un Mac con Intel. Arrastra ROAN IDE a Aplicaciones y ábrelo desde allí. Si falla la verificación, detén la instalación y vuelve a descargarlo. En Windows x64, comprueba el origen antes de ejecutar el EXE.

</details>

## 功能

- **登录调度中心**：使用 ROAN 调度中心签发的个人密钥登录（密钥保存在系统钥匙串），也可以在调度中心网页授权后回到客户端。
- **新建任务派发**：点「新建任务」或按 `⌘N`（macOS）/ `Ctrl+N`（Windows），把当前仓库（`owner/name`）与当前分支作为 `repo` / `base_ref` 派给调度中心；项目不明确时会弹出项目选择。
- **任务列表、进度与回执**：查看任务列表、每个任务的运行进度和回执记录。
- **改动预览与评论**：按回执里的分支/提交在本地 `git fetch`，查看 diff 并逐行评论；「合并到当前分支」只做本地 `git merge`，不会自动 push；评论可以作为「接着改」（`continue_from`）继续派发。
- **算力池**：只读查看调度中心的 worker 列表。
- **默认关闭**：本机执行（设置里的「高级：本机执行」）、遥测、插件市场、自动更新默认关闭。

## 自建环境

使用本仓库源码自行构建的桌面端初次连接 `http://127.0.0.1:8787`。可以在设置中更换地址，也可以用 `ROAN_SCHEDULER_URL` 指定自己的调度中心。网页唤起只信任已保存的 HTTPS 服务器。需要额外信任整个域名及其子域时，启动前设置 `ROAN_TRUSTED_DOMAIN`。

默认不检查更新。自行维护安装包时，在打包和运行时设置 `ROAN_UPDATE_FEED_URL`，指向提供更新清单的 HTTPS 目录，再到设置里启用自动更新。安装技能会从公开仓库的 `main` 分支读取 `ide/skills/`。

反馈、插件目录和兼容版更新服务没有默认站点。部署这些服务时用 `ROAN_SERVICE_ORIGIN` 指定 HTTPS 地址。推送、连接器和文件服务可分别用 `ROAN_PUSH_GATEWAY_URL`、`ROAN_CONNECTOR_URL` 和 `ROAN_ARTIFACTS_API_URL` 配置。

## 接入 ROAN 调度中心

1. 打开 ROAN IDE，进入设置页的 ROAN 工作台。
2. 使用官方下载的客户端时，先确认预填的调度中心地址。使用自建的调度中心时，填你自己的地址（开发/测试时也可以用环境变量 `ROAN_SCHEDULER_URL` 覆盖）。
3. 在调度中心网页生成个人密钥并粘贴到客户端，或点击网页授权登录（授权完成后通过 `roan://auth` 回到客户端）。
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

Orca’s mobile apps are published by Lovecast LLC. Pairing with ROAN IDE has not been verified.

Orca 모바일 앱은 Lovecast LLC에서 배포합니다. ROAN IDE와의 페어링 호환성은 아직 확인되지 않았습니다.

Lovecast LLC publica las aplicaciones móviles de Orca. Aún no se ha verificado su vinculación con ROAN IDE.

手机端源码不在本仓库里，`package.json` 中检查和构建手机端的命令用不了，不影响上面几条。

## 许可证与署名

- `ide/` 以 MIT License 发布，见 [LICENSE](./LICENSE)。
- 上游：Orca（<https://github.com/stablyai/orca>），1.4.312，Copyright (c) 2026 Lovecast Inc.，MIT License；来源快照与改动说明见 [UPSTREAM.md](./UPSTREAM.md) 与 [NOTICE](./NOTICE)。
- ROAN IDE 修改部分：Copyright (c) 2026 3 Body Labs，同样以 MIT License 授权。
