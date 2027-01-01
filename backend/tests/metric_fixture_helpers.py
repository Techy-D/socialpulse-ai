"""Explicitly measured synthetic snapshots for analytics tests."""
from app.analytics.metric_snapshot import METRIC_FIELDS


def measured_snapshot(snapshot):
    """Attach availability without sanitizing values, so invalid fixtures stay invalid."""
    values = {name: snapshot.get(name) for name in METRIC_FIELDS}
    return {
        **snapshot,
        "metric_snapshot": {
            "status": "success",
            "values": values,
            "availability": {
                name: "available" if value is not None else "unavailable"
                for name, value in values.items()
            },
        },
    }
