"""Offline content negotiation at the existing scheduler endpoint."""
import json

import pytest

from fastapi.testclient import TestClient

PATH = "/v1/ide/downloads"
CHROME = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,"
              "*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1", "Upgrade-Insecure-Requests": "1",
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
}
SAFARI = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "cross-site",
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
                  "(KHTML, like Gecko) Version/18.0 Safari/605.1.15",
}
RELEASE = {
    "mac": {"url": "https://dl.example/arm.dmg?a=1&b=2", "x64_url": "https://dl.example/intel.dmg",
            "version": "8.2.1"},
    "win": {"url": "https://dl.example/win.exe", "version": "8.2.0"},
}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("ROAN_IDE_SOURCE_URL", "")   # the GitHub link: test_ide_current.py
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    from server.app import app
    session = TestClient(app)
    yield session
    session.close()


def check_response(response, media):
    assert response.status_code == 200 and response.headers["content-type"].startswith(media)
    assert response.headers["cache-control"] == "no-store"
    assert {s.strip().lower() for s in response.headers["vary"].split(",")} >= {
        "accept", "sec-fetch-mode", "sec-fetch-dest", "x-requested-with"}


@pytest.mark.parametrize("navigation", [CHROME, SAFARI, SAFARI | {"Accept": "TEXT/HTML; Q=0.5"}])
def test_browser_and_api_coexist(client, monkeypatch, navigation):
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(RELEASE))
    for host in ("main.example", "mirror.example"):
        headers = {"Host": host}
        before = client.get(PATH, headers=headers)
        check_response(before, "application/json")
        assert before.json() == RELEASE | {"configured": True, "version": "8.2.1"}
        page = client.get(PATH + "?hint=private-marker", headers=headers | navigation)
        check_response(page, "text/html")
        assert page.headers["referrer-policy"] == "no-referrer"
        assert all(s in page.text for s in ("ROAN IDE", "当前版本 8.2.1", "8.2.0", "Apple 芯片", "Intel",
                                             "Windows", "关于本机", 'href="https://dl.example/arm.dmg?a=1&amp;b=2"',
                                             'href="https://dl.example/intel.dmg"', 'href="https://dl.example/win.exe"'))
        assert page.text.count("<a ") == 3
        assert all(s not in page.text for s in ("private-marker", host, "<script", "refresh", "src="))
        after = client.get(PATH, headers=headers | {"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"})
        check_response(after, "application/json")
        assert after.content == before.content


@pytest.mark.parametrize("headers", [
    {}, {"Accept": "text/html"}, {"Accept": "text/html", "Sec-Fetch-Mode": "navigate"},
    CHROME | {"Sec-Fetch-Mode": "cors"}, CHROME | {"Sec-Fetch-Dest": "empty"},
    CHROME | {"Sec-Fetch-Dest": "iframe"}, CHROME | {"X-Requested-With": "XMLHttpRequest"},
    *(CHROME | {"Accept": value} for value in (
        "*/*", "text/*", "application/json", "application/json,text/html", "text/html,application/problem+json",
        "text/html;q=0,*/*", "text/html; charset=utf-8; Q = 0.000", "text/html;q=bad")),
])
def test_programmatic_defaults(client, monkeypatch, headers):
    monkeypatch.delenv("ROAN_IDE_DOWNLOADS", raising=False)
    response = client.get(PATH, headers=headers)
    check_response(response, "application/json")
    assert response.json() == {"configured": False, "version": None, "mac": None, "win": None}


@pytest.mark.parametrize("value", [None, "broken", "[]", json.dumps({
    "mac": {"url": "javascript:alert(1)", "x64_url": "https://evil.example:99999/file"},
    "win": {"url": "https://dl.example@evil.example/path"}})])
def test_unavailable(client, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("ROAN_IDE_DOWNLOADS", raising=False)
    else:
        monkeypatch.setenv("ROAN_IDE_DOWNLOADS", value)
    response = client.get(PATH, headers=SAFARI)
    check_response(response, "text/html")
    assert "暂无可用下载" in response.text and response.text.count("暂不可用") == 3
    assert "href=" not in response.text and "evil.example" not in response.text


def test_partial_and_untrusted_config(client, monkeypatch):
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps({
        "version": '"><script>alert(1)</script>', "extra": "private-marker",
        "mac": {"x64_url": "https://dl.example/only.dmg", "url": "https://bad.example/\\file"},
        "win": {"url": 'https://bad.example/" onclick="alert(1)'}}))
    page = client.get(PATH, headers=CHROME).text
    assert "&quot;&gt;&lt;script&gt;" in page and "<script" not in page
    assert "private-marker" not in page and "bad.example" not in page
    assert page.count("暂不可用") == 2 and page.count("<a ") == 1
    assert 'href="https://dl.example/only.dmg"><span>Mac · Intel' in page


def test_features_and_folded_notes(client, monkeypatch):
    from server import ide_catalog
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps({
        "mac": {"url": "https://dl.example/arm.dmg", "version": "v0.1.24"},
        "win": {"url": "https://dl.example/win.exe", "version": "0.1.21"},
        "releaseNotes": [{"version": "0.1.23", "title": "<b>own</b>", "description": "a & b"}]}))
    page = client.get(PATH, headers=CHROME | {"Host": "mirror.example"}).text
    words = [ide_catalog.LEAD, *(text for _, text in ide_catalog.FEATURES)]
    assert all(page.count(text) == 1 for text in words) and page.count("<svg") == 4
    assert page.index(words[-1]) < page.index("dl.example/arm.dmg") < page.index("更新内容")
    # starts at the newest version offered here (not the newer 0.1.33), then four older ones, all folded
    shown = [v for v in ide_catalog.NOTES if f"<b>v{v}</b>" in page]
    assert shown == ["0.1.24", "0.1.23", "0.1.21", "0.1.20", "0.1.19"]
    assert page.count("<details") == 5 and "<details open" not in page and " open>" not in page
    assert "&lt;b&gt;own&lt;/b&gt;" in page and "a &amp; b" in page
    assert '<a href="/v1/changelog">查看全部更新</a>' in page and "roan.example.com" not in page and "mirror.example" not in page
    for lang, title in (("en", "What&#x27;s new"), ("ko", "업데이트 내용"), ("es", "Novedades")):
        page = client.get(PATH, headers=CHROME | {"Accept-Language": lang}).text
        assert title in page and not any(text in page for text in words)
