# 客户自管镜像站

适用于单台 Ubuntu Server 22.04 或 24.04，建议 2 核、4 GB 内存、80 GB 磁盘。需要能连接 Ubuntu 软件源、Python 软件源、证书机构、安装包源和主站。网站对外使用 TCP 80 和 443。管理员沿用自己的服务器登录方式。安装器不会配置 SSH、隧道、平台账号或托管发布任务。

## 构建和信任 · ROAN OS 0.5.272

从调度中心源码根目录运行。默认读取同目录的 `VERSION`。如需指定其他版本，可加 `--version`，后接用点分隔的三段数字。输出目录放在源码目录之外。

```sh
python3 deploy/selfhost/build.py --out ../../dist
```

程序包只取 Git 跟踪的运行文件或源码压缩包中通过校验的运行文件，按名称排序，固定文件权限、属主、时间戳和 gzip 头。清单和签名都在包外。构建不需要发布私钥。仅在自己的签名环境中加上 `--signing-key "$HOME/roan-signing/release.pem"` 生成分离签名，签名使用 OpenSSL 3 和 Ed25519。私钥不进入仓库、包、下载目录或客户服务器。客户自建的私有源可以自行签名。

下载目录只放 `install.py`、`release.json`、`release.sig` 和 `site.tar.gz`。先提供包，再更新清单和签名。脚本摘要和签名公钥从独立可信渠道取得。下面全是占位示例，未提供公开下载地址。

## 安装

先把域名的 A 记录指向服务器的公网 IPv4。只有能通过公网 IPv6 访问时才添加 AAAA 记录。防火墙和云安全组允许 TCP 80、443。用 `sudo ss -lntp` 确认端口空闲，已有服务请先自行迁走。向导和应用分别使用本机 8791 和 8790，续期临时使用本机 8792。

标准 Ubuntu Server 需要 Python 3、OpenSSL 3、curl 和系统根证书。缺少时先用 Ubuntu 软件源安装 `python3 openssl curl ca-certificates`。安装入口会准备虚拟环境、应用依赖、SQLite、HAProxy 和 Certbot。签名公钥固定为 64 位十六进制，重复安装不会更换信任密钥。

```sh
export MAIN=https://main.example.org
export SOURCE=https://packages.example.org/roan
export INSTALL_SHA256='替换为安装脚本的可信摘要'
export RELEASE_KEY='替换为签名公钥'
```

一行安装。先核验脚本，再用它验证签名和安装包。

```sh
(set -eu; f=$(mktemp); trap 'rm -f "$f"' EXIT; curl -qfsS --proto '=https' --max-time 60 "$SOURCE/install.py" -o "$f"; printf '%s  %s\n' "$INSTALL_SHA256" "$f" | sha256sum -c -; sudo python3 -I "$f" --source "$SOURCE" --key "$RELEASE_KEY" --main "$MAIN" --lang zh)
```

按输出提示在自己的电脑上用已有的 SSH 账号执行 `ssh -N -L 8791:127.0.0.1:8791 USER@SERVER`，把 USER 和 SERVER 换成自己的服务器用户名和地址。在浏览器打开安装器给出的完整本机网址，包含井号后的随机口令。安装页面支持中文、英语、韩语、西班牙语。按顺序检测激活码、域名、管理员邮箱、发信和文件存储。检测激活码不会消耗激活机会。向导会发一封测试邮件，并实际读写临时文件。选择本机存储时留空即可使用默认目录。申请证书成功后才使用激活码。完成后点击「打开管理后台」，使用管理员邮箱收取验证码并登录。向导自动退出，可以关闭本机的 SSH 转发窗口。未完成时可重跑安装命令获取新网址。

完全通过命令行安装时，在上述安装命令的右括号前加上以下参数。激活码和密码文件用 0600 权限。也支持 `--code` 和 `--smtp-password` 直接传入，注意命令历史和进程列表能记录这些值。

```sh
--domain tasks.example.org --admin owner@example.org --mail-from mail@example.org --code-file /root/activation --smtp-host smtp.example.org --smtp-port 587 --smtp-user mail@example.org --smtp-password-file /root/mail-password --days 14
```

`--lang` 可选 zh、en、ko、es。首次安装时须指定 `--main https://其他主站域名`。仅本机演练允许将主站和包源设为 127.0.0.1 的 HTTP 地址。下载及激活不跟随跳转。独立主站可用 `AGENT_RUNTIME_PRIMARY_HOST` 指定自己的主机名，并将 `AGENT_RUNTIME_PUBLIC_HOST` 配成相同域名。请保持安装、激活和后续同步使用同一主站。

## 运行和更新

发送给平台的只有运营数据：用量、对账凭证、余额与套餐查询、在线台数、版本号、站点域名和品牌名称，以及激活校验和更新检查。任务内容、对话、代码、文件和成员名单不发送给平台。为了让 IDE 按邮箱找到所属站点，站点会发送成员邮箱的加密摘要，不发送邮箱原文。

测试环境中安装约半分钟，升级约 20 秒。实际时长取决于网络、磁盘和数据量。首次登录前请确保管理员邮箱可以收到验证码。本机附件由客户自行备份。

- 网站以无登录权限的 roan-self 用户运行。激活私钥为 `/var/lib/roan-self/site/site.key`，格式为 Ed25519 PKCS#8 PEM。激活成功后只保存约定的返回值到同目录的 `activation.json`。站点环境文件为 `server.env`。这些文件均为 0600。
- 安装向导将发信设置保存到站点目录下的 `smtp.json`，权限为 0600。网页向导采用所选的加密方式。命令行安装时端口 465 使用 SSL，其他端口使用 STARTTLS。请在首次登录前配置好发信邮箱，以便接收验证码。搬迁时沿用客户在新服务器上填写的设置。
- 新上传的文件默认保存在数据库旁的 `local-files` 目录，搬来的文件保存在 `files` 目录。更改文件存储和发信设置请参阅[自管站的文件和发信配置](../../docs/self-managed-files-mail.md)。
- 初次签发通过 Certbot 独立验证 80 端口，使用证书机构的服务须同意其订户协议。之后由 HAProxy 转发验证请求，每天两次检查续期。请保持 80 和 443 可访问，证书续期时无需停站。
- 每小时检查签名版本清单。管理员在后台点“备份并升级”后才下载和切换。准备环境时旧版继续运行。切换时短暂停站，备份数据库和网站配置。新版启动失败时切回旧版并恢复备份。命令行也可以执行 `sudo roan-self check` 和 `sudo roan-self upgrade`。
- 用 `sudo roan-self configure --source https://packages.example.org/roan` 修改安装包源。新源需要使用相同的签名密钥。
- 故障排查可运行 `sudo journalctl -u roan-setup -u roan-https -u roan-site -u roan-upgrade -u roan-renew` 和 `systemctl list-timers 'roan-*'`。证书签发失败时检查域名、80 和 443、公网路由以及证书机构的申请限制。

## 备份与迁移

每日凌晨 3 点左右保存 SQLite 一致性快照、网站配置和个人密钥保管库。默认保留 14 天，可用 `sudo roan-self configure --days 30` 修改。自动清理仅处理本机每日备份。升级前备份、手工整站导出和恢复前保留的旧数据由客户自行管理。归档可能含有邮箱密码等敏感内容，请限制访问并使用加密存储。站点激活私钥、TLS 私钥和 S3 凭据不进入归档。

```sh
sudo roan-self backup
sudo roan-self restore /var/backups/roan-self/daily-实际文件名.tar.gz
sudo roan-self export
sudo roan-self import /var/backups/roan-self/export-实际文件名.tar.gz
```

命令输出生成的文件路径。日常恢复保留本机附件，整站导出额外包含网站数据目录中的本机文件。导出、恢复和导入期间会短暂停站。只导入自己可信的完整归档。程序校验站点、域名、文件摘要和数据库，成功替换前会将旧数据移到站点目录下的 pre-restore 目录。

迁移时先导出并安全传送文件，在新服务器上用同一站点的新激活码安装，再执行导入。继续使用原域名时，切换域名解析后新服务器才能申请证书。重新激活会使原服务器的密钥失效。不要复制旧服务器的激活私钥。

如果迁移时改用新域名，请先用新域名完成安装并确认可以访问，再明确指定导出时的原域名。

```sh
sudo roan-self import /root/export.tar.gz --from-domain old.example.org
```

导入会核对原域名和站点身份，并保留新服务器的域名、证书和激活身份。不指定原域名时仍要求归档域名与本机一致。日常备份恢复只接受本机域名。

要同步每日备份到客户自己的 S3，准备仅管理员可读的 JSON 文件，如下所示。使用私有存储桶、受限凭据及客户自己的生命周期规则。S3 上传失败时保留本地文件。

```json
{"endpoint":"https://s3.example.org","bucket":"my-private-backups","region":"us-east-1","access":"ACCESS","secret":"SECRET"}
```

```sh
sudo roan-self configure --s3 /root/backup.json
sudo roan-self configure --no-s3
```

## 卸载

`sudo roan-self uninstall` 停止自管站服务并移除程序和单元文件。配置、密钥、数据库及备份保留，使用相同公钥重新安装可继续使用。只有 `sudo roan-self uninstall --purge` 才会一并清除本机站点数据及备份。请先核对备份。远端 S3 文件由客户管理。

