from pathlib import Path

from app.llm.schemas.content_generation import ContentDrafts


def test_multi_platform_fixture_matches_schema():
    fixture_path = (
        Path(__file__).resolve().parents[2]
        / "fixtures"
        / "agents"
        / "multi_platform_content_generation.json"
    )

    fixture_data = fixture_path.read_text(encoding="utf-8")

    drafts = ContentDrafts.model_validate_json(fixture_data)

    assert drafts.instagram.caption
    assert drafts.youtube.title
    assert drafts.youtube.script
    assert drafts.linkedin.post

    assert drafts.instagram.hashtags
    assert drafts.linkedin.hashtags
