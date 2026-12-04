"""Deterministic SocialPulse demo-data generator matching docs/database-mapping.md."""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, uuid5

PLATFORMS = ("youtube", "instagram", "linkedin")
POSTS_PER_BRAND = 100
FEEDBACK_PER_POST = 10
SEED_NAMESPACE = "socialpulse-ai-demo-v1"

POST_TEXT = [
    "Discover how our latest launch makes everyday work simpler.",
    "A closer look at what our community has been asking for.",
    "Small improvements can make a meaningful difference.",
    "Behind the scenes: how our team brings this product to life.",
    "Your feedback helps us build better experiences.",
    "Three practical ways to get more from your daily routine.",
]
FEEDBACK_TEXT = {
    "en": [
        "This is really useful. Thanks for sharing!",
        "Can you explain how this works?",
        "I would love to see more features like this.",
        "The quality looks great. Where can I learn more?",
        "I had an issue with the setup and need some help.",
        "This is exactly what I was looking for.",
        "The explanation could be a little clearer.",
        "Great update. Looking forward to the next one.",
    ],
    "hi": [
        "यह जानकारी बहुत उपयोगी है। धन्यवाद!",
        "क्या आप इसके बारे में थोड़ा और बता सकते हैं?",
        "मुझे यह नया फीचर बहुत पसंद आया।",
        "इसे इस्तेमाल करने का तरीका समझा सकते हैं?",
    ],
    "mr": [
        "ही माहिती खूप उपयुक्त आहे. धन्यवाद!",
        "याबद्दल थोडे अधिक सांगू शकता का?",
        "मला हे नवीन फीचर आवडले.",
        "हे वापरण्याची पद्धत समजावून सांगाल का?",
    ],
}
SENTIMENT_BY_TEXT = {
    "positive": 0.91,
    "neutral": 0.62,
    "negative": 0.88,
}


def stable_id(kind: str, key: str) -> str:
    """Return a repeatable UUID so rerunning the seed does not create duplicates."""
    return str(uuid5(NAMESPACE_URL, f"{SEED_NAMESPACE}:{kind}:{key}"))


def generate_demo_data(owner_id: str, brand_names: tuple[str, str]) -> dict:
    """Generate two demo workspaces, three platforms, 200 posts and 2,000 comments."""
    rng = random.Random(20261204)
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

    def sid(kind: str, key: str) -> str:
        return stable_id(kind, f"{owner_id}:{key}")

    data: dict[str, list[dict]] = {
        table: []
        for table in (
            "workspaces",
            "workspace_members",
            "social_accounts",
            "posts",
            "post_metrics",
            "feedback",
            "sentiment_results",
            "trends",
            "products",
            "trend_product_matches",
            "drafts",
        )
    }
    workspace_ids: list[str] = []

    for brand_index, brand_name in enumerate(brand_names, start=1):
        workspace_id = sid("workspace", f"brand-{brand_index}")
        workspace_ids.append(workspace_id)
        data["workspaces"].append(
            {
                "id": workspace_id,
                "name": brand_name,
                "owner_id": owner_id,
            }
        )
        data["workspace_members"].append(
            {
                "workspace_id": workspace_id,
                "user_id": owner_id,
                "role": "owner",
            }
        )

        account_ids: dict[str, str] = {}
        for platform in PLATFORMS:
            account_id = sid("account", f"{brand_index}:{platform}")
            account_ids[platform] = account_id
            data["social_accounts"].append(
                {
                    "id": account_id,
                    "workspace_id": workspace_id,
                    "platform": platform,
                    "account_name": f"{brand_name} {platform.title()}",
                    "platform_account_id": f"demo-{brand_index}-{platform}",
                }
            )

        brand_post_ids: list[str] = []
        brand_feedback_ids: list[str] = []
        for post_index in range(POSTS_PER_BRAND):
            platform = PLATFORMS[post_index % len(PLATFORMS)]
            post_id = sid("post", f"{brand_index}:{post_index}")
            brand_post_ids.append(post_id)
            published_at = now - timedelta(days=post_index % 60, hours=post_index % 24)
            data["posts"].append(
                {
                    "id": post_id,
                    "social_account_id": account_ids[platform],
                    "content": POST_TEXT[post_index % len(POST_TEXT)],
                    "post_type": ("image", "carousel", "text", "video")[post_index % 4],
                    "status": "published",
                    "published_at": published_at.isoformat(),
                }
            )

            comment_count = FEEDBACK_PER_POST
            data["post_metrics"].append(
                {
                    "id": sid("metric", f"{brand_index}:{post_index}"),
                    "post_id": post_id,
                    "views": rng.randint(800, 25000),
                    "likes": rng.randint(20, 1800),
                    "comments": comment_count,
                    "shares": rng.randint(2, 300),
                    "reach": rng.randint(500, 18000),
                    "impressions": rng.randint(900, 30000),
                    "recorded_at": (published_at + timedelta(days=1)).isoformat(),
                }
            )

            for comment_index in range(FEEDBACK_PER_POST):
                feedback_id = sid(
                    "feedback", f"{brand_index}:{post_index}:{comment_index}"
                )
                brand_feedback_ids.append(feedback_id)
                language = ("en", "en", "en", "hi", "mr")[comment_index % 5]
                content = FEEDBACK_TEXT[language][
                    (post_index + comment_index) % len(FEEDBACK_TEXT[language])
                ]
                sentiment = ("positive", "neutral", "positive", "negative", "neutral")[
                    (post_index + comment_index) % 5
                ]
                feedback_created = published_at + timedelta(hours=comment_index + 1)
                data["feedback"].append(
                    {
                        "id": feedback_id,
                        "workspace_id": workspace_id,
                        "post_id": post_id,
                        "source_platform": platform,
                        "external_feedback_id": f"demo-{brand_index}-{post_index}-{comment_index}",
                        "author_name": f"Community member {comment_index + 1}",
                        "content": content,
                        "feedback_created_at": feedback_created.isoformat(),
                    }
                )
                data["sentiment_results"].append(
                    {
                        "id": sid(
                            "sentiment", f"{brand_index}:{post_index}:{comment_index}"
                        ),
                        "feedback_id": feedback_id,
                        "sentiment_label": sentiment,
                        "sentiment_score": SENTIMENT_BY_TEXT[sentiment],
                        "language": language,
                        "model_name": "demo-seed-v1",
                    }
                )

        trend_ids: list[str] = []
        for trend_index in range(6):
            trend_id = sid("trend", f"{brand_index}:{trend_index}")
            trend_ids.append(trend_id)
            data["trends"].append(
                {
                    "id": trend_id,
                    "workspace_id": workspace_id,
                    "keyword": (
                        "creator economy",
                        "community engagement",
                        "short-form video",
                        "customer experience",
                        "sustainable products",
                        "AI productivity",
                    )[trend_index],
                    "source": "demo_seed",
                    "region": "IN",
                    "trend_value": float(40 + trend_index * 8 + brand_index),
                    "momentum": ("growing", "emerging", "stable")[trend_index % 3],
                    "source_status": "checked",
                    "checked_at": now.isoformat(),
                }
            )

        product_ids: list[str] = []
        for product_index in range(2):
            product_id = sid("product", f"{brand_index}:{product_index}")
            product_ids.append(product_id)
            data["products"].append(
                {
                    "id": product_id,
                    "workspace_id": workspace_id,
                    "name": f"{brand_name} Product {product_index + 1}",
                    "description": f"Demo product {product_index + 1} for {brand_name}.",
                    "category": ("consumer", "software")[product_index],
                    "keywords": [
                        "demo",
                        brand_name.lower(),
                        f"product-{product_index + 1}",
                    ],
                }
            )

        for trend_index, trend_id in enumerate(trend_ids):
            product_id = product_ids[trend_index % len(product_ids)]
            data["trend_product_matches"].append(
                {
                    "id": sid("match", f"{brand_index}:{trend_index}"),
                    "workspace_id": workspace_id,
                    "trend_id": trend_id,
                    "product_id": product_id,
                    "match_score": round(0.65 + (trend_index * 0.04), 2),
                    "match_reason": "Seeded demo match based on overlapping product and trend keywords.",
                }
            )

        for draft_index in range(3):
            platform = PLATFORMS[draft_index]
            data["drafts"].append(
                {
                    "id": sid("draft", f"{brand_index}:{draft_index}"),
                    "workspace_id": workspace_id,
                    "social_account_id": account_ids[platform],
                    "trend_id": trend_ids[draft_index],
                    "created_by": owner_id,
                    "platform": platform,
                    "content": f"{brand_name}: a demo content draft inspired by {data['trends'][-6 + draft_index]['keyword']}.",
                    "status": "draft",
                }
            )

    return {"workspace_ids": workspace_ids, "tables": data}
