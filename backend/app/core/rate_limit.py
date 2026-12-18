
"""Lightweight per-process API rate limiting."""

from threading import Lock
from time import monotonic

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.config import settings


class ApiRateLimitMiddleware(BaseHTTPMiddleware):
    """Apply a fixed-window limit per client IP and API path.

    Counters are process-local. Use a shared store for multi-worker deployments.
    """

    def __init__(self, app):
        super().__init__(app)
        self._windows: dict[tuple[str, str], tuple[float, int]] = {}
        self._lock = Lock()

    async def dispatch(self, request: Request, call_next):
        if (
            not request.url.path.startswith("/api/v1/")
            or request.method == "OPTIONS"
        ):
            return await call_next(request)

        client_ip = request.client.host if request.client else "unknown"
        key = (client_ip, request.url.path)
        now = monotonic()
        window_seconds = 60
        max_requests = settings.rate_limit_requests_per_minute

        with self._lock:
            window_start, count = self._windows.get(key, (now, 0))

            if now - window_start >= window_seconds:
                window_start, count = now, 0

            if count >= max_requests:
                retry_after = max(
                    1,
                    int(window_seconds - (now - window_start)),
                )
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Rate limit exceeded. Try again later."},
                    headers={"Retry-After": str(retry_after)},
                )

            self._windows[key] = (window_start, count + 1)

            # Keep the in-memory counter map bounded.
            if len(self._windows) > 10000:
                self._windows = {
                    entry_key: entry
                    for entry_key, entry in self._windows.items()
                    if now - entry[0] < window_seconds
                }

        return await call_next(request)
