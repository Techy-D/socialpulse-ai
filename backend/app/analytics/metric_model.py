from dataclasses import dataclass
from datetime import datetime
from typing import Optional


@dataclass
class NormalizedMetrics:
    """Common metrics format for all social media platforms."""

    platform: str
    platform_post_id: str

    views: Optional[int] = None
    reach: Optional[int] = None
    impressions: Optional[int] = None

    likes: Optional[int] = None
    comments: Optional[int] = None
    shares: Optional[int] = None

    recorded_at: Optional[datetime] = None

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
