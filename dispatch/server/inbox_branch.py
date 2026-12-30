"""Create one commit in a private bare index. No checkout, repository hooks or client-selected URL."""
import os
import re
import subprocess
import tempfile

from common import config, push_policy
from server import dispatch_tools as grants, project_repositories as repos


def destination(s, user, branch):
    grants.verify(s, user)
    project = s.project_open(user["project"])
    repo = s.effective_default_repo(project)
    if (not repo or not grants.valid_branch(branch) or branch not in grants.branches(project)
            or branch in push_policy.protected_branches(repo)):
        grants.reject("INBOX_BRANCH_FORBIDDEN", "请检查项目默认仓库和允许更新的信箱分支。")
    repos.require(s.db, project["name"], repo)
    if repos.SLUG.fullmatch(repo):
        base = config.get("AGENT_RUNTIME_GIT_BASE") or "git@github.com:"
        repo = base + repo.removesuffix(".git") + ".git"
    return repo


def update(s, user, branch, files, message, base_commit):
    if (not files or len(files) > 64 or not message.strip() or len(message) > 1000 or "\0" in message
            or sum(len((text or "").encode()) for text in files.values()) > 1024 * 1024
            or (base_commit is not None and not re.fullmatch("[0-9a-f]{40}", base_commit))):
        grants.reject("BAD_INBOX_UPDATE", "请检查文件、提交说明和基础提交号。", 400)
    for path in files:
        if (len(path) > 512 or re.search(r"[\x00-\x1f\\:]", path)
                or any(part.lower() in ("", ".", "..", ".git") for part in path.split("/"))):
            grants.reject("BAD_INBOX_PATH", "请使用仓库内的相对文件路径。", 400)
    remote = destination(s, user, branch)

    def authorize():
        # Recheck just before each network write. Never hold the DB writer while waiting on git.
        if destination(s, user, branch) != remote:
            grants.reject("INBOX_BRANCH_FORBIDDEN", "项目默认仓库已变更。")

    with tempfile.TemporaryDirectory(prefix="inbox-") as root:
        return publish(root, remote, branch, files, message, base_commit, authorize)


def publish(root, remote, branch, files, message, base, authorize):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k == "GIT_SSH_COMMAND"}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_LITERAL_PATHSPECS="1", GIT_AUTHOR_NAME="ROAN",
               GIT_AUTHOR_EMAIL="inbox@localhost", GIT_COMMITTER_NAME="ROAN", GIT_COMMITTER_EMAIL="inbox@localhost")

    def git(*args, data=b"", check=True):
        cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "push.followTags=false",
               "-c", "push.recurseSubmodules=no", "-c", "remote.origin.mirror=false", *args]
        try:
            p = subprocess.run(cmd, cwd=root, env=env, input=data, capture_output=True, timeout=45)
        except (OSError, subprocess.TimeoutExpired):
            grants.reject("INBOX_GIT_ERROR", "系统无法访问仓库，请检查仓库连接。", 502)
        if p.returncode:
            if not check:
                return None
            grants.reject("INBOX_GIT_ERROR", "系统更新失败，请检查分支是否存在及系统仓库权限。", 502)
        return p.stdout

    def conflict():
        grants.reject("INBOX_CONFLICT", "远端内容有冲突，请基于最新信箱分支重新修改后提交。", 409)

    ref = "refs/heads/" + branch
    git("init", "--bare", "--quiet")
    git("remote", "add", "--no-tags", "origin", remote)
    patch = previous = None
    for retry in range(4):
        git("fetch", "--no-tags", "--filter=blob:none", "--depth=200", "origin", ref)
        head = git("rev-parse", "FETCH_HEAD^{commit}").decode().strip()
        if previous == head:
            grants.reject("INBOX_PUSH_FAILED", "系统推送被拒绝，请检查分支保护和系统推送权限。", 502)
        if patch is None:
            base = base or head
            if git("merge-base", "--is-ancestor", base, head, check=False) is None:
                conflict()
            git("read-tree", base)
            for path, text in files.items():
                entry = git("ls-files", "-s", "-z", "--", path)
                if entry and (entry.count(b"\0") != 1 or entry.split(b"\t", 1)[1][:-1] != path.encode()
                              or not entry.startswith((b"100644 ", b"100755 "))):
                    conflict()
                if text is None:
                    if entry:
                        git("update-index", "-z", "--index-info", data=("0 " + "0"*40 + "\t" + path + "\0").encode())
                else:
                    oid = git("hash-object", "-w", "--stdin", data=text.encode()).decode().strip()
                    mode = entry[:6].decode() if entry else "100644"
                    git("update-index", "--add", "--cacheinfo", mode, oid, path)
            patch = git("diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", base, "--")
            if not patch:
                return {"branch": branch, "commit_sha": head, "changed": False}
        if base != head:
            # Replay just the requested delta, including disjoint edits to a shared file.
            git("read-tree", head)
            if git("apply", "--cached", "--3way", "--binary", "-", data=patch, check=False) is None:
                conflict()
        tree = git("write-tree").decode().strip()
        if tree == git("rev-parse", head + "^{tree}").decode().strip():
            return {"branch": branch, "commit_sha": head, "changed": False}
        commit = git("commit-tree", tree, "-p", head, data=message.encode()).decode().strip()
        authorize()
        if git("push", "--porcelain", "origin", commit + ":" + ref, check=False) is not None:
            return {"branch": branch, "commit_sha": commit, "retries": retry, "changed": True}
        previous = head
    grants.reject("INBOX_PUSH_FAILED", "信箱分支推送失败，已重试 3 次，请核对远端后再试。", 409)
