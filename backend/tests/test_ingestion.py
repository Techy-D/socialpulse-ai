import asyncio


from app.adapters.base import PlatformAdapter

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
            },
            {
                "id": "video123",
                "title": "Test Video",
                "description": "Testing ingestion",
                "published_at": "2026-12-12T10:00:00+00:00",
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

    metric = client.database["post_metrics"][0]

    assert metric["views"] == 1000
    assert metric["likes"] == 100
    assert metric["comments"] == 20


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
