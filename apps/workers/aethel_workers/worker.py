from __future__ import annotations

import logging
import sys

from redis import Redis
from rq import Queue, Worker

from aethel_shared.settings import get_settings


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


def main() -> None:
    settings = get_settings()
    redis_connection = Redis.from_url(settings.redis_url)
    queue_name = sys.argv[1] if len(sys.argv) > 1 else settings.analysis_queue_name
    queue = Queue(queue_name, connection=redis_connection)

    logger.info("Starting AETHEL worker for queue=%s", queue.name)
    Worker([queue], connection=redis_connection).work()


if __name__ == "__main__":
    main()
