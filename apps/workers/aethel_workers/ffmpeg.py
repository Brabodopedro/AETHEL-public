from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import subprocess
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class FFProbeSummary:
    duration_seconds: float | None
    width: int | None
    height: int | None
    fps: float | None
    video_codec: str | None
    audio_codec: str | None
    has_audio: bool
    has_video: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def run_ffprobe(path: Path) -> tuple[dict[str, Any], FFProbeSummary]:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path}: {result.stderr.strip()}")

    raw = json.loads(result.stdout)
    return raw, summarize_ffprobe(raw)


def extract_audio_wav(input_path: Path, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "ffmpeg",
        "-y",
        "-i",
        str(input_path),
        "-vn",
        "-acodec",
        "pcm_s16le",
        "-ar",
        "16000",
        "-ac",
        "1",
        str(output_path),
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg audio extraction failed for {input_path}: {result.stderr.strip()}")


def summarize_ffprobe(raw: dict[str, Any]) -> FFProbeSummary:
    streams = raw.get("streams", [])
    format_data = raw.get("format", {})

    video_stream = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    audio_stream = next((stream for stream in streams if stream.get("codec_type") == "audio"), None)

    duration_seconds = _parse_float(format_data.get("duration"))
    if duration_seconds is None and video_stream is not None:
        duration_seconds = _parse_float(video_stream.get("duration"))

    return FFProbeSummary(
        duration_seconds=duration_seconds,
        width=_parse_int(video_stream.get("width")) if video_stream else None,
        height=_parse_int(video_stream.get("height")) if video_stream else None,
        fps=_parse_fps(video_stream) if video_stream else None,
        video_codec=video_stream.get("codec_name") if video_stream else None,
        audio_codec=audio_stream.get("codec_name") if audio_stream else None,
        has_audio=audio_stream is not None,
        has_video=video_stream is not None,
    )


def _parse_fps(stream: dict[str, Any]) -> float | None:
    for key in ("avg_frame_rate", "r_frame_rate"):
        value = stream.get(key)
        if not value:
            continue
        fps = _parse_ratio(value)
        if fps is not None and fps > 0:
            return fps
    return None


def _parse_ratio(value: str) -> float | None:
    if "/" not in value:
        return _parse_float(value)

    numerator, denominator = value.split("/", 1)
    numerator_float = _parse_float(numerator)
    denominator_float = _parse_float(denominator)
    if numerator_float is None or denominator_float in (None, 0):
        return None
    return numerator_float / denominator_float


def _parse_float(value: Any) -> float | None:
    if value in (None, "N/A"):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_int(value: Any) -> int | None:
    if value in (None, "N/A"):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
