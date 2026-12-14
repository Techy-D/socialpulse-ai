"""Offline tests for batched sentiment inference."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import torch

from app.nlp import inference
from app.nlp.inference import SentimentInferenceEngine
from app.nlp.model_registry import ENGLISH_MODEL, MULTILINGUAL_MODEL


class FakeTokenizer:
    def __init__(self, text_indexes: dict[str, int]) -> None:
        self.text_indexes = text_indexes
        self.batches: list[list[str]] = []
        self.options: list[dict[str, object]] = []

    def __call__(self, texts: list[str], **kwargs: object) -> dict[str, torch.Tensor]:
        self.batches.append(texts)
        self.options.append(kwargs)
        ids = [self.text_indexes[text] for text in texts]
        return {
            "input_ids": torch.tensor([[item] for item in ids]),
            "attention_mask": torch.ones((len(ids), 1), dtype=torch.long),
        }


class FakeModel:
    def __init__(self, id2label: dict[int, str]) -> None:
        self.config = SimpleNamespace(id2label=id2label)
        self.cpu_device: str | None = None
        self.evaluated = False
        self.batch_sizes: list[int] = []

    def to(self, device: str) -> FakeModel:
        self.cpu_device = device
        return self

    def eval(self) -> FakeModel:
        self.evaluated = True
        return self

    def __call__(self, input_ids: torch.Tensor, **kwargs: torch.Tensor) -> SimpleNamespace:
        self.batch_sizes.append(len(input_ids))
        logits_by_id = {
            0: [0.0, 0.0, 4.0],
            1: [4.0, 0.0, 0.0],
            2: [0.0, 4.0, 0.0],
        }
        logits = torch.tensor([logits_by_id[item.item()] for item in input_ids[:, 0]])
        return SimpleNamespace(logits=logits)


def install_fake_loaders(
    monkeypatch: pytest.MonkeyPatch,
    id2label: dict[int, str] | None = None,
) -> tuple[list[str], list[str], list[FakeTokenizer], list[FakeModel]]:
    tokenizer_loads: list[str] = []
    model_loads: list[str] = []
    tokenizers: list[FakeTokenizer] = []
    models: list[FakeModel] = []
    labels = id2label or {0: "negative", 1: "neutral", 2: "positive"}
    text_indexes = {"positive text": 0, "negative text": 1, "neutral text": 2}

    def load_tokenizer(model_name: str) -> FakeTokenizer:
        tokenizer_loads.append(model_name)
        tokenizer = FakeTokenizer(text_indexes)
        tokenizers.append(tokenizer)
        return tokenizer

    def load_model(model_name: str) -> FakeModel:
        model_loads.append(model_name)
        model = FakeModel(labels)
        models.append(model)
        return model

    monkeypatch.setattr(inference.AutoTokenizer, "from_pretrained", load_tokenizer)
    monkeypatch.setattr(
        inference.AutoModelForSequenceClassification,
        "from_pretrained",
        load_model,
    )
    return tokenizer_loads, model_loads, tokenizers, models


def test_model_loading_is_lazy(monkeypatch: pytest.MonkeyPatch) -> None:
    tokenizer_loads, model_loads, _, _ = install_fake_loaders(monkeypatch)

    engine = SentimentInferenceEngine()

    assert tokenizer_loads == []
    assert model_loads == []
    assert engine.predict([], "en") == []
    assert tokenizer_loads == []
    assert model_loads == []


def test_hindi_and_marathi_reuse_model_pair_by_model_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tokenizer_loads, model_loads, _, _ = install_fake_loaders(monkeypatch)
    engine = SentimentInferenceEngine()

    hindi = engine.predict(["positive text"], "hi")
    marathi = engine.predict(["negative text"], "mr")

    assert tokenizer_loads == [MULTILINGUAL_MODEL]
    assert model_loads == [MULTILINGUAL_MODEL]
    assert hindi[0]["language"] == "hi"
    assert marathi[0]["language"] == "mr"


def test_result_contains_normalized_language_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_fake_loaders(monkeypatch)

    result = SentimentInferenceEngine().predict(["positive text"], " HI ")[0]

    assert result["language"] == "hi"


def test_prediction_batches_preserve_order_and_return_confidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, tokenizers, models = install_fake_loaders(monkeypatch)
    engine = SentimentInferenceEngine(batch_size=2)

    predictions = engine.predict(
        ["positive text", "negative text", "neutral text"], "en"
    )

    assert [row["sentiment_label"] for row in predictions] == [
        "positive",
        "negative",
        "neutral",
    ]
    assert [row["sentiment_score"] for row in predictions] == pytest.approx(
        [torch.softmax(torch.tensor([0.0, 0.0, 4.0]), dim=0)[2].item(),
         torch.softmax(torch.tensor([4.0, 0.0, 0.0]), dim=0)[0].item(),
         torch.softmax(torch.tensor([0.0, 4.0, 0.0]), dim=0)[1].item()]
    )
    assert tokenizers[0].batches == [
        ["positive text", "negative text"],
        ["neutral text"],
    ]
    assert models[0].batch_sizes == [2, 1]
    assert all(0.0 <= row["sentiment_score"] <= 1.0 for row in predictions)
    assert all(row["model_name"] == ENGLISH_MODEL for row in predictions)


def test_recognized_id2label_mapping_is_respected(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_loaders(
        monkeypatch,
        {0: "positive", 1: "neutral", 2: "negative"},
    )

    result = SentimentInferenceEngine().predict(["positive text"], "en")[0]

    assert result["sentiment_label"] == "negative"


def test_generic_cardiff_labels_use_documented_index_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_fake_loaders(
        monkeypatch,
        {0: "LABEL_0", 1: "LABEL_1", 2: "LABEL_2"},
    )

    result = SentimentInferenceEngine().predict(["positive text"], "en")[0]

    assert result["sentiment_label"] == "positive"


def test_unrecognized_label_mapping_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_loaders(monkeypatch, {0: "LABEL_A", 1: "LABEL_B", 2: "LABEL_C"})

    with pytest.raises(ValueError, match="Unrecognized model sentiment label mapping"):
        SentimentInferenceEngine().predict(["positive text"], "en")


def test_non_integer_output_id_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_loaders(
        monkeypatch,
        {0: "negative", 1.5: "neutral", 2: "positive"},  # type: ignore[dict-item]
    )

    with pytest.raises(ValueError, match="invalid output ID"):
        SentimentInferenceEngine().predict(["positive text"], "en")


def test_normalization_is_applied_before_tokenization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, tokenizers, _ = install_fake_loaders(monkeypatch)
    engine = SentimentInferenceEngine()

    engine.predict(["  positive\ttext  "], "en")

    assert tokenizers[0].batches == [["positive text"]]


def test_tokenizer_receives_expected_truncation_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, tokenizers, _ = install_fake_loaders(monkeypatch)

    SentimentInferenceEngine().predict(["positive text"], "en")

    assert tokenizers[0].options == [
        {
            "padding": True,
            "truncation": True,
            "max_length": 512,
            "return_tensors": "pt",
        }
    ]


@pytest.mark.parametrize("language", ["", "xx", None])
def test_invalid_language_is_rejected_without_loading(
    monkeypatch: pytest.MonkeyPatch,
    language: object,
) -> None:
    tokenizer_loads, model_loads, _, _ = install_fake_loaders(monkeypatch)

    with pytest.raises((TypeError, ValueError)):
        SentimentInferenceEngine().predict(["text"], language)  # type: ignore[arg-type]

    assert tokenizer_loads == []
    assert model_loads == []


@pytest.mark.parametrize("texts", [[1], ["valid", None]])
def test_non_string_text_values_are_rejected_before_loading(
    monkeypatch: pytest.MonkeyPatch,
    texts: list[object],
) -> None:
    tokenizer_loads, model_loads, _, _ = install_fake_loaders(monkeypatch)

    with pytest.raises(TypeError, match="each text must be a string"):
        SentimentInferenceEngine().predict(texts, "en")  # type: ignore[arg-type]

    assert tokenizer_loads == []
    assert model_loads == []


@pytest.mark.parametrize("batch_size", [0, -1])
def test_non_positive_batch_size_is_rejected(batch_size: int) -> None:
    with pytest.raises(ValueError, match="batch_size must be greater than zero"):
        SentimentInferenceEngine(batch_size=batch_size)


def test_non_integer_batch_size_is_rejected() -> None:
    with pytest.raises(TypeError, match="batch_size must be an integer"):
        SentimentInferenceEngine(batch_size=1.5)  # type: ignore[arg-type]


def test_repeated_text_reuses_cached_prediction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, tokenizers, models = install_fake_loaders(monkeypatch)
    engine = SentimentInferenceEngine()

    first = engine.predict(["positive text"], "en")
    second = engine.predict(["positive text"], "en")

    assert first == second
    assert tokenizers[0].batches == [["positive text"]]
    assert models[0].batch_sizes == [1]


def test_language_and_model_configuration_are_part_of_cache_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tokenizer_loads, model_loads, tokenizers, _ = install_fake_loaders(monkeypatch)
    engine = SentimentInferenceEngine()

    english = engine.predict(["positive text"], "en")[0]
    hindi = engine.predict(["positive text"], "hi")[0]

    assert english["language"] == "en"
    assert hindi["language"] == "hi"
    assert english["model_name"] == ENGLISH_MODEL
    assert hindi["model_name"] == MULTILINGUAL_MODEL
    assert tokenizer_loads == [ENGLISH_MODEL, MULTILINGUAL_MODEL]
    assert model_loads == [ENGLISH_MODEL, MULTILINGUAL_MODEL]
    assert tokenizers[0].batches == [["positive text"]]
    assert tokenizers[1].batches == [["positive text"]]


def test_normalized_equivalent_text_reuses_cached_prediction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, tokenizers, models = install_fake_loaders(monkeypatch)
    engine = SentimentInferenceEngine()

    first = engine.predict(["positive text"], "en")
    second = engine.predict(["  positive\ttext  "], "en")

    assert first == second
    assert tokenizers[0].batches == [["positive text"]]
    assert models[0].batch_sizes == [1]


def test_mixed_cached_and_uncached_texts_preserve_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, tokenizers, _ = install_fake_loaders(monkeypatch)
    engine = SentimentInferenceEngine()
    engine.predict(["positive text"], "en")

    predictions = engine.predict(
        ["negative text", "positive text", "neutral text"], "en"
    )

    assert [prediction["sentiment_label"] for prediction in predictions] == [
        "negative",
        "positive",
        "neutral",
    ]
    assert tokenizers[0].batches == [
        ["positive text"],
        ["negative text", "neutral text"],
    ]


def test_returned_predictions_cannot_mutate_cached_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_fake_loaders(monkeypatch)
    engine = SentimentInferenceEngine()

    first = engine.predict(["positive text"], "en")
    first[0]["sentiment_label"] = "negative"
    first[0]["model_name"] = "modified by caller"

    cached = engine.predict(["positive text"], "en")[0]

    assert cached["sentiment_label"] == "positive"
    assert cached["model_name"] == ENGLISH_MODEL
