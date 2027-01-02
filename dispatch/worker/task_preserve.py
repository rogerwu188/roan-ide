"""Keep only unpublished work from a retired task, independently of whole-workspace snapshots."""
import asyncio
import errno
import hashlib
import json
import lzma
import os
import re
import shutil
import stat
import time
import uuid
import zipfile
import zlib
from pathlib import Path

import httpx

from common import cleanup_text
from worker import artifacts, attachments, clean_policy, cleanup, cleanup_audit, cloud_rescue, cloud_space as cloud
from worker import dedicated_guard, evict, kept_outputs, pace, prep, rescue_bundle, retired_repo, salvage
from worker import occupancy, storage, storage_gate, task_inventory
from worker.clean_policy import Keep

TRANSCRIPTS = {"sessions", ".session", "conversation.jsonl", "session.jsonl"}
RECORD = "record.json"
LOOSE_LIMIT = 200
LOOSE_VERSION = 2
REASONS = {"no_remote": "尚未查到可信远端", "push_failed": "救援分支推送或回读失败",
           "unverifiable": "不能核实提交内容", "protected": "疑似密钥已在本机隔离"}


def business_data(rel):
    if rel.parts[0] in TRANSCRIPTS or rel.parts[0] == attachments.IN_DIR or artifacts.process(rel):
        return False
    return artifacts.payload(rel)


def loose_file(rel):
    return (rel.parts[0] not in {"repo", attachments.IN_DIR, attachments.OUT_DIR, cleanup.RESUME_FILE}
            and rel.parts[0] not in TRANSCRIPTS and not artifacts.process(rel))


def has_business_data(path, *, snapshot=False):
    """Legacy salvage excludes Git-ignored files. Only the primary plan can hand them off."""
    for parent, dirs, files in pace.walk(path, onerror=cloud._fail_walk):
        folder = Path(parent).relative_to(path)
        if ".git" in dirs and not (Path(parent) / ".git").is_symlink():
            try:
                ignored = salvage.run(Path(parent), "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
            except salvage.GitError:
                return True
            if any(business_data(folder / n) or cloud_rescue.source_path(Path(n))
                   for n in ignored.split("\0") if n):
                return True
            # The existing Git rescue covers tracked and non-ignored work in this checkout.
            dirs.clear()
            continue
        dirs[:] = [n for n in dirs if n != ".git" and n.casefold() not in artifacts.REBUILDABLE
                   and not (not folder.parts and n in TRANSCRIPTS | {attachments.IN_DIR, attachments.OUT_DIR})]
        if not snapshot or folder.parts[:1] == ("repo",):
            for name in files:
                rel = folder / name
                if rel.parts[0] != cleanup.RESUME_FILE and business_data(rel):
                    return True
                if (cleanup.TASK.fullmatch(path.name) and loose_file(rel)
                        and (rel.as_posix() not in cleanup.PROTECT_FLAGS or (path / rel).lstat().st_size)):
                    return True
    return False


def guard_legacy(path):
    if cleanup.TASK.fullmatch(path.name) and has_business_data(path):
        raise Keep("outputs_not_uploaded", "仓库忽略文件或散落成果尚未核实，需逐项补传")


def orphan():
    # Only an explicit unknown answer. A missing answer or a failed request is never permission.
    return dict(status="unknown", orphan=True, session_busy=False)


def managed(root, path):
    if not cleanup.TASK.fullmatch(path.name) or not cleanup.inside(root, path):
        return False
    parts = path.relative_to(root).parts
    return len(parts) == 1 or len(parts) == 3 and parts[0] == "projects"


def live(worker, tid):
    running = getattr(worker, "running", None) or {}
    return tid in running and not getattr(running[tid], "done", lambda: False)()


def reserved(worker, name):
    """A stale directory label alone cannot reserve a terminal task. Keep real handover leases."""
    tid = cleanup.task_id_of(name)
    control = getattr(worker, "control", None)
    if live(worker, tid) or live(worker, name) or tid in getattr(control, "peer_ids", ()):
        return True
    if name in getattr(control, "peer_dirs", ()) or any(
            name in names for names in getattr(control, "reservations", {}).values()):
        return True
    return name in getattr(worker, "busy_dirs", ()) and (not cleanup.TASK.fullmatch(name) or not hasattr(worker, "running"))


def guard(worker, policy, path, job, facts, *, initial=False):
    if policy.dry_run:
        raise Keep("unsafe_path")
    with pace.step("occupancy"):
        return inspect_guard(worker, policy, path, job, facts, initial=initial)


def inspect_guard(worker, policy, path, job, facts, *, initial):
    """A VM-only hold is conditional until check_writes sees this pass's full inventory."""
    if policy.work != worker.work_root or not managed(policy.work, path) or not path.is_dir() or path.is_mount():
        raise Keep("unsafe_path")
    tid = cleanup.task_id_of(path.name)
    idle = getattr(policy, "idle_labels", set())
    if (path.name in worker.busy_dirs and path.name not in idle or reserved(worker, path.name)
            or tid in worker.busy_dirs and tid not in idle):
        raise Keep("running")
    policy.check(path, idle=idle)
    if job and job.get("workdir") != str(path):
        raise Keep("unsafe_path")
    if tid in getattr(worker, "_cloud_preparing", {}):
        raise Keep("running")
    if clean_policy.snapshot_pending(policy.work, path):
        raise clean_policy.snapshot_keep(policy, path)
    for state in [job or dict(dir=path.name, native_ids=[]), *(job or {}).get("history", ()),
                  dict(dir=tid, native_ids=[])]:
        if cloud._preparing(worker, state) or cloud._busy(worker, state, idle=idle):
            raise Keep("running")
    programs = set()
    if not clean_policy.opened(path, strict=True, initial=initial, programs=programs,
                               state_dir=cleanup.task_state_dir(worker, policy)):
        return None
    if not programs:
        raise Keep("running")
    if not facts or facts.get("orphan") or facts.get("status") not in cleanup.TERMINAL:
        raise Keep("unknown_task")
    ordinary = programs - occupancy.MAC_VM_SHARES
    age = facts.get("finished_age_s")
    if not ordinary and type(age) is int and age > clean_policy.DAY and facts.get("session_busy") is False:
        return min(programs)
    keep_open(policy, path, min(ordinary or programs))


def keep_open(policy, path, command):
    program = occupancy.display_program(command)
    if not cleanup_text.valid_program(program):
        raise Keep("directory_open", cleanup_text.KEPT["directory_open"])
    policy.open_programs[path] = program
    detail = cleanup_text.open_by(program)
    policy.log(f"cleanup: {path.name} {detail}")
    raise Keep("directory_open", detail)


def check_writes(policy, path, vm, tree):
    if vm and tree.newest_file_ns >= time.time_ns() - clean_policy.DAY * 10**9:
        keep_open(policy, path, vm)


def private(base, *parts):
    for name in parts:
        if name in ("", ".", "..") or Path(name).name != name:
            raise Keep("unsafe_path")
        child = base / name
        child.mkdir(mode=0o700, exist_ok=True)
        if not kept_outputs._private(base, child):
            raise Keep("unsafe_path")
        base = child
    return base


def move(file, base, rel):
    """Only move regular files to new private names. Never follow a link in either tree."""
    parent = private(base, *rel.parts[:-1])
    dest = parent / rel.name
    if not stat.S_ISREG(file.lstat().st_mode) or file.resolve() != file or os.path.lexists(dest):
        raise Keep("unsafe_path")
    try:
        os.rename(file, dest)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        # A different volume cannot take ownership with a rename. Never leave a partial
        # copy in the retry packet where it might be mistaken for a complete delivery.
        with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW), "rb") as src:
            try:
                attachments._room(parent, os.fstat(src.fileno()).st_size)
            except attachments.AttachmentError as exc:
                raise Keep("cloud_full") from exc
            with dest.open("xb") as out:
                try:
                    shutil.copyfileobj(src, out)
                    out.flush()
                    os.fsync(out.fileno())
                    if cloud._sha256_file(file) != cloud._sha256_file(dest):
                        raise Keep("dirty")
                    file.unlink()
                except BaseException:
                    dest.unlink(missing_ok=True)
                    raise


def loose_description(count, size):
    return f"仓库外散落代码或数据 {count} 个（{size} 字节）"


def previous_dir(name):
    return name == "previous-outputs" or name.startswith("previous-outputs-")


def stream_hash(stream):
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(attachments.MB), b""):
        pace.tick()
        digest.update(block)
    return digest.hexdigest()


def zip_hashes(file, digest):
    """Prove members from the very bytes acknowledged by the server. Never extract paths."""
    try:
        with retired_repo.regular(file) as source:
            if not zipfile.is_zipfile(source):
                return set()
            source.seek(0)
            if stream_hash(source) != digest:
                raise Keep("dirty")
            with zipfile.ZipFile(source) as archive:
                members = archive.infolist()
                if (len(members) > attachments.MAX_MEMBERS
                        or sum(m.file_size for m in members) > prep.MAX_UNPACK_BYTES):
                    return set()
                hashes = set()
                for member in members:
                    if not member.is_dir():
                        with archive.open(member) as data:
                            hashes.add(stream_hash(data))
                return hashes
    except (OSError, EOFError, RuntimeError, ValueError, zipfile.BadZipFile, zlib.error, lzma.LZMAError):
        # A corrupt last entry invalidates the whole proof, including readable entries.
        return set()


def previous_matches(files, facts, archives=None):
    """Only live files can vouch for a ZIP. Historical receipts may include deleted objects."""
    if not files:
        return set()
    receipts = facts.get("ready_hashes") or {}
    previous = set(facts.get("previous_hashes") or ())
    ready = previous | {sha for values in receipts.values() for sha in values}
    members, matched = set(), set()
    for file, digest in files.items():
        if digest in ready:
            matched.add(file)
            members.update(zip_hashes(file, digest))
    if archives:
        # Old packets placed packages alongside formal files. Only recognize
        # a flattened ZIP if it actually accounts for files in this directory.
        contents = set(files.values())
        for file, digest in archives.items():
            if digest not in ready:
                continue
            hashes = zip_hashes(file, digest)
            if not hashes.isdisjoint(contents):
                members.update(hashes)
                if (digest in receipts.get(file.name, ())
                        or facts.get("outputs") != "pending" and digest in previous):
                    matched.add(file)
    matched.update(file for file, digest in files.items() if digest in members)
    return matched


def published_blobs(policy, repo, facts):
    """Only local trees at commits independently advertised by the task's remote."""
    from worker import prep
    slug = facts.get("repo")
    if not slug or policy.dry_run or prep.is_local_path(slug):
        return set()
    blobs = set()
    try:
        tips = cleanup.remote_heads(policy, slug)
        for oid in {salvage.head(repo), facts.get("receipt")} & tips:
            if not re.fullmatch("[0-9a-f]{40}", oid or ""):
                continue
            for entry in salvage.run(repo, "ls-tree", "-rz", oid).split("\0"):
                if entry.startswith(("100644 blob ", "100755 blob ")):
                    blobs.add(entry[12:52])
    except (Keep, salvage.GitError, OSError, UnicodeError):
        pass  # Absent proof means normal preservation, never permission to discard.
    return blobs


@cloud.secret_scope()
def classify(path, facts, job, tree, status, blobs=()):
    """Use a per-task receipt set. One scan computes the hash and checks for credentials."""
    secrets, outputs, sessions = {}, {}, {}
    receipts = facts.get("ready_hashes", facts.get("uploaded_hashes")) or {}
    covered = {sha for values in receipts.values() for sha in values}
    trees = {digest for sha, digest in (facts.get("folder_hashes") or {}).items() if sha in covered}
    container = "business-data"
    out = path / attachments.OUT_DIR
    if out.is_dir() and not out.is_symlink():
        while os.path.lexists(out / container) or os.path.lexists(out / (container + ".zip")):
            container += "-data"
    withheld = set((job or {}).get("stay") or ())
    protected_values = tuple(s for s in cloud.own_secrets() if s)
    candidates, digests, previous = {}, {}, {}
    loose_files = set()
    venvs = {Path(n).parent for n in tree.files if n.endswith("/pyvenv.cfg")}
    venvs.update(Path("repo", n).parent for n in tree.repo_files if n.endswith("/pyvenv.cfg"))
    if "pyvenv.cfg" in tree.repo_files:
        venvs.add(Path("repo"))
    if "pyvenv.cfg" in tree.files:
        venvs.add(Path("."))
    taken = {container, container + ".zip"}
    if out.is_dir() and not out.is_symlink():
        taken.update(os.listdir(out))
    for name in sorted(tree.files, key=lambda n: (not n.startswith("outputs/"), n)) + [
            "repo/" + n for n in sorted(tree.repo_files)]:
        rel = Path(name)
        top = rel.parts[0]
        file = path / rel
        if (str(file) in withheld or cloud._sensitive(name, file)
                or any(dedicated_guard.KEY.search(part) for part in rel.parts)
                or any(value in name for value in protected_values)):
            secrets[file] = rel
            continue
        if venvs and any(parent.name.casefold() in {"bin", "scripts", "lib", "lib64", "include", "share"}
                         and parent.parent in venvs for parent in rel.parents):
            if top == "repo" and status.get(name[5:]) in ("??", "!!"):
                status.pop(name[5:])
            continue
        if (top in (attachments.IN_DIR, cleanup.RESUME_FILE) or artifacts.process(rel)
                or name in cleanup.PROTECT_FLAGS and not file.lstat().st_size):
            continue
        output = top == attachments.OUT_DIR and len(rel.parts) > 1
        source = top == "repo" and cloud_rescue.source_path(Path(*rel.parts[1:]))
        data = artifacts.payload(rel) and (not source or name[5:] not in status or rel.suffix.lower() == ".sql"
                                          or artifacts.RELEASE.intersection(p.casefold() for p in rel.parts[:-1]))
        # Files outside the managed checkout and outputs have no implicit Git or folder proof.
        # Include extensionless scripts and custom data formats. Inputs and scratch were excluded above.
        loose = loose_file(rel)
        if loose:
            data = True
        # A non-UTF8 source or a large script cannot be represented by text-only Git rescue.
        if source and not data and not cloud_rescue.working_text(file):
            data = True
        if not (output or data or top in TRANSCRIPTS or source or
                (top == "repo" and not cloud_rescue.disposable_dir(rel.parent)
                 and file.lstat().st_size <= cloud_rescue.TEXT_LIMIT)):
            continue
        blob = None
        # A Git copy can cover loose files, but cannot satisfy an attachment receipt.
        if blobs and not output and (data or source and name[5:] not in status):
            header = f"blob {file.lstat().st_size}\0".encode()
            blob = hashlib.sha1(header, usedforsecurity=False)
        digest = cloud._inspect_file(file, blob) if blob is not None else cloud._inspect_file(file)
        if not digest:
            secrets[file] = rel
        elif blob is not None and blob.hexdigest() in blobs:
            continue
        elif top in TRANSCRIPTS:
            sessions[file] = rel
        elif output or data:
            if loose:
                loose_files.add(file)
                if len(rel.parts) > 1 and previous_dir(top):
                    previous[file] = digest
            if output:
                target = Path(*rel.parts[1:])
                digests[target.as_posix()] = digest
            else:
                target = Path(container) / rel
            candidates[file] = target, digest, output
        elif source:
            status.setdefault(name[5:], "??")
    for file in previous_matches(previous, facts):
        del candidates[file]
        loose_files.remove(file)
    tree.loose_count = len(loose_files)
    tree.loose_bytes = sum(file.lstat().st_size for file in loose_files)
    delivered = set()
    if trees and digests:
        delivered = {n for n, row in attachments.output_baseline(path, digests=digests).items()
                     if row[0] is None and row[3] in trees}
    # Explicit outputs come first. Only their own receipt covers them. For
    # incidental copies we need one copy of the bytes, regardless of name.
    tree.upload_hashes = []
    for file, (target, digest, output) in candidates.items():
        if output:
            if target.parts[0] in delivered and tree.skipped.isdisjoint(file.parents):
                covered.add(digest)
                continue
            if digest in receipts.get(target.as_posix(), ()):
                continue
        elif digest in covered:
            continue
        covered.add(digest)
        tree.upload_hashes.append(digest)
        outputs[file] = target
    # The existing recovery stream sends a folder as one ZIP with a tree receipt.
    # Count after deduplication and include even loose packages and large files.
    pack_loose = len(loose_files.intersection(outputs)) > LOOSE_LIMIT
    for file, target in outputs.items():
        if target.parts[0] != container or pack_loose and file in loose_files:
            continue
        if file.suffix.casefold() in artifacts.PACKAGES or file.lstat().st_size >= 64 << 20:
            # Send individual releases verbatim, with their own SHA and size.
            outputs[file] = Path(attachments.safe_local_name(file.name, taken))
    return secrets, outputs, sessions


class Plan:
    """Before handoff all staging files are disposable duplicates. Afterwards only receipts can remove them."""
    def __init__(self, worker, policy, path, facts, job):
        self.worker, self.policy, self.path, self.facts, self.job = worker, policy, path, facts, job
        self.latest_facts = facts
        self.token = uuid.uuid4().hex
        self.slots = {}
        self.handoff = False
        project = path.parent.name if path.parent.parent == policy.work / "projects" else None
        self.data = dict(source=str(path), repo=facts.get("repo"), project=(job or {}).get("project", project))
        self.code = self.tip = self.tree = None
        self.sent, self.isolated = {}, False
        self.clean_proof = None
        self.worktrees, self.outside = [], []
        self.published = False
        # Current sweep workers have a verified rescue sender. Older archive
        # clients without a live output ledger can still use the legacy handoff.
        due = cleanup.expire_due(facts)
        self.verify = due and not policy.dry_run and bool(
            policy.send_bundle or getattr(policy, "verify_rescue", False) or "ready_hashes" in facts)
        # Below the target a finished task need not wait for its third day. The server takes and reads back its
        # code the same way, so what the ordinary route cannot represent goes through the isolated one as well.
        self.early = (not due and not policy.dry_run and bool(policy.postpone) and "ready_hashes" in facts
                      and not facts.get("orphan"))

    def slot(self, kind):
        if kind not in self.slots:
            self.slots[kind] = private(cloud.state_dir(self.worker), kind, self.token, self.path.name)
        return self.slots[kind]

    def proof_key(self, vm=None):
        from worker import cloud_cleanup
        self.tree = task_inventory.Inventory(self.path)
        check_writes(self.policy, self.path, vm, self.tree)
        self.before = self.tree.digest
        self.policy.sizes.record(self.path, self.tree.total)
        self.worktrees = retired_repo.outside(self)
        self.outside = self.outside_state()
        return self.key(self.facts)

    def outside_state(self):
        """Commits and index of worktrees whose repository is outside the work root: no inventory of ours sees them."""
        return [away.state() for away in self.worktrees]

    def key(self, facts):
        from worker import cloud_cleanup
        return ["payload-v7", cleanup.expire_due(facts), self.before,
                (self.job or {}).get("token"), (self.job or {}).get("stay"),
                *(facts.get(k) for k in cloud_cleanup.PROOF_FIELDS), *([self.outside] if self.outside else ())]

    def fingerprint(self, sent):
        """The same task as when it was checked. What that check itself uploaded is no change."""
        facts = self.facts
        if sent:
            facts = dict(facts, outputs="none" if facts.get("outputs") == "uploaded" else facts.get("outputs"),
                         **{k: {n: v for n, v in (facts.get(k) or {}).items() if n not in sent}
                            for k in ("ready_hashes", "uploaded_hashes")})
        data = [self.key(facts), str(self.path), facts.get("status"), facts.get("session_latest"),
                (getattr(self.worker, "code", None) or {}).get("sha"), sent]
        return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()

    def reuse_clean(self):
        """Skip Git only for the same complete inventory, worker, publication and task generation. Saved parts also
        have to be on the server still, byte for byte."""
        try:
            base = cloud.state_dir(self.worker, readonly=True)
            directory = base / "clean-checkouts"
            if not kept_outputs._private(base, directory):
                return False
            file = directory / self.path.name
            with retired_repo.regular(file) as source:
                row = json.loads(source.read(1 << 20))
            sent = row.get("sent") or {}
            ready = self.facts.get("ready_hashes") or {}
            if (not isinstance(sent, dict) or sent and row.get("isolated") is not True
                    or any(sha not in ready.get(name, ()) for name, sha in sent.items())):
                return False
            if (row.get("fingerprint") == self.fingerprint(sent)
                    and (row.get("isolated") is True or re.fullmatch("[0-9a-f]{40}", row.get("tip") or ""))):
                self.tip = row.get("tip")
                self.isolated = row.get("isolated") is True
                self.secrets, self.outputs, self.sessions = {}, {}, {}
                self.clean_proof, self.sent = file, sent
                if sent:
                    self.receipts = private(cloud.state_dir(self.worker), "verified-parts") / (self.path.name + ".json")
                return True
        except (Keep, OSError, ValueError, TypeError, AttributeError):
            pass
        return False

    def remember_clean(self):
        if self.code or self.slots or self.outputs or self.sessions or self.secrets:
            return
        if not (self.isolated if self.sent else self.published):
            return
        try:
            directory = private(cloud.state_dir(self.worker), "clean-checkouts")
            self.clean_proof = directory / self.path.name
            storage._save(self.clean_proof, dict(
                fingerprint=self.fingerprint(self.sent), tip=self.tip, isolated=self.isolated, sent=self.sent))
        except (Keep, OSError):
            pass  # a full state volume only disables the optimisation

    def prepare(self):
        path = self.path
        vm = guard(self.worker, self.policy, path, self.job, self.facts, initial=True)
        # A hold found while there was room may be solved below the target.
        key = [*self.proof_key(vm), self.early]
        cacheable = not any((path / name).is_symlink() for name in ("repo", "repo/.git", "outputs"))
        if cacheable and self.verify and self.reuse_clean():
            return
        if cacheable and (row := self.policy.memory.known("cloud", path, key)):
            self.policy.remembered.add(path)
            raise Keep(row["reason"], row.get("detail"))
        pace.checkpoint(path.name)
        seen = self.policy.memory.look(path, key) if cacheable else {}
        try:
            try:
                self.collect()
                self.check_rescue_size()
            except (Keep, salvage.GitError, OSError) as exc:
                rescue = (isinstance(exc, (task_inventory.NeedsRescue, salvage.GitError))
                          or isinstance(exc, Keep) and exc.code in ("git_error", "dirty")
                          # Conflicts, grafts, worktrees: retired_repo decides per repository what a raw copy keeps.
                          or (self.verify or self.early) and isinstance(exc, Keep) and exc.code == "unsafe_repo"
                          or self.verify and (isinstance(exc, Keep) and exc.code == "salvage_deferred"
                                              or isinstance(exc, OSError) and clean_policy.disk_full(exc)))
                from worker import cloud_cleanup
                nested = self.early and cloud_cleanup.continuable(self.facts)
                if (not (cleanup.expire_due(self.facts) or self.early) or not rescue
                        or nested and not isinstance(exc, task_inventory.NeedsRescue)):
                    raise
                # A failed Git status may already have subtracted tracked files.
                self.discard()
                self.slots.clear()
                self.code = self.tip = None
                self.tree = task_inventory.Inventory(path)
                if self.tree.digest != self.before:
                    raise Keep("dirty")
                try:
                    if nested:
                        # The session and the main checkout's starting point still serve a continuation.
                        retired_repo.save_nested(self)
                        self.collect()
                    else:
                        retired_repo.save(self)
                    self.check_rescue_size()
                except (OSError, ValueError, salvage.GitError):
                    raise Keep("rescue_pack") from None
            if cacheable and self.verify:
                self.remember_clean()
        except (Keep, salvage.GitError) as exc:
            code = getattr(exc, "code", "git_error")
            if code in {"unsafe_repo", "git_error", "protected"}:
                detail = exc.detail if isinstance(exc, Keep) and exc.code == "unsafe_repo" else ""
                self.policy.memory.add("cloud", path, key, seen, code, detail or "")
            raise

    @cloud.secret_scope()
    def inspect(self, quarantine):
        """Discover payloads. Only a real handoff may materialize an index-only secret."""
        path = self.path
        tree = self.tree or task_inventory.Inventory(path, preview=self.policy.dry_run)
        if tree.problem:
            task_inventory.unsafe(tree.problem)
        repo = path / "repo"
        status, linked = {}, set()
        checkout = not repo.is_symlink() and os.path.lexists(repo / ".git")
        if checkout:
            task_inventory.check_repo(repo, retiring=cleanup.expire_due(self.facts))
            linked = task_inventory.linked_checkouts(path, tree)
        for other in tree.other:
            rel = other.relative_to(path)
            if (other not in linked and rel.parts[:1] != (attachments.IN_DIR,)
                    and not artifacts.REBUILDABLE.intersection(p.casefold() for p in rel.parts)):
                if (other / ".git").is_file():
                    task_inventory.unsafe("工作树引用其他仓库，保留目录")
                raise task_inventory.NeedsRescue("正在逐个保存代码仓库，核对后清理")
        if checkout:
            slug = self.data["repo"]
            if cleanup.expire_due(self.facts) and (not slug or prep.is_local_path(slug)):
                raise task_inventory.NeedsRescue("正在保存本地仓库，核对后清理")
            status = task_inventory.tracked(repo, tree.repo_files)
            if self.verify and not linked and (status or any(
                    not artifacts.process(Path(name)) for name in tree.repo_files)):
                raise task_inventory.NeedsRescue("正在保存本地改动，核对后清理")
        blobs = published_blobs(self.policy, repo, self.facts) if checkout and (tree.files or tree.repo_files) else set()
        self.secrets, self.outputs, self.sessions = classify(path, self.facts, self.job, tree, status, blobs)
        if tree.loose_count:
            self.data.update(loose=loose_description(tree.loose_count, tree.loose_bytes), version=LOOSE_VERSION)
        if checkout:
            changes = cloud_rescue.changes(repo, self.secrets, quarantine, status=status)
            # A staged payload can be different from both HEAD and the working copy. Never
            # substitute a receipt for the latter for an index-only version.
            for name, (x, y) in status.items():
                rel = Path(name)
                if (x not in " ?!D" and y != " " and not artifacts.process(rel)
                        and (artifacts.payload(rel) or cloud_rescue.source_path(rel))
                        and (name not in changes or repo / name in self.outputs)
                        and repo / name not in self.secrets):
                    task_inventory.unsafe("暂存区的代码、数据或成果与工作区不同，需分别保存")
            return {n: v for n, v in changes.items() if repo / n not in self.outputs}
        if not repo.is_symlink() and repo.is_dir():
            return {n: (None, True) for n in status if cloud_rescue.working_text(repo / n)} or None
        return None

    def collect(self):
        with pace.step("repo_check"):
            self._collect()

    def _collect(self):
        path = self.path
        repo = path / "repo"
        changes = self.inspect(lambda: self.slot("quarantine"))
        if changes is not None:
            if self.verify and changes:
                raise task_inventory.NeedsRescue("正在保存本地改动，核对后清理")
            if self.verify and (repo / ".git").is_dir():
                from worker import cloud_cleanup
                local, known = cloud_rescue.inspect_history(self.policy, repo, self.data["repo"])
                if not known or cloud_cleanup.missing_commits(repo, known, include_refs=False, local=local):
                    raise task_inventory.NeedsRescue("正在保存未推送的代码，核对后清理")
                self.tip = salvage.head(repo)
                self.published = bool(self.tip) and not self.tree.other
                return
            self.tip, self.code = cloud_rescue.save(
                self.worker, self.policy, path, repo, self.data["repo"], changes, self.secrets,
                lambda secret: self.slot("quarantine" if secret else "recovery"))
        elif ((repo.is_symlink() or not repo.is_dir()) and cleanup.inside(path, path / cleanup.RESUME_FILE)
              and (record := evict.recorded(path))):
            _, tip, slug = record
            if slug and slug == self.data["repo"]:
                try:
                    if tip in cleanup.remote_heads(self.policy, slug):
                        self.tip = tip
                except Keep:
                    pass

    def check_rescue_size(self):
        # Handed-off originals are renames, not reclaimed blocks. Only newly written copies
        # (a retry bundle or an index-only quarantine) need to be offset by actual unlinks.
        if not self.slots:
            return
        budget = self.tree.total
        for file in self.outputs.keys() | self.secrets.keys() | self.sessions.keys():
            info = file.lstat()
            if info.st_nlink == 1:
                budget -= info.st_blocks * 512
        added = sum((Path(parent) / name).lstat().st_blocks * 512 for slot in self.slots.values()
                    for parent, _, files in pace.walk(slot, onerror=cloud._fail_walk) for name in files)
        if added > budget:
            self.policy.note("salvage_deferred", f"{self.path.name}，救援副本 {added} 字节超过可释放的 {budget} 字节，保留原件")
            raise salvage.Deferred("救援副本大于可释放空间")

    def discard(self):
        # A failed unlink of an intact checkout must not accumulate a duplicate bundle
        # on every sweep. Once an original has moved, its retry packet must survive.
        if self.handoff and self.slots and not self.moving and self.path.is_dir():
            try:
                if task_inventory.Inventory(self.path, collect=False).digest == self.before:
                    self.handoff = False
            except (Keep, OSError, pace.TimeUp):
                pass
        if not self.handoff:
            for slot in self.slots.values():
                shutil.rmtree(slot.parent, ignore_errors=True)

    def stage(self):
        code = self.code
        if self.secrets or "quarantine" in self.slots:
            slot = self.slot("quarantine")
            storage._save(slot / RECORD, dict(self.data, paths=list(map(str, self.secrets.values())),
                                              staged=[str(p.relative_to(slot / "index"))
                                                      for p in (slot / "index").rglob("*") if p.is_file()],
                                              code=code if code and code["reason"] == "protected" else None))
            if code and code["reason"] == "protected":
                code = None
        from worker import cloud_cleanup
        ongoing = cloud_cleanup.continuable(self.facts)
        if self.outputs or code:
            slot = self.slot("recovery")
            self.policy.__dict__.setdefault("new_recoveries", set()).add(slot)
            storage._save(slot / RECORD, dict(self.data, code=code, ongoing=ongoing))
        self.data["code"] = code
        if self.sessions or self.tip and ongoing:
            slot = self.slot("sessions")
            storage._save(slot / RECORD, dict(self.data, tip=self.tip, code=None))
        self.handoff = True
        for group, kind, folder in [(self.secrets, "quarantine", "files"), (self.sessions, "sessions", "files"),
                                    (self.outputs, "recovery", "outputs")]:
            for file, relative in group.items():
                move(file, self.slot(kind), Path(folder) / relative)

    def detach(self):
        # Reserve before any rename. Until the upload is acknowledged the payload is
        # still on disk, independently retryable even if this process is interrupted.
        with pace.deleting(self.path):
            self.recheck()
            self.stage()

    def recheck(self):
        vm = guard(self.worker, self.policy, self.path, self.job, self.latest_facts)
        if cloud.load_state(self.worker, self.path.name) != self.job:
            raise Keep("dirty")
        if self.worktrees and self.outside_state() != self.outside:
            raise Keep("dirty")
        if self.handoff:
            self.check_remaining(vm)
            return
        if self.isolated or self.tree.has_git and cleanup.expire_due(self.facts):
            retired_repo.references(self.policy, self.path)
        self.moving = self.outputs.keys() | self.sessions.keys() | self.secrets.keys()
        tree = task_inventory.Inventory(self.path, moving=self.moving or None, collect=False)
        check_writes(self.policy, self.path, vm, tree)
        if self.moving:
            self.remaining = tree.remaining
        if tree.digest != self.before:
            raise Keep("dirty")
        if (self.isolated or self.verify) and self.policy.overdue():
            raise pace.TimeUp

    def check_remaining(self, vm=None):
        if self.moving:
            tree = task_inventory.Inventory(self.path, moving=self.moving, collect=False)
            check_writes(self.policy, self.path, vm, tree)
            if self.remaining != tree.remaining or any(os.path.lexists(file) for file in self.moving):
                raise Keep("dirty")

    def retire(self):
        worker, policy, path, job = self.worker, self.policy, self.path, self.job
        with pace.deleting(path):
            self.recheck()
            if not self.handoff:
                self.stage()
                self.check_remaining()
            reason = ("pending" if self.slots.get("recovery") and self.slots["recovery"].exists()
                      else "isolated" if self.slots.get("quarantine") else "verified")
            if journal := cleanup_audit.ACTIVE.get():
                journal.plans[path] = (reason, self.tree.total)
            with pace.step("removing"):
                evict.release(path)
            for receipt in (self.clean_proof, getattr(self, "receipts", None)):
                if receipt:
                    try:
                        receipt.unlink(missing_ok=True)
                    except OSError:
                        pass  # future generations cannot match these receipts
            if job:
                job["released"] = True
                if not cloud._published(worker, job):
                    pending = any(self.slots[k].exists() for k in ("recovery", "quarantine") if k in self.slots)
                    job.update(ready=False, items=None, blocked="LOCAL_RECOVERY" if pending else "REMOTE_VERIFIED")
                try:
                    cloud.save_state(worker, job)
                except OSError:
                    policy.note("cloud_full", f"{path.name} 已释放，清理记录暂时写不进磁盘")
                cloud._pending(worker, job)


def read_packet(slot):
    if not kept_outputs._private(slot.parent, slot) or not cleanup.TASK.fullmatch(slot.name):
        raise Keep("unsafe_path")
    record = slot / RECORD
    if not stat.S_ISREG(record.lstat().st_mode):
        raise Keep("unsafe_path")
    return json.loads(record.read_bytes())


def packets(worker, kind):
    root = cloud.state_dir(worker)
    base = root / kind
    if not base.exists() or not kept_outputs._private(root, base):
        return
    for folder in sorted(base.iterdir()):
        if re.fullmatch("[0-9a-f]{32}", folder.name) and kept_outputs._private(base, folder):
            for slot in folder.iterdir():
                if cleanup.TASK.fullmatch(slot.name) and kept_outputs._private(folder, slot):
                    yield slot


def old_previous(slot, data):
    """Only the original loose-file handoff. A formal output may itself be named business-data."""
    if not data.get("loose") or "version" in data or "handoff" in data:
        return None
    out = slot / "outputs"
    if not out.exists() or not kept_outputs._private(slot, out):
        return None
    containers = [p for p in out.iterdir() if re.fullmatch("business-data(-data)*", p.name)
                  and kept_outputs._private(out, p) and any(previous_dir(n) for n in os.listdir(p))]
    return containers[0] if len(containers) == 1 else None


@cloud.secret_scope()
def validate_outputs(slot, digests=None):
    out = slot / "outputs"
    if not kept_outputs._private(slot, out):
        raise Keep("unsafe_path")
    for parent, dirs, files in pace.walk(out, onerror=cloud._fail_walk):
        for name in dirs:
            if name in attachments.IGNORED_DIRS or not kept_outputs._private(out, Path(parent, name)):
                raise Keep("unsafe_path")
        for name in files:
            file = Path(parent, name)
            if name == ".git" or name == "pyvenv.cfg" and file.parent != out:
                raise Keep("outputs_repository")
            if not stat.S_ISREG(file.lstat().st_mode) or cloud._sensitive(str(file.relative_to(out)), file):
                raise Keep("protected")
            digest = cloud._inspect_file(file)
            if not digest:
                raise Keep("protected")
            if digests is not None:
                digests[file] = digest
    return cloud._inventory(out, [])


def old_matches(slot, container, facts):
    out = slot / "outputs"
    before = cloud._inventory(out, [])
    digests = {}
    if validate_outputs(slot, digests) != before:
        raise Keep("dirty")
    previous, archives, groups = {}, {}, {}
    for file, digest in digests.items():
        if file.is_relative_to(container):
            rel = file.relative_to(container)
            if len(rel.parts) > 1 and previous_dir(rel.parts[0]):
                previous[file] = digest
                groups.setdefault(container / rel.parts[0], set()).add(file)
        elif file.parent == out and file.suffix.lower() == ".zip":
            archives[file] = digest
    matched = previous_matches(previous, facts, archives)
    # Use a single audited folder removal for a fully covered tree, even
    # when it has tens of thousands of entries.
    for folder, files in groups.items():
        if files <= matched:
            matched.difference_update(files)
            matched.add(folder)
    return before, matched


def prune_previous(slot, before, matched):
    out = slot / "outputs"
    with pace.deleting(slot), pace.steady():
        if before != cloud._inventory(out, []):
            raise Keep("dirty")
        parents = {file.parent for file in matched}
        ancestors = {p for folder in parents for p in folder.parents if p.is_relative_to(out)}
        for file in sorted(matched, key=lambda p: -len(p.parts)):
            remove_confirmed(file)
        for parent in sorted(parents | ancestors, key=lambda p: -len(p.parts)):
            if not any(parent.iterdir()):
                parent.rmdir()


def remove_confirmed(file):
    if file.is_dir():
        with cleanup_audit.removal(file, "uploaded"):
            cleanup._force_rmtree(file)
    else:
        cleanup_audit.unlink(file, "uploaded")


def prune(slot, before, confirmed):
    out = slot / "outputs"
    if before != cloud._inventory(out, []):
        raise Keep("dirty")
    current = attachments.output_baseline(slot, strict=True)
    for name, row in confirmed.items():
        if current.get(name) == row:
            remove_confirmed(out / name)
    if not any(out.iterdir()):
        out.rmdir()


def size(slot):
    return sum((Path(parent) / name).lstat().st_size
               for parent, _, files in os.walk(slot, onerror=cloud._fail_walk)
               for name in files if Path(parent, name) != slot / RECORD)


async def code_file(worker, policy, slot, data):
    """No branch took the code: its bundle goes to the rescue area as a file, once its contents passed the same
    credential check as a push. True after the server read it back, otherwise it stays here."""
    try:
        await pace.run(cloud_rescue.inspect, worker, policy, slot, data)
        reason = await asyncio.wait_for(
            kept_outputs.save_code(worker, slot, data),
            timeout=policy.left(kept_outputs.timeout_for((slot / "code.bundle").lstat().st_size)))
    except pace.TimeUp:
        raise
    except Keep as exc:
        if exc.code == "protected":
            data["code"]["reason"] = "protected"
        return False
    except (salvage.GitError, OSError, ValueError, KeyError, TypeError, asyncio.TimeoutError, httpx.HTTPError,
            attachments.TooLarge, attachments.AttachmentError) as exc:
        policy.log(f"cleanup: {slot.name} 代码文件未存入救援区 {type(exc).__name__}")
        return False
    if reason:
        policy.log(f"cleanup: {slot.name} 代码文件未存入救援区 {reason}")
        return False
    kept_outputs._event(policy, slot, "uploaded", "代码未能推送，已作为文件存入救援区")
    return True


async def send(worker, policy, slot, data, facts, *, first=False):
    reasons = []
    problem = None
    confirmed = {}
    if data.get("code"):
        if not first:
            try:
                await pace.run(cloud_rescue.retry, worker, policy, slot, data, facts.get("repo"))
            except (Keep, salvage.GitError, OSError) as exc:
                data["code"]["reason"] = getattr(exc, "code", "push_failed")
                saved = "uploaded" if await code_file(worker, policy, slot, data) else None
            else:
                saved = "published"
            if saved:
                if saved == "published" and data.get("ongoing") and data["code"].get("tip"):
                    root = private(cloud.state_dir(worker), "sessions", slot.parent.name, slot.name)
                    await cloud._upload_write(storage._save, root / RECORD,
                                              dict(data, code=None, tip=data["code"]["tip"]))
                data["code"] = None
                await cloud._upload_write(storage._save, slot / RECORD, data)
                cleanup_audit.unlink(slot / "code.bundle", saved)
        if data["code"]:
            reasons.append(REASONS.get(data["code"]["reason"], "救援推送失败"))
    if os.path.lexists(slot / "outputs"):
        try:
            before = await pace.run(validate_outputs, slot)
            try:
                # Leave time for the final lease and occupancy check after a
                # slow upload. This payload already has a private retry record.
                budget = policy.left(kept_outputs.timeout_for(await pace.run(size, slot)))
                problem = await asyncio.wait_for(kept_outputs.upload(worker, slot, data, confirmed=confirmed),
                                                 timeout=max(1, budget - 5) if first else budget)
            except pace.TimeUp:
                if not first:
                    raise
                policy.timed_out = True
                problem = "本轮补传时间用完"
            except asyncio.TimeoutError:
                problem = "补传超时"
            except httpx.TransportError:
                problem = "网关或网络错误"
            except Exception:
                problem = "附件上传失败"
            if confirmed:
                await cloud._upload_write(prune, slot, before, confirmed)
            if (slot / "outputs").exists():
                reasons.append(problem or "仍有附件未确认")
        except (OSError, Keep, attachments.TooLarge, attachments.AttachmentError):
            reasons.append("产出安全复查未通过")
    if reasons:
        reason = (data["loose"] + "，" if data.get("loose") else "") + "、".join(reasons)
        # A durable outstanding item for the scheduler, including background
        # failures outside a manual cleanup round. Never persist server body text.
        record = await pace.run(read_packet, slot)
        if record.get("code") and data.get("code"):
            record["code"] = data["code"]       # what this round found out about it
        updated = kept_outputs.backoff(record, reason, problem or reason)
        try:
            await cloud._upload_write(storage._save, slot / RECORD, updated)
        except OSError as exc:
            if not clean_policy.disk_full(exc) or not first or not os.path.lexists(data["source"]):
                raise
            data["notice"] = updated
        detail = f"仅暂存 {await pace.run(size, slot)} 字节，{reason}，" + (
            "已停止重试，文件保留在本机" if updated.get("final") else "将自动重试")
        kept_outputs._event(policy, slot, "pending", detail)
        policy.note("recovery_pending", f"{slot.name}: {detail}")
        return False
    (slot / RECORD).unlink()
    slot.rmdir()
    # Attachment snapshots use a sibling .ar-meta directory, private to this UUID.
    for directory in (slot.parent / ".ar-meta/snapshots", slot.parent / ".ar-meta", slot.parent):
        try:
            if cleanup.inside(slot.parent.parent, directory):
                directory.rmdir()
        except OSError:
            pass
    if problem:
        kept_outputs._event(policy, slot, "pending", "本机可补传的文件均已确认，仍缺少其他文件的回执")
        return False
    kept_outputs._event(policy, slot, "uploaded", "远端已确认，暂存文件已删除")
    return True


async def retry(worker, policy):
    from worker import cloud_cleanup
    if policy.dry_run:
        return
    try:
        pending = await pace.run(lambda: list(packets(worker, "recovery")))
    except OSError as exc:
        policy.note("cloud_full" if clean_policy.disk_full(exc) else "unverifiable", "暂存区无法读取，下轮重试")
        return
    for slot in pending:
        if hasattr(policy, "retry_slots") and slot not in policy.retry_slots:
            continue
        if getattr(worker, "stopping", False):
            break
        name = slot.name
        if (policy.overdue() or name in worker.cleaning or name in worker.busy_dirs
                or slot in getattr(policy, "new_recoveries", ()) or name in getattr(worker, "running", {})
                or cloud._preparing(worker, dict(dir=name, native_ids=[]))):
            continue
        worker.cleaning[name] = asyncio.Event()
        try:
            data = await pace.run(read_packet, slot)
            previous = await pace.run(old_previous, slot, data)
            if not previous and kept_outputs.waiting(data, storage_gate.of(worker)):
                continue
            source = Path(data["source"])
            if data.get("handoff"):
                # A copy of its own, made when the task ended. The directory may be a session's and in use again;
                # the server checks this lease and that the task is over.
                if ".." in source.parts or not source.is_relative_to(policy.work):
                    raise Keep("unsafe_path")
                await send(worker, policy, slot, data, {})
                continue
            if source.name != name or not managed(policy.work, source):
                raise Keep("unsafe_path")
            try:
                facts = await cloud_cleanup.status(worker, policy, source)
            except pace.TimeUp:
                raise
            except Exception:
                facts = None
            if not cloud_cleanup.hold_reason(facts):
                if previous:
                    before, matched = await pace.run(old_matches, slot, previous, facts)
                    if matched:
                        fresh = await cloud_cleanup.status(worker, policy, source)
                        if cloud_cleanup.hold_reason(fresh) or not proof_matches(facts, fresh, {}):
                            raise Keep("unverifiable")
                        await cloud._upload_write(prune_previous, slot, before, matched)
                    data["version"] = LOOSE_VERSION
                    data.pop("final", None)
                    data.pop("next_retry", None)
                    await cloud._upload_write(storage._save, slot / RECORD, data)
                await send(worker, policy, slot, data, facts)
            elif not facts:
                await cloud._upload_write(storage._save, slot / RECORD, kept_outputs.backoff(data, "无法核实任务状态"))
        except pace.TimeUp:
            raise
        except Exception as exc:
            kept_outputs._event(policy, slot, "pending", "本轮无法安全重试 " + type(exc).__name__)
        finally:
            worker.cleaning.pop(name).set()


def release_render_cache(worker, policy, path, job, facts):
    """Only a worker-owned scratch subtree, never a checkout, credential or linked tree."""
    scratch = path / ".ar-render"
    with pace.deleting(path):
        vm = guard(worker, policy, path, job, facts)
        if vm:
            check_writes(policy, path, vm, task_inventory.Inventory(path, collect=False))
        if cloud.load_state(worker, path.name) != job or not cleanup.inside(path, scratch):
            raise Keep("dirty")
        if not scratch.is_dir() or scratch.is_symlink() or policy.protected(scratch):
            return
        tree = task_inventory.Inventory(scratch)
        if tree.other or tree.problem or tree.has_git:
            return
        if any(Path(s).is_relative_to(scratch) for s in (job or {}).get("stay") or ()):
            return
        for name in tree.files | {"repo/" + n for n in tree.repo_files}:
            if (cloud._sensitive(name, scratch / name) or policy.protected(scratch / name)
                    or any(dedicated_guard.KEY.search(p) for p in Path(name).parts)):
                return
        if task_inventory.Inventory(scratch, collect=False).digest != tree.digest:
            raise Keep("dirty")
        with cleanup_audit.removal(scratch, "render", tree.total):
            cleanup._force_rmtree(scratch, interruptible=True)


def proof_matches(before, after, sent):
    from worker import cloud_cleanup
    if "ready_hashes" in after and any(sha not in (after["ready_hashes"] or {}).get(name, ())
                                       for name, sha in sent.items()):
        return False
    for key in (*cloud_cleanup.PROOF_FIELDS, "status", "session_latest"):
        if before.get(key) == after.get(key):
            continue
        if sent and key == "outputs" and before.get(key) == "none" and after.get(key) == "uploaded":
            continue
        if sent and key in ("ready_hashes", "uploaded_hashes"):
            old, new = before.get(key) or {}, after.get(key) or {}
            if all(old.get(k) == new.get(k) for k in (old.keys() | new.keys()) - sent.keys()):
                continue
        return False
    return True


async def run(worker, policy, path, facts):
    from worker import cloud_cleanup
    name = path.name
    upload, lock = cloud._lock(worker, ("upload", name)), cloud._lock(worker, name)
    if upload.locked() or lock.locked():
        raise Keep("running")
    worker.cleaning[name] = asyncio.Event()
    try:
        async with upload, lock:
            job = await pace.run(cloud.load_state, worker, name)
            if cloud_cleanup.blocked(job) == cloud_cleanup.EMPTY:
                policy.note("cloud_empty", f"{name}: 归档对象为空，逐项核对代码和产出")
            if policy.postpone and os.path.lexists(path / ".ar-render"):
                # Obtain a fresh lease before freeing scratch, just as for the final release.
                fresh = await cloud_cleanup.status(worker, policy, path)
                if reason := cloud_cleanup.hold_reason(fresh):
                    raise Keep(reason)
                if any(facts.get(k) != fresh.get(k) for k in (*cloud_cleanup.PROOF_FIELDS, "status", "session_latest")):
                    raise Keep("unverifiable")
                await cloud._upload_write(release_render_cache, worker, policy, path, job, fresh)
            plan = Plan(worker, policy, path, facts, job)
            plan.sender = policy.send_bundle or rescue_bundle.sender(worker, asyncio.get_running_loop())
            try:
                try:
                    await cloud._upload_write(plan.prepare)
                except (Keep, salvage.GitError) as exc:
                    if plan.tree and getattr(exc, "code", "git_error") in ("unsafe_repo", "git_error"):
                        reason = exc.detail if isinstance(exc, Keep) and exc.detail else "Git 本地对象或索引读取失败"
                        detail = f"{policy.rel(path)}，{plan.tree.total} 字节，{reason}"
                        # Ordinary successes can fill the first twenty notes before a large hold is reached.
                        policy.notes.insert(0, dict(code=getattr(exc, "code", "git_error"), detail=detail[:400]))
                        del policy.notes[20:]
                    raise
                if plan.data.get("loose"):
                    policy.note("loose_files", f"{name}: {plan.data['loose']}")
                    policy.log(f"cleanup: {name} {plan.data['loose']}")
                fresh = await cloud_cleanup.status(worker, policy, path)
                if reason := cloud_cleanup.hold_reason(fresh):
                    raise Keep(reason)
                if not proof_matches(facts, fresh, plan.sent):
                    raise Keep("unverifiable")
                plan.latest_facts = fresh
                saved = True
                background = getattr(policy, "background_recovery", False)
                if plan.outputs and not background:
                    await cloud._upload_write(plan.detach)
                    slot = plan.slots["recovery"]
                    kept_outputs._event(policy, slot, "stored", "仅暂存未交付的产出，正在补传")
                    with pace.step("upload"):
                        saved = await send(worker, policy, slot, plan.data, facts, first=True)
                    # This upload can change the output ledger, never the generation or lease.
                    latest = await cloud_cleanup.status(worker, policy, path)
                    if reason := cloud_cleanup.hold_reason(latest):
                        raise Keep(reason)
                    if any(latest.get(k) != fresh.get(k) for k in
                           ("finished_at", "receipt", "repo", "status", "session_latest", "previous_hashes")):
                        raise Keep("unverifiable")
                    plan.latest_facts = latest
                await cloud._upload_write(plan.retire)
                if plan.data.get("notice"):
                    await cloud._upload_write(storage._save, plan.slots["recovery"] / RECORD, plan.data["notice"])
            finally:
                await cloud._upload_write(plan.discard)
            if slot := plan.slots.get("quarantine"):
                detail = f"疑似密钥已在本机隔离 {await pace.run(size, slot)} 字节，不上传"
                policy.note("quarantined", f"{name}: {detail}")
                policy.log(f"cleanup: {name} {detail}")
            if background and "recovery" in plan.slots:
                kept_outputs._event(policy, plan.slots["recovery"], "stored", "已暂存，等待后台上传")
                return
            if not plan.outputs and "recovery" in plan.slots:
                saved = await send(worker, policy, plan.slots["recovery"], plan.data, facts, first=True)
            if not saved or plan.code and plan.code["reason"] == "protected":
                return
            if facts.get("outputs") == "pending" and not plan.outputs:
                kept_outputs._event(policy, path, "pending", "本机没有可补传的文件，交付状态仍待确认")
                return
            detail = "代码和产出已保存，已删除工作目录"
            policy.note("already_pushed", f"{name}: {detail}")
            policy.log(f"cleanup: {name} {detail}")
    finally:
        worker.cleaning.pop(name).set()


def continuation(worker, task, workdir, *, restore=False):
    """The lease selects the predecessor. No branch override for an explicit checkpoint or a new project."""
    parent = task.get("continued_from") or task.get("id")
    if (not parent or not cleanup.TASK.fullmatch(parent) or not managed(worker.work_root, workdir)
            or any(task.get(k) for k in ("session_restore", "branch_repair", "published_checkpoint",
                                         "start_from", "merge_job", "merge_fix", "inbox_read_only"))):
        return None
    try:
        matches = []
        for slot in packets(worker, "sessions"):
            if cleanup.task_id_of(slot.name) != parent:
                continue
            row = read_packet(slot)
            source = Path(row["source"])
            if (source.parent == workdir.parent and source.name == slot.name
                    and row.get("repo") == task.get("repo") and row.get("project") == task.get("project")):
                matches.append((slot, row))
        if len(matches) != 1:
            return None
        slot, row = matches[0]
        tip = row.get("tip")
        if restore:
            files = slot / "files"
            if files.exists() and kept_outputs._private(slot, files):
                for parent_dir, _, names in os.walk(files, onerror=cloud._fail_walk):
                    for name in names:
                        file = Path(parent_dir, name)
                        rel = file.relative_to(files)
                        if (rel.parts[0] not in TRANSCRIPTS or not cleanup.inside(files, file)
                                or not stat.S_ISREG(file.lstat().st_mode)):
                            raise Keep("unsafe_path")
                        dest = private(workdir, *rel.parts[:-1]) / name
                        if not os.path.lexists(dest):
                            with file.open("rb") as src, dest.open("xb") as out:
                                shutil.copyfileobj(src, out)
        if (not task.get("base_ref") and not task.get("resume_commit") and re.fullmatch("[0-9a-f]{40}", tip or "")):
            return tip
    except (Keep, ValueError, KeyError, OSError, TypeError):
        return None


def cloud_retirement_ready(worker):
    """After a full sweep, hold the VM if any task or handoff still needs its disk."""
    from worker import outbox
    root = worker.work_root
    if not cleanup.valid_root(root) or worker.running or worker.cleaning or worker.busy_dirs:
        return False
    if kept_outputs.slots(root) or outbox.pending(worker):
        return False
    with outbox.directory(worker) as queue:
        if os.listdir(queue):
            return False
    for kind in ("recovery", "quarantine"):
        if any(packets(worker, kind)):
            return False
    # Unlike best-effort cleanup.candidates(), fail closed on unreadable projects or
    # symlinks. A task skipped by the cleanup budget must get another turn.
    parents = [root]
    projects = root / "projects"
    if os.path.lexists(projects):
        if not cleanup.inside(root, projects):
            return False
        for project in projects.iterdir():
            if not cleanup.inside(root, project):
                return False
            if project.is_dir():
                parents.append(project)
    return not any(cleanup.TASK.fullmatch(p.name) for parent in parents for p in parent.iterdir())
