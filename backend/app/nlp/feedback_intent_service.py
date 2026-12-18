"""Batch orchestration and read-back verification for intent backfills."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from app.nlp.feedback_intent_classifier import FeedbackIntentClassifier
from app.nlp.feedback_intent_repository import (
    INTENT_WRITE_BATCH_SIZE,
    FeedbackInventoryBoundary,
)
from app.nlp.model_registry import get_model_config


@dataclass
class BackfillReport:
    """Auditable counts and record IDs from one backfill attempt."""

    selected_count: int = 0
    classified_count: int = 0
    skipped_existing_count: int = 0
    unresolved_feedback_ids: list[str] = field(default_factory=list)
    classification_failures: list[dict[str, str]] = field(default_factory=list)
    persistence_failures: list[dict[str, str]] = field(default_factory=list)
    missing_sentiment_ids: list[str] = field(default_factory=list)
    missing_intent_ids: list[str] = field(default_factory=list)
    duplicate_sentiment_ids: list[str] = field(default_factory=list)
    duplicate_intent_ids: list[str] = field(default_factory=list)
    missing_feedback_ids: list[str] = field(default_factory=list)
    changed_feedback_ids: list[str] = field(default_factory=list)
    new_feedback_ids: list[str] = field(default_factory=list)
    changed_existing_intent_ids: list[str] = field(default_factory=list)
    orphan_sentiment_feedback_ids: list[str] = field(default_factory=list)
    orphan_intent_feedback_ids: list[str] = field(default_factory=list)
    unsupported_language_ids: list[str] = field(default_factory=list)
    persisted_count: int = 0
    verified_intent_count: int = 0
    selection_limit: int | None = None
    full_dataset_complete: bool | None = None
    complete: bool = False


def _by_feedback(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Group result rows by feedback ID, excluding missing references."""
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row.get("feedback_id") is not None:
            grouped[str(row["feedback_id"])].append(row)
    return grouped


def _languages(sentiments: dict[str, list[dict[str, Any]]]) -> dict[str, str | None]:
    """Use the latest sentiment metadata for routing without changing it."""
    return {
        feedback_id: max(
            rows, key=lambda row: (str(row.get("analyzed_at") or ""), str(row.get("id") or ""))
        ).get("language")
        for feedback_id, rows in sentiments.items()
    }


class FeedbackIntentService:
    """Classify missing intents in bounded batches, then verify stored state."""

    def __init__(
        self,
        repository: Any,
        classifier: FeedbackIntentClassifier,
        *,
        batch_size: int = 100,
        max_concurrency: int = 3,
    ) -> None:
        if batch_size < 1 or batch_size > INTENT_WRITE_BATCH_SIZE:
            raise ValueError(
                f"batch_size must be between 1 and {INTENT_WRITE_BATCH_SIZE}"
            )
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        self.repository = repository
        self.classifier = classifier
        self.batch_size = batch_size
        self.max_concurrency = max_concurrency

    async def run(
        self,
        *,
        workspace_id: str | None = None,
        all_workspaces: bool = False,
        limit: int | None = None,
    ) -> BackfillReport:
        """Backfill selected feedback; a limit verifies only the selected pilot scope."""
        if (workspace_id is not None) == all_workspaces:
            raise ValueError("provide exactly one of workspace_id or all_workspaces=True")
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 1):
            raise ValueError("limit must be a positive integer")
        boundary: FeedbackInventoryBoundary = self.repository.capture_feedback_boundary()
        selected = self.repository.load_feedback(
            workspace_id=workspace_id,
            all_workspaces=all_workspaces,
            boundary=boundary,
            limit=limit,
        )
        sentiments = self.repository.load_sentiment_results()
        existing_intents = self.repository.load_intent_results()
        report = BackfillReport(selected_count=len(selected), selection_limit=limit)

        selected_ids = {str(row.get("id")) for row in selected if row.get("id") is not None}
        sentiment_by_feedback = _by_feedback(sentiments)
        intent_by_feedback = _by_feedback(existing_intents)
        report.duplicate_sentiment_ids = sorted(
            key for key in selected_ids if len(sentiment_by_feedback.get(key, [])) > 1
        )
        report.duplicate_intent_ids = sorted(
            key for key in selected_ids if len(intent_by_feedback.get(key, [])) > 1
        )

        language_by_feedback = _languages(sentiment_by_feedback)

        to_classify: list[dict[str, Any]] = []
        for row in selected:
            raw_id = row.get("id")
            if raw_id is None:
                report.classification_failures.append(
                    {"feedback_id": "<missing>", "reason": "feedback row has no ID"}
                )
                continue
            feedback_id = str(raw_id)
            sentiment_rows = sentiment_by_feedback.get(feedback_id, [])
            if not sentiment_rows:
                report.missing_sentiment_ids.append(feedback_id)
            current_intents = intent_by_feedback.get(feedback_id, [])
            if len(current_intents) == 1:
                report.skipped_existing_count += 1
                continue
            if len(current_intents) > 1:
                report.classification_failures.append(
                    {"feedback_id": feedback_id, "reason": "duplicate intent results"}
                )
                continue
            language = language_by_feedback.get(feedback_id)
            if not isinstance(language, str) or not language.strip():
                report.unsupported_language_ids.append(feedback_id)
                report.classification_failures.append(
                    {"feedback_id": feedback_id, "reason": "missing language metadata"}
                )
                continue
            try:
                get_model_config(language)
            except (TypeError, ValueError):
                report.unsupported_language_ids.append(feedback_id)
                report.classification_failures.append(
                    {
                        "feedback_id": feedback_id,
                        "reason": f"unsupported language metadata: {language!r}",
                    }
                )
                continue
            to_classify.append(
                {"feedback_id": feedback_id, "content": row.get("content"), "language": language}
            )

        semaphore = asyncio.Semaphore(self.max_concurrency)
        expected_writes: dict[str, tuple[str, str]] = {}
        write_error_by_id: dict[str, str] = {}

        async def classify_one(row: Mapping[str, Any]) -> tuple[str, Any]:
            async with semaphore:
                outcome = await self.classifier.classify(row.get("content"), row["language"])
                return row["feedback_id"], outcome

        for start in range(0, len(to_classify), self.batch_size):
            batch = to_classify[start : start + self.batch_size]
            outcomes = await asyncio.gather(*(classify_one(row) for row in batch))
            records: list[dict[str, Any]] = []
            for feedback_id, outcome in outcomes:
                if not outcome.resolved or outcome.intent_label is None or not outcome.model_name:
                    reason = outcome.failure_reason or "classification unresolved"
                    report.classification_failures.append(
                        {"feedback_id": feedback_id, "reason": reason}
                    )
                    report.unresolved_feedback_ids.append(feedback_id)
                    continue
                records.append({
                    "feedback_id": feedback_id,
                    "intent_label": outcome.intent_label,
                    "model_name": outcome.model_name,
                })
            if records:
                report.classified_count += len(records)
                expected_writes.update(
                    (record["feedback_id"], (record["intent_label"], record["model_name"]))
                    for record in records
                )
                try:
                    self.repository.persist_intents(records)
                except RuntimeError as exc:
                    write_error_by_id.update(
                        (record["feedback_id"], str(exc)) for record in records
                    )

        # These reads are separate queries, not a transaction snapshot. Reading
        # inventory last reduces false orphan reports for newly created parents.
        after_intents = self.repository.load_intent_results()
        after_sentiments = self.repository.load_sentiment_results()
        inventory = self.repository.load_all_feedback()
        inventory_by_id = {str(row["id"]): row for row in inventory if row.get("id") is not None}
        after_by_feedback = _by_feedback(after_intents)
        after_sentiment_by_feedback = _by_feedback(after_sentiments)
        after_languages = _languages(after_sentiment_by_feedback)
        report.missing_feedback_ids = sorted(selected_ids - inventory_by_id.keys())
        report.changed_feedback_ids = sorted(
            str(row["id"])
            for row in selected
            if row.get("id") is not None
            and (current := inventory_by_id.get(str(row["id"]))) is not None
            and (
                any(row.get(key) != current.get(key) for key in ("content", "workspace_id"))
                or language_by_feedback.get(str(row["id"])) != after_languages.get(str(row["id"]))
            )
        )
        if limit is None:
            current_scope_ids = {
                key for key, row in inventory_by_id.items()
                if all_workspaces or row.get("workspace_id") == workspace_id
            }
            report.new_feedback_ids = sorted(current_scope_ids - selected_ids)
        report.orphan_sentiment_feedback_ids = sorted(
            [key for key in after_sentiment_by_feedback if key not in inventory_by_id]
            + (["<missing>"] if any(row.get("feedback_id") is None for row in after_sentiments) else [])
        )
        report.orphan_intent_feedback_ids = sorted(
            [key for key in after_by_feedback if key not in inventory_by_id]
            + (["<missing>"] if any(row.get("feedback_id") is None for row in after_intents) else [])
        )
        report.duplicate_sentiment_ids = sorted(
            key for key in selected_ids if len(after_sentiment_by_feedback.get(key, [])) > 1
        )
        report.duplicate_intent_ids = sorted(
            key for key in selected_ids if len(after_by_feedback.get(key, [])) > 1
        )
        report.missing_intent_ids = sorted(
            key for key in selected_ids if len(after_by_feedback.get(key, [])) == 0
        )
        intent_fields = ("id", "intent_label", "model_name", "classified_at")
        report.changed_existing_intent_ids = sorted(
            key for key in selected_ids
            if len(before := intent_by_feedback.get(key, [])) == 1
            and len(after := after_by_feedback.get(key, [])) == 1
            and any(before[0].get(field) != after[0].get(field) for field in intent_fields)
        )
        matching_writes = {
            key for key, expected in expected_writes.items()
            if len(rows := after_by_feedback.get(key, [])) == 1
            and (rows[0].get("intent_label"), rows[0].get("model_name")) == expected
        }
        report.persisted_count = len(matching_writes)
        report.verified_intent_count = sum(
            len(after_by_feedback.get(key, [])) == 1
            and (key not in expected_writes or key in matching_writes)
            for key in selected_ids
        )
        report.persistence_failures = [
            {
                "feedback_id": feedback_id,
                "reason": write_error_by_id.get(
                    feedback_id,
                    "stored intent is missing, duplicated, or differs from the expected label or model",
                ),
            }
            for feedback_id in sorted(expected_writes)
            if feedback_id not in matching_writes
        ]
        report.missing_sentiment_ids = sorted(
            key for key in selected_ids if not after_sentiment_by_feedback.get(key)
        )
        report.unresolved_feedback_ids = sorted(
            set(report.unresolved_feedback_ids) | set(report.missing_intent_ids)
            | (set(expected_writes) - matching_writes)
            | set(report.missing_feedback_ids) | set(report.changed_feedback_ids)
            | set(report.changed_existing_intent_ids)
        )
        report.complete = not any((
            report.missing_sentiment_ids,
            report.missing_intent_ids,
            report.missing_feedback_ids,
            report.changed_feedback_ids,
            report.new_feedback_ids,
            report.changed_existing_intent_ids,
            report.duplicate_intent_ids,
            report.orphan_sentiment_feedback_ids,
            report.orphan_intent_feedback_ids,
            report.unsupported_language_ids,
            report.classification_failures,
            report.persistence_failures,
        ))
        report.full_dataset_complete = report.complete if limit is None else None
        return report
