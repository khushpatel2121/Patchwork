import asyncio
import logging
from collections.abc import Coroutine
from typing import Any, TypeVar

from sqlalchemy.ext.asyncio import AsyncEngine

from worker.db import ClaimedRun, LostLease, heartbeat

log = logging.getLogger("patchwork.worker")

T = TypeVar("T")


async def keep_alive(
    engine: AsyncEngine, run: ClaimedRun, heartbeat_seconds: float, lease_seconds: float
) -> None:
    """Refresh the lease forever. Raises LostLease when we must stop working."""
    loop = asyncio.get_running_loop()
    last_ok = loop.time()
    # Give up one heartbeat *before* the lease expires, so this worker always stops
    # before the reaper could hand the run to someone else.
    give_up_after = max(lease_seconds - heartbeat_seconds, heartbeat_seconds)

    while True:
        await asyncio.sleep(heartbeat_seconds)
        try:
            # Time-boxed: on a network that silently drops packets, one call could
            # otherwise hang past the lease. A timeout counts as a failed heartbeat.
            still_ours = await asyncio.wait_for(heartbeat(engine, run), heartbeat_seconds)
        except Exception as e:
            reason = "timed out" if isinstance(e, TimeoutError) else str(e)
            log.warning("Heartbeat for run %s failed: %s", run.run_id, reason)
            if loop.time() - last_ok >= give_up_after:
                raise LostLease("Could not reach the database for a whole lease period") from e
            continue
        if not still_ours:
            raise LostLease("The run was taken over by another worker")
        last_ok = loop.time()


async def run_with_lease(work: Coroutine[Any, Any, T], lease: Coroutine[Any, Any, None]) -> T:
    """Run the work and the heartbeat side by side. If the heartbeat fails, cancel the work."""
    work_task = asyncio.create_task(work)
    lease_task = asyncio.create_task(lease)
    try:
        await asyncio.wait({work_task, lease_task}, return_when=asyncio.FIRST_COMPLETED)
        if work_task.done():
            return work_task.result()
        work_task.cancel()
        await asyncio.gather(work_task, return_exceptions=True)
        lease_task.result()  # re-raises LostLease
        raise LostLease("Heartbeat stopped unexpectedly")
    finally:
        for task in (work_task, lease_task):
            task.cancel()
        await asyncio.gather(work_task, lease_task, return_exceptions=True)
