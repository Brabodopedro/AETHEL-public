from __future__ import annotations

import argparse
import logging
import time
from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from aethel_shared.database import SessionLocal
from aethel_shared.enums import VideoStatus
from aethel_shared.hashing import sha256_file
from aethel_shared.models import Video
from aethel_shared.pipeline_control import (
    active_video_count,
    consume_watcher_scan_request,
    is_pipeline_running,
)
from aethel_shared.youtube_scheduler import schedule_youtube_uploads
from aethel_shared.queue import get_analysis_queue, get_redis_connection
from aethel_shared.settings import Settings, get_settings
from aethel_workers.jobs import analyze_video


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


def wait_until_size_is_stable(path: Path, settings: Settings) -> int | None:
    stable_reads = 0
    previous_size: int | None = None

    while stable_reads < settings.file_stable_checks:
        try:
            current_size = path.stat().st_size
        except FileNotFoundError:
            logger.warning("File disappeared before processing: %s", path)
            return None

        if current_size == previous_size:
            stable_reads += 1
        else:
            stable_reads = 1
            previous_size = current_size

        if stable_reads >= settings.file_stable_checks:
            return current_size

        time.sleep(settings.file_stable_interval_seconds)

    return previous_size


def find_duplicate(
    db: Session,
    *,
    filename: str,
    original_path: str,
    file_hash: str,
    settings: Settings,
) -> Video | None:
    filters = []

    if settings.dedup_by_filename:
        filters.append(Video.filename == filename)
    if settings.dedup_by_path:
        filters.append(Video.original_path == original_path)
    if settings.dedup_by_hash:
        filters.append(Video.file_hash == file_hash)

    if not filters:
        return None

    return db.execute(select(Video).where(or_(*filters)).limit(1)).scalar_one_or_none()


def find_duplicate_before_hash(
    db: Session,
    *,
    filename: str,
    original_path: str,
    settings: Settings,
) -> Video | None:
    filters = []

    if settings.dedup_by_filename:
        filters.append(Video.filename == filename)
    if settings.dedup_by_path:
        filters.append(Video.original_path == original_path)

    if not filters:
        return None

    return db.execute(select(Video).where(or_(*filters)).limit(1)).scalar_one_or_none()


def duplicate_reasons(
    video: Video,
    *,
    filename: str,
    original_path: str,
    file_hash: str | None,
    settings: Settings,
) -> list[str]:
    reasons = []

    if settings.dedup_by_filename and video.filename == filename:
        reasons.append("filename")
    if settings.dedup_by_path and video.original_path == original_path:
        reasons.append("path")
    if file_hash is not None and settings.dedup_by_hash and video.file_hash == file_hash:
        reasons.append("hash")

    return reasons


def register_and_enqueue(path: Path, settings: Settings) -> int | None:
    filename = path.name
    original_path = str(path.resolve())

    with SessionLocal() as db:
        duplicate = find_duplicate_before_hash(
            db,
            filename=filename,
            original_path=original_path,
            settings=settings,
        )
        if duplicate is not None:
            reasons = ", ".join(
                duplicate_reasons(
                    duplicate,
                    filename=filename,
                    original_path=original_path,
                    file_hash=None,
                    settings=settings,
                )
            )
            logger.info(
                "Skipping duplicate file=%s existing_video_id=%s reasons=%s",
                path,
                duplicate.id,
                reasons or "configured duplicate rule",
            )
            return None

    logger.info("Checking file stability for %s", path)
    file_size = wait_until_size_is_stable(path, settings)
    if file_size is None:
        return None

    logger.info("Calculating sha256 for %s", path)
    file_hash = sha256_file(path)

    with SessionLocal() as db:
        duplicate = find_duplicate(
            db,
            filename=filename,
            original_path=original_path,
            file_hash=file_hash,
            settings=settings,
        )
        if duplicate is not None:
            reasons = ", ".join(
                duplicate_reasons(
                    duplicate,
                    filename=filename,
                    original_path=original_path,
                    file_hash=file_hash,
                    settings=settings,
                )
            )
            logger.info(
                "Skipping duplicate file=%s existing_video_id=%s reasons=%s",
                path,
                duplicate.id,
                reasons or "configured duplicate rule",
            )
            return None

        video = Video(
            filename=filename,
            original_path=original_path,
            file_hash=file_hash,
            file_size=file_size,
            status=VideoStatus.DISCOVERED,
        )
        db.add(video)
        db.commit()
        db.refresh(video)
        logger.info("Registered video_id=%s filename=%s", video.id, filename)

        try:
            queue = get_analysis_queue()
            job = queue.enqueue(analyze_video, video.id)
        except Exception as exc:
            video.status = VideoStatus.FAILED
            video.error_message = f"Failed to enqueue analysis job: {exc}"
            db.commit()
            logger.exception("Failed to enqueue analysis job for video_id=%s", video.id)
            return video.id

        video.status = VideoStatus.QUEUED
        db.commit()
        logger.info(
            "Queued analysis job_id=%s queue=%s video_id=%s",
            job.id,
            queue.name,
            video.id,
        )
        return video.id


def scan_once(settings: Settings) -> int:
    input_dir = settings.input_dir
    input_dir.mkdir(parents=True, exist_ok=True)

    accepted_extensions = settings.accepted_extension_set
    logger.info(
        "Scanning input_dir=%s accepted_extensions=%s",
        input_dir,
        ",".join(sorted(accepted_extensions)),
    )

    processed_count = 0
    with SessionLocal() as db:
        active = active_video_count(db)
    max_active = max(1, settings.max_active_videos)

    for path in sorted(input_dir.iterdir()):
        if path.is_dir():
            logger.debug("Ignoring directory: %s", path)
            continue

        if path.suffix.lower() not in accepted_extensions:
            logger.debug("Ignoring unsupported file extension: %s", path)
            continue

        if active >= max_active:
            logger.info(
                "Active video limit reached (%s/%s) — skipping %s until a video finishes",
                active,
                max_active,
                path.name,
            )
            continue

        if register_and_enqueue(path, settings) is not None:
            processed_count += 1
            active += 1

    logger.info("Scan finished processed_new_videos=%s", processed_count)
    return processed_count


def wait_for_next_scan(interval_seconds: float) -> None:
    redis = get_redis_connection()
    elapsed = 0.0
    step = 0.5
    while elapsed < interval_seconds:
        if consume_watcher_scan_request(redis):
            logger.info("Immediate input scan requested — waking watcher early")
            return
        time.sleep(step)
        elapsed += step


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the AETHEL folder watcher")
    parser.add_argument("--once", action="store_true", help="Run one scan and exit")
    args = parser.parse_args()

    settings = get_settings()
    logger.info(
        "Starting watcher input_dir=%s queue=%s dedup(filename=%s,path=%s,hash=%s)",
        settings.input_dir,
        settings.analysis_queue_name,
        settings.dedup_by_filename,
        settings.dedup_by_path,
        settings.dedup_by_hash,
    )

    while True:
        with SessionLocal() as db:
            if is_pipeline_running(db):
                scan_once(settings)
            else:
                logger.info("Pipeline paused — skipping input scan")
            schedule_youtube_uploads(db)
        if args.once:
            return
        wait_for_next_scan(settings.watcher_scan_interval_seconds)


if __name__ == "__main__":
    main()
