"""Private mirror balance page. Refresh the bound observation with one authorized read."""
import asyncio
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException

from server import settlement_balance, site_models, site_identity as sites
from server.settlement_admission import PageAccessLost


_PRIVATE = {"Cache-Control": "private, no-store"}
_ERRORS = {400: "INVALID_BALANCE_REQUEST", 401: "UNAUTHORIZED", 403: "FORBIDDEN",
           503: "BALANCE_UNAVAILABLE"}


class _PrivateRoute(APIRoute):
    """Cover method errors and dependency failures before the endpoint runs."""

    async def handle(self, scope, receive, send):
        if scope["method"] not in self.methods:
            raise HTTPException(405, {"error_code": "METHOD_NOT_ALLOWED"}, headers={**_PRIVATE, "Allow": "GET"})
        await super().handle(scope, receive, send)

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def private(request):
            try:
                return await handle(request)
            except StarletteHTTPException as exc:
                status = exc.status_code if exc.status_code in _ERRORS else 503
            except RequestValidationError:
                status = 400
            except Exception:
                status = 503
            raise HTTPException(status, {"error_code": _ERRORS[status]}, headers=_PRIVATE) from None

        return private


async def _empty_request(request: Request):
    if request.scope["query_string"]:
        raise HTTPException(400)
    async for chunk in request.stream():
        if chunk:
            raise HTTPException(400)


def _identity(app, request, user):
    if not user:
        raise PageAccessLost(401)
    email = user.get("email")
    member = getattr(request.state, "access_member", None)
    if (user.get("via") != "session" or user.get("role") != "admin"
            or type(member) is not str or not member.strip()
            or type(email) is not str or len(email) > 254 or not re.fullmatch(app.EMAIL_RE, email)):
        raise PageAccessLost(403)
    return email, member


def _public(result):
    # sync verifies the wire identity, sign and exact decimal text. Keep its
    # public fields explicit here so no relay metadata can reach the page.
    status = result.get("status") if type(result) is dict else None
    if status in ("positive", "zero", "negative") and type(result.get("remaining")) is str:
        return dict(status=status, remaining=result["remaining"])
    return dict(status="disabled" if status == "disabled" else "unknown")


def router(app) -> APIRouter:
    routes = APIRouter(route_class=_PrivateRoute)

    async def pin(request: Request):
        # Capture the deployment before auth can yield to another request.
        db = app.db
        return (db, db.conn, db.settlement_site, getattr(db, "settlement_admission", None),
                app.PRIMARY_HOST, app.project(), request.cookies.get(app.SESSION_COOKIE))

    @routes.get("/v1/stats/usage/reconciliation/balance")
    async def balance(request: Request, binding=Depends(pin), user=Depends(app.admin_auth), _=Depends(_empty_request)):
        db, conn, site, observer, primary, project, token = binding
        email, member = _identity(app, request, user)
        if not token or "authorization" in request.headers or "x-api-key" in request.headers:
            raise HTTPException(403)

        def pinned():
            return (app.db is db and db.conn is conn and db.settlement_site is site
                    and getattr(db, "settlement_admission", None) is observer
                    and app.PRIMARY_HOST == primary and app.project() == project)

        def check():
            if (not pinned() or type(site) is not sites.Site or site.name == "main"
                    or app.primary_site() or sites.local_site(primary) != site):
                raise HTTPException(403)
            current = app.session_user(request)
            # Require the origin even when the caller disappeared. One fresh
            # snapshot distinguishes a missing deployment from lost user access.
            row = db.one("""SELECT s.expires_at, m.instance_id FROM internal_origin o
                            LEFT JOIN sessions_web s ON s.token_hash=? AND s.project=? AND s.email=?
                            LEFT JOIN members m ON m.project=s.project AND m.email=s.email
                              AND m.role='admin' AND m.instance_id=?
                            WHERE o.primary_site=0 AND o.owner=?""",
                         app.token_hash(token), project, email, member, site_models.owner(site))
            if not row or not pinned():
                raise HTTPException(403)
            if (request.cookies.get(app.SESSION_COOKIE) != token
                    or _identity(app, request, current) != (email, member) or row["instance_id"] != member):
                raise PageAccessLost(403)
            if not app.utc_provably_before(app.now(), row["expires_at"]):
                raise PageAccessLost(401)

        # No DB snapshot spans the relay. Authentication and SQLite checks
        # stay off the event loop, including the pre-publication recheck.
        await asyncio.to_thread(check)
        if observer is None:
            result = await asyncio.to_thread(settlement_balance.sync, db, primary)
            await asyncio.to_thread(check)
        else:
            await observer.sync(verify=check)
            result = observer.public(db)
        if not pinned():
            raise HTTPException(403)
        return JSONResponse(_public(result), headers=_PRIVATE)

    return routes
