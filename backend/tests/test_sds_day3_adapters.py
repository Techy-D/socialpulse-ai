
import asyncio

import pytest
from scripts.mock_data import generate_demo_data

from app.adapters.mock.instagram import InstagramMockAdapter
from app.adapters.mock.linkedin import LinkedInMockAdapter
from app.adapters.registry import CapabilityRegistry


@pytest.fixture
def demo_tables():
    data = generate_demo_data(
        "ed77374d-17f1-4c75-b2dd-7c1ecb418b95",
        ("Northstar Organics", "UrbanNest Living"),
    )
    return data["tables"]


@pytest.mark.parametrize(
    ("adapter_class", "platform"),
    [
        (InstagramMockAdapter, "instagram"),
        (LinkedInMockAdapter, "linkedin"),
    ],
)
def test_fetch_posts_returns_only_own_platform(demo_tables, adapter_class, platform):
    adapter = adapter_class(demo_tables)
    posts = asyncio.run(adapter.fetch_posts("mock-token"))

    assert posts
    assert all(post["platform"] == platform for post in posts)


@pytest.mark.parametrize(
    "adapter_class",
    [InstagramMockAdapter, LinkedInMockAdapter],
)
def test_fetch_posts_limit_and_cursor(demo_tables, adapter_class):
    adapter = adapter_class(demo_tables)

    first_page = asyncio.run(adapter.fetch_posts("token", limit=2))
    assert len(first_page) == 2

    next_page = asyncio.run(
        adapter.fetch_posts("token", limit=2, cursor=first_page[-1]["id"])
    )
    assert all(post["id"] != first_page[-1]["id"] for post in next_page)


@pytest.mark.parametrize(
    "adapter_class",
    [InstagramMockAdapter, LinkedInMockAdapter],
)
def test_fetch_metrics(demo_tables, adapter_class):
    adapter = adapter_class(demo_tables)
    posts = asyncio.run(adapter.fetch_posts("token", limit=3))

    metrics = asyncio.run(
        adapter.fetch_metrics("token", [post["id"] for post in posts])
    )

    assert set(metrics).issubset({post["id"] for post in posts})


@pytest.mark.parametrize(
    "adapter_class",
    [InstagramMockAdapter, LinkedInMockAdapter],
)
def test_fetch_comments(demo_tables, adapter_class):
    adapter = adapter_class(demo_tables)
    posts = asyncio.run(adapter.fetch_posts("token", limit=1))

    comments = asyncio.run(
        adapter.fetch_comments("token", posts[0]["id"], limit=5)
    )

    assert len(comments) <= 5
    assert all(comment["post_id"] == posts[0]["id"] for comment in comments)


def test_fetch_comments_rejects_other_platform_post(demo_tables):
    instagram = InstagramMockAdapter(demo_tables)
    linkedin = LinkedInMockAdapter(demo_tables)

    linkedin_posts = asyncio.run(linkedin.fetch_posts("token", limit=1))
    comments = asyncio.run(
        instagram.fetch_comments("token", linkedin_posts[0]["id"])
    )

    assert comments == []


@pytest.mark.parametrize(
    "adapter_class",
    [InstagramMockAdapter, LinkedInMockAdapter],
)
def test_mock_publish(demo_tables, adapter_class):
    adapter = adapter_class(demo_tables)
    result = asyncio.run(
        adapter.publish("token", {"content": "Test post"})
    )

    assert result["is_mock"] is True
    assert result["status"] == "simulated"


def test_capability_registry_tracks_status(demo_tables):
    registry = CapabilityRegistry()
    adapter = InstagramMockAdapter(demo_tables)

    registry.register(
        adapter,
        capabilities=("posts", "metrics", "comments", "publish"),
    )

    assert registry.get_adapter("instagram") is adapter
    assert registry.get_status("instagram")["status"] == "unknown"

    registry.record_success("instagram")
    assert registry.get_status("instagram")["status"] == "available"

    registry.record_failure("instagram", "Test error")
    status = registry.get_status("instagram")

    assert status["status"] == "failed"
    assert status["last_error"] == "Test error"


def test_capability_registry_snapshot_and_unknown_platform(demo_tables):
    registry = CapabilityRegistry()
    registry.register(InstagramMockAdapter(demo_tables))

    assert "instagram" in registry.snapshot()

    with pytest.raises(KeyError):
        registry.get_status("unknown")
