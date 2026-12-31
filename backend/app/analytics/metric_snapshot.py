"""Build explicit metric-value and availability metadata for persisted snapshots."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

METRIC_FIELDS = ("views", "likes", "comments", "shares", "reach", "impressions")
SNAPSHOT_STATUSES = frozenset({"success", "provider_error"})


def _available_count(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def build_metric_snapshot(
    values: Mapping[str, Any] | None,
    *,
    status: str = "success",
    error_code: str | None = None,
) -> dict[str, Any]:
    """Return values and per-field availability without treating missing as zero.

    Legacy bigint columns still receive zero placeholders where a field is
    unavailable; consumers must use this JSON object as the authoritative data.
    """
    if status not in SNAPSHOT_STATUSES:
        raise ValueError("unsupported metric snapshot status")
    source = values or {}
    snapshot_values = {
        field: _available_count(source.get(field)) if status == "success" else None
        for field in METRIC_FIELDS
    }
    availability = {
        field: "available" if value is not None else "unavailable"
        for field, value in snapshot_values.items()
    }
    result: dict[str, Any] = {
        "status": status,
        "values": snapshot_values,
        "availability": availability,
    }
    if status == "provider_error":
        result["error_code"] = error_code or "provider_request_failed"
    return result


def legacy_metric_columns(snapshot: Mapping[str, Any]) -> dict[str, int]:
    """Fill non-null legacy counters; availability lives in ``metric_snapshot``."""
    values = snapshot.get("values", {})
    if not isinstance(values, Mapping):
        raise TypeError("metric snapshot values must be a mapping")
    return {field: values.get(field) if values.get(field) is not None else 0 for field in METRIC_FIELDS}
