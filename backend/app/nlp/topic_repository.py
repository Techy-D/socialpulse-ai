"""Workspace-scoped feedback loading for topic analysis."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from app.nlp.topic_models import TopicDocument

logger = logging.getLogger(__name__)

PAGE_SIZE = 500
ID_BATCH_SIZE = 200

_ACCOUNT_COLUMNS = "id,platform"
_POST_COLUMNS = "id,social_account_id"
_FEEDBACK_COLUMNS = (
    "id,workspace_id,post_id,source_platform,content,feedback_created_at,collected_at"
)
_SENTIMENT_COLUMNS = (
    "id,feedback_id,sentiment_label,sentiment_score,language,model_name,analyzed_at"
)


class TopicRepositoryError(RuntimeError):
    """Raised when workspace feedback cannot be loaded."""


def _rows(query: Any) -> list[dict[str, Any]]:
    """Execute a Supabase query and validate its response."""
    response = query.execute()
    data = getattr(response, "data", None)

    if data is None:
        return []

    if not isinstance(data, list):
        raise TopicRepositoryError("Unexpected database response.")

    return [row for row in data if isinstance(row, dict)]


def _load_pages(query_factory: Any) -> list[dict[str, Any]]:
    """Load a stable, ordered result set in bounded pages."""
    results: list[dict[str, Any]] = []
    start = 0

    while True:
        page = _rows(query_factory().order("id").range(start, start + PAGE_SIZE - 1))
        results.extend(page)

        if len(page) < PAGE_SIZE:
            return results

        start += PAGE_SIZE


def _chunks(values: Sequence[str], size: int = ID_BATCH_SIZE):
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _load_accounts(client: Any, workspace_id: UUID) -> dict[str, str | None]:
    rows = _load_pages(
        lambda: (
            client.table("social_accounts")
            .select(_ACCOUNT_COLUMNS)
            .eq("workspace_id", str(workspace_id))
        )
    )

    return {str(row["id"]): row.get("platform") for row in rows if row.get("id")}


def _load_posts(
    client: Any,
    account_ids: Sequence[str],
) -> tuple[set[str], dict[str, str | None]]:
    """Return allowed post IDs and their account platform."""
    post_ids: set[str] = set()
    platforms: dict[str, str | None] = {}

    for account_batch in _chunks(account_ids):
        rows = _load_pages(
            lambda batch=account_batch: (
                client.table("posts").select(_POST_COLUMNS).in_("social_account_id", batch)
            )
        )

        for row in rows:
            post_id = row.get("id")
            account_id = row.get("social_account_id")

            if post_id:
                post_id = str(post_id)
                post_ids.add(post_id)
                platforms[post_id] = None

                if account_id:
                    platforms[post_id] = account_id

    return post_ids, platforms


def _load_feedback(
    client: Any,
    workspace_id: UUID,
    allowed_post_ids: set[str],
) -> list[dict[str, Any]]:
    """Load workspace feedback and reject foreign post references."""
    rows = _load_pages(
        lambda: (
            client.table("feedback").select(_FEEDBACK_COLUMNS).eq("workspace_id", str(workspace_id))
        )
    )

    accepted: list[dict[str, Any]] = []

    for row in rows:
        # Defense in depth: a feedback row must belong to this workspace.
        if str(row.get("workspace_id")) != str(workspace_id):
            continue

        post_id = row.get("post_id")

        # Unlinked feedback is valid. Linked feedback must reference a
        # post already verified through this workspace's social accounts.
        if post_id is not None and str(post_id) not in allowed_post_ids:
            logger.warning(
                "Ignoring feedback with a post outside its workspace",
                extra={"feedback_id": str(row.get("id"))},
            )
            continue

        if row.get("id") and isinstance(row.get("content"), str):
            accepted.append(row)

    return accepted


def _load_sentiments(
    client: Any,
    feedback_ids: Sequence[str],
) -> dict[str, dict[str, Any]]:
    """Load sentiment metadata in bounded batches."""
    latest: dict[str, dict[str, Any]] = {}

    for batch in _chunks(feedback_ids):
        rows = _load_pages(
            lambda ids=batch: (
                client.table("sentiment_results").select(_SENTIMENT_COLUMNS).in_("feedback_id", ids)
            )
        )

        for row in rows:
            feedback_id = row.get("feedback_id")
            if not feedback_id:
                continue

            key = str(feedback_id)
            current = latest.get(key)

            if current is None or str(row.get("analyzed_at") or "") > str(
                current.get("analyzed_at") or ""
            ):
                latest[key] = row

    return latest


def load_topic_documents(
    client: Any,
    workspace_id: UUID,
) -> list[TopicDocument]:
    """Load and map feedback belonging exclusively to one workspace."""
    accounts = _load_accounts(client, workspace_id)

    if not accounts:
        # No workspace accounts means no linked posts. Unlinked feedback
        # may still exist, so continue to the workspace-scoped feedback query.
        allowed_post_ids: set[str] = set()
        post_platforms: dict[str, str | None] = {}
    else:
        allowed_post_ids, post_accounts = _load_posts(
            client,
            list(accounts),
        )
        post_platforms = {
            post_id: accounts.get(account_id) for post_id, account_id in post_accounts.items()
        }

    feedback = _load_feedback(
        client,
        workspace_id,
        allowed_post_ids,
    )

    if not feedback:
        return []

    feedback_ids = [str(row["id"]) for row in feedback]
    sentiments = _load_sentiments(client, feedback_ids)

    documents: list[TopicDocument] = []

    for row in feedback:
        feedback_id = str(row["id"])
        post_id = row.get("post_id")
        post_id = str(post_id) if post_id is not None else None

        sentiment = sentiments.get(feedback_id, {})
        platform = row.get("source_platform")

        if not platform and post_id:
            platform = post_platforms.get(post_id)

        created_at = row.get("feedback_created_at") or row.get("collected_at")

        documents.append(
            TopicDocument(
                document_id=feedback_id,
                text=row["content"],
                post_id=post_id,
                product_id=None,
                platform=platform,
                language=sentiment.get("language"),
                created_at=created_at,
                metadata={
                    "feedback_id": feedback_id,
                    "sentiment_label": sentiment.get("sentiment_label"),
                    "sentiment_score": sentiment.get("sentiment_score"),
                    "sentiment_model": sentiment.get("model_name"),
                    "source_platform": row.get("source_platform"),
                },
            )
        )

    return documents
