from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path

from sqlalchemy import select

from aethel_shared.database import SessionLocal
from aethel_shared.enums import ArtifactType, VideoStatus
from aethel_shared.models import Video, VideoArtifact
from aethel_shared.pipeline_control import defer_job_if_paused
from aethel_shared.queue import get_analysis_queue, get_highlight_queue
from aethel_shared.settings import get_settings
from aethel_shared.workdir_cleanup import cleanup_after_video_failure
from aethel_workers.ffmpeg import extract_audio_wav, run_ffprobe
from aethel_workers.highlights import generate_highlights
from aethel_workers.transcription import transcribe_audio

logger = logging.getLogger(__name__)


def analyze_video(video_id: int) -> None:
    logger.info("Starting analysis job for video_id=%s", video_id)
    settings = get_settings()

    with SessionLocal() as db:
        if defer_job_if_paused(
            db,
            get_analysis_queue(),
            analyze_video,
            video_id,
        ):
            return

    workdir = settings.workdir / str(video_id)

    with SessionLocal() as db:
        video = db.get(Video, video_id)
        if video is None:
            logger.error("Analysis job received unknown video_id=%s", video_id)
            return

        try:
            original_path = Path(video.original_path)
            if not original_path.exists():
                raise FileNotFoundError(f"Original video not found: {original_path}")

            video.status = VideoStatus.ANALYZING
            video.error_message = None
            db.commit()
            logger.info("Video %s marked as ANALYZING", video_id)

            workdir.mkdir(parents=True, exist_ok=True)
            logger.info("Using analysis workdir=%s for video_id=%s", workdir, video_id)

            record_artifact(
                db,
                video_id=video.id,
                artifact_type=ArtifactType.ORIGINAL,
                path=original_path,
                metadata_json={"file_size": video.file_size, "file_hash": video.file_hash},
            )

            ffprobe_raw, ffprobe_summary = run_ffprobe(original_path)
            ffprobe_path = workdir / "ffprobe.json"
            write_json(ffprobe_path, ffprobe_raw)
            logger.info("Saved ffprobe JSON for video_id=%s path=%s", video_id, ffprobe_path)

            video.duration_seconds = ffprobe_summary.duration_seconds
            record_artifact(
                db,
                video_id=video.id,
                artifact_type=ArtifactType.FFPROBE_JSON,
                path=ffprobe_path,
                metadata_json=ffprobe_summary.to_dict(),
            )

            audio_path = workdir / "audio.wav"
            audio_exists = False
            if ffprobe_summary.has_audio:
                logger.info("Extracting audio for video_id=%s path=%s", video_id, audio_path)
                extract_audio_wav(original_path, audio_path)
                audio_exists = audio_path.exists()
                record_artifact(
                    db,
                    video_id=video.id,
                    artifact_type=ArtifactType.AUDIO_WAV,
                    path=audio_path,
                    metadata_json={"sample_rate": 16000, "channels": 1},
                )
            else:
                logger.info("Skipping audio extraction for video_id=%s because no audio stream was found", video_id)

            transcript_path: Path | None = None
            transcript_segment_count = 0
            transcription_error: str | None = None
            if audio_exists and settings.transcription_enabled:
                transcript_path = workdir / "transcript.json"
                try:
                    transcript_payload = transcribe_audio(
                        video_id=video.id,
                        audio_path=audio_path,
                        transcript_path=transcript_path,
                        settings=settings,
                    )
                    transcript_segment_count = len(transcript_payload["segments"])
                    record_artifact(
                        db,
                        video_id=video.id,
                        artifact_type=ArtifactType.TRANSCRIPT_JSON,
                        path=transcript_path,
                        metadata_json={
                            "language": transcript_payload["language"],
                            "duration_seconds": transcript_payload["duration_seconds"],
                            "segment_count": transcript_segment_count,
                        },
                    )
                except Exception as exc:
                    transcript_path = None
                    transcription_error = str(exc)
                    logger.exception("Transcription failed for video_id=%s", video_id)
            elif audio_exists:
                logger.info("Skipping transcription for video_id=%s because transcription is disabled", video_id)
            else:
                logger.info("Skipping transcription for video_id=%s because audio.wav is not available", video_id)

            analysis_payload = {
                "video_id": video.id,
                "filename": video.filename,
                "original_path": video.original_path,
                "file_hash": video.file_hash,
                "duration_seconds": ffprobe_summary.duration_seconds,
                "width": ffprobe_summary.width,
                "height": ffprobe_summary.height,
                "fps": ffprobe_summary.fps,
                "has_audio": ffprobe_summary.has_audio,
                "has_video": ffprobe_summary.has_video,
                "transcript_path": str(transcript_path.resolve()) if transcript_path is not None else None,
                "transcript_segment_count": transcript_segment_count,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            if transcription_error is not None:
                analysis_payload["transcription_error"] = transcription_error

            analysis_path = workdir / "analysis.json"
            write_json(analysis_path, analysis_payload)
            record_artifact(
                db,
                video_id=video.id,
                artifact_type=ArtifactType.ANALYSIS_JSON,
                path=analysis_path,
                metadata_json=analysis_payload,
            )

            video.status = VideoStatus.ANALYZED
            video.error_message = None
            db.commit()
            logger.info("Video %s marked as ANALYZED", video_id)

            highlight_queue = get_highlight_queue()
            highlight_job = highlight_queue.enqueue(generate_highlights, video.id)
            video.status = VideoStatus.QUEUED_FOR_HIGHLIGHT
            db.commit()
            logger.info(
                "Queued highlight job_id=%s queue=%s video_id=%s",
                highlight_job.id,
                highlight_queue.name,
                video.id,
            )
        except Exception as exc:
            db.rollback()
            video = db.get(Video, video_id)
            if video is not None:
                video.status = VideoStatus.FAILED
                video.error_message = str(exc)[:4000]
                db.commit()
                cleanup_after_video_failure(settings=settings, video_id=video_id)
            logger.exception("Analysis failed for video_id=%s", video_id)
            raise


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def record_artifact(
    db,
    *,
    video_id: int,
    artifact_type: ArtifactType,
    path: Path,
    metadata_json: dict | None = None,
) -> VideoArtifact:
    artifact_path = str(path.resolve())
    artifact = db.execute(
        select(VideoArtifact).where(
            VideoArtifact.video_id == video_id,
            VideoArtifact.artifact_type == artifact_type,
            VideoArtifact.path == artifact_path,
        )
    ).scalar_one_or_none()

    if artifact is None:
        artifact = VideoArtifact(
            video_id=video_id,
            artifact_type=artifact_type,
            path=artifact_path,
            metadata_json=metadata_json,
        )
        db.add(artifact)
    else:
        artifact.metadata_json = metadata_json

    db.commit()
    db.refresh(artifact)
    logger.info(
        "Recorded artifact video_id=%s artifact_type=%s path=%s",
        video_id,
        artifact_type.value,
        artifact_path,
    )
    return artifact
