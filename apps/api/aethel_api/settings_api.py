from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from aethel_shared.app_settings import (
    get_all_settings,
    get_setting_by_key,
    seed_default_settings,
    test_configured_paths,
    update_setting_by_key,
)
from aethel_shared.database import get_db
from aethel_shared.models import AppSetting


router = APIRouter(prefix="/settings", tags=["settings"])


class AppSettingResponse(BaseModel):
    id: int
    key: str
    value: str
    value_type: str
    is_secret: bool
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class SettingUpdateRequest(BaseModel):
    value: str | int | float | bool
    value_type: str | None = None
    is_secret: bool | None = None


class SeedResponse(BaseModel):
    seeded_count: int
    settings: list[AppSettingResponse]


class PathCheckResponse(BaseModel):
    ok: bool
    results: dict[str, dict[str, Any]]


@router.get("", response_model=list[AppSettingResponse])
def list_settings(db: Session = Depends(get_db)) -> list[AppSetting]:
    seed_default_settings(db)
    return get_all_settings(db)


@router.get("/{key}", response_model=AppSettingResponse)
def get_setting(key: str, db: Session = Depends(get_db)) -> AppSetting:
    setting = get_setting_by_key(db, key)
    if setting is None:
        raise HTTPException(status_code=404, detail=f"Setting not found: {key}")
    return setting


@router.put("/{key}", response_model=AppSettingResponse)
def update_setting(key: str, request: SettingUpdateRequest, db: Session = Depends(get_db)) -> AppSetting:
    return update_setting_by_key(
        db,
        key,
        request.value,
        value_type=request.value_type,
        is_secret=request.is_secret,
    )


@router.post("/seed", response_model=SeedResponse)
def seed_settings(db: Session = Depends(get_db)) -> SeedResponse:
    seeded = seed_default_settings(db)
    return SeedResponse(seeded_count=len(seeded), settings=get_all_settings(db))


@router.post("/test-paths", response_model=PathCheckResponse)
def test_paths(db: Session = Depends(get_db)) -> PathCheckResponse:
    seed_default_settings(db)
    results = test_configured_paths(db)
    return PathCheckResponse(
        ok=all(result.get("ok") is True for result in results.values()),
        results=results,
    )
