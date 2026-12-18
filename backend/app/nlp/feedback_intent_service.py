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
    orphan_sentiment_feedback_ids: list[str] = field(default_factory=list)
    orphan_intent_feedback_ids: list[str] = field(default_factory=list)
    unsupported_language_ids: list[str] = field(default_factory=list)
    persisted_count: int = 0
    verified_intent_count: int = 0
    selection_limit: int | None = None
    full_dataset_complete: bool | None = None
    complete: bool = False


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
        inventory = self.repository.load_all_feedback(boundary=boundary)
        sentiments = self.repository.load_sentiment_results()
        existing_intents = self.repository.load_intent_results()
        report = BackfillReport(selected_count=len(selected), selection_limit=limit)

        inventory_ids = {str(row.get("id")) for row in inventory if row.get("id") is not None}
        selected_ids = {str(row.get("id")) for row in selected if row.get("id") is not None}
        sentiment_by_feedback: dict[str, list[dict[str, Any]]] = defaultdict(list)
        intent_by_feedback: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in sentiments:
            key = row.get("feedback_id")
            if key is not None:
                sentiment_by_feedback[str(key)].append(row)
        for row in existing_intents:
            key = row.get("feedback_id")
            if key is not None:
                intent_by_feedback[str(key)].append(row)

        report.orphan_sentiment_feedback_ids = sorted(
            [key for key in sentiment_by_feedback if key not in inventory_ids]
            + (["<missing>"] if any(row.get("feedback_id") is None for row in sentiments) else [])
        )
        report.orphan_intent_feedback_ids = sorted(
            [key for key in intent_by_feedback if key not in inventory_ids]
            + (
                ["<missing>"]
                if any(row.get("feedback_id") is None for row in existing_intents)
                else []
            )
        )
        report.duplicate_sentiment_ids = sorted(
            key for key in selected_ids if len(sentiment_by_feedback.get(key, [])) > 1
        )
        report.duplicate_intent_ids = sorted(
            key for key in selected_ids if len(intent_by_feedback.get(key, [])) > 1
        )

        language_by_feedback: dict[str, str | None] = {}
        for feedback_id, rows in sentiment_by_feedback.items():
            # Duplicate sentiment rows remain untouched; newest metadata is used only for routing.
            latest = max(rows, key=lambda row: str(row.get("analyzed_at") or ""))
            language_by_feedback[feedback_id] = latest.get("language")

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
        write_attempt_ids: set[str] = set()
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
                write_attempt_ids.update(record["feedback_id"] for record in records)
                try:
                    self.repository.persist_intents(records)
                except RuntimeError as exc:
                    write_error_by_id.update(
                        (record["feedback_id"], str(exc)) for record in records
                    )

        # Read actual stored rows after writes, regardless of reported write counts.
        after_intents = self.repository.load_intent_results()
        after_by_feedback: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in after_intents:
            if row.get("feedback_id") is not None:
                after_by_feedback[str(row["feedback_id"])].append(row)
        report.duplicate_intent_ids = sorted(
            key for key in selected_ids if len(after_by_feedback.get(key, [])) > 1
        )
        report.missing_intent_ids = sorted(
            key for key in selected_ids if len(after_by_feedback.get(key, [])) == 0
        )
        report.verified_intent_count = sum(
            len(after_by_feedback.get(key, [])) == 1 for key in selected_ids
        )
        report.persisted_count = sum(
            len(after_by_feedback.get(key, [])) == 1 for key in write_attempt_ids
        )
        report.persistence_failures = [
            {
                "feedback_id": feedback_id,
                "reason": write_error_by_id.get(
                    feedback_id,
                    "intent result was not uniquely present after read-back",
                ),
            }
            for feedback_id in sorted(write_attempt_ids)
            if len(after_by_feedback.get(feedback_id, [])) != 1
        ]
        report.missing_sentiment_ids = sorted(
            key for key in selected_ids if not sentiment_by_feedback.get(key)
        )
        report.unresolved_feedback_ids = sorted(
            set(report.unresolved_feedback_ids) | set(report.missing_intent_ids)
        )
        report.complete = not any((
            report.missing_sentiment_ids,
            report.missing_intent_ids,
            report.duplicate_intent_ids,
            report.orphan_sentiment_feedback_ids,
            report.orphan_intent_feedback_ids,
            report.unsupported_language_ids,
            report.classification_failures,
            report.persistence_failures,
        ))
        report.full_dataset_complete = report.complete if limit is None else None
        return report
