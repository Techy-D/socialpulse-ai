from __future__ import annotations

from app.nlp.topic_repository import load_topic_documents

WORKSPACE_A = "11111111-1111-1111-1111-111111111111"
WORKSPACE_B = "22222222-2222-2222-2222-222222222222"

ACCOUNT_A = "aaaaaaaa-0000-0000-0000-000000000001"
ACCOUNT_B = "bbbbbbbb-0000-0000-0000-000000000002"

POST_A = "cccccccc-0000-0000-0000-000000000001"
POST_B = "dddddddd-0000-0000-0000-000000000002"


class FakeQuery:
    def __init__(self, client, table):
        self.client = client
        self.table = table
        self.eq_filters = {}
        self.in_filters = {}
        self.orders = []
        self.window = None

    def select(self, columns):
        return self

    def eq(self, column, value):
        self.eq_filters[column] = value
        return self

    def in_(self, column, values):
        self.in_filters[column] = list(values)
        return self

    def order(self, column, desc=False):
        self.orders.append((column, desc))
        return self

    def range(self, start, end):
        self.window = (start, end)
        return self

    def execute(self):
        self.client.calls.append(self)

        rows = [
            row
            for row in self.client.tables.get(self.table, [])
            if all(row.get(key) == value for key, value in self.eq_filters.items())
            and all(row.get(key) in values for key, values in self.in_filters.items())
        ]

        for column, descending in reversed(self.orders):
            rows.sort(
                key=lambda row: row.get(column) or "",
                reverse=descending,
            )

        if self.window is not None:
            start, end = self.window
            rows = rows[start : end + 1]

        return type("Response", (), {"data": rows})()


class FakeSupabase:
    def __init__(self, tables):
        self.tables = tables
        self.calls = []

    def table(self, name):
        return FakeQuery(self, name)

    def queries(self, table):
        return [query for query in self.calls if query.table == table]


def account(account_id, workspace_id, platform):
    return {
        "id": account_id,
        "workspace_id": workspace_id,
        "platform": platform,
    }


def post(post_id, account_id):
    return {
        "id": post_id,
        "social_account_id": account_id,
    }


def feedback(
    feedback_id,
    workspace_id,
    post_id=None,
    content="Sample feedback",
):
    return {
        "id": feedback_id,
        "workspace_id": workspace_id,
        "post_id": post_id,
        "source_platform": None,
        "content": content,
        "feedback_created_at": "2026-12-10T10:00:00+00:00",
        "collected_at": "2026-12-10T11:00:00+00:00",
    }


def sentiment(feedback_id, label="positive", analyzed_at="2026-12-10T12:00:00+00:00"):
    return {
        "id": f"sentiment-{feedback_id}-{analyzed_at}",
        "feedback_id": feedback_id,
        "sentiment_label": label,
        "sentiment_score": 0.95,
        "language": "en",
        "model_name": "test-model",
        "analyzed_at": analyzed_at,
    }


def test_loads_only_feedback_from_requested_workspace():
    db = FakeSupabase(
        {
            "social_accounts": [
                account(ACCOUNT_A, WORKSPACE_A, "instagram"),
                account(ACCOUNT_B, WORKSPACE_B, "youtube"),
            ],
            "posts": [
                post(POST_A, ACCOUNT_A),
                post(POST_B, ACCOUNT_B),
            ],
            "feedback": [
                feedback("feedback-a", WORKSPACE_A, POST_A),
                feedback("feedback-b", WORKSPACE_B, POST_B),
            ],
            "sentiment_results": [],
        }
    )

    documents = load_topic_documents(db, WORKSPACE_A)

    assert [document.document_id for document in documents] == ["feedback-a"]
    assert documents[0].platform == "instagram"


def test_rejects_workspace_feedback_linked_to_foreign_post():
    db = FakeSupabase(
        {
            "social_accounts": [
                account(ACCOUNT_A, WORKSPACE_A, "instagram"),
                account(ACCOUNT_B, WORKSPACE_B, "youtube"),
            ],
            "posts": [
                post(POST_A, ACCOUNT_A),
                post(POST_B, ACCOUNT_B),
            ],
            "feedback": [
                feedback("valid", WORKSPACE_A, POST_A),
                feedback("foreign-post", WORKSPACE_A, POST_B),
            ],
            "sentiment_results": [],
        }
    )

    documents = load_topic_documents(db, WORKSPACE_A)

    assert [document.document_id for document in documents] == ["valid"]


def test_includes_unlinked_feedback_from_workspace():
    db = FakeSupabase(
        {
            "social_accounts": [
                account(ACCOUNT_A, WORKSPACE_A, "instagram"),
            ],
            "posts": [],
            "feedback": [
                feedback("unlinked", WORKSPACE_A, post_id=None),
            ],
            "sentiment_results": [],
        }
    )

    documents = load_topic_documents(db, WORKSPACE_A)

    assert len(documents) == 1
    assert documents[0].document_id == "unlinked"
    assert documents[0].post_id is None


def test_joins_sentiment_metadata_to_feedback():
    db = FakeSupabase(
        {
            "social_accounts": [
                account(ACCOUNT_A, WORKSPACE_A, "instagram"),
            ],
            "posts": [
                post(POST_A, ACCOUNT_A),
            ],
            "feedback": [
                feedback("feedback-a", WORKSPACE_A, POST_A),
            ],
            "sentiment_results": [
                sentiment("feedback-a"),
            ],
        }
    )

    documents = load_topic_documents(db, WORKSPACE_A)

    assert len(documents) == 1
    assert documents[0].metadata["sentiment_label"] == "positive"
    assert documents[0].language == "en"


def test_missing_sentiment_does_not_drop_feedback():
    db = FakeSupabase(
        {
            "social_accounts": [
                account(ACCOUNT_A, WORKSPACE_A, "instagram"),
            ],
            "posts": [
                post(POST_A, ACCOUNT_A),
            ],
            "feedback": [
                feedback("feedback-a", WORKSPACE_A, POST_A),
            ],
            "sentiment_results": [],
        }
    )

    documents = load_topic_documents(db, WORKSPACE_A)

    assert len(documents) == 1
    assert documents[0].document_id == "feedback-a"


def test_uses_latest_sentiment_when_multiple_results_exist():
    db = FakeSupabase(
        {
            "social_accounts": [
                account(ACCOUNT_A, WORKSPACE_A, "instagram"),
            ],
            "posts": [
                post(POST_A, ACCOUNT_A),
            ],
            "feedback": [
                feedback("feedback-a", WORKSPACE_A, POST_A),
            ],
            "sentiment_results": [
                sentiment(
                    "feedback-a",
                    label="negative",
                    analyzed_at="2026-12-09T12:00:00+00:00",
                ),
                sentiment(
                    "feedback-a",
                    label="positive",
                    analyzed_at="2026-12-10T12:00:00+00:00",
                ),
            ],
        }
    )

    documents = load_topic_documents(db, WORKSPACE_A)

    assert documents[0].metadata["sentiment_label"] == "positive"


def test_empty_workspace_returns_no_documents():
    db = FakeSupabase(
        {
            "social_accounts": [],
            "posts": [],
            "feedback": [],
            "sentiment_results": [],
        }
    )

    documents = load_topic_documents(db, WORKSPACE_A)

    assert documents == []


def test_repository_paginates_feedback_beyond_page_size():
    rows = [
        feedback(
            f"feedback-{index:04d}",
            WORKSPACE_A,
            content=f"Feedback content number {index}",
        )
        for index in range(501)
    ]

    db = FakeSupabase(
        {
            "social_accounts": [],
            "posts": [],
            "feedback": rows,
            "sentiment_results": [],
        }
    )

    documents = load_topic_documents(db, WORKSPACE_A)

    assert len(documents) == 501
    assert len(db.queries("feedback")) == 2
    assert documents[0].document_id == "feedback-0000"
    assert documents[-1].document_id == "feedback-0500"
