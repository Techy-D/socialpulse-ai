import pytest

from app.images import prompting as p
from app.images.errors import ImageGenerationError

DRAFT = {
    "platform": "instagram",
    "content": "Handmade silver earrings for everyday style. Shop now!",
}


def code_of(**kwargs):
    with pytest.raises(ImageGenerationError) as caught:
        p.build_image_request(**kwargs)
    return caught.value.code


def test_prompt_contains_the_subject_style_framing_and_safety_constraints():
    request = p.build_image_request(DRAFT)

    assert request.prompt.startswith("Handmade silver earrings for everyday style. Shop now")
    assert p.STYLES["photo"] in request.prompt
    assert p.PLATFORM_FRAMING["instagram"] in request.prompt
    assert request.prompt.endswith(p.CONSTRAINTS + ".")
    assert (request.platform, request.style, request.prompt_version) == ("instagram", "photo", "v1")


def test_each_platform_gets_its_own_shape_in_multiples_of_sixteen():
    sizes = {}
    for platform in ("instagram", "youtube", "linkedin"):
        request = p.build_image_request({**DRAFT, "platform": platform})
        sizes[platform] = (request.width, request.height)
        assert request.width % 16 == 0 and request.height % 16 == 0
    assert sizes == {"instagram": (1024, 1280), "youtube": (1280, 720), "linkedin": (1216, 640)}


def test_platform_name_is_normalised():
    assert p.build_image_request({**DRAFT, "platform": "  Instagram "}).platform == "instagram"


def test_links_mentions_emoji_and_hashtag_marks_are_removed_but_words_stay():
    draft = {
        "platform": "youtube",
        "content": "Check this out \U0001f31f https://shop.example.com/a?b=1 @brandname #EverydayIdeas www.x.co",
    }
    prompt = p.build_image_request(draft).prompt

    assert "http" not in prompt and "www" not in prompt and "@" not in prompt
    assert "#" not in prompt and "\U0001f31f" not in prompt
    assert "EverydayIdeas" in prompt


def test_control_characters_and_extra_spaces_are_cleaned():
    assert p.clean_text("line1\x00\x07   line2\n\n\tline3") == "line1 line2 line3"
    assert p.clean_text(None) == "" and p.clean_text(42) == ""


def test_long_drafts_are_cut_and_the_safety_wording_survives():
    draft = {"platform": "linkedin", "content": "word " * 1000}
    request = p.build_image_request(draft, trend_keyword="x" * 500, product_name="y" * 500)

    assert len(request.prompt) <= p.MAX_PROMPT_CHARS
    assert request.prompt.endswith(p.CONSTRAINTS + ".")


def test_trend_and_product_are_added_when_given():
    request = p.build_image_request(
        DRAFT, trend_keyword="minimal jewellery", product_name="Silver Hoops"
    )
    assert "Featuring: Silver Hoops" in request.prompt
    assert "Theme: minimal jewellery" in request.prompt


def test_a_draft_with_no_words_can_still_be_built_from_the_trend():
    request = p.build_image_request(
        {"platform": "youtube", "content": "\U0001f31f"}, trend_keyword="autumn"
    )
    assert "Theme: autumn" in request.prompt


def test_same_input_gives_the_same_request_and_style_changes_it():
    assert p.build_image_request(DRAFT, seed=7) == p.build_image_request(DRAFT, seed=7)
    assert p.build_image_request(DRAFT, seed=7).seed == 7
    flat = p.build_image_request(DRAFT, style="flat_design")
    assert (
        flat.prompt != p.build_image_request(DRAFT).prompt
        and p.STYLES["flat_design"] in flat.prompt
    )


def test_bad_arguments_are_rejected():
    with pytest.raises(ValueError):
        p.build_image_request({**DRAFT, "platform": "tiktok"})
    with pytest.raises(ValueError):
        p.build_image_request({"content": "hi"})
    with pytest.raises(ValueError):
        p.build_image_request(DRAFT, style="oil_painting")
    for seed in (-1, True, "7", 1.5):
        with pytest.raises(ValueError):
            p.build_image_request(DRAFT, seed=seed)


def test_nothing_usable_in_the_draft_is_an_error_before_any_provider_call():
    assert code_of(draft={"platform": "instagram", "content": ""}) == "empty_prompt"
    assert (
        code_of(draft={"platform": "instagram", "content": "https://a.b @c \U0001f31f"})
        == "empty_prompt"
    )
    assert code_of(draft={"platform": "instagram"}) == "empty_prompt"


def test_clearly_unsuitable_content_is_refused_as_a_whole_word_only():
    assert code_of(draft={"platform": "instagram", "content": "An NSFW photo"}) == "prompt_rejected"
    assert code_of(draft={"platform": "instagram", "content": "so much gore!"}) == "prompt_rejected"
    assert (
        code_of(draft={"platform": "instagram", "content": "ok"}, trend_keyword="porn")
        == "prompt_rejected"
    )
    # words that merely contain a blocked word are fine
    safe = p.build_image_request({"platform": "instagram", "content": "A category of Essex goods"})
    assert "category" in safe.prompt


def test_describe_is_plain_data():
    data = p.build_image_request(DRAFT, seed=3).describe()
    assert set(data) == {"prompt", "width", "height", "platform", "style", "seed", "prompt_version"}
