from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from redis import Redis
from rq import Queue
from sqlalchemy.orm import Session

from aethel_api.redis import get_redis_client
from aethel_shared.database import get_db
from aethel_shared.pipeline_control import (
    is_pipeline_running,
    pipeline_stats,
    request_watcher_scan,
    set_pipeline_running,
)

router = APIRouter(prefix="/pipeline", tags=["pipeline"])

_QUEUE_NAMES = [
    "analysis",
    "highlight",
    "planning",
    "render",
    "quality",
    "metadata",
    "youtube",
]


class PipelineStatusResponse(BaseModel):
    running: bool
    queues: dict[str, int]
    active_videos: int
    ready_for_upload: int
    uploaded_youtube: int


class PipelineActionResponse(BaseModel):
    ok: bool
    running: bool
    message: str


def _queue_counts(redis: Redis) -> dict[str, int]:
    counts: dict[str, int] = {}
    for name in _QUEUE_NAMES:
        queue = Queue(name, connection=redis)
        counts[name] = queue.count
    return counts


@router.get("/status", response_model=PipelineStatusResponse)
def pipeline_status(db: Session = Depends(get_db)) -> PipelineStatusResponse:
    redis = get_redis_client()
    stats = pipeline_stats(db)
    return PipelineStatusResponse(
        running=is_pipeline_running(db),
        queues=_queue_counts(redis),
        active_videos=stats["active_videos"],
        ready_for_upload=stats["ready_for_upload"],
        uploaded_youtube=stats["uploaded_youtube"],
    )


@router.post("/start", response_model=PipelineActionResponse)
def pipeline_start(db: Session = Depends(get_db)) -> PipelineActionResponse:
    set_pipeline_running(db, True)
    request_watcher_scan(get_redis_client())
    return PipelineActionResponse(
        ok=True,
        running=True,
        message=(
            "Automação iniciada. Escaneando a pasta input agora "
            "(novos vídeos entram na fila em alguns segundos)."
        ),
    )


@router.post("/scan-input", response_model=PipelineActionResponse)
def pipeline_scan_input(db: Session = Depends(get_db)) -> PipelineActionResponse:
    if not is_pipeline_running(db):
        return PipelineActionResponse(
            ok=False,
            running=False,
            message="Automação pausada. Clique em Iniciar automação antes de escanear.",
        )
    request_watcher_scan(get_redis_client())
    return PipelineActionResponse(
        ok=True,
        running=True,
        message="Scan da pasta input solicitado. Novos vídeos entram na fila em instantes.",
    )


@router.post("/pause", response_model=PipelineActionResponse)
def pipeline_pause(db: Session = Depends(get_db)) -> PipelineActionResponse:
    set_pipeline_running(db, False)
    return PipelineActionResponse(
        ok=True,
        running=False,
        message=(
            "Automação pausada. Nenhum vídeo novo será processado; "
            "jobs já enfileirados podem terminar a etapa atual e aguardar."
        ),
    )
