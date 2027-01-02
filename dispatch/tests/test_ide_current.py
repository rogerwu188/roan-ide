"""official complete older ROAN_IDE_DOWNLOADS follow each platform's current download version (synthetic configs)."""
import copy
import json
import re

import pytest
from fastapi.testclient import TestClient

from server import ide_current
from server.ide_current import CURRENT_VERSION, MAC_VERSION, OFFICIAL_BASE, WIN_VERSION

CHROME = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8", "Sec-Fetch-Mode": "navigate",
          "Sec-Fetch-Dest": "document", "User-Agent": "Mozilla/5.0 Chrome/131.0.0.0 Safari/537.36"}


def official(v, **extra):
    cfg = {"mac": {"url": f"{OFFICIAL_BASE}/{v}/ROAN-IDE-{v}-mac-arm64.dmg",
                   "x64_url": f"{OFFICIAL_BASE}/{v}/ROAN-IDE-{v}-mac-x64.dmg", "version": v},
           "win": {"url": f"{OFFICIAL_BASE}/{v}/ROAN-IDE-{v}-win-x64.exe", "version": v}}
    cfg.update(extra)
    return cfg


CUR = {"mac": official(MAC_VERSION)["mac"], "win": official(WIN_VERSION)["win"]}


def set_current(monkeypatch, mac, win):
    monkeypatch.setattr(ide_current, "MAC_VERSION", mac)
    monkeypatch.setattr(ide_current, "WIN_VERSION", win)


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    from server.app import app
    session = TestClient(app)
    yield session
    session.close()


def test_current_versions_per_platform():
    assert (MAC_VERSION, WIN_VERSION) == ("0.1.49", "0.1.49")
    assert CURRENT_VERSION == "0.1.49"  # the newer of the two


@pytest.mark.parametrize("version", sorted({MAC_VERSION, WIN_VERSION}))
def test_current_versions_have_release_notes_in_every_language(version):
    """A new version is not published without saying what changed: ide_catalog.NOTES, and its words in en / ko / es."""
    from server import i18n, ide_catalog
    assert version in ide_catalog.NOTES, f"ide_catalog.NOTES has no {version}"
    note = ide_catalog.NOTES[version]
    assert len(note) == 2 and all(text.strip() for text in note)
    for lang in ("en", "ko", "es"):
        own = json.loads((i18n.WORDS / f"{lang}.json").read_text(encoding="utf-8"))   # not the English fallback
        for text in note:
            assert own.get(text, "").strip(), f"{lang}.json: no translation of the {version} note: {text}"


@pytest.mark.parametrize("old", ["0.1.43", "0.1.40","0.1.39", "0.1.37", "0.1.36", "0.1.33", "0.1.24", "0.1.23", "0.1.21", "0.1.20", "0.1.8", "0.1.7", "0.1.6", "0.1.5", "0.1.4", "0.1.3", "0.0.9"])  # 发布前的 0.1.6、更早的主站 0.1.5、0.1.4、samplesite 镜像 0.1.3
def test_older_official_follows_current(old):
    cfg = official(old, version=old, note="keep-me")
    cfg["mac"]["sha"] = "synthetic"
    before = copy.deepcopy(cfg)
    out = ide_current.follow_current(cfg)
    assert cfg == before  # the parsed config itself is never mutated
    assert out == CUR | {"version": MAC_VERSION, "note": "keep-me",
                         "mac": CUR["mac"] | {"sha": "synthetic"}}


def test_without_version_fields_only_links_move():
    cfg = official("0.1.4")
    del cfg["mac"]["version"], cfg["win"]["version"]
    out = ide_current.follow_current(cfg)
    assert out["mac"] == {"url": CUR["mac"]["url"], "x64_url": CUR["mac"]["x64_url"]}
    assert out["win"] == {"url": CUR["win"]["url"]} and "version" not in out


def _bad_configs():
    yield "equal", official("0.1.49")
    yield "already-split", {"mac": official("0.1.7")["mac"], "win": official("0.1.8")["win"]}
    yield "higher", official("0.9.9")
    yield "higher-major", official("1.0.0")
    yield "empty", {}
    yield "not-dict", ["x"]
    c = official("0.1.4"); c["mac"]["url"] = "https://dl.example/ROAN-IDE-0.1.4-mac-arm64.dmg"
    yield "custom-host", c
    c = official("0.1.4"); c["win"]["url"] = c["win"]["url"].replace("https://", "http://")
    yield "http", c
    c = official("0.1.4"); c["win"]["url"] += "?x=1"
    yield "query", c
    c = official("0.1.4"); c["mac"]["x64_url"] = c["mac"]["x64_url"].replace("/0.1.4/", "/0.1.3/")
    yield "dir-mismatch", c
    c = official("0.1.4"); c["mac"]["x64_url"] = c["mac"]["url"]
    yield "wrong-arch", c
    c = official("0.1.4"); c["win"]["url"] = official("0.1.3")["win"]["url"]
    yield "mixed-versions", c
    c = official("0.1.4"); c["win"]["version"] = "0.1.3"
    yield "version-field-mismatch", c
    yield "top-version-mismatch", official("0.1.4", version="0.1.5")
    c = official("0.1.4"); c["mac"]["version"] = 14
    yield "version-not-string", c
    c = official("0.1.4"); del c["mac"]["x64_url"]
    yield "missing-x64", c
    c = official("0.1.4"); del c["win"]
    yield "missing-win", c
    c = official("0.1.4"); c["win"] = None
    yield "win-null", c
    yield "disabled-top", official("0.1.4", enabled=False)
    yield "disabled-flag", official("0.1.4", disabled=True)
    c = official("0.1.4"); c["win"]["enabled"] = False
    yield "disabled-platform", c
    yield "prerelease", official("0.1.4-beta.1")


@pytest.mark.parametrize("name,cfg", list(_bad_configs()), ids=[n for n, _ in _bad_configs()])
def test_everything_else_unchanged(name, cfg):
    before = copy.deepcopy(cfg)
    assert ide_current.follow_current(cfg) == before


@pytest.mark.parametrize("old", ["0.1.43", "0.1.40","0.1.39", "0.1.37", "0.1.36", "0.1.33", "0.1.24", "0.1.23", "0.1.21", "0.1.20", "0.1.8", "0.1.7", "0.1.6", "0.1.4", "0.1.3"])
@pytest.mark.parametrize("host", ["agents.example", "samplesite.example"])
def test_scheduler_json_html_and_connect_line(client, monkeypatch, old, host):
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(official(old)))
    data = client.get("/v1/ide/downloads", headers={"Host": host}).json()
    assert data == {"configured": True, "version": MAC_VERSION, "mac": CUR["mac"], "win": CUR["win"]}
    page = client.get("/v1/ide/downloads", headers={"Host": host} | CHROME)
    assert page.headers["content-type"].startswith("text/html")
    assert f"当前版本 {MAC_VERSION}" in page.text and f"/{old}/ROAN-IDE-{old}-win" not in page.text
    assert all(f'href="{u}"' in page.text for u in (CUR["mac"]["url"], CUR["mac"]["x64_url"], CUR["win"]["url"]))
    from server import app as server
    line = server.ide_downloads_html()
    assert CUR["win"]["url"] in line and CUR["mac"]["url"] in line and f"{old}-win" not in line


@pytest.mark.parametrize("old", ["0.1.43", "0.1.40","0.1.39", "0.1.37", "0.1.36", "0.1.33", "0.1.24", "0.1.23", "0.1.21", "0.1.20", "0.1.4"])
def test_official_site(client, monkeypatch, old):
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(official(old)))
    page = client.get("/", headers={"Host": "ide.roan.example.com"}).text
    assert f'href="{CUR["mac"]["url"]}"' in page and f'href="{CUR["win"]["url"]}"' in page
    assert f"下载 {MAC_VERSION}" in page and f"下载 {WIN_VERSION}" in page
    assert not re.search(re.escape(old) + r"(?!\d)", page)   # 0.1.4 is not 0.1.40


@pytest.mark.parametrize("cfg", [official("0.9.9"), {"mac": {"url": "https://dl.example/a.dmg", "version": "0.1.3"},
                                                      "win": {"url": "https://dl.example/w.exe", "version": "0.1.3"}}])
def test_custom_or_newer_served_as_configured(client, monkeypatch, cfg):
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(cfg))
    data = client.get("/v1/ide/downloads").json()
    assert data["mac"]["url"] == cfg["mac"]["url"] and data["win"]["url"] == cfg["win"]["url"]
    assert data["version"] == cfg["mac"]["version"]
    assert f'href="{cfg["mac"]["url"]}"' in client.get("/", headers={"Host": "ide.roan.example.com"}).text


def test_unconfigured_unchanged(client, monkeypatch):
    monkeypatch.delenv("ROAN_IDE_DOWNLOADS", raising=False)
    assert client.get("/v1/ide/downloads").json() == {"configured": False, "version": None, "mac": None, "win": None}


TRIAL = official("0.1.7")
PREVIOUS_TRIAL = official("0.1.6")
ARM = TRIAL["mac"]["url"]
INTEL = TRIAL["mac"]["x64_url"]
OLD_ARM = PREVIOUS_TRIAL["mac"]["url"]
OLD_INTEL = PREVIOUS_TRIAL["mac"]["x64_url"]
CUSTOM = "https://dl.example/ROAN-IDE-0.1.7-mac-arm64.dmg"
CUSTOM_OLD = "https://dl.example/ROAN-IDE-0.1.6-mac-arm64.dmg"


@pytest.mark.parametrize("cfg,site,manual,release", [
    (TRIAL, False, False, None),  # follows the current release, which is notarized: no notice
    (PREVIOUS_TRIAL, False, False, None),  # follows the current release, which is notarized: no notice
    (official("0.1.3"), False, False, None),  # follows the current release, which is notarized: no notice
    ({"mac": {"url": ARM, "version": "0.1.7"}}, True, True, "0.1.7"),
    ({"mac": {"url": ARM}}, False, True, "0.1.7"),  # disabled button on the website
    ({"mac": {"x64_url": INTEL, "version": "0.1.7"}}, False, True, "0.1.7"),
    ({"mac": {"url": OLD_ARM, "version": "0.1.6"}}, True, True, "0.1.6"),  # direct old trial link
    ({"mac": {"url": OLD_ARM}}, False, True, "0.1.6"),  # direct old trial link without a version field
    ({"mac": {"x64_url": OLD_INTEL, "version": "0.1.6"}}, False, True, "0.1.6"),
    ({"mac": TRIAL["mac"] | {"url": CUSTOM}}, False, True, "0.1.7"),
    ({"mac": TRIAL["mac"] | {"x64_url": CUSTOM}}, True, True, "0.1.7"),
    ({"mac": PREVIOUS_TRIAL["mac"] | {"url": CUSTOM_OLD}}, False, True, "0.1.6"),
    ({"win": TRIAL["win"]}, False, False, None),
    ({"win": PREVIOUS_TRIAL["win"]}, False, False, None),
    ({"mac": {"url": CUSTOM, "version": "0.1.7"}, "win": TRIAL["win"]}, False, False, None),
    ({"mac": official("0.1.5")["mac"], "win": TRIAL["win"]}, False, False, None),
    ({"mac": {"url": ARM + "?mirror=1", "version": "0.1.7"}}, False, False, None),
    ({"mac": {"url": INTEL, "x64_url": ARM, "version": "0.1.7"}}, False, False, None),
    ({"mac": {"url": OLD_ARM, "x64_url": INTEL, "version": "0.1.7"}}, True, False, "0.1.6"),  # site shows 0.1.6 only; manual shows mixed releases
    (official("0.1.11"), False, False, None),  # notarized
    ({"mac": official("0.1.8")["mac"]}, True, True, "0.1.8"),
    (official("0.1.12"), False, False, None),  # not a trial release: never misreported
    ({}, False, False, None),
])
def test_mac_install_only_for_visible_trial_links(client, monkeypatch, cfg, site, manual, release):
    from server import app as server
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(cfg))
    home = client.get("/", headers={"Host": "ide.roan.example.com"})
    page = client.get("/v1/ide/downloads", headers=CHROME)
    assert "default-src 'none'" in page.headers["content-security-policy"]
    for response, show in ((home, site), (page, manual)):
        html = response.text
        assert response.status_code == 200
        assert html.count('id="mac-install"') == html.count("Mac 首次打开") == int(show)
        assert ("仍要打开" in html) == show
        if show:
            assert f"ROAN IDE {release} 试用版使用临时签名，尚未获 Apple 公证。" in html
            assert html.count("试用版使用临时签名") == 1  # no other release's notice
            assert "<details" not in html and "<script" not in html
            assert all(s in html for s in ("临时签名", "尚未获 Apple 公证", "应用程序", "Apple 无法验证",
                                          "「完成」", "ROAN 官方", "信任", "系统设置 → 隐私与安全性 → 安全性",
                                          "恶意软件", "将损坏电脑", "文件损坏", "来源存疑", "停止安装", "联系支持"))
    line = server.ide_downloads_html()
    assert line.count("Mac 无法验证应用时，选择「完成」") == int(manual)
    assert line.count('href="/v1/ide/downloads#mac-install" target="_blank"') == int(manual)
    assert "仍要打开" not in line


def test_mac_install_does_not_follow_next_release(client, monkeypatch):
    from server import app as server
    set_current(monkeypatch, "0.1.12", "0.1.12")
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(TRIAL))
    path = "/v1/ide/downloads"
    assert client.get(path).json() == official("0.1.12", configured=True, version="0.1.12")
    for html in (client.get("/", headers={"Host": "ide.roan.example.com"}).text,
                 client.get(path, headers=CHROME).text, server.ide_downloads_html()):
        assert official("0.1.12")["mac"]["url"] in html and "mac-install" not in html


def test_platforms_on_different_versions(client, monkeypatch):
    """Mac 0.1.7, Windows 0.1.8 from one 0.1.7 config: JSON, download page and official site, each its own version."""
    set_current(monkeypatch, "0.1.7", "0.1.8")
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(official("0.1.7", version="0.1.7")))
    mac, win = official("0.1.7")["mac"], official("0.1.8")["win"]
    data = client.get("/v1/ide/downloads").json()
    assert data == {"configured": True, "version": "0.1.7", "mac": mac, "win": win}  # top level: Mac first, as before
    page = client.get("/v1/ide/downloads", headers=CHROME).text
    for label, url, version in (("Mac · Apple 芯片", mac["url"], "0.1.7"), ("Mac · Intel", mac["x64_url"], "0.1.7"),
                                ("Windows", win["url"], "0.1.8")):
        assert f'<a href="{url}"><span>{label}<small>版本 {version}</small></span>' in page
    assert "ROAN IDE 0.1.7 试用版" in page and "ROAN IDE 0.1.8 试用版" not in page
    site = client.get("/", headers={"Host": "ide.roan.example.com"}).text
    assert site.count("下载 0.1.7") == site.count("下载 0.1.8") == 1


def test_mac_switch_is_one_constant(client, monkeypatch):
    set_current(monkeypatch, "0.1.7", "0.1.8")
    monkeypatch.setattr(ide_current, "MAC_VERSION", "0.1.8")
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(official("0.1.7")))
    assert client.get("/v1/ide/downloads").json() == official("0.1.8", configured=True, version="0.1.8")
    page = client.get("/v1/ide/downloads", headers=CHROME).text
    assert "0.1.7" not in page and "<small>" not in page  # one version again: only the heading names it


def test_platform_already_newer_is_never_downgraded(monkeypatch):
    set_current(monkeypatch, "0.1.9", "0.1.7")
    out = ide_current.follow_current(official("0.1.8", version="0.1.8"))
    assert out == {"version": "0.1.9", "mac": official("0.1.9")["mac"], "win": official("0.1.8")["win"]}


def test_versions_compare_by_number_not_text(monkeypatch):
    """0.1.11 is newer than 0.1.8 although it sorts before it as text."""
    set_current(monkeypatch, "0.1.11", "0.1.8")
    assert ide_current.follow_current(official("0.1.8")) == {"mac": official("0.1.11")["mac"],
                                                             "win": official("0.1.8")["win"]}
    set_current(monkeypatch, "0.1.8", "0.1.8")
    assert ide_current.follow_current(official("0.1.11")) == official("0.1.11")  # never back to 0.1.8


REPO = "https://github.com/rogerwu188/roan-os"
SOURCE_LABEL, LICENCE = "开源代码 · GitHub", "MIT 许可"
IDE_SITE = {"Host": "ide.roan.example.com"}


@pytest.mark.parametrize("cfg", [official(MAC_VERSION), official("0.1.6"), {"win": CUR["win"]}, {}])
def test_source_link_on_both_download_pages(client, monkeypatch, cfg):
    """Beside the downloads, whichever version is offered."""
    monkeypatch.delenv("ROAN_IDE_SOURCE_URL", raising=False)
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(cfg))
    page = client.get("/v1/ide/downloads", headers=CHROME)
    site = client.get("/", headers=IDE_SITE)
    for html in (page.text, site.text):
        assert html.count(REPO) == html.count(SOURCE_LABEL) == html.count(LICENCE) == 1
        assert f'href="{REPO}" target="_blank" rel="noopener">' in html
    assert page.text.index("Windows") < page.text.index(SOURCE_LABEL) < page.text.index("Mac 版本选择")
    assert "default-src 'none'" in page.headers["content-security-policy"] and "<script" not in page.text
    english = client.get("/?lang=en", headers=IDE_SITE).text
    assert SOURCE_LABEL not in english and LICENCE not in english and "GitHub" in english


@pytest.mark.parametrize("source", ["", "  ", "javascript:alert(1)"])
def test_no_source_link_when_switched_off(client, monkeypatch, source):
    monkeypatch.setenv("ROAN_IDE_SOURCE_URL", source)
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(official(MAC_VERSION)))
    html = client.get("/v1/ide/downloads", headers=CHROME).text
    assert SOURCE_LABEL not in html and "github.com" not in html and html.count("下载 ↓") == 3
    assert SOURCE_LABEL not in client.get("/", headers=IDE_SITE).text


def test_no_source_link_on_a_mirror(client, monkeypatch):
    from server import site_brand
    monkeypatch.setattr(site_brand, "_current", site_brand.Brand(name="示例工坊"))
    monkeypatch.delenv("ROAN_IDE_SOURCE_URL", raising=False)
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(official(MAC_VERSION)))
    html = client.get("/v1/ide/downloads", headers=CHROME).text
    assert "github.com" not in html and LICENCE not in html and html.count("下载 ↓") == 3
