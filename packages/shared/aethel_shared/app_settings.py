from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from aethel_shared.models import AppSetting


@dataclass(frozen=True)
class DefaultSetting:
    key: str
    value: str
    value_type: str = "string"
    is_secret: bool = False


DEFAULT_SETTINGS: tuple[DefaultSetting, ...] = (
    DefaultSetting("AETHEL_INPUT_DIR", "/data/input"),
    DefaultSetting("AETHEL_OUTPUT_DIR", "/data/output"),
    DefaultSetting("AETHEL_WORKDIR", "/data/workdir"),
    DefaultSetting("AETHEL_PROCESSED_DIR", "/data/processed"),
    DefaultSetting("AETHEL_FAILED_DIR", "/data/failed"),
    DefaultSetting("AETHEL_ASSETS_DIR", "/data/assets"),
    DefaultSetting("AETHEL_WORKDIR_CLEANUP_ENABLED", "true", "boolean"),
    DefaultSetting("AETHEL_WORKDIR_KEEP_DEBUG_FILES", "false", "boolean"),
    DefaultSetting("AETHEL_WORKDIR_KEEP_ANALYSIS_JSON", "true", "boolean"),
    DefaultSetting("AETHEL_WORKDIR_KEEP_EDL_JSON", "true", "boolean"),
    DefaultSetting("AETHEL_WORKDIR_CLEANUP_AFTER_SUCCESS", "true", "boolean"),
    DefaultSetting("AETHEL_WORKDIR_CLEANUP_AFTER_FAILURE", "false", "boolean"),
    DefaultSetting("AETHEL_WORKDIR_MAX_AGE_HOURS", "24", "integer"),
    DefaultSetting("AETHEL_AUTORUN", "true", "boolean"),
    DefaultSetting("AETHEL_MAX_ACTIVE_VIDEOS", "1", "integer"),
    DefaultSetting("AETHEL_SHORTS_ENABLED", "true", "boolean"),
    DefaultSetting("AETHEL_SHORTS_PER_VIDEO", "3", "integer"),
    DefaultSetting("AETHEL_SHORTS_MIN_SECONDS", "15", "integer"),
    DefaultSetting("AETHEL_SHORTS_MAX_SECONDS", "90", "integer"),
    DefaultSetting("AETHEL_SHORTS_FORMAT", "9:16"),
    DefaultSetting("AETHEL_LONG_ENABLED", "true", "boolean"),
    DefaultSetting("AETHEL_LONG_MIN_SECONDS", "180", "integer"),
    DefaultSetting("AETHEL_LONG_MAX_SECONDS", "900", "integer"),
    DefaultSetting("AETHEL_LONG_FORMAT", "16:9"),
    DefaultSetting("AETHEL_CAPTIONS_ENABLED", "true", "boolean"),
    DefaultSetting("AETHEL_YOUTUBE_ENABLED", "false", "boolean"),
    DefaultSetting("AETHEL_YOUTUBE_UPLOAD_SUCCESS_COOLDOWN_SECONDS", "7200", "integer"),
    DefaultSetting("AETHEL_YOUTUBE_UPLOAD_ATTEMPT_INTERVAL_SECONDS", "600", "integer"),
    DefaultSetting("AETHEL_YOUTUBE_UPLOAD_INTERVAL_SHORT_SECONDS", "7200", "integer"),
    DefaultSetting("AETHEL_YOUTUBE_UPLOAD_INTERVAL_LONG_SECONDS", "7200", "integer"),
    DefaultSetting("AETHEL_YOUTUBE_UPLOAD_CATCHUP_INTERVAL_SECONDS", "600", "integer"),
    DefaultSetting("AETHEL_YOUTUBE_UPLOAD_CATCHUP_THRESHOLD", "2", "integer"),
    DefaultSetting("AETHEL_YOUTUBE_UPLOAD_LIMIT_RETRY_SECONDS", "600", "integer"),
    DefaultSetting("AETHEL_YOUTUBE_UPLOAD_AS_DRAFT", "true", "boolean"),
    DefaultSetting("AETHEL_YOUTUBE_PRIVACY_STATUS", "unlisted"),
    DefaultSetting("AETHEL_YOUTUBE_CATEGORY_ID", "20", "integer"),
    DefaultSetting(
        "AETHEL_YOUTUBE_CLIENT_SECRETS_FILE",
        "/data/assets/youtube/client_secrets.json",
    ),
    DefaultSetting("AETHEL_YOUTUBE_TOKEN_FILE", "/data/assets/youtube/token.json"),
    DefaultSetting(
        "AETHEL_YOUTUBE_OAUTH_REDIRECT_URI",
        "http://localhost:8000/youtube/oauth/callback",
    ),
    DefaultSetting("AETHEL_TIKTOK_ENABLED", "false", "boolean"),
    DefaultSetting("AETHEL_TIKTOK_UPLOAD_MODE", "draft"),
    DefaultSetting("AETHEL_TIKTOK_SHORTS_ONLY", "true", "boolean"),
    DefaultSetting("AETHEL_LLM_MODE", "hybrid"),
    DefaultSetting("AETHEL_LOCAL_LLM_ENABLED", "true", "boolean"),
    DefaultSetting("AETHEL_LOCAL_LLM_BASE_URL", "http://host.docker.internal:11434"),
    DefaultSetting("AETHEL_LOCAL_LLM_MODEL", "qwen3-coder:30b"),
    DefaultSetting("AETHEL_OPENAI_ENABLED", "true", "boolean"),
    DefaultSetting("AETHEL_OPENAI_MODEL", "gpt-4.1-mini"),
    DefaultSetting("AETHEL_WATCHER_INTERVAL_SECONDS", "30", "integer"),
    DefaultSetting("AETHEL_ACCEPTED_EXTENSIONS", ".mp4,.mov,.mkv,.avi,.webm"),
    DefaultSetting("AETHEL_MAX_RETRIES", "3", "integer"),
    DefaultSetting("AETHEL_LOG_LEVEL", "INFO"),
    DefaultSetting("AETHEL_BRANDING_ENABLED", "true", "boolean"),
    DefaultSetting("AETHEL_DEFAULT_GAME_TAG", "gameplay"),
    DefaultSetting("AETHEL_METADATA_LANGUAGE", "pt-BR"),
    DefaultSetting("AETHEL_METADATA_SOURCE", "rule_based"),
)

PATH_SETTING_KEYS = (
    "AETHEL_INPUT_DIR",
    "AETHEL_OUTPUT_DIR",
    "AETHEL_WORKDIR",
    "AETHEL_PROCESSED_DIR",
    "AETHEL_FAILED_DIR",
    "AETHEL_ASSETS_DIR",
)


def get_all_settings(db: Session) -> list[AppSetting]:
    return list(db.execute(select(AppSetting).order_by(AppSetting.key)).scalars())


def get_setting_by_key(db: Session, key: str) -> AppSetting | None:
    return db.execute(
        select(AppSetting).where(AppSetting.key == key)
    ).scalar_one_or_none()


def update_setting_by_key(
    db: Session,
    key: str,
    value: Any,
    *,
    value_type: str | None = None,
    is_secret: bool | None = None,
) -> AppSetting:
    setting = get_setting_by_key(db, key)
    normalized_value = normalize_value(value)
    inferred_type = value_type or infer_value_type(value)

    if setting is None:
        setting = AppSetting(
            key=key,
            value=normalized_value,
            value_type=inferred_type,
            is_secret=bool(is_secret) if is_secret is not None else False,
        )
        db.add(setting)
    else:
        setting.value = normalized_value
        setting.value_type = inferred_type
        if is_secret is not None:
            setting.is_secret = is_secret

    db.commit()
    db.refresh(setting)
    return setting


def seed_default_settings(db: Session) -> list[AppSetting]:
    seeded: list[AppSetting] = []
    for default in DEFAULT_SETTINGS:
        setting = get_setting_by_key(db, default.key)
        if setting is None:
            setting = AppSetting(
                key=default.key,
                value=default.value,
                value_type=default.value_type,
                is_secret=default.is_secret,
            )
            db.add(setting)
            seeded.append(setting)

    db.commit()
    for setting in seeded:
        db.refresh(setting)
    return seeded


def test_configured_paths(db: Session) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for key in PATH_SETTING_KEYS:
        setting = get_setting_by_key(db, key)
        path_text = setting.value if setting is not None else ""
        results[key] = test_path(path_text, must_exist=key == "AETHEL_INPUT_DIR")
    return results


def test_path(path_text: str, *, must_exist: bool) -> dict[str, Any]:
    path = Path(path_text)
    result: dict[str, Any] = {
        "path": path_text,
        "exists": path.exists(),
        "created": False,
        "readable": False,
        "writable": False,
        "ok": False,
        "error": None,
    }

    try:
        if must_exist and not path.exists():
            raise FileNotFoundError(f"Path does not exist: {path}")
        if not path.exists():
            path.mkdir(parents=True, exist_ok=True)
            result["created"] = True
            result["exists"] = True
        if not path.is_dir():
            raise NotADirectoryError(f"Path is not a directory: {path}")

        next(path.iterdir(), None)
        result["readable"] = True
        probe = path / ".aethel_write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        result["writable"] = True
        result["ok"] = True
    except Exception as exc:
        result["error"] = str(exc)
        result["exists"] = path.exists()

    return result


def normalize_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def infer_value_type(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int) and not isinstance(value, bool):
        return "integer"
    if isinstance(value, float):
        return "float"
    return "string"
