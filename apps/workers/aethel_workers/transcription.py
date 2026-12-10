from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
import json
import logging
from pathlib import Path
from typing import Any

from aethel_shared.settings import Settings


logger = logging.getLogger(__name__)


def transcribe_audio(
    *,
    video_id: int,
    audio_path: Path,
    transcript_path: Path,
    settings: Settings,
) -> dict[str, Any]:
    model = get_whisper_model(
        settings.whisper_model,
        settings.whisper_device,
        settings.whisper_compute_type,
    )
    language = settings.transcription_language or None

    logger.info(
        "Starting transcription video_id=%s model=%s device=%s compute_type=%s language=%s",
        video_id,
        settings.whisper_model,
        settings.whisper_device,
        settings.whisper_compute_type,
        language or "auto",
    )
    segments_iter, info = model.transcribe(str(audio_path), language=language)
    segments = [
        {
            "start": float(segment.start),
            "end": float(segment.end),
            "text": segment.text.strip(),
        }
        for segment in segments_iter
    ]

    payload = {
        "video_id": video_id,
        "language": info.language or language,
        "duration_seconds": float(info.duration or 0.0),
        "segments": segments,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    transcript_path.parent.mkdir(parents=True, exist_ok=True)
    transcript_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    logger.info(
        "Saved transcript video_id=%s path=%s segments=%s",
        video_id,
        transcript_path,
        len(segments),
    )
    return payload


@lru_cache(maxsize=4)
def get_whisper_model(model_name: str, device: str, compute_type: str):
    from faster_whisper import WhisperModel

    logger.info(
        "Loading faster-whisper model=%s device=%s compute_type=%s",
        model_name,
        device,
        compute_type,
    )
    return WhisperModel(model_name, device=device, compute_type=compute_type)
