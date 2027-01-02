"""Start the console and one worker on this computer. Run with python3 start.py."""
import argparse
import asyncio
from contextlib import redirect_stderr, redirect_stdout
import errno
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import traceback

HERE = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = 8787
ADMIN = "admin@example.com"
LOGIN = "/_local/login"
WORKER_HOST = "computer.local"
LOG = None


MIN_PYTHON = (3, 10)
MANAGED_PYTHON = max(MIN_PYTHON, (3, 12))
BIN_DIRS = (Path("/opt/homebrew/bin"), Path("/usr/local/bin"))
FRAMEWORK = Path("/Library/Frameworks/Python.framework/Versions")

# The launcher has to work before any of the application packages are installed.
LANGUAGES = ("en", "zh", "ja", "ko", "es")
MESSAGES = {
    "stop": ("Press Ctrl+C to stop.", "按 Ctrl+C 停止。", "Ctrl+C で停止します。",
             "중지하려면 Ctrl+C를 누르세요.", "Pulsa Ctrl+C para detener el servicio."),
    "confirm": (
        "This cannot be undone. Delete all local data in ~/.roan-os and start over? [y/N] ",
        "清空后无法撤销。确认清空 ~/.roan-os 中的全部本机数据并重新开始？[y/N] ",
        "元に戻せません。~/.roan-os のローカルデータをすべて削除して再起動しますか？[y/N] ",
        "되돌릴 수 없습니다. ~/.roan-os의 모든 로컬 데이터를 삭제하고 다시 시작할까요? [y/N] ",
        "Esta acción es irreversible. ¿Borrar los datos locales de ~/.roan-os y empezar de nuevo? [s/N] "),
    "cancel": ("Cancelled. Your data was kept.", "已取消，数据已保留。", "キャンセルしました。データは保持されます。",
               "취소했습니다. 데이터가 보존되었습니다.", "Se canceló la operación. Se conservaron los datos."),
    "help": (
        "Start ROAN OS locally. Use --reset to erase local data after confirmation.",
        "启动本机 ROAN OS。使用 --reset 可在确认后清空本机数据。",
        "ROAN OS をローカルで起動します。--reset は確認後にデータを削除します。",
        "ROAN OS를 로컬에서 시작합니다. --reset은 확인 후 로컬 데이터를 삭제합니다.",
        "Inicia ROAN OS en este equipo. Usa --reset para borrar los datos locales tras confirmar."),
    "no_browser": (
        "Print the login link without opening a browser.",
        "只打印登录链接，不打开浏览器。",
        "ブラウザを開かずにログインリンクを表示します。",
        "브라우저를 열지 않고 로그인 링크만 표시합니다.",
        "Muestra el enlace de acceso sin abrir el navegador."),
    "args": (
        "Invalid arguments. Run python3 start.py --help for usage.",
        "启动参数无效。请运行 python3 start.py --help 查看用法。",
        "引数が無効です。python3 start.py --help で使い方を確認してください。",
        "시작 옵션이 잘못되었습니다. python3 start.py --help로 사용법을 확인하세요.",
        "Opciones no válidas. Consulta python3 start.py --help."),
    "platform": ("Unsupported system. Use macOS or Linux.", "当前系统不受支持。请在 Mac 或 Linux 上运行。",
                 "未対応のシステムです。Mac または Linux をお使いください。",
                 "지원하지 않는 시스템입니다. Mac 또는 Linux에서 실행하세요.",
                 "Sistema no compatible. Usa macOS o Linux."),
    "unsafe": (
        "Unsafe data directory. Use a regular directory you own at ~/.roan-os.",
        "本机数据目录不安全。请使用自己拥有的普通目录 ~/.roan-os。",
        "データフォルダが安全ではありません。自分が所有する通常のフォルダを ~/.roan-os に使用してください。",
        "데이터 폴더가 안전하지 않습니다. ~/.roan-os에 본인 소유의 일반 폴더를 사용하세요.",
        "La carpeta de datos no es segura. Usa una carpeta normal de tu propiedad en ~/.roan-os."),
    "busy": (
        "ROAN OS is already running. Press Ctrl+C in the original terminal to stop it.",
        "本机 ROAN OS 已在运行。请先在原终端按 Ctrl+C 停止。",
        "ROAN OS は起動中です。元のターミナルで Ctrl+C を押して停止してください。",
        "ROAN OS가 이미 실행 중입니다. 기존 터미널에서 Ctrl+C를 눌러 중지하세요.",
        "ROAN OS ya está en marcha. Pulsa Ctrl+C en la terminal original para detenerlo."),
    "venv": (
        "Could not create the Python environment. Check access to PyPI and write access to ~/.roan-os.",
        "无法创建 Python 环境。请检查能否访问 PyPI 以及 ~/.roan-os 是否可写。",
        "Python 環境を作成できません。PyPI への接続と ~/.roan-os の書き込み権限を確認してください。",
        "Python 환경을 만들 수 없습니다. PyPI 연결 및 ~/.roan-os 쓰기 권한을 확인하세요.",
        "No se pudo crear el entorno de Python. Comprueba el acceso a PyPI y el permiso de escritura en ~/.roan-os."),
    "log": (
        "See ~/.roan-os/start.log for details.", "详情请查看 ~/.roan-os/start.log。",
        "詳細は ~/.roan-os/start.log をご確認ください。", "자세한 내용은 ~/.roan-os/start.log를 확인하세요.",
        "Consulta los detalles en ~/.roan-os/start.log."),
    "python": (
        "Could not download Python. Check access to PyPI and GitHub, then try again.",
        "下载 Python 失败。请检查能否访问 PyPI 和 GitHub 后重试。",
        "Python をダウンロードできません。PyPI と GitHub への接続を確認して再試行してください。",
        "Python을 다운로드하지 못했습니다. PyPI와 GitHub 연결을 확인하고 다시 시도하세요.",
        "No se pudo descargar Python. Comprueba el acceso a PyPI y GitHub y vuelve a intentarlo."),
    "dependencies": (
        "Could not install dependencies. Check your connection to PyPI and try again.",
        "依赖安装失败。请检查网络和 PyPI 连接后重试。",
        "依存パッケージをインストールできません。PyPI への接続を確認して再試行してください。",
        "필수 패키지를 설치하지 못했습니다. PyPI 연결을 확인하고 다시 시도하세요.",
        "No se pudieron instalar las dependencias. Comprueba la conexión a PyPI y vuelve a intentarlo."),
    "port": (
        "No local port is available. Free a port and try again.", "没有可用的本机端口。请释放一个端口后重试。",
        "空きポートがありません。ポートを空けて再試行してください。",
        "사용 가능한 로컬 포트가 없습니다. 포트를 비우고 다시 시도하세요.",
        "No hay puertos locales disponibles. Libera un puerto y vuelve a intentarlo."),
    "local": ("Local access only.", "仅限本机访问。", "この端末からのみアクセスできます。",
              "이 컴퓨터에서만 접근할 수 있습니다.", "Solo se permite el acceso local."),
    "invalid": (
        "Invalid or used link. Restart to get a new link.", "链接无效或已使用。请重新启动获取新链接。",
        "リンクが無効か使用済みです。再起動して新しいリンクを取得してください。",
        "잘못되었거나 이미 사용한 링크입니다. 다시 시작해 새 링크를 받으세요.",
        "El enlace no es válido o ya se usó. Reinicia para obtener otro."),
    "admin": ("Local administrator", "本机管理员", "ローカル管理者", "로컬 관리자", "Administrador local"),
    "computer": ("This computer", "本机", "このコンピュータ", "이 컴퓨터", "Este equipo"),
    "missing_admin": ("Local administrator unavailable.", "本机管理员不可用。", "ローカル管理者を利用できません。",
                      "로컬 관리자를 사용할 수 없습니다.", "El administrador local no está disponible."),
    "timeout": (
        "Local worker connection timed out. Allow access to 127.0.0.1 and try again.",
        "本机终端连接超时。请允许访问 127.0.0.1 后重试。",
        "ローカル端末への接続がタイムアウトしました。127.0.0.1 へのアクセスを許可して再試行してください。",
        "로컬 터미널 연결 시간이 초과되었습니다. 127.0.0.1 접근을 허용하고 다시 시도하세요.",
        "El equipo local no respondió a tiempo. Permite el acceso a 127.0.0.1 y vuelve a intentarlo."),
    "permission": (
        "Access denied. Check ~/.roan-os permissions and local network access.",
        "本机访问权限不足。请检查 ~/.roan-os 的读写权限和本机网络权限。",
        "アクセスできません。~/.roan-os の権限とローカルネットワークへのアクセスを確認してください。",
        "접근 권한이 부족합니다. ~/.roan-os 권한과 로컬 네트워크 접근 권한을 확인하세요.",
        "Acceso denegado. Comprueba los permisos de ~/.roan-os y el acceso a la red local."),
    "io": (
        "Local resources unavailable. Check free space and folder permissions and try again.",
        "本机资源不可用。请检查可用空间和目录权限后重试。",
        "ローカルリソースを利用できません。空き容量とフォルダの権限を確認して再試行してください。",
        "로컬 리소스를 사용할 수 없습니다. 여유 공간과 폴더 권한을 확인하고 다시 시도하세요.",
        "Recursos locales no disponibles. Comprueba el espacio y los permisos de la carpeta y vuelve a intentarlo."),
    "components": (
        "Startup files are missing. Download the full source and try again.",
        "启动组件缺失。请重新下载完整源码后重试。",
        "起動用ファイルがありません。ソース一式を再ダウンロードしてください。",
        "시작 파일이 없습니다. 전체 소스 코드를 다시 다운로드하세요.",
        "Faltan archivos de inicio. Vuelve a descargar el código fuente completo."),
    "service": (
        "Local startup failed. Check Python and the local settings and try again.",
        "本机服务启动失败。请检查 Python 环境和本机配置后重试。",
        "起動できません。Python 環境とローカル設定を確認して再試行してください。",
        "시작하지 못했습니다. Python 환경과 로컬 설정을 확인하고 다시 시도하세요.",
        "No se pudo iniciar el servicio. Comprueba Python y la configuración local y vuelve a intentarlo."),
}


def language():
    value = next((os.environ[key] for key in ("LC_ALL", "LC_MESSAGES", "LANGUAGE", "LANG")
                  if os.environ.get(key)), "")
    if sys.platform == "darwin" and value.split(".")[0] in ("", "C", "POSIX"):
        try:
            prefs = subprocess.check_output(["/usr/bin/defaults", "read", "-g", "AppleLanguages"],
                                            stderr=subprocess.DEVNULL, timeout=2, text=True)
            value = prefs.lstrip(' (\t\n"')
        except (OSError, subprocess.SubprocessError, UnicodeError):
            pass
    code = value[:2].lower()
    return code if code in LANGUAGES else "en"


LANG = language()


def message(key):
    return MESSAGES[key][LANGUAGES.index(LANG)]


def diagnostic(stage, exc=None):
    """Only record known labels, error codes and stack locations. Never copy
    command lines, URLs, exception text or child output into the log."""
    if LOG is None or LOG.closed:
        return
    lines = [stage]
    if exc is not None:
        lines.append(type(exc).__name__)
        if isinstance(exc, OSError) and exc.errno:
            lines.append(errno.errorcode.get(exc.errno, str(exc.errno)))
        if isinstance(exc, subprocess.CalledProcessError):
            lines.append(f"exit={exc.returncode}")
            output = (exc.stdout or b"").lower()
            for cause in (b"ensurepip", b"No module named venv", b"No matching distribution",
                          b"Could not find a version", b"No space left", b"Permission denied",
                          b"Connection refused", b"timed out", b"Name or service not known",
                          b"Temporary failure in name resolution", b"CERTIFICATE_VERIFY_FAILED",
                          b"virtual environment already exists", b"Failed to create virtual environment",
                          b"Failed to download", b"No solution found"):
                if cause.lower() in output:
                    lines.append(cause.decode())
        for frame, line in traceback.walk_tb(exc.__traceback__):
            code = frame.f_code
            lines.append(f"  {Path(code.co_filename).name}:{line} {code.co_name}")
    try:
        print(" ".join(lines), file=LOG, flush=True)
    except OSError:
        pass


def open_log(home):
    path = home / "start.log"
    # The same launch can exec twice. Never follow a link or truncate a
    # different file through a hard link, even on the second pass.
    if not os.environ.pop("_ROAN_START_REEXEC", None):
        path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        os.close(fd)
        raise SystemExit(message("unsafe"))
    os.fchmod(fd, 0o600)
    return os.fdopen(fd, "a", encoding="utf-8")


def reset(data):
    try:
        answer = input(message("confirm"))
    except EOFError:
        answer = ""
    yes = {"zh": ("是",), "ja": ("はい",), "ko": ("예", "네"), "es": ("s", "sí", "si")}
    if answer.strip().lower() not in ("y", "yes", *yes.get(LANG, ())):
        print(message("cancel"))
        return False
    if data.exists():
        shutil.rmtree(data)
    return True


def compatible(python):
    if not python.is_file() or not os.access(python, os.X_OK):
        return False
    # A shim or an old symlink may not be the interpreter its name suggests.
    check = ("import sys, ssl, sqlite3, pyexpat; "
             f"sys.exit(sys.version_info[:2] < {MIN_PYTHON!r})")
    try:
        return subprocess.run([str(python), "-I", "-B", "-c", check], timeout=5,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def installed_python(home):
    dirs = [Path(p) for p in os.get_exec_path() if p] + list(BIN_DIRS)
    major, first = MIN_PYTHON
    for minor in range(max(13, first), first - 1, -1):
        version = f"{major}.{minor}"
        # Reuse a complete application environment directly on later starts.
        env = home / ("venv-" + version)
        if (env / "bin/pip").is_file() and compatible(env / "bin/python"):
            return env / "bin/python"
        for directory in dict.fromkeys(dirs + [FRAMEWORK / version / "bin"]):
            python = directory / ("python" + version)
            if compatible(python):
                return python.absolute()
    return None


def run_setup(cmd, error, **options):
    try:
        subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE if LOG else subprocess.DEVNULL,
                       stderr=subprocess.STDOUT if LOG else subprocess.DEVNULL, **options)
    except (OSError, subprocess.SubprocessError) as exc:
        diagnostic(error, exc)
        raise SystemExit(message(error)) from None


# Official PyPI wheels for Linux. Verify before opening the archive or
# executing anything, including on a machine with no pip or ensurepip.
UV_WHEELS = {
    "x86_64": ("8d/42/139e68d7d92bb90a33b5e269dbe474acb00b6c9797541032f859c5bf4c4d/"
               "uv-0.10.12-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
               "101481a1f48db6becf219914a591a588c0b3bfd05bef90768a5d04972bd6455e"),
    "aarch64": ("5d/07/a990708c5ba064b4eb1a289f1e9c484ebf5c1a0ea8cad049c86625f3b467/"
                "uv-0.10.12-py3-none-manylinux_2_17_aarch64.manylinux2014_aarch64.musllinux_1_1_aarch64.whl",
                "a5afe619e8a861fe4d49df8e10d2c6963de0dac6b79350c4832bf3366c8496cf"),
}


def uv_env(python, env):
    import urllib.request
    import zipfile

    path, digest = UV_WHEELS[os.uname().machine]
    diagnostic("Downloading uv from PyPI")
    try:
        with tempfile.TemporaryDirectory(dir=env.parent) as folder:
            wheel = Path(folder) / "uv.whl"
            checksum = hashlib.sha256()
            with urllib.request.urlopen("https://files.pythonhosted.org/packages/" + path, timeout=45) as src, \
                    wheel.open("wb") as dest:
                while dest.tell() < 32 * 1024 * 1024:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    checksum.update(chunk)
                    dest.write(chunk)
            if checksum.hexdigest() != digest:
                diagnostic("uv SHA-256 mismatch")
                raise SystemExit(message("venv"))
            uv = Path(folder) / "uv"
            with zipfile.ZipFile(wheel) as archive, archive.open("uv-0.10.12.data/scripts/uv") as src, \
                    uv.open("wb") as dest:
                shutil.copyfileobj(src, dest)
            uv.chmod(0o700)
            # Ubuntu creates pyvenv.cfg and bin/python before ensurepip fails.
            run_setup([str(uv), "venv", "--allow-existing", "--no-config", "--no-python-downloads", "--seed",
                       "--python", str(python), str(env)], "venv", timeout=180)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        diagnostic("uv bootstrap", exc)
        raise SystemExit(message("venv")) from None


def create_env(python, env, *, announce=True):
    if not (env / "bin/python").is_file() or not (env / "bin/pip").is_file():
        if announce:
            print("Creating the Python environment", flush=True)
        try:
            run_setup([str(python), "-I", "-B", "-m", "venv", str(env)], "venv")
        except SystemExit:
            if sys.platform != "linux" or os.uname().machine not in UV_WHEELS:
                raise
            uv_env(python, env)


def pip_install(python, error, *args):
    run_setup([str(python), "-I", "-m", "pip", "install", "--disable-pip-version-check",
               "--no-input", "--quiet", *args], error, env=dict(os.environ, PIP_KEYRING_PROVIDER="disabled"))


def managed_python(home, seed):
    version = "%s.%s" % MANAGED_PYTHON
    storage = home / "python"

    def cached():
        for python in sorted(storage.glob(f"cpython-{version}.*-*/bin/python3"), reverse=True):
            if compatible(python):
                return python
        return None

    python = cached()
    if python:
        return python
    # Isolate uv from system packages and keep its shims out of ~/.local/bin.
    tools = home / "bootstrap"
    print("Installing Python", flush=True)
    create_env(seed, tools, announce=False)
    pip_install(tools / "bin/python", "python", "uv>=0.8")
    run_setup([str(tools / "bin/uv"), "python", "install", "--no-config", "--no-bin",
               "--install-dir", str(storage), version], "python")
    python = cached()
    if not python:
        raise SystemExit(message("python"))
    return python


def restart(python):
    # Never replay --reset. The directory lock closes on exec.
    # Cache compiled modules privately, including when the checkout is read-only.
    cache = Path.home() / ".roan-os" / "pycache"
    args = [str(python), "-E", "-X", f"pycache_prefix={cache}", str(HERE / "start.py")]
    if "--no-browser" in sys.argv[1:]:
        args.append("--no-browser")
    os.execve(python, args, {**os.environ, "_ROAN_START_REEXEC": "1"})


def bootstrap(home):
    if sys.version_info[:2] < MIN_PYTHON:
        return restart(installed_python(home) or managed_python(home, sys.executable))
    if sys.platform == "darwin":
        # A mismatched Homebrew libexpat breaks plistlib and hence pip's
        # macOS version detection, even when python --version succeeds.
        try:
            import pyexpat  # noqa: F401
        except ImportError:
            return restart(installed_python(home) or managed_python(home, "/usr/bin/python3"))

    env = home / ("venv-%s.%s" % sys.version_info[:2])
    create_env(sys.executable, env)
    if Path(sys.prefix).resolve() != env.resolve():
        return restart(env / "bin/python")

    requirements = HERE / "requirements.txt"
    wanted = hashlib.sha256(requirements.read_bytes()).hexdigest()
    stamp = env / ".requirements"
    # Minimal Ubuntu images can lack the IANA database used by the CLI
    # quota clock. Install it in this environment, never as a system package.
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    extra = []
    try:
        ZoneInfo("America/Los_Angeles")
    except ZoneInfoNotFoundError:
        diagnostic("Installing missing time zone data")
        extra.append("tzdata==2026.6")
    modules = ("fastapi", "uvicorn", "httpx", "sse_starlette", "mcp", "cryptography", "python_multipart", "websockets")
    if (not extra and stamp.is_file() and stamp.read_text() == wanted
            and all(importlib.util.find_spec(name) for name in modules)):
        return
    print("Installing packages", flush=True)
    pip_install(sys.executable, "dependencies", "-r", str(requirements), *extra)
    stamp.write_text(wanted)


def bind(listener, first=PORT):
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    for port in range(first, 65536):
        try:
            listener.bind((HOST, port))
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            continue
        return f"http://{HOST}:{port}"
    raise SystemExit(message("port"))


def configure(home, url):
    # Keep the user's HOME, PATH and model logins. Never reuse a deployment's
    # settings, worker credentials, repositories or automatic maintenance.
    for key in list(os.environ):
        if key.startswith(("AGENT_RUNTIME_", "ROAN_", "_AR_", "AR_")):
            del os.environ[key]
    work = home / "work"
    work.mkdir(exist_ok=True)
    port = url.rsplit(":", 1)[1]
    bypass = os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or ""
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = f"{HOST},localhost,{bypass}".rstrip(",")
    # Standalone mode uses the server's on-disk attachment store. Without it,
    # a finished task can keep retrying an unconfigured remote upload.
    identity = home / "local.json"
    if not identity.exists():
        info = dict(hostname="", site="local-" + secrets.token_hex(10), instance=secrets.token_hex(16))
        temp = home / "local.json.tmp"
        temp.write_text(json.dumps(info))
        temp.replace(identity)
    project = "self-" + json.loads(identity.read_text())["site"]
    settings = dict(SITE_MODE="self", STANDALONE="1", PROJECT=project, PRIMARY_HOST="", PUBLIC_HOST="",
                    ENV_FILE=str(home / "local.env"),
                    ATTACHMENT_STORE="local", UPLOAD_LANES_DIR=str(home / "upload-locks"),
                    HOST=HOST, PORT=port, SERVER_URL=url, DB=str(home / "runtime.db"),
                    WORK_ROOT=str(work), INITIAL_ADMINS=ADMIN, INITIAL_ADMIN_NAME=message("admin"),
                    API_KEY=secrets.token_urlsafe(32), REPOS="", DEPLOY_KEY_REPOS="", DEFAULT_MAIL_FROM="",
                    TRUST_MODE="internal", FETCH_MODELS="0",
                    PROVISION="0", AUTO_UPGRADE="0", PROBE_SECONDS="0")
    os.environ.update({"AGENT_RUNTIME_" + key: value for key, value in settings.items()})


_price_access = threading.local()


def local_network(event, args):
    # Installed only in the launcher process, after pip. Model CLIs run as
    # separate programs and use their own connection when given a task.
    if event == "socket.getaddrinfo" and args[0] not in (HOST, None):
        if args[:2] == (getattr(_price_access, "host", None), 443):
            return
        raise PermissionError(message("local"))
    if event in ("socket.connect", "socket.sendto"):
        target = args[1] if event == "socket.connect" else args[-1]
        if isinstance(target, tuple) and target[0] != HOST:
            if event == "socket.connect" and target[:2] in getattr(_price_access, "addresses", ()):
                return
            raise PermissionError(message("local"))


def price_page(source):
    """Only this thread, during a fixed HTTPS GET. The provider client disables
    environment proxies and redirects. Never use URLs read from disk."""
    from urllib.parse import urlsplit
    from server import official_prices as prices

    if source not in (prices._OPENAI, prices._ANTHROPIC):
        raise PermissionError(message("local"))
    host = urlsplit(source).hostname
    try:
        _price_access.host = host
        _price_access.addresses = {addr[:2] for *_, addr in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
        return prices._fetch(source)
    finally:
        _price_access.__dict__.clear()


def store_prices(conn, source, day, rates, *, bundled=False):
    """Use the same dated snapshots and tier selection as official_prices.
    Each value is five rates, or a threshold and two sets of five rates."""
    from server import official_prices as prices

    adapter = prices._SOURCES[source]
    with prices._write(conn):
        for model, values in rates.items():
            tiered = len(values) == 3
            table = "official_prices"
            if tiered:
                table = "official_context_prices" if adapter == "codex" else "official_claude_context"
                limit, short, long = values
                values = (limit, *short, *long)
            fields = prices._COLUMNS[table]
            row = (adapter, model, day, source, *values)
            action = "IGNORE" if bundled else "REPLACE"
            conn.execute(f"INSERT OR {action} INTO {table} (adapter,model,as_of,source,{fields}) "
                         f"VALUES ({','.join('?' for _ in row)})", row)
            conn.execute("INSERT OR IGNORE INTO price_models VALUES(?,?,?,?)", (adapter, model, source, int(tiered)))


def seed_prices(conn):
    data = json.loads((HERE / "local-prices.json").read_text(encoding="utf-8"))
    for source, rates in data["sources"].items():
        store_prices(conn, source, data["as_of"], rates, bundled=True)
    diagnostic("Loaded bundled prices " + data["as_of"])


def refresh_prices(path, stop):
    from server import official_prices as prices, price_refresh, usage_maintenance

    try:
        with usage_maintenance.connection(path) as conn:
            for source in (prices._OPENAI, prices._ANTHROPIC):
                if stop.is_set():
                    return
                adapter = prices._SOURCES[source]
                try:
                    rates = prices._parse(source, price_page(source))
                    if stop.is_set():
                        return
                    store_prices(conn, source, prices._today(), rates)
                    diagnostic(f"Updated {adapter} prices")
                except Exception as exc:
                    diagnostic(f"Using saved {adapter} prices", exc)
            # Older local tasks may still be waiting for their first quote.
            price_refresh.retry_pending(conn, stop, prices._today())
    except Exception as exc:
        diagnostic("Price refresh", exc)


class LocalConsole:
    """An outer ASGI app for this listener only. Never add a route to server.app."""

    def __init__(self, site, url):
        if __package__:
            from . import local_tools
        else:
            import local_tools
        self.tools = local_tools.routes(site, url)
        self.site = site
        self.url = url
        self.token = secrets.token_urlsafe(32)

    def login(self, request):
        from starlette.responses import PlainTextResponse

        given = request.query_params.get("token", "")
        if (request.method != "GET" or not self.token
                or not secrets.compare_digest(self.token.encode(), given.encode())):
            return PlainTextResponse(message("invalid"), 403)
        member = self.site.db.one("SELECT * FROM members WHERE project=? AND email=? AND role='admin'",
                                  self.site.project(), ADMIN)
        if not member:
            return PlainTextResponse(message("missing_admin"), 403)
        # No await between comparison and consumption on this single event loop.
        self.token = None
        response = self.site.login_response(member, request)
        response.status_code = 303
        response.headers.update({"location": "/admin#overview", "cache-control": "no-store",
                                 "referrer-policy": "no-referrer"})
        return response

    async def __call__(self, scope, receive, send):
        from starlette.datastructures import Headers, MutableHeaders
        from starlette.requests import Request
        from starlette.responses import FileResponse, PlainTextResponse

        headers = Headers(scope=scope)
        if (not scope.get("client") or scope["client"][0] != HOST
                or headers.getlist("host") != [self.url[len("http://"):]]
                or headers.get("origin", self.url) != self.url
                or any(k == "forwarded" or k.startswith("x-forwarded-") for k in headers)):
            if scope["type"] == "websocket":
                return await send({"type": "websocket.close", "code": 1008})
            return await PlainTextResponse(message("local"), 403)(scope, receive, send)
        if scope["type"] == "http" and scope["path"] == LOGIN:
            return await self.login(Request(scope, receive))(scope, receive, send)
        if scope["type"] == "http" and scope["path"] == "/favicon.ico" and scope["method"] in ("GET", "HEAD"):
            icon = Path(self.site.__file__).parent / "windows/setup.ico"
            return await FileResponse(icon, media_type="image/x-icon")(scope, receive, send)

        async def local_send(message):
            if message["type"] == "http.response.start":
                policy = "default-src 'self' data: blob: 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'"
                MutableHeaders(scope=message).append("content-security-policy", policy)
            await send(message)

        if scope["type"] == "http" and scope["path"].startswith("/_local/tools"):
            return await self.tools(scope, receive, local_send)
        await self.site.app(scope, receive, local_send)


def local_programs():
    """Resolve again after an install, including one outside the browser."""
    from adapters import find_program, resolve_programs
    from worker.terminal_login import STATUS, search

    changed = False
    login_path = search({"HOME": str(Path.home()), "PATH": os.environ.get("PATH", os.defpath)})
    for command in STATUS.values():
        program = command[0]
        key = f"AGENT_RUNTIME_{program.upper()}_BIN"
        # Prefer the same executable as the login PTY, including a fresh install.
        # Never source shell profiles on a machine without the program.
        found = shutil.which(program, path=login_path) or find_program(program, shell=False)
        path = os.path.abspath(found) if found else "/nonexistent/" + program
        if os.environ.get(key) != path:
            os.environ[key] = path
            changed = True
    return resolve_programs(force=changed)


def login_status(name, programs, env):
    """Ask the same CLI the worker will run. Only fixed labels leave this function."""
    from worker.terminal_login import STATUS

    if not programs.get(name):
        return "missing"
    if programs.get(name + ":needs"):
        return "unavailable"
    try:
        result = subprocess.run([programs[name], *STATUS[name][1:]], env=env, cwd=env["HOME"],
                                timeout=5, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT)
    except PermissionError:
        return "permission"
    except subprocess.TimeoutExpired:
        return "timeout"
    except OSError:
        return "unavailable"
    # Both CLIs can use exit 1 for a failed read as well as a missing login.
    # Never log the output, even on a parsing error (it may include credentials).
    text = result.stdout.lower().strip()
    if result.returncode == 0:
        return "signed_out" if b'"loggedin":false' in b"".join(text.split()) else "ready"
    if any(word in text for word in (b"permission denied", b"operation not permitted", b"eacces", b"eperm")):
        return "permission"
    if any(word in text for word in (b"failed to read", b"error reading", b"failed to parse", b"cannot read")):
        return "unreadable"
    if result.returncode == 1 and (not text or b"not logged in" in text or b"not signed in" in text
                                   or b'"loggedin":false' in b"".join(text.split())):
        return "signed_out"
    return "unreadable"


async def update_logins(site, worker, *, initial=False):
    from worker import web_terminal
    from worker.terminal_login import STATUS

    programs = await asyncio.to_thread(local_programs)
    env = web_terminal.shell_env()
    values = await asyncio.gather(*(asyncio.to_thread(login_status, name, programs, env) for name in STATUS))
    report = dict(zip(STATUS, values))
    # Keep the terminal online for installation even when it cannot take any
    # orders. A registration change also retires outstanding long polls.
    offered = [a for a in worker.adapters if a not in STATUS]
    offered.extend(a for a in STATUS if report[a] == "ready")
    if initial or offered != worker.adapters:
        worker.adapters[:] = offered
        await worker.register()
    local = site.db.terminals.local_logins
    if local.get(worker.worker_id) != report:
        local[worker.worker_id] = report
        site.db.pages.clear()
    return report


async def connect_worker(site):
    from common import machine
    from worker.main import Worker

    # No persistent shared key or expiring legacy grace period. Redeeming for
    # the same host and name preserves its identity and retires the old token.
    code = site.mint_enrollment({}, 60, num=1, note=message("computer"))
    enrollment = await site.enroll_redeem(site.EnrollIn(code=code["code"], name="local", host=WORKER_HOST))
    os.environ["AGENT_RUNTIME_WORKER_NAME"] = "local"
    # Status, the interactive terminal and tasks run in different directories.
    for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR"):
        if os.environ.get(key):
            os.environ[key] = str(Path(os.environ[key]).expanduser().absolute())
    local_programs()
    # The server must not treat the worker's credential as a shared key.
    os.environ["AGENT_RUNTIME_WORKER_TOKEN"] = enrollment["worker_token"]
    try:
        worker = Worker()
    finally:
        del os.environ["AGENT_RUNTIME_WORKER_TOKEN"]
    worker.host = WORKER_HOST
    worker.identity = {"name": message("computer"), "os": machine.os_id()}
    # Keep the heartbeat's empty remote desktop cache valid for this process.
    # Even asking for a desktop ID can launch an unrelated program on the host.
    worker.rustdesk_at = float("inf")
    try:
        await asyncio.wait_for(update_logins(site, worker, initial=True), 25)
    except BaseException:
        await worker.http.aclose()
        raise
    return worker


async def take_orders(worker):
    """Use the normal lease, renewals, CLI adapters and receipts."""
    async def execute(task):
        try:
            await worker.run_task(task)
        except Exception as exc:
            print(f"任务执行失败：{exc}", flush=True)
        finally:
            worker.task_done(task["id"])

    while True:
        if not worker.adapters or worker.maintenance or worker.lease_held():
            await asyncio.sleep(1)
            continue
        if len(worker.running) >= worker.max_concurrency:
            await asyncio.wait(worker.running.values(), return_when=asyncio.FIRST_COMPLETED)
            continue
        try:
            status, task = await worker.poll_lease()
            if status == 404:
                await worker.register()
            if task and task["id"] not in worker.running:
                worker.running[task["id"]] = asyncio.create_task(execute(task))
            worker.backoff.reset()
        except Exception as exc:
            await worker.backoff.wait("本机终端", exc)


def local_defaults(site, fresh):
    if fresh:
        site.op_set_reserved("default", 0)
    else:
        # Before the first full-access registration, retire only the old
        # launcher's one-seat overrides. Preserve explicit administrator edits.
        site.db.run("""DELETE FROM machine_slots WHERE host=? AND adapter IN ('claude_code','codex')
                       AND slots=1 AND updated_by IS NULL AND EXISTS
                       (SELECT 1 FROM workers WHERE host=? AND trust_mode='sandbox')""",
                    WORKER_HOST, WORKER_HOST)


async def announce(terminal, link, *, no_browser=False):
    print(link, file=terminal)
    print(message("stop"), file=terminal, flush=True)
    if no_browser or os.environ.get("BROWSER", "").strip().lower() == "none":
        return
    if any(os.environ.get(key) for key in ("SSH_CLIENT", "SSH_CONNECTION", "SSH_TTY")):
        return
    if sys.platform == "linux" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return
    try:
        import webbrowser
        # Some openers wait for a response from the server on this event loop.
        await asyncio.to_thread(webbrowser.open, link)
    except Exception:
        pass


async def serve(listener, url, terminal, ready=None, *, no_browser=False):
    import uvicorn
    from common import config

    config.load_env()
    from server import app as site
    from worker import web_terminal

    # This process owns only local scheduling. Do not run the deployment
    # lifespan (site links, usage synchronization, price feeds) or the worker's
    # host provisioning, cleanup, remote desktop and inference probes.
    fresh = not Path(config.get("AGENT_RUNTIME_DB")).exists()
    site.init_db()
    local_defaults(site, fresh)
    seed_prices(site.db.conn)
    console = LocalConsole(site, url)

    class LocalTerminal(web_terminal.Station):
        async def accounts(self, worker):
            # The embedded worker shares the console's memory. Recheck immediately
            # after PTY login, also notice a login made in a separate terminal.
            while True:
                self.recheck.clear()
                self.changed.clear()
                report = await update_logins(site, worker)
                delay = 30 if "ready" in report.values() else 5
                try:
                    await asyncio.wait_for(self.recheck.wait(), delay)
                except asyncio.TimeoutError:
                    pass

    class Server(uvicorn.Server):
        async def main_loop(self):
            worker = await connect_worker(site)
            orders = asyncio.create_task(take_orders(worker))
            worker.background = [asyncio.create_task(worker.heartbeat_loop()),
                                 asyncio.create_task(worker.mem_sample_loop()),
                                 asyncio.create_task(LocalTerminal().run(worker))]
            jobs = [asyncio.create_task(site.reaper_loop()), asyncio.create_task(site.input_prep.loop(site))]
            stop = threading.Event()
            try:
                if ready is not None:
                    ready()
                await announce(terminal, f"{url}{LOGIN}?token={console.token}", no_browser=no_browser)
                diagnostic("Ready")
                threading.Thread(target=refresh_prices, args=(site.db.path, stop), daemon=True).start()
                await super().main_loop()
            finally:
                stop.set()
                self.stopping.set()
                await worker.shutdown(orders)
                for job in jobs:
                    job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)

    server = Server(uvicorn.Config(console, lifespan="off", proxy_headers=False,
                                   access_log=False, log_level="warning", timeout_graceful_shutdown=5))
    site.http_server = server
    server.stopping = asyncio.Event()
    try:
        # /mcp needs its session manager even without the deployment lifespan.
        async with site.mcp_asgi.lifespan():
            await server.serve(sockets=[listener])
    finally:
        site.db.conn.close()


class Options(argparse.ArgumentParser):
    def error(self, detail):
        self.exit(2, message("args") + "\n")


def main():
    global LOG
    if sys.platform not in ("linux", "darwin"):
        raise SystemExit(message("platform"))
    import fcntl

    parser = Options(add_help=False, allow_abbrev=False)
    parser.add_argument("-h", "--help", action="store_true")
    parser.add_argument("--reset", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if args.help:
        print("python3 start.py [--reset] [--no-browser]\n" + message("help"))
        print("--no-browser  " + message("no_browser"))
        return
    os.umask(0o077)
    home = Path.home() / ".roan-os"
    home.mkdir(mode=0o700, exist_ok=True)
    data = home / "data"
    if home.is_symlink() or home.stat().st_uid != os.getuid() or data.is_symlink():
        raise SystemExit(message("unsafe"))
    home.chmod(0o700)
    lock = os.open(home / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(message("busy")) from None
        LOG = open_log(home)
        diagnostic("Starting Python " + ".".join(map(str, sys.version_info[:3])))
        if args.reset and not reset(data):
            return
        bootstrap(home)
        print("Starting", flush=True)
        data.mkdir(exist_ok=True)
        with socket.socket() as listener:
            url = bind(listener)
            configure(data, url)
            sys.addaudithook(local_network)
            # The embedded server and worker share this process and print their
            # own diagnostics. Only the launcher writes to the user's terminal.
            terminal = sys.stdout
            with open(os.devnull, "w") as quiet, redirect_stdout(quiet), redirect_stderr(quiet):
                asyncio.run(serve(listener, url, terminal, no_browser=args.no_browser))
    except (SystemExit, Exception) as exc:
        diagnostic("Startup failed", exc)
        raise
    finally:
        if LOG is not None:
            LOG.close()
        os.close(lock)


def launch():
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (SystemExit, Exception) as exc:
        if isinstance(exc, SystemExit) and LOG is None:
            raise
        errors = ((asyncio.TimeoutError, "timeout"), (PermissionError, "permission"),
                  (OSError, "io"), (ImportError, "components"))
        key = next((key for kind, key in errors if isinstance(exc, kind)), "service")
        reason = str(exc) if isinstance(exc, SystemExit) and str(exc) in (
            message(k) for k in MESSAGES) else message(key)
        if LOG is not None:
            reason += " " + message("log")
        raise SystemExit(reason) from None


if __name__ == "__main__":
    launch()
