"""Sentiment benchmark runner, read-only by default."""

from __future__ import annotations

import argparse
import gc
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any, TypedDict

LANGUAGES = ("en", "hi", "mr")
SENTIMENT_LABELS = ("negative", "neutral", "positive")
SEED_MODEL_NAME = "demo-seed-v1"
FEEDBACK_FIELDS = "id,content"
SENTIMENT_RESULT_FIELDS = "id,feedback_id,language,model_name"


class FeedbackComment(TypedDict):
    feedback_id: str
    content: str
    sentiment_result_id: Any


class PredictionRecord(TypedDict):
    id: Any
    feedback_id: str
    sentiment_label: str
    sentiment_score: float
    language: str
    model_name: str


def _validate_positive_size(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value <= 0:
        raise ValueError(f"{name} must be greater than zero")


def fetch_all_rows(
    client: Any,
    table_name: str,
    fields: str,
    page_size: int,
    *,
    filter_by: tuple[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Fetch every selected row with inclusive Supabase range pagination."""
    _validate_positive_size(page_size, "page_size")
    rows: list[dict[str, Any]] = []
    start = 0

    while True:
        query = client.table(table_name).select(fields)
        if filter_by is not None:
            query = query.eq(*filter_by)
        page = query.range(start, start + page_size - 1).execute().data or []
        rows.extend(page)
        if len(page) < page_size:
            return rows
        start += page_size


def group_feedback_by_language(
    feedback_rows: Sequence[Mapping[str, Any]],
    metadata_rows: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, list[FeedbackComment]], dict[str, int]]:
    """Match feedback to seed language metadata and count records that cannot route.

    Only metadata rows tagged with ``demo-seed-v1`` are considered. Sentiment
    labels and scores are intentionally not read; they are seed metadata, not
    model predictions or human-verified ground truth.
    """
    metadata_by_feedback_id: dict[Any, tuple[Any, Any]] = {}
    for metadata in metadata_rows:
        if metadata.get("model_name") != SEED_MODEL_NAME:
            continue
        feedback_id = metadata.get("feedback_id")
        if feedback_id is not None:
            metadata_by_feedback_id.setdefault(
                feedback_id, (metadata.get("language"), metadata.get("id"))
            )

    groups: dict[str, list[FeedbackComment]] = {language: [] for language in LANGUAGES}
    skipped = {"missing_metadata": 0, "unsupported_language": 0}

    for feedback in feedback_rows:
        feedback_id = feedback.get("id")
        if feedback_id is None or feedback_id not in metadata_by_feedback_id:
            skipped["missing_metadata"] += 1
            continue

        raw_language, sentiment_result_id = metadata_by_feedback_id[feedback_id]
        if not isinstance(raw_language, str) or not raw_language.strip():
            skipped["missing_metadata"] += 1
            continue

        language = raw_language.strip().lower()
        if language not in groups:
            skipped["unsupported_language"] += 1
            continue

        groups[language].append(
            {
                "feedback_id": feedback_id,
                "content": feedback.get("content", ""),
                "sentiment_result_id": sentiment_result_id,
            }
        )

    return groups, skipped


def run_benchmark(
    client: Any,
    engine_factory: Callable[[], Any],
    *,
    fetch_page_size: int = 500,
    clock: Callable[[], float] = perf_counter,
) -> dict[str, Any]:
    """Fetch read-only source data, run per-language inference, and summarize it."""
    _validate_positive_size(fetch_page_size, "fetch_page_size")
    total_started = clock()
    feedback_rows = fetch_all_rows(
        client, "feedback", FEEDBACK_FIELDS, fetch_page_size
    )
    metadata_rows = fetch_all_rows(
        client,
        "sentiment_results",
        SENTIMENT_RESULT_FIELDS,
        fetch_page_size,
        filter_by=("model_name", SEED_MODEL_NAME),
    )
    groups, skipped = group_feedback_by_language(feedback_rows, metadata_rows)

    language_reports: dict[str, Any] = {}
    all_predictions: list[PredictionRecord] = []
    for language in LANGUAGES:
        if language in ("en", "hi"):
            engine = engine_factory()
        comments = groups[language]
        started = clock()
        raw_predictions = engine.predict(
            [comment["content"] for comment in comments], language
        ) if comments else []
        elapsed = clock() - started
        if len(raw_predictions) != len(comments):
            raise ValueError(
                f"Inference returned {len(raw_predictions)} predictions for "
                f"{len(comments)} {language} comments"
            )

        sentiment_counts = {label: 0 for label in SENTIMENT_LABELS}
        predictions: list[PredictionRecord] = []
        for comment, prediction in zip(comments, raw_predictions):
            label = prediction["sentiment_label"]
            if label not in sentiment_counts:
                raise ValueError(f"Inference returned unsupported sentiment label: {label!r}")
            sentiment_counts[label] += 1
            predictions.append(
                {
                    **prediction,
                    "id": comment["sentiment_result_id"],
                    "feedback_id": comment["feedback_id"],
                }
            )

        all_predictions.extend(predictions)
        language_reports[language] = {
            "comment_count": len(comments),
            "elapsed_seconds": elapsed,
            "comments_per_second": len(comments) / elapsed if elapsed > 0 else 0.0,
            "sentiment_counts": sentiment_counts,
            "predictions": predictions,
        }
        if language == "en":
            del engine
            gc.collect()

    total_elapsed = clock() - total_started
    skipped_total = skipped["missing_metadata"] + skipped["unsupported_language"]
    return {
        "languages": language_reports,
        "total_feedback": len(feedback_rows),
        "total_processed": len(all_predictions),
        "skipped_missing_metadata": skipped["missing_metadata"],
        "skipped_unsupported_language": skipped["unsupported_language"],
        "total_skipped": skipped_total,
        "total_elapsed_seconds": total_elapsed,
    }


def persist_predictions(
    client: Any,
    report: Mapping[str, Any],
    *,
    writer: Callable[..., int] | None = None,
    now: datetime | None = None,
) -> int:
    """Upsert validated inference results to their existing sentiment-result IDs.

    Prediction and per-language counts are checked before any write. Existing IDs
    are required and must be unique, preventing the batch helper from inserting
    rows for missing metadata.
    """
    predictions: list[PredictionRecord] = []
    for language in LANGUAGES:
        language_report = report["languages"][language]
        language_predictions = language_report["predictions"]
        comment_count = language_report["comment_count"]
        if len(language_predictions) != comment_count:
            raise ValueError(f"{language} prediction count does not match its comments")
        actual_counts = {label: 0 for label in SENTIMENT_LABELS}
        for prediction in language_predictions:
            label = prediction.get("sentiment_label")
            if label not in actual_counts:
                raise ValueError(f"Unsupported saved sentiment label: {label!r}")
            actual_counts[label] += 1
        if actual_counts != language_report["sentiment_counts"]:
            raise ValueError(f"{language} sentiment counts do not match its comments")
        predictions.extend(language_predictions)

    if len(predictions) != report["total_processed"]:
        raise ValueError("Total prediction count does not match benchmark results")

    seen_ids: set[str] = set()
    for prediction in predictions:
        result_id = prediction.get("id")
        if not isinstance(result_id, str) or not result_id.strip():
            raise ValueError("Cannot save prediction without an existing sentiment_result ID")
        if result_id in seen_ids:
            raise ValueError(f"Duplicate sentiment_result ID in predictions: {result_id!r}")
        seen_ids.add(result_id)

    if not predictions:
        return 0

    timestamp = now if now is not None else datetime.now(UTC)
    if timestamp.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    analyzed_at = timestamp.astimezone(UTC).isoformat()
    records = [
        {
            "id": prediction["id"],
            "feedback_id": prediction["feedback_id"],
            "sentiment_label": prediction["sentiment_label"],
            "sentiment_score": prediction["sentiment_score"],
            "language": prediction["language"],
            "model_name": prediction["model_name"],
            "analyzed_at": analyzed_at,
        }
        for prediction in predictions
    ]

    if writer is None:
        from app.db.batch_insert import get_conflict_columns, insert_in_batches

        if get_conflict_columns("sentiment_results") != "id":
            raise RuntimeError("sentiment_results upserts must conflict on the existing id")
        writer = insert_in_batches

    return writer(
        client,
        "sentiment_results",
        records,
        batch_size=100,
        upsert=True,
    )


def print_report(report: Mapping[str, Any]) -> None:
    """Print benchmark results in a stable language and sentiment order."""
    print("SocialPulse sentiment inference benchmark")
    for language in LANGUAGES:
        result = report["languages"][language]
        counts = result["sentiment_counts"]
        print(
            f"{language}: comments={result['comment_count']}, "
            f"elapsed={result['elapsed_seconds']:.3f}s, "
            f"comments/sec={result['comments_per_second']:.2f}, "
            "predictions="
            + ", ".join(f"{label}={counts[label]}" for label in SENTIMENT_LABELS)
        )
    print(f"Total comments processed: {report['total_processed']}")
    print(
        "Skipped comments: "
        f"{report['total_skipped']} "
        f"(missing metadata={report['skipped_missing_metadata']}, "
        f"unsupported language={report['skipped_unsupported_language']})"
    )
    print(f"Total elapsed: {report['total_elapsed_seconds']:.3f}s")


def _positive_int(value: str) -> int:
    try:
        size = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if size <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return size


def _load_cli_dependencies() -> tuple[Callable[[], Any], type[Any]]:
    """Import database and inference dependencies only when the CLI is run."""
    backend_path = str(Path(__file__).resolve().parents[1] / "backend")
    if backend_path not in sys.path:
        sys.path.insert(0, backend_path)

    from app.db.supabase_client import get_supabase_client
    from app.nlp.inference import SentimentInferenceEngine

    return get_supabase_client, SentimentInferenceEngine


def main(argv: Sequence[str] | None = None) -> None:
    """Run the benchmark with optional saving and configurable batch sizes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-size", type=_positive_int, default=16)
    parser.add_argument("--page-size", type=_positive_int, default=500)
    parser.add_argument(
        "--save",
        action="store_true",
        help="update existing sentiment result rows with inference predictions",
    )
    args = parser.parse_args(argv)

    get_supabase_client, SentimentInferenceEngine = _load_cli_dependencies()
    client = get_supabase_client()

    def engine_factory() -> SentimentInferenceEngine:
        return SentimentInferenceEngine(batch_size=args.batch_size)

    report = run_benchmark(client, engine_factory, fetch_page_size=args.page_size)
    print_report(report)
    if args.save:
        updated = persist_predictions(client, report)
        print(f"Existing sentiment result rows updated: {updated}")


if __name__ == "__main__":
    main()
