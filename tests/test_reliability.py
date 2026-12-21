import asyncio
import contextlib
import os
from uuid import UUID

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import Settings, get_settings
from app.storage import LocalStorage
from test_worker import FIXED, block, create_run, run_worker_once, task_archive
from worker.db import LostLease, add_step, claim_next_run, finish_run, hand_back, reap_stale_runs
from worker.main import Worker, process_next_run
from worker.model_client import FakeModelClient
from worker.pipeline import process_run
from worker.test_runner import run_tests


class SlowModel(FakeModelClient):
    """Waits before replying, like a real model thinking."""

    def __init__(self, reply_text: str, delay: float) -> None:
        super().__init__(reply_text)
        self.delay = delay

    async def complete(self, system, user):
        await asyncio.sleep(self.delay)
        return await super().complete(system, user)


def fast_settings(**overrides):
    values = {
        "worker_heartbeat_seconds": 0.2,
        "worker_lease_seconds": 2,
        "worker_poll_seconds": 0.05,
        "worker_reap_interval_seconds": 60,
        "worker_shutdown_grace_seconds": 0.3,
    }
    return get_settings().model_copy(update={**values, **overrides})


def async_engine():
    return create_async_engine(get_settings().database_url.get_secret_value())


def storage():
    return LocalStorage(get_settings().storage_dir)


async def fetch(engine, run_id) -> dict:
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("""
                    SELECT status, attempts, locked_by, locked_at, error_message, finished_at
                    FROM runs WHERE id = :id
                """),
                {"id": run_id},
            )
        ).mappings().one()
        kinds = (
            await conn.execute(
                text("SELECT kind FROM run_steps WHERE run_id = :id ORDER BY step_no"),
                {"id": run_id},
            )
        ).scalars().all()
    return {**row, "kinds": list(kinds)}


async def make_stale(engine, run_id, attempts: int | None = None) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("""
                UPDATE runs
                SET locked_at = now() - interval '120 seconds',
                    attempts = COALESCE(:attempts, attempts)
                WHERE id = :id
            """),
            {"id": run_id, "attempts": attempts},
        )


async def wait_until(predicate, timeout: float = 10) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not await predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.05)


# --- Heartbeat and fencing ---


def test_heartbeat_refreshes_locked_at_during_a_slow_run(client, make_user):
    run_id = create_run(client, make_user, task_archive())

    async def go():
        engine = async_engine()
        try:
            run = await claim_next_run(engine, "worker-hb")
            first = (await fetch(engine, run_id))["locked_at"]
            task = asyncio.create_task(
                process_run(engine, storage(), SlowModel(block("slugify.py", FIXED), 1.5), run, fast_settings())
            )
            await asyncio.sleep(1.0)
            during = (await fetch(engine, run_id))["locked_at"]
            return first, during, await task
        finally:
            await engine.dispose()

    first, during, status = asyncio.run(go())
    assert during > first
    assert status == "passed"


def test_run_taken_away_mid_work_stops_the_worker(client, make_user):
    run_id = create_run(client, make_user, task_archive())

    async def go():
        engine = async_engine()
        try:
            run = await claim_next_run(engine, "worker-a")
            task = asyncio.create_task(
                process_run(engine, storage(), SlowModel(block("slugify.py", FIXED), 3), run, fast_settings())
            )
            await asyncio.sleep(0.8)  # worker A is waiting on the model
            async with engine.begin() as conn:
                await conn.execute(
                    text("UPDATE runs SET locked_by = 'intruder' WHERE id = :id"), {"id": run_id}
                )
            status = await asyncio.wait_for(task, 5)
            return status, await fetch(engine, run_id)
        finally:
            await engine.dispose()

    status, run = asyncio.run(go())
    assert status == "lost"
    assert run["status"] == "running" and run["locked_by"] == "intruder"
    assert run["kinds"] == ["setup", "run_tests"]  # nothing written after the takeover


async def _heartbeat_raises(engine, run):
    raise OSError("database unreachable")


async def _heartbeat_hangs(engine, run):
    await asyncio.sleep(3600)  # a network that silently drops packets


@pytest.mark.parametrize("broken_heartbeat", [_heartbeat_raises, _heartbeat_hangs])
def test_worker_gives_up_when_heartbeats_keep_failing(client, make_user, monkeypatch, broken_heartbeat):
    run_id = create_run(client, make_user, task_archive())
    monkeypatch.setattr("worker.lease.heartbeat", broken_heartbeat)

    async def go():
        engine = async_engine()
        try:
            run = await claim_next_run(engine, "worker-cut-off")
            started = asyncio.get_running_loop().time()
            status = await asyncio.wait_for(
                process_run(
                    engine, storage(), SlowModel(block("slugify.py", FIXED), 30), run,
                    fast_settings(worker_heartbeat_seconds=0.2, worker_lease_seconds=1),
                ),
                5,
            )
            return status, asyncio.get_running_loop().time() - started, await fetch(engine, run_id)
        finally:
            await engine.dispose()

    status, elapsed, run = asyncio.run(go())
    assert status == "lost"
    assert elapsed < 3  # stopped about one heartbeat before the 1s lease, not after 30s
    assert "finish" not in run["kinds"]  # the work was cancelled, nothing was saved


def test_step_write_waits_for_a_concurrent_takeover_then_fails(client, make_user):
    run_id = create_run(client, make_user, task_archive())

    async def go():
        engine = async_engine()
        try:
            run = await claim_next_run(engine, "worker-old")
            async with engine.connect() as reaper:
                await reaper.begin()
                await reaper.execute(  # a reaper takes the run, but hasn't committed yet
                    text("UPDATE runs SET status = 'queued', locked_by = NULL WHERE id = :id"),
                    {"id": run_id},
                )
                write = asyncio.create_task(add_step(engine, run, "setup", {"attempt": 1}))
                await asyncio.sleep(0.3)
                blocked = not write.done()
                await reaper.commit()
            with pytest.raises(LostLease):
                await write
            return blocked, await fetch(engine, run_id)
        finally:
            await engine.dispose()

    blocked, run = asyncio.run(go())
    assert blocked  # the step write waited for the takeover to finish
    assert run["kinds"] == []  # ...then saw it and wrote nothing


# --- Reaper ---


def test_reaper_requeues_a_stale_run(client, make_user):
    run_id = create_run(client, make_user, task_archive())

    async def go():
        engine = async_engine()
        try:
            await claim_next_run(engine, "worker-dead")
            await make_stale(engine, run_id)
            requeued, gave_up = await reap_stale_runs(engine, 60, 3)
            return requeued, gave_up, await fetch(engine, run_id)
        finally:
            await engine.dispose()

    requeued, gave_up, run = asyncio.run(go())
    assert requeued == [UUID(run_id)] and gave_up == []
    assert run["status"] == "queued" and run["locked_by"] is None and run["attempts"] == 1


def test_reaper_gives_up_after_max_attempts(client, make_user):
    run_id = create_run(client, make_user, task_archive())

    async def go():
        engine = async_engine()
        try:
            await claim_next_run(engine, "worker-dead")
            await make_stale(engine, run_id, attempts=3)
            requeued, gave_up = await reap_stale_runs(engine, 60, 3)
            return requeued, gave_up, await fetch(engine, run_id)
        finally:
            await engine.dispose()

    requeued, gave_up, run = asyncio.run(go())
    assert requeued == [] and gave_up == [UUID(run_id)]
    assert run["status"] == "error"
    assert "Gave up after 3 attempts" in run["error_message"]
    assert run["finished_at"] is not None
    assert run["kinds"][-1] == "finish"


def test_dead_worker_run_is_finished_by_another_worker(client, make_user):
    run_id = create_run(client, make_user, task_archive())

    async def go():
        engine = async_engine()
        try:
            worker_a = await claim_next_run(engine, "worker-a")
            await add_step(engine, worker_a, "setup", {"attempt": worker_a.attempt, "files": 2})
            await make_stale(engine, run_id)  # worker A goes silent

            await reap_stale_runs(engine, 60, 3)
            status = await process_next_run(
                engine, storage(), FakeModelClient(block("slugify.py", FIXED)), get_settings(), "worker-b"
            )
            late_write = await finish_run(
                engine, worker_a, status="failed", message="late", tokens_in=0, tokens_out=0, patch_key=None
            )
            return status, late_write, await fetch(engine, run_id)
        finally:
            await engine.dispose()

    status, late_write, run = asyncio.run(go())
    assert status == "passed"
    assert late_write is False  # worker A's late result is fenced out
    assert run["status"] == "passed" and run["attempts"] == 2
    assert run["kinds"].count("setup") == 2  # both attempts kept in history
    assert run["kinds"][-1] == "finish" and run["kinds"].count("finish") == 1


def test_two_workers_process_five_runs_exactly_once(client, make_user):
    run_ids = [create_run(client, make_user, task_archive()) for _ in range(5)]

    async def go():
        engine = async_engine()
        model = FakeModelClient(block("slugify.py", FIXED))

        async def drain(worker_id):
            done = []
            while (status := await process_next_run(engine, storage(), model, get_settings(), worker_id)):
                done.append(status)
            return done

        try:
            results = await asyncio.gather(drain("worker-1"), drain("worker-2"))
            return results, [await fetch(engine, r) for r in run_ids]
        finally:
            await engine.dispose()

    results, runs = asyncio.run(go())
    assert sum(len(r) for r in results) == 5
    for run in runs:
        assert run["status"] == "passed"
        assert run["attempts"] == 1
        assert run["kinds"].count("setup") == 1


# --- Shutdown and database failures ---


def test_shutdown_hands_the_run_back(client, make_user):
    run_id = create_run(client, make_user, task_archive())

    async def go():
        engine = async_engine()
        worker = Worker(engine, storage(), SlowModel(block("slugify.py", FIXED), 30), fast_settings(), "worker-s")
        try:
            loop_task = asyncio.create_task(worker.run_forever())

            async def waiting_on_model():
                return "run_tests" in (await fetch(engine, run_id))["kinds"]

            await wait_until(waiting_on_model)
            worker.request_stop()
            await asyncio.wait_for(loop_task, 10)
            return await fetch(engine, run_id)
        finally:
            await engine.dispose()

    run = asyncio.run(go())
    assert run["status"] == "queued"
    assert run["attempts"] == 1  # unchanged: the next claim becomes attempt 2
    assert run["locked_by"] is None


def test_claim_after_hand_back_is_a_new_attempt(client, make_user):
    create_run(client, make_user, task_archive())

    async def go():
        engine = async_engine()
        try:
            first = await claim_next_run(engine, "worker-a")
            assert await hand_back(engine, first)
            second = await claim_next_run(engine, "worker-b")
            return first, second
        finally:
            await engine.dispose()

    first, second = asyncio.run(go())
    assert (first.attempt, second.attempt) == (1, 2)  # own steps and own patch file


def test_finishing_retries_after_a_database_error(client, make_user, monkeypatch):
    run_id = create_run(client, make_user, task_archive())
    calls = []

    import worker.pipeline as pipeline

    real_finish = pipeline.finish_run

    async def flaky_finish(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("database connection lost")
        return await real_finish(*args, **kwargs)

    monkeypatch.setattr(pipeline, "finish_run", flaky_finish)
    monkeypatch.setattr(pipeline, "FINISH_RETRY_DELAYS", (0, 0, 0))

    assert run_worker_once(FakeModelClient(block("slugify.py", FIXED))) == "passed"
    assert len(calls) == 2

    async def check():
        engine = async_engine()
        try:
            return await fetch(engine, run_id)
        finally:
            await engine.dispose()

    run = asyncio.run(check())
    assert run["status"] == "passed"
    assert run["kinds"].count("finish") == 1  # the failed try left no half-written finish


def test_save_whose_reply_was_lost_is_reported_as_unconfirmed(client, make_user, monkeypatch):
    run_id = create_run(client, make_user, task_archive())

    import worker.pipeline as pipeline

    real_finish = pipeline.finish_run
    calls = []

    async def saved_but_reply_lost(*args, **kwargs):
        calls.append(1)
        result = await real_finish(*args, **kwargs)
        if len(calls) == 1:
            raise OSError("connection lost while reading the reply")
        return result

    monkeypatch.setattr(pipeline, "finish_run", saved_but_reply_lost)
    monkeypatch.setattr(pipeline, "FINISH_RETRY_DELAYS", (0, 0, 0))

    assert run_worker_once(FakeModelClient(block("slugify.py", FIXED))) == "unconfirmed"

    async def check():
        engine = async_engine()
        try:
            return await fetch(engine, run_id)
        finally:
            await engine.dispose()

    run = asyncio.run(check())
    assert run["status"] == "passed"  # it really was saved, exactly once
    assert run["kinds"].count("finish") == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"worker_heartbeat_seconds": 10, "worker_lease_seconds": 20},  # under 3x heartbeat
        {"worker_shutdown_grace_seconds": 0},
        {"worker_shutdown_grace_seconds": 30},  # ECS would kill the worker first
    ],
)
def test_unsafe_worker_timings_are_rejected(overrides):
    with pytest.raises(ValidationError):
        Settings(**overrides)


def test_database_drop_mid_run_is_left_for_the_reaper(client, make_user, monkeypatch):
    run_id = create_run(client, make_user, task_archive())

    import worker.pipeline as pipeline

    real_add_step = pipeline.add_step

    async def add_step_db_drops(engine, run, kind, detail):
        if kind == "model_call":
            raise OperationalError("INSERT ...", {}, ConnectionRefusedError("connection refused"))
        return await real_add_step(engine, run, kind, detail)

    monkeypatch.setattr(pipeline, "add_step", add_step_db_drops)
    assert run_worker_once(FakeModelClient(block("slugify.py", FIXED))) == "abandoned"

    async def check():
        engine = async_engine()
        try:
            during = await fetch(engine, run_id)
            await make_stale(engine, run_id)
            await reap_stale_runs(engine, 60, 3)
            return during, await fetch(engine, run_id)
        finally:
            await engine.dispose()

    during, after_reap = asyncio.run(check())
    assert during["status"] == "running"  # not blamed on the run as `error`
    assert "finish" not in during["kinds"]
    assert after_reap["status"] == "queued" and after_reap["attempts"] == 1


def test_claim_failure_does_not_crash_the_loop(monkeypatch):
    calls = []

    async def go():
        engine = async_engine()
        worker = Worker(engine, storage(), FakeModelClient(""), fast_settings(), "worker-c")

        async def flaky_claim(engine, worker_id):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("database is down")
            worker.request_stop()
            return None

        monkeypatch.setattr("worker.main.claim_next_run", flaky_claim)
        try:
            await asyncio.wait_for(worker.run_forever(), 10)
        finally:
            await engine.dispose()

    asyncio.run(go())
    assert len(calls) == 2  # survived the failure and tried again


def test_cancelling_a_test_run_kills_the_pytest_process(tmp_path):
    (tmp_path / "test_slow.py").write_text(
        "import os, time\n\n\n"
        "def test_slow():\n"
        "    open('pid', 'w').write(str(os.getpid()))\n"
        "    time.sleep(60)\n"
    )

    async def go():
        task = asyncio.create_task(run_tests("pytest -q", tmp_path, 120))

        async def started():
            return (tmp_path / "pid").exists() and (tmp_path / "pid").read_text() != ""

        await wait_until(started)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(go())
    pid = int((tmp_path / "pid").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
