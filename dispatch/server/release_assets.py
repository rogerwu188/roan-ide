"""Optional public assets of an immutable release. No environment, database or site settings in the builder."""
import gzip
import hashlib
import json
import os
import re
import stat
import struct
import zlib
from pathlib import Path
from urllib.parse import quote

from server import admin_source, docs_center, i18n, install_pkg, page_marks

# Generated files live alongside the bytecode, outside both the static web tree
# and the source comparison for admin-only releases. Staging never copies them.
CACHE = Path("server/__pycache__/release-assets")
FORMAT = b"release-assets-v2\0"


def _read(path, limit=16 << 20):
    with open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise OSError("invalid release asset")
        data = f.read(limit + 1)
        if len(data) != info.st_size:
            raise OSError("incomplete release asset")
        return data


def _digest(root, key, data):
    commit = _read(root / ".release", 4096).split()[0].lower()
    if not re.fullmatch(b"[a-f0-9]{40}", commit):
        raise ValueError("unknown release")
    digest = hashlib.sha256(FORMAT + commit + key.encode() + b"\0")
    digest.update(data)
    return digest.digest()


def _write(root, key, body, **meta):
    data = json.dumps(meta, separators=(",", ":")).encode() + b"\n" + body
    (root / CACHE / key).write_bytes(_digest(root, key, data) + data)


def load(root, key):
    """A missing, incomplete, stale or corrupt entry is a cache miss, independently of the others."""
    try:
        folder = root / CACHE
        if not folder.is_dir() or folder.resolve(strict=True) != folder:
            return None
        raw = _read(folder / key)
        data = raw[32:]
        if raw[:32] == _digest(root, key, data):
            header, body = data.split(b"\n", 1)
            return json.loads(header), body
    except (OSError, ValueError, IndexError, RuntimeError):
        pass
    return None


def package(root):
    cached = load(root, "worker")
    if cached:
        meta, data = cached
        return install_pkg.describe(data, **meta)
    return install_pkg.build(root)


def _guide_key(mirror, edition):
    return f"guides-{'mirror' if mirror else 'main'}-{edition}"


def guides(root, mirror, sources, edition="zh"):
    key = _guide_key(mirror, edition)
    hashes = [hashlib.sha256(raw).hexdigest() for raw in sources]
    cached = load(root, key)
    if cached and cached[0]["sources"] == hashes:
        return cached[1]
    parts = [docs_center.render(name, raw.decode(), mirror=mirror)
             for name, raw in zip(docs_center.GUIDES, sources)]
    if edition == "en":
        # Preserve existing links (including non-ASCII section names) without mixing
        # Chinese search metadata into the English book.
        for name, part, raw in zip(docs_center.GUIDES, parts, sources[len(parts):], strict=True):
            translated = docs_center.render(name, raw.decode(), mirror=mirror, edition=edition)
            for original, page in zip(part["pages"], translated["pages"], strict=True):
                page["id"] = quote(original["id"])
            part.update(translated)
    return json.dumps({"parts": parts}, ensure_ascii=False).encode()


def _words_hash(root, lang):
    digest = hashlib.sha256()
    for name in dict.fromkeys(("en", lang, i18n.MAIN_ONLY)):
        digest.update(hashlib.sha256(_read(root / f"{name}.json")).digest())
    return digest.hexdigest()


def language(root, lang, site):
    words = root / "server/static/i18n"
    cached = load(root, f"words-{site or 'main'}-{lang}")
    if cached:
        meta, data = cached
        try:
            if meta["sources"] == _words_hash(words, lang):
                body = data[:meta["size"]]
                return body, data[len(body):], i18n.version(body), meta["ready"]
        except OSError:
            pass
    body = i18n.body(lang, words, site)
    return body, gzip.compress(body, mtime=0), i18n.version(body), lang == "en" or i18n.ready(lang, words)


def _deflate(chunk):
    # End on a byte boundary and reset the dictionary. The next block can
    # be compressed independently. Only the final block sets BFINAL.
    compressor = zlib.compressobj(6, wbits=-15)
    return compressor.compress(chunk) + compressor.flush(zlib.Z_FULL_FLUSH)


ADMIN_STATIC = {
    "/*__XTERM_JS__*/": ("xterm/xterm-6.0.0.js", "xterm/addon-fit-0.11.0.js"),
    "/*__WEB_TERMINAL_CSS__*/": ("xterm/xterm-6.0.0.css", "web-terminal.css"),
    "/*__WEB_TERMINAL_JS__*/": ("web-terminal.js",),
}


def _admin_blocks(page):
    # These delimiters are hints only. A changed block, including any new
    # placeholder or branding replacement, is always compressed locally.
    at = 0
    for marker in re.finditer(rb"__[A-Z0-9_]+__|<!-- (?:LOGIN|IDE)_|<html |<head>|<title>|<div class=\"(?:brand|lgMain)", page):
        # Replacement consumes the surrounding comment delimiters as well.
        before = page.rfind(b"\n", 0, marker.start()) + 1
        if before - at >= 8192:
            yield at, before
        after = page.find(b"\n", marker.end())
        at = after + 1 if after >= 0 else len(page)
    if len(page) - at >= 8192:
        yield at, len(page)


def admin(root, kind, raw):
    cached = load(root, "admin-" + (kind or "main"))
    if cached:
        meta, data = cached
        if meta["source"] == hashlib.sha256(raw).hexdigest():
            size = meta["size"]
            return data[:size], data[:meta["span"]], meta["blocks"], data[meta["span"]:]
    return None


def compress_admin(body, prepared):
    """One gzip member of the exact final HTML, even for custom names, logos, switches and links."""
    _, page, blocks, packed = prepared
    parts = [b"\x1f\x8b\x08\0\0\0\0\0\0\xff"]
    offset = start = 0
    for left, right, size in blocks:
        position = body.find(page[left:right], start)
        if position >= 0:
            if position > start:
                parts.append(_deflate(body[start:position]))
            parts.append(packed[offset:offset + size])
            start = position + right - left
        offset += size
    end = zlib.compressobj(6, wbits=-15)
    parts.extend((end.compress(body[start:]), end.flush(), struct.pack("<II", zlib.crc32(body), len(body))))
    return b"".join(parts)


def build(root):
    """Run once on a new, still private stage directory. All inputs are files, never a site."""
    (root / CACHE).mkdir(parents=True)
    pkg = install_pkg.build(root)
    _write(root, "worker", pkg["data"], files=pkg["files"], unpacked_size=pkg["unpacked_size"])
    for edition in ("zh", "en"):
        sources = [_read(root / "docs" / name) for name in docs_center.guide_files(edition)]
        for mirror in (False, True):
            _write(root, _guide_key(mirror, edition), guides(root, mirror, sources, edition),
                   sources=[hashlib.sha256(raw).hexdigest() for raw in sources])
    words = root / "server/static/i18n"
    raw = _read(root / "server/static/admin.html")
    for kind in (None, page_marks.MIRROR, page_marks.SELF):
        for lang in i18n.LANGS:
            if lang == "zh":
                continue
            body, packed, _, ready = language(root, lang, kind)
            _write(root, f"words-{kind or 'main'}-{lang}", body + packed,
                   size=len(body), sources=_words_hash(words, lang), ready=ready)
        page = admin_source._page(raw, kind).encode()
        # The terminal and checkout scripts are inserted by the site. Only
        # reuse them if the actual HTML contains the complete, identical bytes.
        spans = [(left, left, right) for left, right in _admin_blocks(page)]
        source = bytearray(page)
        for marker, files in ADMIN_STATIC.items():
            pos = page.find(marker.encode())
            if pos >= 0:
                script = b"\n".join(_read(root / "server/static" / f) for f in files)
                if len(script) >= 8192:
                    spans.append((pos, len(source), len(source) + len(script)))
                    source.extend(script)
        blocks, chunks = [], []
        for _, left, right in sorted(spans):
            chunk = _deflate(source[left:right])
            blocks.append((left, right, len(chunk)))
            chunks.append(chunk)
        _write(root, "admin-" + (kind or "main"), bytes(source) + b"".join(chunks),
               size=len(page), span=len(source), source=hashlib.sha256(raw).hexdigest(), blocks=blocks)
