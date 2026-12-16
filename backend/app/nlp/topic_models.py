"""Typed domain contracts for topic clustering and feedback themes.

These models define the stable boundary between text ingestion, embedding,
clustering, theme labeling, aggregation, evaluation and API serialization.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class TopicStatus(StrEnum):
    """Lifecycle status of a topic-analysis operation."""

    OK = "ok"
    INSUFFICIENT_DATA = "insufficient_data"
    EMPTY = "empty"
    PARTIAL = "partial"


class ClusterStatus(StrEnum):
    """Classification assigned to a clustering result."""

    ASSIGNED = "assigned"
    OUTLIER = "outlier"
    UNASSIGNED = "unassigned"


class ThemeSource(StrEnum):
    """Origin of a human-readable theme label."""

    LLM = "llm"
    KEYWORDS = "keywords"
    FALLBACK = "fallback"


class TopicDocument(BaseModel):
    """Normalized document entering the topic-discovery pipeline."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    document_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=20_000)
    post_id: str | None = None
    product_id: str | None = None
    platform: str | None = Field(default=None, max_length=64)
    language: str | None = Field(default=None, max_length=16)
    created_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("document_id", "text")
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("value must not be blank")
        return value

    @field_validator("post_id", "product_id", "platform", "language")
    @classmethod
    def normalize_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None


class TopicInput(BaseModel):
    """Validated batch of documents for one analysis operation."""

    model_config = ConfigDict(extra="forbid")

    workspace_id: UUID
    documents: list[TopicDocument] = Field(max_length=10_000)
    min_cluster_size: int = Field(default=3, ge=2, le=500)
    min_topic_size: int = Field(default=3, ge=2, le=500)
    top_n_words: int = Field(default=10, ge=1, le=50)
    language: str = Field(default="multilingual", min_length=2, max_length=32)

    @field_validator("documents")
    @classmethod
    def unique_document_ids(
        cls,
        documents: list[TopicDocument],
    ) -> list[TopicDocument]:
        ids = [document.document_id for document in documents]
        if len(ids) != len(set(ids)):
            raise ValueError("document_id values must be unique")
        return documents

    @model_validator(mode="after")
    def validate_topic_size(self) -> TopicInput:
        if self.min_topic_size > self.min_cluster_size:
            raise ValueError("min_topic_size cannot exceed min_cluster_size")
        return self


class TopicKeyword(BaseModel):
    """A weighted keyword associated with a discovered topic."""

    model_config = ConfigDict(frozen=True)

    term: str = Field(min_length=1, max_length=100)
    weight: float = Field(ge=0.0, le=1.0)


class TopicCluster(BaseModel):
    """Machine-discovered cluster before or after human-readable labeling."""

    model_config = ConfigDict(frozen=True)

    topic_id: int
    status: ClusterStatus
    document_ids: list[str]
    document_count: int = Field(ge=0)
    keywords: list[TopicKeyword] = Field(default_factory=list)
    representative_document_ids: list[str] = Field(default_factory=list)
    probability: float | None = Field(default=None, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def count_matches_documents(self) -> TopicCluster:
        if self.document_count != len(self.document_ids):
            raise ValueError("document_count must equal len(document_ids)")
        if len(set(self.document_ids)) != len(self.document_ids):
            raise ValueError("document_ids must be unique within a cluster")
        return self


class ThemeLabel(BaseModel):
    """Validated semantic label generated for a topic."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=2, max_length=100)
    description: str = Field(min_length=10, max_length=500)
    source: ThemeSource
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    keywords: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("name", "description")
    @classmethod
    def reject_blank_label(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("label fields must not be blank")
        return value


class ThemeComparison(BaseModel):
    """Theme frequency breakdown for a dimension such as platform or product."""

    dimension: str = Field(min_length=1, max_length=64)
    value: str = Field(min_length=1, max_length=128)
    count: int = Field(ge=0)
    percentage: float = Field(ge=0.0, le=100.0)


class TopicTheme(BaseModel):
    """A labeled topic with evidence and distribution information."""

    model_config = ConfigDict(frozen=True)

    topic_id: int
    theme: ThemeLabel
    count: int = Field(ge=0)
    percentage: float = Field(ge=0.0, le=100.0)
    document_ids: list[str]
    post_ids: list[str] = Field(default_factory=list)
    product_ids: list[str] = Field(default_factory=list)
    platforms: dict[str, int] = Field(default_factory=dict)
    comparisons: list[ThemeComparison] = Field(default_factory=list)


class TopicEvaluation(BaseModel):
    """Quality indicators for a clustering run."""

    model_config = ConfigDict(frozen=True)

    document_count: int = Field(ge=0)
    clustered_document_count: int = Field(ge=0)
    outlier_count: int = Field(ge=0)
    cluster_count: int = Field(ge=0)
    coverage: float = Field(ge=0.0, le=1.0)
    outlier_rate: float = Field(ge=0.0, le=1.0)
    average_cluster_size: float = Field(ge=0.0)
    silhouette_score: float | None = Field(default=None, ge=-1.0, le=1.0)


class TopicAnalysisResult(BaseModel):
    """Complete output contract of a topic-analysis operation."""

    workspace_id: UUID
    status: TopicStatus
    document_count: int = Field(ge=0)
    themes: list[TopicTheme] = Field(default_factory=list)
    clusters: list[TopicCluster] = Field(default_factory=list)
    evaluation: TopicEvaluation
    generated_at: datetime
    warnings: list[str] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def validate_document_totals(self):
        if self.document_count != self.evaluation.document_count:
            raise ValueError("result and evaluation document counts must match")
        return self
