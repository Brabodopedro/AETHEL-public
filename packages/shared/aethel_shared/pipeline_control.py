from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any, Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from redis import Redis

from aethel_shared.app_settings import get_setting_by_key, update_setting_by_key
from aethel_shared.enums import RenderOutputStatus, VideoStatus
from aethel_shared.models import RenderOutput, Video
from aethel_shared.queue import get_redis_connection

logger = logging.getLogger(__name__)

PIPELINE_SETTING_KEY = "AETHEL_AUTORUN"
WATCHER_SCAN_REQUEST_KEY = "aethel:watcher:scan_requested"
DEFER_SECONDS = 30

TERMINAL_VIDEO_STATUSES = frozenset(
    {
        VideoStatus.RENDERED,
        VideoStatus.READY_FOR_METADATA,
        VideoStatus.FAILED,
        VideoStatus.SKIPPED_DUPLICATE,
    }
)


def is_pipeline_running(db: Session) -> bool:
    row = get_setting_by_key(db, PIPELINE_SETTING_KEY)
    if row is not None:
        return row.value.strip().lower() in ("true", "1", "yes")
    return True


def set_pipeline_running(db: Session, running: bool) -> None:
    update_setting_by_key(
        db,
        PIPELINE_SETTING_KEY,
        running,
        value_type="boolean",
    )
    logger.info("Pipeline automation set to running=%s", running)


def request_watcher_scan(redis: Redis | None = None) -> None:
    client = redis or get_redis_connection()
    client.set(WATCHER_SCAN_REQUEST_KEY, "1", ex=60)
    logger.info("Requested immediate watcher input scan")


def consume_watcher_scan_request(redis: Redis | None = None) -> bool:
    client = redis or get_redis_connection()
    if client.get(WATCHER_SCAN_REQUEST_KEY):
        client.delete(WATCHER_SCAN_REQUEST_KEY)
        return True
    return False


def defer_job_if_paused(
    db: Session,
    queue: Any,
    func: Callable[..., Any],
    *args: Any,
    delay_seconds: int = DEFER_SECONDS,
) -> bool:
    """Re-enqueue the job if pipeline is paused. Returns True when deferred."""
    if is_pipeline_running(db):
        return False
    queue.enqueue(func, *args, delay=timedelta(seconds=delay_seconds))
    logger.info(
        "Pipeline paused — deferred %s(%s) for %ss",
        getattr(func, "__name__", func),
        args,
        delay_seconds,
    )
    return True


def active_video_count(db: Session) -> int:
    return (
        db.execute(
            select(func.count())
            .select_from(Video)
            .where(Video.status.not_in(list(TERMINAL_VIDEO_STATUSES)))
        ).scalar_one()
        or 0
    )


def pipeline_stats(db: Session) -> dict[str, Any]:
    active_videos = active_video_count(db)
    ready_upload = (
        db.execute(
            select(func.count())
            .select_from(RenderOutput)
            .where(RenderOutput.status == RenderOutputStatus.READY_FOR_UPLOAD)
        ).scalar_one()
        or 0
    )
    uploaded = (
        db.execute(
            select(func.count())
            .select_from(RenderOutput)
            .where(
                RenderOutput.status == RenderOutputStatus.UPLOADED_YOUTUBE_PRIVATE
            )
        ).scalar_one()
        or 0
    )
    return {
        "active_videos": active_videos,
        "ready_for_upload": ready_upload,
        "uploaded_youtube": uploaded,
    }
