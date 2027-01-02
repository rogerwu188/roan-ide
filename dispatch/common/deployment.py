"""部署默认值：程序里所有「只对某一家部署成立」的地址和名字都集中在这里，别处不再写死。

每一项都可以用同名环境变量（或 ~/.config/agent-runtime/env 里的一行）覆盖；没设就用这里的默认值，
自己部署时通常只需要设 AGENT_RUNTIME_PUBLIC_HOST，其余用到再设。

进程启动时读一次，改了要重启。空值一律表示「没有这一项」。
"""
import os

from common import config

DEFAULTS = {
    # 主站的公开域名：带着旧数据的主站沿用旧名称；官网页面、自助开站、工位机型证明只在它上面开放
    "AGENT_RUNTIME_PRIMARY_HOST": "",
    "AGENT_RUNTIME_DEFAULT_TRIAL_HOST": "",
    # 单独给桌面端下载页和更新源用的域名
    "AGENT_RUNTIME_IDE_HOST": "",
    # 自助开站的上级域名（ROAN_SITE_BASE_DOMAIN 优先）
    "AGENT_RUNTIME_SITE_DOMAIN": "example.com",
    # 附件存储在 AGENT_RUNTIME_S3_* 没设时的取值；凭据文件相对 HOME
    "AGENT_RUNTIME_DEFAULT_S3_ENDPOINT": "",
    "AGENT_RUNTIME_DEFAULT_S3_BUCKET": "",
    "AGENT_RUNTIME_DEFAULT_S3_CREDS": ".config/agent-runtime/s3.env",
    # 登录邮件的发件人（AGENT_RUNTIME_MAIL_FROM 优先）
    "AGENT_RUNTIME_DEFAULT_MAIL_FROM": "",
    # 桌面端安装包的官方目录和备用下载地址（ROAN_IDE_RELEASE_BASE / ROAN_IDE_GITHUB_DOWNLOAD 优先）
    "AGENT_RUNTIME_IDE_RELEASE_BASE": "",
    "AGENT_RUNTIME_IDE_GITHUB_DOWNLOAD": "https://github.com/rogerwu188/roan-os/releases/download",
    # 没有设置仓库的老工位和主站使用的仓库
    "AGENT_RUNTIME_LEGACY_REPOS": "",
    # 工位机型证明、「已上线」标记和专用备料命令认的那一个仓库（owner/name）
    "AGENT_RUNTIME_STATION_REPO": "",
    # 一次性迁移：名为 multiagent 的项目默认的基准分支
    "AGENT_RUNTIME_SEED_BASE_REF": "",
    # 主站旧数据里 default 项目的显示名、管理员派单时的署名
    "AGENT_RUNTIME_LEGACY_PROJECT_LABEL": "默认项目",
    "AGENT_RUNTIME_LEGACY_SUBMITTER": "管理员",
    # 主站上不能转为专用机的共用机器：编号=主机名，逗号分隔
    "AGENT_RUNTIME_SHARED_MACHINES": "",
    # 管理员已点名保留的任务，在首次升级清理前即生效。本机还可用 cleanup-keep.txt 追加。
    "AGENT_RUNTIME_CLEAN_KEEP_TASKS": "",
    # 原部署的调度限制。编号列表为空时不设置专用限制。
    "AGENT_RUNTIME_NO_CODE_FAILOVER": "",
    "AGENT_RUNTIME_REQUIRE_BUILD_SAMPLE": "",
    "AGENT_RUNTIME_STATION_NUMBERS": "",
    "AGENT_RUNTIME_OPERATIONS_INBOX": "Operations",
    "AGENT_RUNTIME_SUPERVISOR_INBOX": "Coordinator",
    "AGENT_RUNTIME_TASK_PROTOCOL": "team-task",
    # 登录页上的外部链接（同名 ROAN_* 变量优先），空的不显示
    "AGENT_RUNTIME_VENDOR_NAME": "",
    "AGENT_RUNTIME_VENDOR_URL": "",
    "AGENT_RUNTIME_DEFAULT_RENT_URL": "",
    "AGENT_RUNTIME_DEFAULT_BUY_URL": "",
    "AGENT_RUNTIME_DEFAULT_CENTER_URL": "",
    "AGENT_RUNTIME_DEFAULT_SIGNUP_URL": "",
}
# One distribution domain for the built-in host names. Runtime overrides stay independent:
# changing the suffix for new mirrors must never redirect an existing installation.
DEFAULTS = {k: v.replace("{domain}", DEFAULTS["AGENT_RUNTIME_SITE_DOMAIN"]) for k, v in DEFAULTS.items()}
try:
    _FILE = config.parse_env_file(config.ENV_FILE)   # 有的模块在 load_env 之前就被导入
except OSError:
    _FILE = {}


def value(name: str) -> str:
    return os.environ.get(name, _FILE.get(name, DEFAULTS[name])).strip()


def _machines(text: str) -> dict:
    rows = (row.partition("=") for row in text.split(",") if "=" in row)
    return {int(num): host.strip() for num, _, host in rows if num.strip().isdigit() and host.strip()}


def _numbers(name: str) -> frozenset[int]:
    return frozenset(int(n) for n in value(name).split(",") if n.strip().isdecimal())


PRIMARY_HOST = value("AGENT_RUNTIME_PRIMARY_HOST").lower()
IDE_HOST = value("AGENT_RUNTIME_IDE_HOST").lower()
SITE_DOMAIN = value("AGENT_RUNTIME_SITE_DOMAIN").lower()
S3_ENDPOINT = value("AGENT_RUNTIME_DEFAULT_S3_ENDPOINT")
S3_BUCKET = value("AGENT_RUNTIME_DEFAULT_S3_BUCKET")
S3_CREDS = value("AGENT_RUNTIME_DEFAULT_S3_CREDS")
MAIL_FROM = value("AGENT_RUNTIME_DEFAULT_MAIL_FROM")
IDE_RELEASE_BASE = value("AGENT_RUNTIME_IDE_RELEASE_BASE").rstrip("/")
IDE_GITHUB_DOWNLOAD = value("AGENT_RUNTIME_IDE_GITHUB_DOWNLOAD").rstrip("/")
LEGACY_REPOS = value("AGENT_RUNTIME_LEGACY_REPOS")
STATION_REPO = value("AGENT_RUNTIME_STATION_REPO").lower()
SEED_BASE_REF = value("AGENT_RUNTIME_SEED_BASE_REF")
LEGACY_PROJECT_LABEL = value("AGENT_RUNTIME_LEGACY_PROJECT_LABEL")
LEGACY_SUBMITTER = value("AGENT_RUNTIME_LEGACY_SUBMITTER")
SHARED_MACHINES = _machines(value("AGENT_RUNTIME_SHARED_MACHINES"))
CLEAN_KEEP_TASKS = frozenset(t.strip() for t in value("AGENT_RUNTIME_CLEAN_KEEP_TASKS").split(",") if t.strip())
NO_CODE_FAILOVER = _numbers("AGENT_RUNTIME_NO_CODE_FAILOVER")
REQUIRE_BUILD_SAMPLE = _numbers("AGENT_RUNTIME_REQUIRE_BUILD_SAMPLE")
STATION_NUMBERS = _numbers("AGENT_RUNTIME_STATION_NUMBERS")
OPERATIONS_INBOX = value("AGENT_RUNTIME_OPERATIONS_INBOX") or "Operations"
SUPERVISOR_INBOX = value("AGENT_RUNTIME_SUPERVISOR_INBOX") or "Coordinator"
TASK_PROTOCOL = value("AGENT_RUNTIME_TASK_PROTOCOL") or "team-task"
VENDOR_NAME = value("AGENT_RUNTIME_VENDOR_NAME") or "Provider"
VENDOR_URL = value("AGENT_RUNTIME_VENDOR_URL")
RENT_URL = value("AGENT_RUNTIME_DEFAULT_RENT_URL")
BUY_URL = value("AGENT_RUNTIME_DEFAULT_BUY_URL")
CENTER_URL = value("AGENT_RUNTIME_DEFAULT_CENTER_URL")
SIGNUP_URL = value("AGENT_RUNTIME_DEFAULT_SIGNUP_URL")
