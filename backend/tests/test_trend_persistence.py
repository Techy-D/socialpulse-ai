import pytest

from app.nlp.trend_persistence import persist_trend_status

WORKSPACE_ID = "22222222-2222-2222-2222-222222222222"


class MockResponse:
    def __init__(self):
        self.data = [{"id": "trend-1"}]


class MockQuery:
    def __init__(self):
        self.inserted = None

    def insert(self, record):
        self.inserted = record
        return self

    def execute(self):
        return MockResponse()


class MockClient:
    def __init__(self):
        self.query = MockQuery()
        self.table_name = None

    def table(self, name):
        self.table_name = name
        return self.query


def test_persists_keyword_status_with_explicit_workspace():
    client = MockClient()
    collection = {
        "source": "google_trends",
        "query": "AI tools",
        "checked_at": "2026-12-14T10:00:00+00:00",
        "status": "checked",
        "data": [{"timestamp": "2026-12-14T09:00:00+00:00", "interest": 75}],
    }

    result = persist_trend_status(
        client,
        workspace_id=WORKSPACE_ID,
        collection=collection,
    )

    assert result == 1
    assert client.table_name == "trends"
    assert client.query.inserted == {
        "workspace_id": WORKSPACE_ID,
        "keyword": "AI tools",
        "source": "google_trends",
        "region": "IN",
        "source_status": "checked",
        "checked_at": "2026-12-14T10:00:00+00:00",
    }


@pytest.mark.parametrize("workspace_id", ["", " ", None])
def test_rejects_empty_workspace_id(workspace_id):
    client = MockClient()

    with pytest.raises(ValueError, match="workspace_id"):
        persist_trend_status(
            client,
            workspace_id=workspace_id,
            collection={
                "source": "google_trends",
                "query": "AI",
                "checked_at": "2026-12-14T10:00:00+00:00",
                "status": "checked",
            },
        )

    assert client.query.inserted is None


def test_rejects_missing_collection_fields():
    client = MockClient()

    with pytest.raises(ValueError, match="required status fields"):
        persist_trend_status(
            client,
            workspace_id=WORKSPACE_ID,
            collection={"source": "google_trends"},
        )

    assert client.query.inserted is None


def test_rejects_unknown_status():
    client = MockClient()

    with pytest.raises(ValueError, match="status"):
        persist_trend_status(
            client,
            workspace_id=WORKSPACE_ID,
            collection={
                "source": "google_trends",
                "query": "AI",
                "checked_at": "2026-12-14T10:00:00+00:00",
                "status": "unknown",
            },
        )

    assert client.query.inserted is None


def test_failed_collection_status_can_be_persisted():
    client = MockClient()

    result = persist_trend_status(
        client,
        workspace_id=WORKSPACE_ID,
        collection={
            "source": "youtube_search",
            "query": "AI",
            "checked_at": "2026-12-14T10:00:00+00:00",
            "status": "failed",
            "fallback_used": True,
        },
    )

    assert result == 1
    assert client.query.inserted["source_status"] == "failed"
    assert client.query.inserted["source"] == "youtube_search"
