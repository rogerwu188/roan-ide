# ROAN

**当前版本**　ROAN OS 0.5.272、ROAN IDE 0.1.39　·　[English](README.en.md)

**一个编程订阅账号用完，下一个接着做。**

**订阅都用完后，可以再走官方 API Key，任务继续做。** 先后顺序由管理员设置。

ROAN 是团队用的 AI 编程任务调度系统：多人、多机、多个执行账号、一个队列。成员从网页或桌面客户端 ROAN IDE 提交任务，调度中心按项目权限和工位状态分配，完成后可查看回执和代码改动。

## 装在你自己的服务器上

站点装在你自己的服务器上。代码、对话、文件和成员名单都留在那里，不发送给平台。

站点发给平台的只有运营数据：

- 用量和对账凭证
- 余额与套餐查询
- 在线机器数
- 版本号、站点域名和品牌名称
- 成员邮箱的加密摘要，用于让 IDE 按邮箱找到所属站点，不发送邮箱原文
- 激活校验和更新检查

代码公开，可以自己核对。管理后台也会列出发送过的内容，见[站点向平台发送什么](#站点向平台发送什么)。

任务执行时，内容会发给你选用的模型服务商，请另行核对服务商的数据处理方式。

**许可证** ROAN IDE 是 [MIT](ide/LICENSE) 开源软件。调度部分源码公开，适用 [PolyForm Noncommercial](dispatch/LICENSE)，商用需要授权。

## 下载与安装

[下载最新版 ROAN IDE（Mac 和 Windows）](https://agents.roan.life/v1/ide/downloads) · [Mac 首次打开说明](https://ide.roan.life/#mac-install)

在下载页选择与你的电脑匹配的安装包。下表列出 ROAN IDE 0.1.39 的文件名。

| 电脑 | 安装包 |
| --- | --- |
| Mac（Apple 芯片） | `ROAN-IDE-0.1.39-mac-arm64.dmg` |
| Mac（Intel 芯片） | `ROAN-IDE-0.1.39-mac-x64.dmg` |
| Windows（x64） | `ROAN-IDE-0.1.39-win-x64.exe` |



- **Mac** 打开 DMG，把 ROAN IDE 拖进「应用程序」，再从那里打开。若系统询问是否打开从互联网下载的应用，确认来源后点「打开」。若系统无法验证或提示文件损坏，请停止安装，从上方下载页重新下载。
- **Windows** 运行 EXE，按安装向导选择安装位置。若系统提示发布者未知，请先核对下载来源。

安装后，打开「设置 → ROAN 工作台」连接调度中心。按 `⌘N`（Mac）或 `Ctrl+N`（Windows）新建任务，完成后可预览改动、逐行评论。参阅[桌面功能](ide/README.md#功能)、[登录与接入](ide/README.md#接入-roan-调度中心)和[从源码构建桌面端](ide/README.md#从源码构建)。

## 源码公开与授权

- [dispatch/](dispatch/) 包含调度中心、工位和自管站安装器。调度中心源码公开，适用 [PolyForm Noncommercial 1.0.0](dispatch/LICENSE)。商业使用需要授权，客户开通后随站点获得商用授权。详见[商用授权说明](dispatch/COMMERCIAL.md)。
- [ide/](ide/) 是衍生自 [Orca](https://github.com/stablyai/orca) 的 ROAN IDE 0.1.39，适用 [MIT](ide/LICENSE)。保留[上游版权及修改说明](ide/NOTICE)。桌面端构建需要 Node.js 24 和 pnpm 12，见[构建指南](ide/README.md)。

## 从源码构建自管站安装包

构建时自动读取 `dispatch/VERSION`，也可用 `--version` 指定三段数字版本号。

用 Python 3.10 或更高版本构建。将源码压缩包解压到空目录，保留文件清单，进入源码根目录。也可从干净的 Git 工作区构建。安装包只收录调度中心运行文件。输出目录放在源码目录之外。

```sh
cd dispatch
python3 deploy/selfhost/build.py --out ../../dist
cd ../../dist
sha256sum install.py site.tar.gz
```

将两行摘要分别与构建命令的输出核对。`release.json` 里的 `sha256` 对应 `site.tar.gz`。仅检查构建时无需签名。

安装需要签名。如果已有发布签名密钥，请沿用它。首次自建下载源且没有签名密钥时，在可信的签名机器上用 OpenSSL 3 创建一把独立的 Ed25519 密钥。以下示例在自己的主目录中创建新目录，如果目录已存在就停止，避免覆盖原密钥。

```sh
(umask 077 && mkdir "$HOME/roan-signing" && openssl genpkey -algorithm ED25519 -out "$HOME/roan-signing/release.pem")
```

私钥始终留在签名环境。后续升级要用同一把密钥签名。回到源码根目录，在签名环境中重新构建。已有密钥时请替换下方路径。

```sh
cd dispatch
python3 deploy/selfhost/build.py --out ../../dist --signing-key "$HOME/roan-signing/release.pem"
```

将生成的 `install.py`、`release.json`、`release.sig` 和 `site.tar.gz` 放到自己的 HTTPS 下载目录。通过独立可信渠道传递脚本摘要和构建命令输出的公钥。签名用于核对安装包，开通站点另需平台提供的主站地址和激活码。

## 安装前准备

使用一台干净的 Ubuntu Server 22.04 或 24.04，建议 2 核、4 GB 内存、80 GB 磁盘。需要 sudo、SSH、Python 3、OpenSSL 3、curl 和系统根证书。预备管理员邮箱、SMTP 发信设置和指向该服务器的域名。放行空闲的 TCP 80 和 443 端口，确保能访问软件源、证书机构、下载目录和主站。

按[安装、自管和备份指南](dispatch/deploy/selfhost/README.md)核验脚本并安装。首次安装用 `--main` 指定主站地址，按提示建立 SSH 转发，在向导中检查激活码、域名、邮箱和存储。向导会发送测试邮件。验证成功后登录站点，按[工位接入指南](docs/worker-onboarding.md)添加机器。请只接入受信任的机器和项目。

源码版的安全检查使用基础规则。管理员可以接入本站模型，按顺序派单，并在用量页查看主站返回的对账结果。

新项目默认使用完全访问模式，工位无需安装沙箱组件。只有管理员将某个项目设为沙箱模式时，运行该项目任务的工位才需要安装这些组件。

## 站点向平台发送什么

发送给平台的只有运营数据：用量、对账凭证、余额与套餐查询、在线台数、版本号、站点域名和品牌名称，以及激活校验和更新检查。任务内容、对话、代码、文件和成员名单不发送给平台。为了让 IDE 按邮箱找到所属站点，站点会发送成员邮箱的加密摘要，不发送邮箱原文。

按分钟和类别合并。展开查看发送字段，导出保留中文名称和内部名称。凭据和计费证明不展示。重启清空记录。使用外部模型时，另行核对服务商的数据处理方式。

自上次成功连接起满 24 小时暂停接收新任务，运行中任务继续。重连后恢复并补发凭证。

## 本地试用

在已有 Python 依赖的环境中进入 `dispatch/`，运行 `python3 demo.py`。也可先在虚拟环境中执行 `python3 -m pip install -r requirements.txt`。演示会创建临时管理员、接入一个工位、提交一道加法题并返回 `Succeeded: 4`。演示不激活站点，也不调用模型。

## 安全与反馈

发现安全问题，请按[安全报告指南](SECURITY.md)私下报告受影响的版本、复现步骤与影响范围。请勿公开密钥、用户数据或漏洞细节。暂不接收外部贡献，包括外部代码和拉取请求。普通问题和建议见[反馈说明](CONTRIBUTING.md)。
