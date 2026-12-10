from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
import subprocess
from typing import Any

from sqlalchemy import select

from aethel_shared.database import SessionLocal
from aethel_shared.enums import (
    ArtifactType,
    OutputType,
    RenderOutputStatus,
    VideoStatus,
)
from aethel_shared.models import RenderOutput, Video, VideoArtifact
from aethel_shared.pipeline_control import defer_job_if_paused
from aethel_shared.queue import get_quality_queue, get_render_queue
from aethel_shared.settings import Settings, get_settings
from aethel_shared.workdir_cleanup import cleanup_after_video_failure
from aethel_workers.ffmpeg import FFProbeSummary, run_ffprobe

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RenderResult:
    output_path: Path
    duration_seconds: float
    resolution: str


def render_output(render_output_id: int) -> None:
    logger.info("Starting render job for render_output_id=%s", render_output_id)

    with SessionLocal() as db:
        if defer_job_if_paused(
            db,
            get_render_queue(),
            render_output,
            render_output_id,
        ):
            return

    with SessionLocal() as db:
        render_output_row = db.get(RenderOutput, render_output_id)
        if render_output_row is None:
            logger.error(
                "Render job received unknown render_output_id=%s", render_output_id
            )
            return

        video = db.get(Video, render_output_row.video_id)
        if video is None:
            logger.error(
                "Render job received render_output_id=%s with missing video",
                render_output_id,
            )
            return

        try:
            if render_output_row.edl_path is None:
                raise ValueError(f"render_output_id={render_output_id} has no edl_path")

            render_output_row.status = RenderOutputStatus.RENDERING
            render_output_row.error_message = None
            video.status = VideoStatus.RENDERING
            video.error_message = None
            db.commit()
            logger.info(
                "Render output %s and video %s marked as RENDERING",
                render_output_id,
                video.id,
            )

            edl = read_json(Path(render_output_row.edl_path))
            result = render_edl(
                video=video, render_output_row=render_output_row, edl=edl
            )

            render_output_row.output_path = str(result.output_path.resolve())
            render_output_row.duration_seconds = result.duration_seconds
            render_output_row.resolution = result.resolution
            render_output_row.status = RenderOutputStatus.RENDERED
            render_output_row.error_message = None
            db.commit()

            record_artifact(
                db,
                video_id=video.id,
                path=result.output_path,
                metadata_json={
                    "render_output_id": render_output_row.id,
                    "output_type": render_output_row.output_type.value,
                    "duration_seconds": result.duration_seconds,
                    "resolution": result.resolution,
                },
            )

            from aethel_workers.quality import check_quality  # noqa: PLC0415

            quality_queue = get_quality_queue()
            quality_queue.enqueue(check_quality, render_output_row.id)
            render_output_row.status = RenderOutputStatus.QUEUED_FOR_QUALITY
            db.commit()

            # Generate thumbnail for long-form outputs (best-effort, non-blocking)
            if render_output_row.output_type == OutputType.LONG_SUMMARY:
                try:
                    from aethel_workers.thumbnail import (
                        generate_thumbnail,
                    )  # noqa: PLC0415

                    generate_thumbnail(render_output_row.id)
                except Exception:
                    logger.exception(
                        "Thumbnail generation failed for render_output_id=%s",
                        render_output_row.id,
                    )

            update_video_render_status(db, video.id)
            logger.info(
                "Render output %s finished and queued for quality path=%s",
                render_output_id,
                result.output_path,
            )
        except Exception as exc:
            db.rollback()
            render_output_row = db.get(RenderOutput, render_output_id)
            if render_output_row is not None:
                render_output_row.status = RenderOutputStatus.FAILED
                render_output_row.error_message = str(exc)[:4000]
                db.commit()
                update_video_render_status(db, render_output_row.video_id)
                failed_video = db.get(Video, render_output_row.video_id)
                if failed_video is not None and failed_video.status == VideoStatus.FAILED:
                    cleanup_after_video_failure(
                        settings=get_settings(),
                        video_id=render_output_row.video_id,
                    )
            logger.exception("Render failed for render_output_id=%s", render_output_id)


def render_edl(
    *, video: Video, render_output_row: RenderOutput, edl: dict[str, Any]
) -> RenderResult:
    original_path = Path(video.original_path)
    if not original_path.exists():
        raise FileNotFoundError(f"Original video not found: {original_path}")

    output_type = OutputType(
        str(edl.get("output_type") or render_output_row.output_type.value)
    )
    segments = list(edl.get("segments") or [])
    if not segments:
        raise ValueError(f"EDL has no segments: {render_output_row.edl_path}")

    settings = get_settings()
    event_type_for_name = (
        _pick_event_type_for_filename(segments) if output_type == OutputType.SHORT else None
    )
    output_path = build_output_path(
        output_type=output_type,
        video_id=video.id,
        render_output_id=render_output_row.id,
        output_shorts_dir=settings.output_shorts_dir,
        output_long_dir=settings.output_long_dir,
        source_filename=video.filename,
        event_type=event_type_for_name,
    )
    render_root = (
        settings.workdir / str(video.id) / "render" / str(render_output_row.id)
    )
    segments_dir = render_root / "segments"
    render_root.mkdir(parents=True, exist_ok=True)
    segments_dir.mkdir(parents=True, exist_ok=True)

    _, source_probe = run_ffprobe(original_path)

    if len(segments) == 1:
        segment = segments[0]
        crop_mode = (
            determine_crop_mode(segment, settings)
            if output_type == OutputType.SHORT
            else "center"
        )
        logger.info(
            "Rendering single-segment EDL render_output_id=%s output_type=%s crop_mode=%s "
            "source=%s codec=%s crf=%s preset=%s",
            render_output_row.id,
            output_type.value,
            crop_mode,
            original_path,
            settings.render_video_codec,
            settings.render_crf,
            settings.render_preset,
        )
        render_segment_to_output(
            input_path=original_path,
            output_path=output_path,
            source_start=float(segment["source_start"]),
            source_end=float(segment["source_end"]),
            output_type=output_type,
            settings=settings,
            source_probe=source_probe,
            crop_mode=crop_mode,
        )
    else:
        logger.info(
            "Rendering multi-segment EDL render_output_id=%s segment_count=%s codec=%s crf=%s preset=%s",
            render_output_row.id,
            len(segments),
            settings.render_video_codec,
            settings.render_crf,
            settings.render_preset,
        )
        segment_paths = []
        for index, segment in enumerate(segments, start=1):
            segment_path = segments_dir / f"segment_{index:03d}.mp4"
            cut_segment(
                input_path=original_path,
                output_path=segment_path,
                source_start=float(segment["source_start"]),
                source_end=float(segment["source_end"]),
            )
            segment_paths.append(segment_path)

        concat_path = render_root / "concat.mp4"
        concat_segments(segment_paths, concat_path)
        render_full_input_to_output(
            concat_path,
            output_path,
            output_type=output_type,
            settings=settings,
            source_probe=source_probe,
        )

    captions_enabled = edl.get("render", {}).get("burn_captions", False)
    result = validate_rendered_output(output_path, output_type=output_type)
    logger.info(
        "Render complete render_output_id=%s output_type=%s path=%s duration=%.2fs resolution=%s captions=%s",
        render_output_row.id,
        output_type.value,
        result.output_path,
        result.duration_seconds,
        result.resolution,
        captions_enabled,
    )
    return result


def render_segment_to_output(
    *,
    input_path: Path,
    output_path: Path,
    source_start: float,
    source_end: float,
    output_type: OutputType,
    settings: Settings,
    source_probe: FFProbeSummary | None = None,
    crop_mode: str = "center",
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    duration = max(source_end - source_start, 0.001)
    source_w = source_probe.width if source_probe else None
    source_h = source_probe.height if source_probe else None
    source_fps = source_probe.fps if source_probe else None
    logger.info(
        "Segment render input=%s output=%s start=%.3f dur=%.3f output_type=%s "
        "crop_mode=%s source=%sx%s codec=%s crf=%s preset=%s",
        input_path,
        output_path,
        source_start,
        duration,
        output_type.value,
        crop_mode,
        source_w,
        source_h,
        settings.render_video_codec,
        settings.render_crf,
        settings.render_preset,
    )
    command = [
        "ffmpeg",
        "-y",
        "-ss",
        str(source_start),
        "-t",
        str(duration),
        "-i",
        str(input_path),
        *build_output_options(
            output_type,
            settings=settings,
            source_w=source_w,
            source_h=source_h,
            source_fps=source_fps,
            crop_mode=crop_mode,
        ),
        str(output_path),
    ]
    run_command(command, "single segment render")


def cut_segment(
    *, input_path: Path, output_path: Path, source_start: float, source_end: float
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    duration = max(source_end - source_start, 0.001)
    command = [
        "ffmpeg",
        "-y",
        "-ss",
        str(source_start),
        "-t",
        str(duration),
        "-i",
        str(input_path),
        "-c",
        "copy",
        "-avoid_negative_ts",
        "make_zero",
        str(output_path),
    ]
    run_command(command, "segment cut")


def concat_segments(segment_paths: list[Path], concat_path: Path) -> None:
    concat_path.parent.mkdir(parents=True, exist_ok=True)
    list_path = concat_path.parent / "segments.txt"
    list_path.write_text(
        "".join(f"file '{path.resolve().as_posix()}'\n" for path in segment_paths),
        encoding="utf-8",
    )
    command = [
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(list_path),
        "-c",
        "copy",
        str(concat_path),
    ]
    run_command(command, "segment concat")


def render_full_input_to_output(
    input_path: Path,
    output_path: Path,
    *,
    output_type: OutputType,
    settings: Settings,
    source_probe: FFProbeSummary | None = None,
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    source_w = source_probe.width if source_probe else None
    source_h = source_probe.height if source_probe else None
    source_fps = source_probe.fps if source_probe else None
    logger.info(
        "Full render input=%s output=%s output_type=%s codec=%s crf=%s preset=%s source=%sx%s",
        input_path,
        output_path,
        output_type.value,
        settings.render_video_codec,
        settings.render_crf,
        settings.render_preset,
        source_w,
        source_h,
    )
    command = [
        "ffmpeg",
        "-y",
        "-i",
        str(input_path),
        *build_output_options(
            output_type,
            settings=settings,
            source_w=source_w,
            source_h=source_h,
            source_fps=source_fps,
        ),
        str(output_path),
    ]
    run_command(command, "final render")


_LOOT_CROP_TYPES: frozenset[str] = frozenset({"LOOT", "RED_ITEM_LOOT"})


def determine_crop_mode(segment: dict[str, Any], settings: Settings) -> str:
    """Return the crop mode for a segment, honouring explicit EDL overrides."""
    explicit = segment.get("crop_mode")
    if explicit:
        return str(explicit)
    highlight_type = str(segment.get("highlight_type") or "").upper()
    if highlight_type in _LOOT_CROP_TYPES:
        return settings.vertical_crop_loot_mode
    return settings.vertical_crop_default_mode


def build_short_vf(
    *,
    source_w: int | None,
    source_h: int | None,
    target_w: int,
    target_h: int,
    crop_mode: str,
    settings: Settings,
) -> str:
    """Build the FFmpeg -vf filter string for vertical-short conversion."""
    if crop_mode == "right_focus":
        bias = settings.vertical_crop_right_bias
    elif crop_mode == "left_focus":
        bias = settings.vertical_crop_left_bias
    else:  # center, smart, or unknown
        bias = settings.vertical_crop_center_bias

    if source_w is None or source_h is None or source_h == 0:
        # Dimensions unknown at build time — use FFmpeg filter expressions
        return (
            f"scale=-2:{target_h},"
            f"crop={target_w}:{target_h}:trunc((iw-{target_w})*{bias}/2)*2:0,"
            f"setsar=1"
        )

    source_ratio = source_w / source_h
    target_ratio = target_w / target_h

    if source_ratio <= target_ratio:
        # Portrait or square source: scale to fill width, centre-crop height
        scaled_h = int(round(source_h * target_w / source_w / 2)) * 2
        if scaled_h <= target_h:
            return (
                f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
                f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,setsar=1"
            )
        y = (scaled_h - target_h) // 2
        return f"scale={target_w}:-2,crop={target_w}:{target_h}:0:{y},setsar=1"

    # Landscape source: scale height to target_h, crop width with bias
    scaled_w = int(round(source_w * target_h / source_h / 2)) * 2
    max_x = max(0, scaled_w - target_w)
    x = int(max_x * bias)
    x = max(0, min(x, max_x))
    x = x - (x % 2)  # keep even for codec compatibility
    return f"scale=-2:{target_h},crop={target_w}:{target_h}:{x}:0,setsar=1"


def build_output_options(
    output_type: OutputType,
    *,
    settings: Settings,
    source_w: int | None = None,
    source_h: int | None = None,
    source_fps: float | None = None,
    crop_mode: str = "center",
) -> list[str]:
    """Build the FFmpeg output option list for the given output type and quality settings."""
    options: list[str] = ["-map", "0:v:0", "-map", "0:a?"]
    if output_type == OutputType.SHORT:
        vf = build_short_vf(
            source_w=source_w,
            source_h=source_h,
            target_w=settings.render_shorts_width,
            target_h=settings.render_shorts_height,
            crop_mode=crop_mode,
            settings=settings,
        )
        options.extend(["-vf", vf])
    options.extend(
        [
            "-c:v",
            settings.render_video_codec,
            "-preset",
            settings.render_preset,
            "-crf",
            str(settings.render_crf),
            "-pix_fmt",
            settings.render_pix_fmt,
            "-c:a",
            settings.render_audio_codec,
            "-b:a",
            settings.render_audio_bitrate,
            "-movflags",
            "+faststart",
        ]
    )
    if not settings.render_keep_source_fps and settings.render_target_fps:
        options.extend(["-r", str(settings.render_target_fps)])
    return options


def validate_rendered_output(
    output_path: Path,
    *,
    output_type: OutputType | None = None,
    min_bytes: int = 10_000,
) -> RenderResult:
    if not output_path.exists():
        raise FileNotFoundError(f"Rendered output was not created: {output_path}")
    size = output_path.stat().st_size
    if size < min_bytes:
        raise ValueError(
            f"Rendered output is suspiciously small ({size} bytes): {output_path}"
        )
    _, summary = run_ffprobe(output_path)
    duration_seconds = summary.duration_seconds
    if duration_seconds is None or duration_seconds <= 0:
        raise ValueError(f"Rendered output has no readable duration: {output_path}")
    resolution = summarize_resolution(summary)
    if output_type == OutputType.SHORT:
        expected_w = get_settings().render_shorts_width
        expected_h = get_settings().render_shorts_height
        if summary.width is not None and summary.height is not None:
            if summary.width != expected_w or summary.height != expected_h:
                logger.warning(
                    "Short resolution mismatch expected=%sx%s got=%sx%s path=%s",
                    expected_w,
                    expected_h,
                    summary.width,
                    summary.height,
                    output_path,
                )
    logger.info(
        "Output validation passed path=%s duration=%.2fs resolution=%s size=%d bytes",
        output_path,
        duration_seconds,
        resolution,
        size,
    )
    return RenderResult(
        output_path=output_path,
        duration_seconds=duration_seconds,
        resolution=resolution,
    )


def summarize_resolution(summary: FFProbeSummary) -> str:
    if summary.width is None or summary.height is None:
        return "unknown"
    return f"{summary.width}x{summary.height}"


def build_output_path(
    *,
    output_type: OutputType,
    video_id: int,
    render_output_id: int,
    output_shorts_dir: Path,
    output_long_dir: Path,
    source_filename: str | None = None,
    event_type: str | None = None,
) -> Path:
    stem = _safe_filename_stem(source_filename, video_id)
    if output_type == OutputType.SHORT:
        event_suffix = f"_{event_type.lower()}" if event_type else ""
        return output_shorts_dir / f"{stem}_{render_output_id}{event_suffix}.mp4"
    return output_long_dir / f"{stem}_{render_output_id}_completo.mp4"


# Priority order for choosing the representative event type in the filename.
# Lower index = higher priority.
_FILENAME_PRIORITY: list[str] = [
    "RED_ITEM_LOOT", "KILL", "VICTORY", "DANGER", "HIGH_ACTION",
    "REACTION", "FUNNY", "LOOT", "FAILURE", "ENDING", "GENERAL_MOMENT",
]
_FILENAME_PRIORITY_INDEX: dict[str, int] = {t: i for i, t in enumerate(_FILENAME_PRIORITY)}


def _safe_filename_stem(source_filename: str | None, video_id: int) -> str:
    """Sanitise *source_filename* into a safe ASCII-like stem (max 40 chars)."""
    if not source_filename:
        return f"video_{video_id}"
    stem = Path(source_filename).stem
    safe = re.sub(r"[^\w]", "_", stem)
    safe = re.sub(r"_+", "_", safe).strip("_")
    return safe[:40] or f"video_{video_id}"


def _pick_event_type_for_filename(segments: list[dict[str, Any]]) -> str | None:
    """Return the highest-priority highlight type found in *segments*, or None."""
    best_priority, best_type = len(_FILENAME_PRIORITY), None
    for seg in segments:
        ht = str(seg.get("highlight_type") or "").upper()
        if ht:
            idx = _FILENAME_PRIORITY_INDEX.get(ht, len(_FILENAME_PRIORITY))
            if idx < best_priority:
                best_priority = idx
                best_type = ht
    return best_type


def update_video_render_status(db, video_id: int) -> None:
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

    # Statuses that mean the render phase is still in progress for an output
    render_in_progress = {
        RenderOutputStatus.PLANNED,
        RenderOutputStatus.QUEUED_FOR_RENDER,
        RenderOutputStatus.RENDERING,
    }
    if any(output.status in render_in_progress for output in outputs):
        # At least one output is still rendering — do not update video status yet
        db.commit()
        return

    statuses = {output.status for output in outputs}
    if statuses == {RenderOutputStatus.FAILED}:
        video.status = VideoStatus.FAILED
        video.error_message = "All render outputs failed"
    else:
        # All renders are done (queued for quality or beyond), mark video as RENDERED
        video.status = VideoStatus.RENDERED
        video.error_message = None
    db.commit()


def record_artifact(
    db, *, video_id: int, path: Path, metadata_json: dict[str, Any]
) -> VideoArtifact:
    artifact_path = str(path.resolve())
    artifact = db.execute(
        select(VideoArtifact).where(
            VideoArtifact.video_id == video_id,
            VideoArtifact.artifact_type == ArtifactType.RENDERED_VIDEO,
            VideoArtifact.path == artifact_path,
        )
    ).scalar_one_or_none()

    if artifact is None:
        artifact = VideoArtifact(
            video_id=video_id,
            artifact_type=ArtifactType.RENDERED_VIDEO,
            path=artifact_path,
            metadata_json=metadata_json,
        )
        db.add(artifact)
    else:
        artifact.metadata_json = metadata_json

    db.commit()
    db.refresh(artifact)
    logger.info(
        "Recorded rendered video artifact video_id=%s path=%s", video_id, artifact_path
    )
    return artifact


def run_command(command: list[str], label: str) -> None:
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg {label} failed: {result.stderr.strip()}")


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))
