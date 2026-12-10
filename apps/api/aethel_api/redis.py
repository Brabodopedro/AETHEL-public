from __future__ import annotations

from redis import Redis

from aethel_shared.settings import get_settings


def get_redis_client() -> Redis:
    settings = get_settings()
    return Redis.from_url(settings.redis_url, decode_responses=True)
