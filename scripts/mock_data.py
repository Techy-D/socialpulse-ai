"""Deterministic SocialPulse demo-data generator matching docs/database-mapping.md."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

PLATFORMS = ("youtube", "instagram", "linkedin")
POSTS_PER_BRAND = 100
FEEDBACK_PER_POST = 10
SEED_NAMESPACE = "socialpulse-ai-demo-v1"

BRAND_PROFILES = {
    "Northstar Organics": {
        "products": ("aloe vera face wash", "herbal moisturizer", "daily skincare"),
        "topics": (
            "a gentle cleansing routine",
            "everyday self-care",
            "new skincare essentials",
        ),
    },
    "UrbanNest Living": {
        "products": ("space-saving shelves", "modular furniture", "smart lighting"),
        "topics": ("small-space design", "a more organized home", "modern interiors"),
    },
}
GENERIC_BRAND_PROFILE = {
    "products": (
        "everyday essentials",
        "thoughtful product details",
        "a new collection",
    ),
    "topics": ("daily routines", "practical design", "customer experiences"),
}

# Templates combine platform voice with each brand's own products and topics.
POST_TEMPLATES = {
    "instagram": (
        "A little detail we love: {product}. Made for {topic}. What would you pair it with? #{tag} #EverydayIdeas",
        "Meet {brand}'s {product} ✨ A simple idea for {topic}. Save this for later. #{tag} #DailyInspiration",
        "Your {topic} moment starts here. Take a closer look at {product} from {brand}. #{tag} #Community",
        "Quick question: how does {product} fit into your day? Tell us below. #{tag} #YourRoutine",
        "New from {brand}: {product}. Here’s a closer look at the details and finish. #{tag} #NewArrival",
        "Small change, fresh feel: explore {product} and share your favorite detail. #{tag} #MadeForEveryday",
        "A behind-the-scenes peek at {brand} and {topic}. Which part should we show next? #{tag} #BehindTheScenes",
        "Three ideas for {topic}, featuring {product}. Which one would you try first? #{tag} #EverydayIdeas",
        "A customer shared how {product} fits their day. Thanks for letting us feature your experience! #{tag} #CustomerStory",
        "Wondering about {product}? Leave a question for the {brand} team below. #{tag} #AskUs",
    ),
    "youtube": (
        "{brand} product tour: {product}\nSee the main details, how it is used, and answers to common questions about {topic}.",
        "How to use {product} | {brand} step-by-step guide\nFollow a practical walkthrough and see how {product} can fit into {topic}.",
        "{brand} review: living with {product}\nWe look at design, everyday use, and customer perspectives on {topic}.",
        "{topic}: {brand} answers your questions\nThis FAQ explains key details and includes a demonstration of {product}.",
        "Behind the launch of {brand}'s {product}\nThe team explains the product decisions and features created with {topic} in mind.",
        "A day with {product} | {brand} demonstration\nWatch a practical walkthrough and consider how it fits your approach to {topic}.",
        "{brand} tutorial: three approaches to {topic}\nFollow simple steps and see where {product} fits into each approach.",
        "Customer experience with {product} | {brand}\nHear a community perspective, then join us for a closer product tour.",
        "{brand} FAQ: details about {product}\nWe respond to viewer questions and explain the available features clearly.",
        "Introducing {product} from {brand}\nExplore the product details and see how it was designed to support {topic}.",
    ),
    "linkedin": (
        "At {brand}, product development begins with everyday needs. Our {product} reflects a considered approach to {topic}.",
        "Useful details shape customer experience. We are sharing what {brand} has learned while developing {product} for {topic}.",
        "A product launch is a chance to listen and learn. Meet {brand}'s {product}, developed with {topic} in mind.",
        "How can products fit more naturally into daily life? The {brand} team is exploring that question through {product} and {topic}.",
        "Customer conversations about {topic} help inform our work. This week, {brand} is discussing the design decisions behind {product}.",
        "An industry observation from {brand}: thoughtful design can make everyday choices more manageable. Our {product} reflects that principle.",
        "Developing {product} involves testing ideas and listening to feedback. We welcome professional perspectives on {topic}.",
        "How can teams make {topic} more practical? {brand} would welcome perspectives from professionals working in this area.",
        "Recent customer conversations are informing how {brand} approaches {product}. Thank you to everyone who shared feedback.",
        "Today {brand} is introducing {product} and the decisions behind its design. What details matter most to your customers?",
    ),
}

FEEDBACK_TEXT = {
    "en": {
        "positive": (
            "Really impressed with this! The quality is excellent.",
            "This looks thoughtfully made and easy to fit into my routine.",
            "I tried it recently and had a great experience. Thanks for sharing!",
            "The details look lovely. I would be happy to learn more.",
            "Such a useful idea, and the presentation is clear.",
            "I appreciate how practical this feels for everyday use.",
            "I like how clearly the details are explained.",
            "This feels like a thoughtful addition to an everyday routine.",
            "The design is appealing, and the information is helpful.",
        ),
        "neutral": (
            "Can you share more details about this?",
            "I am curious how this works in everyday use.",
            "What options are available, and where can I find them?",
            "Could you explain how to care for or set this up?",
            "I would like to compare the details before deciding.",
            "Is there a guide with more information about this?",
            "How does this compare with the other options in the range?",
            "Could you share the available sizes or product details?",
            "Where can I find care or setup instructions?",
        ),
        "negative": (
            "I expected better quality for the price.",
            "This did not work as well for me as I had hoped.",
            "The details in the post are not quite clear enough.",
            "My experience was disappointing, especially with the setup.",
            "I am not sure this is practical for my needs.",
            "I had a problem and have not found a helpful answer yet.",
            "The product did not meet my expectations after a few uses.",
            "I found the instructions difficult to follow.",
            "The details I needed were hard to find before purchasing.",
        ),
    },
    "hi": {
        "positive": (
            "यह बहुत अच्छा है! इसकी गुणवत्ता शानदार है।",
            "इसे रोज़मर्रा की दिनचर्या में शामिल करना आसान लगता है।",
            "जानकारी साझा करने के लिए धन्यवाद, यह सचमुच उपयोगी है।",
            "इसका डिज़ाइन बहुत सुंदर और सोच-समझकर बनाया गया लगता है।",
            "मुझे इसका यह तरीका पसंद आया, यह काफी व्यावहारिक है।",
            "इसे देखकर अच्छा लगा, इसके बारे में और जानना चाहूँगा।",
            "इसकी जानकारी साफ़ है और इसे इस्तेमाल करना आसान लगता है।",
            "यह रोज़मर्रा के काम के लिए एक अच्छी और उपयोगी चीज़ लगती है।",
            "इसकी बनावट पसंद आई, साझा करने के लिए धन्यवाद।",
        ),
        "neutral": (
            "क्या आप इसके बारे में थोड़ी और जानकारी दे सकते हैं?",
            "यह रोज़मर्रा में कैसे काम करता है?",
            "इसके कौन-कौन से विकल्प उपलब्ध हैं?",
            "इसे इस्तेमाल करने या संभालने का तरीका बताएँगे?",
            "फैसला करने से पहले मैं इसकी कुछ और जानकारी देखना चाहूँगा।",
            "क्या इसके बारे में कोई विस्तृत मार्गदर्शिका उपलब्ध है?",
            "क्या इसके दूसरे आकार या विकल्प भी उपलब्ध हैं?",
            "इसे साफ़ रखने या इस्तेमाल करने के निर्देश कहाँ मिलेंगे?",
            "क्या आप इसकी विशेषताओं के बारे में थोड़ा और बता सकते हैं?",
        ),
        "negative": (
            "मुझे इसकी गुणवत्ता उम्मीद के अनुसार नहीं लगी।",
            "यह मेरे लिए उतना उपयोगी नहीं रहा जितना मैंने सोचा था।",
            "पोस्ट में दी गई जानकारी थोड़ी अस्पष्ट लगी।",
            "इसे शुरू करने में परेशानी हुई और अनुभव निराशाजनक रहा।",
            "मुझे नहीं लगता कि यह मेरी ज़रूरत के लिए ठीक है।",
            "मुझे एक समस्या आई, लेकिन अभी तक मददगार जवाब नहीं मिला।",
            "कुछ बार इस्तेमाल करने के बाद यह मेरी उम्मीद पर खरा नहीं उतरा।",
            "इसे इस्तेमाल करने के निर्देश समझना थोड़ा मुश्किल था।",
            "खरीदने से पहले ज़रूरी जानकारी ढूँढ़ना कठिन लगा।",
        ),
    },
    "mr": {
        "positive": (
            "हे खूप छान आहे! गुणवत्ता देखील उत्तम आहे.",
            "दैनंदिन वापरात हे सहज बसू शकेल असे वाटते.",
            "ही माहिती दिल्याबद्दल धन्यवाद, खूप उपयोगी आहे.",
            "याची रचना सुंदर आणि विचारपूर्वक केलेली वाटते.",
            "ही कल्पना मला आवडली; रोजच्या वापरासाठी ती सोयीची आहे.",
            "हे पाहून छान वाटले, याबद्दल आणखी जाणून घ्यायला आवडेल.",
            "याची माहिती स्पष्ट आहे आणि वापरणे सोपे वाटते.",
            "दैनंदिन कामासाठी ही एक छान आणि उपयोगी गोष्ट वाटते.",
            "याची मांडणी आवडली, माहिती शेअर केल्याबद्दल धन्यवाद.",
        ),
        "neutral": (
            "याबद्दल थोडी अधिक माहिती मिळेल का?",
            "दैनंदिन वापरात हे कसे काम करते?",
            "यामध्ये कोणते पर्याय उपलब्ध आहेत?",
            "हे वापरण्याची किंवा सांभाळण्याची पद्धत सांगाल का?",
            "निर्णय घेण्यापूर्वी मला याचे अधिक तपशील पाहायला आवडतील.",
            "याबद्दल सविस्तर मार्गदर्शक उपलब्ध आहे का?",
            "याचे इतर आकार किंवा पर्याय उपलब्ध आहेत का?",
            "वापरण्याच्या किंवा स्वच्छतेच्या सूचना कुठे मिळतील?",
            "याच्या वैशिष्ट्यांबद्दल आणखी माहिती सांगाल का?",
        ),
        "negative": (
            "याची गुणवत्ता अपेक्षेप्रमाणे नाही.",
            "मला वाटले होते तितका याचा उपयोग झाला नाही.",
            "पोस्टमधील माहिती थोडी अस्पष्ट वाटली.",
            "वापर सुरू करताना अडचण आली आणि अनुभव निराशाजनक होता.",
            "माझ्या गरजेसाठी हे योग्य आहे असे वाटत नाही.",
            "मला एक अडचण आली, पण अजून उपयोगी उत्तर मिळालेले नाही.",
            "काही वेळा वापरल्यानंतर हे माझ्या अपेक्षेप्रमाणे वाटले नाही.",
            "वापरण्याच्या सूचना समजून घेणे थोडे कठीण गेले.",
            "खरेदीपूर्वी आवश्यक माहिती शोधणे अवघड वाटले.",
        ),
    },
}

BRAND_FEEDBACK_TEXT = {
    "Northstar Organics": {
        "en": {
            "positive": (
                "The aloe face wash sounds like a nice start to a simple skincare routine.",
                "I like that the moisturizer details focus on everyday use.",
            ),
            "neutral": (
                "Is the aloe face wash suitable for use as part of a morning routine?",
                "Could you share the ingredients and directions for the herbal moisturizer?",
            ),
            "negative": (
                "The moisturizer felt heavier than I expected for daily use.",
                "I found the directions for the face wash unclear.",
            ),
        },
        "hi": {
            "positive": (
                "एलोवेरा फेस वॉश रोज़ की त्वचा देखभाल के लिए अच्छा विकल्प लगता है।",
                "हर्बल मॉइस्चराइज़र के बारे में जानकारी साफ़ और उपयोगी लगी।",
            ),
            "neutral": (
                "एलोवेरा फेस वॉश इस्तेमाल करने का सही तरीका क्या है?",
                "हर्बल मॉइस्चराइज़र की सामग्री और इस्तेमाल के निर्देश कहाँ मिलेंगे?",
            ),
            "negative": (
                "हर्बल मॉइस्चराइज़र मुझे रोज़ के इस्तेमाल के लिए थोड़ा भारी लगा।",
                "फेस वॉश इस्तेमाल करने के निर्देश मुझे स्पष्ट नहीं लगे।",
            ),
        },
        "mr": {
            "positive": (
                "अ‍ॅलोवेरा फेस वॉश रोजच्या त्वचेच्या काळजीसाठी छान वाटतो.",
                "हर्बल मॉइश्चरायझरची माहिती स्पष्ट आणि उपयोगी वाटली.",
            ),
            "neutral": (
                "अ‍ॅलोवेरा फेस वॉश वापरण्याची योग्य पद्धत कोणती आहे?",
                "हर्बल मॉइश्चरायझरचे घटक आणि वापराच्या सूचना कुठे मिळतील?",
            ),
            "negative": (
                "हर्बल मॉइश्चरायझर रोजच्या वापरासाठी मला थोडे जड वाटले.",
                "फेस वॉश वापरण्याच्या सूचना मला स्पष्ट वाटल्या नाहीत.",
            ),
        },
    },
    "UrbanNest Living": {
        "en": {
            "positive": (
                "The space-saving shelves look useful for making a small room feel organized.",
                "I like how the modular furniture can work with different room layouts.",
            ),
            "neutral": (
                "What are the dimensions of the space-saving shelves?",
                "Can the smart lighting be adjusted for different rooms?",
            ),
            "negative": (
                "The shelves were harder to assemble than I expected.",
                "The modular pieces did not fit my room layout as well as I hoped.",
            ),
        },
        "hi": {
            "positive": (
                "कम जगह वाली शेल्फ़ छोटे कमरे को व्यवस्थित रखने के लिए उपयोगी लगती है।",
                "मॉड्यूलर फर्नीचर को अलग-अलग कमरों में इस्तेमाल किया जा सकता है, यह अच्छा लगा।",
            ),
            "neutral": (
                "कम जगह वाली शेल्फ़ की लंबाई और चौड़ाई कितनी है?",
                "क्या स्मार्ट लाइटिंग की रोशनी अलग-अलग कमरों के अनुसार बदली जा सकती है?",
            ),
            "negative": (
                "शेल्फ़ जोड़ना मेरी उम्मीद से ज़्यादा मुश्किल था।",
                "मॉड्यूलर फर्नीचर मेरे कमरे की बनावट में ठीक से फिट नहीं हुआ।",
            ),
        },
        "mr": {
            "positive": (
                "कमी जागेतील शेल्फ लहान खोली नीटनेटकी ठेवण्यासाठी उपयोगी वाटते.",
                "मॉड्युलर फर्निचर वेगवेगळ्या खोलींच्या मांडणीत वापरता येते, हे छान आहे.",
            ),
            "neutral": (
                "कमी जागेतील शेल्फची लांबी आणि रुंदी किती आहे?",
                "स्मार्ट लाइटिंगचा प्रकाश वेगवेगळ्या खोल्यांसाठी बदलता येतो का?",
            ),
            "negative": (
                "शेल्फ जोडणे मला अपेक्षेपेक्षा कठीण गेले.",
                "मॉड्युलर फर्निचर माझ्या खोलीच्या मांडणीत नीट बसले नाही.",
            ),
        },
    },
}

SENTIMENT_WEIGHTS = ("positive", "neutral", "negative")
SENTIMENT_WEIGHT_VALUES = (0.50, 0.30, 0.20)
SENTIMENT_SCORE_RANGES = {
    "positive": (0.78, 0.98),
    "neutral": (0.55, 0.75),
    "negative": (0.78, 0.98),
}


def make_post_content(
    brand_name: str, platform: str, post_index: int, rng: random.Random
) -> str:
    """Build a varied post in the assigned platform's voice and brand context."""
    profile = BRAND_PROFILES.get(brand_name, GENERIC_BRAND_PROFILE)
    template = POST_TEMPLATES[platform][post_index % len(POST_TEMPLATES[platform])]
    product = profile["products"][rng.randrange(len(profile["products"]))]
    topic = profile["topics"][rng.randrange(len(profile["topics"]))]
    tag = (
        "NorthstarOrganics"
        if brand_name == "Northstar Organics"
        else (
            "UrbanNestLiving" if brand_name == "UrbanNest Living" else "EverydayLiving"
        )
    )
    content = template.format(brand=brand_name, product=product, topic=topic, tag=tag)
    if brand_name not in content:
        content = f"{brand_name}: {content}"
    return content


def stable_id(kind: str, key: str) -> str:
    """Return a repeatable UUID so rerunning the seed does not create duplicates."""
    return str(uuid5(NAMESPACE_URL, f"{SEED_NAMESPACE}:{kind}:{key}"))


def generate_demo_data(owner_id: str, brand_names: tuple[str, str]) -> dict:
    """Generate two demo workspaces, three platforms, 200 posts and 2,000 comments."""
    rng = random.Random(20261204)
    post_rng = random.Random(20261205)
    language_rng = random.Random(20261206)
    sentiment_rng = random.Random(20261207)
    comment_rng = random.Random(20261208)
    score_rng = random.Random(20261209)
    now = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)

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
        workspace_id = stable_id("workspace", f"{owner_id}:brand-{brand_index}")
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
                    "content": make_post_content(
                        brand_name, platform, post_index, post_rng
                    ),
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
                language = language_rng.choices(
                    ("en", "hi", "mr"), weights=(0.60, 0.20, 0.20), k=1
                )[0]
                sentiment = sentiment_rng.choices(
                    SENTIMENT_WEIGHTS, weights=SENTIMENT_WEIGHT_VALUES, k=1
                )[0]
                brand_comments = (
                    BRAND_FEEDBACK_TEXT.get(brand_name, {})
                    .get(language, {})
                    .get(sentiment, ())
                )
                content = comment_rng.choice(
                    FEEDBACK_TEXT[language][sentiment] + brand_comments
                )
                score_min, score_max = SENTIMENT_SCORE_RANGES[sentiment]
                # Demo scores express confidence in the assigned label, not polarity.
                sentiment_score = round(score_rng.uniform(score_min, score_max), 2)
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
                        "sentiment_score": sentiment_score,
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
