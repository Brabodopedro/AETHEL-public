from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Any
import unicodedata

from sqlalchemy import select

from aethel_shared.database import SessionLocal
from aethel_shared.enums import ArtifactType, VideoStatus
from aethel_shared.models import Video, VideoArtifact
from aethel_shared.pipeline_control import defer_job_if_paused
from aethel_shared.queue import get_highlight_queue, get_planning_queue
from aethel_shared.settings import get_settings
from aethel_shared.workdir_cleanup import cleanup_after_video_failure
from aethel_workers.planning import plan_video

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)

HIGHLIGHT_SOURCE = "transcript_keyword_v1"
MIN_HIGHLIGHT_DURATION_SECONDS = 15.0
MAX_HIGHLIGHT_DURATION_SECONDS = 60.0
MERGE_GAP_SECONDS = 10.0

TYPE_PRIORITY = [
    "KILL",
    "VICTORY",
    "DANGER",
    "LOOT",
    "RED_ITEM_LOOT",
    "REACTION",
    "FUNNY",
    "FAILURE",
    "HIGH_ACTION",
    "ENDING",
    "GENERAL_MOMENT",
]
PRIORITY_INDEX = {
    highlight_type: index for index, highlight_type in enumerate(TYPE_PRIORITY)
}

KEYWORDS = {
    "KILL": ["matei", "derrubei", "eliminei", "deitei", "caiu", "kill", "knocked"],
    "LOOT": ["loot", "item", "vermelho", "lendario", "arma", "peguei", "drop", "bau"],
    "REACTION": ["nossa", "caraca", "mano", "velho", "meu deus", "olha isso"],
    "FUNNY": ["engracado", "hilario", "kkk", "haha", "risada"],
    "HIGH_ACTION": ["rush", "rushando", "corre", "tiro", "atirando", "trocacao"],
    "DANGER": [
        "cuidado",
        "inimigo",
        "direita",
        "esquerda",
        "atras",
        "rushando",
        "tiro",
        "atirando",
    ],
    "VICTORY": ["ganhei", "vitoria", "vencemos", "boa", "acabou", "final"],
    "FAILURE": ["morri", "perdi", "fui eliminado", "deu ruim"],
    "ENDING": ["fim", "acabando", "ultimo", "final"],
}


def generate_highlights(video_id: int) -> None:
    logger.info("Starting highlight job for video_id=%s", video_id)

    with SessionLocal() as db:
        if defer_job_if_paused(
            db,
            get_highlight_queue(),
            generate_highlights,
            video_id,
        ):
            return

    settings = get_settings()
    workdir = settings.workdir / str(video_id)
    highlights_path = workdir / "highlights.json"

    with SessionLocal() as db:
        video = db.get(Video, video_id)
        if video is None:
            logger.error("Highlight job received unknown video_id=%s", video_id)
            return

        try:
            video.status = VideoStatus.HIGHLIGHTING
            video.error_message = None
            db.commit()
            logger.info("Video %s marked as HIGHLIGHTING", video_id)

            workdir.mkdir(parents=True, exist_ok=True)
            transcript_path = find_transcript_path(db, video_id)

            if transcript_path is None or not transcript_path.exists():
                logger.warning(
                    "No transcript available for video_id=%s; writing empty highlights",
                    video_id,
                )
                payload = build_highlights_payload(video_id=video_id, highlights=[])
                payload["warning"] = "No transcript available"
            else:
                logger.info(
                    "Reading transcript for video_id=%s path=%s",
                    video_id,
                    transcript_path,
                )
                transcript = read_json(transcript_path)
                highlights = detect_highlights(transcript.get("segments", []))

                # Visual loot detection — inject RED_ITEM_LOOT highlights
                if settings.loot_red_item_detection_enabled and video.original_path:
                    try:
                        from aethel_workers.loot_detection import (
                            detect_loot_events,
                        )  # noqa: PLC0415

                        loot_events = detect_loot_events(
                            Path(video.original_path),
                            settings=settings,
                            video_duration=video.duration_seconds,
                        )
                        for event in loot_events:
                            highlights.append(
                                {
                                    "start": event["recommended_start"],
                                    "end": event["recommended_end"],
                                    "type": "RED_ITEM_LOOT",
                                    "score": event["confidence"],
                                    "reason": (
                                        f"Red item detected in right region "
                                        f"at {event['timestamp']}s "
                                        f"(confidence {event['confidence']:.2f})"
                                    ),
                                    "text": "",
                                }
                            )
                        if loot_events:
                            # Re-merge now that visual events are included
                            highlights = merge_nearby_highlights(highlights)
                            logger.info(
                                "Added %d loot events for video_id=%s",
                                len(loot_events),
                                video_id,
                            )
                    except Exception:
                        logger.exception(
                            "Loot detection failed for video_id=%s; continuing without it",
                            video_id,
                        )

                payload = build_highlights_payload(
                    video_id=video_id, highlights=highlights
                )
                logger.info(
                    "Detected highlight candidates video_id=%s count=%s",
                    video_id,
                    payload["highlight_count"],
                )

            write_json(highlights_path, payload)
            record_artifact(
                db,
                video_id=video_id,
                artifact_type=ArtifactType.HIGHLIGHTS_JSON,
                path=highlights_path,
                metadata_json={
                    "source": payload["source"],
                    "highlight_count": payload["highlight_count"],
                    "warning": payload.get("warning"),
                },
            )

            video.status = VideoStatus.HIGHLIGHTED
            video.error_message = None
            db.commit()
            logger.info("Video %s marked as HIGHLIGHTED", video_id)

            video.status = VideoStatus.QUEUED_FOR_PLANNING
            db.commit()
            planning_queue = get_planning_queue()
            planning_job = planning_queue.enqueue(plan_video, video_id)
            logger.info(
                "Queued planning job_id=%s queue=%s video_id=%s",
                planning_job.id,
                planning_queue.name,
                video_id,
            )
        except Exception as exc:
            db.rollback()
            video = db.get(Video, video_id)
            if video is not None:
                video.status = VideoStatus.FAILED
                video.error_message = str(exc)[:4000]
                db.commit()
                cleanup_after_video_failure(settings=settings, video_id=video_id)
            logger.exception("Highlight detection failed for video_id=%s", video_id)
            raise


def find_transcript_path(db, video_id: int) -> Path | None:
    artifact = (
        db.execute(
            select(VideoArtifact).where(
                VideoArtifact.video_id == video_id,
                VideoArtifact.artifact_type == ArtifactType.TRANSCRIPT_JSON,
            )
        )
        .scalars()
        .first()
    )
    if artifact is None:
        return None
    return Path(artifact.path)


def detect_highlights(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    candidates = []

    for segment in segments:
        text = str(segment.get("text") or "").strip()
        if not text:
            continue

        matches = match_keywords(text)
        if not matches:
            continue

        highlight_type = choose_priority_type(matches)
        matched_keywords = [
            keyword for keywords in matches.values() for keyword in keywords
        ]
        score = min(1.0, 0.5 + (0.1 * len(matched_keywords)))
        start, end = build_window(
            start=float(segment.get("start") or 0.0),
            end=float(segment.get("end") or 0.0),
        )
        candidates.append(
            {
                "start": start,
                "end": end,
                "type": highlight_type,
                "score": score,
                "reason": f"Matched keywords: {', '.join(sorted(set(matched_keywords)))}",
                "text": text,
            }
        )

    return merge_nearby_highlights(candidates)


def match_keywords(text: str) -> dict[str, list[str]]:
    normalized_text = normalize_text(text)
    matches: dict[str, list[str]] = {}

    for highlight_type, keywords in KEYWORDS.items():
        for keyword in keywords:
            normalized_keyword = normalize_text(keyword)
            if normalized_keyword in normalized_text:
                matches.setdefault(highlight_type, []).append(keyword)

    return matches


def choose_priority_type(matches: dict[str, list[str]]) -> str:
    return min(
        matches, key=lambda highlight_type: PRIORITY_INDEX.get(highlight_type, 999)
    )


def build_window(*, start: float, end: float) -> tuple[float, float]:
    window_start = max(start - 5.0, 0.0)
    window_end = end + 10.0

    duration = window_end - window_start
    if duration < MIN_HIGHLIGHT_DURATION_SECONDS:
        window_end = window_start + MIN_HIGHLIGHT_DURATION_SECONDS
    elif duration > MAX_HIGHLIGHT_DURATION_SECONDS:
        window_end = window_start + MAX_HIGHLIGHT_DURATION_SECONDS

    return round(window_start, 3), round(window_end, 3)


def merge_nearby_highlights(highlights: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not highlights:
        return []

    sorted_highlights = sorted(highlights, key=lambda highlight: highlight["start"])
    merged = [sorted_highlights[0]]

    for highlight in sorted_highlights[1:]:
        current = merged[-1]
        if highlight["start"] - current["end"] < MERGE_GAP_SECONDS:
            current["end"] = round(
                min(
                    max(current["end"], highlight["end"]),
                    current["start"] + MAX_HIGHLIGHT_DURATION_SECONDS,
                ),
                3,
            )
            current["score"] = max(current["score"], highlight["score"])
            current["text"] = f"{current['text']} {highlight['text']}".strip()
            current["reason"] = merge_reasons(current["reason"], highlight["reason"])
            if PRIORITY_INDEX.get(highlight["type"], 999) < PRIORITY_INDEX.get(
                current["type"], 999
            ):
                current["type"] = highlight["type"]
        else:
            merged.append(highlight)

    return merged


def merge_reasons(first: str, second: str) -> str:
    if first == second:
        return first
    return f"{first}; {second}"


def build_highlights_payload(
    *, video_id: int, highlights: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "video_id": video_id,
        "source": HIGHLIGHT_SOURCE,
        "highlight_count": len(highlights),
        "highlights": highlights,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def normalize_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value.casefold())
    return "".join(
        character for character in normalized if not unicodedata.combining(character)
    )


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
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
    logger.info(
        "Recorded artifact video_id=%s artifact_type=%s path=%s",
        video_id,
        artifact_type.value,
        artifact_path,
    )
    return artifact
