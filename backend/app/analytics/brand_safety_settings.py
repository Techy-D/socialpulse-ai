"""Server-side loading of workspace brand-safety settings."""

from __future__ import annotations

from uuid import UUID

from supabase import Client

from app.analytics.brand_safety import BrandSafetyRules

_COLUMNS = (
    "workspace_id,blocked_keywords,blocked_categories,restricted_topics,case_sensitive,match_mode"
)


def load_brand_safety_rules(client: Client, workspace_id: UUID) -> BrandSafetyRules:
    """Return the workspace's rules, or empty rules when no record exists.

    ``workspace_id`` must already be authorised. Database errors propagate, and
    an invalid stored record raises ValueError; neither falls back to empty rules.
    """
    rows = (
        client.table("workspace_brand_safety_settings")
        .select(_COLUMNS)
        .eq("workspace_id", str(workspace_id))
        .limit(1)
        .execute()
        .data
    ) or []

    if not rows:
        return BrandSafetyRules(workspace_id=workspace_id)

    # A row for any other workspace fails validation or the evaluator's check.
    return BrandSafetyRules.model_validate(rows[0])
