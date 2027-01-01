"""Read-only task cleanup inventory. Run from a checkout with python -B -m worker.cleanup_preview."""
import argparse
import hashlib
import json
import os
import re
import stat
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx

from adapters.base import own_secrets, secret_scope
from common import config, machine
from worker import clean_policy, cleanup, cloud_cleanup, cloud_rescue, cloud_space, git_safe
from worker import occupancy, salvage, session_slim, task_inventory, task_preserve
from worker.clean_policy import Keep


REASONS = {
    "not_finished": "任务仍在排队、备料或执行",
    "session_busy": "还有任务要接着使用这段对话",
    "session_slim_kept": "对话工作区还在迁移保护期内",
    "unknown_task": "没有查到可靠的调度状态，需重新查询",
    "running": "工位正在备料，或有进程可能正在使用目录",
    "snapshot_pending": "任务中途保存的进度还没有核对，正式清理时先向调度中心核对",
    "unknown": "无法核实进程占用或目录权限",
    "protected": "符合工位的保护设置",
    "unsafe_path": "路径、挂载点或工位记录不符合安全条件",
    "unsafe_repo": "逐个检查代码仓库，保存并核对后清理",
    "git_error": "将打包保存仓库和改动，读回核对后清理",
    "unverifiable": "文件或工位记录无法完整读取，需重新核验",
}


def measure(path):
    tree = task_inventory.Inventory(path, preview=True, collect=False)
    return tree.total, tree.checkout


def read_resume(path):
    """Only local scan facts can be reused. Never trust saved actions, text or remote results."""
    if not path:
        return {}
    if cloud_space._sensitive(str(path), path) or not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError()
    completed = {}
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError()
        while line := f.readline(16 << 20):
            if not line.endswith(b"\n"):  # timeout during a print, or an oversized record
                while line and not line.endswith(b"\n"):
                    line = f.readline(16 << 20)
                continue
            try:
                item = json.loads(line)
                if (isinstance(item, dict) and item.get("type") == "directory" and not item.get("incomplete")
                        and isinstance(item.get("path"), str) and "***" not in item["path"]):
                    completed[item["path"]] = item
            except (ValueError, RecursionError):
                continue
    return completed


def signature(path, tree, facts, job, local, hashes):
    # Include nested changes, the exact checkout and the receipt ledger. Age and remote
    # state are checked live. No checkpoint is ever consumed by a deletion path.
    key = ["preview-v3", str(path), tree.digest, tree.total, tree.checkout,
           (job or {}).get("token"), (job or {}).get("stay"),
           *(facts.get(k) for k in cloud_cleanup.PROOF_FIELDS), local, hashes]
    return hashlib.sha256(json.dumps(key, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def reusable(previous, path, tree, facts, job):
    local, hashes = previous.get("local"), previous.get("upload_sha256")
    counts = {"upload_bytes", "loose_count", "loose_bytes", "held_inside", "held_outside"}
    flags = {"checkout", "changes", "staged", "isolated", "sessions"}
    return (isinstance(local, dict) and set(local) == counts | flags
            and all(type(local[k]) is int and local[k] >= 0 for k in counts)
            and all(type(local[k]) is bool for k in flags)
            and isinstance(hashes, list) and all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v) for v in hashes)
            and signature(path, tree, facts, job, local, hashes) == previous.get("signature"))


def scan(worker, policy, path, facts, job, tree):
    plan = task_preserve.Plan(worker, policy, path, facts, job)
    plan.tree = tree
    staged = False

    def index_secret():
        nonlocal staged
        staged = True  # inventory only, never materialize an index blob

    changes = plan.inspect(index_secret)
    local = dict(checkout=changes is not None, changes=bool(changes), staged=staged,
                 isolated=bool(plan.secrets), sessions=bool(plan.sessions),
                 loose_count=tree.loose_count, loose_bytes=tree.loose_bytes,
                 upload_bytes=0, held_inside=0, held_outside=0)
    for file in plan.secrets.keys() | plan.sessions.keys() | plan.outputs.keys():
        info = file.lstat()
        if file in plan.outputs:
            local["upload_bytes"] += info.st_size
        if info.st_nlink == 1:
            local["held_inside" if file.is_relative_to(path / "repo") else "held_outside"] += info.st_blocks * 512
    return local, sorted(tree.upload_hashes)


def inspect(worker, policy, path, facts, row, resume=None):
    tree = task_inventory.Inventory(path, preview=resume is None)
    row["bytes"] = tree.total
    if session_slim.retained(path):
        raise Keep("session_slim_kept")
    if reason := cloud_cleanup.hold_reason(facts):
        raise Keep(reason)
    job = cloud_space.load_state(worker, path.name, readonly=True)
    vm = task_preserve.inspect_guard(worker, policy, path, job, facts, initial=True)
    task_preserve.check_writes(policy, path, vm, tree)
    previous = (resume or {}).get(row["path"])
    if previous and reusable(previous, path, tree, facts, job):
        local, hashes = previous["local"], previous["upload_sha256"]
        row["reused"] = True
    else:
        local, hashes = scan(worker, policy, path, facts, job, tree)
    repo = path / "repo"
    actions = []
    if facts.get("orphan"):
        actions.append("调度方已将此目录列为旧任务")
    code = local["changes"]
    if local["checkout"] and not code:
        commits, known = cloud_rescue.inspect_history(policy, repo, facts.get("repo"))
        code = not known or cloud_cleanup.missing_commits(repo, known, include_refs=False, local=commits)
    if code:
        actions.append("先救援代码改动" if local["changes"] else "提交尚未核实在远端，先救援代码")
    if local["loose_count"]:
        actions.append(task_preserve.loose_description(local["loose_count"], local["loose_bytes"]))
    if hashes:
        actions.append(f"补传 {len(hashes)} 个数据或成果文件（{local['upload_bytes']} 字节）")
    if local["isolated"] or local["staged"]:
        actions.append("疑似密钥只在本机隔离")
    if local["sessions"] or cloud_cleanup.continuable(facts):
        actions.append("保留对话或继续所需的起点")
    actions.append("未获确认的内容单独暂存" if code or hashes else "没有需补存的代码、数据或成果")
    # Withhold the entire checkout until the size of a necessary rescue is known.
    retained = local["held_outside"] + (tree.checkout if code or local["staged"] else local["held_inside"])
    row.update(will_delete=True, upload_bytes=local["upload_bytes"], upload_count=len(hashes),
               loose_count=local["loose_count"], loose_bytes=local["loose_bytes"], upload_sha256=hashes,
               reason="，".join(actions), reclaimable_bytes=max(0, tree.total - retained))
    if resume is not None:
        row.update(local=local, signature=signature(path, tree, facts, job, local, hashes))


@secret_scope()
def preview(worker, lookup, *, emit=None, resume=None):
    root = worker.work_root
    if not cleanup.valid_root(root):
        raise ValueError("unsafe root")
    policy = cleanup.Policy(root, dry_run=True)
    policy.sizes.storage = worker.state_dir / "storage.json"
    policy.worker_unit = f"agent-runtime-worker-{worker.name}.service"
    current = clean_policy.CURRENT.set(policy)
    git = git_safe.PREVIEW.set(True)
    rows, errors = [], 0
    try:
        paths = sorted(cleanup.candidates(root))
        if resume:
            # A second timeout must not starve the tail of the previous run.
            paths.sort(key=lambda path: path.relative_to(root).as_posix() in resume)
        protected_values = own_secrets()
        # Never send a status query for the task running this command.
        cwd = Path.cwd()
        active = {cleanup.task_id_of(p.name) for p in paths if cwd.is_relative_to(p)}
        for start in range(0, len(paths), 250):
            batch = paths[start:start + 250]
            ids = sorted({cleanup.task_id_of(p.name) for p in batch} - active)
            failure = ""
            try:
                data = lookup(ids) if ids else {"tasks": {}}
                tasks = dict(data["tasks"])
                for tid in data.get("unknown", []):
                    tasks.setdefault(tid, task_preserve.orphan())
            except httpx.HTTPStatusError as exc:
                failure = f"调度状态查询失败 HTTP {exc.response.status_code}，请核对工位身份及权限"
                tasks = {}
            except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, AttributeError):
                failure = "调度状态查询失败，请检查连接和工位配置"
                tasks = {}
            for path in batch:
                name = "/".join("***" if clean_policy.SECRET.search(part) else part
                                for part in path.relative_to(root).parts)
                for secret in protected_values:
                    name = name.replace(secret, "***")
                row = dict(path=name, bytes=None, will_delete=False, reclaimable_bytes=0)
                tid = cleanup.task_id_of(path.name)
                facts = {"status": "running"} if tid in active else tasks.get(tid)
                incomplete = not facts
                try:
                    inspect(worker, policy, path, facts, row, resume)
                except Keep as exc:
                    row["reason"] = REASONS.get(exc.code, REASONS["unverifiable"])
                    if exc.code in ("unsafe_repo", "directory_open") and exc.detail:
                        row["reason"] = exc.detail
                    if exc.code == "unknown_task" and failure:
                        row["reason"] = failure
                    if exc.code == "unknown" and (exc.detail or "").endswith((occupancy.UNKNOWN, occupancy.SHARED)):
                        row["reason"] = exc.detail
                except salvage.GitError:
                    row["reason"] = REASONS["git_error"]
                except Exception:
                    # Never print exception text, repository URLs, response bodies or payload names.
                    row["reason"] = REASONS["unverifiable"]
                    incomplete = True
                row["incomplete"] = incomplete
                errors += incomplete
                rows.append(row)
                if emit:
                    emit(row)
    finally:
        git_safe.PREVIEW.reset(git)
        clean_policy.CURRENT.reset(current)
    return dict(directories=rows, count=len(rows), delete_count=sum(r["will_delete"] for r in rows),
                reclaimable_bytes=sum(r["reclaimable_bytes"] for r in rows), incomplete=errors,
                upload_bytes=sum(r.get("upload_bytes", 0) for r in rows),
                loose_count=sum(r.get("loose_count", 0) for r in rows),
                loose_bytes=sum(r.get("loose_bytes", 0) for r in rows),
                reused=sum(bool(r.get("reused")) for r in rows))


def print_row(row):
    size = "大小未知" if row["bytes"] is None else f'{row["bytes"]} 字节'
    action = "将删" if row["will_delete"] else "保留"
    path = json.dumps(row["path"], ensure_ascii=False)
    print(f'{action}  {path}  {size}  预计释放 {row["reclaimable_bytes"]} 字节  {row["reason"]}', flush=True)


def summary(result):
    size = result["reclaimable_bytes"]
    print(f'共 {result["count"]} 个目录，预计删除 {result["delete_count"]} 个，'
          f'预计释放 {size} 字节（{size / 2**30:.2f} GiB），核验不完整 {result["incomplete"]} 个。')
    print("仅预演。估算不含共享文件、待补传文件、待救援的代码副本、隔离文件和对话记录。")


def main(argv=None):
    parser = argparse.ArgumentParser(description="只读预演工位任务目录清理，不注册、不上传、不推送、不删除")
    parser.add_argument("--env-file", type=Path, help="工位配置文件，默认使用 AGENT_RUNTIME_ENV_FILE 或 ~/.config/agent-runtime/env")
    parser.add_argument("--worker-id", help="注册的工位 ID，默认 主机名:工位名")
    parser.add_argument("--json", action="store_true", help="逐行输出 JSON，每个目录一行，最后一行汇总")
    parser.add_argument("--resume", type=Path, help="从前一次 --json 输出续跑，优先检查未完成的目录")
    args = parser.parse_args(argv)
    try:
        if args.env_file:
            config.ENV_FILE = args.env_file.expanduser()
            if not config.ENV_FILE.is_file():
                raise ValueError()
        config.load_env()
        root = Path(config.get("AGENT_RUNTIME_WORK_ROOT")).expanduser()
        name = config.get("AGENT_RUNTIME_WORKER_NAME")
        url = config.get("AGENT_RUNTIME_SERVER_URL").rstrip("/")
        token = config.get("AGENT_RUNTIME_WORKER_TOKEN")
        target = httpx.URL(url)
        if not token or not (target.scheme == "https" or target.scheme == "http" and (
                target.host in ("127.0.0.1", "localhost", "::1") or config.get("AGENT_RUNTIME_ALLOW_INSECURE") == "1")):
            raise ValueError()
        worker = SimpleNamespace(work_root=root, name=name, url=url, busy_dirs=set(),
                                 worker_id=args.worker_id or f"{machine.worker_host(socket.gethostname())}:{name}",
                                 state_dir=Path(config.get("AGENT_RUNTIME_STATE_DIR") or root / ".state").expanduser())
        with httpx.Client(headers={"Authorization": "Bearer " + token}, timeout=30) as client:
            def lookup(ids):
                response = client.post(url + "/w/tasks/status",
                                       json=dict(worker_id=worker.worker_id, ids=ids, include_hashes=True))
                return response.raise_for_status().json()

            def emit_json(row):
                print(json.dumps(dict(type="directory", **row), ensure_ascii=False), flush=True)

            resume = read_resume(args.resume) if args.json or args.resume else None
            result = preview(worker, lookup, emit=emit_json if args.json else print_row, resume=resume)
    except Exception:
        print("无法开始预演，请核对工位配置、工作目录及读取权限。", file=sys.stderr)
        return 2
    if args.json:
        result.pop("directories")
        print(json.dumps(dict(type="summary", **result), ensure_ascii=False), flush=True)
    else:
        summary(result)
    return int(bool(result["incomplete"]))


if __name__ == "__main__":
    from worker import pace
    pace.one_cpu()
    sys.exit(main())
