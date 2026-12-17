"""Prepare a ``BrandProfileInput`` from stored workspace and product data.

Independent of the API layer: callers pass a Supabase client and a product row.
Only stored data is used; nothing is inferred or invented.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any
from uuid import UUID

import httpx
from postgrest.exceptions import APIError

from app.analytics.brand_safety_settings import load_brand_safety_rules
from app.llm.schemas.content_generation import BrandProfileInput

logger = logging.getLogger(__name__)

_DATABASE_ERRORS = (RuntimeError, APIError, httpx.HTTPError)
_SAFETY_FIELDS = ("blocked_keywords", "blocked_categories", "restricted_topics")
_MISSING = object()


class BrandProfileError(RuntimeError):
    """Raised when a brand profile cannot be prepared."""


def _clean_list(*groups: Any) -> list[str]:
    """Strip, drop blanks and de-duplicate (case-insensitive), keeping order."""
    seen: set[str] = set()
    cleaned: list[str] = []
    for group in groups:
        if not isinstance(group, (list, tuple)):
            continue
        for value in group:
            if not isinstance(value, str):
                continue
            text = " ".join(value.split())
            if text and text.casefold() not in seen:
                seen.add(text.casefold())
                cleaned.append(text)
    return cleaned


def _safety_values(rules: Any, name: str) -> list[str]:
    """Return one validated brand-safety field; anything unexpected is an error."""
    value = (
        rules.get(name, _MISSING) if isinstance(rules, Mapping) else getattr(rules, name, _MISSING)
    )

    if isinstance(value, (set, frozenset)):
        if not all(isinstance(item, str) for item in value):
            raise BrandProfileError("Brand-safety settings are invalid.")
        value = sorted(value)  # Deterministic order.

    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise BrandProfileError("Brand-safety settings are invalid.")

    return list(value)


def build_brand_profile(
    client: Any,
    workspace_id: UUID,
    product: Mapping[str, Any],
) -> BrandProfileInput:
    """Build the brand profile for one product of a workspace.

    - brand_name: workspace name
    - industry: product category
    - keywords: product keywords
    - forbidden_claims: the workspace's blocked keywords, blocked categories
      and restricted topics, from ``load_brand_safety_rules``
    - tone, target_audience: no verified source exists, so they stay empty

    Raises:
        BrandProfileError: data is missing, belongs to another workspace,
            is invalid, or cannot be loaded. Safety settings are never
            silently skipped.
    """
    workspace = str(workspace_id)

    if str(product.get("workspace_id")) != workspace:
        raise BrandProfileError("Product does not belong to the workspace.")

    try:
        workspace_rows = (
            client.table("workspaces").select("name").eq("id", workspace).limit(1).execute().data
        ) or []
    except _DATABASE_ERRORS as exc:
        logger.warning("Workspace load failed (%s) for workspace %s", type(exc).__name__, workspace)
        raise BrandProfileError("Brand profile data could not be loaded.") from exc

    name = workspace_rows[0].get("name") if workspace_rows else None
    if not isinstance(name, str) or not name.strip():
        raise BrandProfileError("Workspace name is unavailable.")

    try:
        rules = load_brand_safety_rules(client, workspace_id)
    except (*_DATABASE_ERRORS, ValueError) as exc:  # ValueError: invalid stored settings.
        logger.warning(
            "Brand-safety settings load failed (%s) for workspace %s", type(exc).__name__, workspace
        )
        raise BrandProfileError("Brand-safety settings could not be loaded.") from exc

    category = product.get("category")

    return BrandProfileInput(
        brand_name=name.strip(),
        industry=category.strip() if isinstance(category, str) else "",
        tone="",
        target_audience="",
        keywords=_clean_list(product.get("keywords")),
        forbidden_claims=_clean_list(*(_safety_values(rules, field) for field in _SAFETY_FIELDS)),
    )
