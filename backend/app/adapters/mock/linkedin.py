"""Mock adapter for LinkedIn."""

from app.adapters.mock.base import MockPlatformAdapter


class LinkedInMockAdapter(MockPlatformAdapter):
    """LinkedIn adapter using local SocialPulse demo data."""

    platform = "linkedin"
