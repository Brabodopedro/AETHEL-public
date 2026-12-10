from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "AETHEL"
    environment: str = "development"
    api_host: str = "0.0.0.0"
    api_port: int = 8000

    database_url: str = "postgresql+psycopg://aethel:aethel@localhost:5432/aethel"
    redis_url: str = "redis://localhost:6379/0"
    rq_default_queue: str = "analysis"
    analysis_queue_name: str = "analysis"
    analysis_job_timeout_seconds: int = 3600
    highlight_queue_name: str = "highlight"
    highlight_job_timeout_seconds: int = 600
    planning_queue_name: str = "planning"
    planning_job_timeout_seconds: int = 600
    render_queue_name: str = "render"
    render_job_timeout_seconds: int = 3600
    quality_queue_name: str = "quality"
    quality_job_timeout_seconds: int = 600
    metadata_queue_name: str = "metadata"
    metadata_job_timeout_seconds: int = 600
    youtube_queue_name: str = "youtube"
    youtube_job_timeout_seconds: int = 3600

    input_dir: Path = Path("storage/input")
    accepted_extensions: str = ".mp4,.mov,.m4v,.avi,.mkv,.webm"
    dedup_by_filename: bool = True
    dedup_by_path: bool = True
    dedup_by_hash: bool = True
    watcher_scan_interval_seconds: float = 5.0
    file_stable_checks: int = 3
    file_stable_interval_seconds: float = 1.0

    output_shorts_dir: Path = Path("storage/output/shorts")
    output_long_dir: Path = Path("storage/output/long")
    workdir: Path = Path("storage/workdir")
    processed_dir: Path = Path("storage/processed")
    failed_dir: Path = Path("storage/failed")
    assets_dir: Path = Path("/data/assets")

    # Workdir cleanup
    workdir_cleanup_enabled: bool = True
    workdir_keep_debug_files: bool = False
    workdir_keep_analysis_json: bool = True
    workdir_keep_edl_json: bool = True
    workdir_cleanup_after_success: bool = True
    workdir_cleanup_after_failure: bool = False
    workdir_max_age_hours: int = 24

    max_active_videos: int = 1

    transcription_enabled: bool = True
    whisper_model: str = "small"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"
    transcription_language: str | None = "pt"

    youtube_upload_enabled: bool = False
    youtube_privacy_status: str = "unlisted"
    youtube_category_id: int = 20
    youtube_upload_success_cooldown_seconds: int = 7200
    youtube_upload_attempt_interval_seconds: int = 600
    youtube_upload_interval_short_seconds: int = 7200
    youtube_upload_interval_long_seconds: int = 7200
    youtube_upload_catchup_interval_seconds: int = 600
    youtube_upload_catchup_threshold: int = 2
    youtube_upload_limit_retry_seconds: int = 600
    youtube_client_secrets_file: Path | None = None
    youtube_token_file: Path | None = None
    youtube_credentials_dir: Path = Path("/data/assets/youtube")
    youtube_oauth_redirect_uri: str = "http://localhost:8000/youtube/oauth/callback"

    shorts_enabled: bool = True
    shorts_per_video: int = 3
    shorts_min_seconds: int = 15
    shorts_max_seconds: int = 180
    shorts_format: str = "9:16"
    long_enabled: bool = True
    long_min_seconds: int = 180
    long_max_seconds: int = 900
    long_format: str = "16:9"
    captions_enabled: bool = True

    # Render quality
    render_video_codec: str = "libx264"
    render_preset: str = "slow"
    render_crf: int = 16
    render_audio_codec: str = "aac"
    render_audio_bitrate: str = "320k"
    render_pix_fmt: str = "yuv420p"
    render_shorts_width: int = 1080
    render_shorts_height: int = 1920
    render_keep_source_fps: bool = True
    render_target_fps: int | None = None
    render_long_keep_source_resolution: bool = True

    # Vertical crop modes
    vertical_crop_default_mode: str = "center"
    vertical_crop_loot_mode: str = "right_focus"
    vertical_crop_right_bias: float = 0.65
    vertical_crop_left_bias: float = 0.35
    vertical_crop_center_bias: float = 0.50

    branding_enabled: bool = True
    default_game_tag: str = "gameplay"
    metadata_language: str = "pt-BR"
    metadata_source: str = "rule_based"

    # Admin / reset
    admin_reset_enabled: bool = True

    # Thumbnail generation
    thumbnail_enabled: bool = True
    thumbnail_width: int = 1280
    thumbnail_height: int = 720
    thumbnail_output_dir: Path = Path("/data/output/completos/thumbnails")

    # Loot / red-item visual detection
    loot_red_item_detection_enabled: bool = True
    loot_right_region_x_start: float = 0.55
    loot_right_region_x_end: float = 1.0
    loot_pre_roll_seconds: float = 8.0
    loot_post_roll_seconds: float = 12.0
    loot_sample_interval_seconds: float = 0.5
    loot_min_confidence: float = 0.60
    loot_vertical_crop_mode: str = "right_focus"
    loot_right_region_y_start: float = 0.10
    loot_right_region_y_end: float = 0.90
    loot_min_red_area_ratio: float = 0.001
    loot_event_merge_seconds: float = 20.0
    loot_min_stable_frames: int = 1
    loot_debug_frames_enabled: bool = False
    loot_debug_frames_dir: Path = Path("/data/workdir/debug/red_item_detection")

    @field_validator(
        "render_target_fps",
        "youtube_client_secrets_file",
        "youtube_token_file",
        mode="before",
    )
    @classmethod
    def empty_str_to_none(cls, v: Any) -> Any:
        if isinstance(v, str) and v.strip() == "":
            return None
        return v

    @property
    def accepted_extension_set(self) -> set[str]:
        extensions = set()
        for extension in self.accepted_extensions.split(","):
            normalized = extension.strip().lower()
            if not normalized:
                continue
            if not normalized.startswith("."):
                normalized = f".{normalized}"
            extensions.add(normalized)
        return extensions

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="AETHEL_",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
