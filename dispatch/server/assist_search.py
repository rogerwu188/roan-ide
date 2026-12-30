"""Explicit public-web searches only. No URL fetch, redirects, member cookies or private context."""
import asyncio
import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import httpx

from common import config


class Results(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.href = self.title = ""

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "a" and "result__a" in attr.get("class", "").split():
            self.href, self.title = attr.get("href", ""), ""

    def handle_data(self, text):
        if self.href:
            self.title += text

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            parsed = urlsplit(self.href)
            link = parse_qs(parsed.query).get("uddg", [self.href])[0]
            self.links.append((self.title.strip(), link))
            self.href = ""


async def search(text):
    query = re.sub(r"^(?:联网搜(?:索)?|网上搜(?:索)?|搜索|search (?:the )?web(?: for)?|look up)\s*[:： ]*", "",
                   text, flags=re.I).strip()[:300]
    if not query:
        return []
    key = config.get("AGENT_RUNTIME_BRAVE_SEARCH_KEY")
    async with httpx.AsyncClient(timeout=6, follow_redirects=False) as client:
        if key:
            response = await client.get("https://api.search.brave.com/res/v1/web/search",
                                        params={"q": query, "count": 5}, headers={"X-Subscription-Token": key})
            response.raise_for_status()
            links = [(row["title"], row["url"]) for row in response.json().get("web", {}).get("results", [])]
        else:
            response = await client.get("https://html.duckduckgo.com/html/", params={"q": query})
            response.raise_for_status()
            parser = Results()
            parser.feed(response.text[:500000])
            links = parser.links
    return [{"name": name[:180], "url": url} for name, url in links
            if name and url.startswith(("https://", "http://")) and urlsplit(url).hostname][:5]


async def run(text):
    try:
        return await asyncio.wait_for(search(text), 8)
    except (asyncio.TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError):
        return []
