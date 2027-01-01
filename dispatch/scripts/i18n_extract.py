#!/usr/bin/env python3
"""The interface word list: finds the Chinese the pages and the server show, and keeps server/static/i18n/ in step.

  python scripts/i18n_extract.py --write    mark new Chinese in the pages ($t`…`), copy runtime.js into them, add new
                                            words to en / ja / es / ko.json (empty = still to translate) and drop unused ones
  python scripts/i18n_extract.py --check    changes nothing; lists what --write would do and the words with no English.
                                            Exit 1 when there is any (tests/test_i18n.py runs this)
  python scripts/i18n_extract.py --check --lang ko      the same for one language (for its translator)
  python scripts/i18n_extract.py --list words.csv       every word with its English and where it is used

Run --write as often as you like: a second run changes nothing. The Chinese sentence is the key; values are {0} {1} ….
A Python line with  # i18n-skip  is left out (on the first line of a function or statement: all of it). Not touched: comments, prompts for the AI (AI_MODULES), text people wrote. Needs node (its own parser, no package): the one in requirements-dev.txt, or the machine's.
"""
import argparse
import ast
import csv
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "server/static"
WORDS = STATIC / "i18n"
sys.path.insert(0, str(ROOT))
LANGS = ("en", "ja", "es", "ko")
PAGES = ("admin.html", "connect-ide.html", "connect-mobile.html", "ide/index.html", "self-setup.html", "self-host.html")
SCRIPTS = ("local-project.js", "web-terminal.js")   # put into admin.html by the server, after runtime.js
# Rules, prompts and scripts that go to an AI or a terminal, not to a person's screen.
AI_MODULES = {"design_rules", "task_rules", "mcp_app", "install_pkg", "session_slim", "resource_rules", "input_prep",
              "i18n", "offsite_sites"}
HTML_MODULES = {"login_links", "ide_download_page"}   # Python that writes HTML: the words between the tags
CJK = re.compile("[　-〿㐀-鿿＀-￯]")
HOLE = re.compile(r"\{(\d+)(?:, plural,(?:\s*=?\w+ \{[^{}]*\})+\s*)?\}")
# Japanese uses kanji and full-width punctuation. Flag simplified Chinese spellings
# that do not occur in Japanese UI text, while allowing shared words such as 設定.
ZH_ONLY = re.compile("[这为们从对发权开关页户请设项务账员终额线态时选载录览领镜处执语码验储动输认应还进间经组显传变删访计备实过达连启报给错误复单获测]")

QUOTED = re.compile("[“\"]([^“”\"]*)[”\"]")   # words to type exactly as they are may stay Chinese, in quotes
NAMED = re.compile(r"\{[a-z_]+\}")
ATTRS = {"title", "aria-label", "placeholder", "alt", "label", "data-label"}
RUNTIME = re.compile(r'(<script id="i18n">\n)(.*?)(</script>)', re.S)
SCRIPT = re.compile(r"(<script>)(.*?)(</script>)", re.S)
STYLE = re.compile(r"(<style>)(.*?)(</style>)", re.S)
CSS_NEW = re.compile(r'content: ?"([^"]*)"')
CSS_VAR = re.compile(r'var\(--i18n-\w+, ?"([^"]*)"\)')


def squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


# ---- the pages
class Texts(HTMLParser):
    """The Chinese text nodes and attributes of a piece of HTML, as runtime.js sees them."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.found, self.skip, self.text, self.line, self.note = [], 0, "", 1, None

    def flush(self):
        if CJK.search(self.text):
            self.found.append((squash(unescape(self.text)) + (f"‖{self.note}" if self.note else ""), self.line))
        self.text, self.note = "", None

    def handle_starttag(self, tag, attrs):
        self.flush()
        if tag in ("script", "style"):
            self.skip += 1
        self.note = dict(attrs).get("data-i18n-note")      # for the text that starts this element
        for name, value in attrs:
            if name in ATTRS and value and CJK.search(value):
                self.found.append((squash(value), self.getpos()[0]))

    def handle_endtag(self, tag):
        self.flush()
        if tag in ("script", "style"):
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.line = self.line if self.text.strip() else self.getpos()[0]
            self.text += data

    def handle_entityref(self, name):
        self.handle_data(f"&{name};")

    def handle_charref(self, name):
        self.handle_data(f"&#{name};")

    def handle_comment(self, data):
        self.flush()


def html_texts(source: str):
    parser = Texts()
    parser.feed(source)
    parser.flush()
    return parser.found


def packaged_node():
    """The node program of requirements-dev.txt in this Python's environment, or None."""
    spec = importlib.util.find_spec("nodejs_wheel")
    for root in (spec.submodule_search_locations or ()) if spec else ():
        program = Path(root) / "bin/node"
        if program.is_file():
            return str(program)
    return None


def scripts(sources: list[str]) -> list[dict]:
    run = subprocess.run([packaged_node() or "node", "--expose-internals", "--no-warnings", str(ROOT / "scripts/i18n_js.mjs")],
                         input=json.dumps([{"src": s} for s in sources]), capture_output=True, text=True, timeout=120)
    if run.returncode:
        raise SystemExit("i18n_js.mjs: " + run.stderr[-2000:])
    return json.loads(run.stdout)


def css(style: str) -> str:
    def named(m):
        if not CJK.search(m[1]):
            return m[0]
        return f'content: var(--i18n-{hashlib.sha256(m[1].encode()).hexdigest()[:8]}, "{m[1]}")'
    return CSS_NEW.sub(named, style)


def page(name: str, source: str) -> tuple[str, list[tuple[str, str]], list[str]]:
    """(the page as it should be, [(word, where)], [problem])"""
    words, problems = [], []
    if name in SCRIPTS:
        out = scripts([source])[0]
        return (out["code"], [(e["key"], f"{name}:{e['line']}") for e in out["entries"] if CJK.search(e["key"])],
                [f"{name}:{e['line']}: made once when the page loads (use $t.live or $t.now): {e['key'][:60]}"
                 for e in out["once"]])
    source = RUNTIME.sub(lambda m: m[1] + (WORDS / "runtime.js").read_text(encoding="utf-8") + m[3], source)
    source = STYLE.sub(lambda m: m[1] + css(m[2]) + m[3], source)
    for m in STYLE.finditer(source):
        for c in CSS_VAR.finditer(m[2]):
            words.append((squash(c[1]), f"{name}:{source.count(chr(10), 0, m.start(2) + c.start()) + 1}"))
    found = list(SCRIPT.finditer(source))
    for m, out in reversed(list(zip(found, scripts([m[2] for m in found]) if found else []))):
        first = source.count("\n", 0, m.start(2))
        words += [(e["key"], f"{name}:{first + e['line']}") for e in out["entries"] if CJK.search(e["key"])]
        problems += [f"{name}:{first + e['line']}: made once when the page loads, stays in the old language after a switch "
                     f"(use $t.live or $t.now): {e['key'][:60]}" for e in out["once"]]
        source = source[:m.start(2)] + out["code"] + source[m.end(2):]
    words += [(text, f"{name}:{line}") for text, line in html_texts(source)]
    return source, words, problems


# ---- the server
def templates(source: str):
    """[(sentence, line, [source of each value])] for the Chinese strings of a module (not docstrings, not prints)."""
    tree = ast.parse(source)
    lines = source.split("\n")
    out, done = [], set()

    def join(node):
        if isinstance(node, ast.Constant):
            return ([node.value], []) if isinstance(node.value, str) else None
        if isinstance(node, ast.JoinedStr):
            text, values = [""], []
            for part in node.values:
                if isinstance(part, ast.Constant):
                    text[-1] += part.value
                else:
                    values.append(part.value)
                    text.append("")
            return text, values
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = join(node.left), join(node.right)
            if left is None and right is None:
                return None
            left, right = left or (["", ""], [node.left]), right or (["", ""], [node.right])
            return left[0][:-1] + [left[0][-1] + right[0][0]] + right[0][1:], left[1] + right[1]
        return None

    def visit(node):
        if isinstance(node, (ast.stmt, ast.keyword, ast.Dict)) and "i18n-skip" in lines[node.lineno - 1]:
            return                                     # on the first line of a function or statement: all of it
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "print":
            return
        if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp)):
            made = join(node)
            if made:
                text, values = made
                key = "".join((f"{{{i - 1}}}" if i else "") + s for i, s in enumerate(text))
                if (CJK.search("".join(text)) and (key, node.lineno) not in done and not NOT_TEXT.search(key)
                        and "i18n-skip" not in lines[node.lineno - 1]):
                    done.add((key, node.lineno))
                    out.append((key, node.lineno, [ast.unparse(v) for v in values]))
                for v in values:
                    visit(v)
                return
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return out


NOT_TEXT = re.compile(r"\(\?[:!<=i]|\\[bsdwn]\b|\\s|\[\^|\b(?:SELECT|UPDATE|INSERT|DELETE)\b|^[^|，。：（]{1,24}(?:\|[^|]{1,24}){2,}$")   # patterns, SQL


# A value that is itself one of the server's words (a label, a reason) is translated too; a name, path or id is not.
PHRASE = re.compile(r"label|reason|\bwhy\b|_text|stage|hint|LABELS?\b|TEXT|what|kind|when|unit|status", re.I)
NAME = re.compile(r"name|title|project|email|host|path|repo|branch|file|target|url|model|\bid\b|_id\b|sha", re.I)


def server(modules=None):
    """Read modules in their published order, from the checkout or the assembled source files."""
    if modules is None:
        modules = ((path, path.read_text(encoding="utf-8")) for folder in ("server", "common")
                   for path in sorted((ROOT / folder).glob("*.py")))
    words, phrases = [], {}
    for path, source in modules:
        if path.stem in AI_MODULES:
            continue
        for key, line, values in templates(source):
            where = f"{path.name}:{line}"
            if "<" in key and re.search(r"</?\w", key):
                made = {i for i, v in enumerate(values) if re.match(r"_\w+\(", v)}      # a value that is an element itself
                html = re.sub(r"\{(\d+)\}", lambda m: "<i></i>" if int(m[1]) in made else m[0], key)
                texts = []
                for text, _ in html_texts(html):       # each piece counts its own values from {0}
                    order = list(dict.fromkeys(re.findall(r"\{(\d+)\}", text)))
                    texts.append(re.sub(r"\{(\d+)\}", lambda m: f"{{{order.index(m[1])}}}", text))
                words += [(text, where) for text in texts]
                for text in texts:
                    phrases.setdefault(text, [])
                continue
            words.append((key, where))
            inner = [i for i, v in enumerate(values) if CJK.search(v) or PHRASE.search(v) and not NAME.search(v)]
            old = phrases.setdefault(key, inner)
            phrases[key] = sorted(set(old) | set(inner))
    return words, phrases


# ---- word files
def load(lang: str) -> dict:
    path = WORDS / f"{lang}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=0) + "\n"


def bad_holes(key: str, text: str) -> bool:
    """Every {n} or {name} of the Chinese must be used in the translation, and no other."""
    return set(NAMED.findall(key)) != set(NAMED.findall(text)) or set(HOLE.findall(key)) != set(HOLE.findall(text)) or bool(re.search(r"\{\d+", HOLE.sub("", text)))


def collect():
    changed, words, problems = {}, [], []
    for name in PAGES + SCRIPTS:
        path = STATIC / name
        source = path.read_text(encoding="utf-8")
        new, found, wrong = page(name, source)
        words += found
        problems += wrong
        if new != source:
            changed[path] = new
    found, phrases = server()
    words += found
    where = {}
    for key, at in words:
        where.setdefault(key, []).append(at)
    return changed, where, phrases, problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--lang", choices=LANGS, default="en")
    ap.add_argument("--list", metavar="CSV")
    args = ap.parse_args(argv)
    changed, where, phrases, problems = collect()
    files = {WORDS / "server.json": dump(phrases)}
    for lang in LANGS:
        old = load(lang)
        files[WORDS / f"{lang}.json"] = dump({k: old.get(k, "") for k in where})
    if args.write:
        for path, text in {**changed, **files}.items():
            if not path.exists() or path.read_text(encoding="utf-8") != text:
                path.write_text(text, encoding="utf-8")
                print("wrote", path.relative_to(ROOT))
    if args.list:
        en = load("en")
        with open(args.list, "w", newline="", encoding="utf-8-sig") as f:
            out = csv.writer(f)
            out.writerow(["zh", "en", "used"])
            out.writerows([k, en.get(k, ""), " ".join(v[:4])] for k, v in where.items())
    if not args.write:
        problems += [f"{p.relative_to(ROOT)}: has Chinese that is not marked, or an old runtime.js (run --write)" for p in changed]
        for lang in LANGS:
            have = load(lang)
            new = [k for k in where if k not in have]
            problems += [f"{lang}.json: not in the word list (run --write): {k[:80]!r} {where[k][0]}" for k in new]
        for path in (WORDS / "server.json",):
            if path in files and (not path.exists() or path.read_text(encoding="utf-8") != files[path]):
                problems.append(f"{path.name} is out of date (run --write)")
    words = load(args.lang)
    missing = [k for k in where if not words.get(k)]
    problems += [f"{args.lang}.json: no translation: {k[:80]!r} {where[k][0]}" for k in missing]
    problems += [f"{args.lang}.json: values {{0}} … do not match: {k[:60]!r} -> {words[k][:60]!r}" for k in where
                 if words.get(k) and bad_holes(k, words[k])]
    chinese = ZH_ONLY if args.lang == "ja" else CJK
    problems += [f"{args.lang}.json: Chinese left in the translation: {k[:40]!r} -> {words[k][:60]!r}" for k in where
                 if words.get(k) and chinese.search(QUOTED.sub(lambda m: "" if m[1] in k else m[0], words[k]))]
    for line in problems:
        print(line)
    print(f"{len(where)} words, {args.lang}: {len(where) - len(missing)} translated "
          f"({100 * (len(where) - len(missing)) / max(1, len(where)):.1f}%), {len(problems)} problems")
    return 1 if args.check and problems else 0


if __name__ == "__main__":
    sys.exit(main())
