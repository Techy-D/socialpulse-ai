from dataclasses import dataclass
from datetime import datetime


@dataclass
class NormalizedMetrics:
    """Common metrics format for all social media platforms."""

    platform: str
    platform_post_id: str

    views: int | None = None
    reach: int | None = None
    impressions: int | None = None

    likes: int | None = None
    comments: int | None = None
    shares: int | None = None

    recorded_at: datetime | None = None

    def to_dict(self):
        return {
            "platform": self.platform,
            "platform_post_id": self.platform_post_id,
            "views": self.views,
            "reach": self.reach,
            "impressions": self.impressions,
            "likes": self.likes,
            "comments": self.comments,
            "shares": self.shares,
            "recorded_at": (self.recorded_at.isoformat() if self.recorded_at else None),
        }
