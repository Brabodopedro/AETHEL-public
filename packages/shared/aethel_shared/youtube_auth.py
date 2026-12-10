from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build

from aethel_shared.settings import Settings, get_settings

logger = logging.getLogger(__name__)

YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]
OAUTH_STATE = "aethel-youtube-oauth"


def youtube_credentials_dir(settings: Settings | None = None) -> Path:
    settings = settings or get_settings()
    path = settings.youtube_credentials_dir
    path.mkdir(parents=True, exist_ok=True)
    return path


def client_secrets_path(settings: Settings | None = None) -> Path:
    settings = settings or get_settings()
    configured = settings.youtube_client_secrets_file
    if configured:
        return Path(configured)
    return youtube_credentials_dir(settings) / "client_secrets.json"


def token_path(settings: Settings | None = None) -> Path:
    settings = settings or get_settings()
    configured = settings.youtube_token_file
    if configured:
        return Path(configured)
    return youtube_credentials_dir(settings) / "token.json"


def oauth_redirect_uri(settings: Settings | None = None) -> str:
    settings = settings or get_settings()
    return settings.youtube_oauth_redirect_uri


def write_client_secrets(
    *,
    client_id: str,
    client_secret: str,
    settings: Settings | None = None,
) -> Path:
    settings = settings or get_settings()
    redirect_uri = oauth_redirect_uri(settings)
    payload = {
        "web": {
            "client_id": client_id.strip(),
            "client_secret": client_secret.strip(),
            "redirect_uris": [redirect_uri],
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    }
    path = client_secrets_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    logger.info("Wrote YouTube client secrets to %s", path)
    return path


def client_secrets_present(settings: Settings | None = None) -> bool:
    return client_secrets_path(settings).is_file()


def token_present(settings: Settings | None = None) -> bool:
    return token_path(settings).is_file()


def build_oauth_flow(settings: Settings | None = None) -> Flow:
    settings = settings or get_settings()
    secrets = client_secrets_path(settings)
    if not secrets.is_file():
        raise FileNotFoundError(
            f"YouTube client secrets not found at {secrets}. "
            "Configure OAuth credentials first."
        )
    flow = Flow.from_client_secrets_file(
        str(secrets),
        scopes=YOUTUBE_SCOPES,
        redirect_uri=oauth_redirect_uri(settings),
    )
    return flow


def get_authorization_url(settings: Settings | None = None) -> str:
    flow = build_oauth_flow(settings)
    auth_url, _ = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
        state=OAUTH_STATE,
    )
    return auth_url


def exchange_code_for_token(
    code: str | None = None,
    settings: Settings | None = None,
    *,
    authorization_response: str | None = None,
) -> Path:
    flow = build_oauth_flow(settings)
    if authorization_response:
        flow.fetch_token(authorization_response=authorization_response)
    elif code:
        flow.fetch_token(code=code)
    else:
        raise ValueError("Missing OAuth authorization code")
    credentials = flow.credentials
    saved = save_credentials(credentials, settings=settings)
    return saved


def save_credentials(credentials: Credentials, settings: Settings | None = None) -> Path:
    path = token_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(credentials.to_json(), encoding="utf-8")
    logger.info("Saved YouTube OAuth token to %s", path)
    return path


def load_credentials(settings: Settings | None = None) -> Credentials | None:
    settings = settings or get_settings()
    path = token_path(settings)
    if not path.is_file():
        return None

    credentials = Credentials.from_authorized_user_file(str(path), YOUTUBE_SCOPES)
    if credentials.valid:
        return credentials

    if credentials.expired and credentials.refresh_token:
        credentials.refresh(Request())
        save_credentials(credentials, settings=settings)
        return credentials

    return None


def delete_token(settings: Settings | None = None) -> bool:
    path = token_path(settings)
    if path.is_file():
        path.unlink()
        logger.info("Deleted YouTube OAuth token at %s", path)
        return True
    return False


def get_youtube_service(settings: Settings | None = None):
    credentials = load_credentials(settings)
    if credentials is None:
        raise RuntimeError(
            "YouTube is not connected. Complete OAuth authorization first."
        )
    return build("youtube", "v3", credentials=credentials)


def get_channel_info(settings: Settings | None = None) -> dict[str, Any]:
    service = get_youtube_service(settings)
    response = (
        service.channels()
        .list(part="snippet", mine=True)
        .execute()
    )
    items = response.get("items") or []
    if not items:
        return {"connected": True, "channel_title": None, "channel_id": None}
    channel = items[0]
    snippet = channel.get("snippet") or {}
    return {
        "connected": True,
        "channel_title": snippet.get("title"),
        "channel_id": channel.get("id"),
    }


def connection_status(settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    status: dict[str, Any] = {
        "client_secrets_present": client_secrets_present(settings),
        "token_present": token_present(settings),
        "connected": False,
        "channel_title": None,
        "channel_id": None,
        "redirect_uri": oauth_redirect_uri(settings),
        "client_secrets_path": str(client_secrets_path(settings)),
        "token_path": str(token_path(settings)),
        "upload_enabled": settings.youtube_upload_enabled,
        "privacy_status": settings.youtube_privacy_status,
    }
    if status["token_present"]:
        try:
            info = get_channel_info(settings)
            status.update(info)
        except Exception as exc:
            logger.warning("YouTube channel lookup failed: %s", exc)
            status["connection_error"] = str(exc)
    return status
