from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import random
import re
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from aethel_shared.app_settings import get_setting_by_key
from aethel_shared.database import SessionLocal
from aethel_shared.enums import ArtifactType, OutputType, RenderOutputStatus
from aethel_shared.models import RenderOutput, Video, VideoArtifact
from aethel_shared.pipeline_control import defer_job_if_paused
from aethel_shared.queue import get_metadata_queue
from aethel_shared.settings import get_settings
from aethel_shared.workdir_cleanup import cleanup_after_video_success

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Known game keywords → hashtag tag (without #)
# ---------------------------------------------------------------------------
_GAME_KEYWORDS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"free.?fire", re.IGNORECASE), "freefire"),
    (re.compile(r"warzone", re.IGNORECASE), "warzone"),
    (re.compile(r"fortnite", re.IGNORECASE), "fortnite"),
    (re.compile(r"valorant", re.IGNORECASE), "valorant"),
    (re.compile(r"minecraft", re.IGNORECASE), "minecraft"),
    (re.compile(r"\bgta\b|grand.?theft.?auto", re.IGNORECASE), "gta"),
    (re.compile(r"roblox", re.IGNORECASE), "roblox"),
    (re.compile(r"\bcs2\b|csgo|counter.?strike", re.IGNORECASE), "cs2"),
    (re.compile(r"\bpubg\b|playerunknown", re.IGNORECASE), "pubg"),
    (re.compile(r"\bcod\b|call.?of.?duty", re.IGNORECASE), "callofduty"),
]

_SHORT_HOOKS = [
    "INSANO",
    "NÃO ACREDITEI",
    "OLHA ISSO",
    "QUE JOGADA",
    "DEU MUITO BOM",
    "MOMENTO PERFEITO",
]

# Phrases used for highlight-type-specific title construction.
# Multiple variants per type — one is picked at random.
_HIGHLIGHT_PHRASES: dict[str, list[tuple[str, str]]] = {
    "KILL": [
        ("OLHA ESSE TIRO NO MEIO DA TROCAÇÃO!", "Eliminação perfeita na gameplay"),
        ("QUE ELIMINAÇÃO ÉPICA!", "Derrubei o inimigo no momento certo"),
        ("NÃO ACREDITEI NO QUE ACONTECEU", "Esse kill foi insano"),
    ],
    "LOOT": [
        ("OLHA O QUE EU ACHEI NO LOOT!", "Melhor loot da partida"),
        ("QUE DROP INCRÍVEL", "Loot épico encontrado na partida"),
    ],
    "RED_ITEM_LOOT": [
        ("ACHEI UM ITEM VERMELHO NO MEIO DA PARTIDA!", "Item raro encontrado no loot"),
        ("ITEM VERMELHO! NÃO ACREDITEI!", "Raridade encontrada durante a gameplay"),
        ("OLHA O QUE EU ACHEI NO LOOT!", "Item vermelho raro encontrado"),
    ],
    "VICTORY": [
        ("GANHAMOS! QUE PARTIDA ÉPICA!", "Vitória incrível com os melhores momentos"),
        ("DEU BOM, VENCEMOS!", "Vitória épica nessa gameplay"),
    ],
    "DANGER": [
        ("ENCONTREI O INIMIGO E TIVE QUE REAGIR RÁPIDO", "Rush do inimigo na hora H"),
        ("QUASE MORRI NESSA JOGADA!", "Situação perigosa na partida"),
    ],
    "HIGH_ACTION": [
        ("MUITA AÇÃO NESSA PARTE!", "Trocação épica na gameplay"),
        ("QUE CENA DE AÇÃO!", "Momento épico de gameplay"),
    ],
    "REACTION": [
        ("OLHA A MINHA REAÇÃO!", "Momento incrível de reação"),
        ("NÃO ESPERAVA ISSO!", "Reação ao vivo na gameplay"),
    ],
    "FUNNY": [
        ("QUE CENA MAIS ENGRAÇADA!", "Momento hilário da gameplay"),
        ("ISSO NÃO DEVIA TER ACONTECIDO!", "Cena cômica durante a partida"),
    ],
    "FAILURE": [
        ("DEU ERRADO!", "Fail épico durante a gameplay"),
        ("OLHA ESSE FAIL!", "Não acreditei que errei assim"),
    ],
    "ENDING": [
        ("ASSIM TERMINOU A PARTIDA!", "Final épico da gameplay"),
    ],
    "GENERAL_MOMENT": [
        ("OLHA ESSE MOMENTO!", "Momento marcante da gameplay"),
    ],
}

# Optional richer descriptions per type (used in short video description)
_HIGHLIGHT_DESCRIPTIONS: dict[str, str] = {
    "RED_ITEM_LOOT": (
        "Durante a gameplay, apareceu um item vermelho no loot e eu consegui "
        "mostrar o momento completo."
    ),
    "KILL": "Momento de eliminação épica durante a partida. Confira esse clipe incrível!",
    "DANGER": (
        "Situação de perigo durante a partida. "
        "Confira como reagi a esse momento."
    ),
    "VICTORY": "Vitória incrível! Confira os melhores momentos dessa gameplay.",
    "LOOT": "Encontrei um loot incrível nessa parte da partida. Confira!",
    "HIGH_ACTION": "Muita ação nesse momento! Confira a jogada completa.",
    "FUNNY": "Cena hilária aconteceu durante a gameplay. Você precisa ver isso!",
}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def generate_metadata(render_output_id: int) -> None:
    logger.info(
        "Starting metadata generation for render_output_id=%s", render_output_id
    )

    with SessionLocal() as db:
        if defer_job_if_paused(
            db,
            get_metadata_queue(),
            generate_metadata,
            render_output_id,
        ):
            return

    with SessionLocal() as db:
        render_output_row = db.get(RenderOutput, render_output_id)
        if render_output_row is None:
            logger.error(
                "Metadata job received unknown render_output_id=%s", render_output_id
            )
            return

        video = db.get(Video, render_output_row.video_id)
        if video is None:
            logger.error(
                "Metadata job received render_output_id=%s with missing video",
                render_output_id,
            )
            return

        render_output_row.status = RenderOutputStatus.GENERATING_METADATA
        render_output_row.error_message = None
        db.commit()
        logger.info(
            "Render output %s marked as GENERATING_METADATA for video %s",
            render_output_id,
            video.id,
        )

        try:
            ctx = _load_context(db, render_output_row, video)
            meta = _generate_rule_based(render_output_row, video, ctx, db)

            meta_path = _write_metadata(meta, video.id, render_output_id)
            _record_metadata_artifact(db, video_id=video.id, path=meta_path)

            render_output_row.title = meta["title"]
            render_output_row.description = meta["description"]
            render_output_row.hashtags_json = meta["hashtags"]
            render_output_row.tags_json = meta["tags"]
            render_output_row.metadata_source = meta["source"]
            render_output_row.status = RenderOutputStatus.READY_FOR_UPLOAD
            render_output_row.error_message = None
            db.commit()

            logger.info(
                "Metadata generated for render_output_id=%s title=%r",
                render_output_id,
                meta["title"],
            )

            from aethel_workers.youtube_upload import (  # noqa: PLC0415
                enqueue_youtube_upload_if_enabled,
            )

            enqueue_youtube_upload_if_enabled(db, render_output_id)

            cleanup_stats = cleanup_after_video_success(
                db,
                settings=get_settings(),
                video_id=video.id,
            )
            if cleanup_stats.paths_cleaned:
                logger.info(
                    "Workdir cleanup after metadata success video_id=%s "
                    "files_deleted=%d bytes_freed=%d files_kept=%d",
                    video.id,
                    cleanup_stats.files_deleted,
                    cleanup_stats.bytes_freed,
                    cleanup_stats.files_kept,
                )

        except Exception as exc:
            db.rollback()
            render_output_row = db.get(RenderOutput, render_output_id)
            if render_output_row is not None:
                render_output_row.status = RenderOutputStatus.FAILED
                render_output_row.error_message = str(exc)[:4000]
                db.commit()
            logger.exception(
                "Metadata generation failed for render_output_id=%s", render_output_id
            )


# ---------------------------------------------------------------------------
# Context loading
# ---------------------------------------------------------------------------


def _load_context(
    db: Session,
    render_output_row: RenderOutput,
    video: Video,
) -> dict[str, Any]:
    """Load all available artifact data to inform metadata generation."""
    ctx: dict[str, Any] = {
        "analysis": None,
        "transcript": None,
        "highlights": None,
        "edl": None,
        "quality_report": None,
    }

    # Load analysis.json
    analysis_row = _find_artifact(db, video.id, ArtifactType.ANALYSIS_JSON)
    if analysis_row:
        ctx["analysis"] = _safe_read_json(Path(analysis_row.path))

    # Load transcript.json
    transcript_row = _find_artifact(db, video.id, ArtifactType.TRANSCRIPT_JSON)
    if transcript_row:
        ctx["transcript"] = _safe_read_json(Path(transcript_row.path))

    # Load highlights.json
    highlights_row = _find_artifact(db, video.id, ArtifactType.HIGHLIGHTS_JSON)
    if highlights_row:
        ctx["highlights"] = _safe_read_json(Path(highlights_row.path))

    # Load EDL — path is stored directly on render_output_row
    if render_output_row.edl_path:
        ctx["edl"] = _safe_read_json(Path(render_output_row.edl_path))

    # Load quality_report.json — try standard path first, then artifact table
    settings = get_settings()
    quality_path = (
        settings.workdir
        / str(video.id)
        / "quality"
        / f"{render_output_row.id}_quality_report.json"
    )
    if quality_path.exists():
        ctx["quality_report"] = _safe_read_json(quality_path)
    else:
        quality_row = _find_artifact(db, video.id, ArtifactType.QUALITY_REPORT_JSON)
        if quality_row:
            ctx["quality_report"] = _safe_read_json(Path(quality_row.path))

    return ctx


def _find_artifact(
    db: Session, video_id: int, artifact_type: ArtifactType
) -> VideoArtifact | None:
    return db.execute(
        select(VideoArtifact)
        .where(
            VideoArtifact.video_id == video_id,
            VideoArtifact.artifact_type == artifact_type,
        )
        .order_by(VideoArtifact.id.desc())
        .limit(1)
    ).scalar_one_or_none()


def _safe_read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Rule-based metadata generation
# ---------------------------------------------------------------------------


def _generate_rule_based(
    render_output_row: RenderOutput,
    video: Video,
    ctx: dict[str, Any],
    db: Session,
) -> dict[str, Any]:
    settings = get_settings()

    def _bool_setting(key: str, fallback: bool) -> bool:
        row = get_setting_by_key(db, key)
        if row is not None:
            return row.value.strip().lower() in ("true", "1", "yes")
        return fallback

    def _str_setting(key: str, fallback: str) -> str:
        row = get_setting_by_key(db, key)
        return row.value.strip() if row is not None else fallback

    branding_enabled = _bool_setting(
        "AETHEL_BRANDING_ENABLED", settings.branding_enabled
    )
    default_game_tag = _str_setting(
        "AETHEL_DEFAULT_GAME_TAG", settings.default_game_tag
    )
    language = _str_setting("AETHEL_METADATA_LANGUAGE", settings.metadata_language)
    metadata_source = _str_setting("AETHEL_METADATA_SOURCE", settings.metadata_source)

    output_type = render_output_row.output_type
    filename = video.filename or ""

    # Build corpus for game detection: filename + transcript + EDL metadata + highlights text
    search_corpus = filename
    if ctx["transcript"]:
        segments = ctx["transcript"].get("segments") or []
        search_corpus += " " + " ".join(str(s.get("text", "")) for s in segments[:30])
    if ctx["edl"]:
        edl_text = json.dumps(ctx["edl"])
        search_corpus += " " + edl_text[:2000]
    if ctx["highlights"]:
        highlights_text = json.dumps(ctx["highlights"])
        search_corpus += " " + highlights_text[:2000]

    detected_game_tag = _detect_game_tag(search_corpus)
    game_hashtag = f"#{detected_game_tag}" if detected_game_tag else None

    # Extract highlight type (KILL / LOOT / VICTORY / DANGER / …)
    # EDL segments take priority so we get the type for this specific short
    highlight_type = _extract_highlight_type(
        ctx.get("highlights"), render_output_row, edl_data=ctx.get("edl")
    )

    if output_type == OutputType.SHORT:
        title, description, hashtags, tags = _build_short_metadata(
            video=video,
            highlight_type=highlight_type,
            game_hashtag=game_hashtag,
            default_game_tag=default_game_tag,
            branding_enabled=branding_enabled,
        )
    else:
        title, description, hashtags, tags = _build_long_metadata(
            video=video,
            game_hashtag=game_hashtag,
            default_game_tag=default_game_tag,
            branding_enabled=branding_enabled,
        )

    return {
        "render_output_id": render_output_row.id,
        "video_id": video.id,
        "output_type": output_type.value,
        "title": title,
        "description": description,
        "hashtags": hashtags,
        "tags": tags,
        "language": language,
        "category": "Gaming",
        "visibility": "private",
        "platform_targets": ["youtube"],
        "source": metadata_source,
        "created_at": datetime.now(tz=timezone.utc).isoformat(),
    }


def _detect_game_tag(text: str) -> str | None:
    for pattern, tag in _GAME_KEYWORDS:
        if pattern.search(text):
            return tag
    return None


def _extract_highlight_type(
    highlights_data: dict[str, Any] | None,
    render_output_row: RenderOutput,
    edl_data: dict[str, Any] | None = None,
) -> str | None:
    """Return the raw highlight type (e.g. 'KILL', 'LOOT', 'VICTORY', 'DANGER').

    Priority: EDL segment type for this specific short > highlights list.
    """
    if render_output_row.output_type != OutputType.SHORT:
        return None
    # 1. EDL segments hold the type chosen by the planner for this specific short
    if edl_data:
        for seg in (edl_data.get("segments") or []):
            ht = seg.get("highlight_type") or seg.get("type")
            if ht:
                return str(ht).upper()
    # 2. Fallback: first highlight in highlights.json
    if highlights_data:
        for h in (highlights_data.get("highlights") or []):
            raw = h.get("type") or h.get("highlight_type") or h.get("label")
            if raw:
                return str(raw).upper()
    return None


def _build_short_metadata(
    *,
    video: Video,
    highlight_type: str | None,
    game_hashtag: str | None,
    default_game_tag: str,
    branding_enabled: bool,
) -> tuple[str, str, list[str], list[str]]:
    filename_stem = Path(video.filename or "video").stem

    # Title: use type-specific hook+subject when available, else random hook + filename
    if highlight_type and highlight_type in _HIGHLIGHT_PHRASES:
        hook, subject = random.choice(_HIGHLIGHT_PHRASES[highlight_type])
    elif highlight_type:
        hook = random.choice(_SHORT_HOOKS)
        subject = highlight_type.replace("_", " ").title()
    else:
        hook = random.choice(_SHORT_HOOKS)
        subject = (
            _clean_filename_for_title(filename_stem) or "MOMENTO INSANO DA GAMEPLAY"
        )

    raw_title = f"{hook} | {subject}" if subject else "MOMENTO INSANO DA GAMEPLAY"
    title = raw_title[:80]
    if not title:
        title = "MOMENTO INSANO DA GAMEPLAY"

    # Hashtags — max 8; always include base set
    base_hashtags: list[str] = ["#shorts", "#gameplay", "#games", "#aethel"]
    extra: list[str] = [game_hashtag] if game_hashtag else []
    hashtags = (base_hashtags + extra)[:8]

    # Tags — no #, max 15
    base_tags: list[str] = [
        "shorts",
        "gameplay",
        "games",
        "aethel",
        "melhores momentos",
    ]
    if default_game_tag and default_game_tag not in base_tags:
        base_tags.append(default_game_tag)
    if game_hashtag:
        raw_game = game_hashtag.lstrip("#")
        if raw_game not in base_tags:
            base_tags.append(raw_game)
    tags = base_tags[:15]

    # Description
    type_description = (
        _HIGHLIGHT_DESCRIPTIONS.get(highlight_type) if highlight_type else None
    )
    short_subject = subject if subject else "gameplay"
    summary = (
        type_description
        if type_description
        else f"Clipe de gameplay: {short_subject}. Confira este momento incrível!"
    )
    if branding_enabled:
        summary += " Editado automaticamente pelo AETHEL."
    hashtag_block = " ".join(hashtags)
    description = f"{summary}\n\n{hashtag_block}"
    description = description[:1000]

    return title, description, hashtags, tags


def _build_long_metadata(
    *,
    video: Video,
    game_hashtag: str | None,
    default_game_tag: str,
    branding_enabled: bool,
) -> tuple[str, str, list[str], list[str]]:
    filename_stem = Path(video.filename or "video").stem
    subject = _clean_filename_for_title(filename_stem)

    if subject:
        raw_title = f"Resumo da partida | {subject}"
    else:
        raw_title = "Resumo da partida com os melhores momentos"
    title = raw_title[:100]
    if not title:
        title = "Resumo da partida com os melhores momentos"

    # Hashtags — max 8
    base_hashtags: list[str] = ["#gameplay", "#games", "#resumodojogo", "#aethel"]
    extra: list[str] = [game_hashtag] if game_hashtag else []
    hashtags = (base_hashtags + extra)[:8]

    # Tags — no #, max 15
    base_tags: list[str] = [
        "gameplay",
        "games",
        "resumodojogo",
        "aethel",
        "melhores momentos",
        "gameplay completa",
        "resumo da partida",
    ]
    if default_game_tag and default_game_tag not in base_tags:
        base_tags.append(default_game_tag)
    if game_hashtag:
        raw_game = game_hashtag.lstrip("#")
        if raw_game not in base_tags:
            base_tags.append(raw_game)
    tags = base_tags[:15]

    # Description
    summary = (
        f"Resumo completo da partida com os melhores momentos de gameplay. {subject}."
        if subject
        else "Resumo da partida com os melhores momentos de gameplay."
    )
    if branding_enabled:
        summary += " Editado automaticamente pelo AETHEL."
    hashtag_block = " ".join(hashtags)
    description = f"{summary}\n\n{hashtag_block}"
    description = description[:1000]

    return title, description, hashtags, tags


def _clean_filename_for_title(stem: str) -> str:
    """Convert a filename stem to a human-readable title fragment."""
    cleaned = re.sub(r"[_\-\.]+", " ", stem)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned.title()


# ---------------------------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------------------------


def _write_metadata(meta: dict[str, Any], video_id: int, render_output_id: int) -> Path:
    settings = get_settings()
    meta_dir = settings.workdir / str(video_id) / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    meta_path = meta_dir / f"{render_output_id}_metadata.json"
    meta_path.write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    logger.info(
        "Metadata written for render_output_id=%s path=%s", render_output_id, meta_path
    )
    return meta_path


def _record_metadata_artifact(
    db: Session, *, video_id: int, path: Path
) -> VideoArtifact:
    artifact_path = str(path.resolve())
    existing = db.execute(
        select(VideoArtifact).where(
            VideoArtifact.video_id == video_id,
            VideoArtifact.artifact_type == ArtifactType.METADATA_JSON,
            VideoArtifact.path == artifact_path,
        )
    ).scalar_one_or_none()

    if existing is None:
        artifact = VideoArtifact(
            video_id=video_id,
            artifact_type=ArtifactType.METADATA_JSON,
            path=artifact_path,
        )
        db.add(artifact)
    else:
        artifact = existing

    db.commit()
    db.refresh(artifact)
    logger.info(
        "Recorded METADATA_JSON artifact video_id=%s path=%s", video_id, artifact_path
    )
    return artifact
