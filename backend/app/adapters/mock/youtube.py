"""Mock adapter for YouTube."""

from app.adapters.mock.base import MockPlatformAdapter


class YouTubeMockAdapter(MockPlatformAdapter):
    """YouTube adapter using local SocialPulse demo data."""

    platform = "youtube"
