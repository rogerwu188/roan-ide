"""Read-only inventory outside the worker directory. No registration, heartbeat or execution path."""
import argparse
import json
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx

from adapters.base import own_secrets
from common import config, dedicated as words, machine
from common.version import USER_AGENT
from worker import clean_policy, cleanup_preview, dedicated, dedicated_save, git_safe, machine_type, salvage
from worker.dedicated_files import UNCERTAIN
from worker.dedicated_guard import PRIVATE, Retain, Scope, secret

ASSUMPTION = "未收到服务端机器类型，按专用机器假设。仅预演，不会授权清理。"
SHARED = "共享开发机，不清理工位目录以外的文件。"
LOW = "仅预演磁盘低于清理线时的处理方式，不删除、不上传、不推送。"


def lookup(worker):
    """A preview query cannot issue a cleanup lease, renew a worker or submit a report."""
    token = config.get("AGENT_RUNTIME_WORKER_TOKEN")
    if not token:
        return
    try:
        target = httpx.URL(worker.url)
        if not (target.scheme == "https" or target.scheme == "http" and (
                target.host in ("127.0.0.1", "localhost", "::1") or config.get("AGENT_RUNTIME_ALLOW_INSECURE") == "1")):
            return
        with httpx.Client(headers={"Authorization": "Bearer " + token, "User-Agent": USER_AGENT}, timeout=30) as client:
            result = client.post(worker.url + "/w/machine-type", json={
                "worker_id": worker.worker_id, "device": machine_type.device_key(worker.url)})
            data = result.raise_for_status().json()
        if isinstance(data, dict) and data.get("machine_type") in (words.DEDICATED, words.SHARED):
            return data["machine_type"]
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
        return


def notice(kind):
    if kind == words.SHARED:
        return SHARED
    return "专用机器" if kind == words.DEDICATED else ASSUMPTION


def display(path):
    value = "/".join("***" if secret(part) else part for part in str(path).split("/"))
    for token in own_secrets():
        value = value.replace(token, "***")
    return value


def held(path, reason, size=None):
    return dict(path=display(path), bytes=size, will_delete=False, reclaimable_bytes=0, reason=reason)


def git_reason(repo):
    # Local refs can show work needing rescue, but never prove that the remote has a copy.
    local = []
    if salvage.run(repo, "rev-parse", "--verify", "--quiet", "refs/stash", allow=(0, 1)):
        local.append("本地有 stash")
    if salvage.head(repo) and salvage.run(repo, "rev-list", "-1", "HEAD", "--branches", "--not", "--remotes=origin"):
        local.append("有提交未在本地的 origin 记录中找到")
    local.append(words.RESCUE if salvage.origin(repo) else words.FAILED_GIT)
    return "，".join(local)


def inspect(scope, root, guard, destination):
    # The same partition as live cleanup, without calling sweep, execute, rescue or any storage operation.
    allocated = {}
    try:
        items = dedicated.plans(scope, root, guard, allocated=allocated)
        for path, kind, entries, data, _ in items:
            size = sum(allocated.get(p, 0) for p in entries)
            try:
                scope.idle(path, guard, strict=True)
                kind, data = dedicated.classify_copy(scope, path, kind, entries, data, guard)
                if kind in UNCERTAIN:
                    yield held(path, kind + "，等待管理员确认", size)
                elif kind == words.REPO:
                    yield held(path, git_reason(path), size)
                elif data:
                    yield held(path, kind + "，" + (words.MIGRATE if destination else words.NO_STORAGE), size)
                elif kind in words.AUTOMATIC or kind == words.COPY:
                    yield dict(path=display(path), bytes=size, will_delete=True, reclaimable_bytes=size,
                               reason=kind + "，" + words.REMOVE)
                else:
                    yield held(path, words.UNKNOWN, size)
            except Retain as exc:
                yield held(path, str(exc), size)
            except Exception:
                yield held(path, words.UNSAFE, size)
    except Retain as exc:
        size = None
        if str(exc) == words.BUSY:
            try:
                scope.inspect(root, allocated=allocated, metadata_only=True)
                size = sum(allocated.values())
            except (OSError, Retain):
                pass
        yield held(root, str(exc), size)
    except Exception:
        yield held(root, words.UNSAFE)


def unverified(scope, path):
    """Sizes when the service inventory is unavailable are informative only. Never open file bodies."""
    if any(path.is_relative_to(p) or p.is_relative_to(path) for p in scope.reserved):
        return held(path, words.PROTECTED)
    allocated = {}
    try:
        scope.inspect(path, allocated=allocated, metadata_only=True)
    except Retain as exc:
        return held(path, str(exc))
    except (OSError, ValueError):
        return held(path, words.UNSAFE)
    return held(path, words.UNSAFE, sum(allocated.values()))


def preview(worker, machine_kind=None, *, emit=None):
    if worker.host in words.PRIMARY_SHARED.values():
        machine_kind = words.SHARED
    assumed = machine_kind not in (words.DEDICATED, words.SHARED)
    shared = machine_kind == words.SHARED
    result = dict(machine_type=None if assumed else machine_kind, assumed=assumed, dry_run=True,
                  notice=notice(machine_kind),
                  directories=[], count=0, delete_count=0, reclaimable_bytes=0, incomplete=0)
    if shared:
        return result
    scope = Scope(Path.home(), worker.work_root, worker.state_dir, list)
    scope.policy.dry_run = True
    scope.policy.sizes.storage = worker.state_dir / "storage.json"
    scope.policy.worker_unit = f"agent-runtime-worker-{worker.name}.service"
    scope.reserved.append(config.ENV_FILE.expanduser().absolute())
    destination = dedicated_save.destination(scope.home)
    if destination:
        scope.reserved.extend(destination[1])
    current = clean_policy.CURRENT.set(scope.policy)
    git = git_safe.PREVIEW.set(True)
    try:
        try:
            guard = scope.guard()
        except (OSError, ValueError, Retain, subprocess.SubprocessError):
            guard = None
            result["guard_error"] = "进程或系统服务清单无法完整读取，工位外全部保留"
            if emit:
                print(result["guard_error"], flush=True)
        for root in scope.candidates(include_protected=True):
            if root.name.lower() in PRIVATE or secret(root.name):
                rows = [held(root, words.PROTECTED)]
            elif guard is None:
                rows = [unverified(scope, root)]
            else:
                rows = inspect(scope, root, guard, destination)
            for row in rows:
                result["directories"].append(row)
                result["count"] += 1
                result["delete_count"] += row["will_delete"]
                result["reclaimable_bytes"] += row["reclaimable_bytes"]
                result["incomplete"] += row["reason"] == words.UNSAFE
                if emit:
                    emit(row)
    finally:
        git_safe.PREVIEW.reset(git)
        clean_policy.CURRENT.reset(current)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="只读预演工位目录以外的清理，不注册、不上传、不推送、不删除")
    parser.add_argument("--env-file", type=Path, help="工位配置文件，默认使用 AGENT_RUNTIME_ENV_FILE 或 ~/.config/agent-runtime/env")
    parser.add_argument("--worker-id", help="注册的工位 ID，默认 主机名:工位名")
    parser.add_argument("--json", action="store_true", help="输出 JSON 清单，大小单位为字节")
    args = parser.parse_args(argv)
    try:
        host = socket.gethostname()
        worker = SimpleNamespace(host=host)
        kind = words.SHARED
        if host not in words.PRIMARY_SHARED.values():
            if args.env_file:
                config.ENV_FILE = args.env_file.expanduser()
                if not config.ENV_FILE.is_file():
                    raise ValueError()
            config.load_env()
            host = machine.worker_host(host)
            root = Path(config.get("AGENT_RUNTIME_WORK_ROOT")).expanduser()
            name = config.get("AGENT_RUNTIME_WORKER_NAME")
            worker = SimpleNamespace(host=host, work_root=root, name=name,
                                     url=config.get("AGENT_RUNTIME_SERVER_URL").rstrip("/"),
                                     worker_id=args.worker_id or f"{host}:{name}",
                                     state_dir=Path(config.get("AGENT_RUNTIME_STATE_DIR") or root / ".state").expanduser())
            kind = lookup(worker)
        if not args.json:
            print(notice(kind), flush=True)
            if kind != words.SHARED:
                print(LOW, flush=True)
        result = preview(worker, kind, emit=None if args.json else cleanup_preview.print_row)
    except Exception:
        print("无法开始预演，请核对工位配置、主目录、磁盘和读取权限。未清理任何文件。", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        size = result["reclaimable_bytes"]
        print(f'共 {result["count"]} 项，预计删除 {result["delete_count"]} 项，核验不完整 {result["incomplete"]} 项。')
        print(f'预计可释放 {size} 字节（{size / 2**30:.2f} GiB），只计可直接删除的文件。')
    return int(bool(result["incomplete"]))


if __name__ == "__main__":
    from worker import pace
    pace.one_cpu()
    sys.exit(main())
