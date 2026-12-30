"""Classify by purpose, relative to the approved home, temp root or Git checkout."""
import re
import stat

from common import dedicated as words
from common.disk_goal import GB
from worker import artifacts
from worker.dedicated_guard import CACHE, Retain

MEDIA = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".mpg", ".mpeg", ".wav", ".mp3",
         ".flac", ".aac", ".m4a", ".ogg", ".mxf", ".png", ".jpg", ".jpeg", ".webp", ".exr", ".tif", ".tiff"}
DB = {".db", ".sqlite", ".sqlite3", ".sql", ".dump", ".mdb", ".bak"}
DATA_FILES = DB | {".csv", ".tsv", ".json", ".jsonl", ".ndjson", ".xml", ".xlsx", ".xls", ".ods",
                   ".parquet", ".arrow", ".feather", ".h5", ".hdf5", ".npy", ".npz", ".dat", ".sas7bdat",
                   ".dta", ".sav", ".avro", ".orc", ".duckdb", ".db3", ".sqlite2", ".rds", ".bin"}
CODE = {".py", ".pyi", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".m", ".rs", ".go", ".java",
        ".kt", ".swift", ".ts", ".js", ".tsx", ".jsx", ".vue", ".css", ".html", ".sh", ".rb", ".php",
        ".lua", ".scala", ".r", ".ipynb", ".patch", ".diff", ".dart", ".ex", ".exs", ".pl", ".asm",
        ".hs", ".fs", ".mjs", ".cjs", ".scss", ".svelte", ".ps1", ".bash", ".zsh", ".tf", ".zig"}
PROJECT = {".toml", ".yaml", ".yml", ".json", ".xml", ".ini", ".cfg", ".md", ".rst", ".txt", ".lock",
           ".gradle", ".properties", ".proto", ".mod", ".sum", ".cmake"}
PROCESS_DIRS = (
    (CACHE | {"cache", "caches", "缓存"}, words.CACHE),
    ({"node_modules", "deps", "dependencies", "依赖"}, words.DEPS),
    ({"build", "dist", "target", "构建产物"}, words.BUILD),
    ({"tmp", "temp", ".tmp", "临时文件"}, words.TEMP),
    ({"log", "logs", "日志"}, words.LOG),
    ({".ar-render", "frames", "render_frames", "render-frames", "frame_sequence", "渲染帧", "中间帧"}, words.FRAMES),
    ({"intermediate", "intermediates", "scratch", "proxies", "previews", "中间文件", "过程数据"}, words.INTERMEDIATE),
)
OUTPUT = re.compile(r"(?:^|[ ._-])(?:final|finished|delivery|deliverables?|outputs|exports)(?:$|[ ._-])"
                    r"|成品|成片|交付|正式成果|最终版")
BUSINESS = re.compile(r"(?:^|[ ._-])(?:business|prod|production|customers|orders|official|formal|curated)"
                      r"(?:$|[ ._-])|业务|生产库|正式数据")
FRAME = re.compile(r"(?:^|[ ._-])frame[._-]?\d+$|^(?:渲染帧|中间帧)\d*")
IMAGE = {".png", ".jpg", ".jpeg", ".webp", ".exr", ".tif", ".tiff", ".dpx"}
INTERMEDIATE = re.compile(r"(?:^|[ ._-])(?:intermediate|proxy|preview|draft|temp|tmp|scratch)(?:$|[ ._-])"
                          r"|中间文件|中间帧|预览|临时文件")
UNCERTAIN = {words.UNKNOWN, words.AMBIGUOUS}
KEEP_COPY = words.CLOUD | {words.CODE}


def original_source(path):
    """A backup-like name alone never establishes that a disposable copy exists."""
    name = re.sub(r"(?:\.(?:bak|old|orig|copy)|~)$", "", path.name, flags=re.I)
    if name == path.name:
        stem = re.sub(r"(?:[ ._-](?:copy|old|副本)| \(\d+\))$", "", path.stem, flags=re.I)
        name = stem + path.suffix
    if name and name not in (path.name, ".", ".."):
        other = path.with_name(name)
        if other.suffix.casefold() in CODE:
            return other


def purpose(path, base, size, *, git=False):
    parts = tuple(part.casefold() for part in path.relative_to(base).parts)
    dirs, name = parts[:-1], parts[-1]
    ext = path.suffix.casefold()
    if ext in {".tmp", ".temp", ".part", ".crdownload"} or parts[0].startswith("tmp.") or parts[0].endswith(".tmp"):
        return words.TEMP
    if re.search(r"\.log(?:\.\d+)?(?:\.gz)?$", name):
        return words.LOG
    model = ext in {".bin", ".dat"} and (artifacts.DATA_DIRS.intersection(dirs)
                                             or re.search(r"model|weights|checkpoint|模型|权重", name))
    for names, kind in PROCESS_DIRS:
        if names.intersection(dirs):
            if kind == words.BUILD and (model or ext in artifacts.PACKAGES or ext in artifacts.MEDIA or
                                        ext in artifacts.DOCUMENTS or artifacts.DATABASE.search(name)
                                        or ext in artifacts.DATA - {".json", ".xml", ".dat", ".bin"}):
                continue
            return kind
    if artifacts.REBUILDABLE.intersection(dirs):
        return words.CACHE
    if ext in artifacts.PACKAGES or artifacts.RELEASE.intersection(dirs):
        return words.DATA
    if ext in CODE or original_source(path):
        return words.REPO if git else words.CODE
    if INTERMEDIATE.search(name) and ext not in artifacts.DATA | artifacts.DOCUMENTS and not artifacts.DATABASE.search(name):
        return words.INTERMEDIATE
    if ext in MEDIA | IMAGE and FRAME.search(path.stem.casefold()):
        return words.FRAMES
    suffix = ext.removesuffix("-shm").removesuffix("-wal").removesuffix("-journal")
    if (suffix in DATA_FILES and any(BUSINESS.search(part) for part in parts)
            or {"正式数据", "业务数据", "official_data", "formal_data", "business_data"}.intersection(dirs)):
        return words.BUSINESS
    if any(OUTPUT.search(part) for part in parts):
        return words.DATA
    if ext in IMAGE and (re.fullmatch(r"\d{5,}", path.stem)
                         or {"render", "renders"}.intersection(dirs) and re.search(r"\d{3,}$", path.stem)):
        return words.FRAMES
    if git and (not ext or ext in PROJECT or ext == ".sql"):
        return words.REPO
    if model or artifacts.DATABASE.search(name) or ext in artifacts.DATA - {".bin", ".dat"}:
        return words.BUSINESS
    if ext in artifacts.MEDIA | artifacts.DOCUMENTS or artifacts.DATA_DIRS.intersection(dirs):
        return words.DATA
    if size >= GB:
        return words.AMBIGUOUS
    return words.UNKNOWN


def partition(scope, root, entries, repos, ignored):
    """Keep homogeneous trees together. Give mixed trees separate review and backup decisions.

    A checkout owns only its metadata and source files. Every potential cloud upload has its
    own verification and failure decision. Only process files can share a tree row.
    """
    base = scope.home if root.is_relative_to(scope.home) else scope.tmp
    children, kinds, owners, metadata = {}, {}, {}, set()
    repo_set = set(repos)
    for p, info in entries.items():
        children.setdefault(p.parent, []).append(p)
        owners[p] = p if p in repo_set else owners.get(p.parent)
        if p.name == ".git" or p.parent in metadata:
            metadata.add(p)
            continue
        if stat.S_ISDIR(info[2]):
            continue
        if scope.mac and p.suffix.casefold() in DB:
            raise Retain(words.PROTECTED)
        repo = owners[p]
        kinds[p] = purpose(p, repo or base, info[3], git=bool(repo and p not in ignored))
    for p in reversed(entries):
        if p in metadata or p in kinds:
            continue
        distinct = {kinds[c] for c in children.get(p, ()) if c not in metadata}
        if p in repo_set:
            kinds[p] = words.REPO
        elif not distinct:
            empty = purpose(p / "empty", owners[p] or base, 0, git=bool(owners[p]))
            kinds[p] = empty if empty in words.AUTOMATIC else words.REPO if owners[p] else words.UNKNOWN
        elif len(distinct) == 1 and distinct <= words.AUTOMATIC:
            kinds[p] = distinct.pop()
        else:
            kinds[p] = None
    if scope.mac and (repos or kinds[root] != words.CACHE):
        raise Retain(words.PROTECTED)

    # Assign every entry once. A mixed directory itself stays until its contents are gone.
    groups, archives, targets, changed_dirs = {}, {}, {}, {}
    for p, info in entries.items():
        repo = owners[p]
        target = targets.get(p.parent)
        kind = kinds.get(p)
        if p == repo:
            target = repo
        elif (target is None or target == repo) and p not in metadata:
            if kind and kind != words.REPO:
                target = p
                if repo:
                    changed_dirs.setdefault(repo, set()).add(p.parent)
        targets[p] = target
        if target:
            groups.setdefault(target, {})[p] = info
            if kind in KEEP_COPY and stat.S_ISREG(info[2]):
                archives.setdefault(target, []).append(p)
    # Direct removals run before remote operations, even in a directory containing both.
    for path in sorted(groups, key=lambda p: (p in repo_set, p in archives)):
        yield path, kinds[path], groups[path], archives.get(path, []), changed_dirs.get(path, set())
