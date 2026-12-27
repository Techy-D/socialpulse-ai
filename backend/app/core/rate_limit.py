"""Lightweight per-process API rate limiting."""

import re
from threading import Lock
from time import monotonic

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.config import settings

_ID_SEGMENT = re.compile(
    r"(?<=/)(?:[0-9a-fA-F]{8}-?(?:[0-9a-fA-F]{4}-?){3}[0-9a-fA-F]{12}|\d+)(?=/|$)"
)
_WINDOW_SECONDS = 60


class ApiRateLimitMiddleware(BaseHTTPMiddleware):
    """Fixed-window limits per client IP: one per route shape and one overall.

    IDs in the path are collapsed, so changing an ID gives no new allowance.
    The overall limit covers other variable segments, such as a topic name.
    Counters are process-local. Use a shared store for multi-worker deployments.
    Behind a proxy, run uvicorn with --proxy-headers and --forwarded-allow-ips so
    that ``request.client`` is the real client. Headers are never trusted here.
    """

    def __init__(self, app):
        super().__init__(app)
        self._windows: dict[tuple[str, str], tuple[float, int]] = {}
        self._lock = Lock()

    async def dispatch(self, request: Request, call_next):
        if not request.url.path.startswith("/api/v1/") or request.method == "OPTIONS":
            return await call_next(request)

        client_ip = request.client.host if request.client else "unknown"
        limits = (
            (
                (client_ip, _ID_SEGMENT.sub("{id}", request.url.path)),
                settings.rate_limit_requests_per_minute,
            ),
            ((client_ip, "*"), settings.rate_limit_ip_requests_per_minute),
        )
        now = monotonic()

        with self._lock:
            updates = {}
            for key, max_requests in limits:
                window_start, count = self._windows.get(key, (now, 0))
                if now - window_start >= _WINDOW_SECONDS:
                    window_start, count = now, 0
                if count >= max_requests:
                    retry_after = max(1, int(_WINDOW_SECONDS - (now - window_start)))
                    return JSONResponse(
                        status_code=429,
                        content={"detail": "Rate limit exceeded. Try again later."},
                        headers={"Retry-After": str(retry_after)},
                    )
                updates[key] = (window_start, count + 1)
            self._windows.update(updates)

            # Keep the in-memory counter map bounded.
            if len(self._windows) > 10000:
                self._windows = {
                    entry_key: entry
                    for entry_key, entry in self._windows.items()
                    if now - entry[0] < _WINDOW_SECONDS
                }

        return await call_next(request)
