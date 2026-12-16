from datetime import UTC, datetime
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.api.v1 import audience
from app.core.auth import require_workspace
from app.main import app
from app.nlp.topic_models import (
    TopicAnalysisResult,
    TopicEvaluation,
    TopicStatus,
)

WORKSPACE_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")


class FakeTopicService:
    def __init__(self):
        self.received_input = None

    async def analyze(self, topic_input):
        self.received_input = topic_input
        return TopicAnalysisResult(
            workspace_id=topic_input.workspace_id,
            status=TopicStatus.EMPTY,
            document_count=0,
            themes=[],
            clusters=[],
            evaluation=TopicEvaluation(
                document_count=0,
                clustered_document_count=0,
                outlier_count=0,
                cluster_count=0,
                coverage=0,
                outlier_rate=0,
                average_cluster_size=0,
            ),
            generated_at=datetime.now(UTC),
            warnings=[],
        )


@pytest.fixture
def api_client(monkeypatch):
    service = FakeTopicService()

    app.dependency_overrides[require_workspace] = lambda: WORKSPACE_ID
    app.dependency_overrides[audience.get_topic_analysis_service] = lambda: service

    monkeypatch.setattr(
        audience,
        "get_supabase_client",
        lambda: object(),
    )
    monkeypatch.setattr(
        audience,
        "load_topic_documents",
        lambda client, workspace_id: [],
    )

    with TestClient(app) as client:
        yield client, service

    app.dependency_overrides.clear()


def test_themes_endpoint_returns_analysis(api_client):
    client, service = api_client

    response = client.post(
        f"/api/v1/audience/themes?workspace_id={WORKSPACE_ID}",
        json={
            "min_cluster_size": 3,
            "min_topic_size": 3,
            "top_n_words": 10,
            "language": "multilingual",
        },
    )

    assert response.status_code == 200
    assert response.json()["status"] == "empty"
    assert response.json()["document_count"] == 0
    assert service.received_input.workspace_id == WORKSPACE_ID
    assert service.received_input.documents == []


def test_themes_endpoint_rejects_invalid_cluster_size(api_client):
    client, _ = api_client

    response = client.post(
        f"/api/v1/audience/themes?workspace_id={WORKSPACE_ID}",
        json={
            "min_cluster_size": 1,
            "min_topic_size": 1,
            "top_n_words": 10,
            "language": "multilingual",
        },
    )

    assert response.status_code == 422


def test_themes_endpoint_rejects_unknown_request_fields(api_client):
    client, _ = api_client

    response = client.post(
        f"/api/v1/audience/themes?workspace_id={WORKSPACE_ID}",
        json={
            "min_cluster_size": 3,
            "min_topic_size": 3,
            "top_n_words": 10,
            "language": "multilingual",
            "unexpected": True,
        },
    )

    assert response.status_code == 422
