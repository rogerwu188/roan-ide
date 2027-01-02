"""Web entry points for the customer installation and the primary's download guide."""
import json
from html import escape
from pathlib import Path

from fastapi import Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from common import config
from server import home, i18n
from server import self_host_release

STATIC = Path(__file__).parent / "static"


def enabled():
    return self_host_release.on() and not config.self_managed()


def admin_mode(primary):
    if config.self_managed():
        return "standalone" if config.standalone() else "self"
    return "off"


def first_run(db):
    return (config.self_managed() and not config.standalone() and not db.plan.site
            and not db.one("SELECT 1 FROM members WHERE role='admin' LIMIT 1"))


def page(name, lang):
    source = (STATIC / name).read_text(encoding="utf-8")
    options = "".join(f'<option value="{key}"{" selected" if key == lang else ""}>{label}</option>'
                      for key, label in home.NAMES.items())
    return (i18n.page(source, lang).replace("__LANGUAGES__", options)
            .replace("__SELF_CSS__", (STATIC / "self-host.css").read_text(encoding="utf-8")))


def guide(lang):
    # The package publisher supplies these together. Do not guess commands or publish dead links.
    release = self_host_release.values()
    if not all(release.values()) or not all(self_host_release.web(release[key]) for key in ("PACKAGE", "SOURCE")):
        raise HTTPException(404)
    result = page("self-host.html", lang)
    for key, value in release.items():
        result = result.replace(f"__{key}__", escape(value))
    return result


def setup(app, request):
    return HTMLResponse(page("self-setup.html", app.browser_language(request)), headers=app.ADMIN_HEADERS)


def mount(app):
    if config.standalone():
        from server import self_host_switch
        self_host_switch.customer_routes(app)

    @app.app.get("/self-host", include_in_schema=False)
    def downloads(request: Request):
        if not enabled() or not app.public_site(request):
            raise HTTPException(404)
        return HTMLResponse(guide(app.browser_language(request)), headers=app.ADMIN_HEADERS)

    @app.app.get("/setup", include_in_schema=False)
    def welcome(request: Request):
        if not first_run(app.db):
            raise HTTPException(404)
        return setup(app, request)

    def reports(cursor=None, grouped=False):
        if not config.self_managed():
            raise HTTPException(404)
        link = app.db.plan.link
        if link:
            log = link.reports
        elif app.db.plan.moved and self_host_release.on():
            from server.migration_billing import REPORTS
            log = REPORTS
        else:
            return []
        if grouped:
            return log.groups(cursor)
        items = log.items(cursor)
        if not self_host_release.on():
            return [{k: v for k, v in item.items() if k != "name"} for item in items]
        return items

    @app.app.get("/v1/settings/self-site/messages", dependencies=[Depends(app.admin_auth)])
    def messages(response: Response, cursor: int | None = None, grouped: bool = False):
        response.headers["Cache-Control"] = "private, no-store"
        grouped = grouped and self_host_release.on()
        items = reports(cursor, grouped)
        page = items[:20]
        if grouped:
            response.headers["Vary"] = "X-AR-Lang"
            for item in page:
                item["label"] = i18n.tr(i18n.asked.get(), item["name"])
        return dict(grouped=grouped, items=page, next=items[19]["id"] if len(items) > 20 else None)

    @app.app.get("/v1/settings/self-site/messages/export", dependencies=[Depends(app.admin_auth)])
    def export_messages():
        lines = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in reports())
        return Response(lines, media_type="application/x-ndjson",
                        headers={"Cache-Control": "private, no-store",
                                 "Content-Disposition": 'attachment; filename="messages.jsonl"'})

    @app.app.get("/v1/settings/self-site", dependencies=[Depends(app.admin_auth)])
    async def overview(response: Response):
        if not config.self_managed():
            raise HTTPException(404)
        response.headers["Cache-Control"] = "private, no-store"
        db = app.db
        grant = db.plan.cached or {}
        admins = db.all("SELECT email FROM members WHERE project=? AND role='admin' ORDER BY email", app.project())
        attachments = await app.attachment_settings_view(show_local_path=True)
        info = dict(version=app.releases.display(app.current_version()["version"]),
                    database=str(db.path), export_cli=True, storage=attachments.get("storage"), admins=[row["email"] for row in admins],
                    last_seen=getattr(db.plan, "last_seen", None),
                    license=dict(holder=grant.get("holder") or grant.get("hostname") or grant.get("site"),
                                 quantity=grant.get("quantity"), until=grant.get("until")))
        if config.standalone():
            info.pop("license")
            info.pop("last_seen")
            info.update(standalone=True, hostname=config.get("AGENT_RUNTIME_PUBLIC_HOST"))
        return info
