import json
from typing import Annotated

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
)

MAX_ENTRIES = 20
MAX_CONFIDENCE_JSON_CHARS = 1000

SummaryText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=800)]
ExplanationText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]


class ExplainedEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(min_length=1, max_length=40)
    explanation: ExplanationText


class DiagnosisExplanation(BaseModel):
    """Explanation of a computed diagnosis.

    Identifier order and the confidence value depend on the input, so the
    agent checks them after schema validation.
    """

    model_config = ConfigDict(extra="forbid")

    summary: SummaryText
    explaining_factors: list[ExplainedEntry] = Field(max_length=MAX_ENTRIES)
    evidence: list[ExplainedEntry] = Field(max_length=MAX_ENTRIES)
    corrective_actions: list[ExplainedEntry] = Field(max_length=MAX_ENTRIES)
    confidence_indicator: JsonValue

    @field_validator("confidence_indicator")
    @classmethod
    def _limit_confidence_size(cls, value: JsonValue) -> JsonValue:
        if len(json.dumps(value)) > MAX_CONFIDENCE_JSON_CHARS:
            raise ValueError("confidence_indicator is too long")
        return value
