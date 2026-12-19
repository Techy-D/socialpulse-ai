"""Operator-started, verified backfill for separate feedback intent results."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID


def _positive_int(value: str) -> int:
    try:
        result = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if result < 1:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return result


def _nonnegative_int(value: str) -> int:
    try:
        result = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if result < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return result


def _workspace_uuid(value: str) -> str:
    try:
        return str(UUID(value))
    except (AttributeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("must be a valid UUID") from exc


def _batch_size(value: str) -> int:
    result = _positive_int(value)
    if result > 100:
        raise argparse.ArgumentTypeError("must not exceed 100")
    return result


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse options, requiring explicit workspace scope before dependencies load."""
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--workspace-id", type=_workspace_uuid)
    scope.add_argument("--all-workspaces", action="store_true")
    parser.add_argument("--page-size", type=_positive_int, default=500)
    parser.add_argument(
        "--limit",
        type=_positive_int,
        help="maximum total feedback rows to select for a pilot run",
    )
    parser.add_argument("--batch-size", type=_batch_size, default=100)
    parser.add_argument(
        "--concurrency",
        type=_positive_int,
        help="parallel classifications (default: 1 for Ollama, 3 for cloud)",
    )
    parser.add_argument("--request-timeout", type=_positive_int, default=600)
    parser.add_argument("--provider-retries", type=_nonnegative_int, default=1)
    parser.add_argument("--provider", choices=("cloud", "ollama"), default="cloud")
    return parser.parse_args(argv)


def _load_dependencies():
    """Load application modules only when the operator invokes the script."""
    backend_path = str(Path(__file__).resolve().parents[1] / "backend")
    if backend_path not in sys.path:
        sys.path.insert(0, backend_path)
    from app.nlp.feedback_intent_classifier import FeedbackIntentClassifier
    from app.nlp.feedback_intent_repository import FeedbackIntentRepository
    from app.nlp.feedback_intent_service import FeedbackIntentService

    return FeedbackIntentClassifier, FeedbackIntentRepository, FeedbackIntentService


async def _run(args: argparse.Namespace) -> int:
    classifier_type, repository_type, service_type = _load_dependencies()
    repository = repository_type(page_size=args.page_size)
    concurrency = args.concurrency or (1 if args.provider == "ollama" else 3)
    service = service_type(
        repository,
        classifier_type(
            provider=args.provider,
            request_timeout_seconds=args.request_timeout,
            provider_retries=args.provider_retries,
        ),
        batch_size=args.batch_size,
        max_concurrency=concurrency,
    )
    report = await service.run(
        workspace_id=args.workspace_id,
        all_workspaces=args.all_workspaces,
        limit=args.limit,
    )
    print(f"Selected feedback: {report.selected_count}")
    print(f"Newly classified: {report.classified_count}")
    print(f"Existing intent rows skipped: {report.skipped_existing_count}")
    print(f"Intent rows reported persisted: {report.persisted_count}")
    print(f"Intent rows verified after read-back: {report.verified_intent_count}")
    print("Verification uses separate reads and cannot guarantee a transaction snapshot.")
    if report.selection_limit is None:
        print(f"Completion: {'complete' if report.complete else 'incomplete'}")
    else:
        print(f"Pilot completion: {'complete' if report.complete else 'incomplete'}")
        print(
            f"Full-dataset completion: not verified "
            f"(selection limited to {report.selection_limit} feedback rows)"
        )
    for field, title in (
        ("unresolved_feedback_ids", "Unresolved feedback IDs"),
        ("missing_sentiment_ids", "Missing sentiment result IDs"),
        ("missing_intent_ids", "Missing intent result IDs"),
        ("missing_feedback_ids", "Feedback IDs absent during verification"),
        ("changed_feedback_ids", "Feedback IDs changed during processing"),
        ("new_feedback_ids", "Feedback IDs added to scope during processing"),
        ("changed_existing_intent_ids", "Feedback IDs with changed existing intents"),
        ("duplicate_sentiment_ids", "Feedback IDs with duplicate sentiment results"),
        ("duplicate_intent_ids", "Feedback IDs with duplicate intent results"),
        ("orphan_sentiment_feedback_ids", "Orphan sentiment feedback IDs"),
        ("orphan_intent_feedback_ids", "Orphan intent feedback IDs"),
        ("unsupported_language_ids", "Unsupported or missing language IDs"),
    ):
        values = getattr(report, field)
        if values:
            print(f"{title}: {', '.join(values)}")
    for failure in report.classification_failures + report.persistence_failures:
        print(f"Failure {failure['feedback_id']}: {failure['reason']}")
    return 0 if report.complete else 1


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(_run(parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
