from __future__ import annotations

import logging
import shutil
from pathlib import Path

from aethel_shared.settings import Settings

logger = logging.getLogger(__name__)


def move_source_to_processed(settings: Settings, *, source_path: Path) -> Path | None:
    """Move a finished source video from input to processed."""
    if not source_path.exists():
        logger.warning("Source video not found for archive: %s", source_path)
        return None

    processed_dir = settings.processed_dir
    processed_dir.mkdir(parents=True, exist_ok=True)
    target = processed_dir / source_path.name

    if target.exists():
        stem = source_path.stem
        suffix = source_path.suffix
        counter = 1
        while target.exists():
            target = processed_dir / f"{stem}_{counter}{suffix}"
            counter += 1

    shutil.move(str(source_path), str(target))
    logger.info("Moved source video to processed: %s -> %s", source_path, target)
    return target


def move_source_to_failed(settings: Settings, *, source_path: Path) -> Path | None:
    """Move a failed source video from input to failed."""
    if not source_path.exists():
        return None

    failed_dir = settings.failed_dir
    failed_dir.mkdir(parents=True, exist_ok=True)
    target = failed_dir / source_path.name

    if target.exists():
        stem = source_path.stem
        suffix = source_path.suffix
        counter = 1
        while target.exists():
            target = failed_dir / f"{stem}_{counter}{suffix}"
            counter += 1

    shutil.move(str(source_path), str(target))
    logger.info("Moved source video to failed: %s -> %s", source_path, target)
    return target
