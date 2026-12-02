from fastapi import FastAPI

from app.core.config import settings

app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
)


@app.get("/")
def root():
    return {"message": "Welcome to SocialPulse AI"}


@app.get("/api/v1/health")
def health_check():
    return {"status": "ok", "service": "socialpulse-api"}
