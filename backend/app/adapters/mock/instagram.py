"""Mock adapter for Instagram."""


from app.adapters.mock.base import MockPlatformAdapter


class InstagramMockAdapter(MockPlatformAdapter):
    """Instagram adapter using local SocialPulse demo data."""

    platform = "instagram"
