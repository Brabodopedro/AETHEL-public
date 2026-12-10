from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Any

from sqlalchemy import select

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
from aethel_shared.queue import get_planning_queue, get_render_queue
from aethel_shared.settings import Settings, get_settings
from aethel_shared.workdir_cleanup import cleanup_after_video_failure
from aethel_workers.rendering import render_output

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)

EDL_VERSION = "aethel.edl.v1"
PLANNING_SOURCE = "highlight_keyword_v1"


@dataclass(frozen=True)
class PlanningConfig:
    shorts_enabled: bool
    shorts_per_video: int
    shorts_min_seconds: int
    shorts_max_seconds: int
    shorts_format: str
    long_enabled: bool
    long_min_seconds: int
    long_max_seconds: int
    long_format: str
    captions_enabled: bool


def plan_video(video_id: int) -> None:
    logger.info("Starting planning job for video_id=%s", video_id)

    with SessionLocal() as db:
        if defer_job_if_paused(
            db,
            get_planning_queue(),
            plan_video,
            video_id,
        ):
            return

    settings = get_settings()
    workdir = settings.workdir / str(video_id)
    edl_dir = workdir / "edl"

    with SessionLocal() as db:
        video = db.get(Video, video_id)
        if video is None:
            logger.error("Planning job received unknown video_id=%s", video_id)
            return

        try:
            config = load_planning_config(db, settings)
            video.status = VideoStatus.PLANNING
            video.error_message = None
            db.commit()
            logger.info("Video %s marked as PLANNING", video_id)

            edl_dir.mkdir(parents=True, exist_ok=True)
            analysis = (
                load_artifact_json(db, video_id, ArtifactType.ANALYSIS_JSON) or {}
            )
            transcript = (
                load_artifact_json(db, video_id, ArtifactType.TRANSCRIPT_JSON) or {}
            )
            highlights_payload = (
                load_artifact_json(db, video_id, ArtifactType.HIGHLIGHTS_JSON) or {}
            )
            highlights = list(highlights_payload.get("highlights") or [])
            duration_seconds = get_video_duration(video, analysis, highlights)

            logger.info(
                "Loaded planning inputs video_id=%s duration=%s highlights=%s transcript_segments=%s",
                video_id,
                duration_seconds,
                len(highlights),
                len(transcript.get("segments") or []),
            )

            edl_paths: list[Path] = []
            if config.shorts_enabled:
                short_edls = build_short_edls(
                    video=video,
                    highlights=highlights,
                    duration_seconds=duration_seconds,
                    config=config,
                )
                for index, edl_payload in enumerate(short_edls, start=1):
                    edl_path = edl_dir / f"short_{index:03d}_edl.json"
                    save_edl(db, video_id, OutputType.SHORT, edl_path, edl_payload)
                    edl_paths.append(edl_path)
                logger.info(
                    "Created %s short EDL files for video_id=%s",
                    len(short_edls),
                    video_id,
                )
            else:
                logger.info("Short planning disabled for video_id=%s", video_id)

            if config.long_enabled:
                long_edl = build_long_summary_edl(
                    video=video,
                    highlights=highlights,
                    duration_seconds=duration_seconds,
                    config=config,
                )
                edl_path = edl_dir / "long_summary_edl.json"
                save_edl(db, video_id, OutputType.LONG_SUMMARY, edl_path, long_edl)
                edl_paths.append(edl_path)
                logger.info("Created long summary EDL for video_id=%s", video_id)
            else:
                logger.info("Long summary planning disabled for video_id=%s", video_id)

            video.status = VideoStatus.PLANNED
            video.error_message = None
            db.commit()
            logger.info(
                "Video %s marked as PLANNED with %s EDL files", video_id, len(edl_paths)
            )

            planned_outputs = list(
                db.execute(
                    select(RenderOutput).where(
                        RenderOutput.video_id == video_id,
                        RenderOutput.status == RenderOutputStatus.PLANNED,
                    )
                ).scalars()
            )
            if planned_outputs:
                for output in planned_outputs:
                    output.status = RenderOutputStatus.QUEUED_FOR_RENDER
                video.status = VideoStatus.QUEUED_FOR_RENDER
                db.commit()

                render_queue = get_render_queue()
                for output in planned_outputs:
                    render_job = render_queue.enqueue(render_output, output.id)
                    logger.info(
                        "Queued render job_id=%s queue=%s video_id=%s render_output_id=%s",
                        render_job.id,
                        render_queue.name,
                        video_id,
                        output.id,
                    )
            else:
                logger.info(
                    "No planned render outputs to queue for video_id=%s", video_id
                )
        except Exception as exc:
            db.rollback()
            video = db.get(Video, video_id)
            if video is not None:
                video.status = VideoStatus.FAILED
                video.error_message = str(exc)[:4000]
                db.commit()
                cleanup_after_video_failure(settings=settings, video_id=video_id)
            logger.exception("Planning failed for video_id=%s", video_id)
            raise


def load_planning_config(db, settings: Settings) -> PlanningConfig:
    return PlanningConfig(
        shorts_enabled=get_bool_setting(
            db, "AETHEL_SHORTS_ENABLED", settings.shorts_enabled
        ),
        shorts_per_video=get_int_setting(
            db, "AETHEL_SHORTS_PER_VIDEO", settings.shorts_per_video
        ),
        shorts_min_seconds=get_int_setting(
            db, "AETHEL_SHORTS_MIN_SECONDS", settings.shorts_min_seconds
        ),
        shorts_max_seconds=get_int_setting(
            db, "AETHEL_SHORTS_MAX_SECONDS", settings.shorts_max_seconds
        ),
        shorts_format=get_string_setting(
            db, "AETHEL_SHORTS_FORMAT", settings.shorts_format
        ),
        long_enabled=get_bool_setting(db, "AETHEL_LONG_ENABLED", settings.long_enabled),
        long_min_seconds=get_int_setting(
            db, "AETHEL_LONG_MIN_SECONDS", settings.long_min_seconds
        ),
        long_max_seconds=get_int_setting(
            db, "AETHEL_LONG_MAX_SECONDS", settings.long_max_seconds
        ),
        long_format=get_string_setting(db, "AETHEL_LONG_FORMAT", settings.long_format),
        captions_enabled=get_bool_setting(
            db, "AETHEL_CAPTIONS_ENABLED", settings.captions_enabled
        ),
    )


# ---------------------------------------------------------------------------
# Short selection: priority groups + minimum temporal gap
# ---------------------------------------------------------------------------

# Groups ordered from highest to lowest priority.
# Within each group candidates compete only by score.
_SHORT_PRIORITY_GROUPS: list[frozenset[str]] = [
    frozenset({"RED_ITEM_LOOT"}),
    frozenset({"KILL", "DANGER", "HIGH_ACTION"}),
    frozenset({"REACTION", "FUNNY", "VICTORY", "FAILURE"}),
    frozenset({"LOOT", "ENDING", "GENERAL_MOMENT"}),
]

# Minimum seconds between the end of one selected short and the start of the next.
_MIN_SHORT_GAP_SECONDS = 20.0


def _gap_from_existing(segment: dict[str, Any], existing: list[dict[str, Any]]) -> float:
    """Return the minimum temporal gap (seconds) from *segment* to all *existing* segments."""
    if not existing:
        return float("inf")
    gaps = []
    for s in existing:
        if segment["source_end"] <= s["source_start"]:
            gaps.append(s["source_start"] - segment["source_end"])
        elif s["source_end"] <= segment["source_start"]:
            gaps.append(segment["source_start"] - s["source_end"])
        else:
            gaps.append(0.0)  # overlapping
    return min(gaps)


def build_short_edls(
    *,
    video: Video,
    highlights: list[dict[str, Any]],
    duration_seconds: float,
    config: PlanningConfig,
) -> list[dict[str, Any]]:
    if duration_seconds <= 0 or config.shorts_per_video <= 0:
        return []

    selected: list[dict[str, Any]] = []

    def _try_add(highlight: dict[str, Any]) -> bool:
        """Normalise, check overlap + gap, and append if eligible. Returns True on success."""
        if len(selected) >= config.shorts_per_video:
            return False
        segment = normalize_highlight_segment(
            highlight,
            min_seconds=config.shorts_min_seconds,
            max_seconds=config.shorts_max_seconds,
            duration_seconds=duration_seconds,
        )
        if overlaps_existing(segment, selected):
            return False
        if _gap_from_existing(segment, selected) < _MIN_SHORT_GAP_SECONDS:
            return False
        selected.append(segment)
        return True

    # Phase 1: one best candidate per priority group (highest score wins)
    all_highlights_by_score = sorted(
        highlights,
        key=lambda h: float(h.get("score") or 0.0),
        reverse=True,
    )
    for group in _SHORT_PRIORITY_GROUPS:
        if len(selected) >= config.shorts_per_video:
            break
        for highlight in all_highlights_by_score:
            ht = str(highlight.get("type") or "").upper()
            if ht in group:
                if _try_add(highlight):
                    break  # only one from each priority group per pass

    # Phase 2: fill remaining slots from all highlights (by score), respecting gap
    for highlight in all_highlights_by_score:
        if len(selected) >= config.shorts_per_video:
            break
        segment = normalize_highlight_segment(
            highlight,
            min_seconds=config.shorts_min_seconds,
            max_seconds=config.shorts_max_seconds,
            duration_seconds=duration_seconds,
        )
        if segment in selected:
            continue
        if not overlaps_existing(segment, selected) and (
            _gap_from_existing(segment, selected) >= _MIN_SHORT_GAP_SECONDS
        ):
            selected.append(segment)

    logger.info(
        "build_short_edls: video_id=%s highlights=%d selected=%d",
        video.id,
        len(highlights),
        len(selected),
    )

    return [
        build_edl_payload(
            video_id=video.id,
            output_type=OutputType.SHORT,
            target_aspect_ratio=config.shorts_format,
            min_duration_seconds=config.shorts_min_seconds,
            max_duration_seconds=config.shorts_max_seconds,
            segments=[segment],
            captions_enabled=config.captions_enabled,
            draft_title=f"{video.filename} Short {index:03d}",
        )
        for index, segment in enumerate(selected, start=1)
    ]


def build_long_summary_edl(
    *,
    video: Video,
    highlights: list[dict[str, Any]],
    duration_seconds: float,
    config: PlanningConfig,
) -> dict[str, Any]:
    if duration_seconds <= 0:
        segments: list[dict[str, Any]] = []
    elif duration_seconds <= config.long_min_seconds:
        segments = [
            build_segment(
                source_start=0.0,
                source_end=duration_seconds,
                reason="Full source video because duration is below long minimum",
            )
        ]
    else:
        segments = build_long_summary_segments(
            highlights=highlights,
            duration_seconds=duration_seconds,
            min_seconds=config.long_min_seconds,
            max_seconds=config.long_max_seconds,
        )

    return build_edl_payload(
        video_id=video.id,
        output_type=OutputType.LONG_SUMMARY,
        target_aspect_ratio=config.long_format,
        min_duration_seconds=config.long_min_seconds,
        max_duration_seconds=config.long_max_seconds,
        segments=segments,
        captions_enabled=config.captions_enabled,
        draft_title=f"{video.filename} Long Summary",
    )


def build_long_summary_segments(
    *,
    highlights: list[dict[str, Any]],
    duration_seconds: float,
    min_seconds: int,
    max_seconds: int,
) -> list[dict[str, Any]]:
    target_seconds = min(
        max(min_seconds, duration_seconds * 0.45), max_seconds, duration_seconds
    )
    beginning_duration = min(30.0, target_seconds * 0.2, duration_seconds)
    ending_duration = min(30.0, target_seconds * 0.2, duration_seconds)
    middle_budget = max(target_seconds - beginning_duration - ending_duration, 0.0)

    segments = [
        build_segment(
            source_start=0.0,
            source_end=beginning_duration,
            reason="Beginning context segment",
        )
    ]

    sorted_highlights = sorted(
        highlights,
        key=lambda highlight: float(highlight.get("score") or 0.0),
        reverse=True,
    )
    used_middle = 0.0
    for highlight in sorted_highlights:
        if used_middle >= middle_budget:
            break
        segment = normalize_highlight_segment(
            highlight,
            min_seconds=15,
            max_seconds=min(60, int(max(middle_budget - used_middle, 15))),
            duration_seconds=duration_seconds,
        )
        if overlaps_existing(segment, segments):
            continue
        segments.append(segment)
        used_middle += segment["duration"]

    ending_start = max(duration_seconds - ending_duration, 0.0)
    ending_segment = build_segment(
        source_start=ending_start,
        source_end=duration_seconds,
        reason="Ending context segment",
    )
    if not overlaps_existing(ending_segment, segments):
        segments.append(ending_segment)

    return sorted(
        merge_segments_to_max_duration(segments, max_seconds),
        key=lambda segment: segment["source_start"],
    )


def normalize_highlight_segment(
    highlight: dict[str, Any],
    *,
    min_seconds: int,
    max_seconds: int,
    duration_seconds: float,
) -> dict[str, Any]:
    source_start = clamp_float(highlight.get("start"), 0.0, duration_seconds)
    source_end = clamp_float(highlight.get("end"), source_start, duration_seconds)
    if source_end - source_start < min_seconds:
        source_end = min(source_start + min_seconds, duration_seconds)
        if source_end - source_start < min_seconds:
            source_start = max(source_end - min_seconds, 0.0)
    if source_end - source_start > max_seconds:
        source_end = source_start + max_seconds

    return build_segment(
        source_start=source_start,
        source_end=source_end,
        reason=str(highlight.get("reason") or "Highlight candidate"),
        highlight_type=highlight.get("type"),
        score=highlight.get("score"),
    )


def build_segment(
    *,
    source_start: float,
    source_end: float,
    reason: str,
    highlight_type: Any = None,
    score: Any = None,
    crop_mode: str | None = None,
) -> dict[str, Any]:
    source_start = round(float(source_start), 3)
    source_end = round(max(float(source_end), source_start), 3)
    resolved_crop_mode = (
        crop_mode if crop_mode is not None else _segment_crop_mode(highlight_type)
    )
    return {
        "source_start": source_start,
        "source_end": source_end,
        "duration": round(source_end - source_start, 3),
        "reason": reason,
        "highlight_type": str(highlight_type) if highlight_type is not None else None,
        "score": float(score) if score is not None else None,
        "crop_mode": resolved_crop_mode,
    }


def build_edl_payload(
    *,
    video_id: int,
    output_type: OutputType,
    target_aspect_ratio: str,
    min_duration_seconds: int,
    max_duration_seconds: int,
    segments: list[dict[str, Any]],
    captions_enabled: bool,
    draft_title: str,
) -> dict[str, Any]:
    is_short = output_type == OutputType.SHORT
    return {
        "version": EDL_VERSION,
        "video_id": video_id,
        "output_type": output_type.value,
        "target": {
            "aspect_ratio": target_aspect_ratio,
            "min_duration_seconds": min_duration_seconds,
            "max_duration_seconds": max_duration_seconds,
        },
        "segments": segments,
        "captions": {
            "enabled": captions_enabled,
            "source": "transcript",
        },
        "render": {
            "vertical_crop": is_short,
            "burn_captions": captions_enabled,
        },
        "metadata": {
            "draft_title": draft_title,
            "planning_source": PLANNING_SOURCE,
        },
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def save_edl(
    db, video_id: int, output_type: OutputType, path: Path, payload: dict[str, Any]
) -> None:
    write_json(path, payload)
    record_artifact(
        db,
        video_id=video_id,
        artifact_type=ArtifactType.EDL_JSON,
        path=path,
        metadata_json={
            "output_type": output_type.value,
            "segment_count": len(payload["segments"]),
            "draft_title": payload["metadata"]["draft_title"],
            "planning_source": payload["metadata"]["planning_source"],
        },
    )
    record_render_output(
        db,
        video_id=video_id,
        output_type=output_type,
        title=payload["metadata"]["draft_title"],
        edl_path=path,
        duration_seconds=sum(
            float(segment["duration"]) for segment in payload["segments"]
        ),
        resolution=payload["target"]["aspect_ratio"],
    )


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
    logger.info("Recorded EDL artifact video_id=%s path=%s", video_id, artifact_path)
    return artifact


def record_render_output(
    db,
    *,
    video_id: int,
    output_type: OutputType,
    title: str,
    edl_path: Path,
    duration_seconds: float,
    resolution: str,
) -> RenderOutput:
    edl_path_text = str(edl_path.resolve())
    render_output = db.execute(
        select(RenderOutput).where(
            RenderOutput.video_id == video_id,
            RenderOutput.output_type == output_type,
            RenderOutput.edl_path == edl_path_text,
        )
    ).scalar_one_or_none()

    if render_output is None:
        render_output = RenderOutput(
            video_id=video_id,
            output_type=output_type,
            status=RenderOutputStatus.PLANNED,
            title=title,
            edl_path=edl_path_text,
            duration_seconds=duration_seconds,
            resolution=resolution,
        )
        db.add(render_output)
    else:
        render_output.status = RenderOutputStatus.PLANNED
        render_output.title = title
        render_output.duration_seconds = duration_seconds
        render_output.resolution = resolution
        render_output.error_message = None

    db.commit()
    db.refresh(render_output)
    logger.info(
        "Recorded render_output id=%s video_id=%s path=%s",
        render_output.id,
        video_id,
        edl_path_text,
    )
    return render_output


def load_artifact_json(
    db, video_id: int, artifact_type: ArtifactType
) -> dict[str, Any] | None:
    artifact = (
        db.execute(
            select(VideoArtifact).where(
                VideoArtifact.video_id == video_id,
                VideoArtifact.artifact_type == artifact_type,
            )
        )
        .scalars()
        .first()
    )
    if artifact is None:
        return None

    path = Path(artifact.path)
    if not path.exists():
        logger.warning(
            "Artifact file does not exist video_id=%s artifact_type=%s path=%s",
            video_id,
            artifact_type,
            path,
        )
        return None
    return read_json(path)


def get_video_duration(
    video: Video, analysis: dict[str, Any], highlights: list[dict[str, Any]]
) -> float:
    if video.duration_seconds is not None:
        return float(video.duration_seconds)
    if analysis.get("duration_seconds") is not None:
        return float(analysis["duration_seconds"])
    if highlights:
        return max(float(highlight.get("end") or 0.0) for highlight in highlights)
    return 0.0


def overlaps_existing(segment: dict[str, Any], existing: list[dict[str, Any]]) -> bool:
    return any(
        segment["source_start"] < current["source_end"]
        and current["source_start"] < segment["source_end"]
        for current in existing
    )


_LOOT_HIGHLIGHT_TYPES: frozenset[str] = frozenset({"LOOT", "RED_ITEM_LOOT"})


def _segment_crop_mode(highlight_type: Any) -> str:
    """Return the default crop mode for a segment based on its highlight type."""
    if str(highlight_type or "").upper() in _LOOT_HIGHLIGHT_TYPES:
        return "right_focus"
    return "center"


def merge_segments_to_max_duration(
    segments: list[dict[str, Any]], max_seconds: int
) -> list[dict[str, Any]]:
    total = 0.0
    limited = []
    for segment in sorted(segments, key=lambda item: item["source_start"]):
        if total >= max_seconds:
            break
        remaining = max_seconds - total
        if segment["duration"] > remaining:
            segment = {
                **segment,
                "source_end": round(segment["source_start"] + remaining, 3),
                "duration": round(remaining, 3),
            }
        limited.append(segment)
        total += segment["duration"]
    return limited


def clamp_float(value: Any, minimum: float, maximum: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = minimum
    return max(min(parsed, maximum), minimum)


def get_bool_setting(db, key: str, fallback: bool) -> bool:
    setting = get_setting_by_key(db, key)
    if setting is None:
        return fallback
    return setting.value.strip().lower() in {"1", "true", "yes", "on"}


def get_int_setting(db, key: str, fallback: int) -> int:
    setting = get_setting_by_key(db, key)
    if setting is None:
        return fallback
    try:
        return int(setting.value)
    except ValueError:
        return fallback


def get_string_setting(db, key: str, fallback: str) -> str:
    setting = get_setting_by_key(db, key)
    if setting is None or not setting.value:
        return fallback
    return setting.value


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
