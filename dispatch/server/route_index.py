"""Which of the site's several hundred routes can match a path at all, by its first fixed parts.

FastAPI tries one route after another, a regular expression each. Here it tries, in the same order and by the same code,
only those whose fixed beginning is that of the path. 404, 405 and the redirect for a slash too many stay its own."""
import copy

from starlette.routing import get_route_path

HEALTH = "/healthz"


def _fixed(path):
    """/w/tasks/{task_id}/append -> ("w", "tasks")"""
    out = []
    for part in path.strip("/").split("/"):
        if "{" in part or not part:
            break
        out.append(part)
    return tuple(out)


def beginnings(route):
    """The fixed beginnings of all paths this route or included router answers. (): any path."""
    try:
        if hasattr(route, "effective_route_contexts"):
            found = {_fixed((c.starlette_route or c).path) for c in route.effective_route_contexts()}
            return found or {()}
        return {_fixed(route.path)}
    except (AttributeError, TypeError):
        return {()}


class RouteIndex:
    """ASGI, in the place of router.app."""
    def __init__(self, router):
        self.router, self.size = router, -1

    def build(self):
        routes = list(self.router.routes)
        starts = [beginnings(r) for r in routes]
        tree = {}
        for start in set().union(*starts):
            node = tree
            for part in start:
                node = node.setdefault(part, {})
        self.tree, self.starts, self.routes, self.views, self.size = tree, starts, routes, {}, len(routes)

    def view(self, path):
        if len(self.router.routes) != self.size:
            self.build()
        # The longest beginning any route has in common with the path. A route with a longer one cannot match.
        node, walked = self.tree, []
        for part in path.strip("/").split("/"):
            node = node.get(part)
            if node is None:
                break
            walked.append(part)
        walked = tuple(walked)
        found = self.views.get(walked)
        if found is None:
            found = copy.copy(self.router)
            found.routes = [r for r, starts in zip(self.routes, self.starts)
                            if any(walked[:len(s)] == s for s in starts)]
            self.views[walked] = found
        return found

    def health(self):
        """/healthz alone. A release waits for its first answer, which must not wait for all routes to be prepared."""
        found = copy.copy(self.router)
        found.routes = [r for r in self.router.routes if getattr(r, "path", None) == HEALTH]
        return found

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.router.app(scope, receive, send)
        scope.setdefault("router", self.router)
        path = get_route_path(scope)
        if path == HEALTH and self.size < 0:
            return await self.health().app(scope, receive, send)
        await self.view(path).app(scope, receive, send)


def install(app):
    app.router.middleware_stack = RouteIndex(app.router)
