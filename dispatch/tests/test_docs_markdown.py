"""Coverage of the actual files shipped to mirror sites and their Markdown dialect."""
import re
from collections import Counter
from html import unescape
from pathlib import Path

from server import docs_center

DOCS = Path(__file__).resolve().parents[1] / "docs"


def test_published_guides():
    routes = set()
    links = set()
    for name in docs_center.GUIDES:
        source = (DOCS / name).read_text()
        pages = docs_center.render(name, source)["pages"]
        html = "\n".join(page["html"] for page in pages)
        assert [p["title"] for p in pages] == re.findall(
            r"^#{1,3} (.+)$", re.sub(r"```.*?```", "", source, flags=re.S), re.M)
        assert [unescape(code) for code in re.findall(r"<pre [^>]+><code>(.*?)</code></pre>", html, re.S)] == (
            re.findall(r"^```\w*\n(.*?)\n```", source, re.M | re.S))
        assert all(p["html"] for p in pages)
        assert html.count("<table>") == source.count("\n|---") + source.count("\n| ---")
        assert "<ol>" in html
        for page in pages:
            assert page["id"] not in routes
            routes.add(page["id"])
        links.update(re.findall(r'href="#docs/api/([^"]+)"', html))
    assert links == routes.intersection({"openai-entry", "tasks", "model-channels"})


def test_no_raw_html_or_script_links():
    sample = """# Example
<script>alert(1)</script> [unsafe](javascript:alert) **word** `<Key>`

1. paragraph
   with [AWS](https://example.org)
2. item

- bullet
"""
    html = docs_center.render("API.md", sample)["pages"][0]["html"]
    assert "<script" not in html and "javascript:" not in html
    assert "<strong>word</strong>" in html and "<code>&lt;Key&gt;</code>" in html
    assert 'paragraph with <a href="https://example.org"' in html
    assert "<ul><li>bullet</li></ul>" in html.replace("\n", "")


def test_english_api_matches_chinese():
    """Check each section, including the actual examples, in both site editions."""

    def signature(page):
        body = page["html"]
        # Include plain SDK fields and errors outside backticks, plus the metadata table.
        fields = re.findall(r"(?<!\w)(?:[a-zA-Z]+(?:_[A-Za-z0-9]+)+|[45]\d\d)(?!\w)", body, re.ASCII)
        fields += re.findall(r"<tr><td>([a-z_]+(?: / [a-z_]+)?)</td>", body)
        # JSON samples can contain translated prompts next to literal field names.
        fields += re.findall(r'"([a-zA-Z_]\w*)"\s*:', unescape(body))
        fields += re.findall(r'<a href="([^"]+)"', body)
        return (page["level"], re.findall(r"<(?:p|li|td|th|pre|code)\b", body), Counter(fields))

    def examples(page):
        return [unescape(lang + "\n" + code) for lang, code in re.findall(
            r'<pre data-lang="(.*?)"><code>(.*?)</code></pre>', page["html"], re.S)]

    for name in docs_center.GUIDES:
        # The reader substitutes the current origin. Repository examples use a public placeholder.
        zh = (DOCS / name).read_text().replace("agents.roan.example.com", "demo.example.com").replace(f"{3:d}#", "12#")
        en = (DOCS / name.replace(".md", ".en.md")).read_text()
        assert not re.search("[㐀-鿿，。！？；：（）【】「」《》、–—]", en), name
        for mirror in (False, True):
            original = docs_center.render(name, zh, mirror=mirror)["pages"]
            translated = docs_center.render(name, en, mirror=mirror, edition="en")["pages"]
            for a, b in zip(original, translated, strict=True):
                assert signature(a) == signature(b), a["id"]
                assert b["title"] and b["html"]
                # Preserve inline identifiers, endpoints and error codes, allowing translated labels.
                inline = r"<code>([^\n]*?)</code>"
                technical = [s for s in re.findall(inline, a["html"]) if not re.search("[㐀-鿿]", s)]
                assert Counter(technical) <= Counter(re.findall(inline, b["html"])), a["id"]
                for source, target in zip(examples(a), examples(b), strict=True):
                    # Only natural language strings, comments and key placeholders vary.
                    tokens = re.split(r'("[^"\n]*[㐀-鿿][^"\n]*"|#[^\n]*[㐀-鿿][^\n]*|<[㐀-鿿]+>)', source)
                    pattern = "".join(re.escape(t) if i % 2 == 0 else
                                      {'"': r'"[^"\n]+"', '#': r'#[^\n]+', '<': r'<[^>\n]+>'}[t[0]]
                                      for i, t in enumerate(tokens))
                    assert re.fullmatch(pattern, target), (a["id"], target)
