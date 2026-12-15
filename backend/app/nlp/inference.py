"""CPU sentiment inference for the configured English and multilingual models."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from numbers import Integral
from typing import Any, TypedDict

import torch
from transformers import AutoModelForSequenceClassification, AutoTokenizer

from app.nlp.model_registry import get_model_config
from app.nlp.text_utils import build_sentiment_cache_key, normalize_text

_SENTIMENT_LABELS = ("negative", "neutral", "positive")


class SentimentPrediction(TypedDict):
    """One predicted sentiment label and its confidence probability."""

    sentiment_label: str
    sentiment_score: float
    language: str
    model_name: str


class SentimentInferenceEngine:
    """Run batched sentiment inference on CPU, loading each model only when needed."""

    def __init__(self, batch_size: int = 16) -> None:
        """Create an engine without loading models.

        Args:
            batch_size: Maximum number of texts sent to the model per inference call.
        """
        if isinstance(batch_size, bool) or not isinstance(batch_size, int):
            raise TypeError("batch_size must be an integer")
        if batch_size <= 0:
            raise ValueError("batch_size must be greater than zero")

        self.batch_size = batch_size
        self._model_cache: dict[str, tuple[Any, Any]] = {}
        self._prediction_cache: dict[str, SentimentPrediction] = {}

    def _get_model_pair(self, model_name: str) -> tuple[Any, Any]:
        """Load and cache a tokenizer and model pair by model identifier."""
        if model_name not in self._model_cache:
            tokenizer = AutoTokenizer.from_pretrained(model_name)
            model = AutoModelForSequenceClassification.from_pretrained(model_name)
            model.to("cpu")
            model.eval()
            self._model_cache[model_name] = (tokenizer, model)
        return self._model_cache[model_name]

    @staticmethod
    def _get_label_order(id2label: object) -> tuple[str, str, str]:
        """Validate model labels and return labels in output-index order."""
        if not isinstance(id2label, Mapping) or len(id2label) != len(_SENTIMENT_LABELS):
            raise ValueError("Model config must map exactly three output IDs to sentiment labels")

        labels_by_index: dict[int, str] = {}
        for raw_index, raw_label in id2label.items():
            if isinstance(raw_index, bool):
                raise TypeError("Model config output IDs must not be booleans")
            if isinstance(raw_index, Integral):
                index = int(raw_index)
            elif isinstance(raw_index, str) and raw_index.strip() in {"0", "1", "2"}:
                index = int(raw_index.strip())
            else:
                raise ValueError("Model config contains an invalid output ID")
            if index in labels_by_index or not isinstance(raw_label, str):
                raise ValueError("Model config contains an invalid sentiment label mapping")
            labels_by_index[index] = raw_label.strip().lower()

        if set(labels_by_index) != {0, 1, 2}:
            raise ValueError("Model config must define output IDs 0, 1, and 2")

        labels = tuple(labels_by_index[index] for index in range(3))
        if set(labels) == set(_SENTIMENT_LABELS):
            return labels

        generic_labels = tuple(f"label_{index}" for index in range(3))
        if labels == generic_labels:
            # Cardiff's generic-label checkpoints use index order: neg, neu, pos.
            return _SENTIMENT_LABELS

        raise ValueError(f"Unrecognized model sentiment label mapping: {id2label!r}")

    def predict(
        self, texts: Sequence[str], language: str
    ) -> list[SentimentPrediction]:
        """Predict sentiment for a sequence of texts in input order.

        The language is validated by the model registry. Texts are normalized
        before tokenization and processed in batches of ``batch_size``. An empty
        sequence returns an empty list without loading a model.
        """
        config = get_model_config(language)
        if isinstance(texts, (str, bytes)) or not isinstance(texts, Sequence):
            raise TypeError("texts must be a sequence of strings")
        if any(not isinstance(text, str) for text in texts):
            raise TypeError("each text must be a string")
        if not texts:
            return []

        normalized_texts = [normalize_text(text) for text in texts]
        predictions: list[SentimentPrediction | None] = [None] * len(texts)
        pending: list[tuple[str, str, int]] = []
        for index, normalized_text in enumerate(normalized_texts):
            cache_key = build_sentiment_cache_key(
                normalized_text, config.language, config.model_name
            )
            cached = self._prediction_cache.get(cache_key)
            if cached is not None:
                predictions[index] = cached.copy()
            else:
                pending.append((cache_key, normalized_text, index))

        if pending:
            tokenizer, model = self._get_model_pair(config.model_name)
            sentiment_by_index = self._get_label_order(model.config.id2label)

            for start in range(0, len(pending), self.batch_size):
                batch_items = pending[start : start + self.batch_size]
                batch_texts = [text for _, text, _ in batch_items]
                encoded = tokenizer(
                    batch_texts,
                    padding=True,
                    truncation=True,
                    max_length=512,
                    return_tensors="pt",
                )
                model_inputs = {
                    name: value.to("cpu") if hasattr(value, "to") else value
                    for name, value in encoded.items()
                }

                with torch.inference_mode():
                    output = model(**model_inputs)
                    probabilities = torch.softmax(output.logits, dim=-1).cpu().tolist()

                if len(probabilities) != len(batch_items) or any(
                    len(row) != len(sentiment_by_index) for row in probabilities
                ):
                    raise ValueError(
                        "Model output size does not match its sentiment label mapping"
                    )

                batch_predictions: list[SentimentPrediction] = []
                for probability_row in probabilities:
                    predicted_index = max(
                        range(len(probability_row)), key=probability_row.__getitem__
                    )
                    batch_predictions.append(
                        {
                            "sentiment_label": sentiment_by_index[predicted_index],
                            "sentiment_score": float(probability_row[predicted_index]),
                            "language": config.language,
                            "model_name": config.model_name,
                        }
                    )

                # Cache only after the whole batch has completed successfully.
                for (cache_key, _, index), prediction in zip(batch_items, batch_predictions):
                    self._prediction_cache[cache_key] = prediction.copy()
                    predictions[index] = prediction.copy()

        if any(prediction is None for prediction in predictions):
            raise RuntimeError("Inference did not produce a prediction for every text")
        return [prediction for prediction in predictions if prediction is not None]
