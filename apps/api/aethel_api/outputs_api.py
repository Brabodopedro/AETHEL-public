from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from aethel_shared.database import get_db
from aethel_shared.enums import OutputType, PublicationStatus, RenderOutputStatus
from aethel_shared.models import RenderOutput, Video
from aethel_shared.settings import get_settings

router = APIRouter(prefix="/outputs", tags=["outputs"])


class RenderOutputResponse(BaseModel):
    id: int
    video_id: int
    output_type: str
    status: str
    title: str | None
    description: str | None
    hashtags_json: list | None
    tags_json: list | None
    metadata_source: str | None
    output_path: str | None
    thumbnail_path: str | None
    duration_seconds: float | None
    resolution: str | None
    publication_status: str | None
    youtube_video_id: str | None = None
    youtube_url: str | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class MetadataPatchRequest(BaseModel):
    title: str | None = None
    description: str | None = None
    tags_json: list | None = None
    hashtags_json: list | None = None
    thumbnail_path: str | None = None
    publication_status: str | None = None


class RenderOutputListResponse(BaseModel):
    items: list[RenderOutputResponse]
    page: int
    page_size: int
    total: int


@router.get("", response_model=RenderOutputListResponse)
def list_outputs(
    video_id: int | None = None,
    output_type: str | None = None,
    status: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=12, ge=1, le=100),
    db: Session = Depends(get_db),
) -> RenderOutputListResponse:
    filters = []
    if video_id is not None:
        filters.append(RenderOutput.video_id == video_id)
    if output_type is not None:
        try:
            filters.append(RenderOutput.output_type == OutputType(output_type))
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail=f"Invalid output_type: {output_type}"
            ) from exc
    if status is not None:
        try:
            filters.append(RenderOutput.status == RenderOutputStatus(status))
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail=f"Invalid status: {status}"
            ) from exc

    query = select(RenderOutput)
    count_query = select(func.count()).select_from(RenderOutput)
    if filters:
        query = query.where(*filters)
        count_query = count_query.where(*filters)

    total = db.execute(count_query).scalar_one()
    items = list(
        db.execute(
            query.order_by(RenderOutput.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).scalars()
    )

    return RenderOutputListResponse(
        items=[RenderOutputResponse.model_validate(item) for item in items],
        page=page,
        page_size=page_size,
        total=total,
    )


@router.patch("/{render_output_id}/metadata", response_model=RenderOutputResponse)
def patch_output_metadata(
    render_output_id: int,
    request: MetadataPatchRequest,
    db: Session = Depends(get_db),
) -> RenderOutputResponse:
    row = db.get(RenderOutput, render_output_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Render output not found")

    if request.title is not None:
        row.title = request.title
    if request.description is not None:
        row.description = request.description
    if request.tags_json is not None:
        row.tags_json = request.tags_json
    if request.hashtags_json is not None:
        row.hashtags_json = request.hashtags_json
    if request.thumbnail_path is not None:
        row.thumbnail_path = request.thumbnail_path
    if request.publication_status is not None:
        try:
            row.publication_status = PublicationStatus(request.publication_status)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid publication_status: {request.publication_status}",
            ) from exc

    db.commit()
    db.refresh(row)
    return RenderOutputResponse.model_validate(row)


@router.get("/{render_output_id}/quality-report")
def get_quality_report(
    render_output_id: int,
    db: Session = Depends(get_db),
) -> dict:
    render_output_row = db.get(RenderOutput, render_output_id)
    if render_output_row is None:
        raise HTTPException(status_code=404, detail="Render output not found")

    settings = get_settings()
    report_path = (
        settings.workdir
        / str(render_output_row.video_id)
        / "quality"
        / f"{render_output_id}_quality_report.json"
    )

    if not report_path.exists():
        raise HTTPException(status_code=404, detail="Quality report not found")

    try:
        return json.loads(report_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise HTTPException(
            status_code=500, detail=f"Failed to read quality report: {exc}"
        ) from exc


@router.get("/{render_output_id}/metadata")
def get_metadata(
    render_output_id: int,
    db: Session = Depends(get_db),
) -> dict:
    render_output_row = db.get(RenderOutput, render_output_id)
    if render_output_row is None:
        raise HTTPException(status_code=404, detail="Render output not found")

    settings = get_settings()
    meta_path = (
        settings.workdir
        / str(render_output_row.video_id)
        / "metadata"
        / f"{render_output_id}_metadata.json"
    )

    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Metadata not found")

    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise HTTPException(
            status_code=500, detail=f"Failed to read metadata: {exc}"
        ) from exc
