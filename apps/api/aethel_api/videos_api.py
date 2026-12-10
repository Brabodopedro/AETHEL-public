from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from aethel_shared.database import get_db
from aethel_shared.enums import VideoStatus
from aethel_shared.models import Video
from aethel_shared.settings import get_settings

router = APIRouter(prefix="/videos", tags=["videos"])

_SAFE_FILENAME_RE = re.compile(r"[^\w\-. ]", re.ASCII)
_MAX_FILENAME_LENGTH = 255


def _sanitize_filename(name: str) -> str:
    """Strip directory components and replace unsafe characters."""
    name = Path(name).name
    name = _SAFE_FILENAME_RE.sub("_", name)
    return name[:_MAX_FILENAME_LENGTH]


class VideoResponse(BaseModel):
    id: int
    filename: str
    status: str
    error_message: str | None
    duration_seconds: float | None
    file_size: int
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class VideoListResponse(BaseModel):
    items: list[VideoResponse]
    page: int
    page_size: int
    total: int


class VideoUploadResponse(BaseModel):
    filename: str
    message: str


@router.post("/upload", response_model=VideoUploadResponse, status_code=202)
async def upload_video(
    file: UploadFile = File(...),
) -> VideoUploadResponse:
    """
    Accept a video file and place it in the input queue directory.
    The filesystem watcher will detect it and begin the pipeline automatically.
    Returns 202 Accepted — the video has not been registered yet.
    """
    if not file.filename or not file.filename.strip():
        raise HTTPException(status_code=400, detail="Filename is required")

    settings = get_settings()
    safe_name = _sanitize_filename(file.filename)
    suffix = Path(safe_name).suffix.lower()

    if suffix not in settings.accepted_extension_set:
        raise HTTPException(
            status_code=415,
            detail=(
                f"Unsupported file type: '{suffix}'. "
                f"Accepted: {settings.accepted_extensions}"
            ),
        )

    input_dir = Path(settings.input_dir)
    input_dir.mkdir(parents=True, exist_ok=True)
    dest = input_dir / safe_name

    contents = await file.read()
    dest.write_bytes(contents)

    return VideoUploadResponse(
        filename=safe_name,
        message=(
            "Video saved to input queue. "
            "The watcher will register it shortly — "
            f"poll GET /videos?filename={safe_name} to get the video_id."
        ),
    )


@router.get("", response_model=VideoListResponse)
def list_videos(
    filename: str | None = None,
    status: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
) -> VideoListResponse:
    filters = []
    if filename is not None:
        filters.append(Video.filename == filename)
    if status is not None:
        try:
            filters.append(Video.status == VideoStatus(status))
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail=f"Invalid status: {status}"
            ) from exc

    query = select(Video)
    count_query = select(func.count()).select_from(Video)
    if filters:
        query = query.where(*filters)
        count_query = count_query.where(*filters)

    total = db.execute(count_query).scalar_one()
    items = list(
        db.execute(
            query.order_by(Video.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).scalars()
    )

    return VideoListResponse(
        items=[VideoResponse.model_validate(item) for item in items],
        page=page,
        page_size=page_size,
        total=total,
    )


@router.get("/{video_id}", response_model=VideoResponse)
def get_video(
    video_id: int,
    db: Session = Depends(get_db),
) -> VideoResponse:
    video = db.get(Video, video_id)
    if video is None:
        raise HTTPException(status_code=404, detail="Video not found")
    return VideoResponse.model_validate(video)
