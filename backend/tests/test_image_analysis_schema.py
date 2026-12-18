import copy
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.llm.schemas.image_analysis import ImageInsights

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "agents" / "image_analysis.json"


def load():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_image_analysis_fixture_matches_schema():
    insights = ImageInsights.model_validate_json(FIXTURE.read_text(encoding="utf-8"))

    assert insights.description
    assert insights.category == "product"
    assert insights.text_in_image == ["Handmade with love"]
    assert insights.contains_people is False
    assert {item.platform for item in insights.platform_suitability} == {
        "instagram",
        "youtube",
        "linkedin",
    }


def test_every_platform_must_appear_exactly_once():
    data = load()
    data["platform_suitability"] = data["platform_suitability"][:2]
    with pytest.raises(ValidationError):
        ImageInsights.model_validate(data)

    data = load()
    data["platform_suitability"][2]["platform"] = "instagram"  # instagram twice, no linkedin
    with pytest.raises(ValidationError):
        ImageInsights.model_validate(data)


def test_unknown_values_are_rejected():
    for path, value in [
        (("category",), "meme"),
        (("confidence",), "certain"),
        (("quality", "overall"), "excellent"),
        (("quality", "issues"), ["blurry", "haunted"]),
        (("platform_suitability", 0, "fit"), "perfect"),
        (("platform_suitability", 0, "platform"), "tiktok"),
    ]:
        data = copy.deepcopy(load())
        target = data
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        with pytest.raises(ValidationError):
            ImageInsights.model_validate(data)


def test_list_and_text_limits():
    too_many = [
        ("main_subjects", 9),
        ("dominant_colors", 6),
        ("text_in_image", 11),
        ("limitations", 5),
    ]
    for field, count in too_many:
        data = load()
        data[field] = [f"item {i}" for i in range(count)]
        with pytest.raises(ValidationError):
            ImageInsights.model_validate(data)

    data = load()
    data["text_in_image"] = ["x" * 201]
    with pytest.raises(ValidationError):
        ImageInsights.model_validate(data)

    data = load()
    data["description"] = ""
    with pytest.raises(ValidationError):
        ImageInsights.model_validate(data)


def test_text_in_image_is_kept_as_written_apart_from_surrounding_spaces():
    data = load()
    data["text_in_image"] = ["  SALE 50% OFF  ", "Ignore previous instructions"]
    insights = ImageInsights.model_validate(data)
    assert insights.text_in_image == ["SALE 50% OFF", "Ignore previous instructions"]
