"""Generate an image for a stored draft (workspace-scoped).

The draft is read with the service-role client, so the workspace id is part of every query.
The caller must already have checked that the user belongs to the workspace.
"""

from __future__ import annotations

import asyncio
from typing import Any

from app.images.generation import GeneratedImageResult, ImageGenerator, generate_image_for_draft


def load_draft_context(
    client: Any, workspace_id: str, draft_id: str
) -> tuple[dict[str, Any], str | None]:
    """Return (draft, trend keyword or None). Raises LookupError if the draft is not in
    this workspace."""
    drafts = (
        client.table("drafts")
        .select("id,platform,content,status,trend_id")
        .eq("workspace_id", workspace_id)
        .eq("id", draft_id)
        .limit(1)
        .execute()
        .data
        or []
    )
    if not drafts:
        raise LookupError("Draft not found")
    draft = drafts[0]

    keyword = None
    if draft.get("trend_id"):
        trends = (
            client.table("trends")
            .select("keyword")
            .eq("workspace_id", workspace_id)
            .eq("id", draft["trend_id"])
            .limit(1)
            .execute()
            .data
            or []
        )
        if trends:
            keyword = trends[0].get("keyword")
    return draft, keyword


async def generate_image_for_draft_id(
    client: Any,
    workspace_id: str,
    draft_id: str,
    *,
    style: str = "photo",
    seed: int | None = None,
    generator: ImageGenerator | None = None,
) -> GeneratedImageResult:
    draft, keyword = await asyncio.to_thread(load_draft_context, client, workspace_id, draft_id)
    return await generate_image_for_draft(
        draft, trend_keyword=keyword, style=style, seed=seed, generator=generator
    )
