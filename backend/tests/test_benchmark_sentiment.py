"""Offline tests for the read-only sentiment benchmark runner."""

from __future__ import annotations

import weakref
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import scripts.benchmark_sentiment as benchmark
from scripts.benchmark_sentiment import (
    FEEDBACK_FIELDS,
    SEED_MODEL_NAME,
    SENTIMENT_RESULT_FIELDS,
    fetch_all_rows,
    group_feedback_by_language,
    main,
    persist_predictions,
    run_benchmark,
)


class FakeQuery:
    def __init__(self, client: FakeSupabase, table_name: str) -> None:
        self.client = client
        self.table_name = table_name
        self.fields = ""
        self.filter_by: tuple[str, str] | None = None
        self.start = 0
        self.end = -1

    def select(self, fields: str) -> FakeQuery:
        self.fields = fields
        return self

    def eq(self, field: str, value: str) -> FakeQuery:
        self.filter_by = (field, value)
        return self

    def range(self, start: int, end: int) -> FakeQuery:
        self.start, self.end = start, end
        return self

    def execute(self) -> SimpleNamespace:
        self.client.queries.append(
            (self.table_name, self.fields, self.filter_by, self.start, self.end)
        )
        rows = self.client.records[self.table_name]
        if self.filter_by is not None:
            field, value = self.filter_by
            rows = [row for row in rows if row.get(field) == value]
        page = rows[self.start : self.end + 1]
        selected_fields = self.fields.split(",")
        projected = [
            {field: row[field] for field in selected_fields if field in row}
            for row in page
        ]
        return SimpleNamespace(data=projected)


class FakeSupabase:
    def __init__(self, records: dict[str, list[dict]]) -> None:
        self.records = records
        self.queries: list[tuple[str, str, tuple[str, str] | None, int, int]] = []

    def table(self, table_name: str) -> FakeQuery:
        return FakeQuery(self, table_name)


class FakeInferenceEngine:
    def __init__(
        self,
        labels_by_text: dict[str, str],
        engine_number: int,
        all_calls: list[tuple[int, list[str], str]],
    ) -> None:
        self.labels_by_text = labels_by_text
        self.engine_number = engine_number
        self.all_calls = all_calls

    def predict(self, texts: list[str], language: str) -> list[dict]:
        self.all_calls.append((self.engine_number, texts, language))
        return [
            {
                "sentiment_label": self.labels_by_text[text],
                "sentiment_score": 0.9,
                "language": language,
                "model_name": f"model-for-{language}",
            }
            for text in texts
        ]


class FakeInferenceFactory:
    def __init__(self, labels_by_text: dict[str, str]) -> None:
        self.labels_by_text = labels_by_text
        self.calls: list[tuple[int, list[str], str]] = []
        self.engine_refs: list[weakref.ReferenceType[FakeInferenceEngine]] = []
        self.english_released_before_multilingual_creation = False

    def __call__(self) -> FakeInferenceEngine:
        if self.engine_refs:
            self.english_released_before_multilingual_creation = (
                self.engine_refs[0]() is None
            )
        engine = FakeInferenceEngine(
            self.labels_by_text, len(self.engine_refs), self.calls
        )
        self.engine_refs.append(weakref.ref(engine))
        return engine


def test_fetch_all_rows_uses_pagination_and_selected_fields() -> None:
    client = FakeSupabase(
        {
            "feedback": [{"id": str(i), "content": f"comment {i}"} for i in range(5)],
            "sentiment_results": [],
        }
    )

    rows = fetch_all_rows(client, "feedback", FEEDBACK_FIELDS, page_size=2)

    assert len(rows) == 5
    assert [row["id"] for row in rows] == ["0", "1", "2", "3", "4"]
    assert [query[3:] for query in client.queries] == [(0, 1), (2, 3), (4, 5)]
    assert all(query[1] == "id,content" for query in client.queries)


def test_feedback_mapping_counts_missing_and_unsupported_and_ignores_seed_labels() -> None:
    feedback = [
        {"id": "en-1", "content": "verified later"},
        {"id": "blank", "content": "no language"},
        {"id": "xx", "content": "unsupported"},
        {"id": "other-model", "content": "not seed metadata"},
    ]
    metadata = [
        {
            "id": "sr-en-1",
            "feedback_id": "en-1",
            "language": " EN ",
            "model_name": SEED_MODEL_NAME,
            "sentiment_label": "negative",
            "sentiment_score": 0.99,
        },
        {
            "id": "sr-blank",
            "feedback_id": "blank",
            "language": " ",
            "model_name": SEED_MODEL_NAME,
        },
        {
            "id": "sr-xx",
            "feedback_id": "xx",
            "language": "fr",
            "model_name": SEED_MODEL_NAME,
        },
        {
            "id": "sr-other",
            "feedback_id": "other-model",
            "language": "hi",
            "model_name": "other",
        },
    ]

    groups, skipped = group_feedback_by_language(feedback, metadata)

    assert groups["en"] == [
        {
            "feedback_id": "en-1",
            "content": "verified later",
            "sentiment_result_id": "sr-en-1",
        }
    ]
    assert groups["hi"] == []
    assert groups["mr"] == []
    assert skipped == {"missing_metadata": 2, "unsupported_language": 1}


def test_benchmark_groups_predictions_counts_and_timing_deterministically() -> None:
    feedback_rows = [
        {"id": "f1", "content": "en negative"},
        {"id": "f2", "content": "hi neutral"},
        {"id": "f3", "content": "mr positive one"},
        {"id": "f4", "content": "en positive"},
        {"id": "f5", "content": "mr positive two"},
        {"id": "f6", "content": "no metadata"},
        {"id": "f7", "content": "unsupported"},
    ]
    metadata_rows = [
        {
            "id": "sr-f1",
            "feedback_id": "f1",
            "language": "en",
            "model_name": SEED_MODEL_NAME,
            "sentiment_label": "positive",
            "sentiment_score": 1.0,
        },
        {"id": "sr-f2", "feedback_id": "f2", "language": "hi", "model_name": SEED_MODEL_NAME},
        {"id": "sr-f3", "feedback_id": "f3", "language": "mr", "model_name": SEED_MODEL_NAME},
        {"id": "sr-f4", "feedback_id": "f4", "language": "en", "model_name": SEED_MODEL_NAME},
        {"id": "sr-f5", "feedback_id": "f5", "language": "mr", "model_name": SEED_MODEL_NAME},
        {"id": "sr-f7", "feedback_id": "f7", "language": "xx", "model_name": SEED_MODEL_NAME},
    ]
    client = FakeSupabase(
        {"feedback": feedback_rows, "sentiment_results": metadata_rows}
    )
    engine_factory = FakeInferenceFactory(
        {
            "en negative": "negative",
            "hi neutral": "neutral",
            "mr positive one": "positive",
            "en positive": "positive",
            "mr positive two": "positive",
        }
    )
    ticks = iter([10.0, 11.0, 13.0, 20.0, 21.0, 30.0, 34.0, 40.0])

    report = run_benchmark(
        client,
        engine_factory,
        fetch_page_size=2,
        clock=lambda: next(ticks),
    )

    assert engine_factory.calls == [
        (0, ["en negative", "en positive"], "en"),
        (1, ["hi neutral"], "hi"),
        (1, ["mr positive one", "mr positive two"], "mr"),
    ]
    assert engine_factory.english_released_before_multilingual_creation
    assert [
        (row["id"], row["feedback_id"])
        for row in report["languages"]["en"]["predictions"]
    ] == [("sr-f1", "f1"), ("sr-f4", "f4")]
    assert report["languages"]["en"]["sentiment_counts"] == {
        "negative": 1,
        "neutral": 0,
        "positive": 1,
    }
    assert report["languages"]["hi"]["sentiment_counts"] == {
        "negative": 0,
        "neutral": 1,
        "positive": 0,
    }
    assert report["languages"]["mr"]["sentiment_counts"] == {
        "negative": 0,
        "neutral": 0,
        "positive": 2,
    }
    assert report["languages"]["en"]["elapsed_seconds"] == 2.0
    assert report["languages"]["mr"]["comments_per_second"] == 0.5
    assert report["total_feedback"] == 7
    assert report["total_processed"] == 5
    assert report["skipped_missing_metadata"] == 1
    assert report["skipped_unsupported_language"] == 1
    assert report["total_skipped"] == 2
    assert report["total_elapsed_seconds"] == 30.0

    metadata_queries = [query for query in client.queries if query[0] == "sentiment_results"]
    assert metadata_queries
    assert all(query[1] == SENTIMENT_RESULT_FIELDS for query in metadata_queries)
    assert all(query[2] == ("model_name", SEED_MODEL_NAME) for query in metadata_queries)
    assert all("id" in query[1].split(",") for query in metadata_queries)
    assert "sentiment_label" not in SENTIMENT_RESULT_FIELDS
    assert "sentiment_score" not in SENTIMENT_RESULT_FIELDS


def make_report(predictions: list[dict]) -> dict:
    language_reports = {
        language: {
            "comment_count": 0,
            "sentiment_counts": {"negative": 0, "neutral": 0, "positive": 0},
            "predictions": [],
        }
        for language in ("en", "hi", "mr")
    }
    for prediction in predictions:
        language_report = language_reports[prediction["language"]]
        language_report["comment_count"] += 1
        language_report["sentiment_counts"][prediction["sentiment_label"]] += 1
        language_report["predictions"].append(prediction)
    return {"languages": language_reports, "total_processed": len(predictions)}


def test_persistence_updates_existing_rows_in_batches_with_utc_timestamp() -> None:
    predictions = [
        {
            "id": f"sr-{index}",
            "feedback_id": f"fb-{index}",
            "sentiment_label": ("negative", "neutral", "positive")[index % 3],
            "sentiment_score": 0.7 + index / 1000,
            "language": "en",
            "model_name": "cardiffnlp/twitter-roberta-base-sentiment-latest",
        }
        for index in range(101)
    ]
    report = make_report(predictions)
    calls: list[tuple] = []

    def writer(client, table_name, records, *, batch_size, upsert):
        calls.append((client, table_name, records, batch_size, upsert))
        batches = [records[offset : offset + batch_size] for offset in range(0, len(records), batch_size)]
        assert [len(batch) for batch in batches] == [100, 1]
        return len(records)

    local_time = datetime(2026, 12, 14, 12, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    client = object()

    updated = persist_predictions(
        client,
        report,
        writer=writer,
        now=local_time,
    )

    assert updated == 101
    assert len(calls) == 1
    written_client, table_name, records, batch_size, upsert = calls[0]
    assert written_client is client
    assert table_name == "sentiment_results"
    assert batch_size == 100
    assert upsert is True
    assert records[0] == {
        "id": "sr-0",
        "feedback_id": "fb-0",
        "sentiment_label": "negative",
        "sentiment_score": 0.7,
        "language": "en",
        "model_name": "cardiffnlp/twitter-roberta-base-sentiment-latest",
        "analyzed_at": "2026-12-14T06:30:00+00:00",
    }
    assert records[-1]["id"] == "sr-100"
    assert records[-1]["feedback_id"] == "fb-100"


@pytest.mark.parametrize(
    ("ids", "error"),
    [
        ([None], "without an existing sentiment_result ID"),
        (["duplicate", "duplicate"], "Duplicate sentiment_result ID"),
    ],
)
def test_persistence_aborts_missing_or_duplicate_ids_before_writer(
    ids: list[str | None], error: str
) -> None:
    predictions = [
        {
            "id": result_id,
            "feedback_id": f"fb-{index}",
            "sentiment_label": "positive",
            "sentiment_score": 0.9,
            "language": "en",
            "model_name": "model",
        }
        for index, result_id in enumerate(ids)
    ]
    report = make_report(predictions)
    calls: list[list[dict]] = []

    def writer(*args, **kwargs):
        calls.append(args[2])
        return len(args[2])

    with pytest.raises(ValueError, match=error):
        persist_predictions(report=report, client=object(), writer=writer)

    assert calls == []


def test_persistence_aborts_when_prediction_counts_do_not_match() -> None:
    report = make_report(
        [
            {
                "id": "sr-1",
                "feedback_id": "fb-1",
                "sentiment_label": "positive",
                "sentiment_score": 0.9,
                "language": "en",
                "model_name": "model",
            }
        ]
    )
    report["total_processed"] = 0
    calls: list[list[dict]] = []

    def writer(*args, **kwargs):
        calls.append(args[2])
        return len(args[2])

    with pytest.raises(ValueError, match="Total prediction count"):
        persist_predictions(client=object(), report=report, writer=writer)

    assert calls == []


@pytest.mark.parametrize("save", [False, True])
def test_cli_saves_only_when_flag_is_enabled(
    monkeypatch: pytest.MonkeyPatch,
    save: bool,
) -> None:
    events: list[str] = []
    report = make_report([])

    def fake_run(client, engine_factory, *, fetch_page_size):
        events.append("inference complete")
        return report

    def fake_persist(client, report):
        events.append("persist")
        return 0

    monkeypatch.setattr(
        benchmark,
        "_load_cli_dependencies",
        lambda: (lambda: events.append("client") or object(), lambda **kwargs: object()),
    )
    monkeypatch.setattr(benchmark, "run_benchmark", fake_run)
    monkeypatch.setattr(benchmark, "print_report", lambda report: events.append("report"))
    monkeypatch.setattr(benchmark, "persist_predictions", fake_persist)

    main(["--save"] if save else [])

    assert ("persist" in events) is save
    if save:
        assert events.index("inference complete") < events.index("persist")
    else:
        assert "inference complete" in events
