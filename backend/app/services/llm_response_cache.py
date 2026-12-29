"""Workspace-scoped, best-effort cache for successful LLM responses.

All cache operations are synchronous; async callers should use
``asyncio.to_thread``. Prompts are only hashed, never stored, and logs carry
the operation name and error type only.
"""

import hashlib
import json
import logging
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel

logger = logging.getLogger(__name__)

# Bump to invalidate all entries, e.g. after changing the router's model mapping.
KEY_VERSION = 1
TABLE_NAME = "llm_response_cache"
DEFAULT_TTL_SECONDS = 3600
MIN_TTL_SECONDS = 1
MAX_TTL_SECONDS = 7 * 24 * 3600
MAX_CONTENT_CHARS = 200_000

_CACHE_KEY_PATTERN = re.compile(r"[0-9a-fA-F]{64}")
_TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")
_RESPONSE_FIELDS = ("content", "provider", "model", *_TOKEN_FIELDS)

Clock = Callable[[], datetime]


@dataclass(frozen=True)
class CachedLLMResponse:
    """A cacheable response.

    Construction does not validate, so building one can never break
    generation. Both backends validate on write, and the Supabase backend
    also validates on read.
    """

    content: str = field(repr=False)
    provider: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class LLMResponseCache(Protocol):
    """Implementations must not raise from any of these methods."""

    def get(self, workspace_id: str | UUID, cache_key: str) -> CachedLLMResponse | None: ...

    def set(
        self,
        workspace_id: str | UUID,
        cache_key: str,
        response: CachedLLMResponse,
        *,
        task: str,
        prompt_version: str,
        ttl_seconds: int | None = None,
    ) -> None: ...

    def delete(self, workspace_id: str | UUID, cache_key: str) -> None: ...


def build_cache_key(
    *,
    messages: list[dict[str, Any]],
    task: str,
    provider: str,
    model: str,
    prompt_version: str,
    max_completion_tokens: int,
    response_model: type[BaseModel] | None = None,
) -> str | None:
    """Return a deterministic key, or None if the request cannot be cached.

    ``provider`` and ``model`` are the requested route, not the one that
    eventually answers.
    """
    try:
        identity = {
            "key_version": KEY_VERSION,
            "messages": messages,
            "task": task,
            "provider": provider,
            "model": model,
            "prompt_version": prompt_version,
            "max_completion_tokens": max_completion_tokens,
            "response_schema": (
                None if response_model is None else response_model.model_json_schema()
            ),
        }
        canonical = json.dumps(
            identity,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    except Exception as exc:  # noqa: BLE001 - best-effort cache
        _log_failure("key", exc)
        return None


class MemoryLLMResponseCache:
    """Thread-safe, process-local cache for tests and local development.

    Eviction is FIFO by last write, not LRU: when full, the entry written
    longest ago is removed, however recently it was read. Overwriting a key
    makes it the newest. Expired entries are removed when read or evicted.
    """

    def __init__(
        self,
        *,
        default_ttl_seconds: int = DEFAULT_TTL_SECONDS,
        max_entries: int = 1000,
        clock: Clock | None = None,
    ) -> None:
        _check_ttl(default_ttl_seconds)
        _check_max_entries(max_entries)

        self._default_ttl = default_ttl_seconds
        self._max_entries = max_entries
        self._clock = clock or _utc_now
        self._entries: dict[tuple[str, str], tuple[datetime, CachedLLMResponse]] = {}
        self._lock = threading.Lock()

    def get(self, workspace_id: str | UUID, cache_key: str) -> CachedLLMResponse | None:
        try:
            key = (_workspace(workspace_id), _cache_key(cache_key))

            with self._lock:
                entry = self._entries.get(key)
                if entry is None:
                    return None

                expires_at, response = entry
                if expires_at <= _now(self._clock):
                    del self._entries[key]
                    return None

                return response
        except Exception as exc:  # noqa: BLE001 - best-effort cache
            _log_failure("get", exc)
            return None

    def set(
        self,
        workspace_id: str | UUID,
        cache_key: str,
        response: CachedLLMResponse,
        *,
        task: str,
        prompt_version: str,
        ttl_seconds: int | None = None,
    ) -> None:
        try:
            key = (_workspace(workspace_id), _cache_key(cache_key))
            ttl = self._default_ttl if ttl_seconds is None else ttl_seconds
            _check_ttl(ttl)
            _check_text("task", task)
            _check_text("prompt_version", prompt_version)
            _check_response(response)

            with self._lock:
                # Computed first, so a bad clock leaves any existing entry alone.
                expires_at = _now(self._clock) + timedelta(seconds=ttl)
                # Re-inserting moves the key to the newest position.
                self._entries.pop(key, None)
                self._entries[key] = (expires_at, response)
                while len(self._entries) > self._max_entries:
                    del self._entries[next(iter(self._entries))]
        except Exception as exc:  # noqa: BLE001 - best-effort cache
            _log_failure("set", exc)

    def delete(self, workspace_id: str | UUID, cache_key: str) -> None:
        try:
            key = (_workspace(workspace_id), _cache_key(cache_key))
            with self._lock:
                self._entries.pop(key, None)
        except Exception as exc:  # noqa: BLE001 - best-effort cache
            _log_failure("delete", exc)


class SupabaseLLMResponseCache:
    """Persistent cache using an existing backend (service-role) client."""

    def __init__(
        self,
        client: Any,
        *,
        default_ttl_seconds: int = DEFAULT_TTL_SECONDS,
        clock: Clock | None = None,
    ) -> None:
        _check_ttl(default_ttl_seconds)
        self._client = client
        self._default_ttl = default_ttl_seconds
        self._clock = clock or _utc_now

    def get(self, workspace_id: str | UUID, cache_key: str) -> CachedLLMResponse | None:
        try:
            # Validate both before the client is touched.
            workspace = _workspace(workspace_id)
            key = _cache_key(cache_key)
            now = _now(self._clock)

            result = (
                self._client.table(TABLE_NAME)
                .select(",".join(_RESPONSE_FIELDS))
                .eq("workspace_id", workspace)
                .eq("cache_key", key)
                .gt("expires_at", now.isoformat())
                .limit(1)
                .execute()
            )
            return _parse_rows(result.data)
        except Exception as exc:  # noqa: BLE001 - best-effort cache
            _log_failure("get", exc)
            return None

    def set(
        self,
        workspace_id: str | UUID,
        cache_key: str,
        response: CachedLLMResponse,
        *,
        task: str,
        prompt_version: str,
        ttl_seconds: int | None = None,
    ) -> None:
        try:
            workspace = _workspace(workspace_id)
            key = _cache_key(cache_key)
            ttl = self._default_ttl if ttl_seconds is None else ttl_seconds
            _check_ttl(ttl)
            _check_text("task", task)
            _check_text("prompt_version", prompt_version)
            _check_response(response)
            now = _now(self._clock)

            row = {
                "workspace_id": workspace,
                "cache_key": key,
                "task": task,
                "prompt_version": prompt_version,
                **{name: getattr(response, name) for name in _RESPONSE_FIELDS},
                "created_at": now.isoformat(),
                "expires_at": (now + timedelta(seconds=ttl)).isoformat(),
            }
            self._client.table(TABLE_NAME).upsert(
                row, on_conflict="workspace_id,cache_key"
            ).execute()
        except Exception as exc:  # noqa: BLE001 - best-effort cache
            _log_failure("set", exc)

    def delete(self, workspace_id: str | UUID, cache_key: str) -> None:
        try:
            workspace = _workspace(workspace_id)
            key = _cache_key(cache_key)

            (
                self._client.table(TABLE_NAME)
                .delete()
                .eq("workspace_id", workspace)
                .eq("cache_key", key)
                .execute()
            )
        except Exception as exc:  # noqa: BLE001 - best-effort cache
            _log_failure("delete", exc)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _now(clock: Clock) -> datetime:
    """Read the clock, rejecting anything but a timezone-aware datetime."""
    now = clock()
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise TypeError("clock must return a timezone-aware datetime")
    return now


def _workspace(workspace_id: str | UUID) -> str:
    # Rejects empty or malformed IDs, so there is never a shared "global" scope.
    return str(UUID(str(workspace_id)))


def _cache_key(cache_key: str) -> str:
    """Validate a key and return it in lowercase."""
    if not isinstance(cache_key, str) or not _CACHE_KEY_PATTERN.fullmatch(cache_key):
        raise ValueError("cache key must be 64 hexadecimal characters")
    return cache_key.lower()


def _check_ttl(ttl_seconds: int) -> None:
    # An exact type check, because bool is a subclass of int.
    if type(ttl_seconds) is not int:
        raise TypeError("TTL must be an integer")
    if not MIN_TTL_SECONDS <= ttl_seconds <= MAX_TTL_SECONDS:
        raise ValueError("TTL is out of range")


def _check_max_entries(max_entries: int) -> None:
    if type(max_entries) is not int:
        raise TypeError("max_entries must be an integer")
    if max_entries < 1:
        raise ValueError("max_entries must be positive")


def _check_text(name: str, value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")


def _check_response(response: CachedLLMResponse) -> None:
    if not isinstance(response, CachedLLMResponse):
        raise TypeError("response must be a CachedLLMResponse")

    for name in ("content", "provider", "model"):
        _check_text(name, getattr(response, name))

    if len(response.content) > MAX_CONTENT_CHARS:
        raise ValueError("content is too large")

    for name in _TOKEN_FIELDS:
        value = getattr(response, name)
        if type(value) is not int or value < 0:
            raise ValueError(f"{name} must be a non-negative integer")


def _parse_rows(rows: Any) -> CachedLLMResponse | None:
    """Return None for no rows; raise for anything malformed."""
    if not isinstance(rows, list):
        raise TypeError("result data must be a list")
    if not rows:
        return None

    row = rows[0]
    if not isinstance(row, Mapping):
        raise TypeError("row must be a mapping")

    # Every field is read explicitly, so a missing token count is not
    # silently replaced by the dataclass default.
    response = CachedLLMResponse(**{name: row[name] for name in _RESPONSE_FIELDS})
    _check_response(response)
    return response


def _log_failure(operation: str, exc: Exception) -> None:
    # Exception messages can echo row values, so only the type is logged.
    logger.warning(
        "LLM response cache operation failed",
        extra={"operation": operation, "error_type": type(exc).__name__},
    )
