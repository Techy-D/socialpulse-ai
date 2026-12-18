import json
from pathlib import Path
from types import SimpleNamespace

from app.services import negative_sentiment_alerts as alerts

FIXTURE_PATH = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "platform"
    / "negative_sentiment_alerts.json"
)


def _load_fixture():
    with FIXTURE_PATH.open(encoding="utf-8-sig") as file:
        return json.load(file)


class FakeQuery:
    def __init__(self, client, table):
        self.client = client
        self.table_name = table
        self.filters = []

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, column, value):
        self.filters.append(("eq", column, value))
        return self

    def in_(self, column, values):
        self.filters.append(("in", column, set(values)))
        return self

    def execute(self):
        rows = self.client.tables.get(self.table_name, [])
        for operator, column, value in self.filters:
            if operator == "eq":
                rows = [row for row in rows if str(row.get(column)) == str(value)]
            elif operator == "in":
                rows = [row for row in rows if str(row.get(column)) in value]
        return SimpleNamespace(data=rows)


class FakeClient:
    def __init__(self, tables):
        self.tables = tables

    def table(self, name):
        return FakeQuery(self, name)


def _seeded_client(scenario):
    workspace_id = scenario["workspace_id"]
    feedback = [
        {
            "id": f"{index:08d}-0000-4000-8000-000000000001",
            "workspace_id": workspace_id,
        }
        for index in range(1, scenario["analyzed_count"] + 1)
    ]

    sentiments = []
    for index in range(1, scenario["analyzed_count"] + 1):
        label = (
            "negative"
            if index <= scenario["negative_count"]
            else "positive"
        )
        sentiments.append(
            {
                "id": f"{index:08d}-0000-4000-8000-000000000002",
                "feedback_id": feedback[index - 1]["id"],
                "sentiment_label": label,
                "sentiment_score": -0.8 if label == "negative" else 0.8,
                "analyzed_at": "2026-12-18T10:00:00+00:00",
            }
        )

    members = [
        {"workspace_id": workspace_id, "user_id": member_id}
        for member_id in scenario["member_ids"]
    ]

    return FakeClient(
        {
            "feedback": feedback,
            "sentiment_results": sentiments,
            "workspace_members": members,
        }
    )


def test_negative_spike_triggers_alert_and_notifies_workspace_members(monkeypatch):
    scenario = _load_fixture()["negative_spike"]
    client = _seeded_client(scenario)
    notifications = []

    monkeypatch.setattr(
        alerts,
        "create_notification",
        lambda **kwargs: notifications.append(kwargs) or kwargs,
    )

    result = alerts.evaluate_negative_sentiment_alert(
        client,
        scenario["workspace_id"],
        threshold=scenario["threshold"],
        min_sample_size=scenario["min_sample_size"],
    )

    assert result["alert_triggered"] is True
    assert result["negative_count"] == 8
    assert result["analyzed_count"] == 10
    assert result["negative_share"] == 0.8
    assert result["notification_count"] == 2
    assert {item["user_id"] for item in notifications} == set(
        scenario["member_ids"]
    )
    assert all(
        item["type"] == "negative_sentiment_alert"
        for item in notifications
    )


def test_normal_sentiment_does_not_trigger_or_notify(monkeypatch):
    scenario = _load_fixture()["normal_sentiment"]
    client = _seeded_client(scenario)
    notifications = []

    monkeypatch.setattr(
        alerts,
        "create_notification",
        lambda **kwargs: notifications.append(kwargs) or kwargs,
    )

    result = alerts.evaluate_negative_sentiment_alert(
        client,
        scenario["workspace_id"],
        threshold=scenario["threshold"],
        min_sample_size=scenario["min_sample_size"],
    )

    assert result["alert_triggered"] is False
    assert result["negative_count"] == 2
    assert result["analyzed_count"] == 10
    assert result["negative_share"] == 0.2
    assert result["notification_count"] == 0
    assert notifications == []


def test_minimum_sample_size_prevents_small_sample_alert(monkeypatch):
    scenario = _load_fixture()["negative_spike"]
    client = _seeded_client(scenario)
    client.tables["sentiment_results"] = client.tables["sentiment_results"][:2]
    notifications = []

    monkeypatch.setattr(
        alerts,
        "create_notification",
        lambda **kwargs: notifications.append(kwargs) or kwargs,
    )

    result = alerts.evaluate_negative_sentiment_alert(
        client,
        scenario["workspace_id"],
        threshold=0.5,
        min_sample_size=3,
    )

    assert result["alert_triggered"] is False
    assert result["analyzed_count"] == 2
    assert notifications == []


def test_latest_sentiment_result_is_used_per_feedback(monkeypatch):
    scenario = _load_fixture()["negative_spike"]
    client = _seeded_client(scenario)
    feedback_id = client.tables["feedback"][0]["id"]

    client.tables["sentiment_results"].extend(
        [
            {
                "id": "latest-old-0000-4000-8000-000000000001",
                "feedback_id": feedback_id,
                "sentiment_label": "negative",
                "analyzed_at": "2026-12-17T10:00:00+00:00",
            },
            {
                "id": "latest-new-0000-4000-8000-000000000002",
                "feedback_id": feedback_id,
                "sentiment_label": "positive",
                "analyzed_at": "2026-12-18T10:00:00+00:00",
            },
        ]
    )
    notifications = []

    monkeypatch.setattr(
        alerts,
        "create_notification",
        lambda **kwargs: notifications.append(kwargs) or kwargs,
    )

    result = alerts.evaluate_negative_sentiment_alert(
        client,
        scenario["workspace_id"],
        threshold=0.5,
        min_sample_size=3,
    )

    assert result["analyzed_count"] == 10
    assert result["negative_count"] == 7
    assert result["alert_triggered"] is True
