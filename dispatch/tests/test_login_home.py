"""The signed-out /admin page for default, custom and simple sites."""
from pathlib import Path

import pytest

from test_case_48_project_display_name import runtime  # noqa: F401

STATIC = Path(__file__).resolve().parents[1] / "server/static"


@pytest.mark.parametrize("name", ["terminals.webp", "terminals-plain.webp"])
def test_login_illustrations(runtime, name):
    _, client = runtime
    image = client.get("/admin/img/" + name)
    assert image.status_code == 200 and image.headers["content-type"] == "image/webp"
    assert image.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert image.content == (STATIC / "img" / name).read_bytes()
    assert image.content[8:12] == b"WEBP" and len(image.content) < 50 * 1024
    assert client.get("/admin/img/unknown.webp").status_code == 404


def test_full_sites_share_one_layout(runtime, monkeypatch):
    """The image, center destination and footer vary in the sign-in section. The existing i18n runtime brands IDE copy."""
    from server import site_brand
    _, client = runtime
    monkeypatch.setenv("ROAN_MANUAL_URL", "https://manual.example.org/guide")

    def login(brand):
        monkeypatch.setattr(site_brand, "_current", brand)
        html = client.get("/admin").text
        header = html.split("<header>", 1)[1].split("</header>", 1)[0]
        assert header.count("https://manual.example.org/guide") == 1
        assert (brand.name or "ROAN OS") in header and 'data-jump=' not in header
        return html.split('<section id="login"', 1)[1].split("</section>\n\n<div", 1)[0]

    main = login(site_brand.DEFAULT)
    assert 'src="/admin/img/terminals.webp"' in main and 'id="loginRelease"' in main
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "demo.example.org")
    mirror = login(site_brand.Brand(login="full"))
    assert 'href="https://vendor.example.com/zh-CN/compute-centers"' in main
    assert 'href="https://vendor.example.com/zh-CN/compute-centers"' in mirror
    assert 'href="https://agents.roan.example.com/?plan=cloud"' in main
    assert 'href="https://agents.roan.example.com/?plan=cloud&amp;from=demo"' in mirror
    assert 'href="https://vendor.example.com/zh-CN/rentals/new"' in main
    assert 'href="https://vendor.example.com/zh-CN/rentals/new"' in mirror
    for html in (main, mirror):
        assert "$79 / 月" in html and "$99 / 月" in html
        assert "plan=metal" not in html and "plan=center" not in html
    assert 'href="https://agents.roan.example.com/try?from=home-own"' in mirror
    assert mirror.replace("&amp;from=demo", "").replace("https://agents.roan.example.com/try", "/try") == main
    custom = login(site_brand.Brand(name="青屿工作室", login="full"))
    assert 'src="/admin/img/terminals-plain.webp"' in custom
    assert 'href="https://vendor.example.com/zh-CN/compute-centers"' in custom and "agents.roan.example.com" not in custom
    assert 'href="https://vendor.example.com/zh-CN/rentals/new"' in custom and "购买" not in custom
    assert main.split('data-card="ide"')[1].split("<footer")[0] == custom.split('data-card="ide"')[1].split("<footer")[0]
    assert 'id="loginRelease"' in custom
    assert "ROAN IDE 源码 · MIT · 源自 Orca" in custom and "GitHub 源代码" in custom
    for text in ("调度中心源码公开 · 商用需授权", "worker", "3 Body Labs"):
        assert text in main.split("<footer")[1] and text not in custom.split("<footer")[1]


@pytest.mark.parametrize("name,mode", [("", "simple"), ("青屿工作室", "simple"), ("青屿工作室", "")])
def test_simple_signup_is_still_only_the_brand_and_forms(runtime, monkeypatch, name, mode):
    from server import site_brand
    _, client = runtime
    monkeypatch.setenv("ROAN_MANUAL_URL", "https://manual.example.org/guide")
    monkeypatch.setattr(site_brand, "_current", site_brand.Brand(name=name, login=mode))
    html = client.get("/admin").text
    assert "loginSimple" in html.split("<head>", 1)[0]
    assert "/admin/img/terminals" not in html and "https://manual.example.org/guide" not in html
    login = html.split('<section id="login"', 1)[1].split("</section>\n\n<div", 1)[0]
    assert '<div class="lgBrand">' in login and (name or "ROAN OS") in login
    assert all(f'id="{form}Form"' in login for form in ("email", "code", "login"))
    assert not any(f'id="{key}"' in login for key in ("loginSignup", "loginRes", "loginFoot", "loginIdeBtns"))
