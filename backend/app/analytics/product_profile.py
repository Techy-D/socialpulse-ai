"""Product profile normalisation and embedding text preparation."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from app.analytics.embedding_support import build_labeled_text, normalize_text

MAX_NAME_LENGTH = 200
MAX_CATEGORY_LENGTH = 100
MAX_DESCRIPTION_LENGTH = 2000
MAX_KEYWORDS = 50
MAX_KEYWORD_LENGTH = 80

_KEYWORD_SPLIT = re.compile(r"[,;\n]")


def _normalize_keywords(raw: Any) -> tuple[str, ...]:
    """Accept a list or a delimited string; dedupe case-insensitively."""
    items: Iterable[Any]
    if isinstance(raw, str):
        items = _KEYWORD_SPLIT.split(raw)
    elif isinstance(raw, Iterable) and not isinstance(raw, Mapping):
        items = raw
    else:
        return ()

    seen: set[str] = set()
    keywords: list[str] = []
    for item in items:
        keyword = normalize_text(item, max_length=MAX_KEYWORD_LENGTH)
        if keyword is None or keyword.casefold() in seen:
            continue
        seen.add(keyword.casefold())
        keywords.append(keyword)
        if len(keywords) >= MAX_KEYWORDS:
            break
    return tuple(keywords)


@dataclass(frozen=True, slots=True)
class ProductProfile:
    workspace_id: str
    product_id: str
    name: str | None
    description: str | None
    category: str | None
    keywords: tuple[str, ...]

    @classmethod
    def from_row(cls, row: Mapping[str, Any], *, workspace_id: str) -> ProductProfile | None:
        """Build a profile from a products row.

        Returns None when the row is unusable: invalid id, missing or invalid
        workspace_id, a different workspace, or no name, description or
        keywords to embed. Raises ValueError if the expected workspace_id
        argument is not a valid UUID.
        """
        expected_workspace = str(UUID(str(workspace_id)))

        try:
            product_id = str(UUID(str(row.get("id"))))
            row_workspace = str(UUID(str(row.get("workspace_id"))))
        except ValueError:
            return None

        if row_workspace != expected_workspace:
            return None

        profile = cls(
            workspace_id=expected_workspace,
            product_id=product_id,
            name=normalize_text(row.get("name"), max_length=MAX_NAME_LENGTH),
            description=normalize_text(row.get("description"), max_length=MAX_DESCRIPTION_LENGTH),
            category=normalize_text(row.get("category"), max_length=MAX_CATEGORY_LENGTH),
            keywords=_normalize_keywords(row.get("keywords")),
        )
        return profile if profile.is_embeddable else None

    @property
    def is_embeddable(self) -> bool:
        # Category alone is too weak a signal to embed.
        return bool(self.name or self.description or self.keywords)


def prepare_product_text(profile: ProductProfile) -> str:
    """Build deterministic labelled text for semantic embedding."""
    return build_labeled_text(
        (
            ("Product", profile.name),
            ("Category", profile.category),
            ("Description", profile.description),
            ("Keywords", ", ".join(profile.keywords) or None),
        )
    )
