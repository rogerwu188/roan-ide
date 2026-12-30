"""an earlier change. Restore one verified text snapshot and compare it locally after a successful run."""
import json
import os
import stat
from contextlib import closing
from itertools import islice
from pathlib import Path

from common.local_snapshot import (FEATURE, INPUT, OUTPUT, MAX_BYTES, MAX_FILE, MAX_FILES,
                                   _excluded, _part, _text, _validate, parse_snapshot)
from worker.attachments import AttachmentError, IN_DIR

NOTE = ("\n\n本地项目快照已还原在工作目录的 project/ 下。只在 project/ 内修改和测试项目，"
        "不要提交或推送，不要修改附件或制作交付包。工位会自动比较并回传文本文件的新增、修改和删除。"
        "隐藏文件、依赖目录、构建产物、密钥和二进制文件不支持回传。")

# Do not traverse or expose the contents of potentially enormous dependency and cache trees.
CACHES = {"node_modules", "vendor", "__pycache__", ".venv", "venv", "env", ".cache", ".pytest_cache",
          ".mypy_cache", ".ruff_cache", ".tox", ".nox", ".hypothesis"}
TREE_DETAIL_LIMIT = 32  # show the directory instead of truncating a long list of excluded files
READ_FLAGS = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
              | getattr(os, "O_BINARY", 0))


def check_task(task):
    items = task.get("attachments")
    if (task.get("local_snapshot") is not True or any(task.get(k) for k in (
            "repo", "base_ref", "push", "session_key", "native_session_id", "resume_commit", "session_restore",
            "workdir", "psession", "previous_outputs", "workbench_continuation", "wb_previous", "history_attachment_ids", "wb_history"))
            or not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict)
            or items[0].get("name") != INPUT or type(items[0].get("size")) is not int
            or not 0 < items[0]["size"] <= MAX_BYTES):
        raise AttachmentError("LOCAL_SNAPSHOT_INVALID", "本地项目仅支持独立任务和一个有效快照附件")


def _plain(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not getattr(info, "st_reparse_tag", 0)


def _read(path, info, limit, directory=None):
    if not _plain(info) or info.st_size > limit:
        raise ValueError("链接、特殊文件或文件超限")
    with os.fdopen(os.open(path, READ_FLAGS, dir_fd=directory), "rb") as f:
        actual = os.fstat(f.fileno())
        if not os.path.samestat(info, actual) or not _plain(actual):
            raise ValueError("文件已被替换")
        data = f.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError("文件在读取时发生变化")
        return data


def restore(workdir: Path):
    """Validate all entries before creating project/; never reuse a prior turn's files."""
    try:
        source = workdir / IN_DIR / INPUT
        parent = source.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode) or getattr(parent, "st_reparse_tag", 0):
            raise ValueError("附件目录不能是链接")
        key, files = parse_snapshot(_read(source, source.lstat(), MAX_BYTES))
        root = workdir / "project"
        root.mkdir(mode=0o700)
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as f:
                f.write(text.encode())
        return key, files, root.lstat()
    except (OSError, ValueError):
        raise AttachmentError("LOCAL_SNAPSHOT_INVALID", "无法还原本地项目，请检查快照格式、文件限制和路径") from None


def _filtered_tree(root, before, parts, parent):
    """List small excluded trees (e.g. build/old). A directory notice covers a large or unreadable tree."""
    if parts[-1].lower() != ".git":
        try:
            with closing(_walk(root, before, parts, parent, excluded=True)) as rows:
                detail = list(islice(rows, TREE_DETAIL_LIMIT + 1))
            if len(detail) <= TREE_DETAIL_LIMIT and sum(len(name.encode()) for name, _, _ in detail) <= 4096:
                yield from detail
                return
        except (OSError, ValueError):
            # This whole subtree is excluded. Keep the warning and deletion guard even if enumeration failed.
            pass
    yield "/".join(parts) + "/", None, 0


def _walk(root, before, parts=(), parent=None, excluded=False):
    """Pin directories on POSIX. Report excluded paths without opening their contents."""
    if not stat.S_ISDIR(before.st_mode) or len(parts) >= 64:
        raise ValueError("项目目录无效或层级过深")
    directory = None
    if os.name == "posix":
        directory = os.open(root, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
    try:
        opened = os.fstat(directory) if directory is not None else os.lstat(root)
        if not os.path.samestat(before, opened) or getattr(opened, "st_reparse_tag", 0):
            raise ValueError("项目目录已被替换")
        with os.scandir(directory if directory is not None else root) as entries:
            for entry in entries:
                _part(entry.name)
                path = (*parts, entry.name)
                name = "/".join(path)
                info = os.lstat(entry.path, dir_fd=directory)
                skip = excluded or _excluded(entry.name)
                if stat.S_ISDIR(info.st_mode) and not getattr(info, "st_reparse_tag", 0):
                    if entry.name.lower() in CACHES:
                        continue
                    if skip and (not excluded or entry.name.lower() == ".git"):
                        yield from _filtered_tree(entry.path, info, path, directory)
                    else:
                        yield from _walk(entry.path, info, path, directory, skip)
                    continue
                if not excluded and not _plain(info):
                    raise ValueError(f"{name} 含链接或特殊文件")
                if skip:
                    yield name, None, 0
                    continue
                try:
                    data = _read(entry.path, info, MAX_FILE, directory)
                    text = data.decode()
                    _text(text)
                except UnicodeError:
                    raise ValueError(f"{name} 不是 UTF-8 文本") from None
                except ValueError as exc:
                    raise ValueError(f"{name} {exc}") from None
                yield name, text, len(data)
    finally:
        if directory is not None:
            os.close(directory)


def changes(workdir: Path, baseline, *, skipped=None) -> bytes:
    """Derive changes against the original upload; never publish an ambiguous move as a deletion."""
    key, original, root = baseline
    try:
        current, size, skipped_bytes = {}, 0, 0
        for name, text, n in _walk(workdir / "project", root):
            if text is None:
                if skipped is None:
                    raise ValueError(f"{name} 被过滤，无法安全回传")
                skipped_bytes += len(name.encode())
                if len(skipped) >= MAX_FILES or skipped_bytes > 65536:
                    raise ValueError("过滤项过多，无法完整列出，已停止回传")
                skipped.append(name)
                continue
            size += n
            current[name] = text
            if len(current) > MAX_FILES or size > MAX_BYTES:
                raise ValueError("项目超过文件数量或大小限制")
        if skipped and original.keys() - current.keys():
            raise ValueError(f"同时存在删除和过滤项（如 {min(skipped)}），请确认是否移动到了被过滤的路径")
        paths = original.keys() | current.keys()
        _validate(paths)
        delta = [{"path": name, "text": current.get(name)} for name in sorted(paths)
                 if original.get(name) != current.get(name)]
        data = json.dumps({"version": 1, "id": key, "changes": delta}, ensure_ascii=False,
                          separators=(",", ":")).encode()
        if len(delta) > MAX_FILES or len(data) > MAX_BYTES:
            raise ValueError("变更包超限")
        return data
    except ValueError as exc:
        raise AttachmentError("LOCAL_CHANGES_INVALID", f"本地变更无法打包，{exc}") from None
    except OSError:
        raise AttachmentError("LOCAL_CHANGES_INVALID", "本地变更无法打包，请检查项目目录及文件读取权限") from None
