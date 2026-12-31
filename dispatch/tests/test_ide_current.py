"""official complete older ROAN_IDE_DOWNLOADS follow each platform's current download version (synthetic configs)."""
import copy
import json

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
    assert (MAC_VERSION, WIN_VERSION) == ("0.1.33", "0.1.33")
    assert CURRENT_VERSION == "0.1.33"  # the newer of the two


@pytest.mark.parametrize("old", ["0.1.24", "0.1.23", "0.1.21", "0.1.20", "0.1.8", "0.1.7", "0.1.6", "0.1.5", "0.1.4", "0.1.3", "0.0.9"])  # 发布前的 0.1.6、更早的主站 0.1.5、0.1.4、samplesite 镜像 0.1.3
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
    yield "equal", official("0.1.33")
    yield "already-split", {"mac": official("0.1.7")["mac"], "win": official("0.1.8")["win"]}
    yield "higher", official("0.1.34")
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


@pytest.mark.parametrize("old", ["0.1.24", "0.1.23", "0.1.21", "0.1.20", "0.1.8", "0.1.7", "0.1.6", "0.1.4", "0.1.3"])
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


@pytest.mark.parametrize("old", ["0.1.24", "0.1.23", "0.1.21", "0.1.20", "0.1.4"])
def test_official_site(client, monkeypatch, old):
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(official(old)))
    page = client.get("/", headers={"Host": "ide.roan.example.com"}).text
    assert f'href="{CUR["mac"]["url"]}"' in page and f'href="{CUR["win"]["url"]}"' in page
    assert f"下载 {MAC_VERSION}" in page and f"下载 {WIN_VERSION}" in page and old not in page


@pytest.mark.parametrize("cfg", [official("0.1.34"), {"mac": {"url": "https://dl.example/a.dmg", "version": "0.1.3"},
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


REPO = "https://github.com/rogerwu188/roan-ide"
SOURCE_LABEL = "在 GitHub 上查看 ROAN IDE"


def test_trial_source_only_on_manual_download_page(client, monkeypatch):
    from server import app as server
    set_current(monkeypatch, "0.1.6", "0.1.6")
    monkeypatch.delenv("ROAN_IDE_SOURCE_URL", raising=False)
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(PREVIOUS_TRIAL))
    path = "/v1/ide/downloads"
    page = client.get(path, headers=CHROME, follow_redirects=False)
    assert page.status_code == 200 and "location" not in page.headers
    assert "default-src 'none'" in page.headers["content-security-policy"]
    assert page.headers["referrer-policy"] == "no-referrer"
    assert page.text.count(REPO) == page.text.count(SOURCE_LABEL) == 1
    assert f'href="{REPO}" target="_blank" rel="noopener noreferrer">{SOURCE_LABEL}</a>' in page.text
    assert page.text.index("当前版本 0.1.6") < page.text.index(SOURCE_LABEL) < page.text.index("Mac · Apple")
    assert '<script' not in page.text and "refresh" not in page.text
    assert page.text.count("下载 ↓") == 3 and 'id="mac-install"' in page.text
    assert client.get(path).json() == PREVIOUS_TRIAL | {"configured": True, "version": "0.1.6"}
    assert SOURCE_LABEL not in client.get("/", headers={"Host": "ide.roan.example.com"}).text
    assert SOURCE_LABEL not in server.ide_downloads_html()


def test_github_source_hint_not_applied_to_0_1_7(client, monkeypatch):
    from server import app as server
    set_current(monkeypatch, "0.1.7", "0.1.7")
    monkeypatch.delenv("ROAN_IDE_SOURCE_URL", raising=False)
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(TRIAL))
    html = client.get("/v1/ide/downloads", headers=CHROME).text
    assert "ROAN IDE 0.1.7 试用版" in html
    assert SOURCE_LABEL not in html and REPO not in html
    # A site still offering the 0.1.6 package directly keeps its 0.1.6 notice and GitHub source hint.
    direct = {"mac": {"url": OLD_ARM}, "win": {"url": PREVIOUS_TRIAL["win"]["url"]}}
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(direct))
    page = client.get("/v1/ide/downloads", headers=CHROME).text
    assert "ROAN IDE 0.1.6 试用版" in page and 'id="mac-install"' in page
    assert page.count(SOURCE_LABEL) == page.count(REPO) == 1
    assert client.get("/v1/ide/downloads").json()["mac"]["url"] == OLD_ARM
    assert SOURCE_LABEL not in server.ide_downloads_html()


@pytest.mark.parametrize("cfg,show", [
    (official("0.1.3"), True),  # upgraded to the current 0.1.6 before rendering
    ({"mac": {"url": OLD_ARM}}, True),
    ({"mac": {"x64_url": OLD_INTEL}}, True),
    ({"win": PREVIOUS_TRIAL["win"]}, True),
    ({"mac": {"url": CUSTOM_OLD, "version": "0.1.6"}}, False),
    ({"win": {"url": PREVIOUS_TRIAL["win"]["url"] + "?mirror=1"}}, False),
    ({"mac": {"url": OLD_INTEL, "x64_url": OLD_ARM}}, False),
    ({"win": official("0.1.5")["win"]}, False),
    (official("0.1.7"), False),  # 0.1.7 fixed the GitHub link: no old source hint
    ({"mac": {"url": ARM, "version": "0.1.7"}}, False),
    ({"win": TRIAL["win"]}, False),
    ({"version": "0.1.6"}, False),
])
def test_trial_source_requires_visible_official_package(client, monkeypatch, cfg, show):
    set_current(monkeypatch, "0.1.6", "0.1.6")
    monkeypatch.setenv("ROAN_IDE_SOURCE_URL", REPO)
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(cfg))
    html = client.get("/v1/ide/downloads", headers=CHROME).text
    assert html.count(SOURCE_LABEL) == html.count(REPO) == int(show)


def test_github_source_hint_stays_with_0_1_6_at_current_0_1_7(client, monkeypatch):
    monkeypatch.setenv("ROAN_IDE_SOURCE_URL", REPO)
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps({"mac": {"url": OLD_ARM}}))
    html = client.get("/v1/ide/downloads", headers=CHROME).text
    assert "ROAN IDE 0.1.6 试用版" in html
    assert html.count(SOURCE_LABEL) == html.count(REPO) == 1


@pytest.mark.parametrize("source", [
    "", "  ", "javascript:alert(1)", "http://github.com/rogerwu188/roan-ide",
    "https://github.com/other/roan-ide", "https://github.com.example/example/roan-ide",
    REPO + "-fork", REPO + "?ref=other",
])
def test_trial_source_respects_disabled_or_custom_repository(client, monkeypatch, source):
    set_current(monkeypatch, "0.1.6", "0.1.6")
    monkeypatch.setenv("ROAN_IDE_SOURCE_URL", source)
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(PREVIOUS_TRIAL))
    html = client.get("/v1/ide/downloads", headers=CHROME).text
    assert SOURCE_LABEL not in html and "github.com" not in html
    assert html.count("下载 ↓") == 3 and 'id="mac-install"' in html
