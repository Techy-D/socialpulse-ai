from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from postgrest.exceptions import APIError

from app.services import scheduled_publishing as service
from app.workers import publishing

SCHEDULE_ID = "11111111-1111-4111-8111-111111111111"
RETAINED_TOKEN = "22222222-2222-4222-8222-222222222222"
FRESH_TOKEN = "33333333-3333-4333-8333-333333333333"


class FakeRPC:
    def __init__(self, response):
        self.response = response

    def execute(self):
        return SimpleNamespace(data=self.response)


class FakeQuery:
    def __init__(self, response):
        self.response = response
        self.selected = None
        self.filter = None

    def select(self, columns):
        self.selected = columns
        return self

    def eq(self, column, value):
        self.filter = (column, value)
        return self

    def maybe_single(self):
        return self

    def execute(self):
        return SimpleNamespace(data=self.response)


class FakeClient:
    def __init__(self, *, table_response=None, rpc_response=None):
        self.table_response = table_response
        self.rpc_response = rpc_response
        self.table_query = None
        self.rpc_name = None
        self.rpc_params = None

    def table(self, table_name):
        assert table_name == "schedules"
        self.table_query = FakeQuery(self.table_response)
        return self.table_query

    def rpc(self, name, params):
        self.rpc_name = name
        self.rpc_params = params
        return FakeRPC(self.rpc_response)


def due_state(**overrides):
    state = {
        "lease_token": RETAINED_TOKEN,
        "lease_expires_at": None,
        "next_attempt_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
        "attempts": 2,
    }
    state.update(overrides)
    return state


def test_retry_state_reads_persisted_schedule_fence(monkeypatch):
    state = due_state()
    client = FakeClient(table_response=state)
    monkeypatch.setattr(service, "get_supabase_client", lambda: client)

    assert service.get_retry_state(SCHEDULE_ID) == state
    assert client.table_query.selected == (
        "lease_token, lease_expires_at, next_attempt_at, attempts"
    )
    assert client.table_query.filter == ("id", SCHEDULE_ID)


def test_retry_schedule_passes_explicit_total_attempt_limit(monkeypatch):
    client = FakeClient(rpc_response={"status": "scheduled"})
    monkeypatch.setattr(service, "get_supabase_client", lambda: client)

    service.retry_schedule(SCHEDULE_ID, RETAINED_TOKEN, 6)

    assert client.rpc_name == "retry_failed_publication"
    assert client.rpc_params == {
        "p_schedule_id": SCHEDULE_ID,
        "p_lease_token": RETAINED_TOKEN,
        "p_max_attempts": 6,
    }


def test_retry_before_next_attempt_time_does_not_call_rpc():
    calls = []
    result = publishing.execute_retry(
        SCHEDULE_ID,
        state_fn=lambda _: due_state(
            next_attempt_at=(datetime.now(UTC) + timedelta(minutes=2)).isoformat()
        ),
        retry_fn=lambda *args: calls.append(args),
    )

    assert result == {"status": "retry_not_due"}
    assert calls == []


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        (None, "schedule_or_fence_missing"),
        (due_state(lease_token=None), "invalid_fencing_token"),
        (due_state(lease_token="not-a-uuid"), "invalid_fencing_token"),
        (due_state(lease_expires_at=datetime.now(UTC).isoformat()), "lease_requires_reconciliation"),
    ],
)
def test_missing_or_invalid_retained_token_is_rejected(state, reason):
    calls = []
    result = publishing.execute_retry(
        SCHEDULE_ID,
        state_fn=lambda _: state,
        retry_fn=lambda *args: calls.append(args),
    )

    assert result == {"status": "retry_unavailable", "reason": reason}
    assert calls == []


def test_retry_exhaustion_does_not_call_rpc(monkeypatch):
    monkeypatch.setattr(
        publishing,
        "settings",
        SimpleNamespace(youtube_sync_max_retries=2),
    )
    calls = []
    result = publishing.execute_retry(
        SCHEDULE_ID,
        state_fn=lambda _: due_state(attempts=3),
        retry_fn=lambda *args: calls.append(args),
    )

    assert result == {"status": "retry_exhausted"}
    assert calls == []


def test_eligible_retry_consumes_persisted_fence_and_uses_fresh_claim(monkeypatch):
    monkeypatch.setattr(
        publishing,
        "settings",
        SimpleNamespace(youtube_sync_max_retries=5),
    )
    retry_calls = []
    finish_calls = []
    publish_calls = []
    adapter_calls = []

    class FakeAdapter:
        def __init__(self, tables):
            assert tables == {}

        async def publish(self, access_token, content):
            adapter_calls.append((access_token, content))
            return {"id": "mock-post-9"}

    def claim(schedule_id):
        publish_calls.append(schedule_id)
        return {
            "lease_token": FRESH_TOKEN,
            "attempts": 3,
            "platform": "linkedin",
            "content": {"post": "A reviewable mock post", "hashtags": [], "call_to_action": ""},
        }

    def finish(schedule_id, lease_token, **kwargs):
        finish_calls.append((schedule_id, lease_token, kwargs))
        return {"status": "published"}

    def retry(schedule_id, lease_token, max_attempts):
        retry_calls.append((schedule_id, lease_token, max_attempts))
        return {"status": "scheduled"}

    def publish(schedule_id):
        return publishing.execute_schedule(
            schedule_id,
            adapter_factory=FakeAdapter,
            claim_fn=claim,
            finish_fn=finish,
        )

    result = publishing.execute_retry(
        SCHEDULE_ID,
        state_fn=lambda _: due_state(),
        retry_fn=retry,
        publish_fn=publish,
    )

    assert retry_calls == [(SCHEDULE_ID, RETAINED_TOKEN, 6)]
    assert publish_calls == [SCHEDULE_ID]
    assert adapter_calls == [(
        "mock",
        {"post": "A reviewable mock post", "hashtags": [], "call_to_action": ""},
    )]
    assert finish_calls == [(
        SCHEDULE_ID,
        FRESH_TOKEN,
        {
            "provider_post_id": "mock-post-9",
            "published_url": "https://www.linkedin.com/feed/update/mock-post-9/",
        },
    )]
    assert result == {
        "status": "retry_published",
        "provider_post_id": "mock-post-9",
    }


@pytest.mark.parametrize(
    ("publication", "expected"),
    [
        (None, {"status": "retry_scheduled_not_claimed"}),
        (
            {"status": "persistence_pending", "provider_post_id": "mock-id"},
            {
                "status": "retry_publication_failed",
                "publication_status": "persistence_pending",
            },
        ),
        (
            {"status": "failed", "error_code": "retry_exhausted"},
            {
                "status": "retry_publication_failed",
                "publication_status": "failed",
                "error_code": "retry_exhausted",
            },
        ),
    ],
)
def test_successful_retry_transition_reports_publication_outcome(publication, expected):
    result = publishing.execute_retry(
        SCHEDULE_ID,
        state_fn=lambda _: due_state(),
        retry_fn=lambda *_: {"status": "scheduled"},
        publish_fn=lambda _: publication,
    )

    assert result == expected


def test_successful_retry_transition_does_not_expose_unrecognized_publication_details():
    result = publishing.execute_retry(
        SCHEDULE_ID,
        state_fn=lambda _: due_state(),
        retry_fn=lambda *_: {"status": "scheduled"},
        publish_fn=lambda _: {
            "status": "unexpected provider detail",
            "error_code": "private exception data",
            "message": "secret token",
        },
    )

    assert result == {
        "status": "retry_publication_failed",
        "publication_status": "unknown",
    }


def test_duplicate_retry_invocation_cannot_consume_fence_twice():
    states = iter([due_state(), None])
    retries = []
    publications = []

    def state_fn(_):
        return next(states)

    def retry_fn(schedule_id, token, max_attempts):
        retries.append((schedule_id, token, max_attempts))
        return {"status": "scheduled"}

    def publish(schedule_id):
        publications.append(schedule_id)
        return {"status": "published"}

    first = publishing.execute_retry(
        SCHEDULE_ID,
        state_fn=state_fn,
        retry_fn=retry_fn,
        publish_fn=publish,
    )
    second = publishing.execute_retry(
        SCHEDULE_ID,
        state_fn=state_fn,
        retry_fn=retry_fn,
        publish_fn=publish,
    )

    assert first["status"] == "retry_published"
    assert second == {
        "status": "retry_unavailable",
        "reason": "schedule_or_fence_missing",
    }
    assert len(retries) == 1
    assert publications == [SCHEDULE_ID]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("40001", "retry_conflict"),
        ("P0001", "approval_rejected"),
        ("P0002", "schedule_missing"),
        ("XX999", "database_error"),
        (None, "database_error"),
    ],
)
def test_retry_rpc_api_errors_map_to_sanitized_outcomes(code, expected, caplog):
    def fail(*_args):
        raise APIError(
            {
                "message": f"secret token {RETAINED_TOKEN}",
                "code": code,
                "hint": "sensitive hint",
                "details": "sensitive database detail",
            }
        )

    result = publishing.execute_retry(
        SCHEDULE_ID,
        state_fn=lambda _: due_state(),
        retry_fn=fail,
    )

    assert result == {"status": expected}
    assert RETAINED_TOKEN not in str(result)
    assert "secret token" not in str(result)
    assert "sensitive database detail" not in str(result)
    assert RETAINED_TOKEN not in caplog.text


def test_retry_rpc_transport_error_is_database_error():
    result = publishing.execute_retry(
        SCHEDULE_ID,
        state_fn=lambda _: due_state(),
        retry_fn=lambda *_args: (_ for _ in ()).throw(TimeoutError("sensitive timeout")),
    )

    assert result == {"status": "database_error"}
    assert "sensitive timeout" not in str(result)


def test_unsupported_platform_never_calls_adapter():
    finished = []
    adapters = []

    result = publishing.execute_schedule(
        SCHEDULE_ID,
        adapter_factory=lambda _: adapters.append("called"),
        claim_fn=lambda _: {
            "lease_token": FRESH_TOKEN,
            "platform": "youtube",
            "content": {},
        },
        finish_fn=lambda schedule_id, token, **kwargs: finished.append(
            (schedule_id, token, kwargs)
        ),
    )

    assert result == {"status": "failed", "error_code": "unsupported_platform"}
    assert adapters == []
    assert finished == [(SCHEDULE_ID, FRESH_TOKEN, {"error_code": "unsupported_platform"})]


def test_provider_success_then_persistence_failure_stays_pending(caplog):
    publish_calls = []

    class FakeAdapter:
        def __init__(self, _tables):
            pass

        async def publish(self, _access_token, _content):
            publish_calls.append("provider")
            return {"id": "mock-success"}

    def fail_finish(_schedule_id, _token, **_kwargs):
        raise RuntimeError(f"secret-token={RETAINED_TOKEN}; provider response payload")

    result = publishing.execute_schedule(
        SCHEDULE_ID,
        adapter_factory=FakeAdapter,
        claim_fn=lambda _: {
            "lease_token": FRESH_TOKEN,
            "platform": "linkedin",
            "content": {"post": "Safe content", "hashtags": [], "call_to_action": ""},
        },
        finish_fn=fail_finish,
    )

    assert result == {"status": "persistence_pending", "provider_post_id": "mock-success"}
    assert publish_calls == ["provider"]
    assert RETAINED_TOKEN not in caplog.text
    assert "provider response payload" not in caplog.text


def test_retry_after_persistence_pending_does_not_republish():
    retry_calls = []
    publish_calls = []

    result = publishing.execute_retry(
        SCHEDULE_ID,
        state_fn=lambda _: due_state(
            lease_expires_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        ),
        retry_fn=lambda *args: retry_calls.append(args),
        publish_fn=lambda schedule_id: publish_calls.append(schedule_id),
    )

    assert result == {
        "status": "retry_unavailable",
        "reason": "lease_requires_reconciliation",
    }
    assert retry_calls == []
    assert publish_calls == []


def test_retry_task_is_manually_invocable_with_schedule_id_only(monkeypatch):
    calls = []
    monkeypatch.setattr(
        publishing,
        "execute_retry",
        lambda schedule_id: calls.append(schedule_id) or {"status": "retry_published"},
    )

    result = publishing.retry_failed_schedule.run(SCHEDULE_ID)

    assert result == {"status": "retry_published"}
    assert calls == [SCHEDULE_ID]
