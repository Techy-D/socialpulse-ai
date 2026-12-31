from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.v1.alerts import router as alerts_router
from app.api.v1.analytics import (
    diagnosis_router,
)
from app.api.v1.analytics import (
    router as analytics_router,
)
from app.api.v1.audience import router as audience_router
from app.api.v1.audit_logs import router as audit_logs_router
from app.api.v1.dashboard import router as dashboard_router
from app.api.v1.draft_management import router as draft_management_router
from app.api.v1.draft_transitions import router as draft_transitions_router
from app.api.v1.image_analysis import router as image_analysis_router
from app.api.v1.image_generation import router as image_generation_router
from app.api.v1.notifications import router as notifications_router
from app.api.v1.post_metric_history import router as post_metric_history_router
from app.api.v1.publishing_queue import router as publishing_queue_router
from app.api.v1.supabase import router as supabase_router
from app.api.v1.sync_jobs import router as sync_jobs_router
from app.api.v1.youtube_oauth import callback_router as youtube_oauth_callback_router
from app.api.v1.youtube_oauth import router as youtube_oauth_router
from app.core.auth import get_current_user

api_router = APIRouter()


@api_router.get("/health", tags=["system"])
def health():
    return {"status": "ok"}


@api_router.get("/protected", tags=["authentication"])
async def protected(
    current_user: Annotated[dict, Depends(get_current_user)],
):
    return {
        "message": "Authentication successful!",
        "user_id": current_user["id"],
        "email": current_user.get("email"),
    }


api_router.include_router(supabase_router)
api_router.include_router(youtube_oauth_router)
api_router.include_router(youtube_oauth_callback_router)
api_router.include_router(sync_jobs_router)
api_router.include_router(notifications_router)
api_router.include_router(draft_transitions_router)
api_router.include_router(draft_management_router)
api_router.include_router(analytics_router)
api_router.include_router(diagnosis_router)
api_router.include_router(post_metric_history_router)
api_router.include_router(dashboard_router)
api_router.include_router(publishing_queue_router)
api_router.include_router(audience_router)
api_router.include_router(image_analysis_router)
api_router.include_router(alerts_router)
api_router.include_router(audit_logs_router)
api_router.include_router(image_generation_router)
