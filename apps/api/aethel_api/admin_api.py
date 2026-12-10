from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from redis import Redis
from rq import Queue
from sqlalchemy import text
from sqlalchemy.orm import Session

from aethel_api.redis import get_redis_client
from aethel_shared.database import get_db
from aethel_shared.settings import Settings, get_settings
from aethel_shared.workdir_cleanup import cleanup_workdir

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])

_QUEUE_NAMES = [
    "analysis",
    "highlight",
    "planning",
    "render",
    "quality",
    "metadata",
    "youtube",
]


class ResetRequest(BaseModel):
    clear_database: bool = True
    reset_sequences: bool = True
    clear_redis: bool = True
    clear_shorts: bool = True
    clear_completos: bool = True
    clear_workdir: bool = True
    clear_processed: bool = True
    clear_failed: bool = False
    move_processed_back_to_input: bool = True
    confirmation: str


class TablesCleared(BaseModel):
    videos: int = 0
    render_outputs: int = 0
    video_artifacts: int = 0


class FilesDeletedDetail(BaseModel):
    shorts: int = 0
    completos: int = 0
    workdir: int = 0
    processed: int = 0
    failed: int = 0


class ResetResponse(BaseModel):
    ok: bool
    tables_cleared: TablesCleared
    sequences_reset: bool
    redis_cleared: bool
    files_deleted: FilesDeletedDetail
    processed_moved_back_to_input: int


class CleanupWorkdirRequest(BaseModel):
    mode: str
    older_than_hours: int = 24
    confirmation: str


class CleanupWorkdirResponse(BaseModel):
    ok: bool
    mode: str
    root: str
    paths_cleaned: list[str]
    files_deleted: int
    dirs_deleted: int
    bytes_freed: int
    files_kept: int
    reason: str


def _allowed_reset_dirs(settings: Settings) -> frozenset[Path]:
    """Return the set of directories that may be wiped during a reset."""
    return frozenset(
        {
            settings.output_shorts_dir.resolve(),
            settings.output_long_dir.resolve(),
            settings.workdir.resolve(),
            settings.processed_dir.resolve(),
            settings.failed_dir.resolve(),
        }
    )


def _safe_clear_directory(path: Path, allowed: frozenset[Path]) -> int:
    """
    Delete all children inside *path*.
    Raises ValueError if *path* is not in *allowed* or is suspiciously shallow.
    Returns the number of top-level items removed.
    """
    resolved = path.resolve()

    if resolved not in allowed:
        raise ValueError(
            f"Directory '{resolved}' is not in the allowed reset list. "
            "Refusing to delete."
        )

    # Extra depth guard — never delete something shallower than /a/b/c
    if len(resolved.parts) < 3:
        raise ValueError(f"Path '{resolved}' is too shallow to delete safely.")

    if not resolved.exists():
        logger.info("Reset: directory does not exist, skipping: %s", resolved)
        return 0

    count = 0
    for child in list(resolved.iterdir()):
        try:
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
            count += 1
        except Exception:
            logger.exception("Reset: failed to remove %s", child)

    logger.info("Reset: cleared %d items from %s", count, resolved)
    return count


def _move_processed_to_input(settings: Settings) -> int:
    src = settings.processed_dir.resolve()
    dst = settings.input_dir.resolve()

    if not src.exists():
        return 0

    dst.mkdir(parents=True, exist_ok=True)
    moved = 0
    for item in list(src.iterdir()):
        try:
            target = dst / item.name
            if target.exists():
                logger.warning(
                    "Reset: skipping %s — already exists in input", item.name
                )
                continue
            item.rename(target)
            moved += 1
        except Exception:
            logger.exception("Reset: failed to move %s to input", item)

    logger.info("Reset: moved %d files from processed to input", moved)
    return moved


@router.post("/reset-processing-state", response_model=ResetResponse)
def reset_processing_state(
    request: ResetRequest,
    db: Session = Depends(get_db),
) -> ResetResponse:
    """
    Destructive reset endpoint.
    Deletes DB records, clears Redis queues, and wipes output/workdir folders.
    Requires ``confirmation: "RESET"`` in the request body.
    """
    if request.confirmation != "RESET":
        raise HTTPException(
            status_code=400,
            detail='confirmation must be exactly "RESET"',
        )

    settings = get_settings()

    if not settings.admin_reset_enabled:
        raise HTTPException(
            status_code=403,
            detail="Admin reset is disabled (AETHEL_ADMIN_RESET_ENABLED=false)",
        )

    logger.warning(
        "RESET initiated: clear_db=%s reset_sequences=%s clear_redis=%s clear_shorts=%s "
        "clear_completos=%s clear_workdir=%s clear_processed=%s clear_failed=%s move_processed=%s",
        request.clear_database,
        request.reset_sequences,
        request.clear_redis,
        request.clear_shorts,
        request.clear_completos,
        request.clear_workdir,
        request.clear_processed,
        request.clear_failed,
        request.move_processed_back_to_input,
    )

    reset_sequences = request.reset_sequences
    if request.clear_database:
        reset_sequences = True

    tables_cleared = TablesCleared()
    sequences_reset = False
    if request.clear_database:
        tables_cleared = TablesCleared(
            videos=db.execute(text("SELECT COUNT(*) FROM videos")).scalar() or 0,
            render_outputs=db.execute(
                text("SELECT COUNT(*) FROM render_outputs")
            ).scalar()
            or 0,
            video_artifacts=db.execute(
                text("SELECT COUNT(*) FROM video_artifacts")
            ).scalar()
            or 0,
        )
        if reset_sequences:
            db.execute(
                text(
                    "TRUNCATE TABLE render_outputs, video_artifacts, videos "
                    "RESTART IDENTITY CASCADE"
                )
            )
            sequences_reset = True
            logger.warning(
                "Reset: TRUNCATE with RESTART IDENTITY — "
                "videos=%d render_outputs=%d video_artifacts=%d",
                tables_cleared.videos,
                tables_cleared.render_outputs,
                tables_cleared.video_artifacts,
            )
        else:
            db.execute(
                text("TRUNCATE TABLE render_outputs, video_artifacts, videos CASCADE")
            )
            logger.warning(
                "Reset: TRUNCATE (sequences kept) — "
                "videos=%d render_outputs=%d video_artifacts=%d",
                tables_cleared.videos,
                tables_cleared.render_outputs,
                tables_cleared.video_artifacts,
            )
        db.commit()

    redis_cleared = False
    if request.clear_redis:
        try:
            redis: Redis = get_redis_client()
            for queue_name in _QUEUE_NAMES:
                q = Queue(queue_name, connection=redis)
                q.empty()
                # Also clear failed job registry
                from rq.registry import FailedJobRegistry, StartedJobRegistry

                FailedJobRegistry(queue_name, redis).cleanup()
                StartedJobRegistry(queue_name, redis).cleanup()
            redis_cleared = True
            logger.warning("Reset: cleared Redis queues: %s", _QUEUE_NAMES)
        except Exception:
            logger.exception("Reset: failed to clear Redis queues")

    allowed = _allowed_reset_dirs(settings)
    deleted = FilesDeletedDetail()

    def _try_clear(label: str, path: Path) -> int:
        try:
            return _safe_clear_directory(path, allowed)
        except Exception as exc:
            logger.exception("Reset: failed to clear %s at %s", label, path)
            raise HTTPException(
                status_code=500,
                detail=f"Falha ao limpar {label} ({path}): {exc}",
            ) from exc

    if request.clear_shorts:
        deleted.shorts = _try_clear("shorts", settings.output_shorts_dir)

    if request.clear_completos:
        deleted.completos = _try_clear("completos", settings.output_long_dir)
        # Also clear the thumbnails subdirectory
        try:
            if settings.thumbnail_output_dir.resolve().exists():
                for child in list(settings.thumbnail_output_dir.resolve().iterdir()):
                    if child.is_file():
                        child.unlink()
        except Exception:
            logger.exception("Reset: failed to clear thumbnail directory")

    if request.clear_workdir:
        deleted.workdir = _try_clear("workdir", settings.workdir)

    processed_moved = 0
    if request.move_processed_back_to_input:
        processed_moved = _move_processed_to_input(settings)

    if request.clear_processed:
        deleted.processed = _try_clear("processed", settings.processed_dir)

    if request.clear_failed:
        deleted.failed = _try_clear("failed", settings.failed_dir)

    logger.warning(
        "Reset complete: videos=%d render_outputs=%d video_artifacts=%d "
        "sequences_reset=%s redis=%s shorts=%d completos=%d workdir=%d "
        "failed=%d processed=%d processed_moved=%d",
        tables_cleared.videos,
        tables_cleared.render_outputs,
        tables_cleared.video_artifacts,
        sequences_reset,
        redis_cleared,
        deleted.shorts,
        deleted.completos,
        deleted.workdir,
        deleted.failed,
        deleted.processed,
        processed_moved,
    )

    return ResetResponse(
        ok=True,
        tables_cleared=tables_cleared,
        sequences_reset=sequences_reset,
        redis_cleared=redis_cleared,
        files_deleted=deleted,
        processed_moved_back_to_input=processed_moved,
    )


@router.post("/cleanup-workdir", response_model=CleanupWorkdirResponse)
def cleanup_workdir_endpoint(
    request: CleanupWorkdirRequest,
    db: Session = Depends(get_db),
) -> CleanupWorkdirResponse:
    if request.confirmation != "CLEAN_WORKDIR":
        raise HTTPException(
            status_code=400,
            detail='confirmation must be exactly "CLEAN_WORKDIR"',
        )

    if request.mode not in {"success_only", "older_than", "all"}:
        raise HTTPException(
            status_code=422,
            detail='mode must be one of "success_only", "older_than", or "all"',
        )

    if request.older_than_hours < 1:
        raise HTTPException(
            status_code=422,
            detail="older_than_hours must be at least 1",
        )

    settings = get_settings()
    try:
        stats = cleanup_workdir(
            db,
            settings=settings,
            mode=request.mode,  # type: ignore[arg-type]
            older_than_hours=request.older_than_hours,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    logger.warning(
        "Manual workdir cleanup complete mode=%s root=%s files_deleted=%d "
        "bytes_freed=%d files_kept=%d reason=%s",
        stats.mode,
        stats.root,
        stats.files_deleted,
        stats.bytes_freed,
        stats.files_kept,
        stats.reason,
    )
    return CleanupWorkdirResponse(
        ok=stats.ok,
        mode=stats.mode,
        root=stats.root,
        paths_cleaned=stats.paths_cleaned,
        files_deleted=stats.files_deleted,
        dirs_deleted=stats.dirs_deleted,
        bytes_freed=stats.bytes_freed,
        files_kept=stats.files_kept,
        reason=stats.reason,
    )
