"""Coverage of the actual files shipped to mirror sites and their Markdown dialect."""
import re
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
