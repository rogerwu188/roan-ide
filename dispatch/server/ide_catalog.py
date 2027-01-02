"""Public IDE documents. Only explicitly published metadata is available on the download host."""
import json
import re
from html import escape
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from common import deployment
from server import i18n, ide_cloud as api, ide_current, ide_releases

SCHEMA = """
CREATE TABLE IF NOT EXISTS ide_catalog(
 id INTEGER PRIMARY KEY CHECK(id=1), published TEXT NOT NULL, plugins TEXT NOT NULL, blocked TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ide_installs(
 plugin TEXT, member TEXT, installed TEXT NOT NULL, PRIMARY KEY(plugin,member));
"""
CATALOG = "/plugins/catalog.json"
STATS = "/plugins/stats.json"
BLOCKED = "/plugins/kill-list.json"
NEWS = "/whats-new/changelog.json"
PAGE = "/changelog"
PUBLIC = (CATALOG, "/plugins/roan-catalog.json", STATS, BLOCKED, NEWS, PAGE)
SLUG = re.compile("[a-z0-9]+(?:-[a-z0-9]+)*")


def plugin_key(value):
    api.check(isinstance(value, str) and value.count(".") == 1 and
              all(len(x) <= 64 and x not in ("constructor", "prototype") and SLUG.fullmatch(x)
                  for x in value.split(".")))
    return value


def safe_link(value):
    try:
        url = urlsplit(value)
        api.check(url.scheme == "https" and url.hostname and not url.username and not url.password
                  and not url.fragment and not url.query and "\\" not in value)
    except ValueError:
        api.check(False)


def validate(plugins, blocked):
    api.check(isinstance(plugins, list) and len(plugins) <= 1000)
    api.check(isinstance(blocked, list) and len(blocked) <= 4096)
    for row in plugins:
        api.check(isinstance(row, dict))
        plugin_key(row.get("id"))
        source, versions = row.get("source"), row.get("releases")
        api.check(isinstance(source, dict) and source.get("kind") == "git")
        safe_link(api.field(source, "url", 2048))
        api.field(source, "ref", 256)
        if "path" in source:
            path = api.field(source, "path", 1024)
            api.check("\\" not in path and not set(path.split("/")).intersection({"", ".", ".."}))
        api.check(isinstance(versions, list) and 1 <= len(versions) <= 32)
        for item in versions:
            api.check(isinstance(item, dict) and item.get("execution") in
                      ("data", "declarative", "sandboxed-ui", "trusted-worker"))
            api.field(item, "version")
            api.check(re.fullmatch("[0-9a-f]{40}", api.field(item, "commit")) and
                      re.fullmatch("[0-9a-f]{64}", api.field(item, "contentHash")) and
                      re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", api.field(item, "minimumRoan")))
    for row in blocked:
        api.check(isinstance(row, dict) and set(row) <= {"pluginKey", "reason", "advisoryUrl"})
        plugin_key(row.get("pluginKey"))
        api.field(row, "reason", 1024)
        if "advisoryUrl" in row:
            safe_link(api.field(row, "advisoryUrl", 2048))
    api.check(len({x["id"] for x in plugins}) == len(plugins))
    api.check(len({x["pluginKey"] for x in blocked}) == len(blocked))


def settings(s):
    row = s.db and s.db.one("SELECT * FROM ide_catalog WHERE id=1")
    if row:
        return row["published"], json.loads(row["plugins"]), json.loads(row["blocked"])
    return "1970-01-01T00:00:00.000Z", [], []


# Public release summaries from feature/example's ROAN_VERSION changes. No private scheduler receipts.
NOTES = {
    "0.1.49": ("对话集中管理，终端里直接预览网页和文件",
               "所有对话放在一个页面，可以稍后提醒，也可以标为已完成。鼠标停在终端里的网页地址或文件路径上，直接看到预览。首页可以接着打开最近的工作区，侧栏任务可以拖动排序。Markdown 里能插入表格、勾选任务。机器菜单显示负载和内存。"),
    "0.1.43": ("下载大文件不再闪退，底部一直显示个人剩余额度",
               "下载大文件时，连接突然断开也不会退出。底部状态栏一直显示个人剩余额度，管理员显示「不限」。上传时断网，恢复后从断开处接着传，服务器确认收到后才显示 100%。下载时退出，重新打开后可以继续。终端意外退出后能找回之前的输出。推送或拉取失败时，直接显示原因和冲突文件。日志和错误详情会隐藏更多密钥。"),
    "0.1.40": ("大文件下载更快，断网后自动接着下载",
               "大文件分成多段同时下载，网络较差时快得多。下载中断网，恢复后自动接着下载。上传和下载都显示进度、速度和剩余时间，同名文件自动改名。切换对话和查看任务列表也更快。"),
    "0.1.39": ("算力池页能看到 API 通道和订阅账号",
               "算力池页分成 API 通道、订阅账号和终端三部分，每台终端用的是哪一种、有没有登录都写清楚。切换站点后，旧对话会写明属于哪个站点，切回去可以接着聊。"),
    "0.1.37": ("旧对话会自动换成可用的模型",
               "旧对话用的模型下架后，接着问就会自动换一个可用的，并告诉你换成了哪个。Claude 偶尔没有回答就结束时，会自动重新发送一次。没登录时也能看到任务由算力池执行。"),
    "0.1.36": ("对话里能看到剩余额度",
               "管理员分配了额度时，输入框下方显示还剩多少。额度用完，没发出的消息会留着，加额度后可以重新发送。新对话选的模型暂不可用时会自动换一个并说明，菜单在小窗口里也能滚到底。"),
    "0.1.33": ("打开文件夹就能直接和 Claude、GPT 对话",
               "电脑上不用安装 AI，也不用配置账号或 MCP。AI 直接读写本机文件，普通文件夹也可以用。以前的 Claude Code、Codex 和 Orca 会话能查到，也能接着聊。"),
    "0.1.24": ("项目主控支持接手、巡检和交班", "从侧栏新建任务时会留在当前项目。项目没有关联仓库时，也能直接发送任务。"),
    "0.1.23": ("任务图片可以直接预览", "任务卡会显示合并和发布进度。旧对话恢复失败时可以重新发送。"),
    "0.1.21": ("新对话可启用调度工具", "交接时按角色显示对话历史，安装包也提供命令行入口。"),
    "0.1.20": ("回复可以边写边看", "执行步骤折叠在回复文字之间，时间统一显示为 UTC。"),
    "0.1.19": ("任务过程逐步显示", "任务列表会显示提交人和来源，还能只看自己提交的任务。"),
    "0.1.18": ("应用内更新更稳定", "签名核对较慢时仍可在应用内继续更新。"),
    "0.1.17": ("界面支持四种语言", "任务执行时可查看用时、最近动作和更换工位的原因。"),
    "0.1.16": ("自动检查新版本", "手动检查更新时也会显示检查结果。"),
    "0.1.14": ("运行中可连续追加消息和图片", "准备阶段会显示进度，底栏可查看算力池的工位。"),
}

# What the 接入 page's card and the download page say about the IDE (ide_download_page.intro draws both).
LEAD = "打开文件夹就能和 Claude、GPT 对话，电脑上不用装 AI"
FEATURES = (
    ("folder", "打开本机文件夹就能聊，改动直接写进文件"),
    ("ready", "不用配置订阅账号，也不用配置 MCP"),
    ("history", "以前的 Claude Code 和 Codex 会话能接着聊"),
    ("parallel", "Git 项目可同时做多个任务，各用各的工作区"),   # plain folders have no worktree of their own
)
OLDER = 4


def offered(entries, downloads):
    """The notes to show beside these downloads: the newest version offered, then the OLDER ones before it.
    None of the offered versions has notes: nothing. The card in admin.html (ideNotes) follows the same rule."""
    versions = {str(v).lower().removeprefix("v") for v in (
        downloads["version"], (downloads["mac"] or {}).get("version"), (downloads["win"] or {}).get("version")) if v}
    first = next((i for i, entry in enumerate(entries) if entry["version"] in versions), None)
    return [] if first is None else entries[first:first + 1 + OLDER]


def changes(s, request, lang):
    configured = s.ide_downloads_config()
    notes = {v: (i18n.tr(lang, title), i18n.tr(lang, text)) for v, (title, text) in NOTES.items()
             if ide_releases.version_key(v) <= ide_releases.version_key(ide_current.CURRENT_VERSION)}
    # Deployments can include their own versioned release notes with the existing IDE download settings.
    extra = configured.get("releaseNotes")
    if isinstance(extra, list):
        for entry in extra[:100]:
            if not isinstance(entry, dict):
                continue
            version = entry.get("version")
            if not isinstance(version, str) or len(version) > 64 or not ide_releases.VERSION_RE.fullmatch(version):
                continue
            copy = entry.get(lang, entry)
            if isinstance(copy, dict) and all(isinstance(copy.get(k), str) and copy[k].strip()
                                              for k in ("title", "description")):
                notes[version] = (copy["title"][:256], copy["description"][:8192])
    # A mirror never advertises the central download host as the target of its own notes.
    if deployment.IDE_HOST and request.url.hostname == deployment.IDE_HOST and s.primary_site():
        base = "https://" + deployment.IDE_HOST
    else:
        base = api.origin(s, request)
    return [dict(version=v, title=notes[v][0], description=notes[v][1],
                 releaseNotesUrl=base + "/v1/changelog#v" + v)
            for v in sorted(notes, key=ide_releases.version_key, reverse=True)]


def page(lang, entries):
    title = escape(i18n.tr(lang, "ROAN IDE 更新日志"))
    items = "".join(f'<article id="v{e["version"]}"><small>ROAN IDE {e["version"]}</small>'
                    f'<h2>{escape(e["title"])}</h2><p>{escape(e["description"])}</p></article>' for e in entries)
    return HTMLResponse(f"""<!doctype html><html lang="{lang}"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><style>
body{{margin:40px auto;padding:0 22px;max-width:680px;font:16px/1.6 system-ui;color:#152642}}
h1{{font-size:1.8em}}h2{{margin:.3em 0;font-size:1.2em}}p{{margin:0;white-space:pre-wrap;overflow-wrap:anywhere}}
article{{padding:22px 0;border-top:1px solid #dfe4ec}}small{{color:#315bb7;font-weight:600}}
article:target{{border-top-color:#315bb7;background:#f6f9ff}}</style><main><h1>{title}</h1>{items}</main></html>""",
                        headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"})


def public(s):
    def document(request: Request):
        path = request.url.path.removeprefix("/v1")
        if path in (NEWS, PAGE):
            lang = i18n.known(request.headers.get("x-ar-lang")) or s.browser_language(request)
            entries = changes(s, request, lang)
            res = page(lang, entries) if path == PAGE else JSONResponse(entries)
            res.headers["Vary"] = "Accept-Language, X-AR-Lang"
        elif path == STATS:
            rows = s.db.all("""SELECT plugin,count(*) n,max(installed) latest FROM ide_installs
                            GROUP BY plugin ORDER BY plugin LIMIT 10000""") if s.db else []
            res = JSONResponse(dict(schemaVersion=1, generatedAt=max((x["latest"] for x in rows), default=None),
                                    plugins={x["plugin"]: {"installs": x["n"]} for x in rows}))
        else:
            date, plugins, blocked = settings(s)
            if path == BLOCKED:
                res = JSONResponse(dict(version=1, generatedAt=date, plugins=blocked))
            else:
                res = JSONResponse(dict(catalogVersion=2, owner="roan", name="ROAN IDE", plugins=plugins))
        res.headers["Cache-Control"] = "no-cache"
        res.headers["X-Content-Type-Options"] = "nosniff"
        return res

    return [Route(prefix + path, document, methods=["GET"]) for path in PUBLIC for prefix in ("", "/v1")]


def router(s):
    r = APIRouter(route_class=api.PrivateRoute)

    @r.put("/v1/admin/ide-plugins", dependencies=[Depends(s.admin_auth)])
    async def publish(request: Request):
        data = api.parse(await api.bounded(request, 2 * api.MIB))
        plugins, blocked = data.get("plugins"), data.get("blocked")
        validate(plugins, blocked)
        s.db.run("INSERT OR REPLACE INTO ide_catalog VALUES(1,?,?,?)", s.now(),
                 json.dumps(plugins, ensure_ascii=False), json.dumps(blocked, ensure_ascii=False))
        return {"ok": True}

    @r.post("/v1/plugins/installs")
    def install(who=Depends(api.member(s)), data=Depends(api.body)):
        key = plugin_key(data.get("pluginKey"))
        with s.db.conn.transaction():
            _, plugins, blocked = settings(s)
            api.check(any(x["id"] == key for x in plugins) and not any(x["pluginKey"] == key for x in blocked),
                      404, "plugin_not_found")
            s.db.run("INSERT OR IGNORE INTO ide_installs VALUES(?,?,?)", key, who["uid"], s.now())
        return {"ok": True}

    return r
