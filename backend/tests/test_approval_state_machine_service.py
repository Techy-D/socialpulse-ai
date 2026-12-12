from types import SimpleNamespace
from uuid import UUID

import pytest

from app.services.approval_state_machine import (
    DRAFT_STATUSES,
    transition_draft_status,
)

WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
DRAFT_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
ACTOR_ID = UUID("33333333-3333-3333-3333-333333333333")


class _RPCQuery:
    def __init__(self, response_data):
        self.response_data = response_data
        self.executed = False

    def execute(self):
        self.executed = True
        return SimpleNamespace(data=self.response_data)


class _Client:
    def __init__(self, response_data):
        self.response_data = response_data
        self.rpc_name = None
        self.rpc_params = None
        self.query = _RPCQuery(response_data)

    def rpc(self, name, params):
        self.rpc_name = name
        self.rpc_params = params
        return self.query


def test_all_ten_lifecycle_statuses_are_defined():
    assert DRAFT_STATUSES == (
        "draft",
        "awaiting_approval",
        "approved",
        "scheduled",
        "publishing",
        "published",
        "failed",
        "rejected",
        "rescheduled",
        "discarded",
    )


def test_transition_calls_atomic_database_function():
    result = {
        "draft_id": str(DRAFT_ID),
        "workspace_id": str(WORKSPACE_ID),
        "from_status": "draft",
        "to_status": "awaiting_approval",
        "actor_role": "member",
        "approval_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
        "updated_at": "2026-12-12T10:00:00+00:00",
    }
    client = _Client(result)

    response = transition_draft_status(
        client,
        workspace_id=WORKSPACE_ID,
        draft_id=DRAFT_ID,
        to_status="awaiting_approval",
        actor_id=ACTOR_ID,
        comment="Ready for review",
    )

    assert response == result
    assert client.rpc_name == "transition_draft_status"
    assert client.rpc_params == {
        "p_workspace_id": str(WORKSPACE_ID),
        "p_draft_id": str(DRAFT_ID),
        "p_to_status": "awaiting_approval",
        "p_actor_id": str(ACTOR_ID),
        "p_comment": "Ready for review",
    }
    assert client.query.executed is True


def test_transition_supports_system_actor():
    client = _Client({"to_status": "published"})

    transition_draft_status(
        client,
        workspace_id=WORKSPACE_ID,
        draft_id=DRAFT_ID,
        to_status="published",
        actor_id=None,
    )

    assert client.rpc_params["p_actor_id"] is None


def test_unsupported_status_is_rejected_before_rpc():
    client = _Client({})

    with pytest.raises(ValueError, match="Unsupported draft status"):
        transition_draft_status(
            client,
            workspace_id=WORKSPACE_ID,
            draft_id=DRAFT_ID,
            to_status="review",
            actor_id=ACTOR_ID,
        )

    assert client.rpc_name is None


def test_invalid_database_response_is_rejected():
    client = _Client(["not", "a", "dictionary"])

    with pytest.raises(TypeError, match="invalid response"):
        transition_draft_status(
            client,
            workspace_id=WORKSPACE_ID,
            draft_id=DRAFT_ID,
            to_status="awaiting_approval",
            actor_id=ACTOR_ID,
        )
