"""Workspace-scoped metric history and comparisons."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from app.analytics.baselines import (
    DEFAULT_MIN_GROUP_SIZE,
    GROUP_COLUMNS,
    METRIC_COLUMNS,
    calculate_baselines,
    prepare_posts,
)
from app.analytics.posting_time_analysis import parse_metric_snapshot

_FIELDS = "recorded_at,views,likes,comments,shares,reach,impressions,metric_snapshot"
_POST_FIELDS = "id,social_account_id,post_type,status,published_at"
_SCOPED_POST_FIELDS = _POST_FIELDS + ",social_accounts!inner(workspace_id)"
_SCOPED_METRIC_FIELDS = _FIELDS + ",posts!inner(social_accounts!inner(workspace_id))"
_PAGE_SIZE = 500


class PostNotFoundError(Exception):
    """The post is absent from the requested workspace."""


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(UTC) if parsed.tzinfo and parsed.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def present_snapshot(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """Expose only verified measurements. Legacy scalar values have unknown availability."""
    # Legacy scalar columns may contain placeholder zeroes or malformed values.
    # This API only exposes values explicitly marked available in metadata.
    metadata = row.get("metric_snapshot")
    safe_metadata = metadata if isinstance(metadata, Mapping) else None
    if safe_metadata is not None and not isinstance(safe_metadata.get("status"), str):
        safe_metadata = None
    parsed = parse_metric_snapshot(
        {"recorded_at": row.get("recorded_at"), "metric_snapshot": safe_metadata}
    )
    if parsed is None:
        moment = _timestamp(row.get("recorded_at"))
        if moment is None:
            return None
        return {
            "recorded_at": moment.isoformat(),
            "status": "unknown",
            "values": {name: None for name in METRIC_COLUMNS},
            "availability": {name: "unknown" for name in METRIC_COLUMNS},
        }
    status = parsed.status
    values = {}
    availability = {}
    for name in METRIC_COLUMNS:
        state = parsed.availability.get(name, "unknown")
        value = getattr(parsed, name)
        if status == "provider_error":
            state, value = "unavailable", None
        elif status != "success" or state not in {"available", "unavailable"}:
            state, value = "unknown", None
        elif state != "available" or value is None:
            state, value = "unavailable", None
        values[name] = value
        availability[name] = state
    return {
        "recorded_at": parsed.recorded_at.isoformat(),
        "status": status,
        "values": values,
        "availability": availability,
    }


def _accounts(client: Any, workspace_id: str) -> dict[str, str]:
    accounts: dict[str, str] = {}
    cursor = None
    while True:
        query = (
            client.table("social_accounts")
            .select("id,platform")
            .eq("workspace_id", workspace_id)
            .order("id")
            .limit(_PAGE_SIZE)
        )
        if cursor is not None:
            query = query.gt("id", cursor)
        rows = query.execute().data or []
        if not rows:
            return accounts
        for row in rows:
            if isinstance(row.get("id"), str):
                accounts[row["id"]] = str(row.get("platform") or "unknown")
        next_cursor = rows[-1].get("id")
        if not isinstance(next_cursor, str) or next_cursor == cursor:
            raise RuntimeError("account cursor did not advance")
        cursor = next_cursor


def _post(
    client: Any, accounts: Mapping[str, str], workspace_id: str, post_id: str
) -> dict[str, Any]:
    if not accounts:
        raise PostNotFoundError
    rows = (
        client.table("posts")
        .select(_SCOPED_POST_FIELDS)
        .eq("id", post_id)
        .eq("social_accounts.workspace_id", workspace_id)
        .in_("social_account_id", list(accounts))
        .limit(1)
        .execute()
        .data
        or []
    )
    for row in rows:
        if row.get("id") == post_id and row.get("social_account_id") in accounts:
            return row
    raise PostNotFoundError


def _snapshots(
    client: Any,
    workspace_id: str,
    post_id: str,
    *,
    limit: int,
    after: datetime | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    descending: bool = False,
) -> list[dict[str, Any]]:
    """Read bounded pages even when PostgREST imposes a smaller response cap."""
    rows: list[dict[str, Any]] = []
    cursor = after
    while len(rows) < limit:
        query = (
            client.table("post_metrics")
            .select(_SCOPED_METRIC_FIELDS)
            .eq("post_id", post_id)
            .eq("posts.social_accounts.workspace_id", workspace_id)
            .not_.is_("recorded_at", "null")
            .order("recorded_at", desc=descending)
            .limit(limit - len(rows))
        )
        if cursor is not None:
            query = (
                query.lt("recorded_at", cursor.isoformat())
                if descending
                else query.gt("recorded_at", cursor.isoformat())
            )
        if start is not None:
            query = query.gte("recorded_at", start.isoformat())
        if end is not None:
            query = query.lte("recorded_at", end.isoformat())
        page = query.execute().data or []
        if not page:
            break
        for row in page:
            moment = _timestamp(row.get("recorded_at"))
            if moment is None or (
                cursor is not None and (moment >= cursor if descending else moment <= cursor)
            ):
                raise RuntimeError("snapshot cursor did not advance")
            rows.append(row)
            cursor = moment
    return rows


def snapshot_history(
    client: Any,
    workspace_id: str,
    post_id: str,
    *,
    limit: int,
    after: datetime | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> dict[str, Any]:
    accounts = _accounts(client, workspace_id)
    _post(client, accounts, workspace_id, post_id)
    rows = _snapshots(
        client, workspace_id, post_id, limit=limit + 1, after=after, start=start, end=end
    )
    items = [item for row in rows[:limit] if (item := present_snapshot(row)) is not None]
    next_after = (
        _timestamp(rows[limit - 1]["recorded_at"]).isoformat() if len(rows) > limit else None
    )
    return {
        "workspace_id": workspace_id,
        "post_id": post_id,
        "snapshots": items,
        "next_after": next_after,
    }


def _comparisons(
    current: Mapping[str, Any] | None, reference: Mapping[str, Any] | None
) -> dict[str, Any]:
    result = {}
    for name in METRIC_COLUMNS:
        left = current.get(name) if current else None
        right = reference.get(name) if reference else None
        if left is None or right is None:
            result[name] = {
                "status": "unavailable",
                "current": left,
                "reference": right,
                "change": None,
                "percent_change": None,
            }
        else:
            change = left - right
            result[name] = {
                "status": "ok",
                "current": left,
                "reference": right,
                "change": change,
                "percent_change": change / right * 100 if right != 0 else None,
            }
    return result


def _baseline(
    client: Any, workspace_id: str, post: Mapping[str, Any], platform: str, at: datetime
) -> dict[str, Any]:
    """Use the existing baseline groups, excluding the target and future observations."""
    if post.get("status") != "published" or _timestamp(post.get("published_at")) is None:
        return {"status": "insufficient_data", "sample_size": 0, "metrics": {}}
    account = post["social_account_id"]
    target = {**post, "account_id": account, "platform": platform, "topic": "unknown"}
    peers = []
    cursor = None
    while True:
        query = (
            client.table("posts")
            .select(_SCOPED_POST_FIELDS + ",post_metrics(" + _FIELDS + ")")
            .lte("post_metrics.recorded_at", at.isoformat())
            .order("recorded_at", desc=True, foreign_table="post_metrics")
            .limit(1, foreign_table="post_metrics")
            .eq("social_account_id", account)
            .eq("social_accounts.workspace_id", workspace_id)
            .eq("status", "published")
            .order("id")
            .limit(_PAGE_SIZE)
        )
        if cursor is not None:
            query = query.gt("id", cursor)
        rows = query.execute().data or []
        if not rows:
            break
        for row in rows:
            if (
                row.get("id") == post["id"]
                or row.get("social_account_id") != account
                or row.get("status") != "published"
                or _timestamp(row.get("published_at")) is None
                or _timestamp(row.get("published_at")) > at
            ):
                continue
            # The embedded relation is ordered and limited per post by PostgREST.
            # Validate timestamps defensively before using a returned observation.
            embedded = row.get("post_metrics") or []
            if isinstance(embedded, Mapping):
                embedded = [embedded]
            snapshots = [
                value for value in embedded
                if isinstance(value, Mapping)
                and (moment := _timestamp(value.get("recorded_at"))) is not None
                and moment <= at
            ]
            latest = max(snapshots, key=lambda value: _timestamp(value["recorded_at"]), default=None)
            item = present_snapshot(latest) if latest else None
            peers.append(
                {
                    **row,
                    "account_id": account,
                    "platform": platform,
                    "topic": "unknown",
                    **(item["values"] if item else {}),
                }
            )
        next_cursor = rows[-1].get("id")
        if not isinstance(next_cursor, str) or next_cursor == cursor:
            raise RuntimeError("baseline cursor did not advance")
        cursor = next_cursor
    target_group = prepare_posts([target]).iloc[0]
    groups = calculate_baselines(peers, min_group_size=DEFAULT_MIN_GROUP_SIZE)["groups"]
    return next(
        (
            group
            for group in groups
            if all(group[key] == target_group[key] for key in GROUP_COLUMNS)
        ),
        {"status": "insufficient_data", "sample_size": 0, "metrics": {}},
    )


def compare_snapshots(
    client: Any,
    workspace_id: str,
    post_id: str,
    *,
    against: str,
    previous_at: datetime | None = None,
) -> dict[str, Any]:
    accounts = _accounts(client, workspace_id)
    post = _post(client, accounts, workspace_id, post_id)
    rows = _snapshots(client, workspace_id, post_id, limit=2, descending=True)
    latest = present_snapshot(rows[0]) if rows else None
    reference = None
    baseline = None
    if previous_at is not None and latest is None:
        raise ValueError("previous snapshot not found")
    if latest is not None and against == "previous":
        if previous_at is not None:
            if previous_at >= _timestamp(latest["recorded_at"]):
                raise ValueError("previous_at must be earlier than the latest snapshot")
            matches = _snapshots(
                client, workspace_id, post_id, limit=1, start=previous_at, end=previous_at
            )
            if not matches:
                raise ValueError("previous snapshot not found")
            reference = present_snapshot(matches[0])
        elif len(rows) > 1:
            reference = present_snapshot(rows[1])
    elif latest is not None and against == "baseline":
        baseline = _baseline(
            client,
            workspace_id,
            post,
            accounts[post["social_account_id"]],
            _timestamp(latest["recorded_at"]),
        )
        reference = {
            name: (
                baseline["metrics"].get(name, {}).get("mean")
                if baseline["metrics"].get(name, {}).get("status") == "ok"
                else None
            )
            for name in METRIC_COLUMNS
        }
    reference_values = reference.get("values") if reference and against == "previous" else reference
    return {
        "workspace_id": workspace_id,
        "post_id": post_id,
        "against": against,
        "latest": latest,
        "previous": reference if against == "previous" else None,
        "baseline": (
            {
                "status": baseline["status"],
                "sample_size": baseline["sample_size"],
                "minimum_group_size": DEFAULT_MIN_GROUP_SIZE,
                "metrics": {
                    name: {
                        "status": baseline["metrics"]
                        .get(name, {})
                        .get("status", "insufficient_data"),
                        "sample_size": baseline["metrics"].get(name, {}).get("sample_size", 0),
                        "mean": reference[name],
                    }
                    for name in METRIC_COLUMNS
                },
            }
            if baseline is not None
            else None
        ),
        "metrics": _comparisons(latest["values"] if latest else None, reference_values),
    }
