from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.opportunity_routes import router as opportunity_router
from app.api.v1.product_relevance_routes import router as product_relevance_router
from app.api.v1.router import api_router
from app.core.config import settings
from app.core.log_redaction import install_log_redaction
from app.core.rate_limit import ApiRateLimitMiddleware

install_log_redaction()

app = FastAPI(title="SocialPulse AI API", version="0.1.0")

app.add_middleware(ApiRateLimitMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        origin.strip()
        for origin in settings.cors_origins.split(",")
        if origin.strip() and origin.strip() != "*"
    ],
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "apikey", "x-client-info"],
)

app.include_router(api_router, prefix="/api/v1")
app.include_router(product_relevance_router, prefix="/api/v1")
app.include_router(opportunity_router, prefix="/api/v1")
