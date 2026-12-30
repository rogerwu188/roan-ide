"""Which parts of a page belong to the main site only.

The page says it itself, with pairs of comments; nothing is looked up by its text:

    <!-- main-only --> ... <!-- /main-only -->        in HTML
    /* main-only */ ... /* /main-only */              in styles and scripts

main-only    is left out for a hosted mirror and for a site its customer runs.
hosted-only  is left out for a site its customer runs. A main-only part may stand inside.
/* self-only CODE /self-only */   is code only such a site runs. Everywhere else it stays a comment.

The main site sends the page as it is. A pair may stand on lines of its own or inside a line. A page without
marks (the one in the installation package) is returned unchanged.
"""
import bisect
import re

MIRROR, SELF = "mirror", "self"
_NAMES = "main-only|hosted-only"
_MARK = re.compile(rf"<!-- (?P<h>/?(?:{_NAMES})) -->|/\* (?P<c>/?(?:{_NAMES})) \*/"
                   r"|/\* (?P<s>self-only) | (?P<e>/self-only) \*/")
_LIKE = re.compile(r"(?:main|hosted|self)-only|(?i:(?:<!--|/\*)[\s/]*(?:main|hosted|self)[-_\s]*only\b)")
_BLOCK = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.S | re.I)


class MarkError(ValueError):
    """The marks do not pair up. Nothing may be cut from such a page."""


def _line(text, at):
    return text.count("\n", 0, at) + 1


def _parts(text):
    """[(from, to, name, open after it)]: every mark. self-only code also has the place of the whole comment."""
    marks = list(_MARK.finditer(text))
    if not marks and not _LIKE.search(text):
        return []
    known = [m.span() for m in marks]
    starts = [a for a, _ in known]
    for near in _LIKE.finditer(text):
        i = bisect.bisect_right(starts, near.start()) - 1
        if i < 0 or near.end() > known[i][1]:
            raise MarkError(f"line {_line(text, near.start())}: unrecognized mark {near[0]!r}")
    blocks = [(m.start(), m.end()) for m in _BLOCK.finditer(text)]
    where = [a for a, _ in blocks]
    out, open_ = [], []
    for m in marks:
        name = m["h"] or m["c"] or m["s"] or m["e"]
        i = bisect.bisect_right(where, m.start()) - 1
        code = i >= 0 and m.end() <= blocks[i][1]
        if code == bool(m["h"]):
            raise MarkError(f"line {_line(text, m.start())}: {name} uses the wrong kind of comment")
        spot = blocks[i] if code else None
        if name[0] == "/":
            if not open_ or open_[-1][0] != name[1:] or open_[-1][1] != spot:
                raise MarkError(f"line {_line(text, m.start())}: {name} closes nothing")
            open_.pop()
        else:
            if any(kind != "hosted-only" or name != "main-only" for kind, _, _ in open_):
                raise MarkError(f"line {_line(text, m.start())}: {name} inside {open_[-1][0]}")
            open_.append((name, spot, m.start()))
        a, b = m.span()
        if name == "/self-only":         # its opening mark is the one before
            a, b, out[-1] = _alone(text, a, b, out[-1])
        elif name != "self-only":
            left, right = text.rfind("\n", 0, a) + 1, text.find("\n", b)
            if right >= 0 and not text[left:a].strip() and not text[b:right].strip():
                a, b = left, right + 1   # alone on its line: the line goes with it
        out.append((a, b, name, tuple(kind for kind, _, _ in open_)))
    if open_:
        raise MarkError(f"line {_line(text, open_[-1][2])}: {open_[-1][0]} is never closed")
    return out


def _alone(text, a, b, first):
    """self-only code on lines of its own: a page without that code has no empty line left in its place."""
    left, right = text.rfind("\n", 0, first[0]) + 1, text.find("\n", b)
    if right >= 0 and not text[left:first[0]].strip() and not text[b:right].strip():
        return a, b, first[:4] + ((left, right + 1),)
    return a, b, first[:4] + ((first[0], b),)


def _cut(text, site):
    """What a site gets of the page. site None: the page without its marks."""
    drop = {None: {"self-only"}, MIRROR: {"main-only", "self-only"}, SELF: {"main-only", "hosted-only"}}[site]
    kept, at, inside = [], 0, ()
    for a, b, name, after, *alone in _parts(text):
        if name == "self-only" and name in drop:
            a, skip = alone[0]
        if not drop & set(inside):
            kept.append(text[at:a])
        at, inside = b, after
        if name == "/self-only" and name[1:] in drop:
            at = skip
    kept.append(text[at:])
    return "".join(kept)


def check(text):
    _parts(text)


def unmarked(text):
    """The page as it would read without any mark."""
    return _cut(text, None)


def page(text, site):
    """The page for a hosted mirror (MIRROR) or a site its customer runs (SELF)."""
    return _cut(text, site)
