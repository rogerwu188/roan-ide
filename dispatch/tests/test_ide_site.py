"""the download host shares no scheduler routes."""
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

IDE = {"Host": "ide.roan.example.com"}


@pytest.fixture
def client():
    from server.app import app
    # Neither the download site nor the version route needs the scheduler lifespan.
    session = TestClient(app)
    yield session
    session.close()


def test_ide_page(client, monkeypatch):
    monkeypatch.delenv("ROAN_IDE_DOWNLOADS", raising=False)
    page = client.get("/", headers=IDE)
    assert page.status_code == 200
    assert "ROAN IDE" in page.text and "orca" not in page.text.lower()
    assert all(label in page.text for label in ("macOS", "Windows", "Linux"))
    assert page.text.count("即将推出") == page.text.count("<button disabled>") == 3
    assert 'href="https://agents.roan.example.com"' in page.text
    assert client.get("/static/ide/index.html", headers={"Host": "IDE.roan.example.com:443"}).text == page.text


def test_partial_release(client, monkeypatch):
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps({
        "mac": {"url": "https://downloads.example.com/ide.dmg", "version": "1.2.3"},
        "win": {"url": "javascript:alert(1)", "version": "1.0"},
    }))
    page = client.get("/", headers=IDE).text
    assert 'href="https://downloads.example.com/ide.dmg"' in page and "1.2.3" in page
    assert page.count("即将推出") == 2 and "javascript:" not in page


@pytest.mark.parametrize("path", ["/v1/version", "/v1", "/mcp", "/admin", "/static/admin.html"])
def test_ide_isolation(client, path):
    for method in ("GET", "POST"):
        assert client.request(method, path, headers=IDE).status_code == 404


def test_static_files_stay_in_ide_directory(client):
    for path in ("/static/ide/missing.css", "/static/ide/%2e%2e/admin.html"):
        assert client.get(path, headers=IDE).status_code == 404


def test_scheduler_hosts(client):
    from server import app as server
    for headers in ({}, {"Host": "agents.roan.example.com"}, {"Host": "ide.roan.example.com.example"}):
        response = client.get("/v1/version", headers=headers)
        assert response.status_code == 200 and response.json() == server.SERVER_VERSION | server.current_version()


def test_discovery(client, monkeypatch):
    for path in ("/robots.txt", "/sitemap.xml"):
        assert client.get(path, headers=IDE).status_code == 404
    assert 'rel="canonical"' not in client.get("/", headers=IDE).text
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "agents.roan.example.com")
    monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "main")
    page = client.get("/", headers=IDE).text
    assert '<link rel="canonical" href="https://ide.roan.example.com/">' in page and '<meta name="description"' in page
    assert "Sitemap: https://ide.roan.example.com/sitemap.xml" in client.get("/robots.txt", headers=IDE).text
    xml = client.get("/sitemap.xml", headers=IDE).text
    for path in ("/", "/changelog"):
        assert f"<loc>https://ide.roan.example.com{path}</loc>" in xml
        assert client.get(path, headers=IDE).status_code == 200


@pytest.mark.skipif(not os.getenv("IDE_SHOTS"), reason="set IDE_SHOTS to regenerate design screenshots")
def test_ide_screenshots(client, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.delenv("ROAN_IDE_DOWNLOADS", raising=False)
    out = Path(os.environ["IDE_SHOTS"])
    out.mkdir(parents=True, exist_ok=True)

    def serve(route):
        response = client.get("/", headers=IDE)
        route.fulfill(status=response.status_code, content_type="text/html", body=response.content)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page()
        page.route("https://ide.roan.example.com/", serve)
        for width, height in [(1440, 900), (390, 844)]:
            page.set_viewport_size({"width": width, "height": height})
            page.goto("https://ide.roan.example.com/")
            assert page.locator("button:disabled").count() == 3
            assert page.evaluate("document.documentElement.scrollWidth") == width
            page.screenshot(path=out / f"site-{width}.png")
        browser.close()
