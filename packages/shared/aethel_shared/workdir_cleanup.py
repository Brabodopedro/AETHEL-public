from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
import shutil
from pathlib import Path
from typing import Iterable, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from aethel_shared.enums import RenderOutputStatus, VideoStatus
from aethel_shared.models import RenderOutput, Video
from aethel_shared.settings import Settings

logger = logging.getLogger(__name__)

CleanupMode = Literal["success_only", "older_than", "all"]

SUCCESS_RENDER_STATUSES: frozenset[RenderOutputStatus] = frozenset(
    {
        RenderOutputStatus.READY_FOR_UPLOAD,
        RenderOutputStatus.UPLOADED_YOUTUBE_PRIVATE,
        RenderOutputStatus.TIKTOK_REQUESTED,
        RenderOutputStatus.TIKTOK_SENT_TO_DRAFT,
    }
)

PROTECTED_DIR_ATTRS: tuple[str, ...] = (
    "input_dir",
    "output_shorts_dir",
    "output_long_dir",
    "processed_dir",
    "failed_dir",
    "assets_dir",
)


@dataclass
class CleanupStats:
    ok: bool = True
    mode: str = ""
    root: str = ""
    paths_cleaned: list[str] = field(default_factory=list)
    files_deleted: int = 0
    dirs_deleted: int = 0
    bytes_freed: int = 0
    files_kept: int = 0
    reason: str = ""

    def merge(self, other: "CleanupStats") -> None:
        self.paths_cleaned.extend(other.paths_cleaned)
        self.files_deleted += other.files_deleted
        self.dirs_deleted += other.dirs_deleted
        self.bytes_freed += other.bytes_freed
        self.files_kept += other.files_kept


def video_workdir(settings: Settings, video_id: int) -> Path:
    return settings.workdir / str(video_id)


def cleanup_after_video_success(
    db: Session,
    *,
    settings: Settings,
    video_id: int,
) -> CleanupStats:
    stats = CleanupStats(
        mode="success_only",
        root=str(settings.workdir),
        reason=f"automatic success cleanup for video_id={video_id}",
    )

    if not settings.workdir_cleanup_enabled:
        stats.reason = "workdir cleanup disabled"
        return stats
    if not settings.workdir_cleanup_after_success:
        stats.reason = "cleanup after success disabled"
        return stats
    if not video_outputs_all_successful(db, video_id):
        stats.reason = f"video_id={video_id} is not fully successful yet"
        return stats

    result = cleanup_job_workdir(
        settings=settings,
        path=video_workdir(settings, video_id),
        reason=stats.reason,
        preserve_small_artifacts=True,
    )
    stats.merge(result)
    return stats


def cleanup_after_video_failure(
    *,
    settings: Settings,
    video_id: int,
) -> CleanupStats:
    stats = CleanupStats(
        mode="failure",
        root=str(settings.workdir),
        reason=f"automatic failure cleanup for video_id={video_id}",
    )
    if not settings.workdir_cleanup_enabled:
        stats.reason = "workdir cleanup disabled"
        return stats
    if not settings.workdir_cleanup_after_failure:
        stats.reason = "cleanup after failure disabled"
        return stats

    result = cleanup_job_workdir(
        settings=settings,
        path=video_workdir(settings, video_id),
        reason=stats.reason,
        preserve_small_artifacts=False,
    )
    stats.merge(result)
    return stats


def cleanup_workdir(
    db: Session,
    *,
    settings: Settings,
    mode: CleanupMode,
    older_than_hours: int | None = None,
) -> CleanupStats:
    root = settings.workdir.resolve()
    stats = CleanupStats(mode=mode, root=str(root))
    assert_safe_workdir(settings)

    if not settings.workdir_cleanup_enabled:
        stats.reason = "workdir cleanup disabled"
        return stats

    if mode == "success_only":
        stats.reason = "manual success_only cleanup"
        for video_id in successful_video_ids(db):
            result = cleanup_job_workdir(
                settings=settings,
                path=video_workdir(settings, video_id),
                reason=stats.reason,
                preserve_small_artifacts=True,
            )
            stats.merge(result)
        log_cleanup_stats(stats)
        return stats

    if mode == "older_than":
        hours = older_than_hours or settings.workdir_max_age_hours
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        stats.reason = f"manual older_than cleanup cutoff_hours={hours}"
        for child in iter_workdir_children(root):
            if is_debug_path(settings, child) and settings.workdir_keep_debug_files:
                stats.files_kept += count_files(child)
                continue
            if path_mtime(child) <= cutoff:
                result = remove_path(child, reason=stats.reason)
                stats.merge(result)
        log_cleanup_stats(stats)
        return stats

    if mode == "all":
        stats.reason = "manual all cleanup"
        for child in iter_workdir_children(root):
            if is_debug_path(settings, child) and settings.workdir_keep_debug_files:
                stats.files_kept += count_files(child)
                continue
            result = remove_path(child, reason=stats.reason)
            stats.merge(result)
        log_cleanup_stats(stats)
        return stats

    raise ValueError(f"Unsupported cleanup mode: {mode}")


def cleanup_job_workdir(
    *,
    settings: Settings,
    path: Path,
    reason: str,
    preserve_small_artifacts: bool,
) -> CleanupStats:
    assert_safe_workdir(settings)
    root = settings.workdir.resolve()
    target = path.resolve()
    assert_inside_workdir(root, target)

    stats = CleanupStats(root=str(root), reason=reason)
    if not target.exists():
        logger.info("Workdir cleanup skipped missing path=%s reason=%s", target, reason)
        return stats

    if not preserve_small_artifacts:
        stats.merge(remove_path(target, reason=reason))
        log_cleanup_stats(stats)
        return stats

    for child in sorted(target.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if not child.exists():
            continue
        if child.is_file():
            if should_keep_file(settings, root, child):
                stats.files_kept += 1
                continue
            size = child.stat().st_size
            child.unlink()
            stats.files_deleted += 1
            stats.bytes_freed += size
            stats.paths_cleaned.append(str(child))
        elif child.is_dir():
            try:
                next(child.iterdir())
                continue
            except StopIteration:
                child.rmdir()
                stats.dirs_deleted += 1

    log_cleanup_stats(stats)
    return stats


def video_outputs_all_successful(db: Session, video_id: int) -> bool:
    outputs = list(
        db.execute(
            select(RenderOutput).where(RenderOutput.video_id == video_id)
        ).scalars()
    )
    return bool(outputs) and all(
        output.status in SUCCESS_RENDER_STATUSES for output in outputs
    )


def successful_video_ids(db: Session) -> list[int]:
    videos = list(
        db.execute(
            select(Video).where(Video.status != VideoStatus.FAILED)
        ).scalars()
    )
    return [
        video.id
        for video in videos
        if video.id is not None and video_outputs_all_successful(db, video.id)
    ]


def should_keep_file(settings: Settings, root: Path, path: Path) -> bool:
    relative = path.resolve().relative_to(root)
    parts = set(relative.parts)
    name = path.name

    if "debug" in parts:
        return settings.workdir_keep_debug_files
    if name == "analysis.json":
        return settings.workdir_keep_analysis_json
    if "edl" in parts and path.suffix.lower() == ".json":
        return settings.workdir_keep_edl_json
    if name == "highlights.json":
        return True
    if "metadata" in parts and path.suffix.lower() == ".json":
        return True
    if "quality" in parts and path.suffix.lower() == ".json":
        return True
    return False


def iter_workdir_children(root: Path) -> Iterable[Path]:
    if not root.exists():
        return ()
    return tuple(root.iterdir())


def remove_path(path: Path, *, reason: str) -> CleanupStats:
    stats = CleanupStats(reason=reason)
    if not path.exists():
        return stats

    if path.is_file():
        size = path.stat().st_size
        path.unlink()
        stats.files_deleted = 1
        stats.bytes_freed = size
        stats.paths_cleaned.append(str(path))
        return stats

    bytes_freed, file_count, dir_count = measure_tree(path)
    shutil.rmtree(path)
    stats.files_deleted = file_count
    stats.dirs_deleted = dir_count + 1
    stats.bytes_freed = bytes_freed
    stats.paths_cleaned.append(str(path))
    return stats


def measure_tree(path: Path) -> tuple[int, int, int]:
    bytes_total = 0
    file_count = 0
    dir_count = 0
    for child in path.rglob("*"):
        if child.is_file():
            file_count += 1
            bytes_total += child.stat().st_size
        elif child.is_dir():
            dir_count += 1
    return bytes_total, file_count, dir_count


def count_files(path: Path) -> int:
    if path.is_file():
        return 1
    if not path.exists():
        return 0
    return sum(1 for child in path.rglob("*") if child.is_file())


def path_mtime(path: Path) -> datetime:
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)


def is_debug_path(settings: Settings, path: Path) -> bool:
    try:
        path.resolve().relative_to(settings.workdir.resolve() / "debug")
        return True
    except ValueError:
        return False


def assert_safe_workdir(settings: Settings) -> None:
    root = settings.workdir.resolve()
    if len(root.parts) < 3:
        raise ValueError(f"Workdir path '{root}' is too shallow to clean safely.")
    if root in protected_dirs(settings):
        raise ValueError(f"Workdir path '{root}' matches a protected data directory.")


def protected_dirs(settings: Settings) -> frozenset[Path]:
    paths = {getattr(settings, attr).resolve() for attr in PROTECTED_DIR_ATTRS}
    paths.add(settings.thumbnail_output_dir.resolve())
    return frozenset(paths)


def assert_inside_workdir(root: Path, target: Path) -> None:
    if target == root:
        raise ValueError("Refusing to clean the workdir root directly.")
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Refusing to clean path outside workdir: {target}") from exc


def log_cleanup_stats(stats: CleanupStats) -> None:
    logger.info(
        "Workdir cleanup complete root=%s paths_cleaned=%s files_deleted=%d "
        "bytes_freed=%d files_kept=%d dirs_deleted=%d reason=%s",
        stats.root,
        stats.paths_cleaned,
        stats.files_deleted,
        stats.bytes_freed,
        stats.files_kept,
        stats.dirs_deleted,
        stats.reason,
    )
