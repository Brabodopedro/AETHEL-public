from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from aethel_shared.app_settings import get_setting_by_key, update_setting_by_key
from aethel_shared.database import get_db
from aethel_shared.settings import get_settings
from aethel_shared.youtube_auth import (
    OAUTH_STATE,
    connection_status,
    delete_token,
    exchange_code_for_token,
    get_authorization_url,
    get_channel_info,
    token_present,
    write_client_secrets,
)

router = APIRouter(prefix="/youtube", tags=["youtube"])


class YouTubeCredentialsRequest(BaseModel):
    client_id: str = Field(min_length=10)
    client_secret: str = Field(min_length=10)


class YouTubeStatusResponse(BaseModel):
    configured: bool
    connected: bool
    client_secrets_present: bool
    token_present: bool
    channel_title: str | None = None
    channel_id: str | None = None
    redirect_uri: str
    client_secrets_path: str
    token_path: str
    upload_enabled: bool
    privacy_status: str
    connection_error: str | None = None


class YouTubeAuthUrlResponse(BaseModel):
    auth_url: str
    redirect_uri: str


class YouTubeTestResponse(BaseModel):
    ok: bool
    channel_title: str | None = None
    channel_id: str | None = None
    message: str


def _upload_enabled_from_db(db: Session) -> bool:
    row = get_setting_by_key(db, "AETHEL_YOUTUBE_ENABLED")
    if row is not None:
        return row.value.strip().lower() in ("true", "1", "yes")
    return get_settings().youtube_upload_enabled


@router.get("/status", response_model=YouTubeStatusResponse)
def youtube_status(db: Session = Depends(get_db)) -> YouTubeStatusResponse:
    settings = get_settings()
    status = connection_status(settings)
    return YouTubeStatusResponse(
        configured=status["client_secrets_present"],
        connected=bool(status.get("connected")),
        client_secrets_present=status["client_secrets_present"],
        token_present=status["token_present"],
        channel_title=status.get("channel_title"),
        channel_id=status.get("channel_id"),
        redirect_uri=status["redirect_uri"],
        client_secrets_path=status["client_secrets_path"],
        token_path=status["token_path"],
        upload_enabled=_upload_enabled_from_db(db),
        privacy_status=status["privacy_status"],
        connection_error=status.get("connection_error"),
    )


@router.post("/credentials")
def save_youtube_credentials(request: YouTubeCredentialsRequest) -> dict[str, str]:
    path = write_client_secrets(
        client_id=request.client_id,
        client_secret=request.client_secret,
    )
    return {
        "ok": "true",
        "client_secrets_path": str(path),
        "message": "OAuth client credentials saved. Use Connect YouTube next.",
    }


@router.get("/auth-url", response_model=YouTubeAuthUrlResponse)
def youtube_auth_url() -> YouTubeAuthUrlResponse:
    settings = get_settings()
    try:
        auth_url = get_authorization_url(settings)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return YouTubeAuthUrlResponse(
        auth_url=auth_url,
        redirect_uri=settings.youtube_oauth_redirect_uri,
    )


@router.get("/oauth/callback", response_class=HTMLResponse)
def youtube_oauth_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> HTMLResponse:
    if error:
        return HTMLResponse(
            f"<h1>YouTube authorization failed</h1><p>{error}</p>",
            status_code=400,
        )
    if not code:
        return HTMLResponse(
            "<h1>YouTube authorization failed</h1><p>Missing authorization code.</p>",
            status_code=400,
        )
    if state != OAUTH_STATE:
        return HTMLResponse(
            "<h1>YouTube authorization failed</h1><p>Invalid OAuth state.</p>",
            status_code=400,
        )

    try:
        token_file = exchange_code_for_token(
            code=code,
            authorization_response=str(request.url),
        )
    except Exception as exc:
        return HTMLResponse(
            f"<h1>YouTube authorization failed</h1>"
            f"<p>Nao foi possivel trocar o codigo OAuth por token.</p>"
            f"<pre>{exc}</pre>",
            status_code=500,
        )

    channel_label = "seu canal"
    channel_warning = ""
    try:
        info = get_channel_info()
        channel_label = info.get("channel_title") or channel_label
    except Exception as exc:
        channel_warning = (
            f"<p style='color:#b45309'>Token salvo, mas nao foi possivel ler o canal: "
            f"{exc}</p>"
        )

    return HTMLResponse(
        f"""
        <html><body style="font-family:sans-serif;padding:2rem;">
          <h1>YouTube conectado com sucesso</h1>
          <p>Canal: <strong>{channel_label}</strong></p>
          <p>Token salvo em: <code>{token_file}</code></p>
          {channel_warning}
          <p>Voce ja pode fechar esta aba e voltar ao dashboard AETHEL.</p>
        </body></html>
        """
    )


@router.post("/test-connection", response_model=YouTubeTestResponse)
def youtube_test_connection() -> YouTubeTestResponse:
    try:
        info = get_channel_info()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return YouTubeTestResponse(
        ok=True,
        channel_title=info.get("channel_title"),
        channel_id=info.get("channel_id"),
        message="YouTube connection OK",
    )


@router.post("/disconnect")
def youtube_disconnect() -> dict[str, str]:
    deleted = delete_token()
    return {
        "ok": "true",
        "message": "YouTube token removed" if deleted else "No token was stored",
    }


@router.post("/enable-upload")
def youtube_enable_upload(
    enabled: bool = True,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    update_setting_by_key(db, "AETHEL_YOUTUBE_ENABLED", enabled, value_type="boolean")
    return {
        "ok": "true",
        "upload_enabled": "true" if enabled else "false",
    }


class UploadPendingResponse(BaseModel):
    ok: bool
    queued: int
    render_output_ids: list[int]
    message: str


@router.post("/upload-pending", response_model=UploadPendingResponse)
def upload_pending_outputs(
    limit: int = Query(default=0, ge=0, le=500),
    db: Session = Depends(get_db),
) -> UploadPendingResponse:
    """Start or continue the rate-limited YouTube upload queue."""
    from aethel_shared.youtube_scheduler import pending_upload_count, schedule_youtube_uploads

    if not _upload_enabled_from_db(db):
        raise HTTPException(
            status_code=400,
            detail="YouTube upload is disabled. Enable AETHEL_YOUTUBE_ENABLED first.",
        )
    if not token_present():
        raise HTTPException(
            status_code=400,
            detail="YouTube is not connected. Complete OAuth authorization first.",
        )

    pending = pending_upload_count(db)
    if pending == 0:
        return UploadPendingResponse(
            ok=True,
            queued=0,
            render_output_ids=[],
            message="No outputs in READY_FOR_UPLOAD status.",
        )

    scheduled = schedule_youtube_uploads(db)
    pending_after = pending_upload_count(db)

    return UploadPendingResponse(
        ok=True,
        queued=scheduled,
        render_output_ids=[],
        message=(
            f"Fila YouTube: {pending} prontos. "
            f"{'Próximo upload agendado.' if scheduled else 'Upload já agendado ou aguardando intervalo.'} "
            f"Backlog restante: {pending_after}. "
            f"Catch-up: 1/min; shorts: a cada 10 min; completos: a cada 30 min."
        ),
    )


class YouTubeUploadItemResponse(BaseModel):
    id: int
    video_id: int
    output_type: str
    status: str
    title: str | None
    youtube_video_id: str | None
    youtube_url: str | None
    error_message: str | None
    updated_at: str


class YouTubeUploadLogEntry(BaseModel):
    at: str
    level: str
    render_output_id: int
    output_type: str
    status: str
    message: str


class YouTubeUploadQueueStatusResponse(BaseModel):
    pending_count: int
    uploaded_count: int
    queue_waiting: int
    queue_scheduled: int
    queue_running: int
    active_render_output_id: int | None
    limit_backoff_seconds: int
    catchup_mode: bool
    catchup_threshold: int
    catchup_interval_seconds: int
    interval_short_seconds: int
    interval_long_seconds: int
    limit_retry_seconds: int


class YouTubeUploadActivityResponse(BaseModel):
    queue: YouTubeUploadQueueStatusResponse
    items: list[YouTubeUploadItemResponse]
    logs: list[YouTubeUploadLogEntry]


@router.get("/upload-activity", response_model=YouTubeUploadActivityResponse)
def youtube_upload_activity(
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> YouTubeUploadActivityResponse:
    """Recent YouTube upload attempts, queue state, and activity logs."""
    from aethel_shared.youtube_scheduler import (
        list_youtube_upload_activity,
        youtube_upload_queue_status,
    )

    queue_raw = youtube_upload_queue_status(db)
    rows, logs = list_youtube_upload_activity(db, limit=limit)

    items = [
        YouTubeUploadItemResponse(
            id=row.id,
            video_id=row.video_id,
            output_type=row.output_type.value,
            status=row.status.value,
            title=row.title,
            youtube_video_id=row.youtube_video_id,
            youtube_url=row.youtube_url,
            error_message=row.error_message,
            updated_at=row.updated_at.isoformat(),
        )
        for row in rows
    ]

    return YouTubeUploadActivityResponse(
        queue=YouTubeUploadQueueStatusResponse(
            pending_count=int(queue_raw["pending_count"]),
            uploaded_count=int(queue_raw["uploaded_count"]),
            queue_waiting=int(queue_raw["queue_waiting"]),
            queue_scheduled=int(queue_raw["queue_scheduled"]),
            queue_running=int(queue_raw["queue_running"]),
            active_render_output_id=queue_raw["active_render_output_id"],  # type: ignore[arg-type]
            limit_backoff_seconds=int(queue_raw["limit_backoff_seconds"]),
            catchup_mode=bool(queue_raw["catchup_mode"]),
            catchup_threshold=int(queue_raw["catchup_threshold"]),
            catchup_interval_seconds=int(queue_raw["catchup_interval_seconds"]),
            interval_short_seconds=int(queue_raw["interval_short_seconds"]),
            interval_long_seconds=int(queue_raw["interval_long_seconds"]),
            limit_retry_seconds=int(queue_raw["limit_retry_seconds"]),
        ),
        items=items,
        logs=[YouTubeUploadLogEntry(**entry) for entry in logs],  # type: ignore[arg-type]
    )
