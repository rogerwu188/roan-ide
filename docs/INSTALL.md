# ROAN OS 0.5.286 安装指南

[English](INSTALL.en.md) · [返回首页](../README.zh.md)

独立安装不用激活码，站点默认不向 3 Body Labs 发送任何数据。

## 本机启动

1. 在 Mac 或 Linux 上联网运行以下命令。

   ```sh
   git clone https://github.com/rogerwu188/roan-os
   cd roan-os/dispatch
   python3 start.py
   ```

2. 用本机浏览器打开终端显示的一次性链接。
3. 按 Ctrl+C 停止，数据保存在 `~/.roan-os`。

## 安装到服务器

1. 准备 Ubuntu Server 22.04 或 24.04、sudo、SSH、Python 3、OpenSSL 3、curl 和系统根证书。
2. 将域名指向服务器，放行并腾出 TCP 80 和 443 端口。
3. 准备管理员邮箱、SMTP 账号和[签名安装包](#构建签名安装包)。
4. 在服务器上填入下载地址，以及从独立可信渠道取得的脚本摘要和签名公钥。

   ```sh
   export SOURCE='https://packages.example.org/roan'
   export INSTALL_SHA256='替换为安装脚本的可信摘要'
   export RELEASE_KEY='替换为签名公钥'
   ```

5. 核验安装脚本并运行安装程序。

   ```sh
   (
     set -eu
     f=$(mktemp)
     trap 'rm -f "$f"' EXIT
     curl -qfsS --proto '=https' --max-time 60 "$SOURCE/install.py" -o "$f"
     printf '%s  %s\n' "$INSTALL_SHA256" "$f" | sha256sum -c -
     sudo python3 -I "$f" --source "$SOURCE" --key "$RELEASE_KEY" --lang zh
   )
   ```

6. 在自己的电脑上运行安装器给出的 SSH 转发命令，打开它显示的本机链接。
7. 独立运行请留空激活码，按提示验证域名、管理员邮箱、发信和存储。
8. 打开管理后台，用管理员邮箱接收验证码并登录。

## 接入电脑

1. 在受信任的电脑上用专用账号安装并登录 Claude Code 或 Codex。
2. 在「终端池」选择「添加终端」和「生成安装命令」。
3. 在该电脑上运行[一次性安装命令](worker-onboarding.md)，确认终端上线。

## 构建签名安装包

1. 在可信的签名机上沿用已有私钥，仅首次建源且没有密钥时运行以下命令。

   ```sh
   (umask 077 && mkdir "$HOME/roan-signing" && openssl genpkey -algorithm ED25519 -out "$HOME/roan-signing/release.pem")
   ```

2. 在干净的源码根目录用 Python 3.10 或更高版本构建，按需替换私钥路径。

   ```sh
   cd dispatch
   python3 deploy/selfhost/build.py --out ../../dist --signing-key "$HOME/roan-signing/release.pem"
   cd ../../dist
   sha256sum install.py site.tar.gz
   ```

3. 核对构建输出中的两项摘要，仅将 `install.py`、`release.json`、`release.sig` 和 `site.tar.gz` 上传到自己的 HTTPS 下载目录。
4. 通过独立可信渠道提供安装脚本摘要和公钥，私钥只留在签名机上。

## 下载与安装

1. 在[下载页](https://agents.roan.life/v1/ide/downloads)选择对应的 ROAN IDE 0.1.43 安装包。

   | 电脑 | 安装包 |
   | --- | --- |
   | Mac（Apple 芯片） | `ROAN-IDE-0.1.43-mac-arm64.dmg` |
   | Mac（Intel 芯片） | `ROAN-IDE-0.1.43-mac-x64.dmg` |
   | Windows（x64） | `ROAN-IDE-0.1.43-win-x64.exe` |



2. Mac 用户打开 DMG，将应用拖入「应用程序」，按[首次打开说明](https://ide.roan.life/#mac-install)核对来源。
3. Windows 用户运行 EXE，若提示发布者未知，请先核对下载来源。
4. 打开「设置 → ROAN 工作台」，填写站点地址。

## 选项与注意事项

- 要在本机运行 AI 任务，请先安装并登录 Claude Code 或 Codex，再重新启动后台。
- Mac 无法验证应用或提示文件损坏时，请停止安装并重新下载。
- 新项目默认完全访问，只接入受信任的机器和项目，不要将后台环境文件复制到工位。
- 在 `dispatch/` 运行 `python3 server/import_proxy_ranges.py` 可导入或更新代理出口网段。
- 已安装的服务器使用 `sudo -u roan-self python3 /opt/roan-self/current/server/import_proxy_ranges.py /var/lib/roan-self/site/data`。
- [服务器配置、备份与恢复](../dispatch/deploy/selfhost/README.zh.md) · [第三方声明](DEPENDENCIES.zh.md)

## 站点向平台发送什么

独立站默认不向 3 Body Labs 发送任何数据，也不会因与 ROAN 断开连接或欠费而停用。

以下说明仅适用于管理员主动用激活码[连接 ROAN 服务](../dispatch/deploy/selfhost/README.zh.md#以后连接-roan-服务)的站点。连接后按服务套餐和余额规则运行。

发送给平台的只有运营数据：用量、对账凭证、余额与套餐查询、在线台数、版本号、站点域名和品牌名称，以及激活校验和更新检查。任务内容、对话、代码、文件和成员名单不发送给平台。为了让 IDE 按邮箱找到所属站点，站点会发送成员邮箱的加密摘要，不发送邮箱原文。

按分钟和类别合并。展开查看发送字段，导出保留中文名称和内部名称。凭据和计费证明不展示。重启清空记录。使用外部模型时，另行核对服务商的数据处理方式。

自上次成功连接起满 24 小时暂停接收新任务，运行中任务继续。重连后恢复并补发凭证。

## 安全与反馈

发现安全问题，请按[安全报告指南](../SECURITY.md)私下报告受影响的版本、复现步骤与影响范围。请勿公开密钥、用户数据或漏洞细节。暂不接收外部贡献，包括外部代码和拉取请求。普通问题和建议见[反馈说明](../CONTRIBUTING.md)。
