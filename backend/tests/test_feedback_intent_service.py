import pytest

from app.nlp.feedback_intent_classifier import FeedbackIntentClassifier, IntentClassification
from app.nlp.feedback_intent_repository import FeedbackInventoryBoundary
from app.nlp.feedback_intent_service import FeedbackIntentService


class FakeRepository:
    def __init__(self):
        self.feedback = [
            {"id": "f1", "workspace_id": "w1", "content": "A clear comment"},
            {"id": "f2", "workspace_id": "w1", "content": "Another comment"},
            {"id": "f3", "workspace_id": "w2", "content": "Not demo-only"},
        ]
        self.sentiments = [
            {
                "feedback_id": row["id"],
                "language": "en",
                "model_name": "demo-seed-v1",
                "analyzed_at": "2026-01-01",
            }
            for row in self.feedback
        ]
        self.intents = [{"id": "i2", "feedback_id": "f2", "intent_label": "praise"}]
        self.fail_write = False
        self.partial_write = False
        self.persist_calls = 0
        self.read_calls = 0
        self.boundary_calls = 0
        self.requested_limit = None

    def capture_feedback_boundary(self):
        self.boundary_calls += 1
        return FeedbackInventoryBoundary("f3", "2026-01-01T00:00:00+00:00")

    def load_feedback(self, *, workspace_id=None, all_workspaces=False, boundary=None, limit=None):
        self.read_calls += 1
        self.requested_limit = limit
        if workspace_id:
            feedback = [row for row in self.feedback if row["workspace_id"] == workspace_id]
        else:
            feedback = list(self.feedback)
        return feedback[:limit] if limit is not None else feedback

    def load_all_feedback(self, *, boundary=None):
        return list(self.feedback)

    def load_sentiment_results(self):
        return list(self.sentiments)

    def load_intent_results(self):
        return list(self.intents)

    def persist_intents(self, records):
        self.persist_calls += 1
        if self.fail_write:
            raise RuntimeError("simulated batch failure")
        records_to_write = records[:1] if self.partial_write else records
        for record in records_to_write:
            self.intents = [
                row for row in self.intents if row["feedback_id"] != record["feedback_id"]
            ]
            self.intents.append({"id": f"i-{record['feedback_id']}", **record})
        if self.partial_write:
            raise RuntimeError("simulated failure after first record was written")
        return len(records)


class FakeClassifier:
    def __init__(self, unresolved=()):
        self.calls = []
        self.unresolved = set(unresolved)

    async def classify(self, text, language):
        self.calls.append((text, language))
        if text in self.unresolved:
            return IntentClassification(None, language, "unresolved", None, "fake unresolved")
        return IntentClassification("question", language, "rule", "feedback-intent-rules-v1")


@pytest.mark.asyncio
async def test_backfill_all_feedback_skips_existing_and_verifies_readback():
    repo, classifier = FakeRepository(), FakeClassifier()
    report = await FeedbackIntentService(repo, classifier, batch_size=1).run(
        all_workspaces=True
    )
    assert report.complete
    assert report.selected_count == 3
    assert report.skipped_existing_count == 1
    assert report.classified_count == 2
    assert report.verified_intent_count == 3
    assert len(classifier.calls) == 2
    assert {row["feedback_id"] for row in repo.intents} == {"f1", "f2", "f3"}


@pytest.mark.asyncio
async def test_limited_pilot_reports_selected_scope_without_claiming_full_completion():
    repo, classifier = FakeRepository(), FakeClassifier()

    report = await FeedbackIntentService(repo, classifier).run(
        all_workspaces=True,
        limit=2,
    )

    assert repo.requested_limit == 2
    assert report.selected_count == 2
    assert report.complete
    assert report.full_dataset_complete is None
    assert report.selection_limit == 2
    assert report.missing_intent_ids == []
    assert {row["feedback_id"] for row in repo.intents} == {"f1", "f2"}


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1, True, "2"])
async def test_service_rejects_invalid_limit_before_repository_reads(limit):
    repo, classifier = FakeRepository(), FakeClassifier()
    with pytest.raises(ValueError, match="positive integer"):
        await FeedbackIntentService(repo, classifier).run(
            all_workspaces=True,
            limit=limit,
        )
    assert repo.read_calls == 0
    assert repo.boundary_calls == 0


@pytest.mark.asyncio
async def test_workspace_scope_and_unsupported_language_are_reported():
    repo, classifier = FakeRepository(), FakeClassifier()
    repo.sentiments[0]["language"] = "fr"
    report = await FeedbackIntentService(repo, classifier).run(workspace_id="w1")
    assert report.selected_count == 2
    assert report.unsupported_language_ids == ["f1"]
    assert "f1" in report.missing_intent_ids
    assert not report.complete
    assert len(classifier.calls) == 0


@pytest.mark.asyncio
async def test_partial_write_failure_is_incomplete_and_rerun_recovers():
    repo, classifier = FakeRepository(), FakeClassifier()
    repo.partial_write = True
    first = await FeedbackIntentService(repo, classifier, batch_size=2).run(
        all_workspaces=True
    )
    assert not first.complete
    assert first.persisted_count == 1
    assert first.persistence_failures == [
        {
            "feedback_id": "f3",
            "reason": "simulated failure after first record was written",
        }
    ]
    assert first.missing_intent_ids == ["f3"]

    repo.partial_write = False
    second = await FeedbackIntentService(repo, classifier).run(all_workspaces=True)
    assert second.complete
    assert second.skipped_existing_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("intent_label", "complaint"), ("model_name", "other-model")])
async def test_conflicting_readback_is_not_counted_as_persisted(field, value):
    class ConflictingRepository(FakeRepository):
        def persist_intents(self, records):
            count = super().persist_intents(records)
            for row in self.intents:
                if row["feedback_id"] == "f1":
                    row[field] = value
            return count

    report = await FeedbackIntentService(ConflictingRepository(), FakeClassifier()).run(
        all_workspaces=True
    )

    assert not report.complete
    assert report.persisted_count == 1
    assert report.verified_intent_count == 2
    assert report.unresolved_feedback_ids == ["f1"]
    assert [failure["feedback_id"] for failure in report.persistence_failures] == ["f1"]
    assert "differs" in report.persistence_failures[0]["reason"]


@pytest.mark.asyncio
async def test_concurrent_inventory_changes_are_reported_without_false_orphans():
    class ChangingRepository(FakeRepository):
        def persist_intents(self, records):
            count = super().persist_intents(records)
            self.feedback = [
                {**row, "content": "Edited comment"} if row["id"] == "f1" else row
                for row in self.feedback if row["id"] != "f3"
            ]
            self.feedback.append({"id": "f4", "workspace_id": "w2", "content": "New comment"})
            self.sentiments = [row for row in self.sentiments if row["feedback_id"] != "f3"]
            self.sentiments.append({"feedback_id": "f4", "language": "en"})
            self.intents = [row for row in self.intents if row["feedback_id"] != "f3"]
            self.intents.append({"feedback_id": "f4", "intent_label": "neutral"})
            return count

    report = await FeedbackIntentService(ChangingRepository(), FakeClassifier()).run(
        all_workspaces=True
    )

    assert not report.complete
    assert report.missing_feedback_ids == ["f3"]
    assert report.changed_feedback_ids == ["f1"]
    assert report.new_feedback_ids == ["f4"]
    assert report.missing_sentiment_ids == ["f3"]
    assert report.orphan_sentiment_feedback_ids == []
    assert report.orphan_intent_feedback_ids == []


@pytest.mark.asyncio
async def test_changed_routing_language_is_reported_after_readback():
    class ChangingLanguageRepository(FakeRepository):
        def persist_intents(self, records):
            count = super().persist_intents(records)
            self.sentiments = [
                {**row, "language": "hi"} if row["feedback_id"] == "f1" else row
                for row in self.sentiments
            ]
            return count

    report = await FeedbackIntentService(ChangingLanguageRepository(), FakeClassifier()).run(
        all_workspaces=True, limit=2
    )

    assert not report.complete
    assert report.changed_feedback_ids == ["f1"]
    assert report.new_feedback_ids == []


@pytest.mark.asyncio
async def test_changed_existing_intent_is_reported_without_replacing_it():
    class ChangingIntentRepository(FakeRepository):
        def persist_intents(self, records):
            count = super().persist_intents(records)
            self.intents = [
                {**row, "intent_label": "neutral"} if row["feedback_id"] == "f2" else row
                for row in self.intents
            ]
            return count

    repo = ChangingIntentRepository()
    report = await FeedbackIntentService(repo, FakeClassifier()).run(all_workspaces=True)

    assert not report.complete
    assert report.changed_existing_intent_ids == ["f2"]
    assert report.unresolved_feedback_ids == ["f2"]
    assert report.skipped_existing_count == 1
    assert next(row for row in repo.intents if row["feedback_id"] == "f2")["intent_label"] == "neutral"


@pytest.mark.asyncio
async def test_one_llm_timeout_keeps_batch_incomplete_and_rerun_retries_only_failed_row():
    repo = FakeRepository()

    async def first_generate(messages, **kwargs):
        if "A clear comment" in messages[1]["content"]:
            raise TimeoutError()
        return {
            "content": '{"status":"classified","intent_label":"question"}',
            "model": "qwen3:8b",
        }

    first_classifier = FeedbackIntentClassifier(
        provider="ollama",
        generate_function=first_generate,
        provider_retries=0,
    )
    first = await FeedbackIntentService(repo, first_classifier).run(all_workspaces=True)

    assert not first.complete
    assert first.persisted_count == 1
    assert first.missing_intent_ids == ["f1"]
    assert any(
        row["feedback_id"] == "f1" and "TimeoutError" in row["reason"]
        for row in first.classification_failures
    )
    assert {row["feedback_id"] for row in repo.intents} == {"f2", "f3"}

    async def retry_generate(*args, **kwargs):
        return {
            "content": '{"status":"classified","intent_label":"question"}',
            "model": "qwen3:8b",
        }

    second = await FeedbackIntentService(
        repo,
        FeedbackIntentClassifier(provider="ollama", generate_function=retry_generate),
    ).run(all_workspaces=True)

    assert second.complete
    assert second.skipped_existing_count == 2
    assert second.persisted_count == 1
    assert {row["feedback_id"] for row in repo.intents} == {"f1", "f2", "f3"}


@pytest.mark.asyncio
async def test_pilot_rerun_skips_six_existing_rows_and_retries_four_failures():
    repo = FakeRepository()
    repo.feedback = [
        {"id": f"pilot-{index}", "workspace_id": "w1", "content": f"Pilot comment {index}"}
        for index in range(10)
    ]
    repo.sentiments = [
        {
            "feedback_id": row["id"],
            "language": "en",
            "model_name": "demo-seed-v1",
            "analyzed_at": "2026-01-01",
        }
        for row in repo.feedback
    ]
    repo.intents = [
        {"id": f"intent-{index}", "feedback_id": f"pilot-{index}", "intent_label": "neutral"}
        for index in range(6)
    ]
    failures = {f"Pilot comment {index}" for index in range(6, 10)}
    first_calls = []

    async def first_generate(messages, **kwargs):
        first_calls.append(messages[1]["content"])
        if any(text in messages[1]["content"] for text in failures):
            raise TimeoutError()
        raise AssertionError("only the four missing rows should be classified")

    first = await FeedbackIntentService(
        repo,
        FeedbackIntentClassifier(
            provider="ollama",
            generate_function=first_generate,
            provider_retries=0,
        ),
        batch_size=10,
    ).run(all_workspaces=True, limit=10)

    assert not first.complete
    assert first.skipped_existing_count == 6
    assert len(first.unresolved_feedback_ids) == 4
    assert len(first_calls) == 4
    assert {row["feedback_id"] for row in repo.intents} == {
        f"pilot-{index}" for index in range(6)
    }

    retry_calls = []

    async def retry_generate(messages, **kwargs):
        retry_calls.append(messages[1]["content"])
        return {
            "content": '{"status":"classified","intent_label":"question"}',
            "model": "qwen3:8b",
        }

    second = await FeedbackIntentService(
        repo,
        FeedbackIntentClassifier(provider="ollama", generate_function=retry_generate),
        batch_size=10,
    ).run(all_workspaces=True, limit=10)

    assert second.complete
    assert second.skipped_existing_count == 6
    assert second.persisted_count == 4
    assert len(retry_calls) == 4
    assert {row["feedback_id"] for row in repo.intents} == {
        f"pilot-{index}" for index in range(10)
    }


@pytest.mark.asyncio
async def test_audit_reports_missing_sentiment_duplicates_and_orphans():
    repo, classifier = FakeRepository(), FakeClassifier()
    repo.sentiments.extend([
        {"feedback_id": "f1", "language": "en", "analyzed_at": "2026-01-02"},
        {"feedback_id": "ghost", "language": "en"},
    ])
    repo.sentiments = [row for row in repo.sentiments if row["feedback_id"] != "f3"]
    repo.intents.append({"feedback_id": "ghost-intent", "intent_label": "neutral"})
    report = await FeedbackIntentService(repo, classifier).run(all_workspaces=True)
    assert report.duplicate_sentiment_ids == ["f1"]
    assert report.missing_sentiment_ids == ["f3"]
    assert report.orphan_sentiment_feedback_ids == ["ghost"]
    assert report.orphan_intent_feedback_ids == ["ghost-intent"]
    assert not report.complete


@pytest.mark.asyncio
async def test_duplicate_intent_results_are_reported_without_replacement():
    repo, classifier = FakeRepository(), FakeClassifier()
    repo.intents.extend([
        {"id": "i2-duplicate", "feedback_id": "f2", "intent_label": "question"},
    ])
    report = await FeedbackIntentService(repo, classifier).run(workspace_id="w1")
    assert report.duplicate_intent_ids == ["f2"]
    assert not report.complete
    assert sum(row["feedback_id"] == "f2" for row in repo.intents) == 2


@pytest.mark.asyncio
async def test_unresolved_classification_is_not_persisted():
    repo, classifier = FakeRepository(), FakeClassifier(unresolved={"A clear comment"})
    report = await FeedbackIntentService(repo, classifier).run(workspace_id="w1")
    assert not report.complete
    assert "f1" in report.unresolved_feedback_ids
    assert "f1" not in {row["feedback_id"] for row in repo.intents}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("workspace_id", "all_workspaces"),
    [(None, False), ("w1", True)],
)
async def test_service_requires_explicit_scope_before_repository_reads(
    workspace_id, all_workspaces
):
    repo, classifier = FakeRepository(), FakeClassifier()
    with pytest.raises(ValueError, match="exactly one"):
        await FeedbackIntentService(repo, classifier).run(
            workspace_id=workspace_id,
            all_workspaces=all_workspaces,
        )
    assert repo.read_calls == 0
    assert repo.boundary_calls == 0


@pytest.mark.asyncio
async def test_llm_abstention_is_reported_and_not_persisted():
    repo = FakeRepository()

    async def fake_generate(*args, **kwargs):
        return {
            "content": '{"status":"abstain","intent_label":null}',
            "model": "mock-model",
        }

    classifier = FeedbackIntentClassifier(generate_function=fake_generate)
    report = await FeedbackIntentService(repo, classifier).run(workspace_id="w1")

    assert not report.complete
    assert "f1" in report.unresolved_feedback_ids
    assert any("abstained" in entry["reason"] for entry in report.classification_failures)
    assert "f1" not in {row["feedback_id"] for row in repo.intents}


def test_service_rejects_write_batch_larger_than_repository_limit():
    repo, classifier = FakeRepository(), FakeClassifier()
    with pytest.raises(ValueError, match="100"):
        FeedbackIntentService(repo, classifier, batch_size=101)
