from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.v1.supabase import router as supabase_router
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
