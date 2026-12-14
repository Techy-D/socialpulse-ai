from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.services.publishing_queue import (
    drop_scheduled_post,
    list_publishing_queue,
    reschedule_schedule,
)

WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
SCHEDULE_ID = UUID("33333333-3333-3333-3333-333333333333")
ACTOR_ID = UUID("44444444-4444-4444-4444-444444444444")


class FakeResponse:
    def __init__(self, data):
        self.data = data


class FakeRPC:
    def __init__(self, response):
        self.response = response
        self.name = None
        self.params = None

    def execute(self):
        return FakeResponse(self.response)


class FakeTableQuery:
    def __init__(self, table, responses):
        self.table = table
        self.responses = responses
        self.filters = []
        self.operations = []

    def select(self, value):
        self.operations.append(("select", value))
        return self

    def eq(self, key, value):
        self.filters.append(("eq", key, value))
        return self

    def gte(self, key, value):
        self.filters.append(("gte", key, value))
        return self

    def lte(self, key, value):
        self.filters.append(("lte", key, value))
        return self

    def in_(self, key, value):
        self.filters.append(("in", key, value))
        return self

    def order(self, key):
        self.operations.append(("order", key))
        return self

    def range(self, start, end):
        self.operations.append(("range", start, end))
        return self

    def execute(self):
        return FakeResponse(self.responses[self.table])


class FakeClient:
    def __init__(self, responses=None, rpc_response=None):
        self.responses = responses or {}
        self.rpc_response = {} if rpc_response is None else rpc_response
        self.rpc_name = None
        self.rpc_params = None

    def rpc(self, name, params):
        self.rpc_name = name
        self.rpc_params = params
        return FakeRPC(self.rpc_response)

    def table(self, name):
        return FakeTableQuery(name, self.responses)


def test_reschedule_calls_rpc_with_expected_arguments():
    client = FakeClient(
        rpc_response={"schedule_id": str(SCHEDULE_ID), "status": "scheduled"}
    )
    scheduled_at = datetime(2027, 1, 10, 10, 0, tzinfo=UTC)

    result = reschedule_schedule(
        client,
        workspace_id=WORKSPACE_ID,
        schedule_id=SCHEDULE_ID,
        scheduled_at=scheduled_at,
        actor_id=ACTOR_ID,
    )

    assert result["status"] == "scheduled"
    assert client.rpc_name == "reschedule_schedule"
    assert client.rpc_params == {
        "p_workspace_id": str(WORKSPACE_ID),
        "p_schedule_id": str(SCHEDULE_ID),
        "p_scheduled_at": scheduled_at.isoformat(),
        "p_actor_id": str(ACTOR_ID),
    }


def test_drop_calls_rpc_with_expected_arguments():
    client = FakeClient(
        rpc_response={"schedule_id": str(SCHEDULE_ID), "status": "discarded"}
    )

    result = drop_scheduled_post(
        client,
        workspace_id=WORKSPACE_ID,
        schedule_id=SCHEDULE_ID,
        actor_id=ACTOR_ID,
        comment="No longer required",
    )

    assert result["status"] == "discarded"
    assert client.rpc_name == "drop_scheduled_post"
    assert client.rpc_params == {
        "p_workspace_id": str(WORKSPACE_ID),
        "p_schedule_id": str(SCHEDULE_ID),
        "p_actor_id": str(ACTOR_ID),
        "p_comment": "No longer required",
    }


def test_reschedule_rejects_non_dict_rpc_response():
    client = FakeClient(rpc_response=[])

    with pytest.raises(TypeError):
        reschedule_schedule(
            client,
            workspace_id=WORKSPACE_ID,
            schedule_id=SCHEDULE_ID,
            scheduled_at=datetime(2027, 1, 10, 10, 0, tzinfo=UTC),
            actor_id=ACTOR_ID,
        )


def test_drop_rejects_non_dict_rpc_response():
    client = FakeClient(rpc_response=[])

    with pytest.raises(TypeError):
        drop_scheduled_post(
            client,
            workspace_id=WORKSPACE_ID,
            schedule_id=SCHEDULE_ID,
            actor_id=ACTOR_ID,
        )


def test_list_queue_returns_schedules_with_draft_details():
    schedule = {
        "id": str(SCHEDULE_ID),
        "workspace_id": str(WORKSPACE_ID),
        "draft_id": "55555555-5555-5555-5555-555555555555",
        "scheduled_at": "2027-01-10T10:00:00+00:00",
    }
    draft = {
        "id": schedule["draft_id"],
        "platform": "instagram",
        "content": "Test post",
        "status": "scheduled",
    }
    client = FakeClient(
        responses={
            "schedules": [schedule],
            "drafts": [draft],
        }
    )

    result = list_publishing_queue(
        client,
        workspace_id=WORKSPACE_ID,
    )

    assert len(result) == 1
    assert result[0]["id"] == schedule["id"]
    assert result[0]["draft"]["platform"] == "instagram"
    assert result[0]["draft"]["status"] == "scheduled"


def test_list_queue_returns_empty_when_no_schedules():
    client = FakeClient(responses={"schedules": [], "drafts": []})

    result = list_publishing_queue(
        client,
        workspace_id=WORKSPACE_ID,
    )

    assert result == []