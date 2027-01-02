"""Compare Git trees and stage a reviewable delta without modifying the index or checkout."""
import argparse
import fnmatch
import json
import re
import subprocess
import tempfile
from collections import Counter
from pathlib import Path, PurePosixPath

RULES = json.loads(Path(__file__).with_name("rules.json").read_text())
TOKENS = "|".join(map(re.escape, RULES["literal"]))
PATH_TOKEN = re.compile(TOKENS)
TEXT_TOKEN = re.compile("|".join(RULES["keepText"] + [
    f"(?P<display>{RULES['display'][0]})", f"(?P<literal>{TOKENS})"
]))
CANDIDATE = re.compile(TOKENS.encode())


def matches(path, patterns):
    return any(fnmatch.fnmatchcase(str(path), p) or fnmatch.fnmatchcase(path.name, p)
               for p in patterns)


def rename(path):
    return PATH_TOKEN.sub(lambda m: RULES["literal"][m[0]], path)


def replace(m):
    if m.lastgroup == "display":
        return RULES["display"][1]
    return RULES["literal"][m[0]] if m.lastgroup == "literal" else m[0]


def normalize(path, data):
    if not CANDIDATE.search(data) or b'\0' in data or matches(PurePosixPath(path), RULES["keepBytes"]):
        return data
    try:
        text = data.decode()
    except UnicodeDecodeError:
        return data
    return "".join(
        TEXT_TOKEN.sub(replace, line) if PATH_TOKEN.search(line) else line
        for line in text.splitlines(keepends=True)
    ).encode()


def git(*args):
    return subprocess.check_output(["git", *args])


def tree(rev, upstream):
    result = {}
    for row in git("ls-tree", "-rz", "--full-tree", rev).split(b'\0'):
        if not row:
            continue
        meta, name = row.split(b'\t', 1)
        mode, kind, oid = meta.split()
        path = PurePosixPath(name.decode())
        if path.parts[0] in RULES["ignoreRoots"] or matches(path, RULES["ignorePaths"]):
            continue
        if kind != b'blob' or path.is_absolute() or ".." in path.parts or "\\" in str(path):
            raise ValueError(f"unsupported tree entry: {path}")
        key = rename(str(path)) if upstream else str(path)
        if key in result:
            raise ValueError(f"rename collision: {key}")
        result[key] = (mode.decode(), oid)
    return result


def read_blob(proc, entry):
    if not entry:
        return None
    proc.stdin.write(entry[1] + b'\n')
    proc.stdin.flush()
    header = proc.stdout.readline().split()
    if header[1] != b"blob":
        raise ValueError(header)
    data = proc.stdout.read(int(header[2]))
    if proc.stdout.read(1) != b'\n':
        raise EOFError(header)
    return data


def merge(base, ours, new, temp):
    if ours == new or base == new:
        return "keep", ours
    if ours == base:
        return ("take" if new else "delete"), new
    if not base or not new or not ours:
        return ("add/add" if not base else "modify/delete"), None
    (bm, b), (om, o), (nm, n) = base, ours, new
    if "120000" in (bm, om, nm) or any(b'\0' in data for data in (o, b, n)):
        return "binary/link", None
    mode = nm if om == bm else om
    for name, data in zip(("ROAN", "base", "new"), (o, b, n)):
        (temp / name).write_bytes(data)
    p = subprocess.run(["git", "merge-file", "-p", "--diff3", "ROAN", "base", "new"],
                       cwd=temp, stdout=subprocess.PIPE)
    if not 0 <= p.returncode <= 127:
        raise RuntimeError("git merge-file failed")
    return ("content" if p.returncode else "merge"), (mode, p.stdout)


def run(args, proc, temp):
    refs = [args.base, args.new, args.local]
    ids = [git("rev-parse", "--verify", "--end-of-options", ref + "^{tree}").decode().strip()
           if ":" not in ref else git("rev-parse", "--verify", "--end-of-options", ref).decode().strip()
           for ref in refs]
    base, new, local = [tree(oid, i < 2) for i, oid in enumerate(ids)]
    args.out.mkdir(parents=True, exist_ok=False)
    counts = Counter()
    changes, conflicts = [], []
    for path in sorted(base.keys() | new.keys()):
        if base.get(path) == new.get(path):
            continue

        def entry(files):
            item = files.get(path)
            if not item:
                return None
            data = read_blob(proc, item)
            return item[0], data if files is local else normalize(path, data)

        action, result = merge(entry(base), entry(local), entry(new), temp)
        counts[action] += 1
        if action == "keep":
            continue
        clean = action in ("take", "delete", "merge")
        record = dict(path=path, action=action)
        (changes if clean else conflicts).append(record)
        if result:
            mode, data = result
            record["mode"] = mode
            if action == "content":
                record["hunks"] = data.count(b"<<<<<<< ROAN\n")
            if args.stage:
                out = args.out / ("changes" if clean else "conflicts") / path
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(data)
                if mode == "100755":
                    out.chmod(0o755)
    stats = dict(trees=dict(zip(refs, ids)), baseFiles=len(base), newFiles=len(new),
                 localFiles=len(local), actions=dict(counts), conflictFiles=len(conflicts),
                 contentHunks=sum(c.get("hunks", 0) for c in conflicts))
    for name, obj in [("summary", stats), ("conflicts", conflicts), ("changes", changes)]:
        (args.out / (name + ".json")).write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("base")
    cli.add_argument("new")
    cli.add_argument("out", type=Path)
    cli.add_argument("--local", default="HEAD:ide")
    cli.add_argument("--stage", action="store_true", help="also write the delta outside the checkout")
    with tempfile.TemporaryDirectory() as scratch, subprocess.Popen(
        ["git", "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as reader:
        run(cli.parse_args(), reader, Path(scratch))
