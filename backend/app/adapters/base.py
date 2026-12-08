"""Platform-independent adapter interface for social media integrations."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

# Platform payloads are normalized by concrete adapters. Until shared schemas
# exist, plain mappings keep this interface free of platform-specific models.
JsonDict = Mapping[str, Any]


class PlatformAdapter(ABC):
    """Contract every social platform integration must implement.

    Adapters are stateless with respect to credentials: the caller supplies
    an ``access_token`` per call, so this layer never touches token storage
    or encryption.
    """

    #: Stable lowercase identifier, e.g. "youtube". Set by subclasses.
    platform: str

    @abstractmethod
    async def fetch_posts(
        self,
        access_token: str,
        *,
        limit: int = 25,
        cursor: str | None = None,
        since: datetime | None = None,
    ) -> Sequence[JsonDict]:
        """Return the account's recent posts, newest first."""

    @abstractmethod
    async def fetch_metrics(
        self,
        access_token: str,
        post_ids: Sequence[str],
    ) -> Mapping[str, JsonDict]:
        """Return metrics keyed by post ID for the given posts."""

    @abstractmethod
    async def fetch_comments(
        self,
        access_token: str,
        post_id: str,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Sequence[JsonDict]:
        """Return comments on a single post."""

    @abstractmethod
    async def publish(
        self,
        access_token: str,
        content: JsonDict,
    ) -> JsonDict:
        """Publish content and return the created post's platform data.

        The result must include at least the platform's ``id`` for the post.
        """
