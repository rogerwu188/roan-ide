"""Keep FastAPI's matching order, including partial matches and slash redirects.
Until the complete index is available, requests use a linear scan."""
import asyncio
import copy
import logging
import threading
import time
from functools import lru_cache

from fastapi.routing import APIRoute
from starlette.routing import Route, WebSocketRoute, compile_path, get_route_path

from server import background


def _fixed(path):
    out = []
    for part in path.strip("/").split("/"):
        if "{" in part or not part:
            break
        out.append(part)
    return tuple(out)


def _included(route):
    # Earlier FastAPI versions have already flattened their includes.
    return hasattr(route, "original_router") and hasattr(route, "include_context")


@lru_cache(maxsize=512)
def _pattern(path):
    return compile_path(path)[0]


def _linear(routes, paths, prefix=None):
    """FastAPI 0.167 resolves an entire include under one lock on its first
    matches(). Give it a private branch containing just the possible matches.
    Never touch the builder's lock. Keep unknown/custom matchers and mounts.
    FastAPI still decides methods, dependencies, form limits and dispatch.
    """
    for route in routes:
        if _included(route):
            child = route.original_router
            possible = list(_linear(child.routes, paths, (prefix or "") + route.include_context.prefix))
            if possible or getattr(child, "_low_priority_routes", ()):
                local = copy.copy(child)
                local.routes = possible
                yield type(route)(original_router=local, include_context=route.include_context)
        elif prefix is not None and type(route).matches in (APIRoute.matches, Route.matches, WebSocketRoute.matches):
            pattern = _pattern(prefix + route.path) if prefix else route.path_regex
            if any(pattern.match(path) for path in paths):
                yield route
        else:
            yield route


def _scan(router, scope):
    path = get_route_path(scope)
    paths = [path]
    if scope["type"] == "http" and router.redirect_slashes and path != "/":
        other = scope["path"].rstrip("/") if path.endswith("/") else scope["path"] + "/"
        paths.append(get_route_path(dict(scope, path=other)))
    view = copy.copy(router)
    # Leave ordinary routes in their original order. Only included branches
    # need protection from an eager full traversal on the request thread.
    view.routes = list(_linear(router.routes, paths))
    return view


def _resolve(branch, checkpoint):
    """Pace *inside* an include. FastAPI builds the whole list before the
    first yield of effective_route_contexts(). Only wrap a private, unpublished
    instance, never a FastAPI class or a branch visible to another request.
    """
    create = branch._build_effective_context

    def one(route):
        checkpoint()
        return create(route)

    branch._build_effective_context = one
    try:
        for child in branch.effective_candidates():
            if _included(child):
                _resolve(child, checkpoint)
    finally:
        del branch._build_effective_context


def beginnings(route):
    """The fixed beginnings of all paths this route or included router answers. (): any path."""
    try:
        if hasattr(route, "effective_route_contexts"):
            if route.effective_low_priority_routes():
                return {()}
            found = {_fixed((c.starlette_route or c).path) for c in route.effective_route_contexts()}
            return found or {()}
        return {_fixed(route.path)}
    except (AttributeError, TypeError):
        return {()}


def _version(router):
    version = getattr(router, "_get_routes_version", None)
    return id(router.routes), len(router.routes), version() if version else None


class _Snapshot:
    def __init__(self, router, checkpoint):
        self.version = _version(router)
        self.routes, self.starts, self.tree, self.views = [], [], {}, {}
        for route in list(router.routes):
            checkpoint()
            if _included(route):
                route = type(route)(original_router=route.original_router, include_context=route.include_context)
                _resolve(route, checkpoint)
            starts = beginnings(route)
            self.routes.append(route)
            self.starts.append(starts)
            for start in starts:
                node = self.tree
                for part in start:
                    node = node.setdefault(part, {})

    def view(self, router, path):
        node, walked = self.tree, []
        for part in path.strip("/").split("/"):
            node = node.get(part)
            if node is None:
                break
            walked.append(part)
        walked = tuple(walked)
        found = self.views.get(walked)
        if found is None:
            found = copy.copy(router)
            found.routes = [r for r, starts in zip(self.routes, self.starts)
                            if any(walked[:len(s)] == s for s in starts)]
            self.views[walked] = found
        return found


class RouteIndex:
    def __init__(self, router):
        self.router = router
        self.snapshot = None

    def build(self, stop=None):
        budget = time.thread_time() + .002

        def checkpoint():
            nonlocal budget
            if stop is None:
                return
            if stop.is_set():
                raise asyncio.CancelledError
            if time.thread_time() >= budget:
                if stop.wait(.035):
                    raise asyncio.CancelledError
                budget = time.thread_time() + .002

        ready = _Snapshot(self.router, checkpoint)
        if ready.version == _version(self.router) and not (stop and stop.is_set()):
            self.snapshot = ready

    async def prepare(self):
        stop = threading.Event()
        try:
            # Give the first burst of requests priority even under a CPU quota.
            await asyncio.sleep(3)
            await background.run(self.build, stop)
        except Exception:
            logging.getLogger(__name__).exception("Route index unavailable, keeping linear routing")
        finally:
            stop.set()

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.router.app(scope, receive, send)
        scope.setdefault("router", self.router)
        current = self.snapshot
        if current is None or current.version != _version(self.router):
            view = _scan(self.router, scope)
        else:
            view = current.view(self.router, get_route_path(scope))
        await view.app(scope, receive, send)


def install(app):
    app.router.middleware_stack = RouteIndex(app.router)
