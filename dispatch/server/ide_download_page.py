"""Manual downloads for IDE builds that open the JSON endpoint in a browser."""
import re
from html import escape
from urllib.parse import urlsplit

from starlette.datastructures import Headers

from server import ide_catalog, ide_current, login_links

VARY = "Accept, Sec-Fetch-Mode, Sec-Fetch-Dest, X-Requested-With"
PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


# The Mac signature notice applies to the temporarily signed trial packages of these releases only (0.1.11 and later are notarized).
_TRIAL_VERSIONS = ("0.1.6", "0.1.7", "0.1.8")
_MAC_INSTALL = """<section class="install" id="mac-install" aria-labelledby="install-title">
<header><h2 id="install-title">Mac 首次打开</h2>
<a href="https://support.apple.com/zh-cn/guide/mac-help/mh40616/mac">Apple 官方帮助</a></header>
<p>ROAN IDE {version} 试用版使用临时签名，尚未获 Apple 公证。</p>
<ol>
<li>将应用拖入「应用程序」后打开。</li>
<li>若提示「Apple 无法验证」，请选择<b>「完成」</b>。</li>
<li>仅在确认安装包来自 ROAN 官方并信任该来源时，依次打开
<em><svg role="img" aria-label="苹果菜单" viewBox="0 0 24 24" width="14" height="14" fill="currentColor">
<title></title>
<path d="M17 1c.1 2.5-1.9 5-4.6 5 .1-2.4 2-4.7 4.6-5ZM20.8 8.5c-4.2 2.6-3.1 7.5.6 9-1 2.6-3.1 5.7-5.2 5.5-1.5-.1-2.3-1-4-1s-2.7 1-4.1 1C5.6 23 2 17 2.6 12c.4-3.5 3-5.8 6-5.8 1.5 0 2.8 1 4.1 1 1.1 0 2.7-1.1 4.3-1.1 1.9 0 3.3.9 4.4 2.4Z"/>
</svg> → 系统设置 → 隐私与安全性 → 安全性</em>
找到 ROAN IDE，选择<b>「仍要打开」</b>，按提示确认。若未显示该选项，请重新打开应用。</li>
</ol>
<p>若提示应用含恶意软件、将损坏电脑或文件损坏，或来源存疑，<b>请停止安装并联系支持。</b></p>
</section>"""


def mac_install(version: str) -> str:
    """The Mac first-open notice for one official trial release."""
    return _MAC_INSTALL.replace("{version}", version)


def trial_mac_version(arm_url: str | None, intel_url: str | None = None) -> str | None:
    """The one official trial release whose Mac packages are shown on this page, or None.
    A partial link matches its release; mixed releases (or custom / non-official addresses) match none."""
    found = set()
    for version in _TRIAL_VERSIONS:
        if arm_url == ide_current.official_url(version, ide_current.LINKS["mac", "url"]):
            found.add(version)
        if intel_url == ide_current.official_url(version, ide_current.LINKS["mac", "x64_url"]):
            found.add(version)
    return found.pop() if len(found) == 1 else None


def has_trial_mac(arm_url: str | None, intel_url: str | None = None) -> bool:
    """Match only the official package for each Mac link shown on this page."""
    return trial_mac_version(arm_url, intel_url) is not None


def is_navigation(headers: Headers) -> bool:
    # Require positive evidence of a top-level navigation. Accept alone is also sent by fetch.
    if (headers.getlist("sec-fetch-mode") != ["navigate"]
            or headers.getlist("sec-fetch-dest") != ["document"] or "x-requested-with" in headers):
        return False
    html = False
    for item in ",".join(headers.getlist("accept")).lower().split(","):
        media, *params = (part.strip() for part in item.split(";"))
        if media in ("application/json", "text/json") or media.endswith("+json"):
            return False
        if media == "text/html":
            for param in params:
                name, _, value = param.partition("=")
                if name.strip() == "q":
                    q = value.strip()
                    if not re.fullmatch(r"0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?", q) or float(q) == 0:
                        return False
            html = True
    return html


def _safe_url(url: str | None) -> bool:
    # The legacy JSON validator accepts userinfo, invalid ports and browser-normalized backslashes.
    if not url or re.search(r'[\s\x00-\x1f\x7f-\x9f\\<>"\ud800-\udfff]', url):
        return False
    try:
        parts = urlsplit(url)
        return (parts.scheme in ("http", "https") and bool(parts.hostname)
                and parts.username is None and parts.port != 0
                and not re.search(r"[%^|]", parts.netloc))
    except ValueError:
        return False


def _version(value: str) -> str:
    # JSON can contain isolated surrogate escapes, which cannot be encoded as UTF-8.
    return escape(re.sub(r"[\ud800-\udfff]", "�", value))


# Our own line drawings, in the style of the 接入 page's icons (24 x 24, 1.7 stroke).
_ICONS = {
    "folder": "M3 7a2 2 0 0 1 2-2h4l2 2.5h8a2 2 0 0 1 2 2V17a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2zM8 13.5h8",
    "ready": "M12 3a9 9 0 1 1 0 18 9 9 0 0 1 0-18zM8 12.2l2.8 2.8L16 9.5",
    "history": "M4 4.5V9.5h5M4.5 9.5A8.5 8.5 0 1 1 3.5 13M12 8v4.5l3 2",
    "parallel": "M5 4h3a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zM16 4h3a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-3a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z",
}
INTRO_MARK = "<!-- IDE_INTRO -->"   # in admin.html, <template id="wbIdeIntro">


def intro() -> str:
    """The one line and the short features, the same on the download page and in the 接入 page's card."""
    items = "".join(
        '<li><svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.7" '
        f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="{_ICONS[icon]}"/></svg>'
        f"<span>{escape(text)}</span></li>" for icon, text in ide_catalog.FEATURES)
    return f'<p class="ideLead">{escape(ide_catalog.LEAD)}</p><ul class="ideFeats">{items}</ul>'


def _notes(entries: list) -> str:
    """更新内容, folded: the newest offered version, the ones before it, and this site's own full list."""
    if not entries:
        return ""
    def head(entry):
        return f'<b>v{_version(entry["version"])}</b> <span>{_version(entry["title"])}</span>'
    latest, *older = entries
    rows = "".join(f'<details><summary>{head(e)}</summary><p>{_version(e["description"])}</p></details>' for e in older)
    return (f'<details class="news"><summary><strong>更新内容</strong> {head(latest)}</summary>'
            f'<p>{_version(latest["description"])}</p>{rows}<p><a href="/v1/changelog">查看全部更新</a></p></details>')


def render(downloads: dict, *, notes=()) -> str:
    mac, win = downloads["mac"] or {}, downloads["win"] or {}
    options = (
        ("Mac · Apple 芯片", mac.get("url"), mac.get("version")),
        ("Mac · Intel", mac.get("x64_url"), mac.get("version")),
        ("Windows", win.get("url"), win.get("version")),
    )
    version = downloads["version"]
    current = f"当前版本 {_version(version)}" if version else "版本信息暂未提供"
    # Mac and Windows on different releases: every button names its own version, not only the differing one.
    split = bool(mac.get("version") and win.get("version") and mac["version"] != win["version"])
    rows = []
    available = False
    for label, url, release in options:
        if _safe_url(url):
            available = True
            detail = f"<small>版本 {_version(release)}</small>" if release and (split or release != version) else ""
            rows.append(f'<a href="{escape(url)}"><span>{label}{detail}</span><b>下载 ↓</b></a>')
        else:
            rows.append(f'<div><span>{label}</span>暂不可用</div>')
    news = _notes(ide_catalog.offered(notes, downloads)) if available else ""
    if not available:
        current = "暂无可用下载，请联系管理员"
    trial_mac = trial_mac_version(mac.get("url"), mac.get("x64_url"))
    install = mac_install(trial_mac) if trial_mac else ""
    source = login_links.ide_source_html()
    source = f'<p class="source">{source}</p>' if source else ""
    return f"""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>下载 ROAN IDE</title>
<style>
* {{box-sizing:border-box}}
body {{margin:0;min-height:100vh;display:grid;place-items:center;padding:16px;background:#f1f5fb;
 color:#152642;font:16px/1.6 system-ui,"PingFang SC","Microsoft YaHei",sans-serif}}
main {{width:min(100%,480px);min-width:0;padding:clamp(20px,6vw,40px);background:white;
 border:1px solid #dfe6f1;border-radius:24px;box-shadow:0 16px 48px #18366b0d;overflow-wrap:anywhere}}
h1 {{margin:0;font-size:28px;letter-spacing:-.6px}}
p,small {{display:block;margin:4px 0 24px;color:#526580;font-size:14px}}
.release {{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:4px 12px}}
.source {{margin:14px 0 0}}
.ideSrc {{display:inline-flex;align-items:center;flex-wrap:wrap;gap:6px;color:#174fbc;text-underline-offset:3px;border-radius:6px}}
.ideSrc svg {{flex:none}}
.ideSrc span {{font-size:14px}}
.ideLic {{display:inline;font-size:12px}}
main > a,main > div {{display:flex;align-items:center;justify-content:space-between;gap:8px;min-height:62px;
 padding:12px 16px;border-radius:12px;margin-top:10px;background:#f2f4f8;color:#596980;font-size:14px}}
main > a {{text-decoration:none;color:#174fbc;background:#edf4ff}}
a:hover,a:focus-visible {{background:#dceaff;outline:2px solid #316be0}}
span {{font-size:16px;font-weight:600}}
small {{margin:0;font-weight:400}}
main > a b,.install li b {{white-space:nowrap}}
.install {{margin-top:22px;font-size:14px;scroll-margin-top:16px}}
.install header {{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:4px 12px}}
.install h2 {{margin:0;font-size:18px}}
.install header a {{font-size:13px;text-underline-offset:3px;color:#174fbc}}
.install p {{margin:4px 0 0}}
.install ol {{margin:12px 0;padding-left:1.5em}}
.install li + li {{margin-top:6px}}
.install li::marker {{color:#174fbc;font-weight:600}}
.install em {{display:block;margin:4px 0;font-style:normal;font-weight:600}}
.install p:last-child {{padding:10px 12px;border-radius:10px;background:#fff6e8;color:#793e13}}
.ideLead {{margin:0 0 16px;color:#152642;font-size:15px}}
.ideFeats {{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px 16px;margin:0 0 20px;padding:0;list-style:none}}
.ideFeats li {{display:flex;gap:8px;font-size:14px;line-height:1.5}}
.ideFeats svg {{flex:none;color:#174fbc}}
.ideFeats span,.news span {{font-size:inherit;font-weight:400}}
@media (max-width:480px) {{.ideFeats {{grid-template-columns:minmax(0,1fr)}}}}
.news {{margin-top:18px;border-top:1px solid #e3eaf4;padding-top:12px;font-size:14px}}
.news summary {{padding:6px 0;cursor:pointer}}
.news summary:focus-visible {{outline:2px solid #316be0;border-radius:6px}}
.news b {{font-weight:600;font-variant-numeric:tabular-nums}}
.news strong {{display:inline;margin:0 4px 0 0}}
.news p {{margin:2px 0 8px;white-space:pre-wrap}}
.news details {{border-top:1px solid #e3eaf4}}
.news a {{color:#174fbc;text-underline-offset:3px}}
aside {{margin-top:26px;border-top:1px solid #e3eaf4;padding-top:20px;font-size:14px;color:#526580}}
strong {{display:block;margin-bottom:6px;color:#152642}}
</style></head>
<body><main>
<h1>下载 ROAN IDE</h1><p class="release">{current}</p>
{intro()}
{"".join(rows)}
{source}
{news}
{install}
<aside><strong>Mac 版本选择</strong>
在苹果菜单中打开「关于本机」。Apple M 系列芯片请选择 Apple 芯片版，Intel 处理器请选择 Intel 版。</aside>
</main></body></html>"""
