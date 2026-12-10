from __future__ import annotations

from redis import Redis
from rq import Queue

from aethel_shared.settings import get_settings


def get_redis_connection() -> Redis:
    settings = get_settings()
    return Redis.from_url(settings.redis_url)


def get_analysis_queue() -> Queue:
    settings = get_settings()
    return Queue(
        settings.analysis_queue_name,
        connection=get_redis_connection(),
        default_timeout=settings.analysis_job_timeout_seconds,
    )


def get_highlight_queue() -> Queue:
    settings = get_settings()
    return Queue(
        settings.highlight_queue_name,
        connection=get_redis_connection(),
        default_timeout=settings.highlight_job_timeout_seconds,
    )


def get_planning_queue() -> Queue:
    settings = get_settings()
    return Queue(
        settings.planning_queue_name,
        connection=get_redis_connection(),
        default_timeout=settings.planning_job_timeout_seconds,
    )


def get_render_queue() -> Queue:
    settings = get_settings()
    return Queue(
        settings.render_queue_name,
        connection=get_redis_connection(),
        default_timeout=settings.render_job_timeout_seconds,
    )


def get_quality_queue() -> Queue:
    settings = get_settings()
    return Queue(
        settings.quality_queue_name,
        connection=get_redis_connection(),
        default_timeout=settings.quality_job_timeout_seconds,
    )


def get_metadata_queue() -> Queue:
    settings = get_settings()
    return Queue(
        settings.metadata_queue_name,
        connection=get_redis_connection(),
        default_timeout=settings.metadata_job_timeout_seconds,
    )


def get_youtube_queue() -> Queue:
    settings = get_settings()
    return Queue(
        settings.youtube_queue_name,
        connection=get_redis_connection(),
        default_timeout=settings.youtube_job_timeout_seconds,
    )
