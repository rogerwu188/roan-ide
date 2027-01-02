"""An outer boundary for the entire CLI, including built-in readers, plugins and child processes.

Linux (including WSL): a private mount, PID and network namespace. The only
socket crossing namespaces speaks the filtered proxy protocol. macOS: a
default-deny Seatbelt profile allowing only the task and the per-run proxy.
"""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile

from worker import isolation, trial_proxy

DISPATCH = "http://dispatch.invalid/mcp"

# Started *inside* the sandbox. Nothing here has credentials or a host network socket.
# bwrap tears down the PID namespace when this foreground process exits, including
# grandchildren which daemonised, called setsid(), or still hold a pipe.
RELAY = r'''
import ctypes, errno, os, socket, sys, threading, subprocess

# The keyring and VM sockets (notably on WSL) need a separate boundary from
# the network namespace. Don't permit asynchronous socket creation via io_uring.
def restrict():
    class Comparison(ctypes.Structure):
        _fields_ = [("arg", ctypes.c_uint), ("op", ctypes.c_int),
                    ("a", ctypes.c_uint64), ("b", ctypes.c_uint64)]
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    ctx = ctypes.c_void_p(lib.seccomp_init(0x7fff0000))  # SCMP_ACT_ALLOW
    if not ctx:
        raise OSError("seccomp_init")
    deny = 0x50000 | errno.EPERM
    for name in (b"keyctl", b"add_key", b"request_key", b"io_uring_setup", b"socket"):
        nr = lib.seccomp_syscall_resolve_name(name)
        if nr < 0:
            raise OSError("unknown syscall")
        # Allow only AF_UNIX, INET, INET6 and NETLINK. Deny all families above 16.
        comparisons = [None]
        if name == b"socket":
            comparisons = [Comparison(0, 4, i, 0) for i in range(16) if i not in (1, 2, 10)]
            comparisons.append(Comparison(0, 6, 16, 0))  # SCMP_CMP_GT
        for rule in comparisons:
            if lib.seccomp_rule_add_array(ctx, deny, nr, int(rule is not None),
                                          ctypes.byref(rule) if rule is not None else None):
                raise OSError("seccomp_rule_add")
    if lib.seccomp_load(ctx):
        raise OSError("seccomp_load")
    lib.seccomp_release(ctx)
restrict()

for key in ("HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR"):
    if key in os.environ:
        os.makedirs(os.environ[key], mode=0o700, exist_ok=True)
sock = socket.socket()
sock.bind(("127.0.0.1", 18181))
sock.listen(64)
def copy(src, dst):
    try:
        while data := src.recv(65536):
            dst.sendall(data)
    except OSError:
        pass
    try:
        dst.shutdown(socket.SHUT_WR)
    except OSError:
        pass
def handle(client):
    with client, socket.socket(socket.AF_UNIX) as remote:
        remote.connect("/run/ar/proxy")
        thread = threading.Thread(target=copy, args=(client, remote), daemon=True)
        thread.start()
        copy(remote, client)
        thread.join()
def listen():
    while True:
        threading.Thread(target=handle, args=(sock.accept()[0],), daemon=True).start()
threading.Thread(target=listen, daemon=True).start()
sys.exit(subprocess.call(sys.argv[1:]))
'''

SYSTEM = ("/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/lib64", "/usr/libexec",
          "/usr/share", "/usr/include", "/lib", "/lib64", "/etc/ssl/certs", "/etc/alternatives",
          "/etc/ld.so.cache", "/etc/localtime", "/etc/os-release", "/etc/nsswitch.conf",
          "/etc/ca-certificates", "/etc/fonts", "/etc/mime.types")
MAC_SYSTEM = ("/System/Library", "/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/libexec",
              "/usr/share", "/Library/Developer/CommandLineTools", "/private/etc/ssl", "/private/etc/hosts",
              "/private/etc/localtime", "/private/var/db/timezone", "/dev/null", "/dev/random", "/dev/urandom",
              "/dev/fd", "/dev/tty")


def _node():
    """Find a packaged Node runtime without making a user bin directory readable."""
    path = shutil.which("node")
    if not path:
        return None
    binary = Path(path).resolve()
    # Python wheel installs expose a Python shim in bin, not the actual runtime.
    if binary.stat().st_size < 4096:
        candidates = sorted(binary.parent.parent.glob("lib/python*/site-packages/nodejs_wheel/bin/node"))
        if candidates:
            binary = candidates[-1].resolve()
    return binary


def _program(argv):
    binary = Path(shutil.which(argv[0]) or argv[0]).resolve(strict=True)
    files = [binary]
    if binary.name == "codex":
        for name in ("codex-code-mode-host", "codex-exec-server", "rg"):
            helper = binary.with_name(name)
            if helper.is_file() and not helper.is_symlink():
                files.append(helper)
    # Include an npm CLI's installed package, never its parent (often the user's home).
    for directory in binary.parents:
        if directory.parent.name == "node_modules" or (
                directory.name in ("codex", "claude-code") and directory.parent.name in ("@openai", "@anthropic-ai")):
            files = [directory]
            break
    if binary.suffix in (".js", ".mjs", ".cjs"):
        node = _node()
        if node is None:
            raise FileNotFoundError("node")
        argv = [str(node), str(binary), *argv[1:]]
    else:
        argv = [str(binary), *argv[1:]]
    if node := _node():
        files.append(node)
        npm = node.parent.parent / "lib/node_modules/npm"
        if (npm / "bin/npm-cli.js").is_file() and not npm.is_symlink():
            files.append(npm)
    return argv, files


def _mac_profile(root, files, port):
    def path(value):
        return json.dumps(str(value), ensure_ascii=False)
    reads = " ".join(f"(subpath {path(p)})" for p in (*MAC_SYSTEM, *files, root))
    return f"""(version 1)
(deny default)
(allow process-fork)
(allow process-exec {reads})
(allow sysctl-read (sysctl-name-prefix "hw.") (sysctl-name-prefix "machdep.cpu.")
    (sysctl-name "kern.osrelease") (sysctl-name "kern.ostype") (sysctl-name "kern.osversion")
    (sysctl-name "kern.version") (sysctl-name "kern.argmax") (sysctl-name "kern.osproductversion"))
(allow signal (target same-sandbox))
(allow file-read* file-map-executable {reads})
(allow file-read-metadata (literal "/") (literal "/dev") (literal "/usr"))
(allow file-write* (subpath {path(root)}) (literal "/dev/null") (literal "/dev/tty"))
(allow network-outbound (remote ip "localhost:{port}"))
"""


def _linux(root, files, socket_dir):
    cmd = ["bwrap", "--die-with-parent", "--unshare-all", "--cap-drop", "ALL",
           "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    for name in SYSTEM:
        path = Path(name)
        if path.is_symlink():
            cmd += ["--symlink", os.readlink(path), name]
        elif path.exists():
            cmd += ["--ro-bind", name, name]
    # Codex also uses /tmp for its nested sandbox. Give it disposable
    # scratch, keeping the ancestors of a task under /tmp read-only.
    seal = []
    if root.is_relative_to("/tmp") and root.parent != Path("/tmp"):
        parent = str(Path("/tmp") / root.parts[2])
        cmd += ["--tmpfs", parent]
        seal = ["--remount-ro", parent]
    for file in files:
        if file.name == "node" and file.is_file():
            cmd += ["--symlink", str(file), "/run/bin/node"]
        if file.name == "npm" and file.is_dir():
            for tool in ("npm", "npx"):
                cmd += ["--symlink", str(file / "bin" / (tool + "-cli.js")), "/run/bin/" + tool]
        if file.name == "codex" and file.is_file():
            # A Codex home below /tmp does not always get the CLI's argv[0] aliases.
            cmd += ["--symlink", str(file), "/run/bin/codex-linux-sandbox",
                    "--symlink", str(file), "/run/bin/apply_patch"]
        if not any(file.is_relative_to(name) for name in SYSTEM) and not file.is_relative_to(root):
            cmd += ["--ro-bind", str(file), str(file)]
    return [*cmd, "--ro-bind", str(socket_dir), "/run/ar", "--bind", str(root), str(root),
            *seal, "--remount-ro", "/", "--chdir", str(root), "--", "/usr/bin/python3", "-I", "-S", "-c", RELAY]


def _environment(root, port):
    home = root / ".ar-trial"
    proxy = f"http://127.0.0.1:{port}"
    env = dict(HOME=str(home), PATH="/run/bin:/usr/bin:/bin:/usr/sbin:/sbin", USER="trial", LOGNAME="trial",
               LANG="C.UTF-8", SHELL="/bin/bash", TMPDIR=str(root), AR_RENDER_DIR=str(root / ".ar-render"),
               GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_AUTHOR_NAME="Trial", GIT_COMMITTER_NAME="Trial",
               GIT_AUTHOR_EMAIL="trial@example.invalid", GIT_COMMITTER_EMAIL="trial@example.invalid",
               NO_PROXY="127.0.0.1,localhost", HTTPS_PROXY=proxy, HTTP_PROXY=proxy)
    for key in ("NO_PROXY", "HTTPS_PROXY", "HTTP_PROXY"):
        env[key.lower()] = env[key]
    return env


def _model(argv, env, broker):
    base = env["HTTP_PROXY"] + broker.prefix
    if broker.dispatch:
        # The bearer stays with the broker even when the CLI exposes its own environment.
        env["AR_DISPATCH_TOKEN"] = "local"
        argv[:] = [arg.replace(DISPATCH, base + "/mcp") for arg in argv]
    if broker.task["adapter"] == "claude_code":
        env.update(ANTHROPIC_BASE_URL=base, ANTHROPIC_AUTH_TOKEN="local",
                   CLAUDE_CONFIG_DIR=env["HOME"] + "/claude", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                   CLAUDE_CODE_DISABLE_AUTOMEMORY="1", DISABLE_AUTOUPDATER="1")
    elif broker.task["adapter"] == "codex":
        env.update(CODEX_HOME=env["HOME"] + "/codex", sampleproject_MODEL_TOKEN="local")
        # Both exec and app-server use this provider. No user auth.json or config.toml is mounted.
        argv[2:2] = ["-c", 'model_provider="ar_trial"', "-c",
                     'model_providers.ar_trial={name="Trial",base_url=' + json.dumps(base + "/v1") +
                     ',env_key="sampleproject_MODEL_TOKEN",wire_api="responses",requires_openai_auth=false,'
                     'supports_websockets=false}', "-c", 'shell_environment_policy.inherit="all"']
    return env


class Launch:
    def __init__(self, task, origin, root):
        if Path(root).is_symlink():
            raise ValueError("invalid task directory")
        self.root = Path(root).resolve(strict=True)
        self.broker = trial_proxy.Broker(task, origin)
        self.stack = contextlib.ExitStack()
        self.extra_env = {}     # settings of the CLI, never a credential or an address

    async def prepare(self, argv, files=()):
        argv, binary = _program(argv)
        files = list(dict.fromkeys([*binary, *(Path(p).resolve(strict=True) for p in files if p and Path(p).is_file())]))
        if platform.system() == "Darwin":
            self.broker.server = await asyncio.start_server(self.broker.serve, "127.0.0.1", 0)
            port = self.broker.server.sockets[0].getsockname()[1]
            prefix = [isolation.SANDBOX_EXEC, "-p", _mac_profile(self.root, files, port)]
        elif platform.system() == "Linux":
            directory = self.stack.enter_context(tempfile.TemporaryDirectory(prefix="ar-egress-"))
            # Linux sockaddr_un has room for only 108 bytes, even under a long private TMPDIR.
            fd = os.open(directory, os.O_DIRECTORY)
            try:
                self.broker.server = await asyncio.start_unix_server(self.broker.serve, f"/proc/self/fd/{fd}/proxy")
            finally:
                os.close(fd)
            port = 18181
            prefix = _linux(self.root, files, directory)
        else:
            raise OSError("unsupported sandbox")
        self.stack.callback(self.broker.close)
        env = _model(argv, _environment(self.root, port), self.broker) | self.extra_env
        if platform.system() == "Darwin":
            for item in files:
                if item.name == "node" and item.is_file():
                    env["PATH"] = str(item.parent) + ":" + env["PATH"]
                if item.name == "npm" and item.is_dir():
                    env["PATH"] += ":" + str(item / "bin")
            # Create the private CLI directories inside Seatbelt, never walk an
            # executor-controlled path in the worker.
            setup = ("import os,sys\nfor key in ('HOME','CODEX_HOME','CLAUDE_CONFIG_DIR'):\n"
                     " if key in os.environ: os.makedirs(os.environ[key],mode=0o700,exist_ok=True)\n"
                     "os.execv(sys.argv[1],sys.argv[1:])")
            prefix += ["/usr/bin/python3", "-I", "-S", "-c", setup]
        return [*prefix, *argv], env

    async def spawn(self, argv, cwd, *, files=(), **options):
        try:
            command, env = await self.prepare(list(argv), files)
            tracker = None
            if platform.system() == "Darwin":
                from worker import resguard
                import secrets
                private = self.stack.enter_context(tempfile.TemporaryDirectory(prefix="ar-scope-"))
                tracker = resguard.Tracker(Path(private) / "state.json")
                env[resguard.SCOPE_ENV] = secrets.token_hex(16)
                tracker.start("run", env[resguard.SCOPE_ENV])
            proc = await asyncio.create_subprocess_exec(*command, cwd=cwd, env=env, **options)
            if tracker:
                tracker.add_group("run", proc.pid)
        except BaseException:
            self.stack.close()
            raise

        async def release():
            try:
                if tracker:
                    # wait() can wait for pipe EOF from a background process.
                    while proc.returncode is None:
                        await asyncio.to_thread(tracker.sample, "run")
                        await asyncio.sleep(.2)
                    await asyncio.to_thread(tracker.finish, "run")
                await proc.wait()
            finally:
                self.stack.close()
        proc.trial_release = asyncio.create_task(release())
        return proc


def check():
    """A fresh process using the same allowlist and network isolation as actual orders."""
    with tempfile.TemporaryDirectory(prefix="ar-trial-check-") as tmp:
        base = Path(tmp).resolve()
        root = base / "run"
        root.mkdir()
        outside = base / "forbidden"
        outside.write_text("private")
        import socket
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            port = sock.getsockname()[1]
            if platform.system() == "Darwin":
                cmd = [isolation.SANDBOX_EXEC, "-p", _mac_profile(root, [], 18181)]
            elif platform.system() == "Linux":
                proxy = base / "proxy"
                proxy.mkdir()
                cmd = _linux(root, [], proxy)
            else:
                return False
            program = isolation.PROBE + """
try:
    open(beside).read()
except OSError:
    pass
else:
    sys.exit(2)
"""
            result = subprocess.run([*cmd, "/usr/bin/python3", "-I", "-S", "-c", program, str(root),
                                     str(outside), str(port)], cwd=root, env=_environment(root, 18181),
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
            return (result.returncode == 0 and json.loads(result.stdout) ==
                    dict(inside=True, outside=False, net=False) and outside.read_text() == "private")


def ready():
    try:
        return check()
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
