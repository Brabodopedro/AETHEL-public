from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import text

from aethel_api.admin_api import router as admin_router
from aethel_api.database import engine
from aethel_api.outputs_api import router as outputs_router
from aethel_api.pipeline_api import router as pipeline_router
from aethel_api.redis import get_redis_client
from aethel_api.settings_api import router as settings_router
from aethel_api.videos_api import router as videos_router
from aethel_api.youtube_api import router as youtube_router
from aethel_shared.app_settings import seed_default_settings
from aethel_shared.database import SessionLocal
from aethel_shared.settings import get_settings


class HealthResponse(BaseModel):
    status: str
    checks: dict[str, str]


settings = get_settings()
app = FastAPI(title=settings.app_name)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(settings_router)
app.include_router(outputs_router)
app.include_router(videos_router)
app.include_router(admin_router)
app.include_router(youtube_router)
app.include_router(pipeline_router)


@app.on_event("startup")
def seed_operational_settings() -> None:
    with SessionLocal() as db:
        seed_default_settings(db)


@app.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    checks: dict[str, str] = {}
    errors: dict[str, str] = {}

    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        checks["postgres"] = "ok"
    except Exception as exc:
        checks["postgres"] = "error"
        errors["postgres"] = exc.__class__.__name__

    try:
        redis = get_redis_client()
        redis.ping()
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = "error"
        errors["redis"] = exc.__class__.__name__

    if errors:
        raise HTTPException(
            status_code=503,
            detail={"status": "error", "checks": checks, "errors": errors},
        )

    return HealthResponse(status="ok", checks=checks)
