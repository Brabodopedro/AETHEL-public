from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from googleapiclient.http import MediaFileUpload
from sqlalchemy import select
from sqlalchemy.orm import Session

from aethel_shared.app_settings import get_setting_by_key
from aethel_shared.database import SessionLocal
from aethel_shared.enums import OutputType, PublicationStatus, RenderOutputStatus
from aethel_shared.models import RenderOutput, Video
from aethel_shared.queue import get_youtube_queue
from aethel_shared.settings import Settings, get_settings
from aethel_shared.video_archive import move_source_to_processed
from aethel_shared.youtube_auth import get_youtube_service
from aethel_shared.youtube_scheduler import (
    clear_youtube_upload_pipeline_lock,
    mark_youtube_upload_finished,
    mark_youtube_upload_limit_hit,
    schedule_youtube_uploads,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


def upload_to_youtube(render_output_id: int) -> None:
    logger.info("Starting YouTube upload for render_output_id=%s", render_output_id)
    settings = get_settings()

    try:
        with SessionLocal() as db:
            render_output_row = db.get(RenderOutput, render_output_id)
            if render_output_row is None:
                logger.error(
                    "YouTube upload received unknown render_output_id=%s",
                    render_output_id,
                )
                return

            output_type = render_output_row.output_type

            if render_output_row.status == RenderOutputStatus.UPLOADED_YOUTUBE_PRIVATE:
                logger.info(
                    "Render output %s already uploaded to YouTube; skipping",
                    render_output_id,
                )
                return

            if not _is_youtube_enabled(db, settings):
                logger.info(
                    "YouTube upload disabled; leaving render_output_id=%s as READY_FOR_UPLOAD",
                    render_output_id,
                )
                return

            video = db.get(Video, render_output_row.video_id)
            if video is None:
                logger.error(
                    "YouTube upload received render_output_id=%s with missing video",
                    render_output_id,
                )
                return

            if not render_output_row.output_path:
                render_output_row.status = RenderOutputStatus.FAILED
                render_output_row.error_message = "Missing output_path for YouTube upload"
                db.commit()
                return

            output_path = Path(render_output_row.output_path)
            if not output_path.is_file():
                render_output_row.status = RenderOutputStatus.FAILED
                render_output_row.error_message = f"Output file not found: {output_path}"
                db.commit()
                return

            try:
                privacy_status = _privacy_status(db, settings)
                upload_as_draft = _upload_as_draft(db, settings)
                category_id = _category_id(db, settings)
                title = _build_title(render_output_row)
                description = _build_description(render_output_row)
                tags = list(render_output_row.tags_json or [])

                youtube = get_youtube_service(settings)
                body: dict[str, Any] = {
                    "snippet": {
                        "title": title,
                        "description": description,
                        "tags": tags[:500],
                        "categoryId": str(category_id),
                    },
                    "status": {
                        "privacyStatus": privacy_status,
                        "selfDeclaredMadeForKids": False,
                    },
                }

                logger.info(
                    "YouTube upload render_output_id=%s privacy=%s draft_mode=%s",
                    render_output_id,
                    privacy_status,
                    upload_as_draft,
                )

                media = MediaFileUpload(
                    str(output_path),
                    mimetype="video/mp4",
                    resumable=True,
                    chunksize=8 * 1024 * 1024,
                )
                request = youtube.videos().insert(
                    part="snippet,status",
                    body=body,
                    media_body=media,
                    notifySubscribers=False,
                )
                response = None
                while response is None:
                    status, response = request.next_chunk()
                    if status is not None:
                        logger.info(
                            "YouTube upload progress render_output_id=%s %.1f%%",
                            render_output_id,
                            status.progress() * 100,
                        )

                youtube_video_id = response["id"]
                youtube_url = f"https://www.youtube.com/watch?v={youtube_video_id}"

                if (
                    render_output_row.output_type == OutputType.LONG_SUMMARY
                    and render_output_row.thumbnail_path
                ):
                    thumb_path = Path(render_output_row.thumbnail_path)
                    if thumb_path.is_file():
                        _upload_thumbnail(youtube, youtube_video_id, thumb_path)

                render_output_row.youtube_video_id = youtube_video_id
                render_output_row.youtube_url = youtube_url
                render_output_row.status = RenderOutputStatus.UPLOADED_YOUTUBE_PRIVATE
                render_output_row.publication_status = PublicationStatus.UPLOADED_PRIVATE
                render_output_row.error_message = None
                db.commit()

                logger.info(
                    "YouTube upload complete render_output_id=%s video_id=%s url=%s",
                    render_output_id,
                    youtube_video_id,
                    youtube_url,
                )
                mark_youtube_upload_finished(output_type=render_output_row.output_type)
                _maybe_archive_source_video(db, video, settings)

            except Exception as exc:
                db.rollback()
                render_output_row = db.get(RenderOutput, render_output_id)
                if render_output_row is not None:
                    if _is_upload_limit_exceeded(exc):
                        render_output_row.status = RenderOutputStatus.READY_FOR_UPLOAD
                        render_output_row.publication_status = PublicationStatus.READY_FOR_REVIEW
                        render_output_row.error_message = (
                            "Limite diário de uploads do YouTube atingido — "
                            "reenvio automático agendado."
                        )
                        db.commit()
                        mark_youtube_upload_limit_hit(settings=settings)
                        logger.warning(
                            "YouTube upload limit exceeded for render_output_id=%s",
                            render_output_id,
                        )
                        return
                    render_output_row.status = RenderOutputStatus.FAILED
                    render_output_row.publication_status = PublicationStatus.FAILED
                    render_output_row.error_message = str(exc)[:4000]
                    db.commit()
                logger.exception(
                    "YouTube upload failed for render_output_id=%s", render_output_id
                )
                raise
    finally:
        clear_youtube_upload_pipeline_lock()
        with SessionLocal() as db:
            schedule_youtube_uploads(db)


def _is_upload_limit_exceeded(exc: Exception) -> bool:
    message = str(exc)
    return (
        "uploadLimitExceeded" in message
        or "exceeded the number of videos they may upload" in message
    )


def _upload_thumbnail(youtube, youtube_video_id: str, thumbnail_path: Path) -> None:
    media = MediaFileUpload(str(thumbnail_path), mimetype="image/jpeg")
    youtube.thumbnails().set(
        videoId=youtube_video_id,
        media_body=media,
    ).execute()
    logger.info("Uploaded thumbnail for YouTube video_id=%s", youtube_video_id)


def _build_title(render_output_row: RenderOutput) -> str:
    title = (render_output_row.title or f"AETHEL output {render_output_row.id}").strip()
    if render_output_row.output_type == OutputType.SHORT:
        if "#shorts" not in title.lower():
            title = f"{title} #Shorts"
    return title[:100]


def _build_description(render_output_row: RenderOutput) -> str:
    parts: list[str] = []
    if render_output_row.description:
        parts.append(render_output_row.description.strip())
    hashtags = render_output_row.hashtags_json or []
    if hashtags:
        tag_line = " ".join(
            tag if tag.startswith("#") else f"#{tag}" for tag in hashtags
        )
        parts.append(tag_line)
    description = "\n\n".join(part for part in parts if part)
    return description[:4900]


def _is_youtube_enabled(db: Session, settings: Settings) -> bool:
    row = get_setting_by_key(db, "AETHEL_YOUTUBE_ENABLED")
    if row is not None:
        return row.value.strip().lower() in ("true", "1", "yes")
    return settings.youtube_upload_enabled


def _upload_as_draft(db: Session, settings: Settings) -> bool:
    row = get_setting_by_key(db, "AETHEL_YOUTUBE_UPLOAD_AS_DRAFT")
    if row is not None:
        return row.value.strip().lower() in ("true", "1", "yes")
    return True


def _privacy_status(db: Session, settings: Settings) -> str:
    """
    YouTube API only accepts private | unlisted | public (no literal "draft").
    When draft mode is on, use unlisted: not private, not public on the channel.
    """
    if _upload_as_draft(db, settings):
        return "unlisted"

    row = get_setting_by_key(db, "AETHEL_YOUTUBE_PRIVACY_STATUS")
    if row is not None and row.value.strip():
        value = row.value.strip().lower()
        if value in {"draft", "rascunho"}:
            return "unlisted"
        if value in {"private", "unlisted", "public"}:
            return value
    fallback = settings.youtube_privacy_status.strip().lower()
    if fallback in {"draft", "rascunho"}:
        return "unlisted"
    return fallback if fallback in {"private", "unlisted", "public"} else "unlisted"


def _category_id(db: Session, settings: Settings) -> int:
    row = get_setting_by_key(db, "AETHEL_YOUTUBE_CATEGORY_ID")
    if row is not None:
        try:
            return int(row.value.strip())
        except ValueError:
            pass
    return settings.youtube_category_id


def _maybe_archive_source_video(
    db: Session, video: Video, settings: Settings
) -> None:
    outputs = list(
        db.execute(
            select(RenderOutput).where(RenderOutput.video_id == video.id)
        ).scalars()
    )
    if not outputs:
        return

    youtube_enabled = _is_youtube_enabled(db, settings)
    terminal_ok = {
        RenderOutputStatus.READY_FOR_UPLOAD,
        RenderOutputStatus.UPLOADED_YOUTUBE_PRIVATE,
    }
    if youtube_enabled:
        if not all(
            output.status == RenderOutputStatus.UPLOADED_YOUTUBE_PRIVATE
            for output in outputs
        ):
            return
    elif not all(output.status in terminal_ok for output in outputs):
        return

    source_path = Path(video.original_path)
    if not source_path.exists():
        return

    moved = move_source_to_processed(settings, source_path=source_path)
    if moved is not None:
        video.original_path = str(moved.resolve())
        db.commit()
        logger.info(
            "Archived source video video_id=%s new_path=%s",
            video.id,
            video.original_path,
        )


def enqueue_youtube_upload_if_enabled(db: Session, render_output_id: int) -> None:
    settings = get_settings()
    if not _is_youtube_enabled(db, settings):
        return

    scheduled = schedule_youtube_uploads(db)
    logger.info(
        "YouTube scheduler tick after render_output_id=%s scheduled=%s",
        render_output_id,
        scheduled,
    )
