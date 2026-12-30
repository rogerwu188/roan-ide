"""The pages' source as it reads in Chinese, for tests that look for a piece of code or run one on its own.

In the pages every interface sentence is written  $t`中文 ${n}`  (server/static/i18n/runtime.js). chinese(source) gives the
same source with the plain string or template each one stands for in the Chinese interface, so a test can still quote
the line and node can still run a function cut from the page without the word list. The marks around the parts of the
main site (server/page_marks.py) are gone too. Nothing else is changed.
"""
import json
import re
from pathlib import Path

from server import page_marks

STATIC = Path(__file__).resolve().parents[1] / "server" / "static"
_CSS = re.compile(r'var\(--i18n-\w+, ?("[^"]*")\)')


def _template(s: str, i: int) -> tuple[str, bool, int]:
    """The template that starts after the backtick at i-1: (its text, are there values in it, where it ends)."""
    out, holes = [], False
    while s[i] != "`":
        if s[i] == "\\":
            out.append(s[i:i + 2]); i += 2
        elif s.startswith("${", i):
            holes = True
            inside, i = _code(s, i + 2, "}")
            out.append("${" + inside + "}")
            i += 1
        else:
            out.append(s[i]); i += 1
    return "".join(out), holes, i + 1


def _code(s: str, i: int, until: str) -> tuple[str, int]:
    """Code up to the bracket that closes it, with the sentences in it put back."""
    out, depth = [], 0
    while i < len(s):
        c = s[i]
        if not depth and c == until:
            break
        if s.startswith("$t`", i):
            text, i = _plain(s, i + 3)
            out.append(text)
            continue
        if c == "`":
            text, _, i = _template(s, i + 1)
            out.append("`" + text + "`")
            continue
        if c in "\"'":
            j = i + 1
            while s[j] != c:
                j += 2 if s[j] == "\\" else 1
            out.append(s[i:j + 1]); i = j + 1
            continue
        depth += (c in "({[") - (c in ")}]")
        out.append(c); i += 1
    return "".join(out), i


def _plain(s: str, i: int) -> tuple[str, int]:
    text, holes, end = _template(s, i)
    text = re.sub(r"‖[^`]*$", "", text)          # the note for translators: never shown
    if holes:
        return "`" + text + "`", end
    return '"' + text.replace("\\`", "`").replace("\\$", "$").replace('"', '\\"').replace("\n", "\\n") + '"', end


def chinese(source: str) -> str:
    source = page_marks.unmarked(source)
    out, i = [], 0
    while (j := source.find("$t`", i)) >= 0:
        out.append(source[i:j])
        text, i = _plain(source, j + 3)
        out.append(text)
    s = "".join(out) + source[i:]
    out, i = [], 0
    while (j := s.find("$t.live(() => ", i)) >= 0:       # a table of labels: the table itself
        out.append(s[i:j])
        table, end = _code(s, j + len("$t.live(() => "), ")")
        out.append(table[1:-1] if table.startswith("({") else table)
        i = end + 1
    s = "".join(out) + s[i:]
    s = s.replace("/* i18n-skip */ ", "").replace("$t.locale", '"zh-CN"')
    s = re.sub(r"\$t\.said\(((?:[^()]|\([^()]*\))*)\)", r"\1", s)
    s = re.sub(r' data-i18n-note="[^"]*"', "", s)
    return _CSS.sub(r"\1", s)


def serve_words(route) -> bool:
    """For a test with its own answers: the word list a page in another language asks for."""
    m = re.search(r"/admin/i18n/(\w+)\.json", route.request.url)
    if m:
        route.fulfill(path=STATIC / "i18n" / f"{m[1]}.json", content_type="application/json")
    return bool(m)


def longer(text):
    """A third longer, in words of the usual length; the holes stay as they are."""
    size = len(re.sub(r"\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", "", text))
    more, out = round(size / 3), ""
    while len(out) < more:
        out += " mucho"[:max(2, more - len(out))]
    return text + (out if size > 3 else "")


def serve_longer(route) -> bool:
    """The English words, each a third longer: how much room a page leaves for Korean and Spanish."""
    if not re.search(r"/admin/i18n/\w+\.json", route.request.url):
        return False
    words = json.loads((STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
    route.fulfill(json={k: longer(v) for k, v in words.items()})
    return True


def raw(name: str = "admin.html") -> str:
    """The file without the marks around the parts of the main site (server/page_marks.py)."""
    return page_marks.unmarked((STATIC / name).read_text(encoding="utf-8"))


def page(name: str = "admin.html") -> str:
    return chinese((STATIC / name).read_text(encoding="utf-8"))
