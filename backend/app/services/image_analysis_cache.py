"""Cache for vision results. Only a hash of the image is stored, never the image.

Best effort: a cache problem must never stop an analysis (see image_analysis.py).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, Protocol

from app.db.supabase_client import get_supabase_client

logger = logging.getLogger(__name__)

TABLE = "image_analysis_cache"


class ImageAnalysisCache(Protocol):
    def get(
        self, workspace_id: str, image_sha256: str, prompt_version: str
    ) -> dict[str, Any] | None:
        """Return {"result", "provider", "model"} or None."""

    def put(
        self,
        workspace_id: str,
        image_sha256: str,
        prompt_version: str,
        *,
        provider: str,
        model: str,
        mime_type: str,
        width: int,
        height: int,
        size_bytes: int,
        result: dict[str, Any],
    ) -> None: ...


class MemoryImageAnalysisCache:
    """In-memory cache for tests and local scripts."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], dict[str, Any]] = {}

    def get(self, workspace_id, image_sha256, prompt_version):
        return self.rows.get((workspace_id, image_sha256, prompt_version))

    def put(self, workspace_id, image_sha256, prompt_version, *, provider, model, **fields):
        self.rows[(workspace_id, image_sha256, prompt_version)] = {
            "provider": provider,
            "model": model,
            **fields,
        }


class SupabaseImageAnalysisCache:
    """Reads and writes public.image_analysis_cache with the service role client."""

    def __init__(self, client=None) -> None:
        self._client = client

    @property
    def client(self):
        if self._client is None:
            self._client = get_supabase_client()
        return self._client

    def get(self, workspace_id, image_sha256, prompt_version):
        response = (
            self.client.table(TABLE)
            .select("id,provider,model,result")
            .eq("workspace_id", workspace_id)
            .eq("image_sha256", image_sha256)
            .eq("prompt_version", prompt_version)
            .limit(1)
            .execute()
        )
        rows = response.data or []
        if not rows:
            return None
        row = rows[0]
        # Mark the use; failure here is not important.
        try:
            self.client.table(TABLE).update({"last_used_at": datetime.now(UTC).isoformat()}).eq(
                "id", row["id"]
            ).execute()
        except Exception:
            logger.debug("Could not update last_used_at", exc_info=True)
        return {"result": row["result"], "provider": row["provider"], "model": row["model"]}

    def put(
        self,
        workspace_id,
        image_sha256,
        prompt_version,
        *,
        provider,
        model,
        mime_type,
        width,
        height,
        size_bytes,
        result,
    ):
        self.client.table(TABLE).upsert(
            {
                "workspace_id": workspace_id,
                "image_sha256": image_sha256,
                "prompt_version": prompt_version,
                "provider": provider,
                "model": model,
                "mime_type": mime_type,
                "width": width,
                "height": height,
                "size_bytes": size_bytes,
                "result": result,
                "last_used_at": datetime.now(UTC).isoformat(),
            },
            on_conflict="workspace_id,image_sha256,prompt_version",
        ).execute()
