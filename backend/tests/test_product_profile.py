import pytest

from app.analytics.embedding_support import content_hash
from app.analytics.product_profile import (
    MAX_CATEGORY_LENGTH,
    MAX_DESCRIPTION_LENGTH,
    MAX_KEYWORD_LENGTH,
    MAX_KEYWORDS,
    MAX_NAME_LENGTH,
    ProductProfile,
    prepare_product_text,
)

WORKSPACE_ID = "11111111-1111-1111-1111-111111111111"
OTHER_WORKSPACE_ID = "22222222-2222-2222-2222-222222222222"
PRODUCT_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"


def make_row(**overrides):
    row = {
        "id": PRODUCT_ID,
        "workspace_id": WORKSPACE_ID,
        "name": "Trail Shoes",
        "description": "Lightweight footwear",
        "category": "Footwear",
        "keywords": ["running", "outdoor"],
    }
    row.update(overrides)
    return row


def build(**overrides):
    return ProductProfile.from_row(make_row(**overrides), workspace_id=WORKSPACE_ID)


def digest(**overrides):
    return content_hash(prepare_product_text(build(**overrides)))


def test_text_fields_are_normalized():
    profile = build(
        name="  Trail   Shoes ",
        description="  Lightweight \n footwear  ",
        category="  Footwear ",
    )

    assert profile.name == "Trail Shoes"
    assert profile.description == "Lightweight footwear"
    assert profile.category == "Footwear"


def test_long_values_are_bounded():
    profile = build(
        name="n" * (MAX_NAME_LENGTH + 50),
        description="d" * (MAX_DESCRIPTION_LENGTH + 50),
        category="c" * (MAX_CATEGORY_LENGTH + 50),
        keywords=["k" * (MAX_KEYWORD_LENGTH + 50)],
    )

    assert len(profile.name) <= MAX_NAME_LENGTH
    assert len(profile.description) <= MAX_DESCRIPTION_LENGTH
    assert len(profile.category) <= MAX_CATEGORY_LENGTH
    assert len(profile.keywords[0]) <= MAX_KEYWORD_LENGTH


@pytest.mark.parametrize(
    "raw",
    ["Running, outdoor; running\nTrail", ["Running", " outdoor ", "running", "", "Trail"]],
)
def test_keywords_are_split_and_deduplicated_case_insensitively(raw):
    assert build(keywords=raw).keywords == ("Running", "outdoor", "Trail")


@pytest.mark.parametrize("raw", [None, 42, {"running": True}])
def test_unsupported_keyword_shapes_are_ignored(raw):
    assert build(keywords=raw).keywords == ()


def test_keyword_count_is_capped():
    profile = build(keywords=[f"keyword{i}" for i in range(MAX_KEYWORDS + 10)])

    assert len(profile.keywords) == MAX_KEYWORDS


def test_ids_are_canonicalized():
    profile = build(id=PRODUCT_ID.upper())

    assert profile.product_id == PRODUCT_ID
    assert profile.workspace_id == WORKSPACE_ID


@pytest.mark.parametrize(
    "overrides",
    [
        {"id": None},
        {"id": "not-a-uuid"},
        {"workspace_id": None},
        {"workspace_id": "not-a-uuid"},
        {"workspace_id": OTHER_WORKSPACE_ID},
        {"name": None, "description": None, "keywords": []},
        {"name": "  ", "description": "", "category": None, "keywords": [" "]},
    ],
)
def test_unusable_rows_return_none(overrides):
    assert build(**overrides) is None


def test_invalid_expected_workspace_raises():
    with pytest.raises(ValueError):
        ProductProfile.from_row(make_row(), workspace_id="not-a-uuid")


@pytest.mark.parametrize("field", ["name", "description", "keywords"])
def test_one_strong_field_is_enough(field):
    overrides = {"name": None, "description": None, "category": None, "keywords": []}
    overrides[field] = ["running"] if field == "keywords" else "running"

    assert build(**overrides).is_embeddable


def test_embedding_text_has_values_in_a_fixed_order():
    text = prepare_product_text(build())
    values = ["Trail Shoes", "Footwear", "Lightweight footwear", "running, outdoor"]
    positions = [text.index(value) for value in values]

    assert positions == sorted(positions)
    assert text == prepare_product_text(build())


def test_embedding_text_omits_missing_fields():
    text = prepare_product_text(build(category=None, keywords=[]))

    assert "Category" not in text
    assert "Keywords" not in text


def test_hash_is_stable_for_equivalent_input():
    assert digest() == digest(name="  Trail   Shoes ", keywords="running, outdoor")


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": "Road Shoes"},
        {"description": "Heavy footwear"},
        {"category": "Apparel"},
        {"keywords": ["running"]},
    ],
)
def test_hash_changes_with_content(overrides):
    assert digest(**overrides) != digest()
