from __future__ import annotations

from datetime import timedelta
import logging
import time

from redis import Redis
from rq import Queue
from rq.registry import ScheduledJobRegistry, StartedJobRegistry
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from aethel_shared.app_settings import get_setting_by_key
from aethel_shared.database import SessionLocal
from aethel_shared.enums import OutputType, PublicationStatus, RenderOutputStatus
from aethel_shared.models import RenderOutput
from aethel_shared.queue import get_redis_connection, get_youtube_queue
from aethel_shared.settings import Settings, get_settings

logger = logging.getLogger(__name__)

PIPELINE_ACTIVE_KEY = "aethel:youtube:pipeline_active"
LIMIT_UNTIL_KEY = "aethel:youtube:limit_until"
LAST_SHORT_UPLOAD_KEY = "aethel:youtube:last_short_upload_at"
LAST_LONG_UPLOAD_KEY = "aethel:youtube:last_long_upload_at"

_UPLOAD_LIMIT_MARKERS = (
    "uploadLimitExceeded",
    "exceeded the number of videos they may upload",
    "Limite diário de uploads do YouTube",
)


UPLOAD_JOB_PATH = "aethel_workers.youtube_upload.upload_to_youtube"


def schedule_youtube_uploads(db: Session | None = None) -> int:
    """
    Schedule at most one YouTube upload job respecting rate limits.
    Returns 1 when a job was scheduled, 0 otherwise.
    """
    settings = get_settings()
    redis = get_redis_connection()
    own_session = db is None

    if own_session:
        db = SessionLocal()

    try:
        assert db is not None
        if not _is_youtube_enabled(db, settings):
            return 0

        intervals = _effective_upload_intervals(db, settings)
        if _is_limit_backoff_active(redis, intervals["limit_retry_seconds"]):
            return 0

        queue = get_youtube_queue()
        if _youtube_pipeline_busy(queue, redis):
            return 0

        _recover_upload_limit_failures(db)

        pending_count = _count_ready_for_upload(db)
        if pending_count == 0:
            return 0

        next_row = _next_ready_for_upload(db)
        if next_row is None:
            return 0

        delay_seconds = _seconds_until_next_allowed(
            redis=redis,
            intervals=intervals,
        )

        if delay_seconds > 0:
            queue.enqueue_in(
                timedelta(seconds=delay_seconds),
                UPLOAD_JOB_PATH,
                next_row.id,
            )
        else:
            queue.enqueue(UPLOAD_JOB_PATH, next_row.id)
        next_row.publication_status = PublicationStatus.READY_FOR_REVIEW
        db.commit()

        ttl = int(delay_seconds) + settings.youtube_job_timeout_seconds + 300
        redis.set(PIPELINE_ACTIVE_KEY, str(next_row.id), ex=max(ttl, 600))

        logger.info(
            "Scheduled YouTube upload render_output_id=%s type=%s in %ss "
            "(pending=%s success_cooldown=%ss attempt_interval=%ss)",
            next_row.id,
            next_row.output_type.value,
            delay_seconds,
            pending_count,
            intervals["success_cooldown_seconds"],
            intervals["attempt_interval_seconds"],
        )
        return 1
    finally:
        if own_session and db is not None:
            db.close()


def mark_youtube_upload_finished(
    *,
    output_type: OutputType,
    redis: Redis | None = None,
) -> None:
    client = redis or get_redis_connection()
    now = str(time.time())
    if output_type == OutputType.SHORT:
        client.set(LAST_SHORT_UPLOAD_KEY, now)
    else:
        client.set(LAST_LONG_UPLOAD_KEY, now)
    client.delete(PIPELINE_ACTIVE_KEY)


def mark_youtube_upload_limit_hit(
    settings: Settings | None = None,
    redis: Redis | None = None,
    db: Session | None = None,
) -> None:
    client = redis or get_redis_connection()
    cfg = settings or get_settings()
    own_session = db is None
    if own_session:
        db = SessionLocal()
    try:
        assert db is not None
        retry_seconds = _effective_upload_intervals(db, cfg)["attempt_interval_seconds"]
    finally:
        if own_session and db is not None:
            db.close()

    until = time.time() + retry_seconds
    client.set(LIMIT_UNTIL_KEY, str(until), ex=retry_seconds + 3600)
    client.delete(PIPELINE_ACTIVE_KEY)
    logger.warning(
        "YouTube upload limit hit — backing off until %s (retry in %ss)",
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(until)),
        retry_seconds,
    )


def clear_youtube_upload_pipeline_lock(redis: Redis | None = None) -> None:
    (redis or get_redis_connection()).delete(PIPELINE_ACTIVE_KEY)


def pending_upload_count(db: Session) -> int:
    _recover_upload_limit_failures(db)
    return _count_ready_for_upload(db)


def youtube_upload_queue_status(db: Session) -> dict[str, object]:
    settings = get_settings()
    intervals = _effective_upload_intervals(db, settings)
    redis = get_redis_connection()
    queue = get_youtube_queue()
    connection = queue.connection

    pending = _count_ready_for_upload(db)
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

    limit_remaining = 0
    raw_limit = redis.get(LIMIT_UNTIL_KEY)
    if raw_limit is not None:
        try:
            until = float(raw_limit)
            limit_remaining = max(0, int(until - time.time()))
        except (TypeError, ValueError):
            pass

    active_raw = redis.get(PIPELINE_ACTIVE_KEY)
    active_id: int | None = None
    if active_raw is not None:
        try:
            active_id = int(active_raw)
        except (TypeError, ValueError):
            pass

    next_output = _next_ready_for_upload(db)
    seconds_until_next = 0.0
    next_render_output_id: int | None = None
    if next_output is not None and limit_remaining == 0:
        next_render_output_id = next_output.id
        seconds_until_next = _seconds_until_next_allowed(
            redis=redis,
            intervals=intervals,
        )

    scheduled_at: float | None = None
    raw_scheduled = redis.zrange("rq:scheduled:youtube", 0, 0, withscores=True)
    if raw_scheduled:
        _, score = raw_scheduled[0]
        try:
            scheduled_at = float(score)
        except (TypeError, ValueError):
            pass

    return {
        "pending_count": pending,
        "uploaded_count": uploaded,
        "queue_waiting": queue.count,
        "queue_scheduled": ScheduledJobRegistry(queue.name, connection=connection).count,
        "queue_running": StartedJobRegistry(queue.name, connection=connection).count,
        "active_render_output_id": active_id,
        "limit_backoff_seconds": limit_remaining,
        "catchup_mode": pending >= intervals["catchup_threshold"],
        "catchup_threshold": intervals["catchup_threshold"],
        "catchup_interval_seconds": intervals["attempt_interval_seconds"],
        "interval_short_seconds": intervals["success_cooldown_seconds"],
        "interval_long_seconds": intervals["success_cooldown_seconds"],
        "success_cooldown_seconds": intervals["success_cooldown_seconds"],
        "attempt_interval_seconds": intervals["attempt_interval_seconds"],
        "limit_retry_seconds": intervals["attempt_interval_seconds"],
        "next_render_output_id": next_render_output_id,
        "seconds_until_next_upload": int(seconds_until_next),
        "next_upload_at": (
            time.strftime(
                "%Y-%m-%d %H:%M:%S",
                time.localtime(time.time() + seconds_until_next),
            )
            if next_render_output_id is not None and limit_remaining == 0
            else None
        ),
        "scheduled_job_at": (
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(scheduled_at))
            if scheduled_at is not None
            else None
        ),
        "scheduled_job_overdue_seconds": (
            max(0, int(time.time() - scheduled_at)) if scheduled_at is not None else 0
        ),
    }


def list_youtube_upload_activity(
    db: Session,
    *,
    limit: int = 50,
) -> tuple[list[RenderOutput], list[dict[str, object]]]:
    from sqlalchemy import and_, or_

    upload_related = or_(
        RenderOutput.status == RenderOutputStatus.READY_FOR_UPLOAD,
        RenderOutput.status == RenderOutputStatus.UPLOADED_YOUTUBE_PRIVATE,
        RenderOutput.youtube_video_id.isnot(None),
        and_(
            RenderOutput.status == RenderOutputStatus.FAILED,
            or_(
                RenderOutput.error_message.ilike("%youtube%"),
                RenderOutput.error_message.ilike("%upload%"),
                RenderOutput.error_message.ilike("%Limite%"),
            ),
        ),
    )

    rows = list(
        db.execute(
            select(RenderOutput)
            .where(upload_related)
            .order_by(RenderOutput.updated_at.desc())
            .limit(limit)
        ).scalars()
    )

    logs: list[dict[str, object]] = []
    for row in rows:
        title = row.title or f"Output #{row.id}"
        if row.status == RenderOutputStatus.UPLOADED_YOUTUBE_PRIVATE:
            level = "success"
            message = f"Enviado: {title}"
            if row.youtube_url:
                message += f" → {row.youtube_url}"
        elif row.status == RenderOutputStatus.READY_FOR_UPLOAD:
            level = "warning" if row.error_message else "info"
            message = f"Na fila: {title}"
            if row.error_message:
                message += f" — {row.error_message}"
        elif row.status == RenderOutputStatus.FAILED:
            level = "error"
            message = f"Falhou: {title}"
            if row.error_message:
                message += f" — {row.error_message[:500]}"
        else:
            level = "info"
            message = f"{row.status.value}: {title}"

        logs.append(
            {
                "at": row.updated_at.isoformat(),
                "level": level,
                "render_output_id": row.id,
                "output_type": row.output_type.value,
                "status": row.status.value,
                "message": message,
            }
        )

    return rows, logs


def _is_youtube_enabled(db: Session, settings: Settings) -> bool:
    row = get_setting_by_key(db, "AETHEL_YOUTUBE_ENABLED")
    if row is not None:
        return row.value.strip().lower() in ("true", "1", "yes")
    return settings.youtube_upload_enabled


def _int_setting(db: Session, key: str, fallback: int) -> int:
    row = get_setting_by_key(db, key)
    if row is None:
        return fallback
    try:
        return int(row.value.strip())
    except (TypeError, ValueError):
        return fallback


def _effective_upload_intervals(db: Session, settings: Settings) -> dict[str, int]:
    legacy_success = _int_setting(
        db,
        "AETHEL_YOUTUBE_UPLOAD_INTERVAL_SHORT_SECONDS",
        settings.youtube_upload_success_cooldown_seconds,
    )
    success_cooldown = _int_setting(
        db,
        "AETHEL_YOUTUBE_UPLOAD_SUCCESS_COOLDOWN_SECONDS",
        legacy_success,
    )
    legacy_attempt = _int_setting(
        db,
        "AETHEL_YOUTUBE_UPLOAD_LIMIT_RETRY_SECONDS",
        settings.youtube_upload_attempt_interval_seconds,
    )
    attempt_interval = _int_setting(
        db,
        "AETHEL_YOUTUBE_UPLOAD_ATTEMPT_INTERVAL_SECONDS",
        legacy_attempt,
    )
    return {
        "success_cooldown_seconds": success_cooldown,
        "attempt_interval_seconds": attempt_interval,
        "catchup_threshold": _int_setting(
            db,
            "AETHEL_YOUTUBE_UPLOAD_CATCHUP_THRESHOLD",
            settings.youtube_upload_catchup_threshold,
        ),
        # Legacy aliases for dashboard/API consumers
        "catchup_interval_seconds": attempt_interval,
        "interval_short_seconds": success_cooldown,
        "interval_long_seconds": _int_setting(
            db,
            "AETHEL_YOUTUBE_UPLOAD_INTERVAL_LONG_SECONDS",
            success_cooldown,
        ),
        "limit_retry_seconds": attempt_interval,
    }


def _is_limit_backoff_active(redis: Redis, limit_retry_seconds: int) -> bool:
    raw = redis.get(LIMIT_UNTIL_KEY)
    if raw is None:
        return False
    try:
        until = float(raw)
    except (TypeError, ValueError):
        redis.delete(LIMIT_UNTIL_KEY)
        return False
    if until <= time.time():
        redis.delete(LIMIT_UNTIL_KEY)
        return False
    remaining = int(until - time.time())
    logger.info("YouTube upload limit backoff active — retry in %ss", remaining)
    return True


def _youtube_pipeline_busy(queue: Queue, redis: Redis) -> bool:
    connection = queue.connection
    if queue.count > 0:
        return True
    if StartedJobRegistry(queue.name, connection=connection).count > 0:
        return True
    if ScheduledJobRegistry(queue.name, connection=connection).count > 0:
        return True
    if redis.get(PIPELINE_ACTIVE_KEY):
        logger.warning(
            "Clearing stale YouTube pipeline lock — no jobs waiting, scheduled, or running"
        )
        redis.delete(PIPELINE_ACTIVE_KEY)
    return False


def _recover_upload_limit_failures(db: Session) -> int:
    rows = db.execute(
        select(RenderOutput).where(
            RenderOutput.status == RenderOutputStatus.FAILED,
        )
    ).scalars()
    recovered = 0
    for row in rows:
        message = row.error_message or ""
        if not any(marker in message for marker in _UPLOAD_LIMIT_MARKERS):
            continue
        row.status = RenderOutputStatus.READY_FOR_UPLOAD
        row.publication_status = PublicationStatus.READY_FOR_REVIEW
        row.error_message = (
            "Aguardando reenvio automático (limite YouTube anterior)."
        )
        recovered += 1
    if recovered:
        db.commit()
        logger.info("Recovered %s render output(s) for YouTube re-upload", recovered)
    return recovered


def _count_ready_for_upload(db: Session) -> int:
    return (
        db.execute(
            select(func.count())
            .select_from(RenderOutput)
            .where(RenderOutput.status == RenderOutputStatus.READY_FOR_UPLOAD)
        ).scalar_one()
        or 0
    )


def _next_ready_for_upload(db: Session) -> RenderOutput | None:
    return db.execute(
        select(RenderOutput)
        .where(RenderOutput.status == RenderOutputStatus.READY_FOR_UPLOAD)
        .order_by(RenderOutput.id.asc())
        .limit(1)
    ).scalar_one_or_none()


def _seconds_until_next_allowed(
    *,
    redis: Redis,
    intervals: dict[str, int],
) -> float:
    """
    After a successful upload, wait success_cooldown before the next attempt.
    Backlog size does not shorten this delay (prevents burst uploads).
    """
    last_success = max(
        float(redis.get(LAST_SHORT_UPLOAD_KEY) or 0),
        float(redis.get(LAST_LONG_UPLOAD_KEY) or 0),
    )
    elapsed = time.time() - last_success
    return max(0.0, float(intervals["success_cooldown_seconds"]) - elapsed)
