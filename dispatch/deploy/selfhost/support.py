"""Shared paths and messages for a single self-managed site."""
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from bootstrap import LANGS, MESSAGES, Problem, tr

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from deploy.selfhost import snapshot as cloudctl

USER = "roan-self"
OPT = Path("/opt/roan-self")
CURRENT = OPT / "current"
ETC = Path("/etc/roan-self")
BASE = Path("/var/lib/roan-self")
SITE = BASE / "site"
BACKUPS = Path("/var/backups/roan-self")
UNITS = Path("/etc/systemd/system")
CLI = Path("/usr/local/bin/roan-self")
LOCAL = SimpleNamespace(mode="none")
LANG = os.environ.get("ROAN_LANGUAGE", "zh")

MESSAGES.update({
    "local_source": ("独立站请使用自己的签名安装包源。", "Use your own signed package source for a standalone site.",
                     "독립 사이트에는 직접 서명한 패키지 저장소를 사용하세요.", "Usa tu propio repositorio de paquetes firmados para el sitio independiente.",
                     "独立サイトではご自身の署名済みパッケージの配布元を使ってください。"),
    "test_mail": ("发信设置测试成功。", "Outgoing mail is working.", "발신 메일 테스트에 성공했습니다.", "El correo de prueba se envió correctamente.",
                  "メール送信テストに成功しました。"),
    "setup": ("设置站点", "Set up your site", "내 사이트 설정", "Configure su sitio",
              "お客様のサイトを設定"),
    "domain": ("网站域名", "Domain", "도메인", "Dominio",
               "サイトのドメイン"),
    "admin": ("首位管理员邮箱", "First administrator email", "첫 관리자 이메일", "Correo del primer administrador",
              "最初の管理者のメールアドレス"),
    "mail_from": ("发信邮箱", "Sender email", "발신 이메일", "Correo del remitente",
                  "送信元メールアドレス"),
    "smtp_host": ("SMTP 服务器（选填）", "SMTP server (optional)", "SMTP 서버(선택)", "Servidor SMTP (opcional)",
                  "SMTP サーバー（任意）"),
    "smtp_user": ("SMTP 用户名", "SMTP username", "SMTP 사용자 이름", "Usuario SMTP",
                  "SMTP ユーザー名"),
    "smtp_password": ("SMTP 密码", "SMTP password", "SMTP 비밀번호", "Contraseña SMTP",
                      "SMTP パスワード"),
    "smtp_port": ("SMTP 端口", "SMTP port", "SMTP 포트", "Puerto SMTP",
                  "SMTP ポート"),
    "code": ("激活码", "Activation code", "활성화 코드", "Código de activación",
             "アクティベーションコード"),
    "activate": ("申请证书并激活", "Get a certificate and activate", "인증서 발급 및 활성화", "Obtener certificado y activar",
                 "証明書を取得して有効化"),
    "mail_help": ("请填写发信服务设置，以便接收登录验证码。", "Configure outgoing mail to receive sign-in codes.",
                  "로그인 코드를 받으려면 발신 메일을 설정하세요.", "Configure el correo de salida para recibir los códigos de acceso.",
                  "ログイン認証コードを受け取るため、メール送信を設定してください。"),
    "waiting": ("正在申请证书并激活，请稍候…", "Requesting a certificate and activating…",
                "인증서 발급 및 활성화 중…", "Solicitando el certificado y activando…",
                "証明書を取得して有効化しています。しばらくお待ちください。"),
    "tunnel": ("在电脑上通过 SSH 转发端口，再打开以下网址", "Forward the port over SSH, then open this URL",
               "SSH 포트 전달 후 이 주소를 여세요", "Redirija el puerto por SSH y abra esta URL",
               "パソコンで SSH ポート転送を設定し、次の URL を開いてください"),
    "ready": ("网站正在启动，请打开", "Site starting. Open", "사이트 시작 중입니다. 열기", "Iniciando el sitio. Abra",
              "サイトを起動しています。次の URL を開いてください"),
    "invalid": ("请检查激活码、域名、邮箱和 SMTP 设置。", "Check the activation code, domain, email and SMTP settings.",
                "활성화 코드, 도메인, 이메일 및 SMTP 설정을 확인하세요.", "Revise el código, dominio, correo y SMTP.",
                "アクティベーションコード、ドメイン、メールアドレス、SMTP 設定を確認してください。"),
    "dns": ("无法验证域名。请将 A 和 AAAA 记录指向本机公网地址，删除无效记录，放行 80 和 443 后重试。",
            "Domain validation failed. Point A and AAAA to this server, remove stale records and allow ports 80 and 443.",
            "도메인을 확인할 수 없습니다. A와 AAAA를 이 서버로 지정하고 이전 레코드를 삭제한 뒤 80, 443 포트를 여세요.",
            "No se pudo validar el dominio. Apunte A y AAAA al servidor, quite registros antiguos y abra 80 y 443.",
            "ドメインを確認できません。A と AAAA レコードをこのサーバーの公開 IP に向け、無効なレコードを削除し、ポート 80 と 443 を開放してから再試行してください。"),
    "activation": ("激活失败，请检查主站连接和激活码是否有效。", "Activation failed. Check connectivity and code validity.",
                   "활성화 실패. 연결과 코드 유효성을 확인하세요.", "Error de activación. Revise la conexión y el código.",
                   "有効化できません。メインサイトへの接続とコードの有効性を確認してください。"),
    "rollback": ("新版启动失败，已恢复原版本和数据库。", "Startup failed. Previous version and database restored.",
                 "시작 실패. 이전 버전과 데이터베이스를 복원했습니다.", "Error de inicio. Se restauraron la versión y la base de datos anteriores.",
                 "新版の起動に失敗したため、以前のバージョンとデータベースを復元しました。"),
    "archive": ("备份无效或与当前网站不匹配。", "Invalid backup or site mismatch.",
                "백업이 잘못되었거나 사이트가 다릅니다.", "Copia no válida o de otro sitio.",
                "バックアップが無効か、現在のサイトと一致しません。"),
    "kept": ("程序已卸载，数据和备份已保留。", "Program removed. Data and backups retained.",
             "프로그램을 제거했습니다. 데이터와 백업은 유지됩니다.", "Programa eliminado. Se conservan los datos y las copias.",
             "アンインストールしました。データとバックアップは保持されています。"),
    "done": ("操作完成。", "Done.", "완료했습니다.", "Listo.",
             "操作が完了しました。"),
    "busy": ("其他维护操作正在进行。", "Maintenance already running.", "유지 보수가 진행 중입니다.", "Mantenimiento en curso.",
             "別のメンテナンス作業を実行中です。"),
    "upload": ("本机备份已保存，上传 S3 失败。", "Local backup saved. S3 upload failed.",
               "로컬 백업을 저장했지만 S3 업로드에 실패했습니다.", "Copia local guardada. Falló la subida a S3.",
               "ローカルにバックアップを保存しました。S3 へのアップロードに失敗しました。"),
})


def write(path, value):
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False) + "\n"
    cloudctl.write_private(path, value, LOCAL)


def read(path):
    return json.loads(path.read_text())


def version(root=CURRENT):
    return (root / "VERSION").read_text().strip()


def installation(site):
    """Stable project and backup identity, also after a local site connects."""
    local = site / "local.json"
    return read(local if local.exists() else site / "activation.json")


def link_settings(site, main):
    return dict(SITE_LINK_URL=main, SITE_LINK_KEY=site / "site.key", SITE_LINK_FILE=site / "activation.json")
