from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from aethel_shared.app_settings import get_setting_by_key
from aethel_shared.database import SessionLocal
from aethel_shared.enums import (
    ArtifactType,
    OutputType,
    RenderOutputStatus,
    VideoStatus,
)
from aethel_shared.models import RenderOutput, Video, VideoArtifact
from aethel_shared.pipeline_control import defer_job_if_paused
from aethel_shared.queue import get_metadata_queue, get_quality_queue
from aethel_shared.settings import get_settings
from aethel_shared.workdir_cleanup import cleanup_after_video_failure
from aethel_workers.ffmpeg import run_ffprobe

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def check_quality(render_output_id: int) -> None:
    logger.info("Starting quality check for render_output_id=%s", render_output_id)

    with SessionLocal() as db:
        if defer_job_if_paused(
            db,
            get_quality_queue(),
            check_quality,
            render_output_id,
        ):
            return

    with SessionLocal() as db:
        render_output_row = db.get(RenderOutput, render_output_id)
        if render_output_row is None:
            logger.error(
                "Quality job received unknown render_output_id=%s", render_output_id
            )
            return

        video = db.get(Video, render_output_row.video_id)
        if video is None:
            logger.error(
                "Quality job received render_output_id=%s with missing video",
                render_output_id,
            )
            return

        render_output_row.status = RenderOutputStatus.QUALITY_CHECKING
        render_output_row.error_message = None
        db.commit()
        logger.info(
            "Render output %s marked as QUALITY_CHECKING for video %s",
            render_output_id,
            video.id,
        )

        try:
            limits = _load_quality_limits(db, video)
            report = _run_validation(render_output_row, video, limits)

            report_path = _write_quality_report(report, video.id, render_output_id)
            _record_quality_artifact(db, video_id=video.id, path=report_path)

            if report["passed"]:
                render_output_row.status = RenderOutputStatus.READY_FOR_METADATA
                render_output_row.error_message = None
                db.commit()

                from aethel_shared.queue import get_metadata_queue  # noqa: PLC0415
                from aethel_workers.metadata import generate_metadata  # noqa: PLC0415

                metadata_queue = get_metadata_queue()
                metadata_queue.enqueue(generate_metadata, render_output_row.id)
                render_output_row.status = RenderOutputStatus.QUEUED_FOR_METADATA
                db.commit()
                logger.info(
                    "Quality check PASSED, queued for metadata render_output_id=%s",
                    render_output_id,
                )
            else:
                error_summary = "; ".join(report["errors"]) or "Quality check failed"
                render_output_row.status = RenderOutputStatus.FAILED
                render_output_row.error_message = error_summary[:4000]
                logger.warning(
                    "Quality check FAILED for render_output_id=%s errors=%s",
                    render_output_id,
                    report["errors"],
                )
                db.commit()

            _update_video_quality_status(db, video.id)
            failed_video = db.get(Video, video.id)
            if failed_video is not None and failed_video.status == VideoStatus.FAILED:
                cleanup_after_video_failure(settings=get_settings(), video_id=video.id)

        except Exception as exc:
            db.rollback()
            render_output_row = db.get(RenderOutput, render_output_id)
            if render_output_row is not None:
                render_output_row.status = RenderOutputStatus.FAILED
                render_output_row.error_message = str(exc)[:4000]
                db.commit()
                _update_video_quality_status(db, render_output_row.video_id)
                failed_video = db.get(Video, render_output_row.video_id)
                if failed_video is not None and failed_video.status == VideoStatus.FAILED:
                    cleanup_after_video_failure(
                        settings=get_settings(),
                        video_id=render_output_row.video_id,
                    )
            logger.exception(
                "Quality check crashed for render_output_id=%s", render_output_id
            )


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _run_validation(
    render_output_row: RenderOutput,
    video: Video,
    limits: dict[str, Any],
) -> dict[str, Any]:
    output_type = render_output_row.output_type
    output_path_str = render_output_row.output_path
    errors: list[str] = []
    warnings: list[str] = []

    checks: dict[str, bool] = {
        "file_exists": False,
        "file_size_gt_zero": False,
        "ffprobe_readable": False,
        "has_video": False,
        "has_audio": False,
        "duration_valid": False,
        "resolution_valid": False,
        "youtube_compatible": False,
    }
    details: dict[str, Any] = {
        "file_size_bytes": None,
        "duration_seconds": None,
        "width": None,
        "height": None,
        "resolution": None,
        "video_codec": None,
        "audio_codec": None,
        "has_audio": False,
        "has_video": False,
    }

    # --- output_path must not be null ---
    if not output_path_str:
        errors.append("output_path is null")
        return _build_report(
            render_output_row, video, checks, details, errors, warnings
        )

    output_path = Path(output_path_str)

    # --- file_exists ---
    if not output_path.exists():
        errors.append(f"File does not exist: {output_path}")
        return _build_report(
            render_output_row, video, checks, details, errors, warnings
        )

    checks["file_exists"] = True

    # --- file_size_gt_zero ---
    file_size = output_path.stat().st_size
    details["file_size_bytes"] = file_size
    if file_size > 0:
        checks["file_size_gt_zero"] = True
    else:
        errors.append("File size is 0 bytes")
        return _build_report(
            render_output_row, video, checks, details, errors, warnings
        )

    # --- ffprobe_readable ---
    try:
        _raw, summary = run_ffprobe(output_path)
        checks["ffprobe_readable"] = True
    except Exception as exc:
        errors.append(f"ffprobe failed: {exc}")
        return _build_report(
            render_output_row, video, checks, details, errors, warnings
        )

    # Populate details from ffprobe
    details["duration_seconds"] = summary.duration_seconds
    details["width"] = summary.width
    details["height"] = summary.height
    details["video_codec"] = summary.video_codec
    details["audio_codec"] = summary.audio_codec
    details["has_audio"] = summary.has_audio
    details["has_video"] = summary.has_video
    if summary.width and summary.height:
        details["resolution"] = f"{summary.width}x{summary.height}"

    # --- has_video ---
    if summary.has_video:
        checks["has_video"] = True
    else:
        errors.append("No video stream found")

    # --- has_audio ---
    if summary.has_audio:
        checks["has_audio"] = True
    else:
        warnings.append("No audio stream found in rendered output")

    # --- duration_valid ---
    duration = summary.duration_seconds
    if duration is None:
        errors.append("Could not determine duration from ffprobe")
    elif duration <= 1.0:
        errors.append(f"Duration too short: {duration:.2f}s (must be > 1s)")
    else:
        # Output-type specific duration checks
        if output_type == OutputType.SHORT:
            min_sec = limits["shorts_min_seconds"]
            max_sec = limits["shorts_max_seconds"]
            if duration > max_sec:
                errors.append(f"SHORT duration {duration:.2f}s exceeds max {max_sec}s")
            elif duration < min_sec - 2:
                errors.append(
                    f"SHORT duration {duration:.2f}s is below minimum {min_sec}s"
                )
            elif duration < min_sec:
                warnings.append(
                    f"SHORT duration {duration:.2f}s is slightly below minimum {min_sec}s"
                )
            else:
                checks["duration_valid"] = True
        elif output_type == OutputType.LONG_SUMMARY:
            min_sec = limits["long_min_seconds"]
            max_sec = limits["long_max_seconds"]
            video_duration = video.duration_seconds
            if duration > max_sec:
                errors.append(
                    f"LONG_SUMMARY duration {duration:.2f}s exceeds max {max_sec}s"
                )
            elif duration < min_sec:
                # Allow shorter long summary if the source video is itself shorter
                if video_duration is not None and video_duration < min_sec:
                    warnings.append(
                        f"LONG_SUMMARY duration {duration:.2f}s is below min {min_sec}s "
                        f"but source video ({video_duration:.2f}s) is also shorter — allowed"
                    )
                    checks["duration_valid"] = True
                else:
                    errors.append(
                        f"LONG_SUMMARY duration {duration:.2f}s is below minimum {min_sec}s"
                    )
            else:
                checks["duration_valid"] = True
        else:
            checks["duration_valid"] = True

    # --- resolution_valid ---
    width = summary.width
    height = summary.height
    if width and height:
        if output_type == OutputType.SHORT:
            # Expect 9:16 vertical: width < height
            if width < height:
                checks["resolution_valid"] = True
            else:
                errors.append(
                    f"SHORT resolution {width}x{height} is not vertical (expected width < height)"
                )
        else:
            # LONG_SUMMARY — any reasonable resolution is valid
            checks["resolution_valid"] = True
    else:
        warnings.append("Could not determine resolution from ffprobe")
        checks["resolution_valid"] = True  # don't fail on missing resolution info

    # --- youtube_compatible ---
    # Codec should be h264/libx264 compatible and container mp4
    codec = (summary.video_codec or "").lower()
    container_fmt = str(output_path.suffix).lower()
    codec_ok = codec in ("h264", "libx264") if codec else True  # unknown → skip
    container_ok = container_fmt == ".mp4"
    if codec_ok and container_ok:
        checks["youtube_compatible"] = True
    else:
        parts = []
        if not codec_ok:
            parts.append(f"video codec '{codec}' is not h264")
        if not container_ok:
            parts.append(f"container '{container_fmt}' is not mp4")
        warnings.append("YouTube compatibility warning: " + "; ".join(parts))
        # Not a hard failure — just a warning
        checks["youtube_compatible"] = False

    return _build_report(render_output_row, video, checks, details, errors, warnings)


def _build_report(
    render_output_row: RenderOutput,
    video: Video,
    checks: dict[str, bool],
    details: dict[str, Any],
    errors: list[str],
    warnings: list[str],
) -> dict[str, Any]:
    passed = (
        len(errors) == 0
        and checks.get("has_video", False)
        and checks.get("file_exists", False)
    )
    return {
        "render_output_id": render_output_row.id,
        "video_id": video.id,
        "output_type": render_output_row.output_type.value,
        "output_path": render_output_row.output_path,
        "passed": passed,
        "checks": checks,
        "details": details,
        "errors": errors,
        "warnings": warnings,
        "created_at": datetime.now(tz=timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_quality_limits(db: Session, video: Video) -> dict[str, Any]:
    settings = get_settings()

    def _int_setting(key: str, fallback: int) -> int:
        row = get_setting_by_key(db, key)
        if row is not None:
            try:
                return int(row.value)
            except (ValueError, TypeError):
                pass
        return fallback

    return {
        "shorts_min_seconds": _int_setting(
            "AETHEL_SHORTS_MIN_SECONDS", settings.shorts_min_seconds
        ),
        "shorts_max_seconds": _int_setting(
            "AETHEL_SHORTS_MAX_SECONDS", settings.shorts_max_seconds
        ),
        "long_min_seconds": _int_setting(
            "AETHEL_LONG_MIN_SECONDS", settings.long_min_seconds
        ),
        "long_max_seconds": _int_setting(
            "AETHEL_LONG_MAX_SECONDS", settings.long_max_seconds
        ),
    }


def _write_quality_report(
    report: dict[str, Any], video_id: int, render_output_id: int
) -> Path:
    settings = get_settings()
    quality_dir = settings.workdir / str(video_id) / "quality"
    quality_dir.mkdir(parents=True, exist_ok=True)
    report_path = quality_dir / f"{render_output_id}_quality_report.json"
    report_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    logger.info(
        "Quality report written for render_output_id=%s path=%s",
        render_output_id,
        report_path,
    )
    return report_path


def _record_quality_artifact(
    db: Session, *, video_id: int, path: Path
) -> VideoArtifact:
    artifact_path = str(path.resolve())
    existing = db.execute(
        select(VideoArtifact).where(
            VideoArtifact.video_id == video_id,
            VideoArtifact.artifact_type == ArtifactType.QUALITY_REPORT_JSON,
            VideoArtifact.path == artifact_path,
        )
    ).scalar_one_or_none()

    if existing is None:
        artifact = VideoArtifact(
            video_id=video_id,
            artifact_type=ArtifactType.QUALITY_REPORT_JSON,
            path=artifact_path,
        )
        db.add(artifact)
    else:
        artifact = existing

    db.commit()
    db.refresh(artifact)
    logger.info(
        "Recorded QUALITY_REPORT_JSON artifact video_id=%s path=%s",
        video_id,
        artifact_path,
    )
    return artifact


def _update_video_quality_status(db: Session, video_id: int) -> None:
    video = db.get(Video, video_id)
    if video is None:
        return

    outputs = list(
        db.execute(
            select(RenderOutput).where(RenderOutput.video_id == video_id)
        ).scalars()
    )
    if not outputs:
        return

    # States that mean quality is still pending for an output
    pending_quality = {
        RenderOutputStatus.PLANNED,
        RenderOutputStatus.QUEUED_FOR_RENDER,
        RenderOutputStatus.RENDERING,
        RenderOutputStatus.RENDERED,
        RenderOutputStatus.QUEUED_FOR_QUALITY,
        RenderOutputStatus.QUALITY_CHECKING,
    }
    if any(output.status in pending_quality for output in outputs):
        # Some outputs are still being quality-checked — do not update video status yet
        return

    # All outputs are past quality stage — count any status that passed quality as "ready"
    passed_quality_statuses = {
        RenderOutputStatus.READY_FOR_METADATA,
        RenderOutputStatus.QUEUED_FOR_METADATA,
        RenderOutputStatus.GENERATING_METADATA,
        RenderOutputStatus.READY_FOR_UPLOAD,
        RenderOutputStatus.UPLOADED_YOUTUBE_PRIVATE,
        RenderOutputStatus.TIKTOK_REQUESTED,
        RenderOutputStatus.TIKTOK_SENT_TO_DRAFT,
    }
    has_ready = any(output.status in passed_quality_statuses for output in outputs)
    if has_ready:
        video.status = VideoStatus.READY_FOR_METADATA
        video.error_message = None
        logger.info("Video %s updated to READY_FOR_METADATA", video_id)
    else:
        video.status = VideoStatus.FAILED
        video.error_message = "All quality checks failed"
        logger.warning(
            "Video %s updated to FAILED (all quality checks failed)", video_id
        )

    db.commit()
