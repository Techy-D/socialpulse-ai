from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.opportunity_routes import router as opportunity_router
from app.api.v1.product_relevance_routes import router as product_relevance_router
from app.api.v1.router import api_router
from app.core.config import settings

app = FastAPI(title="SocialPulse AI API", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins.split(","),
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(api_router, prefix="/api/v1")
app.include_router(product_relevance_router, prefix="/api/v1")
app.include_router(opportunity_router, prefix="/api/v1")
