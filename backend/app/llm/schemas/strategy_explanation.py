from collections.abc import Mapping
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field


class FindingExplanation(BaseModel):
    """Plain-language explanation of one computed finding."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    finding_id: str = Field(
        min_length=1,
        description="ID copied exactly from a supplied strength or weakness.",
    )
    explanation: str = Field(
        min_length=1,
        max_length=400,
        description="What the finding shows, using only its supplied evidence.",
    )


class ActionExplanation(BaseModel):
    """Plain-language explanation of one computed action."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    action_id: str = Field(
        min_length=1,
        description="ID copied exactly from a supplied action.",
    )
    explanation: str = Field(
        min_length=1,
        max_length=400,
        description="Why the action was suggested and how to carry it out.",
    )


class StrategyExplanation(BaseModel):
    """Structured output for explaining a strategy analysis."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    summary: str = Field(
        min_length=1,
        max_length=700,
        description="Overall summary, including any important data limitations.",
    )
    findings: list[FindingExplanation] = Field(
        description="One entry per supplied finding; empty if there are none.",
    )
    actions: list[ActionExplanation] = Field(
        description="One entry per supplied action, in the supplied order.",
    )

    def check_against(self, analysis: Mapping[str, Any]) -> Self:
        """Verify IDs against ``StrategyAnalysis.to_dict()`` output.

        Raises ValueError if a finding or action is invented, missing or
        repeated, or if actions are out of rank order. Text is not checked.
        """
        expected_findings = [
            finding["id"] for group in ("strengths", "weaknesses") for finding in analysis[group]
        ]
        if [item.finding_id for item in self.findings] != expected_findings:
            raise ValueError("Finding IDs do not match the strategy analysis.")

        expected_actions = [action["id"] for action in analysis["actions"]]
        if [item.action_id for item in self.actions] != expected_actions:
            raise ValueError("Action IDs or order do not match the strategy analysis.")

        return self
