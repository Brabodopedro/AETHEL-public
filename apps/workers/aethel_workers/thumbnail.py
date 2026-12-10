from __future__ import annotations

import logging
import subprocess
from pathlib import Path

from aethel_shared.database import SessionLocal
from aethel_shared.enums import ArtifactType, OutputType
from aethel_shared.models import RenderOutput, VideoArtifact
from aethel_shared.settings import get_settings

logger = logging.getLogger(__name__)


def generate_thumbnail(render_output_id: int) -> None:
    """
    Generate a JPEG thumbnail for a completed LONG_SUMMARY render output.
    Saves the thumbnail to ``settings.thumbnail_output_dir`` and records
    a ``THUMBNAIL_IMAGE`` artifact.  Safe to call inside the rendering
    transaction (it opens its own session).
    """
    settings = get_settings()

    if not settings.thumbnail_enabled:
        logger.info(
            "Thumbnail generation disabled; skipping render_output_id=%s",
            render_output_id,
        )
        return

    with SessionLocal() as db:
        row = db.get(RenderOutput, render_output_id)
        if row is None:
            logger.error(
                "generate_thumbnail: unknown render_output_id=%s", render_output_id
            )
            return

        if row.output_type != OutputType.LONG_SUMMARY:
            logger.debug(
                "generate_thumbnail: skipping non-LONG_SUMMARY output_type=%s for id=%s",
                row.output_type,
                render_output_id,
            )
            return

        if not row.output_path:
            logger.warning(
                "generate_thumbnail: no output_path for render_output_id=%s",
                render_output_id,
            )
            return

        input_path = Path(row.output_path)
        if not input_path.exists():
            logger.warning(
                "generate_thumbnail: output file not found at %s (render_output_id=%s)",
                input_path,
                render_output_id,
            )
            return

        # Determine thumbnail capture time
        frame_time = _pick_frame_time(row)
        logger.info(
            "Generating thumbnail render_output_id=%s frame_time=%.2f input=%s",
            render_output_id,
            frame_time,
            input_path,
        )

        # Ensure output directory exists
        thumb_dir = settings.thumbnail_output_dir
        thumb_dir.mkdir(parents=True, exist_ok=True)
        thumb_path = thumb_dir / f"{render_output_id}_thumb.jpg"

        w = settings.thumbnail_width
        h = settings.thumbnail_height
        vf = (
            f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
        )

        command = [
            "ffmpeg",
            "-y",
            "-ss",
            str(frame_time),
            "-i",
            str(input_path),
            "-vframes",
            "1",
            "-vf",
            vf,
            "-q:v",
            "3",
            str(thumb_path),
        ]

        try:
            result = subprocess.run(
                command,
                capture_output=True,
                timeout=60,
                check=False,
            )
            if result.returncode != 0:
                logger.error(
                    "FFmpeg thumbnail failed render_output_id=%s stderr=%s",
                    render_output_id,
                    result.stderr.decode(errors="replace")[:2000],
                )
                return
        except subprocess.TimeoutExpired:
            logger.error(
                "FFmpeg thumbnail timed out render_output_id=%s", render_output_id
            )
            return

        if not thumb_path.exists():
            logger.error(
                "Thumbnail not created at %s render_output_id=%s",
                thumb_path,
                render_output_id,
            )
            return

        # Persist
        row.thumbnail_path = str(thumb_path)
        db.add(
            VideoArtifact(
                video_id=row.video_id,
                artifact_type=ArtifactType.THUMBNAIL_IMAGE,
                path=str(thumb_path),
                metadata_json={
                    "render_output_id": render_output_id,
                    "frame_time": frame_time,
                    "width": w,
                    "height": h,
                },
            )
        )
        db.commit()
        logger.info(
            "Thumbnail saved render_output_id=%s path=%s",
            render_output_id,
            thumb_path,
        )


def _pick_frame_time(row: RenderOutput) -> float:
    """
    Return the best frame time for the thumbnail.
    Uses the first highlight timestamp from the EDL when available,
    otherwise falls back to 30 % of the total duration.
    """
    fallback = (row.duration_seconds or 60.0) * 0.30

    if not row.edl_path:
        return fallback

    try:
        import json

        edl = json.loads(Path(row.edl_path).read_text(encoding="utf-8"))
        segments = edl.get("segments") or []
        if segments:
            # First segment's source_start is the most prominent highlight
            ts = float(segments[0].get("source_start", 0.0))
            # Offset 2 s into the segment so the first action is visible
            ts = max(0.0, ts + 2.0)
            return ts
    except Exception:
        logger.debug("Could not read EDL for frame time; using fallback", exc_info=True)

    return fallback
