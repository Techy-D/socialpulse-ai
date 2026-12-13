"""Registry for platform adapters and their capabilities."""

from datetime import UTC, datetime
from typing import Any

from app.adapters.base import PlatformAdapter

DEFAULT_CAPABILITIES = (
    "posts",
    "metrics",
    "comments",
)


class CapabilityRegistry:
    """Track registered adapters, supported capabilities, and source status."""

    def __init__(self) -> None:
        self._sources: dict[str, dict[str, Any]] = {}

    def register(
        self,
        adapter: PlatformAdapter,
        capabilities: tuple[str, ...] = DEFAULT_CAPABILITIES,
    ) -> None:
        platform = adapter.platform.lower()

        self._sources[platform] = {
            "adapter": adapter,
            "capabilities": list(capabilities),
            "status": "unknown",
            "last_error": None,
            "updated_at": None,
        }

    def record_success(self, platform: str) -> None:
        source = self._get_source(platform)
        source["status"] = "available"
        source["last_error"] = None
        source["updated_at"] = datetime.now(UTC).isoformat()

    def record_failure(self, platform: str, error: str) -> None:
        source = self._get_source(platform)
        source["status"] = "failed"
        source["last_error"] = error
        source["updated_at"] = datetime.now(UTC).isoformat()

    def _get_source(self, platform: str) -> dict[str, Any]:
        key = platform.lower()
        if key not in self._sources:
            raise KeyError(f"Platform not registered: {key}")
        return self._sources[key]

    def get_status(self, platform: str) -> dict[str, Any]:
        source = self._get_source(platform)
        return {
            "platform": platform.lower(),
            "capabilities": source["capabilities"].copy(),
            "status": source["status"],
            "last_error": source["last_error"],
            "updated_at": source["updated_at"],
        }

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {
            platform: self.get_status(platform)
            for platform in self._sources
        }

    def get_adapter(self, platform: str) -> PlatformAdapter:
        return self._get_source(platform)["adapter"]
