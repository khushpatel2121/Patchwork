import asyncio
import logging
import os
import signal
import socket
import uuid

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.config import Settings, get_settings
from app.storage import LocalStorage
from worker.db import ClaimedRun, claim_next_run, hand_back, reap_stale_runs
from worker.model_client import ModelClient, OpenAICompatibleClient
from worker.pipeline import process_run

log = logging.getLogger("patchwork.worker")

MAX_BACKOFF_SECONDS = 30


def make_worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"


async def process_next_run(
    engine: AsyncEngine,
    storage: LocalStorage,
    model: ModelClient,
    settings: Settings,
    worker_id: str,
) -> str | None:
    """Claim and process exactly one run. None means nothing was queued."""
    run = await claim_next_run(engine, worker_id)
    if run is None:
        return None
    log.info("Claimed run %s (attempt %s)", run.run_id, run.attempt)
    status = await process_run(engine, storage, model, run, settings)
    log.info("Finished run %s: %s", run.run_id, status)
    return status


class Worker:
    def __init__(
        self,
        engine: AsyncEngine,
        storage: LocalStorage,
        model: ModelClient,
        settings: Settings,
        worker_id: str,
    ) -> None:
        self.engine = engine
        self.storage = storage
        self.model = model
        self.settings = settings
        self.worker_id = worker_id
        self._stopping = asyncio.Event()
        self._stop_requests = 0

    def request_stop(self) -> None:
        """First Ctrl+C/SIGTERM: stop gracefully. Second: exit immediately."""
        self._stop_requests += 1
        if self._stop_requests == 1:
            log.info(
                "Stopping: no new runs; the current run gets up to %ss to finish",
                self.settings.worker_shutdown_grace_seconds,
            )
            self._stopping.set()
        else:
            log.warning("Second stop signal: exiting now. The reaper will recover any run.")
            os._exit(1)

    async def run_forever(self) -> None:
        loop = asyncio.get_running_loop()
        poll = self.settings.worker_poll_seconds
        backoff = poll
        next_reap = 0.0  # reap once at startup

        while not self._stopping.is_set():
            if loop.time() >= next_reap:
                await self._reap()
                next_reap = loop.time() + self.settings.worker_reap_interval_seconds

            try:
                run = await claim_next_run(self.engine, self.worker_id)
            except Exception as e:
                log.warning("Could not claim a run (%s). Retrying in %.0fs.", e, backoff)
                await self._sleep(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)
                continue
            backoff = poll

            if run is None:
                await self._sleep(poll)
                continue

            try:
                await self._process(run)
            except Exception:
                log.exception("Unexpected error around run %s", run.run_id)

        log.info("Worker %s stopped", self.worker_id)

    async def _process(self, run: ClaimedRun) -> str | None:
        log.info("Claimed run %s (attempt %s)", run.run_id, run.attempt)
        task = asyncio.create_task(
            process_run(self.engine, self.storage, self.model, run, self.settings)
        )
        stop_wait = asyncio.create_task(self._stopping.wait())
        try:
            await asyncio.wait({task, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
            if not task.done():
                try:
                    await asyncio.wait_for(
                        asyncio.shield(task), self.settings.worker_shutdown_grace_seconds
                    )
                except TimeoutError:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    await self._hand_back(run)
                    return None
            status = task.result()
            log.info("Finished run %s: %s", run.run_id, status)
            return status
        finally:
            stop_wait.cancel()

    async def _hand_back(self, run: ClaimedRun) -> None:
        try:
            if await hand_back(self.engine, run):
                log.info("Handed run %s back to the queue", run.run_id)
            else:
                log.info("Run %s was no longer ours; nothing to hand back", run.run_id)
        except Exception as e:
            log.warning("Could not hand back run %s (%s). The reaper will recover it.", run.run_id, e)

    async def _reap(self) -> None:
        try:
            requeued, gave_up = await reap_stale_runs(
                self.engine, self.settings.worker_lease_seconds, self.settings.worker_max_attempts
            )
        except Exception as e:
            log.warning("Reaper could not run: %s", e)
            return
        for run_id in requeued:
            log.info("Reaper: requeued abandoned run %s", run_id)
        for run_id in gave_up:
            log.warning("Reaper: gave up on run %s after too many attempts", run_id)

    async def _sleep(self, seconds: float) -> None:
        """Sleep, but wake up straight away if a stop is requested."""
        try:
            await asyncio.wait_for(self._stopping.wait(), seconds)
        except TimeoutError:
            pass


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = get_settings()
    engine = create_async_engine(settings.database_url.get_secret_value(), pool_pre_ping=True)
    model = OpenAICompatibleClient(
        settings.llm_base_url,
        settings.llm_api_key.get_secret_value(),
        settings.llm_model,
        settings.llm_timeout_seconds,
    )
    worker = Worker(engine, LocalStorage(settings.storage_dir), model, settings, make_worker_id())

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, worker.request_stop)

    log.info("Worker %s started, polling every %ss", worker.worker_id, settings.worker_poll_seconds)
    try:
        await worker.run_forever()
    finally:
        await model.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
