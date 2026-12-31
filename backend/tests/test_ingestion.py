import asyncio

from app.adapters.base import PlatformAdapter
from app.adapters.publication import is_verified_youtube_publication
from app.analytics.ingestion import ingest_account


class MockAdapter(PlatformAdapter):
    platform = "youtube"

    async def fetch_posts(self, access_token, **kwargs):
        return [
            {
                "id": "video123",
                "title": "Test Video",
                "description": "Testing ingestion",
                "published_at": "2026-12-12T10:00:00+00:00",
                "publication_status": "published",
                "visibility": "public",
                "publication_verified": True,
            },
            {
                "id": "video123",
                "title": "Test Video",
                "description": "Testing ingestion",
                "published_at": "2026-12-12T10:00:00+00:00",
                "publication_status": "published",
                "visibility": "public",
                "publication_verified": True,
            },
        ]

    async def fetch_metrics(self, access_token, post_ids):
        return {
            "video123": {
                "views": 1000,
                "likes": 100,
                "comments": 20,
            }
        }

    async def fetch_comments(self, access_token, post_id, **kwargs):
        return []

    async def publish(self, access_token, content):
        raise NotImplementedError


class FakeQuery:
    def __init__(self, database, table):
        self.database = database
        self.table_name = table
        self.operation = None
        self.rows = []
        self.filters = {}

    def upsert(self, rows, on_conflict=None):
        self.operation = "upsert"
        self.rows = rows
        return self

    def select(self, columns):
        self.operation = "select"
        return self

    def eq(self, column, value):
        self.filters[column] = value
        return self

    def in_(self, column, values):
        self.filters[column] = values
        return self

    def execute(self):
        table = self.database[self.table_name]

        if self.operation == "upsert":
            if self.table_name == "posts":
                for row in self.rows:
                    existing = next(
                        (
                            item
                            for item in table
                            if item["social_account_id"] == row["social_account_id"]
                            and item["platform_post_id"] == row["platform_post_id"]
                        ),
                        None,
                    )

                    if existing is None:
                        new_row = dict(row)
                        new_row["id"] = f"db-{len(table) + 1}"
                        table.append(new_row)
                    else:
                        existing.update(row)

            else:
                table.extend(self.rows)

            return type("Result", (), {"data": self.rows})()

        if self.operation == "select":
            result = table

            for column, value in self.filters.items():
                if isinstance(value, list):
                    result = [row for row in result if row[column] in value]
                else:
                    result = [row for row in result if row[column] == value]

            return type("Result", (), {"data": result})()


class FakeClient:
    def __init__(self):
        self.database = {
            "posts": [],
            "post_metrics": [],
        }

    def table(self, table_name):
        return FakeQuery(self.database, table_name)


def test_ingest_account_stores_posts_and_metrics():
    client = FakeClient()
    adapter = MockAdapter()

    result = asyncio.run(
        ingest_account(
            client,
            adapter,
            "account123",
            "fake-token",
        )
    )

    assert result["posts"] == 1
    assert result["metrics"] == 1

    assert len(client.database["posts"]) == 1
    assert len(client.database["post_metrics"]) == 1
    assert client.database["posts"][0]["status"] == "published"

    metric = client.database["post_metrics"][0]

    assert metric["views"] == 1000
    assert metric["likes"] == 100
    assert metric["comments"] == 20
    assert metric["metric_snapshot"]["values"]["views"] == 1000
    assert metric["metric_snapshot"]["availability"]["views"] == "available"
    assert metric["metric_snapshot"]["availability"]["shares"] == "unavailable"


def test_missing_metrics_become_zero():
    client = FakeClient()
    adapter = MockAdapter()

    asyncio.run(
        ingest_account(
            client,
            adapter,
            "account123",
            "fake-token",
        )
    )

    metric = client.database["post_metrics"][0]

    assert metric["shares"] == 0
    assert metric["reach"] == 0
    assert metric["impressions"] == 0


def test_repeated_ingestion_does_not_duplicate_posts():
    client = FakeClient()
    adapter = MockAdapter()

    asyncio.run(
        ingest_account(
            client,
            adapter,
            "account123",
            "fake-token",
        )
    )

    asyncio.run(
        ingest_account(
            client,
            adapter,
            "account123",
            "fake-token",
        )
    )

    assert len(client.database["posts"]) == 1
    assert len(client.database["post_metrics"]) == 2


def test_unsafe_youtube_state_is_not_promoted_or_downgraded():
    class UnsafeAdapter(MockAdapter):
        async def fetch_posts(self, access_token, **kwargs):
            return [
                {
                    "id": "video123",
                    "title": "Previously public",
                    "published_at": "2026-12-12T10:00:00+00:00",
                }
            ]

    client = FakeClient()
    client.database["posts"].append(
        {
            "id": "existing-post",
            "social_account_id": "account123",
            "platform_post_id": "video123",
            "status": "published",
        }
    )
    asyncio.run(ingest_account(client, UnsafeAdapter(), "account123", "fake-token"))

    assert client.database["posts"][0]["status"] == "published"


def test_instagram_and_linkedin_mock_rows_are_not_promoted():
    class ClaimedPublishedAdapter(MockAdapter):
        async def fetch_posts(self, access_token, **kwargs):
            return [
                {
                    "id": self.platform,
                    "published_at": "2026-12-12T10:00:00+00:00",
                    "publication_status": "published",
                    "visibility": "public",
                    "publication_verified": True,
                }
            ]

    for platform in ("instagram", "linkedin"):
        client = FakeClient()
        adapter = ClaimedPublishedAdapter()
        adapter.platform = platform
        asyncio.run(ingest_account(client, adapter, "account123", "fake-token"))
        assert "status" not in client.database["posts"][0]


def test_verified_publication_requires_explicit_fields_and_valid_past_time():
    good = {
        "publication_verified": True,
        "publication_status": "published",
        "visibility": "public",
        "published_at": "2026-12-01T00:00:00+00:00",
    }
    assert is_verified_youtube_publication("youtube", good)
    assert not is_verified_youtube_publication("instagram", good)
    assert not is_verified_youtube_publication("youtube", {**good, "visibility": "unlisted"})
    assert not is_verified_youtube_publication("youtube", {**good, "published_at": "2099-01-01T00:00:00Z"})


def test_mixed_publication_states_use_separate_upserts():
    from app.analytics.ingestion import upsert_ingested_posts

    class StrictQuery:
        def upsert(self, rows, on_conflict):
            assert on_conflict == "social_account_id,platform_post_id"
            assert all(set(row) == set(rows[0]) for row in rows)
            calls.append(rows)
            return self

        def execute(self):
            return None

    class StrictClient:
        def table(self, name):
            assert name == "posts"
            return StrictQuery()

    calls = []
    upsert_ingested_posts(StrictClient(), [
        {"platform_post_id": "a", "status": "published"},
        {"platform_post_id": "b"},
        {"platform_post_id": "c", "status": "published"},
    ])
    assert [[row["platform_post_id"] for row in batch] for batch in calls] == [["b"], ["a", "c"]]
