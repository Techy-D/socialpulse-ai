from app.analytics.metric_model import NormalizedMetrics


METRIC_ALIASES = {
    "views": ["views", "view_count", "viewCount"],
    "reach": ["reach", "reach_count"],
    "impressions": ["impressions", "impression_count"],
    "likes": ["likes", "like_count", "likeCount", "reactions"],
    "comments": ["comments", "comment_count", "comments_count"],
    "shares": ["shares", "share_count"],
}


def get_metric_value(data, aliases):
    for key in aliases:
        if key in data and data[key] is not None:
            try:
                return int(data[key])
            except (ValueError, TypeError):
                return None
    return None


def normalize_metrics(platform, post_id, raw_metrics):
    """Convert platform-specific metrics into a common format."""

    values = {}

    for metric, aliases in METRIC_ALIASES.items():
        values[metric] = get_metric_value(raw_metrics, aliases)

    return NormalizedMetrics(platform=platform.lower(), platform_post_id=str(post_id), **values)
