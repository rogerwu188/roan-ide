"""Shared receipt vocabulary. Paths and identifiers are never translation templates."""
from common.deployment import SHARED_MACHINES

LIMIT = 256
CACHE = "可再生成的缓存"
TEMP = "临时文件"
BUILD = "编译生成的文件"
DEPS = "可重新安装的依赖"
INSTALLER = "安装包"
REPO = "Git 代码仓库"
DATA = "输出成果（成品影片或交付文件）"
BUSINESS = "业务数据库或正式数据文件"
CODE = "未纳入 Git 的源代码"
FRAMES = "渲染帧或临时帧序列"
ASSET = "下载的素材"
LOG = "日志"
INTERMEDIATE = "中间文件"
AMBIGUOUS = "大文件，无法判断是正式数据、输出成果还是过程数据"
DECIDE = "请确认用途。正式数据和成果先上传，过程数据直接删除"
UNCLEAR = "无可用存储，仅在确认是过程数据后直接删除"
REMAINING = "保留，仓库内还有未处理的清单项目"
UNKNOWN = "用途不明，可能仍有用"
COPY = "已核实的旧代码副本"
REMOVE = "直接删除"
RESCUE = "先将未推送的提交、stash 和未提交的代码推到救援分支，核对后删除"
MIGRATE = "上传到云端并核验，成功后立即删除本地文件"
DIRECT = "放弃云端副本，单独确认后直接删除，不再上传"
ONCE = "仅本次处理，不会自动删除"
LOW = "空间不足时自动清理"
BUSY = "保留，任务、进程、服务或定时任务正在使用"
PROTECTED = "保留，涉及系统、软件、工位、配置或密钥"
UNSAFE = "保留，无法确认路径、磁盘或占用情况"
CHANGED = "保留，清单生成后内容发生变化"
FAILED_GIT = "保留，无法确认代码已在远端保存"
NO_STORAGE = "保留，云端存储未配置或不可用"
FAILED_DATA = "保留，文件上传失败"
VERIFY_FAILED = "保留，云端副本校验未通过"
NETWORK_FAILED = "保留，无法连接云端存储"
UPLOAD_TIMEOUT = "保留，连接或上传超时"
UPLOAD_DENIED = "保留，云端存储拒绝访问，请检查权限"
UPLOAD_REJECTED = "保留，云端存储拒绝了上传请求"
ENCRYPT_FAILED = "保留，文件加密失败"
UPLOAD_IO = "保留，上传时无法读写文件"
UPLOAD_SPACE = "保留，上传所需的本地临时空间不足"
STOPPED = "保留，已停止清理或有新任务"
FAILED_DELETE = "未能全部删除，请重新检查剩余文件"
DELETED = "已删除"
SAVED = "已核对远端副本并删除本地文件"
DISCARDED = "管理员已确认不备份数据，已删除本地文件"


CLOUD = {BUSINESS, DATA}
AUTOMATIC = {CACHE, TEMP, BUILD, DEPS, INSTALLER, FRAMES, ASSET, LOG, INTERMEDIATE}
UPLOAD_ERRORS = {NO_STORAGE, FAILED_DATA, VERIFY_FAILED, NETWORK_FAILED, UPLOAD_TIMEOUT,
                 UPLOAD_DENIED, UPLOAD_REJECTED, ENCRYPT_FAILED, UPLOAD_IO, UPLOAD_SPACE}

PROTOCOL = 2
DEDICATED = "dedicated"
SHARED = "shared_development"
PRIMARY_SHARED = SHARED_MACHINES
