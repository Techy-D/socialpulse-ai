from types import SimpleNamespace

import pytest

from scripts import backfill_feedback_intent


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--workspace-id", "00000000-0000-0000-0000-000000000001", "--all-workspaces"],
    ],
)
def test_cli_rejects_missing_or_conflicting_scope_before_loading_dependencies(
    monkeypatch, argv
):
    def fail_if_loaded():
        raise AssertionError("dependencies must not load for invalid scope")

    monkeypatch.setattr(backfill_feedback_intent, "_load_dependencies", fail_if_loaded)
    with pytest.raises(SystemExit) as exc_info:
        backfill_feedback_intent.main(argv)
    assert exc_info.value.code == 2


def test_cli_accepts_one_valid_workspace_uuid():
    args = backfill_feedback_intent.parse_args(
        ["--workspace-id", "00000000-0000-0000-0000-000000000001"]
    )
    assert args.workspace_id == "00000000-0000-0000-0000-000000000001"
    assert args.all_workspaces is False


def test_cli_accepts_explicit_all_workspaces_scope():
    args = backfill_feedback_intent.parse_args(["--all-workspaces"])
    assert args.workspace_id is None
    assert args.all_workspaces is True


def test_cli_accepts_total_feedback_limit():
    args = backfill_feedback_intent.parse_args(["--all-workspaces", "--limit", "10"])
    assert args.limit == 10


@pytest.mark.asyncio
async def test_cli_reports_pilot_completion_without_claiming_full_completion(monkeypatch, capsys):
    report = SimpleNamespace(
        selected_count=10,
        classified_count=10,
        skipped_existing_count=0,
        persisted_count=10,
        verified_intent_count=10,
        complete=True,
        selection_limit=10,
        unresolved_feedback_ids=[],
        missing_sentiment_ids=[],
        missing_intent_ids=[],
        missing_feedback_ids=[],
        changed_feedback_ids=[],
        new_feedback_ids=[],
        changed_existing_intent_ids=[],
        duplicate_sentiment_ids=[],
        duplicate_intent_ids=[],
        orphan_sentiment_feedback_ids=[],
        orphan_intent_feedback_ids=[],
        unsupported_language_ids=[],
        classification_failures=[],
        persistence_failures=[],
    )

    class FakeRepository:
        def __init__(self, *, page_size):
            self.page_size = page_size

    class FakeClassifier:
        def __init__(self, *, provider, request_timeout_seconds, provider_retries):
            assert provider == "ollama"
            assert request_timeout_seconds == 600
            assert provider_retries == 1
            self.provider = provider
            self.request_timeout_seconds = request_timeout_seconds
            self.provider_retries = provider_retries

    class FakeService:
        def __init__(self, repository, classifier, *, batch_size, max_concurrency):
            assert max_concurrency == 1
            self.max_concurrency = max_concurrency
            self.classifier = classifier

        async def run(self, *, workspace_id, all_workspaces, limit):
            assert all_workspaces and workspace_id is None and limit == 10
            return report

    monkeypatch.setattr(
        backfill_feedback_intent,
        "_load_dependencies",
        lambda: (FakeClassifier, FakeRepository, FakeService),
    )
    args = backfill_feedback_intent.parse_args(
        ["--all-workspaces", "--limit", "10", "--provider", "ollama"]
    )

    exit_code = await backfill_feedback_intent._run(args)
    output = capsys.readouterr().out

    assert exit_code == 0
    assert "Pilot completion: complete" in output
    assert "Full-dataset completion: not verified" in output
    assert "separate reads" in output


def test_cli_rejects_invalid_workspace_uuid_and_batch_over_repository_limit():
    with pytest.raises(SystemExit) as bad_uuid:
        backfill_feedback_intent.parse_args(["--workspace-id", "not-a-uuid"])
    assert bad_uuid.value.code == 2

    with pytest.raises(SystemExit) as bad_batch:
        backfill_feedback_intent.parse_args(
            ["--all-workspaces", "--batch-size", "101"]
        )
    assert bad_batch.value.code == 2


@pytest.mark.parametrize("value", ["0", "-1", "invalid"])
def test_cli_rejects_invalid_limit(value):
    with pytest.raises(SystemExit) as exc_info:
        backfill_feedback_intent.parse_args(["--all-workspaces", "--limit", value])
    assert exc_info.value.code == 2
