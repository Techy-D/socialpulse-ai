"""Tests for ``app.llm.brand_profile_service.build_brand_profile``."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
from postgrest.exceptions import APIError

from app.llm import brand_profile_service
from app.llm.brand_profile_service import BrandProfileError, build_brand_profile

WORKSPACE_ID = UUID("50000000-0000-4000-8000-000000000001")
OTHER_WORKSPACE_ID = "50000000-0000-4000-8000-000000000002"
SAFETY_FIELDS = ("blocked_keywords", "blocked_categories", "restricted_topics")
MISSING = object()


class FakeQuery:
    """Minimal ``table().select().eq().limit().execute()`` chain."""

    def __init__(self, client: FakeClient, table: str) -> None:
        self.client, self.table, self.calls = client, table, []

    def select(self, columns: str) -> FakeQuery:
        self.calls.append(("select", columns))
        return self

    def eq(self, column: str, value: Any) -> FakeQuery:
        self.calls.append(("eq", column, value))
        return self

    def limit(self, count: int) -> FakeQuery:
        self.calls.append(("limit", count))
        return self

    def execute(self) -> SimpleNamespace:
        self.client.queries.append((self.table, self.calls))
        if self.client.error is not None:
            raise self.client.error
        return SimpleNamespace(data=self.client.workspace_rows)


class FakeClient:
    def __init__(self, workspace_rows: Any = None, error: Exception | None = None) -> None:
        self.workspace_rows = (
            [{"name": "Stride Labs"}] if workspace_rows is None else workspace_rows
        )
        self.error = error
        self.queries: list[tuple[str, list[tuple]]] = []

    def table(self, name: str) -> FakeQuery:
        return FakeQuery(self, name)


def make_product(**overrides: Any) -> dict[str, Any]:
    product = {
        "id": "10000000-0000-4000-8000-000000000001",
        "workspace_id": str(WORKSPACE_ID),
        "name": "Cloudstep Runner",
        "category": "Footwear",
        "keywords": ["running", "lightweight"],
    }
    product.update(overrides)
    return product


def safety_rules(**overrides: Any) -> dict[str, Any]:
    rules = {"blocked_keywords": [], "blocked_categories": [], "restricted_topics": []}
    rules.update(overrides)
    return {k: v for k, v in rules.items() if v is not MISSING}


@pytest.fixture()
def rules(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Mutable holder: set ``rules["value"]`` or ``rules["error"]`` per test."""
    state: dict[str, Any] = {"value": safety_rules(), "error": None, "calls": []}

    def fake_load(client: Any, workspace_id: UUID) -> Any:
        state["calls"].append((client, workspace_id))
        if state["error"] is not None:
            raise state["error"]
        return state["value"]

    monkeypatch.setattr(brand_profile_service, "load_brand_safety_rules", fake_load)
    return state


def build(client: FakeClient | None = None, product: dict[str, Any] | None = None):
    return build_brand_profile(client or FakeClient(), WORKSPACE_ID, product or make_product())


# 1, 2, 5: successful construction and field mapping


def test_builds_profile_from_stored_workspace_and_product_data(rules):
    rules["value"] = safety_rules(blocked_keywords=["knockoff"])
    client = FakeClient()

    profile = build(client)

    assert profile.brand_name == "Stride Labs"
    assert profile.industry == "Footwear"
    assert profile.keywords == ["running", "lightweight"]
    assert profile.forbidden_claims == ["knockoff"]
    assert profile.tone == "" and profile.target_audience == ""  # No verified source.
    assert client.queries == [
        ("workspaces", [("select", "name"), ("eq", "id", str(WORKSPACE_ID)), ("limit", 1)])
    ]
    assert rules["calls"] == [(client, WORKSPACE_ID)]


@pytest.mark.parametrize(
    ("name_row", "category", "expected_name", "expected_industry"),
    [
        ("  Stride Labs  ", "  Footwear  ", "Stride Labs", "Footwear"),
        ("Stride Labs", None, "Stride Labs", ""),
        ("Stride Labs", 42, "Stride Labs", ""),
        ("Stride Labs", MISSING, "Stride Labs", ""),
    ],
    ids=["stripped", "none-category", "non-string-category", "missing-category"],
)
def test_workspace_name_and_category_mapping(
    rules, name_row, category, expected_name, expected_industry
):
    product = make_product(category=category)
    if category is MISSING:
        del product["category"]

    profile = build(FakeClient([{"name": name_row}]), product)

    assert (profile.brand_name, profile.industry) == (expected_name, expected_industry)


# 3: keyword cleaning


@pytest.mark.parametrize(
    ("keywords", "expected"),
    [
        (["  running   shoes ", "\tlight\nweight"], ["running shoes", "light weight"]),
        (["a", "", "   ", "b"], ["a", "b"]),
        (["Running", "running", "RUNNING ", "Run"], ["Running", "Run"]),
        (["ok", 5, None, ["x"], "fine"], ["ok", "fine"]),
        (("a", "b"), ["a", "b"]),
        (None, []),
        ("not-a-list", []),
        ([], []),
    ],
    ids=[
        "whitespace",
        "blanks",
        "case-insensitive-dedupe",
        "non-strings",
        "tuple",
        "none",
        "string",
        "empty",
    ],
)
def test_keywords_are_cleaned(rules, keywords, expected):
    assert build(product=make_product(keywords=keywords)).keywords == expected


# 4: forbidden claims


def test_forbidden_claims_combine_all_safety_fields_in_order_without_duplicates(rules):
    rules["value"] = safety_rules(
        blocked_keywords=["Knockoff", "  fake  deal "],
        blocked_categories=["weapons", "knockoff", ""],
        restricted_topics=["Politics", "FAKE DEAL"],
    )

    assert build().forbidden_claims == ["Knockoff", "fake deal", "weapons", "Politics"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (safety_rules(blocked_keywords=("b", "a"), restricted_topics=["c"]), ["b", "a", "c"]),
        (
            SimpleNamespace(
                blocked_keywords=("b", "a"), blocked_categories=[], restricted_topics=["c"]
            ),
            ["b", "a", "c"],
        ),
        # Sets have no order, so they are sorted for a deterministic result.
        (
            safety_rules(blocked_keywords={"b", "a"}, restricted_topics=frozenset({"c"})),
            ["a", "b", "c"],
        ),
    ],
    ids=["mapping-tuples", "object-attributes", "sets-sorted"],
)
def test_safety_rules_may_be_mapping_or_object_and_list_tuple_or_set(rules, value, expected):
    rules["value"] = value

    assert build().forbidden_claims == expected


# 6: workspace mismatch


@pytest.mark.parametrize(
    "workspace_id",
    [OTHER_WORKSPACE_ID, None, "", MISSING],
    ids=["other", "none", "empty", "missing"],
)
def test_product_of_another_workspace_is_rejected_before_any_query(rules, workspace_id):
    product = make_product(workspace_id=workspace_id)
    if workspace_id is MISSING:
        del product["workspace_id"]
    client = FakeClient()

    with pytest.raises(BrandProfileError, match="Product does not belong to the workspace."):
        build(client, product)

    assert client.queries == [] and rules["calls"] == []


# 7: workspace name


@pytest.mark.parametrize(
    "rows",
    [[], None, [{}], [{"name": None}], [{"name": ""}], [{"name": "   "}], [{"name": 5}]],
    ids=[
        "no-rows",
        "none",
        "no-name-key",
        "null-name",
        "empty-name",
        "blank-name",
        "non-string-name",
    ],
)
def test_missing_or_invalid_workspace_name_is_an_error(rules, rows):
    client = FakeClient(workspace_rows=rows if rows is not None else [])
    client.workspace_rows = rows  # Allow ``None`` (empty response data).

    with pytest.raises(BrandProfileError, match="Workspace name is unavailable."):
        build(client)

    assert rules["calls"] == []  # Safety rules are not loaded without a brand name.


# 8: workspace database failure

DB_ERRORS = [
    pytest.param(lambda: RuntimeError("secret"), id="runtime"),
    pytest.param(
        lambda: APIError({"message": "secret", "code": "XX000", "hint": None, "details": None}),
        id="api",
    ),
    pytest.param(lambda: httpx.ConnectError("secret"), id="http"),
]


@pytest.mark.parametrize("make_error", DB_ERRORS)
def test_workspace_load_failure_raises_brand_profile_error(rules, caplog, make_error):
    error = make_error()

    with pytest.raises(
        BrandProfileError, match="Brand profile data could not be loaded."
    ) as caught:
        build(FakeClient(error=error))

    assert caught.value.__cause__ is error
    assert rules["calls"] == []
    assert "secret" not in caplog.text  # Only the exception type is logged.


# 9: safety settings loading failure


@pytest.mark.parametrize(
    "make_error",
    [*DB_ERRORS, pytest.param(lambda: ValueError("secret"), id="invalid-settings")],
)
def test_safety_settings_load_failure_raises_brand_profile_error(rules, caplog, make_error):
    error = make_error()
    rules["error"] = error

    with pytest.raises(
        BrandProfileError, match="Brand-safety settings could not be loaded."
    ) as caught:
        build()

    assert caught.value.__cause__ is error
    assert "secret" not in caplog.text


# 10: invalid or malformed safety fields


@pytest.mark.parametrize("field", SAFETY_FIELDS)
@pytest.mark.parametrize(
    "bad_value",
    ["text", None, 5, {"a": 1}, ["ok", 1], ["ok", None], {"ok", 1}, MISSING],
    ids=[
        "string",
        "none",
        "int",
        "dict",
        "list-with-int",
        "list-with-none",
        "set-with-int",
        "missing",
    ],
)
def test_invalid_safety_field_is_an_error_never_skipped(rules, field, bad_value):
    rules["value"] = safety_rules(**{field: bad_value})

    with pytest.raises(BrandProfileError, match="Brand-safety settings are invalid."):
        build()


def test_object_rules_missing_a_safety_field_are_invalid(rules):
    rules["value"] = SimpleNamespace(blocked_keywords=[], blocked_categories=[])

    with pytest.raises(BrandProfileError, match="Brand-safety settings are invalid."):
        build()
