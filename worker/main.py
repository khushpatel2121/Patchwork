import asyncio
import logging
import os
import socket
import uuid

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.config import Settings, get_settings
from app.storage import LocalStorage
from worker.db import claim_next_run
from worker.model_client import ModelClient, OpenAICompatibleClient
from worker.pipeline import process_run

log = logging.getLogger("patchwork.worker")


def make_worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"


async def process_next_run(
    engine: AsyncEngine,
    storage: LocalStorage,
    model: ModelClient,
    settings: Settings,
    worker_id: str,
) -> str | None:
    run = await claim_next_run(engine, worker_id)
    if run is None:
        return None
    log.info("Claimed run %s (attempt %s)", run.run_id, run.attempt)
    status = await process_run(engine, storage, model, run, settings)
    log.info("Finished run %s: %s", run.run_id, status)
    return status


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    settings = get_settings()
    engine = create_async_engine(settings.database_url.get_secret_value(), pool_pre_ping=True)
    storage = LocalStorage(settings.storage_dir)
    model = OpenAICompatibleClient(
        settings.llm_base_url,
        settings.llm_api_key.get_secret_value(),
        settings.llm_model,
        settings.llm_timeout_seconds,
    )
    worker_id = make_worker_id()
    log.info("Worker %s started, polling every %ss", worker_id, settings.worker_poll_seconds)

    try:
        while True:
            if await process_next_run(engine, storage, model, settings, worker_id) is None:
                await asyncio.sleep(settings.worker_poll_seconds)
    finally:
        await model.aclose()
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
